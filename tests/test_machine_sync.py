"""Tests for encrypted local-first cross-machine synchronization and analytics."""

from __future__ import annotations

import pathlib
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from claude_hub.analytics import compute_analytics, forecast_account_runway
from claude_hub.errors import SyncCryptoError, SyncFirewallError
from claude_hub.ledger import (
    acquire_lease,
    database,
    event,
    record_message,
    record_switch_event,
    upsert_model_capability,
    upsert_window,
)
from claude_hub.machine_sync import (
    create_encrypted_backup,
    decrypt_envelope,
    encrypt_envelope,
    generate_sync_key,
    init_machine_sync,
    join_machine_sync,
    pull_sync,
    push_sync,
    restore_encrypted_backup,
    sync_now,
    sync_status,
)
from claude_hub.paths import machine_id


def _seed_machine(home: pathlib.Path, *, msg_id: str, account: str, inp: int, out: int, pct5: float, now: float) -> None:
    mid = machine_id(home)
    with database(home, write=True) as db:
        record_message(
            db,
            message_id=msg_id,
            account=account,
            model="claude-opus-5-6",
            session="11111111-1111-4111-8111-111111111111",
            project=str(home / "repo-alpha"),
            input_tokens=inp,
            output_tokens=out,
            cache_creation_tokens=1000,
            cache_1h_tokens=1000,
            cache_read_tokens=5000,
            thinking_tokens=40,
            machine=mid,
            source="router-sse",
            now=now,
        )
        upsert_window(
            db,
            account=account,
            name="five_hour",
            generation="fp1",
            pct=pct5,
            resets=now + 7200,
            seen=now,
            source="router-headers",
            burn_rate=6.0,
            machine=mid,
        )
        upsert_model_capability(
            db,
            account=account,
            model_family="fable",
            state="plan_ineligible",
            reason="needs credits",
            seen=now,
            machine=mid,
        )
        event(
            db,
            "response",
            account=account,
            model="claude-opus-5-6",
            session="11111111-1111-4111-8111-111111111111",
            project=str(home / "repo-alpha"),
            first_ms=85.0,
            total_ms=420.0,
            output_tok_s=62.5,
            thinking_continuity="verbatim",
            machine=mid,
            now=now,
        )
        record_switch_event(
            db,
            from_account="default",
            to_account="work",
            session="11111111-1111-4111-8111-111111111111",
            model="claude-opus-5-6",
            trigger="proactive-post",
            reason="5h=96%",
            recovery_ms=12.0,
            machine=mid,
            at=now,
        )
        acquire_lease(db, account=account, ttl=60.0, session="s1", model="claude-opus-5-6", machine=mid, now=now)


