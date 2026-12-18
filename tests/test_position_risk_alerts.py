from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from domain.domain.daily_decision_brief import (
    daily_brief_position_risk_alert_identities,
    daily_brief_position_risk_alert_identity,
    decide_daily_brief_notification,
)
from domain.domain.position_risk_alerts import (
    ALERT_CC_EX_DIVIDEND,
    ALERT_COMBO_LEG_GUARD,
    ALERT_DEEP_ITM_PARITY,
    ALERT_PIN_RISK,
    ALERT_SAME_DAY_EXPIRY,
    SEVERITY_NONE,
    SEVERITY_RED,
    SEVERITY_WARN,
    evaluate_position_risk_alerts,
    select_position_risk_alert_rows,
    serialize_position_risk_alerts,
)
from src.application.close_advice_required_data import (
    build_close_advice_required_data_plan,
    load_close_advice_required_data_plan,
    publish_close_advice_required_data_plan,
)
from src.application.corporate_actions import EX_DIVIDEND_COVERAGE, fetch_upcoming_ex_dividends
from src.application.daily_decision_brief_renderer import select_daily_brief_notification
from src.application.daily_decision_brief_renderer import render_fixed_report
from src.application.daily_decision_brief_repository import (
    _candidate_identity_set,
    _validated_candidate_identity,
)


def _risk_brief(rows: list[dict]) -> dict:
    return {
        "schema_version": "daily_decision_brief.v2", "account": "lx", "market": "HK",
        "market_trading_date": "2026-12-04", "generated_at_utc": "2026-12-04T05:03:00Z",
        "status": "ready", "actionability": "live_actionable", "data_gaps": [],
        "candidate_index": [], "candidates": {}, "wheel_batches": [], "actions": [],
        "positions": rows, "funds": {}, "source_artifacts": [],
    }


def _risk_row(lot: str, **changes) -> dict:
    return {
        "position_lot_id": lot, "symbol": "0700.HK", "option_type": "put",
        "strike": 410.0, "expiration": "2027-01-28", "currency": "HKD",
        "risk_alerts": [{"alert_code": "test_risk", "severity": "red",
                         "title": "测试风险", "message": "核验交割准备。"}],
        **changes,
    }


@pytest.mark.parametrize("delivery_kind", ["fixed_report", "candidate_alert"])
def test_risk_alerts_merge_lots_and_keep_every_delivery_identity(delivery_kind) -> None:
    brief = _risk_brief([_risk_row("a"), _risk_row("b", strike="410.00"), _risk_row("c")])
    original = deepcopy(brief)
    ids = sorted(daily_brief_position_risk_alert_identities(brief))
    rendered = select_daily_brief_notification(brief, delivery_kind=delivery_kind, candidate_identities=ids)
    for text in [rendered["text"], "\n".join(rendered["markdown_blocks"])]:
        assert text.count("0700.HK") == 1
        assert text.count("PUT 410｜2027-01-28 到期") == 1
        assert text.count("测试风险") == 1
        assert text.count("核验交割准备。") == 1
        assert "手" not in text
    assert rendered["display_evidence"] == [{"identity": ident, "state": "expanded"} for ident in ids]
    assert brief == original
    if delivery_kind == "fixed_report":
        assert render_fixed_report(brief).count("测试风险") == 1


def test_risk_alerts_group_symbols_keep_contracts_risks_and_conflicting_messages() -> None:
    warn = {"alert_code": "warn", "severity": "warn", "title": "黄色风险", "message": "黄色说明。"}
    rows = [
        _risk_row("a", risk_alerts=[warn]),
        _risk_row("b", symbol="9992.HK", risk_alerts=[warn]),
        _risk_row("c"), _risk_row("d", expiration="2027-02-25"),
        _risk_row("e", option_type="call"), _risk_row("f", strike=420),
        _risk_row("g", risk_alerts=[{**warn, "message": "另一笔的不同说明。"}]),
    ]
    rendered = select_daily_brief_notification(_risk_brief(rows), delivery_kind="fixed_report")
    full_text = rendered["text"]
    assert full_text.count("0700.HK") == full_text.count("9992.HK") == 1
    assert full_text.index("🔴 0700.HK") < full_text.index("🟡 9992.HK")
    text = full_text.split("🔴 0700.HK", 1)[1].split("🟡 9992.HK", 1)[0]
    assert text.count("PUT 410｜2027-01-28 到期") == 1
    assert "PUT 410｜2027-02-25 到期" in text
    assert "CALL 410｜2027-01-28 到期" in text
    assert "PUT 420｜2027-01-28 到期" in text
    first_contract = text.split("PUT 410｜2027-01-28 到期", 1)[1]
    assert first_contract.index("测试风险") < first_contract.index("黄色风险")
    assert "黄色说明。" in text and "另一笔的不同说明。" in text


