"""A cut off attempt is packed when the next one starts, and a result waits out a restarting broker."""
import subprocess
import unittest
from unittest import mock

from . import test_flow as flow

from fleet import broker, change, runner

SLEEPER = ("import signal,sys,time\nif sys.argv[2:]: signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
           "print('ready', flush=True)\ntime.sleep(60)")


class SalvageTest(flow.FlowTest):
    go, failed_check = flow.ResumeTest.go, flow.ResumeTest.failed_check

    def cut(self, marker="0"):
        """An attempt whose runner died: work in the box, no archive, and a marker if the run had begun."""
        def died(realm, job, box, ask, token):
            (box / "work" / f"try{job['attempt']}").write_text("x")
            if marker:
                change.beside(box, "run").write_text(marker)
            return False, "Claude stopped early", 0.5, ""
        self.go("worker", "", save=mock.Mock(side_effect=OSError("died")), run=died)

    def child(self, name, *more):
        """A harmless process in its own group whose command line holds the profile path of a box."""
        path = self.realm.state / "jobs" / f"{name}.json"
        proc = subprocess.Popen(["python3", "-c", SLEEPER, str(path), *more], start_new_session=True,
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait(), proc.stdout.close()))
        proc.stdout.readline()  # it is up, and has set its signals
        return proc

    def marked(self, box, text):
        marker = change.beside(box, "run")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(str(text))
        return marker

    def test_a_cut_off_attempt_with_a_marker_is_packed_and_continued(self):
        self.b.submit("t", "p", repo="demo")
        self.cut()
        save = mock.Mock(side_effect=flow.pack)
        self.go("worker", "y", save=save)
        self.assertEqual(save.call_args_list[0].args[1], self.realm.state / "jobs/1.1")
        prompt, files = self.seen[-1]
        self.assertIn("try1", files)
        self.assertIn("already holds the work of attempt 1", prompt)
        self.assertIn("cut off", prompt)
        self.assertIn("git fsck", prompt)

    def test_a_box_without_a_marker_is_never_packed(self):
        self.b.submit("t", "p", repo="demo")
        self.cut(marker="")
        save = mock.Mock(side_effect=flow.pack)
        self.go("worker", "y", save=save)
        self.assertNotIn(self.realm.state / "jobs/1.1", [c.args[1] for c in save.call_args_list])
        prompt, files = self.seen[-1]
        self.assertNotIn("try1", files)
        self.assertNotIn("already holds", prompt)

    def test_a_stale_marker_is_removed_before_the_box_is_filled(self):
        self.b.submit("t", "p")
        marker = self.marked(self.realm.state / "jobs/1.1", 1)
        self.go("worker", "x")
        self.assertFalse(marker.exists())

    def test_a_failed_pack_falls_back_to_an_older_attempt_and_then_to_a_fresh_start(self):
        self.failed_check()
        self.cut()
        self.go("worker", "y", save=mock.Mock(side_effect=OSError("disk")))
        self.assertIn("try1", self.seen[-1][1])
        self.assertNotIn("try2", self.seen[-1][1])
        self.assertNotIn("cut off", self.seen[-1][0])
        self.b.submit("t", "p", repo="demo")
        self.cut()
        self.go("worker", "y", save=mock.Mock(side_effect=OSError("disk")))
        self.assertEqual(self.seen[-1][1], {"a.txt", ".git"})

    def test_a_github_repo_still_needs_its_base_file(self):
        old, new = self.realm.state / "jobs/4.1", self.realm.state / "jobs/4.2"
        for box in (old, new):
            for part in ("work", "requests"):
                (box / part).mkdir(parents=True)
        (old / "work/f").write_text("1")
        self.marked(old, 0)
        realm, save = mock.Mock(state=self.realm.state, github={"demo": {}}), mock.Mock(side_effect=flow.pack)
        job = {"id": 4, "attempt": 2, "repo": "demo"}
        self.assertEqual(runner.resume(realm, job, new, new / "work", save), 0)
        save.assert_not_called()
        change.beside(old, "base").write_text("abc")
        self.assertEqual(runner.resume(realm, job, new, new / "work", save), 1)
        self.assertEqual((new / "work/f").read_text(), "1")

    def test_a_link_in_place_of_the_box_is_not_packed(self):
        real, link = self.tmp / "real", self.realm.state / "jobs/5.1"
        (real / "work").mkdir(parents=True)
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(real)
        self.marked(link, 0)
        save = mock.Mock(side_effect=flow.pack)
        self.assertFalse(runner.salvage(self.realm, link, save))
        save.assert_not_called()

    def test_only_the_process_with_the_matching_path_is_stopped(self):
        box = self.realm.state / "jobs/1.1"
        mine, other = self.child("1.1"), self.child("1.11")
        marker = self.marked(box, mine.pid)
        runner.stop_run(marker, box)
        self.assertEqual(mine.wait(10), -15)
        self.marked(box, other.pid)  # the marker of 1.1 names a process that belongs to 1.11
        runner.stop_run(marker, box)
        self.assertIsNone(other.poll())
        runner.stop_run(marker, self.realm.state / "jobs/1.11")
        self.assertEqual(other.wait(10), -15)

    def test_a_run_that_ignores_sigterm_is_killed(self):
        box = self.realm.state / "jobs/1.1"
        stubborn = self.child("1.1", "ignore")
        marker = self.marked(box, stubborn.pid)
        with mock.patch.object(runner, "STOP_WAIT", 0.3):
            runner.stop_run(marker, box)
        self.assertEqual(stubborn.wait(10), -9)

    def test_a_bad_marker_stops_nothing_and_does_not_crash(self):
        box = self.realm.state / "jobs/1.1"
        for text in ("", "abc", "-5", "0", "1", "99999999999999999999", "\x00"):
            marker = self.marked(box, text)
            with mock.patch.object(runner.os, "killpg") as kill:
                runner.stop_run(marker, box)
            kill.assert_not_called()


