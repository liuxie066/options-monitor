from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.notification_format_assertions import assert_mobile_flat_markdown

from src.application.trades.lifecycle_outbox import (
    BATCH_RENDERER_VERSION,
    build_notification_batch_route,
)
from src.application.trades.receipt import (
    build_trade_lifecycle_notification_batch_message,
    build_trade_lifecycle_notification_message,
    build_trade_intake_receipt_message,
    classify_trade_lifecycle_delivery_result,
    decide_trade_intake_receipt,
    send_trade_lifecycle_outbox_payload,
    send_trade_intake_receipt,
)
from src.application.channels.wechat_clawbot.notification import (
    normalize_wechat_clawbot_send_output,
)


def _lifecycle_batch_member(
    index: int,
    *,
    case_id: str | None = None,
    resolution_revision: int = 1,
    transition_type: str = "needs_review",
    account: str = "lx",
    symbol: str | None = None,
) -> dict:
    resolved_case_id = case_id or f"case-{index:02d}"
    payload = {
        "account": account,
        "case_id": resolved_case_id,
        "transition_type": transition_type,
        "symbol": symbol or f"SYM{index:02d}",
        "expiration_ymd": "2026-08-21",
        "strike": 100 + index,
        "option_type": "put",
    }
    return {
        "outbox_id": f"outbox-{index:02d}",
        "case_id": resolved_case_id,
        "transition_type": transition_type,
        "resolution_revision": resolution_revision,
        "delivery_revision": 0,
        "transition_key": (
            f"lifecycle:{resolved_case_id}:{transition_type}"
        ),
        "state_fingerprint": f"state-{index:02d}",
        "payload_hash": f"payload-{index:02d}",
        "created_at_ms": 1_000 + index,
        "payload": payload,
    }


def _lifecycle_batch_payload(
    members: list[dict],
    *,
    target: str = "wechat:ops",
) -> dict:
    route = build_notification_batch_route(
        provider="wechat_clawbot",
        channel="wechat_clawbot",
        target=target,
    )
    return {
        "schema_version": BATCH_RENDERER_VERSION,
        "batch_id": "tlb_0123456789abcdef0123456789abcdef",
        "route": {
            key: route[key]
            for key in (
                "provider",
                "channel",
                "target_fingerprint",
                "route_fingerprint",
            )
        },
        "members": members,
    }


def _receipt_decision(**overrides: object) -> dict:
    """``decide_trade_intake_receipt`` with the kwargs every case in this module shares."""
    base: dict[str, object] = {
        "receipt_config": {},
        "apply_changes": True,
        "state": {},
        "deal_id": "deal-1",
    }
    base.update(overrides)
    return decide_trade_intake_receipt(**base)


def _send_receipt(tmp_path: Path, **overrides: object) -> dict:
    """``send_trade_intake_receipt`` with the kwargs every sending case here shares."""
    base: dict[str, object] = {
        "base": tmp_path,
        "receipt_config": {},
        "apply_changes": True,
        "state": {},
        "normalize_fn": lambda send_result: send_result,
    }
    base.update(overrides)
    return send_trade_intake_receipt(**base)


def test_lifecycle_batch_single_member_preserves_existing_message() -> None:
    member = _lifecycle_batch_member(1)

    assert build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([member])
    ) == build_trade_lifecycle_notification_message(member["payload"])


def test_lifecycle_batch_digest_is_deterministic_and_top_twelve_only() -> None:
    members = [
        _lifecycle_batch_member(
            index,
            account="lx" if index < 15 else "sy",
        )
        for index in range(24)
    ]

    batch = _lifecycle_batch_payload(members)
    forward = build_trade_lifecycle_notification_batch_message(batch)
    reverse = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload(list(reversed(members)))
    )

    assert forward == reverse
    assert forward.startswith("**OM · LX / SY｜平仓回执**\n\n⚠️ 24 笔期权平仓待复核\n\n")
    assert "另有 12 笔未展开" in forward
    assert sum(1 for line in forward.splitlines() if line.startswith("- ")) == 12
    assert "case-" not in forward
    assert batch["batch_id"] not in forward
    assert "范围｜" not in forward
    assert "批次｜" not in forward
    assert "wechat:ops" not in forward
    assert_mobile_flat_markdown(forward, require_title=False)


def test_lifecycle_batch_digest_collapses_case_to_latest_revision() -> None:
    older = _lifecycle_batch_member(
        1,
        case_id="case-shared",
        resolution_revision=1,
        symbol="OLD",
    )
    newer = _lifecycle_batch_member(
        2,
        case_id="case-shared",
        resolution_revision=2,
        transition_type="conflict",
        symbol="NEW",
    )
    another = _lifecycle_batch_member(3, symbol="OTHER")

    batch = _lifecycle_batch_payload([older, another, newer])
    message = build_trade_lifecycle_notification_batch_message(batch)

    assert message.startswith(
        "**OM · LX｜平仓回执**\n\n⚠️ 2 笔期权平仓更新：证据冲突 1 · 待复核 1\n\n"
    )
    assert "NEW" in message
    assert "⚠️ 证据冲突" in message
    assert "⚠️ 原因待复核" in message
    assert "OLD" not in message
    assert "case-shared" not in message
    assert batch["batch_id"] not in message
    assert not any(ch in message for ch in "（）()")
    assert message.index("NEW") < message.index("OTHER")
    assert_mobile_flat_markdown(message, require_title=False)



def test_lifecycle_batch_option_leg_closed_hk_example_format() -> None:
    meituan = _lifecycle_batch_member(
        1,
        case_id="case-hk-meituan-long-id-0001",
        transition_type="option_leg_closed",
        account="lx",
        symbol="3690.HK",
    )
    meituan["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        reason_codes=["waiting_settlement_evidence"],
    )
    popmart = _lifecycle_batch_member(
        2,
        case_id="case-hk-popmart-long-id-0002",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    popmart["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        reason_codes=["waiting_settlement_evidence"],
    )

    batch = _lifecycle_batch_payload([popmart, meituan])
    message = build_trade_lifecycle_notification_batch_message(batch)

    assert message == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 2 笔期权已平仓，批次处理中",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call",
            "- 泡泡玛特 09992｜12-30 HK$155 Call",
        )
    )
    assert batch["batch_id"] not in message
    assert "case-hk-" not in message
    assert "waiting_settlement_evidence" not in message
    assert "✅" not in message
    assert_mobile_flat_markdown(message, require_title=False)



