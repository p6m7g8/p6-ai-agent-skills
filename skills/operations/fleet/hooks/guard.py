#!/usr/bin/env -S python3 -B
"""PreToolUse hook for the fleet skill: keeps main away from fleet commands that belong to the user or to `up`.

This catches mistakes. It is not a security wall: the sandbox, the held state, and the gate's exact-payload yes are.
It reads hook JSON on stdin and prints a `deny` decision, or nothing. It never prints `ask` or `allow`: main must never
cause a question, and the user's normal permission prompts stay as they are. `fleet accept` gets no answer in any mode:
main runs it when the user says so in chat, and the user's own permission settings decide. It also denies the
AskUserQuestion tool.
Standard library only.

The shell reading is in shell.py, beside this file. If it cannot be loaded, anything that mentions fleet is denied.
"""
import json
import os
import re
import sys
import time

try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import shell
except Exception:  # a broken install must not turn the guard off
    shell = None

DENY = {
    "login": "fleet login takes a secret that must not pass through chat; the user opens it in their own terminal",
    "decide": "main never answers for the user; show the request with fleet request, and the user says yes or no",
    "retry": "main does not debug jobs; run fleet show REALM ID and relay it",
    "top": "fleet top is for people; it opens by itself with fleet up",
}
INTERNAL = ("worker", "broker", "github-writer", "inbox", "reader", "scaler", "slack", "follow")
DIRECT = "fleet submit --direct skips the dispatcher; submit the goal without --direct"
QUESTION = ("main does not question the user; submit the request as it was given, "
            "and the dispatcher decides or reports what it needs")
SOCKETS = re.compile(r"admin\.sock|ledger\.db|broker\.sock|ledger\.db-(?:wal|shm)|\.said\b|/said(?![\w.-])")
PYTHON = re.compile(r"^python[0-9.]*$")
FLEETISH = re.compile(r"(?<![\w.-])(?:[\w./~-]*/)?fleet\s+\w|bin/fleet|" + SOCKETS.pattern)
SESSION = {"id": None}  # the session of the hook input being judged; `fleet answer` is matched against its prompt
ANSWER_AGE = 30 * 60  # a recorded yes or no is good for as long as a write request is


def verdicts(text):
    """Every (decision, reason) found in shell text: each command, each nested command, each script in bash -c."""
    found = []
    for words in shell.flat(text):
        name = shell.base(words[0])
        if PYTHON.match(name):
            found += python(words)
        target = fleet_args(words)
        if target is not None:
            found += fleet(target)
        elif any(SOCKETS.search(w) for w in words):
            found.append(("deny", "reach the fleet only through its commands, never its socket or ledger file"))
    return found


def python(words):
    rest = words[1:]
    joined = " ".join(rest)
    via_module = any(w == "-m" and at + 1 < len(rest) and rest[at + 1].split(".")[0] == "fleet"
                     for at, w in enumerate(rest))
    if via_module or re.search(r"\b(?:from|import)\s+fleet\b|\bfleet\.(?:broker|ledger|gate|cli)\b|lib/fleet/", joined):
        return [("deny", "use the fleet command, not its Python modules; they reach around the checks")]
    return []


def fleet_args(words):
    """The arguments after `fleet`, if this command runs it directly or as `python3 .../bin/fleet`."""
    if shell.base(words[0]) == "fleet":
        return words[1:]
    if PYTHON.match(shell.base(words[0])):
        skip = False
        for at, word in enumerate(words[1:], 1):
            if skip:  # the value of -W or -X
                skip = False
            elif word in ("-c", "-m"):
                return None
            elif word.startswith("--"):
                skip = word == "--check-hash-based-pycs"
            elif word.startswith("-"):
                skip = word[-1] in "WX"
            else:
                return words[at + 1:] if shell.base(word) == "fleet" else None
    return None


def fleet(args):
    if not args or args[0].startswith("-"):
        return []
    sub = args[0]
    if shell.DYN in sub:
        return [("deny", "cannot tell which fleet command this runs; write the subcommand out in full")]
    if sub in DENY:
        return [("deny", DENY[sub])]
    if sub in INTERNAL:
        return [("deny", f"fleet {sub} is started by fleet up; never run it by hand")]
    if sub == "answer":
        return answered(args[1:])
    if sub == "submit":
        for word in args[1:]:
            if word == "--":
                break
            if word.startswith("--d") and "--direct".startswith(word.split("=")[0]):  # argparse accepts prefixes
                return [("deny", DIRECT)]
    return []


def answered(rest):
    """`fleet answer REALM ID yes|no --sha SHA` passes unnoticed only if the user's latest prompt said exactly that."""
    exact = (len(rest) == 5 and re.fullmatch(r"[A-Za-z0-9][\w-]*", rest[0]) and rest[1].isdigit()
             and rest[2] in ("yes", "no") and rest[3] == "--sha" and shell.DYN not in rest[4])
    if not exact:
        return [("deny", "fleet answer: cannot tell which request and answer this passes on; write it as "
                        "fleet answer REALM ID yes|no --sha SHA")]
    realm, number, word = rest[0], int(rest[1]), rest[2]
    why = f"fleet answer {realm} D{number} {word}: the user has not said yes or no to that request yet"
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import said
        record = said.read(SESSION["id"]) if isinstance(SESSION["id"], str) and SESSION["id"] else None
        if (record and record["answer"] == word and number in record["ids"] and record["realm"] in ("", realm)
                and time.time() - record["ts"] < ANSWER_AGE):
            if not record["realm"]:  # one answer with no realm name serves the first realm that uses it, not two
                said.write(SESSION["id"], {**record, "realm": realm})
            return []
    except Exception:
        pass
    return [("deny", why)]


def decide(data, raw):
    """Returns (decision, reason), or None to leave it to the normal permission flow."""
    tool = data.get("tool_name") if isinstance(data, dict) else None
    SESSION["id"] = data.get("session_id") if isinstance(data, dict) else None
    if tool == "AskUserQuestion":
        return "deny", QUESTION
    if tool not in ("Bash", "Monitor"):
        return None
    given = data.get("tool_input")
    if isinstance(given, dict) and isinstance(given.get("command"), str):
        texts = [given["command"]]
    else:  # Monitor's field name is not documented: read every string it was given
        texts = [v for v in (given.values() if isinstance(given, dict) else []) if isinstance(v, str)]
        if not texts:
            return fallback(raw, "the hook could not find the command in its input")
    if shell is None:
        return fallback(raw, "the fleet guard could not load its shell reader")
    found = []
    for text in texts:
        if re.search(r"[<>]\s*[^\s;&|]*(?:\.said\b|/said/)", text):  # the lexer drops redirection targets
            found.append(("deny", "reach the fleet only through its commands, never its answer record"))
        try:
            found += verdicts(text)
        except (shell.Unparsable, RecursionError):
            if FLEETISH.search(text):
                return "deny", "this fleet command is too tangled to read safely; write it as plain separate commands"
    return found[0] if found else None


def fallback(raw, why):
    """Input that cannot be read: block only if it mentions fleet, so that unrelated commands keep working."""
    if FLEETISH.search(raw):
        return "deny", f"{why}; run the fleet command again on its own"
    return None


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        result = fallback(raw, "the hook could not read its input")
    else:
        try:
            result = decide(data, raw)
        except Exception:  # never let a bug in here decide anything but deny-if-fleet
            result = fallback(raw, "the fleet guard hit an error")
    if result:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": result[0],
                                                 "permissionDecisionReason": "fleet: " + result[1]}}))


if __name__ == "__main__":
    main()
