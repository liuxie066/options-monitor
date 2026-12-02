from __future__ import annotations

from domain.domain.wheel import build_legacy_wheel_event, build_wheel_event, project_wheel_lifecycles


def _put_assignment_trade(
    *,
    event_id: str = "assign-put",
    account: str = "lx",
    symbol: str = "NVDA",
    option_type: str = "put",
    position_side: str = "short",
    multiplier: object = 100,
    event_time_ms: int = 2_000,
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "assignment",
        "event_time_ms": event_time_ms,
        "account": account,
        "symbol": symbol,
        "option_type": option_type,
        "position_side": position_side,
        "multiplier": multiplier,
    }


def _legacy_start(
    *,
    event_id: str = "wheel-start-1",
    lot_id: str = "assigned-stock-assign-put",
    source_trade_event_id: str = "assign-put",
    occurred_at_ms: int = 2_000,
) -> dict:
    return build_legacy_wheel_event(
        event_id=event_id,
        account="lx",
        lot_id=lot_id,
        event_type="wheel_started",
        occurred_at_ms=occurred_at_ms,
        recorded_at_ms=occurred_at_ms + 1,
        source_trade_event_id=source_trade_event_id,
        payload={"request_id": f"start:{event_id}"},
    )


def _stock_projection(
    *,
    lot_id: str = "assigned-stock-assign-put",
    source_assignment_event_id: str = "assign-put",
    symbol: str = "NVDA",
    shares_remaining: object = 200,
    extra_lots: list[dict] | None = None,
    review_rows: list[dict] | None = None,
) -> dict:
    rows = [
        {
            "stock_lot_id": lot_id,
            "source_assignment_event_id": source_assignment_event_id,
            "account": "lx",
            "symbol": symbol,
            "shares_opened": 200,
            "shares_remaining": shares_remaining,
            "shares_sold": 0,
            "assignment_price": 100,
            "assignment_fees": 0,
            "stock_cost_basis_total": 20_000,
            "sale_event_ids": [],
        }
    ]
    if extra_lots:
        rows.extend(extra_lots)
    return {
        "_all_assigned_stock_lots": rows,
        "assigned_stock_review_rows": list(review_rows or []),
    }


def _call_lot(
    *,
    record_id: str = "call-lot-1",
    open_event_id: str = "open-call-1",
    contracts_open: int = 1,
    multiplier: object = 100,
    option_type: str = "call",
    position_side: str = "short",
    symbol: str = "NVDA",
    extra_fields: dict | None = None,
) -> dict:
    fields = {
        "lot_id": record_id,
        "open_event_id": open_event_id,
        "contract_key": {
            "broker": "富途",
            "account": "lx",
            "underlying_symbol": symbol,
            "option_type": option_type,
            "strike": "110",
            "expiration_ymd": "2026-08-21",
            "asset_type": "option",
        },
        "position_side": position_side,
        "status": "open" if contracts_open > 0 else "close",
        "contracts_open": contracts_open,
        "contracts_opened": max(contracts_open, 1),
        "multiplier": multiplier,
    }
    if extra_fields:
        fields.update(extra_fields)
    return {"record_id": record_id, "fields": fields}


def _call_open_trade(
    *,
    event_id: str = "open-call-1",
    lot_id: str = "call-lot-1",
    event_time_ms: int = 2_500,
    raw_payload: dict | None = None,
) -> dict:
    return {
        "event_id": event_id,
        "event_type": "open",
        "event_time_ms": event_time_ms,
        "lot_id": lot_id,
        "account": "lx",
        "symbol": "NVDA",
        "option_type": "call",
        "position_side": "short",
        "multiplier": 100,
        "raw_payload": (
            dict(raw_payload)
            if raw_payload is not None
            else {
                "strategy": "wheel",
                "leg_role": "wheel_call",
                "source_stock_lot_id": "assigned-stock-assign-put",
            }
        ),
    }


