/**
 * Deterministic quota reconciliation & transactional reservation evaluation.
 * Mirrors `src/claude_hub/reconcile.py` exactly so local and cloud state converge identically.
 */

import type {
  ActiveReservation,
  IncomingQuotaObservation,
  QuotaWindowRecord,
  ReservationCandidate,
} from "./types";

/** Maximum allowed forward clock skew from a client observation (seconds). */
export const MAX_FUTURE_SKEW_S = 60;
/** Bucket reset timestamps to 5-minute granularity to absorb minor provider clock jitter. */
export const RESET_GEN_BUCKET_S = 300;
/** Observations within this window are treated as simultaneous (conservative max wins). */
export const SIMULTANEOUS_WINDOW_S = 15;
/** Ignore out-of-order observations older than this lag within the same reset generation. */
export const OUT_OF_ORDER_GRACE_S = 5;

export function computeResetGeneration(resetsAt: number | null | undefined): number {
  if (resetsAt === null || resetsAt === undefined || !Number.isFinite(resetsAt) || resetsAt <= 0) {
    return 0;
  }
  return Math.floor(resetsAt / RESET_GEN_BUCKET_S) * RESET_GEN_BUCKET_S;
}

export interface ReconcileResult {
  accepted: boolean;
  reason: string;
  window: QuotaWindowRecord;
  significantChange: boolean;
}

/**
 * Reconcile an incoming provider quota observation against existing global state.
 *
 * Guarantees:
 * - Never sums percentages across machines (80% + 85% = 85%, never 165%).
 * - Strictly newer provider reset cycles replace prior cycles.
 * - Strictly older reset cycles or stale out-of-order observations are ignored.
 * - Simultaneous reports take conservative max(pct) and preserve `rejected`.
 * - An exhausted window in the current cycle cannot be accidentally reopened by stale data.
 */
