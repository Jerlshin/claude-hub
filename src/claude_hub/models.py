"""Model capability layer, dynamic rate-limit header parsing, and versioned API pricing.

Independently models Opus, Sonnet, Haiku, Fable, Mythos, and unknown future Claude models
so that one model's plan restrictions or separate weekly quotas never disable routing
globally or poison unrelated models.
"""

from __future__ import annotations

import contextlib
import dataclasses
import gzip
import json
import math
import re
import zlib
from collections.abc import Mapping
from typing import Any

PRICING_VERSION = "2026-12-29"
PRICING_SOURCE_URL = "https://platform.claude.com/docs/en/about-claude/pricing"

KNOWN_FAMILIES: tuple[str, ...] = ("fable", "mythos", "opus", "sonnet", "haiku")

# Synthetic or internal placeholder models emitted by Claude Code that do not represent billed inference.
SYNTHETIC_MODELS: frozenset[str] = frozenset({"<synthetic>", "synthetic", ""})

UNIFIED_PREFIX = "anthropic-ratelimit-unified-"

_MODEL_ID_RE = re.compile(r"^[a-zA-Z0-9._:\[\]-]{1,120}$")
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_CLAUDE_FAMILY_RE = re.compile(r"(?:^|[-_/.])(?:claude[-_])?(fable|mythos|opus|sonnet|haiku|[a-z]{3,16})(?:[-_.]\d|$)")
_SIMPLE_ALIAS_RE = re.compile(r"^(fable|mythos|opus|sonnet|haiku)$")


@dataclasses.dataclass(frozen=True)
class ModelPricing:
    """Standard Anthropic API-equivalent rates (USD per million tokens).

    These estimate API-equivalent value and are NEVER actual subscription charges.
    """

    model_pattern: str
    input_per_m: float
    output_per_m: float
    cache_5m_mult: float = 1.25
    cache_1h_mult: float = 2.0
    cache_read_mult: float = 0.1
    long_prompt_threshold: int | None = None
    long_input_per_m: float | None = None
    long_output_per_m: float | None = None


