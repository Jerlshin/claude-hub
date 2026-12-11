"""Live and local Claude Code usage & quota inspection across all accounts."""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from claude_hub.auth import token_fingerprint
from claude_hub.compat import IS_MACOS, create_ssl_context, win_long_path
from claude_hub.paths import atomic_write_text, locked, shared_dir

DEFAULT_API_BASE = "https://api.anthropic.com"
DEFAULT_USAGE_MODEL = "claude-haiku-4-5-20251001"
USAGE_CACHE_TTL_SECONDS = 5 * 60  # 5 minutes
STATUS_CACHE_TTL_SECONDS = 15 * 60  # 15 minutes for `claude-accounts` passive display
USAGE_HISTORY_MAX_POINTS = 48
USAGE_HISTORY_MIN_INTERVAL = 120.0  # 2 minutes unless utilization changed >= 1%
DEFAULT_SWITCH_THRESHOLD = 96.0  # Proactively switch before hitting 100% quota cap
DEFAULT_ROUTING_POLICY = "smart"  # smart (expiry-first + weekly-aware) | headroom | priority
VALID_ROUTING_POLICIES: tuple[str, ...] = ("smart", "headroom", "priority")
# Keep the historical client identifier the OAuth usage/headers probes were validated with;
# override with CLAUDE_HUB_USER_AGENT if Anthropic ever requires something different.
HTTP_USER_AGENT = os.environ.get("CLAUDE_HUB_USER_AGENT") or "claude-code/2.1.337"


def _opt_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class AccountUsage:
    account: str
    status: str  # OK | LIMITED | REVOKED | KEYCHAIN_MISSING | ERROR | TIMEOUT
    five_hour_pct: float | None = None
    five_hour_reset: float | None = None
    five_hour_status: str | None = None
    seven_day_pct: float | None = None
    seven_day_reset: float | None = None
    seven_day_status: str | None = None
    representative_claim: str | None = None  # five_hour | seven_day
    overage_status: str | None = None
    source: str = "messages-headers"  # oauth-usage | messages-headers | cli-probe | cache
    message: str = ""
    checked_at: float = 0.0
    token_fp: str = ""
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "status": self.status,
            "five_hour_pct": self.five_hour_pct,
            "five_hour_reset": self.five_hour_reset,
            "five_hour_status": self.five_hour_status,
            "seven_day_pct": self.seven_day_pct,
            "seven_day_reset": self.seven_day_reset,
            "seven_day_status": self.seven_day_status,
            "representative_claim": self.representative_claim,
            "overage_status": self.overage_status,
            "source": self.source,
            "message": self.message,
            "checked_at": self.checked_at,
            "token_fp": self.token_fp,
            "cached": self.cached,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, cached: bool = True) -> AccountUsage:
        return cls(
            account=str(data.get("account", "")),
            status=str(data.get("status", "ERROR")),
            five_hour_pct=_opt_float(data.get("five_hour_pct")),
            five_hour_reset=_opt_float(data.get("five_hour_reset")),
            five_hour_status=data.get("five_hour_status"),
            seven_day_pct=_opt_float(data.get("seven_day_pct")),
            seven_day_reset=_opt_float(data.get("seven_day_reset")),
            seven_day_status=data.get("seven_day_status"),
            representative_claim=data.get("representative_claim"),
            overage_status=data.get("overage_status"),
            source=str(data.get("source", "cache")),
            message=str(data.get("message", "")),
            checked_at=_opt_float(data.get("checked_at")) or 0.0,
            token_fp=str(data.get("token_fp", "")),
            cached=cached,
        )

    @property
    def active_reset(self) -> float | None:
        if self.representative_claim == "seven_day" or self.seven_day_status == "rejected":
            return self.seven_day_reset or self.five_hour_reset
        if self.representative_claim == "five_hour" or self.five_hour_status == "rejected":
            return self.five_hour_reset or self.seven_day_reset
        return self.five_hour_reset or self.seven_day_reset

    @property
    def peak_utilization(self) -> float:
        vals = [v for v in (self.five_hour_pct, self.seven_day_pct) if v is not None]
        return max(vals) if vals else 0.0


def usage_cache_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / ".usage-cache.json"


def usage_history_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / ".usage-history.json"


def load_usage_history(home: pathlib.Path | None = None) -> dict[str, list[dict[str, Any]]]:
    hp = usage_history_path(home)
    if not hp.is_file():
        return {}
    try:
        data = json.loads(hp.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, list)}
    except Exception:
        pass
    return {}


