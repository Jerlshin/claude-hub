"""Unified intelligent quota-aware scheduling engine for Claude Hub.

Used by BOTH launch-time pool admission and live request-boundary routing so that
every decision shares identical multi-window eligibility, dynamic safety margins,
earliest-expiring capacity optimization, velocity/runway forecasting, concurrency
reservations, session affinity/cache-warmth hysteresis, and circuit-breaker health.
"""

from __future__ import annotations

import contextlib
import dataclasses
import math
import pathlib
import re
import time
import uuid
from collections import Counter
from typing import Any

from .cloud_sync import (
    is_cloud_sync_configured,
    is_cloud_sync_connected,
    request_global_reservation,
)
from .errors import NoEligibleAccountError
from .identity import local_to_global_map
from .ledger import acquire_lease, active_global_reservations, database, event
from .models import model_family
from .paths import machine_id
from .reconcile import QuotaWindowState, compute_reset_generation, reconcile_quota_window
from .usage import _opt_float, load_usage_cache

VALID_POLICIES: tuple[str, ...] = ("smart", "headroom", "priority", "round_robin")
DEFAULT_POLICY = "smart"
DEFAULT_BASE_THRESHOLD = 96.0

FRESH_WINDOW_S = 15 * 60.0  # 15 min: high confidence
AGING_WINDOW_S = 2 * 3600.0  # 2 hours: medium confidence
STALE_WINDOW_S = 8 * 86400.0  # >8 days: older than weekly cycle

FIVE_HOUR_S = 5 * 3600.0
SEVEN_DAY_S = 7 * 86400.0

MIN_GRACE_HEADROOM = 1.5  # Last-resort tier-1 requires >=1.5pp before 100%
SWITCH_HYSTERESIS_DELTA = 12.0  # Minimum score gain to proactively switch off a healthy account


@dataclasses.dataclass(frozen=True)
class WindowSnapshot:
    name: str
    scope: str  # account | shared | <model_family>
    applies: bool
    pct: float | None
    reset_at: float | None
    observed_at: float | None
    source: str | None
    state: str  # fresh | aging | stale | reset | exhausted | unavailable | unknown
    confidence: float  # 0.0 .. 1.0
    delta: float = 0.0
    burn_rate_per_h: float | None = None
    scope_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "window": self.name,
            "scope": self.scope,
            "applies": self.applies,
            "used": self.pct,
            "reset": self.reset_at,
            "observed": self.observed_at,
            "source": self.source,
            "state": self.state,
            "freshness": "fresh" if self.state == "fresh" else ("unknown" if self.observed_at is None else "stale"),
            "confidence": round(self.confidence, 2),
            "delta": round(self.delta, 2),
            "burn_rate_per_h": round(self.burn_rate_per_h, 2) if self.burn_rate_per_h is not None else None,
            "scope_id": self.scope_id,
        }


@dataclasses.dataclass(frozen=True)
class AccountCandidate:
    account: str
    priority: int
    credential_kind: str
    credential_blocked: str | None
    windows: list[WindowSnapshot]
    model_cap_state: str | None = None  # allowed | plan_ineligible | model_unavailable | quota_exhausted | None
    model_cap_reason: str | None = None
    model_cap_resets_at: float | None = None
    active_sessions: int = 0
    retry_until: float | None = None
    circuit_state: str = "CLOSED"  # CLOSED | HALF_OPEN | OPEN
    circuit_until: float | None = None
    failure_streak: int = 0
    recent_selections: int = 0


@dataclasses.dataclass(frozen=True)
class ScoreBreakdown:
    effective_ceiling: float
    dynamic_margin: float
    concurrency_reserve: float
    velocity_reserve: float
    uncertainty_reserve: float
    usable_5h: float | None
    usable_7d: float | None
    effective_headroom: float | None
    expiry_urgency: float
    five_h_urgency: float
    affinity_bonus: float
    concurrency_penalty: float
    health_penalty: float
    confidence: float
    runway_minutes: float | None
    total_score: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class EvaluatedAccount:
    account: str
    eligible: bool
    tier: int  # 3=healthy known, 2=healthy unknown, 1=grace/near-cap, 0=ineligible
    score: float
    reason: str
    ready_at: float | None
    windows: list[WindowSnapshot]
    active_sessions: int
    effective_ceiling: float
    usable_points: float | None
    credential: str
    blocked: str | None
    retry_until: float | None
    circuit_state: str
    breakdown: ScoreBreakdown
    rank: tuple[int, float, int]  # (tier, score, -priority)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "eligible": self.eligible,
            "tier": self.tier,
            "score": round(self.score, 3),
            "reason": self.reason,
            "ready_at": self.ready_at,
            "windows": [w.to_dict() for w in self.windows],
            "pending": self.active_sessions,
            "reserve": round(100.0 - self.effective_ceiling, 1),
            "effective_ceiling": round(self.effective_ceiling, 1),
            "usable_points": round(self.usable_points, 1) if self.usable_points is not None else None,
            "credential": self.credential,
            "blocked": self.blocked,
            "retry_until": self.retry_until,
            "circuit_state": self.circuit_state,
            "breakdown": self.breakdown.to_dict(),
            "rank": [self.rank[0], round(self.rank[1], 3), self.rank[2]],
        }


