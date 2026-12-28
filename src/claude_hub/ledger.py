"""Private local observations. No body, command line, account email or credential storage."""

from __future__ import annotations

import contextlib
import sqlite3
import time

from .paths import ensure_private_real_dir, shared_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS windows (
  account TEXT, name TEXT, generation TEXT, pct REAL, resets REAL, seen REAL,
  source TEXT, delta REAL, unavailable INTEGER, PRIMARY KEY(account,name,generation)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, at REAL, account TEXT, model TEXT, session TEXT,
  project TEXT, outcome TEXT, reason TEXT, first_ms REAL, total_ms REAL,
  attempts INTEGER, delivered INTEGER, acceptance TEXT, auth_source TEXT
);
CREATE INDEX IF NOT EXISTS by_session ON events(session,id);
CREATE TABLE IF NOT EXISTS messages (
  key TEXT PRIMARY KEY, at REAL, account TEXT, model TEXT, session TEXT, project TEXT,
  input INTEGER, output INTEGER, creation INTEGER, reads INTEGER
);
CREATE INDEX IF NOT EXISTS by_date ON messages(at);
CREATE TABLE IF NOT EXISTS offsets(session TEXT PRIMARY KEY, pos INTEGER, at REAL, account TEXT);
CREATE TABLE IF NOT EXISTS leases (account TEXT, until REAL);
PRAGMA user_version=1;
"""


@contextlib.contextmanager
def database(home, *, write=False):
    base = shared_dir(home) / "local"
    ensure_private_real_dir(base)
    try:
        with contextlib.closing(sqlite3.connect(base / "activity.sqlite3", timeout=3)) as db:
            db.row_factory = sqlite3.Row
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript(SCHEMA)
            elif version != 1:
                raise RuntimeError("Newer activity database. Upgrade claude-hub.")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
    except sqlite3.Error as exc:
        raise RuntimeError(
            "Local activity database unavailable. Retry, or see recovery notes."
        ) from exc


def event(
    db,
    outcome,
    *,
    account=None,
    model=None,
    session=None,
    project=None,
    reason=None,
    first_ms=None,
    total_ms=None,
    attempts=None,
    delivered=None,
    acceptance=None,
    auth_source=None,
    now=None,
):
    row = db.execute(
        """INSERT INTO events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            time.time() if now is None else now,
            account,
            model,
            session,
            project,
            outcome,
            reason,
            first_ms,
            total_ms,
            attempts,
            delivered,
            acceptance,
            auth_source,
        ),
    )
    if row.lastrowid % 256 == 0:
        db.execute("DELETE FROM offsets WHERE at < ?", (time.time() - 7 * 86400,))
        db.execute("DELETE FROM events WHERE id <= ?", (row.lastrowid - 50000,))
        db.execute(
            "DELETE FROM messages WHERE at < (SELECT at FROM messages ORDER BY at DESC LIMIT 1 OFFSET 100000)"
        )