def test_risk_alert_partial_notification_does_not_ack_other_lots() -> None:
    brief = _risk_brief([_risk_row("a"), _risk_row("b")])
    selected = sorted(daily_brief_position_risk_alert_identities(brief))[:1]
    rendered = select_daily_brief_notification(brief, delivery_kind="candidate_alert", candidate_identities=selected)
    block_ids = {identity for block in rendered["markdown_blocks"] for identity in block.identities}
    assert block_ids == set(selected)
    assert rendered["display_evidence"] == [{"identity": selected[0], "state": "expanded"}]


def test_risk_alert_incomplete_contracts_stay_separate_and_budget_cannot_ack_partial_block() -> None:
    brief = _risk_brief([_risk_row("a", strike=None), _risk_row("b", strike=None)])
    rendered = select_daily_brief_notification(brief, delivery_kind="fixed_report")
    assert rendered["text"].count("行权价未知") == 2
    with pytest.raises(ValueError, match="required Daily Brief blocks exceed notification budgets"):
        select_daily_brief_notification(
            brief, delivery_kind="fixed_report",
            fits=lambda blocks, text: not any(block.identities for block in blocks),
        )


@pytest.mark.parametrize("option_type,spot,delta,comparison,preparation", [
    ("put", 338.6, -0.97, "低于", "交割资金"),
    ("call", 480.0, 0.97, "高于", "正股持仓"),
])
def test_assignment_risk_copy_matches_put_and_call(option_type, spot, delta, comparison, preparation) -> None:
    alerts, _, _ = evaluate_position_risk_alerts(
        option_type=option_type, lifecycle_state="active", dte=55,
        market="HK", currency="HKD", spot=spot, strike=410, delta=delta,
    )
    alert, = alerts
    assert alert.title == "提前指派风险提醒"
    assert alert.message == (
        f"现价 {spot:g}，{comparison}行权价 410。"
        f"当前持仓触发提前指派风险提醒，请核验账户{preparation}准备。"
    )


def test_same_day_expiry_with_and_without_quote_and_never_settlement_pending() -> None:
    alerts_with_quote, sev_q, diag_q = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="expiry_day",
        dte=0,
        market="US",
        currency="USD",
        spot=99.0,
        strike=100.0,
    )
    assert sev_q == SEVERITY_RED
    codes_q = {a.alert_code for a in alerts_with_quote}
    assert ALERT_SAME_DAY_EXPIRY in codes_q
    assert ALERT_PIN_RISK in codes_q
    assert diag_q["moneyness_status"] == "itm"

    alerts_no_quote, sev_nq, diag_nq = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="expiry_day",
        dte=0,
        market="US",
        currency="USD",
        spot=None,
        strike=100.0,
    )
    assert sev_nq == SEVERITY_RED
    assert [a.alert_code for a in alerts_no_quote] == [ALERT_SAME_DAY_EXPIRY]
    assert diag_nq["moneyness_status"] == "unavailable"
    assert diag_nq["pin_risk_status"] == "unavailable"
    assert "行情不可用" in alerts_no_quote[0].message

    alerts_sp, sev_sp, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="settlement_pending",
        dte=0,
        market="US",
        currency="USD",
        spot=99.0,
        strike=100.0,
    )
    assert alerts_sp == ()
    assert sev_sp == SEVERITY_NONE


@pytest.mark.parametrize("option_type,spot,strike,market,currency", [
    ("put", 346.4, 320.0, "HK", "HKD"),
    ("call", 300.0, 320.0, "HK", "HKD"),
    ("put", 105.0, 100.0, "US", "USD"),
])
def test_same_day_expiry_otm_suppresses_alert_and_omits_notification(
    option_type, spot, strike, market, currency
) -> None:
    alerts, sev, diag = evaluate_position_risk_alerts(
        option_type=option_type,
        lifecycle_state="expiry_day",
        dte=0,
        market=market,
        currency=currency,
        spot=spot,
        strike=strike,
    )
    assert alerts == ()
    assert sev == SEVERITY_NONE
    assert diag["moneyness_status"] == "otm"
    assert diag["pin_risk_status"] == "clear"

    brief = _risk_brief([_risk_row("otm-exp", option_type=option_type, strike=strike, risk_alerts=[])])
    assert daily_brief_position_risk_alert_identities(brief) == set()
    rendered = select_daily_brief_notification(brief, delivery_kind="fixed_report")
    assert "持仓风险提醒" not in rendered["text"]


