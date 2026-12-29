"""Tests for models.py, ledger.py schema v2 migration/rollback, and scheduler.py."""

from __future__ import annotations

import dataclasses
import sqlite3
import time

import pytest

from claude_hub.ledger import (
    SCHEMA_VERSION,
    backup_database,
    database,
    database_path,
    db_integrity_check,
    event,
    record_message,
    record_switch_event,
    rollback_v2_to_v1,
    upsert_model_capability,
    upsert_window,
    v1_backup_path,
)
from claude_hub.models import (
    estimate_message_cost,
    is_fable_family,
    model_family,
    normalize_model_key,
    parse_unified_response,
    sanitize_model_id,
)
from claude_hub.scheduler import (
    AccountCandidate,
    build_window_snapshot,
    select_from_candidates,
)


class TestModelsAndPricing:
    def test_model_family_classification(self) -> None:
        assert model_family("claude-fable-5-2") == "fable"
        assert model_family("fable") == "fable"
        assert model_family("claude-mythos-5-2") == "mythos"
        assert model_family("claude-opus-5-6") == "opus"
        assert model_family("claude-sonnet-5-6") == "sonnet"
        assert model_family("claude-haiku-5-5") == "haiku"
        assert model_family("claude-haiku-4-5-20251001") == "haiku"
        assert model_family("us.anthropic.claude-opus-5-6-v1:0") == "opus"
        assert model_family("claude-nova-6-0") == "nova"  # future model family
        assert model_family("<synthetic>") is None
        assert sanitize_model_id("<synthetic>") is None
        assert is_fable_family("claude-fable-5-2")
        assert not is_fable_family("claude-opus-5-6")

    def test_pricing_opus_56_and_1h_cache(self) -> None:
        # Opus 5.6: $4 in, $20 out, 5m write 1.25x ($5), 1h write 2.0x ($8), read 0.05x ($0.20)
        usd, status = estimate_message_cost(
            "claude-opus-5-6",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_5m_tokens=1_000_000,
            cache_1h_tokens=1_000_000,
            cache_read_tokens=1_000_000,
        )
        assert status == "exact"
        assert usd == pytest.approx(4.0 + 20.0 + 5.0 + 8.0 + 0.20)

    def test_pricing_fable_52_and_haiku_55_tiering(self) -> None:
        usd_fable, st_f = estimate_message_cost(
            "claude-fable-5-2",
            input_tokens=1_000_000,
            output_tokens=0,
            cache_read_tokens=1_000_000,
        )
        assert st_f == "exact"
        assert usd_fable == pytest.approx(8.0 + 0.20)

        # Haiku 5.5 short prompt <=100k -> $0.10/$0.50; >100k -> $0.50/$2.50
        usd_short, _ = estimate_message_cost("claude-haiku-5-5", input_tokens=50_000, output_tokens=10_000)
        usd_long, _ = estimate_message_cost("claude-haiku-5-5", input_tokens=120_000, output_tokens=10_000)
        assert usd_short == pytest.approx((50_000 * 0.10 + 10_000 * 0.50) / 1e6)
        assert usd_long == pytest.approx((120_000 * 0.50 + 10_000 * 2.50) / 1e6)

        # Unknown model stays unpriced (never fabricated)
        usd_unk, st_u = estimate_message_cost("claude-future-9-9", input_tokens=100, output_tokens=100)
        assert usd_unk is None and st_u == "unpriced"
        assert normalize_model_key("claude-haiku-4-5-20251001") == "claude-haiku-4-5"

    def test_parse_fable_credit_gate_vs_eligible(self) -> None:
        # Pro plan rejecting Fable 5.2 (observed live 2026-12-29)
        pro_hdrs = {
            "x-should-retry": "false",
            "anthropic-ratelimit-unified-credits-has-payment-method": "true",
            "anthropic-ratelimit-unified-credits-exhausted-included": "false",
            "anthropic-ratelimit-unified-overage-disabled-reason": "org_level_disabled",
            "anthropic-ratelimit-unified-reset": "1798761600",
            "anthropic-ratelimit-unified-credits-can-purchase": "true",
        }
        p1 = parse_unified_response(
            429,
            pro_hdrs,
            "Fable 5.2 requires usage credits. Switch to another model to continue.",
            model="claude-fable-5-2",
        )
        assert p1.is_model_plan_ineligible
        assert not p1.is_account_quota_rejection
        assert p1.model_signal is not None
        assert p1.model_signal.model_family == "fable"
        assert p1.model_signal.state == "plan_ineligible"

        # Max plan succeeding on Fable 5.2 (observed live 2026-12-29)
        max_hdrs = {
            "anthropic-ratelimit-unified-5h-utilization": "0.05",
            "anthropic-ratelimit-unified-5h-status": "allowed",
            "anthropic-ratelimit-unified-5h-reset": "1798548600",
            "anthropic-ratelimit-unified-7d-utilization": "0.74",
            "anthropic-ratelimit-unified-7d-status": "allowed",
            "anthropic-ratelimit-unified-7d-reset": "1798840800",
            "anthropic-ratelimit-unified-7d_oi-utilization": "0.12",
            "anthropic-ratelimit-unified-7d_oi-status": "allowed",
            "anthropic-ratelimit-unified-7d_oi-reset": "1798840800",
            "anthropic-ratelimit-unified-usage-scopes": (
                '{"claimed":{"usage_scope":"264d05e766ec","utilization":0.12,"resets_at":1798840800,"at_limit":false},"others":{}}'
            ),
            "anthropic-ratelimit-unified-status": "allowed",
        }
        p2 = parse_unified_response(200, max_hdrs, "", model="claude-fable-5-2")
        assert not p2.is_model_plan_ineligible
        assert not p2.is_account_quota_rejection
        assert p2.windows["seven_day_fable"].pct == 12.0
        assert p2.windows["seven_day_fable"].scope_id == "264d05e766ec"
        assert p2.model_signal is not None
        assert p2.model_signal.state == "allowed"


