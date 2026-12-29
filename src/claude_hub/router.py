"""Local loopback live auth-routing daemon for zero-restart Claude Code switching & pooling.

How it works:
  1. ``claude-profile`` / ``claude-hub launch`` sets
     ``ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/r/<secret>/<acct>/<slot>`` and
     ``CLAUDE_CODE_GATEWAY_HINT_HEADERS=1``.
  2. When a session has not been switched, the router passes its ``Authorization`` header
     straight through to ``https://api.anthropic.com``.
  3. On every request, the router passively observes ``X-Claude-Code-*`` hint headers,
     ``anthropic-ratelimit-unified-*`` (including model-scoped ``7d_oi`` / ``usage-scopes``),
     and zero-buffering SSE token/usage events — keeping SQLite analytics & quota windows
     fresh with zero extra API calls.
  4. **Dynamic proactive switching & reactive failover**: Uses the unified scheduler
     (earliest-expiring capacity, dynamic safety margins, burn velocity, concurrent leases,
     session affinity, circuit breakers, and model-specific capability isolation) to switch
     accounts cleanly at request boundaries without terminating Claude Code or child shells.
  5. **Verified thinking continuity**: Forwards requests verbatim first (verified HTTP 200
     across distinct personal orgs on Opus 5.6); if a strict org/model returns HTTP 400
     thinking-signature mismatch, applies a pre-response fallback chain
     (``thinking-binding-controls-2026-08-01`` -> surgical foreign thinking strip) and logs
     the exact continuity mode honestly.
  6. **Strict non-replay of ambiguous POSTs**: Separates TCP/TLS connect (safe pre-send retry
     with exponential backoff + jitter) from post-write errors (never replays ambiguous POST).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import http.client
import http.server
import json
import os
import pathlib
import random
import re
import secrets
import select
import signal
import socket
import socketserver
import ssl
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
    process_command,
    secure_chmod,
    terminate_process,
)
from claude_hub.config import account_map, load_registry, registry_path
from claude_hub.models import (
    decompress_http_body,
    model_family,
    parse_unified_response,
    sanitize_model_id,
)
from claude_hub.notify import VALID_LEVELS as VALID_NOTIFY_LEVELS
from claude_hub.notify import notify_event
from claude_hub.paths import (
    atomic_write_text,
    ensure_private_real_dir,
    machine_id,
    resolve_home,
    shared_dir,
)
from claude_hub.scheduler import (
    VALID_POLICIES as SCHEDULER_POLICIES,
)
from claude_hub.scheduler import (
    AccountCandidate,
    build_window_snapshot,
    select_from_candidates,
)
from claude_hub.usage import (
    DEFAULT_API_BASE,
    DEFAULT_ROUTING_POLICY,
    DEFAULT_SWITCH_THRESHOLD,
    AccountUsage,
    _parse_unified_headers,
    _read_macos_keychain_token,
    account_needs_proactive_switch,
    is_quota_rejection,
    load_usage_cache,
    record_usage_history,
    update_usage_cache,
    usage_cache_path,
    usage_still_relevant,
)

VALID_ROUTING_POLICIES: tuple[str, ...] = SCHEDULER_POLICIES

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
# Only real generations spend quota: proactive switching and 429/401 failover apply to these.
QUOTA_PATHS = ("/v1/messages",)

# Upstream keep-alive pool: idle connections are reused for this long, then discarded.
UPSTREAM_IDLE_TTL = 45.0
UPSTREAM_MAX_IDLE_PER_HOST = 16
UPSTREAM_TIMEOUT = 600

# Graceful shutdown: how long in-flight streams may keep running after the listener closes.
DEFAULT_DRAIN_TIMEOUT = 30.0
HANDOVER_DRAIN_TIMEOUT = 900.0
# How long a restarting router retries binding its configured port before picking another one
# (every live session has that port baked into ANTHROPIC_BASE_URL).
BIND_RETRY_SECONDS = 6.0
# Background persistence cadence for usage telemetry and routes.
FLUSH_INTERVAL = 0.5
# A token read from the interactive login store is re-read at most this often.
LOGIN_TOKEN_TTL = 60.0
# Bound on remembered session -> account pins (oldest pins are forgotten first).
MAX_SESSION_ROUTES = 500
ROUTER_FEATURES = (
    "handover",
    "drain",
    "cas-switch",
    "keepalive",
    "sse-tap",
    "dynamic-scheduler",
    "thinking-continuity",
    "circuit-breaker",
)

# Pre-send connect retries (zero bytes transmitted -> strictly idempotent).
MAX_CONNECT_RETRIES = 2
CONNECT_BACKOFF_BASE = 0.35

# Circuit breaker thresholds
CIRCUIT_FAILURE_THRESHOLD = 3
CIRCUIT_BASE_COOLDOWN_S = 15.0
CIRCUIT_MAX_COOLDOWN_S = 300.0

# Sleep/wake detection threshold: wall clock advancing >15s faster than monotonic clock
WAKE_DRIFT_THRESHOLD_S = 15.0

_PRE_SEND_CONNECT_ERRORS: tuple[type[BaseException], ...] = (
    socket.gaierror,
    ConnectionRefusedError,
    TimeoutError,
    socket.timeout,
    ssl.SSLError,
    OSError,
)
_STALE_CONN_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionError,
    http.client.BadStatusLine,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
)
_CLIENT_GONE_ERRORS: tuple[type[BaseException], ...] = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _make_stream_decompressor(cenc: str):
    """Return an incremental ``decompress(chunk) -> bytes`` callable for ``Content-Encoding``."""
    enc = (cenc or "").strip().lower()
    if not enc or enc == "identity":
        return lambda b: b
    if "gzip" in enc or "x-gzip" in enc or "deflate" in enc:
        d = zlib.decompressobj(zlib.MAX_WBITS | 32)
        return d.decompress
    if "zstd" in enc:
        try:
            from compression import zstd as std_zstd  # type: ignore[import-not-found]

            d = std_zstd.ZstdDecompressor()
            return d.decompress
        except Exception:
            pass
        try:
            import zstandard  # type: ignore[import-not-found]

            d = zstandard.ZstdDecompressor().decompressobj()
            return d.decompress
        except Exception:
            return None
    if "br" in enc:
        try:
            import brotli  # type: ignore[import-not-found]

            d = brotli.Decompressor()
            return d.process
        except Exception:
            return None
    return None


def _supported_accept_encoding(raw: str) -> str:
    """Keep encodings we can passively tap (always gzip/deflate; plus br/zstd if available)."""
    supported = {"gzip", "x-gzip", "deflate", "identity"}
    if _make_stream_decompressor("zstd") is not None:
        supported.add("zstd")
    if _make_stream_decompressor("br") is not None:
        supported.add("br")
    kept = []
    for part in raw.split(","):
        tok = part.strip()
        name = tok.split(";", 1)[0].strip().lower()
        if name in supported:
            kept.append(tok)
    return ", ".join(kept) if kept else "gzip, deflate"


class _SSEUsageTap:
    """Zero-buffering incremental SSE parser that extracts non-sensitive token metrics."""

    __slots__ = (
        "_buf",
        "message_id",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_creation_tokens",
        "cache_read_tokens",
        "cache_5m_tokens",
        "cache_1h_tokens",
        "thinking_tokens",
        "stop_reason",
        "stream_complete",
        "last_event",
        "input_transformations",
    )

    def __init__(self) -> None:
        self._buf = b""
        self.message_id: str | None = None
        self.model: str | None = None
        self.input_tokens: int | None = None
        self.output_tokens: int | None = None
        self.cache_creation_tokens: int | None = None
        self.cache_read_tokens: int | None = None
        self.cache_5m_tokens: int | None = None
        self.cache_1h_tokens: int | None = None
        self.thinking_tokens: int | None = None
        self.stop_reason: str | None = None
        self.stream_complete: bool = False
        self.last_event: str | None = None
        self.input_transformations: list[Any] = []

    @staticmethod
    def _opt_int(val: Any) -> int | None:
        return val if type(val) is int and 0 <= val < 10**12 else None

    def _merge_usage(self, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        for attr, key in (
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("cache_creation_tokens", "cache_creation_input_tokens"),
            ("cache_read_tokens", "cache_read_input_tokens"),
        ):
            v = self._opt_int(usage.get(key))
            if v is not None:
                cur = getattr(self, attr)
                setattr(self, attr, v if cur is None else max(cur, v))
        cc = usage.get("cache_creation")
        if isinstance(cc, dict):
            c5 = self._opt_int(cc.get("ephemeral_5m_input_tokens"))
            c1 = self._opt_int(cc.get("ephemeral_1h_input_tokens"))
            if c5 is not None:
                self.cache_5m_tokens = c5 if self.cache_5m_tokens is None else max(self.cache_5m_tokens, c5)
            if c1 is not None:
                self.cache_1h_tokens = c1 if self.cache_1h_tokens is None else max(self.cache_1h_tokens, c1)
        od = usage.get("output_tokens_details")
        if isinstance(od, dict):
            th = self._opt_int(od.get("thinking_tokens"))
            if th is not None:
                self.thinking_tokens = th if self.thinking_tokens is None else max(self.thinking_tokens, th)

    def feed_chunk(self, chunk: bytes) -> None:
        """Process one streamed bytes chunk without holding or modifying outgoing bytes."""
        if not chunk:
            return
        # Fast path: only parse lines that can contain event metadata or usage JSON
        data = self._buf + chunk
        lines = data.split(b"\n")
        self._buf = lines[-1][-65536:]  # cap incomplete tail
        for raw_line in lines[:-1]:
            line = raw_line.rstrip(b"\r")
            if line.startswith(b"event:"):
                ev = line[6:].strip().decode("ascii", errors="ignore")
                self.last_event = ev
                if ev == "message_stop":
                    self.stream_complete = True
                continue
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == b"[DONE]":
                continue
            # Avoid parsing huge text/tool_use content_block_delta payloads on hot path
            if (
                b'"message_start"' not in payload
                and b'"message_delta"' not in payload
                and b'"message_stop"' not in payload
            ):
                continue
            try:
                obj = json.loads(payload)
            except (ValueError, RecursionError):
                continue
            if not isinstance(obj, dict):
                continue
            etype = obj.get("type")
            if etype == "message_start":
                msg = obj.get("message")
                if isinstance(msg, dict):
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        self.message_id = mid
                    mod = sanitize_model_id(msg.get("model"))
                    if mod:
                        self.model = mod
                    self._merge_usage(msg.get("usage"))
                    trans = msg.get("input_transformations")
                    if isinstance(trans, list) and trans:
                        self.input_transformations = trans
            elif etype == "message_delta":
                delta = obj.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                    self.stop_reason = delta["stop_reason"]
                self._merge_usage(obj.get("usage"))
                trans = obj.get("input_transformations")
                if isinstance(trans, list) and trans:
                    self.input_transformations = trans
            elif etype == "message_stop":
                self.stream_complete = True

    def feed_json_body(self, raw: bytes) -> None:
        """Extract usage from a non-streaming JSON /v1/messages response."""
        try:
            obj = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        mid = obj.get("id")
        if isinstance(mid, str) and mid:
            self.message_id = mid
        mod = sanitize_model_id(obj.get("model"))
        if mod:
            self.model = mod
        if isinstance(obj.get("stop_reason"), str):
            self.stop_reason = obj["stop_reason"]
        self._merge_usage(obj.get("usage"))
        trans = obj.get("input_transformations")
        if isinstance(trans, list) and trans:
            self.input_transformations = trans
        self.stream_complete = True


class CircuitTracker:
    """Thread-safe per-account circuit breaker (CLOSED -> OPEN -> HALF_OPEN)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # account -> {"streak": int, "open_until": float, "trips": int}
        self._state: dict[str, dict[str, Any]] = {}

    def record_success(self, account: str) -> None:
        with self._lock:
            self._state.pop(account, None)

    def record_failure(self, account: str, *, now: float | None = None, weight: int = 1) -> tuple[str, float | None]:
        cur = time.time() if now is None else now
        with self._lock:
            rec = self._state.setdefault(account, {"streak": 0, "open_until": 0.0, "trips": 0})
            rec["streak"] += max(1, weight)
            if rec["streak"] >= CIRCUIT_FAILURE_THRESHOLD:
                rec["trips"] += 1
                backoff = min(CIRCUIT_MAX_COOLDOWN_S, CIRCUIT_BASE_COOLDOWN_S * (2 ** (rec["trips"] - 1)))
                jitter = random.uniform(0.0, min(5.0, backoff * 0.2))
                rec["open_until"] = cur + backoff + jitter
                return "OPEN", rec["open_until"]
            return "CLOSED", None

    def get(self, account: str, *, now: float | None = None) -> tuple[str, float | None, int]:
        """Return ``(state, open_until, failure_streak)``."""
        cur = time.time() if now is None else now
        with self._lock:
            rec = self._state.get(account)
            if not rec:
                return "CLOSED", None, 0
            until = float(rec.get("open_until") or 0.0)
            streak = int(rec.get("streak") or 0)
            if until > cur:
                return "OPEN", until, streak
            if until > 0.0:
                return "HALF_OPEN", None, streak
            return "CLOSED", None, streak

    def reset_expired(self, *, now: float | None = None) -> None:
        cur = time.time() if now is None else now
        with self._lock:
            for rec in self._state.values():
                if rec.get("open_until") and float(rec["open_until"]) <= cur:
                    rec["open_until"] = 0.0

    def snapshot(self, *, now: float | None = None) -> dict[str, dict[str, Any]]:
        cur = time.time() if now is None else now
        with self._lock:
            out: dict[str, dict[str, Any]] = {}
            for acct, rec in self._state.items():
                until = float(rec.get("open_until") or 0.0)
                st = "OPEN" if until > cur else ("HALF_OPEN" if until > 0.0 else "CLOSED")
                out[acct] = {
                    "state": st,
                    "streak": int(rec.get("streak") or 0),
                    "open_until": until if until > cur else None,
                    "trips": int(rec.get("trips") or 0),
                }
            return out


def _is_thinking_signature_error(body_text: str) -> bool:
    low = (body_text or "").lower()
    if "signature" not in low:
        return False
    return any(
        tok in low
        for tok in (
            "thinking",
            "invalid signature",
            "different conversation",
            "organization_binding",
            "cannot be modified",
        )
    )


