"""SQLite history for one realm. Only the broker writes; viewers open it read only."""
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, prompt TEXT NOT NULL,
  state TEXT NOT NULL, parent INTEGER, epic TEXT NOT NULL DEFAULT '', repo TEXT NOT NULL DEFAULT '',
  needs TEXT NOT NULL DEFAULT '[]', checked INTEGER NOT NULL DEFAULT 1, attempt INTEGER NOT NULL DEFAULT 0,
  worker TEXT NOT NULL DEFAULT '', lease TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
  created REAL NOT NULL, started REAL, beat REAL, finished REAL,
  result TEXT NOT NULL DEFAULT '', feedback TEXT NOT NULL DEFAULT '', cost REAL NOT NULL DEFAULT 0,
  session TEXT NOT NULL DEFAULT '', wrote INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, id);
CREATE TABLE IF NOT EXISTS events (ts REAL NOT NULL, job INTEGER, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS spend (ts REAL NOT NULL, job INTEGER, usd REAL NOT NULL);
CREATE TABLE IF NOT EXISTS workers (name TEXT PRIMARY KEY, role TEXT, pid INTEGER, window INTEGER, seen REAL);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript(SCHEMA)
    path.chmod(0o600)
    return db


def read_only(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def spent_today(db: sqlite3.Connection) -> float:
    now = time.localtime()
    midnight = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
    return db.execute("SELECT COALESCE(SUM(usd), 0) FROM spend WHERE ts >= ?", (midnight,)).fetchone()[0]