@pytest.mark.parametrize("option_type,spot,strike,market,currency,dte", [
    ("put", 101.0, 100.0, "HK", "HKD", 0),
    ("call", 99.0, 100.0, "HK", "HKD", 0),
    ("put", 20.45, 20.0, "US", "USD", 0),
    ("put", 101.0, 100.0, "HK", "HKD", None),
])
def test_same_day_expiry_near_strike_otm_still_triggers_red_pin_risk(
    option_type, spot, strike, market, currency, dte
) -> None:
    alerts, sev, diag = evaluate_position_risk_alerts(
        option_type=option_type,
        lifecycle_state="expiry_day",
        dte=dte,
        market=market,
        currency=currency,
        spot=spot,
        strike=strike,
    )
    assert sev == SEVERITY_RED
    assert [a.alert_code for a in alerts] == [ALERT_PIN_RISK]
    assert diag["moneyness_status"] == "otm"
    assert diag["pin_risk_status"] == "triggered"


def test_same_day_expiry_atm_still_triggers_red_disposition_and_pin_risk() -> None:
    alerts, sev, diag = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="expiry_day",
        dte=0,
        market="HK",
        currency="HKD",
        spot=321.0,
        strike=320.0,
    )
    assert sev == SEVERITY_RED
    assert [a.alert_code for a in alerts] == [ALERT_SAME_DAY_EXPIRY, ALERT_PIN_RISK]
    assert diag["moneyness_status"] == "atm"
    assert diag["pin_risk_status"] == "triggered"


def test_pin_risk_severity_and_cc_ex_dividend_strict_itm_currency_and_extrinsic() -> None:
    # dte == 2 -> WARN; dte == 1 -> RED
    alerts_d2, sev_d2, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=2,
        market="US",
        currency="USD",
        spot=100.4,
        strike=100.0,
    )
    assert sev_d2 == SEVERITY_WARN
    assert alerts_d2[0].alert_code == ALERT_PIN_RISK

    alerts_d1, sev_d1, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=1,
        market="US",
        currency="USD",
        spot=100.4,
        strike=100.0,
    )
    assert sev_d1 == SEVERITY_RED
    assert alerts_d1[0].alert_code == ALERT_PIN_RISK

    # American ITM Short Call with extrinsic < dividend -> RED
    div_event = {
        "ex_div_date": "2026-12-04",
        "expected_dividend": 0.50,
        "currency": "USD",
        "trading_sessions_until": 2,
        "coverage": EX_DIVIDEND_COVERAGE,
    }
    # spot=105, strike=100 -> intrinsic=5.0, mid=5.20 -> extrinsic=0.20 < 0.50
    alerts_div, sev_div, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=14,
        market="US",
        currency="USD",
        exercise_style="american",
        spot=105.0,
        strike=100.0,
        bid=5.10,
        ask=5.30,
        as_of_date=date(2026, 12, 2),
        expiration=date(2026, 12, 18),
        ex_dividend_events=[div_event],
    )
    assert sev_div == SEVERITY_RED
    assert [a.alert_code for a in alerts_div] == [ALERT_CC_EX_DIVIDEND]

    # OTM Call NEVER triggers ex-dividend alert
    alerts_otm, sev_otm, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=14,
        market="US",
        currency="USD",
        exercise_style="american",
        spot=98.0,
        strike=100.0,
        bid=0.10,
        ask=0.20,
        as_of_date=date(2026, 12, 2),
        expiration=date(2026, 12, 18),
        ex_dividend_events=[div_event],
    )
    assert alerts_otm == () and sev_otm == SEVERITY_NONE

    # Mismatched currency or European or sufficient extrinsic NEVER triggers
    for kwargs in (
        {"currency": "HKD"},
        {"exercise_style": "european"},
        {"bid": 5.80, "ask": 6.00},
    ):
        a_no, s_no, _ = evaluate_position_risk_alerts(
            option_type="call",
            lifecycle_state="active",
            dte=14,
            market="US",
            currency=kwargs.get("currency", "USD"),
            exercise_style=kwargs.get("exercise_style", "american"),
            spot=105.0,
            strike=100.0,
            bid=kwargs.get("bid", 5.10),
            ask=kwargs.get("ask", 5.30),
            as_of_date=date(2026, 12, 2),
            expiration=date(2026, 12, 18),
            ex_dividend_events=[div_event],
        )
        assert ALERT_CC_EX_DIVIDEND not in {a.alert_code for a in a_no}
        assert s_no == SEVERITY_NONE


