"""Multi-day discrete-event scheduling simulator comparing quota strategies quantitatively.

Simulates 7 days (168 hours) across 6 Claude accounts with staggered weekly resets
(deliberately unaligned with static priority), 5-hour rolling windows, mixed Opus/Sonnet/Fable
workloads (Fable eligible on 2/6 accounts), and 4 concurrent sessions on an identical
pre-generated workload trace so every policy is compared apples-to-apples.

Run: ``uv run python scripts/sim_scheduler.py``
"""

from __future__ import annotations

import dataclasses
import json
import random
from typing import Any

from claude_hub.models import model_family
from claude_hub.scheduler import (
    AccountCandidate,
    build_window_snapshot,
    select_from_candidates,
)


@dataclasses.dataclass
class SimAccount:
    name: str
    priority: int
    fable_eligible: bool
    pct_5h: float = 0.0
    reset_5h: float = 0.0
    pct_7d: float = 0.0
    reset_7d: float = 0.0
    pct_7d_fable: float = 0.0
    burn_rate_5h: float = 0.0
    burn_rate_7d: float = 0.0
    last_obs: float = 0.0
    active_sessions: int = 0
    recent_selections: int = 0
    total_spent_7d: float = 0.0
    wasted_expiring_7d: float = 0.0


@dataclasses.dataclass
class SimResult:
    policy: str
    turns_requested: int
    turns_completed: int
    turns_blocked: int
    quota_429_interruptions: int
    account_switches: int
    cache_cold_misses: int
    total_7d_capacity_used: float
    wasted_expiring_7d_pct: float
    utilization_efficiency_pct: float
    fable_completed: int
    fable_requested: int

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _generate_trace(days: int, seed: int) -> list[tuple[int, int, str, float, float, float]]:
    """Pre-generate deterministic workload events ``(tick, session_idx, model, c5, c7, cf)``."""
    rng = random.Random(seed)
    step_s = 300.0
    total_ticks = int((days * 86400) // step_s)
    models = ("claude-opus-5-6", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2")
    trace: list[tuple[int, int, str, float, float, float]] = []
    for tick in range(total_ticks):
        hour = int(((tick * step_s) % 86400) // 3600)
        # ~65-75% of 6-account weekly capacity: realistic heavy developer workload
        prob = 0.24 if (9 <= hour <= 22) else 0.11
        for sidx, mdl in enumerate(models):
            if rng.random() > prob:
                continue
            fam = model_family(mdl)
            if fam == "fable":
                c5, c7, cf = rng.uniform(1.6, 3.0), rng.uniform(0.5, 1.1), rng.uniform(0.9, 1.8)
            elif fam == "opus":
                c5, c7, cf = rng.uniform(0.9, 2.0), rng.uniform(0.35, 0.75), 0.0
            else:
                c5, c7, cf = rng.uniform(0.35, 0.9), rng.uniform(0.15, 0.35), 0.0
            trace.append((tick, sidx, mdl, c5, c7, cf))
    return trace


def run_simulation(
    policy: str,
    *,
    days: int = 7,
    seed: int = 42,
    threshold: float = 96.0,
    dynamic_margin: bool = True,
) -> SimResult:
    t0 = 1_800_000_000.0
    step_s = 300.0
    total_ticks = int((days * 86400) // step_s)
    trace = _generate_trace(days, seed)
    by_tick: dict[int, list[tuple[int, str, float, float, float]]] = {}
    for tick, sidx, mdl, c5, c7, cf in trace:
        by_tick.setdefault(tick, []).append((sidx, mdl, c5, c7, cf))

    # 6 accounts with resets unaligned with static priority order (priority 1 resets LAST, priority 6 resets FIRST)
    accounts = [
        SimAccount("acct1", 1, fable_eligible=True, pct_7d=15.0, reset_7d=t0 + 6.5 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
        SimAccount("acct2", 2, fable_eligible=False, pct_7d=10.0, reset_7d=t0 + 5.2 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
        SimAccount("acct3", 3, fable_eligible=False, pct_7d=20.0, reset_7d=t0 + 4.0 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
        SimAccount("acct4", 4, fable_eligible=True, pct_7d=25.0, reset_7d=t0 + 2.8 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
        SimAccount("acct5", 5, fable_eligible=False, pct_7d=30.0, reset_7d=t0 + 1.6 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
        SimAccount("acct6", 6, fable_eligible=False, pct_7d=25.0, reset_7d=t0 + 0.8 * 86400, reset_5h=t0 + 5 * 3600, last_obs=t0),
    ]
    by_name = {a.name: a for a in accounts}
    sessions: list[dict[str, Any]] = [
        {"acct": None, "warm": False} for _ in range(4)
    ]

    turns_req = 0
    turns_ok = 0
    turns_blocked = 0
    hard_429s = 0
    switches = 0
    cold_misses = 0
    fable_req = 0
    fable_ok = 0

    for tick in range(total_ticks):
        now = t0 + tick * step_s
        for a in accounts:
            if now >= a.reset_5h:
                a.pct_5h = 0.0
                a.reset_5h = now + 5 * 3600
                a.burn_rate_5h *= 0.2
            if now >= a.reset_7d:
                a.wasted_expiring_7d += max(0.0, 100.0 - a.pct_7d)
                a.pct_7d = 0.0
                a.pct_7d_fable = 0.0
                a.reset_7d = now + 7 * 86400
                a.burn_rate_7d *= 0.2

        for sidx, mdl, c5, c7, cf in by_tick.get(tick, ()):
            turns_req += 1
            fam = model_family(mdl)
            if fam == "fable":
                fable_req += 1
            sess = sessions[sidx]

            cands = []
            for a in accounts:
                wins = [
                    build_window_snapshot(
                        "five_hour",
                        a.pct_5h,
                        a.reset_5h,
                        a.last_obs,
                        "router",
                        requested_model=mdl,
                        now=now,
                        burn_rate_per_h=a.burn_rate_5h,
                    ),
                    build_window_snapshot(
                        "seven_day",
                        a.pct_7d,
                        a.reset_7d,
                        a.last_obs,
                        "router",
                        requested_model=mdl,
                        now=now,
                        burn_rate_per_h=a.burn_rate_7d,
                    ),
                ]
                if a.fable_eligible:
                    wins.append(
                        build_window_snapshot(
                            "seven_day_fable",
                            a.pct_7d_fable,
                            a.reset_7d,
                            a.last_obs,
                            "router",
                            requested_model=mdl,
                            now=now,
                        )
                    )
                mc_state = ("allowed" if a.fable_eligible else "plan_ineligible") if fam == "fable" else None
                cands.append(
                    AccountCandidate(
                        account=a.name,
                        priority=a.priority,
                        credential_kind="setup",
                        credential_blocked=None,
                        windows=wins,
                        model_cap_state=mc_state,
                        active_sessions=a.active_sessions,
                        recent_selections=a.recent_selections,
                    )
                )

            cur_acct = sess["acct"]
            dec = select_from_candidates(
                cands,
                now=now,
                model=mdl,
                policy=policy,
                threshold=threshold,
                dynamic_margin=dynamic_margin,
                current_account=cur_acct,
                cache_warm=sess["warm"],
                proactive=cur_acct is not None,
                allow_grace_tier=False,
            )
            chosen_name = dec.selected
            if chosen_name is None:
                dec_g = select_from_candidates(
                    cands,
                    now=now,
                    model=mdl,
                    policy=policy,
                    threshold=threshold,
                    dynamic_margin=dynamic_margin,
                    current_account=cur_acct,
                    proactive=False,
                    allow_grace_tier=True,
                )
                chosen_name = dec_g.selected

            if chosen_name is None:
                turns_blocked += 1
                continue

            if cur_acct is not None and chosen_name != cur_acct:
                switches += 1
                cold_misses += 1
                by_name[cur_acct].active_sessions = max(0, by_name[cur_acct].active_sessions - 1)
                by_name[chosen_name].active_sessions += 1
                sess["warm"] = False
            elif cur_acct is None:
                by_name[chosen_name].active_sessions += 1
                cold_misses += 1
                sess["warm"] = False
            else:
                sess["warm"] = True

            sess["acct"] = chosen_name
            a = by_name[chosen_name]
            a.recent_selections += 1

            if a.pct_5h + c5 > 100.0 or a.pct_7d + c7 > 100.0 or (fam == "fable" and a.pct_7d_fable + cf > 100.0):
                hard_429s += 1
                a.pct_5h = min(100.0, a.pct_5h + c5)
                a.pct_7d = min(100.0, a.pct_7d + c7)
                if fam == "fable":
                    a.pct_7d_fable = min(100.0, a.pct_7d_fable + cf)
                a.last_obs = now
                turns_blocked += 1
                continue

            a.pct_5h += c5
            a.pct_7d += c7
            a.total_spent_7d += c7
            if fam == "fable":
                a.pct_7d_fable += cf
                fable_ok += 1
            a.burn_rate_5h = 0.3 * (c5 * (3600.0 / step_s)) + 0.7 * a.burn_rate_5h
            a.burn_rate_7d = 0.3 * (c7 * (3600.0 / step_s)) + 0.7 * a.burn_rate_7d
            a.last_obs = now
            turns_ok += 1

    total_spent = sum(a.total_spent_7d for a in accounts)
    total_wasted = sum(a.wasted_expiring_7d for a in accounts)
    eff = (total_spent / max(1.0, total_spent + total_wasted)) * 100.0

    return SimResult(
        policy=policy,
        turns_requested=turns_req,
        turns_completed=turns_ok,
        turns_blocked=turns_blocked,
        quota_429_interruptions=hard_429s,
        account_switches=switches,
        cache_cold_misses=cold_misses,
        total_7d_capacity_used=round(total_spent, 1),
        wasted_expiring_7d_pct=round(total_wasted, 1),
        utilization_efficiency_pct=round(eff, 1),
        fable_completed=fable_ok,
        fable_requested=fable_req,
    )


def compare_all_policies(*, days: int = 7, seed: int = 42) -> list[SimResult]:
    return [run_simulation(pol, days=days, seed=seed) for pol in ("smart", "headroom", "priority", "round_robin")]


if __name__ == "__main__":
    results = compare_all_policies(days=7, seed=42)
    print(json.dumps([r.to_dict() for r in results], indent=2))
