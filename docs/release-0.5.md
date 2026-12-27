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
