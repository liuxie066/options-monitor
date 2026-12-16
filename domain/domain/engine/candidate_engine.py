from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from typing import Any, Literal

from domain.domain.candidate_defaults import default_max_abs_delta, validate_max_abs_delta
from domain.domain.engine.same_symbol_ranking import (
    OPENING_CANDIDATE_NEAR_RETURN_THRESHOLD, rank_same_symbol_candidates, net_delivery_explanation,
    _is_missing,
    _coerce_float,
    _first_float,
    _candidate_tie_break_margin,
    _sell_put_period_return,
    _covered_call_period_return,
    _candidate_period_return,
    _known_low_sort,
    _known_high_sort,
    _sell_put_within_symbol_tie_key,
    _covered_call_within_symbol_tie_key,
    _rank_return_bands,
 )
from domain.domain.fee_calc import estimate_futu_option_sell_fee
from domain.domain.opening_quote_policy import (
    OPTION_IV_MAX_CONSERVATIVE,
    OPTION_IV_MIN_CONSERVATIVE,
    OPTION_SPOT_MAX_SYNC_DRIFT_SECONDS,
    evaluate_option_quote_integrity,
)
from domain.domain.strategy_identity import candidate_ranking_profile
from domain.domain.trade_contract_identity import contract_share_quantity, require_option_multiplier


CANDIDATE_ENGINE_SCHEMA_VERSION = "1.0"
SCHEMA_KIND_CANDIDATE_DECISION = "candidate_decision"
StrategyMode = Literal["put", "call"]
OPENING_CANDIDATE_MIN_ANNUALIZED_RETURN = 0.10
OPENING_CANDIDATE_MIN_NET_PREMIUM_CNY = 50.0
OPENING_CANDIDATE_MIN_IV_RV_RATIO = 1.10
OPENING_CANDIDATE_MIN_IV_MINUS_RV = 0.05
OPENING_CANDIDATE_MAX_SPREAD_RATIO = 0.40
SELL_PUT_NEAR_RETURN_THRESHOLD = OPENING_CANDIDATE_NEAR_RETURN_THRESHOLD
EARNINGS_NEAR_EXPIRY_WINDOW_DAYS = 6
EARNINGS_NEAR_EXPIRY_POLICY_VERSION = "earnings_near_expiry.v1"
SELL_PUT_RANKING_CONTRACT_VERSION = "sell_put_ranking_profile.v2"
SELL_PUT_RANKING_PROFILES = frozenset(
    {
        "without_concentration",
        "current_tie_break",
        "concentration_first",
        "option_market_concentration",
    }
)

STAGE_INPUT_NORMALIZATION = "stage0_input_normalization"
STAGE_HARD_CONSTRAINTS = "stage1_hard_constraints"
STAGE_RETURN_FLOOR = "stage2_return_floor"
STAGE_RISK_FILTER = "stage3_risk_filter"
STAGE_RANKING = "stage4_ranking"

CANDIDATE_STAGE_ORDER: tuple[str, ...] = (
    STAGE_INPUT_NORMALIZATION,
    STAGE_HARD_CONSTRAINTS,
    STAGE_RETURN_FLOOR,
    STAGE_RISK_FILTER,
    STAGE_RANKING,
)

REJECT_INPUT_MISSING = "input_missing"
REJECT_INPUT_INVALID = "input_invalid"
REJECT_CONTRACT_INELIGIBLE = "contract_ineligible"
REJECT_EVIDENCE_UNAVAILABLE = "evidence_unavailable"
REJECT_POLICY_REJECTED = "policy_rejected"
REJECT_HARD_DTE = "hard_dte"
# ``hard_strike`` remains for an unavailable strike or a legacy sealed decision;
# every evaluated strike bound reports its mode, direction and violated bound.
REJECT_HARD_STRIKE = "hard_strike"
REJECT_PUT_STRIKE_BELOW_MIN = "put_strike_below_min"
REJECT_PUT_STRIKE_ABOVE_MAX = "put_strike_above_max"
REJECT_CALL_STRIKE_BELOW_MIN = "call_strike_below_min"
REJECT_CALL_STRIKE_ABOVE_MAX = "call_strike_above_max"
_STRIKE_BOUND_REJECT_REASONS: dict[tuple[str, str], str] = {
    ("put", "min"): REJECT_PUT_STRIKE_BELOW_MIN,
    ("put", "max"): REJECT_PUT_STRIKE_ABOVE_MAX,
    ("call", "min"): REJECT_CALL_STRIKE_BELOW_MIN,
    ("call", "max"): REJECT_CALL_STRIKE_ABOVE_MAX,
}
_STRIKE_CONDITION_REJECT_REASONS: dict[str, tuple[str, ...]] = {
    mode: (
        REJECT_HARD_STRIKE,
        _STRIKE_BOUND_REJECT_REASONS[(mode, "min")],
        _STRIKE_BOUND_REJECT_REASONS[(mode, "max")],
    )
    for mode in ("put", "call")
}
REJECT_HARD_CAPACITY_PUT = "hard_capacity_put"
REJECT_HARD_CAPACITY_CALL = "hard_capacity_call"
REJECT_RETURN_ANNUALIZED = "return_annualized"
REJECT_RETURN_NET_INCOME = "return_net_income"
REJECT_RETURN_NET_PREMIUM_CNY = "return_net_premium_cny"
REJECT_RISK_OPEN_INTEREST = "risk_open_interest"
REJECT_RISK_VOLUME = "risk_volume"
REJECT_RISK_DELTA = "risk_delta"
REJECT_RISK_DELTA_UNAVAILABLE = "risk_delta_unavailable"
_MAX_ABS_DELTA_UNSET = object()

REJECT_RISK_SPREAD = "risk_spread"
REJECT_RISK_IV_RV_RATIO = "risk_iv_rv_ratio"
REJECT_RISK_IV_MINUS_RV = "risk_iv_minus_rv"
REJECT_RISK_EARNINGS_UNAVAILABLE = "risk_earnings_unavailable"
REJECT_RISK_EARNINGS_EVENT = "risk_earnings_event"
REJECT_RISK_EVENT_WARN = "risk_event_warn"
REJECT_RISK_EVENT_REJECT = "risk_event_reject"
REJECT_RISK_INSURANCE_UNDERWRITING = "risk_insurance_underwriting"
REJECT_RISK_SYMBOL_CONCENTRATION_CAP = "risk_symbol_concentration_cap"
REJECT_RISK_TOTAL_SHORT_PUT_CONCENTRATION_CAP = "risk_total_short_put_concentration_cap"
REJECT_RISK_CONCENTRATION_EVIDENCE_UNAVAILABLE = "risk_concentration_evidence_unavailable"

CANDIDATE_REJECT_REASONS: tuple[str, ...] = (
    REJECT_INPUT_MISSING,
    REJECT_INPUT_INVALID,
    REJECT_CONTRACT_INELIGIBLE,
    REJECT_EVIDENCE_UNAVAILABLE,
    REJECT_POLICY_REJECTED,
    REJECT_HARD_DTE,
    REJECT_HARD_STRIKE,
    REJECT_PUT_STRIKE_BELOW_MIN,
    REJECT_PUT_STRIKE_ABOVE_MAX,
    REJECT_CALL_STRIKE_BELOW_MIN,
    REJECT_CALL_STRIKE_ABOVE_MAX,
    REJECT_HARD_CAPACITY_PUT,
    REJECT_HARD_CAPACITY_CALL,
    REJECT_RETURN_ANNUALIZED,
    REJECT_RETURN_NET_INCOME,
    REJECT_RETURN_NET_PREMIUM_CNY,
    REJECT_RISK_OPEN_INTEREST,
    REJECT_RISK_VOLUME,
    REJECT_RISK_SPREAD,
    REJECT_RISK_DELTA,
    REJECT_RISK_DELTA_UNAVAILABLE,
    REJECT_RISK_IV_RV_RATIO,
    REJECT_RISK_IV_MINUS_RV,
    REJECT_RISK_EARNINGS_UNAVAILABLE,
    REJECT_RISK_EARNINGS_EVENT,
    REJECT_RISK_EVENT_WARN,
    REJECT_RISK_EVENT_REJECT,
    REJECT_RISK_INSURANCE_UNDERWRITING,
    REJECT_RISK_SYMBOL_CONCENTRATION_CAP,
    REJECT_RISK_TOTAL_SHORT_PUT_CONCENTRATION_CAP,
    REJECT_RISK_CONCENTRATION_EVIDENCE_UNAVAILABLE,
)

@dataclass(frozen=True)
class CandidateReject:
    stage: str
    reason: str
    message: str = ""
    metric_value: Any = None
    threshold: Any = None

    def to_payload(self) -> dict[str, Any]:
        return normalize_candidate_reject(self)


class CandidateCalculationError(ValueError):
    """Stable fail-closed reason from the canonical candidate calculation."""

    def __init__(
        self,
        reason: str,
        message: str,
        *,
        metric_value: Any = None,
        threshold: Any = None,
    ) -> None:
        super().__init__(message)
        self.reason = str(reason)
        self.message = str(message)
        self.metric_value = metric_value
        self.threshold = threshold

    def to_payload(self) -> dict[str, Any]:
        return {
            "rule": self.reason,
            "message": self.message,
            "metric_value": self.metric_value,
            "threshold": self.threshold,
        }


def classify_earnings_event_date(
    *,
    market_date: str | date,
    expiration: str | date,
    earnings_date: str | date,
) -> dict[str, Any]:
    """Classify one earnings date under the shared date-only opening policy."""

    market_day = _strict_earnings_date(market_date, field="market_date")
    expiration_day = _strict_earnings_date(expiration, field="expiration")
    event_day = _strict_earnings_date(earnings_date, field="earnings_date")
    if expiration_day < market_day:
        raise ValueError("earnings policy expiration precedes market date")

    days_before_expiration = (expiration_day - event_day).days
    pending = event_day >= market_day
    if not pending:
        classification = "historical"
        blocking = False
    elif event_day > expiration_day:
        classification = "after_expiry"
        blocking = False
    elif days_before_expiration <= EARNINGS_NEAR_EXPIRY_WINDOW_DAYS:
        classification = "blocking"
        blocking = True
    else:
        classification = "nonblocking"
        blocking = False
    return {
        "earnings_date": event_day.isoformat(),
        "market_date": market_day.isoformat(),
        "expiration": expiration_day.isoformat(),
        "days_before_expiration": days_before_expiration,
        "pending": pending,
        "classification": classification,
        "blocking": blocking,
    }


