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
