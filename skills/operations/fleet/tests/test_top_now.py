"""The NOW column and the nested rows of `fleet top`, and the activity file behind them."""
import json
import os
import re
import stat
import time
from unittest import mock

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import activity, broker, look, top


def ev(kind, *parts, inside=None, **more):
    return json.dumps({"type": kind, "message": {"content": list(parts)}, "parent_tool_use_id": inside, **more})


def use(ident, name, **params):
    return {"type": "tool_use", "id": ident, "name": name, "input": params}


def done(ident):
    return {"type": "tool_result", "tool_use_id": ident, "content": "ok"}


def task(sub, task_id, use_id=None, **more):
    return json.dumps({"type": "system", "subtype": sub, "task_id": task_id, "tool_use_id": use_id, **more})


class TrackerTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.path = self.tmp / "7.1.now"
        self.now = [1000.0]
        self.t = activity.Tracker(self.path, 7, 1, clock=lambda: self.now[0])
        self.addCleanup(self.t.close)

    def feed(self, *lines):
        for line in lines:
            self.t.feed(line)

    def state(self):
        return self.t.state()

    def test_the_current_tool_then_the_latest_words(self):
        self.feed(ev("assistant", use("a", "Bash", command="ls -la")))
        self.assertEqual(self.state()["now"], "Bash ls -la")
        self.feed(ev("user", done("a")))
        self.feed(ev("assistant", {"type": "text", "text": "Now I\nwill write\x1b[31m it"}))
        self.assertEqual(self.state()["now"], "Now I will write [31m it")
        self.feed(ev("assistant", {"type": "thinking", "thinking": "hmm"}))
        self.assertEqual(self.state()["now"], "hmm")
        self.feed(json.dumps({"type": "result"}))

    def test_a_foreground_subagent_ends_at_its_result_and_a_background_one_does_not(self):
        self.feed(ev("assistant", use("f", "Agent", description="look around"),
                     use("b", "Agent", description="long scan", run_in_background=True)))
        self.assertEqual([t["text"] for t in self.state()["tasks"]], ["look around", "long scan"])
        self.feed(ev("assistant", use("x", "Grep", pattern="foo"), inside="f"))
        self.assertEqual(self.state()["tasks"][0]["now"], "Grep foo")
        self.feed(ev("user", done("f")), ev("user", done("b")))
        self.assertEqual([t["text"] for t in self.state()["tasks"]], ["long scan"])
        self.feed(task("task_started", "t1", "b", description="long scan"))  # the same task, a second name
        self.feed(task("task_progress", "t1", "b", last_tool_name="Read"))
        self.assertEqual(self.state()["tasks"], [{"text": "long scan", "now": "Read"}])
        self.feed(task("task_updated", "t1", patch={"status": "running"}))
        self.assertEqual(len(self.state()["tasks"]), 1)
        self.feed(task("task_updated", "t1", patch={"status": "completed"}))
        self.assertEqual(self.state()["tasks"], [])

    def test_a_background_shell_and_a_task_known_by_task_id_only(self):
        self.feed(ev("assistant", use("s", "Bash", command="sleep 99", run_in_background=True)))
        self.feed(ev("user", done("s")))
        self.assertEqual(len(self.state()["tasks"]), 1)
        self.feed(task("task_started", "t9", None, description="from elsewhere"))
        self.assertEqual(len(self.state()["tasks"]), 2)
        self.feed(task("task_notification", "t9", None, status="completed"))
        self.feed(task("task_notification", "zzz", None, status="completed"))  # unknown: no change
        self.assertEqual([t["text"] for t in self.state()["tasks"]], ["sleep 99"])
        self.feed(task("task_notification", "q", "s", status="killed"))
        self.assertEqual(self.state()["tasks"], [])

    def test_all_children_go_when_the_run_ends_and_their_number_is_bounded(self):
        self.feed(ev("assistant", *[use(f"i{n}", "Agent", description="x" * 500) for n in range(20)]))
        tasks = self.state()["tasks"]
        self.assertEqual(len(tasks), activity.MAX_TASKS)
        self.assertLessEqual(len(tasks[0]["text"]), activity.TASK_LEN)
        self.feed(json.dumps({"type": "result", "result": "x"}))
        self.assertEqual(self.state()["tasks"], [])

    def test_odd_lines_change_nothing_and_never_raise(self):
        for line in ("", "not json", "[]", "null", "5", '{"type": 5}', '{"type": "assistant", "message": 3}',
                     ev("assistant", "text", 4, None, {"type": "tool_use"}, {"type": "tool_use", "id": 5, "name": 6}),
                     '{"type": "system", "subtype": "task_started", "task_id": {}}',
                     '{"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": []}]}}',
                     '{"type": "system", "subtype": "task_updated", "task_id": "a", "patch": 7}'):
            self.feed(line)
        self.assertEqual(self.state()["tasks"], [])
        self.assertEqual(self.state()["now"], "")

    def test_the_file_is_private_bounded_replaced_and_removed(self):
        self.feed(ev("assistant", use("a", "Bash", command="x" * 5000)))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        data = json.loads(self.path.read_text())
        self.assertLessEqual(len(data["now"]), activity.NOW_LEN)
        self.assertEqual({p.name for p in self.tmp.iterdir() if "now" in p.name}, {"7.1.now"})
        self.feed(ev("assistant", use("b", "Read", file_path="/a")))  # inside the same second: held back
        self.assertEqual(json.loads(self.path.read_text())["now"][:4], "Bash")
        self.now[0] += 2
        self.feed(ev("assistant", use("c", "Read", file_path="/b")))
        self.assertEqual(json.loads(self.path.read_text())["now"], "Read /b")
        self.t.close()
        self.assertFalse(self.path.exists())
        self.feed(ev("assistant", use("d", "Read", file_path="/c")))
        self.assertFalse(self.path.exists())

    def test_a_held_back_state_is_written_by_the_timer(self):
        self.feed(ev("assistant", use("a", "Read", file_path="/1")))
        self.feed(ev("assistant", use("b", "Read", file_path="/2")))
        self.assertIsNotNone(self.t.timer)
        self.t.timer.cancel()
        self.t.later()
        self.assertEqual(json.loads(self.path.read_text())["now"], "Read /2")

    def test_a_failing_write_does_not_reach_the_runner(self):
        with mock.patch.object(activity.Tracker, "write", side_effect=OSError("disk full")):
            self.feed(ev("assistant", use("a", "Bash", command="ls")))
            self.t.close()
        bad = activity.Tracker(self.tmp / "no/such/dir/1.1.now")
        bad.feed(ev("assistant", use("a", "Bash", command="ls")))
        bad.close()

    def test_reading_cleans_again_and_rejects_bad_files(self):
        def put(text, name="r.now"):
            (self.tmp / name).write_bytes(text if isinstance(text, bytes) else text.encode())
            return self.tmp / name

        ok = {"ts": 1000, "attempt": 1, "now": "a\x1b[2J\u202eb\nc" + "z" * 999,
              "tasks": [{"text": "t\x00", "now": 5}, "junk", {"text": "y" * 999}] + [{}] * 20}
        got = activity.read(put(json.dumps(ok)), 1001, 1)
        self.assertNotIn("\x1b", got["now"] + "".join(t["text"] for t in got["tasks"]))
        self.assertNotIn("\u202e", got["now"])
        self.assertLessEqual(len(got["now"]), activity.NOW_LEN)
        self.assertEqual(len(got["tasks"]), activity.MAX_TASKS - 1)
        self.assertEqual(got["tasks"][0], {"text": "t", "now": ""})
        self.assertEqual(activity.read(put(json.dumps(ok)), 1001, 2), {})  # an earlier attempt
        self.assertEqual(activity.read(put(json.dumps({**ok, "ts": -5000})), 1001, 1), {})  # old
        self.assertEqual(activity.read(put(json.dumps({**ok, "ts": 9999999})), 1001, 1), {})  # from the future
        for bad in ('{"ts": 1000, "att', b"\xff\xfe", "[]", '{"ts": "x"}', "null", "x" * 50000,
                    json.dumps({"ts": 1000, "attempt": 1, "now": ["a"], "tasks": {"a": 1}})):
            got = activity.read(put(bad), 1001, 1)
            self.assertEqual(got.get("tasks", []), [])
            self.assertEqual(got.get("now", ""), "")
        self.assertEqual(activity.read(self.tmp / "missing", 1001, 1), {})


class ScreenTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.b.hello("worker1", "worker", 1)
        self.b.submit("build the thing", "p")
        self.job = self.b.claim("worker1", "worker")
        (self.realm.state / "windows.json").write_text('{"top": 1, "worker1": 2}')

    def put(self, data, attempt=None):
        path = self.realm.state / "jobs"
        path.mkdir(parents=True, exist_ok=True)
        body = {"ts": time.time(), "attempt": self.job["attempt"], **data}
        (path / f"{self.job['id']}.{attempt or self.job['attempt']}.now").write_text(json.dumps(body))

    def draw(self, width=150, **kw):
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        return snap, [t for _, t in top.render(self.realm, snap, width, **kw)[0]]

    def test_now_sits_left_of_job_and_children_are_nested_under_their_row(self):
        self.put({"now": "Bash pytest -q", "tasks": [{"text": "scan the repo", "now": "Read a.py"}]})
        snap, lines = self.draw()
        row = next(i for i, t in enumerate(lines) if "worker1" in t)
        self.assertIn("Bash pytest -q", lines[row])
        self.assertLess(lines[row].index("Bash pytest"), lines[row].index("build"))
        self.assertRegex(lines[row + 1], r"^ +Read a\.py +(\| +)*  \|_ scan the repo$")  # under its row
        self.assertIn("NOW", "\n".join(lines))
        for fancy in (False, True):  # the same ASCII marker in both modes
            shown = top.render(self.realm, snap, 150, fancy=fancy)[0]
            self.assertIn("|_ scan the repo", "\n".join(t for _, t in shown))

    def test_a_narrow_window_drops_now_before_job(self):
        self.put({"now": "Bash pytest -q"})
        for width in (60, 80, 100, 120):  # MODEL and EPIC come before NOW, so it needs a wider window than it did
            _, lines = self.draw(width)
            self.assertNotIn("Bash pytest", "\n".join(lines))
            self.assertIn("build", "\n".join(lines))
        for width in (150, 200):
            _, lines = self.draw(width)
            self.assertIn("Bash pytest", "\n".join(lines))
            self.assertTrue(all(look.width(t) <= width - 1 for t in lines))

    def test_stale_or_foreign_activity_is_blank(self):
        self.put({"now": "from an earlier attempt"}, attempt=self.job["attempt"] + 1)
        self.assertNotIn("earlier attempt", "\n".join(self.draw()[1]))
        self.put({"now": "from the previous run", "attempt": self.job["attempt"] - 1})
        self.assertNotIn("previous run", "\n".join(self.draw()[1]))
        self.put({"now": "still here"})
        self.assertIn("still here", "\n".join(self.draw()[1]))
        self.b.db.execute("UPDATE jobs SET state = 'queued', worker = ''")  # the run ended
        self.assertNotIn("still here", "\n".join(self.draw()[1]))

    def test_hostile_text_never_reaches_the_screen_as_control_characters(self):
        evil = "\x1b]0;owned\x07 \u202e evil\r\n\x9b2J"
        self.put({"now": evil, "tasks": [{"text": "\x1b[31mred\x1b[0m", "now": "\t"}]})
        _, lines = self.draw(120)
        for text in lines:
            self.assertTrue(all(c.isprintable() for c in text), repr(text))
        self.put({"now": 5, "tasks": "no"})
        self.draw()
        path = self.realm.state / "jobs" / f"{self.job['id']}.{self.job['attempt']}.now"
        path.write_text('{"ts": ')
        self.draw()

    def test_status_never_shows_activity_and_nothing_reaches_the_ledger(self):
        self.put({"now": "SECRETWORDS", "tasks": [{"text": "NESTEDWORDS", "now": "x"}]})
        snap, lines = self.draw()
        self.assertIn("SECRETWORDS", "\n".join(lines))
        out = "\n".join(t for _, t in top.render(self.realm, snap, 120, status=True)[0])
        self.assertNotIn("SECRETWORDS", out)
        self.assertNotIn("NESTEDWORDS", out)
        self.assertNotIn("|_", out)
        dump = str([list(map(tuple, self.b.db.execute(f"SELECT * FROM {t}")))
                    for t in ("jobs", "events", "alerts", "writes", "spend")])
        self.assertNotIn("SECRETWORDS", dump)

    def test_a_plan_job_shows_its_activity_too(self):
        self.b.db.execute("UPDATE jobs SET kind = 'plan'")
        self.put({"now": "Read the goal"})
        self.assertIn("Read the goal", "\n".join(self.draw()[1]))


