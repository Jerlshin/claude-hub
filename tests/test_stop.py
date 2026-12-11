"""Tests for safe cross-account session stopping (BG daemon, FG PID, in-flight guard, --force, --rm)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time

from claude_hub.cli import main
from claude_hub.stop import build_stop_plan, execute_stop


def _seed_bg(home: pathlib.Path, account: str, sid: str, pid: int, cwd: pathlib.Path, *, in_flight: int = 0):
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
                        "pid": pid,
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
                "state": "blocked",
                "detail": "5-hour limit",
                "inFlight": {"tasks": in_flight},
                "fan": [{"kind": "shell", "label": "python train.py"}] if in_flight else [],
            }
        ),
        encoding="utf-8",
    )


def test_stop_blocks_when_in_flight_commands_exist_unless_forced(isolated_env, tmp_path: pathlib.Path, capsys):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws"
    ws.mkdir()

    _seed_bg(home, "work", sid, os.getpid(), ws, in_flight=2)

    plan = build_stop_plan(reg, sid[:8], home=home)
    assert plan.blocked_by_in_flight is True
    assert len(plan.targets) == 1 and plan.targets[0].kind == "bg"

    # CLI returns 1 and refuses without --force
    assert main(["stop", sid[:8], "--dry-run"]) == 1
    out = capsys.readouterr().out
    assert "Refusing to stop" in out

    # --force clears the block
    plan_f = build_stop_plan(reg, sid[:8], force=True, home=home)
    assert plan_f.blocked_by_in_flight is False


def test_stop_executes_bg_stop_and_rm_via_profile_wrapper(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws2"
    ws.mkdir()

    # Spawn a short-lived dummy subprocess to act as a real stoppable worker PID. On Windows a venv's
    # python.exe is a redirector that runs the base interpreter as a *child* process, which would
    # (correctly) count as an in-flight command; use the base interpreter so the worker has no children.
    py = getattr(sys, "_base_executable", None) or sys.executable
    child = subprocess.Popen([py, "-c", "import time; time.sleep(30)"])
    try:
        # Replace fake claude binary behavior for `stop` so it actually terminates `child`
        log_file = tmp_path / "stop_calls.log"
        cbin = isolated_env["claude_script"]
        cbin.write_text(
            f"""#!/usr/bin/env python3
import os, signal, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a") as fh:
    fh.write(" ".join(args) + "\\n")
if args and args[0] == "stop":
    try:
        os.kill({child.pid}, signal.SIGTERM)
    except OSError:
        pass
sys.exit(0)
""",
            encoding="utf-8",
        )
        os.chmod(cbin, 0o755)

        _seed_bg(home, "work", sid, child.pid, ws, in_flight=0)
        plan = build_stop_plan(reg, sid[:8], remove_bg=True, home=home)
        outcome = execute_stop(plan, reg)
        assert outcome.status == "stopped"
        assert outcome.stopped_targets[0]["account"] == "work"
        assert outcome.stopped_targets[0]["removed"] is True

        calls = log_file.read_text(encoding="utf-8").splitlines()
        assert calls == [f"stop {sid[:8]}", f"rm {sid[:8]}"]
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_stop_gracefully_terminates_verified_foreground_process(isolated_env, tmp_path: pathlib.Path, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws3"
    ws.mkdir()

    # Spawn a dummy foreground process whose argv includes `claude` so _verify_pid_is_claude passes
    dummy_script = tmp_path / "mock-claude-fg.py"
    dummy_script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    child = subprocess.Popen([sys.executable, str(dummy_script)])
    try:
        sf = home / f".claude/sessions/{child.pid}.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(
            json.dumps({"pid": child.pid, "sessionId": sid, "cwd": str(ws), "startedAt": int(time.time() * 1000)}),
            encoding="utf-8",
        )

        assert main(["stop", sid[:8], "--json"]) == 0
        res = json.loads(capsys.readouterr().out)
        assert res["status"] == "stopped"
        assert res["stopped_targets"][0]["kind"] == "fg"
        assert res["stopped_targets"][0]["account"] == "default"
        child.wait(timeout=5)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_stop_already_stopped_session_is_clean(isolated_env, tmp_path: pathlib.Path, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws4"
    ws.mkdir()
    pdir = home / ".claude-shared/projects/-tmp-ws4"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(ws)}) + "\n", encoding="utf-8")

    assert main(["stop", sid[:8], "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "already_stopped"


def test_stop_respects_account_filter_when_running_on_two_accounts(isolated_env, tmp_path: pathlib.Path):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws5"
    ws.mkdir()

    _seed_bg(home, "work", sid, os.getpid(), ws, in_flight=0)
    sf = home / f".claude/sessions/{os.getpid()}.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps({"pid": os.getpid(), "sessionId": sid, "cwd": str(ws), "startedAt": int(time.time() * 1000)}))

    plan_all = build_stop_plan(reg, sid[:8], home=home)
    assert {t.account for t in plan_all.targets} == {"work", "default"}

    plan_one = build_stop_plan(reg, sid[:8], account_filter="work", home=home)
    assert [t.account for t in plan_one.targets] == ["work"]
