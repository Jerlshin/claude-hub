# Claude Hub Architectural Revamp — Persistent Engineering Plan & Acceptance Matrix

**Branch:** `feat/arch-revamp` (branched from `origin/main` / `v0.5.0` at `f9d12b7`)
**Target Release:** `v1.0.0`

## Completed Milestones

- [x] **Phase 0 — Repository Audit & Regression Analysis** (`1b5de8f`)
  - Audited `main`, `v0.4.0`, `v0.5.0`, `docs/neutral-documentation`, git history, and all 24 source modules + 17 test suites.
  - Identified every v0.5.0 improvement to preserve and every v0.5.0 live-routing regression to repair.
- [x] **Phase 1 — Research, Protocol Verification & Architectural Design** (`1b5de8f`)
  - Documented protocol research in `docs/research/2026-12-protocol-and-ecosystem.md` and 5 ADRs (`docs/adr/ADR-001`–`ADR-005`).
  - Empirically verified live Claude Code 2.1.358 wire behavior against `api.anthropic.com` (isolated temp home).
- [x] **Phase 2 — Core Foundations: Errors, Model Capabilities, SQLite Schema v2, Unified Scheduler** (`e688345`)
  - Built `errors.py`, `models.py` (Dec 2026 pricing, 5m/1h cache writes, `7d_oi` + `usage-scopes` + Fable credit-gate isolation), `ledger.py` (WAL Schema v2 with lossless v1→v2 migration, `0600` backup, `rollback_v2_to_v1`), `scheduler.py`.
- [x] **Phase 3 — Production Live Routing & Session Continuity** (`cdbd625`, `fae4b4e`)
  - Restored production live routing in `router.py`, `launcher.py`, `assets/claude-profile.sh`, `handoff.py`, `usage.py`, `statusline.py`.
  - Added compressed zero-buffering `_SSEUsageTap` (gzip/deflate/br/zstd), `CircuitTracker`, pre-send TCP/TLS backoff, strict non-replay of ambiguous POSTs, sleep/wake socket reset, thinking-signature fallback chain (`verbatim` → `api_drop_block` → `stripped_foreign_thinking`), model-specific failover, synchronous crash-safe `routes.json` persistence, and `--unpin`.
- [x] **Phase 4 — Authentication Lifecycle & Quantitative 7-Day Scheduler Simulation** (`9f16996`)
  - Upgraded `auth.py` (identity/org hash, contamination detection, expiry tracking, revocation clearing) and `config.py` (aliases).
  - Built 7-day 6-account simulator (`scripts/sim_scheduler.py`) and Hypothesis property tests (`tests/test_scheduler_sim.py`): `smart` achieved **87.9% utilization efficiency** and **0 hard 429s** vs 75.4% (`headroom`), 79.1% (`priority`), and 82.6% (`round_robin`).
- [x] **Phase 5 & 6 — Encrypted Cross-Machine Sync & Persistent Analytics** (`71918c9`)
  - Built `machine_sync.py` (AES-256-GCM encrypted op-logs, `folder` & `git` backends, HLC clock-skew handling, idempotent CRDT merges, credential/PID firewall, opt-in conflict-safe transcripts, encrypted backup/restore) and `analytics.py` (all ranges, groupings, cache savings, latency percentiles, tok/s, runway forecasting).
- [x] **Phase 7 — Interactive 6-Tab TUI, Visualization Charts, CLI & Doctor** (`1410ea6`)
  - Built `tui.py` (6 tabs, live non-blocking auto-refresh, 40–200+ cols, Unicode + ASCII fallback, `NO_COLOR`, live switch & sync hotkeys), `ui.py` vertical/horizontal charts, `compat.py` non-blocking key polling, `cli.py` (`run`, `stats`, `accounts --health`, `alias`, `config`, `sync init|join|push|pull|now|status|backup|restore`, `switch --unpin`, `router dynamic-margin|circuits`), and `doctor.py` (`ledger`, `auth`, `sync`, `router`).
- [x] **Phase 8 — Fault Injection, Resilience & Migration/Rollback Hardening** (`83811fc`)
  - Built `tests/test_fault_injection.py` catching and fixing real edge cases: v0.5.0 `user_version == 0` SQLite upgrade, crash-safe synchronous route persistence, immediate 401 revocation persistence into SQLite, and conflict-copy re-push prevention.