class TestLedgerMigrationAndRollback:
    def test_v1_to_v2_migration_and_rollback(self, isolated_env) -> None:
        h = isolated_env["home"]
        dbp = database_path(h)
        dbp.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Create an authentic v0.5.0 schema v1 DB with existing data
        con = sqlite3.connect(dbp)
        con.executescript(
            """
            CREATE TABLE windows (account TEXT, name TEXT, generation TEXT, pct REAL, resets REAL, seen REAL, source TEXT, delta REAL, unavailable INTEGER, PRIMARY KEY(account,name,generation));
            CREATE TABLE events (id INTEGER PRIMARY KEY, at REAL, account TEXT, model TEXT, session TEXT, project TEXT, outcome TEXT, reason TEXT, first_ms REAL, total_ms REAL, attempts INTEGER, delivered INTEGER, acceptance TEXT, auth_source TEXT);
            CREATE TABLE messages (key TEXT PRIMARY KEY, at REAL, account TEXT, model TEXT, session TEXT, project TEXT, input INTEGER, output INTEGER, creation INTEGER, reads INTEGER);
            CREATE TABLE offsets(session TEXT PRIMARY KEY, pos INTEGER, at REAL, account TEXT);
            CREATE TABLE leases (account TEXT, until REAL);
            INSERT INTO messages VALUES('k1', 1700000000, 'default', 'claude-opus-4-6', 's1', '/p', 100, 50, 20, 10);
            INSERT INTO windows VALUES('default', 'five_hour', 'fp1', 25.0, 1700010000, 1700000000, 'native statusline', 5.0, 0);
            PRAGMA user_version=1;
            """
        )
        con.commit()
        con.close()

        # Opening via v2 ledger migrates automatically and preserves backup + all rows
        with database(h, write=True) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
            row = db.execute("SELECT * FROM messages WHERE key='k1'").fetchone()
            assert row["input"] == 100 and row["output"] == 50
            wrow = db.execute("SELECT * FROM windows WHERE account='default'").fetchone()
            assert wrow["pct"] == 25.0
            # Write new v2 records
            record_message(
                db,
                message_id="msg_2",
                account="eduruby",
                model="claude-opus-5-6",
                session="s2",
                project="/p",
                input_tokens=500,
                output_tokens=200,
                cache_1h_tokens=1000,
                thinking_tokens=80,
                source="router-sse",
            )
            upsert_model_capability(db, account="default", model_family="fable", state="plan_ineligible", reason="needs credits")
            record_switch_event(db, from_account="default", to_account="eduruby", trigger="proactive", reason="expiring")
            upsert_window(db, account="eduruby", name="five_hour", generation="fp2", pct=10.0, resets=time.time() + 3600, seen=time.time(), source="router")
            event(db, "response", account="eduruby", model="claude-opus-5-6", first_ms=42.0, total_ms=250.0)

        assert v1_backup_path(h).is_file()
        ok, summary = db_integrity_check(h)
        assert ok and "schema v3" in summary

        # Hot backup works
        bak = backup_database(h, h / "hot.sqlite3")
        assert bak.is_file() and bak.stat().st_size > 0

        # Rollback restores exact v1 database cleanly
        rollback_v2_to_v1(h)
        con2 = sqlite3.connect(dbp)
        assert con2.execute("PRAGMA user_version").fetchone()[0] == 1
        assert con2.execute("SELECT count(*) FROM messages").fetchone()[0] == 1
        con2.close()


