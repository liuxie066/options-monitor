from __future__ import annotations

from tests.ledger_sqlite_test_support import connect_ledger_fixture

import hashlib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.identity import position_key_for
from domain.domain.option_lifecycle import expiration_observation_start_ms
from src.application.ledger.api import (
    lifecycle_option_close_anchor_facts,
)
from src.application.ledger.decision_snapshot import (
    decision_state_snapshot,
)
from src.application.ledger.lifecycle_overlay import (
    lifecycle_case_resolution as resolved_lifecycle_case,
    resolve_lifecycle_account_rows,
)
from src.application.ledger.notification_outbox import (
    build_notification_intent,
)
from src.application.ledger.repository import (
    SQLiteOptionPositionsRepository,
)
from src.application.ledger.read_model import load_position_lot_records
from src.application.ledger.source_consumption import (
    build_source_consumption_claim,
    canonical_source_payload_hash,
)
from src.application.ledger.writer import persist_trade_event_object
from src.application.trades.auto_intake import (
    _lifecycle_delivery_status,
    _refresh_lifecycle_delivery_status,
)
from src.application.trades.lifecycle_reconciliation import (
    discover_lifecycle_cases,
    lifecycle_case_read_model,
    reconcile_lifecycle_evidence,
)
from src.application.positions.context_builder import (
    build_context,
    build_lifecycle_read_models_from_decision_snapshot,
)
from src.application.daily_decision_brief_service import _build_funds
from src.application.trades.lifecycle_outbox import (
    CLAIM_LEASE_MS,
    QUIET_WINDOW_MS,
    build_notification_batch_route,
    claim_next_notification,
    complete_notification_attempt,
    dispatch_notification_batch_once,
    enqueue_notification_intent,
    mark_notification_send_started,
    reconcile_unknown_notification,
    recover_stale_notifications,
)
from src.application.trades.close_reason_evidence import (
    build_lifecycle_timing_policy,
)
from src.application.trades.manual_lifecycle_resolution import (
    resolve_lifecycle_manually,
)


EXPIRATION_YMD = "2026-08-21"


def _us_physical_timing_policy(*, case_id: str, observed_at_ms: int) -> dict:
    return build_lifecycle_timing_policy(
        case_id=case_id,
        market="US",
        expiration_ymd=EXPIRATION_YMD,
        contract_metadata={
            "settlement_style": "physical",
            "underlying_security_type": "equity",
            "last_trade_cutoff_ms": observed_at_ms - 1,
            "last_trade_cutoff_source": "instrument_policy_registry",
        },
        trading_days=[
            {"date": "2026-08-21", "type": "TRADING"},
            {"date": "2026-08-24", "type": "TRADING"},
            {"date": "2026-08-25", "type": "TRADING"},
        ],
        calendar_source="test_calendar",
        calendar_observed_at_ms=observed_at_ms,
    )


def _legacy_option_raw(*, deal_id: str, observed_at_ms: int) -> dict:
    return {
        "internal_account": "lx",
        "futu_account_id": "1001",
        "deal_id": deal_id,
        "symbol": "NVDA",
        "option_type": "put",
        "strike": 100,
        "expiration_ymd": EXPIRATION_YMD,
        "contracts": 1,
        "currency": "USD",
        "multiplier": 100,
        "price": 0,
        "trade_time_ms": observed_at_ms,
        "visible_account_fields": {
            "futu_account_id": "1001",
            "trd_acc_id": "1001",
        },
        "raw_payload": {
            "futu_account_id": "1001",
            "trd_acc_id": "1001",
            "deal_id": deal_id,
        },
    }


def _canonical_put_contract() -> dict:
    return {
        "account": "lx",
        "broker": "富途",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "expiration_ymd": EXPIRATION_YMD,
        "currency": "USD",
        "multiplier": 100,
    }


def _historical_close_event(
    *,
    event_id: str,
    contract: ContractKey,
    target_lot_id: str,
    raw_payload: dict,
) -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        event_type="close",
        event_time_ms=1_800_000_000_000,
        contract_key=contract,
        contracts=1,
        price=1,
        currency="USD",
        source="history",
        multiplier=100,
        target_lot_id=target_lot_id,
        raw_payload=raw_payload,
    )


def _open_event() -> TradeEvent:
    contract = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100,
        expiration_ymd=EXPIRATION_YMD,
        )
    return TradeEvent(
        event_id="open-1",
        event_type="open",
        event_time_ms=1_700_000_000_000,
        contract_key=contract,
        contracts=1,
        price=2,
        currency="USD",
        source="test",
        multiplier=100,
        lot_id="lot-1",
        raw_payload={
            "fields": {
                "broker": "futu",
                "account": "lx",
                "symbol": "NVDA",
                "option_type": "put",
                "side": "short",
                "contracts": 1,
                "contracts_open": 1,
                "contracts_closed": 0,
                "currency": "USD",
                "strike": 100,
                "expiration_ymd": EXPIRATION_YMD,
                "multiplier": 100,
            }
        },
    )