def test_lifecycle_batch_reuses_symbol_name_code_and_currency_sources_without_mislabeling() -> None:
    members = []
    specs = (
        ("NVDA", "US", None, "2026-12-30", 120.0, "put", None),
        ("TSLA", "US", None, "2026-12-30", 250.5, "call", None),
        ("9988.HK", "HK", None, "2026-12-30", 100.0, "call", None),
        ("CUSTOM_SYM", None, None, "2026-12-30", 50.0, "put", None),
        ("SH.600519", "CN", "CNY", "2026-12-30", 1500.0, "call", "贵州茅台"),
        ("UNLISTED", "HK", None, "2026-12-30", 42.5, "put", None),
    )
    for index, (symbol, market, currency, expiry, strike, opt_type, name) in enumerate(specs, start=1):
        member = _lifecycle_batch_member(
            index,
            case_id=f"case-ccy-{index}",
            transition_type="option_leg_closed",
            account="lx",
            symbol=symbol,
        )
        member["payload"].update(
            expiration_ymd=expiry,
            strike=strike,
            option_type=opt_type,
        )
        if market is not None:
            member["payload"]["market"] = market
        if currency is not None:
            member["payload"]["currency"] = currency
        if name is not None:
            member["payload"]["symbol_name"] = name
        members.append(member)

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload(members)
    )

    assert "⏳ 6 笔期权已平仓，批次处理中" in message
    assert "- 英伟达 NVDA｜12-30 $120 Put" in message
    assert "- TSLA｜12-30 $250.5 Call" in message
    assert "- 9988.HK｜12-30 HK$100 Call" in message
    assert "- CUSTOM_SYM｜12-30 50 Put" in message
    assert "- CUSTOM_SYM｜12-30 $50" not in message
    assert "- 贵州茅台 SH.600519｜12-30 ¥1500 Call" in message
    assert "- UNLISTED｜12-30 HK$42.5 Put" in message


def test_lifecycle_batch_preserves_mixed_abnormal_and_confirmed_item_differences() -> None:
    # 1. Mixed resolution_confirmed + option_leg_closed must never claim all finalized.
    confirmed = _lifecycle_batch_member(
        1,
        case_id="case-confirmed-1",
        transition_type="resolution_confirmed",
        account="lx",
        symbol="3690.HK",
    )
    confirmed["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        close_reason="assignment",
    )
    leg_closed = _lifecycle_batch_member(
        2,
        case_id="case-leg-closed-2",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    leg_closed["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
    )
    mixed_msg = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([confirmed, leg_closed])
    )
    assert mixed_msg == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 2 笔期权平仓更新：结果已确认 1 · 期权腿已平仓 1",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜✅ 结果已确认：被指派",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜⏳ 期权腿已平仓",
        )
    )
    assert not any(ch in mixed_msg for ch in "（）()")

    # 2. Homogeneous conflict translates known reasons without leaking internal codes or parentheses.
    conflict_a = _lifecycle_batch_member(
        3,
        case_id="case-conflict-a",
        transition_type="conflict",
        account="lx",
        symbol="3690.HK",
    )
    conflict_a["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        reason_codes=["late_settlement_conflicts_with_expire_close"],
    )
    conflict_b = _lifecycle_batch_member(
        4,
        case_id="case-conflict-b",
        transition_type="conflict",
        account="lx",
        symbol="9992.HK",
    )
    conflict_b["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        reason_codes=["multiple_stock_settlement_candidates"],
    )
    conflict_msg = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([conflict_a, conflict_b])
    )
    assert conflict_msg == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⚠️ 2 笔期权平仓证据冲突",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜已按到期作废落账，但收到延迟正股交割",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜存在多笔候选正股交割",
        )
    )
    assert "case-conflict-" not in conflict_msg
    assert "late_settlement_conflicts_with_expire_close" not in conflict_msg
    assert "multiple_stock_settlement_candidates" not in conflict_msg
    assert not any(ch in conflict_msg for ch in "（）()")

    # 3. Homogeneous resolution_confirmed preserves per-item close_reason differences.
    confirmed_trade = _lifecycle_batch_member(
        5,
        case_id="case-confirmed-trade",
        transition_type="resolution_confirmed",
        account="lx",
        symbol="9992.HK",
    )
    confirmed_trade["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        close_reason="trade_close",
    )
    confirmed_msg = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([confirmed, confirmed_trade])
    )
    assert confirmed_msg == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "✅ 2 笔期权平仓结果已确认",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜被指派",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜主动交易平仓",
        )
    )


def test_lifecycle_batch_distinguishes_partially_resolved_from_plain_option_leg_closed() -> None:
    partial = _lifecycle_batch_member(
        1,
        case_id="case-partial-1",
        transition_type="option_leg_closed",
        account="lx",
        symbol="3690.HK",
    )
    partial["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        close_reason="assignment",
        terminal_event_ids=["ev-assign-1"],
        allocations=[
            {
                "allocation_id": "alloc-1",
                "target_lot_id": "lot-1",
                "contracts": 1,
                "terminal_event_id": "ev-assign-1",
            }
        ],
    )
    awaiting = _lifecycle_batch_member(
        2,
        case_id="case-awaiting-2",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    awaiting["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        reason_codes=["awaiting_settlement_evidence"],
    )

    mixed = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([awaiting, partial])
    )
    assert mixed == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 2 笔期权平仓更新：部分处理中 1 · 期权腿已平仓 1",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜⏳ 部分处理中：被指派 1 张，余量待确认",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜⏳ 期权腿已平仓",
        )
    )
    assert not any(ch in mixed for ch in "（）()")
    assert "2 笔期权已平仓，批次处理中" not in mixed
    assert "case-partial-1" not in mixed
    assert "case-awaiting-2" not in mixed

    partial_two = _lifecycle_batch_member(
        3,
        case_id="case-partial-2",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    partial_two["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        close_reason="trade_close",
        terminal_event_ids=["ev-close-2"],
        allocations=[{"contracts": 2, "target_lot_id": "lot-2", "terminal_event_id": "ev-close-2"}],
    )
    both_partial = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([partial, partial_two])
    )
    assert both_partial == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 2 笔期权平仓部分处理中",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜被指派 1 张，余量待确认",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜主动交易平仓 2 张，余量待确认",
        )
    )
    assert not any(ch in both_partial for ch in "（）()")


