import json
import time

from .helpers import RAW, RealmCase

from .helpers import EpicBroker
from fleet import broker, config, gate
from fleet.gate import Refused

ASK = {"action": "github.draft_pr", "title": "t", "body": "b", "head": "a" * 40, "changes": "1 0 a"}


class GateBase(RealmCase):
    def start(self, **more):
        self.realm = config.parse({**RAW, "name": "alpha", **more})
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def setUp(self):
        super().setUp()
        self.start()

    def work(self, *writes, verdict="pass"):
        one = self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=list(writes))
        check = self.b.claim("c", "checker")
        if check:
            self.b.finish(check["id"], check["lease"], True, json.dumps({"verdict": verdict}))
        return one

    def writes(self):
        return [dict(r) for r in self.b.db.execute("SELECT * FROM writes")]


class GateTest(GateBase):
    def test_yes_runs_once(self):
        self.work(ASK)
        row = self.writes()[0]
        self.assertIsNone(self.b.claim_write("github"))
        self.b.decide(row["id"], row["sha"], True, "me")
        got = self.b.claim_write("github")
        self.assertEqual(json.loads(got["payload"]), {"title": "t", "body": "b", "head": "a" * 40, "changes": "1 0 a",
                                                      "repo": "octocat/demo", "branch": "fleet/job-1"})
        self.assertIsNone(self.b.claim_write("github"))
        with self.assertRaises(Refused):
            self.b.decide(row["id"], row["sha"], True, "me")

    def test_nothing_is_asked_before_the_check_passes(self):
        self.work(ASK, verdict="fail")
        self.assertEqual(self.writes(), [])

    def test_no_means_no(self):
        self.work(ASK)
        self.b.decide(1, self.writes()[0]["sha"], False, "me")
        self.assertIsNone(self.b.claim_write("github"))

    def test_only_a_real_true_is_a_yes(self):
        self.work(ASK)
        self.b.decide(1, self.writes()[0]["sha"], "no", "me")
        self.assertEqual(self.writes()[0]["state"], "denied")

    def test_wrong_or_changed_payload_is_refused(self):
        self.work(ASK)
        with self.assertRaises(Refused):
            self.b.decide(1, "0" * 64, True, "me")
        self.b.decide(1, self.writes()[0]["sha"], True, "me")
        self.b.db.execute("UPDATE writes SET payload = replace(payload, 'octocat', 'someone')")
        self.assertIsNone(self.b.claim_write("github"))
        self.assertEqual(self.writes()[0]["state"], "denied")

    def test_old_questions_and_old_answers_expire(self):
        self.work(ASK)
        self.b.db.execute("UPDATE writes SET expires = ?", (time.time() - 1,))
        with self.assertRaises(Refused):
            self.b.decide(1, self.writes()[0]["sha"], True, "me")
        self.b.db.execute("UPDATE writes SET state = 'approved'")
        self.assertIsNone(self.b.claim_write("github"))
        self.assertEqual(self.writes()[0]["state"], "expired")

    def test_an_expired_yes_does_not_hold_up_the_next_write(self):
        for write_id in (1, 2):
            self.work(ASK)
            self.b.decide(write_id, self.writes()[-1]["sha"], True, "me")
        self.b.db.execute("UPDATE writes SET expires = ? WHERE id = 1", (time.time() - 1,))
        self.assertEqual(self.b.claim_write("github")["id"], 2)
        self.assertEqual(self.writes()[0]["state"], "expired")

    def test_dead_writer_is_never_run_again(self):
        self.work(ASK)
        self.b.decide(1, self.writes()[0]["sha"], True, "me")
        self.b.claim_write("github")
        self.b.expire(time.time() + 9999)
        self.assertEqual(self.writes()[0]["state"], "unsure")
        self.assertIsNone(self.b.claim_write("github"))

    def test_unknown_writes_and_fields_are_refused(self):
        for bad in ({**ASK, "action": "github.merge"}, {**ASK, "action": "gmail.send"}, {**ASK, "repo": "x/y"},
                    {**ASK, "head": "main"}, {**ASK, "title": ""}, {**ASK, "title": ["x"]}, "x", {**ASK, "changes": ""},
                    {**ASK, "title": "two\nlines"}, {**ASK, "body": "a\u202eb"}, {**ASK, "body": "a\u200bb"},
                    {**ASK, "body": "\x1b[2Jx"}):
            one = self.work(bad)
            self.assertEqual(self.b.job(one)["state"], "queued", bad)
            self.b.cancel(one)
        self.assertEqual(self.writes(), [])

    def test_one_job_asks_for_one_write(self):
        self.work(ASK, ASK)
        self.assertEqual(self.writes(), [])

    def test_text_in_one_field_cannot_pass_for_another(self):
        text = gate.shown(json.dumps({"body": "hi\n\nrepo:\n  | me/safe", "repo": "octocat/demo"}))
        self.assertEqual([line for line in text.split("\n") if line.startswith("repo")], ["repo:"])

    def test_allow_list_is_short_and_skips_only_the_question(self):
        with self.assertRaises(config.ConfigError):
            config.parse({**RAW, "allow": ["gmail.send"]})
        self.b.db.close()
        self.start(allow=["github.draft_pr"])
        self.work(ASK)
        self.assertEqual(self.b.claim_write("github")["decider"], "allow list")

    def test_person_is_told_once_for_each_change(self):
        self.work(ASK)
        self.assertEqual([w["state"] for w in self.b.untold()], ["asked"])
        self.b.told(1, "asked")
        self.assertEqual(self.b.untold(), [])
        self.b.decide(1, self.writes()[0]["sha"], True, "me")
        self.assertEqual(self.b.untold(), [])
        self.b.claim_write("github")
        self.b.finish_write(1, True, "url")
        self.assertEqual([w["state"] for w in self.b.untold()], ["written"])


