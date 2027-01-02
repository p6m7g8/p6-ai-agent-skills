"""A planned job may continue a failed work job of its goal: it starts from that job's files and reasons."""
import json
import sqlite3
from unittest import mock

from . import test_flow as flow

from .helpers import EpicBroker
from fleet import broker, change, handover, ledger, runner


def jobs(*steps):
    return json.dumps({"jobs": [{"title": "t", "prompt": "p", **step} for step in steps]})


class PlanTest(flow.FlowTest):
    def goal(self):
        """A goal being planned, with jobs in every state around it."""
        goal = self.b.submit("g", "p", kind="plan", repo="demo")
        mine = self.b.claim("t", "dispatcher")
        self.assertEqual(mine["id"], goal)
        other = self.b._add("plan", "o", "p", state="done")
        add = lambda kind, state, parent=goal, **more: self.b._add(kind, "t", "p", parent=parent, state=state, **more)
        ids = {"failed": add("work", "failed"), "done": add("work", "done"), "cancelled": add("work", "cancelled"),
               "review": add("work", "review"), "research": add("research", "failed"),
               "other": add("work", "failed", parent=other), "taken": add("work", "failed")}
        add("work", "queued", continues=ids["taken"])
        return mine, ids

    def plan(self, make):
        mine, ids = self.goal()
        self.b.finish(mine["id"], mine["lease"], True, make(ids), 0.1)
        return mine["id"], ids

    def refused(self, make, *words):
        goal, _ = self.plan(make)
        feedback = self.b.job(goal)["feedback"]
        for word in words:
            self.assertIn(word, feedback)
        self.assertEqual(self.b.job(goal)["state"], "queued")
        self.b.cancel(goal)

    def test_a_failed_work_job_of_the_goal_can_be_continued(self):
        goal, ids = self.plan(lambda ids: jobs({"continues": f"#{ids['failed']}"}, {}))
        new = self.b.outcomes(goal)[-2:]
        self.assertEqual([j["continues"] for j in new], [ids["failed"], None])
        self.assertEqual(self.b.job(new[0]["id"])["needs"], "[]")

    def test_everything_else_is_refused_with_a_reason(self):
        for name, state in (("done", "done"), ("cancelled", "cancelled"), ("review", "review")):
            with self.subTest(name):
                self.refused(lambda ids: jobs({"continues": f"#{ids[name]}"}), f"is {state}", "only a failed job")
        with self.subTest("not a work job, or not this goal's"):
            self.refused(lambda ids: jobs({"continues": f"#{ids['research']}"}), "not a work job this goal planned")
            self.refused(lambda ids: jobs({"continues": f"#{ids['other']}"}), "not a work job this goal planned")
            self.refused(lambda ids: jobs({"continues": "#9999"}), "not a work job this goal planned")
        with self.subTest("the step must be work"):
            self.refused(lambda ids: jobs({"kind": "research", "continues": f"#{ids['failed']}"}), "must be a work job")
        with self.subTest("wrong types"):
            for bad in (7, None, ["#2"], "2", "#0", "#1x", {"id": 2}):
                self.refused(lambda ids: jobs({"continues": bad}), "continues must be")
        with self.subTest("an earlier job already continues it"):
            self.refused(lambda ids: jobs({"continues": f"#{ids['taken']}"}), "already continues", "continue #")
        with self.subTest("two steps of one plan"):
            self.refused(lambda ids: jobs(*[{"continues": f"#{ids['failed']}"}] * 2), "only one may")