def test_deep_itm_parity_and_combo_role_distinction() -> None:
    alerts_deep, sev_deep, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=15,
        market="US",
        currency="USD",
        spot=80.0,
        strike=100.0,
        bid=20.0,
        ask=20.02,
        delta=-0.97,
        price_tick=0.01,
    )
    assert sev_deep == SEVERITY_WARN
    assert [a.alert_code for a in alerts_deep] == [ALERT_DEEP_ITM_PARITY]

    alerts_cclp, _, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=20,
        market="US",
        currency="USD",
        spot=100.0,
        strike=110.0,
        strategy_group_id="grp-1",
        combo_family="cc_lp",
        paired_leg_contract="US.NVDA261218P90000",
        paired_leg_role="long_put",
    )
    assert [a.alert_code for a in alerts_cclp] == [ALERT_COMBO_LEG_GUARD]
    assert "严禁孤立平掉保护腿" in alerts_cclp[0].message

    alerts_csplc, _, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=20,
        market="US",
        currency="USD",
        spot=100.0,
        strike=90.0,
        strategy_group_id="grp-2",
        combo_family="csp_lc",
        paired_leg_contract="US.NVDA261218C110000",
        paired_leg_role="participation_call",
    )
    assert [a.alert_code for a in alerts_csplc] == [ALERT_COMBO_LEG_GUARD]
    assert "整组评估" in alerts_csplc[0].message
    assert "保护腿" not in alerts_csplc[0].message


def test_corporate_actions_fetch_reuses_get_rehab_and_fails_closed() -> None:
    calls: list[str] = []

    class FakeGateway:
        def get_rehab(self, *, code: str):
            calls.append(code)
            if code == "US.AAPL":
                return [
                    {"ex_div_date": "2026-11-01", "per_cash_div": 0.25},  # past -> ignored
                    {"ex_div_date": "2026-12-04", "per_cash_div": 0.30},
                ]
            raise RuntimeError("opend timeout")

    out = fetch_upcoming_ex_dividends(
        symbols=["AAPL", "NVDA"],
        market_dates={"US": date(2026, 12, 2)},
        gateway=FakeGateway(),
    )
    assert calls == ["US.AAPL", "US.NVDA"]
    assert out["AAPL"]["status"] == "checked_announced_only"
    assert out["AAPL"]["coverage"] == EX_DIVIDEND_COVERAGE
    assert len(out["AAPL"]["events"]) == 1
    assert out["AAPL"]["events"][0]["expected_dividend"] == pytest.approx(0.30)
    assert out["AAPL"]["events"][0]["currency"] == "USD"
    assert out["NVDA"]["status"] == "unavailable"
    assert out["NVDA"]["events"] == []


def test_planner_finalizer_reload_preserves_core_risk_and_expiry_day_without_plugin(tmp_path: Path, monkeypatch) -> None:
    from src.application import close_advice_required_data as planner

    monkeypatch.setattr(planner, "position_advice_plugin_status", lambda _cfg: "unavailable")
    cfg = {
        "market_data_provider": "opend",
        "close_advice": {"enabled": False},
        "portfolio": {"broker": "futu"},
        "symbols": [
            {"symbol": "NVDA", "fetch": {"source": "opend", "host": "127.0.0.1", "port": 11111}}
        ],
    }
    started = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
    manual_pos = [
        {
            "input_source": "user_provided",
            "input_id": "m-expiry",
            "input_as_of_utc": started.isoformat(),
            "account": "lx",
            "broker": "futu",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "expiration": "2026-12-02",
            "strike": 100.0,
            "contracts_open": 1,
            "premium": 2.0,
            "multiplier": 100,
            "currency": "USD",
        }
    ]
    plan = build_close_advice_required_data_plan(
        run_id="run-core-1",
        run_started_at_utc=started,
        account_configs={"lx": cfg},
        base_config=cfg,
        markets_to_run=["US"],
        position_records_by_account={},
        manual_positions_by_account={"lx": manual_pos},
    )
    acct = plan["accounts"]["lx"]
    assert acct["close_advice_enabled"] is False
    assert acct["core_risk_enabled"] is True
    assert acct["stop_profit_enabled"] is False
    assert acct["status"] == "ready"
    assert len(acct["requirements"]) == 1
    req = acct["requirements"][0]
    assert req["requirement_purpose"] == "core_risk_only"
    assert "roll_scope" not in req

    plan_path = tmp_path / "plan.json"
    publish_close_advice_required_data_plan(path=plan_path, payload=plan)
    reloaded = load_close_advice_required_data_plan(path=plan_path, expected_run_id="run-core-1")
    assert len(reloaded["accounts"]["lx"]["requirements"]) == 1
    assert reloaded["accounts"]["lx"]["core_risk_enabled"] is True


