import json
import time

from .helpers import RAW, RealmCase

from fleet import broker, config, gate
from fleet.gate import Refused

ASK = {"action": "github.draft_pr", "title": "t", "body": "b", "head": "a" * 40, "changes": "1 0 a"}


class GateTest(RealmCase):
    def start(self, **more):
        self.realm = config.parse({**RAW, "name": "alpha", **more})
        self.b = broker.Broker(self.realm)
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