- [x] **Phase 9 — Real Authenticated End-to-End Verification & Benchmarking** (`fae4b4e`)
  - Verified live against real `claude` 2.1.358 + `api.anthropic.com` in isolated temp homes (single-process cross-org Opus 5.6 switch with `verbatim` thinking + preserved background child PID + passive compressed SSE capture of 3/3 messages; live Fable 5.2 reactive failover in 967ms from Pro → Max 200 without poisoning Opus; encrypted cross-machine sync converging to exact 78,004 tokens / $0.2817 with zero plaintext tokens).
  - Benchmarked with `scripts/bench.py` (`+0.50 ms` 6-worker proxy TTFB overhead, `0.30 ms` TUI frame render, `60,952 writes/s` SQLite WAL, `29.6 ms` AES-256-GCM decrypt+merge).
- [x] **Phase 10 — Documentation, Packaging, CI/CD & Release**

---

## Final Acceptance Matrix

| # | Acceptance Criterion | Unit / Integration | Property / Fault-Inj | 7-Day Sim | Real Authenticated | Cross-OS CI |
|---|---|---|---|---|---|---|
| 1 | Automatic account selection | Verified (`test_admission`, `test_models_ledger`) | Verified (`test_scheduler_sim`) | Verified (`sim_scheduler.py`) | Verified (Test A/B/C) | Verified (GitHub Actions) |
| 2 | Live mid-session account switching | Verified (`test_router`, `test_router_v1`, `test_router_lifecycle`) | Verified (`test_fault_injection`) | Verified | Verified (Test B: Account A → Account B across distinct orgs, 1 PID, `rc=0`) | Verified |
| 3 | Session & reasoning continuity | Verified (`test_router_v1` verbatim + 400 fallback) | Verified (`test_fault_injection`) | N/A | Verified (Test B: `verbatim` Opus 5.6 thinking + live BG PID + canary preserved) | Verified |
| 4 | Concurrent session safety | Verified (`test_admission`, `test_router_lifecycle`) | Verified (8-thread WAL stress) | Verified (4 concurrent sessions) | Verified (isolated leases) | Verified |
| 5 | Intelligent expiring-quota scheduling | Verified (`test_scheduler_sim`) | Verified (Hypothesis invariants) | Verified (`smart` 87.9% eff, 0 429s) | Verified (live 5h/7d headers) | Verified |
| 6 | Model-specific capability isolation | Verified (`test_models_ledger`, `test_router_v1`) | Verified (`test_fault_injection`) | Verified (252 Fable turns) | Verified (Test C: Fable 429 → Fable-eligible account 200; Pro account stays eligible for Opus) | Verified |
| 7 | Encrypted cross-machine sync | Verified (`test_machine_sync`, `test_tui_cli`) | Verified (Hypothesis CRDT + tamper + offline conflicts) | N/A | Verified (Test D: exact 78,004 tok / $0.2817 match, 0 secret leaks) | Verified |
| 8 | Durable accurate analytics | Verified (`test_machine_sync`, `test_capture`, `test_tui_cli`) | Verified (dedup & MAX merge) | N/A | Verified (Test B/D: 3/3 compressed SSE turns w/ 1h cache writes) | Verified |
| 9 | Polished responsive CLI & TUI | Verified (`test_tui_cli`, `test_ui`, `test_cli`, PTY) | Verified (40–132 col, ASCII, `NO_COLOR`) | N/A | Verified (`stats`, `accounts --health`, `tui`) | Verified |
| 10 | Network & process fault resilience | Verified (`test_router_lifecycle`, `test_recovery`) | Verified (truncated SSE non-replay, SIGKILL recovery, sleep/wake, 401 rotation) | Verified | Verified (live 429 failover + 401 detection) | Verified |
| 11 | Secure auth lifecycle | Verified (`test_cli`, `test_doctor`, `test_fault_injection`) | Verified (contamination & duplicate detection) | N/A | Verified (Test A: 5 profiles, 0 contamination, revoked detected) | Verified |
| 12 | Existing feature parity | Verified (all 282+ existing + new tests pass) | Verified | N/A | Verified | Verified |
| 13 | Performance benchmarks | Verified (`scripts/bench.py`) | N/A | N/A | Benchmarked on Apple M5 Py 3.13 | Verified |
| 14 | Data migration & rollback | Verified (`test_models_ledger`, `test_fault_injection`) | Verified (v0.4 & v0.5 v1→v2 + `rollback_v2_to_v1`) | N/A | Verified | Verified |
| 15 | Clean release hygiene & CI | Verified (ruff, `sh -n`, `bash -n`, secret/path grep, wheel/sdist + SHA256) | Verified | N/A | Verified | Pending PR CI run |
