from datetime import datetime, timezone

import pytest

from domain.domain.close_advice import (
    V4_CLOSE_POLICY_VERSION, evaluate_close_advice, select_close_advice_notification_rows,
)
from src.application import daily_decision_brief_renderer as renderer, tick_notification_flow as flow
from src.application.close_advice_runner import render_markdown
from src.application.agent_tool_contracts import AgentToolError
from src.application.config_yaml import _normalize_close_advice
from src.application.daily_decision_brief_service import _position_view
from src.application.position_advice_history import attach_close_changes
from src.application.position_advice_inputs import position_economics_sha256
from src.interfaces.cli.position_advice import render_position_advice
from test_daily_decision_brief_renderer import _card_brief, _scheduled_context
from test_position_advice_evidence import _evidence
from test_position_advice_history import position, report
from test_strict_close_advice import _input


def evaluate(**kwargs):
    values = dict(policy_version="v4", symbol="AAPL", premium=3.01, bid=.05, ask=.19,
                  estimated_open_fee=1, estimated_close_fee=1, spot=100/.982, delta=-.23, dte=15)
    return evaluate_close_advice(_input(**{**values, **kwargs}))


def call(**kwargs):
    return evaluate(**{**dict(option_type="call", strike=102, spot=100, delta=.20, ask=.07, dte=12), **kwargs})


def test_same_input_different_decisions_and_config():
    original = evaluate_close_advice(_input())
    assert original["policy_version"].endswith(".v3")
    assert original["recommendation_state"] == "close"
    assert "v4_risk_level" not in original
    cfg = _normalize_close_advice({"policy_version": "v4"}, path="close_advice")
    selected = evaluate_close_advice(_input(**cfg))
    assert selected["policy_version"] == V4_CLOSE_POLICY_VERSION
    assert selected["reason"] == "观察" and selected["recommendation_state"] == "hold"
    assert not select_close_advice_notification_rows([selected])
    with pytest.raises(AgentToolError, match="policy_version"):
        _normalize_close_advice({"policy_version": "invalid"}, path="close_advice")


@pytest.mark.parametrize("overrides,expected", [
    ({"delta": None}, "not_evaluable"), ({"delta": float("nan")}, "not_evaluable"),
    ({"delta": 1.01}, "not_evaluable"), ({"dte": 0}, "not_evaluable"),
    ({"ask": 0}, "not_evaluable"), ({"ask": None}, "not_evaluable"),
    ({"bid": .21}, "not_evaluable"), ({"estimated_close_fee": None}, "not_evaluable"),
    ({"side": "long"}, "not_evaluable"), ({"spot": 100}, "hold"),
    ({"premium": 1.01}, "close"), ({"premium": 1.009}, "hold"),
    ({"delta": -.05, "remaining_trading_sessions": 3}, "hold"),
    ({"delta": -.05, "remaining_trading_sessions": 4}, "close"),
    ({"delta": -.05, "remaining_trading_sessions_min": 3, "remaining_trading_sessions_max": 4}, "not_evaluable"),
    ({"bid": 0}, "close"), ({"spot": 105, "delta": -.2}, "close"),
    ({"spot": 100, "strike": 98, "delta": -.12}, "close"),
    ({"spot": 100, "strike": 95, "delta": -.05, "remaining_trading_sessions": 4}, "hold"),
])
def test_v4_thresholds(overrides, expected):
    assert evaluate(**overrides)["recommendation_state"] == expected


