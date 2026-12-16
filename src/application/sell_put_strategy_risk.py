from __future__ import annotations

from typing import Any, Callable

import pandas as pd

from domain.domain.candidate_defaults import (
    DEFAULT_CANDIDATE_LIQUIDITY,
    DEFAULT_SELL_PUT_MAX_ABS_DELTA, validate_max_abs_delta,
    DEFAULT_SELL_PUT_WINDOW,
    resolve_candidate_liquidity,
    resolve_candidate_window,
)
from domain.domain.insurance_underwriting import (
    INSURANCE_UNDERWRITING_PROFILE,
    InsuranceUnderwritingConfig,
    normalize_underwriting_strategy,
)
from src.infrastructure.futu_dataframe import futu_dataframe_records
from src.application.short_vol_risk_context import build_portfolio_risk_context, underwriting_result_frame
from domain.domain.strategy_core import ResolvedStrategy, calculate_constraints, evaluate_candidates, evaluate_candidate_decision, resolve_strategy, rank_candidates
from src.application.candidate_scanning import same_symbol_ranking_context
from src.application.candidate_scanning import attach_strategy_identity, resolve_scan_strategy
from src.infrastructure.exchange_rates import CurrencyConverter
from src.application.payload_helpers import config_float_from_sources as _float_setting_from_sources
from src.application.payload_helpers import config_optional_float as _optional_float_setting


def resolve_sell_put_underwriting_config(raw: dict[str, Any] | None) -> InsuranceUnderwritingConfig:
    cfg = raw if isinstance(raw, dict) else {}
    raw_strategy = cfg.get("strategy") or cfg.get("strategy_profile")
    strategy = normalize_underwriting_strategy(raw_strategy)
    pricing = cfg.get("pricing") if isinstance(cfg.get("pricing"), dict) else {}
    window = resolve_candidate_window(cfg, defaults=DEFAULT_SELL_PUT_WINDOW)
    liquidity = resolve_candidate_liquidity(
        cfg.get("liquidity") if isinstance(cfg.get("liquidity"), dict) else None,
        defaults=DEFAULT_CANDIDATE_LIQUIDITY,
    )

    return InsuranceUnderwritingConfig(
        strategy=strategy,
        max_abs_delta=validate_max_abs_delta(cfg.get("max_abs_delta", DEFAULT_SELL_PUT_MAX_ABS_DELTA)),
        min_annualized_return=_float_setting_from_sources("min_annualized_net_return", 0.10, pricing, cfg),
        min_net_income=_float_setting_from_sources("min_net_income", 50.0, pricing, cfg),
        min_iv_rv_ratio=_float_setting_from_sources("min_iv_rv_ratio", 1.10, pricing, cfg),
        min_iv_minus_rv=_float_setting_from_sources("min_iv_minus_rv", 0.05, pricing, cfg),
        min_strike=_optional_float_setting(cfg, "min_strike"),
        max_strike=_optional_float_setting(cfg, "max_strike"),
        max_symbol_concentration_after=_optional_float_setting(cfg, "max_symbol_concentration_after"),
        max_total_short_put_concentration_after=_optional_float_setting(cfg, "max_total_short_put_concentration_after"),
        min_dte=window.min_dte,
        max_dte=window.max_dte,
        max_spread_ratio=_float_setting_from_sources(
            "max_spread_ratio",
            liquidity.max_spread_ratio,
            pricing,
            cfg,
        ),
    )