def _apply_thinking_binding_drop(body: bytes, headers: dict[str, str]) -> tuple[bytes, dict[str, str]] | None:
    """Enable official Anthropic ``thinking-binding-controls-2026-08-01`` ``drop_block`` fallback."""
    try:
        jb = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(jb, dict):
        return None
    th = jb.get("thinking")
    if isinstance(th, dict):
        th = dict(th)
        th["block_binding"] = {"prefix_mismatch_behavior": "drop_block"}
        jb["thinking"] = th
    else:
        jb["thinking"] = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    new_body = json.dumps(jb, separators=(",", ":")).encode("utf-8")
    new_hdrs = dict(headers)
    new_hdrs["Content-Length"] = str(len(new_body))
    beta_key = next((k for k in new_hdrs if k.lower() == "anthropic-beta"), "anthropic-beta")
    cur_beta = new_hdrs.get(beta_key, "")
    flag = "thinking-binding-controls-2026-08-01"
    if flag not in cur_beta:
        new_hdrs[beta_key] = f"{cur_beta},{flag}" if cur_beta else flag
    return new_body, new_hdrs


def _strip_foreign_thinking_blocks(body: bytes, headers: dict[str, str]) -> tuple[bytes, dict[str, str]] | None:
    """Surgically strip historical ``thinking``/``redacted_thinking`` blocks while preserving all other content."""
    try:
        jb = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(jb, dict) or not isinstance(jb.get("messages"), list):
        return None
    removed = 0
    for msg in jb["messages"]:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        filtered = [
            b
            for b in content
            if not (isinstance(b, dict) and b.get("type") in ("thinking", "redacted_thinking"))
        ]
        if len(filtered) != len(content):
            removed += len(content) - len(filtered)
            msg["content"] = filtered
    if removed == 0:
        return None
    new_body = json.dumps(jb, separators=(",", ":")).encode("utf-8")
    new_hdrs = dict(headers)
    new_hdrs["Content-Length"] = str(len(new_body))
    return new_body, new_hdrs


def _close_quietly(conn: Any) -> None:
    with contextlib.suppress(Exception):
        conn.close()


def _conn_is_idle_and_open(conn: http.client.HTTPConnection) -> bool:
    """True if a pooled connection still looks usable (open socket with nothing unread on it).

    An idle keep-alive socket that has become readable means the server closed it (EOF) or sent
    something unexpected; either way it must not carry the next request.
    """
    sock = getattr(conn, "sock", None)
    if sock is None:
        return False
    try:
        if isinstance(sock, ssl.SSLSocket) and sock.pending():
            return False
        readable, _, _ = select.select([sock], [], [], 0)
    except (OSError, ValueError):
        return False
    return not readable


