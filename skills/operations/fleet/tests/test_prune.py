import json
import time

from .helpers import RealmCase

from fleet import ledger, prune

DAY = 86400
NOW = 1_000_000_000.0


class PruneTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.db = ledger.connect(self.realm.db)
        self.addCleanup(self.db.close)
        self.jobs = self.realm.state / "jobs"
        self.jobs.mkdir()

    def job(self, state, age=None, needs=(), parent=None):
        finished = None if age is None else NOW - age * DAY
        cur = self.db.execute(
            "INSERT INTO jobs (kind, title, prompt, state, parent, needs, created, finished)"
            " VALUES ('work', 't', 'p', ?, ?, ?, 0, ?)",
            (state, parent, json.dumps(list(needs)), finished),
        )
        return cur.lastrowid

    def write(self, job, state):
        self.db.execute(
            "INSERT INTO writes (job, action, payload, sha, state, asked, expires) VALUES (?, 'a', '{}', 's', ?, 0, 0)",
            (job, state),
        )

    def make(self, name):
        (self.jobs / name).mkdir()
        (self.jobs / name / "f").write_text("x")
        return self.jobs / name

    def test_removes_old_finished_jobs_and_all_their_entries(self):
        one = self.job("done", 10)
        for name in (f"{one}.0", f"{one}.1"):
            self.make(name)
        for suffix in ("err", "base", "bundle"):
            (self.jobs / f"{one}.1.{suffix}").write_text("x")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [one])
        self.assertEqual(list(self.jobs.iterdir()), [])

    def test_one_stuck_folder_does_not_stop_the_rest(self):
        stuck, fine = self.job("done", 10), self.job("done", 10)
        locked = self.make(f"{stuck}.0")
        self.make(f"{fine}.0")
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        self.assertEqual(prune.prune(self.realm, 7, NOW), [fine])
        self.assertTrue(locked.exists())

    def test_keeps_recent_unfinished_and_unfinished_time(self):
        new = self.job("failed", 3)
        busy = self.job("running")
        odd = self.job("done")
        for job in (new, busy, odd):
            self.make(f"{job}.0")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [])
        self.assertEqual(len(list(self.jobs.iterdir())), 3)

    def test_keeps_what_unfinished_jobs_need(self):
        base = self.job("done", 30)
        parent = self.job("cancelled", 30)
        free = self.job("done", 30)
        self.job("queued", needs=[base], parent=parent)
        for job in (base, parent, free):
            self.make(f"{job}.0")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [free])

    def test_finished_jobs_do_not_protect_their_needs(self):
        base = self.job("done", 30)
        self.job("done", 30, needs=[base])
        self.make(f"{base}.0")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [base])

    def test_keeps_jobs_with_live_writes(self):
        ids = {}
        for state in ("asked", "approved", "running", "unsure", "done", "denied"):
            ids[state] = self.job("done", 30)
            self.write(ids[state], state)
            self.make(f"{ids[state]}.0")
        self.assertEqual(prune.prune(self.realm, 7, NOW), sorted([ids["done"], ids["denied"]]))

    def test_leaves_odd_names_and_unknown_jobs(self):
        one = self.job("done", 30)
        names = [f"{one}", f"{one}.x", f"x{one}.0", f"{one}.0.", f"{one}.0.a.b", f"0{one}.0", "999.0", "notes"]
        for name in names:
            self.make(name)
        self.assertEqual(prune.prune(self.realm, 7, NOW), [])
        self.assertEqual(len(list(self.jobs.iterdir())), len(names))

    def test_never_follows_links(self):
        one = self.job("done", 30)
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        (self.jobs / f"{one}.0").symlink_to(outside)
        (self.jobs / f"{one}.0.err").symlink_to(outside / "keep")
        inner = self.make(f"{one}.1")
        (inner / "link").symlink_to(outside)
        self.assertEqual(prune.prune(self.realm, 7, NOW), [one])
        self.assertEqual(list(self.jobs.iterdir()), [])
        self.assertEqual((outside / "keep").read_text(), "x")

    def test_jobs_folder_link_is_left_alone(self):
        one = self.job("done", 30)
        elsewhere = self.tmp / "elsewhere"
        (elsewhere / f"{one}.0").mkdir(parents=True)
        self.jobs.rmdir()
        self.jobs.symlink_to(elsewhere)
        self.assertEqual(prune.prune(self.realm, 7, NOW), [])
        self.assertTrue((elsewhere / f"{one}.0").exists())

    def test_days_below_one_is_refused(self):
        for days in (0, 0.5, -1):
            with self.assertRaises(ValueError):
                prune.prune(self.realm, days, NOW)

    def test_boundary_and_default_now(self):
        edge = self.job("done", 7)
        old = self.job("done", 7.5)
        self.make(f"{edge}.0")
        self.make(f"{old}.0")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [old])
        self.db.execute("UPDATE jobs SET finished = ? WHERE id = ?", (time.time() - 9 * DAY, edge))
        self.assertEqual(prune.prune(self.realm, 7), [edge])

    def test_ledger_is_not_changed(self):
        self.job("done", 30)
        before = self.realm.db.stat().st_mtime_ns
        prune.prune(self.realm, 7, NOW)
        self.assertEqual(self.realm.db.stat().st_mtime_ns, before)


class ContinueTest(PruneTest):
    def chain(self, state, goal=None):
        """Jobs 1 and 2 failed long ago; a third, in `state`, continues 2, which continued 1."""
        first, second = self.job("failed", 30, parent=goal), self.job("failed", 30, parent=goal)
        third = self.job(state, parent=goal)
        self.db.execute("UPDATE jobs SET continues = ? WHERE id = ?", (first, second))
        self.db.execute("UPDATE jobs SET continues = ? WHERE id = ?", (second, third))
        free = self.job("failed", 30, parent=goal)
        for job in (first, second, free):
            self.make(f"{job}.3")
        return first, second, free

    def test_an_open_goal_already_keeps_all_its_jobs(self):
        goal = self.job("queued")
        self.db.execute("UPDATE jobs SET kind = 'plan' WHERE id = ?", (goal,))
        self.chain("queued", goal)
        self.assertEqual(prune.prune(self.realm, 7, NOW), [])

    def test_an_open_job_keeps_the_whole_chain_it_continues(self):
        first, second, free = self.chain("running")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [free])
        self.db.execute("UPDATE jobs SET state = 'done', finished = 0 WHERE state = 'running'")
        self.assertEqual(prune.prune(self.realm, 7, NOW), [first, second])
