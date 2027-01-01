"""Runs whole jobs through the broker with a fake Claude, plus the launcher."""
import json
import subprocess
import tarfile
import threading
import unittest
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import broker, config, handover, launcher, runner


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
        self.b = broker.Broker(self.realm)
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

    def test_output_that_is_not_an_event_is_ignored(self):
        self.assertEqual([runner.show(line) for line in ("[]", "5", "null", "{", '"x"')], [{}] * 5)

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

    def test_model_output_cannot_drive_the_terminal(self):
        out = []
        runner.show(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "hi\x1b]0;evil\x07"}]}}), out.append)
        self.assertEqual(out, ["hi]0;evil"])


class WindowTitleTest(RealmCase):
    def test_titles(self):
        def title(name, **efforts):
            return launcher.window_title(config.parse({**RAW, "name": "p6", "efforts": efforts}), name)

        self.assertEqual(title("worker1", worker="high"), "p6 (worker) 1 [sonnet-5-5/high]")
        self.assertEqual(title("worker1"), "p6 (worker) 1 [sonnet-5-5/default]")
        self.assertEqual(title("checker12", checker="xhigh"), "p6 (checker) 12 [opus-5-5/xhigh]")
        self.assertEqual(title("search.worker2", worker="low"), "p6 (worker) 2 [sonnet-5-5/low] search")
        self.assertEqual(title("v2-api9.dispatcher1"), "p6 (dispatcher) 1 [opus-5-6/default] v2-api9")
        self.assertEqual(title("top", worker="high"), "p6 (top)")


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


if __name__ == "__main__":
    unittest.main()
