import json
import os
import subprocess
from unittest import mock

from .helpers import RealmCase
from .test_scale import realm_with

from fleet import scale, update

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t.invalid", "GIT_COMMITTER_NAME": "t",
       "GIT_COMMITTER_EMAIL": "t@t.invalid", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def kid(done):
    return mock.Mock(**{"poll.return_value": 0 if done else None})


class ScalerStartsTest(RealmCase):
    def test_the_scaler_starts_it_only_when_on_and_not_too_often(self):
        mem, on = {"sha": "abc"}, realm_with(update=True)
        with mock.patch.object(update, "spawn", return_value=kid(True)) as spawn:
            scale.start_update(realm_with(), mem, 1000)
            self.assertEqual(spawn.call_count, 0)
            scale.start_update(on, mem, 1000)
            scale.start_update(on, mem, 1000 + scale.UPDATE_EVERY - 1)
            self.assertEqual(spawn.call_count, 1)
            spawn.assert_called_with(on, "abc")
            scale.start_update(on, mem, 1000 + scale.UPDATE_EVERY)
            self.assertEqual(spawn.call_count, 2)

    def test_a_running_updater_is_not_started_twice_and_a_failed_start_goes_on(self):
        on, mem = realm_with(update=True), {"sha": "", "updater": kid(False)}
        with mock.patch.object(update, "spawn", return_value=None) as spawn:
            scale.start_update(on, mem, 1000)
            mem["updater"] = None
            scale.start_update(on, mem, 1000)
            self.assertEqual(spawn.call_count, 1)
        self.assertIsNone(update.spawn(on, "abc"))  # no state folder, so no log: nothing raised


class UpdateTest(RealmCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, ENV)
        patch.start()
        self.addCleanup(patch.stop)
        self.log, self.down = self.tmp / "log", self.tmp / "down"
        self.realm.state.mkdir(parents=True)
        (self.tmp / "c").mkdir()
        self.origin, self.co, self.said = self.tmp / "o", self.tmp / "k", []
        self.git(self.tmp, "init", "-q", "-b", "main", "o")
        self.publish(restart="ok", note="one")
        self.git(self.tmp, "clone", "-q", "o", "k")
        self.git(self.co, "config", "commit.gpgsign", "false")
        self.old = self.head(self.co)
        self.up = True
        patcher = mock.patch("fleet.cli.running", side_effect=lambda realm: self.up and not self.down.exists())
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, where, *args):
        return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True).stdout

    def head(self, where):
        return self.git(where, "rev-parse", "HEAD").strip()

    def publish(self, restart=None, note="", works=True):
        """A new commit on origin with a fake bin/fleet."""
        body = [] if works else ["raise SystemExit(3)"]
        body += ["import sys, pathlib", "a = sys.argv[1:]", f"# {note}",
                 f"if a[0] == 'restart' and {restart!r} is None: sys.exit(2)",
                 "if a[0] == 'restart' and '--help' not in a:",
                 f"    open({str(self.log)!r}, 'a').write('restart ' + a[1] + chr(10))",
                 f"    pathlib.Path({str(self.down)!r}).{'unlink(missing_ok=True)' if restart == 'ok' else 'touch()'}",
                 f"    sys.exit({0 if restart == 'ok' else 1})"]
        (self.origin / "bin").mkdir(exist_ok=True)
        (self.origin / "bin/fleet").write_text("\n".join(body) + "\n")
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "-c", "commit.gpgsign=false", "commit", "-q", "-m", note or "x")
        return self.head(self.origin)

    def go(self, running=None):
        update.update(self.realm, running, code=self.co, say=self.said.append)

    def ran(self):
        return self.log.read_text().split() if self.log.exists() else []

    def test_a_fast_forward_with_the_fleet_down_starts_nothing(self):
        new, self.up = self.publish(restart="ok", note="two"), False
        self.go()
        self.assertEqual((self.head(self.co), self.ran()), (new, []))

    def test_a_fleet_that_is_up_is_restarted_after_the_move(self):
        new = self.publish(restart="ok", note="two")
        self.go()
        self.assertEqual((self.head(self.co), self.ran()), (new, ["restart", "alpha"]))
        self.assertEqual(self.git(self.co, "worktree", "list").count("\n"), 1)  # the trial folder is gone

    def test_a_fleet_that_is_up_is_not_moved_to_code_without_restart(self):
        self.publish(restart=None, note="two")
        with self.assertRaisesRegex(update.Stop, "fleet down"):
            self.go()
        self.assertEqual((self.head(self.co), self.ran()), (self.old, []))

    def test_dirty_other_branch_and_local_commits_are_refused(self):
        self.publish(restart="ok", note="two")
        (self.co / "bin/fleet").write_text("changed\n")
        with self.assertRaisesRegex(update.Stop, "changes"):
            self.go()
        self.git(self.co, "checkout", "-q", ".")
        self.git(self.co, "checkout", "-q", "-b", "side")
        with self.assertRaisesRegex(update.Stop, "not the branch"):
            self.go()
        self.git(self.co, "checkout", "-q", "main")
        self.git(self.co, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "mine")
        mine = self.head(self.co)
        with self.assertRaisesRegex(update.Stop, "lacks"):
            self.go()
        self.assertEqual((self.head(self.co), self.ran()), (mine, []))

    def test_new_code_that_does_not_start_is_not_used(self):
        self.publish(restart="ok", note="two", works=False)
        with self.assertRaisesRegex(update.Stop, "does not start"):
            self.go()
        self.assertEqual(self.head(self.co), self.old)

    def test_a_failed_restart_goes_back_and_the_same_commit_is_not_tried_again_by_itself(self):
        new = self.publish(restart="fail", note="two")
        with self.assertRaisesRegex(update.Stop, "failed"):
            self.go(running=self.old)
        self.assertEqual(self.head(self.co), self.old)
        self.assertEqual(self.ran(), ["restart", "alpha", "restart", "alpha"])  # the old code's restart came back up
        self.assertEqual(json.loads((self.realm.state / "update.json").read_text()), {"failed": new, "down": True})
        self.down.touch()  # the fleet went down because of it: not again by itself
        with self.assertRaisesRegex(update.Stop, "not tried again"):
            self.go(running=self.old)

    def test_an_older_running_commit_restarts_without_moving(self):
        new = self.publish(restart="ok", note="two")
        self.git(self.co, "pull", "-q")
        self.go(running=self.old)
        self.assertEqual((self.head(self.co), self.ran()), (new, ["restart", "alpha"]))
        self.go(running=new)
        self.assertIn("already", self.said[-1])

    def test_another_realm_that_is_up_without_update_blocks_the_move(self):
        self.publish(restart="ok", note="two")
        (self.tmp / "c/beta.json").write_text(json.dumps({"name": "beta"}))
        seen = mock.patch("fleet.cli.running", side_effect=lambda realm: realm.socket.parent.name == "beta")
        with seen, self.assertRaisesRegex(update.Stop, "beta is up"):
            self.go()
        self.assertEqual(self.head(self.co), self.old)
        (self.tmp / "c/beta.json").write_text(json.dumps({"name": "beta", "update": True}))
        with seen:  # beta updates itself, so it does not block; alpha is down, so only the move happens
            self.go()
        self.assertNotEqual(self.head(self.co), self.old)
