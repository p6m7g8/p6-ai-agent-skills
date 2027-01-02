"""What a dispatcher's window shows: job control from the ledger, never the model's transcript."""
import io
import json
import time
from contextlib import redirect_stdout
from unittest import mock

from .helpers import RAW, RealmCase
from .test_flow import pack

from .helpers import EpicBroker
from fleet import board, broker, config, ledger, runner

PRIVATE_TEXT = "private-prompt-text"


def plan(*steps):
    return json.dumps({"jobs": [{"title": "t", "prompt": PRIVATE_TEXT, **step} for step in steps]})


def event(kind, **more):
    return json.dumps({"type": kind, **more})


class BoardTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.realm = config.parse({**RAW, "name": "alpha", "research": "ask"})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.goal = self.b.submit("Tidy the output", "do it", kind="plan")

    def step(self, role, reply, ok=True, epic=""):
        out = io.StringIO()
        with redirect_stdout(out):
            runner.step(self.realm, "w1", role, lambda op, **a: getattr(self.b, op)(**a), "", wait=0,
                        run=lambda *a: (ok, reply, 0.31, "s"), save=pack, epic=epic)
        return out.getvalue()

    def test_an_accepted_plan_shows_real_ids_states_and_needs(self):
        text = self.step("dispatcher", plan({"title": "Add the view"}, {"title": "Second", "needs": [0]},
                                            {"title": "Ask the web", "kind": "research"}))
        self.assertIn(f"=== goal #{self.goal}  Tidy the output   round 1 of {broker.MAX_ROUNDS}", text)
        self.assertIn("planned 3 jobs   $0.31", text)
        self.assertIn("#2 work     queued    Add the view", text)
        self.assertIn("#3 work     queued    Second   needs #2", text)
        self.assertIn(f"#4 research held      Ask the web   fleet accept alpha 4  or  fleet cancel alpha 4", text)
        self.assertNotIn(PRIVATE_TEXT, text)
        self.assertNotIn('"jobs"', text)

    def test_a_later_round_lists_the_jobs_that_came_back(self):
        self.step("dispatcher", plan({"title": "Add the view"}))
        self.step("worker", "did it")
        self.step("checker", '{"verdict": "pass"}')
        text = self.step("dispatcher", '{"report": "All done.\\nNothing open."}')
        self.assertIn(f"round 2 of {broker.MAX_ROUNDS}", text)
        self.assertIn("came back: #2 work     done      Add the view", text)
        self.assertIn("report   $0.31", text)
        self.assertIn("#1     All done.\n#1     Nothing open.", text)
        self.assertNotIn('{"report"', text)

    def test_a_refused_plan_shows_its_reason(self):
        text = self.step("dispatcher", '{"jobs": [{"title": "t"}]}')
        self.assertIn("not accepted: job 0 needs a title and a prompt", text)
        self.assertIn("it will try again", text)

    def test_a_failed_run_shows_its_reason_and_the_command(self):
        for _ in range(broker.MAX_ATTEMPTS - 1):
            self.step("dispatcher", "boom", ok=False)
        text = self.step("dispatcher", "boom\x1b[2J", ok=False)
        self.assertIn("goal failed: boom[2J", text)
        self.assertNotIn("\x1b", text)
        self.assertIn(f"fleet show alpha {self.goal}", text)

    def test_the_raw_reply_and_tool_inputs_never_reach_the_output(self):
        think = board.Thinking(every=0, clock=iter(range(100)).__next__)
        lines = [event("assistant", message={"content": [{"type": "text", "text": '{"jobs": []}'},
                                                         {"type": "tool_use", "name": "Bash",
                                                          "input": {"command": "rm -rf /tmp/x"}}]}),
                 "not json", event("result", result=plan({}), total_cost_usd=1)]
        out = io.StringIO()
        with redirect_stdout(out):
            finals = [think(line) for line in lines]
        self.assertEqual(finals[-1]["total_cost_usd"], 1)
        self.assertEqual(finals[:2], [{}, {}])
        self.assertEqual(think.steps, 1)
        self.assertNotIn("rm -rf", out.getvalue())
        self.assertNotIn("jobs", out.getvalue())
        self.assertRegex(out.getvalue(), r"thinking  0:\d\d, 1 steps")

    def test_worker_window_keeps_its_header_and_prints_the_stream_whole(self):
        self.b.submit("plain", "p", kind="work")
        text = self.step("worker", "did it")
        self.assertRegex(text, r"\n=== #\d+ plain  \(.*, attempt 1\)\n=== #\d+ checking  \$0.31\n")
        out = io.StringIO()
        line = event("assistant", message={"content": [{"type": "tool_use", "name": "Bash", "input": {"a": 1}}]})
        show = runner.show(line + "\n", out=lambda t: out.write(t + "\n"))
        self.assertEqual((show, out.getvalue()), ({}, line + "\n"))

    def test_an_unreadable_ledger_does_not_stop_the_job(self):
        self.realm.db.rename(self.realm.db.with_name("gone.db"))
        with mock.patch.object(ledger, "read_only", side_effect=OSError("no")):
            self.assertIsNone(board.safely(board.opened, self.realm, {"id": 1}))
            watch = board.Watch(self.realm, "testing")
            self.assertIsNone(board.safely(watch.poll))
            watch.start()
            watch.stop()

    def test_control_characters_and_long_titles_are_cut(self):
        self.assertEqual(board.short("a\x1b[31m\nb\u202e" + "x" * 200, 20), "a[31m bxxxxxxxxxxxx…")

    def test_held_content_is_not_printed(self):
        held = self.b._add("lookup", "Look it up", PRIVATE_TEXT + " answer", parent=self.goal)
        self.b.db.execute("UPDATE jobs SET result = ? WHERE id = ?", (PRIVATE_TEXT + " answer", held))
        self.b._set(held, "held", "x")
        watch = board.Watch(self.realm, "testing")
        text = "\n".join(watch.poll())
        self.assertIn(f"#{held} held   fleet accept alpha {held}  or  fleet cancel alpha {held}", text)
        self.assertNotIn(PRIVATE_TEXT, text)


class WatchTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.goal = self.b.submit("goal", "do it", kind="plan")
        job = self.b.claim("d1", "dispatcher")
        self.b.finish(job["id"], job["lease"], True, plan({}, {"title": "two"}), 0.1)
        self.watch = board.Watch(self.realm, "testing")

    def poll(self):
        return self.watch.poll(now=0)

    def test_the_first_look_is_one_picture_and_then_only_changes_once(self):
        first = self.poll()
        self.assertEqual(len(first), 1)
        self.assertIn(f"open goal #{self.goal} goal: 2 queued", first[0])
        self.assertEqual(self.poll(), [])
        job = self.b.claim("worker1", "worker")
        lines = self.poll()
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], rf"#{self.goal}  #{job['id']} running on worker1$")
        self.assertEqual(self.poll(), [])

    def test_a_failed_attempt_shows_as_queued_again(self):
        job = self.b.claim("worker1", "worker")
        self.poll()
        self.b.finish(job["id"], job["lease"], False, "boom", 0.1)
        self.assertIn("queued again after try 1 failed", self.poll()[0])
        self.assertEqual(self.poll(), [])
        self.b.claim("worker2", "worker")
        self.assertIn("running on worker2, try 2", self.poll()[0])

    def test_checking_done_and_failed_and_review_name_their_command(self):
        job = self.b.claim("worker1", "worker")
        self.poll()
        self.b.finish(job["id"], job["lease"], True, "ok", 0.1)
        self.assertRegex(self.poll()[0], rf"#{job['id']} checking *$")
        for _ in range(broker.MAX_ATTEMPTS):
            other = self.b.claim("worker1", "worker")
            self.b.finish(other["id"], other["lease"], False, "boom", 0.1)
        self.assertIn(f"failed   fleet show alpha {other['id']}", "\n".join(self.poll()))
        self.b._set(job["id"], "review", "look")
        self.assertIn(f"review   fleet show alpha {job['id']}", self.poll()[0])

    def test_an_asked_write_names_the_decide_command_once(self):
        job = self.b.claim("worker1", "worker")
        self.poll()
        cur = self.b.db.execute("INSERT INTO writes (job, action, payload, sha, state, asked, expires)"
                                " VALUES (?, 'pr', '{}', 'x', 'asked', 0, 0)", (job["id"],))
        self.assertIn(f"write {cur.lastrowid} of #{job['id']} is asked   fleet decide alpha {cur.lastrowid}",
                      self.poll()[0])
        self.assertEqual(self.poll(), [])

    def test_only_goals_of_its_own_epic_are_shown(self):
        other = self.b.submit("other", "x", kind="plan", epic="side")
        job = self.b.claim("d1", "dispatcher", epic="side")
        self.b.finish(job["id"], job["lease"], True, plan({"title": "side job"}), 0.1)
        self.assertNotIn(f"#{other}", "\n".join(self.poll()))
        mine = board.Watch(self.realm, epic="side")
        text = "\n".join(mine.poll())
        self.assertIn(f"#{other} other", text)
        self.assertNotIn(f"#{self.goal} goal", text)

    def test_the_watcher_stops_and_prints_whole_lines(self):
        out = io.StringIO()
        watch = board.Watch(self.realm, "testing", every=0.01)
        with redirect_stdout(out):
            watch.start()
            self.b.claim("worker1", "worker")
            time.sleep(0.2)
            watch.stop()
        self.assertFalse(watch.thread.is_alive())
        self.assertIn("running on worker1", out.getvalue())
