from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import pytest



def test_build_notification_block_compact_sell_put() -> None:
    from src.application.notify_symbols import _build_notification_block_compact

    current_year = datetime.now().year
    out = _build_notification_block_compact(
        symbol_name="腾讯",
        action_label="卖Put",
        contract=f"{current_year}-04-29 460",
        income_line="- 收益: 权利金=2.3 | 年化 12% | 净收 2300",
        contract_line="- 合约: 行权价=460 | 数量=1张(默认) | DTE=29",
        risk_line="- 风控: 风险=保守 | delta=0.25 | IV=0.45",
        detail_line="- 资金: 保证金占用=¥46000",
        note="通过准入",
        suggestion="2.3",
    )

    assert "🟢 腾讯 460P · 04-29 · 建议卖出限价 2.3" in out
    assert "收益｜权利金 2.3 · 年化 12% · 29天" in out
    assert "风险｜保守 · Δ 0.25 · 担保 ¥46000" in out
    assert "---" not in out


def test_format_alert_line_compact_sell_put() -> None:
    from src.application.notify_symbols import _format_alert_line_compact

    line = "腾讯 | sell_put | 2026-04-29 460 | 年化 12% | 净收入 2300 | DTE 29 | Strike 460 | mid 2.3 | ccy USD | cash_req_cny ¥46000 | delta 0.25 | 风险 保守 | 通过准入"
    out = _format_alert_line_compact(line, account_label="lx")

    assert "🟢 腾讯" in out
    assert "年化 12%" in out
    assert "---" not in out
    assert "###" not in out


def test_format_alert_line_compact_sell_put_shows_event_risk() -> None:
    from src.application.notify_symbols import _format_alert_line_compact

    line = "腾讯 | sell_put | 2026-04-29 460 | 年化 12% | 净收入 2300 | DTE 29 | Strike 460 | mid 2.3 | ccy USD | cash_req_cny ¥46000 | delta 0.25 | event earnings@2026-04-20 | 风险 保守 | 通过准入"
    out = _format_alert_line_compact(line, account_label="lx")

    assert "🟢 腾讯" in out
    assert "事件 earnings@2026-04-20" in out
    assert "---" not in out


def test_fmt_date_compact_same_year() -> None:
    from src.application.notify_symbols import _fmt_date_compact

    current_year = datetime.now().year
    result = _fmt_date_compact(f"{current_year}-04-29 460")
    assert result == "@ 04-29"


def test_fmt_date_compact_other_year() -> None:
    from src.application.notify_symbols import _fmt_date_compact

    next_year = datetime.now().year + 1
    result = _fmt_date_compact(f"{next_year}-04-29 460")
    assert result == f"@ {next_year}-04-29"


def test_fmt_pct_compact() -> None:
    from src.application.notify_symbols import _fmt_pct_compact

    assert _fmt_pct_compact("12%") == "12%"
    assert _fmt_pct_compact("8.5%") == "8.5%"
    assert _fmt_pct_compact("0.05") == "5.0%"


def test_build_notification_compact_style() -> None:
    from src.application.notify_symbols import build_notification

    alerts_text = "## 高优先级\n腾讯 | sell_put | 2026-04-29 460 | 年化 12% | 净收入 2300 | DTE 29 | Strike 460 | mid 2.3 | ccy USD | 风险 保守 | 通过准入\n"
    out = build_notification("", alerts_text, render_style="compact")

    assert "### CSP" in out
    assert "🟢 腾讯" in out
    assert "---" not in out


def test_build_notification_defaults_to_compact_and_rejects_unknown_renderer() -> None:
    from src.application.notify_symbols import build_notification

    alerts_text = "## 高优先级\n腾讯 | sell_put | 2026-04-29 460 | 年化 12% | 净收入 2300 | DTE 29 | Strike 460 | mid 2.3 | ccy USD | 风险 保守 | 通过准入\n"

    assert build_notification("", alerts_text) == build_notification("", alerts_text, render_style="compact")
    with pytest.raises(ValueError, match="compact, legacy"):
        build_notification("", alerts_text, render_style="unknown")


