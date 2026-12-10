# claude-hub

**Unified multi-account infrastructure, shared state, persistent scratchpad, and seamless session handoff for [Claude Code](https://docs.anthropic.com/en/docs/claude-code).**

[![CI](https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)](#installation)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

---

## Why `claude-hub`?

When you run multiple Claude Code accounts (e.g., personal, work, team, backup Pro/Max seats) and hit a 5-hour or weekly usage cap mid-task, switching accounts normally breaks continuity:

- **Tasks disappear** (`tasks/` is isolated per `CLAUDE_CONFIG_DIR` — your `27/34 tasks done · 6 in progress` checklist vanishes on the backup account).
- **Plans, todos, skills, and memories diverge** (`plans/`, `todos/`, `teams/`, `agent-memory/`, `agents/`, `commands/` drift across profiles).
- **Scratchpads vanish across reboots** (Claude Code defaults to volatile `/tmp/claude-<uid>/`).
- **Global `CLAUDE_CODE_OAUTH_TOKEN` hijacks every account**, and pasting tokens into `.zshrc` / `config.fish` leaks secrets in world-readable shell configs.
- **Background sessions (`claude --bg`)** stay trapped inside the quota-exhausted profile's daemon.

`claude-hub` solves all of these with a **zero-dependency Python CLI + fast POSIX `/bin/sh` launcher**:

- **Unified Multi-Account Station (`claude-pool`)**: Launch a single Claude Code session backed by your entire account pool — or pass `-a work,backup` to interchangeably pool 2–3 chosen accounts. Proactively rotates **before** hitting 100% (default `96%` on 5h or 7d) with **0ms downtime**, keeping live monitors, background shells, thinking signatures, subagents, and scratchpads 100% untouched.
- **Intelligent Expiry-First Scheduler (`smart` policy)**: Automatically prioritizes spending tokens whose weekly (`7d`) or active `5h` windows expire soonest (use-it-or-lose-it) while respecting weekly caps, avoiding thrashing, and re-admitting accounts the moment their reset timestamp passes.
- **Zero-Restart Live Switching & HTTP 429/401 Failover (`claude-switch`, `claude-router`)**: Lightweight loopback-only (`127.0.0.1`) router reuses TLS context and mtime-caches tokens (<1ms overhead per request), passively refreshes quota cache/history from response headers, supports runtime pool/threshold/policy tuning, and transparently retries unexpected 429/401 bursts.
- **Unattended Productivity by Default**: All launchers (`claude`, `claude-<acct>`, `claude-pool`, `claude-handoff`, `claude-adopt`) pass `--dangerously-skip-permissions` by default for interactive/resumed sessions — opt out anytime via `--safe-permissions` or `CLAUDE_HUB_SKIP_PERMISSIONS=0`.
- **Unified Usage Graph & Fleet Capacity Dashboard (`claude-usage`)**: Shows fleet-wide `5h` pool, `7d` pool, proportional multi-account usable headroom bar, dual-window 1/8-block bar graph (`0%..100%`) with **both** `5h` & `7d` reset countdowns, rolling trend sparklines, live session badges, `--compact`, and `--watch`.
- **Full Cross-Account Continuity**: Unifies 17 state entries (`projects`, `tasks`, `plans`, `todos`, `teams`, `agent-memory`, `agents`, `commands`, `output-styles`, `rules`, `workflows`, `file-history`, `paste-cache`, `plugins`, `session-env`, `skills`, `history.jsonl`) into `~/.claude-shared/` while keeping auth, daemons, PID sessions, and MCP configs cleanly isolated per profile.
- **Persistent Shared Scratchpad**: Enforces a real `0700` `CLAUDE_CODE_TMPDIR` at `~/.claude-shared/tmp` (survives reboots, passes Claude Code's `O_NOFOLLOW` check, validates macOS 104-byte Unix domain socket limits, and shares scratchpad paths natively across accounts).
- **Decoupled Per-Account Auth**: Always clears inherited global `CLAUDE_CODE_OAUTH_TOKEN`; injects a profile's `0600` 1-year `oauth_token` only into the exec'd `claude` process; coexists cleanly with interactive Keychain OAuth via `--keychain` and direct routing via `--direct`.
- **Smart Session Handoff & Background Adoption**: For stopped or `--direct` sessions, resumes with original `cwd`, model/effort/permission flags, persistent scratchpad, pinned `CLAUDE_CODE_TASK_LIST_ID`, live child shell/monitor detection across both FG & BG sessions, and scratchpad continuity snapshots (`--stop-source`).
- **Live Usage & Quota Dashboard (`claude-usage`)**: Fetches exact 5-hour session and 7-day weekly utilization percentages + reset countdowns across all accounts concurrently (~0.4s) with color-coded progress bars, smart `★ Recommended account` selection, local activity telemetry (`--local`), and zero-token Keychain support (`--zero-cost`).
- **Concurrent API & Quota Probing**: Check all accounts in parallel (`claude-accounts --probe`) with smart TTL caching auto-invalidated on token rotation.
- **Shell-Native & Script-Friendly**: Auto-generates Fish, Zsh, and Bash loaders, `~/.local/bin/claude-<profile>` executables (compatible with IDEs, T3 Code, and automation), clean terminal-width-aware ANSI tables, `NO_COLOR` support, and `--json` output on every read command.

---

## Architecture

```
~/.claude-shared/                       # Canonical cross-account state (0700)
├── accounts.json                       # Single registry of all profiles & priorities (0600)
├── projects/                           # Shared conversation transcripts & project memory
├── tasks/                              # Shared TaskCreate/TaskList checklists
├── plans/   todos/   teams/            # Shared plan mode files, todos, agent teams
├── skills/  plugins/ agents/ commands/ # Shared capabilities & customizations
├── file-history/ paste-cache/ ...      # Shared session artifacts & history.jsonl
├── tmp/                                # Real 0700 dir -> exported as CLAUDE_CODE_TMPDIR
└── shell/                              # Auto-generated claude.{fish,zsh,bash} loaders

~/.claude/                              # 'default' profile (CLAUDE_CONFIG_DIR unset -> ~/.claude.json)
~/.claude-work/                         # Named profile (CLAUDE_CONFIG_DIR=~/.claude-work)
~/.claude-backup/                       # Named profile (CLAUDE_CONFIG_DIR=~/.claude-backup)
  ├── oauth_token (0600)                # Per-account 1-year setup-token (isolated)
  ├── .claude.json (0600)               # Per-account identity & MCP config (isolated)
  ├── daemon/  sessions/  jobs/         # Per-account background daemon & live PIDs (isolated)
  └── tasks/ plans/ projects/ ... ───►  symlinks to ~/.claude-shared/*
```

See [docs/architecture.md](docs/architecture.md) for the full design, shared-vs-isolated matrix, and scratchpad hash verification.

---

## Installation

Requires **Python 3.10+** and an existing **Claude Code** installation (macOS or Linux). Zero third-party Python runtime dependencies.

### Via `uv` (recommended)

```bash
uv tool install git+https://github.com/Jerlshin/claude-hub.git
```

### Via `pipx` or `pip`

```bash
pipx install git+https://github.com/Jerlshin/claude-hub.git
# or:
python3 -m pip install --user git+https://github.com/Jerlshin/claude-hub.git
```

### One-command installer script

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
./scripts/install.sh
```

---

## Quick Start

### 1. Auto-discover existing profiles & initialize

```bash
claude-hub init --install-shell
```

This detects `~/.claude` and any existing `~/.claude-*` profiles, merges existing `tasks/`, `plans/`, `todos/`, and transcripts non-destructively into `~/.claude-shared/`, sets up `~/.claude-shared/tmp`, writes `~/.local/bin/claude-*` wrappers, and wires your Fish/Zsh/Bash config.

Reload your shell:

```bash
source ~/.config/fish/config.fish   # Fish
source ~/.zshrc                     # Zsh
source ~/.bashrc                    # Bash
```

### 2. Provision additional accounts & 1-year tokens

```bash
claude-hub add work you@company.com
claude-hub token work               # Runs isolated `claude setup-token` & saves 0600 oauth_token
# Or use interactive Keychain login instead:
claude-work auth login
```

### 3. Check usage, accounts & sessions across every profile

```bash
claude-usage                        # Live 5h & 7d progress bars, reset countdowns & recommended account
claude-usage --local                # Local shared session/task/scratchpad summary (zero network)
claude-accounts                     # Instant overview (shows fresh cached 5h/7d quotas automatically)
claude-accounts --probe             # Concurrent live API & quota check across all accounts
claude-sessions                     # Live FG/BG sessions, task progress, scratchpads & quota blocks
claude-sessions --all               # Include recent non-running transcripts
```

### 4. Launch a Unified Pool Station or switch live (zero restart!)

```bash
# Launch Claude Code pooling ALL healthy accounts (auto-rotates at 96% before hitting caps!)
claude-pool

# Pool just 2 or 3 specific accounts interchangeably, pre-switching at 95%
claude-pool -a work,backup
claude-pool -a work,backup,team --threshold 95

# Resume an existing session inside the unified pool
claude-pool --resume 3e9e32c0

# Manual instant 0ms live account switch (or live pool update) — monitors & shells stay running!
claude-switch 3e9e32c0 --to work
claude-switch --to auto                      # Auto-pick best expiry-aware account
claude-switch 3e9e32c0 --pool work,backup    # Pin running session's failover pool live

# Tune the local loopback router live (zero restart)
claude-router status
claude-router threshold 96                   # Pre-switch before 100% cap (50-99, default 96)
claude-router policy smart                   # smart (expiry-first) | headroom | priority
claude-router failover on                    # Enable proactive + 429/401 auto-failover

# For stopped or --direct sessions, resume/fork cleanly on another account:
claude-handoff 3e9e32c0 --to work --fork     # Keep old window + shells/monitors alive; fork copy
claude-handoff 3e9e32c0 --to work --stop-source  # Save shell/monitor manifest to scratchpad & resume
claude-adopt 3e9e32c0 --to work              # Push into backup account's background daemon & attach
```

### 5. Audit everything with `doctor`

```bash
claude-hub doctor --probe
claude-hub doctor --fix             # Auto-repairs symlinks, wrappers, and 0600/0700 permissions
```

---

## CLI Reference

| Command | Shortcut | Description |
|---|---|---|
| `claude-hub init` | — | Auto-discover existing `~/.claude*` profiles, merge shared state, generate wrappers & shell hooks |
| `claude-hub status [--probe] [--json]` | `claude-accounts` | Account table with auth source, live BG/FG counts, 5h/7d quota & status |
| `claude-hub usage [--cached] [--local] [--zero-cost] [--json]` | `claude-usage` | Live 5h & 7d quota progress bars, reset countdowns & recommended account |
| `claude-hub sessions [--all] [--cwd] [--account] [--json]` | `claude-sessions` | Unified view of active/background/recent sessions, task progress, scratchpad counts & blocks |
| `claude-hub pool [-a a,b] [--threshold 96]` | `claude-pool` | Launch unified Claude Code station pooling all (or selected) accounts with proactive 0ms rotation |
| `claude-hub switch [ID] --to <acct\|auto>` | `claude-switch` | Zero-restart live account switch or live `--pool` update (keeps monitors, shells & state intact) |
| `claude-hub router [status\|threshold\|policy\|failover]` | `claude-router` | Manage local loopback router, proactive threshold (96%), expiry-first `smart` policy & logs |
| `claude-hub usage [--watch] [--compact] [--local]` | `claude-usage` | Unified fleet capacity pool, dual 5h/7d precision bar graph, both resets & trend sparklines |
| `claude-hub handoff [ID] --to <acct\|auto>` | `claude-handoff` | Live-switch if routed, or resume/fork stopped/direct sessions (preserves tasks & scratchpad) |
| `claude-hub adopt [ID] --to <acct\|auto>` | `claude-adopt` | Hand off a session directly into the target account's background daemon (`--bg --attach`) |
| `claude-hub stop <ID...> [--force] [--rm]` | `claude-stop` | Gracefully stop live BG/FG session(s) by ID across any account (protects running shells & monitors) |
| `claude-hub token <acct> [--from-stdin \| --file]` | — | Mint or store a `0600` 1-year setup-token with format validation & duplicate-paste protection |
| `claude-hub add <name> [email]` | — | Provision a new account profile, link shared state, and regenerate wrappers & shell loaders |
| `claude-hub remove <name> [--delete-dir]` | — | Unregister a profile cleanly (keeps `~/.claude-<name>` unless `--delete-dir` is passed) |
| `claude-hub priority <name> <n>` | — | Set fallback order used by `--to auto` (lower = preferred) |
| `claude-hub sync` | — | Idempotently reconcile all symlinks, persistent tmpdir, wrappers, and Fish/Zsh/Bash loaders |
| `claude-hub doctor [--probe] [--fix] [--json]` | — | Audit binary, tmpdir `0700`/UDS limit, shell RC secret hygiene, symlinks, perms & MCP parity |
| `claude-hub help [command]` | — | Grouped developer help guide with workflows, shortcuts & examples |

### Per-Account Launchers

Every account gets both a shell function and a standalone executable in `~/.local/bin/` (ideal for T3 Code, editor terminals, and scripts):

```bash
claude                         # default profile (~/.claude), auto-routed + --dangerously-skip-permissions
claude-work                    # named profile (~/.claude-work), auto-routed + --dangerously-skip-permissions
claude-pool -a work,backup     # unified station interchangeably pooling work & backup
claude-work --safe-permissions # opt out of default --dangerously-skip-permissions (prompt for tools)
claude-work --keychain         # bypass 1-year oauth_token for this invocation and use Keychain login
claude-work --direct           # bypass local loopback router for this invocation
```

---

## Development & Testing

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
ruff check src tests
pytest
```

All tests run against completely isolated temporary `CLAUDE_HUB_HOME` directories and a mock `claude` binary — they never touch your real `~/.claude*` profiles.

---

## Documentation

- [Architecture & Internals](docs/architecture.md)
- [Workflows & Tips](docs/workflows.md)
- [Security Model](SECURITY.md)
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)

## License

MIT © 2026 Jerlshin J G — see [LICENSE](LICENSE).
