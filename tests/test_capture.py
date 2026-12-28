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


def test_late_hooks_do_not_poison_other_credentials(isolated_env, monkeypatch):
    from claude_hub.admission import decide
    from claude_hub.auth import token_fingerprint
    from claude_hub.capture import capture
    from claude_hub.monitor import snapshot

    h = isolated_env["home"]
    reg = isolated_env["reg"]
    work = next(a for a in reg["accounts"] if a["name"] == "work")
    path = h / ".claude-work"
    monkeypatch.setenv("CLAUDE_ACCOUNT_PROFILE", "work")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(path))
    monkeypatch.setenv("CLAUDE_HUB_AUTH_SOURCE", "setup")
    monkeypatch.setenv("CLAUDE_HUB_SETUP_FP", token_fingerprint(path))
    failure = dict(
        session_id=isolated_env["session_id"],
        hook_event_name="StopFailure",
        error="authentication_failed",
        error_details="revoked",
    )
    capture(failure)
    assert not decide([work], h)["selected"]
    (path / "oauth_token").write_text("replacement")
    capture(failure)
    capture(dict(failure, rate_limits={"five_hour": {"used_percentage": 100}}), status=True)
    assert decide([work], h)["selected"] == "work"
    monkeypatch.setenv("CLAUDE_HUB_SETUP_FP", token_fingerprint(path))
    capture(failure)
    assert not decide([work], h)["selected"]
    (path / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"refreshToken": "mock"}}))
    monkeypatch.setenv("CLAUDE_HUB_AUTH_SOURCE", "login")
    capture(failure)
    assert snapshot(h, reg, "")["sessions"][0]["action"].endswith("--login auth login")
    monkeypatch.setenv("CLAUDE_AUTH_MODE", "login")
    assert not decide([work], h)["selected"]
    capture(dict(failure, hook_event_name="Stop"))
    assert decide([work], h)["selected"] == "work"
    monkeypatch.delenv("CLAUDE_AUTH_MODE")
    assert not decide([work], h)["selected"]


def test_statusline_reset_is_not_a_measured_zero(isolated_env):
    from claude_hub.statusline import render_statusline

    limits = {
        "five_hour": {"used_percentage": 100, "resets_at": 90},
        "seven_day": {"used_percentage": 0, "resets_at": 110},
    }
    line = render_statusline(
        {"rate_limits": limits},
        home=isolated_env["home"],
        env={"CLAUDE_ACCOUNT_PROFILE": "work"},
        color=False,
        now=100,
    )
    assert "5h reset" in line and "5h 0%" not in line and "7d 0%" in line
