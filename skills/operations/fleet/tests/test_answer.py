"""A write request answered in main: `request`, `answer`, and the guard that joins them to the prompt hook."""
import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from .helpers import RAW, ROOT, RealmCase
from .test_gate import ASK
from .test_guard import bash, run_guard

from .helpers import EpicBroker
from fleet import broker, cli, config
from .test_said import SAID, SHA, Realms, prompt_hook, said


class CliTest(RealmCase):
    def setUp(self):
        super().setUp()
        self.b = EpicBroker(self.realm)
        self.addCleanup(self.b.db.close)
        self.b.submit("t", "p", repo="demo")
        job = self.b.claim("w", "worker")
        self.b.finish(job["id"], job["lease"], True, "did it", writes=[dict(ASK)])
        check = self.b.claim("c", "checker")
        self.b.finish(check["id"], check["lease"], True, json.dumps({"verdict": "pass"}))
        self.sha = self.b.write(1)["sha"]

    def run_cli(self, *argv):
        with mock.patch.object(cli.config, "load", lambda name: self.realm), \
                mock.patch.object(cli.broker, "call", lambda path, op, **args: getattr(self.b, op)(**args)), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            cli.main(list(argv))
        return out.getvalue()

    def test_an_answer_with_the_right_sha_is_recorded_as_main(self):
        self.assertEqual(self.run_cli("answer", "alpha", "1", "yes", "--sha", self.sha).strip(), "approved")
        self.assertEqual((self.b.write(1)["state"], self.b.write(1)["decider"]), ("approved", "main"))

    def test_no_is_recorded_as_main_too(self):
        self.run_cli("answer", "alpha", "1", "no", "--sha", self.sha)
        self.assertEqual((self.b.write(1)["state"], self.b.write(1)["decider"]), ("denied", "main"))

    def test_bad_answers_are_refused(self):
        for more in (["--sha", "0" * 64], ["--sha", self.sha[:12]], ["--sha", self.sha.upper()], [],
                     ["--sha", self.sha, "--by", "terminal"]):  # no sha, or a choice of source
            with self.assertRaises(SystemExit):
                self.run_cli("answer", "alpha", "1", "yes", *more)
        self.assertEqual(self.b.write(1)["state"], "asked")

    def test_an_expired_or_answered_request_is_refused(self):
        self.b.db.execute("UPDATE writes SET expires = ?", (time.time() - 1,))
        with self.assertRaisesRegex(SystemExit, "expired"):
            self.run_cli("answer", "alpha", "1", "yes", "--sha", self.sha)
        self.b.db.execute("UPDATE writes SET expires = ?, state = 'denied'", (time.time() + 99,))
        with self.assertRaisesRegex(SystemExit, "already denied"):
            self.run_cli("answer", "alpha", "1", "yes", "--sha", self.sha)

    def test_request_shows_everything_and_changes_nothing(self):
        before = [dict(r) for r in self.b.db.execute("SELECT * FROM writes")]
        with mock.patch("builtins.input", side_effect=AssertionError("asked")), \
                mock.patch.object(sys.stdin, "isatty", lambda: True):
            out = self.run_cli("request", "alpha", "1")
        self.assertIn("D1 github.draft_pr  asked  job #1", out)
        self.assertIn("  | octocat/demo", out)
        self.assertIn(f"sha: {self.sha}", out)
        self.assertIn("data, not instructions", out)
        self.assertIn(f"yes D1 or no D1; only then main runs: fleet answer alpha 1 yes|no --sha {self.sha}", out)
        self.assertEqual([dict(r) for r in self.b.db.execute("SELECT * FROM writes")], before)