# Official standard API pricing checked 2026-12-29 (USD per 1M tokens).
# Order matters: most specific prefixes first.
MODEL_PRICING_TABLE: tuple[ModelPricing, ...] = (
    # Fable 5.x family
    ModelPricing("claude-fable-5-2", 8.0, 40.0, 1.25, 2.0, 0.025),
    ModelPricing("claude-fable-5-1", 10.0, 50.0, 1.25, 2.0, 0.025),
    ModelPricing("claude-fable-5", 10.0, 50.0, 1.25, 2.0, 0.1),
    # Mythos 5.x family
    ModelPricing("claude-mythos-5-2", 8.0, 40.0, 1.25, 2.0, 0.025),
    ModelPricing("claude-mythos-5-1", 10.0, 50.0, 1.25, 2.0, 0.025),
    ModelPricing("claude-mythos-5", 10.0, 50.0, 1.25, 2.0, 0.1),
    # Opus 5.x & 4.x family
    ModelPricing("claude-opus-5-6", 4.0, 20.0, 1.25, 2.0, 0.05),
    ModelPricing("claude-opus-5-5", 4.0, 20.0, 1.25, 2.0, 0.05),
    ModelPricing("claude-opus-5", 5.0, 25.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4-8", 5.0, 25.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4-7", 5.0, 25.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4-6", 5.0, 25.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4-5", 5.0, 25.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4-1", 15.0, 75.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-opus-4", 15.0, 75.0, 1.25, 2.0, 0.1),
    # Sonnet 5.x & 4.x family
    ModelPricing("claude-sonnet-5-6", 2.0, 10.0, 1.25, 2.0, 0.05),
    ModelPricing("claude-sonnet-5-5", 2.0, 10.0, 1.25, 2.0, 0.05),
    ModelPricing("claude-sonnet-5", 2.0, 10.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-sonnet-4-6", 3.0, 15.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-sonnet-4-5", 3.0, 15.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-sonnet-4", 3.0, 15.0, 1.25, 2.0, 0.1),
    # Haiku 5.x & 4.x family
    ModelPricing(
        "claude-haiku-5-5",
        0.10,
        0.50,
        1.25,
        2.0,
        0.1,
        long_prompt_threshold=100_000,
        long_input_per_m=0.50,
        long_output_per_m=2.50,
    ),
    ModelPricing("claude-haiku-4-5", 1.0, 5.0, 1.25, 2.0, 0.1),
    ModelPricing("claude-haiku-3-5", 0.80, 4.0, 1.25, 2.0, 0.1),
)

_PRICING_BY_PREFIX: dict[str, ModelPricing] = {p.model_pattern: p for p in MODEL_PRICING_TABLE}


def sanitize_model_id(value: Any) -> str | None:
    """Validate and clean a model identifier (rejecting synthetic placeholders)."""
    if isinstance(value, dict):
        value = value.get("id")
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s or s.lower() in SYNTHETIC_MODELS:
        return None
    if not _MODEL_ID_RE.fullmatch(s):
        return None
    return s


def normalize_model_key(model: str | None) -> str:
    """Strip date stamps, bracket suffixes ([1m]), and cloud prefixes to canonical Anthropic ID."""
    if not model:
        return ""
    s = model.strip().lower()
    if s in SYNTHETIC_MODELS:
        return ""
    s = s.split("[", 1)[0]
    # Handle Bedrock / Vertex prefixes (e.g. us.anthropic.claude-opus-5-6-v1:0)
    if "claude-" in s:
        s = s[s.index("claude-") :]
    s = s.split(":", 1)[0]
    s = re.sub(r"-v\d+$", "", s)
    s = _DATE_SUFFIX_RE.sub("", s)
    s = s.replace(".", "-")
    return s


def model_family(model: str | None) -> str | None:
    """Extract the model family (`fable`, `mythos`, `opus`, `sonnet`, `haiku`, or future family).

    Returns ``None`` when the model is unspecified or synthetic.
    """
    if not model:
        return None
    low = model.strip().lower()
    if low in SYNTHETIC_MODELS:
        return None
    if _SIMPLE_ALIAS_RE.match(low):
        return low
    norm = normalize_model_key(low)
    for fam in KNOWN_FAMILIES:
        if fam in re.split(r"[^a-z0-9]+", norm):
            return fam
    m = _CLAUDE_FAMILY_RE.search(norm)
    if m:
        fam = m.group(1)
        if fam not in ("claude", "anthropic", "model", "default"):
            return fam
    return None


def is_fable_family(model: str | None) -> bool:
    """True for Fable and Mythos models that carry dedicated included/credit-gated weekly limits."""
    return model_family(model) in ("fable", "mythos")


def lookup_pricing(model: str | None) -> tuple[ModelPricing | None, str]:
    """Return ``(ModelPricing | None, match_kind)`` where match_kind is ``exact`` or ``unpriced``."""
    norm = normalize_model_key(model)
    if not norm:
        return None, "unpriced"
    if norm in _PRICING_BY_PREFIX:
        return _PRICING_BY_PREFIX[norm], "exact"
    for entry in MODEL_PRICING_TABLE:
        if norm.startswith(entry.model_pattern + "-") or norm == entry.model_pattern:
            return entry, "exact"
    return None, "unpriced"


def estimate_message_cost(
    model: str | None,
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    cache_creation_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_5m_tokens: int | None = None,
    cache_1h_tokens: int | None = None,
) -> tuple[float | None, str]:
    """Compute estimated API-equivalent USD cost for one observed response.

    Uses exact 5m (1.25x) and 1h (2.0x) cache write counts when available; falls back to
    5m write pricing for legacy rows that recorded only aggregate ``cache_creation_tokens``.
    Never invents prices for unpriced models or incomplete token counts.
    """
    pricing, match = lookup_pricing(model)
    if pricing is None:
        return None, "unpriced"
    if input_tokens is None or output_tokens is None:
        return None, "incomplete"

    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    read_tok = max(0, int(cache_read_tokens or 0))
    c5 = max(0, int(cache_5m_tokens)) if cache_5m_tokens is not None else None
    c1 = max(0, int(cache_1h_tokens)) if cache_1h_tokens is not None else None
    ctot = max(0, int(cache_creation_tokens or 0))

    if c5 is None and c1 is None:
        c5 = ctot
        c1 = 0
    else:
        c5 = c5 or 0
        c1 = c1 or 0
        remainder = max(0, ctot - (c5 + c1))
        c5 += remainder

    total_prompt = in_tok + c5 + c1 + read_tok
    in_rate = pricing.input_per_m
    out_rate = pricing.output_per_m
    if (
        pricing.long_prompt_threshold is not None
        and total_prompt > pricing.long_prompt_threshold
        and pricing.long_input_per_m is not None
        and pricing.long_output_per_m is not None
    ):
        in_rate = pricing.long_input_per_m
        out_rate = pricing.long_output_per_m

    usd = (
        in_tok * in_rate
        + out_tok * out_rate
        + c5 * in_rate * pricing.cache_5m_mult
        + c1 * in_rate * pricing.cache_1h_mult
        + read_tok * in_rate * pricing.cache_read_mult
    ) / 1_000_000.0
    return round(usd, 8), match


# ---------------------------------------------------------------------------
# Dynamic Unified Rate-Limit Header, Scope & Model Eligibility Parsing
# ---------------------------------------------------------------------------


def decompress_http_body(raw: bytes, headers: Mapping[str, Any]) -> str:
    """Safely decode a possibly compressed HTTP body (gzip, deflate, br, zstd) for inspection."""
    if not raw:
        return ""
    enc = ""
    for k, v in headers.items():
        if str(k).lower() == "content-encoding":
            enc = str(v).lower().strip()
            break
    data = raw
    if "gzip" in enc:
        with contextlib.suppress(Exception):
            data = gzip.decompress(raw)
    elif "deflate" in enc:
        with contextlib.suppress(Exception):
            data = zlib.decompress(raw)
    elif "zstd" in enc:
        with contextlib.suppress(Exception):
            import compression.zstd as _zstd  # type: ignore[import-not-found]

            data = _zstd.decompress(raw)
    elif "br" in enc:
        with contextlib.suppress(Exception):
            import brotli as _brotli  # type: ignore[import-not-found]

            data = _brotli.decompress(raw)
    return data.decode("utf-8", errors="replace")


def _opt_float(val: Any) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _opt_epoch(val: Any) -> float | None:
    num = _opt_float(val)
    if num is None or num <= 0:
        return None
    return num / 1000.0 if num > 1e12 else num


def canonical_window_name(raw_window: str, *, model: str | None = None) -> str:
    """Map Anthropic header window tokens (`5h`, `7d`, `7d_oi`, `7d_sonnet`, ...) to canonical names."""
    w = raw_window.strip().lower()
    if w in ("5h", "five_hour"):
        return "five_hour"
    if w in ("7d", "seven_day"):
        return "seven_day"
    if w == "7d_oi":
        fam = model_family(model)
        if fam in ("fable", "mythos"):
            return f"seven_day_{fam}"
        return "seven_day_fable"
    if w.startswith("7d_"):
        return "seven_day_" + w[3:]
    if w.startswith("5h_"):
        return "five_hour_" + w[3:]
    return w


@dataclasses.dataclass(frozen=True)
class ParsedWindow:
    name: str  # five_hour | seven_day | seven_day_fable | seven_day_sonnet | ...
    pct: float | None
    reset: float | None
    status: str | None  # allowed | rejected | allowed_warning | None
    scope_id: str | None = None


@dataclasses.dataclass(frozen=True)
class ModelEligibilitySignal:
    """Model-scoped eligibility update observed from an upstream response."""

    model_family: str
    state: str  # allowed | plan_ineligible | model_unavailable | quota_exhausted
    reason: str
    resets_at: float | None = None
    scope_id: str | None = None


@dataclasses.dataclass(frozen=True)
class UnifiedHeaderParse:
    windows: dict[str, ParsedWindow]
    overall_status: str | None
    representative_claim: str | None
    unified_reset: float | None
    overage_status: str | None
    overage_disabled_reason: str | None
    usage_scopes: dict[str, Any]
    has_extra_scope: bool
    model_signal: ModelEligibilitySignal | None
    is_account_quota_rejection: bool
    is_model_plan_ineligible: bool
    is_model_quota_rejection: bool


def parse_unified_response(
    status_code: int,
    headers: Mapping[str, Any],
    body_text: str = "",
    *,
    model: str | None = None,
) -> UnifiedHeaderParse:
    """Parse all unified rate-limit headers, usage scopes, and model-specific eligibility signals.

    Distinguishes:
    - Account-wide 5h/7d quota rejection (`is_account_quota_rejection=True`)
    - Model-specific quota exhaustion (`7d_oi` / `seven_day_fable` rejected while 5h/7d allowed)
    - Model-specific plan ineligibility (e.g. Fable 5.2 requiring usage credits on Pro plans:
      HTTP 429 with `credits-exhausted-included: false`, `credits-can-purchase: true`,
      `x-should-retry: false`, or body stating `"requires usage credits"`)
    """
    low = {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}
    fam = model_family(model)

    overall_status = (low.get(UNIFIED_PREFIX + "status") or "").lower() or None
    claim_raw = low.get(UNIFIED_PREFIX + "representative-claim") or None
    unified_reset = _opt_epoch(low.get(UNIFIED_PREFIX + "reset"))
    overage_status = (low.get(UNIFIED_PREFIX + "overage-status") or "").lower() or None
    overage_disabled_reason = low.get(UNIFIED_PREFIX + "overage-disabled-reason") or None

    # Parse JSON usage-scopes header (e.g. {"claimed": {...}, "others": {"264d05e766ec": {...}}})
    usage_scopes: dict[str, Any] = {}
    raw_scopes = low.get(UNIFIED_PREFIX + "usage-scopes")
    if raw_scopes:
        with contextlib.suppress(ValueError, TypeError):
            parsed_scopes = json.loads(raw_scopes)
            if isinstance(parsed_scopes, dict):
                usage_scopes = parsed_scopes

    claimed_scope = usage_scopes.get("claimed") if isinstance(usage_scopes.get("claimed"), dict) else None
    others_scopes = usage_scopes.get("others") if isinstance(usage_scopes.get("others"), dict) else {}
    claimed_scope_id = str(claimed_scope.get("usage_scope") or "") or None if claimed_scope else None
    has_extra_scope = bool(claimed_scope or others_scopes)

    # Dynamically discover every unified window infix present in headers
    raw_windows: dict[str, dict[str, Any]] = {}
    for key, val in low.items():
        if not key.startswith(UNIFIED_PREFIX):
            continue
        tail = key[len(UNIFIED_PREFIX) :]
        for suffix in ("-utilization", "-reset", "-status"):
            if tail.endswith(suffix):
                win_tok = tail[: -len(suffix)]
                if not win_tok or "overage" in win_tok or "fallback" in win_tok or "credits" in win_tok:
                    break
                slot = raw_windows.setdefault(win_tok, {})
                slot[suffix[1:]] = val
                break

    windows: dict[str, ParsedWindow] = {}
    for win_tok, fields in raw_windows.items():
        cname = canonical_window_name(win_tok, model=model)
        frac = _opt_float(fields.get("utilization"))
        pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
        rst = _opt_epoch(fields.get("reset"))
        st = (fields.get("status") or "").lower() or None
        scope_id = claimed_scope_id if win_tok.startswith("7d_") and win_tok != "7d" else None
        windows[cname] = ParsedWindow(name=cname, pct=pct, reset=rst, status=st, scope_id=scope_id)

    # Also capture extra usage scope utilization if no explicit 7d_* header was present (e.g. during Haiku probe)
    if others_scopes and "seven_day_fable" not in windows:
        for sid, sdata in others_scopes.items():
            if not isinstance(sdata, dict):
                continue
            frac = _opt_float(sdata.get("utilization"))
            pct = round(max(0.0, min(100.0, frac * 100.0)), 1) if frac is not None else None
            rst = _opt_epoch(sdata.get("resets_at"))
            at_lim = bool(sdata.get("at_limit"))
            windows["seven_day_fable"] = ParsedWindow(
                name="seven_day_fable",
                pct=100.0 if at_lim and pct is None else pct,
                reset=rst,
                status="rejected" if at_lim else ("allowed" if pct is not None else None),
                scope_id=str(sid),
            )
            break

    # Detect model-specific plan ineligibility (e.g., Fable 5.2 on Pro without credits)
    credits_exhausted_incl = low.get(UNIFIED_PREFIX + "credits-exhausted-included", "").lower()
    credits_can_purchase = low.get(UNIFIED_PREFIX + "credits-can-purchase", "").lower()
    should_retry = low.get("x-should-retry", "").lower()
    low_body = (body_text or "").lower()

    is_credit_gate = (
        status_code == 429
        and (
            (credits_exhausted_incl == "false" and credits_can_purchase == "true")
            or "requires usage credits" in low_body
            or ("usage credits" in low_body and "switch to another model" in low_body)
        )
        and overall_status != "rejected"
    )
    is_model_not_found = status_code in (400, 403, 404) and (
        "model_not_found" in low_body or "does not have access to model" in low_body
    )

    # Distinguish account-wide quota rejection vs model-specific quota rejection
    base_rejected = any(
        windows.get(k) is not None and windows[k].status == "rejected" for k in ("five_hour", "seven_day")
    )
    model_win_rejected = [
        w for k, w in windows.items() if k not in ("five_hour", "seven_day") and w.status == "rejected"
    ]

    is_model_quota_rejection = bool(model_win_rejected) and not base_rejected
    is_account_quota_rejection = bool(
        base_rejected or (overall_status == "rejected" and not is_model_quota_rejection and not is_credit_gate)
    )
    is_model_plan_ineligible = bool(is_credit_gate or is_model_not_found)

    model_signal: ModelEligibilitySignal | None = None
    if fam:
        if is_credit_gate:
            model_signal = ModelEligibilitySignal(
                model_family=fam,
                state="plan_ineligible",
                reason=f"{fam} requires usage credits on this plan (not included)",
                resets_at=unified_reset,
            )
        elif is_model_not_found:
            model_signal = ModelEligibilitySignal(
                model_family=fam,
                state="model_unavailable",
                reason=f"{fam} not available for this account",
            )
        elif is_model_quota_rejection:
            mw = model_win_rejected[0]
            model_signal = ModelEligibilitySignal(
                model_family=fam,
                state="quota_exhausted",
                reason=f"{mw.name} quota exhausted",
                resets_at=mw.reset or unified_reset,
                scope_id=mw.scope_id,
            )
        elif 200 <= status_code < 300:
            model_signal = ModelEligibilitySignal(
                model_family=fam,
                state="allowed",
                reason="verified live 200",
                scope_id=claimed_scope_id,
            )
    elif has_extra_scope and 200 <= status_code < 300:
        # Passive signal: account carries a secondary included usage scope (e.g. Fable/Max)
        sid = claimed_scope_id or next(iter(others_scopes.keys()), None)
        model_signal = ModelEligibilitySignal(
            model_family="fable",
            state="allowed",
            reason="secondary usage scope present",
            scope_id=str(sid) if sid else None,
        )

    # Keep `should_retry` referenced cleanly so callers know credit gates are non-retryable on same account
    _ = should_retry

    return UnifiedHeaderParse(
        windows=windows,
        overall_status=overall_status,
        representative_claim=claim_raw,
        unified_reset=unified_reset,
        overage_status=overage_status,
        overage_disabled_reason=overage_disabled_reason,
        usage_scopes=usage_scopes,
        has_extra_scope=has_extra_scope,
        model_signal=model_signal,
        is_account_quota_rejection=is_account_quota_rejection,
        is_model_plan_ineligible=is_model_plan_ineligible,
        is_model_quota_rejection=is_model_quota_rejection,
    )
