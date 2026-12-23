<div align="center">

<img src="docs/assets/banner.svg" alt="claude-hub: one pool, every account, zero restarts" width="100%">

<br>

**Run all your Claude Code accounts as one pool.<br>Switch a running session to another account without restarting it.**

<p>
  <a href="https://github.com/Jerlshin/claude-hub/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/Jerlshin/claude-hub/ci.yml?branch=main&style=flat-square&logo=githubactions&logoColor=white&label=CI"></a>
  <a href="https://github.com/Jerlshin/claude-hub/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Jerlshin/claude-hub?style=flat-square&color=ff8a5b"></a>
  <img alt="Python 3.10 to 3.14" src="https://img.shields.io/badge/python-3.10%E2%80%933.14-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="macOS, Linux, Windows" src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-8b5cf6?style=flat-square">
  <img alt="No runtime dependencies" src="https://img.shields.io/badge/dependencies-none-34d399?style=flat-square">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-0ea5e9?style=flat-square"></a>
</p>

[Quick start](#quick-start) ·
[Features](#features) ·
[How it works](#how-it-works) ·
[Commands](#commands) ·
[Documentation](#documentation)

</div>

---

Claude Code treats every account as an island. Each has its own `~/.claude*` directory, tasks, plans and transcripts, and when one reaches its 5-hour or weekly limit you have to quit, losing your running shells and monitors, and start again somewhere else.

**claude-hub joins them.** A small local router sits between Claude Code and the Anthropic API and moves a running session to an account with headroom before you hit the limit. The process, scrollback and background shells stay exactly where they are.

| Without claude-hub | With claude-hub |
|---|---|
| Restart to change accounts | Switch in place, mid-session |
| Stop when you hit a limit | Rotate automatically at 96% of the 5h or 7d window |
| Weekly quota expires unused on one seat | The quota that resets soonest is spent first |
| Separate history, plans and skills per account | One shared state tree across all of them |
| Guess which account has headroom | One dashboard for the whole fleet |

```text
$ claude-usage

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

## Quick start

You need Python 3.10 or newer and an existing [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installation.

### 1. Install

```bash
uv tool install git+https://github.com/Jerlshin/claude-hub.git
```

<details>
<summary>Other ways to install (pipx, pip, one-line installer)</summary>

```bash
pipx install git+https://github.com/Jerlshin/claude-hub.git
python3 -m pip install --user git+https://github.com/Jerlshin/claude-hub.git   # Windows: py -3 -m pip ...

# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.sh | bash

# Windows (PowerShell)
irm https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.ps1 | iex
```

Release wheels are on the [releases page](https://github.com/Jerlshin/claude-hub/releases/latest).

</details>

### 2. Set up your accounts

```bash
claude-hub init --install-shell       # Windows: add --shell powershell
claude-hub add work you@company.com   # repeat for each extra account
claude-hub token work                 # stores a 1-year token (or: claude-hub launch work auth login)
exec $SHELL                           # PowerShell: . $PROFILE
```

`init` picks up your existing `~/.claude*` profiles and merges their history into `~/.claude-shared` without overwriting anything.

### 3. Launch

```bash
claude-pool                     # one session backed by every healthy account
claude-pool -a work,personal    # or only the ones you choose
claude-work                     # or a single account
```

> [!IMPORTANT]
> Sessions launched through claude-hub start with `--dangerously-skip-permissions`. To keep Claude Code's permission prompts, pass `--safe-permissions` or set `CLAUDE_HUB_SKIP_PERMISSIONS=0`.

Run `claude-hub doctor` at any time to check the setup.

## Features

**Pooling and switching**
- Move a live session to another account with `claude-switch`, or let the router do it.
- Rotate at a configurable threshold, and retry on another account after a `429` or `401`.
- Choose a scheduling policy: `smart` (expiry first), `headroom` or `priority`.
- Upgrade the router without cutting in-flight responses (macOS and Linux).

**Visibility**
- 5h and 7d usage for every account, with reset countdowns and a recommendation.
- Claude Code status line showing which account is serving the session.
- Desktop notifications when a session fails over or every account is exhausted.
- Usage is read from response headers, so tracking routed sessions costs no extra tokens.

**Shared state and sessions**
- History, projects, tasks, plans, skills and plugins are shared; credentials stay per account.
- Scratchpads persist across reboots and accounts.
- Hand off, adopt or stop sessions across accounts, with running shells protected.

## How it works

```mermaid
flowchart LR
    C["Claude Code<br/>claude · claude-work · claude-pool"]
    R["claude-hub router<br/>127.0.0.1"]
    A["Anthropic API"]
    S["~/.claude-shared<br/>history · tasks · usage"]
    C -->|requests| R -->|active account's token| A
    A -.->|rate-limit headers| R
    C <--> S
    R --> S
```

1. **Launch.** The wrapper loads only that account's credentials and points Claude Code at the local router.
2. **Route.** Requests pass straight through while the router tracks usage from Anthropic's rate-limit headers.
3. **Rotate.** At the threshold, or on a rejected request, the router sends it with the next best account in the pool. Claude Code keeps running.

The [architecture guide](docs/architecture.md) covers the scheduler, router protocol and safety invariants.

## Commands

| Command | Shortcut | What it does |
|---|---|---|
| `claude-hub pool` | `claude-pool` | Launch a session backed by all or selected accounts |
| `claude-hub switch [ID] --to <acct\|auto>` | `claude-switch` | Move a running session to another account |
| `claude-hub usage [--watch]` | `claude-usage` | Fleet quota dashboard |
| `claude-hub status [--probe]` | `claude-accounts` | Accounts, auth source and live sessions |
| `claude-hub sessions` | `claude-sessions` | Live and recent sessions, routing and running shells |
| `claude-hub router <action>` | `claude-router` | Status, restart, threshold, policy, notifications, logs |
| `claude-hub handoff [ID] --to <acct\|auto>` | `claude-handoff` | Resume or fork a session on another account |
| `claude-hub adopt [ID] --to <acct\|auto>` | `claude-adopt` | Move a session into another account's background daemon |
| `claude-hub stop <ID…>` | `claude-stop` | Stop sessions by ID |

Setup and maintenance: `init`, `add`, `remove`, `token`, `priority`, `sync`, `doctor`, `statusline`, `launch`.
Run `claude-hub help <command>` for options and examples.

## Platform support

macOS, Linux and Windows are all tested in CI. Shell integration covers fish, zsh, bash and PowerShell; on Windows, `.cmd` wrappers also work from `cmd.exe`. Without Windows Developer Mode, claude-hub uses junctions and a hard link instead of symlinks.

## Security

- The router listens on `127.0.0.1` only and requires a random secret on every request.
- Tokens are passed only to the launched process. They are never written to shell configs or logs.
- State directories are `0700` and secrets `0600` (on Windows, protected by your profile's ACL).

Report vulnerabilities through the [security policy](SECURITY.md).

## Documentation

| Guide | Contents |
|---|---|
| [Everyday workflows](docs/workflows.md) | Pooling, switching, handoffs and tuning |
| [Configuration](docs/configuration.md) | Environment variables, launch flags and router settings |
| [Troubleshooting](docs/troubleshooting.md) | Common problems and fixes |
| [Architecture](docs/architecture.md) | Internals and design decisions |
| [Changelog](CHANGELOG.md) | Release history |

## Contributing

Bug reports and pull requests are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).

```bash
git clone https://github.com/Jerlshin/claude-hub.git && cd claude-hub
uv venv && uv pip install -e ".[dev]"
uv run ruff check src tests && uv run pytest
```

Tests run offline against temporary home directories and never touch your real profiles.

---

<div align="center">

claude-hub is an independent open-source project, not affiliated with, endorsed by or sponsored by Anthropic.<br>
Use it only with accounts you own and in line with the terms that apply to them.

[MIT](LICENSE) © 2026 Jerlshin J G

</div>
