"""Interactive 6-tab terminal dashboard for Claude Hub.

Built on pure ANSI + Unicode (with full ASCII and NO_COLOR fallback) and single-write
alternate-screen double buffering so the interface stays crisp and responsive from
40-column panes up to ultrawide monitors while routing, SQLite writes, and sync run.
"""

from __future__ import annotations

import dataclasses
import pathlib
import shutil
import sys
import textwrap
import time
from typing import Any

from .admission import decide
from .analytics import VALID_GROUPS, VALID_RANGES, compute_analytics, forecast_account_runway
from .auth import audit_all_accounts_auth
from .cloud_sync import (
    flush_sync_daemon,
    get_sync_daemon_status,
    is_cloud_sync_configured,
    sync_now_http,
)
from .compat import console_keys_poll
from .config import load_registry
from .identity import inspect_identity_diagnostics
from .ledger import active_global_reservations, database, list_cloud_devices
from .machine_sync import sync_now, sync_status
from .paths import resolve_home, short_path
from .router import get_router_status, load_router_config, query_router_routes, router_request
from .sessions import collect_sessions, format_live_children_badge, format_tasks_plain
from .ui import (
    Theme,
    elide_path,
    fit_lines,
    format_duration,
    format_ms,
    format_tokens,
    format_usd,
    horizontal_bar_chart,
    pad_cell,
    should_use_ascii,
    should_use_color,
    truncate_text,
    vertical_bar_chart,
)
from .usage import (
    AccountUsage,
    compute_fleet_summary,
    format_countdown,
    get_cached_usage,
)

TUI_TABS: tuple[str, ...] = (
    "Overview",
    "Accounts",
    "Sessions",
    "Analytics",
    "Timeline",
    "Sync & Health",
)

ANALYTICS_RANGES: tuple[str, ...] = tuple(r for r in VALID_RANGES if r != "this-week")
ANALYTICS_GROUPS: tuple[str, ...] = tuple(g for g in VALID_GROUPS if g != "global")
ANALYTICS_METRICS: tuple[str, ...] = ("tokens", "cost", "requests")


def _clean(text: Any) -> str:
    return "".join(c if c.isprintable() else " " for c in str(text))


def _stamp(ts: float | None, *, short: bool = False) -> str:
    if not ts:
        return "·"
    fmt = "%m-%d %H:%M:%S" if short else "%Y-%m-%d %H:%M:%S"
    return time.strftime(fmt, time.localtime(float(ts)))


@dataclasses.dataclass
class TuiState:
    tab: int = 0
    index: int = 0
    scroll: int = 0
    detail: bool = False
    filtering: bool = False
    query: str = ""
    help_overlay: bool = False
    paused: bool = False
    refresh_interval: float = 5.0
    range_idx: int = ANALYTICS_RANGES.index("7d")
    group_idx: int = 0  # account
    metric_idx: int = 0  # tokens
    analytics_scope: str = "global"  # global | local
    model_filter: str = ""
    status_msg: str = ""
    status_msg_until: float = 0.0
    last_refresh_at: float = 0.0

    @property
    def range_name(self) -> str:
        return ANALYTICS_RANGES[self.range_idx % len(ANALYTICS_RANGES)]

    @property
    def group_by(self) -> str:
        return ANALYTICS_GROUPS[self.group_idx % len(ANALYTICS_GROUPS)]

    @property
    def metric(self) -> str:
        return ANALYTICS_METRICS[self.metric_idx % len(ANALYTICS_METRICS)]

    def toast(self, msg: str, duration: float = 4.0) -> None:
        self.status_msg = msg
        self.status_msg_until = time.monotonic() + duration


