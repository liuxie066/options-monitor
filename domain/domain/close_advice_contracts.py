"""Pure leaf contracts and numeric helpers shared by close_advice and position_advice."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


DEFAULT_CLOSE_POLICY = "v4"
STRICT_CLOSE_POLICY_VERSION = "remaining_yield_capture.v3"
V4_CLOSE_POLICY_VERSION = "remaining_yield_capture.v4"
CLOSE_POLICY_VERSIONS = {"v3": STRICT_CLOSE_POLICY_VERSION, "v4": V4_CLOSE_POLICY_VERSION}
STRICT_MIN_NET_CAPTURE_RATIO = 0.80
STRICT_MAX_REMAINING_ANNUALIZED_RETURN = 0.10
EXPIRY_HOLD_MAX_TRADING_SESSIONS = 3
EXPIRY_HOLD_MAX_ABS_DELTA = 0.05

RECOMMENDATION_CLOSE = "close"
RECOMMENDATION_HOLD = "hold"
RECOMMENDATION_NOT_EVALUABLE = "not_evaluable"

DECISION_EVIDENCE_COMPLETE = "complete"
DECISION_EVIDENCE_NOT_EVALUABLE = "not_evaluable"

FEE_USABLE_STATUSES = frozenset(
    {"schedule_estimate", "conservative_estimate"}
)


def safe_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        if value in (None, ""):
            return None
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def safe_int(value: Any) -> int | None:
    parsed = safe_float(value)
    if parsed is None or not parsed.is_integer():
        return None
    return int(parsed)


@dataclass(frozen=True)
class CloseAdviceInput:
    account: str
    position_lot_id: str | None
    symbol: str
    option_type: str
    side: str
    expiration: str | None
    strike: float | None
    contracts_open: int | None
    premium: float | None
    bid: float | None = None
    ask: float | None = None
    dte: int | None = None
    multiplier: float | None = None
    spot: float | None = None
    currency: str | None = None
    original_dte: int | None = None
    estimated_open_fee: float | None = None
    estimated_close_fee: float | None = None
    fee_calc_status: str | None = None
    fee_calc_basis: str | None = None
    delta: float | None = None
    remaining_trading_sessions: int | None = None
    remaining_trading_sessions_min: int | None = None
    remaining_trading_sessions_max: int | None = None
    input_source: str = "ledger"
    input_id: str | None = None
    input_as_of_utc: str | None = None
    policy_version: str = DEFAULT_CLOSE_POLICY


@dataclass(frozen=True)
class UserProvidedCloseAdviceInput:
    """Account-free close scenario input; economics match CloseAdviceInput."""

    symbol: str
    option_type: str
    side: str
    expiration: str | None
    strike: float | None
    contracts_open: int | None
    premium: float | None
    bid: float | None = None
    ask: float | None = None
    dte: int | None = None
    multiplier: float | None = None
    spot: float | None = None
    currency: str | None = None
    original_dte: int | None = None
    estimated_open_fee: float | None = None
    estimated_close_fee: float | None = None
    fee_calc_status: str | None = None
    fee_calc_basis: str | None = None
    delta: float | None = None
    remaining_trading_sessions: int | None = None
    remaining_trading_sessions_min: int | None = None
    remaining_trading_sessions_max: int | None = None
    input_source: str = "user_provided"
    input_id: str | None = None
    input_as_of_utc: str | None = None
    policy_version: str = DEFAULT_CLOSE_POLICY