def test_red_risk_alert_only_brief_identity_validation_and_expanded_render() -> None:
    alerts, sev, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="expiry_day",
        dte=0,
        market="US",
        currency="USD",
        spot=99.0,
        strike=100.0,
    )
    assert sev == SEVERITY_RED
    alert_dicts = json.loads(serialize_position_risk_alerts(alerts))
    selected_rows = select_position_risk_alert_rows(
        [{"position_lot_id": "lot-1", "symbol": "NVDA", "risk_alerts": alert_dicts}],
        min_severity="red",
    )
    assert len(selected_rows) == 1

    brief = {
        "schema_version": "daily_decision_brief.v2",
        "account": "lx",
        "market": "US",
        "market_trading_date": "2026-12-02",
        "generated_at_utc": "2026-12-02T15:30:00Z",
        "status": "ready",
        "actionability": "live_actionable",
        "data_gaps": [],
        "candidate_index": [],
        "candidates": {"sell_put": [], "covered_call": [], "combo_yield": []},
        "wheel_batches": [],
        "actions": [],
        "positions": [
            {
                "position_lot_id": "lot-1",
                "symbol": "NVDA",
                "option_type": "put",
                "strike": 100.0,
                "expiration": "2026-12-02",
                "risk_alerts": alert_dicts,
                "highest_risk_alert_severity": "red",
            }
        ],
        "funds": {},
        "source_artifacts": [],
    }
    risk_ids = daily_brief_position_risk_alert_identities(brief)
    assert len(risk_ids) == 2  # same_day_expiry_disposition + pin_risk_warning (dte=0)
    assert _candidate_identity_set(brief) == risk_ids
    for ident in risk_ids:
        assert _validated_candidate_identity(ident, "lx", "US") == ident

    decision = decide_daily_brief_notification(
        ran_scan=True,
        pipeline_reliable=True,
        fixed_due=False,
        pending_candidate_identities=sorted(risk_ids),
    )
    assert decision == {"action": "candidate_alert", "reason": "pending_candidates"}

    rendered = select_daily_brief_notification(
        brief,
        delivery_kind="candidate_alert",
        candidate_identities=sorted(risk_ids),
    )
    assert "持仓风险提醒" in rendered["text"]
    assert {item["state"] for item in rendered["display_evidence"]} == {"expanded"}

    # WARN alert is NOT included in RED notification identities, so WARN -> RED triggers new push
    warn_brief = dict(brief)
    warn_brief["positions"] = [
        {
            **brief["positions"][0],
            "risk_alerts": [
                {"alert_code": ALERT_PIN_RISK, "severity": SEVERITY_WARN, "title": "Pin", "message": "warn"}
            ],
            "highest_risk_alert_severity": SEVERITY_WARN,
        }
    ]
    assert daily_brief_position_risk_alert_identities(warn_brief) == set()
    red_pin_id = daily_brief_position_risk_alert_identity(
        brief["positions"][0],
        account="lx",
        market="US",
        alert={"alert_code": ALERT_PIN_RISK, "severity": SEVERITY_RED},
    )
    assert red_pin_id in risk_ids


def test_all_five_rules_simultaneous_hit_order_and_settlement_pending_suppression() -> None:
    common_kwargs = {
        "option_type": "call",
        "side": "short",
        "dte": 0,
        "remaining_trading_sessions": 0,
        "market": "US",
        "currency": "USD",
        "exercise_style": "american",
        "spot": 100.40,
        "strike": 100.0,
        "bid": 0.40,
        "ask": 0.42,
        "delta": 0.97,
        "price_tick": 0.01,
        "as_of_date": date(2026, 12, 2),
        "expiration": date(2026, 12, 2),
        "ex_dividend_events": [
            {
                "ex_div_date": "2026-12-02",
                "expected_dividend": 0.25,
                "currency": "USD",
                "trading_sessions_until": 0,
                "coverage": "announced_custom",
            }
        ],
        "dividend_evidence_status": "checked_announced_only",
        "strategy_group_id": "grp-all5",
        "combo_family": "cc_lp",
        "paired_leg_contract": "US.NVDA261202P90000",
        "paired_leg_role": "long_put",
    }

    alerts, sev, diag = evaluate_position_risk_alerts(lifecycle_state="expiry_day", **common_kwargs)
    assert sev == SEVERITY_RED
    assert [a.alert_code for a in alerts] == [
        ALERT_SAME_DAY_EXPIRY,
        ALERT_PIN_RISK,
        ALERT_CC_EX_DIVIDEND,
        ALERT_DEEP_ITM_PARITY,
        ALERT_COMBO_LEG_GUARD,
    ]
    assert [a.severity for a in alerts] == [
        SEVERITY_RED,
        SEVERITY_RED,
        SEVERITY_RED,
        SEVERITY_WARN,
        SEVERITY_WARN,
    ]
    assert diag == {
        "schema_version": "position_risk_alerts.v1",
        "moneyness_status": "atm",
        "pin_risk_status": "triggered",
        "dividend_evidence_status": "checked_announced_only",
    }

    # settlement_pending suppresses ALL 5 rules including combo leg guard and leaves diagnostics untouched
    sp_alerts, sp_sev, sp_diag = evaluate_position_risk_alerts(
        lifecycle_state="settlement_pending", **common_kwargs
    )
    assert sp_alerts == ()
    assert sp_sev == SEVERITY_NONE
    assert sp_diag == {
        "schema_version": "position_risk_alerts.v1",
        "moneyness_status": "not_applicable",
        "pin_risk_status": "not_applicable",
        "dividend_evidence_status": "checked_announced_only",
    }


