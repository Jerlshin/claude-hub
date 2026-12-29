"""Tests for v1.1.0 global account identity, deterministic quota reconciliation, firewall & Schema v3."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import time

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from claude_hub.config import load_registry
from claude_hub.errors import ConfigurationError, SyncFirewallError
from claude_hub.identity import (
    hash_org_uuid,
    hash_project,
    inspect_identity_diagnostics,
    link_profile_to_global,
    resolve_account_identity,
    sync_local_identities,
    verified_global_account_id,
)
from claude_hub.ledger import (
    SCHEMA_V2,
    SCHEMA_VERSION,
    ack_outbox,
    apply_cloud_event,
    apply_cloud_snapshot,
    assert_cloud_payload_clean,
    database,
    database_path,
    enqueue_outbox,
    get_global_windows,
    nack_outbox,
    outbox_stats,
    pending_outbox,
    record_message,
    rollback_v3_to_v2,
    upsert_global_window,
)
from claude_hub.reconcile import (
    compute_reset_generation,
    is_reset_unconfirmed,
    reconcile_quota_window,
)


def _write_oauth_account(acc: dict, home, *, org_uuid: str, acct_uuid: str, email: str = "user@example.com") -> None:
    cdir = pathlib.Path(acc["config_dir"])
    cdir.mkdir(parents=True, exist_ok=True)
    cfg = (home / ".claude.json") if not acc.get("export_config_dir", True) else (cdir / ".claude.json")
    cfg.write_text(
        json.dumps(
            {
                "oauthAccount": {
                    "accountUuid": acct_uuid,
                    "organizationUuid": org_uuid,
                    "emailAddress": email,
                    "billingType": "stripe_subscription",
                    "organizationRateLimitTier": "default_claude_max_5x",
                }
            }
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. Global Account Identity & Collision Safety
# ---------------------------------------------------------------------------


def test_same_account_different_setup_tokens_unify_across_machines(tmp_path):
    """Same Claude org+account UUID on Mac and Windows with distinct setup tokens => identical global_account_id."""
    mac = tmp_path / "mac"
    win = tmp_path / "win"
    mac.mkdir()
    win.mkdir()

    org_uuid = "11111111-2222-3333-4444-555555555555"
    acct_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    acc_mac = {"name": "work", "config_dir": str(mac / ".claude-work"), "export_config_dir": True}
    acc_win = {"name": "work-win", "config_dir": str(win / ".claude-work-win"), "export_config_dir": True}
    _write_oauth_account(acc_mac, mac, org_uuid=org_uuid, acct_uuid=acct_uuid)
    _write_oauth_account(acc_win, win, org_uuid=org_uuid, acct_uuid=acct_uuid)

    # Distinct setup tokens on each computer (never read by identity, only proving independence)
    (mac / ".claude-work" / ".oauth_token").write_text("sk-ant-oat01-mac-token-aaaaaaaaaaaaaaaa", encoding="utf-8")
    (win / ".claude-work-win" / ".oauth_token").write_text("sk-ant-oat01-win-token-bbbbbbbbbbbbbbbb", encoding="utf-8")

    id_mac = resolve_account_identity(acc_mac, home=mac)
    id_win = resolve_account_identity(acc_win, home=win)

    assert id_mac.verification_level == "verified"
    assert id_win.verification_level == "verified"
    assert id_mac.global_account_id == id_win.global_account_id
    assert id_mac.global_account_id.startswith("acct_v1_")
    assert id_mac.org_hash == id_win.org_hash == hash_org_uuid(org_uuid)
    # Never contains raw org UUID or token!
    assert org_uuid not in id_mac.global_account_id
    assert "sk-ant" not in json.dumps(id_mac.to_dict())


def test_same_profile_name_different_orgs_never_merge(isolated_env):
    """Same local profile name ('work') on two machines with DIFFERENT verified orgs must NEVER merge."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    acc = next(a for a in reg["accounts"] if a["name"] == "work")
    _write_oauth_account(acc, home, org_uuid="org-alpha-1111", acct_uuid="usr-alpha-1111")

    sync_local_identities(reg, home=home, enqueue_sync=False)

    # Remote machine also names its profile 'work', but belongs to a DIFFERENT verified org!
    remote_gid = verified_global_account_id("org-beta-2222", "usr-beta-2222")
    with database(home, write=True) as db:
        apply_cloud_event(
            db,
            {
                "op_id": "op-remote-id-1",
                "event_type": "account_identity",
                "machine_id": "win-box-02",
                "global_account_id": remote_gid,
                "payload": {
                    "global_account_id": remote_gid,
                    "display_slug": "work",
                    "local_profile": "work",
                    "org_hash": hash_org_uuid("org-beta-2222"),
                    "verification_level": "verified",
                },
            },
            local_machine_id="mac-box-01",
        )
        # Also record local binding so collision detector sees both machines
        local_id = resolve_account_identity(acc, home=home)
        apply_cloud_event(
            db,
            {
                "op_id": "op-local-bind-1",
                "event_type": "account_identity",
                "machine_id": "mac-box-01",
                "global_account_id": local_id.global_account_id,
                "payload": {
                    "global_account_id": local_id.global_account_id,
                    "display_slug": "work",
                    "local_profile": "work",
                    "org_hash": local_id.org_hash,
                    "verification_level": "verified",
                },
            },
            local_machine_id="mac-box-01",
        )

    diag = inspect_identity_diagnostics(reg, home=home)
    assert len(diag["collisions"]) == 1
    assert diag["collisions"][0]["local_profile"] == "work"

    # Explicit linking across conflicting verified orgs MUST be refused!
    with pytest.raises(ConfigurationError, match="verified organizations differ"):
        link_profile_to_global(reg, "work", remote_gid, home=home)


