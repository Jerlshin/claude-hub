# Changelog

All notable changes to `claude-hub` will be documented in this file.

## [1.1.0] - 2026-12-29

[Cloudflare Free-Tier Deployment Guide](docs/cloud-deployment.md) · [Migration & Rollback (v1.0 → v1.1)](docs/migration.md) · [Architecture](docs/architecture.md)

Distributed state, real-time event-driven synchronization, stable global account identity, and transactional cross-machine workload coordination using Cloudflare Workers + SQLite-backed Durable Objects (Free plan, $0/month) while preserving 100% of `v1.0.0` local-first functionality.

### Added
- **Stable Global Account Identity (`identity.py`, ADR-006)**: Strictly separates `global_account_id`, `local_profile`, `machine_id`, `credential_generation`, `quota_scope_id`, and per-machine `auth_status`.
  - Different setup tokens on different computers belonging to the same Claude account now automatically unify via verified native `oauthAccount` metadata (`acct_v1_*` derived from SHA-256 of org + account UUID—never uploading raw UUIDs or credentials).
  - Setup-token-only profiles stay safely isolated (`acct_local_*`) until explicitly linked by the user (`claude-hub accounts link <profile> <target>`), refusing to merge conflicting verified organizations.
  - Same local profile names belonging to different verified organizations across computers are never auto-merged and are flagged as collisions in `accounts identity` and `doctor`.
  - Machine-local HTTP 401/revoked errors update only that machine's `profile_bindings` status—never falsely marking the underlying Claude account unavailable on other computers with healthy credentials.
- **Cloudflare Workers + SQLite Durable Object Coordinator (`cloud/`, ADR-007)**:
  - Single personal workspace Durable Object (`HubCoordinator`, `new_sqlite_classes`) using the **WebSocket Hibernation API** (`acceptWebSocket`, `setWebSocketAutoResponse` for 0-wake JSON pings, `serializeAttachment`), running entirely on Cloudflare's Free plan ($0/month).
  - Authenticated device enrollment (`bootstrap`, single-use short-lived `chi_*` invites, `enroll`, `devices`, immediate `revoke` closing sockets with code `4003`), per-device rate limiting, SHA-256 hashed revocable device tokens, and daily compaction `alarm()` rolling >90-day raw messages into exact `analytics_daily_rollup` buckets.
  - Dual privacy firewall (`cloud/src/firewall.ts` + Python `assert_cloud_payload_clean`) blocking Claude OAuth/setup/refresh tokens, API keys, router secrets, prompts, responses, PIDs, and local absolute paths.
- **Deterministic Multi-Device Quota Reconciliation (`reconcile.py` & `cloud/src/reconcile.ts`, ADR-008)**:
  - Provider percentages are reconciled—never summed across computers (Windows 80% + MacBook 85% = 85%, never 165%)—with 5-minute reset-generation bucketing, out-of-order rejection, forward clock-skew clamping (`+60s`), simultaneous conservative `max(pct)`, same-cycle exhaustion lock protection, and explicit `is_reset_unconfirmed` handling.
- **Transactional Global Workload Reservations (`scheduler.py`, `router.py`, `cloud/src/coordinator.ts`)**:
  - `ctx.storage.transactionSync` coordinates global quota snapshots, model capabilities (e.g. Fable plan isolation across computers), and active reservations with idempotency keys, monotonic `fencing_token`s, acquire/renew/release/expire lifecycles, preventing simultaneous machines from double-allocating the last capacity of an account.
  - Zero cloud latency added to streamed tokens or CLI/TUI reads; offline disconnection falls back cleanly to local-first conservative scheduling (`+5pp` buffer, `cloud_stale` indicator) and durable outbox replay.
- **Local `asyncio` Cloud Sync Daemon (`cloud_sync.py`)**:
  - Maintains ONE persistent `wss://` connection per machine (`websockets>=14.0`, `permessage-deflate`), auto-starting alongside `claude-hub run` / router with zero manual sync needed in daily use.
  - Urgency-tiered SQLite outbox (`immediate` <50ms flush for exhaustions, model caps, switches, identity changes; `batched` 15s/25-item flush for token analytics), durable `cloud_last_seq` catch-up & compact snapshot recovery, jittered exponential reconnection backoff, and authenticated loopback IPC (`/_sync/*`).
