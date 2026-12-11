"""Local loopback auth-routing daemon for zero-restart Claude Code account switching & pooling.

How it works:
  1. ``claude-profile`` sets ``ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/r/<secret>/<acct>/<slot>``.
  2. When a session has NOT been switched, the router passes its ``Authorization`` header
     straight through to ``https://api.anthropic.com`` (100% compatible with both 1-year
     setup-tokens and interactive macOS Keychain OAuth).
  3. On every request, the router observes ``X-Claude-Code-Session-Id`` (automatically
     binding the session UUID to its live slot) and Anthropic's ``anthropic-ratelimit-unified-*``
     response headers (keeping the local usage cache & history fresh with zero extra API calls).
  4. **Proactive pre-limit switching (default 96%)**: Before sending an inference request — and
     immediately after a 200 response whose 5h or 7d utilization reaches ``switch_threshold`` —
     the router pre-switches the session to the best eligible account in its pool using the
     expiry-aware scheduler (``smart`` policy: spend expiring weekly/5h tokens first while
     respecting weekly caps).
  5. **Reactive HTTP 429 / 401 failover**: If a burst still hits HTTP 429 (or 401 revoked),
     the router retries transparently on the next eligible account in the pool before headers
     are sent to Claude Code — keeping monitors, background shells, thinking & context untouched.

Security & performance guarantees:
  - Binds strictly to ``127.0.0.1`` with a ``0600`` random hex secret (``hmac.compare_digest``).
  - Never logs tokens, secrets, or prompt/response bodies; rotates ``router.log`` at 1 MB.
  - Reuses a single TLS context and mtime-caches registry/tokens for <1ms per-request overhead.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hmac
import http.client
import http.server
import json
import os
import pathlib
import re
import secrets
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib
from typing import Any

from claude_hub import __version__
from claude_hub.auth import token_fingerprint
from claude_hub.compat import (
    IS_WINDOWS,
    create_ssl_context,
    detached_popen_kwargs,
    file_lock,
    pid_alive,
    secure_chmod,
    terminate_process,
)
from claude_hub.config import account_map, load_registry, registry_path
from claude_hub.paths import atomic_write_text, ensure_private_real_dir, resolve_home, shared_dir
from claude_hub.usage import (
    DEFAULT_API_BASE,
    DEFAULT_ROUTING_POLICY,
    DEFAULT_SWITCH_THRESHOLD,
    VALID_ROUTING_POLICIES,
    AccountUsage,
    _parse_unified_headers,
    _read_macos_keychain_token,
    account_needs_proactive_switch,
    get_cached_usage,
    record_usage_history,
    select_best_account,
    update_usage_cache,
)

DEFAULT_ROUTER_PORT = 17842
PORT_SCAN_RANGE = 100
MAX_LOG_BYTES = 1_048_576  # 1 MB log rotation cap
MAX_CONTROL_BODY_BYTES = 1_048_576  # control-plane JSON payload cap
PID_SLOT_RE = re.compile(r"^p(\d+)(?:-|$)")
ALIVE_CACHE_TTL = 5.0

HOP_BY_HOP_REQ_HEADERS = frozenset(
    {
        "host",
        "connection",
        "proxy-connection",
        "keep-alive",
        "transfer-encoding",
        "te",
        "trailers",
        "upgrade",
        "expect",
    }
)
HOP_BY_HOP_RESP_HEADERS = frozenset(
    {
        "connection",
        "proxy-connection",
        "keep-alive",
        "te",
        "trailers",
        "upgrade",
    }
)
INFERENCE_PATHS = ("/v1/messages", "/v1/messages/count_tokens")


def router_dir(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / "router"


def router_config_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "config.json"


def router_secret_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "secret"


def router_endpoint_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "endpoint"


def router_state_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "state.json"


def router_routes_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "routes.json"


def router_log_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "router.log"


def router_lock_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return router_dir(home) / "router.lock"


def _pid_alive_fast(pid: Any) -> bool:
    """Backward-compatible alias for :func:`claude_hub.compat.pid_alive`."""
    return pid_alive(pid)


class BadRequest(ValueError):
    """Raised for malformed client requests (mapped to HTTP 400)."""


def _secret_matches(candidate: str, secret: str) -> bool:
    """Constant-time secret comparison that never raises on non-ASCII input."""
    return hmac.compare_digest(candidate.encode("utf-8", "surrogateescape"), secret.encode("utf-8"))


def _opt_threshold(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise BadRequest("switch_threshold must be a number between 50 and 99")
    try:
        return clamp_threshold(float(raw))
    except (TypeError, ValueError) as exc:
        raise BadRequest("switch_threshold must be a number between 50 and 99") from exc


def _opt_policy(raw: Any) -> str | None:
    if raw is None:
        return None
    pol = str(raw).strip().lower()
    if pol not in VALID_ROUTING_POLICIES:
        raise BadRequest(f"Invalid policy '{pol}'. Choose: {', '.join(VALID_ROUTING_POLICIES)}")
    return pol


def _opt_pid(raw: Any) -> int | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise BadRequest("pid must be an integer") from exc
    return val if val > 0 else None


def _opt_account_list(raw: Any) -> list[str] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise BadRequest("pool_accounts must be a list of account names")
    out: list[str] = []
    for item in raw:
        for part in str(item).split(","):
            name = part.strip().lower()
            if name and name not in out:
                out.append(name)
    return out


def _decode_for_inspection(raw: bytes, headers: dict[str, str]) -> str:
    """Decode a (possibly gzip/deflate-compressed) error body for keyword inspection only."""
    enc = ""
    for k, v in headers.items():
        if k.lower() == "content-encoding":
            enc = v.lower()
    data = raw
    with contextlib.suppress(Exception):
        if "gzip" in enc:
            data = gzip.decompress(raw)
        elif "deflate" in enc:
            data = zlib.decompress(raw)
    return data.decode("utf-8", errors="replace")


def ensure_router_secret(home: pathlib.Path | None = None) -> str:
    """Load or create the 0600 32-hex local loopback routing secret."""
    rdir = router_dir(home)
    ensure_private_real_dir(rdir)
    sp = router_secret_path(home)
    if sp.is_file():
        sec = sp.read_text(encoding="utf-8", errors="ignore").strip()
        if len(sec) >= 16 and re.fullmatch(r"[0-9a-fA-F]+", sec):
            secure_chmod(sp, 0o600)
            return sec
    sec = secrets.token_hex(16)
    atomic_write_text(sp, sec + "\n", mode=0o600)
    return sec


def clamp_threshold(val: float) -> float:
    return round(max(50.0, min(99.0, float(val))), 1)


def load_router_config(home: pathlib.Path | None = None) -> dict[str, Any]:
    cp = router_config_path(home)
    cfg: dict[str, Any] = {
        "port": DEFAULT_ROUTER_PORT,
        "auto_failover": True,
        "switch_threshold": DEFAULT_SWITCH_THRESHOLD,
        "policy": DEFAULT_ROUTING_POLICY,
        "upstream": DEFAULT_API_BASE,
    }
    if cp.is_file():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    env_port = os.environ.get("CLAUDE_HUB_ROUTER_PORT")
    if env_port and env_port.isdigit():
        cfg["port"] = int(env_port)
    env_up = os.environ.get("CLAUDE_HUB_API_BASE")
    if env_up:
        cfg["upstream"] = env_up
    if cfg.get("policy") not in VALID_ROUTING_POLICIES:
        cfg["policy"] = DEFAULT_ROUTING_POLICY
    try:
        cfg["switch_threshold"] = clamp_threshold(float(cfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)))
    except (TypeError, ValueError):
        cfg["switch_threshold"] = DEFAULT_SWITCH_THRESHOLD
    try:
        port_v = int(cfg.get("port", DEFAULT_ROUTER_PORT))
        cfg["port"] = port_v if 0 <= port_v <= 65535 else DEFAULT_ROUTER_PORT
    except (TypeError, ValueError):
        cfg["port"] = DEFAULT_ROUTER_PORT
    if not isinstance(cfg.get("upstream"), str) or not cfg["upstream"].startswith(("http://", "https://")):
        cfg["upstream"] = DEFAULT_API_BASE
    cfg["auto_failover"] = bool(cfg.get("auto_failover", True))
    return cfg


def save_router_config(cfg: dict[str, Any], home: pathlib.Path | None = None) -> None:
    ensure_private_real_dir(router_dir(home))
    atomic_write_text(router_config_path(home), json.dumps(cfg, indent=2) + "\n", mode=0o600)


def _harden_listen_socket(sock: socket.socket) -> None:
    """Apply safe address-reuse semantics: SO_REUSEADDR on POSIX, SO_EXCLUSIVEADDRUSE on Windows.

    On Windows SO_REUSEADDR lets a second process bind the *same* port (silently splitting or
    hijacking traffic), so it must never be used there.
    """
    if IS_WINDOWS:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.SOL_SOCKET, excl, 1)
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def _port_is_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        _harden_listen_socket(s)
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_router_port(preferred: int = DEFAULT_ROUTER_PORT) -> int:
    if preferred == 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])
    for cand in range(preferred, preferred + PORT_SCAN_RANGE):
        if _port_is_available(cand):
            return cand
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_pid_from_slot(slot_id: str) -> int | None:
    m = PID_SLOT_RE.match(slot_id or "")
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def _load_account_token(reg: dict[str, Any], account: str) -> str | None:
    amap = account_map(reg)
    acc = amap.get(account)
    if not acc:
        return None
    cdir = pathlib.Path(acc["config_dir"])
    tf = cdir / "oauth_token"
    if tf.is_file():
        tok = tf.read_text(encoding="utf-8", errors="ignore").strip()
        if tok:
            return tok
    return _read_macos_keychain_token(acc)


def _is_inference_path(path_with_query: str) -> bool:
    path_only = path_with_query.partition("?")[0]
    return any(path_only == p or path_only.startswith(p + "/") for p in INFERENCE_PATHS)


def _read_request_body(rfile: Any, headers: Any, *, max_bytes: int | None = None) -> bytes:
    """Read HTTP request body supporting both Content-Length and chunked transfer encoding.

    Raises :class:`BadRequest` on malformed framing or when ``max_bytes`` is exceeded.
    """
    te = (headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in te:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = rfile.readline(65537)
            if not size_line:
                break
            size_str = size_line.split(b";", 1)[0].strip()
            if not size_str:
                continue
            try:
                chunk_len = int(size_str, 16)
            except ValueError as exc:
                raise BadRequest("malformed chunked request body") from exc
            if chunk_len < 0:
                raise BadRequest("malformed chunked request body")
            total += chunk_len
            if max_bytes is not None and total > max_bytes:
                raise BadRequest("request body too large")
            if chunk_len == 0:
                while True:
                    trailer = rfile.readline()
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            chunks.append(rfile.read(chunk_len))
            rfile.read(2)
        return b"".join(chunks)

    cl_raw = headers.get("Content-Length")
    if not cl_raw:
        return b""
    try:
        cl = int(cl_raw)
    except ValueError as exc:
        raise BadRequest("invalid Content-Length") from exc
    if cl < 0:
        raise BadRequest("invalid Content-Length")
    if max_bytes is not None and cl > max_bytes:
        raise BadRequest("request body too large")
    return rfile.read(cl) if cl > 0 else b""


class RouterState:
    """Thread-safe, mtime-cached persistent routing & pooling state for the local auth router."""

    def __init__(
        self,
        home: pathlib.Path,
        *,
        port: int,
        secret: str,
        upstream: str,
        auto_failover: bool,
        switch_threshold: float = DEFAULT_SWITCH_THRESHOLD,
        policy: str = DEFAULT_ROUTING_POLICY,
    ) -> None:
        self.home = home
        self.port = port
        self.secret = secret
        self.upstream = upstream.rstrip("/")
        self.auto_failover = auto_failover
        self.switch_threshold = clamp_threshold(switch_threshold)
        self.policy = policy if policy in VALID_ROUTING_POLICIES else DEFAULT_ROUTING_POLICY
        self.started_at = time.time()
        self.total_requests = 0
        self.total_swaps = 0
        self.proactive_swaps = 0
        self.lock = threading.RLock()
        self.usage_lock = threading.Lock()
        self.session_routes: dict[str, str] = {}
        self.slots: dict[str, dict[str, Any]] = {}
        self.ssl_context = create_ssl_context()
        self._alive_cache: dict[int, tuple[float, bool]] = {}

        # Lightweight mtime-validated caches to avoid disk churn on every request
        self._reg_cache: tuple[tuple[int, int] | None, dict[str, Any] | None] = (None, None)
        self._tok_cache: dict[str, tuple[tuple[int, int], str]] = {}
        self._usage_mem: dict[str, AccountUsage] = {}

        self._load_routes()

    def get_registry_cached(self) -> dict[str, Any]:
        rp = registry_path(self.home)
        try:
            st = rp.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig is not None and self._reg_cache[0] == sig and self._reg_cache[1] is not None:
            return self._reg_cache[1]
        reg = load_registry(self.home)
        self._reg_cache = (sig, reg)
        return reg

    def get_account_token_cached(self, account: str) -> str | None:
        try:
            reg = self.get_registry_cached()
        except Exception:
            return None
        acc = account_map(reg).get(account)
        if not acc:
            return None
        tf = pathlib.Path(acc["config_dir"]) / "oauth_token"
        if tf.is_file():
            try:
                st = tf.stat()
                sig = (st.st_mtime_ns, st.st_size)
                cached = self._tok_cache.get(account)
                if cached and cached[0] == sig:
                    return cached[1]
                tok = tf.read_text(encoding="utf-8", errors="ignore").strip()
                if tok:
                    self._tok_cache[account] = (sig, tok)
                    return tok
            except OSError:
                pass
        return _read_macos_keychain_token(acc)

    def pid_alive_cached(self, pid: Any) -> bool:
        """PID liveness with a short TTL cache so health/route snapshots stay fast with many slots."""
        try:
            key = int(pid)
        except (TypeError, ValueError):
            return False
        now = time.monotonic()
        hit = self._alive_cache.get(key)
        if hit is not None and now - hit[0] < ALIVE_CACHE_TTL:
            return hit[1]
        alive = pid_alive(key)
        self._alive_cache[key] = (now, alive)
        return alive

    def _log(self, event: str, **fields: Any) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        parts = [f"{ts} [{event}]"]
        for k, v in fields.items():
            if v is not None and v != "":
                parts.append(f"{k}={v}")
        line = " ".join(parts) + "\n"
        lp = router_log_path(self.home)
        try:
            lp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if lp.is_file() and lp.stat().st_size > MAX_LOG_BYTES:
                rot = lp.with_suffix(".log.1")
                with contextlib.suppress(OSError):
                    os.replace(lp, rot)
                    secure_chmod(rot, 0o600)
            with lp.open("a", encoding="utf-8") as fh:
                fh.write(line)
            secure_chmod(lp, 0o600)
        except OSError:
            pass

    def _load_routes(self) -> None:
        rp = router_routes_path(self.home)
        if not rp.is_file():
            return
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                sr = data.get("session_routes")
                sl = data.get("slots")
                if isinstance(sr, dict):
                    self.session_routes = {str(k): str(v) for k, v in sr.items()}
                if isinstance(sl, dict):
                    self.slots = {str(k): dict(v) for k, v in sl.items() if isinstance(v, dict)}
        except Exception:
            pass

    def _persist_routes(self) -> None:
        payload = {
            "updated_at": time.time(),
            "session_routes": self.session_routes,
            "slots": self.slots,
        }
        with contextlib.suppress(OSError):
            atomic_write_text(router_routes_path(self.home), json.dumps(payload, indent=2) + "\n", mode=0o600)

    def _persist_state(self) -> None:
        state = {
            "pid": os.getpid(),
            "port": self.port,
            "started_at": self.started_at,
            "version": __version__,
            "auto_failover": self.auto_failover,
            "switch_threshold": self.switch_threshold,
            "policy": self.policy,
            "upstream": self.upstream,
        }
        atomic_write_text(router_state_path(self.home), json.dumps(state, indent=2) + "\n", mode=0o600)
        atomic_write_text(
            router_endpoint_path(self.home),
            f"{os.getpid()}:{self.port}:{self.secret}\n",
            mode=0o600,
        )

    def register_slot(
        self,
        slot_id: str,
        initial_account: str,
        *,
        pid: int | None = None,
        cwd: str = "",
        session_id: str = "",
        pool_accounts: list[str] | None = None,
        switch_threshold: float | None = None,
        policy: str | None = None,
        pooled: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        parsed_pid = pid if pid is not None else _extract_pid_from_slot(slot_id)
        norm_pool = [a.strip().lower() for a in pool_accounts if a and a.strip()] if pool_accounts else None
        norm_thresh = clamp_threshold(switch_threshold) if switch_threshold is not None else None
        norm_pol = policy if policy in VALID_ROUTING_POLICIES else None

        with self.lock:
            entry = self.slots.get(slot_id)
            if not entry:
                entry = {
                    "slot": slot_id,
                    "initial_account": initial_account,
                    "active_account": initial_account,
                    "pid": parsed_pid,
                    "session_id": session_id,
                    "session_ids": [session_id] if session_id else [],
                    "cwd": cwd,
                    "pooled": bool(pooled or norm_pool),
                    "pool_accounts": norm_pool,
                    "switch_threshold": norm_thresh,
                    "policy": norm_pol,
                    "created_at": now,
                    "last_seen": now,
                    "requests": 0,
                    "swaps": [],
                }
                self.slots[slot_id] = entry
            else:
                if parsed_pid and not entry.get("pid"):
                    entry["pid"] = parsed_pid
                if cwd and not entry.get("cwd"):
                    entry["cwd"] = cwd
                if pooled or norm_pool is not None:
                    entry["pooled"] = True
                if norm_pool is not None:
                    entry["pool_accounts"] = norm_pool
                if norm_thresh is not None:
                    entry["switch_threshold"] = norm_thresh
                if norm_pol is not None:
                    entry["policy"] = norm_pol
                entry["last_seen"] = now
                if session_id:
                    entry["session_id"] = session_id
                    sids = entry.setdefault("session_ids", [])
                    if session_id not in sids:
                        sids.append(session_id)
            self._persist_routes()
            return dict(entry)

    def get_slot_routing_opts(self, slot_id: str) -> tuple[list[str] | None, float, str]:
        """Return ``(pool_accounts, switch_threshold, policy)`` effective for ``slot_id``."""
        with self.lock:
            entry = self.slots.get(slot_id) or {}
            pool = entry.get("pool_accounts")
            thresh = float(entry["switch_threshold"]) if entry.get("switch_threshold") is not None else self.switch_threshold
            pol = str(entry.get("policy") or self.policy)
            return (list(pool) if pool else None), thresh, pol

    def resolve_route(self, slot_id: str, initial_account: str, session_id: str = "") -> str:
        """Resolve which account should serve this request and track slot/session linkage."""
        now = time.time()
        parsed_pid = _extract_pid_from_slot(slot_id)
        with self.lock:
            entry = self.slots.get(slot_id)
            changed = False
            if not entry:
                entry = {
                    "slot": slot_id,
                    "initial_account": initial_account,
                    "active_account": initial_account,
                    "pid": parsed_pid,
                    "session_id": session_id,
                    "session_ids": [session_id] if session_id else [],
                    "cwd": "",
                    "pooled": False,
                    "pool_accounts": None,
                    "switch_threshold": None,
                    "policy": None,
                    "created_at": now,
                    "last_seen": now,
                    "requests": 0,
                    "swaps": [],
                }
                self.slots[slot_id] = entry
                changed = True
            else:
                entry["last_seen"] = now
                if parsed_pid and not entry.get("pid"):
                    entry["pid"] = parsed_pid
                    changed = True

            if session_id:
                if entry.get("session_id") != session_id:
                    entry["session_id"] = session_id
                    changed = True
                sids = entry.setdefault("session_ids", [])
                if session_id not in sids:
                    sids.append(session_id)
                    changed = True

            self.total_requests += 1
            entry["requests"] = int(entry.get("requests") or 0) + 1

            # Per-session route takes priority (supports multi-session --bg daemons sharing a slot)
            if session_id and session_id in self.session_routes:
                target = self.session_routes[session_id]
                if len(entry.get("session_ids") or []) <= 1 and entry.get("active_account") != target:
                    entry["active_account"] = target
                    changed = True
            else:
                target = str(entry.get("active_account") or initial_account)
                if session_id and target != initial_account:
                    self.session_routes[session_id] = target
                    changed = True

            if changed:
                self._persist_routes()
            return target

    def record_switch(
        self,
        *,
        to_account: str | None = None,
        session_id: str | None = None,
        slot_id: str | None = None,
        switch_all: bool = False,
        pool_accounts: list[str] | None = None,
        switch_threshold: float | None = None,
        policy: str | None = None,
        reason: str = "manual",
    ) -> list[dict[str, Any]]:
        """Switch one or all live routes (and optionally update pool/threshold/policy) atomically."""
        now = time.time()
        switched: list[dict[str, Any]] = []
        norm_pool = [a.strip().lower() for a in pool_accounts if a and a.strip()] if pool_accounts is not None else None
        norm_thresh = clamp_threshold(switch_threshold) if switch_threshold is not None else None
        norm_pol = policy if policy in VALID_ROUTING_POLICIES else None

        with self.lock:
            if switch_all:
                if to_account:
                    for sid_k in list(self.session_routes):
                        self.session_routes[sid_k] = to_account
                for sl_id, entry in self.slots.items():
                    pid = entry.get("pid")
                    if pid and not self.pid_alive_cached(pid):
                        continue
                    prev = str(entry.get("active_account") or entry.get("initial_account") or "")
                    if norm_pool is not None:
                        entry["pool_accounts"] = norm_pool or None
                        entry["pooled"] = bool(norm_pool)
                    if norm_thresh is not None:
                        entry["switch_threshold"] = norm_thresh
                    if norm_pol is not None:
                        entry["policy"] = norm_pol
                    target_final = to_account or prev
                    if to_account:
                        entry["active_account"] = to_account
                        for esid in entry.get("session_ids") or []:
                            self.session_routes[esid] = to_account
                        if entry.get("session_id"):
                            self.session_routes[entry["session_id"]] = to_account
                        swap_rec = {"at": now, "from": prev, "to": to_account, "reason": reason}
                        entry.setdefault("swaps", []).append(swap_rec)
                        entry["swaps"] = entry["swaps"][-20:]
                        self.total_swaps += 1
                        if reason.startswith("proactive"):
                            self.proactive_swaps += 1
                    switched.append(
                        {
                            "slot": sl_id,
                            "session_id": entry.get("session_id") or "",
                            "pid": pid,
                            "from_account": prev,
                            "to_account": target_final,
                            "pool_accounts": entry.get("pool_accounts"),
                        }
                    )
                    self._log(
                        "SWITCH",
                        reason=reason,
                        slot=sl_id,
                        sid=(entry.get("session_id") or "")[:8],
                        from_acct=prev,
                        to_acct=target_final,
                        pool=",".join(entry["pool_accounts"]) if entry.get("pool_accounts") else None,
                    )
                self._persist_routes()
                return switched

            # Targeted switch by session_id and/or slot_id
            matched_slots: list[str] = []
            prev_session_acct = ""
            if slot_id and slot_id in self.slots:
                matched_slots.append(slot_id)
            if session_id:
                q = session_id.strip().lower()
                for existing_sid in list(self.session_routes):
                    if existing_sid.lower() == q or existing_sid.lower().startswith(q):
                        session_id = existing_sid
                        break
                for sl_id, entry in self.slots.items():
                    sids = list(entry.get("session_ids") or [])
                    if entry.get("session_id"):
                        sids.append(entry["session_id"])
                    for cand in sids:
                        if cand.lower() == q or cand.lower().startswith(q):
                            session_id = cand
                            if sl_id not in matched_slots:
                                matched_slots.append(sl_id)
                            break

                prev_session_acct = self.session_routes.get(session_id, "")
                if to_account:
                    self.session_routes[session_id] = to_account
                if not matched_slots and to_account:
                    self.total_swaps += 1
                    if reason.startswith("proactive"):
                        self.proactive_swaps += 1
                    switched.append(
                        {
                            "slot": slot_id or "",
                            "session_id": session_id,
                            "pid": None,
                            "from_account": prev_session_acct,
                            "to_account": to_account,
                        }
                    )
                    self._log(
                        "SWITCH",
                        reason=reason,
                        sid=session_id[:8],
                        from_acct=prev_session_acct or "default",
                        to_acct=to_account,
                    )

            for sl_id in matched_slots:
                entry = self.slots[sl_id]
                prev = prev_session_acct or str(entry.get("active_account") or entry.get("initial_account") or "")
                if norm_pool is not None:
                    entry["pool_accounts"] = norm_pool or None
                    entry["pooled"] = bool(norm_pool)
                if norm_thresh is not None:
                    entry["switch_threshold"] = norm_thresh
                if norm_pol is not None:
                    entry["policy"] = norm_pol
                target_final = to_account or prev
                if to_account:
                    other_sids = [s for s in (entry.get("session_ids") or []) if s != session_id]
                    if not session_id or not other_sids:
                        entry["active_account"] = to_account
                    if entry.get("session_id") and not session_id:
                        self.session_routes[entry["session_id"]] = to_account
                    swap_rec = {"at": now, "from": prev, "to": to_account, "reason": reason}
                    entry.setdefault("swaps", []).append(swap_rec)
                    entry["swaps"] = entry["swaps"][-20:]
                    self.total_swaps += 1
                    if reason.startswith("proactive"):
                        self.proactive_swaps += 1
                switched.append(
                    {
                        "slot": sl_id,
                        "session_id": session_id or entry.get("session_id") or "",
                        "pid": entry.get("pid"),
                        "from_account": prev,
                        "to_account": target_final,
                        "pool_accounts": entry.get("pool_accounts"),
                    }
                )
                self._log(
                    "SWITCH",
                    reason=reason,
                    slot=sl_id,
                    sid=(session_id or entry.get("session_id") or "")[:8],
                    from_acct=prev,
                    to_acct=target_final,
                    pool=",".join(entry["pool_accounts"]) if entry.get("pool_accounts") else None,
                )

            self._persist_routes()
            return switched

    def get_usage_snapshot(self, accounts: list[dict[str, Any]]) -> dict[str, AccountUsage]:
        """Build fresh usage map combining fast in-memory observations and disk usage cache."""
        out: dict[str, AccountUsage] = {}
        now = time.time()
        with self.usage_lock:
            for acc in accounts:
                name = acc["name"]
                mem_u = self._usage_mem.get(name)
                if mem_u and (now - mem_u.checked_at) <= 900:
                    out[name] = mem_u
                    continue
                disk_u = get_cached_usage(name, pathlib.Path(acc["config_dir"]), home=self.home)
                if disk_u is not None:
                    self._usage_mem[name] = disk_u
                    out[name] = disk_u
        return out

    def update_usage_from_response(
        self,
        account: str,
        status_code: int,
        headers: dict[str, str],
        body_text: str = "",
    ) -> AccountUsage | None:
        """Passively refresh memory + ~/.claude-shared/.usage-cache.json + history from headers."""
        low_h = {k.lower(): v for k, v in headers.items()}
        has_rl = any(k.startswith("anthropic-ratelimit-unified-") for k in low_h)
        if not has_rl and status_code not in (401, 429):
            return None
        try:
            reg = self.get_registry_cached()
            acc = account_map(reg).get(account)
            if not acc:
                return None
            fp = token_fingerprint(pathlib.Path(acc["config_dir"]))
            parsed = _parse_unified_headers(account, status_code, headers, body_text, token_fp=fp)
            with self.usage_lock:
                self._usage_mem[account] = parsed
            update_usage_cache({account: parsed.to_dict()}, home=self.home)
            record_usage_history([parsed], home=self.home)
            return parsed
        except Exception:
            return None

    def pick_best_account(
        self,
        *,
        exclude: set[str],
        pool: list[str] | None = None,
        policy: str | None = None,
        threshold: float | None = None,
    ) -> tuple[str, str, str] | None:
        """Pick the optimal eligible account using the expiry-aware scheduler.

        Returns ``(account_name, token, reason)`` or ``None``.
        """
        try:
            reg = self.get_registry_cached()
        except Exception:
            return None

        accounts = reg.get("accounts", [])
        usable_accs: list[dict[str, Any]] = []
        tokens_by_name: dict[str, str] = {}
        allowed = set(pool) if pool else None

        for acc in accounts:
            name = acc["name"]
            if name in exclude:
                continue
            if allowed is not None and name not in allowed:
                continue
            tok = self.get_account_token_cached(name)
            if not tok:
                continue
            usable_accs.append(acc)
            tokens_by_name[name] = tok

        if not usable_accs:
            return None

        usage_map = self.get_usage_snapshot(usable_accs)
        chosen, reason = select_best_account(
            usable_accs,
            usage_map,
            exclude=exclude,
            pool=pool,
            policy=policy or self.policy,
            threshold=threshold if threshold is not None else self.switch_threshold,
        )
        if not chosen:
            return None
        cname = chosen["name"]
        return cname, tokens_by_name[cname], reason

    def snapshot_routes(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of active & recent routes (pruning stale dead slots)."""
        now = time.time()
        with self.lock:
            out_slots: dict[str, Any] = {}
            stale: list[str] = []
            for sl_id, entry in self.slots.items():
                pid = entry.get("pid")
                alive = self.pid_alive_cached(pid) if pid else ((now - float(entry.get("last_seen") or 0)) < 3600)
                if not alive and (now - float(entry.get("last_seen") or 0)) > 600:
                    stale.append(sl_id)
                    continue
                rec = dict(entry)
                rec["alive"] = alive
                out_slots[sl_id] = rec
            for sl_id in stale:
                self.slots.pop(sl_id, None)
            if stale:
                self._persist_routes()
            return {
                "pid": os.getpid(),
                "port": self.port,
                "version": __version__,
                "started_at": self.started_at,
                "auto_failover": self.auto_failover,
                "switch_threshold": self.switch_threshold,
                "policy": self.policy,
                "upstream": self.upstream,
                "total_requests": self.total_requests,
                "total_swaps": self.total_swaps,
                "proactive_swaps": self.proactive_swaps,
                "session_routes": dict(self.session_routes),
                "slots": out_slots,
            }


