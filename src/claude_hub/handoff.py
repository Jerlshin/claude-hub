"""Seamless live account switching and foreground/background cross-account session handoff engine."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from claude_hub.auth import (
    get_cached_probe,
    is_quota_block_likely_stale,
    probe_account,
)
from claude_hub.compat import (
    IS_WINDOWS,
    exec_replace,
    process_command,
    terminate_process,
    wait_for_exit,
)
from claude_hub.config import account_command, account_has_credentials, account_map
from claude_hub.paths import (
    atomic_write_text,
    claude_tmp_roots,
    resolve_home,
    scratchpad_hash,
    sync_legacy_session_tmp,
)
from claude_hub.router import (
    clamp_threshold,
    ensure_router_running,
    get_router_status,
    load_router_config,
    query_router_routes,
    router_request,
)
from claude_hub.sessions import (
    collect_sessions,
    find_recent_transcripts,
    format_live_children_badge,
    infer_cwd_from_transcript,
    pid_alive,
    scratchpad_counts,
    task_summary,
)
from claude_hub.usage import (
    DEFAULT_ROUTING_POLICY,
    DEFAULT_SWITCH_THRESHOLD,
    VALID_ROUTING_POLICIES,
    AccountUsage,
    fetch_account_usage,
    get_cached_usage,
    select_best_account,
)


def parse_account_list(raw_values: list[str] | None, amap: dict[str, Any]) -> list[str] | None:
    """Parse comma-separated and/or repeated account flags into a validated unique list."""
    if not raw_values:
        return None
    out: list[str] = []
    for item in raw_values:
        for part in str(item).split(","):
            name = part.strip().lower()
            if not name:
                continue
            if name not in amap:
                raise ValueError(f"Unknown pool account '{name}'. Available: {', '.join(amap)}")
            if name not in out:
                out.append(name)
    if not out:
        return None
    return out


@dataclass
class PoolPlan:
    """Launch plan for a unified multi-account pooled Claude Code session (`claude-pool`)."""

    initial_account: str
    initial_email: str
    selection_reason: str
    pool_accounts: list[str]  # Empty list means all configured accounts
    all_accounts_mode: bool
    switch_threshold: float
    policy: str
    cwd: str
    target_wrapper: str
    resume_session_id: str | None
    bg: bool
    attach: bool
    safe_permissions: bool
    pin_task_list: bool
    command: list[str]
    env_overrides: dict[str, str]
    notices: list[str] = field(default_factory=list)
    target_launcher: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "initial_account": self.initial_account,
            "initial_email": self.initial_email,
            "selection_reason": self.selection_reason,
            "pool_accounts": self.pool_accounts,
            "all_accounts_mode": self.all_accounts_mode,
            "switch_threshold": self.switch_threshold,
            "policy": self.policy,
            "cwd": self.cwd,
            "resume_session_id": self.resume_session_id,
            "bg": self.bg,
            "attach": self.attach,
            "safe_permissions": self.safe_permissions,
            "pin_task_list": self.pin_task_list,
            "command": self.command,
            "env_overrides": self.env_overrides,
            "notices": self.notices,
        }


@dataclass
class LiveSwitchPlan:
    """Plan for zero-restart live account switching via the local loopback auth router."""

    can_live_switch: bool
    switch_all: bool
    session_id: str
    short_id: str
    source_account: str | None
    source_mode: str
    target_account: str
    target_email: str
    route_slot: str | None
    pid: int | None
    cwd: str
    router_port: int | None
    live_children: list[dict[str, Any]] = field(default_factory=list)
    live_shells: int = 0
    live_monitors: int = 0
    targets_all: list[dict[str, Any]] = field(default_factory=list)
    pool_accounts: list[str] | None = None
    switch_threshold: float | None = None
    policy: str | None = None
    reason: str = ""
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "can_live_switch": self.can_live_switch,
            "switch_all": self.switch_all,
            "session_id": self.session_id,
            "short_id": self.short_id,
            "source_account": self.source_account,
            "source_mode": self.source_mode,
            "target_account": self.target_account,
            "target_email": self.target_email,
            "route_slot": self.route_slot,
            "pid": self.pid,
            "cwd": self.cwd,
            "router_port": self.router_port,
            "live_shells": self.live_shells,
            "live_monitors": self.live_monitors,
            "live_children": self.live_children,
            "targets_all": self.targets_all,
            "pool_accounts": self.pool_accounts,
            "switch_threshold": self.switch_threshold,
            "policy": self.policy,
            "reason": self.reason,
            "notices": self.notices,
        }


@dataclass
class HandoffPlan:
    session_id: str
    short_id: str
    source_account: str | None
    source_mode: str
    target_account: str
    target_email: str
    target_wrapper: str
    cwd: str
    tasks: dict[str, int] | None
    bg: bool
    attach: bool
    fork: bool
    stop_source: bool
    source_wrapper: str | None
    in_flight: int
    in_flight_shells: list[str]
    pin_task_list: bool
    command: list[str]
    env_overrides: dict[str, str]
    notices: list[str] = field(default_factory=list)
    live_switch: bool = False
    route_slot: str | None = None
    source_fg_pids: list[int] = field(default_factory=list)
    live_children: list[dict[str, Any]] = field(default_factory=list)
    live_shells: int = 0
    live_monitors: int = 0
    target_launcher: list[str] = field(default_factory=list)
    source_launcher: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "short_id": self.short_id,
            "source_account": self.source_account,
            "source_mode": self.source_mode,
            "target_account": self.target_account,
            "target_email": self.target_email,
            "cwd": self.cwd,
            "tasks": self.tasks,
            "bg": self.bg,
            "attach": self.attach,
            "fork": self.fork,
            "live_switch": self.live_switch,
            "route_slot": self.route_slot,
            "stop_source": self.stop_source,
            "in_flight": self.in_flight,
            "live_shells": self.live_shells,
            "live_monitors": self.live_monitors,
            "live_children": self.live_children,
            "pin_task_list": self.pin_task_list,
            "command": self.command,
            "env_overrides": self.env_overrides,
            "notices": self.notices,
        }


def resolve_session(
    reg: dict[str, Any],
    query: str | None,
    live_sessions: list[dict[str, Any]],
    *,
    cwd: str | None = None,
) -> dict[str, Any]:
    cur_cwd = cwd or os.getcwd()
    shared = pathlib.Path(reg["shared_dir"])
    tmpdir = pathlib.Path(reg["tmpdir"])

    if not query or query == "latest":
        for pred in (
            lambda s: s["cwd"] == cur_cwd and s["status"] == "blocked",
            lambda s: s["cwd"] == cur_cwd and (s["bg_live"] or s["fg_live"]),
            lambda s: s["status"] == "blocked" and (s["bg_live"] or s["fg_live"]),
            lambda s: s["bg_live"] or s["fg_live"],
            lambda s: s["status"] == "blocked",
        ):
            matches = [s for s in live_sessions if pred(s)]
            if matches:
                return matches[0]
        recents = find_recent_transcripts(reg, limit=1, cwd_filter=cur_cwd) or find_recent_transcripts(
            reg, limit=1
        )
        if recents:
            return recents[0]
        raise LookupError("No active or recent session found to hand off.")

    q = query.strip().lower()
    for s in live_sessions:
        if (
            s["session_id"].lower() == q
            or s["short_id"].lower() == q
            or s["session_id"].lower().startswith(q)
            or (s.get("route_slot") and str(s["route_slot"]).lower() == q)
        ):
            return s

    proj_root = shared / "projects"
    if proj_root.is_dir():
        matches = sorted(proj_root.glob(f"*/{q}*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if matches:
            jf = matches[0]
            sid = jf.stem
            sess_cwd = infer_cwd_from_transcript(jf) or cur_cwd
            s_cnt, l_cnt = scratchpad_counts(tmpdir, sid, sess_cwd)
            return {
                "session_id": sid,
                "short_id": sid[:8],
                "account": None,
                "accounts_seen": [],
                "mode": "TRANSCRIPT",
                "pid": None,
                "cwd": sess_cwd,
                "status": "idle",
                "detail": "",
                "in_flight": 0,
                "in_flight_shells": [],
                "live_children": [],
                "live_shells": 0,
                "live_monitors": 0,
                "routed": False,
                "route_slot": None,
                "initial_account": None,
                "routed_account": None,
                "route_requests": 0,
                "route_swaps": [],
                "respawn_flags": [],
                "updated_at": jf.stat().st_mtime,
                "bg_live": False,
                "fg_live": False,
                "bg_account": None,
                "bg_accounts": set(),
                "fg_accounts": set(),
                "bg_pids": {},
                "fg_pids": {},
                "tasks": task_summary(shared, sid),
                "scratch_shared": s_cnt,
                "scratch_legacy": l_cnt,
            }

    raise LookupError(f"Session '{query}' not found across accounts or shared transcripts.")


def pick_auto_target(
    reg: dict[str, Any],
    source_account: str | None,
    live_sessions: list[dict[str, Any]],
    *,
    home: pathlib.Path | None = None,
    probe: bool = False,
    pool: list[str] | None = None,
    policy: str | None = None,
    threshold: float | None = None,
) -> str:
    """Choose the optimal eligible account using the intelligent expiry-aware scheduler."""
    h = home or resolve_home()
    rcfg = load_router_config(h)
    eff_policy = policy if policy in VALID_ROUTING_POLICIES else str(rcfg.get("policy", DEFAULT_ROUTING_POLICY))
    eff_threshold = (
        clamp_threshold(threshold)
        if threshold is not None
        else float(rcfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD))
    )

    blocked_from_jobs: set[str] = set()
    for s in live_sessions:
        acct = s.get("routed_account") or s.get("account")
        detail = s.get("detail") or ""
        if (
            acct
            and s.get("status") == "blocked"
            and "limit" in detail.lower()
            and not is_quota_block_likely_stale(detail, float(s.get("updated_at") or 0.0))
        ):
            blocked_from_jobs.add(acct)

    allowed = set(pool) if pool else None
    eligible_accs: list[dict[str, Any]] = []
    usage_map: dict[str, AccountUsage] = {}

    for acc in sorted(reg.get("accounts", []), key=lambda a: a.get("priority", 99)):
        name = acc["name"]
        if source_account and name == source_account:
            continue
        if allowed is not None and name not in allowed:
            continue
        cdir = pathlib.Path(acc["config_dir"])
        if not account_has_credentials(acc, h):
            continue

        usage_cached = get_cached_usage(name, cdir, home=h)
        if usage_cached and usage_cached.status in ("LIMITED", "REVOKED", "ERROR"):
            continue

        cached = get_cached_probe(name, cdir, home=h)
        if cached and cached.status in ("LIMITED", "REVOKED", "ERROR"):
            continue
        if not cached and not usage_cached and name in blocked_from_jobs:
            continue

        if probe:
            if os.environ.get("CLAUDE_HUB_API_BASE") or not os.environ.get("CLAUDE_HUB_CLAUDE_BIN"):
                ures = fetch_account_usage(acc)
                if ures.status != "OK":
                    continue
                usage_cached = ures
            else:
                res = probe_account(acc, home=h)
                if res.status != "OK":
                    continue

        eligible_accs.append(acc)
        if usage_cached is not None:
            usage_map[name] = usage_cached

    if eligible_accs:
        chosen, _ = select_best_account(
            eligible_accs,
            usage_map,
            pool=pool,
            policy=eff_policy,
            threshold=eff_threshold,
        )
        if chosen:
            return str(chosen["name"])

    raise RuntimeError(
        "No eligible non-blocked backup account found. Run `claude-usage` or pass `--to <account>` explicitly."
    )


def _merge_respawn_flags(respawn_flags: list[str], extra: list[str]) -> list[str]:
    extra_keys = {x.split("=", 1)[0] for x in extra if x.startswith("-")}
    merged: list[str] = []
    i = 0
    while i < len(respawn_flags):
        flag = respawn_flags[i]
        has_val = i + 1 < len(respawn_flags) and not respawn_flags[i + 1].startswith("-")
        if flag in extra_keys:
            i += 2 if has_val else 1
            continue
        merged.append(flag)
        if has_val:
            merged.append(respawn_flags[i + 1])
            i += 2
        else:
            i += 1
    merged.extend(extra)
    return merged


def write_handoff_continuity_note(
    tmpdir: pathlib.Path,
    session_id: str,
    *,
    source_account: str | None,
    target_account: str,
    live_children: list[dict[str, Any]],
) -> pathlib.Path | None:
    """Save active shell/monitor commands into the shared scratchpad before a process-restart handoff."""
    if not live_children:
        return None
    hid = scratchpad_hash(session_id)
    sp_dir = claude_tmp_roots(tmpdir)[0] / "s" / hid / "scratchpad"
    sp_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    note_path = sp_dir / f"handoff-continuity-{session_id[:8]}.md"

    ts = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime())
    lines = [
        f"# Session Handoff Continuity ({session_id[:8]})",
        "",
        f"- Switched at: `{ts}`",
        f"- From account: `{source_account or 'unknown'}` -> To account: `{target_account}`",
        "- Note: Background shells and monitors below were active on the previous Claude process.",
        "  Check whether long-running jobs are still alive by PID (`ps -p <pid>` on macOS/Linux,",
        "  `tasklist /FI \"PID eq <pid>\"` on Windows) and re-launch any monitors or shells you still need.",
        "",
        "## Active Shells & Monitors Captured Before Handoff",
        "",
    ]
    for idx, ch in enumerate(live_children, 1):
        lines.append(f"### {idx}. [{ch.get('kind', 'shell')}] PID `{ch.get('pid')}` (PGID `{ch.get('pgid')}`)")
        lines.append("```sh")
        lines.append(str(ch.get("command") or ch.get("summary") or ""))
        lines.append("```")
        lines.append("")

    atomic_write_text(note_path, "\n".join(lines), mode=0o600)
    return note_path


def build_live_switch_plan(
    reg: dict[str, Any],
    *,
    session_query: str | None,
    to_account: str | None = None,
    switch_all: bool = False,
    pool_accounts: list[str] | None = None,
    switch_threshold: float | None = None,
    policy: str | None = None,
    probe_target: bool = False,
    home: pathlib.Path | None = None,
    cwd: str | None = None,
) -> LiveSwitchPlan:
    """Build a zero-restart live account switch (and/or pool update) plan via the local auth router."""
    h = home or resolve_home()
    amap = account_map(reg)
    parsed_pool = parse_account_list(pool_accounts, amap) if pool_accounts else None
    norm_thresh = clamp_threshold(switch_threshold) if switch_threshold is not None else None
    if policy is not None and policy not in VALID_ROUTING_POLICIES:
        raise ValueError(f"Invalid policy '{policy}'. Choose: {', '.join(VALID_ROUTING_POLICIES)}")

    live_sessions = collect_sessions(reg, home=h)
    rst = get_router_status(h)
    router_running = bool(rst.get("running"))
    router_port = rst.get("port") if router_running else None

    if switch_all:
        if not to_account or to_account == "auto":
            target_name = pick_auto_target(
                reg, None, live_sessions, home=h, probe=probe_target, pool=parsed_pool, policy=policy, threshold=norm_thresh
            )
        else:
            target_name = to_account.strip().lower()
            if target_name not in amap:
                raise ValueError(f"Unknown target account '{target_name}'. Available: {', '.join(amap)}")
        target = amap[target_name]

        if not router_running:
            return LiveSwitchPlan(
                can_live_switch=False,
                switch_all=True,
                session_id="",
                short_id="all",
                source_account=None,
                source_mode="ROUTER-STOPPED",
                target_account=target_name,
                target_email=str(target.get("email") or ""),
                route_slot=None,
                pid=None,
                cwd="",
                router_port=None,
                pool_accounts=parsed_pool,
                switch_threshold=norm_thresh,
                policy=policy,
                reason="Local auth router is not running (no live-routed sessions active).",
                notices=["Start the router with `claude-hub router start` (new `claude` sessions auto-connect)."],
            )

        snap = query_router_routes(h) or {}
        alive_slots = [
            sl for sl in (snap.get("slots") or {}).values() if isinstance(sl, dict) and sl.get("alive")
        ]
        if not alive_slots:
            return LiveSwitchPlan(
                can_live_switch=False,
                switch_all=True,
                session_id="",
                short_id="all",
                source_account=None,
                source_mode="NO-SLOTS",
                target_account=target_name,
                target_email=str(target.get("email") or ""),
                route_slot=None,
                pid=None,
                cwd="",
                router_port=router_port,
                pool_accounts=parsed_pool,
                switch_threshold=norm_thresh,
                policy=policy,
                reason="No live Claude Code sessions are currently routed through the local router.",
                notices=[
                    "Any pre-existing session started without the router cannot hot-swap in place.",
                    "Use `claude-handoff <id> --to <acct> --fork` for non-routed sessions.",
                ],
            )
        return LiveSwitchPlan(
            can_live_switch=True,
            switch_all=True,
            session_id="",
            short_id="all",
            source_account="multiple",
            source_mode="LIVE-ROUTED",
            target_account=target_name,
            target_email=str(target.get("email") or ""),
            route_slot="*",
            pid=None,
            cwd="",
            router_port=router_port,
            targets_all=alive_slots,
            pool_accounts=parsed_pool,
            switch_threshold=norm_thresh,
            policy=policy,
            notices=[f"Will live-switch {len(alive_slots)} active routed session(s) in place (no restart)."],
        )

    sess = resolve_session(reg, session_query, live_sessions, cwd=cwd)
    sid = sess["session_id"]
    short = sess["short_id"]
    cur_acct = sess.get("routed_account") or sess.get("bg_account") or sess.get("account")
    sess_cwd = sess.get("cwd") or cwd or os.getcwd()

    if not to_account:
        # Pool/threshold/policy-only live update without changing active account unless outside new pool
        if parsed_pool and cur_acct not in parsed_pool:
            target_name = pick_auto_target(
                reg, None, live_sessions, home=h, probe=probe_target, pool=parsed_pool, policy=policy, threshold=norm_thresh
            )
        else:
            target_name = cur_acct or pick_auto_target(
                reg, None, live_sessions, home=h, probe=probe_target, pool=parsed_pool, policy=policy, threshold=norm_thresh
            )
    elif to_account == "auto":
        target_name = pick_auto_target(
            reg, cur_acct, live_sessions, home=h, probe=probe_target, pool=parsed_pool, policy=policy, threshold=norm_thresh
        )
    else:
        target_name = to_account.strip().lower()
        if target_name not in amap:
            raise ValueError(f"Unknown target account '{target_name}'. Available: {', '.join(amap)}")
    target = amap[target_name]

    live_children = list(sess.get("live_children") or [])
    live_shells = int(sess.get("live_shells") or 0)
    live_monitors = int(sess.get("live_monitors") or 0)
    is_live = bool(sess.get("bg_live") or sess.get("fg_live"))
    is_routed = bool(sess.get("routed")) and router_running

    if is_routed:
        badge = format_live_children_badge(live_shells, live_monitors)
        extra_ok = f" ({badge} stay running untouched)" if badge else " (process, scratchpad & state stay untouched)"
        notices_ok = [f"Zero-restart live switch via local router{extra_ok}."]
        if parsed_pool:
            notices_ok.append(f"Session auto-failover pool pinned to: {', '.join(parsed_pool)}.")
        return LiveSwitchPlan(
            can_live_switch=True,
            switch_all=False,
            session_id=sid,
            short_id=short,
            source_account=cur_acct,
            source_mode=f"{sess.get('mode', 'LIVE')} · routed",
            target_account=target_name,
            target_email=str(target.get("email") or ""),
            route_slot=sess.get("route_slot"),
            pid=sess.get("pid"),
            cwd=sess_cwd,
            router_port=router_port,
            live_children=live_children,
            live_shells=live_shells,
            live_monitors=live_monitors,
            pool_accounts=parsed_pool,
            switch_threshold=norm_thresh,
            policy=policy,
            notices=notices_ok,
        )

    # Cannot hot-swap in place — explain why and give exact safe next steps
    notices: list[str] = []
    if not is_live:
        reason = f"Session {short} is not currently running (mode: {sess.get('mode', 'RECENT')})."
        notices.append(f"Resume it directly on {target_name}: `claude-handoff {short} --to {target_name}`")
    else:
        reason = (
            f"Session {short} (pid {sess.get('pid')}) was started without the claude-hub local router "
            f"(e.g. launched before router setup or with `--direct`), so its API endpoint is fixed directly to Anthropic."
        )
        badge = format_live_children_badge(live_shells, live_monitors)
        if badge:
            notices.append(f"Detected active child tasks on pid {sess.get('pid')}: {badge}.")
        notices.append(
            f"Option 1 (zero disruption — keeps running shells/monitors in the old window): "
            f"`claude-handoff {short} --to {target_name} --fork`"
        )
        notices.append(
            f"Option 2 (clean takeover — saves shell/monitor commands to scratchpad, stops old window & resumes): "
            f"`claude-handoff {short} --to {target_name} --stop-source`"
        )
        notices.append(
            "Future sessions launched via `claude` / `claude-<acct>` connect to the local router automatically "
            "and support instant zero-restart `claude-switch`."
        )

    return LiveSwitchPlan(
        can_live_switch=False,
        switch_all=False,
        session_id=sid,
        short_id=short,
        source_account=cur_acct,
        source_mode=str(sess.get("mode") or "RECENT"),
        target_account=target_name,
        target_email=str(target.get("email") or ""),
        route_slot=None,
        pid=sess.get("pid"),
        cwd=sess_cwd,
        router_port=router_port,
        live_children=live_children,
        live_shells=live_shells,
        live_monitors=live_monitors,
        reason=reason,
        notices=notices,
    )


def execute_live_switch(plan: LiveSwitchPlan, home: pathlib.Path | None = None) -> dict[str, Any]:
    """Send the live account switch (and optional pool/threshold/policy) command to the local router."""
    if not plan.can_live_switch:
        raise RuntimeError(plan.reason or "Session is not eligible for zero-restart live switch.")
    h = home or resolve_home()
    payload: dict[str, Any] = {"to_account": plan.target_account, "reason": "manual"}
    if plan.pool_accounts is not None:
        payload["pool_accounts"] = plan.pool_accounts
    if plan.switch_threshold is not None:
        payload["switch_threshold"] = plan.switch_threshold
    if plan.policy is not None:
        payload["policy"] = plan.policy
    if plan.switch_all:
        payload["all"] = True
    else:
        if plan.session_id:
            payload["session_id"] = plan.session_id
        if plan.route_slot:
            payload["slot"] = plan.route_slot
    return router_request(h, "POST", "/_hub/switch", payload, timeout=3.0)


def build_pool_plan(
    reg: dict[str, Any],
    *,
    accounts_raw: list[str] | None = None,
    resume_query: str | None = None,
    bg: bool = False,
    attach: bool = False,
    safe_permissions: bool = False,
    threshold: float | None = None,
    policy: str | None = None,
    probe: bool = False,
    extra: list[str] | None = None,
    home: pathlib.Path | None = None,
    cwd: str | None = None,
) -> PoolPlan:
    """Build a launch plan for a unified multi-account pooled Claude Code session."""
    h = home or resolve_home()
    amap = account_map(reg)
    if not amap:
        raise RuntimeError("No accounts configured. Run `claude-hub init` first.")

    rcfg = load_router_config(h)
    eff_threshold = (
        clamp_threshold(threshold)
        if threshold is not None
        else float(rcfg.get("switch_threshold", DEFAULT_SWITCH_THRESHOLD))
    )
    eff_policy = policy if policy in VALID_ROUTING_POLICIES else str(rcfg.get("policy", DEFAULT_ROUTING_POLICY))
    if policy is not None and policy not in VALID_ROUTING_POLICIES:
        raise ValueError(f"Invalid policy '{policy}'. Choose: {', '.join(VALID_ROUTING_POLICIES)}")

    parsed_pool = parse_account_list(accounts_raw, amap)
    all_mode = parsed_pool is None
    pool_names = parsed_pool if parsed_pool is not None else [a["name"] for a in reg.get("accounts", [])]
    pool_accs = [amap[n] for n in pool_names if n in amap]

    if attach:
        bg = True

    # Build usage map (zero extra tokens unless --probe explicitly requested)
    usage_map: dict[str, AccountUsage] = {}
    usable_accs: list[dict[str, Any]] = []
    for acc in pool_accs:
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        if not account_has_credentials(acc, h):
            continue
        u = get_cached_usage(name, cdir, home=h)
        if probe:
            if os.environ.get("CLAUDE_HUB_API_BASE") or not os.environ.get("CLAUDE_HUB_CLAUDE_BIN"):
                u = fetch_account_usage(acc)
            else:
                res = probe_account(acc, home=h)
                if res.status != "OK":
                    continue
        if u is not None:
            usage_map[name] = u
        usable_accs.append(acc)

    chosen, sel_reason = select_best_account(
        usable_accs or pool_accs,
        usage_map,
        pool=pool_names,
        policy=eff_policy,
        threshold=eff_threshold,
    )
    if not chosen:
        # All pool accounts appear LIMITED/REVOKED — fall back to highest-priority account in pool with a warning
        chosen = sorted(pool_accs, key=lambda a: a.get("priority", 99))[0]
        sel_reason = "fallback (all pool accounts currently limited/unauthenticated)"

    init_name = str(chosen["name"])
    target_launcher = account_command(chosen, h)
    target_wrapper = target_launcher[0] if len(target_launcher) == 1 else f"claude-hub launch {init_name}"

    sess_cwd = cwd or os.getcwd()
    resume_sid: str | None = None
    pin_task_list = False
    if resume_query:
        live_sessions = collect_sessions(reg, home=h, include_children=False)
        sess = resolve_session(reg, resume_query, live_sessions, cwd=sess_cwd)
        resume_sid = sess["session_id"]
        sess_cwd = sess.get("cwd") or sess_cwd
        pin_task_list = bool(sess.get("tasks"))

    cmd: list[str] = list(target_launcher)
    if safe_permissions:
        cmd.append("--safe-permissions")
    if bg:
        cmd.append("--bg")
    if resume_sid:
        cmd.extend(["--resume", resume_sid])

    extra_clean = list(extra or [])
    if extra_clean and extra_clean[0] == "--":
        extra_clean = extra_clean[1:]
    cmd.extend(extra_clean)

    env_overrides: dict[str, str] = {
        "CLAUDE_CODE_TMPDIR": reg["tmpdir"],
        "CLAUDE_HUB_PROXY": "1",
    }
    if pin_task_list and resume_sid:
        env_overrides["CLAUDE_CODE_TASK_LIST_ID"] = resume_sid

    notices: list[str] = []
    pool_label = "all accounts" if all_mode else ", ".join(pool_names)
    notices.append(
        f"Unified pool active ({pool_label}) — auto-rotates at {int(round(eff_threshold))}% "
        f"using `{eff_policy}` expiry-aware scheduling (no restart; monitors & shells stay alive)."
    )
    if not safe_permissions:
        notices.append("Launching with --dangerously-skip-permissions (default; pass --safe-permissions to opt out).")

    return PoolPlan(
        initial_account=init_name,
        initial_email=str(chosen.get("email") or ""),
        selection_reason=sel_reason,
        pool_accounts=[] if all_mode else pool_names,
        all_accounts_mode=all_mode,
        switch_threshold=eff_threshold,
        policy=eff_policy,
        cwd=sess_cwd,
        target_wrapper=target_wrapper,
        resume_session_id=resume_sid,
        bg=bg,
        attach=attach,
        safe_permissions=safe_permissions,
        pin_task_list=pin_task_list,
        command=cmd,
        env_overrides=env_overrides,
        notices=notices,
        target_launcher=target_launcher,
    )


def _launch_account_process(
    command: list[str],
    launcher: list[str],
    account: str,
    env: dict[str, str],
    home: pathlib.Path,
) -> int:
    """Hand the terminal to Claude Code for ``account`` (exec on POSIX, in-process launcher on Windows)."""
    if IS_WINDOWS:
        from claude_hub.launcher import launch

        args = command[len(launcher) :] if command[: len(launcher)] == launcher else command[1:]
        return launch(account, args, env=env, home=home)
    return exec_replace(command, env)


def _run_bg(command: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command, env=env, text=True, encoding="utf-8", errors="replace", capture_output=True
        )
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, "", f"could not launch {command[0]}: {exc}")


def execute_pool(plan: PoolPlan, reg: dict[str, Any], *, home: pathlib.Path | None = None) -> int:
    """Start router, register the pooled slot with pool/threshold/policy, and exec Claude Code."""
    h = home or resolve_home()
    ensure_router_running(h)

    if plan.resume_session_id:
        sync_legacy_session_tmp(pathlib.Path(reg["tmpdir"]), plan.resume_session_id, plan.cwd)

    target_cwd = plan.cwd if os.path.isdir(plan.cwd) else os.getcwd()
    slot_id = f"p{os.getpid()}-pool-{int(time.time()) % 100000}"

    router_request(
        h,
        "POST",
        "/_hub/register",
        {
            "slot": slot_id,
            "initial_account": plan.initial_account,
            "pid": os.getpid(),
            "cwd": target_cwd,
            "session_id": plan.resume_session_id or "",
            "pooled": True,
            "pool_accounts": plan.pool_accounts or None,
            "switch_threshold": plan.switch_threshold,
            "policy": plan.policy,
        },
        timeout=3.0,
    )

    env = os.environ.copy()
    env.update(plan.env_overrides)
    env["CLAUDE_HUB_SLOT_FOR_EXEC"] = slot_id
    if plan.safe_permissions:
        env["CLAUDE_HUB_SKIP_PERMISSIONS"] = "0"

    os.chdir(target_cwd)
    launcher = plan.target_launcher or [plan.target_wrapper]
    if plan.bg:
        proc = _run_bg(plan.command, env)
        if proc.stdout:
            print(proc.stdout.strip())
        if proc.stderr:
            print(proc.stderr.strip(), file=sys.stderr)
        if proc.returncode != 0:
            return proc.returncode
        if plan.attach:
            m = re.search(r"\b([0-9a-f]{8})\b", proc.stdout or "")
            bg_id = m.group(1) if m else (plan.resume_session_id[:8] if plan.resume_session_id else "")
            if bg_id:
                return _launch_account_process(
                    [*launcher, "attach", bg_id], launcher, plan.initial_account, env, h
                )
        return 0

    return _launch_account_process(plan.command, launcher, plan.initial_account, env, h)


def build_handoff_plan(
    reg: dict[str, Any],
    *,
    session_query: str | None,
    to_account: str,
    bg: bool = False,
    attach: bool = False,
    stop_source: bool = False,
    keep_source: bool = False,
    fork: bool = False,
    restart: bool = False,
    safe_permissions: bool = False,
    no_flags: bool = False,
    probe_target: bool = False,
    extra: list[str] | None = None,
    home: pathlib.Path | None = None,
    cwd: str | None = None,
) -> HandoffPlan:
    h = home or resolve_home()
    amap = account_map(reg)
    live_sessions = collect_sessions(reg, home=h)
    sess = resolve_session(reg, session_query, live_sessions, cwd=cwd)

    sid = sess["session_id"]
    short = sess["short_id"]
    src_acc = sess.get("routed_account") or sess.get("bg_account") or sess.get("account")
    orig_profile_acc = sess.get("bg_account") or sess.get("account")
    sess_cwd = sess.get("cwd") or cwd or os.getcwd()

    if attach:
        bg = True

    if to_account == "auto":
        target_name = pick_auto_target(reg, src_acc, live_sessions, home=h, probe=probe_target)
    else:
        target_name = to_account.strip().lower()
        if target_name not in amap:
            raise ValueError(f"Unknown target account '{target_name}'. Available: {', '.join(amap)}")

    target = amap[target_name]
    target_launcher = account_command(target, h)
    target_wrapper = target_launcher[0] if len(target_launcher) == 1 else f"claude-hub launch {target_name}"
    src_launcher = (
        account_command(amap[orig_profile_acc], h) if (orig_profile_acc and orig_profile_acc in amap) else None
    )
    src_wrapper = (
        (src_launcher[0] if len(src_launcher) == 1 else f"claude-hub launch {orig_profile_acc}")
        if src_launcher
        else None
    )

    notices: list[str] = []
    will_stop_source = False
    use_fork = fork
    in_flight = int(sess.get("in_flight") or 0)
    in_flight_shells = list(sess.get("in_flight_shells") or [])
    live_children = list(sess.get("live_children") or [])
    live_shells = int(sess.get("live_shells") or 0)
    live_monitors = int(sess.get("live_monitors") or 0)
    source_fg_pids: list[int] = []
    if orig_profile_acc:
        source_fg_pids = list((sess.get("fg_pids") or {}).get(orig_profile_acc, []))

    # Fast path: if session is live-routed and user did not request process restart/bg/attach/fork/stop
    if sess.get("routed") and not (bg or attach or fork or stop_source or restart):
        badge = format_live_children_badge(live_shells, live_monitors)
        kept = f" ({badge}, scratchpad & context untouched)" if badge else " (process, scratchpad & context untouched)"
        notices.append(
            f"Live-routed session detected — switching in place without a restart{kept}. "
            f"Pass `--restart` to relaunch a new Claude process instead."
        )
        return HandoffPlan(
            session_id=sid,
            short_id=short,
            source_account=src_acc,
            source_mode=f"{sess.get('mode', 'LIVE')} · routed",
            target_account=target_name,
            target_email=str(target.get("email") or ""),
            target_wrapper=target_wrapper,
            cwd=sess_cwd,
            tasks=sess.get("tasks"),
            bg=False,
            attach=False,
            fork=False,
            stop_source=False,
            source_wrapper=src_wrapper,
            in_flight=in_flight,
            in_flight_shells=in_flight_shells,
            pin_task_list=False,
            command=["claude-hub", "switch", short, "--to", target_name],
            env_overrides={},
            notices=notices,
            live_switch=True,
            route_slot=sess.get("route_slot"),
            source_fg_pids=source_fg_pids,
            live_children=live_children,
            live_shells=live_shells,
            live_monitors=live_monitors,
            target_launcher=target_launcher,
            source_launcher=src_launcher,
        )

    if sess.get("bg_live") and orig_profile_acc and src_wrapper:
        if stop_source:
            will_stop_source = True
            notices.append(f"Will stop {orig_profile_acc} background worker {short} first (conversation & tasks preserved).")
        elif not keep_source and in_flight == 0 and sess.get("status") == "blocked":
            will_stop_source = True
            notices.append(
                f"Auto-stopping quota-blocked {orig_profile_acc} worker {short} (0 in-flight commands; conversation preserved)."
            )
        elif in_flight > 0:
            notices.append(
                f"Protecting {in_flight} in-flight background command(s) on {orig_profile_acc} worker {short} "
                f"(pass --stop-source to terminate them)."
            )
            if not bg:
                use_fork = True
    elif sess.get("fg_live") and orig_profile_acc:
        badge = format_live_children_badge(live_shells, live_monitors)
        if stop_source:
            will_stop_source = True
            if badge:
                notices.append(
                    f"Will save {badge} commands into shared scratchpad, gracefully stop {orig_profile_acc} "
                    f"foreground session {short}, and resume on {target_name}."
                )
            else:
                notices.append(
                    f"Will gracefully stop {orig_profile_acc} foreground session {short} first (conversation & scratchpad preserved)."
                )
        else:
            if not bg:
                use_fork = True
            if badge:
                notices.append(
                    f"Protecting live {orig_profile_acc} foreground session {short} ({badge} running) — "
                    f"forking on {target_name} so existing shells/monitors stay untouched "
                    f"(or pass --stop-source to take over the original session ID)."
                )
            else:
                notices.append(
                    f"Foreground session {short} is still running on {orig_profile_acc} — "
                    f"forking on {target_name} to avoid concurrent transcript writes "
                    f"(exit the old window or pass --stop-source to resume the exact session ID)."
                )

    cmd: list[str] = list(target_launcher)
    if safe_permissions:
        cmd.append("--safe-permissions")
    if bg:
        cmd.append("--bg")
    cmd.extend(["--resume", sid])
    if use_fork:
        cmd.append("--fork-session")

    extra_clean = list(extra or [])
    if extra_clean and extra_clean[0] == "--":
        extra_clean = extra_clean[1:]

    if not no_flags and sess.get("respawn_flags"):
        cmd.extend(_merge_respawn_flags(list(sess["respawn_flags"]), extra_clean))
    else:
        cmd.extend(extra_clean)

    env_overrides: dict[str, str] = {"CLAUDE_CODE_TMPDIR": reg["tmpdir"]}
    pin_task_list = bool(sess.get("tasks"))
    if pin_task_list:
        env_overrides["CLAUDE_CODE_TASK_LIST_ID"] = sid

    return HandoffPlan(
        session_id=sid,
        short_id=short,
        source_account=src_acc,
        source_mode=str(sess.get("mode") or "TRANSCRIPT"),
        target_account=target_name,
        target_email=str(target.get("email") or ""),
        target_wrapper=target_wrapper,
        cwd=sess_cwd,
        tasks=sess.get("tasks"),
        bg=bg,
        attach=attach,
        fork=use_fork,
        stop_source=will_stop_source,
        source_wrapper=src_wrapper,
        in_flight=in_flight,
        in_flight_shells=in_flight_shells,
        pin_task_list=pin_task_list,
        command=cmd,
        env_overrides=env_overrides,
        notices=notices,
        live_switch=False,
        route_slot=sess.get("route_slot"),
        source_fg_pids=source_fg_pids,
        live_children=live_children,
        live_shells=live_shells,
        live_monitors=live_monitors,
        target_launcher=target_launcher,
        source_launcher=src_launcher,
    )


def _stop_verified_fg_pids(pids: list[int]) -> None:
    """Gracefully stop foreground Claude processes, re-verifying each PID first (no recycled-PID kills)."""
    for pid in pids:
        if not pid_alive(pid):
            continue
        cmd = (process_command(pid) or "").lower()
        if "claude" not in cmd and "mock-bin" not in cmd:
            continue
        try:
            terminate_process(pid)
            wait_for_exit(pid, 5.0, interval=0.15)
        except OSError:
            pass


def execute_handoff(plan: HandoffPlan, reg: dict[str, Any], *, home: pathlib.Path | None = None) -> int:
    """Execute a prepared HandoffPlan (never called during --dry-run)."""
    h = home or resolve_home()

    # Zero-restart live hot-swap path
    if plan.live_switch:
        payload: dict[str, Any] = {
            "to_account": plan.target_account,
            "session_id": plan.session_id,
            "reason": "manual",
        }
        if plan.route_slot:
            payload["slot"] = plan.route_slot
        router_request(h, "POST", "/_hub/switch", payload, timeout=3.0)
        return 0

    tmpdir = pathlib.Path(reg["tmpdir"])
    sync_legacy_session_tmp(tmpdir, plan.session_id, plan.cwd)

    if plan.stop_source:
        if plan.live_children:
            note = write_handoff_continuity_note(
                tmpdir,
                plan.session_id,
                source_account=plan.source_account,
                target_account=plan.target_account,
                live_children=plan.live_children,
            )
            if note:
                print(f"Saved active shell/monitor continuity note -> {note}")
        src_launcher = plan.source_launcher or ([plan.source_wrapper] if plan.source_wrapper else None)
        if plan.source_mode.startswith("BG") and src_launcher:
            try:
                subprocess.run([*src_launcher, "stop", plan.short_id], check=False, timeout=30)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"Warning: could not stop source worker {plan.short_id}: {exc}", file=sys.stderr)
            time.sleep(0.5)
        elif plan.source_fg_pids:
            _stop_verified_fg_pids(plan.source_fg_pids)

    env = os.environ.copy()
    env.update(plan.env_overrides)

    target_cwd = plan.cwd if os.path.isdir(plan.cwd) else os.getcwd()
    os.chdir(target_cwd)
    launcher = plan.target_launcher or [plan.target_wrapper]

    if plan.bg:
        proc = _run_bg(plan.command, env)
        if proc.stdout:
            print(proc.stdout.strip())
        if proc.stderr:
            print(proc.stderr.strip(), file=sys.stderr)
        if proc.returncode != 0:
            return proc.returncode
        if plan.attach:
            m = re.search(r"\b([0-9a-f]{8})\b", proc.stdout or "")
            bg_id = m.group(1) if m else plan.short_id
            return _launch_account_process([*launcher, "attach", bg_id], launcher, plan.target_account, env, h)
        return 0

    return _launch_account_process(plan.command, launcher, plan.target_account, env, h)
