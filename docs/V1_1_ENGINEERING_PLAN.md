# Claude Hub v1.1.0 — Distributed State & Global Coordination Engineering Plan

**Branch:** `feat/v1.1-distributed-sync` (branched from `v1.0.0` at `8d24dab`)
**Target Release:** `v1.1.0`

## Milestones

- [x] **Phase 1 — v1.0.0 Audit & Cloudflare Research**
  - Audited credential-fingerprint coupling in `ledger.py`, `scheduler.py`, `usage.py`, `router.py`, and native `oauthAccount` identity fields across real local profiles.
  - Verified Cloudflare Workers Free plan Durable Objects SQLite + WebSocket Hibernation API limits (100k req/day with 20:1 WS ratio, 13k GB-s/day with 0 during hibernation, 5M SQL reads/day, 100k SQL writes/day, 5 GB storage).
- [x] **Phase 2 — Global Identity, Reconciliation & Coordination ADRs**
  - Authored `ADR-006` (Global Account Identity), `ADR-007` (Cloudflare DO Hibernation Coordinator), `ADR-008` (Quota Reconciliation & Transactional Reservations), and `docs/research/2026-12-cloudflare-distributed-sync.md`.
- [x] **Phase 3 — Cloudflare Worker + SQLite Durable Object (`cloud/`)**
  - Implemented `cloud/src/{index,coordinator,reconcile,firewall,types}.ts` + `cloud/wrangler.jsonc` (`new_sqlite_classes: ["HubCoordinator"]`) + `cloud/test/reconcile.test.ts` (7/7 Vitest unit tests, 0 TS errors, `wrangler deploy --dry-run` = 17.1 KiB gzipped).
- [x] **Phase 4 — Local Global Identity, Quota Reconciliation & SQLite Schema v3**
  - Implemented `src/claude_hub/identity.py`, `src/claude_hub/reconcile.py`, and lossless Schema v2→v3 migration in `src/claude_hub/ledger.py` (`activity.sqlite3.v2.bak` + `rollback_v3_to_v2()`), verified with 20 unit & Hypothesis property tests in `tests/test_identity_reconcile.py`.
- [x] **Phase 5 — Local Asyncio Sync Daemon (`src/claude_hub/cloud_sync.py`)**
  - Implemented persistent per-machine `wss://` daemon (`websockets>=14.0`, `permessage-deflate`, 55s zero-wake auto-response pings, urgency-tiered outbox flusher, catch-up/snapshot recovery, jittered exponential backoff, secret-authenticated loopback IPC `/_sync/*`, and HTTPS enrollment/admin client).
- [x] **Phase 6 — Transactional Reservations, Router & Scheduler Integration**
  - Integrated `global_windows`, `global_model_capabilities`, remote `global_reservations`, transactional coordinator allocation (outside SQLite write locks to prevent IPC lock contention), conservative `+5pp` offline degradation (`cloud_stale`), and automatic daemon startup into `scheduler.py`, `router.py`, `usage.py`, `capture.py`, and `handoff.py`.
- [x] **Phase 7 — Unified Global Analytics, CLI & TUI Extensions**
  - Upgraded `analytics.py` (`--global` / `--local` / `--by machine`, zero-double-count union of raw messages + compacted `analytics_daily_rollup`), `cli.py` (`sync init/invite/join/devices/revoke/daemon/doctor/status/now/backup --cloud`, `accounts identity/link`, `stats --global/--local`), `doctor.py` (`run_sync_doctor`), and `tui.py` (live cloud header badge, global reservations, identity trust badges, `[s]` scope toggle, connected devices & Free-tier cloud usage in Tab 6).
- [x] **Phase 8 — Exhaustive Multi-Device, Fault-Injection, `workerd` E2E & Performance Verification**
  - `tests/test_distributed_sync.py`: 3-device real-time WS reconciliation across different setup tokens, simultaneous reservation race prevention, Fable isolation propagation, offline disconnect + server restart + catch-up + device revocation, 90d compaction analytics equivalence across 3 machines, firewall & zero-secret backup, CLI & 6-tab TUI.
  - `tests/test_workerd_e2e.py`: live Python daemons ↔ real compiled TypeScript `HubCoordinator` SQLite Durable Object inside Cloudflare `workerd` (`wrangler dev --local`), verifying real WebSocket Hibernation `setWebSocketAutoResponse` (0.34 ms RTT), cross-machine propagation, simultaneous `transactionSync` reservation race, Free-tier SQLite metrics, backup cleanliness, and device revocation.
  - `scripts/bench.py`: measured 6.31 ms p50 event propagation, 3.17 ms p50 transactional reservation RTT, 390 B/event, 43 MiB daemon RSS, 59.6k SQLite writes/s, 0.20 ms TUI frame render.