def test_lifecycle_batch_hides_internal_reason_codes_and_parentheses_in_mixed_abnormal_cases() -> None:
    conflict = _lifecycle_batch_member(
        1,
        case_id="case-abn-conflict",
        transition_type="conflict",
        account="lx",
        symbol="3690.HK",
    )
    conflict["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        reason_codes=["late_settlement_conflicts_with_expire_close"],
    )
    review_known = _lifecycle_batch_member(
        2,
        case_id="case-abn-review-known",
        transition_type="needs_review",
        account="lx",
        symbol="NVDA",
    )
    review_known["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=120.0,
        option_type="put",
        reason_codes=["settlement_evidence_missing"],
    )
    review_unknown = _lifecycle_batch_member(
        3,
        case_id="case-abn-review-unknown",
        transition_type="needs_review",
        account="lx",
        symbol="PDD",
    )
    review_unknown["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=105.0,
        option_type="put",
        reason_codes=["unmapped_internal_check_code"],
    )
    review_mixed = _lifecycle_batch_member(
        4,
        case_id="case-abn-review-mixed",
        transition_type="needs_review",
        account="lx",
        symbol="TSLA",
    )
    review_mixed["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=250.0,
        option_type="call",
        reason_codes=["settlement_observation_incomplete", "future_internal_code"],
    )
    partial_unknown_reason = _lifecycle_batch_member(
        5,
        case_id="case-abn-partial-unknown",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    partial_unknown_reason["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        close_reason="custom_internal_close_reason",
        allocations=[{"contracts": 1}],
    )
    leg_closed = _lifecycle_batch_member(
        6,
        case_id="case-abn-leg-closed",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9988.HK",
    )
    leg_closed["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=100.0,
        option_type="call",
    )

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload(
            [conflict, review_known, review_unknown, review_mixed, partial_unknown_reason, leg_closed]
        )
    )
    assert message == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⚠️ 6 笔期权平仓更新：证据冲突 1 · 待复核 3 · 部分处理中 1 · 期权腿已平仓 1",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜⚠️ 证据冲突：已按到期作废落账，但收到延迟正股交割",
            "- 英伟达 NVDA｜12-30 $120 Put｜⚠️ 原因待复核：结算证据待补齐",
            "- 拼多多 PDD｜12-30 $105 Put｜⚠️ 原因待复核：具体原因待核实",
            "- TSLA｜12-30 $250 Call｜⚠️ 原因待复核：结算核对证据不完整；另有异常项待核实",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜⏳ 部分处理中：原因待核实，已处理 1 张，余量待确认",
            "- 9988.HK｜12-30 HK$100 Call｜⏳ 期权腿已平仓",
        )
    )
    assert not any(ch in message for ch in "（）()")
    for internal_code in (
        "late_settlement_conflicts_with_expire_close",
        "settlement_evidence_missing",
        "unmapped_internal_check_code",
        "settlement_observation_incomplete",
        "future_internal_code",
        "custom_internal_close_reason",
    ):
        assert internal_code not in message
    assert_mobile_flat_markdown(message, require_title=False)



def test_lifecycle_batch_flattens_multiline_fields_to_preserve_flat_markdown() -> None:
    first = _lifecycle_batch_member(
        1,
        case_id="case-flat-1",
        transition_type="option_leg_closed",
        account="lx",
        symbol="3690.HK",
    )
    first["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call\n# injected",
    )
    second = _lifecycle_batch_member(
        2,
        case_id="case-flat-2",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    second["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
    )

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([first, second])
    )
    assert not any(line.startswith("#") for line in message.splitlines())
    assert sum(1 for line in message.splitlines() if line.startswith("- ")) == 2
    assert_mobile_flat_markdown(message, require_title=False)


def test_lifecycle_batch_confirmed_and_corrected_preserve_known_contracts_and_flag_unknown_close_reason() -> None:
    confirmed_assign = _lifecycle_batch_member(
        1,
        case_id="case-conf-assign",
        transition_type="resolution_confirmed",
        account="lx",
        symbol="3690.HK",
    )
    confirmed_assign["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        close_reason="assignment",
        allocations=[{"contracts": 2, "target_lot_id": "lot-1", "terminal_event_id": "ev-1"}],
    )
    corrected_assign = _lifecycle_batch_member(
        2,
        case_id="case-corr-assign",
        transition_type="resolution_corrected",
        account="lx",
        symbol="9992.HK",
    )
    corrected_assign["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        close_reason="assignment",
        allocations=[{"contracts": 1}, {"contracts": 2}],
    )
    confirmed_unknown_reason = _lifecycle_batch_member(
        3,
        case_id="case-conf-unknown",
        transition_type="resolution_confirmed",
        account="lx",
        symbol="NVDA",
    )
    confirmed_unknown_reason["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=120.0,
        option_type="put",
        close_reason="secret_code(test)",
    )
    confirmed_no_reason = _lifecycle_batch_member(
        4,
        case_id="case-conf-empty",
        transition_type="resolution_confirmed",
        account="lx",
        symbol="TSLA",
    )
    confirmed_no_reason["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=250.0,
        option_type="call",
    )

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload(
            [confirmed_assign, corrected_assign, confirmed_unknown_reason, confirmed_no_reason]
        )
    )
    assert message == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "✅ 4 笔期权平仓更新：结果已更正 1 · 结果已确认 3",
            "",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜✅ 结果已更正：被指派 3 张",
            "- 美团 03690｜12-30 HK$82.5 Call｜✅ 结果已确认：被指派 2 张",
            "- 英伟达 NVDA｜12-30 $120 Put｜✅ 结果已确认：原因待核实",
            "- TSLA｜12-30 $250 Call｜✅ 结果已确认",
        )
    )
    assert "secret_code" not in message
    assert not any(ch in message for ch in "（）()")


def test_lifecycle_batch_option_leg_closed_unknown_reason_and_unexpected_codes_do_not_fabricate_partial() -> None:
    unknown_close = _lifecycle_batch_member(
        1,
        case_id="case-olc-unknown-close",
        transition_type="option_leg_closed",
        account="lx",
        symbol="3690.HK",
    )
    unknown_close["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=82.5,
        option_type="call",
        close_reason="secret_code(test)",
    )
    unexpected_alarm = _lifecycle_batch_member(
        2,
        case_id="case-olc-alarm",
        transition_type="option_leg_closed",
        account="lx",
        symbol="9992.HK",
    )
    unexpected_alarm["payload"].update(
        market="HK",
        expiration_ymd="2026-12-30",
        strike=155.0,
        option_type="call",
        reason_codes=["new_alarm"],
    )
    both_unknown = _lifecycle_batch_member(
        3,
        case_id="case-olc-both-unknown",
        transition_type="option_leg_closed",
        account="lx",
        symbol="NVDA",
    )
    both_unknown["payload"].update(
        market="US",
        expiration_ymd="2026-12-30",
        strike=120.0,
        option_type="put",
        close_reason="unknown_close_x",
        reason_codes=["unknown_alarm_y"],
    )

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([unknown_close, unexpected_alarm, both_unknown])
    )
    assert message == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 3 笔期权已平仓，批次处理中",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜原因待核实",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜具体原因待核实",
            "- 英伟达 NVDA｜12-30 $120 Put｜原因待核实",
        )
    )
    assert "余量待确认" not in message
    assert "部分处理中" not in message
    assert "secret_code" not in message
    assert "new_alarm" not in message
    assert "unknown_close_x" not in message
    assert "unknown_alarm_y" not in message
    assert not any(ch in message for ch in "（）()")


