"""Pure v3 and v4 policies; all I/O and observation eligibility stay with OM."""
from __future__ import annotations

import math
from typing import Any

from domain.domain.close_advice_contracts import (
    CloseAdviceInput,
    UserProvidedCloseAdviceInput,
    DECISION_EVIDENCE_COMPLETE,
    DECISION_EVIDENCE_NOT_EVALUABLE,
    EXPIRY_HOLD_MAX_ABS_DELTA,
    EXPIRY_HOLD_MAX_TRADING_SESSIONS,
    FEE_USABLE_STATUSES,
    RECOMMENDATION_CLOSE,
    RECOMMENDATION_HOLD,
    RECOMMENDATION_NOT_EVALUABLE,
    CLOSE_POLICY_VERSIONS,
    STRICT_MAX_REMAINING_ANNUALIZED_RETURN,
    STRICT_MIN_NET_CAPTURE_RATIO,
    safe_float,
    safe_int,
)
from domain.domain.option_position_identity import normalize_account
from domain.domain.trade_contract_identity import contract_share_quantity

from .economics import remaining_max_annualized_return as _remaining_max_annualized_return
from .presentation import format_close_advice_reason


def evaluate_close_advice(inp: CloseAdviceInput) -> dict[str, Any]:
    """Evaluate a formal account/lot row; original identity guards stay in force."""
    return _evaluate_close(inp, formal_identity=True)


def evaluate_user_provided_close_advice(inp: UserProvidedCloseAdviceInput) -> dict[str, Any]:
    """Evaluate an account-free user scenario through the same economic policy."""
    return _evaluate_close(inp, formal_identity=False)


def _at_most(value: float, limit: float) -> bool:
    # Preserve inclusive decimal cutoffs after binary fee and price arithmetic.
    return value <= limit or math.isclose(value, limit, rel_tol=1e-13)


def _v4_decision(*, delta, distance, capture, low_return, sessions_min, sessions_max, sessions_valid):
    if delta is None or abs(delta) > 1 or not math.isfinite(distance):
        return RECOMMENDATION_NOT_EVALUABLE, "invalid_risk_inputs", None
    if distance <= 0:
        return RECOMMENDATION_HOLD, "option_not_otm", None
    delta = abs(delta)
    if delta >= 0.20 or _at_most(distance, 0.02):
        risk = "high"
    elif delta <= 0.05 and _at_most(0.05, distance):
        risk = "low"
    else:
        risk = "regular"
    if not _at_most(STRICT_MIN_NET_CAPTURE_RATIO, capture):
        return RECOMMENDATION_HOLD, "net_capture_below_threshold", risk
    if delta <= EXPIRY_HOLD_MAX_ABS_DELTA:
        if not sessions_valid or sessions_min <= EXPIRY_HOLD_MAX_TRADING_SESSIONS < sessions_max:
            return RECOMMENDATION_NOT_EVALUABLE, "expiry_hold_evidence_unavailable", risk
        if sessions_max <= EXPIRY_HOLD_MAX_TRADING_SESSIONS:
            return RECOMMENDATION_HOLD, "near_expiry_far_otm_hold", risk
    if low_return and risk == "high":
        return RECOMMENDATION_CLOSE, "low_return_high_risk", risk
    if risk == "high" or (low_return and risk == "regular"):
        return RECOMMENDATION_HOLD, "watch_high_risk" if risk == "high" else "watch_low_return", risk
    return RECOMMENDATION_HOLD, "hold", risk