class UpstreamPool:
    """Thread-safe keep-alive pool of upstream HTTP(S) connections.

    Re-using connections skips a TCP + TLS handshake (typically 50-300 ms) on every request.
    """

    def __init__(
        self,
        ssl_context: ssl.SSLContext,
        *,
        max_idle_per_host: int = UPSTREAM_MAX_IDLE_PER_HOST,
        idle_ttl: float = UPSTREAM_IDLE_TTL,
        timeout: float = UPSTREAM_TIMEOUT,
    ) -> None:
        self.ssl_context = ssl_context
        self.max_idle = max_idle_per_host
        self.idle_ttl = idle_ttl
        self.timeout = timeout
        self._idle: dict[tuple[str, str, int], list[tuple[float, http.client.HTTPConnection]]] = {}
        self._lock = threading.Lock()
        self.created = 0
        self.reused = 0

    @staticmethod
    def key_for(parsed: urllib.parse.ParseResult) -> tuple[str, str, int]:
        scheme = "http" if parsed.scheme == "http" else "https"
        host = parsed.hostname or "api.anthropic.com"
        port = parsed.port or (80 if scheme == "http" else 443)
        return scheme, host, port

    def new_connection(self, key: tuple[str, str, int]) -> http.client.HTTPConnection:
        scheme, host, port = key
        with self._lock:
            self.created += 1
        if scheme == "http":
            return http.client.HTTPConnection(host, port, timeout=self.timeout)
        return http.client.HTTPSConnection(host, port, context=self.ssl_context, timeout=self.timeout)

    def acquire(self, key: tuple[str, str, int]) -> tuple[http.client.HTTPConnection, bool]:
        """Return ``(connection, reused)``; ``reused`` connections may still turn out stale."""
        now = time.monotonic()
        discard: list[http.client.HTTPConnection] = []
        found: http.client.HTTPConnection | None = None
        with self._lock:
            stack = self._idle.get(key)
            while stack:
                ts, conn = stack.pop()
                if now - ts <= self.idle_ttl and _conn_is_idle_and_open(conn):
                    found = conn
                    self.reused += 1
                    break
                discard.append(conn)
        for conn in discard:
            _close_quietly(conn)
        if found is not None:
            return found, True
        return self.new_connection(key), False

    def release(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        with self._lock:
            stack = self._idle.setdefault(key, [])
            if len(stack) < self.max_idle:
                stack.append((time.monotonic(), conn))
                return
        _close_quietly(conn)

    def idle_count(self) -> int:
        with self._lock:
            return sum(len(v) for v in self._idle.values())

    def close_all(self) -> None:
        with self._lock:
            conns = [c for stack in self._idle.values() for _, c in stack]
            self._idle.clear()
        for conn in conns:
            _close_quietly(conn)


def _unified_rejected(headers: dict[str, str]) -> bool:
    """True if Anthropic's unified rate limiter says this account's quota rejected the request.

    Delegates to :func:`usage.is_quota_rejection` so the router and the dashboards classify
    identical headers identically (``...-overage-status: rejected`` is never a quota rejection).
    """
    return is_quota_rejection(headers)


def _has_unified_headers(headers: dict[str, str]) -> bool:
    return any(k.lower().startswith("anthropic-ratelimit-unified-") for k in headers)


def classify_upstream_failure(
    status: int,
    headers: dict[str, str],
    body_text: str,
    *,
    model: str | None = None,
) -> str:
    """Classify a 429/401/403/404 so failover only fires when another account can actually help.

    Returns one of:
      - ``"quota"``: account-wide unified limiter rejected (5h/7d cap) -> fail over.
      - ``"model_ineligible"``: this model (e.g. Fable) requires credits or is unavailable on
        this account's plan -> fail over for this model only; keep account healthy for others.
      - ``"model_quota"``: a model-specific weekly cap (e.g. ``7d_oi`` / ``seven_day_fable``) is
        exhausted -> fail over for this model only; keep account healthy for other models.
      - ``"throttled"``: 429 without a quota rejection (burst/concurrency throttle).
      - ``"revoked"``: 401 with a revoked token -> fail over.
      - ``"auth"``: other 401 (expired/invalid token) -> fail over away from swapped tokens.
      - ``"other"``: anything else.
    """
    if status == 401:
        return "revoked" if "revoked" in body_text.lower() else "auth"
    if status in (429, 403, 404):
        parsed = parse_unified_response(status, headers, body_text, model=model)
        if parsed.is_model_plan_ineligible:
            return "model_ineligible"
        if parsed.is_model_quota_rejection:
            return "model_quota"
        if status == 429:
            return "quota" if (parsed.is_account_quota_rejection or _unified_rejected(headers)) else "throttled"
    return "other"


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
    """Decode a (possibly gzip/deflate/br/zstd-compressed) error body for keyword inspection only."""
    return decompress_http_body(raw, headers)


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


def read_router_config_file(home: pathlib.Path | None = None) -> dict[str, Any]:
    """The persisted router settings exactly as stored (no defaults, no environment overrides)."""
    try:
        data = json.loads(router_config_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_router_config_file(home: pathlib.Path | None = None, **changes: Any) -> dict[str, Any]:
    """Change individual persisted settings without baking environment overrides into the file.

    ``CLAUDE_HUB_API_BASE``/``CLAUDE_HUB_ROUTER_PORT`` are per-invocation overrides: writing the
    merged view back would silently point every future router at that upstream.
    """
    raw = read_router_config_file(home)
    raw.update({k: v for k, v in changes.items() if v is not None})
    save_router_config(raw, home)
    return raw


def load_router_config(home: pathlib.Path | None = None, *, apply_env: bool = True) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "port": DEFAULT_ROUTER_PORT,
        "auto_failover": True,
        "switch_threshold": DEFAULT_SWITCH_THRESHOLD,
        "dynamic_margin": True,
        "policy": DEFAULT_ROUTING_POLICY,
        "upstream": DEFAULT_API_BASE,
        "notify": "important",
    }
    cfg.update(read_router_config_file(home))
    if apply_env:
        env_port = os.environ.get("CLAUDE_HUB_ROUTER_PORT")
        if env_port and env_port.isdigit():
            cfg["port"] = int(env_port)
        env_up = os.environ.get("CLAUDE_HUB_API_BASE")
        if env_up:
            cfg["upstream"] = env_up
    if cfg.get("notify") not in VALID_NOTIFY_LEVELS:
        cfg["notify"] = "important"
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
    cfg["dynamic_margin"] = bool(cfg.get("dynamic_margin", True))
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
    # Give a freshly crashed router socket a brief window to finish releasing the port
    for _ in range(5):
        if _port_is_available(preferred):
            return preferred
        time.sleep(0.05)
    for cand in range(preferred + 1, preferred + PORT_SCAN_RANGE):
        if _port_is_available(cand):
            return cand
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


_FULL_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def _looks_like_full_session_id(value: str) -> bool:
    return bool(_FULL_SESSION_ID_RE.match(value or ""))


_STDERR_IS_ROUTER_LOG = False


def _redirect_stderr_to(path: pathlib.Path) -> None:
    """After log rotation, point the daemon's stderr (tracebacks) at the fresh router.log."""
    if not _STDERR_IS_ROUTER_LOG:
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.dup2(fd, 2)
        finally:
            os.close(fd)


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


def _is_quota_path(path_with_query: str, base_prefix: str = "") -> bool:
    """True for requests that spend plan quota (``POST /v1/messages``), not count_tokens/batches."""
    path_only = path_with_query.partition("?")[0].rstrip("/")
    if base_prefix and path_only.startswith(base_prefix):
        path_only = path_only[len(base_prefix) :]
    return path_only in QUOTA_PATHS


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
        notify_level: str = "important",
        dynamic_margin: bool = True,
    ) -> None:
        self.home = home
        self.machine_id = machine_id(home)
        self.notify_level = notify_level if notify_level in VALID_NOTIFY_LEVELS else "important"
        self.port = port
        self.secret = secret
        self.upstream = upstream.rstrip("/")
        self.auto_failover = auto_failover
        self.switch_threshold = clamp_threshold(switch_threshold)
        self.dynamic_margin = bool(dynamic_margin)
        self.policy = policy if policy in VALID_ROUTING_POLICIES else DEFAULT_ROUTING_POLICY
        self.started_at = time.time()
        self.total_requests = 0
        self.total_swaps = 0
        self.proactive_swaps = 0
        self.total_failovers = 0
        self.network_errors = 0
        self.wake_events = 0
        self.lock = threading.RLock()
        self.usage_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self.manual: set[str] = set()
        self.session_routes: dict[str, str] = {}
        self.slots: dict[str, dict[str, Any]] = {}
        self.ssl_context = create_ssl_context()
        self.pool = UpstreamPool(self.ssl_context)
        self.circuits = CircuitTracker()
        self._alive_cache: dict[int, tuple[float, bool]] = {}

        # Per-account live in-flight request count & model-specific capabilities
        self._acct_inflight: dict[str, int] = {}
        # (account, model_family) -> {"state", "reason", "resets_at", "seen", "scope_id"}
        self._model_caps: dict[tuple[str, str], dict[str, Any]] = {}
        # (session_id, account) -> "api_drop_block" | "stripped_foreign_thinking"
        self._thinking_fallback_cache: dict[tuple[str, str], str] = {}
        # session_id -> last wall timestamp of warm prompt cache on active account
        self._session_cache_warm: dict[str, tuple[str, float]] = {}

        # Sleep/wake clock-jump monitor
        self._last_wall = time.time()
        self._last_mono = time.monotonic()

        # Lightweight mtime-validated caches to avoid disk churn on every request
        self._reg_cache: tuple[tuple[int, int] | None, dict[str, Any] | None] = (None, None)
        # account -> (oauth_token stat signature, token, fingerprint)
        self._tok_cache: dict[str, tuple[tuple[int, int], str, str]] = {}
        self._login_tok_cache: dict[str, tuple[float, str | None]] = {}
        self._usage_mem: dict[str, AccountUsage] = {}
        self._usage_disk_sig: tuple[int, int] | None = None
        self._usage_disk: dict[str, AccountUsage] = {}

        # In-flight proxied requests (graceful drain) and background persistence
        self.inflight = 0
        self._inflight_cv = threading.Condition()
        self._pending_usage: dict[str, AccountUsage] = {}
        self._pending_db_ops: list[tuple[str, dict[str, Any]]] = []
        self._routes_dirty = False
        self._flush_cv = threading.Condition()
        self._flusher: threading.Thread | None = None
        self._stopping = False
        # Set once another router process owns the endpoint (after a handover): stop writing
        # shared routing state so the new owner's view is never clobbered.
        self.persist_enabled = True

        # Cached local_profile -> global_account_id map refreshed alongside registry
        self._l2g_cache: dict[str, str] = {}
        self._l2g_ts: float = 0.0

        self._load_routes()
        self._load_model_caps_from_db()

    def global_id_for(self, account: str | None) -> str | None:
        if not account:
            return None
        now = time.monotonic()
        if not self._l2g_cache or (now - self._l2g_ts) > 15.0:
            with contextlib.suppress(Exception):
                from claude_hub.identity import local_to_global_map

                self._l2g_cache = local_to_global_map(self.get_registry_cached(), self.home)
                self._l2g_ts = now
        return self._l2g_cache.get(account)

    def _load_model_caps_from_db(self) -> None:
        with contextlib.suppress(Exception):
            from claude_hub.ledger import database

            with database(self.home, write=False) as db:
                for r in db.execute("SELECT * FROM model_capabilities"):
                    self._model_caps[(r["account"], r["model_family"])] = {
                        "state": r["state"],
                        "reason": r["reason"],
                        "resets_at": r["resets_at"],
                        "seen": r["seen"],
                        "scope_id": r["scope_id"],
                    }

    def check_sleep_wake(self, *, now_wall: float | None = None, now_mono: float | None = None) -> bool:
        """Detect OS sleep/wake via wall-vs-monotonic clock drift and reset stale sockets."""
        wall = time.time() if now_wall is None else now_wall
        mono = time.monotonic() if now_mono is None else now_mono
        with self.lock:
            drift = (wall - self._last_wall) - (mono - self._last_mono)
            self._last_wall = wall
            self._last_mono = mono
            if drift <= WAKE_DRIFT_THRESHOLD_S:
                return False
            self.wake_events += 1
        self.pool.close_all()
        self.circuits.reset_expired(now=wall)
        self._log("WAKE_DETECTED", drift_s=round(drift, 1))
        return True

    def begin_account_request(self, account: str) -> None:
        with self.lock:
            self._acct_inflight[account] = self._acct_inflight.get(account, 0) + 1

    def end_account_request(self, account: str) -> None:
        with self.lock:
            cur = self._acct_inflight.get(account, 0)
            if cur <= 1:
                self._acct_inflight.pop(account, None)
            else:
                self._acct_inflight[account] = cur - 1

    def queue_db_op(self, kind: str, payload: dict[str, Any]) -> None:
        if self._flusher is None:
            self._apply_db_ops([(kind, payload)])
            return
        with self._flush_cv:
            if len(self._pending_db_ops) < 2000:
                self._pending_db_ops.append((kind, payload))
            self._flush_cv.notify_all()

    def _apply_db_ops(self, ops: list[tuple[str, dict[str, Any]]]) -> None:
        if not ops:
            return
        notify_cloud = False
        with contextlib.suppress(Exception):
            from claude_hub.cloud_sync import is_cloud_sync_configured, notify_sync_daemon
            from claude_hub.identity import hash_project
            from claude_hub.ledger import (
                database,
                enqueue_outbox,
                event,
                record_message,
                record_quota_sample,
                record_switch_event,
                upsert_global_model_capability,
                upsert_global_window,
                upsert_model_capability,
                upsert_window,
            )
            from claude_hub.models import PRICING_VERSION, estimate_message_cost

            cloud_on = is_cloud_sync_configured(self.home)
            with database(self.home, write=True) as db:
                for kind, p in ops:
                    if kind == "window":
                        upsert_window(db, **p)
                        acct = p.get("account")
                        gid = self.global_id_for(acct)
                        if gid and p.get("name") == "auth":
                            if cloud_on:
                                enqueue_outbox(
                                    db,
                                    "profile_auth",
                                    {
                                        "global_account_id": gid,
                                        "local_profile": str(acct),
                                        "auth_status": "revoked",
                                        "auth_kind": "setup-token" if p.get("generation") else "login",
                                        "machine_id": self.machine_id,
                                    },
                                    urgency="immediate",
                                )
                                notify_cloud = True
                        elif gid and p.get("name"):
                            rec = upsert_global_window(
                                db,
                                global_account_id=gid,
                                window_name=str(p["name"]),
                                scope_id=str(p.get("scope_id") or ""),
                                pct=p.get("pct"),
                                resets_at=p.get("resets"),
                                status=p.get("status"),
                                observed_at=p.get("seen"),
                                source_machine=self.machine_id,
                            )
                            if cloud_on and rec.accepted:
                                is_imm = rec.significant_change or rec.window.status == "rejected"
                                enqueue_outbox(
                                    db,
                                    "quota_observation",
                                    {
                                        "global_account_id": gid,
                                        "window_name": rec.window.window_name,
                                        "scope_id": rec.window.scope_id,
                                        "pct": rec.window.pct,
                                        "resets_at": rec.window.resets_at,
                                        "status": rec.window.status,
                                        "observed_at": rec.window.observed_at,
                                        "confidence": rec.window.confidence,
                                        "burn_rate": rec.window.burn_rate,
                                        "source_machine": self.machine_id,
                                    },
                                    urgency="immediate" if is_imm else "batched",
                                )
                                if is_imm:
                                    notify_cloud = True
                    elif kind == "quota_sample":
                        gid = self.global_id_for(p.get("account"))
                        record_quota_sample(db, global_account_id=gid, **p)
                    elif kind == "model_cap":
                        upsert_model_capability(db, **p)
                        gid = self.global_id_for(p.get("account"))
                        if gid and p.get("model_family"):
                            upsert_global_model_capability(
                                db,
                                global_account_id=gid,
                                model_family=str(p["model_family"]),
                                state=str(p.get("state") or "unknown"),
                                reason=str(p.get("reason") or ""),
                                resets_at=p.get("resets_at"),
                                observed_at=p.get("seen"),
                                scope_id=p.get("scope_id"),
                                source_machine=self.machine_id,
                            )
                            if cloud_on:
                                enqueue_outbox(
                                    db,
                                    "model_capability",
                                    {
                                        "global_account_id": gid,
                                        "model_family": str(p["model_family"]),
                                        "state": str(p.get("state") or "unknown"),
                                        "reason": str(p.get("reason") or ""),
                                        "resets_at": p.get("resets_at"),
                                        "observed_at": p.get("seen") or time.time(),
                                        "scope_id": p.get("scope_id"),
                                        "source_machine": self.machine_id,
                                    },
                                    urgency="immediate",
                                )
                                notify_cloud = True
                    elif kind == "message":
                        gid = self.global_id_for(p.get("account"))
                        msg_key = record_message(db, global_account_id=gid, **p)
                        if cloud_on and gid:
                            cost_usd, _ = estimate_message_cost(
                                p.get("model"),
                                input_tokens=p.get("input_tokens"),
                                output_tokens=p.get("output_tokens"),
                                cache_creation_tokens=p.get("cache_creation_tokens"),
                                cache_read_tokens=p.get("cache_read_tokens"),
                                cache_5m_tokens=p.get("cache_5m_tokens"),
                                cache_1h_tokens=p.get("cache_1h_tokens"),
                            )
                            enqueue_outbox(
                                db,
                                "analytics_message",
                                {
                                    "msg_key": msg_key,
                                    "at": p.get("now") or time.time(),
                                    "global_account_id": gid,
                                    "model": p.get("model"),
                                    "session_id": p.get("session"),
                                    "project_hash": hash_project(p.get("project")),
                                    "machine_id": self.machine_id,
                                    "input_tokens": int(p.get("input_tokens") or 0),
                                    "output_tokens": int(p.get("output_tokens") or 0),
                                    "cache_creation": int(p.get("cache_creation_tokens") or 0),
                                    "cache_read": int(p.get("cache_read_tokens") or 0),
                                    "cache_5m": int(p.get("cache_5m_tokens") or 0),
                                    "cache_1h": int(p.get("cache_1h_tokens") or 0),
                                    "thinking_tokens": int(p.get("thinking_tokens") or 0),
                                    "cost_usd": cost_usd,
                                    "pricing_version": PRICING_VERSION if cost_usd is not None else None,
                                    "source": p.get("source") or "router-sse",
                                },
                                urgency="batched",
                            )
                    elif kind == "switch":
                        from_gid = self.global_id_for(p.get("from_account"))
                        to_gid = self.global_id_for(p.get("to_account"))
                        record_switch_event(db, from_global_id=from_gid, to_global_id=to_gid, **p)
                        if cloud_on and to_gid:
                            trig = str(p.get("trigger") or "auto")
                            is_imm = "failover" in trig or "proactive" in trig
                            enqueue_outbox(
                                db,
                                "switch_event",
                                {
                                    "at": p.get("at") or time.time(),
                                    "session_id": p.get("session"),
                                    "from_global_id": from_gid,
                                    "to_global_id": to_gid,
                                    "model": p.get("model"),
                                    "trigger": trig,
                                    "reason": p.get("reason"),
                                    "policy": p.get("policy"),
                                    "recovery_ms": p.get("recovery_ms"),
                                    "thinking_continuity": p.get("thinking_continuity"),
                                    "machine_id": self.machine_id,
                                },
                                urgency="immediate" if is_imm else "batched",
                            )
                            if is_imm:
                                notify_cloud = True
                    elif kind == "event":
                        gid = self.global_id_for(p.get("account"))
                        event(db, global_account_id=gid, **p)
                        if cloud_on:
                            enqueue_outbox(
                                db,
                                "analytics_event",
                                {
                                    "at": p.get("now") or time.time(),
                                    "global_account_id": gid,
                                    "model": p.get("model"),
                                    "session_id": p.get("session"),
                                    "project_hash": hash_project(p.get("project")),
                                    "machine_id": self.machine_id,
                                    "outcome": p.get("outcome") or "unknown",
                                    "reason": p.get("reason"),
                                    "first_ms": p.get("first_ms"),
                                    "total_ms": p.get("total_ms"),
                                    "output_tok_s": p.get("output_tok_s"),
                                    "request_class": p.get("request_class"),
                                    "thinking_continuity": p.get("thinking_continuity"),
                                },
                                urgency="batched",
                            )
            if notify_cloud:
                notify_sync_daemon(self.home)

    def _flush_loop(self) -> None:
        while True:
            with self._flush_cv:
                self._flush_cv.wait_for(
                    lambda: self._stopping or self._pending_usage or self._pending_db_ops or self._routes_dirty,
                )
                if self._stopping:
                    return
            time.sleep(FLUSH_INTERVAL)  # coalesce bursts (parallel subagent requests)
            self.flush()

    def flush(self) -> None:
        """Write pending usage telemetry, SQLite ledger ops, and routing state to disk."""
        with self._flush_cv:
            pending = self._pending_usage
            self._pending_usage = {}
            db_ops = self._pending_db_ops
            self._pending_db_ops = []
            routes_dirty = self._routes_dirty
            self._routes_dirty = False
        if pending:
            records = list(pending.values())
            with contextlib.suppress(Exception):
                update_usage_cache({r.account: r.to_dict() for r in records}, home=self.home)
            with contextlib.suppress(Exception):
                record_usage_history(records, home=self.home)
        if db_ops:
            self._apply_db_ops(db_ops)
        if routes_dirty:
            with self.lock:
                self._persist_routes_now()

    def begin_request(self) -> None:
        with self._inflight_cv:
            self.inflight += 1

    def end_request(self) -> None:
        with self._inflight_cv:
            self.inflight = max(0, self.inflight - 1)
            self._inflight_cv.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        """Block until no proxied request is in flight (or ``timeout``); True if idle."""
        with self._inflight_cv:
            return self._inflight_cv.wait_for(lambda: self.inflight == 0, timeout=max(0.0, timeout))

    def start_background_flusher(self) -> None:
        if self._flusher is not None:
            return
        self._flusher = threading.Thread(target=self._flush_loop, name="claude-hub-flush", daemon=True)
        self._flusher.start()

    def stop_background_flusher(self) -> None:
        with self._flush_cv:
            self._stopping = True
            self._flush_cv.notify_all()
        self.flush()

    def _mark_routes_dirty(self) -> None:
        if self._flusher is None:
            self._persist_routes_now()
            return
        with self._flush_cv:
            self._routes_dirty = True
            self._flush_cv.notify_all()

    # -- notifications ------------------------------------------------------------------

    def notify_switch(self, from_acct: str, to_acct: str, why: str) -> None:
        notify_event("switch", f"Switched {from_acct} → {to_acct}", why, level=self.notify_level)

    def notify_failover(self, from_acct: str, to_acct: str, verdict: str) -> None:
        what = "token revoked" if verdict == "revoked" else "quota limit hit"
        notify_event(
            "revoked" if verdict == "revoked" else "failover",
            f"{from_acct}: {what}",
            f"Session moved to {to_acct} without a restart",
            level=self.notify_level,
        )

    def notify_exhausted(self, account: str, verdict: str, tried: set[str]) -> None:
        notify_event(
            "exhausted",
            "No Claude account available",
            f"{account}: {verdict}; tried {', '.join(sorted(tried))}",
            level=self.notify_level,
        )

    def forget_login_token(self, account: str) -> None:
        self._login_tok_cache.pop(account, None)

    # -- cached lookups -----------------------------------------------------------------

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
        try:
            st = tf.stat()
        except OSError:
            st = None
        if st is not None and st.st_size > 0:
            sig = (st.st_mtime_ns, st.st_size)
            cached = self._tok_cache.get(account)
            if cached and cached[0] == sig:
                return cached[1]
            try:
                raw = tf.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                raw = ""
            tok = "".join(raw.split())
            if tok:
                fp = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]  # == auth.token_fingerprint
                self._tok_cache[account] = (sig, tok, fp)
                return tok
        # Interactive login store (macOS Keychain spawns `security`): cache briefly so a pick
        # across N accounts never forks N subprocesses per request.
        now = time.monotonic()
        hit = self._login_tok_cache.get(account)
        if hit is not None and now - hit[0] < LOGIN_TOKEN_TTL:
            return hit[1]
        tok_login = _read_macos_keychain_token(acc)
        self._login_tok_cache[account] = (now, tok_login)
        return tok_login

    def token_fp_for(self, account: str) -> str:
        """Fingerprint of the account's oauth_token file (same value as :func:`auth.token_fingerprint`)."""
        try:
            acc = account_map(self.get_registry_cached()).get(account)
        except Exception:
            acc = None
        if not acc:
            return ""
        try:
            st = (pathlib.Path(acc["config_dir"]) / "oauth_token").stat()
        except OSError:
            return ""
        if st.st_size == 0:
            return ""
        sig = (st.st_mtime_ns, st.st_size)
        cached = self._tok_cache.get(account)
        if not (cached and cached[0] == sig):
            self.get_account_token_cached(account)
            cached = self._tok_cache.get(account)
        if not cached:
            return token_fingerprint(pathlib.Path(acc["config_dir"]))
        return cached[2]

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
        with self._log_lock:
            try:
                lp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    size = lp.stat().st_size
                except OSError:
                    size = 0
                if size > MAX_LOG_BYTES:
                    rot = lp.with_suffix(".log.1")
                    with contextlib.suppress(OSError):
                        os.replace(lp, rot)
                        secure_chmod(rot, 0o600)
                    _redirect_stderr_to(lp)
                fd = os.open(lp, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as fh:
                    fh.write(line)
            except OSError:
                pass

    def _load_routes(self) -> None:
        rp = router_routes_path(self.home)
        if not rp.is_file():
            return
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.manual = set(data.get("manual") or [])
                sr = data.get("session_routes")
                sl = data.get("slots")
                if isinstance(sr, dict):
                    self.session_routes = {str(k): str(v) for k, v in sr.items()}
                if isinstance(sl, dict):
                    self.slots = {str(k): dict(v) for k, v in sl.items() if isinstance(v, dict)}
        except Exception:
            pass

    def _persist_routes(self) -> None:
        """Schedule a routes.json write (coalesced by the background flusher when running)."""
        self._mark_routes_dirty()

    def _pin_session(self, session_id: str, account: str) -> None:
        """Pin ``session_id`` to ``account``, keeping the pin map bounded (oldest pins dropped)."""
        self.session_routes.pop(session_id, None)
        self.session_routes[session_id] = account
        overflow = len(self.session_routes) - MAX_SESSION_ROUTES
        if overflow > 0:
            live = {
                sid
                for entry in self.slots.values()
                for sid in [entry.get("session_id") or "", *(entry.get("session_ids") or [])]
                if sid
            }
            for old_sid in list(self.session_routes):
                if overflow <= 0:
                    break
                if old_sid not in live:
                    del self.session_routes[old_sid]
                    self.manual.discard(old_sid)
                    overflow -= 1

    def _persist_routes_now(self) -> None:
        if not self.persist_enabled:
            return
        with self.lock:
            payload = json.dumps(
                {
                    "updated_at": time.time(),
                    "manual": sorted(self.manual),
                    "session_routes": self.session_routes,
                    "slots": self.slots,
                },
                indent=1,
            )
        with contextlib.suppress(OSError):
            atomic_write_text(router_routes_path(self.home), payload + "\n", mode=0o600)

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
            "notify": self.notify_level,
            "features": list(ROUTER_FEATURES),
        }
        if not self.persist_enabled:
            return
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

    def _resolve_session_query(self, query: str) -> str:
        """Map a full or unique-prefix session ID to a known session ID (exact match wins).

        Raises :class:`BadRequest` when a prefix is ambiguous, so a short prefix can never
        silently switch the wrong session.
        """
        q = query.strip().lower()
        known: set[str] = set(self.session_routes)
        for entry in self.slots.values():
            if entry.get("session_id"):
                known.add(str(entry["session_id"]))
            known.update(str(s) for s in entry.get("session_ids") or [])
        for sid in known:
            if sid.lower() == q:
                return sid
        matches = sorted({sid for sid in known if sid.lower().startswith(q)})
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise BadRequest(f"session prefix '{query}' is ambiguous ({len(matches)} matches); use more characters")
        return query.strip()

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
                    if len(sids) > 50:  # long-lived --bg daemons host many sessions over time
                        del sids[: len(sids) - 50]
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
                    self._pin_session(session_id, target)
                    changed = True

            if changed:
                self._persist_routes()
            return target

    def peek_route(self, slot_id: str, initial_account: str, session_id: str = "") -> str:
        """Current account for a slot/session without counting a request."""
        with self.lock:
            if session_id and session_id in self.session_routes:
                return self.session_routes[session_id]
            entry = self.slots.get(slot_id) or {}
            return str(entry.get("active_account") or initial_account)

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
        expected_from: str | None = None,
    ) -> list[dict[str, Any]]:
        """Switch one or all live routes (and optionally update pool/threshold/policy) atomically.

        ``expected_from`` makes a targeted switch a compare-and-swap: it only applies if the
        session/slot is still on that account. Concurrent requests of one session (parallel
        subagents) that all observe the same threshold crossing therefore switch exactly once.
        """
        now = time.time()
        switched: list[dict[str, Any]] = []
        norm_pool = [a.strip().lower() for a in pool_accounts if a and a.strip()] if pool_accounts is not None else None
        norm_thresh = clamp_threshold(switch_threshold) if switch_threshold is not None else None
        norm_pol = policy if policy in VALID_ROUTING_POLICIES else None

        if switch_all:
            with self.lock:
                for sl_id, entry in list(self.slots.items()):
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
                        entry["manual"] = True
                        entry["active_account"] = to_account
                        self.manual.update(entry.get("session_ids") or [])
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
            if switched:
                self._persist_routes_now()
            return switched

        with self.lock:
            # Targeted switch by session_id and/or slot_id
            matched_slots: list[str] = []
            prev_session_acct = ""
            if slot_id and slot_id in self.slots:
                matched_slots.append(slot_id)
            if session_id:
                session_id = self._resolve_session_query(session_id)
                for sl_id, entry in self.slots.items():
                    sids = set(entry.get("session_ids") or [])
                    if entry.get("session_id"):
                        sids.add(entry["session_id"])
                    if session_id in sids and sl_id not in matched_slots:
                        matched_slots.append(sl_id)

            if session_id and slot_id and slot_id in self.slots:
                slot = self.slots[slot_id]
                if session_id not in (slot.get("session_ids") or []) and session_id != slot.get("session_id"):
                    return []
            if reason == "manual" and not matched_slots:
                return []
            if to_account and reason != "manual" and (session_id in self.manual or any(self.slots[k].get("manual") for k in matched_slots)):
                return []
            if to_account and reason == "manual" and session_id:
                self.manual.add(session_id)
            if expected_from is not None:
                current = self.session_routes.get(session_id, "") if session_id else ""
                if not current and matched_slots:
                    first = self.slots[matched_slots[0]]
                    current = str(first.get("active_account") or first.get("initial_account") or "")
                if current and current != expected_from:
                    return []  # someone else already moved this session: nothing to do
                if to_account and current == to_account:
                    return []

            if session_id:
                prev_session_acct = self.session_routes.get(session_id, "")
                if not matched_slots and not _looks_like_full_session_id(session_id):
                    # Never pin a typo'd/partial ID that matches no live session.
                    return []
                if to_account:
                    self._pin_session(session_id, to_account)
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
                    if not session_id:
                        entry["manual"] = reason=="manual"
                        for esid in entry.get("session_ids") or []:
                            self._pin_session(esid,to_account)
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
        if switched:
            self._persist_routes_now()
        return switched

    def _disk_usage(self) -> dict[str, AccountUsage]:
        """Usage cache written by any process (CLI probes, other routers), re-read only on change."""
        cp = usage_cache_path(self.home)
        try:
            st = cp.stat()
            sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig is None:
            self._usage_disk, self._usage_disk_sig = {}, None
            return self._usage_disk
        if sig != self._usage_disk_sig:
            parsed: dict[str, AccountUsage] = {}
            for name, entry in load_usage_cache(self.home).items():
                if isinstance(entry, dict):
                    with contextlib.suppress(Exception):
                        parsed[name] = AccountUsage.from_dict(entry, cached=True)
            self._usage_disk, self._usage_disk_sig = parsed, sig
        return self._usage_disk

    def get_usage_snapshot(self, accounts: list[dict[str, Any]]) -> dict[str, AccountUsage]:
        """Best current knowledge of each account's quota for scheduling decisions.

        Unlike the dashboard cache, observations do not simply expire after a few minutes: a
        weekly window at 100% stays at 100% until its reset time, which the scheduler already
        honours. Only transient error states age out, and a REVOKED verdict is dropped as soon
        as the account's token changes.
        """
        out: dict[str, AccountUsage] = {}
        now = time.time()
        with self.usage_lock:
            disk = self._disk_usage()
            for acc in accounts:
                name = acc["name"]
                fp = self.token_fp_for(name)
                best: AccountUsage | None = None
                for cand in (self._usage_mem.get(name), disk.get(name)):
                    if cand is None or (cand.token_fp or "") != fp:
                        continue
                    if not usage_still_relevant(cand, now=now):
                        continue
                    if best is None or cand.checked_at > best.checked_at:
                        best = cand
                if best is not None:
                    out[name] = best
        # Overlay cross-machine reconciled global_windows from local SQLite (0 cloud network calls)
        with contextlib.suppress(Exception):
            from claude_hub.usage import _overlay_global_windows

            l2g = {a["name"]: g for a in accounts if (g := self.global_id_for(a["name"]))}
            for acc in accounts:
                name = acc["name"]
                fp = self.token_fp_for(name)
                merged = _overlay_global_windows(
                    out.get(name),
                    name,
                    cur_fp=fp,
                    home=self.home,
                    now=now,
                    l2g=l2g,
                )
                if merged is not None and usage_still_relevant(merged, now=now):
                    out[name] = merged
        return out

    def get_account_usage(self, account: str) -> AccountUsage | None:
        try:
            acc = account_map(self.get_registry_cached()).get(account)
        except Exception:
            return None
        if not acc:
            return None
        return self.get_usage_snapshot([acc]).get(account)

    def update_usage_from_response(
        self,
        account: str,
        status_code: int,
        headers: dict[str, str],
        body_text: str = "",
        *,
        model: str | None = None,
    ) -> AccountUsage | None:
        """Refresh in-memory usage, model capabilities, and queued SQLite windows off-thread."""
        has_rl = _has_unified_headers(headers)
        parsed_sig = parse_unified_response(status_code, headers, body_text, model=model)
        now = time.time()

        # Record model-specific capability updates independently of global 5h/7d windows
        if parsed_sig.model_signal is not None:
            sig = parsed_sig.model_signal
            with self.lock:
                self._model_caps[(account, sig.model_family)] = {
                    "state": sig.state,
                    "reason": sig.reason,
                    "resets_at": sig.resets_at,
                    "seen": now,
                    "scope_id": sig.scope_id,
                }
            self.queue_db_op(
                "model_cap",
                {
                    "account": account,
                    "model_family": sig.model_family,
                    "state": sig.state,
                    "reason": sig.reason,
                    "resets_at": sig.resets_at,
                    "seen": now,
                    "source": "router",
                    "scope_id": sig.scope_id,
                    "machine": self.machine_id,
                },
            )

        if status_code == 401 and "revoked" not in body_text.lower():
            # Expired/invalid access token: Claude Code refreshes its own token and retries.
            return None
        if status_code == 429 and not (
            parsed_sig.is_account_quota_rejection
            or parsed_sig.is_model_quota_rejection
            or parsed_sig.is_model_plan_ineligible
        ):
            if not has_rl and not any(k.lower() == "retry-after" for k in headers):
                return None
        elif status_code not in (401, 429) and not 200 <= status_code < 300:
            if not has_rl:
                return None
            status_code = 200
        if not has_rl and status_code not in (401, 429):
            return None
        try:
            if not account_map(self.get_registry_cached()).get(account):
                return None
            fp = self.token_fp_for(account)
            parsed = _parse_unified_headers(
                account, status_code, headers, body_text, token_fp=fp, model=model
            )
            with self.usage_lock:
                self._usage_mem[account] = parsed
            if status_code == 401 and "revoked" in body_text.lower():
                self._apply_db_ops(
                    [
                        (
                            "window",
                            {
                                "account": account,
                                "name": "auth",
                                "generation": fp,
                                "pct": 100.0,
                                "resets": None,
                                "seen": now,
                                "source": "router:401-revoked",
                                "status": "rejected",
                                "machine": self.machine_id,
                            },
                        )
                    ]
                )
            # Queue normalized window + quota-sample writes to SQLite ledger
            for wname, wobj in parsed_sig.windows.items():
                if wobj.pct is not None or wobj.status == "rejected":
                    eff_pct = 100.0 if wobj.status == "rejected" and wobj.pct is None else wobj.pct
                    self.queue_db_op(
                        "window",
                        {
                            "account": account,
                            "name": wname,
                            "generation": fp,
                            "pct": eff_pct,
                            "resets": wobj.reset,
                            "seen": now,
                            "source": "router-headers",
                            "status": wobj.status,
                            "scope_id": wobj.scope_id,
                            "machine": self.machine_id,
                        },
                    )
                    if eff_pct is not None:
                        self.queue_db_op(
                            "quota_sample",
                            {
                                "account": account,
                                "window": wname,
                                "pct": eff_pct,
                                "resets": wobj.reset,
                                "at": now,
                                "machine": self.machine_id,
                            },
                        )
            if self._flusher is None:
                update_usage_cache({account: parsed.to_dict()}, home=self.home)
                record_usage_history([parsed], home=self.home)
            else:
                with self._flush_cv:
                    self._pending_usage[account] = parsed
                    self._flush_cv.notify_all()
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
        proactive: bool = False,
        model: str | None = None,
        current_account: str | None = None,
        cache_warm: bool = False,
        dynamic_margin: bool | None = None,
    ) -> tuple[str, str, str] | None:
        """Pick the optimal eligible account using the unified dynamic quota scheduler.

        Respects model-specific capabilities (e.g. isolating Fable plan-ineligibility),
        dynamic safety margins, earliest-expiring weekly capacity, active in-flight load,
        circuit-breaker health, and session affinity.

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

        now = time.time()
        usage_map = self.get_usage_snapshot(usable_accs)
        fam = model_family(model)
        eff_policy = policy or self.policy
        eff_threshold = threshold if threshold is not None else self.switch_threshold
        eff_dynamic = self.dynamic_margin if dynamic_margin is None else dynamic_margin

        candidates: list[AccountCandidate] = []
        with self.lock:
            inflight_snap = dict(self._acct_inflight)
            caps_snap = dict(self._model_caps)

        # Incorporate remote active reservations and global model capabilities from local SQLite
        remote_busy: dict[str, int] = {}
        global_caps: dict[tuple[str, str], dict[str, Any]] = {}
        with contextlib.suppress(Exception):
            from claude_hub.ledger import active_global_reservations, database, database_path

            if database_path(self.home).is_file():
                g2l = {g: a["name"] for a in usable_accs if (g := self.global_id_for(a["name"]))}
                with database(self.home, write=False) as db:
                    for gres in active_global_reservations(db, now=now):
                        if str(gres.get("machine_id") or "") == self.machine_id:
                            continue
                        lp = g2l.get(str(gres.get("global_account_id") or ""))
                        if lp:
                            remote_busy[lp] = remote_busy.get(lp, 0) + 1
                    if fam:
                        for row in db.execute(
                            "SELECT global_account_id, state, reason, resets_at, observed_at "
                            "FROM global_model_capabilities WHERE model_family=?",
                            (fam,),
                        ):
                            lp = g2l.get(str(row["global_account_id"]))
                            if lp:
                                global_caps[(lp, fam)] = {
                                    "state": row["state"],
                                    "reason": row["reason"],
                                    "resets_at": row["resets_at"],
                                    "seen": float(row["observed_at"] or 0.0),
                                }

        for acc in usable_accs:
            name = acc["name"]
            u = usage_map.get(name)
            blocked: str | None = None
            windows = []
            if u is not None:
                if u.status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
                    blocked = u.status.lower()
                windows.append(
                    build_window_snapshot(
                        "five_hour",
                        u.five_hour_pct,
                        u.five_hour_reset,
                        u.checked_at,
                        u.source,
                        requested_model=model or "",
                        now=now,
                        unavailable=bool(acc.get("five_hour_applicable") is False and u.five_hour_pct is None),
                        status=u.five_hour_status,
                    )
                )
                windows.append(
                    build_window_snapshot(
                        "seven_day",
                        u.seven_day_pct,
                        u.seven_day_reset,
                        u.checked_at,
                        u.source,
                        requested_model=model or "",
                        now=now,
                        status=u.seven_day_status,
                    )
                )
                if u.model_windows:
                    for mw_name, mw_data in u.model_windows.items():
                        if isinstance(mw_data, dict):
                            windows.append(
                                build_window_snapshot(
                                    mw_name,
                                    mw_data.get("pct"),
                                    mw_data.get("reset"),
                                    u.checked_at,
                                    u.source,
                                    requested_model=model or "",
                                    now=now,
                                    status=mw_data.get("status"),
                                    scope_id=mw_data.get("scope_id"),
                                )
                            )
                if u.status == "LIMITED" and not any(w.state == "exhausted" for w in windows):
                    windows.append(
                        build_window_snapshot(
                            "limit",
                            100.0,
                            u.active_reset,
                            u.checked_at,
                            u.source,
                            requested_model=model or "",
                            now=now,
                            status="rejected",
                        )
                    )
            else:
                windows.append(
                    build_window_snapshot(
                        "five_hour",
                        None,
                        None,
                        None,
                        None,
                        requested_model=model or "",
                        now=now,
                        unavailable=bool(acc.get("five_hour_applicable") is False),
                    )
                )
                windows.append(
                    build_window_snapshot(
                        "seven_day",
                        None,
                        None,
                        None,
                        None,
                        requested_model=model or "",
                        now=now,
                    )
                )

            mc = caps_snap.get((name, fam)) if fam else None
            gmc = global_caps.get((name, fam)) if fam else None
            if gmc and (mc is None or float(gmc.get("seen") or 0.0) >= float(mc.get("seen") or 0.0)):
                mc = gmc
            c_state, c_until, c_streak = self.circuits.get(name, now=now)
            candidates.append(
                AccountCandidate(
                    account=name,
                    priority=int(acc.get("priority", 99)),
                    credential_kind="token",
                    credential_blocked=blocked,
                    windows=windows,
                    model_cap_state=mc.get("state") if mc else None,
                    model_cap_reason=mc.get("reason") if mc else None,
                    model_cap_resets_at=mc.get("resets_at") if mc else None,
                    active_sessions=inflight_snap.get(name, 0) + remote_busy.get(name, 0),
                    retry_until=u.retry_until if u else None,
                    circuit_state=c_state,
                    circuit_until=c_until,
                    failure_streak=c_streak,
                )
            )

        decision = select_from_candidates(
            candidates,
            now=now,
            model=model or "",
            policy=eff_policy,
            threshold=eff_threshold,
            dynamic_margin=eff_dynamic,
            current_account=current_account,
            cache_warm=cache_warm,
            proactive=False,  # caller already excluded current_account when switching
            allow_grace_tier=not proactive,
            exclude=exclude,
            pool=pool,
        )
        if not decision.selected:
            return None
        chosen = decision.selected
        why_txt = decision.reason or eff_policy
        # Coordinate failover/switch reservation with cloud coordinator if connected (bounded 0.8s)
        with contextlib.suppress(Exception):
            from claude_hub.cloud_sync import is_cloud_sync_connected, request_global_reservation

            if is_cloud_sync_connected(self.home):
                min_tier = 1 if (not proactive) else 2
                viable = sorted(
                    [e for e in decision.accounts if e.account not in exclude and e.tier >= min_tier],
                    key=lambda e: e.rank,
                    reverse=True,
                )
                req_cands = []
                for e in viable:
                    gid = self.global_id_for(e.account)
                    if gid and e.account in tokens_by_name:
                        acc_o = next((a for a in usable_accs if a["name"] == e.account), None)
                        req_cands.append(
                            {
                                "global_account_id": gid,
                                "local_profile": e.account,
                                "score": round(e.score, 3),
                                "base_threshold": float(eff_threshold),
                                "dynamic_margin": bool(eff_dynamic),
                                "priority": int(acc_o.get("priority", 99)) if acc_o else 99,
                            }
                        )
                if req_cands:
                    resp = request_global_reservation(
                        self.home,
                        idempotency_key=f"rsw-{self.machine_id}-{secrets.token_hex(6)}",
                        candidates=req_cands,
                        model=model or None,
                        estimated_cost_pct=3.0,
                        ttl_s=45.0,
                        timeout=0.8,
                    )
                    if isinstance(resp, dict) and resp.get("granted"):
                        sel_p = str(resp.get("selected_local_profile") or chosen)
                        if sel_p in tokens_by_name:
                            chosen = sel_p
                            why_txt = f"{why_txt} · global reservation"
        return chosen, tokens_by_name[chosen], why_txt

    def snapshot_routes(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of active & recent routes (pruning stale dead slots)."""
        now = time.time()
        with self.lock:
            out_slots: dict[str, Any] = {}
            stale: list[str] = []
            for sl_id, entry in self.slots.items():
                pid = entry.get("pid")
                idle = now - float(entry.get("last_seen") or 0)
                alive = self.pid_alive_cached(pid) if pid else idle < 3600
                if alive and idle > 7 * 86400:
                    alive = False  # PID long since recycled by an unrelated process
                if not alive and idle > 600:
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
                "inflight": self.inflight,
                "features": list(ROUTER_FEATURES),
                "session_routes": dict(self.session_routes),
                "slots": out_slots,
            }

    def health(self) -> dict[str, Any]:
        snap = self.snapshot_routes()
        return {
            "ok": True,
            "pid": os.getpid(),
            "port": self.port,
            "version": __version__,
            "machine_id": self.machine_id,
            "started_at": self.started_at,
            "uptime_s": round(time.time() - self.started_at, 1),
            "auto_failover": self.auto_failover,
            "switch_threshold": self.switch_threshold,
            "dynamic_margin": self.dynamic_margin,
            "policy": self.policy,
            "notify": self.notify_level,
            "upstream": self.upstream,
            "active_slots": sum(1 for v in snap["slots"].values() if v.get("alive")),
            "total_requests": self.total_requests,
            "total_swaps": self.total_swaps,
            "proactive_swaps": self.proactive_swaps,
            "total_failovers": self.total_failovers,
            "network_errors": self.network_errors,
            "wake_events": self.wake_events,
            "inflight": self.inflight,
            "circuits": self.circuits.snapshot(),
            "features": list(ROUTER_FEATURES),
            "upstream_connections": {
                "created": self.pool.created,
                "reused": self.pool.reused,
                "idle": self.pool.idle_count(),
            },
        }


