"""Point 5 and 10: `down --epic` is remembered and shown, an epic has its own `fleet top` view, and REQUESTS lists
only the user's own goals."""
import json
import types
from unittest import mock

from .test_top_tree import TreeCase
from fleet import cli, launcher


class ClosedEpicTest(TreeCase):
    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True, exist_ok=True)
        self.windows_of = launcher.Windows(self.realm)
        self.windows_of._save({"top": 1, "dispatcher1": 2, "docs.top": 3, "docs.worker1": 4, "other.top": 5})
        closer = mock.patch.object(launcher.Windows, "close", lambda w, name: w._save(
            {n: i for n, i in w.all().items() if n != name}))
        closer.start()
        self.addCleanup(closer.stop)

    def closed_file(self):
        path = self.realm.state / "closed.json"
        return json.loads(path.read_text()) if path.exists() else []

    def test_down_epic_is_remembered_and_up_epic_forgets_it(self):
        cli.down(self.realm, types.SimpleNamespace(epic="docs"))
        self.assertEqual(self.closed_file(), ["docs"])
        self.assertEqual(sorted(self.windows_of.all()), ["dispatcher1", "other.top", "top"])
        self.assertEqual(self.windows_of.closed(), {"docs"})
        start = types.SimpleNamespace(epic="docs", workers=None, checkers=None)
        with mock.patch.multiple(cli, secret=mock.DEFAULT, start_broker=mock.DEFAULT, background=mock.DEFAULT), \
                mock.patch.object(launcher.Windows, "open"):
            cli.up(self.realm, start)
        self.assertEqual(self.closed_file(), [])

    def test_a_plain_down_then_up_keeps_nothing_closed(self):
        with mock.patch.object(cli, "running", return_value=False):
            cli.down(self.realm, types.SimpleNamespace(epic=""))
        self.assertEqual(self.closed_file(), [])  # so epics with ready jobs open again by themselves
        self.assertEqual(self.windows_of.all(), {})

    def test_top_and_status_say_the_epic_is_closed_and_how_to_open_it(self):
        job = self.make("g", "plan", epic="docs")
        self.windows_of.set_closed("docs")
        snap = self.snap()
        self.assertEqual(snap["closed"], ["docs"])
        row = next(j for j in snap["jobs"] if j["id"] == job)
        self.assertIn(f"fleet up {self.realm.name} --epic docs", row["why"])
        for status in (False, True):
            lines, _, _ = self.draw(snap, status=status)
            fix = f"open it with fleet up {self.realm.name} --epic docs"
            self.assertIn(f"Closed   epic docs: its queued jobs wait; {fix}", "\n".join(lines))

    def test_an_epic_view_shows_only_that_epic(self):
        self.make("in docs", "plan", epic="docs")
        self.make("in other", "plan", epic="other")
        self.windows_of.set_closed("other")
        snap = self.snap(epic="docs")
        self.assertEqual({j["epic"] for j in snap["jobs"]}, {"docs"})
        self.assertEqual({r["epic"] for r in snap["rows"]}, {"docs"})
        self.assertEqual(snap["helpers"], [])
        self.assertEqual(snap["closed"], [])  # `other` is not this epic's business
        self.assertEqual([q["title"] for q in snap["requests"]], ["in docs"])

    def test_requests_are_only_the_users_own_goals(self):
        top = self.make("top goal", "plan")
        epic_goal = self.make("epic goal", "plan", parent=top, epic="docs")
        work = self.make("work", parent=epic_goal, epic="docs")
        self.assertIsNotNone(work)
        snap = self.snap()
        self.assertEqual([q["title"] for q in snap["requests"]], ["top goal"])
        lines, _, _ = self.draw(snap)
        self.assertIn("epic goal", "\n".join(lines))  # it appears under its epic
