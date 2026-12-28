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
    assert main(["help"]) == 0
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


# ---------------------------------------------------------------------------------------------
# Regression tests: 429 / overage classification, expiry, ranking, cache robustness, history
# ---------------------------------------------------------------------------------------------

U = "anthropic-ratelimit-unified-"


def _hdrs(**kv: str) -> dict[str, str]:
    return {U + k.replace("_", "-"): v for k, v in kv.items()}


def test_overage_rejected_is_not_a_quota_cap():
    from claude_hub.usage import _parse_unified_headers, is_quota_rejection

    now = time.time()
    h = _hdrs(status="allowed", overage_status="rejected", **{"5h_utilization": "0.42", "7d_utilization": "0.30"})
    h[U + "5h-reset"] = str(int(now + 3600))
    assert is_quota_rejection(h) is False
    ok = _parse_unified_headers("a", 200, h, "", token_fp="fp")
    assert ok.status == "OK" and ok.five_hour_pct == 42.0 and ok.overage_status == "rejected"

    # A 429 that is throttling (not a quota rejection) keeps the account OK with its numbers
    h429 = dict(h, **{"retry-after": "30"})
    thr = _parse_unified_headers("a", 429, h429, '{"error":{"type":"rate_limit_error"}}', token_fp="fp")
    assert thr.status == "OK"
    assert thr.five_hour_pct == 42.0 and thr.seven_day_pct == 30.0
    assert "429" in thr.message and "not a quota cap" in thr.message
    assert thr.retry_until is not None and 25 <= thr.retry_until - now <= 35

    # Case-insensitive window statuses; any non-overage window counts
    assert is_quota_rejection({"Anthropic-Ratelimit-Unified-7d-Status": "Rejected"}) is True
    assert is_quota_rejection({U + "7d_sonnet-status": "rejected"}) is True
    assert is_quota_rejection({U + "overage-status": "rejected", U + "status": "allowed"}) is False


def test_quota_rejection_claims_and_unified_reset_fallback():
    from claude_hub.usage import _parse_unified_headers

    now = time.time()
    weekly = _hdrs(status="rejected", representative_claim="seven_day", **{"7d_status": "rejected", "7d_utilization": "1.0"})
    weekly[U + "7d-reset"] = str(int(now + 86400))
    lim = _parse_unified_headers("a", 429, weekly, "", token_fp="fp")
    assert lim.status == "LIMITED" and lim.message == "7-day weekly limit"
    assert lim.active_reset == pytest.approx(now + 86400, abs=2)

    # Unrecognized claim: the overall reset is the only timestamp that describes it
    other = _hdrs(status="rejected", representative_claim="seven_day_opus", **{"5h_utilization": "0.1"})
    other[U + "reset"] = str(int(now + 2 * 86400))
    other[U + "5h-reset"] = str(int(now + 3600))
    lim2 = _parse_unified_headers("a", 429, other, "", token_fp="fp")
    assert lim2.status == "LIMITED" and lim2.message == "7-day opus limit"
    assert lim2.unified_reset == pytest.approx(now + 2 * 86400, abs=2)
    assert lim2.active_reset == lim2.unified_reset

    # Epoch milliseconds are accepted; utilization is clamped to 0..100
    ms = _hdrs(status="allowed", **{"5h_utilization": "1.7", "5h_reset": str(int((now + 600) * 1000))})
    rec = _parse_unified_headers("a", 200, ms, "", token_fp="fp")
    assert rec.five_hour_pct == 100.0
    assert rec.five_hour_reset == pytest.approx(now + 600, abs=2)

    # Other non-2xx: headers present -> OK with numbers; absent -> ERROR; revoked 401 -> REVOKED
    srv = _parse_unified_headers("a", 529, _hdrs(status="allowed", **{"5h_utilization": "0.5"}), "", token_fp="fp")
    assert srv.status == "OK" and srv.five_hour_pct == 50.0
    assert _parse_unified_headers("a", 500, {}, "", token_fp="fp").status == "ERROR"
    assert _parse_unified_headers("a", 401, {}, "token has been revoked", token_fp="fp").status == "REVOKED"

    # Round trip, and caches written before the new fields existed still load
    assert AccountUsage.from_dict(lim2.to_dict()) == replace_cached(lim2)
    old = {k: v for k, v in lim2.to_dict().items() if k not in ("unified_reset", "retry_until")}
    old["checked_at"] = "not-a-number"
    legacy = AccountUsage.from_dict(old)
    assert legacy.unified_reset is None and legacy.checked_at == 0.0


def replace_cached(u: AccountUsage) -> AccountUsage:
    from dataclasses import replace

    return replace(u, cached=True)


