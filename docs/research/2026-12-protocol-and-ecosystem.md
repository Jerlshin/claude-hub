# Research Record: Claude Code Protocols, Multi-Account Orchestration & Sync (2026-12)

This record documents technical findings gathered prior to the Claude Hub v1.0.0 architectural revamp. Every claim is classified by its evidentiary status:

- **[VERIFIED]**: Directly observed in repository code, git history, or local runtime metadata.
- **[DOCUMENTED]**: Stated in official Anthropic / Claude Code documentation (checked 2026-12-29).
- **[EXPERIMENTAL]**: Empirically tested against live `api.anthropic.com` using the unmodified local Claude Code 2.1.358 binary in isolated temporary homes with authorized credentials.
- **[ASSUMPTION]**: Inferred behavior not yet directly proven under all edge cases.
- **[LIMITATION]**: Demonstrable external constraint outside Claude Hub's control.

---

## 1. Regression Analysis: v0.4.0 vs. v0.5.0

- **[VERIFIED]** In `v0.4.0` (`d479d0c`), `claude-hub` provided working zero-restart live account switching via a local loopback HTTP/1.1 daemon (`127.0.0.1:17842`) with `0600` random hex route secret, keep-alive upstream pool, passive `anthropic-ratelimit-unified-*` header telemetry, proactive threshold switching with CAS (`expected_from`), reactive 429/401 failover, POSIX zero-downtime socket handover, and graceful stream draining.
- **[VERIFIED]** In `v0.5.0` (`f9d12b7`), valuable subsystems were added:
  - Private SQLite ledger (`ledger.py`, schema v1) with `windows`, `events`, `messages`, `offsets`, and `leases`.
  - Native Claude Code hook & statusline capture (`capture.py`), cumulative response-ID token deduplication.
  - Scoped quota admission (`admission.py`) with model-scoped window matching, concurrent launch leases, and `--wait`.
  - Router correctness fixes: rejecting unsafe POST replay on stale keep-alive connections, detecting truncated upstream bodies, nonblocking shared-listener handover accept, explicit child reaping, preserving manual route pins, and credential setup-token fingerprinting (`CLAUDE_HUB_SETUP_FP`).
  - Fast CLI cold-start entry point (`entry.py`, ~12 ms for `--version`) and comparative proxy benchmark (`scripts/bench.py`, ~0.35 ms median loopback proxy overhead).
- **[VERIFIED]** However, `v0.5.0` disabled core live orchestration in production:
  - `router.py` rejected any upstream host other than `127.0.0.1` (`403 Subscription proxy disabled`).
  - `launcher.py` and `claude-profile.sh` changed `CLAUDE_HUB_PROXY` default from `1` to `0` and gated routing on `CLAUDE_HUB_API_BASE` matching `http://127.0.0.1:<port>`.
  - `handoff.py` (`execute_pool`) stopped registering pooled slots with the router, downgrading `claude-pool` to launch-time-only static selection.
  - `usage.py` raised `ValueError` in `fetch_account_usage` and returned stale cache in `fetch_all_usage` unless `CLAUDE_HUB_API_BASE` was loopback.
  - `monitor.py` hardcoded only Claude 4.5–4.8 prices, omitting Claude 5.x models (`opus-5-6`, `sonnet-5-6`, `fable-5-2`, `haiku-5-5`) and 1-hour cache write rates.
  - No real authenticated verification was executed in `v0.5.0`.

---

## 2. Claude Code 2.1.358 Interface & Gateway Protocol

- **[DOCUMENTED]** Official Claude Code Gateway Protocol (`code.claude.com/docs/en/llm-gateway-protocol`):
  - `ANTHROPIC_BASE_URL` routes Anthropic Messages format calls (`/v1/messages?beta=true`, `/v1/messages/count_tokens`, startup `HEAD /api/hello`).
  - Gateways must forward `anthropic-version`, `anthropic-beta` (open list, never allowlisted), and request body fields verbatim to avoid breaking beta header/body pairs.
  - `system` array order must be preserved verbatim so Anthropic's positional attribution block stripping works without invalidating prompt caches.
  - Setting `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` causes Claude Code to send non-sensitive scheduling/attribution headers on every request to a custom base URL:
    - `x-claude-code-session-id`
    - `x-claude-code-agent-id`, `x-claude-code-parent-agent-id`, `x-claude-code-agent-type`
    - `x-claude-code-request-class` (`main`, `subagent`, `workflow`, `compaction`, `auxiliary`)
    - `x-claude-code-prompt-id`
    - `x-claude-code-compaction`, `x-claude-code-context-compacted`
    - `x-claude-code-prev-tool-durations`
  - SSE streams must be relayed immediately event-by-event, including `ping` keep-alive events, through `message_delta` and `message_stop`.
  - Response headers `content-type`, `retry-after`, `x-should-retry`, and `anthropic-ratelimit-unified-*` should be forwarded to Claude Code unchanged.
