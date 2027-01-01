import os
import subprocess
import threading
import time
import types
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import broker, cli, config, launcher, scale

DEAD = 2 ** 22 + 1  # no process has this pid


def realm_with(**more):
    return config.parse({**RAW, "name": "alpha", "max_workers": 3, **more})


class DecideTest(RealmCase):
    def go(self, names, ready, live=(), busy=(), fresh=(), running=0, spent=0.0, **more):
        got = scale.decide(realm_with(**more), names, set(live), set(busy), set(fresh), ready, running, spent)
        return [name for name, _, _ in got]

    BASE = ["top", "dispatcher1", "worker1", "checker1"]

    def test_two_ready_jobs_and_one_busy_worker_open_two(self):
        got = self.go(self.BASE, {("", "worker"): [1, 2]}, live=["worker1"], busy=["worker1"])
        self.assertEqual(got, ["worker2", "worker3"])

    def test_an_idle_worker_means_nothing_opens(self):
        self.assertEqual(self.go(self.BASE, {("", "worker"): [1]}, live=["worker1"]), [])

    def test_a_checker_is_scaled_and_a_reader_is_not(self):
        ready = {("", "checker"): [3], ("", "reader"): [2]}
        self.assertEqual(self.go(self.BASE, ready, live=["checker1"], busy=["checker1"]), ["checker2"])

    def test_a_queued_goal_with_a_busy_dispatcher_opens_a_second_dispatcher(self):
        got = self.go(self.BASE, {("", "dispatcher"): [1]}, live=["dispatcher1"], busy=["dispatcher1"])
        self.assertEqual(got, ["dispatcher2"])
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1]}, live=["dispatcher1"]), [])  # idle one
        self.assertEqual(self.go(self.BASE, {("search", "dispatcher"): [1]}, live=["dispatcher1"]), [])  # closed

    def test_a_dead_dispatcher_is_replaced_under_its_own_name(self):
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1]}), ["dispatcher1"])

    def test_dispatchers_count_toward_max_workers_over_all_groups(self):
        names = [*self.BASE, "search.dispatcher1", "search.dispatcher2"]
        live = ["dispatcher1", "search.dispatcher1", "search.dispatcher2"]
        got = self.go(names, {("", "dispatcher"): [1]}, live=live, busy=live, max_workers=3)
        self.assertEqual(got, [])  # three dispatchers already
        self.assertEqual(self.go(names, {("", "dispatcher"): [1]}, live=live, busy=live, max_workers=4),
                         ["dispatcher2"])

    def test_a_dispatcher_must_fit_the_day_budget_like_any_window(self):
        ready = {("", "dispatcher"): [1]}
        kept = dict(live=["dispatcher1"], busy=["dispatcher1"], running=1, job_budget_usd=2.0, day_budget_usd=20.0)
        self.assertEqual(self.go(self.BASE, ready, spent=10.0, **kept), ["dispatcher2"])
        self.assertEqual(self.go(self.BASE, ready, spent=17.0, **kept), [])  # 17 + 2 x (1 running + 1 new) > 20

    def test_two_dispatchers_get_their_own_titles(self):
        self.assertEqual(launcher.window_title(realm_with(), "search.dispatcher2"),
                         "alpha (dispatcher) 2 [" + realm_with().models["dispatcher"].removeprefix("claude-")
                         + "/default] search")

    def test_the_limit_holds_across_epics_for_workers_and_checkers(self):
        names = [*self.BASE, "search.dispatcher1", "search.worker1", "search.checker1"]
        live = ["worker1", "search.worker1", "checker1", "search.checker1"]
        ready = {("", "worker"): [1, 2], ("search", "worker"): [3], ("", "checker"): [4],
                 ("search", "checker"): [5]}
        got = self.go(names, ready, live=live, busy=live, max_workers=3)
        self.assertEqual(sorted(got), ["checker2", "worker2"])  # one of each, not one for every group

    def test_a_group_with_no_window_goes_first_then_the_oldest_job(self):
        names = [*self.BASE, "docs.dispatcher1", "docs.worker1"]
        got = self.go(names, {("", "worker"): [1, 2], ("docs", "worker"): [9]}, live=["worker1"], busy=["worker1"],
                      max_workers=3)
        self.assertEqual(got, ["docs.worker1", "worker2"])

    def test_the_day_budget_counts_running_jobs(self):
        ready = {("", "worker"): list(range(1, 9))}
        got = self.go(self.BASE, ready, live=["worker1"], busy=["worker1"], running=2, spent=12.0,
                      max_workers=8, job_budget_usd=2.0, day_budget_usd=20.0)
        self.assertEqual(len(got), 2)  # a third: 12 + 2 x (2 running + 2 new + 1) = 22 > 20
        self.assertEqual(self.go(self.BASE, ready, live=["worker1"], busy=["worker1"], running=5, spent=12.0,
                                 max_workers=8, day_budget_usd=20.0), [])

    def test_a_closed_epic_stays_closed(self):
        self.assertEqual(self.go(self.BASE, {("search", "worker"): [1, 2]}, live=["worker1"]), [])

    def test_a_dead_window_is_replaced_under_its_own_name(self):
        names, live = ["dispatcher1", "worker1", "worker2", "worker3"], ["worker1", "worker3"]
        self.assertEqual(self.go(names, {("", "worker"): [1]}, live=live, busy=live), ["worker2"])

    def test_a_window_in_its_grace_period_counts(self):
        got = self.go([*self.BASE, "worker2"], {("", "worker"): [1, 2]}, live=["worker1"], busy=["worker1"],
                      fresh=["worker2"])
        self.assertEqual(got, ["worker3"])


class StepTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = realm_with()
        self.realm.state.mkdir(parents=True)
        self.calls, self.said, self.boom = [], [], None
        self.windows = launcher.Windows(self.realm, run=self.osa)
        self.windows._save({"dispatcher1": 1, "worker1": 2, "checker1": 3})
        self.mem = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}
        self.seen = ({("", "worker"): [1, 2]}, {"worker1"}, {"worker1"}, 1, 0.0)

    def osa(self, script, *args):
        if self.boom:
            raise self.boom
        self.calls.append(args)
        return str(100 + len(self.calls))

    def step(self, now):
        scale.step(self.realm, self.windows, self.mem, self.said.append, now, look=lambda realm: self.seen)

    def test_nothing_opens_twice_during_the_grace_period_and_a_silent_one_is_replaced(self):
        self.step(1000)
        self.step(1010)
        self.assertEqual(sorted(self.windows.all()), ["checker1", "dispatcher1", "worker1", "worker2", "worker3"])
        self.assertEqual(len(self.calls), 2)
        self.step(1000 + scale.GRACE + 1)  # neither said hello: replaced under the same names
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.windows.all()), 5)
        self.assertIn("scaler opened worker2: 2 ready worker jobs, 0 idle", self.said)

    def test_after_a_restart_a_window_that_is_not_live_is_given_time(self):
        self.windows._save({**self.windows.all(), "worker2": 7})
        self.step(1000)
        self.assertEqual([c[0] for c in self.calls],
                         ["alpha (worker) 3 [sonnet-5-5/default]"])  # worker2 may be starting

    def test_a_failed_open_backs_off_and_is_said_once(self):
        self.boom = subprocess.TimeoutExpired("osascript", 30)
        self.step(1000)
        self.step(1030)
        self.boom = OSError("no permission")
        self.step(1000 + scale.FIRST_WAIT)
        self.step(1000 + scale.FIRST_WAIT + 10)
        self.assertEqual(len(self.said), 1)
        self.assertNotIn("permission", self.said[0])
        self.boom = None
        self.step(1000 + scale.FIRST_WAIT + 10 + 2 * scale.FIRST_WAIT)
        self.assertEqual(len(self.calls), 2)

    def test_up_cannot_pass_the_limit_after_the_scaler_filled_it(self):
        self.step(1000)
        args = types.SimpleNamespace(epic="search", workers=1, checkers=1)
        with self.assertRaisesRegex(SystemExit, "allows 3"):
            cli.plan_windows(self.realm, args, self.windows.all())

    def test_the_scaler_waits_while_another_command_holds_windows(self):
        with launcher.Windows(self.realm).hold():  # another command, with its own lock
            thread = threading.Thread(target=self.step, args=(1000,))
            thread.start()
            time.sleep(0.3)
            self.assertEqual(self.calls, [])
        thread.join(5)
        self.assertEqual(len(self.calls), 2)

    def test_no_window_opens_after_down(self):
        real = launcher.Windows
        with mock.patch.object(cli.launcher, "Windows", lambda realm: real(realm, run=self.osa)):
            cli.down(self.realm, types.SimpleNamespace(epic=""))
        self.assertEqual(self.windows.all(), {})
        self.step(2000)
        self.assertEqual(self.windows.all(), {})


class ReadTest(RealmCase):
    def test_only_jobs_that_can_start_count_and_all_of_them_are_seen(self):
        self.realm = realm_with()
        b = broker.Broker(self.realm)
        self.addCleanup(b.db.close)
        first = b.submit("a", "x")
        b.submit("b", "x", needs=[first])
        for n in range(205):
            b.submit(f"n{n}", "x")
        b.hello("worker1", "worker", os.getpid())
        b.hello("worker2", "worker", DEAD)
        ready, busy, live, running, spent = scale.read(self.realm)
        self.assertEqual(len(ready[("", "worker")]), 206)
        self.assertEqual((live, running, busy), ({"worker1"}, 0, set()))