def test_duplicate_starts_and_terminals_and_stock_conflicts() -> None:
    duplicate_stock = {
        "stock_lot_id": "assigned-stock-assign-put",
        "source_assignment_event_id": "assign-put",
        "account": "lx",
        "symbol": "NVDA",
        "shares_remaining": 100,
    }
    end_manual = build_legacy_wheel_event(
        event_id="end-manual",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_manual_ended",
        occurred_at_ms=3_000,
        recorded_at_ms=3_001,
        payload={"request_id": "manual-1"},
    )
    end_called = build_legacy_wheel_event(
        event_id="end-called",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_called_away",
        occurred_at_ms=3_100,
        recorded_at_ms=3_101,
        source_trade_event_id="unknown-assign",
        payload={"request_id": "called-1"},
    )

    batches = project_wheel_lifecycles(
        [_legacy_start(event_id="s1"), _legacy_start(event_id="s2", occurred_at_ms=2_100), end_manual, end_called],
        [_put_assignment_trade()],
        [],
        _stock_projection(extra_lots=[duplicate_stock], review_rows=[{"stock_lot_id": "assigned-stock-assign-put", "status": "source_conflict"}]),
        4_000,
    )
    assert len(batches) == 1
    batch = batches[0]
    assert batch["integrity_status"] == "conflict"
    assert batch["lifecycle_status"] == "active"
    assert batch["phase"] is None
    assert batch["terminal_event_id"] is None
    assert set(batch["reason_codes"]) >= {
        "wheel_start_conflict",
        "wheel_terminal_conflict",
        "assigned_stock_lot_conflict",
        "wheel_called_away_source_invalid",
        "called_away_stock_not_zero",
        "assigned_stock_projection_conflict",
    }


def test_overcoverage_invalid_multiplier_and_linkage_conflict() -> None:
    good_overcover_lot = _call_lot(record_id="call-lot-1", open_event_id="open-call-1", contracts_open=3)
    bad_mult_lot = _call_lot(record_id="call-lot-2", open_event_id="open-call-2", contracts_open=1, multiplier="bad")
    bad_link_lot = _call_lot(record_id="call-lot-3", open_event_id="open-call-3", contracts_open=1, position_side="long")

    trades = [
        _put_assignment_trade(),
        _call_open_trade(event_id="open-call-1", lot_id="call-lot-1"),
        _call_open_trade(event_id="open-call-2", lot_id="call-lot-2"),
        _call_open_trade(event_id="open-call-3", lot_id="call-lot-3"),
    ]
    batch = project_wheel_lifecycles(
        [_legacy_start()],
        trades,
        [good_overcover_lot, bad_mult_lot, bad_link_lot],
        _stock_projection(shares_remaining=200),
        4_000,
    )[0]
    assert batch["integrity_status"] == "conflict"
    assert batch["phase"] is None
    assert batch["active_call_lot_ids"] == ["call-lot-1", "call-lot-2"]
    assert batch["active_option_committed_shares"] is None
    assert set(batch["reason_codes"]) == {
        "wheel_call_linkage_conflict",
        "wheel_call_multiplier_invalid",
        "wheel_call_overcovers_batch",
    }


def test_manual_end_with_active_call_or_intent_and_intent_reservation() -> None:
    intent = build_legacy_wheel_event(
        event_id="intent-1",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_intent_created",
        occurred_at_ms=2_500,
        recorded_at_ms=2_501,
        intent_id="intent-a",
        payload={"request_id": "req-intent-1", "contracts": 1, "multiplier": 100, "expires_at_ms": 10_000},
    )
    pending_batch = project_wheel_lifecycles(
        [_legacy_start(), intent],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining=200),
        3_000,
    )[0]
    assert pending_batch["integrity_status"] == "trusted"
    assert pending_batch["lifecycle_status"] == "active"
    assert pending_batch["phase"] == "call_pending"
    assert pending_batch["active_intent_ids"] == ["intent-a"]
    assert pending_batch["active_intent_reserved_shares"] == 100

    manual_end = build_legacy_wheel_event(
        event_id="manual-end-1",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_manual_ended",
        occurred_at_ms=2_800,
        recorded_at_ms=2_801,
        payload={"request_id": "req-end-1"},
    )
    conflict_batch = project_wheel_lifecycles(
        [_legacy_start(), intent, manual_end],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining=200),
        3_000,
    )[0]
    assert conflict_batch["integrity_status"] == "conflict"
    assert conflict_batch["lifecycle_status"] == "manual_ended"
    assert conflict_batch["phase"] is None
    assert conflict_batch["terminal_event_id"] == "manual-end-1"
    assert "manual_end_has_active_call_or_intent" in conflict_batch["reason_codes"]


