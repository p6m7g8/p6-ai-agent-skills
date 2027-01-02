"""One dispatcher window plans several goals at once; other roles take one job at a time."""
import contextlib
import io
import json
import os
import signal
import subprocess
import threading
import time
from unittest import mock

from .helpers import RAW, RealmCase
from .test_flow import pack

from .helpers import EpicBroker
from fleet import board, broker, config, launcher, runner

REPORT = '{"report": "r"}'


class SlotsTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha"})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.lock, self.ops, self.halts, self.procs, self.ended = threading.Lock(), [], [], [], []
        self.finished, self.hold = threading.Semaphore(0), False
        self.active = self.peak = self.arrived = 0
        self.body, self.run = lambda job: (True, REPORT, 0.1, ""), self.fake
        real_step, real_turn = runner.step, runner.turn
        self.addCleanup(runner.INTERRUPTED.clear)
        self.addCleanup(runner.GROUPS.clear)

        def call(path, op, **args):
            if op == "claim":
                job = self.b.claim(**{**args, "wait": 0})
                if not job and self.hold:
                    threading.Event().wait(30)  # a long claim that nothing answers
                return job
            got = getattr(self.b, op)(**args)
            self.ops.append(op)
            if op == "finish":
                self.finished.release()
            return got

        def turn(*args):
            self.halts.append(args[-1])
            return real_turn(*args)

        def step(*args, **more):
            return real_step(*args, **{**more, "wait": 0.2, "run": lambda *r: self.run(*r), "save": pack})

        for target, name, new in ((runner.broker, "call", call), (runner.secret, "read", lambda *a: ""),
                                  (runner.board, "watching", lambda *a: None), (runner, "turn", turn),
                                  (runner, "step", step)):
            patch = mock.patch.object(target, name, new)
            patch.start()
            self.addCleanup(patch.stop)

    def fake(self, realm, job, box, ask, token):
        with self.lock:
            self.active += 1
            self.peak, self.arrived = max(self.peak, self.active), self.arrived + 1
        try:
            return self.body(job)
        finally:
            with self.lock:
                self.active -= 1

    def start(self, role="dispatcher", name="dispatcher1"):
        def run():
            try:
                runner.loop(self.realm, name, role)
            except Exception as exc:  # noqa: BLE001
                self.ended.append(exc)

        self.loop = threading.Thread(target=run, daemon=True)
        self.loop.start()

    def states(self):
        return [r[0] for r in self.b.db.execute("SELECT state FROM jobs ORDER BY id")]

    def test_one_dispatcher_runs_four_plans_at_once_and_no_more_then_retirement_ends_it(self):
        four, release = threading.Barrier(launcher.PLAN_SLOTS + 1), threading.Event()

        def body(job):
            with self.lock:
                first = self.arrived <= launcher.PLAN_SLOTS
            if first:
                four.wait(10)
                release.wait(10)
            return True, REPORT, 0.1, ""

        self.body = body
        for n in range(6):
            self.b.submit(f"g{n}", "x", kind="plan")
        with contextlib.redirect_stdout(io.StringIO()):
            self.start()
            four.wait(10)  # four plans are inside at the same time
            self.assertEqual(self.states().count("running"), launcher.PLAN_SLOTS)
            self.assertRaises(broker.Refused, self.b.retire, "dispatcher1")  # the name has jobs
            release.set()
            for _ in range(6):
                self.assertTrue(self.finished.acquire(timeout=10))
            self.b.retire("dispatcher1")
            self.loop.join(10)
        self.assertFalse(self.loop.is_alive())
        self.assertEqual((self.ended, self.peak, self.ops.count("hello"), self.ops.count("goodbye")), ([], 4, 1, 1))
        self.assertEqual(self.states(), ["done"] * 6)

    def test_a_worker_takes_one_job_at_a_time(self):
        for n in range(3):
            self.b.submit(f"w{n}", "x")
        with contextlib.redirect_stdout(io.StringIO()):
            self.start("worker", "worker1")
            for _ in range(3):
                self.assertTrue(self.finished.acquire(timeout=10))
            self.b.retire("worker1")
            self.loop.join(10)
        self.assertEqual((self.peak, self.ended), (1, []))

    def test_an_unexpected_error_in_one_slot_stops_all_claims_lets_running_plans_finish_and_ends_with_it(self):
        both = threading.Barrier(2)

        def body(job):
            both.wait(10)
            if job["id"] == 1:
                raise RuntimeError("boom")
            self.assertTrue(self.halts[0].wait(10))  # claiming has stopped while this plan still runs
            return True, REPORT, 0.1, ""

        self.body = body
        self.b.submit("a", "x", kind="plan")
        self.b.submit("b", "x", kind="plan")
        with contextlib.redirect_stdout(io.StringIO()):
            self.start()
            self.loop.join(15)
        self.assertFalse(self.loop.is_alive())
        self.assertEqual([str(e) for e in self.ended], ["boom"])
        self.assertEqual((self.states()[1], self.ops.count("goodbye")), ("done", 1))

    def test_an_interrupt_stops_every_claude_and_does_not_wait_for_slots_in_a_long_claim(self):
        self.hold, ready = True, threading.Barrier(3)
        # a background shell job starts with SIGINT ignored, and then this test would hang
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))

        def popen(realm, box, argv, token="", web=False, **more):
            ready.wait(10)
            self.procs.append(subprocess.Popen(["sleep", "60"], **more))
            self.addCleanup(self.procs[-1].kill)
            return self.procs[-1]

        self.b.submit("a", "x", kind="plan")
        self.b.submit("b", "x", kind="plan")
        threading.Thread(target=lambda: (ready.wait(10), os.kill(os.getpid(), signal.SIGINT)), daemon=True).start()
        began, self.run = time.monotonic(), runner.run_claude
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(runner.sandbox, "popen", popen), \
                mock.patch.object(runner.sandbox, "claude_argv", lambda *a, **k: []):
            runner.loop(self.realm, "dispatcher1", "dispatcher")  # returns: the interrupt ends the window
        self.assertLess(time.monotonic() - began, 15)
        self.assertEqual(len(self.procs), 2)
        for proc in self.procs:
            proc.wait(5)  # stopped, though each has its own session
        self.assertEqual(self.ops.count("goodbye"), 1)

    def test_goals_of_two_plans_are_marked_on_every_line_and_blocks_stay_whole(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            threads = [threading.Thread(target=lambda g=g: [board.say("a\n b\u2028c", g) for _ in range(100)])
                       for g in (7, 42)]
            for one in threads:
                one.start()
            for one in threads:
                one.join()
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 600)  # the separator inside the text cuts a line, and each is marked
        for at in range(0, 600, 3):
            self.assertEqual(lines[at:at + 3], [f"{lines[at][:-2]}{t}" for t in (" a", "  b", " c")])
            self.assertIn(lines[at][:-2], ("#7", "#42"))

    def test_a_goal_planned_by_one_dispatcher_goes_to_another_of_its_group_after_the_first_closed(self):
        goal = self.b.submit("g", "x", kind="plan")
        plan = self.b.claim("dispatcher1", "dispatcher")
        self.b.finish(plan["id"], plan["lease"], True, json.dumps({"jobs": [{"title": "t", "prompt": "p"}]}))
        for role, reply in (("worker", "done"), ("checker", '{"verdict": "pass"}')):
            job = self.b.claim(f"{role}1", role)
            self.b.finish(job["id"], job["lease"], True, reply)
        self.b.retire("dispatcher1")
        self.b.goodbye("dispatcher1")
        self.assertRaises(broker.Refused, self.b.claim, "dispatcher1", "dispatcher")
        again = self.b.claim("dispatcher2", "dispatcher")
        self.assertEqual((again["id"], again["round"], again["worker"]), (goal, 1, "dispatcher2"))