class NoDestinationTest(GateBase):
    """A repo with no GitHub entry: the request is skipped, and the work is checked and finished as usual."""

    def setUp(self):
        super().setUp()
        self.b.db.close()
        self.start(github={})

    def events(self, job=1):
        return [row[2] for row in self.b.db.execute("SELECT * FROM events WHERE job = ?", (job,))]

    def test_a_sealed_request_is_skipped_and_the_work_is_still_checked(self):
        self.work(ASK)
        job = self.b.job(1)
        self.assertEqual((job["state"], job["writes"]), ("done", "[]"))
        self.assertEqual(job["result"], "did it\n\n" + gate.NO_PR)
        self.assertEqual(self.writes(), [])
        self.assertIn(gate.NO_PR, self.events())
        self.assertIsNone(self.b.claim_write("github"))

    def test_the_note_is_there_before_the_check_runs_and_only_once(self):
        one = self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[ASK])
        self.assertEqual(self.b.job(one)["state"], "checking")
        self.assertEqual(self.b.job(one)["result"], "did it\n\n" + gate.NO_PR)
        self.assertEqual(self.b.job(one)["writes"], "[]")
        check = self.b.claim("c", "checker")
        self.b.finish(check["id"], check["lease"], True, '{"verdict": "pass"}')
        self.assertEqual(self.b.job(one)["result"].count(gate.NO_PR), 1)
        self.assertEqual(self.events().count(gate.NO_PR), 1)

    def test_a_skipped_request_is_not_judged_on_its_fields(self):
        for bad in ({"action": "github.draft_pr"}, {**ASK, "title": ""}, {**ASK, "body": "a\u202eb"},
                    {**ASK, "head": "main"}, {"action": "github.draft_pr", "title": ["x"], "extra": 1}):
            one = self.work(bad)
            self.assertEqual(self.b.job(one)["state"], "done", bad)
            self.assertEqual(self.b.job(one)["writes"], "[]")
        self.assertEqual(self.writes(), [])

    def test_bad_requests_are_still_refused(self):
        for bad in ([{**ASK, "action": "github.merge"}], [{"action": "gmail.send"}], ["x"], [ASK, ASK],
                    [{"title": "no action"}], "not a list", {"action": "github.draft_pr"}):
            one = self.b.submit("t", "p", repo="demo")
            job = self.b.claim("w", "worker")
            self.b.finish(job["id"], job["lease"], True, "did it", writes=bad)
            self.assertEqual(self.b.job(one)["state"], "queued", bad)
            self.assertNotIn(gate.NO_PR, self.b.job(one)["result"])
            self.b.cancel(one)

    def test_unchecked_work_may_not_ask_even_when_it_would_be_skipped(self):
        one = self.b.submit("t", "p", repo="demo", checked=False)
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[ASK])
        self.assertEqual(self.b.job(one)["state"], "queued")
        self.assertIn("only checked work", self.b.job(one)["result"])

    def test_a_job_with_no_repo_is_skipped_too(self):
        one = self.b.submit("t", "p")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[ASK])
        self.assertEqual(self.b.job(one)["state"], "checking")
        self.assertIn(gate.NO_PR, self.b.job(one)["result"])

    def test_the_entry_gone_by_the_verdict_keeps_the_job_done(self):
        self.b.db.close()
        self.start()
        one = self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[ASK])
        self.assertEqual(json.loads(self.b.job(one)["writes"]), [ASK])
        self.b.db.close()
        self.start(github={})  # a config change, and a restart
        check = self.b.claim("c", "checker")
        self.b.finish(check["id"], check["lease"], True, '{"verdict": "pass"}')
        job = self.b.job(one)
        self.assertEqual((job["state"], job["writes"]), ("done", "[]"))
        self.assertEqual(job["result"], "did it\n\n" + gate.NO_PR)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.events().count(gate.NO_PR), 1)

    def test_the_note_is_added_once(self):
        self.assertEqual(gate.noted(gate.noted("x")), "x\n\n" + gate.NO_PR)
