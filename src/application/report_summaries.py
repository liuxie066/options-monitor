"""Report summary helpers.

Stage 3 refactor target: make run_pipeline orchestration-only.

These functions are intentionally pure (DataFrame -> dict) and must not perform I/O.
"""

from __future__ import annotations

from typing import Any

import pandas as pd

from domain.domain.strategy_core import rank_candidates, explain_ranked_candidates
from src.infrastructure.futu_dataframe import futu_dataframe_records
from src.application.report_formatting import native_option_currency
from src.application.numeric_helpers import safe_float as _safe_float


COMMON_EMPTY_ROW = {
    'candidate_count': 0,
    'top_contract': '',
    'expiration': '',
    'strike': None,
    'dte': None,
    'net_income': None,
    'annualized_return': None,
    'risk_label': '',
    'delta': None,
    'iv': None,
    'mid': None,
    'bid': None,
    'ask': None,
    'option_ccy': None,
    'note': '无候选',
}

SELL_PUT_EMPTY_FIELDS = {
    'sell_limit': None,
    'max_new_contracts': None,
    'cash_required_native': None,
    'cash_free_effective_native': None,
    'cash_available_effective_native': None,
    'cash_native_currency': None,
    'cash_capacity_basis': None,
    'cash_fx_status': None,
    'earnings_evidence_status': '',
    'earnings_has_event': False,
    'earnings_event_dates': '',
    'cash_secured_used_usd': 0.0,
    'cash_secured_used_usd_symbol': None,
    'cash_secured_used_cny': None,
    'cash_secured_used_cny_total': None,
    'cash_secured_used_cny_symbol': None,
    'cash_required_usd': None,
    'cash_available_usd': None,
    'cash_free_usd': None,
    'cash_available_usd_est': None,
    'cash_free_usd_est': None,
    'cash_available_cny': None,
    'cash_free_cny': None,
    'cash_available_total_cny': None,
    'cash_free_total_cny': None,
    'cash_required_cny': None,
    'cash_requirement_unavailable_reason': None,
    'cash_secured_unavailable_reason': None,
    'term_matched_rv': None,
    'iv_rv_ratio': None,
    'iv_minus_rv': None,
    'abs_delta': None,
    'position_sizing_basis': None,
    'symbol_concentration_after_existing_assignments': None,
    'portfolio_nav_cny': None,
    'portfolio_nav_after_existing_assignments_cny': None,
    'portfolio_nav_after_candidate_assignment_cny': None,
    'concentration_unavailable_reason': None,
    'symbol_concentration_current': None,
    'symbol_concentration_after_existing_puts': None,
    'portfolio_risk_warnings': None,
    'single_trade_concentration': None,
    'symbol_concentration_after': None,
    'total_short_put_concentration_after': None,
}

def _empty_summary_row(symbol: str, strategy: str, *, extra_fields: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        'symbol': symbol,
        'strategy': strategy,
        **COMMON_EMPTY_ROW,
        **(extra_fields or {}),
    }


def _safe_int(value: Any) -> int | None:
    parsed = _safe_float(value)
    if parsed is None:
        return None
    try:
        return int(parsed)
    except Exception:
        return None


def _safe_bool(value: Any) -> bool:
    try:
        if pd.isna(value):
            return False
    except Exception:
        pass
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in {'1', 'true', 'yes', 'y'}
    return bool(value)


def _safe_text(value: Any) -> str:
    try:
        if pd.isna(value):
            return ''
    except Exception:
        pass
    return str(value or '').strip()


def _read_first_float(df: pd.DataFrame, column: str) -> float | None:
    try:
        if column not in df.columns or df.empty:
            return None
        value = df[column].iloc[0]
        if pd.notna(value):
            return float(value)
    except Exception:
        return None
    return None


def _strike_token(value: Any) -> str:
    strike = _safe_float(value)
    if strike is None:
        return ''
    return str(int(strike)) if float(strike).is_integer() else str(strike)


def _format_top_contract(top: pd.Series, suffix: str) -> str:
    expiration = _safe_text(top.get('expiration'))
    strike_token = _strike_token(top.get('strike'))
    if expiration and strike_token:
        return f"{expiration} {strike_token}{suffix}"
    return _safe_text(top.get('contract_symbol') or top.get('option_symbol') or top.get('top_contract'))


