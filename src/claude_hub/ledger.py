"""Private durable SQLite ledger (Schema v2, WAL mode) with safe v1->v2 migration & backup.

Stores non-sensitive operational telemetry only: quota windows, model capabilities,
request/turn lifecycle events, deduplicated message token counts, account switches,
concurrent leases, and cross-machine sync metadata. Never stores prompts, response
bodies, OAuth tokens, API keys, or secrets.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import pathlib
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

from .compat import file_lock, secure_chmod
from .errors import DatabaseBusyError, SchemaVersionError, StorageError
from .models import PRICING_VERSION, estimate_message_cost
from .paths import ensure_private_real_dir, local_dir, machine_id

SCHEMA_VERSION = 2

# Generous bounded retention limits for multi-year personal analytics
MAX_EVENTS = 250_000
MAX_MESSAGES = 500_000
MAX_SWITCHES = 100_000
MAX_QUOTA_SAMPLES = 250_000

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS windows (
  account TEXT,
  name TEXT,
  generation TEXT,
  pct REAL,
  resets REAL,
  seen REAL,
  source TEXT,
  delta REAL,
  unavailable INTEGER,
  status TEXT,
  scope_id TEXT,
  burn_rate REAL,
  machine_id TEXT,
  PRIMARY KEY(account, name, generation)
);
CREATE TABLE IF NOT EXISTS model_capabilities (
  account TEXT,
  model_family TEXT,
  state TEXT,
  reason TEXT,
  resets_at REAL,
  seen REAL,
  source TEXT,
  scope_id TEXT,
  machine_id TEXT,
  PRIMARY KEY(account, model_family)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  at REAL,
  account TEXT,
  model TEXT,
  session TEXT,
  project TEXT,
  outcome TEXT,
  reason TEXT,
  first_ms REAL,
  total_ms REAL,
  attempts INTEGER,
  delivered INTEGER,
  acceptance TEXT,
  auth_source TEXT,
  machine_id TEXT,
  request_class TEXT,
  prompt_id TEXT,
  agent_id TEXT,
  thinking_continuity TEXT,
  output_tok_s REAL,
  op_id TEXT
);
CREATE INDEX IF NOT EXISTS by_session ON events(session, id);
CREATE INDEX IF NOT EXISTS events_by_at ON events(at);
CREATE UNIQUE INDEX IF NOT EXISTS events_by_op_id ON events(op_id) WHERE op_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS messages (
  key TEXT PRIMARY KEY,
  at REAL,
  account TEXT,
  model TEXT,
  session TEXT,
  project TEXT,
  input INTEGER,
  output INTEGER,
  creation INTEGER,
  reads INTEGER,
  cache_5m INTEGER,
  cache_1h INTEGER,
  thinking INTEGER,
  machine_id TEXT,
  source TEXT,
  pricing_version TEXT,
  cost_usd REAL
);
CREATE INDEX IF NOT EXISTS by_date ON messages(at);
CREATE INDEX IF NOT EXISTS messages_by_acct_at ON messages(account, at);
CREATE INDEX IF NOT EXISTS messages_by_model_at ON messages(model, at);
CREATE INDEX IF NOT EXISTS messages_by_project_at ON messages(project, at);
CREATE INDEX IF NOT EXISTS messages_by_session ON messages(session);
CREATE TABLE IF NOT EXISTS switches (
  id INTEGER PRIMARY KEY,
  at REAL,
  session TEXT,
  slot TEXT,
  from_account TEXT,
  to_account TEXT,
  model TEXT,
  trigger TEXT,
  reason TEXT,
  policy TEXT,
  score_delta REAL,
  recovery_ms REAL,
  thinking_continuity TEXT,
  machine_id TEXT,
  op_id TEXT
);
CREATE INDEX IF NOT EXISTS switches_by_at ON switches(at);
CREATE INDEX IF NOT EXISTS switches_by_session ON switches(session, at);
CREATE UNIQUE INDEX IF NOT EXISTS switches_by_op_id ON switches(op_id) WHERE op_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS offsets (
  session TEXT PRIMARY KEY,
  pos INTEGER,
  at REAL,
  account TEXT
);
CREATE TABLE IF NOT EXISTS leases (
  account TEXT,
  until REAL,
  lease_id TEXT,
  session TEXT,
  model TEXT,
  machine_id TEXT,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS leases_by_until ON leases(until);
CREATE INDEX IF NOT EXISTS leases_by_id ON leases(lease_id);
CREATE TABLE IF NOT EXISTS quota_samples (
  id INTEGER PRIMARY KEY,
  at REAL,
  account TEXT,
  window TEXT,
  pct REAL,
  resets REAL,
  machine_id TEXT,
  op_id TEXT
);
CREATE INDEX IF NOT EXISTS qsamples_acct_win_at ON quota_samples(account, window, at);
CREATE UNIQUE INDEX IF NOT EXISTS qsamples_by_op_id ON quota_samples(op_id) WHERE op_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS account_meta (
  account TEXT PRIMARY KEY,
  alias TEXT,
  priority INTEGER,
  five_hour_applicable INTEGER,
  capabilities_json TEXT,
  hlc TEXT,
  machine_id TEXT
);
CREATE TABLE IF NOT EXISTS preferences (
  key TEXT PRIMARY KEY,
  value TEXT,
  hlc TEXT,
  machine_id TEXT
);
CREATE TABLE IF NOT EXISTS sync_peers (
  machine_id TEXT PRIMARY KEY,
  hostname TEXT,
  platform TEXT,
  last_seen REAL,
  last_pulled_seq INTEGER,
  last_pulled_at REAL,
  clock_skew_ms REAL,
  status TEXT
);
CREATE TABLE IF NOT EXISTS sync_state (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS sync_applied (
  op_id TEXT PRIMARY KEY,
  applied_at REAL
);
PRAGMA user_version=2;
"""

