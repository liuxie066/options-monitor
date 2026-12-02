from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import src.application.performance.service as performance_service
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance.period import PeriodRequest, normalize_performance_period
from domain.domain.trade_contract_identity import derive_trade_side
from src.application.cash_conversion import attach_trade_event_cash_conversions
from src.application.performance.service import (
    OptionPerformanceReadError,
    build_option_period_performance,
)
from src.application.bot import tools as bot_tools


_TZ = ZoneInfo("Asia/Shanghai")
_ROW_FIELDS = {
    "fact_id",
    "open_lot_id",
    "open_event_id",
    "terminal_event_id",
    "account",
    "broker",
    "symbol",
    "currency",
    "leg_type",
    "attribution_strategy",
    "strategy_group_id",
    "source_stock_lot_id",
    "opened_at_ms",
    "terminal_at_ms",
    "expiration_ymd",
    "terminal_kind",
    "state",
    "strike",
    "multiplier",
    "contracts",
    "opening_option_cash",
    "opening_actual_fee",
    "terminal_option_cash",
    "terminal_actual_fee",
    "option_net_cashflow",
    "occupied_capital",
    "capital_days",
    "win_eligible",
    "win",
    "status",
    "missing",
}


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=_TZ).timestamp() * 1000)


def _event(
    event_id: str,
    event_type: str,
    at: str,
    *,
    target_lot_id: str | None = None,
    target_event_id: str | None = None,
    fx_rate: float | None = 7.0,
) -> TradeEvent:
    key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100,
        expiration_ymd="2026-09-30",
        )
    event = TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=_ms(at),
        contract_key=key,
        contracts=1 if event_type in {"open", "close"} else 0,
        price=2 if event_type == "open" else 1,
        currency="USD",
        source="test",
        multiplier=100,
        fees=0,
        lot_id="lot-1" if event_type == "open" else None,
        target_lot_id=target_lot_id,
        target_event_id=target_event_id,
        raw_payload={
            # §9.2 step 3: the contract key no longer carries the position side,
            # so the short put side travels as the trade side of the event.
            "side": derive_trade_side(event_type, "short") or "",
            "close_type": "buy_to_close" if event_type == "close" else None,
            "fee_provenance": {"basis": "actual", "amount": 0, "source": "test"},
        },
    )
    if fx_rate is None:
        return event
    return attach_trade_event_cash_conversions(
        event,
        fx_payload={
            "rates": {"USDCNY": fx_rate},
            "timestamp": datetime.fromtimestamp(
                event.event_time_ms / 1000,
                tz=timezone.utc,
            ).isoformat(),
        },
        observed_at_ms=event.event_time_ms + 1,
    )


class _Repo:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.read_count = 0

    def list_trade_events(self) -> list[dict]:
        self.read_count += 1
        return list(self.rows)

    def list_position_lots(self) -> list[dict]:
        return []


class _InvalidRepo(_Repo):
    def list_trade_events(self):
        self.read_count += 1
        return tuple(self.rows)


def _period():
    return normalize_performance_period(
        PeriodRequest(period="mtd", as_of_date="2026-09-02"),
        report_now_ms=_ms("2026-09-03T12:00:00"),
    )


def _build_report(repo, **overrides):
    return build_option_period_performance(
        repo,
        **{
            "period": _period(),
            "basis": "opening_cohort",
            "config_key": "us",
            "configured_accounts": ("lx",),
            **overrides,
        },
    )