def test_build_notification_legacy_style_uses_flat_fields() -> None:
    from src.application.notify_symbols import build_notification

    alerts_text = "## 高优先级\n腾讯 | sell_put | 2026-04-29 460 | 年化 12% | 净收入 2300 | DTE 29 | Strike 460 | mid 2.3 | ccy USD | 风险 保守 | 通过准入\n"
    with pytest.warns(DeprecationWarning, match="Legacy Tick renderer"):
        out = build_notification("", alerts_text, render_style="legacy")

    assert "｜CSP｜" not in out
    assert "**[当前账户] 腾讯｜2026-04-29 460**" in out
    assert "收益｜" in out
    assert "---" not in out


def test_build_notification_compact_keeps_medium_strategy_with_total_limit() -> None:
    from src.application.notify_symbols import build_notification

    put_lines = [
        (
            f"PUT{i} | sell_put | 2026-06-19 10{i}P | 年化 {20 - i:.2f}% | 净收入 {100 + i:.2f} | "
            f"DTE 30 | Strike 10{i} | 中性 | ccy USD | mid 1.000 | 通过准入后，收益/风险组合较强，值得优先看。"
        )
        for i in range(1, 7)
    ]
    medium_call = (
        "CALL1 | sell_call | 2026-06-19 180C | 年化 6.50% | 净收入 80.00 | "
        "DTE 30 | Strike 180 | 保守 | ccy USD | mid 0.800 | cover 1 | shares 100(-0) | 已通过准入，可作为 CC 备选。"
    )
    alerts_text = (
        "## 高优先级\n"
        + "\n".join(put_lines)
        + "\n\n## 中优先级\n"
        + medium_call
        + "\n"
    )

    out = build_notification("", alerts_text, render_style="compact")

    assert out.count("🟢 PUT") == 5
    assert "PUT5" in out
    assert "PUT6" not in out
    assert "CALL1" in out
    assert "🟢 CC CALL1" in out
    assert out.index("### CSP") < out.index("### CC")


@pytest.mark.parametrize("strategy", ["sell_put", "sell_call"])
@pytest.mark.parametrize("annual,expected", [
    ("-8.00%", "-8.0%"), ("-18.25%", "-18.2%"), ("-0.05%", "-0.1%"),
    ("0.00%", "0.0%"), ("8.00%", "8.0%"), ("+8.00%", "8.0%"),
])
def test_compact_preserves_signed_annual_across_strategies(strategy, annual, expected) -> None:
    from src.application.notify_symbols import build_notification

    contract = "95P" if strategy == "sell_put" else "110C"
    strike = "110" if strategy == "sell_call" else "95"
    alerts = (
        f"## 低优先级\n[腾讯](0700.HK) | {strategy} | 2026-11-20 {contract} | "
        f"年化 {annual} | 净收入 95 | DTE 30 | Strike {strike} | 中性 | ccy HKD | "
        "mid 0.95\n"
    )
    compact = build_notification("", alerts)
    assert f"年化 {expected}" in compact
    assert "腾讯" in compact
    assert "组合增强" not in compact
    assert "组合收益" not in compact
    assert compact == build_notification("", alerts)
    with pytest.warns(DeprecationWarning, match="Legacy Tick renderer"):
        legacy = build_notification("", alerts, render_style="legacy")
    assert f"年化 {annual}" in legacy


@pytest.mark.parametrize("action", ["卖Put", "CC"])
@pytest.mark.parametrize("note,eligible", [
    ("所需担保现金不足，仅供观察。", True),
    ("组合所需现金未知。", False), ("", False),
])
def test_compact_caution_note_preserves_existing_prefix_and_cc_boundary(action, note, eligible) -> None:
    from src.application.notify_symbols import _build_notification_block_compact

    out = _build_notification_block_compact(
        symbol_name="NVDA", action_label=action, contract="2026-11-20 95P",
        income_line="权利金=95 | 年化 8%", contract_line="Strike=95 | DTE=30",
        risk_line="风险=中性", detail_line="", note=note,
    )
    assert out.count("备注｜") == int(eligible and action != "CC")
    if eligible and action != "CC":
        assert f"备注｜{note}" in out


@pytest.mark.parametrize("annual", ["", "-", "缺失(告警未提供年化)"])
def test_compact_missing_annual_does_not_invent_zero_or_warning(annual) -> None:
    from src.application.notify_symbols import build_notification

    alerts = (
        "## 低优先级\nNVDA | sell_put | 2026-11-20 95P | "
        f"年化 {annual} | DTE 30 | Strike 95 | 中性\n"
    )
    compact = build_notification("", alerts)
    assert "年化" not in compact
    assert "仅供观察" not in compact
    assert "Combo Yield" not in compact
    assert "组合增强" not in compact
