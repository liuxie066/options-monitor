"""Attach linked call suggestions to confirmed sell-put candidates."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any

import pandas as pd
from pandas.errors import EmptyDataError

from domain.domain.engine import (
    CandidateCalculationError,
    ComboYieldFundingDecision,
    ComboYieldLeg,
    compute_combo_yield_funding_decision,
    compute_csp_lc_metrics,
    rank_combo_yield_call_lottery_rows,
    rank_combo_yield_calls_for_put,
    rank_combo_yield_rows,
    rank_combo_yield_shadow_rows,
    select_best_combo_yield_per_symbol,
    validate_opening_contract_evidence,
    validate_combo_yield_pair,
)
from domain.domain.candidate_defaults import (
    DEFAULT_SELL_PUT_WINDOW,
    DEFAULT_SELL_PUT_COMBO_YIELD_LIQUIDITY,
    DEFAULT_SELL_PUT_COMBO_YIELD_WINDOW,
    resolve_candidate_liquidity,
    resolve_candidate_window,
)
from domain.domain.fee_calc import calc_futu_option_fee
from domain.domain.sell_put_risk_bands import classify_sell_put_risk
from domain.domain.symbol_identity import symbol_market
from domain.domain.trade_contract_identity import require_option_multiplier
from src.application.candidate_models import CandidateContractInput
from src.application.strategy_policy import SELL_PUT_FAMILY, strategy_semantics_for_side_config
from src.application.combo_yield_config import (
    derive_combo_yield_policy,
)
from src.application.numeric_helpers import safe_float as _safe_float


def _safe_int(value: Any) -> int | None:
    out = _safe_float(value)
    return int(out) if out is not None else None


def _safe_text(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    text = str(value).strip()
    return "" if text.lower() in {"<na>", "nan", "nat", "none"} else text


def _merged_dict(*items: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in items:
        if isinstance(item, dict):
            out.update(item)
    return out


def _spread_values(contract: CandidateContractInput) -> tuple[float | None, float | None]:
    bid = contract.bid
    ask = contract.ask
    mid = contract.mid
    if bid is None or ask is None or ask < bid:
        return None, None
    spread = ask - bid
    if mid is None or mid <= 0:
        return spread, None
    return spread, spread / mid


def _call_leg_from_required_data(
    row: dict[str, Any],
    *,
    evidence: dict[str, Any] | None = None,
) -> ComboYieldLeg | None:
    contract = CandidateContractInput.from_row(row, mode="call")
    canonical = evidence or {}
    symbol = _safe_text(row.get("symbol")).upper()
    expiration = _safe_text(row.get("expiration"))
    contract_symbol = _safe_text(row.get("contract_symbol"))
    currency = contract.currency if _safe_text(row.get("currency")) else ""
    dte = canonical.get("dte", contract.dte)
    strike = canonical.get("strike", contract.strike)
    spot = canonical.get("spot", contract.spot)
    bid = canonical.get("bid", contract.bid)
    ask = canonical.get("ask", contract.ask)
    mid = contract.mid
    multiplier = canonical.get("multiplier", contract.multiplier)
    if (
        contract.option_type != "call"
        or not symbol
        or not expiration
        or not contract_symbol
        or not currency
        or None in (dte, strike, spot, bid, ask, mid, multiplier)
    ):
        return None
    numeric_values = (strike, spot, bid, ask, mid, multiplier)
    if (
        not all(math.isfinite(float(value)) for value in numeric_values)
        or dte <= 0
        or strike <= 0
        or spot <= 0
        or bid <= 0
        or ask <= 0
        or mid <= 0
        or multiplier <= 0
        or ask < bid
    ):
        return None
    spread, spread_ratio = _spread_values(contract)
    return ComboYieldLeg(
        symbol=symbol,
        option_type="call",
        expiration=expiration,
        contract_symbol=contract_symbol,
        currency=currency,
        dte=int(dte),
        strike=float(strike),
        spot=float(spot),
        bid=float(bid),
        ask=float(ask),
        mid=float(mid),
        multiplier=float(multiplier),
        open_interest=contract.open_interest,
        volume=contract.volume,
        implied_volatility=contract.implied_volatility,
        delta=contract.delta,
        spread=spread,
        spread_ratio=spread_ratio,
        remaining_trading_sessions=_safe_int(row.get("term_matched_rv_remaining_sessions")),
    )


def _put_leg_from_sell_put_row(row: dict[str, Any]) -> ComboYieldLeg | None:
    contract_symbol = _safe_text(row.get("contract_symbol"))
    expiration = _safe_text(row.get("expiration"))
    currency = (
        _safe_text(row.get("currency")) or _safe_text(row.get("option_ccy"))
    ).upper()
    symbol = _safe_text(row.get("symbol")).upper()
    dte = _safe_int(row.get("dte"))
    strike = _safe_float(row.get("strike"))
    spot = _safe_float(row.get("spot"))
    bid = _safe_float(row.get("bid"))
    ask = _safe_float(row.get("ask"))
    mid = _safe_float(row.get("mid"))
    try:
        multiplier = require_option_multiplier(row.get("multiplier"))
    except (TypeError, ValueError):
        return None
    if not contract_symbol or not expiration or not currency or not symbol:
        return None
    if None in (dte, strike, spot, bid, ask, mid, multiplier):
        return None
    if dte <= 0 or strike <= 0 or spot <= 0 or bid <= 0 or ask <= 0 or mid <= 0 or multiplier <= 0:
        return None
    spread = ask - bid if ask >= bid else None
    spread_ratio = (spread / mid) if spread is not None and mid > 0 else None
    return ComboYieldLeg(
        symbol=symbol,
        option_type="put",
        expiration=expiration,
        contract_symbol=contract_symbol,
        currency=currency,
        dte=int(dte),
        strike=float(strike),
        spot=float(spot),
        bid=float(bid),
        ask=float(ask),
        mid=float(mid),
        multiplier=float(multiplier),
        open_interest=_safe_float(row.get("open_interest")),
        volume=_safe_float(row.get("volume")),
        implied_volatility=_safe_float(row.get("implied_volatility")),
        delta=_safe_float(row.get("delta")),
        spread=spread,
        spread_ratio=spread_ratio,
        remaining_trading_sessions=_safe_int(row.get("term_matched_rv_remaining_sessions")),
    )


def _canonical_evidence_diagnostic(exc: CandidateCalculationError) -> dict[str, Any]:
    deterministic_reasons = {
        "contract_ineligible",
        "option_non_standard",
        "option_type_mismatch",
        "option_multiplier_conflict",
    }
    return {
        "evidence_status": (
            "rejected" if exc.reason in deterministic_reasons else "unavailable"
        ),
        "evidence_reason": exc.reason,
        "evidence_message": exc.message,
    }


def _passes_range(value: float, min_value: float | None, max_value: float | None) -> bool:
    if min_value is not None and value < float(min_value):
        return False
    if max_value is not None and value > float(max_value):
        return False
    return True


def _liquidity_reject_reason(
    leg: ComboYieldLeg,
    *,
    min_open_interest: float,
    min_volume: float,
    max_spread_ratio: float | None,
) -> str | None:
    oi = _safe_float(leg.open_interest) or 0.0
    volume = _safe_float(leg.volume) or 0.0
    spread_ratio = _safe_float(leg.spread_ratio)
    if oi < float(min_open_interest):
        return "call_open_interest_below_min"
    if volume < float(min_volume):
        return "call_volume_below_min"
    if max_spread_ratio is not None and spread_ratio is not None and spread_ratio > float(max_spread_ratio):
        return "call_spread_ratio_above_max"
    return None


def _mean_canonical_iv(*values: Any) -> float | None:
    parsed: list[float] = []
    for value in values:
        out = _safe_float(value)
        if out is None or out <= 0:
            continue
        parsed.append(float(out))
    if not parsed:
        return None
    return sum(parsed) / float(len(parsed))


def _funding_decision_row_fields(decision: ComboYieldFundingDecision) -> dict[str, Any]:
    components = ";".join(
        f"{name}={value:.6f}"
        for name, value in sorted(decision.score_components.items())
    )
    net_credit_retention = None
    if decision.put_net_credit > 0:
        net_credit_retention = decision.combo_net_credit / decision.put_net_credit
    return {
        "funding_accepted": bool(decision.accepted),
        "funding_reject_reasons": "|".join(decision.reject_reasons),
        "put_net_credit": decision.put_net_credit,
        "call_total_cost": decision.call_total_cost,
        "combo_net_credit": decision.combo_net_credit,
        "net_credit_yield": decision.net_credit_yield,
        "annualized_net_credit_yield": decision.annualized_net_credit_yield,
        "net_credit_retention": round(float(net_credit_retention), 6) if net_credit_retention is not None else None,
        "call_cost_to_put_credit": decision.call_cost_ratio,
        "upside_scenario_price": decision.upside_scenario_price,
        "upside_lift": decision.upside_lift,
        "upside_net_lift": decision.upside_net_lift,
        "upside_lift_to_call_cost": decision.upside_lift_to_call_cost,
        "upside_lift_to_put_credit": decision.upside_lift_to_put_credit,
        "premium_funding_score": decision.premium_funding_score,
        "funding_score_components": components,
    }


def _build_pair_row(
    *,
    put_leg: ComboYieldLeg,
    call_leg: ComboYieldLeg,
    expected_move_iv: float | None,
    min_combo_notional_floor: float,
    enhancement_cfg: dict[str, Any],
    sell_put_cfg: dict[str, Any] | None,
) -> dict[str, Any]:
    structure_mode = "same_expiry_pair"
    multiplier = int(put_leg.multiplier)
    put_sell_fee = calc_futu_option_fee(put_leg.currency, put_leg.bid, contracts=1, multiplier=multiplier, is_sell=True)
    call_buy_fee = calc_futu_option_fee(call_leg.currency, call_leg.ask, contracts=1, multiplier=multiplier, is_sell=False)
    remaining_sessions = (
        put_leg.remaining_trading_sessions
        if put_leg.remaining_trading_sessions is not None
        else call_leg.remaining_trading_sessions
    )
    metrics = compute_csp_lc_metrics(
        put_leg=put_leg,
        call_leg=call_leg,
        put_sell_fee=put_sell_fee,
        call_buy_fee=call_buy_fee,
        expected_move_iv=expected_move_iv,
        remaining_trading_sessions=remaining_sessions,
        min_combo_notional_floor=min_combo_notional_floor,
    )
    risk = classify_sell_put_risk(metrics.put_otm_pct)
    max_strike = _safe_float((sell_put_cfg or {}).get("max_strike")) if isinstance(sell_put_cfg, dict) else None
    put_assignment_margin_pct = None
    if max_strike is not None and max_strike > 0:
        put_assignment_margin_pct = (max_strike - put_leg.strike) / max_strike
    row = {
        "symbol": put_leg.symbol,
        "strategy_family": "combo_yield",
        "structure_mode": structure_mode,
        "expiration": put_leg.expiration,
        "dte": put_leg.dte,
        "expiration_scope": "shared",
        "dte_scope": "shared",
        "put_expiration": put_leg.expiration,
        "put_dte": put_leg.dte,
        "call_expiration": call_leg.expiration,
        "call_dte": call_leg.dte,
        "expiry_gap_days": call_leg.dte - put_leg.dte,
        "put_contracts": 1,
        "call_contracts": 1,
        "put_leg_role": "funding_put",
        "call_leg_role": "participation_call",
        "candidate_pair_id": (
            f"combo_yield:{put_leg.symbol}:{put_leg.contract_symbol}:{call_leg.contract_symbol}"
        ),
        "spot": put_leg.spot,
        "currency": put_leg.currency,
        "option_ccy": put_leg.currency,
        "multiplier": put_leg.multiplier,
        "put_contract_symbol": put_leg.contract_symbol,
        "put_strike": put_leg.strike,
        "put_bid": put_leg.bid,
        "put_ask": put_leg.ask,
        "put_mid": put_leg.mid,
        "put_delta": put_leg.delta,
        "put_implied_volatility": put_leg.implied_volatility,
        "put_open_interest": put_leg.open_interest,
        "put_volume": put_leg.volume,
        "put_spread_ratio": put_leg.spread_ratio,
        "call_contract_symbol": call_leg.contract_symbol,
        "call_strike": call_leg.strike,
        "call_bid": call_leg.bid,
        "call_ask": call_leg.ask,
        "call_mid": call_leg.mid,
        "call_delta": call_leg.delta,
        "call_implied_volatility": call_leg.implied_volatility,
        "call_open_interest": call_leg.open_interest,
        "call_volume": call_leg.volume,
        "call_spread_ratio": call_leg.spread_ratio,
        "put_sell_fee": put_sell_fee,
        "call_buy_fee": call_buy_fee,
        "net_credit": metrics.net_credit,
        "net_debit": metrics.net_debit,
        "put_only_net_credit": metrics.put_only_net_credit,
        "net_credit_yield": metrics.net_credit_yield,
        "annualized_net_credit_yield": metrics.annualized_net_credit_yield,
        "funding_ratio": metrics.funding_ratio,
        "net_income": metrics.net_credit,
        "cash_required": metrics.cash_required,
        "put_only_breakeven": metrics.put_only_breakeven,
        "net_assignment_discount_pct": round(
            (float(put_leg.spot) - float(metrics.put_only_breakeven))
            / float(put_leg.spot),
            6,
        ),
        "combo_breakeven": metrics.combo_breakeven,
        "downside_breakeven_penalty": metrics.downside_breakeven_penalty,
        "lottery_budget_ratio": metrics.lottery_budget_ratio,
        "residual_premium_ratio": metrics.residual_premium_ratio,
        "downside_breakeven": metrics.downside_breakeven,
        "upside_breakeven": metrics.upside_breakeven,
        "max_loss_if_zero": metrics.max_loss_if_zero,
        "annualized_return": metrics.annualized_net_credit_yield,
        "expected_move_iv": metrics.expected_move_iv,
        "expected_move": metrics.expected_move,
        "expected_move_time_basis": metrics.expected_move_time_basis,
        "call_payoff_multiple_at_1_5_sigma": metrics.call_payoff_multiple_at_1_5_sigma,
        "call_payoff_multiple_at_2_0_sigma": metrics.call_payoff_multiple_at_2_0_sigma,
        "scenario_score": metrics.scenario_score,
        "annualized_scenario_score": metrics.annualized_scenario_score,
        "upside_only_scenario_score": metrics.upside_only_scenario_score,
        "downside_pnl_at_1_sigma": metrics.downside_pnl_at_1_sigma,
        "downside_pnl_at_2_sigma": metrics.downside_pnl_at_2_sigma,
        "risk_tags": metrics.risk_tags,
        "put_otm_pct": metrics.put_otm_pct,
        "call_otm_pct": metrics.call_otm_pct,
        "put_assignment_margin_pct": round(float(put_assignment_margin_pct), 6) if put_assignment_margin_pct is not None else None,
        "gap_width_pct": metrics.gap_width_pct,
        "upside_breakeven_pct_above_spot": metrics.upside_breakeven_pct_above_spot,
        "combo_spread_ratio": metrics.combo_spread_ratio,
        "max_leg_spread_ratio": max(
            value for value in (put_leg.spread_ratio, call_leg.spread_ratio) if value is not None
        ),
        "fee_basis": "estimated",
        "strike": put_leg.strike,
        "mid": metrics.net_credit / put_leg.multiplier,
        "bid": put_leg.bid,
        "ask": call_leg.ask,
        "delta": put_leg.delta,
        "iv": put_leg.implied_volatility,
        "risk_label": risk.risk_label,
    }
    min_combo_net_credit = _safe_float(enhancement_cfg.get("min_combo_net_credit"))
    decision = compute_combo_yield_funding_decision(
        put_leg=put_leg,
        call_leg=call_leg,
        put_sell_fee=put_sell_fee,
        call_buy_fee=call_buy_fee,
        combo_metrics=metrics,
        min_combo_net_credit=min_combo_net_credit,
        min_net_credit_annualized=_safe_float(enhancement_cfg.get("min_net_credit_annualized")),
        max_combo_spread_ratio=_safe_float(enhancement_cfg.get("max_combo_spread_ratio")),
    )
    row.update(_funding_decision_row_fields(decision))
    return row


def _empty_pairs_df() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "symbol",
            "expiration",
            "dte",
            "structure_mode",
            "put_expiration",
            "put_dte",
            "call_expiration",
            "call_dte",
            "expiry_gap_days",
            "put_contract_symbol",
            "call_contract_symbol",
            "call_strike",
            "call_ask",
            "net_credit",
            "put_only_net_credit",
            "net_credit_yield",
            "annualized_net_credit_yield",
            "expected_move_iv",
            "expected_move",
            "put_only_breakeven",
            "combo_breakeven",
            "downside_breakeven_penalty",
            "lottery_budget_ratio",
            "residual_premium_ratio",
            "call_payoff_multiple_at_1_5_sigma",
            "call_payoff_multiple_at_2_0_sigma",
            "scenario_score",
            "annualized_scenario_score",
            "call_candidate_count",
            "funding_accepted",
            "funding_reject_reasons",
            "put_net_credit",
            "call_total_cost",
            "combo_net_credit",
            "net_credit_retention",
            "call_cost_to_put_credit",
            "upside_scenario_price",
            "upside_lift",
            "upside_net_lift",
            "upside_lift_to_call_cost",
            "upside_lift_to_put_credit",
            "premium_funding_score",
            "funding_score_components",
            "derived_from_sell_put_strategy",
            "put_strategy_profile",
            "put_strategy_source",
            "put_risk_model",
        ]
    )


def _sell_put_strategy_fields(sell_put_cfg: dict[str, Any] | None) -> dict[str, Any]:
    semantics = strategy_semantics_for_side_config(family=SELL_PUT_FAMILY, side_cfg=sell_put_cfg)
    source = "current_config" if isinstance(sell_put_cfg, dict) and (
        "strategy" in sell_put_cfg or "strategy_profile" in sell_put_cfg
    ) else "template_default"
    return {
        "put_strategy_profile": semantics.strategy_profile,
        "put_strategy_source": source,
        "put_risk_model": semantics.risk_model,
    }


def _put_risk_fields(row: pd.Series) -> dict[str, Any]:
    fields = (
        "funding_put_eligible",
        "funding_put_min_annualized_return",
        "put_only_annualized_net_return",
        "annualized_net_return_on_cash_basis",
        "put_only_period_net_return",
        "period_net_return_on_cash_basis",
        "short_vol_thesis_status",
        "short_vol_reason",
        "short_vol_mode",
        "short_gamma_profile",
        "short_vega_profile",
        "implied_volatility",
        "realized_volatility_estimate",
        "iv_rv_ratio",
        "iv_minus_rv",
        "abs_delta",
        "equity_delta_equivalent",
        "delta_target_score",
        "vol_edge_score",
        "event_risk_flag",
        "event_risk_types",
        "event_risk_dates",
        "event_source_status",
        "event_source_error",
        "path_stress_status",
        "path_stress_evaluable",
        "path_stress_unavailable_reason",
        "stress_sigma_move_pct",
        "put_stress_down_loss_nav_pct",
        "put_gap_down_loss_nav_pct",
        "data_quality_flags",
        "strike_safety_margin_pct",
        "premium_edge_score",
        "spread_ratio",
        "open_interest",
        "cash_required_usd",
        "cash_required_cny",
        "cash_available_usd",
        "cash_free_usd",
        "cash_available_cny",
        "cash_free_cny",
        "cash_available_total_cny",
        "cash_free_total_cny",
        "cash_requirement_unavailable_reason",
        "cash_secured_unavailable_reason",
        "single_trade_concentration",
        "symbol_concentration_after",
        "total_short_put_concentration_after",
    )
    return {
        key: value
        for key, value in row.items()
        if key in fields or str(key).startswith("earnings_")
    }


def _put_leg_assignment_bound_reject_reason(
    put_leg: ComboYieldLeg, sell_put_cfg: dict[str, Any] | None
) -> str | None:
    cfg = sell_put_cfg if isinstance(sell_put_cfg, dict) else {}
    min_strike = _safe_float(cfg.get("min_strike"))
    max_strike = _safe_float(cfg.get("max_strike"))
    effective_max_strike = min(value for value in (max_strike, put_leg.spot) if value is not None)
    if min_strike is not None and put_leg.strike < min_strike:
        return "put_strike_below_min"
    if put_leg.strike > effective_max_strike:
        return "put_strike_above_max"
    return None


def _load_required_data(
    *,
    input_root: Path,
    symbol: str,
    required_data_frame: pd.DataFrame | None = None,
) -> pd.DataFrame:
    path = Path(input_root) / "parsed" / f"{symbol}_required_data.csv"
    if required_data_frame is not None:
        df = required_data_frame.copy()
    else:
        try:
            df = pd.read_csv(path, converters={field: str for field in ("multiplier", "chain_multiplier", "snapshot_multiplier")})
        except EmptyDataError:
            return pd.DataFrame()
        except Exception as exc:
            raise RuntimeError(f"failed to read Combo Yield required-data: {path}") from exc
    return df


_PAIR_DIAGNOSTIC_COLUMNS = (
    "run_id account diagnostic_scope diagnostic_stage accepted reject_reasons "
    "symbol expiration dte spot currency multiplier "
    "put_contract_symbol put_strike put_bid put_ask put_mid put_delta put_open_interest put_volume put_spread_ratio "
    "call_contract_symbol call_strike call_bid call_ask call_mid call_delta call_open_interest call_volume "
    "call_spread_ratio put_only_net_credit put_net_credit call_total_cost combo_net_credit net_credit net_debit "
    "net_credit_retention call_cost_to_put_credit annualized_net_credit_yield combo_spread_ratio funding_accepted "
    "funding_reject_reasons expected_move lottery_budget_ratio residual_premium_ratio "
    "call_payoff_multiple_at_1_5_sigma call_payoff_multiple_at_2_0_sigma funding_put_min_annualized_return "
    "put_only_annualized_net_return put_strategy_profile "
    "policy_call_min_delta policy_call_max_delta policy_call_min_strike policy_call_max_strike "
    "policy_call_min_open_interest policy_call_min_volume policy_call_max_spread_ratio "
    "policy_min_net_credit_retention policy_min_net_credit_annualized "
    "policy_max_combo_spread_ratio"
).split()


def _leg_diagnostic_fields(leg: ComboYieldLeg, *, prefix: str) -> dict[str, Any]:
    return {
        f"{prefix}_contract_symbol": leg.contract_symbol,
        f"{prefix}_strike": leg.strike,
        f"{prefix}_bid": leg.bid,
        f"{prefix}_ask": leg.ask,
        f"{prefix}_mid": leg.mid,
        f"{prefix}_delta": leg.delta,
        f"{prefix}_open_interest": leg.open_interest,
        f"{prefix}_volume": leg.volume,
        f"{prefix}_spread_ratio": leg.spread_ratio,
    }


def _diagnostic_row(
    *,
    scope: str,
    stage: str,
    accepted: bool,
    reject_reasons: tuple[str, ...] = (),
    put_leg: ComboYieldLeg | None = None,
    call_leg: ComboYieldLeg | None = None,
    candidate: dict[str, Any] | None = None,
    raw_call: pd.Series | None = None,
) -> dict[str, Any]:
    row = dict(candidate or {})
    source_leg = put_leg or call_leg
    if source_leg is not None:
        row.setdefault("symbol", source_leg.symbol)
        row.setdefault("expiration", source_leg.expiration)
        row.setdefault("dte", source_leg.dte)
        row.setdefault("spot", source_leg.spot)
        row.setdefault("currency", source_leg.currency)
        row.setdefault("multiplier", source_leg.multiplier)
    if put_leg is not None:
        for key, value in _leg_diagnostic_fields(put_leg, prefix="put").items():
            row.setdefault(key, value)
    if call_leg is not None:
        for key, value in _leg_diagnostic_fields(call_leg, prefix="call").items():
            row.setdefault(key, value)
    if raw_call is not None:
        row.setdefault("symbol", raw_call.get("symbol"))
        row.setdefault("expiration", raw_call.get("expiration"))
        row.setdefault("dte", raw_call.get("dte"))
        row.setdefault("spot", raw_call.get("spot"))
        row.setdefault("currency", raw_call.get("currency") or raw_call.get("option_ccy"))
        row.setdefault("multiplier", raw_call.get("multiplier"))
        for source, target in (
            ("contract_symbol", "call_contract_symbol"),
            ("strike", "call_strike"),
            ("bid", "call_bid"),
            ("ask", "call_ask"),
            ("mid", "call_mid"),
            ("delta", "call_delta"),
            ("open_interest", "call_open_interest"),
            ("volume", "call_volume"),
            ("spread_ratio", "call_spread_ratio"),
        ):
            row.setdefault(target, raw_call.get(source))
    row.update(
        {
            "diagnostic_scope": scope,
            "diagnostic_stage": stage,
            "accepted": bool(accepted),
            "reject_reasons": "|".join(dict.fromkeys(reject_reasons)),
        }
    )
    return row


def _pair_diagnostics_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=_PAIR_DIAGNOSTIC_COLUMNS)
    diagnostics = pd.DataFrame(rows)
    columns = [
        *_PAIR_DIAGNOSTIC_COLUMNS,
        *(column for column in diagnostics.columns if column not in _PAIR_DIAGNOSTIC_COLUMNS),
    ]
    return diagnostics.reindex(columns=columns)


def get_combo_yield_pair_diagnostics(pairs_df: pd.DataFrame) -> pd.DataFrame:
    diagnostics = pairs_df.attrs.get("pair_diagnostics")
    if isinstance(diagnostics, pd.DataFrame):
        return diagnostics.copy()
    return _pair_diagnostics_df([])


def _put_source_matches(candidate: dict[str, Any], source: dict[str, Any]) -> bool:
    candidate_strike = _safe_float(candidate.get("strike"))
    source_strike = _safe_float(source.get("strike"))
    return bool(
        _safe_text(candidate.get("option_type")).lower() == "put"
        and _safe_text(source.get("option_type")).lower() == "put"
        and _safe_text(candidate.get("symbol")).upper()
        == _safe_text(source.get("symbol")).upper()
        and _safe_text(candidate.get("contract_symbol"))
        == _safe_text(source.get("contract_symbol"))
        and _safe_text(candidate.get("expiration"))
        == _safe_text(source.get("expiration"))
        and candidate_strike is not None
        and source_strike is not None
        and candidate_strike == source_strike
    )


def _validate_put_sources(
    *,
    candidates: pd.DataFrame,
    required_data: pd.DataFrame,
    now_utc: datetime,
    diagnostics: list[dict[str, Any]],
    reject_counts: Counter[str],
) -> list[tuple[dict[str, Any], ComboYieldLeg]]:
    required_rows = required_data.to_dict("records")
    validated: list[tuple[dict[str, Any], ComboYieldLeg]] = []
    for candidate in candidates.to_dict("records"):
        identity_complete = bool(
            _safe_text(candidate.get("option_type")).lower() == "put"
            and _safe_text(candidate.get("symbol"))
            and _safe_text(candidate.get("contract_symbol"))
            and _safe_text(candidate.get("expiration"))
            and _safe_float(candidate.get("strike")) is not None
        )
        matches = (
            [row for row in required_rows if _put_source_matches(candidate, row)]
            if identity_complete
            else []
        )
        if len(matches) != 1:
            evidence_reason = (
                "combo_put_source_identity_unavailable"
                if not identity_complete
                else (
                    "combo_put_source_missing"
                    if not matches
                    else "combo_put_source_duplicate"
                )
            )
            reject_counts["evidence_unavailable"] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="put_evidence",
                    accepted=False,
                    reject_reasons=("evidence_unavailable",),
                    candidate={
                        **candidate,
                        "evidence_status": "unavailable",
                        "evidence_reason": evidence_reason,
                        "put_contract_symbol": candidate.get("contract_symbol"),
                        "put_strike": candidate.get("strike"),
                    },
                )
            )
            continue
        raw_put = dict(matches[0])
        try:
            validate_opening_contract_evidence(
                raw_put,
                mode="put",
                now_utc=now_utc,
            )
        except CandidateCalculationError as exc:
            reject_counts[exc.reason] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="put_evidence",
                    accepted=False,
                    reject_reasons=(exc.reason,),
                    candidate={
                        **candidate,
                        **_canonical_evidence_diagnostic(exc),
                        "put_contract_symbol": candidate.get("contract_symbol"),
                        "put_strike": candidate.get("strike"),
                    },
                )
            )
            continue
        put_leg = _put_leg_from_sell_put_row(raw_put)
        if put_leg is None:
            reject_counts["evidence_unavailable"] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="put_evidence",
                    accepted=False,
                    reject_reasons=("evidence_unavailable",),
                    candidate={
                        **candidate,
                        "evidence_status": "unavailable",
                        "evidence_reason": "combo_put_identity_unavailable",
                        "put_contract_symbol": candidate.get("contract_symbol"),
                        "put_strike": candidate.get("strike"),
                    },
                )
            )
            continue
        validated.append((candidate, put_leg))
    return validated


def _load_combo_yield_call_legs_by_expiration(
    *,
    required_data: pd.DataFrame,
    call_cfg: dict[str, Any],
    call_window: Any,
    liquidity: Any,
    diagnostics: list[dict[str, Any]],
    eligible_expirations: set[str],
    now_utc: datetime | None,
) -> tuple[dict[str, list[ComboYieldLeg]], Counter[str]]:
    raw_calls = required_data.copy()
    if not raw_calls.empty and "option_type" in raw_calls.columns:
        option_types = raw_calls["option_type"].fillna("").astype(str).str.strip().str.lower()
        raw_calls = raw_calls.loc[~option_types.eq("put")].copy()
    if not raw_calls.empty and "expiration" in raw_calls.columns:
        expirations = raw_calls["expiration"].fillna("").astype(str).str.strip()
        raw_calls = raw_calls.loc[
            expirations.isin(eligible_expirations) | expirations.eq("")
        ].copy()
    call_legs_by_expiration: dict[str, list[ComboYieldLeg]] = {}
    reject_counts: Counter[str] = Counter()
    if raw_calls.empty:
        reject_counts["call_universe_empty"] += 1
        diagnostics.append(
            _diagnostic_row(
                scope="call",
                stage="call_filter",
                accepted=False,
                reject_reasons=("call_universe_empty",),
            )
        )
        return call_legs_by_expiration, reject_counts
    min_call_delta = _safe_float(call_cfg.get("min_delta"))
    max_call_delta = _safe_float(call_cfg.get("max_delta"))
    configured_min_strike = _safe_float(call_cfg.get("min_strike"))
    configured_max_strike = _safe_float(call_cfg.get("max_strike"))
    diagnostic_policy = {
        "policy_call_min_delta": min_call_delta,
        "policy_call_max_delta": max_call_delta,
        "policy_call_min_strike": configured_min_strike,
        "policy_call_max_strike": configured_max_strike,
        "policy_call_min_open_interest": liquidity.min_open_interest,
        "policy_call_min_volume": liquidity.min_volume,
        "policy_call_max_spread_ratio": liquidity.max_spread_ratio,
    }
    for raw in raw_calls.to_dict("records"):
        evidence: dict[str, Any] | None = None
        try:
            evidence = validate_opening_contract_evidence(
                raw,
                mode="call",
                now_utc=now_utc,
            )
        except CandidateCalculationError as exc:
            reject_counts[exc.reason] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="call",
                    stage="call_evidence",
                    accepted=False,
                    reject_reasons=(exc.reason,),
                    candidate={
                        **diagnostic_policy,
                        **_canonical_evidence_diagnostic(exc),
                    },
                    raw_call=raw,
                )
            )
            continue
        leg = _call_leg_from_required_data(raw, evidence=evidence)
        if leg is None:
            reject_counts["evidence_unavailable"] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="call",
                    stage="call_evidence",
                    accepted=False,
                    reject_reasons=("evidence_unavailable",),
                    candidate={
                        **diagnostic_policy,
                        "evidence_status": "unavailable",
                        "evidence_reason": "combo_call_identity_unavailable",
                    },
                    raw_call=raw,
                )
            )
            continue
        reject_reason: str | None = None
        if not _passes_range(leg.dte, int(call_window.min_dte), int(call_window.max_dte)):
            reject_reason = "call_dte_out_of_range"
        effective_min_strike = max(value for value in (configured_min_strike, leg.spot) if value is not None)
        if reject_reason is None and effective_min_strike is not None and leg.strike < effective_min_strike:
            reject_reason = "call_strike_below_min"
        if reject_reason is None and configured_max_strike is not None and leg.strike > configured_max_strike:
            reject_reason = "call_strike_above_max"
        call_delta = _safe_float(leg.delta)
        if reject_reason is None and call_delta is None and (min_call_delta is not None or max_call_delta is not None):
            reject_reason = "call_delta_missing"
        absolute_call_delta = abs(call_delta) if call_delta is not None else None
        if (
            reject_reason is None
            and min_call_delta is not None
            and absolute_call_delta is not None
            and absolute_call_delta < float(min_call_delta)
        ):
            reject_reason = "call_delta_below_min"
        if (
            reject_reason is None
            and max_call_delta is not None
            and absolute_call_delta is not None
            and absolute_call_delta > float(max_call_delta)
        ):
            reject_reason = "call_delta_above_max"
        if reject_reason is None:
            reject_reason = _liquidity_reject_reason(
                leg,
                min_open_interest=liquidity.min_open_interest,
                min_volume=liquidity.min_volume,
                max_spread_ratio=liquidity.max_spread_ratio,
            )
        if reject_reason:
            reject_counts[reject_reason] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="call",
                    stage="call_filter",
                    accepted=False,
                    reject_reasons=(reject_reason,),
                    call_leg=leg,
                    candidate=diagnostic_policy,
                )
            )
            continue
        diagnostics.append(
            _diagnostic_row(
                scope="call",
                stage="call_filter",
                accepted=True,
                call_leg=leg,
                candidate=diagnostic_policy,
            )
        )
        call_legs_by_expiration.setdefault(leg.expiration, []).append(leg)
    return call_legs_by_expiration, reject_counts


def _candidate_pair_reject_reasons(
    candidate: dict[str, Any],
    *,
    min_net_credit_retention: float | None,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if not bool(candidate.get("funding_accepted")):
        reasons.extend(
            reason
            for reason in str(candidate.get("funding_reject_reasons") or "").split("|")
            if reason
        )
        if not reasons:
            reasons.append("funding_rejected")
    net_credit_retention = _safe_float(candidate.get("net_credit_retention"))
    if min_net_credit_retention is not None and (
        net_credit_retention is None or net_credit_retention < float(min_net_credit_retention)
    ):
        reasons.append("min_net_credit_retention")
    return tuple(dict.fromkeys(reasons))


def _build_combo_yield_pair_rows(
    *,
    validated_puts: list[tuple[dict[str, Any], ComboYieldLeg]],
    call_legs_by_expiration: dict[str, list[ComboYieldLeg]],
    put_window: Any,
    sell_put_cfg: dict[str, Any] | None,
    min_combo_notional_floor: float,
    cfg: dict[str, Any],
    put_strategy_fields: dict[str, Any],
    policy_fields: dict[str, Any],
    min_net_credit_retention: float | None,
    reject_counts: Counter[str],
    diagnostics: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    pair_rows: list[dict[str, Any]] = []
    diagnostic_policy = {
        "policy_min_net_credit_retention": min_net_credit_retention,
        "policy_min_net_credit_annualized": _safe_float(cfg.get("min_net_credit_annualized")),
        "policy_max_combo_spread_ratio": _safe_float(cfg.get("max_combo_spread_ratio")),
    }
    for raw, put_leg in validated_puts:
        if not _passes_range(put_leg.dte, int(put_window.min_dte), int(put_window.max_dte)):
            reject_counts["put_dte_out_of_range"] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="put_filter",
                    accepted=False,
                    reject_reasons=("put_dte_out_of_range",),
                    put_leg=put_leg,
                )
            )
            continue
        assignment_bound_reason = _put_leg_assignment_bound_reject_reason(put_leg, sell_put_cfg)
        if assignment_bound_reason is not None:
            reject_counts[assignment_bound_reason] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="put_filter",
                    accepted=False,
                    reject_reasons=(assignment_bound_reason,),
                    put_leg=put_leg,
                )
            )
            continue

        call_legs = call_legs_by_expiration.get(put_leg.expiration, [])
        if not call_legs:
            reject_counts["call_expiration_unavailable"] += 1
            diagnostics.append(
                _diagnostic_row(
                    scope="put",
                    stage="pair_join",
                    accepted=False,
                    reject_reasons=("call_expiration_unavailable",),
                    put_leg=put_leg,
                )
            )
            continue
        for call_leg in call_legs:
            pair_rejects = validate_combo_yield_pair(put_leg, call_leg)
            if pair_rejects:
                reject_counts.update(pair_rejects)
                diagnostics.append(
                    _diagnostic_row(
                        scope="pair",
                        stage="pair_structure",
                        accepted=False,
                        reject_reasons=pair_rejects,
                        put_leg=put_leg,
                        call_leg=call_leg,
                        candidate=diagnostic_policy,
                    )
                )
                continue
            expected_iv = _mean_canonical_iv(put_leg.implied_volatility, call_leg.implied_volatility)
            try:
                candidate = _build_pair_row(
                    put_leg=put_leg,
                    call_leg=call_leg,
                    expected_move_iv=expected_iv,
                    min_combo_notional_floor=min_combo_notional_floor,
                    enhancement_cfg=cfg,
                    sell_put_cfg=sell_put_cfg,
                )
            except CandidateCalculationError as exc:
                reject_reason = exc.reason
                diagnostic_evidence = _canonical_evidence_diagnostic(exc)
            except ValueError as exc:
                expected_reason = {
                    "currency must resolve to USD or HKD": "pair_currency_unsupported",
                    "cash_required must be > 0": "pair_cash_required_invalid",
                }.get(str(exc))
                if expected_reason is None:
                    raise
                reject_reason = expected_reason
                diagnostic_evidence = {"evidence_status": "rejected"}
            else:
                reject_reason = ""
                diagnostic_evidence = {}
            if reject_reason:
                reject_counts[reject_reason] += 1
                diagnostics.append(
                    _diagnostic_row(
                        scope="pair",
                        stage="pair_metrics",
                        accepted=False,
                        reject_reasons=(reject_reason,),
                        put_leg=put_leg,
                        call_leg=call_leg,
                        candidate={
                            **diagnostic_policy,
                            **diagnostic_evidence,
                        },
                    )
                )
                continue
            candidate.update(put_strategy_fields)
            candidate.update(policy_fields)
            candidate.update(_put_risk_fields(raw))
            pair_rejects = _candidate_pair_reject_reasons(
                candidate,
                min_net_credit_retention=min_net_credit_retention,
            )
            if pair_rejects:
                reject_counts.update(pair_rejects)
                diagnostics.append(
                    _diagnostic_row(
                        scope="pair",
                        stage="pair_filter",
                        accepted=False,
                        reject_reasons=pair_rejects,
                        put_leg=put_leg,
                        call_leg=call_leg,
                        candidate={**candidate, **diagnostic_policy},
                    )
                )
                continue
            diagnostics.append(
                _diagnostic_row(
                    scope="pair",
                    stage="pair_filter",
                    accepted=True,
                    put_leg=put_leg,
                    call_leg=call_leg,
                    candidate={**candidate, **diagnostic_policy},
                )
            )
            pair_rows.append(candidate)
    return pair_rows


def find_sell_put_combo_yield_pairs(
    *,
    df_candidates: pd.DataFrame,
    symbol: str,
    input_root: Path,
    combo_yield_cfg: dict[str, Any] | None,
    sell_put_cfg: dict[str, Any] | None = None,
    global_combo_yield_liquidity: dict[str, Any] | None = None,
    required_data_frame: pd.DataFrame | None = None,
    now_utc: datetime | None = None,
) -> pd.DataFrame:
    df = df_candidates.copy()
    decision_now_utc = now_utc or datetime.now(timezone.utc)
    policy = derive_combo_yield_policy(
        combo_yield_cfg,
        market=symbol_market(symbol),
    )
    cfg = policy.to_config()
    diagnostics: list[dict[str, Any]] = []
    if df.empty or not policy.enabled:
        pairs_df = _empty_pairs_df()
        pairs_df.attrs["pair_diagnostics"] = _pair_diagnostics_df(diagnostics)
        return pairs_df

    call_cfg = dict(cfg.get("call") or {})
    liquidity_cfg = _merged_dict(global_combo_yield_liquidity, cfg)
    liquidity = resolve_candidate_liquidity(liquidity_cfg, defaults=DEFAULT_SELL_PUT_COMBO_YIELD_LIQUIDITY)
    put_strategy_fields = _sell_put_strategy_fields(sell_put_cfg)
    put_window = resolve_candidate_window(
        sell_put_cfg if sell_put_cfg is not None else cfg,
        defaults=DEFAULT_SELL_PUT_WINDOW if sell_put_cfg is not None else DEFAULT_SELL_PUT_COMBO_YIELD_WINDOW,
    )
    call_window = put_window

    min_net_credit_retention = _safe_float(cfg.get("min_net_credit_retention"))
    min_combo_notional_floor = 1.0

    required_data = _load_required_data(
        input_root=Path(input_root),
        symbol=symbol,
        required_data_frame=required_data_frame,
    )
    reject_counts: Counter[str] = Counter()
    validated_puts = _validate_put_sources(
        candidates=df,
        required_data=required_data,
        now_utc=decision_now_utc,
        diagnostics=diagnostics,
        reject_counts=reject_counts,
    )
    call_legs_by_expiration: dict[str, list[ComboYieldLeg]] = {}
    if validated_puts:
        call_legs_by_expiration, call_reject_counts = (
            _load_combo_yield_call_legs_by_expiration(
                required_data=required_data,
                call_cfg=call_cfg,
                call_window=call_window,
                liquidity=liquidity,
                diagnostics=diagnostics,
                eligible_expirations={
                    put_leg.expiration for _candidate, put_leg in validated_puts
                },
                now_utc=decision_now_utc,
            )
        )
        reject_counts.update(call_reject_counts)

    pair_rows = _build_combo_yield_pair_rows(
        validated_puts=validated_puts,
        call_legs_by_expiration=call_legs_by_expiration,
        put_window=put_window,
        sell_put_cfg=sell_put_cfg,
        min_combo_notional_floor=min_combo_notional_floor,
        cfg=cfg,
        put_strategy_fields=put_strategy_fields,
        policy_fields=policy.to_fields(),
        min_net_credit_retention=min_net_credit_retention,
        reject_counts=reject_counts,
        diagnostics=diagnostics,
    )

    ranked_pairs = rank_combo_yield_rows(pair_rows)
    pairs_df = pd.DataFrame(ranked_pairs) if ranked_pairs else _empty_pairs_df()
    pairs_df.attrs["reject_counts"] = dict(sorted(reject_counts.items()))
    pairs_df.attrs["pair_diagnostics"] = _pair_diagnostics_df(diagnostics)
    return pairs_df


def select_best_combo_yield_pairs(
    pairs_df: pd.DataFrame,
) -> pd.DataFrame:
    if pairs_df.empty:
        return _empty_pairs_df()

    selected_rows: list[dict[str, Any]] = []
    for _put_contract_symbol, group in pairs_df.groupby("put_contract_symbol", sort=False):
        top = rank_combo_yield_calls_for_put(group.to_dict("records"))[0]
        selected = dict(top)
        selected["call_candidate_count"] = int(len(group))
        selected_rows.append(selected)

    best_by_symbol = select_best_combo_yield_per_symbol(selected_rows)
    return pd.DataFrame(best_by_symbol) if best_by_symbol else _empty_pairs_df()


def build_combo_yield_rank_shadow(pairs_df: pd.DataFrame) -> pd.DataFrame:
    columns = [
        *pairs_df.columns,
        "baseline_rank",
        "shadow_rank",
        "baseline_selected",
        "shadow_selected",
        "rank_changed",
    ]
    if pairs_df.empty:
        return pd.DataFrame(columns=list(dict.fromkeys(columns)))

    rows = pairs_df.to_dict("records")

    def pair_key(row: dict[str, Any]) -> tuple[str, str]:
        return (
            str(row.get("put_contract_symbol") or ""),
            str(row.get("call_contract_symbol") or ""),
        )

    baseline_selected_rows: list[dict[str, Any]] = []
    shadow_selected_rows: list[dict[str, Any]] = []
    source = pd.DataFrame(rows)
    for _put_contract_symbol, group in source.groupby("put_contract_symbol", sort=False):
        group_rows = group.to_dict("records")
        baseline_selected_rows.append(rank_combo_yield_rows(group_rows)[0])
        shadow_selected_rows.append(rank_combo_yield_call_lottery_rows(group_rows)[0])

    ranked_baseline_selected = rank_combo_yield_rows(baseline_selected_rows)
    ranked_shadow_selected = rank_combo_yield_shadow_rows(shadow_selected_rows)
    baseline_rank = {pair_key(row): index for index, row in enumerate(ranked_baseline_selected, start=1)}
    shadow_rank = {pair_key(row): index for index, row in enumerate(ranked_shadow_selected, start=1)}
    baseline_selected = set(baseline_rank)
    shadow_selected = set(shadow_rank)

    out: list[dict[str, Any]] = []
    for row in rank_combo_yield_rows(rows):
        key = pair_key(row)
        baseline_is_selected = key in baseline_selected
        shadow_is_selected = key in shadow_selected
        baseline_position = baseline_rank.get(key)
        shadow_position = shadow_rank.get(key)
        out.append(
            {
                **row,
                "baseline_rank": baseline_position,
                "shadow_rank": shadow_position,
                "baseline_selected": baseline_is_selected,
                "shadow_selected": shadow_is_selected,
                "rank_changed": (
                    baseline_is_selected != shadow_is_selected
                    or (
                        baseline_position is not None
                        and shadow_position is not None
                        and baseline_position != shadow_position
                    )
                ),
            }
        )
    frame = pd.DataFrame(out)
    for column in ("baseline_rank", "shadow_rank"):
        frame[column] = frame[column].astype("Int64")
    return frame
