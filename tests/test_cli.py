"""End-to-end CLI subcommand tests (init, status, sessions, add, remove, priority, token, doctor, handoff)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys

import pytest

from claude_hub.cli import main
from claude_hub.compat import IS_WINDOWS, is_link
from tests.conftest import wrapper


def test_cli_status_and_sessions_json_and_pretty(isolated_env, capsys):
    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code Accounts" in out
    assert "alice@example.com" in out

    assert main(["status", "--probe", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    by_name = {a["name"]: a for a in data["accounts"]}
    assert by_name["default"]["status"] == "OK"
    assert by_name["work"]["status"] == "OK"
    assert by_name["backup"]["status"] == "LIMITED"

    assert main(["sessions", "--json"]) == 0
    sess = json.loads(capsys.readouterr().out)
    assert isinstance(sess, list)


def test_cli_add_priority_token_remove_lifecycle(isolated_env, monkeypatch, capsys):
    home = isolated_env["home"]

    assert main(["add", "team2", "team2@example.com", "--priority", "10"]) == 0
    assert is_link(home / ".claude-team2/tasks")
    assert wrapper(isolated_env["bin_dir"], "claude-team2").is_file()

    # Save valid unique token via stdin
    tok = "sk-ant-oat01-test-team2-" + "Z" * 84
    monkeypatch.setattr("sys.stdin", io.StringIO(tok + "\n"))
    assert main(["token", "team2", "--from-stdin"]) == 0
    assert (home / ".claude-team2/oauth_token").read_text().strip() == tok

    # Duplicate token paste into another account must be rejected
    monkeypatch.setattr("sys.stdin", io.StringIO(tok + "\n"))
    assert main(["token", "work", "--from-stdin"]) == 1
    assert "already stored" in capsys.readouterr().err

    # Priority update
    assert main(["priority", "team2", "2"]) == 0
    _ = capsys.readouterr()

    # Doctor passes cleanly
    assert main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["failures"] == 0

    # Remove account (keeping dir by default)
    assert main(["remove", "team2"]) == 0
    assert (home / ".claude-team2").is_dir()
    assert not wrapper(isolated_env["bin_dir"], "claude-team2").exists()


def test_cli_init_on_fresh_home(tmp_path, fake_claude_bin, monkeypatch, capsys):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / ".claude").mkdir()
    (fresh / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "bob@example.com"}}))
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(fresh))
    monkeypatch.setenv("CLAUDE_HUB_BIN_DIR", str(fresh / ".local/bin"))
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_BIN", str(fake_claude_bin))
    monkeypatch.setenv("NO_COLOR", "1")

    assert main(["init", "--install-shell", "--shell", "zsh", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["sync"]["accounts_synced"] == 1
    assert any(".zshrc" in p for p in res["rc_updated"])


def test_cli_handoff_dry_run_json(isolated_env, tmp_path, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "proj"
    ws.mkdir()
    # Create a transcript in shared projects so handoff can resolve it
    pdir = home / ".claude-shared/projects/-tmp-proj"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(ws)}) + "\n", encoding="utf-8")

    assert main(["handoff", sid[:8], "--to", "work", "--dry-run", "--json", "--", "--model", "opus"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["target_account"] == "work"
    assert plan["pin_task_list"] is True
    assert "--model" in plan["command"] and "opus" in plan["command"]


# --- Regression tests for the v0.4.0 cli.py review fixes ---------------------------------------


def _seed_transcript(home, sid, cwd):
    pdir = home / ".claude-shared/projects/-tmp-proj"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / f"{sid}.jsonl").write_text(json.dumps({"cwd": str(cwd)}) + "\n", encoding="utf-8")


def _registry(home):
    return json.loads((home / ".claude-shared/accounts.json").read_text(encoding="utf-8"))


def test_add_refuses_shared_home_and_foreign_profile_dirs(isolated_env, capsys):
    """#1: `add --config-dir` must never adopt (and then self-link) the shared dir or another profile."""
    home = isolated_env["home"]
    shared = home / ".claude-shared"
    before = sorted(p.name for p in shared.iterdir())
    for target in (shared, shared / "sub", home, home / ".claude-work", isolated_env["bin_dir"]):
        assert main(["add", "evil", "--config-dir", str(target)]) == 1
        assert "Refusing to use" in capsys.readouterr().err
    assert "evil" not in {a["name"] for a in _registry(home)["accounts"]}
    assert sorted(p.name for p in shared.iterdir()) == before
    assert not is_link(shared / "projects")
    assert (home / ".claude-work/tasks").exists()