def classify_pending_earnings_events(
    events: Iterable[Mapping[str, Any]],
    *,
    market_date: str | date,
    expiration: str | date,
) -> dict[str, list[dict[str, Any]]]:
    """Return canonical pending, blocking, and non-blocking event payloads."""

    pending: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    nonblocking: list[dict[str, Any]] = []
    for raw in events:
        if not isinstance(raw, Mapping):
            raise ValueError("earnings event must be an object")
        classification = classify_earnings_event_date(
            market_date=market_date,
            expiration=expiration,
            earnings_date=raw.get("earnings_date"),
        )
        if classification["classification"] not in {"blocking", "nonblocking"}:
            raise ValueError("candidate earnings event is outside the pending holding period")
        event = dict(raw)
        event.update(
            {
                "earnings_date": classification["earnings_date"],
                "days_before_expiration": classification["days_before_expiration"],
                "classification": classification["classification"],
                "blocking": classification["blocking"],
            }
        )
        pending.append(event)
        if classification["blocking"]:
            blocking.append(event)
        else:
            nonblocking.append(event)

    pending.sort(key=_earnings_event_sort_key)
    blocking.sort(key=_earnings_event_sort_key)
    nonblocking.sort(key=_earnings_event_sort_key)
    return {
        "events": pending,
        "blocking_events": blocking,
        "nonblocking_events": nonblocking,
    }


def _opening_not_ready_reason(status: str) -> str:
    """Classify a non-ready opening contract into the three reject families.

    ``ineligible`` means the contract identity or state is provably not
    applicable; ``data_unavailable`` means required evidence cannot be proven;
    anything else (including market-closed observations) is treated as
    evidence-unavailable rather than a policy rejection.
    """

    if status == "ineligible":
        return REJECT_CONTRACT_INELIGIBLE
    return REJECT_EVIDENCE_UNAVAILABLE


def _parse_decision_time(value: Any) -> datetime | None:
    """Parse a timezone-aware timestamp used for decision-time evidence.

    Decision-time freshness evidence must carry an explicit timezone; naive
    values are rejected rather than guessed against a market clock.
    """

    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _decision_now(value: Any) -> datetime:
    parsed = _parse_decision_time(value) if value is not None else None
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc)


def normalize_strategy_mode(mode: Any) -> StrategyMode:
    mode_norm = str(mode or "").strip().lower()
    if mode_norm not in {"put", "call"}:
        raise ValueError(f"unsupported candidate strategy mode: {mode}")
    return mode_norm  # type: ignore[return-value]






def _first_text(raw: dict[str, Any], *fields: str) -> str:
    """Return the first usable text without evaluating nullable scalars as bools."""

    for field in fields:
        value = raw.get(field)
        if value is None:
            continue
        try:
            text = str(value).strip()
        except Exception:
            continue
        if text and text.lower() not in {"<na>", "nan", "nat", "none"}:
            return text
    return ""


def _required_positive_float(raw: dict[str, Any], field: str) -> float:
    value = _coerce_float(raw.get(field))
    if value is None:
        raise CandidateCalculationError(
            f"{field}_missing_or_invalid",
            f"{field} must be a finite positive number",
            metric_value=raw.get(field),
            threshold="> 0",
        )
    if value <= 0:
        raise CandidateCalculationError(
            f"{field}_non_positive",
            f"{field} must be positive",
            metric_value=value,
            threshold=0,
        )
    return value


def _required_positive_int(raw: dict[str, Any], field: str) -> int:
    value = _required_positive_float(raw, field)
    if field in {"multiplier", "chain_multiplier", "snapshot_multiplier"}:
        try:
            return require_option_multiplier(raw.get(field))
        except ValueError as exc:
            raise CandidateCalculationError(
                f"{field}_not_integer",
                f"{field} must be a positive integer",
                metric_value=raw.get(field),
                threshold="positive integer",
            ) from exc
    integer = int(value)
    if float(integer) != value:
        raise CandidateCalculationError(
            f"{field}_not_integer",
            f"{field} must be a positive integer",
            metric_value=value,
            threshold="positive integer",
        )
    return integer


def _tick_ceiling(value: float, tick: float) -> float:
    value_decimal = Decimal(str(value))
    tick_decimal = Decimal(str(tick))
    units = (value_decimal / tick_decimal).to_integral_value(rounding=ROUND_CEILING)
    return float(units * tick_decimal)


def validate_opening_quote_freshness(
    raw: dict[str, Any],
    *,
    now_utc: Any = None,
    max_snapshot_age_seconds: int = 300,
) -> None:
    """Require a fresh snapshot receipt before relying on any contract outcome."""

    # The 300-second acquisition-freshness window is owned by the decision
    # moment, not the fetch moment: re-evaluate it here against the real
    # decision clock instead of trusting the fetch-time ``ready`` snapshot.
    snapshot_received = _parse_decision_time(raw.get("snapshot_received_at_utc"))
    if snapshot_received is None:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD option snapshot receipt timestamp is missing or invalid",
            metric_value={"snapshot_received_at_utc": raw.get("snapshot_received_at_utc"),
                          "reason_code": "option_snapshot_receipt_missing"},
            threshold="present UTC receipt",
        )
    decision_now = _decision_now(now_utc)
    snapshot_age = (decision_now - snapshot_received).total_seconds()
    if snapshot_age < 0:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD option snapshot receipt is in the future",
            metric_value={"snapshot_age_seconds": snapshot_age, "reason_code": "option_snapshot_receipt_in_future"},
            threshold=">= 0",
        )
    if snapshot_age > int(max_snapshot_age_seconds):
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD option snapshot is stale relative to the decision moment",
            metric_value={"snapshot_age_seconds": snapshot_age, "reason_code": "option_snapshot_stale"},
            threshold=int(max_snapshot_age_seconds),
        )


def validate_opening_contract_evidence(
    raw: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    now_utc: Any = None,
    max_snapshot_age_seconds: int = 300,
    allow_closed_market_reference: bool = False,
    quote_integrity_mode: Literal["v2", "legacy_v1"] = "v2",
) -> dict[str, Any]:
    """Validate sell-side opening evidence with explicit opt-in for closed references."""
    return validate_option_contract_evidence(
        raw, mode=mode, quote_side="sell", now_utc=now_utc,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
        allow_closed_market_reference=allow_closed_market_reference,
        quote_integrity_mode=quote_integrity_mode,
    )


def validate_option_contract_evidence(
    raw: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    quote_side: Literal["buy", "sell"],
    now_utc: Any = None,
    max_snapshot_age_seconds: int = 300,
    allow_closed_market_reference: bool = False,
    quote_integrity_mode: Literal["v2", "legacy_v1"] = "v2",
) -> dict[str, Any]:
    """Validate a standard option observation for the side being estimated."""
    evidence, _ = _validate_option_contract_evidence(
        raw, mode=mode, quote_side=quote_side, now_utc=now_utc,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
        allow_closed_market_reference=allow_closed_market_reference,
        quote_integrity_mode=quote_integrity_mode,
    )
    return evidence


def _validate_option_opening_status(
    raw: dict[str, Any],
    *,
    quote_side: Literal["buy", "sell"],
) -> tuple[str, Any, bool, bool]:
    """Check ordinary status failures, deferring no-bid rejection until freshness."""
    opening_status = _first_text(raw, "opening_contract_status").lower()
    reason_codes = raw.get("opening_contract_reason_codes")
    no_bid_observation = (
        opening_status == "ineligible" and isinstance(reason_codes, (list, tuple))
        and "option_no_current_bid" in reason_codes
    )
    buyback_without_bid = (
        quote_side == "buy"
        and opening_status == "ineligible"
        and isinstance(reason_codes, (list, tuple))
        and set(reason_codes) == {"option_no_current_bid"}
        and _coerce_float(raw.get("bid")) == 0
    )
    if opening_status != "ready" and not buyback_without_bid and not no_bid_observation:
        raise CandidateCalculationError(
            _opening_not_ready_reason(opening_status),
            "normalized OpenD opening contract is not ready",
            metric_value={
                "status": opening_status or None,
                "reason_codes": reason_codes,
            },
            threshold="ready",
        )
    return opening_status, reason_codes, no_bid_observation, buyback_without_bid


def _validate_option_underlier_status(
    raw: dict[str, Any],
    *,
    now_utc: Any,
    allow_closed_market_reference: bool,
) -> dict[str, Any] | None:
    """Require a ready underlier or reverify the explicitly allowed closed reference."""
    underlier_status = _first_text(raw, "underlier_observation_status").lower()
    if not underlier_status:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "normalized OpenD underlier observation status is missing",
            metric_value={
                "status": None,
                "reason_code": raw.get("underlier_observation_reason_code"),
            },
            threshold="ready",
        )
    reference = None
    if allow_closed_market_reference and underlier_status == "market_closed":
        from domain.domain.opening_quote_policy import resolve_closed_market_reference
        provided = raw.get("closed_market_reference")
        try:
            reference = resolve_closed_market_reference(
                observation={"code": raw.get("stock_owner"), "market": raw.get("market"),
                             "last_price": raw.get("spot"), "observed_at_utc": raw.get("spot_observed_at_utc"),
                             "market_state": raw.get("market_state"), "sec_status": raw.get("underlier_sec_status"),
                             "suspension": raw.get("underlier_suspension")},
                calendar=provided["calendar"], now_utc=_decision_now(now_utc),
            )
            if any(provided.get(key) != value for key, value in reference.items()):
                raise ValueError("closed_market_reference_mismatch")
        except (KeyError, TypeError, ValueError) as exc:
            raise CandidateCalculationError(REJECT_EVIDENCE_UNAVAILABLE,
                "closed-market reference evidence is unavailable", metric_value=str(exc),
                threshold="verified latest trading date") from exc
    if underlier_status != "ready" and reference is None:
        raise CandidateCalculationError(
            "opening_underlier_not_ready",
            "normalized OpenD underlier observation is not ready",
            metric_value={
                "status": underlier_status,
                "reason_code": raw.get("underlier_observation_reason_code"),
            },
            threshold="ready",
        )
    return reference


def _validate_option_spot_freshness(
    raw: dict[str, Any],
    *,
    decision_now: datetime,
    reference: dict[str, Any] | None,
) -> datetime:
    """Check source time independently of receipt age, retaining reference exemptions."""
    spot_observed_text = _first_text(raw, "spot_observed_at_utc")
    spot_observed = _parse_decision_time(spot_observed_text)
    if spot_observed is None:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD underlier source timestamp is missing or invalid",
            metric_value={"spot_observed_at_utc": spot_observed_text or None,
                          "reason_code": "underlier_update_time_missing_or_invalid"},
            threshold="present timezone-aware source time",
        )
    spot_age = (decision_now - spot_observed).total_seconds()
    if spot_age < 0:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD underlier source timestamp is in the future",
            metric_value={"spot_age_seconds": spot_age, "reason_code": "underlier_update_time_in_future"},
            threshold=">= 0",
        )
    # Spot source age has its own fixed limit, independent of option receipt age.
    if spot_age > 300 and reference is None:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD underlier quote is stale relative to the decision moment",
            metric_value={"spot_age_seconds": spot_age, "reason_code": "underlier_quote_stale"},
            threshold=300,
        )
    return spot_observed


