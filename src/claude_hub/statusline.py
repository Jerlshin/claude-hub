"""Claude Code status line: which account is serving this session, and how much quota is left.

``claude-hub statusline`` is meant to be configured as Claude Code's ``statusLine`` command
(``claude-hub statusline --install`` does that for every profile). It runs on every assistant
message, so it never touches the network and reads only small local files:

* the router's ``routes.json`` (the account a live-switched/failed-over session is really on),
* the shared usage cache the router keeps fresh from response headers (zero tokens),
* the ``rate_limits`` block Claude Code passes on stdin (authoritative for the serving account).

Example output::

    ◆ tekaccel ← default  5h 55% ↻2h10m  7d 95% ↻Fri 14:00  │ 3/5 ready · next default
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import sys
import time
from typing import Any

from claude_hub.paths import atomic_write_text, resolve_home, shared_dir

_OURS_RE = re.compile(r"claude[-_]hub(?:\.exe|\.cmd)?\"?\s+statusline\b")
DEFAULT_THRESHOLD = 96.0

RESET = "\x1b[0m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
CYAN = "\x1b[36m"
MAGENTA = "\x1b[35m"


def _read_json(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _num(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if out == out else None  # drop NaN


def _epoch(val: Any) -> float | None:
    """Accept epoch seconds/milliseconds or an ISO-8601 timestamp."""
    num = _num(val)
    if num is not None:
        return num / 1000.0 if num > 1e12 else num
    if isinstance(val, str) and val:
        try:
            dt = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    return None


def _countdown(reset: float | None, now: float) -> str:
    if not reset:
        return ""
    delta = int(reset - now)
    if delta <= 0:
        return "now"
    if delta < 3600:
        return f"{max(1, delta // 60)}m"
    if delta < 86400:
        return f"{delta // 3600}h{(delta % 3600) // 60:02d}m"
    return datetime.datetime.fromtimestamp(reset).strftime("%a %H:%M")


def _window(pct: float | None, reset: float | None, now: float) -> tuple[float | None, float | None]:
    """A passed reset invalidates a reading. It does not measure zero."""
    if reset and now >= reset:
        return None, None
    return pct, reset


def _color_for(pct: float | None, threshold: float, color: bool) -> str:
    if not color or pct is None:
        return ""
    if pct >= threshold:
        return RED
    if pct >= 75:
        return YELLOW
    return GREEN


def _paint(text: str, code: str, color: bool) -> str:
    return f"{code}{text}{RESET}" if color and code else text


def _active_account(home: pathlib.Path, session_id: str, slot: str, fallback: str) -> tuple[str, str]:
    """Return ``(serving_account, initial_account)`` for this session from the router's routes."""
    routes = _read_json(shared_dir(home) / "router" / "routes.json")
    initial = fallback
    if isinstance(routes, dict):
        slots = routes.get("slots") if isinstance(routes.get("slots"), dict) else {}
        entry = slots.get(slot) if slot else None
        if isinstance(entry, dict):
            initial = str(entry.get("initial_account") or fallback)
        pins = routes.get("session_routes") if isinstance(routes.get("session_routes"), dict) else {}
        if session_id and session_id in pins:
            return str(pins[session_id]), initial
        if isinstance(entry, dict) and entry.get("active_account"):
            return str(entry["active_account"]), initial
    return fallback, initial


def _router_threshold(home: pathlib.Path) -> float:
    cfg = _read_json(shared_dir(home) / "router" / "config.json")
    if isinstance(cfg, dict):
        val = _num(cfg.get("switch_threshold"))
        if val is not None:
            return max(50.0, min(99.0, val))
    return DEFAULT_THRESHOLD


def _usage_from_stdin(payload: dict[str, Any]) -> dict[str, Any] | None:
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return None
    out: dict[str, Any] = {}
    for key, prefix in (("five_hour", "five_hour"), ("seven_day", "seven_day")):
        win = rl.get(key)
        if isinstance(win, dict):
            out[f"{prefix}_pct"] = _num(win.get("used_percentage"))
            out[f"{prefix}_reset"] = _epoch(win.get("resets_at"))
    return out if any(v is not None for v in out.values()) else None


