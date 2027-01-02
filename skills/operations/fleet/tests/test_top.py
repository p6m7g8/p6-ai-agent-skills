import curses
import time
from unittest import mock

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, ledger, look, top


class TopTest(RealmCase):
    def test_a_realm_never_started_says_so(self):
        with self.assertRaisesRegex(ledger.VersionError, "never been started"):
            top.snapshot(self.realm)

    def test_view_shows_trouble_first_and_spots_dead_workers(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        for title in ("first", "second\x1b[31m"):
            b.submit(title, "p")
        b.hello("testing.worker1", "worker", 999)
        b.claim("testing.worker1", "worker")
        snap = top.snapshot(self.realm, is_alive=lambda pid: False)
        lines, jobs, _ = top.render(self.realm, snap, 100)
        order = [r[0]["state"] for r in jobs if r[0].get("id")]  # the helpers of the central level come first
        self.assertEqual(order, ["lost", "queued"])
        self.assertTrue(all(len(text) < 100 and "\x1b" not in text for _, text in lines))
        snap = top.snapshot(self.realm, now=time.time() + 90, is_alive=lambda pid: True)
        self.assertEqual({j["state"] for j in snap["jobs"]}, {"stalled", "queued"})

    def test_cost_per_job_counts_only_today(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        for title in ("old", "new"):
            b.submit(title, "p")
        for title, when in (("old", 1), ("new", time.time())):
            b.db.execute("UPDATE jobs SET state = 'done', finished = ? WHERE title = ?", (when, title))
        b.db.execute("INSERT INTO spend (ts, usd) VALUES (?, 3)", (time.time(),))
        lines = top.render(self.realm, top.snapshot(self.realm), 100)[0]
        self.assertIn("$3.00 per job finished today", lines[2][1])

    def test_top_only_reads_and_binds_no_key_that_acts(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("goal", "p")
        b.hello("testing.worker1", "worker", 1)
        b.claim("testing.worker1", "worker")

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

        keys[:] = [ord(c) for c in "sasasa"] + [curses.KEY_DOWN] * 3 + [curses.KEY_UP, curses.KEY_DOWN, 10, ord("q")]
        with mock.patch.object(curses, "curs_set"), mock.patch.object(curses, "has_colors", return_value=False), \
                mock.patch.object(curses, "use_default_colors"), \
                mock.patch.object(curses, "init_pair"), mock.patch.object(curses, "color_pair", return_value=0):
            top._screen(Screen(), self.realm, Windows(), 0)
        self.assertEqual(dump(), before)  # no key submitted, accepted, retried, or decided anything
        self.assertEqual(calls, ["testing.worker1"])  # the only action is to go to a window

    def test_view_says_why_each_queued_job_waits(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        one = b.submit("first", "p")
        b.submit("second", "p", needs=[one])
        snap = top.snapshot(self.realm)
        self.assertEqual({j["id"]: j["why"] for j in snap["jobs"]}, {1: "no worker running", 2: "needs #1"})
        text = "\n".join(t for _, t in top.render(self.realm, snap, 120)[0])
        self.assertIn("[no worker running] first", text)
        b.hello("testing.worker1", "worker", 1, epic="other")
        self.assertEqual(top.snapshot(self.realm, is_alive=lambda pid: True)["jobs"][1]["why"], "no worker running")

    def _finished(self, b, state, title, when, cost=0.5):
        job = b.submit(title, "p")
        b.db.execute("UPDATE jobs SET state = ?, finished = ?, cost = ? WHERE id = ?", (state, when, cost, job))

    def test_meter_with_no_budget_and_over_budget(self):
        self.assertEqual(look.meter(0, 0, 4, False), ("[....]", "no budget", "good"))
        self.assertEqual(look.meter(5, 0, 4, True), ("▕████▏", "no budget", "bad"))
        self.assertEqual(look.meter(15, 10, 4, False), ("[####]", "150%", "bad"))
        self.assertEqual(look.meter(7, 10, 10, False)[2], "warn")

    def test_wide_characters_keep_lines_inside_the_width(self):
        b = EpicBroker(self.realm)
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
        snap = {"now": time.time(), "jobs": [], "workers": [], "spent": 0, "done": 0, "writes": [], "rows": [],
                "helpers": [], "requests": []}
        self.assertEqual(top.render(self.realm, snap, 80)[1], [])
        lines = list(range(10))
        self.assertEqual(top.scroll(lines, 3, None, 12), (lines, None))
        shown, row = top.scroll(lines, 3, (6, 7), 6)  # a note takes the place of a line, and says what is hidden
        self.assertEqual((shown[:3], shown[4:], row), ([0, 1, 2], [6, 9], (4, 5)))
        self.assertIn("3 more lines above and 2 more lines below", shown[3][1])

    def _set(self, b, job, **fields):
        cols = ", ".join(f"{k} = ?" for k in fields)
        b.db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job))

    def _text(self, lines):
        return "\n".join(t for _, t in lines)

    def test_closed_workers_vanish_and_lost_ones_show_in_red(self):
        b = EpicBroker(self.realm)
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
        (self.realm.state / "windows.json").write_text("{broken")
        self.assertEqual({w["name"] for w in top.snapshot(self.realm, is_alive=lambda pid: pid == 1)["workers"]},
                         {"holder", "live"})

    def test_scrolling_keeps_a_long_job_visible_and_the_help_bar_last(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        for n in range(12):
            b.submit(f"job{n} " + "long name " * 12, "p")
        b.db.execute("UPDATE jobs SET parent = 999")  # planned jobs, not requests
        snap = top.snapshot(self.realm)
        lines, jobs, first = top.render(self.realm, snap, 88, height=20)
        jobs = [j for j in jobs if j[3]]  # the helper rows can be selected too, but have no window to go to
        self.assertEqual(len(jobs), 12)
        for at, (job, start, stop, _) in enumerate(jobs):
            shown, row = top.scroll(lines, first, (start, stop), 20)
            self.assertLessEqual(len(shown), 20)
            self.assertIn("q quit", shown[-1][1])
            self.assertIn("fleet top", shown[0][1])
            self.assertIn(f"{job['id']:>4}", shown[row[0]][1], at)
            self.assertEqual(row[1] - row[0], stop - start)
            self.assertLessEqual(row[1], len(shown) - 1)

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
