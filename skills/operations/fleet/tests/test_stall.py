"""A stalled job is looked into by the dispatcher of its group, and nobody else."""
import json
import time

from .helpers import RAW, RealmCase

from fleet import broker, config

PLAN = json.dumps({"jobs": [{"title": "Do it", "prompt": "p"}]})


class StallCase(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "lookups": ["gcal"], "gws_config": str(self.tmp / "g"),
                                   "day_budget_usd": 1000})
        self.b = broker.Broker(self.realm)
        self.addCleanup(self.b.db.close)

    def plan_out(self, epic, steps=PLAN):
        self.b.submit("G", "p", kind="plan")
        route = self.b.claim("g", "dispatcher")
        self.b.finish(route["id"], route["lease"], True,
                      json.dumps({"epics": [{"epic": epic, "title": "T", "prompt": "p"}]}))
        job = self.b.claim("d", "dispatcher", epic=epic)
        self.b.finish(job["id"], job["lease"], True, steps)

    def stall(self, role="worker", epic=""):
        job = self.b.claim("w", role, epic=epic)
        self.assertIsNotNone(job)
        self.b.reap(time.time() + 500)
        return job

    def looks(self):
        return [dict(r) for r in self.b.db.execute("SELECT * FROM jobs WHERE kind = 'stall' ORDER BY id")]


class GroupTest(StallCase):
    def test_an_epics_job_goes_to_that_epics_dispatcher(self):
        self.plan_out("search")
        job = self.stall(epic="search")
        (look,) = self.looks()
        self.assertEqual(look["epic"], "search")
        self.assertIn(f"#{job['id']} work", look["prompt"])
        self.assertIsNone(self.b.claim("c", "dispatcher", epic=""))
        self.assertEqual(self.b.claim("s", "dispatcher", epic="search")["id"], look["id"])
        self.assertEqual(self.b.job(job["id"])["state"], "queued")

    def test_a_job_outside_any_epic_goes_to_the_central_dispatcher(self):
        self.b.db.execute("INSERT INTO jobs (kind, title, prompt, state, created) VALUES ('lookup', 't', 'p',"
                          " 'queued', 1)")
        self.b.claim("r", "reader")
        self.b.reap(time.time() + 500)
        self.assertEqual([one["epic"] for one in self.looks()], [""])

    def test_a_lookup_finds_its_goals_epic(self):
        self.plan_out("search", json.dumps({"jobs": [{"title": "L", "prompt": "x", "kind": "lookup",
                                                      "source": "gcal"}]}))
        job = self.stall("reader")
        self.assertEqual(self.b.job(job["id"])["epic"], "")
        self.assertEqual([one["epic"] for one in self.looks()], ["search"])

    def test_several_stalls_in_one_sweep_make_one_look_for_each_group(self):
        steps = json.dumps({"jobs": [{"title": f"J{i}", "prompt": "p"} for i in range(3)]})
        self.plan_out("search", steps)
        for _ in range(3):
            self.b.claim("w", "worker", epic="search")
        self.b.reap(time.time() + 500)
        (look,) = self.looks()
        self.assertIn("3 job(s) went silent", look["prompt"])
        self.assertEqual(len(self.b.db.execute("SELECT * FROM stalls").fetchall()), 3)

    def test_a_look_that_stalls_gets_no_look(self):
        self.plan_out("search")
        self.stall(epic="search")
        self.stall("dispatcher", "search")
        self.assertEqual(len(self.looks()), 1)
        self.assertEqual(self.looks()[0]["state"], "failed")


class FindingTest(StallCase):
    def look(self, reply):
        self.plan_out("search")
        job = self.stall(epic="search")
        look = self.b.claim("s", "dispatcher", epic="search")
        self.b.finish(look["id"], look["lease"], True, reply)
        return job, look

    def test_a_cause_is_kept_and_shown_for_the_job(self):
        job, look = self.look('{"cause": "the Mac slept"}')
        self.assertEqual(self.b.findings(job["id"]),
                         [{"attempt": 1, "look": look["id"], "state": "done", "cause": "the Mac slept"}])

    def test_a_reply_without_a_cause_ends_the_look_quietly(self):
        job, look = self.look("no idea")
        (one,) = self.b.findings(job["id"])
        self.assertEqual((one["state"], one["cause"]), ("failed", ""))

    def test_main_hears_nothing_of_a_look(self):
        self.look('{"cause": "x"}')
        texts = [r[0] for r in self.b.db.execute("SELECT text FROM alerts")]
        self.assertEqual([t for t in texts if "stall" in t or "#3" in t], [])

    def test_a_look_is_never_retried_and_never_tries_twice(self):
        self.plan_out("search")
        self.stall(epic="search")
        look = self.b.claim("s", "dispatcher", epic="search")
        self.b.finish(look["id"], look["lease"], False, "crashed")
        self.assertEqual(self.b.job(look["id"])["state"], "failed")
        with self.assertRaises(broker.Refused):
            self.b.retry(look["id"])
