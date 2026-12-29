# Research Record: Cloudflare Workers, SQLite Durable Objects & Multi-Device Sync (v1.1.0)

**Date:** 2026-12-29
**Scope:** Distributed real-time synchronization, global account identity, transactional scheduling coordination, and zero-cost Cloudflare Free-tier architecture for Claude Hub v1.1.0.

---

## 1. v1.0.0 Codebase Audit Findings (Verified)

Direct inspection of `v1.0.0` (`8d24dab`) confirmed every architectural limitation for multi-machine real-time coordination:

1. **Credential-fingerprint coupling breaks cross-machine quota sharing (`ledger.py`, `scheduler.py`, `usage.py`, `router.py`):**
   - `windows` used `PRIMARY KEY(account, name, generation)` where `generation = token_fingerprint(cdir)`.
   - `scheduler.py` queried `WHERE account=? AND generation=?` with the local setup-token fingerprint, silently ignoring quota observations synced from another machine using a different setup token for the same Claude account.
   - `usage.py` (`_record_from_cache_entry`) and `router.py` (`get_usage_snapshot`) similarly filtered out records whose `token_fp != local_fp`.
2. **Profile-name identity ambiguity (`config.py`, `machine_sync.py`):**
   - Local profile names (e.g. `stockstar` on macOS vs `stockstartai` on Windows, or two distinct `default` profiles on two machines) were used directly as global keys without verifying `organizationUuid` / `accountUuid` or supporting explicit user-confirmed profile linking.
3. **Real native identity inventory (verified read-only on this MacBook):**
   - Profiles authenticated interactively (`default`, `eduruby`, `tekaccel`, `teamfun`) populate `oauthAccount` in `.claude.json` with `accountUuid`, `organizationUuid`, `emailAddress`, `billingType`, `organizationType`, `organizationRateLimitTier`, `userRateLimitTier`, `seatTier`, and `hasExtraUsageEnabled`.
   - Setup-token-only profiles (e.g. `stockstar`, never interactively logged in via browser on that machine) have empty `oauthAccount: {}` in `.claude.json`.
   - Therefore, global identity MUST support BOTH automatic verified native identity (`org_uuid + account_uuid` cryptographic digest) AND explicit user-confirmed profile linking (`claude-hub accounts link`) with email-hash/name matching suggestions—while strictly refusing to auto-merge profiles with conflicting verified org hashes.
4. **Eventually-consistent leases & manual push/pull (`machine_sync.py`):**
   - Folder/Git sync requires explicit `sync now` / `push` / `pull`, cannot serialize concurrent workload reservations across two machines racing for the same remaining capacity, and relies on external folder-sync latency (seconds to minutes).

---

## 2. Official Cloudflare Free-Tier Limits & Hibernation Mechanics (Verified 2026-12-29)

Per official Cloudflare Workers & Durable Objects documentation:

| Dimension | Workers Free Plan Allowance | Reset / Scope | Claude Hub v1.1.0 Budget (5–10 PCs, 6 accounts) |
|---|---|---|---|
| Durable Object / Worker Requests | **100,000 / day** | 00:00 UTC | **~50–300 / day** (<0.3% of quota) |
| Incoming WebSocket Messages (Hibernation API) | **20:1 billing ratio** (20 incoming frames = 1 billable request → **2,000,000 frames/day**) | 00:00 UTC | **~1,000–3,000 frames/day** |
| Outgoing WebSocket Messages & Protocol Pings | **Free (0 requests)** | — | Free |
| `setWebSocketAutoResponse` Ping/Pong | **0 DO wakes, 0 duration** | — | Keep-alive every 55s costs **0** |
| Compute Duration | **13,000 GB-s / day** (**0 while hibernating**) | 00:00 UTC | **<5 GB-s / day** (<0.04% of quota) |
| SQLite Rows Read | **5,000,000 / day** | 00:00 UTC | **<50,000 / day** (<1% of quota) |
| SQLite Rows Written | **100,000 / day** | 00:00 UTC | **~2,000–5,000 / day** (<5% of quota) |
| SQLite Storage | **5 GB total** across account | Persistent | **<50 MB** over multi-year use with 90-day raw rollup compaction |

- **Storage backend:** SQLite-backed Durable Objects (`new_sqlite_classes` migration in `wrangler.jsonc`) are available on the Workers Free plan with zero credit card or paid tier required.
- **Transactional API:** `this.ctx.storage.transactionSync(() => ...)` executes multi-statement `this.ctx.storage.sql.exec(...)` atomically on the single-threaded Durable Object SQLite engine.
- **Hibernation API:** `this.ctx.acceptWebSocket(server, [machineId])`, `server.serializeAttachment(...)`, `this.ctx.getWebSockets()`, `webSocketMessage`, `webSocketClose`, `webSocketError`, and `this.ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair(...))` allow persistent WebSockets from all enrolled machines to stay open 24/7 while the Durable Object sleeps between bursts.
- **Quota exhaustion behavior:** Exceeding Free-tier daily caps temporarily rejects requests until 00:00 UTC—never silently bills the user. Claude Hub degrades seamlessly into local-first conservative scheduling until limits reset.

---

## 3. Python Asyncio WebSocket Client Evaluation

- Evaluated raw `asyncio` RFC 6455 implementation vs `websockets>=14.0`:
  - `websockets` is pure Python with **zero transitive dependencies**, supports Python 3.10–3.14 natively, provides modern `websockets.asyncio.client.connect(...)`, integrates cleanly with our `compat.create_ssl_context()` (macOS/Windows/Linux cert stores including Python 3.13+ `VERIFY_X509_STRICT` handling), and supports RFC 7692 `permessage-deflate` compression out of the box.
  - Lazy-imported inside `cloud_sync.py` so CLI cold-start (`claude-hub --version`) remains ~19 ms.
