from __future__ import annotations

from copy import deepcopy
import re

import pytest

from tests.notification_format_assertions import assert_mobile_flat_markdown

from domain.domain.daily_decision_brief import build_daily_brief_candidate_identity
from src.application.daily_decision_brief_renderer import (
    build_daily_brief_user_view,
    render_candidate_alert,
    render_candidate_alert_card_markdown,
    render_candidate_alert_card_blocks,
    render_candidate_alert_text,
    render_daily_brief_lifecycle,
    render_delta_brief,
    render_fixed_failure,
    render_fixed_report,
    render_fixed_report_card_markdown,
    render_fixed_report_card_blocks,
    render_fixed_report_text,
    render_fixed_failure_text,
    render_full_brief,
    render_query_brief,
    resolve_daily_brief_render_limits,
)


def _candidate(
    *,
    rank: int,
    symbol: str,
    option_type: str,
    expiration: str,
    strike: float,
    capacity: int | None = None,
) -> dict:
    row = {
        "rank": rank,
        "symbol": symbol,
        "option_type": option_type,
        "contract_symbol": f"US.{symbol}260821{option_type[:1].upper()}INTERNAL",
        "expiration": expiration,
        "strike": strike,
        "priority": "P1",
        "metrics": {
            "mid": 5.25,
            "annualized_net_return_on_cash_basis": 0.181,
            "annualized_net_premium_return": 0.126,
            "delta": -0.24 if option_type == "put" else 0.22,
            "dte": 32,
            "net_income": 480,
        },
        "source": {"path": "/private/internal/candidates.csv"},
    }
    if capacity is not None:
        row["capacity"] = {
            "contracts_available": capacity,
            "reason": "cash_supported",
        }
    return row


def _brief() -> dict:
    return {
        "schema_version": "daily_decision_brief.v1",
        "brief_id": "US:2026-07-20:lx",
        "market": "US",
        "market_trading_date": "2026-07-20",
        "account": "lx",
        "revision": 3,
        "run_id": "run-render-secret",
        "generated_at_utc": "2026-07-20T14:04:00+00:00",
        "data_as_of_utc": "2026-07-20T14:03:00+00:00",
        "valid_until_utc": "2026-07-20T20:00:00+00:00",
        "status": "ready",
        "actionability": "live_actionable",
        "strategy_summary": "internal strategy summary",
        "actions": [
            {
                "action_id": "close-1",
                "priority": "P0",
                "state": "active",
                "action_type": "close_position",
                "strategy_family": "sell_put",
                "account": "lx",
                "symbol": "NVDA",
                "contract_symbol": "US.NVDA260821P100000",
                "position_lot_id": "lot-put-secret",
                "reason": "internal reason",
            }
        ],
        "positions": [
            {
                "symbol": "NVDA",
                "strategy_family": "sell_put",
                "expiration": "2026-08-21",
                "strike": 100,
                "option_type": "put",
                "contract_symbol": "US.NVDA260821P100000",
                "recommendation_state": "close",
                "notification_eligible": True,
                "evaluation_status": "evaluable",
                "quote_status": "priced",
                "position_lot_id": "lot-put-secret",
                "metrics": {
                    "capital_basis": 10000,
                    "remaining_max_annualized_return": 0.05,
                    "net_capture_ratio": 0.925,
                },
            },
            {
                "symbol": "PDD",
                "strategy_family": "combo_yield",
                "leg_role": "funding_put",
                "contract_symbol": "US.PDD260821P95000",
                "recommendation_state": "not_evaluable",
                "evaluation_status": "not_evaluable",
                "quote_status": "coverage_missing",
                "position_lot_id": "lot-pdd-secret",
                "strategy_group_id": "combo-pdd-secret",
            },
            {
                "symbol": "FUTU",
                "strategy_family": "sell_put",
                "recommendation_state": "not_evaluable",
                "evaluation_status": "not_evaluable",
                "quote_status": "quote_unusable",
                "position_lot_id": "lot-futu-secret",
            },
        ],
        "capacity": {
            "sell_put": {"contracts_available": 999, "reason": "cash_supported"},
        },
        "candidates": {
            "sell_put": [
                _candidate(
                    rank=1,
                    symbol="MSFT",
                    option_type="put",
                    expiration="2026-08-21",
                    strike=400,
                    capacity=2,
                ),
                _candidate(
                    rank=2,
                    symbol="NVDA",
                    option_type="put",
                    expiration="2026-08-21",
                    strike=100,
                    capacity=5,
                ),
            ],
            "covered_call": [
                _candidate(
                    rank=1,
                    symbol="AAPL",
                    option_type="call",
                    expiration="2026-08-21",
                    strike=250,
                    capacity=1,
                )
            ],
            "combo_yield": [
                {
                    "rank": 1,
                    "symbol": "TSLA",
                    "priority": "P1",
                    "put_contract_symbol": "US.TSLA260821P300000",
                    "call_contract_symbol": "US.TSLA260918C400000",
                    "put_expiration": "2026-08-21",
                    "put_strike": 300,
                    "call_expiration": "2026-09-18",
                    "call_strike": 400,
                    "put_sell_reference": 3.45,
                    "call_buy_reference": 1.05,
                    "metrics": {"annualized_net_credit_yield": 0.154, "net_income": 620},
                    "strategy_group_id": "combo-candidate-secret",
                }
            ],
        },
        "rejections": {
            "top_categories": [
                {"category": "spread_too_wide", "count": 806, "sample_symbols": ["GOOGL"]}
            ]
        },
        "events": [{"event_type": "earnings_window", "symbol": "NVDA"}],
        "data_gaps": [{"scope": "position", "symbol": "PDD", "reason": "coverage_missing"}],
        "source_artifacts": ["/private/internal/run.json"],
    }


def _scheduled_context() -> dict:
    return {
        "trigger_kind": "scheduled",
        "scheduled_target_market": "10:00",
        "market_timezone": "America/New_York",
        "user_timezone": "Asia/Shanghai",
        "user_timezone_label": "北京",
    }


def _card_brief() -> dict:
    """Brief shape shared by the fixed-report card tests (no capacity blocks)."""
    brief = _brief()
    for item in brief["candidates"]["sell_put"]:
        item.pop("capacity", None)
    return brief


def _strategy_partial_data_gap(symbol: str, **overrides: object) -> dict:
    """``data_gaps`` entry for a strategy whose candidate evidence is partial."""
    row = {
        "scope": "strategy",
        "symbol": symbol,
        "strategy_family": "sell_put",
        "reason": "opening_candidate_strategy_partial_data",
        "severity": "warning",
        "actionable": False,
    }
    row.update(overrides)
    return row


def _nvda_candidate_action(**overrides: object) -> dict:
    """Delta/event ``action`` literal for the NVDA put candidate."""
    row = {
        "action_id": "action-nvda-put",
        "action_type": "open_candidate",
        "strategy_family": "sell_put",
        "symbol": "NVDA",
        "option_type": "put",
        "expiration": "2026-08-21",
        "strike": 100,
    }
    row.update(overrides)
    return row


def _msft_candidate_action(**overrides: object) -> dict:
    """Delta ``action`` literal for the MSFT put candidate."""
    row = {
        "action_type": "open_candidate",
        "strategy_family": "sell_put",
        "symbol": "MSFT",
        "expiration": "2026-08-21",
        "strike": 400,
        "option_type": "put",
    }
    row.update(overrides)
    return row


def _render_card(brief: dict, **kwargs: object) -> str:
    """Fixed-report card render against the shared scheduled context."""
    return render_fixed_report_card_markdown(
        brief,
        context=_scheduled_context(),
        **kwargs,
    )


def _assert_no_internal_leak(value: object) -> None:
    text = str(value)
    for forbidden in (
        "position_lot_id",
        "lot-put-secret",
        "strategy_group_id",
        "combo-secret",
        "leg_role",
        "revision",
        "run-render-secret",
        "LIVE",
        "READY",
        "BLOCKED",
        "PLANNING",
        "2026-07-20T",
        "US.MSFT",
        "US.NVDA",
        "US.PDD",
        "spread_too_wide",
        "806",
        "/private/internal",
    ):
        assert forbidden not in text


def test_full_renderer_is_compact_human_readable_and_allowlisted() -> None:
    brief = _brief()
    lifecycle = {"brief": brief, "diff": {}, "delivery_kind": "full"}
    view = build_daily_brief_user_view(
        brief,
        delivery_kind="full",
        context=_scheduled_context(),
    )
    message = render_daily_brief_lifecycle(lifecycle, context=_scheduled_context())

    assert message.startswith("# OM · 决策简报 · lx")
    assert "状态｜今日首次 · 10:00 批次" in message
    assert "市场｜美股" in message
    assert "数据｜美东 10:03 / 北京 22:03" in message
    assert "## CSP" in message
    assert "## 持仓" in message
    assert "汇总｜共 3 条，需处理 1 条，缺口摘要：2 条暂无法评估。" in message
    assert "## 资金" in message
    assert "MSFT｜08-21 $400 Put（策略排序 1）" in message
    assert "NVDA｜08-21 $100 Put（策略排序 2）" in message
    assert "AAPL｜08-21 $250 Call（策略排序 1）" in message
    assert "组合增强" not in message
    assert "TSLA" not in message
    assert message.count("暂无法评估") == 1
    assert "PDD" not in message
    assert "FUTU" not in message
    assert "MSFT 08-21 $400 Put｜按当前现金最多 2 手" in message
    assert "NVDA 08-21 $100 Put｜按当前现金最多 5 手" in message
    assert "多个候选共享同一现金额度，手数不能相加" in message
    assert_mobile_flat_markdown(message)
    _assert_no_internal_leak(message)
    _assert_no_internal_leak(view)


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown])
@pytest.mark.parametrize("populated_family", [None, "sell_put", "covered_call"])
@pytest.mark.parametrize("with_wheel", [False, True])
def test_fixed_report_always_shows_candidate_families(render, populated_family, with_wheel) -> None:
    brief = _brief()
    brief["candidates"] = {
        family: rows if family == populated_family else []
        for family, rows in brief["candidates"].items()
    }
    if with_wheel:
        brief["wheel_batches"] = [{
            "symbol": "3690.HK", "direction": "call", "shares_remaining": 500,
            "status": "ready", "reason_code": "no_candidate", "recommended_contracts": 0,
        }]

    message = render(brief, context=_scheduled_context())

    assert message.index("## CSP") < message.index("## CC") < message.index("## 持仓") < message.index("## 资金")
    assert "## 组合增强" not in message
    if with_wheel:
        assert message.index("## CC") < message.index("## Wheel") < message.index("## 持仓")
    for family, label in (("sell_put", "CSP"), ("covered_call", "CC")):
        assert (f"## {label}\n暂无合适合约" in message) == (family != populated_family)
    assert "本轮暂无符合条件的候选" not in message
    assert_mobile_flat_markdown(message)


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown])
@pytest.mark.parametrize("reason", [
    "strategy_step_failed", "opening_candidate_strategy_partial_data",
    "opening_candidate_snapshot_unavailable", "opening_candidate_snapshot_market_mismatch",
])
def test_fixed_report_empty_family_preserves_data_failure(render, reason) -> None:
    brief = _brief()
    brief["candidates"] = {}
    brief["data_gaps"] = [{"scope": "strategy", "strategy_family": "sell_put", "reason": reason}]

    message = render(brief, context=_scheduled_context())

    assert "候选数据不完整，暂无法评估" in message
    assert "## CC\n暂无合适合约" in message
    assert "## 组合增强" not in message


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown])
@pytest.mark.parametrize("family", ["sell_put", "covered_call"])
@pytest.mark.parametrize("contracts", [0, 1, 5, None])
def test_candidate_metrics_show_own_capacity(render, family, contracts) -> None:
    brief = _brief()
    candidate = brief["candidates"][family][0]
    candidate["capacity"] = {"contracts_available": contracts}
    brief["candidates"] = {family: [candidate]}
    # Summary capacity belongs to a different contract and must not be used.
    brief["capacity"] = {family: {"contracts_available": 999}}

    message = render(brief, context=_scheduled_context())
    prefix = "建议卖出限价 " if render is render_fixed_report_card_markdown else "指标｜"
    metric_line = next(line for line in message.splitlines() if line.startswith(prefix))

    expected = f"最多 {contracts} 手" if contracts is not None else "最多手数暂不可用"
    assert metric_line.endswith(expected)
    assert "最多 999 手" not in metric_line
    if contracts is None:
        assert "最多 0 手" not in metric_line
        candidate.pop("capacity")
        missing = render(brief, context=_scheduled_context())
        assert "最多手数暂不可用" in missing
    assert_mobile_flat_markdown(message)


@pytest.mark.parametrize("price_fields", [
    {"sell_limit": 0.83}, {}, {"sell_limit": None}, {"sell_limit": 0},
    {"sell_limit": "bad"}, {"sell_limit": float("nan")},
])
def test_csp_premium_uses_only_sealed_sell_limit(price_fields) -> None:
    brief = _brief()
    row = brief["candidates"]["sell_put"][0]
    row["metrics"] = {"bid": 0.76, "ask": 0.88, "mid": 0.82, "net_income": 62,
                      "period_net_return_on_cash_basis": 0.0062, **price_fields}
    brief["candidates"] = {"sell_put": [row]}
    original = deepcopy(brief)
    premium = "$0.83" if price_fields.get("sell_limit") == 0.83 else "—"

    view = build_daily_brief_user_view(brief)["candidates"][0]
    assert view["income_card"] == f"{premium} / 净权利金 $62.00/张"
    assert view["metric_fields"]["quote"] == f"建议卖出限价 {premium}"
    for render in (render_full_brief, render_fixed_report, render_fixed_report_card_markdown,
                   render_fixed_report_text, render_query_brief):
        message = render(brief)
        assert f"建议卖出限价 {premium}" in message
        assert "净权利金 $62.00/张" in message
        assert "持有期净收益 0.6%" in message
        assert "权利金 $0.82" not in message
    assert brief == original


def test_csp_without_limit_or_mid_keeps_bid_ask_as_market_quote() -> None:
    brief = _brief()
    row = brief["candidates"]["sell_put"][0]
    row["metrics"] = {"bid": 0.76, "ask": 0.88, "net_income": 62}
    brief["candidates"] = {"sell_put": [row]}

    view = build_daily_brief_user_view(brief)["candidates"][0]
    assert view["metric_fields"]["quote"] == "建议卖出限价 — · Bid/Ask $0.76/$0.88"
    assert view["income_card"] == "— / 净权利金 $62.00/张"


def test_fixed_report_renders_wheel_after_covered_call() -> None:
    brief = _brief()
    brief["wheel_batches"] = [
        {
            "position_lot_id": "stock-wheel-1",
            "symbol": "NVDA",
            "shares_remaining": 100,
            "status": "ready",
            "recommended_contracts": 1,
            "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
            "reason_code": "partial_data",
            "expiration": "2026-08-21",
            "strike": 110,
            "candidate_call_net_premium": 185,
            "projected_lifecycle_net_pnl_if_called": 1320,
            "projected_lifecycle_pnl_scope": "final_total_if_called",
        }
    ]

    message = render_fixed_report(
        brief, limits={"max_items_per_account": 0}, context=_scheduled_context(),
    )

    assert message.index("## CC") < message.index("## Wheel")
    assert "## 组合增强" not in message
    assert "NVDA｜覆盖待核实" in message
    assert "剩余股份｜100 股" in message
    assert "建议｜卖出 1 张 08-21 $110 Call" in message
    assert "最终全部叫走后预计总收益｜$1,320.00" in message
    assert "暂未形成推荐" not in message


def test_fixed_report_renders_wheel_put_branch() -> None:
    brief = _brief()
    brief["wheel_batches"] = [
        {
            "wheel_branch_id": "wheel-put-1",
            "direction": "put",
            "symbol": "NVDA",
            "remaining_contracts": 1,
            "principal_anchor": 10_500,
            "status": "ready",
            "recommended_contracts": 1,
            "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
            "reason_code": "partial_data",
            "expiration": "2026-08-21",
            "strike": 100,
            "candidate_put_net_premium": 185,
            "replenishment_cash_remainder": 684,
        }
    ]

    message = render_fixed_report(
        brief, limits={"max_items_per_account": 0}, context=_scheduled_context(),
    )

    assert "NVDA｜Wheel Put" in message
    assert "剩余轮转｜1 张" in message
    assert "本金锚｜$10,500.00" in message
    assert "建议｜卖出 1 张 08-21 $100 Put" in message
    assert "预计补仓后剩余现金｜$684.00" in message
    assert "暂未形成推荐" not in message


def _same_wheel_call_recommendations() -> dict:
    brief = _brief()
    brief.update(account="sy", positions=[], candidates={}, wheel_batches=[])
    for index in range(3):
        brief["wheel_batches"].append({
            "account": "sy", "symbol": "FUTU", "broker": "futu", "currency": "USD",
            "wheel_branch_id": f"call-{index}", "position_lot_id": f"stock-{index}",
            "direction": "call", "shares_remaining": 100,
            "assignment_price": 95 + index, "assigned_at_ms": 1000 + index,
            "has_final_candidate": True, "recommended_contracts": 1, "granted_contracts": 1,
            "status": "ready", "phase": "ready", "reason_codes": [],
            "coverage": {"status": "none", "target_shares": 100, "committed_shares": 0,
                         "reserved_shares": 0, "available_shares": 100, "reason_codes": []},
            "expiration": "2027-02-19", "strike": 110, "multiplier": 100,
            "sell_limit": 3.2, "quote_observed_at_utc": "2026-11-24T15:02:15.188698+00:00",
            "candidate_call_net_premium": 317.18,
            "annualized_net_premium_return": 0.184,
            "projected_lifecycle_net_pnl_if_called": 1747.12 + index,
            "projected_lifecycle_pnl_scope": "final_total_if_called",
        })
    brief["candidates"]["wheel"] = [
        {**row, "rank": index + 1} for index, row in enumerate(brief["wheel_batches"])
    ]
    return brief


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown,
                                     render_fixed_report_text, render_query_brief])
def test_same_wheel_call_recommendations_share_one_item(render) -> None:
    brief = _same_wheel_call_recommendations()
    original = deepcopy(brief)
    message = render(brief, context=_scheduled_context(),
                     limits={"max_total_items": 1, "max_candidates_per_strategy": 1})
    assert message.count("FUTU｜未覆盖") == 1
    assert "分支 call-" not in message
    assert "FUTU｜未覆盖 300 股" in message
    assert "建议｜卖出 3 张 02-19 $110 Call" in message
    assert "建议限价｜USD 3.2" in message
    assert "本轮预计净权利金｜$951.54（折算年化 18.4%）" in message
    assert "最终全部叫走后预计总收益｜$5,244.36" in message
    assert "最终全部叫走后预计总收益｜$5,244.36（" not in message
    assert "未展开" not in message
    assert brief == original