def test_cost_and_risk_matrix():
    assert evaluate()["estimated_pnl_if_close_net"] == pytest.approx(280)
    assert evaluate()["remaining_max_annualized_return"] == pytest.approx(20/10000*365/15)
    assert evaluate(spot=100, strike=95, delta=-.05, remaining_trading_sessions=4)["v4_risk_level"] == "low"
    assert evaluate(spot=104, delta=-.12)["decision_basis"] == "watch_low_return"
    assert evaluate(ask=.22)["decision_basis"] == "watch_high_risk"
    assert evaluate(ask=.22, spot=104, delta=-.12)["decision_basis"] == "hold"
    assert evaluate(strike=365, spot=370, premium=4, ask=.74)["recommendation_state"] == "close"
    assert evaluate(strike=365, spot=370, premium=4, ask=.741)["reason"] == "观察"
    assert call(spot=80.1, strike=85, estimated_close_fee=1.01, ask=.07, premium=10,
                delta=.25)["recommendation_state"] == "close"
    assert call(spot=80.1, strike=85, estimated_close_fee=1.011, ask=.07, premium=10,
                delta=.25)["reason"] == "观察"
    assert call(ask=.09)["recommendation_state"] == "close"
    assert call(ask=.091)["reason"] == "观察"
    assert call(contracts_open=2, multiplier=50)["unlock_cost_rate"] == pytest.approx(.0008)
    assert call()["remaining_max_annualized_return"] is None
    assert call(spot=102)["decision_basis"] == "option_not_otm"
    assert not select_close_advice_notification_rows([{**call(), "unlock_cost_rate": ""}])


def brief(row):
    data = _card_brief()
    data.update(positions=[_position_view(row, notification_eligible=True, close_actionable=True)],
                candidates={}, actions=[], data_gaps=[], events=[])
    return data


@pytest.mark.parametrize("cc", [True, False])
def test_compact_all_projections(cc):
    row = call(currency="HKD") if cc else evaluate()
    row.update(assessment_mode="current", current_actionable=True)
    data = brief(row)
    header = "AAPL CALL 102 · 建议平仓" if cc else "AAPL PUT 100 · 建议平仓"
    third = "买回 HK$8 · 解锁成本率 0.08% · 12天" if cc else "买回 $20 · 剩余年化 4.87% · 15天"
    for text in [render_markdown([row], max_items=5), *[
        render(data, context=_scheduled_context()) for render in (
            renderer.render_fixed_report, renderer.render_fixed_report_card_markdown,
            renderer.render_fixed_report_text)]]:
        assert text.count(header) == text.count(third) == 1, text
        assert "🔴" not in text and "⚠️ 虚值" not in text and "mid" not in text
        if cc:
            assert "剩余最高年化" not in text
        else:
            assert "净兑现 93.33% · 可锁定 $280" in text
    cli = render_position_advice({"status": "success", "rows": [row]})
    if cc:
        assert "解锁成本率：0.08%" in cli and "年化" not in cli


def test_close_observation_never_tradable():
    now = datetime(2026, 11, 2, 21, 0, 10, tzinfo=timezone.utc)
    stamp = now.isoformat()
    quote = dict(market_state="CLOSED", underlier_observation_status="market_closed",
                 snapshot_requested_at_utc=stamp, snapshot_received_at_utc=stamp, spot_observed_at_utc=stamp)
    requirement = dict(market_state_after_snapshot="CLOSED", market_state_received_at_utc=stamp,
                       quote_rights_received_at_utc=stamp)
    evidence, flags = _evidence(quote_changes=quote, requirement_changes=requirement, now=now)
    assert evidence["closing_snapshot"] and not evidence["current_actionable"]
    assert flags == ["market_not_continuous"]
    for changes in ({"market_state": "AFTERNOON"}, {"option_suspension": True},
                    {"spot_observed_at_utc": "2026-11-02T20:59:59Z"}):
        assert not _evidence(quote_changes={**quote, **changes}, requirement_changes=requirement,
                             now=now)[0].get("closing_snapshot")


def compare(tmp_path, **changes):
    pos = position()
    old = dict(policy_version=V4_CLOSE_POLICY_VERSION, input_source="ledger", closing_baseline_for="2026-08-03", trading_calendar_market="US",
               trading_calendar_status="ok", assessment_as_of_utc="2026-07-31T20:00:05Z",
               assessment_mode="unavailable", current_actionable=False, v4_risk_level="regular",
               delta=-.12, otm_distance=.035, all_in_close_cost=25)
    report(tmp_path / "output_runs/old-run/accounts/sample", pos, **{**old, **changes})
    row = evaluate(account="sample", position_lot_id="lot-1")
    row.update(assessment_mode="current", market_data_provider="opend",
               position_economics_sha256=position_economics_sha256(pos))
    attach_close_changes([row], base=tmp_path, market="US", account="sample", market_date="2026-08-03")
    return row