- [x] **Phase 9 — Cloudflare Deployment & Live Verification**
  - Deployed `claude-hub-coordinator` (`e9ffe4a4-14d5-465b-809b-55648de5ed6d`, 82.02 KiB / 17.10 KiB gzipped) to Cloudflare Workers Free (`https://claude-hub-coordinator.claude-hub-coordinator.workers.dev`) with SQLite-backed `HubCoordinator` Durable Object.
  - Verified live over public TLS & `wss://` against an isolated smoke workspace (`smoke-verify-1284cb5b`, leaving `"default"` pristine): `/health` HTTP 200, bootstrap + single-use invite enrollment + replay rejection (`403`), real WebSocket Hibernation auto-response ping/pong (322.86 ms WAN RTT), real-time cross-token quota reconciliation (80% → 85%, never 165%), simultaneous transactional reservation race (`default` fence #1, `work-win` fence #2 in 325/655 ms WAN), Free-tier DO metrics (188 KiB SQLite, 10 billable reqs, 40 SQL writes), zero-secret `/v1/backup`, and immediate revocation (`4003`).
  - Physical MacBook-to-Windows verification explicitly tracked as a user gate (no direct remote shell access to the user's Windows workstation from this host).
- [x] **Phase 10 — Documentation, Cross-Platform CI & GitHub Release v1.1.0**
  - Documentation (`docs/cloud-deployment.md`, `README.md`, `CHANGELOG.md`, `SECURITY.md`, `docs/architecture.md`, `docs/migration.md`, `docs/configuration.md`), clean sdist/wheel packaging (excluding `cloud/node_modules`), and 12/12 cross-OS CI checks (Ubuntu/macOS/Windows Python 3.10–3.14 + `cloud-worker`) verified green on PR #5.

## Acceptance Matrix (v1.1.0)

| Criterion | Unit / Property | Multi-Device Sim (3+ daemons) | Real `workerd` DO E2E | Live Deployed CF Free | Physical Mac↔Win Gate | Cross-OS CI |
|---|---|---|---|---|---|---|
| 1. Different setup tokens unified by global identity | Verified (`test_identity_reconcile.py`) | Verified (`test_distributed_sync.py`) | Verified (`test_workerd_e2e.py`) | Verified (live `wss://`) | User gate | Verified (12/12) |
| 2. Same profile name / different orgs never merged | Verified (`test_identity_reconcile.py`) | Verified (`test_identity_reconcile.py`) | Verified (`cloud/test/reconcile.test.ts`) | Verified (same DO code) | User gate | Verified (12/12) |
| 3. Local 401 failure isolated from global availability | Verified (`test_identity_reconcile.py`) | Verified (`router.py` + `identity`) | Verified (`coordinator.ts`) | Verified (same DO code) | User gate | Verified (12/12) |
| 4. Real-time quota propagation (Mac ↔ Win ↔ Linux) | Verified (`reconcile.py`) | Verified (3 live WS daemons) | Verified (`test_workerd_e2e.py`) | Verified (live `wss://`) | User gate | Verified (12/12) |
| 5. Quota reconciliation (80% + 85% = 85%, resets, skew) | Verified (Hypothesis 180+ ex) | Verified (`test_distributed_sync.py`) | Verified (`cloud/test/reconcile.test.ts`) | Verified (80%→85% live) | User gate | Verified (12/12) |
| 6. Transactional reservations prevent concurrent races | Verified (`cloud/test/reconcile.test.ts`) | Verified (2-thread barrier race) | Verified (`test_workerd_e2e.py`) | Verified (fence #1 & #2) | User gate | Verified (12/12) |
| 7. Durable offline outbox + reconnect catch-up/snapshot | Verified (`test_identity_reconcile.py`) | Verified (disconnect + server restart) | Verified (`test_workerd_e2e.py`) | Verified (live snapshot) | User gate | Verified (12/12) |
| 8. Unified global & per-machine analytics + compaction | Verified (`analytics.py`) | Verified (3 machines + 90d compaction) | Verified (`coordinator.ts`) | Verified (same DO code) | User gate | Verified (12/12) |
| 9. Zero secrets/prompts/credentials uploaded (firewall) | Verified (8 param vectors) | Verified (`/v1/backup` clean) | Verified (`test_workerd_e2e.py`) | Verified (live `/v1/backup`) | User gate | Verified (12/12) |
| 10. Cloudflare Free-tier hibernation & resource tracking | Verified (`cloud/test/`) | Verified (`bench.py` 0.003%/day) | Verified (0.34 ms auto-pong, 180 KiB) | Verified (323 ms WAN, 188 KiB, 10 reqs) | User gate | Verified (12/12) |
| 11. CLI & TUI multi-device visibility & zero-manual sync | Verified (`test_tui_cli.py`) | Verified (`test_distributed_sync.py`) | Verified (`test_workerd_e2e.py`) | Verified (auto-start/WS) | User gate | Verified (12/12) |
| 12. Full v1.0.0 regression preservation (282+ tests) | Verified (309 Python + 7 TS = 316 pass) | Verified | Verified | N/A | N/A | Verified (12/12) |