class NowPlaceTest(ScreenTest):
    """NOW sits between EPIC and JOB; JOB is the last column and runs to the right edge."""
    TEXT = "Bash 日本語😀 pytest -q --long"

    def setUp(self):
        super().setUp()
        self.b.hello("worker2", "worker", 2)
        self.b.submit("建築 " + " ".join(f"queued{n}" for n in range(1, 40)) + " 😀 end", "p")
        self.put({"now": self.TEXT, "tasks": [{"text": "scan 日本語", "now": "Read 😀 a.py"}]})

    def shown(self, width, fancy):
        return top.render(self.realm, top.snapshot(self.realm, is_alive=lambda pid: True), width, fancy=fancy)[0]

    def test_job_keeps_its_room_and_every_line_fits_from_narrow_to_wide(self):
        for fancy in (False, True):
            for width in range(40, 221, 5):
                lines = [t for _, t in self.shown(width, fancy)]
                self.assertTrue(all(look.width(t) <= width - 1 for t in lines), (width, fancy))
                head = next(t for t in lines if "STATE" in t)
                if "NOW" not in head:  # it gives way before JOB
                    self.assertNotIn("pytest", "\n".join(lines))
                    continue
                now, job = look.width(head[:head.index("NOW")]), look.width(head[:head.index("JOB")])
                self.assertLess(now, job)
                self.assertTrue(head.endswith("JOB"))
                self.assertGreaterEqual(width - 1 - job, top.JOB_MIN)
                size = width - 1  # NOW is as wide as its longest text, unless JOB_MIN or its 2/5 cap say less
                want = min(len(self.TEXT), size - now - top.JOB_MIN - 1, max(12, (size - now) * 2 // 5))
                self.assertEqual(job, now + want + 1, (width, fancy))  # so JOB gets what it got with NOW at the end
                title = [t for t in lines if re.search(r"queued\d", t)]
                self.assertGreater(len(title), 1)
                self.assertGreaterEqual(max(map(look.width, title)), width - 9, (width, fancy))  # up to the edge
                for t in title:  # the first line and the wrapped ones keep to JOB
                    self.assertGreaterEqual(look.width(t[:re.search(r"queued\d", t).start()]), job, (width, fancy, t))

    def cut(self, text, cells):  # the index in text where `cells` cells have gone by
        return next(i for i in range(len(text) + 1) if look.width(text[:i]) == cells)

    def test_job_keeps_the_width_it_had_for_any_now_text_and_stands_under_its_header(self):
        for text in ("a", "ls", "\U0001F600", "Bash pytest -q --long text that goes on and on"):
            for fancy in (False, True):
                for width in (100, 120, 134, 140, 150, 170, 180, 200, 224):
                    self.put({"now": "", "tasks": []})  # no NOW text: the cells left of NOW are those left of JOB
                    bare = next(t for _, t in self.shown(width, fancy) if "STATE" in t)
                    left = look.width(bare[:bare.index("JOB")])
                    self.put({"now": text, "tasks": []})
                    lines = [t for _, t in self.shown(width, fancy)]
                    head = next(t for t in lines if "STATE" in t)
                    size, room = width - 1, width - 1 - left - top.JOB_MIN - 1
                    old = min(len(text), room, max(12, (size - left) * 2 // 5)) if room >= 12 else 0
                    start, where = left + old + (old > 0), (text, width, fancy, old)
                    self.assertTrue(head.endswith("JOB"), where)
                    self.assertEqual(look.width(head[:-3]), start, where)
                    if old:  # the word NOW is cut or padded to the cells of the column
                        self.assertEqual(head[self.cut(head, left):][:old + 1], "NOW"[:old].ljust(old) + " ", where)
                    else:
                        self.assertNotIn("NOW", head, where)
                    row = next(t for t in lines if "worker1" in t)
                    at = self.cut(row, start)
                    self.assertEqual((row[at - 1], row[at].strip()[:1] > ""), (" ", True), (*where, row))
                    for t in lines:  # the wrapped lines of a long title keep to JOB as well
                        if re.search(r"queued\d", t):
                            self.assertGreaterEqual(look.width(t[:re.search(r"queued\d", t).start()]), start, where)

    def test_rows_align_under_the_header_and_an_idle_window_keeps_the_cells(self):
        for fancy in (False, True):
            lines = [t for _, t in self.shown(150, fancy)]
            head = next(t for t in lines if "WORKER" in t)
            for word in ("Bash 日本語😀", "Read 😀 a.py"):
                line = next(t for t in lines if word in t)
                self.assertEqual(look.width(line[:line.index(word)]), look.width(head[:head.index("NOW")]))
            idle = next(t for t in lines if "worker2" in t)
            self.assertEqual(look.width(idle[:idle.index("worker2")]), look.width(head[:head.index("WORKER")]))
            self.assertNotIn("pytest", idle)
            self.assertEqual(idle[head.index("NOW"):head.index("JOB")].strip(), "")

    def test_colors_cover_the_right_cells_with_and_without_now_text(self):
        for fancy in (False, True):
            rows = [(s, t) for s, t in self.shown(150, fancy) if s.startswith("job:")]
            self.assertGreaterEqual(len(rows), 3)
            for style, text in rows:
                parts = look.spans(style, text)
                self.assertEqual("".join(t for _, t in parts), text)
                info = [t for s, t in parts if s == "info"]
                if "Bash 日本語" in text or "Read 😀" in text:
                    self.assertEqual(len(info), 1)
                    self.assertTrue(self.TEXT.startswith(info[0]) or "Read 😀 a.py".startswith(info[0]), info)
                else:
                    self.assertEqual(info, [])
                if "build the thing" in text and "|_" not in text:
                    name = parts[-1][1]
                    self.assertTrue(name.startswith("build the thing"), parts)  # JOB text is after the epic
                    self.assertEqual(parts[0][1].strip(), text.split()[0])  # the state symbol
                    self.assertIn("running", "".join(t for s, t in parts if s in ("good",)))
                if "建築" in text:
                    self.assertTrue(parts[-1][1].startswith("建築"), parts)

    def test_status_has_no_now_column(self):
        snap = top.snapshot(self.realm, is_alive=lambda pid: True)
        lines = [t for _, t in top.render(self.realm, snap, 150, status=True)[0]]
        self.assertNotIn("NOW", "\n".join(lines))
        self.assertNotIn("Bash", "\n".join(lines))