@pytest.mark.parametrize("field,value", [
    ("account", "lx"), ("symbol", "NVDA"), ("broker", "other"), ("currency", "HKD"),
    ("expiration", "2027-03-19"), ("strike", 115), ("sell_limit", 3.3), ("multiplier", 50),
    ("quote_observed_at_utc", "2026-11-24T15:03:15+00:00"), ("quote_update_time", "different"),
    ("projected_lifecycle_pnl_scope", "cumulative_after_this_call"),
    ("reason_codes", ["partial_data"]), ("candidate_call_net_premium", None),
    ("annualized_net_premium_return", 0.195),
    ("annualized_net_premium_return", None),
    ("annualized_net_premium_return", float("nan")),
    ("annualized_net_premium_return", True),
    ("projected_lifecycle_net_pnl_if_called", None), ("position_lot_id", "stock-0"),
])
def test_wheel_recommendation_group_preserves_distinctions(field, value) -> None:
    brief = _same_wheel_call_recommendations()
    brief["wheel_batches"] = brief["wheel_batches"][:2]
    brief["wheel_batches"][1][field] = value
    brief["candidates"] = {}
    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report",
        limits={"max_items_per_account": 0}, context=_scheduled_context())
    assert len(view["wheel_batches"]) == 2


def test_duplicate_wheel_branch_is_not_added_twice() -> None:
    brief = _same_wheel_call_recommendations()
    brief["wheel_batches"] = brief["wheel_batches"][:2]
    brief["wheel_batches"][1]["wheel_branch_id"] = "call-0"
    brief["candidates"] = {}
    message = render_fixed_report(brief, context=_scheduled_context())
    assert "批合计" not in message
    assert "建议｜卖出 1 张" in message
    assert "建议｜卖出 2 张" not in message


def test_wheel_grouping_compares_full_diagnostics_before_display_truncation():
    brief = _same_wheel_call_recommendations()
    brief["wheel_batches"] = brief["wheel_batches"][:2]
    brief["candidates"] = {}
    for index, row in enumerate(brief["wheel_batches"]):
        row["candidate_diagnostics"] = [{"outcome": "unavailable", "reason_code": f"missing-{n}",
            "expiration": "2027-02-19", "contract_count": 1} for n in range(4)] + [
            {"outcome": "unavailable", "reason_code": f"distinct-{index}", "expiration": "2027-02-19", "contract_count": 1}]
    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report",
        limits={"max_items_per_account": 0}, context=_scheduled_context())
    assert len(view["wheel_batches"]) == 2


def test_wheel_quote_gap_survives_settlement_reason_and_card_budget():
    brief = _brief()
    brief["wheel_batches"] = [{"symbol": "NVDA", "direction": "call", "wheel_branch_id": "waiting",
        "recommended_contracts": 0, "reason_code": "option_close_settlement_pending",
        "candidate_evidence_reason": "partial_data", "candidate_diagnostics": [
            *[{"outcome": "ineligible", "reason_code": "option_no_current_bid",
               "expiration": f"2026-12-{day}", "contract_count": 1} for day in range(20, 25)],
            {"outcome": "unavailable", "reason_code": "option_ask_missing_or_invalid",
             "expiration": "2026-12-30", "contract_count": 1}]}]
    rendered = render_fixed_report(brief, limits={"max_total_items": 1}, context=_scheduled_context())
    assert "部分合约无法评估" in rendered
    assert "2026-12-30" not in rendered


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown, render_fixed_report_text])
@pytest.mark.parametrize("overflow", [False, True])
def test_hidden_wheel_card_retains_missing_record_and_overflow_notices(render, overflow):
    brief = _brief()
    brief["wheel_batches"] = [{"symbol": "NVDA", "direction": "call", "wheel_branch_id": "waiting",
        "recommended_contracts": 0, "reason_code": "option_close_settlement_pending",
        "candidate_evidence_reason": "partial_data", "candidate_diagnostics": [
            {"outcome": "unavailable", "reason_code": "option_ask_missing_or_invalid",
             "expiration": f"2026-12-{day}", "contract_count": 1} for day in range(20, 25)
        ] if overflow else []}]
    limits = {"max_total_items": 1}
    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report", limits=limits,
                                      context=_scheduled_context())
    assert not view["wheel_batches"]
    message = render(brief, limits=limits, context=_scheduled_context())
    assert "部分合约无法评估" in message
    assert "项诊断" not in message
    assert "详见扫描快照" not in message


def test_wheel_recommendation_alert_groups_only_selected_branches() -> None:
    brief = _same_wheel_call_recommendations()
    identities = []
    brief["candidate_index"] = []
    for row in brief["wheel_batches"]:
        identity = build_daily_brief_candidate_identity(account="sy", market="US", symbol="FUTU",
            strategy_family="wheel", wheel_branch_id=row["wheel_branch_id"])
        identities.append(identity)
        brief["candidate_index"].append({"identity": identity, "symbol": "FUTU",
            "strategy_family": "wheel", "representative": row, "contract_count": 1})
    for render in (render_candidate_alert, render_candidate_alert_card_markdown, render_candidate_alert_text):
        message = render(brief, identities[:2], context=_scheduled_context())
        assert message.count("FUTU｜未覆盖") == 1
        assert "FUTU｜未覆盖 200 股" in message
        assert "建议｜卖出 2 张" in message
        assert "本轮预计净权利金｜$634.36（折算年化 18.4%）" in message
        assert "最终全部叫走后预计总收益｜$3,495.24" in message


def test_wheel_recommendation_group_retains_member_ids() -> None:
    brief = _same_wheel_call_recommendations()
    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report", context=_scheduled_context())
    assert view["wheel_batches"][0]["display_branch_ids"] == ["call-0", "call-1", "call-2"]


def _hk_assigned_wheel_brief() -> dict:
    brief = _brief()
    brief["market"] = "HK"
    brief["candidates"] = {}
    brief["positions"] = []
    brief["wheel_batches"] = []
    for index, price in enumerate((77.5, 77.5, 77.5, 75, 80), start=1):
        brief["wheel_batches"].append({
            "account": "lx",
            "wheel_branch_id": f"meituan-{index:08d}",
            "direction": "call",
            "symbol": "3690.HK",
            "broker": "富途",
            "currency": "HKD",
            "assignment_price": price,
            "assigned_at_ms": 1_000 if price == 77.5 else index * 1_000,
            "shares_remaining": 500,
            "has_final_candidate": False,
            "recommended_contracts": 0,
            "status": "linkage_unresolved",
            "reason_codes": ["linkage_unresolved"],
            "coverage": {
                "status": "unavailable",
                "target_shares": 500,
                "committed_shares": 0,
                "reserved_shares": 0,
                "available_shares": 500,
                "reason_codes": ["linkage_unresolved"],
            },
        })
    brief["wheel_batches"].append({
        **brief["wheel_batches"][0],
        "wheel_branch_id": "tencent-00000001",
        "symbol": "0700.HK",
        "shares_remaining": 100,
        "coverage": {
            "status": "full", "target_shares": 100,
            "committed_shares": 100, "reserved_shares": 0,
            "available_shares": 0, "reason_codes": [],
        },
        "status": "ready", "reason_codes": [],
    })
    return brief


def test_fixed_report_groups_same_assignment_without_hiding_warning() -> None:
    brief = _hk_assigned_wheel_brief()
    for blocked in (False, True):
        current = deepcopy(brief)
        if blocked:
            current["actionability"] = current["status"] = "blocked"
        view = build_daily_brief_user_view(
            current, delivery_kind="fixed_report", limits={"max_items_per_account": 0},
            context=_scheduled_context(),
        )
        wheel = view["wheel_batches"]
        assert len(wheel) == (3 if blocked else 4)
        assert sum("3690.HK" in item["title"] for item in wheel) == 3
        if not blocked:
            assert any("0700.HK" in item["title"] for item in wheel)
        grouped = next(item for item in wheel if len(item["display_branch_ids"]) == 3)
        assert len(grouped["display_branch_ids"]) == 3
        assert "1,500 股" in " ".join(grouped["details"])
        assert "成交归属待人工确认" in " ".join(grouped["details"])
        assert "分支合计剩余：1,500 股" in grouped["details"]
        assert "可开数量以账户容量检查为准" not in " ".join(grouped["details"])
        assert all(f"{index:08d}" not in " ".join(grouped["details"]) for index in (1, 2, 3))
        for render in (render_fixed_report, render_fixed_report_card_markdown):
            message = render(current, limits={"max_items_per_account": 0}, context=_scheduled_context())
            assert "77.5P" not in message
            assert "1,500 股" in message
            assert "成交归属待人工确认" in message
    full = build_daily_brief_user_view(
        brief, delivery_kind="full", limits={"max_items_per_account": 0}, context=_scheduled_context(),
    )
    assert len(full["wheel_batches"]) == 6
    for row in brief["wheel_batches"][:3]:
        row["reason_codes"] = ["no_candidate"]
    grouped = next(item for item in build_daily_brief_user_view(
        brief, delivery_kind="fixed_report", limits={"max_items_per_account": 0},
        context=_scheduled_context(),
    )["wheel_batches"] if len(item["display_branch_ids"]) == 3)
    assert "成交归属待人工确认" in " ".join(grouped["details"])


@pytest.mark.parametrize("change", ("missing", "warning", "candidate", "quantity", "malformed"))
def test_fixed_report_keeps_unsafe_assignment_batches_separate(change: str) -> None:
    brief = _hk_assigned_wheel_brief()
    row = brief["wheel_batches"][1]
    if change == "missing":
        row.pop("assigned_at_ms")
    elif change == "warning":
        row["coverage"]["reason_codes"].append("coverage_quantity_unavailable")
    elif change == "candidate":
        row["has_final_candidate"] = True
    elif change == "malformed":
        row["reason_codes"] = [{"bad": "shape"}]
    else:
        row["coverage"]["available_shares"] = None
    view = build_daily_brief_user_view(
        brief, delivery_kind="fixed_report", limits={"max_items_per_account": 0},
        context=_scheduled_context(),
    )
    assert len(view["wheel_batches"]) == 6
    if change == "malformed":
        message = render_fixed_report(brief, context=_scheduled_context())
        assert "状态原因待核实" in message
        assert "bad" not in message


def test_candidate_alert_renders_only_selected_wheel_branch() -> None:
    brief = _brief()
    brief["wheel_batches"] = [
        {
            "wheel_branch_id": "stock-call-1",
            "position_lot_id": "stock-call-1",
            "direction": "call",
            "symbol": "NVDA",
            "shares_remaining": 100,
            "status": "ready",
            "recommended_contracts": 1,
            "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
            "expiration": "2026-08-21",
            "strike": 110,
        },
        {
            "wheel_branch_id": "wheel-put-1",
            "direction": "put",
            "symbol": "NVDA",
            "remaining_contracts": 1,
            "status": "ready",
            "recommended_contracts": 1,
            "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
            "expiration": "2026-08-21",
            "strike": 100,
        },
    ]
    identity = build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="wheel",
        wheel_branch_id="wheel-put-1",
    )
    brief["candidate_index"] = [
        {
            "identity": identity,
            "symbol": "NVDA",
            "strategy_family": "wheel",
            "representative": {
                "wheel_branch_id": "wheel-put-1",
                "direction": "put",
            },
            "contract_count": 1,
        }
    ]

    for message in (
        render_candidate_alert(brief, [identity], context=_scheduled_context()),
        render_candidate_alert_text(brief, [identity], context=_scheduled_context()),
        render_candidate_alert_card_markdown(
            brief,
            [identity],
            context=_scheduled_context(),
        ),
    ):
        assert "NVDA｜Wheel Put" in message
        assert "NVDA｜覆盖待核实" not in message


@pytest.mark.parametrize("reason,detail", [
    ("no_expirations", "本轮未发现可用到期日"),
    ("no_contract_rows", "本轮未找到可扫描合约"),
    ("no_feasible_strikes", "本轮无可行开仓行权价"),
])
def test_success_empty_warning_is_embedded_without_failure_wording(reason: str, detail: str) -> None:
    brief = _brief()
    brief["status"] = "degraded"
    brief["data_gaps"].append(
        {
            "scope": "strategy",
            "symbol": "NVDA",
            "strategy_family": "sell_put",
            "outcome": "success_empty",
            "reason": reason,
            "severity": "warning",
            "actionable": False,
        }
    )

    view = build_daily_brief_user_view(
        brief,
        delivery_kind="full",
        context=_scheduled_context(),
    )
    message = render_daily_brief_lifecycle(
        {"brief": brief, "diff": {}, "delivery_kind": "full"},
        context=_scheduled_context(),
    )

    reminder = (
        f"NVDA CSP：{detail}，"
        "已按零候选完成（非操作建议）"
    )
    assert reminder not in view["reminders"]
    assert reminder.replace("：", "｜") not in message
    assert "数据异常" not in message
    assert "获取失败" not in message
    assert "扫描失败" not in message


def test_status_projection_mismatch_renders_only_a_local_reminder() -> None:
    brief = _brief()
    brief["status"] = "degraded"
    brief["data_gaps"].append(
        {
            "scope": "strategy",
            "symbol": "NVDA",
            "strategy_family": "sell_put",
            "reason": "strategy_status_projection_mismatch",
            "severity": "warning",
            "actionable": False,
        }
    )

    message = render_daily_brief_lifecycle(
        {"brief": brief, "diff": {}, "delivery_kind": "full"},
        context=_scheduled_context(),
    )

    assert (
        "NVDA CSP｜局部告警证据不一致，"
        "已忽略该提示（不影响其他可靠结果）"
    ) not in message
    assert "数据异常" not in message


def test_hk_actionable_close_renders_price_locked_profit_and_remaining_yield() -> None:
    brief = _brief()
    brief["market"] = "HK"
    brief["positions"] = [
        {
            "symbol": "3690.HK",
            "strategy_family": "sell_put",
            "expiration": "2026-08-28",
            "strike": 65,
            "option_type": "put",
            "recommendation_state": "close",
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "metrics": {
                "ask": 0.52,
                "estimated_pnl_if_close_net": 474.5,
                "net_capture_ratio": 0.93,
                "capital_basis": 6500,
                "remaining_max_annualized_return": 0.08,
            },
        }
    ]
    brief["candidates"] = {"sell_put": [], "covered_call": [], "combo_yield": []}

    message = render_full_brief(brief)

    assert "3690.HK｜CSP｜08-28 HK$65 Put｜建议平仓" in message
    assert (
        "参考｜买回参考价 HK$0.52（ask） · 预计锁定收益 HK$474.50 · "
        "净兑现比例 93.0% · 剩余最高年化 8.0% · Put 担保资金代理 HK$6,500.00"
        in message
    )

    brief["market"] = "US"
    brief["positions"][0]["symbol"] = "NVDA"
    us_message = render_full_brief(brief)
    assert (
        "买回参考价 $0.52（ask） · 预计锁定收益 $474.50 · "
        "净兑现比例 93.0%"
        in us_message
    )


def test_strict_close_uses_one_action_label_for_every_close_state() -> None:
    brief = _brief()
    brief["positions"] = [
        {
            "symbol": symbol,
            "strategy_family": "sell_put",
            "recommendation_state": "close",
            "notification_eligible": True,
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "metrics": deepcopy(brief["positions"][0]["metrics"]),
        }
        for symbol in ("A", "B", "C", "D", "E", "F")
    ]
    brief["candidates"] = {"sell_put": [], "covered_call": [], "combo_yield": []}

    message = render_full_brief(
        brief,
        limits={"max_close_items": 10},
    )

    for symbol in ("A", "B", "C", "D", "E", "F"):
        assert f"{symbol}｜CSP｜建议平仓" in message
    assert "汇总｜共 6 条，需处理 6 条。" in message


def test_close_details_use_signed_pnl_and_degrade_without_inventing_values() -> None:
    brief = _brief()
    brief["market"] = "HK"
    brief["positions"] = [
        {
            "symbol": "LOSS.HK",
            "strategy_family": "sell_put",
            "expiration": "2026-08-28",
            "strike": 50,
            "option_type": "put",
            "recommendation_state": "close",
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "notification_eligible": True,
            "metrics": {
                **brief["positions"][0]["metrics"],
                "estimated_pnl_if_close_net": -125.5,
            },
        },
        {
            "symbol": "PARTIAL.HK",
            "strategy_family": "sell_put",
            "expiration": "2026-08-28",
            "strike": 55,
            "option_type": "put",
            "recommendation_state": "close",
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "notification_eligible": True,
            "metrics": {
                **brief["positions"][0]["metrics"],
                "ask": 0.3,
                "estimated_pnl_if_close_net": "nan",
                "remaining_term_ratio": "invalid",
            },
        },
        {
            "symbol": "HOLD.HK",
            "strategy_family": "sell_put",
            "recommendation_state": "hold",
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "metrics": {"ask": 88, "realized_if_close": 9999},
        },
        {
            "symbol": "GAP.HK",
            "strategy_family": "sell_put",
            "recommendation_state": "not_evaluable",
            "evaluation_status": "not_evaluable",
            "quote_status": "quote_unusable",
            "metrics": {"ask": 77, "realized_if_close": 8888},
        },
    ]
    brief["candidates"] = {"sell_put": [], "covered_call": [], "combo_yield": []}

    message = render_full_brief(brief)

    assert "预计平仓损益 -HK$125.50" in message
    assert "PARTIAL.HK｜CSP｜08-28 HK$55 Put｜建议平仓" in message
    assert "买回参考价 HK$0.30（ask）" in message
    assert "nan" not in message.lower()
    assert "invalid" not in message.lower()
    assert "HK$88.00" not in message
    assert "HK$9,999.00" not in message
    assert "HOLD.HK" not in message
    assert "GAP.HK" not in message
    assert "HK$77.00" not in message
    assert "HK$8,888.00" not in message


def test_strict_close_position_is_independent_from_new_combo_candidates() -> None:
    brief = _brief()
    brief["candidates"]["combo_yield"] = []
    message = render_full_brief(brief)

    assert "TSLA · 组合增强" not in message
    assert "NVDA｜CSP" in message
    assert "PDD" not in message
    assert "combo-pdd-secret" not in message
    assert "funding_put" not in message


def test_blocked_renderer_is_short_safe_and_has_no_candidate_snapshot() -> None:
    brief = _brief()
    brief["actionability"] = "blocked"
    brief["status"] = "blocked"
    brief["wheel_batches"] = [{
        "symbol": "UNSAFE", "recommended_contracts": 1,
            "sell_limit": 2.1, "quote_observed_at_utc": "2026-07-31T14:00:00Z",
        "reason_codes": ["multiplier_unproven"],
    }]
    assert "UNSAFE" not in render_fixed_report_card_markdown(brief)
    message = render_daily_brief_lifecycle(
        {"brief": brief, "diff": {"changes": [{"change_type": "blocked"}]}, "delivery_kind": "full"},
        context=_scheduled_context(),
    )

    assert message.startswith("# OM · 决策简报 · lx")
    assert "状态｜数据异常 · 10:00 批次" in message
    assert "结论｜本轮行情覆盖不足，暂时无法形成可靠决策。" in message
    assert "后续｜系统将在后续批次自动重新评估。" in message
    assert "## CSP" not in message
    assert "UNSAFE" not in message
    assert "## 持仓" not in message
    assert "MSFT" not in message
    _assert_no_internal_leak(message)


