"""Runs whole jobs through the broker with a fake Claude, plus the launcher."""
import io
import json
import subprocess
import tarfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, change, config, gate, handover, launcher, runner


def pack(realm, box):
    """Stands in for handover.save, which needs the Mac sandbox; test_handover.py covers the real one."""
    with tarfile.open(handover.archive_of(box), "w") as tar:
        tar.add(box / "work", "work")


class FlowTest(RealmCase):
    def setUp(self):
        super().setUp()
        repo = self.tmp / "src"
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        (repo / "a.txt").write_text("start\n")
        for args in (["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                                    "commit", "-qm", "a"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        self.realm = config.parse({**RAW, "name": "alpha", "repos": {"demo": str(repo)}, "github": {}})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.seen = []

    def ask(self, op, **args):
        return getattr(self.b, op)(**args)

    def step(self, role, reply, ok=True):
        def fake(realm, job, box, ask, token):
            files = {p.name for p in (box / "work").iterdir()}
            self.seen.append((runner.prompt_for(realm, job, ask), files))
            (box / "work/out.txt").write_text(f"made by {job['id']}")
            return ok, reply, 0.5, "sess"
        return runner.step(self.realm, f"{role}1", role, self.ask, "", wait=0, run=fake, save=pack)

    def test_plan_work_check_with_handover(self):
        self.b.submit("goal", "do it", kind="plan", repo="demo")
        self.step("dispatcher", json.dumps({"jobs": [{"title": "one", "prompt": "p1"},
                                                     {"title": "two", "prompt": "p2", "needs": [0]}]}))
        self.step("worker", "did one")
        self.step("checker", '{"verdict": "pass"}')
        prompt, files = self.seen[-1]
        self.assertIn("did one", prompt)
        self.assertTrue({"a.txt", "out.txt"} <= files)
        self.step("worker", "did two")
        self.assertIn(".needs", self.seen[-1][1])
        self.step("checker", '{"verdict": "fail", "reason": "typo"}')
        self.step("worker", "did two again")
        self.assertIn("typo", self.seen[-1][0])
        self.assertIsNone(self.step("worker", ""))

    def test_source_repo_is_never_touched(self):
        self.b.submit("t", "p", repo="demo")
        job = self.step("worker", "x")
        work = runner.box_of(self.realm, job) / "work"
        remotes = subprocess.run(["git", "-C", str(work), "config", "--local", "--get-regexp", "^remote"],
                                 capture_output=True, text=True).stdout
        self.assertEqual(remotes, "")
        self.assertFalse((self.tmp / "src/out.txt").exists())

    def test_changes_after_the_job_are_not_what_gets_checked(self):
        self.b.submit("t", "p")
        job = self.step("worker", "x")
        work = runner.box_of(self.realm, job) / "work"
        (work / "late.txt").write_text("sneaky")
        (work / "out.txt").unlink()
        (work / "out.txt").symlink_to("/etc/hosts")
        self.step("checker", '{"verdict": "pass"}')
        self.assertEqual(self.seen[-1][1], {".git", "out.txt"})
        kept = handover.read(handover.archive_of(runner.box_of(self.realm, job)), "work/out.txt", 99)
        self.assertEqual(kept, b"made by 1")

    def test_a_repo_cannot_send_earlier_work_through_its_own_link(self):
        (self.tmp / "out").mkdir()
        repo = self.tmp / "src"
        (repo / ".needs").symlink_to(self.tmp / "out")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                        "commit.gpgsign=false", "commit", "-qm", "b"], check=True)
        self.b.submit("t", "p", repo="demo")
        self.step("worker", "x")
        self.step("checker", '{"verdict": "pass"}')
        self.b.submit("t2", "p", repo="demo", needs=[1])
        self.step("worker", "x")
        self.assertEqual(list((self.tmp / "out").iterdir()), [])
        self.assertIn("could not run", self.b.job(3)["feedback"])

    def test_lease_is_renewed_until_the_block_ends_or_the_job_is_gone(self):
        beats, lost = [], threading.Event()

        def ask(op, **args):
            beats.append((op, args))
            if len(beats) == 2:
                raise OSError("restarting")
            if len(beats) == 3:
                raise broker.Refused("not yours")

        with runner.beating(ask, {"id": 7, "lease": "x"}, lost.set, every=0.01):
            self.assertTrue(lost.wait(5))
        self.assertEqual(beats, [("beat", {"job_id": 7, "lease": "x"})] * 3)

    def test_a_refusal_while_starting_fails_the_job_and_not_the_runner(self):
        job = self.ask("submit", title="t", prompt="p")
        with mock.patch.object(runner, "fill", side_effect=broker.Refused("no job 9")):
            self.step("worker", "never")
        self.assertNotEqual(self.ask("job", job_id=job)["state"], "running")

    def test_killed_claude_is_charged_the_full_job_budget(self):
        self.b.submit("t", "p")
        job = self.b.claim("w", "worker")
        box = self.realm.state / "box"
        box.mkdir(parents=True)
        seen = []

        def fake(realm, box, argv, token, web, **how):
            seen.extend(argv)
            return subprocess.Popen(["cat"], **how)

        with mock.patch.object(runner.sandbox, "popen", fake), \
                mock.patch.object(runner.sandbox.shutil, "which", lambda name: "/bin/echo"):
            ok, _, cost, _ = runner.run_claude(self.realm, job, box, self.ask, "")
        self.assertEqual((ok, cost), (False, self.realm.job_budget_usd))
        # The role text reaches Claude in a file, never on the command line.
        self.assertEqual(seen[seen.index("--append-system-prompt-file") + 1], str(box / "role.md"))
        role = (runner.ROLES / "worker.md").read_text()
        self.assertEqual((box / "role.md").read_text(), role)
        self.assertFalse(any(role in part for part in seen))
        self.assertNotIn("--effort", seen)
        seen.clear()
        self.realm = config.parse({**RAW, "name": "alpha", "efforts": {"worker": "high", "checker": "low"}})
        with mock.patch.object(runner.sandbox, "popen", fake), \
                mock.patch.object(runner.sandbox.shutil, "which", lambda name: "/bin/echo"):
            runner.run_claude(self.realm, job, box, self.ask, "")
        self.assertEqual(seen[seen.index("--effort") + 1], "high")

    def test_control_characters_are_removed_from_the_stream_but_escapes_stay_escaped(self):
        out = []
        runner.show('{"type": "x", "text": "hi\x1b]0;evil\x07 \\u001b[2J"}\n', out.append)
        self.assertEqual(out, ['{"type": "x", "text": "hi]0;evil \\u001b[2J"}'])

    def test_every_kind_of_event_is_printed_whole(self):
        long_input = {"command": "x" * 300}
        lines = [json.dumps(e) for e in (
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "hello"}]}},
            {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hmm"}]}},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": long_input}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "file body\n"}]}},
            {"type": "result", "subtype": "success", "result": "done", "total_cost_usd": 0.5})]
        out = []
        shown = [runner.show(line + "\n", out.append) for line in lines]
        self.assertEqual(out, lines)
        self.assertEqual(shown, [{}] * 5 + [json.loads(lines[-1])])

    def test_a_failing_print_does_not_lose_the_result(self):
        def broken(text):
            raise BrokenPipeError

        line = json.dumps({"type": "result", "result": "done \u2192 ok"})
        self.assertEqual(runner.show(line + "\n", broken), json.loads(line))
        self.assertEqual(runner.show("not json\n", broken), {})

    def test_lines_that_are_not_events_are_printed_and_ignored(self):
        out = []
        lines = ["[]", "5", "null", "{", '"x"', "plain words", ""]
        self.assertEqual([runner.show(line + "\n", out.append) for line in lines], [{}] * len(lines))
        self.assertEqual(out, lines)

    def test_a_worker_run_prints_the_whole_stream_and_a_plan_does_not(self):
        stream = [json.dumps({"type": "system", "subtype": "init"}), "not json",
                  json.dumps({"type": "user", "message": {"content": "tool output"}}),
                  json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.1, "session_id": "s"})]

        def fake(realm, box, argv, token, web, **how):
            return subprocess.Popen(["sh", "-c", "cat >/dev/null; printf '%s\\n' \"$0\" \"$@\"", *stream], **how)

        def run(kind):
            self.b.submit("t", "p", kind=kind)
            job = self.b.claim("w", "dispatcher" if kind == "plan" else "worker")
            box = self.realm.state / f"box-{kind}"
            box.mkdir(parents=True)
            out = io.StringIO()
            with mock.patch.object(runner.sandbox, "popen", fake), redirect_stdout(out), \
                    mock.patch.object(runner.sandbox.shutil, "which", lambda name: "/bin/echo"):
                result = runner.run_claude(self.realm, job, box, self.ask, "")
            return result, out.getvalue()

        (ok, text, cost, session), printed = run("work")
        self.assertEqual((ok, text, cost, session), (True, "ok", 0.1, "s"))
        self.assertEqual(printed, "".join(line + "\n" for line in stream))
        _, printed = run("plan")
        self.assertNotIn("tool output", printed)
        self.assertNotIn("not json", printed)


