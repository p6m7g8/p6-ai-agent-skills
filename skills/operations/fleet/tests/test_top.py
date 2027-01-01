import curses
import time
from unittest import mock

from .helpers import RealmCase

from fleet import broker, ledger, look, top


class TopTest(RealmCase):
    def test_a_realm_never_started_says_so(self):
        with self.assertRaisesRegex(ledger.VersionError, "never been started"):
            top.snapshot(self.realm)

    def test_view_shows_trouble_first_and_spots_dead_workers(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        for title in ("first", "second\x1b[31m"):
            b.submit(title, "p")
        b.hello("worker1", "worker", 999)
        b.claim("worker1", "worker")
        snap = top.snapshot(self.realm, is_alive=lambda pid: False)
        lines, jobs, _ = top.render(self.realm, snap, 100)
        self.assertEqual(jobs[0]["state"], "stalled")
        self.assertTrue(all(len(text) < 100 and "\x1b" not in text for _, text in lines))
        snap = top.snapshot(self.realm, now=time.time() + 90, is_alive=lambda pid: True)
        self.assertEqual({j["state"] for j in snap["jobs"]}, {"stalled", "queued"})

    def test_cost_per_job_counts_only_today(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        for title in ("old", "new"):
            b.submit(title, "p")
        for title, when in (("old", 1), ("new", time.time())):
            b.db.execute("UPDATE jobs SET state = 'done', finished = ? WHERE title = ?", (when, title))
        b.db.execute("INSERT INTO spend (ts, usd) VALUES (?, 3)", (time.time(),))
        lines = top.render(self.realm, top.snapshot(self.realm), 100)[0]
        self.assertIn("$3.00 per job finished today", lines[2][1])

    def test_top_only_reads_and_binds_no_key_that_acts(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("goal", "p")
        b.hello("worker1", "worker", 1)
        b.claim("worker1", "worker")

        def dump():
            return [list(map(tuple, b.db.execute(f"SELECT * FROM {t}"))) for t in ("jobs", "events", "writes", "spend")]

        before = dump()
        top.render(self.realm, top.snapshot(self.realm, is_alive=lambda pid: True), 100)
        self.assertEqual(dump(), before)
        keys, calls = [], []

        class Screen:
            def getmaxyx(self):
                return 30, 100

            def getch(self):
                return (keys or [ord("q")]).pop(0)

            def __getattr__(self, name):
                return lambda *a, **k: None

        class Windows:
            def focus(self, name):
                calls.append(name)

        keys[:] = [ord(c) for c in "sasasa"] + [curses.KEY_DOWN, curses.KEY_UP, 10, ord("q")]
        with mock.patch.object(curses, "curs_set"), mock.patch.object(curses, "has_colors", return_value=False), \
                mock.patch.object(curses, "use_default_colors"), \
                mock.patch.object(curses, "init_pair"), mock.patch.object(curses, "color_pair", return_value=0):
            top._screen(Screen(), self.realm, Windows(), 0)
        self.assertEqual(dump(), before)  # no key submitted, accepted, retried, or decided anything
        self.assertEqual(calls, ["worker1"])  # the only action is to go to a window

    def test_selected_job_stays_on_the_screen(self):
        lines = list(range(40))
        self.assertEqual(top.scroll(lines, 5, 3, 20), (lines, 8))
        shown, row = top.scroll(lines, 5, 30, 20)
        self.assertEqual((shown[:5], shown[row], row), (lines[:5], 35, 19))

    def test_view_says_why_each_queued_job_waits(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        one = b.submit("first", "p")
        b.submit("second", "p", needs=[one])
        snap = top.snapshot(self.realm)
        self.assertEqual({j["id"]: j["why"] for j in snap["jobs"]}, {1: "no worker running", 2: "needs #1"})
        text = "\n".join(t for _, t in top.render(self.realm, snap, 120)[0])
        self.assertIn("[no worker running] first", text)
        b.hello("worker1", "worker", 1, epic="other")
        self.assertEqual(top.snapshot(self.realm, is_alive=lambda pid: True)["jobs"][1]["why"], "no worker running")

    def _finished(self, b, state, title, when, cost=0.5):
        job = b.submit(title, "p")
        b.db.execute("UPDATE jobs SET state = ?, finished = ?, cost = ? WHERE id = ?", (state, when, cost, job))

    def test_finished_jobs_go_to_recent_and_the_rest_stay_in_the_table(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        now = time.time()
        for n in range(8):
            self._finished(b, "done" if n % 2 else "cancelled", f"old{n}", now - 100 * (8 - n))
        self._finished(b, "failed", "broken", now)
        snap = top.snapshot(self.realm)
        lines, jobs, first = top.render(self.realm, snap, 120)
        self.assertEqual([j["title"] for j in jobs], ["broken"])
        self.assertIn("broken", lines[first][1])
        recent = [t for _, t in lines[first + 1 :] if " 0.50  old" in t]
        self.assertEqual(len(recent), 5)
        self.assertIn("old7", recent[0])  # newest finish first
        self.assertRegex(recent[0], r"done .*1m ago +\$\s+0\.50")
        everything = top.render(self.realm, snap, 120, everything=True)[0]
        self.assertEqual(sum(" 0.50  old" in t for _, t in everything), 8)

    def test_meter_with_no_budget_and_over_budget(self):
        self.assertEqual(look.meter(0, 0, 4, False), ("[....]", "no budget", "good"))
        self.assertEqual(look.meter(5, 0, 4, True), ("▕████▏", "no budget", "bad"))
        self.assertEqual(look.meter(15, 10, 4, False), ("[####]", "150%", "bad"))
        self.assertEqual(look.meter(7, 10, 10, False)[2], "warn")

    def test_wide_characters_keep_lines_inside_the_width(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("日本語のタイトル 🚀🚀🚀 " * 5, "p")
        self._finished(b, "done", "完了 ✅ " * 20, time.time())
        snap = top.snapshot(self.realm)
        for size in (120, 40, 12, 2):
            for fancy in (False, True):
                for _, text in top.render(self.realm, snap, size, fancy=fancy, tick=3, height=10)[0]:
                    self.assertLessEqual(look.width(text), size - 1, text)
        self.assertEqual(look.width(look.fit("日本語", 5)), 5)

    def test_selection_is_right_with_no_jobs_and_with_many(self):
        snap = {"now": time.time(), "jobs": [], "events": [], "workers": [], "spent": 0, "done": 0, "writes": []}
        self.assertEqual(top.render(self.realm, snap, 80)[1], [])
        lines = list(range(10))
        self.assertEqual(top.scroll(lines, 3, -1, 5), (lines, -1))
        shown, row = top.scroll(lines, 3, 6, 6)
        self.assertEqual(shown[row], 9)