def _eligible(entry: dict[str, Any], threshold: float, now: float) -> bool:
    status = str(entry.get("status") or "")
    if status in ("REVOKED", "KEYCHAIN_MISSING", "ERROR", "TIMEOUT"):
        return False
    fh, _ = _window(_num(entry.get("five_hour_pct")), _epoch(entry.get("five_hour_reset")), now)
    sd, _ = _window(_num(entry.get("seven_day_pct")), _epoch(entry.get("seven_day_reset")), now)
    if status == "LIMITED" and (fh or 0) >= 100 or (sd or 0) >= 100:
        return False
    return (fh or 0) < threshold and (sd or 0) < threshold


def render_statusline(
    payload: dict[str, Any] | None = None,
    *,
    home: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    color: bool = True,
    now: float | None = None,
) -> str:
    """Build the one-line status (pure function of local files + ``payload``; never raises)."""
    payload = payload if isinstance(payload, dict) else {}
    env_map = os.environ if env is None else env
    h = home or resolve_home()
    cur = time.time() if now is None else now
    session_id = str(payload.get("session_id") or env_map.get("CLAUDE_CODE_SESSION_ID") or "")
    slot = str(env_map.get("CLAUDE_HUB_SLOT") or "")
    profile = str(env_map.get("CLAUDE_ACCOUNT_PROFILE") or "")

    reg = _read_json(shared_dir(h) / "accounts.json")
    accounts = [a for a in (reg.get("accounts") or []) if isinstance(a, dict)] if isinstance(reg, dict) else []
    names = [str(a.get("name")) for a in accounts if a.get("name")]
    if not profile:
        profile = "default" if names else ""
    if not profile:
        return "claude-hub: not initialized"

    serving, initial = _active_account(h, session_id, slot, profile) if slot else (profile, profile)
    threshold = _router_threshold(h)
    cache = _read_json(shared_dir(h) / ".usage-cache.json")
    cache = cache if isinstance(cache, dict) else {}

    usage = _usage_from_stdin(payload)
    if usage is None:
        entry = cache.get(serving)
        if isinstance(entry, dict):
            usage = {
                "five_hour_pct": _num(entry.get("five_hour_pct")),
                "five_hour_reset": _epoch(entry.get("five_hour_reset")),
                "seven_day_pct": _num(entry.get("seven_day_pct")),
                "seven_day_reset": _epoch(entry.get("seven_day_reset")),
                "status": entry.get("status"),
                "model_windows": entry.get("model_windows"),
            }

    acct_txt = _paint(serving, BOLD + CYAN, color)
    if initial and initial != serving:
        acct_txt += _paint(f" ← {initial}", DIM, color)
    marker = _paint("◆", MAGENTA, color) if slot else _paint("◇", DIM, color)
    parts = [f"{marker} {acct_txt}"]

    if usage:
        status = str(usage.get("status") or "")
        if status in ("REVOKED", "KEYCHAIN_MISSING"):
            parts.append(_paint(status.lower().replace("_", " "), RED, color))
        for label, key in (("5h", "five_hour"), ("7d", "seven_day")):
            pct, reset = _window(usage.get(f"{key}_pct"), usage.get(f"{key}_reset"), cur)
            if pct is None:
                if usage.get(f"{key}_reset") and usage[f"{key}_reset"] <= cur:
                    parts.append(_paint(f"{label} reset", DIM, color))
                continue
            seg = _paint(f"{label} {int(round(pct))}%", _color_for(pct, threshold, color), color)
            cd = _countdown(reset, cur)
            if cd:
                seg += _paint(f" ↻{cd}", DIM, color)
            parts.append(seg)
    else:
        parts.append(_paint("quota: no data yet", DIM, color))

    pc = payload.get("prompt_cache")
    if isinstance(pc, dict) and pc.get("hit_ratio") is not None:
        hr = _num(pc.get("hit_ratio"))
        if hr is not None:
            parts.append(_paint(f"cache {int(round(hr * 100))}%", DIM, color))

    if len(names) > 1:
        ready = [n for n in names if isinstance(cache.get(n), dict) and _eligible(cache[n], threshold, cur)]
        unknown = [n for n in names if not isinstance(cache.get(n), dict)]
        summary = f"{len(ready)}/{len(names)} ready"
        if unknown:
            summary += f" ({len(unknown)} unseen)"
        others = [n for n in ready if n != serving]
        if others:
            summary += f" · next {others[0]}"
        elif not ready:
            summary = _paint(summary, RED, color)
        parts.append(_paint("│", DIM, color) + " " + summary)
    if not slot:
        parts.append(_paint("(not routed)", DIM, color))
    return "  ".join(parts)