def _validate_option_identity(raw: dict[str, Any], *, mode_norm: StrategyMode) -> None:
    """Check option type, standard deliverable and owner binding in that order."""
    option_type = _first_text(raw, "option_type").lower()
    if not option_type:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD option type evidence is missing",
            threshold=mode_norm,
        )
    if option_type != mode_norm:
        raise CandidateCalculationError(
            "option_type_mismatch",
            "option type does not match strategy mode",
            metric_value=option_type,
            threshold=mode_norm,
        )
    standard_type = _first_text(raw, "option_standard_type").upper()
    if not standard_type:
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD option standard type evidence is missing",
            threshold="STANDARD",
        )
    if standard_type != "STANDARD":
        raise CandidateCalculationError(
            "option_non_standard",
            "only OpenD STANDARD option contracts are eligible",
            metric_value=raw.get("option_standard_type"),
            threshold="STANDARD",
        )
    if not _first_text(raw, "stock_owner"):
        raise CandidateCalculationError(
            REJECT_EVIDENCE_UNAVAILABLE,
            "OpenD stock_owner binding is required",
            threshold="non-empty",
        )


def _validate_option_bid_ask(
    raw: dict[str, Any], *, quote_side: Literal["buy", "sell"],
) -> tuple[float, float]:
    """Allow zero bid only for buys while requiring a positive, uncrossed ask."""
    if quote_side == "buy" and _coerce_float(raw.get("bid")) == 0:
        bid = 0.0
    else:
        bid = _required_positive_float(raw, "bid")
    ask = _required_positive_float(raw, "ask")
    if ask < bid:
        raise CandidateCalculationError(
            "option_ask_below_bid",
            "ask must be greater than or equal to bid",
            metric_value={"bid": bid, "ask": ask},
            threshold="ask >= bid",
        )
    return bid, ask


def _validate_option_multiplier(raw: dict[str, Any]) -> int:
    """Check all bindings are present before validating and comparing their values."""
    for field in ("multiplier", "chain_multiplier", "snapshot_multiplier"):
        if _is_missing(raw.get(field)):
            raise CandidateCalculationError(
                REJECT_EVIDENCE_UNAVAILABLE,
                f"OpenD {field} binding is missing",
                metric_value={field: raw.get(field)},
                threshold="positive integer",
            )
    multiplier = _required_positive_int(raw, "multiplier")
    chain_multiplier = _required_positive_int(raw, "chain_multiplier")
    snapshot_multiplier = _required_positive_int(raw, "snapshot_multiplier")
    if len({multiplier, chain_multiplier, snapshot_multiplier}) != 1:
        raise CandidateCalculationError(
            "option_multiplier_conflict",
            "chain and snapshot multiplier bindings disagree",
            metric_value={
                "multiplier": multiplier,
                "chain_multiplier": chain_multiplier,
                "snapshot_multiplier": snapshot_multiplier,
            },
            threshold="all equal",
        )
    return multiplier


def _validate_option_dte(
    raw: dict[str, Any],
    *,
    decision_now: datetime,
    reference: dict[str, Any] | None,
) -> int:
    """Validate query DTE and, for closed references, return the verified reference DTE."""
    dte = _required_positive_int(raw, "dte")
    return_dte = dte
    if reference is not None:
        from domain.domain.expiration_dates import expiration_market_date
        try:
            expiry = date.fromisoformat(str(raw.get("expiration")))
            current_day = expiration_market_date(decision_now, raw.get("market"))
            reference_dte = (expiry - date.fromisoformat(reference["reference_date"])).days
            if (expiry - current_day).days != dte or raw.get("reference_dte") != reference_dte or reference_dte < dte:
                raise ValueError("reference_dte_mismatch")
            return_dte = reference_dte
        except (TypeError, ValueError) as exc:
            raise CandidateCalculationError(REJECT_EVIDENCE_UNAVAILABLE,
                "reference and query DTE evidence disagree", threshold="expiry bound to both dates") from exc
    return return_dte


def _validate_option_evidence_integrity(
    raw: dict[str, Any],
    evidence: dict[str, Any],
    *,
    mode_norm: StrategyMode,
    quote_integrity_mode: Literal["v2", "legacy_v1"],
    spot_observed: datetime,
    reference: dict[str, Any] | None,
    max_snapshot_age_seconds: int,
) -> tuple[str, ...]:
    """Adapt the shared integrity result without admitting IV or intrinsic policy here."""
    diagnostic_flags: tuple[str, ...] = ()
    sync_drift_seconds: float | None = None
    if quote_integrity_mode == "v2":
        integrity = evaluate_option_quote_integrity(
            option_type=mode_norm,
            bid=evidence["bid"],
            ask=evidence["ask"],
            strike=evidence["strike"],
            spot=evidence["spot"],
            price_tick=evidence["price_tick"],
            implied_volatility=_coerce_float(raw.get("implied_volatility")),
            market=_first_text(raw, "market") or None,
            spot_observed_at_utc=spot_observed,
            snapshot_received_at_utc=_parse_decision_time(raw.get("snapshot_received_at_utc")),
            is_closed_market_reference=(reference is not None),
            check_iv=False,
            check_intrinsic_lower_bound=False,
            max_sync_drift_seconds=float(max(int(max_snapshot_age_seconds), 300)),
        )
        diagnostic_flags = integrity.diagnostic_flags
        sync_drift_seconds = integrity.sync_drift_seconds
        if integrity.unavailable_reasons:
            primary_reason = integrity.unavailable_reasons[0]
            threshold: Any = (
                OPTION_SPOT_MAX_SYNC_DRIFT_SECONDS
                if primary_reason == "option_spot_sync_drift_exceeded"
                else "executable_quote_bounds"
            )
            raise CandidateCalculationError(
                REJECT_EVIDENCE_UNAVAILABLE,
                f"option quote failed integrity gate: {primary_reason}",
                metric_value={
                    "reason_code": primary_reason,
                    "reason_codes": list(integrity.unavailable_reasons),
                    "sync_drift_seconds": sync_drift_seconds,
                },
                threshold=threshold,
            )
    return diagnostic_flags


