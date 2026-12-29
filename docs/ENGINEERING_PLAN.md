# Claude Hub Architectural Revamp — Persistent Engineering Plan

**Branch:** `feat/arch-revamp` (branched from `origin/main` / `v0.5.0` at `f9d12b7`)
**Target Release:** `v1.0.0` (only after all acceptance criteria pass, including CI across macOS/Linux/Windows and bounded real authenticated verification)

## Milestone Checklist

- [x] **Phase 0 — Repository Audit & Regression Analysis**
  - Audited `main`, `v0.4.0`, `v0.5.0`, `docs/neutral-documentation`, git history, and all 24 source modules + 17 test suites.
  - Verified baseline: 237 tests passing, 1 skipped, `ruff` clean.
  - Catalogued v0.5.0 improvements to preserve (SQLite ledger, native hook/statusline capture, scoped quota windows, concurrent leases, non-replay of ambiguous POSTs, nonblocking handover accept, fast `entry.py` cold start, sensitive command redaction, `scripts/bench.py`).
  - Catalogued v0.5.0 regressions to fix (hard-disabled production routing on non-loopback upstreams, disabled `pool` live routing, disabled `usage` HTTP inspection, disconnected router from scoped windows/ledger, no cross-machine sync, outdated pricing table missing Claude 5.x models and 1h cache writes, rudimentary TUI, zero real authenticated verification).
- [x] **Phase 1 — Research, Protocol Verification & Architectural Design**
  - Researched Claude Code 2.1.358 CLI flags, Anthropic Messages gateway protocol, `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`, `thinking-binding-controls-2026-08-01`, `anthropic-ratelimit-unified-*` & `usage-scopes` headers, Fable 5.2 quota mechanics, December 2026 pricing, open-source routers (`maxpool`, `sub2api`, `CLIProxyAPI`, `CC-Router`), local-first CRDT/op-log sync, and Python TUI tradeoffs.
  - Experimentally verified live against `api.anthropic.com` with real Claude Code 2.1.358 (isolated temp home, minimal tokens):
    - Loopback proxy routing succeeds (HTTP 200) for Sonnet 5.6, Opus 5.6, and Fable 5.2 (on Fable-eligible plans).
    - Mid-process cross-account switching (Account A -> Account B across distinct org UUIDs inside one single Claude Code process) succeeds verbatim (HTTP 200) even with extended/adaptive `thinking` blocks + signatures in conversation history.
    - Fable 5.2 plan ineligibility returns HTTP 429 (`x-should-retry: false`, `credits-exhausted-included: false`, `credits-can-purchase: true`) on non-Fable plans and HTTP 200 with `7d_oi` + `usage-scopes` on Fable-eligible plans.
  - Recorded version-controlled research log (`docs/research/`) and ADRs (`docs/adr/`).
- [ ] **Phase 2 — Core Foundations: Structured Errors, Model Capability Registry, SQLite Schema v2**
  - `src/claude_hub/errors.py`: typed error hierarchy.
  - `src/claude_hub/models.py`: model families (`opus`, `sonnet`, `haiku`, `fable`, `mythos`, generic future), capability matrix, header/scope parsing (`5h`, `7d`, `7d_oi`, `7d_*`, `usage-scopes`), versioned Dec 2026 pricing table (5m vs 1h cache writes, per-model cache hit multipliers).
  - `src/claude_hub/ledger.py`: WAL-mode SQLite schema v2 (`windows`, `model_capabilities`, `events`, `messages` with 5m/1h cache + thinking tokens + machine_id, `requests` with TTFB/total/tok_s/continuity, `switches`, `leases`, `machines`, `sync_ops`, `sync_peers`), automatic v1 -> v2 migration with backup, clean rollback support.
- [ ] **Phase 3 — Live Orchestration, Session Continuity & Request Lifecycle Hardening**
  - `src/claude_hub/router.py`: restore production upstream routing (`https://api.anthropic.com`), zero-buffering SSE passthrough + live passive SSE usage/TTFB/throughput parser, request lifecycle state machine, circuit breakers, network-vs-quota failure separation, exponential backoff with jitter for safe pre-send errors, strict non-replay of ambiguous POSTs, thinking-signature cross-account fallback chain (`verbatim` -> `thinking-binding-controls-2026-08-01` -> surgical foreign-thinking strip), sleep/wake detection, POSIX zero-downtime handover, manual pin/unpin, model-specific failover (isolating Fable plan ineligibility).
  - `src/claude_hub/launcher.py` & `src/claude_hub/assets/claude-profile.sh`: parity update restoring live loopback routing by default (with `--direct` / `CLAUDE_HUB_PROXY=0` opt-out), `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`, external gateway setup-token safety, configurable permission default.
  - `src/claude_hub/handoff.py`: restore live pooled slot registration in `execute_pool` while keeping scoped pre-launch admission, concurrent leases, and `--wait`.
  - `src/claude_hub/statusline.py` & `src/claude_hub/capture.py`: unify passive telemetry across routed and direct modes with zero double-counting.