- **SQLite Schema v3 WAL Ledger (`ledger.py`)**: Lossless automatic migration from `v1.0.0` Schema v2 with `activity.sqlite3.v2.bak` (0600) and `rollback_v3_to_v2()`.
- **Unified Multi-Machine Analytics, CLI & TUI**:
  - `claude-hub stats --global` (default), `--local`, and `--by machine` merge raw messages and compacted daily rollups without double-counting, converging identically across machines and time zones.
  - New commands: `sync init <https://...>`, `sync invite`, `sync join <https://...> --code ...`, `sync devices`, `sync revoke <id>`, `sync daemon [start|stop|restart|status]`, `sync doctor`, `sync backup <file> --cloud`, `accounts identity`, and `accounts link <profile> <target>`—preserving 100% of `v1.0.0` folder/Git encrypted sync and all existing commands.
  - Upgraded 6-tab TUI displaying live cloud connection status & RTT in the header, global reservations & identity verification badges in `Accounts`, `[s]` global/local analytics toggle in `Analytics`, and connected/disconnected devices, active global reservations, outbox queue, and Cloudflare Free-tier usage in `Sync & Health`.

## [1.0.0] - 2026-12-29

[Migration & Rollback from 0.4 / 0.5](docs/migration.md) · [Architecture](docs/architecture.md) · [Workflows](docs/workflows.md)

Complete architectural revamp restoring production zero-restart live account switching while preserving and upgrading every reliability, persistence, and telemetry gain from `v0.5.0`.

### Restored & Redesigned — Live Orchestration
- **Production live request-boundary switching restored**: Removed the `v0.5.0` loopback-only router gate. `claude-hub run` / `claude-pool` and `claude-<account>` wrappers route through the local authenticated `127.0.0.1` router by default (`--direct` / `CLAUDE_HUB_PROXY=0` opts out), exporting `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` for zero-cost session/prompt/request-class observation.
- **Zero-buffering compressed SSE usage tap**: Passively decompresses `gzip`/`deflate` (plus `br`/`zstd` when available) in a side channel without touching wire bytes relayed to Claude Code, capturing `input`, `output`, `cache_5m`, `cache_1h`, `cache_read`, and `thinking` tokens, TTFB, total latency, and tok/s directly into SQLite.
- **Verified cross-account thinking continuity**: Forwards requests verbatim first (verified HTTP 200 across distinct personal orgs on Claude Opus 5.6); on HTTP 400 signature mismatch, automatically applies `thinking-binding-controls-2026-08-01` (`drop_block`) then surgical foreign-thinking stripping with per-`(session, account)` caching and explicit continuity telemetry.
- **Model-specific capability isolation**: New `models.py` registry isolates `opus`, `sonnet`, `haiku`, `fable`, `mythos`, and future model families independently. Parses `anthropic-ratelimit-unified-7d_oi-*` and `usage-scopes` headers; Fable plan ineligibility (`org_level_disabled`) fails over transparently to Fable-eligible accounts without poisoning Opus or Sonnet routing.
- **Router resilience**: Per-account circuit breakers (`CLOSED` → `OPEN` → `HALF_OPEN`), pre-send TCP/TLS exponential backoff with jitter, strict non-replay of ambiguous POSTs after transmission, synchronous crash-safe `routes.json` persistence on switch/unpin, immediate SQLite persistence of HTTP 401 token revocation, sleep/wake clock-drift socket resets, POSIX zero-downtime handover, and `switch --unpin`.

