"""End-to-end CLI subcommand tests (init, status, sessions, add, remove, priority, token, doctor, handoff)."""

from __future__ import annotations

import io
import json

from claude_hub.cli import main
from claude_hub.compat import is_link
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
