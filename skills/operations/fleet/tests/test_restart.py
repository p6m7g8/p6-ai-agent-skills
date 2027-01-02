"""fleet restart with the real launcher.Windows, a fake osascript, and a fake broker."""
import contextlib
import sqlite3
from unittest import mock

from .helpers import RealmCase
from fleet import broker, cli, config, launcher, restart
from fleet.gate import Refused
from fleet.sandbox import SandboxError

START = {"top": False, "dispatcher1": False, "scaler": False, "e1.top": False, "e1.worker1": False,
         "e1.worker2": True, "e1.checker1": False}


class RestartTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.up, self.events, self.busy, self.fail = True, [], set(), {}
        self.windows = launcher.Windows(self.realm, run=self.osa)
        for name, extra in START.items():
            self.windows.open(*restart.command_for(self.realm, name), extra=extra)
        self.events.clear()
        for target, key, new in ((broker, "call", self.call), (cli, "running", lambda realm: self.up),
                                 (cli, "wait_gone", self.gone), (cli, "start_helpers", self.helpers),
                                 (restart, "running_jobs", lambda realm: len(self.busy)),
                                 (restart.config, "load", lambda name: None),
                                 (restart.secret, "read", lambda realm, what: None)):
            mock.patch.object(target, key, new).start()
        self.addCleanup(mock.patch.stopall)

    def osa(self, script, *args):
        kind = "open" if script == launcher.OPEN else "close"
        self.events.append((kind, args[0]))
        if kind == "open" and self.fail.get("open") == self.kinds().count("open"):
            del self.fail["open"]
            raise OSError("osascript failed")
        return str(100 + self.kinds().count("open")) if kind == "open" else ""

    def call(self, socket, op, **args):
        self.events.append((op, args.get("name", "")))
        if op == "quit" and self.fail.get("quit"):
            raise OSError("gone")
        self.up = self.up and op != "quit"
        if op == "retire" and args["name"] in self.busy:
            raise Refused("has a running job")

    def gone(self, realm, seconds=20):
        self.locked = self.windows.depth  # the hold must be let go of here, or a scaler waiting for it never stops
        self.events.append(("gone", ""))
        if self.fail.get("gone"):
            raise SystemExit("fleet: scaler has not stopped yet; try again in a moment")

    def helpers(self, realm):
        self.events.append(("helpers", ""))
        if self.fail.get("helpers"):
            raise SystemExit("the broker did not start")
        self.up = True

    def restart(self, wait=30, **more):
        args = {"sleep": lambda s: self.busy.clear(), "lines": lambda: [], "starts": lambda: not self.fail.get("code")}
        restart.run(self.realm, wait, self.windows, **{**args, **more})

    def marks(self):
        return {n: n in self.windows.extras() for n in self.windows.all()}

    def kinds(self):
        return [e[0] for e in self.events]

    def down(self, *_):
        return cli.down(self.realm, mock.Mock(epic="")) or True

    def test_the_same_windows_come_back_with_the_same_marks(self):
        restart.save(self.realm, {**START, "e2.worker1": True})  # an epic a person closed stays closed
        self.windows.set_closed("e2")
        self.busy = {"e1.worker1"}  # a running job is waited for
        self.restart()
        self.assertEqual(self.marks(), START)
        self.assertFalse(restart.path(self.realm).exists())
        self.assertEqual(self.windows.closed(), {"e2"})
        self.assertLess(max(i for i, k in enumerate(self.kinds()) if k == "close"), self.kinds().index("helpers"))
        self.assertFalse(self.locked)

    def test_cut_off_at_each_step_then_run_again(self):
        for key, value in (("quit", True), ("gone", True), ("helpers", True), ("open", 3)):
            with self.subTest(key):
                self.setUp()
                for cut in ({key: value}, {"helpers": True}):  # a second cut-off never shrinks the record
                    self.fail.update(cut)
                    with self.assertRaisesRegex(SystemExit, "again"):
                        self.restart()
                    self.assertEqual(restart.load(self.realm), START)  # the record is whole, and private
                    self.assertEqual(restart.path(self.realm).stat().st_mode & 0o777, 0o600)
                self.fail.clear()
                self.events.clear()
                self.restart()
                self.assertEqual(len(names := [e[1] for e in self.events if e[0] == "open"]), len(set(names)))
                self.assertIn("gone", self.kinds())  # it waits for the old helpers again, though the broker is gone
                self.assertEqual(self.marks(), START)
                self.assertFalse(restart.path(self.realm).exists())

    def down_in_hold(self):  # down's own hold would wait for the restart's, so it gets a free one; its broker answers
        with mock.patch.object(launcher.Windows, "hold", lambda w: contextlib.nullcontext()), \
                mock.patch.object(cli, "running", lambda realm: False):  # down does not quit; the broker stays up
            self.down()

    def inside_hold(self, nth):  # a real `fleet down` runs right after the restart takes its nth hold
        real, count = launcher.Windows.hold, [0]

        @contextlib.contextmanager
        def hold(windows):
            with real(windows):
                count[0] += windows.depth == 1
                if windows.depth == 1 and count[0] == nth:
                    self.down_in_hold()
                yield
        return mock.patch.object(launcher.Windows, "hold", hold)

    def test_a_fleet_down_at_each_point_of_a_restart_wins(self):
        gone = lambda realm, seconds=20: self.gone(realm) or self.down()  # noqa: E731
        jobs = lambda realm: setattr(self, "up", False) or 0  # noqa: E731  the broker goes away only here
        drain = lambda realm: self.down_in_hold() or jobs(realm)  # noqa: E731
        for point, nth, wait, more, count in (
                ("the start check", 0, self.gone, {"starts": self.down}, jobs), ("wait_gone", 0, gone, {}, jobs),
                ("the first hold", 1, self.gone, {}, jobs), ("the drain", 0, self.gone, {}, drain),
                ("the second hold", 2, self.gone, {}, jobs)):
            with self.subTest(point), mock.patch("builtins.print") as shown:
                self.setUp()
                with self.inside_hold(nth), mock.patch.object(cli, "wait_gone", wait), \
                        mock.patch.object(restart, "running_jobs", count):
                    self.restart(**more)
                self.assertFalse({"helpers", "open"} & set(self.kinds()), self.events)
                self.assertEqual((restart.taken_down(self.realm), self.up), (True, point == "the first hold"))
                self.assertIn("stays down", shown.call_args.args[0])

    def test_down_then_restart_starts_nothing_until_up_and_an_epic_down_sets_no_mark(self):
        for up in (True, False):
            with self.subTest(up=up), mock.patch("builtins.print") as shown:
                self.setUp()
                self.restart()  # after the start
                self.down()
                self.up, _ = up, self.events.clear()
                self.restart()
                self.assertEqual(self.events, [])
                self.assertIn("stays down", shown.call_args.args[0])
        with mock.patch.object(cli, "open_all"):
            cli.up(self.realm, mock.Mock(epic=""))
        self.up = True
        self.restart()  # as usual
        self.assertIn("helpers", self.kinds())
        cli.down(self.realm, mock.Mock(epic="e1"))
        self.assertFalse(restart.path(self.realm).exists())

    def test_a_drain_that_ends_early_says_why_and_ctrl_c_leaves_the_fleet_working(self):
        jobs = lambda **more: mock.patch.object(restart, "running_jobs", **more)  # noqa: E731
        for busy, patch, error, message in (
                ({"e1.worker1"}, contextlib.nullcontext(), SystemExit, "jobs are still running after 10 seconds"),
                (set(), jobs(side_effect=sqlite3.Error("x")), SystemExit, "database could not"),
                (set(), mock.patch.object(broker, "call", side_effect=OSError("gone")), SystemExit, "broker could"),
                (set(), jobs(side_effect=KeyboardInterrupt), KeyboardInterrupt, "")):
            self.busy = busy
            with self.subTest(message), patch, self.assertRaisesRegex(error, message):
                self.restart(wait=10, sleep=lambda s: None)
            self.assertNotIn("quit", self.kinds())
            self.assertEqual(self.marks(), START)  # the workers retired meanwhile were opened again
            self.assertFalse(restart.path(self.realm).exists())
            self.assertNotIn(("close", "e1.worker1"), self.events)  # the window of a running job stays

    def test_nothing_is_done_inside_a_fleet_window_with_no_fleet_a_failed_check_or_an_odd_record(self):
        with self.assertRaisesRegex(SystemExit, "another terminal"):
            self.restart(lines=lambda: ["-zsh", f"python3 {launcher.BIN} worker alpha e1.worker1 worker"])
        self.up = False
        self.restart()  # windows a crash left are no fleet
        self.up = True
        for patch, message in ((mock.patch.object(config, "load", side_effect=config.ConfigError("is bad")), "bad"),
                               (mock.patch.object(restart.secret, "read", side_effect=SandboxError("no")), "no"),
                               (mock.patch.dict(self.fail, code=True), "does not start")):
            with self.subTest(message), patch, self.assertRaisesRegex(SystemExit, message):
                self.restart()
        for text in ("not json", "[]", '{"names": {"a b; rm x": true}}', '{"names": {"top": 1}}', '{"down": false}',
                     '{"names": {"../x.worker1": true}}', '{"names": {"worker1": true}}'):
            restart.path(self.realm).write_text(text)
            with self.subTest(text=text), self.assertRaisesRegex(SystemExit, "not a record"):
                self.restart()
        self.assertEqual(self.events, [])
