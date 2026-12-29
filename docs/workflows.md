# Everyday Workflows

## 1. Launch an Unattended Live-Switching Session

```sh
# Auto-select the optimal account across your entire fleet and switch mid-session automatically
claude-hub run --model opus

# Restrict rotation to specific accounts and wait up to 4 hours if all are temporarily capped
claude-hub run -a work,backup --wait 14400 --model opus

# Preview the scheduler's exact scoring & explanation without launching
claude-hub run --model fable --dry-run --json
```

While Claude Code runs, the local `127.0.0.1` router tracks `5h`, `7d`, and model-scoped (`7d_oi` / Fable) quotas passively from response headers and switches accounts at request boundaries before exhaustion—keeping your terminal, conversation history, scratchpad, tasks, MCPs, and live background commands intact.

---

## 2. Live-Switch, Unpin, or Adjust a Running Session

```sh
claude-hub sessions                           # Inspect live FG/BG/routed (⚡) sessions & child shells
claude-hub switch latest --to backup          # Switch next turn to `backup` (zero restart)
claude-hub switch latest --unpin              # Return session to automatic scheduler selection
claude-hub switch latest --pool work,backup --threshold 94   # Update settings without switching account
```

You can also switch (`w`) or unpin (`u`) live sessions directly from Tab 3 (`Sessions`) inside `claude-hub tui`.

---

## 3. Model-Specific Workflows (Fable vs. Opus / Sonnet)

When running `--model claude-fable-5-2`:
- If the starting account's plan does not include Fable credits, the router detects the credit-gate 429 (`plan_ineligible`), caches that fact strictly for the `fable` family, and transparently fails over to a Fable-eligible account in your pool.
- The original account remains 100% eligible for Opus, Sonnet, and Haiku workloads.

---

## 4. Monitor Quotas, Analytics & Interactive TUI

```sh
claude-hub tui                                # Launch 6-tab live dashboard
claude-hub tui --tab analytics --range month  # Jump directly to monthly analytics
claude-hub usage --watch                      # Auto-refreshing fleet capacity & 5h/7d/Fable bars
claude-hub stats --range today --by model     # Today's tokens, cache hit %, latency & API-equiv cost
claude-hub stats --from 2026-12-01 --to 2026-12-29 --by project --json
claude-hub accounts --health                  # Audit token expiry, org isolation & contamination
```

### TUI Keyboard Reference

| Keys | Action |
|---|---|
| `1`–`6`, `Tab` / `Shift+Tab`, `←` / `→` | Switch tabs (`Overview`, `Accounts`, `Sessions`, `Analytics`, `Timeline`, `Sync & Health`) |
| `j` / `k`, `↑` / `↓`, `PgUp` / `PgDn` | Navigate rows or scroll detail inspector |
| `Enter` / `Esc` | Open / close full detail inspector |
| `/` | Live filter rows in the current tab (`Esc` clears) |
| `[` / `]` (Analytics) | Cycle date range (`today`, `yesterday`, `24h`, `week`, `prev-week`, `7d`, `month`, `year`, `all`) |
| `g` / `m` (Analytics) | Cycle grouping (`account`/`model`/`project`/`session`/`machine`) / metric (`tokens`/`cost`/`requests`) |
| `w` / `u` (Sessions) | Live-switch routed session to best account / unpin back to auto |
| `x` (Sync & Health) | Trigger immediate encrypted cross-machine sync (`sync now`) |
| `r`, `Space`, `+` / `-` | Refresh now / pause auto-refresh / adjust refresh interval (2s–60s) |
| `?` / `q` / `Ctrl-C` | Toggle help overlay / quit cleanly |

---

## 5. Encrypted Multi-Computer Synchronization (macOS / Windows / Linux)

Synchronize global quota observations, token/cost analytics, switches, model capabilities, and preferences across computers without ever syncing OAuth credentials or live PIDs:

```sh
# On Computer 1 (e.g. MacBook) using any synced folder (iCloud, OneDrive, Syncthing, Dropbox) or Git repo
claude-hub sync init ~/Sync/claude-hub --backend folder
claude-hub sync push

# On Computer 2 (e.g. Windows PC) pointing at the same synced folder
claude-hub sync join C:\Users\you\Sync\claude-hub --backend folder
claude-hub sync now

# Inspect peers, freshness & clock skew; create or restore encrypted backups
claude-hub sync status
claude-hub sync backup ~/claude-hub-backup.chbak
claude-hub sync restore ~/claude-hub-backup.chbak
```

Add `--transcripts` to `init` / `join` to also opt in to encrypted, conflict-safe transcript sync (divergent offline edits are preserved as `<session>.conflict-<peer>.jsonl`).

---

## 6. Direct (`--direct`) & Stopped-Session Handoffs

For sessions launched with `--direct` or already stopped:

```sh
claude-hub handoff <id> --to backup --fork          # Keep old window & live children running; fork cleanly
claude-hub handoff <id> --to backup --stop-source   # Save child command note, stop old process, exact resume
claude-hub adopt <id> --to backup                   # Resume in target account's background daemon
claude-hub stop <id>                                # Graceful stop (refuses if live child shells exist without --force)
```
