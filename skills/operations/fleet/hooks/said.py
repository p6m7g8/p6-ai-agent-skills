#!/usr/bin/env -S python3 -B
"""UserPromptSubmit hook for the fleet skill: notes when the user's latest prompt only answers a write request.

It keeps the parsed answer and ids, never the prompt text, in a private file for that session. Each new prompt
replaces the earlier one. The guard reads that file before it lets main run `fleet answer`. It prints nothing and never
blocks a prompt. Like the guard, it catches mistakes; it is not a wall. Standard library only.
"""
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

KEEP = 24 * 3600  # records older than this are removed
WORD = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}", re.ASCII)
ID = re.compile(r"d([0-9]{1,6})", re.ASCII)


def is_realm(word):
    """Only a word that names a realm here may sit in an answer; any other extra word makes it prose."""
    root = Path(os.environ.get("FLEET_CONFIG") or Path.home() / ".config/fleet")
    return bool(WORD.fullmatch(word)) and (root / f"{word}.json").is_file()


def parse(prompt):
    """{"answer", "ids", "realm"} if the WHOLE prompt is a yes or no naming requests, else None."""
    if not isinstance(prompt, str) or len(prompt) > 120 or "\n" in prompt.strip():
        return None
    words = re.sub(r"[,.;:!?]", " ", prompt.lower()).split()
    answers = [w for w in words if w in ("yes", "no")]
    if len(answers) != 1 or answers[0] not in (words[0], words[-1]):
        return None
    ids = sorted({int(m.group(1)) for m in map(ID.fullmatch, words) if m})
    other = [w for w in words if w not in answers and not ID.fullmatch(w)]
    if not ids or len(ids) > 5 or len(other) > 1 or (other and not is_realm(other[0])):
        return None
    return {"answer": answers[0], "ids": ids, "realm": other[0] if other else ""}


def folder():
    return Path(os.environ.get("FLEET_STATE") or Path.home() / ".local/state/fleet").resolve() / "said"


def path(session):
    return folder() / (hashlib.sha256(str(session).encode()).hexdigest()[:40] + ".said")


def write(session, record):
    """Replace the session's file in one step, private to this user."""
    where = folder()
    where.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(where, 0o700)
    fd, temp = tempfile.mkstemp(dir=where, prefix=".tmp")  # mkstemp makes a 0600 file
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(record, out)
        os.replace(temp, path(session))
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def read(session):
    """The session's record, or None if it is missing, not ours, not private, or not the expected shape."""
    try:
        fd = os.open(path(session), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as src:
            info = os.fstat(src.fileno())
            if not (info.st_mode & 0o170000 == 0o100000 and info.st_uid == os.geteuid() and not info.st_mode & 0o077):
                return None
            rec = json.load(src)
        ok = (isinstance(rec, dict) and rec.get("answer") in ("yes", "no") and isinstance(rec.get("realm"), str)
              and isinstance(rec.get("ids"), list) and all(type(i) is int for i in rec["ids"])
              and isinstance(rec.get("ts"), (int, float)))
        return rec if ok else None
    except (OSError, ValueError):
        return None


def sweep():
    for old in folder().glob("*.said"):
        try:
            if old.stat().st_mtime < time.time() - KEEP:
                old.unlink()
        except OSError:
            pass


def main():
    try:
        data = json.loads(sys.stdin.read())
        session = data["session_id"]
        if not isinstance(session, str) or not session:
            return
        path(session).unlink(missing_ok=True)  # the new prompt replaces the old one, even if what follows fails
        found = parse(data.get("prompt"))
        if found:
            write(session, {**found, "ts": time.time()})
        sweep()
    except Exception:  # a prompt is never held up
        pass


if __name__ == "__main__":
    main()
