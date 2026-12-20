"""Safe cross-account session stopper (background daemon workers & foreground PIDs)."""

from __future__ import annotations

import pathlib
import subprocess
from dataclasses import dataclass, field
from typing import Any

from claude_hub.compat import pid_alive, terminate_process, wait_for_exit
from claude_hub.config import account_command, account_map
from claude_hub.handoff import is_implicit_query, resolve_session
from claude_hub.paths import resolve_home, sync_legacy_session_tmp
from claude_hub.sessions import collect_sessions, verify_claude_process

SUBPROCESS_TIMEOUT = 20


@dataclass
class StopTarget:
    account: str
    kind: str  # bg | fg | bg-stopped
    pid: int | None
    wrapper: str | None
    command: list[str] | None = None
    proc_start: str | None = None  # Claude Code's recorded procStart for the PID (reuse guard)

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


def _verify_pid_is_claude(pid: int, proc_start: str | None = None) -> bool:
    """Confirm ``pid`` is still the same Claude Code process (never signal a recycled unrelated PID)."""
    return verify_claude_process(pid, proc_start)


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


def _cmd_error(proc: subprocess.CompletedProcess[str]) -> str:
    return ((proc.stderr or proc.stdout or "").strip()) or f"exit={proc.returncode}"


def build_stop_plan(
    reg: dict[str, Any],
    session_query: str,
    *,
    account_filter: str | None = None,
    force: bool = False,
    kill: bool = False,
    remove_bg: bool = False,
    home: pathlib.Path | None = None,
    sessions: list[dict[str, Any]] | None = None,
) -> StopPlan:
    """Plan stopping one session. ``session_query`` must be an explicit ID (never blank or 'latest').

    Pass ``sessions`` (from one ``collect_sessions`` call) to reuse a snapshot across several IDs.
    """
    if session_query is None or not str(session_query).strip():
        raise ValueError("claude-stop needs an explicit session ID (full UUID, a 6+ hex prefix, or a router slot).")
    if is_implicit_query(session_query):
        raise ValueError("claude-stop does not accept 'latest': pass the session ID explicitly (see `claude-sessions`).")

    h = home or resolve_home()
    amap = account_map(reg)
    acct_f = account_filter.strip().lower() if account_filter else None
    if acct_f and acct_f not in amap:
        raise ValueError(f"Unknown account '{acct_f}'. Available: {', '.join(amap)}")
    all_sessions = sessions if sessions is not None else collect_sessions(reg, home=h)
    sess = resolve_session(reg, session_query, all_sessions, allow_implicit=False)

    sid = sess["session_id"]
    short = sess["short_id"]
    proc_starts = {int(k): str(v) for k, v in (sess.get("proc_starts") or {}).items() if str(k).isdigit()}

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
        targets.append(
            StopTarget(account=aname, kind="bg", pid=pid, wrapper=wp, command=argv, proc_start=proc_starts.get(pid or 0))
        )

    # 2. Live foreground processes
    for aname in sorted(sess.get("fg_accounts") or set()):
        if acct_f and aname != acct_f:
            continue
        wp, argv = _launcher(aname)
        for pid in (sess.get("fg_pids") or {}).get(aname, []):
            targets.append(
                StopTarget(account=aname, kind="fg", pid=pid, wrapper=wp, command=argv, proc_start=proc_starts.get(pid))
            )

    # 3. Stopped background jobs (jobs/<short>/ on any account) when --rm is requested
    if remove_bg:
        stopped_accounts = set(sess.get("job_accounts") or set())
        if sess.get("mode") == "BG-STOPPED" and sess.get("account"):
            stopped_accounts.add(str(sess["account"]))
        live_bg = set(sess.get("bg_accounts") or set())
        for aname in sorted(stopped_accounts - live_bg):
            if (acct_f and aname != acct_f) or aname not in amap:
                continue
            wp, argv = _launcher(aname)
            targets.append(StopTarget(account=aname, kind="bg-stopped", pid=None, wrapper=wp, command=argv))

    is_live = bool(sess.get("bg_live") or sess.get("fg_live"))
    in_flight = int(sess.get("in_flight") or 0) if is_live else 0
    in_flight_shells = list(sess.get("in_flight_shells") or []) if is_live else []
    has_live = any(t.kind in ("bg", "fg") for t in targets)
    children_unknown = bool(sess.get("children_unknown")) and has_live
    blocked = bool(has_live and not force and (in_flight > 0 or children_unknown))

    notices: list[str] = []
    if blocked and in_flight > 0:
        notices.append(
            f"Refusing to stop {short}: {in_flight} in-flight background shell/monitor command(s) still running. "
            f"Pass --force to stop anyway."
        )
    elif blocked:
        notices.append(
            f"Refusing to stop {short}: could not inspect its running commands (process table unavailable). "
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


def _escalate(pid: int, proc_start: str | None) -> bool:
    """SIGTERM then SIGKILL a verified Claude PID. Returns True once it has exited."""
    if not _verify_pid_is_claude(pid, proc_start):
        return not pid_alive(pid)
    try:
        terminate_process(pid)
        if _wait_for_pid_exit(pid, timeout=3.0):
            return True
        if pid_alive(pid):
            terminate_process(pid, force=True)
        return _wait_for_pid_exit(pid, timeout=2.0)
    except ProcessLookupError:
        return True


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
            if not exited and plan.kill and tgt.pid:
                try:
                    exited = _escalate(tgt.pid, tgt.proc_start)
                except OSError as exc:
                    errors.append(f"{tgt.account} pid {tgt.pid}: {exc}")
                    continue
            if not exited:
                if proc.returncode != 0:
                    why = _cmd_error(proc)
                else:
                    why = f"worker pid {tgt.pid} is still running after `claude stop`" + (
                        "" if plan.kill else " (pass --kill to force)"
                    )
                errors.append(f"{tgt.account} bg stop failed: {why}")
                continue
            removed = False
            if plan.remove_bg:
                rm = _run_account_cmd([*launcher, "rm", plan.short_id])
                removed = rm.returncode == 0
                if not removed:
                    errors.append(f"{tgt.account} rm failed: {_cmd_error(rm)}")
            stopped.append({"account": tgt.account, "kind": "bg", "pid": tgt.pid, "removed": removed})

        elif tgt.kind == "bg-stopped":
            if not plan.remove_bg:
                continue
            if not launcher:
                errors.append(f"{tgt.account}: missing wrapper binary (run `claude-hub sync`)")
                continue
            rm = _run_account_cmd([*launcher, "rm", plan.short_id])
            if rm.returncode == 0:
                stopped.append({"account": tgt.account, "kind": "bg-stopped", "pid": None, "removed": True})
            else:
                errors.append(f"{tgt.account} rm failed: {_cmd_error(rm)}")

        elif tgt.kind == "fg":
            if not tgt.pid:
                continue
            if not _verify_pid_is_claude(tgt.pid, tgt.proc_start):
                notices.append(f"Skipped pid {tgt.pid} on {tgt.account} (already exited or not a Claude process).")
                continue
            try:
                terminate_process(tgt.pid)
                exited = _wait_for_pid_exit(tgt.pid, timeout=5.0)
                if not exited and plan.kill and pid_alive(tgt.pid):
                    terminate_process(tgt.pid, force=True)
                    exited = _wait_for_pid_exit(tgt.pid, timeout=2.0)
            except ProcessLookupError:
                exited = True
            except OSError as exc:
                errors.append(f"{tgt.account} fg pid {tgt.pid}: {exc}")
                continue
            if exited:
                stopped.append({"account": tgt.account, "kind": "fg", "pid": tgt.pid, "removed": False})
            else:
                errors.append(f"{tgt.account} fg pid {tgt.pid} did not exit after SIGTERM (pass --kill to force)")

    status = "stopped" if (stopped and not errors) else ("failed" if errors else "already_stopped")
    return StopOutcome(
        session_id=plan.session_id,
        short_id=plan.short_id,
        status=status,
        stopped_targets=stopped,
        errors=errors,
        notices=notices,
    )
