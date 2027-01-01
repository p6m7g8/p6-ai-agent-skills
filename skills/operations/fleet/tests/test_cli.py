import types

from .helpers import RealmCase

from fleet import cli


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