class NoDestinationTest(FlowTest):
    """A repo with no GitHub entry: a request for a pull request is skipped, and the work is checked as usual."""

    REQUEST = [{"action": "github.draft_pr", "title": "t", "body": "b"}]

    def pack_both(self, realm, box):
        with tarfile.open(handover.archive_of(box), "w") as tar:
            tar.add(box / "work", "work")
            tar.add(box / "requests", "requests")

    def go(self, role, reply, ask_for=None):
        def fake(realm, job, box, ask, token):
            self.seen.append((runner.prompt_for(realm, job, ask), (box / "requests/writes.json").read_text()
                              if (box / "requests/writes.json").exists() else None))
            (box / "work/out.txt").write_text("x")
            if ask_for is not None:
                (box / "requests/writes.json").write_text(ask_for)
            return True, reply, 0.5, "sess"
        return runner.step(self.realm, f"{role}1", role, self.ask, "", wait=0, run=fake, save=self.pack_both)

    def test_the_work_is_checked_and_done_on_the_first_attempt(self):
        self.b.submit("t", "p", repo="demo")
        self.go("worker", "did it", json.dumps(self.REQUEST))
        job = self.b.job(1)
        self.assertEqual((job["state"], job["attempt"], job["writes"]), ("checking", 1, "[]"))
        self.go("checker", '{"verdict": "pass"}')
        prompt, writes = self.seen[-1]
        self.assertEqual(writes, "[]")
        self.assertIn(gate.NO_PR, prompt)
        self.assertIn(runner.NO_PR_CHECK, prompt)
        job = self.b.job(1)
        self.assertEqual((job["state"], job["attempt"]), ("done", 1))
        self.assertEqual(job["result"].count(gate.NO_PR), 1)
        self.assertEqual(self.b.db.execute("SELECT count(*) FROM writes").fetchone()[0], 0)
        self.assertIn(gate.NO_PR, [row[2] for row in self.b.db.execute("SELECT * FROM events WHERE job = 1")])

    def test_the_dispatcher_is_told_in_its_outcomes(self):
        self.b.submit("goal", "p", kind="plan", repo="demo")
        self.go("dispatcher", json.dumps({"jobs": [{"title": "one", "prompt": "p1"}]}))
        self.go("worker", "did it", json.dumps(self.REQUEST))
        self.go("checker", '{"verdict": "pass"}')
        self.assertIn(gate.NO_PR, [one["text"] for one in self.b.outcomes(1)][0])

    def test_bad_requests_still_fail_the_attempt(self):
        for raw in ('[{"action": "gmail.send"}]', json.dumps(self.REQUEST * 2), "{", '"x"'):
            self.b.submit("t", "p", repo="demo")
            self.go("worker", "did it", raw)
            self.assertEqual(self.b.job(self.b.db.execute("SELECT max(id) FROM jobs").fetchone()[0])["state"],
                             "queued", raw)

    def test_the_broker_skips_a_request_the_runner_sealed(self):
        self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        sealed = {**self.REQUEST[0], "head": "a" * 40, "changes": "1 0 a"}
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[sealed])
        self.assertEqual((self.b.job(1)["state"], self.b.job(1)["writes"]), ("checking", "[]"))
        self.assertIn(gate.NO_PR, self.b.job(1)["result"])

    def test_the_checker_is_told_only_when_there_is_no_destination(self):
        check = {"id": 2, "kind": "check", "parent": 1, "repo": "demo", "needs": "[]", "prompt": "p"}
        ask = lambda op, **args: {"result": "did it"} if op == "job" else []  # noqa: E731
        bare = config.parse({**RAW, "name": "alpha", "github": {}})
        self.assertIn(runner.NO_PR_CHECK, runner.prompt_for(bare, check, ask))
        self.assertNotIn(runner.NO_PR_CHECK, runner.prompt_for(self.realm_with_github(), check, ask))
        self.assertNotIn(runner.NO_PR_CHECK, runner.prompt_for(bare, {**check, "kind": "work"}, ask))
        self.assertIn(runner.NO_PR_CHECK, runner.prompt_for(bare, {**check, "repo": ""}, ask))

    def realm_with_github(self):
        return config.parse({**RAW, "name": "alpha", "github": {"demo": "octocat/demo"}})


