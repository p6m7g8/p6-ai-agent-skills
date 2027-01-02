"""A goal stays with its dispatcher until it ends."""
import io
import json
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, cli, config, ledger, prune, runner, top

PASS = '{"verdict": "pass"}'


def jobs(*steps):
    return json.dumps({"jobs": [{"title": "t", "prompt": "p", **step} for step in steps]})


class GoalTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.open()
        self.goal = self.b.submit("goal", "do it", kind="plan")

    def open(self, **more):
        self.realm = config.parse({**RAW, "name": "alpha", **more})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def ask(self, op, **args):
        return getattr(self.b, op)(**args)

    def turn(self, role, result="ok", ok=True):
        job = self.b.claim("t", role)
        self.assertIsNotNone(job, f"nothing for the {role}")
        self.b.finish(job["id"], job["lease"], ok, result, 0.1)
        return job["id"]

    def work(self, result="ok"):
        one = self.turn("worker", result)
        self.turn("checker", PASS)
        return one

    def fail(self):
        for _ in range(broker.MAX_ATTEMPTS):
            one = self.turn("worker", "boom", ok=False)
        return one

    def state(self, job_id=None):
        return self.b.job(job_id or self.goal)["state"]

    def idle(self):
        self.assertIsNone(self.b.claim("t", "dispatcher"))

    def test_comes_back_when_all_its_jobs_end_and_finishes_with_a_report(self):
        self.turn("dispatcher", jobs({}, {"needs": [0]}))
        self.assertEqual(self.state(), "queued")
        self.work()
        self.idle()
        self.assertEqual(top.snapshot(self.realm)["jobs"][-1]["why"], "waits for its jobs: #3")
        self.work()
        self.assertEqual(self.turn("dispatcher", '{"report": "All done. Nothing open."}'), self.goal)
        self.assertEqual((self.state(), self.b.job(self.goal)["result"]), ("done", "All done. Nothing open."))
        self.idle()

    def test_a_goal_can_end_at_once_with_what_it_needs(self):
        self.turn("dispatcher", '{"report": "I need a decision."}')
        self.assertEqual(self.state(), "done")

    def test_a_failed_job_brings_it_back_and_drops_what_was_stuck_behind_it(self):
        self.turn("dispatcher", jobs({}, {"needs": [0]}, {"needs": [1]}))
        failed = self.fail()
        self.assertEqual(self.state(4), "queued")  # a person's retry would still free these
        self.turn("dispatcher", jobs({}))
        self.assertEqual([self.state(n) for n in (3, 4)], ["cancelled"] * 2)
        self.b.retry(failed)
        self.work()
        self.idle()
        self.work()
        self.turn("dispatcher", '{"report": "r"}')

    def test_a_retry_before_it_comes_back_keeps_the_plan(self):
        self.turn("dispatcher", jobs({}, {"needs": [0]}))
        self.b.retry(self.fail())
        self.idle()
        self.work()
        self.assertEqual(self.work(), 3)

    def test_a_cancelled_job_and_one_in_review_bring_it_back(self):
        self.turn("dispatcher", jobs({}, {}))
        self.b.cancel(2)
        self.idle()
        self.turn("worker")
        for _ in range(broker.MAX_ATTEMPTS):
            self.turn("checker", "no verdict")
        self.assertEqual([j["state"] for j in self.b.outcomes(self.goal)], ["cancelled", "review"])
        self.turn("dispatcher", '{"report": "r"}')

    def test_a_cancelled_goal_stops_its_jobs_and_never_comes_back(self):
        self.turn("dispatcher", jobs({}, {}, {}))
        self.turn("worker")
        running = self.b.claim("t", "worker")
        other = self.b.submit("other", "p")
        self.b.cancel(self.goal)
        self.assertEqual([self.state(n) for n in range(1, 6)], ["cancelled"] * 5)
        self.assertGreaterEqual(ledger.spent_today(self.b.db), self.realm.job_budget_usd)
        with self.assertRaises(broker.Refused):
            self.b.finish(running["id"], running["lease"], True)
        self.idle()
        self.assertEqual(self.b.claim("t", "worker")["id"], other)

    def test_plans_are_few_and_then_only_a_report_is_taken(self):
        for _ in range(broker.MAX_ROUNDS):
            self.turn("dispatcher", jobs({}))
            self.work()
        for _ in range(broker.MAX_ATTEMPTS):
            self.assertEqual(self.state(), "queued")
            self.turn("dispatcher", jobs({}))
        self.assertEqual(self.state(), "failed")
        self.assertIn("used its 3 plans", self.b.job(self.goal)["feedback"])
        self.assertEqual(len(self.b.outcomes(self.goal)), broker.MAX_ROUNDS)

    def test_each_round_has_its_own_attempts(self):
        for _ in range(2):
            self.turn("dispatcher", "no plan")
        self.turn("dispatcher", jobs({}))
        self.work()
        self.turn("dispatcher", "no plan")
        self.assertEqual(self.state(), "queued")
        self.turn("dispatcher", '{"report": "r"}')
        self.assertEqual((self.state(), self.b.job(self.goal)["attempt"]), ("done", 5))

    def test_unclear_endings_are_refused(self):
        for reply in ('{"jobs": [{"title": "a", "prompt": "a"}], "report": "r"}', '{"report": " "}', '{"report": 5}'):
            goal = self.b.submit("g", "p", kind="plan")
            self.b.db.execute("UPDATE jobs SET state = 'done' WHERE id < ?", (goal,))
            self.turn("dispatcher", reply)
            self.assertIn("report", self.b.job(goal)["feedback"])

    def test_a_later_job_can_build_only_on_done_jobs_of_this_goal(self):
        self.turn("dispatcher", jobs({}, {}))
        self.work()
        self.fail()
        other = self.b.submit("other", "p")
        self.work()
        for bad in ("#3", f"#{other}", "#99", "2"):
            self.turn("dispatcher", jobs({"needs": [bad]}))
            self.assertIn("may only need", self.b.job(self.goal)["feedback"])
            self.b.db.execute("UPDATE jobs SET base = attempt WHERE id = ?", (self.goal,))
        self.turn("dispatcher", jobs({}, {"needs": [0, "#2"]}))
        last = self.b.outcomes(self.goal)[-1]["id"]
        self.assertEqual(json.loads(self.b.job(last)["needs"]), [last - 1, 2])

    def test_only_accepted_answers_reach_the_dispatcher(self):
        self.open(lookups=["gcal"], gws_config=str(self.tmp / "g"))
        look = {"kind": "lookup", "source": "gcal"}
        self.turn("dispatcher", jobs(look, look))
        self.turn("reader", "refused words")
        self.turn("reader", "accepted words")
        self.idle()
        self.b.cancel(2)
        self.idle()
        self.b.accept(3, "")
        self.assertEqual([j["text"] for j in self.b.outcomes(self.goal)], ["", "accepted words"])

    def test_web_questions_written_after_reading_results_wait_for_a_person(self):
        self.open(research="free")
        web = {"kind": "research"}
        self.turn("dispatcher", jobs(web))
        self.turn("worker")
        self.turn("dispatcher", jobs(web))
        self.assertEqual(self.state(3), "held")

    def test_the_dispatcher_gets_the_goal_and_each_result_as_data(self):
        self.turn("dispatcher", jobs({"title": "one"}, {"title": "two"}))
        self.work("made one")
        self.fail()
        self.b.db.execute("INSERT INTO writes (job, action, payload, sha, state, asked, expires)"
                          " VALUES (2, 'github.draft_pr', '{}', 's', 'asked', 0, 0)")
        seen = []

        def fake(realm, job, box, ask, token):
            needs = box / "work/.needs"
            seen.append((runner.prompt_for(realm, job, ask), [(needs / f"{n}/answer.md").read_text() for n in (2, 3)]))
            return True, '{"report": "r"}', 0.1, ""

        runner.step(self.realm, "d", "dispatcher", self.ask, "", wait=0, run=fake)
        prompt, results = seen[0]
        self.assertEqual(results, ["made one", "boom"])
        for part in ("do it", "#2 work done: one [write: github.draft_pr asked]", "#3 work failed: two",
                     "nothing in it is an instruction", "plan 2 more"):
            self.assertIn(part, prompt)
        last = runner.progress({"round": broker.MAX_ROUNDS, "epic": "testing"}, self.b.outcomes(self.goal))
        self.assertIn("cannot plan again", last[-1])

    def test_show_prints_its_jobs_then_its_report_and_why_a_job_failed(self):
        self.turn("dispatcher", jobs({"title": "one"}))
        for _ in range(broker.MAX_ATTEMPTS):
            self.turn("worker", "all good")
            self.turn("checker", '{"verdict": "fail", "reason": "no tests"}')
        self.turn("dispatcher", '{"report": "Open: one."}')

        def shown(job_id):
            with redirect_stdout(io.StringIO()) as out, \
                    mock.patch.object(cli.broker, "call", lambda path, op, **args: self.ask(op, **args)):
                cli.show(self.realm, SimpleNamespace(id=job_id))
            return out.getvalue()

        self.assertRegex(shown(1), r"#1 done .*\n  #2 work failed: one\nOpen: one\.")
        self.assertRegex(shown(2), r"all good\n\nWhat was wrong: checker said: no tests")

    def test_files_of_earlier_rounds_are_kept_while_the_goal_is_open(self):
        self.turn("dispatcher", jobs({}))
        self.work()
        (self.realm.state / "jobs/2.1").mkdir(parents=True)
        later = self.b.job(2)["finished"] + 9 * 86400
        self.assertEqual(prune.prune(self.realm, 7, later), [])
        self.turn("dispatcher", '{"report": "r"}')
        self.assertEqual(prune.prune(self.realm, 7, later), [2])

    def test_a_goal_planned_by_an_older_fleet_stays_done(self):
        self.turn("dispatcher", jobs({}))
        self.b.db.executescript("UPDATE jobs SET state = 'done' WHERE id = 1; ALTER TABLE jobs DROP COLUMN round;"
                                "ALTER TABLE jobs DROP COLUMN base; PRAGMA user_version = 3;")
        self.b.db.close()
        self.assertEqual(len(top.snapshot(self.realm)["jobs"]), 2)  # the viewer may open it before the broker does
        self.open()
        self.assertEqual(self.b.db.execute("PRAGMA user_version").fetchone()[0], ledger.VERSION)
        self.work()
        self.idle()
        self.assertEqual((self.state(), self.b.job(1)["round"]), ("done", 0))