def test_limited_without_reset_expires_and_windows_age_out():
    from claude_hub.usage import effective_window_state

    now = time.time()
    fresh = AccountUsage(account="a", status="LIMITED", checked_at=now - 600)
    assert effective_window_state(fresh, now=now)[0] == "LIMITED"
    stale = AccountUsage(account="a", status="LIMITED", checked_at=now - 3700)
    assert effective_window_state(stale, now=now)[0] == "OK"

    # A rejected window without a reset expires after an hour too
    rej = AccountUsage(account="a", status="LIMITED", five_hour_pct=100.0, five_hour_status="rejected", checked_at=now - 3700)
    assert effective_window_state(rej, now=now)[:2] == ("OK", 0.0)

    # A known future reset keeps the account LIMITED regardless of age
    known = AccountUsage(
        account="a",
        status="LIMITED",
        five_hour_pct=100.0,
        five_hour_status="rejected",
        five_hour_reset=now + 1800,
        checked_at=now - 4 * 3600,
    )
    assert effective_window_state(known, now=now)[0] == "LIMITED"

    # Windows without resets count as reset once the observation is older than the window
    old_5h = AccountUsage(account="a", status="OK", five_hour_pct=80.0, seven_day_pct=60.0, checked_at=now - 6 * 3600)
    st, e5, e7, _, _ = effective_window_state(old_5h, now=now)
    assert (st, e5, e7) == ("OK", 0.0, 60.0)
    old_7d = replace_cached(old_5h)
    old_7d = AccountUsage.from_dict({**old_7d.to_dict(), "checked_at": now - 8 * 86400})
    assert effective_window_state(old_7d, now=now)[1:3] == (0.0, 0.0)

    # Unknown time (checked_at=0) never ages
    timeless = AccountUsage(account="a", status="OK", five_hour_pct=80.0)
    assert effective_window_state(timeless, now=now)[1] == 80.0


def test_get_cached_usage_keeps_limited_record_after_its_reset(isolated_env):
    from claude_hub.auth import token_fingerprint
    from claude_hub.usage import update_usage_cache

    home = isolated_env["home"]
    cdir = home / ".claude-work"
    now = time.time()
    rec = AccountUsage(
        account="work",
        status="LIMITED",
        five_hour_pct=100.0,
        five_hour_status="rejected",
        five_hour_reset=now - 60,
        seven_day_pct=95.0,
        seven_day_status="allowed",
        seven_day_reset=now + 86400,
        representative_claim="five_hour",
        checked_at=now - 600,
        token_fp=token_fingerprint(cdir),
    )
    update_usage_cache({"work": rec.to_dict()}, home=home)
    got = get_cached_usage("work", cdir, home=home)
    assert got is not None
    assert got.status == "OK"  # the 5h cap lifted...
    assert got.five_hour_pct == 0.0
    assert got.seven_day_pct == 95.0  # ...but the weekly reading is not lost


def test_unknown_accounts_rank_below_known_and_min_tier():
    from claude_hub.usage import MIN_TIER1_HEADROOM, score_account_choice, select_best_account

    now = time.time()
    accs = [{"name": "fresh", "priority": 1}, {"name": "known", "priority": 2}, {"name": "other", "priority": 3}]
    umap = {
        "known": AccountUsage(account="known", status="OK", five_hour_pct=90.0, seven_day_pct=90.0, checked_at=now),
    }
    for policy in ("smart", "headroom", "priority"):
        best, reason = select_best_account(accs, umap, policy=policy, now=now)
        assert best is not None and best["name"] == "known", (policy, reason)
    # Among unknown accounts priority decides
    best, reason = select_best_account(accs, {}, now=now)
    assert best["name"] == "fresh" and "unprobed" in reason

    # Tier 1 (>= threshold) is a last resort, and never for a proactive switch (min_tier=2)
    near = {"a": AccountUsage(account="a", status="OK", five_hour_pct=97.0, seven_day_pct=10.0, checked_at=now)}
    one = [{"name": "a", "priority": 1}]
    assert select_best_account(one, near, now=now)[0]["name"] == "a"
    assert select_best_account(one, near, now=now, min_tier=2) == (None, "")
    best_r, _, _ = recommend_account(one, near, now=now, min_tier=2)
    assert best_r is None

    # Less than MIN_TIER1_HEADROOM left is "at cap"
    capped = AccountUsage(account="a", status="OK", five_hour_pct=100.0 - MIN_TIER1_HEADROOM / 2, checked_at=now)
    assert score_account_choice(one[0], capped, now=now)[0] == 0

    # A throttled (retry-after) account is demoted to tier 1 until retry_until passes
    thr = AccountUsage(account="a", status="OK", five_hour_pct=10.0, seven_day_pct=10.0, checked_at=now, retry_until=now + 30)
    tier, _, _, why = score_account_choice(one[0], thr, now=now)
    assert tier == 1 and "throttled" in why
    assert score_account_choice(one[0], thr, now=now + 60)[0] == 2


