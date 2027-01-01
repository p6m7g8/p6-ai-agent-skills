import io
from unittest import mock

from .helpers import RAW, RealmCase

from fleet import config, launcher, runner, top


class FakeTerminal(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self.tty = tty
        self.writes = []

    def isatty(self):
        return self.tty

    def write(self, text):
        self.writes.append(text)
        return super().write(text)


class AnnounceTest(RealmCase):
    def test_writes_the_exact_sequence_in_one_write(self):
        out = FakeTerminal()
        launcher.announce(self.realm, "worker1", out)
        title = launcher.window_title(self.realm, "worker1")
        self.assertEqual(out.writes, [f"\x1b]0;{title}\x07"])

    def test_nothing_is_written_when_not_a_terminal(self):
        out = FakeTerminal(tty=False)
        launcher.announce(self.realm, "worker1", out)
        self.assertEqual(out.writes, [])

    def test_control_characters_are_removed(self):
        out = FakeTerminal()
        with mock.patch.object(launcher, "window_title", return_value="p6\x07\x1b]0;x\n\ty [m]"):
            launcher.announce(self.realm, "worker1", out)
        self.assertEqual(out.writes, ["\x1b]0;p6]0;xy [m]\x07"])

    def test_an_odd_name_does_not_raise(self):
        out = FakeTerminal()
        launcher.announce(self.realm, "foo", out)
        self.assertEqual(out.writes, [])

    def test_loop_announces_again_after_a_job(self):
        calls = []
        with mock.patch.object(runner, "step", side_effect=[None, KeyboardInterrupt]), \
                mock.patch.object(runner.secret, "read", return_value="t"), \
                mock.patch.object(runner.broker, "call"), \
                mock.patch.object(runner.board, "safely", return_value=None), \
                mock.patch.object(launcher, "announce", side_effect=lambda *a: calls.append(a)):
            runner.loop(self.realm, "worker1", "worker")
        self.assertEqual(len(calls), 3)  # at start, then before each of the two rounds

    def test_top_announces_before_curses(self):
        order = []
        with mock.patch.object(launcher, "announce", side_effect=lambda *a: order.append(a[1])), \
                mock.patch.object(top.curses, "wrapper", side_effect=lambda *a: order.append("curses")):
            top.run(self.realm, None)
        self.assertEqual(order, ["top", "curses"])
