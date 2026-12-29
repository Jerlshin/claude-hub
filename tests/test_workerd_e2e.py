"""End-to-end Python <-> real Cloudflare `workerd` TypeScript Durable Object integration test.

Automatically runs whenever `cloud/node_modules/.bin/wrangler` is available locally or in CI,
verifying the compiled `cloud/src/coordinator.ts` SQLite Durable Object + WebSocket Hibernation
API against real Python `CloudSyncDaemon` instances and the quota scheduler.
"""

from __future__ import annotations

import concurrent.futures
import json
import pathlib
import socket
import subprocess
import threading
import time

import pytest

from claude_hub.cloud_sync import (
    bootstrap_cloud_sync,
    create_cloud_invite,
    fetch_cloud_backup,
    fetch_cloud_metrics,
    flush_sync_daemon,
    join_cloud_sync,
    notify_sync_daemon,
    revoke_cloud_device,
)
from claude_hub.identity import verified_global_account_id
from claude_hub.ledger import database, enqueue_outbox, upsert_global_window
from claude_hub.paths import machine_id
from claude_hub.scheduler import decide_schedule
from claude_hub.usage import get_cached_usage
from tests.test_distributed_sync import DaemonThread, _make_machine

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CLOUD_DIR = REPO_ROOT / "cloud"
WRANGLER_BIN = CLOUD_DIR / "node_modules" / ".bin" / "wrangler"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.mark.skipif(not WRANGLER_BIN.exists(), reason="cloud/node_modules/.bin/wrangler not installed")
def test_python_client_against_real_workerd_durable_object(tmp_path, monkeypatch):
    """Real Python daemons talking over HTTP + WebSocket Hibernation to real Cloudflare workerd DO."""
    monkeypatch.setenv("CLAUDE_HUB_NO_KEYCHAIN", "1")
    monkeypatch.setenv("CLAUDE_HUB_NO_NOTIFY", "1")

    port = _free_port()
    persist = tmp_path / "workerd-state"
    secret = "workerd-ci-bootstrap-secret-999"
    proc = subprocess.Popen(
        [
            str(WRANGLER_BIN),
            "dev",
            "--local",
            "--port",
            str(port),
            "--persist-to",
            str(persist),
            "--var",
            f"HUB_BOOTSTRAP_SECRET:{secret}",
            "--show-interactive-dev-session=false",
        ],
        cwd=str(CLOUD_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        url = f"http://127.0.0.1:{port}"
        ready = False
        deadline = time.monotonic() + 20.0
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            if "Ready on" in line:
                ready = True
                break
        assert ready, "wrangler dev --local did not become ready in time"

        mac, reg_mac = _make_machine(
            tmp_path,
            "mac",
            [("default", "org-wd-a", "ua", "mt1"), ("work", "org-wd-b", "ub", "mt2")],
        )
        win, reg_win = _make_machine(
            tmp_path,
            "win",
            [("default", "org-wd-a", "ua", "wt1"), ("work-win", "org-wd-b", "ub", "wt2")],
        )

        # 1. Bootstrap + single-use invite enrollment
        assert bootstrap_cloud_sync(url, secret, home=mac, auto_start=False)["ok"]
        inv = create_cloud_invite(home=mac)
        assert join_cloud_sync(url, inv["invite_code"], home=win, auto_start=False)["ok"]

        d_mac = DaemonThread(mac, ping_interval=0.8, batch_interval=0.2)
        d_win = DaemonThread(win, ping_interval=0.8, batch_interval=0.2)
        d_mac.start()
        d_win.start()
        try:
            # 2. Verify DO setWebSocketAutoResponse zero-wake ping/pong
            deadline_rtt = time.monotonic() + 4.0
            while time.monotonic() < deadline_rtt and d_mac.daemon.rtt_ms is None:
                time.sleep(0.05)
            assert d_mac.daemon.rtt_ms is not None and d_mac.daemon.rtt_ms >= 0.0

            # 3. Real-time quota propagation across machines with different setup tokens
            gid_a = verified_global_account_id("org-wd-a", "ua")
            gid_b = verified_global_account_id("org-wd-b", "ub")
            now = time.time()
            resets = now + 3600.0
            with database(win, write=True) as db:
                upsert_global_window(
                    db,
                    global_account_id=gid_b,
                    window_name="seven_day",
                    pct=80.0,
                    resets_at=resets,
                    status="allowed",
                    observed_at=now - 10,
                    source_machine=machine_id(win),
                    now=now,
                )
                enqueue_outbox(
                    db,
                    "quota_observation",
                    {
                        "global_account_id": gid_b,
                        "window_name": "seven_day",
                        "pct": 80.0,
                        "resets_at": resets,
                        "status": "allowed",
                        "observed_at": now - 10,
                        "source_machine": machine_id(win),
                    },
                    urgency="immediate",
                )
            notify_sync_daemon(win)

            deadline_prop = time.monotonic() + 5.0
            u_m = None
            while time.monotonic() < deadline_prop:
                u_m = get_cached_usage("work", pathlib.Path(reg_mac["accounts"][1]["config_dir"]), home=mac)
                if u_m and u_m.seven_day_pct == 80.0:
                    break
                time.sleep(0.04)
            assert u_m and u_m.seven_day_pct == 80.0

            # 4. Transactional concurrent reservation race inside real DO ctx.storage.transactionSync
            with database(mac, write=True) as db:
                for gid, pct, roff in ((gid_a, 88.0, 3600.0), (gid_b, 20.0, 5 * 86400.0)):
                    enqueue_outbox(
                        db,
                        "quota_observation",
                        {
                            "global_account_id": gid,
                            "window_name": "seven_day",
                            "pct": pct,
                            "resets_at": now + roff,
                            "status": "allowed",
                            "observed_at": now + 1,
                            "source_machine": machine_id(mac),
                        },
                        urgency="immediate",
                    )
            notify_sync_daemon(mac)
            time.sleep(0.4)
            flush_sync_daemon(win)

            bar = threading.Barrier(2)

            def _race(hdir, reg, sid):
                bar.wait()
                return decide_schedule(
                    reg["accounts"],
                    hdir,
                    model="claude-sonnet-4-6",
                    threshold=99.0,
                    dynamic_margin=False,
                    reserve=True,
                    session=sid,
                    estimated_cost_pct=7.0,
                )

            with concurrent.futures.ThreadPoolExecutor(2) as ex:
                f1 = ex.submit(_race, mac, reg_mac, "wd-s1")
                f2 = ex.submit(_race, win, reg_win, "wd-s2")
                r1, r2 = f1.result(), f2.result()

            assert r1.cloud_coordinated and r2.cloud_coordinated
            assert r1.fencing_token != r2.fencing_token
            assert {r1.selected == "default", r2.selected == "default"} == {True, False}

            # 5. Free-tier metrics, zero-secret backup, and immediate device revocation
            metrics = fetch_cloud_metrics(home=mac)
            assert metrics["sqlite_bytes"] > 0
            assert metrics["free_tier_daily_req_limit"] == 100_000
            bkp = json.dumps(fetch_cloud_backup(home=mac))
            assert "sk-ant-" not in bkp and "chd_" not in bkp
            assert revoke_cloud_device(machine_id(win), home=mac)["ok"]
        finally:
            d_mac.stop()
            d_win.stop()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