class AuthRouterServer(http.server.ThreadingHTTPServer):
    # Address reuse is applied manually in server_bind (SO_EXCLUSIVEADDRUSE on Windows).
    allow_reuse_address = False
    daemon_threads = True
    request_queue_size = 128

    def __init__(
        self,
        server_address: tuple[str, int],
        state: RouterState,
        *,
        inherited_socket: socket.socket | None = None,
    ) -> None:
        self.state = state
        self.handover_child: subprocess.Popen[bytes] | None = None
        self.drain_timeout = DEFAULT_DRAIN_TIMEOUT
        if inherited_socket is None:
            super().__init__(server_address, AuthRouterHandler)
            self.socket.setblocking(False)
            return
        # Serve on a listening socket handed over by the previous router process (zero-downtime
        # upgrade): it is already bound and listening, so skip bind/listen entirely.
        super().__init__(inherited_socket.getsockname()[:2], AuthRouterHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = inherited_socket
        self.socket.setblocking(False)
        host, port = inherited_socket.getsockname()[:2]
        self.server_address = (host, port)
        self.server_name = str(host)
        self.server_port = int(port)

    def get_request(self):
        # A shared listener can become readable in both selectors during handover.
        # The losing accept must return to serve_forever so shutdown can drain it.
        # TCPServer catches BlockingIOError. Only accepted streams should block.
        client, address = self.socket.accept()
        client.setblocking(True)
        return client, address

    def server_bind(self) -> None:
        """Bind loopback socket directly without blocking on reverse DNS (socket.getfqdn)."""
        _harden_listen_socket(self.socket)
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Log one line instead of a traceback; client disconnects are routine and silent."""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout)):
            return
        self.state._log("HANDLER_ERROR", err=type(exc).__name__ if exc else "unknown")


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
            self._send_json(200, st.health())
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
            unpin = bool(body.get("unpin"))
            pool_raw = _opt_account_list(body.get("pool_accounts"))
            sw_threshold = _opt_threshold(body.get("switch_threshold"))
            sw_policy = _opt_policy(body.get("policy"))
            if not to_acct and not unpin and pool_raw is None and sw_threshold is None and sw_policy is None:
                self._send_json(400, {"error": "to_account, unpin, or pool/threshold/policy update required"})
                return
            try:
                reg = st.get_registry_cached()
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
                return
            amap = account_map(reg)
            sess_raw = body.get("session_id")
            slot_raw = body.get("slot")
            if to_acct == "auto":
                cand = st.pick_best_account(
                    exclude=set(),
                    pool=pool_raw,
                    policy=sw_policy,
                    threshold=sw_threshold,
                    model=str(body.get("model") or "") or None,
                )
                if cand is None:
                    self._send_json(409, {"error": "No eligible account available for auto switch"})
                    return
                to_acct = cand[0]
                if not body.get("reason"):
                    body["reason"] = f"auto-switch({cand[2]})"
            if to_acct:
                if to_acct not in amap:
                    self._send_json(400, {"error": f"Unknown account '{to_acct}'"})
                    return
                if pool_raw and to_acct not in pool_raw:
                    self._send_json(400, {"error": "Target excluded by pool"})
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

            if unpin:
                with st.lock:
                    if sess_raw:
                        resolved = st._resolve_session_query(str(sess_raw))
                        st.manual.discard(resolved)
                    if slot_raw and str(slot_raw) in st.slots:
                        st.slots[str(slot_raw)]["manual"] = False
                    if body.get("all"):
                        st.manual.clear()
                        for entry in st.slots.values():
                            entry["manual"] = False
                    st._persist_routes()
                if not to_acct and pool_raw is None and sw_threshold is None and sw_policy is None:
                    self._send_json(200, {"ok": True, "unpinned": True, "switched": []})
                    return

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
            for sw in switched:
                if to_acct and sw.get("from_account") != sw.get("to_account"):
                    st.queue_db_op(
                        "switch",
                        {
                            "from_account": sw.get("from_account"),
                            "to_account": sw.get("to_account"),
                            "session": sw.get("session_id") or None,
                            "slot": sw.get("slot") or None,
                            "trigger": "manual" if str(body.get("reason") or "manual") == "manual" else "auto",
                            "reason": str(body.get("reason") or "manual")[:160],
                            "policy": sw_policy or st.policy,
                            "machine": st.machine_id,
                        },
                    )
            self._send_json(
                200,
                {"ok": bool(switched), "to_account": to_acct, "switched": switched, "confirmed_serving": False},
            )
            return

        if self.command == "POST" and path == "/_hub/config":
            changes: dict[str, Any] = {}
            new_thresh = _opt_threshold(body.get("switch_threshold"))
            new_pol = _opt_policy(body.get("policy"))
            new_notify: str | None = None
            if "notify" in body:
                new_notify = str(body.get("notify") or "").strip().lower()
                if new_notify not in VALID_NOTIFY_LEVELS:
                    raise BadRequest(f"notify must be one of: {', '.join(VALID_NOTIFY_LEVELS)}")
            if "auto_failover" in body:
                st.auto_failover = bool(body["auto_failover"])
                changes["auto_failover"] = st.auto_failover
            if "dynamic_margin" in body:
                st.dynamic_margin = bool(body["dynamic_margin"])
                changes["dynamic_margin"] = st.dynamic_margin
            if new_thresh is not None:
                st.switch_threshold = new_thresh
                changes["switch_threshold"] = new_thresh
            if new_pol is not None:
                st.policy = new_pol
                changes["policy"] = new_pol
            if new_notify is not None:
                st.notify_level = new_notify
                changes["notify"] = new_notify
            # Persist only what changed: never bake per-invocation env overrides into the file.
            update_router_config_file(st.home, **changes)
            st._persist_state()
            st._log(
                "CONFIG",
                auto_failover=st.auto_failover,
                threshold=st.switch_threshold,
                dynamic_margin=st.dynamic_margin,
                policy=st.policy,
                notify=st.notify_level,
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "auto_failover": st.auto_failover,
                    "switch_threshold": st.switch_threshold,
                    "dynamic_margin": st.dynamic_margin,
                    "policy": st.policy,
                    "notify": st.notify_level,
                },
            )
            return

        if self.command == "POST" and path == "/_hub/shutdown":
            raw_drain = body.get("drain_timeout", DEFAULT_DRAIN_TIMEOUT)
            if isinstance(raw_drain, bool):
                raise BadRequest("drain_timeout must be a number of seconds")
            try:
                drain_s = max(0.0, min(3600.0, float(raw_drain)))
            except (TypeError, ValueError) as exc:
                raise BadRequest("drain_timeout must be a number of seconds") from exc
            self.server.drain_timeout = drain_s
            self._send_json(
                200,
                {"ok": True, "shutting_down": True, "inflight": st.inflight, "drain_timeout": drain_s},
            )
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if self.command == "POST" and path == "/_hub/handover":
            ok, result = _perform_handover(self.server, body)
            if not ok:
                self._send_json(409, result)
                return
            # This is a handler thread. Keep the process alive through the reply
            # but stop the old accept loop before acknowledging the successor.
            st.begin_request()
            try:
                self.server.drain_timeout = HANDOVER_DRAIN_TIMEOUT
                self.server.shutdown()
                self._send_json(200, result)
            finally:
                st.end_request()
            return

        self._send_json(404, {"error": "not found"})

    def _handle_proxy(self) -> None:
        st = self.server.state
        st.check_sleep_wake()
        st.begin_request()
        self._start = time.monotonic()
        self._first = None
        self._delivered = 0
        self._writing = False
        self._trace = {}
        self._sse_tap: _SSEUsageTap | None = None
        try:
            self._proxy()
        finally:
            if self._trace:
                elapsed = (time.monotonic() - self._start) * 1000.0
                tap = self._sse_tap
                tok_s: float | None = None
                if tap is not None and tap.output_tokens and elapsed > 50.0:
                    gen_s = max(0.05, (elapsed - (self._first or 0.0)) / 1000.0)
                    tok_s = round(tap.output_tokens / gen_s, 1)
                ev_payload = dict(
                    self._trace,
                    total_ms=elapsed,
                    first_ms=self._first,
                    delivered=self._delivered,
                    machine=st.machine_id,
                    output_tok_s=tok_s,
                )
                with contextlib.suppress(Exception):
                    from claude_hub.ledger import database, event, record_message

                    with database(st.home, write=True) as db:
                        event(db, **ev_payload)
                        if tap is not None and tap.message_id and (
                            tap.input_tokens is not None or tap.output_tokens is not None
                        ):
                            record_message(
                                db,
                                message_id=tap.message_id,
                                account=self._trace.get("account"),
                                model=tap.model or self._trace.get("model"),
                                session=self._trace.get("session"),
                                project=self._trace.get("project"),
                                input_tokens=tap.input_tokens,
                                output_tokens=tap.output_tokens,
                                cache_creation_tokens=tap.cache_creation_tokens,
                                cache_read_tokens=tap.cache_read_tokens,
                                cache_5m_tokens=tap.cache_5m_tokens,
                                cache_1h_tokens=tap.cache_1h_tokens,
                                thinking_tokens=tap.thinking_tokens,
                                machine=st.machine_id,
                                source="router-sse",
                            )
            st.end_request()

    def _forward_headers(self, upstream_parsed: urllib.parse.ParseResult, body: bytes) -> dict[str, str]:
        merged: dict[str, tuple[str, list[str]]] = {}
        for k, v in self.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_REQ_HEADERS or kl == "content-length":
                continue
            if kl in merged:
                merged[kl][1].append(v)  # repeated header (e.g. anthropic-beta): keep every value
            else:
                merged[kl] = (k, [v])
        out = {name: ", ".join(vals) for name, vals in merged.values()}
        for k in list(out):
            if k.lower() == "accept-encoding":
                out[k] = _supported_accept_encoding(out[k])
                break
        host_hdr = upstream_parsed.hostname or "api.anthropic.com"
        if upstream_parsed.port and upstream_parsed.port not in (80, 443):
            host_hdr = f"{host_hdr}:{upstream_parsed.port}"
        out["Host"] = host_hdr
        if body:
            out["Content-Length"] = str(len(body))
        elif self.command in ("POST", "PUT", "PATCH"):
            out["Content-Length"] = "0"
        return out

    def _connect_fresh_with_backoff(
        self,
        pool: UpstreamPool,
        key: tuple[str, str, int],
    ) -> http.client.HTTPConnection:
        """Establish a fresh TCP/TLS connection with exponential backoff + jitter (zero bytes sent)."""
        last_exc: BaseException | None = None
        for attempt in range(MAX_CONNECT_RETRIES + 1):
            conn = pool.new_connection(key)
            try:
                conn.connect()
                return conn
            except _PRE_SEND_CONNECT_ERRORS as exc:
                _close_quietly(conn)
                last_exc = exc
                if attempt >= MAX_CONNECT_RETRIES:
                    break
                # Localhost connection-refused in tests/dead loopback fails fast; remote retries backoff
                if key[1] in ("127.0.0.1", "localhost") and isinstance(exc, ConnectionRefusedError):
                    break
                delay = CONNECT_BACKOFF_BASE * (2**attempt) + random.uniform(0.0, 0.15)
                time.sleep(delay)
        assert last_exc is not None
        raise last_exc

    def _send_upstream(
        self,
        key: tuple[str, str, int],
        path: str,
        body: bytes,
        headers: dict[str, str],
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Send one request upstream safely.

        - Fresh connection establishment (``conn.connect()``) retries transient DNS/TLS/network
          glitches with exponential backoff + jitter because zero bytes have been written.
        - Reused keep-alive connections NEVER replay ``POST``/``PUT``/``PATCH`` if dropped after
          request transmission (upstream may already have accepted the request).
        """
        pool = self.server.state.pool
        conn, reused = pool.acquire(key)
        if not reused:
            _close_quietly(conn)
            conn = self._connect_fresh_with_backoff(pool, key)
        try:
            conn.request(self.command, path, body=body if body else None, headers=headers)
            return conn, conn.getresponse()
        except _STALE_CONN_ERRORS:
            _close_quietly(conn)
            if not reused or self.command not in ("GET", "HEAD"):
                raise
        conn = self._connect_fresh_with_backoff(pool, key)
        try:
            conn.request(self.command, path, body=body if body else None, headers=headers)
            return conn, conn.getresponse()
        except BaseException:
            _close_quietly(conn)
            raise

    def _send_buffered(self, resp: http.client.HTTPResponse, resp_hdrs: list[tuple[str, str]], raw: bytes) -> None:
        self.send_response(resp.status, resp.reason)
        for k, v in resp_hdrs:
            kl = k.lower()
            if kl in HOP_BY_HOP_RESP_HEADERS or kl in ("transfer-encoding", "content-length"):
                continue
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        if raw:
            self.wfile.write(raw)
            self.wfile.flush()

    def _stream_response(
        self,
        resp: http.client.HTTPResponse,
        resp_hdrs: list[tuple[str, str]],
        *,
        tap: _SSEUsageTap | None = None,
    ) -> None:
        """Relay status, headers and body to Claude Code as it arrives (zero-buffering SSE)."""
        self.send_response(resp.status, resp.reason)
        is_chunked = bool(getattr(resp, "chunked", False))
        ctype = ""
        cenc = ""
        for k, v in resp_hdrs:
            kl = k.lower()
            if kl == "content-type":
                ctype = v.lower()
            elif kl == "content-encoding":
                cenc = v.lower()
            if kl in HOP_BY_HOP_RESP_HEADERS:
                continue
            if kl == "transfer-encoding":
                if "chunked" in v.lower():
                    is_chunked = True
                continue
            self.send_header(k, v)
        if is_chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()

        decomp = _make_stream_decompressor(cenc) if tap is not None else None
        tap_sse = tap is not None and "event-stream" in ctype and decomp is not None
        tap_json = tap is not None and "application/json" in ctype
        json_buf: list[bytes] = []
        json_len = 0

        # The downstream must see an abrupt close if upstream framing is incomplete.
        while True:
            chunk = resp.read1(65536)
            if not chunk:
                if resp.length and self.command != "HEAD":
                    raise http.client.IncompleteRead(b"", resp.length)
                break
            self._writing = True
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk) if is_chunked else chunk)
            self.wfile.flush()
            self._delivered += len(chunk)
            if self._first is None:
                self._first = (time.monotonic() - self._start) * 1000.0
            self._writing = False
            if tap_sse and tap is not None and decomp is not None:
                with contextlib.suppress(Exception):
                    plain = decomp(chunk)
                    if plain:
                        tap.feed_chunk(plain)
            elif tap_json and json_len < 2_097_152:
                json_buf.append(chunk)
                json_len += len(chunk)
        if is_chunked:
            self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        if tap_json and tap is not None and json_buf:
            with contextlib.suppress(Exception):
                raw_json = decompress_http_body(b"".join(json_buf), cenc)
                tap.feed_json_body(raw_json)

    def _proxy(self) -> None:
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

        initial_account = parts[2].strip().lower()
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
        request_class = (self.headers.get("X-Claude-Code-Request-Class") or "").strip() or None
        prompt_id = (self.headers.get("X-Claude-Code-Prompt-Id") or "").strip() or None
        agent_id = (self.headers.get("X-Claude-Code-Agent-Id") or "").strip() or None
        compacted = bool(self.headers.get("X-Claude-Code-Context-Compacted"))

        target_account = st.resolve_route(slot_id, initial_account, session_id=session_id)
        slot_pool, slot_threshold, slot_policy = st.get_slot_routing_opts(slot_id)

        in_auth = self.headers.get("Authorization") or ""
        in_auth_is_bearer = in_auth.lower().startswith("bearer ")
        spends_quota = self.command == "POST" and _is_quota_path(upstream_path, base_prefix)

        with st.lock:
            slot = st.slots.get(slot_id, {})
            manual = session_id in st.manual or slot.get("manual")
            if compacted and session_id:
                st._session_cache_warm.pop(session_id, None)
            warm_rec = st._session_cache_warm.get(session_id) if session_id else None
            cache_warm = bool(warm_rec and warm_rec[0] == target_account and (time.time() - warm_rec[1]) < 300.0)

        failover_ok = st.auto_failover and spends_quota and in_auth_is_bearer and not manual
        req_model: str | None = None
        if spends_quota:
            with contextlib.suppress(ValueError, AttributeError, RecursionError):
                req_model = sanitize_model_id(json.loads(body).get("model"))
            self._trace = dict(
                outcome="network",
                account=None,
                model=req_model,
                session=session_id or None,
                project=slot.get("cwd") or None,
                acceptance="not sent",
                attempts=0,
                request_class=request_class,
                prompt_id=prompt_id,
                agent_id=agent_id,
                thinking_continuity="verbatim",
            )
            if req_model:
                with st.lock:
                    if slot_id in st.slots:
                        st.slots[slot_id]["last_model"] = req_model

        base_headers = self._forward_headers(upstream_parsed, body)
        key = st.pool.key_for(upstream_parsed)

        current_account = target_account
        fam = model_family(req_model)

        # Pre-flight proactive switch: before spending quota, move off an account that already
        # crossed its threshold, is model-ineligible (e.g. Fable on Pro), or has an open circuit.
        if failover_ok:
            try:
                needs_sw, sw_why = account_needs_proactive_switch(
                    st.get_account_usage(current_account), threshold=slot_threshold
                )
                if not needs_sw and fam:
                    with st.lock:
                        mc = st._model_caps.get((current_account, fam))
                    if mc and mc.get("state") in ("plan_ineligible", "model_unavailable"):
                        needs_sw, sw_why = True, f"{fam}-ineligible"
                    elif mc and mc.get("state") == "quota_exhausted" and (
                        not mc.get("resets_at") or mc["resets_at"] > time.time()
                    ):
                        needs_sw, sw_why = True, f"{fam}-quota-exhausted"
                if not needs_sw:
                    c_st, c_until, _ = st.circuits.get(current_account)
                    if c_st == "OPEN" and (c_until is None or c_until > time.time()):
                        needs_sw, sw_why = True, "circuit-open"
                if needs_sw:
                    cand = st.pick_best_account(
                        exclude={current_account},
                        pool=slot_pool,
                        policy=slot_policy,
                        threshold=slot_threshold,
                        proactive=True,
                        model=req_model,
                        current_account=current_account,
                        cache_warm=cache_warm,
                    )
                    if cand is not None:
                        next_acct, _tok, why_picked = cand
                        applied = st.record_switch(
                            to_account=next_acct,
                            session_id=session_id or None,
                            slot_id=slot_id,
                            reason=f"proactive-preflight({sw_why})",
                            expected_from=current_account,
                        )
                        if applied:
                            st._log(
                                "PREFLIGHT_SWITCH",
                                slot=slot_id,
                                sid=session_id[:8],
                                trigger=sw_why,
                                from_acct=current_account,
                                to_acct=next_acct,
                                model=req_model,
                                reason=why_picked,
                            )
                            st.queue_db_op(
                                "switch",
                                {
                                    "from_account": current_account,
                                    "to_account": next_acct,
                                    "session": session_id or None,
                                    "slot": slot_id,
                                    "model": req_model,
                                    "trigger": "proactive-preflight",
                                    "reason": f"{sw_why}: {why_picked}",
                                    "policy": slot_policy,
                                    "machine": st.machine_id,
                                },
                            )
                            st.notify_switch(current_account, next_acct, f"pre-flight: {sw_why}")
                        current_account = st.peek_route(slot_id, initial_account, session_id)
            except Exception as exc:  # scheduling is best-effort; never fail the request over it
                st._log("PREFLIGHT_ERROR", slot=slot_id, err=type(exc).__name__)

        tried: set[str] = set()
        headers_sent = False
        failover_t0: float | None = None
        while True:
            tried.add(current_account)
            fwd_headers = dict(base_headers)
            send_body = body
            continuity_mode = "verbatim"

            if in_auth_is_bearer and current_account != initial_account:
                tok = st.get_account_token_cached(current_account)
                if tok:
                    fwd_headers = {
                        k: v for k, v in fwd_headers.items() if k.lower() not in ("authorization", "x-api-key")
                    }
                    fwd_headers["Authorization"] = f"Bearer {tok}"
                else:
                    self._send_json(409, {"error": "Target credential unavailable. Check profile and resume."})
                    return
                # Apply cached thinking-signature mode if this (session, account) previously needed fallback
                if spends_quota and session_id:
                    with st.lock:
                        cached_mode = st._thinking_fallback_cache.get((session_id, current_account))
                    if cached_mode == "api_drop_block":
                        res_mod = _apply_thinking_binding_drop(send_body, fwd_headers)
                        if res_mod:
                            send_body, fwd_headers = res_mod
                            continuity_mode = "api_drop_block"
                    elif cached_mode == "stripped_foreign_thinking":
                        res_mod = _strip_foreign_thinking_blocks(send_body, fwd_headers)
                        if res_mod:
                            send_body, fwd_headers = res_mod
                            continuity_mode = "stripped_foreign_thinking"
            elif current_account != initial_account:
                self._send_json(409, {"error": "Cannot verify the switched credential."})
                return

            conn: http.client.HTTPConnection | None = None
            reusable = False
            st.begin_account_request(current_account)
            try:
                if spends_quota:
                    self._trace.update(
                        account=current_account,
                        attempts=len(tried),
                        acceptance="unknown",
                        thinking_continuity=continuity_mode,
                    )
                conn, resp = self._send_upstream(key, upstream_path, send_body, fwd_headers)
                resp_hdrs = resp.getheaders()
                hdr_dict = dict(resp_hdrs)

                # Cross-account thinking-signature fallback chain (ONLY on 400 signature mismatch!)
                if (
                    spends_quota
                    and resp.status == 400
                    and current_account != initial_account
                    and continuity_mode == "verbatim"
                ):
                    err_body_400 = resp.read()
                    reusable_400 = not resp.will_close
                    if reusable_400:
                        st.pool.release(key, conn)
                    else:
                        _close_quietly(conn)
                    conn = None
                    err_text_400 = _decode_for_inspection(err_body_400, hdr_dict)
                    if _is_thinking_signature_error(err_text_400):
                        # Step 1: Official Anthropic thinking-binding-controls drop_block
                        recovered = False
                        for fb_name, fb_fn in (
                            ("api_drop_block", _apply_thinking_binding_drop),
                            ("stripped_foreign_thinking", _strip_foreign_thinking_blocks),
                        ):
                            mod = fb_fn(body, fwd_headers)
                            if not mod:
                                continue
                            fb_body, fb_hdrs = mod
                            conn, resp = self._send_upstream(key, upstream_path, fb_body, fb_hdrs)
                            resp_hdrs = resp.getheaders()
                            hdr_dict = dict(resp_hdrs)
                            if 200 <= resp.status < 300:
                                continuity_mode = fb_name
                                self._trace["thinking_continuity"] = fb_name
                                if session_id:
                                    with st.lock:
                                        st._thinking_fallback_cache[(session_id, current_account)] = fb_name
                                st._log(
                                    "THINKING_FALLBACK",
                                    slot=slot_id,
                                    sid=session_id[:8],
                                    acct=current_account,
                                    mode=fb_name,
                                )
                                recovered = True
                                break
                            fb_err_body = resp.read()
                            if not resp.will_close:
                                st.pool.release(key, conn)
                            else:
                                _close_quietly(conn)
                            conn = None
                            fb_err_txt = _decode_for_inspection(fb_err_body, hdr_dict)
                            if resp.status != 400 or not _is_thinking_signature_error(fb_err_txt):
                                err_body_400 = fb_err_body
                                break
                        if not recovered:
                            headers_sent = True
                            self._trace.update(acceptance="rejected", outcome="http error", reason="HTTP 400")
                            self._send_buffered(resp, resp_hdrs, err_body_400)
                            return
                    else:
                        headers_sent = True
                        self._trace.update(acceptance="rejected", outcome="http error", reason="HTTP 400")
                        self._send_buffered(resp, resp_hdrs, err_body_400)
                        return

                if spends_quota:
                    accepted = (
                        "accepted"
                        if 200 <= resp.status < 300
                        else "rejected"
                        if resp.status in (401, 403, 404, 429)
                        else "unknown"
                    )
                    outcome = {
                        529: "overload",
                        503: "overload",
                        401: "auth",
                        429: "throttled",
                    }.get(resp.status, "response" if accepted == "accepted" else "http error")
                    self._trace.update(acceptance=accepted, outcome=outcome, reason=f"HTTP {resp.status}")

                # Handle quota, auth, and model-specific rejections (pre-header failover!)
                if spends_quota and resp.status in (429, 401, 403, 404):
                    err_body = resp.read()
                    reusable = not resp.will_close
                    err_text = _decode_for_inspection(err_body, hdr_dict)
                    verdict = classify_upstream_failure(resp.status, hdr_dict, err_text, model=req_model)
                    st.update_usage_from_response(current_account, resp.status, hdr_dict, err_text, model=req_model)
                    swapped_token = current_account != initial_account
                    self._trace["outcome"] = (
                        "expired" if verdict == "auth" and "expired" in err_text.lower() else verdict
                    )
                    if verdict in ("revoked", "auth") and swapped_token:
                        st.circuits.record_failure(current_account, weight=2)
                    wants_failover = failover_ok and (
                        verdict in ("model_ineligible", "model_quota")
                        or (
                            not resp.getheader("Retry-After")
                            and (verdict in ("quota", "revoked") or (verdict == "auth" and swapped_token))
                        )
                    )
                    cand = None
                    if wants_failover:
                        cand = st.pick_best_account(
                            exclude=tried,
                            pool=slot_pool,
                            policy=slot_policy,
                            threshold=slot_threshold,
                            model=req_model,
                            current_account=current_account,
                        )
                    if wants_failover and verdict == "auth" and swapped_token:
                        st.forget_login_token(current_account)
                    if cand is not None:
                        next_acct, _tok, why_picked = cand
                        if failover_t0 is None:
                            failover_t0 = time.monotonic()
                        st.total_failovers += 1
                        st._log(
                            "FAILOVER",
                            slot=slot_id,
                            sid=session_id[:8],
                            http=resp.status,
                            kind=verdict,
                            model=req_model,
                            from_acct=current_account,
                            to_acct=next_acct,
                            reason=why_picked,
                        )
                        if verdict in ("quota", "revoked", "model_ineligible", "model_quota"):
                            st.notify_failover(current_account, next_acct, verdict)
                        current_account = next_acct
                        continue
                    if verdict in ("quota", "revoked", "model_ineligible", "model_quota") and wants_failover:
                        st.notify_exhausted(current_account, verdict, tried)
                    headers_sent = True
                    self._send_buffered(resp, resp_hdrs, err_body)
                    return

                if resp.status >= 500:
                    st.circuits.record_failure(current_account, weight=1)
                elif 200 <= resp.status < 300:
                    st.circuits.record_success(current_account)
                    if session_id and spends_quota:
                        with st.lock:
                            st._session_cache_warm[session_id] = (current_account, time.time())

                # A failover retry succeeded: pin the session/slot to the healthy account.
                if current_account != target_account and 200 <= resp.status < 300 and len(tried) > 1:
                    rec_ms = round((time.monotonic() - failover_t0) * 1000.0, 1) if failover_t0 else None
                    st.record_switch(
                        to_account=current_account,
                        session_id=session_id or None,
                        slot_id=slot_id,
                        reason="auto-failover",
                        expected_from=target_account,
                    )
                    st.queue_db_op(
                        "switch",
                        {
                            "from_account": target_account,
                            "to_account": current_account,
                            "session": session_id or None,
                            "slot": slot_id,
                            "model": req_model,
                            "trigger": "reactive-failover",
                            "reason": f"failover after {len(tried) - 1} rejection(s)",
                            "policy": slot_policy,
                            "recovery_ms": rec_ms,
                            "thinking_continuity": continuity_mode,
                            "machine": st.machine_id,
                        },
                    )

                parsed_usage = st.update_usage_from_response(
                    current_account, resp.status, hdr_dict, model=req_model
                )

                tap = _SSEUsageTap() if (spends_quota and 200 <= resp.status < 300) else None
                self._sse_tap = tap
                headers_sent = True
                self._stream_response(resp, resp_hdrs, tap=tap)
                reusable = not resp.will_close and resp.isclosed()

                # Post-response proactive switch: if this turn pushed the account past its
                # threshold, move the session now so its NEXT turn starts on a healthy account.
                if failover_ok and parsed_usage is not None and 200 <= resp.status < 300:
                    needs_sw, sw_why = account_needs_proactive_switch(parsed_usage, threshold=slot_threshold)
                    if not needs_sw and fam and parsed_usage.model_windows:
                        mw = parsed_usage.model_windows.get(f"seven_day_{fam}")
                        if isinstance(mw, dict) and mw.get("pct") is not None and float(mw["pct"]) >= slot_threshold:
                            needs_sw, sw_why = True, f"7d_{fam}={int(round(float(mw['pct'])))}%>={int(round(slot_threshold))}%"
                    if needs_sw:
                        cand = st.pick_best_account(
                            exclude={current_account},
                            pool=slot_pool,
                            policy=slot_policy,
                            threshold=slot_threshold,
                            proactive=True,
                            model=req_model,
                            current_account=current_account,
                            cache_warm=True,
                        )
                        if cand is not None:
                            next_acct, _tok, why_picked = cand
                            applied = st.record_switch(
                                to_account=next_acct,
                                session_id=session_id or None,
                                slot_id=slot_id,
                                reason=f"proactive({sw_why})",
                                expected_from=current_account,
                            )
                            if applied:
                                st._log(
                                    "PROACTIVE_SWITCH",
                                    slot=slot_id,
                                    sid=session_id[:8],
                                    trigger=sw_why,
                                    from_acct=current_account,
                                    to_acct=next_acct,
                                    model=req_model,
                                    reason=why_picked,
                                )
                                st.queue_db_op(
                                    "switch",
                                    {
                                        "from_account": current_account,
                                        "to_account": next_acct,
                                        "session": session_id or None,
                                        "slot": slot_id,
                                        "model": req_model,
                                        "trigger": "proactive-post",
                                        "reason": f"{sw_why}: {why_picked}",
                                        "policy": slot_policy,
                                        "machine": st.machine_id,
                                    },
                                )
                                st.notify_switch(current_account, next_acct, sw_why)
                return
            except Exception as exc:
                if spends_quota:
                    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)) and not headers_sent:
                        self._trace["acceptance"] = "not sent"
                        st.network_errors += 1
                    if headers_sent:
                        self._trace["outcome"] = "client disconnected" if self._writing else "partial stream"
                    self._trace["reason"] = type(exc).__name__ + ". Inspect before resuming"
                if headers_sent and isinstance(exc, _CLIENT_GONE_ERRORS):
                    # Claude Code went away (Esc/cancel) or the upstream stream was cut mid-body.
                    self.close_connection = True
                    return
                st._log("UPSTREAM_ERROR", slot=slot_id, acct=current_account, err=type(exc).__name__)
                if headers_sent:
                    # The response is already streaming: a second status line would corrupt it.
                    # Drop the connection so the client sees a clean transport error and retries.
                    self.close_connection = True
                    return
                with contextlib.suppress(OSError):
                    self._send_json(
                        502,
                        {
                            "type": "error",
                            "error": {
                                "type": "api_error",
                                "message": (
                                    f"claude-hub router: upstream {type(exc).__name__}. "
                                    "Acceptance unknown. Inspect session before resuming."
                                ),
                            },
                        },
                    )
                return
            finally:
                st.end_account_request(current_account)
                if conn is not None:
                    if reusable:
                        st.pool.release(key, conn)
                    else:
                        _close_quietly(conn)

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


