"""Live and local Claude Code usage & quota inspection across all accounts."""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import email.utils
import json
import math
import os
import pathlib
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from claude_hub.auth import (
    keychain_lookups_disabled,
    keychain_service_name,
    read_token_file,
    token_fingerprint,
)
from claude_hub.compat import IS_MACOS, create_ssl_context, win_long_path
from claude_hub.models import parse_unified_response
from claude_hub.paths import atomic_write_text, locked, shared_dir

DEFAULT_API_BASE = "https://api.anthropic.com"
DEFAULT_USAGE_MODEL = "claude-haiku-4-5-20251001"
USAGE_CACHE_TTL_SECONDS = 5 * 60  # `claude-usage --cached`
STATUS_CACHE_TTL_SECONDS = 15 * 60  # 15 minutes for `claude-accounts` passive display
DASHBOARD_FRESH_SECONDS = 120.0  # `claude-usage` reuses cached (router) telemetry this fresh
WATCH_PROBE_INTERVAL_SECONDS = 300.0  # `claude-usage --watch` probes one account at most this often
DEFAULT_SWITCH_THRESHOLD = 96.0  # Proactively switch before hitting 100% quota cap
DEFAULT_ROUTING_POLICY = "smart"  # smart (expiry-first + weekly-aware) | headroom | priority
MIN_TIER1_HEADROOM = 2.0  # last-resort (>= threshold) accounts need at least this much left before 100%
UNKNOWN_SCORE = 0.0  # score of an account with no usage data (always ranked after known accounts)
VALID_ROUTING_POLICIES: tuple[str, ...] = ("smart", "headroom", "priority")

FIVE_HOUR_SECONDS = 5 * 3600
SEVEN_DAY_SECONDS = 7 * 86400
# A LIMITED observation without any usable reset timestamp is trusted for this long.
LIMITED_NO_RESET_TTL_SECONDS = 3600.0

# How long a non-quota observation stays meaningful for routing decisions.
REVOKED_RELEVANCE_SECONDS = 6 * 3600
TRANSIENT_RELEVANCE_SECONDS = 10 * 60
QUOTA_RELEVANCE_SECONDS = 8 * 86400  # older than a full weekly cycle: says nothing any more

# Usage-cache merge rules: a transient failure never hides a recent real quota reading.
TRANSIENT_STATUSES: tuple[str, ...] = ("ERROR", "TIMEOUT")
TRANSIENT_OVERWRITE_GUARD_SECONDS = 30 * 60

# Usage history: 5-minute buckets for the last 6 hours, hourly buckets back to 7 days.
USAGE_HISTORY_FINE_BUCKET = 300
USAGE_HISTORY_FINE_SPAN = 6 * 3600
USAGE_HISTORY_COARSE_BUCKET = 3600
USAGE_HISTORY_SPAN = SEVEN_DAY_SECONDS
USAGE_HISTORY_MIN_REWRITE = 60.0  # same bucket: rewrite a changed value at most once a minute
USAGE_HISTORY_MAX_POINTS = (
    USAGE_HISTORY_FINE_SPAN // USAGE_HISTORY_FINE_BUCKET + USAGE_HISTORY_SPAN // USAGE_HISTORY_COARSE_BUCKET + 2
)

UNIFIED_PREFIX = "anthropic-ratelimit-unified-"

# Keep the historical client identifier the OAuth usage/headers probes were validated with;
# override with CLAUDE_HUB_USER_AGENT if Anthropic ever requires something different.
HTTP_USER_AGENT = os.environ.get("CLAUDE_HUB_USER_AGENT") or "claude-code/2.1.358"


def _opt_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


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
    representative_claim: str | None = None  # five_hour | seven_day | <other window claim>
    overage_status: str | None = None
    source: str = "messages-headers"  # oauth-usage | messages-headers | cli-probe | cache
    message: str = ""
    checked_at: float = 0.0
    token_fp: str = ""
    cached: bool = False
    # Overall `anthropic-ratelimit-unified-reset`: the reset of the claim that limits the account.
    unified_reset: float | None = None
    # `retry-after` of a throttling (non-quota) 429, as an absolute epoch.
    retry_until: float | None = None
    # Model-scoped windows such as `seven_day_fable` (`7d_oi`) or `seven_day_sonnet`.
    model_windows: dict[str, dict[str, Any]] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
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
            "unified_reset": self.unified_reset,
            "retry_until": self.retry_until,
        }
        if self.model_windows:
            d["model_windows"] = self.model_windows
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, cached: bool = True) -> AccountUsage:
        mw = data.get("model_windows")
        return cls(
            account=str(data.get("account", "")),
            status=str(data.get("status") or "ERROR"),
            five_hour_pct=_opt_float(data.get("five_hour_pct")),
            five_hour_reset=_opt_float(data.get("five_hour_reset")),
            five_hour_status=_opt_str(data.get("five_hour_status")),
            seven_day_pct=_opt_float(data.get("seven_day_pct")),
            seven_day_reset=_opt_float(data.get("seven_day_reset")),
            seven_day_status=_opt_str(data.get("seven_day_status")),
            representative_claim=_opt_str(data.get("representative_claim")),
            overage_status=_opt_str(data.get("overage_status")),
            source=str(data.get("source") or "cache"),
            message=str(data.get("message") or ""),
            checked_at=_opt_float(data.get("checked_at")) or 0.0,
            token_fp=str(data.get("token_fp") or ""),
            cached=cached,
            unified_reset=_opt_float(data.get("unified_reset")),
            retry_until=_opt_float(data.get("retry_until")),
            model_windows=mw if isinstance(mw, dict) else None,
        )

    @property
    def active_reset(self) -> float | None:
        """Reset time of whatever currently limits (or would first limit) this account."""
        claim = self.representative_claim
        if claim == "seven_day" or self.seven_day_status == "rejected":
            return self.seven_day_reset or self.unified_reset or self.five_hour_reset
        if claim == "five_hour" or self.five_hour_status == "rejected":
            return self.five_hour_reset or self.unified_reset or self.seven_day_reset
        if claim:
            # A claim we do not model (e.g. a model-scoped weekly window): the overall reset is
            # the only timestamp that describes it.
            return self.unified_reset or self.seven_day_reset or self.five_hour_reset
        return self.unified_reset or self.five_hour_reset or self.seven_day_reset

    @property
    def peak_utilization(self) -> float:
        vals = [v for v in (self.five_hour_pct, self.seven_day_pct) if v is not None]
        return max(vals) if vals else 0.0

    def age(self, now: float | None = None) -> float:
        """Seconds since this observation was made (0 when its time is unknown)."""
        if self.checked_at <= 0:
            return 0.0
        cur = time.time() if now is None else now
        return max(0.0, cur - self.checked_at)


def usage_cache_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / ".usage-cache.json"


def usage_history_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / ".usage-history.json"


# ---------------------------------------------------------------------------------------------
# Usage history (time-bucketed, bounded, rewritten only on material change)
# ---------------------------------------------------------------------------------------------