def test_lifecycle_batch_translates_real_validation_conflict_codes_without_leaking() -> None:
    cases = (
        ("3690.HK", "HK", 82.5, "conflict", ["stock_settlement_quantity_mismatch"]),
        ("9992.HK", "HK", 155.0, "conflict", ["stock_settlement_side_mismatch", "stock_settlement_price_mismatch"]),
        ("NVDA", "US", 120.0, "conflict", ["stock_settlement_after_deadline"]),
        ("AAPL", "US", 200.0, "conflict", ["assignment_requires_short_option"]),
        ("MSFT", "US", 400.0, "conflict", ["exercise_requires_long_option"]),
        ("PDD", "US", 105.0, "needs_review", ["nonzero_close_after_last_trade_cutoff"]),
    )
    members = []
    for index, (symbol, market, strike, transition, codes) in enumerate(cases, start=1):
        member = _lifecycle_batch_member(
            index,
            case_id=f"case-val-{index}",
            transition_type=transition,
            account="lx",
            symbol=symbol,
        )
        member["payload"].update(
            market=market,
            expiration_ymd="2026-12-30",
            strike=strike,
            option_type="call",
            reason_codes=codes,
        )
        members.append(member)

    message = build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload(members)
    )
    assert message == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⚠️ 6 笔期权平仓更新：证据冲突 5 · 待复核 1",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜⚠️ 证据冲突：正股交割股数与期权张数不匹配",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜⚠️ 证据冲突：正股交割买卖方向与期权方向冲突；正股交割价格与行权价不一致",
            "- AAPL｜12-30 $200 Call｜⚠️ 证据冲突：被指派仅适用于卖方持仓",
            "- MSFT｜12-30 $400 Call｜⚠️ 证据冲突：行权仅适用于买方持仓",
            "- 英伟达 NVDA｜12-30 $120 Call｜⚠️ 证据冲突：正股交割晚于结算截止时间",
            "- 拼多多 PDD｜12-30 $105 Call｜⚠️ 原因待复核：最后交易截止后有价平仓，待复核",
        )
    )
    assert not any(ch in message for ch in "（）()")
    for code in (
        "stock_settlement_quantity_mismatch",
        "stock_settlement_side_mismatch",
        "stock_settlement_price_mismatch",
        "stock_settlement_after_deadline",
        "assignment_requires_short_option",
        "exercise_requires_long_option",
        "nonzero_close_after_last_trade_cutoff",
    ):
        assert code not in message


def test_lifecycle_batch_abnormal_and_partial_dispatch_preserves_raw_codes_and_allocations_in_sqlite(
    tmp_path: Path,
) -> None:
    from src.application.ledger.api import query_lifecycle_receipts
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades.lifecycle_outbox import (
        QUIET_WINDOW_MS,
        build_notification_intent,
        dispatch_notification_batch_once,
        enqueue_notification_intent,
    )

    db_path = tmp_path / "positions_abnormal.sqlite3"
    repo = SQLiteOptionPositionsRepository(db_path)
    intents = (
        build_notification_intent(
            case_id="case-trace-conflict-1",
            transition_type="conflict",
            resolution_revision=1,
            transition_key="lifecycle:case-trace-conflict-1:conflict",
            state_fingerprint="fp-abn-1",
            payload={
                "schema_version": "trade_lifecycle_notification.v1",
                "case_id": "case-trace-conflict-1",
                "transition_type": "conflict",
                "account": "lx",
                "market": "HK",
                "symbol": "3690.HK",
                "option_type": "call",
                "strike": 82.5,
                "expiration_ymd": "2026-12-30",
                "reason_codes": ["stock_settlement_quantity_mismatch", "unmapped_trace_code"],
            },
        ),
        build_notification_intent(
            case_id="case-trace-partial-2",
            transition_type="option_leg_closed",
            resolution_revision=2,
            transition_key="lifecycle:case-trace-partial-2:option_leg_closed",
            state_fingerprint="fp-abn-2",
            payload={
                "schema_version": "trade_lifecycle_notification.v1",
                "case_id": "case-trace-partial-2",
                "transition_type": "option_leg_closed",
                "account": "lx",
                "market": "HK",
                "symbol": "9992.HK",
                "option_type": "call",
                "strike": 155.0,
                "expiration_ymd": "2026-12-30",
                "close_reason": "assignment",
                "terminal_event_ids": ["ev-assign-trace-1"],
                "allocations": [{"contracts": 1, "target_lot_id": "lot-trace-1", "terminal_event_id": "ev-assign-trace-1"}],
            },
        ),
    )
    enqueued = [enqueue_notification_intent(repo, intent)["outbox"] for intent in intents]
    now_ms = max(int(row["created_at_ms"]) for row in enqueued) + QUIET_WINDOW_MS + 1
    route = build_notification_batch_route(
        provider="wechat_clawbot",
        channel="wechat_clawbot",
        target="wechat:ops",
    )
    sent: list[dict] = []

    dispatched = dispatch_notification_batch_once(
        repo,
        route=route,
        now_ms=now_ms,
        allowed_accounts=("lx",),
        send_fn=lambda frozen_payload: send_trade_lifecycle_outbox_payload(
            base=tmp_path,
            config={"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "wechat:ops"}},
            receipt_config={"enabled": True},
            payload=frozen_payload,
            send_fn=lambda **kwargs: sent.append(dict(kwargs)) or {
                "command_ok": True,
                "delivery_confirmed": True,
                "message_id": "msg-abn-trace",
                "idempotency_key": kwargs["idempotency_key"],
            },
            normalize_fn=lambda send_result: send_result,
        ),
    )

    assert dispatched["status"] == "confirmed"
    batch_id = dispatched["batch"]["batch_id"]
    rendered = sent[0]["message"]
    assert rendered == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⚠️ 2 笔期权平仓更新：证据冲突 1 · 部分处理中 1",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call｜⚠️ 证据冲突：正股交割股数与期权张数不匹配；另有异常项待核实",
            "- 泡泡玛特 09992｜12-30 HK$155 Call｜⏳ 部分处理中：被指派 1 张，余量待确认",
        )
    )
    assert not any(ch in rendered for ch in "（）()")
    assert batch_id not in rendered
    assert "case-trace-" not in rendered
    assert "stock_settlement_quantity_mismatch" not in rendered
    assert "unmapped_trace_code" not in rendered

    queried = query_lifecycle_receipts(db_path, accounts=["lx"], query={"market": "HK"})
    assert len(queried) == 1
    members_by_case = {
        member["case_id"]: member["payload"]
        for member in queried[0]["business_result"]["members"]
    }
    assert members_by_case["case-trace-conflict-1"]["reason_codes"] == [
        "stock_settlement_quantity_mismatch",
        "unmapped_trace_code",
    ]
    assert members_by_case["case-trace-partial-2"]["allocations"] == [
        {"contracts": 1, "target_lot_id": "lot-trace-1", "terminal_event_id": "ev-assign-trace-1"}
    ]


