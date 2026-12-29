# claude-hub

**Unified, CLI-native live orchestration layer for managing multiple Claude Code subscription accounts across macOS, Linux, and Windows.**

`claude-hub` makes multiple independently authenticated Claude accounts feel like one resilient, quota-aware, **multi-computer distributed** execution environment—operating transparently beneath Claude Code with **zero-restart live account switching at request boundaries**, intelligent expiring-capacity scheduling, model-specific capability isolation, durable SQLite analytics, an interactive 6-tab terminal dashboard, and **real-time Cloudflare Durable Objects coordination** (Free plan, $0/month) alongside AES-256-GCM encrypted folder/Git backups.

> **Upgrading from v1.0 / v0.5 / v0.4?** Read [docs/migration.md](docs/migration.md) (automatic lossless SQLite migration with backup & rollback).
> **Setting up real-time multi-computer sync?** Read [docs/cloud-deployment.md](docs/cloud-deployment.md).

---

## Key Capabilities

- **Zero-restart live account switching (`claude-hub run` / `claude-switch`)**: A lightweight `127.0.0.1`-only loopback auth router switches the serving account between requests inside a single long-lived Claude Code process—preserving PID, terminal, conversation history, scratchpad, tasks, MCPs, and live background shells/monitors without handoff summaries or modifying project files.
- **Native session & thinking continuity**: Forwards requests verbatim first (verified HTTP 200 across distinct personal orgs with extended/adaptive thinking on Claude Opus 5.6); falls back cleanly (`thinking-binding-controls-2026-08-01` → surgical foreign-thinking strip) only if a strict org/model returns HTTP 400 signature mismatch, logging the exact continuity mode.
- **Model-specific capability isolation**: Evaluates `Opus`, `Sonnet`, `Haiku`, `Fable`, `Mythos`, and future model families independently. A plan lacking Fable credits fails over transparently to a Fable-eligible account without poisoning Opus or Sonnet routing.
- **Intelligent quota-aware scheduling**: Dynamically scores accounts using earliest-expiring usable weekly/5h capacity, EWMA burn velocity, confidence-adjusted dynamic safety margins, concurrent leases, session cache-warmth affinity, anti-oscillation hysteresis, and circuit breakers—with an intelligible explanation for every decision.
- **Comprehensive persistent analytics (`claude-hub stats`)**: Durable WAL-mode SQLite ledger passively captures input, output, 5m & 1h cache creation, cache read, and thinking tokens from compressed SSE streams and native hooks—with daily/weekly/monthly/yearly/custom reports, latency percentiles (TTFB & total p50–p99), tok/s throughput, cache hit rates & savings, and versioned API-equivalent cost estimates (distinct from subscription charges).
- **Interactive 6-tab TUI (`claude-hub tui`)**: Flicker-free live auto-refreshing dashboard (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`) with Unicode + ASCII fallback charts, narrow-terminal layouts, keyboard switching, and `NO_COLOR` support.
- **Real-time multi-computer coordination (`claude-hub sync init https://...`)**: Optional zero-cost Cloudflare Workers + SQLite Durable Objects coordinator using the WebSocket Hibernation API (`$0/month` Free plan). Unifies accounts across MacBook, Windows, and Linux even when each machine uses different setup tokens (`accounts identity` / `accounts link`), propagates quota exhaustions & Fable model limits immediately, prevents conflicting cross-machine reservations via transactional fencing tokens, converges global analytics across 90-day rollups (`stats --global --by machine`), and degrades gracefully to local-first operation offline. All Claude credentials, prompts, responses, PIDs, and source files stay strictly local (enforced by a dual privacy firewall). Optional v1.0.0 AES-256-GCM folder/Git sync remains supported for offline backups.

---

## Installation

Requires **Python 3.10+** and [Claude Code](https://code.claude.com/docs/en/overview). Lightweight runtime dependencies: `cryptography` and `websockets` (prebuilt wheels).

```sh
# Install the release wheel with uv (recommended)
uv tool install https://github.com/Jerlshin/claude-hub/releases/download/v1.1.0/claude_hub-1.1.0-py3-none-any.whl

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

# Real-time Cloudflare Free-tier coordination across MacBook <-> Windows <-> Linux
claude-hub sync init https://<your-worker>.workers.dev   # Bootstrap workspace on Machine 1
claude-hub sync invite                                   # Mint single-use invite code
claude-hub sync join https://<your-worker>.workers.dev --code chi_...   # Machine 2
claude-hub accounts identity                             # Inspect verified global account IDs
claude-hub stats --global --by machine                   # Unified multi-machine analytics
claude-hub sync doctor                                   # Deep connectivity & Free-tier check

# Optional encrypted folder/Git backup sync (offline-compatible)
claude-hub sync init ~/Sync/claude-hub --backend folder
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
- [Cloudflare Free-Tier Deployment & Operations](docs/cloud-deployment.md)
- [Workflows & Operations](docs/workflows.md)
- [Configuration & Scheduling](docs/configuration.md)
- [Migration & Rollback (v0.4 / v0.5 / v1.0 → v1.1)](docs/migration.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Security Policy](SECURITY.md)
- [v1.1.0 Engineering Plan & Acceptance Matrix](docs/V1_1_ENGINEERING_PLAN.md)
- [Architectural Decision Records](docs/adr/) · [Cloudflare Research Log](docs/research/2026-12-cloudflare-distributed-sync.md)
- [Changelog](CHANGELOG.md)
