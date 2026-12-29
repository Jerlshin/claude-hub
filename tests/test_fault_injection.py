"""Adversarial fault-injection, resilience, concurrency, and v0.4/v0.5 migration/rollback tests."""

from __future__ import annotations

import contextlib
import http.client
import http.server
import json
import socket
import socketserver
import sqlite3
import threading
import time

import pytest

from claude_hub.analytics import compute_analytics
from claude_hub.auth import audit_all_accounts_auth, save_account_token, token_fingerprint
from claude_hub.compat import pid_alive, terminate_process
from claude_hub.doctor import run_doctor
from claude_hub.errors import SyncCryptoError
from claude_hub.ledger import (
    SCHEMA_VERSION,
    acquire_lease,
    database,
    db_integrity_check,
    event,
    record_message,
    record_switch_event,
    rollback_v2_to_v1,
    upsert_window,
)
from claude_hub.ledger import database_path as ledger_path
from claude_hub.machine_sync import (
    init_machine_sync,
    join_machine_sync,
    pull_sync,
    push_sync,
    sync_now,
)
from claude_hub.router import (
    RouterState,
    ensure_router_running,
    ensure_router_secret,
    router_request,
    start_router_daemon,
    stop_router_daemon,
)
from claude_hub.scheduler import decide_schedule
from claude_hub.sync import sync_all


def _token(home, name: str) -> str:
    d = home / (".claude" if name == "default" else f".claude-{name}")
    return (d / "oauth_token").read_text(encoding="utf-8").strip()


def _acct_for_token(token: str) -> str:
    if "test-default-" in token:
        return "default"
    if "test-work-" in token:
        return "work"
    if "test-limited-" in token:
        return "backup"
    if "rotated-default-" in token:
        return "default"
    return "unknown"