def test_residual_stock_data_unavailable_and_unresolved_calls_with_rejection() -> None:
    residual = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining=50),
        3_000,
    )[0]
    assert residual["integrity_status"] == "trusted"
    assert residual["phase"] == "residual_stock"
    assert residual["shares_remaining"] == 50

    no_stock = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade()],
        [],
        {"_all_assigned_stock_lots": [], "assigned_stock_review_rows": []},
        3_000,
    )[0]
    assert no_stock["integrity_status"] == "trusted"
    assert no_stock["phase"] == "data_unavailable"
    assert no_stock["shares_remaining"] is None

    unowned_open = _call_lot(record_id="unowned-1", open_event_id="open-unowned-1", contracts_open=1)
    rejected_open = _call_lot(record_id="rejected-1", open_event_id="open-rejected-1", contracts_open=1)
    reject_event = build_legacy_wheel_event(
        event_id="reject-1",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_linkage_rejected",
        occurred_at_ms=2_600,
        recorded_at_ms=2_601,
        payload={"request_id": "rej-1", "call_open_event_id": "open-rejected-1"},
    )
    unresolved = project_wheel_lifecycles(
        [_legacy_start(), reject_event],
        [
            _put_assignment_trade(),
            _call_open_trade(event_id="open-unowned-1", lot_id="unowned-1", raw_payload={}),
            _call_open_trade(event_id="open-rejected-1", lot_id="rejected-1", raw_payload={}),
        ],
        [unowned_open, rejected_open],
        _stock_projection(shares_remaining=100),
        3_000,
    )[0]
    assert unresolved["phase"] == "linkage_unresolved"
    assert unresolved["unresolved_call_lot_ids"] == ["unowned-1"]


def test_historical_as_of_truncates_strategy_adjust_but_keeps_late_economic_correction() -> None:
    call_lot = _call_lot(record_id="call-lot-1", open_event_id="open-call-1", contracts_open=1)
    open_unlinked = _call_open_trade(event_id="open-call-1", lot_id="call-lot-1", event_time_ms=2_200, raw_payload={})
    late_strategy_adjust = {
        "event_id": "adj-strategy-late",
        "event_type": "adjust",
        "event_time_ms": 5_000,
        "target_lot_id": "call-lot-1",
        "account": "lx",
        "symbol": "NVDA",
        "raw_payload": {
            "patch": {
                "strategy": "wheel",
                "leg_role": "wheel_call",
                "source_stock_lot_id": "assigned-stock-assign-put",
            }
        },
    }
    late_fee_correction = {
        "event_id": "adj-fee-late",
        "event_type": "adjust",
        "event_time_ms": 6_000,
        "target_lot_id": "call-lot-1",
        "account": "lx",
        "symbol": "NVDA",
        "raw_payload": {"patch": {"fees": 3.5}},
    }

    before_strategy = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade(), open_unlinked, late_strategy_adjust, late_fee_correction],
        [call_lot],
        _stock_projection(shares_remaining=100),
        3_000,
    )[0]
    after_strategy = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade(), open_unlinked, late_strategy_adjust, late_fee_correction],
        [call_lot],
        _stock_projection(shares_remaining=100),
        5_500,
    )[0]
    without_fee = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade(), open_unlinked, late_strategy_adjust],
        [call_lot],
        _stock_projection(shares_remaining=100),
        3_000,
    )[0]
    without_proj_hash = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade(), open_unlinked, late_strategy_adjust, late_fee_correction],
        [call_lot],
        _stock_projection(shares_remaining=100),
        3_000,
        _include_projection_hash=False,
    )[0]

    # At t=3000, strategy adjust (t=5000) is NOT applied yet -> call is unresolved, not linked
    assert before_strategy["phase"] == "linkage_unresolved"
    assert before_strategy["active_call_lot_ids"] == []
    assert before_strategy["unresolved_call_lot_ids"] == ["call-lot-1"]
    # At t=5500, strategy adjust IS applied -> call is linked and open
    assert after_strategy["phase"] == "call_open"
    assert after_strategy["active_call_lot_ids"] == ["call-lot-1"]
    assert after_strategy["unresolved_call_lot_ids"] == []
    # Late economic correction (t=6000) still enters generation_trade_events at t=3000 -> changes hash
    assert before_strategy["batch_generation_hash"] != without_fee["batch_generation_hash"]
    assert before_strategy["projection_hash"] != without_fee["projection_hash"]
    # Optional projection hash contract
    assert "projection_hash" not in without_proj_hash
    assert {k: v for k, v in before_strategy.items() if k != "projection_hash"} == without_proj_hash

    # Lock exact canonical hashes against pre-refactor (1055c7033) baseline behavior
    assert before_strategy["batch_generation_hash"] == (
        "a680bc42e07d95e0ad35024c7fbfe4701ce4f99f9bd188f9e7a706a06b15ddad"
    )
    assert before_strategy["projection_hash"] == (
        "787dbd474e4e6f20207e374e8a5fc628619b9e32da37dbb7f298918b90bbdfaf"
    )
    assert after_strategy["batch_generation_hash"] == (
        "507e0b71301532b696b4e1420eaecdda96628d3f992b7fc1e2a1f5bb88eea79e"
    )
    assert after_strategy["projection_hash"] == (
        "76fce5a7b54047b061ab87b91d04f439adf1b75641bcdbd76fdf514e61005ca7"
    )
    assert after_strategy["batch_generation_hash"] != before_strategy["batch_generation_hash"]


