"""Deterministic multi-device quota window reconciliation.

Mirrors ``cloud/src/reconcile.ts`` identically so local SQLite and the Cloudflare Durable
Object always converge to the exact same reconciled quota state regardless of arrival order.
"""

from __future__ import annotations

import dataclasses
import math
import time
from typing import Any

MAX_FUTURE_SKEW_S = 60.0
RESET_GEN_BUCKET_S = 300
SIMULTANEOUS_WINDOW_S = 15.0
OUT_OF_ORDER_GRACE_S = 5.0


def compute_reset_generation(resets_at: float | None) -> int:
    """Bucket a reset epoch to 5-minute granularity to absorb minor provider jitter."""
    if resets_at is None or not math.isfinite(resets_at) or resets_at <= 0:
        return 0
    return int(math.floor(resets_at / RESET_GEN_BUCKET_S)) * RESET_GEN_BUCKET_S


@dataclasses.dataclass(frozen=True)
class QuotaWindowState:
    global_account_id: str
    window_name: str
    scope_id: str = ""
    pct: float | None = None
    resets_at: float | None = None
    reset_generation: int = 0
    status: str | None = None  # allowed | allowed_warning | rejected
    observed_at: float = 0.0
    confidence: float = 1.0
    burn_rate: float | None = None
    source_machine: str = ""
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ReconcileOutcome:
    accepted: bool
    reason: str
    window: QuotaWindowState
    significant_change: bool


def is_reset_unconfirmed(window: QuotaWindowState, *, now: float | None = None) -> bool:
    """True if a window's reset timestamp has elapsed without a fresher post-reset observation.

    A predicted reset is NEVER treated as a confirmed 0% measurement.
    """
    cur = time.time() if now is None else now
    return bool(
        window.resets_at is not None
        and window.resets_at <= cur
        and window.observed_at < window.resets_at
    )