def _validate_option_contract_evidence(
    raw: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    quote_side: Literal["buy", "sell"],
    now_utc: Any,
    max_snapshot_age_seconds: int,
    allow_closed_market_reference: bool,
    quote_integrity_mode: Literal["v2", "legacy_v1"],
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Validate a standard option observation for the side being estimated.

    Buybacks can use a positive ask with zero bid. The normalized sell-side
    ``option_no_current_bid`` exclusion is the only non-ready observation accepted for buys;
    all identity, freshness and other eligibility checks remain required.
    """
    if quote_side not in {"buy", "sell"}:
        raise ValueError("quote_side must be buy or sell")
    mode_norm = normalize_strategy_mode(mode)
    if not isinstance(raw, dict):
        raise CandidateCalculationError(
            "candidate_input_invalid",
            "candidate input must be an object",
            metric_value=type(raw).__name__,
            threshold="object",
        )
    opening_status, reason_codes, no_bid_observation, buyback_without_bid = _validate_option_opening_status(
        raw, quote_side=quote_side,
    )
    reference = _validate_option_underlier_status(
        raw, now_utc=now_utc, allow_closed_market_reference=allow_closed_market_reference,
    )
    decision_now = _decision_now(now_utc)
    validate_opening_quote_freshness(
        raw, now_utc=decision_now, max_snapshot_age_seconds=max_snapshot_age_seconds,
    )
    spot_observed = _validate_option_spot_freshness(raw, decision_now=decision_now, reference=reference)

    # No current bid is a time-sensitive market fact, unlike contract identity.
    # Recheck both source and receipt age before treating it as a definite skip.
    if no_bid_observation and not buyback_without_bid:
        raise CandidateCalculationError(
            REJECT_CONTRACT_INELIGIBLE, "normalized OpenD contract has no current bid",
            metric_value={"status": opening_status, "reason_codes": reason_codes}, threshold="ready",
        )

    _validate_option_identity(raw, mode_norm=mode_norm)
    bid, ask = _validate_option_bid_ask(raw, quote_side=quote_side)
    price_tick = _required_positive_float(raw, "price_tick")
    multiplier = _validate_option_multiplier(raw)
    return_dte = _validate_option_dte(raw, decision_now=decision_now, reference=reference)
    strike = _required_positive_float(raw, "strike")
    spot = _required_positive_float(raw, "spot")
    evidence = {
        "bid": bid,
        "ask": ask,
        "price_tick": price_tick,
        "multiplier": multiplier,
        "dte": return_dte,
        "strike": strike,
        "spot": spot,
    }
    diagnostic_flags = _validate_option_evidence_integrity(
        raw, evidence, mode_norm=mode_norm, quote_integrity_mode=quote_integrity_mode,
        spot_observed=spot_observed, reference=reference,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
    )
    return evidence, diagnostic_flags


def calculate_opening_candidate_metrics(
    raw: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    avg_cost: float | None = None,
    cny_per_currency_unit: float | None = None,
    now_utc: Any = None,
    max_snapshot_age_seconds: int = 300,
    allow_closed_market_reference: bool = False,
    quote_integrity_mode: Literal["v2", "legacy_v1"] = "v2",
) -> dict[str, Any]:
    """Calculate the sole formal opening price, fee and return contract.

    The input is the normalized OpenD row produced by Phase 1. The function is
    deliberately strict: it never substitutes last for bid/ask, never defaults
    a multiplier, never falls back from term-matched RV, and always prices the
    candidate at the tick-rounded limit used for a patient sell order.
    """

    mode_norm = normalize_strategy_mode(mode)
    evidence, diagnostic_flags = _validate_option_contract_evidence(
        raw,
        mode=mode_norm,
        quote_side="sell",
        now_utc=now_utc,
        max_snapshot_age_seconds=max_snapshot_age_seconds,
        allow_closed_market_reference=allow_closed_market_reference,
        quote_integrity_mode=quote_integrity_mode,
    )
    bid = evidence["bid"]
    ask = evidence["ask"]
    price_tick = evidence["price_tick"]
    multiplier = evidence["multiplier"]
    shares_per_contract = contract_share_quantity(1, multiplier)
    dte = evidence["dte"]
    strike = evidence["strike"]
    spot = evidence["spot"]
    implied_volatility = _required_positive_float(raw, "implied_volatility")
    quote_diagnostic_flags: tuple[str, ...] = ()
    if quote_integrity_mode == "v2":
        quote_diagnostic_flags = tuple(
            flag for flag in diagnostic_flags
            if flag != "iv_evidence_anomalous"
            and (not allow_closed_market_reference or flag != "opening_session_first_30m")
        )
        if not OPTION_IV_MIN_CONSERVATIVE <= implied_volatility <= OPTION_IV_MAX_CONSERVATIVE:
            raise CandidateCalculationError(
                REJECT_EVIDENCE_UNAVAILABLE,
                "implied volatility is outside conservative admission bounds",
                metric_value={
                    "implied_volatility": implied_volatility,
                    "reason_code": "iv_evidence_anomalous",
                },
                threshold=[OPTION_IV_MIN_CONSERVATIVE, OPTION_IV_MAX_CONSERVATIVE],
            )
    rv_status = str(raw.get("term_matched_rv_status") or "").strip().lower()
    if rv_status != "ok":
        raise CandidateCalculationError(
            "term_matched_rv_unavailable",
            "term-matched realized volatility is not available",
            metric_value={
                "status": rv_status or None,
                "reason": raw.get("term_matched_rv_reason"),
            },
            threshold="ok",
        )
    term_matched_rv = _required_positive_float(raw, "term_matched_rv")

    raw_mid = (bid + ask) / 2.0
    raw_spread = ask - bid
    spread_ratio = raw_spread / raw_mid
    sell_limit = _tick_ceiling(raw_mid, price_tick)
    try:
        fee_estimate = estimate_futu_option_sell_fee(
            raw.get("currency"),
            sell_limit,
            contracts=1,
            multiplier=multiplier,
        )
    except ValueError as exc:
        raise CandidateCalculationError(
            "option_fee_estimate_unavailable",
            "versioned option sell-fee estimate is unavailable",
            metric_value=raw.get("currency"),
            threshold="supported versioned fee schedule",
        ) from exc
    gross_premium = sell_limit * shares_per_contract
    net_premium = gross_premium - fee_estimate.amount
    if net_premium <= 0:
        raise CandidateCalculationError(
            "net_premium_non_positive",
            "estimated net premium must be positive",
            metric_value=net_premium,
            threshold=0,
        )

    iv_rv_ratio = implied_volatility / term_matched_rv
    iv_minus_rv = implied_volatility - term_matched_rv
    half_spread_cost = (raw_spread / 2.0) * shares_per_contract
    out: dict[str, Any] = {
        "raw_mid": round(raw_mid, 10),
        "mid": round(raw_mid, 10),
        "raw_spread": round(raw_spread, 10),
        "spread": round(raw_spread, 10),
        "spread_ratio": round(spread_ratio, 10),
        "half_spread_cost": round(half_spread_cost, 6),
        "price_tick": price_tick,
        "sell_limit": sell_limit,
        "gross_premium": round(gross_premium, 6),
        "gross_income": round(gross_premium, 6),
        "estimated_full_sell_fees": round(fee_estimate.amount, 6),
        "futu_fee": round(fee_estimate.amount, 6),
        "fee_schedule_version": fee_estimate.fee_schedule_version,
        "fee_basis": fee_estimate.fee_basis,
        "fee_schedule_url": fee_estimate.fee_schedule_url,
        "net_income": round(net_premium, 6),
        "implied_volatility": implied_volatility,
        "term_matched_rv": term_matched_rv,
        "iv_rv_ratio": round(iv_rv_ratio, 6),
        "iv_minus_rv": round(iv_minus_rv, 6),
    }
    if quote_integrity_mode == "v2":
        out["quote_integrity_mode"] = "v2"
        if quote_diagnostic_flags:
            out["quote_diagnostic_flags"] = list(quote_diagnostic_flags)
    cny_rate = _coerce_float(cny_per_currency_unit)
    if cny_rate is not None and cny_rate > 0:
        net_premium_cny = net_premium * cny_rate
        out["net_income_cny"] = round(net_premium_cny, 6)
        out["half_spread_cost_cny"] = round(half_spread_cost * cny_rate, 6)

    if mode_norm == "put":
        assignment_notional = strike * shares_per_contract
        net_cash_basis = assignment_notional - net_premium
        if net_cash_basis <= 0:
            raise CandidateCalculationError(
                "net_cash_basis_non_positive",
                "CSP net cash basis must be positive",
                metric_value=net_cash_basis,
                threshold=0,
            )
        period_return = net_premium / net_cash_basis
        profit_per_share = net_premium / shares_per_contract
        breakeven = strike - profit_per_share
        if cny_rate is not None and cny_rate > 0:
            out["max_loss_per_contract_cny"] = round(net_cash_basis * cny_rate, 6)
        out.update(
            {
                "assignment_notional": round(assignment_notional, 6),
                "put_cash_required": round(assignment_notional, 6),
                "net_cash_basis": round(net_cash_basis, 6),
                "cash_basis": round(net_cash_basis, 6),
                "period_net_return": round(period_return, 10),
                "period_net_return_on_cash_basis": round(period_return, 10),
                "annualized_net_return": round(period_return * 365.0 / dte, 10),
                "annualized_net_return_on_cash_basis": round(period_return * 365.0 / dte, 10),
                "breakeven": round(breakeven, 6),
                "max_profit_per_share": round(profit_per_share, 6),
                "max_profit_per_contract": out["net_income"],
                "max_loss_per_share": round(breakeven, 6),
                "max_loss_per_contract": round(net_cash_basis, 6),
                "net_assignment_discount_pct": round((spot - breakeven) / spot, 10),
                "otm_pct": round((spot - strike) / spot, 10),
            }
        )
        return out

    current_market_value = spot * shares_per_contract
    period_return = net_premium / current_market_value
    out.update(
        {
            "current_market_value": round(current_market_value, 6),
            "net_sale_price": round(strike + net_premium / multiplier, 6),
            "period_net_premium_return": round(period_return, 10),
            "period_net_return": round(period_return, 10),
            "annualized_net_premium_return": round(period_return * 365.0 / dte, 10),
            "strike_above_spot_pct": round((strike - spot) / spot, 10),
            "strike_upside_margin_pct": round((strike - spot) / spot, 10),
        }
    )
    avg_cost_value = _coerce_float(avg_cost)
    if avg_cost_value is not None and avg_cost_value > 0:
        out["strike_above_cost_pct"] = round((strike - avg_cost_value) / avg_cost_value, 10)
        out["if_exercised_total_return"] = round(
            (((strike - avg_cost_value) * shares_per_contract) + net_premium)
            / (avg_cost_value * shares_per_contract),
            10,
        )
    return out


def _delta_qualification_rejects(
    row: dict[str, Any], *, mode: StrategyMode, max_abs_delta: Any,
    min_abs_delta: Any = None,
) -> list[dict[str, Any]]:
    cap = validate_max_abs_delta(
        row.get("policy_max_abs_delta", default_max_abs_delta(mode))
        if max_abs_delta is _MAX_ABS_DELTA_UNSET else max_abs_delta
    )
    floor = validate_max_abs_delta(min_abs_delta)
    if cap is None and floor is None:
        return []
    raw = row.get("delta")
    try:
        value = float(raw) if not isinstance(raw, bool) and isinstance(raw, (int, float)) else None
    except OverflowError:
        value = None
    numeric = value is not None and math.isfinite(value)
    value = value if numeric else None
    reason = None
    if _first_text(row, "delta_source") != "opend_market_snapshot.option_delta":
        reason = "delta_source_unverified"
    elif _first_text(row, "delta_unit") != "fraction":
        reason = "delta_unit_invalid"
    elif _first_text(row, "delta_reason_code"):
        reason = _first_text(row, "delta_reason_code")
    elif not numeric:
        reason = "delta_missing_or_nonfinite"
    elif abs(value) > 1:
        reason = "delta_out_of_range"
    elif (mode == "put" and value > 0) or (mode == "call" and value < 0):
        reason = "delta_sign_mismatch"
    elif _first_text(row, "option_type").lower() != mode:
        reason = "delta_direction_mismatch"
    else:
        decision = _parse_decision_time(row.get("decision_now_utc"))
        received = _parse_decision_time(row.get("snapshot_received_at_utc"))
        if decision is None:
            reason = "delta_decision_time_unavailable"
        elif received is None:
            reason = "delta_snapshot_receipt_unavailable"
        else:
            age = (decision - received).total_seconds()
            if age < 0:
                reason = "delta_snapshot_receipt_future"
            elif age > 300:
                reason = "delta_snapshot_receipt_stale"
    rejects: list[dict[str, Any]] = []
    magnitude = abs(value) if value is not None else None
    above_cap = magnitude is not None and cap is not None and magnitude > cap
    below_floor = magnitude is not None and floor is not None and magnitude < floor
    if reason or above_cap or below_floor:
        _reject(rejects, stage=STAGE_RISK_FILTER,
                reason=REJECT_RISK_DELTA_UNAVAILABLE if reason else REJECT_RISK_DELTA,
                message=("Delta evidence is unavailable" if reason else
                         "absolute Delta is outside the configured range" if floor is not None
                         else "absolute Delta exceeds configured maximum"),
                metric_value={"delta": value, "reason_code": reason,
                              "source": _first_text(row, "delta_source") or None,
                              "unit": _first_text(row, "delta_unit") or None,
                              "snapshot_received_at_utc": _first_text(row, "snapshot_received_at_utc") or None,
                              "decision_now_utc": _first_text(row, "decision_now_utc") or None},
                threshold=cap if cap is not None else floor)
    return rejects


def opening_qualification_rejects(
    row: dict[str, Any], *, mode: StrategyMode | str, min_net_premium_cny: float | None,
    max_abs_delta: Any = _MAX_ABS_DELTA_UNSET,
    min_abs_delta: Any = None,
) -> list[dict[str, Any]]:
    """Shared capacity, required value and earnings-evidence invariants."""
    return _opening_qualification_rejects(
        row, mode=mode, min_net_premium_cny=min_net_premium_cny,
        max_abs_delta=max_abs_delta, min_abs_delta=min_abs_delta,
        earnings_evidence=_evaluate_earnings_policy_evidence(row),
    )


def _opening_qualification_rejects(
    row: dict[str, Any], *, mode: StrategyMode | str, min_net_premium_cny: float | None,
    max_abs_delta: Any, min_abs_delta: Any, earnings_evidence: dict[str, Any],
) -> list[dict[str, Any]]:
    mode_norm = normalize_strategy_mode(mode)
    src = row
    rejects: list[dict[str, Any]] = []
    resolved_min_net_premium_cny = _resolved_policy_float(
        min_net_premium_cny, src, "policy_min_net_premium_cny", OPENING_CANDIDATE_MIN_NET_PREMIUM_CNY,
    )
    if mode_norm == "put":
        max_new_contracts = _first_float(src, "max_new_contracts")
        capacity_reason = _first_text(
            src,
            "cash_secured_unavailable_reason",
            "cash_requirement_unavailable_reason",
            "cash_fx_status",
        )
        if max_new_contracts is None or max_new_contracts < 1:
            _reject(
                rejects,
                stage=STAGE_HARD_CONSTRAINTS,
                reason=REJECT_HARD_CAPACITY_PUT,
                message=(
                    f"CSP capacity below one contract: {capacity_reason}"
                    if capacity_reason
                    else "CSP capacity below one contract or unavailable"
                ),
                metric_value=max_new_contracts,
                threshold=1,
            )
    else:
        covered_contracts = _first_float(
            src,
            "covered_contracts_available",
            "max_new_contracts",
        )
        if covered_contracts is None or covered_contracts < 1:
            _reject(
                rejects,
                stage=STAGE_HARD_CONSTRAINTS,
                reason=REJECT_HARD_CAPACITY_CALL,
                message="CC capacity below one contract or unavailable",
                metric_value=covered_contracts,
                threshold=1,
            )

    net_premium_cny = _first_float(src, "net_income_cny")
    if net_premium_cny is None:
        _reject(
            rejects,
            stage=STAGE_RETURN_FLOOR,
            reason=REJECT_INPUT_MISSING,
            message="one-contract net premium in CNY is unavailable",
            metric_value={"field": "net_income_cny", "reason_code": "net_premium_cny_unavailable"},
            threshold=resolved_min_net_premium_cny,
        )
    if not earnings_evidence["ready"]:
        _reject(
            rejects,
            stage=STAGE_RISK_FILTER,
            reason=REJECT_RISK_EARNINGS_UNAVAILABLE,
            message="OpenD earnings coverage is unavailable for the near-expiry window",
            metric_value=earnings_evidence["metric_value"],
            threshold="ready",
        )
    rejects.extend(_delta_qualification_rejects(
        src, mode=mode_norm, max_abs_delta=max_abs_delta, min_abs_delta=min_abs_delta))
    return rejects


def merge_opening_rejects(policy: list[dict[str, Any]], shared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve baseline rule order and stable custom-rule order within stages."""
    rules = (
        REJECT_HARD_DTE, REJECT_HARD_STRIKE,
        REJECT_PUT_STRIKE_BELOW_MIN, REJECT_PUT_STRIKE_ABOVE_MAX,
        REJECT_CALL_STRIKE_BELOW_MIN, REJECT_CALL_STRIKE_ABOVE_MAX,
        REJECT_HARD_CAPACITY_PUT, REJECT_HARD_CAPACITY_CALL,
        REJECT_RETURN_ANNUALIZED, REJECT_INPUT_MISSING, REJECT_RETURN_NET_PREMIUM_CNY,
        REJECT_RISK_SPREAD, REJECT_RISK_IV_RV_RATIO, REJECT_RISK_IV_MINUS_RV,
        REJECT_RISK_EARNINGS_UNAVAILABLE, REJECT_RISK_EARNINGS_EVENT, REJECT_RISK_DELTA_UNAVAILABLE, REJECT_RISK_DELTA,
    )
    merged = [normalize_candidate_reject(item) for item in policy]
    for item in shared:
        if item not in merged:
            merged.append(item)
    return sorted(merged, key=lambda item: (
        CANDIDATE_STAGE_ORDER.index(item["stage"]),
        rules.index(item["reason"]) if item["reason"] in rules else len(rules),
    ))


def evaluate_opening_candidate_policy(
    raw: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    min_dte: int | None = None,
    max_dte: int | None = None,
    min_strike: float | None = None,
    max_strike: float | None = None,
    min_annualized_return: float | None = None,
    min_net_premium_cny: float | None = None,
    min_iv_rv_ratio: float | None = None,
    min_iv_minus_rv: float | None = None,
    max_spread_ratio: float | None = None,
    max_abs_delta: Any = _MAX_ABS_DELTA_UNSET,
    min_abs_delta: Any = None,
    max_symbol_concentration_after: float | None = None,
    max_total_short_put_concentration_after: float | None = None,
    require_earnings_evidence: bool = True,
    reject_known_earnings: bool = True,
    apply_default_call_strike_cap: bool = True,
    check_capacity: bool = True,
) -> dict[str, Any]:
    """Evaluate formal opening gates; queries may skip capacity and expose conditions.

    ``check_capacity=False`` leaves contract gates intact and adds their numeric
    evidence to the decision. Earnings policy remains independently controlled.
    """

    mode_norm = normalize_strategy_mode(mode)
    src = dict(raw) if isinstance(raw, dict) else {}
    rejects: list[dict[str, Any]] = []
    dte, strike, spot = _first_float(src, "dte"), _first_float(src, "strike"), _first_float(src, "spot")
    opt_bounds, floor_bounds = _resolve_opening_policy_bounds(
        src, mode_norm=mode_norm, spot=spot, min_dte=min_dte, max_dte=max_dte,
        min_strike=min_strike, max_strike=max_strike,
        min_annualized_return=min_annualized_return, min_net_premium_cny=min_net_premium_cny,
        min_iv_rv_ratio=min_iv_rv_ratio, min_iv_minus_rv=min_iv_minus_rv,
        max_spread_ratio=max_spread_ratio, apply_default_call_strike_cap=apply_default_call_strike_cap,
    )
    _append_opening_hard_constraint_rejects(rejects, mode_norm=mode_norm, dte=dte, strike=strike, bounds=opt_bounds)
    earnings_evidence = _evaluate_earnings_policy_evidence(src)
    qualification = _opening_qualification_rejects(
        src, mode=mode_norm, min_net_premium_cny=floor_bounds["min_net_premium_cny"],
        max_abs_delta=max_abs_delta, min_abs_delta=min_abs_delta, earnings_evidence=earnings_evidence,
    )
    if check_capacity:
        rejects.extend(item for item in qualification if item["reason"] in (REJECT_HARD_CAPACITY_PUT, REJECT_HARD_CAPACITY_CALL))
    annualized, net_premium_cny = _append_opening_return_floor_rejects(
        rejects, src=src, mode_norm=mode_norm, bounds=floor_bounds, qualification=qualification,
    )
    spread_ratio, iv_rv_ratio, iv_minus_rv = _append_opening_risk_filter_rejects(
        rejects, src=src, bounds=floor_bounds, qualification=qualification,
        require_earnings_evidence=require_earnings_evidence, reject_known_earnings=reject_known_earnings,
        earnings_evidence=earnings_evidence,
    )
    _append_opening_concentration_rejects(
        rejects,
        src=src,
        mode_norm=mode_norm,
        max_symbol_concentration_after=max_symbol_concentration_after,
        max_total_short_put_concentration_after=max_total_short_put_concentration_after,
    )
    decision = build_candidate_decision(
        mode=mode_norm, symbol=str(src.get("symbol") or ""),
        contract_symbol=str(src.get("contract_symbol") or src.get("option_symbol") or ""),
        accepted=not rejects, rejects=rejects, normalized_input=src,
    )
    if not check_capacity:
        decision["conditions"] = _project_opening_policy_conditions(
            src, mode_norm=mode_norm, opt_bounds=opt_bounds, floor_bounds=floor_bounds,
            metrics={
                "dte": dte, "strike": strike, "annualized": annualized,
                "net_premium_cny": net_premium_cny, "spread_ratio": spread_ratio,
                "iv_rv_ratio": iv_rv_ratio, "iv_minus_rv": iv_minus_rv,
            },
            rejects=rejects, max_abs_delta=max_abs_delta, min_abs_delta=min_abs_delta,
        )
    return decision


def _optional_policy_float(explicit: float | None, src: dict[str, Any], key: str) -> float | None:
    resolved = _first_float({"value": explicit}, "value")
    return resolved if resolved is not None else _first_float(src, key)


def _resolve_effective_strike_window(
    mode_norm: StrategyMode, spot: float | None, resolved_min: float | None,
    resolved_max: float | None, *, apply_default_call_strike_cap: bool,
) -> tuple[float | None, float | None]:
    if spot is None or spot <= 0:
        return resolved_min, resolved_max
    if mode_norm == "put":
        effective_max = min(v for v in (resolved_max, spot) if v is not None)
        effective_min = max(v for v in (resolved_min, effective_max * 0.80) if v is not None)
        return effective_min, effective_max
    effective_min = max(v for v in (resolved_min, spot) if v is not None)
    if not apply_default_call_strike_cap:
        return effective_min, resolved_max
    return effective_min, min(v for v in (resolved_max, effective_min * 1.20) if v is not None)


def _resolve_opening_policy_bounds(
    src: dict[str, Any], *, mode_norm: StrategyMode, spot: float | None,
    min_dte: int | None, max_dte: int | None, min_strike: float | None, max_strike: float | None,
    min_annualized_return: float | None, min_net_premium_cny: float | None,
    min_iv_rv_ratio: float | None, min_iv_minus_rv: float | None,
    max_spread_ratio: float | None, apply_default_call_strike_cap: bool,
) -> tuple[dict[str, float | None], dict[str, float]]:
    eff_min, eff_max = _resolve_effective_strike_window(
        mode_norm, spot, _optional_policy_float(min_strike, src, "policy_min_strike"),
        _optional_policy_float(max_strike, src, "policy_max_strike"),
        apply_default_call_strike_cap=apply_default_call_strike_cap,
    )
    opt_bounds = {
        "min_dte": _optional_policy_float(min_dte, src, "policy_min_dte"),
        "max_dte": _optional_policy_float(max_dte, src, "policy_max_dte"),
        "effective_min_strike": eff_min,
        "effective_max_strike": eff_max,
    }
    floor_bounds = {
        "min_annualized_return": _resolved_policy_float(min_annualized_return, src, "policy_min_annualized_return", OPENING_CANDIDATE_MIN_ANNUALIZED_RETURN),
        "min_net_premium_cny": _resolved_policy_float(min_net_premium_cny, src, "policy_min_net_premium_cny", OPENING_CANDIDATE_MIN_NET_PREMIUM_CNY),
        "min_iv_rv_ratio": _resolved_policy_float(min_iv_rv_ratio, src, "policy_min_iv_rv_ratio", OPENING_CANDIDATE_MIN_IV_RV_RATIO),
        "min_iv_minus_rv": _resolved_policy_float(min_iv_minus_rv, src, "policy_min_iv_minus_rv", OPENING_CANDIDATE_MIN_IV_MINUS_RV),
        "max_spread_ratio": _resolved_policy_float(max_spread_ratio, src, "policy_max_spread_ratio", OPENING_CANDIDATE_MAX_SPREAD_RATIO),
    }
    return opt_bounds, floor_bounds


def _append_opening_hard_constraint_rejects(
    rejects: list[dict[str, Any]], *, mode_norm: StrategyMode,
    dte: float | None, strike: float | None, bounds: Mapping[str, float | None],
) -> None:
    min_dte, max_dte = bounds["min_dte"], bounds["max_dte"]
    if min_dte is not None and (dte is None or dte < min_dte):
        _reject(rejects, stage=STAGE_HARD_CONSTRAINTS, reason=REJECT_HARD_DTE,
                message="dte below minimum or unavailable", metric_value=dte, threshold=min_dte)
    if max_dte is not None and (dte is None or dte > max_dte):
        _reject(rejects, stage=STAGE_HARD_CONSTRAINTS, reason=REJECT_HARD_DTE,
                message="dte above maximum or unavailable", metric_value=dte, threshold=max_dte)
    eff_min, eff_max = bounds["effective_min_strike"], bounds["effective_max_strike"]
    if eff_min is not None and (strike is None or strike < eff_min):
        _reject(rejects, stage=STAGE_HARD_CONSTRAINTS,
                reason=REJECT_HARD_STRIKE if strike is None else _STRIKE_BOUND_REJECT_REASONS[(mode_norm, "min")],
                message="strike below formal recall window or unavailable", metric_value=strike, threshold=eff_min)
    if eff_max is not None and (strike is None or strike > eff_max):
        _reject(rejects, stage=STAGE_HARD_CONSTRAINTS,
                reason=REJECT_HARD_STRIKE if strike is None else _STRIKE_BOUND_REJECT_REASONS[(mode_norm, "max")],
                message="strike above formal recall window or unavailable", metric_value=strike, threshold=eff_max)


def _append_opening_return_floor_rejects(
    rejects: list[dict[str, Any]], *, src: dict[str, Any], mode_norm: StrategyMode,
    bounds: Mapping[str, float], qualification: Sequence[dict[str, Any]],
) -> tuple[float | None, float | None]:
    annualized = _first_float(src, "annualized_net_return_on_cash_basis" if mode_norm == "put" else "annualized_net_premium_return")
    min_ann = bounds["min_annualized_return"]
    if annualized is None or annualized < min_ann:
        _reject(rejects, stage=STAGE_RETURN_FLOOR, reason=REJECT_RETURN_ANNUALIZED,
                message="annualized net return below formal minimum or unavailable", metric_value=annualized, threshold=min_ann)
    net_premium_cny = _first_float(src, "net_income_cny")
    rejects.extend(item for item in qualification if item["reason"] == REJECT_INPUT_MISSING)
    min_net = bounds["min_net_premium_cny"]
    if net_premium_cny is not None and net_premium_cny < min_net:
        _reject(rejects, stage=STAGE_RETURN_FLOOR, reason=REJECT_RETURN_NET_PREMIUM_CNY,
                message="one-contract net premium in CNY below minimum", metric_value=net_premium_cny, threshold=min_net)
    return annualized, net_premium_cny


def _append_opening_risk_filter_rejects(
    rejects: list[dict[str, Any]], *, src: dict[str, Any], bounds: Mapping[str, float],
    qualification: Sequence[dict[str, Any]], require_earnings_evidence: bool, reject_known_earnings: bool,
    earnings_evidence: dict[str, Any],
) -> tuple[float | None, float | None, float | None]:
    spread_ratio, max_spread = _first_float(src, "spread_ratio"), bounds["max_spread_ratio"]
    if spread_ratio is None or spread_ratio > max_spread:
        _reject(rejects, stage=STAGE_RISK_FILTER, reason=REJECT_RISK_SPREAD,
                message="raw quote spread ratio above maximum or unavailable", metric_value=spread_ratio, threshold=max_spread)
    iv_rv_ratio, min_iv_rv = _first_float(src, "iv_rv_ratio"), bounds["min_iv_rv_ratio"]
    if iv_rv_ratio is None or iv_rv_ratio < min_iv_rv:
        _reject(rejects, stage=STAGE_RISK_FILTER, reason=REJECT_RISK_IV_RV_RATIO,
                message="IV to term-matched RV ratio below minimum or unavailable", metric_value=iv_rv_ratio, threshold=min_iv_rv)
    iv_minus_rv, min_iv_minus = _first_float(src, "iv_minus_rv"), bounds["min_iv_minus_rv"]
    if iv_minus_rv is None or iv_minus_rv < min_iv_minus:
        _reject(rejects, stage=STAGE_RISK_FILTER, reason=REJECT_RISK_IV_MINUS_RV,
                message="IV minus term-matched RV below minimum or unavailable", metric_value=iv_minus_rv, threshold=min_iv_minus)
    if require_earnings_evidence:
        rejects.extend(item for item in qualification if item["reason"] == REJECT_RISK_EARNINGS_UNAVAILABLE)
        if earnings_evidence["ready"] and reject_known_earnings and earnings_evidence["blocking"]:
            _reject(
                rejects, stage=STAGE_RISK_FILTER, reason=REJECT_RISK_EARNINGS_EVENT,
                message="known earnings event falls within six calendar days of expiration",
                metric_value={
                    "event_dates": earnings_evidence["blocking_event_dates"],
                    "policy_version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
                    "window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
                },
                threshold="no pending event within six calendar days of expiration",
            )
    rejects.extend(item for item in qualification if item["reason"] in (REJECT_RISK_DELTA, REJECT_RISK_DELTA_UNAVAILABLE))
    return spread_ratio, iv_rv_ratio, iv_minus_rv


def _build_policy_condition_entry(
    *, name: str, actual: float | None, lower: float | None, upper: float | None,
    reason: str | tuple[str, ...], rejected_reasons: set[str],
) -> dict[str, Any]:
    if lower is not None and upper is not None:
        required = {"operator": "between", "value": [lower, upper]}
    elif lower is not None:
        required = {"operator": "gte", "value": lower}
    else:
        required = {"operator": "lte", "value": upper}
    reason_candidates = reason if isinstance(reason, tuple) else (reason,)
    matched = next((item for item in reason_candidates if item in rejected_reasons), None)
    status = "unknown" if actual is None else ("fail" if matched is not None else "pass")
    reason_code = None if status == "pass" else (matched or reason_candidates[0])
    if name == "net_premium_cny" and actual is None:
        reason_code = "net_premium_cny_unavailable"
    return {"name": name, "status": status, "actual": actual, "required": required, "reason_code": reason_code}


def _project_opening_policy_conditions(
    src: dict[str, Any], *, mode_norm: StrategyMode, opt_bounds: Mapping[str, float | None],
    floor_bounds: Mapping[str, float], metrics: Mapping[str, float | None],
    rejects: Sequence[Mapping[str, Any]], max_abs_delta: Any, min_abs_delta: Any,
) -> list[dict[str, Any]]:
    # Project this evaluation's rejects and resolved bounds, never rerun policy.
    rejected_reasons = {item["reason"] for item in rejects}
    resolved_max_abs_delta = validate_max_abs_delta(
        src.get("policy_max_abs_delta", default_max_abs_delta(mode_norm))
        if max_abs_delta is _MAX_ABS_DELTA_UNSET else max_abs_delta
    )
    delta = _first_float(src, "delta")
    delta_unavailable = REJECT_RISK_DELTA_UNAVAILABLE in rejected_reasons
    abs_delta = abs(delta) if delta is not None and not delta_unavailable else None
    delta_reason = REJECT_RISK_DELTA_UNAVAILABLE if delta_unavailable else REJECT_RISK_DELTA
    specs = (
        ("dte", metrics["dte"], opt_bounds["min_dte"], opt_bounds["max_dte"], REJECT_HARD_DTE),
        ("strike", metrics["strike"], opt_bounds["effective_min_strike"], opt_bounds["effective_max_strike"], _STRIKE_CONDITION_REJECT_REASONS[mode_norm]),
        ("annualized_net_return", metrics["annualized"], floor_bounds["min_annualized_return"], None, REJECT_RETURN_ANNUALIZED),
        ("net_premium_cny", metrics["net_premium_cny"], floor_bounds["min_net_premium_cny"], None, REJECT_RETURN_NET_PREMIUM_CNY),
        ("spread_ratio", metrics["spread_ratio"], None, floor_bounds["max_spread_ratio"], REJECT_RISK_SPREAD),
        ("iv_rv_ratio", metrics["iv_rv_ratio"], floor_bounds["min_iv_rv_ratio"], None, REJECT_RISK_IV_RV_RATIO),
        ("iv_minus_rv", metrics["iv_minus_rv"], floor_bounds["min_iv_minus_rv"], None, REJECT_RISK_IV_MINUS_RV),
        ("abs_delta", abs_delta, validate_max_abs_delta(min_abs_delta), resolved_max_abs_delta, delta_reason),
    )
    return [
        _build_policy_condition_entry(
            name=name, actual=actual, lower=lower, upper=upper, reason=reason, rejected_reasons=rejected_reasons,
        )
        for name, actual, lower, upper, reason in specs
        if lower is not None or upper is not None
    ]


def _append_opening_concentration_rejects(
    rejects: list[dict[str, Any]],
    *,
    src: dict[str, Any],
    mode_norm: StrategyMode,
    max_symbol_concentration_after: float | None,
    max_total_short_put_concentration_after: float | None,
) -> None:
    resolved_sym_cap = _optional_policy_float(
        max_symbol_concentration_after, src, "policy_max_symbol_concentration_after"
    )
    if resolved_sym_cap is not None:
        sym_conc = _first_float(src, "symbol_concentration_after")
        if sym_conc is None:
            _reject(
                rejects,
                stage=STAGE_RISK_FILTER,
                reason="risk_concentration_evidence_unavailable",
                message="symbol concentration after assignment is unavailable while hard cap is configured",
                metric_value=None,
                threshold=resolved_sym_cap,
            )
        elif sym_conc > resolved_sym_cap:
            _reject(
                rejects,
                stage=STAGE_RISK_FILTER,
                reason="risk_symbol_concentration_cap",
                message="symbol concentration after assignment exceeds configured hard cap",
                metric_value=sym_conc,
                threshold=resolved_sym_cap,
            )
    resolved_total_sp_cap = _optional_policy_float(
        max_total_short_put_concentration_after, src, "policy_max_total_short_put_concentration_after"
    )
    if mode_norm == "put" and resolved_total_sp_cap is not None:
        total_sp_conc = _first_float(
            src, "total_short_put_concentration_after", "option_market_concentration_after"
        )
        if total_sp_conc is None:
            _reject(
                rejects,
                stage=STAGE_RISK_FILTER,
                reason="risk_concentration_evidence_unavailable",
                message="total short-put concentration after assignment is unavailable while hard cap is configured",
                metric_value=None,
                threshold=resolved_total_sp_cap,
            )
        elif total_sp_conc > resolved_total_sp_cap:
            _reject(
                rejects,
                stage=STAGE_RISK_FILTER,
                reason="risk_total_short_put_concentration_cap",
                message="total short-put concentration after assignment exceeds configured hard cap",
                metric_value=total_sp_conc,
                threshold=resolved_total_sp_cap,
            )


def _evaluate_earnings_policy_evidence(src: Mapping[str, Any]) -> dict[str, Any]:
    status = str(src.get("earnings_evidence_status") or "").strip().lower()
    reason_code = str(src.get("earnings_reason_code") or "").strip() or None
    base_metric = {
        "status": status or None,
        "reason_code": reason_code,
        "policy_version": src.get("earnings_policy_version"),
        "hard_coverage_status": src.get("earnings_hard_coverage_status"),
    }
    if status != "ready":
        return {
            "ready": False,
            "blocking": False,
            "blocking_event_dates": [],
            "metric_value": base_metric,
        }

    try:
        if src.get("earnings_policy_version") != EARNINGS_NEAR_EXPIRY_POLICY_VERSION:
            raise ValueError("earnings policy version mismatch")
        raw_window = src.get("earnings_window_days")
        if isinstance(raw_window, bool) or int(raw_window) != EARNINGS_NEAR_EXPIRY_WINDOW_DAYS:
            raise ValueError("earnings policy window mismatch")

        market_day = _strict_earnings_date(
            src.get("earnings_market_date"),
            field="earnings_market_date",
        )
        expiration_day = _strict_earnings_date(
            src.get("expiration"),
            field="expiration",
        )
        hard_start = max(
            market_day,
            expiration_day - timedelta(days=EARNINGS_NEAR_EXPIRY_WINDOW_DAYS),
        )
        if _strict_earnings_date(
            src.get("earnings_hard_window_start"),
            field="earnings_hard_window_start",
        ) != hard_start:
            raise ValueError("earnings hard-window start mismatch")
        if _strict_earnings_date(
            src.get("earnings_hard_window_end"),
            field="earnings_hard_window_end",
        ) != expiration_day:
            raise ValueError("earnings hard-window end mismatch")

        raw_events = src.get("earnings_events")
        if not isinstance(raw_events, list):
            raise ValueError("earnings events must be a list")
        classified = classify_pending_earnings_events(
            raw_events,
            market_date=market_day,
            expiration=expiration_day,
        )
        if _canonical_earnings_event_list(raw_events) != classified["events"]:
            raise ValueError("earnings events are not canonically classified")
        if _canonical_earnings_event_list(
            src.get("earnings_blocking_events")
        ) != classified["blocking_events"]:
            raise ValueError("earnings blocking events mismatch")
        if _canonical_earnings_event_list(
            src.get("earnings_nonblocking_events")
        ) != classified["nonblocking_events"]:
            raise ValueError("earnings non-blocking events mismatch")

        has_event = src.get("earnings_has_event")
        blocking_has_event = src.get("earnings_blocking_has_event")
        if not isinstance(has_event, bool) or has_event != bool(classified["events"]):
            raise ValueError("earnings event presence mismatch")
        if (
            not isinstance(blocking_has_event, bool)
            or blocking_has_event != bool(classified["blocking_events"])
        ):
            raise ValueError("earnings blocking presence mismatch")

        hard_coverage = str(
            src.get("earnings_hard_coverage_status") or ""
        ).strip().lower()
        if hard_coverage not in {"complete", "partial"}:
            raise ValueError("earnings hard coverage status is invalid")
        soft_coverage = str(
            src.get("earnings_soft_coverage_status") or ""
        ).strip().lower()
        if soft_coverage not in {"complete", "partial", "not_applicable"}:
            raise ValueError("earnings soft coverage status is invalid")
        if not classified["blocking_events"] and hard_coverage != "complete":
            raise ValueError("earnings ready status lacks complete hard coverage")
    except (TypeError, ValueError, OverflowError) as exc:
        return {
            "ready": False,
            "blocking": False,
            "blocking_event_dates": [],
            "metric_value": {
                **base_metric,
                "reason_code": "earnings_policy_evidence_invalid",
                "error": str(exc),
            },
        }

    blocking_dates = [
        str(item["earnings_date"]) for item in classified["blocking_events"]
    ]
    return {
        "ready": True,
        "blocking": bool(blocking_dates),
        "blocking_event_dates": blocking_dates,
        "metric_value": base_metric,
    }


def _strict_earnings_date(value: Any, *, field: str) -> date:
    if isinstance(value, datetime):
        raise ValueError(f"invalid {field}")
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"invalid {field}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid {field}") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"invalid {field}")
    return parsed