def test_v2_non_legacy_events_are_ignored_in_legacy_projection() -> None:
    v2_branch = build_wheel_event(
        event_id="v2-create-1",
        account="lx",
        lot_id="branch-v2-only",
        event_type="wheel_branch_created",
        occurred_at_ms=2_000,
        recorded_at_ms=2_001,
        payload={"direction": "put", "symbol": "NVDA", "market": "us", "request_id": "v2-1"},
    )
    batches = project_wheel_lifecycles(
        [_legacy_start(), v2_branch],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining=100),
        3_000,
    )
    assert [batch["stock_lot_id"] for batch in batches] == ["assigned-stock-assign-put"]
    assert batches[0]["phase"] == "ready"


def test_called_away_happy_path_and_invalid_start_and_intent_units() -> None:
    closed_call = _call_lot(record_id="call-lot-1", open_event_id="open-call-1", contracts_open=0)
    call_assign = {
        "event_id": "assign-call-1",
        "event_type": "assignment",
        "event_time_ms": 3_000,
        "target_lot_id": "call-lot-1",
        "account": "lx",
        "symbol": "NVDA",
        "option_type": "call",
        "position_side": "short",
        "multiplier": 100,
    }
    called_away = build_legacy_wheel_event(
        event_id="called-away-1",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_called_away",
        occurred_at_ms=3_100,
        recorded_at_ms=3_101,
        source_trade_event_id="assign-call-1",
        payload={"request_id": "called-ok-1"},
    )
    done_batch = project_wheel_lifecycles(
        [_legacy_start(), called_away],
        [_put_assignment_trade(), _call_open_trade(), call_assign],
        [closed_call],
        _stock_projection(shares_remaining=0),
        4_000,
    )[0]
    assert done_batch["integrity_status"] == "trusted"
    assert done_batch["lifecycle_status"] == "called_away"
    assert done_batch["phase"] is None
    assert done_batch["terminal_event_id"] == "called-away-1"
    assert done_batch["reason_codes"] == []

    bad_intent = build_legacy_wheel_event(
        event_id="intent-bad-mult",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_intent_created",
        occurred_at_ms=2_500,
        recorded_at_ms=2_501,
        intent_id="intent-bad",
        payload={"request_id": "req-bad-mult", "contracts": 1, "multiplier": "oops", "expires_at_ms": 10_000},
    )
    bad_batch = project_wheel_lifecycles(
        [_legacy_start(), bad_intent],
        [_put_assignment_trade(multiplier=0, option_type="call")],
        [],
        _stock_projection(source_assignment_event_id="other-assign", shares_remaining=-10),
        3_000,
    )[0]
    assert bad_batch["integrity_status"] == "conflict"
    assert bad_batch["active_intent_reserved_shares"] is None
    assert set(bad_batch["reason_codes"]) >= {
        "wheel_start_source_invalid",
        "wheel_start_stock_lot_mismatch",
        "assigned_stock_shares_conflict",
        "contract_multiplier_unavailable",
        "wheel_intent_units_invalid",
    }


