"""Native launch decisions. Only a real launch reserves capacity."""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import time
from collections import Counter
from pathlib import Path

from .auth import (
    get_cached_probe,
    keychain_item_exists,
    keychain_service_name,
    read_token_meta,
    token_fingerprint,
)
from .errors import NoEligibleAccountError
from .ledger import acquire_lease, database, event, upsert_window
from .paths import machine_id
from .usage import _opt_float, _parse_epoch, load_usage_cache

BASE = ("five_hour", "seven_day")
FRESH = 900


def requested_model(args):
    for i, arg in reversed(list(enumerate(args or []))):
        if arg == "--model" and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith("--model="):
            return arg.split("=", 1)[1]
    return ""


def credential(acc, now):
    """Only native Claude can verify membership and renew grants."""
    path = Path(acc["config_dir"])
    name = acc["name"]
    setup = token_fingerprint(path)
    if setup and os.getenv("CLAUDE_AUTH_MODE", "").lower() not in ("keychain", "login"):
        exp = read_token_meta(path).get("approx_expires")
        try:
            if (
                exp
                and datetime.date.fromisoformat(exp)
                < datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
            ):
                return "setup", setup, f"past estimated expiry, run claude-hub token {name}"
        except ValueError:
            pass
        return "setup", setup, ""
    action = f"run claude-hub launch {name} --login auth login"
    creds = path / ".credentials.json"
    if creds.is_file():
        try:
            data = json.loads(creds.read_text(encoding="utf-8"))["claudeAiOauth"]
            exp = _parse_epoch(data.get("expiresAt"))
            if data.get("refreshToken"):
                return "native renewal", "", ""
            if data.get("accessToken") and (not exp or exp > now):
                return "native access", "", ""
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            pass
        return "native expired or unreadable", "", action
    service = keychain_service_name(path, export_config_dir=acc.get("export_config_dir", True))
    if keychain_item_exists(service):
        return "native keychain", "", ""
    return "missing", "", action


def observe(db, name, generation, limits, now):
    """Partial payloads change only the windows actually supplied."""
    for key, item in limits.items():
        if not re.fullmatch(
            r"five_hour|seven_day(?:_[a-z0-9_-]{1,32})?|spend_limit", key
        ) or not isinstance(item, dict):
            continue
        pct = _opt_float(item.get("used_percentage"))
        reset = _parse_epoch(item.get("resets_at"))
        unavailable = item.get("applicable") is False
        if item.get("status") == "rejected":
            pct = 100
        if not unavailable and (pct is None or pct < 0):
            continue
        prev = db.execute(
            "SELECT * FROM windows WHERE account=? AND name=? AND generation=?",
            (name, key, generation),
        ).fetchone()
        delta = 0
        if prev and prev["generation"] == generation:
            if prev["seen"] > now:
                continue
            if (
                prev["resets"] == reset
                and pct is not None
                and prev["pct"] is not None
                and now - prev["seen"] <= FRESH
            ):
                delta = max(0, pct - prev["pct"]) if pct != prev["pct"] else prev["delta"]
        upsert_window(
            db,
            account=name,
            name=key,
            generation=generation,
            pct=pct,
            resets=reset,
            seen=now,
            source="native statusline",
            delta=delta,
            unavailable=unavailable,
            status=item.get("status"),
        )


def window(key, pct, reset, seen, source, model, now, delta=0, unavailable=False):
    family = key.removeprefix("seven_day_") if key.startswith("seven_day_") else None
    applies = not family or family in re.split(r"[^a-z0-9]+", model.lower())
    if unavailable:
        state = "unavailable"
    elif reset and reset <= now:
        state = "reset"
    elif pct is None:
        state = "unknown"
    elif pct >= 100:
        state = "exhausted"
    elif not seen or not 0 <= now - seen <= FRESH:
        state = "stale"
    else:
        state = "fresh"
    return dict(
        window=key,
        scope=family or ("shared" if key == "spend_limit" else "account"),
        applies=applies and not unavailable,
        used=pct,
        reset=reset,
        observed=seen or None,
        source=source,
        state=state,
        freshness="unknown" if not seen else "fresh" if 0 <= now - seen <= FRESH else "stale",
        delta=delta if state == "fresh" else 0,
    )


