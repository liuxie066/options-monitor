"""Shared compact v4 close text for sealed reports and Daily Brief projections."""
from typing import Any, Mapping

from domain.domain.close_advice import safe_float
from src.application.report_formatting import native_option_amount


def v4_close_lines(row: Mapping[str, Any]) -> list[str]:
    metrics = row.get("metrics") or row
    put = row["option_type"] == "put"
    label, key = ("剩余年化", "remaining_max_annualized_return") if put else ("解锁成本率", "unlock_cost_rate")

    def amount(field: str) -> str:
        return native_option_amount(metrics[field], row["currency"]).removesuffix(".00")

    strike = str(row.get("strike") or "—").removesuffix(".0")
    lines = [
        f"{row['symbol']} {row['option_type'].upper()} {strike} · 建议平仓",
        f"净兑现 {float(metrics['net_capture_ratio']):.2%} · 可锁定 {amount('estimated_pnl_if_close_net')}",
        f"买回 {amount('all_in_close_cost')} · {label} {float(metrics[key]):.2%} · {int(float(metrics['dte']))}天",
    ]
    old_distance = safe_float(metrics.get("previous_otm_distance"))
    old_delta = safe_float(metrics.get("previous_abs_delta"))
    distance = safe_float(metrics.get("otm_distance"))
    if old_distance is not None and old_delta is not None and distance is not None:
        lines.append(f"⚠️ 虚值 {old_distance:.2%}→{distance:.2%} · |Δ| {old_delta:.2f}→{abs(float(metrics['delta'])):.2f}")
    return lines
