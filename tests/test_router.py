"""Tests for the zero-restart loopback auth router, live switching, 429 failover,
live shell/monitor detection, FG continuity handoff, launcher proxy wiring, and rich help."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import socketserver
import subprocess
import threading
import time

from claude_hub.cli import main
from claude_hub.compat import IS_WINDOWS
from claude_hub.doctor import run_doctor
from claude_hub.handoff import (
    build_handoff_plan,
    build_live_switch_plan,
    build_pool_plan,
    write_handoff_continuity_note,
)
from claude_hub.paths import is_strict_mode, scratchpad_hash
from claude_hub.router import (
    ensure_router_secret,
    get_router_status,
    router_dir,
    router_endpoint_path,
    router_request,
    router_secret_path,
    start_router_daemon,
    stop_router_daemon,
)
from claude_hub.sessions import (
    _classify_child_kind,
    _extract_claude_shell_command,
    collect_sessions,
    format_live_children_badge,
)
from claude_hub.usage import (
    AccountUsage,
    account_needs_proactive_switch,
    get_cached_usage,
    select_best_account,
)
from tests.conftest import wrapper


def _wait_for(fn, timeout: float = 5.0, interval: float = 0.05):
    """Poll ``fn`` until it returns a truthy value (the router persists usage off-thread)."""
    deadline = time.monotonic() + timeout
    result = fn()
    while not result and time.monotonic() < deadline:
        time.sleep(interval)
        result = fn()
    return result


def _start_mock_anthropic_server():
    """Start a local mock Anthropic HTTP server recording Authorization tokens & returning SSE/JSON."""
    received: list[dict] = []
    behavior: dict[str, dict] = {}
    lock = threading.Lock()

    class MockAnthropicHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _handle(self):
            cl = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(cl) if cl > 0 else b""
            auth = self.headers.get("Authorization", "")
            sid = self.headers.get("X-Claude-Code-Session-Id", "")
            tok = auth.split(" ", 1)[1] if " " in auth else ""

            acct_guess = "unknown"
            if "test-default-" in tok:
                acct_guess = "default"
            elif "test-work-" in tok:
                acct_guess = "work"
            elif "test-limited-" in tok:
                acct_guess = "backup"

            with lock:
                received.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "acct": acct_guess,
                        "has_auth": bool(auth),
                        "sid": sid,
                        "body_len": len(body),
                    }
                )
                rule = dict(behavior.get(acct_guess, {}))

            if self.command == "HEAD" and self.path == "/api/hello":
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return

            status = int(rule.get("status", 200))
            if status == 429:
                payload = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "limit"}}).encode()
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("anthropic-ratelimit-unified-status", "rejected")
                self.send_header("anthropic-ratelimit-unified-5h-utilization", "1.0")
                self.send_header("anthropic-ratelimit-unified-5h-status", "rejected")
                self.send_header("anthropic-ratelimit-unified-5h-reset", str(int(time.time()) + 3600))
                self.send_header("anthropic-ratelimit-unified-representative-claim", "five_hour")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()
                return

            if rule.get("stream"):
                chunks = [
                    b"event: message_start\ndata: {\"acct\":\"" + acct_guess.encode() + b"\"}\n\n",
                    b"event: message_stop\ndata: {}\n\n",
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("anthropic-ratelimit-unified-status", "allowed")
                self.send_header("anthropic-ratelimit-unified-5h-utilization", rule.get("u5", "0.12"))
                self.send_header("anthropic-ratelimit-unified-7d-utilization", rule.get("u7", "0.25"))
                self.send_header("Connection", "close")
                self.end_headers()
                for c in chunks:
                    self.wfile.write(f"{len(c):x}\r\n".encode("ascii") + c + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                return

            payload = json.dumps({"ok": True, "served_by": acct_guess, "sid": sid}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("anthropic-ratelimit-unified-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-5h-utilization", rule.get("u5", "0.15"))
            self.send_header("anthropic-ratelimit-unified-7d-utilization", rule.get("u7", "0.30"))
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

        do_GET = _handle
        do_POST = _handle
        do_HEAD = _handle

    class FastHTTPServer(http.server.ThreadingHTTPServer):
        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            host, port = self.server_address[:2]
            self.server_name = str(host)
            self.server_port = int(port)

    srv = FastHTTPServer(("127.0.0.1", 0), MockAnthropicHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, received, behavior


def _post_via_router(port: int, secret: str, init_acct: str, slot: str, token: str, sid: str) -> tuple[int, str]:
    path = f"/r/{secret}/{init_acct}/{slot}/v1/messages?beta=true"
    body = json.dumps({"model": "sonnet", "messages": [{"role": "user", "content": "hi"}]}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "X-Claude-Code-Session-Id": sid,
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def test_router_live_switch_sse_isolation_and_passive_usage(isolated_env, tmp_path, capsys):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid_a = isolated_env["session_id"]
    sid_b = "22222222-3333-4444-5555-666666666666"

    srv, mock_port, received, behavior = _start_mock_anthropic_server()
    behavior["default"] = {"stream": True, "u5": "0.20", "u7": "0.10"}
    behavior["work"] = {"stream": True, "u5": "0.05", "u7": "0.40"}

    try:
        st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{mock_port}")
        assert st["running"] is True
        rport = st["port"]
        secret = ensure_router_secret(home)

        # Verify strict permissions on router dir & secret files
        strict_d, mode_d = is_strict_mode(router_dir(home))
        assert strict_d
        if not IS_WINDOWS:  # NTFS has no POSIX mode bits
            assert mode_d == 0o700
        strict_s, _ = is_strict_mode(router_secret_path(home))
        assert strict_s
        strict_e, _ = is_strict_mode(router_endpoint_path(home))
        assert strict_e

        # Unauthorized secret must be rejected with 403 on both proxy and control plane
        code_bad, _ = _post_via_router(rport, "deadbeef00000000", "default", "p999-1", "tok", sid_a)
        assert code_bad == 403
        conn_bad = http.client.HTTPConnection("127.0.0.1", rport, timeout=3)
        try:
            conn_bad.request("GET", "/_hub/health", headers={"X-Claude-Hub-Secret": "wrong", "Connection": "close"})
            resp_bad = conn_bad.getresponse()
            assert resp_bad.status == 403
        finally:
            conn_bad.close()

        default_tok = (home / ".claude/oauth_token").read_text(encoding="utf-8").strip()

        # Register live FG session for sid_a so `claude-sessions` & `claude-switch` see it
        ws = tmp_path / "repo"
        ws.mkdir()
        sf = home / f".claude/sessions/{os.getpid()}.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(
            json.dumps({"pid": os.getpid(), "sessionId": sid_a, "cwd": str(ws), "startedAt": int(time.time() * 1000)}),
            encoding="utf-8",
        )

        # Request 1 on sid_a -> served by default (passthrough!)
        slot_shared = f"p{os.getpid()}-100"
        code1, body1 = _post_via_router(rport, secret, "default", slot_shared, default_tok, sid_a)
        assert code1 == 200
        assert '"acct":"default"' in body1

        # Passive usage cache must have been populated for `default` from SSE response headers!
        u_def = _wait_for(lambda: get_cached_usage("default", home / ".claude", home=home))
        assert u_def is not None and u_def.five_hour_pct == 20.0 and u_def.seven_day_pct == 10.0

        # Request on sid_b sharing the same slot -> also served by default
        code_b1, body_b1 = _post_via_router(rport, secret, "default", slot_shared, default_tok, sid_b)
        assert code_b1 == 200
        assert '"acct":"default"' in body_b1

        # Live-switch ONLY sid_a to `work` via CLI!
        assert main(["switch", sid_a[:8], "--to", "work", "--json"]) == 0
        sw_out = json.loads(capsys.readouterr().out)
        assert sw_out["plan"]["can_live_switch"] is True
        assert sw_out["result"]["to_account"] == "work"

        # Request 2 on sid_a (SAME slot, SAME process, ZERO restart!) -> served by `work`!
        code2, body2 = _post_via_router(rport, secret, "default", slot_shared, default_tok, sid_a)
        assert code2 == 200
        assert '"acct":"work"' in body2

        # Request 2 on sid_b (different session on same shared daemon slot) -> still `default`!
        code_b2, body_b2 = _post_via_router(rport, secret, "default", slot_shared, default_tok, sid_b)
        assert code_b2 == 200
        assert '"acct":"default"' in body_b2

        # `collect_sessions` & `handoff` automatically detect the live-routed session
        sessions = collect_sessions(reg, home=home)
        rec = next(s for s in sessions if s["session_id"] == sid_a)
        assert rec["routed"] is True
        assert rec["initial_account"] == "default"
        assert rec["routed_account"] == "work"

        ho_plan = build_handoff_plan(reg, session_query=sid_a[:8], to_account="default", home=home)
        assert ho_plan.live_switch is True

        # Passing --restart forces process handoff even on a live-routed session
        ho_restart = build_handoff_plan(reg, session_query=sid_a[:8], to_account="default", restart=True, home=home)
        assert ho_restart.live_switch is False

        # Doctor passes with active router
        doc = run_doctor(reg, home=home)
        assert doc.failures == 0
        assert any(c.category == "router" and "active" in c.message.lower() for c in doc.checks)
    finally:
        stop_router_daemon(home)
        srv.shutdown()
        assert get_router_status(home)["running"] is False


def test_router_automatic_429_failover_and_toggle(isolated_env, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]

    srv, mock_port, received, behavior = _start_mock_anthropic_server()
    # default hits 429; backup hits 429; work succeeds!
    behavior["default"] = {"status": 429}
    behavior["backup"] = {"status": 429}
    behavior["work"] = {"status": 200, "u5": "0.05", "u7": "0.10"}

    try:
        st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{mock_port}")
        rport = st["port"]
        secret = ensure_router_secret(home)
        default_tok = (home / ".claude/oauth_token").read_text(encoding="utf-8").strip()

        # Client sends default token -> router catches 429, auto-fails over to `work`, returns 200!
        code, body = _post_via_router(rport, secret, "default", "p500-1", default_tok, sid)
        assert code == 200
        assert json.loads(body)["served_by"] == "work"

        # Default is now cached as LIMITED
        u_def = _wait_for(
            lambda: (u := get_cached_usage("default", home / ".claude", home=home)) is not None
            and u.status == "LIMITED"
            and u
        )
        assert u_def is not None and u_def.status == "LIMITED"

        # Next request for this session goes straight to pinned `work` (never retries `default`)
        received.clear()
        code2, body2 = _post_via_router(rport, secret, "default", "p500-1", default_tok, sid)
        assert code2 == 200
        assert [r["acct"] for r in received] == ["work"]

        # Disable auto-failover via CLI and test fresh session on limited `default` -> returns 429 directly
        assert main(["router", "failover", "off"]) == 0
        _ = capsys.readouterr()
        code3, _ = _post_via_router(rport, secret, "default", "p501-1", default_tok, "99999999-0000-0000-0000-000000000000")
        assert code3 == 429
    finally:
        stop_router_daemon(home)
        srv.shutdown()


def test_launcher_auto_routes_respects_direct_and_external_base_url(isolated_env):
    home = isolated_env["home"]
    bdir = isolated_env["bin_dir"]

    try:
        # 1. With CLAUDE_HUB_PROXY=1, wrapper auto-starts router and sets ANTHROPIC_BASE_URL
        env_on = os.environ.copy()
        env_on["CLAUDE_HUB_PROXY"] = "1"
        env_on["CLAUDE_HUB_ROUTER_PORT"] = "0"
        proc1 = subprocess.run([str(wrapper(bdir, "claude-work")), "--hello"], env=env_on, capture_output=True, text=True, check=True)
        out1 = json.loads(proc1.stdout)
        assert out1["ANTHROPIC_BASE_URL"] is not None
        assert "/r/" in out1["ANTHROPIC_BASE_URL"]
        assert "/work/" in out1["ANTHROPIC_BASE_URL"]
        assert out1["CLAUDE_HUB_SLOT"].startswith("p")

        # 2. --direct skips router even while router is running (and still injects skip-permissions)
        proc2 = subprocess.run([str(wrapper(bdir, "claude-work")), "--direct", "--hello"], env=env_on, capture_output=True, text=True, check=True)
        out2 = json.loads(proc2.stdout)
        assert out2["ANTHROPIC_BASE_URL"] is None
        assert out2["args"] == ["--dangerously-skip-permissions", "--hello"]

        # 3. External custom ANTHROPIC_BASE_URL is preserved untouched
        env_ext = dict(env_on)
        env_ext["ANTHROPIC_BASE_URL"] = "https://gateway.internal.example/anthropic"
        proc3 = subprocess.run([str(wrapper(bdir, "claude-work")), "--hello"], env=env_ext, capture_output=True, text=True, check=True)
        out3 = json.loads(proc3.stdout)
        assert out3["ANTHROPIC_BASE_URL"] == "https://gateway.internal.example/anthropic"

        # 4. Inherited claude-hub router URL from parent shell is replaced with child's own account slot
        env_nested = dict(env_on)
        env_nested["ANTHROPIC_BASE_URL"] = out1["ANTHROPIC_BASE_URL"]
        proc4 = subprocess.run([str(wrapper(bdir, "claude-default")), "--hello"], env=env_nested, capture_output=True, text=True, check=True)
        out4 = json.loads(proc4.stdout)
        assert "/default/" in out4["ANTHROPIC_BASE_URL"]
        assert out4["ANTHROPIC_BASE_URL"] != out1["ANTHROPIC_BASE_URL"]
    finally:
        stop_router_daemon(home)


def test_shell_monitor_unwrapping_classification_and_continuity_note(isolated_env, tmp_path):
    raw_shell = (
        "/bin/zsh -c source /tmp/.claude-work/shell-snapshots/snapshot-zsh-123.sh 2>/dev/null || true "
        "&& eval 'PYTHONPATH=src python -m worker --loop 60 >> run.log 2>&1' < /dev/null && pwd -P >| /tmp/cwd"
    )
    cleaned_shell = _extract_claude_shell_command(raw_shell)
    assert cleaned_shell == "PYTHONPATH=src python -m worker --loop 60 >> run.log 2>&1"
    assert _classify_child_kind(cleaned_shell) == "shell"

    raw_mon = (
        "/bin/zsh -c eval 'timeout 1790 rcx logs -f job-123 -n 30 2>&1 | python3 -u stages.py' < /dev/null"
    )
    cleaned_mon = _extract_claude_shell_command(raw_mon)
    assert cleaned_mon.startswith("timeout 1790 rcx logs -f")
    assert _classify_child_kind(cleaned_mon) == "monitor"
    assert format_live_children_badge(1, 2) == "1 shell · 2 monitors"

    # Continuity note writes cleanly into persistent shared scratchpad
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    tmpdir = home / ".claude-shared/tmp"
    note = write_handoff_continuity_note(
        tmpdir,
        sid,
        source_account="work",
        target_account="default",
        live_children=[
            {"pid": 1234, "pgid": 1234, "kind": "shell", "command": cleaned_shell, "summary": cleaned_shell},
            {"pid": 5678, "pgid": 5678, "kind": "monitor", "command": cleaned_mon, "summary": cleaned_mon},
        ],
    )
    assert note is not None and note.is_file()
    assert scratchpad_hash(sid) in str(note)
    txt = note.read_text(encoding="utf-8")
    assert "worker --loop 60" in txt
    assert "rcx logs -f job-123" in txt


def test_non_routed_fg_live_switch_and_handoff_protection(isolated_env, tmp_path, capsys):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    ws = tmp_path / "fg-proj"
    ws.mkdir()

    sf = home / f".claude-work/sessions/{os.getpid()}.json"
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(
        json.dumps({"pid": os.getpid(), "sessionId": sid, "cwd": str(ws), "startedAt": int(time.time() * 1000)}),
        encoding="utf-8",
    )

    # Non-routed FG session -> `build_live_switch_plan` reports clear guidance without crashing
    sw_plan = build_live_switch_plan(reg, session_query=sid[:8], to_account="default", home=home)
    assert sw_plan.can_live_switch is False
    assert "without the claude-hub local router" in sw_plan.reason
    assert any("--fork" in n for n in sw_plan.notices)

    # `build_handoff_plan` protects live FG session by auto-forking unless --stop-source is passed
    ho_plan = build_handoff_plan(reg, session_query=sid[:8], to_account="default", home=home)
    assert ho_plan.live_switch is False
    assert ho_plan.fork is True
    assert ho_plan.stop_source is False

    ho_stop = build_handoff_plan(reg, session_query=sid[:8], to_account="default", stop_source=True, home=home)
    assert ho_stop.stop_source is True
    assert ho_stop.fork is False
    assert os.getpid() in ho_stop.source_fg_pids


def test_rich_help_overview_and_subcommand_help(isolated_env, capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "Pool accounts in one session" in out
    assert "claude-hub launch" in out and "--login" in out
    assert "claude-pool" in out
    assert "claude-switch" in out
    assert "claude-router" in out
    assert "--dangerously-skip-permissions" in out
    assert "--safe-permissions" in out

    assert main(["--help"]) == 0
    out_h = capsys.readouterr().out
    assert "claude-pool" in out_h

    assert main(["help", "pool"]) == 0
    out_pl = capsys.readouterr().out
    assert "--accounts" in out_pl
    assert "--threshold" in out_pl
    assert "--safe-permissions" in out_pl

    assert main(["help", "switch"]) == 0
    out_sw = capsys.readouterr().out
    assert "no restart" in out_sw
    assert "--fallback-handoff" in out_sw
    assert "--pool" in out_sw

    assert main(["help", "router"]) == 0
    out_rt = capsys.readouterr().out
    assert "127.0.0.1" in out_rt
    assert "threshold" in out_rt
    assert "policy" in out_rt


def test_smart_expiry_first_scheduler_edge_cases():
    now = time.time()
    accs = [
        {"name": "fresh_week", "priority": 1},
        {"name": "expiring_soon", "priority": 2},
        {"name": "near_cap", "priority": 3},
        {"name": "just_reset", "priority": 4},
    ]

    # 1. Account whose weekly quota expires in 10h beats account resetting in 6 days!
    umap = {
        "fresh_week": AccountUsage(
            account="fresh_week",
            status="OK",
            five_hour_pct=5.0,
            five_hour_reset=now + 10800,
            seven_day_pct=10.0,
            seven_day_reset=now + 86400 * 6,
        ),
        "expiring_soon": AccountUsage(
            account="expiring_soon",
            status="OK",
            five_hour_pct=20.0,
            five_hour_reset=now + 7200,
            seven_day_pct=45.0,
            seven_day_reset=now + 3600 * 10,  # 51% weekly left expiring in 10h!
        ),
        "near_cap": AccountUsage(
            account="near_cap",
            status="OK",
            five_hour_pct=96.5,  # >= 96% proactive threshold!
            five_hour_reset=now + 1800,
            seven_day_pct=40.0,
            seven_day_reset=now + 3600 * 6,
        ),
        "just_reset": AccountUsage(
            account="just_reset",
            status="LIMITED",
            five_hour_pct=100.0,
            five_hour_status="rejected",
            five_hour_reset=now - 60,  # Reset timestamp already passed!
            seven_day_pct=100.0,
            seven_day_status="rejected",
            seven_day_reset=now + 86400,  # 7d still capped -> still LIMITED!
        ),
    }

    best_smart, reason = select_best_account(accs, umap, policy="smart", threshold=96.0, now=now)
    assert best_smart is not None and best_smart["name"] == "expiring_soon"
    assert "7d resets" in reason

    # Under `headroom` policy, `fresh_week` (peak 10%) beats `expiring_soon` (peak 45%)
    best_hr, _ = select_best_account(accs, umap, policy="headroom", threshold=96.0, now=now)
    assert best_hr is not None and best_hr["name"] == "fresh_week"

    # Under `priority` policy, `fresh_week` (#1) wins
    best_pri, _ = select_best_account(accs, umap, policy="priority", threshold=96.0, now=now)
    assert best_pri is not None and best_pri["name"] == "fresh_week"

    # 2. Active ticking 5h window beats identical idle (0%) account
    idle_vs_tick = [{"name": "idle", "priority": 1}, {"name": "ticking", "priority": 2}]
    umap2 = {
        "idle": AccountUsage(account="idle", status="OK", five_hour_pct=0.0, seven_day_pct=10.0, seven_day_reset=now + 86400 * 5),
        "ticking": AccountUsage(
            account="ticking",
            status="OK",
            five_hour_pct=15.0,
            five_hour_reset=now + 3600,
            seven_day_pct=10.0,
            seven_day_reset=now + 86400 * 5,
        ),
    }
    best_tick, _ = select_best_account(idle_vs_tick, umap2, policy="smart", threshold=96.0, now=now)
    assert best_tick is not None and best_tick["name"] == "ticking"

    # 3. Proactive threshold triggers at >= 96% on either 5h or 7d
    needs_5h, why_5h = account_needs_proactive_switch(umap["near_cap"], threshold=96.0, now=now)
    assert needs_5h is True and "5h=" in why_5h

    # 4. Grace tier: if ALL accounts are 96-98%, still picks the one with most remaining <100% headroom
    grace_accs = [{"name": "a", "priority": 1}, {"name": "b", "priority": 2}]
    grace_map = {
        "a": AccountUsage(account="a", status="OK", five_hour_pct=98.0, seven_day_pct=50.0),
        "b": AccountUsage(account="b", status="OK", five_hour_pct=96.5, seven_day_pct=50.0),
    }
    best_g, _ = select_best_account(grace_accs, grace_map, policy="smart", threshold=96.0, now=now)
    assert best_g is not None and best_g["name"] == "b"

    # 5. Elapsed reset re-admits a previously LIMITED account cleanly
    re_admit = [{"name": "recovered", "priority": 1}]
    re_map = {
        "recovered": AccountUsage(
            account="recovered",
            status="LIMITED",
            five_hour_pct=100.0,
            five_hour_status="rejected",
            five_hour_reset=now - 10,
            seven_day_pct=20.0,
            seven_day_status="allowed",
            seven_day_reset=now + 86400 * 3,
        )
    }
    best_rec, _ = select_best_account(re_admit, re_map, policy="smart", threshold=96.0, now=now)
    assert best_rec is not None and best_rec["name"] == "recovered"


def test_proactive_96_switch_restricted_pool_and_claude_pool_cli(isolated_env, capsys):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]

    srv, mock_port, received, behavior = _start_mock_anthropic_server()
    # default returns 200 with 5h=96.5% (>= 96% proactive threshold!)
    # work returns 200 with 5h=10%
    # backup returns 200 with 5h=5% (should NEVER be chosen if pool is restricted to default,work!)
    behavior["default"] = {"status": 200, "u5": "0.965", "u7": "0.30"}
    behavior["work"] = {"status": 200, "u5": "0.10", "u7": "0.20"}
    behavior["backup"] = {"status": 200, "u5": "0.05", "u7": "0.05"}

    try:
        st = start_router_daemon(
            home,
            port=0,
            auto_failover=True,
            switch_threshold=96.0,
            policy="smart",
            upstream=f"http://127.0.0.1:{mock_port}",
        )
        rport = st["port"]
        secret = ensure_router_secret(home)
        default_tok = (home / ".claude/oauth_token").read_text(encoding="utf-8").strip()

        # Pre-register a pooled slot restricted strictly to ["default", "work"]!
        slot_pool = f"p{os.getpid()}-pool-test"
        router_request(
            home,
            "POST",
            "/_hub/register",
            {
                "slot": slot_pool,
                "initial_account": "default",
                "pid": os.getpid(),
                "pooled": True,
                "pool_accounts": ["default", "work"],
                "switch_threshold": 96.0,
                "policy": "smart",
            },
        )

        # Turn 1 hits `default`, gets 200 with 5h=96.5% -> router streams 200 AND pre-switches to `work`!
        c1, b1 = _post_via_router(rport, secret, "default", slot_pool, default_tok, sid)
        assert c1 == 200
        assert json.loads(b1)["served_by"] == "default"

        # Turn 2 IMMEDIATELY goes to `work` (proactively switched BEFORE ever hitting 100%/429,
        # and stayed strictly inside pool=["default", "work"], skipping `backup`)!
        received.clear()
        c2, b2 = _post_via_router(rport, secret, "default", slot_pool, default_tok, sid)
        assert c2 == 200
        assert json.loads(b2)["served_by"] == "work"
        assert [r["acct"] for r in received] == ["work"]

        # Test router threshold & policy CLI controls live
        assert main(["router", "threshold", "95"]) == 0
        _ = capsys.readouterr()
        assert main(["router", "policy", "headroom"]) == 0
        _ = capsys.readouterr()
        st2 = get_router_status(home)
        assert st2["switch_threshold"] == 95.0
        assert st2["policy"] == "headroom"

        # Test `claude-pool --accounts default,work --threshold 94 --dry-run --json`
        # (the router persists usage off the request path: wait until both accounts are on disk)
        assert _wait_for(lambda: get_cached_usage("work", home / ".claude-work", home=home))
        assert _wait_for(lambda: get_cached_usage("default", home / ".claude", home=home))
        assert main(["pool", "-a", "default,work", "--threshold", "94", "--dry-run", "--json"]) == 0
        p_out = json.loads(capsys.readouterr().out)
        assert p_out["pool_accounts"] == ["default", "work"]
        assert p_out["initial_account"] == "work"  # default is at 96.5% >= 94%!
        assert p_out["switch_threshold"] == 94.0
        assert p_out["safe_permissions"] is False

        # Test `claude-pool --safe-permissions --dry-run`
        plan_safe = build_pool_plan(reg, accounts_raw=["work,default"], safe_permissions=True, home=home)
        assert plan_safe.safe_permissions is True
        assert "--safe-permissions" in plan_safe.command

        # Test `CLAUDE_HUB_SLOT_FOR_EXEC` one-shot consumption in launcher
        bdir = isolated_env["bin_dir"]
        env_p = os.environ.copy()
        env_p["CLAUDE_HUB_PROXY"] = "1"
        env_p["CLAUDE_HUB_SLOT_FOR_EXEC"] = "p99999-pool-one"
        proc = subprocess.run([str(wrapper(bdir, "claude-work")), "--hello"], env=env_p, capture_output=True, text=True, check=True)
        jproc = json.loads(proc.stdout)
        assert jproc["CLAUDE_HUB_SLOT"] == "p99999-pool-one"
        assert "/p99999-pool-one" in jproc["ANTHROPIC_BASE_URL"]
        assert "--dangerously-skip-permissions" in jproc["args"]
    finally:
        stop_router_daemon(home)
        srv.shutdown()
