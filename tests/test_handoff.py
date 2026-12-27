"""Tests for cross-account handoff planning, in-flight shell protection, auto-selection, and pinning."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time

import pytest

from claude_hub.auth import probe_accounts_concurrent
from claude_hub.handoff import (
    HandoffPlan,
    LiveSwitchPlan,
    build_handoff_plan,
    build_pool_plan,
    detect_bg_session_id,
    execute_handoff,
    execute_live_switch,
    resolve_session,
)
from claude_hub.sessions import collect_sessions
from tests.conftest import BASE_PYTHON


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


SID2 = "22222222-aaaa-4bbb-8ccc-dddddddddddd"


def _seed_fg(home: pathlib.Path, account: str, sid: str, cwd: pathlib.Path, pid: int | None = None) -> int:
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    p = pid or os.getpid()
    sf = cdir / f"sessions/{p}.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(
        json.dumps({"pid": p, "sessionId": sid, "cwd": str(cwd), "startedAt": int(time.time() * 1000)}),
        encoding="utf-8",
    )
    return p


def _seed_transcript(home: pathlib.Path, sid: str, cwd: pathlib.Path) -> None:
    pdir = home / ".claude-shared/projects/-tmp-transcripts"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(cwd)}) + "\n", encoding="utf-8")


def _dead_pid() -> int:
    proc = subprocess.Popen([BASE_PYTHON, "-c", "pass"])
    proc.wait()
    return proc.pid


# --- #1 session resolution -------------------------------------------------------------------


@pytest.mark.parametrize("query", ["", "  ", "\t"])
def test_resolve_session_rejects_blank_query(isolated_env, tmp_path: pathlib.Path, query):
    home = isolated_env["home"]
    _seed_fg(home, "default", isolated_env["session_id"], tmp_path)
    with pytest.raises(ValueError):
        resolve_session(isolated_env["reg"], query, collect_sessions(isolated_env["reg"], home=home))


def test_resolve_session_requires_six_hex_chars_and_reports_ambiguity(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    other = "11111111-2222-4333-8444-999999999999"  # shares the 8-char prefix with `sid`
    _seed_fg(home, "default", sid, tmp_path)
    _seed_transcript(home, other, tmp_path)
    sessions = collect_sessions(reg, home=home)

    for q in ("1", "11111", "1-1-1-1"):
        with pytest.raises(LookupError, match="too short"):
            resolve_session(reg, q, sessions)
    with pytest.raises(LookupError):
        resolve_session(reg, "not-a-session!", sessions)

    with pytest.raises(LookupError, match="ambiguous") as exc:
        resolve_session(reg, sid[:8], sessions)
    assert "FG-LIVE" in str(exc.value) and "TRANSCRIPT" in str(exc.value)

    assert resolve_session(reg, sid, sessions)["session_id"] == sid
    assert resolve_session(reg, other, sessions)["session_id"] == other
    assert resolve_session(reg, sid[:20], sessions)["session_id"] == sid
    assert resolve_session(reg, sid.upper(), sessions)["session_id"] == sid

    with pytest.raises(ValueError):
        resolve_session(reg, "latest", sessions, allow_implicit=False)


# --- #2 never resume a session that is still running elsewhere ------------------------------


def test_handoff_forks_idle_but_running_background_session(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    _seed_bg_job(home, "work", sid, tmp_path, in_flight=0, blocked=False)
    plan = build_handoff_plan(isolated_env["reg"], session_query=sid[:8], to_account="default", home=home)
    assert plan.stop_source is False
    assert plan.fork is True
    assert "--fork-session" in plan.command


@pytest.mark.parametrize("in_flight", [0, 1])
def test_adopt_into_background_forks_live_foreground_or_busy_worker(isolated_env, tmp_path: pathlib.Path, in_flight):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    if in_flight:
        _seed_bg_job(home, "work", sid, tmp_path, in_flight=in_flight, blocked=True)
    else:
        _seed_fg(home, "work", sid, tmp_path)
    plan = build_handoff_plan(reg, session_query=sid[:8], to_account="default", bg=True, attach=True, home=home)
    assert plan.bg is True
    assert plan.stop_source is False
    assert plan.fork is True
    assert "--fork-session" in plan.command


def test_pool_resume_of_live_session_forks(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    _seed_fg(home, "work", sid, tmp_path)

    plan = build_pool_plan(reg, resume_query=sid[:8], home=home, cwd=str(tmp_path))
    assert plan.fork is True
    assert plan.resume_session_id == sid
    assert plan.command[plan.command.index("--resume") + 1] == sid
    assert "--fork-session" in plan.command
    assert plan.to_dict()["fork"] is True

    # A stopped session (transcript only) resumes its exact ID
    _seed_transcript(home, SID2, tmp_path)
    plan2 = build_pool_plan(reg, resume_query=SID2, home=home, cwd=str(tmp_path))
    assert plan2.fork is False
    assert "--fork-session" not in plan2.command


def test_handoff_refuses_to_resume_unknown_full_id(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    short = "abc12345"
    jdir = home / f".claude-work/jobs/{short}"
    jdir.mkdir(parents=True)
    (jdir / "state.json").write_text(json.dumps({"state": "stopped", "cwd": str(tmp_path)}), encoding="utf-8")
    with pytest.raises(LookupError, match="full session UUID"):
        build_handoff_plan(isolated_env["reg"], session_query=short, to_account="default", home=home)


# --- #3 implicit selection is scoped to the current directory -------------------------------


def test_implicit_stop_source_refuses_session_from_unrelated_directory(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    (proj_a / "sub").mkdir(parents=True)
    proj_b.mkdir()
    _seed_fg(home, "default", sid, proj_a)

    for q in (None, "latest"):
        with pytest.raises(LookupError, match="explicitly"):
            build_handoff_plan(reg, session_query=q, to_account="work", stop_source=True, home=home, cwd=str(proj_b))

    # Same project (from a subdirectory) is fine
    plan = build_handoff_plan(
        reg, session_query="latest", to_account="work", stop_source=True, home=home, cwd=str(proj_a / "sub")
    )
    assert plan.session_id == sid
    assert plan.stop_source is True


def test_implicit_pick_prefers_current_directory_and_never_auto_stops_elsewhere(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    # Quota-blocked idle worker in proj-a: an explicit handoff would auto-stop it
    _seed_bg_job(home, "work", sid, proj_a, in_flight=0, blocked=True)
    explicit = build_handoff_plan(reg, session_query=sid[:8], to_account="default", home=home, cwd=str(proj_b))
    assert explicit.stop_source is True

    # Implicitly picked from another directory: resumed as a fork, never stopped
    implicit = build_handoff_plan(reg, session_query="latest", to_account="default", home=home, cwd=str(proj_b))
    assert implicit.session_id == sid
    assert implicit.stop_source is False
    assert implicit.fork is True
    assert any("another directory" in n for n in implicit.notices)

    # A live session in the current directory wins over the blocked one elsewhere
    _seed_fg(home, "default", SID2, proj_b)
    picked = resolve_session(reg, None, collect_sessions(reg, home=home), cwd=str(proj_b))
    assert picked["session_id"] == SID2


# --- #6 live switch must actually switch a live process -------------------------------------


def _live_plan(sid: str) -> LiveSwitchPlan:
    return LiveSwitchPlan(
        can_live_switch=True,
        switch_all=False,
        session_id=sid,
        short_id=sid[:8],
        source_account="default",
        source_mode="FG-LIVE · routed",
        target_account="work",
        target_email="",
        route_slot="p1-1",
        pid=None,
        cwd="",
        router_port=1,
    )


def test_execute_live_switch_fails_when_router_switched_nothing(isolated_env, monkeypatch):
    sid = isolated_env["session_id"]
    home = isolated_env["home"]
    replies: list[dict] = []
    monkeypatch.setattr("claude_hub.handoff.router_request", lambda *a, **k: replies[-1])

    replies.append({"ok": True, "switched": []})
    with pytest.raises(RuntimeError, match="did not switch"):
        execute_live_switch(_live_plan(sid), home=home)

    replies.append({"ok": True})
    with pytest.raises(RuntimeError):
        execute_live_switch(_live_plan(sid), home=home)

    replies.append({"ok": True, "switched": [{"slot": "p1-1", "pid": _dead_pid(), "to_account": "work"}]})
    with pytest.raises(RuntimeError, match="no live Claude process"):
        execute_live_switch(_live_plan(sid), home=home)

    replies.append({"ok": True, "switched": [{"slot": "p1-1", "pid": os.getpid(), "to_account": "work"}]})
    assert execute_live_switch(_live_plan(sid), home=home)["switched"][0]["pid"] == os.getpid()


def test_execute_handoff_live_path_fails_when_router_switched_nothing(isolated_env, monkeypatch):
    sid = isolated_env["session_id"]
    plan = HandoffPlan(
        session_id=sid,
        short_id=sid[:8],
        source_account="default",
        source_mode="FG-LIVE · routed",
        target_account="work",
        target_email="",
        target_wrapper="claude-work",
        cwd="",
        tasks=None,
        bg=False,
        attach=False,
        fork=False,
        stop_source=False,
        source_wrapper=None,
        in_flight=0,
        in_flight_shells=[],
        pin_task_list=False,
        command=[],
        env_overrides={},
        live_switch=True,
        route_slot="p1-1",
    )
    monkeypatch.setattr("claude_hub.handoff.router_request", lambda *a, **k: {"ok": True, "switched": []})
    with pytest.raises(RuntimeError):
        execute_handoff(plan, isolated_env["reg"], home=isolated_env["home"])


# --- #12 / #13 ------------------------------------------------------------------------------


def test_safe_permissions_strips_bypass_flags_from_respawn_flags(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    js = home / f".claude-work/jobs/{sid[:8]}/state.json"
    js.parent.mkdir(parents=True)
    js.write_text(
        json.dumps(
            {
                "sessionId": sid,
                "state": "stopped",
                "cwd": str(tmp_path),
                "respawnFlags": [
                    "--dangerously-skip-permissions",
                    "--permission-mode",
                    "bypassPermissions",
                    "--permission-mode=bypassPermissions",
                    "--model",
                    "opus",
                ],
            }
        ),
        encoding="utf-8",
    )
    plan = build_handoff_plan(
        isolated_env["reg"], session_query=sid[:8], to_account="default", safe_permissions=True, home=home
    )
    assert "--safe-permissions" in plan.command
    assert "--dangerously-skip-permissions" not in plan.command
    assert "bypassPermissions" not in plan.command
    assert "--permission-mode=bypassPermissions" not in plan.command
    assert plan.command[plan.command.index("--model") + 1] == "opus"

    unsafe = build_handoff_plan(isolated_env["reg"], session_query=sid[:8], to_account="default", home=home)
    assert "--dangerously-skip-permissions" not in unsafe.command


def test_detect_bg_session_id_never_guesses_from_arbitrary_hex():
    sid = "11111111-2222-3333-4444-555555555555"
    new = "9f8e7d6c-1111-4222-8333-444444444444"
    # Non-forked resume keeps its ID
    assert detect_bg_session_id("", expected_sid=sid, forked=False, jobs_before=set(), jobs_after=set()) == "11111111"
    # Forked: a printed UUID other than the source wins
    out = f"resumed {sid} as {new}"
    assert detect_bg_session_id(out, expected_sid=sid, forked=True, jobs_before=set(), jobs_after=set()) == new[:8]
    # Otherwise the single new jobs/<short> dir
    assert (
        detect_bg_session_id("started", expected_sid=sid, forked=True, jobs_before={"aaaa1111"}, jobs_after={"aaaa1111", "bbbb2222"})
        == "bbbb2222"
    )
    # Commit hashes / pure-digit words are not session IDs
    assert detect_bg_session_id("commit deadbeef at 20261221", expected_sid=None, forked=True, jobs_before=set(), jobs_after=set()) is None
    assert detect_bg_session_id("job 3c4d5e6f started", expected_sid=None, forked=True, jobs_before=set(), jobs_after=set()) == "3c4d5e6f"