def test_unverified_setup_token_profile_linking_and_telemetry_migration(isolated_env):
    """Setup-token-only profile starts isolated (`acct_local_*`), gets link suggestion, and migrates history on link."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]

    # Ensure 'backup' has no .claude.json oauthAccount -> unverified local ID
    idents = sync_local_identities(reg, home=home, enqueue_sync=False)
    backup_ident = next(i for i in idents if i.local_profile == "backup")
    assert backup_ident.verification_level == "unverified"
    assert backup_ident.global_account_id.startswith("acct_local_")

    # Record a message under the unverified ID before linking
    with database(home, write=True) as db:
        record_message(
            db,
            message_id="msg-before-link",
            account="backup",
            global_account_id=backup_ident.global_account_id,
            model="claude-sonnet-4-6",
            session="s1",
            project="proj",
            input_tokens=500,
            output_tokens=200,
        )
        # Remote Windows device reports verified 'backup-main'
        win_gid = verified_global_account_id("org-backup-9999", "usr-backup-9999")
        apply_cloud_event(
            db,
            {
                "op_id": "op-win-backup",
                "event_type": "account_identity",
                "machine_id": "win-01",
                "global_account_id": win_gid,
                "payload": {
                    "global_account_id": win_gid,
                    "display_slug": "backup-main",
                    "local_profile": "backup-main",
                    "org_hash": hash_org_uuid("org-backup-9999"),
                    "verification_level": "verified",
                },
            },
            local_machine_id="mac-01",
        )

    diag = inspect_identity_diagnostics(reg, home=home)
    assert any(s["local_profile"] == "backup" and s["candidate_global_id"] == win_gid for s in diag["suggestions"])

    # User explicitly confirms link!
    linked = link_profile_to_global(reg, "backup", "backup-main", home=home)
    assert linked.global_account_id == win_gid
    assert linked.verification_level == "verified"

    # Historical message was cleanly remapped without loss!
    with database(home, write=False) as db:
        row = db.execute("SELECT global_account_id FROM messages WHERE session='s1'").fetchone()
        assert row["global_account_id"] == win_gid
    # Persisted in accounts.json too!
    reloaded = load_registry(home)
    b_acc = next(a for a in reloaded["accounts"] if a["name"] == "backup")
    assert b_acc["global_account_id"] == win_gid


def test_credential_rotation_preserves_global_identity(isolated_env):
    """Rotating local setup token on one machine keeps identical global_account_id and global quota state."""
    home = isolated_env["home"]
    reg = isolated_env["reg"]
    acc = next(a for a in reg["accounts"] if a["name"] == "work")
    _write_oauth_account(acc, home, org_uuid="org-rot-1", acct_uuid="usr-rot-1")
    sync_local_identities(reg, home=home, enqueue_sync=False)
    gid1 = resolve_account_identity(acc, home=home).global_account_id

    # Rotate setup token
    import pathlib

    (pathlib.Path(acc["config_dir"]) / ".oauth_token").write_text("sk-ant-oat01-new-rotated-token-999999", encoding="utf-8")
    sync_local_identities(reg, home=home, enqueue_sync=False)
    gid2 = resolve_account_identity(acc, home=home).global_account_id
    assert gid1 == gid2


def test_local_401_does_not_invalidate_global_account(isolated_env):
    """A profile_auth='revoked' event from machine A only updates machine A's binding, not global_windows or machine B."""
    home = isolated_env["home"]
    gid = "acct_v1_deadbeefcafebabe"
    now = time.time()
    with database(home, write=True) as db:
        upsert_global_window(
            db,
            global_account_id=gid,
            window_name="seven_day",
            pct=40.0,
            resets_at=now + 86400,
            status="allowed",
            observed_at=now,
            source_machine="win-1",
            now=now,
        )
        apply_cloud_event(
            db,
            {
                "op_id": "op-win-healthy",
                "event_type": "profile_auth",
                "machine_id": "win-1",
                "global_account_id": gid,
                "payload": {"global_account_id": gid, "local_profile": "work", "auth_status": "healthy"},
            },
            local_machine_id="mac-1",
            now=now,
        )
        apply_cloud_event(
            db,
            {
                "op_id": "op-mac-revoked",
                "event_type": "profile_auth",
                "machine_id": "mac-1",
                "global_account_id": gid,
                "payload": {"global_account_id": gid, "local_profile": "work", "auth_status": "revoked"},
            },
            local_machine_id="mac-1",
            now=now + 1,
        )
        # Global quota window remains healthy (40% allowed), and Windows binding remains healthy!
        wins = get_global_windows(db, global_account_id=gid)
        assert len(wins) == 1 and wins[0].pct == 40.0 and wins[0].status == "allowed"
        win_bind = db.execute(
            "SELECT auth_status FROM cloud_profile_bindings WHERE machine_id='win-1' AND local_profile='work'"
        ).fetchone()
        mac_bind = db.execute(
            "SELECT auth_status FROM cloud_profile_bindings WHERE machine_id='mac-1' AND local_profile='work'"
        ).fetchone()
        assert win_bind["auth_status"] == "healthy"
        assert mac_bind["auth_status"] == "revoked"


