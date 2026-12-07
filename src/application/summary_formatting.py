from __future__ import annotations

from typing import Any

import pandas as pd

from src.application.report_formatting import num, pct, strike_text, native_option_amount, native_option_currency
from domain.domain.strategy_vocab import canonical_strategy_id, STRATEGY_SELL_PUT, STRATEGY_COVERED_CALL


SUMMARY_DEFAULTS = {
    'symbol': '-',
    'strategy': '-',
    'candidate_count': 0,
    'top_contract': None,
    'annualized_return': None,
    'net_income': None,
    'strike': None,
    'dte': None,
    'risk_label': None,
    'note': '',
}


def apply_summary_defaults(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col, default in SUMMARY_DEFAULTS.items():
        if col not in out.columns:
            out[col] = default
    return out


def _present_text(value: Any, default: str = '-') -> str:
    if pd.isna(value) or not value:
        return default
    return str(value)


def _present_int(value: Any, default: str = '-') -> str:
    if pd.isna(value):
        return default
    return str(int(value))


def format_summary_row(row: pd.Series) -> str:
    candidate_count = 0 if pd.isna(row['candidate_count']) else int(row['candidate_count'])
    ordinary = canonical_strategy_id(row.get("strategy")) in {STRATEGY_SELL_PUT, STRATEGY_COVERED_CALL}
    currency = native_option_currency(row.get("option_ccy"), symbol=row.get("symbol"))
    annual_label = "折算年化" if ordinary else "年化"
    income = (f"净权利金 {native_option_amount(row.get('net_income'), currency)}/张" if ordinary
              else f"净收入 {num(row['net_income'])}")
    limit = f"建议卖出限价 {native_option_amount(row.get('sell_limit'), currency, quote=True)} | " if ordinary else ""
    return (
        f"- {row['symbol']} | {row['strategy']} | 候选 {candidate_count} | "
        f"Top {_present_text(row['top_contract'])} | {limit}{annual_label} {pct(row['annualized_return'])} | "
        f"{income} | DTE {_present_int(row['dte'])} | "
        f"Strike {strike_text(row['strike'])} | {_present_text(row['risk_label'])} | "
        f"{_present_text(row['note'])}"
    )
