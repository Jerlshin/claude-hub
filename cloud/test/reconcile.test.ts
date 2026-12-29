import { describe, expect, it } from "vitest";
import { assertPayloadClean, FirewallViolationError } from "../src/firewall";
import {
  computeResetGeneration,
  evaluateCandidatesForReservation,
  reconcileQuotaWindow,
} from "../src/reconcile";
import type { ActiveReservation, QuotaWindowRecord, ReservationCandidate } from "../src/types";

describe("firewall", () => {
  it("accepts clean operational metadata", () => {
    expect(() =>
      assertPayloadClean({
        global_account_id: "acct_v1_abcdef0123456789",
        window_name: "seven_day",
        pct: 85.0,
        project_hash: "repo-alpha",
      }),
    ).not.toThrow();
  });

  it("blocks forbidden secret keys, Anthropic tokens, raw prompts, and absolute paths", () => {
    expect(() => assertPayloadClean({ oauth_token: "abc" })).toThrow(FirewallViolationError);
    expect(() => assertPayloadClean({ prompt: "hello" })).toThrow(FirewallViolationError);
    expect(() => assertPayloadClean({ pid: 12345 })).toThrow(FirewallViolationError);
    expect(() =>
      assertPayloadClean({ note: "sk-ant-oat01-ABCDEFGH1234567890" }),
    ).toThrow(FirewallViolationError);
    expect(() =>
      assertPayloadClean({ project_hash: "/home/alice/secret/repo" }),
    ).toThrow(FirewallViolationError);
    expect(() =>
      assertPayloadClean({ project_hash: "/" + "Users/alice/secret/repo" }),
    ).toThrow(FirewallViolationError);
  });
});

describe("reconcileQuotaWindow", () => {
  const t0 = 1_800_000_000;
  const resetA = t0 + 3 * 86400;

  it("reconciles Windows 80% + MacBook 85% to 85% (never 165%)", () => {
    const r1 = reconcileQuotaWindow(
      null,
      {
        global_account_id: "acct_1",
        window_name: "seven_day",
        pct: 80,
        resets_at: resetA,
        status: "allowed",
        observed_at: t0,
        source_machine: "win-1",
      },
      t0,
    );
    expect(r1.accepted).toBe(true);
    expect(r1.window.pct).toBe(80);

    const r2 = reconcileQuotaWindow(
      r1.window,
      {
        global_account_id: "acct_1",
        window_name: "seven_day",
        pct: 85,
        resets_at: resetA + 2, // minor 2s jitter -> same reset generation
        status: "allowed",
        observed_at: t0 + 10,
        source_machine: "mac-1",
      },
      t0 + 10,
    );
    expect(r2.accepted).toBe(true);
    expect(r2.window.pct).toBe(85);
    expect(r2.significantChange).toBe(true);
  });

  it("rejects out-of-order older observations and protects active exhaustion", () => {
    const exhausted: QuotaWindowRecord = {
      global_account_id: "acct_1",
      window_name: "five_hour",
      scope_id: "",
      pct: 100,
      resets_at: t0 + 3600,
      reset_generation: computeResetGeneration(t0 + 3600),
      status: "rejected",
      observed_at: t0 + 50,
      confidence: 1.0,
      burn_rate: null,
      source_machine: "mac-1",
      version: 2,
    };

    // Older out-of-order report from Windows must NOT overwrite 100% rejected
    const stale = reconcileQuotaWindow(
      exhausted,
      {
        global_account_id: "acct_1",
        window_name: "five_hour",
        pct: 88,
        resets_at: t0 + 3600,
        status: "allowed",
        observed_at: t0 + 20,
        source_machine: "win-1",
      },
      t0 + 60,
    );
    expect(stale.accepted).toBe(false);
    expect(stale.window.status).toBe("rejected");

    // Genuine new reset generation (+5h later) DOES reset cleanly
    const rolled = reconcileQuotaWindow(
      exhausted,
      {
        global_account_id: "acct_1",
        window_name: "five_hour",
        pct: 2,
        resets_at: t0 + 3600 + 5 * 3600,
        status: "allowed",
        observed_at: t0 + 3700,
        source_machine: "win-1",
      },
      t0 + 3700,
    );
    expect(rolled.accepted).toBe(true);
    expect(rolled.window.pct).toBe(2);
    expect(rolled.window.status).toBe("allowed");
  });

  it("clamps forward clock skew and takes conservative max on simultaneous reports", () => {
    const w1 = reconcileQuotaWindow(
      null,
      {
        global_account_id: "acct_1",
        window_name: "five_hour",
        pct: 60,
        resets_at: t0 + 7200,
        status: "allowed",
        observed_at: t0 + 9999, // rogue future clock
        source_machine: "bad-clock",
      },
      t0,
    );
    expect(w1.window.observed_at).toBe(t0 + 60);

    const w2 = reconcileQuotaWindow(
      w1.window,
      {
        global_account_id: "acct_1",
        window_name: "five_hour",
        pct: 72,
        resets_at: t0 + 7200,
        status: "allowed",
        observed_at: t0 + 55,
        source_machine: "mac-1",
      },
      t0 + 55,
    );
    expect(w2.accepted).toBe(true);
    expect(w2.window.pct).toBe(72);
  });
});