def test_lifecycle_batch_dispatch_hides_ids_in_message_but_preserves_traceability(
    tmp_path: Path,
) -> None:
    from src.application.ledger.api import query_lifecycle_receipts
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades.lifecycle_outbox import (
        QUIET_WINDOW_MS,
        build_notification_intent,
        dispatch_notification_batch_once,
        enqueue_notification_intent,
    )

    db_path = tmp_path / "positions.sqlite3"
    repo = SQLiteOptionPositionsRepository(db_path)
    cases = (
        ("case-hk-meituan-trace-001", "3690.HK", 82.5),
        ("case-hk-popmart-trace-002", "9992.HK", 155.0),
    )
    enqueued_rows = []
    for index, (case_id, symbol, strike) in enumerate(cases, start=1):
        intent = build_notification_intent(
            case_id=case_id,
            transition_type="option_leg_closed",
            resolution_revision=1,
            transition_key=f"lifecycle:{case_id}:option_leg_closed",
            state_fingerprint=f"fp-trace-{index}",
            payload={
                "schema_version": "trade_lifecycle_notification.v1",
                "case_id": case_id,
                "transition_type": "option_leg_closed",
                "account": "lx",
                "market": "HK",
                "symbol": symbol,
                "option_type": "call",
                "strike": strike,
                "expiration_ymd": "2026-12-30",
            },
        )
        enqueued_rows.append(enqueue_notification_intent(repo, intent)["outbox"])

    now_ms = max(int(row["created_at_ms"]) for row in enqueued_rows) + QUIET_WINDOW_MS + 1
    route = build_notification_batch_route(
        provider="wechat_clawbot",
        channel="wechat_clawbot",
        target="wechat:ops",
    )
    sent_messages: list[dict] = []

    def _send(**kwargs):
        sent_messages.append(dict(kwargs))
        return {
            "command_ok": True,
            "delivery_confirmed": True,
            "message_id": "msg-trace-1",
            "idempotency_key": kwargs["idempotency_key"],
        }

    dispatched = dispatch_notification_batch_once(
        repo,
        route=route,
        now_ms=now_ms,
        allowed_accounts=("lx",),
        send_fn=lambda frozen_payload: send_trade_lifecycle_outbox_payload(
            base=tmp_path,
            config={
                "notifications": {
                    "enabled": True,
                    "provider": "wechat_clawbot",
                    "target": "wechat:ops",
                }
            },
            receipt_config={"enabled": True},
            payload=frozen_payload,
            send_fn=_send,
            normalize_fn=lambda send_result: send_result,
        ),
    )

    assert dispatched["status"] == "confirmed"
    batch_id = dispatched["batch"]["batch_id"]
    assert len(sent_messages) == 1
    rendered = sent_messages[0]["message"]
    assert rendered == "\n".join(
        (
            "**OM · LX｜平仓回执**",
            "",
            "⏳ 2 笔期权已平仓，批次处理中",
            "",
            "- 美团 03690｜12-30 HK$82.5 Call",
            "- 泡泡玛特 09992｜12-30 HK$155 Call",
        )
    )
    assert batch_id not in rendered
    assert "case-hk-meituan-trace-001" not in rendered
    assert "case-hk-popmart-trace-002" not in rendered

    # Batch record and members retain full batch_id and case_id traceability in SQLite.
    stored_batch = repo.get_trade_lifecycle_notification_batch(batch_id)
    stored_members = repo.list_trade_lifecycle_notification_batch_members(batch_id)
    assert stored_batch["batch_id"] == batch_id
    assert stored_batch["provider_receipt"]["rendered_message"] == rendered
    assert {row["case_id"] for row in stored_members} == {
        "case-hk-meituan-trace-001",
        "case-hk-popmart-trace-002",
    }
    assert {row["delivery_batch_id"] for row in stored_members} == {batch_id}

    # Receipt query returns frozen body plus batch_id and member/case payload details.
    queried = query_lifecycle_receipts(db_path, accounts=["lx"], query={"market": "HK"})
    assert len(queried) == 1
    record = queried[0]
    assert record["event_ref"] == {
        "source": "trade_lifecycle_batch",
        "source_event_id": batch_id,
    }
    assert record["receipt_body"] == rendered
    assert record["business_result"]["batch_id"] == batch_id
    assert {
        member["case_id"] for member in record["business_result"]["members"]
    } == {
        "case-hk-meituan-trace-001",
        "case-hk-popmart-trace-002",
    }


def test_lifecycle_batch_single_representative_preserves_message() -> None:
    older = _lifecycle_batch_member(
        1,
        case_id="case-shared",
        resolution_revision=1,
        symbol="OLD",
    )
    newer = _lifecycle_batch_member(
        2,
        case_id="case-shared",
        resolution_revision=2,
        transition_type="conflict",
        symbol="NEW",
    )

    assert build_trade_lifecycle_notification_batch_message(
        _lifecycle_batch_payload([older, newer])
    ) == build_trade_lifecycle_notification_message(newer["payload"])


def test_lifecycle_batch_route_mismatch_fails_before_send(
    tmp_path: Path,
) -> None:
    calls: list[dict] = []
    payload = _lifecycle_batch_payload(
        [_lifecycle_batch_member(1)],
        target="wechat:old",
    )

    result = send_trade_lifecycle_outbox_payload(
        base=tmp_path,
        config={
            "notifications": {"enabled": True,
                "provider": "wechat_clawbot",
                "target": "wechat:new",
            }
        },
        receipt_config={"notifications": {"enabled": True}},
        payload=payload,
        send_fn=lambda **kwargs: calls.append(dict(kwargs)),
        normalize_fn=lambda send_result: send_result,
    )

    assert result["status"] == "explicit_failed"
    assert result["explicit_pre_acceptance_failure"] is True
    assert result["classification_evidence"]["preflight"] == (
        "route_fingerprint_mismatch"
    )
    assert calls == []
    assert "wechat:old" not in str(result)
    assert "wechat:new" not in str(result)


def test_lifecycle_batch_sender_reuses_batch_idempotency_key(
    tmp_path: Path,
) -> None:
    calls: list[dict] = []
    payload = _lifecycle_batch_payload(
        [_lifecycle_batch_member(1), _lifecycle_batch_member(2)]
    )

    def _send(**kwargs):
        calls.append(dict(kwargs))
        return {
            "command_ok": True,
            "delivery_confirmed": True,
            "message_id": f"message-{len(calls)}",
            "idempotency_key": kwargs["idempotency_key"],
        }

    for _attempt in range(2):
        result = send_trade_lifecycle_outbox_payload(
            base=tmp_path,
            config={
                "notifications": {"enabled": True,
                    "provider": "wechat_clawbot",
                    "target": "wechat:ops",
                }
            },
            receipt_config={"notifications": {"enabled": True}},
            payload=payload,
            send_fn=_send,
            normalize_fn=lambda send_result: send_result,
        )
        assert result["status"] == "confirmed"

    assert [call["idempotency_key"] for call in calls] == [
        payload["batch_id"],
        payload["batch_id"],
    ]
    assert all(call["message"].startswith("**OM · LX｜平仓回执**") for call in calls)


