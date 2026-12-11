from copy import deepcopy
from datetime import datetime, timezone

import pytest

from domain.domain.close_advice import STRICT_CLOSE_POLICY_VERSION
from domain.domain.macro_event_risk import candidate_match_key, evaluate_macro_risk, normalize_strike_text


CALENDAR = {"schema_version": "macro_scheduled_calendar.v1", "coverage_start": "2026-12-01", "coverage_end": "2027-12-31",
    "events": [{"event_id": "fomc-2027-06-09", "event_code": "fomc_rate_decision", "title_cn": "FOMC", "has_sep": True,
        "scheduled_at_utc": "2027-06-09T18:00:00Z", "pre_t1_market_date": "2027-06-08", "hk_pre_market_date": "2027-06-08"},
        {"event_id": "cpi-2027-06-10", "event_code": "us_cpi", "title_cn": "CPI", "has_sep": False,
         "scheduled_at_utc": "2027-06-10T12:30:00Z", "pre_t1_market_date": "2027-06-09"}]}


def position(**changes):
    return {"lot_id": "lot1", "symbol": "US.AAPL", "status": "open", "side": "short", "option_type": "put",
        "expiration_ymd": "2027-06-11", "contracts": 1, "contracts_open": 1, "strike": 100,
        "multiplier": 100, "currency": "USD", **changes}


def option(positions=None, **changes):
    return {"context_status": "available", "open_positions_min": [position()] if positions is None else positions,
        "locked_shares_status": "available", "locked_shares_by_symbol": {}, **changes}


def run(**changes):
    args = dict(calendar=CALENDAR, now_utc=datetime(2027, 6, 9, 13, 40, tzinfo=timezone.utc),
        market="US", market_trading_date="2027-06-09", option_positions_context=option(),
        portfolio_context={"cash_by_currency": {"USD": 20000}},
        funds={"cash_total_reliable": True, "option_opening_reliable": True}, close_rows=[], candidates={})
    args.update(changes)
    return evaluate_macro_risk(**args)


@pytest.mark.parametrize("context", [None, {}, {"context_status": "unavailable"}, option([], ledger={"fail_closed": True})])
def test_ledger_guard_precedes_empty_and_coverage(context):
    result = run(option_positions_context=context)
    exposure = result["portfolio_exposure"]
    assert exposure["status"] == "unavailable"
    assert exposure["exposed_position_count"] is None
    assert exposure["assignment_coverage"]["status"] == "unavailable"
    assert exposure["short_call_coverage"]["status"] == "unavailable"
    assert not exposure["confirmed_empty"]


def test_market_scope_empty_and_settlement_conflict():
    assert run(option_positions_context=option([position(symbol="HK.00700")]))["portfolio_exposure"]["confirmed_empty"]
    pending = position(reserved_contracts_by_lot={"lot1": 1})
    result = run(option_positions_context=option([pending]))["portfolio_exposure"]
    assert result["excluded_settlement_pending_count"] == 1
    assert result["confirmed_empty"]
    pending["lifecycle_state"] = "conflict"
    result = run(option_positions_context=option([pending]))["portfolio_exposure"]
    assert result["status"] == "unavailable"
    assert result["unclassified_positions"][0]["reason"] == "lifecycle_conflict"


@pytest.mark.parametrize("expiration", [None, "bad-date", "2027-02-30"])
def test_invalid_expiration_is_audited(expiration):
    exposure = run(option_positions_context=option([position(expiration_ymd=expiration)]))["portfolio_exposure"]
    assert exposure["status"] == "unavailable"
    assert exposure["assignment_coverage"]["status"] == "unavailable"
    assert not exposure["confirmed_empty"]


@pytest.mark.parametrize("cash,funds,expected", [
    ({"USD": 10500}, {"option_opening_available_by_currency": {"USD": 500}}, "covered"),
    ({"HKD": 200000}, {}, "unavailable"),
    ({"HKD": 200000}, {"option_opening_available_cny": 70000, "cash_secured_total_cny": 70000}, "covered_via_fx"),
    ({"USD": 10100}, {"option_opening_available_cny": 1400, "cash_secured_total_cny": 70000}, "tight_or_deficit"),
    ({"HKD": 200000}, {"option_opening_available_cny": -100, "cash_secured_total_cny": 70000, "cash_total_cny": 1000000}, "tight_or_deficit"),
])
def test_same_currency_then_effective_fx(cash, funds, expected):
    result = run(portfolio_context={"cash_by_currency": cash},
        funds={"cash_total_reliable": True, "option_opening_reliable": True, **funds})
    coverage = result["portfolio_exposure"]["assignment_coverage"]
    assert coverage["status"] == expected
    assert coverage["near_expiry_put_notional_by_currency"] == {"USD": 10000}


