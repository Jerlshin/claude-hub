"""Tests for live/cached usage checks, progress bars, recommendation engine, and help CLI."""

from __future__ import annotations

import http.server
import json
import socketserver
import threading
import time

import pytest

from claude_hub.auth import save_account_token
from claude_hub.cli import main
from claude_hub.ui import Theme, display_width, render_scale_ruler, strip_ansi
from claude_hub.usage import (
    AccountUsage,
    collect_local_usage_summary,
    compute_fleet_summary,
    fetch_all_usage,
    format_countdown,
    get_cached_usage,
    load_usage_history,
    recommend_account,
    record_usage_history,
    usage_trend_points,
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

    class FastHTTPServer(http.server.ThreadingHTTPServer):
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = int(port)

    srv = FastHTTPServer(("127.0.0.1", 0), Handler)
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
    assert "POOL, SWITCH & QUOTAS" in h1 and "claude-usage" in h1 and "EXAMPLES" in h1
    for stale in ("0ms", "Keychain login", "ZERO"):
        assert stale not in h1
    from claude_hub.cli import render_help_overview

    plain = render_help_overview(Theme(color=False))
    too_wide = [ln for ln in plain.splitlines() if len(ln) > 100]
    assert not too_wide, too_wide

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


def test_fleet_capacity_summary_graph_primitives_and_history(isolated_env, mock_anthropic_server, monkeypatch, capsys):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    monkeypatch.setenv("CLAUDE_HUB_API_BASE", mock_anthropic_server)

    # 1. Precision meter_bar, stacked_bar, sparkline, and scale ruler widths
    t = Theme(color=True)
    m0 = strip_ansi(t.meter_bar(0.0, width=20))
    m50 = strip_ansi(t.meter_bar(50.0, width=20))
    m100 = strip_ansi(t.meter_bar(100.0, width=20, rejected=True))
    assert display_width(m0) == 22 and m0 == "│" + "·" * 20 + "│"
    assert display_width(m50) == 22 and m50.count("█") == 10
    assert display_width(m100) == 22 and m100 == "│" + "█" * 20 + "│"
    assert display_width(render_scale_ruler(32, framed=True)) == 34
    assert "25%" in render_scale_ruler(32) and "75%" in render_scale_ruler(32)

    stk = strip_ansi(t.stacked_bar([("a", 80.0, "green"), ("b", 40.0, "cyan")], total=200.0, width=20))
    assert display_width(stk) == 22 and stk.count("█") == 12

    sp = strip_ansi(t.sparkline([0.0, 25.0, 50.0, 75.0, 100.0]))
    assert len(sp) == 5 and sp[0] == "▁" and sp[-1] == "█"

    # 2. Fleet capacity math across mixed OK / LIMITED / REVOKED accounts
    now = time.time()
    accs = [{"name": "a"}, {"name": "b"}, {"name": "c"}, {"name": "d"}]
    umap = {
        "a": AccountUsage(account="a", status="OK", five_hour_pct=10.0, seven_day_pct=20.0, checked_at=now),
        "b": AccountUsage(account="b", status="OK", five_hour_pct=80.0, seven_day_pct=40.0, checked_at=now),
        "c": AccountUsage(account="c", status="LIMITED", five_hour_pct=0.0, seven_day_pct=100.0, checked_at=now),
        "d": AccountUsage(account="d", status="REVOKED", checked_at=now),
    }
    fleet = compute_fleet_summary(accs, umap)
    assert fleet["authenticated_accounts"] == 3
    assert fleet["ready_accounts"] == 2
    assert fleet["limited_accounts"] == 1
    assert fleet["needs_auth_accounts"] == 1
    # Effective free: a=min(90,80)=80, b=min(20,60)=20, c=0 -> 100/300 = 1.00 seats free (33.3%)
    assert fleet["effective_seats_free"] == 1.0
    assert fleet["total_seats"] == 3.0
    assert fleet["headroom_breakdown"][0]["account"] == "a"

    # 3. Rolling usage history recording & burn-rate trend calculation
    record_usage_history(
        [AccountUsage(account="a", status="OK", five_hour_pct=10.0, seven_day_pct=20.0, checked_at=now - 1800)],
        home=home,
    )
    record_usage_history(
        [AccountUsage(account="a", status="OK", five_hour_pct=20.0, seven_day_pct=22.0, checked_at=now)],
        home=home,
    )
    hist = load_usage_history(home)
    vals, rate = usage_trend_points(hist, "a", window="5h")
    assert vals == [10.0, 20.0]
    assert rate == "+20%/h"

    # 4. CLI unified dashboard, --compact, and --json fleet payload
    assert main(["usage"]) == 0
    out_graph = capsys.readouterr().out
    assert "UNIFIED FLEET CAPACITY" in out_graph
    assert "QUOTA GRAPH" in out_graph
    assert "5h Session Pool" in out_graph
    assert "7d Weekly Pool" in out_graph
    assert "Usable Headroom" in out_graph

    assert main(["usage", "--cached", "--compact"]) == 0
    out_compact = capsys.readouterr().out
    assert "5H SESSION" in out_compact and "7D WEEKLY" in out_compact

    assert main(["usage", "--cached", "--json"]) == 0
    j = json.loads(capsys.readouterr().out)
    assert "fleet" in j
    assert j["fleet"]["authenticated_accounts"] == len(reg["accounts"])