class TestMachineSync:
    def test_encrypted_envelope_and_strict_firewall(self) -> None:
        key = generate_sync_key()
        sealed = encrypt_envelope({"ok": True, "count": 42}, key, aad_context="m1|seg|1")
        assert b"count" not in sealed
        assert decrypt_envelope(sealed, key, aad_context="m1|seg|1") == {"ok": True, "count": 42}

        # Tampered AAD or wrong key fails authentication
        with pytest.raises(SyncCryptoError):
            decrypt_envelope(sealed, key, aad_context="m1|seg|2")
        with pytest.raises(SyncCryptoError):
            decrypt_envelope(sealed, generate_sync_key(), aad_context="m1|seg|1")

        # Firewall blocks forbidden credential keys and Anthropic token values
        with pytest.raises(SyncFirewallError):
            encrypt_envelope({"oauth_token": "anything"}, key, aad_context="m1|seg|1")
        with pytest.raises(SyncFirewallError):
            encrypt_envelope({"note": "sk-ant-oat01-" + "A" * 40}, key, aad_context="m1|seg|1")
        with pytest.raises(SyncFirewallError):
            encrypt_envelope({"pid": 1234}, key, aad_context="m1|seg|1")

    def test_two_machines_bidirectional_encrypted_sync_convergence(self, tmp_path: pathlib.Path) -> None:
        mac_home = tmp_path / "mac"
        win_home = tmp_path / "win"
        sync_folder = tmp_path / "cloud_sync"
        mac_home.mkdir()
        win_home.mkdir()

        now = time.time() - 60
        _seed_machine(mac_home, msg_id="msg_mac_1", account="default", inp=300, out=150, pct5=22.0, now=now)
        _seed_machine(win_home, msg_id="msg_win_1", account="work", inp=500, out=250, pct5=45.0, now=now + 10)
        # Shared message observed on both machines with partial count on win -> CRDT MAX converges without double-counting!
        with database(win_home, write=True) as db:
            record_message(
                db,
                message_id="msg_mac_1",
                account="default",
                model="claude-opus-5-6",
                session="11111111-1111-4111-8111-111111111111",
                project="repo-alpha",
                input_tokens=300,
                output_tokens=100,  # lower partial output
                cache_read_tokens=5000,
                machine=machine_id(win_home),
                now=now,
            )

        init_machine_sync(sync_folder, backend="folder", passphrase="correct-horse-battery", home=mac_home)
        join_machine_sync(sync_folder, backend="folder", passphrase="correct-horse-battery", home=win_home)

        r_mac_push = push_sync(mac_home)
        assert r_mac_push.pushed_ops > 0
        # Verify zero plaintext leaks in encrypted folder
        for enc in sync_folder.rglob("*.enc"):
            raw = enc.read_bytes()
            assert b"claude-opus-5-6" not in raw and b"repo-alpha" not in raw

        r_win = sync_now(win_home)
        assert r_win.pulled_segments == 1 and r_win.pushed_ops > 0
        r_mac_pull = pull_sync(mac_home)
        assert r_mac_pull.pulled_segments == 1

        # Re-pulling is 100% idempotent (0 new segments, zero duplicate tokens!)
        r_mac_pull2 = pull_sync(mac_home)
        assert r_mac_pull2.pulled_segments == 0

        # Both computers now produce IDENTICAL global analytics totals!
        a_mac = compute_analytics(mac_home, range_name="today", group_by="global")
        a_win = compute_analytics(win_home, range_name="today", group_by="global")
        assert a_mac["totals"]["responses"] == 2
        assert a_win["totals"]["responses"] == 2
        assert a_mac["totals"]["input_tokens"] == a_win["totals"]["input_tokens"] == 800
        assert a_mac["totals"]["output_tokens"] == a_win["totals"]["output_tokens"] == 400  # MAX(150,100)+250
        assert a_mac["totals"]["estimated_api_cost_usd"] == a_win["totals"]["estimated_api_cost_usd"]

        # Cross-machine status reports peer freshness
        st_mac = sync_status(mac_home)
        assert st_mac["configured"] and len(st_mac["peers"]) == 1

        # Cross-machine lease visibility (mac sees win's active lease on 'work')
        with database(mac_home) as db:
            leases = [r["account"] for r in db.execute("SELECT account FROM leases WHERE until>?", (time.time() - 5,))]
            assert "work" in leases

    def test_opt_in_transcript_sync_and_conflict_copy(self, tmp_path: pathlib.Path) -> None:
        m1 = tmp_path / "m1"
        m2 = tmp_path / "m2"
        store = tmp_path / "store"
        m1.mkdir()
        m2.mkdir()
        sid = "33333333-3333-4333-8333-333333333333"
        t1 = m1 / ".claude-shared/projects/projA" / f"{sid}.jsonl"
        t2 = m2 / ".claude-shared/projects/projA" / f"{sid}.jsonl"
        t1.parent.mkdir(parents=True)
        t2.parent.mkdir(parents=True)
        t1.write_text('{"line":1}\n{"line":2,"from":"m1"}\n', encoding="utf-8")
        t2.write_text('{"line":1}\n{"line":2,"from":"m2"}\n', encoding="utf-8")

        init_machine_sync(store, passphrase="transcript-passphrase", include_transcripts=True, home=m1)
        join_machine_sync(store, passphrase="transcript-passphrase", include_transcripts=True, home=m2)

        assert push_sync(m1, force=True).transcripts_pushed == 1
        r2 = pull_sync(m2)
        assert r2.transcript_conflicts == 1
        # Both divergent versions preserved safely
        conflicts = list(t2.parent.glob(f"{sid}.conflict-*.jsonl"))
        assert len(conflicts) == 1
        assert "from" in conflicts[0].read_text() and "m2" in t2.read_text()

    def test_encrypted_backup_and_restore(self, tmp_path: pathlib.Path) -> None:
        h1 = tmp_path / "h1"
        h2 = tmp_path / "h2"
        h1.mkdir()
        h2.mkdir()
        _seed_machine(h1, msg_id="bak_1", account="default", inp=1000, out=500, pct5=15.0, now=time.time() - 10)
        bak_path = create_encrypted_backup(tmp_path / "claude-hub.bak.enc", passphrase="backup-secret-pass", home=h1)
        assert bak_path.is_file()
        res = restore_encrypted_backup(bak_path, passphrase="backup-secret-pass", home=h2)
        assert res["applied"] > 0
        a2 = compute_analytics(h2, range_name="all", group_by="account")
        assert a2["totals"]["input_tokens"] == 1000 and a2["totals"]["output_tokens"] == 500


