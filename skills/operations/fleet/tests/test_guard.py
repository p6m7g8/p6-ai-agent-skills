import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from .helpers import ROOT

GUARD = ROOT / "hooks/guard.py"

DENIED = [
    "fleet login p6", "bin/fleet login p6 github", "/opt/x/skills/operations/fleet/bin/fleet decide p6 3",
    "python3 bin/fleet decide p6 3", "python3 -B /a/b/bin/fleet retry p6 4", "fleet top p6",
    "FLEET_STATE=/x fleet login p6", "env A=1 fleet login p6", "env -i fleet login p6", "command fleet decide p6 1",
    "exec fleet top p6", "nohup fleet retry p6 2 &", "bash -c 'fleet login p6'", "sh -lc \"bin/fleet decide p6 1\"",
    "cd x; fleet login p6", "true && fleet login p6", "false || fleet login p6", "echo hi | fleet retry p6 1",
    "sleep 1 & fleet login p6", "echo a\nfleet decide p6 1", "(fleet login p6)", "echo $(fleet login p6)",
    "echo `fleet login p6`", "x=$(fleet top p6)", "echo \"$(fleet login p6)\"", "{ fleet login p6; }",
    "if true; then fleet retry p6 1; fi", "eval 'fleet login p6'", "bash -c \"bash -c 'fleet login p6'\"",
    "fleet worker p6 w1 worker", "fleet broker p6", "fleet github-writer p6", "fleet inbox p6", "fleet reader p6",
    "fleet scaler p6", "fleet slack p6", "cat ~/.local/state/fleet/p6/admin.sock",
    "sqlite3 ~/.local/state/fleet/p6/ledger.db .dump",
    "nc -U /x/p6/admin.sock", "python3 -c 'from fleet import broker'",
    "python3 -c \"import sys; sys.path.insert(0,'lib'); import fleet.ledger\"", "python3 -m fleet.cli login p6",
    "fleet $SUB p6", "fleet $(echo login) p6", "find . -exec fleet login p6 \\;", "xargs fleet login",
    "time fleet login p6", "FOO=1 BAR=2 bin/fleet decide p6 1", "fleet login p6 >/dev/null 2>&1",
    "fleet login p6 <<EOF\nyes\nEOF", "echo ok # fine\nfleet login p6", "echo 'it''s'; fleet top p6",
    "fleet 'lo'gin p6", "fleet \"dec\"ide p6 1",
    "bash -o posix -c 'fleet login p6'", "bash -eo pipefail -c 'fleet login p6'", "bash -co posix 'fleet login p6'",
    "bash -c -x 'fleet login p6'", "bash +o history -c 'fleet decide p6 1'", "sh -O extglob -c 'fleet retry p6 1'",
    "python3 -X dev bin/fleet login p6", "python3 -W ignore bin/fleet decide p6 3",
    "python3 -BW error bin/fleet top p6",
    "echo login | xargs fleet", "echo login | xargs -n 1 fleet", "echo login | xargs -I{} fleet {} p6",
    "echo login | xargs -I X bin/fleet X p6",
    "fleet {login,p6}", "fleet lo{gin,x} p6", "fleet {1..2} p6", "fleet {decide,} p6 1",  # brace expansion
    'fleet $"login" p6', 'fleet $"dec"ide p6 1', "bash -c 'fleet $\"login\" p6'",  # locale strings
    "function f { fleet login p6; }; f", "function f() { fleet login p6; }; f", "function f { fleet retry p6 1; }",
    "echo \"it's\"; fleet login p6", "cat <<EOF\n$(fleet login p6)\nEOF",
    "coproc fleet login p6", "coproc X { fleet login p6; }", "coproc { fleet login p6; }",  # coproc
    "{fleet,login} p6", "{fleet,} login p6", "/x/{fleet,y} login p6",  # brace expansion in the command word
    "echo p6 | xargs -a f fleet login", "xargs -a f fleet", "xargs --arg-file f fleet", "xargs --arg-file=f fleet",
    "fleet submit p6 'unclosed; fleet login p6",  # cannot be read, and plainly calls fleet
]
DIRECTS = [
    "fleet submit p6 t p --direct", "fleet submit --direct p6 t p",
    "fleet submit p6 t p --dir", "fleet submit p6 t p --direc", "fleet submit p6 t p --d",
    "fleet submit p6 t - --direct",
    "true; fleet submit p6 t p --direct", "bash -c 'fleet submit p6 t p --direct'",
    "echo $(fleet submit p6 t p --direct)",
]
# The user says yes to one held item, and main runs this. The hook gives no answer, in any mode.
ACCEPTED = [
    "fleet accept p6 5", "bin/fleet accept p6 5 'do it'", "python3 bin/fleet accept p6 1", "true; fleet accept p6 5",
    "bash -c 'fleet accept p6 5'", "bash -c \"bash -c 'fleet accept p6 5'\"", "env A=1 fleet accept p6 5 'go'",
    "eval 'fleet accept p6 1'", "fleet accept p6 5 'use the second plan' 2>&1 | tail -3",
    "fleet show p6 5 && fleet accept p6 5",
]
MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto", "somethingNew")
UNTOUCHED = [
    "fleet init p6", "fleet up p6 --workers 2", "fleet down p6", "fleet submit p6 title goal", "fleet status p6",
    "fleet show p6 4", "fleet get p6 4 out", "fleet cancel p6 4", "fleet prune p6 --days 30", "fleet wait p6",
    "bin/fleet wait p6", "ls -la", "git status", "python3 -B -m unittest discover -s . -t .", "echo hello",
    "fleet submit p6 \"Fix login\" \"fleet login fails; fleet decide too\"",
    "fleet submit p6 'Fix' 'use --direct and fleet retry' --repo app",
    "fleet submit p6 title - <<'EOF'\nfleet login p6\nfleet decide 3\nadmin.sock ledger.db\nEOF",
    "fleet submit p6 title - <<-'EOF'\n\tfleet login p6\n\tEOF",
    "grep -r 'fleet login' .", "git commit -m 'fleet decide ...'", "git commit -m \"fleet retry and fleet top\"",
    "echo fleet login", "cat skills/operations/fleet/SKILL.md", "cd skills/operations/fleet && ls",
    "fleet submit p6 t p --plan", "fleet submit p6 t p --research", "fleet submit p6 t p --repo app --epic search",
    "fleet submit p6 t p -- --direct", "ls | grep fleet", "python3 script.py fleet login", "command -v fleet",
    "fleet --help", "fleet", "", "   ", "# fleet login p6", "echo done # fleet login p6",
    "bash -o posix -c 'echo hi'", "python3 -X dev script.py fleet login", "echo a | xargs echo",
    "xargs fleet status p6", "coproc cat", "echo hi | bash", "fleet status", "xargs -a f echo",
    "echo {a,b} {1..3}", "ls x/{a,b}.txt", "fleet status {p6,x}", "echo '{login,p6}' \\{a,b\\}",
    "function f { echo hi; }; f", 'echo $"hello"',
    "fleet submit p6 t p 2>&1 | tail -3", "for f in a b; do echo $f; done", "echo $((1+2))", "echo \"it's\" 'a\"b'",
]