def record_usage_history(
    records: list[AccountUsage],
    *,
    home: pathlib.Path | None = None,
) -> None:
    """Append lightweight timestamped quota points (0600, zero secrets) for trend sparklines."""
    valid = [
        r
        for r in records
        if r.status in ("OK", "LIMITED") and (r.five_hour_pct is not None or r.seven_day_pct is not None)
    ]
    if not valid:
        return
    hp = usage_history_path(home)
    try:
        with locked(hp):
            _record_usage_history_locked(valid, home)
    except (OSError, TimeoutError):
        pass


def _record_usage_history_locked(valid: list[AccountUsage], home: pathlib.Path | None) -> None:
    hist = load_usage_history(home)
    changed = False
    for r in valid:
        pts = hist.setdefault(r.account, [])
        ts = float(r.checked_at or time.time())
        if pts:
            last = pts[-1]
            dt = ts - float(last.get("ts") or 0.0)
            same_5 = last.get("u5") == r.five_hour_pct
            same_7 = last.get("u7") == r.seven_day_pct
            if dt < USAGE_HISTORY_MIN_INTERVAL and same_5 and same_7:
                continue
        pts.append({"ts": round(ts, 1), "u5": r.five_hour_pct, "u7": r.seven_day_pct})
        if len(pts) > USAGE_HISTORY_MAX_POINTS:
            hist[r.account] = pts[-USAGE_HISTORY_MAX_POINTS:]
        changed = True
    if changed:
        with contextlib.suppress(OSError):
            atomic_write_text(usage_history_path(home), json.dumps(hist, indent=2) + "\n", mode=0o600)


def usage_trend_points(
    history: dict[str, list[dict[str, Any]]],
    account: str,
    *,
    window: str = "5h",
) -> tuple[list[float], str]:
    """Return ``(recent_pct_values, optional_rate_note)`` for an account's 5h or 7d history."""
    key = "u5" if window == "5h" else "u7"
    raw_pts = history.get(account) or []
    pts = [(float(p.get("ts") or 0.0), float(p[key])) for p in raw_pts if p.get(key) is not None]
    if len(pts) < 2:
        return [], ""
    vals = [v for _, v in pts[-12:]]
    # Compute short-term burn rate when we have at least 10 minutes of span within the last 3h
    t_end, v_end = pts[-1]
    rate_note = ""
    for t_start, v_start in reversed(pts[:-1]):
        dt_h = (t_end - t_start) / 3600.0
        if dt_h >= (10.0 / 60.0):
            if dt_h <= 4.0:
                dv = v_end - v_start
                if dv >= 2.0:
                    rate_note = f"+{int(round(dv / dt_h))}%/h"
                elif dv <= -5.0:
                    rate_note = "reset"
            break
    return vals, rate_note


def compute_fleet_summary(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
) -> dict[str, Any]:
    """Compute unified multi-account capacity metrics across 5h session & 7d weekly windows."""
    total_accounts = len(accounts)
    auth_accounts: list[tuple[str, AccountUsage]] = []
    ready_count = 0
    limited_count = 0
    needs_auth_count = 0

    u5_vals: list[float] = []
    u7_vals: list[float] = []
    usable_5h_sum = 0.0
    usable_7d_sum = 0.0
    effective_free_sum = 0.0
    breakdown: list[dict[str, Any]] = []

    for acc in accounts:
        name = acc["name"]
        u = usage_map.get(name)
        if not u:
            continue
        if u.status == "OK":
            ready_count += 1
            auth_accounts.append((name, u))
        elif u.status == "LIMITED":
            limited_count += 1
            auth_accounts.append((name, u))
        else:
            needs_auth_count += 1
            continue

        if u.five_hour_pct is not None:
            u5_vals.append(float(u.five_hour_pct))
        if u.seven_day_pct is not None:
            u7_vals.append(float(u.seven_day_pct))

        if u.status == "LIMITED":
            free_5h = 0.0
            free_7d = 0.0
            eff_free = 0.0
        else:
            free_5h = max(0.0, 100.0 - float(u.five_hour_pct or 0.0))
            free_7d = max(0.0, 100.0 - float(u.seven_day_pct or 0.0))
            eff_free = min(free_5h, free_7d)

        usable_5h_sum += free_5h
        usable_7d_sum += free_7d
        effective_free_sum += eff_free
        breakdown.append(
            {
                "account": name,
                "status": u.status,
                "five_hour_pct": u.five_hour_pct,
                "seven_day_pct": u.seven_day_pct,
                "effective_free_pct": round(eff_free, 1),
            }
        )

    n_auth = len(auth_accounts)
    denom = float(n_auth * 100) if n_auth else 100.0
    five_hour_avg = round(sum(u5_vals) / len(u5_vals), 1) if u5_vals else None
    seven_day_avg = round(sum(u7_vals) / len(u7_vals), 1) if u7_vals else None
    effective_free_pct = round((effective_free_sum / denom) * 100.0, 1) if n_auth else 0.0
    usable_5h_free_pct = round((usable_5h_sum / denom) * 100.0, 1) if n_auth else 0.0
    usable_7d_free_pct = round((usable_7d_sum / denom) * 100.0, 1) if n_auth else 0.0

    # Sort headroom split highest-free first for visual clarity
    breakdown.sort(key=lambda x: (-float(x["effective_free_pct"]), x["account"]))

    return {
        "total_accounts": total_accounts,
        "authenticated_accounts": n_auth,
        "ready_accounts": ready_count,
        "limited_accounts": limited_count,
        "needs_auth_accounts": needs_auth_count,
        "five_hour_avg_pct": five_hour_avg,
        "seven_day_avg_pct": seven_day_avg,
        "usable_5h_seats_free": round(usable_5h_sum / 100.0, 2),
        "usable_7d_seats_free": round(usable_7d_sum / 100.0, 2),
        "effective_seats_free": round(effective_free_sum / 100.0, 2),
        "total_seats": float(n_auth),
        "usable_5h_free_pct": usable_5h_free_pct,
        "usable_7d_free_pct": usable_7d_free_pct,
        "effective_free_pct": effective_free_pct,
        "headroom_breakdown": breakdown,
    }


