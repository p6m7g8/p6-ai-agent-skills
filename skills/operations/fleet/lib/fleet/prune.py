"""Frees disk space from the folders of old finished jobs. Reads the ledger read only."""
import json
import re
import shutil
import time
from contextlib import closing

from . import ledger

ENTRY = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(\.[A-Za-z0-9_]+)?")
OVER = ("done", "failed", "cancelled")
OPEN = ("held", "queued", "running", "checking", "review")
LIVE_WRITES = ("asked", "approved", "running", "unsure")


def kept(db) -> set:
    """Ids whose files an unfinished job needs, or whose writes are still in play."""
    keep = set()
    marks = ",".join("?" * len(OPEN))
    for job in db.execute(f"SELECT parent, needs, continues, brings FROM jobs WHERE state IN ({marks})", OPEN):
        if job["parent"] is not None:
            keep.add(job["parent"])
        if job["brings"] is not None:
            keep.add(job["brings"])
        at = job["continues"]
        while at is not None and at not in keep:  # the files an open job starts from, and theirs in turn
            keep.add(at)
            at, more = db.execute("SELECT continues, brings FROM jobs WHERE id = ?", (at,)).fetchone() or (None, None)
            if more is not None:  # a job that continues one that brought work is brought the same again
                keep.add(more)
        try:
            keep.update(n for n in json.loads(job["needs"]) if isinstance(n, int))
        except (ValueError, TypeError):
            pass
    goals = f"SELECT id FROM jobs WHERE kind = 'plan' AND state IN ({marks})"  # a later round may build on any of these
    keep.update(row[0] for row in db.execute(f"SELECT id FROM jobs WHERE parent IN ({goals})", OPEN))
    marks = ",".join("?" * len(LIVE_WRITES))
    keep.update(row[0] for row in db.execute(f"SELECT job FROM writes WHERE state IN ({marks})", LIVE_WRITES))
    return keep


def prune(realm, days, now=None) -> list:
    """Remove every entry of each job that finished more than `days` days ago. Returns the job ids."""
    if days < 1:
        raise ValueError("days must be at least 1")
    now = time.time() if now is None else now
    folder = realm.state / "jobs"
    if folder.is_symlink() or not folder.is_dir():
        return []
    marks = ",".join("?" * len(OVER))
    with closing(ledger.read_only(realm.db)) as db:
        old = {
            row[0]
            for row in db.execute(
                f"SELECT id FROM jobs WHERE state IN ({marks}) AND finished IS NOT NULL AND finished < ?",
                (*OVER, now - days * 86400),
            )
        }
        old -= kept(db)
    removed = set()
    for entry in sorted(folder.iterdir()):
        found = ENTRY.fullmatch(entry.name)
        if not found or int(found[1]) not in old:
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                entry.unlink()
            else:
                shutil.rmtree(entry)
        except OSError:
            continue  # a job can leave a file nobody may delete; that must not stop the rest
        removed.add(int(found[1]))
    return sorted(removed)
