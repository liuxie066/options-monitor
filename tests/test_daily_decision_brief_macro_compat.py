"""Macro facts remain advisory across all Daily Brief projections and receipts."""
from __future__ import annotations

from copy import deepcopy

import pytest

from domain.domain.daily_decision_brief import daily_brief_digest, daily_brief_roll_notification_identities
from src.application import daily_decision_brief_renderer as renderer
from test_daily_brief_roll_grouping import _roll_row


EVENT = {
    "event_id": "fomc-2026-12-09", "event_code": "fomc_rate_decision", "title_cn": "FOMC",
    "stage": "pre_day", "event_market_date": "2026-12-09", "pre_t1_market_date": "2026-12-08",
    "scheduled_at_utc": "2026-12-09T19:00:00Z", "has_sep": True,
}
CONTEXT = {"query_time_utc": "2026-12-09T14:40:00Z", "scheduled_target_market": "09:40",
           "market_timezone": "America/New_York", "user_timezone": "Asia/Shanghai"}
IDENTITY = "candidate:v1:lx:US:NVDA:sell_put"


def macro_brief() -> dict:
    candidate = {"symbol": "NVDA", "contract_symbol": "US.NVDA261211P130000", "expiration": "2026-12-11",
                 "strike": 130, "option_type": "put", "rank": 1, "priority": "P1",
                 "metrics": {"mid": 1.2, "dte": 2, "delta": -0.22, "net_income": 115,
                             "annualized_net_return_on_cash_basis": 1.68}}
    guidance = {**candidate, "days_after_event": 2, "short_expiry_crossing": True,
                "cash_tight": True, "event_id": EVENT["event_id"], "expiration_status": "available"}
    exposure = {"status": "ready", "confirmed_empty": False, "exposed_positions": [],
                "assignment_coverage": {"status": "tight_or_deficit", "effective_ratio_cny": 1.02,
                                        "near_expiry_put_notional_by_currency": {"USD": 20000},
                                        "near_expiry_put_notional_cny": 144000},
                "short_call_coverage": {"status": "not_applicable"}}
    return {"schema_version": "daily_decision_brief.v1", "account": "lx", "market": "US",
            "market_trading_date": "2026-12-09", "generated_at_utc": "2026-12-09T14:40:00Z",
            "data_as_of_utc": "2026-12-09T14:40:00Z", "status": "ready", "actionability": "live_actionable",
            "revision": 1, "positions": [], "actions": [], "data_gaps": [], "candidates": {"sell_put": [candidate]},
            "candidate_index": [{"identity": IDENTITY, "strategy_family": "sell_put", "representative": candidate}],
            "funds": {"cash_total_cny": 180000, "option_opening_available_cny": 3600,
                      "cash_total_reliable": True, "option_opening_reliable": True},
            "macro_risk_context": {"schema_version": "macro_risk_context.v1", "status": "ready",
                                   "active_events": [deepcopy(EVENT)], "portfolio_exposure": exposure,
                                   "candidate_guidance": {"sell_put": [guidance]}}}


def exposed(lot: str, **overrides) -> dict:
    return {"lot_id": lot, "symbol": "AAPL", "option_type": "put", "strike": "100", "expiration": "2026-12-11",
            "dte": 2, "days_after_event": 2, "event_id": EVENT["event_id"], "pressure": True,
            "strike_distance_rel": 0.024, "residual_value": {"status": "thin_residual_hint", "net_capture_ratio": 0.76,
                                                            "all_in_close_cost": None}, **overrides}


def close_row(lot: str) -> dict:
    return {"position_lot_id": lot, "symbol": "MSFT", "option_type": "call", "expiration": "2026-12-11",
            "strike": 420, "strategy_family": "covered_call", "recommendation_state": "close",
            "evaluation_status": "evaluable", "quote_status": "priced", "notification_eligible": True,
            "metrics": {"ask": 0.35, "estimated_pnl_if_close_net": 85, "capital_basis": 42000,
                        "net_capture_ratio": 0.85, "remaining_max_annualized_return": 0.042}}


@pytest.mark.parametrize("render", [renderer.render_fixed_report_card_markdown, renderer.render_fixed_report_text,
                                    renderer.render_fixed_report, renderer.render_query_brief])
