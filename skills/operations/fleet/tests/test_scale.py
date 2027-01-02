import os
import subprocess
import threading
import time
import types
from unittest import mock

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, cli, config, launcher, scale

DEAD = 2 ** 22 + 1  # no process has this pid


def realm_with(**more):
    return config.parse({**RAW, "name": "alpha", "max_workers": 3, **more})


class DecideTest(RealmCase):
    def go(self, names, ready, live=(), busy=(), fresh=(), running=0, spent=0.0, late=(), closed=(), **more):
        got = scale.decide(realm_with(**more), names, set(live), busy if isinstance(busy, dict) else set(busy),
                           set(fresh), ready, running, spent, set(late), closed)
        return [name for name, _, _ in got]

    FULL, LATE = {"dispatcher1": launcher.PLAN_SLOTS}, {("", "dispatcher")}

    BASE = ["top", "home.top", "dispatcher1", "home.worker1", "home.checker1"]

    def test_two_ready_jobs_and_one_busy_worker_open_two(self):
        got = self.go(self.BASE, {("home", "worker"): [1, 2]}, live=["home.worker1"], busy=["home.worker1"])
        self.assertEqual(got, ["home.worker2", "home.worker3"])

    def test_an_idle_worker_means_nothing_opens(self):
        self.assertEqual(self.go(self.BASE, {("home", "worker"): [1]}, live=["home.worker1"]), [])

    def test_a_checker_is_scaled_and_a_reader_is_not(self):
        ready = {("home", "checker"): [3], ("", "reader"): [2]}
        self.assertEqual(self.go(self.BASE, ready, live=["home.checker1"], busy=["home.checker1"]), ["home.checker2"])

    def test_a_second_dispatcher_opens_only_when_every_slot_is_full_and_a_goal_has_waited(self):
        ready, live = {("", "dispatcher"): [1, 2, 3]}, ["dispatcher1"]  # only one opens, though many wait
        self.assertEqual(self.go(self.BASE, ready, live=live, busy=self.FULL, late=self.LATE), ["dispatcher2"])
        self.assertEqual(self.go(self.BASE, ready, live=live, busy=self.FULL), [])  # not waited long enough
        one_free = {"dispatcher1": launcher.PLAN_SLOTS - 1}
        self.assertEqual(self.go(self.BASE, ready, live=live, busy=one_free, late=self.LATE), [])  # a slot is free
        self.assertEqual(self.go(self.BASE, ready, live=live, busy=self.FULL, fresh=["dispatcher2"],
                                 late=self.LATE), [])  # one is still in its grace period
        self.assertEqual(self.go(self.BASE, {("search", "dispatcher"): [1]}, live=live,
                                 closed=["search"]), [])  # closed

    def test_a_dead_dispatcher_is_replaced_under_its_own_name(self):
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1]}), ["dispatcher1"])

    def test_dispatchers_count_toward_max_workers_over_all_groups(self):
        names = [*self.BASE, "search.dispatcher1", "search.dispatcher2"]
        live = ["dispatcher1", "search.dispatcher1", "search.dispatcher2"]
        full, ready = dict.fromkeys(live, launcher.PLAN_SLOTS), {("", "dispatcher"): [1]}
        ready[("search", "dispatcher")] = [2]
        late = {*self.LATE, ("search", "dispatcher")}
        got = self.go(names, ready, live=live, busy=full, late=late, max_workers=2)
        self.assertEqual(got, ["dispatcher2"])  # the global one is not counted; the epic's two fill the limit

    def test_the_budget_counts_each_running_plan_and_the_goals_free_slots_will_take(self):
        ready = {("", "dispatcher"): [1]}
        kept = dict(live=["dispatcher1"], busy=self.FULL, running=4, job_budget_usd=2.0, day_budget_usd=20.0,
                    late=self.LATE)
        self.assertEqual(self.go(self.BASE, ready, spent=10.0, **kept), ["dispatcher2"])  # 10 + 2 x (4 + 1) = 20
        self.assertEqual(self.go(self.BASE, ready, spent=11.0, **kept), [])  # 4 running plans, not 1 window
        more = dict(live=["dispatcher1", "home.worker1"], busy={"dispatcher1": 2, "home.worker1": 1}, running=3,
                    job_budget_usd=2.0, day_budget_usd=20.0)
        ready = {("", "dispatcher"): [1, 2, 3], ("home", "worker"): [4]}  # two of the goals fill the two free slots
        self.assertEqual(self.go(self.BASE, ready, spent=8.0, **more), ["home.worker2"])  # 8 + 2 x (3 + 2 + 1) = 20
        self.assertEqual(self.go(self.BASE, ready, spent=9.0, **more), [])

    def test_a_group_with_only_dead_dispatchers_gets_one_at_once_without_waiting(self):
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1, 2, 3]}), ["dispatcher1"])
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1]}, fresh=["dispatcher1"]), [])
        self.assertEqual(self.go(self.BASE, {("", "dispatcher"): [1]}, live=["dispatcher1"], busy=self.FULL,
                                 late=self.LATE, max_workers=1), ["dispatcher2"])  # the ceiling is not theirs

    def test_two_dispatchers_get_their_own_titles(self):
        self.assertEqual(launcher.window_title(realm_with(), "search.dispatcher2"),
                         "alpha (dispatcher) 2 [" + realm_with().models["dispatcher"].removeprefix("claude-")
                         + "/default] search")

    def test_the_limit_holds_across_epics_for_workers_and_checkers(self):
        names = [*self.BASE, "search.dispatcher1", "search.worker1", "search.checker1"]
        live = ["home.worker1", "search.worker1", "home.checker1", "search.checker1"]
        ready = {("home", "worker"): [1, 2], ("search", "worker"): [3], ("home", "checker"): [4],
                 ("search", "checker"): [5]}
        got = self.go(names, ready, live=live, busy=live, max_workers=3)
        self.assertEqual(sorted(got), ["home.checker2", "home.worker2"])  # one of each, not one for every group

    def test_a_group_with_no_window_goes_first_then_the_oldest_job(self):
        names = [*self.BASE, "docs.top", "docs.dispatcher1", "docs.worker1"]
        got = self.go(names, {("home", "worker"): [1, 2], ("docs", "worker"): [9]}, live=["home.worker1"],
                      busy=["home.worker1"], max_workers=3)
        self.assertEqual(got, ["docs.worker1", "home.worker2"])

    def test_the_day_budget_counts_running_jobs(self):
        ready = {("home", "worker"): list(range(1, 9))}
        got = self.go(self.BASE, ready, live=["home.worker1"], busy=["home.worker1"], running=2, spent=12.0,
                      max_workers=8, job_budget_usd=2.0, day_budget_usd=20.0)
        self.assertEqual(len(got), 2)  # a third: 12 + 2 x (2 running + 2 new + 1) = 22 > 20
        self.assertEqual(self.go(self.BASE, ready, live=["home.worker1"], busy=["home.worker1"], running=5, spent=12.0,
                                 max_workers=8, day_budget_usd=20.0), [])

    def test_a_closed_epic_stays_closed(self):
        self.assertEqual(self.go(self.BASE, {("search", "worker"): [1, 2]}, live=["home.worker1"],
                                 closed=["search"]), [])
        self.assertEqual(self.go(self.BASE, {("search", "worker"): [1]}),
                         ["search.top", "search.worker1"])  # not closed: its control opens first

    def test_a_dead_window_is_replaced_under_its_own_name(self):
        names = ["dispatcher1", "home.top", "home.worker1", "home.worker2", "home.worker3"]
        live = ["home.worker1", "home.worker3"]
        self.assertEqual(self.go(names, {("home", "worker"): [1]}, live=live, busy=live), ["home.worker2"])

    def test_a_window_in_its_grace_period_counts(self):
        got = self.go([*self.BASE, "home.worker2"], {("home", "worker"): [1, 2]}, live=["home.worker1"],
                      busy=["home.worker1"],
                      fresh=["home.worker2"])
        self.assertEqual(got, ["home.worker3"])


class StepTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = realm_with()
        self.realm.state.mkdir(parents=True)
        self.calls, self.said, self.boom = [], [], None
        self.windows = launcher.Windows(self.realm, run=self.osa)
        self.windows._save({"dispatcher1": 1, "home.top": 9, "home.worker1": 2, "home.checker1": 3})
        self.mem = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}
        self.seen = ({("home", "worker"): [1, 2]}, {"home.worker1"}, {"home.worker1"}, 1, 0.0)

    def osa(self, script, *args):
        if script in (launcher.SCREEN, launcher.PLACE):
            return ""  # layout is not what these tests count
        if self.boom:
            raise self.boom
        self.calls.append(args)
        return str(100 + len(self.calls))

    def step(self, now):
        scale.step(self.realm, self.windows, self.mem, self.said.append, now, look=lambda realm: self.seen)

    def test_nothing_opens_twice_during_the_grace_period_and_a_silent_one_is_replaced(self):
        self.step(1000)
        self.step(1010)
        self.assertEqual(sorted(self.windows.all()), ["dispatcher1", "home.checker1", "home.top", "home.worker1",
                                                      "home.worker2", "home.worker3"])
        self.assertEqual(len(self.calls), 2)
        self.step(1000 + scale.GRACE + 1)  # neither said hello: replaced under the same names
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(len(self.windows.all()), 6)
        self.assertIn("scaler opened home.worker2: 2 ready worker jobs, 0 idle", self.said)

    def test_after_a_restart_a_window_that_is_not_live_is_given_time(self):
        self.windows._save({**self.windows.all(), "home.worker2": 7})
        self.step(1000)
        self.assertEqual([c[0] for c in self.calls],
                         ["alpha (worker) 3 [sonnet-5-5/default] home"])  # worker2 may be starting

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

    def test_after_a_plain_down_an_epic_with_ready_jobs_opens_again_by_itself(self):
        real = launcher.Windows
        with mock.patch.object(cli.launcher, "Windows", lambda realm: real(realm, run=self.osa)):
            cli.down(self.realm, types.SimpleNamespace(epic=""))
        self.assertEqual(self.windows.all(), {})
        self.step(2000)  # queued epic work is not lost: its control and workers open again
        self.assertEqual(sorted(self.windows.all()), ["home.top", "home.worker1", "home.worker2"])


