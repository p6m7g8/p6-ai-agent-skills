import fcntl
import json
import socket
import sqlite3
import threading
import time
from unittest import mock

from .helpers import RealmCase

from .helpers import EpicBroker
from fleet import broker, ledger, runner


class BrokerTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)

    def run_one(self, role, result="ok", ok=True, cost=0.1):
        job = self.b.claim("t", role)
        self.assertIsNotNone(job)
        self.b.finish(job["id"], job["lease"], ok, result, cost)
        return job

    def state(self, job_id):
        return self.b.job(job_id)["state"]

    def test_reads_stay_right_while_other_threads_write(self):
        """Every window talks to the broker at once, and all of them share one database connection."""
        one, wrong, stop = self.b.submit("t", "p"), [], threading.Event()

        def read():
            while not stop.is_set():
                try:
                    if self.b.job(one)["id"] != one:
                        wrong.append("another job")
                except Exception as exc:  # anything at all is the bug
                    wrong.append(repr(exc))

        readers = [threading.Thread(target=read) for _ in range(6)]
        for thread in readers:
            thread.start()
        for n in range(400):
            self.b.submit(f"t{n}", "p")
        stop.set()
        for thread in readers:
            thread.join()
        self.assertEqual(wrong[:3], [])

    def test_a_reply_full_of_braces_cannot_hold_up_the_broker(self):
        began = time.monotonic()
        for text in ('{"a":' * 16_000, "{" * 80_000):
            with self.assertRaises(broker.Refused):
                broker.last_json(text)
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual(broker.last_json('if (x) { y } then {"verdict": "pass"}'), {"verdict": "pass"})

    def test_work_is_done_only_after_a_check_passes(self):
        one = self.b.submit("t", "p")
        self.run_one("worker")
        self.assertEqual(self.state(one), "checking")
        check = self.run_one("checker", 'Looks right. {"verdict": "pass"}')
        self.assertEqual(self.state(one), "done")
        self.assertNotEqual(self.b.job(one)["model"], self.b.job(check["id"])["model"])

    def test_failed_check_sends_the_reason_back(self):
        one = self.b.submit("t", "p")
        self.run_one("worker")
        self.run_one("checker", '{"verdict": "fail", "reason": "no tests"}')
        self.assertEqual(self.state(one), "queued")
        self.assertIn("no tests", self.b.job(one)["feedback"])

    def test_gives_up_after_three_attempts(self):
        one = self.b.submit("t", "p")
        for _ in range(3):
            self.run_one("worker", "boom", ok=False)
        self.assertEqual(self.state(one), "failed")

    def test_unreadable_verdict_never_passes(self):
        one = self.b.submit("t", "p")
        self.run_one("worker")
        for _ in range(3):
            self.run_one("checker", "all good!")
        self.assertEqual(self.state(one), "review")

    def test_two_claimers_never_share_a_job(self):
        for n in range(20):
            self.b.submit(f"t{n}", "p")
        got = []
        def work():
            while job := self.b.claim("t", "worker"):
                got.append(job["id"])
        threads = [threading.Thread(target=work) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(got), list(range(1, 21)))

    def test_claim_wakes_when_work_arrives(self):
        threading.Timer(0.3, self.b.submit, ("t", "p")).start()
        began = time.monotonic()
        self.assertIsNotNone(self.b.claim("t", "worker", wait=10))
        self.assertLess(time.monotonic() - began, 2)

    def test_retire_refuses_a_worker_with_a_running_job(self):
        self.b.submit("t", "p")
        self.b.submit("u", "p")
        self.b.claim("worker1", "worker")
        with self.assertRaisesRegex(broker.Refused, "running job"):
            self.b.retire("worker1")
        self.assertIsNotNone(self.b.claim("worker1", "worker"))  # not retired by the refusal

    def test_a_retired_name_gets_no_job_and_hello_brings_it_back(self):
        self.b.submit("t", "p")
        self.b.retire("worker1")
        with self.assertRaisesRegex(broker.Refused, broker.RETIRED):
            self.b.claim("worker1", "worker")
        self.assertEqual(self.state(1), "queued")
        self.assertIsNotNone(self.b.claim("worker2", "worker"))  # other names are not affected
        self.b.submit("u", "p")
        self.b.hello("worker1", "worker", 1)
        self.assertIsNotNone(self.b.claim("worker1", "worker"))

    def test_a_claim_already_waiting_is_ended_by_retire(self):
        got = []

        def wait():
            try:
                got.append(self.b.claim("worker1", "worker", wait=30))
            except broker.Refused as exc:
                got.append(str(exc))

        thread = threading.Thread(target=wait)
        thread.start()
        time.sleep(0.2)
        self.b.retire("worker1")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.b.submit("t", "p")
        self.assertEqual(got, [broker.RETIRED])
        self.assertEqual(self.state(1), "queued")

    def test_retire_is_an_admin_op_and_a_retired_runner_ends_cleanly(self):
        self.assertIn("retire", broker.ADMIN_OPS)
        ended = []
        with mock.patch.object(runner.broker, "call", lambda path, op, **a: getattr(self.b, op)(**a)), \
                mock.patch.object(runner.secret, "read", lambda realm, what: ""), \
                mock.patch.object(runner.board, "watching", lambda *a: None):
            thread = threading.Thread(target=lambda: ended.append(runner.loop(self.realm, "worker1", "worker")))
            thread.start()
            time.sleep(0.3)
            self.b.retire("worker1")
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(ended, [None])
        self.assertIsNone(self.b.db.execute("SELECT 1 FROM workers WHERE name = 'worker1'").fetchone())

    def test_restart_keeps_jobs_and_old_lease_still_works(self):
        self.b.submit("t", "p")
        job = self.b.claim("t", "worker")
        again = EpicBroker(self.realm)
        self.addCleanup(again.db.close)
        self.assertIsNone(again.claim("other", "worker"))
        self.assertEqual(again.finish(job["id"], job["lease"], True), "checking")

    def test_silent_runner_loses_its_job_and_its_late_answer(self):
        self.b.submit("t", "p")
        old = self.b.claim("t", "worker")
        self.assertEqual(self.b.reap(time.time() + 500), 1)
        new = self.b.claim("t2", "worker")
        self.assertEqual(new["id"], old["id"])
        with self.assertRaises(broker.Refused):
            self.b.finish(old["id"], old["lease"], True)

    def test_a_silent_runners_reason_is_stored_as_the_runners(self):
        self.b.submit("t", "p")
        self.b.claim("t", "worker")
        self.b.reap(time.time() + 500)
        self.assertEqual([one["by"] for one in broker.reasons_of(self.b.job(1))], ["runner"])

    def test_finished_is_set_only_in_an_ending_state(self):
        one = self.b.submit("t", "p")
        self.assertIsNone(self.b.job(one)["finished"])
        job = self.b.claim("t", "worker")
        self.assertIsNone(self.b.job(one)["finished"])
        self.b.finish(job["id"], job["lease"], False, "boom")
        self.assertEqual(self.state(one), "queued")
        self.assertIsNone(self.b.job(one)["finished"])
        self.run_one("worker")
        self.assertEqual(self.state(one), "checking")
        self.assertIsNone(self.b.job(one)["finished"])
        before = time.time()
        self.run_one("checker", '{"verdict": "pass"}')
        self.assertEqual(self.state(one), "done")
        self.assertGreaterEqual(self.b.job(one)["finished"], before)

    def test_job_lost_until_out_of_attempts_gets_a_finished_time(self):
        one = self.b.submit("t", "p")
        for _ in range(3):
            self.b.claim("t", "worker")
            self.assertIsNone(self.b.job(one)["finished"])
            self.b.reap(time.time() + 500)
        self.assertEqual(self.state(one), "failed")
        self.assertIsNotNone(self.b.job(one)["finished"])

    def test_retry_by_a_person_clears_finished(self):
        one = self.b.submit("t", "p")
        for _ in range(3):
            self.run_one("worker", "boom", ok=False)
        self.assertIsNotNone(self.b.job(one)["finished"])
        self.b.retry(one)
        self.assertIsNone(self.b.job(one)["finished"])

    def test_job_that_may_have_written_is_never_rerun(self):
        one = self.b.submit("t", "p")
        self.b.claim("t", "worker")
        self.b.db.execute("UPDATE jobs SET wrote = 1")
        self.b.reap(time.time() + 500)
        self.assertEqual(self.state(one), "review")

    def test_plan_makes_ordered_jobs(self):
        self.b.submit("t", "p", kind="plan")
        steps = [{"title": "a", "prompt": "a"}, {"title": "b", "prompt": "b", "needs": [0]}]
        self.run_one("dispatcher", json.dumps({"jobs": steps}))
        first = self.b.claim("t", "worker")
        self.assertEqual(first["title"], "a")
        self.assertIsNone(self.b.claim("t", "worker"))
        self.b.finish(first["id"], first["lease"], True)
        self.run_one("checker", '{"verdict": "pass"}')
        self.assertEqual(self.b.claim("t", "worker")["title"], "b")

    def test_oversized_or_circular_plans_are_refused(self):
        for steps in ([{"title": "a", "prompt": "a"}] * 13, [{"title": "a", "prompt": "a", "needs": [0]}], []):
            one = self.b.submit("t", "p", kind="plan")
            for _ in range(3):
                self.run_one("dispatcher", json.dumps({"jobs": steps}))
            self.assertEqual(self.state(one), "failed")
        self.assertIsNone(self.b.claim("t", "worker"))

    def test_day_budget_stops_new_work(self):
        self.b.submit("a", "p")
        self.b.submit("b", "p")
        self.run_one("worker", cost=self.realm.day_budget_usd)
        self.assertIsNone(self.b.claim("t", "worker"))

    def test_cancelling_a_job_cancels_what_needs_it(self):
        one = self.b.submit("a", "p")
        two = self.b.submit("b", "p", needs=[one])
        three = self.b.submit("c", "p", needs=[one, two])
        other = self.b.submit("d", "p")
        self.b.cancel(one)
        self.assertEqual([self.state(n) for n in (one, two, three, other)], ["cancelled"] * 3 + ["queued"])

    def test_cancelled_parent_stays_cancelled(self):
        one = self.b.submit("t", "p")
        self.run_one("worker")
        self.b.cancel(one)
        self.run_one("checker", '{"verdict": "fail"}')
        self.assertEqual(self.state(one), "cancelled")

    def test_socket_is_private_and_limited(self):
        with broker.Server(self.realm.socket, self.b, {"job"}) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.assertEqual(self.realm.socket.stat().st_mode & 0o077, 0)
            for op in ("submit", "claim", "_add", "db"):
                with self.assertRaises(broker.Refused):
                    broker.call(self.realm.socket, op)
            server.shutdown()

    def test_a_second_broker_is_refused_and_changes_nothing(self):
        lock = self.realm.state / "broker.lock"
        with open(lock, "w", encoding="utf-8") as first:
            fcntl.flock(first, fcntl.LOCK_EX)
            print(123, file=first, flush=True)
            with self.assertRaisesRegex(broker.Refused, "already running"):
                broker.serve(self.realm)
        self.assertEqual(lock.read_text(), "123\n")

    def test_no_answer_counts_as_a_lost_connection(self):
        with socket.socket(socket.AF_UNIX) as deaf:
            deaf.bind(str(self.realm.socket))
            deaf.listen()
            threading.Thread(target=lambda: deaf.accept()[0].close(), daemon=True).start()
            with self.assertRaises(ConnectionError):
                broker.call(self.realm.socket, "job", job_id=1)

    def test_an_older_ledger_gains_the_new_columns_and_keeps_its_jobs(self):
        self.b.submit("kept", "p")
        self.b.db.execute("ALTER TABLE jobs DROP COLUMN writes")
        self.b.db.close()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.run_one("worker")
        self.assertEqual((self.b.job(1)["title"], self.b.job(1)["writes"]), ("kept", "[]"))

    def test_viewer_cannot_write(self):
        view = ledger.read_only(self.realm.db)
        self.addCleanup(view.close)
        with self.assertRaises(sqlite3.OperationalError):
            view.execute("DELETE FROM jobs")

    def test_failed_need_holds_the_next_job_until_a_person_retries(self):
        one = self.b.submit("a", "p")
        two = self.b.submit("b", "p", needs=[one])
        for _ in range(3):
            self.run_one("worker", "boom", ok=False)
        self.assertIsNone(self.b.claim("t", "worker"))
        self.assertEqual(self.why(two), f"blocked: #{one} is failed")
        self.b.retry(one)
        self.assertEqual(self.why(two), f"needs #{one}")
        self.assertEqual(self.run_one("worker")["attempt"], 4)
        self.run_one("checker", '{"verdict": "pass"}')
        self.assertEqual(self.b.claim("t", "worker")["id"], two)

    def why(self, job_id):
        return ledger.waiting_for(self.b.db, self.b.job(job_id), self.realm.day_budget_usd)

    def test_retry_refuses_unsafe_jobs(self):
        one = self.b.submit("a", "p")
        with self.assertRaises(broker.Refused):
            self.b.retry(one)
        self.b.db.execute("UPDATE jobs SET state = 'review', wrote = 1")
        with self.assertRaises(broker.Refused):
            self.b.retry(one)

    def test_lost_and_cancelled_runs_are_not_free(self):
        self.b.submit("a", "p")
        self.b.claim("t", "worker")
        self.b.reap(time.time() + 500)
        self.assertEqual(ledger.spent_today(self.b.db), self.realm.job_budget_usd)
        self.b.cancel(self.b.claim("t", "worker")["id"])
        self.assertEqual(ledger.spent_today(self.b.db), 2 * self.realm.job_budget_usd)

    def test_spent_budget_is_the_stated_reason(self):
        self.b.submit("a", "p")
        two = self.b.submit("b", "p")
        self.run_one("worker", cost=self.realm.day_budget_usd)
        self.assertEqual(self.why(two), "day budget spent")

    def test_other_ledger_version_is_refused(self):
        self.b.db.execute("PRAGMA user_version = 99")
        with self.assertRaises(ledger.VersionError):
            ledger.connect(self.realm.db)

    def test_an_epic_keeps_its_jobs_to_its_own_workers(self):
        plan = self.b.submit("goal", "p", kind="plan", epic="search")
        self.assertIsNone(self.b.claim("t", "dispatcher"))
        job = self.b.claim("t", "dispatcher", epic="search")
        self.assertEqual(job["id"], plan)
        self.b.finish(job["id"], job["lease"], True, '{"jobs": [{"title": "a", "prompt": "a"}]}')
        self.assertIsNone(self.b.claim("t", "worker"))
        work = self.b.claim("t", "worker", epic="search")
        self.b.finish(work["id"], work["lease"], True)
        self.assertIsNone(self.b.claim("t", "checker"))
        self.assertEqual(self.b.claim("t", "checker", epic="search")["parent"], work["id"])
        with self.assertRaises(broker.Refused):
            self.b.submit("a", "p", epic="Bad name; rm")
