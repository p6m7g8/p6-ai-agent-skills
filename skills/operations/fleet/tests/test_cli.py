import contextlib
import fcntl
import io
import threading
import types
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import broker, cli, config


class OnlyOneTest(RealmCase):
    def test_a_second_copy_of_a_helper_ends_at_once(self):
        self.realm.state.mkdir(parents=True)
        args, ran = types.SimpleNamespace(command="slack"), []
        second = cli.only_one(lambda realm: ran.append("second"))

        def first(realm):
            ran.append("first")
            second(realm, args)

        cli.only_one(first)(self.realm, args)
        self.assertEqual(ran, ["first"])
        second(self.realm, args)
        self.assertEqual(ran, ["first", "second"])


class WaitGoneTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        self.hold = open(self.realm.state / "broker.lock", "a", encoding="utf-8")
        self.addCleanup(self.hold.close)
        fcntl.flock(self.hold, fcntl.LOCK_EX)

    def test_waits_until_the_old_broker_is_gone(self):
        threading.Timer(0.3, self.hold.close).start()
        cli.wait_gone(self.realm)
        self.assertTrue(self.hold.closed)

    def test_says_so_when_something_will_not_stop(self):
        with self.assertRaisesRegex(SystemExit, "broker has not stopped"):
            cli.wait_gone(self.realm, seconds=0.2)


class PlanWindowsTest(RealmCase):
    def plan(self, have=(), **more):
        args = types.SimpleNamespace(**{"epic": "", "workers": 1, "checkers": 1, **more})
        return dict(cli.plan_windows(self.realm, args, have))

    def test_an_epic_gets_its_own_windows(self):
        plan = self.plan(have=["top"], epic="search", workers=2)
        self.assertEqual(list(plan), ["search.dispatcher1", "search.worker1", "search.worker2", "search.checker1"])
        self.assertTrue(all(command.endswith(" --epic search") for command in plan.values()))

    def test_the_worker_limit_covers_every_group(self):
        most = self.realm.max_workers
        have = list(self.plan(workers=most))
        self.assertEqual(self.plan(have=have, workers=most), {})
        for bad in ({"epic": "search"}, {"workers": most + 1}, {"checkers": 0}):
            with self.assertRaises(SystemExit):
                self.plan(have=have, **bad)


class SubmitTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "research": "free"})
        self.b = broker.Broker(self.realm)
        self.addCleanup(self.b.db.close)

    def submit(self, *flags):
        """Run the real command line against a real broker. Returns the new job."""
        with mock.patch.object(cli.config, "load", lambda name: self.realm), \
                mock.patch.object(cli.broker, "call", lambda path, op, **args: getattr(self.b, op)(**args)), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            cli.main(["submit", "alpha", "title", "goal", *flags])
        return self.b.job(int(out.getvalue().strip("#\n")))

    def test_a_goal_goes_to_the_dispatcher_unless_told_otherwise(self):
        for flags, kind in (((), "plan"), (("--plan",), "plan"), (("--epic", "search"), "plan"),
                            (("--plan", "--epic", "search"), "plan"), (("--direct",), "work"),
                            (("--research",), "research"), (("--research", "--epic", "search"), "research")):
            self.assertEqual(self.submit(*flags)["kind"], kind, flags)

    def test_an_epic_takes_no_direct_work(self):
        with self.assertRaisesRegex(SystemExit, "through its dispatcher"):
            self.submit("--direct", "--epic", "search")
        with self.assertRaises(broker.Refused):
            self.b.submit("t", "p", epic="search")

    def test_only_one_way_at_a_time(self):
        for flags in (("--direct", "--plan"), ("--direct", "--research")):
            with self.assertRaises(SystemExit):
                self.submit(*flags)
