"""`fleet top`: the REQUESTS queue and the ETA of a running job."""
import time

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, top


class QueueTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def draw(self, now=None, width=120, cache=None):
        snap = top.snapshot(self.realm, now=now, is_alive=lambda pid: True, cache=cache)
        return snap, "\n".join(t for _, t in top.render(self.realm, snap, width)[0])

    def set(self, job, **fields):
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.b.db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job))

    def test_requests_are_in_the_order_received_and_leave_out_held_and_ended_ones(self):
        goal = self.b.submit("first goal", "p", kind="plan")
        direct = self.b.submit("direct job", "p")
        held = self.b.submit("from outside", "p")
        self.set(held, state="held")
        ended = self.b.submit("finished goal", "p", kind="plan")
        self.set(ended, state="done", finished=time.time())
        kid = [self.b.submit(f"kid{n}", "p") for n in range(3)]
        for n, one in enumerate(kid):
            self.set(one, parent=goal, state="done" if n == 0 else "queued", finished=time.time() if n == 0 else None)
        snap, text = self.draw()
        self.assertEqual([(q["n"], q["id"]) for q in snap["requests"]], [(1, goal), (2, direct)])
        self.assertIn("1. #1", text)
        self.assertIn("direct job", text)
        line = next(t for t in text.split("\n") if f"#{held} " in t and "ago" in t)
        self.assertNotRegex(line, r"\d\.")  # held is not a request, so its goal line has no queue number
        self.assertIn("from outside", text)  # but it stays on the screen
        self.assertNotIn("finished goal", text)
        self.assertEqual(text.count("first goal"), 1)  # a goal that does not run is not repeated under JOBS
        self.set(goal, state="queued")
        self.assertRegex(self.draw()[1], r"waits for its 3 jobs, 1 ended: first goal")

    def test_a_running_goal_says_planning_and_review_stays_while_a_failed_goal_ages_out(self):
        self.b.hello("dispatcher1", "dispatcher", 1)
        goal = self.b.submit("plan me", "p", kind="plan")
        self.b.claim("dispatcher1", "dispatcher")
        text = self.draw()[1]
        self.assertIn("planning now", text)  # the goal's line; its own row has the title, once
        self.assertEqual(text.count("plan me"), 1)
        self.set(goal, state="review", finished=time.time() - 99999)
        text = self.draw()[1]
        self.assertIn("needs you: review", text)
        self.assertEqual(text.count("plan me"), 1)
        now = time.time()
        self.set(goal, state="failed", finished=now)
        self.assertNotIn("REQUESTS", self.draw(now + 5)[1])  # a failed goal is in the jobs section only
        self.assertIn("plan me", self.draw(now + 5)[1])  # visible as a failed job
        self.assertNotIn("plan me", self.draw(now + 11)[1])

    def finish_runs(self, durations, model="m1"):
        for n, seconds in enumerate(durations):
            job = self.b.submit(f"old{n}", "p")
            at = 1000.0 + n * 100
            self.set(job, state="done", model=model, finished=at + seconds + 500)
            self.b.db.execute("INSERT INTO events VALUES (?, ?, ?)", (at - 50, job, "queued"))
            self.b.db.execute("INSERT INTO events VALUES (?, ?, ?)", (at - 10, job, "started by worker9"))  # lost run
            self.b.db.execute("INSERT INTO events VALUES (?, ?, ?)", (at, job, "started by worker1"))
            self.b.db.execute("INSERT INTO events VALUES (?, ?, ?)", (at + seconds, job, "waiting for a checker"))
            self.b.db.execute("INSERT INTO events VALUES (?, ?, ?)", (at + seconds + 500, job, "done"))  # a long check

    def running(self, model="m1"):
        self.b.hello("worker1", "worker", 1)
        job = self.b.submit("now running", "p")
        self.set(job, parent=99)
        self.b.claim("worker1", "worker")
        self.set(job, model=model)
        return job

    def test_eta_needs_three_runs_and_says_late_never_negative(self):
        job = self.running()
        self.finish_runs([100, 200])
        started = time.time()
        self.assertNotIn("~", self.draw(started + 1)[1])  # too few runs: nothing
        self.finish_runs([300])  # 100, 200, 300 and the run times exclude the check wait
        self.assertEqual(top.typical(self.b.db, "work", "m1"), 200)
        self.set(job, started=started, beat=started + 99999)
        text = self.draw(started + 20)[1]
        self.assertRegex(text, r"~3m +worker1")  # 180 s left
        self.assertRegex(self.draw(started + 190)[1], r" ~1m +worker1")
        late = self.draw(started + 201)[1]
        self.assertRegex(late, r" late +worker1")
        self.assertNotRegex(late, r"~0|-\d+m")
        self.assertRegex(self.draw(started + 99999)[1], r" late +worker1")
        self.set(job, model="other")  # a different model has no basis
        self.assertNotRegex(self.draw(started + 20)[1], r"~\d|late")

    def test_eta_reads_only_a_bounded_number_of_runs_and_is_cached(self):
        self.finish_runs([10] * 30 + [1000])  # the newest 20 are 10 s or the one long run
        self.assertLessEqual(top.typical(self.b.db, "work", "m1"), 1000)
        cache = {}
        self.running()
        top.snapshot(self.realm, is_alive=lambda pid: True, cache=cache)
        self.assertEqual(len(cache), 1)
        key = next(iter(cache))
        cache[key] = (time.time(), 42.0)  # a fresh entry is used, not asked again
        self.assertEqual(top.snapshot(self.realm, is_alive=lambda pid: True, cache=cache)["jobs"][0]["usual"], 42.0)