def load_usage_cache(home: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    cp = usage_cache_path(home)
    if not cp.is_file():
        return {}
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_usage_cache(cache: dict[str, dict[str, Any]], home: pathlib.Path | None = None) -> None:
    atomic_write_text(usage_cache_path(home), json.dumps(cache, indent=2) + "\n", mode=0o600)


def update_usage_cache(
    updates: dict[str, dict[str, Any]] | None = None,
    *,
    remove: list[str] | None = None,
    home: pathlib.Path | None = None,
) -> None:
    """Atomically merge/remove usage-cache entries under a cross-process lock.

    Both the CLI and the background router write this file, so read-modify-write must be
    serialized or concurrent refreshes silently drop each other's accounts.
    """
    cp = usage_cache_path(home)
    with locked(cp):
        cache = load_usage_cache(home)
        for name in remove or []:
            cache.pop(name, None)
        cache.update(updates or {})
        save_usage_cache(cache, home)


def invalidate_usage_cache(account: str, home: pathlib.Path | None = None) -> None:
    if account in load_usage_cache(home):
        update_usage_cache(remove=[account], home=home)


def get_cached_usage(
    account: str,
    config_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
    ttl: float = STATUS_CACHE_TTL_SECONDS,
) -> AccountUsage | None:
    cache = load_usage_cache(home)
    entry = cache.get(account)
    if not isinstance(entry, dict):
        return None
    now = time.time()
    checked = float(entry.get("checked_at") or 0.0)
    if now - checked > ttl:
        return None
    cur_fp = token_fingerprint(config_dir)
    if entry.get("token_fp", "") != cur_fp:
        return None
    rec = AccountUsage.from_dict(entry, cached=True)
    # If the previously recorded reset timestamp has already passed, treat LIMITED cache as stale
    if rec.status == "LIMITED" and rec.active_reset and now >= rec.active_reset:
        return None
    return rec


def _parse_iso_epoch(val: str | None) -> float | None:
    if not val:
        return None
    try:
        s = val.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _parse_float(val: str | None) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def format_countdown(reset_epoch: float | None, *, now: float | None = None) -> str:
    """Format a reset Unix timestamp as a clean human countdown + local wall-clock time."""
    if not reset_epoch:
        return "·"
    cur = time.time() if now is None else now
    delta = int(reset_epoch - cur)
    dt = datetime.datetime.fromtimestamp(reset_epoch).astimezone()
    if delta <= 0:
        return "resetting now"
    mins = (delta + 30) // 60
    days, rem_m = divmod(mins, 1440)
    hours, rem_m = divmod(rem_m, 60)
    if days > 0:
        rel = f"{days}d {hours}h"
        when = dt.strftime("%b %d %H:%M")
        return f"{when} ({rel})"
    rel = (f"{hours}h {rem_m}m" if rem_m else f"{hours}h") if hours > 0 else f"{max(1, rem_m)}m"
    when = dt.strftime("%H:%M")
    return f"in {rel} ({when})"


def _extract_oauth_access_token(obj: Any) -> str | None:
    """Return a non-expired ``claudeAiOauth.accessToken`` from Claude Code's credential JSON."""
    if not isinstance(obj, dict):
        return None
    oauth = obj.get("claudeAiOauth") or {}
    if not isinstance(oauth, dict):
        return None
    tok = oauth.get("accessToken") or ""
    exp = oauth.get("expiresAt") or 0
    try:
        exp_f = float(exp)
    except (TypeError, ValueError):
        exp_f = 0.0
    if tok and (not exp_f or (exp_f / 1000.0 if exp_f > 1e12 else exp_f) > time.time()):
        return str(tok)
    return None


def _read_credentials_file_token(acc: dict[str, Any]) -> str | None:
    """Read Claude Code's plaintext ``.credentials.json`` login (Linux & Windows storage)."""
    cred = pathlib.Path(acc["config_dir"]) / ".credentials.json"
    if not cred.is_file():
        return None
    try:
        return _extract_oauth_access_token(json.loads(cred.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _read_macos_keychain_token(acc: dict[str, Any]) -> str | None:
    """Read Claude Code's stored interactive OAuth login token (never logged or returned to callers).

    Despite the historical name this is cross-platform: macOS Keychain first, then the
    ``.credentials.json`` file Claude Code uses on Linux and Windows.
    """
    if IS_MACOS:
        if not acc.get("export_config_dir", True):
            svc = "Claude Code-credentials"
        else:
            h8 = hashlib.sha256(str(acc["config_dir"]).encode("utf-8")).hexdigest()[:8]
            svc = f"Claude Code-credentials-{h8}"
        try:
            raw = subprocess.check_output(
                ["security", "find-generic-password", "-s", svc, "-w"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=5,
            ).strip()
            tok = _extract_oauth_access_token(json.loads(raw))
            if tok:
                return tok
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return _read_credentials_file_token(acc)


read_login_token = _read_macos_keychain_token


def _fetch_oauth_usage_endpoint(
    account: str,
    token: str,
    *,
    api_base: str,
    token_fp: str,
    timeout: int = 12,
) -> AccountUsage | None:
    """Query GET /api/oauth/usage (0 inference tokens; requires user:profile scope)."""
    req = urllib.request.Request(
        f"{api_base.rstrip('/')}/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": HTTP_USER_AGENT,
            "Accept": "application/json",
        },
    )
    now = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=create_ssl_context()) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return None  # Scope insufficient (1-year setup-token); fall back to /v1/messages headers
        if exc.code == 401:
            return AccountUsage(
                account=account,
                status="REVOKED",
                source="oauth-usage",
                message=f"OAuth token revoked — run `claude-hub token {account}`",
                checked_at=now,
                token_fp=token_fp,
            )
        return None
    except Exception:
        return None

    fh = body.get("five_hour") or {}
    sd = body.get("seven_day") or {}
    fh_pct = _parse_float(str(fh.get("utilization"))) if fh.get("utilization") is not None else None
    sd_pct = _parse_float(str(sd.get("utilization"))) if sd.get("utilization") is not None else None
    fh_reset = _parse_iso_epoch(fh.get("resets_at"))
    sd_reset = _parse_iso_epoch(sd.get("resets_at"))

    fh_stat = "rejected" if (fh_pct is not None and fh_pct >= 100.0) else "allowed"
    sd_stat = "rejected" if (sd_pct is not None and sd_pct >= 100.0) else "allowed"

    limited = fh_stat == "rejected" or sd_stat == "rejected"
    claim = "seven_day" if sd_stat == "rejected" else ("five_hour" if fh_stat == "rejected" else "five_hour")
    extra = body.get("extra_usage") or {}
    overage = "allowed" if extra.get("is_enabled") else "rejected"

    return AccountUsage(
        account=account,
        status="LIMITED" if limited else "OK",
        five_hour_pct=min(100.0, fh_pct) if fh_pct is not None else None,
        five_hour_reset=fh_reset,
        five_hour_status=fh_stat,
        seven_day_pct=min(100.0, sd_pct) if sd_pct is not None else None,
        seven_day_reset=sd_reset,
        seven_day_status=sd_stat,
        representative_claim=claim,
        overage_status=overage,
        source="oauth-usage",
        message="quota limit reached" if limited else "authenticated",
        checked_at=time.time(),
        token_fp=token_fp,
    )


def _parse_unified_headers(
    account: str,
    http_code: int,
    headers: dict[str, str],
    body_text: str,
    *,
    token_fp: str,
) -> AccountUsage:
    low_h = {k.lower(): v for k, v in headers.items()}
    now = time.time()

    if http_code == 401:
        low_b = body_text.lower()
        if "revoked" in low_b:
            return AccountUsage(
                account=account,
                status="REVOKED",
                source="messages-headers",
                message=f"OAuth token revoked — run `claude-hub token {account}`",
                checked_at=now,
                token_fp=token_fp,
            )
        return AccountUsage(
            account=account,
            status="ERROR",
            source="messages-headers",
            message="Authentication failed (HTTP 401)",
            checked_at=now,
            token_fp=token_fp,
        )

    fh_raw = _parse_float(low_h.get("anthropic-ratelimit-unified-5h-utilization"))
    sd_raw = _parse_float(low_h.get("anthropic-ratelimit-unified-7d-utilization"))
    fh_pct = round(min(100.0, fh_raw * 100.0), 1) if fh_raw is not None else None
    sd_pct = round(min(100.0, sd_raw * 100.0), 1) if sd_raw is not None else None
    fh_reset = _parse_float(low_h.get("anthropic-ratelimit-unified-5h-reset"))
    sd_reset = _parse_float(low_h.get("anthropic-ratelimit-unified-7d-reset"))
    fh_stat = low_h.get("anthropic-ratelimit-unified-5h-status")
    sd_stat = low_h.get("anthropic-ratelimit-unified-7d-status")
    overall = low_h.get("anthropic-ratelimit-unified-status")
    claim = low_h.get("anthropic-ratelimit-unified-representative-claim")
    overage = low_h.get("anthropic-ratelimit-unified-overage-status")

    if http_code == 429 or overall == "rejected" or fh_stat == "rejected" or sd_stat == "rejected":
        win = "7-day weekly limit" if (claim == "seven_day" or sd_stat == "rejected") else "5-hour session limit"
        return AccountUsage(
            account=account,
            status="LIMITED",
            five_hour_pct=fh_pct,
            five_hour_reset=fh_reset,
            five_hour_status=fh_stat,
            seven_day_pct=sd_pct,
            seven_day_reset=sd_reset,
            seven_day_status=sd_stat,
            representative_claim=claim,
            overage_status=overage,
            source="messages-headers",
            message=win,
            checked_at=now,
            token_fp=token_fp,
        )

    if 200 <= http_code < 300:
        return AccountUsage(
            account=account,
            status="OK",
            five_hour_pct=fh_pct,
            five_hour_reset=fh_reset,
            five_hour_status=fh_stat or "allowed",
            seven_day_pct=sd_pct,
            seven_day_reset=sd_reset,
            seven_day_status=sd_stat or "allowed",
            representative_claim=claim,
            overage_status=overage,
            source="messages-headers",
            message="authenticated",
            checked_at=now,
            token_fp=token_fp,
        )

    return AccountUsage(
        account=account,
        status="ERROR",
        five_hour_pct=fh_pct,
        five_hour_reset=fh_reset,
        seven_day_pct=sd_pct,
        seven_day_reset=sd_reset,
        source="messages-headers",
        message=f"HTTP {http_code}",
        checked_at=now,
        token_fp=token_fp,
    )


def fetch_account_usage(
    acc: dict[str, Any],
    *,
    api_base: str | None = None,
    model: str | None = None,
    zero_cost_first: bool = False,
    timeout: int = 12,
) -> AccountUsage:
    """Fetch live 5-hour & 7-day quota utilization for a single account."""
    name = acc["name"]
    cdir = pathlib.Path(acc["config_dir"])
    fp = token_fingerprint(cdir)
    base = api_base or os.environ.get("CLAUDE_HUB_API_BASE") or DEFAULT_API_BASE
    mdl = model or os.environ.get("CLAUDE_HUB_USAGE_MODEL") or DEFAULT_USAGE_MODEL
    now = time.time()

    tf = cdir / "oauth_token"
    try:
        file_token = tf.read_text(encoding="utf-8", errors="ignore").strip() if tf.is_file() else ""
    except OSError:
        file_token = ""

    # Optional zero-cost path: try the stored OAuth login's `/api/oauth/usage` first when there is
    # no 1yr token (or when explicitly requested).
    if zero_cost_first or not file_token:
        kc_tok = _read_macos_keychain_token(acc)
        if kc_tok:
            res = _fetch_oauth_usage_endpoint(name, kc_tok, api_base=base, token_fp=fp, timeout=timeout)
            if res is not None:
                return res
            if not file_token:
                # Usage endpoint unavailable (scope/network): fall back to header telemetry with the login token
                file_token = kc_tok
        if not file_token:
            return AccountUsage(
                account=name,
                status="KEYCHAIN_MISSING",
                source="oauth-usage",
                message=f"No active login — run `claude-hub token {name}` or `{acc['command']} auth login`",
                checked_at=now,
                token_fp=fp,
            )

    # Primary path for 1-year setup-tokens: tiny 1-token Haiku request returns exact unified headers
    # (and returns 429/401 with 0 inference tokens when limited or revoked).
    payload = json.dumps(
        {
            "model": mdl,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base.rstrip('/')}/v1/messages",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {file_token}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json",
            "User-Agent": HTTP_USER_AGENT,
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout, context=create_ssl_context()) as resp:
            hdrs = dict(resp.headers.items())
            body = resp.read().decode("utf-8", errors="replace")
            return _parse_unified_headers(name, resp.status, hdrs, body, token_fp=fp)
    except urllib.error.HTTPError as exc:
        hdrs = dict(exc.headers.items()) if exc.headers else {}
        try:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        except OSError:
            body = ""
        return _parse_unified_headers(name, exc.code, hdrs, body, token_fp=fp)
    except TimeoutError:
        return AccountUsage(
            account=name,
            status="TIMEOUT",
            source="messages-headers",
            message=f"API request timed out ({timeout}s)",
            checked_at=time.time(),
            token_fp=fp,
        )
    except Exception as exc:
        return AccountUsage(
            account=name,
            status="ERROR",
            source="messages-headers",
            message=str(exc)[:120],
            checked_at=time.time(),
            token_fp=fp,
        )


def fetch_all_usage(
    accounts: list[dict[str, Any]],
    *,
    home: pathlib.Path | None = None,
    use_cache: bool = False,
    zero_cost_first: bool = False,
    api_base: str | None = None,
    timeout: int = 12,
) -> tuple[dict[str, AccountUsage], float]:
    """Fetch usage across all accounts concurrently; returns (usage_by_name, elapsed_seconds)."""
    t0 = time.monotonic()
    results: dict[str, AccountUsage] = {}
    to_fetch: list[dict[str, Any]] = []

    for acc in accounts:
        if use_cache:
            cached = get_cached_usage(
                acc["name"],
                pathlib.Path(acc["config_dir"]),
                home=home,
                ttl=USAGE_CACHE_TTL_SECONDS,
            )
            if cached is not None:
                results[acc["name"]] = cached
                continue
        to_fetch.append(acc)

    if to_fetch:
        workers = min(8, len(to_fetch))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(
                    fetch_account_usage,
                    acc,
                    api_base=api_base,
                    zero_cost_first=zero_cost_first,
                    timeout=timeout,
                ): acc["name"]
                for acc in to_fetch
            }
            for fut in concurrent.futures.as_completed(futs):
                acc_name = futs[fut]
                try:
                    rec = fut.result()
                except Exception as exc:  # one broken profile must never abort the dashboard
                    rec = AccountUsage(
                        account=acc_name,
                        status="ERROR",
                        message=str(exc)[:120],
                        checked_at=time.time(),
                    )
                results[rec.account] = rec

        fetched_records = [results[a["name"]] for a in to_fetch if a["name"] in results]
        with contextlib.suppress(OSError, TimeoutError):
            update_usage_cache({r.account: r.to_dict() for r in fetched_records}, home=home)
        record_usage_history(fetched_records, home=home)

    return results, round(time.monotonic() - t0, 2)


def effective_window_state(
    u: AccountUsage | None,
    *,
    now: float | None = None,
) -> tuple[str, float, float, float | None, float]:
    """Compute effective current status & utilization, honoring already-elapsed reset timestamps.

    Returns ``(status, eff_5h_pct, eff_7d_pct, hrs_to_5h_reset, hrs_to_7d_reset)``.
    """
    cur = time.time() if now is None else now
    if u is None:
        return "UNKNOWN", 50.0, 50.0, None, 84.0
    if u.status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return u.status, 100.0, 100.0, None, 168.0

    # If a 5h reset timestamp has already passed, treat the 5h window as freshly reset
    if u.five_hour_reset and cur >= u.five_hour_reset:
        eff_5h = 0.0
        hrs_5h: float | None = None
        fh_rejected = False
    else:
        eff_5h = float(u.five_hour_pct) if u.five_hour_pct is not None else 0.0
        hrs_5h = ((u.five_hour_reset - cur) / 3600.0) if u.five_hour_reset else None
        fh_rejected = u.five_hour_status == "rejected" or eff_5h >= 100.0

    # If a 7d reset timestamp has already passed, treat the 7d window as freshly reset
    if u.seven_day_reset and cur >= u.seven_day_reset:
        eff_7d = 0.0
        hrs_7d = 168.0
        sd_rejected = False
    else:
        eff_7d = float(u.seven_day_pct) if u.seven_day_pct is not None else 0.0
        hrs_7d = max(0.25, (u.seven_day_reset - cur) / 3600.0) if u.seven_day_reset else 84.0
        sd_rejected = u.seven_day_status == "rejected" or eff_7d >= 100.0

    if fh_rejected or sd_rejected:
        return "LIMITED", eff_5h, eff_7d, hrs_5h, hrs_7d
    if u.status == "LIMITED" and not (u.active_reset and cur >= u.active_reset):
        return "LIMITED", eff_5h, eff_7d, hrs_5h, hrs_7d
    return "OK", eff_5h, eff_7d, hrs_5h, hrs_7d


def account_needs_proactive_switch(
    u: AccountUsage | None,
    *,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
) -> tuple[bool, str]:
    """Return ``(should_switch, reason)`` if an account hit or exceeded ``threshold`` on 5h or 7d."""
    if u is None:
        return False, ""
    status, eff_5h, eff_7d, _, _ = effective_window_state(u, now=now)
    if status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR"):
        return True, f"status={status.lower()}"
    if status == "LIMITED":
        return True, "quota-limited"
    if eff_5h >= threshold:
        return True, f"5h={int(round(eff_5h))}%>={int(round(threshold))}%"
    if eff_7d >= threshold:
        return True, f"7d={int(round(eff_7d))}%>={int(round(threshold))}%"
    return False, ""


def score_account_choice(
    acc: dict[str, Any],
    u: AccountUsage | None,
    *,
    policy: str = DEFAULT_ROUTING_POLICY,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
) -> tuple[int, float, int, str]:
    """Score an account for intelligent selection.

    Returns ``(tier, score, neg_priority, reason)`` where higher sorts first:
      - ``tier = 2``: healthy & below proactive ``threshold`` on both 5h and 7d (preferred)
      - ``tier = 1``: healthy & <100% on both windows, between ``threshold`` and 99.9% (last resort)
      - ``tier = 0``: ineligible (LIMITED, REVOKED, ERROR, or >=100%)
    """
    status, eff_5h, eff_7d, hrs_5h, hrs_7d = effective_window_state(u, now=now)
    neg_pri = -int(acc.get("priority", 99))

    if status in ("LIMITED", "REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return 0, -1.0, neg_pri, status.lower()
    if eff_5h >= 100.0 or eff_7d >= 100.0:
        return 0, -1.0, neg_pri, "at 100% cap"

    below_threshold = eff_5h < threshold and eff_7d < threshold
    tier = 2 if below_threshold else 1

    if tier == 1:
        # Last-resort grace tier: pick the one with most remaining headroom below 100%
        rem = max(0.0, min(100.0 - eff_5h, 100.0 - eff_7d))
        return 1, rem, neg_pri, f"near cap ({int(round(rem))}% left before 100%)"

    if policy == "priority":
        return 2, float(neg_pri), neg_pri, f"priority #{acc.get('priority', 99)}"

    if policy == "headroom":
        headroom = 100.0 - max(eff_5h, eff_7d)
        return 2, headroom, neg_pri, f"{int(round(headroom))}% headroom"

    # Default: `smart` — prioritize spending expiring weekly/5h tokens while protecting weekly caps
    if status == "UNKNOWN":
        return 2, 3.0, neg_pri, "unprobed (ready)"

    rem_5h = max(0.0, threshold - eff_5h)
    rem_7d = max(0.0, threshold - eff_7d)
    eff_rem = min(rem_5h, rem_7d)

    # Weekly burn-to-expiry urgency: % of weekly quota expiring per hour if unspent
    u_7d = rem_7d / max(1.0, hrs_7d)

    # 5h active-window urgency: prefer finishing an already-ticking 5h window before waking an idle account
    u_5h = 0.0
    if hrs_5h is not None and 0.0 < hrs_5h <= 5.0 and eff_5h > 0.0 and rem_7d >= 5.0:
        u_5h = min(3.5, (eff_rem / max(0.5, hrs_5h)) * 0.15)

    # Mild anti-thrash multiplier when remaining runway before threshold is very narrow (<5%)
    runway_mult = 0.25 if eff_rem < 5.0 else 1.0
    score = (u_7d * 10.0 + u_5h + eff_rem * 0.05) * runway_mult

    # Clear human explanation of why this account scored well
    if hrs_7d <= 36.0 and rem_7d >= 15.0:
        reason = f"7d resets in {int(round(hrs_7d))}h · {int(round(100 - eff_7d))}% weekly to spend"
    elif u_5h >= 1.5 and hrs_5h is not None:
        reason = f"active 5h window ({int(round(100 - eff_5h))}% free) · {int(round(100 - eff_7d))}% 7d"
    else:
        reason = f"{int(round(100 - eff_5h))}% 5h · {int(round(100 - eff_7d))}% 7d headroom"
    return 2, round(score, 4), neg_pri, reason


def select_best_account(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
    *,
    exclude: set[str] | None = None,
    pool: list[str] | None = None,
    policy: str = DEFAULT_ROUTING_POLICY,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Select the optimal eligible account according to ``policy``, ``threshold``, and ``pool``."""
    excluded = exclude or set()
    allowed = set(pool) if pool else None

    ranked: list[tuple[int, float, int, dict[str, Any], str]] = []
    for acc in accounts:
        name = acc["name"]
        if name in excluded:
            continue
        if allowed is not None and name not in allowed:
            continue
        tier, score, neg_pri, reason = score_account_choice(
            acc,
            usage_map.get(name),
            policy=policy,
            threshold=threshold,
            now=now,
        )
        if tier > 0:
            ranked.append((tier, score, neg_pri, acc, reason))

    if not ranked:
        return None, ""
    ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    _, _, _, best_acc, reason = ranked[0]
    return best_acc, reason


def recommend_account(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
    *,
    policy: str = DEFAULT_ROUTING_POLICY,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
) -> tuple[dict[str, Any] | None, AccountUsage | None, tuple[list[str], float] | None]:
    """Pick the best account using the intelligent scheduler, or return soonest reset if all limited.

    Returns ``(best_account, best_usage, soonest_reset_tuple)``.
    """
    cur = time.time() if now is None else now
    probed_accounts = [a for a in accounts if a["name"] in usage_map]
    best_acc, _ = select_best_account(
        probed_accounts,
        usage_map,
        policy=policy,
        threshold=threshold,
        now=cur,
    )
    if best_acc:
        return best_acc, usage_map[best_acc["name"]], None

    limited_resets: list[tuple[float, str]] = []
    for acc in accounts:
        u = usage_map.get(acc["name"])
        if u and u.status == "LIMITED" and u.active_reset:
            limited_resets.append((u.active_reset, acc["name"]))

    if limited_resets:
        soonest = min(ts for ts, _ in limited_resets)
        names = [n for ts, n in limited_resets if abs(ts - soonest) <= 120]
        return None, None, (names, soonest)

    return None, None, None


def collect_local_usage_summary(reg: dict[str, Any]) -> dict[str, Any]:
    """Summarize local shared transcripts, tasks, plans, and scratchpad storage (zero API calls)."""
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])
    now = time.time()

    sessions_24h = 0
    sessions_7d = 0
    total_sessions = 0
    projects_dir = shared / "projects"
    if projects_dir.is_dir():
        for jf in projects_dir.glob("*/*.jsonl"):
            try:
                mt = jf.stat().st_mtime
            except OSError:
                continue
            total_sessions += 1
            if now - mt <= 86400:
                sessions_24h += 1
            if now - mt <= 7 * 86400:
                sessions_7d += 1

    tasks_total = 0
    tasks_done = 0
    tasks_wip = 0
    tasks_dir = shared / "tasks"
    if tasks_dir.is_dir():
        for tf in tasks_dir.glob("*/*.json"):
            try:
                obj = json.loads(tf.read_text(encoding="utf-8"))
                if not isinstance(obj, dict) or "id" not in obj:
                    continue
                tasks_total += 1
                st = str(obj.get("status", "pending")).lower()
                if st in ("completed", "done"):
                    tasks_done += 1
                elif st == "in_progress":
                    tasks_wip += 1
            except Exception:
                continue

    plans_count = sum(1 for _ in (shared / "plans").glob("*.md")) if (shared / "plans").is_dir() else 0

    scratch_bytes = 0
    scratch_files = 0
    if tmpdir.is_dir():
        for root, _, files in os.walk(win_long_path(tmpdir)):
            for fn in files:
                try:
                    scratch_bytes += (pathlib.Path(root) / fn).stat().st_size
                    scratch_files += 1
                except OSError:
                    pass

    return {
        "total_sessions": total_sessions,
        "sessions_24h": sessions_24h,
        "sessions_7d": sessions_7d,
        "tasks_total": tasks_total,
        "tasks_done": tasks_done,
        "tasks_wip": tasks_wip,
        "plans_count": plans_count,
        "scratch_files": scratch_files,
        "scratch_mb": round(scratch_bytes / (1024 * 1024), 1),
    }