@dataclasses.dataclass(frozen=True)
class ScheduleDecision:
    selected: str | None
    reason: str | None
    model: str | None
    model_family: str | None
    policy: str
    base_threshold: float
    dynamic_margin: bool
    ready_at: float | None
    accounts: list[EvaluatedAccount]
    switched: bool = False
    switch_hysteresis_held: bool = False
    reservation_id: str | None = None
    fencing_token: int | None = None
    cloud_coordinated: bool = False
    cloud_stale: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": self.selected,
            "reason": self.reason,
            "model": self.model,
            "model_family": self.model_family,
            "policy": self.policy,
            "base_threshold": self.base_threshold,
            "dynamic_margin": self.dynamic_margin,
            "ready_at": self.ready_at,
            "switched": self.switched,
            "switch_hysteresis_held": self.switch_hysteresis_held,
            "reservation_id": self.reservation_id,
            "fencing_token": self.fencing_token,
            "cloud_coordinated": self.cloud_coordinated,
            "cloud_stale": self.cloud_stale,
            "accounts": [a.to_dict() for a in self.accounts],
        }


def build_window_snapshot(
    name: str,
    pct: float | None,
    reset_at: float | None,
    observed_at: float | None,
    source: str | None,
    *,
    requested_model: str = "",
    now: float,
    delta: float = 0.0,
    burn_rate_per_h: float | None = None,
    unavailable: bool = False,
    status: str | None = None,
    scope_id: str | None = None,
) -> WindowSnapshot:
    """Classify one quota window's applicability, freshness state, and observation confidence."""
    fam_req = model_family(requested_model)
    if name.startswith("seven_day_"):
        win_fam = name.removeprefix("seven_day_")
        scope = win_fam
        # Model-scoped weekly window applies only when requesting that family (e.g. fable / sonnet / opus)
        if win_fam == "oi":
            applies = fam_req in ("fable", "mythos")
        else:
            applies = bool(fam_req and (win_fam == fam_req or win_fam in re.split(r"[^a-z0-9]+", requested_model.lower())))
    elif name == "spend_limit":
        scope = "shared"
        applies = True
    else:
        scope = "account"
        applies = True

    if unavailable:
        return WindowSnapshot(
            name=name,
            scope=scope,
            applies=False,
            pct=pct,
            reset_at=reset_at,
            observed_at=observed_at,
            source=source,
            state="unavailable",
            confidence=1.0,
            delta=0.0,
            burn_rate_per_h=None,
            scope_id=scope_id,
        )

    age = (now - observed_at) if (observed_at and observed_at > 0) else None
    win_len = FIVE_HOUR_S if name.startswith("five_hour") else SEVEN_DAY_S

    if reset_at and reset_at <= now:
        state = "reset"
        confidence = 0.35
    elif status == "rejected" or (pct is not None and pct >= 100.0):
        if not reset_at and age is not None and age > 3600.0:
            state = "reset"
            confidence = 0.25
        else:
            state = "exhausted"
            confidence = 1.0 if (age is not None and age <= FRESH_WINDOW_S) else 0.7
    elif pct is None or age is None or age < 0:
        state = "unknown"
        confidence = 0.2
    elif not reset_at and age > win_len:
        state = "reset"
        confidence = 0.3
    elif age <= FRESH_WINDOW_S:
        state = "fresh"
        confidence = 1.0 - 0.15 * (age / FRESH_WINDOW_S)
    elif age <= AGING_WINDOW_S:
        state = "aging"
        confidence = 0.85 - 0.45 * ((age - FRESH_WINDOW_S) / (AGING_WINDOW_S - FRESH_WINDOW_S))
    else:
        state = "stale"
        confidence = max(0.15, 0.40 - 0.25 * min(1.0, (age - AGING_WINDOW_S) / (6 * 3600.0)))

    return WindowSnapshot(
        name=name,
        scope=scope,
        applies=applies,
        pct=pct,
        reset_at=reset_at,
        observed_at=observed_at if observed_at and observed_at > 0 else None,
        source=source,
        state=state,
        confidence=round(confidence, 4),
        delta=delta if state == "fresh" else 0.0,
        burn_rate_per_h=burn_rate_per_h if state in ("fresh", "aging") else None,
        scope_id=scope_id,
    )


def _compute_dynamic_ceiling(
    observed: list[WindowSnapshot],
    *,
    base_threshold: float,
    dynamic_margin: bool,
    active_sessions: int,
    estimated_cost_pct: float,
    now: float,
    allow_expiry_squeeze: bool = False,
) -> tuple[float, float, float, float, float]:
    """Compute ``(effective_ceiling, total_margin, conc_res, vel_res, unc_res)``."""
    base_margin = max(1.0, 100.0 - base_threshold)

    if not dynamic_margin:
        conc_res = min(15.0, 3.0 * active_sessions)
        vel_res = max((min(w.delta, 10.0) for w in observed), default=0.0) + max(0.0, estimated_cost_pct)
        unc_res = 0.0
        eff = max(50.0, min(99.0, base_threshold - conc_res - vel_res))
        return eff, 100.0 - eff, conc_res, vel_res, unc_res

    avg_conf = sum(w.confidence for w in observed) / len(observed) if observed else 0.35

    # An already-active session on a high-confidence, low-burn expiring account can safely
    # squeeze closer to 100% (up to 98.5%) to avoid stranding expiring capacity; cold new
    # session launches respect base_threshold as their upper ceiling and widen margins
    # defensively under concurrency, high burn velocity, or stale telemetry.
    soonest_h = min(
        ((w.reset_at - now) / 3600.0 for w in observed if w.reset_at and w.reset_at > now),
        default=None,
    )
    max_burn = max((w.burn_rate_per_h or 0.0 for w in observed), default=0.0)
    max_delta = max((w.delta for w in observed), default=0.0)

    expiring_soon = (
        allow_expiry_squeeze
        and soonest_h is not None
        and soonest_h <= 4.0
        and avg_conf >= 0.80
        and active_sessions <= 1
    )
    if expiring_soon and max_burn < 15.0:
        base_margin = min(base_margin, 1.5)

    conc_res = min(15.0, 2.5 * max(0, active_sessions))
    burn_3m = (max_burn / 60.0) * 3.0
    vel_res = min(10.0, max(max_delta, burn_3m)) + min(10.0, max(0.0, estimated_cost_pct))
    if expiring_soon:
        vel_res *= 0.5
    unc_res = round((1.0 - avg_conf) * 5.0, 2) if observed else 0.0

    total_margin = base_margin + conc_res + vel_res + unc_res
    effective_ceiling = max(50.0, min(99.0, 100.0 - total_margin))
    return effective_ceiling, total_margin, conc_res, vel_res, unc_res


