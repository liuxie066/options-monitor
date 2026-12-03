from __future__ import annotations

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
from src.application.daily_decision_brief_repository import (
    _candidate_identity_set,
    _validated_candidate_identity,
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
    assert "持仓高危提醒" in rendered["text"]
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
