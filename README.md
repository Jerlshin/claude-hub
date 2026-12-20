<div align="center">

<img src="docs/assets/banner.svg" alt="claude-hub — one pool, every account, zero restarts" width="100%">

<br>

**Run every Claude Code account you own as one seamless, self-healing pool —<br>on macOS, Linux and Windows.**

<p>
  <a href="https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Jerlshin/claude-hub/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI"></a>
  <a href="https://github.com/Jerlshin/claude-hub/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Jerlshin/claude-hub?style=for-the-badge&logo=github&color=ff8a5b"></a>
  <a href="#-installation"><img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%20%E2%80%93%203.14-3776AB?style=for-the-badge&logo=python&logoColor=white"></a>
  <a href="#-platform-support"><img alt="macOS | Linux | Windows" src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-8b5cf6?style=for-the-badge"></a>
</p>
<p>
  <a href="#-installation"><img alt="Zero dependencies" src="https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-34d399?style=flat-square"></a>
  <a href="https://github.com/astral-sh/ruff"><img alt="Ruff" src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json&style=flat-square"></a>
  <a href="#-development"><img alt="Tests" src="https://img.shields.io/badge/tests-94%20offline-22c55e?style=flat-square&logo=pytest&logoColor=white"></a>
  <a href="SECURITY.md"><img alt="Security policy" src="https://img.shields.io/badge/security-policy-f59e0b?style=flat-square"></a>
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-0ea5e9?style=flat-square"></a>
</p>