def evaluate_candidate(
    cand: AccountCandidate,
    *,
    now: float,
    policy: str = DEFAULT_POLICY,
    base_threshold: float = DEFAULT_BASE_THRESHOLD,
    dynamic_margin: bool = True,
    current_account: str | None = None,
    cache_warm: bool = False,
    estimated_cost_pct: float = 0.0,
) -> EvaluatedAccount:
    """Score a single account candidate with complete factor breakdown and explainable reason."""
    relevant = [w for w in cand.windows if w.applies]
    observed = [w for w in relevant if w.state in ("fresh", "aging", "stale", "exhausted") and w.pct is not None]
    known_active = [w for w in relevant if w.state in ("fresh", "aging", "stale")]
    exhausted_wins = [w for w in relevant if w.state == "exhausted"]
    reset_wins = [w for w in relevant if w.state == "reset"]

    eff_ceiling, dyn_margin, conc_res, vel_res, unc_res = _compute_dynamic_ceiling(
        observed,
        base_threshold=base_threshold,
        dynamic_margin=dynamic_margin,
        active_sessions=cand.active_sessions,
        estimated_cost_pct=estimated_cost_pct,
        now=now,
        allow_expiry_squeeze=bool(current_account and cand.account == current_account),
    )

    hard_blocks: list[str] = []
    deadlines: list[float | None] = []

    if cand.credential_blocked:
        hard_blocks.append(cand.credential_blocked)

    if cand.model_cap_state in ("plan_ineligible", "model_unavailable"):
        hard_blocks.append(cand.model_cap_reason or f"model {cand.model_cap_state}")
    elif cand.model_cap_state == "quota_exhausted" and (
        cand.model_cap_resets_at is None or cand.model_cap_resets_at > now
    ):
        hard_blocks.append(cand.model_cap_reason or "model quota exhausted")
        deadlines.append(cand.model_cap_resets_at)

    if cand.circuit_state == "OPEN" and (cand.circuit_until is None or cand.circuit_until > now):
        rem_s = int(max(1, (cand.circuit_until - now))) if cand.circuit_until else 60
        hard_blocks.append(f"circuit open ({rem_s}s backoff)")
        deadlines.append(cand.circuit_until)

    for w in exhausted_wins:
        hard_blocks.append(f"{w.name} exhausted (100%)")
        deadlines.append(w.reset_at)

    # Extract 5h and tightest applicable 7d metrics
    w5 = next((w for w in relevant if w.name == "five_hour"), None)
    weekly_wins = [w for w in relevant if w.name.startswith("seven_day")]

    pct_5h = w5.pct if (w5 and w5.state in ("fresh", "aging", "stale", "exhausted")) else (0.0 if (w5 and w5.state == "reset") else None)
    usable_5h = max(0.0, eff_ceiling - pct_5h) if pct_5h is not None else None

    weekly_obs = [w for w in weekly_wins if w.state in ("fresh", "aging", "stale", "exhausted") and w.pct is not None]
    if weekly_obs:
        tight_7d = max(weekly_obs, key=lambda w: float(w.pct or 0.0))
        pct_7d: float | None = float(tight_7d.pct or 0.0)
        usable_7d: float | None = max(0.0, eff_ceiling - pct_7d)
    elif any(w.state == "reset" for w in weekly_wins):
        pct_7d = 0.0
        usable_7d = eff_ceiling
    else:
        pct_7d = None
        usable_7d = None

    # Check ceiling violations and retry cooldown
    soft_blocks: list[str] = []
    if cand.retry_until and cand.retry_until > now:
        soft_blocks.append(f"throttled ({int(cand.retry_until - now)}s)")
        deadlines.append(cand.retry_until)

    peak_pct = max((float(w.pct) for w in observed if w.pct is not None), default=None)
    above_ceiling = [w for w in observed if w.pct is not None and w.pct >= eff_ceiling]
    for w in above_ceiling:
        soft_blocks.append(f"{w.name} {w.pct:g}% >= {eff_ceiling:.1f}% ceiling")
        deadlines.append(w.reset_at)

    ready_at = (
        max(d for d in deadlines if d is not None)
        if not cand.credential_blocked and deadlines and all(d is not None for d in deadlines)
        else None
    )

    max_burn = max((w.burn_rate_per_h or 0.0 for w in observed), default=0.0)
    eff_headroom_raw = min(
        [v for v in (usable_5h, usable_7d) if v is not None],
        default=None,
    )
    runway_minutes = (
        round((eff_headroom_raw / max_burn) * 60.0, 1)
        if eff_headroom_raw is not None and max_burn > 0.1
        else None
    )
    avg_conf = sum(w.confidence for w in observed) / len(observed) if observed else (0.35 if reset_wins else 0.2)

    # Hard-ineligible -> tier 0
    if hard_blocks:
        bd = ScoreBreakdown(
            effective_ceiling=round(eff_ceiling, 2),
            dynamic_margin=round(dyn_margin, 2),
            concurrency_reserve=round(conc_res, 2),
            velocity_reserve=round(vel_res, 2),
            uncertainty_reserve=round(unc_res, 2),
            usable_5h=round(usable_5h, 1) if usable_5h is not None else None,
            usable_7d=round(usable_7d, 1) if usable_7d is not None else None,
            effective_headroom=round(eff_headroom_raw, 1) if eff_headroom_raw is not None else None,
            expiry_urgency=0.0,
            five_h_urgency=0.0,
            affinity_bonus=0.0,
            concurrency_penalty=0.0,
            health_penalty=0.0,
            confidence=round(avg_conf, 2),
            runway_minutes=runway_minutes,
            total_score=-1.0,
        )
        return EvaluatedAccount(
            account=cand.account,
            eligible=False,
            tier=0,
            score=-1.0,
            reason=", ".join(hard_blocks),
            ready_at=ready_at,
            windows=cand.windows,
            active_sessions=cand.active_sessions,
            effective_ceiling=eff_ceiling,
            usable_points=None,
            credential=cand.credential_kind,
            blocked=cand.credential_blocked or ", ".join(hard_blocks),
            retry_until=cand.retry_until,
            circuit_state=cand.circuit_state,
            breakdown=bd,
            rank=(0, -1.0, -cand.priority),
        )

    # Soft-blocked (above dynamic ceiling or briefly throttled): grace tier 1 if headroom before 100% >= MIN_GRACE
    if soft_blocks:
        rem_to_100 = (100.0 - peak_pct) if peak_pct is not None else 100.0
        can_grace = rem_to_100 >= MIN_GRACE_HEADROOM
        tier = 1 if can_grace else 0
        grace_score = round(rem_to_100, 3) if can_grace else -1.0
        bd = ScoreBreakdown(
            effective_ceiling=round(eff_ceiling, 2),
            dynamic_margin=round(dyn_margin, 2),
            concurrency_reserve=round(conc_res, 2),
            velocity_reserve=round(vel_res, 2),
            uncertainty_reserve=round(unc_res, 2),
            usable_5h=round(usable_5h, 1) if usable_5h is not None else None,
            usable_7d=round(usable_7d, 1) if usable_7d is not None else None,
            effective_headroom=round(rem_to_100, 1),
            expiry_urgency=0.0,
            five_h_urgency=0.0,
            affinity_bonus=0.0,
            concurrency_penalty=round(8.0 * cand.active_sessions, 2),
            health_penalty=0.0,
            confidence=round(avg_conf, 2),
            runway_minutes=runway_minutes,
            total_score=grace_score,
        )
        return EvaluatedAccount(
            account=cand.account,
            eligible=False,  # not eligible for normal/proactive selection; reactive may use tier 1
            tier=tier,
            score=grace_score,
            reason=", ".join(soft_blocks),
            ready_at=ready_at,
            windows=cand.windows,
            active_sessions=cand.active_sessions,
            effective_ceiling=eff_ceiling,
            usable_points=None,
            credential=cand.credential_kind,
            blocked=None,
            retry_until=cand.retry_until,
            circuit_state=cand.circuit_state,
            breakdown=bd,
            rank=(tier, grace_score, -cand.priority),
        )

    # Healthy & below ceiling!
    has_known = bool(known_active) or bool(reset_wins)
    tier = 3 if has_known else 2

    # Compute scoring components
    rem_5h = usable_5h if usable_5h is not None else eff_ceiling
    rem_7d = usable_7d if usable_7d is not None else eff_ceiling
    eff_rem = min(rem_5h, rem_7d)

    # Earliest-expiring weekly capacity urgency (use-it-or-lose-it)
    weekly_resets = [
        (w.reset_at - now) / 3600.0
        for w in weekly_wins
        if w.reset_at and w.reset_at > now and w.state in ("fresh", "aging", "stale")
    ]
    hrs_7d = min(weekly_resets) if weekly_resets else None
    five_h_gate = min(1.0, rem_5h / 20.0)
    expiry_urgency = (rem_7d / max(1.0, hrs_7d)) * 18.0 * five_h_gate if hrs_7d is not None else 0.0

    # Active 5h window completion preference (finish an already-ticking 5h window)
    hrs_5h = ((w5.reset_at - now) / 3600.0) if (w5 and w5.reset_at and w5.reset_at > now) else None
    five_h_urgency = 0.0
    if hrs_5h is not None and 0.0 < hrs_5h <= 5.0 and (pct_5h or 0.0) > 0.0 and rem_7d >= 8.0:
        five_h_urgency = min(6.0, (eff_rem / max(0.5, hrs_5h)) * 0.25)

    # Affinity & cache warmth
    affinity_bonus = 0.0
    if current_account and cand.account == current_account:
        affinity_bonus = 8.0 + (6.0 if cache_warm else 0.0)

    concurrency_penalty = 8.0 * cand.active_sessions
    health_penalty = (12.0 if cand.circuit_state == "HALF_OPEN" else 0.0) + (4.0 * cand.failure_streak)

    # Smooth anti-thrash taper when remaining runway before ceiling is very narrow
    runway_mult = (0.25 + 0.75 * (eff_rem / 8.0)) if eff_rem < 8.0 else 1.0

    if policy == "priority":
        total_score = float(-cand.priority) - health_penalty * 0.01
        reason = f"priority #{cand.priority}"
    elif policy == "round_robin":
        total_score = -float(cand.recent_selections) * 10.0 - concurrency_penalty + eff_rem * 0.05 - health_penalty
        reason = f"round-robin ({cand.recent_selections} recent, {eff_rem:.0f}pp headroom)"
    elif policy == "headroom":
        total_score = eff_rem - concurrency_penalty - health_penalty
        reason = f"{eff_rem:.0f}pp headroom (ceiling {eff_ceiling:.0f}%)"
    else:
        # `smart`: earliest-expiring usable capacity + active 5h completion + runway + affinity - load - health
        base_val = (expiry_urgency + five_h_urgency + eff_rem * 0.35) * runway_mult
        total_score = base_val + affinity_bonus - concurrency_penalty - health_penalty
        parts: list[str] = []
        if hrs_7d is not None and hrs_7d <= 48.0 and rem_7d >= 10.0:
            parts.append(f"7d resets in {hrs_7d:.1f}h ({rem_7d:.0f}pp usable)")
        elif hrs_7d is not None:
            parts.append(f"{eff_rem:.0f}pp headroom, 7d in {hrs_7d / 24.0:.1f}d")
        elif has_known:
            parts.append(f"{eff_rem:.0f}pp headroom")
        else:
            parts.append("unobserved quota")
        if cand.active_sessions:
            parts.append(f"{cand.active_sessions} active")
        if affinity_bonus > 0:
            parts.append("warm affinity" if cache_warm else "session affinity")
        if runway_minutes is not None:
            parts.append(f"~{int(runway_minutes)}m runway")
        if cand.circuit_state == "HALF_OPEN":
            parts.append("circuit half-open")
        reason = " · ".join(parts)

    bd = ScoreBreakdown(
        effective_ceiling=round(eff_ceiling, 2),
        dynamic_margin=round(dyn_margin, 2),
        concurrency_reserve=round(conc_res, 2),
        velocity_reserve=round(vel_res, 2),
        uncertainty_reserve=round(unc_res, 2),
        usable_5h=round(usable_5h, 1) if usable_5h is not None else None,
        usable_7d=round(usable_7d, 1) if usable_7d is not None else None,
        effective_headroom=round(eff_rem, 1),
        expiry_urgency=round(expiry_urgency, 3),
        five_h_urgency=round(five_h_urgency, 3),
        affinity_bonus=round(affinity_bonus, 2),
        concurrency_penalty=round(concurrency_penalty, 2),
        health_penalty=round(health_penalty, 2),
        confidence=round(avg_conf, 2),
        runway_minutes=runway_minutes,
        total_score=round(total_score, 3),
    )

    return EvaluatedAccount(
        account=cand.account,
        eligible=True,
        tier=tier,
        score=round(total_score, 3),
        reason=reason,
        ready_at=None,
        windows=cand.windows,
        active_sessions=cand.active_sessions,
        effective_ceiling=eff_ceiling,
        usable_points=round(eff_rem, 1) if has_known else None,
        credential=cand.credential_kind,
        blocked=None,
        retry_until=cand.retry_until,
        circuit_state=cand.circuit_state,
        breakdown=bd,
        rank=(tier, round(total_score, 3), -cand.priority),
    )


