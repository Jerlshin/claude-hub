"""Command-line interface for claude-hub."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sys
from typing import Any

from claude_hub import __version__
from claude_hub.auth import (
    describe_auth_source,
    format_age,
    get_cached_probe,
    interactive_setup_token,
    is_quota_block_likely_stale,
    probe_accounts_concurrent,
    save_account_token,
)
from claude_hub.config import (
    account_map,
    build_default_registry,
    load_registry,
    registry_path,
    save_registry,
    validate_account_name,
)
from claude_hub.doctor import run_doctor
from claude_hub.handoff import build_handoff_plan, execute_handoff
from claude_hub.paths import bin_dir, resolve_home, short_path
from claude_hub.sessions import (
    collect_sessions,
    find_recent_transcripts,
    format_tasks_plain,
    serialize_session,
)
from claude_hub.stop import build_stop_plan, execute_stop
from claude_hub.sync import install_shell_rc_hooks, sync_all
from claude_hub.ui import (
    Column,
    Theme,
    elide_path,
    render_header,
    render_kv_panel,
    render_table,
    should_use_color,
    term_width,
    truncate_text,
)
from claude_hub.usage import (
    AccountUsage,
    collect_local_usage_summary,
    fetch_all_usage,
    format_countdown,
    get_cached_usage,
    recommend_account,
)


def _make_theme(args: argparse.Namespace) -> Theme:
    return Theme(color=should_use_color(getattr(args, "color", "auto")))


def _compact_limit_msg(msg: str) -> str:
    s = msg.strip()
    return s.replace("You've hit your ", "")


def _format_reset_cell(u: AccountUsage, theme: Theme) -> str:
    if u.status == "REVOKED":
        return theme.red(f"run: claude-hub token {u.account}")
    if u.status in ("ERROR", "TIMEOUT", "KEYCHAIN_MISSING"):
        return theme.red(truncate_text(u.message, 44))
    if u.status == "LIMITED":
        win = "7d" if (u.representative_claim == "seven_day" or u.seven_day_status == "rejected") else "5h"
        cd = format_countdown(u.active_reset)
        return theme.yellow(f"{win} {cd}")
    # Healthy account: show 5h reset if non-zero utilization, else 7d reset
    if u.five_hour_pct and u.five_hour_pct > 0 and u.five_hour_reset:
        return theme.dim(f"5h {format_countdown(u.five_hour_reset)}")
    if u.seven_day_reset:
        return theme.dim(f"7d {format_countdown(u.seven_day_reset)}")
    return theme.dim("·")


def _format_compact_quota(u: AccountUsage, theme: Theme) -> str:
    parts: list[str] = []
    if u.five_hour_pct is not None:
        p5 = f"5h:{int(round(u.five_hour_pct))}%"
        if u.five_hour_status == "rejected" or u.five_hour_pct >= 90:
            parts.append(theme.red(p5))
        elif u.five_hour_pct >= 70:
            parts.append(theme.yellow(p5))
        else:
            parts.append(theme.green(p5))
    if u.seven_day_pct is not None:
        p7 = f"7d:{int(round(u.seven_day_pct))}%"
        if u.seven_day_status == "rejected" or u.seven_day_pct >= 90:
            parts.append(theme.red(p7))
        elif u.seven_day_pct >= 70:
            parts.append(theme.yellow(p7))
        else:
            parts.append(theme.green(p7))
    return theme.dim(" · ").join(parts) if parts else theme.dim("·")


def render_help_overview(theme: Theme) -> str:
    w = min(term_width(), 96)
    rule = theme.dim("─" * min(w, 86))

    def row(cmd: str, shortcut: str, desc: str) -> str:
        c_col = theme.cyan_bold(cmd.ljust(18))
        s_col = (theme.dim(shortcut.ljust(17)) if shortcut else " " * 17)
        return f"  {c_col} {s_col} {desc}"

    lines = [
        f"{theme.bold('claude-hub')}  {theme.dim(f'v{__version__}')}  {theme.dim('— unified multi-account control & session handoff for Claude Code')}",
        rule,
        "",
        f"{theme.bold('USAGE')}",
        f"  {theme.cyan('claude-hub')} {theme.dim('[--color auto|always|never]')} {theme.bold('<command>')} {theme.dim('[options]')}",
        "",
        f"{theme.bold('DAILY WORKFLOW')}",
        row("status [--probe]", "claude-accounts", "Account overview, auth mode, live sessions & quota status"),
        row("usage [--local]", "claude-usage", "Live 5h & 7d quota bars, exact reset times & best account"),
        row("sessions [--all]", "claude-sessions", "Live/background/recent sessions, tasks & scratchpads"),
        row("handoff [ID]", "claude-handoff", "Resume a session on another account (--to <acct|auto>)"),
        row("adopt [ID]", "claude-adopt", "Push/resume into target background daemon & attach"),
        row("stop <ID...>", "claude-stop", "Gracefully stop live BG/FG session(s) by ID (keeps state)"),
        "",
        f"{theme.bold('ACCOUNT LIFECYCLE')}",
        row("init", "", "Auto-discover ~/.claude* profiles & bootstrap shared state"),
        row("add <name> [mail]", "", "Provision a new account profile, links & shell wrapper"),
        row("remove <name>", "", "Unregister a profile (keeps ~/.claude-<name> by default)"),
        row("priority <n> <p>", "", "Set fallback priority order for --to auto (lower = first)"),
        row("token <account>", "", "Mint or store a 0600 1-year setup-token (with dedup guard)"),
        "",
        f"{theme.bold('MAINTENANCE & DIAGNOSTICS')}",
        row("sync", "", "Reconcile 17 shared links, persistent tmpdir, wrappers & RC"),
        row("doctor [--probe]", "", "Audit tmpdir 0700/UDS, RC secret hygiene, links & MCP parity"),
        row("help [command]", "", "Show this guide or detailed help for any subcommand"),
        "",
        f"{theme.bold('EXAMPLES')}",
        f"  {theme.dim('$')} {theme.cyan('claude-usage')}                             {theme.dim('# Live 5h/7d quota bars + recommended account')}",
        f"  {theme.dim('$')} {theme.cyan('claude-accounts --probe')}                  {theme.dim('# Concurrent API & quota check across accounts')}",
        f"  {theme.dim('$')} {theme.cyan('claude-sessions')}                          {theme.dim('# See live FG/BG sessions & 27/34 task counts')}",
        f"  {theme.dim('$')} {theme.cyan('claude-handoff 3e9e32c0 --to auto')}        {theme.dim('# Resume on best available account automatically')}",
        f"  {theme.dim('$')} {theme.cyan('claude-adopt 3e9e32c0 --to work')}          {theme.dim('# Move into backup background daemon & attach')}",
        f"  {theme.dim('$')} {theme.cyan('claude-stop 3e9e32c0')}                     {theme.dim('# Stop a live BG/FG session (preserves tasks & state)')}",
        f"  {theme.dim('$')} {theme.cyan('claude-work --keychain')}                   {theme.dim('# Run using Keychain login instead of 1yr token')}",
        f"  {theme.dim('$')} {theme.cyan('claude-hub doctor --fix --probe')}          {theme.dim('# Auto-repair links/perms & probe every profile')}",
        "",
        theme.dim("Run `claude-hub help <command>` or `claude-hub <command> -h` for detailed options."),
    ]
    return "\n".join(lines)


def cmd_help(args: argparse.Namespace, parser: argparse.ArgumentParser, subparsers: dict[str, argparse.ArgumentParser]) -> int:
    theme = _make_theme(args)
    topic = getattr(args, "topic", None)
    if topic:
        if topic in subparsers:
            subparsers[topic].print_help()
            return 0
        print(f"{theme.red_bold('error:')} unknown command '{topic}'.\n", file=sys.stderr)
        print(render_help_overview(theme))
        return 1
    print(render_help_overview(theme))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    rp = registry_path(home)

    if rp.exists() and not args.force:
        reg = load_registry(home)
        print(theme.yellow(f"Registry already exists at {short_path(str(rp), home)} ({len(reg['accounts'])} accounts)."))
        print("Running idempotent sync (pass --force to re-discover accounts from scratch).")
    else:
        exclude = set(args.exclude or [])
        reg = build_default_registry(home=home)
        if exclude:
            reg["accounts"] = [a for a in reg["accounts"] if a["name"] not in exclude]
        if not reg["accounts"]:
            reg["accounts"].append(
                {
                    "name": "default",
                    "command": "claude",
                    "wrapper": "claude-default",
                    "config_dir": str(home / ".claude"),
                    "export_config_dir": False,
                    "email": "",
                    "display_name": "DF",
                    "priority": 1,
                }
            )
        save_registry(reg, home=home)

    report = sync_all(reg, home=home, clone_legacy_tmp=not args.no_clone_tmp)
    rc_updated: list[str] = []
    if args.install_shell:
        rc_updated = install_shell_rc_hooks(reg, home=home, shells=args.shell or None)

    if args.json:
        print(json.dumps({"registry": str(rp), "sync": report.to_dict(), "rc_updated": rc_updated}, indent=2))
        return 0

    for line in render_header(
        theme,
        "claude-hub initialized",
        f"v{__version__}",
        meta=[
            ("Registry", short_path(str(rp), home)),
            ("Shared", short_path(reg["shared_dir"], home)),
            ("Scratchpad", f"{short_path(reg['tmpdir'], home)}  (CLAUDE_CODE_TMPDIR)"),
            ("Accounts", ", ".join(a["name"] for a in reg["accounts"])),
        ],
    ):
        print(line)
    print(
        f"  {theme.green_bold('✓')} Synced {report.accounts_synced} account(s), "
        f"{report.links_created} link(s) created, {report.files_merged} file(s) merged, "
        f"{report.wrappers_written} wrapper(s) written."
    )
    if report.tmp_cloned_files:
        print(f"  {theme.green_bold('✓')} Cloned {report.tmp_cloned_files} existing scratchpad file(s) into persistent tmpdir.")
    if rc_updated:
        print(f"  {theme.green_bold('✓')} Added loader hook to: {', '.join(short_path(p, home) for p in rc_updated)}")
    else:
        print()
        print(theme.dim("  Shell integration (add once to your shell config, or re-run with --install-shell):"))
        print(f"    Fish : source {short_path(reg['shared_dir'], home)}/shell/claude.fish")
        print(f"    Zsh  : source {short_path(reg['shared_dir'], home)}/shell/claude.zsh")
        print(f"    Bash : source {short_path(reg['shared_dir'], home)}/shell/claude.bash")
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)
    accounts = sorted(reg["accounts"], key=lambda a: a.get("priority", 99))

    if args.account:
        wanted = args.account.strip().lower()
        accounts = [a for a in accounts if a["name"] == wanted]
        if not accounts:
            raise ValueError(f"Unknown account '{wanted}'.")

    local_summary = collect_local_usage_summary(reg) if (args.local or args.json) else None

    if args.local and not args.live:
        if args.json:
            print(json.dumps({"version": __version__, "local": local_summary}, indent=2))
            return 0
        assert local_summary is not None
        for line in render_header(
            theme,
            "Claude Code Local Activity",
            f"v{__version__}",
            meta=[
                ("Shared state", short_path(reg["shared_dir"], home)),
                ("Scratchpad", short_path(reg["tmpdir"], home)),
            ],
        ):
            print(line)
        s24 = local_summary["sessions_24h"]
        s7d = local_summary["sessions_7d"]
        wip = local_summary["tasks_wip"]
        wip_str = theme.yellow(f"({wip} in progress)") if wip else ""
        items = [
            ("Sessions", f"{local_summary['total_sessions']} total  {theme.dim(f'({s24} in 24h · {s7d} in 7d)')}"),
            ("Tasks", f"{local_summary['tasks_done']}/{local_summary['tasks_total']} completed  {wip_str}".rstrip()),
            ("Plans", f"{local_summary['plans_count']} saved plan file(s)"),
            ("Scratchpad", f"{local_summary['scratch_files']} file(s)  ({local_summary['scratch_mb']} MB)"),
        ]
        for line in render_kv_panel(theme, "Shared State Telemetry", items):
            print(line)
        return 0

    usage_map, elapsed = fetch_all_usage(
        accounts,
        home=home,
        use_cache=args.cached,
        zero_cost_first=args.zero_cost,
    )
    best_acc, best_u, soonest = recommend_account(accounts, usage_map)

    if args.json:
        payload: dict[str, Any] = {
            "version": __version__,
            "elapsed_seconds": elapsed,
            "accounts": [usage_map[a["name"]].to_dict() for a in accounts if a["name"] in usage_map],
            "recommended": best_acc["name"] if best_acc else None,
            "next_reset": {"accounts": soonest[0], "reset_at": soonest[1]} if soonest else None,
        }
        if local_summary is not None:
            payload["local"] = local_summary
        print(json.dumps(payload, indent=2))
        return 0

    n_ok = sum(1 for u in usage_map.values() if u.status == "OK")
    n_lim = sum(1 for u in usage_map.values() if u.status == "LIMITED")
    n_err = sum(1 for u in usage_map.values() if u.status not in ("OK", "LIMITED"))

    summary_parts = [f"{len(accounts)} configured"]
    if n_ok:
        summary_parts.append(theme.green(f"{n_ok} ready"))
    if n_lim:
        summary_parts.append(theme.yellow(f"{n_lim} limited"))
    if n_err:
        summary_parts.append(theme.red(f"{n_err} needs auth"))

    source_note = "cached (<5m)" if (args.cached and all(u.cached for u in usage_map.values())) else f"live concurrent ({elapsed:.2f}s)"

    for line in render_header(
        theme,
        "Claude Code Usage & Quotas",
        f"v{__version__}",
        meta=[
            ("Accounts", " · ".join(summary_parts)),
            ("Fetched", source_note),
        ],
    ):
        print(line)

    rows: list[tuple[list[str], list[str]]] = []
    for acc in accounts:
        name = acc["name"]
        u = usage_map[name]
        if u.status == "OK":
            badge = theme.badge_ok("OK")
        elif u.status == "LIMITED":
            badge = theme.badge_warn("LIMITED")
        elif u.status == "REVOKED":
            badge = theme.badge_err("REVOKED")
        else:
            badge = theme.badge_err(u.status)

        bar_5h = theme.progress_bar(u.five_hour_pct, rejected=(u.five_hour_status == "rejected"))
        bar_7d = theme.progress_bar(u.seven_day_pct, rejected=(u.seven_day_status == "rejected"))
        reset_cell = _format_reset_cell(u, theme)

        name_cell = theme.bold(name)
        if best_acc and best_acc["name"] == name:
            name_cell = theme.green_bold(f"★ {name}")

        rows.append(([name_cell, badge, bar_5h, bar_7d, reset_cell], []))

    cols = [
        Column("ACCOUNT"),
        Column("STATUS"),
        Column("5H SESSION"),
        Column("7D WEEKLY"),
        Column("RESETS / ACTION", flex=True),
    ]
    for line in render_table(theme, cols, rows):
        print(line)

    print()
    if best_acc and best_u:
        h5 = f"{int(round(100 - (best_u.five_hour_pct or 0)))}% 5h" if best_u.five_hour_pct is not None else ""
        h7 = f"{int(round(100 - (best_u.seven_day_pct or 0)))}% 7d" if best_u.seven_day_pct is not None else ""
        headroom = " · ".join(x for x in (h5, h7) if x)
        print(
            f"  {theme.green_bold('★ Recommended:')} {theme.bold(best_acc['name'])}"
            + (f"  {theme.dim(f'({headroom} headroom)')}" if headroom else "")
            + f"  {theme.dim('→')}  {theme.cyan(best_acc['command'])}"
        )
    elif soonest:
        names, reset_ts = soonest
        print(
            f"  {theme.yellow_bold('⏱ All accounts at quota limit.')} "
            f"Next reset: {theme.bold(', '.join(names))} {theme.yellow(format_countdown(reset_ts))}"
        )

    if args.local and local_summary is not None:
        print()
        print(
            theme.dim(
                f"  Local state: {local_summary['total_sessions']} sessions "
                f"({local_summary['sessions_24h']} in 24h) · "
                f"{local_summary['tasks_done']}/{local_summary['tasks_total']} tasks done · "
                f"{local_summary['scratch_files']} scratchpad files ({local_summary['scratch_mb']} MB)"
            )
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)
    live_sessions = collect_sessions(reg)
    accounts = sorted(reg["accounts"], key=lambda a: a.get("priority", 99))

    live_usage: dict[str, AccountUsage] = {}
    cli_probes = {}
    if args.probe:
        # Use ultra-fast concurrent Usage API by default; fall back to CLI probe if --cli-probe or mocked claude bin
        use_cli = bool(args.cli_probe) or (
            bool(os.environ.get("CLAUDE_HUB_CLAUDE_BIN")) and not os.environ.get("CLAUDE_HUB_API_BASE")
        )
        if use_cli:
            cli_probes = probe_accounts_concurrent(accounts, home=home)
        else:
            live_usage, _ = fetch_all_usage(accounts, home=home, use_cache=False)

    json_rows: list[dict[str, Any]] = []
    table_rows: list[tuple[list[str], list[str]]] = []
    has_cached_telemetry = False
    cached_ts: list[float] = []

    for acc in accounts:
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        auth_kind, exp = describe_auth_source(cdir)
        auth_plain = f"1yr · {exp}" if (auth_kind == "1yr-token" and exp) else auth_kind

        live_bg = sum(1 for s in live_sessions if name in s.get("bg_accounts", set()))
        live_fg = sum(1 for s in live_sessions if name in s.get("fg_accounts", set()))

        live_parts: list[str] = []
        if live_bg:
            live_parts.append(theme.cyan_bold(f"bg:{live_bg}"))
        if live_fg:
            live_parts.append(theme.green_bold(f"fg:{live_fg}"))
        live_cell = " ".join(live_parts) if live_parts else theme.dim("·")

        usage_res = live_usage.get(name) or get_cached_usage(name, cdir, home=home)
        probe_res = cli_probes.get(name) or (None if usage_res else get_cached_probe(name, cdir, home=home))
        if usage_res and usage_res.cached:
            has_cached_telemetry = True
            cached_ts.append(usage_res.checked_at)
        elif probe_res and probe_res.cached:
            has_cached_telemetry = True
            cached_ts.append(probe_res.probed_at)

        job_block = ""
        for s in live_sessions:
            if (
                s.get("account") == name
                and s.get("status") == "blocked"
                and "limit" in (s.get("detail") or "").lower()
                and not is_quota_block_likely_stale(s["detail"], float(s.get("updated_at") or 0.0))
            ):
                job_block = s["detail"]
                break

        status_code = "READY"
        status_note = ""
        sublines: list[str] = []
        quota_cell = theme.dim("·")

        if usage_res:
            status_code = usage_res.status
            quota_cell = _format_compact_quota(usage_res, theme)
            if usage_res.status == "OK":
                status_cell = theme.badge_ok("OK")
            elif usage_res.status == "LIMITED":
                status_cell = theme.badge_warn("LIMITED")
                win = "7d" if (usage_res.representative_claim == "seven_day" or usage_res.seven_day_status == "rejected") else "5h"
                status_note = f"{win} resets {format_countdown(usage_res.active_reset)}"
            elif usage_res.status == "REVOKED":
                status_cell = theme.badge_err("REVOKED")
                status_note = f"run: claude-hub token {name}"
            else:
                status_cell = theme.badge_err(usage_res.status)
                status_note = usage_res.message
        elif probe_res:
            status_code = probe_res.status
            if probe_res.status == "OK":
                status_cell = theme.badge_ok("OK")
            elif probe_res.status == "LIMITED":
                status_cell = theme.badge_warn("LIMITED")
                status_note = _compact_limit_msg(probe_res.message)
            elif probe_res.status == "REVOKED":
                status_cell = theme.badge_err("REVOKED")
                status_note = f"run: claude-hub token {name}"
            else:
                status_cell = theme.badge_err(probe_res.status)
                status_note = probe_res.message
        elif job_block:
            status_code = "LIMITED"
            status_cell = theme.badge_warn("LIMITED")
            status_note = _compact_limit_msg(job_block)
        elif auth_kind == "1yr-token":
            status_code = "READY"
            status_cell = theme.badge_muted("1yr ready")
        else:
            status_code = "KEYCHAIN"
            status_cell = theme.badge_muted("keychain")

        if status_note:
            color_fn = theme.red if status_code in ("REVOKED", "ERROR") else theme.yellow
            sublines.append(color_fn(status_note))

        auth_cell = theme.green(auth_plain) if auth_kind == "1yr-token" else theme.dim(auth_plain)

        table_rows.append(
            (
                [
                    theme.bold(name),
                    theme.cyan(acc["command"]),
                    acc.get("email") or theme.dim("·"),
                    auth_cell,
                    live_cell,
                    quota_cell,
                    status_cell,
                ],
                sublines,
            )
        )
        json_rows.append(
            {
                "name": name,
                "command": acc["command"],
                "email": acc.get("email", ""),
                "priority": acc.get("priority", 99),
                "auth_kind": auth_kind,
                "token_expires": exp,
                "live_bg": live_bg,
                "live_fg": live_fg,
                "status": status_code,
                "note": status_note,
                "usage": usage_res.to_dict() if usage_res else None,
                "probe": probe_res.to_dict() if probe_res else None,
            }
        )

    if args.json:
        print(
            json.dumps(
                {
                    "version": __version__,
                    "shared_dir": reg["shared_dir"],
                    "tmpdir": reg["tmpdir"],
                    "accounts": json_rows,
                },
                indent=2,
            )
        )
        return 0

    meta_items = [
        ("Shared state", short_path(reg["shared_dir"], home)),
        ("Scratchpad", f"{short_path(reg['tmpdir'], home)}  {theme.dim('(CLAUDE_CODE_TMPDIR)')}"),
    ]
    if args.probe:
        meta_items.append(("Quotas", theme.green("live probed")))
    elif has_cached_telemetry and cached_ts:
        meta_items.append(("Quotas", theme.dim(f"cached ({format_age(max(cached_ts))})")))

    for line in render_header(theme, "Claude Code Accounts", f"v{__version__}", meta=meta_items):
        print(line)

    columns = [
        Column("ACCOUNT"),
        Column("COMMAND"),
        Column("EMAIL"),
        Column("AUTH"),
        Column("LIVE"),
        Column("QUOTA"),
        Column("STATUS", flex=True),
    ]
    for line in render_table(theme, columns, table_rows):
        print(line)

    if not args.probe:
        hint = (
            "Tip: run `claude-usage` for live 5h/7d progress bars, or `claude-accounts --probe` to refresh."
            if has_cached_telemetry
            else "Tip: run `claude-usage` or `claude-accounts --probe` for live 5h/7d quota & auth checks."
        )
        print(theme.dim(f"\n{hint}"))
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    sessions = collect_sessions(reg)
    seen = {s["session_id"] for s in sessions}

    cwd_filter: str | None = None
    if args.cwd is not None:
        cwd_filter = os.getcwd() if args.cwd == "" else os.path.abspath(args.cwd)

    if args.all or cwd_filter:
        for t in find_recent_transcripts(reg, limit=args.limit * 2, cwd_filter=cwd_filter):
            if t["session_id"] not in seen:
                sessions.append(t)
                seen.add(t["session_id"])

    if cwd_filter:
        sessions = [s for s in sessions if s["cwd"] == cwd_filter]
    if args.account:
        acct = args.account.strip().lower()
        sessions = [
            s
            for s in sessions
            if s.get("account") == acct
            or acct in (s.get("bg_accounts") or set())
            or acct in (s.get("fg_accounts") or set())
        ]

    sessions = sessions[: args.limit]

    if args.json:
        print(json.dumps([serialize_session(s) for s in sessions], indent=2))
        return 0

    if not sessions:
        print(theme.dim("No matching sessions found. Try `claude-sessions --all` to include recent transcripts."))
        return 0

    tw = term_width()
    ws_budget = max(24, min(48, tw - 66))

    table_rows: list[tuple[list[str], list[str]]] = []
    for s in sessions:
        acct_str = s["account"] or "·"
        if s.get("fg_accounts") and s.get("bg_accounts"):
            extra_fg = sorted(s["fg_accounts"] - s["bg_accounts"])
            if extra_fg:
                acct_str = f"{acct_str}+{extra_fg[0]}"

        mode = s["mode"]
        if mode == "BG-LIVE":
            state_cell = theme.badge_info("BG")
        elif mode == "FG-LIVE":
            state_cell = theme.badge_ok("FG")
        elif mode == "BG-STOPPED":
            state_cell = theme.dim("◌ STOPPED")
        else:
            state_cell = theme.dim("· RECENT")

        ts = s.get("tasks")
        if ts:
            t_plain = format_tasks_plain(ts)
            tasks_cell = theme.green(t_plain) if ts["in_progress"] == 0 and ts["pending"] == 0 else theme.yellow(t_plain)
        else:
            tasks_cell = theme.dim("·")

        s_cnt = int(s.get("scratch_shared") or 0)
        l_cnt = int(s.get("scratch_legacy") or 0)
        if s_cnt:
            scr_cell = theme.cyan(str(s_cnt))
        elif l_cnt:
            scr_cell = theme.yellow(f"tmp:{l_cnt}")
        else:
            scr_cell = theme.dim("·")

        ws_raw = short_path(s["cwd"], home) if s["cwd"] else "·"
        ws_cell = elide_path(ws_raw, ws_budget) if ws_raw != "·" else theme.dim("·")

        sublines: list[str] = []
        detail = (s.get("detail") or "").strip()
        is_live = bool(s.get("bg_live") or s.get("fg_live"))
        in_flight = int(s.get("in_flight") or 0) if is_live else 0

        if detail:
            is_limit = "limit" in detail.lower()
            prefix = theme.yellow("◐ ") if is_limit else theme.dim("› ")
            line_txt = _compact_limit_msg(detail) if is_limit else detail
            suffix = f"  {theme.cyan(f'[{in_flight} in-flight cmd]')}" if in_flight else ""
            max_det = max(24, tw - (28 if in_flight else 10))
            sublines.append(prefix + truncate_text(line_txt, max_det) + suffix)
        elif in_flight:
            sublines.append(theme.cyan(f"[{in_flight} in-flight background command(s)]"))

        table_rows.append(
            (
                [
                    theme.cyan_bold(s["short_id"]),
                    theme.bold(acct_str) if acct_str != "·" else theme.dim("·"),
                    state_cell,
                    tasks_cell,
                    scr_cell,
                    ws_cell,
                ],
                sublines,
            )
        )

    for line in render_header(theme, "Claude Code Sessions", f"{len(sessions)} shown"):
        print(line)

    columns = [
        Column("ID"),
        Column("ACCOUNT"),
        Column("STATE"),
        Column("TASKS"),
        Column("SCRATCH", align="right"),
        Column("WORKSPACE", flex=True),
    ]
    for line in render_table(theme, columns, table_rows):
        print(line)

    print(theme.dim("\nTip: `claude-handoff <id> --to auto` · `claude-adopt <id> --to <acct>` · `claude-stop <id>`"))
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    results_json: list[dict[str, Any]] = []
    exit_code = 0

    for query in args.sessions:
        plan = build_stop_plan(
            reg,
            query,
            account_filter=args.account,
            force=args.force,
            kill=args.kill,
            remove_bg=args.rm,
            home=home,
        )

        if args.dry_run:
            if args.json:
                results_json.append(plan.to_dict())
                continue
            tgts_str = (
                ", ".join(
                    f"{t.account} ({t.kind}{f' · pid {t.pid}' if t.pid else ''})" for t in plan.targets
                )
                if plan.targets
                else "none (not running)"
            )
            items = [
                ("Session", f"{theme.cyan_bold(plan.short_id)}  {theme.dim(plan.session_id)}"),
                ("Targets", tgts_str),
                ("Workspace", short_path(plan.cwd, home) if plan.cwd else "·"),
                ("Options", " · ".join(x for x in ("force" if plan.force else "", "kill" if plan.kill else "", "rm" if plan.remove_bg else "") if x) or "graceful"),
            ]
            for line in render_kv_panel(theme, "Stop Session Plan (dry-run)", items):
                print(line)
            for notice in plan.notices:
                print(f"  {theme.yellow('!')} {notice}")
            for sh_lbl in plan.in_flight_shells[:3]:
                if plan.blocked_by_in_flight:
                    print(f"    {theme.dim('├─')} {theme.dim(truncate_text(sh_lbl, 88))}")
            if plan.blocked_by_in_flight:
                exit_code = 1
            continue

        outcome = execute_stop(plan, reg)
        if args.json:
            results_json.append(outcome.to_dict())
            if outcome.status in ("blocked", "failed"):
                exit_code = 1
            continue

        if outcome.status == "stopped":
            for st in outcome.stopped_targets:
                kind = st["kind"]
                pid_s = f" · pid {st['pid']}" if st.get("pid") else ""
                rm_s = " · removed from roster" if st.get("removed") else ""
                meta_s = f"({kind}{pid_s}{rm_s})"
                print(
                    f"{theme.green_bold('✓')} Stopped {theme.cyan_bold(outcome.short_id)} "
                    f"on {theme.bold(st['account'])} {theme.dim(meta_s)} "
                    f"{theme.dim('— conversation, tasks & scratchpad preserved')}"
                )
        elif outcome.status == "already_stopped":
            print(f"{theme.dim('○')} Session {theme.cyan_bold(outcome.short_id)} is already stopped.")
        elif outcome.status == "blocked":
            exit_code = 1
            for n in outcome.notices:
                print(f"{theme.yellow_bold('!')} {n}", file=sys.stderr)
            for sh_lbl in plan.in_flight_shells[:3]:
                print(f"  {theme.dim('├─')} {theme.dim(truncate_text(sh_lbl, 88))}", file=sys.stderr)
        else:
            exit_code = 1
            for err in outcome.errors:
                print(f"{theme.red_bold('✕')} {outcome.short_id}: {err}", file=sys.stderr)

        if outcome.status != "blocked":
            for n in outcome.notices:
                print(f"  {theme.dim('›')} {theme.dim(n)}")

    if args.json:
        print(json.dumps(results_json[0] if len(results_json) == 1 else results_json, indent=2))
    return exit_code


def cmd_handoff(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    plan = build_handoff_plan(
        reg,
        session_query=args.session,
        to_account=args.to,
        bg=args.bg,
        attach=args.attach,
        stop_source=args.stop_source,
        keep_source=args.keep_source,
        fork=args.fork,
        no_flags=args.no_flags,
        probe_target=args.probe_target,
        extra=getattr(args, "extra", None),
        home=home,
    )

    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
        if args.dry_run:
            return 0
    else:
        mode_str = "background + attach" if plan.attach else ("background" if plan.bg else "foreground")
        items = [
            ("Session", f"{theme.cyan_bold(plan.short_id)}  {theme.dim(plan.session_id)}"),
            ("From", f"{plan.source_account or 'shared transcript'}  {theme.dim(f'({plan.source_mode})')}"),
            ("To", f"{theme.green_bold(plan.target_account)}  {theme.dim(plan.target_email)}"),
            ("Mode", mode_str + (" · forked" if plan.fork else "")),
            ("Workspace", short_path(plan.cwd, home)),
            ("Tasks", format_tasks_plain(plan.tasks)),
        ]
        if plan.pin_task_list:
            items.append(("TaskList", f"pinned CLAUDE_CODE_TASK_LIST_ID={plan.short_id}…"))
        items.append(("Command", " ".join(plan.command)))

        for line in render_kv_panel(theme, "Session Handoff Plan" if args.dry_run else "Handing Off Session", items):
            print(line)
        for notice in plan.notices:
            print(f"  {theme.yellow('!')} {notice}")
        for sh_lbl in plan.in_flight_shells[:3]:
            if not plan.stop_source and plan.in_flight:
                print(f"    {theme.dim('├─')} {theme.dim(truncate_text(sh_lbl, 88))}")

    if args.dry_run:
        return 0
    return execute_handoff(plan, reg)


def cmd_sync(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    report = sync_all(
        reg,
        home=home,
        update_settings_env=not args.no_settings_env,
        clone_legacy_tmp=args.clone_tmp,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
        return 0

    print(
        f"{theme.green_bold('✓')} Synced {report.accounts_synced} accounts "
        f"({len(reg['shared_subdirs'])} shared dirs, {report.links_created} links updated, "
        f"{report.files_merged} files merged, {report.wrappers_written} wrappers, "
        f"{len(report.shell_loaders)} shell loaders)."
    )
    for w in report.warnings:
        print(f"  {theme.yellow('!')} {w}", file=sys.stderr)
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    name = validate_account_name(args.name)
    if name in account_map(reg):
        raise ValueError(f"Account '{name}' already exists.")

    cdir = pathlib.Path(args.config_dir).expanduser() if args.config_dir else (home / f".claude-{name}")
    cdir.mkdir(mode=0o700, parents=True, exist_ok=True)

    if not (cdir / "settings.json").exists():
        for existing in reg.get("accounts", []):
            src_s = pathlib.Path(existing["config_dir"]) / "settings.json"
            if src_s.is_file():
                shutil.copy2(src_s, cdir / "settings.json")
                break

    pri = args.priority or (max((a.get("priority", 0) for a in reg["accounts"]), default=0) + 1)
    disp = (args.display or name[:2]).upper()
    reg["accounts"].append(
        {
            "name": name,
            "command": f"claude-{name}",
            "wrapper": f"claude-{name}",
            "config_dir": str(cdir),
            "export_config_dir": True,
            "email": args.email or "",
            "display_name": disp,
            "priority": pri,
        }
    )
    save_registry(reg, home=home)
    sync_all(reg, home=home)

    print(f"{theme.green_bold('✓')} Provisioned account {theme.bold(name)} ({args.email or 'no email'}) at {short_path(str(cdir), home)}")
    print("  Next steps:")
    print(f"    1. Set 1-year token : {theme.cyan(f'claude-hub token {name}')}")
    print(f"       (or Keychain)    : {theme.cyan(f'claude-{name} auth login')}")
    print("    2. Reload shell     : source ~/.config/fish/config.fish  # or ~/.zshrc / ~/.bashrc")
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    name = args.name.strip().lower()
    if name == "default":
        raise ValueError("Cannot remove the 'default' account profile.")
    amap = account_map(reg)
    if name not in amap:
        raise ValueError(f"Unknown account '{name}'.")

    acc = amap[name]
    reg["accounts"] = [a for a in reg["accounts"] if a["name"] != name]
    save_registry(reg, home=home)

    wp = bin_dir(home) / acc["wrapper"]
    wp.unlink(missing_ok=True)
    sync_all(reg, home=home)

    cdir = pathlib.Path(acc["config_dir"])
    if args.delete_dir and cdir.is_dir():
        shutil.rmtree(cdir)
        print(f"{theme.green_bold('✓')} Removed account {theme.bold(name)} and deleted {short_path(str(cdir), home)}")
    else:
        print(f"{theme.green_bold('✓')} Unregistered account {theme.bold(name)} (kept {short_path(str(cdir), home)}; pass --delete-dir to remove it)")
    return 0


def cmd_priority(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)
    name = args.name.strip().lower()
    for acc in reg["accounts"]:
        if acc["name"] == name:
            acc["priority"] = args.priority
            save_registry(reg, home=home)
            print(f"{theme.green_bold('✓')} Set priority for {theme.bold(name)} -> {args.priority}")
            return 0
    raise ValueError(f"Unknown account '{name}'.")


def cmd_token(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    name = args.account.strip().lower()
    if name not in account_map(reg):
        raise ValueError(f"Unknown account '{name}'. Available: {', '.join(account_map(reg))}")

    if args.from_stdin:
        raw = sys.stdin.read()
        tf, mf, masked = save_account_token(reg, name, raw, home=home)
    elif args.file:
        raw = pathlib.Path(args.file).expanduser().read_text(encoding="utf-8")
        tf, mf, masked = save_account_token(reg, name, raw, home=home)
    else:
        tf, mf, masked = interactive_setup_token(reg, name, home=home)

    print(f"{theme.green_bold('✓')} Saved 1-year token for {theme.bold(name)} ({masked}) -> {short_path(str(tf), home)} (0600)")
    print(f"  {theme.dim('Metadata:')} {short_path(str(mf), home)}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    report = run_doctor(reg, home=home, probe=args.probe, fix=args.fix)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
        return 1 if report.failures else 0

    for line in render_header(theme, "claude-hub doctor", f"v{__version__}"):
        print(line)

    for c in report.checks:
        if c.level == "PASS":
            tag = theme.green_bold("✓ PASS")
        elif c.level == "WARN":
            tag = theme.yellow_bold("! WARN")
        else:
            tag = theme.red_bold("✕ FAIL")
        print(f"  {tag}  {theme.dim(c.category.ljust(9))}  {c.message}")

    if report.probes:
        print()
        print(theme.bold("Live API & Quota Probes"))
        print(theme.dim("─" * min(term_width(), 72)))
        for acc in sorted(reg["accounts"], key=lambda a: a.get("priority", 99)):
            res = report.probes.get(acc["name"])
            if not res:
                continue
            if res.status == "OK":
                badge = theme.badge_ok("OK")
            elif res.status == "LIMITED":
                badge = theme.badge_warn("LIMITED")
            else:
                badge = theme.badge_err(res.status)
            print(f"  {theme.bold(acc['name'].ljust(12))}  {badge}  {theme.dim(_compact_limit_msg(res.message))}")

    print()
    summary_color = theme.red_bold if report.failures else (theme.yellow_bold if report.warnings else theme.green_bold)
    print(summary_color(f"Doctor finished: {report.failures} failure(s), {report.warnings} warning(s)."))
    return 1 if report.failures else 0


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, argparse.ArgumentParser]]:
    p = argparse.ArgumentParser(
        prog="claude-hub",
        add_help=False,
        description="Unified multi-account infrastructure, shared state, and seamless session handoff for Claude Code.",
    )
    p.add_argument("-h", "--help", action="store_true", help="Show help message")
    p.add_argument("-V", "--version", action="version", version=f"claude-hub {__version__}")
    p.add_argument("--color", choices=["auto", "always", "never"], default="auto", help="Color output mode")
    sub = p.add_subparsers(dest="cmd")

    sp_map: dict[str, argparse.ArgumentParser] = {}

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default=argparse.SUPPRESS,
        help="Color output mode",
    )

    def _add_sub(name: str, *, aliases: tuple[str, ...] = (), **kwargs: Any) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, aliases=list(aliases), parents=[common], **kwargs)
        sp_map[name] = sp
        for al in aliases:
            sp_map[al] = sp
        return sp

    # help
    p_hl = _add_sub("help", help="Show usage guide or detailed help for a subcommand")
    p_hl.add_argument("topic", nargs="?", default=None, help="Subcommand to inspect")

    # init
    p_in = _add_sub("init", help="Auto-discover existing ~/.claude* profiles and bootstrap claude-hub")
    p_in.add_argument("--force", action="store_true", help="Re-discover and overwrite accounts.json")
    p_in.add_argument("--exclude", action="append", help="Profile name(s) to skip during discovery")
    p_in.add_argument("--no-clone-tmp", action="store_true", help="Do not clone existing /tmp scratchpads")
    p_in.add_argument("--install-shell", action="store_true", help="Append loader source hook to shell RC files")
    p_in.add_argument("--shell", action="append", choices=["fish", "zsh", "bash"], help="Target shell(s) for --install-shell")
    p_in.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_in.set_defaults(func=cmd_init)

    # status
    p_st = _add_sub(
        "status",
        aliases=("accounts",),
        help="Show all accounts, auth methods, live sessions, and quota status",
    )
    p_st.add_argument("--probe", action="store_true", help="Run concurrent live API & quota check")
    p_st.add_argument("--cli-probe", action="store_true", help="Probe via Claude CLI subprocess instead of direct HTTP")
    p_st.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_st.set_defaults(func=cmd_status)

    # usage
    p_us = _add_sub(
        "usage",
        aliases=("quota",),
        help="Show live 5h & 7d quota progress bars, reset countdowns, and recommended account",
    )
    p_us.add_argument("--cached", action="store_true", help="Use cached usage data if <5m old")
    p_us.add_argument("--local", action="store_true", help="Show local shared session/task/scratchpad telemetry (zero network unless --live)")
    p_us.add_argument("--live", action="store_true", help="Combine live API quotas with --local summary")
    p_us.add_argument("--zero-cost", action="store_true", help="Prefer macOS Keychain /api/oauth/usage (0 inference tokens) when available")
    p_us.add_argument("--account", help="Check a single account")
    p_us.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_us.set_defaults(func=cmd_usage)

    # sessions
    p_se = _add_sub(
        "sessions",
        aliases=("ps",),
        help="Show live, background, and recent sessions across all accounts",
    )
    p_se.add_argument("--all", action="store_true", help="Include recent non-running transcripts")
    p_se.add_argument("--cwd", nargs="?", const="", default=None, help="Filter to current directory (or path)")
    p_se.add_argument("--account", help="Filter to a single account")
    p_se.add_argument("--limit", type=int, default=20, help="Maximum rows to show")
    p_se.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_se.set_defaults(func=cmd_sessions)

    # handoff / adopt
    def _add_handoff_flags(sp: argparse.ArgumentParser, *, default_bg: bool, default_attach: bool) -> None:
        sp.add_argument("session", nargs="?", default="latest", help="Session UUID, 8-char ID, or 'latest'")
        sp.add_argument("--to", required=True, help="Target account name (or 'auto')")
        sp.add_argument("--bg", action="store_true", default=default_bg, help="Launch resumed session in target background daemon")
        sp.add_argument("--attach", action="store_true", default=default_attach, help="Attach terminal to target background session (implies --bg)")
        sp.add_argument("--stop-source", action="store_true", help="Force-stop source background worker before resuming")
        sp.add_argument("--keep-source", action="store_true", help="Never stop source background worker")
        sp.add_argument("--fork", action="store_true", help="Fork session ID while keeping shared task list ID pinned")
        sp.add_argument("--no-flags", action="store_true", help="Do not carry over model/effort/permission respawn flags")
        sp.add_argument("--probe-target", action="store_true", help="When --to auto, check candidate accounts live")
        sp.add_argument("--dry-run", action="store_true", help="Preview handoff plan without modifying state or launching")
        sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON plan")

    p_ho = _add_sub(
        "handoff",
        aliases=("switch",),
        help="Seamlessly resume a session (tasks, plans & scratchpad) on another account",
    )
    _add_handoff_flags(p_ho, default_bg=False, default_attach=False)
    p_ho.set_defaults(func=cmd_handoff)

    p_ad = _add_sub(
        "adopt",
        aliases=("bg-adopt",),
        help="Hand off a session directly into target account's background daemon and attach",
    )
    _add_handoff_flags(p_ad, default_bg=True, default_attach=True)
    p_ad.set_defaults(func=cmd_handoff)

    # stop
    p_sp = _add_sub(
        "stop",
        aliases=("kill",),
        help="Gracefully stop live background or foreground session(s) by ID (preserves transcript, tasks & scratchpad)",
    )
    p_sp.add_argument("sessions", nargs="+", help="One or more session UUIDs or 8-char short IDs")
    p_sp.add_argument("--account", help="Only stop the session on this specific account")
    p_sp.add_argument("-f", "--force", action="store_true", help="Stop even if background shell commands are still in flight")
    p_sp.add_argument("-k", "--kill", action="store_true", help="Escalate to SIGKILL if process does not exit gracefully")
    p_sp.add_argument("--rm", action="store_true", help="Also remove stopped background entry from `claude agents` (keeps conversation)")
    p_sp.add_argument("--dry-run", action="store_true", help="Preview stop plan without sending signals")
    p_sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sp.set_defaults(func=cmd_stop)

    # sync
    p_sy = _add_sub("sync", help="Reconcile shared state symlinks, persistent tmpdir, wrappers, and shell loaders")
    p_sy.add_argument("--no-settings-env", action="store_true", help="Skip setting CLAUDE_CODE_TMPDIR in settings.json")
    p_sy.add_argument("--clone-tmp", action="store_true", help="Also clone missing files from legacy /tmp/claude-<uid>")
    p_sy.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sy.set_defaults(func=cmd_sync)

    # add
    p_add = _add_sub("add", help="Provision a new Claude Code account profile")
    p_add.add_argument("name", help="Short account name (e.g. work2)")
    p_add.add_argument("email", nargs="?", default="", help="Account email address")
    p_add.add_argument("--display", help="Short 2-char display tag")
    p_add.add_argument("--priority", type=int, help="Fallback priority for --to auto (lower = preferred)")
    p_add.add_argument("--config-dir", help="Custom config directory path (default: ~/.claude-<name>)")
    p_add.set_defaults(func=cmd_add)

    # remove
    p_rm = _add_sub("remove", aliases=("rm",), help="Unregister an account profile")
    p_rm.add_argument("name", help="Account name to unregister")
    p_rm.add_argument("--delete-dir", action="store_true", help="Also delete the profile's ~/.claude-<name> directory")
    p_rm.set_defaults(func=cmd_remove)

    # priority
    p_pr = _add_sub("priority", help="Set fallback priority for --to auto")
    p_pr.add_argument("name", help="Account name")
    p_pr.add_argument("priority", type=int, help="Priority integer (lower = chosen first)")
    p_pr.set_defaults(func=cmd_priority)

    # token
    p_tk = _add_sub("token", help="Mint or store a 1-year OAuth setup-token for an account (0600)")
    p_tk.add_argument("account", help="Target account name")
    p_tk.add_argument("--from-stdin", action="store_true", help="Read token non-interactively from stdin")
    p_tk.add_argument("--file", help="Read token non-interactively from a file")
    p_tk.set_defaults(func=cmd_token)

    # doctor
    p_dr = _add_sub("doctor", help="Audit symlinks, persistent tmpdir, secret hygiene, and MCP parity")
    p_dr.add_argument("--probe", action="store_true", help="Run concurrent live API & quota probes")
    p_dr.add_argument("--fix", action="store_true", help="Auto-remediate symlinks, wrappers, and permissions first")
    p_dr.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_dr.set_defaults(func=cmd_doctor)

    return p, sp_map


def main(argv: list[str] | None = None) -> int:
    parser, subparsers = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in raw:
        idx = raw.index("--")
        passthrough = raw[idx + 1 :]
        raw = raw[:idx]

    args, unknown = parser.parse_known_args(raw)

    # Rich grouped help on no-args, -h/--help, or `help` subcommand
    if args.cmd is None or (args.help and args.cmd is None):
        theme = _make_theme(args)
        print(render_help_overview(theme))
        return 0
    if args.cmd == "help":
        return cmd_help(args, parser, subparsers)

    if args.cmd in ("handoff", "switch", "adopt", "bg-adopt"):
        args.extra = unknown + passthrough
    elif unknown or passthrough:
        parser.error(f"unrecognized arguments: {' '.join(unknown + passthrough)}")

    if getattr(args, "attach", False):
        args.bg = True

    try:
        return int(args.func(args))
    except (FileNotFoundError, LookupError, ValueError, KeyError, RuntimeError, PermissionError) as exc:
        theme = _make_theme(args)
        print(f"{theme.red_bold('error:')} {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