class ContinueTest(flow.FlowTest):
    def go(self, role, reply="", ok=True, save=flow.pack):
        def fake(realm, job, box, ask, token):
            files = {p.name for p in (box / "work").iterdir()}
            self.seen.append((runner.prompt_for(realm, job, ask), files, job.get("resumed_job"), job.get("resumed")))
            (box / "work" / f"j{job['id']}a{job['attempt']}").write_text("x")
            return ok, reply, 0.5, ""
        return runner.step(self.realm, f"{role}1", role, self.ask, "", wait=0, run=fake, save=save)

    def fail(self, word):
        for n in range(1, broker.MAX_ATTEMPTS + 1):
            self.go("worker", f"{word}{n}", ok=False)

    def first(self):
        """Goal 1 planned job 2, which failed, and then planned job 3 to continue it."""
        self.b.submit("g", "p", kind="plan", repo="demo")
        self.go("dispatcher", jobs({}))
        self.fail("boom")
        self.go("dispatcher", jobs({"continues": "#2"}))

    def three(self):
        self.first()
        self.fail("bad")
        self.go("dispatcher", jobs({"continues": "#3"}))

    def test_a_continued_job_starts_with_the_files_and_reasons_of_the_failed_one(self):
        self.first()
        self.go("worker", "fine")
        prompt, files, owner, attempt = self.seen[-1]
        self.assertTrue({"a.txt", "j2a1", "j2a2", "j2a3"} <= files)
        self.assertNotIn(".needs", files)
        self.assertEqual((owner, attempt), (2, 3))
        self.assertIn("attempt 3 of job #2 (a failed job this one continues)", prompt)
        self.assertLess(prompt.index("#2 attempt 1: boom1"), prompt.index("#2 attempt 3: boom3"))
        self.assertEqual(self.b.job(3)["needs"], "[]")
        self.go("checker", '{"verdict": "pass"}')
        self.assertEqual(self.b.job(3)["state"], "done")

    def test_after_its_own_first_attempt_leaves_no_archive_the_failed_job_is_used_again(self):
        self.first()
        self.go("worker", "bad", ok=False, save=mock.Mock(side_effect=OSError("disk")))
        self.go("worker", "fine")
        prompt, files, owner, attempt = self.seen[-1]
        self.assertTrue({"j2a3", "a.txt"} <= files)
        self.assertNotIn("j3a1", files)
        self.assertIn("attempt 3 of job #2", prompt)
        self.assertIn("#2 attempt 3: boom3", prompt)
        self.assertIn("- attempt 1: bad", prompt)

    def test_a_chain_of_three_carries_every_file_and_reason_oldest_first(self):
        self.three()
        self.assertEqual(self.b.claim("t", "worker")["chain"], [[3, 3], [2, 3]])
        self.b.db.execute("UPDATE jobs SET state = 'queued', attempt = 0 WHERE id = 4")
        self.go("worker", "fine")
        prompt, files, owner, attempt = self.seen[-1]
        self.assertTrue({"j2a1", "j3a3"} <= files)
        self.assertEqual((owner, attempt), (3, 3))
        order = [prompt.index(text) for text in ("#2 attempt 1: boom1", "#2 attempt 3: boom3", "#3 attempt 1: bad1",
                                                 "#3 attempt 3: bad3")]
        self.assertEqual(order, sorted(order))

    def test_a_broken_archive_falls_back_to_an_older_attempt_and_then_an_older_job(self):
        self.three()
        jobs_dir = self.realm.state / "jobs"
        handover.archive_of(jobs_dir / "3.3").write_bytes(b"not a tar")
        self.go("worker", "x", ok=False)
        self.assertEqual(self.seen[-1][2:], (3, 2))
        self.assertIn("j3a2", self.seen[-1][1])
        self.assertNotIn("j3a3", self.seen[-1][1])
        for n in (1, 2):
            handover.archive_of(jobs_dir / f"3.{n}").write_bytes(b"not a tar")
        self.go("worker", "x", ok=False)
        self.assertEqual(self.seen[-1][2:], (2, 3))
        self.assertNotIn("j3a2", self.seen[-1][1])

    def test_the_github_base_file_is_carried_from_the_job_that_had_it(self):
        old, new = self.realm.state / "jobs/4.1", self.realm.state / "jobs/5.1"
        for box in (old, new):
            for part in ("work", "requests"):
                (box / part).mkdir(parents=True)
        (old / "work/f").write_text("1")
        change.beside(old, "run").write_text("0")
        realm, save = mock.Mock(state=self.realm.state, github={"demo": {}}), mock.Mock(side_effect=flow.pack)
        job = {"id": 5, "attempt": 1, "repo": "demo", "chain": [[4, 1]]}
        self.assertEqual(runner.resume(realm, job, new, new / "work", save), 0)
        change.beside(old, "base").write_text("abc")
        self.assertEqual(runner.resume(realm, job, new, new / "work", save), 1)
        self.assertEqual((change.beside(new, "base").read_text(), (new / "work/f").read_text()), ("abc", "1"))
        self.assertEqual((job["resumed_job"], job["resumed"]), (4, 1))

    def test_a_dispatcher_is_told_which_failed_jobs_can_be_continued(self):
        self.b.submit("g", "p", kind="plan", repo="demo")
        self.go("dispatcher", jobs({}))
        self.fail("boom")
        told = "\n".join(runner.progress(self.b.job(1), self.b.outcomes(1)))
        self.assertIn('#2 work failed: t [can be continued: write "continues": "#2"', told)
        self.go("dispatcher", jobs({"continues": "#2"}))
        self.assertNotIn("can be continued", "\n".join(runner.progress(self.b.job(1), self.b.outcomes(1))))

    def test_a_reason_is_never_shown_twice(self):
        rows = [{"id": 2, "attempt": 3, "feedback": "same", "reasons": "[]"},
                {"id": 3, "attempt": 3, "feedback": "same",
                 "reasons": '[{"attempt": 1, "text": "other", "by": "checker"}]'}]
        self.assertEqual([(one["job"], one["text"]) for one in broker.history(rows)], [(2, "same"), (3, "other")])

    def test_every_keeps_a_repeated_reason_with_its_newest_job(self):
        rows = [{"id": 2, "attempt": 3, "feedback": "same", "reasons": "[]"},
                {"id": 3, "attempt": 3, "feedback": "same", "reasons": "[]"}]
        self.assertEqual([one["job"] for one in broker.history(rows, every=True)], [2, 3])

    def test_an_old_ledger_gains_the_column(self):
        self.b.db.close()
        db = sqlite3.connect(self.realm.db, isolation_level=None)
        db.execute("ALTER TABLE jobs DROP COLUMN continues")
        db.execute("PRAGMA user_version = 6")
        db.close()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.assertEqual(self.b.db.execute("PRAGMA user_version").fetchone()[0], ledger.VERSION)
        self.b.submit("t", "p")
        self.assertIsNone(self.b.job(1)["continues"])
