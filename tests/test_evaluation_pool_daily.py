"""Dynamic returns reuse, but cannot impersonate or complete, independent daily evidence."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest

from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import OptionInstrumentKey, StockInstrumentKey
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from test_evaluation_dynamic_pool import (
    DAY, START, active, bind, capital, details, option, pack, point, price, read, statement, transfer, val,
)
from test_evaluation_strategy_sharpe import daily_facts


def daily_pool(writer, period, *, currency="USD", constant=False, shift=True, use_days=True):
    start, end = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
    dates = list(range(start, end + DAY, DAY))
    assert dates[-1] == end
    opened = option(currency + "-carry", "open", -2, symbol="MKT", price=20, currency=currency, expiration="2026-12-30")
    writer.upsert_trade_event(opened)
    contract = OptionInstrumentKey.from_contract_key(opened.contract_key, currency=currency, multiplier=100)
    events, balances, marks = [], [], []
    profit = 0
    cash = 12000
    for i, at in enumerate(dates):
        change = (106 if i % 2 else -94) if i and not constant else 0
        profit += change
        moves = shift and at < end and change
        if moves:
            events.append(transfer(at, -change))
        marks.append(price(contract, at, Decimal(20) - Decimal(profit) / 100, currency, period))
        balances.append(point(at, cash - (change if moves and period.kind == "observation" else 0)))
        if moves:
            cash -= change
    raw = statement(period, balances, events=events, currency=currency)
    series, rf = daily_facts(dates, currency=currency)
    series["balance_boundary"] = period.balance_boundary
    if use_days:
        raw.update(daily_cutoffs_ms=dates, calendar_timezone="Asia/Shanghai", calendar_evidence_refs=["trading-days"],
                   calendar_complete_verified=True)
    return {**pack(raw), "risk_free_rate_series": rf, "supplemental_valuation_marks": marks}, series


def setup(tmp_path, *, days=60, kind="statement", **kwargs):
    writer = SQLiteOptionPositionsRepository(tmp_path / "daily.sqlite3")
    period = EvaluationWindow(kind, START, START + days*DAY)
    facts, original = daily_pool(writer, period, **kwargs)
    return writer, facts, period, original


def ratio(result):
    return result["homepage"][0]["risk"]["sharpe"]


@pytest.mark.parametrize("kind", ["statement", "observation"])
@pytest.mark.parametrize("currency", ["HKD", "USD"])
def test_derived_daily_performance_and_sharpe_follow_approved_equity(tmp_path, kind, currency):
    writer, facts, period, original = setup(tmp_path, kind=kind, currency=currency)
    result = read(writer, facts, period)
    summary, = details(result, "allocation")
    assert val(summary, "derived_days") == 60 and summary["segments"] == 60
    assert Decimal(summary["strategy_pnl"]) == 360
    assert Decimal(summary["opening_equity"]) == 10000
    assert Decimal(summary["closing_equity"]) == 9906
    assert [Decimal(r["principal"]) for r in details(result, "segment")] == [10000]*60
    assert [Decimal(r["daily_return"]) for r in details(result, "day")] == [Decimal(".0106"), Decimal("-.0094")]*30
    assert len(details(result, "movement")) == 59
    assert abs(val(capital(result), "allocated_return") - (Decimal("1.0106")*Decimal(".9906"))**30 + 1) < Decimal("1e-24")
    check = ratio(result)
    assert check["series_source"] == "derived_strategy_pool" and check["borrowed_from_account"] is False
    assert check["sample_n"] == 60 and Decimal(check["value"]).quantize(Decimal(".001")) == Decimal(".787")
    facts["strategy_daily_returns"] = [original, deepcopy(original)]
    check = ratio(read(writer, facts, period))
    assert check["sample_n"] == 60 and check["series_source"] == "verified_strategy_daily_series"
    assert Decimal(check["value"]).quantize(Decimal(".001")) == Decimal(".787")


@pytest.mark.parametrize(("flaw", "gap"), [
    ("rate", "daily_risk_free_rate_missing"), ("currency", "daily_risk_free_rate_missing"),
    ("external", "strategy_daily_return_missing"), ("spoof", "strategy_daily_series_source_invalid"),
    ("conflict", "strategy_daily_source_conflict"), ("short", "sharpe_requires_60_trading_days"),
    ("evidence", "daily_risk_free_rate_evidence_unproven"),
])
def test_daily_evidence_cannot_blend_or_patch_samples(tmp_path, flaw, gap):
    writer, facts, period, original = setup(tmp_path, days=59 if flaw == "short" else 60)
    if flaw == "rate":
        facts["risk_free_rate_series"].pop(3)
    elif flaw == "currency":
        facts["risk_free_rate_series"][3]["currency"] = "HKD"
    elif flaw == "evidence":
        facts["risk_free_rate_series"][3]["evidence_refs"] = []
    elif flaw in ("external", "conflict", "spoof"):
        if flaw == "external":
            original["observations"].pop(3)
        elif flaw == "conflict":
            original["observations"][3]["daily_return"] = "0.2"
        else:
            original["series_source"] = "derived_strategy_pool"
        facts["strategy_daily_returns"] = [original]
    result = read(writer, facts, period)
    assert ratio(result)["value"] is None and gap in ratio(result)["missing_reasons"]
    assert capital(result)["allocated_return"]["value"] is not None


def test_missing_day_cannot_revoke_verified_period_or_external_series(tmp_path):
    writer, facts, period, original = setup(tmp_path, shift=False)
    history, = facts["strategy_pool_history"]
    expected = Decimal(360) / 10000
    history["balances"].pop(12)
    result = read(writer, facts, period)
    assert val(capital(result), "allocated_return") == expected
    assert details(result, "allocation")[0]["derived_days"]["missing_reasons"] == ["pool_balance_at_cutoff_missing"]
    assert ratio(result)["value"] is None
    facts["strategy_daily_returns"] = [original]
    assert Decimal(ratio(read(writer, facts, period))["value"]).quantize(Decimal(".001")) == Decimal(".787")
    facts["strategy_daily_returns"] = []
    history["daily_cutoffs_ms"] = [START, START+60000, START+120000, START+60*DAY]
    fail = read(writer, facts, period)
    assert details(fail, "allocation")[0]["derived_days"]["missing_reasons"] == ["strategy_daily_calendar_unproven"]
    assert not details(fail, "day") and val(capital(fail), "allocated_return") == expected


def test_no_strategy_gain_freeze_and_constant_daily_excess_do_not_make_a_sharpe(tmp_path):
    writer, facts, period, _ = setup(tmp_path, constant=True)
    for i, balance in enumerate(facts["strategy_pool_history"][0]["balances"]):
        balance.update(available_cash=12000 - i*100, frozen_cash=i*100, available_cash_excludes_frozen=True)
    result = read(writer, facts, period)
    assert ratio(result)["reason_code"] == "zero_excess_return_variance"
    assert val(capital(result), "allocated_return") == 0
    assert len(details(result, "segment")) == 1 and len(details(result, "day")) == 60


def test_other_account_declaration_cannot_hide_allocated_idle_assets(tmp_path):
    writer, facts, period, series = setup(tmp_path)
    end = period.effective_end_exclusive_at_ms
    spare = bind(account="spare")
    spare["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": end, "verified": True,
                                    "no_allocated_funds": True, "evidence_refs": ["external"]}
    facts["physical_account_bindings"].append(spare)
    facts["strategy_daily_returns"] = [series]
    assert ratio(read(writer, facts, period, accounts=("lx", "spare")))["sample_n"] == 60
    facts["strategy_pool_history"].append(statement(period, [point(START, 2000), point(end, 2000)], account="spare"))
    conflicting = read(writer, facts, period, accounts=("lx", "spare"))
    assert ratio(conflicting)["value"] is None
    assert capital(conflicting)["allocated_return"]["missing_reasons"] == ["pool_strategy_exclusion_conflict"]
    assert ratio(read(writer, facts, period))["sample_n"] == 60


def test_one_currency_uses_all_selected_equity_once_for_every_day_and_segment(tmp_path):
    writer, facts, period, _ = setup(tmp_path)
    primary, = facts["strategy_pool_history"]
    dates = primary["daily_cutoffs_ms"]
    second = statement(period, [point(at, 10000) for at in dates], account="spare")
    second.update(daily_cutoffs_ms=dates, calendar_timezone="Asia/Shanghai",
                  calendar_complete_verified=True, calendar_evidence_refs=["second-account-days"])
    facts.update(pack(primary, second, deepcopy(primary)))
    out = read(writer, facts, period, accounts=("lx", "spare"))
    assert [Decimal(r["daily_return"]) for r in details(out, "day")] == [Decimal(".0053"), Decimal("-.0047")]*30
    assert [Decimal(r["principal"]) for r in details(out, "segment")] == [20000]*60
    summary, = details(out, "allocation")
    assert summary["accounts_n"] == 2 and Decimal(summary["strategy_pnl"]) == 360
    assert ratio(out)["sample_n"] == 60 and Decimal(ratio(out)["value"]).quantize(Decimal(".001")) == Decimal(".630")
    assert {r["account"] for r in ratio(out)["physical_accounts"]} == {"lx", "spare"}
    second["daily_cutoffs_ms"] = [dates[0], *dates[2:]]
    gap = read(writer, facts, period, accounts=("lx", "spare"))
    assert ratio(gap)["value"] is None and val(capital(gap), "allocated_return") == val(capital(out), "allocated_return")
    assert details(gap, "allocation")[0]["derived_days"]["missing_reasons"] == ["pool_daily_calendar_conflict"]
    assert Decimal(ratio(read(writer, facts, period))["value"]).quantize(Decimal(".001")) == Decimal(".787")


@pytest.mark.parametrize("kind", ["observation", "statement"])
def test_daily_interval_with_intraday_inflow_uses_both_segments_without_counting_an_extra_day(tmp_path, kind):
    writer = SQLiteOptionPositionsRepository(tmp_path / "day.sqlite3")
    period = EvaluationWindow(kind, START, START + DAY)
    at, end = START + DAY//2, START + DAY
    opened = option("prior", "open", -1, price=3)
    writer.upsert_trade_event(opened)
    key = OptionInstrumentKey.from_contract_key(opened.contract_key, currency="USD", multiplier=100)
    points = [point(START, 10200), point(at, 20100 if kind == "observation" else 10200), point(end, 20100)]
    raw = statement(period, points, events=[transfer(at, 9900)])
    raw.update(daily_cutoffs_ms=[START, end], calendar_timezone="Asia/Shanghai", calendar_complete_verified=True,
               calendar_evidence_refs=["one-day"])
    facts = pack(raw)
    facts["supplemental_valuation_marks"] = [price(key, t, amount, period=period)
                                              for t, amount in ((START, 2), (at, 1), (end, 3))]
    out = read(writer, facts, period)
    day, = details(out, "day")
    assert day["segments"] == 2 and Decimal(day["strategy_pnl"]) == -100
    assert [Decimal(s["principal"]) for s in details(out, "segment")] == [10000, 20000]
    assert Decimal(day["daily_return"]) == val(capital(out), "allocated_return") == Decimal("-.0001")
    assert ratio(out)["expected_n"] == 1 and "sharpe_requires_60_trading_days" in ratio(out)["missing_reasons"]


@pytest.mark.parametrize("replacement", ["withdrawal", "zero", "only_zero", "positive", "transfer", "intermediate"])
def test_independent_exclusion_competes_only_with_current_allocations(tmp_path, replacement):
    writer, facts, period, series = setup(tmp_path)
    end = period.effective_end_exclusive_at_ms
    spare = bind(account="spare")
    spare["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": end, "verified": True,
                                     "no_allocated_funds": True, "evidence_refs": ["no-funding"]}
    facts["physical_account_bindings"].append(spare)
    facts["strategy_daily_returns"] = [series]
    a, = facts["strategy_pool_history"]
    first = statement(period, [point(START, 2000), point(end, 2000)], account="spare")
    second = dict(statement(period, [point(t, 0) for t in a["daily_cutoffs_ms"]], account="spare"), revision=2)
    if replacement == "withdrawal":
        second = dict(first, revision=2, withdrawn=True, status="withdrawn")
    elif replacement == "positive":
        second = dict(first, revision=2)
    elif replacement == "transfer":
        second["events"] = [transfer(START+DAY, 100), transfer(START+2*DAY, -100)]
    elif replacement == "intermediate":
        second["balances"][2]["cash_total"] = "100"
    versions = [second] if replacement == "only_zero" else [first, second]
    for _ in range(2):
        data = {**facts, "strategy_pool_history": [a, *versions]}
        answer = read(writer, data, period, accounts=("lx", "spare"))
        if replacement in ("positive", "transfer", "intermediate"):
            assert capital(answer)["allocated_return"]["missing_reasons"] == ["pool_strategy_exclusion_conflict"]
            assert ratio(answer)["value"] is None
        else:
            assert val(capital(answer), "allocated_return").quantize(Decimal(".0001")) == Decimal(".0335")
            assert Decimal(ratio(answer)["value"]).quantize(Decimal(".001")) == Decimal(".787")
            assert ratio(answer)["sample_n"] == 60
        versions.reverse()
    spare.pop("strategy_exclusion")
    result = read(writer, data, period, accounts=("lx", "spare"))
    assert ratio(result)["value"] is None
    assert capital(result)["allocated_return"]["value"] is None


@pytest.mark.parametrize("currency", ["USD", "HKD"])
def test_missing_cash_does_not_erase_another_members_allocated_stock(tmp_path, currency):
    writer, facts, period, series = setup(tmp_path, currency=currency)
    old = active("b-stock", -5, 20, 100, currency=currency)
    writer.upsert_trade_event(replace(old, contract_key=replace(old.contract_key, account="spare")))
    binding = bind(currency, "spare")
    facts["physical_account_bindings"].append(binding)
    facts["strategy_daily_returns"] = [series]
    primary, = facts["strategy_pool_history"]
    points = []
    for t in primary["daily_cutoffs_ms"]:
        points.append(dict(point(t, 0, ("b-stock", "OTHER", 20, 20)), allocated_equity="2000"))
        mark = price(StockInstrumentKey("OTHER", currency), t, 100, currency, period)
        facts["supplemental_valuation_marks"].append(dict(mark, account="spare"))
    second = statement(period, points, account="spare", monitors={"OTHER": True}, currency=currency)
    for field in ("daily_cutoffs_ms", "calendar_timezone", "calendar_evidence_refs", "calendar_complete_verified"):
        second[field] = primary[field]
    facts["strategy_pool_history"].append(second)
    both = ("lx", "spare")
    full = read(writer, facts, period, accounts=both)
    assert val(capital(full), "allocated_return").quantize(Decimal(".0001")) == Decimal(".0283")
    assert Decimal(ratio(full)["value"]).quantize(Decimal(".001")) == Decimal(".756")
    binding["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": period.effective_end_exclusive_at_ms,
                                     "verified": True, "no_allocated_funds": True, "evidence_refs": ["no-funding"]}
    for absent in ((), ("net_unsettled",), ("cash_total",), ("cash_total", "net_unsettled", "allocated_equity")):
        second["balances"] = [{k: v for k, v in pt.items() if k not in absent} for pt in points]
        result = read(writer, facts, period, accounts=both)
        assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_strategy_exclusion_conflict"]
        assert ratio(result)["value"] is None and ratio(result)["sample_n"] == 0
    assert Decimal(ratio(read(writer, facts, period))["value"]).quantize(Decimal(".001")) == Decimal(".787")
    binding.pop("strategy_exclusion")
    gap = read(writer, facts, period, accounts=both)
    assert capital(gap)["allocated_return"]["missing_reasons"] == ["pool_cash_unverified"]
    assert details(gap, "shares")[0]["allocated_active_shares"] == "20"
    assert ratio(gap)["value"] is None


@pytest.mark.parametrize("evidence", [{"allocated_equity": 100}, {"cash_total": 100}, {"net_unsettled": 100},
                                      {"available_cash": 100}, {"frozen_cash": 100}])
def test_disclosed_member_balance_cannot_be_excluded_by_missing_components(tmp_path, evidence):
    writer, facts, period, series = setup(tmp_path)
    end = period.effective_end_exclusive_at_ms
    spare = bind(account="spare")
    spare["strategy_exclusion"] = {"start_at_ms": START, "end_exclusive_at_ms": end,
                                    "verified": True, "no_allocated_funds": True, "evidence_refs": ["no-funding"]}
    facts["physical_account_bindings"].append(spare)
    facts["strategy_daily_returns"] = [series]
    cut = point(START, 0)
    cut.pop("cash_total")
    cut.pop("net_unsettled")
    cut.update(evidence, available_cash_excludes_frozen=True)
    facts["strategy_pool_history"].append(statement(period, [cut, point(end, 0)], account="spare"))
    result = read(writer, facts, period, accounts=("lx", "spare"))
    assert capital(result)["allocated_return"]["missing_reasons"] == ["pool_strategy_exclusion_conflict"]
    assert ratio(result)["value"] is None
