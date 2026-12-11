"""Tests for cross-account session discovery, task counts, and scratchpad detection."""

from __future__ import annotations

import json
import os
import pathlib
import time

from claude_hub.paths import claude_tmp_dirname, sanitize_cwd, scratchpad_hash
from claude_hub.sessions import collect_sessions, format_tasks_plain, task_summary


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