def test_add_stores_relative_config_dir_as_absolute(isolated_env, tmp_path, monkeypatch, capsys):
    """#4: a relative --config-dir is resolved once, never stored relative to some later cwd."""
    monkeypatch.chdir(tmp_path)
    assert main(["add", "rel", "--config-dir", "prof-rel"]) == 0
    _ = capsys.readouterr()
    acc = next(a for a in _registry(isolated_env["home"])["accounts"] if a["name"] == "rel")
    assert acc["config_dir"] == str((tmp_path / "prof-rel").resolve())
    # ... and removing it with --delete-dir is allowed (the guard sees the same absolute path)
    assert main(["remove", "rel", "--delete-dir"]) == 0
    assert not (tmp_path / "prof-rel").exists()


def test_top_level_help_before_command_shows_help_and_never_runs_it(isolated_env, capsys):
    """#2: `claude-hub -h remove work` prints remove's help instead of removing the account."""
    assert main(["-h", "remove", "work"]) == 0
    out = capsys.readouterr().out
    assert "usage:" in out and "remove" in out
    assert "work" in {a["name"] for a in _registry(isolated_env["home"])["accounts"]}

    assert main(["--color", "never", "--help", "stop"]) == 0
    assert "usage:" in capsys.readouterr().out
    assert main(["--help"]) == 0
    assert "claude-pool" in capsys.readouterr().out
    assert main(["-h", "launch"]) == 0
    assert "launch" in capsys.readouterr().out
    assert main(["-h", "no-such-cmd"]) == 1


def test_global_color_option_before_launch(isolated_env, capsys):
    """#20: global options may precede `launch` (it bypasses argparse)."""
    assert main(["--color", "never", "launch", "--help"]) == 0
    assert "launch" in capsys.readouterr().out
    assert main(["--color=never", "launch"]) == 2  # no account given: launch's own usage error


def test_typo_of_our_flag_is_rejected_not_passed_through(isolated_env, capsys):
    """#3: `--dryrun` must not be forwarded to Claude while the real action runs."""
    with pytest.raises(SystemExit) as exc:
        main(["switch", "latest", "--to", "work", "--dryrun"])
    assert exc.value.code == 2
    assert "did you mean '--dry-run'" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main(["handoff", "latest", "--to", "work", "--stop-souce"])
    assert exc.value.code == 2
    assert "--stop-source" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main(["pool", "--treshold", "80", "--dry-run"])
    assert exc.value.code == 2
    assert "--threshold" in capsys.readouterr().err


def test_live_switch_rejects_claude_flags_without_fallback_handoff(isolated_env, capsys):
    """#3: a live switch cannot apply Claude flags, so they are an error unless --fallback-handoff."""
    with pytest.raises(SystemExit) as exc:
        main(["switch", "latest", "--to", "work", "--model", "opus"])
    assert exc.value.code == 2
    assert "--fallback-handoff" in capsys.readouterr().err