def run_guard(payload, raw=None, **env):
    text = raw if raw is not None else json.dumps(payload)
    done = subprocess.run([sys.executable, "-B", str(GUARD)], input=text, capture_output=True, text=True, timeout=20,
                          env={**os.environ, **env})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None


def bash(command, **more):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, **more}


class GuardTest(unittest.TestCase):
    def test_denied_commands(self):
        for command in DENIED:
            out = run_guard(bash(command))
            self.assertIsNotNone(out, command)
            self.assertEqual(out["permissionDecision"], "deny", command)
            self.assertEqual(out["hookEventName"], "PreToolUse")
            reason = out["permissionDecisionReason"]
            self.assertTrue(reason and "\n" not in reason, command)

    def test_direct_is_denied_with_the_way_to_submit_instead(self):
        for command in DIRECTS:
            out = run_guard(bash(command))
            self.assertIsNotNone(out, command)
            self.assertEqual(out["permissionDecision"], "deny", command)
            self.assertIn("without --direct", out["permissionDecisionReason"])

    def test_the_rest_is_left_to_the_normal_prompts(self):
        for command in UNTOUCHED:
            self.assertIsNone(run_guard(bash(command)), command)

    def test_it_never_allows(self):
        for command in DENIED + DIRECTS + ACCEPTED + UNTOUCHED:
            out = run_guard(bash(command))
            self.assertNotEqual((out or {}).get("permissionDecision"), "allow", command)

    def test_direct_and_login_in_one_chain_are_denied(self):
        self.assertEqual(run_guard(bash("fleet submit p6 t p --direct; fleet login p6"))["permissionDecision"], "deny")

    def test_accept_gets_no_answer_in_any_mode(self):
        for mode in MODES:
            for command in ACCEPTED:
                self.assertIsNone(run_guard(bash(command, permission_mode=mode)), f"{mode}: {command}")
        self.assertIsNone(run_guard(bash("fleet accept p6 1")))  # no mode given

    def test_accept_with_a_denied_command_is_denied(self):
        for mode in MODES:
            for command in ("fleet accept p6 1; fleet login p6", "fleet login p6 && fleet accept p6 1",
                            "bash -c 'fleet accept p6 1; fleet decide p6 2'", "fleet accept p6 1 | fleet retry p6 1"):
                out = run_guard(bash(command, permission_mode=mode))
                self.assertEqual(out["permissionDecision"], "deny", f"{mode}: {command}")

    def test_decide_and_the_rest_are_denied_in_every_mode(self):
        for mode in MODES:
            for command in ("fleet decide p6 3", "bash -c 'bin/fleet decide p6 3'", "fleet login p6",
                            "fleet retry p6 1", "fleet top p6", "fleet broker p6", "cat x/admin.sock",
                            "python3 -m fleet.cli decide p6 1"):
                out = run_guard(bash(command, permission_mode=mode))
                self.assertEqual(out["permissionDecision"], "deny", f"{mode}: {command}")

    def test_each_reason_says_what_to_do(self):
        for command, word in (("fleet login p6", "user"), ("fleet decide p6 1", "request"),
                              ("fleet retry p6 1", "show"), ("fleet top p6", "people"),
                              ("fleet worker p6 a worker", "fleet up"),
                              ("cat admin.sock", "commands")):
            self.assertIn(word, run_guard(bash(command))["permissionDecisionReason"], command)

    def test_direct_is_denied_in_every_mode(self):
        for mode in MODES:
            out = run_guard(bash("fleet submit p6 t p --direct", permission_mode=mode))
            self.assertEqual(out["permissionDecision"], "deny", mode)

    def test_it_never_asks_and_never_allows_and_denies_the_question_tool(self):
        for command in DENIED + DIRECTS + ACCEPTED + UNTOUCHED:
            self.assertNotIn((run_guard(bash(command)) or {}).get("permissionDecision"), ("ask", "allow"), command)
        out = run_guard({"tool_name": "AskUserQuestion", "tool_input": {"questions": []}})
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("does not question the user", out["permissionDecisionReason"])

    def test_monitor_is_covered_whatever_its_field_is_called(self):
        for field in ("command", "script", "cmd"):
            out = run_guard({"tool_name": "Monitor", "tool_input": {field: "tail -f x; fleet login p6"}})
            self.assertEqual(out["permissionDecision"], "deny", field)
        self.assertIsNone(run_guard({"tool_name": "Monitor", "tool_input": {"command": "tail -f x"}}))

    def test_other_tools_are_left_alone(self):
        self.assertIsNone(run_guard({"tool_name": "Write", "tool_input": {"content": "fleet login p6"}}))

    def test_unreadable_input_blocks_only_what_mentions_fleet(self):
        self.assertIsNone(run_guard(None, raw="not json at all"))
        self.assertIsNone(run_guard(None, raw=""))
        self.assertIsNone(run_guard(None, raw="[1, 2"))
        self.assertEqual(run_guard(None, raw="{broken fleet login p6")["permissionDecision"], "deny")
        self.assertEqual(run_guard(None, raw="{broken bin/fleet x")["permissionDecision"], "deny")
        self.assertEqual(run_guard({"tool_name": "Bash", "tool_input": {}}), None)
        self.assertEqual(run_guard({"tool_name": "Bash", "tool_input": "fleet login p6"})["permissionDecision"], "deny")
        for odd in ({"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": None}, [], 7, "fleet login p6"):
            out = run_guard(odd)
            self.assertIn((out or {}).get("permissionDecision"), (None, "deny"), odd)

    def test_input_without_a_command_that_mentions_fleet_is_denied(self):
        out = run_guard({"tool_name": "Bash", "tool_input": {"cmd": 5}, "x": "fleet login p6"})
        self.assertEqual(out["permissionDecision"], "deny")

    def test_a_huge_or_nested_command_does_not_hang(self):
        self.assertIsNone(run_guard(bash("echo " + "a" * 200_000)))
        out = run_guard(bash("echo " + "$(" * 50 + "fleet login p6" + ")" * 50))
        self.assertEqual(out["permissionDecision"], "deny")


