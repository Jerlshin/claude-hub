/**
 * Shared protocol and storage types for the Claude Hub v1.1.0 Cloudflare Durable Object coordinator.
 * Strictly metadata and operational telemetry only — never credentials, prompts, or project files.
 */

export interface Env {
  HUB_COORDINATOR: DurableObjectNamespace;
  /** Set via `wrangler secret put HUB_BOOTSTRAP_SECRET` — never committed to git. */
  HUB_BOOTSTRAP_SECRET?: string;
}

export interface WebSocketSessionAttachment {
  machineId: string;
  deviceId: string;
  hostname: string;
  platform: string;
  appVersion: string;
  connectedAt: number;
  lastSeq: number;
}

export interface QuotaWindowRecord {
  global_account_id: string;
  window_name: string;
  scope_id: string;
  pct: number | null;
  resets_at: number | null;
  reset_generation: number;
  status: string | null; // allowed | allowed_warning | rejected
  observed_at: number;
  confidence: number;
  burn_rate: number | null;
  source_machine: string;
  version: number;
}

export interface IncomingQuotaObservation {
  global_account_id: string;
  window_name: string;
  scope_id?: string;
  pct: number | null;
  resets_at?: number | null;
  status?: string | null;
  observed_at: number;
  confidence?: number;
  burn_rate?: number | null;
  source_machine: string;
}

export interface ReservationCandidate {
  global_account_id: string;
  local_profile: string;
  score: number;
  base_threshold: number;
  dynamic_margin: boolean;
  priority: number;
}

export interface ReserveRequest {
  idempotency_key: string;
  machine_id: string;
  session_id?: string | null;
  model?: string | null;
  estimated_cost_pct?: number;
  ttl_s?: number;
  candidates: ReservationCandidate[];
}

export interface ActiveReservation {
  reservation_id: string;
  idempotency_key: string;
  global_account_id: string;
  machine_id: string;
  session_id: string | null;
  model: string | null;
  estimated_cost_pct: number;
  fencing_token: number;
  state: "active" | "released" | "expired";
  created_at: number;
  renewed_at: number;
  expires_at: number;
}

export interface OutboxEvent {
  op_id: string;
  event_type:
    | "account_identity"
    | "profile_auth"
    | "quota_observation"
    | "model_capability"
    | "analytics_message"
    | "analytics_event"
    | "switch_event"
    | "preference";
  urgency: "immediate" | "batched";
  payload: Record<string, unknown>;
  created_at?: number;
}

export interface CloudMetrics {
  service: string;
  version: string;
  workspace_id: string;
  sqlite_bytes: number;
  free_tier_storage_limit_bytes: number;
  active_websockets: number;
  enrolled_devices: number;
  head_seq: number;
  min_retained_seq: number;
  active_reservations: number;
  global_accounts: number;
  raw_messages: number;
  daily_rollup_rows: number;
  today_utc: string;
  today_ws_msgs_in: number;
  today_ws_msgs_out: number;
  today_http_reqs: number;
  today_billable_reqs_est: number;
  today_sql_writes_est: number;
  free_tier_daily_req_limit: number;
  free_tier_daily_sql_write_limit: number;
  last_compaction_at: number | null;
}