class ReadTest(RealmCase):
    def test_only_jobs_that_can_start_count_and_all_of_them_are_seen(self):
        self.realm = realm_with()
        b = EpicBroker(self.realm)
        b.EPIC = "home"
        self.addCleanup(b.db.close)
        first = b.submit("a", "x")
        b.submit("b", "x", needs=[first])
        for n in range(205):
            b.submit(f"n{n}", "x")
        b.hello("home.worker1", "worker", os.getpid())
        b.hello("home.worker2", "worker", DEAD)
        ready, busy, live, running, spent = scale.read(self.realm)
        self.assertEqual(len(ready[("home", "worker")]), 206)
        self.assertEqual((live, running, busy), ({"home.worker1"}, 0, {}))


class LastWorkTest(RealmCase):
    def test_a_worker_that_took_a_job_lately_is_seen(self):
        self.realm = realm_with()
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        b.submit("a", "x")
        b.claim("home.worker2", "worker")
        got = scale.last_work(self.realm, time.time() - 60)
        self.assertEqual(list(got), ["home.worker2"])
        self.assertEqual(scale.last_work(self.realm, time.time() + 60), {})


class ShutTest(RealmCase):
    """What to close is a plain function of what the scaler saw."""

    def go(self, names, extras, live, busy=(), fresh=(), ready=None, opened=(), now=10_000, since=None):
        since = {n: 0 for n in names} if since is None else since
        return scale.shut(set(names), set(extras), set(live), set(busy), set(fresh), ready or {}, set(opened),
                          since, now)

    NAMES = ["top", "dispatcher1", "home.worker1", "home.worker2", "home.worker3", "home.checker1"]

    def test_the_idle_time_is_ten_minutes(self):
        self.assertEqual(scale.IDLE_AFTER, 600)
        live = ["home.worker1", "home.worker2", "home.worker3"]
        self.assertEqual(self.go(self.NAMES, ["home.worker2"], live, now=599), [])
        self.assertEqual(self.go(self.NAMES, ["home.worker2"], live, now=600),
                         [("home.worker2", "idle for 10 minutes")])

    def test_only_a_marked_window_closes(self):
        live = ["home.worker1", "home.worker2", "home.worker3", "dispatcher1", "home.checker1"]
        self.assertEqual(self.go(self.NAMES, [], live), [])
        self.assertEqual([n for n, _ in self.go(self.NAMES, ["home.worker3"], live)], ["home.worker3"])

    def test_the_highest_number_goes_first_and_only_one_for_each_group_and_role(self):
        names = [*self.NAMES, "home.worker10", "search.worker1", "search.worker2", "home.checker2"]
        extras = ["home.worker2", "home.worker3", "home.worker10", "search.worker2", "home.checker2"]
        got = self.go(names, extras, names)
        self.assertEqual(sorted(n for n, _ in got), ["home.checker2", "home.worker10", "search.worker2"])

    def test_a_busy_window_a_fresh_one_and_a_group_with_ready_jobs_stay(self):
        live = ["home.worker1", "home.worker2", "home.worker3"]
        self.assertEqual(self.go(self.NAMES, ["home.worker2", "home.worker3"], live, busy=["home.worker3"]),
                         [("home.worker2", "idle for 10 minutes")])
        self.assertEqual(self.go(self.NAMES, ["home.worker3"], live, fresh=["home.worker3"]), [])
        self.assertEqual(self.go(self.NAMES, ["home.worker3"], live, ready={("home", "worker"): [4]}), [])
        self.assertEqual(self.go(self.NAMES, ["home.worker3"], live, opened=[("home", "worker")]), [])
        self.assertEqual(len(self.go(self.NAMES, ["home.worker3"], live, ready={("home", "checker"): [4]})), 1)

    def test_it_never_goes_below_what_the_user_started_counting_live_windows(self):
        extras = ["home.worker2"]
        got = self.go(["home.worker1", "home.worker2"], extras, ["home.worker2"])
        self.assertEqual(got, [])  # the user's worker1 is dead
        self.assertEqual(len(self.go(["home.worker1", "home.worker2"], extras, ["home.worker1", "home.worker2"])), 1)
        got = self.go(["home.worker1", "home.worker2", "home.worker3"], ["home.worker3"],
                      ["home.worker2", "home.worker3"])
        self.assertEqual(got, [])  # the user's worker1 is dead, so worker3 must stay

    def test_a_dead_extra_closes_after_the_same_time(self):
        self.assertEqual(self.go(self.NAMES, ["home.worker2"], ["home.worker1"], now=599), [])
        self.assertEqual(self.go(self.NAMES, ["home.worker2"], ["home.worker1"], now=600),
                         [("home.worker2", "no live worker for 10 minutes")])

    def test_note_idle_counts_from_the_first_sight_the_last_job_or_the_last_work(self):
        idle = {}
        self.assertEqual(scale.note_idle(idle, {"home.worker2"}, set(), {}, 1000), {"home.worker2": 1000})
        self.assertEqual(scale.note_idle(idle, {"home.worker2"}, set(), {}, 1010), {"home.worker2": 1000})
        self.assertEqual(scale.note_idle(idle, {"home.worker2"}, {"home.worker2"}, {}, 1020), {})  # a job resets it
        self.assertEqual(scale.note_idle(idle, {"home.worker2"}, set(), {}, 1030), {"home.worker2": 1030})
        got = scale.note_idle(idle, {"home.worker2"}, set(), {"home.worker2": 1035}, 1040)
        self.assertEqual(got, {"home.worker2": 1035})
        self.assertEqual(scale.note_idle(idle, set(), set(), {}, 1050), {})  # gone from the windows