def _post_router(port: int, secret: str, acct: str, slot: str, token: str, sid: str, model: str = "claude-opus-5-6"):
    body = json.dumps({"model": model, "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15.0)
    try:
        conn.request(
            "POST",
            f"/r/{secret}/{acct}/{slot}/v1/messages",
            body=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Claude-Code-Session-Id": sid,
            },
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        return resp.status, raw
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Partial/truncated SSE stream MUST NEVER be blindly replayed
# ---------------------------------------------------------------------------


def test_truncated_sse_stream_is_never_replayed(isolated_env):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    calls: list[str] = []

    class TruncatingHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            cl = int(self.headers.get("Content-Length", "0") or "0")
            if cl:
                self.rfile.read(cl)
            tok = self.headers.get("Authorization", "").split(" ", 1)[-1]
            calls.append(_acct_for_token(tok))
            # Send 200 headers + 1 partial SSE chunk, then abruptly sever the TCP socket mid-stream!
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_trunc","model":"claude-opus-5-6","usage":{"input_tokens":10}}}\n\n'
            self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.flush()
            self.close_connection = True

    class Srv(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", int(self.server_address[1])

    srv = Srv(("127.0.0.1", 0), TruncatingHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{srv.server_address[1]}")
        secret = ensure_router_secret(home)
        with contextlib.suppress(http.client.HTTPException, OSError):
            _post_router(st["port"], secret, "default", "p1-trunc", _token(home, "default"), sid)
        time.sleep(0.3)
        # Critical invariant: upstream received EXACTLY ONE POST (zero blind replay after headers/bytes!)
        assert len(calls) == 1, f"Ambiguous POST was replayed! calls={calls}"
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


# ---------------------------------------------------------------------------
# 2. Pre-send network failure vs quota failure separation
# ---------------------------------------------------------------------------


def test_presend_network_failure_does_not_mark_account_quota_limited(isolated_env):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]
    # Grab an unused ephemeral port and immediately close it so connect() gets ECONNREFUSED
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    dead_port = s.getsockname()[1]
    s.close()

    st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{dead_port}")
    try:
        secret = ensure_router_secret(home)
        code, _ = _post_router(st["port"], secret, "default", "p1-net", _token(home, "default"), sid)
        assert code == 502
        time.sleep(0.2)
        with database(home, write=False) as db:
            evs = [dict(r) for r in db.execute("SELECT outcome, reason FROM events ORDER BY id DESC LIMIT 10")]
            wins = [dict(r) for r in db.execute("SELECT account, name, pct, status FROM windows WHERE account='default'")]
        assert any(e["outcome"] == "network" for e in evs), evs
        # Must NOT have falsely marked default quota-limited!
        assert not any(w["status"] == "rejected" for w in wins), wins
    finally:
        stop_router_daemon(home, drain_timeout=0)


# ---------------------------------------------------------------------------
# 3. Mid-session 401 revocation failover + token rotation recovery
# ---------------------------------------------------------------------------


def test_mid_session_401_revocation_failover_and_rotation_recovery(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    sid = isolated_env["session_id"]
    revoked_tokens = {_token(home, "default")}
    seen_accts: list[str] = []

    class AuthHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            cl = int(self.headers.get("Content-Length", "0") or "0")
            if cl:
                self.rfile.read(cl)
            tok = self.headers.get("Authorization", "").split(" ", 1)[-1]
            acct = _acct_for_token(tok)
            seen_accts.append(acct)
            if tok in revoked_tokens:
                body = json.dumps({"type": "error", "error": {"type": "authentication_error", "message": "OAuth token has been revoked"}}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            payload = json.dumps({"id": f"msg_{acct}", "type": "message", "model": "claude-opus-5-6", "usage": {"input_tokens": 5, "output_tokens": 3}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("anthropic-ratelimit-unified-status", "allowed")
            self.send_header("anthropic-ratelimit-unified-5h-utilization", "0.10")
            self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.10")
            self.end_headers()
            self.wfile.write(payload)

    class Srv(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", int(self.server_address[1])

    srv = Srv(("127.0.0.1", 0), AuthHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        st = start_router_daemon(home, port=0, auto_failover=True, upstream=f"http://127.0.0.1:{srv.server_address[1]}")
        secret = ensure_router_secret(home)
        code, body = _post_router(st["port"], secret, "default", "p1-auth", _token(home, "default"), sid)
        assert code == 200 and ('"msg_work"' in body or '"msg_backup"' in body)
        assert seen_accts[0] == "default" and len(seen_accts) == 2 and seen_accts[1] != "default"

        # Revoked default must be excluded by scheduler until rotated
        d_only = [a for a in reg["accounts"] if a["name"] == "default"]
        assert decide_schedule(d_only, home).selected is None

        # Rotate default token -> auth block cleared immediately -> default becomes eligible again!
        new_tok = "sk-ant-oat01-rotated-default-" + "R" * 78
        save_account_token(reg, "default", new_tok, home=home)
        assert decide_schedule(d_only, home).selected == "default"
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


# ---------------------------------------------------------------------------
# 4. Router crash (SIGKILL) + automatic recovery preserving pinned routes
# ---------------------------------------------------------------------------


def test_router_crash_recovery_preserves_port_secret_and_routes(isolated_env, monkeypatch):
    home = isolated_env["home"]
    sid = isolated_env["session_id"]

    class OkHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            cl = int(self.headers.get("Content-Length", "0") or "0")
            if cl:
                self.rfile.read(cl)
            tok = self.headers.get("Authorization", "").split(" ", 1)[-1]
            acct = _acct_for_token(tok)
            body = json.dumps({"acct": acct}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Srv(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def server_bind(self):
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", int(self.server_address[1])

    srv = Srv(("127.0.0.1", 0), OkHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("CLAUDE_HUB_API_BASE", f"http://127.0.0.1:{srv.server_address[1]}")
    try:
        st1 = start_router_daemon(home, port=0, auto_failover=False, upstream=f"http://127.0.0.1:{srv.server_address[1]}")
        old_pid, port = st1["pid"], st1["port"]
        # Clear isolated_env's CLAUDE_HUB_ROUTER_PORT=0 so crash recovery reuses persisted config.json port
        monkeypatch.delenv("CLAUDE_HUB_ROUTER_PORT", raising=False)
        secret = ensure_router_secret(home)

        # Register & pin session to `work`
        code, body = _post_router(port, secret, "default", "p1-crash", _token(home, "default"), sid)
        assert code == 200 and '"default"' in body
        router_request(home, "POST", "/_hub/switch", {"session_id": sid, "to_account": "work"})
        code2, body2 = _post_router(port, secret, "default", "p1-crash", _token(home, "default"), sid)
        assert code2 == 200 and '"work"' in body2

        # Hard-crash the router (SIGKILL / TerminateProcess)
        terminate_process(old_pid, force=True)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and pid_alive(old_pid):
            time.sleep(0.05)
        assert not pid_alive(old_pid)

        # Automatic recovery via ensure_router_running
        st2 = ensure_router_running(home)
        assert st2["running"] is True
        assert st2["pid"] != old_pid
        assert st2["port"] == port
        assert ensure_router_secret(home) == secret

        # Session MUST still route to `work` after crash recovery!
        code3, body3 = _post_router(port, secret, "default", "p1-crash", _token(home, "default"), sid)
        assert code3 == 200 and '"work"' in body3
    finally:
        stop_router_daemon(home, drain_timeout=0)
        srv.shutdown()


# ---------------------------------------------------------------------------
# 5. All-accounts exhausted -> automatic recovery after reset timestamp
# ---------------------------------------------------------------------------


def test_all_accounts_exhausted_recovers_after_reset(isolated_env):
    import pathlib

    home = isolated_env["home"]
    reg = isolated_env["reg"]
    t0 = time.time()
    with database(home, write=True) as db:
        for idx, acc in enumerate(reg["accounts"]):
            fp = token_fingerprint(pathlib.Path(acc["config_dir"]))
            upsert_window(
                db,
                account=acc["name"],
                name="five_hour",
                generation=fp,
                pct=100.0,
                resets=t0 + 60.0 + idx * 30.0,
                seen=t0,
                source="test",
                status="rejected",
            )
    d1 = decide_schedule(reg["accounts"], home, now=t0 + 10.0)
    assert d1.selected is None
    assert d1.ready_at == pytest.approx(t0 + 60.0)

    # Advance past earliest reset -> first account immediately becomes eligible again!
    d2 = decide_schedule(reg["accounts"], home, now=t0 + 65.0)
    assert d2.selected == reg["accounts"][0]["name"]


# ---------------------------------------------------------------------------
# 6. Sleep/wake clock-jump detection
# ---------------------------------------------------------------------------


def test_sleep_wake_clock_jump_clears_stale_circuits(isolated_env):
    home = isolated_env["home"]
    rs = RouterState(home, port=0, secret="s", upstream="http://127.0.0.1:1", auto_failover=True)
    # Trip the circuit breaker at t=1000
    rs.circuits.record_failure("default", now=1000.0, weight=5)
    st_before, _, _ = rs.circuits.get("default", now=1005.0)
    assert st_before == "OPEN"
    # Simulate 2-hour laptop sleep (wall clock jumps +7200s while monotonic jumps +1s)
    rs._last_wall = 1000.0
    rs._last_mono = 100.0
    jumped = rs.check_sleep_wake(now_wall=8200.0, now_mono=101.0)
    assert jumped is True
    st_after, _, _ = rs.circuits.get("default", now=8200.0)
    assert st_after == "CLOSED"


# ---------------------------------------------------------------------------
# 7. SQLite WAL concurrent multi-thread stress
# ---------------------------------------------------------------------------


def test_sqlite_wal_concurrent_stress_integrity(isolated_env):
    home = isolated_env["home"]
    errors: list[Exception] = []
    now = time.time()

    def worker(tid: int):
        try:
            for i in range(25):
                with database(home, write=True) as db:
                    record_message(
                        db,
                        message_id=f"stress-{tid}-{i}",
                        account="default" if tid % 2 == 0 else "work",
                        model="claude-sonnet-5-6",
                        session=f"sess-{tid}",
                        project="stress-repo",
                        input_tokens=100,
                        output_tokens=50,
                        now=now + i * 0.01,
                    )
                    upsert_window(
                        db,
                        account="default" if tid % 2 == 0 else "work",
                        name="five_hour",
                        generation="g1",
                        pct=float(i),
                        resets=now + 3600,
                        seen=now + i,
                        source="stress",
                    )
                    acquire_lease(db, account="default", ttl=10.0, session=f"sess-{tid}", now=now)
                    if i % 10 == 0:
                        record_switch_event(
                            db,
                            from_account="default",
                            to_account="work",
                            session=f"sess-{tid}",
                            trigger="stress",
                            at=now + i,
                        )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    ok, msg = db_integrity_check(home)
    assert ok, msg
    with database(home, write=False) as db:
        cnt = db.execute("SELECT count(*) FROM messages").fetchone()[0]
    assert cnt == 8 * 25


# ---------------------------------------------------------------------------
# 8. Cross-machine sync: offline divergence, transcript conflict, tamper rejection
# ---------------------------------------------------------------------------


def test_cross_machine_sync_offline_conflict_and_tamper(tmp_path):
    store = tmp_path / "sync-store"
    home_a = tmp_path / "mac"
    home_b = tmp_path / "win"
    for h in (home_a, home_b):
        (h / ".claude-shared/projects/repo1").mkdir(parents=True)

    init_machine_sync(store, backend="folder", passphrase="shared-sync-secret", include_transcripts=True, home=home_a)
    join_machine_sync(store, backend="folder", passphrase="shared-sync-secret", include_transcripts=True, home=home_b)

    now = time.time()
    # Both machines operate offline and edit the same transcript divergently
    (home_a / ".claude-shared/projects/repo1/aaaa1111.jsonl").write_text('{"turn":1,"from":"mac"}\n', encoding="utf-8")
    (home_b / ".claude-shared/projects/repo1/aaaa1111.jsonl").write_text('{"turn":1,"from":"win"}\n', encoding="utf-8")

    with database(home_a, write=True) as db:
        record_message(db, message_id="m-mac-1", account="default", model="claude-opus-5-6", session="s1", project="repo1", input_tokens=500, output_tokens=200, now=now)
        event(db, "response", account="default", model="claude-opus-5-6", first_ms=300.0, now=now)
    with database(home_b, write=True) as db:
        record_message(db, message_id="m-win-1", account="work", model="claude-sonnet-5-6", session="s2", project="repo1", input_tokens=700, output_tokens=300, now=now + 5)
        event(db, "response", account="work", model="claude-sonnet-5-6", first_ms=250.0, now=now + 5)

    # Both reconnect and sync
    push_sync(home_a)
    sync_now(home_b)
    pull_sync(home_a)

    # Identical global analytics across both machines!
    an_a = compute_analytics(home_a, range_name="all", group_by="account")
    an_b = compute_analytics(home_b, range_name="all", group_by="account")
    assert an_a["totals"]["total_tokens"] == an_b["totals"]["total_tokens"] == 1700
    assert an_a["totals"]["responses"] == an_b["totals"]["responses"] == 2
    assert an_a["totals"]["estimated_api_cost_usd"] == pytest.approx(an_b["totals"]["estimated_api_cost_usd"])

    # Divergent transcript preserved safely via non-destructive conflict copy!
    conflicts_a = list((home_a / ".claude-shared/projects/repo1").glob("aaaa1111.conflict-*.jsonl"))
    conflicts_b = list((home_b / ".claude-shared/projects/repo1").glob("aaaa1111.conflict-*.jsonl"))
    assert len(conflicts_a) == 1 and len(conflicts_b) == 1

    # Tampering with an encrypted segment MUST fail authentication
    segs = list((store / "peers").glob("*/seg-*.enc"))
    assert segs
    raw = bytearray(segs[0].read_bytes())
    raw[-1] ^= 0xFF
    segs[0].write_bytes(bytes(raw))
    # Fresh peer C trying to pull tampered segment gets warning / crypto error
    home_c = tmp_path / "linux"
    (home_c / ".claude-shared").mkdir(parents=True)
    join_machine_sync(store, backend="folder", passphrase="shared-sync-secret", home=home_c)
    rep_c = pull_sync(home_c)
    assert any("authentication failed" in w or "decryption" in w for w in rep_c.warnings), rep_c.warnings

    # Wrong passphrase rejected cleanly
    home_d = tmp_path / "badkey"
    (home_d / ".claude-shared").mkdir(parents=True)
    with pytest.raises(SyncCryptoError):
        join_machine_sync(store, backend="folder", passphrase="wrong-password", home=home_d)


# ---------------------------------------------------------------------------
# 9. Cross-account credential contamination detected by doctor + auth audit
# ---------------------------------------------------------------------------


def test_credential_contamination_flagged_by_doctor(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    # Simulate user accidentally copying default's token into work
    dup_tok = (home / ".claude/oauth_token").read_text(encoding="utf-8")
    (home / ".claude-work/oauth_token").write_text(dup_tok, encoding="utf-8")

    health, contam = audit_all_accounts_auth(reg, home=home)
    assert any(c["kind"] == "duplicate_token" for c in contam)
    assert any(h.state == "CONTAMINATED" for h in health)

    rep = run_doctor(reg, home=home)
    assert any(c.category == "auth" and c.level == "FAIL" and "contamination" in c.message.lower() for c in rep.checks)


# ---------------------------------------------------------------------------
# 10. Lossless v0.5.0 SQLite v1 -> v1.0.0 v2 migration AND rollback + v0.4.0 upgrade
# ---------------------------------------------------------------------------


def test_v050_sqlite_v1_migration_and_rollback(tmp_path):
    home = tmp_path / "upgrade_v05"
    lp = ledger_path(home)
    lp.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()

    # Create exact v0.5.0 Schema v1 SQLite database
    conn = sqlite3.connect(lp)
    conn.executescript(
        """
        CREATE TABLE windows(account TEXT,name TEXT,generation TEXT,pct REAL,resets REAL,
            seen REAL,source TEXT,delta REAL,unavailable INTEGER,PRIMARY KEY(account,name,generation));
        CREATE TABLE events(id INTEGER PRIMARY KEY,at REAL,outcome TEXT,account TEXT,model TEXT,
            session TEXT,project TEXT,reason TEXT,first_ms REAL,total_ms REAL,attempts INTEGER,
            delivered INTEGER,acceptance TEXT);
        CREATE TABLE messages(key TEXT PRIMARY KEY,at REAL,account TEXT,model TEXT,session TEXT,
            project TEXT,input INTEGER,output INTEGER,creation INTEGER,reads INTEGER);
        CREATE TABLE offsets(path TEXT PRIMARY KEY,offset INTEGER,inode INTEGER);
        CREATE TABLE leases(id TEXT PRIMARY KEY,account TEXT,until REAL);
        """
    )
    conn.execute(
        "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("v1-msg-key", now - 600, "work", "claude-sonnet-4-6", "sid-v1", "proj", 100, 40, 20, 300),
    )
    conn.execute(
        "INSERT INTO windows VALUES(?,?,?,?,?,?,?,?,?)",
        ("work", "five_hour", "gen1", 55.0, now + 3600, now - 60, "statusline", 0.0, 0),
    )
    conn.execute(
        "INSERT INTO events(at,outcome,account,model,session) VALUES(?,?,?,?,?)",
        (now - 600, "completed", "work", "claude-sonnet-4-6", "sid-v1"),
    )
    conn.commit()
    conn.close()

    # Open with v1.1.0 -> auto-migrates v1 -> v2 -> v3 and preserves v1 backup
    with database(home, write=True) as db:
        ver = int(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
        assert ver == SCHEMA_VERSION == 3
        row = db.execute("SELECT * FROM messages WHERE key='v1-msg-key'").fetchone()
        assert row["input"] == 100 and row["output"] == 40 and row["reads"] == 300
        wrow = db.execute("SELECT pct FROM windows WHERE account='work' AND name='five_hour'").fetchone()
        assert wrow["pct"] == 55.0
    assert (lp.parent / "activity.sqlite3.v1.bak").is_file()

    # Rollback cleanly restores v1 database!
    assert rollback_v2_to_v1(home) == lp
    conn2 = sqlite3.connect(lp)
    tables = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "meta" not in tables and "messages" in tables
    assert conn2.execute("SELECT input FROM messages WHERE key='v1-msg-key'").fetchone()[0] == 100
    conn2.close()


def test_v040_upgrade_without_sqlite_migrates_cleanly(isolated_env):
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    # Simulate a v0.4.0 installation: remove local/ SQLite ledger, leave legacy .usage-cache.json
    lp = ledger_path(home)
    if lp.exists():
        lp.unlink()
    (home / ".claude-shared/.usage-cache.json").write_text(
        json.dumps({"default": {"status": "OK", "five_hour_pct": 25.0, "seven_day_pct": 10.0, "checked_at": time.time()}}),
        encoding="utf-8",
    )
    sync_all(reg, home=home)
    rep = run_doctor(reg, home=home)
    assert rep.failures == 0, [c for c in rep.checks if c.level == "FAIL"]
    ok, _ = db_integrity_check(home)
    assert ok is True