def _router_process_matches(pid: int) -> bool:
    """Best-effort check that ``pid`` is a claude-hub router (guards against PID reuse)."""
    try:
        cmd = process_command(pid)
    except Exception:
        cmd = None
    if cmd is None:
        return IS_WINDOWS  # command lines are expensive/unavailable there: trust the endpoint
    return "claude_hub" in cmd and "router" in cmd


def get_router_status(home: pathlib.Path | None = None) -> dict[str, Any]:
    """Check whether the local auth router daemon is running and responsive.

    Extra keys: ``stale`` (the running router is a different version than this code, so it
    needs ``claude-router restart`` to pick up fixes) and ``unresponsive_pid`` (the endpoint's
    process is alive but does not answer health checks: hung, or the PID was recycled).
    """
    h = home or resolve_home()
    cfg = load_router_config(h)
    ep = _read_endpoint(h)
    unresponsive_pid: int | None = None
    if ep:
        pid, _port, _ = ep
        if pid_alive(pid):
            for attempt_timeout in (1.5, 3.0):
                try:
                    health = router_request(h, "GET", "/_hub/health", timeout=attempt_timeout)
                except Exception:
                    continue
                health["running"] = True
                ver = str(health.get("version") or "")
                health["stale"] = bool(ver) and ver != __version__
                health["features"] = list(health.get("features") or [])
                health["unresponsive_pid"] = None
                return health
            if _router_process_matches(pid):
                unresponsive_pid = pid
    return {
        "running": False,
        "pid": None,
        "port": cfg.get("port", DEFAULT_ROUTER_PORT),
        "auto_failover": bool(cfg.get("auto_failover", True)),
        "switch_threshold": float(cfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)),
        "policy": str(cfg.get("policy", DEFAULT_ROUTING_POLICY)),
        "notify": str(cfg.get("notify", "important")),
        "upstream": cfg.get("upstream", DEFAULT_API_BASE),
        "active_slots": 0,
        "total_requests": 0,
        "total_swaps": 0,
        "proactive_swaps": 0,
        "inflight": 0,
        "stale": False,
        "features": [],
        "unresponsive_pid": unresponsive_pid,
    }


