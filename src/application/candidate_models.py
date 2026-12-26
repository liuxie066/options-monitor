from __future__ import annotations

import ast
import math
from numbers import Real

from dataclasses import dataclass
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pandas as pd

from domain.domain.option_position_identity import normalize_currency
from domain.domain.trade_contract_identity import require_option_multiplier


def _is_missing_scalar(value: Any) -> bool:
    if value is None:
        return True
    if type(value) is float:
        return math.isnan(value)
    if isinstance(value, (int, str, bool)):
        return False
    pd_mod = sys.modules.get("pandas")
    if pd_mod is not None:
        try:
            return bool(pd_mod.isna(value))
        except Exception:
            return False
    return False


def _opening_reason_codes(value: Any) -> list[str] | str:
    # The required-data CSV stores Python list literals; in-memory provider
    # frames carry lists. Decode at the input boundary, not in report renderers.
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            decoded = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            decoded = None
        if isinstance(decoded, list) and all(isinstance(code, str) for code in decoded):
            return decoded
    if isinstance(value, (list, tuple)) and all(isinstance(code, str) for code in value):
        return list(value)
    return str(value or "").strip()


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) is float:
        return None if math.isnan(value) else value
    if type(value) is int and value.bit_length() <= 63:
        return float(value)
    try:
        parsed = float(value)
        return None if math.isnan(parsed) else parsed
    except Exception:
        pass
    pd_mod = sys.modules.get("pandas")
    if pd_mod is None:
        return None
    try:
        coerced = pd_mod.to_numeric(value, errors="coerce")
        return None if pd_mod.isna(coerced) else float(coerced)
    except Exception:
        return None


def _as_int(value: Any) -> int | None:
    numeric = _as_float(value)
    if numeric is None:
        return None
    try:
        return int(numeric)
    except Exception:
        return None