class TestIntelligentScheduler:
    def test_earliest_expiring_weekly_capacity_wins(self) -> None:
        now = 1_800_000_000.0
        # Account A: 50% 7d used, resets in 24h; Account B: 50% 7d used, resets in 5 days
        cand_a = AccountCandidate(
            account="acct_a",
            priority=2,
            credential_kind="setup",
            credential_blocked=None,
            windows=[
                build_window_snapshot("five_hour", 10.0, now + 4 * 3600, now - 60, "router", now=now),
                build_window_snapshot("seven_day", 50.0, now + 24 * 3600, now - 60, "router", now=now),
            ],
        )
        cand_b = AccountCandidate(
            account="acct_b",
            priority=1,
            credential_kind="setup",
            credential_blocked=None,
            windows=[
                build_window_snapshot("five_hour", 10.0, now + 4 * 3600, now - 60, "router", now=now),
                build_window_snapshot("seven_day", 50.0, now + 5 * 86400, now - 60, "router", now=now),
            ],
        )
        dec = select_from_candidates([cand_a, cand_b], now=now, policy="smart")
        assert dec.selected == "acct_a"
        assert "7d resets in" in (dec.reason or "")

    def test_fable_ineligible_isolated_to_fable(self) -> None:
        now = 1_800_000_000.0
        pro_acct = AccountCandidate(
            account="default",
            priority=1,
            credential_kind="setup",
            credential_blocked=None,
            model_cap_state="plan_ineligible",
            model_cap_reason="fable requires usage credits",
            windows=[
                build_window_snapshot("five_hour", 5.0, now + 3600, now - 30, "router", requested_model="claude-fable-5-2", now=now),
                build_window_snapshot("seven_day", 20.0, now + 12 * 3600, now - 30, "router", requested_model="claude-fable-5-2", now=now),
            ],
        )
        max_acct = AccountCandidate(
            account="stockstar",
            priority=2,
            credential_kind="setup",
            credential_blocked=None,
            model_cap_state="allowed",
            windows=[
                build_window_snapshot("five_hour", 15.0, now + 3600, now - 30, "router", requested_model="claude-fable-5-2", now=now),
                build_window_snapshot("seven_day", 60.0, now + 48 * 3600, now - 30, "router", requested_model="claude-fable-5-2", now=now),
                build_window_snapshot("seven_day_fable", 10.0, now + 48 * 3600, now - 30, "router", requested_model="claude-fable-5-2", now=now),
            ],
        )
        dec = select_from_candidates([pro_acct, max_acct], now=now, model="claude-fable-5-2")
        assert dec.selected == "stockstar"
        # Same account is completely eligible for opus when capability row is absent/allowed
        pro_opus = dataclasses.replace(pro_acct, model_cap_state="allowed", model_cap_reason=None)
        dec_opus = select_from_candidates([pro_opus, max_acct], now=now, model="claude-opus-5-6")
        assert dec_opus.selected == "default"

    def test_dynamic_margin_squeezes_expiring_capacity_and_widens_under_concurrency(self) -> None:
        now = 1_800_000_000.0
        # High confidence, single session, expiring in 2h -> operates safely at 97.5%!
        expiring_high_conf = AccountCandidate(
            account="expiring",
            priority=1,
            credential_kind="setup",
            credential_blocked=None,
            active_sessions=0,
            windows=[
                build_window_snapshot("five_hour", 97.5, now + 2 * 3600, now - 20, "router", now=now, burn_rate_per_h=3.0),
                build_window_snapshot("seven_day", 97.5, now + 2 * 3600, now - 20, "router", now=now, burn_rate_per_h=1.0),
            ],
        )
        # Same usage under 3 concurrent sessions + stale reading -> dynamic ceiling drops well below 97.5%!
        busy_stale = AccountCandidate(
            account="busy_stale",
            priority=1,
            credential_kind="setup",
            credential_blocked=None,
            active_sessions=3,
            windows=[
                build_window_snapshot("five_hour", 91.0, now + 4 * 3600, now - 5400, "router", now=now, burn_rate_per_h=20.0),
                build_window_snapshot("seven_day", 50.0, now + 5 * 86400, now - 5400, "router", now=now),
            ],
        )
        d1 = select_from_candidates([expiring_high_conf], now=now, current_account="expiring", dynamic_margin=True)
        assert d1.selected == "expiring"
        assert d1.accounts[0].effective_ceiling > 97.5

        d2 = select_from_candidates([busy_stale], now=now, dynamic_margin=True)
        assert d2.selected is None  # Protected from overrunning into 429!
        assert d2.accounts[0].effective_ceiling < 91.0

    def test_anti_oscillation_hysteresis_holds_healthy_warm_session(self) -> None:
        now = 1_800_000_000.0
        a = AccountCandidate(
            account="a",
            priority=1,
            credential_kind="setup",
            credential_blocked=None,
            windows=[
                build_window_snapshot("five_hour", 30.0, now + 4 * 3600, now - 30, "router", now=now),
                build_window_snapshot("seven_day", 40.0, now + 4 * 86400, now - 30, "router", now=now),
            ],
        )
        b = AccountCandidate(
            account="b",
            priority=2,
            credential_kind="setup",
            credential_blocked=None,
            windows=[
                build_window_snapshot("five_hour", 20.0, now + 4 * 3600, now - 30, "router", now=now),
                build_window_snapshot("seven_day", 35.0, now + 3.5 * 86400, now - 30, "router", now=now),
            ],
        )
        dec = select_from_candidates(
            [a, b],
            now=now,
            current_account="a",
            cache_warm=True,
            proactive=True,
        )
        assert dec.selected == "a"
        assert not dec.switched

