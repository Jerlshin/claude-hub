# Cloudflare Free-Tier Deployment & Operations Guide (v1.1.0)

`claude-hub v1.1.0` includes an optional, zero-cost Cloudflare Workers + SQLite-backed Durable Objects coordinator (`cloud/`) for real-time cross-machine synchronization and transactional workload reservations across your personal macOS, Windows, and Linux computers.

> **Cost:** **$0/month** on the [Cloudflare Workers Free plan](https://developers.cloudflare.com/durable-objects/platform/pricing/). No paid Workers plan, no KV/R2/D1 paid tiers, no Redis, and no VMs are required or provisioned.

---

## What Runs in Cloudflare (and What Never Leaves Your Computer)

| Stored in Cloudflare DO SQLite | Strictly Local Only (NEVER Uploaded) |
|---|---|
| Pseudonymous `global_account_id` (`acct_v1_*` / `acct_link_*`), SHA-256 `org_hash` / `email_hash` | Claude OAuth access tokens, setup tokens (`sk-ant-oat*`), refresh tokens (`sk-ant-ort*`), API keys |
| Reconciled quota windows (`5h`, `7d`, `7d_oi`, reset timestamps, burn rate) | Raw prompts, raw assistant responses, conversation transcripts, source code, project files |
| Model capabilities (`opus`, `sonnet`, `haiku`, `fable` eligibility) | Local router secrets (`/r/<secret>/...`), OS PIDs, environment variables |
| Active transactional workload reservations (`fencing_token`, TTL, machine ID) | Absolute filesystem paths (POSIX/Windows home dirs) — reduced to `repo#<6-hex>` |
| Deduplicated token counts, cache hit counts, latency stats & 90d daily rollups | Claude inference traffic (remains direct/local to `api.anthropic.com`) |
| Enrolled device metadata (`device_id`, `machine_id`, SHA-256 hash of revocable device token) | Raw device bearer tokens (stored only as SHA-256 hashes server-side) |

Both the outbound Python outbox (`assert_cloud_payload_clean`) and the inbound Cloudflare Worker (`assertPayloadClean`) enforce this privacy boundary recursively.

---

## Prerequisites

- A free [Cloudflare](https://dash.cloudflare.com/) account (no credit card required for Workers Free + SQLite Durable Objects).
- Node.js 20+ (`node --version`) and `npm`.
- `claude-hub >= 1.1.0` installed on each computer.

---

## 1. Deploy the Coordinator to Cloudflare Free Tier

```sh
cd cloud
npm ci

# Verify TypeScript types, Vitest unit tests, and Worker bundle (~17 KiB gzipped)
npm run typecheck
npm test
npx wrangler deploy --dry-run

# Authenticate with your Cloudflare account (opens browser OAuth)
npx wrangler login

# Deploy the Worker + SQLite-backed HubCoordinator Durable Object
npx wrangler deploy

# Generate a strong workspace bootstrap secret and store it as an encrypted Worker secret
# (Never commit this secret to Git or shell history)
openssl rand -hex 32 | npx wrangler secret put HUB_BOOTSTRAP_SECRET
```

Note the deployed `https://claude-hub-coordinator.<your-subdomain>.workers.dev` URL printed by `wrangler deploy`.

Verify health:

```sh
curl -fsS https://claude-hub-coordinator.<your-subdomain>.workers.dev/health
# {"ok":true,"service":"claude-hub-coordinator","version":"1.1.0"}
```

---

## 2. Enroll Your First Computer (e.g. MacBook)

```sh
# Enter your HUB_BOOTSTRAP_SECRET securely at the hidden prompt (or via --bootstrap-secret-stdin)
claude-hub sync init https://claude-hub-coordinator.<your-subdomain>.workers.dev

# Verify connection, daemon, free-tier usage, and account identities
claude-hub sync doctor
claude-hub accounts identity
```

This stores a revocable, device-specific bearer token (`chd_*`) in `~/.claude-shared/local/cloud-sync.json` (`0600`) and automatically starts the lightweight local `asyncio` WebSocket sync daemon.

---

## 3. Enroll Additional Computers (Windows, Linux, Additional Macs)

1. **On your first (already enrolled) computer**, mint a single-use 15-minute invite code:
   ```sh
   claude-hub sync invite
   ```
   Output prints an exact copy-pasteable command (`claude-hub sync join https://... --code chi_...`).

2. **On your second computer** (e.g., Windows PowerShell or Linux terminal):
   ```sh
   claude-hub sync join https://claude-hub-coordinator.<your-subdomain>.workers.dev --code chi_<paste>
   ```

3. **Authenticate your Claude accounts locally** on the new computer (`claude-hub token <name>` or `claude-<name> auth login`), then check identity linking:
   ```sh
   claude-hub accounts identity
   ```
   - Profiles with native `.claude.json` `oauthAccount` metadata unify **automatically** across computers—even if each computer uses a different setup token or different local profile name.
   - Setup-token-only profiles (no `.claude.json` `oauthAccount`) stay safely isolated (`acct_local_*`) until you confirm the link explicitly:
     ```sh
     claude-hub accounts link <local_profile> <global_slug_or_id>
     ```
   - Profiles with the same name belonging to **different verified organizations** are never auto-merged and are flagged cleanly in `accounts identity` and `doctor`.

During normal daily use, **no manual `sync now`, `push`, or `pull` commands are needed**—the local daemon starts automatically alongside `claude-hub run` and maintains one persistent hibernation-friendly WebSocket connection per computer.

---

## 4. Monitoring, Device Revocation & Free-Tier Resource Usage

```sh
claude-hub sync status              # Connection state, RTT, outbox queue, devices & Free-tier usage
claude-hub sync devices             # List enrolled devices (online / offline / revoked)
claude-hub sync revoke <device_id>  # Immediately revoke a lost/old computer & close its WebSocket
claude-hub sync doctor              # Deep connectivity, auth, Free-tier quota & identity diagnostics
claude-hub sync daemon status       # Inspect or restart the local background sync daemon
claude-hub stats --global           # Unified global analytics across all enrolled computers
claude-hub stats --by machine       # Per-machine breakdown
claude-hub stats --local            # Restrict to this machine only
```

### Cloudflare Free Plan Headroom (2–10 Personal Computers)

| Resource | Workers Free Limit | Typical Personal Usage (6 accounts, 2–5 machines) |
|---|---|---|
| Requests / day | 100,000 (WS Hibernation incoming billed 20:1; outgoing & pings = 0) | ~200–1,000 billable reqs/day (<1%) |
| Duration / day | 13,000 GB-s (0 while hibernating) | <5 GB-s/day (<0.05%) |
| SQLite rows read / day | 5,000,000 | ~10,000–50,000 (<1%) |
| SQLite rows written / day | 100,000 | ~500–3,000 (<3%) |
| SQLite storage | 5 GB | <10 MB across years (90d raw compaction into daily rollups) |

If Cloudflare is ever unreachable or temporarily throttled, `claude-hub` degrades gracefully to **local-first mode**: sessions keep running uninterrupted, events queue durably in local SQLite (`sync_outbox`), the scheduler adds a conservative `+5pp` safety buffer (`cloud_stale`), and everything reconciles automatically on reconnection.

---

## 5. Upgrades, Backups & Teardown

### Upgrade the Coordinator

```sh
git pull
cd cloud
npm ci && npm run typecheck && npm test
npx wrangler deploy
```

SQLite migrations inside `HubCoordinator` run idempotently on wake via `blockConcurrencyWhile`. Connected local daemons reconnect automatically with jittered backoff and resume from their durable `cloud_last_seq` cursor.

### Export a Credential-Free Cloud Backup

```sh
claude-hub sync backup ~/claude-hub-cloud-backup.json --cloud
```

You can also continue using the v1.0.0 AES-256-GCM encrypted folder/Git backend (`claude-hub sync init ~/Sync/claude-hub --backend folder` / `sync backup <file>.chbak` / `sync restore <file>.chbak`) alongside cloud coordination as an offline backup.

### Full Teardown

1. On each enrolled computer:
   ```sh
   claude-hub sync daemon stop
   rm -f ~/.claude-shared/local/cloud-sync.json ~/.claude-shared/local/sync-status.json
   ```
2. Delete the Cloudflare Worker and its Durable Object storage:
   ```sh
   cd cloud
   npx wrangler delete
   ```
Local Claude profiles, OAuth tokens, shared transcripts, and local SQLite analytics remain completely intact.