def test_four_native_slots_and_cny_money(render):
    brief = macro_brief()
    brief["positions"] = [close_row("close")]
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [exposed("close"), exposed("hold")]
    original = deepcopy(brief)
    text = render(brief, context=CONTEXT)
    assert "宏观｜今夜 03:00 FOMC（含点阵图）" in text
    assert "⚠️ 跨今夜 FOMC（+2天）且现金偏紧，慎开短腿" in text
    assert "（跨今夜 FOMC +2天）" in text
    assert "AAPL PUT 100" in text and "已兑现 76%" in text
    assert text.count("跨 FOMC，可评估落袋") == 1
    assert "现金总额（折CNY）｜¥180,000.00" in text
    assert "可用于期权开仓（折CNY）｜¥3,600.00" in text
    assert "宏观接货（折CNY）｜7日内到期 Put 接货 ¥144,000.00，有效覆盖 1.02x（偏紧）" in text
    assert "扫描｜扫描正常。" not in text
    assert "指标｜⚠️" not in text and "$None" not in text
    assert "宏观事件前体检" not in text
    assert brief == original


@pytest.mark.parametrize("lots", [1, 2])
@pytest.mark.parametrize("render", [renderer.render_fixed_report_card_markdown, renderer.render_fixed_report_text,
                                    renderer.render_query_brief])
def test_single_and_multi_lot_close_tags(render, lots):
    brief = macro_brief()
    brief["positions"] = [close_row(str(i)) for i in range(lots)]
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [exposed(str(i)) for i in range(lots)]
    text = render(brief, context=CONTEXT)
    assert text.count("（跨今夜 FOMC +2天）") == 1
    assert "持仓提醒（非交易建议）" not in text


@pytest.mark.parametrize("kind", ["fixed_report", "candidate_alert"])
@pytest.mark.parametrize("markdown", [False, True])
def test_roll_annotations_preserve_exact_receipts(kind, markdown):
    brief = macro_brief()
    row = _roll_row("roll", expiration="2026-12-11", expires="2026-12-09T18:00:00Z")
    brief["positions"] = [row]
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [exposed("roll")]
    ids = daily_brief_roll_notification_identities(brief)
    assert ids
    if kind == "candidate_alert":
        render = renderer.render_candidate_alert_card_markdown if markdown else renderer.render_candidate_alert_text
        text = render(brief, ids, context=CONTEXT)
    else:
        render = renderer.render_fixed_report_card_markdown if markdown else renderer.render_fixed_report_text
        text = render(brief, context=CONTEXT)
    assert ("宏观｜跨今夜 FOMC（+2天）" in text) == (kind == "fixed_report")
    assert renderer.select_rendered_position_roll_identities(
        brief, delivery_kind=kind, candidate_identities=ids, rendered_message=text,
    ) == ids


@pytest.mark.parametrize("render", [renderer.render_candidate_alert, renderer.render_candidate_alert_card_markdown,
                                    renderer.render_candidate_alert_text])
def test_candidate_alert_only_inline_short_leg_note(render):
    brief = macro_brief()
    brief["macro_risk_context"]["candidate_guidance"]["sell_put"][0]["cash_tight"] = False
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [exposed("hold")]
    text = render(brief, [IDENTITY], context=CONTEXT)
    assert "⚠️ 跨今夜 FOMC 到期（+2天），慎开短腿" in text
    assert "指标｜⚠️" not in text and "宏观｜" not in text
    assert "持仓提醒（非交易建议）" not in text and "## 持仓" not in text and "【持仓】" not in text
    assert "宏观接货" not in text


@pytest.mark.parametrize("strike", [130, 130.0, "130.00", "1.30E2"])
@pytest.mark.parametrize("contract", ["US.NVDA261211P130000", ""])
def test_candidate_key_canonical_symbol_and_decimal_normalization(strike, contract):
    brief = macro_brief()
    guidance = brief["macro_risk_context"]["candidate_guidance"]["sell_put"][0]
    guidance.update(symbol="US.NVDA", strike=strike, contract_symbol=contract)
    text = renderer.render_query_brief(brief, context=CONTEXT)
    assert "⚠️ 跨今夜 FOMC" in text


@pytest.mark.parametrize("render", [renderer.render_candidate_alert, renderer.render_candidate_alert_text])
def test_long_leg_alert_is_identical_to_legacy(render):
    brief = macro_brief()
    brief["macro_risk_context"]["candidate_guidance"]["sell_put"][0].update(
        short_expiry_crossing=False, cash_tight=False, days_after_event=30)
    legacy = deepcopy(brief)
    legacy.pop("macro_risk_context")
    assert render(brief, [IDENTITY], context=CONTEXT) == render(legacy, [IDENTITY], context=CONTEXT)