class InstallTest(unittest.TestCase):
    def test_a_guard_that_cannot_load_its_reader_denies_what_mentions_fleet(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            shutil.copy(GUARD, tmp)  # without shell.py beside it
            for command, want in (("fleet login p6", "deny"), ("fleet accept p6 1", "deny"), ("ls -la", None)):
                done = subprocess.run([sys.executable, "-B", str(Path(tmp) / "guard.py")],
                                      input=json.dumps(bash(command)), capture_output=True, text=True, timeout=20,
                                      cwd="/")
                self.assertEqual(done.returncode, 0, done.stderr)
                out = json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else None
                self.assertEqual((out or {}).get("permissionDecision"), want, command)

    def test_it_works_from_any_folder(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            done = subprocess.run([sys.executable, "-B", str(GUARD)], input=json.dumps(bash("fleet login p6")),
                                  capture_output=True, text=True, timeout=20, cwd=tmp)
            self.assertIn('"deny"', done.stdout)


class FrontmatterTest(unittest.TestCase):
    def test_skill_md_points_at_an_executable_script(self):
        text = (ROOT / "SKILL.md").read_text()
        front = text.split("---")[1]
        self.assertIn("PreToolUse:", front)
        self.assertRegex(front, r"matcher:.*Bash")
        self.assertRegex(front, r"matcher:.*Monitor")
        path = re.search(r'command:\s*"?[^\n]*?\$\{CLAUDE_SKILL_DIR\}/([\w./-]+)', front)
        self.assertTrue(path, front)
        script = ROOT / path.group(1)
        self.assertTrue(script.is_file(), script)
        self.assertTrue(os.access(script, os.X_OK), f"{script} is not executable")
        self.assertEqual(script, GUARD)

    def test_name_and_description_are_kept(self):
        front = (ROOT / "SKILL.md").read_text().split("---")[1]
        self.assertIn("name: fleet", front)
        self.assertIn("description: >-", front)
