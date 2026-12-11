"""Safe cross-account session stopper (background daemon workers & foreground PIDs)."""

from __future__ import annotations

import pathlib
import subprocess
from dataclasses import dataclass, field
from typing import Any

from claude_hub.compat import pid_alive, process_command, terminate_process, wait_for_exit
from claude_hub.config import account_command, account_map
from claude_hub.handoff import resolve_session
from claude_hub.paths import resolve_home, sync_legacy_session_tmp
from claude_hub.sessions import collect_sessions

SUBPROCESS_TIMEOUT = 20


@dataclass
class StopTarget:
    account: str
    kind: str  # bg | fg | bg-stopped
    pid: int | None
    wrapper: str | None
    command: list[str] | None = None

    def launcher(self) -> list[str] | None:
        """argv prefix that runs Claude Code as this target's account."""
        if self.command:
            return list(self.command)
        return [self.wrapper] if self.wrapper else None

    def to_dict(self) -> dict[str, Any]:
        return {"account": self.account, "kind": self.kind, "pid": self.pid}


@dataclass
class StopPlan:
    session_id: str
    short_id: str
    cwd: str
    mode: str
    targets: list[StopTarget]
    in_flight: int
    in_flight_shells: list[str]
    blocked_by_in_flight: bool
    force: bool
    kill: bool
    remove_bg: bool
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "short_id": self.short_id,
            "cwd": self.cwd,
            "mode": self.mode,
            "targets": [t.to_dict() for t in self.targets],
            "in_flight": self.in_flight,
            "in_flight_shells": self.in_flight_shells,
            "blocked_by_in_flight": self.blocked_by_in_flight,
            "force": self.force,
            "kill": self.kill,
            "remove_bg": self.remove_bg,
            "notices": self.notices,
        }


@dataclass
class StopOutcome:
    session_id: str
    short_id: str
    status: str  # stopped | already_stopped | blocked | failed
    stopped_targets: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "short_id": self.short_id,
            "status": self.status,
            "stopped_targets": self.stopped_targets,
            "errors": self.errors,
            "notices": self.notices,
        }


def _verify_pid_is_claude(pid: int) -> bool:
    """Confirm ``pid`` is still a Claude Code process (never signal a recycled unrelated PID)."""
    cmd = process_command(pid)
    if not cmd:
        return False
    low = cmd.lower()
    return "claude" in low or "mock-bin" in low


def _wait_for_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    return wait_for_exit(pid, timeout, interval=0.15)


