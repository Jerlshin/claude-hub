"""Comprehensive multi-device integration, concurrency-race, compaction, fault-injection & security tests.

Runs REAL ``CloudSyncDaemon`` instances across 3+ isolated homes communicating over live
WebSockets + HTTPS-compatible RPC against a faithful SQLite-backed coordinator implementing
the exact ``cloud/src/coordinator.ts`` Cloudflare Durable Object protocol.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import json
import pathlib
import secrets
import sqlite3
import threading
import time
from http import HTTPStatus
from typing import Any

import pytest
from websockets.datastructures import Headers

from claude_hub.analytics import compute_analytics
from claude_hub.cli import main as cli_main
from claude_hub.cloud_sync import (
    CloudSyncDaemon,
    bootstrap_cloud_sync,
    create_cloud_invite,
    fetch_cloud_backup,
    fetch_cloud_metrics,
    flush_sync_daemon,
    join_cloud_sync,
    list_cloud_devices_remote,
    notify_sync_daemon,
    release_global_reservation_remote,
    renew_global_reservation,
    request_global_reservation,
    revoke_cloud_device,
    sync_now_http,
)
from claude_hub.config import build_default_registry, save_registry
from claude_hub.errors import CloudSyncError, SyncFirewallError
from claude_hub.identity import hash_project, verified_global_account_id
from claude_hub.ledger import (
    assert_cloud_payload_clean,
    database,
    enqueue_outbox,
    record_message,
    upsert_global_window,
)
from claude_hub.models import model_family
from claude_hub.paths import machine_id
from claude_hub.reconcile import QuotaWindowState, reconcile_quota_window
from claude_hub.scheduler import decide_schedule
from claude_hub.tui import TUI_TABS, TuiState, load_tui_data, render_frame
from claude_hub.usage import get_cached_usage

# ---------------------------------------------------------------------------
# Faithful In-Process Coordinator Emulator (mirrors cloud/src/coordinator.ts)
# ---------------------------------------------------------------------------


class LocalDurableObjectEmulator:
    """Faithful SQLite-backed coordinator implementing the exact Cloudflare DO protocol."""

    def __init__(self, db_path: pathlib.Path, bootstrap_secret: str) -> None:
        self.db_path = db_path
        self.bootstrap_secret = bootstrap_secret
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.sockets: dict[Any, dict[str, Any]] = {}
        self.ws_msgs_in = 0
        self.ws_msgs_out = 0
        self.http_reqs = 0
        self.sql_writes = 0
        self._init_schema()

    def _init_schema(self) -> None:
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS devices(
              device_id TEXT PRIMARY KEY, machine_id TEXT UNIQUE NOT NULL,
              hostname TEXT NOT NULL, platform TEXT NOT NULL, token_hash TEXT UNIQUE NOT NULL,
              enrolled_at REAL NOT NULL, last_seen REAL NOT NULL, revoked_at REAL, app_version TEXT
            );
            CREATE TABLE IF NOT EXISTS invites(
              code_hash TEXT PRIMARY KEY, created_by TEXT, created_at REAL, expires_at REAL, used_by TEXT, used_at REAL
            );
            CREATE TABLE IF NOT EXISTS global_accounts(
              global_account_id TEXT PRIMARY KEY, display_slug TEXT, org_hash TEXT, account_hash TEXT,
              email_hash TEXT, billing_type TEXT, priority INTEGER, five_hour_applicable INTEGER,
              verification_level TEXT, version INTEGER, updated_at REAL
            );
            CREATE TABLE IF NOT EXISTS profile_bindings(
              machine_id TEXT, local_profile TEXT, global_account_id TEXT,
              auth_status TEXT, auth_kind TEXT, updated_at REAL, PRIMARY KEY(machine_id, local_profile)
            );
            CREATE TABLE IF NOT EXISTS quota_windows(
              global_account_id TEXT, window_name TEXT, scope_id TEXT, pct REAL, resets_at REAL,
              reset_generation INTEGER, status TEXT, observed_at REAL, confidence REAL, burn_rate REAL,
              source_machine TEXT, version INTEGER, PRIMARY KEY(global_account_id, window_name, scope_id)
            );
            CREATE TABLE IF NOT EXISTS model_capabilities(
              global_account_id TEXT, model_family TEXT, state TEXT, reason TEXT, resets_at REAL,
              observed_at REAL, scope_id TEXT, source_machine TEXT, version INTEGER,
              PRIMARY KEY(global_account_id, model_family)
            );
            CREATE TABLE IF NOT EXISTS reservations(
              reservation_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE, global_account_id TEXT,
              machine_id TEXT, session_id TEXT, model TEXT, estimated_cost_pct REAL,
              fencing_token INTEGER, state TEXT, created_at REAL, renewed_at REAL, expires_at REAL
            );
            CREATE TABLE IF NOT EXISTS event_log(
              seq INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT UNIQUE, event_type TEXT, urgency TEXT,
              machine_id TEXT, global_account_id TEXT, payload_json TEXT, server_ts REAL
            );
            CREATE TABLE IF NOT EXISTS analytics_messages(
              msg_key TEXT PRIMARY KEY, at REAL, global_account_id TEXT, model TEXT, session_id TEXT,
              project_hash TEXT, machine_id TEXT, input_tokens INTEGER, output_tokens INTEGER,
              cache_creation INTEGER, cache_read INTEGER, cache_5m INTEGER, cache_1h INTEGER,
              thinking_tokens INTEGER, cost_usd REAL, pricing_version TEXT, source TEXT
            );
            CREATE TABLE IF NOT EXISTS analytics_daily_rollup(
              day TEXT, global_account_id TEXT, model TEXT, machine_id TEXT, project_hash TEXT,
              responses INTEGER, input_tokens INTEGER, output_tokens INTEGER, cache_creation INTEGER,
              cache_read INTEGER, cache_5m INTEGER, cache_1h INTEGER, thinking_tokens INTEGER, cost_usd REAL,
              PRIMARY KEY(day, global_account_id, model, machine_id, project_hash)
            );
            CREATE TABLE IF NOT EXISTS switches(
              op_id TEXT PRIMARY KEY, at REAL, session_id TEXT, from_global_id TEXT, to_global_id TEXT,
              model TEXT, trigger TEXT, reason TEXT, policy TEXT, recovery_ms REAL,
              thinking_continuity TEXT, machine_id TEXT
            );
            """
        )
        self.db.commit()

    def _sha(self, s: str) -> str:
        return hashlib.sha256(s.encode()).hexdigest()

    def _meta(self, k: str, default: str = "0") -> str:
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
        return str(r["value"]) if r else default

    def _set_meta(self, k: str, v: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (k, v))

    def _head_seq(self) -> int:
        return int(self.db.execute("SELECT COALESCE(MAX(seq), 0) FROM event_log").fetchone()[0])

    def _connected_mids(self) -> set[str]:
        return {att["machine_id"] for att in self.sockets.values()}

    def _auth_header(self, headers: Headers) -> dict[str, Any] | None:
        auth = headers.get("Authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        th = self._sha(auth.split(" ", 1)[1].strip())
        row = self.db.execute("SELECT * FROM devices WHERE token_hash=?", (th,)).fetchone()
        if not row or row["revoked_at"] is not None:
            return None
        return dict(row)

    def _snapshot(self, now: float) -> dict[str, Any]:
        conn_mids = self._connected_mids()
        self.db.execute("UPDATE reservations SET state='expired' WHERE state='active' AND expires_at<=?", (now,))
        devs = [
            {**dict(r), "connected": r["machine_id"] in conn_mids and r["revoked_at"] is None}
            for r in self.db.execute(
                "SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version FROM devices"
            )
        ]
        return {
            "head_seq": self._head_seq(),
            "min_retained_seq": int(self._meta("min_retained_seq", "0")),
            "server_ts": now,
            "devices": devs,
            "global_accounts": [dict(r) for r in self.db.execute("SELECT * FROM global_accounts")],
            "profile_bindings": [dict(r) for r in self.db.execute("SELECT * FROM profile_bindings")],
            "quota_windows": [dict(r) for r in self.db.execute("SELECT * FROM quota_windows")],
            "model_capabilities": [dict(r) for r in self.db.execute("SELECT * FROM model_capabilities")],
            "reservations": [dict(r) for r in self.db.execute("SELECT * FROM reservations WHERE state='active' AND expires_at>?", (now,))],
            "analytics_daily_rollup": [dict(r) for r in self.db.execute("SELECT * FROM analytics_daily_rollup")],
            "analytics_messages": [dict(r) for r in self.db.execute("SELECT * FROM analytics_messages")],
            "switches": [dict(r) for r in self.db.execute("SELECT * FROM switches")],
            "preferences": [],
        }

    def compact_old_data(self, retention_days: int = 90) -> int:
        with self.lock:
            cutoff = time.time() - retention_days * 86400.0
            old = self.db.execute("SELECT * FROM analytics_messages WHERE at < ?", (cutoff,)).fetchall()
            for m in old:
                day = time.strftime("%Y-%m-%d", time.gmtime(float(m["at"])))
                self.db.execute(
                    """INSERT INTO analytics_daily_rollup(
                        day, global_account_id, model, machine_id, project_hash,
                        responses, input_tokens, output_tokens, cache_creation, cache_read,
                        cache_5m, cache_1h, thinking_tokens, cost_usd
                    ) VALUES(?,?,?,?,?,1,?,?,?,?,?,?,?,?)
                    ON CONFLICT(day, global_account_id, model, machine_id, project_hash) DO UPDATE SET
                        responses=responses+1,
                        input_tokens=input_tokens+excluded.input_tokens,
                        output_tokens=output_tokens+excluded.output_tokens,
                        cache_creation=cache_creation+excluded.cache_creation,
                        cache_read=cache_read+excluded.cache_read,
                        cache_5m=cache_5m+excluded.cache_5m,
                        cache_1h=cache_1h+excluded.cache_1h,
                        thinking_tokens=thinking_tokens+excluded.thinking_tokens,
                        cost_usd=cost_usd+excluded.cost_usd""",
                    (
                        day,
                        m["global_account_id"],
                        m["model"] or "",
                        m["machine_id"] or "",
                        m["project_hash"] or "",
                        m["input_tokens"],
                        m["output_tokens"],
                        m["cache_creation"],
                        m["cache_read"],
                        m["cache_5m"],
                        m["cache_1h"],
                        m["thinking_tokens"],
                        m["cost_usd"] or 0.0,
                    ),
                )
            self.db.execute("DELETE FROM analytics_messages WHERE at < ?", (cutoff,))
            self.db.commit()
            return len(old)

    def _metrics(self) -> dict[str, Any]:
        return {
            "service": "claude-hub-coordinator",
            "version": "1.1.0",
            "workspace_id": "default",
            "sqlite_bytes": self.db_path.stat().st_size if self.db_path.is_file() else 0,
            "free_tier_storage_limit_bytes": 5 * 1024 * 1024 * 1024,
            "active_websockets": len(self.sockets),
            "enrolled_devices": int(self.db.execute("SELECT count(*) FROM devices WHERE revoked_at IS NULL").fetchone()[0]),
            "head_seq": self._head_seq(),
            "min_retained_seq": int(self._meta("min_retained_seq", "0")),
            "active_reservations": int(
                self.db.execute("SELECT count(*) FROM reservations WHERE state='active' AND expires_at>?", (time.time(),)).fetchone()[0]
            ),
            "global_accounts": int(self.db.execute("SELECT count(*) FROM global_accounts").fetchone()[0]),
            "raw_messages": int(self.db.execute("SELECT count(*) FROM analytics_messages").fetchone()[0]),
            "daily_rollup_rows": int(self.db.execute("SELECT count(*) FROM analytics_daily_rollup").fetchone()[0]),
            "today_utc": time.strftime("%Y-%m-%d", time.gmtime()),
            "today_ws_msgs_in": self.ws_msgs_in,
            "today_ws_msgs_out": self.ws_msgs_out,
            "today_http_reqs": self.http_reqs,
            "today_billable_reqs_est": self.http_reqs + (self.ws_msgs_in + 19) // 20,
            "today_sql_writes_est": self.sql_writes,
            "free_tier_daily_req_limit": 100_000,
            "free_tier_daily_sql_write_limit": 100_000,
            "last_compaction_at": None,
        }

    def _append_log(self, op_id: str, etype: str, urg: str, mid: str, gid: str | None, payload: dict[str, Any], ts: float) -> int:
        ex = self.db.execute("SELECT seq FROM event_log WHERE op_id=?", (op_id,)).fetchone()
        if ex:
            return int(ex["seq"])
        cur = self.db.execute(
            "INSERT INTO event_log(op_id, event_type, urgency, machine_id, global_account_id, payload_json, server_ts) VALUES(?,?,?,?,?,?,?)",
            (op_id, etype, urg, mid, gid, json.dumps(payload), ts),
        )
        return int(cur.lastrowid)

    def _ingest_events(self, mid: str, events: list[dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        ts = time.time()
        acked: list[str] = []
        rejected: list[dict[str, Any]] = []
        bcast: list[dict[str, Any]] = []
        for ev in events:
            oid = str(ev.get("op_id") or "")
            if not oid:
                continue
            p = ev.get("payload") or {}
            try:
                assert_cloud_payload_clean(p)
            except SyncFirewallError as exc:
                rejected.append({"op_id": oid, "error": str(exc)})
                continue
            if self.db.execute("SELECT 1 FROM event_log WHERE op_id=?", (oid,)).fetchone():
                acked.append(oid)
                continue
            et = str(ev.get("event_type") or "")
            gid = p.get("global_account_id")
            out_p = p
            if et == "account_identity" and gid:
                ex = self.db.execute("SELECT org_hash FROM global_accounts WHERE global_account_id=?", (gid,)).fetchone()
                if ex and ex["org_hash"] and p.get("org_hash") and ex["org_hash"] != p.get("org_hash"):
                    rejected.append({"op_id": oid, "error": "org_hash_conflict_refused_merge"})
                    continue
                self.db.execute(
                    """INSERT INTO global_accounts(global_account_id, display_slug, org_hash, account_hash, email_hash,
                       billing_type, priority, five_hour_applicable, verification_level, version, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,1,?)
                       ON CONFLICT(global_account_id) DO UPDATE SET
                         display_slug=coalesce(nullif(excluded.display_slug,''), global_accounts.display_slug),
                         org_hash=coalesce(excluded.org_hash, global_accounts.org_hash),
                         verification_level=CASE WHEN global_accounts.verification_level='verified' THEN 'verified' ELSE excluded.verification_level END,
                         updated_at=excluded.updated_at""",
                    (
                        gid,
                        p.get("display_slug") or p.get("local_profile") or gid,
                        p.get("org_hash"),
                        p.get("account_hash"),
                        p.get("email_hash"),
                        p.get("billing_type"),
                        int(p.get("priority", 99)),
                        int(bool(p.get("five_hour_applicable", True))),
                        p.get("verification_level") or "unverified",
                        ts,
                    ),
                )
                if p.get("local_profile"):
                    self.db.execute(
                        "INSERT OR REPLACE INTO profile_bindings VALUES(?,?,?,?,?,?)",
                        (mid, p["local_profile"], gid, p.get("auth_status") or "healthy", p.get("auth_kind") or "setup-token", ts),
                    )
            elif et == "profile_auth" and gid and p.get("local_profile"):
                self.db.execute(
                    "INSERT OR REPLACE INTO profile_bindings VALUES(?,?,?,?,?,?)",
                    (mid, p["local_profile"], gid, p.get("auth_status") or "unknown", p.get("auth_kind") or "unknown", ts),
                )
            elif et == "quota_observation" and gid and p.get("window_name"):
                scope = str(p.get("scope_id") or "")
                ex = self.db.execute(
                    "SELECT * FROM quota_windows WHERE global_account_id=? AND window_name=? AND scope_id=?",
                    (gid, p["window_name"], scope),
                ).fetchone()
                ex_s = (
                    QuotaWindowState(
                        global_account_id=ex["global_account_id"],
                        window_name=ex["window_name"],
                        scope_id=ex["scope_id"],
                        pct=ex["pct"],
                        resets_at=ex["resets_at"],
                        reset_generation=ex["reset_generation"],
                        status=ex["status"],
                        observed_at=ex["observed_at"],
                        confidence=ex["confidence"],
                        burn_rate=ex["burn_rate"],
                        source_machine=ex["source_machine"],
                        version=ex["version"],
                    )
                    if ex
                    else None
                )
                rec = reconcile_quota_window(
                    ex_s,
                    global_account_id=gid,
                    window_name=p["window_name"],
                    scope_id=scope,
                    pct=p.get("pct"),
                    resets_at=p.get("resets_at"),
                    status=p.get("status"),
                    observed_at=float(p.get("observed_at") or ts),
                    confidence=float(p.get("confidence", 1.0)),
                    burn_rate=p.get("burn_rate"),
                    source_machine=mid,
                    now=ts,
                )
                if not rec.accepted:
                    acked.append(oid)
                    continue
                w = rec.window
                self.db.execute(
                    "INSERT OR REPLACE INTO quota_windows VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (w.global_account_id, w.window_name, w.scope_id, w.pct, w.resets_at, w.reset_generation, w.status, w.observed_at, w.confidence, w.burn_rate, w.source_machine, w.version),
                )
                out_p = w.to_dict()
            elif et == "model_capability" and gid and p.get("model_family"):
                self.db.execute(
                    "INSERT OR REPLACE INTO model_capabilities VALUES(?,?,?,?,?,?,?,?,1)",
                    (gid, p["model_family"], p.get("state") or "unknown", p.get("reason") or "", p.get("resets_at"), float(p.get("observed_at") or ts), p.get("scope_id"), mid),
                )
            elif et == "analytics_message" and p.get("msg_key") and gid:
                self.db.execute(
                    """INSERT INTO analytics_messages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(msg_key) DO UPDATE SET
                         input_tokens=MAX(analytics_messages.input_tokens, excluded.input_tokens),
                         output_tokens=MAX(analytics_messages.output_tokens, excluded.output_tokens),
                         cache_creation=MAX(analytics_messages.cache_creation, excluded.cache_creation),
                         cache_read=MAX(analytics_messages.cache_read, excluded.cache_read),
                         cost_usd=MAX(coalesce(analytics_messages.cost_usd, 0), coalesce(excluded.cost_usd, 0))""",
                    (
                        p["msg_key"],
                        float(p.get("at") or ts),
                        gid,
                        p.get("model"),
                        p.get("session_id"),
                        p.get("project_hash"),
                        str(p.get("machine_id") or mid),
                        int(p.get("input_tokens") or 0),
                        int(p.get("output_tokens") or 0),
                        int(p.get("cache_creation") or 0),
                        int(p.get("cache_read") or 0),
                        int(p.get("cache_5m") or 0),
                        int(p.get("cache_1h") or 0),
                        int(p.get("thinking_tokens") or 0),
                        p.get("cost_usd"),
                        p.get("pricing_version"),
                        p.get("source") or "sync",
                    ),
                )
            elif et == "switch_event":
                self.db.execute(
                    "INSERT OR IGNORE INTO switches VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, float(p.get("at") or ts), p.get("session_id"), p.get("from_global_id"), p.get("to_global_id") or gid, p.get("model"), p.get("trigger"), p.get("reason"), p.get("policy"), p.get("recovery_ms"), p.get("thinking_continuity"), str(p.get("machine_id") or mid)),
                )
            seq = self._append_log(oid, et, str(ev.get("urgency") or "batched"), mid, gid, out_p, ts)
            self.sql_writes += 2
            acked.append(oid)
            bcast.append(
                {
                    "seq": seq,
                    "op_id": oid,
                    "event_type": et,
                    "urgency": ev.get("urgency") or "batched",
                    "machine_id": mid,
                    "global_account_id": gid,
                    "payload": out_p,
                    "server_ts": ts,
                }
            )
        self.db.commit()
        return acked, rejected, bcast

    def _reserve(self, mid: str, msg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        now = time.time()
        idemp = str(msg.get("idempotency_key") or "")
        ex = self.db.execute("SELECT * FROM reservations WHERE idempotency_key=?", (idemp,)).fetchone()
        if ex and ex["state"] == "active" and float(ex["expires_at"]) > now:
            cand = next((c for c in (msg.get("candidates") or []) if c["global_account_id"] == ex["global_account_id"]), None)
            return {
                "type": "reserve_result",
                "granted": True,
                "reservation": dict(ex),
                "selected_local_profile": cand["local_profile"] if cand else None,
                "reason": "idempotent_replay",
                "earliest_ready_at": None,
            }, None

        self.db.execute("UPDATE reservations SET state='expired' WHERE state='active' AND expires_at<=?", (now,))
        active = [dict(r) for r in self.db.execute("SELECT * FROM reservations WHERE state='active' AND expires_at>?", (now,))]
        est_cost = float(msg.get("estimated_cost_pct") or 3.0)
        ttl = float(msg.get("ttl_s") or 45.0)
        fam = model_family(msg.get("model"))

        chosen = None
        for c in sorted(msg.get("candidates") or [], key=lambda x: (float(x.get("score", 0)), -int(x.get("priority", 99))), reverse=True):
            gid = c["global_account_id"]
            if fam:
                mc = self.db.execute(
                    "SELECT * FROM model_capabilities WHERE global_account_id=? AND model_family=?",
                    (gid, fam),
                ).fetchone()
                if (
                    mc
                    and mc["state"] in ("plan_ineligible", "model_unavailable", "quota_exhausted")
                    and (mc["state"] != "quota_exhausted" or mc["resets_at"] is None or float(mc["resets_at"]) > now)
                ):
                    continue
            reserved_pct = sum(float(r["estimated_cost_pct"]) for r in active if r["global_account_id"] == gid)
            wins = self.db.execute("SELECT * FROM quota_windows WHERE global_account_id=?", (gid,)).fetchall()
            blocked = False
            for w in wins:
                if w["resets_at"] and float(w["resets_at"]) <= now:
                    continue
                if w["status"] == "rejected" or (w["pct"] is not None and float(w["pct"]) >= 100.0):
                    blocked = True
                    break
                if w["pct"] is not None and (float(w["pct"]) + reserved_pct + est_cost) > 100.0:
                    blocked = True
                    break
            if not blocked:
                chosen = c
                break

        if not chosen:
            return {
                "type": "reserve_result",
                "granted": False,
                "reservation": None,
                "selected_local_profile": None,
                "reason": "no eligible candidates (capacity reserved or exhausted)",
                "earliest_ready_at": None,
            }, None

        fence = int(self._meta("fencing_token", "0")) + 1
        self._set_meta("fencing_token", str(fence))
        res_id = f"res_{secrets.token_hex(8)}"
        res_obj = {
            "reservation_id": res_id,
            "idempotency_key": idemp,
            "global_account_id": chosen["global_account_id"],
            "machine_id": mid,
            "session_id": msg.get("session_id"),
            "model": msg.get("model"),
            "estimated_cost_pct": est_cost,
            "fencing_token": fence,
            "state": "active",
            "created_at": now,
            "renewed_at": now,
            "expires_at": now + ttl,
        }
        self.db.execute(
            "INSERT INTO reservations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(res_obj.values()),
        )
        seq = self._append_log(f"res_acq_{res_id}", "reservation_acquired", "immediate", mid, chosen["global_account_id"], res_obj, now)
        self.sql_writes += 3
        self.db.commit()
        bcast_ev = {
            "seq": seq,
            "op_id": f"res_acq_{res_id}",
            "event_type": "reservation_acquired",
            "urgency": "immediate",
            "machine_id": mid,
            "global_account_id": chosen["global_account_id"],
            "payload": res_obj,
            "server_ts": now,
        }
        return {
            "type": "reserve_result",
            "granted": True,
            "reservation": res_obj,
            "selected_local_profile": chosen["local_profile"],
            "reason": "globally reserved",
            "earliest_ready_at": None,
        }, bcast_ev

    def dispatch_rpc(self, mid: str, msg: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        action = str(msg.get("action") or msg.get("type") or "")
        now = time.time()
        with self.lock:
            if action in ("hello", "snapshot"):
                last_seq = int(msg.get("last_seq") or 0)
                min_ret = int(self._meta("min_retained_seq", "0"))
                head = self._head_seq()
                if action == "hello" and last_seq > 0 and last_seq >= min_ret and head - last_seq <= 1000:
                    missed = [
                        {
                            "seq": r["seq"],
                            "op_id": r["op_id"],
                            "event_type": r["event_type"],
                            "urgency": r["urgency"],
                            "machine_id": r["machine_id"],
                            "global_account_id": r["global_account_id"],
                            "payload": json.loads(r["payload_json"]),
                            "server_ts": r["server_ts"],
                        }
                        for r in self.db.execute("SELECT * FROM event_log WHERE seq > ? ORDER BY seq ASC", (last_seq,))
                    ]
                    conn_mids = self._connected_mids()
                    devs = [
                        {**dict(r), "connected": r["machine_id"] in conn_mids and r["revoked_at"] is None}
                        for r in self.db.execute("SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version FROM devices")
                    ]
                    return {"type": "catchup", "head_seq": head, "server_ts": now, "events": missed, "devices": devs}, []
                return {"type": "snapshot", **self._snapshot(now)}, []

            if action == "push_events":
                acked, rej, bcast = self._ingest_events(mid, list(msg.get("events") or []))
                return {"type": "ack", "acked_op_ids": acked, "rejected": rej, "head_seq": self._head_seq(), "server_ts": now}, bcast

            if action == "reserve":
                reply, bcast_ev = self._reserve(mid, msg)
                return reply, ([bcast_ev] if bcast_ev else [])

            if action == "renew":
                rid = str(msg.get("reservation_id") or "")
                ft = int(msg.get("fencing_token") or 0)
                ttl = float(msg.get("ttl_s") or 45.0)
                r = self.db.execute("SELECT * FROM reservations WHERE reservation_id=?", (rid,)).fetchone()
                if not r or r["machine_id"] != mid or int(r["fencing_token"]) != ft or r["state"] != "active" or float(r["expires_at"]) <= now:
                    return {"type": "renew_result", "ok": False, "reason": "invalid_or_expired"}, []
                new_exp = now + ttl
                self.db.execute("UPDATE reservations SET renewed_at=?, expires_at=? WHERE reservation_id=?", (now, new_exp, rid))
                self.db.commit()
                return {"type": "renew_result", "ok": True, "expires_at": new_exp}, []

            if action == "release":
                rid = str(msg.get("reservation_id") or "")
                r = self.db.execute("SELECT * FROM reservations WHERE reservation_id=?", (rid,)).fetchone()
                if not r or r["state"] != "active":
                    return {"type": "release_result", "ok": True}, []
                self.db.execute("UPDATE reservations SET state='released', expires_at=? WHERE reservation_id=?", (now, rid))
                payload = {"reservation_id": rid, "global_account_id": r["global_account_id"], "machine_id": mid, "state": "released"}
                seq = self._append_log(f"res_rel_{rid}", "reservation_released", "immediate", mid, r["global_account_id"], payload, now)
                self.db.commit()
                return {"type": "release_result", "ok": True}, [
                    {"seq": seq, "op_id": f"res_rel_{rid}", "event_type": "reservation_released", "urgency": "immediate", "machine_id": mid, "global_account_id": r["global_account_id"], "payload": payload, "server_ts": now}
                ]

            if action == "metrics":
                return {"type": "metrics_result", "metrics": self._metrics()}, []

            return {"type": "error", "error": "UNKNOWN_ACTION"}, []


class FullProtocolTestServer:
    """HTTP + WebSocket test server on a single TCP port (handles POST bodies AND WS upgrades!)."""

    def __init__(self, db_path: pathlib.Path, bootstrap_secret: str = "test-bootstrap-secret-12345") -> None:
        self.emu = LocalDurableObjectEmulator(db_path, bootstrap_secret)
        self.bootstrap_secret = bootstrap_secret
        # Use two ephemeral ports OR one multiplexed WS server? Wait: CloudSyncDaemon connects
        # HTTP to `url` and WS to `http_to_ws_url(url)` — SAME host:port!
        # Let's check websockets Request.body support; if we use a clean asyncio HTTP+WS server
        # with `websockets.asyncio.server.ServerConnection` OR check if websockets reads POST body.
        self.loop = asyncio.new_event_loop()
        self.port: int = 0
        self._server: asyncio.AbstractServer | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, port: int = 0) -> None:
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, args=(port,), daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=5.0), "Coordinator test server failed to start"

    def stop(self) -> None:
        if self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=5.0)
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=5.0)

    def restart_same_port(self) -> None:
        saved = self.port
        self.stop()
        self.loop = asyncio.new_event_loop()
        self.start(port=saved)

    async def _shutdown(self) -> None:
        for ws in list(self.emu.sockets):
            with contextlib.suppress(Exception):
                await ws.close(1001, "Restarting")
        self.emu.sockets.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def _run(self, port: int) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._serve(port))
        self.loop.run_forever()

    async def _broadcast(self, msg: dict[str, Any], exclude: Any = None) -> None:
        raw = json.dumps(msg)
        for ws in list(self.emu.sockets):
            if ws is exclude:
                continue
            with contextlib.suppress(Exception):
                await ws.send(raw)
                self.emu.ws_msgs_out += 1

    async def _serve(self, port: int) -> None:
        self._server = await asyncio.start_server(self._handle_conn, "127.0.0.1", port)
        self.port = int(self._server.sockets[0].getsockname()[1])
        self._ready.set()

    async def _handle_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
        except Exception:
            writer.close()
            return
        lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) < 2:
            writer.close()
            return
        method, raw_path = parts[0].upper(), parts[1]
        path = raw_path.split("?", 1)[0]
        hdrs = Headers()
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip()] = v.strip()

        if hdrs.get("Upgrade", "").lower() == "websocket" and path == "/v1/ws":
            await self._upgrade_ws(reader, writer, hdrs)
            return

        cl = int(hdrs.get("Content-Length", "0") or 0)
        body_bytes = await asyncio.wait_for(reader.readexactly(cl), timeout=5.0) if cl > 0 else b""
        body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        status, resp_obj = await self._handle_http(method, path, hdrs, body)
        out = json.dumps(resp_obj).encode("utf-8")
        phrase = HTTPStatus(status).phrase
        writer.write(
            f"HTTP/1.1 {status} {phrase}\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + out
        )
        await writer.drain()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()

    async def _upgrade_ws(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, hdrs: Headers) -> None:
        import base64

        with self.emu.lock:
            dev = self.emu._auth_header(hdrs)
        if not dev:
            out = b'{"error":"UNAUTHORIZED"}'
            writer.write(f"HTTP/1.1 401 Unauthorized\r\nContent-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode() + out)
            await writer.drain()
            writer.close()
            return

        key = hdrs.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()

        ws = _MiniWs(reader, writer)
        self.emu.sockets[ws] = dev
        await self._broadcast(
            {"type": "presence", "machine_id": dev["machine_id"], "hostname": dev["hostname"], "platform": dev["platform"], "connected": True, "server_ts": time.time()},
            exclude=ws,
        )
        try:
            while True:
                raw = await ws.recv()
                if raw is None:
                    break
                if raw == '{"type":"ping"}':
                    await ws.send('{"type":"pong"}')
                    continue
                self.emu.ws_msgs_in += 1
                msg = json.loads(raw)
                req_id = msg.get("req_id")
                reply, bcast = self.emu.dispatch_rpc(dev["machine_id"], msg)
                if req_id:
                    reply["req_id"] = req_id
                await ws.send(json.dumps(reply))
                self.emu.ws_msgs_out += 1
                if bcast:
                    await self._broadcast(
                        {"type": "events", "head_seq": self.emu._head_seq(), "server_ts": time.time(), "events": bcast},
                        exclude=ws,
                    )
        finally:
            self.emu.sockets.pop(ws, None)
            with contextlib.suppress(Exception):
                await ws.close()
            await self._broadcast(
                {"type": "presence", "machine_id": dev["machine_id"], "connected": False, "server_ts": time.time()},
                exclude=ws,
            )

    async def _handle_http(self, method: str, path: str, hdrs: Headers, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.emu.http_reqs += 1
        if path == "/health":
            return 200, {"ok": True, "service": "claude-hub-coordinator", "version": "1.1.0"}
        with self.emu.lock:
            if path == "/v1/workspaces/bootstrap":
                if hdrs.get("X-Claude-Hub-Bootstrap", "") != self.bootstrap_secret:
                    return 401, {"error": "UNAUTHORIZED", "message": "Invalid bootstrap secret"}
                mid = str(body.get("machine_id") or "")
                raw_tok = f"chd_{secrets.token_hex(16)}"
                dev_id = f"dev_{secrets.token_hex(6)}"
                now = time.time()
                self.emu.db.execute(
                    """INSERT INTO devices VALUES(?,?,?,?,?,?,?,NULL,?)
                       ON CONFLICT(machine_id) DO UPDATE SET token_hash=excluded.token_hash, revoked_at=NULL, last_seen=excluded.last_seen""",
                    (dev_id, mid, body.get("hostname", "host"), body.get("platform", "os"), self.emu._sha(raw_tok), now, now, body.get("app_version", "1.1.0")),
                )
                self.emu.db.commit()
                saved = self.emu.db.execute("SELECT device_id FROM devices WHERE machine_id=?", (mid,)).fetchone()
                return 200, {"ok": True, "workspace_id": "default", "device_id": saved["device_id"], "machine_id": mid, "device_token": raw_tok, "server_version": "1.1.0"}

            if path == "/v1/devices/enroll":
                code_h = self.emu._sha(str(body.get("invite_code") or ""))
                inv = self.emu.db.execute("SELECT * FROM invites WHERE code_hash=?", (code_h,)).fetchone()
                now = time.time()
                if not inv or inv["used_at"] is not None or float(inv["expires_at"]) <= now:
                    return 403, {"error": "ENROLL_FAILED", "message": "Invalid or used invite"}
                mid = str(body.get("machine_id") or "")
                raw_tok = f"chd_{secrets.token_hex(16)}"
                dev_id = f"dev_{secrets.token_hex(6)}"
                self.emu.db.execute("UPDATE invites SET used_by=?, used_at=? WHERE code_hash=?", (mid, now, code_h))
                self.emu.db.execute(
                    """INSERT INTO devices VALUES(?,?,?,?,?,?,?,NULL,?)
                       ON CONFLICT(machine_id) DO UPDATE SET token_hash=excluded.token_hash, revoked_at=NULL, last_seen=excluded.last_seen""",
                    (dev_id, mid, body.get("hostname", "host"), body.get("platform", "os"), self.emu._sha(raw_tok), now, now, body.get("app_version", "1.1.0")),
                )
                self.emu.db.commit()
                saved = self.emu.db.execute("SELECT device_id FROM devices WHERE machine_id=?", (mid,)).fetchone()
                return 200, {"ok": True, "workspace_id": "default", "device_id": saved["device_id"], "machine_id": mid, "device_token": raw_tok, "server_version": "1.1.0"}

            dev = self.emu._auth_header(hdrs)
            if not dev:
                return 401, {"error": "UNAUTHORIZED", "message": "Invalid or revoked device token"}

            if path == "/v1/devices/invite":
                code = f"chi_{secrets.token_hex(12)}"
                now = time.time()
                ttl = int(body.get("ttl_minutes", 15))
                self.emu.db.execute("INSERT INTO invites VALUES(?,?,?,?,NULL,NULL)", (self.emu._sha(code), dev["machine_id"], now, now + ttl * 60))
                self.emu.db.commit()
                return 200, {"ok": True, "invite_code": code, "workspace_id": "default", "ttl_minutes": ttl, "expires_at": now + ttl * 60}

            if path == "/v1/devices":
                conn_mids = self.emu._connected_mids()
                rows = [
                    {**dict(r), "connected": r["machine_id"] in conn_mids and r["revoked_at"] is None}
                    for r in self.emu.db.execute("SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version FROM devices")
                ]
                return 200, {"ok": True, "devices": rows}

            if path.startswith("/v1/devices/") and path.endswith("/revoke"):
                target = path.split("/")[3]
                row = self.emu.db.execute("SELECT * FROM devices WHERE device_id=? OR machine_id=?", (target, target)).fetchone()
                if not row:
                    return 404, {"error": "NOT_FOUND"}
                now = time.time()
                self.emu.db.execute("UPDATE devices SET revoked_at=? WHERE device_id=?", (now, row["device_id"]))
                self.emu.db.execute("UPDATE reservations SET state='released', expires_at=? WHERE machine_id=? AND state='active'", (now, row["machine_id"]))
                self.emu.db.commit()
                for ws, att in list(self.emu.sockets.items()):
                    if att["device_id"] == row["device_id"]:
                        asyncio.create_task(ws.close(4003, "Device revoked"))
                return 200, {"ok": True, "revoked_device_id": row["device_id"], "machine_id": row["machine_id"]}

            if path == "/v1/metrics":
                return 200, self.emu._metrics()

            if path == "/v1/backup":
                return 200, {"kind": "claude_hub_cloud_backup", "version": "1.1.0", "snapshot": self.emu._snapshot(time.time())}

            if path == "/v1/rpc":
                reply, bcast = self.emu.dispatch_rpc(dev["machine_id"], body)
                if bcast:
                    asyncio.create_task(
                        self._broadcast({"type": "events", "head_seq": self.emu._head_seq(), "server_ts": time.time(), "events": bcast})
                    )
                return 200, reply

        return 404, {"error": "NOT_FOUND"}


class _MiniWs:
    """Minimal RFC 6455 server-side text frame codec for local integration tests."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self._lock = asyncio.Lock()
        self._closed = False

    async def recv(self) -> str | None:
        try:
            while True:
                h = await self.reader.readexactly(2)
                opcode = h[0] & 0x0F
                masked = bool(h[1] & 0x80)
                length = h[1] & 0x7F
                if length == 126:
                    length = int.from_bytes(await self.reader.readexactly(2), "big")
                elif length == 127:
                    length = int.from_bytes(await self.reader.readexactly(8), "big")
                mask_key = await self.reader.readexactly(4) if masked else b""
                payload = bytearray(await self.reader.readexactly(length))
                if masked:
                    for i in range(length):
                        payload[i] ^= mask_key[i % 4]
                if opcode == 0x8:  # Close
                    return None
                if opcode == 0x9:  # Ping -> Pong
                    await self._write_frame(0xA, bytes(payload))
                    continue
                if opcode == 0x1:  # Text
                    return payload.decode("utf-8", errors="replace")
        except Exception:
            return None

    async def _write_frame(self, opcode: int, data: bytes) -> None:
        if self._closed:
            return
        hdr = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(n.to_bytes(2, "big"))
        else:
            hdr.append(127)
            hdr.extend(n.to_bytes(8, "big"))
        async with self._lock:
            self.writer.write(bytes(hdr) + data)
            await self.writer.drain()

    async def send(self, text: str) -> None:
        await self._write_frame(0x1, text.encode("utf-8"))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self._closed:
            return
        payload = code.to_bytes(2, "big") + reason.encode("utf-8")[:100]
        with contextlib.suppress(Exception):
            await self._write_frame(0x8, payload)
        self._closed = True
        self.writer.close()
        with contextlib.suppress(Exception):
            await self.writer.wait_closed()


class DaemonThread:
    """Runs a real ``CloudSyncDaemon`` on its own asyncio event loop thread for a test machine."""

    def __init__(self, home: pathlib.Path, *, ping_interval: float = 10.0, batch_interval: float = 0.25) -> None:
        self.home = home
        self.daemon = CloudSyncDaemon(home, ping_interval=ping_interval, batch_interval=batch_interval, batch_size=5)
        self.loop = asyncio.new_event_loop()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self.daemon.state == "connected":
                return
            time.sleep(0.02)
        raise AssertionError(f"Daemon failed to connect (state={self.daemon.state}, err={self.daemon.last_error})")

    def stop(self) -> None:
        if self.loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.daemon.stop(), self.loop)
            with contextlib.suppress(Exception):
                fut.result(timeout=4.0)
        if self._thread is not None:
            self._thread.join(timeout=4.0)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.daemon.run_forever())
        finally:
            self.loop.close()


def _make_machine(
    root: pathlib.Path,
    name: str,
    profiles: list[tuple[str, str | None, str | None, str]],
) -> tuple[pathlib.Path, dict[str, Any]]:
    """Create an isolated machine home with profiles: (local_name, org_uuid, acct_uuid, token_suffix)."""
    home = root / name
    home.mkdir(parents=True, exist_ok=True)
    for prof, org_u, acct_u, tok_s in profiles:
        cdir = home / (".claude" if prof == "default" else f".claude-{prof}")
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "oauth_token").write_text(f"sk-ant-oat01-{tok_s.ljust(48, 'X')}", encoding="utf-8")
        (cdir / "settings.json").write_text("{}", encoding="utf-8")
        if org_u:
            cfg = (home / ".claude.json") if prof == "default" else (cdir / ".claude.json")
            cfg.write_text(
                json.dumps(
                    {
                        "oauthAccount": {
                            "organizationUuid": org_u,
                            "accountUuid": acct_u or "usr-1",
                            "emailAddress": f"{prof}@example.com",
                            "billingType": "stripe_subscription",
                        }
                    }
                ),
                encoding="utf-8",
            )
    reg = build_default_registry(home=home)
    reg["claude_bin"] = "/bin/sh"
    save_registry(reg, home=home)
    return home, reg


def _wait_until(pred, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(0.03)
    assert pred(), "Condition did not become true within timeout"


@pytest.fixture
def coordinator(tmp_path):
    srv = FullProtocolTestServer(tmp_path / "coordinator.sqlite3")
    srv.start()
    yield srv
    srv.stop()


# ---------------------------------------------------------------------------
# 1. Real-Time Multi-Device Propagation, Identity & Reconciliation (3 Devices)
# ---------------------------------------------------------------------------


def test_three_devices_realtime_quota_reconciliation_different_setup_tokens(tmp_path, coordinator, monkeypatch):
    """MacBook, Windows & Linux with DIFFERENT setup tokens for same Claude account reconcile 80% -> 85% (not 165%)."""
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    org_a = "org-shared-1111"
    org_b = "org-shared-2222"

    mac, reg_mac = _make_machine(
        tmp_path,
        "mac",
        [("default", org_a, "usr-a", "mac-tok-a"), ("work", org_b, "usr-b", "mac-tok-b")],
    )
    win, reg_win = _make_machine(
        tmp_path,
        "win",
        [("default", org_a, "usr-a", "win-different-tok-a"), ("work-win", org_b, "usr-b", "win-different-tok-b")],
    )
    lin, reg_lin = _make_machine(
        tmp_path,
        "linux",
        [("default", org_a, "usr-a", "lin-third-tok-a"), ("work", org_b, "usr-b", "lin-third-tok-b")],
    )

    # Enroll all 3 computers using real bootstrap + single-use invites
    bootstrap_cloud_sync(coordinator.url, coordinator.bootstrap_secret, home=mac, auto_start=False)
    inv_win = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv_win["invite_code"], home=win, auto_start=False)
    # Single-use invite MUST fail if reused!
    with pytest.raises(CloudSyncError):
        join_cloud_sync(coordinator.url, inv_win["invite_code"], home=lin, auto_start=False)
    inv_lin = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv_lin["invite_code"], home=lin, auto_start=False)

    d_mac = DaemonThread(mac)
    d_win = DaemonThread(win)
    d_lin = DaemonThread(lin)
    d_mac.start()
    d_win.start()
    d_lin.start()
    try:
        gid_b = verified_global_account_id(org_b, "usr-b")
        now = time.time()
        resets = now + 86400.0

        # Windows observes account B ('work-win') at 80% weekly
        with database(win, write=True) as db:
            upsert_global_window(db, global_account_id=gid_b, window_name="seven_day", pct=80.0, resets_at=resets, status="allowed", observed_at=now - 20, source_machine=machine_id(win), now=now)
            enqueue_outbox(
                db,
                "quota_observation",
                {"global_account_id": gid_b, "window_name": "seven_day", "pct": 80.0, "resets_at": resets, "status": "allowed", "observed_at": now - 20, "source_machine": machine_id(win)},
                urgency="immediate",
            )
        notify_sync_daemon(win)

        # Propagates automatically to BOTH MacBook ('work') AND Linux ('work') in real time!
        def _mac_and_lin_see_80() -> bool:
            u_m = get_cached_usage("work", pathlib.Path(reg_mac["accounts"][1]["config_dir"]), home=mac)
            u_l = get_cached_usage("work", pathlib.Path(reg_lin["accounts"][1]["config_dir"]), home=lin)
            return bool(u_m and u_m.seven_day_pct == 80.0 and u_l and u_l.seven_day_pct == 80.0)

        _wait_until(_mac_and_lin_see_80, timeout=4.0)

        # MacBook subsequently observes 85% -> Windows & Linux converge to 85% (NEVER 165%!)
        with database(mac, write=True) as db:
            upsert_global_window(db, global_account_id=gid_b, window_name="seven_day", pct=85.0, resets_at=resets, status="allowed", observed_at=now, source_machine=machine_id(mac), now=now)
            enqueue_outbox(
                db,
                "quota_observation",
                {"global_account_id": gid_b, "window_name": "seven_day", "pct": 85.0, "resets_at": resets, "status": "allowed", "observed_at": now, "source_machine": machine_id(mac)},
                urgency="immediate",
            )
        notify_sync_daemon(mac)

        def _all_converged_85() -> bool:
            u_w = get_cached_usage("work-win", pathlib.Path(reg_win["accounts"][1]["config_dir"]), home=win)
            u_l = get_cached_usage("work", pathlib.Path(reg_lin["accounts"][1]["config_dir"]), home=lin)
            return bool(u_w and u_w.seven_day_pct == 85.0 and u_l and u_l.seven_day_pct == 85.0)

        _wait_until(_all_converged_85, timeout=4.0)

        # Verify all 3 devices appear online in /v1/devices!
        devs = list_cloud_devices_remote(home=mac)["devices"]
        assert len(devs) == 3
        assert sum(1 for d in devs if d["connected"]) == 3
    finally:
        d_mac.stop()
        d_win.stop()
        d_lin.stop()


# ---------------------------------------------------------------------------
# 2. Simultaneous Transactional Reservation Race Prevention
# ---------------------------------------------------------------------------


def test_simultaneous_cross_machine_reservations_prevent_double_allocation(tmp_path, coordinator, monkeypatch):
    """MacBook & Windows concurrently racing for last 5% of Account A get distinct accounts atomically."""
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    org_a = "org-race-a"
    org_b = "org-race-b"
    mac, reg_mac = _make_machine(tmp_path, "mac", [("default", org_a, "ua", "mt1"), ("work", org_b, "ub", "mt2")])
    win, reg_win = _make_machine(tmp_path, "win", [("default", org_a, "ua", "wt1"), ("work", org_b, "ub", "wt2")])

    bootstrap_cloud_sync(coordinator.url, coordinator.bootstrap_secret, home=mac, auto_start=False)
    inv = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv["invite_code"], home=win, auto_start=False)

    d_mac = DaemonThread(mac)
    d_win = DaemonThread(win)
    d_mac.start()
    d_win.start()
    try:
        gid_a = verified_global_account_id(org_a, "ua")
        gid_b = verified_global_account_id(org_b, "ub")
        now = time.time()

        # Account A: 88% used, resets in 1h (earliest-expiring score > Account B's score; fits ONE 7%
        # reservation: 88+7=95<=100, while TWO concurrent 7% reservations = 88+7+7=102>100 ->
        # coordinator MUST atomically grant Account A to Winner 1 and Account B to Winner 2!).
        # Account B: 20% used, resets in 5 days (ample capacity for the second concurrent machine!).
        with database(mac, write=True) as db:
            for gid, pct, r_off in ((gid_a, 88.0, 3600.0), (gid_b, 20.0, 5 * 86400.0)):
                upsert_global_window(db, global_account_id=gid, window_name="seven_day", pct=pct, resets_at=now + r_off, status="allowed", observed_at=now, source_machine=machine_id(mac), now=now)
                enqueue_outbox(
                    db,
                    "quota_observation",
                    {"global_account_id": gid, "window_name": "seven_day", "pct": pct, "resets_at": now + r_off, "status": "allowed", "observed_at": now, "source_machine": machine_id(mac)},
                    urgency="immediate",
                )
        notify_sync_daemon(mac)
        _wait_until(
            lambda: coordinator.emu.db.execute("SELECT count(*) FROM quota_windows").fetchone()[0] == 2
            and _count_table(win, "global_windows") == 2,
            timeout=4.0,
        )
        # Ensure Windows sees both windows locally too
        flush_sync_daemon(win)

        # Fire simultaneous reservations from MacBook and Windows in parallel threads!
        barrier = threading.Barrier(2)

        def _reserve_for(home_dir: pathlib.Path, reg: dict[str, Any], sess: str):
            barrier.wait()
            return decide_schedule(
                reg["accounts"],
                home_dir,
                model="claude-sonnet-4-6",
                threshold=99.0,
                dynamic_margin=False,
                reserve=True,
                session=sess,
                estimated_cost_pct=7.0,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_reserve_for, mac, reg_mac, "sess-mac-1")
            f2 = pool.submit(_reserve_for, win, reg_win, "sess-win-1")
            dec1 = f1.result()
            dec2 = f2.result()

        assert dec1.cloud_coordinated and dec2.cloud_coordinated
        assert dec1.selected is not None and dec2.selected is not None
        assert dec1.reservation_id and dec2.reservation_id
        assert dec1.fencing_token != dec2.fencing_token
        # CRITICAL INVARIANT: The two concurrent machines MUST NOT both be allocated Account A!
        assert {dec1.selected, dec2.selected} == {"default", "work"}

        # Idempotent replay returns exact same reservation_id & fencing_token!
        idemp_key = "idemp-exact-check-1"
        r_a = request_global_reservation(
            mac,
            idempotency_key=idemp_key,
            candidates=[{"global_account_id": gid_b, "local_profile": "work", "score": 50.0, "base_threshold": 96.0, "dynamic_margin": True, "priority": 2}],
            estimated_cost_pct=3.0,
            ttl_s=30.0,
        )
        r_b = request_global_reservation(
            mac,
            idempotency_key=idemp_key,
            candidates=[{"global_account_id": gid_b, "local_profile": "work", "score": 50.0, "base_threshold": 96.0, "dynamic_margin": True, "priority": 2}],
            estimated_cost_pct=3.0,
            ttl_s=30.0,
        )
        assert r_a and r_b and r_a["granted"] and r_b["granted"]
        assert r_a["reservation"]["reservation_id"] == r_b["reservation"]["reservation_id"]
        assert r_a["reservation"]["fencing_token"] == r_b["reservation"]["fencing_token"]

        # Renew & release cleanly
        ren = renew_global_reservation(mac, r_a["reservation"]["reservation_id"], r_a["reservation"]["fencing_token"], ttl_s=60.0)
        assert ren and ren["ok"]
        assert release_global_reservation_remote(mac, r_a["reservation"]["reservation_id"], r_a["reservation"]["fencing_token"])
    finally:
        d_mac.stop()
        d_win.stop()


# ---------------------------------------------------------------------------
# 3. Fable Model Isolation + Offline Disconnect + Reconnect Catch-up + Server Restart + Revocation
# ---------------------------------------------------------------------------


def test_offline_catchup_server_restart_fable_isolation_and_revocation(tmp_path, coordinator, monkeypatch):
    """Verify Fable model isolation propagation, offline outbox durability, server restart reconnect, and revocation."""
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    org_a = "org-fable-a"
    org_b = "org-fable-b"
    mac, reg_mac = _make_machine(tmp_path, "mac", [("default", org_a, "ua", "f1"), ("work", org_b, "ub", "f2")])
    win, reg_win = _make_machine(tmp_path, "win", [("default", org_a, "ua", "f3"), ("work", org_b, "ub", "f4")])

    bootstrap_cloud_sync(coordinator.url, coordinator.bootstrap_secret, home=mac, auto_start=False)
    inv = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv["invite_code"], home=win, auto_start=False)

    d_mac = DaemonThread(mac)
    d_win = DaemonThread(win)
    d_mac.start()
    d_win.start()
    try:
        gid_a = verified_global_account_id(org_a, "ua")
        now = time.time()

        # 1. Windows disconnects -> conservative offline scheduling (+5pp margin & cloud_stale=True)
        d_win.stop()
        dec_offline = decide_schedule(reg_win["accounts"], win, model="claude-sonnet-4-6", threshold=96.0)
        assert dec_offline.cloud_stale is True
        assert dec_offline.selected is not None

        # 2. While Windows is offline, MacBook observes Fable plan_ineligible on Account A
        with database(mac, write=True) as db:
            enqueue_outbox(
                db,
                "model_capability",
                {
                    "global_account_id": gid_a,
                    "model_family": "fable",
                    "state": "plan_ineligible",
                    "reason": "fable requires Max/extra usage",
                    "observed_at": now,
                    "source_machine": machine_id(mac),
                },
                urgency="immediate",
            )
        notify_sync_daemon(mac)
        _wait_until(lambda: coordinator.emu.db.execute("SELECT count(*) FROM model_capabilities").fetchone()[0] == 1)

        # 3. Coordinator restarts (simulating DO hibernation/eviction) — MacBook reconnects automatically!
        coordinator.restart_same_port()
        _wait_until(lambda: d_mac.daemon.state == "connected", timeout=6.0)

        # 4. Windows reconnects and catches up missed Fable capability automatically!
        d_win = DaemonThread(win)
        d_win.start()
        _wait_until(
            lambda: _count_table(win, "global_model_capabilities") == 1,
            timeout=4.0,
        )

        # Windows scheduler now excludes 'default' for Fable, while keeping 'default' eligible for Sonnet!
        dec_fable = decide_schedule(reg_win["accounts"], win, model="claude-fable-4-7")
        assert dec_fable.selected == "work"
        dec_sonnet = decide_schedule(reg_win["accounts"], win, model="claude-sonnet-4-6")
        assert any(a.account == "default" and a.eligible for a in dec_sonnet.accounts)

        # 5. Revoke Windows from MacBook -> coordinator kicks Windows WS (4003) & rejects subsequent HTTP calls!
        rev = revoke_cloud_device(machine_id(win), home=mac)
        assert rev["ok"]
        _wait_until(lambda: d_win.daemon.state == "revoked", timeout=5.0)
        with pytest.raises(CloudSyncError):
            list_cloud_devices_remote(home=win)
    finally:
        d_mac.stop()
        d_win.stop()


def _count_table(home: pathlib.Path, table: str) -> int:
    with database(home, write=False) as db:
        return int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


# ---------------------------------------------------------------------------
# 4. Global Analytics Equivalence Across Machines + Compaction (Zero Double-Count)
# ---------------------------------------------------------------------------


def test_global_analytics_equivalence_and_compaction_zero_double_count(tmp_path, coordinator, monkeypatch):
    """MacBook, Windows, and a freshly joined Linux machine after 90d compaction produce IDENTICAL global totals."""
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    org_shared = "org-an-1111"
    mac, reg_mac = _make_machine(tmp_path, "mac", [("work", org_shared, "u1", "a1")])
    win, reg_win = _make_machine(tmp_path, "win", [("work-win", org_shared, "u1", "a2")])
    lin_fresh, reg_lin = _make_machine(tmp_path, "lin_fresh", [("work-lin", org_shared, "u1", "a3")])

    bootstrap_cloud_sync(coordinator.url, coordinator.bootstrap_secret, home=mac, auto_start=False)
    inv_w = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv_w["invite_code"], home=win, auto_start=False)

    gid = verified_global_account_id(org_shared, "u1")
    now = time.time()
    old_ts = now - 120 * 86400.0  # > 90 days ago (will be compacted into analytics_daily_rollup!)

    # MacBook records 2 messages (1 old, 1 today); Windows records 2 messages (1 old, 1 today)
    def _record_and_enqueue(home: pathlib.Path, local_prof: str, msg_id: str, ts: float, inp: int, out: int):
        mid = machine_id(home)
        with database(home, write=True) as db:
            mkey = record_message(
                db,
                message_id=msg_id,
                account=local_prof,
                global_account_id=gid,
                model="claude-sonnet-4-6",
                session="s1",
                project="/Users/test/repo",
                input_tokens=inp,
                output_tokens=out,
                cache_creation_tokens=100,
                cache_read_tokens=400,
                machine=mid,
                now=ts,
            )
            enqueue_outbox(
                db,
                "analytics_message",
                {
                    "msg_key": mkey,
                    "at": ts,
                    "global_account_id": gid,
                    "model": "claude-sonnet-4-6",
                    "session_id": "s1",
                    "project_hash": hash_project("/Users/test/repo"),
                    "machine_id": mid,
                    "input_tokens": inp,
                    "output_tokens": out,
                    "cache_creation": 100,
                    "cache_read": 400,
                    "cache_5m": 0,
                    "cache_1h": 0,
                    "thinking_tokens": 0,
                    "cost_usd": 0.05,
                    "source": "router-sse",
                },
                urgency="batched",
                now=ts,
            )

    _record_and_enqueue(mac, "work", "m-mac-old", old_ts, 1000, 300)
    _record_and_enqueue(mac, "work", "m-mac-now", now - 60, 2000, 500)
    _record_and_enqueue(win, "work-win", "m-win-old", old_ts + 30, 1500, 400)
    _record_and_enqueue(win, "work-win", "m-win-now", now - 30, 2500, 600)

    # Push from Mac & Win via HTTP RPC, pull both, THEN compact >90d rows on coordinator!
    sync_now_http(home=mac)
    sync_now_http(home=win)
    sync_now_http(home=mac)

    compacted_n = coordinator.emu.compact_old_data(retention_days=90)
    assert compacted_n == 2

    # Force snapshot sync on Mac (already has raw rows!) to prove rollups are NOT double-counted!
    sync_now_http(home=mac, force_snapshot=True)
    sync_now_http(home=win, force_snapshot=True)

    # Now a 3rd fresh computer joins AFTER compaction (receives 2 raw rows + 2 compacted rollup rows!)
    inv_l = create_cloud_invite(home=mac)
    join_cloud_sync(coordinator.url, inv_l["invite_code"], home=lin_fresh, auto_start=False)
    sync_now_http(home=lin_fresh, force_snapshot=True)

    an_mac = compute_analytics(mac, range_name="all", group_by="account", scope="global", now=now)
    an_win = compute_analytics(win, range_name="all", group_by="account", scope="global", now=now)
    an_lin = compute_analytics(lin_fresh, range_name="all", group_by="account", scope="global", now=now)

    expected_input = 1000 + 2000 + 1500 + 2500
    expected_output = 300 + 500 + 400 + 600
    for label, an in (("mac", an_mac), ("win", an_win), ("lin_fresh", an_lin)):
        t = an["totals"]
        assert t["responses"] == 4, f"{label} responses mismatch: {t}"
        assert t["input_tokens"] == expected_input, f"{label} input mismatch: {t}"
        assert t["output_tokens"] == expected_output, f"{label} output mismatch: {t}"
        assert t["cache_read_tokens"] == 1600, f"{label} cache_read mismatch: {t}"
        # Unified into ONE account row despite different local profile names ('work' vs 'work-win' vs 'work-lin')!
        assert len(an["breakdown"]) == 1

    # Fresh Linux machine MUST have merged compacted rollups!
    assert an_lin["rollups_merged"] == 2
    # Local scope on MacBook shows ONLY MacBook's 2 responses!
    an_mac_local = compute_analytics(mac, range_name="all", group_by="account", scope="local", now=now)
    assert an_mac_local["totals"]["responses"] == 2
    assert an_mac_local["totals"]["input_tokens"] == 3000

    # --by machine attributes both machines cleanly
    an_by_machine = compute_analytics(lin_fresh, range_name="all", group_by="machine", scope="global", now=now)
    by_m = {b["label"]: b["input_tokens"] for b in an_by_machine["breakdown"]}
    assert by_m[machine_id(mac)] == 3000
    assert by_m[machine_id(win)] == 4000


# ---------------------------------------------------------------------------
# 5. Privacy Firewall, CLI Commands & 6-Tab TUI Rendering with Cloud State
# ---------------------------------------------------------------------------


def test_cloud_backup_contains_zero_secrets_and_cli_tui_integration(tmp_path, coordinator, monkeypatch, capsys):
    """Verify /v1/backup contains zero credentials/paths, and CLI + 6-tab TUI render cleanly."""
    mac, reg_mac = _make_machine(
        tmp_path,
        "mac",
        [("default", "org-cli-1", "usr-cli-1", "super-secret-token-value-12345"), ("backup", None, None, "second-secret-67890")],
    )
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(mac))
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    monkeypatch.setenv("CLAUDE_HUB_NO_NOTIFY", "1")
    monkeypatch.setenv("CLAUDE_HUB_BOOTSTRAP_SECRET", coordinator.bootstrap_secret)

    # CLI: sync init <url> --no-auto-start --json
    assert cli_main(["sync", "init", coordinator.url, "--no-auto-start", "--json"]) == 0
    out_init = json.loads(capsys.readouterr().out)
    assert out_init["ok"] is True

    # Start daemon for live CLI + TUI inspection
    d_mac = DaemonThread(mac)
    d_mac.start()
    try:
        # CLI: sync now, status, devices, doctor, accounts identity, accounts link, stats --global/--local
        assert cli_main(["sync", "now", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["ok"] is True

        assert cli_main(["sync", "status", "--json"]) == 0
        st_j = json.loads(capsys.readouterr().out)
        assert st_j["cloud"]["configured"] is True
        assert st_j["cloud"]["connected"] is True

        assert cli_main(["sync", "devices", "--json"]) == 0
        assert len(json.loads(capsys.readouterr().out)["devices"]) == 1

        assert cli_main(["sync", "doctor", "--json"]) == 0
        doc_j = json.loads(capsys.readouterr().out)
        assert doc_j["failures"] == 0

        assert cli_main(["accounts", "identity", "--json"]) == 0
        id_j = json.loads(capsys.readouterr().out)
        assert len(id_j["local_identities"]) == 2

        assert cli_main(["accounts", "link", "backup", "shared-backup", "--json"]) == 0
        lk_j = json.loads(capsys.readouterr().out)
        assert lk_j["verification_level"] == "confirmed"

        assert cli_main(["stats", "--global", "--by", "machine", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["scope"] == "global"

        assert cli_main(["stats", "--local", "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["scope"] == "local"

        # Metrics & credential-free backup verification
        metrics = fetch_cloud_metrics(home=mac)
        assert metrics["free_tier_daily_req_limit"] == 100_000
        backup = fetch_cloud_backup(home=mac)
        backup_str = json.dumps(backup)
        assert "sk-ant-" not in backup_str
        assert "super-secret-token" not in backup_str
        assert "second-secret" not in backup_str
        assert "chd_" not in backup_str
        assert "/Users/" not in backup_str

        # Verify TUI renders all 6 tabs cleanly (including Tab 6 Sync & Health with cloud devices)
        tdata = load_tui_data(mac, range_name="7d", group_by="account", scope="global")
        for tab_idx in range(len(TUI_TABS)):
            st_ui = TuiState(tab=tab_idx)
            lines = render_frame(st_ui, tdata, width=100, height=32, color=False)
            assert len(lines) <= 32
            assert all(len(ln) <= 100 for ln in lines)
        tab6_txt = "\n".join(render_frame(TuiState(tab=5), tdata, width=100, height=36, color=False))
        assert "REAL-TIME CLOUD COORDINATION" in tab6_txt
        assert "MACHINES" in tab6_txt
        assert "GLOBAL RESERVATIONS" in tab6_txt
    finally:
        d_mac.stop()
