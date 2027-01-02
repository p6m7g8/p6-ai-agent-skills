"""`fleet top`: the live view is one tree, by level, job (goal), queue (state) and type (kind)."""
import json
import os
import re
import time

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, look, top


class TreeCase(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.now = time.time()

    def sql(self, query, *args):
        self.b.db.execute(query, args)

    def windows(self, *names):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        path = self.realm.state / "windows.json"
        path.write_text(json.dumps({n: 1 for n in names}))
        os.utime(path, (self.now - 600,) * 2)

    def make(self, title, kind="work", parent=None, state="queued", worker="", epic="", cost=0.0):
        job = self.b.submit(title, "p", kind="plan" if kind == "plan" else "work", epic=epic if kind == "plan" else "")
        self.sql("UPDATE jobs SET kind = ?, parent = ?, state = ?, worker = ?, epic = ?, cost = ?, started = ?,"
                 " beat = ? WHERE id = ?", kind, parent, state, worker, epic, cost, self.now - 30, self.now, job)
        return job

    def snap(self, alive=lambda pid: True, **kw):
        return top.snapshot(self.realm, now=self.now, is_alive=alive, **kw)

    def draw(self, snap=None, width=150, **kw):
        out = top.render(self.realm, snap or self.snap(), width, **kw)
        return [t for _, t in out[0]], out[1], out[2]

    def sample(self):
        """Two levels; a goal with a running, a checking and a queued child; idle windows; a goal in the epic."""
        self.b.hello("home.dispatcher1", "dispatcher", 1, epic="home")
        self.b.hello("home.worker1", "worker", 2, epic="home")
        self.b.hello("home.worker2", "worker", 3, epic="home")
        self.b.hello("home.checker1", "checker", 4, epic="home")
        self.b.hello("shop.dispatcher1", "dispatcher", 5, epic="shop")
        self.windows("top", "dispatcher1", "home.dispatcher1", "home.worker1", "home.worker2", "home.checker1",
                     "shop.dispatcher1")
        ids = {"goal": self.make("Ship the billing page", "plan", state="running", worker="home.dispatcher1",
                                 cost=0.4, epic="home")}
        ids["run"] = self.make("write the invoice model", parent=ids["goal"], state="running",
                               worker="home.worker1", cost=1.2, epic="home")
        ids["built"] = self.make("build the invoice view", parent=ids["goal"], state="checking", cost=0.8,
                                 epic="home")
        ids["next"] = self.make("add the export button", parent=ids["goal"], epic="home")
        ids["check"] = self.make(f"check #{ids['built']}: build the invoice view", "check", parent=ids["built"],
                                 state="running", worker="home.checker1", cost=0.1, epic="home")
        ids["shop"] = self.make("Rework the tax rules", "plan", state="running", worker="shop.dispatcher1",
                                epic="shop")
        ids["tax"] = self.make("tax table", parent=ids["shop"], epic="shop")
        return ids

    @staticmethod
    def at(lines, text):
        return next(i for i, t in enumerate(lines) if text in t)


class GroupingTest(TreeCase):
    def test_the_four_groupings_nest_in_order(self):
        ids = self.sample()
        lines, _, _ = self.draw()
        level, goal = self.at(lines, "home ("), self.at(lines, f"#{ids['goal']} ")
        queue, kind = self.at(lines, "running ("), self.at(lines, "work (1)")
        leaf = self.at(lines, "write the invoice model")
        self.assertLess(level, goal)
        self.assertLess(goal, queue)
        self.assertLess(queue, kind)
        self.assertLess(kind, leaf)
        self.assertIn("checking > work (1)", "\n".join(lines))  # a queue with one type is joined with it
        self.assertIn("planning now", "\n".join(lines))  # the goal's line keeps what REQUESTS said
        self.assertNotIn("REQUESTS", "\n".join(lines))
        self.assertNotIn("JOBS", "\n".join(lines))

    def test_central_comes_first_then_each_epic_by_name(self):
        self.make("in zed", "plan", epic="zed")
        self.make("in alpha", "plan", epic="alpha")
        self.make("central one")
        lines, _, _ = self.draw()
        order = [self.at(lines, f"{name} (") for name in ("central", "alpha", "zed")]
        self.assertEqual(order, sorted(order))

    def test_a_check_is_under_the_goal_of_the_job_it_checks(self):
        one, two = self.make("goal one", "plan"), self.make("goal two", "plan")
        a, b = self.make("a", parent=one, state="checking"), self.make("b", parent=two, state="checking")
        check_b = self.make(f"check #{b}: b", "check", parent=b)
        check_a = self.make(f"check #{a}: a", "check", parent=a)
        snap = self.snap()
        self.assertEqual({j: snap["roots"][j] for j in (a, b, check_a, check_b)},
                         {a: one, b: two, check_a: one, check_b: two})
        lines, _, _ = self.draw(snap)
        first, second = self.at(lines, f"#{one} "), self.at(lines, f"#{two} ")
        self.assertLess(first, self.at(lines, f"check #{a}: a"))
        self.assertLess(self.at(lines, f"check #{a}: a"), second)
        self.assertLess(second, self.at(lines, f"check #{b}: b"))

    def test_an_idle_window_or_helper_is_in_the_no_job_group_last(self):
        self.sample()
        lines, _, _ = self.draw()
        home = self.at(lines, "home (")
        group = home + self.at(lines[home:], "no job (")
        self.assertGreater(group, self.at(lines, "write the invoice model"))
        self.assertGreater(group, self.at(lines, "build the invoice view"))
        self.assertTrue(any(" home.worker2 " in t or " worker2 " in t for t in lines[group:]))
        for name in ("top", "broker", "scaler"):  # the helpers are in the central level's own no job group
            self.assertTrue(any(f" {name} " in t for t in lines[self.at(lines, "no job ("):]), name)
        self.assertLess(group, self.at(lines, "shop ("))  # the last group of the epic, before the next level
        self.assertIn("idle > worker (1)", "\n".join(lines))
        self.assertIn("not started > helper (", "\n".join(lines))

    def test_one_leaf_row_for_each_window_helper_and_live_job(self):
        ids = self.sample()
        snap = self.snap()
        lines, items, _ = self.draw(snap)
        leaves = [lines[start].split() for _, start, _, _ in items]
        self.assertEqual(len(items), len(snap["rows"]) + len(snap["helpers"]) + sum(
            1 for j in snap["jobs"] if j["id"] not in {r["id"] for r in snap["rows"] if r["id"]}))
        ided = [int(w[1]) for w in leaves if len(w) > 1 and w[1].isdigit()]
        self.assertEqual(sorted(ided), sorted(ids.values()))  # each live job has one row
        self.assertEqual(len(items), len({id(i[0]) for i in items}))

    def test_a_dispatcher_with_several_plans_keeps_a_row_for_each(self):
        self.b.hello("dispatcher1", "dispatcher", 1)
        self.windows("dispatcher1")
        goals = [self.make(f"goal {n}", "plan", state="running", worker="dispatcher1") for n in (1, 2)]
        lines, items, _ = self.draw()
        self.assertEqual(sum(" dispatcher1 " in t for t in lines), 2)
        self.assertEqual([i[0]["id"] for i in items if i[0]["id"]], goals)


class AncestorTest(TreeCase):
    def test_a_parent_that_is_not_loaded_is_read_for_its_line(self):
        old = self.make("the old goal", "plan", state="done")
        self.sql("UPDATE jobs SET finished = ? WHERE id = ?", self.now, old)
        for n in range(210):
            self.make(f"filler{n}", state="done")
        kid = self.make("still going", parent=old)
        snap = self.snap()
        self.assertNotIn(old, [j["id"] for j in snap["jobs"]])
        self.assertEqual(snap["roots"][kid], old)
        self.assertEqual(snap["ancestors"][old]["title"], "the old goal")
        lines, items, _ = self.draw(snap)
        self.assertLess(self.at(lines, "the old goal"), self.at(lines, "still going"))  # an ended goal has its line
        self.assertEqual(len(items), 1 + len(snap["helpers"]))

    def test_a_missing_parent_falls_back_to_the_highest_known_ancestor(self):
        top_job = self.make("top one", "plan")
        mid = self.make("middle", parent=top_job)
        lost = self.make("orphan", parent=4242)
        under = self.make("under middle", parent=mid)
        snap = self.snap()
        self.assertEqual((snap["roots"][under], snap["roots"][lost]), (top_job, lost))
        lines, _, _ = self.draw(snap)
        self.assertIn("orphan", "\n".join(lines))

    def test_a_parent_cycle_does_not_crash_or_drop_a_row(self):
        one, two = self.make("one"), self.make("two")
        self.sql("UPDATE jobs SET parent = ? WHERE id = ?", two, one)
        self.sql("UPDATE jobs SET parent = ? WHERE id = ?", one, two)
        three = self.make("three")
        self.sql("UPDATE jobs SET parent = ? WHERE id = ?", three, three)
        snap = self.snap()
        self.assertEqual({snap["roots"][one], snap["roots"][two], snap["roots"][three]}, {one, three})
        self.assertEqual(snap["roots"][one], snap["roots"][two])
        text = "\n".join(self.draw(snap)[0])
        for title in ("one", "two", "three"):
            self.assertRegex(text, rf"\b{title}\b")

    def test_the_read_is_bounded_and_reads_only(self):
        ids = []
        for n in range(60):
            ids.append(self.make(f"job{n}", parent=ids[-1] if ids else None, state="done" if n < 55 else "queued"))
        for n in range(210):
            self.make(f"filler{n}", state="done")
        before = [list(map(tuple, self.b.db.execute(f"SELECT * FROM {t}"))) for t in ("jobs", "events", "spend")]
        snap = self.snap()
        root = snap["roots"][ids[-1]]
        self.assertIn(root, ids[:-1])  # the highest ancestor read, not a crash or a dropped row
        self.assertGreater(root, ids[0])  # the chain is longer than the CLIMB rounds of reading, so it stops short
        self.assertEqual(before, [list(map(tuple, self.b.db.execute(f"SELECT * FROM {t}")))
                                  for t in ("jobs", "events", "spend")])
        self.draw(snap)  # a chain longer than the climb still draws


class SortTest(TreeCase):
    def goals(self):
        return [t for t in self.draw()[0] if " ago" in t]

    def test_need_puts_trouble_first_and_the_order_is_stable(self):
        calm = self.make("calm goal", "plan")
        self.make("calm kid", parent=calm, state="running", worker="w9")
        held = self.make("held goal", "plan")
        self.make("kid held", parent=held, state="held")
        again = self.make("another calm", "plan")
        self.make("kid", parent=again, state="running", worker="w9")
        lines = self.draw()[0]
        self.assertLess(self.at(lines, "held goal"), self.at(lines, "calm goal"))
        self.assertEqual(lines[1:], self.draw()[0][1:])  # nothing changed: nothing moves
        self.assertEqual(self.draw(by="need")[0][1:], lines[1:])

    def test_a_lost_window_puts_its_goal_and_group_first(self):
        self.b.hello("testing.worker1", "worker", 1)
        self.windows("testing.worker1", "testing.worker2")
        first = self.make("quiet", "plan", state="running", worker="x", epic="testing")
        bad = self.make("hurt", "plan", state="running", worker="testing.worker1", epic="testing")
        lines = self.draw(self.snap(alive=lambda pid: False))[0]
        self.assertLess(self.at(lines, f"#{bad} "), self.at(lines, f"#{first} "))

    def test_cost_puts_the_biggest_spender_first_and_new_the_newest(self):
        cheap = self.make("cheap goal", "plan")
        self.make("cheap kid", parent=cheap, state="running", worker="w9", cost=0.1)
        dear = self.make("dear goal", "plan")
        self.make("dear kid", parent=dear, state="running", worker="w9", cost=9.0)
        new = self.make("newest goal", "plan")
        self.make("new kid", parent=new, cost=0.2)
        by_cost = self.draw(by="cost")[0]
        self.assertLess(self.at(by_cost, "dear kid"), self.at(by_cost, "cheap kid"))
        self.assertLess(self.at(by_cost, "dear kid"), self.at(by_cost, "new kid"))
        by_new = self.draw(by="new")[0]
        self.assertLess(self.at(by_new, f"#{new} "), self.at(by_new, f"#{dear} "))
        self.assertLess(self.at(by_new, f"#{dear} "), self.at(by_new, f"#{cheap} "))

    def test_levels_keep_their_order_under_every_sort(self):
        self.make("e", "plan", epic="aaa", cost=99)
        self.make("c", "plan", cost=0)
        for by in ("need", "cost", "new"):
            lines = self.draw(by=by)[0]
            self.assertLess(self.at(lines, "central ("), self.at(lines, "aaa ("), by)


class SelectTest(TreeCase):
    def test_only_leaf_rows_are_selected_and_a_goal_row_is_one(self):
        ids = self.sample()
        lines, items, first = self.draw()
        for item, start, stop, goes in items:
            self.assertRegex(lines[start], r"^ \S", lines[start])  # a table row, never a group line
            self.assertFalse(re.search(r"\(\d+\)$", lines[start]))
            if "name" in item:  # a window goes to itself; a helper only if it has one
                self.assertEqual(goes, bool(item["worker"]), item["name"])
        goal = next(i for i in items if i[0].get("id") == ids["goal"])
        self.assertTrue(goal[3])  # the plan on its dispatcher is a row of its own, and Enter goes to its window
        self.assertEqual(goal[0]["worker"], "home.dispatcher1")
        self.assertFalse(any(i[0].get("name") == "broker" and i[3] for i in items))
        built = next(i for i in items if i[0].get("id") == ids["built"])
        self.assertTrue(built[3])  # the checking job: Enter goes to the checker reviewing it
        self.assertEqual(built[0]["worker"], "home.checker1")

    def test_the_selection_covers_nested_rows_and_scroll_keeps_the_head(self):
        self.b.hello("worker1", "worker", 1)
        self.windows("worker1")
        job = self.make("busy", state="running", worker="worker1")
        path = self.realm.state / "jobs"
        path.mkdir(parents=True, exist_ok=True)
        (path / f"{job}.1.now").write_text(json.dumps({"ts": self.now, "attempt": 1, "now": "Bash x", "tasks": [
            {"text": "scan", "now": "Read a"}, {"text": "other", "now": "Read b"}]}))
        self.sql("UPDATE jobs SET attempt = 1 WHERE id = ?", job)
        lines, items, first = self.draw(height=12)
        row = next(i for i in items if i[0].get("id") == job)
        self.assertEqual(row[2] - row[1], 3)
        styled = [("", t) for t in lines]
        for height in (6, 8, 10):
            shown, sel = top.scroll(styled, first, row[1:3], height)
            self.assertIn("WORKER", " ".join(t for _, t in shown[:first]))  # the column head stays
            self.assertLessEqual(len(shown), height)
            self.assertGreater(sel[1], sel[0])
            self.assertIn("busy", shown[sel[0]][1])
        self.assertTrue(any("more line" in t for _, t in top.scroll(styled, first, row[1:3], 7)[0]))


class FitTest(TreeCase):
    def test_no_line_is_wider_than_the_window_and_columns_line_up_at_every_depth(self):
        self.sample()
        snap = self.snap()
        for fancy in (False, True):
            for width in (30, 40, 60, 79, 80, 99, 100, 120, 150, 200):
                lines, _, _ = self.draw(snap, width, fancy=fancy, height=60)
                for text in lines:
                    self.assertLessEqual(look.width(text), width - 1, (width, text))
        for fancy in (False, True):
            lines, items, _ = self.draw(snap, 150, fancy=fancy)
            head = next(t for t in lines if "WORKER" in t)
            for _, start, _, _ in items:
                row = lines[start].ljust(len(head))
                for column in ("STATE", "WORKER", "MODEL", "EPIC", "JOB"):  # a cell ends before the next begins
                    self.assertEqual(row[head.index(column) - 1], " ", (column, row))
                self.assertRegex(row[:head.index("STATE")], r"^ \S +\d* $")

    def test_branches_are_ascii_in_plain_and_box_drawing_in_fancy(self):
        self.sample()
        snap = self.snap()
        plain = "\n".join(self.draw(snap)[0])
        fancy = "\n".join(self.draw(snap, fancy=True)[0])
        self.assertFalse(re.search("[│├└─]", plain))
        self.assertRegex(plain, r"\+- ")
        self.assertRegex(fancy, "[├└]─")

    def test_the_indent_gives_way_before_the_job_text(self):
        self.sample()
        snap = self.snap()
        wide = self.draw(snap, 200)[0]
        narrow = self.draw(snap, 100)[0]
        self.assertRegex("\n".join(wide), r"\n[^\n]*\+- [^\n]*\n[^\n]*\|  ")
        self.assertIn("write the invoice model", " ".join("\n".join(narrow).split()))

    def test_a_failed_job_leaves_and_takes_its_empty_groups(self):
        goal = self.make("doomed goal", "plan", state="failed")
        self.sql("UPDATE jobs SET finished = ? WHERE id = ?", self.now, goal)
        self.assertIn("doomed goal", "\n".join(self.draw(self.snap())[0]))
        later = dict(self.snap(), now=self.now + 11)
        text = "\n".join(self.draw(later)[0])
        self.assertNotIn("doomed goal", text)
        self.assertNotIn(f"#{goal}", text)
        self.assertNotIn("failed >", text)


class StatusTest(TreeCase):
    def test_status_stays_flat(self):
        ids = self.sample()
        snap = self.snap()
        out = "\n".join(t for _, t in top.render(self.realm, snap, 120, status=True)[0])
        for text in ("REQUESTS", "JOBS", "FINISHED"):
            self.assertIn(text, out)
        self.assertNotRegex(out, r"central \(\d+\)|\(\d+\)$|> work|\+- |`- ")
        self.assertEqual(out.count("Ship the billing page"), 2)  # its request line and its row, as before
        self.assertRegex(out, r"(?m)^  1\. #1 +\d+s ago  planning now: Ship the billing page")
        items = top.render(self.realm, snap, 120, status=True)[1]
        self.assertEqual(len(items), len(snap["rows"]) + len(snap["helpers"]) + 3)  # the rest of the jobs, flat
        self.assertEqual(ids["goal"], 1)
