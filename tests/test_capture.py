import io
import json
import time

import pytest

from claude_hub.cli import main
from claude_hub.monitor import history


def test_turns_and_usage(isolated_env, monkeypatch, capsys):
    h = isolated_env["home"]
    sid = isolated_env["session_id"]
    monkeypatch.setenv("CLAUDE_ACCOUNT_PROFILE", "work")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(h / ".claude-work"))
    path = h / ".claude-work/projects/sample" / (sid + ".jsonl")
    path.parent.mkdir()
    secret = "excluded_private_body"
    common = dict(session_id=sid, cwd=str(h), transcript_path=str(path), prompt=secret)

    def send(command, **data):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(dict(**common, **data))))
        assert main([command]) == 0
        capsys.readouterr()

    def append(key, out):
        with path.open("a") as f:
            msg = dict(
                id=key,
                model="claude-sonnet-4-6",
                content=secret,
                usage=dict(
                    input_tokens=7,
                    output_tokens=out,
                    cache_creation_input_tokens=0,
                    cache_read_input_tokens=30,
                ),
            )
            f.write(json.dumps(dict(type="assistant", sessionId=sid, message=msg)) + "\n")

    append("old", 99)
    send("observe", hook_event_name="UserPromptSubmit")
    append("first", 1)
    send(
        "statusline",
        rate_limits={
            "five_hour": {"used_percentage": 0},
            "seven_day_fable": {"used_percentage": 100, "resets_at": time.time() + 1000},
        },
    )
    append("first", 6)
    send("observe", hook_event_name="Stop")
    for period in ("daily", "weekly", "monthly", "yearly"):
        (row,) = history(h, period, "account")["rows"]
        assert row["responses"] == 1 and row["output"] == 6 and row["input"] == 7
        assert row["creation"] == 0 and row["reads"] == 30
        assert row["estimate_usd"] == pytest.approx(120 / 1e6)
    send(
        "observe",
        hook_event_name="StopFailure",
        error="server_error",
        error_details="529 " + secret,
    )
    assert main(["overview", "--model", "fable", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["sessions"][0]["error"] == "overload"
    assert info["sessions"][0]["action"].endswith(sid)
    assert info["sessions"][0]["profile"] == "work"
    assert not next(r for r in info["capacity"]["accounts"] if r["account"] == "work")["eligible"]
    assert secret.encode() not in (h / ".claude-shared/local/activity.sqlite3").read_bytes()
    assert main([]) == 0
    assert "overload" in capsys.readouterr().out


def test_hook_install_preserves_other_commands(isolated_env):
    file = isolated_env["home"] / ".claude-work/settings.json"
    original = json.loads(file.read_text())
    original["hooks"] = {"Stop": [{"hooks": [{"type": "command", "command": "echo custom"}]}]}
    file.write_text(json.dumps(original))
    assert main(["observe", "--install"]) == main(["observe", "--install"]) == 0
    assert len(json.loads(file.read_text())["hooks"]["Stop"]) == 2
    assert main(["observe", "--uninstall"]) == 0
    assert json.loads(file.read_text()) == original
