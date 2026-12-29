"""Local-first asyncio cloud synchronization daemon and Cloudflare Durable Object client.

Architecture (ADR-007):
  * Maintains ONE persistent, authenticated WebSocket connection per machine to the
    personal Cloudflare Workers + SQLite Durable Object coordinator.
  * Never proxies Claude inference traffic, never uploads OAuth/setup/refresh tokens,
    API keys, prompts, responses, PIDs, or local absolute paths.
  * Applies all coordinator snapshots, catch-up events, broadcasts, and presence updates
    into the local SQLite ledger (Schema v3) so CLI, TUI, router, and scheduler read
    fresh synchronized state locally with zero cloud polling overhead.
  * Exposes a secret-authenticated loopback IPC server for instant outbox wake-ups
    and transactional cross-machine workload reservations.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import http.client
import json
import os
import pathlib
import random
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from . import __version__
from .compat import IS_WINDOWS, create_ssl_context, file_lock, os_label, pid_alive, secure_chmod
from .config import load_registry
from .errors import CloudSyncError, ConfigurationError, SyncFirewallError
from .identity import global_to_local_map, sync_local_identities
from .ledger import (
    ack_outbox,
    apply_cloud_event,
    apply_cloud_snapshot,
    assert_cloud_payload_clean,
    database,
    get_sync_state,
    nack_outbox,
    outbox_stats,
    pending_outbox,
    release_global_reservation,
    set_sync_state,
    upsert_cloud_device,
    upsert_global_reservation,
)
from .paths import atomic_write_text, ensure_private_real_dir, local_dir, machine_id, resolve_home

DEFAULT_PING_INTERVAL_S = 55.0
DEFAULT_BATCH_INTERVAL_S = 15.0
DEFAULT_BATCH_SIZE = 25
MAX_PUSH_BATCH = 100
BACKOFF_MIN_S = 0.5
BACKOFF_MAX_S = 60.0


# ---------------------------------------------------------------------------
# Paths & Local Config (strictly 0600, never synced or exported)
# ---------------------------------------------------------------------------


def cloud_config_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "cloud-sync.json"


def sync_daemon_info_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "sync-daemon.json"


def sync_status_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "sync-status.json"


def sync_daemon_log_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "sync-daemon.log"


def normalize_cloud_url(raw_url: str) -> str:
    """Validate and normalize a coordinator URL into its canonical HTTP(S) base URL."""
    u = raw_url.strip().rstrip("/")
    if not u:
        raise ConfigurationError("Coordinator URL is required.")
    if u.startswith("wss://"):
        u = "https://" + u[len("wss://") :]
    elif u.startswith("ws://"):
        u = "http://" + u[len("ws://") :]
    elif "://" not in u:
        u = "https://" + u
    parsed = urllib.parse.urlparse(u)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ConfigurationError(f"Invalid coordinator URL: {raw_url!r}")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ConfigurationError(
            f"Refusing unencrypted http:// coordinator URL for non-loopback host '{host}'. Use https://."
        )
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")


def http_to_ws_url(base_http_url: str, path: str = "/v1/ws") -> str:
    base = normalize_cloud_url(base_http_url)
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :] + path
    return "ws://" + base[len("http://") :] + path


def load_cloud_config(home: pathlib.Path | None = None) -> dict[str, Any] | None:
    p = cloud_config_path(home)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_cloud_config(cfg: dict[str, Any], home: pathlib.Path | None = None) -> pathlib.Path:
    base = local_dir(home)
    ensure_private_real_dir(base)
    p = cloud_config_path(home)
    atomic_write_text(p, json.dumps(cfg, indent=2, sort_keys=True) + "\n", mode=0o600)
    return p


def is_cloud_sync_configured(home: pathlib.Path | None = None) -> bool:
    cfg = load_cloud_config(home)
    return bool(cfg and cfg.get("enabled", True) and cfg.get("url") and cfg.get("device_token"))


def read_daemon_info(home: pathlib.Path | None = None) -> dict[str, Any] | None:
    p = sync_daemon_info_path(home)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        pid = data.get("pid")
        if not pid_alive(pid, strict=False):
            return None
        return data
    except (OSError, ValueError):
        return None


def read_sync_status_file(home: pathlib.Path | None = None) -> dict[str, Any]:
    p = sync_status_path(home)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_cloud_sync_connected(home: pathlib.Path | None = None) -> bool:
    """Fast local check (no network/IPC) used by scheduler/router to detect cloud staleness."""
    if not is_cloud_sync_configured(home):
        return False
    info = read_daemon_info(home)
    if not info:
        return False
    st = read_sync_status_file(home)
    if st.get("state") != "connected":
        return False
    updated = float(st.get("updated_at") or 0.0)
    return (time.time() - updated) < 300.0


# ---------------------------------------------------------------------------
# Authenticated HTTPS Enrollment & Administration Client (Zero Extra Deps)
# ---------------------------------------------------------------------------


def _cloud_http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = normalize_cloud_url(base_url) + path
    hdrs = {
        "Accept": "application/json",
        "User-Agent": f"claude-hub/{__version__}",
    }
    if headers:
        hdrs.update(headers)
    data: bytes | None = None
    if body is not None:
        assert_cloud_payload_clean(body)
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        hdrs["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    ctx = create_ssl_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return parsed if isinstance(parsed, dict) else {"data": parsed}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        msg = err_body
        with contextlib.suppress(ValueError):
            ej = json.loads(err_body)
            if isinstance(ej, dict):
                msg = str(ej.get("message") or ej.get("error") or err_body)
        raise CloudSyncError(f"Cloud coordinator HTTP {exc.code} on {path}: {msg}") from exc
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        raise CloudSyncError(f"Cloud coordinator unreachable at {url}: {exc}") from exc


def _auth_headers(cfg: dict[str, Any]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {cfg['device_token']}",
        "X-Claude-Hub-Workspace": str(cfg.get("workspace_id") or "default"),
        "X-Claude-Hub-Hostname": socket.gethostname()[:64],
        "X-Claude-Hub-Platform": os_label()[:32],
        "X-Claude-Hub-Version": __version__,
    }


def _require_cloud_config(home: pathlib.Path | None = None) -> dict[str, Any]:
    cfg = load_cloud_config(home)
    if not cfg or not cfg.get("url") or not cfg.get("device_token"):
        raise CloudSyncError(
            "Cloud sync is not configured on this machine. Run `claude-hub sync init <url>` "
            "or `claude-hub sync join <url> --code <invite>`."
        )
    return cfg


def cloud_health_check(url: str, *, timeout: float = 8.0) -> dict[str, Any]:
    return _cloud_http_json(url, "GET", "/health", timeout=timeout)


def bootstrap_cloud_sync(
    url: str,
    bootstrap_secret: str,
    *,
    workspace_id: str = "default",
    home: pathlib.Path | None = None,
    auto_start: bool = True,
) -> dict[str, Any]:
    """Initialize a personal workspace on the Cloudflare coordinator and enroll this computer."""
    h = home or resolve_home()
    norm_url = normalize_cloud_url(url)
    mid = machine_id(h)
    resp = _cloud_http_json(
        norm_url,
        "POST",
        "/v1/workspaces/bootstrap",
        body={
            "machine_id": mid,
            "hostname": socket.gethostname()[:64],
            "platform": os_label()[:32],
            "app_version": __version__,
        },
        headers={
            "X-Claude-Hub-Bootstrap": bootstrap_secret.strip(),
            "X-Claude-Hub-Workspace": workspace_id.strip() or "default",
        },
    )
    token = str(resp.get("device_token") or "")
    dev_id = str(resp.get("device_id") or "")
    if not token or not dev_id:
        raise CloudSyncError("Coordinator bootstrap response missing device_token or device_id.")

    cfg = {
        "enabled": True,
        "auto_start": bool(auto_start),
        "url": norm_url,
        "workspace_id": str(resp.get("workspace_id") or workspace_id or "default"),
        "device_id": dev_id,
        "machine_id": mid,
        "device_token": token,
        "enrolled_at": time.time(),
    }
    save_cloud_config(cfg, home=h)
    with contextlib.suppress(Exception):
        reg = load_registry(h)
        sync_local_identities(reg, home=h, enqueue_sync=True)
    return {
        "ok": True,
        "url": norm_url,
        "workspace_id": cfg["workspace_id"],
        "device_id": dev_id,
        "machine_id": mid,
        "server_version": resp.get("server_version"),
    }


def create_cloud_invite(*, home: pathlib.Path | None = None, ttl_minutes: int = 15) -> dict[str, Any]:
    """Mint a single-use, short-lived enrollment code for adding another computer."""
    cfg = _require_cloud_config(home)
    return _cloud_http_json(
        cfg["url"],
        "POST",
        "/v1/devices/invite",
        body={"ttl_minutes": max(1, min(60, int(ttl_minutes)))},
        headers=_auth_headers(cfg),
    )


def join_cloud_sync(
    url: str,
    invite_code: str,
    *,
    workspace_id: str = "default",
    home: pathlib.Path | None = None,
    auto_start: bool = True,
) -> dict[str, Any]:
    """Enroll this computer into an existing workspace using a single-use invite code."""
    h = home or resolve_home()
    norm_url = normalize_cloud_url(url)
    mid = machine_id(h)
    resp = _cloud_http_json(
        norm_url,
        "POST",
        "/v1/devices/enroll",
        body={
            "invite_code": invite_code.strip(),
            "machine_id": mid,
            "hostname": socket.gethostname()[:64],
            "platform": os_label()[:32],
            "app_version": __version__,
        },
        headers={"X-Claude-Hub-Workspace": workspace_id.strip() or "default"},
    )
    token = str(resp.get("device_token") or "")
    dev_id = str(resp.get("device_id") or "")
    if not token or not dev_id:
        raise CloudSyncError("Coordinator enrollment response missing device_token or device_id.")

    cfg = {
        "enabled": True,
        "auto_start": bool(auto_start),
        "url": norm_url,
        "workspace_id": str(resp.get("workspace_id") or workspace_id or "default"),
        "device_id": dev_id,
        "machine_id": mid,
        "device_token": token,
        "enrolled_at": time.time(),
    }
    save_cloud_config(cfg, home=h)
    with contextlib.suppress(Exception):
        reg = load_registry(h)
        sync_local_identities(reg, home=h, enqueue_sync=True)
    return {
        "ok": True,
        "url": norm_url,
        "workspace_id": cfg["workspace_id"],
        "device_id": dev_id,
        "machine_id": mid,
        "server_version": resp.get("server_version"),
    }


def list_cloud_devices_remote(*, home: pathlib.Path | None = None) -> dict[str, Any]:
    cfg = _require_cloud_config(home)
    resp = _cloud_http_json(cfg["url"], "GET", "/v1/devices", headers=_auth_headers(cfg))
    # Update local cache too
    h = home or resolve_home()
    with contextlib.suppress(Exception), database(h, write=True) as db:
        for d in resp.get("devices") or []:
            if isinstance(d, dict) and d.get("machine_id"):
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
    return resp


def revoke_cloud_device(target_id: str, *, home: pathlib.Path | None = None) -> dict[str, Any]:
    cfg = _require_cloud_config(home)
    encoded = urllib.parse.quote(target_id.strip(), safe="")
    return _cloud_http_json(
        cfg["url"],
        "POST",
        f"/v1/devices/{encoded}/revoke",
        body={},
        headers=_auth_headers(cfg),
    )


def fetch_cloud_metrics(*, home: pathlib.Path | None = None, timeout: float = 10.0) -> dict[str, Any]:
    cfg = _require_cloud_config(home)
    return _cloud_http_json(cfg["url"], "GET", "/v1/metrics", headers=_auth_headers(cfg), timeout=timeout)


def fetch_cloud_backup(*, home: pathlib.Path | None = None, timeout: float = 20.0) -> dict[str, Any]:
    cfg = _require_cloud_config(home)
    return _cloud_http_json(cfg["url"], "GET", "/v1/backup", headers=_auth_headers(cfg), timeout=timeout)


def sync_now_http(*, home: pathlib.Path | None = None, force_snapshot: bool = False) -> dict[str, Any]:
    """One-shot HTTPS RPC sync (push outbox + pull catch-up/snapshot) when daemon is offline."""
    h = home or resolve_home()
    cfg = _require_cloud_config(h)
    mid = machine_id(h)
    hdrs = _auth_headers(cfg)
    reg = load_registry(h)
    g2l = global_to_local_map(reg, h)

    pushed = 0
    acked = 0
    rejected: list[Any] = []
    while True:
        with database(h, write=False) as db:
            batch = pending_outbox(db, limit=MAX_PUSH_BATCH)
        if not batch:
            break
        payload_events = [
            {
                "op_id": item["op_id"],
                "event_type": item["event_type"],
                "urgency": item["urgency"],
                "payload": item["payload"],
                "created_at": item["created_at"],
            }
            for item in batch
        ]
        pushed += len(payload_events)
        resp = _cloud_http_json(
            cfg["url"],
            "POST",
            "/v1/rpc",
            body={"action": "push_events", "events": payload_events},
            headers=hdrs,
        )
        ack_ids = [str(x) for x in (resp.get("acked_op_ids") or [])]
        rej = resp.get("rejected") or []
        rejected.extend(rej)
        with database(h, write=True) as db:
            acked += ack_outbox(db, ack_ids)
            for r in rej:
                if isinstance(r, dict) and r.get("op_id"):
                    nack_outbox(db, [str(r["op_id"])], str(r.get("error") or "rejected"))
            if isinstance(resp.get("head_seq"), int):
                set_sync_state(db, "cloud_head_seq_seen", str(resp["head_seq"]))
        if len(batch) < MAX_PUSH_BATCH:
            break

    with database(h, write=False) as db:
        last_seq = 0 if force_snapshot else int(get_sync_state(db, "cloud_last_seq", "0") or "0")
    pull_action = "snapshot" if force_snapshot else "hello"
    pull_resp = _cloud_http_json(
        cfg["url"],
        "POST",
        "/v1/rpc",
        body={"action": pull_action, "last_seq": last_seq},
        headers=hdrs,
    )
    applied = 0
    with database(h, write=True) as db:
        if pull_resp.get("type") == "snapshot":
            counts = apply_cloud_snapshot(db, pull_resp, local_machine_id=mid, local_profile_by_gid=g2l)
            applied = sum(counts.values())
        elif pull_resp.get("type") == "catchup":
            for d in pull_resp.get("devices") or []:
                if isinstance(d, dict) and d.get("machine_id"):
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
            for ev in pull_resp.get("events") or []:
                if apply_cloud_event(db, ev, local_machine_id=mid, local_profile_by_gid=g2l):
                    applied += 1
            if isinstance(pull_resp.get("head_seq"), int):
                set_sync_state(db, "cloud_last_seq", str(pull_resp["head_seq"]))
            set_sync_state(db, "cloud_last_sync_at", str(time.time()))

    return {
        "ok": True,
        "transport": "https-rpc",
        "pushed": pushed,
        "acked": acked,
        "rejected": rejected,
        "applied": applied,
        "pull_mode": pull_resp.get("type"),
        "head_seq": pull_resp.get("head_seq"),
    }


# ---------------------------------------------------------------------------
# Local Loopback IPC Client (non-blocking, bounded timeouts)
# ---------------------------------------------------------------------------


def _ipc_request(
    home: pathlib.Path | None,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    info = read_daemon_info(home)
    if not info:
        return None
    port = int(info.get("port") or 0)
    secret = str(info.get("secret") or "")
    if port <= 0 or not secret:
        return None
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else b""
        hdrs = {
            "X-Claude-Hub-Secret": secret,
            "Content-Type": "application/json",
            "Content-Length": str(len(raw)),
        }
        conn.request(method, path, body=raw if body is not None else None, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            return None
        parsed = json.loads(data) if data.strip() else {}
        return parsed if isinstance(parsed, dict) else None
    except (OSError, http.client.HTTPException, ValueError, TimeoutError):
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def notify_sync_daemon(home: pathlib.Path | None = None) -> bool:
    """Signal the local sync daemon to flush newly enqueued outbox events immediately (<5ms)."""
    if not is_cloud_sync_configured(home):
        return False
    res = _ipc_request(home, "POST", "/_sync/notify", body={}, timeout=0.2)
    return bool(res and res.get("ok"))


def flush_sync_daemon(
    home: pathlib.Path | None = None,
    *,
    force_snapshot: bool = False,
    timeout: float = 8.0,
) -> dict[str, Any] | None:
    return _ipc_request(
        home,
        "POST",
        "/_sync/flush",
        body={"force_snapshot": bool(force_snapshot)},
        timeout=timeout,
    )


def request_global_reservation(
    home: pathlib.Path | None,
    *,
    idempotency_key: str,
    candidates: list[dict[str, Any]],
    session_id: str | None = None,
    model: str | None = None,
    estimated_cost_pct: float = 3.0,
    ttl_s: float = 45.0,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """Request an atomic cross-machine workload reservation from the coordinator via local daemon.

    Returns ``None`` if cloud sync is unconfigured, offline, or times out — callers then fall
    back cleanly to local-first conservative scheduling without stalling Claude Code.
    """
    if not is_cloud_sync_connected(home):
        return None
    return _ipc_request(
        home,
        "POST",
        "/_sync/reserve",
        body={
            "idempotency_key": idempotency_key,
            "session_id": session_id,
            "model": model,
            "estimated_cost_pct": float(estimated_cost_pct),
            "ttl_s": float(ttl_s),
            "candidates": candidates,
        },
        timeout=timeout,
    )


def renew_global_reservation(
    home: pathlib.Path | None,
    reservation_id: str,
    fencing_token: int,
    *,
    ttl_s: float = 45.0,
    timeout: float = 1.0,
) -> dict[str, Any] | None:
    if not is_cloud_sync_connected(home):
        return None
    return _ipc_request(
        home,
        "POST",
        "/_sync/renew",
        body={
            "reservation_id": reservation_id,
            "fencing_token": int(fencing_token),
            "ttl_s": float(ttl_s),
        },
        timeout=timeout,
    )


def release_global_reservation_remote(
    home: pathlib.Path | None,
    reservation_id: str,
    fencing_token: int | None = None,
    *,
    timeout: float = 1.0,
) -> bool:
    if not is_cloud_sync_configured(home):
        return False
    body: dict[str, Any] = {"reservation_id": reservation_id}
    if fencing_token is not None:
        body["fencing_token"] = int(fencing_token)
    res = _ipc_request(home, "POST", "/_sync/release", body=body, timeout=timeout)
    return bool(res and res.get("ok"))


def get_sync_daemon_status(home: pathlib.Path | None = None, *, query_ipc: bool = True) -> dict[str, Any]:
    """Return current cloud sync status combining live IPC (if running) with local SQLite cache."""
    h = home or resolve_home()
    cfg = load_cloud_config(h)
    configured = bool(cfg and cfg.get("url") and cfg.get("device_token"))
    info = read_daemon_info(h)
    live = _ipc_request(h, "GET", "/_sync/status", timeout=0.6) if (query_ipc and info) else None
    cached = read_sync_status_file(h)

    pending = {"pending_immediate": 0, "pending_batched": 0, "pending_total": 0, "ready": 0, "acked": 0, "failed": 0}
    last_seq = 0
    last_sync_at = 0.0
    devices_n = 0
    connected_devices_n = 0
    active_res_n = 0
    with contextlib.suppress(Exception), database(h, write=False) as db:
        pending = outbox_stats(db)
        last_seq = int(get_sync_state(db, "cloud_last_seq", "0") or "0")
        last_sync_at = float(get_sync_state(db, "cloud_last_sync_at", "0") or "0")
        devices_n = int(db.execute("SELECT count(*) FROM cloud_devices WHERE revoked_at IS NULL").fetchone()[0])
        connected_devices_n = int(
            db.execute("SELECT count(*) FROM cloud_devices WHERE revoked_at IS NULL AND connected=1").fetchone()[0]
        )
        active_res_n = int(
            db.execute(
                "SELECT count(*) FROM global_reservations WHERE state='active' AND expires_at > ?",
                (time.time(),),
            ).fetchone()[0]
        )

    base: dict[str, Any] = {
        "configured": configured,
        "enabled": bool(cfg.get("enabled", True)) if cfg else False,
        "url": cfg.get("url") if cfg else None,
        "workspace_id": cfg.get("workspace_id") if cfg else None,
        "device_id": cfg.get("device_id") if cfg else None,
        "machine_id": machine_id(h),
        "daemon_running": bool(info),
        "daemon_pid": info.get("pid") if info else None,
        "daemon_port": info.get("port") if info else None,
        "state": (live or cached).get("state", "unconfigured" if not configured else ("stopped" if not info else "starting")),
        "connected": bool(live and live.get("state") == "connected") if live else (bool(info) and cached.get("state") == "connected"),
        "rtt_ms": (live or cached).get("rtt_ms"),
        "last_ack_at": (live or cached).get("last_ack_at"),
        "last_event_at": (live or cached).get("last_event_at"),
        "connected_since": (live or cached).get("connected_since"),
        "reconnect_count": (live or cached).get("reconnect_count", 0),
        "last_error": (live or cached).get("last_error"),
        "bytes_sent": (live or cached).get("bytes_sent", 0),
        "bytes_received": (live or cached).get("bytes_received", 0),
        "frames_sent": (live or cached).get("frames_sent", 0),
        "frames_received": (live or cached).get("frames_received", 0),
        "head_seq": (live or cached).get("head_seq", last_seq),
        "last_seq": last_seq,
        "last_sync_at": last_sync_at,
        "outbox": pending,
        "devices_total": devices_n,
        "devices_connected": connected_devices_n,
        "active_reservations": active_res_n,
        "cloud_metrics": (live or cached).get("cloud_metrics"),
    }
    return base


# ---------------------------------------------------------------------------
# Daemon Process Lifecycle Management (Cross-Platform macOS / Linux / Windows)
# ---------------------------------------------------------------------------


def ensure_sync_daemon_running(
    home: pathlib.Path | None = None,
    *,
    wait_s: float = 2.0,
) -> dict[str, Any] | None:
    """Start the local cloud-sync daemon if configured & not already running (lock-serialized)."""
    h = home or resolve_home()
    cfg = load_cloud_config(h)
    if not cfg or not cfg.get("enabled", True) or not cfg.get("auto_start", True):
        return None
    existing = read_daemon_info(h)
    if existing:
        return existing

    base = local_dir(h)
    ensure_private_real_dir(base)
    with file_lock(base / ".sync-daemon.start.lock", timeout=8.0):
        existing = read_daemon_info(h)
        if existing:
            return existing
        log_path = sync_daemon_log_path(h)
        env = dict(os.environ)
        env["CLAUDE_HUB_HOME"] = str(h)
        cmd = [sys.executable, "-m", "claude_hub.cloud_sync", "--home", str(h)]
        spawn_kw: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "env": env,
            "close_fds": True,
        }
        if IS_WINDOWS:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            spawn_kw["creationflags"] = flags
        else:
            spawn_kw["start_new_session"] = True
        with open(log_path, "ab") as log_fh:
            secure_chmod(log_path, 0o600)
            spawn_kw["stdout"] = log_fh
            spawn_kw["stderr"] = log_fh
            subprocess.Popen(cmd, **spawn_kw)

        deadline = time.monotonic() + max(0.2, wait_s)
        while time.monotonic() < deadline:
            info = read_daemon_info(h)
            if info:
                return info
            time.sleep(0.05)
    return read_daemon_info(h)


def stop_sync_daemon(home: pathlib.Path | None = None, *, timeout: float = 3.0) -> bool:
    """Gracefully stop the running local cloud-sync daemon."""
    h = home or resolve_home()
    info = read_daemon_info(h)
    if not info:
        sync_daemon_info_path(h).unlink(missing_ok=True)
        return False
    pid = int(info.get("pid") or 0)
    _ipc_request(h, "POST", "/_sync/stop", body={}, timeout=1.0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid, strict=False):
            sync_daemon_info_path(h).unlink(missing_ok=True)
            return True
        time.sleep(0.05)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    time.sleep(0.1)
    sync_daemon_info_path(h).unlink(missing_ok=True)
    return True


# ---------------------------------------------------------------------------
# Persistent Asyncio WebSocket Sync Daemon Implementation
# ---------------------------------------------------------------------------


class CloudSyncDaemon:
    """In-process or standalone asyncio daemon maintaining 1 persistent WSS per machine."""

    def __init__(
        self,
        home: pathlib.Path,
        *,
        ping_interval: float | None = None,
        batch_interval: float | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self.home = home
        self.machine_id = machine_id(home)
        self.ping_interval = float(
            ping_interval
            if ping_interval is not None
            else os.environ.get("CLAUDE_HUB_SYNC_PING_S", DEFAULT_PING_INTERVAL_S)
        )
        self.batch_interval = float(
            batch_interval
            if batch_interval is not None
            else os.environ.get("CLAUDE_HUB_SYNC_BATCH_S", DEFAULT_BATCH_INTERVAL_S)
        )
        self.batch_size = max(1, int(batch_size))

        self.secret = secrets.token_hex(24)
        self.ipc_port: int = 0
        self._ipc_server: asyncio.AbstractServer | None = None
        self._ws: Any = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}

        # Runtime telemetry
        self.state: str = "starting"
        self.started_at: float = time.time()
        self.connected_since: float | None = None
        self.last_ack_at: float | None = None
        self.last_event_at: float | None = None
        self.last_ping_sent: float | None = None
        self.rtt_ms: float | None = None
        self.reconnect_count: int = 0
        self.last_error: str | None = None
        self.head_seq: int = 0
        self.bytes_sent: int = 0
        self.bytes_received: int = 0
        self.frames_sent: int = 0
        self.frames_received: int = 0
        self.cloud_metrics: dict[str, Any] | None = None
        self._last_batch_flush: float = 0.0

    def _status_snapshot(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "port": self.ipc_port,
            "version": __version__,
            "machine_id": self.machine_id,
            "state": self.state,
            "started_at": self.started_at,
            "connected_since": self.connected_since,
            "last_ack_at": self.last_ack_at,
            "last_event_at": self.last_event_at,
            "rtt_ms": round(self.rtt_ms, 2) if self.rtt_ms is not None else None,
            "reconnect_count": self.reconnect_count,
            "last_error": self.last_error,
            "head_seq": self.head_seq,
            "bytes_sent": self.bytes_sent,
            "bytes_received": self.bytes_received,
            "frames_sent": self.frames_sent,
            "frames_received": self.frames_received,
            "cloud_metrics": self.cloud_metrics,
            "updated_at": time.time(),
        }

    def _persist_status(self) -> None:
        with contextlib.suppress(OSError):
            atomic_write_text(
                sync_status_path(self.home),
                json.dumps(self._status_snapshot(), separators=(",", ":")) + "\n",
                mode=0o600,
            )

    def _local_profile_map(self) -> dict[str, str]:
        with contextlib.suppress(Exception):
            return global_to_local_map(load_registry(self.home), self.home)
        return {}

    async def start(self) -> None:
        ensure_private_real_dir(local_dir(self.home))
        self._ipc_server = await asyncio.start_server(self._handle_ipc_client, "127.0.0.1", 0)
        sock = self._ipc_server.sockets[0]
        self.ipc_port = int(sock.getsockname()[1])
        atomic_write_text(
            sync_daemon_info_path(self.home),
            json.dumps(
                {
                    "pid": os.getpid(),
                    "port": self.ipc_port,
                    "secret": self.secret,
                    "started_at": self.started_at,
                    "version": __version__,
                    "machine_id": self.machine_id,
                }
            )
            + "\n",
            mode=0o600,
        )
        self._persist_status()

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._ipc_server is not None:
            self._ipc_server.close()
            with contextlib.suppress(Exception):
                await self._ipc_server.wait_closed()
        self.state = "stopped"
        self._persist_status()
        with contextlib.suppress(OSError):
            info_p = sync_daemon_info_path(self.home)
            if info_p.is_file():
                d = json.loads(info_p.read_text(encoding="utf-8"))
                if d.get("pid") == os.getpid():
                    info_p.unlink(missing_ok=True)

    async def run_forever(self) -> None:
        await self.start()
        try:
            await self._connection_supervisor()
        finally:
            await self.stop()

    async def _send_raw(self, text: str) -> None:
        ws = self._ws
        if ws is None:
            raise CloudSyncError("WebSocket not connected")
        await ws.send(text)
        self.bytes_sent += len(text.encode("utf-8"))
        self.frames_sent += 1

    async def _ws_rpc(self, payload: dict[str, Any], *, timeout: float = 5.0) -> dict[str, Any]:
        if self._ws is None:
            raise CloudSyncError("Not connected to cloud coordinator")
        req_id = f"r_{uuid.uuid4().hex[:10]}"
        msg = dict(payload)
        msg["req_id"] = req_id
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[req_id] = fut
        try:
            await self._send_raw(json.dumps(msg, separators=(",", ":")))
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_rpcs.pop(req_id, None)

    async def _connection_supervisor(self) -> None:
        import websockets
        from websockets.asyncio.client import connect as ws_connect

        attempt = 0
        while not self._stop_event.is_set():
            cfg = load_cloud_config(self.home)
            if not cfg or not cfg.get("enabled", True) or not cfg.get("url") or not cfg.get("device_token"):
                self.state = "unconfigured"
                self._connected_event.clear()
                self._persist_status()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                continue

            ws_url = http_to_ws_url(str(cfg["url"]))
            hdrs = _auth_headers(cfg)
            ssl_ctx = create_ssl_context() if ws_url.startswith("wss://") else None
            self.state = "connecting" if attempt == 0 else "reconnecting"
            self._persist_status()

            try:
                async with ws_connect(
                    ws_url,
                    additional_headers=hdrs,
                    ssl=ssl_ctx,
                    ping_interval=None,  # Application JSON ping uses DO zero-wake auto-response!
                    ping_timeout=None,
                    compression="deflate",
                    open_timeout=10.0,
                    close_timeout=3.0,
                    max_size=2 * 1024 * 1024,
                ) as ws:
                    self._ws = ws
                    attempt = 0
                    self.last_error = None
                    self.connected_since = time.time()

                    recv_task = asyncio.create_task(self._recv_loop(ws))
                    try:
                        await self._initial_handshake()
                        self.state = "connected"
                        self._connected_event.set()
                        self._persist_status()
                        self._wake_event.set()

                        ping_task = asyncio.create_task(self._ping_loop())
                        flush_task = asyncio.create_task(self._outbox_loop())
                        stop_wait = asyncio.create_task(self._stop_event.wait())
                        done, pending = await asyncio.wait(
                            {recv_task, ping_task, flush_task, stop_wait},
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        with contextlib.suppress(Exception):
                            await asyncio.gather(*pending, return_exceptions=True)
                        first_exc: BaseException | None = None
                        for t in done:
                            if not t.cancelled():
                                exc = t.exception()
                                if exc is not None and first_exc is None:
                                    first_exc = exc
                        if first_exc is not None:
                            raise first_exc
                    finally:
                        self._connected_event.clear()
                        self._ws = None
                        for fut in list(self._pending_rpcs.values()):
                            if not fut.done():
                                fut.set_exception(CloudSyncError("WebSocket disconnected"))
                        self._pending_rpcs.clear()
                        if not recv_task.done():
                            recv_task.cancel()
                            with contextlib.suppress(Exception):
                                await recv_task

            except websockets.exceptions.ConnectionClosed as exc:
                code = exc.rcvd.code if exc.rcvd else getattr(exc, "code", 1006)
                reason = exc.rcvd.reason if exc.rcvd else str(exc)
                if code == 4003:
                    self.state = "revoked"
                    self.last_error = f"Device revoked ({reason})"
                    self._persist_status()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
                    continue
                self.last_error = f"Disconnected ({code}): {reason}"
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"

            if self._stop_event.is_set():
                break
            attempt += 1
            self.reconnect_count += 1
            self.state = "offline"
            self._persist_status()
            backoff = min(BACKOFF_MAX_S, BACKOFF_MIN_S * (2 ** min(attempt, 8)))
            delay = backoff * random.uniform(0.5, 1.0)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)

    async def _initial_handshake(self, *, force_snapshot: bool = False) -> dict[str, Any]:
        with database(self.home, write=False) as db:
            last_seq = 0 if force_snapshot else int(get_sync_state(db, "cloud_last_seq", "0") or "0")
        action = "snapshot" if force_snapshot else "hello"
        reply = await self._ws_rpc({"type": action, "last_seq": last_seq}, timeout=12.0)
        self._apply_handshake_reply(reply)
        return reply

    def _apply_handshake_reply(self, reply: dict[str, Any]) -> None:
        g2l = self._local_profile_map()
        now = time.time()
        with database(self.home, write=True) as db:
            rtype = reply.get("type")
            if rtype == "snapshot":
                apply_cloud_snapshot(db, reply, local_machine_id=self.machine_id, local_profile_by_gid=g2l, now=now)
            elif rtype == "catchup":
                for d in reply.get("devices") or []:
                    if isinstance(d, dict) and d.get("machine_id"):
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
                for ev in reply.get("events") or []:
                    apply_cloud_event(db, ev, local_machine_id=self.machine_id, local_profile_by_gid=g2l, now=now)
                if isinstance(reply.get("head_seq"), int):
                    set_sync_state(db, "cloud_last_seq", str(reply["head_seq"]))
                set_sync_state(db, "cloud_last_sync_at", str(now))
        if isinstance(reply.get("head_seq"), int):
            self.head_seq = max(self.head_seq, int(reply["head_seq"]))
        self.last_event_at = now

    async def _recv_loop(self, ws: Any) -> None:
        async for raw in ws:
            text = raw if isinstance(raw, str) else raw.decode("utf-8", errors="replace")
            self.bytes_received += len(text.encode("utf-8"))
            self.frames_received += 1
            try:
                msg = json.loads(text)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue

            mtype = msg.get("type")
            if mtype == "pong":
                if self.last_ping_sent is not None:
                    self.rtt_ms = max(0.0, (time.monotonic() - self.last_ping_sent) * 1000.0)
                    self.last_ping_sent = None
                    self._persist_status()
                continue

            req_id = msg.get("req_id")
            if isinstance(req_id, str) and req_id in self._pending_rpcs:
                fut = self._pending_rpcs.pop(req_id)
                if not fut.done():
                    fut.set_result(msg)
                continue

            if mtype == "events":
                events = msg.get("events") or []
                if events:
                    g2l = self._local_profile_map()
                    now = time.time()
                    with database(self.home, write=True) as db:
                        for ev in events:
                            apply_cloud_event(
                                db,
                                ev,
                                local_machine_id=self.machine_id,
                                local_profile_by_gid=g2l,
                                now=now,
                            )
                        if isinstance(msg.get("head_seq"), int):
                            self.head_seq = max(self.head_seq, int(msg["head_seq"]))
                            set_sync_state(db, "cloud_last_seq", str(self.head_seq))
                        set_sync_state(db, "cloud_last_sync_at", str(now))
                    self.last_event_at = now
                    self._persist_status()

            elif mtype == "presence":
                mid = str(msg.get("machine_id") or "")
                if mid:
                    now = time.time()
                    with database(self.home, write=True) as db:
                        ex = db.execute("SELECT * FROM cloud_devices WHERE machine_id=?", (mid,)).fetchone()
                        upsert_cloud_device(
                            db,
                            device_id=str(ex["device_id"]) if ex else mid,
                            machine_id=mid,
                            hostname=str(msg.get("hostname") or (ex["hostname"] if ex else "unknown")),
                            platform=str(msg.get("platform") or (ex["platform"] if ex else "unknown")),
                            last_seen=float(msg.get("server_ts") or now),
                            revoked_at=now if msg.get("revoked") else (ex["revoked_at"] if ex else None),
                            connected=bool(msg.get("connected")),
                        )
                    self._persist_status()

            elif mtype == "error" and msg.get("error") == "RATE_LIMITED":
                self.last_error = "Coordinator rate limit hit; backing off"
                self._persist_status()

    async def _ping_loop(self) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(self.ping_interval)
            if self._ws is None:
                return
            self.last_ping_sent = time.monotonic()
            # Exact literal payload required to trigger DO zero-wake auto-response!
            await self._send_raw('{"type":"ping"}')

    async def _flush_outbox_once(self, *, force_batched: bool = False) -> dict[str, int]:
        if self._ws is None:
            return {"pushed": 0, "acked": 0}
        now = time.time()
        with database(self.home, write=False) as db:
            stats = outbox_stats(db, now=now)
            need_imm = stats["pending_immediate"] > 0
            need_bat = (
                stats["pending_batched"] > 0
                and (
                    force_batched
                    or stats["pending_batched"] >= self.batch_size
                    or (now - self._last_batch_flush) >= self.batch_interval
                )
            )
            if not need_imm and not need_bat:
                return {"pushed": 0, "acked": 0}
            batch = pending_outbox(
                db,
                limit=MAX_PUSH_BATCH,
                urgency=None if need_bat else "immediate",
                now=now,
            )

        if not batch:
            return {"pushed": 0, "acked": 0}

        payload_events = [
            {
                "op_id": item["op_id"],
                "event_type": item["event_type"],
                "urgency": item["urgency"],
                "payload": item["payload"],
                "created_at": item["created_at"],
            }
            for item in batch
        ]
        try:
            reply = await self._ws_rpc({"type": "push_events", "events": payload_events}, timeout=10.0)
        except Exception as exc:
            with database(self.home, write=True) as db:
                nack_outbox(db, [item["op_id"] for item in batch], str(exc))
            raise

        ack_ids = [str(x) for x in (reply.get("acked_op_ids") or [])]
        rejected = reply.get("rejected") or []
        with database(self.home, write=True) as db:
            acked_n = ack_outbox(db, ack_ids)
            for rej in rejected:
                if isinstance(rej, dict) and rej.get("op_id"):
                    err_txt = str(rej.get("error") or "rejected")
                    # Quarantine permanently invalid rows with long backoff so they don't spin
                    nack_outbox(db, [str(rej["op_id"])], err_txt, backoff_base=60.0)
            if isinstance(reply.get("head_seq"), int):
                self.head_seq = max(self.head_seq, int(reply["head_seq"]))
                set_sync_state(db, "cloud_last_seq", str(self.head_seq))
            set_sync_state(db, "cloud_last_sync_at", str(time.time()))

        self.last_ack_at = time.time()
        if any(item["urgency"] == "batched" for item in batch):
            self._last_batch_flush = self.last_ack_at
        self._persist_status()
        return {"pushed": len(batch), "acked": acked_n}

    async def _outbox_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                res = await self._flush_outbox_once(force_batched=False)
                if res["pushed"] >= MAX_PUSH_BATCH:
                    continue  # Drain backlogs promptly in bounded batches
            except Exception as exc:
                self.last_error = f"Outbox flush error: {exc}"
                self._persist_status()
                await asyncio.sleep(1.0)
                continue

            self._wake_event.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=min(self.batch_interval, 5.0))

    # -----------------------------------------------------------------------
    # Local Loopback HTTP IPC Server (constant-time secret checked)
    # -----------------------------------------------------------------------

    async def _handle_ipc_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3.0)
        except Exception:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return

        try:
            lines = raw_head.decode("iso-8859-1", errors="replace").split("\r\n")
            req_parts = lines[0].split(" ")
            if len(req_parts) < 2:
                await self._write_ipc_json(writer, 400, {"error": "bad_request"})
                return
            method, path = req_parts[0].upper(), req_parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            provided = headers.get("x-claude-hub-secret", "")
            if not hmac.compare_digest(provided, self.secret):
                await self._write_ipc_json(writer, 403, {"error": "forbidden"})
                return

            content_len = min(1024 * 1024, max(0, int(headers.get("content-length", "0") or 0)))
            body_bytes = await asyncio.wait_for(reader.readexactly(content_len), timeout=3.0) if content_len else b""
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            if not isinstance(body, dict):
                body = {}

            status, payload = await self._dispatch_ipc(method, path, body)
            await self._write_ipc_json(writer, status, payload)
        except Exception as exc:
            with contextlib.suppress(Exception):
                await self._write_ipc_json(writer, 500, {"error": str(exc)})
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def _write_ipc_json(self, writer: asyncio.StreamWriter, status: int, data: dict[str, Any]) -> None:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 503: "Service Unavailable"}.get(
            status, "Error"
        )
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(head + raw)
        await writer.drain()

    async def _dispatch_ipc(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/_sync/status":
            return 200, self._status_snapshot()

        if method == "POST" and path == "/_sync/notify":
            self._wake_event.set()
            return 200, {"ok": True}

        if method == "POST" and path == "/_sync/stop":
            self._stop_event.set()
            self._wake_event.set()
            return 200, {"ok": True}

        if method == "POST" and path == "/_sync/flush":
            if self._ws is None:
                return 503, {"ok": False, "error": "not_connected"}
            total_pushed = 0
            total_acked = 0
            for _ in range(20):
                res = await self._flush_outbox_once(force_batched=True)
                total_pushed += res["pushed"]
                total_acked += res["acked"]
                if res["pushed"] < MAX_PUSH_BATCH:
                    break
            reply = await self._initial_handshake(force_snapshot=bool(body.get("force_snapshot")))
            return 200, {
                "ok": True,
                "transport": "websocket",
                "pushed": total_pushed,
                "acked": total_acked,
                "pull_mode": reply.get("type"),
                "head_seq": self.head_seq,
            }

        if method == "POST" and path == "/_sync/reserve":
            if self._ws is None:
                return 503, {"ok": False, "error": "not_connected"}
            try:
                assert_cloud_payload_clean(body)
            except SyncFirewallError as exc:
                return 400, {"ok": False, "error": str(exc)}
            reply = await self._ws_rpc(
                {
                    "type": "reserve",
                    "idempotency_key": body.get("idempotency_key"),
                    "session_id": body.get("session_id"),
                    "model": body.get("model"),
                    "estimated_cost_pct": body.get("estimated_cost_pct", 3.0),
                    "ttl_s": body.get("ttl_s", 45.0),
                    "candidates": body.get("candidates") or [],
                },
                timeout=3.0,
            )
            res_obj = reply.get("reservation")
            if reply.get("granted") and isinstance(res_obj, dict) and res_obj.get("reservation_id"):
                with database(self.home, write=True) as db:
                    upsert_global_reservation(
                        db,
                        reservation_id=str(res_obj["reservation_id"]),
                        idempotency_key=res_obj.get("idempotency_key"),
                        global_account_id=str(res_obj["global_account_id"]),
                        machine_id=str(res_obj["machine_id"]),
                        session_id=res_obj.get("session_id"),
                        model=res_obj.get("model"),
                        estimated_cost_pct=float(res_obj.get("estimated_cost_pct", 3.0)),
                        fencing_token=int(res_obj.get("fencing_token", 0)),
                        state="active",
                        created_at=float(res_obj.get("created_at") or time.time()),
                        renewed_at=float(res_obj.get("renewed_at") or time.time()),
                        expires_at=float(res_obj.get("expires_at") or time.time() + 45.0),
                    )
            return 200, reply

        if method == "POST" and path == "/_sync/renew":
            if self._ws is None:
                return 503, {"ok": False, "error": "not_connected"}
            reply = await self._ws_rpc(
                {
                    "type": "renew",
                    "reservation_id": body.get("reservation_id"),
                    "fencing_token": body.get("fencing_token"),
                    "ttl_s": body.get("ttl_s", 45.0),
                },
                timeout=2.5,
            )
            if reply.get("ok") and reply.get("expires_at"):
                with database(self.home, write=True) as db:
                    db.execute(
                        "UPDATE global_reservations SET renewed_at=?, expires_at=? WHERE reservation_id=?",
                        (time.time(), float(reply["expires_at"]), str(body.get("reservation_id"))),
                    )
            return 200, reply

        if method == "POST" and path == "/_sync/release":
            res_id = str(body.get("reservation_id") or "")
            if res_id:
                with database(self.home, write=True) as db:
                    release_global_reservation(db, res_id)
            if self._ws is None:
                return 200, {"ok": True, "local_only": True}
            reply = await self._ws_rpc(
                {
                    "type": "release",
                    "reservation_id": res_id,
                    "fencing_token": body.get("fencing_token"),
                },
                timeout=2.5,
            )
            return 200, reply

        if method == "GET" and path == "/_sync/metrics":
            if self._ws is None:
                return 503, {"ok": False, "error": "not_connected", "metrics": self.cloud_metrics}
            reply = await self._ws_rpc({"type": "metrics"}, timeout=4.0)
            if isinstance(reply.get("metrics"), dict):
                self.cloud_metrics = reply["metrics"]
                self._persist_status()
            return 200, reply

        return 404, {"error": "not_found"}


# ---------------------------------------------------------------------------
# Standalone CLI Entrypoint (`python -m claude_hub.cloud_sync --home ...`)
# ---------------------------------------------------------------------------


def _main() -> int:
    parser = argparse.ArgumentParser(description="Claude Hub local cloud-sync WebSocket daemon")
    parser.add_argument("--home", default=None, help="Override home directory")
    args = parser.parse_args()
    home = pathlib.Path(args.home).expanduser().resolve() if args.home else resolve_home()

    daemon = CloudSyncDaemon(home)

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError, ValueError):
                loop.add_signal_handler(sig, lambda: asyncio.create_task(daemon.stop()))
        await daemon.run_forever()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_runner())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