def _run_account_cmd(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run a short Claude Code management command, converting launch failures into a result."""
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=SUBPROCESS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {SUBPROCESS_TIMEOUT}s")
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def build_stop_plan(
    reg: dict[str, Any],
    session_query: str,
    *,
    account_filter: str | None = None,
    force: bool = False,
    kill: bool = False,
    remove_bg: bool = False,
    home: pathlib.Path | None = None,
) -> StopPlan:
    h = home or resolve_home()
    amap = account_map(reg)
    sessions = collect_sessions(reg, home=h)
    sess = resolve_session(reg, session_query, sessions)

    sid = sess["session_id"]
    short = sess["short_id"]
    acct_f = account_filter.strip().lower() if account_filter else None
    if acct_f and acct_f not in amap:
        raise ValueError(f"Unknown account '{acct_f}'. Available: {', '.join(amap)}")

    def _launcher(aname: str) -> tuple[str | None, list[str] | None]:
        if aname not in amap:
            return None, None
        argv = account_command(amap[aname], h)
        return argv[0], argv

    targets: list[StopTarget] = []
    # 1. Live background daemon workers
    for aname in sorted(sess.get("bg_accounts") or set()):
        if acct_f and aname != acct_f:
            continue
        wp, argv = _launcher(aname)
        pid = (sess.get("bg_pids") or {}).get(aname)
        targets.append(StopTarget(account=aname, kind="bg", pid=pid, wrapper=wp, command=argv))

    # 2. Live foreground processes
    for aname in sorted(sess.get("fg_accounts") or set()):
        if acct_f and aname != acct_f:
            continue
        wp, argv = _launcher(aname)
        for pid in (sess.get("fg_pids") or {}).get(aname, []):
            targets.append(StopTarget(account=aname, kind="fg", pid=pid, wrapper=wp, command=argv))

    # 3. Stopped background worker if --rm requested
    if not targets and remove_bg and sess.get("mode") == "BG-STOPPED":
        aname = sess.get("account")
        if aname and (not acct_f or aname == acct_f) and aname in amap:
            wp, argv = _launcher(aname)
            targets.append(StopTarget(account=aname, kind="bg-stopped", pid=None, wrapper=wp, command=argv))

    in_flight = int(sess.get("in_flight") or 0) if (sess.get("bg_live") or sess.get("fg_live")) else 0
    in_flight_shells = list(sess.get("in_flight_shells") or [])
    has_live = any(t.kind in ("bg", "fg") for t in targets)
    blocked = bool(has_live and in_flight > 0 and not force)

    notices: list[str] = []
    if blocked:
        notices.append(
            f"Refusing to stop {short}: {in_flight} in-flight background shell/monitor command(s) still running. "
            f"Pass --force to stop anyway."
        )
    elif not targets:
        notices.append(f"Session {short} is not currently running.")

    return StopPlan(
        session_id=sid,
        short_id=short,
        cwd=sess.get("cwd") or "",
        mode=str(sess.get("mode") or "RECENT"),
        targets=targets,
        in_flight=in_flight,
        in_flight_shells=in_flight_shells,
        blocked_by_in_flight=blocked,
        force=force,
        kill=kill,
        remove_bg=remove_bg,
        notices=notices,
    )


def execute_stop(plan: StopPlan, reg: dict[str, Any]) -> StopOutcome:
    if plan.blocked_by_in_flight:
        return StopOutcome(
            session_id=plan.session_id,
            short_id=plan.short_id,
            status="blocked",
            notices=list(plan.notices),
        )

    if not plan.targets:
        return StopOutcome(
            session_id=plan.session_id,
            short_id=plan.short_id,
            status="already_stopped",
            notices=list(plan.notices),
        )

    # Preserve any legacy /tmp scratchpad files before stopping the worker
    copied = sync_legacy_session_tmp(pathlib.Path(reg["tmpdir"]), plan.session_id, plan.cwd)
    notices: list[str] = []
    if copied:
        notices.append(f"Synced {copied} scratchpad file(s) to persistent tmpdir before stopping.")

    stopped: list[dict[str, Any]] = []
    errors: list[str] = []

    for tgt in plan.targets:
        launcher = tgt.launcher()
        if tgt.kind == "bg":
            if not launcher:
                errors.append(f"{tgt.account}: missing wrapper binary (run `claude-hub sync`)")
                continue
            proc = _run_account_cmd([*launcher, "stop", plan.short_id])
            exited = _wait_for_pid_exit(tgt.pid, timeout=5.0) if tgt.pid else (proc.returncode == 0)
            if not exited and plan.kill and tgt.pid and _verify_pid_is_claude(tgt.pid):
                try:
                    terminate_process(tgt.pid)
                    exited = _wait_for_pid_exit(tgt.pid, timeout=3.0)
                    if not exited and pid_alive(tgt.pid):
                        terminate_process(tgt.pid, force=True)
                        exited = _wait_for_pid_exit(tgt.pid, timeout=2.0)
                except OSError as exc:
                    errors.append(f"{tgt.account} pid {tgt.pid}: {exc}")
            if proc.returncode != 0 and not exited:
                err_msg = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
                errors.append(f"{tgt.account} bg stop failed: {err_msg}")
                continue
            if plan.remove_bg:
                _run_account_cmd([*launcher, "rm", plan.short_id])
            stopped.append({"account": tgt.account, "kind": "bg", "pid": tgt.pid, "removed": plan.remove_bg})

        elif tgt.kind == "bg-stopped":
            if launcher and plan.remove_bg:
                proc = _run_account_cmd([*launcher, "rm", plan.short_id])
                if proc.returncode == 0:
                    stopped.append({"account": tgt.account, "kind": "bg-stopped", "pid": None, "removed": True})
                else:
                    errors.append(f"{tgt.account} rm failed: {(proc.stderr or proc.stdout).strip()}")

        elif tgt.kind == "fg":
            if not tgt.pid:
                continue
            if not _verify_pid_is_claude(tgt.pid):
                notices.append(f"Skipped pid {tgt.pid} on {tgt.account} (already exited or not a Claude process).")
                continue
            try:
                terminate_process(tgt.pid)
                exited = _wait_for_pid_exit(tgt.pid, timeout=5.0)
                if not exited and plan.kill and pid_alive(tgt.pid):
                    terminate_process(tgt.pid, force=True)
                    exited = _wait_for_pid_exit(tgt.pid, timeout=2.0)
                if exited:
                    stopped.append({"account": tgt.account, "kind": "fg", "pid": tgt.pid, "removed": False})
                else:
                    errors.append(f"{tgt.account} fg pid {tgt.pid} did not exit after SIGTERM (pass --kill to force)")
            except OSError as exc:
                errors.append(f"{tgt.account} fg pid {tgt.pid}: {exc}")

    status = "stopped" if (stopped and not errors) else ("failed" if errors else "already_stopped")
    return StopOutcome(
        session_id=plan.session_id,
        short_id=plan.short_id,
        status=status,
        stopped_targets=stopped,
        errors=errors,
        notices=notices,
    )
