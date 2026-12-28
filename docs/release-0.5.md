# 0.5 release plan and evidence

Started from main caf6f31 (only untracked uv.lock, left in the editable checkout).
Latest GitHub release v0.4.0 d479d0c, both published distributions passed SHA256.
Separate personal worktree, no local agent override or .repowise. Follow AREI,
CONTRIBUTING (stdlib, launcher parity, compat, isolation), PR CI and tag workflow.
Isolated macOS Python 3.13 baseline with mock upstream passed 223, skipped 1.

| Candidate and user benefit | Evidence at baseline | Decision and acceptance |
|---|---|---|
| Native launch with explicit permissions | Both launchers injected bypass, setup token and proxy by default. Login renewal belongs to Claude. | Ship native defaults. Test both launchers, expiry, opt-in bypass, inherited auth and mock routing. |
| Safe overnight admission | Expiry scoring and reset tests pass. Pool throws away old readings and launches even when everyone failed. No scoped headroom or reservation. | Ship scoped selection, short concurrent launch reservations and bounded pre-launch wait. Six accounts, stale/zero/absent, reset, model, busy, pin and all-out tests. |
| Durable overnight observations | Status line reads native quota without saving it. Router passively saves unified headers, no durable request outcomes. | Ship native capture, private bounded SQLite, CLI, JSON, keyboard monitor. Verify attribution, missing fields, cumulative dedup, periods and narrow PTY. |
| Safe recovery | Live SSE and targeted routing tested locally. Reused connections could replay accepted POSTs. Missing target falls back. Failed attach returns success. | Fix false success and replay, exercise truncation, restart, child and file continuity. No transparent subscription failover or automatic replay of stopped work. |
| Durable files | Prefix append, divergent siblings, backup and late-write tests pass. | Retain local sync. Defer machine transfer until stable identity, conflict and interrupted-import tests across two homes. |
| Speed | No comparative measurements. | Measure installed wheels, direct vs loopback, six clients, cold start, memory. Keep Python unless a measured bottleneck merits a prototype. |

## Trace and sources