def test_delta_and_recovery_add_change_banner_but_keep_current_snapshot() -> None:
    brief = _brief()
    delta = render_daily_brief_lifecycle(
        {
            "brief": brief,
            "delivery_kind": "delta",
            "diff": {
                "changes": [
                    {
                        "change_type": "candidate_added",
                        "action": _msft_candidate_action(position_lot_id="secret-in-diff"),
                    },
                    {
                        "change_type": "candidate_capacity_changed",
                        "before": 1,
                        "after": 2,
                        "action": _msft_candidate_action(),
                    },
                ]
            },
        },
        context=_scheduled_context(),
    )
    assert "状态｜盘中更新 · 10:00 批次" in delta
    assert "较上一轮：新增 1 个 CSP 候选" in delta
    assert "MSFT 08-21 $400 Put 条件容量 1 → 2 手" in delta
    assert "MSFT｜08-21 $400 Put（策略排序 1）" in delta
    assert "secret-in-diff" not in delta

    recovery = render_daily_brief_lifecycle(
        {
            "brief": brief,
            "delivery_kind": "delta",
            "diff": {"changes": [{"change_type": "recovered"}]},
        },
        context=_scheduled_context(),
    )
    assert "状态｜数据已恢复 · 10:00 批次" in recovery
    assert "数据已恢复，以下为当前结果。" in recovery
    assert "MSFT｜08-21 $400 Put（策略排序 1）" in recovery


def test_old_candidate_diff_vocabulary_is_not_mislabeled_as_position_change() -> None:
    message = render_daily_brief_lifecycle(
        {
            "brief": _brief(),
            "delivery_kind": "delta",
            "diff": {
                "changes": [
                    {
                        "change_type": "action_added",
                        "action": {
                            "action_type": "open_candidate",
                            "strategy_family": "sell_put",
                            "symbol": "MSFT",
                        },
                    },
                    {
                        "change_type": "blocked",
                        "action": {
                            "action_type": "resolve_data_blocker",
                            "symbol": "ACCOUNT",
                        },
                    },
                ]
            },
        }
    )

    assert "新增 1 个 CSP 候选" in message
    assert "持仓建议已变化" not in message


def test_position_statuses_use_safe_allowlisted_fallbacks() -> None:
    brief = _brief()
    brief["positions"] = [
        {"symbol": "A", "strategy_family": "sell_put", "quote_status": "coverage_missing"},
        {"symbol": "B", "strategy_family": "sell_put", "quote_status": "unavailable"},
        {"symbol": "C", "strategy_family": "sell_put", "quote_status": "future_state"},
        {
            "symbol": "D",
            "strategy_family": "sell_put",
            "quote_status": "priced",
            "evaluation_status": "evaluable",
            "recommendation_state": "hold",
        },
    ]
    message = render_full_brief(brief)

    assert message.count("暂无法评估") == 1
    assert "继续观察" not in message
    assert "**A｜CSP" not in message
    assert "**B｜CSP" not in message
    assert "**C｜CSP" not in message
    assert "**D｜CSP" not in message
    assert "汇总｜共 4 条 · 暂无操作建议，普通持有 1 条，缺口摘要：3 条暂无法评估。" in message
    assert "持仓未展开" not in message
    assert "future_state" not in message


def test_malformed_fields_and_unknown_enums_do_not_echo_raw_values() -> None:
    brief = _brief()
    brief["market"] = "FUTURE_MARKET"
    brief["status"] = "FUTURE_STATE"
    brief["actionability"] = "FUTURE_ACTIONABILITY"
    brief["data_as_of_utc"] = "RAW_BAD_TIME"
    brief["candidates"] = {
        "sell_put": [
            {
                "rank": 1,
                "symbol": "TCOM",
                "option_type": "FUTURE_OPTION",
                "expiration": "RAW_BAD_EXPIRY",
                "strike": "RAW_BAD_STRIKE",
                "contract_symbol": "US.TCOM260821P40000",
            }
        ],
        "covered_call": [],
        "combo_yield": [],
    }
    message = render_full_brief(brief)

    assert message.startswith("# OM · 决策简报 · lx")
    assert "市场｜市场" in message
    assert "数据｜数据时间未知" in message
    assert "TCOM｜合约信息不完整（策略排序 1）" in message
    for raw in (
        "FUTURE_MARKET",
        "FUTURE_STATE",
        "FUTURE_ACTIONABILITY",
        "RAW_BAD_TIME",
        "RAW_BAD_EXPIRY",
        "RAW_BAD_STRIKE",
        "US.TCOM260821P40000",
    ):
        assert raw not in message


def test_manual_trigger_omits_scheduled_batch_and_planning_is_plain_language() -> None:
    brief = _brief()
    brief["actionability"] = "planning_only"
    message = render_full_brief(
        brief,
        context={
            **_scheduled_context(),
            "trigger_kind": "force",
        },
    )

    assert "状态｜手动触发" in message
    assert "10:00 批次" not in message
    assert "当前已不在可执行时段，仅供规划参考。" in message
    assert "PLANNING" not in message


def test_renderer_honors_section_limits() -> None:
    brief = _brief()
    brief["positions"] = [
        {
            "symbol": f"P{i}",
            "strategy_family": "sell_put",
            "quote_status": "priced",
            "evaluation_status": "evaluable",
            "recommendation_state": "close",
            "notification_eligible": True,
            "metrics": {**brief["positions"][0]["metrics"], "remaining_max_annualized_return": i / 1000},
        }
        for i in range(8)
    ]
    brief["candidates"] = {
        "sell_put": [
            _candidate(
                rank=i + 1,
                symbol=f"C{i}",
                option_type="put",
                expiration="2026-08-21",
                strike=100 + i,
                capacity=1,
            )
            for i in range(20)
        ],
        "covered_call": [],
        "combo_yield": [],
    }

    message = render_full_brief(
        brief,
        limits={
            "max_close_items": 2,
            "max_actions_per_priority": 1,
            "max_candidates_per_strategy": 7,
            "max_rejection_reasons": 999,
        },
    )

    assert "P0｜" in message
    assert "P1｜" in message
    assert "P2｜" not in message
    assert "汇总｜共 8 条，需处理 8 条，本消息展示 2 条。" in message
    assert "持仓未展开" not in message
    assert "C0｜" in message and "C6｜" in message
    assert "C7｜" not in message
    assert "展示范围｜CSP 本轮 20 个候选，入选 7 个，另有 13 个未展开" in message

    # Retired mixed limits cannot consume independent section or opening quotas.
    default_view = build_daily_brief_user_view(brief, limits={"max_actions_per_priority": 1})
    assert len(default_view["positions"]) == 5
    assert len(default_view["candidates"]) == 3

    candidate_brief = {**brief, "positions": []}
    message = render_full_brief(
        candidate_brief,
        limits={"max_items_per_account": 7, "max_candidates_per_strategy": 7},
    )
    assert "C6｜" in message
    assert "C7｜" not in message
    assert "展示范围｜CSP 本轮 20 个候选，入选 7 个，另有 13 个未展开" in message
    assert "C6 08-21 $106 Put｜按当前现金最多 1 手" in message
    assert "C7 08-21 $107 Put｜按当前现金最多 1 手" not in message


def _budget_brief(*, candidate_counts: tuple[int, int], position_count: int) -> dict:
    brief = _brief()
    brief["positions"] = [
        {
            "symbol": f"P{i}",
            "strategy_family": "sell_put",
            "expiration": "2026-08-21",
            "strike": 100 + i,
            "option_type": "put",
            "position_lot_id": f"budget-lot-{i}",
            "quote_status": "priced",
            "evaluation_status": "evaluable",
            "recommendation_state": "close",
            "notification_eligible": True,
            "metrics": {
                "capital_basis": 10000,
                "remaining_max_annualized_return": i / 1000,
                "net_capture_ratio": 0.95,
            },
        }
        for i in range(position_count)
    ]
    brief["candidates"] = {
        family: [
            _candidate(
                rank=i + 1,
                symbol=f"{prefix}{i}",
                option_type=option_type,
                expiration="2026-08-21",
                strike=100 + i,
                capacity=1,
            )
            for i in range(count)
        ]
        for family, option_type, prefix, count in (
            ("sell_put", "put", "C", candidate_counts[0]),
            ("covered_call", "call", "D", candidate_counts[1]),
        )
    }
    return brief


def test_daily_brief_shares_42_item_budget_with_positions_first() -> None:
    brief = _budget_brief(candidate_counts=(20, 5), position_count=25)
    diff = {
        "changes": [
            {"change_type": "action_added", "action": {**row, "action_type": "close_position"}}
            for row in brief["positions"]
        ]
    }
    limits = {"max_close_items": 0, "max_candidates_per_strategy": 20}

    view = build_daily_brief_user_view(brief, diff=diff, limits=limits)
    blocks = render_fixed_report_card_blocks(brief, diff=diff, limits=limits)
    cards = [block for block in blocks if re.match(r"\*\*(?:[CD]\d+｜|\d+｜P\d+)", block)]

    assert len(cards) <= 40
    assert len(cards) == len(view["positions"]) + len(view["candidates"]) == 40
    assert [row["title"].split(" · ")[0] for row in view["positions"]] == [
        f"P{i}" for i in range(25)
    ]
    assert [row["symbol"] for row in view["candidates"]] == [
        *[symbol for i in range(5) for symbol in (f"C{i}", f"D{i}")],
        *[f"C{i}" for i in range(5, 10)],
    ]
    assert view["candidate_omissions"] == ["CSP 本轮 20 个候选，入选 10 个，另有 10 个未展开"]
    assert "展示范围｜CSP 本轮 20 个候选，入选 10 个，另有 10 个未展开" in blocks
    assert "汇总｜共 25 条，需处理 25 条。" in "\n".join(blocks)


@pytest.mark.parametrize(
    ("render", "csp_heading", "wheel_heading"),
    [
        (render_fixed_report, "## CSP", "## Wheel"),
        (render_fixed_report_card_markdown, "## CSP", "## Wheel"),
        (render_fixed_report_text, "【CSP】", "【Wheel】"),
    ],
)
def test_candidate_omission_note_sits_after_its_family_cards(
    render, csp_heading: str, wheel_heading: str,
) -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {
        "sell_put": [
            _candidate(
                rank=i + 1,
                symbol=f"C{i}",
                option_type="put",
                expiration="2026-08-21",
                strike=100 + i,
                capacity=1,
            )
            for i in range(14)
        ],
        "covered_call": [],
        "combo_yield": [],
        "wheel": [],
    }
    brief["wheel_batches"] = [{
        "wheel_branch_id": "wheel-0",
        "symbol": "W0",
        "direction": "call",
        "shares_remaining": 100,
        "recommended_contracts": 0,
        "status": "ready",
        "reason_code": "no_candidate",
        "coverage": {
            "status": "full",
            "target_shares": 100,
            "committed_shares": 100,
            "reserved_shares": 0,
            "available_shares": 0,
        },
    }]

    message = render(
        brief,
        context=_scheduled_context(),
        limits={"max_candidates_per_strategy": 3},
    )

    note = "展示范围｜CSP 本轮 14 个候选，入选 3 个，另有 11 个未展开"
    assert message.count(note) == 1
    assert "开仓分区上限" not in message
    assert (
        message.index("C0｜")
        < message.index("C2｜")
        < message.index(note)
        < message.index(wheel_heading)
    )


@pytest.mark.parametrize(
    ("render", "wheel_heading"),
    [
        (render_fixed_report, "## Wheel"),
        (render_fixed_report_card_markdown, "## Wheel"),
        (render_fixed_report_text, "【Wheel】"),
    ],
)
def test_wheel_omission_note_follows_wheel_section(render, wheel_heading: str) -> None:
    brief = _brief()
    brief["positions"] = [
        {
            "symbol": f"P{i}",
            "position_lot_id": f"close-{i}",
            "strategy_family": "sell_put",
            "expiration": "2026-08-21",
            "strike": 100,
            "option_type": "put",
            "quote_status": "priced",
            "evaluation_status": "evaluable",
            "recommendation_state": "close",
            "notification_eligible": True,
            "metrics": {
                "remaining_max_annualized_return": i / 1000,
                "net_capture_ratio": 0.9,
                "ask": 0.1,
                "capital_basis": 10000,
            },
        }
        for i in range(4)
    ]
    brief["actions"] = []
    brief["candidates"] = {}
    brief["wheel_batches"] = [
        {
            "wheel_branch_id": f"wheel-{i}",
            "symbol": f"W{i}",
            "direction": "call",
            "shares_remaining": 100,
            "recommended_contracts": 1,
            "status": "ready",
            "reason_code": "no_candidate",
            "coverage": {
                "status": "full",
                "target_shares": 100,
                "committed_shares": 100,
                "reserved_shares": 0,
                "available_shares": 0,
            },
        }
        for i in range(3)
    ]

    note = "展示范围｜Wheel 本轮 3 个候选，入选 1 个，另有 2 个未展开"
    message = render(
        brief,
        context=_scheduled_context(),
        limits={"max_total_items": 5},
    )

    assert message.count(note) == 1
    assert message.index(wheel_heading) < message.index(note)

    no_section_note = "展示范围｜Wheel 本轮 3 个候选，入选 0 个，另有 3 个未展开"
    message = render(
        brief,
        context=_scheduled_context(),
        limits={"max_total_items": 4},
    )

    assert message.count(no_section_note) == 1
    assert wheel_heading not in message


def test_changed_items_keep_priority_within_section_and_total_limits() -> None:
    brief = _budget_brief(candidate_counts=(30, 30), position_count=30)
    changes = [
        {"change_type": "action_added", "action": {**row, "action_type": "close_position"}}
        for row in brief["positions"][5:]
    ]
    changes.extend(
        {
            "change_type": "candidate_added",
            "action": {**row, "action_type": "open_candidate", "strategy_family": family},
        }
        for family, rows in brief["candidates"].items()
        for row in rows[5:]
    )
    diff = {"changes": changes}
    limits = {"max_close_items": 0, "max_candidates_per_strategy": 20}

    view = build_daily_brief_user_view(brief, diff=diff, limits=limits)
    blocks = render_fixed_report_card_blocks(brief, diff=diff, limits=limits)
    cards = [block for block in blocks if re.match(r"\*\*(?:[CD]\d+｜|\d+｜P\d+)", block)]

    assert len(cards) == len(view["positions"]) + len(view["candidates"]) == 40
    # Diff membership changes the banner, never the sealed economic/rank order.
    assert [row["title"].split(" · ")[0] for row in view["positions"]] == [
        f"P{i}" for i in range(30)
    ]
    assert [row["symbol"] for row in view["candidates"]] == [
        symbol for i in range(5) for symbol in (f"C{i}", f"D{i}")
    ]
    assert view["candidate_omissions"] == [
        "CSP 本轮 30 个候选，入选 5 个，另有 25 个未展开",
        "CC 本轮 30 个候选，入选 5 个，另有 25 个未展开",
    ]
    assert "展示范围｜CSP 本轮 30 个候选，入选 5 个，另有 25 个未展开" in blocks
    assert "展示范围｜CC 本轮 30 个候选，入选 5 个，另有 25 个未展开" in blocks
    assert "汇总｜共 30 条，需处理 30 条。" in "\n".join(blocks)
    unchanged_view = build_daily_brief_user_view(brief, limits=limits)
    assert view["positions"] == unchanged_view["positions"]
    assert view["candidates"] == unchanged_view["candidates"]


def test_changed_items_precede_unchanged_items_when_both_fit() -> None:
    brief = _budget_brief(candidate_counts=(4, 0), position_count=4)
    diff = {
        "changes": [
            {
                "change_type": "action_added",
                "action": {**brief["positions"][2], "action_type": "close_position"},
            },
            {
                "change_type": "candidate_added",
                "action": {
                    **brief["candidates"]["sell_put"][2],
                    "action_type": "open_candidate",
                    "strategy_family": "sell_put",
                },
            },
        ]
    }

    view = build_daily_brief_user_view(
        brief, diff=diff, limits={"max_items_per_account": 7},
    )

    # Preserve the test name for cross-module callers; changed facts no longer gain priority.
    assert [row["title"].split(" · ")[0] for row in view["positions"]] == ["P0", "P1", "P2", "P3"]
    assert [row["symbol"] for row in view["candidates"]] == ["C0", "C1", "C2"]
    assert view["candidate_omissions"] == ["CSP 本轮 4 个候选，入选 3 个，另有 1 个未展开"]
    unchanged_view = build_daily_brief_user_view(brief, limits={"max_items_per_account": 7})
    assert view["positions"] == unchanged_view["positions"]
    assert view["candidates"] == unchanged_view["candidates"]


def test_material_candidates_respect_limit_and_keep_funds_in_sync() -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {
        "sell_put": [
            _candidate(
                rank=i + 1,
                symbol=f"C{i}",
                option_type="put",
                expiration="2026-08-21",
                strike=100 + i,
                capacity=i + 1,
            )
            for i in range(4)
        ],
        "covered_call": [],
        "combo_yield": [],
    }
    diff = {
        "changes": [
            {
                "change_type": "candidate_added",
                "action": {
                    "action_type": "open_candidate",
                    "strategy_family": "sell_put",
                    "symbol": symbol,
                    "option_type": "put",
                    "expiration": "2026-08-21",
                    "strike": strike,
                },
            }
            for symbol, strike in (("C2", 102), ("C3", 103))
        ]
    }

    message = render_delta_brief(
        brief,
        diff,
        limits={"max_total_items": 1},
    )

    assert "C0｜08-21 $100 Put（策略排序 1）" in message
    assert "C2｜" not in message
    assert "C3｜08-21 $103 Put（策略排序 4）" not in message
    assert "展示范围｜CSP 本轮 4 个候选，入选 1 个，另有 3 个未展开" in message
    assert "C0 08-21 $100 Put｜按当前现金最多 1 手" in message
    assert "C3 08-21 $103 Put｜按当前现金最多 4 手" not in message
    assert "C2 08-21 $102 Put｜按当前现金最多 3 手" not in message


def test_invalidated_candidate_banner_keeps_removed_contract_identifiable() -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {"sell_put": [], "covered_call": [], "combo_yield": []}
    diff = {
        "changes": [
            {
                "change_type": "candidate_invalidated",
                "action": {
                    "action_type": "open_candidate",
                    "strategy_family": "sell_put",
                    "symbol": "TCOM",
                    "option_type": "put",
                    "expiration": "2026-08-21",
                    "strike": 40,
                    "contract_symbol": "US.TCOM260821P40000",
                },
            }
        ]
    }

    message = render_delta_brief(brief, diff)

    assert "较上一轮：TCOM 08-21 $40 Put 候选已失效。" in message
    assert "US.TCOM260821P40000" not in message


