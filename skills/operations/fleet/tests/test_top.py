import time

from .helpers import RealmCase

from fleet import broker, ledger, top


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
