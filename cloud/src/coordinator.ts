/**
 * HubCoordinator — SQLite-backed Cloudflare Durable Object using WebSocket Hibernation API.
 *
 * One logical instance per personal Claude Hub workspace (`idFromName(workspaceId)`).
 * Provides:
 *  - Authenticated persistent WebSocket hub with hibernation & zero-wake auto-response pings
 *  - Deterministic multi-device quota reconciliation
 *  - Transactional cross-machine workload reservations with idempotency & fencing tokens
 *  - Incremental event-log catch-up & compact snapshot recovery
 *  - Daily compaction alarm preserving exact global analytics within Cloudflare Free-tier limits
 */

import { DurableObject } from "cloudflare:workers";
import { assertPayloadClean, FirewallViolationError } from "./firewall";
import {
  computeResetGeneration,
  evaluateCandidatesForReservation,
  type ModelCapRecord,
  reconcileQuotaWindow,
} from "./reconcile";
import type {
  ActiveReservation,
  CloudMetrics,
  Env,
  IncomingQuotaObservation,
  OutboxEvent,
  QuotaWindowRecord,
  ReserveRequest,
  WebSocketSessionAttachment,
} from "./types";

const SERVICE_VERSION = "1.1.0";
const FREE_DAILY_REQ_LIMIT = 100_000;
const FREE_DAILY_SQL_WRITE_LIMIT = 100_000;
const FREE_STORAGE_LIMIT_BYTES = 5 * 1024 * 1024 * 1024;
const MAX_EVENT_LOG_ROWS = 50_000;
const DEFAULT_RAW_MSG_RETENTION_DAYS = 90;
const COMPACTION_INTERVAL_MS = 24 * 60 * 60 * 1000;
const RATE_LIMIT_WINDOW_S = 60;
const RATE_LIMIT_MAX_FRAMES = 240;

function nowSec(): number {
  return Date.now() / 1000;
}

function utcDay(epochSec = nowSec()): string {
  return new Date(epochSec * 1000).toISOString().slice(0, 10);
}