def evaluate(
    name, windows, *, now, threshold=96, policy="smart", busy=0, warm=False, blocked="", retry=None
):
    relevant = [w for w in windows if w["applies"]]
    observed = [w for w in relevant if w["state"] in ("fresh", "stale", "exhausted")]
    fresh = sum(w["state"] == "fresh" for w in relevant)
    reserve = 3 * busy + max((min(w["delta"], 10) for w in observed), default=0)
    reasons = [blocked] if blocked else []
    deadlines = []
    if retry and retry > now:
        reasons.append("retry-after")
        deadlines.append(retry)
    for w in observed:
        if w["used"] + reserve >= threshold:
            reasons.append(f"{w['window']} {w['state']} {w['used']:g}% + {reserve:g} reserved")
            deadlines.append(w["reset"])
    used = max((w["used"] for w in observed), default=0)
    headroom = threshold - used - reserve
    weekly = [
        w
        for w in observed
        if w["window"].startswith("seven_day") and w["reset"] and w["state"] == "fresh"
    ]
    hours = min(((w["reset"] - now) / 3600 for w in weekly), default=None)
    certainty = 2 if fresh and fresh == len(relevant) else 1 if fresh else 0
    score = headroom
    if policy == "smart":
        score += (360 / max(1, hours) if hours else 0) * min(1, max(0, headroom) / 15)
        score += 6 if warm else 0
        score -= 10 * busy
    if policy == "priority":
        score = 0
    note = f"{policy}, {busy} pending, {reserve:g}pp reserve"
    if certainty == 2 and not reasons:
        note += f", {headroom:g}pp to ceiling"
    if hours is not None:
        note += f", weekly reset in {hours:.1f}h"
    if certainty < 2:
        note += ", uncertain quota"
    if warm:
        note += ", previous profile"
    return dict(
        account=name,
        eligible=not reasons,
        reason=", ".join(reasons) or note,
        ready_at=max(deadlines) if not blocked and deadlines and all(deadlines) else None,
        windows=windows,
        pending=busy,
        reserve=reserve,
        usable_points=round(headroom, 1) if certainty == 2 and not reasons else None,
        rank=[certainty, round(score, 3)],
        threshold=threshold,
    )