_V1_TO_V2_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "windows": (
        ("status", "TEXT"),
        ("scope_id", "TEXT"),
        ("burn_rate", "REAL"),
        ("machine_id", "TEXT"),
    ),
    "events": (
        ("machine_id", "TEXT"),
        ("request_class", "TEXT"),
        ("prompt_id", "TEXT"),
        ("agent_id", "TEXT"),
        ("thinking_continuity", "TEXT"),
        ("output_tok_s", "REAL"),
        ("op_id", "TEXT"),
    ),
    "messages": (
        ("cache_5m", "INTEGER"),
        ("cache_1h", "INTEGER"),
        ("thinking", "INTEGER"),
        ("machine_id", "TEXT"),
        ("source", "TEXT"),
        ("pricing_version", "TEXT"),
        ("cost_usd", "REAL"),
    ),
    "leases": (
        ("lease_id", "TEXT"),
        ("session", "TEXT"),
        ("model", "TEXT"),
        ("machine_id", "TEXT"),
        ("updated_at", "REAL"),
    ),
}


def database_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "activity.sqlite3"


def v1_backup_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "activity.sqlite3.v1.bak"


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _migrate_v1_to_v2(db: sqlite3.Connection, db_file: pathlib.Path, home: pathlib.Path) -> None:
    """Losslessly upgrade a v0.5.0 schema v1 database to v2 after taking a 0600 backup."""
    bak = v1_backup_path(home)
    if db_file.is_file() and not bak.exists():
        tmp_bak = bak.with_suffix(".bak.tmp")
        with contextlib.suppress(OSError):
            shutil.copy2(db_file, tmp_bak)
            secure_chmod(tmp_bak, 0o600)
            os.replace(tmp_bak, bak)
            secure_chmod(bak, 0o600)

    mid = machine_id(home)
    for table, additions in _V1_TO_V2_COLUMNS.items():
        existing = _table_columns(db, table)
        for col, ctype in additions:
            if col not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}")

    db.executescript(SCHEMA_V2)
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_from_v1_at', ?)",
        (str(time.time()),),
    )
    db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('machine_id', ?)", (mid,))


def _has_v1_tables(db: sqlite3.Connection) -> bool:
    """True when an existing v0.5.0 DB has v1 tables with PRAGMA user_version == 0."""
    row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    return row is not None


