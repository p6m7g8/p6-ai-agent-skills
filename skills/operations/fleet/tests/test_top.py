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
        self.assertEqual(jobs[0][0]["state"], "stalled")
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
        self.assertEqual([j[0]["title"] for j in jobs if j[3]], ["broken"])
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
        self.assertEqual(top.scroll(lines, 3, None, 12), (lines, None))
        self.assertEqual(top.scroll(lines, 3, (6, 7), 6), ([0, 1, 2, 5, 6, 9], (4, 5)))

    def _set(self, b, job, **fields):
        cols = ", ".join(f"{k} = ?" for k in fields)
        b.db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job))

    def _text(self, lines):
        return "\n".join(t for _, t in lines)

    def test_closed_workers_vanish_and_lost_ones_show_in_red(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        for name in ("closed", "opened", "holder", "live"):
            b.hello(name, "worker", 1 if name == "live" else 999)
        b.submit("held job", "p")
        b.claim("holder", "worker")
        self.realm.state.mkdir(parents=True, exist_ok=True)
        (self.realm.state / "windows.json").write_text('{"opened": {}}')
        snap = top.snapshot(self.realm, is_alive=lambda pid: pid == 1)
        self.assertEqual({w["name"]: w["state"] for w in snap["workers"]},
                         {"holder": "lost", "live": "idle", "opened": "lost"})
        self.assertEqual(snap["jobs"][0]["state"], "stalled")
        self.assertEqual(look.spans("chips", "[opened lost]"), [("bad", "[opened lost]")])
        (self.realm.state / "windows.json").write_text("{broken")
        self.assertEqual({w["name"] for w in top.snapshot(self.realm, is_alive=lambda pid: pid == 1)["workers"]},
                         {"holder", "live"})

    def test_workers_wrap_between_chips_and_long_names_can_be_read_in_full(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        for n in range(14):
            b.hello(f"worker-number-{n}", "worker", 1)
        words = [f"word{n}" for n in range(12)]
        b.submit(" ".join(words), "p")
        b.submit("y" * 75, "p")
        self._finished(b, "done", " ".join(words), time.time())
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        lines = top.render(self.realm, snap, 88)[0]
        self.assertTrue(all(look.width(t) <= 87 for _, t in lines))
        for n in range(14):
            self.assertEqual(sum(f"[worker-number-{n} idle]" in t for _, t in lines), 1)
        self.assertGreater(sum("[worker-number-" in t for _, t in lines), 1)
        self.assertTrue(all(t.startswith(" " * 10) for _, t in lines if "[worker-number-" in t and "Workers" not in t))
        table = self._text(lines).split(" JOB\n")[1].split("RECENT")[0]
        self.assertEqual(table.split("0.00")[1].split()[:12], words)
        self.assertIn("y" * 75, "".join(table.split()))
        recent = self._text(lines).split("RECENT")[1]
        self.assertEqual(recent.split("$  0.50")[1].split()[:12], words)

    def test_a_failed_job_goes_to_recent_when_its_goal_has_ended(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        goal = b.submit("goal", "p")
        for n in range(205):
            self._finished(b, "done", f"filler{n}", time.time())
        work = b.submit("work", "p")
        check = b.submit("check", "p")
        self._set(b, work, parent=goal)
        self._set(b, check, parent=work, state="failed", finished=time.time())
        self._set(b, goal, state="running")

        def where():
            snap = top.snapshot(self.realm)
            lines, jobs, _ = top.render(self.realm, snap, 100, everything=True)
            return [j["title"] for j, _, _, table in jobs if table], self._text(lines)

        self.assertIn("check", where()[0])  # the goal is still open
        self._set(b, goal, state="done", finished=time.time())
        table, text = where()
        self.assertNotIn("check", table)
        self.assertRegex(text, r"x\s+\d+ failed .*check")
        self.assertNotIn("failed", text.split("\n")[1])

    def test_an_old_failed_goal_and_a_review_job(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        now = time.time()
        self._finished(b, "failed", "new failure", now - 100)
        self._finished(b, "failed", "old failure", now - 90000)
        self._finished(b, "review", "needs a person", now - 900000)
        jobs = top.render(self.realm, top.snapshot(self.realm), 100)[1]
        self.assertEqual({j["title"] for j, _, _, table in jobs if table}, {"new failure", "needs a person"})

    def test_recent_fills_a_tall_window_and_the_help_bar_is_last(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("open", "p")
        for n in range(60):
            self._finished(b, "done", f"old{n}", time.time() - n)
        snap = top.snapshot(self.realm)
        lines, jobs, _ = top.render(self.realm, snap, 88, height=40)
        self.assertEqual(len(lines), 40)
        self.assertIn("q quit", lines[-1][1])
        self.assertIn("of 60 finished", self._text(lines))
        self.assertNotIn(("", ""), lines)  # no blank line while there is more to show
        lines = top.render(self.realm, top.snapshot(self.realm), 88, height=100)[0]
        self.assertEqual(len(lines), 100)
        self.assertIn("q quit", lines[-1][1])
        self.assertEqual(lines[-2], ("", ""))  # blank space goes just above the help bar

    def test_scrolling_keeps_a_long_job_and_the_last_recent_row_visible(self):
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        for n in range(12):
            b.submit(f"job{n} " + "long name " * 12, "p")
        for n in range(30):
            self._finished(b, "done", f"old{n}", time.time() - n)
        snap = top.snapshot(self.realm)
        lines, jobs, first = top.render(self.realm, snap, 88, everything=True, height=20)
        for at, (job, start, stop, _) in enumerate(jobs):
            shown, row = top.scroll(lines, first, (start, stop), 20)
            self.assertLessEqual(len(shown), 20)
            self.assertIn("q quit", shown[-1][1])
            self.assertIn("fleet top", shown[0][1])
            self.assertIn(f"{job['id']:>4}", shown[row[0]][1], at)
            self.assertEqual(row[1] - row[0], stop - start)
            self.assertLessEqual(row[1], len(shown) - 1)
        self.assertIn("old29", shown[row[0]][1])

    def test_bar_colors_can_be_read_on_a_dark_blue_window(self):
        def rgb(n):
            if n >= 232:
                return (8 + 10 * (n - 232),) * 3
            return tuple((0, 95, 135, 175, 215, 255)[(n - 16) // k % 6] for k in (36, 6, 1))

        def lum(n):
            def lin(c):
                c /= 255
                return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
            r, g, b = map(lin, rgb(n))
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        def contrast(a, b):
            hi, lo = sorted((lum(a), lum(b)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        fore, back = look.PALETTE["title"]
        self.assertTrue(16 <= fore <= 255 and 16 <= back <= 255)
        self.assertGreaterEqual(contrast(fore, back), 7)
        for name in ("dim", "rule", "bad", "good", "warn", "info", "name"):
            for window in (17, 18, 234):  # dark blue, and a dark grey
                self.assertGreaterEqual(contrast(look.PALETTE[name][0], window), 4.5, (name, window))