async function sha256Hex(input: string): Promise<string> {
  const buf = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest("SHA-256", buf);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function randomToken(prefix: string, bytes = 24): string {
  const arr = new Uint8Array(bytes);
  crypto.getRandomValues(arr);
  const hex = [...arr].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${prefix}${hex}`;
}

function timingSafeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

function jsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

export class HubCoordinator extends DurableObject<Env> {
  private rateBuckets = new Map<string, { windowStart: number; count: number }>();

  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);

    // Handle keep-alive pings at Cloudflare edge with 0 DO wake-ups & 0 GB-s compute duration.
    this.ctx.setWebSocketAutoResponse(
      new WebSocketRequestResponsePair('{"type":"ping"}', '{"type":"pong"}'),
    );

    this.ctx.blockConcurrencyWhile(async () => {
      this.initializeSchema();
      const existingAlarm = await this.ctx.storage.getAlarm();
      if (!existingAlarm) {
        await this.ctx.storage.setAlarm(Date.now() + COMPACTION_INTERVAL_MS);
      }
    });
  }

  private initializeSchema(): void {
    this.ctx.storage.sql.exec(`
      CREATE TABLE IF NOT EXISTS workspace_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        machine_id TEXT UNIQUE NOT NULL,
        hostname TEXT NOT NULL,
        platform TEXT NOT NULL,
        token_hash TEXT UNIQUE NOT NULL,
        enrolled_at REAL NOT NULL,
        last_seen REAL NOT NULL,
        revoked_at REAL,
        app_version TEXT NOT NULL DEFAULT ''
      );

      CREATE TABLE IF NOT EXISTS invites (
        code_hash TEXT PRIMARY KEY,
        created_by TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        used_by TEXT,
        used_at REAL
      );

      CREATE TABLE IF NOT EXISTS global_accounts (
        global_account_id TEXT PRIMARY KEY,
        display_slug TEXT NOT NULL,
        org_hash TEXT,
        account_hash TEXT,
        email_hash TEXT,
        billing_type TEXT,
        priority INTEGER NOT NULL DEFAULT 99,
        five_hour_applicable INTEGER NOT NULL DEFAULT 1,
        verification_level TEXT NOT NULL DEFAULT 'unverified',
        version INTEGER NOT NULL DEFAULT 1,
        updated_at REAL NOT NULL
      );

      CREATE TABLE IF NOT EXISTS profile_bindings (
        machine_id TEXT NOT NULL,
        local_profile TEXT NOT NULL,
        global_account_id TEXT NOT NULL,
        auth_status TEXT NOT NULL DEFAULT 'unknown',
        auth_kind TEXT NOT NULL DEFAULT 'unknown',
        updated_at REAL NOT NULL,
        PRIMARY KEY (machine_id, local_profile)
      );

      CREATE TABLE IF NOT EXISTS quota_windows (
        global_account_id TEXT NOT NULL,
        window_name TEXT NOT NULL,
        scope_id TEXT NOT NULL DEFAULT '',
        pct REAL,
        resets_at REAL,
        reset_generation INTEGER NOT NULL DEFAULT 0,
        status TEXT,
        observed_at REAL NOT NULL,
        confidence REAL NOT NULL DEFAULT 1.0,
        burn_rate REAL,
        source_machine TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (global_account_id, window_name, scope_id)
      );

      CREATE TABLE IF NOT EXISTS model_capabilities (
        global_account_id TEXT NOT NULL,
        model_family TEXT NOT NULL,
        state TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        resets_at REAL,
        observed_at REAL NOT NULL,
        scope_id TEXT,
        source_machine TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (global_account_id, model_family)
      );

      CREATE TABLE IF NOT EXISTS reservations (
        reservation_id TEXT PRIMARY KEY,
        idempotency_key TEXT UNIQUE NOT NULL,
        global_account_id TEXT NOT NULL,
        machine_id TEXT NOT NULL,
        session_id TEXT,
        model TEXT,
        estimated_cost_pct REAL NOT NULL DEFAULT 3.0,
        fencing_token INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL,
        renewed_at REAL NOT NULL,
        expires_at REAL NOT NULL
      );
      CREATE INDEX IF NOT EXISTS res_active_idx ON reservations(state, expires_at);
      CREATE INDEX IF NOT EXISTS res_acct_idx ON reservations(global_account_id, state);

      CREATE TABLE IF NOT EXISTS event_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        op_id TEXT UNIQUE NOT NULL,
        event_type TEXT NOT NULL,
        urgency TEXT NOT NULL DEFAULT 'batched',
        machine_id TEXT NOT NULL,
        global_account_id TEXT,
        payload_json TEXT NOT NULL,
        server_ts REAL NOT NULL
      );
      CREATE INDEX IF NOT EXISTS evlog_ts_idx ON event_log(server_ts);

      CREATE TABLE IF NOT EXISTS analytics_messages (
        msg_key TEXT PRIMARY KEY,
        at REAL NOT NULL,
        global_account_id TEXT NOT NULL,
        model TEXT,
        session_id TEXT,
        project_hash TEXT,
        machine_id TEXT NOT NULL,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation INTEGER NOT NULL DEFAULT 0,
        cache_read INTEGER NOT NULL DEFAULT 0,
        cache_5m INTEGER NOT NULL DEFAULT 0,
        cache_1h INTEGER NOT NULL DEFAULT 0,
        thinking_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL,
        pricing_version TEXT,
        source TEXT
      );
      CREATE INDEX IF NOT EXISTS amsg_at_idx ON analytics_messages(at);

      CREATE TABLE IF NOT EXISTS analytics_daily_rollup (
        day TEXT NOT NULL,
        global_account_id TEXT NOT NULL,
        model TEXT NOT NULL DEFAULT '',
        machine_id TEXT NOT NULL DEFAULT '',
        project_hash TEXT NOT NULL DEFAULT '',
        responses INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation INTEGER NOT NULL DEFAULT 0,
        cache_read INTEGER NOT NULL DEFAULT 0,
        cache_5m INTEGER NOT NULL DEFAULT 0,
        cache_1h INTEGER NOT NULL DEFAULT 0,
        thinking_tokens INTEGER NOT NULL DEFAULT 0,
        cost_usd REAL NOT NULL DEFAULT 0.0,
        PRIMARY KEY (day, global_account_id, model, machine_id, project_hash)
      );

      CREATE TABLE IF NOT EXISTS analytics_events (
        op_id TEXT PRIMARY KEY,
        at REAL NOT NULL,
        global_account_id TEXT,
        model TEXT,
        session_id TEXT,
        project_hash TEXT,
        machine_id TEXT NOT NULL,
        outcome TEXT NOT NULL,
        reason TEXT,
        first_ms REAL,
        total_ms REAL,
        output_tok_s REAL,
        request_class TEXT,
        thinking_continuity TEXT
      );

      CREATE TABLE IF NOT EXISTS switches (
        op_id TEXT PRIMARY KEY,
        at REAL NOT NULL,
        session_id TEXT,
        from_global_id TEXT,
        to_global_id TEXT NOT NULL,
        model TEXT,
        trigger TEXT,
        reason TEXT,
        policy TEXT,
        recovery_ms REAL,
        thinking_continuity TEXT,
        machine_id TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS preferences (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        hlc TEXT NOT NULL,
        machine_id TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS resource_counters (
        day TEXT PRIMARY KEY,
        ws_msgs_in INTEGER NOT NULL DEFAULT 0,
        ws_msgs_out INTEGER NOT NULL DEFAULT 0,
        http_reqs INTEGER NOT NULL DEFAULT 0,
        sql_writes_est INTEGER NOT NULL DEFAULT 0,
        compactions INTEGER NOT NULL DEFAULT 0
      );
    `);
  }

  private getMeta(key: string): string | null {
    const rows = this.ctx.storage.sql
      .exec(`SELECT value FROM workspace_meta WHERE key = ?`, key)
      .toArray();
    return rows.length > 0 ? String(rows[0].value) : null;
  }

  private setMeta(key: string, value: string): void {
    this.ctx.storage.sql.exec(
      `INSERT INTO workspace_meta(key, value) VALUES(?, ?)
       ON CONFLICT(key) DO UPDATE SET value = excluded.value`,
      key,
      value,
    );
  }

  private bumpCounter(
    fields: Partial<{
      ws_msgs_in: number;
      ws_msgs_out: number;
      http_reqs: number;
      sql_writes_est: number;
      compactions: number;
    }>,
  ): void {
    const day = utcDay();
    this.ctx.storage.sql.exec(
      `INSERT INTO resource_counters(day, ws_msgs_in, ws_msgs_out, http_reqs, sql_writes_est, compactions)
       VALUES(?, ?, ?, ?, ?, ?)
       ON CONFLICT(day) DO UPDATE SET
         ws_msgs_in = ws_msgs_in + excluded.ws_msgs_in,
         ws_msgs_out = ws_msgs_out + excluded.ws_msgs_out,
         http_reqs = http_reqs + excluded.http_reqs,
         sql_writes_est = sql_writes_est + excluded.sql_writes_est,
         compactions = compactions + excluded.compactions`,
      day,
      fields.ws_msgs_in || 0,
      fields.ws_msgs_out || 0,
      fields.http_reqs || 0,
      fields.sql_writes_est || 0,
      fields.compactions || 0,
    );
  }

  private checkRateLimit(machineId: string): boolean {
    const now = nowSec();
    const cur = this.rateBuckets.get(machineId);
    if (!cur || now - cur.windowStart >= RATE_LIMIT_WINDOW_S) {
      this.rateBuckets.set(machineId, { windowStart: now, count: 1 });
      return true;
    }
    if (cur.count >= RATE_LIMIT_MAX_FRAMES) {
      return false;
    }
    cur.count += 1;
    return true;
  }

  private async authenticateDevice(request: Request): Promise<{
    device_id: string;
    machine_id: string;
    hostname: string;
    platform: string;
    app_version: string;
  } | null> {
    const auth = request.headers.get("Authorization") || "";
    const m = /^Bearer\s+(.+)$/i.exec(auth.trim());
    if (!m) return null;
    const tokenHash = await sha256Hex(m[1].trim());
    const rows = this.ctx.storage.sql
      .exec(
        `SELECT device_id, machine_id, hostname, platform, app_version, revoked_at
         FROM devices WHERE token_hash = ?`,
        tokenHash,
      )
      .toArray();
    if (rows.length === 0) return null;
    const row = rows[0];
    if (row.revoked_at !== null && row.revoked_at !== undefined) return null;
    return {
      device_id: String(row.device_id),
      machine_id: String(row.machine_id),
      hostname: String(row.hostname),
      platform: String(row.platform),
      app_version: String(row.app_version || ""),
    };
  }

  private nextFencingToken(): number {
    const cur = Number(this.getMeta("fencing_token") || "0");
    const next = cur + 1;
    this.setMeta("fencing_token", String(next));
    return next;
  }

  private getHeadSeq(): number {
    const rows = this.ctx.storage.sql
      .exec(`SELECT COALESCE(MAX(seq), 0) AS head FROM event_log`)
      .toArray();
    return Number(rows[0]?.head || 0);
  }

  private appendEventLog(
    opId: string,
    eventType: string,
    urgency: "immediate" | "batched",
    machineId: string,
    globalAccountId: string | null,
    payload: Record<string, unknown>,
    serverTs: number,
  ): { seq: number; inserted: boolean } {
    const existing = this.ctx.storage.sql
      .exec(`SELECT seq FROM event_log WHERE op_id = ?`, opId)
      .toArray();
    if (existing.length > 0) {
      return { seq: Number(existing[0].seq), inserted: false };
    }
    this.ctx.storage.sql.exec(
      `INSERT INTO event_log(op_id, event_type, urgency, machine_id, global_account_id, payload_json, server_ts)
       VALUES(?, ?, ?, ?, ?, ?, ?)`,
      opId,
      eventType,
      urgency,
      machineId,
      globalAccountId,
      JSON.stringify(payload),
      serverTs,
    );
    const row = this.ctx.storage.sql
      .exec(`SELECT seq FROM event_log WHERE op_id = ?`, opId)
      .one();
    return { seq: Number(row.seq), inserted: true };
  }

  private broadcast(message: Record<string, unknown>, excludeWs?: WebSocket): number {
    const serialized = JSON.stringify(message);
    let sent = 0;
    for (const ws of this.ctx.getWebSockets()) {
      if (ws === excludeWs) continue;
      try {
        ws.send(serialized);
        sent += 1;
      } catch {
        // Stale socket; webSocketClose/Error cleans up.
      }
    }
    if (sent > 0) {
      this.bumpCounter({ ws_msgs_out: sent });
    }
    return sent;
  }

  private listConnectedMachineIds(): Set<string> {
    const set = new Set<string>();
    for (const ws of this.ctx.getWebSockets()) {
      const att = ws.deserializeAttachment() as WebSocketSessionAttachment | null;
      if (att?.machineId) set.add(att.machineId);
    }
    return set;
  }

  private buildSnapshot(now: number): Record<string, unknown> {
    const connected = this.listConnectedMachineIds();
    this.ctx.storage.sql.exec(
      `UPDATE reservations SET state = 'expired' WHERE state = 'active' AND expires_at <= ?`,
      now,
    );
    const devices = this.ctx.storage.sql
      .exec(
        `SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version
         FROM devices ORDER BY enrolled_at ASC`,
      )
      .toArray()
      .map((d) => ({
        ...d,
        connected: connected.has(String(d.machine_id)) && !d.revoked_at,
      }));
    const globalAccounts = this.ctx.storage.sql
      .exec(`SELECT * FROM global_accounts ORDER BY priority ASC, display_slug ASC`)
      .toArray();
    const profileBindings = this.ctx.storage.sql
      .exec(`SELECT * FROM profile_bindings ORDER BY machine_id, local_profile`)
      .toArray();
    const quotaWindows = this.ctx.storage.sql
      .exec(`SELECT * FROM quota_windows`)
      .toArray();
    const modelCapabilities = this.ctx.storage.sql
      .exec(`SELECT * FROM model_capabilities`)
      .toArray();
    const reservations = this.ctx.storage.sql
      .exec(`SELECT * FROM reservations WHERE state = 'active' AND expires_at > ?`, now)
      .toArray();
    const dailyRollups = this.ctx.storage.sql
      .exec(`SELECT * FROM analytics_daily_rollup ORDER BY day DESC`)
      .toArray();
    const recentMessages = this.ctx.storage.sql
      .exec(`SELECT * FROM analytics_messages ORDER BY at DESC LIMIT 2000`)
      .toArray();
    const recentSwitches = this.ctx.storage.sql
      .exec(`SELECT * FROM switches ORDER BY at DESC LIMIT 500`)
      .toArray();
    const preferences = this.ctx.storage.sql
      .exec(`SELECT * FROM preferences`)
      .toArray();

    return {
      head_seq: this.getHeadSeq(),
      min_retained_seq: Number(this.getMeta("min_retained_seq") || "0"),
      server_ts: now,
      devices,
      global_accounts: globalAccounts,
      profile_bindings: profileBindings,
      quota_windows: quotaWindows,
      model_capabilities: modelCapabilities,
      reservations,
      analytics_daily_rollup: dailyRollups,
      analytics_messages: recentMessages,
      switches: recentSwitches,
      preferences,
    };
  }

  private buildMetrics(): CloudMetrics {
    const day = utcDay();
    const now = nowSec();
    const cRows = this.ctx.storage.sql
      .exec(`SELECT * FROM resource_counters WHERE day = ?`, day)
      .toArray();
    const c = cRows[0] || {
      ws_msgs_in: 0,
      ws_msgs_out: 0,
      http_reqs: 0,
      sql_writes_est: 0,
      compactions: 0,
    };
    const wsIn = Number(c.ws_msgs_in || 0);
    const httpReqs = Number(c.http_reqs || 0);
    // Cloudflare bills incoming WS Hibernation messages at 20:1 ratio
    const billableEst = httpReqs + Math.ceil(wsIn / 20);

    const countOf = (sql: string, ...args: unknown[]): number =>
      Number(this.ctx.storage.sql.exec(sql, ...args).one().c || 0);

    return {
      service: "claude-hub-coordinator",
      version: SERVICE_VERSION,
      workspace_id: this.getMeta("workspace_id") || "default",
      sqlite_bytes: this.ctx.storage.sql.databaseSize,
      free_tier_storage_limit_bytes: FREE_STORAGE_LIMIT_BYTES,
      active_websockets: this.ctx.getWebSockets().length,
      enrolled_devices: countOf(`SELECT COUNT(*) AS c FROM devices WHERE revoked_at IS NULL`),
      head_seq: this.getHeadSeq(),
      min_retained_seq: Number(this.getMeta("min_retained_seq") || "0"),
      active_reservations: countOf(
        `SELECT COUNT(*) AS c FROM reservations WHERE state = 'active' AND expires_at > ?`,
        now,
      ),
      global_accounts: countOf(`SELECT COUNT(*) AS c FROM global_accounts`),
      raw_messages: countOf(`SELECT COUNT(*) AS c FROM analytics_messages`),
      daily_rollup_rows: countOf(`SELECT COUNT(*) AS c FROM analytics_daily_rollup`),
      today_utc: day,
      today_ws_msgs_in: wsIn,
      today_ws_msgs_out: Number(c.ws_msgs_out || 0),
      today_http_reqs: httpReqs,
      today_billable_reqs_est: billableEst,
      today_sql_writes_est: Number(c.sql_writes_est || 0),
      free_tier_daily_req_limit: FREE_DAILY_REQ_LIMIT,
      free_tier_daily_sql_write_limit: FREE_DAILY_SQL_WRITE_LIMIT,
      last_compaction_at: this.getMeta("last_compaction_at")
        ? Number(this.getMeta("last_compaction_at"))
        : null,
    };
  }

  /**
   * Apply a batch of outbox events transactionally inside SQLite and return broadcastable deltas.
   */
  private ingestEvents(
    machineId: string,
    events: OutboxEvent[],
  ): {
    ackedOpIds: string[];
    rejected: Array<{ op_id: string; error: string }>;
    broadcastEvents: Array<Record<string, unknown>>;
    headSeq: number;
    serverTs: number;
  } {
    const serverTs = nowSec();
    const ackedOpIds: string[] = [];
    const rejected: Array<{ op_id: string; error: string }> = [];
    const broadcastEvents: Array<Record<string, unknown>> = [];
    let sqlWrites = 0;

    this.ctx.storage.transactionSync(() => {
      this.ctx.storage.sql.exec(
        `UPDATE devices SET last_seen = ? WHERE machine_id = ?`,
        serverTs,
        machineId,
      );
      sqlWrites += 1;

      for (const ev of events) {
        if (!ev || typeof ev.op_id !== "string" || !ev.op_id) continue;
        try {
          assertPayloadClean(ev.payload);
        } catch (err) {
          rejected.push({
            op_id: ev.op_id,
            error: err instanceof Error ? err.message : "firewall_rejected",
          });
          continue;
        }

        const p = ev.payload || {};
        const gid = typeof p.global_account_id === "string" ? p.global_account_id : null;

        // Deduplicate already-processed ops cleanly
        const dup = this.ctx.storage.sql
          .exec(`SELECT seq FROM event_log WHERE op_id = ?`, ev.op_id)
          .toArray();
        if (dup.length > 0) {
          ackedOpIds.push(ev.op_id);
          continue;
        }

        let shouldBroadcast = ev.urgency === "immediate";
        let broadcastPayload: Record<string, unknown> = p;

        switch (ev.event_type) {
          case "account_identity": {
            if (!gid) {
              rejected.push({ op_id: ev.op_id, error: "missing global_account_id" });
              continue;
            }
            const slug = String(p.display_slug || p.local_profile || gid);
            const orgHash = typeof p.org_hash === "string" && p.org_hash ? p.org_hash : null;
            const acctHash =
              typeof p.account_hash === "string" && p.account_hash ? p.account_hash : null;
            const emailHash =
              typeof p.email_hash === "string" && p.email_hash ? p.email_hash : null;
            const billingType =
              typeof p.billing_type === "string" && p.billing_type ? p.billing_type : null;
            const priority = Number.isFinite(Number(p.priority)) ? Number(p.priority) : 99;
            const fiveHourApp = p.five_hour_applicable === false ? 0 : 1;
            const verLevel = String(p.verification_level || "unverified");

            // Safety guard: never silently overwrite a different verified org_hash on the same global_account_id!
            const ex = this.ctx.storage.sql
              .exec(`SELECT org_hash, verification_level, version FROM global_accounts WHERE global_account_id = ?`, gid)
              .toArray();
            if (
              ex.length > 0 &&
              ex[0].org_hash &&
              orgHash &&
              String(ex[0].org_hash) !== orgHash
            ) {
              rejected.push({
                op_id: ev.op_id,
                error: "org_hash_conflict_refused_merge",
              });
              continue;
            }

            const nextVer = ex.length > 0 ? Number(ex[0].version || 1) + 1 : 1;
            this.ctx.storage.sql.exec(
              `INSERT INTO global_accounts(
                 global_account_id, display_slug, org_hash, account_hash, email_hash,
                 billing_type, priority, five_hour_applicable, verification_level, version, updated_at
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(global_account_id) DO UPDATE SET
                 display_slug = COALESCE(NULLIF(excluded.display_slug, ''), global_accounts.display_slug),
                 org_hash = COALESCE(excluded.org_hash, global_accounts.org_hash),
                 account_hash = COALESCE(excluded.account_hash, global_accounts.account_hash),
                 email_hash = COALESCE(excluded.email_hash, global_accounts.email_hash),
                 billing_type = COALESCE(excluded.billing_type, global_accounts.billing_type),
                 priority = excluded.priority,
                 five_hour_applicable = excluded.five_hour_applicable,
                 verification_level = CASE
                   WHEN global_accounts.verification_level = 'verified' THEN 'verified'
                   WHEN excluded.verification_level = 'verified' THEN 'verified'
                   WHEN global_accounts.verification_level = 'confirmed' THEN 'confirmed'
                   ELSE excluded.verification_level
                 END,
                 version = excluded.version,
                 updated_at = excluded.updated_at`,
              gid,
              slug,
              orgHash,
              acctHash,
              emailHash,
              billingType,
              priority,
              fiveHourApp,
              verLevel,
              nextVer,
              serverTs,
            );
            sqlWrites += 1;

            if (typeof p.local_profile === "string" && p.local_profile) {
              this.ctx.storage.sql.exec(
                `INSERT INTO profile_bindings(machine_id, local_profile, global_account_id, auth_status, auth_kind, updated_at)
                 VALUES(?, ?, ?, ?, ?, ?)
                 ON CONFLICT(machine_id, local_profile) DO UPDATE SET
                   global_account_id = excluded.global_account_id,
                   auth_status = COALESCE(NULLIF(excluded.auth_status, ''), profile_bindings.auth_status),
                   auth_kind = COALESCE(NULLIF(excluded.auth_kind, ''), profile_bindings.auth_kind),
                   updated_at = excluded.updated_at`,
                machineId,
                p.local_profile,
                gid,
                String(p.auth_status || "healthy"),
                String(p.auth_kind || "setup-token"),
                serverTs,
              );
              sqlWrites += 1;
            }
            shouldBroadcast = true;
            break;
          }

          case "profile_auth": {
            // Machine-local credential status only — NEVER invalidates global_account_id!
            if (!gid || typeof p.local_profile !== "string") {
              rejected.push({ op_id: ev.op_id, error: "missing global_account_id or local_profile" });
              continue;
            }
            this.ctx.storage.sql.exec(
              `INSERT INTO profile_bindings(machine_id, local_profile, global_account_id, auth_status, auth_kind, updated_at)
               VALUES(?, ?, ?, ?, ?, ?)
               ON CONFLICT(machine_id, local_profile) DO UPDATE SET
                 global_account_id = excluded.global_account_id,
                 auth_status = excluded.auth_status,
                 auth_kind = COALESCE(NULLIF(excluded.auth_kind, ''), profile_bindings.auth_kind),
                 updated_at = excluded.updated_at`,
              machineId,
              p.local_profile,
              gid,
              String(p.auth_status || "unknown"),
              String(p.auth_kind || "unknown"),
              serverTs,
            );
            sqlWrites += 1;
            shouldBroadcast = true;
            break;
          }

          case "quota_observation": {
            if (!gid || typeof p.window_name !== "string") {
              rejected.push({ op_id: ev.op_id, error: "missing global_account_id or window_name" });
              continue;
            }
            const scopeId = typeof p.scope_id === "string" ? p.scope_id : "";
            const exRows = this.ctx.storage.sql
              .exec(
                `SELECT * FROM quota_windows WHERE global_account_id = ? AND window_name = ? AND scope_id = ?`,
                gid,
                p.window_name,
                scopeId,
              )
              .toArray();
            const existing: QuotaWindowRecord | null =
              exRows.length > 0
                ? {
                    global_account_id: String(exRows[0].global_account_id),
                    window_name: String(exRows[0].window_name),
                    scope_id: String(exRows[0].scope_id || ""),
                    pct: exRows[0].pct !== null ? Number(exRows[0].pct) : null,
                    resets_at: exRows[0].resets_at !== null ? Number(exRows[0].resets_at) : null,
                    reset_generation: Number(exRows[0].reset_generation || 0),
                    status: exRows[0].status !== null ? String(exRows[0].status) : null,
                    observed_at: Number(exRows[0].observed_at || 0),
                    confidence: Number(exRows[0].confidence || 1.0),
                    burn_rate: exRows[0].burn_rate !== null ? Number(exRows[0].burn_rate) : null,
                    source_machine: String(exRows[0].source_machine || ""),
                    version: Number(exRows[0].version || 1),
                  }
                : null;

            const incoming: IncomingQuotaObservation = {
              global_account_id: gid,
              window_name: p.window_name,
              scope_id: scopeId,
              pct: p.pct !== null && p.pct !== undefined ? Number(p.pct) : null,
              resets_at: p.resets_at !== null && p.resets_at !== undefined ? Number(p.resets_at) : null,
              status: typeof p.status === "string" ? p.status : null,
              observed_at: Number(p.observed_at || serverTs),
              confidence: p.confidence !== undefined ? Number(p.confidence) : 1.0,
              burn_rate: p.burn_rate !== null && p.burn_rate !== undefined ? Number(p.burn_rate) : null,
              source_machine: machineId,
            };

            const rec = reconcileQuotaWindow(existing, incoming, serverTs);
            if (rec.accepted) {
              const w = rec.window;
              this.ctx.storage.sql.exec(
                `INSERT INTO quota_windows(
                   global_account_id, window_name, scope_id, pct, resets_at, reset_generation,
                   status, observed_at, confidence, burn_rate, source_machine, version
                 ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(global_account_id, window_name, scope_id) DO UPDATE SET
                   pct = excluded.pct,
                   resets_at = excluded.resets_at,
                   reset_generation = excluded.reset_generation,
                   status = excluded.status,
                   observed_at = excluded.observed_at,
                   confidence = excluded.confidence,
                   burn_rate = excluded.burn_rate,
                   source_machine = excluded.source_machine,
                   version = excluded.version`,
                w.global_account_id,
                w.window_name,
                w.scope_id,
                w.pct,
                w.resets_at,
                w.reset_generation,
                w.status,
                w.observed_at,
                w.confidence,
                w.burn_rate,
                w.source_machine,
                w.version,
              );
              sqlWrites += 1;
              broadcastPayload = w as unknown as Record<string, unknown>;
              shouldBroadcast = shouldBroadcast || rec.significantChange;
            } else {
              // Stale/duplicate observation: ack idempotently without broadcasting stale overwrite
              ackedOpIds.push(ev.op_id);
              continue;
            }
            break;
          }

          case "model_capability": {
            if (!gid || typeof p.model_family !== "string") {
              rejected.push({ op_id: ev.op_id, error: "missing global_account_id or model_family" });
              continue;
            }
            const obsAt = Math.min(Number(p.observed_at || serverTs), serverTs + 60);
            const ex = this.ctx.storage.sql
              .exec(
                `SELECT observed_at, version FROM model_capabilities WHERE global_account_id = ? AND model_family = ?`,
                gid,
                p.model_family,
              )
              .toArray();
            if (ex.length > 0 && Number(ex[0].observed_at || 0) > obsAt + 5) {
              ackedOpIds.push(ev.op_id);
              continue;
            }
            const nextVer = ex.length > 0 ? Number(ex[0].version || 1) + 1 : 1;
            this.ctx.storage.sql.exec(
              `INSERT INTO model_capabilities(
                 global_account_id, model_family, state, reason, resets_at, observed_at,
                 scope_id, source_machine, version
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(global_account_id, model_family) DO UPDATE SET
                 state = excluded.state,
                 reason = excluded.reason,
                 resets_at = excluded.resets_at,
                 observed_at = excluded.observed_at,
                 scope_id = COALESCE(excluded.scope_id, model_capabilities.scope_id),
                 source_machine = excluded.source_machine,
                 version = excluded.version`,
              gid,
              p.model_family,
              String(p.state || "unknown"),
              String(p.reason || ""),
              p.resets_at !== null && p.resets_at !== undefined ? Number(p.resets_at) : null,
              obsAt,
              typeof p.scope_id === "string" ? p.scope_id : null,
              machineId,
              nextVer,
            );
            sqlWrites += 1;
            shouldBroadcast = true;
            break;
          }

          case "analytics_message": {
            const msgKey = String(p.msg_key || "");
            if (!msgKey || !gid) {
              rejected.push({ op_id: ev.op_id, error: "missing msg_key or global_account_id" });
              continue;
            }
            const atTs = Math.min(Number(p.at || serverTs), serverTs + 60);
            // Component-wise MAX CRDT guarantees zero double-counting across hooks/SSE/re-sync!
            this.ctx.storage.sql.exec(
              `INSERT INTO analytics_messages(
                 msg_key, at, global_account_id, model, session_id, project_hash, machine_id,
                 input_tokens, output_tokens, cache_creation, cache_read, cache_5m, cache_1h,
                 thinking_tokens, cost_usd, pricing_version, source
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(msg_key) DO UPDATE SET
                 at = MIN(analytics_messages.at, excluded.at),
                 model = COALESCE(analytics_messages.model, excluded.model),
                 input_tokens = MAX(analytics_messages.input_tokens, excluded.input_tokens),
                 output_tokens = MAX(analytics_messages.output_tokens, excluded.output_tokens),
                 cache_creation = MAX(analytics_messages.cache_creation, excluded.cache_creation),
                 cache_read = MAX(analytics_messages.cache_read, excluded.cache_read),
                 cache_5m = MAX(analytics_messages.cache_5m, excluded.cache_5m),
                 cache_1h = MAX(analytics_messages.cache_1h, excluded.cache_1h),
                 thinking_tokens = MAX(analytics_messages.thinking_tokens, excluded.thinking_tokens),
                 cost_usd = CASE
                   WHEN excluded.cost_usd IS NULL THEN analytics_messages.cost_usd
                   WHEN analytics_messages.cost_usd IS NULL THEN excluded.cost_usd
                   ELSE MAX(analytics_messages.cost_usd, excluded.cost_usd)
                 END`,
              msgKey,
              atTs,
              gid,
              typeof p.model === "string" ? p.model : null,
              typeof p.session_id === "string" ? p.session_id : null,
              typeof p.project_hash === "string" ? p.project_hash : null,
              String(p.machine_id || machineId),
              Math.max(0, Number(p.input_tokens || 0)),
              Math.max(0, Number(p.output_tokens || 0)),
              Math.max(0, Number(p.cache_creation || 0)),
              Math.max(0, Number(p.cache_read || 0)),
              Math.max(0, Number(p.cache_5m || 0)),
              Math.max(0, Number(p.cache_1h || 0)),
              Math.max(0, Number(p.thinking_tokens || 0)),
              p.cost_usd !== null && p.cost_usd !== undefined ? Number(p.cost_usd) : null,
              typeof p.pricing_version === "string" ? p.pricing_version : null,
              typeof p.source === "string" ? p.source : "sync",
            );
            sqlWrites += 1;
            shouldBroadcast = true;
            break;
          }

          case "analytics_event": {
            const atTs = Math.min(Number(p.at || serverTs), serverTs + 60);
            this.ctx.storage.sql.exec(
              `INSERT OR IGNORE INTO analytics_events(
                 op_id, at, global_account_id, model, session_id, project_hash, machine_id,
                 outcome, reason, first_ms, total_ms, output_tok_s, request_class, thinking_continuity
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
              ev.op_id,
              atTs,
              gid,
              typeof p.model === "string" ? p.model : null,
              typeof p.session_id === "string" ? p.session_id : null,
              typeof p.project_hash === "string" ? p.project_hash : null,
              String(p.machine_id || machineId),
              String(p.outcome || "unknown"),
              typeof p.reason === "string" ? p.reason : null,
              p.first_ms !== null && p.first_ms !== undefined ? Number(p.first_ms) : null,
              p.total_ms !== null && p.total_ms !== undefined ? Number(p.total_ms) : null,
              p.output_tok_s !== null && p.output_tok_s !== undefined ? Number(p.output_tok_s) : null,
              typeof p.request_class === "string" ? p.request_class : null,
              typeof p.thinking_continuity === "string" ? p.thinking_continuity : null,
            );
            sqlWrites += 1;
            break;
          }

          case "switch_event": {
            const atTs = Math.min(Number(p.at || serverTs), serverTs + 60);
            const toGid = String(p.to_global_id || gid || "");
            if (!toGid) {
              rejected.push({ op_id: ev.op_id, error: "missing to_global_id" });
              continue;
            }
            this.ctx.storage.sql.exec(
              `INSERT OR IGNORE INTO switches(
                 op_id, at, session_id, from_global_id, to_global_id, model, trigger, reason,
                 policy, recovery_ms, thinking_continuity, machine_id
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
              ev.op_id,
              atTs,
              typeof p.session_id === "string" ? p.session_id : null,
              typeof p.from_global_id === "string" ? p.from_global_id : null,
              toGid,
              typeof p.model === "string" ? p.model : null,
              String(p.trigger || "auto"),
              typeof p.reason === "string" ? p.reason : null,
              typeof p.policy === "string" ? p.policy : null,
              p.recovery_ms !== null && p.recovery_ms !== undefined ? Number(p.recovery_ms) : null,
              typeof p.thinking_continuity === "string" ? p.thinking_continuity : null,
              String(p.machine_id || machineId),
            );
            sqlWrites += 1;
            shouldBroadcast = true;
            break;
          }

          case "preference": {
            const k = String(p.key || "");
            const hlc = String(p.hlc || "");
            if (!k) {
              rejected.push({ op_id: ev.op_id, error: "missing preference key" });
              continue;
            }
            const ex = this.ctx.storage.sql
              .exec(`SELECT hlc FROM preferences WHERE key = ?`, k)
              .toArray();
            if (ex.length === 0 || String(ex[0].hlc) < hlc) {
              this.ctx.storage.sql.exec(
                `INSERT INTO preferences(key, value, hlc, machine_id) VALUES(?, ?, ?, ?)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value, hlc = excluded.hlc, machine_id = excluded.machine_id`,
                k,
                String(p.value ?? ""),
                hlc,
                machineId,
              );
              sqlWrites += 1;
              shouldBroadcast = true;
            }
            break;
          }

          default: {
            rejected.push({ op_id: ev.op_id, error: `unsupported event_type: ${ev.event_type}` });
            continue;
          }
        }

        const { seq } = this.appendEventLog(
          ev.op_id,
          ev.event_type,
          ev.urgency,
          machineId,
          gid,
          broadcastPayload,
          serverTs,
        );
        sqlWrites += 1;
        ackedOpIds.push(ev.op_id);
        if (shouldBroadcast) {
          broadcastEvents.push({
            seq,
            op_id: ev.op_id,
            event_type: ev.event_type,
            urgency: ev.urgency,
            machine_id: machineId,
            global_account_id: gid,
            payload: broadcastPayload,
            server_ts: serverTs,
          });
        }
      }

      if (sqlWrites > 0) {
        this.bumpCounter({ sql_writes_est: sqlWrites });
      }
    });

    return {
      ackedOpIds,
      rejected,
      broadcastEvents,
      headSeq: this.getHeadSeq(),
      serverTs,
    };
  }

  /**
   * Transactional cross-machine reservation allocation (idempotent, fencing-token protected).
   */
  private handleReserve(
    machineId: string,
    req: ReserveRequest,
  ): {
    granted: boolean;
    reservation?: ActiveReservation;
    selected_local_profile?: string;
    reason: string;
    earliest_ready_at: number | null;
    evaluations: unknown[];
    broadcastEvent?: Record<string, unknown>;
  } {
    assertPayloadClean(req);
    const now = nowSec();
    const ttl = Math.max(10, Math.min(300, Number(req.ttl_s || 45)));
    const estCost = Math.max(0, Math.min(50, Number(req.estimated_cost_pct ?? 3.0)));
    const idemp = String(req.idempotency_key || "");
    if (!idemp) {
      return {
        granted: false,
        reason: "missing idempotency_key",
        earliest_ready_at: null,
        evaluations: [],
      };
    }

    return this.ctx.storage.transactionSync(() => {
      // 1. Idempotency check
      const existing = this.ctx.storage.sql
        .exec(`SELECT * FROM reservations WHERE idempotency_key = ?`, idemp)
        .toArray();
      if (existing.length > 0) {
        const r = existing[0];
        if (r.state === "active" && Number(r.expires_at) > now) {
          const candMatch = req.candidates.find(
            (c) => c.global_account_id === String(r.global_account_id),
          );
          return {
            granted: true,
            reservation: {
              reservation_id: String(r.reservation_id),
              idempotency_key: String(r.idempotency_key),
              global_account_id: String(r.global_account_id),
              machine_id: String(r.machine_id),
              session_id: r.session_id ? String(r.session_id) : null,
              model: r.model ? String(r.model) : null,
              estimated_cost_pct: Number(r.estimated_cost_pct),
              fencing_token: Number(r.fencing_token),
              state: "active",
              created_at: Number(r.created_at),
              renewed_at: Number(r.renewed_at),
              expires_at: Number(r.expires_at),
            },
            selected_local_profile: candMatch?.local_profile,
            reason: "idempotent_replay",
            earliest_ready_at: null,
            evaluations: [],
          };
        }
      }

      // 2. Expire stale reservations atomically
      this.ctx.storage.sql.exec(
        `UPDATE reservations SET state = 'expired' WHERE state = 'active' AND expires_at <= ?`,
        now,
      );

      // 3. Gather authoritative global windows, model capabilities & active reservations
      const windowsByAccount = new Map<string, QuotaWindowRecord[]>();
      for (const w of this.ctx.storage.sql.exec(`SELECT * FROM quota_windows`).toArray()) {
        const gid = String(w.global_account_id);
        const list = windowsByAccount.get(gid) || [];
        list.push({
          global_account_id: gid,
          window_name: String(w.window_name),
          scope_id: String(w.scope_id || ""),
          pct: w.pct !== null ? Number(w.pct) : null,
          resets_at: w.resets_at !== null ? Number(w.resets_at) : null,
          reset_generation: Number(w.reset_generation || computeResetGeneration(w.resets_at as number | null)),
          status: w.status !== null ? String(w.status) : null,
          observed_at: Number(w.observed_at || 0),
          confidence: Number(w.confidence || 1.0),
          burn_rate: w.burn_rate !== null ? Number(w.burn_rate) : null,
          source_machine: String(w.source_machine || ""),
          version: Number(w.version || 1),
        });
        windowsByAccount.set(gid, list);
      }

      const capsByKey = new Map<string, ModelCapRecord>();
      for (const c of this.ctx.storage.sql.exec(`SELECT * FROM model_capabilities`).toArray()) {
        capsByKey.set(`${c.global_account_id}:${c.model_family}`, {
          global_account_id: String(c.global_account_id),
          model_family: String(c.model_family),
          state: String(c.state),
          reason: String(c.reason || ""),
          resets_at: c.resets_at !== null ? Number(c.resets_at) : null,
        });
      }

      const activeRes: ActiveReservation[] = this.ctx.storage.sql
        .exec(`SELECT * FROM reservations WHERE state = 'active' AND expires_at > ?`, now)
        .toArray()
        .map((r) => ({
          reservation_id: String(r.reservation_id),
          idempotency_key: String(r.idempotency_key),
          global_account_id: String(r.global_account_id),
          machine_id: String(r.machine_id),
          session_id: r.session_id ? String(r.session_id) : null,
          model: r.model ? String(r.model) : null,
          estimated_cost_pct: Number(r.estimated_cost_pct),
          fencing_token: Number(r.fencing_token),
          state: "active" as const,
          created_at: Number(r.created_at),
          renewed_at: Number(r.renewed_at),
          expires_at: Number(r.expires_at),
        }));

      const { selected, evaluations, earliestReadyAt } = evaluateCandidatesForReservation(
        req.candidates || [],
        windowsByAccount,
        capsByKey,
        activeRes,
        req.model,
        estCost,
        now,
      );

      if (!selected) {
        return {
          granted: false,
          reason:
            evaluations.map((e) => `${e.candidate.local_profile}: ${e.reason}`).join("; ") ||
            "no eligible candidates",
          earliest_ready_at: earliestReadyAt,
          evaluations,
        };
      }

      const fencingToken = this.nextFencingToken();
      const resId = randomToken("res_", 12);
      const expiresAt = now + ttl;
      const reservation: ActiveReservation = {
        reservation_id: resId,
        idempotency_key: idemp,
        global_account_id: selected.candidate.global_account_id,
        machine_id: machineId,
        session_id: req.session_id ?? null,
        model: req.model ?? null,
        estimated_cost_pct: estCost,
        fencing_token: fencingToken,
        state: "active",
        created_at: now,
        renewed_at: now,
        expires_at: expiresAt,
      };

      this.ctx.storage.sql.exec(
        `INSERT INTO reservations(
           reservation_id, idempotency_key, global_account_id, machine_id, session_id,
           model, estimated_cost_pct, fencing_token, state, created_at, renewed_at, expires_at
         ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)`,
        reservation.reservation_id,
        reservation.idempotency_key,
        reservation.global_account_id,
        reservation.machine_id,
        reservation.session_id,
        reservation.model,
        reservation.estimated_cost_pct,
        reservation.fencing_token,
        reservation.created_at,
        reservation.renewed_at,
        reservation.expires_at,
      );

      const evOpId = `res_acq_${resId}`;
      const { seq } = this.appendEventLog(
        evOpId,
        "reservation_acquired",
        "immediate",
        machineId,
        reservation.global_account_id,
        reservation as unknown as Record<string, unknown>,
        now,
      );
      this.bumpCounter({ sql_writes_est: 4 });

      return {
        granted: true,
        reservation,
        selected_local_profile: selected.candidate.local_profile,
        reason: selected.reason,
        earliest_ready_at: null,
        evaluations,
        broadcastEvent: {
          seq,
          op_id: evOpId,
          event_type: "reservation_acquired",
          urgency: "immediate",
          machine_id: machineId,
          global_account_id: reservation.global_account_id,
          payload: reservation,
          server_ts: now,
        },
      };
    });
  }

  private handleRenew(
    machineId: string,
    reservationId: string,
    fencingToken: number,
    ttlS: number,
  ): { ok: boolean; expires_at?: number; reason?: string } {
    const now = nowSec();
    const ttl = Math.max(10, Math.min(300, Number(ttlS || 45)));
    return this.ctx.storage.transactionSync(() => {
      const rows = this.ctx.storage.sql
        .exec(`SELECT * FROM reservations WHERE reservation_id = ?`, reservationId)
        .toArray();
      if (rows.length === 0) return { ok: false, reason: "not_found" };
      const r = rows[0];
      if (String(r.machine_id) !== machineId) return { ok: false, reason: "machine_mismatch" };
      if (Number(r.fencing_token) !== fencingToken) return { ok: false, reason: "fencing_token_mismatch" };
      if (r.state !== "active" || Number(r.expires_at) <= now) return { ok: false, reason: "expired_or_released" };

      const newExp = now + ttl;
      this.ctx.storage.sql.exec(
        `UPDATE reservations SET renewed_at = ?, expires_at = ? WHERE reservation_id = ?`,
        now,
        newExp,
        reservationId,
      );
      this.bumpCounter({ sql_writes_est: 1 });
      return { ok: true, expires_at: newExp };
    });
  }

  private handleRelease(
    machineId: string,
    reservationId: string,
    fencingToken?: number,
  ): { ok: boolean; broadcastEvent?: Record<string, unknown> } {
    const now = nowSec();
    return this.ctx.storage.transactionSync(() => {
      const rows = this.ctx.storage.sql
        .exec(`SELECT * FROM reservations WHERE reservation_id = ?`, reservationId)
        .toArray();
      if (rows.length === 0) return { ok: true };
      const r = rows[0];
      if (String(r.machine_id) !== machineId) return { ok: false };
      if (fencingToken !== undefined && Number(r.fencing_token) !== fencingToken) return { ok: false };
      if (r.state !== "active") return { ok: true };

      this.ctx.storage.sql.exec(
        `UPDATE reservations SET state = 'released', expires_at = ? WHERE reservation_id = ?`,
        now,
        reservationId,
      );
      const opId = `res_rel_${reservationId}`;
      const payload = {
        reservation_id: reservationId,
        global_account_id: String(r.global_account_id),
        machine_id: machineId,
        fencing_token: Number(r.fencing_token),
        state: "released",
      };
      const { seq } = this.appendEventLog(
        opId,
        "reservation_released",
        "immediate",
        machineId,
        String(r.global_account_id),
        payload,
        now,
      );
      this.bumpCounter({ sql_writes_est: 2 });
      return {
        ok: true,
        broadcastEvent: {
          seq,
          op_id: opId,
          event_type: "reservation_released",
          urgency: "immediate",
          machine_id: machineId,
          global_account_id: String(r.global_account_id),
          payload,
          server_ts: now,
        },
      };
    });
  }

  /**
   * Compact raw messages older than `retentionDays` into exact `analytics_daily_rollup`
   * buckets, trim stale reservations/invites/event_log, keeping Cloudflare Free storage tiny.
   */
  public compactOldData(retentionDays = DEFAULT_RAW_MSG_RETENTION_DAYS): {
    compactedMessages: number;
    trimmedEvents: number;
    purgedReservations: number;
  } {
    const now = nowSec();
    const cutoff = now - Math.max(0, retentionDays) * 86400;
    let compactedMessages = 0;
    let trimmedEvents = 0;
    let purgedReservations = 0;

    this.ctx.storage.transactionSync(() => {
      // 1. Roll up raw messages older than cutoff into daily aggregates atomically
      const oldMsgs = this.ctx.storage.sql
        .exec(`SELECT * FROM analytics_messages WHERE at < ?`, cutoff)
        .toArray();
      if (oldMsgs.length > 0) {
        for (const m of oldMsgs) {
          const day = utcDay(Number(m.at));
          this.ctx.storage.sql.exec(
            `INSERT INTO analytics_daily_rollup(
               day, global_account_id, model, machine_id, project_hash,
               responses, input_tokens, output_tokens, cache_creation, cache_read,
               cache_5m, cache_1h, thinking_tokens, cost_usd
             ) VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)
             ON CONFLICT(day, global_account_id, model, machine_id, project_hash) DO UPDATE SET
               responses = responses + 1,
               input_tokens = input_tokens + excluded.input_tokens,
               output_tokens = output_tokens + excluded.output_tokens,
               cache_creation = cache_creation + excluded.cache_creation,
               cache_read = cache_read + excluded.cache_read,
               cache_5m = cache_5m + excluded.cache_5m,
               cache_1h = cache_1h + excluded.cache_1h,
               thinking_tokens = thinking_tokens + excluded.thinking_tokens,
               cost_usd = cost_usd + excluded.cost_usd`,
            day,
            String(m.global_account_id || "unknown"),
            String(m.model || ""),
            String(m.machine_id || ""),
            String(m.project_hash || ""),
            Number(m.input_tokens || 0),
            Number(m.output_tokens || 0),
            Number(m.cache_creation || 0),
            Number(m.cache_read || 0),
            Number(m.cache_5m || 0),
            Number(m.cache_1h || 0),
            Number(m.thinking_tokens || 0),
            Number(m.cost_usd || 0),
          );
        }
        this.ctx.storage.sql.exec(`DELETE FROM analytics_messages WHERE at < ?`, cutoff);
        compactedMessages = oldMsgs.length;
      }

      // 2. Purge old expired/released reservations (> 24h) and expired invites
      const resCount = Number(
        this.ctx.storage.sql
          .exec(
            `SELECT COUNT(*) AS c FROM reservations WHERE state != 'active' AND expires_at < ?`,
            now - 86400,
          )
          .one().c || 0,
      );
      if (resCount > 0) {
        this.ctx.storage.sql.exec(
          `DELETE FROM reservations WHERE state != 'active' AND expires_at < ?`,
          now - 86400,
        );
        purgedReservations = resCount;
      }
      this.ctx.storage.sql.exec(`DELETE FROM invites WHERE expires_at < ?`, now - 3600);

      // 3. Trim event_log beyond MAX_EVENT_LOG_ROWS & advance min_retained_seq
      const head = this.getHeadSeq();
      if (head > MAX_EVENT_LOG_ROWS) {
        const trimBefore = head - MAX_EVENT_LOG_ROWS;
        const c = Number(
          this.ctx.storage.sql
            .exec(`SELECT COUNT(*) AS c FROM event_log WHERE seq <= ?`, trimBefore)
            .one().c || 0,
        );
        if (c > 0) {
          this.ctx.storage.sql.exec(`DELETE FROM event_log WHERE seq <= ?`, trimBefore);
          this.setMeta("min_retained_seq", String(trimBefore + 1));
          trimmedEvents = c;
        }
      }

      this.setMeta("last_compaction_at", String(now));
      this.bumpCounter({ compactions: 1, sql_writes_est: compactedMessages + 4 });
    });

    return { compactedMessages, trimmedEvents, purgedReservations };
  }

  async alarm(): Promise<void> {
    this.compactOldData(DEFAULT_RAW_MSG_RETENTION_DAYS);
    await this.ctx.storage.setAlarm(Date.now() + COMPACTION_INTERVAL_MS);
  }

  // -------------------------------------------------------------------------
  // HTTP & WebSocket Upgrade Entrypoint
  // -------------------------------------------------------------------------

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;
    const workspaceId = request.headers.get("X-Claude-Hub-Workspace") || "default";
    if (!this.getMeta("workspace_id")) {
      this.setMeta("workspace_id", workspaceId);
    }

    this.bumpCounter({ http_reqs: 1 });

    // 1. Bootstrap a workspace & enroll first device (authenticated by HUB_BOOTSTRAP_SECRET)
    if (request.method === "POST" && path === "/v1/workspaces/bootstrap") {
      const configuredSecret = (this.env.HUB_BOOTSTRAP_SECRET || "").trim();
      if (!configuredSecret) {
        return jsonResponse(
          { error: "SERVER_UNCONFIGURED", message: "Set HUB_BOOTSTRAP_SECRET via `wrangler secret put`." },
          503,
        );
      }
      const provided = (request.headers.get("X-Claude-Hub-Bootstrap") || "").trim();
      if (!timingSafeEqual(provided, configuredSecret)) {
        return jsonResponse({ error: "UNAUTHORIZED", message: "Invalid bootstrap secret." }, 401);
      }
      const body = (await request.json().catch(() => ({}))) as Record<string, unknown>;
      const machineId = String(body.machine_id || "").trim();
      const hostname = String(body.hostname || "unknown").slice(0, 64);
      const platform = String(body.platform || "unknown").slice(0, 32);
      const appVersion = String(body.app_version || SERVICE_VERSION).slice(0, 32);
      if (!machineId) {
        return jsonResponse({ error: "BAD_REQUEST", message: "machine_id is required." }, 400);
      }

      const rawToken = randomToken("chd_", 24);
      const tokenHash = await sha256Hex(rawToken);
      const deviceId = randomToken("dev_", 8);
      const now = nowSec();

      this.ctx.storage.transactionSync(() => {
        this.setMeta("workspace_id", workspaceId);
        this.setMeta("bootstrapped_at", String(now));
        this.ctx.storage.sql.exec(
          `INSERT INTO devices(device_id, machine_id, hostname, platform, token_hash, enrolled_at, last_seen, revoked_at, app_version)
           VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?)
           ON CONFLICT(machine_id) DO UPDATE SET
             hostname = excluded.hostname,
             platform = excluded.platform,
             token_hash = excluded.token_hash,
             last_seen = excluded.last_seen,
             revoked_at = NULL,
             app_version = excluded.app_version`,
          deviceId,
          machineId,
          hostname,
          platform,
          tokenHash,
          now,
          now,
          appVersion,
        );
        this.bumpCounter({ sql_writes_est: 2 });
      });

      const saved = this.ctx.storage.sql
        .exec(`SELECT device_id FROM devices WHERE machine_id = ?`, machineId)
        .one();

      return jsonResponse({
        ok: true,
        workspace_id: workspaceId,
        device_id: String(saved.device_id),
        machine_id: machineId,
        device_token: rawToken,
        server_version: SERVICE_VERSION,
      });
    }

    // 2. Enroll a new device using a single-use short-lived invite code
    if (request.method === "POST" && path === "/v1/devices/enroll") {
      const body = (await request.json().catch(() => ({}))) as Record<string, unknown>;
      const code = String(body.invite_code || "").trim();
      const machineId = String(body.machine_id || "").trim();
      const hostname = String(body.hostname || "unknown").slice(0, 64);
      const platform = String(body.platform || "unknown").slice(0, 32);
      const appVersion = String(body.app_version || SERVICE_VERSION).slice(0, 32);
      if (!code || !machineId) {
        return jsonResponse({ error: "BAD_REQUEST", message: "invite_code and machine_id are required." }, 400);
      }

      const codeHash = await sha256Hex(code);
      const now = nowSec();
      const rawToken = randomToken("chd_", 24);
      const tokenHash = await sha256Hex(rawToken);
      const deviceId = randomToken("dev_", 8);

      const enrolled = this.ctx.storage.transactionSync(() => {
        const inv = this.ctx.storage.sql
          .exec(`SELECT * FROM invites WHERE code_hash = ?`, codeHash)
          .toArray();
        if (inv.length === 0) return { ok: false, error: "Invalid invite code." };
        if (inv[0].used_at !== null) return { ok: false, error: "Invite code already used." };
        if (Number(inv[0].expires_at) <= now) return { ok: false, error: "Invite code expired." };

        this.ctx.storage.sql.exec(
          `UPDATE invites SET used_by = ?, used_at = ? WHERE code_hash = ?`,
          machineId,
          now,
          codeHash,
        );
        this.ctx.storage.sql.exec(
          `INSERT INTO devices(device_id, machine_id, hostname, platform, token_hash, enrolled_at, last_seen, revoked_at, app_version)
           VALUES(?, ?, ?, ?, ?, ?, ?, NULL, ?)
           ON CONFLICT(machine_id) DO UPDATE SET
             hostname = excluded.hostname,
             platform = excluded.platform,
             token_hash = excluded.token_hash,
             last_seen = excluded.last_seen,
             revoked_at = NULL,
             app_version = excluded.app_version`,
          deviceId,
          machineId,
          hostname,
          platform,
          tokenHash,
          now,
          now,
          appVersion,
        );
        this.bumpCounter({ sql_writes_est: 2 });
        const saved = this.ctx.storage.sql
          .exec(`SELECT device_id FROM devices WHERE machine_id = ?`, machineId)
          .one();
        return { ok: true, device_id: String(saved.device_id) };
      });

      if (!enrolled.ok) {
        return jsonResponse({ error: "ENROLL_FAILED", message: enrolled.error }, 403);
      }

      this.broadcast({
        type: "presence",
        machine_id: machineId,
        hostname,
        platform,
        connected: false,
        enrolled: true,
        server_ts: now,
      });

      return jsonResponse({
        ok: true,
        workspace_id: workspaceId,
        device_id: enrolled.device_id,
        machine_id: machineId,
        device_token: rawToken,
        server_version: SERVICE_VERSION,
      });
    }

    // All remaining endpoints require a valid, non-revoked device bearer token
    const device = await this.authenticateDevice(request);
    if (!device) {
      return jsonResponse({ error: "UNAUTHORIZED", message: "Invalid or revoked device token." }, 401);
    }

    // 3. Authenticated WebSocket Hibernation upgrade (`GET /v1/ws`)
    if (request.headers.get("Upgrade")?.toLowerCase() === "websocket" && path === "/v1/ws") {
      const pair = new WebSocketPair();
      const [client, server] = Object.values(pair);
      const now = nowSec();

      // Ensure 1 live socket per machine (close any prior zombie connection cleanly)
      for (const oldWs of this.ctx.getWebSockets(device.machine_id)) {
        try {
          oldWs.close(4000, "Replaced by newer connection from same machine");
        } catch {
          // ignore
        }
      }

      this.ctx.acceptWebSocket(server, [device.machine_id, device.device_id]);
      const attachment: WebSocketSessionAttachment = {
        machineId: device.machine_id,
        deviceId: device.device_id,
        hostname: request.headers.get("X-Claude-Hub-Hostname") || device.hostname,
        platform: request.headers.get("X-Claude-Hub-Platform") || device.platform,
        appVersion: request.headers.get("X-Claude-Hub-Version") || device.app_version,
        connectedAt: now,
        lastSeq: 0,
      };
      server.serializeAttachment(attachment);

      this.ctx.storage.sql.exec(
        `UPDATE devices SET hostname = ?, platform = ?, app_version = ?, last_seen = ? WHERE device_id = ?`,
        attachment.hostname,
        attachment.platform,
        attachment.appVersion,
        now,
        device.device_id,
      );
      this.bumpCounter({ sql_writes_est: 1 });

      this.broadcast(
        {
          type: "presence",
          machine_id: attachment.machineId,
          hostname: attachment.hostname,
          platform: attachment.platform,
          connected: true,
          server_ts: now,
        },
        server,
      );

      return new Response(null, { status: 101, webSocket: client });
    }

    // 4. Create single-use invite code (`POST /v1/devices/invite`)
    if (request.method === "POST" && path === "/v1/devices/invite") {
      const body = (await request.json().catch(() => ({}))) as Record<string, unknown>;
      const ttlMin = Math.max(1, Math.min(60, Number(body.ttl_minutes || 15)));
      const now = nowSec();
      const code = randomToken("chi_", 16);
      const codeHash = await sha256Hex(code);
      this.ctx.storage.sql.exec(
        `INSERT INTO invites(code_hash, created_by, created_at, expires_at) VALUES(?, ?, ?, ?)`,
        codeHash,
        device.machine_id,
        now,
        now + ttlMin * 60,
      );
      this.bumpCounter({ sql_writes_est: 1 });
      return jsonResponse({
        ok: true,
        invite_code: code,
        workspace_id: workspaceId,
        expires_at: now + ttlMin * 60,
        ttl_minutes: ttlMin,
      });
    }

    // 5. List devices (`GET /v1/devices`)
    if (request.method === "GET" && path === "/v1/devices") {
      const connected = this.listConnectedMachineIds();
      const rows = this.ctx.storage.sql
        .exec(
          `SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version
           FROM devices ORDER BY enrolled_at ASC`,
        )
        .toArray()
        .map((d) => ({
          ...d,
          connected: connected.has(String(d.machine_id)) && !d.revoked_at,
        }));
      return jsonResponse({ ok: true, workspace_id: workspaceId, devices: rows });
    }

    // 6. Revoke a device immediately (`POST /v1/devices/<id>/revoke`)
    const revMatch = /^\/v1\/devices\/([^/]+)\/revoke$/.exec(path);
    if (request.method === "POST" && revMatch) {
      const target = decodeURIComponent(revMatch[1]);
      const now = nowSec();
      const found = this.ctx.storage.sql
        .exec(
          `SELECT device_id, machine_id FROM devices WHERE device_id = ? OR machine_id = ?`,
          target,
          target,
        )
        .toArray();
      if (found.length === 0) {
        return jsonResponse({ error: "NOT_FOUND", message: `Device '${target}' not found.` }, 404);
      }
      const targetDev = String(found[0].device_id);
      const targetMid = String(found[0].machine_id);
      this.ctx.storage.sql.exec(
        `UPDATE devices SET revoked_at = ? WHERE device_id = ?`,
        now,
        targetDev,
      );
      this.ctx.storage.sql.exec(
        `UPDATE reservations SET state = 'released', expires_at = ? WHERE machine_id = ? AND state = 'active'`,
        now,
        targetMid,
      );
      this.bumpCounter({ sql_writes_est: 2 });
      for (const ws of this.ctx.getWebSockets(targetDev)) {
        try {
          ws.close(4003, "Device revoked");
        } catch {
          // ignore
        }
      }
      this.broadcast({
        type: "presence",
        machine_id: targetMid,
        connected: false,
        revoked: true,
        server_ts: now,
      });
      return jsonResponse({ ok: true, revoked_device_id: targetDev, machine_id: targetMid });
    }

    // 7. Metrics (`GET /v1/metrics`)
    if (request.method === "GET" && path === "/v1/metrics") {
      return jsonResponse(this.buildMetrics());
    }

    // 8. Authenticated HTTPS RPC fallback (`POST /v1/rpc`)
    if (request.method === "POST" && path === "/v1/rpc") {
      if (!this.checkRateLimit(device.machine_id)) {
        return jsonResponse({ error: "RATE_LIMITED", message: "Device rate limit exceeded." }, 429);
      }
      const body = (await request.json().catch(() => null)) as Record<string, unknown> | null;
      if (!body || typeof body.action !== "string") {
        return jsonResponse({ error: "BAD_REQUEST", message: "Missing RPC action." }, 400);
      }
      try {
        return jsonResponse(this.dispatchRpc(device.machine_id, body));
      } catch (err) {
        if (err instanceof FirewallViolationError) {
          return jsonResponse({ error: err.code, message: err.message }, 400);
        }
        return jsonResponse(
          { error: "RPC_ERROR", message: err instanceof Error ? err.message : String(err) },
          500,
        );
      }
    }

    // 9. Credential-free workspace backup export (`GET /v1/backup`)
    if (request.method === "GET" && path === "/v1/backup") {
      return jsonResponse({
        kind: "claude_hub_cloud_backup",
        version: SERVICE_VERSION,
        workspace_id: workspaceId,
        exported_at: nowSec(),
        snapshot: this.buildSnapshot(nowSec()),
      });
    }

    return jsonResponse({ error: "NOT_FOUND", message: `Unknown path ${path}` }, 404);
  }

  private dispatchRpc(
    machineId: string,
    msg: Record<string, unknown>,
    senderWs?: WebSocket,
  ): Record<string, unknown> {
    const action = String(msg.action || msg.type || "");
    const now = nowSec();

    if (action === "hello" || action === "snapshot") {
      const lastSeq = Number(msg.last_seq || 0);
      const minRetained = Number(this.getMeta("min_retained_seq") || "0");
      const headSeq = this.getHeadSeq();

      if (action === "hello" && lastSeq > 0 && lastSeq >= minRetained && headSeq - lastSeq <= 1000) {
        const missed = this.ctx.storage.sql
          .exec(
            `SELECT seq, op_id, event_type, urgency, machine_id, global_account_id, payload_json, server_ts
             FROM event_log WHERE seq > ? ORDER BY seq ASC LIMIT 1000`,
            lastSeq,
          )
          .toArray()
          .map((r) => ({
            seq: Number(r.seq),
            op_id: String(r.op_id),
            event_type: String(r.event_type),
            urgency: String(r.urgency),
            machine_id: String(r.machine_id),
            global_account_id: r.global_account_id ? String(r.global_account_id) : null,
            payload: JSON.parse(String(r.payload_json)),
            server_ts: Number(r.server_ts),
          }));
        const connected = this.listConnectedMachineIds();
        const devices = this.ctx.storage.sql
          .exec(
            `SELECT device_id, machine_id, hostname, platform, enrolled_at, last_seen, revoked_at, app_version
             FROM devices ORDER BY enrolled_at ASC`,
          )
          .toArray()
          .map((d) => ({
            ...d,
            connected: connected.has(String(d.machine_id)) && !d.revoked_at,
          }));
        return {
          type: "catchup",
          head_seq: headSeq,
          server_ts: now,
          events: missed,
          devices,
        };
      }
      return {
        type: "snapshot",
        ...this.buildSnapshot(now),
      };
    }

    if (action === "push_events") {
      const events = Array.isArray(msg.events) ? (msg.events as OutboxEvent[]) : [];
      if (events.length > 200) {
        return { type: "error", error: "BATCH_TOO_LARGE", message: "Max 200 events per batch." };
      }
      const res = this.ingestEvents(machineId, events);
      if (res.broadcastEvents.length > 0) {
        this.broadcast(
          {
            type: "events",
            head_seq: res.headSeq,
            server_ts: res.serverTs,
            events: res.broadcastEvents,
          },
          senderWs,
        );
      }
      return {
        type: "ack",
        acked_op_ids: res.ackedOpIds,
        rejected: res.rejected,
        head_seq: res.headSeq,
        server_ts: res.serverTs,
      };
    }

    if (action === "reserve") {
      const res = this.handleReserve(machineId, msg as unknown as ReserveRequest);
      if (res.broadcastEvent) {
        this.broadcast(
          {
            type: "events",
            head_seq: this.getHeadSeq(),
            server_ts: now,
            events: [res.broadcastEvent],
          },
          senderWs,
        );
      }
      return {
        type: "reserve_result",
        granted: res.granted,
        reservation: res.reservation ?? null,
        selected_local_profile: res.selected_local_profile ?? null,
        reason: res.reason,
        earliest_ready_at: res.earliest_ready_at,
        evaluations: res.evaluations,
        server_ts: now,
      };
    }

    if (action === "renew") {
      const res = this.handleRenew(
        machineId,
        String(msg.reservation_id || ""),
        Number(msg.fencing_token || 0),
        Number(msg.ttl_s || 45),
      );
      return { type: "renew_result", ...res, server_ts: now };
    }

    if (action === "release") {
      const res = this.handleRelease(
        machineId,
        String(msg.reservation_id || ""),
        msg.fencing_token !== undefined ? Number(msg.fencing_token) : undefined,
      );
      if (res.broadcastEvent) {
        this.broadcast(
          {
            type: "events",
            head_seq: this.getHeadSeq(),
            server_ts: now,
            events: [res.broadcastEvent],
          },
          senderWs,
        );
      }
      return { type: "release_result", ok: res.ok, server_ts: now };
    }

    if (action === "metrics") {
      return { type: "metrics_result", metrics: this.buildMetrics() };
    }

    if (action === "compact_now") {
      const days = msg.retention_days !== undefined ? Number(msg.retention_days) : DEFAULT_RAW_MSG_RETENTION_DAYS;
      const stats = this.compactOldData(days);
      return { type: "compact_result", ok: true, ...stats };
    }

    return { type: "error", error: "UNKNOWN_ACTION", message: `Unsupported action: ${action}` };
  }

  // -------------------------------------------------------------------------
  // WebSocket Hibernation Handlers
  // -------------------------------------------------------------------------

  async webSocketMessage(ws: WebSocket, message: string | ArrayBuffer): Promise<void> {
    const att = ws.deserializeAttachment() as WebSocketSessionAttachment | null;
    if (!att?.machineId) {
      ws.close(4001, "Missing session attachment");
      return;
    }

    // Re-check revocation on wake from hibernation
    const devRow = this.ctx.storage.sql
      .exec(`SELECT revoked_at FROM devices WHERE device_id = ?`, att.deviceId)
      .toArray();
    if (devRow.length === 0 || devRow[0].revoked_at !== null) {
      ws.close(4003, "Device revoked");
      return;
    }

    this.bumpCounter({ ws_msgs_in: 1 });

    if (!this.checkRateLimit(att.machineId)) {
      ws.send(JSON.stringify({ type: "error", error: "RATE_LIMITED", message: "Slow down." }));
      return;
    }

    const rawText = typeof message === "string" ? message : new TextDecoder().decode(message);
    if (rawText.length > 512 * 1024) {
      ws.send(JSON.stringify({ type: "error", error: "FRAME_TOO_LARGE" }));
      return;
    }

    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(rawText) as Record<string, unknown>;
    } catch {
      ws.send(JSON.stringify({ type: "error", error: "INVALID_JSON" }));
      return;
    }

    const reqId = typeof parsed.req_id === "string" ? parsed.req_id : undefined;
    try {
      const reply = this.dispatchRpc(att.machineId, parsed, ws);
      if (reqId) reply.req_id = reqId;
      ws.send(JSON.stringify(reply));
      this.bumpCounter({ ws_msgs_out: 1 });
    } catch (err) {
      const errCode = err instanceof FirewallViolationError ? err.code : "INTERNAL_ERROR";
      const errMsg = err instanceof Error ? err.message : String(err);
      ws.send(JSON.stringify({ type: "error", req_id: reqId, error: errCode, message: errMsg }));
      this.bumpCounter({ ws_msgs_out: 1 });
    }
  }

  async webSocketClose(ws: WebSocket, code: number, reason: string, _wasClean: boolean): Promise<void> {
    const att = ws.deserializeAttachment() as WebSocketSessionAttachment | null;
    try {
      ws.close(code, reason);
    } catch {
      // ignore
    }
    if (att?.machineId) {
      const now = nowSec();
      this.ctx.storage.sql.exec(
        `UPDATE devices SET last_seen = ? WHERE machine_id = ?`,
        now,
        att.machineId,
      );
      this.broadcast(
        {
          type: "presence",
          machine_id: att.machineId,
          hostname: att.hostname,
          platform: att.platform,
          connected: false,
          server_ts: now,
        },
        ws,
      );
    }
  }

  async webSocketError(ws: WebSocket, _error: unknown): Promise<void> {
    try {
      ws.close(1006, "WebSocket error");
    } catch {
      // ignore
    }
  }
}
