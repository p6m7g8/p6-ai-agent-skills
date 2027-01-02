"""`fleet top`: one row for each window and helper, helper liveness, and failed jobs aging out."""
import fcntl
import json
import os
import re
import time

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, cli, launcher, look, top


class RowsTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def windows(self, *names, age=0):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        path = self.realm.state / "windows.json"
        path.write_text(json.dumps({n: 1 for n in names}))
        os.utime(path, (time.time() - age,) * 2)

    def states(self, alive=lambda pid: True, **kw):
        snap = top.snapshot(self.realm, is_alive=alive, **kw)
        return snap, {r["name"]: r["state"] for r in snap["rows"]}

    def text(self, snap, width=120, **kw):
        return "\n".join(t for _, t in top.render(self.realm, snap, width, **kw)[0])

    def finished(self, state, title, when):
        job = self.b.submit(title, "p")
        self.b.db.execute("UPDATE jobs SET state = ?, finished = ? WHERE id = ?", (state, when, job))

    def test_every_window_gets_one_row_idle_busy_lost_or_new(self):
        for name, pid in ("worker1", 10), ("worker2", 11), ("checker1", 12), ("dispatcher1", 13):
            self.b.hello(name, name.rstrip("0123456789"), pid)
        self.b.submit("busy job", "p")
        self.b.claim("worker1", "worker")
        names = ("top", "dispatcher1", "worker1", "worker2", "worker3", "checker1", "checker2")
        self.windows(*names, age=600)
        snap, state = self.states(lambda pid: pid != 12)
        self.assertEqual(state, {"top": "up", "dispatcher1": "idle", "worker1": "running", "worker2": "idle",
                                 "worker3": "lost", "checker1": "lost", "checker2": "lost"})
        self.windows(*names)  # opened a moment ago: no hello yet is not a crash
        self.assertEqual(self.states(lambda pid: pid != 12)[1]["worker3"], "starting")
        text = self.text(snap)
        self.assertEqual(len([t for t in text.split("\n") if "busy job" in t and "worker1" in t]), 1)
        for name in names:
            rows = [t for t in text.split("\n")[1:] if not re.search(r"\(\d+\)$", t)]  # not a group line
            self.assertEqual(sum(f" {name} " in f"{t} " for t in rows), 1, name)
        self.assertRegex(text, r"(?m)^ X +lost .* checker1")
        self.assertNotIn("RECENT", text)
        self.assertNotIn("Workers", text)

    def test_a_dead_worker_holding_a_job_is_lost_and_a_live_one_without_a_window_has_a_row(self):
        self.b.hello("w1", "worker", 10)
        self.b.hello("w2", "worker", 11)
        self.b.submit("held by the dead", "p")
        self.b.claim("w1", "worker")
        snap, state = self.states(lambda pid: pid == 11)
        self.assertEqual(state, {"w1": "lost", "w2": "idle"})
        self.assertEqual(snap["rows"][0]["title"], "held by the dead")
        self.windows()  # closed by `fleet down`: no window, no job: gone
        self.b.db.execute("UPDATE jobs SET state = 'queued', worker = ''")
        self.assertEqual(self.states(lambda pid: pid == 11)[1], {"w2": "idle"})

    def test_helper_states(self):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        for name, text in (("broker", "5\n"), ("scaler", "6\n"), ("slack", "stopped\n"), ("inbox", ""),
                           ("reader", "\x1b[31m junk")):
            (self.realm.state / f"{name}.lock").write_text(text)
        got = [top.helper_state(self.realm, n, lambda pid: pid == 5)
               for n in ("broker", "scaler", "slack", "inbox", "reader", "github-writer")]
        self.assertEqual(got, ["up", "dead", "stopped", "unknown", "unknown", "never"])

    def test_helper_rows_follow_the_config_and_dead_is_plain_to_see(self):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        (self.realm.state / "broker.lock").write_text("5\n")
        (self.realm.state / "scaler.lock").write_text("6\n")
        snap = top.snapshot(self.realm, is_alive=lambda pid: pid == 5)
        names = [h["name"] for h in snap["helpers"]]
        self.assertEqual(names[:2], ["broker", "scaler"])
        on = {"github-writer": self.realm.github, "slack": self.realm.slack_user, "inbox": self.realm.inputs,
              "reader": self.realm.lookups}
        self.assertEqual(set(names[2:]), {n for n, v in on.items() if v})
        text = self.text(snap)
        self.assertRegex(text, r"(?m)^ X +dead +.* scaler")
        self.assertRegex(text, r"(?m)^ \* +running +.* broker")
        if names[2:]:
            self.assertRegex(text, r"(?m)^ - +not started +.* " + names[2])

    def test_a_helper_writes_its_pid_and_a_duplicate_leaves_the_file_alone(self):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        lock, ran = self.realm.state / "scaler.lock", []
        args = type("A", (), {"command": "scaler"})
        cli.only_one(lambda realm: ran.append(lock.read_text()))(self.realm, args)
        self.assertEqual(ran, [f"{os.getpid()}\n"])
        self.assertEqual(lock.read_text(), "stopped\n")
        with open(lock, "a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            lock.write_text("77\n")
            cli.only_one(lambda realm: ran.append("second"))(self.realm, args)
        self.assertEqual((lock.read_text(), len(ran)), ("77\n", 1))
        with self.assertRaises(ZeroDivisionError):
            cli.only_one(lambda realm: 1 / 0)(self.realm, args)
        self.assertEqual(lock.read_text(), f"{os.getpid()}\n")  # not a clean end: top says dead

    def test_mark_lock_never_raises(self):
        with open(self.tmp / "x.lock", "a") as hold:
            launcher.mark_lock(hold, "12")
            launcher.mark_lock(hold, "stopped")
        self.assertEqual((self.tmp / "x.lock").read_text(), "stopped\n")
        launcher.mark_lock(hold, "closed file")  # no error

    def test_a_failed_job_leaves_the_screen_after_ten_seconds_but_not_status(self):
        now = time.time()
        self.finished("failed", "smashed", now)
        self.finished("done", "complete", now)
        self.finished("review", "look at me", now - 99999)
        self.assertIn("smashed", self.text(top.snapshot(self.realm, now=now + 9), 100))
        snap = top.snapshot(self.realm, now=now + 11)
        text = self.text(snap, 100)
        self.assertNotIn("smashed", text)
        self.assertNotIn("complete", text)
        self.assertIn("look at me", text)
        status = self.text(snap, 120, status=True)
        self.assertIn("smashed", status)
        self.assertIn("complete", status)
        draw = top.snapshot(self.realm, now=now + 5)  # the same snapshot, drawn later
        self.assertNotIn("smashed", self.text(dict(draw, now=now + 12), 100))

    def test_live_jobs_survive_the_limit_and_lines_fit_every_width(self):
        first = self.b.submit("the oldest queued", "p")
        for n in range(210):
            self.finished("done", f"filler{n}", time.time())
        self.assertIn(first, [j["id"] for j in top.snapshot(self.realm)["jobs"]])
        self.b.hello("worker1", "worker", 1)
        self.windows("top", "worker1")
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        for width in (30, 60, 79, 80, 99, 100, 120, 200):
            for fancy in (False, True):
                for _, text in top.render(self.realm, snap, width, fancy=fancy, height=25)[0]:
                    self.assertLessEqual(look.width(text), width - 1, text)

    def test_a_dispatcher_with_several_plans_has_one_row_for_each(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        b.hello("dispatcher1", "dispatcher", 1)
        goals = [b.submit(f"goal {n}", "p", kind="plan") for n in (1, 2)]
        b.db.execute("UPDATE jobs SET state = 'running', worker = 'dispatcher1', started = ?, beat = ?",
                     (time.time(), time.time()))
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        rows = [(r["name"], r["id"], r["state"]) for r in snap["rows"] if r["name"] == "dispatcher1"]
        self.assertEqual(rows, [("dispatcher1", g, "running") for g in goals])
        self.assertEqual(snap["workers"][0]["state"], " ".join(f"#{g}" for g in goals))