class AuthRouterServer(http.server.ThreadingHTTPServer):
    # Address reuse is applied manually in server_bind (SO_EXCLUSIVEADDRUSE on Windows).
    allow_reuse_address = False
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], state: RouterState) -> None:
        self.state = state
        super().__init__(server_address, AuthRouterHandler)

    def server_bind(self) -> None:
        """Bind loopback socket directly without blocking on reverse DNS (socket.getfqdn)."""
        _harden_listen_socket(self.socket)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class AuthRouterHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: AuthRouterServer

    def log_message(self, format: str, *args: Any) -> None:
        # Never print raw paths (which contain the route secret) to stdout/stderr
        return

    def _send_json(self, code: int, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload) + "\n").encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _check_control_auth(self) -> bool:
        hdr = (self.headers.get("X-Claude-Hub-Secret") or "").strip()
        if not hdr or not _secret_matches(hdr, self.server.state.secret):
            self._send_json(403, {"error": "forbidden"})
            return False
        return True

    def _handle_control(self) -> None:
        if not self._check_control_auth():
            return
        try:
            self._handle_control_authed()
        except BadRequest as exc:
            with contextlib.suppress(OSError):
                self._send_json(400, {"error": str(exc)})

    def _handle_control_authed(self) -> None:
        st = self.server.state
        path = self.path.partition("?")[0]

        if self.command == "GET" and path == "/_hub/health":
            snap = st.snapshot_routes()
            active_slots = sum(1 for v in snap["slots"].values() if v.get("alive"))
            self._send_json(
                200,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "port": st.port,
                    "version": __version__,
                    "started_at": st.started_at,
                    "auto_failover": st.auto_failover,
                    "switch_threshold": st.switch_threshold,
                    "policy": st.policy,
                    "upstream": st.upstream,
                    "active_slots": active_slots,
                    "total_requests": st.total_requests,
                    "total_swaps": st.total_swaps,
                    "proactive_swaps": st.proactive_swaps,
                },
            )
            return

        if self.command == "GET" and path == "/_hub/routes":
            self._send_json(200, st.snapshot_routes())
            return

        body_bytes = _read_request_body(self.rfile, self.headers, max_bytes=MAX_CONTROL_BODY_BYTES)
        try:
            body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        except Exception:
            self._send_json(400, {"error": "invalid json"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"error": "JSON object expected"})
            return

        if self.command == "POST" and path == "/_hub/register":
            slot_id = str(body.get("slot") or "").strip()
            init_acct = str(body.get("initial_account") or "").strip()
            if not slot_id or not init_acct:
                self._send_json(400, {"error": "slot and initial_account required"})
                return
            entry = st.register_slot(
                slot_id,
                init_acct,
                pid=_opt_pid(body.get("pid")),
                cwd=str(body.get("cwd") or ""),
                session_id=str(body.get("session_id") or ""),
                pool_accounts=_opt_account_list(body.get("pool_accounts")),
                switch_threshold=_opt_threshold(body.get("switch_threshold")),
                policy=_opt_policy(body.get("policy")),
                pooled=bool(body.get("pooled")),
            )
            self._send_json(200, {"ok": True, "slot": entry})
            return

        if self.command == "POST" and path == "/_hub/switch":
            to_acct_raw = body.get("to_account")
            to_acct = str(to_acct_raw).strip().lower() if to_acct_raw else None
            pool_raw = _opt_account_list(body.get("pool_accounts"))
            sw_threshold = _opt_threshold(body.get("switch_threshold"))
            sw_policy = _opt_policy(body.get("policy"))
            if not to_acct and pool_raw is None and sw_threshold is None and sw_policy is None:
                self._send_json(400, {"error": "to_account or pool/threshold/policy update required"})
                return
            try:
                reg = st.get_registry_cached()
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
                return
            amap = account_map(reg)
            if to_acct:
                if to_acct not in amap:
                    self._send_json(400, {"error": f"Unknown account '{to_acct}'"})
                    return
                if not st.get_account_token_cached(to_acct):
                    self._send_json(
                        400,
                        {"error": f"Account '{to_acct}' has no oauth_token or active Keychain token"},
                    )
                    return
            if pool_raw is not None:
                bad = [a for a in pool_raw if a not in amap]
                if bad:
                    self._send_json(400, {"error": f"Unknown pool account(s): {', '.join(bad)}"})
                    return

            sess_raw = body.get("session_id")
            slot_raw = body.get("slot")
            switched = st.record_switch(
                to_account=to_acct,
                session_id=str(sess_raw) if sess_raw else None,
                slot_id=str(slot_raw) if slot_raw else None,
                switch_all=bool(body.get("all")),
                pool_accounts=pool_raw,
                switch_threshold=sw_threshold,
                policy=sw_policy,
                reason=str(body.get("reason") or "manual")[:80],
            )
            self._send_json(200, {"ok": True, "to_account": to_acct, "switched": switched})
            return

        if self.command == "POST" and path == "/_hub/config":
            cfg = load_router_config(st.home)
            if "auto_failover" in body:
                st.auto_failover = bool(body["auto_failover"])
                cfg["auto_failover"] = st.auto_failover
            new_thresh = _opt_threshold(body.get("switch_threshold"))
            new_pol = _opt_policy(body.get("policy"))
            if new_thresh is not None:
                st.switch_threshold = new_thresh
                cfg["switch_threshold"] = st.switch_threshold
            if new_pol is not None:
                st.policy = new_pol
                cfg["policy"] = st.policy
            cfg["port"] = st.port
            cfg["upstream"] = st.upstream
            save_router_config(cfg, st.home)
            st._persist_state()
            st._log(
                "CONFIG",
                auto_failover=st.auto_failover,
                threshold=st.switch_threshold,
                policy=st.policy,
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "auto_failover": st.auto_failover,
                    "switch_threshold": st.switch_threshold,
                    "policy": st.policy,
                },
            )
            return

        if self.command == "POST" and path == "/_hub/shutdown":
            self._send_json(200, {"ok": True, "shutting_down": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self._send_json(404, {"error": "not found"})

    def _open_upstream(self, parsed: urllib.parse.ParseResult) -> http.client.HTTPConnection:
        host = parsed.hostname or "api.anthropic.com"
        if parsed.scheme == "http":
            port = parsed.port or 80
            return http.client.HTTPConnection(host, port, timeout=600)
        port = parsed.port or 443
        return http.client.HTTPSConnection(host, port, context=self.server.state.ssl_context, timeout=600)

    def _handle_proxy(self) -> None:
        st = self.server.state
        path_only, sep, query = self.path.partition("?")
        parts = path_only.lstrip("/").split("/", 4)
        # Expected: r / <secret> / <initial_account> / <slot_id> / <upstream_rest>
        if len(parts) < 4 or parts[0] != "r":
            self._send_json(404, {"error": "not found"})
            return
        if not _secret_matches(parts[1], st.secret):
            self._send_json(403, {"error": "forbidden"})
            return

        initial_account = parts[2]
        slot_id = parts[3]
        rest = parts[4] if len(parts) == 5 else ""
        upstream_parsed = urllib.parse.urlparse(st.upstream)
        base_prefix = upstream_parsed.path.rstrip("/")
        upstream_path = f"{base_prefix}/{rest}" if rest else (base_prefix or "/")
        if sep:
            upstream_path = f"{upstream_path}?{query}"

        try:
            body = _read_request_body(self.rfile, self.headers)
        except BadRequest as exc:
            with contextlib.suppress(OSError):
                self._send_json(400, {"error": {"type": "invalid_request_error", "message": str(exc)}})
            return
        session_id = (self.headers.get("X-Claude-Code-Session-Id") or "").strip()
        target_account = st.resolve_route(slot_id, initial_account, session_id=session_id)
        slot_pool, slot_threshold, slot_policy = st.get_slot_routing_opts(slot_id)

        in_auth = self.headers.get("Authorization") or ""
        in_auth_is_bearer = in_auth.lower().startswith("bearer ")
        is_inference = _is_inference_path(upstream_path)

        # Build base forwarded headers
        base_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_REQ_HEADERS or kl == "content-length":
                continue
            base_headers[k] = v
        host_hdr = upstream_parsed.hostname or "api.anthropic.com"
        if upstream_parsed.port and upstream_parsed.port not in (80, 443):
            host_hdr = f"{host_hdr}:{upstream_parsed.port}"
        base_headers["Host"] = host_hdr
        if body:
            base_headers["Content-Length"] = str(len(body))
        elif self.command in ("POST", "PUT", "PATCH"):
            base_headers["Content-Length"] = "0"

        current_account = target_account
        forced_token: str | None = None

        # Pre-flight proactive switch: BEFORE sending an inference call, check if current_account
        # has already reached >= switch_threshold (e.g. 96%) or LIMITED from another session!
        if st.auto_failover and is_inference and in_auth_is_bearer:
            try:
                reg = st.get_registry_cached()
                umap = st.get_usage_snapshot(reg.get("accounts", []))
                cur_u = umap.get(current_account)
                needs_sw, sw_why = account_needs_proactive_switch(cur_u, threshold=slot_threshold)
                if needs_sw:
                    cand = st.pick_best_account(
                        exclude={current_account},
                        pool=slot_pool,
                        policy=slot_policy,
                        threshold=slot_threshold,
                    )
                    if cand is not None:
                        next_acct, next_tok, why_picked = cand
                        st._log(
                            "PREFLIGHT_SWITCH",
                            slot=slot_id,
                            sid=session_id[:8],
                            trigger=sw_why,
                            from_acct=current_account,
                            to_acct=next_acct,
                            reason=why_picked,
                        )
                        st.record_switch(
                            to_account=next_acct,
                            session_id=session_id or None,
                            slot_id=slot_id,
                            reason=f"proactive-preflight({sw_why})",
                        )
                        current_account = next_acct
                        target_account = next_acct
                        forced_token = next_tok
            except Exception:
                pass

        tried: set[str] = set()
        headers_sent = False
        while True:
            tried.add(current_account)
            fwd_headers = dict(base_headers)

            if in_auth_is_bearer:
                if forced_token is not None:
                    fwd_headers["Authorization"] = f"Bearer {forced_token}"
                elif current_account != initial_account:
                    tok = st.get_account_token_cached(current_account)
                    if tok:
                        fwd_headers["Authorization"] = f"Bearer {tok}"

            conn = self._open_upstream(upstream_parsed)
            try:
                conn.request(self.command, upstream_path, body=body if body else None, headers=fwd_headers)
                resp = conn.getresponse()
                resp_hdrs = resp.getheaders()
                hdr_dict = dict(resp_hdrs)

                # Reactive failover on HTTP 429 (quota cap) or 401 (revoked) before sending headers
                should_failover = False
                buffered_err_body: bytes | None = None
                if st.auto_failover and is_inference and in_auth_is_bearer and resp.status in (429, 401):
                    buffered_err_body = resp.read()
                    err_text = _decode_for_inspection(buffered_err_body, hdr_dict)
                    st.update_usage_from_response(current_account, resp.status, hdr_dict, err_text)
                    if resp.status == 429 or (resp.status == 401 and "revoked" in err_text.lower()):
                        should_failover = True

                if should_failover:
                    cand = st.pick_best_account(
                        exclude=tried,
                        pool=slot_pool,
                        policy=slot_policy,
                        threshold=slot_threshold,
                    )
                    if cand is not None:
                        next_acct, next_tok, why_picked = cand
                        st._log(
                            "FAILOVER",
                            slot=slot_id,
                            sid=session_id[:8],
                            http=resp.status,
                            from_acct=current_account,
                            to_acct=next_acct,
                            reason=why_picked,
                        )
                        conn.close()
                        current_account = next_acct
                        forced_token = next_tok
                        continue

                # If reactive retry succeeded, pin the session/slot to the healthy account
                if current_account != target_account and 200 <= resp.status < 300:
                    st.record_switch(
                        to_account=current_account,
                        session_id=session_id or None,
                        slot_id=slot_id,
                        reason="auto-failover-429",
                    )

                parsed_usage: AccountUsage | None = None
                if buffered_err_body is None:
                    parsed_usage = st.update_usage_from_response(current_account, resp.status, hdr_dict)

                # Stream response back to Claude Code with zero buffering lag
                headers_sent = True
                self.send_response(resp.status, resp.reason)
                if buffered_err_body is not None:
                    for k, v in resp_hdrs:
                        kl = k.lower()
                        if kl in HOP_BY_HOP_RESP_HEADERS or kl in ("transfer-encoding", "content-length"):
                            continue
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(buffered_err_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    if buffered_err_body:
                        self.wfile.write(buffered_err_body)
                        self.wfile.flush()
                else:
                    is_chunked = bool(getattr(resp, "chunked", False))
                    for k, v in resp_hdrs:
                        kl = k.lower()
                        if kl in HOP_BY_HOP_RESP_HEADERS:
                            continue
                        if kl == "transfer-encoding" and "chunked" in v.lower():
                            is_chunked = True
                        self.send_header(k, v)
                    self.send_header("Connection", "close")
                    self.end_headers()

                    read_fn = getattr(resp, "read1", resp.read)
                    if is_chunked:
                        while True:
                            chunk = read_fn(4096)
                            if not chunk:
                                break
                            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                            self.wfile.flush()
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                    else:
                        while True:
                            chunk = read_fn(8192)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()

                # Post-response proactive pre-switch: if this 200 turn pushed current_account
                # to >= switch_threshold (e.g. 96%), immediately pre-switch for the NEXT turn!
                if st.auto_failover and is_inference and parsed_usage is not None and 200 <= resp.status < 300:
                    needs_sw, sw_why = account_needs_proactive_switch(parsed_usage, threshold=slot_threshold)
                    if needs_sw:
                        cand = st.pick_best_account(
                            exclude={current_account},
                            pool=slot_pool,
                            policy=slot_policy,
                            threshold=slot_threshold,
                        )
                        if cand is not None:
                            next_acct, _, why_picked = cand
                            st._log(
                                "PROACTIVE_SWITCH",
                                slot=slot_id,
                                sid=session_id[:8],
                                trigger=sw_why,
                                from_acct=current_account,
                                to_acct=next_acct,
                                reason=why_picked,
                            )
                            st.record_switch(
                                to_account=next_acct,
                                session_id=session_id or None,
                                slot_id=slot_id,
                                reason=f"proactive({sw_why})",
                            )
                return
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as exc:
                st._log("UPSTREAM_ERROR", slot=slot_id, acct=current_account, err=type(exc).__name__)
                if headers_sent:
                    # The response is already streaming: a second status line would corrupt it.
                    # Drop the connection so the client sees a clean transport error and retries.
                    self.close_connection = True
                    return
                with contextlib.suppress(OSError):
                    self._send_json(502, {"error": {"type": "api_error", "message": f"claude-hub router: {exc}"}})
                return
            finally:
                with contextlib.suppress(Exception):
                    conn.close()

    def _dispatch(self) -> None:
        if self.path.startswith("/_hub/"):
            self._handle_control()
        else:
            self._handle_proxy()

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch
    do_PATCH = _dispatch
    do_HEAD = _dispatch
    do_OPTIONS = _dispatch


# ---------------------------------------------------------------------------
# Client & Daemon Lifecycle Helpers
# ---------------------------------------------------------------------------


def _read_endpoint(home: pathlib.Path | None = None) -> tuple[int, int, str] | None:
    ep = router_endpoint_path(home)
    if not ep.is_file():
        return None
    try:
        line = ep.read_text(encoding="utf-8", errors="ignore").strip()
        pid_s, port_s, sec = line.split(":", 2)
        if not sec:
            return None
        return int(pid_s), int(port_s), sec
    except (OSError, ValueError):
        return None


def router_request(
    home: pathlib.Path | None,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 2.0,
) -> dict[str, Any]:
    ep = _read_endpoint(home)
    if not ep:
        raise RuntimeError("claude-hub router is not running. Start it with `claude-hub router start`.")
    pid, port, secret = ep
    if not pid_alive(pid):
        raise RuntimeError("claude-hub router is not running (stale endpoint). Run `claude-hub router start`.")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Host": f"127.0.0.1:{port}",
        "X-Claude-Hub-Secret": secret,
        "Content-Type": "application/json",
        "Connection": "close",
    }
    if data is not None:
        headers["Content-Length"] = str(len(data))
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            try:
                err = json.loads(raw).get("error", raw)
            except Exception:
                err = raw or f"HTTP {resp.status}"
            raise RuntimeError(f"Router request failed: {err}")
        return json.loads(raw) if raw.strip() else {}
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Could not reach claude-hub router on 127.0.0.1:{port}: {exc}") from exc
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def get_router_status(home: pathlib.Path | None = None) -> dict[str, Any]:
    """Check whether the local auth router daemon is running and responsive."""
    h = home or resolve_home()
    cfg = load_router_config(h)
    ep = _read_endpoint(h)
    if ep:
        pid, port, _ = ep
        if pid_alive(pid):
            for attempt_timeout in (1.5, 3.0):
                try:
                    health = router_request(h, "GET", "/_hub/health", timeout=attempt_timeout)
                    health["running"] = True
                    return health
                except Exception:
                    continue
    return {
        "running": False,
        "pid": None,
        "port": cfg.get("port", DEFAULT_ROUTER_PORT),
        "auto_failover": bool(cfg.get("auto_failover", True)),
        "switch_threshold": float(cfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)),
        "policy": str(cfg.get("policy", DEFAULT_ROUTING_POLICY)),
        "upstream": cfg.get("upstream", DEFAULT_API_BASE),
        "active_slots": 0,
        "total_requests": 0,
        "total_swaps": 0,
        "proactive_swaps": 0,
    }


def query_router_routes(home: pathlib.Path | None = None) -> dict[str, Any] | None:
    """Best-effort non-failing fetch of live router routes (returns None if router is stopped)."""
    try:
        return router_request(home, "GET", "/_hub/routes", timeout=1.0)
    except Exception:
        return None


def start_router_daemon(
    home: pathlib.Path | None = None,
    *,
    port: int | None = None,
    auto_failover: bool | None = None,
    switch_threshold: float | None = None,
    policy: str | None = None,
    upstream: str | None = None,
    wait_timeout: float = 5.0,
) -> dict[str, Any]:
    """Start the detached loopback router daemon (idempotent & concurrency-safe)."""
    h = home or resolve_home()
    rdir = router_dir(h)
    ensure_private_real_dir(rdir)
    ensure_router_secret(h)

    lock_f = router_lock_path(h)
    with file_lock(lock_f, timeout=max(15.0, wait_timeout * 3)):
        cur = get_router_status(h)
        if cur.get("running"):
            return cur

        cfg = load_router_config(h)
        if port is not None:
            cfg["port"] = port
        if auto_failover is not None:
            cfg["auto_failover"] = auto_failover
        if switch_threshold is not None:
            cfg["switch_threshold"] = clamp_threshold(switch_threshold)
        if policy is not None and policy in VALID_ROUTING_POLICIES:
            cfg["policy"] = policy
        if upstream is not None:
            cfg["upstream"] = upstream
        raw_port = cfg.get("port")
        preferred = DEFAULT_ROUTER_PORT if raw_port is None else int(raw_port)
        chosen_port = pick_router_port(preferred)
        cfg["port"] = chosen_port
        save_router_config(cfg, h)

        cmd = [
            sys.executable,
            "-m",
            "claude_hub.router",
            "--home",
            str(h),
            "--port",
            str(chosen_port),
            "--upstream",
            str(cfg.get("upstream") or DEFAULT_API_BASE),
            "--threshold",
            str(cfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)),
            "--policy",
            str(cfg.get("policy", DEFAULT_ROUTING_POLICY)),
            "--auto-failover" if cfg.get("auto_failover", True) else "--no-auto-failover",
        ]
        env = os.environ.copy()
        env["CLAUDE_HUB_HOME"] = str(h)
        lp = router_log_path(h)
        with lp.open("a", encoding="utf-8") as log_fh:
            secure_chmod(lp, 0o600)
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_fh,
                env=env,
                **detached_popen_kwargs(),
            )

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            st = get_router_status(h)
            if st.get("running"):
                return st
            if proc.poll() is not None:
                raise RuntimeError(
                    f"claude-hub router exited during startup (code {proc.returncode}). Check {lp}"
                )
            time.sleep(0.08)

        raise RuntimeError(f"Timed out waiting for claude-hub router on 127.0.0.1:{chosen_port}. Check {lp}")


