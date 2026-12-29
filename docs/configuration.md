# Configuration & Scheduling

## Environment Variables

| Variable | Default | Effect |
|---|---|---|
| `CLAUDE_HUB_HOME` | `$HOME` / `%USERPROFILE%` | Override root home directory (useful for isolated testing) |
| `CLAUDE_HUB_BIN_DIR` | `~/.local/bin` | Destination for `claude-profile` and `claude-<acct>` wrappers |
| `CLAUDE_HUB_CLAUDE_BIN` | auto-detected | Explicit path to the native `claude` executable |
| `CLAUDE_HUB_PROXY` | `1` | `1` routes through the local `127.0.0.1` live router; `0` bypasses it (same as `--direct`) |
| `CLAUDE_HUB_ROUTER_PORT` | `17842` | Preferred loopback bind port (`0` selects an ephemeral port) |
| `CLAUDE_HUB_API_BASE` | `https://api.anthropic.com` | Override upstream API base (e.g. local mock server in tests) |
| `CLAUDE_AUTH_MODE` | `auto` | Prefer `oauth_token` file; set `keychain` or `login` to force native login |
| `CLAUDE_HUB_SKIP_PERMISSIONS` | `0` | `0` preserves Claude Code's native permission prompts; set `1` only for explicit trusted opt-in |
| `CLAUDE_HUB_NO_AUTO_SYNC` | unset | `1` skips automatic wrapper refresh after upgrades |
| `CLAUDE_HUB_NO_NOTIFY` | unset | `1` disables desktop failover notifications |
| `CLAUDE_HUB_NO_KEYCHAIN` | unset | `1` skips macOS Keychain lookups |
| `CLAUDE_HUB_ASCII` | unset | `1` renders CLI/TUI charts and widgets using pure 7-bit ASCII |
| `CLAUDE_HUB_BOOTSTRAP_SECRET` | unset | Non-interactive Cloudflare coordinator `HUB_BOOTSTRAP_SECRET` for `sync init https://...` |
| `CLAUDE_HUB_SYNC_PING_S` | `55` | Interval (seconds) for zero-wake WebSocket Hibernation JSON keep-alive pings |
| `CLAUDE_HUB_SYNC_BATCH_S` | `15` | Adaptive flush interval (seconds) for batched analytics outbox events |
| `NO_COLOR` | unset | Any non-empty value disables ANSI colors |

---

## Persistent Preferences (`claude-hub config` / `claude-router`)

Manage persistent settings safely (never persists temporary env overrides):

```sh
claude-hub config                             # Show current persistent config
claude-hub config set policy smart            # smart | headroom | priority | round_robin
claude-hub config set switch_threshold 96     # Base quota ceiling (50..99)
claude-hub config set dynamic_margin on       # Dynamic confidence/velocity margins (default: on)
claude-hub config set auto_failover on        # Proactive + reactive live switching
claude-hub config set notify important        # off | important | all
```

Equivalent `claude-router` shortcuts (`policy`, `threshold`, `dynamic-margin`, `failover`, `notify`, `circuits`) apply live to a running router daemon without restarting it.

---

## Intelligent Quota-Aware Scheduling (`scheduler.py`)

Every initial launch (`claude-hub run --dry-run --json`) and live router switching decision evaluates all candidate accounts with a deterministic, explainable scoring model:

1. **Hard Eligibility Filters**:
   - **Credential health**: Excludes revoked, expired, missing, or invalid tokens (per token fingerprint generation).
   - **Model-specific capabilities**: Independently evaluates `opus`, `sonnet`, `haiku`, `fable`, `mythos`, and future model families. An account marked `plan_ineligible` or `quota_exhausted` for `fable` is excluded ONLY for `fable` requests and stays eligible for `opus`/`sonnet`/`haiku`.
   - **Applicable quota windows**: Checks `five_hour` (unless `"five_hour_applicable": false` in `accounts.json`), `seven_day`, shared spend limits, and model-scoped windows such as `seven_day_fable` (`7d_oi`). Exhausted windows block until their reset timestamp passes.
   - **Circuit breakers**: Accounts whose circuit breaker is `OPEN` (repeated 5xx/network/auth errors) are skipped until backoff cooldown elapses (`HALF_OPEN`).
2. **Dynamic Safety Margins (`dynamic_margin: on`)**:
   - Instead of relying solely on a static 96% cutoff, the scheduler adjusts effective ceiling using:
     - **Observation confidence decay**: Fresh (`<=15m`) observations keep tight margins; aging (`15m..4h`) and stale (`>4h`) observations widen the safety buffer up to `+5pp`.
     - **Concurrency reservation**: `+2.5pp` per active concurrent session/lease on the same account (capped at `15pp`).
     - **Burn velocity reserve**: Projects 3 minutes of EWMA burn (`burn_rate_per_h`) + recent positive jump (`delta`) + estimated workload cost.
     - **Active-session expiry squeeze**: For an already-active session on a high-confidence, low-burn account resetting within 4 hours, the ceiling safely tightens up to `98.5%` so expiring capacity is used rather than stranded. Cold new launches never exceed `base_threshold`.
3. **Scheduling Policies**:
   - **`smart` (default)**: Prioritizes **earliest-expiring usable weekly capacity** (draining accounts whose weekly reset is soonest before accounts resetting days later), adds a modest bonus to finish an active `5h` window, awards session cache-warmth affinity + anti-oscillation hysteresis (`+6` to `+12` points), penalizes concurrent load (`-10/session`), and breaks ties by configured `priority`.
   - **`headroom`**: Maximizes raw remaining usable headroom across applicable windows.
   - **`priority`**: Strictly honors configured `claude-hub priority <account> <n>` order among eligible accounts.
   - **`round_robin`**: Distributes selections evenly across eligible accounts.
4. **Bounded Wait (`--wait SECONDS`)**:
   - When all accounts are temporarily exhausted, `claude-hub run --wait 7200` computes the earliest credible reset timestamp (`ready_at`) and sleeps with exponential polling (1s → 60s, Ctrl-C cancellable) until capacity opens.

---

## Account Aliases & Per-Account Registry Options

```sh
claude-hub alias main default
claude-hub alias                              # List aliases
claude-hub alias --remove main
claude-hub priority work 1                    # Lower number = higher tie-breaker priority
```

Optional per-account field in `~/.claude-shared/accounts.json`:
- `"five_hour_applicable": false` — marks plans without a 5-hour rolling window so missing 5h readings are treated as not applicable rather than unknown.