class TestAnalyticsAndProperties:
    def test_all_date_ranges_latency_cache_and_forecast(self, tmp_path: pathlib.Path) -> None:
        h = tmp_path / "home"
        h.mkdir()
        now = time.time()
        _seed_machine(h, msg_id="m_today", account="default", inp=2000, out=1000, pct5=40.0, now=now - 300)
        _seed_machine(h, msg_id="m_yest", account="work", inp=1000, out=500, pct5=20.0, now=now - 86400 - 300)

        for rname in ("today", "yesterday", "24h", "week", "prev-week", "7d", "month", "year", "all"):
            rep = compute_analytics(h, range_name=rname, group_by="account", now=now)
            assert "totals" in rep and "time_series" in rep and "latency_ms" in rep

        rep_all = compute_analytics(h, range_name="all", group_by="model", now=now)
        assert rep_all["totals"]["responses"] == 2
        assert rep_all["totals"]["thinking_tokens"] == 80
        assert rep_all["totals"]["cache_hit_rate_pct"] is not None and rep_all["totals"]["cache_hit_rate_pct"] > 50.0
        assert rep_all["latency_ms"]["ttfb_p50"] == 85.0
        assert rep_all["latency_ms"]["throughput_tok_s_p50"] == 62.5
        assert rep_all["switches"]["total"] == 2

        fc = forecast_account_runway(h, now=now)
        assert len(fc) == 2
        assert fc[0]["windows"]["five_hour"]["hours_to_exhaustion"] is not None

    @settings(max_examples=40, deadline=None)
    @given(
        counts=st.lists(
            st.tuples(
                st.sampled_from(["m1", "m2", "m3"]),
                st.integers(min_value=0, max_value=10000),
                st.integers(min_value=0, max_value=5000),
            ),
            min_size=1,
            max_size=12,
        )
    )
    def test_crdt_message_dedup_is_order_independent_and_idempotent(self, tmp_path_factory, counts) -> None:
        h_fwd = tmp_path_factory.mktemp("fwd")
        h_rev = tmp_path_factory.mktemp("rev")
        for h, seq in ((h_fwd, counts), (h_rev, list(reversed(counts)))):
            with database(h, write=True) as db:
                for mid, inp, out in seq:
                    record_message(
                        db,
                        message_id=mid,
                        account="default",
                        model="claude-opus-5-6",
                        session="s",
                        project="p",
                        input_tokens=inp,
                        output_tokens=out,
                    )
                # Duplicate replay must never inflate totals
                for mid, inp, out in seq:
                    record_message(
                        db,
                        message_id=mid,
                        account="default",
                        model="claude-opus-5-6",
                        session="s",
                        project="p",
                        input_tokens=inp,
                        output_tokens=out,
                    )
        a_fwd = compute_analytics(h_fwd, range_name="all")["totals"]
        a_rev = compute_analytics(h_rev, range_name="all")["totals"]
        assert a_fwd["input_tokens"] == a_rev["input_tokens"]
        assert a_fwd["output_tokens"] == a_rev["output_tokens"]
        assert a_fwd["responses"] == a_rev["responses"]
