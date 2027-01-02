"""Helper windows: `fleet up` opens a window for each helper, and it only follows that helper's log."""
import io
import types
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import broker, cli, config, follow, launcher, scale, top

ALL = ("broker", "scaler", "github-writer", "slack", "inbox", "reader")


class Fake(RealmCase):
    """`up` and `down` with no iTerm, no Keychain, no helpers, and no broker."""

    def setUp(self):
        super().setUp()
        self.opened, self.closed, self.started, self.logins, self.up_now = [], [], [], {"claude", "github"}, False
        real = self.real = launcher.Windows
        for patch in (mock.patch.object(cli.launcher, "Windows", lambda realm: real(realm, run=self.osa)),
                      mock.patch.object(cli.secret, "read", lambda *a: ""),
                      mock.patch.object(cli.secret, "have", lambda realm, what: what in self.logins),
                      mock.patch.object(cli, "start_broker"),
                      mock.patch.object(cli, "background", lambda realm, name: self.started.append(name)),
                      mock.patch.object(cli, "running", lambda realm: self.up_now)):
            patch.start()
            self.addCleanup(patch.stop)
        self.windows = real(self.realm, run=self.osa)

    def osa(self, script, *args):
        if script == launcher.OPEN:
            self.opened.append((args[0], args[1]))
            return str(100 + len(self.opened))
        if script == launcher.CLOSE:
            self.closed.append(args[0])
        return ""

    def use(self, **more):
        self.realm = config.parse({**RAW, "name": "alpha", **more})
        self.windows = self.real(self.realm, run=self.osa)

    def up(self, **more):
        cli.up(self.realm, types.SimpleNamespace(**{"epic": "", "workers": None, "checkers": None, **more}))
        self.up_now = True

    def helper_titles(self):
        return sorted(t for t, _ in self.opened if t.startswith("alpha (") and t.split("(")[1][:-1] in ALL)


class UpTest(Fake):
    def test_up_opens_one_window_for_each_helper_it_starts(self):
        self.up()
        names = [n for n in self.windows.all() if n in ALL]
        self.assertEqual(names, cli.started(self.realm))
        self.assertIn("broker", names)
        self.assertIn("scaler", names)
        self.assertEqual(self.helper_titles(), sorted(f"alpha ({n})" for n in names))
        self.assertEqual([c.split()[-3:] for t, c in self.opened if t in self.helper_titles()],
                         [["follow", "alpha", n] for n in names])

    def test_no_window_for_a_helper_without_its_login_or_config(self):
        self.logins = {"claude"}
        self.up()
        self.assertNotIn("github-writer", self.windows.all())
        self.assertNotIn("inbox", self.windows.all())

    def test_a_second_up_opens_no_duplicates(self):
        self.up()
        count = len(self.opened)
        self.up()
        self.assertEqual(len(self.opened), count)

    def test_a_helper_without_a_window_gets_one_and_others_keep_theirs(self):
        self.up()
        self.windows.close("scaler")
        before = len(self.opened)
        self.up()
        self.assertEqual([t for t, _ in self.opened[before:]], ["alpha (scaler)"])

    def test_down_closes_the_helper_windows_and_down_epic_leaves_them(self):
        self.up()
        self.up(epic="ep")
        cli.down(self.realm, types.SimpleNamespace(epic="ep"))
        self.assertTrue({"broker", "scaler"} <= set(self.windows.all()))
        self.assertFalse([n for n in self.windows.all() if n.startswith("ep.")])
        with mock.patch.object(cli, "running", lambda realm: False):
            cli.down(self.realm, types.SimpleNamespace(epic=""))
        self.assertEqual(self.windows.all(), {})