def test_hash_project_strips_local_paths():
    p1 = hash_project("/Users/alice/PrivateWork/secret-repo")
    p2 = hash_project("C:\\Users\\alice\\PrivateWork\\secret-repo")
    assert p1 == p2
    assert p1 is not None and p1.startswith("secret-repo#")
    assert "/Users/" not in p1 and "C:\\" not in p1


# ---------------------------------------------------------------------------
# 2. Quota Reconciliation Unit & Property Tests (Hypothesis)
# ---------------------------------------------------------------------------


def test_reconcile_80_then_85_is_85_never_165():
    now = 1_750_000_000.0
    resets = now + 86400.0
    r1 = reconcile_quota_window(
        None,
        global_account_id="acct_v1_aaa",
        window_name="seven_day",
        pct=80.0,
        resets_at=resets,
        status="allowed",
        observed_at=now - 20,
        source_machine="win",
        now=now,
    )
    assert r1.accepted and r1.window.pct == 80.0

    r2 = reconcile_quota_window(
        r1.window,
        global_account_id="acct_v1_aaa",
        window_name="seven_day",
        pct=85.0,
        resets_at=resets,
        status="allowed",
        observed_at=now,
        source_machine="mac",
        now=now,
    )
    assert r2.accepted and r2.window.pct == 85.0
    assert r2.significant_change is True