def decide(
    accounts,
    home,
    *,
    model="",
    policy="smart",
    threshold=96,
    now=None,
    reserve=False,
    session=None,
    extra_busy=None,
    project=None,
):
    now = time.time() if now is None else now
    if not math.isfinite(threshold) or not 50 <= threshold <= 99:
        raise ValueError("Choose a threshold between 50 and 99.")
    profiles = {a["name"]: credential(a, now) for a in accounts}
    cache = load_usage_cache(home)
    rows = []
    with database(home, write=reserve) as db:
        if not model and session:
            previous = db.execute(
                "SELECT model FROM events WHERE session=? AND model IS NOT NULL AND outcome IN ('status','completed','failed') ORDER BY id DESC LIMIT 1",
                (session,),
            ).fetchone()
            if previous:
                model = previous[0]
        busy = Counter(extra_busy or {})
        busy.update(r[0] for r in db.execute("SELECT account FROM leases WHERE until>?", (now,)))
        busy.update(
            r[0]
            for r in db.execute(
                """SELECT account FROM events WHERE id IN
            (SELECT max(id) FROM events WHERE session IS NOT NULL AND outcome IN
            ('started','completed','cancelled','failed') AND at>? GROUP BY session)
            AND outcome='started'""",
                (now - 3600,),
            )
        )
        last = db.execute(
            "SELECT account FROM events WHERE session=? AND account IS NOT NULL ORDER BY id DESC LIMIT 1",
            (session,),
        ).fetchone()
        for a in accounts:
            name = a["name"]
            kind, fp, blocked = profiles[name]
            data = cache.get(name, {})
            if data.get("token_fp", "") != fp:
                data = {}
            if data.get("source") == "native statusline":
                data = {}  # the compatibility cache cannot timestamp partial windows independently
            seen = _opt_float(data.get("checked_at")) or 0
            claim = str(data.get("representative_claim") or "")
            by_key = {}
            for key in BASE:
                pct = _opt_float(data.get(key + "_pct"))
                reset = _opt_float(data.get(key + "_reset"))
                if data.get(key + "_status") == "rejected":
                    pct = 100
                by_key[key] = window(
                    key,
                    pct,
                    reset,
                    seen,
                    data.get("source", "legacy" if data else None),
                    model,
                    now,
                )
            if data.get("status") == "LIMITED" and not any(
                w["used"] is not None and w["used"] >= 100 for w in by_key.values()
            ):
                key = claim if re.fullmatch("seven_day_[a-z0-9_-]+", claim) else "limit"
                reset = _opt_float(data.get("unified_reset")) or by_key.get(claim, {}).get("reset")
                by_key[key] = window(key, 100, reset, seen, "legacy", model, now)
            for r in db.execute(
                "SELECT * FROM windows WHERE account=? AND generation=?", (name, fp)
            ):
                key = r["name"]
                if key == "auth":
                    blocked = (
                        f"run claude-hub token {name}"
                        if fp
                        else f"run claude-hub launch {name} --login auth login"
                    )
                    continue
                if r["seen"] >= (by_key.get(key, {}).get("observed") or 0):
                    by_key[key] = window(
                        key,
                        r["pct"],
                        r["resets"],
                        r["seen"],
                        r["source"],
                        model,
                        now,
                        r["delta"],
                        r["unavailable"],
                    )
            if a.get("five_hour_applicable") is False and by_key["five_hour"]["state"] == "unknown":
                by_key["five_hour"] = window(
                    "five_hour", None, None, 0, "profile", model, now, unavailable=True
                )
            seen = max([seen] + [w["observed"] or 0 for w in by_key.values()])
            probe = get_cached_probe(name, Path(a["config_dir"]), home=home, now=now)
            if probe and probe.token_fp == fp and probe.status != "OK" and probe.probed_at >= seen:
                blocked = blocked or f"probe {probe.status}"
            if data.get("status") == "REVOKED":
                blocked = (
                    f"run claude-hub token {name}"
                    if fp
                    else f"run claude-hub launch {name} --login auth login"
                )
            row = evaluate(
                name,
                list(by_key.values()),
                now=now,
                threshold=threshold,
                policy=policy,
                busy=busy[name],
                warm=bool(last and last[0] == name),
                blocked=blocked,
                retry=_opt_float(data.get("retry_until")),
            )
            row["credential"] = kind
            row["blocked"] = blocked or None
            row["retry_until"] = _opt_float(data.get("retry_until"))
            row["rank"].append(-int(a.get("priority", 99)))
            rows.append(row)
        best = max((r for r in rows if r["eligible"]), key=lambda r: r["rank"], default=None)
        if reserve:
            db.execute("DELETE FROM leases WHERE until<=?", (now,))
            if best:
                acquire_lease(
                    db,
                    account=best["account"],
                    ttl=30.0,
                    session=session,
                    model=model or None,
                    machine=machine_id(home),
                    now=now,
                )
                event(
                    db,
                    "selected",
                    account=best["account"],
                    session=session,
                    project=project,
                    model=model or None,
                    reason=best["reason"],
                    machine=machine_id(home),
                    now=now,
                )
            else:
                event(
                    db,
                    "unavailable",
                    session=session,
                    project=project,
                    model=model or None,
                    reason=" / ".join(r["account"] + " " + r["reason"] for r in rows),
                    machine=machine_id(home),
                    now=now,
                )
    return dict(
        model=model or None,
        accounts=rows,
        selected=best and best["account"],
        reason=best and best["reason"],
        ready_at=min((r["ready_at"] for r in rows if r["ready_at"]), default=None),
    )


class Unavailable(NoEligibleAccountError):
    def __init__(self, result):
        self.result = result
        when = result["ready_at"]
        stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(when)) if when else "unknown"
        super().__init__(
            "No eligible profile. Earliest known reset "
            + stamp
            + ". "
            + " / ".join(r["account"] + " " + r["reason"] for r in result["accounts"]),
            details=result if isinstance(result, dict) else None,
        )
