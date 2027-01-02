"""`fleet top` on a short window: what is out of sight is said, every row can be reached, nested rows take one line."""
import curses
import json
import time
from unittest import mock

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, look, top

BLANK = ("", "")


class ReachTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        for name in ("worker1", "worker2"):
            self.b.hello(name, "worker", 1)
        self.b.submit("build the thing", "p")
        self.job = self.b.claim("worker1", "worker")
        self.realm.state.mkdir(parents=True, exist_ok=True)
        (self.realm.state / "windows.json").write_text('{"top": 1, "worker1": 2, "worker2": 3}')

    def put(self, tasks):
        path = self.realm.state / "jobs"
        path.mkdir(parents=True, exist_ok=True)
        body = {"ts": time.time(), "attempt": self.job["attempt"], "now": "Bash pytest -q", "tasks": tasks}
        (path / f"{self.job['id']}.{self.job['attempt']}.now").write_text(json.dumps(body))

    def draw(self, width=120, **kw):
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        return snap, *top.render(self.realm, snap, width, **kw)

    def test_a_short_window_says_how_many_lines_it_hides(self):
        self.put([{"text": f"task {n}", "now": "Read a.py"} for n in range(4)])
        _, lines, items, first = self.draw()
        body = [n for n, line in enumerate(lines[first:-1], first) if line != BLANK]
        for height in (1, 2, 3, 4, 6, 9, 12, 15, 40):
            for at in range(len(items)):
                shown, row = top.scroll(lines, first, items[at][1:3], height)
                text = [t for _, t in shown]
                self.assertLessEqual(len(shown), height)
                self.assertEqual(shown[-1], lines[-1])
                if height < first + 4:  # too short for the header, two notes and a row
                    continue
                hidden = [n for n in body if lines[n] not in shown]
                notes = [t for t in text if "more line" in t]
                self.assertEqual(bool(hidden), bool(notes), (height, at))  # never hidden without a note
                for t in notes:
                    word = "above" if "above" in t else "below"
                    count = len([n for n in hidden if (n < items[at][1]) == (word == "above")])
                    self.assertIn(f"... {count} more line", t)
                self.assertEqual(shown[row[0]], lines[items[at][1]], (height, at))  # the row is on the screen

    def test_tiny_heights_do_not_crash_and_blank_padding_is_not_hidden(self):
        _, lines, items, first = self.draw(height=40)
        for height in (0, 1, 2, 3):
            shown, _ = top.scroll(lines, first, items[-1][1:3], height)
            self.assertLessEqual(len(shown), height)
        shown, _ = top.scroll(lines, first, items[0][1:3], len(lines) - 3)  # only padding is cut
        self.assertFalse(any("more line" in t for _, t in shown))

    def test_every_window_and_helper_row_can_be_selected(self):
        self.put([{"text": "scan", "now": "Read a.py"}, {"text": "check", "now": "Read b.py"}])
        snap, lines, items, _ = self.draw()
        names = [i[0]["name"] for i in items if "name" in i[0]]
        every = [r["name"] for r in snap["rows"]] + [h["name"] for h in snap["helpers"]]
        self.assertEqual(sorted(names), sorted(every))  # the tree puts them in its own order
        self.assertTrue(snap["helpers"])
        goes = {i[0]["name"]: i[3] for i in items if "name" in i[0]}
        self.assertTrue(goes["worker1"])
        self.assertFalse(goes["broker"])

    def test_a_window_selection_covers_its_nested_rows(self):
        self.put([{"text": "scan", "now": "Read a.py"}, {"text": "check", "now": "Read b.py"}])
        _, lines, items, _ = self.draw()
        start, stop = next(i[1:3] for i in items if i[0].get("name") == "worker1")
        self.assertEqual(sum("|_" in t for _, t in lines[start:stop]), 2)
        self.assertNotIn("|_", lines[stop][1])

    def test_a_nested_row_takes_one_line_with_now_aligned(self):
        long = "look into every single part of the repository and report back " * 3
        self.put([{"text": long, "now": "Read a.py"}, {"text": "short", "now": "Read b.py"}])
        for width in (80, 100, 120, 200):
            _, lines, items, _ = self.draw(width)
            text = [t for _, t in lines]
            nested = [n for n, t in enumerate(text) if "|_" in t]
            self.assertEqual(len(nested), 2, width)
            self.assertEqual(nested[1] - nested[0], 1)
            start, stop = next(i[1:3] for i in items if i[0].get("name") == "worker1")
            self.assertEqual(stop, nested[1] + 1, width)  # the selection ends with the last nested row
            row = text[start]
            if "Bash pytest" in row:
                column = row.index("Bash pytest")
                self.assertEqual([text[n].index("Read") for n in nested], [column] * 2, width)
            self.assertTrue(all(look.width(t) <= width - 1 for t in text))

    def test_every_cell_is_drawn_again_after_a_resize_and_on_refresh(self):
        sizes = [(30, 100), (30, 100), (40, 120), (40, 120), (40, 120)]  # one for each round
        keys, clears = [-1, -1, ord("r"), -1, ord("q")], []

        class Screen:
            def getmaxyx(self):
                return sizes[0]

            def getch(self):
                sizes.append(sizes.pop(0))
                return keys.pop(0)

            def clear(self):
                clears.append((len(keys), sizes[0]))

            def __getattr__(self, name):
                return lambda *a, **k: None

        with mock.patch.object(curses, "curs_set"), mock.patch.object(look, "styles", lambda c: dict.fromkeys(
                [*look.PALETTE, ""], 0)):
            top._screen(Screen(), self.realm, None, 0)
        self.assertEqual(clears, [(5, (30, 100)), (3, (40, 120)), (2, (40, 120))])  # start, resize, r