def test_reconcile_out_of_order_and_exhaustion_guard_and_reset_roll():
    now = 1_750_000_000.0
    resets = now + 3600.0
    exhausted = reconcile_quota_window(
        None,
        global_account_id="acct_v1_aaa",
        window_name="five_hour",
        pct=100.0,
        resets_at=resets,
        status="rejected",
        observed_at=now,
        source_machine="win",
        now=now,
    ).window

    # Older observation rejected
    old = reconcile_quota_window(
        exhausted,
        global_account_id="acct_v1_aaa",
        window_name="five_hour",
        pct=40.0,
        resets_at=resets,
        status="allowed",
        observed_at=now - 30,
        source_machine="mac",
        now=now + 1,
    )
    assert not old.accepted

    # Same-cycle non-rejected slightly later reading blocked by exhaustion guard
    bad_reopen = reconcile_quota_window(
        exhausted,
        global_account_id="acct_v1_aaa",
        window_name="five_hour",
        pct=98.0,
        resets_at=resets,
        status="allowed_warning",
        observed_at=now + 5,
        source_machine="mac",
        now=now + 5,
    )
    assert not bad_reopen.accepted and bad_reopen.window.status == "rejected"

    # Predicted reset without fresh observation is flagged reset_unconfirmed!
    assert is_reset_unconfirmed(exhausted, now=resets + 10) is True
    assert is_reset_unconfirmed(exhausted, now=resets - 10) is False

    # Genuine new reset generation cleanly reopens the window!
    rolled = reconcile_quota_window(
        exhausted,
        global_account_id="acct_v1_aaa",
        window_name="five_hour",
        pct=2.0,
        resets_at=resets + 18000.0,
        status="allowed",
        observed_at=resets + 10,
        source_machine="mac",
        now=resets + 10,
    )
    assert rolled.accepted
    assert rolled.reason == "new_reset_generation"
    assert rolled.window.pct == 2.0 and rolled.window.status == "allowed"
    assert is_reset_unconfirmed(rolled.window, now=resets + 20) is False


@settings(max_examples=120, deadline=None)
@given(
    p1=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    p2=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    dt=st.floats(min_value=-10.0, max_value=10.0, allow_nan=False, allow_infinity=False),
)
def test_property_simultaneous_reconciliation_never_sums_and_is_bounded(p1: float, p2: float, dt: float):
    """Property: simultaneous observations always yield max(p1, p2) in [0, 100], never p1 + p2."""
    now = 1_750_000_000.0
    resets = now + 7200.0
    w1 = reconcile_quota_window(
        None,
        global_account_id="acct_v1_prop",
        window_name="seven_day",
        pct=p1,
        resets_at=resets,
        observed_at=now,
        source_machine="m1",
        now=now + 10.0,
    ).window
    res = reconcile_quota_window(
        w1,
        global_account_id="acct_v1_prop",
        window_name="seven_day",
        pct=p2,
        resets_at=resets,
        observed_at=now + dt,
        source_machine="m2",
        now=now + 10.0,
    )
    final_pct = res.window.pct
    assert final_pct is not None
    assert 0.0 <= final_pct <= 100.0
    if dt >= -5.0:
        assert final_pct == pytest.approx(max(p1, p2))


@settings(max_examples=60, deadline=None)
@given(skew=st.floats(min_value=120.0, max_value=86400.0, allow_nan=False, allow_infinity=False))
def test_property_future_clock_skew_is_always_clamped(skew: float):
    now = 1_750_000_000.0
    res = reconcile_quota_window(
        None,
        global_account_id="acct_v1_skew",
        window_name="five_hour",
        pct=50.0,
        resets_at=now + 3600,
        observed_at=now + skew,
        source_machine="skewed-box",
        now=now,
    )
    assert res.window.observed_at <= now + 60.0


# ---------------------------------------------------------------------------
# 3. Outbound Privacy Firewall, Outbox Lifecycle & Schema v2 -> v3 Rollback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"oauth_token": "anything"},
        {"nested": {"refresh_token": "xyz"}},
        {"note": "sk-ant-oat01-abcdefghijklmno1234567890"},
        {"note": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"},
        {"prompt": "my private code"},
        {"pid": 12345},
        {"project": "/Users/alice/work/repo"},
        {"project": "C:\\Users\\alice\\work\\repo"},
    ],
)
def test_cloud_firewall_blocks_sensitive_payloads(isolated_env, bad_payload):
    with pytest.raises(SyncFirewallError):
        assert_cloud_payload_clean(bad_payload)
    with database(isolated_env["home"], write=True) as db, pytest.raises(SyncFirewallError):
        enqueue_outbox(db, "quota_observation", bad_payload)


