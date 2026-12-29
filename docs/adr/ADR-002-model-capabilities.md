# ADR-002: Model-Specific Capability & Scoped Quota Layer

**Status:** Accepted (2026-12-29)

## Context
Experimental verification confirmed that different Claude models have distinct plan eligibility and quota buckets. On a non-Fable plan, `claude-fable-5-2` returns `HTTP 429` (`x-should-retry: false`, `credits-exhausted-included: false`, `credits-can-purchase: true`) while `claude-opus-5-6` and `claude-sonnet-5-6` remain healthy (5% 5h / 40% 7d). On a Fable-eligible plan, responses carry `anthropic-ratelimit-unified-7d_oi-*` and `anthropic-ratelimit-unified-usage-scopes` JSON headers.

## Decision
Introduce a dedicated `models.py` capability & pricing module integrated with SQLite `model_capabilities` and `windows`:
1. Classify models into families (`fable`, `mythos`, `opus`, `sonnet`, `haiku`, and dynamic unknown families for future releases) without hardcoding a closed allowlist.
2. Parse all `anthropic-ratelimit-unified-<window>-{utilization,reset,status}` headers dynamically plus `anthropic-ratelimit-unified-usage-scopes`.
3. Isolate model-specific rejections (`credits-can-purchase` / `plan_ineligible` / `model_not_found` / `7d_oi` exhaustion) to `(account, model_family)` so an account ineligible for Fable stays fully eligible for Opus/Sonnet/Haiku, while Fable sessions automatically fail over to Fable-eligible accounts.
4. Maintain a versioned pricing table covering Claude 4.x and 5.x models with separate 5-minute (1.25x) and 1-hour (2.0x) cache write rates and per-model cache hit multipliers (0.025x / 0.05x / 0.1x).

## Consequences
- No single model's plan restrictions can disable routing globally or poison unrelated models.
- Future models automatically inherit safe generic tracking and header parsing.