def _case_with_option_anchor(
    tmp_path: Path,
    *,
    bind_timing: bool = True,
) -> tuple[SQLiteOptionPositionsRepository, str, int]:
    repo = SQLiteOptionPositionsRepository(
        tmp_path / "ledger.sqlite3"
    )
    persist_trade_event_object(repo, _open_event())
    observed_at_ms = expiration_observation_start_ms(
        EXPIRATION_YMD,
        "US",
    )
    assert observed_at_ms is not None
    case_id = discover_lifecycle_cases(
        repo,
        account="lx",
        observed_at_ms=observed_at_ms,
    )["created_case_ids"][0]
    option_source = "futu:lx:1001:option-close-1"
    option_evidence = {
        "evidence_id": "option-anchor-1",
        "case_id": case_id,
        "source_type": "futu_broker_deal",
        "source_event_id": option_source,
        "evidence_type": "option_zero_price_close",
        "account": "lx",
        "futu_account_id": "1001",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "expiration_ymd": EXPIRATION_YMD,
        "contracts": 1,
        "target_lot_id": "lot-1",
        "price": 0,
        "event_time_ms": observed_at_ms,
        "received_at_ms": observed_at_ms + 100,
    }
    assert repo.insert_trade_lifecycle_evidence_once(
        option_evidence
    )
    assert repo.bind_trade_lifecycle_case_futu_account_once(
        case_id=case_id,
        futu_account_id="1001",
    )
    assert repo.insert_trade_lifecycle_source_consumption_once(
        build_source_consumption_claim(
            source_key=option_source,
            case_id=case_id,
            owner_evidence_id="option-anchor-1",
            source_role="option_anchor",
            economic_payload=option_evidence,
        )
    )
    if bind_timing:
        assert repo.insert_trade_lifecycle_timing_policy_once(
            _us_physical_timing_policy(
                case_id=case_id,
                observed_at_ms=observed_at_ms,
            )
        )
    return repo, case_id, observed_at_ms


def test_coherent_lifecycle_reader_resolves_direct_anchor(
    tmp_path: Path,
) -> None:
    repo, case_id, _observed_at_ms = _case_with_option_anchor(
        tmp_path,
    )

    rows = repo.read_lifecycle_case_rows(case_id=case_id)
    resolution = resolve_lifecycle_account_rows(rows)
    case_resolution = resolved_lifecycle_case(
        resolution,
        case_id=case_id,
    )

    assert rows["requested_lifecycle_case_id"] == case_id
    assert len(rows["account_lifecycle_source_consumptions"]) == 1
    assert len(rows["account_lifecycle_timing_policies"]) == 1
    assert case_resolution is not None
    assert case_resolution["status"] == "direct"
    assert case_resolution["effective_reservations_by_lot"] == {
        "lot-1": 1
    }


def _legacy_terminal_mapping_fixture(
    tmp_path: Path,
    *,
    stock_price: int = 100,
    adopted_event: bool = False,
    case_multiplier: int = 100,
) -> tuple[
    SQLiteOptionPositionsRepository,
    str,
    dict,
    str,
]:
    repo = SQLiteOptionPositionsRepository(
        tmp_path / "ledger.sqlite3"
    )
    open_event = _open_event()
    persist_trade_event_object(repo, open_event)
    observed_at_ms = expiration_observation_start_ms(
        EXPIRATION_YMD,
        "US",
    )
    assert observed_at_ms is not None
    case_id = "legacy-terminal-case-1"
    terminal_event_id = "legacy-assignment-event-1"
    option_raw = _legacy_option_raw(
        deal_id="legacy-option-deal-1",
        observed_at_ms=observed_at_ms,
    )
    assert repo.upsert_trade_lifecycle_case(
        {
            "case_id": case_id,
            "case_key": "legacy-terminal-case-key-1",
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": EXPIRATION_YMD,
            "currency": "USD",
            "multiplier": case_multiplier,
            "contracts": 1,
            "decision_type": "assignment",
            "status": "ledger_written",
            "target_lot_ids": ["lot-1"],
            "adopted_event_ids": (
                [terminal_event_id] if adopted_event else []
            ),
            "raw": {"option_deal": option_raw},
        }
    )
    assert repo.insert_trade_lifecycle_evidence_once(
        {
            "evidence_id": "legacy-option-evidence-1",
            "case_id": case_id,
            "source_type": "futu_trade_push",
            "source_event_id": "legacy-option-deal-1",
            "evidence_type": "option_zero_price_close",
            "account": "lx",
            "symbol": "NVDA",
            "trade_time_ms": observed_at_ms,
            "raw": option_raw,
        }
    )
    stock_time_ms = observed_at_ms + 2_000
    stock_raw = {
        "internal_account": "lx",
        "futu_account_id": "1001",
        "deal_id": "legacy-stock-deal-1",
        "symbol": "NVDA",
        "contracts": 100,
        "price": stock_price,
        "side": "buy",
        "trade_time_ms": stock_time_ms,
        "visible_account_fields": {
            "futu_account_id": "1001",
            "trd_acc_id": "1001",
        },
        "raw_payload": {
            "futu_account_id": "1001",
            "trd_acc_id": "1001",
            "deal_id": "legacy-stock-deal-1",
        },
    }
    assert repo.insert_trade_lifecycle_evidence_once(
        {
            "evidence_id": "legacy-stock-evidence-1",
            "case_id": None,
            "source_type": "futu_trade_push",
            "source_event_id": "legacy-stock-deal-1",
            "evidence_type": "stock_settlement_leg",
            "account": "lx",
            "symbol": "NVDA",
            "side": "buy",
            "stock_qty": 100,
            "stock_price": stock_price,
            "trade_time_ms": stock_time_ms,
            "raw": stock_raw,
        }
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=terminal_event_id,
            event_type="assignment",
            event_time_ms=stock_time_ms,
            contract_key=open_event.contract_key,
            contracts=1,
            price=0,
            currency="USD",
            source="legacy_lifecycle",
            multiplier=100,
            target_lot_id="lot-1",
            raw_payload={
                **(
                    {}
                    if adopted_event
                    else {"case_id": case_id}
                ),
                # §9.2 step 3: the contract key no longer carries the position
                # side, so the assignment of the short put travels as the trade
                # side (a close of a short put is a buy).
                "side": "buy",
                "target_lot_id": "lot-1",
            },
        ),
    )
    mapping = {
        "schema_version": "lifecycle_explicit_mapping.v1",
        "rows": [
            {
                "legacy_case_id": case_id,
                "disposition": "terminal_frozen",
                "canonical_contract": _canonical_put_contract(),
                "target_contracts_by_lot": {"lot-1": 1},
                "terminal_type": "assignment",
                "terminal_event_ids": [terminal_event_id],
                "evidence_sources": [
                    {
                        "evidence_id": "legacy-option-evidence-1",
                        "source_key": (
                            "futu:lx:1001:legacy-option-deal-1"
                        ),
                        "source_role": "option_anchor",
                    },
                    {
                        "evidence_id": "legacy-stock-evidence-1",
                        "source_key": (
                            "futu:lx:1001:legacy-stock-deal-1"
                        ),
                        "source_role": "stock_settlement",
                    },
                ],
                "settlement_window": {
                    "start_ms": observed_at_ms,
                    "end_ms": observed_at_ms + 10_000,
                    "source": "frozen_broker_settlement_window",
                },
            }
        ],
    }
    return repo, case_id, mapping, terminal_event_id


