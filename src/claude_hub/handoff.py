"""Seamless foreground and background cross-account session handoff engine."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from claude_hub.auth import (
    get_cached_probe,
    is_quota_block_likely_stale,
    probe_account,
)
from claude_hub.config import account_map
from claude_hub.paths import bin_dir, resolve_home, sync_legacy_session_tmp
from claude_hub.sessions import (
    collect_sessions,
    find_recent_transcripts,
    infer_cwd_from_transcript,
    scratchpad_counts,
    task_summary,
)
from claude_hub.usage import fetch_account_usage, get_cached_usage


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
            "stop_source": self.stop_source,
            "in_flight": self.in_flight,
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
        if s["session_id"].lower() == q or s["short_id"].lower() == q or s["session_id"].lower().startswith(q):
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
                "respawn_flags": [],
                "updated_at": jf.stat().st_mtime,
                "bg_live": False,
                "fg_live": False,
                "bg_account": None,
                "bg_accounts": set(),
                "fg_accounts": set(),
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
) -> str:
    """Choose the highest-priority eligible backup account that is not limited or revoked."""
    blocked_from_jobs: set[str] = set()
    for s in live_sessions:
        acct = s.get("account")
        detail = s.get("detail") or ""
        if (
            acct
            and s.get("status") == "blocked"
            and "limit" in detail.lower()
            and not is_quota_block_likely_stale(detail, float(s.get("updated_at") or 0.0))
        ):
            blocked_from_jobs.add(acct)

    candidates = sorted(reg.get("accounts", []), key=lambda a: a.get("priority", 99))
    scored: list[tuple[float, int, str]] = []
    for acc in candidates:
        name = acc["name"]
        if name == source_account:
            continue
        cdir = pathlib.Path(acc["config_dir"])
        if not (cdir / "oauth_token").is_file() and not (cdir / ".claude.json").is_file():
            continue

        usage_cached = get_cached_usage(name, cdir, home=home)
        if usage_cached and usage_cached.status in ("LIMITED", "REVOKED", "ERROR"):
            continue

        cached = get_cached_probe(name, cdir, home=home)
        if cached and cached.status in ("LIMITED", "REVOKED", "ERROR"):
            continue
        if not cached and not usage_cached and name in blocked_from_jobs:
            continue

        peak = usage_cached.peak_utilization if usage_cached else 50.0
        if probe:
            if os.environ.get("CLAUDE_HUB_API_BASE") or not os.environ.get("CLAUDE_HUB_CLAUDE_BIN"):
                ures = fetch_account_usage(acc)
                if ures.status != "OK":
                    continue
                peak = ures.peak_utilization
            else:
                res = probe_account(acc, home=home)
                if res.status != "OK":
                    continue

        scored.append((peak, int(acc.get("priority", 99)), name))

    if scored:
        # Prefer healthy account with lowest peak utilization (most headroom), tie-break by priority
        scored.sort(key=lambda t: (t[0], t[1]))
        return scored[0][2]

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
    no_flags: bool = False,
    probe_target: bool = False,
    extra: list[str] | None = None,
    home: pathlib.Path | None = None,
    cwd: str | None = None,
) -> HandoffPlan:
    h = home or resolve_home()
    bdir = bin_dir(h)
    amap = account_map(reg)
    live_sessions = collect_sessions(reg)
    sess = resolve_session(reg, session_query, live_sessions, cwd=cwd)

    sid = sess["session_id"]
    short = sess["short_id"]
    src_acc = sess.get("bg_account") or sess.get("account")
    sess_cwd = sess.get("cwd") or cwd or os.getcwd()

    if attach:
        bg = True

    if to_account == "auto":
        target_name = pick_auto_target(reg, src_acc, live_sessions, home=h, probe=probe_target)
    else:
        target_name = to_account
        if target_name not in amap:
            raise ValueError(f"Unknown target account '{target_name}'. Available: {', '.join(amap)}")

    target = amap[target_name]
    target_wrapper = str(bdir / target["wrapper"])
    src_wrapper = str(bdir / amap[src_acc]["wrapper"]) if (src_acc and src_acc in amap) else None

    notices: list[str] = []
    will_stop_source = False
    use_fork = fork
    in_flight = int(sess.get("in_flight") or 0)
    in_flight_shells = list(sess.get("in_flight_shells") or [])

    if sess.get("bg_live") and src_acc and src_wrapper:
        if stop_source:
            will_stop_source = True
            notices.append(f"Will stop {src_acc} background worker {short} first (conversation & tasks preserved).")
        elif not keep_source and in_flight == 0 and sess.get("status") == "blocked":
            will_stop_source = True
            notices.append(
                f"Auto-stopping quota-blocked {src_acc} worker {short} (0 in-flight commands; conversation preserved)."
            )
        elif in_flight > 0:
            notices.append(
                f"Protecting {in_flight} in-flight background command(s) on {src_acc} worker {short} "
                f"(pass --stop-source to terminate them)."
            )
            if not bg:
                use_fork = True

    cmd: list[str] = [target_wrapper]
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
    )


def execute_handoff(plan: HandoffPlan, reg: dict[str, Any]) -> int:
    """Execute a prepared HandoffPlan (never called during --dry-run)."""
    sync_legacy_session_tmp(pathlib.Path(reg["tmpdir"]), plan.session_id, plan.cwd)

    if plan.stop_source and plan.source_wrapper:
        subprocess.run([plan.source_wrapper, "stop", plan.short_id], check=False)
        time.sleep(0.5)

    env = os.environ.copy()
    env.update(plan.env_overrides)

    target_cwd = plan.cwd if os.path.isdir(plan.cwd) else os.getcwd()
    os.chdir(target_cwd)

    if plan.bg:
        proc = subprocess.run(plan.command, env=env, text=True, capture_output=True)
        if proc.stdout:
            print(proc.stdout.strip())
        if proc.stderr:
            print(proc.stderr.strip(), file=os.sys.stderr)
        if proc.returncode != 0:
            return proc.returncode
        if plan.attach:
            m = re.search(r"\b([0-9a-f]{8})\b", proc.stdout or "")
            bg_id = m.group(1) if m else plan.short_id
            os.execvpe(plan.target_wrapper, [plan.target_wrapper, "attach", bg_id], env)
        return 0

    os.execvpe(plan.target_wrapper, plan.command, env)
    return 0