def _contains_not_observed(value: object) -> bool:
    if isinstance(value, dict):
        return any(_contains_not_observed(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_not_observed(item) for item in value)
    return value == "not_observed"






def test_service_reads_one_tuple_and_serializes_only_the_canonical_contract() -> None:
    repo = _Repo(
        [
            _event("open", "open", "2026-09-01T10:00:00").to_dict(),
            _event(
                "close",
                "close",
                "2026-09-02T10:00:00",
                target_lot_id="lot-1",
                fx_rate=7.2,
            ).to_dict(),
        ]
    )

    report = _build_report(repo, configured_accounts=("lx", "sy"), include_rows=True, basis="terminated")

    assert report["daily_occupied_capital"]["by_currency"]["USD"] == {
        "amount": 5000.0, "status": "observed", "missing": [],
    }
    assert repo.read_count == 1
    assert set(report) == {
        "schema_version",
        "metric_semantics",
        "basis",
        "period",
        "scope",
        "coverage",
        "freshness",
        "terminated_option_net_income",
        "sell_option_win_rate",
        "buy_option_win_rate",
        "sell_option_cash_distribution",
        "buy_option_cash_distribution",
        "option_return",
        "daily_occupied_capital",
        "breakdowns",
        "quality",
        "rows",
    }
    assert report["scope"] == {
        "config_key": "us",
        "accounts": ["lx", "sy"],
        "brokers": ["富途"],
    }
    assert report["period"]["freshness_status"] == "historical"
    assert report["coverage"] == {
        "status": "complete",
        "complete_for": "full_query",
        "included_count": 1,
        "total_count": 1,
        "omitted_count": 0,
    }
    assert report["freshness"] == {
        "status": "historical",
        "as_of": "2026-09-02T23:59:59.999+08:00",
    }
    assert len(report["quality"]["ledger_input_hash"]) == 64
    assert set(report["rows"][0]) == (_ROW_FIELDS - {"option_net_cashflow"}) | {"terminated_option_net_income"}
    assert report["terminated_option_net_income"]["by_currency"]["USD"]["amount"] == 100.0
    cny_total = report["terminated_option_net_income"]["cny_total"]
    assert cny_total["currency"] == "CNY"
    assert cny_total["amount"] == 680.0
    assert cny_total["status"] == "observed"
    assert cny_total["missing"] == []
    assert report["quality"]["status"] == "observed"
    assert not _contains_not_observed(report)
    assert report["schema_version"] == "option_performance.report.v4"
    assert report["metric_semantics"]["option_return"] == {
        "selection": "terminal_event_time", "numerator": "terminated_option_net_income",
    }
    assert "option_net_cashflow" not in report and "period_option_net_cashflow" not in report
    assert report["basis"] == "terminated"
    assert report["breakdowns"]["symbols"][0]["terminated_option_net_income"]["by_currency"]["USD"]["amount"] == 100.0


def test_service_period_cash_includes_prior_opening_close_without_changing_cohort() -> None:
    opened = _event("prior-open", "open", "2026-08-20T10:00:00")
    closed = _event("close", "close", "2026-09-02T10:00:00", target_lot_id="lot-1")
    report = _build_report(_Repo([opened.to_dict(), closed.to_dict()]), include_rows=True)

    cashflow = _build_report(_Repo([opened.to_dict(), closed.to_dict()]), basis="cashflow")
    assert cashflow["period_option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == -100.0
    assert "option_net_cashflow" not in cashflow and "terminated_option_net_income" not in cashflow
    assert "period_option_net_cashflow" not in report
    income = _build_report(_Repo([opened.to_dict(), closed.to_dict()]), basis="terminated")
    assert income["terminated_option_net_income"]["by_currency"]["USD"]["amount"] == 100.0
    assert report["option_net_cashflow"]["by_currency"] == {}
    assert report["option_return"]["by_currency"] == {}
    assert report["sell_option_win_rate"]["eligible_contracts"] == 0
    assert report["rows"] == []
    assert report["breakdowns"]["symbols"] == []


def test_report_semantics_are_not_mutable_across_requests() -> None:
    report = _build_report(_Repo([]))
    report["metric_semantics"]["option_return"]["numerator"] = "wrong"
    assert _build_report(_Repo([]))["metric_semantics"]["option_return"]["numerator"] == "option_net_cashflow"


def test_service_keeps_native_cash_when_cny_conversion_is_missing() -> None:
    report = _build_report(
        _Repo([_event("open", "open", "2026-09-01T10:00:00", fx_rate=None).to_dict()])
    )

    assert report["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == 200.0
    assert report["option_net_cashflow"]["cny_total"]["amount"] is None
    assert report["option_net_cashflow"]["cny_total"]["status"] == "partial"
    assert report["quality"]["status"] == "partial"
    assert "cash_conversion_missing" in report["quality"]["missing"]


def test_service_reports_hkd_return_while_close_reason_is_pending() -> None:
    key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="0700.HK",
        option_type="put", strike=430, expiration_ymd="2026-09-30",
    )
    opened = replace(
        _event("open", "open", "2026-09-01T10:00:00", fx_rate=None),
        contract_key=key, contracts=4, price=1, currency="HKD",
    )
    closed = replace(
        _event("close", "close", "2026-09-02T10:00:00",
               target_lot_id="lot-1", fx_rate=None),
        contract_key=key, contracts=4, price=0, currency="HKD",
        raw_payload={
            "side": "buy", "close_type": "cause_pending",
            "fee_provenance": {"basis": "actual", "amount": 0, "source": "broker"},
        },
    )
    report = _build_report(_Repo([opened.to_dict(), closed.to_dict()]), include_rows=True)

    assert report["rows"][0]["state"] == "terminated"
    assert report["option_return"]["by_currency"]["HKD"]["rate"] is not None
    assert report["sell_option_win_rate"]["rate"] is None
    assert "close_reason_pending" in report["quality"]["missing"]


@pytest.mark.parametrize(
    ("field", "value", "issue"),
    [
        ("native_currency", "?", "identity_contract_mismatch"),
        ("native_amount", "1e999999", "invalid_numeric_contract"),
    ],
)
def test_service_keeps_native_cash_when_cny_conversion_is_malformed(
    field: str,
    value: str,
    issue: str,
) -> None:
    event = _event("open", "open", "2026-09-01T10:00:00")
    raw_payload = dict(event.raw_payload)
    conversions = dict(raw_payload["cash_conversions"])
    gross = dict(conversions["option_trade_cash_gross"])
    gross[field] = value
    conversions["option_trade_cash_gross"] = gross
    raw_payload["cash_conversions"] = conversions

    report = _build_report(_Repo([replace(event, raw_payload=raw_payload).to_dict()]))

    assert report["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == 200.0
    assert report["option_net_cashflow"]["cny_total"]["amount"] is None
    assert report["option_net_cashflow"]["cny_total"]["status"] == "partial"
    assert f"cash_conversion_corrupt:{issue}" in report["quality"]["missing"]


def test_service_fails_before_read_when_scope_is_unproved() -> None:
    repo = _Repo([])
    with pytest.raises(OptionPerformanceReadError) as caught:
        _build_report(repo, account="ghost")
    assert caught.value.reason_codes == ("scope_unproven",)
    assert repo.read_count == 0


def test_service_reports_observed_empty_for_a_canonical_broker_with_no_matching_events() -> None:
    repo = _Repo([_event("open", "open", "2026-09-01T10:00:00").to_dict()])

    report = _build_report(repo, broker="ibkr")

    assert report["scope"]["brokers"] == ["ibkr"]
    assert report["quality"]["status"] == "observed"
    assert report["option_net_cashflow"]["by_currency"] == {}
    assert report["option_net_cashflow"]["cny_total"]["amount"] == 0.0


def test_service_canonicalizes_futu_broker_aliases_before_filtering() -> None:
    repo = _Repo([_event("open", "open", "2026-09-01T10:00:00").to_dict()])

    report = _build_report(repo, broker="FUTU")

    assert report["scope"]["brokers"] == ["富途"]
    assert report["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == 200.0


def test_service_rejects_an_invalid_repository_result_instead_of_reporting_empty() -> None:
    repo = _InvalidRepo([])
    with pytest.raises(OptionPerformanceReadError) as caught:
        _build_report(repo)
    assert caught.value.reason_codes == ("ledger_read_failed",)
    assert repo.read_count == 1


def test_service_classifies_tuple_and_control_graph_failures() -> None:
    duplicate = _event("same", "open", "2026-09-01T10:00:00").to_dict()
    with pytest.raises(OptionPerformanceReadError) as tuple_error:
        _build_report(_Repo([duplicate, duplicate]))
    assert tuple_error.value.reason_codes == ("ledger_tuple_invalid",)

    missing_target = _event(
        "void",
        "void",
        "2026-09-02T11:00:00",
        target_event_id="missing",
    ).to_dict()
    with pytest.raises(OptionPerformanceReadError) as graph_error:
        _build_report(_Repo([missing_target]))
    assert graph_error.value.reason_codes == ("ledger_control_graph_invalid",)


@pytest.mark.parametrize("mismatch", ["contract", "time"])
def test_service_rejects_control_target_identity_and_time_errors(mismatch):
    original = _event("open", "open", "2026-09-01T10:00:00")
    void = _event("void", "void", "2026-09-02T11:00:00", target_event_id="open")
    if mismatch == "contract":
        void = replace(void, contract_key=replace(void.contract_key, underlying_symbol="AAPL"))
    else:
        void = replace(void, event_time_ms=original.event_time_ms - 1)
    with pytest.raises(OptionPerformanceReadError) as caught:
        _build_report(_Repo([original.to_dict(), void.to_dict()]))
    assert caught.value.reason_codes == ("ledger_control_graph_invalid",)


@pytest.mark.parametrize("current", [False, True])
def test_report_uses_expiry_or_actual_close_for_each_account_without_mutating_ledger(current):
    from copy import deepcopy

    first = _event("floor-lx", "open", "2026-09-01T10:00:00")
    second = replace(_event("floor-sy", "open", "2026-09-01T11:00:00"),
        contract_key=replace(first.contract_key, account="sy"), lot_id="lot-sy")
    rows = [first.to_dict(), second.to_dict()]
    if not current:
        rows.extend([
            _event("close-lx", "close", "2026-09-01T12:00:00", target_lot_id="lot-1").to_dict(),
            replace(_event("close-sy", "close", "2026-09-01T12:30:00", target_lot_id="lot-sy"),
                    contract_key=second.contract_key).to_dict(),
        ])
    repo = _Repo(rows)
    before = deepcopy(rows)
    period = normalize_performance_period(
        PeriodRequest(period="mtd", as_of_date="2026-09-01"),
        report_now_ms=_ms("2026-09-01T12:00:00") - 1 if current else _ms("2026-09-02T12:00:00"),
    )
    report = _build_report(repo, period=period, configured_accounts=("lx", "sy"), include_rows=True)
    returns = report["option_return"]["by_currency"]["USD"]
    expected_rows = [295833.3333333333, 295416.6666666667] if current else [10000.0, 10000.0]
    assert [row["capital_days"] for row in report["rows"]] == expected_rows
    assert returns["capital_days"] == (591250.0 if current else 20000.0)
    assert returns["average_occupied_capital"] == (1182500.0 if current else 20000.0)
    assert returns["rate"] == (0.000338266385 if current else 0.01)
    assert returns["annualized_rate"] == (0.246934460888 if current else 3.65)
    assert report["option_net_cashflow"]["by_currency"]["USD"]["total"]["amount"] == (400.0 if current else 200.0)
    assert {item["key"] for item in report["breakdowns"]["accounts"]} == {"lx", "sy"}
    for item, expected in zip(report["breakdowns"]["accounts"], expected_rows, strict=True):
        assert item["option_return"]["by_currency"]["USD"]["capital_days"] == expected
    again = _build_report(repo, period=period, configured_accounts=("lx", "sy"), include_rows=True)
    assert again == report
    assert repo.rows == before


def test_daily_capital_uses_effective_carry_in_void_and_no_cash_fx_evidence():
    opened = _event("open", "open", "2026-08-20T00:00:00", fx_rate=None)
    closed = _event("close", "close", "2026-09-01T12:00:00", target_lot_id="lot-1")
    void = _event("void", "void", "2026-09-02T00:00:00", target_event_id="close")
    repo = _Repo([opened.to_dict(), closed.to_dict()])
    report = _build_report(repo)
    assert report["daily_occupied_capital"]["by_currency"]["USD"]["amount"] == 2500
    assert report["option_return"]["by_currency"] == {}
    repo.rows.append(void.to_dict())
    reopened = _build_report(repo)
    assert reopened["daily_occupied_capital"]["by_currency"]["USD"] == {
        "amount": 10000, "status": "observed", "missing": [],
    }
    repo.rows.append(_event("void-open", "void", "2026-09-02T01:00:00", target_event_id="open").to_dict())
    assert _build_report(repo)["daily_occupied_capital"] == {"by_currency": {}}
