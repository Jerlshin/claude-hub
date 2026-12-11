"""Command-line interface for claude-hub."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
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
from claude_hub.compat import IS_WINDOWS, prepare_console, safe_rmtree, same_path
from claude_hub.config import (
    account_map,
    build_default_registry,
    load_registry,
    registry_path,
    save_registry,
    validate_account_name,
)
from claude_hub.doctor import run_doctor
from claude_hub.handoff import (
    build_handoff_plan,
    build_live_switch_plan,
    build_pool_plan,
    execute_handoff,
    execute_live_switch,
    execute_pool,
)
from claude_hub.paths import account_wrapper_path, bin_dir, resolve_home, shared_dir, short_path
from claude_hub.router import (
    clamp_threshold,
    ensure_router_running,
    get_router_status,
    load_router_config,
    query_router_routes,
    router_log_path,
    router_request,
    save_router_config,
    start_router_daemon,
    stop_router_daemon,
)
from claude_hub.sessions import (
    collect_sessions,
    find_recent_transcripts,
    format_live_children_badge,
    format_tasks_plain,
    serialize_session,
)
from claude_hub.stop import build_stop_plan, execute_stop
from claude_hub.sync import install_shell_rc_hooks, sync_all
from claude_hub.ui import (
    Column,
    Theme,
    elide_path,
    pad_cell,
    render_header,
    render_kv_panel,
    render_scale_ruler,
    render_table,
    should_use_color,
    term_width,
    truncate_text,
)
from claude_hub.usage import (
    VALID_ROUTING_POLICIES,
    AccountUsage,
    collect_local_usage_summary,
    compute_fleet_summary,
    fetch_all_usage,
    format_countdown,
    get_cached_usage,
    load_usage_history,
    recommend_account,
    usage_trend_points,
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
    w = min(term_width(), 100)
    rule = theme.dim("─" * min(w, 90))
    wrapper = "claude-<acct>.cmd" if IS_WINDOWS else "claude-<acct>"
    reload_hint = ". $PROFILE" if IS_WINDOWS else "exec $SHELL"
    shell_flag = " --shell powershell" if IS_WINDOWS else ""

    def row(cmd: str, shortcut: str, desc: str) -> str:
        c_col = theme.cyan_bold(cmd.ljust(24))
        s_col = theme.dim(shortcut.ljust(17)) if shortcut else " " * 17
        return f"  {c_col} {s_col} {desc}"

    def section(title: str, note: str = "") -> str:
        return f"{theme.bold(title)}" + (f"  {theme.dim(note)}" if note else "")

    def ex(cmd: str, comment: str = "") -> str:
        line = f"     {theme.dim('$')} {theme.cyan(cmd)}"
        if not comment:
            return line
        if len(cmd) > 44:  # long command: put the comment on its own line
            return f"{line}\n{' ' * 9}{theme.dim('# ' + comment)}"
        return f"{line}{' ' * (46 - len(cmd))}{theme.dim('# ' + comment)}"

    def heading(text: str) -> str:
        return f"  {theme.green_bold(text)}"

    lines = [
        f"{theme.bold('claude-hub')}  {theme.dim(f'v{__version__}')}  "
        f"{theme.dim('— one pool, every account, zero restarts · macOS · Linux · Windows')}",
        rule,
        "",
        section("USAGE"),
        f"  {theme.cyan('claude-hub')} {theme.dim('[--color auto|always|never]')} {theme.bold('<command>')} {theme.dim('[options]')}",
        f"  {theme.cyan('claude-hub launch')} {theme.bold('<account>')} {theme.dim('[claude args…]')}"
        f"     {theme.dim(f'(same as {wrapper})')}",
        "",
        section("SET UP"),
        row("init [--install-shell]", "", "Discover profiles, build shared state & wrappers"),
        row("add <name> [email]", "", "Create an account profile and its wrapper"),
        row("token <account>", "", "Mint or store the account's 1-year setup-token (0600)"),
        row("launch <acct> [args]", wrapper, "Run Claude Code as an account; args pass through"),
        "",
        section("POOL, SWITCH & QUOTAS", "(sessions keep running: shells, monitors & context stay alive)"),
        row("pool [-a a,b]", "claude-pool", "One session backed by all (or selected) accounts"),
        row("switch [ID] --to <X>", "claude-switch", "Move a running session to another account in place"),
        row("usage [--watch]", "claude-usage", "Fleet capacity, 5h/7d quota graph & recommendation"),
        row("status [--probe]", "claude-accounts", "Accounts, auth source, live sessions & quota status"),
        row("sessions [--all]", "claude-sessions", "Sessions, routing (⚡), running shells & monitors"),
        row("router [action]", "claude-router", "Loopback router: status, failover, threshold & policy"),
        "",
        section("HAND OFF & STOP", "(for sessions that are stopped or not routed)"),
        row("handoff [ID] --to <X>", "claude-handoff", "Live-switch if routed, else resume/fork elsewhere"),
        row("adopt [ID] --to <X>", "claude-adopt", "Resume in another account's background daemon"),
        row("stop <ID...>", "claude-stop", "Stop sessions by ID (protects running shells)"),
        "",
        section("MAINTENANCE"),
        row("remove <name>", "", "Unregister an account (keeps its profile dir)"),
        row("priority <name> <n>", "", "Fallback order for --to auto (lower = preferred)"),
        row("sync", "", "Repair links, scratchpad, wrappers & shell loaders"),
        row("doctor [--fix|--probe]", "", "Audit links, permissions, PATH, router & secrets"),
        row("help [command]", "", "This overview, or full help for one command"),
        "",
        section("EXAMPLES"),
        "",
        heading("1. First run"),
        ex(f"claude-hub init --install-shell{shell_flag}", "discover profiles, hook your shell"),
        ex(reload_hint, "reload the shell"),
        ex("claude-hub add work you@company.com", "add another account"),
        ex("claude-hub token work", "1-year token (or: claude-work auth login)"),
        "",
        heading("2. Pool accounts in one session"),
        f"     {theme.dim('Rotates to the next account before a cap is hit (default 96% of the 5h or 7d window),')}",
        f"     {theme.dim('spends the quota that resets soonest first (smart policy) and retries 429/401s:')}",
        ex("claude-pool", "every healthy account"),
        ex("claude-pool -a work,backup --threshold 95", "only these accounts, rotate at 95%"),
        ex("claude-pool --resume 3e9e32c0", "continue an existing session in the pool"),
        "",
        heading("3. Watch quotas and switch a running session"),
        ex("claude-usage --watch", "live 5h/7d dashboard"),
        ex("claude-sessions", "⚡ marks live-switchable sessions"),
        ex("claude-switch 3e9e32c0 --to backup", "next request bills to backup"),
        ex("claude-switch --to auto", "best account for the latest session"),
        ex("claude-switch 3e9e32c0 --pool work,backup", "limit its rotation pool"),
        "",
        heading("4. Tune the router"),
        ex("claude-router status", "port, threshold, policy & live slots"),
        ex("claude-router threshold 96", "pre-switch threshold (50-99)"),
        ex("claude-router policy smart", "smart | headroom | priority"),
        ex("claude-router failover on", "proactive + 429/401 failover (or off)"),
        "",
        heading("5. Sessions started with --direct, or already stopped"),
        ex("claude-handoff 3e9e32c0 --to backup --fork", "keep the old window, continue on backup"),
        ex("claude-handoff 3e9e32c0 --to backup --stop-source", "note running shells, stop, resume"),
        ex("claude-adopt 3e9e32c0 --to backup", "resume in backup's background daemon"),
        "",
        heading("6. Launch flags (any claude-<acct> wrapper or claude-hub launch)"),
        f"     {theme.dim('Sessions start with --dangerously-skip-permissions unless you opt out:')}",
        ex("claude-work --safe-permissions", "keep permission prompts (also: claude-pool)"),
        ex("claude-work --login", "interactive login instead of the 1-year token"),
        ex("claude-work --direct", "bypass the router for this run"),
        ex("claude-hub doctor --fix --probe", "repair the setup and check every account"),
        "",
        theme.dim("Run `claude-hub help <command>` or `claude-hub <command> -h` for every option."),
        theme.dim("Docs & troubleshooting: https://github.com/Jerlshin/claude-hub"),
    ]
    return "\n".join(lines)


def cmd_help(args: argparse.Namespace, parser: argparse.ArgumentParser, subparsers: dict[str, argparse.ArgumentParser]) -> int:
    theme = _make_theme(args)
    topic = getattr(args, "topic", None)
    if topic:
        if topic in ("launch", "exec"):
            from claude_hub.launcher import launch_help_text

            print(launch_help_text())
            return 0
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
        sh_dir = short_path(str(pathlib.Path(reg["shared_dir"]) / "shell"), home)
        sep = "\\" if IS_WINDOWS else "/"
        if IS_WINDOWS:
            print(f"    PowerShell : . {sh_dir}{sep}claude.ps1   (or: claude-hub init --install-shell --shell powershell)")
            print(f"    Git Bash   : source {sh_dir}{sep}claude.bash")
            print(theme.dim(f"    cmd.exe    : add {short_path(str(bin_dir(home)), home)} to PATH to use the .cmd wrappers"))
        else:
            print(f"    Fish : source {sh_dir}/claude.fish")
            print(f"    Zsh  : source {sh_dir}/claude.zsh")
            print(f"    Bash : source {sh_dir}/claude.bash")
            print(f"    pwsh : . {sh_dir}/claude.ps1")
    for warning in report.warnings:
        print(f"  {theme.yellow_bold('!')} {warning}")
    return 0


def _shell_reload_hint() -> str:
    if IS_WINDOWS:
        return ". $PROFILE  # PowerShell (cmd.exe: open a new window)"
    return "source ~/.config/fish/config.fish  # or ~/.zshrc / ~/.bashrc"


def _format_window_reset(
    u: AccountUsage,
    window: str,
    theme: Theme,
) -> str:
    """Format reset time and status note for a specific window (5h or 7d)."""
    if window == "5h":
        stat = u.five_hour_status
        reset_ts = u.five_hour_reset
        pct = u.five_hour_pct
        if stat == "rejected":
            return theme.red_bold(f"cap hit · resets {format_countdown(reset_ts)}")
        if u.status == "LIMITED" and u.seven_day_status == "rejected":
            return theme.dim("blocked by 7d cap")
        if stat == "allowed_warning" or (pct is not None and pct >= 85.0):
            cd = format_countdown(reset_ts) if reset_ts else "active"
            return theme.yellow(f"resets {cd}")
        if reset_ts:
            return theme.dim(f"resets {format_countdown(reset_ts)}")
        return theme.dim("·")

    stat = u.seven_day_status
    reset_ts = u.seven_day_reset
    pct = u.seven_day_pct
    if stat == "rejected":
        return theme.red_bold(f"cap hit · resets {format_countdown(reset_ts)}")
    if u.status == "LIMITED" and u.five_hour_status == "rejected":
        cd = format_countdown(reset_ts) if reset_ts else "·"
        return theme.dim(f"resets {cd} (5h cap active)")
    if stat == "allowed_warning" or (pct is not None and pct >= 85.0):
        cd = format_countdown(reset_ts) if reset_ts else "active"
        return theme.yellow(f"resets {cd}")
    if reset_ts:
        return theme.dim(f"resets {format_countdown(reset_ts)}")
    return theme.dim("·")


def _format_pct_cell(pct: float | None, theme: Theme, *, rejected: bool = False, warning: bool = False) -> str:
    if pct is None:
        return theme.dim("  · ")
    s = f"{int(round(max(0.0, min(100.0, float(pct))))):3d}%"
    if rejected or pct >= 90.0:
        return theme.red_bold(s)
    if warning or pct >= 70.0:
        return theme.yellow_bold(s)
    return theme.bold(s)


def _render_usage_once(
    args: argparse.Namespace,
    home: pathlib.Path,
    reg: dict[str, Any],
    accounts: list[dict[str, Any]],
    theme: Theme,
) -> int:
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
    rcfg = load_router_config(home)
    best_acc, best_u, soonest = recommend_account(
        accounts,
        usage_map,
        policy=str(rcfg.get("policy", "smart")),
        threshold=float(rcfg.get("switch_threshold", 96.0)),
    )
    fleet = compute_fleet_summary(accounts, usage_map)

    if args.json:
        payload: dict[str, Any] = {
            "version": __version__,
            "elapsed_seconds": elapsed,
            "fleet": fleet,
            "accounts": [usage_map[a["name"]].to_dict() for a in accounts if a["name"] in usage_map],
            "recommended": best_acc["name"] if best_acc else None,
            "next_reset": {"accounts": soonest[0], "reset_at": soonest[1]} if soonest else None,
        }
        if local_summary is not None:
            payload["local"] = local_summary
        print(json.dumps(payload, indent=2))
        return 0

    # Gather lightweight local live-session & router context (no extra API calls)
    live_sessions = collect_sessions(reg, home=home, include_children=False)
    router_st = get_router_status(home)
    history = load_usage_history(home)

    live_by_acct: dict[str, list[dict[str, Any]]] = {}
    for s in live_sessions:
        if not (s.get("bg_live") or s.get("fg_live")):
            continue
        active_acct = s.get("routed_account") or s.get("bg_account") or s.get("account")
        if active_acct:
            live_by_acct.setdefault(active_acct, []).append(s)

    n_ok = fleet["ready_accounts"]
    n_lim = fleet["limited_accounts"]
    n_err = fleet["needs_auth_accounts"]

    summary_parts = [f"{len(accounts)} configured"]
    if n_ok:
        summary_parts.append(theme.green(f"{n_ok} ready"))
    if n_lim:
        summary_parts.append(theme.yellow(f"{n_lim} limited"))
    if n_err:
        summary_parts.append(theme.red(f"{n_err} needs auth"))

    source_note = (
        "cached (<5m)"
        if (args.cached and all(u.cached for u in usage_map.values()))
        else f"live concurrent ({elapsed:.2f}s)"
    )
    if router_st.get("running"):
        fo = f"auto @{int(round(float(router_st.get('switch_threshold', 96))))}% · {router_st.get('policy', 'smart')}" if router_st.get("auto_failover") else "failover OFF"
        source_note += f"  {theme.dim('·')}  router {theme.green('●')} 127.0.0.1:{router_st['port']} {theme.dim(f'({fo})')}"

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

    # Compact 1-line-per-account mode
    if getattr(args, "compact", False):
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
    else:
        tw = term_width()
        # 1. Unified Fleet Capacity Graph (when multiple accounts or authenticated accounts exist)
        n_auth = fleet["authenticated_accounts"]
        if n_auth > 0 and len(accounts) > 1:
            pool_w = max(20, min(36, tw - 56))
            eff_seats = fleet["effective_seats_free"]
            tot_seats = fleet["total_seats"]
            eff_pct = fleet["effective_free_pct"]
            rule_w = min(tw, max(76, pool_w + 54))

            print(
                f"{theme.bold('UNIFIED FLEET CAPACITY')}  "
                f"{theme.dim(f'({n_ok}/{len(accounts)} ready · {eff_seats:.2f}/{tot_seats:.2f} effective seats free · {int(round(eff_pct))}% usable)')}"
            )
            print(theme.dim("─" * rule_w))

            u5_avg = fleet["five_hour_avg_pct"]
            u7_avg = fleet["seven_day_avg_pct"]
            bar_pool_5h = theme.meter_bar(u5_avg, width=pool_w, tone="green", track="░")
            bar_pool_7d = theme.meter_bar(u7_avg, width=pool_w, tone="cyan", track="░")
            u5_lbl = f"{int(round(u5_avg)):3d}% used" if u5_avg is not None else "  · used"
            u7_lbl = f"{int(round(u7_avg)):3d}% used" if u7_avg is not None else "  · used"
            u5_seats = fleet["usable_5h_seats_free"]
            u7_seats = fleet["usable_7d_seats_free"]
            print(
                f"  {theme.bold('5h Session Pool')}  {bar_pool_5h}  {u5_lbl}  "
                f"{theme.dim(f'· {u5_seats:.2f}/{tot_seats:.2f} seats usable')}"
            )
            print(
                f"  {theme.bold('7d Weekly Pool ')}  {bar_pool_7d}  {u7_lbl}  "
                f"{theme.dim(f'· {u7_seats:.2f}/{tot_seats:.2f} seats usable')}"
            )

            # Proportional stacked headroom bar across accounts
            palette = ("green", "cyan", "blue", "magenta", "yellow")
            segs: list[tuple[str, float, str]] = []
            legend_parts: list[str] = []
            color_swatches = {
                "green": theme.green("■"),
                "cyan": theme.cyan("■"),
                "blue": theme.blue("■"),
                "magenta": theme.magenta("■"),
                "yellow": theme.yellow("■"),
            }
            c_idx = 0
            for item in fleet["headroom_breakdown"]:
                aname = item["account"]
                ef = float(item["effective_free_pct"])
                if ef > 0:
                    cname = palette[c_idx % len(palette)]
                    c_idx += 1
                    segs.append((aname, ef, cname))
                    legend_parts.append(f"{color_swatches[cname]} {aname} {int(round(ef))}%")
                else:
                    legend_parts.append(f"{theme.dim('□')} {theme.dim(f'{aname} 0%')}")

            stk = theme.stacked_bar(segs, total=float(n_auth * 100), width=pool_w)
            print(
                f"  {theme.bold('Usable Headroom')}  {stk}  {theme.green_bold(f'{int(round(eff_pct)):3d}% free')}  "
                f"{theme.dim(f'· {eff_seats:.2f}/{tot_seats:.2f} effective seats')}"
            )
            if legend_parts:
                print(f"  {' ' * 17}{'  '.join(legend_parts)}")
            print()

        # 2. Per-Account Dual-Window Graph (both 5h Session AND 7d Weekly on shared 0..100% scale)
        name_w = max(10, max((len(a["name"]) + 2 for a in accounts), default=10))
        stat_w = 10  # "◐ LIMITED" is 9 chars
        win_w = 3  # matches "WIN" header width cleanly
        used_w = 4  # "100%"
        reset_budget = 28
        fixed_cols = name_w + 2 + stat_w + 2 + win_w + 2 + 2 + used_w + 2 + reset_budget
        bar_w = max(16, min(40, tw - fixed_cols))
        ruler = render_scale_ruler(bar_w, framed=True)
        total_rule_w = min(tw, name_w + 2 + stat_w + 2 + win_w + 2 + (bar_w + 2) + 2 + used_w + 2 + reset_budget)

        hdr = (
            f"{theme.dim(pad_cell('ACCOUNT', name_w))}  "
            f"{theme.dim(pad_cell('STATUS', stat_w))}  "
            f"{theme.dim(pad_cell('WIN', win_w))}  "
            f"{theme.dim(ruler)}  "
            f"{theme.dim(pad_cell('USED', used_w, 'right'))}  "
            f"{theme.dim('RESETS / DETAILS')}"
        )
        print(theme.bold("QUOTA GRAPH  (5h Session & 7d Weekly)"))
        print(hdr)
        print(theme.dim("─" * total_rule_w))

        blank_left = f"{' ' * name_w}  {' ' * stat_w}  "

        for idx, acc in enumerate(accounts):
            name = acc["name"]
            u = usage_map[name]
            is_best = bool(best_acc and best_acc["name"] == name)

            name_cell = theme.green_bold(f"★ {name}") if is_best else f"  {theme.bold(name)}"

            if u.status == "OK":
                has_warn = u.five_hour_status == "allowed_warning" or u.seven_day_status == "allowed_warning"
                badge = theme.yellow_bold("▲ WARN") if has_warn else theme.badge_ok("OK")
            elif u.status == "LIMITED":
                badge = theme.badge_warn("LIMITED")
            elif u.status == "REVOKED":
                badge = theme.badge_err("REVOKED")
            else:
                badge = theme.badge_err(u.status)

            acct_sessions = live_by_acct.get(name) or []
            live_tag = ""
            if acct_sessions:
                n_bg = sum(1 for s in acct_sessions if s.get("bg_live"))
                n_fg = sum(1 for s in acct_sessions if s.get("fg_live") and not s.get("bg_live"))
                any_routed = any(s.get("routed") for s in acct_sessions)
                tparts: list[str] = []
                if n_bg:
                    tparts.append(f"bg:{n_bg}")
                if n_fg:
                    tparts.append(f"fg:{n_fg}")
                if any_routed:
                    tparts.append("⚡")
                live_tag = f"  {theme.cyan_bold('[' + ' '.join(tparts) + ']')}"

            if u.status not in ("OK", "LIMITED") and u.five_hour_pct is None and u.seven_day_pct is None:
                action_msg = (
                    theme.red(f"re-authenticate: claude-hub token {name}")
                    if u.status == "REVOKED"
                    else theme.red(u.message)
                )
                print(
                    f"{pad_cell(name_cell, name_w)}  "
                    f"{pad_cell(badge, stat_w)}  "
                    f"{pad_cell(theme.dim('──'), win_w)}  {action_msg}{live_tag}"
                )
                continue

            # Row 1: 5-hour session window
            b5 = theme.meter_bar(
                u.five_hour_pct,
                width=bar_w,
                rejected=(u.five_hour_status == "rejected"),
                warning=(u.five_hour_status == "allowed_warning"),
                tone="green",
                track="·",
            )
            p5 = _format_pct_cell(
                u.five_hour_pct,
                theme,
                rejected=(u.five_hour_status == "rejected"),
                warning=(u.five_hour_status == "allowed_warning"),
            )
            r5 = _format_window_reset(u, "5h", theme)
            win5 = theme.red_bold("5h") if u.five_hour_status == "rejected" else theme.bold("5h")
            print(
                f"{pad_cell(name_cell, name_w)}  "
                f"{pad_cell(badge, stat_w)}  "
                f"{pad_cell(win5, win_w)}  "
                f"{b5}  "
                f"{pad_cell(p5, used_w, 'right')}  "
                f"{r5}{live_tag}"
            )

            # Row 2: 7-day weekly window
            b7 = theme.meter_bar(
                u.seven_day_pct,
                width=bar_w,
                rejected=(u.seven_day_status == "rejected"),
                warning=(u.seven_day_status == "allowed_warning"),
                tone="cyan",
                track="·",
            )
            p7 = _format_pct_cell(
                u.seven_day_pct,
                theme,
                rejected=(u.seven_day_status == "rejected"),
                warning=(u.seven_day_status == "allowed_warning"),
            )
            r7 = _format_window_reset(u, "7d", theme)
            win7 = theme.red_bold("7d") if u.seven_day_status == "rejected" else theme.cyan("7d")
            print(
                f"{blank_left}"
                f"{pad_cell(win7, win_w)}  "
                f"{b7}  "
                f"{pad_cell(p7, used_w, 'right')}  "
                f"{r7}"
            )

            # Optional Row 3: rolling trend sparkline when multi-point history exists
            pts5, rate5 = usage_trend_points(history, name, window="5h")
            pts7, rate7 = usage_trend_points(history, name, window="7d")
            if len(pts5) >= 3 or len(pts7) >= 3 or (len(pts5) >= 2 and pts5[-1] != pts5[0]):
                tbits: list[str] = []
                if len(pts5) >= 2:
                    sp5 = theme.sparkline(pts5)
                    tbits.append(f"5h {sp5}" + (f" {theme.yellow(rate5)}" if rate5 else ""))
                if len(pts7) >= 2:
                    sp7 = theme.sparkline(pts7)
                    tbits.append(f"7d {sp7}" + (f" {theme.yellow(rate7)}" if rate7 else ""))
                if tbits:
                    print(f"{blank_left}{theme.dim('↗')}   {theme.dim('trend: ')}{'  ·  '.join(tbits)}")

            if idx < len(accounts) - 1:
                print()

    # 3. Actionable Recommendation & Proactive Live Switch Hint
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

        # Proactive alert if any live session is running on a high-utilization (>=80%) or LIMITED account
        for acct_name, sess_list in live_by_acct.items():
            if acct_name == best_acc["name"]:
                continue
            au = usage_map.get(acct_name)
            if not au:
                continue
            if au.status == "LIMITED" or au.peak_utilization >= 80.0:
                s0 = sess_list[0]
                sid_s = s0["short_id"]
                peak_i = int(round(au.peak_utilization))
                if s0.get("routed"):
                    cmd_hint = f"claude-switch {sid_s} --to {best_acc['name']}"
                    print(
                        f"  {theme.yellow_bold('⚡ Heads up:')} {theme.bold(acct_name)} is at {theme.red_bold(f'{peak_i}%')} "
                        f"with live routed session {theme.cyan_bold(sid_s)}  {theme.dim('→')}  {theme.cyan(cmd_hint)}"
                    )
                else:
                    cmd_hint = f"claude-handoff {sid_s} --to {best_acc['name']} --fork"
                    print(
                        f"  {theme.yellow_bold('! Heads up:')} {theme.bold(acct_name)} is at {theme.red_bold(f'{peak_i}%')} "
                        f"with live direct session {theme.cyan_bold(sid_s)}  {theme.dim('→')}  {theme.cyan(cmd_hint)}"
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

    if not getattr(args, "watch", None):
        print(theme.dim("\nTip: `claude-pool` (unified station) · `claude-usage --watch` · `claude-switch --to auto`"))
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

    watch_sec = getattr(args, "watch", None)
    if watch_sec is not None:
        interval = max(5, int(watch_sec))
        is_tty = sys.stdout.isatty()
        try:
            while True:
                if is_tty:
                    sys.stdout.write("\x1b[H\x1b[2J")
                    sys.stdout.flush()
                rc = _render_usage_once(args, home, reg, accounts, theme)
                ts_now = time.strftime("%H:%M:%S")
                print(theme.dim(f"\nWatching every {interval}s (updated {ts_now} · press Ctrl+C to exit)"))
                if rc != 0:
                    return rc
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0

    return _render_usage_once(args, home, reg, accounts, theme)


def cmd_status(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)
    live_sessions = collect_sessions(reg, home=home)
    accounts = sorted(reg["accounts"], key=lambda a: a.get("priority", 99))
    router_st = get_router_status(home)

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
        elif auth_kind == "none":
            status_code = "NO_AUTH"
            status_cell = theme.badge_warn("no login")
            status_note = f"run: claude-hub token {name}  (or `{acc['command']} auth login`)"
        else:
            status_code = "KEYCHAIN" if auth_kind == "keychain" else "LOGIN"
            status_cell = theme.badge_muted(auth_kind)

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
                    "router": router_st,
                    "accounts": json_rows,
                },
                indent=2,
            )
        )
        return 0

    if router_st.get("running"):
        fo = theme.green("failover ON") if router_st.get("auto_failover") else theme.dim("failover OFF")
        slots_n = int(router_st.get("active_slots") or 0)
        router_line = (
            f"{theme.green('●')} 127.0.0.1:{router_st['port']}  "
            f"{theme.dim('·')} {fo}  {theme.dim(f'· {slots_n} live routed')}"
        )
    else:
        router_line = theme.dim("standby (auto-starts on launch; run `claude-router start`)")

    meta_items = [
        ("Shared state", short_path(reg["shared_dir"], home)),
        ("Scratchpad", f"{short_path(reg['tmpdir'], home)}  {theme.dim('(CLAUDE_CODE_TMPDIR)')}"),
        ("Live router", router_line),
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

    sessions = collect_sessions(reg, home=home)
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
        sessions = [s for s in sessions if s.get("cwd") and same_path(s["cwd"], cwd_filter)]
    if args.account:
        acct = args.account.strip().lower()
        sessions = [
            s
            for s in sessions
            if s.get("account") == acct
            or s.get("routed_account") == acct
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
    ws_budget = max(24, min(48, tw - 70))

    table_rows: list[tuple[list[str], list[str]]] = []
    for s in sessions:
        acct_str = s["account"] or "·"
        if s.get("fg_accounts") and s.get("bg_accounts"):
            extra_fg = sorted(s["fg_accounts"] - s["bg_accounts"])
            if extra_fg:
                acct_str = f"{acct_str}+{extra_fg[0]}"

        routed = bool(s.get("routed"))
        routed_acct = s.get("routed_account")
        init_acct = s.get("initial_account") or s.get("account")
        if routed and routed_acct and init_acct and routed_acct != init_acct:
            acct_cell = f"{theme.dim(init_acct)}{theme.dim('→')}{theme.green_bold(routed_acct)}"
        else:
            acct_cell = theme.bold(acct_str) if acct_str != "·" else theme.dim("·")

        mode = s["mode"]
        if mode == "BG-LIVE":
            state_cell = theme.badge_info("BG ⚡" if routed else "BG")
        elif mode == "FG-LIVE":
            state_cell = theme.badge_ok("FG ⚡" if routed else "FG")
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
        live_children = list(s.get("live_children") or []) if is_live else []
        child_badge = format_live_children_badge(
            int(s.get("live_shells") or 0),
            int(s.get("live_monitors") or 0),
        )

        if detail:
            is_limit = "limit" in detail.lower()
            prefix = theme.yellow("◐ ") if is_limit else theme.dim("› ")
            line_txt = _compact_limit_msg(detail) if is_limit else detail
            tag = child_badge or (f"{in_flight} in-flight cmd" if in_flight else "")
            suffix = f"  {theme.cyan(f'[{tag}]')}" if tag else ""
            max_det = max(24, tw - (32 if tag else 10))
            sublines.append(prefix + truncate_text(line_txt, max_det) + suffix)
        elif child_badge:
            route_hint = (
                theme.green("live-switchable") if routed else theme.dim("direct — use --fork or --stop-source")
            )
            sublines.append(f"{theme.cyan(f'[{child_badge} live]')}  {route_hint}")
        elif in_flight:
            sublines.append(theme.cyan(f"[{in_flight} in-flight background command(s)]"))
        elif is_live and routed:
            reqs = int(s.get("route_requests") or 0)
            req_s = f" · {reqs} reqs" if reqs else ""
            pool_accts = s.get("pool_accounts")
            if pool_accts:
                pool_s = f" · pool({','.join(pool_accts)})"
            elif s.get("pooled"):
                pool_s = " · pool(all)"
            else:
                pool_s = ""
            sublines.append(theme.dim(f"⚡ routed{pool_s}{req_s} — `claude-switch {s['short_id']} --to auto`"))

        if live_children:
            for ch in live_children[:3]:
                k_tag = theme.yellow("mon") if ch.get("kind") == "monitor" else theme.cyan("sh ")
                cpid = ch["pid"]
                sublines.append(
                    f"  {k_tag} {theme.dim(f'pid {cpid}:')} "
                    f"{theme.dim(truncate_text(str(ch.get('summary') or ''), max(28, tw - 28)))}"
                )
            if len(live_children) > 3:
                sublines.append(theme.dim(f"  … +{len(live_children) - 3} more running command(s)"))

        table_rows.append(
            (
                [
                    theme.cyan_bold(s["short_id"]),
                    acct_cell,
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

    print(
        theme.dim(
            "\nTip: `claude-switch <id> --to auto` (in place, no restart, if ⚡) · "
            "`claude-handoff <id> --to auto` · `claude-stop <id>`"
        )
    )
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


def cmd_pool(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    plan = build_pool_plan(
        reg,
        accounts_raw=args.accounts,
        resume_query=args.resume,
        bg=args.bg,
        attach=args.attach,
        safe_permissions=args.safe_permissions,
        threshold=args.threshold,
        policy=args.policy,
        probe=args.probe,
        extra=getattr(args, "extra", None),
        home=home,
    )

    if args.json:
        print(json.dumps(plan.to_dict(), indent=2))
        if args.dry_run:
            return 0
    else:
        pool_str = (
            theme.green_bold("all configured accounts")
            if plan.all_accounts_mode
            else theme.cyan_bold(", ".join(plan.pool_accounts))
        )
        perms_str = (
            theme.yellow("safe prompts (--safe-permissions)")
            if plan.safe_permissions
            else theme.green("--dangerously-skip-permissions (default)")
        )
        items = [
            ("Pool", pool_str),
            ("Starting", f"{theme.green_bold(plan.initial_account)}  {theme.dim(f'({plan.selection_reason})')}"),
            ("Auto-rotate", f"at {theme.bold(f'{int(round(plan.switch_threshold))}%')}  {theme.dim(f'· policy: {plan.policy} · live switch, no restart')}"),
            ("Permissions", perms_str),
            ("Workspace", short_path(plan.cwd, home)),
        ]
        if plan.resume_session_id:
            items.append(("Resume", f"{theme.cyan_bold(plan.resume_session_id[:8])}  {theme.dim(plan.resume_session_id)}"))
        items.append(("Command", " ".join(plan.command)))

        title = "Unified Pool Plan (dry-run)" if args.dry_run else "Starting Unified Pool Station"
        for line in render_kv_panel(theme, title, items):
            print(line)
        for n in plan.notices:
            print(f"  {theme.green('✓')} {n}")

    if args.dry_run:
        return 0
    return execute_pool(plan, reg, home=home)


def cmd_switch(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    if not args.to and not args.pool and args.threshold is None and not args.policy:
        raise ValueError("Pass `--to <account|auto>` (or `--pool a,b`, `--threshold N`, `--policy ...`).")

    plan = build_live_switch_plan(
        reg,
        session_query=args.session,
        to_account=args.to,
        switch_all=args.all,
        pool_accounts=args.pool,
        switch_threshold=args.threshold,
        policy=args.policy,
        probe_target=args.probe_target,
        home=home,
    )

    if not plan.can_live_switch and args.fallback_handoff and not args.all:
        # Delegate to safe process handoff (--fork protects active shells/monitors automatically)
        ho_args = argparse.Namespace(
            color=getattr(args, "color", "auto"),
            session=args.session,
            to=args.to or "auto",
            bg=False,
            attach=False,
            stop_source=False,
            keep_source=False,
            fork=False,
            restart=True,
            safe_permissions=False,
            no_flags=False,
            probe_target=args.probe_target,
            dry_run=args.dry_run,
            json=args.json,
            extra=getattr(args, "extra", None),
        )
        return cmd_handoff(ho_args)

    if args.dry_run or not plan.can_live_switch:
        if args.json:
            print(json.dumps(plan.to_dict(), indent=2))
            return 0 if (args.dry_run or plan.can_live_switch) else 1

        if plan.can_live_switch:
            items = [
                ("Session", f"{theme.cyan_bold(plan.short_id)}  {theme.dim(plan.session_id or 'all active routed')}"),
                ("From", f"{plan.source_account or '·'}  {theme.dim(f'({plan.source_mode})')}"),
                ("To", f"{theme.green_bold(plan.target_account)}  {theme.dim(plan.target_email)}"),
                ("Router", f"127.0.0.1:{plan.router_port}  {theme.dim('(live switching — no restart)')}"),
            ]
            if plan.pid:
                items.append(("Process", f"pid {plan.pid}  {theme.dim(short_path(plan.cwd, home))}"))
            badge = format_live_children_badge(plan.live_shells, plan.live_monitors)
            if badge:
                items.append(("Preserved", f"{theme.green(badge)}  {theme.dim('(untouched)')}"))
            for line in render_kv_panel(theme, "Live Account Switch Plan (dry-run)", items):
                print(line)
            for n in plan.notices:
                print(f"  {theme.green('✓')} {n}")
            return 0

        print(f"{theme.yellow_bold('!')} Cannot hot-swap {theme.cyan_bold(plan.short_id)} in place: {plan.reason}", file=sys.stderr)
        if plan.live_children:
            print(f"  {theme.bold('Active child processes detected:')}", file=sys.stderr)
            for ch in plan.live_children[:6]:
                k = "monitor" if ch.get("kind") == "monitor" else "shell"
                print(
                    f"    {theme.dim('├─')} [{k}] pid {ch['pid']}: {truncate_text(str(ch.get('summary') or ''), 86)}",
                    file=sys.stderr,
                )
        for n in plan.notices:
            print(f"  {theme.dim('›')} {n}", file=sys.stderr)
        return 0 if args.dry_run else 1

    res = execute_live_switch(plan, home=home)
    if args.json:
        print(json.dumps({"plan": plan.to_dict(), "result": res}, indent=2))
        return 0

    switched_list = res.get("switched") or []
    badge = format_live_children_badge(plan.live_shells, plan.live_monitors)
    kept = f" — {badge}, scratchpad & context untouched" if badge else " — process, scratchpad & context untouched"
    if plan.switch_all:
        print(
            f"{theme.green_bold('✓')} Live-switched {theme.bold(str(len(switched_list)))} routed session(s) "
            f"→ {theme.green_bold(plan.target_account)} {theme.dim('(in place — no restart)')}"
        )
        for sw in switched_list:
            sid_s = (sw.get("session_id") or sw.get("slot") or "")[:8]
            pid_s = f" · pid {sw['pid']}" if sw.get("pid") else ""
            print(f"  {theme.dim('├─')} {theme.cyan_bold(sid_s)}  {sw.get('from_account') or '?'} → {theme.green_bold(sw['to_account'])}{theme.dim(pid_s)}")
    else:
        pid_s = f" (pid {plan.pid})" if plan.pid else ""
        print(
            f"{theme.green_bold('✓')} Live-switched {theme.cyan_bold(plan.short_id)}{theme.dim(pid_s)}: "
            f"{theme.bold(plan.source_account or 'default')} → {theme.green_bold(plan.target_account)} "
            f"{theme.dim(f'(no restart{kept})')}"
        )
        print(theme.dim("  Next API call in that Claude session will automatically use the new account."))
    return 0


def cmd_router(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    action = getattr(args, "action", None) or "status"

    if action == "ensure":
        st = ensure_router_running(home)
        if not getattr(args, "quiet", False):
            if args.json:
                print(json.dumps(st, indent=2))
            else:
                print(f"{theme.green_bold('✓')} Local router active on 127.0.0.1:{st['port']} (pid {st['pid']})")
        return 0

    if action == "start":
        st = start_router_daemon(
            home,
            port=args.port,
            auto_failover=args.auto_failover,
            switch_threshold=args.threshold,
            policy=args.policy,
        )
        if args.json:
            print(json.dumps(st, indent=2))
            return 0
        fo = theme.green("ON") if st.get("auto_failover") else theme.dim("OFF")
        addr = f"127.0.0.1:{st['port']}"
        thresh_s = f"{int(round(float(st.get('switch_threshold', 96))))}%"
        pol_s = str(st.get("policy", "smart"))
        print(
            f"{theme.green_bold('✓')} Local auth router running on {theme.cyan_bold(addr)} "
            f"(pid {st['pid']}, failover {fo}, pre-switch {thresh_s}, policy {pol_s})"
        )
        print(theme.dim("  New `claude` / `claude-<acct>` / `claude-pool` sessions connect automatically."))
        return 0

    if action == "stop":
        stopped = stop_router_daemon(home)
        if args.json:
            print(json.dumps({"stopped": stopped}, indent=2))
            return 0
        if stopped:
            print(f"{theme.green_bold('✓')} Stopped local auth router (port, secret & routes preserved for restart).")
        else:
            print(f"{theme.dim('○')} Local auth router is not running.")
        return 0

    if action == "restart":
        stop_router_daemon(home)
        st = start_router_daemon(
            home,
            port=args.port,
            auto_failover=args.auto_failover,
            switch_threshold=args.threshold,
            policy=args.policy,
        )
        if args.json:
            print(json.dumps(st, indent=2))
            return 0
        addr = f"127.0.0.1:{st['port']}"
        print(
            f"{theme.green_bold('✓')} Restarted local auth router on {theme.cyan_bold(addr)} "
            f"(pid {st['pid']}) — existing sessions keep their connection."
        )
        return 0

    if action == "failover":
        val = (getattr(args, "value", None) or "").strip().lower()
        if val not in ("on", "off", "true", "false", "1", "0"):
            raise ValueError("Usage: `claude-hub router failover on|off`")
        enabled = val in ("on", "true", "1")
        st = get_router_status(home)
        if st.get("running"):
            res = router_request(home, "POST", "/_hub/config", {"auto_failover": enabled})
        else:
            cfg = load_router_config(home)
            cfg["auto_failover"] = enabled
            save_router_config(cfg, home)
            res = {"ok": True, "auto_failover": enabled}
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        state_s = theme.green_bold("ON") if enabled else theme.yellow_bold("OFF")
        print(f"{theme.green_bold('✓')} Automatic proactive + 429/401 quota failover is now {state_s}.")
        return 0

    if action == "threshold":
        raw_v = (getattr(args, "value", None) or "").strip().rstrip("%")
        if not raw_v:
            raise ValueError("Usage: `claude-hub router threshold <50-99>` (e.g. `claude-router threshold 96`)")
        try:
            tval = clamp_threshold(float(raw_v))
        except ValueError as exc:
            raise ValueError(f"Invalid threshold '{raw_v}'. Expected a number between 50 and 99.") from exc
        st = get_router_status(home)
        if st.get("running"):
            res = router_request(home, "POST", "/_hub/config", {"switch_threshold": tval})
        else:
            cfg = load_router_config(home)
            cfg["switch_threshold"] = tval
            save_router_config(cfg, home)
            res = {"ok": True, "switch_threshold": tval}
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        print(
            f"{theme.green_bold('✓')} Proactive pre-limit switch threshold set to {theme.cyan_bold(f'{tval:g}%')} "
            f"{theme.dim('(rotates accounts BEFORE hitting 100% on 5h or 7d)')}"
        )
        return 0

    if action == "policy":
        pol = (getattr(args, "value", None) or "").strip().lower()
        if pol not in VALID_ROUTING_POLICIES:
            raise ValueError(f"Usage: `claude-hub router policy {'|'.join(VALID_ROUTING_POLICIES)}`")
        st = get_router_status(home)
        if st.get("running"):
            res = router_request(home, "POST", "/_hub/config", {"policy": pol})
        else:
            cfg = load_router_config(home)
            cfg["policy"] = pol
            save_router_config(cfg, home)
            res = {"ok": True, "policy": pol}
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        desc_map = {
            "smart": "expiry-first + weekly-aware (spends soon-expiring tokens first)",
            "headroom": "lowest peak utilization across 5h & 7d",
            "priority": "strict account priority order",
        }
        print(f"{theme.green_bold('✓')} Router scheduling policy set to {theme.cyan_bold(pol)} {theme.dim(f'({desc_map[pol]})')}")
        return 0

    if action == "logs":
        lp = router_log_path(home)
        if not lp.is_file():
            print(theme.dim("No router logs yet."))
            return 0
        lines = lp.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = lines[-int(args.lines or 30) :]
        for ln in tail:
            print(ln)
        return 0

    # Default: `status` or `routes`
    st = get_router_status(home)
    snap = query_router_routes(home) if st.get("running") else None
    if args.json:
        print(json.dumps({"status": st, "routes": snap}, indent=2))
        return 0

    status_badge = theme.badge_ok("ACTIVE") if st.get("running") else theme.dim("○ STANDBY")
    thresh_val = float(st.get("switch_threshold", 96.0))
    pol_val = str(st.get("policy", "smart"))
    fo_badge = (
        theme.green(f"ON (proactive at {thresh_val:g}% + HTTP 429/401 retry · policy: {pol_val})")
        if st.get("auto_failover")
        else theme.dim("OFF (manual switch only)")
    )
    meta = [
        ("Status", status_badge),
        ("Endpoint", f"http://127.0.0.1:{st['port']}  {theme.dim('(loopback-only, 0600 secret)')}"),
        ("Auto-rotate", fo_badge),
    ]
    if st.get("running"):
        pro_s = f" ({st.get('proactive_swaps', 0)} proactive)" if st.get("proactive_swaps") else ""
        meta.append(
            (
                "Daemon",
                f"pid {st['pid']} · {st.get('total_requests', 0)} reqs · {st.get('total_swaps', 0)} swaps{pro_s}",
            )
        )
    for line in render_header(theme, "claude-hub Live Auth Router", f"v{__version__}", meta=meta):
        print(line)

    slots = [sl for sl in ((snap or {}).get("slots") or {}).values() if isinstance(sl, dict) and sl.get("alive")]
    if slots:
        rows: list[tuple[list[str], list[str]]] = []
        for sl in slots:
            sid_s = (sl.get("session_id") or "")[:8] or "·"
            init_a = str(sl.get("initial_account") or "·")
            act_a = str(sl.get("active_account") or init_a)
            route_cell = (
                f"{theme.dim(init_a)}{theme.dim(' → ')}{theme.green_bold(act_a)}"
                if act_a != init_a
                else theme.bold(act_a)
            )
            p_accts = sl.get("pool_accounts")
            if p_accts:
                pool_cell = theme.cyan(",".join(p_accts))
            elif sl.get("pooled"):
                pool_cell = theme.green("all")
            else:
                pool_cell = theme.dim("all (auto)")
            swaps = sl.get("swaps") or []
            sub: list[str] = []
            if swaps:
                last = swaps[-1]
                sub.append(theme.dim(f"last swap ({last.get('reason', 'manual')}): {last.get('from')} → {last.get('to')}"))
            rows.append(
                (
                    [
                        theme.cyan_bold(sid_s),
                        theme.dim(str(sl.get("slot") or "·")),
                        str(sl.get("pid") or "·"),
                        route_cell,
                        pool_cell,
                        str(sl.get("requests") or 0),
                        str(len(swaps)),
                    ],
                    sub,
                )
            )
        cols = [
            Column("SESSION"),
            Column("SLOT"),
            Column("PID", align="right"),
            Column("ACTIVE ACCOUNT", flex=True),
            Column("POOL"),
            Column("REQS", align="right"),
            Column("SWAPS", align="right"),
        ]
        for line in render_table(theme, cols, rows):
            print(line)
    else:
        print(theme.dim("  No live routed sessions connected yet."))
        if not st.get("running"):
            print(theme.dim("  Run `claude-router start` or launch `claude-pool` / `claude` (auto-starts)."))
        else:
            print(theme.dim("  Launch `claude-pool` (or `claude` / `claude-<acct>`) to connect automatically."))
    return 0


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
        restart=getattr(args, "restart", False),
        safe_permissions=getattr(args, "safe_permissions", False),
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
        if plan.live_switch:
            mode_str = theme.green_bold("live switch in place (no restart)")
        else:
            mode_str = "background + attach" if plan.attach else ("background" if plan.bg else "foreground")
            if plan.fork:
                mode_str += " · forked"
        items = [
            ("Session", f"{theme.cyan_bold(plan.short_id)}  {theme.dim(plan.session_id)}"),
            ("From", f"{plan.source_account or 'shared transcript'}  {theme.dim(f'({plan.source_mode})')}"),
            ("To", f"{theme.green_bold(plan.target_account)}  {theme.dim(plan.target_email)}"),
            ("Mode", mode_str),
            ("Workspace", short_path(plan.cwd, home)),
            ("Tasks", format_tasks_plain(plan.tasks)),
        ]
        badge = format_live_children_badge(plan.live_shells, plan.live_monitors)
        if badge:
            items.append(("Running", theme.cyan(badge)))
        if plan.pin_task_list:
            items.append(("TaskList", f"pinned CLAUDE_CODE_TASK_LIST_ID={plan.short_id}…"))
        items.append(("Command", " ".join(plan.command)))

        title = "Session Handoff Plan" if args.dry_run else ("Live-Switching Session" if plan.live_switch else "Handing Off Session")
        for line in render_kv_panel(theme, title, items):
            print(line)
        for notice in plan.notices:
            print(f"  {theme.yellow('!')} {notice}")
        if plan.live_children and not plan.live_switch:
            for ch in plan.live_children[:4]:
                k = "mon" if ch.get("kind") == "monitor" else "sh "
                print(
                    f"    {theme.dim('├─')} [{k}] pid {ch['pid']}: {theme.dim(truncate_text(str(ch.get('summary') or ''), 80))}"
                )
        else:
            for sh_lbl in plan.in_flight_shells[:3]:
                if not plan.stop_source and plan.in_flight and not plan.live_switch:
                    print(f"    {theme.dim('├─')} {theme.dim(truncate_text(sh_lbl, 88))}")

    if args.dry_run:
        return 0
    rc = execute_handoff(plan, reg, home=home)
    if rc == 0 and plan.live_switch and not args.json:
        print(
            f"\n{theme.green_bold('✓')} Live-switched {theme.cyan_bold(plan.short_id)}: "
            f"{theme.bold(plan.source_account or 'default')} → {theme.green_bold(plan.target_account)} "
            f"{theme.dim('(no restart — monitors, shells & context unaffected)')}"
        )
    return rc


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
    print(f"    2. Reload shell     : {_shell_reload_hint()}")
    return 0


def _assert_deletable_profile_dir(cdir: pathlib.Path, home: pathlib.Path) -> None:
    """Guard `remove --delete-dir` against a corrupted registry pointing at precious directories."""
    protected = [home, shared_dir(home), home / ".claude", bin_dir(home)]
    if not cdir.is_absolute() or any(same_path(cdir, p) for p in protected) or same_path(cdir, cdir.anchor):
        raise ValueError(f"Refusing to delete protected directory {cdir}.")
    try:
        home.resolve().relative_to(cdir.resolve())
    except ValueError:
        return  # home is not inside cdir: safe
    raise ValueError(f"Refusing to delete {cdir}: it contains your home directory.")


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
    cdir = pathlib.Path(acc["config_dir"])
    if args.delete_dir:
        _assert_deletable_profile_dir(cdir, home)

    reg["accounts"] = [a for a in reg["accounts"] if a["name"] != name]
    save_registry(reg, home=home)

    account_wrapper_path(bin_dir(home), acc["wrapper"]).unlink(missing_ok=True)
    sync_all(reg, home=home)

    if args.delete_dir and cdir.is_dir():
        # Never follow the shared-state links/junctions inside the profile into ~/.claude-shared
        safe_rmtree(cdir)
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
        elif c.level == "INFO":
            tag = theme.cyan_bold("i INFO")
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
        description="One pool, every account, zero restarts: multi-account Claude Code on macOS, Linux and Windows.",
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
        kwargs.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        sp = sub.add_parser(name, aliases=list(aliases), parents=[common], **kwargs)
        sp_map[name] = sp
        for al in aliases:
            sp_map[al] = sp
        return sp

    # help
    p_hl = _add_sub(
        "help",
        help="Show usage guide or detailed help for a subcommand",
        description="Display the claude-hub workflow overview or detailed help and examples for a specific subcommand.",
        epilog="Examples:\n  claude-hub help\n  claude-hub help pool\n  claude-hub help switch\n  claude-hub help launch",
    )
    p_hl.add_argument("topic", nargs="?", default=None, help="Command to explain (e.g. pool, switch, launch, router)")

    # init
    p_in = _add_sub(
        "init",
        help="Discover existing ~/.claude* profiles and set up shared state, wrappers and shell hooks",
        description=(
            "Discover ~/.claude and ~/.claude-* profiles, merge their 17 shared entries (projects,\n"
            "tasks, plans, skills, history, …) into ~/.claude-shared/ without overwriting anything,\n"
            "set up the persistent CLAUDE_CODE_TMPDIR scratchpad, and write claude-<account> wrappers\n"
            "(.cmd on Windows). Safe to re-run: an existing setup is just re-synced."
        ),
        epilog=(
            "Examples:\n"
            "  claude-hub init --install-shell                      # macOS / Linux (fish, zsh, bash)\n"
            "  claude-hub init --install-shell --shell powershell   # Windows PowerShell / pwsh\n"
            "  claude-hub init --exclude old-profile --json"
        ),
    )
    p_in.add_argument("--force", action="store_true", help="Re-discover and overwrite accounts.json")
    p_in.add_argument("--exclude", action="append", help="Profile name(s) to skip during discovery")
    p_in.add_argument("--no-clone-tmp", action="store_true", help="Don't copy existing scratchpads from the OS temp dir into the shared one")
    p_in.add_argument("--install-shell", action="store_true", help="Hook the claude-hub loader into your shell startup file(s) (no secrets are written)")
    p_in.add_argument(
        "--shell",
        action="append",
        choices=["fish", "zsh", "bash", "powershell", "pwsh"],
        help="Shell(s) to hook with --install-shell (default: existing fish/zsh/bash files; PowerShell on Windows)",
    )
    p_in.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_in.set_defaults(func=cmd_init)

    # status
    p_st = _add_sub(
        "status",
        aliases=("accounts",),
        help="Show all accounts, auth methods, live sessions, router, and quota status",
        description="Display every configured Claude Code account, auth source, live session count, local router status, and cached or live 5h/7d quotas.",
        epilog="Examples:\n  claude-accounts\n  claude-accounts --probe\n  claude-accounts --json",
    )
    p_st.add_argument("--probe", action="store_true", help="Run concurrent live API & quota check")
    p_st.add_argument("--cli-probe", action="store_true", help="Probe via Claude CLI subprocess instead of direct HTTP")
    p_st.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_st.set_defaults(func=cmd_status)

    # usage
    p_us = _add_sub(
        "usage",
        aliases=("quota",),
        help="Unified 5h & 7d quota graph, fleet capacity pool, both reset times & best account",
        description=(
            "Concurrently inspect 5-hour session and 7-day weekly quota utilization across every\n"
            "configured account and render a unified terminal dashboard:\n"
            "  • Unified Fleet Capacity pool (5h pool, 7d pool, and proportional usable headroom bar)\n"
            "  • Dual-window bar graph (0%..100%) with both 5h & 7d reset countdowns\n"
            "  • Live session markers ([fg:1], [bg:1 ⚡]), rolling trend sparklines & switch alerts\n"
            "  • ★ Recommended account selection ranked by peak headroom & priority"
        ),
        epilog=(
            "Examples:\n"
            "  claude-usage                    # Unified fleet pool + 5h/7d bar graph (~0.5s)\n"
            "  claude-usage --compact          # Compact 1-line-per-account table\n"
            "  claude-usage --watch            # Auto-refreshing live dashboard (every 30s)\n"
            "  claude-usage --watch 15         # Auto-refresh every 15s\n"
            "  claude-usage --cached           # Instant output using <5m cached data\n"
            "  claude-usage --local            # Local session/task/scratchpad stats (0 network)\n"
            "  claude-usage --zero-cost        # Prefer the login's usage endpoint (0 tokens)"
        ),
    )
    p_us.add_argument("--compact", action="store_true", help="Use compact 1-line-per-account table instead of dual-window graph")
    p_us.add_argument(
        "--watch",
        nargs="?",
        const=30,
        default=None,
        type=int,
        metavar="SECONDS",
        help="Auto-refresh dashboard every N seconds (default: 30)",
    )
    p_us.add_argument("--cached", action="store_true", help="Use cached usage data if <5m old")
    p_us.add_argument("--local", action="store_true", help="Show local shared session/task/scratchpad telemetry (zero network unless --live)")
    p_us.add_argument("--live", action="store_true", help="Combine live API quotas with --local summary")
    p_us.add_argument("--zero-cost", action="store_true", help="Prefer the interactive login's /api/oauth/usage endpoint (macOS Keychain or .credentials.json; 0 tokens)")
    p_us.add_argument("--account", help="Check a single account")
    p_us.add_argument("--json", action="store_true", help="Emit machine-readable JSON (includes fleet aggregates)")
    p_us.set_defaults(func=cmd_usage)

    # sessions
    p_se = _add_sub(
        "sessions",
        aliases=("ps",),
        help="Show live, background, and recent sessions, live routing (⚡), shells/monitors & scratchpads",
        description=(
            "Unified view of all live foreground (FG), background daemon (BG), and recent sessions\n"
            "across every account. Shows ⚡ when a session is connected to the local live router,\n"
            "active account transitions (e.g. work→backup), running child shells & monitors,\n"
            "task counts, and persistent scratchpad file counts."
        ),
        epilog=(
            "Examples:\n"
            "  claude-sessions                 # Active & tracked sessions with shells/monitors\n"
            "  claude-sessions --all           # Include recent non-running transcripts\n"
            "  claude-sessions --cwd           # Filter to current repository directory\n"
            "  claude-sessions --account work  # Filter to a specific account"
        ),
    )
    p_se.add_argument("--all", action="store_true", help="Include recent non-running transcripts")
    p_se.add_argument("--cwd", nargs="?", const="", default=None, help="Filter to current directory (or path)")
    p_se.add_argument("--account", help="Filter to a single account")
    p_se.add_argument("--limit", type=int, default=20, help="Maximum rows to show")
    p_se.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_se.set_defaults(func=cmd_sessions)

    # pool (unified multi-account station!)
    p_pl = _add_sub(
        "pool",
        aliases=("station",),
        help="Launch one Claude Code session backed by all (or selected) accounts, with automatic rotation",
        description=(
            "Start a unified Claude Code session backed by your entire multi-account quota pool\n"
            "(or a specific subset of 2-3 accounts via `-a/--accounts`).\n\n"
            "How it works:\n"
            "  • Launches with `--dangerously-skip-permissions` by default (pass `--safe-permissions` to opt out)\n"
            "  • Picks the optimal starting account using expiry-first (`smart`) scheduling\n"
            "  • Rotates to the next account in the pool before a cap is hit\n"
            "    (default threshold: 96% of either the 5h or 7d window), without restarting Claude Code\n"
            "  • Retries unexpected HTTP 429/401 responses on the next eligible account transparently\n"
            "  • Running monitors, background shells, subagents & scratchpad are unaffected"
        ),
        epilog=(
            "Examples:\n"
            "  claude-pool                                   # Pool ALL configured accounts automatically\n"
            "  claude-pool -a work,backup                    # Interchangeably pool work + backup\n"
            "  claude-pool -a work,backup,team --threshold 95\n"
            "                                                # Pool 3 accounts, pre-switch at 95%\n"
            "  claude-pool --resume 3e9e32c0                 # Resume an existing session inside the pool\n"
            "  claude-pool --safe-permissions                # Use standard permission prompts instead\n"
            "  claude-pool --dry-run                         # Preview chosen account & pool config\n"
            "  claude-pool -- --model opus --effort high     # Pass any Claude Code flags through"
        ),
    )
    p_pl.add_argument(
        "-a",
        "--accounts",
        action="append",
        help="Comma-separated (or repeated) account names to pool interchangeably (default: all accounts)",
    )
    p_pl.add_argument("-r", "--resume", default=None, help="Resume an existing session ID inside the unified pool")
    p_pl.add_argument("--threshold", type=float, default=None, help="Proactive switch threshold %% before 100%% cap (50-99, default: 96)")
    p_pl.add_argument(
        "--policy",
        choices=list(VALID_ROUTING_POLICIES),
        default=None,
        help="Account selection policy: smart (expiry-first, default), headroom, or priority",
    )
    p_pl.add_argument("--bg", action="store_true", help="Launch pooled session in background daemon")
    p_pl.add_argument("--attach", action="store_true", help="Attach terminal to background pooled session (implies --bg)")
    p_pl.add_argument("--safe-permissions", action="store_true", help="Opt out of default --dangerously-skip-permissions")
    p_pl.add_argument("--probe", action="store_true", help="Fetch live usage across pool accounts before picking starting account")
    p_pl.add_argument("--dry-run", action="store_true", help="Preview pool plan without launching Claude Code")
    p_pl.add_argument("--json", action="store_true", help="Emit machine-readable JSON plan")
    p_pl.set_defaults(func=cmd_pool)

    # switch (zero-restart live account hot-swap!)
    p_sw = _add_sub(
        "switch",
        aliases=("reroute",),
        help="Move a running session to another account (or change its pool) in place, without restarting it",
        description=(
            "Switch a running Claude Code session to another account (or update its failover pool)\n"
            "live via the local loopback auth router, with no restart.\n\n"
            "Everything inside the running Claude Code session is unaffected:\n"
            "  • Running background shells & monitors keep streaming uninterrupted\n"
            "  • Scratchpad, conversation context, thinking state & subagents stay intact\n"
            "  • The very next API request in that window bills against the new account\n\n"
            "Works for every session launched via `claude`, `claude-<acct>`, `claude-pool` or\n"
            "`claude-hub launch` (marked ⚡ in `claude-sessions`). For sessions started with --direct\n"
            "or before the router was running, it lists their running shells/monitors and suggests\n"
            "safe `claude-handoff` options (or pass --fallback-handoff)."
        ),
        epilog=(
            "Examples:\n"
            "  claude-switch --to auto                      # Switch active session to best expiry-aware account\n"
            "  claude-switch 3e9e32c0 --to backup           # Next request from 3e9e32c0 bills to backup\n"
            "  claude-switch 3e9e32c0 --pool work,backup    # Pin session's auto-rotation pool live\n"
            "  claude-switch --all --to backup              # Move ALL live routed sessions to backup\n"
            "  claude-switch 3e9e32c0 --to auto --dry-run   # Preview live switch without changing routes\n"
            "  claude-switch 3e9e32c0 --to backup --fallback-handoff\n"
            "                                               # Hot-swap if routed, else safe fork handoff"
        ),
    )
    p_sw.add_argument("session", nargs="?", default="latest", help="Session UUID, 8-char ID, slot ID, or 'latest'")
    p_sw.add_argument("--to", default=None, help="Target account name (or 'auto' for smart expiry-aware selection)")
    p_sw.add_argument("--pool", action="append", help="Update this session's auto-rotation pool (comma-separated, e.g. work,backup)")
    p_sw.add_argument("--threshold", type=float, default=None, help="Update this session's proactive switch threshold %% (50-99)")
    p_sw.add_argument("--policy", choices=list(VALID_ROUTING_POLICIES), default=None, help="Update this session's scheduling policy")
    p_sw.add_argument("--all", action="store_true", help="Live-switch ALL currently routed sessions at once")
    p_sw.add_argument("--probe-target", action="store_true", help="When --to auto, fetch fresh live quotas before picking")
    p_sw.add_argument(
        "--fallback-handoff",
        action="store_true",
        help="If the session is not live-routed, automatically fall back to safe `claude-handoff`",
    )
    p_sw.add_argument("--dry-run", action="store_true", help="Preview switch plan without modifying routes")
    p_sw.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sw.set_defaults(func=cmd_switch)

    # router (local loopback auth-routing daemon)
    p_rt = _add_sub(
        "router",
        help="Manage the local loopback auth router (status, start, stop, failover, threshold, policy, logs)",
        description=(
            "Manage claude-hub's local 127.0.0.1 auth-routing daemon. It powers `claude-pool`,\n"
            "in-place `claude-switch`, proactive pre-limit switching (default 96%) and automatic\n"
            "HTTP 429/401 failover. It starts automatically on the first routed launch.\n\n"
            "Scheduling Policies:\n"
            "  • smart (default) — prioritizes spending tokens whose weekly/5h window expires soonest\n"
            "                      while respecting weekly caps and avoiding accounts at >= threshold\n"
            "  • headroom        — picks the account with lowest peak 5h/7d utilization\n"
            "  • priority        — follows strict user-configured `claude-hub priority` order\n\n"
            "Security & Reliability:\n"
            "  • Binds only to 127.0.0.1 and requires a random per-host secret (stored 0600)\n"
            "  • Negligible overhead: TLS context and registry/token reads are cached\n"
            "  • Keeps its port, secret & routes across restarts, so running sessions keep working"
        ),
        epilog=(
            "Examples:\n"
            "  claude-router                                # Show status, threshold, policy & live slots\n"
            "  claude-router start                          # Start local router daemon in background\n"
            "  claude-router threshold 96                   # Pre-switch before 100% cap (50-99, default 96)\n"
            "  claude-router policy smart                   # smart (expiry-first) | headroom | priority\n"
            "  claude-router failover on                    # Enable proactive + HTTP 429/401 failover\n"
            "  claude-router failover off                   # Require manual `claude-switch` only\n"
            "  claude-router restart                        # Restart daemon on same port (sessions keep working)\n"
            "  claude-router logs --lines 50                # Show recent switch & failover log entries"
        ),
    )
    p_rt.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=["status", "routes", "start", "stop", "restart", "ensure", "failover", "threshold", "policy", "logs"],
        help="Router action (default: status)",
    )
    p_rt.add_argument("value", nargs="?", default=None, help="Value for `failover` (on|off), `threshold` (50-99), or `policy` (smart|headroom|priority)")
    p_rt.add_argument("--port", type=int, default=None, help="Bind port on 127.0.0.1 (default: 17842)")
    p_rt.add_argument("--threshold", type=float, default=None, help="Proactive pre-switch threshold %% (50-99, default: 96)")
    p_rt.add_argument("--policy", choices=list(VALID_ROUTING_POLICIES), default=None, help="Scheduling policy (smart|headroom|priority)")
    p_rt.add_argument("--auto-failover", dest="auto_failover", action="store_true", default=None, help="Enable proactive + HTTP 429/401 failover")
    p_rt.add_argument("--no-auto-failover", dest="auto_failover", action="store_false", help="Disable automatic failover")
    p_rt.add_argument("--lines", type=int, default=30, help="Number of log lines to display for `logs`")
    p_rt.add_argument("--quiet", action="store_true", help="Suppress output (used by `router ensure`)")
    p_rt.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_rt.set_defaults(func=cmd_router)

    # handoff / adopt
    def _add_handoff_flags(sp: argparse.ArgumentParser, *, default_bg: bool, default_attach: bool) -> None:
        sp.add_argument("session", nargs="?", default="latest", help="Session UUID, 8-char ID, or 'latest'")
        sp.add_argument("--to", required=True, help="Target account name (or 'auto' for smart expiry-aware selection)")
        sp.add_argument("--bg", action="store_true", default=default_bg, help="Launch resumed session in target background daemon")
        sp.add_argument("--attach", action="store_true", default=default_attach, help="Attach terminal to target background session (implies --bg)")
        sp.add_argument("--stop-source", action="store_true", help="Stop source BG/FG session first (saves active shell/monitor commands to scratchpad)")
        sp.add_argument("--keep-source", action="store_true", help="Never stop source worker")
        sp.add_argument("--fork", action="store_true", help="Fork session ID while keeping shared task list & scratchpad")
        sp.add_argument("--restart", action="store_true", help="Force process relaunch even if the session is live-routed")
        sp.add_argument("--safe-permissions", action="store_true", help="Opt out of default --dangerously-skip-permissions")
        sp.add_argument("--no-flags", action="store_true", help="Do not carry over model/effort/permission respawn flags")
        sp.add_argument("--probe-target", action="store_true", help="When --to auto, check candidate accounts live")
        sp.add_argument("--dry-run", action="store_true", help="Preview handoff plan without modifying state or launching")
        sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON plan")

    p_ho = _add_sub(
        "handoff",
        help="Switch a live-routed session in place, or resume/fork a stopped/direct session on another account",
        description=(
            "Smart cross-account handoff:\n"
            "  • If the session is live-routed (⚡) and no restart flags are given, switches it in\n"
            "    place (same as `claude-switch`; monitors & shells keep running).\n"
            "  • For stopped or non-routed (--direct / pre-router) sessions, resumes on the target\n"
            "    account with original CWD, shared transcript, pinned CLAUDE_CODE_TASK_LIST_ID,\n"
            "    persistent scratchpad, and respawn flags.\n"
            "  • Automatically protects live FG/BG sessions with running shells or monitors by\n"
            "    forking unless `--stop-source` is passed (which saves a continuity note of every\n"
            "    running shell/monitor command into the shared scratchpad before stopping)."
        ),
        epilog=(
            "Examples:\n"
            "  claude-handoff 3e9e32c0 --to backup                   # Live-switch if ⚡, else safe fork/resume\n"
            "  claude-handoff --to auto                              # Auto-pick active session & best account\n"
            "  claude-handoff 3e9e32c0 --to backup --fork            # Keep old window + monitors alive; fork\n"
            "  claude-handoff 3e9e32c0 --to backup --stop-source     # Save continuity note, stop old & resume\n"
            "  claude-handoff 3e9e32c0 --to backup --dry-run         # Preview exact plan without acting"
        ),
    )
    _add_handoff_flags(p_ho, default_bg=False, default_attach=False)
    p_ho.set_defaults(func=cmd_handoff)

    p_ad = _add_sub(
        "adopt",
        aliases=("bg-adopt",),
        help="Hand off a session directly into target account's background daemon and attach",
        description="Resume a session inside the target account's background daemon (`--bg --resume`) and attach your terminal immediately.",
        epilog=(
            "Examples:\n"
            "  claude-adopt 3e9e32c0 --to work\n"
            "  claude-adopt --to auto --stop-source"
        ),
    )
    _add_handoff_flags(p_ad, default_bg=True, default_attach=True)
    p_ad.set_defaults(func=cmd_handoff)

    # stop
    p_sp = _add_sub(
        "stop",
        aliases=("kill",),
        help="Gracefully stop live background or foreground session(s) by ID (preserves transcript, tasks & scratchpad)",
        description=(
            "Gracefully stop one or more live BG or FG Claude Code sessions by ID across any account.\n"
            "Preserves conversation transcripts, tasks, plans & scratchpad, and refuses to kill\n"
            "sessions with active background shells or monitors unless `--force` is passed."
        ),
        epilog=(
            "Examples:\n"
            "  claude-stop 3e9e32c0                  # Graceful stop (blocks if shells/monitors running)\n"
            "  claude-stop 3e9e32c0 --force --rm     # Force-stop & remove from `claude agents`\n"
            "  claude-stop 3e9e32c0 --dry-run        # Preview targets & running child commands"
        ),
    )
    p_sp.add_argument("sessions", nargs="+", help="One or more session UUIDs or 8-char short IDs")
    p_sp.add_argument("--account", help="Only stop the session on this specific account")
    p_sp.add_argument("-f", "--force", action="store_true", help="Stop even if background shells/monitors are still running")
    p_sp.add_argument("-k", "--kill", action="store_true", help="Force-kill if the process doesn't exit gracefully (SIGKILL; TerminateProcess on Windows)")
    p_sp.add_argument("--rm", action="store_true", help="Also remove stopped background entry from `claude agents` (keeps conversation)")
    p_sp.add_argument("--dry-run", action="store_true", help="Preview stop plan without sending signals")
    p_sp.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sp.set_defaults(func=cmd_stop)

    # sync
    p_sy = _add_sub(
        "sync",
        help="Repair shared-state links, the persistent scratchpad, wrappers and shell loaders",
        description=(
            "Idempotently re-link every profile to ~/.claude-shared (symlinks; junctions/hard links on\n"
            "Windows without Developer Mode), fix scratchpad ownership and permissions, set\n"
            "CLAUDE_CODE_TMPDIR in each profile's settings.json, and regenerate wrappers and the\n"
            "fish/zsh/bash/PowerShell loaders. Run it after Claude Code updates or manual edits."
        ),
        epilog="Examples:\n  claude-hub sync\n  claude-hub sync --json",
    )
    p_sy.add_argument("--no-settings-env", action="store_true", help="Skip setting CLAUDE_CODE_TMPDIR in settings.json")
    p_sy.add_argument("--clone-tmp", action="store_true", help="Also copy missing scratchpad files from the OS temp dir (/tmp/claude-<uid> or %%TEMP%%)")
    p_sy.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sy.set_defaults(func=cmd_sync)

    # add
    p_add = _add_sub(
        "add",
        help="Provision a new Claude Code account profile",
        description="Register an account, create ~/.claude-<name> linked to shared state, and write its wrapper.",
        epilog=(
            "Examples:\n"
            "  claude-hub add work you@company.com\n"
            "  claude-hub add backup --priority 3\n"
            "Then store credentials with `claude-hub token <name>` or `claude-<name> auth login`."
        ),
    )
    p_add.add_argument("name", help="Short account name (e.g. work2)")
    p_add.add_argument("email", nargs="?", default="", help="Account email address")
    p_add.add_argument("--display", help="Short 2-char display tag")
    p_add.add_argument("--priority", type=int, help="Fallback priority for --to auto (lower = preferred)")
    p_add.add_argument("--config-dir", help="Custom config directory path (default: ~/.claude-<name>)")
    p_add.set_defaults(func=cmd_add)

    # remove
    p_rm = _add_sub(
        "remove",
        aliases=("rm",),
        help="Unregister an account profile",
        description="Unregister an account and delete its wrapper. Shared data in ~/.claude-shared is never touched.",
        epilog="Examples:\n  claude-hub remove old-work\n  claude-hub remove old-work --delete-dir",
    )
    p_rm.add_argument("name", help="Account name to unregister")
    p_rm.add_argument("--delete-dir", action="store_true", help="Also delete ~/.claude-<name> (links into shared data are removed, never followed)")
    p_rm.set_defaults(func=cmd_remove)

    # priority
    p_pr = _add_sub(
        "priority",
        help="Set fallback priority for --to auto and the priority policy",
        epilog="Examples:\n  claude-hub priority work 1\n  claude-hub priority backup 5",
    )
    p_pr.add_argument("name", help="Account name")
    p_pr.add_argument("priority", type=int, help="Priority integer (lower = chosen first)")
    p_pr.set_defaults(func=cmd_priority)

    # token
    p_tk = _add_sub(
        "token",
        help="Mint or store a 1-year OAuth setup-token for an account (0600)",
        description=(
            "Without options, runs `claude setup-token` for the account, then asks you to paste the\n"
            "generated token (input hidden). The token is validated, checked against other accounts for\n"
            "accidental duplicates, written owner-only and never printed."
        ),
        epilog=(
            "Examples:\n"
            "  claude-hub token work\n"
            "  pbpaste | claude-hub token work --from-stdin         # macOS\n"
            "  Get-Clipboard | claude-hub token work --from-stdin   # Windows PowerShell\n"
            "  claude-hub token work --file ./token.txt"
        ),
    )
    p_tk.add_argument("account", help="Target account name")
    p_tk.add_argument("--from-stdin", action="store_true", help="Read token non-interactively from stdin")
    p_tk.add_argument("--file", help="Read token non-interactively from a file")
    p_tk.set_defaults(func=cmd_token)

    # doctor
    p_dr = _add_sub(
        "doctor",
        help="Audit links, scratchpad, PATH & wrappers, router permissions, secret hygiene and MCP parity",
        description=(
            "Check the whole setup and report each item as PASS, INFO (optional), WARN or FAIL:\n"
            "platform, Claude Code binary, wrappers and PATH, shared-state links, scratchpad\n"
            "ownership/permissions and socket-path length, router files, shell startup files for\n"
            "leaked tokens, and MCP server parity. Exits non-zero only when something FAILs."
        ),
        epilog="Examples:\n  claude-hub doctor\n  claude-hub doctor --fix --probe\n  claude-hub doctor --json",
    )
    p_dr.add_argument("--probe", action="store_true", help="Run concurrent live API & quota probes")
    p_dr.add_argument("--fix", action="store_true", help="Repair links, wrappers and permissions (runs `sync`) before auditing")
    p_dr.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_dr.set_defaults(func=cmd_doctor)

    return p, sp_map


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    # `claude-hub launch <account> [claude args...]` forwards every argument verbatim to Claude Code,
    # so it must bypass argparse entirely (flags like `-p`/`--resume` belong to Claude, not us).
    if raw and raw[0] in ("launch", "exec"):
        from claude_hub.launcher import main as launch_main

        return launch_main(raw[1:])

    prepare_console()
    parser, subparsers = build_parser()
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

    if args.cmd in ("pool", "station", "handoff", "switch", "reroute", "adopt", "bg-adopt"):
        args.extra = unknown + passthrough
    elif unknown or passthrough:
        parser.error(f"unrecognized arguments: {' '.join(unknown + passthrough)}")

    if getattr(args, "attach", False):
        args.bg = True

    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Output piped into a closed reader (e.g. `claude-hub sessions | head`): exit quietly.
        with contextlib.suppress(OSError):
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - silence the interpreter's flush
        return 0
    except (
        LookupError,
        ValueError,
        RuntimeError,
        OSError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
    ) as exc:
        if os.environ.get("CLAUDE_HUB_DEBUG"):
            raise
        theme = _make_theme(args)
        msg = str(exc) or type(exc).__name__
        print(f"{theme.red_bold('error:')} {msg}", file=sys.stderr)
        if isinstance(exc, OSError) and not isinstance(exc, (FileNotFoundError, PermissionError)):
            print(theme.dim("  (set CLAUDE_HUB_DEBUG=1 for a full traceback)"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
