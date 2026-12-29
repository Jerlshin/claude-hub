# ADR-004: Local-First Encrypted Cross-Machine Synchronization

**Status:** Accepted (2026-12-29)

## Context
Users run Claude Hub across multiple devices (macOS, Windows, Linux) and need unified global analytics, quota freshness, account metadata, and cross-machine reservation visibility without enterprise servers, cloud-folder SQLite corruption, or credential leakage.

## Decision
Implement `machine_sync.py` using per-machine immutable append-only encrypted delta logs:
1. **Transport-agnostic per-peer layout:** Each machine writes exclusively to `peers/<machine_id>/ops-<seq>.enc` and `peers/<machine_id>/heartbeat.enc`. Backends include `folder` (Syncthing/iCloud/OneDrive/Dropbox/NAS), `git` (private repo), and `http` (LAN/Tailscale peer). Because no two machines write the same file, cloud folders never suffer file-conflict corruption.
2. **Authenticated encryption:** AES-256-GCM (`cryptography` library) with per-bundle random 96-bit nonce, scrypt-derived or 256-bit keyfile (`~/.claude-shared/local/sync.key`, `0600`, never synced), and bound AAD (`version|machine_id|seq|sha256`).
3. **Deterministic conflict resolution & clock-skew resilience:** Hybrid Logical Clocks (HLC) for LWW metadata/preferences; component-wise MAX join-semilattice on `sha256(message_id)` for token analytics (zero double-counting); set-union by `(machine_id, op_id)` for immutable events/switches; bounded future-skew clamping for quota observations; short-TTL machine-tagged leases for cross-machine concurrency awareness.
4. **Strict credential & local-state firewall:** Allowlist serialization plus regex secret scanner guarantees OAuth tokens, refresh tokens, API keys, router secrets, PIDs, sockets, and machine-local paths never enter sync payloads.
5. **Opt-in conversation sync:** Explicitly configured `--include-transcripts` encrypts and stages transcript/task/plan deltas with SHA-256 manifests and deterministic conflict copies on divergent edits.

## Consequences
- Works completely offline, recovers automatically on reconnect, requires zero hosted servers, and preserves strict security boundaries.
- Adds one minimal, universally prebuilt wheel dependency (`cryptography>=43.0`), lazy-imported only when sync commands run.
