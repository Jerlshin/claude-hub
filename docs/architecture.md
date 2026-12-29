# Architecture & Internals (v1.1.0)

`claude-hub` is a CLI-native, local-first distributed infrastructure layer operating beneath Claude Code across macOS, Linux, and Windows. It unifies independently authenticated Claude accounts into a single resilient, quota-aware execution environment without modifying user project repositories or injecting AI handoff summaries.

---

## 1. High-Level System Architecture

```mermaid
flowchart TB
    User["Terminal User / Unattended Jobs"]
    CLI["CLI (cli.py) & 6-Tab TUI (tui.py)"]
    Launcher["Launchers (claude-profile / launcher.py)"]
    Claude["Claude Code Process (Single PID, Children, MCPs, Tasks)"]
    Router["127.0.0.1 Loopback Auth Router (router.py)"]
    Sched["Dynamic Quota Scheduler (scheduler.py)"]
    Ident["Global Account Identity & Reconciler (identity.py, reconcile.py)"]
    Models["Model Capabilities & Pricing (models.py)"]
    Auth["Auth Lifecycle & Isolation (auth.py)"]
    Ledger["SQLite Schema v3 WAL Ledger (ledger.py)"]
    SyncD["Local Asyncio Sync Daemon (cloud_sync.py)"]
    BackupSync["Optional AES-256-GCM Folder/Git Backup (machine_sync.py)"]
    CF["Cloudflare Worker + SQLite Durable Object (HubCoordinator)"]
    Analytics["Global & Local Analytics (analytics.py)"]
    API["https://api.anthropic.com"]

    User --> CLI
    User --> Launcher
    Launcher -->|"ANTHROPIC_BASE_URL=127.0.0.1\nCLAUDE_CODE_GATEWAY_HINT_HEADERS=1"| Claude
    Claude -->|"HTTP/1.1 + SSE (gzip/deflate)"| Router
    Router --> Sched
    Router --> Models
    Router --> Auth
    Sched --> Ident
    Router -->|"Keep-Alive Pool + Pre-send Backoff"| API
    Router -->|"Passive SSE Tap + Headers + Outbox"| Ledger
    Claude -.->|"Optional Native Hooks & Statusline"| Ledger
    CLI --> Analytics --> Ledger
    Ledger <-->|"SQLite Outbox + Reconciled Global Cache"| SyncD
    Sched <-->|"Loopback IPC: Transactional Reserve"| SyncD
    SyncD <-->|"1 Persistent WSS/Machine (Hibernation API)"| CF
    CLI --> BackupSync <--> Ledger
```

### Explicit Module Boundaries

