"""`fleet top`: the MODEL and EPIC columns, what `checking` says, and one row for the reader."""
import json
import os
import re
import time

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, config, launcher, look, top

EPIC = "payments-rewrite-q3x"  # 20 characters, the most an epic name may have


class ColumnsCase(RealmCase):
    def setUp(self):
        super().setUp()
        self.start()

    def start(self, **more):
        raw = {**RAW, "name": "alpha", "efforts": {"worker": "high", "checker": "medium"}, **more}
        self.realm = config.parse(raw)
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.names = ["top"]

    def hello(self, name, pid=1):
        epic, role = launcher.group_of(name), launcher.role_of(name)
        broker.Broker.hello(self.b, name, role, pid, 0, epic)  # a global dispatcher has no epic
        self.names.append(name)

    def plan(self, epic, *titles, kind="work"):
        self.b.submit("goal", "p", kind="plan", epic=epic)
        job = self.b.claim("d", "dispatcher", epic=epic)
        self.b.finish(job["id"], job["lease"], True, json.dumps({"jobs": [
            {"title": t, "prompt": "p", "kind": kind, **({"source": "gcal"} if kind == "lookup" else {})}
            for t in titles]}))

    def draw(self, width=150, alive=lambda pid: True, **kw):
        self.realm.state.mkdir(parents=True, exist_ok=True)
        (self.realm.state / "windows.json").write_text(json.dumps({n: 1 for n in self.names}))
        os.utime(self.realm.state / "windows.json", (time.time() - 600,) * 2)
        snap = top.snapshot(self.realm, is_alive=alive)
        lines, items, _ = top.render(self.realm, snap, width, **kw)
        return snap, [t for _, t in lines], items, lines