def test_unreliable_funds_before_no_put_exposure():
    result = run(option_positions_context=option([position(option_type="call")]), funds={})
    assert result["portfolio_exposure"]["assignment_coverage"]["status"] == "unavailable"
    result = run(option_positions_context=option([position(option_type="call")]))
    assert result["portfolio_exposure"]["assignment_coverage"]["status"] == "not_applicable"


def priced(**changes):
    return {"position_lot_id": "lot1", "quote_status": "priced", "evaluation_status": "priced",
        "decision_evidence_status": "complete", "spot": 102.4, "capital_basis": 10000,
        "remaining_max_annualized_return": .04, "net_capture_ratio": .76,
        "recommendation_state": "hold", "policy_version": STRICT_CLOSE_POLICY_VERSION,
        "all_in_close_cost": None, **changes}


def test_residual_and_missing_cost():
    exposure = run(close_rows=[priced()])["portfolio_exposure"]["exposed_positions"][0]
    assert exposure["pressure"]
    assert exposure["strike_distance_rel"] == pytest.approx(.024)
    assert exposure["residual_value"]["status"] == "thin_residual_hint"
    assert exposure["residual_value"]["all_in_close_cost"] is None


@pytest.mark.parametrize("change", [{"assessment_mode": "historical"}, {"policy_version": "old"},
    {"quote_status": "coverage_missing"}, {"data_quality_flags": ["stale_quote"]},
    {"data_quality_flags": ["required_data_route_conflict"]}])
def test_residual_rejects_incomplete_or_obsolete(change):
    row = run(close_rows=[priced(**change)])["portfolio_exposure"]["exposed_positions"][0]
    assert row["residual_value"]["status"] == "unavailable"


@pytest.mark.parametrize("row", [
    {"quote_status": "not_evaluable", "decision_basis": "close_advice_disabled", "data_quality_flags": ["close_advice_disabled"]},
    {"quote_status": "not_evaluable", "decision_basis": "position_advice_plugin_unavailable", "data_quality_flags": ["position_advice_plugin_unavailable"]},
    {"quote_status": "not_required", "position_lifecycle_state": "expiry_day", "decision_basis": "expiry_day_lifecycle", "data_quality_flags": ["expiry_day_lifecycle"]},
])
def test_sealed_spot_states_do_not_admit_residual(row):
    result = run(close_rows=[{"position_lot_id": "lot1", "spot": 99, **row}])
    exposure = result["portfolio_exposure"]["exposed_positions"][0]
    assert exposure["spot"] == 99
    assert exposure["strike_proximity"] == "itm"
    assert exposure["residual_value"]["status"] == "unavailable"


def test_spot_failure_retains_notional():
    result = run(close_rows=[priced(quote_status="quote_unusable")])["portfolio_exposure"]
    assert result["exposed_positions"][0]["spot"] is None
    assert result["assignment_coverage"]["near_expiry_put_notional_by_currency"] == {"USD": 10000}


@pytest.mark.parametrize("value", [130, 130.0, "130.00", "1.30E2"])
def test_canonical_candidate_key(value):
    assert normalize_strike_text(value) == "130"
    assert candidate_match_key({"symbol": "AAPL", "strike": value, "expiration": "2027-06-11"}) == candidate_match_key({"symbol": "US.AAPL", "strike": 130, "expiration": "2027-06-11"})


def test_candidate_crossing_and_cash_tight_audit():
    result = run(candidates={"sell_put": [
        {"symbol": "AAPL", "expiration": "2027-06-11", "strike": "130.00"},
        {"symbol": "AAPL", "expiration": "2027-07-09", "strike": 130},
        {"symbol": "AAPL", "expiration": "bad", "strike": 130},
        {"symbol": "HK.00700", "expiration": "2027-06-11", "strike": 130},
    ]}, portfolio_context={"cash_by_currency": {}}, funds={"cash_total_reliable": True,
        "option_opening_reliable": True, "option_opening_available_cny": 0, "cash_secured_total_cny": 70000})
    guidance = result["candidate_guidance"]["sell_put"]
    assert len(guidance) == 3
    assert guidance[0]["short_expiry_crossing"] and guidance[0]["days_after_event"] == 2
    assert not guidance[1]["short_expiry_crossing"]
    assert guidance[2]["expiration_status"] == "unavailable" and not guidance[2]["short_expiry_crossing"]
    assert all(item["cash_tight"] for item in guidance)


