"""Command-line interface for claude-hub."""

from __future__ import annotations

import argparse
import contextlib
import difflib
import getpass
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from claude_hub import __version__
from claude_hub.analytics import VALID_GROUPS, VALID_RANGES, compute_analytics
from claude_hub.auth import (
    audit_all_accounts_auth,
    describe_auth_source,
    format_age,
    get_cached_probe,
    interactive_setup_token,
    is_quota_block_likely_stale,
    probe_accounts_concurrent,
    save_account_token,
)
from claude_hub.cloud_sync import (
    bootstrap_cloud_sync,
    create_cloud_invite,
    ensure_sync_daemon_running,
    fetch_cloud_backup,
    fetch_cloud_metrics,
    flush_sync_daemon,
    get_sync_daemon_status,
    is_cloud_sync_configured,
    join_cloud_sync,
    list_cloud_devices_remote,
    notify_sync_daemon,
    revoke_cloud_device,
    stop_sync_daemon,
    sync_now_http,
)
from claude_hub.compat import (
    IS_MACOS,
    IS_WINDOWS,
    is_link,
    normalize_path,
    prepare_console,
    safe_rmtree,
    same_path,
    secure_chmod,
)
from claude_hub.config import (
    account_map,
    build_default_registry,
    load_registry,
    registry_path,
    resolve_account_name,
    save_registry,
    validate_account_name,
)
from claude_hub.doctor import CheckResult, DoctorReport, run_doctor, run_sync_doctor
from claude_hub.handoff import (
    LiveSwitchPlan,
    build_handoff_plan,
    build_live_switch_plan,
    build_pool_plan,
    execute_handoff,
    execute_live_switch,
    execute_pool,
    parse_account_list,
    resolve_session,
)
from claude_hub.identity import inspect_identity_diagnostics, link_profile_to_global
from claude_hub.ledger import database, list_cloud_devices
from claude_hub.machine_sync import (
    create_encrypted_backup,
    init_machine_sync,
    join_machine_sync,
    pull_sync,
    push_sync,
    restore_encrypted_backup,
    sync_now,
    sync_status,
)
from claude_hub.notify import VALID_LEVELS as VALID_NOTIFY_LEVELS
from claude_hub.notify import send_desktop_notification
from claude_hub.paths import (
    account_wrapper_path,
    bin_dir,
    machine_id,
    resolve_home,
    shared_dir,
    short_path,
)
from claude_hub.router import (
    DEFAULT_DRAIN_TIMEOUT,
    clamp_threshold,
    ensure_router_running,
    get_router_status,
    load_router_config,
    query_router_routes,
    restart_router_daemon,
    router_log_path,
    router_request,
    start_router_daemon,
    stop_router_daemon,
    update_router_config_file,
)
from claude_hub.sessions import (
    collect_sessions,
    find_recent_transcripts,
    format_live_children_badge,
    format_tasks_plain,
    pid_alive,
    serialize_session,
)
from claude_hub.stop import build_stop_plan, execute_stop
from claude_hub.sync import install_shell_rc_hooks, sync_all
from claude_hub.ui import (
    Column,
    Theme,
    elide_path,
    format_duration,
    format_ms,
    format_tokens,
    format_usd,
    horizontal_bar_chart,
    pad_cell,
    render_header,
    render_kv_panel,
    render_scale_ruler,
    render_table,
    should_use_ascii,
    should_use_color,
    term_width,
    truncate_text,
    vertical_bar_chart,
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

# `claude-pool --resume` with no ID: hand Claude Code a bare `--resume` so it shows its own picker
RESUME_PICKER = "\x00claude-hub-resume-picker"

# Subcommands whose unknown options are forwarded to Claude Code (everything after `--` always is)
PASSTHROUGH_COMMANDS = ("run", "pool", "station", "handoff", "switch", "reroute", "adopt", "bg-adopt")


def _make_theme(args: argparse.Namespace) -> Theme:
    asc = "always" if getattr(args, "ascii", False) else "auto"
    return Theme(
        color=should_use_color(getattr(args, "color", "auto")),
        ascii_mode=should_use_ascii(asc),
    )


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
        f"{theme.dim('— unified live multi-account Claude Code orchestrator')}",
        rule,
        "",
        section("USAGE"),
        f"  {theme.cyan('claude-hub')} {theme.dim('[--color auto|always|never]')} {theme.bold('<command>')} {theme.dim('[options]')}",
        f"  {theme.cyan('claude-hub launch')} {theme.bold('<acct>')} {theme.dim('[args…]')}  {theme.dim('(same as ' + wrapper + ')')}",
        "",
        section("POOL, SWITCH & QUOTAS", "(live orchestration & analytics)"),
        row("run / pool [-a a,b]", "claude-pool", "Launch live-routed Claude with auto-switch"),
        row("tui [--tab NAME]", "", "Interactive 6-tab live dashboard"),
        row("usage [--watch]", "claude-usage", "Fleet capacity, 5h/7d/Fable graph & forecast"),
        row("stats [--range 7d]", "", "Token, cache, latency & cost analytics"),
        row("overview [--model M]", "", "Compact snapshot of sessions & capacity"),
        row("sessions [--all]", "claude-sessions", "Live FG/BG/routed (⚡) sessions & shells"),
        row("switch [ID] --to <X>", "claude-switch", "Zero-restart live switch (or --unpin)"),
        row("router [action]", "claude-router", "Live router: status, policy, dynamic-margin"),
        "",
        section("ACCOUNTS & AUTHENTICATION"),
        row("init [--install-shell]", "", "Discover profiles, shared state & wrappers"),
        row("accounts [--health]", "claude-accounts", "Accounts, auth lifecycle & quota status"),
        row("add <name> [email]", "", "Provision an account profile and wrapper"),
        row("token <account>", "", "Mint or store 1-year setup-token (0600)"),
        row("alias [alias] [acct]", "", "Manage short account aliases"),
        row("launch <acct> [args]", wrapper, "Run Claude as an account (--login|--direct)"),
        row("statusline --install", "", "Show serving account & quota in status bar"),
        row("observe --install", "", "Record native hook telemetry passively"),
        "",
        section("CROSS-MACHINE SYNC & RECOVERY"),
        row("sync [init|join|now]", "", "Repair local links OR encrypted multi-PC sync"),
        row("handoff [ID] --to <X>", "claude-handoff", "Live-switch if ⚡, else resume/fork"),
        row("adopt [ID] --to <X>", "claude-adopt", "Resume in target account's BG daemon"),
        row("stop <ID...>", "claude-stop", "Stop sessions safely (protects shells)"),
        "",
        section("MAINTENANCE"),
        row("config [set K V]", "", "View or edit persistent hub preferences"),
        row("priority <name> <n>", "", "Fallback priority order (lower = preferred)"),
        row("remove <name>", "", "Unregister an account (keeps profile dir)"),
        row("doctor [--fix|--probe]", "", "Audit links, SQLite, auth, sync & router"),
        row("help [command]", "", "This overview, or help for one command"),
        "",
        section("EXAMPLES"),
        "",
        heading("1. First run & setup"),
        ex(f"claude-hub init --install-shell{shell_flag}", "discover profiles, hook your shell"),
        ex(reload_hint, "reload the shell"),
        ex("claude-hub token work", "1-year token (or: claude-work --login)"),
        "",
        heading("2. Pool accounts at launch & live-switch"),
        ex("claude-hub run", "auto-select best account & auto-switch"),
        ex("claude-pool -a work,backup --model opus", "restrict pool & model-aware start"),
        ex("claude-switch latest --to backup", "switch serving account live (no restart)"),
        "",
        heading("3. Analytics, quotas & interactive TUI"),
        ex("claude-hub tui", "6-tab interactive dashboard"),
        ex("claude-hub stats --range month --by model", "monthly token, cache & latency report"),
        ex("claude-usage --watch", "live fleet capacity & 5h/7d/Fable bars"),
        "",
        heading("4. Encrypted multi-computer sync (macOS / Windows / Linux)"),
        ex("claude-hub sync init ~/Sync/claude-hub", "create encrypted sync store (no secrets)"),
        ex("claude-hub sync now", "pull peer stats & push local deltas"),
        "",
        f"  {theme.dim('Bypass needs --dangerously-skip-permissions (--safe-permissions forces prompts).')}",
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


def _harden_shared_dir(path: pathlib.Path) -> None:
    """Create the shared state dir owner-only (0700) and tighten an existing real directory."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not IS_WINDOWS and not is_link(path):
        secure_chmod(path, 0o700)


def _remove_generated_wrapper(bdir: pathlib.Path, wrapper: str) -> bool:
    """Delete an account wrapper only if claude-hub generated it (never a user's own script)."""
    wp = account_wrapper_path(bdir, wrapper)
    try:
        if wp.is_file() and wp.stat().st_size <= 8192 and "claude-hub" in wp.read_text(encoding="utf-8", errors="ignore"):
            wp.unlink()
            return True
    except OSError:
        pass
    return False


def _carry_over_registry(old: dict[str, Any], new: dict[str, Any], home: pathlib.Path) -> list[str]:
    """Keep deliberate settings from the previous registry when `init --force` re-discovers accounts."""
    notes: list[str] = []
    for key in ("shared_dir", "tmpdir", "claude_md_target"):
        if isinstance(old.get(key), str) and old[key] and old[key] != new.get(key):
            new[key] = old[key]
            notes.append(f"Kept {key} = {short_path(old[key], home)} from the previous registry.")
    old_accounts = {
        str(a.get("name")): a for a in (old.get("accounts") or []) if isinstance(a, dict) and a.get("name")
    }
    for acc in new["accounts"]:
        prev = old_accounts.get(acc["name"])
        if not prev:
            continue
        for key in ("priority", "display_name", "five_hour_applicable"):
            if key in prev:
                acc[key] = prev[key]
        if prev.get("email") and not acc.get("email"):
            acc["email"] = prev["email"]
    new_names = {a["name"] for a in new["accounts"]}
    dropped = [n for n in old_accounts if n not in new_names]
    for name in dropped:
        wrapper = old_accounts[name].get("wrapper")
        if isinstance(wrapper, str) and wrapper:
            _remove_generated_wrapper(bin_dir(home), wrapper)
    if dropped:
        notes.append(
            f"Dropped {len(dropped)} account(s) that were not re-discovered: {', '.join(dropped)} "
            "(re-add with `claude-hub add <name> --config-dir <dir>`)."
        )
    return notes


def _backup_registry(rp: pathlib.Path) -> pathlib.Path:
    bak = rp.with_name(f"{rp.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(rp, bak)
    secure_chmod(bak, 0o600)
    return bak


def cmd_init(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    rp = registry_path(home)
    notices: list[str] = []
    _harden_shared_dir(rp.parent)

    if rp.exists() and not args.force:
        reg = load_registry(home)
        notices.append(
            f"Registry already exists at {short_path(str(rp), home)} ({len(reg['accounts'])} accounts); "
            "running idempotent sync (pass --force to re-discover accounts from scratch)."
        )
        if args.exclude:
            notices.append("--exclude only applies together with --force; the existing registry was kept as-is.")
    else:
        exclude = {e.strip().lower() for e in (args.exclude or [])}
        old_reg: dict[str, Any] | None = None
        if rp.exists():
            with contextlib.suppress(OSError, ValueError):
                loaded = json.loads(rp.read_text(encoding="utf-8"))
                old_reg = loaded if isinstance(loaded, dict) else None
            notices.append(f"Backed up the previous registry to {short_path(str(_backup_registry(rp)), home)}.")
        reg = build_default_registry(home=home)
        if exclude:
            reg["accounts"] = [a for a in reg["accounts"] if a["name"] not in exclude]
        if not reg["accounts"] and "default" in exclude:
            raise ValueError("No Claude Code profiles left to register after --exclude.")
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
        if old_reg is not None:
            notices.extend(_carry_over_registry(old_reg, reg, home))
        save_registry(reg, home=home)

    report = sync_all(reg, home=home, clone_legacy_tmp=not args.no_clone_tmp)
    rc_updated: list[str] = []
    if args.install_shell:
        rc_updated = install_shell_rc_hooks(reg, home=home, shells=args.shell or None)

    if args.json:
        print(
            json.dumps(
                {"registry": str(rp), "sync": report.to_dict(), "rc_updated": rc_updated, "notices": notices},
                indent=2,
            )
        )
        return int(bool(report.skipped_accounts))

    for note in notices:
        print(theme.yellow(note))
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
    return int(bool(report.skipped_accounts))


def _shell_reload_hint() -> str:
    if IS_WINDOWS:
        return ". $PROFILE  # PowerShell (cmd.exe: open a new window)"
    return "exec $SHELL  # or open a new terminal"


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
    *,
    watch_state: dict[str, Any] | None = None,
) -> int:
    from claude_hub.ui import display_width
    from claude_hub.usage import (
        DASHBOARD_FRESH_SECONDS,
        USAGE_CACHE_TTL_SECONDS,
        WATCH_PROBE_INTERVAL_SECONDS,
    )

    # The scratchpad walk can take seconds on a big tree: only when the local summary was asked for.
    local_summary = collect_local_usage_summary(reg) if args.local else None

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

    # Cache-first: reuse fresh (router) telemetry and probe only stale or missing accounts.
    # `--refresh` probes every account; `--cached` accepts entries up to 5 minutes old.
    refresh = bool(getattr(args, "refresh", False))
    if args.cached:
        max_age: float | None = float(USAGE_CACHE_TTL_SECONDS)
    elif refresh and not (watch_state and watch_state.get("ticks")):
        max_age = None
    else:
        max_age = DASHBOARD_FRESH_SECONDS
    skip_probe: set[str] = set()
    previous: dict[str, AccountUsage] | None = None
    if watch_state is not None:
        # --watch: probe one account at most every 5 minutes; otherwise show the newest known data.
        mono = time.monotonic()
        last_probe: dict[str, float] = watch_state.setdefault("last_probe", {})
        skip_probe = {n for n, t in last_probe.items() if mono - t < WATCH_PROBE_INTERVAL_SECONDS}
        previous = watch_state.get("usage")
    usage_map, elapsed = fetch_all_usage(
        accounts,
        home=home,
        max_age=max_age,
        skip_probe=skip_probe,
        previous=previous,
        zero_cost_first=args.zero_cost,
    )
    n_probed = sum(1 for n, u in usage_map.items() if not u.cached and n not in skip_probe)
    if watch_state is not None:
        mono = time.monotonic()
        for n, u in usage_map.items():
            if not u.cached and n not in skip_probe:
                watch_state["last_probe"][n] = mono
        watch_state["usage"] = dict(usage_map)
        watch_state["ticks"] = int(watch_state.get("ticks", 0)) + 1
    for acc in accounts:
        if acc["name"] not in usage_map:
            usage_map[acc["name"]] = AccountUsage(account=acc["name"], status="ERROR", message="no usage data")
    rcfg = load_router_config(home)
    best_acc, best_u, soonest = recommend_account(
        accounts,
        usage_map,
        policy=str(rcfg.get("policy", "smart")),
        threshold=float(rcfg.get("switch_threshold", 96.0)),
    )
    from claude_hub.admission import decide
    decision = decide(accounts,home,policy=rcfg["policy"],threshold=rcfg["switch_threshold"])
    best_acc = next((a for a in accounts if a["name"]==decision["selected"]),None)
    best_u = usage_map.get(best_acc["name"]) if best_acc else None
    fleet = compute_fleet_summary(accounts, usage_map)

    if args.json:
        payload: dict[str, Any] = {
            "version": __version__,
            "elapsed_seconds": elapsed,
            "fleet": fleet,
            "decision": decision,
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
    n_auth_bad = fleet["needs_auth_accounts"]
    n_failed = fleet.get("error_accounts", 0)

    summary_parts = [f"{len(accounts)} configured"]
    if n_ok:
        summary_parts.append(theme.green(f"{n_ok} ready"))
    if n_lim:
        summary_parts.append(theme.yellow(f"{n_lim} limited"))
    if n_auth_bad:
        summary_parts.append(theme.red(f"{n_auth_bad} needs auth"))
    if n_failed:
        summary_parts.append(theme.red(f"{n_failed} error"))

    n_reused = len(usage_map) - n_probed
    if n_probed == 0:
        oldest = max((u.age() for u in usage_map.values() if u.checked_at > 0), default=0.0)
        age_s = f"{int(oldest)}s" if oldest < 120 else f"{int(oldest // 60)}m"
        source_note = f"cached telemetry (oldest {age_s} ago)" + (
            "" if watch_state is not None else theme.dim("  · native status line")
        )
    elif n_reused == 0:
        source_note = f"live concurrent ({elapsed:.2f}s)"
    else:
        source_note = f"{n_reused} cached + {n_probed} live ({elapsed:.2f}s)"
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
            pool_w = max(12, min(36, tw - 62))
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
            b5_seats = float(fleet.get("blocked_5h_seats") or 0.0)
            b7_seats = float(fleet.get("blocked_7d_seats") or 0.0)
            if b5_seats > 0 or b7_seats > 0:
                # used + usable + blocked = 100%: free capacity on capped accounts is not spendable
                print(
                    f"  {' ' * 17}"
                    + theme.dim(f"blocked by caps: 5h {b5_seats:.2f} · 7d {b7_seats:.2f} seats (limited accounts)")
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
                # Wrap the legend at the terminal width instead of running off the edge
                indent = " " * 19
                cur_line: list[str] = []
                cur_w = len(indent)
                for part in legend_parts:
                    pw = display_width(part)
                    if cur_line and cur_w + 2 + pw > tw:
                        print(indent + "  ".join(cur_line))
                        cur_line, cur_w = [], len(indent)
                    cur_w += pw + (2 if cur_line else 0)
                    cur_line.append(part)
                if cur_line:
                    print(indent + "  ".join(cur_line))
            print()

        # 2. Per-Account Dual-Window Graph (both 5h Session AND 7d Weekly on shared 0..100% scale)
        name_w = max(10, max((len(a["name"]) + 2 for a in accounts), default=10))
        stat_w = 10  # "◐ LIMITED" is 9 chars
        win_w = 3  # matches "WIN" header width cleanly
        used_w = 4  # "100%"
        reset_budget = 28
        fixed_cols = name_w + 2 + stat_w + 2 + win_w + 2 + 2 + 2 + used_w + 2 + reset_budget  # bar frame: 2
        bar_w = max(10, min(40, tw - fixed_cols))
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

            # Optional Row 2b: model-scoped quota (e.g. Fable 7d_oi) when observed
            scoped_fable = None
            with contextlib.suppress(Exception), database(home, write=False) as db:
                scoped_fable = db.execute(
                    "SELECT pct, resets, status FROM windows WHERE account=? AND name='seven_day_fable'",
                    (name,),
                ).fetchone()
            if scoped_fable and scoped_fable["pct"] is not None:
                fpct = float(scoped_fable["pct"])
                frej = scoped_fable["status"] == "rejected"
                bf = theme.meter_bar(fpct, width=bar_w, rejected=frej, tone="magenta", track="·")
                pf = _format_pct_cell(fpct, theme, rejected=frej)
                rf = (
                    theme.red_bold(f"cap hit · resets {format_countdown(scoped_fable['resets'])}")
                    if frej
                    else (
                        theme.dim(f"resets {format_countdown(scoped_fable['resets'])}")
                        if scoped_fable["resets"]
                        else theme.dim("fable-scoped")
                    )
                )
                print(
                    f"{blank_left}"
                    f"{pad_cell(theme.magenta('fb'), win_w)}  "
                    f"{bf}  "
                    f"{pad_cell(pf, used_w, 'right')}  "
                    f"{rf}"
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
        print(theme.dim("  "+decision["reason"]))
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
        print(theme.dim("\nTip: `claude-pool` · `claude-usage --watch` · `claude-hub tui`"))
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

    import io

    from claude_hub.ui import fit_lines

    try:
        is_tty = bool(sys.stdout.isatty())
    except (ValueError, OSError):
        is_tty = False

    def _render_frame(state: dict[str, Any] | None) -> tuple[int, list[str]]:
        # Fetch + render into a buffer first, so the screen is never blank during network probes
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _render_usage_once(args, home, reg, accounts, theme, watch_state=state)
        lines = buf.getvalue().rstrip("\n").split("\n")
        if is_tty and not args.json:
            lines = fit_lines(lines, term_width())
        return rc, lines

    watch_sec = getattr(args, "watch", None)
    if watch_sec is not None:
        interval = max(5, int(watch_sec))
        state: dict[str, Any] = {}
        out = sys.stdout
        if is_tty:
            out.write("\x1b[?1049h\x1b[?25l")  # alternate screen, hide cursor
            out.flush()
        try:
            while True:
                rc, lines = _render_frame(state)
                ts_now = time.strftime("%H:%M:%S")
                lines += ["", theme.dim(f"Watching every {interval}s (updated {ts_now} · press Ctrl+C to exit)")]
                if is_tty:
                    # One write per frame: home, overwrite each line, clear the rest (no flicker)
                    out.write("\x1b[H" + "".join(f"{ln}\x1b[K\n" for ln in lines) + "\x1b[J")
                else:
                    out.write("\n".join(lines) + "\n")
                out.flush()
                if rc != 0:
                    return rc
                time.sleep(interval)
        except KeyboardInterrupt:
            return 0
        finally:
            if is_tty:
                out.write("\x1b[?25h\x1b[?1049l")  # show cursor, leave alternate screen
                out.flush()

    if not is_tty or args.json:
        return _render_usage_once(args, home, reg, accounts, theme)
    rc, lines = _render_frame(None)
    sys.stdout.write("\n".join(lines) + "\n")
    return rc


def _keychain_login_present(acc: dict[str, Any]) -> bool | None:
    """Whether Claude Code's macOS Keychain login item exists for ``acc``.

    Looks up item metadata only (no ``-w``/``-g``), so it never reads the secret or triggers a
    Keychain prompt. Returns None when unknown (not macOS, or the lookup itself failed).
    """
    from claude_hub.auth import keychain_lookups_disabled
    if not IS_MACOS or keychain_lookups_disabled():
        return None
    if not acc.get("export_config_dir", True):
        svc = "Claude Code-credentials"
    else:
        h8 = hashlib.sha256(str(acc["config_dir"]).encode("utf-8")).hexdigest()[:8]
        svc = f"Claude Code-credentials-{h8}"
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", svc],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    return False if proc.returncode == 44 else None  # 44 = errSecItemNotFound


def cmd_status(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    # Sub-actions: `claude-hub accounts identity` and `claude-hub accounts link <profile> <target>`
    sub_args = list(getattr(args, "accounts_args", None) or [])
    if sub_args:
        sub_cmd = sub_args[0].strip().lower()
        if sub_cmd == "identity":
            diag = inspect_identity_diagnostics(reg, home=home)
            if args.json:
                print(json.dumps(diag, indent=2))
                return 0
            meta = [
                ("Machine ID", theme.cyan_bold(diag["machine_id"])),
                ("Local profiles", str(len(diag["local_identities"]))),
                ("Global accounts", str(len(diag["global_accounts"]))),
            ]
            for line in render_header(theme, "Global Account Identity Mapping", f"v{__version__}", meta=meta):
                print(line)
            rows_id = []
            for ident in diag["local_identities"]:
                lvl = str(ident.get("verification_level") or "unverified")
                badge = (
                    theme.badge_ok("verified")
                    if lvl == "verified"
                    else (theme.badge_info("confirmed") if lvl == "confirmed" else theme.badge_warn("local-only"))
                )
                rows_id.append(
                    (
                        [
                            theme.bold(str(ident["local_profile"])),
                            theme.cyan(str(ident["display_slug"])),
                            theme.dim(str(ident["global_account_id"])),
                            badge,
                            theme.dim(str(ident.get("org_hash") or "·")[:18]),
                        ],
                        [],
                    )
                )
            cols = [
                Column("LOCAL PROFILE"),
                Column("GLOBAL SLUG"),
                Column("GLOBAL ACCOUNT ID"),
                Column("TRUST"),
                Column("ORG HASH", flex=True),
            ]
            for line in render_table(theme, cols, rows_id):
                print(line)
            for col in diag.get("collisions") or []:
                print(f"  {theme.yellow_bold('! COLLISION')} {col['message']}")
            if diag.get("suggestions"):
                print()
                print(theme.bold("Suggested profile links:"))
                for s in diag["suggestions"]:
                    print(f"  {theme.cyan('›')} {s['command']}  {theme.dim('(' + s['reason'] + ')')}")
            return 0

        if sub_cmd == "link":
            if len(sub_args) < 3:
                raise ValueError("Usage: `claude-hub accounts link <local_profile> <global_slug_or_id> [--slug NAME]`")
            linked = link_profile_to_global(
                reg,
                sub_args[1],
                sub_args[2],
                home=home,
                display_slug=getattr(args, "slug", None),
            )
            notify_sync_daemon(home)
            if args.json:
                print(json.dumps(linked.to_dict(), indent=2))
                return 0
            print(
                f"{theme.green_bold('✓')} Linked local profile {theme.bold(linked.local_profile)} "
                f"→ {theme.cyan_bold(linked.display_slug)} ({linked.global_account_id}, {linked.verification_level})"
            )
            return 0

        raise ValueError(f"Unknown accounts subcommand '{sub_cmd}'. Use: identity, link.")

    live_sessions = collect_sessions(reg, home=home, include_children=False)
    accounts = sorted(reg["accounts"], key=lambda a: a.get("priority", 99))
    router_st = get_router_status(home)

    cli_probes = {}
    if args.probe or args.cli_probe:
        cli_probes = probe_accounts_concurrent(accounts, home=home)

    auth_audits = (
        {a.account: a for a in audit_all_accounts_auth(reg, home=home)[0]}
        if getattr(args, "health", False)
        else {}
    )

    json_rows: list[dict[str, Any]] = []
    table_rows: list[tuple[list[str], list[str]]] = []
    has_cached_telemetry = False
    cached_ts: list[float] = []

    for acc in accounts:
        name = acc["name"]
        cdir = pathlib.Path(acc["config_dir"])
        auth_kind, exp = describe_auth_source(cdir)
        if auth_kind == "keychain" and _keychain_login_present(acc) is False:
            auth_kind = "none"  # macOS: no 1yr token and no Keychain login item either
        auth_plain = f"1yr · {exp}" if (auth_kind == "1yr-token" and exp) else auth_kind

        live_bg = sum(1 for s in live_sessions if name in s.get("bg_accounts", set()))
        live_fg = sum(1 for s in live_sessions if name in s.get("fg_accounts", set()))

        live_parts: list[str] = []
        if live_bg:
            live_parts.append(theme.cyan_bold(f"bg:{live_bg}"))
        if live_fg:
            live_parts.append(theme.green_bold(f"fg:{live_fg}"))
        live_cell = " ".join(live_parts) if live_parts else theme.dim("·")

        usage_res = None if name in cli_probes else get_cached_usage(name, cdir, home=home)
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

        status_code = "UNVERIFIED"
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
            status_code = "UNVERIFIED"
            status_cell = theme.badge_muted("1yr present")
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

        au = auth_audits.get(name)
        if au:
            bits = [f"health:{au.state}"]
            if au.org_hash:
                bits.append(f"org:{au.org_hash[:8]}")
            if au.days_remaining is not None:
                bits.append(f"exp:{au.days_remaining}d")
            if au.state == "CONTAMINATED":
                bits.append("CONTAMINATED")
            if acc.get("aliases"):
                bits.append(f"aliases:{','.join(acc['aliases'])}")
            c_fn = theme.red if au.state in ("CONTAMINATED", "REVOKED", "EXPIRED", "INVALID") else theme.dim
            sublines.append(c_fn(" · ".join(bits)))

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
                "aliases": acc.get("aliases") or [],
                "priority": acc.get("priority", 99),
                "auth_kind": auth_kind,
                "token_expires": exp,
                "live_bg": live_bg,
                "live_fg": live_fg,
                "status": status_code,
                "note": status_note,
                "usage": usage_res.to_dict() if usage_res else None,
                "probe": probe_res.to_dict() if probe_res else None,
                "auth_health": au.to_dict() if au else None,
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
        router_line = theme.dim("native (router not required)")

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
            "Tip: run `claude-usage` for observed 5h/7d progress bars, or `claude-accounts --probe` to refresh."
            if has_cached_telemetry
            else "Tip: run `claude-usage` or `claude-accounts --probe` for observed quotas or paid native checks."
        )
        print(theme.dim(f"\n{hint}"))
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)
    if args.limit < 1:
        raise ValueError("--limit must be at least 1.")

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

    # Live sessions first, then newest activity (recent transcripts interleave with stale job records)
    sessions.sort(key=lambda s: (bool(s.get("bg_live") or s.get("fg_live")), float(s.get("updated_at") or 0.0)), reverse=True)
    sessions = sessions[: args.limit]

    if args.json:
        print(json.dumps([serialize_session(s) for s in sessions], indent=2))
        return 0

    if not sessions:
        hint = "" if args.all else " Try `claude-sessions --all` to include recent transcripts."
        print(theme.dim(f"No matching sessions found.{hint}"))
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
    # One process-table/session snapshot for the whole batch (collecting is the slow part).
    snapshot = collect_sessions(reg, home=home) if len(args.sessions) > 1 else None

    for query in args.sessions:
        # One bad ID must neither abort the rest of the batch nor swallow the JSON report
        try:
            plan = build_stop_plan(
                reg,
                query,
                account_filter=args.account,
                force=args.force,
                kill=args.kill,
                remove_bg=args.rm,
                home=home,
                sessions=snapshot,
            )
        except (LookupError, ValueError) as exc:
            exit_code = 1
            results_json.append({"query": query, "status": "error", "error": str(exc) or type(exc).__name__})
            if not args.json:
                print(f"{theme.red_bold('✕')} {query}: {exc}", file=sys.stderr)
            continue

        if args.dry_run:
            if plan.blocked_by_in_flight:
                exit_code = 1
            if args.json:
                dry_status = "blocked" if plan.blocked_by_in_flight else ("planned" if plan.targets else "not_running")
                results_json.append({"query": query, "status": dry_status, "dry_run": True, **plan.to_dict()})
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
            continue

        try:
            outcome = execute_stop(plan, reg)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            exit_code = 1
            results_json.append(
                {"query": query, "session_id": plan.session_id, "short_id": plan.short_id, "status": "failed", "error": str(exc)}
            )
            if not args.json:
                print(f"{theme.red_bold('✕')} {plan.short_id}: {exc}", file=sys.stderr)
            continue
        if outcome.status in ("blocked", "failed"):
            exit_code = 1
        if args.json:
            results_json.append({"query": query, **outcome.to_dict()})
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
        # Always a list (one entry per query, each with its own "status"), whatever the count
        print(json.dumps(results_json, indent=2))
    return exit_code


def cmd_pool(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    extra = list(getattr(args, "extra", None) or [])
    if getattr(args, "model", None) and "--model" not in extra:
        extra = ["--model", str(args.model), *extra]
    resume_query = args.resume
    if resume_query == RESUME_PICKER:
        # Bare `--resume`: no ID to resolve, so let Claude Code show its own session picker
        resume_query = None
        extra = ["--resume", *extra]
    args.extra = extra

    from claude_hub.admission import Unavailable
    if not 0 <= args.wait <= 86400:
        raise ValueError("--wait must be between 0 and 86400 seconds")
    if args.threshold is not None and not 50 <= args.threshold <= 99:
        raise ValueError("--threshold must be between 50 and 99")
    deadline = time.monotonic() + args.wait
    delay = 1
    while True:
        try:
            plan = build_pool_plan(
                reg,
                accounts_raw=args.accounts,
                resume_query=resume_query,
                bg=args.bg,
                attach=args.attach,
                safe_permissions=args.safe_permissions,
                direct=bool(getattr(args, "direct", False)),
                threshold=args.threshold,
                policy=args.policy,
                probe=args.probe,
                extra=args.extra,
                home=home,
                reserve=not args.dry_run,
            )
            break
        except Unavailable as exc:
            args.probe = False
            until = exc.result["ready_at"]
            left = deadline-time.monotonic()
            if args.dry_run or not until or left<=0 or until-time.time()>left:
                if args.json:
                    print(json.dumps(exc.result,indent=2))
                    return 1
                raise
            print(f"{exc}. Waiting. Ctrl-C cancels.",file=sys.stderr,flush=True)
            time.sleep(min(left,delay,max(0.05,until-time.time())))
            delay = min(60,delay*2)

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
            else theme.yellow("bypass requested in environment") if os.environ.get("CLAUDE_HUB_SKIP_PERMISSIONS")=="1" else "Claude defaults"
        )
        routing_str = (
            theme.yellow("direct (--direct, no mid-session switch)")
            if getattr(args, "direct", False)
            else theme.green_bold(f"live-routed {theme.bolt} (base {plan.switch_threshold:g}% · {plan.policy})")
        )
        items = [
            ("Pool", pool_str),
            ("Starting", f"{theme.green_bold(plan.initial_account)}  {theme.dim(f'({plan.selection_reason})')}"),
            ("Routing", routing_str),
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


def _switch_settings_only(
    args: argparse.Namespace, home: pathlib.Path, reg: dict[str, Any], theme: Theme
) -> int:
    """`switch` without `--to`: update pool/threshold/policy of live routes in place (account unchanged)."""
    amap = account_map(reg)
    pool = parse_account_list(args.pool, amap) if args.pool else None
    thresh = clamp_threshold(args.threshold) if args.threshold is not None else None
    policy = args.policy
    if policy is not None and policy not in VALID_ROUTING_POLICIES:
        raise ValueError(f"Invalid policy '{policy}'. Choose: {', '.join(VALID_ROUTING_POLICIES)}")
    changes = [
        f"pool → {', '.join(pool)}" if pool is not None else "",
        f"threshold → {thresh:g}%" if thresh is not None else "",
        f"policy → {policy}" if policy else "",
    ]
    change_s = " · ".join(c for c in changes if c)

    rst = get_router_status(home)
    running = bool(rst.get("running"))
    payload: dict[str, Any] = {"reason": "manual"}
    if pool is not None:
        payload["pool_accounts"] = pool
    if thresh is not None:
        payload["switch_threshold"] = thresh
    if policy is not None:
        payload["policy"] = policy
    notices: list[str] = []

    if args.all:
        payload["all"] = True
        sid, short, cur, slot, mode = "", "all", None, None, "LIVE-ROUTED"
        reason = "" if running else "Local auth router is not running (no live-routed sessions to update)."
    else:
        sess = resolve_session(reg, args.session, collect_sessions(reg, home=home, include_children=False))
        sid, short = sess["session_id"], sess["short_id"]
        cur = sess.get("routed_account") or sess.get("bg_account") or sess.get("account")
        slot = sess.get("route_slot")
        mode = str(sess.get("mode") or "RECENT")
        if bool(sess.get("routed")) and running:
            reason = ""
            payload["session_id"] = sid
            if slot:
                payload["slot"] = slot
            if pool and cur and cur not in pool:
                notices.append(
                    f"{short} is still on {cur}, outside the new pool; add `--to auto` to move it now."
                )
        else:
            reason = (
                f"Session {short} is not live-routed through the local router, "
                "so its pool/threshold/policy cannot be updated in place."
            )
    if reason and args.fallback_handoff:
        notices.append("--fallback-handoff needs an explicit `--to <account|auto>`; nothing was handed off.")

    plan = LiveSwitchPlan(
        can_live_switch=not reason,
        switch_all=bool(args.all),
        session_id=sid,
        short_id=short,
        source_account=cur,
        source_mode=mode,
        target_account=cur or "",
        target_email="",
        route_slot=slot,
        pid=None,
        cwd="",
        router_port=rst.get("port") if running else None,
        pool_accounts=pool,
        switch_threshold=thresh,
        policy=policy,
        reason=reason,
        notices=notices,
    )
    plan_d = {**plan.to_dict(), "settings_only": True}

    if reason or args.dry_run:
        if args.json:
            print(json.dumps(plan_d, indent=2))
        elif reason:
            print(f"{theme.yellow_bold('!')} Cannot update {theme.cyan_bold(short)} in place: {reason}", file=sys.stderr)
            for n in notices:
                print(f"  {theme.dim('›')} {n}", file=sys.stderr)
        else:
            items = [
                ("Session", f"{theme.cyan_bold(short)}  {theme.dim(sid or 'all active routed')}"),
                ("Account", f"{cur or '·'}  {theme.dim('(unchanged)')}"),
                ("Update", change_s),
            ]
            for line in render_kv_panel(theme, "Live Route Settings Plan (dry-run)", items):
                print(line)
            for n in notices:
                print(f"  {theme.yellow('!')} {n}")
        return 0 if args.dry_run else 1

    res = router_request(home, "POST", "/_hub/switch", payload, timeout=3.0)
    switched_list = res.get("switched") or []
    if not switched_list or not any(e.get("pid") and pid_alive(e["pid"]) for e in switched_list):
        err = f"The router updated nothing for {short}: no live route matched (the session may have exited)."
        if args.json:
            print(json.dumps({"plan": plan_d, "result": res, "error": err}, indent=2))
        print(f"{theme.red_bold('error:')} {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"plan": plan_d, "result": res}, indent=2))
        return 0
    print(
        f"{theme.green_bold('✓')} Updated {theme.bold(str(len(switched_list)))} live route(s) for "
        f"{theme.cyan_bold(short)}: {change_s} {theme.dim('(account unchanged, no restart)')}"
    )
    for n in notices:
        print(f"  {theme.yellow('!')} {n}")
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    if getattr(args, "unpin", False):
        rst = get_router_status(home)
        if not rst.get("running"):
            raise RuntimeError("Local live router is not running (nothing to unpin).")
        payload: dict[str, Any] = {"unpin": True, "to_account": "auto", "reason": "unpin"}
        if args.all:
            payload["all"] = True
        else:
            sess = resolve_session(reg, args.session, collect_sessions(reg, home=home, include_children=False))
            payload["session_id"] = sess["session_id"]
            if sess.get("route_slot"):
                payload["slot"] = sess["route_slot"]
        if args.dry_run:
            if args.json:
                print(json.dumps({"dry_run": True, "unpin": True, "payload": payload}, indent=2))
            else:
                print(f"{theme.dim('(dry-run)')} Would unpin {args.session} -> automatic scheduler selection.")
            return 0
        res = router_request(home, "POST", "/_hub/switch", payload, timeout=3.0)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{theme.green_bold('✓')} Unpinned {theme.cyan_bold(args.session)} — router will schedule automatically.")
        return 0

    if not args.to and not args.pool and args.threshold is None and not args.policy:
        raise ValueError("Pass `--to <account|auto>` (or `--unpin`, `--pool a,b`, `--threshold N`, `--policy ...`).")
    if not args.to:
        # Settings-only update: never auto-pick a new account and never fall back to a handoff
        return _switch_settings_only(args, home, reg, theme)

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
            to=args.to,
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
    switched_list = res.get("switched") or []
    if not switched_list:
        err = (
            f"The router switched nothing for {plan.short_id}: no live route matched "
            "(the session may have exited, or it was already moved). Check `claude-sessions`."
        )
        if args.json:
            print(json.dumps({"plan": plan.to_dict(), "result": res, "error": err}, indent=2))
        print(f"{theme.red_bold('error:')} {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"plan": plan.to_dict(), "result": res}, indent=2))
        return 0

    badge = format_live_children_badge(plan.live_shells, plan.live_monitors)
    kept = f" — {badge}, scratchpad & context untouched" if badge else " — process, scratchpad & context untouched"
    if plan.switch_all:
        print(
            f"{theme.green_bold('✓')} Updated route for {theme.bold(str(len(switched_list)))} routed session(s) "
            f"→ {theme.green_bold(plan.target_account)} {theme.dim('(in place — no restart)')}"
        )
        for sw in switched_list:
            sid_s = (sw.get("session_id") or sw.get("slot") or "")[:8]
            pid_s = f" · pid {sw['pid']}" if sw.get("pid") else ""
            print(f"  {theme.dim('├─')} {theme.cyan_bold(sid_s)}  {sw.get('from_account') or '?'} → {theme.green_bold(sw['to_account'])}{theme.dim(pid_s)}")
    else:
        pid_s = f" (pid {plan.pid})" if plan.pid else ""
        print(
            f"{theme.green_bold('✓')} Updated route for {theme.cyan_bold(plan.short_id)}{theme.dim(pid_s)}: "
            f"{theme.bold(plan.source_account or 'default')} → {theme.green_bold(plan.target_account)} "
            f"{theme.dim(f'(no restart{kept})')}"
        )
        print(theme.dim("  Pin updated. Check the next response for serving evidence."))
    return 0


def _router_set_settings(home: pathlib.Path, changes: dict[str, Any]) -> dict[str, Any]:
    """Apply router settings live (running daemon) or to the config file (stopped daemon)."""
    st = get_router_status(home)
    if st.get("running"):
        return router_request(home, "POST", "/_hub/config", changes)
    update_router_config_file(home, **changes)
    return {"ok": True, **changes}


def _read_log_tail(path: pathlib.Path, n: int) -> list[str]:
    """Last ``n`` lines of a (possibly large) log without reading the whole file."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            block = min(size, max(64 * 1024, n * 400))
            fh.seek(size - block)
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if block < size and lines:
        lines = lines[1:]  # first line is probably partial
    return lines[-n:]


def _router_restart_message(theme: Any, st: dict[str, Any], verb: str) -> str:
    addr = f"127.0.0.1:{st['port']}"
    if st.get("handover"):
        how = theme.dim("zero-downtime handover: in-flight responses finish on the old process")
    else:
        how = theme.dim("listener restarted; in-flight responses drain in the background")
    return f"{theme.green_bold('✓')} {verb} local auth router v{st.get('version', __version__)} on {theme.cyan_bold(addr)} (pid {st['pid']}) — {how}"


def cmd_router(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    action = getattr(args, "action", None) or "status"
    value = (getattr(args, "value", None) or "").strip()
    if value and action not in ("failover", "threshold", "policy", "notify", "dynamic-margin"):
        raise ValueError(f"`claude-router {action}` takes no value (got '{value}')")

    if action == "ensure":
        # Called by every routed launch. A router left running from an older claude-hub version is
        # upgraded here via zero-downtime handover so streaming sessions never notice.
        st = ensure_router_running(home, upgrade_stale=True)
        if st.get("stale"):
            raise RuntimeError("Router is still outdated. Run `claude-router upgrade` or stop it when idle.")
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
        dm_s = "dynamic" if st.get("dynamic_margin", True) else "static"
        print(
            f"{theme.green_bold('✓')} Local auth router running on {theme.cyan_bold(addr)} "
            f"(pid {st['pid']}, failover {fo}, pre-switch {thresh_s} [{dm_s}], policy {pol_s})"
        )
        if st.get("stale"):
            print(theme.yellow(f"  ! Already running v{st.get('version')} (this is v{__version__}): run `claude-router restart`."))
        return 0

    if action == "stop":
        drain = 0.0 if args.force else float(args.drain if args.drain is not None else DEFAULT_DRAIN_TIMEOUT)
        stopped = stop_router_daemon(home, drain_timeout=drain, wait=True)
        if args.json:
            print(json.dumps({"stopped": stopped}, indent=2))
            return 0
        if stopped:
            print(f"{theme.green_bold('✓')} Stopped local auth router (port, secret & routes preserved for restart).")
            print(theme.dim("  Routed sessions get connection errors until it is started again (`claude-router start`)."))
        else:
            print(f"{theme.dim('○')} Local auth router is not running.")
        return 0

    if action in ("restart", "upgrade"):
        if action == "upgrade" and not args.force:
            cur = get_router_status(home)
            if cur.get("running") and not cur.get("stale"):
                if args.json:
                    print(json.dumps({**cur, "upgraded": False}, indent=2))
                else:
                    print(f"{theme.green_bold('✓')} Router already runs v{cur.get('version')} (current). Nothing to do.")
                return 0
        st = restart_router_daemon(
            home,
            port=args.port,
            auto_failover=args.auto_failover,
            switch_threshold=args.threshold,
            policy=args.policy,
            graceful=not args.force,
        )
        if st.get("stale") or st.get("version") != __version__:
            raise RuntimeError("Router version did not change to the installed version.")
        if args.json:
            print(json.dumps(st, indent=2))
            return 0
        print(_router_restart_message(theme, st, "Restarted" if action == "restart" else "Upgraded"))
        return 0

    if action == "failover":
        val = value.lower()
        if val not in ("on", "off", "true", "false", "1", "0"):
            raise ValueError("Usage: `claude-router failover on|off`")
        enabled = val in ("on", "true", "1")
        res = _router_set_settings(home, {"auto_failover": enabled})
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        state_s = theme.green_bold("ON") if enabled else theme.yellow_bold("OFF")
        print(f"{theme.green_bold('✓')} Automatic proactive + 429/401 quota failover is now {state_s}.")
        return 0

    if action == "dynamic-margin":
        val = value.lower()
        if val not in ("on", "off", "true", "false", "1", "0"):
            raise ValueError("Usage: `claude-router dynamic-margin on|off`")
        enabled = val in ("on", "true", "1")
        res = _router_set_settings(home, {"dynamic_margin": enabled})
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        state_s = theme.green_bold("ON") if enabled else theme.yellow_bold("OFF")
        print(f"{theme.green_bold('✓')} Dynamic confidence/velocity safety margin is now {state_s}.")
        return 0

    if action == "circuits":
        st = get_router_status(home)
        circuits = st.get("circuits") or {}
        if args.json:
            print(json.dumps({"running": bool(st.get("running")), "circuits": circuits}, indent=2))
            return 0
        if not st.get("running"):
            print(theme.dim("Local auth router is in standby (no circuit breakers active)."))
            return 0
        if not circuits:
            print(f"{theme.green_bold('✓')} All account circuit breakers closed (healthy).")
            return 0
        rows_cb = [
            (
                [
                    theme.bold(acct),
                    theme.red_bold("OPEN") if cb.get("state") == "open" else theme.yellow(str(cb.get("state"))),
                    str(cb.get("failures", 0)),
                    str(cb.get("last_error") or "·"),
                ],
                [],
            )
            for acct, cb in sorted(circuits.items())
        ]
        for line in render_table(theme, [Column("ACCOUNT"), Column("STATE"), Column("FAILS", align="right"), Column("LAST ERROR", flex=True)], rows_cb):
            print(line)
        return 0

    if action == "threshold":
        raw_v = value.rstrip("%")
        if not raw_v:
            raise ValueError("Usage: `claude-router threshold <50-99>` (e.g. `claude-router threshold 96`)")
        try:
            num = float(raw_v)
        except ValueError as exc:
            raise ValueError(f"Invalid threshold '{raw_v}'. Expected a number between 50 and 99.") from exc
        if not 50.0 <= num <= 99.0:
            raise ValueError(f"Threshold {num:g} is out of range. Expected a number between 50 and 99.")
        tval = clamp_threshold(num)
        res = _router_set_settings(home, {"switch_threshold": tval})
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        print(
            f"{theme.green_bold('✓')} Launch ceiling set to {theme.cyan_bold(f'{tval:g}%')} "
            f"{theme.dim('(including reserve)')}"
        )
        return 0

    if action == "policy":
        pol = value.lower()
        if pol not in VALID_ROUTING_POLICIES:
            raise ValueError(f"Usage: `claude-router policy {'|'.join(VALID_ROUTING_POLICIES)}`")
        res = _router_set_settings(home, {"policy": pol})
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

    if action == "notify":
        lvl = value.lower()
        if lvl == "test":
            sent = send_desktop_notification("Test notification", "claude-hub notifications are working")
            if args.json:
                print(json.dumps({"sent": sent}, indent=2))
            elif sent:
                print(f"{theme.green_bold('✓')} Sent a test notification.")
            else:
                print(f"{theme.yellow('!')} Desktop notifications are not available here (or CLAUDE_HUB_NO_NOTIFY is set).")
            return 0 if sent else 1
        if not lvl:
            cur = get_router_status(home)
            level = str(cur.get("notify") or load_router_config(home).get("notify", "important"))
            if args.json:
                print(json.dumps({"notify": level}, indent=2))
            else:
                print(f"Notifications: {theme.cyan_bold(level)}  {theme.dim('(off | important | all | test)')}")
            return 0
        if lvl not in VALID_NOTIFY_LEVELS:
            raise ValueError("Usage: `claude-router notify off|important|all|test`")
        res = _router_set_settings(home, {"notify": lvl})
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        desc = {
            "off": "no desktop notifications",
            "important": "quota failovers, revoked tokens, all accounts exhausted",
            "all": "important events + every proactive pre-limit switch",
        }[lvl]
        print(f"{theme.green_bold('✓')} Notifications set to {theme.cyan_bold(lvl)} {theme.dim(f'({desc})')}")
        return 0

    if action == "logs":
        n = int(args.lines if args.lines is not None else 30)
        if not 1 <= n <= 100_000:
            raise ValueError("--lines must be between 1 and 100000")
        lp = router_log_path(home)
        tail = _read_log_tail(lp, n) if lp.is_file() else []
        if args.json:
            print(json.dumps(tail, indent=2))
            return 0
        if not tail:
            print(theme.dim("No router logs yet."))
            return 0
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
        ("Notify", theme.dim(str(st.get("notify") or "important"))),
    ]
    if st.get("running"):
        pro_s = f" ({st.get('proactive_swaps', 0)} proactive)" if st.get("proactive_swaps") else ""
        infl = int(st.get("inflight") or 0)
        infl_s = f" · {infl} in flight" if infl else ""
        ver_s = f"v{st.get('version') or '?'}"
        meta.append(
            (
                "Daemon",
                f"pid {st['pid']} · {ver_s} · {st.get('total_requests', 0)} reqs · "
                f"{st.get('total_swaps', 0)} swaps{pro_s}{infl_s}",
            )
        )
    for line in render_header(theme, "claude-hub Live Auth Router", f"v{__version__}", meta=meta):
        print(line)
    if st.get("stale"):
        print(
            theme.yellow_bold("  ! ")
            + theme.yellow(f"The running router is v{st.get('version')}, but claude-hub is v{__version__}. ")
            + theme.dim("Run `claude-router restart` to load the new code.")
        )
        if "handover" not in (st.get("features") or []):
            print(theme.dim("    (This old router cannot hand over live connections: restart when no session is mid-response.)"))
    if st.get("unresponsive_pid"):
        print(
            theme.red_bold("  ✗ ")
            + theme.red(f"Router pid {st['unresponsive_pid']} is alive but not answering. ")
            + theme.dim("Run `claude-router restart --force`.")
        )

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
            print(theme.dim("  Router starts automatically when you run `claude-hub run` or `claude-<acct>`."))
        else:
            print(theme.dim("  Start a live-routed session with `claude-hub run` (or `claude-pool`)."))
    return 0


_NO_ASSET_REFRESH_CMDS = frozenset({"init", "sync", "statusline", "observe", "doctor", "uninstall"})
_AUTO_ASSET_REFRESH = True


def _refresh_generated_assets(cmd: str | None) -> None:
    """After a claude-hub upgrade, rewrite the stale launcher/wrappers once (cheap stamp check).

    The generated ``claude-profile`` launcher and ``claude-<acct>`` wrappers are copies written by
    ``claude-hub sync``; without this they keep running old code until the user re-syncs.
    """
    if not _AUTO_ASSET_REFRESH or cmd in _NO_ASSET_REFRESH_CMDS or os.environ.get("CLAUDE_HUB_NO_AUTO_SYNC"):
        return
    try:
        from claude_hub import sync as sync_mod

        refresh = getattr(sync_mod, "ensure_generated_assets_current", None)
        if refresh is None:
            return
        refreshed = refresh(resolve_home())
    except Exception:
        return
    if refreshed and sys.stderr.isatty():
        print(f"claude-hub: refreshed {', '.join(refreshed)} for v{__version__}", file=sys.stderr)


def cmd_statusline(args: argparse.Namespace) -> int:
    """`claude-hub statusline`: Claude Code statusLine command, or (--install) wire it into profiles."""
    from claude_hub import statusline as sl

    if not (args.install or args.uninstall):
        return sl.main()
    home = resolve_home()
    theme = _make_theme(args)
    reg = load_registry(home)
    accounts = reg.get("accounts") or []
    if args.account:
        wanted = {a.strip() for a in args.account.split(",") if a.strip()}
        unknown = wanted - {str(a.get("name")) for a in accounts}
        if unknown:
            raise ValueError(f"Unknown account(s): {', '.join(sorted(unknown))}")
        accounts = [a for a in accounts if str(a.get("name")) in wanted]
    dirs: list[pathlib.Path] = []
    for acc in accounts:
        d = pathlib.Path(str(acc.get("config_dir"))).expanduser()
        if not any(same_path(d, x) for x in dirs):
            dirs.append(d)
    results = sl.install_statusline(dirs, home=home, force=args.force, uninstall=args.uninstall)
    code = int(any(r["result"].startswith("skipped") for r in results))
    if args.json:
        print(json.dumps(results, indent=2))
        return code
    for r in results:
        ok = r["result"].startswith(("installed", "removed", "already"))
        mark = theme.green_bold("✓") if ok else theme.yellow("!")
        print(f"{mark} {short_path(r['config_dir'], home)}: {r['result']}")
    if not args.uninstall:
        print(theme.dim("  Takes effect in new (or resumed) Claude Code sessions."))
    return code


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
    if plan.live_switch:
        # Same router call as execute_handoff's live path, but we need the result to verify it applied
        res = execute_live_switch(
            LiveSwitchPlan(
                can_live_switch=True,
                switch_all=False,
                session_id=plan.session_id,
                short_id=plan.short_id,
                source_account=plan.source_account,
                source_mode=plan.source_mode,
                target_account=plan.target_account,
                target_email=plan.target_email,
                route_slot=plan.route_slot,
                pid=None,
                cwd=plan.cwd,
                router_port=None,
            ),
            home=home,
        )
        if not (res.get("switched") or []):
            print(
                f"{theme.red_bold('error:')} The router switched nothing for {plan.short_id}: no live route matched "
                "(the session may have exited, or it was already moved). Check `claude-sessions`.",
                file=sys.stderr,
            )
            return 1
        if not args.json:
            print(
                f"\n{theme.green_bold('✓')} Updated route for {theme.cyan_bold(plan.short_id)}: "
                f"{theme.bold(plan.source_account or 'default')} → {theme.green_bold(plan.target_account)} "
                f"{theme.dim('(no restart — monitors, shells & context unaffected)')}"
            )
        return 0
    return execute_handoff(plan, reg, home=home)


def _read_passphrase(args: argparse.Namespace, *, confirm: bool = False, optional: bool = False) -> str | None:
    """Safely read an encryption passphrase from stdin or hidden terminal prompt (never CLI args)."""
    if getattr(args, "no_passphrase", False):
        return None
    if getattr(args, "passphrase_stdin", False):
        val = sys.stdin.readline().rstrip("\r\n")
        if not val and not optional:
            raise ValueError("Empty passphrase received on stdin.")
        return val or None
    if getattr(args, "key_file", None):
        return None
    if not sys.stdin.isatty():
        return None if optional else None
    pw = getpass.getpass("Sync passphrase (leave blank for local random key): " if optional else "Sync passphrase: ")
    if not pw:
        return None
    if confirm:
        pw2 = getpass.getpass("Confirm sync passphrase: ")
        if pw != pw2:
            raise ValueError("Passphrases do not match.")
    return pw


def _is_cloud_url(value: str | None) -> bool:
    if not value:
        return False
    low = value.strip().lower()
    return low.startswith(("https://", "http://", "wss://", "ws://"))


def _read_bootstrap_secret(args: argparse.Namespace) -> str:
    env_sec = os.environ.get("CLAUDE_HUB_BOOTSTRAP_SECRET", "").strip()
    if getattr(args, "bootstrap_secret_stdin", False):
        return sys.stdin.read().strip()
    if env_sec:
        return env_sec
    if sys.stdin.isatty():
        return getpass.getpass("Cloudflare worker HUB_BOOTSTRAP_SECRET (input hidden): ").strip()
    raise ValueError("Provide HUB_BOOTSTRAP_SECRET via CLAUDE_HUB_BOOTSTRAP_SECRET or --bootstrap-secret-stdin.")


def cmd_sync(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    action = (getattr(args, "action", None) or "local").strip().lower()
    target = getattr(args, "target", None)

    if action == "local":
        reg = load_registry(home)
        for sd in {normalize_path(shared_dir(home)): shared_dir(home), normalize_path(reg["shared_dir"]): pathlib.Path(reg["shared_dir"])}.values():
            _harden_shared_dir(sd)

        report = sync_all(
            reg,
            home=home,
            update_settings_env=not args.no_settings_env,
            clone_legacy_tmp=args.clone_tmp,
        )

        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
            return int(bool(report.skipped_accounts))

        print(
            f"{theme.green_bold('✓')} Synced {report.accounts_synced} accounts "
            f"({len(reg['shared_subdirs'])} shared dirs, {report.links_created} links updated, "
            f"{report.files_merged} files merged, {report.wrappers_written} wrappers, "
            f"{len(report.shell_loaders)} shell loaders)."
        )
        for w in report.warnings:
            print(f"  {theme.yellow('!')} {w}", file=sys.stderr)
        return int(bool(report.skipped_accounts))

    if action == "init":
        if not target:
            raise ValueError(
                "Usage: `claude-hub sync init <https://worker.workers.dev>` (real-time cloud sync) "
                "OR `claude-hub sync init <sync-directory> [--backend folder|git]`"
            )
        if _is_cloud_url(target):
            sec = _read_bootstrap_secret(args)
            res = bootstrap_cloud_sync(
                target,
                sec,
                workspace_id=getattr(args, "workspace", "default") or "default",
                home=home,
                auto_start=not getattr(args, "no_auto_start", False),
            )
            daemon_info = None
            if not getattr(args, "no_auto_start", False):
                daemon_info = ensure_sync_daemon_running(home, wait_s=2.0)
            res["daemon_started"] = bool(daemon_info)
            if args.json:
                print(json.dumps(res, indent=2))
                return 0
            print(f"{theme.green_bold('✓')} Initialized real-time Cloudflare sync at {theme.cyan_bold(res['url'])}")
            print(f"  Workspace  : {res['workspace_id']}  ·  Device ID: {res['device_id']}")
            print(f"  Machine ID : {theme.cyan_bold(res['machine_id'])}")
            print(f"  Privacy    : {theme.green('Claude credentials, prompts & code are NEVER uploaded')}")
            print(theme.dim("  Add another computer: `claude-hub sync invite`"))
            return 0

        pw = _read_passphrase(args, confirm=True, optional=True)
        cfg = init_machine_sync(
            target,
            backend=args.backend,
            passphrase=pw,
            include_transcripts=bool(args.transcripts),
            home=home,
        )
        if args.json:
            print(json.dumps(cfg, indent=2))
            return 0
        print(f"{theme.green_bold('✓')} Initialized encrypted {cfg['backend']} sync at {short_path(cfg['target'], home)}")
        print(f"  Machine ID : {theme.cyan_bold(cfg['machine_id'])}  ·  Key ID: {theme.dim(cfg['key_id'])}")
        print(f"  Credentials: {theme.green('NEVER synced')} (local-only firewall enforced)")
        print(theme.dim("  Join another machine with: `claude-hub sync join <same-sync-dir>`"))
        return 0

    if action == "invite":
        ttl_m = int(getattr(args, "ttl", 15) or 15)
        inv = create_cloud_invite(home=home, ttl_minutes=ttl_m)
        cst = get_sync_daemon_status(home, query_ipc=False)
        url = cst.get("url") or "<worker-url>"
        ws = inv.get("workspace_id") or cst.get("workspace_id") or "default"
        join_cmd = f"claude-hub sync join {url} --code {inv['invite_code']}" + (
            f" --workspace {ws}" if ws != "default" else ""
        )
        inv["join_command"] = join_cmd
        if args.json:
            print(json.dumps(inv, indent=2))
            return 0
        print(f"{theme.green_bold('✓')} Created single-use device invite (valid {inv.get('ttl_minutes', ttl_m)} min)")
        print(f"  Invite code: {theme.cyan_bold(str(inv['invite_code']))}")
        print(f"  Run on the new computer:\n    {theme.bold(join_cmd)}")
        return 0

    if action == "join":
        if not target:
            raise ValueError(
                "Usage: `claude-hub sync join <https://worker.workers.dev> --code <chi_...>` "
                "OR `claude-hub sync join <sync-directory> [--key-file PATH|--passphrase-stdin]`"
            )
        if _is_cloud_url(target):
            code = (getattr(args, "code", None) or "").strip()
            if not code:
                if sys.stdin.isatty():
                    code = getpass.getpass("Single-use invite code (chi_...): ").strip()
                else:
                    raise ValueError("Pass `--code <chi_...>` to join a Cloudflare sync workspace.")
            res = join_cloud_sync(
                target,
                code,
                workspace_id=getattr(args, "workspace", "default") or "default",
                home=home,
                auto_start=not getattr(args, "no_auto_start", False),
            )
            daemon_info = None
            if not getattr(args, "no_auto_start", False):
                daemon_info = ensure_sync_daemon_running(home, wait_s=2.0)
            res["daemon_started"] = bool(daemon_info)
            if args.json:
                print(json.dumps(res, indent=2))
                return 0
            print(f"{theme.green_bold('✓')} Enrolled in real-time Cloudflare sync at {theme.cyan_bold(res['url'])}")
            print(f"  Workspace  : {res['workspace_id']}  ·  Device ID: {res['device_id']}")
            print(f"  Machine ID : {theme.cyan_bold(res['machine_id'])}")
            print(theme.dim("  Next: authenticate local Claude profiles and check `claude-hub accounts identity`."))
            return 0

        pw = _read_passphrase(args, confirm=False, optional=bool(args.key_file))
        cfg = join_machine_sync(
            target,
            backend=args.backend,
            passphrase=pw,
            key_file=args.key_file,
            include_transcripts=bool(args.transcripts),
            home=home,
        )
        if args.json:
            print(json.dumps(cfg, indent=2))
            return 0
        print(f"{theme.green_bold('✓')} Joined encrypted {cfg['backend']} sync at {short_path(cfg['target'], home)}")
        print(f"  Machine ID : {theme.cyan_bold(cfg['machine_id'])}  ·  Key ID: {theme.dim(cfg['key_id'])}")
        print(theme.dim("  Run `claude-hub sync now` to pull peer analytics and push local state."))
        return 0

    if action == "devices":
        if is_cloud_sync_configured(home):
            try:
                remote = list_cloud_devices_remote(home=home)
                devs = remote.get("devices") or []
                source_lbl = "live coordinator"
            except Exception:
                with database(home, write=False) as db:
                    devs = list_cloud_devices(db)
                source_lbl = "local cache (offline)"
        else:
            with database(home, write=False) as db:
                devs = list_cloud_devices(db)
            source_lbl = "local cache"
        if args.json:
            print(json.dumps({"source": source_lbl, "devices": devs}, indent=2))
            return 0
        for line in render_header(theme, "Enrolled Sync Devices", source_lbl):
            print(line)
        if not devs:
            print(theme.dim("  No devices enrolled yet. Run `claude-hub sync init https://...`"))
            return 0
        rows_d = []
        for d in devs:
            if d.get("revoked_at"):
                st_badge = theme.badge_err("REVOKED")
            elif d.get("connected"):
                st_badge = theme.badge_ok("ONLINE")
            else:
                st_badge = theme.badge_muted("OFFLINE")
            age = format_duration(time.time() - float(d["last_seen"])) + " ago" if d.get("last_seen") else "·"
            rows_d.append(
                (
                    [
                        theme.bold(str(d.get("hostname") or d["machine_id"])),
                        theme.dim(str(d.get("device_id") or "")),
                        theme.dim(str(d["machine_id"])),
                        str(d.get("platform") or "?"),
                        st_badge,
                        age,
                    ],
                    [],
                )
            )
        cols = [
            Column("HOSTNAME"),
            Column("DEVICE ID"),
            Column("MACHINE ID"),
            Column("PLATFORM"),
            Column("STATE"),
            Column("LAST SEEN", flex=True),
        ]
        for line in render_table(theme, cols, rows_d):
            print(line)
        return 0

    if action == "revoke":
        if not target:
            raise ValueError("Usage: `claude-hub sync revoke <device_id_or_machine_id>`")
        res = revoke_cloud_device(target, home=home)
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        print(
            f"{theme.green_bold('✓')} Revoked device {theme.bold(str(res.get('revoked_device_id')))} "
            f"(machine {res.get('machine_id')}) and closed active sessions."
        )
        return 0

    if action == "daemon":
        sub_act = (target or "status").strip().lower()
        if sub_act == "start":
            info = ensure_sync_daemon_running(home, wait_s=3.0)
            st = get_sync_daemon_status(home, query_ipc=True)
            if args.json:
                print(json.dumps({"started": bool(info), "status": st}, indent=2))
                return 0 if info else 1
            if info:
                print(f"{theme.green_bold('✓')} Sync daemon running (pid {info['pid']}, state={st['state']})")
                return 0
            print(f"{theme.yellow_bold('!')} Sync daemon could not start (is cloud sync configured?).", file=sys.stderr)
            return 1
        if sub_act == "stop":
            stopped = stop_sync_daemon(home)
            if args.json:
                print(json.dumps({"stopped": stopped}, indent=2))
                return 0
            print(f"{theme.green_bold('✓')} Sync daemon stopped." if stopped else theme.dim("Sync daemon was not running."))
            return 0
        if sub_act == "restart":
            stop_sync_daemon(home)
            info = ensure_sync_daemon_running(home, wait_s=3.0)
            st = get_sync_daemon_status(home, query_ipc=True)
            if args.json:
                print(json.dumps({"restarted": bool(info), "status": st}, indent=2))
                return 0 if info else 1
            print(f"{theme.green_bold('✓')} Sync daemon restarted (pid {info['pid'] if info else '?'}, state={st['state']})")
            return 0
        st = get_sync_daemon_status(home, query_ipc=True)
        if args.json:
            print(json.dumps(st, indent=2))
            return 0
        print(
            f"Sync daemon: {'running (pid ' + str(st['daemon_pid']) + ')' if st['daemon_running'] else 'stopped'} "
            f"· state={st['state']} · outbox={st['outbox']['pending_total']} pending"
        )
        return 0

    if action == "doctor":
        reg = load_registry(home)
        report = run_sync_doctor(reg, home=home)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
            return 1 if report.failures else 0
        for line in render_header(theme, "claude-hub sync doctor", f"v{__version__}"):
            print(line)
        for c in report.checks:
            tag = {
                "PASS": theme.green_bold("✓ PASS"),
                "INFO": theme.cyan_bold("i INFO"),
                "WARN": theme.yellow_bold("! WARN"),
                "FAIL": theme.red_bold("✕ FAIL"),
            }.get(c.level, c.level)
            print(f"  {tag}  {theme.dim(c.category.ljust(9))}  {c.message}")
        return 1 if report.failures else 0

    if action in ("push", "pull", "now"):
        cloud_res: dict[str, Any] | None = None
        folder_rep = None
        if action == "now" and is_cloud_sync_configured(home):
            cloud_res = flush_sync_daemon(home, force_snapshot=bool(getattr(args, "snapshot", False)))
            if cloud_res is None or not cloud_res.get("ok"):
                cloud_res = sync_now_http(home=home, force_snapshot=bool(getattr(args, "snapshot", False)))

        folder_cfg = sync_status(home).get("configured")
        if folder_cfg or cloud_res is None:
            if action == "push":
                folder_rep = push_sync(home, force=bool(args.force))
            elif action == "pull":
                folder_rep = pull_sync(home)
            else:
                folder_rep = sync_now(home)

        if args.json:
            if cloud_res is not None and folder_rep is None:
                print(json.dumps(cloud_res, indent=2))
            elif cloud_res is not None and folder_rep is not None:
                print(json.dumps({"cloud": cloud_res, "folder": folder_rep.to_dict()}, indent=2))
            else:
                print(json.dumps(folder_rep.to_dict(), indent=2))
            return 0
        if cloud_res is not None:
            print(
                f"{theme.green_bold('✓')} Real-time cloud sync ({cloud_res.get('transport', 'ws')}): "
                f"pushed {cloud_res.get('pushed', 0)} · acked {cloud_res.get('acked', 0)} · "
                f"pull={cloud_res.get('pull_mode', 'ok')} · head seq #{cloud_res.get('head_seq', 0)}"
            )
        if folder_rep is not None:
            print(
                f"{theme.green_bold('✓')} Cross-machine sync ({action}) complete: "
                f"pushed {folder_rep.pushed_ops} op(s), pulled {folder_rep.pulled_ops} op(s) from {folder_rep.peers_seen} peer(s)"
                + (f" ({folder_rep.skipped_duplicates} duplicate(s) skipped)" if folder_rep.skipped_duplicates else "")
            )
            if folder_rep.transcripts_pushed or folder_rep.transcripts_pulled or folder_rep.transcript_conflicts:
                print(
                    f"  Transcripts: +{folder_rep.transcripts_pushed} pushed · +{folder_rep.transcripts_pulled} pulled"
                    + (f" · {folder_rep.transcript_conflicts} conflict copy(ies)" if folder_rep.transcript_conflicts else "")
                )
            for w in folder_rep.warnings:
                print(f"  {theme.yellow('!')} {w}", file=sys.stderr)
        return 0

    if action in ("status", "peers"):
        st = sync_status(home)
        cst = get_sync_daemon_status(home, query_ipc=True)
        if cst.get("configured") and cst.get("connected") and not cst.get("cloud_metrics"):
            with contextlib.suppress(Exception):
                cst["cloud_metrics"] = fetch_cloud_metrics(home=home, timeout=4.0)
        if args.json:
            print(json.dumps({**st, "cloud": cst}, indent=2))
            return 0

        if cst.get("configured"):
            st_badge = (
                theme.badge_ok("CONNECTED")
                if cst.get("connected")
                else (theme.badge_err("REVOKED") if cst.get("state") == "revoked" else theme.badge_warn(str(cst.get("state") or "offline").upper()))
            )
            rtt_s = f"{cst['rtt_ms']:.1f}ms" if cst.get("rtt_ms") is not None else "·"
            ack_s = f"{format_duration(time.time() - float(cst['last_ack_at']))} ago" if cst.get("last_ack_at") else "·"
            meta_c = [
                ("Coordinator", f"{theme.cyan_bold(str(cst['url']))}  (workspace '{cst.get('workspace_id')}')"),
                ("State", f"{st_badge}  ·  RTT {rtt_s}  ·  seq #{cst.get('head_seq', 0)}  ·  last ack {ack_s}"),
                ("Devices", f"{cst.get('devices_connected', 0)}/{cst.get('devices_total', 0)} online  ·  {cst.get('active_reservations', 0)} active reservation(s)"),
                ("Outbox", f"{cst['outbox']['pending_total']} pending ({cst['outbox']['pending_immediate']} imm, {cst['outbox']['pending_batched']} batch)  ·  {cst['outbox']['acked']} acked"),
            ]
            cm = cst.get("cloud_metrics")
            if isinstance(cm, dict):
                mb = float(cm.get("sqlite_bytes", 0)) / (1024 * 1024)
                meta_c.append(
                    (
                        "Free Tier",
                        f"{cm.get('today_billable_reqs_est', 0)}/{cm.get('free_tier_daily_req_limit', 100_000)} reqs/d  ·  "
                        f"{cm.get('today_sql_writes_est', 0)}/{cm.get('free_tier_daily_sql_write_limit', 100_000)} writes/d  ·  "
                        f"{mb:.2f} MB / 5120 MB",
                    )
                )
            for line in render_header(theme, "Real-Time Cloudflare Coordination", f"v{__version__}", meta=meta_c):
                print(line)

        if not st.get("configured") and not cst.get("configured"):
            print(f"Machine ID: {theme.cyan_bold(st['machine_id'])}")
            print(theme.dim("Cross-machine sync is not configured. Run `claude-hub sync init https://...` or `claude-hub sync init <dir>`."))
            return 0
        if st.get("configured"):
            meta = [
                ("Machine ID", theme.cyan_bold(st["machine_id"])),
                ("Backend", f"{st['backend']}  →  {short_path(st['target'], home)}"),
                ("Key ID", f"{st.get('key_id')}  ·  push seq #{st.get('push_seq', 0)}"),
                ("Freshness", f"{format_duration(st.get('freshness_s'))} ago" if st.get("freshness_s") is not None else "never synced"),
                ("Transcripts", "enabled (encrypted)" if st.get("include_transcripts") else "disabled (metadata/analytics only)"),
            ]
            for line in render_header(theme, "Encrypted Folder/Git Backup Sync", f"v{__version__}", meta=meta):
                print(line)
            peers = st.get("peers") or []
            if not peers:
                print(theme.dim("  No remote peers discovered yet."))
            else:
                rows_p = [
                    (
                        [
                            theme.bold(str(p.get("hostname") or p["machine_id"])),
                            theme.dim(str(p["machine_id"])),
                            str(p.get("platform") or "?"),
                            f"#{p.get('last_pulled_seq', 0)}",
                            f"{p.get('clock_skew_ms', 0):+.0f}ms",
                            format_duration(time.time() - float(p["last_seen"])) + " ago" if p.get("last_seen") else "·",
                        ],
                        [],
                    )
                    for p in peers
                ]
                cols = [
                    Column("HOSTNAME"),
                    Column("MACHINE ID"),
                    Column("OS"),
                    Column("SEQ", align="right"),
                    Column("SKEW", align="right"),
                    Column("LAST SEEN", flex=True),
                ]
                for line in render_table(theme, cols, rows_p):
                    print(line)
        return 0

    if action == "backup":
        if not target:
            raise ValueError("Usage: `claude-hub sync backup <output-file.chbak> [--passphrase-stdin|--cloud]`")
        if getattr(args, "cloud", False):
            snap = fetch_cloud_backup(home=home)
            out_p = pathlib.Path(target).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
            secure_chmod(out_p, 0o600)
            if args.json:
                print(json.dumps({"backup": str(out_p), "kind": "cloud_snapshot"}, indent=2))
                return 0
            print(f"{theme.green_bold('✓')} Exported credential-free cloud snapshot backup -> {short_path(str(out_p), home)}")
            return 0
        pw = _read_passphrase(args, confirm=True, optional=True)
        out_p = create_encrypted_backup(target, passphrase=pw, home=home)
        if args.json:
            print(json.dumps({"backup": str(out_p)}, indent=2))
            return 0
        print(f"{theme.green_bold('✓')} Created encrypted credential-free backup -> {short_path(str(out_p), home)}")
        return 0

    if action == "restore":
        if not target:
            raise ValueError("Usage: `claude-hub sync restore <backup-file.chbak> [--passphrase-stdin]`")
        pw = _read_passphrase(args, confirm=False, optional=True)
        res = restore_encrypted_backup(target, passphrase=pw, home=home)
        if args.json:
            print(json.dumps(res, indent=2))
            return 0
        print(
            f"{theme.green_bold('✓')} Restored encrypted backup: "
            f"{res['applied']} op(s) merged ({res['skipped']} duplicate(s) skipped)."
        )
        return 0

    raise ValueError(
        f"Unknown sync action '{action}'. Use: local, init, invite, join, devices, revoke, daemon, doctor, push, pull, now, status, peers, backup, restore."
    )


def cmd_stats(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    scope = "local" if getattr(args, "local_only", False) else "global"
    data = compute_analytics(
        home,
        range_name=args.range,
        from_date=args.from_date,
        to_date=args.to_date,
        group_by=args.by,
        scope=scope,
        account_filter=args.account,
        model_filter=args.model,
        machine_filter=args.machine,
    )
    if args.json:
        print(json.dumps(data, indent=2))
        return 0

    tot = data["totals"]
    lat = data["latency_ms"]
    reqs = data["requests"]
    sw = data["switches"]
    cs = data.get("cloud_sync") or {}
    tw = term_width()

    hit_s = f"{tot['cache_hit_rate_pct']:.1f}%" if tot.get("cache_hit_rate_pct") is not None else "·"
    thk_s = format_tokens(tot["thinking_tokens"]) if tot["thinking_observed_responses"] else "n/a (not exposed)"
    scope_lbl = "LOCAL" if scope == "local" else ("GLOBAL · live" if cs.get("connected") else ("GLOBAL · stale" if cs.get("stale") else "GLOBAL"))
    grp_note = f"({scope_lbl} · grouped by {data['group_by']})"
    tok_break = (
        f"(in {format_tokens(tot['input_tokens'])} · out {format_tokens(tot['output_tokens'])} · "
        f"cache-w {format_tokens(tot['cache_creation_tokens'])} "
        f"[5m:{format_tokens(tot['cache_5m_tokens'])} 1h:{format_tokens(tot['cache_1h_tokens'])}] · "
        f"cache-r {format_tokens(tot['cache_read_tokens'])})"
    )
    sav_note = f"(est. savings {format_usd(tot['estimated_cache_savings_usd'])})"
    price_note = f"(pricing {data['pricing']['version']}; API-equivalent estimate, NOT subscription charge)"
    meta = [
        ("Window", f"{theme.cyan_bold(data['range']['name'])}  {theme.dim(grp_note)}"),
        ("Tokens", f"{theme.bold(format_tokens(tot['total_tokens']))} total  {theme.dim(tok_break)}"),
        ("Cache & Thinking", f"hit {theme.cyan_bold(hit_s)}  {theme.dim(sav_note)}  ·  thinking {thk_s}"),
        ("API Est. Cost", f"{theme.green_bold(format_usd(tot['estimated_api_cost_usd']))}  {theme.dim(price_note)}"),
        (
            "Latency & Rate",
            f"TTFB p50 {format_ms(lat['ttfb_p50'])} / p95 {format_ms(lat['ttfb_p95'])} / p99 {format_ms(lat['ttfb_p99'])}  "
            f"·  tok/s p50 {lat['throughput_tok_s_p50'] or '·'}  "
            f"·  fail {reqs['failure_rate_pct']:.1f}% ({reqs['failed']}/{reqs['total']})  "
            f"·  switches {sw['total']}",
        ),
    ]
    for line in render_header(theme, "Claude Hub Usage Analytics", f"v{__version__}", meta=meta):
        print(line)

    metric = getattr(args, "metric", "tokens")
    if not getattr(args, "no_chart", False) and data["time_series"]:
        labels = [r["label"] for r in data["time_series"]]
        if metric == "cost":
            vals = [float(r["estimated_api_cost_usd"]) for r in data["time_series"]]
            vfmt = format_usd
            tone = "green"
        elif metric == "requests":
            vals = [float(r["responses"]) for r in data["time_series"]]
            vfmt = lambda v: str(int(round(v)))  # noqa: E731
            tone = "yellow"
        else:
            vals = [float(r["total_tokens"]) for r in data["time_series"]]
            vfmt = format_tokens
            tone = "cyan"
        print(theme.bold(f"TIME SERIES ({data['range']['granularity']} · {metric})"))
        for line in vertical_bar_chart(theme, labels, vals, height=7, width=min(tw - 2, 92), value_fmt=vfmt, tone=tone):
            print(line)
        print()

    if data["breakdown"]:
        if not getattr(args, "no_chart", False):
            print(theme.bold(f"DISTRIBUTION BY {data['group_by'].upper()}"))
            chart_items = []
            for r in data["breakdown"][:12]:
                if metric == "cost":
                    chart_items.append((str(r["label"]), float(r["estimated_api_cost_usd"]), format_usd(r["estimated_api_cost_usd"])))
                elif metric == "requests":
                    chart_items.append((str(r["label"]), float(r["responses"]), f"{r['responses']} req"))
                else:
                    chart_items.append((str(r["label"]), float(r["total_tokens"]), format_tokens(r["total_tokens"])))
            for line in horizontal_bar_chart(theme, chart_items, width=min(tw - 2, 92)):
                print(line)
            print()

        rows_t = []
        for r in data["breakdown"]:
            ch = f"{r['cache_hit_rate_pct']:.0f}%" if r.get("cache_hit_rate_pct") is not None else "·"
            rows_t.append(
                (
                    [
                        theme.bold(str(r["label"])),
                        str(r["responses"]),
                        format_tokens(r["input_tokens"]),
                        format_tokens(r["output_tokens"]),
                        format_tokens(r["cache_creation_tokens"]),
                        format_tokens(r["cache_read_tokens"]),
                        ch,
                        theme.green(format_usd(r["estimated_api_cost_usd"])),
                    ],
                    [],
                )
            )
        cols = [
            Column(data["group_by"].upper()),
            Column("REQS", align="right"),
            Column("INPUT", align="right"),
            Column("OUTPUT", align="right"),
            Column("CACHE-W", align="right"),
            Column("CACHE-R", align="right"),
            Column("HIT%", align="right"),
            Column("API EST", align="right"),
        ]
        for line in render_table(theme, cols, rows_t):
            print(line)
    else:
        print(theme.dim("  No token observations recorded in this range."))
    return 0


def cmd_alias(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    if args.remove:
        target_al = args.remove.strip().lower()
        found = False
        for acc in reg.get("accounts", []):
            als = [a for a in (acc.get("aliases") or []) if a.lower() != target_al]
            if len(als) != len(acc.get("aliases") or []):
                acc["aliases"] = als
                found = True
        if not found:
            raise ValueError(f"Alias '{target_al}' not found.")
        save_registry(reg, home=home)
        if args.json:
            print(json.dumps({"removed": target_al}, indent=2))
        else:
            print(f"{theme.green_bold('✓')} Removed alias {theme.bold(target_al)}")
        return 0

    if not args.alias_name and not args.account:
        mapping: dict[str, str] = {}
        for acc in reg.get("accounts", []):
            for al in acc.get("aliases") or []:
                mapping[str(al)] = str(acc["name"])
        if args.json:
            print(json.dumps(mapping, indent=2))
            return 0
        if not mapping:
            print(theme.dim("No account aliases configured. Add one with `claude-hub alias <alias> <account>`."))
            return 0
        for al, acct in sorted(mapping.items()):
            print(f"  {theme.cyan_bold(al)}  {theme.dim(theme.arrow)}  {theme.bold(acct)}")
        return 0

    if not args.alias_name or not args.account:
        raise ValueError("Usage: `claude-hub alias <alias> <account>` (or `claude-hub alias` to list)")

    al_name = validate_account_name(args.alias_name)
    acct_name = resolve_account_name(reg, args.account)
    if acct_name is None:
        raise ValueError(f"Unknown account '{args.account}'.")
    if al_name in account_map(reg):
        raise ValueError(f"Cannot use '{al_name}' as an alias because it is already an account name.")

    for acc in reg["accounts"]:
        existing = [a for a in (acc.get("aliases") or []) if a.lower() != al_name]
        if acc["name"] == acct_name:
            existing.append(al_name)
        acc["aliases"] = sorted(set(existing))
    save_registry(reg, home=home)
    if args.json:
        print(json.dumps({"alias": al_name, "account": acct_name}, indent=2))
    else:
        print(f"{theme.green_bold('✓')} Alias {theme.cyan_bold(al_name)} {theme.dim(theme.arrow)} {theme.bold(acct_name)}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    home = resolve_home()
    theme = _make_theme(args)
    action = (getattr(args, "action", None) or "show").strip().lower()
    rcfg = load_router_config(home)
    editable_keys = ("policy", "switch_threshold", "dynamic_margin", "auto_failover", "notify")

    if action == "show":
        payload = {
            "machine_id": machine_id(home),
            "policy": rcfg.get("policy", "smart"),
            "switch_threshold": rcfg.get("switch_threshold", 96.0),
            "dynamic_margin": bool(rcfg.get("dynamic_margin", True)),
            "auto_failover": bool(rcfg.get("auto_failover", True)),
            "notify": rcfg.get("notify", "important"),
            "sync_configured": bool(sync_status(home).get("configured")),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
            return 0
        for line in render_kv_panel(
            theme,
            "Claude Hub Configuration",
            [(k, str(v)) for k, v in payload.items()],
        ):
            print(line)
        return 0

    if action == "get":
        k = (args.key or "").strip()
        if not k:
            raise ValueError(f"Usage: `claude-hub config get <key>` ({', '.join(editable_keys)})")
        if k not in rcfg:
            raise ValueError(f"Unknown config key '{k}'. Keys: {', '.join(editable_keys)}")
        val = rcfg[k]
        if args.json:
            print(json.dumps({k: val}, indent=2))
        else:
            print(val)
        return 0

    if action == "set":
        k = (args.key or "").strip()
        v = (args.value or "").strip()
        if not k or not v:
            raise ValueError(f"Usage: `claude-hub config set <key> <value>` ({', '.join(editable_keys)})")
        if k == "policy":
            if v.lower() not in VALID_ROUTING_POLICIES:
                raise ValueError(f"Invalid policy '{v}'. Choose: {', '.join(VALID_ROUTING_POLICIES)}")
            parsed: Any = v.lower()
        elif k == "switch_threshold":
            num = float(v.rstrip("%"))
            if not 50.0 <= num <= 99.0:
                raise ValueError("switch_threshold must be between 50 and 99.")
            parsed = clamp_threshold(num)
        elif k in ("dynamic_margin", "auto_failover"):
            if v.lower() not in ("on", "off", "true", "false", "1", "0"):
                raise ValueError(f"{k} must be on|off (or true|false)")
            parsed = v.lower() in ("on", "true", "1")
        elif k == "notify":
            if v.lower() not in VALID_NOTIFY_LEVELS:
                raise ValueError(f"Invalid notify level '{v}'. Choose: {', '.join(VALID_NOTIFY_LEVELS)}")
            parsed = v.lower()
        else:
            raise ValueError(f"Unknown config key '{k}'. Editable keys: {', '.join(editable_keys)}")
        res = _router_set_settings(home, {k: parsed})
        if args.json:
            print(json.dumps({"key": k, "value": parsed, "result": res}, indent=2))
        else:
            print(f"{theme.green_bold('✓')} Set {theme.cyan_bold(k)} = {theme.bold(str(parsed))}")
        return 0

    raise ValueError(f"Unknown config action '{action}'. Use: show, get, set.")


def cmd_add(args: argparse.Namespace) -> int:
    home = resolve_home()
    reg = load_registry(home)
    theme = _make_theme(args)

    name = validate_account_name(args.name)
    if name in account_map(reg):
        raise ValueError(f"Account '{name}' already exists.")

    # Always store an absolute path: a relative one would resolve against whatever cwd claude-hub runs in
    cdir = pathlib.Path(args.config_dir).expanduser().resolve() if args.config_dir else (home / f".claude-{name}")
    conflict = _profile_dir_conflict(cdir, home, reg, account=name)
    if conflict:
        raise ValueError(f"Refusing to use {cdir} as a profile directory: {conflict}.")
    cdir.mkdir(mode=0o700, parents=True, exist_ok=True)

    if not (cdir / "settings.json").exists():
        for existing in reg.get("accounts", []):
            src_s = pathlib.Path(existing["config_dir"]) / "settings.json"
            if src_s.is_file():
                shutil.copy2(src_s, cdir / "settings.json")
                break

    pri = (
        args.priority
        if args.priority is not None
        else max((a.get("priority", 0) for a in reg["accounts"]), default=0) + 1
    )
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


def _guard_path_key(path: os.PathLike[str] | str) -> str:
    """Comparable form of ``path``: symlinks resolved, normalized, case-folded on case-insensitive OSes."""
    p = pathlib.Path(path).expanduser()
    try:
        p = p.resolve()
    except (OSError, RuntimeError):
        p = p.absolute()
    key = normalize_path(p)
    return key.casefold() if (IS_MACOS or IS_WINDOWS) else key


def _path_relation(a: os.PathLike[str] | str, b: os.PathLike[str] | str) -> str | None:
    """Return "is", "is inside" or "contains" for how ``a`` relates to ``b`` (None if disjoint)."""
    ka, kb = _guard_path_key(a), _guard_path_key(b)
    if ka == kb:
        return "is"
    if ka.startswith(kb.rstrip(os.sep) + os.sep):
        return "is inside"
    if kb.startswith(ka.rstrip(os.sep) + os.sep):
        return "contains"
    return None


def _profile_dir_conflict(
    cdir: pathlib.Path, home: pathlib.Path, reg: dict[str, Any], *, account: str | None
) -> str | None:
    """Why ``cdir`` must not be (or be deleted as) ``account``'s profile directory, or None if safe.

    Linking a profile's shared entries back into ~/.claude-shared (or deleting a directory that holds
    it, the scratchpad, the wrappers or another account's profile) destroys data for every account.
    """
    protected: list[tuple[str, pathlib.Path, bool]] = [  # (label, path, profile may live inside it)
        ("your home directory", home, True),
        ("the shared state directory", shared_dir(home), False),
        ("the shared state directory", pathlib.Path(reg.get("shared_dir") or shared_dir(home)), False),
        ("the persistent scratchpad (tmpdir)", pathlib.Path(reg.get("tmpdir") or (shared_dir(home) / "tmp")), False),
        ("the wrapper bin directory", bin_dir(home), False),
    ]
    if account != "default":
        protected.append(("the default ~/.claude profile", home / ".claude", False))
    for acc in reg.get("accounts", []):
        if acc.get("name") != account and acc.get("config_dir"):
            protected.append((f"the profile of account '{acc['name']}'", pathlib.Path(acc["config_dir"]), False))
    for label, path, may_live_inside in protected:
        rel = _path_relation(cdir, path)
        if rel is None or (rel == "is inside" and may_live_inside):
            continue
        return f"it {rel} {label} ({path})"
    return None


def _assert_deletable_profile_dir(
    cdir: pathlib.Path, home: pathlib.Path, reg: dict[str, Any] | None = None, account: str | None = None
) -> None:
    """Guard `remove --delete-dir` against a corrupted registry pointing at precious directories."""
    if not cdir.is_absolute() or same_path(cdir, cdir.anchor):
        raise ValueError(f"Refusing to delete protected directory {cdir}.")
    conflict = _profile_dir_conflict(cdir, home, reg or {}, account=account)
    if conflict:
        raise ValueError(f"Refusing to delete {cdir}: {conflict}.")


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
        _assert_deletable_profile_dir(cdir, home, reg, name)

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
        if sys.stdin.isatty():
            # Interactive terminal: never echo the secret into scrollback, and don't wait silently for EOF
            raw = getpass.getpass(f"Paste the setup-token for {name} (input hidden): ")
        else:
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
    theme = _make_theme(args)
    try:
        reg = load_registry(home)
    except FileNotFoundError:
        # Fresh install: report it as a FAIL (with JSON in --json mode) instead of aborting
        reg = {"accounts": []}
        report = DoctorReport(
            checks=[
                CheckResult(
                    "FAIL",
                    "registry",
                    f"claude-hub is not initialized ({short_path(str(registry_path(home)), home)} is missing); "
                    "run `claude-hub init --install-shell`",
                )
            ]
        )
    else:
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
        description="Native Claude Code profiles, quota-aware launches and session recovery.",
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

    def monitor(args):
        from claude_hub.monitor import command
        return command(args)

    for name in ("overview", "tui", "history"):
        view = _add_sub(name, help="Local session, capacity and activity observations")
        view.add_argument("--json", action="store_true")
        if name != "history":
            view.add_argument("--model", default="", help="Check admission for this model")
        else:
            view.add_argument("--group", choices=["account", "session", "project", "model"], default="account")
        if name != "overview":
            view.add_argument("--period", choices=["daily", "weekly", "monthly", "yearly"], default="daily")
        if name == "tui":
            view.add_argument(
                "--tab",
                default="overview",
                help="Initial TUI tab (overview, accounts, sessions, analytics, timeline, sync)",
            )
            view.add_argument("--range", choices=list(VALID_RANGES), default="7d", help="Initial analytics time range")
            view.add_argument("--interval", type=float, default=5.0, help="Auto-refresh interval in seconds (2..60)")
            view.add_argument("--ascii", action="store_true", help="Use pure ASCII glyphs instead of Unicode box drawing")
        view.set_defaults(func=monitor)

    # stats (comprehensive persistent analytics)
    p_an = _add_sub(
        "stats",
        aliases=("analytics",),
        help="Comprehensive persistent token, cache, latency, switch & API-equivalent cost analytics",
        description=(
            "Query durable SQLite usage records across arbitrary time windows and grouping dimensions,\n"
            "rendering time-series charts, distribution bars, prompt-cache hit rates & savings,\n"
            "TTFB/total latency percentiles, streaming throughput, and API-equivalent cost estimates."
        ),
        epilog=(
            "Examples:\n"
            "  claude-hub stats                                 # Last 7 days by account\n"
            "  claude-hub stats --range today --by model        # Today broken down by model\n"
            "  claude-hub stats --range month --metric cost     # Monthly API-equivalent cost chart\n"
            "  claude-hub stats --from 2026-12-01 --to 2026-12-29 --by project --json"
        ),
    )
    p_an.add_argument("--range", choices=list(VALID_RANGES), default="7d", help="Time window (default: 7d)")
    p_an.add_argument("--from", dest="from_date", default=None, metavar="YYYY-MM-DD", help="Custom UTC start date (inclusive)")
    p_an.add_argument("--to", dest="to_date", default=None, metavar="YYYY-MM-DD", help="Custom UTC end date (inclusive)")
    p_an.add_argument("--by", "--group", dest="by", choices=list(VALID_GROUPS), default="account", help="Grouping dimension (default: account)")
    an_scope = p_an.add_mutually_exclusive_group()
    an_scope.add_argument("--global", dest="global_scope", action="store_true", help="Aggregate across all synchronized computers (default)")
    an_scope.add_argument("--local", dest="local_only", action="store_true", help="Restrict analytics to this computer only")
    p_an.add_argument("--account", default=None, help="Filter to a single account")
    p_an.add_argument("--model", default=None, help="Filter by model substring (e.g. opus, fable)")
    p_an.add_argument("--machine", default=None, help="Filter to a specific synced machine ID")
    p_an.add_argument("--metric", choices=["tokens", "cost", "requests"], default="tokens", help="Chart metric (default: tokens)")
    p_an.add_argument("--no-chart", action="store_true", help="Show summary table only (skip ASCII/Unicode charts)")
    p_an.add_argument("--ascii", action="store_true", help="Render charts using pure ASCII characters")
    p_an.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_an.set_defaults(func=cmd_stats)

    def observe(args):
        from claude_hub.capture import capture, install
        home = resolve_home()
        if args.install or args.uninstall:
            install(load_registry(home),home,args.uninstall)
        else:
            capture(json.load(sys.stdin))
        return 0

    obs = _add_sub("observe",help="Capture Claude Code turn outcomes from native hooks")
    actions = obs.add_mutually_exclusive_group()
    actions.add_argument("--install",action="store_true")
    actions.add_argument("--uninstall",action="store_true")
    obs.set_defaults(func=observe)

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

    # status / accounts
    p_st = _add_sub(
        "status",
        aliases=("accounts",),
        help="Show all accounts, auth methods, global identity mapping, live sessions, router, and quota status",
        description=(
            "Display every configured Claude Code account, auth source, live session count, local router status,\n"
            "auth lifecycle health, and cached or live 5h/7d quotas.\n"
            "\n"
            "Identity subcommands:\n"
            "  claude-hub accounts identity                 Show local->global account IDs, collisions & link hints\n"
            "  claude-hub accounts link <profile> <target>  Confirm linking a setup-token profile to a global account"
        ),
        epilog="Examples:\n  claude-accounts\n  claude-accounts identity\n  claude-accounts link backup work\n  claude-accounts --health\n  claude-accounts --probe\n  claude-accounts --json",
    )
    p_st.add_argument("accounts_args", nargs="*", help="Optional subcommand: `identity` or `link <profile> <target>`")
    p_st.add_argument("--slug", default=None, help="Optional display slug when running `accounts link`")
    p_st.add_argument("--probe", action="store_true", help="Run native prompts (spends quota)")
    p_st.add_argument("--cli-probe", action="store_true", help="Alias for --probe (spends quota)")
    p_st.add_argument("--health", action="store_true", help="Audit credential expiry, org isolation & cross-account contamination")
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
            "  claude-usage --zero-cost        # Compatibility flag for passive readings"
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
    p_us.add_argument("--cached", action="store_true", help="Show cached readings")
    p_us.add_argument("--refresh", action="store_true", help="Reload local readings. Use status --probe for a paid check")
    p_us.add_argument("--local", action="store_true", help="Show local shared session/task/scratchpad telemetry (zero network unless --live)")
    p_us.add_argument("--live", action="store_true", help="Combine local quota readings with --local summary")
    p_us.add_argument("--zero-cost", action="store_true", help="Compatibility flag. Native quota reads are passive")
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

    # pool / run (unified multi-account live-switching station!)
    p_pl = _add_sub(
        "pool",
        aliases=("run", "station"),
        help="Launch live-routed Claude Code with automatic mid-session account switching",
        description=(
            "Select the optimal account using the dynamic quota-aware scheduler and launch Claude Code\n"
            "through the local loopback router for zero-restart request-boundary account switching.\n"
            "Pass --direct to bypass live routing for a single run."
        ),
        epilog=(
            "Examples:\n"
            "  claude-hub run\n"
            "  claude-hub pool -a work,backup --model opus\n"
            "  claude-hub pool --resume 3e9e32c0 --wait 3600\n"
            "  claude-hub run --direct -- --model sonnet"
        ),
    )
    p_pl.add_argument(
        "-a",
        "--accounts",
        action="append",
        help="Comma-separated (or repeated) account names to pool interchangeably (default: all accounts)",
    )
    p_pl.add_argument(
        "-r",
        "--resume",
        nargs="?",
        const=RESUME_PICKER,
        default=None,
        metavar="ID",
        help="Resume an existing session ID inside the unified pool (no ID: Claude Code's session picker)",
    )
    p_pl.add_argument("--model", default=None, help="Target Claude model for model-aware initial scheduling (also forwarded)")
    p_pl.add_argument("--direct", action="store_true", help="Bypass the local live router for this run")
    p_pl.add_argument("--wait", type=int, default=0, metavar="SECONDS", help="Wait for known resets before launch (0..86400)")
    p_pl.add_argument("--threshold", type=float, default=None, help="Base quota ceiling in percent (50-99, default 96)")
    p_pl.add_argument(
        "--policy",
        choices=list(VALID_ROUTING_POLICIES),
        default=None,
        help="Account selection policy: smart (expiry-first, default), headroom, or priority",
    )
    p_pl.add_argument("--bg", action="store_true", help="Launch pooled session in background daemon")
    p_pl.add_argument("--attach", action="store_true", help="Attach terminal to background pooled session (implies --bg)")
    p_pl.add_argument("--safe-permissions", action="store_true", help="Disable any inherited permission bypass")
    p_pl.add_argument("--probe", action="store_true", help="Run one native prompt per candidate (spends quota)")
    p_pl.add_argument("--dry-run", action="store_true", help="Preview pool plan without launching Claude Code")
    p_pl.add_argument("--json", action="store_true", help="Emit machine-readable JSON plan")
    p_pl.set_defaults(func=cmd_pool)

    # switch (zero-restart live account hot-swap!)
    p_sw = _add_sub(
        "switch",
        aliases=("reroute",),
        help="Switch a live-routed session's serving account in place (no restart)",
        description=(
            "Switch a live-routed Claude Code session to another account at the next request boundary\n"
            "with no restart and without disturbing running shells/monitors. Use --unpin to return\n"
            "a pinned session to automatic scheduler selection, or --fallback-handoff for direct sessions."
        ),
    )
    p_sw.add_argument("session", nargs="?", default="latest", help="Session UUID, 8-char ID, slot ID, or 'latest'")
    p_sw.add_argument(
        "--to",
        default=None,
        help="Target account name (or 'auto' for smart expiry-aware selection); without it, "
        "--pool/--threshold/--policy only update settings and the account stays the same",
    )
    p_sw.add_argument("--unpin", action="store_true", help="Clear manual account pin and return session to automatic scheduling")
    p_sw.add_argument("--pool", action="append", help="Update this session's auto-rotation pool (comma-separated, e.g. work,backup)")
    p_sw.add_argument("--threshold", type=float, default=None, help="Update this session's proactive switch threshold %% (50-99)")
    p_sw.add_argument("--policy", choices=list(VALID_ROUTING_POLICIES), default=None, help="Update this session's scheduling policy")
    p_sw.add_argument("--all", action="store_true", help="Apply to ALL currently routed sessions at once")
    p_sw.add_argument("--probe-target", action="store_true", help="When --to auto, run paid native checks before picking")
    p_sw.add_argument(
        "--fallback-handoff",
        action="store_true",
        help="If the session is not live-routed, fall back to a safe `claude-handoff` (requires --to; "
        "Claude Code flags for the relaunch go after `--`)",
    )
    p_sw.add_argument("--dry-run", action="store_true", help="Preview switch plan without modifying routes")
    p_sw.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sw.set_defaults(func=cmd_switch)

    # router (local loopback auth-routing daemon)
    p_rt = _add_sub(
        "router",
        help="Manage the local live auth router (status, start, stop, restart, upgrade, failover, threshold, dynamic-margin, policy, circuits, notify, logs)",
        description=(
            "Manage the 127.0.0.1 loopback live auth router, zero-downtime handover upgrades,\n"
            "proactive switching policy, dynamic safety margins, and circuit breaker diagnostics."
        ),
        epilog=(
            "Examples:\n"
            "  claude-router                                # Show status, threshold, policy & live slots\n"
            "  claude-router start                          # Start local live router daemon\n"
            "  claude-router threshold 96                   # Base ceiling (50-99, default 96)\n"
            "  claude-router dynamic-margin on              # Dynamic confidence/velocity margins\n"
            "  claude-router policy smart                   # smart (expiry-first) | headroom | priority\n"
            "  claude-router circuits                       # Inspect per-account circuit breakers\n"
            "  claude-router restart                        # Zero-downtime handover reload\n"
            "  claude-router logs --lines 50                # Show recent switch & failover logs"
        ),
    )
    p_rt.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=[
            "status",
            "routes",
            "start",
            "stop",
            "restart",
            "upgrade",
            "ensure",
            "failover",
            "threshold",
            "dynamic-margin",
            "policy",
            "circuits",
            "notify",
            "logs",
        ],
        help="Router action (default: status)",
    )
    p_rt.add_argument(
        "value",
        nargs="?",
        default=None,
        help="Value for `failover`/`dynamic-margin` (on|off), `threshold` (50-99), `policy` (smart|headroom|priority) "
        "or `notify` (off|important|all|test)",
    )
    p_rt.add_argument("--port", type=int, default=None, help="Bind port on 127.0.0.1 (default: 17842)")
    p_rt.add_argument("--threshold", type=float, default=None, help="Proactive pre-switch threshold %% (50-99, default: 96)")
    p_rt.add_argument("--policy", choices=list(VALID_ROUTING_POLICIES), default=None, help="Scheduling policy (smart|headroom|priority)")
    p_rt.add_argument("--auto-failover", dest="auto_failover", action="store_true", default=None, help="Enable proactive + HTTP 429/401 failover")
    p_rt.add_argument("--no-auto-failover", dest="auto_failover", action="store_false", help="Disable automatic failover")
    p_rt.add_argument("--lines", type=int, default=30, help="Number of log lines to display for `logs`")
    p_rt.add_argument(
        "--drain",
        type=float,
        default=None,
        metavar="SECONDS",
        help="`stop`: let in-flight responses finish for up to SECONDS (default: 30)",
    )
    p_rt.add_argument(
        "--force",
        action="store_true",
        help="`stop`/`restart`: do not wait for in-flight responses; `upgrade`: restart even if current",
    )
    p_rt.add_argument("--quiet", action="store_true", help="Suppress output (used by `router ensure`)")
    p_rt.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_rt.set_defaults(func=cmd_router)

    # statusline (Claude Code statusLine command)
    p_sl = _add_sub(
        "statusline",
        help="Record native quota and display profile utilization",
        description="Install the native status line. A profile label cannot verify billing identity.",
        epilog=(
            "Examples:\n"
            "  claude-hub statusline --install              # Add to every profile's settings.json\n"
            "  claude-hub statusline --install --account work,personal\n"
            "  claude-hub statusline --uninstall            # Remove it again (only if claude-hub added it)"
        ),
    )
    p_sl.add_argument("--install", action="store_true", help="Add the status line to each profile's settings.json")
    p_sl.add_argument("--uninstall", action="store_true", help="Remove the claude-hub status line from profiles")
    p_sl.add_argument("--account", default=None, help="Comma-separated accounts to (un)install for (default: all)")
    p_sl.add_argument("--force", action="store_true", help="Replace an existing non-claude-hub statusLine")
    p_sl.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sl.set_defaults(func=cmd_statusline)

    # handoff / adopt
    def _add_handoff_flags(sp: argparse.ArgumentParser, *, default_bg: bool, default_attach: bool) -> None:
        sp.add_argument("session", nargs="?", default="latest", help="Session UUID, 8-char ID, or 'latest'")
        sp.add_argument("--to", required=True, help="Target account name (or 'auto' for smart expiry-aware selection)")
        sp.add_argument("--bg", action="store_true", default=default_bg, help="Launch resumed session in target background daemon")
        sp.add_argument("--attach", action="store_true", default=default_attach, help="Attach terminal to target background session (implies --bg)")
        src_mode = sp.add_mutually_exclusive_group()
        src_mode.add_argument("--stop-source", action="store_true", help="Stop source BG/FG session first (saves active shell/monitor commands to scratchpad)")
        src_mode.add_argument("--keep-source", action="store_true", help="Never stop source worker")
        sp.add_argument("--fork", action="store_true", help="Fork session ID while keeping shared task list & scratchpad")
        sp.add_argument("--restart", action="store_true", help="Force process relaunch even if the session is live-routed")
        sp.add_argument("--safe-permissions", action="store_true", help="Disable any inherited permission bypass")
        sp.add_argument("--no-flags", action="store_true", help="Do not carry over model/effort/permission respawn flags")
        sp.add_argument("--probe-target", action="store_true", help="When --to auto, run paid native checks")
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

    # sync (local profile links + real-time Cloudflare cloud coordination + encrypted folder/Git backup)
    p_sy = _add_sub(
        "sync",
        help="Repair local shared-state links OR manage real-time Cloudflare cloud sync & encrypted folder/Git backups",
        description=(
            "Without arguments (`claude-hub sync` or `claude-hub sync local`): idempotently re-link\n"
            "every local profile to ~/.claude-shared and refresh wrappers & shell loaders.\n"
            "\n"
            "Real-time Cloudflare Durable Object sync:\n"
            "  claude-hub sync init https://<worker>.workers.dev          Bootstrap workspace & enroll machine\n"
            "  claude-hub sync invite                                     Mint single-use code for a new computer\n"
            "  claude-hub sync join https://<worker>.workers.dev --code … Enroll another computer\n"
            "  claude-hub sync status | devices | revoke <id> | doctor    Inspect & manage connected devices\n"
            "  claude-hub sync daemon [start|stop|restart|status]         Manage local WebSocket sync daemon\n"
            "\n"
            "Encrypted folder/Git backup & offline compatibility backend:\n"
            "  claude-hub sync init <dir> [--backend folder|git]          Initialize encrypted folder/Git store\n"
            "  claude-hub sync backup <file> / restore <file>             Credential-free backup & restore"
        ),
        epilog=(
            "Examples:\n"
            "  claude-hub sync                                          # Repair local profile links\n"
            "  claude-hub sync init https://hub.example.workers.dev     # Enable real-time cloud coordination\n"
            "  claude-hub sync invite                                   # Add a second computer\n"
            "  claude-hub sync status                                   # Cloud + folder sync health\n"
            "  claude-hub sync doctor                                   # Deep connectivity & Free-tier check\n"
            "  claude-hub sync init ~/Sync/claude-hub --backend folder  # Optional encrypted folder backup"
        ),
    )
    p_sy.add_argument(
        "action",
        nargs="?",
        default="local",
        choices=[
            "local",
            "init",
            "invite",
            "join",
            "devices",
            "revoke",
            "daemon",
            "doctor",
            "push",
            "pull",
            "now",
            "status",
            "peers",
            "backup",
            "restore",
        ],
        help="Sync action (default: local profile link sync)",
    )
    p_sy.add_argument("target", nargs="?", default=None, help="Coordinator URL, sync directory, device ID, daemon action, or backup path")
    p_sy.add_argument("--workspace", default="default", help="(cloud) Workspace ID (default: default)")
    p_sy.add_argument("--code", default=None, help="(cloud) Single-use invite code (`chi_...`) for `sync join`")
    p_sy.add_argument("--ttl", type=int, default=15, help="(cloud) Invite expiration in minutes (1..60, default: 15)")
    p_sy.add_argument("--bootstrap-secret-stdin", action="store_true", help="(cloud) Read HUB_BOOTSTRAP_SECRET from stdin")
    p_sy.add_argument("--no-auto-start", action="store_true", help="(cloud) Do not auto-start local sync daemon")
    p_sy.add_argument("--snapshot", action="store_true", help="(cloud `sync now`) Request a fresh compact snapshot")
    p_sy.add_argument("--cloud", action="store_true", help="(`sync backup`) Export credential-free cloud snapshot backup")
    p_sy.add_argument("--backend", choices=["folder", "git"], default="folder", help="Folder/Git sync backend (default: folder)")
    p_sy.add_argument("--passphrase-stdin", action="store_true", help="Read encryption passphrase from stdin (non-interactive)")
    p_sy.add_argument("--no-passphrase", action="store_true", help="Use machine-local random 256-bit key instead of passphrase")
    p_sy.add_argument("--key-file", default=None, help="Base64 256-bit key file (0600) for `sync join`")
    p_sy.add_argument("--transcripts", action="store_true", help="Opt-in: also sync encrypted session transcripts (conflict-safe)")
    p_sy.add_argument("--force", action="store_true", help="Force writing a push segment even with 0 new ops")
    p_sy.add_argument("--no-settings-env", action="store_true", help="(local) Skip setting CLAUDE_CODE_TMPDIR in settings.json")
    p_sy.add_argument("--clone-tmp", action="store_true", help="(local) Copy missing scratchpad files from OS temp dir")
    p_sy.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sy.set_defaults(func=cmd_sync)

    # alias
    p_al = _add_sub(
        "alias",
        help="Manage short aliases for accounts",
        description="Assign, list, or remove short aliases for configured Claude accounts.",
        epilog=(
            "Examples:\n"
            "  claude-hub alias                     # List all aliases\n"
            "  claude-hub alias main default        # Map 'main' -> 'default'\n"
            "  claude-hub alias --remove main       # Remove alias 'main'"
        ),
    )
    p_al.add_argument("alias_name", nargs="?", default=None, help="Alias name to assign")
    p_al.add_argument("account", nargs="?", default=None, help="Target account name")
    p_al.add_argument("--remove", default=None, metavar="ALIAS", help="Remove an existing alias")
    p_al.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_al.set_defaults(func=cmd_alias)

    # config
    p_cf = _add_sub(
        "config",
        help="Inspect or update persistent Claude Hub & scheduler preferences",
        description="Show, read, or update persistent scheduler and router configuration.",
        epilog=(
            "Examples:\n"
            "  claude-hub config\n"
            "  claude-hub config set policy smart\n"
            "  claude-hub config set dynamic_margin on\n"
            "  claude-hub config get switch_threshold"
        ),
    )
    p_cf.add_argument("action", nargs="?", default="show", choices=["show", "get", "set"], help="Action (default: show)")
    p_cf.add_argument("key", nargs="?", default=None, help="Config key (policy, switch_threshold, dynamic_margin, auto_failover, notify)")
    p_cf.add_argument("value", nargs="?", default=None, help="Value to set")
    p_cf.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_cf.set_defaults(func=cmd_config)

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
    p_dr.add_argument("--probe", action="store_true", help="Run native prompts (spends quota)")
    p_dr.add_argument("--fix", action="store_true", help="Repair links, wrappers and permissions (runs `sync`) before auditing")
    p_dr.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_dr.set_defaults(func=cmd_doctor)

    return p, sp_map


# Real Claude Code long flags: never reported as typos of our own flags when passed through
_CLAUDE_CODE_FLAGS = frozenset(
    (
        "--add-dir", "--agent", "--agents", "--allowedTools", "--allowed-tools", "--append-system-prompt",
        "--append-system-prompt-file", "--betas", "--chrome", "--no-chrome", "--continue",
        "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--debug", "--debug-file",
        "--disallowedTools", "--disallowed-tools", "--effort", "--fallback-model", "--file", "--fork-session",
        "--from-pr", "--ide", "--include-partial-messages", "--input-format", "--json-schema",
        "--max-budget-usd", "--max-turns", "--mcp-config", "--mcp-debug", "--model", "--name",
        "--no-session-persistence", "--output-format", "--permission-mode", "--permission-prompt-tool",
        "--plugin-dir", "--print", "--remote", "--replay-user-messages", "--resume", "--sandbox",
        "--session-id", "--setting-sources", "--settings", "--strict-mcp-config", "--system-prompt",
        "--system-prompt-file", "--teleport", "--tools", "--verbose", "--version", "--worktree",
    )
)  # fmt: skip
# Things a session positional may legitimately be: 'latest', a router slot ID, or a (prefix of a) UUID
_SESSION_QUERY_RE = re.compile(r"^(latest|p\d+-[\w.-]+|[0-9a-f][0-9a-f-]{5,})$", re.IGNORECASE)
_GLOBAL_COLORS = ("auto", "always", "never")


def _scan_global_prefix(raw: list[str]) -> tuple[int, bool, str]:
    """Skip leading global options; return (index of first other token, saw -h/--help, color)."""
    i, saw_help, color = 0, False, "auto"
    while i < len(raw):
        tok = raw[i]
        if tok in ("-h", "--help"):
            saw_help = True
            i += 1
        elif tok == "--color" and i + 1 < len(raw) and raw[i + 1] in _GLOBAL_COLORS:
            color = raw[i + 1]
            i += 2
        elif tok.startswith("--color=") and tok.split("=", 1)[1] in _GLOBAL_COLORS:
            color = tok.split("=", 1)[1]
            i += 1
        else:
            break
    return i, saw_help, color


def _checked_passthrough(
    args: argparse.Namespace,
    unknown: list[str],
    passthrough: list[str],
    raw: list[str],
    sub: argparse.ArgumentParser,
) -> list[str]:
    """Validate the arguments a pool/switch/handoff/adopt command would forward to Claude Code.

    Everything after ``--`` always passes through untouched. Unknown options before it pass through
    too, except near-typos of our own flags (``--dryrun`` must never silently run the real thing).
    """
    ours = sorted({o for act in sub._actions for o in act.option_strings if o.startswith("--")})
    for tok in unknown:
        name = tok.split("=", 1)[0]
        if not name.startswith("--") or name in _CLAUDE_CODE_FLAGS:
            continue
        match = difflib.get_close_matches(name, ours, n=1, cutoff=0.75)
        if match:
            sub.error(f"unrecognized option '{name}' (did you mean '{match[0]}'?). Pass Claude Code flags after `--`.")

    # `handoff --to work --model opus` must not treat 'opus' (the --model value) as the session ID
    extra = list(unknown)
    sess = getattr(args, "session", None)
    if isinstance(sess, str) and sess != "latest" and not _SESSION_QUERY_RE.match(sess):
        for j in range(1, len(raw)):
            prev = raw[j - 1]
            if raw[j] == sess and prev in extra and prev.startswith("-") and "=" not in prev:
                if any(not t.startswith("-") and _SESSION_QUERY_RE.match(t) for t in extra):
                    sub.error(
                        f"'{sess}' looks like the value of {prev}, not a session ID. "
                        "Put Claude Code flags after `--`, e.g. `claude-hub handoff <ID> --to <acct> -- --model opus`."
                    )
                extra.insert(extra.index(prev) + 1, sess)
                args.session = "latest"
                break

    if args.cmd in ("switch", "reroute") and not getattr(args, "fallback_handoff", False) and (extra or passthrough):
        sub.error(
            f"unrecognized arguments: {' '.join(extra + passthrough)} "
            "(a live switch takes no Claude Code flags; they only apply with --fallback-handoff)"
        )
    return extra + passthrough


def _quiet_broken_pipe() -> None:
    """Point stdout at devnull so the interpreter's exit-time flush cannot raise BrokenPipeError again."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)


def _dispatch(func: Any, args: argparse.Namespace) -> int:
    """Run a command with uniform error handling; flush inside the guard so a closed pipe exits quietly."""
    try:
        rc = int(func(args))
        if sys.stdout is not None:
            sys.stdout.flush()
        return rc
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # Output piped into a closed reader (e.g. `claude-hub sessions | head`): exit quietly.
        _quiet_broken_pipe()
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
        code = getattr(exc, "returncode", None)  # e.g. auth.SetupTokenError: propagate claude's status
        return code if isinstance(code, int) and 0 < code < 256 else 1


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    # `claude-hub launch <account> [claude args...]` forwards every argument verbatim to Claude Code,
    # so it must bypass argparse entirely (flags like `-p`/`--resume` belong to Claude, not us).
    # Leading global options (`--color X`, `-h`) may precede it.
    first, top_help, top_color = _scan_global_prefix(raw)
    if first < len(raw) and raw[first] in ("launch", "exec"):
        from claude_hub.launcher import launch_help_text
        from claude_hub.launcher import main as launch_main

        if top_help:
            print(launch_help_text())
            return 0
        return launch_main(raw[first + 1 :])

    prepare_console()
    parser, subparsers = build_parser()
    passthrough: list[str] = []
    if "--" in raw:
        idx = raw.index("--")
        passthrough = raw[idx + 1 :]
        raw = raw[:idx]

    def _show_help(a: argparse.Namespace) -> int:
        return cmd_help(a, parser, subparsers)

    if top_help:
        # `claude-hub -h <command> ...` shows that command's help; it must never run the command
        topic = raw[first] if first < len(raw) and not raw[first].startswith("-") else None
        return _dispatch(_show_help, argparse.Namespace(color=top_color, topic=None if topic == "help" else topic))

    try:
        args, unknown = parser.parse_known_args(raw)
    except SystemExit:
        # argparse printed usage/help itself: make a closed pipe exit quietly here too
        try:
            sys.stdout.flush()
        except BrokenPipeError:
            _quiet_broken_pipe()
        raise

    # Rich grouped help on no-args, or the `help` subcommand
    if args.cmd is None and registry_path(resolve_home()).is_file():
        return _dispatch(subparsers["overview"].get_default("func"), parser.parse_args(["overview"]))
    if args.cmd is None:
        return _dispatch(_show_help, argparse.Namespace(color=getattr(args, "color", "auto"), topic=None))
    if args.cmd == "help":
        return _dispatch(_show_help, args)
    _refresh_generated_assets(args.cmd)

    if args.cmd in PASSTHROUGH_COMMANDS:
        args.extra = _checked_passthrough(args, unknown, passthrough, raw, subparsers[args.cmd])
    elif unknown or passthrough:
        parser.error(f"unrecognized arguments: {' '.join(unknown + passthrough)}")

    if getattr(args, "attach", False):
        args.bg = True

    return _dispatch(args.func, args)


if __name__ == "__main__":
    raise SystemExit(main())