def load_tui_data(
    home: Any = None,
    *,
    range_name: str = "7d",
    group_by: str = "account",
    scope: str = "global",
    model: str = "",
) -> dict[str, Any]:
    """Assemble a fresh, passive read-only snapshot for all 6 TUI tabs (0 LLM tokens, 0 cloud polling)."""
    h = resolve_home() if home is None else home
    reg = load_registry(h)
    accounts = sorted(reg.get("accounts") or [], key=lambda a: a.get("priority", 99))
    rcfg = load_router_config(h)
    router_st = get_router_status(h)
    routes = query_router_routes(h) if router_st.get("running") else {}

    capacity = decide(
        accounts,
        h,
        model=model,
        policy=str(rcfg.get("policy", "smart")),
        threshold=float(rcfg.get("switch_threshold", 96.0)),
    )

    usage_map: dict[str, AccountUsage] = {}
    for acc in accounts:
        u = get_cached_usage(acc["name"], pathlib.Path(acc["config_dir"]), home=h)
        if u is None:
            u = AccountUsage(account=acc["name"], status="UNVERIFIED", message="passive (no observations yet)")
        usage_map[acc["name"]] = u
    fleet = compute_fleet_summary(accounts, usage_map)

    sessions = collect_sessions(reg, home=h, include_children=True)
    sessions.sort(
        key=lambda s: (bool(s.get("bg_live") or s.get("fg_live")), float(s.get("updated_at") or 0.0)),
        reverse=True,
    )

    auth_audits, _contamination = audit_all_accounts_auth(reg, home=h)
    auth_by_acct = {a.account: a for a in auth_audits}
    identity_diag = inspect_identity_diagnostics(reg, home=h)
    ident_by_acct = {i["local_profile"]: i for i in identity_diag.get("local_identities") or []}

    forecasts = {f["account"]: f["windows"] for f in forecast_account_runway(h)}
    analytics = compute_analytics(h, range_name=range_name, group_by=group_by, scope=scope)
    today_stats = (
        analytics
        if (range_name == "today" and scope == "global")
        else compute_analytics(h, range_name="today", group_by="global", scope=scope)
    )
    sync_st = sync_status(h)
    cloud_st = get_sync_daemon_status(h, query_ipc=False)

    with database(h, write=False) as db:
        switches = [
            dict(r)
            for r in db.execute("SELECT * FROM switches ORDER BY at DESC LIMIT 120")
        ]
        events = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM events WHERE outcome!='status' ORDER BY at DESC LIMIT 120"
            )
        ]
        caps_rows = [dict(r) for r in db.execute("SELECT * FROM model_capabilities")]
        win_rows = [dict(r) for r in db.execute("SELECT * FROM windows")]
        cloud_devs = list_cloud_devices(db)
        global_res = active_global_reservations(db)
        gid_to_slug = {
            str(r["global_account_id"]): str(r["display_slug"])
            for r in db.execute("SELECT global_account_id, display_slug FROM global_accounts")
        }

    res_by_gid: dict[str, int] = {}
    for gr in global_res:
        gid = str(gr.get("global_account_id") or "")
        if gid:
            res_by_gid[gid] = res_by_gid.get(gid, 0) + 1

    caps_by_acct: dict[str, list[dict[str, Any]]] = {}
    for c in caps_rows:
        caps_by_acct.setdefault(str(c["account"]), []).append(c)

    wins_by_acct: dict[str, dict[str, dict[str, Any]]] = {}
    for w in win_rows:
        wins_by_acct.setdefault(str(w["account"]), {})[str(w["name"])] = w

    # Unified timeline combining switches & notable events chronologically
    timeline: list[dict[str, Any]] = []
    for sw in switches:
        timeline.append(
            {
                "kind": "switch",
                "at": float(sw.get("at") or 0.0),
                "account": f"{sw.get('from_account') or '?'}->{sw.get('to_account') or '?'}",
                "summary": f"switch ({sw.get('trigger') or 'auto'}) {sw.get('reason') or ''}".strip(),
                "detail": sw,
            }
        )
    for ev in events:
        oc = str(ev.get("outcome") or "")
        timeline.append(
            {
                "kind": "event",
                "at": float(ev.get("at") or 0.0),
                "account": str(ev.get("account") or "?"),
                "summary": f"{oc} {ev.get('model') or ''} {ev.get('reason') or ''}".strip(),
                "detail": ev,
            }
        )
    timeline.sort(key=lambda x: x["at"], reverse=True)

    # Enriched account rows for Tab 2
    cap_by_acct = {r["account"]: r for r in capacity.get("accounts") or []}
    acct_rows: list[dict[str, Any]] = []
    circuits = (router_st.get("circuits") or {}) if isinstance(router_st, dict) else {}
    for acc in accounts:
        name = acc["name"]
        u = usage_map[name]
        cap = cap_by_acct.get(name, {})
        au = auth_by_acct.get(name)
        fw = forecasts.get(name, {})
        wmap = wins_by_acct.get(name, {})
        fable_w = wmap.get("seven_day_fable")
        ident = ident_by_acct.get(name) or {}
        gid = ident.get("global_account_id")
        acct_rows.append(
            {
                "account": name,
                "email": acc.get("email", ""),
                "priority": acc.get("priority", 99),
                "aliases": acc.get("aliases") or [],
                "global_account_id": gid,
                "global_slug": ident.get("display_slug") or name,
                "verification_level": ident.get("verification_level") or "unverified",
                "global_reservations": res_by_gid.get(str(gid or ""), 0),
                "usage": u,
                "eligible": bool(cap.get("eligible", False)),
                "reason": str(cap.get("reason") or ""),
                "threshold": cap.get("threshold"),
                "pending": int(cap.get("pending") or 0),
                "auth_health": au.state if au else "UNKNOWN",
                "auth_source": au.auth_kind if au else "unknown",
                "auth_expires": au.expires_at if au else None,
                "auth_warnings": list(au.issues) if au else [],
                "contaminated": bool(au and au.state == "CONTAMINATED"),
                "circuit": circuits.get(name),
                "forecast": fw,
                "fable_window": fable_w,
                "capabilities": caps_by_acct.get(name, []),
                "windows": wmap,
            }
        )

    return {
        "home": h,
        "loaded_at": time.time(),
        "reg": reg,
        "rcfg": rcfg,
        "router": router_st,
        "routes": routes,
        "capacity": capacity,
        "fleet": fleet,
        "accounts": acct_rows,
        "sessions": sessions,
        "analytics": analytics,
        "today": today_stats,
        "timeline": timeline[:150],
        "sync": sync_st,
        "cloud_sync": cloud_st,
        "cloud_devices": cloud_devs,
        "global_reservations": global_res,
        "gid_to_slug": gid_to_slug,
        "identity": identity_diag,
    }


def _tab_items(tab: int, data: dict[str, Any], query: str) -> list[Any]:
    q = query.strip().lower()
    if tab == 0:
        items = list(data["timeline"][:15])
    elif tab == 1:
        items = list(data["accounts"])
    elif tab == 2:
        items = list(data["sessions"])
    elif tab == 3:
        items = list(data["analytics"]["breakdown"])
    elif tab == 4:
        items = list(data["timeline"])
    else:
        cdevs = list(data.get("cloud_devices") or [])
        peers = list(data["sync"].get("peers") or [])
        items = cdevs if cdevs else peers
    if not q:
        return items
    return [it for it in items if q in str(it).lower()]


def _render_header_bar(theme: Theme, state: TuiState, data: dict[str, Any], width: int) -> list[str]:
    tab_chunks: list[str] = []
    for idx, label in enumerate(TUI_TABS):
        short_lbl = label.split()[0] if width < 78 else label
        txt = f"{idx + 1}:{short_lbl}"
        if idx == state.tab:
            tab_chunks.append(theme.reverse(f" {txt} ") if theme.color else f"[{txt}]")
        else:
            tab_chunks.append(theme.dim(f" {txt} "))
    tab_line = "".join(tab_chunks)

    router_st = data["router"]
    if router_st.get("running"):
        r_badge = theme.green(f"{theme.bolt}router:{router_st.get('port')}")
    else:
        r_badge = theme.dim("router:standby")
    cs = data.get("cloud_sync") or {}
    if cs.get("configured"):
        if cs.get("connected"):
            rtt = f" {cs['rtt_ms']:.0f}ms" if cs.get("rtt_ms") is not None else ""
            c_badge = theme.green(f"cloud:live{rtt}")
        elif cs.get("state") == "revoked":
            c_badge = theme.red("cloud:revoked")
        else:
            c_badge = theme.yellow(f"cloud:{cs.get('state', 'offline')}")
    else:
        c_badge = theme.dim("cloud:off")
    pause_badge = theme.yellow("PAUSED") if state.paused else theme.dim(f"{int(state.refresh_interval)}s")
    top_line = f"{theme.cyan_bold('claude-hub')}  {r_badge}  {c_badge}  {pause_badge}"
    if state.query or state.filtering:
        top_line += f"  {theme.yellow('/' + state.query + ('_' if state.filtering else ''))}"

    return [top_line, tab_line, theme.dim(theme.hrule * width)]


