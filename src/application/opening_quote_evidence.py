from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from numbers import Real

from domain.domain.opening_quote_policy import evaluate_option_quote_integrity
from domain.domain.trade_contract_identity import require_option_multiplier
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from src.application.opend_normalize import normalize_iv
from src.application.payload_helpers import text as _text


OPENING_UNDERLIER_OBSERVATION_SCHEMA = "opening_underlier_observation.v1"
OPENING_OPTION_OBSERVATION_SCHEMA = "opening_option_observation.v2"
OPENING_QUOTE_MAX_AGE_SECONDS = 300

_MARKET_TIMEZONES = {
    "US": ZoneInfo("America/New_York"),
    "HK": ZoneInfo("Asia/Hong_Kong"),
}
_CONTINUOUS_MARKET_STATES = frozenset({"MORNING", "AFTERNOON"})
_NON_CONTINUOUS_MARKET_STATES = frozenset(
    {
        "NONE",
        "AUCTION",
        "WAITING_OPEN",
        "REST",
        "CLOSED",
        "PRE_MARKET_BEGIN",
        "PRE_MARKET_END",
        "AFTER_HOURS_BEGIN",
        "AFTER_HOURS_END",
        "NIGHT_OPEN",
        "NIGHT_END",
        "HK_CAS",
        "CLOSE_AUCTION",
        "AFTERNOON_END",
        "NIGHT",
        "OVERNIGHT_BEGIN",
        "OVERNIGHT_END",
        "OVERNIGHT",
        "TRADE_AT_LAST",
        "TRADE_AUCTION",
    }
)
_MISSING_ENUM_VALUES = frozenset({"", "N/A", "NONE", "NAN", "UNKNOWN"})
_OPEND_OPTION_SECURITY_TYPE = "DRVT"


def _enum(value: Any) -> str:
    return _text(value).upper()


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive_int(value: Any) -> int | None:
    try:
        return require_option_multiplier(value)
    except (TypeError, ValueError):
        return None


def _optional_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    raw = _text(value).lower()
    if raw in {"true", "yes"}:
        return True
    if raw in {"false", "no"}:
        return False
    return None


def _parse_opend_time(value: Any, *, market: str) -> datetime | None:
    timezone_value = _MARKET_TIMEZONES.get(market)
    if timezone_value is None:
        return None
    raw = _text(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone_value)
    return parsed.astimezone(timezone.utc)


def _parse_receipt_time(value: Any) -> datetime | None:
    """Parse an OM-recorded UTC receipt timestamp.

    Receipt timestamps are recorded by OM itself in UTC ISO form, so they must
    carry an explicit timezone; naive values are rejected rather than guessed.
    """

    if isinstance(value, datetime):
        parsed = value
    else:
        raw = _text(value)
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _utc_now(now_utc: datetime | None) -> datetime:
    value = now_utc or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class OpeningUnderlierObservation:
    schema_version: str
    code: str
    market: str
    last_price: float | None
    update_time: str | None
    observed_at_utc: str | None
    age_seconds: float | None
    market_state: str | None
    sec_status: str | None
    suspension: bool | None
    status: str
    reason_code: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "OpeningUnderlierObservation":
        if value.get("schema_version") != OPENING_UNDERLIER_OBSERVATION_SCHEMA:
            raise ValueError("underlier observation schema mismatch")
        return cls(
            schema_version=OPENING_UNDERLIER_OBSERVATION_SCHEMA,
            code=_text(value.get("code")).upper(),
            market=_enum(value.get("market")),
            last_price=_finite_float(value.get("last_price")),
            update_time=_text(value.get("update_time")) or None,
            observed_at_utc=_text(value.get("observed_at_utc")) or None,
            age_seconds=_finite_float(value.get("age_seconds")),
            market_state=_enum(value.get("market_state")) or None,
            sec_status=_enum(value.get("sec_status")) or None,
            suspension=_optional_bool(value.get("suspension")),
            status=_text(value.get("status")),
            reason_code=_text(value.get("reason_code")) or None,
        )


