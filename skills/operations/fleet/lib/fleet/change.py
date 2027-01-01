"""Turns a worker's commits into one new commit on top of what GitHub already has.

A worker's history can hold things its final files do not, and a local repo can hold commits nobody published. So
only the final files are kept: what the checker tests and the person approves is all that can be pushed.
"""
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from . import handover, sandbox
from .handover import HandoverError, quiet_git

PUBLISHED = "refs/remotes/origin/HEAD"
MAX_LIST = 4000
ME = {"GIT_AUTHOR_NAME": "fleet", "GIT_AUTHOR_EMAIL": "fleet@localhost",
      "GIT_COMMITTER_NAME": "fleet", "GIT_COMMITTER_EMAIL": "fleet@localhost"}


def beside(box: Path, kind: str) -> Path:
    """A file that belongs to a box but sits where its worker cannot write."""
    return box.with_suffix(f"{box.suffix}.{kind}")


def start(source: str, box: Path, branch: str):
    """Give a worker the published default branch of a repo, and remember where it began."""
    work = box / "work"
    quiet_git(work, "init", "-q", "-b", "main")
    try:
        quiet_git(work, "fetch", "-q", "--no-tags", source, f"{PUBLISHED}:refs/heads/{branch}")
    except HandoverError as exc:
        raise HandoverError(f"no published branch in {source}; run there: git remote set-head origin --auto ({exc})"
                            ) from None
    quiet_git(work, "switch", "-q", branch)
    beside(box, "base").write_text(quiet_git(work, "rev-parse", "HEAD"))


def committed(realm, box: Path, base: str) -> bytes:
    """What the worker committed since it began, read by a git that runs inside a sandbox on the sealed copy."""
    look = beside(box, "look")
    shutil.rmtree(look, ignore_errors=True)
    try:
        for part in ("home", "tmp"):
            (look / part).mkdir(parents=True, mode=0o700)
        handover.restore(handover.archive_of(box), "work", look / "work")
        proc = sandbox.popen(realm, look, ["git", "bundle", "create", "-q", "-", "HEAD", f"^{base}"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)  # git has a helper process that holds the pipe open
            proc.communicate()
            raise HandoverError("reading the commits took too long") from None
        if proc.returncode or not out:
            raise HandoverError("nothing was committed")
        return out
    finally:
        shutil.rmtree(look, ignore_errors=True)
        beside(look, "json").unlink(missing_ok=True)


def seal(realm, source: str, box: Path, title: str):
    """Make the one commit that may be pushed. Returns it and the full list of files it changes."""
    base = beside(box, "base").read_text()
    with tempfile.TemporaryDirectory(prefix="fleet-seal") as clean:
        quiet_git(clean, "init", "-q", "--bare")
        quiet_git(clean, "fetch", "-q", "--no-tags", source, f"{PUBLISHED}:refs/heads/published")
        made = Path(clean) / "made"
        made.write_bytes(committed(realm, box, base))
        quiet_git(clean, "-c", "fetch.fsckObjects=true", "fetch", "-q", "--no-tags", str(made), "HEAD:refs/heads/made")
        head = quiet_git(clean, "commit-tree", "refs/heads/made^{tree}", "-p", base, "-m", title, **ME)
        changes = quiet_git(clean, "diff", "--numstat", "--summary", "--no-renames", "--no-ext-diff", "--no-textconv",
                            base, head)
        if not changes:
            raise HandoverError("the commits change nothing")
        if len(changes) > MAX_LIST:
            raise HandoverError("the list of changed files is too long for a person to review; make the change smaller")
        quiet_git(clean, "update-ref", "refs/heads/change", head)
        quiet_git(clean, "symbolic-ref", "HEAD", "refs/heads/change")
        quiet_git(clean, "bundle", "create", "-q", str(beside(box, "bundle")), "HEAD")
    return head, changes


def unpack(bundle: Path, where) -> str:
    """Open a sealed change in a new bare repo and return its commit."""
    quiet_git(where, "init", "-q", "--bare")
    quiet_git(where, "fetch", "-q", "--no-tags", str(bundle), "HEAD:refs/heads/work")
    return quiet_git(where, "rev-parse", "refs/heads/work")


def check_out(bundle: Path, work: Path, branch: str):
    """Give a checker exactly the commit that would be pushed."""
    quiet_git(work, "init", "-q", "-b", "main")
    quiet_git(work, "fetch", "-q", "--no-tags", str(bundle), f"HEAD:refs/heads/{branch}")
    quiet_git(work, "switch", "-q", branch)
