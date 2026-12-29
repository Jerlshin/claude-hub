"""Comprehensive v1.0 router tests: SSE usage tap, Fable isolation, thinking continuity, circuits, unpin."""

from __future__ import annotations

import http.client
import http.server
import json
import threading
import time

from claude_hub.ledger import database
from claude_hub.router import (
    CircuitTracker,
    _SSEUsageTap,
    ensure_router_secret,
    router_request,
    start_router_daemon,
    stop_router_daemon,
)


def _post_json(
    port: int,
    secret: str,
    account: str,
    slot: str,
    token: str,
    sid: str,
    payload: dict,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, str, dict[str, str]]:
    raw = json.dumps(payload).encode("utf-8")
    hdrs = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Content-Length": str(len(raw)),
        "X-Claude-Code-Session-Id": sid,
        "Connection": "close",
    }
    if extra_headers:
        hdrs.update(extra_headers)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", f"/r/{secret}/{account}/{slot}/v1/messages", body=raw, headers=hdrs)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        return resp.status, body, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


def test_sse_usage_tap_captures_tokens_cache_and_thinking(isolated_env) -> None:
    home = isolated_env["home"]
    sid = isolated_env["session_id"]

    class SSEUpstream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            events = [
                'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_sse_001","model":"claude-opus-5-6","usage":{"input_tokens":420,"cache_creation_input_tokens":1500,"cache_read_input_tokens":8000,"cache_creation":{"ephemeral_5m_input_tokens":0,"ephemeral_1h_input_tokens":1500},"output_tokens":1}}}\n\n',
                'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}\n\n',
                'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":125,"output_tokens_details":{"thinking_tokens":45}}}\n\n',
                'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ]
            raw = "".join(events).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("anthropic-ratelimit-unified-5h-utilization", "0.12")
            self.send_header("anthropic-ratelimit-unified-5h-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-5h-reset", str(int(time.time() + 14400)))
            self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.33")
            self.send_header("anthropic-ratelimit-unified-7d-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-7d-reset", str(int(time.time() + 400000)))
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SSEUpstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st = start_router_daemon(home, port=0, upstream=f"http://127.0.0.1:{srv.server_port}")
        code, body, _ = _post_json(
            st["port"],
            ensure_router_secret(home),
            "default",
            "s-sse",
            "sk-ant-oat01-test-default",
            sid,
            {"model": "claude-opus-5-6", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            extra_headers={
                "X-Claude-Code-Request-Class": "main",
                "X-Claude-Code-Prompt-Id": "prompt-123",
            },
        )
        assert code == 200 and "message_stop" in body

        # Wait briefly for SQLite write to commit
        row = None
        for _ in range(50):
            with database(home) as db:
                row = db.execute("SELECT * FROM messages WHERE account='default'").fetchone()
            if row is not None:
                break
            time.sleep(0.05)
        assert row is not None
        assert row["model"] == "claude-opus-5-6"
        assert row["input"] == 420
        assert row["output"] == 125
        assert row["cache_1h"] == 1500
        assert row["reads"] == 8000
        assert row["thinking"] == 45
        assert row["cost_usd"] is not None and row["cost_usd"] > 0
        assert row["source"] == "router-sse"

        with database(home) as db:
            ev = db.execute("SELECT * FROM events WHERE session=? ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
            assert ev is not None
            assert ev["request_class"] == "main"
            assert ev["prompt_id"] == "prompt-123"
            assert ev["thinking_continuity"] == "verbatim"
    finally:
        stop_router_daemon(home)
        srv.shutdown()
        srv.server_close()


def test_fable_ineligible_fails_over_without_poisoning_opus(isolated_env) -> None:
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    seen_calls: list[tuple[str, str]] = []

    class FableGateUpstream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            jb = json.loads(raw)
            model = jb.get("model", "")
            auth = self.headers.get("Authorization", "")
            acct = "work" if "work" in auth else ("backup" if "backup" in auth else "default")
            seen_calls.append((acct, model))

            if model == "claude-fable-5-2" and acct == "default":
                err = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "Fable 5.2 requires usage credits."}}).encode()
                self.send_response(429)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.send_header("x-should-retry", "false")
                self.send_header("anthropic-ratelimit-unified-credits-exhausted-included", "false")
                self.send_header("anthropic-ratelimit-unified-credits-can-purchase", "true")
                self.send_header("anthropic-ratelimit-unified-overage-disabled-reason", "org_level_disabled")
                self.end_headers()
                self.wfile.write(err)
                return

            ok = json.dumps({"id": f"msg_{len(seen_calls)}", "model": model, "content": [{"type": "text", "text": f"served_by_{acct}"}], "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.send_header("anthropic-ratelimit-unified-5h-utilization", "0.10")
            self.send_header("anthropic-ratelimit-unified-5h-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.20")
            self.send_header("anthropic-ratelimit-unified-7d-status", "allowed")
            if model == "claude-fable-5-2":
                self.send_header("anthropic-ratelimit-unified-7d_oi-utilization", "0.05")
                self.send_header("anthropic-ratelimit-unified-7d_oi-status", "allowed")
            self.end_headers()
            self.wfile.write(ok)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FableGateUpstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st = start_router_daemon(home, port=0, upstream=f"http://127.0.0.1:{srv.server_port}")
        sec = ensure_router_secret(home)

        # Fable on `default` gets 429 credit-gate -> router fails over seamlessly to `work` (200!)
        code, body, _ = _post_json(
            st["port"], sec, "default", "s-fable", "sk-ant-oat01-test-default", sid,
            {"model": "claude-fable-5-2", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert code == 200
        assert "served_by_work" in body or "served_by_backup" in body
        assert ("default", "claude-fable-5-2") in seen_calls

        # Meanwhile a NEW Opus session on `default` is NOT poisoned and serves 200 directly on `default`!
        sid_opus = "22222222-2222-4222-8222-222222222222"
        code2, body2, _ = _post_json(
            st["port"], sec, "default", "s-opus", "sk-ant-oat01-test-default", sid_opus,
            {"model": "claude-opus-5-6", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert code2 == 200 and "served_by_default" in body2

        # Flush and confirm SQLite recorded default's fable plan_ineligible separately
        time.sleep(0.7)
        with database(home) as db:
            cap = db.execute(
                "SELECT state FROM model_capabilities WHERE account='default' AND model_family='fable'"
            ).fetchone()
            assert cap is not None and cap["state"] == "plan_ineligible"
    finally:
        stop_router_daemon(home)
        srv.shutdown()
        srv.server_close()


def test_cross_account_thinking_signature_fallback_and_unpin(isolated_env) -> None:
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    attempts: list[dict] = []

    class SigStrictUpstream(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            jb = json.loads(raw)
            beta = self.headers.get("anthropic-beta", "")
            has_thinking = any(
                b.get("type") == "thinking"
                for m in jb.get("messages", [])
                if isinstance(m.get("content"), list)
                for b in m["content"]
            )
            attempts.append({"beta": beta, "has_thinking": has_thinking, "thinking_cfg": jb.get("thinking")})

            # Reject verbatim thinking block on switched account; accept once stripped (simulate older model that rejects binding beta too)
            if has_thinking and "thinking-binding-controls-2026-08-01" not in beta:
                err = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "Invalid signature in thinking block: bound to a different conversation"}}).encode()
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return

            if has_thinking and "thinking-binding-controls-2026-08-01" in beta:
                # Succeed via official Anthropic thinking-binding-controls drop_block!
                ok = json.dumps({
                    "id": "msg_recovered",
                    "model": "claude-opus-5-6",
                    "input_transformations": [{"type": "thinking_dropped", "reason": "organization_binding_mismatch"}],
                    "content": [{"type": "text", "text": "recovered_ok"}],
                    "usage": {"input_tokens": 50, "output_tokens": 12},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(ok)))
                self.end_headers()
                self.wfile.write(ok)
                return

            ok = json.dumps({"id": "msg_plain", "model": "claude-opus-5-6", "content": [{"type": "text", "text": "plain_ok"}], "usage": {"input_tokens": 10, "output_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(ok)))
            self.end_headers()
            self.wfile.write(ok)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SigStrictUpstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st = start_router_daemon(home, port=0, upstream=f"http://127.0.0.1:{srv.server_port}")
        sec = ensure_router_secret(home)

        # Register slot and switch it to `work`
        router_request(home, "POST", "/_hub/register", {"slot": "s-sig", "initial_account": "default", "session_id": sid, "pooled": True})
        sw = router_request(home, "POST", "/_hub/switch", {"slot": "s-sig", "session_id": sid, "to_account": "work"})
        assert sw["ok"] is True

        # Unpin returns session to automatic rotation
        un = router_request(home, "POST", "/_hub/switch", {"slot": "s-sig", "session_id": sid, "unpin": True})
        assert un["ok"] is True and un["unpinned"] is True

        # Send request carrying historical thinking block -> verbatim 400 -> automatic api_drop_block 200!
        payload = {
            "model": "claude-opus-5-6",
            "thinking": {"type": "adaptive"},
            "messages": [
                {"role": "user", "content": "Step 1"},
                {"role": "assistant", "content": [{"type": "thinking", "thinking": "...", "signature": "sig_org1"}, {"type": "text", "text": "Done 1"}]},
                {"role": "user", "content": "Step 2"},
            ],
        }
        code, body, _ = _post_json(st["port"], sec, "default", "s-sig", "sk-ant-oat01-test-default", sid, payload)
        assert code == 200 and "recovered_ok" in body
        assert len(attempts) == 2
        assert "thinking-binding-controls-2026-08-01" in attempts[1]["beta"]

        # Next turn uses cached fallback directly without a wasted 400!
        code2, body2, _ = _post_json(st["port"], sec, "default", "s-sig", "sk-ant-oat01-test-default", sid, payload)
        assert code2 == 200 and len(attempts) == 3
    finally:
        stop_router_daemon(home)
        srv.shutdown()
        srv.server_close()


def test_circuit_breaker_and_sse_unit() -> None:
    cb = CircuitTracker()
    now = 1_800_000_000.0
    assert cb.get("a", now=now)[0] == "CLOSED"
    cb.record_failure("a", now=now)
    cb.record_failure("a", now=now)
    assert cb.get("a", now=now)[0] == "CLOSED"
    state, until = cb.record_failure("a", now=now)
    assert state == "OPEN" and until is not None and until > now
    assert cb.get("a", now=now + 1)[0] == "OPEN"
    assert cb.get("a", now=until + 1)[0] == "HALF_OPEN"
    cb.record_success("a")
    assert cb.get("a", now=until + 2)[0] == "CLOSED"

    tap = _SSEUsageTap()
    tap.feed_chunk(b'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-5-6","usage":{"input_tokens":100}}}\n\n')
    tap.feed_chunk(b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":55}}\n\nevent: message_stop\ndata: {"type":"message_stop"}\n\n')
    assert tap.message_id == "m1" and tap.model == "claude-sonnet-5-6"
    assert tap.input_tokens == 100 and tap.output_tokens == 55 and tap.stream_complete


def test_gzip_compressed_sse_stream_captures_usage() -> None:
    import zlib

    from claude_hub.router import _make_stream_decompressor

    raw = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"id":"msg_gz","model":"claude-opus-5-6",'
        b'"usage":{"input_tokens":22,"cache_read_input_tokens":5000,'
        b'"cache_creation":{"ephemeral_5m_input_tokens":100,"ephemeral_1h_input_tokens":300}}}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        b'"usage":{"output_tokens":77,"output_tokens_details":{"thinking_tokens":40}}}\n\n'
        b"event: message_stop\n"
        b'data: {"type":"message_stop"}\n\n'
    )
    comp = zlib.compressobj(6, zlib.DEFLATED, zlib.MAX_WBITS | 16)
    gz = comp.compress(raw) + comp.flush()
    decomp = _make_stream_decompressor("gzip")
    assert decomp is not None
    tap = _SSEUsageTap()
    for i in range(0, len(gz), 13):
        out = decomp(gz[i : i + 13])
        if out:
            tap.feed_chunk(out)
    assert tap.message_id == "msg_gz"
    assert tap.input_tokens == 22
    assert tap.output_tokens == 77
    assert tap.cache_5m_tokens == 100
    assert tap.cache_1h_tokens == 300
    assert tap.cache_read_tokens == 5000
    assert tap.thinking_tokens == 40
    assert tap.stream_complete is True