def test_pin_risk_us_abs_threshold_sessions_fallback_and_missing_spot_diagnostics() -> None:
    # US abs distance <= 0.50 triggers even when rel distance > 1.5% (0.45 / 20.45 = 2.20%)
    us_alerts, us_sev, us_diag = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=2,
        market="US",
        currency="USD",
        spot=20.45,
        strike=20.0,
    )
    assert us_sev == SEVERITY_WARN
    assert [a.alert_code for a in us_alerts] == [ALERT_PIN_RISK]
    assert us_diag["pin_risk_status"] == "triggered"

    # Same absolute distance on HK does not use US abs threshold -> clear
    hk_alerts, hk_sev, hk_diag = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=2,
        market="HK",
        currency="HKD",
        spot=20.45,
        strike=20.0,
    )
    assert hk_alerts == ()
    assert hk_sev == SEVERITY_NONE
    assert hk_diag["pin_risk_status"] == "clear"

    # Fallback to remaining_trading_sessions when dte is None (<= 1 -> RED)
    sess_alerts, sess_sev, sess_diag = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=None,
        remaining_trading_sessions=1,
        market="HK",
        currency="HKD",
        spot=101.0,
        strike=100.0,
    )
    assert sess_sev == SEVERITY_RED
    assert [a.alert_code for a in sess_alerts] == [ALERT_PIN_RISK]
    assert sess_diag["pin_risk_status"] == "triggered"

    # Near-expiry via sessions with missing spot sets pin_risk_status=unavailable without crashing
    unavail_alerts, unavail_sev, unavail_diag = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=5,
        remaining_trading_sessions=2,
        market="US",
        currency="USD",
        spot=None,
        strike=100.0,
    )
    assert unavail_alerts == ()
    assert unavail_sev == SEVERITY_NONE
    assert unavail_diag["pin_risk_status"] == "unavailable"


def test_ex_dividend_first_hit_date_window_currency_and_negative_time_value() -> None:
    alerts, sev, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=14,
        market="US",
        currency="USD",
        exercise_style="american",
        spot=105.0,
        strike=100.0,
        bid=5.10,
        ask=5.30,
        as_of_date="2026-12-02",
        expiration="2026-12-18",
        ex_dividend_events=[
            {"ex_div_date": "2026-12-01", "expected_dividend": 1.0, "currency": "USD", "trading_sessions_until": 0},
            {"ex_div_date": "2026-12-20", "expected_dividend": 1.0, "currency": "USD", "trading_sessions_until": 1},
            {"ex_div_date": "2026-12-04", "expected_dividend": 1.0, "currency": "HKD", "trading_sessions_until": 1},
            {"ex_div_date": "2026-12-04", "expected_dividend": 0.50, "currency": "USD", "trading_sessions_until": 4},
            {"ex_div_date": "2026-12-05", "expected_dividend": 0.40, "currency": "USD"},
            {"ex_div_date": "2026-12-06", "expected_dividend": 0.90, "currency": "USD", "trading_sessions_until": 2},
        ],
    )
    assert sev == SEVERITY_RED
    assert [a.alert_code for a in alerts] == [ALERT_CC_EX_DIVIDEND]
    assert alerts[0].details["ex_div_date"] == "2026-12-05"
    assert alerts[0].details["expected_dividend"] == 0.40

    # Negative time value (mid < intrinsic) triggers both ex-dividend RED and deep-ITM parity WARN
    neg_alerts, neg_sev, _ = evaluate_position_risk_alerts(
        option_type="call",
        lifecycle_state="active",
        dte=10,
        market="US",
        currency="USD",
        exercise_style="american",
        spot=110.0,
        strike=100.0,
        bid=9.80,
        ask=9.90,
        delta=0.88,
        price_tick=0.01,
        as_of_date=date(2026, 12, 2),
        expiration=date(2026, 12, 12),
        ex_dividend_events=[
            {"ex_div_date": "2026-12-04", "expected_dividend": 0.10, "currency": "USD", "trading_sessions_until": 2},
        ],
    )
    assert neg_sev == SEVERITY_RED
    assert [a.alert_code for a in neg_alerts] == [ALERT_CC_EX_DIVIDEND, ALERT_DEEP_ITM_PARITY]
    assert neg_alerts[0].details["extrinsic_value"] == pytest.approx(-0.15)
    assert neg_alerts[1].details["triggered_by_parity"] is True
    assert neg_alerts[1].details["triggered_by_delta"] is False

    # Deep ITM delta > 0.95 still triggers even when bid/ask quote is missing
    delta_only, delta_sev, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=15,
        market="US",
        currency="USD",
        spot=80.0,
        strike=100.0,
        bid=None,
        ask=None,
        delta=-0.96,
        price_tick=0.01,
    )
    assert delta_sev == SEVERITY_WARN
    assert [a.alert_code for a in delta_only] == [ALERT_DEEP_ITM_PARITY]
    assert delta_only[0].details["extrinsic_value"] is None
    assert delta_only[0].details["triggered_by_delta"] is True

    # Combo leg guard still works when quote is missing, preserving protective vs participation role
    combo_only, combo_sev, _ = evaluate_position_risk_alerts(
        option_type="put",
        lifecycle_state="active",
        dte=20,
        spot=None,
        strike=90.0,
        strategy_group_id="grp-no-quote",
        leg_role="protective_put",
        paired_leg_contract="US.NVDA261218P90000",
    )
    assert combo_sev == SEVERITY_WARN
    assert [a.alert_code for a in combo_only] == [ALERT_COMBO_LEG_GUARD]
    assert combo_only[0].details["single_leg_unwind_prohibited"] is True


