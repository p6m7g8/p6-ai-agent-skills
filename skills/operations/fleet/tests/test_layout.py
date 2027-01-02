import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from lib.fleet import launcher, layout

SCREEN = (0, 25, 1440, 875)


def overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


class ArrangeTest(unittest.TestCase):
    def test_counts(self):
        for n in (1, 2, 3, 7, 16, 60):
            names = [f"worker{i}" for i in range(n)]
            found = layout.arrange(names, SCREEN)
            self.assertEqual(set(found), set(names))
            rects = list(found.values())
            for l, t, r, b in rects:
                self.assertTrue(0 <= l < r <= 1440 and 25 <= t < b <= 900, (n, l, t, r, b))
                self.assertTrue(r - l >= layout.MIN_W and b - t >= layout.MIN_H)
            if n <= 16:
                self.assertFalse(any(overlap(a, b) for i, a in enumerate(rects) for b in rects[:i]), n)

    def test_no_overlap_while_a_grid_fits(self):
        for w, h in ((1440, 875), (1440, 805), (800, 1280), (1920, 1055), (1000, 600)):
            for n in range(1, 61):
                names = [f"worker{i}" for i in range(n)]
                rects = list(layout.arrange(names, (0, 25, w, h)).values())
                for l, t, r, b in rects:
                    self.assertTrue(0 <= l < r <= w and 25 <= t < b <= 25 + h, (w, h, n))
                if (w // layout.MIN_W) * (h // layout.MIN_H) >= n:
                    self.assertFalse(any(overlap(a, b) for i, a in enumerate(rects) for b in rects[:i]), (w, h, n))

    def test_one_fills_screen(self):
        self.assertEqual(layout.arrange(["top"], SCREEN), {"top": (0, 25, 1440, 900)})

    def test_tiny_screen(self):
        (l, t, r, b), = layout.arrange(["top"], (0, 0, 100, 80)).values()
        self.assertEqual((l, t, r, b), (0, 0, 100, 80))

    def test_order(self):
        names = ["reader", "b.worker2", "b.top", "worker10", "a.checker1", "worker2", "top", "dispatcher1",
                 "a.worker1", "checker1", "broker", "b.dispatcher1"]
        self.assertEqual(layout.order(names), [
            "top", "dispatcher1", "worker2", "worker10", "checker1", "a.worker1", "a.checker1", "b.top",
            "b.dispatcher1", "b.worker2", "broker", "reader"])

    def test_empty(self):
        self.assertEqual(layout.arrange([], SCREEN), {})

    def test_to_top(self):
        # a 900 high screen with a 25 high menu bar and a 70 high Dock: AppKit y=70, h=805
        self.assertEqual(layout.to_top((0, 70, 1440, 805), 900), (0, 25, 1440, 805))


class HookTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.calls = []
        self.fail = None
        self.realm = SimpleNamespace(name="demo", state=self.dir, color=(20000, 6000, 6000), models={}, efforts={})

    def run_(self, script, *args):
        self.calls.append((script, args))
        if self.fail:
            raise self.fail
        if script is launcher.OPEN:
            return str(100 + len(self.calls))
        return "0 70 1440 805 900" if script is launcher.SCREEN else ""

    def windows(self):
        return launcher.Windows(self.realm, run=self.run_)

    def placed(self):
        return [a for s, a in self.calls if s is launcher.PLACE]

    def test_many_opens_one_layout(self):
        w = self.windows()
        with w.hold():
            for i in (1, 2, 3):
                w.open(f"worker{i}", f"echo {i}")
        self.assertEqual(len(self.placed()), 1)
        args = self.placed()[0]
        self.assertEqual(len(args), 15)
        self.assertEqual(sorted(args[0::5]), sorted(json.loads((self.dir / "windows.json").read_text()).values()))

    def test_close_lays_out_rest_but_not_last(self):
        w = self.windows()
        w.open("worker1", "echo 1")
        w.open("worker2", "echo 2")
        self.calls.clear()
        w.close("worker1")
        self.assertEqual(len(self.placed()), 1)
        self.calls.clear()
        w.close("worker2")
        self.assertEqual(self.placed(), [])

    def test_no_change_no_layout(self):
        w = self.windows()
        with w.hold():
            w.all()
        w.focus("nothing")
        self.assertEqual(self.calls, [])

    def test_errors_are_swallowed(self):
        w = self.windows()
        w.open("worker1", "echo 1")
        for err in (OSError("no"), TimeoutError("slow"), ValueError("odd")):
            self.fail = err
            self.calls.clear()
            with w.hold():
                w.changed = 1
            self.assertEqual(len(self.calls), 1)
        self.fail = None

    def test_odd_answer_and_body_error_kept(self):
        w = self.windows()
        w.run = lambda s, *a: "" if s is not launcher.OPEN else "7"
        with self.assertRaises(KeyError):
            with w.hold():
                w.open("worker1", "echo 1")
                raise KeyError("body")
        self.assertEqual(w.depth, 0)


if __name__ == "__main__":
    unittest.main()