@pytest.mark.parametrize(
    ("normalized", "expected"),
    (
        (
            {
                "command_ok": False,
                "delivery_confirmed": False,
                "http_status": 400,
                "provider_response_code": 230001,
            },
            "explicit_failed",
        ),
        (
            {
                "command_ok": True,
                "delivery_confirmed": False,
                "http_status": 200,
                "provider_response_code": 230001,
            },
            "explicit_failed",
        ),
        (
            {
                "command_ok": False,
                "delivery_confirmed": False,
                "http_status": 500,
                "provider_response_code": 999,
            },
            "unknown",
        ),
        (
            {
                "command_ok": False,
                "delivery_confirmed": False,
                "http_status": 400,
                "ambiguous_send": True,
            },
            "unknown",
        ),
        (
            {
                "command_ok": True,
                "delivery_confirmed": False,
                "fallback_used": True,
            },
            "unknown",
        ),
        (
            {
                "command_ok": True,
                "delivery_confirmed": False,
            },
            "accepted",
        ),
    ),
)
def test_lifecycle_delivery_classifier_is_fail_closed(
    normalized: dict,
    expected: str,
) -> None:
    assert classify_trade_lifecycle_delivery_result(normalized)[
        "outcome"
    ] == expected


def test_lifecycle_classifier_retries_real_wechat_business_rejection() -> None:
    normalized = normalize_wechat_clawbot_send_output(
        send_result={
            "ok": False,
            "http_status": 200,
            "response_json": {"code": 230001, "message": "rejected"},
            "response_tail": '{"code":230001}',
        }
    )

    assert normalized["command_ok"] is True
    assert normalized["delivery_confirmed"] is False
    assert normalized["provider_response_code"] == 230001
    assert classify_trade_lifecycle_delivery_result(normalized)[
        "outcome"
    ] == "explicit_failed"


def test_receipt_decision_defaults_send_applied() -> None:
    out = _receipt_decision(result={"status": "applied", "reason": "applied_open"})

    assert out == {"should_send": True, "reason": "applied"}


def test_receipt_decision_defaults_send_unresolved_and_failed() -> None:
    for status in ("unresolved", "failed"):
        out = _receipt_decision(result={"status": status, "reason": status})

        assert out == {"should_send": True, "reason": status}


@pytest.mark.parametrize(
    "bucket,status,result,receipt,expected",
    [
        pytest.param(
            "unresolved_deal_ids", "unresolved",
            {"status": "unresolved", "reason": "waiting_settlement_evidence"},
            {"status": "sent", "delivery_confirmed": True},
            {"should_send": False, "reason": "skipped_unresolved_already_notified"},
            id="unresolved-confirmed",
        ),
        pytest.param(
            "unresolved_deal_ids", "unresolved",
            {"status": "unresolved", "reason": "waiting_settlement_evidence"},
            {"status": "failed", "delivery_confirmed": False},
            {"should_send": True, "reason": "unresolved_retry_unconfirmed_receipt"},
            id="unresolved-failed",
        ),
        pytest.param(
            "processed_deal_ids", "applied",
            {"status": "skipped", "reason": "duplicate_deal_id"},
            {"status": "sent", "delivery_confirmed": True},
            {"should_send": False, "reason": "skipped_duplicate"},
            id="duplicate-confirmed",
        ),
        pytest.param(
            "processed_deal_ids", "applied",
            {"status": "skipped", "reason": "duplicate_deal_id"},
            {"status": "failed", "delivery_confirmed": False},
            {"should_send": True, "reason": "duplicate_retry_unconfirmed_receipt"},
            id="duplicate-failed",
        ),
    ],
)
def test_receipt_decision_respects_prior_delivery(bucket, status, result, receipt, expected) -> None:
    out = _receipt_decision(
        state={bucket: {"deal-1": {"status": status, "receipt": receipt}}},
        result=result,
    )

    assert out == expected


def test_receipt_decision_skips_dry_run() -> None:
    out = _receipt_decision(apply_changes=False, result={"status": "dry_run", "reason": "preview_open"})

    assert out == {"should_send": False, "reason": "skipped_dry_run"}


def test_trade_receipt_does_not_resend_provider_unconfirmed_duplicate(
    tmp_path: Path,
) -> None:
    calls: list[dict] = []
    deal = SimpleNamespace(
        deal_id="deal-1",
        internal_account="lx",
        futu_account_id="REAL_1",
        position_effect="open",
        side="sell",
        symbol="NVDA",
        option_type="put",
        expiration_ymd="2026-06-19",
        strike=120,
        contracts=1,
        price=1.23,
        multiplier=100,
        currency="USD",
        trade_time_ms=1779167311000,
    )

    def _send(**kwargs):
        calls.append(dict(kwargs))
        return {
            "command_ok": True,
            "delivery_confirmed": False,
            "message_id": None,
            "returncode": 0,
        }

    first = _send_receipt(
        tmp_path,
        config={
            "notifications": {"enabled": True,
                "provider": "wechat_clawbot",
                "target": "wechat:ops",
            }
        },
        deal=deal,
        result={
            "status": "applied",
            "reason": "applied_open",
            "deal_id": "deal-1",
            "account": "lx",
            "action": "open",
        },
        payload={},
        send_fn=_send,
    )
    assert first["status"] == "unconfirmed"

    duplicate = _send_receipt(
        tmp_path,
        config={
            "notifications": {"enabled": True,
                "provider": "wechat_clawbot",
                "target": "wechat:ops",
            }
        },
        state={
            "processed_deal_ids": {
                "futu:lx:REAL_1:deal-1": {
                    "status": "applied",
                    "receipt": first,
                }
            }
        },
        deal=deal,
        result={
            "status": "skipped",
            "reason": "duplicate_deal_id",
            "deal_id": "deal-1",
            "account": "lx",
        },
        payload={},
        send_fn=_send,
    )

    assert duplicate["status"] == "skipped"
    assert duplicate["reason"] == "skipped_duplicate_delivery_unknown"
    assert len(calls) == 1


def test_receipt_decision_skips_non_option_deal() -> None:
    out = _receipt_decision(deal_id="deal-stock-1", result={"status": "skipped", "reason": "not_option_deal"})

    assert out == {"should_send": False, "reason": "skipped_not_option_deal"}


def test_send_trade_intake_receipt_skips_without_route(tmp_path: Path, capsys) -> None:
    out = send_trade_intake_receipt(
        base=tmp_path,
        config={"notifications": {"enabled": True, "provider": "wechat_clawbot"}},
        receipt_config={"notifications": {"enabled": True}},
        apply_changes=True,
        state={},
        deal=None,
        result={"status": "applied", "reason": "applied_open", "deal_id": "deal-1"},
        payload={"deal_id": "deal-1"},
    )

    assert out["status"] == "skipped"
    assert out["reason"] == "skipped_no_route"
    assert "<3>SYSTEM_META_ALERT" in capsys.readouterr().err
    state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    assert next(iter(state.values()))["reason"] == "route_missing"