export function reconcileQuotaWindow(
  existing: QuotaWindowRecord | null,
  incoming: IncomingQuotaObservation,
  serverNow: number,
): ReconcileResult {
  const clampedObs = Math.min(incoming.observed_at, serverNow + MAX_FUTURE_SKEW_S);
  const scopeId = incoming.scope_id || "";
  const inReset =
    incoming.resets_at !== undefined && incoming.resets_at !== null && Number.isFinite(incoming.resets_at)
      ? incoming.resets_at
      : null;
  const inGen = computeResetGeneration(inReset);
  const inPct =
    incoming.status === "rejected" && (incoming.pct === null || incoming.pct === undefined)
      ? 100.0
      : incoming.pct !== null && incoming.pct !== undefined && Number.isFinite(incoming.pct)
        ? Math.max(0, Math.min(100, incoming.pct))
        : null;
  const inStatus = incoming.status ?? (inPct !== null && inPct >= 100 ? "rejected" : "allowed");
  const inConf =
    incoming.confidence !== undefined && Number.isFinite(incoming.confidence)
      ? Math.max(0.1, Math.min(1.0, incoming.confidence))
      : 1.0;

  if (!existing) {
    const created: QuotaWindowRecord = {
      global_account_id: incoming.global_account_id,
      window_name: incoming.window_name,
      scope_id: scopeId,
      pct: inPct,
      resets_at: inReset,
      reset_generation: inGen,
      status: inStatus,
      observed_at: clampedObs,
      confidence: inConf,
      burn_rate: incoming.burn_rate ?? null,
      source_machine: incoming.source_machine,
      version: 1,
    };
    return {
      accepted: true,
      reason: "initial_observation",
      window: created,
      significantChange: inStatus === "rejected" || (inPct !== null && inPct >= 80),
    };
  }

  const exGen = existing.reset_generation || computeResetGeneration(existing.resets_at);

  // 1. Strictly newer reset generation (provider window genuinely rolled over)
  if (inGen > 0 && exGen > 0 && inGen > exGen + RESET_GEN_BUCKET_S) {
    if (clampedObs < existing.observed_at - 30) {
      return {
        accepted: false,
        reason: "timestamp_regressed_despite_reset_gen",
        window: existing,
        significantChange: false,
      };
    }
    const next: QuotaWindowRecord = {
      ...existing,
      pct: inPct,
      resets_at: inReset,
      reset_generation: inGen,
      status: inStatus,
      observed_at: clampedObs,
      confidence: inConf,
      burn_rate: incoming.burn_rate ?? null,
      source_machine: incoming.source_machine,
      version: existing.version + 1,
    };
    return {
      accepted: true,
      reason: "new_reset_generation",
      window: next,
      significantChange: true,
    };
  }

  // 2. Strictly older reset generation -> discard stale cycle
  if (inGen > 0 && exGen > 0 && inGen < exGen - RESET_GEN_BUCKET_S) {
    return {
      accepted: false,
      reason: "stale_reset_generation",
      window: existing,
      significantChange: false,
    };
  }

  // 3. Same reset generation (or one side has no reset_at)
  const timeDelta = clampedObs - existing.observed_at;

  // Reject strictly older out-of-order observations
  if (timeDelta < -OUT_OF_ORDER_GRACE_S && existing.pct !== null) {
    return {
      accepted: false,
      reason: "out_of_order_older_observation",
      window: existing,
      significantChange: false,
    };
  }

  // Exhaustion guard: do not reopen an active exhausted window within the same cycle
  const exExhausted =
    (existing.status === "rejected" || (existing.pct !== null && existing.pct >= 100)) &&
    (existing.resets_at === null || existing.resets_at > serverNow);
  if (exExhausted && inStatus !== "rejected" && (inPct === null || inPct < 100)) {
    // Only allow reopening if a significantly fresher verified provider observation shows genuine headroom
    if (!(timeDelta > SIMULTANEOUS_WINDOW_S && inStatus === "allowed" && inPct !== null && inPct < 95)) {
      return {
        accepted: false,
        reason: "exhaustion_guard_same_cycle",
        window: existing,
        significantChange: false,
      };
    }
  }

  // Simultaneous / near-concurrent observations -> conservative max(pct) and preserve rejected
  if (Math.abs(timeDelta) <= SIMULTANEOUS_WINDOW_S) {
    const mergedPct =
      existing.pct === null
        ? inPct
        : inPct === null
          ? existing.pct
          : Math.max(existing.pct, inPct);
    const mergedStatus =
      existing.status === "rejected" || inStatus === "rejected"
        ? "rejected"
        : existing.status === "allowed_warning" || inStatus === "allowed_warning"
          ? "allowed_warning"
          : inStatus;
    const mergedReset =
      inReset !== null && (existing.resets_at === null || inReset > existing.resets_at)
        ? inReset
        : existing.resets_at;
    const pctChanged =
      mergedPct !== existing.pct ||
      mergedStatus !== existing.status ||
      mergedReset !== existing.resets_at;
    if (!pctChanged) {
      return {
        accepted: false,
        reason: "duplicate_simultaneous_no_change",
        window: existing,
        significantChange: false,
      };
    }
    const deltaPct =
      existing.pct !== null && mergedPct !== null ? Math.abs(mergedPct - existing.pct) : 0;
    const next: QuotaWindowRecord = {
      ...existing,
      pct: mergedPct,
      resets_at: mergedReset,
      reset_generation: computeResetGeneration(mergedReset) || exGen,
      status: mergedStatus,
      observed_at: Math.max(existing.observed_at, clampedObs),
      confidence: Math.max(existing.confidence, inConf),
      burn_rate: incoming.burn_rate ?? existing.burn_rate,
      source_machine: incoming.source_machine,
      version: existing.version + 1,
    };
    return {
      accepted: true,
      reason: "simultaneous_conservative_max",
      window: next,
      significantChange: mergedStatus !== existing.status || deltaPct >= 3.0,
    };
  }

  // Strictly newer observation in the same cycle -> accept (supports genuine rolling 5h decay)
  const deltaPct =
    existing.pct !== null && inPct !== null ? Math.abs(inPct - existing.pct) : 0;
  let burnRate = incoming.burn_rate ?? existing.burn_rate;
  if (
    burnRate === null &&
    existing.pct !== null &&
    inPct !== null &&
    inPct > existing.pct &&
    timeDelta >= 30 &&
    timeDelta <= 7200
  ) {
    const inst = ((inPct - existing.pct) / timeDelta) * 3600;
    burnRate = Math.round(Math.min(100, inst) * 100) / 100;
  }

  const next: QuotaWindowRecord = {
    ...existing,
    pct: inPct ?? existing.pct,
    resets_at: inReset ?? existing.resets_at,
    reset_generation: inGen || exGen,
    status: inStatus,
    observed_at: clampedObs,
    confidence: inConf,
    burn_rate: burnRate,
    source_machine: incoming.source_machine,
    version: existing.version + 1,
  };
  return {
    accepted: true,
    reason: "newer_observation",
    window: next,
    significantChange:
      next.status !== existing.status || deltaPct >= 3.0 || (next.pct !== null && next.pct >= 90),
  };
}

export interface ModelCapRecord {
  global_account_id: string;
  model_family: string;
  state: string;
  reason: string;
  resets_at: number | null;
}

export interface CandidateEvaluation {
  candidate: ReservationCandidate;
  eligible: boolean;
  reason: string;
  activeReservations: number;
  reservedCostPct: number;
  effectiveHeadroomPct: number | null;
  adjustedScore: number;
  readyAt: number | null;
}

export function extractModelFamily(model: string | null | undefined): string | null {
  if (!model) return null;
  const low = model.trim().toLowerCase();
  for (const fam of ["fable", "mythos", "opus", "sonnet", "haiku"]) {
    if (low.includes(fam)) return fam;
  }
  return null;
}

/**
 * Evaluate candidate accounts transactionally using global windows, model capabilities,
 * and ALL currently active reservations across all machines.
 */
