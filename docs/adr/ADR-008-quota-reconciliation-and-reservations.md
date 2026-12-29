# ADR-008: Quota Reconciliation & Transactional Cross-Machine Reservations

- **Status:** Accepted (v1.1.0)
- **Date:** 2026-12-29

## Context
Two computers sharing the same Claude subscription accounts independently observe provider rate-limit headers and start concurrent sessions. Naive merging either sums percentages (double-counting) or lets stale observations overwrite fresher/exhausted state, while eventually-consistent leases allow simultaneous launches on two computers to over-commit the same remaining capacity.

## Decision

### 1. Deterministic Quota Reconciliation (`reconcile.py` & `cloud/src/reconcile.ts`)
Both local SQLite and the Cloudflare Durable Object apply identical deterministic reconciliation rules keyed by `(global_account_id, window_name, scope_id)`:
- Provider utilization percentages are **reconciled**, never summed across machines.
- `reset_generation = floor(reset_at / 300) * 300` groups minor clock/header jitter within a single provider window while cleanly detecting real resets (`> 300s` shift).
- Future-skewed timestamps are clamped to `server_now + 60s`.
- **Rules:**
  1. Strictly newer `reset_generation` (`+300s`) with non-regressing observation timestamp replaces the previous cycle.
  2. Strictly older `reset_generation` (`-300s`) is discarded.
  3. Within the same `reset_generation`:
     - Out-of-order observations older by `> 5s` are ignored.
     - Simultaneous observations within `15s` take conservative `max(pct)` and preserve `rejected` status.
     - An exhausted (`rejected` or `pct >= 100`) window is never reopened within the same cycle unless a fresher (`+15s`) provider observation explicitly reports `allowed` with `pct < 95`.
     - Otherwise, the fresher provider observation wins (supporting genuine rolling-window decay).
  4. An elapsed `reset_at` without a fresh post-reset observation is marked `reset_unconfirmed` (never assumed to be a confirmed `0%`).

### 2. Transactional Reservations (`transactionSync` + Fencing Tokens)
- Scheduling reservations use `ctx.storage.transactionSync` inside the single-writer Durable Object:
  - Idempotent on `idempotency_key` (retries return the exact original grant).
  - Atomically expires stale leases (`expires_at <= now`), sums active cross-machine `estimated_cost_pct` and active session counts per `global_account_id`, validates candidate eligibility against authoritative `quota_windows` + `model_capabilities`, allocates a monotonic `fencing_token`, commits the reservation, writes to `event_log`, and broadcasts immediately to connected peers.
  - Renewals and releases verify `(reservation_id, fencing_token)`.
- When offline/disconnected from the coordinator, the local scheduler degrades conservatively (adds `+5pp` offline safety margin on shared accounts and marks decisions `cloud_stale=True`), never pretending global strong consistency while partitioned.