def test_receipt_channel_meta_signal_only_on_availability_changes(tmp_path: Path, capsys) -> None:
    payload = {"deal_id": "deal-1", "internal_account": "lx", "instrument_ref": {"market": "us"}}
    result = {"status": "applied", "reason": "applied_open", "deal_id": "deal-1", "account": "lx"}
    config = {"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "wechat:ops"}}
    outcomes = iter((False, False, True, True))

    def send(**_kwargs):
        confirmed = next(outcomes)
        return {"command_ok": confirmed, "delivery_confirmed": confirmed,
                "message_id": "msg-1" if confirmed else None, "returncode": 0 if confirmed else 1}

    statuses = [_send_receipt(tmp_path, config=config, deal=None, result=result,
                              payload=payload, send_fn=send)["status"] for _ in range(4)]
    assert statuses == ["failed", "failed", "sent", "sent"]
    log = capsys.readouterr().err
    assert log.count("<3>SYSTEM_META_ALERT") == 1
    assert log.count("<4>SYSTEM_META_RECOVERY") == 1
    state = json.loads((tmp_path / "output_shared/state/system_alerts.json").read_text())
    assert next(iter(state.values()))["status"] == "recovered"


def test_send_trade_intake_receipt_uses_existing_route_and_sender(tmp_path: Path) -> None:
    calls: list[dict] = []
    deal = SimpleNamespace(
        deal_id="deal-1",
        internal_account="lx",
        position_effect="open",
        side="sell",
        symbol="NVDA",
        option_type="put",
        expiration_ymd="2026-06-19",
        strike=120,
        contracts=1,
        price=1.23,
        multiplier=100,
        currency="USD",
        trade_time_ms=1779167311000,
    )

    def _send(**kwargs):
        calls.append(dict(kwargs))
        return {"command_ok": True, "delivery_confirmed": True, "message_id": "msg-1", "returncode": 0}

    out = _send_receipt(
        tmp_path,
        config={"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "wechat:ops"}},
        deal=deal,
        result={"status": "applied", "reason": "applied_open", "deal_id": "deal-1", "account": "lx", "action": "open"},
        payload={},
        send_fn=_send,
    )

    assert out["status"] == "sent"
    assert out["delivery_confirmed"] is True
    assert out["message_id"] == "msg-1"
    assert calls[0]["target"] == "wechat:ops"
    assert calls[0]["message"].startswith("# OM · 回执 · lx")
    assert "类型｜成交" in calls[0]["message"]
    assert "状态｜✅ 已完成" in calls[0]["message"]
    assert "资金｜权利金毛流入 USD 123.00" in calls[0]["message"]
    assert "时间｜2026-05-19 13:08:31 北京时间" in calls[0]["message"]
    assert "编号｜`deal-1`" in calls[0]["message"]
    assert_mobile_flat_markdown(calls[0]["message"])


def test_send_trade_intake_receipt_uses_feishu_bot_target(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OM_FEISHU_BOT_USER_OPEN_ID", "ou_bot")
    calls: list[dict] = []

    def _send(**kwargs):
        calls.append(dict(kwargs))
        return {"command_ok": True, "delivery_confirmed": True, "message_id": "msg-1", "returncode": 0}

    out = _send_receipt(
        tmp_path,
        config={"notifications": {"enabled": True, "provider": "feishu_app"}},
        deal=None,
        result={"status": "applied", "reason": "applied_open", "deal_id": "deal-1", "account": "lx", "action": "open"},
        payload={"deal_id": "deal-1"},
        send_fn=_send,
    )

    assert out["status"] == "sent"
    assert calls[0]["target"] == "ou_bot"
    assert calls[0]["notifications"] == {"enabled": True, "provider": "feishu_app"}


def test_trade_receipt_key_reuses_deal_revision_and_duplicate_is_skipped(tmp_path: Path) -> None:
    calls: list[dict] = []

    def _send(**kwargs):
        calls.append(dict(kwargs))
        return {"command_ok": len(calls) > 1, "delivery_confirmed": len(calls) > 1,
                "message_id": "fixture-message" if len(calls) > 1 else None}

    fields = dict(config={"notifications": {"enabled": True, "provider": "wechat_clawbot", "target": "fixture"}},
                  deal=None, payload={"deal_id": "deal-1"}, send_fn=_send)
    revision = {"status": "applied", "reason": "applied_open", "deal_id": "deal-1",
                "account": "lx", "action": "open", "receipt_result_key": "recorded"}
    first = _send_receipt(tmp_path, **fields, result=revision)
    second = _send_receipt(tmp_path, **fields, result=revision)
    assert first["status"] == "failed" and second["status"] == "sent"
    assert calls[0]["idempotency_key"] == calls[1]["idempotency_key"]
    assert second["transport_idempotency_key"] == calls[1]["idempotency_key"]

    duplicate = _send_receipt(
        tmp_path, **fields,
        state={"processed_deal_ids": {"deal-1": {"status": "applied", "receipt": second}}},
        result={"status": "skipped", "reason": "duplicate_deal_id", "deal_id": "deal-1"},
    )
    assert duplicate["reason"] == "skipped_duplicate"
    assert len(calls) == 2

    corrected = _send_receipt(tmp_path, **fields, result={**revision, "receipt_result_key": "corrected"})
    assert corrected["status"] == "sent"
    assert calls[2]["idempotency_key"] != calls[1]["idempotency_key"]


def test_build_trade_intake_receipt_message_marks_unresolved() -> None:
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "unresolved",
            "reason": "missing_required_fields:multiplier",
            "deal_id": "deal-1",
            "account": "lx",
            "action": "open",
        },
        payload={"symbol": "9992.HK", "qty": 1, "price": 6.3},
    )

    assert "状态｜❌ 未记录" in msg
    assert msg.startswith("# OM · 回执 · lx")
    assert "类型｜成交" in msg
    assert "成交暂未记录，需要核查" in msg
    assert "missing_required_fields:multiplier" not in msg
    assert "9992.HK" in msg


def test_build_trade_intake_receipt_message_marks_ambiguous_assigned_stock_sale_as_pending_confirmation() -> None:
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "unresolved",
            "reason": "ambiguous_assigned_stock_sale",
            "deal_id": "deal-stock-1",
            "account": "lx",
            "action": "assigned_stock_sale",
            "diagnostics": {
                "candidates": [
                    {
                        "stock_lot_id": "assigned-stock-a",
                        "symbol": "FUTU",
                        "currency": "USD",
                        "shares_remaining": 100,
                        "stock_cost_per_share": 120.0,
                        "opened_at_ms": 1779167311000,
                        "reject_reasons": [],
                    },
                    {
                        "stock_lot_id": "assigned-stock-b",
                        "symbol": "FUTU",
                        "currency": "USD",
                        "shares_remaining": 100,
                        "stock_cost_per_share": 117.45,
                        "opened_at_ms": 1779253711000,
                        "reject_reasons": [],
                    },
                ]
            },
        },
        payload={"symbol": "FUTU", "qty": 100, "price": 100.0},
    )

    assert "状态｜⚠️ 待确认" in msg
    assert msg.startswith("# OM · 回执 · lx")
    assert "类型｜成交" in msg
    assert "确认后才能记录" in msg
    assert "A｜FUTU USD；剩余 100 股；成本 120.0/股" in msg
    assert "B｜FUTU USD；剩余 100 股；成本 117.45/股" in msg
    assert "下一步｜回复“选择 A”" in msg
    assert msg.index("下一步｜回复“选择 A”") < msg.index("编号｜`deal-stock-1`")
    assert "状态｜❌ 未记录" not in msg
    assert_mobile_flat_markdown(msg)


