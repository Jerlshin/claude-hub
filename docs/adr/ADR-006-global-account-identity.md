# ADR-006: Separation of Global Account Identity, Local Profile, and Credential Generation

- **Status:** Accepted (v1.1.0)
- **Date:** 2026-12-29

## Context
In v1.0.0, quota windows were keyed by `(local_profile_name, window_name, local_token_fingerprint)`. When a user generated separate 1-year setup tokens on their MacBook and Windows workstation for the same Claude subscription—or used slightly different profile names (`stockstar` vs `stockstartai`)—remote quota observations were ignored or misattributed, and a local 401 revocation could conflate local credential health with global account availability.

## Decision
Strictly separate six orthogonal entities:

1. **`global_account_id`** — Canonical, stable, pseudonymous workspace identifier:
   - `acct_v1_<sha256("claude-hub:v1:acct:" + org_uuid + ":" + account_uuid)[:16]>` when verified native `oauthAccount` metadata exists in `.claude.json` (`verification_level = "verified"`).
   - `acct_link_<16-hex>` (or linked to an existing `acct_v1_*` / `acct_link_*` ID) when explicitly confirmed by the user via `claude-hub accounts link <local_profile> <target>` (`verification_level = "confirmed"`).
   - `acct_local_<sha256("claude-hub:v1:local:" + machine_id + ":" + profile)[:16]>` for unverified setup-token-only profiles not yet linked (`verification_level = "unverified"`).
2. **`local_profile`** — Machine-local profile name (`default`, `tekaccel`, `stockstar`, `stockstartai`). Used only as a local display label and initial linking hint.
3. **`machine_id`** — Stable random per-machine identifier (`0600`, local).
4. **`credential_generation`** — Local `token_fingerprint(cdir)` or `"login"`. Used **exclusively** for local credential health, revocation tracking, and local cache invalidation—never as the primary key of global quota windows.
5. **`quota_scope_id`** — Provider quota scope (`org_v1_<sha256(org_uuid)[:16]>` or provider-supplied `usage-scopes` ID such as Fable's `7d_oi` scope).
6. **`machine_auth_status`** — Per-`(machine_id, local_profile)` credential health (`healthy`, `revoked`, `expired`, `missing`). A local revocation blocks only the affected machine's profile while leaving the `global_account_id` fully schedulable on other machines with healthy credentials.

## Safety Invariants
- Two profiles with different verified `org_hash` values are **never** merged even if they share the same local profile name (e.g. `default`).
- Rotating a setup token on one machine updates `credential_generation` locally without changing `global_account_id` or losing historical analytics/quota continuity.
- Raw `organizationUuid`, `accountUuid`, `emailAddress`, and OAuth tokens are never uploaded to Cloudflare; only domain-separated SHA-256 digests (`org_hash`, `account_hash`, `email_hash`) cross the wire.