- [ ] **Phase 4 — Authentication Lifecycle & Intelligent Quota-Aware Scheduling**
  - `src/claude_hub/auth.py`: complete lifecycle (setup-token + native Keychain/`.credentials.json` + optional API key, identity/org hash verification, cross-account contamination checks, expiry warnings, concurrency-safe refresh/rotation, health state machine).
  - `src/claude_hub/scheduler.py`: unified scheduling engine (multi-window scoped eligibility, earliest-expiring usable capacity, EWMA burn velocity, dynamic safety margins, runway forecasting, concurrent reservations, session affinity + cache-warmth hysteresis, circuit-breaker health scoring, structured decision explanations) + multi-day quantitative simulation (`scripts/sim_scheduler.py`).
  - `src/claude_hub/usage.py`: restore live header / `/api/oauth/usage` inspection for real `api.anthropic.com` (opt-in refresh, cache-first dashboard) + dynamic `7d_oi`/`usage-scopes` parsing.
- [ ] **Phase 5 — Local-First Encrypted Cross-Machine Synchronization**
  - `src/claude_hub/machine_sync.py`: AES-256-GCM authenticated encrypted op-log sync across macOS/Windows/Linux, HLC clock-skew handling, CRDT/idempotent deduplication, folder/git/LAN transports, strict credential firewall, cross-machine lease awareness, opt-in encrypted transcript/task sync with conflict copies, backup & restore.
- [ ] **Phase 6 — Comprehensive Persistent Analytics & Observability**
  - `src/claude_hub/analytics.py`: full date ranges (today, yesterday, 24h, this-week, prev-week, 7d, month, year, custom, all-time), token & cache efficiency, thinking tokens, versioned API-equivalent cost estimates, latency percentiles (p50/p90/p95/p99 TTFB & total), throughput (tok/s), switch/failure rates, account utilization efficiency, capacity forecasting.
- [ ] **Phase 7 — Complete CLI & Polished Interactive TUI**
  - `src/claude_hub/ui.py` & `src/claude_hub/tui.py`: non-blocking auto-refreshing 6-tab TUI (Overview, Accounts, Sessions, Analytics, Timeline, Sync), Unicode + ASCII fallback charts (time-series vertical bars, horizontal distributions, dual/triple quota meters, stacked fleet capacity, sparklines), responsive down to narrow terminals, interactive date-range picker, sort, filter, drill-down, live session switching.
  - `src/claude_hub/cli.py` & `src/claude_hub/doctor.py`: cohesive command hierarchy (`run`, `pool`, `tui`, `usage`, `stats`, `accounts`, `sessions`, `switch`, `router`, `sync`, `doctor`, `handoff`, `stop`, `config`) + migration aliases + `--json` everywhere.
- [ ] **Phase 8 — Recovery, Fault Tolerance & Platform Robustness**
  - Crash recovery, sleep/wake socket pool reset, DB contention & WAL recovery, partial stream recovery diagnostics, Windows/Linux/macOS parity verification.
- [ ] **Phase 9 — Exhaustive Verification, Real Authenticated Testing & Benchmarking**
  - Unit, integration, property-based, fault-injection, long-duration soak/simulation tests.
  - Bounded real authenticated verification (identity, live quota headers, Fable vs Opus/Sonnet isolation, live mid-process cross-account switching with thinking & background child preservation, real token accounting, cross-home encrypted sync round-trip).
  - Performance benchmarking (`scripts/bench.py` expanded: CLI cold start, proxy latency, streaming overhead, RSS, DB throughput, sync throughput, TUI render latency, memory growth).
  - Upgrade, v1->v2 migration, and rollback verification from verified v0.4.0 and v0.5.0 wheels.
- [ ] **Phase 10 — Documentation, Packaging, CI/CD & GitHub Release**
  - Update `README.md`, `CHANGELOG.md`, `SECURITY.md`, `CONTRIBUTING.md`, `docs/*`, migration & rollback guides, acceptance matrix.
  - Push branch, open PR, verify GitHub Actions CI across Ubuntu/macOS/Windows on Python 3.10–3.14.
  - Release packaging, checksums, and release publication only once all acceptance criteria pass.

## Live Acceptance Matrix (Updated Continuously)

| Criterion | Synthetic Unit/Int | Property / Fault-Inj | Soak / Sim | Real Authenticated | Cross-OS CI |
|---|---|---|---|---|---|
| 1. Automatic account selection | Pending | Pending | Pending | Pending | Pending |
| 2. Live mid-session account switching | Pending | Pending | Pending | Verified (Exp 1-2) / Full Pending | Pending |
| 3. Session & reasoning continuity | Pending | Pending | Pending | Verified (Exp 2) / Full Pending | Pending |
| 4. Concurrent session safety | Pending | Pending | Pending | Pending | Pending |
| 5. Intelligent expiring-quota scheduling | Pending | Pending | Pending | Pending | Pending |
| 6. Model-specific capability isolation (Fable/Opus/Sonnet/Haiku) | Pending | Pending | Pending | Verified (Exp 1, 3) / Full Pending | Pending |
| 7. Encrypted cross-machine sync | Pending | Pending | Pending | Pending | Pending |
| 8. Durable accurate analytics | Pending | Pending | Pending | Pending | Pending |
| 9. Polished responsive CLI & TUI | Pending | Pending | Pending | Pending | Pending |
| 10. Network/process fault resilience | Pending | Pending | Pending | Pending | Pending |
| 11. Secure auth lifecycle | Pending | Pending | Pending | Pending | Pending |
| 12. Existing feature parity | Pending | Pending | Pending | Pending | Pending |
| 13. Performance benchmarks | Pending | Pending | Pending | Pending | Pending |
| 14. Migration & rollback verified | Pending | Pending | Pending | Pending | Pending |
| 15. Clean release hygiene | Pending | Pending | Pending | Pending | Pending |
