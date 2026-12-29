# ADR-001: Production Live Loopback Routing & Request-Boundary Switching

**Status:** Accepted (2026-12-29)

## Context
`v0.5.0` disabled production live routing by restricting `router.py` and launchers to `127.0.0.1` mock upstreams only, turning `claude-pool` into a launch-time static selector. This undermined the foundational purpose of Claude Hub: uninterrupted multi-account execution during long-running Claude Code sessions without restarting processes or killing background shells/monitors.

## Decision
Restore and harden production live routing via the local loopback daemon (`127.0.0.1:<port>/r/<0600-secret>/<initial_account>/<slot_id>`):
1. Both launchers (`claude-profile.sh` and `launcher.py`) enable loopback routing by default (`CLAUDE_HUB_PROXY=1`) targeting `https://api.anthropic.com` (opt-out via `--direct` or `CLAUDE_HUB_PROXY=0`), and export `CLAUDE_CODE_GATEWAY_HINT_HEADERS=1`.
2. External custom `ANTHROPIC_BASE_URL` gateways are respected untouched, and setup-token injection still refuses external gateways to prevent credential leaks.
3. Account switches occur atomically at request boundaries inside the long-lived Claude Code process, preserving PID, terminal, conversation history, scratchpad, task list, MCP connections, and live child shells/monitors.
4. Preserve all `v0.5.0` safety fixes: never replay ambiguous POSTs after socket drop on reused connections, detect truncated streams, preserve manual pins (with explicit unpin), enforce nonblocking handover accept, and keep native Claude Code permissions by default (with `--skip-permissions` opt-in or explicit user config).
5. Support verified cross-account thinking continuity: forward verbatim first (verified HTTP 200 on Opus 5.6 across distinct personal orgs), and on `400` thinking-signature mismatch apply a safe pre-response 2-step fallback (`thinking-binding-controls-2026-08-01` `drop_block`, then surgical stripping of foreign historical thinking blocks) while recording continuity mode transparently.

## Consequences
- Zero-restart live switching works out of the box for both `claude-hub run`/`pool` and direct `claude-<acct>` wrappers.
- Overhead remains <1 ms median per request (~0.35 ms measured in Python).
- Users retain `--direct` for pure native unproxied execution whenever desired.