def test_handoff_claude_flag_value_is_not_taken_as_session(isolated_env, tmp_path, monkeypatch, capsys):
    """#3: in `handoff --to work --model opus`, 'opus' belongs to --model, not the session positional."""
    home, sid = isolated_env["home"], isolated_env["session_id"]
    ws = tmp_path / "proj"
    ws.mkdir()
    _seed_transcript(home, sid, ws)
    monkeypatch.chdir(ws)

    assert main(["handoff", "--to", "work", "--model", "opus", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["session_id"] == sid
    cmd = plan["command"]
    assert cmd[cmd.index("--model") + 1] == "opus"

    # An explicit ID after an unknown option is ambiguous: ask for `--` instead of guessing
    with pytest.raises(SystemExit) as exc:
        main(["handoff", "--model", "opus", sid[:8], "--to", "work", "--dry-run"])
    assert exc.value.code == 2
    assert "looks like the value of --model" in capsys.readouterr().err


def test_pool_bare_resume_opens_claude_picker(isolated_env, capsys):
    """#3: `claude-pool --resume` with no ID passes a bare --resume through to Claude's picker."""
    assert main(["pool", "--resume", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert "--resume" in plan["command"]
    assert not any("claude-hub-resume-picker" in str(part) for part in plan["command"])


def test_init_json_is_pure_json_on_rerun_and_force(tmp_path, fake_claude_bin, monkeypatch, capsys):
    """#9/#15: notices go into the JSON, never as stray lines before it; --force backs up the registry."""
    fresh = tmp_path / "fresh"
    (fresh / ".claude").mkdir(parents=True)
    (fresh / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "bob@example.com"}}))
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(fresh))
    monkeypatch.setenv("CLAUDE_HUB_BIN_DIR", str(fresh / ".local/bin"))
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_BIN", str(fake_claude_bin))
    monkeypatch.setenv("NO_COLOR", "1")

    assert main(["init", "--json"]) == 0
    json.loads(capsys.readouterr().out)
    if not IS_WINDOWS:
        assert (fresh / ".claude-shared").stat().st_mode & 0o077 == 0  # #14: shared state is owner-only

    reg = _registry(fresh)
    reg["accounts"][0]["priority"] = 7
    (fresh / ".claude-shared/accounts.json").write_text(json.dumps(reg), encoding="utf-8")

    assert main(["init", "--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert any("already exists" in n for n in second["notices"])

    assert main(["init", "--force", "--json"]) == 0
    third = json.loads(capsys.readouterr().out)
    assert any("Backed up" in n for n in third["notices"])
    assert list((fresh / ".claude-shared").glob("accounts.json.bak-*"))
    assert _registry(fresh)["accounts"][0]["priority"] == 7


def test_switch_without_to_is_settings_only(isolated_env, tmp_path, capsys):
    """#10: --all/--threshold without --to never auto-picks a target or falls back to a handoff."""
    home, sid = isolated_env["home"], isolated_env["session_id"]
    _seed_transcript(home, sid, tmp_path)

    assert main(["switch", "--all", "--threshold", "90", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["settings_only"] is True
    assert plan["switch_threshold"] == 90
    assert plan["target_account"] == ""

    # Not live-routed (router offline): report it and exit 1 instead of handing the session off
    assert main(["switch", sid[:8], "--threshold", "90", "--fallback-handoff", "--json"]) == 1
    plan = json.loads(capsys.readouterr().out)
    assert plan["settings_only"] is True and plan["can_live_switch"] is False
    assert any("nothing was handed off" in n for n in plan["notices"])


def test_stop_json_is_always_a_list_with_per_query_errors(isolated_env, capsys):
    """#11: one bad ID must not abort the others, and --json always yields a list."""
    assert main(["stop", "nothex1", "deadbeefcafe", "--json"]) == 1
    res = json.loads(capsys.readouterr().out)
    assert isinstance(res, list) and len(res) == 2
    assert [r["query"] for r in res] == ["nothex1", "deadbeefcafe"]
    assert all(r["status"] == "error" and r["error"] for r in res)


def test_doctor_before_init_reports_instead_of_crashing(tmp_path, fake_claude_bin, monkeypatch, capsys):
    """#16: doctor on an uninitialized home explains what to do."""
    monkeypatch.setenv("CLAUDE_HUB_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_HUB_BIN_DIR", str(tmp_path / "bin"))
    monkeypatch.setenv("CLAUDE_HUB_CLAUDE_BIN", str(fake_claude_bin))
    monkeypatch.setenv("NO_COLOR", "1")
    assert main(["doctor", "--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["failures"] >= 1
    assert "init" in json.dumps(doc)


@pytest.mark.skipif(IS_WINDOWS, reason="EPIPE semantics differ on Windows pipes")
@pytest.mark.parametrize("argv", [["help"], ["stop", "-h"], ["-h", "pool"]])
def test_closed_stdout_pipe_exits_quietly(tmp_path, argv):
    """#19: `claude-hub ... | head` with an already-closed reader must not print a BrokenPipe traceback."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CLAUDE_", "ANTHROPIC_"))
    }
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        CLAUDE_HUB_HOME=str(tmp_path),
        CLAUDE_HUB_BIN_DIR=str(tmp_path / "bin"),
        CLAUDE_HUB_ROUTER_PORT="0",
        NO_COLOR="1",
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "claude_hub", *argv],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=str(tmp_path),
    )
    proc.stdout.close()  # the reader goes away before the child writes anything
    err = proc.stderr.read().decode("utf-8", "replace")
    proc.stderr.close()
    rc = proc.wait(timeout=60)
    assert "BrokenPipeError" not in err and "Exception ignored" not in err, err
    assert rc == 0