def reconcile_quota_window(
    existing: QuotaWindowState | None,
    *,
    global_account_id: str,
    window_name: str,
    scope_id: str = "",
    pct: float | None,
    resets_at: float | None = None,
    status: str | None = None,
    observed_at: float | None = None,
    confidence: float = 1.0,
    burn_rate: float | None = None,
    source_machine: str = "",
    now: float | None = None,
) -> ReconcileOutcome:
    """Reconcile an incoming provider quota observation against existing global state.

    Guarantees:
      * Provider percentages are reconciled, NEVER summed across devices (80% + 85% = 85%).
      * Strictly newer provider reset cycles replace prior cycles.
      * Strictly older reset cycles or out-of-order observations are ignored.
      * Simultaneous reports (within 15s) take conservative ``max(pct)`` and keep ``rejected``.
      * An active exhausted window cannot be reopened in the same cycle by stale readings.
    """
    cur = time.time() if now is None else now
    raw_obs = cur if observed_at is None else float(observed_at)
    clamped_obs = min(raw_obs, cur + MAX_FUTURE_SKEW_S)
    in_reset = float(resets_at) if (resets_at is not None and math.isfinite(float(resets_at)) and float(resets_at) > 0) else None
    in_gen = compute_reset_generation(in_reset)
    if status == "rejected" and pct is None:
        in_pct: float | None = 100.0
    elif pct is not None and math.isfinite(float(pct)):
        in_pct = max(0.0, min(100.0, float(pct)))
    else:
        in_pct = None
    in_status = status if status is not None else ("rejected" if (in_pct is not None and in_pct >= 100.0) else "allowed")
    in_conf = max(0.1, min(1.0, float(confidence))) if math.isfinite(float(confidence)) else 1.0
    in_burn = float(burn_rate) if (burn_rate is not None and math.isfinite(float(burn_rate))) else None

    if existing is None:
        created = QuotaWindowState(
            global_account_id=global_account_id,
            window_name=window_name,
            scope_id=scope_id or "",
            pct=in_pct,
            resets_at=in_reset,
            reset_generation=in_gen,
            status=in_status,
            observed_at=clamped_obs,
            confidence=in_conf,
            burn_rate=in_burn,
            source_machine=source_machine,
            version=1,
        )
        sig = in_status == "rejected" or (in_pct is not None and in_pct >= 80.0)
        return ReconcileOutcome(True, "initial_observation", created, sig)

    ex_gen = existing.reset_generation or compute_reset_generation(existing.resets_at)

    # 1. Strictly newer reset generation (provider rolled the window)
    if in_gen > 0 and ex_gen > 0 and in_gen > ex_gen + RESET_GEN_BUCKET_S:
        if clamped_obs < existing.observed_at - 30.0:
            return ReconcileOutcome(False, "timestamp_regressed_despite_reset_gen", existing, False)
        nxt = QuotaWindowState(
            global_account_id=existing.global_account_id,
            window_name=existing.window_name,
            scope_id=existing.scope_id,
            pct=in_pct,
            resets_at=in_reset,
            reset_generation=in_gen,
            status=in_status,
            observed_at=clamped_obs,
            confidence=in_conf,
            burn_rate=in_burn,
            source_machine=source_machine,
            version=existing.version + 1,
        )
        return ReconcileOutcome(True, "new_reset_generation", nxt, True)

    # 2. Strictly older reset generation -> discard stale cycle
    if in_gen > 0 and ex_gen > 0 and in_gen < ex_gen - RESET_GEN_BUCKET_S:
        return ReconcileOutcome(False, "stale_reset_generation", existing, False)

    # 3. Same reset generation (or one side lacks reset_at)
    time_delta = clamped_obs - existing.observed_at

    if time_delta < -OUT_OF_ORDER_GRACE_S and existing.pct is not None:
        return ReconcileOutcome(False, "out_of_order_older_observation", existing, False)

    # Exhaustion lock protection in same cycle
    ex_exhausted = (
        (existing.status == "rejected" or (existing.pct is not None and existing.pct >= 100.0))
        and (existing.resets_at is None or existing.resets_at > cur)
    )
    if ex_exhausted and in_status != "rejected" and (in_pct is None or in_pct < 100.0) and not (
        time_delta > SIMULTANEOUS_WINDOW_S
        and in_status == "allowed"
        and in_pct is not None
        and in_pct < 95.0
    ):
        return ReconcileOutcome(False, "exhaustion_guard_same_cycle", existing, False)

    # Simultaneous / near-concurrent observations -> conservative max(pct) & keep rejected
    if abs(time_delta) <= SIMULTANEOUS_WINDOW_S:
        if existing.pct is None:
            merged_pct = in_pct
        elif in_pct is None:
            merged_pct = existing.pct
        else:
            merged_pct = max(existing.pct, in_pct)

        if existing.status == "rejected" or in_status == "rejected":
            merged_status = "rejected"
        elif existing.status == "allowed_warning" or in_status == "allowed_warning":
            merged_status = "allowed_warning"
        else:
            merged_status = in_status

        merged_reset = (
            in_reset
            if (in_reset is not None and (existing.resets_at is None or in_reset > existing.resets_at))
            else existing.resets_at
        )
        if merged_pct == existing.pct and merged_status == existing.status and merged_reset == existing.resets_at:
            return ReconcileOutcome(False, "duplicate_simultaneous_no_change", existing, False)

        delta_pct = abs(merged_pct - existing.pct) if (existing.pct is not None and merged_pct is not None) else 0.0
        nxt = QuotaWindowState(
            global_account_id=existing.global_account_id,
            window_name=existing.window_name,
            scope_id=existing.scope_id,
            pct=merged_pct,
            resets_at=merged_reset,
            reset_generation=compute_reset_generation(merged_reset) or ex_gen,
            status=merged_status,
            observed_at=max(existing.observed_at, clamped_obs),
            confidence=max(existing.confidence, in_conf),
            burn_rate=in_burn if in_burn is not None else existing.burn_rate,
            source_machine=source_machine,
            version=existing.version + 1,
        )
        return ReconcileOutcome(
            True,
            "simultaneous_conservative_max",
            nxt,
            merged_status != existing.status or delta_pct >= 3.0,
        )

    # Strictly newer observation in the same cycle
    delta_pct = abs(in_pct - existing.pct) if (existing.pct is not None and in_pct is not None) else 0.0
    calc_burn = in_burn if in_burn is not None else existing.burn_rate
    if (
        calc_burn is None
        and existing.pct is not None
        and in_pct is not None
        and in_pct > existing.pct
        and 30.0 <= time_delta <= 7200.0
    ):
        calc_burn = round(min(100.0, ((in_pct - existing.pct) / time_delta) * 3600.0), 2)

    nxt = QuotaWindowState(
        global_account_id=existing.global_account_id,
        window_name=existing.window_name,
        scope_id=existing.scope_id,
        pct=in_pct if in_pct is not None else existing.pct,
        resets_at=in_reset if in_reset is not None else existing.resets_at,
        reset_generation=in_gen or ex_gen,
        status=in_status,
        observed_at=clamped_obs,
        confidence=in_conf,
        burn_rate=calc_burn,
        source_machine=source_machine,
        version=existing.version + 1,
    )
    sig = (
        nxt.status != existing.status
        or delta_pct >= 3.0
        or (nxt.pct is not None and nxt.pct >= 90.0)
    )
    return ReconcileOutcome(True, "newer_observation", nxt, sig)