def ensure_router_running(home: pathlib.Path | None = None) -> dict[str, Any]:
    h = home or resolve_home()
    st = get_router_status(h)
    if st.get("running"):
        return st
    return start_router_daemon(h)


def stop_router_daemon(home: pathlib.Path | None = None) -> bool:
    """Stop the running router daemon (preserves config, secret, and routes for seamless restart)."""
    h = home or resolve_home()
    ep = _read_endpoint(h)
    if not ep:
        return False
    pid, _, _ = ep
    was_running = pid_alive(pid)
    if was_running:
        with contextlib.suppress(Exception):
            router_request(h, "POST", "/_hub/shutdown", {}, timeout=1.5)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and pid_alive(pid):
            time.sleep(0.08)
        if pid_alive(pid):
            with contextlib.suppress(OSError):
                terminate_process(pid)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and pid_alive(pid):
                time.sleep(0.08)
    router_endpoint_path(h).unlink(missing_ok=True)
    router_state_path(h).unlink(missing_ok=True)
    return was_running


def serve_forever(
    home: pathlib.Path,
    *,
    port: int,
    upstream: str,
    auto_failover: bool,
    switch_threshold: float = DEFAULT_SWITCH_THRESHOLD,
    policy: str = DEFAULT_ROUTING_POLICY,
) -> int:
    ensure_private_real_dir(router_dir(home))
    secret = ensure_router_secret(home)
    state = RouterState(
        home,
        port=port,
        secret=secret,
        upstream=upstream,
        auto_failover=auto_failover,
        switch_threshold=switch_threshold,
        policy=policy,
    )
    try:
        server = AuthRouterServer(("127.0.0.1", port), state)
    except OSError:
        # Preferred port was taken between selection and bind: fall back to the next free one.
        server = AuthRouterServer(("127.0.0.1", pick_router_port(port + 1 if port else 0)), state)
    state.port = int(server.server_address[1])
    state._persist_state()
    state._log(
        "START",
        pid=os.getpid(),
        port=state.port,
        auto_failover=auto_failover,
        threshold=state.switch_threshold,
        policy=state.policy,
        upstream=upstream,
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                signal.signal(sig, _on_signal)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        state._persist_routes()
        state._log("STOP", pid=os.getpid(), port=state.port)
        ep = _read_endpoint(home)
        if ep and ep[0] == os.getpid():
            router_endpoint_path(home).unlink(missing_ok=True)
            router_state_path(home).unlink(missing_ok=True)
    return 0


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="claude-hub local loopback auth router daemon")
    p.add_argument("--home", default=None)
    p.add_argument("--port", type=int, default=DEFAULT_ROUTER_PORT)
    p.add_argument("--upstream", default=DEFAULT_API_BASE)
    p.add_argument("--threshold", type=float, default=DEFAULT_SWITCH_THRESHOLD)
    p.add_argument("--policy", choices=list(VALID_ROUTING_POLICIES), default=DEFAULT_ROUTING_POLICY)
    p.add_argument("--auto-failover", dest="auto_failover", action="store_true", default=True)
    p.add_argument("--no-auto-failover", dest="auto_failover", action="store_false")
    args = p.parse_args(argv)
    home = pathlib.Path(args.home).expanduser().resolve() if args.home else resolve_home()
    return serve_forever(
        home,
        port=args.port,
        upstream=args.upstream,
        auto_failover=args.auto_failover,
        switch_threshold=args.threshold,
        policy=args.policy,
    )


if __name__ == "__main__":
    raise SystemExit(_main())