def _evaluate_close(inp: Any, *, formal_identity: bool) -> dict[str, Any]:
    """Evaluate whether the maximum remaining option return merits holding."""

    option_type = str(inp.option_type or "").strip().lower()
    side = str(inp.side or "").strip().lower()
    premium = safe_float(inp.premium)
    bid = safe_float(inp.bid)
    ask = safe_float(inp.ask)
    dte = safe_int(inp.dte)
    original_dte = safe_int(inp.original_dte)
    multiplier = safe_float(inp.multiplier)
    contracts_open = safe_int(inp.contracts_open)
    strike = safe_float(inp.strike)
    spot = safe_float(inp.spot)
    open_fee = safe_float(inp.estimated_open_fee)
    close_fee = safe_float(inp.estimated_close_fee)
    fee_status = str(inp.fee_calc_status or "").strip().lower()
    fee_basis = str(inp.fee_calc_basis or "").strip()
    currency = str(inp.currency or "").strip().upper()
    delta = safe_float(inp.delta)
    trading_sessions = safe_int(inp.remaining_trading_sessions)
    sessions_min = safe_int(inp.remaining_trading_sessions_min)
    sessions_max = safe_int(inp.remaining_trading_sessions_max)
    if sessions_min is None and sessions_max is None:
        sessions_min = sessions_max = trading_sessions
    sessions_valid = (
        sessions_min is not None and sessions_max is not None
        and 0 <= sessions_min <= sessions_max
    )

    flags: list[str] = []
    if formal_identity:
        if not normalize_account(inp.account):
            flags.append("missing_account")
        if inp.input_source == "ledger":
            if not str(inp.position_lot_id or "").strip():
                flags.append("missing_position_lot_id")
        elif inp.input_source == "user_provided":
            if not str(inp.input_id or "").strip():
                flags.append("missing_input_id")
            if str(inp.position_lot_id or "").strip():
                flags.append("manual_position_has_ledger_lot")
        else:
            flags.append("invalid_input_source")
    else:
        if getattr(inp, "account", None) or getattr(inp, "position_lot_id", None):
            flags.append("user_scenario_has_account_identity")
        if inp.input_source != "user_provided":
            flags.append("invalid_input_source")
        if not str(inp.input_id or "").strip():
            flags.append("missing_input_id")
        if not str(inp.input_as_of_utc or "").strip():
            flags.append("missing_input_as_of_utc")
    if not str(inp.symbol or "").strip():
        flags.append("missing_symbol")
    if side != "short" or option_type not in {"put", "call"}:
        flags.append("unsupported_position")
    if not str(inp.expiration or "").strip():
        flags.append("missing_expiration")
    _require_positive(premium, flags, "premium")
    _require_positive(multiplier, flags, "multiplier")
    _require_positive(strike, flags, "strike")
    _require_positive(spot, flags, "spot")
    if currency not in {"USD", "HKD"}:
        flags.append("unsupported_currency" if currency else "missing_currency")
    if contracts_open is None:
        flags.append("missing_contracts_open")
    elif contracts_open <= 0:
        flags.append("invalid_contracts_open")
    if dte is None:
        flags.append("missing_dte")
    elif dte <= 0:
        flags.append("invalid_dte")
    if inp.original_dte is not None and original_dte is None:
        flags.append("invalid_original_dte")
    elif original_dte is not None and original_dte <= 0:
        flags.append("invalid_original_dte")
    elif original_dte is not None and dte is not None and dte > original_dte:
        flags.append("inconsistent_position_dates")
    if bid is None:
        flags.append("missing_bid")
    elif bid < 0:
        flags.append("invalid_bid")
    if ask is None:
        flags.append("missing_ask")
    elif ask <= 0:
        flags.append("invalid_ask")
    if bid is not None and ask is not None and ask < bid:
        flags.append("invalid_spread")
    if (
        open_fee is None
        or close_fee is None
        or fee_status not in FEE_USABLE_STATUSES
        or not fee_basis
    ):
        flags.append("fee_evidence_unavailable")
    elif open_fee < 0 or close_fee < 0:
        flags.append("invalid_fee_estimate")

    shares = None
    if contracts_open is not None and contracts_open > 0 and multiplier is not None and multiplier > 0:
        try:
            shares = contract_share_quantity(inp.contracts_open, inp.multiplier)
        except ValueError:
            flags.append("invalid_contract_units")

    if flags:
        spread_ratio = None
        if bid is not None and ask is not None and 0 <= bid <= ask and ask > 0:
            mid = (bid + ask) / 2.0
            if math.isfinite(mid) and mid > 0:
                spread_ratio = (ask - bid) / mid
        is_otm = None
        if (
            option_type in {"put", "call"}
            and strike is not None and strike > 0
            and spot is not None and spot > 0
        ):
            is_otm = spot > strike if option_type == "put" else spot < strike
        return _result(
            inp,
            recommendation=RECOMMENDATION_NOT_EVALUABLE,
            flags=flags,
            spread_ratio=spread_ratio,
            is_otm=is_otm,
            formal_identity=formal_identity,
        )

    assert shares is not None
    assert premium is not None
    assert bid is not None
    assert ask is not None
    assert dte is not None
    assert multiplier is not None
    assert contracts_open is not None
    assert strike is not None
    assert spot is not None
    assert open_fee is not None
    assert close_fee is not None

    mid = (bid + ask) / 2.0
    spread_ratio = (ask - bid) / mid if mid > 0 else None
    opening_gross_credit = premium * shares
    opening_net_credit = opening_gross_credit - open_fee
    all_in_close_cost = ask * shares + close_fee
    strike_notional = strike * shares
    capital_basis = (strike if option_type == "put" else spot) * shares
    remaining_term_ratio = dte / original_dte if original_dte is not None else None
    if (
        opening_net_credit <= 0
        or capital_basis <= 0
        or not all(
            math.isfinite(value)
            for value in (
                opening_gross_credit,
                opening_net_credit,
                all_in_close_cost,
                strike_notional,
                capital_basis,
                mid,
                spread_ratio,
            )
        )
    ):
        return _result(
            inp,
            recommendation=RECOMMENDATION_NOT_EVALUABLE,
            flags=["invalid_economic_denominator"],
            formal_identity=formal_identity,
        )

    net_capture_ratio = 1.0 - all_in_close_cost / opening_net_credit
    close_cost_ratio = all_in_close_cost / strike_notional
    unlock = inp.policy_version == "v4" and option_type == "call"
    rate = all_in_close_cost / capital_basis if unlock else _remaining_max_annualized_return(
        remaining_cash=all_in_close_cost, capital_basis=capital_basis, dte=dte,
    )
    if not all(
        math.isfinite(value)
        for value in (
            net_capture_ratio,
            close_cost_ratio,
            rate,
        )
    ):
        return _result(
            inp,
            recommendation=RECOMMENDATION_NOT_EVALUABLE,
            flags=["invalid_economic_result"],
            formal_identity=formal_identity,
        )
    is_otm = spot > strike if option_type == "put" else spot < strike

    risk = distance = None
    if inp.policy_version == "v4":
        distance = (spot - strike if option_type == "put" else strike - spot) / spot
        recommendation, basis, risk = _v4_decision(
            delta=delta, distance=distance, capture=net_capture_ratio,
            low_return=_at_most(rate, 0.001 if unlock else 0.05),
            sessions_min=sessions_min, sessions_max=sessions_max, sessions_valid=sessions_valid,
        )
        failed_gates = [basis]
    else:
        failed_gates: list[str] = []
        if not is_otm:
            failed_gates.append("option_not_otm")
        if net_capture_ratio < STRICT_MIN_NET_CAPTURE_RATIO:
            failed_gates.append("net_capture_below_threshold")
        if rate > STRICT_MAX_REMAINING_ANNUALIZED_RETURN:
            failed_gates.append("remaining_annualized_above_threshold")
        if failed_gates:
            recommendation = RECOMMENDATION_HOLD
        elif (delta is not None and abs(delta) <= 1 and abs(delta) > EXPIRY_HOLD_MAX_ABS_DELTA) or (
            sessions_valid and sessions_min > EXPIRY_HOLD_MAX_TRADING_SESSIONS
        ):
            recommendation = RECOMMENDATION_CLOSE
        elif (
            delta is not None
            and abs(delta) <= EXPIRY_HOLD_MAX_ABS_DELTA
            and sessions_valid
            and sessions_max <= EXPIRY_HOLD_MAX_TRADING_SESSIONS
        ):
            recommendation = RECOMMENDATION_HOLD
            failed_gates.append("near_expiry_far_otm_hold")
        else:
            recommendation = RECOMMENDATION_NOT_EVALUABLE
            failed_gates.append("expiry_hold_evidence_unavailable")
    return _result(
        inp,
        recommendation=recommendation,
        flags=failed_gates,
        spread_ratio=spread_ratio,
        opening_gross_credit=opening_gross_credit,
        opening_net_credit=opening_net_credit,
        all_in_close_cost=all_in_close_cost,
        net_capture_ratio=net_capture_ratio,
        close_cost_ratio=close_cost_ratio,
        remaining_term_ratio=remaining_term_ratio,
        capital_basis=capital_basis,
        remaining_max_annualized_return=None if unlock else rate,
        unlock_cost_rate=rate if unlock else None,
        otm_distance=safe_float(distance),
        risk_level=risk,
        is_otm=is_otm,
        formal_identity=formal_identity,
    )


