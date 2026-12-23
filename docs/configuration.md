# Configuration

All settings are optional; claude-hub works out of the box.

## Environment variables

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

## Launch flags

These work with any `claude-<account>` wrapper and with `claude-hub launch`.

| Flag | Effect |
|---|---|
| `--safe-permissions` | Don't add `--dangerously-skip-permissions`. It is added to sessions by default, never to management commands or when you pass your own permission flags. |
| `--login` / `--keychain` | Use Claude Code's stored interactive login instead of the 1-year token |
| `--direct` / `--no-proxy` | Bypass the router for this run |

## Router settings

```bash
claude-router policy smart       # smart | headroom | priority
claude-router threshold 96       # 50–99
claude-router failover on        # proactive + 429/401 failover
claude-router notify important   # desktop alerts: off | important | all | test
```

### Scheduling policies

| Policy | Picks the account… |
|---|---|
| `smart` *(default)* | whose unused weekly quota expires soonest, finishing active 5h windows first, with an anti-thrash runway guard |
| `headroom` | with the lowest peak 5h/7d utilization |
| `priority` | with the best `claude-hub priority` rank that is still under the threshold |

Only real quota rejections (the 5h/7d window or the overall unified limit reports `rejected`) mark an
account as limited and trigger failover. A `429` without a quota rejection (burst throttling, or a
request no plan can serve) is retried on one other account at most and never blocks the account.

## Upgrading the router

The router is a long-running daemon, so it keeps running the code it started with. After upgrading
claude-hub, `claude-router status` shows a warning, and:

```bash
claude-router restart          # or: claude-router upgrade (only restarts if outdated)
```

On macOS and Linux the running router starts its successor on the **same listening socket**, waits
until it serves, and then finishes its in-flight responses before exiting: no connection is refused
and no stream is cut. Routes, pins and settings carry over. Routers older than 0.4.0 cannot hand
over, so the first restart after upgrading from them should happen when no session is mid-response.
`claude-router stop` likewise lets in-flight responses finish (`--drain SECONDS`, default 30; `--force`
to skip).