def test_material_position_uses_exact_lot_before_same_contract_siblings() -> None:
    brief = _brief()
    brief["candidates"] = {"sell_put": [], "covered_call": [], "combo_yield": []}
    brief["positions"] = [
        {
            "symbol": "PDD",
            "strategy_family": "sell_put",
            "expiration": "2026-08-21",
            "strike": 95,
            "option_type": "put",
            "contract_symbol": "US.PDD260821P95000",
            "position_lot_id": f"lot-{i}",
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "recommendation_state": state,
            "notification_eligible": state == "close",
            "metrics": deepcopy(brief["positions"][0]["metrics"]),
        }
        for i, state in enumerate(("hold", "hold", "close"))
    ]
    diff = {
        "changes": [
            {
                "change_type": "action_added",
                "action": {
                    "action_type": "close_position",
                    "strategy_family": "sell_put",
                    "symbol": "PDD",
                    "option_type": "put",
                    "expiration": "2026-08-21",
                    "strike": 95,
                    "contract_symbol": "US.PDD260821P95000",
                    "position_lot_id": "lot-2",
                },
            }
        ]
    }

    view_message = render_delta_brief(
        brief,
        diff,
        limits={"max_total_items": 1},
    )

    assert "PDD｜CSP｜08-21 $95 Put｜建议平仓" in view_message
    assert "继续观察" not in view_message
    assert "汇总｜共 3 条，需处理 1 条，普通持有 2 条。" in view_message
    assert "持仓未展开" not in view_message
    assert "lot-2" not in view_message


def test_renderer_honors_total_length_bound() -> None:
    brief = _brief()
    brief["candidates"]["sell_put"] = [
        _candidate(
            rank=i + 1,
            symbol=(f"C{i}" + "X" * 2_000),
            option_type="put",
            expiration="2026-08-21",
            strike=100 + i,
            capacity=1,
        )
        for i in range(20)
    ]
    for row in brief["candidates"]["sell_put"]:
        row["event_risk"] = _render_event_risk("confirmed_none")
    message = render_full_brief(
        brief,
        limits={"max_items_per_account": 0, "max_candidates_per_strategy": 20},
    )

    assert len(message) <= 12_000
    assert "展示范围｜正文大小限制：撤去" in message
    for row in brief["candidates"]["sell_put"]:
        title = f"{row['symbol']}｜08-21 ${row['strike']} Put（策略排序 {row['rank']}）"
        assert (title in message) == (f"**{title}**\n" in message)
    assert "消息已按总长度上限截断" not in message


def test_no_delivery_kind_renders_empty_message() -> None:
    assert render_daily_brief_lifecycle({"brief": deepcopy(_brief()), "delivery_kind": "none"}) == ""


def test_notification_and_query_projections_use_plain_language_and_account_funds() -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {"USD": 180_000.0},
        "option_opening_available_by_currency": {"USD": 75_000.0},
        "cash_total_cny": 1_260_000.0,
        "cash_secured_total_cny": 735_000.0,
        "option_opening_available_cny": 525_000.0,
        "available": True,
        "reason": "ok",
    }
    candidate_index = []
    for family in ("sell_put", "covered_call", "combo_yield"):
        for row in brief["candidates"][family]:
            representative = deepcopy(row)
            representative["strategy_family"] = family
            identity = f"candidate:v1:lx:US:{row['symbol']}:{family}"
            candidate_index.append(
                {
                    "identity": identity,
                    "symbol": row["symbol"],
                    "strategy_family": family,
                    "representative": representative,
                    "contract_count": 1,
                }
            )
    brief["candidate_index"] = candidate_index

    fixed = render_fixed_report(brief, context=_scheduled_context())
    assert fixed.startswith("# OM · 决策简报 · lx")
    assert "状态｜10:00 批次" in fixed
    assert "## CSP" in fixed
    assert "现金总额｜$180,000.00" not in fixed
    assert "现金总额（折CNY）｜¥1,260,000.00" in fixed
    assert "可用于期权开仓｜$75,000.00" not in fixed
    assert "可用于期权开仓（折CNY）｜¥525,000.00" in fixed
    assert all(label not in fixed for label in ("总资产", "NAV", "证券市值", "revision"))

    alert_context = {**_scheduled_context(), "scheduled_target_market": "10:30"}
    alert = render_candidate_alert(
        brief,
        [item["identity"] for item in candidate_index],
        limits={"max_candidates_per_strategy": 1},
        context=alert_context,
    )
    assert "状态｜新增候选 · 10:30 发现" in alert
    assert "## CSP" in alert
    assert "### 新增策略候选" in alert
    assert "## 持仓" not in alert
    assert "AAPL｜08-21 $250 Call（策略排序 1）" in alert
    assert "## CC" in alert
    assert "补充｜CSP 本轮 2 个候选，入选 1 个，另有 1 个未展开" in alert
    assert "MSFT｜08-21 $400 Put" in alert
    assert "NVDA｜CSP" not in alert
    assert "较上一轮" not in alert
    assert "现金总额｜$180,000.00" not in alert
    assert "现金总额（折CNY）｜¥1,260,000.00" in alert

    failure = render_fixed_failure(brief, context=_scheduled_context())
    assert "数据异常 · 10:00 批次失败" in failure
    assert "未形成可靠结果" in failure
    assert "## CSP" not in failure
    assert "本轮暂无符合条件的候选" not in failure
    assert_mobile_flat_markdown(fixed)
    assert_mobile_flat_markdown(alert)
    assert_mobile_flat_markdown(failure)

    beijing_failure = render_fixed_failure(
        brief,
        context={
            **_scheduled_context(),
            "scheduled_target_market": "2026-08-17T13:00:00-04:00",
        },
    )
    assert "数据异常 · 01:00 批次失败" in beijing_failure
    assert "13:00 批次失败" not in beijing_failure

    current_query = render_query_brief(
        brief,
        context={"query_time_utc": "2026-07-20T15:00:00+00:00"},
    )
    stale_query = render_query_brief(
        brief,
        context={"query_time_utc": "2026-07-21T15:00:00+00:00"},
    )
    assert "当前查询 · 查询时间" in current_query
    assert "状态｜今日最新" in current_query
    assert "状态｜已过期，仅供计划参考" in stale_query
    assert "今日扫描暂不可用" in stale_query
    assert "revision" not in current_query + stale_query
    assert_mobile_flat_markdown(current_query)
    assert_mobile_flat_markdown(stale_query)


def test_funds_fall_back_to_per_currency_lines_when_cny_unavailable() -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {"HKD": 480_000.0, "USD": 18_000.0},
        "option_opening_available_by_currency": {"HKD": 225_000.0},
        "available": True,
        "reason": "ok",
    }

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "现金总额｜HK$480,000.00" in message
    assert "现金总额｜$18,000.00" in message
    assert "可用于期权开仓｜HK$225,000.00" in message
    assert "现金总额（折CNY）｜暂不可用" in message
    assert "可用于期权开仓（折CNY）｜暂不可用" in message


@pytest.mark.parametrize(("reason", "detail"), [
    ("option_close_settlement_pending", "期权平仓待结算确认"),
    ("short_put_cash_secured_basis_missing", "期权担保计算依据缺失"),
    ("short_put_cash_secured_currency_missing", "期权担保币种缺失"),
    ("short_put_cash_secured_currency_unsupported:JPY", "期权担保币种暂不支持"),
    ("future_reason", "期权担保依据待核实"),
])
def test_funds_render_unavailable_symbol_reasons(reason: str, detail: str) -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {"USD": 50000}, "cash_total_cny": 350000,
        "option_opening_available_by_currency": {}, "option_opening_available_cny": None,
        "option_opening_reliable": False, "available": False,
        "reason": "option_cash_secured_unavailable",
        "cash_secured_unavailable_by_symbol": {"PDD": reason},
    }
    brief["data_gaps"] = []

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "可用于期权开仓（折CNY）｜暂不可用" in message
    assert "PDD" in message and detail in message
    assert reason not in message
    assert "现金总额（折CNY）｜¥350,000.00" in message


def test_funds_totals_hide_redundant_native_currency_lines() -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {"CNY": 100.0, "HKD": 20.0, "USD": 3.0, "JPY": 0.0, "SGD": 7.0},
        "option_opening_available_by_currency": {"CNY": 90.0, "HKD": -10.0, "USD": 2.0, "JPY": 5.0, "SGD": 0.0},
        "cash_total_cny": 130.0,
        "option_opening_available_cny": 80.0,
    }

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "现金总额（折CNY）｜¥130.00" in message
    assert "可用于期权开仓（折CNY）｜¥80.00" in message
    for amount in ("¥100.00", "HK$20.00", "$3.00", "¥90.00", "-HK$10.00", "$2.00"):
        assert amount not in message
    assert "JPY" not in message
    assert "SGD" not in message


def test_funds_fallback_preserves_zero_negative_and_unverified_source() -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {"HKD": 0.0, "USD": -10.0, "JPY": 20.0},
        "option_opening_available_by_currency": {"HKD": -500.0},
        "cash_total_reliable": False,
    }

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "现金总额（折CNY）｜暂不可用" in message
    assert "现金总额｜HK$0.00（来源未核实）" in message
    assert "现金总额｜-$10.00（来源未核实）" in message
    assert "可用于期权开仓｜-HK$500.00" in message
    assert "JPY" not in message


def test_pending_attribution_reminder_keeps_contract_but_hides_execution_id() -> None:
    brief = deepcopy(_brief())
    brief["attribution_pending"] = [{
        "symbol": "3690.HK", "expiration": "2026-11-27", "strike": 80,
        "option_type": "call", "execution_key": "execution:v1:" + "a" * 64,
    }]

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "归属待核对｜1 笔" in message
    assert "3690.HK 2026-11-27 80 CALL · 归属待核对" in message
    assert "OM Bot 确认" not in message
    assert "execution:v1:" not in message


def test_funds_unknown_are_explicit_and_never_rendered_as_zero() -> None:
    brief = deepcopy(_brief())
    brief["funds"] = {
        "cash_total_by_currency": {},
        "option_opening_available_by_currency": {},
        "available": False,
        "reason": "portfolio_cash_unavailable",
    }

    message = render_fixed_report(brief, context=_scheduled_context())

    assert "现金总额（折CNY）｜暂不可用" in message
    assert "可用于期权开仓（折CNY）｜暂不可用" in message
    assert "现金总额｜$0" not in message


def test_render_limit_normalization_remains_bounded() -> None:
    assert resolve_daily_brief_render_limits(
        {
            "max_actions_per_priority": 0,
            "max_candidates_per_strategy": "7",
            "max_rejection_reasons": 999,
        }
    ) == {
        "max_total_items": 40,
        "max_close_items": 5,
        "max_roll_up_items": 3,
        "max_roll_down_items": 3,
        "max_candidates_per_strategy": 7,
        "max_rejection_reasons": 20,
    }
    for section, default in (("max_close_items", 5), ("max_roll_up_items", 3), ("max_roll_down_items", 3)):
        assert resolve_daily_brief_render_limits(None)[section] == default
        assert resolve_daily_brief_render_limits({section: 0})[section] == 0
        assert resolve_daily_brief_render_limits({section: 20})[section] == 20
        for invalid in (True, False, -1, 21, 1.5, None, "7"):
            assert resolve_daily_brief_render_limits({section: invalid})[section] == default
    for invalid in (True, False, 0, 41, 1.5, None, "7"):
        assert resolve_daily_brief_render_limits({"max_total_items": invalid})["max_total_items"] == 40


def _render_event_risk(
    state: str,
    *,
    date: str | None = None,
    relation: str = "before_expiration",
) -> dict:
    event = (
        {
            "event_id": "event-q2",
            "event_series_id": "event-series-earnings",
            "event_type": "earnings",
            "event_date": date,
            "anchored": True,
        }
        if date
        else None
    )
    return {
        "user_state": state,
        "reason_code": "internal_raw_reason_must_not_render",
        "reliable": state != "unknown",
        "evidence_chain_id": "internal-event-chain",
        "nearest_event": event,
        "events": [event] if event else [],
        "expiration_relations": (
            {
                "contract": {
                    "expiration": "2026-08-21",
                    "relation": relation,
                    "days_before_expiration": 16,
                }
            }
            if event
            else {}
        ),
        "in_attention_window": relation in {"before_expiration", "on_expiration"} if event else False,
    }


def test_candidate_event_lines_render_decision_semantics_without_raw_enums() -> None:
    brief = _brief()
    brief["market_trading_date"] = "2026-07-21"
    brief["candidates"]["sell_put"][0]["event_risk"] = _render_event_risk(
        "confirmed_event", date="2026-08-05"
    )
    brief["candidates"]["sell_put"][1]["event_risk"] = _render_event_risk("unknown")
    brief["candidates"]["covered_call"][0]["event_risk"] = _render_event_risk("confirmed_none")

    message = render_full_brief(brief)

    assert "预计 8 月 5 日发布财报，早于当前 Put 到期日；执行前需要重新确认事件窗口和报价。" in message
    assert "近期事件数据不完整，当前无法确认没有重要事件；执行前需要再次检查。" in message
    assert "已确认当前期权到期前没有近期重要事件；执行前仍需复核报价。" in message
    assert "internal_raw_reason_must_not_render" not in message
    assert "internal-event-chain" not in message


def test_event_date_change_summary_names_candidate_and_expiry_relation() -> None:
    brief = _brief()
    brief["market_trading_date"] = "2026-07-21"
    brief["candidates"]["sell_put"][1]["event_risk"] = _render_event_risk(
        "confirmed_event", date="2026-08-05"
    )
    before = _render_event_risk("confirmed_event", date="2026-08-25", relation="after_expiration")
    after = _render_event_risk("confirmed_event", date="2026-08-05")
    action = _nvda_candidate_action(contract_symbol="NVDA260821P00100000")

    message = render_delta_brief(
        brief,
        {
            "changes": [
                {
                    "change_type": "candidate_event_date_changed",
                    "action": action,
                    "before_event_risk": before,
                    "after_event_risk": after,
                },
                {
                    "change_type": "candidate_event_entered_expiry_window",
                    "action": action,
                    "before_event_risk": before,
                    "after_event_risk": after,
                },
            ]
        },
    )

    assert "较上一轮：NVDA 08-21 $100 Put 财报日期调整至 8 月 5 日，现在早于当前 Put 到期日。" in message
    assert message.count("进入当前合约关注窗口") == 0
    assert "NVDA｜08-21 $100 Put（策略排序 2）" in message


def test_event_evidence_degradation_summary_does_not_claim_event_removal() -> None:
    action = _nvda_candidate_action()
    message = render_delta_brief(
        _brief(),
        {
            "changes": [
                {
                    "change_type": "candidate_event_evidence_degraded",
                    "action": action,
                    "before_event_risk": _render_event_risk("confirmed_event", date="2026-08-05"),
                    "after_event_risk": _render_event_risk("unknown"),
                }
            ]
        },
    )

    assert "近期事件数据变得不完整，当前无法确认没有重要事件" in message
    assert "确认移除" not in message


def test_data_recovery_keeps_candidate_event_change_summary() -> None:
    action = _nvda_candidate_action()
    message = render_delta_brief(
        _brief(),
        {
            "changes": [
                {"change_type": "recovered"},
                {
                    "change_type": "candidate_event_evidence_recovered",
                    "action": action,
                    "before_event_risk": _render_event_risk("unknown"),
                    "after_event_risk": _render_event_risk("confirmed_event", date="2026-08-05"),
                },
            ]
        },
    )

    assert "数据已恢复，以下为当前结果" in message
    assert "事件证据已恢复，现预计 8 月 5 日发布财报" in message


def test_retired_ai_overlay_is_ignored_by_fixed_report_and_card() -> None:
    brief = _brief()
    brief["candidates"]["sell_put"][1]["candidate_id"] = "put-rank2"
    rank_four = _candidate(
        rank=4,
        symbol="C4",
        option_type="put",
        expiration="2026-08-21",
        strike=104,
        capacity=1,
    )
    rank_four["candidate_id"] = "put-rank4"
    brief["candidates"]["sell_put"].append(rank_four)
    brief["ai_decision_advice"] = {
        "status": "completed",
        "sell_put": {
            "action": "switch",
            "baseline_candidate_id": "put-rank2",
            "selected_candidate_id": "put-rank4",
            "rationale": {"decision_reason": "RETIRED-ADVICE-MUST-NOT-LEAK"},
        },
    }
    brief["ai_decision_advice_evidence_index"] = {
        "symbols": [{"source": {"title": "RETIRED-SOURCE-MUST-NOT-LEAK"}}]
    }

    text_message = render_fixed_report(
        brief,
        limits={"max_candidates_per_strategy": 1},
        context=_scheduled_context(),
    )
    card_message = _render_card(brief, limits={"max_candidates_per_strategy": 1})

    for message in (text_message, card_message):
        assert "AI建议" not in message
        assert "RETIRED-ADVICE-MUST-NOT-LEAK" not in message
        assert "RETIRED-SOURCE-MUST-NOT-LEAK" not in message
        assert "C4｜08-21 $104 Put（策略排序 4）" not in message


def test_fixed_report_card_compacts_status_and_hides_non_error_gaps() -> None:
    brief = _card_brief()
    brief["candidates"]["covered_call"] = []
    brief["data_gaps"].extend(
        [_strategy_partial_data_gap(symbol) for symbol in ("GOOGL", "NVDA")]
    )

    message = _render_card(brief)

    assert "AI｜" not in message
    assert "AI建议" not in message
    assert "### 策略候选" not in message
    assert "## CC\n暂无合适合约" in message
    assert "多个候选共享同一现金额度" not in message
    assert "## 提醒" not in message
    assert "提醒｜" not in message
    assert "GOOGL CSP：本轮部分数据不可用" not in message
    assert "MSFT｜事件数据不完整" in message
    assert "当前无法确认没有重要事件" not in message


def test_fixed_report_card_reminds_only_for_confirmed_source_errors() -> None:
    brief = _card_brief()
    brief["data_gaps"].extend(
        [
            _strategy_partial_data_gap("GOOGL"),
            {
                "scope": "symbol",
                "symbol": "GOOGL",
                "reason": "ok",
                "source": "required_data_prefetch_summary",
            },
            {
                "scope": "symbol",
                "symbol": "NVDA",
                "reason": "quote_fetch_timeout",
                "source": "required_data_prefetch_summary",
            },
        ]
    )

    message = _render_card(brief)

    assert message.count("提醒｜") == 1
    assert "提醒｜NVDA：行情获取失败，本轮候选结果不完整" in message
    assert "提醒｜GOOGL" not in message
    assert "opening_candidate_strategy_partial_data" not in message
    assert "quote_fetch_timeout" not in message


@pytest.mark.parametrize("render", [_render_card, render_fixed_report, render_fixed_report_text])
def test_partial_expiration_coverage_is_visible_with_healthy_candidates(render) -> None:
    brief = _card_brief()
    brief["data_gaps"].append({
        **_strategy_partial_data_gap("NVDA"),
        "reason_code": "required_data_partial_coverage",
        "required_data_coverage": {
            "status": "partial", "reason_code": "required_data_partial_coverage",
            "covered_expirations": ["2026-11-13"], "incomplete_expirations": ["2026-11-20"],
            "per_expiration": [{"expiration": "2026-11-20", "status": "incomplete", "missing_requirements": [
                {"request_index": 0, "option_type": "put", "missing": ["upper_bound"]}
            ]}],
        },
    })
    message = render(brief)
    assert "NVDA" in message and "期权数据不完整" in message
    assert "仅对已观测合约排序" in message
    assert "覆盖不完整到期日" not in message
    assert brief["data_gaps"][-1]["required_data_coverage"]["incomplete_expirations"] == ["2026-11-20"]
    assert "已跳过到期日" not in message
    assert "仅评估完整到期日" not in message
    assert "MSFT" in message