def test_funds_fx_unavailable_uses_sorted_original_currencies():
    brief = macro_brief()
    coverage = brief["macro_risk_context"]["portfolio_exposure"]["assignment_coverage"]
    coverage.update(near_expiry_put_notional_cny=None,
                    near_expiry_put_notional_by_currency={"USD": 20000, "HKD": 1000})
    text = renderer.render_fixed_report_text(brief, context=CONTEXT)
    assert "宏观接货｜7日内到期 Put 接货 HK$1,000.00 + $20,000.00，有效覆盖 1.02x（偏紧）" in text


@pytest.mark.parametrize("coverage", ["covered", "covered_via_fx", "not_applicable"])
def test_covered_funds_add_no_lines(coverage):
    brief = macro_brief()
    brief["macro_risk_context"]["portfolio_exposure"]["assignment_coverage"]["status"] = coverage
    assert renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")["macro_funds_notes"] == []


@pytest.mark.parametrize("notice", ["宏观正股｜Short Call 正股覆盖超额，请核查持仓", "宏观接货｜现金偏紧"])
def test_macro_funds_never_change_core_funds_tier(notice):
    view = renderer.build_daily_brief_user_view(macro_brief(), delivery_kind="fixed_report")
    view["macro_funds_notes"] = [notice]
    blocks = renderer._render_user_view_blocks(view, projection="fixed_report", fit=False)
    funds = next(block for block in blocks if block.startswith("## 资金"))
    assert notice in funds and funds.tier == "aux" and funds.removable
    view["funds"] = ["核心资金不可用"]
    funds = next(block for block in renderer._render_user_view_blocks(view, projection="fixed_report", fit=False)
                 if block.startswith("## 资金"))
    assert funds.tier == "gap" and not funds.removable


@pytest.mark.parametrize("markdown", [False, True])
def test_macro_only_fact_review_is_atomic_under_budget(markdown):
    brief = macro_brief()
    brief["candidates"] = {}
    brief["candidate_index"] = []
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [exposed("hold")]
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    blocks = renderer._render_user_view_blocks(view, projection="fixed_report", markdown=markdown, fit=False)
    atomic = [block for block in blocks if "持仓提醒（非交易建议）" in block]
    assert len(atomic) == 1
    assert "AAPL PUT 100" in atomic[0] and atomic[0].tier == "aux" and atomic[0].removable
    kept, removed, hard = renderer._fit_blocks(blocks, 100000,
        fits=lambda current: all("AAPL PUT 100" not in block for block in current))
    assert not hard and atomic[0] in removed
    text = "\n".join(kept)
    assert "持仓提醒（非交易建议）" not in text and "AAPL PUT 100" not in text
    selected = renderer.select_daily_brief_notification(brief, delivery_kind="fixed_report", context=CONTEXT)
    assert len(renderer._render_user_view_blocks(view, projection="fixed_report", fit=False)) == len(
        renderer._render_user_view_blocks(view, projection="fixed_report", markdown=False, fit=False))
    assert all(block.plain_text for block in selected["markdown_blocks"])


def test_missing_residual_and_spot_are_omitted_and_reviews_limited():
    brief = macro_brief()
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [
        exposed(str(i), strike_distance_rel=None, residual_value={"status": "unavailable"}) for i in range(7)]
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert len(view["macro_fact_reviews"]) == 6
    text = renderer.render_fixed_report_text(brief, context=CONTEXT)
    assert "已兑现" not in text and "距行权价" not in text
    assert text.count("AAPL PUT 100") == 5 and "另有 2 笔" in text


@pytest.mark.parametrize("blocked", [False, True])
def test_confirmed_empty_is_silent_but_unavailable_ledger_is_not(blocked):
    brief = macro_brief()
    brief["positions"] = []
    brief["candidates"] = {}
    brief["macro_risk_context"]["portfolio_exposure"]["confirmed_empty"] = True
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert not view["macro_headline"] and not view["macro_fact_reviews"] and not view["macro_funds_notes"]
    brief["macro_risk_context"]["portfolio_exposure"].update(confirmed_empty=False, status="unavailable",
        assignment_coverage={"status": "unavailable"})
    if blocked:
        brief["actionability"] = "blocked"
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert bool(view["macro_headline"]) is not blocked
    assert bool(view["macro_funds_notes"]) is not blocked