| Module | Responsibility |
|---|---|
| `errors.py` | Typed domain exception hierarchy (`ClaudeHubError`, `AuthError`, `SyncCryptoError`, `SyncFirewallError`, `CloudSyncError`, `StorageError`, …) |
| `identity.py` | Canonical global account identity (`acct_v1_*` verified from native `oauthAccount`, `acct_link_*` user-confirmed, `acct_local_*` isolated), SHA-256 `org_hash`/`account_hash`/`email_hash`/`project_hash`, collision detection, and explicit `accounts link` |
| `reconcile.py` | Deterministic multi-device quota window reconciliation (mirrors `cloud/src/reconcile.ts`): never sums provider percentages, reset-generation bucketing, clock-skew clamp, simultaneous conservative max, exhaustion guard, `is_reset_unconfirmed` |
| `cloud_sync.py` | Local per-machine `asyncio` WebSocket daemon (`websockets>=14.0`, `permessage-deflate`, 55s zero-wake auto-response pings), urgency-tiered outbox flusher, catch-up/snapshot recovery, authenticated loopback IPC (`/_sync/*`), and HTTPS enrollment/admin client |
| `cloud/` (TypeScript) | Cloudflare Worker + SQLite-backed `HubCoordinator` Durable Object (`new_sqlite_classes`, WebSocket Hibernation API), dual privacy firewall, transactional fencing-token reservations (`transactionSync`), daily >90d rollup compaction `alarm()`, Free-tier resource metrics |
| `models.py` | Model family classifier (`opus`, `sonnet`, `haiku`, `fable`, `mythos`, generic future), `anthropic-ratelimit-unified-*` + `7d_oi` + `usage-scopes` parser, Fable credit-gate isolator, versioned Dec 2026 pricing (5m & 1h cache writes) |
| `ledger.py` | WAL-mode SQLite Schema v3 persistence (local tables + `account_identities`, `global_accounts`, `global_windows`, `global_model_capabilities`, `global_reservations`, `sync_outbox`, `cloud_devices`, `cloud_profile_bindings`, `analytics_daily_rollup`), lossless v1 → v2 → v3 migrations + backups & rollbacks |
| `scheduler.py` | Unified dynamic quota-aware scheduler combining local + reconciled `global_windows`, remote `global_reservations`, transactional coordinator reservation acquisition when connected, and conservative `+5pp` offline margin when disconnected |
| `router.py` | Authenticated `127.0.0.1` loopback proxy daemon, zero-buffering compressed SSE usage tap, thinking-signature fallback chain, pre-send TCP/TLS backoff, strict non-replay of ambiguous POSTs, sleep/wake socket reset, POSIX zero-downtime handover, crash-safe route persistence |
| `auth.py` | Credential lifecycle (1-year setup-tokens, Keychain/`.credentials.json`), org-hash identity inspection, duplicate-token & shared-org contamination detection, token rotation & revocation recovery |
| `machine_sync.py` | Optional AES-256-GCM encrypted folder/Git backup & compatibility sync (`folder` / `git`), HLC clock-skew handling, opt-in conflict-safe transcript sync, encrypted backups |
| `analytics.py` | Unified `--global` / `--local` / `--by machine` queries seamlessly merging raw `messages` with compacted `analytics_daily_rollup` buckets (zero double-counting), time-series buckets, cache hit rate & savings, latency percentiles, throughput, runway forecasting |
| `tui.py` & `ui.py` | Non-blocking 6-tab live TUI (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`) with multi-device presence, global reservations, Free-tier cloud metrics, `[s]` global/local scope toggle, Unicode & ASCII charts, narrow-terminal layouts, `NO_COLOR` |
| `launcher.py` & `assets/claude-profile.sh` | Behavior-identical Python & POSIX `/bin/sh` process launchers with isolated per-process credential injection |
| `handoff.py`, `sessions.py`, `stop.py` | Live process/child shell/monitor inspection, zero-restart switch planning, legacy/direct resume & fork handoffs, safe process stopping |
| `compat.py` & `paths.py` | Cross-platform abstraction (macOS, Linux, Windows: junctions/hard links, Win32 process tables, `fcntl`/`msvcrt` locks, non-blocking console key polling) |

---

## 2. Live Request-Boundary Account Switching & Session Continuity

1. **Launch**: `claude-hub run` (or `claude-<account>`) selects the optimal starting account, ensures the `127.0.0.1` router is running (with automatic zero-downtime upgrade if stale), and sets:
   - `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>/r/<secret>/<initial_account>/<slot_id>`
   - `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` (gives zero-token `X-Claude-Code-Session-Id`, `X-Claude-Code-Prompt-Id`, and `X-Claude-Code-Request-Class`)
   - `CLAUDE_CODE_TMPDIR=~/.claude-shared/tmp` (real `0700` persistent scratchpad)
2. **Proactive & Reactive Switching**:
   - **Pre-flight & Post-response**: Before sending `/v1/messages` (and right after an HTTP 200 updates unified headers), the router runs `scheduler.py`. If the active account crosses its dynamic ceiling or becomes ineligible for the requested model, the slot switches atomically (compare-and-swap) to the next eligible account in the pool.
   - **Reactive failover (pre-header)**: If upstream rejects before streaming begins with quota `429`, Fable plan-ineligibility `429` (`org_level_disabled`), or revoked `401`, the router records the scoped window / model capability, swaps `Authorization: Bearer <next_token>`, and retries transparently on the next eligible account—while Claude Code never even sees an error.
   - **Manual live control**: `claude-switch <id> --to <acct|auto>` or `--unpin` updates the route immediately and persists `routes.json` synchronously for crash safety.
3. **Thinking Continuity Fallback Chain**:
   - **Step 1 (Default — Verbatim)**: Forward the full conversation including adaptive/extended `thinking` blocks and signatures unchanged. Verified HTTP 200 across distinct personal orgs on Claude Opus 5.6.
   - **Step 2 (`api_drop_block`)**: Only if a strict org/model returns HTTP 400 thinking-signature mismatch, retry with official `anthropic-beta: thinking-binding-controls-2026-08-01` and `prefix_mismatch_behavior: "drop_block"`.
   - **Step 3 (`stripped_foreign_thinking`)**: If Step 2 also returns 400, surgically strip historical `thinking`/`redacted_thinking` blocks while preserving all text, tool calls, and tool results, caching the working mode per `(session_id, account)`.
   - Every response logs its exact `thinking_continuity` mode (`verbatim`, `api_drop_block`, or `stripped_foreign_thinking`) in SQLite. Hidden provider-side reasoning state is never claimed to transfer.
4. **Compressed Passive SSE Usage Tap**:
   - Claude Code receives the exact untouched wire stream with zero buffering (`self.wfile.write` happens first).
   - In parallel, an incremental side-channel decompressor (`zlib` for `gzip`/`deflate`, plus `zstd`/`br` where available) feeds `_SSEUsageTap`, passively extracting `message.id`, `model`, `input_tokens`, `output_tokens`, `cache_creation.{ephemeral_5m,ephemeral_1h}_input_tokens`, `cache_read_input_tokens`, `output_tokens_details.thinking_tokens`, TTFB, total duration, and tok/s directly into SQLite.
5. **Strict Non-Replay of Ambiguous POSTs**:
   - Pre-send TCP/TLS connection errors (`conn.connect()`) retry up to 2 times with exponential backoff + jitter (zero bytes transmitted).
   - Once request bytes are written—or if a stream truncates mid-response—the router NEVER silently replays a `POST`/`PUT`/`PATCH`, preventing duplicate tool executions, duplicate file edits, or corrupted transcripts.

---

## 3. Shared vs. Isolated Local State

### Shared (`~/.claude-shared/`, symlinked / NTFS-junctioned into every profile)
`projects/`, `tasks/`, `plans/`, `todos/`, `teams/`, `agent-memory/`, `agents/`, `commands/`, `output-styles/`, `rules/`, `workflows/`, `skills/`, `plugins/`, `file-history/`, `paste-cache/`, `session-env/`, `history.jsonl`, and persistent `CLAUDE_CODE_TMPDIR` (`~/.claude-shared/tmp/`, enforced real `0700` directory with UDS path-length check).

### Strictly Isolated (local per `~/.claude*` profile)
`oauth_token`, `oauth_token.meta`, `.credentials.json`, `.claude.json` (`~/.claude.json` for `default`), `daemon/`, `sessions/`, `jobs/`, `policy-limits.json*`, `remote-settings.json*`, `settings.json`.

---

## 4. SQLite Schema v3 Ledger, Real-Time Cloudflare Coordination & Backup Sync

- **Local Ledger (`~/.claude-shared/local/activity.sqlite3`)**: WAL mode, `busy_timeout=15000`, `0600` permissions, auto-migrated losslessly from Schema v1 (`v0.5.0`) or Schema v2 (`v1.0.0`) after creating `activity.sqlite3.v1.bak` / `activity.sqlite3.v2.bak` (`0600`). Bounded retention: 500k messages, 250k events, 100k switches, 250k quota samples, plus permanent `analytics_daily_rollup` history.
- **Real-Time Cloudflare Durable Object Coordination (`cloud/` + `cloud_sync.py`)**:
  - One logical SQLite-backed Durable Object (`HubCoordinator`) per personal workspace on Cloudflare's Free plan ($0/month).
  - One persistent `wss://` WebSocket per machine using the **WebSocket Hibernation API** (`setWebSocketAutoResponse` handles 55s JSON keep-alive pings with 0 DO wake-ups).
  - **Event urgency tiers**: `immediate` (<50ms flush for quota exhaustions, >=3pp jumps, Fable/model capability updates, identity changes, failovers) vs `batched` (15s / 25-item flush for token analytics).
  - **Transactional reservations**: `ctx.storage.transactionSync` evaluates global windows, model capabilities, and active reservations atomically with `idempotency_key` deduplication and monotonic `fencing_token`s, preventing concurrent machines from double-allocating shared headroom.
  - **Local-first durability**: Outbox queues durably in local SQLite (`sync_outbox`); CLI/TUI/router always read local SQLite with 0 cloud polling; offline mode adds a conservative `+5pp` margin and reconciles via incremental `cloud_last_seq` catch-up or compact snapshot upon reconnect.
- **Optional Encrypted Folder/Git Backup Sync (`machine_sync.py`)**:
  - Preserved from `v1.0.0` as an optional offline backup and compatibility transport (`AES-256-GCM`, HLC skew clamping, opt-in conflict-safe transcript sync, `.chbak` backups).