def select_from_candidates(
    candidates: list[AccountCandidate],
    *,
    now: float | None = None,
    model: str = "",
    policy: str = DEFAULT_POLICY,
    threshold: float = DEFAULT_BASE_THRESHOLD,
    dynamic_margin: bool = True,
    current_account: str | None = None,
    cache_warm: bool = False,
    proactive: bool = False,
    allow_grace_tier: bool = False,
    exclude: set[str] | None = None,
    pool: list[str] | None = None,
    estimated_cost_pct: float = 0.0,
) -> ScheduleDecision:
    """Select the optimal account across candidates with anti-oscillation hysteresis."""
    cur_t = time.time() if now is None else now
    pol = policy if policy in VALID_POLICIES else DEFAULT_POLICY
    if not math.isfinite(threshold) or not 50.0 <= threshold <= 99.0:
        raise ValueError("Choose a threshold between 50 and 99.")

    excl = exclude or set()
    allowed = set(pool) if pool else None

    evaluated: list[EvaluatedAccount] = []
    for c in candidates:
        if allowed is not None and c.account not in allowed:
            continue
        evaluated.append(
            evaluate_candidate(
                c,
                now=cur_t,
                policy=pol,
                base_threshold=threshold,
                dynamic_margin=dynamic_margin,
                current_account=current_account,
                cache_warm=cache_warm,
                estimated_cost_pct=estimated_cost_pct,
            )
        )

    min_tier = 1 if allow_grace_tier else 2
    viable = [e for e in evaluated if e.account not in excl and e.tier >= min_tier]
    viable.sort(key=lambda e: e.rank, reverse=True)

    best = viable[0] if viable else None
    switched = False
    hysteresis_held = False

    # Anti-oscillation hysteresis: when proactively considering a switch away from a healthy
    # current account, hold unless the challenger beats current by SWITCH_HYSTERESIS_DELTA.
    if proactive and current_account and best is not None and best.account != current_account:
        cur_eval = next((e for e in evaluated if e.account == current_account), None)
        if cur_eval is not None and cur_eval.tier >= 2 and current_account not in excl:
            if cur_eval.tier >= best.tier and (best.score - cur_eval.score) < SWITCH_HYSTERESIS_DELTA:
                best = cur_eval
                hysteresis_held = True
            else:
                switched = True
        else:
            switched = True
    elif best is not None and current_account and best.account != current_account:
        switched = True

    ready_at = min((e.ready_at for e in evaluated if e.ready_at), default=None)
    return ScheduleDecision(
        selected=best.account if best else None,
        reason=best.reason if best else None,
        model=model or None,
        model_family=model_family(model),
        policy=pol,
        base_threshold=threshold,
        dynamic_margin=dynamic_margin,
        ready_at=ready_at,
        accounts=evaluated,
        switched=switched,
        switch_hysteresis_held=hysteresis_held,
    )