- **[VERIFIED]** Local Claude Code 2.1.358 transcripts (`projects/*/*.jsonl`) include:
  - `message.model` (e.g. `claude-opus-5-6`, plus local `<synthetic>` entries to exclude from pricing).
  - `message.usage.cache_creation`: explicit breakdown of `ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`.
  - `message.usage.output_tokens_details`: includes `thinking_tokens` when exposed by the model.
  - `thinkingDurationMs` at transcript entry level.
- **[DOCUMENTED]** Status line stdin JSON (`code.claude.com/docs/en/statusline`) includes `rate_limits` (`five_hour`, `seven_day`, `spend_limit`), `prompt_cache` (`warm`, `hit_ratio`, `ttl`, `expires_at`, `miss_causes`), `context_window`, `model`, `session_id`, `prompt_id`, and `cost`.
- **[DOCUMENTED]** Official API pricing (checked 2026-12-29, `platform.claude.com/docs/en/about-claude/pricing`):
  - `claude-fable-5-2` / `claude-mythos-5-2`: $8 in / $40 out / $10 (5m write) / $16 (1h write) / $0.20 read (0.025x).
  - `claude-fable-5-1` / `claude-mythos-5-1`: $10 in / $50 out / $12.50 (5m) / $20 (1h) / $0.25 read (0.025x).
  - `claude-fable-5` / `claude-mythos-5`: $10 in / $50 out / $12.50 (5m) / $20 (1h) / $1.00 read (0.1x).
  - `claude-opus-5-6` / `claude-opus-5-5`: $4 in / $20 out / $5 (5m) / $8 (1h) / $0.20 read (0.05x).
  - `claude-opus-5` / `4.8` / `4.7` / `4.6` / `4.5`: $5 in / $25 out / $6.25 (5m) / $10 (1h) / $0.50 read (0.1x).
  - `claude-sonnet-5-6` / `claude-sonnet-5-5`: $2 in / $10 out / $2.50 (5m) / $4 (1h) / $0.10 read (0.05x).
  - `claude-sonnet-5`: $2 in / $10 out / $2.50 (5m) / $4 (1h) / $0.20 read (0.1x).
  - `claude-sonnet-4-6` / `4-5` / `4`: $3 in / $15 out / $3.75 (5m) / $6 (1h) / $0.30 read (0.1x).
  - `claude-haiku-5-5`: $0.10 in / $0.50 out (<=100k prompts) or $0.50 / $2.50 (>100k), 5m 1.25x, 1h 2.0x, read 0.1x.
  - `claude-haiku-4-5`: $1 in / $5 out / $1.25 (5m) / $2 (1h) / $0.10 read (0.1x).

---

## 3. Experimental Protocol Findings (2026-12-29)

All experiments ran in isolated temporary directories with unmodified `/opt/homebrew/bin/claude` (2.1.358) and authorized local setup tokens (`sk-ant-oat01-...`).

### 3.1 Live Loopback Proxy & Gateway Hint Headers
- **[EXPERIMENTAL]** Routing unmodified Claude Code 2.1.358 through `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>` with `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` to `https://api.anthropic.com` succeeds with HTTP 200 across `claude-sonnet-5-6`, `claude-opus-5-6`, and (on eligible accounts) `claude-fable-5-2`.
- **[EXPERIMENTAL]** Requests include `x-claude-code-session-id`, `x-claude-code-prompt-id`, and `x-claude-code-request-class: main`.
- **[EXPERIMENTAL]** Raw non-Claude-Code HTTP calls to Claude 5.x models with a setup token returned `429 {"type": "rate_limit_error", "message": "Error"}` without unified headers, whereas `claude-haiku-4-5-20251001` returned HTTP 200 with full unified rate-limit headers (`5h`, `7d`, `usage-scopes`, `overage-status`) and 401 for revoked tokens. Thus passive observation from live Claude Code traffic is the zero-token primary telemetry source, and `claude-haiku-4-5-20251001` remains a valid minimal opt-in probe for setup tokens.

