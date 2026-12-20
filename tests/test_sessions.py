"""Tests for cross-account session discovery, task counts, and scratchpad detection."""

from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

from claude_hub.paths import claude_tmp_dirname, sanitize_cwd, scratchpad_hash
from claude_hub.sessions import (
    _is_ignored_child,
    collect_sessions,
    command_looks_like_claude,
    cwd_relation,
    format_tasks_plain,
    process_start_times,
    task_summary,
    verify_claude_process,
)
from tests.conftest import POSIX_ONLY


def test_task_summary_and_formatting(isolated_env):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ts = task_summary(home / ".claude-shared", sid)
    assert ts == {"total": 3, "completed": 1, "in_progress": 1, "pending": 1}
    assert format_tasks_plain(ts) == "1/3 (1 wip · 1 open)"
    assert format_tasks_plain(None) == "·"


def test_collect_sessions_tracks_live_bg_and_fg_and_scratchpad(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    short = sid[:8]
    proj_cwd = tmp_path / "my-project"
    proj_cwd.mkdir()

    # Seed a live BG worker on `work` using our own live PID so pid_alive() == True
    roster = home / ".claude-work/daemon/roster.json"
    roster.parent.mkdir(parents=True, exist_ok=True)
    roster.write_text(
        json.dumps(
            {
                "proto": 1,
                "workers": {
                    short: {
                        "pid": os.getpid(),
                        "sessionId": sid,
                        "cwd": str(proj_cwd),
                        "startedAt": int(time.time() * 1000),
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    # Seed a blocked job state with 2 in-flight commands
    job_state = home / f".claude-work/jobs/{short}/state.json"
    job_state.parent.mkdir(parents=True, exist_ok=True)
    job_state.write_text(
        json.dumps(
            {
                "state": "blocked",
                "detail": "You've hit your weekly limit · resets Dec 11 at 11pm (UTC)",
                "inFlight": {"tasks": 2},
                "fan": [
                    {"kind": "shell", "label": "python train.py"},
                    {"kind": "shell", "label": "bash monitor.sh", "doneAt": 123},
                ],
                "respawnFlags": ["--model", "opus", "--effort", "xhigh"],
            }
        ),
        encoding="utf-8",
    )

    # Seed a live FG session on `default` for the same session ID
    fg_sess = home / f".claude/sessions/{os.getpid()}.json"
    fg_sess.parent.mkdir(parents=True, exist_ok=True)
    fg_sess.write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid, "cwd": str(proj_cwd), "startedAt": int(time.time() * 1000)}),
        encoding="utf-8",
    )

    # Seed 2 scratchpad files under persistent tmpdir (both layouts!)
    tmp_root = home / ".claude-shared/tmp" / claude_tmp_dirname()
    s1 = tmp_root / f"s/{scratchpad_hash(sid)}/scratchpad"
    s1.mkdir(parents=True)
    (s1 / "a.txt").write_text("hello", encoding="utf-8")
    s2 = tmp_root / f"{sanitize_cwd(str(proj_cwd))}/{sid}/scratchpad"
    s2.mkdir(parents=True)
    (s2 / "b.txt").write_text("world", encoding="utf-8")

    sessions = collect_sessions(reg)
    assert len(sessions) == 1
    rec = sessions[0]
    assert rec["session_id"] == sid
    assert rec["bg_live"] is True
    assert rec["fg_live"] is True
    assert rec["bg_accounts"] == {"work"}
    assert rec["fg_accounts"] == {"default"}
    assert rec["in_flight"] == 2
    assert rec["in_flight_shells"] == ["python train.py"]
    assert rec["tasks"]["total"] == 3
    assert rec["scratch_shared"] == 2
    assert rec["respawn_flags"] == ["--model", "opus", "--effort", "xhigh"]


def test_collect_sessions_recovers_cwd_from_pruned_linkscanpath(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    real_repo = tmp_path / "docs" / "agentic-pipeline"
    real_repo.mkdir(parents=True)

    # Job state referencing a pruned transcript path whose parent dir encodes real_repo
    sf = home / ".claude-work/jobs/abcdef12/state.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(
        json.dumps(
            {
                "state": "blocked",
                "detail": "awaiting approval",
                "linkScanPath": f"/nonexistent/projects/{sanitize_cwd(str(real_repo))}/abcdef12-0000-0000-0000-000000000000.jsonl",
            }
        ),
        encoding="utf-8",
    )

    sessions = collect_sessions(reg)
    rec = next(s for s in sessions if s["short_id"] == "abcdef12")
    assert rec["cwd"] == str(real_repo)


def _fg(home: pathlib.Path, account: str, sid: str, cwd: pathlib.Path, **extra) -> None:
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    sf = cdir / f"sessions/{os.getpid()}.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": os.getpid(), "sessionId": sid, "cwd": str(cwd), "startedAt": int(time.time() * 1000), **extra}
    sf.write_text(json.dumps(payload), encoding="utf-8")


def _job(home: pathlib.Path, account: str, short: str, state: dict) -> None:
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    sf = cdir / f"jobs/{short}/state.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps(state), encoding="utf-8")


# --- #4 PID-reuse guard -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "argv0", "argv1", "expected"),
    [
        ("/opt/homebrew/bin/claude --dangerously-skip-permissions", None, None, True),
        ("claude --resume 1234", None, None, True),
        ("C:\\Users\\a\\AppData\\Roaming\\npm\\claude.exe --bg", None, None, True),
        ('"C:\\Program Files\\Claude\\claude.exe" --resume x', None, None, True),
        ("/Users/a/.local/share/claude/versions/2.1.353 --bg", None, None, True),
        ("node /usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js", None, None, True),
        ("node /usr/local/bin/claude --resume x", None, None, True),
        ("/usr/bin/python3 -m claude_hub.router --home /Users/a", None, None, False),
        ("/bin/zsh -c source ~/.claude-work/shell-snapshots/s.sh && eval 'claude -p hi'", None, None, False),
        ("/usr/bin/python3 /tmp/mock-bin/claude-helper.py", None, None, False),
        ("/Users/a/.claude/local/node_modules/.bin/npm exec mcp-server", None, None, False),
        ("/opt/my app/claude --bg", "/opt/my app/claude", "--bg", True),
        ("", None, None, False),
    ],
)
def test_command_looks_like_claude(monkeypatch, command, argv0, argv1, expected):
    monkeypatch.delenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", raising=False)
    assert command_looks_like_claude(command, argv0=argv0, argv1=argv1) is expected


def test_command_looks_like_claude_test_escape_hatch(monkeypatch):
    cmd = "/usr/bin/python3 /tmp/x/mock-claude-fg.py"
    monkeypatch.delenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", raising=False)
    assert command_looks_like_claude(cmd) is False
    monkeypatch.setenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", "mock-claude-fg.py")
    assert command_looks_like_claude(cmd) is True


@POSIX_ONLY
def test_mismatched_proc_start_marks_session_not_live(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]

    _fg(home, "default", sid, tmp_path, procStart="Mon Jan  1 00:00:00 2001")
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["fg_live"] is False
    assert verify_claude_process(os.getpid(), "Mon Jan  1 00:00:00 2001") is False

    actual = process_start_times([os.getpid()]).get(os.getpid())
    if not actual:
        pytest.skip("ps -o lstart= unavailable")
    _fg(home, "default", sid, tmp_path, procStart=actual)
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["fg_live"] is True
    assert rec["proc_starts"][os.getpid()] == actual


# --- #5 stale / cross-account job data -------------------------------------------------------


def test_job_on_other_account_does_not_leak_status_or_in_flight_into_live_session(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]

    _fg(home, "default", sid, tmp_path)
    _job(
        home,
        "work",
        sid[:8],
        {
            "sessionId": sid,
            "state": "blocked",
            "detail": "You've hit your weekly limit",
            "inFlight": {"tasks": 3},
            "fan": [{"kind": "shell", "label": "python train.py"}],
        },
    )
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["fg_live"] is True and rec["bg_live"] is False
    assert rec["status"] != "blocked"
    assert rec["in_flight"] == 0
    assert rec["in_flight_shells"] == []
    assert rec["job_accounts"] == {"work"}
    assert rec["account"] == "default"


def test_terminal_job_in_flight_is_ignored_even_for_live_worker(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    roster = home / ".claude-work/daemon/roster.json"
    roster.parent.mkdir(parents=True, exist_ok=True)
    roster.write_text(
        json.dumps({"proto": 1, "workers": {sid[:8]: {"pid": os.getpid(), "sessionId": sid, "cwd": str(tmp_path)}}}),
        encoding="utf-8",
    )
    _job(home, "work", sid[:8], {"sessionId": sid, "state": "done", "inFlight": {"tasks": 2}})
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["bg_live"] is True
    assert rec["in_flight"] == 0


# --- #6 router merge ---------------------------------------------------------------------------


def test_stale_session_route_without_alive_slot_is_not_routed(isolated_env, tmp_path: pathlib.Path, monkeypatch):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    _fg(home, "default", sid, tmp_path)

    snap = {
        "session_routes": {sid: "work"},
        "slots": {"p999999-1": {"slot": "p999999-1", "pid": 999999, "alive": False, "session_id": sid}},
    }
    monkeypatch.setattr("claude_hub.sessions.query_router_routes", lambda *_a, **_k: snap)
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["routed"] is False
    assert rec["route_slot"] is None

    snap["slots"]["p1-live"] = {
        "slot": "p1-live",
        "pid": os.getpid(),
        "alive": True,
        "initial_account": "default",
        "active_account": "work",
        "requests": "7",
    }
    rec = next(s for s in collect_sessions(reg) if s["session_id"] == sid)
    assert rec["routed"] is True
    assert rec["route_slot"] == "p1-live"
    assert rec["routed_account"] == "work"
    assert rec["route_requests"] == 7


# --- #9 job -> session ID mapping ---------------------------------------------------------------


def test_job_session_id_prefers_state_session_id_and_linkscan_stem(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid_a = "abcdef12-3456-4789-8abc-def012345678"
    sid_b = "fedcba98-0000-4000-8000-000000000000"
    parent_uuid = "0a0a0a0a-1111-4222-8333-444444444444"

    _job(home, "work", sid_a[:8], {"sessionId": sid_a, "state": "stopped", "cwd": str(tmp_path)})
    _job(
        home,
        "backup",
        sid_b[:8],
        {
            "state": "stopped",
            "cwd": str(tmp_path),
            "linkScanPath": f"/x/projects/-tmp-proj/{parent_uuid}/{sid_b}.jsonl",
        },
    )
    by_sid = {s["session_id"]: s for s in collect_sessions(reg)}
    assert sid_a in by_sid and sid_a[:8] not in by_sid
    assert sid_b in by_sid and parent_uuid not in by_sid
    assert by_sid[sid_a]["mode"] == "BG-STOPPED"
    assert by_sid[sid_a]["account"] == "work"
    assert by_sid[sid_b]["account"] == "backup"


# --- #10 / #3 helpers --------------------------------------------------------------------------


def test_claude_internal_watcher_wrapper_is_not_a_user_shell():
    wrapper = '/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & wait $watcher -- git status'
    assert _is_ignored_child(wrapper) is True
    user = "/bin/zsh -c source ~/.claude-work/shell-snapshots/snap.sh && eval 'python train.py' && pwd -P"
    assert _is_ignored_child(user) is False


def test_cwd_relation(tmp_path: pathlib.Path):
    proj = tmp_path / "proj"
    sub = proj / "pkg"
    other = tmp_path / "other"
    sub.mkdir(parents=True)
    other.mkdir()
    link = tmp_path / "proj-link"
    try:
        link.symlink_to(proj, target_is_directory=True)
    except OSError:
        link = proj
    assert cwd_relation(str(proj), str(proj)) == 0
    assert cwd_relation(str(proj), str(link)) == 0
    assert cwd_relation(str(sub), str(proj)) == 1
    assert cwd_relation(str(proj), str(sub)) == 2
    assert cwd_relation(str(proj), str(other)) is None
    assert cwd_relation(str(proj), str(tmp_path / "proj2")) is None
    assert cwd_relation("", str(proj)) is None
    # The home directory never adopts every project below it
    assert cwd_relation(str(proj), str(tmp_path), home=tmp_path) is None
    assert cwd_relation(str(tmp_path), str(proj), home=tmp_path) is None