export function evaluateCandidatesForReservation(
  candidates: ReservationCandidate[],
  windowsByAccount: Map<string, QuotaWindowRecord[]>,
  capsByKey: Map<string, ModelCapRecord>,
  activeReservations: ActiveReservation[],
  model: string | null | undefined,
  estimatedCostPct: number,
  now: number,
): { selected: CandidateEvaluation | null; evaluations: CandidateEvaluation[]; earliestReadyAt: number | null } {
  const fam = extractModelFamily(model);
  const resByAcct = new Map<string, { count: number; costPct: number }>();
  for (const r of activeReservations) {
    if (r.state !== "active" || r.expires_at <= now) continue;
    const prev = resByAcct.get(r.global_account_id) || { count: 0, costPct: 0 };
    prev.count += 1;
    prev.costPct += Math.max(0, r.estimated_cost_pct);
    resByAcct.set(r.global_account_id, prev);
  }

  const evals: CandidateEvaluation[] = [];
  let earliestReadyAt: number | null = null;

  for (const cand of candidates) {
    const wins = windowsByAccount.get(cand.global_account_id) || [];
    const activeInfo = resByAcct.get(cand.global_account_id) || { count: 0, costPct: 0 };
    let blockedReason: string | null = null;
    let blockReset: number | null = null;

    // 1. Model-specific capability check (isolated per model family!)
    if (fam) {
      const cap = capsByKey.get(`${cand.global_account_id}:${fam}`);
      if (cap) {
        if (cap.state === "plan_ineligible" || cap.state === "model_unavailable") {
          blockedReason = cap.reason || `${fam} ${cap.state}`;
        } else if (cap.state === "quota_exhausted" && (cap.resets_at === null || cap.resets_at > now)) {
          blockedReason = cap.reason || `${fam} quota exhausted`;
          blockReset = cap.resets_at;
        }
      }
    }

    // 2. Global quota window + cross-machine active reservation capacity check
    let minHeadroom: number | null = null;
    const concReserve = Math.min(15.0, activeInfo.count * 2.5);
    const totalReservedPct = activeInfo.costPct + Math.max(0, estimatedCostPct);
    const baseCeil = Math.max(50, Math.min(99, cand.base_threshold || 96));

    if (!blockedReason) {
      for (const w of wins) {
        // Apply account-wide windows and matching model-scoped windows only
        const isScoped = w.window_name.startsWith("seven_day_") || w.window_name.startsWith("five_hour_");
        if (isScoped) {
          if (!fam || !w.window_name.includes(fam)) continue;
        }
        // Skip elapsed windows (reset_unconfirmed — not exhausted, not confirmed 0%)
        if (w.resets_at !== null && w.resets_at <= now) {
          continue;
        }
        if (w.status === "rejected" || (w.pct !== null && w.pct >= 100)) {
          blockedReason = `${w.window_name} exhausted (100%)`;
          blockReset = w.resets_at;
          break;
        }
        if (w.pct !== null) {
          const effCeil = Math.max(50, baseCeil - concReserve - totalReservedPct);
          const headroom = effCeil - w.pct;
          if (headroom <= 0) {
            blockedReason = `${w.window_name} at ${Math.round(w.pct)}% + ${Math.round(concReserve + totalReservedPct)}% reserved >= ${baseCeil}%`;
            blockReset = w.resets_at;
            break;
          }
          if (minHeadroom === null || headroom < minHeadroom) {
            minHeadroom = Math.round(headroom * 100) / 100;
          }
        }
      }
    }

    if (blockedReason) {
      if (blockReset !== null && blockReset > now) {
        if (earliestReadyAt === null || blockReset < earliestReadyAt) {
          earliestReadyAt = blockReset;
        }
      }
      evals.push({
        candidate: cand,
        eligible: false,
        reason: blockedReason,
        activeReservations: activeInfo.count,
        reservedCostPct: Math.round(activeInfo.costPct * 100) / 100,
        effectiveHeadroomPct: 0,
        adjustedScore: -1e9,
        readyAt: blockReset,
      });
    } else {
      // Penalize accounts already holding active reservations on other machines
      const adjustedScore =
        Math.round((cand.score - activeInfo.count * 12.0 - activeInfo.costPct * 1.5) * 100) / 100;
      evals.push({
        candidate: cand,
        eligible: true,
        reason:
          activeInfo.count > 0
            ? `eligible (${activeInfo.count} global reservation(s))`
            : "eligible",
        activeReservations: activeInfo.count,
        reservedCostPct: Math.round(activeInfo.costPct * 100) / 100,
        effectiveHeadroomPct: minHeadroom,
        adjustedScore,
        readyAt: null,
      });
    }
  }

  const eligibleList = evals
    .filter((e) => e.eligible)
    .sort((a, b) => {
      if (b.adjustedScore !== a.adjustedScore) return b.adjustedScore - a.adjustedScore;
      return a.candidate.priority - b.candidate.priority;
    });

  return {
    selected: eligibleList[0] ?? null,
    evaluations: evals,
    earliestReadyAt,
  };
}