def test_windows_and_no_0830_post_release():
    events = run()["active_events"]
    assert [(e["event_code"], e["stage"]) for e in events] == [("fomc_rate_decision", "pre_day"), ("us_cpi", "pre_t1")]
    assert not run(market_trading_date="2027-06-10", now_utc=datetime(2027,6,10,13,40,tzinfo=timezone.utc))["active_events"]
    assert not run(market="HK", market_trading_date="2027-06-08")["active_events"]
    result = run(market="HK", market_trading_date="2027-06-08", config={"include_hk_fomc_pre_notice": True})
    assert [e["stage"] for e in result["active_events"]] == ["pre_hk_session"]


@pytest.mark.parametrize("day,reason", [("2026-11-30", "macro_calendar_not_yet_effective"), ("2028-01-01", "macro_calendar_expired")])
def test_bilateral_calendar_coverage(day, reason):
    result = run(market_trading_date=day)
    assert result["status"] == "unavailable" and result["reason_code"] == reason
    assert not result["active_events"]


def stock_portfolio(**changes):
    return {"cash_by_currency": {}, "capacity_authority": {"status": "available", "market": "US"},
        "position_snapshot_input": {"schema_version": "position_snapshot.v2", "completeness": "complete", "quality": {"status": "ready"}, "errors": [], "scope": {"markets": ["US"], "filtered": False}},
        "stocks_by_symbol": {"US.AAPL": {"capacity_authority_status": "available", "eligible_underlying_shares": 100}}, **changes}


@pytest.mark.parametrize("version", ["position_snapshot.v1", "position_snapshot.v2"])
def test_stock_coverage_snapshot_versions(version):
    portfolio = stock_portfolio()
    portfolio["position_snapshot_input"]["schema_version"] = version
    context = option([position(option_type="call")], locked_shares_by_symbol={"US.AAPL": 100})
    assert run(option_positions_context=context, portfolio_context=portfolio)["portfolio_exposure"]["short_call_coverage"]["status"] == "covered"
    portfolio["stocks_by_symbol"] = {}
    assert run(option_positions_context=context, portfolio_context=portfolio)["portfolio_exposure"]["short_call_coverage"]["status"] == "oversubscribed"
    portfolio["position_snapshot_input"]["scope"]["filtered"] = True
    assert run(option_positions_context=context, portfolio_context=portfolio)["portfolio_exposure"]["short_call_coverage"]["status"] == "unavailable"


def test_no_mutation_or_variable_audit_timestamp():
    original = deepcopy(CALENDAR)
    first = run()
    second = run(now_utc=datetime(2027,6,9,14,40,tzinfo=timezone.utc))
    assert first == second
    assert CALENDAR == original
    assert "as_of_utc" not in first


def test_negative_whole_account_opening_blocks_same_currency_coverage():
    result = run(funds={"cash_total_reliable": True, "option_opening_reliable": True,
        "option_opening_available_by_currency": {"USD": -100},
        "option_opening_available_cny": -700, "cash_secured_total_cny": 140000})
    assert result["portfolio_exposure"]["assignment_coverage"]["status"] == "tight_or_deficit"


def test_calendar_unavailable_and_pipe_flags():
    result = run(calendar={})
    assert result["reason_code"] == "macro_calendar_unavailable"
    assert result["portfolio_exposure"]["confirmed_empty"] is False
    row = {"position_lot_id": "lot1", "spot": 100, "quote_status": "not_evaluable",
           "decision_basis": "close_advice_disabled", "data_quality_flags": "close_advice_disabled|missing_quote"}
    result = run(close_rows=[row])["portfolio_exposure"]["exposed_positions"][0]
    assert result["spot"] is None


@pytest.mark.parametrize("event_date,scheduled,utc_hour", [("2027-01-27", "2027-01-27T19:00:00Z", 14), ("2027-03-17", "2027-03-17T18:00:00Z", 13)])
def test_fomc_real_0940_est_edt_windows(event_date, scheduled, utc_hour):
    calendar = {"schema_version": "macro_scheduled_calendar.v1", "coverage_start": "2026-12-01", "coverage_end": "2027-12-31", "events": [{"event_id": "fomc", "event_code": "fomc_rate_decision", "scheduled_at_utc": scheduled, "pre_t1_market_date": "unused"}]}
    now = datetime.fromisoformat(event_date).replace(hour=utc_hour, minute=40, tzinfo=timezone.utc)
    assert run(calendar=calendar, market_trading_date=event_date, now_utc=now)["active_events"][0]["stage"] == "pre_day"
    after = datetime.fromisoformat(scheduled.replace("Z", "+00:00"))
    assert not run(calendar=calendar, market_trading_date=event_date, now_utc=after)["active_events"]


