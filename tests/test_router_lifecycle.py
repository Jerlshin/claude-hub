"""Router robustness: 429 classification, graceful drain, zero-downtime handover, config
persistence without env leakage, desktop-notification levels and the Claude Code status line."""

from __future__ import annotations

import http.client
import http.server
import json
import os
import socketserver
import threading
import time

import pytest

from claude_hub.cli import main
from claude_hub.compat import IS_WINDOWS
from claude_hub.notify import should_notify
from claude_hub.router import (
    _unified_rejected,
    classify_upstream_failure,
    ensure_router_secret,
    get_router_status,
    read_router_config_file,
    restart_router_daemon,
    router_request,
    start_router_daemon,
    stop_router_daemon,
)
from claude_hub.statusline import install_statusline, is_claude_hub_statusline, render_statusline
from claude_hub.usage import get_cached_usage

STREAM_CHUNKS = 8
STREAM_DELAY = 0.15


def _acct_for(token: str) -> str:
    if "test-default-" in token:
        return "default"
    if "test-work-" in token:
        return "work"
    if "test-limited-" in token:
        return "backup"
    return "unknown"


def _start_mock(behavior: dict[str, dict]):
    """Mock Anthropic API: slow SSE streams (for drain/handover) and configurable 429 headers."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            cl = int(self.headers.get("Content-Length", "0") or "0")
            if cl:
                self.rfile.read(cl)
            tok = self.headers.get("Authorization", "").split(" ", 1)[-1]
            acct = _acct_for(tok)
            rule = behavior.get(acct, {})
            status = int(rule.get("status", 200))
            if status != 200:
                payload = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "x"}}).encode()
                self.send_response(status)
                for k, v in (rule.get("headers") or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("anthropic-ratelimit-unified-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-5h-utilization", "0.10")
            self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.20")
            self.send_header("anthropic-ratelimit-unified-overage-status", "rejected")
            self.end_headers()
            n = int(rule.get("chunks", 1))
            for i in range(n):
                chunk = f"event: delta\ndata: {{\"acct\":\"{acct}\",\"i\":{i}}}\n\n".encode()
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                self.wfile.flush()
                if i + 1 < n:
                    time.sleep(float(rule.get("delay", 0)))
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", int(self.server_address[1])

    srv = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _post(port: int, secret: str, acct: str, slot: str, token: str, sid: str, *, timeout: float = 20.0):
    path = f"/r/{secret}/{acct}/{slot}/v1/messages?beta=true"
    body = json.dumps({"model": "sonnet", "messages": []}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(
            "POST",
            path,
            body=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Claude-Code-Session-Id": sid,
            },
        )
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", errors="replace")
    finally:
        conn.close()


def _token(home, name: str) -> str:
    d = home / (".claude" if name == "default" else f".claude-{name}")
    return (d / "oauth_token").read_text(encoding="utf-8").strip()


# ---------------------------------------------------------------------------
# 429 classification
# ---------------------------------------------------------------------------


def test_overage_status_is_not_a_quota_rejection():
    # Accounts without extra usage report overage "rejected" on *every* response.
    assert not _unified_rejected(
        {"anthropic-ratelimit-unified-status": "allowed", "anthropic-ratelimit-unified-overage-status": "rejected"}
    )
    assert _unified_rejected({"anthropic-ratelimit-unified-status": "rejected"})
    assert _unified_rejected({"Anthropic-Ratelimit-Unified-7d-Status": "rejected"})
    assert _unified_rejected({"anthropic-ratelimit-unified-5h-status": "rejected"})


def test_classify_upstream_failure():
    quota = {"anthropic-ratelimit-unified-5h-status": "rejected"}
    throttled = {"anthropic-ratelimit-unified-status": "allowed", "anthropic-ratelimit-unified-overage-status": "rejected"}
    assert classify_upstream_failure(429, quota, "") == "quota"
    assert classify_upstream_failure(429, throttled, "") == "throttled"
    assert classify_upstream_failure(429, {}, "") == "throttled"
    assert classify_upstream_failure(401, {}, '{"error":{"message":"OAuth token has been revoked"}}') == "revoked"
    assert classify_upstream_failure(401, {}, '{"error":{"message":"expired"}}') == "auth"
    assert classify_upstream_failure(500, {}, "") == "other"


def test_throttled_429_never_marks_account_limited(isolated_env):
    home = isolated_env["home"]
    behavior = {
        "default": {
            "status": 429,
            "headers": {
                "anthropic-ratelimit-unified-status": "allowed",
                "anthropic-ratelimit-unified-5h-utilization": "0.30",
                "anthropic-ratelimit-unified-overage-status": "rejected",
            },
        },
        "work": {"chunks": 1},
        "backup": {"chunks": 1},
    }
    srv, mport = _start_mock(behavior)
    try:
        st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{mport}")
        secret = ensure_router_secret(home)
        code, _body = _post(st["port"], secret, "default", "p1-1", _token(home, "default"), isolated_env["session_id"])
        assert code in (200, 429)
        time.sleep(0.8)  # let the background flusher persist whatever it recorded
        u = get_cached_usage("default", home / ".claude", home=home)
        assert u is None or u.status != "LIMITED"
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


# ---------------------------------------------------------------------------
# Graceful drain and zero-downtime handover
# ---------------------------------------------------------------------------


def _stream_in_thread(port: int, secret: str, token: str, sid: str, slot: str) -> tuple[threading.Thread, dict]:
    out: dict = {}

    def run():
        try:
            out["result"] = _post(port, secret, "default", slot, token, sid)
        except Exception as exc:  # pragma: no cover - reported via assertion
            out["error"] = repr(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, out


def _wait_inflight(home, n: int = 1, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if int(router_request(home, "GET", "/_hub/health", timeout=1.0).get("inflight") or 0) >= n:
                return
        except Exception:
            pass
        time.sleep(0.03)
    raise AssertionError("request never became in-flight")


def test_graceful_stop_lets_inflight_stream_finish(isolated_env):
    home = isolated_env["home"]
    srv, mport = _start_mock({"default": {"chunks": STREAM_CHUNKS, "delay": STREAM_DELAY}})
    try:
        st = start_router_daemon(home, port=0, auto_failover=False, upstream=f"http://127.0.0.1:{mport}")
        secret = ensure_router_secret(home)
        t, out = _stream_in_thread(st["port"], secret, _token(home, "default"), isolated_env["session_id"], "p2-1")
        _wait_inflight(home)
        assert stop_router_daemon(home, drain_timeout=15, wait=True) is True
        t.join(15)
        assert "error" not in out, out
        code, body = out["result"]
        assert code == 200
        assert body.count("event: delta") == STREAM_CHUNKS  # nothing cut mid-stream
        assert get_router_status(home)["running"] is False
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


@pytest.mark.skipif(IS_WINDOWS, reason="socket handover needs POSIX fd inheritance")
def test_restart_hands_over_without_dropping_streams_or_routes(isolated_env, capsys):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    srv, mport = _start_mock(
        {"default": {"chunks": STREAM_CHUNKS, "delay": STREAM_DELAY}, "work": {"chunks": 1}, "backup": {"chunks": 1}}
    )
    try:
        st = start_router_daemon(home, port=0, auto_failover=False, upstream=f"http://127.0.0.1:{mport}")
        old_pid, port = st["pid"], st["port"]
        assert "handover" in st["features"]
        secret = ensure_router_secret(home)
        tok = _token(home, "default")

        # A second session pinned to `work` must stay pinned across the restart.
        pinned = "33333333-4444-5555-6666-777777777777"
        assert _post(port, secret, "default", "p3-2", tok, pinned)[0] == 200
        router_request(home, "POST", "/_hub/switch", {"session_id": pinned, "to_account": "work"})

        t, out = _stream_in_thread(port, secret, tok, sid, "p3-1")
        _wait_inflight(home)
        new = restart_router_daemon(home)
        assert new["handover"] is True
        assert new["pid"] != old_pid and new["port"] == port

        # New connections are served by the successor while the old process drains.
        code, body = _post(port, secret, "default", "p3-2", tok, pinned)
        assert code == 200 and '"acct":"work"' in body

        t.join(20)
        assert "error" not in out, out
        code, body = out["result"]
        assert code == 200 and body.count("event: delta") == STREAM_CHUNKS

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_alive(old_pid):
            time.sleep(0.05)
        if _pid_alive(old_pid):
            log = (home/".claude-shared/router/router.log").read_text(encoding="utf-8")
            phases = [line.split("[")[1].split("]")[0] for line in log.splitlines() if "[" in line]
            pytest.fail(f"old router should exit once drained, phases {phases[-10:]}")
        assert get_router_status(home)["pid"] == new["pid"]
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


def _pid_alive(pid: int) -> bool:
    from claude_hub.compat import pid_alive

    return pid_alive(pid)


# ---------------------------------------------------------------------------
# Settings persistence and notifications
# ---------------------------------------------------------------------------


def test_router_settings_never_persist_env_overrides(isolated_env, monkeypatch, capsys):
    home = isolated_env["home"]
    monkeypatch.setenv("CLAUDE_HUB_API_BASE", "http://127.0.0.1:9")
    assert main(["router", "threshold", "90"]) == 0
    assert main(["router", "policy", "headroom"]) == 0
    assert main(["router", "notify", "all"]) == 0
    raw = read_router_config_file(home)
    assert raw.get("switch_threshold") == 90.0
    assert raw.get("policy") == "headroom"
    assert raw.get("notify") == "all"
    assert raw.get("upstream") in (None, "https://api.anthropic.com")
    capsys.readouterr()
    assert main(["router", "threshold", "120"]) == 1
    assert main(["router", "notify", "loud"]) == 1
    assert main(["router", "logs", "--lines", "0"]) == 1


def test_statusline_ownership_detection():
    assert is_claude_hub_statusline("/Users/me/.local/bin/claude-hub statusline")
    assert is_claude_hub_statusline('"C:\\Program Files\\claude-hub.exe" statusline')
    assert is_claude_hub_statusline("/usr/bin/python3 -m claude_hub statusline")
    assert not is_claude_hub_statusline("~/.claude/statusline.sh")
    assert not is_claude_hub_statusline("claude-hub-statusline-fork.sh")


def test_notification_levels():
    assert not should_notify("off", "failover")
    assert should_notify("important", "failover")
    assert should_notify("important", "exhausted")
    assert not should_notify("important", "switch")
    assert should_notify("all", "switch")


# ---------------------------------------------------------------------------
# Status line
# ---------------------------------------------------------------------------


def test_statusline_shows_serving_account_and_quota(isolated_env):
    home = isolated_env["home"]
    rdir = home / ".claude-shared/router"
    rdir.mkdir(parents=True, exist_ok=True)
    sid = "44444444-5555-6666-7777-888888888888"
    (rdir / "routes.json").write_text(
        json.dumps(
            {
                "session_routes": {sid: "work"},
                "slots": {"p9-1": {"initial_account": "default", "active_account": "default"}},
            }
        ),
        encoding="utf-8",
    )
    now = time.time()
    (home / ".claude-shared/.usage-cache.json").write_text(
        json.dumps(
            {
                "work": {"status": "OK", "five_hour_pct": 41.6, "five_hour_reset": now + 7200, "seven_day_pct": 12.0},
                "default": {"status": "OK", "five_hour_pct": 97.0, "seven_day_pct": 50.0},
                "backup": {"status": "OK", "five_hour_pct": 10.0, "seven_day_pct": 10.0},
            }
        ),
        encoding="utf-8",
    )
    env = {"CLAUDE_HUB_SLOT": "p9-1", "CLAUDE_ACCOUNT_PROFILE": "default"}
    line = render_statusline({"session_id": sid}, home=home, env=env, color=False, now=now)
    assert "work ← default" in line
    assert "5h 42%" in line and "↻2h00m" in line
    assert "7d 12%" in line
    assert "2/3 ready" in line and "next backup" in line

    # Claude Code's own rate_limits block wins for the serving account.
    payload = {"session_id": sid, "rate_limits": {"five_hour": {"used_percentage": 55, "resets_at": now + 600}}}
    line2 = render_statusline(payload, home=home, env=env, color=False, now=now)
    assert "5h 55%" in line2 and "↻10m" in line2

    # Unrouted sessions and corrupt files never crash the status line.
    (rdir / "routes.json").write_text("{not json", encoding="utf-8")
    line3 = render_statusline({}, home=home, env={"CLAUDE_ACCOUNT_PROFILE": "backup"}, color=False, now=now)
    assert "backup" in line3 and "(not routed)" in line3


def test_statusline_install_respects_existing_status_lines(isolated_env):
    home = isolated_env["home"]
    work_settings = home / ".claude-work/settings.json"
    data = json.loads(work_settings.read_text(encoding="utf-8"))
    data["statusLine"] = {"type": "command", "command": "~/my-own-statusline.sh"}
    work_settings.write_text(json.dumps(data), encoding="utf-8")
    dirs = [home / ".claude", home / ".claude-work"]

    res = {r["config_dir"]: r["result"] for r in install_statusline(dirs, home=home)}
    assert res[str(home / ".claude")] == "installed"
    assert res[str(home / ".claude-work")].startswith("skipped")
    default_settings = json.loads((home / ".claude/settings.json").read_text(encoding="utf-8"))
    assert is_claude_hub_statusline(default_settings["statusLine"]["command"])
    assert default_settings["model"] == "opus"  # other settings untouched

    again = {r["config_dir"]: r["result"] for r in install_statusline(dirs, home=home)}
    assert again[str(home / ".claude")] == "already installed"

    removed = {r["config_dir"]: r["result"] for r in install_statusline(dirs, home=home, uninstall=True)}
    assert removed[str(home / ".claude")] == "removed"
    assert json.loads(work_settings.read_text(encoding="utf-8"))["statusLine"]["command"] == "~/my-own-statusline.sh"
    assert os.path.exists(home / ".claude/settings.json")


def test_statusline_cli_install_and_run(isolated_env, capsys, monkeypatch):
    home = isolated_env["home"]
    assert main(["statusline", "--install"]) == 0
    out = capsys.readouterr().out
    assert "installed" in out and "Traceback" not in out
    assert main(["statusline", "--install", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res and all(r["result"] == "already installed" for r in res)
    assert main(["statusline", "--install", "--account", "nosuch"]) == 1
    capsys.readouterr()

    monkeypatch.setenv("CLAUDE_ACCOUNT_PROFILE", "work")
    monkeypatch.delenv("CLAUDE_HUB_SLOT", raising=False)
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"session_id": "x"}'))
    assert main(["statusline"]) == 0
    line = capsys.readouterr().out
    assert "work" in line and "(not routed)" in line

    assert main(["statusline", "--uninstall"]) == 0
    capsys.readouterr()
    assert "statusLine" not in json.loads(
        (home / ".claude/settings.json").read_text(encoding="utf-8")
    )


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX listener inheritance")
def test_handover_second_accept_does_not_block(isolated_env):
    import socket

    from claude_hub.router import AuthRouterServer, RouterState

    state = RouterState(
        isolated_env["home"],
        port=0,
        secret="fixture",
        upstream="http://127.0.0.1:1",
        auto_failover=False,
    )
    with (
        AuthRouterServer(("127.0.0.1", 0), state) as old,
        AuthRouterServer(old.server_address, state, inherited_socket=old.socket.dup()) as successor,
        socket.create_connection(old.server_address, timeout=3),
    ):
        assert not old.socket.getblocking() and not successor.socket.getblocking()
        accepted, _ = successor.get_request()
        with accepted:
            assert accepted.getblocking()
            with pytest.raises(BlockingIOError):
                old.get_request()