@dataclass(frozen=True)
class CandidateContractInput:
    mode: str
    symbol: str
    market: str
    option_type: str
    expiration: str
    contract_symbol: str
    currency: str
    dte: int | None
    strike: float | None
    spot: float | None
    spot_update_time: str
    spot_observed_at_utc: str
    spot_age_seconds: float | None
    market_state: str
    underlier_observation_status: str
    underlier_observation_reason_code: str
    bid: float | None
    ask: float | None
    last_price: float | None
    mid: float | None
    last_price_update_time: str
    last_price_observed_at_utc: str
    last_price_age_seconds: float | None
    last_price_activity_status: str
    snapshot_requested_at_utc: str
    snapshot_received_at_utc: str
    snapshot_age_seconds: float | None
    price_tick: float | None
    open_interest: float | None
    volume: float | None
    implied_volatility: float | None
    realized_volatility_20: float | None
    realized_volatility_60: float | None
    realized_volatility_120: float | None
    term_matched_rv: float | None
    term_matched_rv_status: str
    term_matched_rv_reason: str
    term_matched_rv_input_hash: str
    delta: float | None
    option_standard_type: str
    stock_owner: str
    stock_type: str
    option_sec_status: str
    option_suspension: bool | None
    chain_multiplier: float | None
    snapshot_multiplier: float | None
    multiplier: float | None
    opening_contract_status: str
    opening_contract_reason_codes: list[str] | str
    delta_source: str | None = None
    delta_unit: str | None = None
    delta_reason_code: str | None = None

    @classmethod
    def from_row(cls, row: pd.Series, *, mode: str) -> "CandidateContractInput":
        multipliers: dict[str, int | None] = {}
        for field in ("multiplier", "chain_multiplier", "snapshot_multiplier"):
            try:
                multipliers[field] = require_option_multiplier(row.get(field))
            except (TypeError, ValueError):
                multipliers[field] = None
        def delta_text(field: str) -> str | None:
            value = row.get(field)
            if _is_missing_scalar(value):
                return None
            return str(value).strip() or None

        raw_delta = row.get("delta")
        delta_reason = delta_text("delta_reason_code")
        if isinstance(raw_delta, bool) or (raw_delta is not None and not isinstance(raw_delta, Real)):
            delta = None
            delta_reason = delta_reason or "delta_invalid_type"
        elif raw_delta is None:
            delta = None
        elif not math.isfinite(raw_delta):
            delta = None
            delta_reason = delta_reason or "delta_non_finite"
        else:
            delta = float(raw_delta)
        return cls(
            mode=str(mode),
            symbol=str(row.get("symbol") or "").strip().upper(),
            market=str(row.get("market") or "").strip().upper(),
            option_type=str(row.get("option_type") or "").strip().lower(),
            expiration=str(row.get("expiration") or "").strip(),
            contract_symbol=str(row.get("contract_symbol") or "").strip(),
            currency=normalize_currency(row.get("currency")),
            dte=_as_int(row.get("dte")),
            strike=_as_float(row.get("strike")),
            spot=_as_float(row.get("spot")),
            spot_update_time=str(row.get("spot_update_time") or "").strip(),
            spot_observed_at_utc=str(row.get("spot_observed_at_utc") or "").strip(),
            spot_age_seconds=_as_float(row.get("spot_age_seconds")),
            market_state=str(row.get("market_state") or "").strip(),
            underlier_observation_status=str(row.get("underlier_observation_status") or "").strip(),
            underlier_observation_reason_code=str(row.get("underlier_observation_reason_code") or "").strip(),
            bid=_as_float(row.get("bid")),
            ask=_as_float(row.get("ask")),
            last_price=_as_float(row.get("last_price")),
            mid=_as_float(row.get("mid")),
            last_price_update_time=str(row.get("last_price_update_time") or "").strip(),
            last_price_observed_at_utc=str(row.get("last_price_observed_at_utc") or "").strip(),
            last_price_age_seconds=_as_float(row.get("last_price_age_seconds")),
            last_price_activity_status=str(row.get("last_price_activity_status") or "").strip(),
            snapshot_requested_at_utc=str(row.get("snapshot_requested_at_utc") or "").strip(),
            snapshot_received_at_utc=str(row.get("snapshot_received_at_utc") or "").strip(),
            snapshot_age_seconds=_as_float(row.get("snapshot_age_seconds")),
            price_tick=_as_float(row.get("price_tick")),
            open_interest=_as_float(row.get("open_interest")),
            volume=_as_float(row.get("volume")),
            implied_volatility=_as_float(row.get("implied_volatility")),
            realized_volatility_20=_as_float(row.get("realized_volatility_20")),
            realized_volatility_60=_as_float(row.get("realized_volatility_60")),
            realized_volatility_120=_as_float(row.get("realized_volatility_120")),
            term_matched_rv=_as_float(row.get("term_matched_rv")),
            term_matched_rv_status=str(row.get("term_matched_rv_status") or "").strip(),
            term_matched_rv_reason=str(row.get("term_matched_rv_reason") or "").strip(),
            term_matched_rv_input_hash=str(row.get("term_matched_rv_input_hash") or "").strip(),
            delta=delta,
            delta_source=delta_text("delta_source"),
            delta_unit=delta_text("delta_unit"),
            delta_reason_code=delta_reason,
            option_standard_type=str(row.get("option_standard_type") or "").strip(),
            stock_owner=str(row.get("stock_owner") or "").strip(),
            stock_type=str(row.get("stock_type") or "").strip(),
            option_sec_status=str(row.get("option_sec_status") or "").strip(),
            option_suspension=(None if _is_missing_scalar(row.get("option_suspension")) else bool(row.get("option_suspension"))),
            chain_multiplier=multipliers["chain_multiplier"],
            snapshot_multiplier=multipliers["snapshot_multiplier"],
            multiplier=multipliers["multiplier"],
            opening_contract_status=str(row.get("opening_contract_status") or "").strip(),
            opening_contract_reason_codes=_opening_reason_codes(row.get("opening_contract_reason_codes")),
        )

    def to_gate_payload(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "market": self.market,
            "option_type": self.option_type,
            "expiration": self.expiration,
            "contract_symbol": self.contract_symbol,
            "currency": self.currency,
            "dte": self.dte,
            "strike": self.strike,
            "spot": self.spot,
            "spot_update_time": self.spot_update_time,
            "spot_observed_at_utc": self.spot_observed_at_utc,
            "spot_age_seconds": self.spot_age_seconds,
            "market_state": self.market_state,
            "underlier_observation_status": self.underlier_observation_status,
            "underlier_observation_reason_code": self.underlier_observation_reason_code,
            "bid": self.bid,
            "ask": self.ask,
            "last_price": self.last_price,
            "mid": self.mid,
            "last_price_update_time": self.last_price_update_time,
            "last_price_observed_at_utc": self.last_price_observed_at_utc,
            "last_price_age_seconds": self.last_price_age_seconds,
            "last_price_activity_status": self.last_price_activity_status,
            "snapshot_requested_at_utc": self.snapshot_requested_at_utc,
            "snapshot_received_at_utc": self.snapshot_received_at_utc,
            "quote_update_time": None,
            "quote_observed_at_utc": self.snapshot_received_at_utc,
            "snapshot_age_seconds": self.snapshot_age_seconds,
            "price_tick": self.price_tick,
            "open_interest": self.open_interest,
            "volume": self.volume,
            "implied_volatility": self.implied_volatility,
            "realized_volatility_20": self.realized_volatility_20,
            "realized_volatility_60": self.realized_volatility_60,
            "realized_volatility_120": self.realized_volatility_120,
            "term_matched_rv": self.term_matched_rv,
            "term_matched_rv_status": self.term_matched_rv_status,
            "term_matched_rv_reason": self.term_matched_rv_reason,
            "term_matched_rv_input_hash": self.term_matched_rv_input_hash,
            "delta": self.delta,
            "delta_source": self.delta_source,
            "delta_unit": self.delta_unit,
            "delta_reason_code": self.delta_reason_code,
            "option_standard_type": self.option_standard_type,
            "stock_owner": self.stock_owner,
            "stock_type": self.stock_type,
            "option_sec_status": self.option_sec_status,
            "option_suspension": self.option_suspension,
            "chain_multiplier": self.chain_multiplier,
            "snapshot_multiplier": self.snapshot_multiplier,
            "multiplier": self.multiplier,
            "opening_contract_status": self.opening_contract_status,
            "opening_contract_reason_codes": self.opening_contract_reason_codes,
        }


@dataclass(frozen=True)
class CandidateBaseValues:
    dte: int
    strike: float
    open_interest: float | None
    volume: float | None
    spread: float | None
    spread_ratio: float | None
