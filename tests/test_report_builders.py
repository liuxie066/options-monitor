"""Regression tests for report_builders schema compatibility."""

from __future__ import annotations

from pathlib import Path

import pandas as pd


def test_build_symbols_summary_tolerates_missing_annualized_return_column(tmp_path: Path) -> None:

    from src.application.report_builders import build_symbols_summary

    summary_rows = [
        {
            'symbol': '0700.HK',
            'strategy': 'sell_put',
            'candidate_count': 1,
            'top_contract': 'TENCENT-TEST',
            'strike': 280.0,
            'dte': 30,
            'risk_label': '中',
            'note': 'ok',
        }
    ]

    td = tmp_path
    report_dir = Path(td)
    build_symbols_summary(summary_rows, report_dir, is_scheduled=False)

    txt_path = report_dir / 'symbols_summary.txt'
    csv_path = report_dir / 'symbols_summary.csv'
    assert txt_path.exists()
    assert csv_path.exists()

    txt = txt_path.read_text(encoding='utf-8')
    assert '年化 -' in txt
    assert '净权利金 —/张' in txt

    df = pd.read_csv(csv_path)
    assert 'annualized_return' in df.columns
    assert 'net_income' in df.columns
    assert pd.isna(df.loc[0, 'annualized_return'])
    assert pd.isna(df.loc[0, 'net_income'])


def test_build_symbols_digest_deduplicates_symbols_without_combo_yield_section(tmp_path: Path) -> None:

    from src.application.report_builders import build_symbols_digest

    td = tmp_path
    report_dir = Path(td)
    (report_dir / "nvda_sell_put_alerts.txt").write_text("put alert\n", encoding="utf-8")
    (report_dir / "nvda_sell_call_alerts.txt").write_text("call alert\n", encoding="utf-8")
    (report_dir / "nvda_combo_yield_alerts.txt").write_text("enhance alert\n", encoding="utf-8")

    build_symbols_digest(["NVDA", "NVDA", "NVDA"], report_dir)

    text = (report_dir / "symbols_digest.txt").read_text(encoding="utf-8")
    assert text.count("## NVDA") == 1
    assert "### Cash-Secured Put (CSP)" in text
    assert "### Covered Call (CC)" in text
    assert "### Combo Yield" not in text
    assert "enhance alert" not in text
    assert "### Rebound Combo" not in text
    assert "combo alert" not in text
    assert "组合增强" not in text
    assert "SP+LC" not in text
    assert "CC+LP" not in text


def test_scheduled_symbols_summary_keeps_csv_without_rendering_text(tmp_path, monkeypatch, capsys):
    from src.application import report_builders

    rows = [{"symbol": "0700.HK", "strategy": "sell_put"}]
    report_builders.build_symbols_summary(rows, tmp_path)
    expected_csv = (tmp_path / "symbols_summary.csv").read_bytes()
    assert capsys.readouterr().out.splitlines() == [
        "[DONE] symbols summary text -> symbols_summary.txt",
        "[DONE] symbols summary -> symbols_summary.csv",
    ]

    scheduled = tmp_path / "scheduled"
    scheduled.mkdir()

    def fail_if_rendered(_row):
        raise AssertionError("scheduled summaries must not render text")

    monkeypatch.setattr(report_builders, "format_summary_row", fail_if_rendered)
    report_builders.build_symbols_summary(rows, scheduled, is_scheduled=True)

    assert (scheduled / "symbols_summary.csv").read_bytes() == expected_csv
    assert not (scheduled / "symbols_summary.txt").exists()
    assert capsys.readouterr().out == ""