_HISTORY_MEMO: dict[tuple[str, str], tuple[int, float, float | None, float | None]] = {}
_HISTORY_MEMO_LOCK = threading.Lock()


def load_usage_history(home: pathlib.Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load ``{account: [{"ts", "u5", "u7"}, ...]}`` sorted by time; tolerant of malformed files."""
    hp = usage_history_path(home)
    try:
        raw = hp.read_text(encoding="utf-8") if hp.is_file() else ""
    except OSError:
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for name, pts in data.items():
        if not isinstance(pts, list):
            continue
        clean: list[dict[str, Any]] = []
        for p in pts:
            if not isinstance(p, dict):
                continue
            ts = _opt_float(p.get("ts"))
            if ts is None or ts <= 0:
                continue
            clean.append({"ts": ts, "u5": _opt_float(p.get("u5")), "u7": _opt_float(p.get("u7"))})
        clean.sort(key=lambda p: p["ts"])
        out[str(name)] = clean
    return out


def _history_bucket(ts: float) -> int:
    return int(ts // USAGE_HISTORY_FINE_BUCKET)


def _history_point_material(
    prev: tuple[int, float, float | None, float | None] | None,
    ts: float,
    u5: float | None,
    u7: float | None,
) -> bool:
    """Whether an observation changes the stored history enough to be worth a file rewrite."""
    if prev is None:
        return True
    p_bucket, p_ts, p5, p7 = prev
    if ts <= p_ts:
        return False  # older or duplicate observation (parallel responses arrive out of order)
    if _history_bucket(ts) != p_bucket:
        return True
    if (u5, u7) == (p5, p7):
        return False
    return (ts - p_ts) >= USAGE_HISTORY_MIN_REWRITE


def _compact_history_points(points: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Keep the latest point per 5-minute bucket (last 6h) / per hour (up to 7 days)."""
    keep: dict[tuple[int, int], dict[str, Any]] = {}
    for p in points:
        ts = p["ts"]
        age = now - ts
        if age > USAGE_HISTORY_SPAN:
            continue
        if age <= USAGE_HISTORY_FINE_SPAN:
            key = (0, int(ts // USAGE_HISTORY_FINE_BUCKET))
        else:
            key = (1, int(ts // USAGE_HISTORY_COARSE_BUCKET))
        cur = keep.get(key)
        if cur is None or ts >= cur["ts"]:
            keep[key] = p
    out = sorted(keep.values(), key=lambda p: p["ts"])
    return out[-USAGE_HISTORY_MAX_POINTS:]


def _merge_history_point(points: list[dict[str, Any]], point: dict[str, Any]) -> None:
    ts = point["ts"]
    bucket = _history_bucket(ts)
    for i in range(len(points) - 1, -1, -1):
        p = points[i]
        if _history_bucket(p["ts"]) == bucket:
            if ts >= p["ts"]:
                points[i] = point
            return
        if p["ts"] < ts:
            break
    points.append(point)
    points.sort(key=lambda p: p["ts"])


def record_usage_history(
    records: list[AccountUsage],
    *,
    home: pathlib.Path | None = None,
) -> None:
    """Record timestamped quota points (0600, zero secrets) for trend sparklines.

    Storage is time-bucketed (5-minute buckets for 6h, hourly for 7 days, a few dozen KB in
    total) and the file is only rewritten when something material changed: a new bucket, or a
    changed value at most once a minute. Safe to call on every response.
    """
    valid = [
        r
        for r in records
        if r.status in ("OK", "LIMITED") and (r.five_hour_pct is not None or r.seven_day_pct is not None)
    ]
    if not valid:
        return
    hp = usage_history_path(home)
    memo_base = str(hp)
    pending: list[AccountUsage] = []
    with _HISTORY_MEMO_LOCK:
        for r in valid:
            ts = float(r.checked_at or time.time())
            if _history_point_material(_HISTORY_MEMO.get((memo_base, r.account)), ts, r.five_hour_pct, r.seven_day_pct):
                pending.append(r)
    if not pending:
        return
    try:
        with locked(hp):
            _record_usage_history_locked(pending, home, memo_base)
    except (OSError, TimeoutError):
        pass


def _record_usage_history_locked(valid: list[AccountUsage], home: pathlib.Path | None, memo_base: str) -> None:
    hist = load_usage_history(home)
    now = time.time()
    written: dict[str, tuple[int, float, float | None, float | None]] = {}
    for r in valid:
        ts = float(r.checked_at or now)
        pts = hist.setdefault(r.account, [])
        _merge_history_point(pts, {"ts": round(ts, 1), "u5": r.five_hour_pct, "u7": r.seven_day_pct})
        written[r.account] = (_history_bucket(ts), ts, r.five_hour_pct, r.seven_day_pct)
    compacted = {}
    for name, pts in hist.items():
        kept = _compact_history_points(pts, now)
        if kept:
            compacted[name] = kept
    with contextlib.suppress(OSError):
        atomic_write_text(
            usage_history_path(home),
            json.dumps(compacted, separators=(",", ":")) + "\n",
            mode=0o600,
        )
        with _HISTORY_MEMO_LOCK:
            for name, memo in written.items():
                _HISTORY_MEMO[(memo_base, name)] = memo


def usage_trend_points(
    history: dict[str, list[dict[str, Any]]],
    account: str,
    *,
    window: str = "5h",
    now: float | None = None,
    bins: int = 12,
) -> tuple[list[float], str]:
    """Return ``(time_scaled_pct_values, optional_rate_note)`` for an account's 5h or 7d history.

    Values are the latest observation in each of ``bins`` equal time slices of the window
    (5 hours or 7 days), from the first observed slice to the last, carrying values across gaps,
    so the sparkline's x-axis is time and not "number of samples".
    """
    key = "u5" if window == "5h" else "u7"
    span = FIVE_HOUR_SECONDS if window == "5h" else SEVEN_DAY_SECONDS
    pts: list[tuple[float, float]] = []
    for p in history.get(account) or []:
        if not isinstance(p, dict):
            continue
        ts = _opt_float(p.get("ts"))
        val = _opt_float(p.get(key))
        if ts is not None and val is not None:
            pts.append((ts, val))
    pts.sort()
    if len(pts) < 2:
        return [], ""
    cur = max(time.time() if now is None else now, pts[-1][0])
    start = cur - span
    win = [p for p in pts if p[0] >= start]
    if len(win) < 2:
        return [], ""
    nbins = max(2, int(bins))
    width = span / nbins
    by_bin: dict[int, float] = {}
    for ts, val in win:
        by_bin[min(nbins - 1, max(0, int((ts - start) // width)))] = val
    vals: list[float] = []
    last = 0.0
    for i in range(min(by_bin), max(by_bin) + 1):
        if i in by_bin:
            last = by_bin[i]
        vals.append(last)
    if len(vals) < 2:
        vals = [win[0][1], win[-1][1]]

    # Short-term burn rate over at least 10 minutes within the last 4 hours
    t_end, v_end = win[-1]
    rate_note = ""
    for t_start, v_start in reversed(win[:-1]):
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


# ---------------------------------------------------------------------------------------------
# Fleet summary
# ---------------------------------------------------------------------------------------------


def compute_fleet_summary(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute unified multi-account capacity metrics across 5h session & 7d weekly windows.

    Windows whose reset already passed count as empty. For every window,
    ``avg used % + usable free % + blocked %`` adds up to 100%, where *blocked* is free capacity
    on LIMITED accounts that the other window's cap prevents from being spent.
    """
    cur = time.time() if now is None else now
    total_accounts = len(accounts)
    auth_accounts: list[tuple[str, AccountUsage]] = []
    ready_count = 0
    limited_count = 0
    needs_auth_count = 0
    error_count = 0

    u5_vals: list[float] = []
    u7_vals: list[float] = []
    usable_5h_sum = 0.0
    usable_7d_sum = 0.0
    blocked_5h_sum = 0.0
    blocked_7d_sum = 0.0
    effective_free_sum = 0.0
    breakdown: list[dict[str, Any]] = []

    for acc in accounts:
        name = acc["name"]
        u = usage_map.get(name)
        if not u or u.status == "UNKNOWN":
            continue
        if u.status in ("REVOKED", "KEYCHAIN_MISSING"):
            needs_auth_count += 1
            continue
        if u.status not in ("OK", "LIMITED"):
            error_count += 1
            continue

        status, eff_5h, eff_7d, _, _ = effective_window_state(u, now=cur)
        auth_accounts.append((name, u))
        if status == "LIMITED":
            limited_count += 1
        else:
            ready_count += 1

        if u.five_hour_pct is not None:
            u5_vals.append(eff_5h)
        if u.seven_day_pct is not None:
            u7_vals.append(eff_7d)

        free_5h_raw = max(0.0, 100.0 - eff_5h)
        free_7d_raw = max(0.0, 100.0 - eff_7d)
        if status == "LIMITED":
            free_5h = free_7d = eff_free = 0.0
            blocked_5h_sum += free_5h_raw
            blocked_7d_sum += free_7d_raw
        else:
            free_5h, free_7d = free_5h_raw, free_7d_raw
            eff_free = min(free_5h, free_7d)

        usable_5h_sum += free_5h
        usable_7d_sum += free_7d
        effective_free_sum += eff_free
        breakdown.append(
            {
                "account": name,
                "status": status,
                "five_hour_pct": u.five_hour_pct if u.five_hour_pct is None else eff_5h,
                "seven_day_pct": u.seven_day_pct if u.seven_day_pct is None else eff_7d,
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
        "error_accounts": error_count,
        "five_hour_avg_pct": five_hour_avg,
        "seven_day_avg_pct": seven_day_avg,
        "usable_5h_seats_free": round(usable_5h_sum / 100.0, 2),
        "usable_7d_seats_free": round(usable_7d_sum / 100.0, 2),
        "blocked_5h_seats": round(blocked_5h_sum / 100.0, 2),
        "blocked_7d_seats": round(blocked_7d_sum / 100.0, 2),
        "effective_seats_free": round(effective_free_sum / 100.0, 2),
        "total_seats": float(n_auth),
        "usable_5h_free_pct": usable_5h_free_pct,
        "usable_7d_free_pct": usable_7d_free_pct,
        "effective_free_pct": effective_free_pct,
        "headroom_breakdown": breakdown,
    }


# ---------------------------------------------------------------------------------------------
# Usage cache (shared by the CLI and the router; merged under a cross-process lock)
# ---------------------------------------------------------------------------------------------


def load_usage_cache(home: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    """Load ``{account: entry}``; malformed files or entries are ignored, never raised."""
    cp = usage_cache_path(home)
    try:
        raw = cp.read_text(encoding="utf-8") if cp.is_file() else ""
    except OSError:
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def save_usage_cache(cache: dict[str, dict[str, Any]], home: pathlib.Path | None = None) -> None:
    atomic_write_text(usage_cache_path(home), json.dumps(cache, indent=2) + "\n", mode=0o600)


def _cache_entry_wins(old: Any, new: dict[str, Any], *, now: float) -> bool:
    """Merge rule for one account: newest observation wins; transient errors never hide a recent reading."""
    if not isinstance(old, dict):
        return True
    if str(old.get("token_fp") or "") != str(new.get("token_fp") or ""):
        return True  # token rotated: the old entry describes a different credential
    old_ts = _opt_float(old.get("checked_at")) or 0.0
    new_ts = _opt_float(new.get("checked_at")) or 0.0
    if old_ts and new_ts and new_ts < old_ts:
        return False
    return not (
        str(new.get("status")) in TRANSIENT_STATUSES
        and str(old.get("status")) in ("OK", "LIMITED")
        and old_ts
        and (now - old_ts) < TRANSIENT_OVERWRITE_GUARD_SECONDS
    )


def update_usage_cache(
    updates: dict[str, dict[str, Any]] | None = None,
    *,
    remove: list[str] | None = None,
    home: pathlib.Path | None = None,
) -> None:
    """Atomically merge/remove usage-cache entries under a cross-process lock.

    Both the CLI and the background router write this file, so read-modify-write is serialized.
    Per account the newest ``checked_at`` wins (an older observation never clobbers a newer one),
    and a transient ERROR/TIMEOUT never overwrites an OK/LIMITED entry younger than 30 minutes.
    """
    cp = usage_cache_path(home)
    with locked(cp):
        cache = load_usage_cache(home)
        changed = False
        for name in remove or []:
            if cache.pop(name, None) is not None:
                changed = True
        now = time.time()
        for name, entry in (updates or {}).items():
            if isinstance(entry, dict) and _cache_entry_wins(cache.get(name), entry, now=now):
                cache[name] = entry
                changed = True
        if changed:
            save_usage_cache(cache, home)


def invalidate_usage_cache(account: str, home: pathlib.Path | None = None) -> None:
    if account in load_usage_cache(home):
        update_usage_cache(remove=[account], home=home)


def _record_from_cache_entry(entry: Any, *, cur_fp: str) -> AccountUsage | None:
    if not isinstance(entry, dict):
        return None
    if str(entry.get("token_fp") or "") != cur_fp:
        return None
    try:
        return AccountUsage.from_dict(entry, cached=True)
    except Exception:
        return None


def _overlay_global_windows(
    rec: AccountUsage | None,
    account: str,
    *,
    cur_fp: str,
    home: pathlib.Path | None,
    now: float,
    l2g: dict[str, str] | None = None,
) -> AccountUsage | None:
    """Reconcile synced cross-machine ``global_windows`` into an ``AccountUsage`` record.

    Allows remote quota observations from another computer (even with a different setup token
    fingerprint) to update local usage views and routing decisions without overwriting local
    REVOKED verdicts.
    """
    if rec is not None and rec.status == "REVOKED":
        return rec
    try:
        from .ledger import database, database_path
        from .reconcile import QuotaWindowState, compute_reset_generation, reconcile_quota_window

        if not database_path(home).is_file():
            return rec
        gid = (l2g or {}).get(account)
        with database(home, write=False) as db:
            if not gid:
                row = db.execute(
                    "SELECT global_account_id FROM account_identities WHERE local_profile=?",
                    (account,),
                ).fetchone()
                gid = str(row["global_account_id"]) if row else None
            if not gid:
                return rec
            gws = db.execute(
                "SELECT * FROM global_windows WHERE global_account_id=?",
                (gid,),
            ).fetchall()
    except Exception:
        return rec

    if not gws:
        return rec

    five_pct = rec.five_hour_pct if rec else None
    five_reset = rec.five_hour_reset if rec else None
    five_status = rec.five_hour_status if rec else None
    seven_pct = rec.seven_day_pct if rec else None
    seven_reset = rec.seven_day_reset if rec else None
    seven_status = rec.seven_day_status if rec else None
    model_wins = dict(rec.model_windows) if (rec and rec.model_windows) else {}
    checked_at = rec.checked_at if rec else 0.0
    source = rec.source if rec else "cloud-sync"
    changed = False

    for gw in gws:
        wname = str(gw["window_name"])
        g_obs = float(gw["observed_at"] or 0.0)
        if wname == "five_hour":
            ex = (
                QuotaWindowState(
                    global_account_id=gid,
                    window_name="five_hour",
                    pct=five_pct,
                    resets_at=five_reset,
                    reset_generation=compute_reset_generation(five_reset),
                    status=five_status,
                    observed_at=checked_at,
                )
                if (rec is not None and five_pct is not None)
                else None
            )
            out = reconcile_quota_window(
                ex,
                global_account_id=gid,
                window_name="five_hour",
                scope_id=str(gw["scope_id"] or ""),
                pct=_opt_float(gw["pct"]),
                resets_at=_opt_float(gw["resets_at"]),
                status=gw["status"],
                observed_at=g_obs,
                source_machine=str(gw["source_machine"] or "cloud"),
                now=now,
            )
            if out.accepted:
                five_pct = out.window.pct
                five_reset = out.window.resets_at
                five_status = out.window.status
                if out.window.observed_at > checked_at:
                    checked_at = out.window.observed_at
                    source = f"cloud:{out.window.source_machine}" if out.window.source_machine else "cloud-sync"
                changed = True
        elif wname == "seven_day":
            ex = (
                QuotaWindowState(
                    global_account_id=gid,
                    window_name="seven_day",
                    pct=seven_pct,
                    resets_at=seven_reset,
                    reset_generation=compute_reset_generation(seven_reset),
                    status=seven_status,
                    observed_at=checked_at,
                )
                if (rec is not None and seven_pct is not None)
                else None
            )
            out = reconcile_quota_window(
                ex,
                global_account_id=gid,
                window_name="seven_day",
                scope_id=str(gw["scope_id"] or ""),
                pct=_opt_float(gw["pct"]),
                resets_at=_opt_float(gw["resets_at"]),
                status=gw["status"],
                observed_at=g_obs,
                source_machine=str(gw["source_machine"] or "cloud"),
                now=now,
            )
            if out.accepted:
                seven_pct = out.window.pct
                seven_reset = out.window.resets_at
                seven_status = out.window.status
                if out.window.observed_at > checked_at:
                    checked_at = out.window.observed_at
                    source = f"cloud:{out.window.source_machine}" if out.window.source_machine else "cloud-sync"
                changed = True
        elif wname.startswith("seven_day_"):
            cur_mw = model_wins.get(wname) if isinstance(model_wins.get(wname), dict) else None
            ex = (
                QuotaWindowState(
                    global_account_id=gid,
                    window_name=wname,
                    pct=_opt_float(cur_mw.get("pct")),
                    resets_at=_opt_float(cur_mw.get("reset")),
                    reset_generation=compute_reset_generation(_opt_float(cur_mw.get("reset"))),
                    status=cur_mw.get("status"),
                    observed_at=checked_at,
                )
                if cur_mw
                else None
            )
            out = reconcile_quota_window(
                ex,
                global_account_id=gid,
                window_name=wname,
                scope_id=str(gw["scope_id"] or ""),
                pct=_opt_float(gw["pct"]),
                resets_at=_opt_float(gw["resets_at"]),
                status=gw["status"],
                observed_at=g_obs,
                source_machine=str(gw["source_machine"] or "cloud"),
                now=now,
            )
            if out.accepted:
                model_wins[wname] = {
                    "pct": out.window.pct,
                    "reset": out.window.resets_at,
                    "status": out.window.status,
                    "scope_id": out.window.scope_id or None,
                }
                if out.window.observed_at > checked_at:
                    checked_at = out.window.observed_at
                changed = True

    if not changed:
        return rec

    is_lim = (
        five_status == "rejected"
        or seven_status == "rejected"
        or (five_pct is not None and five_pct >= 100.0 and (five_reset is None or five_reset > now))
        or (seven_pct is not None and seven_pct >= 100.0 and (seven_reset is None or seven_reset > now))
    )
    status = "LIMITED" if is_lim else "OK"
    return AccountUsage(
        account=account,
        status=status,
        five_hour_pct=five_pct,
        five_hour_reset=five_reset,
        seven_day_pct=seven_pct,
        seven_day_reset=seven_reset,
        five_hour_status=five_status,
        seven_day_status=seven_status,
        unified_status="rejected" if is_lim else (rec.unified_status if rec else "allowed"),
        unified_reset=rec.unified_reset if rec else None,
        representative_claim=rec.representative_claim if rec else "",
        retry_until=rec.retry_until if rec else None,
        source=source,
        checked_at=checked_at or now,
        cached=True,
        token_fp=cur_fp,
        model_windows=model_wins,
    )


def get_cached_usage(
    account: str,
    config_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
    ttl: float | None = STATUS_CACHE_TTL_SECONDS,
) -> AccountUsage | None:
    """Return the cached observation for ``account`` (reconciled with synced global windows).

    ``ttl`` bounds the observation's age for display freshness; ``ttl=None`` uses the scheduler's
    relevance rules instead (quota readings stay valid, errors age out; see
    :func:`usage_still_relevant`). Windows whose reset already passed are returned as reset, so a
    LIMITED entry whose cap has lifted comes back as OK instead of being dropped.
    """
    now = time.time()
    fp = token_fingerprint(config_dir)
    rec = _record_from_cache_entry(load_usage_cache(home).get(account), cur_fp=fp)
    rec = _overlay_global_windows(rec, account, cur_fp=fp, home=home, now=now)
    if rec is None:
        return None
    if ttl is None:
        if not usage_still_relevant(rec, now=now):
            return None
    elif rec.age(now) > ttl:
        return None
    return apply_elapsed_resets(rec, now=now)


def load_cached_usage_map(
    accounts: list[dict[str, Any]],
    *,
    home: pathlib.Path | None = None,
    now: float | None = None,
) -> dict[str, AccountUsage]:
    """Newest cached observation per account (local + reconciled global windows, resets applied)."""
    cur = time.time() if now is None else now
    cache = load_usage_cache(home)
    l2g: dict[str, str] = {}
    with contextlib.suppress(Exception):
        from .identity import local_to_global_map

        l2g = local_to_global_map({"accounts": accounts}, home)
    out: dict[str, AccountUsage] = {}
    for acc in accounts:
        fp = token_fingerprint(pathlib.Path(acc["config_dir"]))
        rec = _record_from_cache_entry(cache.get(acc["name"]), cur_fp=fp)
        rec = _overlay_global_windows(rec, acc["name"], cur_fp=fp, home=home, now=cur, l2g=l2g)
        if rec is not None and usage_still_relevant(rec, now=cur):
            out[acc["name"]] = apply_elapsed_resets(rec, now=cur)
    return out


# ---------------------------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------------------------

_ISO_FRACTION_RE = re.compile(r"(\.\d+)(?=[+-]\d{2}:?\d{2}$|$)")


def _parse_iso_epoch(val: str | None) -> float | None:
    """Parse an ISO-8601 timestamp; naive values are UTC (never local time)."""
    if not val or not isinstance(val, str):
        return None
    s = val.strip().replace("Z", "+00:00").replace("z", "+00:00")
    # Python 3.10's fromisoformat only accepts 3 or 6 fractional digits.
    s = _ISO_FRACTION_RE.sub(lambda m: "." + (m.group(1)[1:] + "000000")[:6], s, count=1)
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _parse_epoch(val: Any) -> float | None:
    """Parse a reset timestamp given as epoch seconds, epoch milliseconds, or ISO-8601."""
    num = _opt_float(val)
    if num is None:
        return _parse_iso_epoch(val) if isinstance(val, str) else None
    if num <= 0:
        return None
    return num / 1000.0 if num > 1e12 else num


def _parse_retry_after(val: Any, now: float) -> float | None:
    """``retry-after`` (delta seconds or HTTP-date) as an absolute epoch, capped at one day."""
    if val is None or str(val).strip() == "":
        return None
    secs = _opt_float(val)
    if secs is None:
        try:
            dt = email.utils.parsedate_to_datetime(str(val).strip())
        except (TypeError, ValueError, IndexError):
            return None
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        secs = dt.timestamp() - now
    if secs < 0:
        return None
    return now + min(secs, 86400.0)


def _parse_float(val: str | None) -> float | None:
    return _opt_float(val)


def _util_pct(val: Any) -> float | None:
    """Unified-header utilization is a 0..1 fraction; returns a clamped percentage."""
    frac = _opt_float(val)
    if frac is None:
        return None
    return round(max(0.0, min(100.0, frac * 100.0)), 1)


def _lower_headers(headers: Mapping[str, Any] | Any) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        items = list(headers.items())
    except AttributeError:
        return out
    for k, v in items:
        out[str(k).strip().lower()] = str(v).strip()
    return out


def is_quota_rejection(headers: Mapping[str, Any]) -> bool:
    """True if Anthropic's unified limiter rejected the request because of a plan quota window.

    That is the overall ``anthropic-ratelimit-unified-status`` or any window status
    (``-5h-status``, ``-7d-status`` or another ``-<window>-status``) equal to ``rejected``.
    ``-overage-status`` is *not* a quota window: it reports extra-usage availability and is
    ``rejected`` on every response of accounts without extra usage.
    """
    low = _lower_headers(headers)
    if low.get(UNIFIED_PREFIX + "status", "").lower() == "rejected":
        return True
    for key, val in low.items():
        if not (key.startswith(UNIFIED_PREFIX) and key.endswith("-status")):
            continue
        window = key[len(UNIFIED_PREFIX) : -len("-status")]
        if not window or "overage" in window or "fallback" in window:  # same rule as router._unified_rejected
            continue
        if val.lower() == "rejected":
            return True
    return False


def _limit_message(claim: str | None, fh_stat: str | None, sd_stat: str | None) -> str:
    if claim == "seven_day" or (sd_stat == "rejected" and claim in (None, "seven_day", "five_hour")):
        return "7-day weekly limit"
    if claim == "five_hour" or fh_stat == "rejected":
        return "5-hour session limit"
    if claim:
        pretty = claim.replace("seven_day", "7-day").replace("five_hour", "5-hour").replace("_", " ")
        return f"{pretty} limit"
    return "quota limit reached"


def format_countdown(reset_epoch: float | None, *, now: float | None = None) -> str:
    """Format a reset Unix timestamp as a clean human countdown + local wall-clock time."""
    if not reset_epoch:
        return "·"
    cur = time.time() if now is None else now
    try:
        delta = int(reset_epoch - cur)
        dt = datetime.datetime.fromtimestamp(reset_epoch).astimezone()
    except (OverflowError, OSError, ValueError):
        return "·"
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


# ---------------------------------------------------------------------------------------------
# Credentials (never logged or returned to callers outside this module and the router)
# ---------------------------------------------------------------------------------------------

LOGIN_TOKEN_EXPIRY_SKEW_SECONDS = 60.0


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
    exp_s = exp_f / 1000.0 if exp_f > 1e12 else exp_f
    if tok and (not exp_f or exp_s > time.time() + LOGIN_TOKEN_EXPIRY_SKEW_SECONDS):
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
    ``.credentials.json`` file Claude Code uses on Linux and Windows. The Keychain is never
    touched under pytest or with ``CLAUDE_HUB_NO_KEYCHAIN=1``.
    """
    if IS_MACOS and not keychain_lookups_disabled():
        svc = keychain_service_name(acc["config_dir"], export_config_dir=bool(acc.get("export_config_dir", True)))
        try:
            raw = subprocess.check_output(
                ["security", "find-generic-password", "-s", svc, "-w"],
                text=True,
                stdin=subprocess.DEVNULL,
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


# ---------------------------------------------------------------------------------------------
# Live probes
# ---------------------------------------------------------------------------------------------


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
    if not isinstance(body, dict):
        return None

    def _window(key: str) -> tuple[float | None, float | None]:
        w = body.get(key)
        if not isinstance(w, dict):
            return None, None
        pct = _opt_float(w.get("utilization"))  # this endpoint reports percent (0..100)
        if pct is not None:
            pct = round(max(0.0, min(100.0, pct)), 1)
        return pct, _parse_epoch(w.get("resets_at"))

    fh_pct, fh_reset = _window("five_hour")
    sd_pct, sd_reset = _window("seven_day")

    fh_stat = "rejected" if (fh_pct is not None and fh_pct >= 100.0) else "allowed"
    sd_stat = "rejected" if (sd_pct is not None and sd_pct >= 100.0) else "allowed"

    limited = fh_stat == "rejected" or sd_stat == "rejected"
    claim = "seven_day" if sd_stat == "rejected" else "five_hour"
    extra = body.get("extra_usage") if isinstance(body.get("extra_usage"), dict) else {}
    overage = "allowed" if extra.get("is_enabled") else "rejected"

    return AccountUsage(
        account=account,
        status="LIMITED" if limited else "OK",
        five_hour_pct=fh_pct,
        five_hour_reset=fh_reset,
        five_hour_status=fh_stat,
        seven_day_pct=sd_pct,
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
    headers: Mapping[str, Any],
    body_text: str,
    *,
    token_fp: str,
    model: str | None = None,
) -> AccountUsage:
    """Turn one response's status + ``anthropic-ratelimit-unified-*`` headers into an observation.

    * account-wide quota rejection (5h/7d/overall) -> ``LIMITED``
    * model-specific plan ineligibility (e.g. Fable requires credits) or model-only quota rejection
      -> keeps account ``OK`` for other models and records the model window separately
    * 2xx -> ``OK``
    * 429 *without* a quota rejection (burst/concurrency throttling) -> ``OK`` with ``retry_until``
    * other non-2xx with unified headers -> ``OK`` with the numbers; without them -> ``ERROR``
    * 401 -> ``REVOKED`` when the body says revoked, else ``ERROR``
    """
    low_h = _lower_headers(headers)
    now = time.time()

    if http_code == 401:
        low_b = (body_text or "").lower()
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

    parsed = parse_unified_response(http_code, low_h, body_text, model=model)
    w5 = parsed.windows.get("five_hour")
    w7 = parsed.windows.get("seven_day")
    fh_pct = w5.pct if w5 else None
    sd_pct = w7.pct if w7 else None
    fh_reset = w5.reset if w5 else None
    sd_reset = w7.reset if w7 else None
    fh_stat = w5.status if w5 else None
    sd_stat = w7.status if w7 else None
    claim = parsed.representative_claim
    overage = parsed.overage_status
    unified_reset = parsed.unified_reset
    retry_until = _parse_retry_after(low_h.get("retry-after"), now)
    has_unified = any(k.startswith(UNIFIED_PREFIX) for k in low_h)

    model_wins: dict[str, dict[str, Any]] = {}
    for wname, wobj in parsed.windows.items():
        if wname not in ("five_hour", "seven_day"):
            model_wins[wname] = {
                "pct": wobj.pct,
                "reset": wobj.reset,
                "status": wobj.status,
                "scope_id": wobj.scope_id,
            }

    common: dict[str, Any] = {
        "account": account,
        "five_hour_pct": fh_pct,
        "five_hour_reset": fh_reset,
        "seven_day_pct": sd_pct,
        "seven_day_reset": sd_reset,
        "representative_claim": claim,
        "overage_status": overage,
        "source": "messages-headers",
        "checked_at": now,
        "token_fp": token_fp,
        "unified_reset": unified_reset,
        "model_windows": model_wins or None,
    }

    if parsed.is_account_quota_rejection:
        return AccountUsage(
            status="LIMITED",
            five_hour_status=fh_stat,
            seven_day_status=sd_stat,
            message=_limit_message(claim, fh_stat, sd_stat),
            retry_until=retry_until,
            **common,
        )

    if parsed.is_model_plan_ineligible:
        reason = parsed.model_signal.reason if parsed.model_signal else "model requires credits"
        return AccountUsage(
            status="OK",
            five_hour_status=fh_stat,
            seven_day_status=sd_stat,
            message=reason,
            **common,
        )

    if parsed.is_model_quota_rejection:
        # Only a model-specific window (e.g. seven_day_fable) was rejected; keep base account OK
        return AccountUsage(
            status="OK",
            five_hour_status=fh_stat or ("allowed" if fh_pct is not None else None),
            seven_day_status=sd_stat or ("allowed" if sd_pct is not None else None),
            message=_limit_message(claim, fh_stat, sd_stat),
            retry_until=retry_until,
            **common,
        )

    if 200 <= http_code < 300:
        return AccountUsage(
            status="OK",
            five_hour_status=fh_stat or "allowed",
            seven_day_status=sd_stat or "allowed",
            message="authenticated",
            **common,
        )

    def _allowed_if_known(stat: str | None, pct: float | None) -> str | None:
        return stat or ("allowed" if pct is not None else None)

    if http_code == 429:
        wait = f"; retry in {int(round(retry_until - now))}s" if retry_until else ""
        return AccountUsage(
            status="OK",
            five_hour_status=_allowed_if_known(fh_stat, fh_pct),
            seven_day_status=_allowed_if_known(sd_stat, sd_pct),
            message=f"HTTP 429 throttled (not a quota cap{wait})",
            retry_until=retry_until,
            **common,
        )

    if has_unified:
        return AccountUsage(
            status="OK",
            five_hour_status=_allowed_if_known(fh_stat, fh_pct),
            seven_day_status=_allowed_if_known(sd_stat, sd_pct),
            message=f"HTTP {http_code} (quota headers ok)",
            **common,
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
        model_windows=model_wins or None,
    )


def fetch_account_usage(
    acc: dict[str, Any],
    *,
    api_base: str | None = None,
    model: str | None = None,
    zero_cost_first: bool = False,
    timeout: int = 12,
) -> AccountUsage:
    """Fetch live 5-hour, 7-day & model-scoped quota utilization for a single account."""
    name = acc["name"]
    cdir = pathlib.Path(acc["config_dir"])
    fp = token_fingerprint(cdir)
    base = api_base or os.environ.get("CLAUDE_HUB_API_BASE") or DEFAULT_API_BASE
    mdl = model or os.environ.get("CLAUDE_HUB_USAGE_MODEL") or DEFAULT_USAGE_MODEL
    now = time.time()

    file_token = read_token_file(cdir)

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
                message=f"No active login — run `claude-hub token {name}` or `{acc.get('command', 'claude')} auth login`",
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
        f"{base.rstrip('/')}/v1/messages?beta=true",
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
            return _parse_unified_headers(name, resp.status, hdrs, body, token_fp=fp, model=mdl)
    except urllib.error.HTTPError as exc:
        hdrs = dict(exc.headers.items()) if exc.headers else {}
        try:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        except OSError:
            body = ""
        return _parse_unified_headers(name, exc.code, hdrs, body, token_fp=fp, model=mdl)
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
    max_age: float | None = None,
    skip_probe: Collection[str] = (),
    previous: Mapping[str, AccountUsage] | None = None,
    zero_cost_first: bool = False,
    api_base: str | None = None,
    timeout: int = 12,
) -> tuple[dict[str, AccountUsage], float]:
    """Fetch usage across all accounts concurrently; returns ``(usage_by_name, elapsed_seconds)``.

    Cache-first when ``max_age`` (or ``use_cache``, meaning 5 minutes) is given: cached entries at
    most that old — typically the router's free header telemetry — are reused, and only stale or
    missing accounts are probed live. Accounts in ``skip_probe`` are never probed; they show their
    newest cached observation of any age (or the one in ``previous``) instead.
    """
    t0 = time.monotonic()
    now = time.time()
    results: dict[str, AccountUsage] = {}
    to_fetch: list[dict[str, Any]] = []
    ttl = max_age if max_age is not None else (USAGE_CACHE_TTL_SECONDS if use_cache else None)
    skip = set(skip_probe)
    cache = load_usage_cache(home) if (ttl is not None or skip) else {}

    for acc in accounts:
        name = acc["name"]
        rec: AccountUsage | None = None
        if cache:
            rec = _record_from_cache_entry(cache.get(name), cur_fp=token_fingerprint(pathlib.Path(acc["config_dir"])))
            if rec is not None:
                rec = apply_elapsed_resets(rec, now=now)
        if rec is not None and ttl is not None and rec.age(now) <= ttl:
            results[name] = rec
            continue
        if name in skip:
            fallback = rec
            prev = (previous or {}).get(name)
            if prev is not None and (fallback is None or prev.checked_at > fallback.checked_at):
                fallback = prev
            if fallback is not None:
                results[name] = fallback if fallback.cached else replace(fallback, cached=True)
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
                results[acc_name] = rec

        fetched_records = [results[a["name"]] for a in to_fetch if a["name"] in results]
        with contextlib.suppress(OSError, TimeoutError):
            update_usage_cache({r.account: r.to_dict() for r in fetched_records}, home=home)
        record_usage_history(fetched_records, home=home)

    return results, round(time.monotonic() - t0, 2)


# ---------------------------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------------------------


def usage_still_relevant(u: AccountUsage | None, *, now: float | None = None) -> bool:
    """Whether a (possibly old) observation should still steer the router's scheduler.

    Quota observations (OK/LIMITED) stay valid for a full weekly cycle (8 days): utilization only
    changes inside a window, :func:`effective_window_state` zeroes windows whose reset has passed
    (or that are older than the window itself), and a LIMITED verdict without any reset expires
    after an hour. Dropping them after a few minutes made idle-but-capped accounts look
    "unprobed (ready)". A REVOKED / KEYCHAIN_MISSING verdict lasts until the token changes
    (callers compare ``token_fp``) or 6 hours; transient errors age out after 10 minutes.
    """
    if u is None:
        return False
    age = u.age(now)
    if u.status in ("OK", "LIMITED"):
        return age <= QUOTA_RELEVANCE_SECONDS
    if u.status in ("REVOKED", "KEYCHAIN_MISSING"):
        return age <= REVOKED_RELEVANCE_SECONDS
    return age <= TRANSIENT_RELEVANCE_SECONDS


def _window_view(
    pct: float | None,
    reset: float | None,
    wstatus: str | None,
    *,
    cur: float,
    age: float,
    length: float,
) -> tuple[float, bool, float | None, bool]:
    """Effective ``(pct, rejected, hours_to_reset, elapsed)`` of one quota window."""
    if reset and cur >= reset:
        return 0.0, False, None, True
    if not reset and age > length:
        return 0.0, False, None, True  # observation older than the window itself: it has reset
    eff = float(pct) if pct is not None else 0.0
    rejected = wstatus == "rejected" or eff >= 100.0
    if rejected and not reset and age > LIMITED_NO_RESET_TTL_SECONDS:
        return 0.0, False, None, True  # capped with no known reset: give it another try after an hour
    hrs = ((reset - cur) / 3600.0) if reset else None
    return eff, rejected, hrs, False


def effective_window_state(
    u: AccountUsage | None,
    *,
    now: float | None = None,
) -> tuple[str, float, float, float | None, float]:
    """Compute effective current status & utilization, honoring already-elapsed reset timestamps.

    Returns ``(status, eff_5h_pct, eff_7d_pct, hrs_to_5h_reset, hrs_to_7d_reset)``.

    * a window whose reset passed counts as 0% used;
    * a window without a reset counts as reset once the observation is older than the window
      (5h / 7 days);
    * a LIMITED record without any usable reset expires 60 minutes after ``checked_at``.
    """
    cur = time.time() if now is None else now
    if u is None:
        return "UNKNOWN", 50.0, 50.0, None, 84.0
    if u.status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return u.status, 100.0, 100.0, None, 168.0

    age = u.age(cur)
    eff_5h, fh_rejected, hrs_5h, _ = _window_view(
        u.five_hour_pct, u.five_hour_reset, u.five_hour_status, cur=cur, age=age, length=FIVE_HOUR_SECONDS
    )
    eff_7d, sd_rejected, hrs_7d_raw, sd_elapsed = _window_view(
        u.seven_day_pct, u.seven_day_reset, u.seven_day_status, cur=cur, age=age, length=SEVEN_DAY_SECONDS
    )
    hrs_7d_idle = 168.0 if sd_elapsed else 84.0
    hrs_7d = max(0.25, hrs_7d_raw) if hrs_7d_raw is not None else hrs_7d_idle

    if fh_rejected or sd_rejected:
        return "LIMITED", eff_5h, eff_7d, hrs_5h, hrs_7d
    if u.status == "LIMITED":
        ar = u.active_reset
        still_limited = (cur < ar) if ar else (age <= LIMITED_NO_RESET_TTL_SECONDS)
        if still_limited:
            return "LIMITED", eff_5h, eff_7d, hrs_5h, hrs_7d
    return "OK", eff_5h, eff_7d, hrs_5h, hrs_7d


def apply_elapsed_resets(u: AccountUsage, *, now: float | None = None) -> AccountUsage:
    """Return ``u`` with windows whose reset already passed shown as reset (0%, allowed).

    A LIMITED observation whose cap has lifted becomes OK. Non-quota statuses are returned as is.
    """
    if u.status not in ("OK", "LIMITED"):
        return u
    cur = time.time() if now is None else now
    age = u.age(cur)
    changes: dict[str, Any] = {}
    _, _, _, fh_elapsed = _window_view(
        u.five_hour_pct, u.five_hour_reset, u.five_hour_status, cur=cur, age=age, length=FIVE_HOUR_SECONDS
    )
    _, _, _, sd_elapsed = _window_view(
        u.seven_day_pct, u.seven_day_reset, u.seven_day_status, cur=cur, age=age, length=SEVEN_DAY_SECONDS
    )
    if fh_elapsed:
        changes.update(
            five_hour_pct=0.0 if u.five_hour_pct is not None else None,
            five_hour_status="allowed" if u.five_hour_status else None,
            five_hour_reset=None,
        )
    if sd_elapsed:
        changes.update(
            seven_day_pct=0.0 if u.seven_day_pct is not None else None,
            seven_day_status="allowed" if u.seven_day_status else None,
            seven_day_reset=None,
        )
    if u.retry_until and cur >= u.retry_until:
        changes["retry_until"] = None
    if u.status == "LIMITED" and effective_window_state(u, now=cur)[0] == "OK":
        changes.update(status="OK", message="quota window reset since last check")
    return replace(u, **changes) if changes else u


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
    if status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return True, f"status={status.lower()}"
    if status == "LIMITED":
        return True, "quota-limited"
    if eff_5h >= threshold:
        return True, f"5h={int(round(eff_5h))}%>={int(round(threshold))}%"
    if eff_7d >= threshold:
        return True, f"7d={int(round(eff_7d))}%>={int(round(threshold))}%"
    return False, ""


def _priority_of(acc: dict[str, Any]) -> int:
    try:
        return int(acc.get("priority", 99))
    except (TypeError, ValueError):
        return 99


def _age_note(u: AccountUsage | None, cur: float) -> str:
    """`` · data 2h old`` for observations older than 30 minutes (empty otherwise)."""
    if u is None or u.checked_at <= 0:
        return ""
    age = u.age(cur)
    if age < 1800:
        return ""
    if age < 3 * 3600:
        return f" · data {int(age // 60)}m old"
    if age < 2 * 86400:
        return f" · data {int(age // 3600)}h old"
    return f" · data {int(age // 86400)}d old"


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
      - ``tier = 2``: healthy & below proactive ``threshold`` on both 5h and 7d (preferred), or no
        usage data at all (``unprobed``; :func:`select_best_account` ranks those after every
        account with data)
      - ``tier = 1``: healthy & between ``threshold`` and 100% with at least
        ``MIN_TIER1_HEADROOM`` left (last resort), or briefly throttled (``retry-after``)
      - ``tier = 0``: ineligible (LIMITED, REVOKED, ERROR, or effectively at the cap)
    """
    cur = time.time() if now is None else now
    status, eff_5h, eff_7d, hrs_5h, hrs_7d = effective_window_state(u, now=cur)
    neg_pri = -_priority_of(acc)

    if status in ("LIMITED", "REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return 0, -1.0, neg_pri, status.lower()
    if status == "UNKNOWN":
        # No observation at all: eligible, but ranked below every known healthy account under
        # every policy (select_best_account sorts known-before-unknown); priority breaks ties.
        return 2, UNKNOWN_SCORE, neg_pri, "unprobed (no usage data)"
    if eff_5h >= 100.0 or eff_7d >= 100.0:
        return 0, -1.0, neg_pri, "at 100% cap"

    note = _age_note(u, cur)
    below_threshold = eff_5h < threshold and eff_7d < threshold
    throttled = bool(u is not None and u.retry_until and cur < u.retry_until)

    if not below_threshold or throttled:
        # Last-resort grace tier: pick the one with most remaining headroom below 100%
        rem = max(0.0, min(100.0 - eff_5h, 100.0 - eff_7d))
        if rem < MIN_TIER1_HEADROOM:
            return 0, -1.0, neg_pri, f"at cap ({rem:.1f}% left)"
        if below_threshold and u is not None and u.retry_until:
            return 1, rem, neg_pri, f"throttled (HTTP 429, retry in {int(u.retry_until - cur)}s){note}"
        return 1, rem, neg_pri, f"near cap ({int(round(rem))}% left before 100%){note}"

    if policy == "priority":
        return 2, float(neg_pri), neg_pri, f"priority #{-neg_pri}{note}"

    if policy == "headroom":
        headroom = 100.0 - max(eff_5h, eff_7d)
        return 2, headroom, neg_pri, f"{int(round(headroom))}% headroom{note}"

    # Default: `smart` — prioritize spending expiring weekly/5h tokens while protecting weekly caps
    rem_5h = max(0.0, threshold - eff_5h)
    rem_7d = max(0.0, threshold - eff_7d)
    eff_rem = min(rem_5h, rem_7d)

    # Weekly burn-to-expiry urgency: % of weekly quota expiring per hour if unspent. It can only be
    # spent as fast as the 5h window allows, so a nearly full 5h window gates it.
    five_h_gate = min(1.0, rem_5h / 20.0)
    u_7d = rem_7d / max(1.0, hrs_7d) * five_h_gate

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
    return 2, round(score, 4), neg_pri, reason + note


def select_best_account(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
    *,
    exclude: set[str] | None = None,
    pool: list[str] | None = None,
    policy: str = DEFAULT_ROUTING_POLICY,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
    min_tier: int = 1,
) -> tuple[dict[str, Any] | None, str]:
    """Select the optimal eligible account according to ``policy``, ``threshold``, and ``pool``.

    ``min_tier=2`` restricts the choice to accounts below ``threshold`` (or without usage data);
    proactive switches use it so they never move a session onto an account that is itself at or
    above the threshold (which would ping-pong between near-cap accounts every turn).
    Accounts with usage data always rank above accounts without any (``unprobed``).
    """
    excluded = exclude or set()
    allowed = set(pool) if pool else None
    floor = max(1, int(min_tier))

    ranked: list[tuple[int, int, float, int, dict[str, Any], str]] = []
    for acc in accounts:
        name = acc["name"]
        if name in excluded:
            continue
        if allowed is not None and name not in allowed:
            continue
        u = usage_map.get(name)
        tier, score, neg_pri, reason = score_account_choice(
            acc,
            u,
            policy=policy,
            threshold=threshold,
            now=now,
        )
        if tier >= floor:
            ranked.append((tier, 0 if u is None else 1, score, neg_pri, acc, reason))

    if not ranked:
        return None, ""
    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    best_acc, reason = ranked[0][4], ranked[0][5]
    return best_acc, reason


def recommend_account(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
    *,
    policy: str = DEFAULT_ROUTING_POLICY,
    threshold: float = DEFAULT_SWITCH_THRESHOLD,
    now: float | None = None,
    min_tier: int = 1,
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
        min_tier=min_tier,
    )
    if best_acc:
        return best_acc, usage_map[best_acc["name"]], None

    limited_resets: list[tuple[float, str]] = []
    for acc in accounts:
        u = usage_map.get(acc["name"])
        if u and u.status == "LIMITED" and u.active_reset and u.active_reset > cur:
            limited_resets.append((u.active_reset, acc["name"]))

    if limited_resets:
        soonest = min(ts for ts, _ in limited_resets)
        names = [n for ts, n in limited_resets if abs(ts - soonest) <= 120]
        return None, None, (names, soonest)

    return None, None, None


# ---------------------------------------------------------------------------------------------
# Local (zero-network) activity summary
# ---------------------------------------------------------------------------------------------


def collect_local_usage_summary(reg: dict[str, Any]) -> dict[str, Any]:
    """Summarize local shared transcripts, tasks, plans, and scratchpad storage (zero API calls).

    Walks the whole scratchpad tree, which can hold hundreds of thousands of files: only call it
    when the local summary was asked for.
    """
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
        join = os.path.join
        lstat = os.lstat
        for root, _, files in os.walk(win_long_path(tmpdir)):
            for fn in files:
                try:
                    scratch_bytes += lstat(join(root, fn)).st_size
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
