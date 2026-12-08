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

- **Full Cross-Account Continuity**: Unifies 17 state entries (`projects`, `tasks`, `plans`, `todos`, `teams`, `agent-memory`, `agents`, `commands`, `output-styles`, `rules`, `workflows`, `file-history`, `paste-cache`, `plugins`, `session-env`, `skills`, `history.jsonl`) into `~/.claude-shared/` while keeping auth, daemons, PID sessions, and MCP configs cleanly isolated per profile.
- **Persistent Shared Scratchpad**: Enforces a real `0700` `CLAUDE_CODE_TMPDIR` at `~/.claude-shared/tmp` (survives reboots, passes Claude Code's `O_NOFOLLOW` check, validates macOS 104-byte Unix domain socket limits, and shares scratchpad paths natively across accounts).
- **Decoupled Per-Account Auth**: Always clears inherited global `CLAUDE_CODE_OAUTH_TOKEN`; injects a profile's `0600` 1-year `oauth_token` only into the exec'd `claude` process; coexists cleanly with interactive Keychain OAuth via `--keychain` without overwriting either.
- **One-Command Session Handoff & Background Adoption**: Resume any foreground or backgrounded session on a backup account (or `--to auto`) with original `cwd`, model/effort/permission flags, persistent scratchpad, and pinned `CLAUDE_CODE_TASK_LIST_ID` — while automatically protecting live in-flight background shell commands on the source worker.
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

### 4. Seamlessly hand off when hitting a usage limit

```bash
# Resume a quota-blocked session on a backup account (foreground)
claude-handoff 3e9e32c0 --to work

# Auto-pick the current blocked/active session and highest-priority available backup account
claude-handoff --to auto

# Push directly into the backup account's background daemon & attach your terminal
claude-adopt 3e9e32c0 --to work

# Preview the exact handoff plan without changing anything
claude-handoff 3e9e32c0 --to auto --dry-run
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
| `claude-hub handoff [ID] --to <acct\|auto>` | `claude-handoff`, `claude-switch` | Resume a session on another account with tasks, plans, scratchpad, CWD & flags preserved |
| `claude-hub adopt [ID] --to <acct\|auto>` | `claude-adopt` | Hand off a session directly into the target account's background daemon (`--bg --attach`) |
| `claude-hub stop <ID...> [--force] [--rm]` | `claude-stop` | Gracefully stop live BG/FG session(s) by ID across any account (preserves state; protects in-flight cmds) |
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
claude                     # default profile (~/.claude)
claude-work                # named profile (~/.claude-work)
claude-work --keychain     # bypass 1-year oauth_token for this invocation and use Keychain login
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
