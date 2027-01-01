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