def test_cash_buffer_accounts_for_longer_dated_obligations():
    result = run(option_positions_context=option([
        position(strike=200, contracts_open=1),
        position(lot_id="later", expiration_ymd="2027-08-20", strike=45),
    ]), portfolio_context={"cash_by_currency": {"USD": 25000}}, funds={
        "cash_total_reliable": True, "option_opening_reliable": True,
        "option_opening_available_by_currency": {"USD": 500},
        "option_opening_available_cny": 3600, "cash_secured_total_cny": 176400,
    })
    coverage = result["portfolio_exposure"]["assignment_coverage"]
    assert coverage["status"] == "tight_or_deficit"
    assert coverage["near_expiry_put_notional_by_currency"] == {"USD": 20000}
    assert coverage["effective_ratio_cny"] == pytest.approx(25000 / 24500)


@pytest.mark.parametrize("authoritative", [False, True])
@pytest.mark.parametrize("pending", [False, True])
def test_whole_account_collateral_includes_other_markets_and_pending(authoritative, pending):
    other = (position(lot_id="us-pending", reserved_contracts_by_lot={"us-pending": 1})
             if pending else position(lot_id="hk", symbol="0700.HK", currency="HKD", strike=400))
    context = option([position(), other])
    secured = {"USD": 20000} if pending else {"USD": 10000, "HKD": 40000}
    if authoritative:
        context["cash_secured_total_by_ccy"] = secured
    result = run(option_positions_context=context,
        portfolio_context={"cash_by_currency": {"USD": 20500 if pending else 10500, "HKD": 0}},
        funds={"cash_total_reliable": True, "option_opening_reliable": True,
            "option_opening_available_by_currency": {"USD": 500} if pending else {"USD": 500, "HKD": -40000},
            "cash_secured_total_cny": 144000 if pending else 109200,
            "option_opening_available_cny": 3600 if pending else -33600},
        candidates={"sell_put": [{"symbol": "NVDA", "strike": 130, "expiration": "2027-06-11"}]})
    coverage = result["portfolio_exposure"]["assignment_coverage"]
    assert coverage["status"] == "tight_or_deficit"
    assert coverage["near_expiry_put_notional_by_currency"] == {"USD": 10000}
    assert result["candidate_guidance"]["sell_put"][0]["cash_tight"] is True
    assert result["portfolio_exposure"]["excluded_settlement_pending_count"] == int(pending)


def test_authoritative_collateral_is_not_rebuilt_from_position_subset():
    result = run(option_positions_context=option(cash_secured_total_by_ccy={"USD": 20000}),
        funds={"cash_total_reliable": True, "option_opening_reliable": True,
            "option_opening_available_by_currency": {"USD": 400},
            "cash_secured_total_cny": 144000, "option_opening_available_cny": 2880})
    assert result["portfolio_exposure"]["assignment_coverage"]["status"] == "tight_or_deficit"
    empty = run(option_positions_context=option(cash_secured_total_by_ccy={}))
    assert empty["portfolio_exposure"]["assignment_coverage"]["status"] == "not_applicable"


@pytest.mark.parametrize("opening_by_ccy,opening_cny", [
    ({}, 3600), ({"USD": 10000, "HKD": -40000}, 3600),
    ({"USD": 10000, "HKD": None}, 3600), ({"USD": 10000}, -100),
])
def test_direct_coverage_requires_explicit_nonnegative_account_opening(opening_by_ccy, opening_cny):
    result = run(funds={"cash_total_reliable": True, "option_opening_reliable": True,
        "option_opening_available_by_currency": opening_by_ccy,
        "cash_secured_total_cny": 144000, "option_opening_available_cny": opening_cny})
    assert result["portfolio_exposure"]["assignment_coverage"]["status"] == "tight_or_deficit"


def test_far_month_only_still_warns_new_csp_when_account_cash_tight():
    result = run(option_positions_context=option([position(strike=245, expiration_ymd="2027-07-16")],
        cash_secured_total_by_ccy={"USD": 24500}), portfolio_context={"cash_by_currency": {"USD": 25000}},
        funds={"cash_total_reliable": True, "option_opening_reliable": True,
            "option_opening_available_by_currency": {"USD": 500},
            "cash_secured_total_cny": 176400, "option_opening_available_cny": 3600},
        candidates={"sell_put": [{"symbol": "NVDA", "strike": 130, "expiration": "2027-07-16"}]})
    coverage = result["portfolio_exposure"]["assignment_coverage"]
    assert coverage["status"] == "tight_or_deficit"
    assert coverage["near_expiry_put_notional_by_currency"] == {}
    assert result["candidate_guidance"]["sell_put"][0]["cash_tight"] is True