@pytest.mark.parametrize("render", [_render_card, render_fixed_report, render_fixed_report_text, render_full_brief])
@pytest.mark.parametrize("status", ["incomplete", "covered"])
def test_candidate_retains_own_range_provenance_and_partial_ranking(render, status) -> None:
    brief = _card_brief()
    row = brief["candidates"]["sell_put"][0]
    expiration = row["expiration"]
    strike = row["strike"]
    missing_ranges = [[strike - 10, strike - 5], [strike + 5, strike + 10]] if status == "incomplete" else []
    inclusive = [[True, False], [False, True]] if missing_ranges else []
    observed = [[strike - 5, strike + 5]]
    scope = {
        "request_index": 0, "option_type": "put", "status": status,
        "strike_window": [strike - 10, strike + 10],
        "covered_strikes": [strike - 5, strike, strike + 5],
        "covered_ranges": observed, "missing_ranges": missing_ranges,
        "missing_range_inclusive": inclusive,
    }
    coverage = {
        "status": "partial", "reason_code": "required_data_partial_coverage",
        "covered_expirations": [expiration] if status == "covered" else [],
        "incomplete_expirations": [expiration] if status == "incomplete" else [],
        "ranking_complete": False, "ranking_scope": "observed_contracts",
        "partial_candidate_policy": "retain_and_mark",
        "per_expiration": [{"expiration": expiration, "status": status, **{
            key: scope[key] for key in (
                "covered_strikes", "covered_ranges", "missing_ranges", "missing_range_inclusive",
            )
        }, "strike_coverage": [scope]}],
    }
    row.update({
        "required_data_coverage": coverage, "required_data_expiration_status": status,
        "ranking_complete": False, "ranking_scope": "observed_contracts",
        "partial_candidate_policy": "retain_and_mark",
    })
    message = render(brief)
    assert row["symbol"] in message
    assert f"{expiration} 覆盖{'不完整' if status == 'incomplete' else '完整'}" in message
    assert f"已观测 [{strike - 5:g}, {strike + 5:g}]" in message
    assert "仅对已观测合约排序" in message
    assert "未观测行权价可能改变排序" in message
    if missing_ranges:
        assert f"缺口 [{strike - 10:g}, {strike - 5:g})、({strike + 5:g}, {strike + 10:g}]" in message
    assert "已跳过到期日" not in message


def test_fixed_report_card_keeps_specific_hard_evidence_gap() -> None:
    brief = _card_brief()
    brief["data_gaps"].extend(
        [
            _strategy_partial_data_gap("GOOGL", reason_code="term_matched_rv_unavailable"),
            _strategy_partial_data_gap("NVDA"),
        ]
    )

    message = _render_card(brief)

    assert message.count("提醒｜") == 1
    assert (
        "提醒｜GOOGL CSP：历史波动率数据不足，候选结果不完整"
        in message
    )
    assert "提醒｜NVDA" not in message


def test_candidate_alert_ignores_retired_ai_candidate_selection() -> None:
    brief = _brief()
    new_candidate = brief["candidates"]["sell_put"][0]
    old_candidate = brief["candidates"]["sell_put"][1]
    new_candidate["candidate_id"] = "put-new"
    old_candidate["candidate_id"] = "put-old"
    identity = build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="MSFT",
        strategy_family="sell_put",
    )
    brief["candidate_index"] = [
        {
            "identity": identity,
            "symbol": "MSFT",
            "strategy_family": "sell_put",
            "representative": new_candidate,
            "contract_count": 1,
        }
    ]
    brief["ai_decision_advice"] = {
        "status": "completed",
        "unavailable_reason": None,
        "evidence_as_of": "2026-07-20T13:00:00+00:00",
        "sell_put": {
            "action": "switch",
            "baseline_candidate_id": "put-new",
            "selected_candidate_id": "put-old",
            "rationale": {
                "risk_mechanism": "当前首选存在额外事件风险",
                "candidate_effect": "风险落在本次到期窗口内",
                "decision_reason": "旧候选避开该窗口",
            },
            "source_refs": {},
        },
        "covered_call": None,
        "zero_candidate": {"sell_put": False, "covered_call": False},
        "reused": False,
        "advice_record_id": "adv-1",
    }

    message = render_candidate_alert_card_markdown(
        brief,
        [identity],
        context=_scheduled_context(),
    )

    assert "AI建议" not in message
    assert "当前首选存在额外事件风险" not in message
    assert "**MSFT｜08-21 $400 Put（策略排序 1）**" in message
    assert "**NVDA｜CSP" not in message


def test_fixed_report_card_renders_candidate_paragraphs_and_actionable_position_table() -> None:
    brief = _brief()
    brief["positions"][0].update(
        {
            "strategy_family": "sell_put",
            "leg_role": None,
            "recommendation_state": "close",
            "notification_eligible": True,
        }
    )
    brief["positions"][0]["metrics"] = {
        "ask": 0.35,
        "estimated_pnl_if_close_net": 285,
        "net_capture_ratio": 0.925,
        "capital_basis": 10000,
        "remaining_max_annualized_return": 0.05,
    }
    brief["positions"].append(
        {
            "symbol": "AMD",
            "strategy_family": "sell_put",
            "expiration": "2026-08-21",
            "strike": 150,
            "option_type": "put",
            "recommendation_state": "close",
            "notification_eligible": True,
            "evaluation_status": "evaluable",
            "quote_status": "priced",
            "metrics": {
                "ask": 0.52,
                "estimated_pnl_if_close_net": 74.5,
                "net_capture_ratio": 0.91,
                "capital_basis": 15000,
                "remaining_max_annualized_return": 0.08,
            },
        }
    )

    message = _render_card(brief, limits={"max_items_per_account": 0})

    assert "| 优先 | 合约 | 权利金 / 净收入 | 年化 | 风险 / 容量 |" not in message
    assert "## CSP" in message
    assert "### 策略候选" not in message
    assert "**MSFT｜08-21 $400 Put（策略排序 1）**" in message
    assert "**NVDA｜08-21 $100 Put（策略排序 2）**" in message
    assert "**净权利金 $480.00/张**\n建议卖出限价 — · 最多 2 手" in message
    assert "32 天 · Delta -0.24 · 折算年化 18.1%" in message
    assert "## CC" in message
    assert "**AAPL｜08-21 $250 Call（策略排序 1）**" in message
    assert "| 优先 | 标的 | Put 侧 | Call 侧 | 收益 |" not in message
    assert "## 组合增强" not in message
    assert "TSLA" not in message
    assert "\n\n## 事件\n" in message
    assert "MSFT｜事件数据不完整" in message.split("## 事件", 1)[1]
    assert "**1｜NVDA｜CSP｜08-21 $100 Put｜建议平仓**" in message
    assert "参考｜买回参考价 $0.35 · 预计锁定损益 +$285.00" in message
    assert "净兑现比例 92.5%" in message
    assert "剩余最高年化 5.0%" in message
    assert "Put 担保资金代理 $10,000.00" in message
    assert "AMD｜CSP｜08-21 $150 Put｜建议平仓" in message
    assert "现金总额（折CNY）｜暂不可用" in message
    assert "可用于期权开仓（折CNY）｜暂不可用" in message
    assert "| 项目 | 数值 |" not in message
    assert "<br>" not in message
    _assert_no_internal_leak(message)


def test_candidate_alert_card_keeps_single_candidate_compact_and_events_explicit() -> None:
    brief = _brief()
    identity = build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="MSFT",
        strategy_family="sell_put",
    )
    representative = deepcopy(brief["candidates"]["sell_put"][0])
    representative["strategy_family"] = "sell_put"
    brief["candidate_index"] = [
        {
            "identity": identity,
            "symbol": "MSFT",
            "strategy_family": "sell_put",
            "representative": representative,
            "contract_count": 1,
        }
    ]

    message = render_candidate_alert_card_markdown(
        brief,
        [identity],
        context=_scheduled_context(),
    )

    assert "## CSP" in message
    assert "### 新增策略候选" in message
    assert "**MSFT｜08-21 $400 Put（策略排序 1）**" in message
    assert "| 优先 | 合约 |" not in message
    assert "\n\n## 事件\n\nMSFT｜事件数据不完整" in message
    assert message.count("MSFT｜事件数据不完整") == 1
    assert "## 持仓" not in message
    assert "现金总额（折CNY）｜暂不可用" in message
    assert "可用于期权开仓（折CNY）｜暂不可用" in message
    assert "| 项目 | 数值 |" not in message


def test_evidence_hold_stays_in_candidate_summary_not_error_reminder() -> None:
    brief = _brief()
    brief["candidates"] = {
        "sell_put": [],
        "covered_call": [],
        "combo_yield": [],
    }
    brief["actions"] = [
        {
            "priority": "P1",
            "state": "observe",
            "action_type": "open_candidate",
            "strategy_family": "sell_put",
            "account": "lx",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "expiration": "2026-08-21",
            "strike": 100,
            "contract_symbol": "NVDA260821P00100000",
            "evidence_state": "unavailable",
            "evidence_reason": "empty_chain",
        }
    ]

    rendered = render_fixed_report(brief, context=_scheduled_context())

    assert "旧候选暂不可作为操作参考" in rendered
    assert "NVDA" in rendered


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("no_candidate", "暂无合适合约"),
        ("partial_data", "部分合约无法评估"),
        ("data_unavailable", "候选数据不足，无法评估"),
        ("wheel_candidate_data_unavailable", "候选数据不足，无法评估"),
        ("unknown_wheel_reason", "unknown_wheel_reason"),
    ],
)
def test_wheel_no_recommendation_status_is_readable(direction, reason, expected) -> None:
    brief = _brief()
    brief["wheel_batches"] = [{
        "wheel_branch_id": "wheel-status-1", "direction": direction,
        "symbol": "NVDA", "shares_remaining": 100, "remaining_contracts": 1,
        "status": "ready", "reason_code": reason, "recommended_contracts": 0,
    }]
    message = render_fixed_report(brief, limits={"max_items_per_account": 0}, context=_scheduled_context())
    assert ("NVDA｜覆盖待核实" if direction == "call" else "NVDA｜Wheel Put") in message
    assert expected in message
    if reason != "unknown_wheel_reason":
        assert reason not in message


@pytest.mark.parametrize("direction,status,label", [("call","full","已全覆盖"),("call","partial","部分覆盖"),
    ("call","none","未覆盖"),("put","full","全部安排"),("put","partial","部分安排"),("put","none","尚未安排")])
def test_wheel_quantity_and_same_candidate_limit_price(direction,status,label):
    brief=_brief()
    brief["wheel_batches"]=[{"symbol":"NVDA","direction":direction,"recommended_contracts":1,
        "expiration":"2026-08-21","strike":110,"currency":"USD","sell_limit":2.15,"mid":2.125,
        "quote_observed_at_utc":"2026-07-31T14:00:00Z","coverage":{"status":status,"target_shares":300,
        "committed_shares":100,"reserved_shares":100,"available_shares":100}}]
    rendered=render_fixed_report(brief,limits={"max_items_per_account": 0},context=_scheduled_context())
    assert label in rendered and "100 / 300 股" in rendered
    assert "建议限价｜USD 2.15" in rendered and "2.125" not in rendered
    if direction == "call":
        assert "报价采集时间" not in rendered
        assert "2026-07-31T14:00:00Z" not in rendered
    else:
        assert "报价采集时间｜2026-07-31T14:00:00Z" in rendered
    assert "意图预留｜100 股" in rendered and "分支剩余｜100 股" in rendered
    assert "以账户容量检查为准" not in rendered
    brief["wheel_batches"][0].pop("sell_limit")
    unavailable=render_fixed_report(brief,limits={"max_items_per_account": 0},context=_scheduled_context())
    assert "建议价格暂不可用" in unavailable and "建议｜卖出 1 张 08-21 $110" not in unavailable


@pytest.mark.parametrize("status,committed,reserved,reason,expected", [
    ("full", 500, 0, "wheel_capacity_fully_committed_or_reserved", "已全覆盖 · 500 股"),
    ("none", 0, 0, "no_candidate", "未覆盖 · 500 股"),
    ("partial", 250, 250, "wheel_capacity_fully_committed_or_reserved", "部分覆盖 · 250 / 500 股"),
    ("full", 500, 0, "strategy_attribution_conflict", "已全覆盖 · 500 股"),
])
def test_compact_wheel_keeps_quantities_reservations_and_conflicts(status, committed, reserved, reason, expected):
    brief = _brief()
    brief["wheel_batches"] = [{
        "wheel_branch_id": "compact-call", "direction": "call", "symbol": "NVDA",
        "shares_remaining": 500, "recommended_contracts": 0,
        "status": "ready", "reason_codes": [reason],
        "coverage": {"status": status, "target_shares": 500, "committed_shares": committed,
                     "reserved_shares": reserved, "available_shares": 500 - committed - reserved},
    }]
    for render in (render_fixed_report, render_fixed_report_card_markdown):
        message = render(brief, limits={"max_items_per_account": 0}, context=_scheduled_context())
        assert f"NVDA｜{'已覆盖 500' if committed == 500 else '未覆盖 ' + str(500-committed)} 股" in message
        if committed == 250:
            assert "已覆盖｜250 股" in message
        assert "剩余股份｜" not in message
        assert "分支剩余｜" not in message
        assert "分支额度已覆盖或预留" not in message
        if reserved:
            assert "意图预留｜250 股" in message
        if reason == "no_candidate":
            assert "暂无合适合约" in message
        if reason == "strategy_attribution_conflict":
            assert "成交策略归属冲突，暂停新增建议" in message


@pytest.mark.parametrize("coverage_status", ["unavailable", "overallocated"])
def test_uncertain_wheel_coverage_remains_explicit(coverage_status):
    brief = _brief()
    brief["wheel_batches"] = [{
        "symbol": "NVDA", "direction": "call", "shares_remaining": 500,
        "recommended_contracts": 0, "reason_codes": ["coverage_quantity_unavailable"],
        "coverage": {"status": coverage_status, "target_shares": 500, "committed_shares": 500,
                     "reserved_shares": 0, "available_shares": 0},
    }]
    message = render_fixed_report(brief, limits={"max_items_per_account": 0}, context=_scheduled_context())
    assert "剩余股份｜500 股" in message
    assert "待核实" in message
    assert "覆盖数量待核实" in message


def test_hk_data_time_does_not_repeat_identical_beijing_time():
    brief = _brief()
    brief["market"] = "HK"
    brief["data_as_of_utc"] = "2026-07-20T06:02:00+00:00"
    message = render_fixed_report(brief, context={})
    assert "数据｜香港 14:02" in message
    assert "/ 北京 14:02" not in message


@pytest.mark.parametrize("delivery_kind", ["fixed_report", "full", "query"])
def test_wheel_keeps_same_symbol_adjacent_with_stable_branch_order(delivery_kind) -> None:
    brief = _hk_assigned_wheel_brief()
    rows = brief["wheel_batches"]
    rows.insert(1, rows.pop())  # Tencent between Meituan branches in source order.
    view = build_daily_brief_user_view(brief, delivery_kind=delivery_kind, limits={"max_items_per_account": 0})
    symbols = [item["title"].split(" · ")[0] for item in view["wheel_batches"]]
    assert symbols == ["3690.HK"] * (len(symbols)-1) + ["0700.HK"]
    if delivery_kind != "fixed_report":
        ids = [row["wheel_branch_id"][-8:] for row in rows if row["symbol"] == "3690.HK"]
        assert all(branch not in item["title"] for branch,item in zip(ids,view["wheel_batches"]))
        assert [branch[-8:] for item in view["wheel_batches"] for branch in item["display_branch_ids"] if branch.startswith("meituan")] == ids


def test_grouped_wheel_preserves_distinct_covered_contracts_and_missing_details() -> None:
    brief = _hk_assigned_wheel_brief()
    for index,row in enumerate(brief["wheel_batches"]):
        shares = row["shares_remaining"]
        row.update(status="option_open", phase="option_open", reason_codes=[],
                   reason_code="wheel_capacity_fully_committed_or_reserved")
        row["coverage"].update(status="full",target_shares=shares,committed_shares=shares,
                               available_shares=0,reserved_shares=0,reason_codes=[])
        row["active_option_contracts"] = [{"lot_id":str(index),"underlying_symbol":row["symbol"],
            "expiration_ymd":"2026-11-27", "strike":"80" if index<2 else "85", "option_type":"call"}]
    for render in (render_fixed_report, render_fixed_report_card_markdown):
        message=render(brief, limits={"max_items_per_account": 0})
        assert "2026-11-27 80 Call" in message
        assert "2026-11-27 85 Call" in message
        assert "各合约覆盖股数待核实" in message
        assert "建议：卖出" not in message
    brief["wheel_batches"][1].pop("active_option_contracts")
    grouped = next(item for item in build_daily_brief_user_view(
        brief, delivery_kind="fixed_report", limits={"max_items_per_account": 0},
    )["wheel_batches"] if len(item["display_branch_ids"]) == 3)
    assert "合约信息不完整" in " ".join(grouped["details"])


def test_wheel_reservation_and_candidate_are_not_covered_contracts() -> None:
    brief = _hk_assigned_wheel_brief()
    row=brief["wheel_batches"][0]
    brief["wheel_batches"]=[row]
    row.update(expiration="2026-12-31",strike=90,reason_codes=[],status="ready")
    row["coverage"].update(status="full",committed_shares=0,reserved_shares=500,available_shares=0,reason_codes=[])
    message=render_fixed_report(brief)
    assert "覆盖期权" not in message
    assert "意图预留" in message
    row["coverage"].update(committed_shares=500,reserved_shares=0)
    message=render_fixed_report(brief)
    assert "覆盖期权｜合约信息待核实" in message
    assert "2026-12-31" not in message


def _settlement_pending_brief() -> dict:
    brief = _brief()
    brief['candidates'] = {}
    brief['actions'] = []
    brief['data_gaps'] = [
        _strategy_partial_data_gap('FUTU', strategy_family='covered_call', reason_code='option_close_settlement_pending'),
        {'scope': 'strategy', 'strategy_family': 'covered_call', 'reason': 'opening_candidate_strategy_data_unavailable'},
        {'scope': 'strategy', 'market': 'US', 'symbol': 'FUTU', 'strategy_family': 'covered_call',
         'reason': 'option_close_settlement_pending', 'source_status_path': 'futu_covered_call_scan_status.json'},
    ]
    return brief


@pytest.mark.parametrize('render', [render_fixed_report, render_fixed_report_card_markdown, render_full_brief])
def test_settlement_pending_names_capacity_without_quote_failure(render):
    brief = _settlement_pending_brief()
    before = deepcopy(brief)
    message = render(brief)
    assert '本轮暂无可推荐合约。' in message
    assert 'FUTU' in message
    assert message.count('期权平仓待结算确认，相关开仓容量暂不可用') == 1
    assert '行情证据不可用' not in message
    assert '行情获取失败' not in message
    assert '本轮暂无符合条件的候选' not in message
    assert brief == before


