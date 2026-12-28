# Native profile settings

| Variable | Default | Effect |
|---|---|---|
| CLAUDE_HUB_HOME | home | Profile root |
| CLAUDE_HUB_BIN_DIR | ~/.local/bin | Wrapper destination |
| CLAUDE_HUB_CLAUDE_BIN | detected | Native Claude Code binary |
| CLAUDE_AUTH_MODE | auto | Prefer private setup file. Use keychain for native login on all platforms. |
| CLAUDE_HUB_SKIP_PERMISSIONS | 0 | Explicit 1 opts into bypass. See [migration](migration.md). |
| CLAUDE_HUB_PROXY | 0 | Loopback test fixtures only. Leave off for subscriptions. |
| CLAUDE_HUB_API_BASE | unset | Reserved for synthetic local HTTP servers |
| CLAUDE_HUB_NO_AUTO_SYNC | unset | 1 suppresses wrapper refresh |
| NO_COLOR | unset | Disable colors. The interactive monitor uses cursor control. |

## Choosing a profile

`claude-hub pool --dry-run --json -- --model opus` shows the candidate windows, age, scope, reasons and ranking. `-a work,backup` restricts the list. `launch work` is a manual selection. The native process stays on its profile. For resume the last observed model is a hint when no model was supplied. Specify the model to avoid ambiguity.

* An account must have credential evidence. Setup tokens past the end of their estimated expiry date, revoked credentials, known missing grants and failed recent probes can exclude it. A stored refresh grant permits a native renewal attempt. This does not verify that the grant is still valid.
* Check all applicable account, shared spend and matching model windows. Never assume a Fable cap from the account plan. Native status line percentages are optional. An extension such as `seven_day_fable` is considered only when supplied, and only for that model family. A shared spend limit applies across models on the reporting profile. The hub cannot infer common organizations between profiles.
* Fresh means observed within 15 minutes. Unknown, unavailable, stale, reset and measured zero stay distinct. For an account known to have no five-hour window, set `"five_hour_applicable": false` on its entry in `~/.claude-shared/accounts.json`. This applies when the measurement is missing. A known exhaustion stays blocked until reset or a replacement reading. Without a reset, check native usage and refresh the observation.
* 96% is the default **launch ceiling**. Reject if any applicable observed percentage plus reserve meets or exceeds it. Reserve three percentage points per pending turn or recent launch and the largest recent positive window change, capped at ten points for that change. Starts count for up to one hour without a terminal hook. Each actual launch reserves 30 seconds under the SQLite write lock. These estimates can overlap conservatively. No request can guarantee a precise landing.
* Fresh complete readings rank first, then partial readings, then uncertain profiles. Smart ranking adds weekly reset urgency to remaining headroom. The bonus is 360 divided by hours remaining (one hour minimum), tapered below 15 points of runway. Each busy slot costs another ten points. A previous profile earns six points on resume. Priority breaks ties. `--policy headroom` omits those bonuses. `--policy priority` uses configured order within the same evidence tier.
* Use `--threshold 99` for short work near expiry if you accept a greater chance of stopping. The ceiling range is 50–99. Persist defaults with `claude-hub router threshold 96` and `claude-hub router policy smart`. No quota is spent to fill a window.
* `--wait 28800` permits up to eight hours before launch. Default zero, maximum one day. When every choice is blocked, the earliest credible opening is the minimum across profiles of the latest applicable blocking reset or retry deadline. Unknown deadlines are excluded. Waits start at one second, double to at most a minute, and re-evaluate before launching. Ctrl-C cancels. No known opening within the budget means failure. Only a requested initial probe can spend quota.
