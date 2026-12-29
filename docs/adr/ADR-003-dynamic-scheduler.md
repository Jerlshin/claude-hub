# ADR-003: Dynamic Quota-Aware Scheduling Engine

**Status:** Accepted (2026-12-29)

## Context
Prior versions split scheduling across two incompatible implementations (`usage.py:select_best_account` with a static 96% cutoff, and `admission.py:decide` with launch-only static reserves). Neither computed burn-rate velocity, dynamic safety margins, cache-warmth switching penalties, or circuit-breaker health scoring.

## Decision
Implement a single unified `scheduler.py` engine used by both launch admission (`pool`/`run`) and live routing (`router.py`):
1. Score eligible accounts by earliest-expiring usable capacity (`usable_7d / max(1, hours_to_7d_reset) * five_h_gate`) plus active 5h completion preference, minus concurrency and health penalties, plus session affinity / cache-warmth bonus.
2. Compute dynamic effective thresholds per account based on observation confidence, concurrent active sessions/leases, EWMA burn velocity, and proximity to reset (allowing high-confidence expiring capacity to operate near 98.5% while widening safety margins under heavy concurrent bursts or stale telemetry), while honoring explicit `--threshold N` hard caps.
3. Enforce anti-oscillation hysteresis so healthy sessions stay pinned unless headroom/runway crosses safety margins or a significantly superior expiring account crosses the switch hysteresis delta.
4. Emit a structured `ScheduleDecision` explaining every factor in plain text and JSON.

## Consequences
- Quantitatively reduces wasted expiring quota and 429 interruptions across multi-day multi-account workloads.
- Every selection decision is inspectable via `pool --dry-run --json`, `tui`, and router event logs.