def query_router_routes(home: pathlib.Path | None = None) -> dict[str, Any] | None:
    """Best-effort non-failing fetch of live router routes (returns None if router is stopped)."""
    try:
        return router_request(home, "GET", "/_hub/routes", timeout=1.0)
    except Exception:
        return None


def _spawn_router(h: pathlib.Path, cfg: dict[str, Any], port: int) -> subprocess.Popen[bytes]:
    cmd = [
        sys.executable,
        "-m",
        "claude_hub.router",
        "--home",
        str(h),
        "--port",
        str(port),
        "--upstream",
        str(cfg.get("upstream") or DEFAULT_API_BASE),
        "--threshold",
        str(cfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD)),
        "--policy",
        str(cfg.get("policy", DEFAULT_ROUTING_POLICY)),
        "--notify",
        str(cfg.get("notify", "important")),
        "--auto-failover" if cfg.get("auto_failover", True) else "--no-auto-failover",
        "--dynamic-margin" if cfg.get("dynamic_margin", True) else "--no-dynamic-margin",
    ]
    env = os.environ.copy()
    env["CLAUDE_HUB_HOME"] = str(h)
    lp = router_log_path(h)
    fd = os.open(lp, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as log_fh:
        secure_chmod(lp, 0o600)
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_fh,
            env=env,
            **detached_popen_kwargs(),
        )