def test_smart_score_weekly_urgency_is_gated_by_5h_runway():
    from claude_hub.usage import score_account_choice

    now = time.time()
    acc = {"name": "a", "priority": 1}

    def mk(p5: float) -> AccountUsage:
        return AccountUsage(
            account="a",
            status="OK",
            five_hour_pct=p5,
            five_hour_reset=now + 4 * 3600,
            seven_day_pct=50.0,
            seven_day_reset=now + 2 * 3600,
            checked_at=now,
        )

    roomy = score_account_choice(acc, mk(10.0), now=now)[1]
    nearly_full = score_account_choice(acc, mk(90.0), now=now)[1]
    assert nearly_full < roomy / 3


def test_malformed_cache_and_history_files_never_raise(isolated_env):
    from claude_hub.usage import load_usage_cache, usage_cache_path, usage_history_path

    home = isolated_env["home"]
    cdir = home / ".claude-work"
    cp = usage_cache_path(home)
    hp = usage_history_path(home)
    cp.parent.mkdir(parents=True, exist_ok=True)

    for garbage in ("{not json", "[1, 2, 3]", '"str"', ""):
        cp.write_text(garbage, encoding="utf-8")
        hp.write_text(garbage, encoding="utf-8")
        assert load_usage_cache(home) == {}
        assert load_usage_history(home) == {}
        assert get_cached_usage("work", cdir, home=home) is None

    cp.write_text(json.dumps({"work": [1, 2], "default": {"status": "OK", "checked_at": "soon", "five_hour_pct": "x"}}), encoding="utf-8")
    assert set(load_usage_cache(home)) == {"default"}
    hp.write_text(json.dumps({"a": [1, {"ts": "bad"}, {"ts": time.time(), "u5": "12", "u7": None}], "b": "nope"}), encoding="utf-8")
    hist = load_usage_history(home)
    assert list(hist) == ["a"] and len(hist["a"]) == 1 and hist["a"][0]["u5"] == 12.0
    # Recording over a malformed file works and rewrites it cleanly
    hp.write_text("{oops", encoding="utf-8")
    record_usage_history([AccountUsage(account="a", status="OK", five_hour_pct=5.0, checked_at=time.time())], home=home)
    assert load_usage_history(home)["a"][-1]["u5"] == 5.0


def test_usage_cache_merge_newest_wins_and_transient_errors_do_not_clobber(isolated_env):
    from claude_hub.usage import load_usage_cache, update_usage_cache

    home = isolated_env["home"]
    now = time.time()

    def entry(status: str, ts: float, fp: str = "fp1", pct: float | None = 10.0) -> dict:
        return AccountUsage(account="a", status=status, five_hour_pct=pct, checked_at=ts, token_fp=fp).to_dict()

    update_usage_cache({"a": entry("OK", now, pct=40.0)}, home=home)
    update_usage_cache({"a": entry("OK", now - 100, pct=20.0)}, home=home)  # older observation arrives late
    assert load_usage_cache(home)["a"]["five_hour_pct"] == 40.0

    update_usage_cache({"a": entry("ERROR", now + 5, pct=None)}, home=home)  # network blip
    assert load_usage_cache(home)["a"]["status"] == "OK"
    update_usage_cache({"a": entry("TIMEOUT", now + 6, pct=None)}, home=home)
    assert load_usage_cache(home)["a"]["status"] == "OK"

    update_usage_cache({"a": entry("LIMITED", now + 10, pct=100.0)}, home=home)  # newer real reading wins
    assert load_usage_cache(home)["a"]["status"] == "LIMITED"

    # A rotated token always replaces, even with an older timestamp
    update_usage_cache({"a": entry("OK", now - 500, fp="fp2", pct=1.0)}, home=home)
    assert load_usage_cache(home)["a"]["token_fp"] == "fp2"

    # Errors do replace a quota reading older than the guard window
    update_usage_cache({"b": entry("OK", now - 3600)}, home=home)
    update_usage_cache({"b": entry("ERROR", now, pct=None)}, home=home)
    assert load_usage_cache(home)["b"]["status"] == "ERROR"