def _inventory_row(inventory: dict, target_key: str) -> dict:
    return next(
        item
        for item in inventory["rows"]
        if item["target_key"] == target_key
    )




@pytest.mark.parametrize("payload, serialized", [
    (None, "{}"),
    (False, "{}"),
    ({}, "{}"),
    ([("b", 2), ("a", 1)], '{"a":1,"b":2}'),
    ({"z": [True, None], "a": "中文"}, '{"a":"中文","z":[true,null]}'),
    ({"value": float("nan")}, '{"value":NaN}'),
    ({"negative": float("-inf"), "positive": float("inf")}, '{"negative":-Infinity,"positive":Infinity}'),
])
def test_source_payload_hash_preserves_permissive_wire_bytes(payload, serialized) -> None:
    assert canonical_source_payload_hash(payload) == hashlib.sha256(serialized.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("payload", [1, {"value": object()}, {"value": {1}}, {1: "a", "b": "b"}])
def test_source_payload_hash_rejects_invalid_payloads(payload) -> None:
    with pytest.raises(TypeError):
        canonical_source_payload_hash(payload)


def test_source_claim_hash_ignores_push_poll_transport() -> None:
    base = {
        "account": "lx",
        "futu_account_id": "1001",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "expiration_ymd": EXPIRATION_YMD,
        "contracts": 1,
        "price": 0,
        "event_time_ms": 1_800_000_000_000,
    }
    push = build_source_consumption_claim(
        source_key="futu:lx:1001:deal-1",
        case_id="case-1",
        owner_evidence_id="evidence-1",
        source_role="option_anchor",
        economic_payload={
            **base,
            "_trade_intake_source": {"transport": "push"},
        },
    )
    poll = build_source_consumption_claim(
        source_key="futu:lx:1001:deal-1",
        case_id="case-1",
        owner_evidence_id="evidence-1",
        source_role="option_anchor",
        economic_payload={
            **base,
            "_trade_intake_source": {"transport": "poll"},
        },
    )
    changed = build_source_consumption_claim(
        source_key="futu:lx:1001:deal-1",
        case_id="case-1",
        owner_evidence_id="evidence-1",
        source_role="option_anchor",
        economic_payload={**base, "price": 1},
    )

    assert push == poll
    assert (
        push["source_payload_hash"]
        != changed["source_payload_hash"]
    )


def test_manual_correction_is_atomic_void_aware_and_idempotent(
    tmp_path: Path,
) -> None:
    repo, case_id, observed_at_ms = _case_with_option_anchor(
        tmp_path
    )
    expiry = reconcile_lifecycle_evidence(
        repo,
        evidence={
            "evidence_id": "expiry-1",
            "source_type": "broker_settlement_observation",
            "source_event_id": "observation-1",
            "evidence_type": "expire_close",
            "account": "lx",
            "symbol": "NVDA",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": EXPIRATION_YMD,
            "contracts": 1,
            "event_time_ms": observed_at_ms + 1,
            "target_lot_id": "lot-1",
        },
        case_id=case_id,
        apply_changes=True,
        now_ms=observed_at_ms + 1,
    )
    assert expiry.status == "applied"
    expire_event_id = str(
        expiry.allocation_plan[0]["canonical_terminal_event_id"]
    )
    expire_event = next(
        item
        for item in repo.list_trade_events()
        if item.get("event_id") == expire_event_id
    )
    expire_cash = expire_event["raw_payload"]["cash_conversions"][
        "option_trade_cash_gross"
    ]
    assert expire_cash["status"] == "observed"
    assert expire_cash["method"] == "zero_identity"
    assert expire_cash["amount_cny"] == "0"
    stock_source = "futu:lx:1001:stock-deal-1"
    assert repo.insert_trade_lifecycle_evidence_once(
        {
            "evidence_id": "stock-evidence-1",
            "case_id": None,
            "source_type": "futu_broker_deal",
            "source_event_id": stock_source,
            "evidence_type": "stock_settlement_leg",
            "account": "lx",
            "futu_account_id": "1001",
            "symbol": "NVDA",
            "side": "buy",
            "stock_qty": 100,
            "stock_price": 100,
            "trade_time_ms": observed_at_ms + 2,
            "order_id": "order-stock-1",
            "raw": {
                "futu_account_id": "1001",
                "symbol": "NVDA",
                "side": "buy",
                "contracts": 100,
                "price": 100,
                "trade_time_ms": observed_at_ms + 2,
            },
        }
    )
    current_revision = int(
        (
            repo.get_trade_lifecycle_case(case_id)[
                "derived_summary"
            ]
        )["resolution_revision"]
    )

    preview = resolve_lifecycle_manually(
        repo,
        case_id=case_id,
        expected_revision=current_revision,
        reason="assignment",
        broker_ref=stock_source,
        note="late broker assignment evidence",
        void_terminal_event_id=expire_event_id,
        apply_changes=False,
        now_ms=observed_at_ms + 3,
    )
    assert preview["status"] == "dry_run"
    assert repo.get_position_lot_fields("lot-1")[
        "contracts_open"
    ] == 0

    applied = resolve_lifecycle_manually(
        repo,
        case_id=case_id,
        expected_revision=current_revision,
        reason="assignment",
        broker_ref=stock_source,
        note="late broker assignment evidence",
        void_terminal_event_id=expire_event_id,
        apply_changes=True,
        now_ms=observed_at_ms + 3,
    )
    assert applied["status"] == "applied"
    assert applied["next_revision"] == current_revision + 1
    assert repo.get_position_lot_fields("lot-1")[
        "contracts_open"
    ] == 0
    allocations = repo.list_trade_lifecycle_allocations(
        case_id=case_id
    )
    assert {item["terminal_type"] for item in allocations} == {
        "expire_close",
        "assignment",
    }
    void_targets = {
        str(item.get("target_event_id") or "")
        for item in repo.list_trade_events()
        if item.get("event_type") == "void"
    }
    assert expire_event_id in void_targets
    correction_rows = [
        item
        for item in repo.list_trade_lifecycle_notifications(
            case_id=case_id
        )
        if item["transition_type"] == "resolution_corrected"
    ]
    assert len(correction_rows) == 1
    notification_count = len(
        repo.list_trade_lifecycle_notifications(case_id=case_id)
    )

    repeated = resolve_lifecycle_manually(
        repo,
        case_id=case_id,
        expected_revision=current_revision,
        reason="assignment",
        broker_ref=stock_source,
        note="late broker assignment evidence",
        void_terminal_event_id=expire_event_id,
        apply_changes=True,
        now_ms=observed_at_ms + 3,
    )
    assert repeated["status"] == "idempotent"
    assert len(
        repo.list_trade_lifecycle_notifications(case_id=case_id)
    ) == notification_count






def _migration_stock_evidence(*, case_id: str, evidence_id: str, deal_id: str, observed_at_ms: int) -> dict:
    return {
        "evidence_id": evidence_id, "case_id": case_id,
        "source_type": "futu_broker_deal", "source_event_id": f"futu:lx:1001:{deal_id}",
        "evidence_type": "stock_settlement_leg", "account": "lx", "futu_account_id": "1001",
        "symbol": "NVDA", "side": "buy", "shares": 100, "stock_qty": 100,
        "price": 100, "stock_price": 100, "event_time_ms": observed_at_ms,
        "trade_time_ms": observed_at_ms,
        "raw": {"internal_account": "lx", "futu_account_id": "1001", "deal_id": deal_id,
                "symbol": "NVDA", "side": "buy", "contracts": 100, "price": 100,
                "trade_time_ms": observed_at_ms,
                "raw_payload": {"futu_account_id": "1001", "trd_acc_id": "1001", "deal_id": deal_id}},
    }




















def test_outbox_stale_boundaries_and_resend_revision_split(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(
        tmp_path / "ledger.sqlite3"
    )

    def _intent(suffix: str) -> dict:
        return build_notification_intent(
            case_id=f"case-{suffix}",
            transition_type="resolution_confirmed",
            resolution_revision=7,
            transition_key=f"lifecycle:case-{suffix}:final",
            state_fingerprint=f"state-{suffix}",
            payload={
                "account": "lx",
                "case_id": f"case-{suffix}",
            },
        )

    first = _intent("claimed")
    enqueue_notification_intent(repo, first)
    first_due_at = int(
        repo.get_trade_lifecycle_notification(
            first["outbox_id"]
        )["next_attempt_at_ms"]
    )
    claimed = claim_next_notification(
        repo,
        now_ms=first_due_at,
        claim_id="claim-1",
    )
    assert claimed is not None
    recovered = recover_stale_notifications(
        repo,
        now_ms=first_due_at + CLAIM_LEASE_MS + 1,
    )
    assert recovered["reclaimed_claimed_count"] == 1
    assert repo.get_trade_lifecycle_notification(
        first["outbox_id"]
    )["status"] == "pending"

    second_claim_at = first_due_at + CLAIM_LEASE_MS + 2
    claimed_second = claim_next_notification(
        repo,
        now_ms=second_claim_at,
        claim_id="claim-2",
        account="lx",
    )
    assert claimed_second is not None
    mark_notification_send_started(
        repo,
        outbox_id=claimed_second["outbox_id"],
        claim_id="claim-2",
        now_ms=second_claim_at,
    )
    frozen = recover_stale_notifications(
        repo,
        now_ms=second_claim_at + CLAIM_LEASE_MS + 1,
    )
    assert frozen["frozen_unknown_count"] == 1
    unknown = repo.get_trade_lifecycle_notification(
        claimed_second["outbox_id"]
    )
    assert unknown["status"] == "unknown"

    resend = reconcile_unknown_notification(
        repo,
        outbox_id=unknown["outbox_id"],
        action="resend",
        broker_ref="operator-check-1",
        note="provider acceptance could not be proven",
        apply_changes=True,
        now_ms=3_000,
    )
    compensating = resend["compensating_outbox"]
    assert compensating["resolution_revision"] == 7
    assert compensating["delivery_revision"] == 1
    assert (
        compensating["state_fingerprint"]
        == unknown["state_fingerprint"]
    )
    assert repo.get_trade_lifecycle_notification(
        unknown["outbox_id"]
    )["status"] == "unknown"


def test_accepted_outbox_must_become_unknown_before_resend(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(
        tmp_path / "ledger.sqlite3"
    )
    intent = build_notification_intent(
        case_id="case-accepted",
        transition_type="resolution_confirmed",
        resolution_revision=4,
        transition_key="lifecycle:case-accepted:final",
        state_fingerprint="state-accepted",
        payload={"account": "lx", "case_id": "case-accepted"},
    )
    enqueue_notification_intent(repo, intent)
    due_at = int(
        repo.get_trade_lifecycle_notification(
            intent["outbox_id"]
        )["next_attempt_at_ms"]
    )
    claimed = claim_next_notification(
        repo,
        now_ms=due_at,
        claim_id="accepted-claim",
    )
    assert claimed is not None
    mark_notification_send_started(
        repo,
        outbox_id=intent["outbox_id"],
        claim_id="accepted-claim",
        now_ms=due_at,
    )
    complete_notification_attempt(
        repo,
        outbox_id=intent["outbox_id"],
        claim_id="accepted-claim",
        outcome="accepted",
        now_ms=due_at + 1,
        provider_message_id="provider-message-1",
        provider_receipt={
            "status": "accepted",
            "request_id": "request-1",
        },
    )

    with pytest.raises(
        ValueError,
        match="notification reconciliation action is invalid",
    ):
        reconcile_unknown_notification(
            repo,
            outbox_id=intent["outbox_id"],
            action="resend",
            broker_ref="provider-check-1",
            note="accepted is not eligible for direct resend",
            apply_changes=True,
            now_ms=due_at + 2,
        )

    reconciled = reconcile_unknown_notification(
        repo,
        outbox_id=intent["outbox_id"],
        action="unknown",
        broker_ref="provider-check-2",
        note="provider could not confirm final delivery",
        apply_changes=True,
        now_ms=due_at + 3,
    )
    row = reconciled["outbox"]
    assert row["status"] == "unknown"
    assert row["provider_message_id"] == "provider-message-1"
    assert row["provider_receipt"]["action"] == "unknown"
    assert row["provider_receipt"][
        "original_provider_receipt"
    ] == {
        "status": "accepted",
        "request_id": "request-1",
    }
















def test_outbox_v1_schema_upgrade_preserves_delivery_state(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    with connect_ledger_fixture(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE trade_lifecycle_notification_outbox (
              outbox_id TEXT PRIMARY KEY,
              case_id TEXT NOT NULL,
              transition_type TEXT NOT NULL,
              resolution_revision INTEGER NOT NULL,
              status TEXT NOT NULL,
              payload_json TEXT NOT NULL,
              payload_hash TEXT NOT NULL,
              provider_message_id TEXT,
              claim_id TEXT,
              claimed_at_ms INTEGER,
              send_started_at_ms INTEGER,
              attempt_count INTEGER NOT NULL DEFAULT 0,
              next_attempt_at_ms INTEGER,
              last_error TEXT,
              provider_receipt_json TEXT,
              created_at_ms INTEGER NOT NULL,
              updated_at_ms INTEGER NOT NULL,
              confirmed_at_ms INTEGER,
              UNIQUE(case_id, transition_type, resolution_revision)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO trade_lifecycle_notification_outbox (
              outbox_id, case_id, transition_type,
              resolution_revision, status, payload_json,
              payload_hash, provider_message_id, claim_id,
              claimed_at_ms, send_started_at_ms, attempt_count,
              next_attempt_at_ms, last_error,
              provider_receipt_json, created_at_ms,
              updated_at_ms, confirmed_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "legacy-outbox-1",
                "case-legacy",
                "resolution_confirmed",
                3,
                "accepted",
                json.dumps({"account": "lx"}),
                "legacy-payload-hash",
                "provider-1",
                "claim-1",
                10,
                11,
                2,
                None,
                None,
                json.dumps({"accepted": True}),
                12,
                13,
                None,
            ),
        )

    repo = SQLiteOptionPositionsRepository(db_path)
    row = repo.get_trade_lifecycle_notification(
        "legacy-outbox-1"
    )
    assert row is not None
    assert row["status"] == "accepted"
    assert row["attempt_count"] == 2
    assert row["provider_message_id"] == "provider-1"
    assert row["provider_receipt"] == {"accepted": True}
    assert row["delivery_revision"] == 0
    assert row["transition_key"] == "legacy:legacy-outbox-1"
    assert row["state_fingerprint"] == "legacy-payload-hash"
    assert row["delivery_batch_id"] is None
    assert repo.list_trade_lifecycle_notification_batches() == []


def test_lifecycle_delivery_status_separates_case_and_outbox_states(
    tmp_path: Path,
) -> None:
    repo, case_id, observed_at_ms = _case_with_option_anchor(
        tmp_path
    )
    lifecycle_case = repo.get_trade_lifecycle_case(case_id)
    assert lifecycle_case is not None
    lifecycle_case["status"] = "waiting_settlement_evidence"
    lifecycle_case["derived_summary"] = {
        "reason_state": "cause_pending",
        "settlement_deadline_ms": observed_at_ms + 500,
    }
    assert repo.upsert_trade_lifecycle_case(lifecycle_case)
    intent = build_notification_intent(
        case_id=case_id,
        transition_type="option_leg_closed",
        resolution_revision=1,
        transition_key=f"lifecycle:{case_id}:option_leg_closed",
        state_fingerprint="status-test-state",
        payload={"account": "lx", "case_id": case_id},
    )
    assert repo.insert_trade_lifecycle_notification_once(intent)
    outbox = repo.get_trade_lifecycle_notification(intent["outbox_id"])
    assert outbox is not None

    status = _lifecycle_delivery_status(
        repo,
        account="lx",
        now_ms=max(observed_at_ms + 1_000, int(outbox["created_at_ms"])),
    )
    assert status["schema_version"] == (
        "trade_lifecycle_delivery_status.v2"
    )
    assert status["reason_state_counts"]["cause_pending"] == 1
    assert status["overdue_pending_count"] == 1
    assert status["oldest_pending_case"]["case_id"] == case_id
    assert status["outbox_status_counts"]["pending"] == 1
    assert status["unbound_eligible_count"] == 1
    assert status["oldest_unbound_eligible"]["case_id"] == case_id
    assert status["delivery_batch_count"] == 0
    assert status["batched_member_count"] == 0
    assert status["messages_avoided"]["total"] == 0
    assert status["oldest_unknown_outbox"] is None


def test_lifecycle_delivery_status_reports_batch_scope_without_target(
    tmp_path: Path,
) -> None:
    repo, case_id, _observed_at_ms = _case_with_option_anchor(
        tmp_path
    )
    for revision, transition in (
        (1, "option_leg_closed"),
        (2, "needs_review"),
    ):
        intent = build_notification_intent(
            case_id=case_id,
            transition_type=transition,
            resolution_revision=revision,
            transition_key=(
                f"lifecycle:{case_id}:{transition}:{revision}"
            ),
            state_fingerprint=f"batch-status-{revision}",
            payload={
                "account": "lx",
                "case_id": case_id,
                "transition_type": transition,
            },
        )
        assert repo.insert_trade_lifecycle_notification_once(intent)
    rows = repo.list_trade_lifecycle_notifications(case_id=case_id)
    dispatch_at = max(
        int(row["created_at_ms"]) for row in rows
    ) + QUIET_WINDOW_MS
    target = "sensitive-target-must-not-appear"
    result = dispatch_notification_batch_once(
        repo,
        route=build_notification_batch_route(
            provider="feishu_app",
            channel="feishu_app",
            target=target,
        ),
        send_fn=lambda _payload: {
            "status": "confirmed",
            "delivery_confirmed": True,
            "message_id": "provider-message",
        },
        now_ms=dispatch_at,
    )
    assert result["status"] == "confirmed"

    status = _lifecycle_delivery_status(
        repo,
        account="lx",
        now_ms=dispatch_at + 1,
    )

    assert status["batch_status_counts"]["confirmed"] == 1
    assert status["delivery_batch_count"] == 1
    assert status["batched_member_count"] == 2
    assert status["active_batched_member_count"] == 0
    assert status["messages_avoided"] == {
        "scope": "full_delivery_batches_touching_account",
        "confirmed": 1,
        "accepted": 0,
        "total": 1,
    }
    assert status["oldest_unknown_batch"] is None
    assert target not in str(status)


def test_lifecycle_delivery_status_cache_skips_unchanged_history(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import src.application.trades.auto_intake as auto_intake

    repo, case_id, observed_at_ms = _case_with_option_anchor(
        tmp_path
    )
    lifecycle_case = repo.get_trade_lifecycle_case(case_id)
    assert lifecycle_case is not None
    lifecycle_case["status"] = "waiting_settlement_evidence"
    lifecycle_case["derived_summary"] = {
        "reason_state": "cause_pending",
        "settlement_deadline_ms": observed_at_ms + 500,
    }
    assert repo.upsert_trade_lifecycle_case(lifecycle_case)

    evidence_reads = 0
    dispatcher_reads = 0
    original_evidence_reader = repo.list_trade_lifecycle_evidence

    def counted_evidence_reader(*args, **kwargs):
        nonlocal evidence_reads
        evidence_reads += 1
        return original_evidence_reader(*args, **kwargs)

    def dispatcher_status() -> dict:
        nonlocal dispatcher_reads
        dispatcher_reads += 1
        return {"status": "running", "sample": dispatcher_reads}

    monkeypatch.setattr(
        repo,
        "list_trade_lifecycle_evidence",
        counted_evidence_reader,
    )
    wall_time_ms = observed_at_ms + 100
    monkeypatch.setattr(
        auto_intake.time,
        "time",
        lambda: wall_time_ms / 1000,
    )
    status_state: dict = {}
    cache: dict = {}

    for _ in range(10):
        _refresh_lifecycle_delivery_status(
            status_state,
            repo=repo,
            account="lx",
            dispatcher_status_fn=dispatcher_status,
            snapshot_cache=cache,
        )

    assert evidence_reads == 1
    assert dispatcher_reads == 10
    assert status_state["lifecycle_delivery"][
        "overdue_pending_count"
    ] == 0
    wall_time_ms = observed_at_ms + 1_000
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        dispatcher_status_fn=dispatcher_status,
        snapshot_cache=cache,
    )
    assert evidence_reads == 1
    assert status_state["lifecycle_delivery"][
        "overdue_pending_count"
    ] == 1
    assert status_state["lifecycle_delivery"]["dispatcher"][
        "sample"
    ] == 11

    assert repo.insert_trade_lifecycle_evidence_once(
        {
            "evidence_id": "delivery-status-cache-invalidation",
            "case_id": case_id,
            "source_type": "status_cache_test",
            "source_event_id": "delivery-status-cache-invalidation",
            "evidence_type": "status_cache_test",
            "account": "lx",
            "symbol": lifecycle_case["symbol"],
        }
    )
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        dispatcher_status_fn=dispatcher_status,
        snapshot_cache=cache,
    )
    assert evidence_reads == 2

    with repo._connect() as conn:  # noqa: SLF001 - trigger coverage
        trigger_names = {
            str(row["name"])
            for row in conn.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'trigger'
                  AND name LIKE 'trg_lifecycle_delivery_status_%'
                """
            ).fetchall()
        }
    assert len(trigger_names) == 18

    cache.clear()
    stable_revision = (
        repo.get_trade_lifecycle_delivery_status_revision()
    )
    racing_revisions = iter(
        (stable_revision, stable_revision + 1)
    )
    monkeypatch.setattr(
        repo,
        "get_trade_lifecycle_delivery_status_revision",
        lambda: next(racing_revisions),
    )
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        snapshot_cache=cache,
    )
    assert evidence_reads == 3
    assert cache == {}

    monkeypatch.setattr(
        repo,
        "get_trade_lifecycle_delivery_status_revision",
        lambda: stable_revision + 1,
    )
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        snapshot_cache=cache,
    )
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        snapshot_cache=cache,
    )
    assert evidence_reads == 4

    def broken_revision_reader() -> int:
        raise RuntimeError("revision unavailable")

    monkeypatch.setattr(
        repo,
        "get_trade_lifecycle_delivery_status_revision",
        broken_revision_reader,
    )
    _refresh_lifecycle_delivery_status(
        status_state,
        repo=repo,
        account="lx",
        snapshot_cache=cache,
    )
    assert cache == {}
    assert status_state["lifecycle_delivery"]["status"] == "unavailable"
    assert "revision unavailable" in status_state[
        "lifecycle_delivery"
    ]["error"]


@pytest.mark.parametrize("superseded_status", ["superseded", " Superseded "])
def test_expiry_discovery_ignores_superseded_targets_and_preserves_history(
    tmp_path: Path,
    superseded_status: str,
) -> None:
    repo, case_id, observed_at_ms = _case_with_option_anchor(tmp_path)
    current_case = repo.get_trade_lifecycle_case(case_id)
    assert current_case is not None
    historical_case = {
        **current_case,
        "case_id": "historical-case",
        "case_key": "historical-key",
        "status": superseded_status,
        "superseded_by_case_id": case_id,
    }
    assert repo.upsert_trade_lifecycle_case(historical_case)
    assert repo.insert_trade_lifecycle_evidence_once({
        **repo.list_trade_lifecycle_evidence(case_id=case_id)[0],
        "evidence_id": "historical-anchor",
        "case_id": "historical-case",
        "source_event_id": "historical-option-close",
    })
    persist_trade_event_object(
        repo, replace(_open_event(), event_id="open-2", lot_id="lot-2"),
    )
    before_evidence = repo.list_trade_lifecycle_evidence()
    before_events = repo.list_trade_events()
    with repo._connect() as conn:
        before = tuple(conn.iterdump())

    preview = discover_lifecycle_cases(
        repo, account="lx", observed_at_ms=observed_at_ms, apply_changes=False,
    )
    assert len(preview["would_create_case_ids"]) == 1
    assert preview["created_case_ids"] == []
    assert preview["skipped_targeted_lot_ids"] == ["lot-1"]
    with repo._connect() as conn:
        assert tuple(conn.iterdump()) == before

    applied = discover_lifecycle_cases(
        repo, account="lx", observed_at_ms=observed_at_ms,
    )
    assert applied["created_case_ids"] == preview["would_create_case_ids"]
    assert repo.get_trade_lifecycle_case(applied["created_case_ids"][0])[
        "target_contracts_by_lot"
    ] == {"lot-2": 1}
    assert len(repo.list_trade_lifecycle_cases()) == 3
    assert repo.get_trade_lifecycle_case("historical-case") == historical_case
    assert repo.get_trade_lifecycle_case(case_id) == current_case
    assert repo.list_trade_lifecycle_evidence() == before_evidence
    assert repo.list_trade_events() == before_events
    with repo._connect() as conn:
        after = tuple(conn.iterdump())

    repeated = discover_lifecycle_cases(
        repo, account="lx", observed_at_ms=observed_at_ms,
    )
    assert repeated["created_case_ids"] == []
    assert repeated["skipped_targeted_lot_ids"] == ["lot-1", "lot-2"]
    with repo._connect() as conn:
        assert tuple(conn.iterdump()) == after


@pytest.mark.parametrize("overlapping_status", ["waiting_settlement_evidence", "ledger_written"])
def test_expiry_discovery_rejects_non_superseded_overlap_without_writes(
    tmp_path: Path,
    overlapping_status: str,
) -> None:
    repo, case_id, observed_at_ms = _case_with_option_anchor(tmp_path)
    current_case = repo.get_trade_lifecycle_case(case_id)
    assert current_case is not None
    assert repo.upsert_trade_lifecycle_case({
        **current_case,
        "case_id": "overlapping-case",
        "case_key": "overlapping-key",
        "status": overlapping_status,
    })
    persist_trade_event_object(
        repo, replace(_open_event(), event_id="open-2", lot_id="lot-2"),
    )
    with repo._connect() as conn:
        before = tuple(conn.iterdump())
    for apply_changes in (False, True):
        with pytest.raises(ValueError, match="lifecycle_case_target_overlap:lot-1"):
            discover_lifecycle_cases(
                repo, account="lx", observed_at_ms=observed_at_ms,
                apply_changes=apply_changes,
            )
        with repo._connect() as conn:
            assert tuple(conn.iterdump()) == before


@pytest.mark.parametrize("raw", [None, True, 100.5, "100.00000000000000001"])
def test_expiry_discovery_rejects_invalid_actual_lot_multiplier_without_writes(tmp_path, raw):
    repo = SQLiteOptionPositionsRepository(tmp_path / "units.sqlite3")
    persist_trade_event_object(repo, _open_event())
    row = repo.list_position_lots()[0]
    fields = dict(row["fields"])
    fields["multiplier"] = raw
    with repo._connect() as conn:
        conn.execute("UPDATE position_lots SET fields_json=? WHERE lot_id=?", (json.dumps(fields), row["record_id"]))
        conn.commit()
        before = tuple(conn.iterdump())
    for apply in (False, True):
        with pytest.raises(ValueError, match="multiplier"):
            discover_lifecycle_cases(repo, account="lx", observed_at_ms=expiration_observation_start_ms(EXPIRATION_YMD, "US"),
                                     apply_changes=apply)
    with repo._connect() as conn:
        assert tuple(conn.iterdump()) == before


@pytest.mark.parametrize("raw", [None, True, "100.00000000000000001"])
def test_expiry_terminal_preview_and_apply_reject_invalid_multiplier(tmp_path, raw):
    from src.application.ledger.api import preview_lifecycle_expire_close, record_lifecycle_expire_close

    repo = SQLiteOptionPositionsRepository(tmp_path / "terminal-units.sqlite3")
    persist_trade_event_object(repo, _open_event())
    row = repo.list_position_lots()[0]
    fields = dict(row["fields"], multiplier=raw)
    with repo._connect() as conn:
        conn.execute("UPDATE position_lots SET fields_json=? WHERE lot_id=?", (json.dumps(fields), row["record_id"]))
        conn.commit()
        before = tuple(conn.iterdump())
    args = dict(broker="futu", account="lx", symbol="NVDA", option_type="put", position_side="short",
                strike=100, expiration_ymd=EXPIRATION_YMD, contracts_to_close=1,
                event_time_ms=expiration_observation_start_ms(EXPIRATION_YMD, "US"))
    with pytest.raises(ValueError, match="multiplier"):
        preview_lifecycle_expire_close(repo, **args)
    with pytest.raises(ValueError, match="multiplier"):
        record_lifecycle_expire_close(repo, **args, case_id=None, evidence_ids=[])
    with repo._connect() as conn:
        assert tuple(conn.iterdump()) == before


@pytest.mark.parametrize("field_owner", ["case", "lot"])
@pytest.mark.parametrize("raw", [None, True, "100.00000000000000001", 500])
def test_reconciliation_terminal_requires_valid_matching_original_units(tmp_path, field_owner, raw):
    from src.application.trades.lifecycle_reconciliation import _terminal_event

    repo, case_id, observed_at_ms = _case_with_option_anchor(tmp_path)
    case = dict(repo.get_trade_lifecycle_case(case_id))
    fields = dict(repo.get_position_lot_fields("lot-1"))
    (case if field_owner == "case" else fields)["multiplier"] = raw
    with pytest.raises(ValueError, match="multiplier"):
        _terminal_event({"lot-1": fields}, lifecycle_case=case,
                        evidence={"event_time_ms": observed_at_ms + 1},
                        allocation={"target_lot_id": "lot-1", "terminal_type": "expire_close",
                                    "contracts_allocated": 1, "canonical_terminal_event_id": "terminal-unit"})