class ModelAndEpicTest(ColumnsCase):
    def test_model_label_is_shared_with_the_window_title(self):
        self.assertEqual(launcher.model_label(self.realm, "worker"), "sonnet-5-5/high")
        self.assertEqual(launcher.model_label(self.realm, "dispatcher"), "opus-5-6/default")
        self.assertEqual(launcher.model_label(self.realm, "checker", "claude-haiku-4-5-20251001"),
                         "haiku-4-5-20251001/medium")
        self.assertEqual(launcher.model_label(self.realm, "reader"), "")
        self.assertIn("[sonnet-5-5/high]", launcher.window_title(self.realm, f"{EPIC}.worker2"))

    def test_150_columns_with_a_long_epic_and_a_now_column_stay_aligned(self):
        self.hello(f"{EPIC}.worker1")
        self.hello("dispatcher1")
        self.plan(EPIC, "build it")
        job = self.b.claim(f"{EPIC}.worker1", "worker", epic=EPIC)
        (self.realm.state / "jobs").mkdir(parents=True)
        (self.realm.state / "jobs" / f"{job['id']}.1.now").write_text(
            json.dumps({"ts": time.time(), "attempt": 1, "now": "Bash pytest -q"}))
        snap, lines, items, _ = self.draw(150)
        head = next(t for t in lines if "WORKER" in t)
        run = next(t for t in lines if "build it" in t and "worker1" in t)
        idle = next(t for t in lines if " dispatcher1 " in t + " ")
        self.assertEqual(run.index("sonnet-5-5/high"), head.index("MODEL"))
        self.assertEqual(run.index(EPIC), head.index("EPIC"))
        self.assertRegex(run[head.index("JOB"):], r"^[|+`\- ]*build it")  # the tree branch, if any, is inside JOB
        self.assertEqual(run.index("Bash pytest"), head.index("NOW"))
        self.assertLess(head.index("EPIC"), head.index("NOW"))
        self.assertLess(head.index("NOW"), head.index("JOB"))  # NOW is left of JOB, which is last
        self.assertNotIn(f"{EPIC}.worker1", run)  # the epic is in its column, not in the name or before the title
        self.assertEqual(idle.index("opus-5-6/default"), head.index("MODEL"))
        self.assertEqual(idle.index("central"), head.index("EPIC"))
        self.assertTrue(all(look.width(t) <= 149 for t in lines))

    def test_the_longest_model_does_not_break_the_alignment_and_the_ledger_model_wins(self):
        self.hello("testing.checker1")
        self.hello("testing.worker1")
        self.b.submit("solo", "p")
        job = self.b.claim("testing.worker1", "worker")
        self.b.db.execute("UPDATE jobs SET model = 'claude-haiku-4-5-20251001' WHERE id = ?", (job["id"],))
        _, lines, _, _ = self.draw(150)
        head = next(t for t in lines if "WORKER" in t)
        run = next(t for t in lines if "solo" in t and "worker1" in t)
        self.assertEqual(run.index("haiku-4-5-20251001/high"), head.index("MODEL"))  # recorded model, role's effort
        self.assertEqual(run.index("testing"), head.index("EPIC"))
        idle = next(t for t in lines if " checker1 " in t + " ")
        self.assertEqual(idle.index("opus-5-5/medium"), head.index("MODEL"))
        self.assertEqual(idle.index("testing"), head.index("EPIC"))
        self.assertTrue(all(look.width(t) <= 149 for t in lines))

    def test_a_queued_job_shows_the_model_of_its_role_and_a_lookup_shows_none(self):
        self.start(lookups=["gcal"], gws_config="/g")
        self.plan("", "find it", kind="lookup")
        self.plan(EPIC, "later")
        snap = self.draw(150)[0]
        labels = {j["title"]: j["label"] for j in snap["jobs"]}
        self.assertEqual((labels["find it"], labels["later"]), ("", "sonnet-5-5/high"))

    def test_a_narrow_window_moves_model_and_epic_into_the_job_text_even_for_idle_rows(self):
        self.hello(f"{EPIC}.worker1")
        self.hello(f"{EPIC}.worker2")
        self.plan(EPIC, "build it")
        self.b.claim(f"{EPIC}.worker1", "worker", epic=EPIC)
        for width in (80, 100):
            _, lines, _, styled = self.draw(width)
            text = " ".join(re.sub(r"[+`]- |\|", "", "\n".join(lines)).split())  # wrapped, and with no tree branches
            self.assertNotIn("MODEL", text)
            self.assertIn(f"worker1 sonnet-5-5/high {EPIC}: build it", text)
            self.assertIn(f"worker2 sonnet-5-5/high {EPIC}", text)  # an idle row too
            self.assertTrue(all(look.width(t) <= width - 1 for t in lines), width)
            for style, t in styled:  # the color offsets still cut the row where the text starts
                if style.startswith("job:") and "build it" in t:
                    pieces = look.spans(style, t)
                    self.assertEqual("".join(p for _, p in pieces), t)
                    self.assertIn(("epic", f"sonnet-5-5/high {EPIC}: "), pieces)

    def test_enter_goes_to_the_full_window_name_of_a_row_in_an_epic(self):
        self.hello(f"{EPIC}.worker1")
        self.plan(EPIC, "build it")
        self.b.claim(f"{EPIC}.worker1", "worker", epic=EPIC)
        _, lines, items, _ = self.draw(150)
        row = next(t for t in lines if "build it" in t)
        self.assertRegex(row, r" worker1 ")
        target = next(i for i in items if i[0].get("worker") == f"{EPIC}.worker1")
        self.assertIn("build it", lines[target[1]])  # the selected row is that one, and it can go to its window
        self.assertTrue(target[3])

    def test_subagent_rows_leave_both_columns_empty(self):
        self.hello("testing.worker1")
        self.b.submit("solo", "p")
        job = self.b.claim("testing.worker1", "worker")
        (self.realm.state / "jobs").mkdir(parents=True)
        (self.realm.state / "jobs" / f"{job['id']}.1.now").write_text(json.dumps(
            {"ts": time.time(), "attempt": 1, "now": "x", "tasks": [{"text": "scan", "now": "Read a.py"}]}))
        _, lines, _, _ = self.draw(150)
        sub = next(t for t in lines if "|_ scan" in t)
        head = next(t for t in lines if "WORKER" in t)
        self.assertEqual(sub[head.index("MODEL"):head.index("NOW")].strip(), "")
        self.assertEqual(sub[head.index("NOW"):head.index("JOB")].strip(), "Read a.py")
        self.assertNotIn("central", sub)