def _start_router_locked(
    h: pathlib.Path,
    *,
    port: int | None = None,
    auto_failover: bool | None = None,
    switch_threshold: float | None = None,
    policy: str | None = None,
    upstream: str | None = None,
    wait_timeout: float = 8.0,
) -> dict[str, Any]:
    cur = get_router_status(h)
    if cur.get("running"):
        return cur

    cfg = load_router_config(h)  # effective settings, including per-invocation env overrides
    changes: dict[str, Any] = {}
    if port is not None:
        cfg["port"] = changes["port"] = int(port)
    if auto_failover is not None:
        cfg["auto_failover"] = changes["auto_failover"] = bool(auto_failover)
    if switch_threshold is not None:
        cfg["switch_threshold"] = changes["switch_threshold"] = clamp_threshold(switch_threshold)
    if policy is not None and policy in VALID_ROUTING_POLICIES:
        cfg["policy"] = changes["policy"] = policy
    if upstream is not None:
        cfg["upstream"] = changes["upstream"] = upstream
    raw_port = cfg.get("port")
    preferred = DEFAULT_ROUTER_PORT if raw_port is None else int(raw_port)
    chosen_port = pick_router_port(preferred)
    if port is not None or not os.environ.get("CLAUDE_HUB_ROUTER_PORT"):
        # Remember the port actually used so restarts come back where live sessions expect it.
        changes["port"] = chosen_port
    update_router_config_file(h, **changes)

    proc = _spawn_router(h, cfg, chosen_port)
    lp = router_log_path(h)
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        st = get_router_status(h)
        if st.get("running") and (IS_WINDOWS or st.get("pid") == proc.pid):
            # Embedded callers can outlive a detached router. Reap the child
            # explicitly rather than relying on the next unrelated Popen.
            threading.Thread(target=proc.wait, name="router-reaper", daemon=True).start()
            return st
        if proc.poll() is not None:
            raise RuntimeError(f"claude-hub router exited during startup (code {proc.returncode}). Check {lp}")
        time.sleep(0.08)
    raise RuntimeError(f"Timed out waiting for claude-hub router on 127.0.0.1:{chosen_port}. Check {lp}")


