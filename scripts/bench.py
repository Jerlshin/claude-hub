"""Comprehensive performance benchmark suite for Claude Hub v1.0.0.

Runs in a throwaway temporary HOME against a local loopback mock upstream so it never
touches real credentials, running sessions, or external APIs. Outputs JSON with `--json`.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import http.server
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tempfile
import threading
import time


class Mock(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        cl = int(self.headers.get("Content-Length", "0") or "0")
        if cl:
            self.rfile.read(cl)
        parts = [
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_b","model":"claude-sonnet-5-6","usage":{"input_tokens":120,"cache_read_input_tokens":1800}}}\n\n',
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":45}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ]
        self.send_response(200)
        self.send_header("Content-Length", str(sum(map(len, parts))))
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("anthropic-ratelimit-unified-status", "allowed")
        self.send_header("anthropic-ratelimit-unified-5h-utilization", "0.15")
        self.send_header("anthropic-ratelimit-unified-7d-utilization", "0.22")
        self.end_headers()
        self.wfile.write(parts[0])
        self.wfile.flush()
        time.sleep(0.01)
        self.wfile.write(parts[1] + parts[2])


def _rss_kib(pid: int) -> int | None:
    try:
        out = subprocess.check_output(["ps", "-p", str(pid), "-o", "rss="], text=True, timeout=3).strip()
        return int(out)
    except Exception:
        return None


def _percentile(vals: list[float], pct: float) -> float:
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * pct / 100.0))))
    return round(s[idx], 2)


def run(home: pathlib.Path, upstream: int) -> dict:
    os.environ.update(
        HOME=str(home),
        USERPROFILE=str(home),
        CLAUDE_HUB_HOME=str(home),
        CLAUDE_HUB_BIN_DIR=str(home / "bin"),
        CLAUDE_HUB_NO_KEYCHAIN="1",
        CLAUDE_HUB_NO_NOTIFY="1",
        CLAUDE_HUB_NO_AUTO_SYNC="1",
        CLAUDE_HUB_ROUTER_PORT="0",
        CLAUDE_HUB_API_BASE=f"http://127.0.0.1:{upstream}",
    )
    from claude_hub.analytics import compute_analytics
    from claude_hub.ledger import database, record_message, upsert_window
    from claude_hub.machine_sync import init_machine_sync, join_machine_sync, pull_sync, push_sync
    from claude_hub.router import ensure_router_secret, start_router_daemon, stop_router_daemon
    from claude_hub.tui import TUI_TABS, TuiState, load_tui_data, render_frame

    exe = pathlib.Path(sys.executable).with_name("claude-hub")
    cmd_prefix = [str(exe)] if exe.is_file() else [sys.executable, "-m", "claude_hub"]

    results: dict = {"cli_ms": {}, "router": {}, "memory_kib": {}, "sqlite": {}, "sync": {}, "tui_ms": {}}

    # 1. Cold CLI startup
    times = []
    for _ in range(10):
        t0 = time.perf_counter()
        subprocess.run([*cmd_prefix, "--version"], check=True, stdout=subprocess.DEVNULL)
        times.append((time.perf_counter() - t0) * 1000.0)
    results["cli_ms"]["version"] = {"p50": round(statistics.median(times), 2), "p95": _percentile(times, 95)}

    for account in ("default", "work", "a", "b", "c", "d"):
        profile = home / (".claude" if account == "default" else ".claude-" + account)
        profile.mkdir(mode=0o700)
        (profile / "oauth_token").write_text("sk-ant-oat01-" + account.ljust(90, "X"))
        (profile / "settings.json").write_text("{}")
    os.environ["CLAUDE_HUB_CLAUDE_BIN"] = sys.executable
    subprocess.run([*cmd_prefix, "init", "--no-clone-tmp"], check=True, stdout=subprocess.DEVNULL)

    for label, args in (
        ("run_dry_run", ["run", "--dry-run", "--json"]),
        ("status_json", ["status", "--json"]),
        ("stats_json", ["stats", "--range", "7d", "--json"]),
    ):
        times = []
        for _ in range(10):
            t0 = time.perf_counter()
            subprocess.run([*cmd_prefix, *args], check=True, stdout=subprocess.DEVNULL)
            times.append((time.perf_counter() - t0) * 1000.0)
        results["cli_ms"][label] = {"p50": round(statistics.median(times), 2), "p95": _percentile(times, 95)}

    # 2. Live Router latency, concurrency, and memory growth
    st = start_router_daemon(home, port=0, auto_failover=False)
    try:
        idle_rss = _rss_kib(st["pid"])
        results["memory_kib"]["router_idle"] = idle_rss
        secret = ensure_router_secret(home)

        for workers in (1, 6):
            for port_kind, port in (("direct", upstream), ("proxy", st["port"])):

                def send(i: int, port: int = port, workers: int = workers):
                    prefix = "" if port == upstream else f"/r/{secret}/default/bench{i % workers}"
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    t0 = time.perf_counter()
                    conn.request(
                        "POST",
                        prefix + "/v1/messages",
                        b'{"model":"claude-sonnet-5-6","stream":true,"messages":[]}',
                        {"Authorization": "Bearer sk-ant-oat01-synthetic", "Connection": "close"},
                    )
                    resp = conn.getresponse()
                    assert resp.status == 200 and resp.read(1)
                    first = time.perf_counter()
                    assert b"message_stop" in resp.read()
                    conn.close()
                    return (first - t0) * 1000.0, (time.perf_counter() - t0) * 1000.0

                with concurrent.futures.ThreadPoolExecutor(workers) as executor:
                    list(executor.map(send, range(6)))
                    rows = list(executor.map(send, range(120)))
                ttfbs = [r[0] for r in rows]
                totals = [r[1] for r in rows]
                results["router"][f"w{workers}_{port_kind}"] = {
                    "ttfb_p50_ms": round(statistics.median(ttfbs), 2),
                    "ttfb_p95_ms": _percentile(ttfbs, 95),
                    "total_p50_ms": round(statistics.median(totals), 2),
                    "total_p95_ms": _percentile(totals, 95),
                }

        # Check proxy overhead delta & post-load RSS
        for w in (1, 6):
            d = results["router"][f"w{w}_direct"]
            p = results["router"][f"w{w}_proxy"]
            results["router"][f"w{w}_proxy_overhead_ms"] = round(p["ttfb_p50_ms"] - d["ttfb_p50_ms"], 2)

        post_rss = _rss_kib(st["pid"])
        results["memory_kib"]["router_post_240_reqs"] = post_rss
        if idle_rss and post_rss:
            results["memory_kib"]["router_delta"] = post_rss - idle_rss
    finally:
        stop_router_daemon(home, drain_timeout=2)

    # 3. SQLite WAL write & analytics read throughput (500 messages)
    now = time.time()
    t0 = time.perf_counter()
    with database(home, write=True) as db:
        for i in range(500):
            record_message(
                db,
                message_id=f"bench-msg-{i}",
                account=("default", "work", "a", "b", "c", "d")[i % 6],
                model=("claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2")[i % 3],
                session=f"sess-{i % 10}",
                project=f"repo-{i % 4}",
                input_tokens=1200,
                output_tokens=400,
                cache_creation_tokens=2000,
                cache_read_tokens=15000,
                cache_5m_tokens=500,
                cache_1h_tokens=1500,
                thinking_tokens=300,
                now=now - (500 - i) * 600,
            )
        for acct in ("default", "work", "a", "b", "c", "d"):
            upsert_window(db, account=acct, name="five_hour", generation="", pct=35.0, resets=now + 7200, seen=now, source="bench")
            upsert_window(db, account=acct, name="seven_day", generation="", pct=40.0, resets=now + 86400 * 3, seen=now, source="bench")
    write_ms = (time.perf_counter() - t0) * 1000.0

    an_times = []
    for _ in range(20):
        t0 = time.perf_counter()
        compute_analytics(home, range_name="all", group_by="account")
        an_times.append((time.perf_counter() - t0) * 1000.0)
    results["sqlite"] = {
        "write_500_msgs_ms": round(write_ms, 2),
        "writes_per_sec": round(500.0 / max(write_ms / 1000.0, 1e-6), 1),
        "analytics_500_msgs_p50_ms": round(statistics.median(an_times), 2),
        "analytics_500_msgs_p95_ms": _percentile(an_times, 95),
    }

    # 4. AES-256-GCM Encrypted Cross-Machine Sync throughput (500 messages)
    sync_dir = home / "sync-store"
    peer_b = home / "peer-b"
    (peer_b / ".claude-shared").mkdir(parents=True)
    init_machine_sync(sync_dir, backend="folder", passphrase="bench-passphrase", home=home)
    join_machine_sync(sync_dir, backend="folder", passphrase="bench-passphrase", home=peer_b)
    t0 = time.perf_counter()
    push_rep = push_sync(home)
    push_ms = (time.perf_counter() - t0) * 1000.0
    t0 = time.perf_counter()
    pull_rep = pull_sync(peer_b)
    pull_ms = (time.perf_counter() - t0) * 1000.0
    results["sync"] = {
        "pushed_ops": push_rep.pushed_ops,
        "push_encrypt_ms": round(push_ms, 2),
        "pulled_ops": pull_rep.pulled_ops,
        "pull_decrypt_merge_ms": round(pull_ms, 2),
    }

    # 5. Real-time WebSocket distributed sync & transactional reservation benchmarks (v1.1.0)
    from claude_hub.cloud_sync import (
        CloudSyncDaemon,
        bootstrap_cloud_sync,
        create_cloud_invite,
        join_cloud_sync,
        notify_sync_daemon,
        release_global_reservation_remote,
        request_global_reservation,
    )
    from claude_hub.ledger import enqueue_outbox
    from claude_hub.paths import machine_id as get_mid

    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from tests.test_distributed_sync import DaemonThread, FullProtocolTestServer

    coord_srv = FullProtocolTestServer(home / "bench-coordinator.sqlite3")
    coord_srv.start()
    peer_c = home / "peer-cloud-b"
    (peer_c / ".claude-shared").mkdir(parents=True, exist_ok=True)
    bootstrap_cloud_sync(coord_srv.url, coord_srv.bootstrap_secret, home=home, auto_start=False)
    inv_c = create_cloud_invite(home=home)
    join_cloud_sync(coord_srv.url, inv_c["invite_code"], home=peer_c, auto_start=False)

    d1 = DaemonThread(home, batch_interval=0.2)
    d2 = DaemonThread(peer_c, batch_interval=0.2)
    d1.start()
    d2.start()
    try:
        # Measure end-to-end event propagation latency (Machine A -> Coordinator -> Machine B SQLite)
        prop_ms: list[float] = []
        gid_bench = "acct_v1_bench000000000001"
        mid_a = get_mid(home)
        b_sent_0 = d1.daemon.bytes_sent
        for i in range(25):
            target_pct = float(10 + i * 2)
            t0 = time.perf_counter()
            with database(home, write=True) as db:
                enqueue_outbox(
                    db,
                    "quota_observation",
                    {
                        "global_account_id": gid_bench,
                        "window_name": "five_hour",
                        "pct": target_pct,
                        "resets_at": now + 7200.0,
                        "status": "allowed",
                        "observed_at": time.time() + i * 0.01,
                        "source_machine": mid_a,
                    },
                    urgency="immediate",
                )
            notify_sync_daemon(home)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with database(peer_c, write=False) as db2:
                    row = db2.execute(
                        "SELECT pct FROM global_windows WHERE global_account_id=? AND window_name='five_hour'",
                        (gid_bench,),
                    ).fetchone()
                    if row and float(row["pct"]) >= target_pct:
                        break
                time.sleep(0.002)
            prop_ms.append((time.perf_counter() - t0) * 1000.0)

        bytes_per_event = round((d1.daemon.bytes_sent - b_sent_0) / 25.0, 1)

        # Measure transactional reservation + release coordination latency
        res_ms: list[float] = []
        for i in range(25):
            t0 = time.perf_counter()
            r = request_global_reservation(
                home,
                idempotency_key=f"bench-res-{i}",
                candidates=[
                    {
                        "global_account_id": gid_bench,
                        "local_profile": "default",
                        "score": 40.0,
                        "base_threshold": 96.0,
                        "dynamic_margin": True,
                        "priority": 1,
                    }
                ],
                estimated_cost_pct=2.0,
                ttl_s=30.0,
            )
            res_ms.append((time.perf_counter() - t0) * 1000.0)
            if r and r.get("granted") and r.get("reservation"):
                release_global_reservation_remote(
                    home,
                    r["reservation"]["reservation_id"],
                    r["reservation"]["fencing_token"],
                )

        # Measure standalone sync daemon RSS memory
        proc_d = subprocess.Popen(
            [sys.executable, "-m", "claude_hub.cloud_sync", "--home", str(peer_c)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.5)
        sync_daemon_rss = _rss_kib(proc_d.pid)
        proc_d.terminate()
        with contextlib.suppress(Exception):
            proc_d.wait(timeout=3)

        results["cloud_sync"] = {
            "event_propagation_p50_ms": round(statistics.median(prop_ms), 2),
            "event_propagation_p95_ms": _percentile(prop_ms, 95),
            "reservation_rtt_p50_ms": round(statistics.median(res_ms), 2),
            "reservation_rtt_p95_ms": _percentile(res_ms, 95),
            "avg_bytes_per_event": bytes_per_event,
            "sync_daemon_rss_kib": sync_daemon_rss,
            "coordinator_ws_in": coord_srv.emu.ws_msgs_in,
            "coordinator_sql_writes": coord_srv.emu.sql_writes,
            "free_tier_headroom_note": "25 events + 25 reservations = ~3 billable reqs (0.003% of 100k/day Free limit)",
        }
        # Avoid unused import lint warning
        _ = CloudSyncDaemon
    finally:
        d1.stop()
        d2.stop()
        coord_srv.stop()

    # 6. TUI data load + 6-tab frame render latency
    t0 = time.perf_counter()
    tdata = load_tui_data(home, range_name="all", group_by="account")
    load_ms = (time.perf_counter() - t0) * 1000.0
    frame_times = []
    for _ in range(10):
        for tab in range(len(TUI_TABS)):
            st_ui = TuiState(tab=tab)
            t0 = time.perf_counter()
            render_frame(st_ui, tdata, width=120, height=36, color=True)
            frame_times.append((time.perf_counter() - t0) * 1000.0)
    results["tui_ms"] = {
        "load_snapshot_ms": round(load_ms, 2),
        "render_frame_p50_ms": round(statistics.median(frame_times), 2),
        "render_frame_p95_ms": _percentile(frame_times, 95),
    }

    return results


if __name__ == "__main__":
    as_json = "--json" in sys.argv
    http.server.ThreadingHTTPServer.request_queue_size = 64
    with (
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server,
        tempfile.TemporaryDirectory() as tmp,
    ):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        res = run(pathlib.Path(tmp), server.server_port)
        server.shutdown()
    if as_json:
        print(json.dumps(res, indent=2))
    else:
        print(json.dumps(res, indent=2))