def test_outbox_priority_ack_and_nack_backoff(isolated_env):
    home = isolated_env["home"]
    now = 1_750_000_000.0
    with database(home, write=True) as db:
        id_bat = enqueue_outbox(db, "analytics_message", {"msg_key": "k1", "global_account_id": "g1"}, urgency="batched", now=now)
        id_imm = enqueue_outbox(db, "quota_observation", {"global_account_id": "g1", "window_name": "five_hour", "pct": 99.0}, urgency="immediate", now=now + 1)
        items = pending_outbox(db, now=now + 2)
        # Immediate events ALWAYS dequeue ahead of batched events!
        assert [i["op_id"] for i in items] == [id_imm, id_bat]

        nack_outbox(db, [id_bat], "temporary network failure", now=now + 2)
        assert [i["op_id"] for i in pending_outbox(db, now=now + 3)] == [id_imm]
        assert ack_outbox(db, [id_imm], now=now + 3) == 1
        stats = outbox_stats(db, now=now + 3)
        assert stats["acked"] == 1 and stats["pending_total"] == 1 and stats["failed"] == 1


def test_v2_to_v3_migration_and_rollback(tmp_path):
    """Schema v2 DB upgrades losslessly to v3 with 0600 v2 backup, and rollback_v3_to_v2 restores exact v2."""
    home = tmp_path / "home"
    db_file = database_path(home)
    db_file.parent.mkdir(parents=True, exist_ok=True)

    # Create a pure v1.0.0 Schema v2 database
    conn = sqlite3.connect(db_file)
    conn.executescript(SCHEMA_V2)
    conn.execute("INSERT INTO meta(key, value) VALUES('schema_version', '2')")
    conn.execute(
        "INSERT INTO messages(key, at, account, model, session, project, input, output) VALUES(?,?,?,?,?,?,?,?)",
        ("v2-msg-1", time.time(), "work", "claude-sonnet-4-6", "s-v2", "proj-v2", 1234, 567),
    )
    conn.commit()
    conn.close()

    # Open with v1.1.0 -> auto-migrates v2 -> v3 and saves activity.sqlite3.v2.bak
    with database(home, write=True) as db:
        ver = int(db.execute("PRAGMA user_version").fetchone()[0])
        assert ver == SCHEMA_VERSION == 3
        row = db.execute("SELECT input, output, global_account_id FROM messages WHERE key='v2-msg-1'").fetchone()
        assert row["input"] == 1234 and row["output"] == 567 and row["global_account_id"] is None
        # Snapshot hydration works on migrated v3 DB
        counts = apply_cloud_snapshot(
            db,
            {
                "head_seq": 7,
                "devices": [{"device_id": "d1", "machine_id": "m1", "hostname": "mbp", "platform": "darwin", "connected": True}],
                "global_accounts": [{"global_account_id": "acct_v1_test", "display_slug": "work", "verification_level": "verified"}],
                "quota_windows": [{"global_account_id": "acct_v1_test", "window_name": "five_hour", "pct": 42.0, "status": "allowed", "observed_at": time.time()}],
            },
            local_machine_id="m1",
        )
        assert counts["devices"] == 1 and counts["windows"] == 1
        assert compute_reset_generation(1_750_000_123.0) % 300 == 0

    bak = db_file.parent / "activity.sqlite3.v2.bak"
    assert bak.is_file()

    # Rollback cleanly restores v2!
    rollback_v3_to_v2(home)
    conn2 = sqlite3.connect(db_file)
    assert int(conn2.execute("PRAGMA user_version").fetchone()[0]) == 2
    tables = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "global_windows" not in tables and "sync_outbox" not in tables
    assert conn2.execute("SELECT input FROM messages WHERE key='v2-msg-1'").fetchone()[0] == 1234
    conn2.close()
