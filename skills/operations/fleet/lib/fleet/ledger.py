"""SQLite history for one realm. Only the broker writes; viewers open it read only."""
import json
import sqlite3
import time
from pathlib import Path

VERSION = 10  # raise this with every change to SCHEMA
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, prompt TEXT NOT NULL,
  state TEXT NOT NULL, parent INTEGER, epic TEXT NOT NULL DEFAULT '', repo TEXT NOT NULL DEFAULT '',
  needs TEXT NOT NULL DEFAULT '[]', checked INTEGER NOT NULL DEFAULT 1, attempt INTEGER NOT NULL DEFAULT 0,
  worker TEXT NOT NULL DEFAULT '', lease TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, started REAL, beat REAL, finished REAL,
  result TEXT NOT NULL DEFAULT '', feedback TEXT NOT NULL DEFAULT '', cost REAL NOT NULL DEFAULT 0,
  session TEXT NOT NULL DEFAULT '', wrote INTEGER NOT NULL DEFAULT 0,
  writes TEXT NOT NULL DEFAULT '[]', reasons TEXT NOT NULL DEFAULT '[]',
  round INTEGER NOT NULL DEFAULT 0, base INTEGER NOT NULL DEFAULT 0, continues INTEGER,
  brings INTEGER,
  tainted INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS events (ts REAL NOT NULL, job INTEGER, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend (ts REAL NOT NULL, job INTEGER, usd REAL NOT NULL);
CREATE TABLE IF NOT EXISTS writes (
  id INTEGER PRIMARY KEY, job INTEGER NOT NULL, action TEXT NOT NULL, payload TEXT NOT NULL, sha TEXT NOT NULL,
  state TEXT NOT NULL, asked REAL NOT NULL, expires REAL NOT NULL, decided REAL, decider TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL DEFAULT '', told INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, job INTEGER, text TEXT NOT NULL,
  delivered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS stalls (look INTEGER NOT NULL, job INTEGER NOT NULL, attempt INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS seen (key TEXT PRIMARY KEY, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workers (name TEXT PRIMARY KEY, role TEXT, pid INTEGER, window INTEGER, seen REAL,
  epic TEXT NOT NULL DEFAULT '');
"""
ENDED = ("done", "failed", "cancelled", "review")


class VersionError(Exception):
    pass


def add_missing(db: sqlite3.Connection):
    """Bring a ledger made by an older fleet up to date. This only ever adds columns, each with its default."""
    new = sqlite3.connect(":memory:")
    new.executescript(SCHEMA)
    for (table,) in new.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for _, name, kind, required, default, _ in new.execute(f"PRAGMA table_info({table})"):
            if name not in have:
                rest = f" NOT NULL DEFAULT {default}" if required else ""
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}{rest}")
    new.close()


def carry_over(db: sqlite3.Connection):
    """Once, on opening a ledger from before global dispatching: open work, checks and research with no epic could
    never run, so they move to the epic `carried` and finish there. Goals, lookups and held outside items stay."""
    db.execute("UPDATE jobs SET epic = 'carried' WHERE epic = '' AND kind NOT IN ('plan', 'lookup')"
               " AND state NOT IN ('done', 'failed', 'cancelled', 'review')"
               " AND NOT (kind = 'work' AND state = 'held' AND parent IS NULL)")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    found = db.execute("PRAGMA user_version").fetchone()[0]
    if found > VERSION:
        db.close()
        raise VersionError(f"{path} was made by a newer fleet (ledger version {found}, this one knows {VERSION})")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version = {VERSION}; COMMIT;")
    add_missing(db)
    if 0 < found < 9:
        carry_over(db)
    if 0 < found < 5:  # alerts began at version 5; a budget already spent must not be announced as news
        db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (budget_key(), time.time()))
    path.chmod(0o600)
    return db


def read_only(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise VersionError("this realm has never been started; run fleet up first")
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def midnight() -> float:
    now = time.localtime()
    return time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))


def budget_key() -> str:
    """The `seen` key that says today's spent budget has been announced."""
    return "budget:" + time.strftime("%Y-%m-%d")


def spent_today(db: sqlite3.Connection) -> float:
    return db.execute("SELECT COALESCE(SUM(usd), 0) FROM spend WHERE ts >= ?", (midnight(),)).fetchone()[0]


def done_today(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM jobs WHERE state = 'done' AND finished >= ?", (midnight(),)).fetchone()[0]


def stuck(db: sqlite3.Connection, job) -> bool:
    """Whether a queued job needs one that ended badly, directly or through others, so only a person can free it."""
    for need in json.loads(job["needs"]):
        row = db.execute("SELECT state, needs FROM jobs WHERE id = ?", (need,)).fetchone()
        if row["state"] in ENDED[1:] or (row["state"] == "queued" and stuck(db, row)):
            return True
    return False


def descendants(db: sqlite3.Connection, goal_id: int) -> list:
    """Every job below a goal, at any depth: epic goals, their jobs, and the checks."""
    return [r[0] for r in db.execute(
        "WITH RECURSIVE below(id) AS (SELECT id FROM jobs WHERE parent = ? UNION SELECT j.id FROM jobs j"
        " JOIN below b ON j.parent = b.id) SELECT id FROM below ORDER BY id", (goal_id,))]


def still_open(db: sqlite3.Connection, goal_id: int) -> list:
    """The planned jobs of a goal that have not ended and still can."""
    rows = db.execute("SELECT id, state, needs FROM jobs WHERE parent = ? ORDER BY id", (goal_id,)).fetchall()
    return [r["id"] for r in rows if r["state"] not in ENDED and not (r["state"] == "queued" and stuck(db, r))]


def waiting_for(db: sqlite3.Connection, job, day_budget: float) -> str:
    """Why a queued job cannot start, or "" if it can. The broker and the viewer both ask here, so they agree."""
    if spent_today(db) >= day_budget:
        return "day budget spent"
    for need in json.loads(job["needs"]):
        state = db.execute("SELECT state FROM jobs WHERE id = ?", (need,)).fetchone()[0]
        if state in ENDED[1:]:
            return f"blocked: #{need} is {state}"
        if state != "done":
            return f"needs #{need}"
    left = still_open(db, job["id"]) if job["kind"] == "plan" else []
    if left:
        return "waits for its jobs: " + ", ".join(f"#{n}" for n in left)
    return ""


def shown_state(db: sqlite3.Connection, job, why: str) -> str:
    """The state the views show for a stored one. `queued` stays only for work that could run now: a goal whose
    planned jobs are open is `underway`, and any other job with a reason from `waiting_for` is `waiting`."""
    if job["state"] != "queued":
        return job["state"]
    if job["kind"] == "plan" and still_open(db, job["id"]):
        return "underway"
    return "waiting" if why else "queued"