def _build_ranked_row(
    *,
    symbol: str,
    strategy: str,
    df: pd.DataFrame,
    top: pd.Series,
    annualized_key: str,
    contract_suffix: str,
    note: str,
    extra_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row = _empty_summary_row(symbol, strategy, extra_fields=extra_fields)
    row['candidate_count'] = len(df)
    if isinstance(top.get("ranking"), dict):
        row["ranking"] = top["ranking"]
    if isinstance(top.get("strategy_core"), dict):
        row["strategy_core"] = top["strategy_core"]
    row.update({
        'top_contract': _format_top_contract(top, contract_suffix),
        'expiration': _safe_text(top.get('expiration')),
        'strike': _safe_float(top.get('strike')),
        'dte': _safe_int(top.get('dte')),
        'net_income': _safe_float(top.get('net_income')),
        'annualized_return': _safe_float(top.get(annualized_key)),
        'risk_label': _safe_text(top.get('risk_label')),
        'delta': _safe_float(top.get('delta')) if 'delta' in top else None,
        'iv': _safe_float(top.get('implied_volatility')) if 'implied_volatility' in top else None,
        'mid': _safe_float(top.get('mid')) if 'mid' in top else None,
        'sell_limit': _safe_float(top.get('sell_limit')),
        'bid': _safe_float(top.get('bid')) if 'bid' in top else None,
        'ask': _safe_float(top.get('ask')) if 'ask' in top else None,
        'option_ccy': (native_option_currency(top.get('currency'))
                       or native_option_currency(top.get('option_ccy'), symbol=symbol)),
        'symbol_concentration_current': _safe_float(top.get('symbol_concentration_current')),
        'position_sizing_basis': _safe_text(top.get('position_sizing_basis')),
        'symbol_concentration_after_existing_assignments': _safe_float(top.get('symbol_concentration_after_existing_assignments')),
        'portfolio_nav_cny': _safe_float(top.get('portfolio_nav_cny')),
        'portfolio_nav_after_existing_assignments_cny': _safe_float(top.get('portfolio_nav_after_existing_assignments_cny')),
        'portfolio_nav_after_candidate_assignment_cny': _safe_float(top.get('portfolio_nav_after_candidate_assignment_cny')),
        'concentration_unavailable_reason': _safe_text(top.get('concentration_unavailable_reason')),
        'symbol_concentration_after_existing_puts': _safe_float(top.get('symbol_concentration_after_existing_puts')),
        'portfolio_risk_warnings': _safe_text(top.get('portfolio_risk_warnings')),
        'symbol_concentration_after': _safe_float(top.get('symbol_concentration_after')),
        'note': note,
    })
    return row


def _sell_put_extras(df: pd.DataFrame, top: pd.Series) -> dict[str, Any]:
    return {
        'sell_limit': _safe_float(top.get('sell_limit')),
        'max_new_contracts': _safe_float(top.get('max_new_contracts')),
        'cash_required_native': _safe_float(top.get('cash_required_native')),
        'cash_free_effective_native': _safe_float(top.get('cash_free_effective_native')),
        'cash_available_effective_native': _safe_float(top.get('cash_available_effective_native')),
        'cash_native_currency': _safe_text(top.get('cash_native_currency')),
        'cash_capacity_basis': _safe_text(top.get('cash_capacity_basis')),
        'cash_fx_status': _safe_text(top.get('cash_fx_status')),
        'earnings_evidence_status': _safe_text(top.get('earnings_evidence_status')),
        'earnings_has_event': _safe_bool(top.get('earnings_has_event')),
        'earnings_event_dates': _safe_text(top.get('earnings_event_dates')),
        'cash_secured_used_usd': _read_first_float(df, 'cash_secured_used_usd'),
        'cash_secured_used_usd_symbol': _read_first_float(df, 'cash_secured_used_usd_symbol'),
        'cash_secured_used_cny': _read_first_float(df, 'cash_secured_used_cny'),
        'cash_secured_used_cny_total': _read_first_float(df, 'cash_secured_used_cny_total'),
        'cash_secured_used_cny_symbol': _read_first_float(df, 'cash_secured_used_cny_symbol'),
        'cash_required_usd': _safe_float(top.get('cash_required_usd')),
        'cash_available_usd': _read_first_float(df, 'cash_available_usd'),
        'cash_free_usd': _read_first_float(df, 'cash_free_usd'),
        'cash_available_usd_est': _read_first_float(df, 'cash_available_usd_est'),
        'cash_free_usd_est': _read_first_float(df, 'cash_free_usd_est'),
        'cash_available_cny': _read_first_float(df, 'cash_available_cny'),
        'cash_free_cny': _read_first_float(df, 'cash_free_cny'),
        'cash_available_total_cny': _read_first_float(df, 'cash_available_total_cny'),
        'cash_free_total_cny': _read_first_float(df, 'cash_free_total_cny'),
        'cash_required_cny': _read_first_float(df, 'cash_required_cny'),
        'cash_requirement_unavailable_reason': top.get('cash_requirement_unavailable_reason'),
        'cash_secured_unavailable_reason': top.get('cash_secured_unavailable_reason'),
        'term_matched_rv': _safe_float(top.get('term_matched_rv')),
        'iv_rv_ratio': _safe_float(top.get('iv_rv_ratio')),
        'iv_minus_rv': _safe_float(top.get('iv_minus_rv')),
        'abs_delta': _safe_float(top.get('abs_delta')),
        'single_trade_concentration': _safe_float(top.get('single_trade_concentration')),
        'total_short_put_concentration_after': _safe_float(top.get('total_short_put_concentration_after')),
    }


def _top_candidate(records: list[dict[str, Any]], *, mode: str) -> pd.Series | None:
    ranked = rank_candidates(records, mode=mode, only_top=True)
    if not ranked:
        return None
    top = pd.Series(ranked[0])
    if any(row.get("strategy_core") for row in records):
        contract = str(top.get("contract_symbol") or top.get("option_symbol") or "")
        # Priority depends on the whole group, even when only the winner is displayed.
        explanation = explain_ranked_candidates(
            records, mode=mode, only_contract=contract,
        ).get(contract, {})
        if "net_delivery_tier" in explanation:
            top["ranking"] = explanation
    return top


def summarize_sell_put(
    df: pd.DataFrame,
    symbol: str,
    *,
    symbol_cfg: dict | None = None,
    candidate_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ = symbol_cfg or {}
    row = _empty_summary_row(symbol, 'sell_put', extra_fields=SELL_PUT_EMPTY_FIELDS)
    if df.empty:
        return row

    records = futu_dataframe_records(df) if candidate_records is None else candidate_records
    top = _top_candidate(records, mode="put")
    if top is None:
        row['candidate_count'] = len(df)
        return row

    return _build_ranked_row(
        symbol=symbol,
        strategy='sell_put',
        df=df,
        top=top,
        annualized_key='annualized_net_return_on_cash_basis',
        contract_suffix='P',
        note='有候选',
        extra_fields=_sell_put_extras(df, top),
    )


def summarize_sell_call(
    df: pd.DataFrame, symbol: str, *, symbol_cfg: dict | None = None,
    candidate_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ = symbol_cfg or {}
    row = _empty_summary_row(symbol, 'sell_call')
    if df.empty:
        return row

    records = futu_dataframe_records(df) if candidate_records is None else candidate_records
    top = _top_candidate(records, mode="call")
    if top is None:
        row['candidate_count'] = len(df)
        return row

    try:
        cover_avail = int(top.get('covered_contracts_available', 0) or 0)
    except Exception:
        cover_avail = 0
    try:
        shares_total = int(top.get('shares_total', 0) or 0)
    except Exception:
        shares_total = 0
    try:
        shares_locked = int(top.get('shares_locked', 0) or 0)
    except Exception:
        shares_locked = 0

    return _build_ranked_row(
        symbol=symbol,
        strategy='sell_call',
        df=df,
        top=top,
        annualized_key='annualized_net_premium_return',
        contract_suffix='C',
        note=f'有候选 | cover_avail {cover_avail} | shares_total {shares_total} | shares_locked {shares_locked}',
    )
