"""Tests for live/cached usage checks, progress bars, recommendation engine, and help CLI."""

from __future__ import annotations

import http.server
import json
import threading
import time

import pytest

from claude_hub.auth import save_account_token
from claude_hub.cli import main
from claude_hub.ui import Theme, strip_ansi
from claude_hub.usage import (
    AccountUsage,
    collect_local_usage_summary,
    fetch_all_usage,
    format_countdown,
    get_cached_usage,
    recommend_account,
)


@pytest.fixture()
def mock_anthropic_server():
    """Spin up a local HTTP server simulating Anthropic's /v1/messages & /api/oauth/usage."""
    now = int(time.time())

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/api/oauth/usage":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                body = {
                    "five_hour": {"utilization": 22.0, "resets_at": "2026-12-08T22:00:00+00:00"},
                    "seven_day": {"utilization": 41.0, "resets_at": "2026-12-12T00:00:00+00:00"},
                    "extra_usage": {"is_enabled": False},
                }
                self.wfile.write(json.dumps(body).encode("utf-8"))
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):  # noqa: N802
            auth = self.headers.get("Authorization", "")
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)

            if "revoked" in auth:
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "OAuth access token has been revoked."}}).encode()
                )
                return

            if "limited" in auth:
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("anthropic-ratelimit-unified-status", "rejected")
                self.send_header("anthropic-ratelimit-unified-representative-claim", "five_hour")
                self.send_header("anthropic-ratelimit-unified-5h-status", "rejected")
                self.send_header("anthropic-ratelimit-unified-5h-utilization", "1.04")
                self.send_header("anthropic-ratelimit-unified-5h-reset", str(now + 3600))
                self.send_header("anthropic-ratelimit-unified-7d-status", "allowed")
                self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.35")
                self.send_header("anthropic-ratelimit-unified-7d-reset", str(now + 86400 * 3))
                self.end_headers()
                self.wfile.write(b'{"type":"error","error":{"type":"rate_limit_error","message":"Rate limited"}}')
                return

            # Healthy account — work has lower utilization than default
            util_5h = "0.12" if "work" in auth else "0.65"
            util_7d = "0.28" if "work" in auth else "0.52"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("anthropic-ratelimit-unified-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-representative-claim", "five_hour")
            self.send_header("anthropic-ratelimit-unified-5h-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-5h-utilization", util_5h)
            self.send_header("anthropic-ratelimit-unified-5h-reset", str(now + 7200))
            self.send_header("anthropic-ratelimit-unified-7d-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-7d-utilization", util_7d)
            self.send_header("anthropic-ratelimit-unified-7d-reset", str(now + 86400 * 4))
            self.end_headers()
            self.wfile.write(b'{"id":"msg_test","content":[{"type":"text","text":"hi"}]}')

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_usage_fetch_concurrent_and_recommendation(isolated_env, mock_anthropic_server, monkeypatch):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    monkeypatch.setenv("CLAUDE_HUB_API_BASE", mock_anthropic_server)

    usage_map, elapsed = fetch_all_usage(reg["accounts"], home=home, api_base=mock_anthropic_server)
    assert elapsed >= 0.0
    assert usage_map["default"].status == "OK"
    assert usage_map["default"].five_hour_pct == 65.0
    assert usage_map["work"].status == "OK"
    assert usage_map["work"].five_hour_pct == 12.0
    assert usage_map["backup"].status == "LIMITED"
    assert usage_map["backup"].five_hour_pct == 100.0  # clamped from 104%

    # Recommendation must pick `work` (peak 28%) over `default` (peak 65%)
    best_acc, best_u, soonest = recommend_account(reg["accounts"], usage_map)
    assert best_acc["name"] == "work"
    assert best_u.five_hour_pct == 12.0
    assert soonest is None

    # Cache hit works and invalidates automatically on token rotation
    cached = get_cached_usage("work", home / ".claude-work", home=home)
    assert cached is not None and cached.cached is True
    save_account_token(reg, "work", "sk-ant-oat01-test-work-rotated-" + "R" * 75, home=home)
    assert get_cached_usage("work", home / ".claude-work", home=home) is None


def test_recommend_account_all_limited_returns_soonest_reset():
    now = time.time()
    accs = [{"name": "a", "priority": 1}, {"name": "b", "priority": 2}]
    umap = {
        "a": AccountUsage(account="a", status="LIMITED", five_hour_reset=now + 7200, representative_claim="five_hour"),
        "b": AccountUsage(account="b", status="LIMITED", five_hour_reset=now + 1800, representative_claim="five_hour"),
    }
    best, _, soonest = recommend_account(accs, umap)
    assert best is None
    assert soonest is not None
    assert soonest[0] == ["b"]


def test_cli_usage_pretty_json_local_and_help(isolated_env, mock_anthropic_server, monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_HUB_API_BASE", mock_anthropic_server)

    # Pretty usage table
    assert main(["usage"]) == 0
    out = capsys.readouterr().out
    assert "Claude Code Usage & Quotas" in out
    assert "★ Recommended:" in out
    assert "work" in out
    assert "12%" in out
    assert "100%" in out

    # JSON usage
    assert main(["usage", "--cached", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["recommended"] == "work"
    assert len(payload["accounts"]) == 3

    # Local-only telemetry (zero network)
    assert main(["usage", "--local"]) == 0
    loc_out = capsys.readouterr().out
    assert "Claude Code Local Activity" in loc_out
    assert "1/3 completed" in loc_out

    # Rich grouped help on no-args, -h, `help`, and `help usage`
    assert main([]) == 0
    h1 = capsys.readouterr().out
    assert "DAILY WORKFLOW" in h1 and "claude-usage" in h1 and "EXAMPLES" in h1

    assert main(["help", "usage"]) == 0
    h2 = capsys.readouterr().out
    assert "--zero-cost" in h2

    assert main(["help", "unknown-cmd"]) == 1
    _ = capsys.readouterr()


def test_progress_bar_and_countdown_formatting():
    t = Theme(color=True)
    b_low = strip_ansi(t.progress_bar(11.0))
    b_high = strip_ansi(t.progress_bar(100.0, rejected=True))
    assert b_low == "█░░░░░░░░░  11%"
    assert b_high == "██████████ 100%"
    assert strip_ansi(t.progress_bar(None)) == "·"

    now = 1796760000.0
    assert format_countdown(now - 5, now=now) == "resetting now"
    assert "in 1h 30m" in format_countdown(now + 5400, now=now)
    assert "2d" in format_countdown(now + 86400 * 2 + 3600, now=now)


def test_local_usage_summary(isolated_env):
    summary = collect_local_usage_summary(isolated_env["reg"])
    assert summary["tasks_total"] == 3
    assert summary["tasks_done"] == 1
    assert summary["tasks_wip"] == 1
