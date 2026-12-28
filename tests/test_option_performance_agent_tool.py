from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tools import positions
from src.application.performance.service import _metric_semantics, REPORT_SCHEMA_VERSION, OptionPerformanceReadError


def _report(*, include_rows: bool = False) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "metric_semantics": _metric_semantics("terminated"),
        "basis": "terminated",
        "period": {
            "kind": "mtd", "start_date": "2026-09-01", "as_of_date": "2026-09-02",
            "start_at_ms": 1788192000000, "end_exclusive_at_ms": 1788364800000,
            "statistic_days": 2, "reporting_timezone": "Asia/Shanghai",
            "freshness_status": "historical",
        },
        "scope": {"config_key": "us", "accounts": ["lx"], "brokers": ["富途"]},
        "coverage": {
            "status": "complete", "complete_for": "full_query",
            "included_count": 1, "total_count": 1, "omitted_count": 0,
        },
        "freshness": {"status": "historical", "as_of": "2026-09-02T23:59:59.999+08:00"},
        "terminated_option_net_income": {
            "by_currency": {},
            "cny_total": {"currency": "CNY", "amount": 0, "status": "observed", "missing": []},
        },
        "sell_option_win_rate": {
            "winning_contracts": 0, "eligible_contracts": 0, "rate": None,
            "status": "not_applicable", "missing": [],
        },
        "buy_option_win_rate": {
            "winning_contracts": 0, "eligible_contracts": 0, "rate": None,
            "status": "not_applicable", "missing": [],
        },
        "option_return": {"by_currency": {}},
        "daily_occupied_capital": {"by_currency": {"USD": {"amount": 5000, "status": "observed", "missing": []}}},
        "breakdowns": {
            "opening_years": [], "opening_months": [], "accounts": [], "currencies": [],
            "leg_types": [], "attribution_strategies": [], "parent_universes": [], "symbols": [],
        },
        "quality": {
            "status": "observed", "missing": [], "diagnostics": [],
            "ledger_input_hash": "a" * 64,
        },
    }
    if include_rows:
        value["rows"] = [{"fact_id": "fact-1", "status": "observed", "missing": []}]
    return value


def _legacy_report():
    value = _report()
    value.pop("basis")
    value["schema_version"] = "option_performance.report.v3"
    value["option_net_cashflow"] = value.pop("terminated_option_net_income")
    value["period_option_net_cashflow"] = {
        "schema_version": "period_option_net_cashflow.v1", "by_currency": {},
        "cny_total": {"currency": "CNY", "amount": 0, "status": "observed", "missing": []},
        "status": "observed", "missing": [],
    }
    return value


def _call(payload: dict[str, Any]):
    return positions.OPTION_PERFORMANCE_REPORT_TOOL.call(payload)


def _patch_dependencies(monkeypatch: pytest.MonkeyPatch, *, report: dict[str, Any] | None = None) -> dict[str, Any]:
    calls: dict[str, Any] = {}
    monkeypatch.setattr(
        positions,
        "load_runtime_config",
        lambda **_kwargs: (
            Path("/tmp/config.us.json"),
            {"accounts": ["lx", "sy"], "portfolio": {}},
        ),
    )
    monkeypatch.setattr(
        positions,
        "resolve_public_data_config_path",
        lambda _payload, _portfolio: Path("/tmp/portfolio.runtime.json"),
    )
    monkeypatch.setattr(
        positions,
        "open_performance_query_ledger_from_data_config",
        lambda **_kwargs: (Path("/tmp/portfolio.runtime.json"), object()),
    )
    monkeypatch.setattr(positions, "repo_base", lambda: Path("/tmp"))
    monkeypatch.setattr(positions, "mask_path", lambda value: str(value))

    def _build(_repo, **kwargs):
        calls.update(kwargs)
        return report if report is not None else _report(include_rows=kwargs["include_rows"])

    monkeypatch.setattr(positions, "build_option_period_performance", _build)
    return calls


