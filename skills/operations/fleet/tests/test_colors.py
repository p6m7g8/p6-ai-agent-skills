"""Window colors: a family for each group, a shade for each role, dark enough for light text."""
import itertools
import math
import unittest

from tests.helpers import RealmCase
from fleet import colors, launcher

ROLES = ("top", "dispatcher", "worker", "checker")
BASES = [(0, 0, 0), (65535, 65535, 65535), (30000, 30000, 30000), (2000, 6000, 12000), (65535, 0, 0),
         (65535, 65535, 0), (0, 0, 65535), (0, 65535, 0), (65535, 0, 65535)]
SAME_GROUP = 12  # least distance between two roles of one group, in 0 to 255 steps of red, green, blue
ANY_GROUP = 8  # least distance between any two windows of 8 groups, with every known role


def gap(a, b):
    return math.dist(a, b) / 257


class ColorTest(unittest.TestCase):
    def test_every_background_takes_white_text_at_7_to_1(self):
        for base, slot, role in itertools.product(BASES, range(12), (*ROLES, "planner", "x", "review2")):
            rgb = colors.pick(base, slot, role)
            self.assertTrue(all(0 <= c <= 65535 for c in rgb))
            self.assertGreaterEqual(colors.contrast_with_white(rgb), 7, (base, slot, role))

    def test_roles_of_a_group_differ(self):
        for base, slot in itertools.product(BASES, range(8)):
            for a, b in itertools.combinations(ROLES, 2):
                self.assertGreaterEqual(gap(colors.pick(base, slot, a), colors.pick(base, slot, b)), SAME_GROUP)

    def test_eight_groups_and_all_their_roles_differ(self):
        for base in BASES:
            every = [colors.pick(base, slot, role) for slot in range(8) for role in ROLES]
            for a, b in itertools.combinations(every, 2):
                self.assertGreaterEqual(gap(a, b), ANY_GROUP, base)

    def test_the_main_group_keeps_the_hue_of_the_configured_color(self):
        red, green, blue = colors.pick((20000, 6000, 6000), 0, "worker")
        self.assertTrue(red > green and red > blue)
        red, green, blue = colors.pick((2000, 6000, 12000), 0, "worker")
        self.assertTrue(blue > green > red)

    def test_an_unknown_role_gets_a_stable_shade_of_its_own(self):
        first = colors.pick(BASES[3], 1, "planner")
        self.assertEqual(first, colors.pick(BASES[3], 1, "planner"))
        self.assertTrue(colors.SPREAD[0] <= colors.shade("planner") <= colors.SPREAD[1])
        self.assertNotEqual(colors.shade("planner"), colors.shade("reviewer"))

    def test_color_is_the_same_for_a_number_of_the_same_role(self):
        self.assertEqual(launcher.role_of("search.worker2"), "worker")
        self.assertEqual(colors.pick(BASES[3], 2, launcher.role_of("a.worker1")),
                         colors.pick(BASES[3], 2, launcher.role_of("a.worker7")))


class SlotTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.w = launcher.Windows(self.realm, run=lambda *a: self.calls.append(a) or "7")

    def colors_of(self):
        return [tuple(a[3:6]) for a in self.calls if a[0] == launcher.OPEN]

    def test_main_group_color_is_the_family_base_and_epics_differ(self):
        self.w.open("worker1", "/x/fleet worker alpha worker1 worker")
        self.w.open("one.worker1", "/x/fleet worker alpha one.worker1 worker")
        self.w.open("two.worker1", "/x/fleet worker alpha two.worker1 worker")
        self.assertEqual(self.colors_of()[0], colors.pick(self.realm.color, 0, "worker"))
        self.assertEqual(len(set(self.colors_of())), 3)

    def test_a_group_keeps_its_slot_while_open_and_a_new_window_matches(self):
        for name in ("a.worker1", "b.worker1"):
            self.w.open(name, f"/x/fleet worker alpha {name} worker")
        self.w.open("a.worker2", "/x/fleet worker alpha a.worker2 worker")  # what the scaler does
        self.assertEqual(self.colors_of()[0], self.colors_of()[2])
        self.assertNotEqual(self.colors_of()[0], self.colors_of()[1])

    def test_the_lowest_free_slot_is_reused_after_a_group_closes(self):
        for name in ("a.worker1", "b.worker1"):
            self.w.open(name, f"/x/fleet worker alpha {name} worker")
        self.w.close("a.worker1")
        self.w.open("c.worker1", "/x/fleet worker alpha c.worker1 worker")
        self.w.open("b.checker1", "/x/fleet worker alpha b.checker1 checker")
        self.assertEqual(self.colors_of()[2], colors.pick(self.realm.color, 1, "worker"))
        self.assertEqual(self.colors_of()[3], colors.pick(self.realm.color, 2, "checker"))

    def test_a_broken_slot_file_is_started_over(self):
        self.w.hold().__enter__()
        self.w.slots.write_text("[1, 2")
        self.assertEqual(self.w.slot("a"), 1)
        self.w.slots.write_text('{"a": "x"}')
        self.assertEqual(self.w.slot("a"), 1)