describe("evaluateCandidatesForReservation", () => {
  const now = 1_800_000_000;
  const candidates: ReservationCandidate[] = [
    {
      global_account_id: "acct_a",
      local_profile: "work",
      score: 120,
      base_threshold: 96,
      dynamic_margin: true,
      priority: 1,
    },
    {
      global_account_id: "acct_b",
      local_profile: "backup",
      score: 90,
      base_threshold: 96,
      dynamic_margin: true,
      priority: 2,
    },
  ];

  it("prevents conflicting concurrent allocation when remaining headroom is consumed by active reservation", () => {
    const wins = new Map<string, QuotaWindowRecord[]>([
      [
        "acct_a",
        [
          {
            global_account_id: "acct_a",
            window_name: "five_hour",
            scope_id: "",
            pct: 91,
            resets_at: now + 3600,
            reset_generation: computeResetGeneration(now + 3600),
            status: "allowed",
            observed_at: now,
            confidence: 1,
            burn_rate: null,
            source_machine: "win-1",
            version: 1,
          },
        ],
      ],
      [
        "acct_b",
        [
          {
            global_account_id: "acct_b",
            window_name: "five_hour",
            scope_id: "",
            pct: 20,
            resets_at: now + 7200,
            reset_generation: computeResetGeneration(now + 7200),
            status: "allowed",
            observed_at: now,
            confidence: 1,
            burn_rate: null,
            source_machine: "mac-1",
            version: 1,
          },
        ],
      ],
    ]);

    // Machine 1 holds an active reservation on acct_a consuming 3% + 2.5% concurrency -> 91 + 5.5 + 3 = 99.5% >= 96%
    const active: ActiveReservation[] = [
      {
        reservation_id: "res_1",
        idempotency_key: "k1",
        global_account_id: "acct_a",
        machine_id: "mac-1",
        session_id: "s1",
        model: "claude-opus-5-6",
        estimated_cost_pct: 3.0,
        fencing_token: 1,
        state: "active",
        created_at: now - 5,
        renewed_at: now - 5,
        expires_at: now + 40,
      },
    ];

    const res = evaluateCandidatesForReservation(
      candidates,
      wins,
      new Map(),
      active,
      "claude-opus-5-6",
      3.0,
      now,
    );
    expect(res.selected?.candidate.global_account_id).toBe("acct_b");
    expect(res.evaluations.find((e) => e.candidate.global_account_id === "acct_a")?.eligible).toBe(
      false,
    );
  });

  it("isolates Fable plan ineligibility without blocking Opus", () => {
    const caps = new Map([
      [
        "acct_a:fable",
        {
          global_account_id: "acct_a",
          model_family: "fable",
          state: "plan_ineligible",
          reason: "requires credits",
          resets_at: null,
        },
      ],
    ]);

    const resFable = evaluateCandidatesForReservation(
      candidates,
      new Map(),
      caps,
      [],
      "claude-fable-5-2",
      3.0,
      now,
    );
    expect(resFable.selected?.candidate.global_account_id).toBe("acct_b");

    const resOpus = evaluateCandidatesForReservation(
      candidates,
      new Map(),
      caps,
      [],
      "claude-opus-5-6",
      3.0,
      now,
    );
    expect(resOpus.selected?.candidate.global_account_id).toBe("acct_a");
  });
});
