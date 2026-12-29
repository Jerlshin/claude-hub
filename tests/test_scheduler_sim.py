"""Auth lifecycle tests, Hypothesis property tests, and 7-day scheduler strategy comparison."""

from __future__ import annotations

import datetime
import json
import sys
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from claude_hub.auth import (
    audit_all_accounts_auth,
    detect_credential_contamination,
    save_account_token,
)
from claude_hub.config import resolve_account_name
from claude_hub.errors import CredentialContaminationError, TokenFormatError
from claude_hub.scheduler import AccountCandidate, build_window_snapshot, select_from_candidates

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from sim_scheduler import compare_all_policies  # noqa: E402


class TestAuthLifecycle:
    def test_auth_audit_expiry_contamination_and_revocation(self, isolated_env) -> None:
        h = isolated_env["home"]
        reg = isolated_env["reg"]

        # Valid initial health
        health, contam = audit_all_accounts_auth(reg, home=h)
        assert not contam
        assert all(item.state == "HEALTHY" for item in health)

        # Duplicate token manually injected -> contamination detected
        dup_tok = (h / ".claude/oauth_token").read_text()
        (h / ".claude-work/oauth_token").write_text(dup_tok)
        health2, contam2 = audit_all_accounts_auth(reg, home=h)
        assert any(c["kind"] == "duplicate_token" for c in contam2)
        by_name = {x.account: x for x in health2}
        assert by_name["default"].state == "CONTAMINATED"
        assert by_name["work"].state == "CONTAMINATED"

        # save_account_token refuses duplicate token
        with pytest.raises(CredentialContaminationError):
            save_account_token(reg, "backup", dup_tok, home=h)

        # Invalid token format raises TokenFormatError
        with pytest.raises(TokenFormatError):
            save_account_token(reg, "backup", "bad-token", home=h)

        # Expiring soon (10 days left) & expired detection
        soon = (datetime.date.today() + datetime.timedelta(days=10)).isoformat()
        (h / ".claude-backup/oauth_token.meta").write_text(f"approx_expires={soon}\n")
        health3, _ = audit_all_accounts_auth(reg, home=h)
        assert {x.account: x for x in health3}["backup"].state == "EXPIRING_SOON"

        past = (datetime.date.today() - datetime.timedelta(days=5)).isoformat()
        (h / ".claude-backup/oauth_token.meta").write_text(f"approx_expires={past}\n")
        health4, _ = audit_all_accounts_auth(reg, home=h)
        assert {x.account: x for x in health4}["backup"].state == "EXPIRED"

        # Shared org UUID warning
        (h / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-shared-1", "billingType": "stripe_subscription"}}))
        (h / ".claude-backup/.claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": "org-shared-1"}}))
        contam_org = detect_credential_contamination(reg, home=h)
        assert any(c["kind"] == "shared_org" for c in contam_org)

    def test_account_alias_resolution(self, isolated_env) -> None:
        reg = isolated_env["reg"]
        work = next(a for a in reg["accounts"] if a["name"] == "work")
        work["aliases"] = ["office", "corp"]
        assert resolve_account_name(reg, "work") == "work"
        assert resolve_account_name(reg, "office") == "work"
        assert resolve_account_name(reg, "CORP") == "work"
        assert resolve_account_name(reg, "unknown") is None


class TestSchedulerSimulationAndProperties:
    def test_seven_day_simulation_smart_beats_naive_baselines(self) -> None:
        results = {r.policy: r for r in compare_all_policies(days=7, seed=42)}
        smart = results["smart"]
        priority = results["priority"]
        rr = results["round_robin"]

        assert smart.turns_completed > 0
        assert smart.fable_completed > 0
        # Smart scheduling wastes less expiring weekly capacity than static priority and round-robin
        assert smart.wasted_expiring_7d_pct <= priority.wasted_expiring_7d_pct
        assert smart.wasted_expiring_7d_pct <= rr.wasted_expiring_7d_pct
        # Smart dramatically cuts cache-busting switch churn compared to round-robin
        assert smart.account_switches < rr.account_switches
        # Hard 429 interruptions stay strictly bounded (near zero!)
        assert smart.quota_429_interruptions <= 10

    @settings(max_examples=80, deadline=None)
    @given(
        pcts=st.lists(
            st.tuples(
                st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
                st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
                st.floats(min_value=60.0, max_value=7 * 86400.0, allow_nan=False, allow_infinity=False),
                st.booleans(),
            ),
            min_size=1,
            max_size=6,
        ),
        policy=st.sampled_from(["smart", "headroom", "priority", "round_robin"]),
    )
    def test_scheduler_invariants_property(self, pcts, policy) -> None:
        now = time.time()
        cands = []
        for i, (p5, p7, reset_in, blocked) in enumerate(pcts):
            cands.append(
                AccountCandidate(
                    account=f"a{i}",
                    priority=i + 1,
                    credential_kind="setup",
                    credential_blocked="revoked" if blocked else None,
                    windows=[
                        build_window_snapshot("five_hour", p5, now + 3600, now - 10, "router", now=now),
                        build_window_snapshot("seven_day", p7, now + reset_in, now - 10, "router", now=now),
                    ],
                )
            )
        dec = select_from_candidates(cands, now=now, policy=policy, threshold=96.0)
        # Invariant 1: NEVER select a blocked or >=100% exhausted account
        if dec.selected is not None:
            chosen = next(a for a in dec.accounts if a.account == dec.selected)
            assert chosen.eligible is True
            assert chosen.tier >= 2
            assert chosen.blocked is None
            for w in chosen.windows:
                if w.applies and w.pct is not None and w.state != "reset":
                    assert w.pct < 100.0
        # Invariant 2: Selection is deterministic
        dec2 = select_from_candidates(cands, now=now, policy=policy, threshold=96.0)
        assert dec.selected == dec2.selected