def normalize_underlier_observation(
    *,
    code: str,
    market: str,
    snapshot_row: Mapping[str, Any] | None,
    market_state_row: Mapping[str, Any] | None,
    now_utc: datetime | None = None,
    max_age_seconds: int = OPENING_QUOTE_MAX_AGE_SECONDS,
) -> OpeningUnderlierObservation:
    market_code = _enum(market)
    expected_code = _text(code).upper()
    snapshot = dict(snapshot_row or {})
    state = dict(market_state_row or {})
    snapshot_code = _text(snapshot.get("code")).upper()
    state_code = _text(state.get("code")).upper()
    last_price = _finite_float(snapshot.get("last_price"))
    raw_update_time = _text(snapshot.get("update_time")) or None
    market_state = _enum(state.get("market_state")) or None
    sec_status = _enum(snapshot.get("sec_status")) or None
    suspension = _optional_bool(snapshot.get("suspension"))
    observed = _parse_opend_time(raw_update_time, market=market_code)
    age_seconds = (
        (_utc_now(now_utc) - observed).total_seconds()
        if observed is not None
        else None
    )

    status = "ready"
    reason_code: str | None = None
    if market_code not in _MARKET_TIMEZONES:
        status, reason_code = "data_unavailable", "underlier_market_invalid"
    elif snapshot_code != expected_code or state_code != expected_code:
        status, reason_code = "data_unavailable", "underlier_identity_mismatch"
    elif market_state in _NON_CONTINUOUS_MARKET_STATES:
        status, reason_code = "market_closed", "market_closed"
    elif market_state not in _CONTINUOUS_MARKET_STATES:
        status, reason_code = "data_unavailable", "market_state_missing_or_invalid"
    elif sec_status in _MISSING_ENUM_VALUES or sec_status is None:
        status, reason_code = "data_unavailable", "underlier_sec_status_missing"
    elif sec_status != "NORMAL" or suspension is True:
        status, reason_code = "data_unavailable", "underlier_security_not_normal"
    elif last_price is None or last_price <= 0:
        status, reason_code = "data_unavailable", "underlier_last_price_invalid"
    elif observed is None or age_seconds is None:
        status, reason_code = "data_unavailable", "underlier_update_time_missing_or_invalid"
    elif age_seconds < 0:
        status, reason_code = "data_unavailable", "underlier_update_time_in_future"
    elif age_seconds > int(max_age_seconds):
        status, reason_code = "data_unavailable", "underlier_quote_stale"

    return OpeningUnderlierObservation(
        schema_version=OPENING_UNDERLIER_OBSERVATION_SCHEMA,
        code=expected_code,
        market=market_code,
        last_price=last_price,
        update_time=raw_update_time,
        observed_at_utc=(observed.isoformat() if observed is not None else None),
        age_seconds=(round(age_seconds, 3) if age_seconds is not None else None),
        market_state=market_state,
        sec_status=sec_status,
        suspension=suspension,
        status=status,
        reason_code=reason_code,
    )


@dataclass(frozen=True)
class OpeningOptionObservation:
    schema_version: str
    contract_symbol: str
    status: str
    reason_codes: tuple[str, ...]
    bid: float | None
    ask: float | None
    bid_volume: float | None
    ask_volume: float | None
    last_price: float | None
    last_price_update_time: str | None
    last_price_observed_at_utc: str | None
    last_price_age_seconds: float | None
    last_price_activity_status: str
    snapshot_requested_at_utc: str | None
    snapshot_received_at_utc: str | None
    snapshot_age_seconds: float | None
    price_tick: float | None
    implied_volatility: float | None
    delta: float | None
    gamma: float | None
    theta: float | None
    vega: float | None
    rho: float | None
    open_interest: float | None
    volume: float | None
    option_standard_type: str | None
    stock_owner: str | None
    stock_type: str | None
    sec_status: str | None
    suspension: bool | None
    currency: str
    chain_multiplier: int | None
    snapshot_multiplier: int | None
    multiplier: int | None
    delta_source: str | None = None
    delta_unit: str | None = None
    delta_reason_code: str | None = None
    diagnostic_flags: tuple[str, ...] = ()
    sync_drift_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["reason_codes"] = list(self.reason_codes)
        payload["diagnostic_flags"] = list(self.diagnostic_flags)
        return payload


def _classify_last_price_activity(
    last_price_observed: datetime | None,
    last_price_age_seconds: float | None,
    max_age_seconds: int,
) -> str:
    # Latest-price activity is diagnostic only; it never gates candidate
    # readiness. OpenD ``update_time`` is the latest-price update time and does
    # not prove when bid/ask last changed.
    if last_price_observed is None:
        return "unknown"
    if last_price_age_seconds is not None and last_price_age_seconds < 0:
        return "anomalous"
    if last_price_age_seconds is not None and last_price_age_seconds <= int(max_age_seconds):
        return "recent"
    return "quiet"