def test_build_trade_intake_receipt_message_marks_projection_verification_failure() -> None:
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "failed",
            "reason": "projection_verification_failed",
            "deal_id": "deal-1",
            "account": "lx",
            "action": "close",
        },
        payload={"symbol": "0700.HK", "qty": 2, "price": 1.2},
    )

    assert "状态｜❌ 写入异常" in msg
    assert "状态｜✅ 已完成" not in msg
    assert "成交记录与持仓核对不一致，需要核查" in msg
    assert "projection_verification_failed" not in msg


def test_build_trade_intake_receipt_message_marks_same_expiry_combo_relation_pending() -> None:
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied",
            "reason": "applied_open",
            "deal_id": "deal-same-expiry-call-1",
            "account": "lx",
            "action": "open",
            "diagnostics": {
                "combo_yield_enrichment": {
                    "structure_mode": "same_expiry_pair",
                    "pair_intent_id": None,
                    "combination_relation_pending": True,
                }
            },
        },
        payload={
            "symbol": "PDD",
            "option_type": "call",
            "side": "buy",
            "expiration_ymd": "2026-10-16",
            "strike": 100,
            "qty": 1,
            "price": 0.73,
            "multiplier": 100,
            "currency": "USD",
        },
    )

    assert "状态｜✅ 已完成" in msg
    assert "资金｜权利金毛流出 USD 73.00" in msg
    assert "策略｜归属尚未核实" in msg
    assert "pair_intent_id" not in msg


def test_build_trade_intake_receipt_message_does_not_claim_old_combo_adoption() -> None:
    msg = build_trade_intake_receipt_message(
        deal=None,
        result={
            "status": "applied",
            "reason": "applied_open",
            "deal_id": "call-open",
            "account": "sy",
            "action": "open",
            "operations": [{"event_id": "call-open"}],
            "diagnostics": {
                "combo_yield_enrichment": {
                    "combination_relation_pending": True,
                }
            },
            "combo_reconciliation": {
                "auto_adoptions": [
                    {
                        "status": "adopted",
                        "inference": {
                            "put_open_event_id": "put-open",
                            "call_open_event_id": "call-open",
                        },
                    }
                ]
            },
        },
        payload={"symbol": "0700.HK"},
    )

    assert "策略｜归属尚未核实" in msg
    assert "关系待确认" not in msg


def test_trade_receipt_preserves_normalized_feishu_size_error(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OM_FEISHU_BOT_USER_OPEN_ID", "ou_bot")
    out = _send_receipt(
        tmp_path,
        config={"notifications": {"enabled": True, "provider": "feishu_app"}},
        deal=None,
        result={"status": "applied", "reason": "applied_open", "deal_id": "deal-1", "account": "lx"},
        payload={"deal_id": "deal-1"},
        send_fn=lambda **_kwargs: {
            "command_ok": False,
            "delivery_confirmed": False,
            "returncode": 1,
            "error_code": "FEISHU_POST_TOO_LARGE",
        },
    )

    assert out["status"] == "failed"
    assert out["delivery_confirmed"] is False
    assert out["error_code"] == "FEISHU_POST_TOO_LARGE"


def test_receipt_distinguishes_recording_attribution_and_coverage():
    result = {"status":"applied","reason":"applied_open","account":"lx","action":"open","deal_id":"fill",
        "attribution_result":{"status":"linked","strategy":"wheel","origin":"rule","direction":"call",
        "coverage":{"status":"partial","target_shares":300,"committed_shares":100,"available_shares":200}}}
    message=build_trade_intake_receipt_message(deal=None,result=result,payload={})
    assert "按规则关联 Wheel" in message and "100 / 300 股，部分覆盖" in message
    assert "分支剩余｜200 股" in message
    assert "可开数量以账户容量检查为准" not in message
    result["attribution_result"]={"status":"pending"}
    message=build_trade_intake_receipt_message(deal=None,result=result,payload={})
    assert "归属待核对" in message and "按规则关联" not in message and "状态｜✅ 已完成" in message


def test_recorded_receipt_omits_machine_fields_and_counts_candidates():
    result = {"status":"applied","reason":"applied_open","receipt_kind":"recorded","account":"lx","action":"open",
        "deal_id":"deal-x","projection_status":"recorded_and_projected",
        "attribution_result":{"status":"pending","reason_codes":["multiple_strategy_candidates"],
            "candidate_ids":["combo-exposure:" + digit * 64 for digit in "012"],
            "execution_key":"execution:v1:" + "9" * 96}}
    message = build_trade_intake_receipt_message(deal=None, result=result, payload={
        "symbol":"0700.HK","option_type":"put","expiration_ymd":"2026-12-30","strike":410.0,
        "qty":1,"price":16.4,"side":"sell","multiplier":100,"currency":"HKD"})
    assert "策略｜成交已入账，归属待确认，OM Bot 查看（3 个候选）" in message
    assert "查询入口｜OM Bot：查看成交归属" in message
    assert "combo-exposure:" not in message and "execution:v1:" not in message
    assert "待核对｜" not in message and "投影｜" not in message
    assert "处理｜" not in message and "诊断｜" not in message
    assert "编号｜`deal-x`" in message


def test_lifecycle_receipt_renders_status_once():
    payload = _lifecycle_batch_member(1)["payload"]
    for transition in ("needs_review", "resolution_confirmed", "option_leg_closed"):
        message = build_trade_lifecycle_notification_message({**payload, "transition_type": transition})
        assert message.count("状态｜") == 1


def test_duplicate_receipt_does_not_claim_trade_was_not_recorded():
    from src.application.trades.receipt import build_trade_intake_receipt_message
    text = build_trade_intake_receipt_message(deal={}, result={
        'status': 'skipped', 'reason': 'duplicate_deal_id', 'account': 'lx'})
    assert '状态｜✅ 已处理' in text
    assert '无需重复提交' in text
    assert '未记录' not in text