def _canonical_earnings_event_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(
        not isinstance(item, Mapping) for item in value
    ):
        raise ValueError("earnings event collection is invalid")
    events = [dict(item) for item in value]
    events.sort(key=_earnings_event_sort_key)
    return events


def _earnings_event_sort_key(item: Mapping[str, Any]) -> tuple[str, str, float, str]:
    timestamp = item.get("earnings_timestamp")
    try:
        timestamp_value = float(timestamp) if timestamp is not None else 0.0
    except (TypeError, ValueError):
        timestamp_value = 0.0
    return (
        str(item.get("earnings_date") or ""),
        str(item.get("security") or ""),
        timestamp_value,
        str(item.get("pub_type") or ""),
    )


def _resolved_policy_float(
    explicit: Any,
    row: dict[str, Any],
    field: str,
    default: float,
) -> float:
    resolved = _first_float({"value": explicit}, "value")
    if resolved is None:
        resolved = _first_float(row, field)
    return float(default if resolved is None else resolved)




















# Both modes rank the same physical-assignment net-asset weight.
_CONCENTRATION_AFTER_FIELDS: dict[StrategyMode, tuple[str, ...]] = {
    "put": ("symbol_concentration_after",),
    "call": ("symbol_concentration_after",),
}


def _candidate_concentration_sort(
    src: dict[str, Any], *, mode: StrategyMode
) -> tuple[bool, float]:
    return _known_low_sort(_first_float(src, *_CONCENTRATION_AFTER_FIELDS[mode]))