def test_orphan_group_trusted_manual_end_fallback_stock_and_conflict_intent_suppression() -> None:
    orphan_only = build_legacy_wheel_event(
        event_id="orphan-end",
        account="lx",
        lot_id="assigned-stock-orphan",
        event_type="wheel_manual_ended",
        occurred_at_ms=2_500,
        recorded_at_ms=2_501,
        payload={"request_id": "orphan-1"},
    )
    assert project_wheel_lifecycles([orphan_only], [_put_assignment_trade()], [], _stock_projection(), 3_000) == []

    trusted_end = build_legacy_wheel_event(
        event_id="trusted-manual-end",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_manual_ended",
        occurred_at_ms=2_500,
        recorded_at_ms=2_501,
        payload={"request_id": "manual-clean-1"},
    )
    fallback_stock = {
        "assigned_stock_lots": [
            {
                "stock_lot_id": "assigned-stock-assign-put",
                "source_assignment_event_id": "assign-put",
                "account": "lx",
                "symbol": "NVDA",
                "shares_remaining": 100,
            }
        ],
        "assigned_stock_review_rows": [],
    }
    ended = project_wheel_lifecycles(
        [_legacy_start(), trusted_end],
        [_put_assignment_trade()],
        [],
        fallback_stock,
        3_000,
    )[0]
    assert ended["integrity_status"] == "trusted"
    assert ended["lifecycle_status"] == "manual_ended"
    assert ended["phase"] is None
    assert ended["shares_remaining"] == 100

    bad_shares = project_wheel_lifecycles(
        [_legacy_start()],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining="not-an-int"),
        3_000,
    )[0]
    assert bad_shares["integrity_status"] == "trusted"
    assert bad_shares["phase"] == "data_unavailable"
    assert bad_shares["shares_remaining"] is None
    assert "assigned_stock_shares_unavailable" in bad_shares["reason_codes"]

    valid_intent = build_legacy_wheel_event(
        event_id="intent-ok",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_intent_created",
        occurred_at_ms=2_500,
        recorded_at_ms=2_501,
        intent_id="intent-ok-id",
        payload={"request_id": "req-ok", "contracts": 1, "multiplier": 100, "expires_at_ms": 10_000},
    )
    dup_conflict_intent_a = build_legacy_wheel_event(
        event_id="intent-dup-1",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_intent_created",
        occurred_at_ms=2_600,
        recorded_at_ms=2_601,
        intent_id="intent-dup-id",
        payload={"request_id": "req-dup-1", "contracts": 1, "multiplier": 100, "expires_at_ms": 10_000},
    )
    dup_conflict_intent_b = build_legacy_wheel_event(
        event_id="intent-dup-2",
        account="lx",
        lot_id="assigned-stock-assign-put",
        event_type="wheel_call_intent_created",
        occurred_at_ms=2_605,
        recorded_at_ms=2_606,
        intent_id="intent-dup-id",
        payload={"request_id": "req-dup-2", "contracts": 1, "multiplier": 100, "expires_at_ms": 10_000},
    )
    conflict_intents = project_wheel_lifecycles(
        [_legacy_start(), valid_intent, dup_conflict_intent_a, dup_conflict_intent_b],
        [_put_assignment_trade()],
        [],
        _stock_projection(shares_remaining=200),
        3_000,
    )[0]
    assert conflict_intents["integrity_status"] == "conflict"
    assert conflict_intents["active_intent_ids"] == ["intent-ok-id"]
    assert conflict_intents["active_intent_reserved_shares"] is None
    assert "intent_creation_conflict" in conflict_intents["reason_codes"]