### 3.2 Live Mid-Process Cross-Account Switching & Thinking Continuity
- **[EXPERIMENTAL]** Inside a single live `claude -p --model opus --effort max` process performing a multi-step reasoning + Bash tool-call loop:
  - Request 0 routed to Account A (org 1) -> HTTP 200, generated adaptive `thinking` block with cryptographic `signature` + `tool_use`.
  - Claude Code executed the Bash tool locally inside the same process.
  - Request 1 (carrying Account A's `thinking` block + `signature` in `messages` history) was switched by the loopback router to Account B (distinct org UUID, org 2 != org 1) -> **HTTP 200 verbatim** with zero errors, returning the correct continuation answer (`527`) with exit code 0.
- **[DOCUMENTED]** Anthropic also documents `anthropic-beta: thinking-binding-controls-2026-08-01` with `thinking.block_binding.prefix_mismatch_behavior: "drop_block"` returning `input_transformations` if a model/organization enforces `organization_binding_mismatch` or prefix mismatch on historical thinking blocks.
- **[ASSUMPTION / DESIGN]** While Opus 5.6 across personal subscriptions succeeded verbatim, enterprise accounts or future models may enforce strict org-bound thinking signatures (`400 Invalid signature in thinking block`). Claude Hub therefore sends verbatim first, and if a switched request receives `400` citing a thinking signature mismatch, applies a transparent 2-step pre-response fallback (`thinking-binding-controls-2026-08-01` `drop_block`, then surgical stripping of foreign historical `thinking`/`redacted_thinking` blocks) and records the exact continuity mode (`verbatim`, `api_drop_block`, or `stripped_foreign_thinking`).
- **[LIMITATION]** Prompt caches are scoped per organization/account on Anthropic's side; switching accounts incurs a cold cache write on the first turn on the new account. Hidden provider-side internal reasoning state not carried in request messages is inaccessible to Claude Hub.

### 3.3 Fable 5.2 Model-Specific Eligibility & Scoped Quotas
- **[EXPERIMENTAL]** On an account whose plan does not include Fable 5.2 (Pro without usage credits):
  - `claude-haiku-4-5` returns `anthropic-ratelimit-unified-usage-scopes: {"others":{}}`.
  - `claude-fable-5-2` returns `HTTP 429` with `x-should-retry: false`, `anthropic-ratelimit-unified-credits-exhausted-included: false`, `anthropic-ratelimit-unified-credits-can-purchase: true`, `anthropic-ratelimit-unified-overage-disabled-reason: org_level_disabled`, and message `"Fable 5.2 requires usage credits. Switch to another model to continue."` (note: error bodies may be compressed with gzip, deflate, br, or zstd).
  - Crucially, the same account remains completely healthy for Sonnet 5.6 and Opus 5.6 (5% 5h / 40% 7d).
- **[EXPERIMENTAL]** On an account whose plan includes Fable 5.2:
  - Even `claude-haiku-4-5` exposes the secondary scope in `anthropic-ratelimit-unified-usage-scopes: {"others":{"<scope_id>":{"utilization":0.0,"resets_at":...,"at_limit":false}}}`.
  - `claude-fable-5-2` returns `HTTP 200` with dedicated `anthropic-ratelimit-unified-7d_oi-utilization`, `anthropic-ratelimit-unified-7d_oi-reset`, `anthropic-ratelimit-unified-7d_oi-status`, and `usage-scopes.claimed`.
- **[VERIFIED]** Revoked tokens return `HTTP 401` (`"OAuth access token has been revoked."`, `x-should-retry: false`) without unified headers.

---

## 4. Open-Source Ecosystem Patterns Reviewed

- **Maxpool** (`2solarmax/maxpool`): Rate-aware load balancing (`remaining_quota / time_to_reset`), session affinity headers, fast pre-header 429 failover, graceful drain, rolling cache-hit metrics, explicit account/ToS transparency.
- **Sub2API / CLIProxyAPI**: Session-sticky routing by session UUID, thinking-signature rectification fallback on cross-channel 400 errors, per-model/window cooldowns rather than global lockouts.
- **ccusage**: Cumulative message usage deduplication by assistant message/request ID to avoid overcounting streamed partial records.
- **Local-first SQLite Sync (`crdt-sync`, append-only op-log patterns)**: Immutable per-replica append-only encrypted segment files eliminate cloud-folder file-merge conflicts; HLC timestamps handle cross-machine clock skew; join-semilattice MAX merge for cumulative token counters guarantees idempotency and duplicate immunity.

---

## 5. Fundamental External Limitations (Documented Honestly)

1. **Provider terms & policy:** Users must only configure accounts they personally own and are authorized to use. Claude Hub never fabricates credentials, spoofs fingerprints, defeats access controls, or shares accounts across users.
2. **Interactive OAuth refresh:** Claude Code owns interactive browser OAuth token refresh for Keychain/`.credentials.json` logins; setup tokens (`sk-ant-oat01-...`) are long-lived (~1 year) and renewed via `claude-hub token <account>`.
3. **Cross-account prompt cache:** Switching accounts starts a cold prompt cache on the destination account; our scheduler accounts for this via session affinity and anti-oscillation hysteresis.
4. **Live process portability across machines:** OS processes, PIDs, terminals, and open child shells cannot be migrated between computers; cross-machine sync synchronizes analytics, quotas, account registry metadata, reservations, and (opt-in) conversation transcripts/tasks for explicit resumption.
5. **Provider-side hidden state:** Any server-side state not contained in the Messages API request/response is outside Claude Hub's visibility.