@pytest.mark.parametrize("render", [renderer.render_fixed_failure, renderer.render_fixed_report_card_markdown,
                                    renderer.render_fixed_report_text, renderer.render_query_brief])
def test_blocked_has_zero_macro_output(render):
    brief = macro_brief()
    brief["actionability"] = "blocked"
    text = render(brief, context=CONTEXT)
    assert "宏观" not in text and "跨今夜" not in text
    assert brief["macro_risk_context"]["active_events"]


def test_calendar_unavailable_is_self_contained_and_pure_normal_scan_hidden():
    brief = macro_brief()
    brief["macro_risk_context"].update(status="unavailable", reason_code="macro_calendar_expired", active_events=[])
    text = renderer.render_fixed_report_text(brief, context=CONTEXT)
    assert "宏观｜日历待更新" in text
    assert "扫描｜扫描正常。" not in text
    assert brief["status"] == "ready" and brief["data_gaps"] == []
    unchanged = renderer.render_fixed_report_text(brief, context=CONTEXT,
        diff={"from_revision": 1, "changes": [], "material": False})
    assert "扫描｜扫描正常；与上轮相比无业务变化。" in unchanged
    brief["candidates"] = {}
    text = renderer.render_fixed_report_text(brief, context=CONTEXT)
    assert "扫描正常；本轮无符合条件的候选、平仓或移仓动作。" in text


def test_history_without_macro_key_retains_digest_and_projection():
    brief = macro_brief()
    brief.pop("macro_risk_context")
    brief["candidate_index"] = []
    digest = daily_brief_digest(brief)
    before = deepcopy(brief)
    for kind in ("fixed_report", "query", "candidate_alert"):
        view = renderer.build_daily_brief_user_view(brief, delivery_kind=kind)
        assert view["macro_headline"] == "" and view["macro_funds_notes"] == [] and view["macro_fact_reviews"] == []
    assert brief == before and daily_brief_digest(brief) == digest


@pytest.mark.parametrize("market,date,event_date,expected", [
    ("US", "2027-04-01", "2027-04-02", "明晚"),
    ("US", "2027-04-01", "2027-04-05", "04-05"),
    ("HK", "2027-06-08", "2027-06-09", "明晚"),
])
def test_relative_event_labels_use_calendar_distance_across_holidays(market, date, event_date, expected):
    brief = macro_brief()
    brief.update(market=market, market_trading_date=date)
    event = brief["macro_risk_context"]["active_events"][0]
    event.update(stage="pre_t1" if market == "US" else "pre_hk_session", event_market_date=event_date)
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["macro_headline"].startswith(f"宏观｜{expected} ")
    if market == "US":
        assert f"跨{expected} FOMC" in view["candidates"][0]["macro_notes"][0]


@pytest.mark.parametrize("put_status,call_status", [
    ("tight_or_deficit", "oversubscribed"),
    ("tight_or_deficit", "unavailable"),
    ("unavailable", "oversubscribed"),
    ("unavailable", "unavailable"),
])
def test_independent_put_and_call_funds_notes_coexist(put_status, call_status):
    brief = macro_brief()
    exposure = brief["macro_risk_context"]["portfolio_exposure"]
    exposure["assignment_coverage"]["status"] = put_status
    exposure["short_call_coverage"] = {"status": call_status, "symbols": ["NVDA"]}
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert len(view["macro_funds_notes"]) == 2
    put, call = view["macro_funds_notes"]
    assert put.startswith("宏观接货") and call.startswith("宏观正股")
    assert ("有效覆盖 1.02x" in put) == (put_status == "tight_or_deficit")
    assert ("正股覆盖超额（NVDA）" in call) == (call_status == "oversubscribed")
    for markdown in (True, False):
        blocks = renderer._render_user_view_blocks(view, projection="fixed_report", markdown=markdown, fit=False)
        funds = next(block for block in blocks if "资金】" in block or block.startswith("## 资金"))
        assert put in funds and call in funds and funds.tier == "aux"


def test_pure_call_unavailable_names_stock_coverage():
    brief = macro_brief()
    exposure = brief["macro_risk_context"]["portfolio_exposure"]
    exposure["assignment_coverage"] = {"status": "not_applicable"}
    exposure["short_call_coverage"] = {"status": "unavailable"}
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["macro_funds_notes"] == ["宏观正股｜Short Call 正股覆盖暂无法核验，请查账户明细"]