# ---------------------------------------------------------------------------
# Installing into Claude Code profiles
# ---------------------------------------------------------------------------


def _settings_path(config_dir: pathlib.Path) -> pathlib.Path:
    return config_dir / "settings.json"


def is_claude_hub_statusline(command: str) -> bool:
    """True for a statusLine command that claude-hub installed (any install method)."""
    return bool(_OURS_RE.search(command))


def statusline_command(home: pathlib.Path | None = None) -> str:
    from claude_hub.config import detect_hub_command

    argv = detect_hub_command(home)
    quoted = [f'"{a}"' if (" " in a or not a) else a for a in argv]
    return " ".join([*quoted, "statusline"])


def _write_settings(path: pathlib.Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data, indent=2) + "\n", follow_symlinks=True)  # keep links linked


def install_statusline(
    config_dirs: list[pathlib.Path],
    *,
    home: pathlib.Path | None = None,
    force: bool = False,
    uninstall: bool = False,
) -> list[dict[str, str]]:
    """Add (or remove) the claude-hub statusLine in each profile's settings.json.

    An existing statusLine that is not ours is left alone unless ``force`` is set.
    """
    cmd = statusline_command(home)
    results: list[dict[str, str]] = []
    for cdir in config_dirs:
        sp = _settings_path(cdir)
        data = _read_json(sp) if sp.exists() else {}
        if data is None or not isinstance(data, dict):
            results.append({"config_dir": str(cdir), "result": "skipped: settings.json is not valid JSON"})
            continue
        existing = data.get("statusLine")
        ours = isinstance(existing, dict) and is_claude_hub_statusline(str(existing.get("command") or ""))
        if uninstall:
            if ours:
                data.pop("statusLine", None)
                _write_settings(sp, data)
                results.append({"config_dir": str(cdir), "result": "removed"})
            else:
                results.append({"config_dir": str(cdir), "result": "unchanged (not installed)"})
            continue
        if existing and not ours and not force:
            results.append({"config_dir": str(cdir), "result": "skipped: has its own statusLine (use --force)"})
            continue
        new = {"type": "command", "command": cmd, "padding": 0}
        if ours and existing == new:
            results.append({"config_dir": str(cdir), "result": "already installed"})
            continue
        data["statusLine"] = new
        cdir.mkdir(parents=True, exist_ok=True)
        _write_settings(sp, data)
        results.append({"config_dir": str(cdir), "result": "installed"})
    return results


def main(argv: list[str] | None = None) -> int:
    """Entry for ``claude-hub statusline`` when run by Claude Code (reads the JSON payload on stdin)."""
    payload: dict[str, Any] = {}
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            if raw.strip():
                loaded = json.loads(raw)
                if isinstance(loaded, dict):
                    payload = loaded
    except (OSError, ValueError):
        payload = {}
    warning = ""
    if os.environ.get("CLAUDE_ACCOUNT_PROFILE"):
        try:
            from claude_hub.capture import capture
            capture(payload, status=True)
        except Exception:
            warning = " | observation not saved"
    color = not os.environ.get("NO_COLOR")
    try:
        line = render_statusline(payload, color=color)
    except Exception as exc:  # a status line must never crash or print a traceback
        line = f"claude-hub: {type(exc).__name__}"
    sys.stdout.write(line + warning + "\n")
    sys.stdout.flush()
    return 0