class CloseTest(RealmCase):
    """Rounds of the scaler that close windows, with no real windows and no real broker."""

    def setUp(self):
        super().setUp()
        self.realm = realm_with(max_workers=5)
        self.realm.state.mkdir(parents=True)
        self.calls, self.said, self.retired, self.boom, self.refuse = [], [], [], None, None
        self.worked, self.asked = {}, []
        self.windows = launcher.Windows(self.realm, run=self.osa)
        self.windows._save({"dispatcher1": 1, "home.top": 9, "home.worker1": 2, "home.checker1": 3, "home.worker2": 4})
        self.windows._save(["home.worker2"], self.windows.marks)
        self.mem = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}
        self.seen = ({}, set(), {"dispatcher1", "home.worker1", "home.checker1", "home.worker2"}, 0, 0.0)

    def osa(self, script, *args):
        if script in (launcher.SCREEN, launcher.PLACE):
            return ""
        if self.boom and script == launcher.CLOSE:
            raise self.boom
        self.calls.append((script, *args))
        return str(100 + len(self.calls))

    def retire(self, name):
        if self.refuse:
            raise self.refuse
        self.retired.append(name)

    def look(self, realm):
        return self.seen

    def ledger(self, realm, since):
        self.asked.append(since)
        return self.worked

    def step(self, now, windows=None, mem=None):
        scale.step(self.realm, windows or self.windows, self.mem if mem is None else mem, self.said.append, now,
                   look=self.look, retire=self.retire, worked=self.ledger)

    def closed(self):
        return [c for c in self.calls if c[0] == launcher.CLOSE]

    def test_an_extra_closes_after_the_idle_time_and_not_before(self):
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER - 10)
        self.assertEqual(self.closed(), [])
        self.assertEqual(self.asked, [])  # the ledger is not read while nothing is about to close
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.closed(), [(launcher.CLOSE, 4)])
        self.assertEqual(self.retired, ["home.worker2"])
        self.assertNotIn("home.worker2", self.windows.all())
        self.assertEqual(self.windows.extras(), set())
        self.assertEqual(self.said, ["scaler closed home.worker2: idle for 10 minutes"])

    def test_a_job_resets_the_clock(self):
        self.step(1000)
        self.seen = ({}, {"home.worker2"}, self.seen[2], 1, 0.0)
        self.step(1500)
        self.seen = ({}, set(), self.seen[2], 0, 0.0)
        self.step(1510)
        self.step(1000 + scale.IDLE_AFTER + 10)
        self.assertEqual(self.closed(), [])
        self.step(1510 + scale.IDLE_AFTER)
        self.assertEqual(len(self.closed()), 1)

    def test_recent_work_in_the_ledger_resets_the_clock_too(self):
        self.step(1000)
        self.worked = {"home.worker2": 1000 + scale.IDLE_AFTER - 5}  # a job that began and ended between two rounds
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.closed(), [])
        self.assertEqual(self.asked, [1000])
        self.step(1000 + 2 * scale.IDLE_AFTER - 5)
        self.assertEqual(len(self.closed()), 1)

    def test_a_window_the_user_started_or_with_no_mark_never_closes(self):
        self.windows._save([], self.windows.marks)
        self.step(1000)
        self.step(1000 + 10 * scale.IDLE_AFTER)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.retired, [])
        self.assertEqual(len(self.windows.all()), 5)

    def test_a_window_with_a_job_never_closes(self):
        self.seen = ({}, {"home.worker2"}, self.seen[2], 1, 0.0)
        self.step(1000)
        self.step(1000 + 10 * scale.IDLE_AFTER)
        self.assertEqual(self.calls, [])

    def test_the_floor_holds_when_a_window_the_user_started_is_dead(self):
        self.seen = ({}, set(), {"dispatcher1", "home.checker1", "home.worker2"}, 0, 0.0)  # the user's worker1 is dead
        self.step(1000)
        self.step(1000 + 2 * scale.IDLE_AFTER)
        self.assertEqual(self.closed(), [])
        self.assertIn("home.worker2", self.windows.all())

    def test_ready_work_blocks_closing_then_it_goes(self):
        self.seen = ({("home", "worker"): [7]}, set(), self.seen[2], 0, 0.0)
        self.step(1000)
        self.step(1000 + 2 * scale.IDLE_AFTER)
        self.assertEqual(self.calls, [])
        self.seen = ({}, set(), self.seen[2], 0, 0.0)
        self.step(1000 + 2 * scale.IDLE_AFTER + 10)
        self.assertEqual(len(self.closed()), 1)

    def test_a_dead_extra_closes_after_the_same_time(self):
        self.seen = ({}, set(), {"dispatcher1", "home.worker1", "home.checker1"}, 0, 0.0)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER - 10)
        self.assertEqual(self.closed(), [])
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.said, ["scaler closed home.worker2: no live worker for 10 minutes"])

    def test_one_window_for_each_group_and_role_in_a_round_highest_first(self):
        self.windows._save({**self.windows.all(), "home.worker3": 5, "home.worker4": 6})
        self.windows._save(["home.worker2", "home.worker3", "home.worker4"], self.windows.marks)
        self.seen = ({}, set(), {*self.seen[2], "home.worker3", "home.worker4"}, 0, 0.0)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.retired, ["home.worker4"])
        self.step(1000 + scale.IDLE_AFTER + 10)
        self.assertEqual(self.retired, ["home.worker4", "home.worker3"])

    def test_marks_survive_a_scaler_restart_and_the_clock_starts_again(self):
        self.step(1000)
        later = launcher.Windows(self.realm, run=self.osa)
        fresh = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}
        self.step(1000 + 5 * scale.IDLE_AFTER, later, fresh)
        self.assertEqual(self.closed(), [])  # the new scaler saw it idle for no time yet
        self.step(1000 + 6 * scale.IDLE_AFTER, later, fresh)
        self.assertEqual(len(self.closed()), 1)

    def test_the_marks_go_away_on_close_and_down_and_a_reused_name_is_the_users(self):
        self.windows.close("home.worker2")
        self.assertEqual(self.windows.extras(), set())
        self.windows.open("home.worker2", "/x/fleet worker alpha worker2 worker")
        self.assertEqual(self.windows.extras(), set())
        self.windows.open("home.worker3", "/x/fleet worker alpha worker3 worker", extra=True)
        self.windows.open("home.worker3", "/x/fleet worker alpha worker3 worker")  # asked for by hand
        self.assertEqual(self.windows.extras(), set())
        self.windows.open("home.worker4", "/x/fleet worker alpha worker4 worker", extra=True)
        real = launcher.Windows
        with mock.patch.object(cli.launcher, "Windows", lambda realm: real(realm, run=self.osa)), \
                mock.patch.object(cli, "running", lambda realm: False):
            cli.down(self.realm, types.SimpleNamespace(epic=""))
        self.assertEqual((self.windows.all(), self.windows.extras()), ({}, set()))

    def test_up_makes_an_extra_the_users_even_though_it_is_open(self):
        self.windows.open("home.worker3", "/x/fleet worker alpha worker3 worker", extra=True)
        self.windows.open("home.worker4", "/x/fleet worker alpha worker4 worker", extra=True)
        self.assertEqual(self.windows.extras(), {"home.worker2", "home.worker3", "home.worker4"})
        real = launcher.Windows
        args = types.SimpleNamespace(epic="home", workers=3, checkers=1)
        with mock.patch.object(cli.launcher, "Windows", lambda realm: real(realm, run=self.osa)), \
                mock.patch.object(cli.secret, "read", lambda *a: ""), mock.patch.object(cli, "start_broker"), \
                mock.patch.object(cli, "background"):
            cli.up(self.realm, args)
        self.assertEqual(self.windows.extras(), {"home.worker4"})  # workers 2 and 3 were asked for; worker4 was not
        self.seen = ({}, set(), {*self.seen[2], "home.worker3", "home.worker4"}, 0, 0.0)
        self.step(1000)
        self.step(1000 + 5 * scale.IDLE_AFTER)
        self.assertEqual(self.retired, ["home.worker4"])  # the others stay: they are the user's now
        self.assertEqual(sorted(self.windows.all()), ["broker", "dispatcher1", "home.checker1", "home.dispatcher1",
                                                      "home.top", "home.worker1", "home.worker2", "home.worker3",
                                                      "scaler", "top"])  # the helper windows stay too

    def test_a_replaced_window_keeps_what_it_was(self):
        self.windows._save({**self.windows.all(), "home.worker3": 5})  # the user's worker3 and the extra worker2, dead
        live = {"dispatcher1", "home.worker1", "home.checker1"}
        self.seen = ({("home", "worker"): [1, 2, 3]}, {"home.worker1"}, live, 1, 0.0)
        self.step(1000)
        self.step(1000 + scale.GRACE + 1)  # neither said hello
        self.assertEqual(len(self.calls), 4)  # worker4, then worker2, worker3 and worker4 again, same names
        self.assertEqual(self.windows.extras(), {"home.worker2", "home.worker4"})

    def test_a_new_extra_is_marked(self):
        self.seen = ({("home", "worker"): [1]}, {"home.worker1", "home.worker2"}, self.seen[2], 2, 0.0)
        self.step(1000)
        self.assertEqual(self.windows.extras(), {"home.worker2", "home.worker3"})
        self.assertIn("scaler opened home.worker3: 1 ready worker jobs, 0 idle", self.said)

    def test_a_refusal_leaves_the_window_open_says_nothing_and_asks_again_later(self):
        self.refuse = broker.Refused("unknown op 'retire'")  # an older broker, or a job that just began
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.step(1000 + scale.IDLE_AFTER + 10)
        self.assertEqual((self.calls, self.said), ([], []))
        self.assertIn("home.worker2", self.windows.all())
        self.refuse = None
        self.step(1000 + 2 * scale.IDLE_AFTER + 10)  # asked once more after another idle time
        self.assertEqual(self.retired, ["home.worker2"])

    def test_a_close_that_times_out_keeps_the_window_listed_backs_off_and_says_so_once(self):
        self.boom = subprocess.TimeoutExpired("osascript", 30)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.said, ["scaler could not close home.worker2 (TimeoutExpired); it will wait before it"
                                     " tries again"])
        self.assertIn("home.worker2", self.windows.all())
        self.assertEqual(self.windows.extras(), {"home.worker2"})
        self.step(1000 + scale.IDLE_AFTER + 10)  # backing off
        self.assertEqual(self.retired, ["home.worker2"])
        self.step(1000 + scale.IDLE_AFTER + scale.FIRST_WAIT)
        self.assertEqual(len(self.said), 1)  # not said again
        self.boom = None
        self.step(1000 + scale.IDLE_AFTER + 3 * scale.FIRST_WAIT)
        self.assertNotIn("home.worker2", self.windows.all())
        self.assertEqual(self.said[-1], "scaler closed home.worker2: idle for 10 minutes")

    def test_a_failed_close_does_not_stop_opening_and_closing_waits_for_its_own_time(self):
        self.boom = subprocess.TimeoutExpired("osascript", 30)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)  # the close times out
        self.assertEqual(self.retired, ["home.worker2"])
        later = 1000 + scale.IDLE_AFTER + 10
        self.seen = ({("home", "worker"): [7]}, {"home.worker1", "home.worker2"}, self.seen[2], 2, 0.0)
        self.step(later)  # both workers have jobs and a third job is ready
        self.assertIn("home.worker3", self.windows.all())
        self.assertIn("scaler opened home.worker3: 1 ready worker jobs, 0 idle", self.said)
        self.assertEqual(self.mem["failed"], False)
        self.assertEqual(self.mem["wait"], scale.FIRST_WAIT)

    def test_closing_is_not_tried_again_until_its_own_wait_ends_and_then_it_is(self):
        self.boom = subprocess.TimeoutExpired("osascript", 30)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.assertEqual(self.retired, ["home.worker2"])
        self.step(1000 + scale.IDLE_AFTER + scale.FIRST_WAIT - 1)
        self.assertEqual(self.retired, ["home.worker2"])  # still waiting
        self.step(1000 + scale.IDLE_AFTER + scale.FIRST_WAIT)
        self.assertEqual(self.retired, ["home.worker2", "home.worker2"])
        self.boom = None
        self.step(1000 + scale.IDLE_AFTER + 3 * scale.FIRST_WAIT)  # the wait doubled to 120 seconds
        self.assertEqual(len(self.retired), 3)
        self.assertNotIn("home.worker2", self.windows.all())

    def test_repeated_close_failures_give_one_note(self):
        self.boom = subprocess.TimeoutExpired("osascript", 30)
        self.step(1000)
        now, waits = 1000 + scale.IDLE_AFTER, []
        for _ in range(5):
            self.step(now)
            waits.append(self.mem["close_until"] - now)
            now = self.mem["close_until"]
        self.assertEqual(waits, [60, 120, 240, 480, 900])
        self.assertEqual(len(self.said), 1)
        self.assertEqual((self.mem["until"], self.mem["wait"], self.mem["failed"]), (0, scale.FIRST_WAIT, False))

    def test_a_successful_close_leaves_the_open_back_off_alone(self):
        self.mem.update(until=5000, wait=240, failed=True)
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.assertNotIn("home.worker2", self.windows.all())
        self.assertEqual((self.mem["until"], self.mem["wait"], self.mem["failed"]), (5000, 240, True))

    def test_a_retire_that_gets_no_answer_leaves_the_window_open_and_asks_again_after_another_idle_time(self):
        asked = []

        def retire(name):
            asked.append(name)
            raise TimeoutError("timed out")

        def step(now):
            scale.step(self.realm, self.windows, self.mem, self.said.append, now, look=self.look, retire=retire,
                       worked=self.ledger)

        step(1000)
        step(1000 + scale.IDLE_AFTER)  # does not escape
        self.assertEqual((asked, self.said, self.closed()), (["home.worker2"], [], []))
        self.assertIn("home.worker2", self.windows.all())
        self.assertEqual(self.windows.extras(), {"home.worker2"})
        step(1000 + scale.IDLE_AFTER + 10)
        step(1000 + 2 * scale.IDLE_AFTER + 9)
        self.assertEqual(asked, ["home.worker2"])
        step(1000 + 2 * scale.IDLE_AFTER + 10)
        self.assertEqual(asked, ["home.worker2", "home.worker2"])

    def test_a_window_that_is_already_gone_is_dropped_without_a_crash(self):
        self.boom = OSError("no such window")  # it ended by itself after it was retired
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER)
        self.assertNotIn("home.worker2", self.windows.all())
        self.assertEqual(self.windows.extras(), set())
        self.assertEqual(self.said, ["scaler closed home.worker2: idle for 10 minutes"])

    def test_nothing_opens_and_closes_in_a_loop(self):
        ready, opens, closes = {}, [], []
        self.windows._save({"dispatcher1": 1, "home.top": 9, "home.worker1": 2, "home.checker1": 3})
        self.windows._save([], self.windows.marks)

        def look(realm):
            names = set(self.windows.all())
            busy = {"home.worker1"} if ready else set()
            return dict(ready), busy, names, len(busy), 0.0

        def step(now):
            before = set(self.windows.all())
            scale.step(self.realm, self.windows, self.mem, self.said.append, now, look=look, retire=self.retire,
                       worked=self.ledger)
            opens.extend(set(self.windows.all()) - before)
            closes.extend(before - set(self.windows.all()))

        for round_ in range(1000):  # 10 seconds each; ready work comes in bursts of one minute, every 2 hours
            ready.clear()
            if round_ % 720 < 6:
                ready[("home", "worker")] = [1, 2, 3]
            step(1000 + 10 * round_)
        self.assertEqual(len(opens), 6)  # three windows for each of two bursts, and no more
        self.assertEqual(len(closes), len(opens))
        self.assertEqual(sorted(self.windows.all()), ["dispatcher1", "home.checker1", "home.top", "home.worker1"])

    def dispatchers(self, ready, busy, extra=True):
        more = {"dispatcher2": 2} if extra else {}
        self.windows._save({"dispatcher1": 1, "home.top": 9, "home.worker1": 3, **more})
        self.windows._save(["dispatcher2"] if extra else [], self.windows.marks)
        live = set(self.windows.all())
        self.seen = ({("", "dispatcher"): ready} if ready else {}, busy, live, sum(busy.values()), 0.0)

    def test_a_ready_goal_waits_more_than_the_limit_before_one_more_dispatcher_and_the_clock_forgets_it(self):
        self.dispatchers([1], {"dispatcher1": launcher.PLAN_SLOTS}, extra=False)
        self.step(1000)
        self.step(1000 + scale.SLOT_WAIT)
        self.assertEqual(self.calls, [])
        self.step(1000 + scale.SLOT_WAIT + 1)
        self.assertEqual(sorted(self.windows.all()), ["dispatcher1", "dispatcher2", "home.top", "home.worker1"])
        self.assertEqual(self.said, ["scaler opened dispatcher2: 1 ready dispatcher jobs, 0 idle"])
        self.dispatchers([], {}, extra=False)
        self.step(2000)
        self.assertEqual(self.mem["ready"], {})  # no longer ready: forgotten

    def test_an_extra_with_a_plan_still_running_does_not_close_and_an_idle_one_does(self):
        self.dispatchers([], {"dispatcher2": 1})
        self.step(1000)
        self.step(1000 + scale.IDLE_AFTER + 10)
        self.assertEqual((self.closed(), self.retired), ([], []))
        self.dispatchers([], {})
        self.step(2000)
        self.step(2000 + scale.IDLE_AFTER)
        self.assertEqual(self.retired, ["dispatcher2"])
        self.assertEqual(len(self.closed()), 1)

    def test_a_goal_that_waits_for_its_jobs_is_not_ready_and_opens_nothing(self):
        b = EpicBroker(self.realm)
        self.addCleanup(b.db.close)
        goal, job = b.submit("g", "x", kind="plan"), b.submit("w", "x")
        b.db.execute("UPDATE jobs SET parent = ? WHERE id = ?", (goal, job))
        ready, busy, live, _, _ = scale.read(self.realm, is_alive=lambda pid: True)
        self.assertNotIn(("", "dispatcher"), ready)
        self.assertEqual(scale.wait_clock({}, ready, 5), set())
        late, full = {("", "dispatcher")}, {"dispatcher1": launcher.PLAN_SLOTS}
        opens = scale.decide(self.realm, ["dispatcher1"], {"dispatcher1"}, full, set(), ready, 4, 0.0, late)
        self.assertEqual([n for n, _, _ in opens if "dispatcher" in n], [])