def start_router_daemon(
    home: pathlib.Path | None = None,
    *,
    port: int | None = None,
    auto_failover: bool | None = None,
    switch_threshold: float | None = None,
    policy: str | None = None,
    upstream: str | None = None,
    wait_timeout: float = 8.0,
) -> dict[str, Any]:
    """Start the detached loopback router daemon (idempotent & concurrency-safe)."""
    h = home or resolve_home()
    ensure_private_real_dir(router_dir(h))
    ensure_router_secret(h)
    with file_lock(router_lock_path(h), timeout=max(15.0, wait_timeout * 3)):
        return _start_router_locked(
            h,
            port=port,
            auto_failover=auto_failover,
            switch_threshold=switch_threshold,
            policy=policy,
            upstream=upstream,
            wait_timeout=wait_timeout,
        )


def ensure_router_running(home: pathlib.Path | None = None, *, upgrade_stale: bool = False) -> dict[str, Any]:
    """Make sure a router is serving; optionally hand a stale (older-version) router over.

    ``upgrade_stale`` only ever uses the zero-downtime handover, so it is safe to call while
    sessions are streaming; routers too old to support handover are left alone.
    """
    h = home or resolve_home()
    with contextlib.suppress(Exception):
        from claude_hub.cloud_sync import ensure_sync_daemon_running, is_cloud_sync_configured

        if is_cloud_sync_configured(h):
            ensure_sync_daemon_running(h, wait_s=0.3)
    st = get_router_status(h)
    if st.get("running"):
        if upgrade_stale and st.get("stale") and "handover" in (st.get("features") or []) and not IS_WINDOWS:
            with contextlib.suppress(Exception):
                return restart_router_daemon(h, handover_only=True)
        return st
    return start_router_daemon(h)


def _wait_port_released(port: int, timeout: float) -> bool:
    """Wait until nothing accepts connections on 127.0.0.1:``port``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                pass
        except OSError:
            return True
        time.sleep(0.05)
    return False


def stop_router_daemon(
    home: pathlib.Path | None = None,
    *,
    drain_timeout: float = DEFAULT_DRAIN_TIMEOUT,
    wait: bool = True,
) -> bool:
    """Stop the router gracefully (config, secret and routes are kept for a restart).

    The router closes its listener at once and lets in-flight streams finish for up to
    ``drain_timeout`` seconds. ``wait=False`` returns as soon as the port is released (the old
    process keeps draining in the background), which is what a restart wants.
    """
    h = home or resolve_home()
    ep = _read_endpoint(h)
    if not ep:
        return False
    pid, port, _ = ep
    was_running = pid_alive(pid)
    if was_running:
        acknowledged = False
        try:
            router_request(h, "POST", "/_hub/shutdown", {"drain_timeout": drain_timeout}, timeout=2.0)
            acknowledged = True
        except Exception:
            acknowledged = False
        if acknowledged:
            _wait_port_released(port, 5.0)
            if wait or IS_WINDOWS:
                # Windows cannot re-bind the port while the old process still owns connections.
                deadline = time.monotonic() + drain_timeout + 5.0
                while time.monotonic() < deadline and pid_alive(pid):
                    time.sleep(0.1)
        elif _router_process_matches(pid):
            with contextlib.suppress(OSError):
                terminate_process(pid)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and pid_alive(pid):
                time.sleep(0.08)
    cur = _read_endpoint(h)
    if cur is None or cur[0] == pid:
        router_endpoint_path(h).unlink(missing_ok=True)
        router_state_path(h).unlink(missing_ok=True)
    return was_running


def restart_router_daemon(
    home: pathlib.Path | None = None,
    *,
    port: int | None = None,
    auto_failover: bool | None = None,
    switch_threshold: float | None = None,
    policy: str | None = None,
    graceful: bool = True,
    handover_only: bool = False,
) -> dict[str, Any]:
    """Restart (or upgrade) the router without breaking live sessions.

    1. POSIX + a router that supports it: *handover*. The running router starts its successor
       on the very same listening socket, waits until it is serving, then stops accepting and
       finishes its in-flight streams. No connection is ever refused.
    2. Otherwise: graceful stop (listener closed, streams drain in the background) followed by a
       start on the same port. New connections are refused for a fraction of a second, which
       Claude Code retries transparently.
    """
    h = home or resolve_home()
    ensure_private_real_dir(router_dir(h))
    ensure_router_secret(h)
    with file_lock(router_lock_path(h), timeout=30.0):
        cur = get_router_status(h)
        if handover_only and cur.get("running") and not cur.get("stale"):
            return {**cur, "handover": False}  # a concurrent launch already upgraded it
        same_port =port is None or (cur.get("running") and int(port) == int(cur.get("port") or 0))
        if (
            cur.get("running")
            and graceful
            and same_port
            and not IS_WINDOWS
            and "handover" in (cur.get("features") or [])
        ):
            changes: dict[str, Any] = {}
            if auto_failover is not None:
                changes["auto_failover"] = bool(auto_failover)
            if switch_threshold is not None:
                changes["switch_threshold"] = clamp_threshold(switch_threshold)
            if policy is not None and policy in VALID_ROUTING_POLICIES:
                changes["policy"] = policy
            try:
                res = router_request(h, "POST", "/_hub/handover", {"python": sys.executable, **changes}, timeout=25.0)
                new_pid = int(res.get("pid") or 0)
                if changes:
                    update_router_config_file(h, **changes)
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    st = get_router_status(h)
                    if st.get("running") and int(st.get("pid") or 0) == new_pid:
                        st["handover"] = True
                        return st
                    time.sleep(0.1)
            except Exception:
                if handover_only:
                    raise
        if handover_only:
            raise RuntimeError("the running router does not support zero-downtime handover")
        if cur.get("running") or _read_endpoint(h):
            stop_router_daemon(
                h,
                drain_timeout=(HANDOVER_DRAIN_TIMEOUT if graceful else 0.0) if not IS_WINDOWS else 10.0,
                wait=False,
            )
        if port is None and cur.get("running"):
            port = int(cur.get("port") or 0) or None
        st = _start_router_locked(
            h,
            port=port,
            auto_failover=auto_failover,
            switch_threshold=switch_threshold,
            policy=policy,
        )
        st["handover"] = False
        return st


def _valid_python(path: str) -> bool:
    if not path or not os.path.isabs(path):
        return False
    base = os.path.basename(path).lower()
    return base.startswith("python") and os.path.isfile(path) and os.access(path, os.X_OK)


def _perform_handover(server: AuthRouterServer, body: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Start a successor router on our listening socket (POSIX fd inheritance)."""
    st = server.state
    if IS_WINDOWS:
        return False, {"error": "handover needs POSIX socket inheritance; use a regular restart"}
    prev = server.handover_child
    if prev is not None and prev.poll() is None:
        return False, {"error": "a handover is already in progress"}
    py = str(body.get("python") or "")
    if not _valid_python(py):
        py = sys.executable
    thresh = _opt_threshold(body.get("switch_threshold"))
    pol = _opt_policy(body.get("policy")) or st.policy
    af = st.auto_failover if body.get("auto_failover") is None else bool(body.get("auto_failover"))
    st.flush()  # the successor loads routes/usage from disk: make them current first
    fd = server.socket.fileno()
    cmd = [
        py,
        "-m",
        "claude_hub.router",
        "--home",
        str(st.home),
        "--port",
        str(st.port),
        "--upstream",
        st.upstream,
        "--threshold",
        str(st.switch_threshold if thresh is None else thresh),
        "--policy",
        pol,
        "--notify",
        st.notify_level,
        "--auto-failover" if af else "--no-auto-failover",
        "--dynamic-margin" if st.dynamic_margin else "--no-dynamic-margin",
        "--inherit-fd",
        str(fd),
    ]
    env = os.environ.copy()
    env["CLAUDE_HUB_HOME"] = str(st.home)
    lp = router_log_path(st.home)
    try:
        log_fd = os.open(lp, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(log_fd, "a", encoding="utf-8") as log_fh:
            child = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_fh,
                env=env,
                pass_fds=(fd,),
                **detached_popen_kwargs(),
            )
    except OSError as exc:
        return False, {"error": f"could not start successor router: {exc}"}
    server.handover_child = child
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if child.poll() is not None:
            return False, {"error": f"successor router exited during startup (code {child.returncode}); see router.log"}
        ep = _read_endpoint(st.home)
        if ep and ep[0] == child.pid:
            st.persist_enabled = False  # the successor owns routes.json/state.json from now on
            st._log("HANDOVER", to_pid=child.pid, inflight=st.inflight)
            return True, {"ok": True, "pid": child.pid, "port": st.port, "draining": st.inflight}
        time.sleep(0.05)
    with contextlib.suppress(OSError):
        child.terminate()
    return False, {"error": "successor router did not become ready in time"}


def _bind_server(port: int, state: RouterState) -> AuthRouterServer:
    """Bind the configured port, retrying briefly (a predecessor may still be releasing it)."""
    deadline = time.monotonic() + (BIND_RETRY_SECONDS if port else 0.0)
    while True:
        try:
            return AuthRouterServer(("127.0.0.1", port), state)
        except OSError:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
    fallback = pick_router_port(port + 1 if port else 0)
    state._log("PORT_FALLBACK", wanted=port, got=fallback)
    return AuthRouterServer(("127.0.0.1", fallback), state)


def _stderr_is_router_log(home: pathlib.Path) -> bool:
    try:
        a = os.fstat(2)
        b = os.stat(router_log_path(home))
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def serve_forever(
    home: pathlib.Path,
    *,
    port: int,
    upstream: str,
    auto_failover: bool,
    switch_threshold: float = DEFAULT_SWITCH_THRESHOLD,
    policy: str = DEFAULT_ROUTING_POLICY,
    notify_level: str = "important",
    dynamic_margin: bool = True,
    inherit_fd: int | None = None,
) -> int:
    global _STDERR_IS_ROUTER_LOG
    ensure_private_real_dir(router_dir(home))
    secret = ensure_router_secret(home)
    _STDERR_IS_ROUTER_LOG = _stderr_is_router_log(home)
    state = RouterState(
        home,
        port=port,
        secret=secret,
        upstream=upstream,
        auto_failover=auto_failover,
        switch_threshold=switch_threshold,
        policy=policy,
        notify_level=notify_level,
        dynamic_margin=dynamic_margin,
    )
    if inherit_fd is not None:
        server = AuthRouterServer(("127.0.0.1", port), state, inherited_socket=socket.socket(fileno=inherit_fd))
    else:
        server = _bind_server(port, state)
    state.port = int(server.server_address[1])
    state.start_background_flusher()
    state._persist_state()
    state._log(
        "START",
        pid=os.getpid(),
        version=__version__,
        port=state.port,
        auto_failover=auto_failover,
        threshold=state.switch_threshold,
        policy=state.policy,
        upstream=upstream,
        handover="yes" if inherit_fd is not None else None,
    )

    stop_requested = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        if stop_requested.is_set():
            os._exit(0)  # second signal: stop draining, exit now
        stop_requested.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT", "SIGBREAK", "SIGHUP"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                signal.signal(sig, _on_signal)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        # 1. Stop listening so a successor can take the port (or already owns the socket).
        server.server_close()
        # 2. Let in-flight streams finish (a response cut mid-turn costs the user a retry).
        drain = float(getattr(server, "drain_timeout", DEFAULT_DRAIN_TIMEOUT))
        if state.inflight:
            state._log("DRAIN", inflight=state.inflight, timeout=int(drain))
        drained = state.wait_idle(drain)
        successor = _read_endpoint(home)
        if successor and successor[0] != os.getpid():
            # A newer router already loaded routes.json and owns it now: never overwrite its file
            # with this process's older view (usage-cache writes are merged, so they still go).
            state.persist_enabled = False
        state.stop_background_flusher()
        state.pool.close_all()
        state._log("STOP", pid=os.getpid(), port=state.port, drained="yes" if drained else "timeout")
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
    p.add_argument("--notify", choices=list(VALID_NOTIFY_LEVELS), default="important")
    p.add_argument("--auto-failover", dest="auto_failover", action="store_true", default=True)
    p.add_argument("--no-auto-failover", dest="auto_failover", action="store_false")
    p.add_argument("--dynamic-margin", dest="dynamic_margin", action="store_true", default=True)
    p.add_argument("--no-dynamic-margin", dest="dynamic_margin", action="store_false")
    p.add_argument("--inherit-fd", type=int, default=None, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    home = pathlib.Path(args.home).expanduser().resolve() if args.home else resolve_home()
    return serve_forever(
        home,
        port=args.port,
        upstream=args.upstream,
        auto_failover=args.auto_failover,
        switch_threshold=args.threshold,
        policy=args.policy,
        notify_level=args.notify,
        dynamic_margin=args.dynamic_margin,
        inherit_fd=args.inherit_fd,
    )


if __name__ == "__main__":
    raise SystemExit(_main())