class WindowTitleTest(RealmCase):
    def test_titles(self):
        def title(name, **efforts):
            return launcher.window_title(config.parse({**RAW, "name": "p6", "efforts": efforts}), name)

        self.assertEqual(title("worker1", worker="high"), "p6 (worker) 1 [sonnet-5-5/high]")
        self.assertEqual(title("worker1"), "p6 (worker) 1 [sonnet-5-5/default]")
        self.assertEqual(title("checker12", checker="xhigh"), "p6 (checker) 12 [opus-5-5/xhigh]")
        self.assertEqual(title("search.worker2", worker="low"), "p6 (worker) 2 [sonnet-5-5/low] search")
        self.assertEqual(title("v2-api9.dispatcher1"), "p6 (dispatcher) 1 [opus-5-6/default] v2-api9")
        self.assertEqual(title("top", worker="high"), "p6 (control)")


class WindowsTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        self.calls = []
        self.w = launcher.Windows(self.realm, run=lambda *a: self.calls.append(a) or "42")

    def test_only_closes_windows_it_opened(self):
        self.w.open("worker1", "/x/fleet worker alpha worker1 worker")
        with self.assertRaises(KeyError):
            self.w.close("someone-else")
        self.w.close("worker1")
        self.assertEqual(self.calls[-1], (launcher.CLOSE, 42))
        self.assertEqual(self.w.all(), {})

    def test_title_goes_to_osascript_as_an_argument(self):
        self.w.open("search.worker1", "/x/fleet worker alpha search.worker1 worker")
        script, title, *_ = self.calls[-1]
        self.assertEqual(title, "alpha (worker) 1 [sonnet-5-5/default] search")
        self.assertNotIn("alpha", script)
        self.assertEqual(self.w.all(), {"search.worker1": 42})

    def test_refuses_shell_tricks(self):
        for bad in ("x; rm -rf y", "x $(y)", "x\ny", "x\n", 'x "y"'):
            with self.assertRaises(ValueError):
                self.w.open("worker1", bad)
        self.assertEqual(self.calls, [])

