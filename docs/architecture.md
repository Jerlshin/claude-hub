# Architecture & Internals (v1.0.0)

`claude-hub` is a CLI-native infrastructure layer operating beneath Claude Code across macOS, Linux, and Windows. It unifies independently authenticated Claude accounts into a single resilient, quota-aware execution environment without modifying user project repositories or injecting AI handoff summaries.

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
    Models["Model Capabilities & Pricing (models.py)"]
    Auth["Auth Lifecycle & Isolation (auth.py)"]
    Ledger["SQLite Schema v2 WAL Ledger (ledger.py)"]
    Sync["AES-256-GCM CRDT Sync (machine_sync.py)"]
    Analytics["Analytics & Forecasting (analytics.py)"]
    API["https://api.anthropic.com"]

    User --> CLI
    User --> Launcher
    Launcher -->|"ANTHROPIC_BASE_URL=127.0.0.1\nCLAUDE_CODE_GATEWAY_HINT_HEADERS=1"| Claude
    Claude -->|"HTTP/1.1 + SSE (gzip/deflate)"| Router
    Router --> Sched
    Router --> Models
    Router --> Auth
    Router -->|"Keep-Alive Pool + Pre-send Backoff"| API
    Router -->|"Passive SSE Tap + Headers"| Ledger
    Claude -.->|"Optional Native Hooks & Statusline"| Ledger
    CLI --> Analytics --> Ledger
    CLI --> Sync <--> Ledger
```

### Explicit Module Boundaries

| Module | Responsibility |
|---|---|
| `errors.py` | Typed domain exception hierarchy (`ClaudeHubError`, `AuthError`, `SyncCryptoError`, `SyncFirewallError`, `StorageError`, …) |
| `models.py` | Model family classifier (`opus`, `sonnet`, `haiku`, `fable`, `mythos`, generic future), `anthropic-ratelimit-unified-*` + `7d_oi` + `usage-scopes` parser, Fable credit-gate isolator, versioned Dec 2026 pricing (5m & 1h cache writes) |
| `ledger.py` | WAL-mode SQLite Schema v2 persistence (`windows`, `model_capabilities`, `events`, `messages`, `switches`, `leases`, `quota_samples`, `account_meta`, `preferences`, `sync_*`), lossless v1 → v2 migration + backup & rollback |
| `scheduler.py` | Unified dynamic quota-aware scheduler: confidence decay, dynamic safety margins, earliest-expiring capacity urgency, EWMA burn velocity, runway forecasting, concurrent leases, cache-warmth affinity, anti-oscillation hysteresis, circuit breakers |
| `router.py` | Authenticated `127.0.0.1` loopback proxy daemon, zero-buffering compressed SSE usage tap, thinking-signature fallback chain, pre-send TCP/TLS backoff, strict non-replay of ambiguous POSTs, sleep/wake socket reset, POSIX zero-downtime handover, crash-safe route persistence |
| `auth.py` | Credential lifecycle (1-year setup-tokens, Keychain/`.credentials.json`), org-hash identity inspection, duplicate-token & shared-org contamination detection, token rotation & revocation recovery |
| `machine_sync.py` | Local-first AES-256-GCM encrypted per-peer append-only op-log sync (`folder` / `git`), HLC clock-skew handling, idempotent CRDT merges, opt-in conflict-safe transcript sync, encrypted backups, strict credential/PID firewall |
| `analytics.py` | Arbitrary date-range queries, grouping (`account`/`model`/`project`/`session`/`machine`/`global`), time-series buckets, cache hit rate & savings, latency percentiles, throughput, runway forecasting |
| `tui.py` & `ui.py` | Non-blocking 6-tab live TUI (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`), Unicode & ASCII charts, narrow-terminal layouts, `NO_COLOR` |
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

## 4. SQLite Schema v2 Ledger & Cross-Machine Encrypted Sync

- **Local Ledger (`~/.claude-shared/local/activity.sqlite3`)**: WAL mode, `busy_timeout=5000`, `0600` permissions, auto-migrated from v0.5.0 Schema v1 after taking `activity.sqlite3.v1.bak`. Bounded retention: 500k messages, 250k events, 100k switches, 250k quota samples.
- **Cross-Machine Sync (`machine_sync.py`)**:
  - Each machine maintains a persistent random `machine_id` and writes immutable, append-only **AES-256-GCM** encrypted delta segments (`peers/<machine_id>/seg-<seq>-<hlc>.enc`) plus an encrypted heartbeat (`heartbeat.enc`) into a shared folder (iCloud Drive, OneDrive, Syncthing, Dropbox) or private Git repository.
  - **Hybrid Logical Clock (HLC)** bounds clock skew (`MAX_FUTURE_SKEW_S = 120s`) and gives deterministic last-write-wins ordering for metadata/preferences.
  - **Idempotent CRDT merges**: Messages deduplicate by hashed `message_id` taking `MAX(field)` (monotone cumulative counts); events/switches/quota samples deduplicate via `sync_applied(op_id)`; windows keep latest observation per `(account, name, generation)`.
  - **Credential & Locality Firewall**: Recursive pre-encrypt AND post-decrypt validator raises `SyncFirewallError` if any key/value resembles a token (`sk-ant-*`), secret, or local PID. Project paths are reduced to repository basename; credentials remain strictly local to each machine.
  - **Opt-in transcript sync**: Prefix-append merges clean extensions and preserves divergent offline edits as non-destructive `<session>.conflict-<peer>.jsonl` copies (never re-propagated).
