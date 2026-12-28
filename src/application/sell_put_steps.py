"""Sell-put pipeline steps.

Extracted from pipeline_symbol.py (Stage 3): keep per-symbol orchestration smaller.

Goal: minimal/no behavior change.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import pandas as pd

from domain.domain.strategy_core import ResolvedStrategy
from domain.domain.candidate_defaults import (
    DEFAULT_SELL_PUT_WINDOW,
    resolve_candidate_liquidity,
    resolve_candidate_window,
)
from src.infrastructure.exchange_rates import CurrencyConverter
from src.infrastructure.futu_dataframe import futu_dataframe_records
from src.application.report_labels import label_sell_put_candidates
from src.application.report_summaries import summarize_sell_put
from src.application.scan_sell_put import run_sell_put_scan
from src.application.candidate_scanning import (
    evidence_summary_from_decisions,
    resolve_scan_strategy,
    project_evidence_scan_status,
    project_evidence_scan_status as _evidence_scan_status,
)
from src.application.sell_put_cash import (
    enrich_sell_put_candidates_with_cash,
)
from src.application.sell_put_strategy_risk import (
    enrich_and_filter_sell_put_underwriting,
    resolve_sell_put_underwriting_config,
)
from src.application.strategy_policy import SELL_PUT_FAMILY, strategy_semantics_for_side_config


def _optional_float(mapping: dict[str, Any], key: str) -> float | None:
    value = mapping.get(key)
    if value is None:
        return None
    return float(value)


def _enrich_sell_put_cash(
    *,
    df_labeled: pd.DataFrame,
    symbol: str,
    portfolio_ctx: dict[str, Any] | None,
    exchange_rate_converter: CurrencyConverter,
    demo_capacity: bool = False,
    runtime_root: str | Path | None = None,
) -> pd.DataFrame:
    if df_labeled.empty:
        return df_labeled
    return enrich_sell_put_candidates_with_cash(
        df_labeled=df_labeled,
        symbol=symbol,
        portfolio_ctx=portfolio_ctx,
        exchange_rate_converter=exchange_rate_converter,
        demo_capacity=demo_capacity,
        runtime_root=runtime_root,
    )


def run_sell_put_scan_and_summarize(
    *,
    symbol: str,
    symbol_cfg: dict[str, Any],
    sp: dict[str, Any],
    required_data_dir: Path,
    exchange_rate_converter: CurrencyConverter,
    portfolio_ctx: dict[str, Any] | None,
    global_sell_put_liquidity: dict[str, Any] | None = None,
    final_candidates_sink_fn: Callable[[str, list[dict[str, Any]]], None] | None = None,
    candidate_decisions_sink_fn: (
        Callable[[str, list[dict[str, Any]]], None] | None
    ) = None,
    required_data_frame: pd.DataFrame | None = None,
    demo_capacity: bool = False,
    resolved_strategy: ResolvedStrategy | None = None,
    runtime_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    sell_put_semantics = strategy_semantics_for_side_config(family=SELL_PUT_FAMILY, side_cfg=sp)

    liquidity = resolve_candidate_liquidity(global_sell_put_liquidity)
    window = resolve_candidate_window(
        {"min_dte": resolved_strategy.config.min_dte, "max_dte": resolved_strategy.config.max_dte}
        if resolved_strategy is not None else sp, defaults=DEFAULT_SELL_PUT_WINDOW,
    )
    strategy = resolve_scan_strategy(
        mode="put", cfg=(resolved_strategy.config if resolved_strategy is not None else
                         resolve_sell_put_underwriting_config({**sp, "max_spread_ratio": liquidity.max_spread_ratio})),
        symbol=symbol, portfolio_ctx=portfolio_ctx, resolved_strategy=resolved_strategy,
    )
    candidate_decisions: list[dict[str, Any]] = []

    df_sp_lab = run_sell_put_scan(
        symbols=[symbol],
        input_root=required_data_dir,
        min_dte=window.min_dte,
        max_dte=window.max_dte,
        # Underwriting applies return/income thresholds once, after CNY enrichment.
        min_annualized_net_return=0.0,
        min_net_income=0.0,
        min_strike=strategy.config.min_strike if strategy is not None else _optional_float(sp, 'min_strike'),
        max_strike=strategy.config.max_strike if strategy is not None else _optional_float(sp, 'max_strike'),
        min_open_interest=None,
        min_volume=None,
        max_spread_ratio=liquidity.max_spread_ratio,
        strategy_family=sell_put_semantics.strategy_family,
        strategy_profile=sell_put_semantics.scan_strategy_profile,
        calculation_decision_sink_fn=candidate_decisions.extend,
        resolved_strategy=strategy,
        required_data_frames=(
            {symbol: required_data_frame}
            if required_data_frame is not None
            else None
        ),
    )
    df_sp_lab = label_sell_put_candidates(df_sp_lab)
    if not df_sp_lab.empty:
        df_sp_lab = _enrich_sell_put_cash(
            df_labeled=df_sp_lab,
            symbol=symbol,
            portfolio_ctx=portfolio_ctx,
            exchange_rate_converter=exchange_rate_converter,
            demo_capacity=demo_capacity,
            runtime_root=runtime_root,
        )
    if not df_sp_lab.empty:
        df_sp_lab = enrich_and_filter_sell_put_underwriting(
            df_labeled=df_sp_lab,
            symbol=symbol,
            sell_put_cfg={
                **sp,
                "max_spread_ratio": liquidity.max_spread_ratio,
            },
            portfolio_ctx=portfolio_ctx,
            exchange_rate_converter=exchange_rate_converter,
            decision_sink_fn=candidate_decisions.extend,
            resolved_strategy=strategy,
        )

    candidate_records = None
    if final_candidates_sink_fn is not None:
        candidate_records = futu_dataframe_records(df_sp_lab)
        final_candidates_sink_fn(
            "put",
            [dict(item) for item in candidate_records],
        )
    if candidate_decisions_sink_fn is not None:
        candidate_decisions_sink_fn("put", candidate_decisions)

    summary = summarize_sell_put(
        df_sp_lab, symbol, symbol_cfg=symbol_cfg, candidate_records=candidate_records,
    )
    evidence = evidence_summary_from_decisions(
        decisions=candidate_decisions,
        accepted_count=len(df_sp_lab),
    )
    summary["_evidence_summary"] = evidence
    status, reason = _evidence_scan_status(
        evidence=evidence,
        candidate_count=len(df_sp_lab),
    )
    summary["_strategy_status"] = status
    summary["_strategy_reason"] = reason
    return [summary]


def empty_sell_put_summary(symbol: str, *, symbol_cfg: dict[str, Any]) -> dict[str, Any]:
    return summarize_sell_put(pd.DataFrame(), symbol, symbol_cfg=symbol_cfg)