def _contains_not_observed(value: object) -> bool:
    if isinstance(value, dict):
        return any(_contains_not_observed(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_not_observed(item) for item in value)
    return value == "not_observed"


def test_option_performance_report_is_the_canonical_payload_without_legacy_presentation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_dependencies(monkeypatch)

    data, warnings, meta = _call({
        "config_key": "us", "account": " LX ", "broker": " FUTU ", "period": "mtd",
        "as_of_date": "2026-09-02", "include_rows": True,
    })

    assert data["daily_occupied_capital"] == _report()["daily_occupied_capital"]
    assert warnings == []
    assert set(data) == {
        "schema_version", "metric_semantics", "basis",
        "period", "scope", "coverage", "freshness", "terminated_option_net_income",
        "sell_option_win_rate", "buy_option_win_rate", "option_return",
        "daily_occupied_capital", "breakdowns", "quality", "rows",
    }
    assert calls["account"] == "lx"
    assert calls["broker"] == "富途"
    assert calls["configured_accounts"] == ["lx", "sy"]
    assert calls["config_key"] == "us"
    assert calls["include_rows"] is True
    assert meta["freshness_status"] == "historical"
    assert data["coverage"]["complete_for"] == "full_query"
    assert not _contains_not_observed(data)


def test_option_performance_report_omitted_scope_is_configured_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_dependencies(monkeypatch)

    data, _warnings, _meta = _call({"period": "ytd", "as_of_date": "2026-09-02"})

    assert calls["account"] is None
    assert calls["broker"] is None
    assert calls["configured_accounts"] == ["lx", "sy"]
    assert calls["period"].kind == "ytd"
    assert "rows" not in data


@pytest.mark.parametrize(
    "payload",
    [
        {"period": "month"},
        {"period": "mtd", "month": "2026-09"},
        {"period": "ytd", "year": 2026},
        {"period": "mtd", "start_date": "2026-09-01"},
        {"period": "mtd", "end_date": "2026-09-02"},
        {"period": "mtd", "refresh_quotes": False},
    ],
)
def test_option_performance_report_rejects_removed_inputs(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    _patch_dependencies(monkeypatch)

    with pytest.raises(AgentToolError) as caught:
        _call(payload)

    assert caught.value.code == "INPUT_ERROR"


def test_option_performance_report_accepts_natural_periods(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_dependencies(monkeypatch)

    _call({"period": "month", "month": "2026-08", "include_rows": True})
    assert calls["period"].kind == "month"
    assert calls["period"].requested_end_date == "2026-08-31"
    assert calls["include_rows"] is True

    _call({"period": "year", "year": 2025})
    assert calls["period"].kind == "year"
    assert calls["period"].requested_end_date == "2025-12-31"


def test_option_performance_report_translates_only_stable_read_reasons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_dependencies(monkeypatch)

    def _raise(_repo, **_kwargs):
        raise OptionPerformanceReadError(
            "scope_unproven",
            "ledger_control_graph_invalid",
            "scope_unproven",
        )

    monkeypatch.setattr(positions, "build_option_period_performance", _raise)
    with pytest.raises(AgentToolError) as caught:
        _call({"period": "mtd"})

    assert caught.value.code == "READ_ERROR"
    assert caught.value.details == {
        "reason_codes": ["ledger_control_graph_invalid", "scope_unproven"]
    }
    assert "scope_unproven" not in caught.value.message


@pytest.mark.parametrize(
    "dependency",
    [
        "load_runtime_config",
        "resolve_public_data_config_path",
        "open_performance_query_ledger_from_data_config",
        "repo_base",
    ],
)
def test_option_performance_report_classifies_dependency_resolution_failure(
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    _patch_dependencies(monkeypatch)
    monkeypatch.setattr(
        positions,
        dependency,
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("private path")),
    )

    with pytest.raises(AgentToolError) as caught:
        _call({"period": "mtd"})

    assert caught.value.code == "READ_ERROR"
    assert caught.value.details == {"reason_codes": ["ledger_read_failed"]}
    assert "private path" not in caught.value.message


def test_option_performance_output_contract_has_only_the_new_business_fields() -> None:
    contract = positions.OPTION_PERFORMANCE_REPORT_TOOL.output_contract

    assert contract["evidence_type"] == "aggregate"
    assert "schema_version" not in contract
    for field in ("schema_version", "metric_semantics", "period_option_net_cashflow"):
        for field_set in ("fact_fields", "model_value_fields", "model_preview_fields"):
            assert field in contract[field_set]
    for field in ("period_option_net_cashflow.missing", "period_option_net_cashflow.cny_total.missing",
                  "period_option_net_cashflow.by_currency.*.*.missing"):
        assert field in contract["missing_data_fields"]
        assert field in contract["model_missing_data_fields"]
    assert "option_net_cashflow" in contract["fact_fields"]
    assert "sell_option_win_rate" in contract["fact_fields"]
    assert "buy_option_win_rate" in contract["fact_fields"]
    assert "option_return" in contract["fact_fields"]
    assert "daily_occupied_capital" in contract["fact_fields"]
    assert "daily_occupied_capital" in contract["model_value_fields"]
    assert "daily_occupied_capital" in contract["model_preview_fields"]
    assert "daily_occupied_capital.by_currency.*.missing" in contract["model_missing_data_fields"]
    assert "option_net_cashflow.cny_total.missing" in contract["missing_data_fields"]
    assert "option_net_cashflow.cny_total.missing" in contract["model_missing_data_fields"]
    serialized = str(contract)
    for removed in ("pnl.", "activity.", "assignment_lifecycle", "presentation", "refresh_quotes"):
        assert removed not in serialized


def test_option_performance_tool_schema_exposes_only_the_frozen_inputs() -> None:
    tool = positions.OPTION_PERFORMANCE_REPORT_TOOL

    assert set(tool.input_schema) == {
        "config_key", "config_path", "data_config", "account", "broker", "period",
        "as_of_date", "month", "year",
        "contract_version", "opening_start", "opening_end", "observation_date",
        "leg_type", "strategy",
        "include_rows", "basis", "view", "group_by", "symbol", "limit", "cursor",
        "eval_view", "eval_strategy", "eval_symbol", "window_kind", "start_at_ms", "end_at_ms",
    }
    assert tool.input_schema["period"]["enum"] == ["mtd", "ytd", "month", "year", "day",
        "week", "quarter", "rolling30", "rolling90", "rolling1y", "inception"]
    assert set(tool.bot_input_fields) == {
        "config_key", "account", "broker", "period", "as_of_date", "month", "year",
        "contract_version", "opening_start", "opening_end", "observation_date",
        "leg_type", "strategy",
        "basis", "view", "group_by", "symbol", "limit", "cursor",
        "eval_view", "eval_strategy", "eval_symbol", "window_kind", "start_at_ms", "end_at_ms",
    }
    assert "include_rows" not in tool.bot_input_fields


def test_evaluation_output_contract_declares_row_page() -> None:
    contract = positions.OPTION_PERFORMANCE_REPORT_TOOL.resolve_output_contract({"basis": "evaluation"})
    assert "row_page" in contract["model_value_fields"]
    assert "row_page" in contract["model_preview_fields"]