def test_usage_history_is_bucketed_bounded_and_skips_unchanged_writes(isolated_env, monkeypatch):
    import claude_hub.usage as usage_mod
    from claude_hub.usage import USAGE_HISTORY_MAX_POINTS, usage_history_path

    home = isolated_env["home"]
    hp = usage_history_path(home)
    hp.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()

    # Five busy accounts with a point every minute for 7 days (the old format's worst case)
    raw = {
        f"acct{i}": [
            {"ts": now - s, "u5": float((s // 60) % 100), "u7": float((s // 3600) % 100)}
            for s in range(0, 7 * 86400, 60)
        ]
        for i in range(5)
    }
    hp.write_text(json.dumps(raw), encoding="utf-8")
    record_usage_history([AccountUsage(account="acct0", status="OK", five_hour_pct=1.0, seven_day_pct=2.0, checked_at=now)], home=home)
    assert hp.stat().st_size < 150 * 1024
    hist = load_usage_history(home)
    assert set(hist) == {f"acct{i}" for i in range(5)}
    for pts in hist.values():
        assert len(pts) <= USAGE_HISTORY_MAX_POINTS
        assert pts[-1]["ts"] - pts[0]["ts"] >= 6.5 * 86400  # still covers the whole week

    # Unchanged values in the same 5-minute bucket do not rewrite the file
    writes: list[str] = []
    real_write = usage_mod.atomic_write_text
    monkeypatch.setattr(usage_mod, "atomic_write_text", lambda p, *a, **k: (writes.append(str(p)), real_write(p, *a, **k)))
    base = (now // 300) * 300 + 10
    rec = AccountUsage(account="z", status="OK", five_hour_pct=3.0, seven_day_pct=4.0, checked_at=base)
    record_usage_history([rec], home=home)
    record_usage_history([AccountUsage.from_dict({**rec.to_dict(), "checked_at": base + 20})], home=home)
    record_usage_history([AccountUsage.from_dict({**rec.to_dict(), "checked_at": base - 5})], home=home)  # older: ignored
    assert len(writes) == 1
    # A changed value in the same bucket is written at most once a minute
    record_usage_history([AccountUsage.from_dict({**rec.to_dict(), "five_hour_pct": 9.0, "checked_at": base + 30})], home=home)
    assert len(writes) == 1
    record_usage_history([AccountUsage.from_dict({**rec.to_dict(), "five_hour_pct": 9.0, "checked_at": base + 90})], home=home)
    assert len(writes) == 2
    z = load_usage_history(home)["z"]
    assert len(z) == 1 and z[0]["u5"] == 9.0  # one point per bucket: the latest


def test_trend_points_are_time_scaled():
    now = time.time()
    hist = {"a": [{"ts": now - 4.5 * 3600, "u5": 10.0}, {"ts": now - 4.4 * 3600, "u5": 11.0}, {"ts": now, "u5": 50.0}]}
    vals, _ = usage_trend_points(hist, "a", window="5h", now=now)
    # 12 bins over 5h: the first two samples share a bin, and the gap is carried forward
    assert vals[0] == 11.0 and vals[-1] == 50.0
    assert len(vals) >= 10
    assert usage_trend_points({"a": [{"ts": now, "u5": 1.0}]}, "a", now=now) == ([], "")


def test_fleet_summary_separates_errors_and_blocked_capacity():
    now = time.time()
    accs = [{"name": n} for n in ("ok", "lim", "err", "rev", "elapsed")]
    umap = {
        "ok": AccountUsage(account="ok", status="OK", five_hour_pct=20.0, seven_day_pct=40.0, checked_at=now),
        "lim": AccountUsage(
            account="lim",
            status="LIMITED",
            five_hour_pct=30.0,
            seven_day_pct=100.0,
            seven_day_status="rejected",
            seven_day_reset=now + 86400,
            checked_at=now,
        ),
        "err": AccountUsage(account="err", status="TIMEOUT", checked_at=now),
        "rev": AccountUsage(account="rev", status="REVOKED", checked_at=now),
        "elapsed": AccountUsage(
            account="elapsed",
            status="LIMITED",
            five_hour_pct=100.0,
            five_hour_status="rejected",
            five_hour_reset=now - 10,
            seven_day_pct=10.0,
            seven_day_reset=now + 86400,
            checked_at=now - 600,
        ),
    }
    fleet = compute_fleet_summary(accs, umap, now=now)
    assert fleet["needs_auth_accounts"] == 1
    assert fleet["error_accounts"] == 1
    assert fleet["limited_accounts"] == 1 and fleet["ready_accounts"] == 2  # elapsed cap counts as ready
    assert fleet["blocked_5h_seats"] == 0.7  # lim has 70% of its 5h window it cannot spend
    assert fleet["five_hour_avg_pct"] == round((20.0 + 30.0 + 0.0) / 3, 1)


def test_iso_parsing_is_utc_and_countdown_never_overflows():
    from claude_hub.usage import _parse_iso_epoch

    assert _parse_iso_epoch("2026-12-08T22:00:00") == _parse_iso_epoch("2026-12-08T22:00:00+00:00")
    assert _parse_iso_epoch("2026-12-08T22:00:00.1234567Z") == pytest.approx(
        _parse_iso_epoch("2026-12-08T22:00:00+00:00") + 0.123457, abs=1e-3
    )
    assert _parse_iso_epoch("garbage") is None
    assert format_countdown(1e20) == "·"


def test_fetch_all_usage_is_cache_first_and_skip_probe(isolated_env, mock_anthropic_server, monkeypatch):
    import claude_hub.usage as usage_mod

    home = isolated_env["home"]
    reg = isolated_env["reg"]
    calls: list[str] = []
    real_fetch = usage_mod.fetch_account_usage

    def counting(acc, **kw):
        calls.append(acc["name"])
        return real_fetch(acc, **kw)

    monkeypatch.setattr(usage_mod, "fetch_account_usage", counting)
    first, _ = fetch_all_usage(reg["accounts"], home=home, api_base=mock_anthropic_server)
    assert sorted(calls) == sorted(a["name"] for a in reg["accounts"])

    calls.clear()
    again, _ = fetch_all_usage(reg["accounts"], home=home, max_age=120, api_base=mock_anthropic_server)
    assert calls == []  # everything fresh: zero probes
    assert all(u.cached for u in again.values())

    calls.clear()
    names = {a["name"] for a in reg["accounts"]}
    skipped, _ = fetch_all_usage(reg["accounts"], home=home, max_age=0, skip_probe=names, previous=first)
    assert calls == [] and set(skipped) == names


def test_cli_usage_json_skips_local_walk_and_refresh_probes(isolated_env, mock_anthropic_server, monkeypatch, capsys):
    import claude_hub.cli as cli_mod
    import claude_hub.usage as usage_mod

    monkeypatch.setenv("CLAUDE_HUB_API_BASE", mock_anthropic_server)
    walked: list[int] = []
    real_local = cli_mod.collect_local_usage_summary
    monkeypatch.setattr(cli_mod, "collect_local_usage_summary", lambda reg: (walked.append(1), real_local(reg))[1])
    calls: list[str] = []
    real_fetch = usage_mod.fetch_account_usage
    monkeypatch.setattr(usage_mod, "fetch_account_usage", lambda acc, **kw: (calls.append(acc["name"]), real_fetch(acc, **kw))[1])

    assert main(["usage", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "local" not in payload and walked == []
    n = len(payload["accounts"])
    assert len(calls) == n

    calls.clear()
    assert main(["usage", "--json"]) == 0  # cache-first: fresh telemetry is reused
    capsys.readouterr()
    assert calls == []

    assert main(["usage", "--json", "--refresh"]) == 0
    capsys.readouterr()
    assert len(calls) == n

    assert main(["usage", "--json", "--local"]) == 0
    assert "local" in json.loads(capsys.readouterr().out) and walked == [1]


def test_cli_usage_watch_single_write_frames_and_probe_throttle(isolated_env, mock_anthropic_server, monkeypatch):
    import io
    import sys

    import claude_hub.cli as cli_mod
    import claude_hub.usage as usage_mod

    class TTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setenv("CLAUDE_HUB_API_BASE", mock_anthropic_server)
    monkeypatch.setattr(usage_mod, "DASHBOARD_FRESH_SECONDS", 0.0)  # force "stale" so only the throttle prevents probes
    calls: list[str] = []
    real_fetch = usage_mod.fetch_account_usage
    monkeypatch.setattr(usage_mod, "fetch_account_usage", lambda acc, **kw: (calls.append(acc["name"]), real_fetch(acc, **kw))[1])
    ticks = {"n": 0}

    def fake_sleep(_s: float) -> None:
        ticks["n"] += 1
        if ticks["n"] >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli_mod.time, "sleep", fake_sleep)
    out = TTY()
    monkeypatch.setattr(sys, "stdout", out)
    assert main(["usage", "--watch", "5"]) == 0
    text = out.getvalue()
    assert text.startswith("\x1b[?1049h") and text.endswith("\x1b[?25h\x1b[?1049l")
    assert text.count("\x1b[H") == 2 and "\x1b[2J" not in text
    n_accounts = len(isolated_env["reg"]["accounts"])
    assert len(calls) == n_accounts  # second tick: every account was probed < 5 min ago
