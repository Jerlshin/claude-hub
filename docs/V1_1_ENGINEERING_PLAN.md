# Claude Hub v1.1.0 — Distributed State & Global Coordination Engineering Plan

**Branch:** `feat/v1.1-distributed-sync` (branched from `v1.0.0` at `8d24dab`)
**Target Release:** `v1.1.0`

## Milestones

- [x] **Phase 1 — v1.0.0 Audit & Cloudflare Research**
  - Audited credential-fingerprint coupling in `ledger.py`, `scheduler.py`, `usage.py`, `router.py`, and native `oauthAccount` identity fields across real local profiles.
  - Verified Cloudflare Workers Free plan Durable Objects SQLite + WebSocket Hibernation API limits (100k req/day with 20:1 WS ratio, 13k GB-s/day with 0 during hibernation, 5M SQL reads/day, 100k SQL writes/day, 5 GB storage).
- [x] **Phase 2 — Global Identity, Reconciliation & Coordination ADRs**
  - Authored `ADR-006` (Global Account Identity), `ADR-007` (Cloudflare DO Hibernation Coordinator), `ADR-008` (Quota Reconciliation & Transactional Reservations), and `docs/research/2026-12-cloudflare-distributed-sync.md`.
- [ ] **Phase 3 — Cloudflare Worker + SQLite Durable Object (`cloud/`)**
  - TypeScript Worker + `HubCoordinator` Durable Object with SQLite storage, WebSocket Hibernation (`acceptWebSocket`, `setWebSocketAutoResponse`), device bootstrap/invite/enrollment/revocation, dual firewall, deterministic quota reconciliation, `transactionSync` fencing-token reservations, incremental `event_log` catch-up & snapshot recovery, daily compaction alarm, resource counters, and `workerd`/Vitest tests.
- [ ] **Phase 4 — Local Global Identity, Quota Reconciliation & SQLite Schema v3**
  - `src/claude_hub/identity.py`: verified native identity (`org_hash` + `account_hash`), email-hash/profile hints, collision prevention, explicit profile linking (`accounts link`), credential-vs-account separation.
  - `src/claude_hub/reconcile.py`: deterministic quota reconciliation mirroring `cloud/src/reconcile.ts`.
  - `src/claude_hub/ledger.py`: lossless SQLite Schema v2→v3 migration (`activity.sqlite3.v2.bak` + `rollback_v3_to_v2`), `account_identities`, `global_windows`, `global_model_capabilities`, `global_reservations`, `sync_outbox`, `cloud_devices`, `cloud_profile_bindings`, `analytics_daily_rollup`, and `global_account_id` columns.
- [ ] **Phase 5 — Local Asyncio Sync Daemon (`src/claude_hub/cloud_sync.py`)**
  - Single per-machine persistent `wss://` daemon with `websockets>=14.0` + `permessage-deflate`, urgency-tiered durable outbox (`immediate` <50ms, `batched` 15s/25 items), 55s hibernation-friendly auto-response pings, exponential backoff with jitter, catch-up cursors & snapshot recovery, local authenticated IPC (`/_sync/*`) for transactional reservations & instant status.
- [ ] **Phase 6 — Transactional Reservations, Router & Scheduler Integration**
  - Update `scheduler.py`, `router.py`, `usage.py`, `handoff.py`, `capture.py` to consume `global_windows` (token-fingerprint independent!), cross-machine `global_reservations`, transactional coordinator allocation when connected, and conservative local-first degradation when offline.
- [ ] **Phase 7 — Unified Global Analytics, CLI & TUI Extensions**
  - Upgrade `analytics.py` (`--global` / `--local` / `--by machine`, rollup-aware deduplicated queries across timezones and compactions).
  - Upgrade `cli.py`, `doctor.py`, and `tui.py` (`sync init/invite/join/devices/revoke/daemon/doctor/status/now`, `accounts identity/link`, `stats --global/--by machine`, TUI multi-device presence, global reservations, outbox queue, cloud free-tier usage, latency, identity mapping).
- [ ] **Phase 8 — Exhaustive Multi-Device, Fault-Injection & Performance Verification**
  - Multi-device integration suite (3+ simultaneous simulated devices over real WebSocket coordinator), identity edge cases (same account/diff tokens, same name/diff orgs, token rotation, local 401 isolation), quota reconciliation property tests, simultaneous reservation race tests, disconnect/reconnect/catch-up/compaction tests, clock skew, hibernation/restart, and performance benchmarks.
- [ ] **Phase 9 — Cloudflare Deployment & Live Verification**
  - Deploy `cloud/` Worker to authorized Cloudflare Free account (requesting user Cloudflare login only if no auth token exists), run live multi-home verification against deployed `wss://` Durable Object, and document physical MacBook-to-Windows verification gate cleanly.
- [ ] **Phase 10 — Documentation, Cross-Platform CI & GitHub Release v1.1.0**
  - Update docs, deployment/teardown/backup guides, CI workflow (Python 3.10–3.14 on Ubuntu/macOS/Windows + TypeScript Worker tests), PR review, merge, tag `v1.1.0`, and publish GitHub Release.

## Acceptance Matrix (v1.1.0)

| Criterion | Unit / Property | Multi-Device Int | Fault Injection | Cloud Worker (`workerd`) | Live Deployed | Cross-OS CI |
|---|---|---|---|---|---|---|
| 1. Different setup tokens unified by global identity | Pending | Pending | Pending | Pending | Pending | Pending |
| 2. Same profile name / different orgs never merged | Pending | Pending | Pending | Pending | Pending | Pending |
| 3. Local 401 failure isolated from global availability | Pending | Pending | Pending | Pending | Pending | Pending |
| 4. Real-time quota propagation (Mac <-> Win <-> Linux) | Pending | Pending | Pending | Pending | Pending | Pending |
| 5. Quota reconciliation (80% + 85% = 85%, resets, skew) | Pending | Pending | Pending | Pending | Pending | Pending |
| 6. Transactional reservations prevent concurrent races | Pending | Pending | Pending | Pending | Pending | Pending |
| 7. Durable offline outbox + reconnect catch-up/snapshot | Pending | Pending | Pending | Pending | Pending | Pending |
| 8. Unified global & per-machine analytics + compaction | Pending | Pending | Pending | Pending | Pending | Pending |
| 9. Zero secrets/prompts/credentials uploaded (firewall) | Pending | Pending | Pending | Pending | Pending | Pending |
| 10. Cloudflare Free-tier hibernation & resource tracking | Pending | Pending | Pending | Pending | Pending | Pending |
| 11. CLI & TUI multi-device visibility & zero-manual sync | Pending | Pending | Pending | Pending | Pending | Pending |
| 12. Full v1.0.0 regression preservation (282+ tests) | Pending | Pending | Pending | Pending | Pending | Pending |
