# claude-hub

**Unified, CLI-native live orchestration layer for managing multiple Claude Code subscription accounts across macOS, Linux, and Windows.**

`claude-hub` makes multiple independently authenticated Claude accounts feel like one resilient, quota-aware execution environment—operating transparently beneath Claude Code with **zero-restart live account switching at request boundaries**, intelligent expiring-capacity scheduling, model-specific capability isolation, durable SQLite analytics, an interactive 6-tab terminal dashboard, and AES-256-GCM encrypted cross-machine synchronization.

> **Upgrading from v0.4 or v0.5?** Read [docs/migration.md](docs/migration.md) (automatic lossless SQLite v1 → v2 migration with backup & rollback).

---

## Key Capabilities

- **Zero-restart live account switching (`claude-hub run` / `claude-switch`)**: A lightweight `127.0.0.1`-only loopback auth router switches the serving account between requests inside a single long-lived Claude Code process—preserving PID, terminal, conversation history, scratchpad, tasks, MCPs, and live background shells/monitors without handoff summaries or modifying project files.
- **Native session & thinking continuity**: Forwards requests verbatim first (verified HTTP 200 across distinct personal orgs with extended/adaptive thinking on Claude Opus 5.6); falls back cleanly (`thinking-binding-controls-2026-08-01` → surgical foreign-thinking strip) only if a strict org/model returns HTTP 400 signature mismatch, logging the exact continuity mode.
- **Model-specific capability isolation**: Evaluates `Opus`, `Sonnet`, `Haiku`, `Fable`, `Mythos`, and future model families independently. A plan lacking Fable credits fails over transparently to a Fable-eligible account without poisoning Opus or Sonnet routing.
- **Intelligent quota-aware scheduling**: Dynamically scores accounts using earliest-expiring usable weekly/5h capacity, EWMA burn velocity, confidence-adjusted dynamic safety margins, concurrent leases, session cache-warmth affinity, anti-oscillation hysteresis, and circuit breakers—with an intelligible explanation for every decision.
- **Comprehensive persistent analytics (`claude-hub stats`)**: Durable WAL-mode SQLite ledger passively captures input, output, 5m & 1h cache creation, cache read, and thinking tokens from compressed SSE streams and native hooks—with daily/weekly/monthly/yearly/custom reports, latency percentiles (TTFB & total p50–p99), tok/s throughput, cache hit rates & savings, and versioned API-equivalent cost estimates (distinct from subscription charges).
- **Interactive 6-tab TUI (`claude-hub tui`)**: Flicker-free live auto-refreshing dashboard (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`) with Unicode + ASCII fallback charts, narrow-terminal layouts, keyboard switching, and `NO_COLOR` support.
- **Local-first encrypted cross-machine sync (`claude-hub sync init|join|now`)**: AES-256-GCM authenticated op-log sync over a shared folder or private Git repo across macOS, Windows, and Linux—with HLC clock-skew handling, idempotent CRDT merges, opt-in conflict-safe transcript sync, and a strict firewall ensuring OAuth tokens and local PIDs never leave the host.

---

## Installation

Requires **Python 3.10+** and [Claude Code](https://code.claude.com/docs/en/overview). Single runtime dependency: `cryptography` (prebuilt abi3 wheels).

```sh
# Install the release wheel with uv (recommended)
uv tool install https://github.com/Jerlshin/claude-hub/releases/download/v1.0.0/claude_hub-1.0.0-py3-none-any.whl

# Or one-command installer (macOS / Linux)
curl -fsSL https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.sh | bash
```

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.ps1 | iex
```

Initialize and verify:

```sh
claude-hub init --install-shell           # add `--shell powershell` on Windows
exec $SHELL                               # or open a new terminal / `. $PROFILE`
claude-hub token work                     # store isolated 1-year setup-token (0600)
claude-hub statusline --install           # optional: show live serving account in Claude Code
claude-hub observe --install              # optional: capture native hook telemetry too
claude-hub doctor                         # verify links, perms, SQLite, auth isolation & router
```

---

## Everyday Usage

```sh
# Launch live-routed Claude Code with automatic mid-session account switching
claude-hub run
claude-hub run -a work,backup --model opus
claude-hub run --direct                   # bypass live router for one run

# Switch a running routed session in place (no restart) or unpin back to auto
claude-hub switch latest --to backup
claude-hub switch latest --unpin

# Live 6-tab TUI, fleet capacity bars & persistent analytics
claude-hub tui
claude-hub usage --watch
claude-hub stats --range month --by model
claude-hub accounts --health
claude-hub sessions --all

# Encrypted cross-machine sync (macOS <-> Windows <-> Linux; never syncs tokens)
claude-hub sync init ~/Sync/claude-hub --backend folder
claude-hub sync join ~/Sync/claude-hub    # on your other computer
claude-hub sync now
claude-hub sync backup ~/claude-hub.chbak
```

---

## Honest Operational Boundaries

- **Prompt caches on switch**: Switching to a different organization warms the conversation prefix cache on the target org (global system-prompt cache hits still occur; verified empirically).
- **Hidden provider-side reasoning state**: Conversation transcripts and signed thinking blocks are preserved natively, but inaccessible server-side internal state is never claimed to transfer.
- **Ambiguous POST safety**: Pre-send TCP/TLS connect errors retry with exponential backoff; once request bytes are transmitted, ambiguous mid-stream disconnects are never blindly replayed (preventing duplicate tool calls or edits).
- **Machine boundaries**: Cross-machine sync unifies analytics, quota observations, switches, capabilities, preferences, and (opt-in) transcripts—never OAuth tokens or live OS process memory/PIDs.

---

## Documentation

- [Architecture & Internals](docs/architecture.md)
- [Workflows & Operations](docs/workflows.md)
- [Configuration & Scheduling](docs/configuration.md)
- [Migration & Rollback (v0.4 / v0.5 → v1.0)](docs/migration.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security Policy](SECURITY.md)
- [Engineering Plan & Verification Matrix](docs/ENGINEERING_PLAN.md)
- [Architectural Decision Records](docs/adr/) · [Protocol Research Log](docs/research/2026-12-protocol-and-ecosystem.md)
- [Changelog](CHANGELOG.md)