def _sell_put_concentration_sort(src: dict[str, Any]) -> tuple[bool, float]:
    return _candidate_concentration_sort(src, mode="put")


def _covered_call_remaining_concentration_sort(
    src: dict[str, Any],
) -> tuple[bool, float]:
    return _candidate_concentration_sort(src, mode="call")


def _sell_put_option_market_concentration_sort(
    src: dict[str, Any],
) -> tuple[bool, float]:
    explicit = _first_float(src, "option_market_concentration_after")
    return _known_low_sort(explicit)


def _candidate_cross_symbol_tie_key_without_concentration(
    src: dict[str, Any], *, mode: StrategyMode
) -> tuple[Any, ...]:
    return (
        -_candidate_tie_break_margin(src, mode=mode),
        *_known_low_sort(_first_float(src, "spread_ratio")),
        *_known_high_sort(_first_float(src, "open_interest")),
        -float(_first_float(src, "net_income_cny", "net_income") or 0.0),
        str(src.get("symbol") or "").strip().upper(),
        str(src.get("contract_symbol") or src.get("option_symbol") or ""),
    )


def _candidate_cross_symbol_tie_key(
    src: dict[str, Any], *, mode: StrategyMode
) -> tuple[Any, ...]:
    return (
        *_candidate_concentration_sort(src, mode=mode),
        *_candidate_cross_symbol_tie_key_without_concentration(src, mode=mode),
    )