_SCHEMA_INIT_LOCK = threading.Lock()


def _ensure_schema(db: sqlite3.Connection, db_file: pathlib.Path, base: pathlib.Path, home: pathlib.Path | None) -> None:
    """Serialize one-time schema initialization / v1->v2 migration across threads and processes."""
    version = int(db.execute("PRAGMA user_version").fetchone()[0])
    if version == SCHEMA_VERSION:
        return
    if version > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"Activity database uses schema v{version}, newer than supported v{SCHEMA_VERSION}. "
            "Upgrade claude-hub."
        )
    with _SCHEMA_INIT_LOCK, file_lock(base / ".activity.init.lock", timeout=15.0):
        # Re-read inside lock: another thread/process may have already initialized or migrated!
        version = int(db.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise SchemaVersionError(
                f"Activity database uses schema v{version}, newer than supported v{SCHEMA_VERSION}. "
                "Upgrade claude-hub."
            )
        with contextlib.suppress(sqlite3.OperationalError):
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
        if version == 0 and not _has_v1_tables(db):
            db.executescript(SCHEMA_V2)
            mid = machine_id(home)
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
                db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('machine_id', ?)", (mid,))
                db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
        else:
            _migrate_v1_to_v2(db, db_file, home or base.parent.parent)
        secure_chmod(db_file, 0o600)


@contextlib.contextmanager
def database(home: pathlib.Path | None, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    """Open the private local SQLite ledger inside a transaction (WAL mode)."""
    base = local_dir(home)
    ensure_private_real_dir(base)
    db_file = base / "activity.sqlite3"
    try:
        with contextlib.closing(sqlite3.connect(db_file, timeout=15.0, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout=15000")
            db.execute("PRAGMA foreign_keys=ON")
            _ensure_schema(db, db_file, base, home)
            with contextlib.suppress(sqlite3.OperationalError):
                if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                    db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")

            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield db
                if db.in_transaction:
                    db.commit()
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise
    except SchemaVersionError:
        raise
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DatabaseBusyError(
                "Local activity database is busy. Retry shortly."
            ) from exc
        raise StorageError(
            "Local activity database unavailable. Retry, or run `claude-hub doctor`."
        ) from exc
    except sqlite3.Error as exc:
        raise StorageError(
            "Local activity database unavailable. Retry, or run `claude-hub doctor`."
        ) from exc


def backup_database(home: pathlib.Path | None, dest: pathlib.Path) -> pathlib.Path:
    """Create a hot, transactionally consistent 0600 backup of activity.sqlite3."""
    src_path = database_path(home)
    if not src_path.is_file():
        raise StorageError(f"No activity database found at {src_path}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    try:
        with (
            contextlib.closing(sqlite3.connect(src_path, timeout=5.0)) as src,
            contextlib.closing(sqlite3.connect(tmp)) as dst,
        ):
            src.backup(dst)
        secure_chmod(tmp, 0o600)
        os.replace(tmp, dest)
        secure_chmod(dest, 0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def rollback_v2_to_v1(home: pathlib.Path | None) -> pathlib.Path:
    """Restore the pre-migration v0.5.0 schema v1 database backup cleanly."""
    bak = v1_backup_path(home)
    if not bak.is_file():
        raise StorageError(f"No v1 backup found at {bak}")
    target = database_path(home)
    for suffix in ("-wal", "-shm"):
        pathlib.Path(str(target) + suffix).unlink(missing_ok=True)
    tmp = target.with_suffix(".rollback.tmp")
    try:
        shutil.copy2(bak, tmp)
        secure_chmod(tmp, 0o600)
        os.replace(tmp, target)
        secure_chmod(target, 0o600)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def event(
    db: sqlite3.Connection,
    outcome: str,
    *,
    account: str | None = None,
    model: str | None = None,
    session: str | None = None,
    project: str | None = None,
    reason: str | None = None,
    first_ms: float | None = None,
    total_ms: float | None = None,
    attempts: int | None = None,
    delivered: int | None = None,
    acceptance: str | None = None,
    auth_source: str | None = None,
    machine: str | None = None,
    request_class: str | None = None,
    prompt_id: str | None = None,
    agent_id: str | None = None,
    thinking_continuity: str | None = None,
    output_tok_s: float | None = None,
    op_id: str | None = None,
    now: float | None = None,
) -> int:
    """Insert an operational lifecycle event and periodically enforce retention bounds."""
    ts = time.time() if now is None else now
    oid = op_id or f"ev-{uuid.uuid4().hex[:16]}"
    row = db.execute(
        """INSERT OR IGNORE INTO events(
            at, account, model, session, project, outcome, reason,
            first_ms, total_ms, attempts, delivered, acceptance, auth_source,
            machine_id, request_class, prompt_id, agent_id, thinking_continuity,
            output_tok_s, op_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ts,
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
            machine,
            request_class,
            prompt_id,
            agent_id,
            thinking_continuity,
            output_tok_s,
            oid,
        ),
    )
    lid = int(row.lastrowid or 0)
    if lid and lid % 256 == 0:
        _prune_bounded(db, lid)
    return lid


def _prune_bounded(db: sqlite3.Connection, last_event_id: int) -> None:
    now = time.time()
    db.execute("DELETE FROM offsets WHERE at < ?", (now - 14 * 86400,))
    db.execute("DELETE FROM leases WHERE until < ?", (now - 300,))
    if last_event_id > MAX_EVENTS:
        db.execute("DELETE FROM events WHERE id <= ?", (last_event_id - MAX_EVENTS,))
    db.execute(
        "DELETE FROM messages WHERE at < (SELECT at FROM messages ORDER BY at DESC LIMIT 1 OFFSET ?)",
        (MAX_MESSAGES,),
    )
    db.execute(
        "DELETE FROM switches WHERE id <= COALESCE((SELECT id FROM switches ORDER BY id DESC LIMIT 1 OFFSET ?), 0)",
        (MAX_SWITCHES,),
    )
    db.execute(
        "DELETE FROM quota_samples WHERE id <= COALESCE((SELECT id FROM quota_samples ORDER BY id DESC LIMIT 1 OFFSET ?), 0)",
        (MAX_QUOTA_SAMPLES,),
    )


def record_message(
    db: sqlite3.Connection,
    *,
    message_id: str,
    account: str | None,
    model: str | None,
    session: str | None,
    project: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_creation_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_5m_tokens: int | None = None,
    cache_1h_tokens: int | None = None,
    thinking_tokens: int | None = None,
    machine: str | None = None,
    source: str | None = None,
    now: float | None = None,
    key_is_hashed: bool = False,
) -> str:
    """Upsert deduplicated response token usage using component-wise MAX (CRDT join)."""
    key = message_id if key_is_hashed else hashlib.sha256(message_id.encode("utf-8")).hexdigest()
    ts = time.time() if now is None else now
    cost, _ = estimate_message_cost(
        model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_5m_tokens=cache_5m_tokens,
        cache_1h_tokens=cache_1h_tokens,
    )
    db.execute(
        """INSERT INTO messages(
            key, at, account, model, session, project,
            input, output, creation, reads,
            cache_5m, cache_1h, thinking,
            machine_id, source, pricing_version, cost_usd
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(key) DO UPDATE SET
            account=coalesce(messages.account, excluded.account),
            model=coalesce(messages.model, excluded.model),
            session=coalesce(messages.session, excluded.session),
            project=coalesce(messages.project, excluded.project),
            input=coalesce(max(messages.input, excluded.input), messages.input, excluded.input),
            output=coalesce(max(messages.output, excluded.output), messages.output, excluded.output),
            creation=coalesce(max(messages.creation, excluded.creation), messages.creation, excluded.creation),
            reads=coalesce(max(messages.reads, excluded.reads), messages.reads, excluded.reads),
            cache_5m=coalesce(max(messages.cache_5m, excluded.cache_5m), messages.cache_5m, excluded.cache_5m),
            cache_1h=coalesce(max(messages.cache_1h, excluded.cache_1h), messages.cache_1h, excluded.cache_1h),
            thinking=coalesce(max(messages.thinking, excluded.thinking), messages.thinking, excluded.thinking),
            machine_id=coalesce(messages.machine_id, excluded.machine_id),
            source=coalesce(messages.source, excluded.source),
            pricing_version=coalesce(excluded.pricing_version, messages.pricing_version),
            cost_usd=coalesce(max(messages.cost_usd, excluded.cost_usd), messages.cost_usd, excluded.cost_usd)""",
        (
            key,
            ts,
            account,
            model,
            session,
            project,
            input_tokens,
            output_tokens,
            cache_creation_tokens,
            cache_read_tokens,
            cache_5m_tokens,
            cache_1h_tokens,
            thinking_tokens,
            machine,
            source,
            PRICING_VERSION if cost is not None else None,
            cost,
        ),
    )
    return key


def upsert_window(
    db: sqlite3.Connection,
    *,
    account: str,
    name: str,
    generation: str,
    pct: float | None,
    resets: float | None,
    seen: float,
    source: str,
    delta: float = 0.0,
    unavailable: bool = False,
    status: str | None = None,
    scope_id: str | None = None,
    burn_rate: float | None = None,
    machine: str | None = None,
) -> bool:
    """Update a quota window if newer than existing observation; returns True if applied."""
    prev = db.execute(
        "SELECT * FROM windows WHERE account=? AND name=? AND generation=?",
        (account, name, generation),
    ).fetchone()
    eff_delta = delta
    eff_burn = burn_rate
    if prev is not None:
        prev_seen = float(prev["seen"] or 0.0)
        if prev_seen > seen:
            return False
        if (
            eff_delta == 0.0
            and prev["resets"] == resets
            and pct is not None
            and prev["pct"] is not None
            and 0 < seen - prev_seen <= 3600
        ):
            diff = pct - float(prev["pct"])
            if diff > 0:
                eff_delta = diff
                dt_h = max(seen - prev_seen, 1.0) / 3600.0
                inst_rate = min(200.0, diff / dt_h)
                old_burn = prev["burn_rate"]
                eff_burn = inst_rate if old_burn is None else (0.35 * inst_rate + 0.65 * float(old_burn))
            elif pct == prev["pct"]:
                eff_delta = float(prev["delta"] or 0.0)
                if eff_burn is None:
                    eff_burn = prev["burn_rate"]
    db.execute(
        """INSERT OR REPLACE INTO windows(
            account, name, generation, pct, resets, seen, source, delta, unavailable,
            status, scope_id, burn_rate, machine_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            account,
            name,
            generation,
            pct,
            resets,
            seen,
            source,
            eff_delta,
            int(bool(unavailable)),
            status,
            scope_id,
            eff_burn,
            machine,
        ),
    )
    return True


def record_quota_sample(
    db: sqlite3.Connection,
    *,
    account: str,
    window: str,
    pct: float,
    resets: float | None,
    at: float | None = None,
    machine: str | None = None,
    op_id: str | None = None,
    min_interval: float = 60.0,
) -> None:
    """Append a time-series quota observation (throttled per account/window unless value moved)."""
    ts = time.time() if at is None else at
    last = db.execute(
        "SELECT at, pct FROM quota_samples WHERE account=? AND window=? ORDER BY at DESC LIMIT 1",
        (account, window),
    ).fetchone()
    if last is not None and abs(float(last["pct"]) - pct) < 0.05 and (ts - float(last["at"])) < min_interval:
        return
    oid = op_id or f"qs-{uuid.uuid4().hex[:16]}"
    db.execute(
        """INSERT OR IGNORE INTO quota_samples(at, account, window, pct, resets, machine_id, op_id)
        VALUES(?,?,?,?,?,?,?)""",
        (ts, account, window, pct, resets, machine, oid),
    )


def upsert_model_capability(
    db: sqlite3.Connection,
    *,
    account: str,
    model_family: str,
    state: str,
    reason: str = "",
    resets_at: float | None = None,
    seen: float | None = None,
    source: str = "router",
    scope_id: str | None = None,
    machine: str | None = None,
) -> bool:
    """Record model-specific capability/eligibility for ``(account, model_family)``."""
    ts = time.time() if seen is None else seen
    prev = db.execute(
        "SELECT seen FROM model_capabilities WHERE account=? AND model_family=?",
        (account, model_family),
    ).fetchone()
    if prev is not None and float(prev["seen"] or 0.0) > ts:
        return False
    db.execute(
        """INSERT OR REPLACE INTO model_capabilities(
            account, model_family, state, reason, resets_at, seen, source, scope_id, machine_id
        ) VALUES(?,?,?,?,?,?,?,?,?)""",
        (account, model_family, state, reason, resets_at, ts, source, scope_id, machine),
    )
    return True


def record_switch_event(
    db: sqlite3.Connection,
    *,
    from_account: str | None,
    to_account: str,
    session: str | None = None,
    slot: str | None = None,
    model: str | None = None,
    trigger: str = "manual",
    reason: str = "",
    policy: str | None = None,
    score_delta: float | None = None,
    recovery_ms: float | None = None,
    thinking_continuity: str | None = None,
    machine: str | None = None,
    op_id: str | None = None,
    at: float | None = None,
) -> int:
    """Persist an account transition event for analytics, timeline, and cross-machine sync."""
    ts = time.time() if at is None else at
    oid = op_id or f"sw-{uuid.uuid4().hex[:16]}"
    cur = db.execute(
        """INSERT OR IGNORE INTO switches(
            at, session, slot, from_account, to_account, model, trigger, reason,
            policy, score_delta, recovery_ms, thinking_continuity, machine_id, op_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ts,
            session,
            slot,
            from_account,
            to_account,
            model,
            trigger,
            reason,
            policy,
            score_delta,
            recovery_ms,
            thinking_continuity,
            machine,
            oid,
        ),
    )
    return int(cur.lastrowid or 0)


def acquire_lease(
    db: sqlite3.Connection,
    *,
    account: str,
    ttl: float = 30.0,
    session: str | None = None,
    model: str | None = None,
    machine: str | None = None,
    lease_id: str | None = None,
    now: float | None = None,
) -> str:
    """Acquire or refresh a short-TTL concurrent capacity reservation lease."""
    ts = time.time() if now is None else now
    lid = lease_id or f"ls-{uuid.uuid4().hex[:12]}"
    db.execute("DELETE FROM leases WHERE until <= ?", (ts,))
    db.execute("DELETE FROM leases WHERE lease_id = ?", (lid,))
    db.execute(
        """INSERT INTO leases(account, until, lease_id, session, model, machine_id, updated_at)
        VALUES(?,?,?,?,?,?,?)""",
        (account, ts + ttl, lid, session, model, machine, ts),
    )
    return lid


def release_lease(db: sqlite3.Connection, lease_id: str) -> None:
    db.execute("DELETE FROM leases WHERE lease_id = ?", (lease_id,))


def db_integrity_check(home: pathlib.Path | None) -> tuple[bool, str]:
    """Run SQLite PRAGMA quick_check and report schema version and row counts."""
    p = database_path(home)
    if not p.is_file():
        return True, "not created yet"
    try:
        with database(home, write=False) as db:
            res = db.execute("PRAGMA quick_check").fetchone()[0]
            ver = db.execute("PRAGMA user_version").fetchone()[0]
            msg_n = db.execute("SELECT count(*) FROM messages").fetchone()[0]
            ev_n = db.execute("SELECT count(*) FROM events").fetchone()[0]
            sw_n = db.execute("SELECT count(*) FROM switches").fetchone()[0]
            if res != "ok":
                return False, f"SQLite quick_check failed: {res}"
            return True, f"schema v{ver}, {msg_n} messages, {ev_n} events, {sw_n} switches"
    except Exception as exc:
        return False, str(exc)


def export_table_counts(home: pathlib.Path | None) -> dict[str, Any]:
    with database(home, write=False) as db:
        out: dict[str, Any] = {"schema_version": db.execute("PRAGMA user_version").fetchone()[0]}
        for tbl in ("windows", "model_capabilities", "events", "messages", "switches", "leases", "quota_samples", "sync_peers"):
            out[tbl] = int(db.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])
        return out
