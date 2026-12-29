"""Private durable SQLite ledger (Schema v3, WAL mode) with safe v1->v2->v3 migration & backup.

Stores non-sensitive operational telemetry only: quota windows, model capabilities,
request/turn lifecycle events, deduplicated message token counts, account switches,
concurrent leases, global account identity mappings, durable sync outbox, and
cross-machine coordination metadata. Never stores prompts, response bodies, OAuth
tokens, API keys, or secrets.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

from .compat import file_lock, secure_chmod
from .errors import DatabaseBusyError, SchemaVersionError, StorageError, SyncFirewallError
from .models import PRICING_VERSION, estimate_message_cost
from .paths import ensure_private_real_dir, local_dir, machine_id
from .reconcile import (
    QuotaWindowState,
    ReconcileOutcome,
    compute_reset_generation,
    reconcile_quota_window,
)

SCHEMA_VERSION = 3

# Generous bounded retention limits for multi-year personal analytics
MAX_EVENTS = 250_000
MAX_MESSAGES = 500_000
MAX_SWITCHES = 100_000
MAX_QUOTA_SAMPLES = 250_000
MAX_OUTBOX_ACKED = 2_000

_CLOUD_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "oauth_token",
        "oauthtoken",
        "access_token",
        "accesstoken",
        "refresh_token",
        "refreshtoken",
        "api_key",
        "apikey",
        "anthropic_api_key",
        "claude_code_oauth_token",
        "secret",
        "router_secret",
        "password",
        "passphrase",
        "authorization",
        "prompt",
        "raw_prompt",
        "response_body",
        "raw_response",
        "content",
        "messages",
        "pid",
        "fg_pids",
        "bg_pids",
        "proc_starts",
        "config_dir",
        "tmpdir",
        "claude_bin",
        "file_contents",
        "source_code",
    }
)
_CLOUD_SECRET_RE = re.compile(
    r"sk-ant-(?:oat|ort|api)[0-9]{2}-[A-Za-z0-9_-]{12,}"
    r"|Bearer\s+[A-Za-z0-9._-]{20,}"
    r"|/r/[0-9a-fA-F]{32}/",
    re.I,
)
_CLOUD_ABS_PATH_RE = re.compile(
    r"^(?:/[Uu]sers/|/home/|/var/|/tmp/|[A-Za-z]:\\Users\\|[A-Za-z]:\\Program)"
)


def assert_cloud_payload_clean(obj: Any, path: str = "$", depth: int = 0) -> None:
    """Strictly verify no credentials, raw prompts, PIDs, or local absolute paths enter cloud outbox."""
    if depth > 20:
        raise SyncFirewallError(f"Cloud payload nesting depth exceeded at {path}")
    if obj is None:
        return
    if isinstance(obj, str):
        if _CLOUD_SECRET_RE.search(obj):
            raise SyncFirewallError(f"Secret/token pattern blocked by cloud firewall at {path}")
        if _CLOUD_ABS_PATH_RE.search(obj):
            raise SyncFirewallError(f"Absolute local filesystem path blocked by cloud firewall at {path}")
        return
    if isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            assert_cloud_payload_clean(item, f"{path}[{i}]", depth + 1)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _CLOUD_FORBIDDEN_KEYS:
                raise SyncFirewallError(f"Forbidden field '{k}' blocked by cloud firewall at {path}.{k}")
            assert_cloud_payload_clean(v, f"{path}.{k}", depth + 1)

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

SCHEMA_V3_ADDITIONS = """
CREATE TABLE IF NOT EXISTS account_identities (
  local_profile TEXT PRIMARY KEY,
  global_account_id TEXT NOT NULL,
  display_slug TEXT NOT NULL,
  org_hash TEXT,
  account_hash TEXT,
  email_hash TEXT,
  quota_scope_id TEXT,
  billing_type TEXT,
  rate_limit_tier TEXT,
  verification_level TEXT NOT NULL DEFAULT 'unverified',
  confirmed_at REAL,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS acct_ident_gid ON account_identities(global_account_id);

CREATE TABLE IF NOT EXISTS global_accounts (
  global_account_id TEXT PRIMARY KEY,
  display_slug TEXT NOT NULL,
  org_hash TEXT,
  account_hash TEXT,
  email_hash TEXT,
  billing_type TEXT,
  priority INTEGER NOT NULL DEFAULT 99,
  five_hour_applicable INTEGER NOT NULL DEFAULT 1,
  verification_level TEXT NOT NULL DEFAULT 'unverified',
  version INTEGER NOT NULL DEFAULT 1,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS global_windows (
  global_account_id TEXT NOT NULL,
  window_name TEXT NOT NULL,
  scope_id TEXT NOT NULL DEFAULT '',
  pct REAL,
  resets_at REAL,
  reset_generation INTEGER NOT NULL DEFAULT 0,
  status TEXT,
  observed_at REAL NOT NULL,
  confidence REAL NOT NULL DEFAULT 1.0,
  burn_rate REAL,
  source_machine TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(global_account_id, window_name, scope_id)
);

CREATE TABLE IF NOT EXISTS global_model_capabilities (
  global_account_id TEXT NOT NULL,
  model_family TEXT NOT NULL,
  state TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  resets_at REAL,
  observed_at REAL NOT NULL,
  scope_id TEXT,
  source_machine TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(global_account_id, model_family)
);

CREATE TABLE IF NOT EXISTS global_reservations (
  reservation_id TEXT PRIMARY KEY,
  idempotency_key TEXT,
  global_account_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  session_id TEXT,
  model TEXT,
  estimated_cost_pct REAL NOT NULL DEFAULT 3.0,
  fencing_token INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL DEFAULT 'active',
  created_at REAL NOT NULL,
  renewed_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS gres_active_idx ON global_reservations(state, expires_at);
CREATE INDEX IF NOT EXISTS gres_acct_idx ON global_reservations(global_account_id, state);

CREATE TABLE IF NOT EXISTS sync_outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  op_id TEXT UNIQUE NOT NULL,
  event_type TEXT NOT NULL,
  urgency TEXT NOT NULL DEFAULT 'batched',
  payload_json TEXT NOT NULL,
  created_at REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at REAL NOT NULL DEFAULT 0,
  acked_at REAL,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_pending_idx ON sync_outbox(acked_at, urgency, next_retry_at, id);

CREATE TABLE IF NOT EXISTS cloud_devices (
  device_id TEXT PRIMARY KEY,
  machine_id TEXT UNIQUE NOT NULL,
  hostname TEXT NOT NULL,
  platform TEXT NOT NULL,
  enrolled_at REAL,
  last_seen REAL,
  revoked_at REAL,
  app_version TEXT,
  connected INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS cloud_profile_bindings (
  machine_id TEXT NOT NULL,
  local_profile TEXT NOT NULL,
  global_account_id TEXT NOT NULL,
  auth_status TEXT NOT NULL DEFAULT 'unknown',
  auth_kind TEXT NOT NULL DEFAULT 'unknown',
  updated_at REAL,
  PRIMARY KEY(machine_id, local_profile)
);
CREATE INDEX IF NOT EXISTS cpb_gid_idx ON cloud_profile_bindings(global_account_id);

CREATE TABLE IF NOT EXISTS analytics_daily_rollup (
  day TEXT NOT NULL,
  global_account_id TEXT NOT NULL,
  model TEXT NOT NULL DEFAULT '',
  machine_id TEXT NOT NULL DEFAULT '',
  project_hash TEXT NOT NULL DEFAULT '',
  responses INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_creation INTEGER NOT NULL DEFAULT 0,
  cache_read INTEGER NOT NULL DEFAULT 0,
  cache_5m INTEGER NOT NULL DEFAULT 0,
  cache_1h INTEGER NOT NULL DEFAULT 0,
  thinking_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0.0,
  PRIMARY KEY(day, global_account_id, model, machine_id, project_hash)
);
CREATE INDEX IF NOT EXISTS adr_day_idx ON analytics_daily_rollup(day);

PRAGMA user_version=3;
"""

_V2_TO_V3_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "messages": (("global_account_id", "TEXT"),),
    "events": (("global_account_id", "TEXT"),),
    "switches": (("from_global_id", "TEXT"), ("to_global_id", "TEXT")),
    "quota_samples": (("global_account_id", "TEXT"),),
    "leases": (("global_account_id", "TEXT"),),
}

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


def v2_backup_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "activity.sqlite3.v2.bak"


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _copy_backup_once(db_file: pathlib.Path, bak: pathlib.Path) -> None:
    if db_file.is_file() and not bak.exists():
        tmp_bak = bak.with_suffix(".bak.tmp")
        with contextlib.suppress(OSError):
            shutil.copy2(db_file, tmp_bak)
            secure_chmod(tmp_bak, 0o600)
            os.replace(tmp_bak, bak)
            secure_chmod(bak, 0o600)


def _migrate_v1_to_v2(db: sqlite3.Connection, db_file: pathlib.Path, home: pathlib.Path) -> None:
    """Losslessly upgrade a v0.5.0 schema v1 database to v2 after taking a 0600 backup."""
    _copy_backup_once(db_file, v1_backup_path(home))
    mid = machine_id(home)
    for table, additions in _V1_TO_V2_COLUMNS.items():
        existing = _table_columns(db, table)
        for col, ctype in additions:
            if col not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}")

    db.executescript(SCHEMA_V2)
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', '2')")
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_from_v1_at', ?)",
        (str(time.time()),),
    )
    db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('machine_id', ?)", (mid,))


def _migrate_v2_to_v3(db: sqlite3.Connection, db_file: pathlib.Path, home: pathlib.Path) -> None:
    """Losslessly upgrade a v1.0.0 schema v2 database to v3 after taking a 0600 backup."""
    _copy_backup_once(db_file, v2_backup_path(home))
    mid = machine_id(home)
    for table, additions in _V2_TO_V3_COLUMNS.items():
        existing = _table_columns(db, table)
        for col, ctype in additions:
            if col not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}")

    db.executescript(SCHEMA_V3_ADDITIONS)
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),))
    db.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES('migrated_from_v2_at', ?)",
        (str(time.time()),),
    )
    db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('machine_id', ?)", (mid,))


def _has_v1_tables(db: sqlite3.Connection) -> bool:
    """True when an existing v0.5.0 DB has v1 tables with PRAGMA user_version == 0."""
    row = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
    return row is not None


_SCHEMA_INIT_LOCK = threading.Lock()


def _ensure_schema(db: sqlite3.Connection, db_file: pathlib.Path, base: pathlib.Path, home: pathlib.Path | None) -> None:
    """Serialize one-time schema initialization / v1->v2->v3 migration across threads and processes."""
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
        eff_home = home or base.parent.parent
        if version == 0 and not _has_v1_tables(db):
            db.executescript(SCHEMA_V2)
            for table, additions in _V2_TO_V3_COLUMNS.items():
                existing = _table_columns(db, table)
                for col, ctype in additions:
                    if col not in existing:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}")
            db.executescript(SCHEMA_V3_ADDITIONS)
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
            if version in (0, 1):
                _migrate_v1_to_v2(db, db_file, eff_home)
                version = 2
            if version == 2:
                _migrate_v2_to_v3(db, db_file, eff_home)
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


def rollback_v3_to_v2(home: pathlib.Path | None) -> pathlib.Path:
    """Restore the pre-migration v1.0.0 schema v2 database backup cleanly."""
    bak = v2_backup_path(home)
    if not bak.is_file():
        raise StorageError(f"No v2 backup found at {bak}")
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
    global_account_id: str | None = None,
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
            at, account, global_account_id, model, session, project, outcome, reason,
            first_ms, total_ms, attempts, delivered, acceptance, auth_source,
            machine_id, request_class, prompt_id, agent_id, thinking_continuity,
            output_tok_s, op_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ts,
            account,
            global_account_id,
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
    db.execute("DELETE FROM global_reservations WHERE state != 'active' AND expires_at < ?", (now - 86400,))
    db.execute(
        "DELETE FROM sync_outbox WHERE acked_at IS NOT NULL AND id <= COALESCE("
        "(SELECT id FROM sync_outbox WHERE acked_at IS NOT NULL ORDER BY id DESC LIMIT 1 OFFSET ?), 0)",
        (MAX_OUTBOX_ACKED,),
    )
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
    global_account_id: str | None = None,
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
            key, at, account, global_account_id, model, session, project,
            input, output, creation, reads,
            cache_5m, cache_1h, thinking,
            machine_id, source, pricing_version, cost_usd
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(key) DO UPDATE SET
            account=coalesce(messages.account, excluded.account),
            global_account_id=coalesce(excluded.global_account_id, messages.global_account_id),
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
            global_account_id,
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
    global_account_id: str | None = None,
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
        """INSERT OR IGNORE INTO quota_samples(at, account, global_account_id, window, pct, resets, machine_id, op_id)
        VALUES(?,?,?,?,?,?,?,?)""",
        (ts, account, global_account_id, window, pct, resets, machine, oid),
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
    from_global_id: str | None = None,
    to_global_id: str | None = None,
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
            at, session, slot, from_account, to_account, from_global_id, to_global_id,
            model, trigger, reason,
            policy, score_delta, recovery_ms, thinking_continuity, machine_id, op_id
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            ts,
            session,
            slot,
            from_account,
            to_account,
            from_global_id,
            to_global_id,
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
    global_account_id: str | None = None,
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
        """INSERT INTO leases(account, global_account_id, until, lease_id, session, model, machine_id, updated_at)
        VALUES(?,?,?,?,?,?,?,?)""",
        (account, global_account_id, ts + ttl, lid, session, model, machine, ts),
    )
    return lid


def release_lease(db: sqlite3.Connection, lease_id: str) -> None:
    db.execute("DELETE FROM leases WHERE lease_id = ?", (lease_id,))


# ---------------------------------------------------------------------------
# Schema v3: Global Account Identity, Reconciled Quota, Reservations & Outbox
# ---------------------------------------------------------------------------


def get_sync_state(db: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row is not None and row["value"] is not None else default


def set_sync_state(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES(?, ?)", (key, str(value)))


def upsert_account_identity(
    db: sqlite3.Connection,
    ident: Any,
    *,
    priority: int = 99,
    five_hour_applicable: bool = True,
    now: float | None = None,
) -> None:
    """Persist local profile -> global account mapping and update ``global_accounts``."""
    ts = time.time() if now is None else now
    db.execute(
        """INSERT INTO account_identities(
            local_profile, global_account_id, display_slug, org_hash, account_hash,
            email_hash, quota_scope_id, billing_type, rate_limit_tier,
            verification_level, confirmed_at, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(local_profile) DO UPDATE SET
            global_account_id=excluded.global_account_id,
            display_slug=excluded.display_slug,
            org_hash=coalesce(excluded.org_hash, account_identities.org_hash),
            account_hash=coalesce(excluded.account_hash, account_identities.account_hash),
            email_hash=coalesce(excluded.email_hash, account_identities.email_hash),
            quota_scope_id=coalesce(excluded.quota_scope_id, account_identities.quota_scope_id),
            billing_type=coalesce(excluded.billing_type, account_identities.billing_type),
            rate_limit_tier=coalesce(excluded.rate_limit_tier, account_identities.rate_limit_tier),
            verification_level=excluded.verification_level,
            confirmed_at=coalesce(excluded.confirmed_at, account_identities.confirmed_at),
            updated_at=excluded.updated_at""",
        (
            ident.local_profile,
            ident.global_account_id,
            ident.display_slug,
            ident.org_hash,
            ident.account_hash,
            ident.email_hash,
            ident.quota_scope_id,
            ident.billing_type,
            ident.rate_limit_tier,
            ident.verification_level,
            ident.confirmed_at,
            ts,
        ),
    )
    upsert_global_account(
        db,
        global_account_id=ident.global_account_id,
        display_slug=ident.display_slug,
        org_hash=ident.org_hash,
        account_hash=ident.account_hash,
        email_hash=ident.email_hash,
        billing_type=ident.billing_type,
        priority=priority,
        five_hour_applicable=five_hour_applicable,
        verification_level=ident.verification_level,
        now=ts,
    )


def upsert_global_account(
    db: sqlite3.Connection,
    *,
    global_account_id: str,
    display_slug: str,
    org_hash: str | None = None,
    account_hash: str | None = None,
    email_hash: str | None = None,
    billing_type: str | None = None,
    priority: int = 99,
    five_hour_applicable: bool = True,
    verification_level: str = "unverified",
    version: int | None = None,
    now: float | None = None,
) -> bool:
    """Upsert canonical global account metadata; refuses conflicting verified org hashes."""
    ts = time.time() if now is None else now
    ex = db.execute(
        "SELECT org_hash, version FROM global_accounts WHERE global_account_id=?",
        (global_account_id,),
    ).fetchone()
    if ex is not None and ex["org_hash"] and org_hash and str(ex["org_hash"]) != org_hash:
        return False
    next_ver = version if version is not None else (int(ex["version"] or 1) + 1 if ex else 1)
    db.execute(
        """INSERT INTO global_accounts(
            global_account_id, display_slug, org_hash, account_hash, email_hash,
            billing_type, priority, five_hour_applicable, verification_level, version, updated_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(global_account_id) DO UPDATE SET
            display_slug=coalesce(nullif(excluded.display_slug, ''), global_accounts.display_slug),
            org_hash=coalesce(excluded.org_hash, global_accounts.org_hash),
            account_hash=coalesce(excluded.account_hash, global_accounts.account_hash),
            email_hash=coalesce(excluded.email_hash, global_accounts.email_hash),
            billing_type=coalesce(excluded.billing_type, global_accounts.billing_type),
            priority=excluded.priority,
            five_hour_applicable=excluded.five_hour_applicable,
            verification_level=CASE
              WHEN global_accounts.verification_level='verified' THEN 'verified'
              WHEN excluded.verification_level='verified' THEN 'verified'
              WHEN excluded.verification_level='confirmed' THEN 'confirmed'
              ELSE excluded.verification_level
            END,
            version=max(global_accounts.version, excluded.version),
            updated_at=max(coalesce(global_accounts.updated_at, 0), excluded.updated_at)""",
        (
            global_account_id,
            display_slug or global_account_id,
            org_hash,
            account_hash,
            email_hash,
            billing_type,
            int(priority),
            int(bool(five_hour_applicable)),
            verification_level,
            next_ver,
            ts,
        ),
    )
    return True


def _row_to_global_window(row: sqlite3.Row) -> QuotaWindowState:
    return QuotaWindowState(
        global_account_id=str(row["global_account_id"]),
        window_name=str(row["window_name"]),
        scope_id=str(row["scope_id"] or ""),
        pct=float(row["pct"]) if row["pct"] is not None else None,
        resets_at=float(row["resets_at"]) if row["resets_at"] is not None else None,
        reset_generation=int(row["reset_generation"] or compute_reset_generation(row["resets_at"])),
        status=str(row["status"]) if row["status"] is not None else None,
        observed_at=float(row["observed_at"] or 0.0),
        confidence=float(row["confidence"] if row["confidence"] is not None else 1.0),
        burn_rate=float(row["burn_rate"]) if row["burn_rate"] is not None else None,
        source_machine=str(row["source_machine"] or ""),
        version=int(row["version"] or 1),
    )


def upsert_global_window(
    db: sqlite3.Connection,
    *,
    global_account_id: str,
    window_name: str,
    scope_id: str = "",
    pct: float | None,
    resets_at: float | None = None,
    status: str | None = None,
    observed_at: float | None = None,
    confidence: float = 1.0,
    burn_rate: float | None = None,
    source_machine: str = "",
    now: float | None = None,
) -> ReconcileOutcome:
    """Reconcile and persist a provider quota window keyed by ``global_account_id``."""
    scope = scope_id or ""
    row = db.execute(
        "SELECT * FROM global_windows WHERE global_account_id=? AND window_name=? AND scope_id=?",
        (global_account_id, window_name, scope),
    ).fetchone()
    existing = _row_to_global_window(row) if row is not None else None
    outcome = reconcile_quota_window(
        existing,
        global_account_id=global_account_id,
        window_name=window_name,
        scope_id=scope,
        pct=pct,
        resets_at=resets_at,
        status=status,
        observed_at=observed_at,
        confidence=confidence,
        burn_rate=burn_rate,
        source_machine=source_machine,
        now=now,
    )
    if outcome.accepted:
        w = outcome.window
        db.execute(
            """INSERT INTO global_windows(
                global_account_id, window_name, scope_id, pct, resets_at, reset_generation,
                status, observed_at, confidence, burn_rate, source_machine, version
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(global_account_id, window_name, scope_id) DO UPDATE SET
                pct=excluded.pct,
                resets_at=excluded.resets_at,
                reset_generation=excluded.reset_generation,
                status=excluded.status,
                observed_at=excluded.observed_at,
                confidence=excluded.confidence,
                burn_rate=excluded.burn_rate,
                source_machine=excluded.source_machine,
                version=excluded.version""",
            (
                w.global_account_id,
                w.window_name,
                w.scope_id,
                w.pct,
                w.resets_at,
                w.reset_generation,
                w.status,
                w.observed_at,
                w.confidence,
                w.burn_rate,
                w.source_machine,
                w.version,
            ),
        )
    return outcome


def get_global_windows(
    db: sqlite3.Connection,
    *,
    global_account_id: str | None = None,
) -> list[QuotaWindowState]:
    if global_account_id is not None:
        rows = db.execute(
            "SELECT * FROM global_windows WHERE global_account_id=?",
            (global_account_id,),
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM global_windows").fetchall()
    return [_row_to_global_window(r) for r in rows]


def upsert_global_model_capability(
    db: sqlite3.Connection,
    *,
    global_account_id: str,
    model_family: str,
    state: str,
    reason: str = "",
    resets_at: float | None = None,
    observed_at: float | None = None,
    scope_id: str | None = None,
    source_machine: str = "",
    version: int | None = None,
) -> bool:
    """Upsert model-specific capability keyed by ``(global_account_id, model_family)``."""
    ts = time.time() if observed_at is None else float(observed_at)
    prev = db.execute(
        "SELECT observed_at, version FROM global_model_capabilities WHERE global_account_id=? AND model_family=?",
        (global_account_id, model_family),
    ).fetchone()
    if prev is not None and float(prev["observed_at"] or 0.0) > ts + 5.0:
        return False
    next_ver = version if version is not None else (int(prev["version"] or 1) + 1 if prev else 1)
    db.execute(
        """INSERT INTO global_model_capabilities(
            global_account_id, model_family, state, reason, resets_at,
            observed_at, scope_id, source_machine, version
        ) VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(global_account_id, model_family) DO UPDATE SET
            state=excluded.state,
            reason=excluded.reason,
            resets_at=excluded.resets_at,
            observed_at=excluded.observed_at,
            scope_id=coalesce(excluded.scope_id, global_model_capabilities.scope_id),
            source_machine=excluded.source_machine,
            version=max(global_model_capabilities.version, excluded.version)""",
        (
            global_account_id,
            model_family,
            state,
            reason,
            resets_at,
            ts,
            scope_id,
            source_machine,
            next_ver,
        ),
    )
    return True


def upsert_global_reservation(
    db: sqlite3.Connection,
    *,
    reservation_id: str,
    global_account_id: str,
    machine_id: str,
    expires_at: float,
    fencing_token: int = 0,
    estimated_cost_pct: float = 3.0,
    idempotency_key: str | None = None,
    session_id: str | None = None,
    model: str | None = None,
    state: str = "active",
    created_at: float | None = None,
    renewed_at: float | None = None,
) -> None:
    ts = time.time()
    c_at = ts if created_at is None else float(created_at)
    r_at = ts if renewed_at is None else float(renewed_at)
    db.execute(
        """INSERT INTO global_reservations(
            reservation_id, idempotency_key, global_account_id, machine_id, session_id,
            model, estimated_cost_pct, fencing_token, state, created_at, renewed_at, expires_at
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(reservation_id) DO UPDATE SET
            state=excluded.state,
            fencing_token=max(global_reservations.fencing_token, excluded.fencing_token),
            renewed_at=max(global_reservations.renewed_at, excluded.renewed_at),
            expires_at=excluded.expires_at""",
        (
            reservation_id,
            idempotency_key,
            global_account_id,
            machine_id,
            session_id,
            model,
            float(estimated_cost_pct),
            int(fencing_token),
            state,
            c_at,
            r_at,
            float(expires_at),
        ),
    )


def release_global_reservation(
    db: sqlite3.Connection,
    reservation_id: str,
    *,
    now: float | None = None,
) -> None:
    ts = time.time() if now is None else now
    db.execute(
        "UPDATE global_reservations SET state='released', expires_at=? WHERE reservation_id=?",
        (ts, reservation_id),
    )


def active_global_reservations(
    db: sqlite3.Connection,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    ts = time.time() if now is None else now
    return [
        dict(r)
        for r in db.execute(
            "SELECT * FROM global_reservations WHERE state='active' AND expires_at > ? ORDER BY created_at ASC",
            (ts,),
        ).fetchall()
    ]


def enqueue_outbox(
    db: sqlite3.Connection,
    event_type: str,
    payload: dict[str, Any],
    *,
    urgency: str = "batched",
    op_id: str | None = None,
    now: float | None = None,
) -> str:
    """Validate against the outbound privacy firewall and durably enqueue a cloud sync event."""
    assert_cloud_payload_clean(payload)
    ts = time.time() if now is None else now
    oid = op_id or f"op-{uuid.uuid4().hex[:16]}"
    eff_urg = "immediate" if urgency == "immediate" else "batched"
    db.execute(
        """INSERT OR IGNORE INTO sync_outbox(
            op_id, event_type, urgency, payload_json, created_at, attempts, next_retry_at
        ) VALUES(?,?,?,?,?,0,0)""",
        (oid, event_type, eff_urg, json.dumps(payload, separators=(",", ":"), sort_keys=True), ts),
    )
    return oid


def pending_outbox(
    db: sqlite3.Connection,
    *,
    limit: int = 100,
    urgency: str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    ts = time.time() if now is None else now
    if urgency in ("immediate", "batched"):
        rows = db.execute(
            """SELECT id, op_id, event_type, urgency, payload_json, created_at, attempts
               FROM sync_outbox
               WHERE acked_at IS NULL AND urgency=? AND next_retry_at <= ?
               ORDER BY id ASC LIMIT ?""",
            (urgency, ts, limit),
        ).fetchall()
    else:
        rows = db.execute(
            """SELECT id, op_id, event_type, urgency, payload_json, created_at, attempts
               FROM sync_outbox
               WHERE acked_at IS NULL AND next_retry_at <= ?
               ORDER BY CASE urgency WHEN 'immediate' THEN 0 ELSE 1 END, id ASC
               LIMIT ?""",
            (ts, limit),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        out.append(
            {
                "id": int(r["id"]),
                "op_id": str(r["op_id"]),
                "event_type": str(r["event_type"]),
                "urgency": str(r["urgency"]),
                "payload": json.loads(str(r["payload_json"])),
                "created_at": float(r["created_at"]),
                "attempts": int(r["attempts"]),
            }
        )
    return out


def ack_outbox(db: sqlite3.Connection, op_ids: list[str], *, now: float | None = None) -> int:
    if not op_ids:
        return 0
    ts = time.time() if now is None else now
    marks = ",".join("?" for _ in op_ids)
    cur = db.execute(
        f"UPDATE sync_outbox SET acked_at=?, last_error=NULL WHERE op_id IN ({marks}) AND acked_at IS NULL",
        (ts, *op_ids),
    )
    return int(cur.rowcount or 0)


def nack_outbox(
    db: sqlite3.Connection,
    op_ids: list[str],
    error: str,
    *,
    backoff_base: float = 2.0,
    now: float | None = None,
) -> None:
    if not op_ids:
        return
    ts = time.time() if now is None else now
    err = str(error)[:240]
    for oid in op_ids:
        row = db.execute("SELECT attempts FROM sync_outbox WHERE op_id=?", (oid,)).fetchone()
        att = int(row["attempts"]) + 1 if row else 1
        delay = min(300.0, backoff_base * (2 ** min(att, 8)))
        db.execute(
            "UPDATE sync_outbox SET attempts=?, next_retry_at=?, last_error=? WHERE op_id=?",
            (att, ts + delay, err, oid),
        )


def outbox_stats(db: sqlite3.Connection, *, now: float | None = None) -> dict[str, int]:
    ts = time.time() if now is None else now
    pend_imm = int(
        db.execute("SELECT count(*) FROM sync_outbox WHERE acked_at IS NULL AND urgency='immediate'").fetchone()[0]
    )
    pend_bat = int(
        db.execute("SELECT count(*) FROM sync_outbox WHERE acked_at IS NULL AND urgency='batched'").fetchone()[0]
    )
    ready = int(
        db.execute("SELECT count(*) FROM sync_outbox WHERE acked_at IS NULL AND next_retry_at <= ?", (ts,)).fetchone()[0]
    )
    acked = int(db.execute("SELECT count(*) FROM sync_outbox WHERE acked_at IS NOT NULL").fetchone()[0])
    failed = int(
        db.execute("SELECT count(*) FROM sync_outbox WHERE acked_at IS NULL AND last_error IS NOT NULL").fetchone()[0]
    )
    return {
        "pending_immediate": pend_imm,
        "pending_batched": pend_bat,
        "pending_total": pend_imm + pend_bat,
        "ready": ready,
        "acked": acked,
        "failed": failed,
    }


def upsert_cloud_device(
    db: sqlite3.Connection,
    *,
    device_id: str,
    machine_id: str,
    hostname: str,
    platform: str,
    enrolled_at: float | None = None,
    last_seen: float | None = None,
    revoked_at: float | None = None,
    app_version: str = "",
    connected: bool = False,
) -> None:
    db.execute(
        """INSERT INTO cloud_devices(
            device_id, machine_id, hostname, platform, enrolled_at, last_seen,
            revoked_at, app_version, connected
        ) VALUES(?,?,?,?,?,?,?,?,?)
        ON CONFLICT(machine_id) DO UPDATE SET
            device_id=excluded.device_id,
            hostname=coalesce(nullif(excluded.hostname, ''), cloud_devices.hostname),
            platform=coalesce(nullif(excluded.platform, ''), cloud_devices.platform),
            enrolled_at=coalesce(excluded.enrolled_at, cloud_devices.enrolled_at),
            last_seen=max(coalesce(cloud_devices.last_seen, 0), coalesce(excluded.last_seen, 0)),
            revoked_at=excluded.revoked_at,
            app_version=coalesce(nullif(excluded.app_version, ''), cloud_devices.app_version),
            connected=excluded.connected""",
        (
            device_id,
            machine_id,
            hostname,
            platform,
            enrolled_at,
            last_seen,
            revoked_at,
            app_version,
            int(bool(connected)),
        ),
    )


def list_cloud_devices(db: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in db.execute(
            "SELECT * FROM cloud_devices ORDER BY connected DESC, coalesce(last_seen, 0) DESC"
        ).fetchall()
    ]


def upsert_cloud_profile_binding(
    db: sqlite3.Connection,
    *,
    machine_id: str,
    local_profile: str,
    global_account_id: str,
    auth_status: str = "unknown",
    auth_kind: str = "unknown",
    updated_at: float | None = None,
) -> None:
    ts = time.time() if updated_at is None else float(updated_at)
    db.execute(
        """INSERT INTO cloud_profile_bindings(
            machine_id, local_profile, global_account_id, auth_status, auth_kind, updated_at
        ) VALUES(?,?,?,?,?,?)
        ON CONFLICT(machine_id, local_profile) DO UPDATE SET
            global_account_id=excluded.global_account_id,
            auth_status=excluded.auth_status,
            auth_kind=coalesce(nullif(excluded.auth_kind, ''), cloud_profile_bindings.auth_kind),
            updated_at=max(coalesce(cloud_profile_bindings.updated_at, 0), excluded.updated_at)""",
        (machine_id, local_profile, global_account_id, auth_status, auth_kind, ts),
    )


def upsert_daily_rollup(db: sqlite3.Connection, row: dict[str, Any]) -> None:
    """Replace/upsert a compacted daily analytics bucket from the cloud coordinator."""
    db.execute(
        """INSERT INTO analytics_daily_rollup(
            day, global_account_id, model, machine_id, project_hash,
            responses, input_tokens, output_tokens, cache_creation, cache_read,
            cache_5m, cache_1h, thinking_tokens, cost_usd
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(day, global_account_id, model, machine_id, project_hash) DO UPDATE SET
            responses=max(analytics_daily_rollup.responses, excluded.responses),
            input_tokens=max(analytics_daily_rollup.input_tokens, excluded.input_tokens),
            output_tokens=max(analytics_daily_rollup.output_tokens, excluded.output_tokens),
            cache_creation=max(analytics_daily_rollup.cache_creation, excluded.cache_creation),
            cache_read=max(analytics_daily_rollup.cache_read, excluded.cache_read),
            cache_5m=max(analytics_daily_rollup.cache_5m, excluded.cache_5m),
            cache_1h=max(analytics_daily_rollup.cache_1h, excluded.cache_1h),
            thinking_tokens=max(analytics_daily_rollup.thinking_tokens, excluded.thinking_tokens),
            cost_usd=max(analytics_daily_rollup.cost_usd, excluded.cost_usd)""",
        (
            str(row.get("day") or ""),
            str(row.get("global_account_id") or "unknown"),
            str(row.get("model") or ""),
            str(row.get("machine_id") or ""),
            str(row.get("project_hash") or ""),
            int(row.get("responses") or 0),
            int(row.get("input_tokens") or 0),
            int(row.get("output_tokens") or 0),
            int(row.get("cache_creation") or 0),
            int(row.get("cache_read") or 0),
            int(row.get("cache_5m") or 0),
            int(row.get("cache_1h") or 0),
            int(row.get("thinking_tokens") or 0),
            float(row.get("cost_usd") or 0.0),
        ),
    )


def apply_cloud_event(
    db: sqlite3.Connection,
    ev: dict[str, Any],
    *,
    local_machine_id: str,
    local_profile_by_gid: dict[str, str] | None = None,
    now: float | None = None,
) -> bool:
    """Apply a single coordinator broadcast/catch-up event idempotently into local SQLite."""
    ts = time.time() if now is None else now
    op_id = str(ev.get("op_id") or "")
    if op_id:
        seen = db.execute("SELECT 1 FROM sync_applied WHERE op_id=?", (op_id,)).fetchone()
        if seen is not None:
            return False

    etype = str(ev.get("event_type") or "")
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    src_mid = str(ev.get("machine_id") or p.get("machine_id") or p.get("source_machine") or "")
    gid = str(ev.get("global_account_id") or p.get("global_account_id") or "")
    g2l = local_profile_by_gid or {}

    if etype == "account_identity" and gid:
        upsert_global_account(
            db,
            global_account_id=gid,
            display_slug=str(p.get("display_slug") or p.get("local_profile") or gid),
            org_hash=p.get("org_hash"),
            account_hash=p.get("account_hash"),
            email_hash=p.get("email_hash"),
            billing_type=p.get("billing_type"),
            priority=int(p.get("priority", 99)),
            five_hour_applicable=bool(p.get("five_hour_applicable", True)),
            verification_level=str(p.get("verification_level") or "unverified"),
            now=ts,
        )
        if isinstance(p.get("local_profile"), str) and p["local_profile"] and src_mid:
            upsert_cloud_profile_binding(
                db,
                machine_id=src_mid,
                local_profile=str(p["local_profile"]),
                global_account_id=gid,
                auth_status=str(p.get("auth_status") or "healthy"),
                auth_kind=str(p.get("auth_kind") or "setup-token"),
                updated_at=ts,
            )

    elif etype == "profile_auth" and gid and p.get("local_profile") and src_mid:
        upsert_cloud_profile_binding(
            db,
            machine_id=src_mid,
            local_profile=str(p["local_profile"]),
            global_account_id=gid,
            auth_status=str(p.get("auth_status") or "unknown"),
            auth_kind=str(p.get("auth_kind") or "unknown"),
            updated_at=ts,
        )

    elif etype == "quota_observation" and gid and p.get("window_name"):
        upsert_global_window(
            db,
            global_account_id=gid,
            window_name=str(p["window_name"]),
            scope_id=str(p.get("scope_id") or ""),
            pct=float(p["pct"]) if p.get("pct") is not None else None,
            resets_at=float(p["resets_at"]) if p.get("resets_at") is not None else None,
            status=str(p["status"]) if p.get("status") is not None else None,
            observed_at=float(p.get("observed_at") or ev.get("server_ts") or ts),
            confidence=float(p.get("confidence") if p.get("confidence") is not None else 1.0),
            burn_rate=float(p["burn_rate"]) if p.get("burn_rate") is not None else None,
            source_machine=src_mid,
            now=ts,
        )

    elif etype == "model_capability" and gid and p.get("model_family"):
        upsert_global_model_capability(
            db,
            global_account_id=gid,
            model_family=str(p["model_family"]),
            state=str(p.get("state") or "unknown"),
            reason=str(p.get("reason") or ""),
            resets_at=float(p["resets_at"]) if p.get("resets_at") is not None else None,
            observed_at=float(p.get("observed_at") or ev.get("server_ts") or ts),
            scope_id=p.get("scope_id"),
            source_machine=src_mid,
        )
        local_prof = g2l.get(gid)
        if local_prof:
            upsert_model_capability(
                db,
                account=local_prof,
                model_family=str(p["model_family"]),
                state=str(p.get("state") or "unknown"),
                reason=str(p.get("reason") or ""),
                resets_at=float(p["resets_at"]) if p.get("resets_at") is not None else None,
                seen=float(p.get("observed_at") or ev.get("server_ts") or ts),
                source="cloud",
                scope_id=p.get("scope_id"),
                machine=src_mid,
            )

    elif etype == "reservation_acquired" and p.get("reservation_id"):
        upsert_global_reservation(
            db,
            reservation_id=str(p["reservation_id"]),
            idempotency_key=p.get("idempotency_key"),
            global_account_id=str(p.get("global_account_id") or gid),
            machine_id=str(p.get("machine_id") or src_mid),
            session_id=p.get("session_id"),
            model=p.get("model"),
            estimated_cost_pct=float(p.get("estimated_cost_pct", 3.0)),
            fencing_token=int(p.get("fencing_token", 0)),
            state=str(p.get("state") or "active"),
            created_at=float(p.get("created_at") or ts),
            renewed_at=float(p.get("renewed_at") or ts),
            expires_at=float(p.get("expires_at") or ts + 45.0),
        )

    elif etype == "reservation_released" and p.get("reservation_id"):
        release_global_reservation(db, str(p["reservation_id"]), now=ts)

    elif etype == "analytics_message" and p.get("msg_key"):
        local_prof = g2l.get(gid) or gid or str(p.get("account") or "unknown")
        record_message(
            db,
            message_id=str(p["msg_key"]),
            key_is_hashed=True,
            account=local_prof,
            global_account_id=gid or None,
            model=p.get("model"),
            session=p.get("session_id"),
            project=p.get("project_hash"),
            input_tokens=int(p.get("input_tokens") or 0),
            output_tokens=int(p.get("output_tokens") or 0),
            cache_creation_tokens=int(p.get("cache_creation") or 0),
            cache_read_tokens=int(p.get("cache_read") or 0),
            cache_5m_tokens=int(p.get("cache_5m") or 0),
            cache_1h_tokens=int(p.get("cache_1h") or 0),
            thinking_tokens=int(p.get("thinking_tokens") or 0),
            machine=str(p.get("machine_id") or src_mid),
            source=str(p.get("source") or "cloud"),
            now=float(p.get("at") or ev.get("server_ts") or ts),
        )

    elif etype == "analytics_event" and op_id:
        local_prof = g2l.get(gid) or gid or None
        event(
            db,
            str(p.get("outcome") or "unknown"),
            account=local_prof,
            global_account_id=gid or None,
            model=p.get("model"),
            session=p.get("session_id"),
            project=p.get("project_hash"),
            reason=p.get("reason"),
            first_ms=float(p["first_ms"]) if p.get("first_ms") is not None else None,
            total_ms=float(p["total_ms"]) if p.get("total_ms") is not None else None,
            output_tok_s=float(p["output_tok_s"]) if p.get("output_tok_s") is not None else None,
            request_class=p.get("request_class"),
            thinking_continuity=p.get("thinking_continuity"),
            machine=str(p.get("machine_id") or src_mid),
            op_id=op_id,
            now=float(p.get("at") or ev.get("server_ts") or ts),
        )

    elif etype == "switch_event":
        to_gid = str(p.get("to_global_id") or gid)
        from_gid = str(p["from_global_id"]) if p.get("from_global_id") else None
        if to_gid:
            record_switch_event(
                db,
                from_account=g2l.get(from_gid, from_gid) if from_gid else None,
                to_account=g2l.get(to_gid, to_gid),
                from_global_id=from_gid,
                to_global_id=to_gid,
                session=p.get("session_id"),
                model=p.get("model"),
                trigger=str(p.get("trigger") or "auto"),
                reason=str(p.get("reason") or ""),
                policy=p.get("policy"),
                recovery_ms=float(p["recovery_ms"]) if p.get("recovery_ms") is not None else None,
                thinking_continuity=p.get("thinking_continuity"),
                machine=str(p.get("machine_id") or src_mid),
                op_id=op_id or None,
                at=float(p.get("at") or ev.get("server_ts") or ts),
            )

    elif etype == "preference" and p.get("key"):
        k = str(p["key"])
        hlc = str(p.get("hlc") or "")
        ex = db.execute("SELECT hlc FROM preferences WHERE key=?", (k,)).fetchone()
        if ex is None or str(ex["hlc"] or "") < hlc:
            db.execute(
                "INSERT OR REPLACE INTO preferences(key, value, hlc, machine_id) VALUES(?,?,?,?)",
                (k, str(p.get("value", "")), hlc, src_mid),
            )

    if op_id:
        db.execute("INSERT OR IGNORE INTO sync_applied(op_id, applied_at) VALUES(?, ?)", (op_id, ts))
    seq = ev.get("seq")
    if isinstance(seq, int) and seq > 0:
        cur_seq = int(get_sync_state(db, "cloud_last_seq", "0") or "0")
        if seq > cur_seq:
            set_sync_state(db, "cloud_last_seq", str(seq))
    return True


def apply_cloud_snapshot(
    db: sqlite3.Connection,
    snapshot: dict[str, Any],
    *,
    local_machine_id: str,
    local_profile_by_gid: dict[str, str] | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Hydrate local SQLite from a coordinator compact snapshot atomically."""
    ts = time.time() if now is None else now
    g2l = local_profile_by_gid or {}
    counts = {
        "devices": 0,
        "global_accounts": 0,
        "bindings": 0,
        "windows": 0,
        "capabilities": 0,
        "reservations": 0,
        "messages": 0,
        "rollups": 0,
        "switches": 0,
    }

    for d in snapshot.get("devices") or []:
        if not isinstance(d, dict) or not d.get("machine_id"):
            continue
        upsert_cloud_device(
            db,
            device_id=str(d.get("device_id") or d["machine_id"]),
            machine_id=str(d["machine_id"]),
            hostname=str(d.get("hostname") or "unknown"),
            platform=str(d.get("platform") or "unknown"),
            enrolled_at=d.get("enrolled_at"),
            last_seen=d.get("last_seen"),
            revoked_at=d.get("revoked_at"),
            app_version=str(d.get("app_version") or ""),
            connected=bool(d.get("connected")),
        )
        counts["devices"] += 1

    for g in snapshot.get("global_accounts") or []:
        if not isinstance(g, dict) or not g.get("global_account_id"):
            continue
        upsert_global_account(
            db,
            global_account_id=str(g["global_account_id"]),
            display_slug=str(g.get("display_slug") or g["global_account_id"]),
            org_hash=g.get("org_hash"),
            account_hash=g.get("account_hash"),
            email_hash=g.get("email_hash"),
            billing_type=g.get("billing_type"),
            priority=int(g.get("priority", 99)),
            five_hour_applicable=bool(g.get("five_hour_applicable", 1)),
            verification_level=str(g.get("verification_level") or "unverified"),
            version=int(g.get("version", 1)),
            now=float(g.get("updated_at") or ts),
        )
        counts["global_accounts"] += 1

    for b in snapshot.get("profile_bindings") or []:
        if not isinstance(b, dict) or not b.get("machine_id") or not b.get("local_profile"):
            continue
        upsert_cloud_profile_binding(
            db,
            machine_id=str(b["machine_id"]),
            local_profile=str(b["local_profile"]),
            global_account_id=str(b.get("global_account_id") or ""),
            auth_status=str(b.get("auth_status") or "unknown"),
            auth_kind=str(b.get("auth_kind") or "unknown"),
            updated_at=float(b.get("updated_at") or ts),
        )
        counts["bindings"] += 1

    for w in snapshot.get("quota_windows") or []:
        if not isinstance(w, dict) or not w.get("global_account_id") or not w.get("window_name"):
            continue
        res = upsert_global_window(
            db,
            global_account_id=str(w["global_account_id"]),
            window_name=str(w["window_name"]),
            scope_id=str(w.get("scope_id") or ""),
            pct=float(w["pct"]) if w.get("pct") is not None else None,
            resets_at=float(w["resets_at"]) if w.get("resets_at") is not None else None,
            status=str(w["status"]) if w.get("status") is not None else None,
            observed_at=float(w.get("observed_at") or ts),
            confidence=float(w.get("confidence") if w.get("confidence") is not None else 1.0),
            burn_rate=float(w["burn_rate"]) if w.get("burn_rate") is not None else None,
            source_machine=str(w.get("source_machine") or ""),
            now=ts,
        )
        if res.accepted:
            counts["windows"] += 1

    for c in snapshot.get("model_capabilities") or []:
        if not isinstance(c, dict) or not c.get("global_account_id") or not c.get("model_family"):
            continue
        gid = str(c["global_account_id"])
        if upsert_global_model_capability(
            db,
            global_account_id=gid,
            model_family=str(c["model_family"]),
            state=str(c.get("state") or "unknown"),
            reason=str(c.get("reason") or ""),
            resets_at=float(c["resets_at"]) if c.get("resets_at") is not None else None,
            observed_at=float(c.get("observed_at") or ts),
            scope_id=c.get("scope_id"),
            source_machine=str(c.get("source_machine") or ""),
            version=int(c.get("version", 1)),
        ):
            counts["capabilities"] += 1
        local_prof = g2l.get(gid)
        if local_prof:
            upsert_model_capability(
                db,
                account=local_prof,
                model_family=str(c["model_family"]),
                state=str(c.get("state") or "unknown"),
                reason=str(c.get("reason") or ""),
                resets_at=float(c["resets_at"]) if c.get("resets_at") is not None else None,
                seen=float(c.get("observed_at") or ts),
                source="cloud",
                scope_id=c.get("scope_id"),
                machine=str(c.get("source_machine") or ""),
            )

    # Replace active reservations cleanly from authoritative snapshot
    db.execute("UPDATE global_reservations SET state='expired' WHERE state='active'")
    for r in snapshot.get("reservations") or []:
        if not isinstance(r, dict) or not r.get("reservation_id"):
            continue
        upsert_global_reservation(
            db,
            reservation_id=str(r["reservation_id"]),
            idempotency_key=r.get("idempotency_key"),
            global_account_id=str(r.get("global_account_id") or ""),
            machine_id=str(r.get("machine_id") or ""),
            session_id=r.get("session_id"),
            model=r.get("model"),
            estimated_cost_pct=float(r.get("estimated_cost_pct", 3.0)),
            fencing_token=int(r.get("fencing_token", 0)),
            state=str(r.get("state") or "active"),
            created_at=float(r.get("created_at") or ts),
            renewed_at=float(r.get("renewed_at") or ts),
            expires_at=float(r.get("expires_at") or ts + 45.0),
        )
        counts["reservations"] += 1

    for roll in snapshot.get("analytics_daily_rollup") or []:
        if isinstance(roll, dict) and roll.get("day"):
            upsert_daily_rollup(db, roll)
            counts["rollups"] += 1

    for m in snapshot.get("analytics_messages") or []:
        if not isinstance(m, dict) or not m.get("msg_key"):
            continue
        gid = str(m.get("global_account_id") or "")
        record_message(
            db,
            message_id=str(m["msg_key"]),
            key_is_hashed=True,
            account=g2l.get(gid) or gid or "unknown",
            global_account_id=gid or None,
            model=m.get("model"),
            session=m.get("session_id"),
            project=m.get("project_hash"),
            input_tokens=int(m.get("input_tokens") or 0),
            output_tokens=int(m.get("output_tokens") or 0),
            cache_creation_tokens=int(m.get("cache_creation") or 0),
            cache_read_tokens=int(m.get("cache_read") or 0),
            cache_5m_tokens=int(m.get("cache_5m") or 0),
            cache_1h_tokens=int(m.get("cache_1h") or 0),
            thinking_tokens=int(m.get("thinking_tokens") or 0),
            machine=str(m.get("machine_id") or ""),
            source=str(m.get("source") or "cloud"),
            now=float(m.get("at") or ts),
        )
        counts["messages"] += 1

    for sw in snapshot.get("switches") or []:
        if not isinstance(sw, dict) or not sw.get("to_global_id"):
            continue
        to_gid = str(sw["to_global_id"])
        from_gid = str(sw["from_global_id"]) if sw.get("from_global_id") else None
        record_switch_event(
            db,
            from_account=g2l.get(from_gid, from_gid) if from_gid else None,
            to_account=g2l.get(to_gid, to_gid),
            from_global_id=from_gid,
            to_global_id=to_gid,
            session=sw.get("session_id"),
            model=sw.get("model"),
            trigger=str(sw.get("trigger") or "auto"),
            reason=str(sw.get("reason") or ""),
            policy=sw.get("policy"),
            recovery_ms=float(sw["recovery_ms"]) if sw.get("recovery_ms") is not None else None,
            thinking_continuity=sw.get("thinking_continuity"),
            machine=str(sw.get("machine_id") or ""),
            op_id=sw.get("op_id"),
            at=float(sw.get("at") or ts),
        )
        counts["switches"] += 1

    for pref in snapshot.get("preferences") or []:
        if not isinstance(pref, dict) or not pref.get("key"):
            continue
        k = str(pref["key"])
        hlc = str(pref.get("hlc") or "")
        ex = db.execute("SELECT hlc FROM preferences WHERE key=?", (k,)).fetchone()
        if ex is None or str(ex["hlc"] or "") < hlc:
            db.execute(
                "INSERT OR REPLACE INTO preferences(key, value, hlc, machine_id) VALUES(?,?,?,?)",
                (k, str(pref.get("value", "")), hlc, str(pref.get("machine_id") or "")),
            )

    head_seq = snapshot.get("head_seq")
    if isinstance(head_seq, int) and head_seq >= 0:
        set_sync_state(db, "cloud_last_seq", str(head_seq))
    set_sync_state(db, "cloud_last_sync_at", str(ts))
    return counts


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
        for tbl in (
            "windows",
            "model_capabilities",
            "events",
            "messages",
            "switches",
            "leases",
            "quota_samples",
            "sync_peers",
            "account_identities",
            "global_accounts",
            "global_windows",
            "global_model_capabilities",
            "global_reservations",
            "sync_outbox",
            "cloud_devices",
            "cloud_profile_bindings",
            "analytics_daily_rollup",
        ):
            out[tbl] = int(db.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0])
        return out
