"""Live and local Claude Code usage & quota inspection across all accounts."""

from __future__ import annotations

import concurrent.futures
import datetime
import hashlib
import json
import os
import pathlib
import platform
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from claude_hub.auth import token_fingerprint
from claude_hub.paths import atomic_write_text, shared_dir

DEFAULT_API_BASE = "https://api.anthropic.com"
DEFAULT_USAGE_MODEL = "claude-haiku-4-5-20251001"
USAGE_CACHE_TTL_SECONDS = 5 * 60  # 5 minutes
STATUS_CACHE_TTL_SECONDS = 15 * 60  # 15 minutes for `claude-accounts` passive display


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
            five_hour_pct=data.get("five_hour_pct"),
            five_hour_reset=data.get("five_hour_reset"),
            five_hour_status=data.get("five_hour_status"),
            seven_day_pct=data.get("seven_day_pct"),
            seven_day_reset=data.get("seven_day_reset"),
            seven_day_status=data.get("seven_day_status"),
            representative_claim=data.get("representative_claim"),
            overage_status=data.get("overage_status"),
            source=str(data.get("source", "cache")),
            message=str(data.get("message", "")),
            checked_at=float(data.get("checked_at") or 0.0),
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


def invalidate_usage_cache(account: str, home: pathlib.Path | None = None) -> None:
    cache = load_usage_cache(home)
    if account in cache:
        del cache[account]
        save_usage_cache(cache, home)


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


def _read_macos_keychain_token(acc: dict[str, Any]) -> str | None:
    """Read Claude Code's macOS Keychain access token (never logged or returned to callers)."""
    if platform.system() != "Darwin":
        return None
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
        obj = json.loads(raw)
        oauth = obj.get("claudeAiOauth") or {}
        tok = oauth.get("accessToken") or ""
        exp = oauth.get("expiresAt") or 0
        if tok and (not exp or (exp / 1000.0 if exp > 1e12 else exp) > time.time()):
            return str(tok)
    except Exception:
        return None
    return None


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
            "User-Agent": "claude-code/2.1.337",
            "Accept": "application/json",
        },
    )
    now = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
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
    file_token = tf.read_text(encoding="utf-8", errors="ignore").strip() if tf.is_file() else ""

    # Optional zero-cost path: try Keychain `/api/oauth/usage` first when no 1yr token or requested
    if zero_cost_first or not file_token:
        kc_tok = _read_macos_keychain_token(acc)
        if kc_tok:
            res = _fetch_oauth_usage_endpoint(name, kc_tok, api_base=base, token_fp=fp, timeout=timeout)
            if res is not None:
                return res
        if not file_token:
            return AccountUsage(
                account=name,
                status="KEYCHAIN_MISSING",
                source="oauth-usage",
                message=f"No active token — run `claude-hub token {name}` or `{acc['command']} auth login`",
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
            "User-Agent": "claude-code/2.1.337",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = dict(resp.headers.items())
            body = resp.read().decode("utf-8", errors="replace")
            return _parse_unified_headers(name, resp.status, hdrs, body, token_fp=fp)
    except urllib.error.HTTPError as exc:
        hdrs = dict(exc.headers.items()) if exc.headers else {}
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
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
                rec = fut.result()
                results[rec.account] = rec

        cache = load_usage_cache(home)
        for acc in to_fetch:
            rec = results.get(acc["name"])
            if rec:
                cache[rec.account] = rec.to_dict()
        save_usage_cache(cache, home)

    return results, round(time.monotonic() - t0, 2)


def recommend_account(
    accounts: list[dict[str, Any]],
    usage_map: dict[str, AccountUsage],
) -> tuple[dict[str, Any] | None, AccountUsage | None, tuple[list[str], float] | None]:
    """Pick the healthiest account with the most headroom, or return soonest reset if all limited.

    Returns ``(best_account, best_usage, soonest_reset_tuple)``.
    """
    healthy: list[tuple[float, int, dict[str, Any], AccountUsage]] = []
    limited_resets: list[tuple[float, str]] = []

    for acc in accounts:
        u = usage_map.get(acc["name"])
        if not u:
            continue
        if u.status == "OK":
            healthy.append((u.peak_utilization, int(acc.get("priority", 99)), acc, u))
        elif u.status == "LIMITED" and u.active_reset:
            limited_resets.append((u.active_reset, acc["name"]))

    if healthy:
        healthy.sort(key=lambda item: (item[0], item[1]))
        _, _, best_acc, best_u = healthy[0]
        return best_acc, best_u, None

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
        for root, _, files in os.walk(tmpdir):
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
