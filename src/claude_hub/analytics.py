"""Comprehensive persistent usage, cost, cache, latency, switch, and efficiency analytics.

Supports all time ranges (today, yesterday, 24h, this-week, prev-week, 7d, month, year,
custom date ranges, all-time), all grouping dimensions (account, model, project, session,
machine, global), versioned API-equivalent USD estimates (clearly labeled as estimates
distinct from subscription billing), prompt-cache efficiency, latency percentiles,
streaming throughput, and capacity forecasting.
"""

from __future__ import annotations

import datetime
import math
import pathlib
import time
from typing import Any

from .cloud_sync import get_sync_daemon_status
from .ledger import database
from .models import PRICING_SOURCE_URL, PRICING_VERSION, estimate_message_cost, lookup_pricing
from .paths import machine_id, resolve_home

VALID_RANGES: tuple[str, ...] = (
    "today",
    "yesterday",
    "24h",
    "week",
    "this-week",
    "prev-week",
    "7d",
    "month",
    "year",
    "all",
)
VALID_GROUPS: tuple[str, ...] = ("account", "model", "project", "session", "machine", "global")


def resolve_time_range(
    range_name: str = "7d",
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    now: float | None = None,
) -> tuple[float | None, float | None, str, str]:
    """Return ``(start_epoch, end_epoch, label, bucket_granularity)`` in UTC."""
    cur = time.time() if now is None else now
    dt_now = datetime.datetime.fromtimestamp(cur, datetime.timezone.utc)
    day_start = dt_now.replace(hour=0, minute=0, second=0, microsecond=0)

    if from_date or to_date:
        start_ep: float | None = None
        end_ep: float | None = None
        if from_date:
            d0 = datetime.date.fromisoformat(from_date)
            start_ep = datetime.datetime(d0.year, d0.month, d0.day, tzinfo=datetime.timezone.utc).timestamp()
        if to_date:
            d1 = datetime.date.fromisoformat(to_date) + datetime.timedelta(days=1)
            end_ep = datetime.datetime(d1.year, d1.month, d1.day, tzinfo=datetime.timezone.utc).timestamp()
        span_days = ((end_ep or cur) - (start_ep or 0.0)) / 86400.0
        gran = "hourly" if span_days <= 2 else ("daily" if span_days <= 90 else "monthly")
        lbl = f"{from_date or 'start'}..{to_date or 'now'}"
        return start_ep, end_ep, lbl, gran

    rn = (range_name or "7d").strip().lower()
    if rn == "today":
        return day_start.timestamp(), cur, "today", "hourly"
    if rn == "yesterday":
        y0 = day_start - datetime.timedelta(days=1)
        return y0.timestamp(), day_start.timestamp(), "yesterday", "hourly"
    if rn == "24h":
        return cur - 86400.0, cur, "last 24h", "hourly"
    if rn in ("week", "this-week"):
        w0 = day_start - datetime.timedelta(days=day_start.weekday())
        return w0.timestamp(), cur, "this week", "daily"
    if rn == "prev-week":
        w1 = day_start - datetime.timedelta(days=day_start.weekday())
        w0 = w1 - datetime.timedelta(days=7)
        return w0.timestamp(), w1.timestamp(), "previous week", "daily"
    if rn == "7d":
        return cur - 7 * 86400.0, cur, "last 7 days", "daily"
    if rn == "month":
        m0 = day_start.replace(day=1)
        return m0.timestamp(), cur, "this month", "daily"
    if rn == "year":
        y0 = day_start.replace(month=1, day=1)
        return y0.timestamp(), cur, "this year", "monthly"
    if rn == "all":
        return None, None, "all time", "monthly"
    raise ValueError(f"Unknown range '{range_name}'. Choose: {', '.join(VALID_RANGES)}")


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * (pct / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_vals[int(k)], 2)
    return round(sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f), 2)


def _where_time(col: str, start: float | None, end: float | None) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append(f"{col} >= ?")
        params.append(start)
    if end is not None:
        clauses.append(f"{col} < ?")
        params.append(end)
    return (" AND ".join(clauses) if clauses else "1=1"), params