def _render_overview(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    lines: list[str] = []
    fleet = data["fleet"]
    cap = data["capacity"]
    today = data["today"]["totals"]
    sync_st = data["sync"]
    bar_w = max(10, min(32, width - 38))

    # Fleet KPI strip
    live_n = sum(1 for s in data["sessions"] if s.get("bg_live") or s.get("fg_live"))
    routed_n = sum(1 for s in data["sessions"] if (s.get("bg_live") or s.get("fg_live")) and s.get("routed"))
    sel = cap.get("selected") or "none"
    sel_styled = theme.green_bold(sel) if sel != "none" else theme.red_bold("none")

    lines.append(
        f"  {theme.bold('Next:')} {sel_styled}  "
        f"{theme.dim(theme.dot)}  {theme.bold('Live:')} {live_n} ({routed_n}{theme.bolt})  "
        f"{theme.dim(theme.dot)}  {theme.bold('Today:')} {format_tokens(today['total_tokens'])} tok "
        f"({format_usd(today['estimated_api_cost_usd'])} est)"
    )
    if cap.get("reason"):
        lines.append(f"  {theme.dim('Scheduler:')} {truncate_text(str(cap['reason']), max(20, width - 14))}")
    lines.append("")

    # Unified fleet meters
    n_ready = fleet.get("ready_accounts", 0)
    n_tot = len(data["accounts"])
    eff_seats = float(fleet.get("effective_seats_free") or 0.0)
    tot_seats = float(fleet.get("total_seats") or n_tot)
    lines.append(
        f"  {theme.bold('FLEET CAPACITY')}  "
        f"{theme.dim(f'({n_ready}/{n_tot} ready {theme.dot} {eff_seats:.2f}/{tot_seats:.2f} seats free)')}"
    )
    u5 = fleet.get("five_hour_avg_pct")
    u7 = fleet.get("seven_day_avg_pct")
    lines.append(
        f"  5h Pool  {theme.meter_bar(u5, width=bar_w, tone='green')}  "
        f"{(f'{int(round(u5)):3d}%' if u5 is not None else '  · ')}"
    )
    lines.append(
        f"  7d Pool  {theme.meter_bar(u7, width=bar_w, tone='cyan')}  "
        f"{(f'{int(round(u7)):3d}%' if u7 is not None else '  · ')}"
    )

    # Stacked headroom bar
    palette = ("green", "cyan", "blue", "magenta", "yellow")
    segs = [
        (item["account"], float(item["effective_free_pct"]), palette[i % len(palette)])
        for i, item in enumerate(fleet.get("headroom_breakdown") or [])
        if float(item.get("effective_free_pct") or 0.0) > 0
    ]
    n_auth = max(1, int(fleet.get("authenticated_accounts") or 1))
    eff_pct = float(fleet.get("effective_free_pct") or 0.0)
    lines.append(
        f"  Free     {theme.stacked_bar(segs, total=float(n_auth * 100), width=bar_w)}  "
        f"{theme.green_bold(f'{int(round(eff_pct)):3d}%')}"
    )

    # Cache & Sync strip
    hit_s = f"{today['cache_hit_rate_pct']:.1f}%" if today.get("cache_hit_rate_pct") is not None else "·"
    cs = data.get("cloud_sync") or {}
    if cs.get("configured"):
        dev_s = f"{cs.get('devices_connected', 0)}/{cs.get('devices_total', 0)} devices"
        res_n = int(cs.get("active_reservations") or 0)
        q_n = int((cs.get("outbox") or {}).get("pending_total") or 0)
        st_lbl = theme.green("live") if cs.get("connected") else theme.yellow(str(cs.get("state") or "offline"))
        sync_s = f"cloud:{st_lbl} ({dev_s}, {res_n} res, {q_n} queued)"
    elif sync_st.get("configured"):
        sync_s = f"{len(sync_st.get('peers') or [])} peers ({format_duration(sync_st.get('freshness_s'))} ago)"
    else:
        sync_s = "local-only (`sync init`)"
    lines.append("")
    lines.append(
        f"  {theme.dim('Cache hit (today):')} {theme.cyan(hit_s)}  "
        f"{theme.dim(theme.dot)}  {theme.dim('Sync:')} {sync_s}"
    )

    # Recent timeline snippet if space permits
    rem = body_h - len(lines) - 2
    if rem >= 2:
        lines.append("")
        lines.append(f"  {theme.bold('RECENT SWITCHES & EVENTS')}")
        items = _tab_items(0, data, state.query)
        if not items:
            lines.append(theme.dim("  No recorded switches or router events yet."))
        else:
            for idx, it in enumerate(items[:rem]):
                mark = theme.cyan_bold(">") if idx == state.index else " "
                ts = _stamp(it["at"], short=True)
                tag = theme.green("SW") if it["kind"] == "switch" else theme.dim("EV")
                lines.append(f" {mark} {theme.dim(ts)} {tag} {theme.bold(it['account'])} {it['summary']}")
    return lines


def _render_accounts(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    rows = _tab_items(1, data, state.query)
    if not rows:
        return [theme.dim("  No matching accounts.")]

    bar_w = max(8, min(18, (width - 48) // 2)) if width >= 72 else max(6, min(10, width - 30))
    selected_name = data["capacity"].get("selected")
    lines: list[str] = []

    # Compact per-account cards (2 lines each on wide, 1 line on narrow)
    per_item = 2 if width >= 66 else 1
    max_visible = max(1, body_h // per_item)
    idx = max(0, min(state.index, len(rows) - 1))
    first = max(0, idx - max_visible + 1)

    for i, a in enumerate(rows[first : first + max_visible], first):
        cur = i == idx
        ptr = theme.cyan_bold(">") if cur else " "
        star = theme.green_bold(theme.star) if a["account"] == selected_name else " "
        u: AccountUsage = a["usage"]

        if a["contaminated"]:
            st_badge = theme.badge_err("DUP-TOK")
        elif a["auth_health"] in ("REVOKED", "EXPIRED"):
            st_badge = theme.badge_err(a["auth_health"])
        elif a["eligible"]:
            st_badge = theme.badge_ok("READY")
        elif u.status == "LIMITED":
            st_badge = theme.badge_warn("LIMITED")
        else:
            st_badge = theme.badge_warn(a["auth_health"][:7])

        b5 = theme.meter_bar(u.five_hour_pct, width=bar_w, rejected=(u.five_hour_status == "rejected"), tone="green", framed=False)
        p5 = f"{int(round(u.five_hour_pct)):3d}%" if u.five_hour_pct is not None else "  · "
        b7 = theme.meter_bar(u.seven_day_pct, width=bar_w, rejected=(u.seven_day_status == "rejected"), tone="cyan", framed=False)
        p7 = f"{int(round(u.seven_day_pct)):3d}%" if u.seven_day_pct is not None else "  · "

        name_s = theme.bold(pad_cell(a["account"], 11))
        if per_item == 1:
            lines.append(f"{ptr}{star} {name_s} {st_badge} 5h:{p5} 7d:{p7}")
            continue

        fable_tag = ""
        fw = a.get("fable_window")
        if fw and fw.get("pct") is not None:
            fpct_str = f"fable:{int(round(float(fw['pct'])))}%"
            fable_tag = f"  {theme.magenta(fpct_str)} "
        elif any(c.get("model_family") == "fable" and c.get("state") == "ineligible" for c in a["capabilities"]):
            fable_tag = f"  {theme.dim('fable:no-credits')}"

        lines.append(
            f"{ptr}{star} {name_s} {pad_cell(st_badge, 10)} "
            f"5h {b5} {p5}  7d {b7} {p7}{fable_tag}"
        )

        # Subline: resets, burn rate, ETA, auth, circuit breaker
        sub_bits: list[str] = []
        if u.five_hour_reset:
            sub_bits.append(f"5h↻{format_countdown(u.five_hour_reset)}")
        if u.seven_day_reset:
            sub_bits.append(f"7d↻{format_countdown(u.seven_day_reset)}")
        f5 = (a.get("forecast") or {}).get("five_hour") or {}
        if f5.get("burn_rate_per_h"):
            sub_bits.append(f"+{f5['burn_rate_per_h']:.1f}%/h")
        if f5.get("hours_to_exhaustion") is not None:
            sub_bits.append(f"ETA {f5['hours_to_exhaustion']:.1f}h")
        if a.get("circuit") and a["circuit"].get("state") != "closed":
            sub_bits.append(theme.red(f"cb:{a['circuit']['state']}"))
        if a["auth_expires"]:
            sub_bits.append(f"tok:{a['auth_expires']}")
        elif a["auth_source"]:
            sub_bits.append(f"auth:{a['auth_source']}")
        if a.get("global_reservations"):
            sub_bits.append(theme.cyan(f"res:{a['global_reservations']}"))
        v_lvl = a.get("verification_level")
        if v_lvl == "verified":
            sub_bits.append("id:verified")
        elif v_lvl == "confirmed":
            sub_bits.append("id:linked")
        if a["reason"]:
            sub_bits.append(a["reason"])
        lines.append(f"    {theme.dim(' · '.join(sub_bits))}")

    return lines


def _render_sessions(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    rows = _tab_items(2, data, state.query)
    if not rows:
        return [
            theme.dim("  No active or recent sessions."),
            theme.dim("  Start one with `claude-hub run` (or `claude-pool`)."),
        ]

    lines: list[str] = [
        theme.dim("  Keys: [w] live-switch routed session to best account  [u] unpin  [Enter] inspect"),
    ]
    visible = max(1, body_h - 1)
    idx = max(0, min(state.index, len(rows) - 1))
    first = max(0, idx - visible + 1)
    ws_w = max(12, width - 56)

    for i, s in enumerate(rows[first : first + visible], first):
        ptr = theme.cyan_bold(">") if i == idx else " "
        live = bool(s.get("bg_live") or s.get("fg_live"))
        routed = bool(s.get("routed"))
        mode = str(s.get("mode") or "RECENT")
        if live and routed:
            mbadge = theme.green_bold(f"{mode[:2]}{theme.bolt}")
        elif live:
            mbadge = theme.green(mode[:2] + " ")
        else:
            mbadge = theme.dim("off")

        init_a = s.get("initial_account") or s.get("account") or "?"
        act_a = s.get("routed_account") or init_a
        acct_s = (
            f"{init_a}{theme.arrow}{theme.green_bold(act_a)}"
            if (routed and act_a != init_a)
            else theme.bold(str(act_a))
        )
        child_s = format_live_children_badge(int(s.get("live_shells") or 0), int(s.get("live_monitors") or 0))
        task_s = format_tasks_plain(s["tasks"]) if s.get("tasks") else ""
        ws = elide_path(short_path(s["cwd"], data["home"]), ws_w) if s.get("cwd") else "·"
        extras = " ".join(x for x in (f"[{child_s}]" if child_s else "", task_s) if x)
        lines.append(
            f" {ptr} {theme.cyan_bold(s['short_id'])} {mbadge} {pad_cell(acct_s, 14)} {ws}"
            + (f"  {theme.dim(extras)}" if extras else "")
        )
    return lines


def _render_analytics(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    an = data["analytics"]
    tot = an["totals"]
    lat = an["latency_ms"]
    sw = an["switches"]
    reqs = an["requests"]

    tok_detail = (
        f"(in {format_tokens(tot['input_tokens'])} · out {format_tokens(tot['output_tokens'])} · "
        f"cr {format_tokens(tot['cache_creation_tokens'])} · rd {format_tokens(tot['cache_read_tokens'])})"
    )
    scope_badge = theme.green_bold("GLOBAL") if state.analytics_scope == "global" else theme.yellow("LOCAL")
    lines: list[str] = [
        f"  {theme.bold('Range:')} {theme.cyan_bold(an['range']['name'])} {theme.dim('([ / ])')}  "
        f"{theme.bold('Group:')} {theme.cyan_bold(state.group_by)} {theme.dim('(g)')}  "
        f"{theme.bold('Metric:')} {theme.cyan_bold(state.metric)} {theme.dim('(m)')}  "
        f"{theme.bold('Scope:')} {scope_badge} {theme.dim('(s)')}",
        f"  {theme.bold('Tokens:')} {format_tokens(tot['total_tokens'])} {theme.dim(tok_detail)}",
    ]
    thk_s = format_tokens(tot["thinking_tokens"]) if tot["thinking_observed_responses"] else "n/a"
    hit_s = f"{tot['cache_hit_rate_pct']:.1f}%" if tot["cache_hit_rate_pct"] is not None else "·"
    lines.append(
        f"  {theme.bold('API Est:')} {theme.green_bold(format_usd(tot['estimated_api_cost_usd']))} "
        f"{theme.dim('(not sub fee)')}  "
        f"{theme.bold('Cache:')} {theme.cyan(hit_s)} ({format_usd(tot['estimated_cache_savings_usd'])} saved)  "
        f"{theme.bold('Thinking:')} {thk_s}"
    )
    lines.append(
        f"  {theme.bold('Latency:')} TTFB p50 {format_ms(lat['ttfb_p50'])} / p95 {format_ms(lat['ttfb_p95'])}  "
        f"{theme.bold('Tok/s:')} {lat['throughput_tok_s_p50'] or '·'}  "
        f"{theme.bold('Fail:')} {reqs['failure_rate_pct']:.1f}%  "
        f"{theme.bold('Switches:')} {sw['total']}"
    )
    lines.append("")

    # Time-series vertical bar chart
    ts_rows = an["time_series"]
    chart_h = max(4, min(7, body_h - 12))
    if body_h >= 14:
        labels = [r["label"] for r in ts_rows]
        if state.metric == "cost":
            vals = [float(r["estimated_api_cost_usd"]) for r in ts_rows]
            vfmt = format_usd
            tone = "green"
        elif state.metric == "requests":
            vals = [float(r["responses"]) for r in ts_rows]
            vfmt = lambda v: str(int(round(v)))  # noqa: E731
            tone = "yellow"
        else:
            vals = [float(r["total_tokens"]) for r in ts_rows]
            vfmt = format_tokens
            tone = "cyan"
        trend_hdr = f"TREND ({an['range']['granularity']} {state.metric})"
        lines.append(f"  {theme.bold(trend_hdr)}")
        lines.extend(vertical_bar_chart(theme, labels, vals, height=chart_h, width=width - 2, value_fmt=vfmt, tone=tone))
        lines.append("")

    # Horizontal distribution breakdown
    rows = _tab_items(3, data, state.query)
    lines.append(f"  {theme.bold(f'BREAKDOWN BY {state.group_by.upper()}')}")
    if not rows:
        lines.append(theme.dim("  No token observations in this window."))
    else:
        max_rows = max(2, body_h - len(lines))
        chart_items: list[tuple[str, float, str]] = []
        for r in rows[:max_rows]:
            if state.metric == "cost":
                v = float(r["estimated_api_cost_usd"])
                vt = format_usd(v)
            elif state.metric == "requests":
                v = float(r["responses"])
                vt = f"{int(r['responses'])} req"
            else:
                v = float(r["total_tokens"])
                vt = format_tokens(v)
            chart_items.append((str(r["label"]), v, vt))
        lines.extend(horizontal_bar_chart(theme, chart_items, width=width - 2))
    return lines


def _render_timeline(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    rows = _tab_items(4, data, state.query)
    if not rows:
        return [theme.dim("  No switches or events recorded yet.")]
    visible = max(1, body_h)
    idx = max(0, min(state.index, len(rows) - 1))
    first = max(0, idx - visible + 1)
    lines: list[str] = []
    for i, it in enumerate(rows[first : first + visible], first):
        ptr = theme.cyan_bold(">") if i == idx else " "
        ts = _stamp(it["at"], short=True)
        tag = theme.green_bold("SWITCH") if it["kind"] == "switch" else theme.cyan("EVENT ")
        lines.append(f" {ptr} {theme.dim(ts)}  {tag}  {theme.bold(pad_cell(it['account'], 16))}  {it['summary']}")
    return lines


def _render_sync_health(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    sync_st = data["sync"]
    cs = data.get("cloud_sync") or {}
    router_st = data["router"]
    cdevs = data.get("cloud_devices") or []
    gres = data.get("global_reservations") or []
    gid_slug = data.get("gid_to_slug") or {}
    ident = data.get("identity") or {}
    lines: list[str] = [
        f"  {theme.bold('REAL-TIME CLOUD COORDINATION')}  {theme.dim('(press [x] to flush & sync now)')}",
        f"  Machine ID  {theme.cyan_bold(str(cs.get('machine_id') or sync_st.get('machine_id') or '?'))}",
    ]
    if cs.get("configured"):
        st_lbl = (
            theme.badge_ok("CONNECTED")
            if cs.get("connected")
            else (theme.badge_err("REVOKED") if cs.get("state") == "revoked" else theme.badge_warn(str(cs.get("state") or "offline").upper()))
        )
        rtt_s = f"{cs['rtt_ms']:.1f}ms" if cs.get("rtt_ms") is not None else "·"
        ack_s = f"{format_duration(time.time() - float(cs['last_ack_at']))} ago" if cs.get("last_ack_at") else "·"
        outbox = cs.get("outbox") or {}
        lines.append(
            f"  Cloud       {st_lbl}  {theme.dim(str(cs.get('url') or ''))}  ws:{cs.get('workspace_id') or 'default'}"
        )
        lines.append(
            f"  Transport   RTT {rtt_s}  seq #{cs.get('head_seq', 0)}  ack {ack_s}  "
            f"outbox:{outbox.get('pending_total', 0)} ({outbox.get('pending_immediate', 0)} imm)"
        )
        cm = cs.get("cloud_metrics")
        if isinstance(cm, dict):
            mb = float(cm.get("sqlite_bytes", 0)) / (1024 * 1024)
            lines.append(
                f"  Free Tier   reqs {cm.get('today_billable_reqs_est', 0)}/{cm.get('free_tier_daily_req_limit', 100_000)}  "
                f"sql-w {cm.get('today_sql_writes_est', 0)}/{cm.get('free_tier_daily_sql_write_limit', 100_000)}  "
                f"{mb:.2f} MB / 5120 MB"
            )
    else:
        lines.append(theme.dim("  Cloud sync not configured. Run `claude-hub sync init https://<worker>.workers.dev`."))

    # Connected & Disconnected Machines
    lines.append("")
    lines.append(f"  {theme.bold('MACHINES')} ({len(cdevs)})")
    if cdevs:
        for i, d in enumerate(cdevs[: max(2, body_h // 5)]):
            ptr = theme.cyan_bold(">") if i == state.index else " "
            dot = theme.red("✕") if d.get("revoked_at") else (theme.green("●") if d.get("connected") else theme.dim("○"))
            age = format_duration(time.time() - float(d["last_seen"])) + " ago" if d.get("last_seen") else "·"
            lines.append(
                f" {ptr} {dot} {theme.bold(pad_cell(str(d.get('hostname') or d['machine_id']), 16))} "
                f"{pad_cell(str(d.get('platform') or '?'), 14)} {theme.dim(str(d['machine_id'])[:10])}  seen {age}"
            )
    elif sync_st.get("configured"):
        peers = list(sync_st.get("peers") or [])
        lines.append(theme.dim(f"  Folder/Git backup ({sync_st.get('backend')}): {len(peers)} peer(s)"))
    else:
        lines.append(theme.dim("  No remote devices enrolled yet."))

    # Active Global Reservations
    lines.append("")
    lines.append(f"  {theme.bold('GLOBAL RESERVATIONS')} ({len(gres)})")
    if not gres:
        lines.append(theme.dim("  No active cross-machine reservations."))
    else:
        now = time.time()
        for r in gres[:4]:
            slug = gid_slug.get(str(r.get("global_account_id") or ""), str(r.get("global_account_id") or "?")[:14])
            ttl_left = max(0, int(float(r.get("expires_at") or 0) - now))
            lines.append(
                f"    {theme.cyan_bold(pad_cell(slug, 14))} machine:{str(r.get('machine_id') or '?')[:10]}  "
                f"model:{r.get('model') or 'any'}  fence:#{r.get('fencing_token', 0)}  ttl:{ttl_left}s"
            )

    # Identity summary & collisions
    sugg = ident.get("suggestions") or []
    cols = ident.get("collisions") or []
    if cols or sugg:
        lines.append("")
        for c in cols[:2]:
            lines.append(f"  {theme.yellow_bold('!')} {truncate_text(str(c['message']), max(24, width - 6))}")
        for s in sugg[:2]:
            lines.append(f"  {theme.cyan('i')} Link hint: {s['command']}")

    # Router & circuit breakers
    lines.append("")
    lines.append(f"  {theme.bold('ROUTER & CIRCUIT BREAKERS')}")
    if router_st.get("running"):
        lines.append(
            f"  {theme.badge_ok('RUNNING')} 127.0.0.1:{router_st.get('port')} pid {router_st.get('pid')} "
            f"v{router_st.get('version')}  reqs:{router_st.get('total_requests', 0)} "
            f"swaps:{router_st.get('total_swaps', 0)} (proactive:{router_st.get('proactive_swaps', 0)})"
        )
        circuits = router_st.get("circuits") or {}
        if circuits:
            for acct, cb in sorted(circuits.items()):
                st_c = cb.get("state", "closed")
                c_fn = theme.red if st_c == "open" else (theme.yellow if st_c == "half_open" else theme.green)
                lines.append(f"    {pad_cell(acct, 12)} {c_fn(st_c)}  failures:{cb.get('failures', 0)}")
        else:
            lines.append(theme.dim("    All account circuits closed (healthy)."))
    else:
        lines.append(theme.dim("  Router in standby (starts automatically on routed launches)."))
    return lines


def _render_detail_drawer(theme: Theme, state: TuiState, data: dict[str, Any], width: int, body_h: int) -> list[str]:
    rows = _tab_items(state.tab, data, state.query)
    if not rows:
        return [theme.dim("  Nothing selected.")]
    idx = max(0, min(state.index, len(rows) - 1))
    item = rows[idx]
    body: list[str] = [theme.bold(f"  DETAIL — {TUI_TABS[state.tab]} #{idx + 1}"), theme.dim("  " + theme.hrule * max(10, width - 4))]

    def _emit_dict(d: dict[str, Any], indent: str = "  ") -> None:
        for k, v in d.items():
            if v is None or v == "" or v == [] or v == {}:
                continue
            if hasattr(v, "to_dict"):
                v = v.to_dict()
            text = f"{indent}{k}: {v}"
            body.extend(textwrap.wrap(_clean(text), max(20, width - 2), subsequent_indent=indent + "  "))

    if isinstance(item, dict):
        _emit_dict(item)
    else:
        body.extend(textwrap.wrap(_clean(str(item)), max(20, width - 2)))

    max_scroll = max(0, len(body) - body_h)
    state.scroll = max(0, min(state.scroll, max_scroll))
    return body[state.scroll : state.scroll + body_h]


def _render_help_overlay(theme: Theme, width: int) -> list[str]:
    entries = [
        ("1..6 / Tab / Shift+Tab", "Switch dashboard tabs"),
        ("j/k / Up/Down / PgUp/PgDn", "Move selection or scroll detail"),
        ("Enter / Esc", "Open / close item inspector"),
        ("/  (Esc clears)", "Filter rows in current tab"),
        ("[ / ]  (Analytics)", "Cycle time range (today..all)"),
        ("g / m / s (Analytics)", "Cycle grouping / metric / global vs local scope"),
        ("w / u  (Sessions)", "Live-switch routed session / unpin"),
        ("x      (Sync tab)", "Run encrypted cross-machine sync now"),
        ("r / Space / + -", "Refresh now / pause / adjust interval"),
        ("? / q / Ctrl-C", "Toggle this help / quit"),
    ]
    lines = [theme.bold("  KEYBOARD SHORTCUTS"), theme.dim("  " + theme.hrule * max(10, min(60, width - 4))), ""]
    for k, desc in entries:
        lines.append(f"  {theme.cyan_bold(pad_cell(k, 26))}  {desc}")
    return lines


def render_frame(
    state: TuiState,
    data: dict[str, Any],
    *,
    width: int = 100,
    height: int = 30,
    color: bool = True,
    ascii_mode: bool = False,
) -> list[str]:
    """Pure renderer returning exactly ``<= height`` width-fitted lines (testable without a TTY)."""
    w = max(36, width)
    h = max(10, height)
    theme = Theme(color=color, ascii_mode=ascii_mode)

    header = _render_header_bar(theme, state, data, w)
    footer_h = 2
    body_h = max(3, h - len(header) - footer_h)

    if state.help_overlay:
        body = _render_help_overlay(theme, w)[:body_h]
    elif state.detail:
        body = _render_detail_drawer(theme, state, data, w, body_h)
    elif state.tab == 0:
        body = _render_overview(theme, state, data, w, body_h)
    elif state.tab == 1:
        body = _render_accounts(theme, state, data, w, body_h)
    elif state.tab == 2:
        body = _render_sessions(theme, state, data, w, body_h)
    elif state.tab == 3:
        body = _render_analytics(theme, state, data, w, body_h)
    elif state.tab == 4:
        body = _render_timeline(theme, state, data, w, body_h)
    else:
        body = _render_sync_health(theme, state, data, w, body_h)

    body = body[:body_h]
    while len(body) < body_h:
        body.append("")

    # Footer bar
    now_m = time.monotonic()
    if state.status_msg and now_m < state.status_msg_until:
        hint = theme.green_bold(f"  {state.status_msg}")
    elif state.filtering:
        hint = theme.yellow("  Filter: type text  Backspace delete  Enter apply  Esc clear")
    elif state.detail:
        hint = theme.dim("  j/k scroll  PgUp/PgDn page  Enter/Esc back  r refresh  q quit")
    elif state.tab == 3:
        hint = theme.dim("  [/] range  g group  m metric  s scope  / filter  r refresh  ? help  q quit")
    elif state.tab == 2:
        hint = theme.dim("  w switch->auto  u unpin  j/k move  Enter detail  r refresh  ? help  q quit")
    elif state.tab == 5:
        hint = theme.dim("  x sync now  j/k move  Enter detail  r refresh  ? help  q quit")
    else:
        hint = theme.dim("  1-6/Tab views  j/k move  Enter inspect  / filter  r refresh  ? help  q quit")

    footer = [theme.dim(theme.hrule * w), hint]
    all_lines = [*header, *body, *footer]
    if ascii_mode:
        repl = str.maketrans(
            {
                "·": ".",
                "…": ".",
                "─": "-",
                "│": "|",
                "→": "->",
                "←": "<-",
                "↻": "@",
                "⚡": "*",
                "★": "*",
                "●": "+",
                "◐": "~",
                "✕": "x",
                "○": "o",
            }
        )
        all_lines = [ln.translate(repl) for ln in all_lines]
        return [ln.replace("…", ".") for ln in fit_lines(all_lines, w, ellipsis=".")]
    return fit_lines(all_lines, w)


def handle_key(
    key: str,
    state: TuiState,
    data: dict[str, Any],
) -> tuple[bool, bool]:
    """Process one key press. Returns ``(should_quit, needs_reload)``."""
    if not key:
        return False, False

    if state.filtering:
        if key in ("\n", "\r"):
            state.filtering = False
        elif key == "\x1b":
            state.filtering = False
            state.query = ""
        elif key in ("\b", "\x7f"):
            state.query = state.query[:-1]
        elif len(key) == 1 and key.isprintable():
            state.query += key
        state.index = 0
        return False, False

    if key in ("q", "\x03"):
        return True, False

    if key == "?":
        state.help_overlay = not state.help_overlay
        return False, False

    if state.help_overlay and key == "\x1b":
        state.help_overlay = False
        return False, False

    if key == "\x1b":
        if state.detail:
            state.detail = False
            state.scroll = 0
        elif state.query:
            state.query = ""
            state.index = 0
        return False, False

    if key == "r":
        state.toast("Refreshed")
        return False, True

    if key == " ":
        state.paused = not state.paused
        state.toast("Auto-refresh paused" if state.paused else f"Auto-refresh active ({int(state.refresh_interval)}s)")
        return False, False

    if key in ("+", "="):
        state.refresh_interval = min(60.0, state.refresh_interval + 2.0)
        state.toast(f"Refresh interval: {int(state.refresh_interval)}s")
        return False, False

    if key in ("-", "_"):
        state.refresh_interval = max(2.0, state.refresh_interval - 2.0)
        state.toast(f"Refresh interval: {int(state.refresh_interval)}s")
        return False, False

    if key == "\t" or key == "RIGHT":
        state.tab = (state.tab + 1) % len(TUI_TABS)
        state.index = state.scroll = 0
        state.detail = state.help_overlay = False
        return False, False

    if key == "BTAB" or key == "LEFT":
        state.tab = (state.tab - 1) % len(TUI_TABS)
        state.index = state.scroll = 0
        state.detail = state.help_overlay = False
        return False, False

    if key in "123456":
        state.tab = int(key) - 1
        state.index = state.scroll = 0
        state.detail = state.help_overlay = False
        return False, False

    if key == "/":
        state.filtering = True
        state.detail = False
        state.query = ""
        state.index = 0
        return False, False

    rows = _tab_items(state.tab, data, state.query)
    if key in ("j", "DOWN"):
        if state.detail:
            state.scroll += 1
        elif rows:
            state.index = min(len(rows) - 1, state.index + 1)
        return False, False

    if key in ("k", "UP"):
        if state.detail:
            state.scroll = max(0, state.scroll - 1)
        elif rows:
            state.index = max(0, state.index - 1)
        return False, False

    if key == "PGDN":
        if state.detail:
            state.scroll += 10
        elif rows:
            state.index = min(len(rows) - 1, state.index + 10)
        return False, False

    if key == "PGUP":
        if state.detail:
            state.scroll = max(0, state.scroll - 10)
        elif rows:
            state.index = max(0, state.index - 10)
        return False, False

    if key in ("\n", "\r"):
        if rows:
            state.detail = not state.detail
            state.scroll = 0
        return False, False

    # Analytics tab controls
    if state.tab == 3:
        if key == "[":
            state.range_idx = (state.range_idx - 1) % len(ANALYTICS_RANGES)
            state.toast(f"Range: {state.range_name}")
            return False, True
        if key == "]":
            state.range_idx = (state.range_idx + 1) % len(ANALYTICS_RANGES)
            state.toast(f"Range: {state.range_name}")
            return False, True
        if key == "g":
            state.group_idx = (state.group_idx + 1) % len(ANALYTICS_GROUPS)
            state.toast(f"Group by: {state.group_by}")
            return False, True
        if key == "m":
            state.metric_idx = (state.metric_idx + 1) % len(ANALYTICS_METRICS)
            state.toast(f"Metric: {state.metric}")
            return False, False
        if key == "s":
            state.analytics_scope = "local" if state.analytics_scope == "global" else "global"
            state.toast(f"Analytics scope: {state.analytics_scope}")
            return False, True

    # Live session switching / unpin from Sessions tab
    if state.tab == 2 and rows and key in ("w", "u"):
        sess = rows[max(0, min(state.index, len(rows) - 1))]
        if not sess.get("routed"):
            state.toast(f"Session {sess['short_id']} is not live-routed (use `claude-handoff`)")
            return False, False
        payload: dict[str, Any] = {"session_id": sess["session_id"], "reason": "tui"}
        if sess.get("route_slot"):
            payload["slot"] = sess["route_slot"]
        if key == "u":
            payload["unpin"] = True
            payload["to_account"] = "auto"
        else:
            payload["to_account"] = "auto"
        try:
            res = router_request(data["home"], "POST", "/_hub/switch", payload, timeout=3.0)
            sw = res.get("switched") or []
            if sw:
                tgt = sw[0].get("to_account") or "auto"
                verb = "Unpinned" if key == "u" else "Switched"
                state.toast(f"{verb} {sess['short_id']} -> {tgt}")
                return False, True
            state.toast("Router reported no matching live slot")
        except Exception as exc:  # noqa: BLE001
            state.toast(f"Switch failed: {exc}")
        return False, False

    # Trigger cloud + folder cross-machine sync from Sync & Health tab
    if state.tab == 5 and key == "x":
        try:
            msgs: list[str] = []
            if is_cloud_sync_configured(data["home"]):
                cres = flush_sync_daemon(data["home"]) or sync_now_http(home=data["home"])
                msgs.append(f"cloud pushed {cres.get('pushed', 0)} seq #{cres.get('head_seq', 0)}")
            if data["sync"].get("configured"):
                rep = sync_now(data["home"])
                msgs.append(f"folder +{rep.pushed_ops}/-{rep.pulled_ops} ({rep.peers_seen} peers)")
            state.toast("Synced: " + (", ".join(msgs) if msgs else "no sync backend configured"))
            return False, True
        except Exception as exc:  # noqa: BLE001
            state.toast(f"Sync failed: {exc}")
        return False, False

    return False, False


def run_tui(
    home: Any = None,
    *,
    initial_tab: int = 0,
    initial_range: str = "7d",
    refresh_interval: float = 5.0,
    model: str = "",
    color_mode: str = "auto",
    ascii_mode: bool | None = None,
) -> int:
    """Run the interactive 6-tab TUI loop with flicker-free alternate-screen rendering."""
    h = resolve_home() if home is None else home
    use_color = should_use_color(color_mode)
    use_ascii = should_use_ascii("always" if ascii_mode else ("never" if ascii_mode is False else "auto"))

    state = TuiState(
        tab=max(0, min(initial_tab, len(TUI_TABS) - 1)),
        refresh_interval=max(2.0, min(60.0, float(refresh_interval))),
        model_filter=model,
    )
    if initial_range in ANALYTICS_RANGES:
        state.range_idx = ANALYTICS_RANGES.index(initial_range)

    data = load_tui_data(
        h,
        range_name=state.range_name,
        group_by=state.group_by,
        scope=state.analytics_scope,
        model=state.model_filter,
    )
    state.last_refresh_at = time.monotonic()

    out = sys.stdout
    with console_keys_poll() as read_key:
        try:
            out.write("\x1b[?1049h\x1b[?25l")
            out.flush()
            while True:
                cols, rows_n = shutil.get_terminal_size((100, 30))
                lines = render_frame(
                    state,
                    data,
                    width=max(36, cols - 1),
                    height=max(10, rows_n),
                    color=use_color,
                    ascii_mode=use_ascii,
                )
                # Single-write overwrite prevents any flicker during live refresh
                frame_buf = "\x1b[H" + "".join(f"{ln}\x1b[K\n" for ln in lines[:-1]) + f"{lines[-1]}\x1b[K\x1b[J"
                out.write(frame_buf)
                out.flush()

                key = read_key(0.3)
                needs_reload = False
                if key is not None:
                    quit_now, needs_reload = handle_key(key, state, data)
                    if quit_now:
                        break
                elif not state.paused and (time.monotonic() - state.last_refresh_at) >= state.refresh_interval:
                    needs_reload = True

                if needs_reload:
                    data = load_tui_data(
                        h,
                        range_name=state.range_name,
                        group_by=state.group_by,
                        scope=state.analytics_scope,
                        model=state.model_filter,
                    )
                    state.last_refresh_at = time.monotonic()
        except KeyboardInterrupt:
            return 0
        finally:
            out.write("\x1b[?25h\x1b[?1049l")
            out.flush()
    return 0
