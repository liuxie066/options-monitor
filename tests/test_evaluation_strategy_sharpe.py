"""The account path cannot provide or repair a strategy observation."""
from decimal import Decimal

import pytest

from domain.domain.performance.evaluation_risk import evaluate_daily_risk, evaluate_strategy_sharpe


def daily_facts(cutoffs, *, account="lx", broker="futu", currency="USD"):
    series = {"strategy_scope": "overall_option_strategy", "currency": currency,
              "physical_accounts": [{"account": account, "broker": broker}],
              "series_source": "verified_strategy_daily_series", "return_method": "strategy_twr",
              "includes_unrealized": True, "boundary_flows_removed": True, "evidence_refs": ["independent-strategy"],
              "start_at_ms": cutoffs[0], "end_at_ms": cutoffs[-1], "daily_cutoffs_ms": cutoffs,
              "calendar_evidence_refs": ["synthetic-calendar"], "calendar_complete_verified": True, "observations": []}
    rates = []
    for index, (left, right) in enumerate(zip(cutoffs, cutoffs[1:])):
        series["observations"].append({"start_at_ms": left, "end_at_ms": right,
            "daily_return": "0.0106" if index % 2 == 0 else "-0.0094", "evidence_refs": [f"strategy-{index}"]})
        rates.append({"currency": currency, "at_ms": right, "start_at_ms": left,
                      "daily_return": "0.0001", "evidence_refs": [f"rf-{index}"]})
    return series, rates


def ratio(series, rates, *, scopes=(("lx", "富途"),)):
    return evaluate_strategy_sharpe([series], rates, scopes=scopes, currency="USD",
                                    start=series["start_at_ms"], end=series["end_at_ms"])


def test_strategy_sharpe_matches_independent_60_day_sample_and_different_account():
    cutoffs = [1_750_000_000_000 + n * 86_400_000 for n in range(61)]
    series, rates = daily_facts(cutoffs)
    answer = ratio(series, rates)
    assert Decimal(answer["value"]).quantize(Decimal("0.001")) == Decimal("0.787")
    assert answer["sample_n"] == 60 and answer["annualization_trading_days"] == 252
    assert answer["borrowed_from_account"] is False
    different = [{**r, "twr": "0.02" if i % 2 else "-0.01", "risk_free_daily_return": "0.0001",
                  "rf_evidence_refs": ["rf"]} for i, r in enumerate(series["observations"])]
    _, account = evaluate_daily_risk(different, complete=True, start=cutoffs[0], end=cutoffs[-1])
    assert account["value"] is not None and account["value"] != answer["value"]
    assert evaluate_strategy_sharpe([], rates, scopes={("lx", "富途")}, currency="USD",
                                    start=cutoffs[0], end=cutoffs[-1])["value"] is None
    assert ratio(series, rates, scopes=(("lx", "富途"), ("sy", "富途")))["value"] is None
    series["physical_accounts"].append({"account": "sy", "broker": "futu"})
    assert ratio(series, rates, scopes=(("lx", "富途"), ("sy", "富途")))["value"] is None
    series["scope_evidence_refs"] = ["both-accounts-covered"]
    assert ratio(series, rates, scopes=(("lx", "富途"), ("sy", "富途")))["value"] == answer["value"]


@pytest.mark.parametrize(("change", "reason"), [
    (lambda s, r: s.update(series_source="account_twr"), "strategy_daily_series_source_invalid"),
    (lambda s, r: s.update(return_method="rolling_occupation_ratio"), "strategy_daily_series_source_invalid"),
    (lambda s, r: s.update(includes_unrealized=False), "strategy_daily_series_source_invalid"),
    (lambda s, r: s.update(boundary_flows_removed=False), "strategy_daily_series_source_invalid"),
    (lambda s, r: s.update(calendar_evidence_refs=[]), "strategy_daily_calendar_unproven"),
    (lambda s, r: s["observations"].pop(3), "strategy_daily_return_missing"),
    (lambda s, r: s["observations"][3].update(evidence_refs=[]), "strategy_daily_return_evidence_unproven"),
    (lambda s, r: s["observations"][3].update(daily_return="NaN"), "strategy_daily_return_invalid"),
    (lambda s, r: s["observations"].append({**s["observations"][3], "daily_return": "1"}), "strategy_daily_return_conflict"),
    (lambda s, r: r[3].update(currency="HKD"), "daily_risk_free_rate_missing"),
    (lambda s, r: r[3].update(start_at_ms=1), "daily_risk_free_rate_evidence_unproven"),
    (lambda s, r: r.append({**r[3], "daily_return": "0"}), "daily_risk_free_rate_conflict"),
])
def test_strategy_series_gaps_fail_per_metric(change, reason):
    cutoffs = [n * 86_400_000 for n in range(1, 63)]
    series, rates = daily_facts(cutoffs)
    change(series, rates)
    answer = ratio(series, rates)
    assert answer["value"] is None and reason in answer["missing_reasons"]
    if answer.get("missing_intervals"):
        assert answer["missing_intervals"][0]["end_at_ms"] == cutoffs[4] and answer["sample_n"] == 60


def test_zero_variance_short_series_and_identical_retransmissions():
    series, rates = daily_facts([n * 86_400_000 for n in range(1, 61)])
    assert ratio(series, rates)["missing_reasons"] == ["sharpe_requires_60_trading_days"]
    series, rates = daily_facts([n * 86_400_000 for n in range(1, 62)])
    for row in series["observations"]:
        row["daily_return"] = "0.01"
    series["observations"].append(dict(series["observations"][0]))
    rates.append(dict(rates[0]))
    result = ratio(series, rates)
    assert result["status"] == "not_applicable" and result["reason_code"] == "zero_excess_return_variance"
    assert result["value"] is None and result["sample_n"] == 60


def test_intraday_observations_cannot_satisfy_the_sixty_day_minimum():
    series, rates = daily_facts([n * 60_000 for n in range(1, 62)])
    result = ratio(series, rates)
    assert result["value"] is None and result["missing_reasons"] == ["strategy_daily_calendar_unproven"]


def test_a_second_cutoff_on_the_same_day_cannot_supply_a_missing_trading_day():
    day = 86_400_000
    cutoffs = [1_767_196_800_000 + (i + 2 * (i // 5)) * day for i in range(60)]
    series, rates = daily_facts(cutoffs)
    assert ratio(series, rates)["missing_reasons"] == ["sharpe_requires_60_trading_days"]
    cutoffs.insert(10, cutoffs[9] + 60_000)
    series, rates = daily_facts(cutoffs)
    answer = ratio(series, rates)
    assert answer["value"] is None and answer["missing_reasons"] == ["strategy_daily_calendar_unproven"]


def test_daily_calendar_uses_local_dates_across_dst_and_cannot_use_unknown_zone():
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    zone = "America/New_York"
    anchor = datetime(2026, 2, 1, 16, tzinfo=ZoneInfo(zone))
    points = [int((anchor + timedelta(days=n)).timestamp() * 1000) for n in range(61)]
    series, rates = daily_facts(points)
    series["calendar_timezone"] = zone
    assert ratio(series, rates)["sample_n"] == 60
    series["calendar_timezone"] = "Unknown/Calendar"
    assert ratio(series, rates)["value"] is None