class ResumeTest(FlowTest):
    """A retry starts from the last saved attempt."""

    def go(self, role, reply, ok=True, save=pack, run=None):
        def fake(realm, job, box, ask, token):
            files = {p.name for p in (box / "work").iterdir()}
            self.seen.append((runner.prompt_for(realm, job, ask), files))
            (box / "work" / f"try{job['attempt']}").write_text("x")
            return ok, reply, 0.5, "sess"
        return runner.step(self.realm, f"{role}1", role, self.ask, "", wait=0, run=run or fake, save=save)

    def failed_check(self):
        self.b.submit("t", "p", repo="demo")
        self.go("worker", "x")
        self.go("checker", '{"verdict": "fail", "reason": "typo"}')

    def broke(self, *attempts):
        for n in attempts:
            handover.archive_of(self.realm.state / "jobs" / f"1.{n}").write_bytes(b"not a tar")

    def stop(self, save=pack):
        stop = runner.BudgetStop("stopped at the $2.00 job budget before it finished (spent $2.03)")

        def fake(realm, job, box, ask, token):
            (box / "work" / f"try{job['attempt']}").write_text("x")
            return False, stop, 2.03, ""
        self.go("worker", "", save=save, run=fake)

    def test_the_second_attempt_sees_the_first_and_is_told_so(self):
        self.failed_check()
        self.go("worker", "y")
        first, second = self.seen[0], self.seen[-1]
        self.assertNotIn("already holds", first[0])
        self.assertTrue({"a.txt", "try1", ".git"} <= second[1])
        self.assertIn("checker said: typo", second[0])
        self.assertIn("already holds the work of attempt 1", second[0])
        self.assertIn("../requests is empty", second[0])

    def test_after_a_budget_stop_the_checkers_reason_and_the_saved_work_remain(self):
        self.failed_check()
        self.stop()
        self.go("worker", "z")
        prompt, files = self.seen[-1]
        self.assertTrue({"try1", "try2"} <= files)
        self.assertLess(prompt.index("checker said: typo"), prompt.index("stopped at the $2.00"))
        self.assertIn("attempt 2", prompt)

    def test_when_saving_the_stopped_attempt_fails_attempt_one_is_used(self):
        self.failed_check()
        self.stop(save=mock.Mock(side_effect=OSError("disk")))
        self.assertIn("job budget", self.b.job(1)["feedback"])
        self.go("worker", "z")
        prompt, files = self.seen[-1]
        self.assertIn("try1", files)
        self.assertNotIn("try2", files)
        self.assertIn("already holds the work of attempt 1", prompt)
        self.assertIn("checker said: typo", prompt)

    def test_any_failed_run_is_saved_and_raises_no_budget_alert(self):
        def killed(realm, job, box, ask, token):
            (box / "work/try2").write_text("x")
            return False, "Claude stopped early (exit -15)", 0.5, ""
        self.failed_check()
        self.go("worker", "", run=killed)
        self.go("worker", "z")
        prompt, files = self.seen[-1]
        self.assertTrue({"try1", "try2"} <= files)
        self.assertIn("already holds the work of attempt 2", prompt)
        self.assertIn("Claude stopped early (exit -15)", prompt)
        self.assertEqual([a for a in self.b.alerts() if a["kind"] == "jobbudget"], [])

    def test_a_run_that_raises_is_not_saved(self):
        self.b.submit("t", "p")
        save = mock.Mock()
        self.go("worker", "", save=save, run=mock.Mock(side_effect=OSError("no box")))
        save.assert_not_called()
        self.assertIn("could not run: no box", self.b.job(1)["feedback"])

    def test_when_saving_a_failed_run_fails_its_reason_stays(self):
        bad = mock.Mock(side_effect=OSError("disk"))
        self.b.submit("t", "p")
        self.go("worker", "", save=bad, run=lambda *a: (False, "Claude stopped early (exit -15)", 0.5, ""))
        self.assertEqual(bad.call_count, 1)
        self.assertIn("stopped early", self.b.job(1)["feedback"])

    def test_a_broken_archive_falls_back_to_an_older_one_and_then_to_a_fresh_start(self):
        self.failed_check()
        self.go("worker", "y")
        self.go("checker", '{"verdict": "fail", "reason": "again"}')
        self.broke(2)
        self.go("worker", "z")
        self.assertIn("already holds the work of attempt 1", self.seen[-1][0])
        self.assertIn("try1", self.seen[-1][1])
        self.assertNotIn("try2", self.seen[-1][1])

    def test_with_every_archive_broken_it_starts_fresh(self):
        self.failed_check()
        self.go("worker", "y")
        self.go("checker", '{"verdict": "fail", "reason": "again"}')
        self.broke(1, 2)
        self.go("worker", "z")
        prompt, files = self.seen[-1]
        self.assertEqual(files, {"a.txt", ".git"})
        self.assertNotIn("already holds", prompt)

    def test_a_restored_exclude_file_that_is_a_link_is_not_written_through(self):
        victim = self.tmp / "victim"
        self.b.submit("t", "p", repo="demo")

        def plant(realm, job, box, ask, token):
            exclude = box / "work/.git/info/exclude"
            exclude.unlink()
            exclude.symlink_to(victim)
            return True, "x", 0.1, ""
        self.go("worker", "x", run=plant)
        self.go("checker", '{"verdict": "fail", "reason": "typo"}')
        self.go("worker", "y")
        self.assertFalse(victim.exists())
        self.assertIn("already holds", self.seen[-1][0])

    def test_the_github_base_file_comes_along_and_is_needed(self):
        old, new = self.realm.state / "jobs/4.1", self.realm.state / "jobs/4.2"
        for box in (old, new):
            for part in ("work", "requests"):
                (box / part).mkdir(parents=True)
        (old / "work/f").write_text("1")
        pack(self.realm, old)
        realm = mock.Mock(state=self.realm.state, github={"demo": {}})
        job = {"id": 4, "attempt": 2, "repo": "demo"}
        self.assertEqual(runner.resume(realm, job, new, new / "work"), 0)  # no base file: not usable
        self.assertTrue((new / "work").is_dir())
        change.beside(old, "base").write_text("abc")
        (new / "work").rmdir()
        (new / "work").mkdir()
        self.assertEqual(runner.resume(realm, job, new, new / "work"), 1)
        self.assertEqual(change.beside(new, "base").read_text(), "abc")
        self.assertEqual((new / "work/f").read_text(), "1")

    def test_an_archive_left_by_an_earlier_use_of_the_id_is_removed(self):
        box = self.realm.state / "jobs/1.1"
        box.mkdir(parents=True)
        handover.archive_of(box).write_bytes(b"old")
        self.b.submit("t", "p")
        self.go("worker", "x")
        self.assertNotEqual(handover.archive_of(box).read_bytes(), b"old")