def enrich_and_filter_sell_put_underwriting(
    *,
    df_labeled: pd.DataFrame,
    symbol: str,
    sell_put_cfg: dict[str, Any],
    portfolio_ctx: dict[str, Any] | None,
    exchange_rate_converter: CurrencyConverter,
    decision_sink_fn: Callable[[list[dict[str, Any]]], None] | None = None,
    resolved_strategy: ResolvedStrategy | None = None,
) -> pd.DataFrame:
    if df_labeled is None or df_labeled.empty:
        if resolved_strategy is not None:
            resolve_scan_strategy(
                mode="put", cfg=resolved_strategy.config, symbol=symbol,
                portfolio_ctx=portfolio_ctx, resolved_strategy=resolved_strategy,
            )
        return df_labeled

    cfg = (resolved_strategy.config if resolved_strategy is not None
           else resolve_sell_put_underwriting_config(sell_put_cfg))
    strategy = resolve_scan_strategy(
        mode="put", cfg=cfg, symbol=symbol, portfolio_ctx=portfolio_ctx, resolved_strategy=resolved_strategy,
    )
    if strategy is not None:
        cfg = strategy.config

    risk_ctx = build_portfolio_risk_context(
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=exchange_rate_converter,
        prepare_for_candidates=True,
    )
    ranking_context = same_symbol_ranking_context(
        symbol=symbol, strategy=strategy, portfolio_ctx=portfolio_ctx,
    ) if strategy is not None else None
    enriched_rows: list[dict[str, Any]] = []
    keep_mask: list[bool] = []
    decision_records: list[dict[str, Any]] = []

    for row in futu_dataframe_records(df_labeled):
        enriched = dict(row)
        enriched_rows.append(enriched)
        row_payload = calculate_constraints(
            row, mode="put", risk_ctx=risk_ctx,
            exchange_rate_converter=exchange_rate_converter, strategy=strategy,
        )
        if strategy is not None:
            row_payload = attach_strategy_identity(row_payload, strategy)
            row_payload["same_symbol_ranking_context"] = ranking_context
            enriched["strategy_core"] = row_payload["strategy_core"]
            enriched["same_symbol_ranking_context"] = ranking_context
        for key in (
            "net_income_cny",
            "option_contract_point_value_cny",
            "max_loss_per_contract_cny",
            "max_loss_nav_pct_per_contract",
            "position_sizing_basis",
            "portfolio_nav_cny",
            "portfolio_nav_after_existing_assignments_cny",
            "portfolio_nav_after_candidate_assignment_cny",
            "assignment_notional_cny",
            "existing_stock_value_cny_symbol",
            "existing_short_put_assignment_cny_symbol",
            "existing_short_put_assignment_cny_total",
            "symbol_concentration_current",
            "symbol_concentration_after_existing_assignments",
            "single_trade_concentration",
            "symbol_concentration_after",
            "total_short_put_concentration_after",
            "concentration_score",
            "concentration_evaluable",
            "concentration_unavailable_reason",
            "portfolio_risk_warnings",
        ):
            if key in row_payload:
                enriched[key] = row_payload[key]
        for key, value in row_payload.items():
            if key.startswith("policy_") or key == "effective_min_strike":
                enriched[key] = value
        if not cfg.enabled:
            keep_mask.append(True)
            continue
        decision = evaluate_candidate_decision(row_payload, strategy=strategy)
        for key, value in decision.get("fields", {}).items():
            enriched[key] = value
        opening_decision = dict(decision.get("opening_decision") or {})
        normalized_input = dict(
            opening_decision.get("normalized_input") or row_payload
        )
        decision_records.append(
            {
                "normalized_input": normalized_input,
                "opening_decision": opening_decision,
            }
        )
        if decision["accepted"]:
            keep_mask.append(True)
            continue
        keep_mask.append(False)

    out = underwriting_result_frame(df_labeled, enriched_rows)
    filtered = out.loc[keep_mask].copy()
    if not filtered.empty and cfg.enabled:
        filtered = pd.DataFrame(rank_candidates(futu_dataframe_records(filtered), mode="put", strategy=strategy))
    if decision_sink_fn is not None and cfg.enabled:
        decision_sink_fn(decision_records)
    return filtered


def evaluate_sell_put_underwriting_row(
    row: dict[str, Any],
    *,
    cfg: InsuranceUnderwritingConfig,
    resolved_strategy: ResolvedStrategy | None = None,
) -> dict[str, Any]:
    if resolved_strategy is None and not cfg.enabled:
        from domain.domain.insurance_underwriting import evaluate_underwriting_candidate

        return evaluate_underwriting_candidate(row, mode="put", cfg=cfg)
    strategy = resolved_strategy or resolve_strategy(mode="put", config=cfg)
    if strategy.mode != "put":
        raise ValueError("resolved strategy mode conflicts with underwriting")
    return evaluate_candidates([row], strategy=strategy)["decisions"][0]