### Added
- **Unified dynamic quota-aware scheduler (`scheduler.py`)**: Replaces static 96%-only rules with dynamic confidence-adjusted safety margins (`dynamic_margin`), earliest-expiring weekly/5h usable capacity scoring, EWMA burn velocity & runway forecasting, concurrent reservation leases, session cache-warmth affinity, anti-oscillation hysteresis, circuit-breaker penalties, and structured decision explanations. Benchmarked via a 7-day 6-account simulator (`scripts/sim_scheduler.py`): `smart` achieved 87.9% utilization efficiency and 0 hard 429s vs 75.4–82.6% across baseline policies.
- **SQLite Schema v2 WAL ledger (`ledger.py`)**: Lossless automatic migration from `v0.5.0` Schema v1 with an owner-only `activity.sqlite3.v1.bak` backup and `rollback_v2_to_v1()`, adding `model_capabilities`, `switches`, `quota_samples`, `account_meta`, `preferences`, `sync_peers`, `sync_state`, `sync_applied`, 5m/1h cache split, thinking tokens, and latency/throughput columns.
- **Local-first encrypted cross-machine synchronization (`machine_sync.py`)**: AES-256-GCM authenticated per-peer append-only op-logs over a shared folder or private Git repo (`claude-hub sync init|join|push|pull|now|status|peers|backup|restore`), HLC clock-skew handling, idempotent CRDT merges, opt-in encrypted transcript sync with non-destructive `.conflict-<peer>` copies, and a strict firewall blocking OAuth credentials, raw paths, and PIDs.
- **Comprehensive persistent analytics (`analytics.py` & `claude-hub stats`)**: Supports `today`, `yesterday`, `24h`, `week`, `prev-week`, `7d`, `month`, `year`, custom `--from`/`--to`, and `all` grouped by `account`, `model`, `project`, `session`, `machine`, or `global`, with vertical time-series bar charts, horizontal distribution bars, cache hit rate & savings, latency percentiles, and versioned Dec 2026 API-equivalent pricing (5m vs 1h cache writes, Claude 5.x & 4.x).
- **Interactive 6-tab TUI (`tui.py` & `claude-hub tui`)**: Flicker-free single-write alternate-screen dashboard (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`) with non-blocking live auto-refresh, responsive layouts from 40 to 200+ cols, Unicode + `--ascii` fallback, `NO_COLOR`, interactive date/group/metric cycling, live session switching (`w`/`u`), and on-demand sync (`x`).
- **Authentication lifecycle & CLI polish**: `accounts --health` (org hash inspection, expiry tracking, duplicate-token & shared-org contamination detection), `alias` management, `config show|get|set`, `router dynamic-margin|circuits`, `run` alias for `pool` (with `--model` and `--direct`), Fable `7d_oi` bars in `usage`, and expanded `doctor` checks (`ledger`, `auth`, `sync`, `router`).

### Preserved from v0.5.0
- Native permission defaults (`CLAUDE_HUB_SKIP_PERMISSIONS=0` unless explicitly opted in), native hook (`observe`) and `statusline` telemetry, concurrent leases, `pool --wait`, strict non-replay of ambiguous POSTs, fast `entry.py` cold start, sensitive-flag redaction, and cross-platform macOS/Linux/Windows parity.

## [0.5.0] - 2026-12-28

[Migration from 0.4](docs/migration.md) · [Daily workflows](docs/workflows.md)

- **Breaking defaults.** Launch through native Claude Code with standard permissions. Pool chooses a profile at launch. Subscription proxying, silent launch fallback, implicit permission bypass and raw subscription quota probes are disabled. Retire old routers when idle.
- **Overnight recovery.** Install native observation hooks and status line to see profile, last observed model, turn outcome, quota, task and resume information. Bare `claude-hub` opens the overview after init. Use `help` for the command list and `tui` for keyboard navigation.
- **Admission.** Apply model and shared windows when observed. Reserve headroom across concurrent launches and pending turns. `pool --wait` waits for known resets before starting. `--threshold 99` accepts less headroom explicitly.
- **Usage.** Private bounded SQLite observations support daily through yearly reports by account, model, session and project. API estimates exclude missing prices and incomplete observations.
- **Reliability.** Protect handoffs when the original directory, target capacity or transcript is missing. Fail ambiguous attachments. Reject unsafe POST replay in loopback tests, report interruptions, drain old listeners during handover and reap exited children.

## [0.4.0] - 2026-12-21

### Added
- **Zero-downtime router upgrades**: `claude-router restart` (and `claude-router upgrade`, which only restarts an outdated router) hands the listening socket to a router running the new code; in-flight responses finish on the old process, so no connection is refused and no stream is cut. Routes, pins and settings carry over. On Windows the restart drains and rebinds the same port.
- **Graceful stop**: `claude-router stop` closes the listener first and lets running responses finish (`--drain SECONDS`, default 30; `--force` to skip).
- **Desktop notifications** (`claude-router notify off|important|all|test`, default `important`): macOS Notification Center / Linux `notify-send` alerts when a session fails over because of a quota cap or revoked token, or when every account is exhausted; `all` adds proactive switches. Rate limited; `CLAUDE_HUB_NO_NOTIFY=1` disables them.
- **`claude-hub statusline`**: a Claude Code `statusLine` command showing the account actually serving the session (after live switches and failovers), its 5h/7d utilization with reset countdowns, and how many accounts are ready. Reads only local files. `--install`/`--uninstall` add it to (or remove it from) each profile's `settings.json` without touching a status line you configured yourself.
- **Stale-install detection**: `claude-router status` and `claude-hub doctor` flag a router running older code, a hung router, and an outdated launcher or wrappers. After an upgrade the generated launcher, wrappers and shell loaders refresh themselves on the next `claude-hub` command (`CLAUDE_HUB_NO_AUTO_SYNC=1` opts out).
- `claude-usage --refresh` forces live probes; by default the dashboard reuses router telemetry younger than 2 minutes and only probes stale accounts.
- `claude-router logs --json`; `claude-pool --resume` without an ID opens Claude Code's session picker.

### Fixed
- **Router: 429 cascades.** Accounts without extra usage report `anthropic-ratelimit-unified-overage-status: rejected` on every response, and any `429` was treated as a quota cap. Only a real quota rejection (overall or 5h/7d status `rejected`) now marks an account `LIMITED` and fails over; other `429`s (burst throttling, requests no plan can serve) are retried on at most one other account and never block the account.
- **Router: wrong account choices.** Accounts with no usage data no longer rank as healthy (they rank below every known account); usage knowledge no longer expires after 15 minutes; proactive switches only move to accounts below the threshold (no ping-pong between near-cap accounts) and are compare-and-swap, so parallel subagent requests switch a session exactly once; an expired login token no longer causes a 401 loop or switches the session away; 400/5xx responses never mark an account ineligible.
- **Router: reliability and performance.** Upstream keep-alive connection pool (no TLS handshake per request) with a safe retry on stale connections; usage and route persistence moved off the request path; a client disconnecting mid-stream no longer logs tracebacks; upstream connection errors return a proper Anthropic-style `502` instead of dropping the client; bounded session-route memory; thread-safe log rotation; settings changed from the CLI no longer persist one-off `CLAUDE_HUB_API_BASE`/`CLAUDE_HUB_ROUTER_PORT` overrides; a recycled router PID is never terminated.
- **Sync never loses data.** Merging a profile into itself (or a nested/overlapping directory) is refused; on conflicts both versions are kept (`name.conflict-<account>`) and replaced originals go to `~/.claude-shared/.merge-backups/<timestamp>/` instead of being deleted; writes never follow symlinks inside the shared tree; appends made by a running Claude Code during a merge are reconciled; relinking is atomic.
- **Permissions**: the shared root, its subdirectories and profile directories are `0700`; `history.jsonl` and `accounts.json` are `0600` (previously world-readable). `doctor` fails on loose shared-state permissions.
- **Project folders**: directory names with `_` (and other non-alphanumerics) now map to Claude Code's project folders correctly, so their sessions, transcripts and scratchpads are found.
- **Sessions & handoff**: blank or ambiguous session IDs are rejected instead of picking the latest session (and `claude-stop` never uses an implicit session); a session live in another process is always resumed with `--fork-session`; implicit selection prefers the current directory; recycled PIDs are never treated as (or signalled as) Claude Code processes; stale job state no longer leaks into session status; a session only counts as routed when a live router slot owns it; `--stop-source` confirms the source exited before resuming; `--safe-permissions` strips every bypass flag from respawned sessions.
- **CLI**: `claude-hub -h <command>` shows help instead of running the command; mistyped options of `pool`/`switch`/`handoff`/`adopt` are rejected with a suggestion instead of being forwarded to Claude Code; `add --config-dir` and `remove --delete-dir` refuse home, shared, scratchpad, bin and other accounts' directories; `switch` without `--to` only updates settings; an empty router result is an error; `stop --json` always returns a list with per-ID status; `init --json` prints pure JSON and `init --force` keeps customizations and backs up the registry; output into a closed pipe exits quietly; `claude-hub token` exits with `claude setup-token`'s status.
- **Usage dashboard**: `--watch` no longer flickers (alternate screen, single write per frame) and probes each account at most every 5 minutes; fleet bars add up (used + usable + blocked); lines fit 80 columns; usage history keeps 7 days in time buckets under 150 KB; corrupt cache files are tolerated; ISO timestamps without a time zone are UTC; an empty `NO_COLOR` no longer disables color; tokens are masked to their last 4 characters; usage probes always bypass the router.
- **Launcher**: a stale router endpoint whose PID was recycled is no longer trusted; registry values with escapes are decoded correctly; generated wrappers never overwrite files claude-hub did not create.
- **Doctor**: detects dangling links, stale launcher/wrappers, outdated or hung routers and shell hooks; `doctor --fix` only performs safe repairs (permissions, links, generated files) and never merges data.

### Changed
- Release workflow verifies the tag matches `__version__` and no longer overwrites existing release assets; CI checkouts no longer persist credentials.
- `scripts/install.sh` and `scripts/install.ps1` run `claude-hub sync` after upgrading an existing setup.
- CLI usage probes (`claude -p`) only run with `--cli-probe` or `CLAUDE_HUB_PROBE_MODE=cli`.

### Upgrade notes
- Routers started by claude-hub 0.3.0 or older cannot hand over their socket. Run `claude-router restart` once when no session is in the middle of a response; every later restart is zero-downtime.
- Run `claude-hub sync` once to apply the new permissions and refresh the launcher and wrappers (later upgrades refresh them automatically).

## [0.3.0] - 2026-12-11

### Added
- **Native Windows support**: `.cmd` account and shortcut wrappers, a pure-Python launcher (`claude-hub launch <account> [args…]`) that mirrors the POSIX `claude-profile` launcher exactly, PowerShell loader (`claude.ps1`) with `$PROFILE` hooks (`--shell powershell`/`pwsh`), Git Bash support, and NTFS junction / hard-link fallbacks when symlinks need Developer Mode.
- **`scripts/install.ps1`** one-command Windows installer (uv → pipx → pip) that also puts `%USERPROFILE%\.local\bin` on the user `PATH`.
- **Cross-platform compatibility layer** (`claude_hub.compat`): process liveness, process table (`/proc`, `ps`, CIM/Toolhelp32), termination, detached daemons, file locks (`fcntl`/`msvcrt`), link handling, link-safe deletion and console setup.
- **Install-method-agnostic wrappers**: generated wrappers and loaders locate `claude-hub` dynamically (uv tool, pipx, pip `--user`, editable installs or `python -m claude_hub`) instead of assuming `~/.local/bin/claude-hub`.
- Linux/Windows `.credentials.json` interactive logins are recognized for status, pooling, handoff eligibility and zero-cost usage checks; `--login` alias for `--keychain`.
- `claude-hub doctor` reports platform/Python details, the resolved `claude-hub` entry point, `PATH` setup, PowerShell hooks and PowerShell/Windows token exports.
- CI now tests Windows, macOS and Linux on Python 3.10 – 3.14, parse-checks the PowerShell installer and smoke-tests the CLI.

### Fixed
- `claude-hub remove --delete-dir` could follow Windows junctions into `~/.claude-shared` on Python < 3.12; deletion is now link-safe and refuses protected directories (home, shared state, default profile, bin dir).
- Router: a failure after the response started streaming wrote a second HTTP status line into the stream; it now closes the connection cleanly instead.
- Router: malformed control payloads (non-numeric thresholds, bad PIDs, non-object JSON, invalid chunked framing or `Content-Length`) crashed the request thread instead of returning HTTP 400; control bodies are size-capped.
- Router: non-ASCII secrets raised `TypeError` in the constant-time comparison; compressed `401` bodies are now decoded before revocation detection; the daemon falls back to another port if its port is taken at bind time and reports early startup crashes.
- Router: Windows `SO_REUSEADDR` allowed another process to bind the same port; `SO_EXCLUSIVEADDRUSE` is used instead.
- Usage: an expired-scope login token was reported as "no token" instead of falling back to header telemetry; concurrent CLI and router cache writes could drop each other's accounts (now serialized with file locks).
- Probe and usage dashboards no longer abort when one account's probe raises.
- `pid_alive` crashed on out-of-range PIDs, and `terminate_process` now refuses `0`/`-1` (which would signal a whole process group or every user process).
- Relative `CLAUDE.md` symlinks were misdetected; subprocess timeouts in `claude-stop` raised uncaught exceptions; `claude-hub token` crashed without a TTY; a corrupt `accounts.json` produced a traceback instead of a clear error.
- Default-account credential detection checked the wrong `.claude.json` path during pooling and `--to auto` selection.
- `claude-sessions --cwd` now compares paths case-insensitively on Windows; scratchpad counting tolerates unreadable directories.

### Changed
- Version is now single-sourced from `claude_hub/__init__.py`; the package ships `py.typed`.
- `launch`, `exec` and `hub` are reserved account names.
- Rewrote the `claude-hub` overview and per-command help: grouped by workflow, accurate on every OS (interactive `--login` instead of Keychain-only wording, PowerShell setup), fits 100 columns, and `claude-hub help launch` / `claude-hub launch --help` now document the launcher, its flags and environment variables.
- `claude-hub doctor` reports optional integrations (such as PowerShell functions) as `INFO` rather than warnings; with `CLAUDE_HUB_HOME` set, PowerShell profile paths are derived from that home instead of the real `$PROFILE`.

## [0.2.0] - 2026-12-10

### Added
- **Unified Multi-Account Pool Station (`claude-hub pool` / `claude-pool`)**: Launch Claude Code backed by your entire fleet of accounts — or pass `-a work,backup` to pool 2–3 chosen accounts interchangeably — with `--resume`, `--bg`, `--threshold`, and `--policy`.
- **Proactive pre-limit account switching (default `96%`)**: Both pre-flight (before sending `/v1/messages`) and post-response (immediately after an HTTP 200 pushes `5h` or `7d` utilization to `>= threshold`), the local router pre-switches the session to the next optimal account in its pool BEFORE Claude Code ever hits 100% — plus reactive HTTP 429/401 failover as a safety net.
- **Intelligent expiry-first scheduler (`smart` policy, default)**: Prioritizes spending tokens whose weekly (`7d`) or active `5h` windows expire soonest (avoiding wasted expiring quotas) while protecting weekly caps, applying an anti-thrash runway guard, and automatically re-admitting accounts once their reset timestamp elapses. Configurable via `claude-router policy smart|headroom|priority` and `claude-router threshold <50-99>`.
- **Default `--dangerously-skip-permissions` with `--safe-permissions` opt-out**: `claude-profile`, `claude-pool`, `claude-handoff`, and `claude-adopt` now pass `--dangerously-skip-permissions` automatically for interactive/resumed sessions (skipping management subcommands and explicit `--permission-mode`/`--restricted`/`--safe-mode` flags; opt out anytime with `--safe-permissions` or `CLAUDE_HUB_SKIP_PERMISSIONS=0`).
- **Zero-restart live account switching (`claude-hub switch` / `claude-switch`)**: Local loopback auth-routing daemon (`claude-hub router` / `claude-router`) on `127.0.0.1` lets you hot-swap any running Claude Code session's account or live `--pool` in place with **0ms downtime** — keeping all running monitors, background shells, subagents, thinking state, scratchpad, and terminal context 100% untouched.
- **Router performance & hardening**: Reuses a single TLS context across HTTPS requests, mtime-caches `accounts.json` and per-account `oauth_token` files (<1ms routing overhead), mirrors usage state in memory, and rotates `router.log` at 1 MB (`0600`).
- **Unified `claude-usage` quota dashboard & graph**: Displays a **Unified Fleet Capacity** overview (5h pool, 7d pool, and proportional multi-account usable headroom bar) plus a high-precision 1/8-block dual-window bar graph (`0%..100%`) showing **both** 5-hour session and 7-day weekly status, exact reset countdowns, live session tags (`[fg:1]`, `[bg:1 ⚡]`), rolling trend sparklines, proactive high-usage switch hints, `--compact` table mode, and `--watch [sec]` live refresh.
- **Live child shell & monitor detection across both FG and BG sessions**: `claude-sessions`, `claude-switch`, `claude-handoff`, and `claude-stop` now inspect active background shells and monitors spawned by live foreground and background Claude processes (unwrapping Claude Code's shell-snapshot boilerplate cleanly).
- **FG-LIVE protection & scratchpad continuity snapshots**: For legacy/direct sessions started without the router, `claude-handoff` protects running foreground sessions and their shells/monitors (auto-forking by default, or saving `handoff-continuity-<id>.md` into the shared scratchpad when `--stop-source` is passed).
- **Rich, scenario-driven help & router doctor checks**: `claude-hub` / `--help` and `claude-hub help <command>` walk through `claude-pool`, zero-restart switching, proactive rotation, permissions defaults, and legacy handoffs with copy-pasteable examples; `claude-hub doctor` audits `0700`/`0600` router permissions and status.

## [0.1.0] - 2026-12-08

### Added
- Registry-driven multi-account architecture (`~/.claude-shared/accounts.json`) with `init`, `add`, `remove`, `priority`, and `sync`.
- Full cross-account state unification across 17 entries (`projects`, `tasks`, `plans`, `todos`, `teams`, `agent-memory`, `agents`, `commands`, `output-styles`, `rules`, `workflows`, `file-history`, `paste-cache`, `plugins`, `session-env`, `skills`, `history.jsonl`) with non-destructive merging.
- Persistent shared scratchpad (`CLAUDE_CODE_TMPDIR=~/.claude-shared/tmp`) with `0700` non-symlink enforcement, macOS 104-byte UDS path validation, and APFS copy-on-write legacy `/tmp` cloning.
- Portable zero-dependency POSIX `/bin/sh` launcher (`claude-profile`) eliminating global `CLAUDE_CODE_OAUTH_TOKEN` lock-in while supporting both 1-year `oauth_token` files and `--keychain` interactive logins.
- Seamless foreground and background session handoff (`handoff` / `adopt`), automatic `CLAUDE_CODE_TASK_LIST_ID` pinning across forks, in-flight shell command protection, and `--to auto` fallback selection.
- Safe cross-account session stopper (`claude-hub stop` / `claude-stop`) supporting both background daemon workers and verified foreground PIDs by session ID, with in-flight shell protection, `--account`, `--force`, `--kill`, `--rm`, and `--dry-run`.
- Built-in 1-year token manager (`claude-hub token`) with format validation, duplicate-paste protection, and automatic probe-cache invalidation.
- Live 5-hour session and 7-day weekly quota dashboard (`claude-hub usage` / `claude-usage`) with concurrent HTTP inspection, color-coded progress bars, exact reset countdowns, `★ Recommended` headroom ranking, zero-token Keychain `/api/oauth/usage` support, and `--local` telemetry.
- Rich color-coded grouped help (`claude-hub help [command]`) with real-world examples and shortcuts.
- Concurrent live API/quota probing (`claude-accounts --probe`) with token-fingerprint-aware TTL caching.
- Terminal-width-aware ANSI/Unicode rendering engine (`ui.py`) with dynamic gutters, middle path elision, clean tree sub-lines, `NO_COLOR`, and `--json` output.
- Comprehensive security & integrity auditor (`claude-hub doctor [--probe] [--fix]`) and auto-generated Fish/Zsh/Bash shell loaders.