def _futu_position(*, option="put", spot=89.115, dte=0, delta=-0.97):
    from src.application.daily_decision_brief_service import _position_view

    alerts, severity, _ = evaluate_position_risk_alerts(
        option_type=option, side="short", lifecycle_state="expiry_day" if not dte else "active",
        dte=dte, market="US", currency="USD", spot=spot, strike=95, delta=delta,
    )
    row = _risk_row("futu", symbol="FUTU", account="lx", option_type=option, position_side="short",
                    strike=95, expiration="2026-12-18", currency="USD", spot=spot, dte=dte,
                    risk_alerts_json=serialize_position_risk_alerts(alerts),
                    highest_risk_alert_severity=severity, risk_alerts=[])
    return _position_view(row, notification_eligible=False, close_actionable=False)


@pytest.mark.parametrize("kind", ["fixed_report", "candidate_alert"])
def test_futu_expiry_delivery_merges_only_presentation(kind):
    from src.application.tick_notification_flow import _select_daily_brief_delivery

    position = _futu_position()
    brief = dict(_risk_brief([position]), market="US", market_trading_date="2026-12-18")
    original = deepcopy(brief)
    assert [item["alert_code"] for item in position["risk_alerts"]] == [
        ALERT_SAME_DAY_EXPIRY, ALERT_DEEP_ITM_PARITY,
    ]
    ids = sorted(daily_brief_position_risk_alert_identities(brief))
    assert len(ids) == 1
    expected = "🔴 FUTU PUT 95 · 今日到期\n现价 89.115 · 价内 6.19%\n请确认平仓、展期或接货安排。"
    for card in (False, True):
        text, envelope, evidence = _select_daily_brief_delivery(
            brief, kind=kind, identities=ids, diff={}, limits={}, context={}, card=card, open_id="fixture",
        )
        assert expected in text.split("\n\n")
        assert text.count("现价") == 1 and "提前指派" not in text
        assert evidence == [{"identity": ids[0], "state": "expanded"}]
        if card:
            elements = envelope["transport"]["content"]["body"]["elements"]
            assert [e["content"].replace("**", "") for e in elements if "FUTU" in e["content"]] == [expected]
            assert envelope["fallback"]["markdown"] == text
    assert brief == original