class NamesTest(Fake):
    def test_titles(self):
        for name in ALL:
            self.assertEqual(launcher.window_title(self.realm, name), f"alpha ({name})")

    def test_they_are_not_workers(self):
        for name in ALL:
            self.assertEqual(launcher.group_of(name), "")
            self.assertRegex(launcher.helper_window(self.realm, name)[1], launcher.SAFE)
        self.assertEqual(launcher.count_role(ALL, "worker") + launcher.count_role(ALL, "checker"), 0)

    def test_the_scaler_never_opens_replaces_or_closes_them(self):
        names = [*ALL, "top", "dispatcher1"]
        ready = {("", "reader"): [3], ("", "plan"): [4]}
        got = scale.decide(self.realm, names, {"dispatcher1"}, {}, set(), ready, 1, 0.0)
        self.assertEqual(got, [])
        since = {n: 0 for n in names}  # even marked as extras and long idle, they never close
        self.assertEqual(scale.shut(names, set(ALL), set(), {}, set(), {}, set(), since, 10 ** 6), [])

    def test_a_scaler_round_leaves_a_helper_window_alone(self):
        self.windows.open("broker", f"{launcher.BIN} follow alpha broker")
        mem = {"waiting": {}, "until": 0, "wait": scale.FIRST_WAIT, "failed": False}
        look = lambda realm: ({}, {}, set(), 0, 0.0)  # noqa: E731
        scale.step(self.realm, self.windows, mem, lambda text: None, now=10 ** 6, look=look)
        self.assertEqual(list(self.windows.all()), ["broker"])
        self.assertEqual(self.closed, [])


class TopTest(Fake):
    def setUp(self):
        super().setUp()
        self.b = broker.Broker(self.realm)
        self.addCleanup(self.b.db.close)
        self.b.hello("ep.worker1", "worker", 1, epic="ep")
        self.realm.state.mkdir(parents=True, exist_ok=True)

    def test_each_helper_has_one_row_and_a_window_adds_none(self):
        self.windows.open("broker", f"{launcher.BIN} follow alpha broker")
        self.windows.open("ep.worker1", f"{launcher.BIN} worker alpha ep.worker1 worker")
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        self.assertEqual([h["name"] for h in snap["helpers"]], ["broker", "scaler", "github-writer"])
        self.assertEqual([r["name"] for r in snap["rows"]], ["ep.worker1"])
        self.assertEqual([h["worker"] for h in snap["helpers"]], ["broker", "", ""])  # Enter goes to its window

    def test_a_window_for_a_helper_the_config_does_not_want_has_no_row(self):
        self.windows.open("inbox", f"{launcher.BIN} follow alpha inbox")
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        self.assertNotIn("inbox", [r["name"] for r in snap["rows"]])


class FollowTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm.state.mkdir(parents=True)
        self.path = self.realm.state / "broker.log"
        self.out = io.StringIO()

    def go(self, *steps):
        """Run the viewer; each step runs between two looks, and the viewer ends when they are used up."""
        todo = list(steps)

        def pause(seconds):
            if not todo:
                raise KeyboardInterrupt
            todo.pop(0)()
        follow.run(self.realm, "broker", self.out, pause)
        return self.out.getvalue()

    def test_it_shows_the_last_lines_then_follows(self):
        self.path.write_text("".join(f"line {n}\n" for n in range(100)))
        shown = self.go(lambda: self.path.write_text(self.path.read_text() + "new line\n"))
        self.assertNotIn("line 59\n", shown)
        self.assertTrue(shown.endswith("line 99\nnew line\n"))

    def test_it_strips_control_sequences(self):
        self.path.write_bytes(b"ok \x1b[31mred\x1b[0m \x1b]0;evil title\x07end \x1b[2J\x07\r\x1b[Hgone\x00 \xc2\x9b\n")
        self.assertEqual(self.go(), "ok red end \ngone \n")

    def test_a_missing_log_is_waited_for(self):
        shown = self.go(lambda: None, lambda: self.path.write_text("here\n"))
        self.assertEqual(shown, "waiting for broker.log\nhere\n")

    def test_a_truncated_log_starts_again(self):
        self.path.write_text("old one\nold two\n")
        shown = self.go(lambda: self.path.write_text("new\n"))
        self.assertEqual(shown, "old one\nold two\n-- the log started again --\nnew\n")

    def test_it_holds_no_lock_and_only_a_helper_can_be_followed(self):
        self.path.write_text("x\n")
        self.go()
        self.assertEqual(list(self.realm.state.glob("*.lock")), [])
        with self.assertRaises(SystemExit):
            follow.run(self.realm, "worker1", self.out, lambda s: None)


class HelperLoopTest(RealmCase):
    def test_a_helper_says_when_it_starts_and_stops_and_no_more_than_that(self):
        self.realm.state.mkdir(parents=True)
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            cli.only_one(lambda realm: None)(self.realm, types.SimpleNamespace(command="inbox"))
        lines = out.getvalue().splitlines()
        self.assertEqual([line.split(" ", 1)[1].split(",")[0] for line in lines], ["inbox started", "inbox stopped"])