def _sell_put_cross_symbol_tie_key_without_concentration(
    src: dict[str, Any],
) -> tuple[Any, ...]:
    return _candidate_cross_symbol_tie_key_without_concentration(src, mode="put")


def _sell_put_cross_symbol_tie_key(src: dict[str, Any]) -> tuple[Any, ...]:
    return _candidate_cross_symbol_tie_key(src, mode="put")


def _covered_call_cross_symbol_tie_key(src: dict[str, Any]) -> tuple[Any, ...]:
    return _candidate_cross_symbol_tie_key(src, mode="call")


def _sell_put_option_market_cross_symbol_tie_key(
    src: dict[str, Any],
) -> tuple[Any, ...]:
    return (
        *_sell_put_option_market_concentration_sort(src),
        *_candidate_cross_symbol_tie_key_without_concentration(src, mode="put"),
    )




def _candidate_recommendation_sort_tuple(
    src: dict[str, Any],
    *,
    mode: StrategyMode,
    annualized_return: float | None,
    net_income: float | None,
) -> tuple[Any, ...]:
    period_return = _candidate_period_return(src, mode=mode)
    primary_return = period_return
    annual_missing = primary_return is None
    spread = _first_float(src, "spread_ratio")
    open_interest = _first_float(src, "open_interest")
    concentration_sort = (
        _sell_put_concentration_sort(src)
        if mode == "put"
        else _covered_call_remaining_concentration_sort(src)
    )
    return (
        annual_missing,
        -float(primary_return or 0.0),
        -_candidate_tie_break_margin(src, mode=mode),
        *concentration_sort,
        *_known_low_sort(spread),
        -float(open_interest or 0.0),
        -float(net_income or 0.0),
        str(src.get("symbol") or "").strip().upper(),
        str(src.get("contract_symbol") or src.get("option_symbol") or ""),
    )


_RANK_DRIVER_LABELS: dict[str, str] = {
    "period_net_return_on_cash_basis": "持有期净收益",
    "period_net_premium_return": "持有期净权利金收益",
}