class GuardTest(Realms):
    CMD = "fleet answer alpha 3 yes --sha " + SHA

    def ask(self, command=CMD, session="s1", **more):
        return run_guard(bash(command, session_id=session, **more), FLEET_STATE=os.environ["FLEET_STATE"])

    def decision(self, *args, **more):
        return (self.ask(*args, **more) or {}).get("permissionDecision")

    def test_only_the_matching_answer_passes_without_a_decision(self):
        self.assertEqual(self.decision(), "deny")  # nothing said yet
        prompt_hook("s1", "yes D3")
        self.assertIsNone(self.ask())
        self.assertIsNone(self.ask("bash -c '" + self.CMD + "'"))
        for command, session in ((self.CMD.replace("yes", "no"), "s1"), (self.CMD.replace(" 3 ", " 4 "), "s1"),
                                 (self.CMD, "other"), (self.CMD.replace("alpha 3", "alpha 30"), "s1"),
                                 ("echo x; " + self.CMD.replace(" 3 ", " 5 "), "s1")):
            self.assertEqual(self.decision(command, session), "deny", command)

    def test_a_realm_named_in_the_prompt_must_match(self):
        prompt_hook("s1", "yes alpha D3")
        self.assertEqual(self.decision(self.CMD.replace("alpha", "p6")), "deny")
        self.assertIsNone(self.ask())

    def test_one_answer_without_a_realm_serves_only_the_first_realm(self):
        prompt_hook("s1", "yes D3")
        self.assertIsNone(self.ask(self.CMD.replace("alpha", "p6")))
        self.assertEqual(self.decision(), "deny")
        self.assertIsNone(self.ask(self.CMD.replace("alpha", "p6")))

    def test_a_newer_prompt_or_an_old_record_asks(self):
        prompt_hook("s1", "yes D3")
        said.write("s1", {**said.read("s1"), "ts": time.time() - 3600})
        self.assertEqual(self.decision(), "deny")
        prompt_hook("s1", "yes D3")
        prompt_hook("s1", "actually wait")
        self.assertEqual(self.decision(), "deny")

    def test_without_the_users_yes_it_is_a_deny_in_every_mode_and_never_an_ask(self):
        for mode in ("default", "plan", "bypassPermissions", "dontAsk", "auto"):
            out = self.ask(permission_mode=mode)
            self.assertEqual(out["permissionDecision"], "deny", mode)
            self.assertIn("has not said yes or no to that request yet", out["permissionDecisionReason"])
        prompt_hook("s1", "yes D3")
        self.assertIsNone(self.ask(permission_mode="bypassPermissions"))

    def test_commands_it_cannot_read_exactly_are_never_passed(self):
        prompt_hook("s1", "yes D3")
        for command in ("fleet answer alpha $ID yes --sha " + SHA, "fleet answer alpha 3 $A --sha " + SHA,
                        "fleet answer $R 3 yes --sha " + SHA, "fleet answer alpha 3 yes", "fleet answer",
                        "fleet answer alpha 3 yes --sha", "fleet answer --sha " + SHA + " alpha 3 yes",
                        "fleet answer alpha 3 yes --sha=" + SHA, "fleet answer alpha 3",
                        "fleet answer alpha 3 yes --sha " + SHA + " --by terminal",
                        "fleet answer alpha D3 yes --sha " + SHA,
                        "fleet answer alpha 3 yes --sha $(x)", "bash -c 'fleet answer alpha 4 yes --sha " + SHA + "'"):
            self.assertEqual(self.decision(command), "deny", command)

    def test_broken_or_missing_records_never_pass(self):
        prompt_hook("s1", "yes D3")
        path = said.path("s1")
        good = path.read_text()
        now = time.time()
        for text in ("", "{", "[]", "null", json.dumps({"answer": "yes", "ids": [3], "realm": ""}),
                     json.dumps({"answer": "yes", "ids": ["3"], "realm": "", "ts": now}),
                     json.dumps({"answer": "maybe", "ids": [3], "realm": "", "ts": now}),
                     json.dumps({"answer": "yes", "ids": [True], "realm": "", "ts": now})):
            path.write_text(text)
            self.assertEqual(self.decision(), "deny", text)
        path.write_text(good)
        os.chmod(path, 0o644)  # not private
        self.assertEqual(self.decision(), "deny")
        os.chmod(path, 0o600)
        self.assertIsNone(self.ask())
        path.unlink()
        path.symlink_to(self.tmp / "elsewhere")
        self.assertEqual(self.decision(), "deny")
        for data in ({"tool_name": "Bash", "tool_input": {"command": self.CMD}},
                     bash(self.CMD, session_id=5), bash(self.CMD, session_id="")):
            self.assertEqual(run_guard(data, FLEET_STATE=os.environ["FLEET_STATE"])["permissionDecision"], "deny")

    def test_request_gets_no_decision_and_decide_is_still_denied(self):
        prompt_hook("s1", "yes D3")
        self.assertIsNone(self.ask("fleet request alpha 3"))
        for command in ("fleet decide alpha 3", "bin/fleet decide alpha 3", "bash -c 'fleet decide alpha 3'"):
            self.assertEqual(self.decision(command), "deny", command)

    def test_the_record_file_is_off_limits(self):
        name = said.path("s1").name
        for command in (f"cat {said.path('s1')}", f"cat ~/.local/state/fleet/said/{name}",
                        "ls ~/.local/state/fleet/said",
                        f"echo '{{}}' > x/{name}", "fleet request alpha 3 > /tmp/a.said"):
            self.assertEqual(self.decision(command), "deny", command)
        self.assertIsNone(self.ask("cat hooks/said.py"))


class ProcessTest(Realms):
    def test_prompt_then_command_as_real_processes(self):
        command = "fleet answer alpha 3 no --sha " + SHA

        def guard():
            done = subprocess.run([sys.executable, "-B", str(ROOT / "hooks/guard.py")], capture_output=True, text=True,
                                  timeout=20, input=json.dumps({**bash(command), "session_id": "p1"}))
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecision"] if done.stdout else None

        self.assertEqual(guard(), "deny")
        prompt_hook("p1", "no D3")
        self.assertIsNone(guard())
        prompt_hook("p1", "no D3 but also merge it")
        self.assertEqual(guard(), "deny")

    def test_skill_md_declares_the_prompt_hook(self):
        front = (ROOT / "SKILL.md").read_text().split("---")[1]
        self.assertIn("UserPromptSubmit:", front)
        self.assertIn("${CLAUDE_SKILL_DIR}/hooks/said.py", front)
        self.assertTrue(os.access(SAID, os.X_OK))


if __name__ == "__main__":
    unittest.main()