@pytest.mark.parametrize("changes", [
    {"closing_baseline_for": ""}, {"closing_baseline_for": "2026-08-02"},
    {"position_lot_id": "other"}, {"position_economics_sha256": "other"},
    {"market_data_provider": "other"}, {"v4_risk_level": "high"},
    {"delta": -.23}, {"otm_distance": .01}, {"all_in_close_cost": 20},
])
def test_no_change_without_matching_close(tmp_path, changes):
    row = compare(tmp_path, **changes)
    assert "previous_abs_delta" not in row and row["recommendation_state"] == "close"


@pytest.mark.parametrize("fanout", [True, False])
def test_change_once_per_day_without_suppressing_close(tmp_path, monkeypatch, fanout):
    row = compare(tmp_path)
    data = brief(row)
    data.update(account="sample", market_trading_date="2026-08-03")
    warning = "⚠️ 虚值 3.50%→1.80% · |Δ| 0.12→0.23"
    for render in (renderer.render_fixed_report, renderer.render_fixed_report_card_markdown):
        assert render(data, context=_scheduled_context()).count(warning) == 1
    context = _scheduled_context()
    def select():
        return flow._select_daily_brief_delivery(data, base=tmp_path, kind="fixed_report",
            identities=[], diff={}, limits={}, context=context, card=False, open_id="")[0]
    assert select().count(warning) == 1
    assert context["close_warning_lots"] == ["lot-1"]
    envelope = {"render_context": dict(context)}
    if fanout:
        monkeypatch.setattr(flow, "read_daily_brief_fanout_children",
            lambda **kw: [{"spec": {"metadata": envelope}}] if kw["market_trading_date"] == "2026-08-03" else [])
    else:
        monkeypatch.setattr(flow, "read_daily_decision_brief_delivery_state",
            lambda **kw: {"state": {"days": {"2026-08-03": {"fixed_reports": {"first": envelope}}}}})
    context = _scheduled_context()
    repeated = select()
    assert warning not in repeated and "建议平仓" in repeated and "净兑现" in repeated
    data["market_trading_date"] = "2026-08-04"
    assert select().count(warning) == 1


@pytest.mark.parametrize("cc", [False, True])
def test_sealed_report_to_brief_and_public_reader(tmp_path, cc):
    from src.application.agent_tools.close_advice_read_impl import _public_row
    from test_daily_decision_brief_service import _assemble, _write_close_report, _write_labeled_put_candidates

    directory = _write_labeled_put_candidates(tmp_path, header_only=True)
    row = call() if cc else evaluate()
    row.update(assessment_mode="current", current_actionable=True,
               strategy_family="covered_call" if cc else "sell_put")
    _write_close_report(directory, [row])
    data = _assemble(tmp_path)
    assert data["positions"][0]["notification_eligible"]
    assert data["positions"][0]["policy_version"] == V4_CLOSE_POLICY_VERSION
    expected = "解锁成本率 0.08%" if cc else "剩余年化 4.87%"
    for render in (renderer.render_fixed_report_card_markdown, renderer.render_fixed_report_text):
        assert render(data).count(expected) == 1
    public = _public_row({**row, "quote_mode": "frozen_snapshot", "_source_manifest_quote_mode": "frozen_snapshot",
                          "_source_manifest_run_id": "run-1", "required_data_snapshot_manifest_sha256": "a"*64,
                          "_source_snapshot_manifest_sha256": "a"*64, "close_advice_required_data_plan_sha256": "b"*64,
                          "_source_required_data_plan_sha256": "b"*64})
    assert public["recommendation_state"] == "close"
    if cc:
        assert public["unlock_cost_rate"] == pytest.approx(.0008)
        assert "remaining_max_annualized_return" not in public
