<div align="center">

# `claude-hub`

### Zero-Restart Multi-Account Pool, Live Auth Router & Unified Quota Control Plane for Claude Code

Never stop a long-running Claude Code session when a 5-hour or weekly usage cap hits.<br>
Pool all your Claude accounts into one seamless station — keeping live monitors, background shells, extended thinking, tasks, plans, and scratchpads **100% untouched**.

<p>
  <a href="https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml"><img src="https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Jerlshin/claude-hub/releases/latest"><img src="https://img.shields.io/github/v/release/Jerlshin/claude-hub?label=release&color=blue" alt="Latest Release"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.10%2B-3776ab.svg" alt="Python 3.10+"></a>
  <a href="#installation"><img src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg" alt="Zero Dependencies"></a>
  <a href="#installation"><img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey.svg" alt="macOS & Linux"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT License"></a>
</p>

[Features](#-why-claude-hub) · [Terminal Showcase](#-terminal-showcase) · [Architecture](#-how-it-works) · [Installation](#-installation) · [Quick Start](#-quick-start) · [Smart Scheduling](#-intelligent-expiry-first-scheduling) · [CLI Reference](#-cli-reference) · [Security](#-security-by-design)

</div>

---

## ✨ Terminal Showcase

### Unified Fleet Capacity & Dual-Window (`5h` + `7d`) Quota Graph (`claude-usage`)

```text
Claude Code Usage & Quotas  v0.2.0
  Accounts  4 configured · 3 ready · 1 limited
  Fetched   live concurrent (0.42s)  ·  router ● 127.0.0.1:17842 (auto @96% · smart)

UNIFIED FLEET CAPACITY  (3/4 ready · 1.58/4.00 effective seats free · 40% usable)
──────────────────────────────────────────────────────────────────────────────────────────
  5h Session Pool  │████████▋░░░░░░░░░░░░░░░░░░░░░░░░░░░│   24% used  · 2.04/4.00 seats usable
  7d Weekly Pool   │█████████████████████▋░░░░░░░░░░░░░░│   60% used  · 1.59/4.00 seats usable
  Usable Headroom  │██████████████░░░░░░░░░░░░░░░░░░░░░░│   40% free  · 1.58/4.00 effective seats
                   ■ personal 93%  ■ work 56%  ■ team 9%  □ backup 0%

QUOTA GRAPH  (5h Session & 7d Weekly)
ACCOUNT      STATUS      WIN   0%       25%       50%       75%    100%   USED  RESETS / DETAILS
────────────────────────────────────────────────────────────────────────────────────────────────────────────
★ personal   ● OK        5h   │▊·······································│    2%  resets in 2h 45m (00:50)
                         7d   │██▊·····································│    7%  resets Dec 17 00:00 (6d 1h)

  work       ● OK        5h   │█▎······································│    3%  resets in 2h 45m (00:50)
                         7d   │█████████████████▋······················│   44%  resets Dec 14 11:00 (3d 12h)

  team       ▲ WARN      5h   │████████████████████████████████████▍···│   91%  resets in 55m (23:00)  [fg:1 ⚡]
                         7d   │████████████████████████████████████····│   90%  resets Dec 12 02:00 (1d 3h)

  backup     ◐ LIMITED   5h   │········································│    0%  blocked by 7d cap
                         7d   │████████████████████████████████████████│  100%  cap hit · resets Dec 11 23:00 (1d 0h)

  ★ Recommended: personal  (98% 5h · 93% 7d headroom)  →  claude
  ⚡ Heads up: team is at 91% with live routed session 3e9e32c0  →  claude-switch 3e9e32c0 --to personal
```

### Unified Multi-Account Pool & 0ms Live Switching (`claude-pool` / `claude-switch`)

```bash
# Launch Claude Code pooling ALL healthy accounts (auto-rotates at 96% before hitting caps!)
$ claude-pool

# Or interchangeably pool just 2-3 specific accounts with a custom 95% pre-switch threshold
$ claude-pool -a work,personal --threshold 95

# Or hot-swap an ALREADY running session in place (0ms downtime — monitors & shells keep running!)
$ claude-switch 3e9e32c0 --to personal
✓ Live-switched 3e9e32c0 (pid 48210): team → personal (0ms downtime — 1 shell · 2 monitors, scratchpad & context untouched)
  Next API call in that Claude session will automatically use the new account.
```

---

## 🚀 Why `claude-hub`?

Running multiple Claude Pro/Max accounts (personal, work, team, backup seats) without orchestration breaks down the moment you hit a 5-hour or 7-day limit mid-task:

| Pain Point Without `claude-hub` | Solved With `claude-hub` |
|---|---|
| **Monitors & background shells die** when you restart Claude Code on a backup account | **Zero-restart live switching (`claude-switch` / `claude-pool`)**: local `127.0.0.1` auth router swaps credentials inside the *same* running `claude` PID — monitors, shells, thinking signatures, subagents & scrollback stay 100% alive |
| **You hit 100% caps mid-turn** and lose flow waiting on rate limits | **Proactive pre-limit rotation (default `96%`) + reactive HTTP `429`/`401` failover**: rotates *before* hitting 100% on either 5h or 7d windows, and retries unexpected bursts transparently |
| **Weekly tokens expire unused** on accounts resetting tomorrow while you burn a fresh 7-day account | **Expiry-first `smart` scheduler**: prioritizes spending quotas whose weekly or active 5-hour windows expire soonest, respects weekly caps, and re-admits accounts the moment their reset elapses |
| **Tasks, plans, skills & scratchpads vanish** when switching `CLAUDE_CONFIG_DIR` | **17-entry unified shared state (`~/.claude-shared/`) + persistent `CLAUDE_CODE_TMPDIR`**: transcripts, `tasks/`, `plans/`, `skills/`, `plugins/`, `agent-memory/`, and scratchpads stay shared across every account and survive reboots |
| **Global `CLAUDE_CODE_OAUTH_TOKEN` hijacks profiles** or leaks in `.zshrc` / `config.fish` | **Zero-secret shell loaders & `0600` per-profile auth**: clears inherited tokens, injects profile credentials only into `exec claude`, coexists cleanly with `--keychain` |
| **No fleet-wide visibility** across 5h & 7d windows | **`claude-usage` unified dashboard**: fleet capacity bars, proportional usable headroom bar, dual `5h`/`7d` 1/8-block graphs, both reset countdowns, trend sparklines & `--watch` |

---

## 🧠 How It Works

```mermaid
flowchart LR
    CLI["claude-pool / claude-work<br/>(claude-profile POSIX launcher)"] -->|"ANTHROPIC_BASE_URL=<br/>http://127.0.0.1:17842/r/&lt;secret&gt;/&lt;acct&gt;/&lt;slot&gt;"| Router["claude-hub Local Auth Router<br/>127.0.0.1 (0600 secret · &lt;1ms overhead)"]
    Router -->|"1. Passthrough until switched<br/>2. Pre-switch @ 96% (smart expiry-first)<br/>3. Reactive 429/401 retry + SSE stream"| API["Anthropic API<br/>https://api.anthropic.com"]
    API -.->|"anthropic-ratelimit-unified-*<br/>headers (free live telemetry)"| Cache["~/.claude-shared/<br/>.usage-cache.json &amp; .usage-history.json"]
    Switch["claude-switch / claude-router"] -->|"POST /_hub/switch<br/>(X-Claude-Hub-Secret)"| Router
    CLI <--> Shared["~/.claude-shared/<br/>projects · tasks · plans · skills · tmp (0700)"]
```

### Shared vs. Isolated Filesystem Layout

```text
~/.claude-shared/                       # Canonical cross-account state (0700)
├── accounts.json                       # Single registry of all profiles & priorities (0600)
├── router/                             # Loopback router config, 0600 secret, routes & rotating log
├── projects/                           # Shared conversation transcripts & project memory
├── tasks/   plans/   todos/   teams/   # Shared checklists, plan-mode docs & agent teams
├── skills/  plugins/ agents/ commands/ # Shared capabilities & customizations
├── file-history/ paste-cache/ ...      # Shared session artifacts & history.jsonl
├── tmp/                                # Real 0700 dir -> exported as CLAUDE_CODE_TMPDIR
└── shell/                              # Auto-generated zero-secret claude.{fish,zsh,bash} loaders

~/.claude/                              # 'default' profile (CLAUDE_CONFIG_DIR unset -> ~/.claude.json)
~/.claude-work/                         # Named profile (CLAUDE_CONFIG_DIR=~/.claude-work)
~/.claude-backup/                       # Named profile (CLAUDE_CONFIG_DIR=~/.claude-backup)
  ├── oauth_token (0600)                # Per-account 1-year setup-token (strictly isolated)
  ├── .claude.json (0600)               # Per-account identity & MCP config (strictly isolated)
  ├── daemon/  sessions/  jobs/         # Per-account background daemon & live PIDs (isolated)
  └── tasks/ plans/ projects/ ... ───►  symlinks to ~/.claude-shared/*
```

See [docs/architecture.md](docs/architecture.md) for the complete technical deep dive, scratchpad hash derivation, and macOS UDS safety invariants.

---

## 🎯 Intelligent Expiry-First Scheduling

By default (`claude-router policy smart`), `claude-pool`, `claude-switch --to auto`, `claude-handoff --to auto`, and `claude-usage` rank accounts with a weekly-aware, use-it-or-lose-it algorithm:

1. **Proactive Cap Guard (default `96%`)**: Excludes accounts at or above `switch_threshold` on *either* `5h` or `7d` so sessions rotate smoothly before hitting 100% (with a graceful `96–99%` fallback tier if every account in the pool is near cap).
2. **Weekly Burn-to-Expiry Urgency**: Prioritizes `remaining_7d / hours_until_7d_reset` — spending weekly quotas that are about to expire and vanish instead of burning fresh 7-day seats.
3. **Active `5h` Window Completion**: Prefers finishing an already-ticking 5-hour session window before waking an idle account.
4. **Anti-Thrash Runway Guard & Auto-Recovery**: Avoids bouncing into accounts with `<5%` runway left, and automatically re-admits previously `LIMITED` accounts the instant their reset timestamp elapses.

Switch policies anytime without restarting running sessions:
```bash
claude-router policy smart      # Expiry-first + weekly-aware (default)
claude-router policy headroom   # Lowest peak 5h/7d utilization
claude-router policy priority   # Strict `claude-hub priority` order
claude-router threshold 96      # Proactive pre-switch threshold (50-99)
```

---

## 📦 Installation

Requires **Python 3.10+** and an existing **[Claude Code](https://docs.anthropic.com/en/docs/claude-code)** installation (macOS or Linux). **Zero third-party Python runtime dependencies.**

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

### Via Pre-Built Release Wheel

Download the `.whl` from [GitHub Releases](https://github.com/Jerlshin/claude-hub/releases/latest) and install directly:

```bash
uv tool install claude_hub-0.2.0-py3-none-any.whl
```

### Via One-Command Installer

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
./scripts/install.sh
```

---

## ⚡ Quick Start

### 1. Auto-discover existing profiles & initialize

```bash
claude-hub init --install-shell
```

This detects `~/.claude` and any existing `~/.claude-*` profiles, merges existing `tasks/`, `plans/`, `todos/`, and transcripts non-destructively into `~/.claude-shared/`, configures persistent `~/.claude-shared/tmp`, writes `~/.local/bin/claude-*` wrappers, and wires your Fish/Zsh/Bash config.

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

### 3. Launch a Unified Pool Station (or per-account profile)

```bash
claude-pool                                   # Pool ALL healthy accounts automatically (0ms rotation @ 96%)
claude-pool -a work,backup                    # Interchangeably pool just work & backup
claude-pool -a work,backup,team --threshold 95
claude-pool --resume 3e9e32c0                 # Resume an existing session inside the pool
```

### 4. Monitor Quotas, Sessions & Switch Live

```bash
claude-usage                        # Unified fleet capacity + dual 5h/7d bar graph
claude-usage --watch                # Auto-refreshing live cockpit (default 30s)
claude-usage --compact              # Compact 1-line-per-account table
claude-sessions                     # Live FG/BG sessions, ⚡ routing, active shells/monitors & scratchpads
claude-switch 3e9e32c0 --to auto    # Instant 0ms live account switch (no restart!)
claude-router status                # Inspect loopback router, threshold, policy & live slots
claude-hub doctor --fix --probe     # Audit links, tmpdir 0700/UDS, router perms & MCP parity
```

---

## 🛠 CLI Reference

| Command | Shortcut | Description |
|---|---|---|
| `claude-hub pool [-a a,b] [--threshold 96]` | `claude-pool` | Launch unified Claude Code station pooling all (or selected) accounts with proactive 0ms rotation |
| `claude-hub switch [ID] --to <acct\|auto>` | `claude-switch` | Zero-restart live account switch or live `--pool` update (keeps monitors, shells & state intact) |
| `claude-hub router [status\|threshold\|policy\|failover\|logs]` | `claude-router` | Manage local loopback router, proactive threshold (`96%`), expiry-first `smart` policy & logs |
| `claude-hub usage [--watch] [--compact] [--local] [--json]` | `claude-usage` | Unified fleet capacity pool, dual `5h`/`7d` precision bar graph, both resets & trend sparklines |
| `claude-hub status [--probe] [--json]` | `claude-accounts` | Account overview with auth source, live BG/FG counts, router state, 5h/7d quota & status |
| `claude-hub sessions [--all] [--cwd] [--account] [--json]` | `claude-sessions` | Live/BG/recent sessions with `⚡` routing state, unwrapped child shells/monitors, tasks & scratchpads |
| `claude-hub handoff [ID] --to <acct\|auto>` | `claude-handoff` | Live-switch if routed, or safely fork/resume stopped or `--direct` sessions with continuity notes |
| `claude-hub adopt [ID] --to <acct\|auto>` | `claude-adopt` | Hand off a session directly into the target account's background daemon (`--bg --attach`) |
| `claude-hub stop <ID...> [--force] [--rm]` | `claude-stop` | Gracefully stop live BG/FG session(s) by ID across any account (protects running shells & monitors) |
| `claude-hub init [--install-shell]` | — | Auto-discover `~/.claude*` profiles, merge shared state, generate wrappers & shell hooks |
| `claude-hub add <name> [email]` | — | Provision a new account profile, link shared state, and regenerate wrappers & shell loaders |
| `claude-hub remove <name> [--delete-dir]` | — | Unregister a profile cleanly (keeps `~/.claude-<name>` unless `--delete-dir` is passed) |
| `claude-hub priority <name> <n>` | — | Set fallback priority order (lower = preferred) |
| `claude-hub token <acct> [--from-stdin \| --file]` | — | Mint or store a `0600` 1-year setup-token with format validation & duplicate-paste protection |
| `claude-hub sync` | — | Idempotently reconcile all 17 symlinks, persistent tmpdir, router perms, wrappers & shell loaders |
| `claude-hub doctor [--probe] [--fix] [--json]` | — | Audit binary, tmpdir `0700`/UDS limit, router perms, shell RC hygiene, symlinks & MCP parity |
| `claude-hub help [command]` | — | Scenario-driven help guide with workflows, shortcuts & copy-pasteable examples |

### Per-Account Launch Flags

Every launcher (`claude`, `claude-<name>`, `claude-pool`, `claude-handoff`, `claude-adopt`) passes `--dangerously-skip-permissions` by default for interactive/resumed sessions (never injected for management commands like `auth`, `doctor`, `stop`, or when `--permission-mode` / `--restricted` is passed). Override anytime:

```bash
claude                         # default profile (~/.claude), auto-routed + --dangerously-skip-permissions
claude-work                    # named profile (~/.claude-work), auto-routed + --dangerously-skip-permissions
claude-work --safe-permissions # opt out of --dangerously-skip-permissions (prompt for tool approval)
claude-work --keychain         # bypass 1-year oauth_token for this run and use macOS Keychain login
claude-work --direct           # bypass local loopback router for this run (or CLAUDE_HUB_PROXY=0)
```

---

## 🔒 Security by Design

- **Loopback-only authenticated router**: Binds strictly to `127.0.0.1`; enforces constant-time verification (`hmac.compare_digest`) of a `0600` 32-hex secret on both `/r/<secret>/...` and `/_hub/*`.
- **Zero secrets in shell configs**: `claude.{fish,zsh,bash}`, `~/.zshrc`, `~/.bashrc`, and `config.fish` never contain OAuth tokens or global `CLAUDE_CODE_OAUTH_TOKEN` exports.
- **Strict owner-only permissions**: `0700` on `~/.claude-shared/`, `tmp/`, and `router/`; `0600` on `oauth_token`, `accounts.json`, `secret`, `endpoint`, `routes.json`, `router.log`, and caches.
- **Zero token logging**: Logs and `--json` outputs never record raw OAuth tokens or prompt/response bodies; `claude-hub doctor` audits your entire setup in one command.

See [SECURITY.md](SECURITY.md) for the full security policy.

---

## 🧪 Development & Testing

```bash
git clone https://github.com/Jerlshin/claude-hub.git
cd claude-hub
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
ruff check src tests
pytest -v
```

All 58 tests run 100% offline against completely isolated temporary `CLAUDE_HUB_HOME` directories and local mock HTTP servers — zero network calls, zero API tokens consumed, and never touches your real `~/.claude*` profiles.

---

## 📚 Documentation

- [Architecture & Internals](docs/architecture.md)
- [Everyday Workflows & Tips](docs/workflows.md)
- [Security Policy](SECURITY.md)
- [Contributing Guide](CONTRIBUTING.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Changelog](CHANGELOG.md)

## License

MIT © 2026 Jerlshin J G — see [LICENSE](LICENSE).