def _evaluate_option_delta_evidence(
    snapshot: Mapping[str, Any],
    chain: Mapping[str, Any],
    *,
    contract_symbol: str,
    snapshot_code: str,
    stock_owner: str | None,
    expected_owner: str,
) -> tuple[float | None, str | None, str | None, str | None]:
    # Only the canonical provider field certifies provenance. An alias remains
    # display-compatible, but cannot establish evidence for the ordinary gate.
    raw_delta = snapshot.get("option_delta", snapshot.get("delta"))
    delta = (
        _finite_float(raw_delta)
        if not isinstance(raw_delta, bool) and (
            "option_delta" not in snapshot or isinstance(raw_delta, Real)
        )
        else None
    )
    if "option_delta" not in snapshot or not (
        contract_symbol and snapshot_code == contract_symbol
        and stock_owner == _text(expected_owner).upper()
    ):
        return delta, None, None, "delta_source_unverified"
    delta_source = "opend_market_snapshot.option_delta"
    delta_unit = "fraction"
    delta_reason_code = None
    if raw_delta is None:
        delta_reason_code = "delta_missing"
    elif isinstance(raw_delta, bool) or not isinstance(raw_delta, Real):
        delta_reason_code = "delta_invalid_type"
    elif delta is None:
        delta_reason_code = "delta_non_finite"
    elif abs(delta) > 1:
        delta_reason_code = "delta_out_of_range"
    elif (_enum(chain.get("option_type")) == "PUT" and delta > 0) or (
        _enum(chain.get("option_type")) == "CALL" and delta < 0
    ):
        delta_reason_code = "delta_sign_invalid"
    return delta, delta_source, delta_unit, delta_reason_code