[Features](#-features) ·
[Install](#-installation) ·
[Quick start](#-quick-start) ·
[How it works](#-how-it-works) ·
[CLI](#-cli-reference) ·
[Configuration](#%EF%B8%8F-configuration) ·
[Troubleshooting](#-troubleshooting) ·
[Docs](#-documentation)

</div>

---

## Why claude-hub?

If you use several Claude Pro/Max seats (personal, work, team, backup), Claude Code treats each one as an island: every account has its own `~/.claude*` directory, its own tasks, plans and transcripts, and hitting a 5-hour or weekly cap means killing your session, losing your running shells and monitors, and starting again somewhere else.

**claude-hub turns those islands into one pool.** A tiny loopback router sits between Claude Code and the API and can move a *running* session to another account in place, before a cap is ever hit. Shared state, persistent scratchpads and a cross-platform launcher make every account feel like the same machine.

| Without claude-hub | With claude-hub |
|---|---|
| Restarting on another account kills monitors, background shells and scrollback | **Zero-restart live switching**: the same `claude` process keeps running; only the credentials behind it change |
| You hit 100% mid-turn and wait on a rate limit | **Proactive rotation at 96%** (5h *or* 7d window) plus transparent `429`/`401` failover |
| Weekly quota expires unused on one seat while you burn another | **Expiry-first `smart` scheduler** spends the quota that resets soonest first |
| Tasks, plans, skills and scratchpads differ per account | **One shared state tree** (`~/.claude-shared`) linked into every profile, plus a persistent scratchpad |
| A global `CLAUDE_CODE_OAUTH_TOKEN` in your shell RC hijacks every profile | **Zero-secret shell loaders**; each launch gets only its own account's credentials |
| No idea which account has headroom | **`claude-usage`** fleet dashboard with 5h/7d graphs, reset countdowns and recommendations |

---

## ✨ Features

<table>
<tr>
<td width="50%" valign="top">

### ⚡ Live switching & pooling
- `claude-pool` runs one session backed by all (or `-a` selected) accounts
- `claude-switch <id> --to <acct|auto>` moves a running session to another account in place, **without a restart**
- Pre-flight and post-response rotation at a configurable threshold (default **96%**)
- Reactive HTTP `429`/`401` retry on the next eligible account (quota rejections only, never burst throttling)
- `smart` / `headroom` / `priority` scheduling policies
- Zero-downtime router upgrades: `claude-router restart` hands the listening socket to the new process while running responses finish
- Optional desktop notifications when a session fails over or every account is exhausted

</td>
<td width="50%" valign="top">

### 🗂 Shared, persistent state
- 17 entries shared across profiles: `projects/`, `tasks/`, `plans/`, `skills/`, `plugins/`, `agent-memory/`, `history.jsonl` …
- Non-destructive merge of existing data on first sync
- Persistent `CLAUDE_CODE_TMPDIR` so scratchpads survive reboots
- Optional canonical `CLAUDE.md` linked into every profile

</td>
</tr>
<tr>
<td valign="top">

### 📊 Quota visibility
- `claude-usage`: fleet capacity, dual 5h/7d bar graphs, reset times, trend sparklines, `--watch`
- `claude-accounts`: auth source, live sessions and status per account
- `claude-sessions`: live/background sessions, routing state, active shells & monitors
- `claude-hub statusline --install`: the serving account and its 5h/7d quota right in Claude Code's status bar
- Usage telemetry is read from response headers, so it costs **zero extra tokens**; `claude-usage` reuses fresh router data and only probes stale accounts

</td>
<td valign="top">

### 🔁 Session lifecycle
- `claude-handoff` resumes or forks a session on another account
- `claude-adopt` moves a session into another account's background daemon
- `claude-stop` stops sessions by ID across accounts, protecting in-flight shells
- Continuity notes record running shells/monitors before a restart handoff

</td>
</tr>
<tr>
<td valign="top">

### 🔒 Secure by default
- Router binds to `127.0.0.1` only, secret-authenticated with constant-time checks
- `0700`/`0600` permissions on all state; never logs tokens or prompts
- `claude-hub doctor` audits links, permissions, RC files, router state and MCP parity
- Exclusive port binding on Windows (no `SO_REUSEADDR` port sharing)

</td>
<td valign="top">

### 🧩 Portable & dependency-free
- Pure Python standard library, Python 3.10 – 3.14
- macOS, Linux and Windows, tested in CI on all three
- fish, zsh, bash, **PowerShell** and `cmd.exe` integrations
- Works with any install method: `uv`, `pipx`, `pip`, or `python -m claude_hub`

</td>
</tr>
</table>

---

## 🖥 Platform support

| | macOS | Linux | Windows |
|---|:---:|:---:|:---:|
| Live router, pooling, switching & failover | ✅ | ✅ | ✅ |
| Account wrappers | `/bin/sh` | `/bin/sh` | `.cmd` + Python launcher |
| Shell integration | fish · zsh · bash · pwsh | fish · zsh · bash · pwsh | PowerShell · Git Bash · `cmd.exe` (via PATH) |
| Shared state links | symlinks | symlinks | symlinks, or junctions + hard link without Developer Mode |
| Interactive login store (`--login`) | Keychain | `~/.claude*/.credentials.json` | `%USERPROFILE%\.claude*\.credentials.json` |
| Process discovery | `ps` | `/proc` | CIM / Toolhelp32 |
| Unix-socket path guard (`doctor`) | 104 bytes | 108 bytes | n/a |

---

## 📦 Installation

**Requirements:** Python **3.10+** and an existing [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installation. There are no third-party runtime dependencies.

<details open>
<summary><b>macOS & Linux</b></summary>

```bash
# Recommended: uv
uv tool install git+https://github.com/Jerlshin/claude-hub.git

# Alternatives
pipx install git+https://github.com/Jerlshin/claude-hub.git
python3 -m pip install --user git+https://github.com/Jerlshin/claude-hub.git

# One-command installer (picks uv → pipx → pip automatically)
curl -fsSL https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.sh | bash
```

</details>

<details open>
<summary><b>Windows (PowerShell)</b></summary>

```powershell
# Recommended: uv
uv tool install git+https://github.com/Jerlshin/claude-hub.git

# Alternatives
pipx install git+https://github.com/Jerlshin/claude-hub.git
py -3 -m pip install --user git+https://github.com/Jerlshin/claude-hub.git

# One-command installer (also adds %USERPROFILE%\.local\bin to your user PATH)
irm https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.ps1 | iex
```

> [!TIP]
> Enable **Developer Mode** (*Settings → System → For developers*) to let claude-hub use real symlinks. Without it, claude-hub automatically falls back to NTFS junctions for shared directories and a hard link for `history.jsonl`, which behave the same day to day.

</details>

<details>
<summary><b>From a release wheel or a source checkout</b></summary>

```bash
# Wheel from https://github.com/Jerlshin/claude-hub/releases/latest
uv tool install ./claude_hub-<version>-py3-none-any.whl

# Source checkout
git clone https://github.com/Jerlshin/claude-hub.git && cd claude-hub
./scripts/install.sh          # macOS / Linux
.\scripts\install.ps1         # Windows
```

</details>

Verify with `claude-hub --version` and `claude-hub doctor`.

---

## 🚀 Quick start

### 1. Initialize

```bash
claude-hub init --install-shell                     # macOS / Linux (fish, zsh, bash)
claude-hub init --install-shell --shell powershell  # Windows (or pwsh anywhere)
```

`init` discovers `~/.claude` and every existing `~/.claude-*` profile, merges their tasks, plans and transcripts into `~/.claude-shared/` without overwriting anything, sets up the persistent scratchpad, writes `claude-<account>` wrappers to `~/.local/bin`, and hooks your shell. Then reload it:

```bash
exec $SHELL             # macOS / Linux
. $PROFILE              # PowerShell
```

### 2. Add accounts and credentials

```bash
claude-hub add work you@company.com
claude-hub token work          # mint & store a 1-year setup-token (0600, never printed)
# …or use Claude Code's interactive login instead:
claude-work auth login
```

### 3. Launch

```bash
claude                          # default account (~/.claude), routed through the hub
claude-work                     # a named account
claude-pool                     # one session pooling every healthy account
claude-pool -a work,personal --threshold 95
claude-pool --resume 3e9e32c0   # resume an existing session inside the pool
```

### 4. Watch and switch

```bash
claude-usage                    # fleet capacity + 5h/7d quota graph
claude-usage --watch            # live, auto-refreshing dashboard
claude-sessions                 # live sessions (⚡ = live-switchable), shells & monitors
claude-switch 3e9e32c0 --to auto
claude-hub statusline --install # show the serving account + 5h/7d quota in Claude Code
claude-hub doctor --probe       # verify everything, including each account's auth
```

<details>
<summary><b>Sample <code>claude-usage</code> output</b></summary>

```text
Claude Code Usage & Quotas  v0.4.0
  Accounts  4 configured · 3 ready · 1 limited
  Fetched   live concurrent (0.42s)  ·  router ● 127.0.0.1:17842 (auto @96% · smart)

UNIFIED FLEET CAPACITY  (3/4 ready · 1.58/4.00 effective seats free · 40% usable)
──────────────────────────────────────────────────────────────────────────────────────────
  5h Session Pool  │████████▋░░░░░░░░░░░░░░░░░░░░░░░░░░░│   24% used  · 2.04/4.00 seats usable
  7d Weekly Pool   │█████████████████████▋░░░░░░░░░░░░░░│   60% used  · 1.59/4.00 seats usable
  Usable Headroom  │██████████████░░░░░░░░░░░░░░░░░░░░░░│   40% free  · 1.58/4.00 effective seats

QUOTA GRAPH  (5h Session & 7d Weekly)
ACCOUNT      STATUS      WIN   0%       25%       50%       75%    100%   USED  RESETS / DETAILS
★ personal   ● OK        5h   │▊·······································│    2%  resets in 2h 45m (00:50)
                         7d   │██▊·····································│    7%  resets Dec 17 00:00 (6d 1h)
  team       ▲ WARN      5h   │████████████████████████████████████▍···│   91%  resets in 55m (23:00)  [fg:1 ⚡]
                         7d   │████████████████████████████████████····│   90%  resets Dec 12 02:00 (1d 3h)
  backup     ◐ LIMITED   5h   │········································│    0%  blocked by 7d cap
                         7d   │████████████████████████████████████████│  100%  cap hit · resets Dec 11 23:00

  ★ Recommended: personal  (98% 5h · 93% 7d headroom)  →  claude
  ⚡ Heads up: team is at 91% with live routed session 3e9e32c0  →  claude-switch 3e9e32c0 --to personal
```

</details>

---

## 🧠 How it works

```mermaid
flowchart LR
    L["claude / claude-work / claude-pool<br/>(sh launcher · .cmd + Python launcher on Windows)"]
    R["claude-hub router<br/>127.0.0.1 · secret-authenticated"]
    A["Anthropic API"]
    C["~/.claude-shared<br/>usage cache · routes · state"]
    S["claude-switch / claude-router"]
    L -- "ANTHROPIC_BASE_URL = 127.0.0.1:port/r/secret/account/slot" --> R
    R -- "pass-through · pre-switch at 96% · 429/401 retry · SSE streaming" --> A
    A -. "rate-limit headers (free telemetry)" .-> C
    S -- "POST /_hub/switch" --> R
    L <--> C
```

1. **Launch.** Each wrapper clears any inherited `CLAUDE_CODE_OAUTH_TOKEN`, points `CLAUDE_CONFIG_DIR` at the account's profile, injects only that profile's credentials, and sets `ANTHROPIC_BASE_URL` to a per-session slot on the local router.
2. **Route.** Until a switch happens, the router passes requests straight through. It reads Anthropic's rate-limit response headers to keep a live usage picture at no token cost.
3. **Rotate.** When a session's account crosses the threshold, or the API returns `429`/`401`, the router re-sends the request with the next best account from that session's pool. Claude Code never notices: same process, same scrollback, same running shells.
4. **Share.** Every profile's `projects/`, `tasks/`, `plans/`, `skills/` and friends are links into `~/.claude-shared`, and all accounts use one persistent scratchpad, so a session can be resumed from any account.

```text
~/.claude-shared/                 # shared state (0700)
├── accounts.json                 # registry of accounts & priorities (0600)
├── router/                       # port, secret, routes & rotating log (0700 / 0600)
├── projects/ tasks/ plans/ …     # shared across every profile
├── tmp/                          # persistent CLAUDE_CODE_TMPDIR (real dir, 0700)
└── shell/                        # generated claude.{fish,zsh,bash,ps1} loaders (no secrets)

~/.claude/          default profile
~/.claude-work/     named profile ─┬─ oauth_token, .claude.json, sessions/, jobs/  (isolated)
                                   └─ projects/, tasks/, plans/ …  →  ~/.claude-shared/*
```

Read the full [architecture guide](docs/architecture.md) for the scheduler, router protocol, scratchpad hashing and safety invariants.

### Scheduling policies

| Policy | Picks the account… |
|---|---|
| `smart` *(default)* | whose unused weekly quota expires soonest, finishing active 5h windows first, with an anti-thrash runway guard |
| `headroom` | with the lowest peak 5h/7d utilization |
| `priority` | with the best `claude-hub priority` rank that is still under the threshold |

```bash
claude-router policy smart
claude-router threshold 96     # 50–99
claude-router failover on      # proactive + 429/401 failover
claude-router notify important # desktop alerts: off | important | all | test
```

Only real quota rejections (the 5h/7d window or the overall unified limit reports `rejected`) mark an
account as limited and trigger failover. A `429` without a quota rejection (burst throttling, or a
request no plan can serve) is retried on one other account at most and never blocks the account.

### Upgrading the router without interrupting sessions

The router is a long-running daemon, so it keeps running the code it started with. After upgrading
claude-hub, `claude-router status` shows a warning, and:

```bash
claude-router restart          # or: claude-router upgrade (only restarts if outdated)
```

On macOS and Linux the running router starts its successor on the **same listening socket**, waits
until it serves, and then finishes its in-flight responses before exiting: no connection is refused
and no stream is cut. Routes, pins and settings carry over. (Routers older than 0.4.0 cannot hand
over, so the first restart after upgrading from them should happen when no session is mid-response.)
`claude-router stop` likewise lets in-flight responses finish (`--drain SECONDS`, default 30; `--force`
to skip).

---

## 🛠 CLI reference

| Command | Shortcut | Description |
|---|---|---|
| `claude-hub pool [-a a,b] [--threshold N] [--policy P] [--resume ID]` | `claude-pool` | Launch one session pooling all (or selected) accounts |
| `claude-hub switch [ID] --to <acct\|auto> [--pool a,b] [--all]` | `claude-switch` | Hot-swap a running session's account or pool in place |
| `claude-hub router <status\|routes\|start\|stop\|restart\|upgrade\|failover\|threshold\|policy\|notify\|logs>` | `claude-router` | Manage the loopback router |
| `claude-hub statusline [--install\|--uninstall] [--account a,b]` | | Claude Code status line: serving account, 5h/7d quota, ready accounts |
| `claude-hub usage [--watch [s]] [--refresh] [--compact] [--local] [--json]` | `claude-usage` | Fleet capacity and 5h/7d quota dashboard (router telemetry first; `--refresh` probes live) |
| `claude-hub status [--probe] [--json]` | `claude-accounts` | Accounts, auth source, live sessions and status |
| `claude-hub sessions [--all] [--cwd [dir]] [--account A] [--json]` | `claude-sessions` | Live, background and recent sessions |
| `claude-hub handoff [ID] --to <acct\|auto> [--fork\|--stop-source\|--bg]` | `claude-handoff` | Live-switch if routed, otherwise resume/fork on another account |
| `claude-hub adopt [ID] --to <acct\|auto>` | `claude-adopt` | Move a session into another account's background daemon and attach |
| `claude-hub stop <ID…> [--force] [--kill] [--rm]` | `claude-stop` | Stop sessions by ID across accounts |
| `claude-hub launch <acct> [claude args…]` | `claude-<acct>` | Run Claude Code as an account (portable launcher; arguments pass through) |
| `claude-hub init [--install-shell] [--shell S]` | | Discover profiles, build shared state, wrappers and shell hooks |
| `claude-hub add <name> [email] [--priority N]` | | Provision a new account profile |
| `claude-hub remove <name> [--delete-dir]` | | Unregister a profile (shared data is never touched) |
| `claude-hub priority <name> <n>` | | Set fallback order (lower = preferred) |
| `claude-hub token <acct> [--from-stdin\|--file F]` | | Mint or store a 1-year setup-token |
| `claude-hub sync` | | Reconcile links, scratchpad, wrappers and shell loaders |
| `claude-hub doctor [--fix] [--probe] [--json]` | | Audit the whole setup and optionally repair it |
| `claude-hub help [command]` | | Scenario-driven help with examples |

### Launch flags (any wrapper or `claude-hub launch`)

| Flag | Effect |
|---|---|
| `--safe-permissions` | Don't add `--dangerously-skip-permissions` (it is added by default for sessions, never for management commands or when you pass your own permission flags) |
| `--login` / `--keychain` | Use Claude Code's stored interactive login instead of the 1-year token |
| `--direct` / `--no-proxy` | Bypass the router for this run |

---

## ⚙️ Configuration

All settings are optional; claude-hub works out of the box.

| Variable | Default | Purpose |
|---|---|---|
| `CLAUDE_HUB_HOME` | your home directory | Base directory for profiles and `~/.claude-shared` |
| `CLAUDE_HUB_BIN_DIR` | `~/.local/bin` | Where wrappers are written |
| `CLAUDE_HUB_CLAUDE_BIN` | auto-detected | Path to the real Claude Code executable |
| `CLAUDE_HUB_PROXY` | `1` | Set `0` to launch without the router |
| `CLAUDE_HUB_SKIP_PERMISSIONS` | `1` | Set `0` to stop adding `--dangerously-skip-permissions` |
| `CLAUDE_AUTH_MODE` | `auto` | `keychain` to always use the interactive login store |
| `CLAUDE_HUB_ROUTER_PORT` | `17842` | Preferred router port (`0` = any free port) |
| `CLAUDE_HUB_API_BASE` | `https://api.anthropic.com` | Upstream API base for the router and usage probes |
| `CLAUDE_HUB_USAGE_MODEL` | built-in | Model used for header-only usage probes |
| `CLAUDE_HUB_USER_AGENT` | built-in | User-Agent for usage probes |
| `CLAUDE_HUB_NO_NOTIFY` | unset | Set `1` to suppress all desktop notifications |
| `CLAUDE_HUB_NO_AUTO_SYNC` | unset | Set `1` to stop refreshing generated wrappers after an upgrade |
| `CLAUDE_HUB_DEBUG` | unset | Print full tracebacks on errors |
| `NO_COLOR` / `CLICOLOR_FORCE` | unset | Disable / force colored output (or `--color never\|always`) |

An external `ANTHROPIC_BASE_URL` (for example a corporate gateway) is always respected: claude-hub skips the router rather than overriding it.

---

## 🩺 Troubleshooting

<details>
<summary><b><code>claude-work</code>: command not found</b></summary>

The wrappers live in `~/.local/bin` (`%USERPROFILE%\.local\bin` on Windows). Run `claude-hub doctor`, which reports whether that directory is on `PATH`, then reload your shell or open a new terminal. You can always run `claude-hub launch work` directly.
</details>

<details>
<summary><b>PowerShell doesn't load the claude-hub functions</b></summary>

Windows PowerShell blocks profile scripts by default. Allow locally created scripts once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, then run `. $PROFILE`. The `.cmd` wrappers work regardless of execution policy.
</details>

<details>
<summary><b><code>doctor</code> reports a socket path that is too long</b></summary>

Claude Code creates Unix sockets under its temp directory, and macOS/Linux limit socket paths to 104/108 bytes. Move the scratchpad to a shorter path by editing `tmpdir` in `~/.claude-shared/accounts.json` (for example `~/.claude-tmp`) and run `claude-hub sync`.
</details>

<details>
<summary><b>An account shows <code>REVOKED</code> or <code>no login</code></b></summary>

Mint a new token with `claude-hub token <account>`, or log in interactively with `claude-<account> auth login`. Check with `claude-hub status --probe`.
</details>

<details>
<summary><b>The router won't start, or a session isn't live-switchable</b></summary>

Check `claude-router status` and `claude-router logs`. Sessions launched with `--direct`, with `CLAUDE_HUB_PROXY=0`, or with a custom `ANTHROPIC_BASE_URL` aren't routed; use `claude-handoff` for those. If the default port is busy, the router picks another free port automatically. If status reports the router as outdated, run `claude-router restart`; if it reports it as unresponsive, run `claude-router restart --force`.
</details>

<details>
<summary><b>Something else</b></summary>

Run `claude-hub doctor --fix` (repairs links, permissions and wrappers), then `CLAUDE_HUB_DEBUG=1 claude-hub <command>` for a full traceback, and [open an issue](https://github.com/Jerlshin/claude-hub/issues/new/choose) with the output.
</details>

---

## 🔒 Security

- The router listens on **`127.0.0.1` only** and requires a random 32-hex secret (stored `0600`) on every proxied and control request, compared in constant time.
- Tokens are injected only into the launched Claude Code process, never written to shell configs, and never logged; `--json` output never contains secrets or prompt bodies.
- State directories are `0700` and secrets `0600` (on Windows they live under your profile, protected by its ACL).
- `claude-hub remove --delete-dir` never follows links into shared data and refuses to delete protected directories.

See [SECURITY.md](SECURITY.md) to report a vulnerability.

---

## 🧪 Development

```bash
git clone https://github.com/Jerlshin/claude-hub.git && cd claude-hub
uv venv && uv pip install -e ".[dev]"
uv run ruff check src tests
uv run pytest
```

The 94 tests run fully offline against throwaway home directories and local mock servers: no network, no tokens, and your real `~/.claude*` profiles are never touched. CI runs them on Ubuntu (Python 3.10 – 3.14), macOS and Windows. See [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 📚 Documentation

| Guide | What's inside |
|---|---|
| [Architecture & internals](docs/architecture.md) | Router protocol, scheduler, shared-state matrix, platform notes |
| [Everyday workflows](docs/workflows.md) | Pooling, switching, handoffs and tuning recipes |
| [Changelog](CHANGELOG.md) | Release history |
| [Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security](SECURITY.md) | Project policies |

---

<div align="center">

**claude-hub** is an independent open-source project. It is not affiliated with, endorsed by, or sponsored by Anthropic.<br>
Use it only with accounts you own and in line with the terms that apply to them.

MIT © 2026 Jerlshin J G · [LICENSE](LICENSE)

</div>