def test_settlement_and_quote_failure_are_both_visible():
    brief = _settlement_pending_brief()
    brief['data_gaps'].extend([
        _strategy_partial_data_gap('NVDA', reason_code='quote_unavailable'),
        {'source': 'required_data_prefetch_summary', 'symbol': 'NVDA', 'reason': 'fetch_failed'},
    ])
    for render in (render_fixed_report, render_fixed_report_card_markdown):
        message = render(brief)
        assert '期权平仓待结算确认' in message
        assert 'NVDA：行情获取失败' in message.replace('｜', '：')
        assert '本轮部分数据不可用，候选结果不完整。' in message
    view = build_daily_brief_user_view(brief)
    assert any('NVDA' in text and '部分数据不可用' in text for text in view['reminders'])


def test_direct_settlement_gap_is_sufficient_and_does_not_hide_candidates():
    brief = _settlement_pending_brief()
    brief['data_gaps'] = brief['data_gaps'][-1:]
    view = build_daily_brief_user_view(brief)
    assert any('平仓待结算' in line for line in view['funds'])
    brief['candidates'] = _brief()['candidates']
    message = render_fixed_report(brief)
    assert '期权平仓待结算确认' in message
    assert 'NVDA' in message


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown])
@pytest.mark.parametrize("reason", ["option_close_settlement_pending", "term_matched_rv_unavailable"])
def test_scoped_call_block_does_not_mark_whole_call_strategy_unavailable(render, reason):
    brief = _brief()
    brief["candidates"] = {}
    brief["data_gaps"] = [
        _strategy_partial_data_gap("FUTU", strategy_family="covered_call", reason_code=reason),
    ]
    message = render(brief)
    assert "## CC\n暂无可推荐合约" in message
    assert "候选数据不完整，暂无法评估" not in message
    assert "FUTU" in message and ("待结算" in message if reason == "option_close_settlement_pending" else "历史波动率" in message)
    brief["candidates"] = {"covered_call": _brief()["candidates"]["covered_call"]}
    populated = render(brief)
    assert "策略排序 1" in populated
    assert "FUTU" in populated and ("待结算" in populated if reason == "option_close_settlement_pending" else "历史波动率" in populated)
    assert "候选数据不完整，暂无法评估" not in populated


@pytest.mark.parametrize("reason", [
    "opening_candidate_strategy_data_unavailable",
    "opening_candidate_strategy_partial_data",
    "opening_candidate_snapshot_unavailable",
])
def test_unscoped_call_unavailability_still_blocks_empty_family(reason):
    brief = _brief()
    brief["candidates"] = {}
    brief["data_gaps"] = [{"scope": "strategy", "strategy_family": "covered_call", "reason": reason}]
    assert "## CC\n候选数据不完整，暂无法评估" in render_fixed_report(brief)


@pytest.mark.parametrize("render", [render_full_brief, render_fixed_report, render_fixed_report_card_markdown, render_query_brief])
@pytest.mark.parametrize("family", ["sell_put", "covered_call"])
@pytest.mark.parametrize("basis", [
    "non_option_net_assets_before_assignment_fees.v2",
    "directional_non_option_net_assets_before_assignment_fees.v3",
])
def test_position_sizing_in_shared_report_views(render, family, basis) -> None:
    brief = _brief()
    for candidate in brief["candidates"][family]:
        candidate["metrics"].update(symbol_concentration_current=0.08, position_sizing_basis=basis, symbol_concentration_after_existing_assignments=0.2, symbol_concentration_after=0.23)
    message = render(brief)
    assert "Position Sizing：" in message
    assert "Position Sizing（" not in message
    separator = "\n" if render is render_fixed_report_card_markdown else " · "
    assert separator.join(["当前 8.0%", "指派后 20.0%", "再卖 1 张指派后 23.0%"]) in message


def test_csp_position_sizing_unknown_zero_estimated_and_alert_views() -> None:
    brief = _brief()
    candidate = brief["candidates"]["sell_put"][0]
    candidate["metrics"].update(symbol_concentration_current=0.0, position_sizing_basis="non_option_net_assets_before_assignment_fees.v2", symbol_concentration_after_existing_assignments=1.2, symbol_concentration_after=float("inf"), portfolio_risk_warnings="stock_value_estimated_from_avg_cost:AAPL")
    identity = build_daily_brief_candidate_identity(account="lx", market="US", symbol=candidate["symbol"], strategy_family="sell_put")
    brief["candidate_index"] = [{"identity": identity, "symbol": candidate["symbol"], "strategy_family": "sell_put", "representative": candidate, "contract_count": 1}]
    for render in (render_candidate_alert, render_candidate_alert_card_markdown):
        message = render(brief, [identity])
        assert "Position Sizing：" in message
        assert "Position Sizing（" not in message
        separator = "\n" if render is render_candidate_alert_card_markdown else " · "
        assert separator.join(["当前 0.0%", "指派后 120.0%", "再卖 1 张指派后 暂不可用"]) in message
        assert "stock_value_estimated_from_avg_cost" not in message
    legacy = render_full_brief(_brief())
    assert "Position Sizing：" in legacy
    assert "Position Sizing（" not in legacy
    assert "当前 暂不可用 · 指派后 暂不可用 · 再卖 1 张指派后 暂不可用" in legacy



@pytest.mark.parametrize("render", [render_full_brief, render_fixed_report, render_fixed_report_card_markdown, render_query_brief, render_candidate_alert, render_candidate_alert_card_markdown])
@pytest.mark.parametrize("family", ["sell_put", "covered_call"])
def test_candidate_sizing_omits_carried_quote_details(render, family):
    brief = _brief()
    candidate = brief["candidates"][family][0]
    candidate["metrics"].update(
        position_sizing_basis="non_option_net_assets_before_assignment_fees.v2",
        symbol_concentration_current=0.2,
        portfolio_risk_warnings="closed_market_quote:US:2026-10-09T05:00:21Z;closed_market_quote:US:2026-10-08T23:55:40Z;closed_market_quote:HK:2026-10-08T08:00:00Z;closed_market_quote:;closed_market_quote:US:invalid-time",
    )
    original_metrics = deepcopy(candidate["metrics"])
    if render in (render_candidate_alert, render_candidate_alert_card_markdown):
        identity = build_daily_brief_candidate_identity(account="lx", market="US", symbol=candidate["symbol"], strategy_family=family)
        brief["candidate_index"] = [{"identity": identity, "symbol": candidate["symbol"], "strategy_family": family, "representative": candidate, "contract_count": 1}]
        message = render(brief, [identity])
    else:
        message = render(brief)
    assert "Position Sizing：当前 20.0%" in message
    assert "Position Sizing（" not in message
    assert "估值｜" not in message
    assert "休市沿用最近交易时段报价" not in message
    assert "最早报价" not in message
    assert candidate["metrics"] == original_metrics


def _plain_card_content(markdown: str) -> str:
    """Compare channel content while retaining line and block boundaries."""
    lines = []
    for line in markdown.splitlines():
        if line.startswith("#"):
            line = "【" + line.lstrip("# ") + "】"
        lines.append(line.replace("**", ""))
    return "\n".join(lines)


def _shared_channel_content(message: str) -> str:
    # Feishu events have their own assertions; all other channel sections stay identical.
    return re.sub(r"(?ms)^【事件】\n.*?(?=^【|^补充｜|\Z)", "", message)


@pytest.mark.parametrize("state", ["normal", "empty", "blocked", "planning", "wheel", "reminder"])
def test_fixed_blocks_and_plain_text_share_content_and_compact_sections(state) -> None:
    brief = _brief()
    if state == "normal":
        for rows in brief["candidates"].values():
            for row in rows:
                row["event_risk"] = _render_event_risk("confirmed_none")
    elif state == "empty":
        brief["candidates"] = {}
    elif state == "blocked":
        brief["actionability"] = "blocked"
    elif state == "planning":
        brief["actionability"] = "planning_only"
    elif state == "wheel":
        brief["wheel_batches"] = [{
            "symbol": "3690.HK", "direction": "call", "shares_remaining": 500,
            "status": "ready", "reason_code": "no_candidate", "recommended_contracts": 0,
        }]
    else:
        brief["data_gaps"] = [{"scope": "strategy", "strategy_family": "sell_put", "reason": "strategy_step_failed"}]
    brief["attribution_pending"] = [{
        "symbol": "3690.HK", "expiration": "2026-11-27", "strike": 80,
        "option_type": "call", "execution_key": "private-execution-id",
    }]
    original = deepcopy(brief)
    limits = {"max_items_per_account": 0} if state == "wheel" else None
    blocks = render_fixed_report_card_blocks(brief, limits=limits, context=_scheduled_context())
    card = render_fixed_report_card_markdown(brief, limits=limits, context=_scheduled_context())
    text = render_fixed_report_text(brief, limits=limits, context=_scheduled_context())
    assert card == "\n\n".join(blocks)
    assert _shared_channel_content(text) == _shared_channel_content(_plain_card_content(card))
    assert blocks and all(block.strip() == block and block for block in blocks)
    assert "状态｜10:00 批次 · 美股\n数据｜美东 10:03 / 北京 22:03" in blocks[0]
    assert "3690.HK 2026-11-27 80 CALL" in text
    assert "private-execution-id" not in text
    assert not any(token in text for token in ("#", "**", "\u200b"))
    assert brief == original
    assert_mobile_flat_markdown(card)
    _assert_no_internal_leak(text)
    if state == "blocked":
        assert "无法形成可靠决策" in text
        assert "MSFT" not in text
        assert not any(block.startswith("## 资金") for block in blocks)
    else:
        assert any(block.startswith("## 持仓\n汇总｜") for block in blocks)
        assert any(block.startswith("## 资金\n现金总额") for block in blocks)
    if state == "empty":
        assert "## CSP\n暂无合适合约" in blocks
        assert "## CC\n暂无合适合约" in blocks
        assert "## 组合增强\n暂无合适合约" not in blocks
        assert "## 组合增强" not in card
        assert "## 事件" not in card
    elif state == "planning":
        assert "仅供规划参考" in text
    elif state == "wheel":
        assert "## Wheel" in blocks
        assert "【Wheel】" in text
        assert "500 股" in text
    elif state == "reminder":
        assert "提醒｜" in text


@pytest.mark.parametrize("family", ["sell_put", "covered_call"])
@pytest.mark.parametrize("zero", [False, True])
def test_candidate_blocks_group_raw_metrics_and_preserve_zero_unknown(family, zero, monkeypatch) -> None:
    from src.application import daily_decision_brief_renderer as renderer

    brief = _brief()
    row = brief["candidates"][family][0]
    row["metrics"] = {
        "mid": 0 if zero else 5.25,
        "period_net_return": 0 if zero else 0.013,
        "net_income": 0 if zero else -12.5,
        "delta": 0 if zero else -0.24,
        "dte": 0 if zero else 32,
        "annualized_net_return_on_cash_basis": 0 if zero else 0.181,
        "annualized_net_premium_return": 0 if zero else 0.126,
    }
    row["capacity"] = {"contracts_available": 0 if zero else None}
    brief["candidates"] = {family: [row]}
    # New channels must consume raw structured fields, never legacy detail prose.
    monkeypatch.setattr(renderer, "_candidate_metric_details", lambda *a, **k: ["legacy-poison"])
    blocks = render_fixed_report_card_blocks(brief)
    candidate = next(block for block in blocks if block.startswith("**" + row["symbol"]))
    lines = candidate.splitlines()
    assert "策略排序 1" in lines[0]
    assert "legacy-poison" not in candidate
    assert ("**持有期净收益 0.0% · 净权利金 $0.00/张**" if zero else
            "**持有期净收益 1.3% · 净权利金 -$12.50/张**") in lines
    assert ("0 天" if zero else "32 天") in candidate
    assert "折算年化 " in candidate
    quote = next(line for line in lines if line.startswith("建议卖出限价 "))
    assert "建议卖出限价 —" in quote
    assert "中点" not in quote
    assert quote.endswith("最多 0 手" if zero else "最多手数暂不可用")
    assert "Position Sizing：当前 暂不可用\n指派后 暂不可用\n再卖 1 张指派后 暂不可用" in candidate
    text = render_fixed_report_text(brief)
    assert "legacy-poison" not in text
    assert _shared_channel_content(text) == _shared_channel_content(_plain_card_content("\n\n".join(blocks)))


def test_feishu_events_merge_symbols_and_dates_without_contract_details() -> None:
    brief = _brief()
    risk = _render_event_risk("confirmed_event", date="2026-11-10")
    risk["events"].append({"event_type": "ex_dividend", "event_date": "2026-11-13"})
    for family in ("sell_put", "covered_call", "combo_yield"):
        row = brief["candidates"][family][0]
        row["symbol"] = "MSFT"
        row["event_risk"] = deepcopy(risk)
    brief["candidates"]["sell_put"][1]["event_risk"] = _render_event_risk("unknown")
    original = deepcopy(brief)
    blocks = render_fixed_report_card_blocks(brief)
    event_end = next(index for index, block in enumerate(blocks) if block.startswith("## 持仓\n"))
    events = blocks[blocks.index("## 事件") + 1:event_end]
    assert events == ["MSFT｜11-10 财报；11-13 除息", "NVDA｜事件数据不完整"]
    assert brief == original
    text = render_fixed_report_text(brief)
    assert "预计 11 月 10 日发布财报" in text
    assert "早于当前 Put 到期日" in text
    brief["candidates"]["sell_put"].pop(1)
    brief["candidates"]["covered_call"][0]["event_risk"] = _render_event_risk("unknown")
    blocks = render_fixed_report_card_blocks(brief)
    event_start = blocks.index("## 事件")
    assert blocks[event_start + 1] == "MSFT｜11-10 财报；11-13 除息；事件数据不完整"
    assert blocks[event_start + 2].startswith("## 持仓\n")


@pytest.mark.parametrize("render", [render_fixed_report_card_blocks, render_candidate_alert_card_blocks])
@pytest.mark.parametrize("risk,expected", [
    (_render_event_risk("confirmed_none"), "已确认到期前无近期重要事件。"),
    (_render_event_risk("unknown"), "MSFT｜事件数据不完整"),
    ({}, "MSFT｜事件数据不完整"),
    (_render_event_risk("confirmed_event"), "MSFT｜事件数据不完整"),
    (_render_event_risk("confirmed_event", date="2026-02-30"), "MSFT｜事件数据不完整"),
    ({"user_state": "confirmed_event", "events": [{"event_type": "unknown", "event_date": "2026-11-10"}]},
     "MSFT｜事件数据不完整"),
    ({"user_state": "confirmed_event", "nearest_event": {"event_type": "split", "event_date": "2026-11-10"}},
     "MSFT｜11-10 拆股"),
])
def test_feishu_event_empty_and_incomplete_states(render, risk, expected) -> None:
    brief = _brief()
    for rows in brief["candidates"].values():
        for row in rows:
            row["symbol"] = "MSFT"
            row["event_risk"] = _render_event_risk("confirmed_none")
    brief["candidates"]["sell_put"][0]["event_risk"] = risk
    if render is render_candidate_alert_card_blocks:
        row = brief["candidates"]["sell_put"][0]
        identity = build_daily_brief_candidate_identity(account="lx", market="US", symbol="MSFT", strategy_family="sell_put")
        brief["candidate_index"] = [{"identity": identity, "symbol": "MSFT", "strategy_family": "sell_put",
                                     "representative": row, "contract_count": 1}]
        blocks = render(brief, [identity])
    else:
        blocks = render(brief)
    start = blocks.index("## 事件") + 1
    end = next(index for index in range(start, len(blocks)) if blocks[index].startswith("## "))
    assert blocks[start:end] == [expected]


def test_event_block_identifies_symbols_and_preserves_candidate_ranks() -> None:
    brief = _brief()
    for rows in brief["candidates"].values():
        for row in rows:
            row["event_risk"] = _render_event_risk("confirmed_none")
    rows = brief["candidates"]["sell_put"]
    rows[0]["rank"] = 7
    rows[0]["event_risk"] = _render_event_risk("confirmed_event", date="2026-08-05")
    rows[1]["rank"] = 3
    rows[1]["event_risk"] = _render_event_risk("unknown")
    diff = {"changes": [{"change_type": "candidate_added", "action": _nvda_candidate_action()}]}
    blocks = render_fixed_report_card_blocks(brief, diff=diff)
    candidate_blocks = [block for block in blocks[:blocks.index("## 事件")] if block.startswith("**") and " Put（" in block.splitlines()[0]]
    assert candidate_blocks[0].startswith("**NVDA｜08-21 $100 Put（策略排序 3）**")
    assert candidate_blocks[1].startswith("**MSFT｜08-21 $400 Put（策略排序 7）**")
    event_blocks = blocks[blocks.index("## 事件") + 1:]
    event = "\n\n".join(event_blocks)
    assert event_blocks[:2] == ["NVDA｜事件数据不完整", "MSFT｜08-05 财报"]
    assert "已确认到期前无近期重要事件" not in event
    from src.application.channels.feishu_notification_renderer import render_feishu_notification_card

    envelope = render_feishu_notification_card(
        markdown="\n\n".join(blocks), markdown_blocks=blocks,
        fallback_text=render_fixed_report(brief, diff=diff), fallback_open_id="ou_preview",
    )
    elements = envelope["transport"]["content"]["body"]["elements"]
    event_index = blocks.index("## 事件")
    for offset in range(2):
        element = elements[event_index + 1 + offset]
        assert element["content"] == event_blocks[offset]
        assert element["margin"] == "0px 0px 0px 0px"
    text = render_fixed_report_text(brief, diff=diff)
    text_events = text.split("【事件】\n\n", 1)[1].split("【持仓】", 1)[0]
    assert text_events.startswith("CC\n已确认到期前无近期重要事件。")
    assert "NVDA｜08-21 $100 Put（策略排序 3）\n事件数据不完整" in text_events
    assert "MSFT｜08-21 $400 Put（策略排序 7）\n预计 8 月 5 日发布财报" in text_events
    assert text_events.count("下单前复核事件和报价。") == 1
    assert text_events.index("NVDA｜08-21") < text_events.index("MSFT｜08-21")
    assert "#1" not in event
    assert "AAPL" not in event and "TSLA" not in event
    assert all("预计 8 月" not in block for block in candidate_blocks)