def decide_schedule(
    accounts: list[dict[str, Any]],
    home: pathlib.Path,
    *,
    model: str = "",
    policy: str = DEFAULT_POLICY,
    threshold: float = DEFAULT_BASE_THRESHOLD,
    dynamic_margin: bool = True,
    now: float | None = None,
    reserve: bool = False,
    session: str | None = None,
    current_account: str | None = None,
    cache_warm: bool = False,
    proactive: bool = False,
    allow_grace_tier: bool = False,
    exclude: set[str] | None = None,
    pool: list[str] | None = None,
    extra_busy: dict[str, int] | None = None,
    circuit_states: dict[str, tuple[str, float | None, int]] | None = None,
    project: str | None = None,
    estimated_cost_pct: float = 0.0,
) -> ScheduleDecision:
    """Gather all local + synced DB observations, leases, capabilities, and pick best account."""
    from .admission import credential as inspect_credential
    from .auth import get_cached_probe

    cur_t = time.time() if now is None else now
    fam = model_family(model)
    profiles = {a["name"]: inspect_credential(a, cur_t) for a in accounts}
    cache = load_usage_cache(home)
    mid = machine_id(home)
    l2g = local_to_global_map({"accounts": accounts}, home)
    g2l = {g: p for p, g in l2g.items()}
    cloud_configured = is_cloud_sync_configured(home)
    cloud_connected = is_cloud_sync_connected(home) if cloud_configured else False
    cloud_stale = cloud_configured and not cloud_connected
    eff_threshold = max(50.0, threshold - 5.0) if cloud_stale else threshold

    candidates: list[AccountCandidate] = []
    with database(home, write=reserve) as db:
        if not model and session:
            prev_mod = db.execute(
                "SELECT model FROM events WHERE session=? AND model IS NOT NULL "
                "AND outcome IN ('status','completed','failed','response') ORDER BY id DESC LIMIT 1",
                (session,),
            ).fetchone()
            if prev_mod:
                model = str(prev_mod[0])
                fam = model_family(model)

        busy: Counter[str] = Counter(extra_busy or {})
        local_lease_sessions: set[tuple[str, str]] = set()
        for r in db.execute("SELECT account, session FROM leases WHERE until>?", (cur_t,)):
            busy[r[0]] += 1
            if r[1]:
                local_lease_sessions.add((str(r[0]), str(r[1])))
        for gres in active_global_reservations(db, now=cur_t):
            local_prof = g2l.get(str(gres.get("global_account_id") or ""))
            if not local_prof:
                continue
            gres_mid = str(gres.get("machine_id") or "")
            gres_sid = str(gres.get("session_id") or "")
            # Count every active remote reservation; avoid double-counting own local lease
            if gres_mid != mid or (gres_sid and (local_prof, gres_sid) not in local_lease_sessions):
                busy[local_prof] += 1
        busy.update(
            r[0]
            for r in db.execute(
                """SELECT account FROM events WHERE id IN
                (SELECT max(id) FROM events WHERE session IS NOT NULL AND outcome IN
                ('started','completed','cancelled','failed') AND at>? GROUP BY session)
                AND outcome='started'""",
                (cur_t - 3600.0,),
            )
        )

        # Recent selections count for round_robin fairness
        recent_sel = Counter(
            r[0]
            for r in db.execute(
                "SELECT account FROM events WHERE outcome='selected' AND account IS NOT NULL AND at>?",
                (cur_t - 3600.0,),
            )
        )

        if current_account is None and session:
            last_row = db.execute(
                "SELECT account FROM events WHERE session=? AND account IS NOT NULL ORDER BY id DESC LIMIT 1",
                (session,),
            ).fetchone()
            if last_row:
                current_account = str(last_row[0])

        for acc in accounts:
            name = acc["name"]
            gid = l2g.get(name)
            kind, fp, blocked = profiles[name]
            data = cache.get(name, {})
            if data.get("token_fp", "") != fp:
                data = {}
            if data.get("source") == "native statusline":
                data = {}
            seen = _opt_float(data.get("checked_at")) or 0.0
            claim = str(data.get("representative_claim") or "")

            by_key: dict[str, WindowSnapshot] = {}
            for key in ("five_hour", "seven_day"):
                pct = _opt_float(data.get(key + "_pct"))
                reset = _opt_float(data.get(key + "_reset"))
                wstat = data.get(key + "_status")
                if wstat == "rejected":
                    pct = 100.0
                by_key[key] = build_window_snapshot(
                    key,
                    pct,
                    reset,
                    seen,
                    data.get("source", "cache" if data else None),
                    requested_model=model,
                    now=cur_t,
                    status=wstat,
                )

            if data.get("status") == "LIMITED" and not any(
                w.pct is not None and w.pct >= 100.0 for w in by_key.values()
            ):
                key = claim if re.fullmatch(r"seven_day_[a-z0-9_-]+", claim) else "limit"
                reset = _opt_float(data.get("unified_reset")) or (
                    by_key[claim].reset_at if claim in by_key else None
                )
                by_key[key] = build_window_snapshot(
                    key,
                    100.0,
                    reset,
                    seen,
                    "cache",
                    requested_model=model,
                    now=cur_t,
                    status="rejected",
                )

            for r in db.execute(
                "SELECT * FROM windows WHERE account=? AND generation=?",
                (name, fp),
            ):
                key = r["name"]
                if key == "auth":
                    blocked = (
                        f"run claude-hub token {name}"
                        if fp
                        else f"run claude-hub launch {name} --login auth login"
                    )
                    continue
                prev_obs = by_key[key].observed_at if key in by_key else None
                if float(r["seen"] or 0.0) >= float(prev_obs or 0.0):
                    by_key[key] = build_window_snapshot(
                        key,
                        r["pct"],
                        r["resets"],
                        r["seen"],
                        r["source"],
                        requested_model=model,
                        now=cur_t,
                        delta=float(r["delta"] or 0.0),
                        burn_rate_per_h=_opt_float(r["burn_rate"]),
                        unavailable=bool(r["unavailable"]),
                        status=r["status"],
                        scope_id=r["scope_id"],
                    )

            # Reconcile cross-machine global_windows keyed by global_account_id
            # (works even when remote machine uses a different setup token fingerprint!).
            if gid:
                for gw in db.execute(
                    "SELECT * FROM global_windows WHERE global_account_id=?",
                    (gid,),
                ):
                    key = str(gw["window_name"])
                    cur_w = by_key.get(key)
                    existing_state = (
                        QuotaWindowState(
                            global_account_id=gid,
                            window_name=key,
                            scope_id=str(cur_w.scope_id or ""),
                            pct=cur_w.pct,
                            resets_at=cur_w.reset_at,
                            reset_generation=compute_reset_generation(cur_w.reset_at),
                            status="rejected" if cur_w.state == "exhausted" else "allowed",
                            observed_at=float(cur_w.observed_at or 0.0),
                            confidence=cur_w.confidence,
                            burn_rate=cur_w.burn_rate_per_h,
                            source_machine=mid,
                        )
                        if (cur_w is not None and cur_w.observed_at is not None and cur_w.pct is not None)
                        else None
                    )
                    rec_out = reconcile_quota_window(
                        existing_state,
                        global_account_id=gid,
                        window_name=key,
                        scope_id=str(gw["scope_id"] or ""),
                        pct=_opt_float(gw["pct"]),
                        resets_at=_opt_float(gw["resets_at"]),
                        status=gw["status"],
                        observed_at=_opt_float(gw["observed_at"]),
                        confidence=float(gw["confidence"] if gw["confidence"] is not None else 1.0),
                        burn_rate=_opt_float(gw["burn_rate"]),
                        source_machine=str(gw["source_machine"] or "cloud"),
                        now=cur_t,
                    )
                    if rec_out.accepted:
                        rw = rec_out.window
                        by_key[key] = build_window_snapshot(
                            key,
                            rw.pct,
                            rw.resets_at,
                            rw.observed_at,
                            f"cloud:{rw.source_machine}" if rw.source_machine else "cloud",
                            requested_model=model,
                            now=cur_t,
                            burn_rate_per_h=rw.burn_rate,
                            status=rw.status,
                            scope_id=rw.scope_id or None,
                        )

            if acc.get("five_hour_applicable") is False and by_key["five_hour"].state == "unknown":
                by_key["five_hour"] = build_window_snapshot(
                    "five_hour",
                    None,
                    None,
                    0.0,
                    "profile",
                    requested_model=model,
                    now=cur_t,
                    unavailable=True,
                )

            latest_seen = max([seen] + [float(w.observed_at or 0.0) for w in by_key.values()])
            probe = get_cached_probe(name, pathlib.Path(acc["config_dir"]), home=home, now=cur_t)
            if probe and probe.token_fp == fp and probe.status != "OK" and probe.probed_at >= latest_seen:
                blocked = blocked or f"probe {probe.status}"
            if data.get("status") == "REVOKED":
                blocked = (
                    f"run claude-hub token {name}"
                    if fp
                    else f"run claude-hub launch {name} --login auth login"
                )

            # Check model-specific capability row (local + global reconciled by observed_at)
            mc_state: str | None = None
            mc_reason: str | None = None
            mc_reset: float | None = None
            mc_seen = 0.0
            if fam:
                mc = db.execute(
                    "SELECT state, reason, resets_at, seen FROM model_capabilities WHERE account=? AND model_family=?",
                    (name, fam),
                ).fetchone()
                if mc is not None:
                    mc_state = mc["state"]
                    mc_reason = mc["reason"]
                    mc_reset = _opt_float(mc["resets_at"])
                    mc_seen = float(mc["seen"] or 0.0)
                if gid:
                    gmc = db.execute(
                        "SELECT state, reason, resets_at, observed_at FROM global_model_capabilities "
                        "WHERE global_account_id=? AND model_family=?",
                        (gid, fam),
                    ).fetchone()
                    if gmc is not None and float(gmc["observed_at"] or 0.0) >= mc_seen:
                        mc_state = gmc["state"]
                        mc_reason = gmc["reason"]
                        mc_reset = _opt_float(gmc["resets_at"])

            c_state, c_until, c_streak = (circuit_states or {}).get(name, ("CLOSED", None, 0))
            candidates.append(
                AccountCandidate(
                    account=name,
                    priority=int(acc.get("priority", 99)),
                    credential_kind=kind,
                    credential_blocked=blocked or None,
                    windows=list(by_key.values()),
                    model_cap_state=mc_state,
                    model_cap_reason=mc_reason,
                    model_cap_resets_at=mc_reset,
                    active_sessions=busy[name],
                    retry_until=_opt_float(data.get("retry_until")),
                    circuit_state=c_state,
                    circuit_until=c_until,
                    failure_streak=c_streak,
                    recent_selections=recent_sel[name],
                )
            )

        decision = select_from_candidates(
            candidates,
            now=cur_t,
            model=model,
            policy=policy,
            threshold=eff_threshold,
            dynamic_margin=dynamic_margin,
            current_account=current_account,
            cache_warm=cache_warm,
            proactive=proactive,
            allow_grace_tier=allow_grace_tier,
            exclude=exclude,
            pool=pool,
            estimated_cost_pct=estimated_cost_pct,
        )

        if cloud_stale:
            stale_note = "cloud offline — conservative margin"
            decision = dataclasses.replace(
                decision,
                cloud_stale=True,
                reason=f"{decision.reason} · {stale_note}" if decision.reason else stale_note,
            )

        # Transactional global reservation via Cloudflare coordinator when connected
        if reserve and cloud_connected and decision.selected:
            excl = exclude or set()
            min_tier = 1 if allow_grace_tier else 2
            viable = sorted(
                [e for e in decision.accounts if e.account not in excl and e.tier >= min_tier],
                key=lambda e: e.rank,
                reverse=True,
            )
            req_cands = []
            for e in viable:
                gid = l2g.get(e.account)
                if not gid:
                    continue
                acc_obj = next((a for a in accounts if a["name"] == e.account), None)
                req_cands.append(
                    {
                        "global_account_id": gid,
                        "local_profile": e.account,
                        "score": round(e.score, 3),
                        "base_threshold": float(eff_threshold),
                        "dynamic_margin": bool(dynamic_margin),
                        "priority": int(acc_obj.get("priority", 99)) if acc_obj else 99,
                    }
                )
            if req_cands:
                idemp = f"res-{mid}-{session or 'launch'}-{uuid.uuid4().hex[:10]}"
                resp = None
                with contextlib.suppress(Exception):
                    resp = request_global_reservation(
                        home,
                        idempotency_key=idemp,
                        candidates=req_cands,
                        session_id=session,
                        model=model or None,
                        estimated_cost_pct=max(3.0, estimated_cost_pct),
                        ttl_s=45.0,
                        timeout=1.2,
                    )
                if isinstance(resp, dict) and "granted" in resp:
                    if resp.get("granted"):
                        res_obj = resp.get("reservation") or {}
                        sel_prof = str(resp.get("selected_local_profile") or decision.selected)
                        if sel_prof not in {a["name"] for a in accounts}:
                            sel_prof = g2l.get(str(res_obj.get("global_account_id") or ""), decision.selected)
                        reason_txt = decision.reason or str(resp.get("reason") or "global reservation")
                        if "global reservation" not in reason_txt:
                            reason_txt = f"{reason_txt} · global reservation"
                        decision = dataclasses.replace(
                            decision,
                            selected=sel_prof,
                            reason=reason_txt,
                            reservation_id=str(res_obj.get("reservation_id") or "") or None,
                            fencing_token=int(res_obj["fencing_token"]) if res_obj.get("fencing_token") is not None else None,
                            cloud_coordinated=True,
                        )
                    else:
                        decision = dataclasses.replace(
                            decision,
                            selected=None,
                            reason=str(resp.get("reason") or "all accounts reserved globally"),
                            ready_at=_opt_float(resp.get("earliest_ready_at")) or decision.ready_at,
                            cloud_coordinated=True,
                        )

        if reserve:
            if decision.selected:
                sel_gid = l2g.get(decision.selected)
                acquire_lease(
                    db,
                    account=decision.selected,
                    global_account_id=sel_gid,
                    ttl=30.0,
                    session=session,
                    model=model or None,
                    machine=mid,
                    now=cur_t,
                )
                event(
                    db,
                    "selected",
                    account=decision.selected,
                    global_account_id=sel_gid,
                    session=session,
                    project=project,
                    model=model or None,
                    reason=decision.reason,
                    machine=mid,
                    now=cur_t,
                )
            else:
                event(
                    db,
                    "unavailable",
                    session=session,
                    project=project,
                    model=model or None,
                    reason=" / ".join(f"{a.account} {a.reason}" for a in decision.accounts),
                    machine=mid,
                    now=cur_t,
                )

    return decision


def raise_if_unavailable(decision: ScheduleDecision) -> str:
    if decision.selected:
        return decision.selected
    when = decision.ready_at
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(when)) if when else "unknown"
    raise NoEligibleAccountError(
        "No eligible profile. Earliest known reset "
        + stamp
        + ". "
        + " / ".join(f"{a.account} {a.reason}" for a in decision.accounts),
        details=decision.to_dict(),
    )
