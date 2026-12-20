"""Tests for safe cross-account session stopping (BG daemon, FG PID, in-flight guard, --force, --rm)."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time

import pytest

from claude_hub.cli import main
from claude_hub.stop import build_stop_plan, execute_stop
from tests.conftest import BASE_PYTHON, POSIX_ONLY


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

    # Spawn a short-lived dummy subprocess to act as a real stoppable worker PID (see BASE_PYTHON)
    child = subprocess.Popen([BASE_PYTHON, "-c", "import time; time.sleep(30)"])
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


def test_stop_gracefully_terminates_verified_foreground_process(
    isolated_env, tmp_path: pathlib.Path, capsys, monkeypatch
):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws3"
    ws.mkdir()

    # A python stand-in is not Claude Code: allow its script name through the test-only escape hatch
    monkeypatch.setenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", "mock-claude-fg.py")
    dummy_script = tmp_path / "mock-claude-fg.py"
    dummy_script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    child = subprocess.Popen([BASE_PYTHON, str(dummy_script)])
    try:
        sf = home / f".claude/sessions/{child.pid}.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(
            json.dumps({"pid": child.pid, "sessionId": sid, "cwd": str(ws), "startedAt": int(time.time() * 1000)}),
            encoding="utf-8",
        )

        assert main(["stop", sid[:8], "--json"]) == 0
        res = json.loads(capsys.readouterr().out)[0]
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
    res = json.loads(capsys.readouterr().out)[0]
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


def _write_fg_session(home: pathlib.Path, account: str, pid: int, sid: str, cwd: pathlib.Path, **extra) -> None:
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    sf = cdir / f"sessions/{pid}.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    payload = {"pid": pid, "sessionId": sid, "cwd": str(cwd), "startedAt": int(time.time() * 1000), **extra}
    sf.write_text(json.dumps(payload), encoding="utf-8")


def _write_job(home: pathlib.Path, account: str, sid: str, state: dict) -> None:
    cdir = home / (".claude" if account == "default" else f".claude-{account}")
    js = cdir / f"jobs/{sid[:8]}/state.json"
    js.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps({"sessionId": sid, **state}), encoding="utf-8")


@pytest.mark.parametrize("query", ["", "   ", "latest", "LATEST", None])
def test_stop_never_resolves_implicit_or_blank_ids(isolated_env, tmp_path: pathlib.Path, query):
    """Regression (#1): `claude-stop ""` / `claude-stop latest` must not pick (and stop) some session."""
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws-blank"
    ws.mkdir()
    _write_fg_session(home, "default", os.getpid(), sid, ws)

    with pytest.raises(ValueError):
        build_stop_plan(isolated_env["reg"], query, home=home)


def test_stop_rejects_too_short_prefix_and_cli_reports_it(isolated_env, tmp_path: pathlib.Path, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws-short"
    ws.mkdir()
    _write_fg_session(home, "default", os.getpid(), sid, ws)

    with pytest.raises(LookupError, match="too short"):
        build_stop_plan(isolated_env["reg"], sid[:4], home=home)

    assert main(["stop", "", "--dry-run", "--json"]) == 1
    res = json.loads(capsys.readouterr().out)
    assert res[0]["status"] == "error"


def test_stale_done_job_does_not_block_stopping_live_foreground_session(isolated_env, tmp_path: pathlib.Path):
    """Regression (#5): inFlight left behind in a finished job must not block stopping the live process."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws-stale"
    ws.mkdir()

    _write_fg_session(home, "default", os.getpid(), sid, ws)
    _write_job(
        home,
        "work",
        sid,
        {
            "state": "done",
            "detail": "finished",
            "inFlight": {"tasks": 2},
            "fan": [{"kind": "shell", "label": "python train.py"}],
            "cwd": str(ws),
        },
    )

    plan = build_stop_plan(reg, sid[:8], home=home)
    assert plan.blocked_by_in_flight is False
    assert plan.in_flight == 0
    assert [(t.account, t.kind) for t in plan.targets] == [("default", "fg")]

    # With --rm the stopped job on the *other* account is cleaned up too
    plan_rm = build_stop_plan(reg, sid[:8], remove_bg=True, home=home)
    assert {(t.account, t.kind) for t in plan_rm.targets} == {("default", "fg"), ("work", "bg-stopped")}


def test_stop_rm_failure_is_reported(isolated_env, tmp_path: pathlib.Path):
    """Regression (#8): a failing `claude rm` must not be reported as removed."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws-rm"
    ws.mkdir()

    cbin = isolated_env["claude_script"]
    cbin.write_text(
        "#!/usr/bin/env python3\nimport sys\nprint('no such job', file=sys.stderr)\nsys.exit(3)\n",
        encoding="utf-8",
    )
    os.chmod(cbin, 0o755)
    _write_job(home, "work", sid, {"state": "stopped", "detail": "stopped", "cwd": str(ws)})

    plan = build_stop_plan(reg, sid[:8], remove_bg=True, home=home)
    assert [(t.account, t.kind) for t in plan.targets] == [("work", "bg-stopped")]
    outcome = execute_stop(plan, reg)
    assert outcome.status == "failed"
    assert outcome.stopped_targets == []
    assert any("rm failed" in e and "no such job" in e for e in outcome.errors)


@POSIX_ONLY
def test_stop_skips_recycled_pid_with_mismatched_proc_start(isolated_env, tmp_path: pathlib.Path, monkeypatch):
    """Regression (#4): a PID whose start time differs from procStart is a different process."""
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "ws-reuse"
    ws.mkdir()
    monkeypatch.setenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", "mock-claude-fg.py")

    script = tmp_path / "mock-claude-fg.py"
    script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
    child = subprocess.Popen([BASE_PYTHON, str(script)])
    try:
        _write_fg_session(home, "default", child.pid, sid, ws, procStart="Mon Jan  1 00:00:00 2001")
        plan = build_stop_plan(isolated_env["reg"], sid[:8], home=home)
        assert plan.targets == []
        outcome = execute_stop(plan, isolated_env["reg"])
        assert outcome.status == "already_stopped"
        time.sleep(0.2)
        assert child.poll() is None  # never signaled
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_verify_pid_is_claude_rejects_non_claude_processes(monkeypatch):
    from claude_hub.stop import _verify_pid_is_claude

    monkeypatch.delenv("CLAUDE_HUB_TEST_CLAUDE_NAMES", raising=False)
    # The pytest process (python ... pytest) is not Claude Code, even though paths may contain "claude"
    assert _verify_pid_is_claude(os.getpid()) is False