def _row_cost(r: Any) -> tuple[float | None, float]:
    """Return ``(actual_est_usd | None, cache_savings_usd)`` for one message row."""
    usd, _ = estimate_message_cost(
        r["model"],
        input_tokens=r["input"],
        output_tokens=r["output"],
        cache_creation_tokens=r["creation"],
        cache_read_tokens=r["reads"],
        cache_5m_tokens=r["cache_5m"],
        cache_1h_tokens=r["cache_1h"],
    )
    savings = 0.0
    pricing, _ = lookup_pricing(r["model"])
    if pricing is not None and r["reads"]:
        reads = max(0, int(r["reads"]))
        savings = reads * pricing.input_per_m * (1.0 - pricing.cache_read_mult) / 1_000_000.0
    return usd, savings


def compute_analytics(
    home: pathlib.Path | None = None,
    *,
    range_name: str = "7d",
    from_date: str | None = None,
    to_date: str | None = None,
    group_by: str = "account",
    scope: str = "global",
    account_filter: str | None = None,
    model_filter: str | None = None,
    machine_filter: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Compute complete durable token, cost, cache, latency, switch, and efficiency analytics.

    ``scope="global"`` merges local + synchronized cross-machine messages and compacted
    ``analytics_daily_rollup`` buckets without double-counting, unifying accounts across
    computers by ``global_account_id``. ``scope="local"`` restricts results to this machine.
    """
    if group_by not in VALID_GROUPS:
        raise ValueError(f"Invalid group '{group_by}'. Choose: {', '.join(VALID_GROUPS)}")
    eff_scope = (scope or "global").strip().lower()
    if eff_scope not in ("global", "local"):
        raise ValueError("Invalid scope. Choose: global or local.")

    h = home or resolve_home()
    local_mid = machine_id(h)
    eff_machine = machine_filter or (local_mid if eff_scope == "local" else None)

    start, end, range_label, gran = resolve_time_range(
        range_name, from_date=from_date, to_date=to_date, now=now
    )

    msg_where, msg_params = _where_time("at", start, end)
    ev_where, ev_params = _where_time("at", start, end)
    sw_where, sw_params = _where_time("at", start, end)

    if model_filter:
        msg_where += " AND lower(coalesce(model, '')) LIKE ?"
        msg_params.append(f"%{model_filter.lower()}%")
        ev_where += " AND lower(coalesce(model, '')) LIKE ?"
        ev_params.append(f"%{model_filter.lower()}%")
    if eff_machine:
        if eff_scope == "local" and not machine_filter:
            # Backward-compatible: pre-v1.0 rows may have NULL machine_id on local machine
            msg_where += " AND (machine_id = ? OR machine_id IS NULL)"
            msg_params.append(eff_machine)
            ev_where += " AND (machine_id = ? OR machine_id IS NULL)"
            ev_params.append(eff_machine)
            sw_where += " AND (machine_id = ? OR machine_id IS NULL)"
            sw_params.append(eff_machine)
        else:
            msg_where += " AND machine_id = ?"
            msg_params.append(eff_machine)
            ev_where += " AND machine_id = ?"
            ev_params.append(eff_machine)
            sw_where += " AND machine_id = ?"
            sw_params.append(eff_machine)

    bucket_fmt = {"hourly": "%Y-%m-%d %H:00", "daily": "%Y-%m-%d", "monthly": "%Y-%m"}[gran]
    start_day = time.strftime("%Y-%m-%d", time.gmtime(start)) if start is not None else None
    end_day = time.strftime("%Y-%m-%d", time.gmtime(end - 0.001)) if end is not None else None

    with database(h, write=False) as db:
        gid_to_slug = {
            str(r["global_account_id"]): str(r["display_slug"])
            for r in db.execute("SELECT global_account_id, display_slug FROM global_accounts")
        }
        prof_to_gid = {
            str(r["local_profile"]): str(r["global_account_id"])
            for r in db.execute("SELECT local_profile, global_account_id FROM account_identities")
        }
        machine_hostnames: dict[str, str] = {}
        for r in db.execute("SELECT machine_id, hostname FROM sync_peers"):
            if r["machine_id"] and r["hostname"]:
                machine_hostnames[str(r["machine_id"])] = str(r["hostname"])
        for r in db.execute("SELECT machine_id, hostname FROM cloud_devices"):
            if r["machine_id"] and r["hostname"]:
                machine_hostnames[str(r["machine_id"])] = str(r["hostname"])

        # Resolve account filter across local profile name, display_slug, and global_account_id
        acct_filter_gids: set[str] = set()
        if account_filter:
            af_low = account_filter.strip().lower()
            if af_low in prof_to_gid:
                acct_filter_gids.add(prof_to_gid[af_low])
            for g, slug in gid_to_slug.items():
                if g.lower() == af_low or slug.lower() == af_low:
                    acct_filter_gids.add(g)
            if acct_filter_gids:
                marks = ",".join("?" for _ in acct_filter_gids)
                msg_where += f" AND (account = ? OR global_account_id IN ({marks}))"
                msg_params.extend([account_filter, *sorted(acct_filter_gids)])
                ev_where += f" AND (account = ? OR global_account_id IN ({marks}))"
                ev_params.extend([account_filter, *sorted(acct_filter_gids)])
                sw_where += (
                    f" AND (from_account = ? OR to_account = ? OR from_global_id IN ({marks}) OR to_global_id IN ({marks}))"
                )
                sw_params.extend([account_filter, account_filter, *sorted(acct_filter_gids), *sorted(acct_filter_gids)])
            else:
                msg_where += " AND account = ?"
                msg_params.append(account_filter)
                ev_where += " AND account = ?"
                ev_params.append(account_filter)
                sw_where += " AND (from_account = ? OR to_account = ?)"
                sw_params.extend([account_filter, account_filter])

        cov = db.execute("SELECT min(at), max(at), count(*) FROM messages").fetchone()
        msg_rows = db.execute(f"SELECT * FROM messages WHERE {msg_where} ORDER BY at ASC", msg_params).fetchall()
        ev_rows = db.execute(f"SELECT * FROM events WHERE {ev_where} ORDER BY at ASC", ev_params).fetchall()
        sw_rows = db.execute(f"SELECT * FROM switches WHERE {sw_where} ORDER BY at ASC", sw_params).fetchall()

        # Fetch compacted daily rollup rows within date window (for historical queries after 90d compaction)
        roll_clauses: list[str] = []
        roll_params: list[Any] = []
        if start_day:
            roll_clauses.append("day >= ?")
            roll_params.append(start_day)
        if end_day:
            roll_clauses.append("day <= ?")
            roll_params.append(end_day)
        if model_filter:
            roll_clauses.append("lower(coalesce(model, '')) LIKE ?")
            roll_params.append(f"%{model_filter.lower()}%")
        if eff_machine:
            roll_clauses.append("machine_id = ?")
            roll_params.append(eff_machine)
        if account_filter:
            if acct_filter_gids:
                marks = ",".join("?" for _ in acct_filter_gids)
                roll_clauses.append(f"global_account_id IN ({marks})")
                roll_params.extend(sorted(acct_filter_gids))
            else:
                roll_clauses.append("global_account_id = ?")
                roll_params.append(account_filter)
        roll_where = " AND ".join(roll_clauses) if roll_clauses else "1=1"
        rollup_rows = db.execute(
            f"SELECT * FROM analytics_daily_rollup WHERE {roll_where} ORDER BY day ASC",
            roll_params,
        ).fetchall()

        cur_t = time.time() if now is None else now
        active_leases = db.execute(
            "SELECT account, machine_id, session, model, until FROM leases WHERE until > ?",
            (cur_t,),
        ).fetchall()
        active_global_res = db.execute(
            "SELECT * FROM global_reservations WHERE state='active' AND expires_at > ?",
            (cur_t,),
        ).fetchall()
        peers = [dict(r) for r in db.execute("SELECT * FROM sync_peers")]
        cloud_devs = [dict(r) for r in db.execute("SELECT * FROM cloud_devices WHERE revoked_at IS NULL")]

    cloud_st = get_sync_daemon_status(h, query_ipc=False)

    # Aggregate messages into totals, grouped breakdown, and time series
    totals = {
        "responses": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_5m_tokens": 0,
        "cache_1h_tokens": 0,
        "cache_read_tokens": 0,
        "total_tokens": 0,
        "thinking_tokens": 0,
        "thinking_observed_responses": 0,
        "priced_responses": 0,
        "unpriced_responses": 0,
        "estimated_api_cost_usd": 0.0,
        "estimated_cache_savings_usd": 0.0,
    }
    groups: dict[str, dict[str, Any]] = {}
    series: dict[str, dict[str, Any]] = {}
    raw_covered_rollup_keys: set[tuple[str, str, str, str]] = set()
    distinct_machines: set[str] = set()

    def _new_bucket(label: str) -> dict[str, Any]:
        return {
            "label": label,
            "responses": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_5m_tokens": 0,
            "cache_1h_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": 0,
            "thinking_tokens": 0,
            "thinking_observed": 0,
            "priced_responses": 0,
            "unpriced_responses": 0,
            "estimated_api_cost_usd": 0.0,
            "estimated_cache_savings_usd": 0.0,
        }

    def _acct_label(account_col: Any, gid_col: Any) -> str:
        gid = str(gid_col or "") or (prof_to_gid.get(str(account_col or ""), "") if account_col else "")
        if gid and gid in gid_to_slug:
            return gid_to_slug[gid]
        return str(account_col or gid or "unknown")

    for r in msg_rows:
        inp = int(r["input"] or 0)
        out = int(r["output"] or 0)
        cre = int(r["creation"] or 0)
        rds = int(r["reads"] or 0)
        c5 = int(r["cache_5m"] or 0)
        c1 = int(r["cache_1h"] or 0)
        thk = int(r["thinking"]) if r["thinking"] is not None else None
        tot = inp + out + cre + rds
        usd, sav = _row_cost(r)
        r_mid = str(r["machine_id"] or "")
        if r_mid:
            distinct_machines.add(r_mid)
        r_gid = str(r["global_account_id"] or "") or (prof_to_gid.get(str(r["account"] or ""), "") if r["account"] else "")
        r_day = time.strftime("%Y-%m-%d", time.gmtime(float(r["at"] or 0.0)))
        raw_covered_rollup_keys.add((r_day, r_gid, str(r["model"] or ""), r_mid))

        if group_by == "global":
            gkey = "global"
        elif group_by == "machine":
            gkey = r_mid or "local"
        elif group_by == "account":
            gkey = _acct_label(r["account"], r["global_account_id"])
        else:
            gkey = str(r[group_by] or "unknown")

        bkey = time.strftime(bucket_fmt, time.gmtime(float(r["at"] or 0.0)))

        for target in (totals, groups.setdefault(gkey, _new_bucket(gkey)), series.setdefault(bkey, _new_bucket(bkey))):
            target["responses"] += 1
            target["input_tokens"] += inp
            target["output_tokens"] += out
            target["cache_creation_tokens"] += cre
            target["cache_5m_tokens"] += c5
            target["cache_1h_tokens"] += c1
            target["cache_read_tokens"] += rds
            target["total_tokens"] += tot
            if thk is not None:
                target["thinking_tokens"] += thk
                if "thinking_observed_responses" in target:
                    target["thinking_observed_responses"] += 1
                else:
                    target["thinking_observed"] += 1
            if usd is not None:
                target["priced_responses"] += 1
                target["estimated_api_cost_usd"] += usd
            else:
                target["unpriced_responses"] += 1
            target["estimated_cache_savings_usd"] += sav

    # Merge compacted daily rollups for historical days where raw messages were compacted away
    rollups_used = 0
    for rr in rollup_rows:
        r_day = str(rr["day"] or "")
        r_gid = str(rr["global_account_id"] or "")
        r_mod = str(rr["model"] or "")
        r_mid = str(rr["machine_id"] or "")
        if (r_day, r_gid, r_mod, r_mid) in raw_covered_rollup_keys:
            continue  # Raw messages already cover this bucket — never double-count!
        rollups_used += 1
        if r_mid:
            distinct_machines.add(r_mid)
        n_resp = int(rr["responses"] or 0)
        inp = int(rr["input_tokens"] or 0)
        out = int(rr["output_tokens"] or 0)
        cre = int(rr["cache_creation"] or 0)
        rds = int(rr["cache_read"] or 0)
        c5 = int(rr["cache_5m"] or 0)
        c1 = int(rr["cache_1h"] or 0)
        thk = int(rr["thinking_tokens"] or 0)
        tot = inp + out + cre + rds
        usd = float(rr["cost_usd"] or 0.0)
        sav = 0.0
        pricing, _ = lookup_pricing(r_mod)
        if pricing is not None and rds > 0:
            sav = rds * pricing.input_per_m * (1.0 - pricing.cache_read_mult) / 1_000_000.0

        if group_by == "global":
            gkey = "global"
        elif group_by == "machine":
            gkey = r_mid or "local"
        elif group_by == "account":
            gkey = gid_to_slug.get(r_gid, r_gid or "unknown")
        elif group_by == "model":
            gkey = r_mod or "unknown"
        elif group_by == "project":
            gkey = str(rr["project_hash"] or "unknown")
        else:
            gkey = "compacted"

        bkey = r_day[:7] if gran == "monthly" else (f"{r_day} 00:00" if gran == "hourly" else r_day)
        for target in (totals, groups.setdefault(gkey, _new_bucket(gkey)), series.setdefault(bkey, _new_bucket(bkey))):
            target["responses"] += n_resp
            target["input_tokens"] += inp
            target["output_tokens"] += out
            target["cache_creation_tokens"] += cre
            target["cache_5m_tokens"] += c5
            target["cache_1h_tokens"] += c1
            target["cache_read_tokens"] += rds
            target["total_tokens"] += tot
            if thk > 0:
                target["thinking_tokens"] += thk
                if "thinking_observed_responses" in target:
                    target["thinking_observed_responses"] += n_resp
                else:
                    target["thinking_observed"] += n_resp
            if usd > 0:
                target["priced_responses"] += n_resp
                target["estimated_api_cost_usd"] += usd
            else:
                target["unpriced_responses"] += n_resp
            target["estimated_cache_savings_usd"] += sav

    def _finalize_bucket(b: dict[str, Any]) -> dict[str, Any]:
        denom = b["input_tokens"] + b["cache_creation_tokens"] + b["cache_read_tokens"]
        b["cache_hit_rate_pct"] = round((b["cache_read_tokens"] / denom) * 100.0, 1) if denom > 0 else None
        b["cache_efficiency_ratio"] = (
            round(b["cache_read_tokens"] / b["cache_creation_tokens"], 2) if b["cache_creation_tokens"] > 0 else None
        )
        b["estimated_api_cost_usd"] = round(b["estimated_api_cost_usd"], 4)
        b["estimated_cache_savings_usd"] = round(b["estimated_cache_savings_usd"], 4)
        return b

    _finalize_bucket(totals)
    breakdown = sorted(
        (_finalize_bucket(v) for v in groups.values()),
        key=lambda x: (x["total_tokens"], x["responses"]),
        reverse=True,
    )
    time_series = [_finalize_bucket(series[k]) for k in sorted(series)]

    # Latency, throughput, failure & request-class statistics from events
    ttfb_vals: list[float] = []
    total_ms_vals: list[float] = []
    tok_s_vals: list[float] = []
    req_total = 0
    req_ok = 0
    failures: dict[str, int] = {}
    by_class: dict[str, int] = {}
    continuity_counts: dict[str, int] = {}
    distinct_sessions: set[str] = set()

    for e in ev_rows:
        oc = str(e["outcome"] or "")
        if e["session"]:
            distinct_sessions.add(str(e["session"]))
        if e["machine_id"]:
            distinct_machines.add(str(e["machine_id"]))
        if e["request_class"]:
            rc = str(e["request_class"])
            by_class[rc] = by_class.get(rc, 0) + 1
        if e["thinking_continuity"]:
            tc = str(e["thinking_continuity"])
            continuity_counts[tc] = continuity_counts.get(tc, 0) + 1
        if oc in ("response", "completed"):
            req_total += 1
            req_ok += 1
        elif oc in (
            "failed",
            "quota",
            "model_quota",
            "model_ineligible",
            "throttled",
            "auth",
            "revoked",
            "expired",
            "overload",
            "network",
            "partial stream",
            "http error",
        ):
            req_total += 1
            failures[oc] = failures.get(oc, 0) + 1
        if e["first_ms"] is not None and float(e["first_ms"]) > 0:
            ttfb_vals.append(float(e["first_ms"]))
        if e["total_ms"] is not None and float(e["total_ms"]) > 0:
            total_ms_vals.append(float(e["total_ms"]))
        if e["output_tok_s"] is not None and float(e["output_tok_s"]) > 0:
            tok_s_vals.append(float(e["output_tok_s"]))

    ttfb_vals.sort()
    total_ms_vals.sort()
    tok_s_vals.sort()

    # Switch telemetry
    sw_triggers: dict[str, int] = {}
    recovery_vals: list[float] = []
    for sw in sw_rows:
        tr = str(sw["trigger"] or "manual")
        sw_triggers[tr] = sw_triggers.get(tr, 0) + 1
        if sw["recovery_ms"] is not None and float(sw["recovery_ms"]) >= 0:
            recovery_vals.append(float(sw["recovery_ms"]))
    recovery_vals.sort()

    return {
        "range": {
            "name": range_label,
            "start_epoch": start,
            "end_epoch": end,
            "granularity": gran,
        },
        "scope": eff_scope,
        "group_by": group_by,
        "machine_labels": machine_hostnames,
        "rollups_merged": rollups_used,
        "coverage_utc_epoch": [cov[0], cov[1]] if cov else [None, None],
        "total_retained_messages": int(cov[2]) if cov else 0,
        "pricing": {
            "version": PRICING_VERSION,
            "source": PRICING_SOURCE_URL,
            "note": "API-equivalent estimate only (distinct from subscription charges); unpriced models excluded.",
        },
        "totals": totals,
        "breakdown": breakdown,
        "time_series": time_series,
        "requests": {
            "total": req_total,
            "succeeded": req_ok,
            "failed": req_total - req_ok,
            "failure_rate_pct": round(((req_total - req_ok) / req_total) * 100.0, 2) if req_total else 0.0,
            "failures_by_kind": failures,
            "by_class": by_class,
            "thinking_continuity": continuity_counts,
            "distinct_sessions": len(distinct_sessions),
            "distinct_machines": max(1, len(distinct_machines)) if (msg_rows or ev_rows or rollups_used) else 0,
            "active_leases": len(active_leases),
            "active_global_reservations": len(active_global_res),
        },
        "latency_ms": {
            "ttfb_samples": len(ttfb_vals),
            "ttfb_p50": _percentile(ttfb_vals, 50),
            "ttfb_p90": _percentile(ttfb_vals, 90),
            "ttfb_p95": _percentile(ttfb_vals, 95),
            "ttfb_p99": _percentile(ttfb_vals, 99),
            "total_samples": len(total_ms_vals),
            "total_p50": _percentile(total_ms_vals, 50),
            "total_p95": _percentile(total_ms_vals, 95),
            "total_p99": _percentile(total_ms_vals, 99),
            "throughput_tok_s_p50": _percentile(tok_s_vals, 50),
            "throughput_tok_s_p95": _percentile(tok_s_vals, 95),
            "measurement_note": "Latency & throughput measured passively on routed requests only.",
        },
        "switches": {
            "total": len(sw_rows),
            "by_trigger": sw_triggers,
            "recovery_ms_p50": _percentile(recovery_vals, 50),
            "recovery_ms_p95": _percentile(recovery_vals, 95),
        },
        "sync_peers_count": max(len(peers), len(cloud_devs)),
        "cloud_sync": {
            "configured": bool(cloud_st.get("configured")),
            "connected": bool(cloud_st.get("connected")),
            "stale": bool(cloud_st.get("configured") and not cloud_st.get("connected")),
            "state": cloud_st.get("state"),
            "last_sync_at": cloud_st.get("last_sync_at"),
            "devices_connected": cloud_st.get("devices_connected", 0),
            "devices_total": cloud_st.get("devices_total", 0),
        },
    }


def forecast_account_runway(
    home: pathlib.Path | None = None,
    *,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Forecast per-account time-to-exhaustion and utilization efficiency from SQLite quota samples."""
    h = home or resolve_home()
    cur = time.time() if now is None else now
    out: list[dict[str, Any]] = []
    with database(h, write=False) as db:
        rows = db.execute(
            "SELECT * FROM windows WHERE name IN ('five_hour', 'seven_day', 'seven_day_fable') ORDER BY account, name"
        ).fetchall()
        by_acct: dict[str, dict[str, Any]] = {}
        for r in rows:
            acct = str(r["account"])
            entry = by_acct.setdefault(acct, {"account": acct, "windows": {}})
            pct = float(r["pct"]) if r["pct"] is not None else None
            resets = float(r["resets"]) if r["resets"] is not None else None
            burn = float(r["burn_rate"]) if r["burn_rate"] is not None else None
            eta_h: float | None = None
            if pct is not None and burn is not None and burn > 0.05 and pct < 100.0:
                eta_h = round((100.0 - pct) / burn, 2)
            hrs_to_reset = round(max(0.0, (resets - cur) / 3600.0), 2) if resets and resets > cur else None
            projected_at_reset: float | None = None
            if pct is not None and burn is not None and hrs_to_reset is not None:
                projected_at_reset = round(min(100.0, pct + burn * hrs_to_reset), 1)
            entry["windows"][r["name"]] = {
                "pct": pct,
                "burn_rate_per_h": round(burn, 2) if burn is not None else None,
                "hours_to_exhaustion": eta_h,
                "hours_to_reset": hrs_to_reset,
                "projected_pct_at_reset": projected_at_reset,
                "will_exhaust_before_reset": bool(
                    eta_h is not None and hrs_to_reset is not None and eta_h < hrs_to_reset
                ),
            }
        out = sorted(by_acct.values(), key=lambda x: x["account"])
    return out