@pytest.mark.parametrize("overrides", [
    {"effective_ratio_cny": None},
    {"effective_ratio_cny": "nan"},
    {"near_expiry_put_notional_cny": None, "near_expiry_put_notional_by_currency": None},
    {"near_expiry_put_notional_cny": None, "near_expiry_put_notional_by_currency": {"USD": None}},
])
def test_incomplete_tight_put_facts_get_explicit_unverifiable_note(overrides):
    brief = macro_brief()
    coverage = brief["macro_risk_context"]["portfolio_exposure"]["assignment_coverage"]
    coverage.update(overrides)
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["macro_funds_notes"] == ["宏观接货｜接货覆盖暂无法核验，请查账户明细"]


@pytest.mark.parametrize("amounts", [{}, {"USD": 0}, {"USD": 0, "HKD": 0}])
def test_account_cash_tight_without_near_put_has_no_zero_notional_line(amounts):
    brief = macro_brief()
    coverage = brief["macro_risk_context"]["portfolio_exposure"]["assignment_coverage"]
    coverage.update(near_expiry_put_notional_by_currency=amounts, near_expiry_put_notional_cny=0)
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["macro_funds_notes"] == []


def test_real_domain_far_37dte_cash_tight_warns_candidate_without_zero_funds_line():
    from datetime import datetime, timezone
    from domain.domain.macro_event_risk import evaluate_macro_risk

    brief = macro_brief()
    candidate = brief["candidates"]["sell_put"][0]
    candidate.update(expiration="2027-01-15", strike=100)
    funds = {"cash_total_reliable": True, "option_opening_reliable": True,
             "option_opening_available_by_currency": {"USD": -100},
             "option_opening_available_cny": -720, "cash_secured_total_cny": 72000}
    context = evaluate_macro_risk(
        calendar={"schema_version": "macro_scheduled_calendar.v1", "coverage_start": "2026-12-01",
                  "coverage_end": "2027-12-31", "events": [deepcopy(EVENT)]},
        now_utc=datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc), market="US",
        market_trading_date="2026-12-09",
        option_positions_context={"context_status": "available", "locked_shares_status": "available",
            "locked_shares_by_symbol": {}, "cash_secured_total_by_ccy": {"USD": 10000},
            "open_positions_min": [{"lot_id": "far-put", "symbol": "NVDA", "status": "open",
                "side": "short", "option_type": "put", "expiration_ymd": "2027-01-15",
                "contracts_open": 1, "strike": 100, "multiplier": 100, "currency": "USD"}]},
        portfolio_context={"cash_by_currency": {"USD": 9900}}, funds=funds, close_rows=[],
        candidates=brief["candidates"])
    brief["macro_risk_context"] = context
    guidance = context["candidate_guidance"]["sell_put"][0]
    assert guidance["days_after_event"] == 37
    assert guidance["cash_tight"] and not guidance["short_expiry_crossing"]
    assert context["portfolio_exposure"]["assignment_coverage"]["status"] == "tight_or_deficit"
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["candidates"][0]["macro_notes"] == ["⚠️ 宏观窗口现金偏紧，控仓位"]
    assert view["macro_funds_notes"] == []
    text = renderer.render_fixed_report_text(brief, context=CONTEXT)
    assert "现金偏紧，控仓位" in text and "Put 接货" not in text


@pytest.mark.parametrize("missing", [None, "", "   "])
def test_missing_lot_never_matches_action_or_creates_macro_review(missing):
    brief = macro_brief()
    row = close_row("unused")
    row["position_lot_id"] = missing
    brief["positions"] = [row]
    brief["macro_risk_context"]["portfolio_exposure"]["exposed_positions"] = [
        exposed(missing), exposed("valid-hold")]
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["positions"][0]["macro_tag"] == ""
    assert [review["lot_id"] for review in view["macro_fact_reviews"]] == ["valid-hold"]


def test_contradictory_cny_total_cannot_invent_near_expiry_put_exposure():
    brief = macro_brief()
    coverage = brief["macro_risk_context"]["portfolio_exposure"]["assignment_coverage"]
    coverage.update(near_expiry_put_notional_by_currency={}, near_expiry_put_notional_cny=144000)
    view = renderer.build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert view["macro_funds_notes"] == []
    assert "7日内到期 Put 接货" not in renderer.render_fixed_report_text(brief, context=CONTEXT)
