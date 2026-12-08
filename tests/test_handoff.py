"""Tests for cross-account handoff planning, in-flight shell protection, auto-selection, and pinning."""

from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

from claude_hub.auth import probe_accounts_concurrent
from claude_hub.handoff import build_handoff_plan


def _seed_bg_job(home: pathlib.Path, account: str, sid: str, cwd: pathlib.Path, *, in_flight: int, blocked: bool):
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    short = sid[:8]
    roster = cdir / "daemon/roster.json"
    roster.parent.mkdir(parents=True, exist_ok=True)
    roster.write_text(
        json.dumps(
            {
                "proto": 1,
                "workers": {
                    short: {
                        "pid": os.getpid(),
                        "sessionId": sid,
                        "cwd": str(cwd),
                        "startedAt": int(time.time() * 1000),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    js = cdir / f"jobs/{short}/state.json"
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(
        json.dumps(
            {
                "state": "blocked" if blocked else "running",
                "detail": "You've hit your weekly limit · resets Dec 11 at 11pm (UTC)" if blocked else "working",
                "inFlight": {"tasks": in_flight},
                "fan": [{"kind": "shell", "label": "bash long_job.sh"}] if in_flight else [],
                "respawnFlags": ["--model", "opus", "--effort", "xhigh"],
            }
        ),
        encoding="utf-8",
    )


def test_handoff_protects_in_flight_commands_and_pins_task_list(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws"
    ws.mkdir()

    _seed_bg_job(home, "work", sid, ws, in_flight=1, blocked=True)

    # Foreground handoff while 1 shell cmd is in flight -> protects source, forks, and pins task list!
    plan = build_handoff_plan(reg, session_query=sid[:8], to_account="default", home=home, cwd=str(ws))
    assert plan.stop_source is False
    assert plan.fork is True
    assert plan.pin_task_list is True
    assert plan.env_overrides["CLAUDE_CODE_TASK_LIST_ID"] == sid
    assert plan.env_overrides["CLAUDE_CODE_TMPDIR"] == reg["tmpdir"]
    assert "--fork-session" in plan.command
    assert "--model" in plan.command and "opus" in plan.command
    assert any("Protecting 1 in-flight" in n for n in plan.notices)

    # Explicit --stop-source overrides protection and resumes exact session without forcing fork
    plan2 = build_handoff_plan(
        reg, session_query=sid[:8], to_account="default", stop_source=True, home=home, cwd=str(ws)
    )
    assert plan2.stop_source is True
    assert plan2.fork is False
    assert "--fork-session" not in plan2.command


def test_handoff_auto_stops_idle_blocked_worker_and_supports_bg_attach(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws2"
    ws.mkdir()

    _seed_bg_job(home, "work", sid, ws, in_flight=0, blocked=True)

    plan = build_handoff_plan(reg, session_query=sid[:8], to_account="default", bg=True, attach=True, home=home)
    assert plan.stop_source is True
    assert plan.bg is True
    assert plan.attach is True
    assert "--bg" in plan.command
    assert "--resume" in plan.command and sid in plan.command


def test_handoff_to_auto_skips_limited_and_revoked_accounts(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws3"
    ws.mkdir()

    # Probe caches backup=LIMITED, default=OK, work=OK
    probes = probe_accounts_concurrent(reg["accounts"], home=home)
    assert probes["backup"].status == "LIMITED"
    assert probes["default"].status == "OK"
    assert probes["work"].status == "OK"

    # Source is default -> auto must skip backup (LIMITED) and pick work!
    _seed_bg_job(home, "default", sid, ws, in_flight=0, blocked=True)
    plan = build_handoff_plan(reg, session_query=sid[:8], to_account="auto", home=home)
    assert plan.target_account == "work"


def test_handoff_extra_flags_override_respawn_flags(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws4"
    ws.mkdir()

    _seed_bg_job(home, "work", sid, ws, in_flight=0, blocked=True)
    plan = build_handoff_plan(
        reg,
        session_query=sid[:8],
        to_account="default",
        extra=["--model", "sonnet"],
        home=home,
    )
    assert plan.command.count("--model") == 1
    assert "sonnet" in plan.command
    assert "--effort" in plan.command and "xhigh" in plan.command


def test_handoff_unknown_session_raises(isolated_env):
    with pytest.raises(LookupError):
        build_handoff_plan(
            isolated_env["reg"], session_query="deadbeef", to_account="default", home=isolated_env["home"]
        )