def test_alert_blocks_follow_selected_identities_order_and_preserve_ranks_and_omissions() -> None:
    brief = _brief()
    brief["candidate_index"] = []
    identities = []
    for rank, symbol in ((8, "PDD"), (4, "FUTU"), (9, "MSFT"), (2, "NVDA")):
        row = _candidate(rank=rank, symbol=symbol, option_type="put", expiration="2026-08-21", strike=100, capacity=0)
        identity = build_daily_brief_candidate_identity(account="lx", market="US", symbol=symbol, strategy_family="sell_put")
        identities.append(identity)
        brief["candidate_index"].append({"identity": identity, "symbol": symbol, "strategy_family": "sell_put", "representative": row, "contract_count": 1})
    selected = [identities[1], identities[0], identities[2], identities[3]]
    blocks = render_candidate_alert_card_blocks(brief, selected)
    card = render_candidate_alert_card_markdown(brief, selected)
    text = render_candidate_alert_text(brief, selected)
    assert card == "\n\n".join(blocks)
    assert _shared_channel_content(text) == _shared_channel_content(_plain_card_content(card))
    candidates = [block for block in blocks[:blocks.index("## 事件")] if block.startswith("**")]
    assert [block.splitlines()[0] for block in candidates] == [
        "**NVDA｜08-21 $100 Put（策略排序 2）**",
        "**FUTU｜08-21 $100 Put（策略排序 4）**",
        "**PDD｜08-21 $100 Put（策略排序 8）**",
    ]
    assert "CSP 本轮 4 个候选，入选 3 个，另有 1 个未展开" in text
    assert "MSFT" not in text
    assert "【持仓】" not in text and "## CC" not in card
    event_blocks = blocks[blocks.index("## 事件") + 1:]
    event = "\n\n".join(event_blocks)
    assert "FUTU｜事件数据不完整" in event
    assert "PDD｜事件数据不完整" in event
    assert "#1" not in event
    assert_mobile_flat_markdown(card)
    for render in (render_candidate_alert_card_blocks, render_candidate_alert_text):
        with pytest.raises(ValueError, match="absent"):
            render(brief, ["missing-identity"])


def test_fact_review_blocks_share_content_without_becoming_trade_advice(monkeypatch) -> None:
    from src.application import daily_decision_brief_renderer as renderer

    view = build_daily_brief_user_view(_brief(), delivery_kind="fixed_report")
    view["positions"] = [{
        "display_kind": "fact_review", "title": "PDD · CSP · 08-21 $100 Put",
        "status": "需核查", "details": ["持仓事实证据不完整"],
    }]
    view["position_total"] = view["position_actionable_total"] = view["position_review_total"] = 1
    monkeypatch.setattr(renderer, "build_daily_brief_user_view", lambda *a, **k: view)
    blocks = render_fixed_report_card_blocks({})
    text = render_fixed_report_text({})
    assert "## 持仓提醒（非交易建议）" in blocks
    assert "说明｜持仓事实证据不完整" in text
    assert "当前没有需要交易处理的持仓" in text
    assert "建议平仓" not in text
    assert _shared_channel_content(text) == _shared_channel_content(_plain_card_content("\n\n".join(blocks)))


def test_failure_plain_text_preserves_legacy_content_and_markdown() -> None:
    brief = _brief()
    markdown = render_fixed_failure(brief, context=_scheduled_context())
    assert markdown == "\n".join([
        "# OM · 决策简报 · lx", "\u200b", "状态｜数据异常 · 10:00 批次失败", "市场｜美股",
        "结论｜本轮策略扫描未形成可靠结果，无法生成正常报告。",
        "后续｜下一计划扫描会继续尝试；本批次有效期内恢复后补发完整报告。",
    ])
    text = render_fixed_failure_text(brief, context=_scheduled_context())
    assert text == _plain_card_content(markdown.replace("\u200b", ""))
    assert not any(token in text for token in ("#", "**", "\u200b"))


@pytest.mark.parametrize("render", [
    render_fixed_report_card_blocks, render_candidate_alert_card_blocks,
    render_fixed_report_text, render_candidate_alert_text, render_fixed_failure_text,
])
def test_new_render_apis_keep_account_scoped_phase_observability(render) -> None:
    from src.application.multi_tick_audit import daily_brief_timing_scope

    events = []

    class Runlog:
        def safe_event(self, event, status, **kwargs):
            events.append((event, status, kwargs))

    args = (_brief(), []) if render in (render_candidate_alert_card_blocks, render_candidate_alert_text) else (_brief(),)
    with daily_brief_timing_scope(runlog=Runlog(), account="sy", market="US"):
        render(*args)
    phases = [(status, fields["data"]) for event, status, fields in events
              if event == "daily_brief_phase" and fields["data"].get("operation") == render.__name__]
    assert [status for status, _ in phases] == ["start", "ok"]
    assert all(data["phase"] == "render" and data["account"] == "sy" and data["market"] == "US"
               for _, data in phases)


@pytest.mark.parametrize('alert', [False, True])
def test_wechat_text_retains_length_budget_and_plain_truncation_notice(alert: bool) -> None:
    brief = _brief()
    identities = []
    brief['candidate_index'] = []
    rows = []
    for n in range(3):
        symbol = f'LONG{n}' + 'X' * 5000
        row = _candidate(rank=n+1, symbol=symbol, option_type='put', expiration='2026-08-21', strike=100+n, capacity=1)
        rows.append(row)
        identity = f'oversized-render-fixture-{n}'
        identities.append(identity)
        brief['candidate_index'].append({'identity': identity, 'symbol': symbol, 'strategy_family': 'sell_put', 'representative': row, 'contract_count': 1})
    brief['candidates'] = {'sell_put': rows, 'covered_call': [], 'combo_yield': []}
    # Missing event evidence repeats these long identities in required gap blocks.
    with pytest.raises(ValueError, match="render_unavailable"):
        render_candidate_alert_text(brief, identities) if alert else render_fixed_report_text(brief)
    for row in rows:
        row['event_risk'] = _render_event_risk('confirmed_none')
    text = render_candidate_alert_text(brief, identities) if alert else render_fixed_report_text(brief)
    assert len(text) <= 12_000
    assert '展示范围｜正文大小限制：撤去' in text
    assert '消息已按总长度上限截断' not in text
    assert not any(line.startswith(('#', '- ')) for line in text.splitlines())
    assert '**' not in text and '\u200b' not in text


@pytest.mark.parametrize('alert', [False, True])
def test_mixed_event_family_scopes_normal_conclusion_to_confirmed_contract(alert: bool) -> None:
    brief = _brief()
    identities = []
    brief['candidate_index'] = []
    rows = brief['candidates']['sell_put']
    for n, row in enumerate(rows):
        row['event_risk'] = _render_event_risk('unknown' if n == 0 else 'confirmed_none')
        identity = build_daily_brief_candidate_identity(account='lx', market='US', symbol=row['symbol'], strategy_family='sell_put')
        identities.append(identity)
        brief['candidate_index'].append({'identity': identity, 'symbol': row['symbol'], 'strategy_family': 'sell_put', 'representative': row, 'contract_count': 1})
    brief['candidates'] = {'sell_put': rows, 'covered_call': [], 'combo_yield': []}
    if alert:
        card = render_candidate_alert_card_markdown(brief, identities)
        text = render_candidate_alert_text(brief, identities)
    else:
        card = render_fixed_report_card_markdown(brief)
        text = render_fixed_report_text(brief)
    event = card.split('## 事件', 1)[1].split('\n\n## ', 1)[0]
    assert event.strip() == 'MSFT｜事件数据不完整'
    legacy_event = text.split('【事件】', 1)[1]
    assert 'MSFT｜08-21 $400 Put（策略排序 1）' in legacy_event
    assert 'NVDA｜08-21 $100 Put（策略排序 2）' in legacy_event
    assert 'CSP：已确认' not in legacy_event
    assert '无法' in legacy_event and '已确认' in legacy_event


def test_wechat_event_groups_separate_contracts_and_explanation_clauses() -> None:
    from src.application.daily_decision_brief_renderer import _render_candidate_event_card

    markdown = False
    identities = [
        "3690.HK｜01-28 HK$70 Put（策略排序 1）",
        "9992.HK｜01-28 HK$132.5 Put（策略排序 2）",
        "0700.HK｜01-28 HK$380 Put（策略排序 3）",
        "0700.HK｜组合增强｜01-28 HK$390 Put / 01-28 HK$470 Call（策略排序 1）",
    ]
    normal = "已确认到期前无近期重要事件；下单前复核报价。"
    csp = "预计 11 月 18 日发布财报，早于当前 Put 到期日，位于到期前 6 个自然日硬窗口之外，不触发财报过滤；执行前仍需复核事件和报价。"
    combo = csp.replace("早于当前 Put 到期日", "早于当前 Put 到期日、早于当前 Call 到期日")
    rows = [
        {"family": "sell_put" if n < 3 else "combo_yield", "event_identity": identity,
         "event_normal": n < 2, "event_line": (normal, normal, csp, combo)[n]}
        for n, identity in enumerate(identities)
    ]
    groups = _render_candidate_event_card(rows, compact=True, markdown=markdown)
    assert len(groups) == 4
    assert groups[-1] == "下单前复核事件和报价。"
    assert "\n".join(groups).count("复核") == 1
    for n, identity in enumerate(identities[:2]):
        assert groups[0].splitlines()[n] == (f"**{identity}**" if markdown else identity)
    for group, expected, labels in zip(groups, (normal, csp, combo), (2, 1, 1)):
        body = group.splitlines()[labels:]
        assert "".join(body) == expected.rpartition("；")[0] + "。"
    assert "硬窗口之外，\n不触发财报过滤。" in groups[1]
    assert "早于当前 Call 到期日" in groups[2]
    if not markdown:
        assert "**" not in "\n".join(groups)


@pytest.mark.parametrize("render", [render_fixed_report, render_fixed_report_card_markdown, render_fixed_report_text])
def test_many_symbol_gaps_are_grouped_without_evicting_candidates(render):
    brief = _brief()
    brief['data_gaps'] = [
        {**_strategy_partial_data_gap(f'SYM{i}', strategy_family='sell_put',
                                    reason_code='term_matched_rv_unavailable'),
         'expiration': f'2026-12-{day:02d}'}
        for i in range(80) for day in range(1, 20)
    ]
    before = deepcopy(brief)
    message = render(brief)
    assert '等 80 个标的' in message
    assert message.count('历史波动率数据不足') == 1
    assert 'SYM79' not in message
    assert '正文大小限制' not in message
    assert 'NVDA' in message
    assert len(message) < 12000
    assert brief == before


def test_non_actionable_internal_notices_do_not_expand_query():
    brief = _brief()
    brief['data_gaps'] = [
        {'symbol': f'SYM{i}', 'strategy_family': 'sell_put', 'scope': 'strategy',
         'severity': 'warning', 'actionable': False, 'reason': reason,
         'outcome': 'success_empty'}
        for i in range(80) for reason in (
            'earnings_soft_coverage_partial', 'strategy_status_projection_mismatch', 'no_contract_rows')
    ]
    view = build_daily_brief_user_view(brief)
    assert not any('SYM' in line for line in view['reminders'])
    assert len(view['reminders']) < 5


def test_scoped_failure_is_grouped_but_not_reported_as_clean_zero():
    from src.application.daily_decision_brief_renderer import _strategy_failure_reminders
    rows = [{'symbol': f'SYM{i}', 'family': family}
            for i in range(20) for family in ('sell_put', 'covered_call')]
    notices = _strategy_failure_reminders(rows)
    assert len(notices) == 2
    assert all('等 20 个标的' in notice and '扫描失败' in notice for notice in notices)
    assert 'CSP' in notices[0] and 'CC' in notices[1]


def test_settlement_is_only_in_funds_and_preserves_available_candidates():
    brief = _settlement_pending_brief()
    brief['candidates'] = _brief()['candidates']
    message = render_fixed_report_card_markdown(brief)
    assert message.count('期权平仓待结算确认') == 1
    assert message.index('期权平仓待结算确认') > message.index('## 资金')
    assert 'NVDA' in message


def test_pending_collateral_groups_symbols_but_preserves_currency_totals():
    from src.application.daily_decision_brief_renderer import _fund_views

    funds = {"cash_secured_pending_by_symbol_by_ccy": {
        f"TEST{index}": {"USD": 1000, "HKD": 2000} for index in range(10)
    }}
    text = "\n".join(_fund_views({"funds": funds}))
    assert "$10,000.00（未计入可用资金）" in text
    assert "HK$20,000.00（未计入可用资金）" in text
    assert text.count("归属未定，已保守扣留担保") == 2
    assert "TEST0、TEST1、TEST2" in text
    assert "TEST3" not in text


def test_settlement_combines_gap_and_fund_scopes_without_losing_currency():
    brief = _settlement_pending_brief()
    brief.setdefault('funds', {})['cash_secured_unavailable_by_symbol'] = {
        'OTHER': 'option_close_settlement_pending', 'FUTU': 'option_close_settlement_pending'}
    brief['funds']['cash_secured_unavailable_by_ccy'] = {'USD': ['OTHER'], 'HKD': ['FUTU']}
    message = render_fixed_report_card_markdown(brief)
    assert 'OTHER 期权平仓待结算确认（USD）' in message
    assert 'FUTU 期权平仓待结算确认（HKD）' in message
    assert message.count('期权平仓待结算确认') == 2


def _wheel_coverage_copy_brief():
    brief = _hk_assigned_wheel_brief()
    base = brief['wheel_batches'][0]
    brief['wheel_batches'] = []
    for index, shares in enumerate((200, 100, 300, 100)):
        row = deepcopy(base)
        row.update(symbol='0700.HK', wheel_branch_id=f'copy-{index}',
                   position_lot_id=f'stock-{index}', shares_remaining=shares,
                   assignment_price=400 + index, assigned_at_ms=1000 + index,
                   status='ready', reason_code='no_candidate', reason_codes=[])
        row['coverage'].update(status='none', target_shares=shares, committed_shares=0,
                               reserved_shares=0, available_shares=shares, reason_codes=[])
        if index == 3:
            row.update(status='call_open', reason_code='wheel_call_open')
            row['coverage'].update(status='full', committed_shares=shares, available_shares=0)
            row['active_option_contracts'] = [{'underlying_symbol':'0700.HK', 'option_type':'call',
                'expiration_ymd':'2026-12-30', 'strike':460}]
        brief['wheel_batches'].append(row)
    return brief


@pytest.mark.parametrize('render', [render_fixed_report, render_fixed_report_card_markdown,
                                    render_fixed_report_text, render_query_brief])
def test_wheel_uncovered_summary_and_covered_single_line_preserve_source(render):
    brief = _wheel_coverage_copy_brief()
    original = deepcopy(brief)
    message = render(brief, limits={'max_items_per_account':0}, context=_scheduled_context())
    assert message.count('0700.HK｜未覆盖 600 股') == 1
    assert message.count('暂无合适合约') >= 1
    assert '0700.HK｜100 股｜2026-12-30 460 Call' in message
    assert message.index('未覆盖 600 股') < message.index('100 股｜2026-12-30')
    assert '分支 copy-' not in message and 'CC 覆盖' not in message
    assert 'Wheel Call' not in message and '400P' not in message
    assert brief == original
    view = build_daily_brief_user_view(brief, delivery_kind='fixed_report', limits={'max_items_per_account':0})
    assert view['wheel_batches'][0]['display_branch_ids'] == ['copy-0', 'copy-1', 'copy-2']
    assert view['wheel_batches'][1]['details'] == []


@pytest.mark.parametrize('status', ['data_unavailable', 'failed', 'linkage_unresolved'])
def test_fully_covered_abnormal_status_is_not_compressed(status):
    brief = _wheel_coverage_copy_brief()
    row = brief['wheel_batches'][-1]
    brief['wheel_batches'] = [row]
    row.update(status=status, reason_code=None, reason_codes=[])
    view = build_daily_brief_user_view(brief, delivery_kind='fixed_report', limits={'max_items_per_account':0})
    item = view['wheel_batches'][0]
    assert not item['compact_line']
    assert item['details']
    assert '覆盖期权：2026-12-30 460 Call' in item['details']


@pytest.mark.parametrize('difference', ['broker', 'currency', 'account', 'reason', 'duplicate'])
def test_wheel_summary_preserves_scope_reason_and_branch_isolation(difference):
    brief = _wheel_coverage_copy_brief()
    brief['wheel_batches'] = brief['wheel_batches'][:2]
    first, second = brief['wheel_batches']
    if difference in {'broker', 'currency', 'account'}:
        second[difference] = 'other'
    elif difference == 'reason':
        second['reason_code'] = 'data_unavailable'
    else:
        second['wheel_branch_id'] = first['wheel_branch_id']
    view = build_daily_brief_user_view(brief, delivery_kind='query', limits={'max_items_per_account':0})
    assert len(view['wheel_batches']) == 2


@pytest.mark.parametrize('same_contract', [False, True])
def test_covered_wheel_groups_only_the_same_contract(same_contract):
    brief = _wheel_coverage_copy_brief()
    first = brief['wheel_batches'][-1]
    second = deepcopy(first)
    second.update(wheel_branch_id='covered-other', position_lot_id='stock-other',
                  assignment_price=450, assigned_at_ms=2000)
    if not same_contract:
        second['active_option_contracts'][0]['strike'] = 470
    brief['wheel_batches'] = [first, second]
    view = build_daily_brief_user_view(brief, delivery_kind='fixed_report', limits={'max_items_per_account':0})
    assert len(view['wheel_batches']) == (1 if same_contract else 2)
    if same_contract:
        assert view['wheel_batches'][0]['title'] == '0700.HK · 200 股 · 2026-12-30 460 Call'
        assert view['wheel_batches'][0]['display_branch_ids'] == ['copy-3', 'covered-other']


def test_wheel_gap_reminders_and_reason_text_cover_settlement_allocation_and_lock_overlap():
    from src.application.daily_decision_brief_renderer import _wheel_gap_reminders, _wheel_reason_text

    alloc_text = _wheel_reason_text('wheel_call_settlement_allocation_pending')
    overlap_text = _wheel_reason_text('broker_ledger_stock_lock_overlap_unproven')
    assert alloc_text != 'wheel_call_settlement_allocation_pending'
    assert overlap_text != 'broker_ledger_stock_lock_overlap_unproven'
    assert '交割归属' in alloc_text
    assert '锁股' in overlap_text

    reminders = _wheel_gap_reminders({
        'wheel_batches': [
            {
                'symbol': '3690.HK',
                'direction': 'call',
                'reason_codes': ['wheel_call_settlement_allocation_pending'],
            },
            {
                'symbol': '0700.HK',
                'direction': 'call',
                'reason_codes': ['broker_ledger_stock_lock_overlap_unproven'],
            },
        ]
    })
    assert any('3690.HK Wheel Call' in line and alloc_text in line for line in reminders), reminders
    assert any('0700.HK Wheel Call' in line and overlap_text in line for line in reminders), reminders


@pytest.mark.parametrize("family,option_type", [("sell_put", "put"), ("covered_call", "call")])
def test_opening_strategy_displays_at_most_one_representative_per_symbol(
    family: str, option_type: str,
) -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {
        "sell_put": [],
        "covered_call": [],
        "combo_yield": [],
        "wheel": [],
    }
    brief["candidates"][family] = [
        _candidate(rank=1, symbol="NVDA", option_type=option_type, expiration="2026-08-21", strike=100, capacity=2),
        _candidate(rank=2, symbol="MSFT", option_type=option_type, expiration="2026-08-21", strike=400, capacity=1),
        _candidate(rank=3, symbol="MSFT", option_type=option_type, expiration="2026-09-18", strike=390, capacity=1),
        _candidate(rank=4, symbol="NVDA", option_type=option_type, expiration="2026-09-18", strike=95, capacity=2),
    ]

    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert [(row["symbol"], row["rank"]) for row in view["candidates"]] == [("NVDA", 1), ("MSFT", 2)]
    assert view["candidate_omissions"] == []

    for render in (render_fixed_report, render_fixed_report_card_markdown, render_fixed_report_text, render_full_brief, render_query_brief):
        message = render(brief, context=_scheduled_context())
        assert "$100" in message
        assert "$400" in message
        assert "$390" not in message
        assert "$95" not in message
        assert "未展开" not in message