def _resolve_option_multipliers(
    chain: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> tuple[int | None, set[int], int | None, int | None]:
    chain_multiplier = _positive_int(chain.get("lot_size"))
    snapshot_multiplier_values = {
        value
        for value in (
            _positive_int(snapshot.get("option_contract_size")),
            _positive_int(snapshot.get("option_contract_multiplier")),
        )
        if value is not None
    }
    snapshot_multiplier = (
        next(iter(snapshot_multiplier_values))
        if len(snapshot_multiplier_values) == 1
        and all(
            # The SDK emits N/A for an absent index-only contractMultiplier;
            # a valid contractSizeFloat still supplies the stock-option size.
            value is None or (isinstance(value, str) and value.strip().upper() in {"", "N/A"})
            or _positive_int(value) is not None
            for value in (snapshot.get("option_contract_size"), snapshot.get("option_contract_multiplier"))
        )
        else None
    )
    multiplier = (
        chain_multiplier
        if chain_multiplier is not None and chain_multiplier == snapshot_multiplier
        else None
    )
    return chain_multiplier, snapshot_multiplier_values, snapshot_multiplier, multiplier


def _is_valid_closed_market_reference(
    underlier_observation: OpeningUnderlierObservation,
    closed_market_reference: Mapping[str, Any] | None,
    decision_at: datetime,
) -> bool:
    if closed_market_reference is None:
        return False
    from domain.domain.opening_quote_policy import resolve_closed_market_reference
    try:
        reference = resolve_closed_market_reference(
            observation=underlier_observation.to_dict(),
            calendar=closed_market_reference["calendar"], now_utc=decision_at,
        )
        return reference == {key: closed_market_reference.get(key) for key in reference}
    except (KeyError, TypeError, ValueError):
        return False


def _evaluate_option_readiness_gates(
    *,
    expected_owner: str,
    market: str,
    chain: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    underlier_observation: OpeningUnderlierObservation,
    contract_symbol: str,
    snapshot_code: str,
    standard_type: str | None,
    stock_owner: str | None,
    stock_type: str | None,
    suspension: bool | None,
    sec_status: str | None,
    chain_multiplier: int | None,
    snapshot_multiplier_values: set[int],
    snapshot_multiplier: int | None,
    price_tick: float | None,
    bid: float | None,
    ask: float | None,
    implied_volatility: float | None,
    snapshot_received: datetime | None,
    snapshot_age_seconds: float | None,
    max_age_seconds: int,
    decision_at: datetime,
    closed_market_reference: Mapping[str, Any] | None,
) -> tuple[str, tuple[str, ...], tuple[str, ...], float | None]:
    reference_valid = _is_valid_closed_market_reference(
        underlier_observation, closed_market_reference, decision_at
    )
    if underlier_observation.status == "market_closed" and closed_market_reference is None:
        return "market_closed", ("market_closed",), (), None

    unavailable: list[str] = []
    ineligible: list[str] = []
    expected_owner_upper = _text(expected_owner).upper()
    if underlier_observation.status != "ready" and not reference_valid:
        unavailable.append("underlier_observation_unavailable")
    if not contract_symbol or snapshot_code != contract_symbol:
        unavailable.append("option_snapshot_identity_mismatch")
    snapshot_owner = _text(snapshot.get("stock_owner")).upper()
    if snapshot_owner and snapshot_owner != expected_owner_upper:
        unavailable.append("option_snapshot_owner_mismatch")
    if standard_type in _MISSING_ENUM_VALUES or standard_type is None:
        unavailable.append("option_standard_type_missing")
    elif standard_type != "STANDARD":
        ineligible.append("option_non_standard")
    if stock_owner is None:
        unavailable.append("option_stock_owner_missing")
    elif stock_owner != expected_owner_upper:
        ineligible.append("option_stock_owner_mismatch")
    if stock_type in _MISSING_ENUM_VALUES or stock_type is None:
        unavailable.append("option_stock_type_missing")
    elif stock_type != _OPEND_OPTION_SECURITY_TYPE:
        ineligible.append("option_stock_type_mismatch")
    if suspension is None:
        unavailable.append("option_suspension_status_missing")
    elif suspension:
        ineligible.append("option_suspended")
    if sec_status in _MISSING_ENUM_VALUES or sec_status is None:
        unavailable.append("option_sec_status_missing")
    elif sec_status != "NORMAL":
        ineligible.append("option_security_not_normal")
    if chain_multiplier is None:
        unavailable.append("option_chain_multiplier_missing")
    if len(snapshot_multiplier_values) > 1:
        unavailable.append("option_snapshot_multiplier_conflict")
    elif snapshot_multiplier is None:
        unavailable.append("option_snapshot_multiplier_missing")
    elif chain_multiplier is not None and chain_multiplier != snapshot_multiplier:
        unavailable.append("option_multiplier_conflict")
    if price_tick is None or price_tick <= 0:
        unavailable.append("option_price_tick_missing_or_invalid")
    if bid is None or bid < 0:
        unavailable.append("option_bid_missing_or_invalid")
    elif bid == 0:
        # A closed snapshot cannot prove whether the buy side was withdrawn
        # after the session. Preserve that gap instead of ruling it out.
        if closed_market_reference is not None:
            unavailable.append("closed_market_bid_unavailable")
        else:
            ineligible.append("option_no_current_bid")
    if ask is None or ask <= 0 or (bid is not None and ask < bid):
        unavailable.append("option_ask_missing_or_invalid")
    if snapshot_received is None:
        unavailable.append("option_snapshot_receipt_missing")
    elif snapshot_age_seconds is not None and snapshot_age_seconds < 0:
        unavailable.append("option_snapshot_receipt_in_future")
    elif (
        snapshot_age_seconds is not None
        and snapshot_age_seconds > int(max_age_seconds)
    ):
        unavailable.append("option_snapshot_stale")
    strike_val = _finite_float(
        chain.get("strike_price", chain.get("strike", snapshot.get("option_strike_price")))
    )
    integrity = evaluate_option_quote_integrity(
        option_type=_enum(chain.get("option_type")).lower() or None,
        bid=bid,
        ask=ask,
        strike=strike_val,
        spot=getattr(underlier_observation, "last_price", None),
        price_tick=price_tick,
        implied_volatility=implied_volatility,
        market=_enum(market),
        spot_observed_at_utc=getattr(underlier_observation, "observed_at_utc", None),
        snapshot_received_at_utc=snapshot_received,
        is_closed_market_reference=(closed_market_reference is not None),
        check_iv=False,
    )
    unavailable.extend(integrity.unavailable_reasons)
    # A fresh, identity-verified live double-zero quote already proves that
    # this contract cannot be sold. Retain the ask diagnostic for buy-side
    # consumers; no other missing evidence may use this exception.
    no_live_market = (
        closed_market_reference is None
        and underlier_observation.status == "ready"
        and bid == 0 and ask == 0
        and unavailable == ["option_ask_missing_or_invalid"]
        and ineligible == ["option_no_current_bid"]
    )
    if no_live_market:
        status = "ineligible"
        reason_codes = tuple(ineligible + unavailable)
    elif unavailable:
        status = "data_unavailable"
        reason_codes = tuple(dict.fromkeys(unavailable + ineligible))
    elif ineligible:
        status = "ineligible"
        reason_codes = tuple(dict.fromkeys(ineligible))
    else:
        status = "ready"
        reason_codes = ()
    return status, reason_codes, integrity.diagnostic_flags, integrity.sync_drift_seconds


def normalize_option_observation(
    *,
    expected_owner: str,
    market: str,
    currency: str,
    chain_row: Mapping[str, Any],
    snapshot_row: Mapping[str, Any] | None,
    underlier_observation: OpeningUnderlierObservation,
    snapshot_requested_at_utc: Any = None,
    snapshot_received_at_utc: Any = None,
    now_utc: datetime | None = None,
    max_age_seconds: int = OPENING_QUOTE_MAX_AGE_SECONDS,
    closed_market_reference: Mapping[str, Any] | None = None,
) -> OpeningOptionObservation:
    chain = dict(chain_row)
    snapshot = dict(snapshot_row or {})
    contract_symbol = _text(chain.get("code")).upper()
    snapshot_code = _text(snapshot.get("code")).upper()
    standard_type = _enum(chain.get("option_standard_type")) or None
    stock_owner = _text(chain.get("stock_owner")).upper() or None
    stock_type = _enum(chain.get("stock_type")) or None
    chain_suspension = _optional_bool(chain.get("suspension"))
    snapshot_suspension = _optional_bool(snapshot.get("suspension"))
    suspension = (
        True
        if chain_suspension is True or snapshot_suspension is True
        else False
        if chain_suspension is False and snapshot_suspension is False
        else None
    )
    sec_status = _enum(snapshot.get("sec_status")) or None
    bid = _finite_float(snapshot.get("bid_price", snapshot.get("bid")))
    ask = _finite_float(snapshot.get("ask_price", snapshot.get("ask")))
    bid_volume = _finite_float(snapshot.get("bid_vol", snapshot.get("bid_volume")))
    ask_volume = _finite_float(snapshot.get("ask_vol", snapshot.get("ask_volume")))
    last_price = _finite_float(snapshot.get("last_price"))
    raw_update_time = _text(snapshot.get("update_time")) or None
    decision_at = _utc_now(now_utc)
    last_price_observed = _parse_opend_time(raw_update_time, market=_enum(market))
    last_price_age_seconds = (
        (decision_at - last_price_observed).total_seconds()
        if last_price_observed is not None
        else None
    )
    last_price_activity_status = _classify_last_price_activity(
        last_price_observed, last_price_age_seconds, max_age_seconds
    )

    snapshot_requested = _parse_receipt_time(snapshot_requested_at_utc)
    snapshot_received = _parse_receipt_time(snapshot_received_at_utc)
    snapshot_age_seconds = (
        (decision_at - snapshot_received).total_seconds()
        if snapshot_received is not None
        else None
    )
    price_tick = _finite_float(snapshot.get("price_spread"))
    raw_iv = _finite_float(
        snapshot.get("option_implied_volatility", snapshot.get("implied_volatility"))
    )
    implied_volatility = normalize_iv(raw_iv)
    delta, delta_source, delta_unit, delta_reason_code = _evaluate_option_delta_evidence(
        snapshot,
        chain,
        contract_symbol=contract_symbol,
        snapshot_code=snapshot_code,
        stock_owner=stock_owner,
        expected_owner=expected_owner,
    )
    gamma = _finite_float(snapshot.get("option_gamma", snapshot.get("gamma")))
    theta = _finite_float(snapshot.get("option_theta", snapshot.get("theta")))
    vega = _finite_float(snapshot.get("option_vega", snapshot.get("vega")))
    rho = _finite_float(snapshot.get("option_rho", snapshot.get("rho")))
    open_interest = _finite_float(
        snapshot.get("option_open_interest", snapshot.get("open_interest"))
    )
    volume = _finite_float(snapshot.get("volume"))
    chain_multiplier, snapshot_multiplier_values, snapshot_multiplier, multiplier = (
        _resolve_option_multipliers(chain, snapshot)
    )
    status, reason_codes, diagnostic_flags, sync_drift_seconds = (
        _evaluate_option_readiness_gates(
            expected_owner=expected_owner,
            market=market,
            chain=chain,
            snapshot=snapshot,
            underlier_observation=underlier_observation,
            contract_symbol=contract_symbol,
            snapshot_code=snapshot_code,
            standard_type=standard_type,
            stock_owner=stock_owner,
            stock_type=stock_type,
            suspension=suspension,
            sec_status=sec_status,
            chain_multiplier=chain_multiplier,
            snapshot_multiplier_values=snapshot_multiplier_values,
            snapshot_multiplier=snapshot_multiplier,
            price_tick=price_tick,
            bid=bid,
            ask=ask,
            implied_volatility=implied_volatility,
            snapshot_received=snapshot_received,
            snapshot_age_seconds=snapshot_age_seconds,
            max_age_seconds=max_age_seconds,
            decision_at=decision_at,
            closed_market_reference=closed_market_reference,
        )
    )

    return OpeningOptionObservation(
        schema_version=OPENING_OPTION_OBSERVATION_SCHEMA,
        contract_symbol=contract_symbol,
        status=status,
        reason_codes=reason_codes,
        bid=bid,
        ask=ask,
        bid_volume=bid_volume,
        ask_volume=ask_volume,
        last_price=last_price,
        last_price_update_time=raw_update_time,
        last_price_observed_at_utc=(
            last_price_observed.isoformat() if last_price_observed is not None else None
        ),
        last_price_age_seconds=(
            round(last_price_age_seconds, 3)
            if last_price_age_seconds is not None
            else None
        ),
        last_price_activity_status=last_price_activity_status,
        snapshot_requested_at_utc=(
            snapshot_requested.isoformat() if snapshot_requested is not None else None
        ),
        snapshot_received_at_utc=(
            snapshot_received.isoformat() if snapshot_received is not None else None
        ),
        snapshot_age_seconds=(
            round(snapshot_age_seconds, 3) if snapshot_age_seconds is not None else None
        ),
        price_tick=price_tick,
        implied_volatility=implied_volatility,
        delta=delta,
        delta_source=delta_source,
        delta_unit=delta_unit,
        delta_reason_code=delta_reason_code,
        gamma=gamma,
        theta=theta,
        vega=vega,
        rho=rho,
        open_interest=open_interest,
        volume=volume,
        option_standard_type=standard_type,
        stock_owner=stock_owner,
        stock_type=stock_type,
        sec_status=sec_status,
        suspension=suspension,
        currency=_enum(currency),
        chain_multiplier=chain_multiplier,
        snapshot_multiplier=snapshot_multiplier,
        multiplier=multiplier,
        diagnostic_flags=diagnostic_flags,
        sync_drift_seconds=sync_drift_seconds,
    )


def _live_book_mid_unavailable_reason(snapshot, observation, valuation_at_ms):
    """Validate valuation-only evidence without changing transaction readiness."""
    from decimal import Decimal, InvalidOperation
    from domain.domain.performance.strategy_evaluation import validate_intraday_live_book_calendar

    if snapshot.get("quote_status") != "intraday_live_book_mid":
        return "valuation_live_book_status_invalid"
    if observation.suspension is not False or observation.sec_status != "NORMAL":
        return "valuation_security_not_normal"
    if observation.status != "data_unavailable" or observation.reason_code != "underlier_quote_stale":
        return "valuation_live_book_requires_stale_trade"
    received = _parse_receipt_time(snapshot.get("snapshot_received_at_utc"))
    if received is None:
        return "valuation_snapshot_receipt_missing_or_invalid"
    received_ms = int(received.timestamp() * 1000)
    age = valuation_at_ms - received_ms
    if age < 0:
        return "valuation_snapshot_receipt_in_future"
    if age > 300_000:
        return "valuation_snapshot_receipt_stale"
    requested_raw = snapshot.get("snapshot_requested_at_utc")
    if requested_raw is not None:
        requested = _parse_receipt_time(requested_raw)
        if requested is None or requested > received:
            return "valuation_snapshot_request_invalid"
    try:
        observed = datetime.fromisoformat(observation.observed_at_utc)
        original_stamp = datetime.fromisoformat(str(snapshot["quote_observation"].get("observed_at_utc")))
        if (original_stamp.utcoffset() is None
                or int(original_stamp.timestamp() * 1000) != int(observed.timestamp() * 1000)):
            return "quote_observation_time_mismatch"
        if int(observed.timestamp() * 1000) > received_ms:
            return "underlier_update_time_in_future"
        if int(snapshot.get("quote_time_ms")) != received_ms:
            return "quote_observation_time_mismatch"
        rights = snapshot.get("quote_rights_evidence")
        if not isinstance(rights, Mapping):
            return "valuation_quote_rights_missing"
        rights_at = _parse_receipt_time(rights.get("received_at_utc"))
        if (rights.get("status") != "ok" or rights.get("market") != observation.market
                or rights.get("underlier_right") not in {"LV1", "LV2", "LV3"}
                or rights_at is None
                or not 0 <= valuation_at_ms - int(rights_at.timestamp() * 1000) <= 300_000):
            return "valuation_quote_rights_invalid"
        book = snapshot.get("orderbook_evidence")
        if not isinstance(book, Mapping):
            return "valuation_orderbook_missing"
        if isinstance(book.get("last_price"), bool):
            return "quote_price_invalid"
        def number(raw):
            if isinstance(raw, bool):
                raise ValueError("valuation_orderbook_invalid")
            value = Decimal(str(raw))
            if not value.is_finite() or value <= 0:
                raise ValueError("valuation_orderbook_invalid")
            return value
        bid, ask = number(book.get("bid_price")), number(book.get("ask_price"))
        if bid > ask:
            return "valuation_orderbook_crossed"
        for key in ("bid_vol", "ask_vol"):
            raw = book.get(key)
            if raw is not None and not (isinstance(raw, str) and raw.strip() in {"", "N/A"}):
                number(raw)
        mid = (bid + ask) / Decimal("2")
        spread = (ask - bid) / mid
        if spread > Decimal("0.03"):
            return "valuation_orderbook_spread_too_wide"
        if Decimal(str(snapshot.get("spot"))) != mid:
            return "valuation_orderbook_mid_mismatch"
        validate_intraday_live_book_calendar(
            market=observation.market, market_state=observation.market_state,
            observed_at_utc=observed, received_at_utc=received,
            now_utc=datetime.fromtimestamp(valuation_at_ms / 1000, timezone.utc),
            calendar=snapshot.get("session_calendar_evidence"), at_ms=valuation_at_ms,
        )
    except (ValueError, TypeError, InvalidOperation, OverflowError) as exc:
        return str(exc) or "valuation_live_book_evidence_invalid"
    return None


def stock_valuation_quote_unavailable_reason(
    snapshot: Mapping[str, Any], valuation_at_ms: int, *, expected_currency: str | None = None,
    allow_intraday_live_book_mid: bool = False,
) -> str | None:
    """Revalidate original observations with the canonical quote-age policy.

    Closed quotes without an explicit validated carry receipt remain unavailable;
    receiving them today must not make their market time fresh.
    """
    from decimal import Decimal, InvalidOperation
    from domain.domain.ledger.position_fields import norm_symbol

    try:
        spot = Decimal(str(snapshot.get("spot")))
        if not spot.is_finite() or spot <= 0 or not norm_symbol(snapshot.get("symbol")):
            return 'quote_price_or_symbol_invalid'
    except (InvalidOperation, ValueError, TypeError):
        return 'quote_price_invalid'
    from domain.domain.symbol_identity import symbol_currency, symbol_market

    currency = expected_currency or symbol_currency(norm_symbol(snapshot.get("symbol")))
    if snapshot.get("currency") and snapshot["currency"] != currency:
        return 'quote_currency_mismatch'
    if snapshot.get("price_field") == "bid_ask_mid" and snapshot.get("market_evidence") is not None:
        return "valuation_live_book_evidence_conflict"
    market_evidence = snapshot.get("market_evidence")
    if isinstance(market_evidence, dict):
        from domain.domain.performance.strategy_evaluation import eligible_stock_marks

        try:
            marks = eligible_stock_marks(market=market_evidence, at_ms=valuation_at_ms)
            matched = any(
                norm_symbol(mark.get("symbol")) == norm_symbol(snapshot.get("symbol"))
                and mark.get("currency") == currency
                and Decimal(str(mark.get("price"))) == Decimal(str(snapshot.get("spot")))
                and int(snapshot.get("quote_time_ms")) == int(
                    mark["effective_at_ms"] if mark.get("effective_at_ms") is not None
                    else mark["available_at_ms"])
                for mark in marks
            )
            return None if matched else 'quote_mark_price_currency_or_time_mismatch'
        except (ValueError, TypeError, InvalidOperation) as exc:
            return str(exc) or 'quote_market_evidence_invalid'
    evidence = snapshot.get("quote_observation")
    if not isinstance(evidence, Mapping):
        # Frozen inputs must explicitly carry a qualification receipt, not just
        # a scalar with a caller-selected 'fresh' label.
        return 'quote_qualification_receipt_missing'
    if evidence.get("market") != symbol_market(snapshot.get("symbol")):
        return "quote_observation_market_mismatch"
    if isinstance(evidence.get("last_price"), bool):
        return "quote_price_invalid"
    try:
        if (symbol_currency(norm_symbol(evidence.get("code"))) != currency
                or norm_symbol(evidence.get("code")) != norm_symbol(snapshot.get("symbol"))
                or (snapshot.get("price_field") != "bid_ask_mid"
                    and Decimal(str(evidence.get("last_price"))) != spot)):
            return 'quote_observation_identity_or_price_mismatch'
        market_stamp = datetime.fromisoformat(str(evidence.get("observed_at_utc")))
        if market_stamp.utcoffset() is None or (snapshot.get("price_field") != "bid_ask_mid"
                and int(market_stamp.timestamp() * 1000) != int(snapshot.get("quote_time_ms"))):
            return 'quote_observation_time_mismatch'
    except (ValueError, TypeError, InvalidOperation):
        return 'quote_observation_invalid'
    valuation_at = datetime.fromtimestamp(valuation_at_ms / 1000, timezone.utc)
    observation = normalize_underlier_observation(
        code=str(evidence.get("code") or ""), market=str(evidence.get("market") or ""),
        snapshot_row={"code": evidence.get("code"), "last_price": evidence.get("last_price"),
                      "update_time": evidence.get("update_time"), "sec_status": evidence.get("sec_status"),
                      "suspension": evidence.get("suspension")},
        market_state_row={"code": evidence.get("code"), "market_state": evidence.get("market_state")},
        now_utc=valuation_at,
    )
    if snapshot.get("price_field") == "bid_ask_mid":
        if not allow_intraday_live_book_mid:
            return "valuation_live_book_not_allowed"
        return _live_book_mid_unavailable_reason(snapshot, observation, valuation_at_ms)
    if observation.status != "ready" or observation.observed_at_utc is None:
        session_calendar = snapshot.get("session_calendar_evidence")
        if (
            observation.status == "data_unavailable"
            and observation.reason_code == "underlier_quote_stale"
            and observation.observed_at_utc is not None
            and observation.market == "HK"
            and observation.market_state == "AFTERNOON"
            and isinstance(session_calendar, Mapping)
        ):
            received_at = _parse_receipt_time(snapshot.get("snapshot_received_at_utc"))
            if received_at is None:
                return "valuation_snapshot_receipt_missing_or_invalid"
            receipt_age = (valuation_at_ms - int(received_at.timestamp() * 1000)) / 1000
            if receipt_age < 0:
                return "valuation_snapshot_receipt_in_future"
            if receipt_age > OPENING_QUOTE_MAX_AGE_SECONDS:
                return "valuation_snapshot_receipt_stale"
            observed_at = datetime.fromisoformat(observation.observed_at_utc)
            if int(observed_at.timestamp() * 1000) > int(received_at.timestamp() * 1000):
                return "underlier_update_time_in_future"
            from domain.domain.performance.strategy_evaluation import intraday_trading_age_from_calendar

            try:
                trading_age = intraday_trading_age_from_calendar(
                    market=observation.market,
                    observed_at_utc=observed_at,
                    now_utc=valuation_at,
                    calendar=dict(session_calendar),
                    at_ms=valuation_at_ms,
                )
            except ValueError as exc:
                return str(exc) or "session_calendar_invalid"
            if trading_age > OPENING_QUOTE_MAX_AGE_SECONDS:
                return "underlier_quote_stale"
            return (
                None
                if int(observed_at.timestamp() * 1000) == int(snapshot["quote_time_ms"])
                else "quote_observation_time_mismatch"
            )
        return observation.reason_code or observation.status
    return (None if int(datetime.fromisoformat(observation.observed_at_utc).timestamp() * 1000) == int(snapshot["quote_time_ms"])
            else 'quote_observation_time_mismatch')