class BudgetReasonTest(FlowTest):
    def run_with(self, event, code=1):
        self.b.submit("t", "p")
        job = self.b.claim("w", "worker")
        box = self.realm.state / "box"
        box.mkdir(parents=True)
        line = json.dumps(event).replace("'", "")

        def fake(realm, box, argv, token, web, **how):
            return subprocess.Popen(["sh", "-c", f"cat >/dev/null; echo '{line}'; exit {code}"], **how)

        with mock.patch.object(runner.sandbox, "popen", fake), \
                mock.patch.object(runner.sandbox.shutil, "which", lambda name: "/bin/echo"):
            return runner.run_claude(self.realm, job, box, self.ask, "")

    def test_roles_ask_for_small_standalone_pull_requests(self):
        for name in ("dispatcher", "worker", "checker"):
            text = (runner.ROLES / f"{name}.md").read_text()
            self.assertIn("400 lines", text, name)
            self.assertIn("stand", text, name)

    def test_a_budget_stop_is_named_and_flagged(self):
        ok, why, cost, _ = self.run_with({"type": "result", "subtype": "error_max_budget_usd", "is_error": True,
                                          "errors": [], "total_cost_usd": 2.03, "session_id": "s"})
        self.assertEqual((ok, cost), (False, 2.03))
        self.assertEqual(why, "stopped at the $2.00 job budget before it finished (spent $2.03)")
        self.assertIsInstance(why, runner.BudgetStop)

    def test_other_endings_without_text_say_what_they_were(self):
        ok, why, _, _ = self.run_with({"type": "result", "subtype": "error_during_execution", "is_error": True,
                                       "errors": ["no tool"], "total_cost_usd": 0.1})
        self.assertFalse(ok)
        self.assertIn("error_during_execution; no tool", why)
        self.assertNotIsInstance(why, runner.BudgetStop)


if __name__ == "__main__":
    unittest.main()