def test_single_symbol_multiple_csp_contracts_omits_shared_cash_reminder_and_remainder() -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {
        "sell_put": [
            _candidate(rank=1, symbol="NVDA", option_type="put", expiration="2026-08-21", strike=100, capacity=2),
            _candidate(rank=2, symbol="NVDA", option_type="put", expiration="2026-09-18", strike=95, capacity=2),
            _candidate(rank=3, symbol="NVDA", option_type="put", expiration="2026-10-16", strike=90, capacity=2),
        ],
        "covered_call": [],
        "combo_yield": [],
        "wheel": [],
    }

    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report")
    assert [(row["symbol"], row["rank"]) for row in view["candidates"]] == [("NVDA", 1)]
    assert view["candidate_omissions"] == []
    assert "多个候选共享同一现金额度，手数不能相加" not in view["reminders"]
    assert "多个候选共享同一现金额度，手数不能相加" not in view["fixed_report_reminders"]


def test_opening_strategy_omission_counts_distinct_symbol_representatives() -> None:
    brief = _brief()
    brief["positions"] = []
    brief["candidates"] = {
        "sell_put": [
            _candidate(rank=1, symbol="NVDA", option_type="put", expiration="2026-08-21", strike=100, capacity=2),
            _candidate(rank=2, symbol="PDD", option_type="put", expiration="2026-08-21", strike=120, capacity=1),
            _candidate(rank=3, symbol="FUTU", option_type="put", expiration="2026-08-21", strike=80, capacity=1),
            _candidate(rank=4, symbol="GOOGL", option_type="put", expiration="2026-08-21", strike=160, capacity=1),
            _candidate(rank=5, symbol="NVDA", option_type="put", expiration="2026-09-18", strike=95, capacity=2),
        ],
        "covered_call": [],
        "combo_yield": [],
        "wheel": [],
    }

    top3 = build_daily_brief_user_view(brief, delivery_kind="fixed_report", limits={"max_candidates_per_strategy": 3})
    assert [row["symbol"] for row in top3["candidates"]] == ["NVDA", "PDD", "FUTU"]
    assert top3["candidate_omissions"] == ["CSP 本轮 4 个候选，入选 3 个，另有 1 个未展开"]

    top5 = build_daily_brief_user_view(brief, delivery_kind="fixed_report", limits={"max_candidates_per_strategy": 5})
    assert [row["symbol"] for row in top5["candidates"]] == ["NVDA", "PDD", "FUTU", "GOOGL"]
    assert top5["candidate_omissions"] == []


def test_daily_brief_reports_contain_no_combo_yield_copy() -> None:
    forbidden_re = re.compile(
        r"组合增强|组合收益|Combo Yield|combo_yield|SP\+LC|CC\+LP|领口|双腿增强|长 Call Delta"
    )
    brief = _brief()
    brief["positions"] = [
        {
            **deepcopy(brief["positions"][0]),
            "strategy_family": "sell_put",
            "leg_role": None,
        }
    ]
    identity = build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="MSFT",
        strategy_family="sell_put",
    )
    representative = deepcopy(brief["candidates"]["sell_put"][0])
    representative["strategy_family"] = "sell_put"
    brief["candidate_index"] = [
        {
            "identity": identity,
            "symbol": "MSFT",
            "strategy_family": "sell_put",
            "representative": representative,
            "contract_count": 1,
        }
    ]

    for output in (
        render_fixed_report(brief, context=_scheduled_context()),
        render_fixed_report_card_markdown(brief, context=_scheduled_context()),
        render_fixed_report_text(brief, context=_scheduled_context()),
        render_candidate_alert(brief, [identity], context=_scheduled_context()),
        render_full_brief(brief, context=_scheduled_context()),
        render_query_brief(brief, context=_scheduled_context()),
    ):
        assert forbidden_re.search(output) is None, f"Retired combo copy leaked: {output}"

    # Historical open combo_yield position still renders in 持仓 section ONLY, never in candidate sections.
    legacy_brief = _brief()
    legacy_brief["positions"][0].update(
        {
            "strategy_family": "combo_yield",
            "leg_role": "participation_call",
            "option_type": "call",
            "recommendation_state": "close",
            "notification_eligible": True,
        }
    )
    legacy_report = render_fixed_report(legacy_brief, context=_scheduled_context())
    candidate_part, position_part = legacy_report.split("## 持仓", 1)
    assert forbidden_re.search(candidate_part) is None
    assert "组合增强（Call 侧）" in position_part


def test_covered_call_close_position_header_omits_cc_label() -> None:
    brief = _brief()
    brief["market"] = "HK"
    brief["positions"] = [
        {
            "symbol": "3690.HK",
            "strategy_family": "covered_call",
            "expiration": "2026-12-30",
            "strike": 82.5,
            "option_type": "call",
            "recommendation_state": "close",
            "notification_eligible": True,
            "evaluation_status": "evaluated",
            "quote_status": "priced",
            "metrics": {
                "ask": 0.19,
                "estimated_pnl_if_close_net": 808.0,
                "net_capture_ratio": 0.874,
                "remaining_max_annualized_return": 0.06,
                "capital_basis": 33450.0,
            },
        }
    ]

    view = build_daily_brief_user_view(brief, delivery_kind="fixed_report", context=_scheduled_context())
    assert view["positions"][0]["title"] == "3690.HK · 12-30 HK$82.5 Call"
    assert view["positions"][0]["holding"] == "3690.HK · 12-30 HK$82.5 Call"

    card_markdown = render_fixed_report_card_markdown(brief, context=_scheduled_context())
    assert "**1｜3690.HK｜12-30 HK$82.5 Call｜建议平仓**" in card_markdown
    assert (
        "参考｜买回参考价 HK$0.19 · 预计锁定损益 +HK$808.00 · 净兑现比例 87.4% · "
        "剩余最高年化 6.0% · Call 标的市值代理 HK$33,450.00"
    ) in card_markdown
    assert "｜CC｜" not in card_markdown

    plain_text = render_fixed_report_text(brief, context=_scheduled_context())
    assert "1｜3690.HK｜12-30 HK$82.5 Call｜建议平仓" in plain_text
    assert "｜CC｜" not in plain_text

    for output in (
        render_fixed_report(brief, context=_scheduled_context()),
        render_full_brief(brief, context=_scheduled_context()),
        render_query_brief(brief, context=_scheduled_context()),
    ):
        assert "**3690.HK｜12-30 HK$82.5 Call｜建议平仓**" in output
        assert "｜CC｜" not in output


@pytest.mark.parametrize("ratio,threshold,expected", [
    (None, None, "占组合暂不可用"),
    (0.008, None, "占组合 0.80%"),
    (0.01, None, "占组合 1.00%"),
    (0.010001, None, "⚠️ 占组合 1.00%"),
    (0.0102, None, "⚠️ 占组合 1.02%"),
    (0.048, None, "⚠️ 占组合 4.80%"),
    (0.048, 0.05, "占组合 4.80%"),
    (0.048, 0.025, "⚠️ 占组合 4.80%"),
])
def test_csp_loss_is_one_inline_metric_in_reports_and_alerts(ratio, threshold, expected):
    brief = _brief()
    row = brief["candidates"]["sell_put"][0]
    row["metrics"].update(max_loss_per_contract=9670, max_loss_nav_pct_per_contract=ratio)
    brief["candidates"] = {"sell_put": [row]}
    identity = build_daily_brief_candidate_identity(
        account="lx", market="US", symbol=row["symbol"], strategy_family="sell_put")
    brief["candidate_index"] = [{"identity": identity, "symbol": row["symbol"], "strategy_family": "sell_put",
                                 "representative": row, "contract_count": 1}]
    limits = {"csp_max_loss_nav_warning_threshold": threshold} if threshold else {}
    for render in (render_full_brief, render_fixed_report, render_fixed_report_card_markdown,
                   render_fixed_report_text, render_query_brief, render_candidate_alert,
                   render_candidate_alert_card_markdown, render_candidate_alert_text):
        args = ([identity],) if render in (render_candidate_alert, render_candidate_alert_card_markdown,
                                          render_candidate_alert_text) else ()
        text = render(brief, *args, limits=limits)
        assert text.count("最大亏损") == 1
        assert f"最大亏损 $9,670/张（{expected}）" in text
        assert text.index("折算年化") < text.index("最大亏损") < text.index("Position Sizing")
        assert "最高获利" not in text


def test_csp_loss_legacy_and_other_families_and_hkd():
    brief = _brief()
    brief["candidates"]["covered_call"][0]["metrics"]["max_loss_per_contract"] = 500
    for render in (render_full_brief, render_fixed_report_card_markdown):
        assert "最大亏损" not in render(brief)
    row = brief["candidates"]["sell_put"][0]
    row["metrics"].update(currency="HKD", max_loss_per_contract=49873.25)
    for render in (render_full_brief, render_fixed_report_card_markdown):
        assert "最大亏损 HK$49,873.25/张（占组合暂不可用）" in render(brief)


@pytest.mark.parametrize(
    "market,direction,premium,annualized,expected_line",
    [
        ("HK", "call", 5301.0, 0.184, "本轮预计净权利金｜HK$5,301.00（折算年化 18.4%）"),
        ("HK", "put", 5301.0, 0.225, "本轮预计净权利金｜HK$5,301.00（折算年化 22.5%）"),
        ("US", "call", 185.0, 0.1526, "本轮预计净权利金｜$185.00（折算年化 15.3%）"),
        ("US", "put", 185.0, 0.204, "本轮预计净权利金｜$185.00（折算年化 20.4%）"),
        ("HK", "call", 0.0, 0.0, "本轮预计净权利金｜HK$0.00（折算年化 0.0%）"),
        ("US", "put", 0.0, -0.0, "本轮预计净权利金｜$0.00（折算年化 0.0%）"),
        ("HK", "call", -50.0, -0.052, "本轮预计净权利金｜-HK$50.00（折算年化 -5.2%）"),
        ("US", "put", -12.5, -0.052, "本轮预计净权利金｜-$12.50（折算年化 -5.2%）"),
    ],
)
def test_wheel_premium_annualized_renders_consistently_across_channels(
    market: str,
    direction: str,
    premium: float,
    annualized: float,
    expected_line: str,
) -> None:
    from src.application.channels.feishu_notification_renderer import (
        feishu_notification_visible_markdown,
        render_feishu_notification_card,
    )
    from src.application.daily_decision_brief_renderer import select_daily_brief_notification

    brief = _brief()
    brief["market"] = market
    brief["candidates"] = {}
    brief["positions"] = []
    symbol = "0700.HK" if market == "HK" else "NVDA"
    currency = "HKD" if market == "HK" else "USD"
    branch_id = f"wheel-{direction}-1"
    row: dict[str, object] = {
        "account": "lx",
        "wheel_branch_id": branch_id,
        "position_lot_id": "lot-1" if direction == "call" else "",
        "direction": direction,
        "symbol": symbol,
        "currency": currency,
        "status": "ready",
        "recommended_contracts": 1,
        "sell_limit": 5.3,
        "quote_observed_at_utc": "2026-07-31T14:00:00Z",
        "expiration": "2026-08-21",
        "strike": 100,
    }
    if direction == "call":
        row.update(
            shares_remaining=100,
            candidate_call_net_premium=premium,
            annualized_net_premium_return=annualized,
            projected_lifecycle_net_pnl_if_called=1320.0,
            projected_lifecycle_pnl_scope="cumulative_after_this_call",
        )
    else:
        row.update(
            remaining_contracts=1,
            principal_anchor=10_500.0,
            candidate_put_net_premium=premium,
            annualized_net_return_on_cash_basis=annualized,
            replenishment_cash_remainder=684.0,
        )
    brief["wheel_batches"] = [row]
    identity = build_daily_brief_candidate_identity(
        account="lx", market=market, symbol=symbol, strategy_family="wheel", wheel_branch_id=branch_id,
    )
    brief["candidate_index"] = [{
        "identity": identity, "symbol": symbol, "strategy_family": "wheel",
        "representative": row, "contract_count": 1,
    }]

    for render in (
        render_fixed_report,
        render_fixed_report_card_markdown,
        render_fixed_report_text,
        render_query_brief,
        render_full_brief,
    ):
        output = render(brief, context=_scheduled_context())
        assert expected_line in output
        # §5.3: lifecycle / cumulative P&L and replenishment remainder must not be annualized.
        if direction == "call":
            assert f"本轮行权后预计累计净收益｜{'HK$' if market == 'HK' else '$'}1,320.00" in output
            assert "本轮行权后预计累计净收益｜" + ("HK$" if market == "HK" else "$") + "1,320.00（" not in output
        else:
            assert f"预计补仓后剩余现金｜{'HK$' if market == 'HK' else '$'}684.00" in output
            assert "预计补仓后剩余现金｜" + ("HK$" if market == "HK" else "$") + "684.00（" not in output

    for render in (
        render_candidate_alert,
        render_candidate_alert_card_markdown,
        render_candidate_alert_text,
    ):
        assert expected_line in render(brief, [identity], context=_scheduled_context())

    selection = select_daily_brief_notification(
        brief, delivery_kind="fixed_report", context=_scheduled_context(),
    )
    assert expected_line in selection["text"]  # WeChat plain text path
    card_envelope = render_feishu_notification_card(
        markdown="\n\n".join(selection["markdown_blocks"]),
        markdown_blocks=selection["markdown_blocks"],
        fallback_text=selection["text"],
        fallback_open_id="ou_test_receiver",
        preserve_blocks=True,
    )
    visible = feishu_notification_visible_markdown(card_envelope)
    assert visible
    assert all(expected_line in body for body in visible)
    assert expected_line in card_envelope["fallback"]["markdown"]


@pytest.mark.parametrize("bad_annualized", [None, float("nan"), float("inf"), float("-inf"), "bad", True, False])
@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_premium_omits_annualized_when_missing_or_invalid_and_never_fabricates_zero(
    direction: str,
    bad_annualized: object,
) -> None:
    brief = _brief()
    brief["market"] = "HK"
    brief["candidates"] = {}
    brief["positions"] = []
    field = "annualized_net_premium_return" if direction == "call" else "annualized_net_return_on_cash_basis"
    other_field = "annualized_net_return_on_cash_basis" if direction == "call" else "annualized_net_premium_return"
    row: dict[str, object] = {
        "account": "lx",
        "wheel_branch_id": f"wheel-{direction}-bad",
        "direction": direction,
        "symbol": "0700.HK",
        "currency": "HKD",
        "status": "ready",
        "recommended_contracts": 1,
        "sell_limit": 5.3,
        "quote_observed_at_utc": "2026-07-31T14:00:00Z",
        "expiration": "2026-08-21",
        "strike": 100,
        "candidate_call_net_premium" if direction == "call" else "candidate_put_net_premium": 5301.0,
        other_field: 0.33,  # Opposite-direction field must be ignored.
    }
    if bad_annualized is not None:
        row[field] = bad_annualized
    brief["wheel_batches"] = [row]

    for render in (render_fixed_report, render_fixed_report_card_markdown, render_fixed_report_text, render_query_brief):
        output = render(brief, context=_scheduled_context())
        assert "本轮预计净权利金｜HK$5,301.00" in output
        assert "折算年化" not in output
        assert "0.0%" not in output


@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_omits_premium_and_annualized_when_premium_missing(direction: str) -> None:
    brief = _brief()
    brief["market"] = "HK"
    brief["candidates"] = {}
    brief["positions"] = []
    brief["wheel_batches"] = [{
        "account": "lx",
        "wheel_branch_id": f"wheel-{direction}-no-premium",
        "direction": direction,
        "symbol": "0700.HK",
        "currency": "HKD",
        "status": "ready",
        "recommended_contracts": 1,
        "sell_limit": 5.3,
        "quote_observed_at_utc": "2026-07-31T14:00:00Z",
        "expiration": "2026-08-21",
        "strike": 100,
        "candidate_call_net_premium" if direction == "call" else "candidate_put_net_premium": None,
        "annualized_net_premium_return" if direction == "call" else "annualized_net_return_on_cash_basis": 0.184,
    }]

    for render in (render_fixed_report, render_fixed_report_card_markdown, render_fixed_report_text, render_query_brief):
        output = render(brief, context=_scheduled_context())
        assert "本轮预计净权利金" not in output
        assert "折算年化" not in output


@pytest.mark.parametrize(
    "first_ann,second_ann,expect_merged",
    [
        (0.184, 0.184, True),
        (0.184, "0.1840", True),
        (0.0, -0.0, True),
        (-0.052, -0.052, True),
        (0.184, 0.250, False),
        (0.18401, 0.18402, False),  # Same rounded display text, distinct exact values -> fail closed.
        (0.184, None, False),
        (None, 0.184, False),
        (None, None, False),
        (float("nan"), float("nan"), False),
        ("1e500", "1e500", False),
    ],
)
def test_wheel_recommendation_group_annualized_fail_closed_no_blind_copy(
    first_ann: object,
    second_ann: object,
    expect_merged: bool,
) -> None:
    from src.application.daily_decision_brief_renderer import _group_wheel_batches

    brief = _same_wheel_call_recommendations()
    brief["wheel_batches"] = brief["wheel_batches"][:2]
    brief["candidates"] = {}
    brief["wheel_batches"][0]["annualized_net_premium_return"] = first_ann
    brief["wheel_batches"][1]["annualized_net_premium_return"] = second_ann

    grouped_rows = _group_wheel_batches([dict(row) for row in brief["wheel_batches"]], recommendations=True)
    view = build_daily_brief_user_view(
        brief, delivery_kind="fixed_report", limits={"max_items_per_account": 0}, context=_scheduled_context(),
    )
    output = render_fixed_report(brief, context=_scheduled_context())
    if expect_merged:
        assert len(grouped_rows) == 1
        assert type(grouped_rows[0]["annualized_net_premium_return"]) is float
        assert len(view["wheel_batches"]) == 1
        assert "本轮预计净权利金｜$634.36（折算年化 " in output
    else:
        assert len(grouped_rows) == 2
        assert len(view["wheel_batches"]) == 2
        assert "本轮预计净权利金｜$634.36" not in output
        if first_ann == 0.184 and second_ann == 0.250:
            assert "本轮预计净权利金｜$317.18（折算年化 18.4%）" in output
            assert "本轮预计净权利金｜$317.18（折算年化 25.0%）" in output
        elif first_ann is None and second_ann is None:
            assert output.count("本轮预计净权利金｜$317.18") == 2
            assert "折算年化" not in output
        elif first_ann == 0.184 and second_ann is None:
            assert output.count("折算年化 18.4%") == 1
            assert "本轮预计净权利金｜$317.18\n" in output or output.endswith("本轮预计净权利金｜$317.18")