* The pool plan calls the scheduler then account_command. POSIX exec and portable launch set profile, task ID on resume and real shared tmp. In 0.4 a slot URL led to resolve_route, credential substitution, read1/flush, cache/history and route persistence. A pin is intent for a future request. It cannot verify the serving identity. Fork, attach and native refresh depend on Claude. See [paths](architecture.md) and tests/test_{router,router_lifecycle,handoff,sync}.py.
* [Authentication](https://code.claude.com/docs/en/authentication) and [CLI](https://code.claude.com/docs/en/cli-reference) describe one-year setup tokens for Claude Code and native login. [Credential policy](https://code.claude.com/docs/en/legal-and-compliance) restricts OAuth intermediation. No supported personal subscription substitution path established. Keep existing local setup files for native children, leave interactive refresh to Claude, restrict substitution tests to loopback fixtures. No unattended credential harvesting or raw subscription probes.
* [Status line](https://code.claude.com/docs/en/statusline) supplies independently optional percentages and epoch resets. [Fable limits](https://support.claude.com/en/articles/17506494-claude-fable-5-2-launch-offers) vary by plan and offer. Do not infer a universal cap or assume a missing window means zero. Model-specific fields are conditional inputs, not promised native fields.
* [Sessions](https://code.claude.com/docs/en/how-claude-code-works) distinguishes append and fork. [Gateway protocol](https://code.claude.com/docs/en/llm-gateway-protocol) describes rejected signatures and native omission of thinking. Never rewrite thinking or guarantee cross-account cache or reasoning continuity.
* [Rate limits](https://platform.claude.com/docs/en/api/rate-limits) describes transient 429 and retry-after. [Streaming](https://platform.claude.com/docs/en/build-with-claude/streaming) and [pricing](https://platform.claude.com/docs/en/about-claude/pricing) inform cumulative usage and standard-price estimates. No inference after ambiguous acceptance.
* [Maxpool](https://github.com/2solarmax/maxpool) ranks remaining capacity per time. Protect short runway first. [claude-swap](https://github.com/realiti4/claude-swap) reports cached login and revocation risks. Avoid global swaps and logout. [CC-Router](https://github.com/Foul-plastique636/CC-Router) rotates per request. Prefer a stable native session. [ccusage #901](https://github.com/ccusage/ccusage/issues/901) reports partial first records. Merge cumulative counts by response identity.

## Candidate results, 2026-12-28

Local Python 3.13 on Apple silicon, isolated temporary homes, 237 passed and one skipped. See the [PR checks](https://github.com/Jerlshin/claude-hub/pull/3/checks) for each OS and Python combination.

| Area | Observed | Boundary |
|---|---|---|
| Credentials | Both launchers bind the setup credential at launch. Late rejection and status events leave its replacement eligible. A native login failure stays separate and recovers after observed success. The status line distinguishes reset from measured zero. | Native refresh, revocation notices and the identity behind an interactive login depend on Claude Code. |
| Selection | Six synthetic profiles, fixed-clock weekly and Fable resets, missing short window, zero, stale, expired, a busy expiring account and simultaneous admissions. A simulated wait admitted only after reset. | The 96% ceiling includes reserves. A previous profile can win close decisions. No guarantee about the next request size. |
| Files and children | Real harmless child survived an executed mock-client fork. Original PID, transcript, task and scratch file bytes stayed intact. The child received no migration commands. New client had the expected cwd, task ID, tmp root and requested fork flags. Conflict, late append and backup tests pass. | Native fork creation, custom task lists and actual daemon adoption depend on Claude Code. |
| Loopback | Same slot, session UUID and process with successful SSE bodies from two synthetic accounts. The second UUID stayed on the original account. A dropped reused POST reached upstream once, a broken chunked response delivered four bytes, 529 and transient 429 stopped. | No production subscription routing. No automatic retry after uncertain acceptance. Native client retries are outside hub control. |
| Restart | During a slow eight-chunk mock stream a new PID took over the same port with a retained pin. Earlier macOS runs exposed a draining-process timeout. Made shared accepts nonblocking, stopped accepting before acknowledging, and reaped children explicitly. | POSIX listener handover only. Windows rebinds. Never upgrade the 0.4 subscription proxy under an active session. |
| Installed entry points | Clean wheel and upgrade from verified 0.4.0 wheel. Preserved old usage readings, refreshed wrappers, detected stale mock daemon and changed PID/version on same port. Six concurrent pool launches excluded the Fable-limited profile. PTY checked 96 and 36 columns, tabs, filtering, detail, refresh and exit. | No real account, Keychain, API or user daemon used. Check actual login renewal, hook availability, native model labels and a real supervised resume on each client. |
| Ledger | Native [hook events](https://code.claude.com/docs/en/hooks) and simulated status payloads recorded completion/failure, cumulative token maxima, zero cache writes and real coverage across all four reporting intervals. Prompt/body sentinel absent from DB. | Only observed turns are counted. No retrospective transcript import or cross-machine data transfer. |

### Reproducing the performance comparison

Run `python scripts/bench.py` using each wheel's installed Python in separate environments. The harness creates temporary profiles, a deterministic HTTP/1.1 SSE server, two events separated by a requested 10 ms sleep, and a loopback router with failover disabled. Twelve fresh CLI processes per command. Idle resident memory sampled after startup. Each workload uses six warmups then 120 new client connections with identical bodies, timing from request start to first body byte and complete response. Router connections can be reused upstream. One local run, no TLS or internet. Scheduler noise can dominate sub-millisecond differences.

| Wheel | Version / pool dry-run JSON / status JSON, median ms | Idle router KiB |
|---|---|---|
| 0.4.0 | 97.40 / 139.74 / 218.77 | 36,992 |
| 0.5.0 | 12.10 / 123.35 / 168.36 | 37,184 |

| Wheel | Clients | First byte direct / proxy ms | Total direct / proxy ms | Proxy p95 first / total ms |
|---|---:|---|---|---|
| 0.4.0 | 1 | 0.52 / 0.88 | 12.53 / 13.15 | 1.71 / 13.91 |
| 0.4.0 | 6 | 0.56 / 0.91 | 12.91 / 13.08 | 2.09 / 14.46 |
| 0.5.0 | 1 | 0.51 / 0.86 | 12.94 / 13.15 | 1.84 / 13.89 |
| 0.5.0 | 6 | 0.50 / 0.84 | 12.90 / 13.03 | 1.97 / 13.99 |

The installed native overview also measured 118.5 ms median over five fresh processes in the clean six-profile fixture. Version checks now avoid loading the application, and idle session discovery skips a process-table scan. There is no material proxy bottleneck here to justify a second runtime. Keep Python. Native upstream latency and overnight completion rates were not measured.
