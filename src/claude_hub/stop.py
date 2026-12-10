"""Safe cross-account session stopper (background daemon workers & foreground PIDs)."""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

from claude_hub.config import account_map
from claude_hub.handoff import resolve_session
from claude_hub.paths import bin_dir, resolve_home, sync_legacy_session_tmp
from claude_hub.sessions import collect_sessions, pid_alive


@dataclass
class StopTarget:
    account: str
    kind: str  # bg | fg | bg-stopped
    pid: int | None
    wrapper: str | None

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
    if not pid_alive(pid):
        return False
    try:
        out = subprocess.check_output(
            ["ps", "-p", str(pid), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=3,
        ).strip()
        low = out.lower()
        return "claude" in low or "mock-bin" in low
    except Exception:
        return False


def _wait_for_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.15)
    return not pid_alive(pid)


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
    bdir = bin_dir(h)
    amap = account_map(reg)
    sessions = collect_sessions(reg, home=h)
    sess = resolve_session(reg, session_query, sessions)

    sid = sess["session_id"]
    short = sess["short_id"]
    acct_f = account_filter.strip().lower() if account_filter else None
    if acct_f and acct_f not in amap:
        raise ValueError(f"Unknown account '{acct_f}'. Available: {', '.join(amap)}")

    targets: list[StopTarget] = []
    # 1. Live background daemon workers
    for aname in sorted(sess.get("bg_accounts") or set()):
        if acct_f and aname != acct_f:
            continue
        wp = str(bdir / amap[aname]["wrapper"]) if aname in amap else None
        pid = (sess.get("bg_pids") or {}).get(aname)
        targets.append(StopTarget(account=aname, kind="bg", pid=pid, wrapper=wp))

    # 2. Live foreground processes
    for aname in sorted(sess.get("fg_accounts") or set()):
        if acct_f and aname != acct_f:
            continue
        wp = str(bdir / amap[aname]["wrapper"]) if aname in amap else None
        for pid in (sess.get("fg_pids") or {}).get(aname, []):
            targets.append(StopTarget(account=aname, kind="fg", pid=pid, wrapper=wp))

    # 3. Stopped background worker if --rm requested
    if not targets and remove_bg and sess.get("mode") == "BG-STOPPED":
        aname = sess.get("account")
        if aname and (not acct_f or aname == acct_f) and aname in amap:
            targets.append(
                StopTarget(
                    account=aname,
                    kind="bg-stopped",
                    pid=None,
                    wrapper=str(bdir / amap[aname]["wrapper"]),
                )
            )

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
        if tgt.kind == "bg":
            if not tgt.wrapper:
                errors.append(f"{tgt.account}: missing wrapper binary")
                continue
            proc = subprocess.run([tgt.wrapper, "stop", plan.short_id], capture_output=True, text=True, timeout=15)
            exited = _wait_for_pid_exit(tgt.pid, timeout=5.0) if tgt.pid else (proc.returncode == 0)
            if not exited and plan.kill and tgt.pid and _verify_pid_is_claude(tgt.pid):
                try:
                    os.kill(tgt.pid, signal.SIGTERM)
                    exited = _wait_for_pid_exit(tgt.pid, timeout=3.0)
                    if not exited and pid_alive(tgt.pid):
                        os.kill(tgt.pid, signal.SIGKILL)
                        exited = _wait_for_pid_exit(tgt.pid, timeout=2.0)
                except OSError as exc:
                    errors.append(f"{tgt.account} pid {tgt.pid}: {exc}")
            if proc.returncode != 0 and not exited:
                err_msg = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
                errors.append(f"{tgt.account} bg stop failed: {err_msg}")
                continue
            if plan.remove_bg:
                subprocess.run([tgt.wrapper, "rm", plan.short_id], capture_output=True, text=True, timeout=15)
            stopped.append({"account": tgt.account, "kind": "bg", "pid": tgt.pid, "removed": plan.remove_bg})

        elif tgt.kind == "bg-stopped":
            if tgt.wrapper and plan.remove_bg:
                proc = subprocess.run([tgt.wrapper, "rm", plan.short_id], capture_output=True, text=True, timeout=15)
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
                os.kill(tgt.pid, signal.SIGTERM)
                exited = _wait_for_pid_exit(tgt.pid, timeout=5.0)
                if not exited and plan.kill and pid_alive(tgt.pid):
                    os.kill(tgt.pid, signal.SIGKILL)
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