@pytest.mark.parametrize("option,spot,dte,delta,price,action", [
    ("put", 89.115, 3, -0.97, "现价 89.115 · 价内 6.19%", "存在提前指派风险，请确认接货资金。"),
    ("call", 98.50, 3, 0.97, "现价 98.50 · 价内 3.68%", "存在提前指派风险，请确认交割股票。"),
    ("call", 98.50, 0, 0.97, "现价 98.50 · 价内 3.68%", "请确认平仓、展期或交割股票安排。"),
    ("put", 89.115, 0, None, "现价 89.115 · 价内 6.19%", "请确认平仓、展期或接货安排。"),
    ("put", 95, 0, None, "现价 95.00 · 平值", "双向指派"),
    ("call", 94, 0, None, "现价 94.00 · 价外 1.05%", "双向指派"),
    ("put", None, 0, None, "当前行情不可用", "请确认平仓、展期或接货安排。"),
])
def test_expiry_render_single_and_combined_risks(option, spot, dte, delta, price, action):
    position = _futu_position(option=option, spot=spot, dte=dte, delta=delta)
    brief = _risk_brief([position])
    text = select_daily_brief_notification(brief, delivery_kind="fixed_report")["text"]
    term = "🟡 FUTU " + option.upper() + " 95 · 剩余 3 天" if dte else "🔴 FUTU " + option.upper() + " 95 · 今日到期"
    assert f"{term}\n{price}" in text and action in text
    if dte:
        assert not daily_brief_position_risk_alert_identities(brief)
    if spot is None or spot == 95:
        assert "价内 " not in text and "价外 " not in text


def test_expiry_display_preserves_severity_and_other_actions():
    row = _futu_position(spot=98.5)
    assert not row.get("risk_alerts")  # No new OTM trigger.
    row["spot"] = 98.5
    row["risk_alerts"] = [{"alert_code": "near_expiry", "severity": "warn"}]
    brief = _risk_brief([row])
    text = select_daily_brief_notification(brief, delivery_kind="fixed_report")["text"]
    assert "🟡 FUTU PUT 95 · 今日到期\n现价 98.50 · 价外 3.68%" in text.split("\n\n")
    row = _futu_position(dte=3)
    row["risk_alerts"].extend([
        {"alert_code": "near_expiry", "severity": "warn", "title": "临近到期"},
        {"alert_code": "in_the_money", "severity": "warn", "title": "普通价内"},
        {"alert_code": "cash", "severity": "red", "title": "⚠️ 资金不足", "message": "缺口 100 USD"},
        {"alert_code": ALERT_COMBO_LEG_GUARD, "severity": "warn", "message": "保护腿不可单独平仓"},
    ])
    result = select_daily_brief_notification(_risk_brief([row]), delivery_kind="fixed_report")
    block, = [b for b in result["markdown_blocks"] if "FUTU" in b]
    assert block.count("🔴") == 1 and "🟡" not in block and "⚠️" not in block
    assert "临近到期" not in block and "普通价内" not in block
    assert all(s in block for s in ("提前指派", "资金不足", "缺口 100 USD", "保护腿不可单独平仓"))


@pytest.mark.parametrize("change", [
    {"account": "other"}, {"expiration": "2026-12-25"}, {"strike": 96}, {"option_type": "call"},
    {"position_side": "long"}, {"contract_symbol": "FUTU1"}, {"expiration": None}, {"strike": None},
])
def test_expiry_group_isolation(change):
    row = _futu_position()
    second = dict(row, position_lot_id="other", **change)
    third = dict(row, position_lot_id="same", strike="95.00", strategy_group_id="other-group")
    result = select_daily_brief_notification(_risk_brief([row, second, third]), delivery_kind="fixed_report")
    assert result["text"].count("今日到期") == 2
    assert len(result["display_evidence"]) == 3
    assert all(e["state"] == "expanded" for e in result["display_evidence"])


def test_expiry_split_lots_keep_all_evidence_and_repeat_next_batch():
    row = _futu_position()
    expiry, assignment = row["risk_alerts"]
    rows = [
        dict(row, risk_alerts=[expiry]),
        dict(row, position_lot_id="second", risk_alerts=[assignment]),
    ]
    brief = _risk_brief(rows)
    original = deepcopy(brief)
    for batch in (brief, dict(brief, generated_at_utc="2026-12-04T05:30:00Z")):
        result = select_daily_brief_notification(batch, delivery_kind="fixed_report")
        assert result["text"].count("今日到期") == result["text"].count("现价") == 1
        assert "提前指派" not in result["text"]
        assert {i for block in result["markdown_blocks"] for i in block.identities} == (
            daily_brief_position_risk_alert_identities(batch, min_severity="warn")
        )
    assert brief == original


def test_near_expiry_and_itm_show_one_price_without_inventing_assignment():
    row = _futu_position(dte=3)
    row["risk_alerts"] = [{"alert_code": code, "severity": "warn"} for code in ("near_expiry", "in_the_money")]
    result = select_daily_brief_notification(_risk_brief([row]), delivery_kind="fixed_report")
    assert "🟡 FUTU PUT 95 · 剩余 3 天\n现价 89.115 · 价内 6.19%" in result["text"].split("\n\n")
    assert "提前指派" not in result["text"]
