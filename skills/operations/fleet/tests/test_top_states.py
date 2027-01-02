"""What `fleet top` and `fleet status` call a job that the ledger stores as `queued`."""
import re
import time

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, look, top


class ShownStateTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def shown(self):
        return {j["id"]: j for j in top.snapshot(self.realm, is_alive=lambda pid: True)["jobs"]}

    def stored(self):
        return {r[0]: r[1] for r in self.b.db.execute("SELECT id, state FROM jobs")}

    def child(self, goal, title="t", needs=()):
        job = self.b.submit(title, "p", needs=needs)
        self.b.db.execute("UPDATE jobs SET parent = ? WHERE id = ?", (goal, job))
        return job

    def text(self, width=120):
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        return [t for _, t in top.render(self.realm, snap, width)[0]]

    def test_a_planned_goal_is_underway(self):
        goal = self.b.submit("goal", "p", kind="plan")
        self.child(goal)
        self.assertEqual(self.shown()[goal]["state"], "underway")

    def test_a_goal_with_nothing_planned_yet_is_queued(self):
        goal = self.b.submit("goal", "p", kind="plan")
        self.assertEqual(self.shown()[goal]["state"], "queued")

    def test_a_job_with_an_unfinished_need_waits_and_says_which(self):
        one = self.b.submit("one", "p")
        two = self.b.submit("two", "p", needs=[one])
        shown = self.shown()
        self.assertEqual((shown[one]["state"], shown[two]["state"]), ("queued", "waiting"))
        self.assertEqual(shown[two]["why"], f"needs #{one}")
        self.assertTrue(any(f"[needs #{one}] two" in t for t in self.text()))  # on its row, as a goal of its own
        self.child(self.b.submit("goal", "p", kind="plan"), "three", needs=[one])
        self.assertTrue(any(f"[needs #{one}] three" in t and "waiting" in t for t in self.text()))

    def test_a_job_behind_one_that_failed_waits(self):
        one = self.b.submit("one", "p")
        two = self.b.submit("two", "p", needs=[one])
        self.b.db.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (one,))
        shown = self.shown()
        self.assertEqual(shown[two]["state"], "waiting")
        self.assertTrue(shown[two]["why"].startswith("blocked"))

    def test_a_spent_day_budget_makes_ready_jobs_wait_and_goals_stay_underway(self):
        one = self.b.submit("one", "p")
        goal = self.b.submit("goal", "p", kind="plan")
        self.child(goal)
        self.b.db.execute("INSERT INTO spend (ts, usd) VALUES (?, ?)", (time.time(), self.realm.day_budget_usd))
        shown = self.shown()
        self.assertEqual((shown[one]["state"], shown[goal]["state"]), ("waiting", "underway"))
        self.assertEqual(shown[one]["why"], "day budget spent")

    def test_no_worker_alone_leaves_a_job_queued(self):
        one = self.b.submit("one", "p")
        snap = top.snapshot(self.realm)
        self.assertEqual((snap["jobs"][0]["state"], snap["jobs"][0]["why"]), ("queued", "no worker running"))
        self.assertEqual(snap["jobs"][0]["id"], one)

    def test_the_count_line_counts_each_state_and_the_ledger_is_unchanged(self):
        goal = self.b.submit("goal", "p", kind="plan")
        ready = self.b.submit("ready", "p")
        self.child(goal, "planned", needs=[ready])
        before = self.stored()
        counts = next(t for t in self.text() if t.lstrip().startswith("Jobs"))
        found = dict(re.findall(r"(\w+) (\d+)", counts))
        self.assertEqual(found, {"queued": "1", "underway": "1", "waiting": "1"})
        self.assertEqual(self.stored(), before)
        self.assertEqual(set(before.values()), {"queued"})

    def test_idle_workers_with_goals_under_way_and_a_chain_show_nothing_queued(self):
        self.b.hello("worker1", "worker", 1)
        self.b.hello("worker2", "worker", 2)
        first = self.b.submit("a", "p")
        second = self.b.submit("b", "p", needs=[first])
        third = self.b.submit("c", "p", needs=[second])
        goals = [self.b.submit(f"goal{n}", "p", kind="plan") for n in range(3)]
        for goal in goals:
            self.child(goal, needs=[third])
        self.b.db.execute("UPDATE jobs SET state = 'checking' WHERE id = ?", (first,))
        states = [j["state"] for j in self.shown().values()]
        self.assertNotIn("queued", states)
        self.assertEqual(sorted(states), ["checking"] + ["underway"] * 3 + ["waiting"] * 5)
        table = self.text()
        self.assertFalse(any(" queued " in t or " queued" in t.split("Jobs")[-1] for t in table))

    def test_both_symbol_tables_and_styles_know_the_new_states(self):
        for table in (look.FANCY, look.PLAIN):
            self.assertEqual(len({table[s] for s in top.ORDER}), len(top.ORDER))
            self.assertTrue({"underway", "waiting"} <= set(table))
        self.assertTrue(all(s.isascii() for s in look.PLAIN.values()))
        self.assertTrue({"underway", "waiting"} <= set(look.STYLE))
        self.assertTrue({"underway", "waiting"} <= set(top.ORDER))
        self.assertLessEqual(len("underway"), 9)
        self.assertEqual(len(set(top.ORDER.values())), len(top.ORDER) - 1)  # held and review share a rank