class FinishTest(flow.FlowTest):
    def setUp(self):
        super().setUp()
        for name, value in (("FINISH_PAUSE", 0.001), ("FINISH_FOR", 0.2)):
            patch = mock.patch.object(runner, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.job = {"id": 1, "lease": "l"}

    def flaky(self, fails, calls):
        def ask(op, **args):
            calls.append(op)
            if len(calls) <= fails:
                raise ConnectionRefusedError("restarting")
            return "done"
        return ask

    def test_finish_succeeds_after_some_errors(self):
        calls = []
        self.assertEqual(runner.finish(self.flaky(3, calls), self.job, {"ok": True}), "done")
        self.assertEqual(calls, ["finish"] * 4)

    def test_finish_stops_after_the_limit(self):
        calls = []
        with self.assertRaises(OSError):
            runner.finish(self.flaky(10 ** 9, calls), self.job, {})
        self.assertGreater(len(calls), 1)

    def test_a_refused_second_finish_is_not_retried(self):
        ask = mock.Mock(side_effect=broker.Refused("applied already"))
        with self.assertRaises(broker.Refused):
            runner.finish(ask, self.job, {})
        self.assertEqual(ask.call_count, 1)

    def test_step_keeps_a_complete_result_through_a_restart(self):
        self.b.submit("t", "p")
        fails = [2]

        def ask(op, **args):
            if op == "finish" and fails[0]:
                fails[0] -= 1
                raise ConnectionResetError("restarting")
            return self.ask(op, **args)
        run = mock.Mock(return_value=(True, "done", 0.1, ""))
        runner.step(self.realm, "w1", "worker", ask, "", wait=0, run=run, save=flow.pack)
        self.assertEqual(fails, [0])
        self.assertNotEqual(self.b.job(1)["state"], "running")


if __name__ == "__main__":
    unittest.main()
