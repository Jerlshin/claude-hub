# ADR-007: Cloudflare Workers + SQLite Durable Objects with WebSocket Hibernation

- **Status:** Accepted (v1.1.0)
- **Date:** 2026-12-29

## Context
Folder/Git encrypted sync (v1.0.0) provides durable offline analytics portability, but relies on manual push/pull and cannot provide low-latency real-time quota propagation or transactional cross-machine workload reservations.

## Decision
Add a lightweight, zero-cost Cloudflare Workers + SQLite-backed Durable Objects coordination plane (`cloud/`), while preserving local-first execution and keeping folder/Git encrypted sync as an optional backup/compatibility backend:

- **One logical Durable Object (`HubCoordinator`) per personal workspace** (`env.HUB_COORDINATOR.idFromName(workspaceId)`), using Cloudflare's built-in synchronous SQLite storage (`new_sqlite_classes`) available on the Workers Free plan.
- **One persistent `wss://` connection per machine** managed by a lightweight local Python `asyncio` sync daemon (`cloud_sync.py`), avoiding per-CLI or per-session WebSocket fan-out.
- **WebSocket Hibernation API** (`ctx.acceptWebSocket`, `serializeAttachment`, `setWebSocketAutoResponse` for `"ping"`/`"pong"`) so the Durable Object hibernates with zero compute duration cost between active events while staying instantly wakeable.
- **Urgency-tiered event propagation:**
  - *Immediate (<50 ms):* quota exhaustion, model unavailability, significant quota jump (`>=3pp` or status transition), transactional reservation events, account identity/linking changes, critical switches.
  - *Adaptive batches (15s / 25 events):* token analytics, cache metrics, request latencies, estimated costs, routine quota samples.
- **Local-first read model:** CLI commands and TUI refreshes read local SQLite exclusively—never polling Cloudflare.
- **Strict privacy boundary:** Inference traffic, Claude OAuth tokens, router secrets, prompts, responses, and project files stay strictly local. A dual-layer firewall (Python outbound + Worker/DO inbound) rejects any credential or secret pattern.
- **Device-specific revocable auth:** Bootstrap secret (`wrangler secret put HUB_BOOTSTRAP_SECRET`) initializes a workspace; new devices enroll via short-lived (15-min) single-use invite codes and receive revocable per-device bearer tokens stored solely as SHA-256 hashes in DO SQLite.
- **Free-tier resilience:** Daily compaction alarm rolls >90-day raw message rows into `analytics_daily_rollup` (keeping exact daily/weekly/monthly/yearly/all-time totals under <50 MB). Any free-tier quota limit degrades gracefully to local-first conservative scheduling without paid upgrades.