def explain_candidate_rank(
    row: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
    group_evaluation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mode_norm = normalize_strategy_mode(mode)
    src = row if isinstance(row, dict) else {}
    profile = candidate_ranking_profile([src], mode=mode_norm)
    rank_key = build_candidate_rank_key(src, mode=mode_norm)
    primary_drivers = [
        "period_net_return_on_cash_basis"
        if mode_norm == "put"
        else "period_net_premium_return"
    ]
    result = {
        "mode": mode_norm,
        "ranking_policy": "candidate_engine",
        "symbol": str(src.get("symbol") or "").strip().upper() or None,
        "contract_symbol": str(src.get("contract_symbol") or src.get("option_symbol") or "").strip() or None,
        "option_type": str(src.get("option_type") or ("put" if mode_norm == "put" else "call")).strip().lower() or None,
        "expiration": str(src.get("expiration") or "").strip() or None,
        "strike": _first_float(src, "strike"),
        "annualized_return": rank_key.get("annualized_return"),
        "period_net_return": rank_key.get("period_net_return"),
        "net_income": rank_key.get("net_income"),
        "primary_drivers": primary_drivers,
        "primary_driver_labels": [
            _RANK_DRIVER_LABELS.get(item, item) for item in primary_drivers
        ],
        "rank_reason": (
            (
                "硬门槛通过后按持有期净收益分带；同标的带内依次比较净接货折价、"
                "价差、OI 和净收入；跨标的代表合约带内先比较接货后集中度，再比较"
                "净接货折价、价差、OI 和净收入"
                if mode_norm == "put"
                else (
                    "硬门槛通过后按持有期净权利金收益分带；同标的带内依次比较更高 strike、"
                    "价差、OI 和净权利金；跨标的代表合约带内先比较被叫走后剩余集中度，"
                    "再比较 strike 上行距离、价差、OI 和净权利金"
                )
            )
        ),
    }

    if "strategy_core" in src:
        result["strategy_core"] = src["strategy_core"]
        result["ranking_profile"] = profile
    if profile == "concentration_first":
        result["primary_drivers"] = ["symbol_concentration_after", *primary_drivers]
        result["primary_driver_labels"] = ["接货后集中度", *result["primary_driver_labels"]]
        result["rank_reason"] = (
            "同标的仍按持有期净收益分带选代表合约；跨标的先按接货后集中度从低到高分组，"
            "未知集中度排后；同集中度组内按收益分带，再比较净接货折价、价差、OI 和净收入"
        )
    delivery = net_delivery_explanation(src, mode=mode_norm, evaluation=group_evaluation)
    if delivery is not None:
        result["net_delivery_tier"] = delivery
        result["rank_reason"] = delivery["message"] + "；" + result["rank_reason"]
    return result


def _reject(
    sink: list[dict[str, Any]],
    *,
    stage: str,
    reason: str,
    message: str,
    metric_value: Any = None,
    threshold: Any = None,
) -> None:
    sink.append(
        build_candidate_reject(
            stage=stage,
            reason=reason,
            message=message,
            metric_value=metric_value,
            threshold=threshold,
        )
    )




def normalize_candidate_reject(raw: CandidateReject | dict[str, Any] | Any) -> dict[str, Any]:
    if isinstance(raw, CandidateReject):
        src = {
            "stage": raw.stage,
            "reason": raw.reason,
            "message": raw.message,
            "metric_value": raw.metric_value,
            "threshold": raw.threshold,
        }
    elif isinstance(raw, dict):
        src = raw
    else:
        src = {}

    stage = str(src.get("stage") or "").strip()
    if stage not in CANDIDATE_STAGE_ORDER:
        raise ValueError(f"unsupported candidate reject stage: {stage}")

    reason = str(src.get("reason") or "").strip()
    if reason not in CANDIDATE_REJECT_REASONS:
        raise ValueError(f"unsupported candidate reject reason: {reason}")

    out = {
        "stage": stage,
        "reason": reason,
        "message": str(src.get("message") or ""),
    }
    if "metric_value" in src:
        out["metric_value"] = src.get("metric_value")
    if "threshold" in src:
        out["threshold"] = src.get("threshold")
    return out


def build_candidate_reject(
    *,
    stage: str,
    reason: str,
    message: str = "",
    metric_value: Any = None,
    threshold: Any = None,
) -> dict[str, Any]:
    return normalize_candidate_reject(
        CandidateReject(
            stage=stage,
            reason=reason,
            message=message,
            metric_value=metric_value,
            threshold=threshold,
        )
    )




def validate_candidate_decision_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("candidate decision payload must be a dict")
    if str(payload.get("schema_kind") or "") != SCHEMA_KIND_CANDIDATE_DECISION:
        raise ValueError(f"schema_kind must be {SCHEMA_KIND_CANDIDATE_DECISION}")
    if str(payload.get("schema_version") or "") != CANDIDATE_ENGINE_SCHEMA_VERSION:
        raise ValueError(f"unsupported candidate decision schema_version: {payload.get('schema_version')}")
    normalize_strategy_mode(payload.get("mode"))
    if not isinstance(payload.get("accepted"), bool):
        raise ValueError("candidate decision accepted must be bool")
    rejects = payload.get("rejects")
    if not isinstance(rejects, list):
        raise ValueError("candidate decision rejects must be a list")
    payload["rejects"] = [normalize_candidate_reject(item) for item in rejects]
    return payload


def build_candidate_decision(
    *,
    mode: StrategyMode | str,
    symbol: str,
    contract_symbol: str | None = None,
    accepted: bool,
    rejects: list[dict[str, Any] | CandidateReject] | None = None,
    score: float | None = None,
    rank_key: dict[str, Any] | None = None,
    normalized_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reject_payloads = [normalize_candidate_reject(item) for item in (rejects or [])]
    out: dict[str, Any] = {
        "schema_kind": SCHEMA_KIND_CANDIDATE_DECISION,
        "schema_version": CANDIDATE_ENGINE_SCHEMA_VERSION,
        "mode": normalize_strategy_mode(mode),
        "symbol": str(symbol or "").strip().upper(),
        "contract_symbol": str(contract_symbol or "").strip(),
        "accepted": bool(accepted),
        "rejects": reject_payloads,
    }
    if score is not None:
        out["score"] = float(score)
    if isinstance(rank_key, dict):
        out["rank_key"] = dict(rank_key)
    if isinstance(normalized_input, dict):
        out["normalized_input"] = dict(normalized_input)
    return validate_candidate_decision_payload(out)




def build_candidate_rank_key(
    row: dict[str, Any] | Any,
    *,
    mode: StrategyMode | str,
) -> dict[str, Any]:
    mode_norm = normalize_strategy_mode(mode)
    src = row if isinstance(row, dict) else {}
    annual = _first_float(
        src,
        "annualized_net_return_on_cash_basis"
        if mode_norm == "put"
        else "annualized_net_premium_return",
    )
    net = _first_float(src, "net_income")
    return {
        "annualized_return": annual,
        "period_net_return": _candidate_period_return(src, mode=mode_norm),
        "net_income": net,
        "sort_tuple": _candidate_recommendation_sort_tuple(
            src,
            mode=mode_norm,
            annualized_return=annual,
            net_income=net,
        ),
    }


def rank_candidate_rows(
    rows: list[dict[str, Any]],
    *,
    mode: StrategyMode | str,
    sell_put_ranking_profile: str | None = None,
    near_return_threshold: float = OPENING_CANDIDATE_NEAR_RETURN_THRESHOLD,
) -> list[dict[str, Any]]:
    mode_norm = normalize_strategy_mode(mode)
    sell_put_ranking_profile = candidate_ranking_profile(
        rows, mode=mode_norm, explicit_profile=sell_put_ranking_profile,
    )
    if sell_put_ranking_profile not in SELL_PUT_RANKING_PROFILES:
        raise ValueError(
            f"unsupported CSP ranking profile: {sell_put_ranking_profile}"
        )
    if mode_norm == "call" and sell_put_ranking_profile != "current_tie_break":
        raise ValueError("CSP ranking profiles cannot rank CC rows")
    if (
        isinstance(near_return_threshold, bool)
        or not isinstance(near_return_threshold, (int, float))
        or not math.isfinite(float(near_return_threshold))
        or float(near_return_threshold) < 0
    ):
        raise ValueError("near_return_threshold must be a finite non-negative number")
    threshold = float(near_return_threshold)
    normalized_rows = [r for r in rows if isinstance(r, dict)]
    grouped: dict[str, list[dict[str, Any]]] = {}
    group_order: list[str] = []
    for row in normalized_rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        group_key = symbol or str(
            row.get("contract_symbol") or row.get("option_symbol") or ""
        )
        if group_key not in grouped:
            grouped[group_key] = []
            group_order.append(group_key)
        grouped[group_key].append(row)

    period_return_fn = (
        _sell_put_period_return if mode_norm == "put" else _covered_call_period_return
    )
    within_ranked = {
        key: rank_same_symbol_candidates(
            grouped[key], mode=mode_norm, near_return_threshold=threshold,
        )
        for key in group_order
    }
    representatives = [within_ranked[key][0] for key in group_order]
    if mode_norm == "put" and sell_put_ranking_profile == "concentration_first":
        concentration_groups: dict[tuple[bool, float], list[dict[str, Any]]] = {}
        for row in representatives:
            concentration_groups.setdefault(
                _sell_put_concentration_sort(row), []
            ).append(row)
        ranked_representatives = [
            row
            for concentration in sorted(concentration_groups)
            for row in _rank_return_bands(
                concentration_groups[concentration],
                period_return_fn=_sell_put_period_return,
                tie_key=_sell_put_cross_symbol_tie_key_without_concentration,
                near_return_threshold=threshold,
            )
        ]
    else:
        cross_tie_key = (
            _sell_put_option_market_cross_symbol_tie_key
            if mode_norm == "put"
            and sell_put_ranking_profile == "option_market_concentration"
            else _sell_put_cross_symbol_tie_key_without_concentration
            if mode_norm == "put"
            and sell_put_ranking_profile == "without_concentration"
            else _sell_put_cross_symbol_tie_key
            if mode_norm == "put"
            else _covered_call_cross_symbol_tie_key
        )
        ranked_representatives = _rank_return_bands(
            representatives,
            period_return_fn=period_return_fn,
            tie_key=cross_tie_key,
            near_return_threshold=threshold,
        )
    remainder = [
        row
        for key in group_order
        for row in within_ranked[key][1:]
    ]
    return [*ranked_representatives, *remainder]


def select_best_candidate_per_symbol(
    rows: list[dict[str, Any]],
    *,
    mode: StrategyMode | str,
) -> list[dict[str, Any]]:
    """Return one highest-ranked hard-gate-passing contract per underlying."""
    ranked = rank_candidate_rows(rows, mode=mode)
    seen: set[str] = set()
    selected: list[dict[str, Any]] = []
    for row in ranked:
        symbol = str(row.get("symbol") or "").strip().upper()
        key = symbol or str(row.get("contract_symbol") or row.get("option_symbol") or "")
        if key not in seen:
            seen.add(key)
            selected.append(row)
    return selected