class CheckingTest(ColumnsCase):
    def built(self, epic=""):
        self.hello(f"{epic}.worker1" if epic else "worker1")
        self.hello(f"{epic}.checker1" if epic else "checker1")
        if epic:
            self.plan(epic, "make it")
        else:
            self.b.submit("make it", "p")
        job = self.b.claim(f"{epic}.worker1" if epic else "worker1", "worker", epic=epic)
        self.b.finish(job["id"], job["lease"], True, "ok", 0.1)
        return job["id"]

    def test_a_built_job_says_it_waits_for_a_checker_and_does_not_name_its_builder(self):
        self.built(EPIC)
        _, lines, _, _ = self.draw(150)
        row = next(t for t in lines if "make it" in t and "checking" in t)
        self.assertIn("built; waits for a checker: make it", row)
        self.assertNotIn("worker1", row)
        self.assertIn("idle", next(t for t in lines if " worker1 " in t + " "))  # the builder is free

    def test_a_job_being_checked_names_the_checker_and_the_checker_row_says_reviewing(self):
        n = self.built(EPIC)
        check = self.b.claim(f"{EPIC}.checker1", "checker", epic=EPIC)
        snap, lines, items, _ = self.draw(150)
        row = next(t for t in lines if "checking" in t and "make it" in t)
        self.assertIn("built; checker1 is reviewing it: make it", row)
        self.assertNotIn("worker1", row)
        reviewer = next(t for t in lines if f"reviewing #{n}: make it" in t)
        self.assertIn("running", reviewer)
        self.assertNotIn("check #", "\n".join(lines))
        stored = self.b.db.execute("SELECT title FROM jobs WHERE id = ?", (check["id"],)).fetchone()[0]
        self.assertEqual(stored, f"check #{n}: make it")  # only the display changed
        target = next(i for i in items if i[0]["id"] == n)
        self.assertEqual(target[0]["worker"], f"{EPIC}.checker1")  # Enter goes to the reviewer

    def test_a_goal_in_checking_uses_the_same_words_under_requests(self):
        self.hello("testing.worker1")
        self.hello("testing.checker1")
        self.b.submit("direct goal", "p")
        job = self.b.claim("testing.worker1", "worker")
        self.b.finish(job["id"], job["lease"], True, "ok", 0.1)
        self.assertIn("built; waits for a checker: direct goal", "\n".join(self.draw(150)[1]))
        self.b.claim("testing.checker1", "checker")
        text = "\n".join(self.draw(150)[1])
        self.assertIn("built; checker1 is reviewing it: direct goal", text)
        self.assertNotIn("being checked", text)


class ReaderTest(ColumnsCase):
    def setUp(self):
        super().setUp()
        self.start(lookups=["gcal"], gws_config="/g")

    def lookup(self):
        self.plan("", "find it", kind="lookup")
        return self.b.claim("reader", "reader")

    def rows(self, lines):
        return [t for t in lines if " reader " in t + " " and not re.search(r"\(\d+\)$", t)]  # not a group line

    def test_an_idle_reader_has_one_row_the_helper_row(self):
        self.hello("reader")
        (self.realm.state).mkdir(parents=True, exist_ok=True)
        (self.realm.state / "reader.lock").write_text(f"{os.getpid()}\n")
        _, lines, items, _ = self.draw(150)
        rows = self.rows(lines)
        self.assertEqual(len(rows), 1)
        self.assertIn("running", rows[0])
        self.assertNotIn("idle", rows[0])

    def test_a_busy_reader_shows_its_lookup_on_its_row_and_not_under_jobs(self):
        self.hello("reader")
        (self.realm.state).mkdir(parents=True, exist_ok=True)
        (self.realm.state / "reader.lock").write_text(f"{os.getpid()}\n")
        job = self.lookup()
        _, lines, _, _ = self.draw(150)
        self.assertEqual(len(self.rows(lines)), 1)
        self.assertRegex(self.rows(lines)[0], rf"\* +{job['id']} running +\d+:\d\d .* reader .*find it")
        self.assertEqual(sum("find it" in t for t in lines), 1)

    def test_a_dead_reader_still_says_so_and_keeps_its_job_on_the_screen(self):
        self.hello("reader", pid=99)
        (self.realm.state).mkdir(parents=True, exist_ok=True)
        (self.realm.state / "reader.lock").write_text("99\n")
        job = self.lookup()
        _, lines, _, _ = self.draw(150, alive=lambda pid: False)
        rows = self.rows(lines)
        self.assertEqual(len(rows), 1)
        self.assertRegex(rows[0], rf"dead .*{job['id']}|{job['id']} dead")
        self.assertEqual(sum("find it" in t for t in lines), 1)

    def test_a_live_reader_with_no_lookups_in_the_config_still_has_exactly_one_row(self):
        self.start()  # no lookups: no helper row
        self.hello("reader")
        self.assertFalse(any(h["name"] == "reader" for h in self.draw(150)[0]["helpers"]))
        self.assertEqual(len(self.rows(self.draw(150)[1])), 1)