def _require_positive(
    value: float | None,
    flags: list[str],
    name: str,
) -> None:
    if value is None:
        flags.append(f"missing_{name}")
    elif value <= 0:
        flags.append(f"invalid_{name}")


def _result(
    inp: CloseAdviceInput,
    *,
    recommendation: str,
    flags: list[str],
    spread_ratio: float | None = None,
    opening_gross_credit: float | None = None,
    opening_net_credit: float | None = None,
    all_in_close_cost: float | None = None,
    net_capture_ratio: float | None = None,
    close_cost_ratio: float | None = None,
    remaining_term_ratio: float | None = None,
    capital_basis: float | None = None,
    remaining_max_annualized_return: float | None = None,
    unlock_cost_rate: float | None = None,
    otm_distance: float | None = None,
    risk_level: str | None = None,
    is_otm: bool | None = None,
    formal_identity: bool = True,
) -> dict[str, Any]:
    is_evaluable = recommendation != RECOMMENDATION_NOT_EVALUABLE
    bid = safe_float(inp.bid)
    ask = safe_float(inp.ask)
    close_mid = (
        (bid + ask) / 2.0 if bid is not None and ask is not None else None
    )
    estimated_pnl = (
        opening_net_credit - all_in_close_cost
        if opening_net_credit is not None and all_in_close_cost is not None
        else None
    )
    evidence_status = (
        DECISION_EVIDENCE_COMPLETE
        if is_evaluable
        else DECISION_EVIDENCE_NOT_EVALUABLE
    )
    basis = flags or ["remaining_yield_capture_all_gates_passed"]
    identity = (
        {
            "account": normalize_account(inp.account),
            "position_lot_id": str(inp.position_lot_id or "").strip() or None,
        }
        if formal_identity
        else {}
    )
    return {
        **identity,
        "input_source": inp.input_source,
        "input_id": inp.input_id,
        "input_as_of_utc": inp.input_as_of_utc,
        "symbol": str(inp.symbol or "").strip().upper(),
        "option_type": str(inp.option_type or "").strip().lower(),
        "expiration": inp.expiration,
        "strike": safe_float(inp.strike),
        "contracts_open": safe_int(inp.contracts_open),
        "premium": safe_float(inp.premium),
        "bid": bid,
        "ask": ask,
        "close_mid": close_mid,
        "dte": safe_int(inp.dte),
        "delta": safe_float(inp.delta),
        "remaining_trading_sessions": safe_int(inp.remaining_trading_sessions),
        "remaining_trading_sessions_min": safe_int(inp.remaining_trading_sessions_min),
        "remaining_trading_sessions_max": safe_int(inp.remaining_trading_sessions_max),
        "original_dte": safe_int(inp.original_dte),
        "multiplier": safe_float(inp.multiplier),
        "spot": safe_float(inp.spot),
        "currency": str(inp.currency or "").strip().upper() or None,
        "is_otm": is_otm,
        "spread_ratio": spread_ratio,
        "opening_gross_credit": opening_gross_credit,
        "estimated_open_fee": safe_float(inp.estimated_open_fee),
        "opening_net_credit": opening_net_credit,
        "estimated_close_fee": safe_float(inp.estimated_close_fee),
        "all_in_close_cost": all_in_close_cost,
        "net_capture_ratio": net_capture_ratio,
        "close_cost_ratio": close_cost_ratio,
        "remaining_term_ratio": remaining_term_ratio,
        "capital_basis": capital_basis,
        "remaining_max_annualized_return": remaining_max_annualized_return,
        "estimated_pnl_if_close_net": estimated_pnl,
        "fee_calc_status": inp.fee_calc_status,
        "fee_calc_basis": inp.fee_calc_basis,
        "reason": format_close_advice_reason(recommendation=recommendation, flags=flags, policy_version=inp.policy_version),
        "recommendation_state": recommendation,
        "policy_version": CLOSE_POLICY_VERSIONS[inp.policy_version],
        **({"unlock_cost_rate": unlock_cost_rate, "otm_distance": otm_distance,
            "v4_risk_level": risk_level} if inp.policy_version == "v4" else {}),
        "decision_basis": ";".join(basis),
        "decision_evidence_status": evidence_status,
        "evaluation_status": "priced" if is_evaluable else "not_evaluable",
        "quote_status": "priced" if is_evaluable else "not_evaluable",
        "data_quality_flags": "" if recommendation == RECOMMENDATION_CLOSE else ";".join(flags),
    }
