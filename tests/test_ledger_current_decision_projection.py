from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from copy import deepcopy
from pathlib import Path
from time import time_ns
from typing import Any

import pytest

from domain.domain.combo_identity import build_combo_identity
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.assigned_stock import (
    assigned_stock_position_lot_row,
    project_assigned_stock_lifecycle,
)
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.wheel import (
    lot_strategy_metadata_from_trade_events,
    merge_lot_strategy_metadata,
)
from src.application.ledger import (
    api as ledger_api,
    current_decision_combo,
    current_decision_projection as current_projection_module,
    manual_trades,
    writer,
    writer_lifecycle_evidence,
)
from src.application.ledger.current_decision_common import (
    _fact_hash,
    _lifecycle_case_current_generation_token,
)
from src.application.ledger.current_decision_quality import (
    derive_lifecycle_case_current_view,
)
from src.application.ledger.current_decision_projection import (
    CurrentDecisionProjectionError,
    advance_assigned_stock_fact_for_trade_events,
    apply_current_decision_projection_migration,
    build_current_combo_facts,
    build_current_decision_projection,
    build_current_decision_projection_migration_inventory,
    build_current_decision_projection_payload,
    build_lifecycle_case_decision_fact,
    build_lifecycle_quality_fact,
    capture_current_decision_projection_fence,
    capture_trade_event_decision_projection_fence,
    compact_assigned_stock_view,
    current_decision_projection_migration_status,
    current_decision_projection_row,
    derive_lifecycle_quality_view,
    empty_assigned_stock_fact,
    encode_current_decision_projection,
    encode_lifecycle_case_decision_fact,
    finalize_current_decision_projection,
    preview_current_decision_projection_oracle,
    read_current_decision_projection,
    read_lifecycle_case_decision_fact,
    update_assigned_stock_fact,
    validate_assigned_stock_fact,
    validate_current_decision_projection_payload,
    validate_lifecycle_case_decision_fact,
    verify_current_decision_projection_migration,
    write_lifecycle_case_decision_fact,
)
from src.application.ledger.assigned_stock_projection import (
    project_assigned_stock_lifecycle_from_rows,
)
from src.application.ledger.decision_snapshot import (
    CURRENT_DECISION_LIFECYCLE_FIELDS,
    CURRENT_DECISION_POSITION_FIELDS,
    decision_state_snapshot,
    decision_state_snapshot_fingerprint,
    decision_state_snapshot_from_rows,
    read_decision_state_rows_many,
)
from src.application.ledger.position_projection_runtime import (
    run_position_projection_forced_full,
    run_position_projection_in_transaction,
)
from src.application.ledger.interventions import persist_manual_order_identity_binding
from src.application.ledger.order_fee_migration import enrich_order_fees
from src.application.ledger.read_only_evidence import (
    open_trade_reconciliation_evidence_repo,
)
from src.application.ledger.notification_outbox import canonical_payload_hash
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.positions import workflows
from src.application.trades import lifecycle_timing


def _contract_key(**overrides: Any) -> ContractKey:
    base: dict[str, Any] = {
        "broker": "futu",
        "account": "lx",
        "underlying_symbol": "NVDA",
        "option_type": "put",
        "strike": 100,
        "expiration_ymd": "2026-06-19",
    }
    base.update(overrides)
    return ContractKey.from_values(**base)


def _call_event(**overrides: Any) -> TradeEvent:
    base: dict[str, Any] = {
        "event_id": "call-open",
        "event_type": "open",
        "event_time_ms": 3_000,
        "contract_key": _contract_key(option_type="call", strike=110),
        "contracts": 1,
        "price": 2,
        "currency": "USD",
        "source": "test",
        "multiplier": 100,
        "lot_id": "lot-call",
    }
    base.update(overrides)
    return TradeEvent(**base)


def _assignment_event(**overrides: Any) -> TradeEvent:
    base: dict[str, Any] = {
        "event_id": "terminal-a",
        "event_type": "assignment",
        "event_time_ms": 2_000,
        "contract_key": _contract_key(),
        "contracts": 1,
        "price": 0,
        "currency": "USD",
        "source": "test",
        "multiplier": 100,
        "target_lot_id": "lot-source",
    }
    base.update(overrides)
    return TradeEvent(**base)


def _call_lot(record_id: str = "lot-call", **field_overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "status": "open",
        "contracts_open": 1,
        "source_event_id": "call-open",
        "account": "lx",
        "broker": "futu",
        "symbol": "NVDA",
        "currency": "USD",
        "option_type": "call",
        "side": "short",
        "multiplier": 100,
    }
    fields.update(field_overrides)
    return {"record_id": record_id, "fields": fields}


def _event(
    event_id: str,
    *,
    account: str = "lx",
    symbol: str = "NVDA",
    event_time_ms: int = 1_000,
    lot_id: str | None = None,
) -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        event_type="open",
        event_time_ms=event_time_ms,
        contract_key=_contract_key(account=account, underlying_symbol=symbol),
        contracts=1,
        price=2,
        currency="USD",
        source="test",
        multiplier=100,
        lot_id=lot_id or f"lot-{account}",
        # §9.2 step 3: the short put side now travels as the trade side.
        raw_payload={"side": "sell"},
    )


def _assigned_fact(transition: dict[str, object]) -> dict[str, object]:
    return update_assigned_stock_fact(
        empty_assigned_stock_fact("lx"),
        transition=transition,
        current_position_lots=[_final_option_lot(transition)],
    )


def _reseal_view(fact: dict[str, object]) -> None:
    fact["current_view_hash"] = canonical_sha256(
        {key: value for key, value in fact.items() if key != "current_view_hash"}
    )


def _trusted(repo: SQLiteOptionPositionsRepository, now_ms: int) -> dict[str, object]:
    return read_current_decision_projection(repo, account="lx", now_ms=now_ms)


def _oracle(repo: SQLiteOptionPositionsRepository, now_ms: int) -> dict[str, object]:
    return preview_current_decision_projection_oracle(
        repo,
        account="lx",
        now_ms=now_ms,
        assigned_stock_report=_empty_assigned_report(),
    )


def _legacy_report(
    events: list[dict[str, object]],
    *,
    allocations: list[dict[str, object]],
    lots: list[dict[str, object]],
) -> dict[str, object]:
    return project_assigned_stock_lifecycle(
        events,
        assignment_option_rows=allocations,
        option_open_lots=lots,
        assigned_stock_events=[],
        quote_snapshots=[],
        account_norm="lx",
        broker_norm="富途",
        month=None,
        as_of_ms=5_000,
    )


def _repo(tmp_path: Path, *, accounts: tuple[str, ...] = ("lx",)) -> SQLiteOptionPositionsRepository:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    run_position_projection_forced_full(
        repo,
        [_event(f"open-{account}", account=account) for account in accounts],
        seed_checkpoint=True,
    )
    with repo._connect() as conn:  # noqa: SLF001 - pre-migration fixture seed
        conn.executemany(
            """
            INSERT INTO current_decision_input_generations (
              account, generation, case_generation, evidence_generation,
              allocation_generation, source_consumption_generation,
              timing_generation, combo_identity_generation,
              assigned_stock_generation, updated_at_ms
            ) VALUES (?, 0, 0, 0, 0, 0, 0, 0, 0, 1)
            """,
            [(account,) for account in accounts],
        )
    return repo


def _bootstrap(
    repo: SQLiteOptionPositionsRepository,
    account: str,
    *,
    updated_at_ms: int = 10_000,
) -> dict[str, object]:
    payload = build_current_decision_projection(
        repo,
        account=account,
        updated_at_ms=updated_at_ms,
        assigned_stock_after=empty_assigned_stock_fact(account),
        all_quality_case_facts=[],
    )
    repo.upsert_current_decision_projection(current_decision_projection_row(payload))
    return payload


def _discover_projected_case(
    repo: SQLiteOptionPositionsRepository,
) -> dict[str, object]:
    discovered = writer.discover_expired_lifecycle_cases_atomically(
        repo,
        account="lx",
        observed_at_ms=1_800_000_000_000,
        apply_changes=True,
    )
    assert discovered["decision_projection"]["statuses"] == {"lx": "published"}
    return repo.get_trade_lifecycle_case(discovered["created_case_ids"][0])


def test_current_decision_migration_is_manifest_bound_atomic_and_idempotent(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    lifecycle_case = _discover_projected_case(repo)
    case_id = str(lifecycle_case["case_id"])
    with repo._connect() as conn:  # noqa: SLF001 - frozen pre-migration fixture
        conn.execute("DELETE FROM current_decision_projections")
        conn.execute("DELETE FROM trade_lifecycle_case_targets")
        conn.execute(
            "UPDATE trade_lifecycle_cases SET decision_fact_json=NULL,"
            "decision_fact_sha256=NULL"
        )
        conn.execute("DELETE FROM current_decision_input_generations")

    def derived_state() -> tuple[int, ...]:
        with repo._connect() as conn:  # noqa: SLF001 - atomic rollback proof
            return tuple(
                int(conn.execute(query).fetchone()[0])
                for query in (
                    "SELECT count(*) FROM current_decision_projections",
                    "SELECT count(*) FROM current_decision_input_generations",
                    "SELECT count(*) FROM trade_lifecycle_case_targets",
                    "SELECT count(*) FROM trade_lifecycle_cases "
                    "WHERE decision_fact_json IS NOT NULL",
                )
            )

    now_ms = 1_900_000_000_000
    manifest = build_current_decision_projection_migration_inventory(
        repo.db_path,
        now_ms=now_ms,
    )
    assert manifest["read_only"] is True
    assert manifest["readiness"] == "ready", manifest["readiness_reasons"]
    assert verify_current_decision_projection_migration(
        repo.db_path,
        now_ms=now_ms,
    )["comparisons"] == [{"account": "lx", "status": "proposed"}]
    assert current_decision_projection_migration_status(
        repo.db_path,
        now_ms=now_ms,
    )["status"] == "absent"

    before_failure = derived_state()

    def fail_after_backfill(stage: str) -> None:
        if stage == "after_backfill":
            raise RuntimeError("injected migration failure")

    with pytest.raises(RuntimeError, match="injected migration failure"):
        apply_current_decision_projection_migration(
            repo.db_path,
            manifest,
            failure_hook=fail_after_backfill,
        )
    assert derived_state() == before_failure

    applied = apply_current_decision_projection_migration(repo.db_path, manifest)
    assert applied["write_applied"] is True
    assert _trusted(repo, now_ms)["status"] == "trusted"
    assert current_decision_projection_migration_status(
        repo.db_path,
        now_ms=now_ms + 1,
    )["status"] == "clean"
    with repo._connect() as conn:  # noqa: SLF001 - migration result proof
        assert conn.execute(
            "SELECT decision_fact_json FROM trade_lifecycle_cases WHERE case_id=?",
            (case_id,),
        ).fetchone()[0]
        assert conn.execute(
            "SELECT count(*) FROM trade_lifecycle_case_targets WHERE case_id=?",
            (case_id,),
        ).fetchone()[0] == 1
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    physical_before = current_projection_module._position_migration._file_sizes(  # noqa: SLF001
        repo.db_path
    )
    replay = apply_current_decision_projection_migration(repo.db_path, manifest)
    assert replay["write_applied"] is False
    assert current_projection_module._position_migration._file_sizes(  # noqa: SLF001
        repo.db_path
    ) == physical_before

    with repo._connect() as conn:  # noqa: SLF001 - stale manifest proof
        conn.execute(
            "UPDATE trade_lifecycle_cases SET updated_at_ms=updated_at_ms+1 "
            "WHERE case_id=?",
            (case_id,),
        )
    with pytest.raises(ValueError, match="stale"):
        apply_current_decision_projection_migration(repo.db_path, manifest)


def test_current_decision_migration_backfills_only_manifested_legacy_account(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    repo.upsert_assigned_stock_event(
        {
            "stock_event_id": "legacy-sale",
            "event_type": "sale",
            "target_stock_lot_id": "missing-stock-lot",
            "account": "lx",
            "shares": 1,
            "price": 100,
            "currency": "USD",
            "trade_time_ms": 2_000,
        }
    )
    with repo._connect() as conn:  # noqa: SLF001 - mixed-version fixture
        for trigger in (
            "trg_current_decision_assigned_stock_account_update_guard",
            "trg_current_decision_assigned_stock_account_delete_guard",
        ):
            conn.execute(f"DROP TRIGGER {trigger}")
        conn.execute(
            "UPDATE assigned_stock_events SET account=NULL "
            "WHERE stock_event_id='legacy-sale'"
        )
    SQLiteOptionPositionsRepository(repo.db_path)

    manifest = build_current_decision_projection_migration_inventory(
        repo.db_path,
        now_ms=1_900_000_000_000,
    )
    assert manifest["readiness"] == "ready", manifest["readiness_reasons"]
    assert manifest["assigned_stock_legacy_account_count"] == 1
    result = apply_current_decision_projection_migration(repo.db_path, manifest)

    assert result["counts"]["assigned_accounts_backfilled"] == 1
    with repo._connect() as conn:  # noqa: SLF001 - migration result proof
        assert conn.execute(
            "SELECT account FROM assigned_stock_events "
            "WHERE stock_event_id='legacy-sale'"
        ).fetchone()[0] == "lx"


def _bind_test_timing(
    repo: SQLiteOptionPositionsRepository,
    lifecycle_case: dict[str, object],
) -> dict[str, object]:
    return lifecycle_timing.bind_lifecycle_timing_policy(
        repo,
        lifecycle_case=lifecycle_case,
        contract_metadata={
            "settlement_style": "physical",
            "underlying_security_type": "equity",
            "contract_class": "standard_equity_option",
        },
        trading_days=[
            {"date": "2026-06-22", "type": "TRADING"},
            {"date": "2026-06-23", "type": "TRADING"},
        ],
        calendar_source="test_calendar",
        calendar_observed_at_ms=1_800_000_000_000,
        apply_changes=True,
    )


def _current_quantity_conflict_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, close_target: bool,
) -> tuple[SQLiteOptionPositionsRepository, dict[str, str], int]:
    repo = _repo(tmp_path, accounts=("lx", "sy"))
    case_ids = {}
    deadlines = set()
    for account in ("lx", "sy"):
        _bootstrap(repo, account)
        discovered = writer.discover_expired_lifecycle_cases_atomically(
            repo, account=account, observed_at_ms=1_800_000_000_000, apply_changes=True,
        )
        lifecycle_case = repo.get_trade_lifecycle_case(discovered["created_case_ids"][0])
        case_ids[account] = str(lifecycle_case["case_id"])
        deadlines.add(_bind_test_timing(repo, lifecycle_case)["policy"]["settlement_deadline_ms"])
    assert len(deadlines) == 1
    deadline_ms = deadlines.pop()
    cache_calls = []

    def invalidate_cache(actual_repo: Any, *, account: str | None) -> dict[str, Any]:
        cache_calls.append((actual_repo, account))
        return {"ok": True}

    monkeypatch.setattr(workflows, "invalidate_option_positions_context_cache_for_repo", invalidate_cache)
    if close_target:
        result = workflows.execute_manual_close(
            repo, lot_id="lot-lx", contracts_to_close=1, close_price=0.5,
            close_reason="manual_buy_to_close", dry_run=False, as_of_ms=deadline_ms - 2,
        )
        assert result["mode"] == "applied"
        assert result["result"]["created"] is True
        assert result["result"]["decision_projection"]["statuses"] == {"lx": "published", "sy": "published"}
        assert len(cache_calls) == 1
        assert cache_calls[0][0] is repo
    else:
        assert cache_calls == []
    return SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3"), case_ids, deadline_ms


@pytest.mark.parametrize("close_target", [False, True], ids=["waiting", "quantity-conflict"])
@pytest.mark.parametrize("offset_ms", [-1, 0, 1], ids=["before-deadline", "at-deadline", "after-deadline"])
def test_current_quantity_conflict_blocks_quality_before_settlement_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_target: bool, offset_ms: int,
) -> None:
    repo, case_ids, deadline_ms = _current_quantity_conflict_repo(
        tmp_path, monkeypatch, close_target=close_target,
    )
    snapshots = {account: repo.read_current_decision_storage_state(account) for account in case_ids}
    consumers = ["close_advice", "lifecycle_report", "option_performance"]
    for account, case_id in case_ids.items():
        current = ledger_api.read_current_decision_projection(
            repo, account=account, now_ms=deadline_ms + offset_ms,
        )
        assert current["status"] == "trusted"
        case_view = current["lifecycle_by_case"][case_id]
        conflicted = close_target and account == "lx"
        if conflicted:
            assert case_view["lifecycle_state"] == "conflict"
            assert case_view["reason_state"] == "conflict"
            assert "target_lot_quantity_drift" in case_view["lifecycle_reason_codes"]
            assert current["position_lots"][0]["fields"]["contracts_open"] == 0
        else:
            assert case_view["lifecycle_state"] != "conflict"
        quality = current["lifecycle_quality"]
        detail = quality["operational_cases"][0]
        assert detail["reason_state"] == case_view["reason_state"]
        blocked = consumers if conflicted or offset_ms > 0 else []
        expected_status = "untrusted" if blocked else "partial"
        assert detail["dataset_status"] == expected_status
        assert detail["blocked_consumers"] == blocked
        assert quality["operational_status_counts"] == {expected_status: 1}
        assert quality["blocked_consumer_counts"] == {consumer: 1 for consumer in blocked}
        aggregate = quality["aggregate_by_market"][0]
        assert aggregate["dataset_status_counts"] == {expected_status: 1}
        assert aggregate["blocked_consumer_counts"] == {consumer: 1 for consumer in blocked}
    assert {account: repo.read_current_decision_storage_state(account) for account in case_ids} == snapshots


def _case_fact(
    *,
    case_id: str = "case-a",
    account: str = "lx",
    legacy_generation_token: str = "1" * 64,
    reason_state: str = "not_started",
    status: str = "pending",
    legacy_evidence_gap: bool = False,
    decision_type: str | None = None,
    timing_policy_hash: str | None = "2" * 64,
) -> dict[str, object]:
    return build_lifecycle_case_decision_fact(
        lifecycle_case={
            "case_id": case_id,
            "account": account,
            "market": "US",
            "broker": "futu",
            "futu_account_id": "1001",
            "symbol": "NVDA",
            "option_type": "put",
            "position_side": "short",
            "strike": 100,
            "expiration_ymd": "2026-06-19",
            "contract_key": f"futu|{account}|NVDA|put|short|100|2026-06-19",
            "target_contracts_by_lot": {"lot-lx": 1},
            "status": status,
            "decision_type": decision_type,
            "legacy_evidence_gap": legacy_evidence_gap,
            "derived_summary": {"reason_state": reason_state},
        },
        case_resolution={
            "case_id": case_id,
            "status": "missing",
            "reason_codes": [],
            "requested_reservations_by_lot": {},
            "effective_reservations_by_lot": {},
            "anchor_facts": [],
        },
        generation_token={
            "case_id": case_id,
            "dependency_case_ids": [case_id],
            "target_lot_ids": ["lot-lx"],
            "generation_token": legacy_generation_token,
        },
        read_model={
            "lifecycle_case_id": case_id,
            "resolved_contracts_by_lot": {"lot-lx": 0},
            "remaining_contracts_by_lot": {"lot-lx": 1},
            "resolved_contracts_by_terminal_type": {},
            "observation_start_ms": 1_000,
            "pending_until_ms": 2_000,
            "timing_policy_hash": timing_policy_hash,
        },
        evidence_revision=0,
        evidence_count=0,
    )


def test_lifecycle_compact_generation_token_ignores_legacy_token_and_tracks_fact() -> None:
    fact = _case_fact()
    same_fact = _case_fact(legacy_generation_token="9" * 64)
    changed_fact = _case_fact(reason_state="needs_review")

    assert fact == same_fact
    assert fact["generation"]["generation_token"] != "1" * 64
    assert (
        fact["generation"]["generation_token"]
        != changed_fact["generation"]["generation_token"]
    )

    tampered = deepcopy(fact)
    tampered["generation"]["generation_token"] = "0" * 64
    with pytest.raises(
        CurrentDecisionProjectionError,
        match="compact generation token mismatch",
    ):
        validate_lifecycle_case_decision_fact(tampered)


def _empty_assigned_report() -> dict[str, object]:
    return {
        "_all_assigned_stock_lots": [],
        "covered_call_allocations": [],
        "assigned_stock_review_rows": [],
    }


def _buy_transition(
    *,
    terminal_type: str = "assignment",
    option_type: str = "put",
    position_side: str = "short",
    terminal_event_id: str = "terminal-a",
) -> dict[str, object]:
    return {
        "kind": "buy_settlement",
        "terminal_event_id": terminal_event_id,
        "terminal_type": terminal_type,
        "option_type": option_type,
        "position_side": position_side,
        "strike": "100",
        "target_option_lot_id": "lot-source",
        "expected_contracts_open_after": 0,
        "contracts": 1,
        "multiplier": 100,
        "account": "lx",
        "broker": "futu",
        "symbol": "NVDA",
        "currency": "USD",
        "stock_settlement": {
            "side": "buy",
            "shares": 100,
            "price": "100",
            "event_time_ms": 2_000,
            "fees": "1",
        },
        "strategy_fields": {
            "strategy": None,
            "leg_role": None,
            "strategy_group_id": None,
            "yield_enhancement_mode": None,
            "source_option_leg_role": None,
        },
    }


def _final_option_lot(transition: dict[str, object]) -> dict[str, object]:
    return {
        "record_id": transition["target_option_lot_id"],
        "fields": {
            "status": (
                "open"
                if int(transition["expected_contracts_open_after"]) > 0
                else "closed"
            ),
            "contracts_open": transition["expected_contracts_open_after"],
            "source_event_id": "option-open",
            "account": transition["account"],
            "broker": transition["broker"],
            "symbol": transition["symbol"],
            "currency": transition["currency"],
            "option_type": transition["option_type"],
            "side": transition["position_side"],
            "multiplier": transition["multiplier"],
        },
    }


def _legacy_settlement_facts(
    transition: dict[str, object],
) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
    event_id = str(transition["terminal_event_id"])
    target_lot_id = str(transition["target_option_lot_id"])
    stock = dict(transition["stock_settlement"])
    if transition.get("stock_lot_id"):
        stock["stock_lot_id"] = transition["stock_lot_id"]
    strategy_fields = dict(transition.get("strategy_fields") or {})
    event = {
        "event_id": event_id,
        "event_type": transition["terminal_type"],
        "trade_time_ms": stock["event_time_ms"],
        "broker": transition["broker"],
        "account": transition["account"],
        "symbol": transition["symbol"],
        "option_type": transition["option_type"],
        "side": "buy" if transition["position_side"] == "short" else "sell",
        "position_effect": "close",
        "contracts": transition["contracts"],
        "price": 0,
        "strike": transition["strike"],
        "expiration_ymd": "2026-06-19",
        "currency": transition["currency"],
        "multiplier": transition["multiplier"],
        "fees": 0,
        "target_lot_id": target_lot_id,
        "raw_payload": {
            "close_type": transition["terminal_type"],
            **{
                key: value
                for key, value in strategy_fields.items()
                if key in {"strategy", "strategy_group_id"}
            },
            "stock_settlement": {
                **stock,
                "fee_provenance": {"basis": "actual", "source": "test"},
            },
        },
    }
    allocation = {
        "event_id": event_id,
        "open_event_id": f"open-{target_lot_id}",
        "source_record_id": target_lot_id,
        "close_type": transition["terminal_type"],
        "contracts_closed": transition["contracts"],
        "realized_pnl_gross": 0,
        "realized_pnl_net": 0,
        "closed_at": stock["event_time_ms"],
    }
    lot = {
        "record_id": target_lot_id,
        "open_event_id": f"open-{target_lot_id}",
        "opened_at": 1_000,
        "account": transition["account"],
        "broker": transition["broker"],
        "symbol": transition["symbol"],
        "option_type": transition["option_type"],
        "position_side": transition["position_side"],
        "currency": transition["currency"],
        "contracts": transition["contracts"],
        "remaining": transition["expected_contracts_open_after"],
        "price": 1,
        "multiplier": transition["multiplier"],
        "strike": transition["strike"],
        "expiration_ymd": "2026-06-19",
        **{
            key: value
            for key, value in strategy_fields.items()
            if key not in {"leg_role", "source_option_leg_role"}
            and value not in (None, "", {})
        },
        "leg_role": strategy_fields.get("source_option_leg_role"),
    }
    return event, allocation, lot


def _sale_after(lot: dict[str, object], *, event_id: str, shares: int) -> dict[str, object]:
    after = deepcopy(lot)
    remaining = int(lot["shares_remaining"]) - shares
    after["shares_remaining"] = remaining
    after["remaining_cost_basis"] = str(
        round(float(lot["remaining_cost_basis"]) * remaining / int(lot["shares_remaining"]), 6)
    ).rstrip("0").rstrip(".")
    event_bytes = event_id.encode()
    after["sale_fact_count"] = int(lot["sale_fact_count"]) + 1
    after["sale_fact_chain_sha256"] = hashlib.sha256(
        bytes.fromhex(str(lot["sale_fact_chain_sha256"]))
        + len(event_bytes).to_bytes(4, "big")
        + event_bytes
    ).hexdigest()
    return after


def test_projection_codec_reader_oracle_and_corruption_are_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    fact = _case_fact()
    fact_json, fact_hash = encode_lifecycle_case_decision_fact(fact)
    assert fact_json.startswith("{") and fact_hash == fact["fact_sha256"]

    current_inputs = repo.read_current_decision_projection_inputs("lx")
    assigned = empty_assigned_stock_fact("lx")
    quality = build_lifecycle_quality_fact(
        account="lx",
        all_case_facts=[fact],
        operational_case_facts=[fact],
    )
    payload = build_current_decision_projection_payload(
        account="lx",
        current_inputs=current_inputs,
        case_facts=[fact],
        assigned_stock=assigned,
        lifecycle_quality=quality,
        updated_at_ms=10_000,
    )
    payload_json, payload_hash = encode_current_decision_projection(payload)
    row = current_decision_projection_row(payload)
    assert row["payload_json"] == payload_json
    assert row["payload_sha256"] == payload_hash
    assert validate_current_decision_projection_payload(payload) == payload

    empty_payload = _bootstrap(repo, "lx")
    trusted = _trusted(repo, 20_000)
    assert trusted["status"] == "trusted"
    assert trusted["payload"] == empty_payload
    read_only_repo = open_trade_reconciliation_evidence_repo(repo.db_path)
    statements: list[str] = []
    original_connect = read_only_repo._connect  # noqa: SLF001 - query-only trace

    def traced_connect():
        conn = original_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(read_only_repo, "_connect", traced_connect)
    read_only = read_current_decision_projection(
        read_only_repo,
        account="lx",
        now_ms=20_000,
    )
    assert read_only["status"] == "trusted"
    assert read_only["payload"] == empty_payload
    assert "strategy_group_identities" not in " ".join(statements).lower()
    assert _trusted(repo, 30_000)[
        "payload"
    ] == empty_payload
    assert _oracle(repo, 10_000) == empty_payload

    with repo._connect() as conn:  # noqa: SLF001 - corruption boundary
        conn.execute(
            "UPDATE current_decision_projections SET payload_json = '{}' WHERE account = 'lx'"
        )
    unavailable = _trusted(repo, 30_000)
    assert unavailable["status"] == "data_unavailable"
    assert unavailable["payload"] is None


def test_read_only_surfaces_serve_the_final_lot_identity_shape(
    tmp_path: Path,
) -> None:
    """Read-only evidence and current-decision runtime agree on final lot ids."""

    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    baseline = read_current_decision_projection(repo, account="lx", now_ms=20_000)
    assert baseline["status"] == "trusted"
    read_only = open_trade_reconciliation_evidence_repo(repo.db_path)
    inputs = read_only.read_current_decision_projection_inputs("lx")
    assert [row["lot_id"] for row in inputs["lots"]] == ["lot-lx"]
    assert [row["record_id"] for row in inputs["lots"]] == ["lot-lx"]

    degraded = read_current_decision_projection(read_only, account="lx", now_ms=20_000)
    assert degraded["status"] == "trusted"
    assert degraded["payload"] == baseline["payload"]

    # Same dual-key contract on the evidence surface's own lot reader.
    [lot] = read_only.list_position_lots()
    assert lot["record_id"] == "lot-lx"
    assert lot["lot_id"] == "lot-lx"
    assert lot["fields"] == inputs["lots"][0]["fields"]


def test_lifecycle_evidence_filters_before_json_decode_and_preserves_query_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "ledger.sqlite3"
    sqlite3.connect(db_path).close()
    repo = open_trade_reconciliation_evidence_repo(db_path)
    assert repo.list_trade_lifecycle_evidence(case_id="missing") == []

    def encoded(evidence_id: str, case_id: str, account: str, symbol: str) -> str:
        return json.dumps(
            {
                "evidence_id": evidence_id,
                "case_id": case_id,
                "account": account,
                "symbol": symbol,
            }
        )

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE trade_lifecycle_evidence (
              evidence_id TEXT PRIMARY KEY,
              case_id TEXT,
              account TEXT,
              symbol TEXT,
              raw_json TEXT NOT NULL,
              created_at_ms INTEGER NOT NULL
            )
            """
        )
        conn.executemany(
            """
            INSERT INTO trade_lifecycle_evidence (
              evidence_id, case_id, account, symbol, raw_json, created_at_ms
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    "evidence-b",
                    "case-a",
                    "lx",
                    "NVDA",
                    encoded("evidence-b", "case-a", "lx", "NVDA"),
                    2_000,
                ),
                (
                    "evidence-a",
                    "case-a",
                    "lx",
                    "NVDA",
                    encoded("evidence-a", "case-a", "lx", "NVDA"),
                    2_000,
                ),
                (
                    "evidence-other",
                    "case-b",
                    "sy",
                    "AAPL",
                    encoded("evidence-other", "case-b", "sy", "AAPL"),
                    1_000,
                ),
                ("evidence-corrupt-match", "case-a", "lx", "NVDA", "{", 3_000),
                ("evidence-corrupt-other", "case-b", "sy", "AAPL", "{", 3_000),
            ],
        )

    statements: list[str] = []
    original_connect = repo._connect  # noqa: SLF001 - query contract oracle

    def traced_connect():
        conn = original_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repo, "_connect", traced_connect)
    original_loads = json.loads
    decode_count = 0

    def counting_loads(value):
        nonlocal decode_count
        decode_count += 1
        return original_loads(value)

    monkeypatch.setattr(json, "loads", counting_loads)

    filtered = repo.list_trade_lifecycle_evidence(
        case_id=" case-a ",
        account="LX",
        symbol=" nvda ",
    )
    assert [item["evidence_id"] for item in filtered] == ["evidence-a", "evidence-b"]
    assert [item["_ledger_created_at_ms"] for item in filtered] == [2_000, 2_000]
    assert decode_count == 3
    filtered_sql = " ".join(
        next(item for item in statements if "FROM trade_lifecycle_evidence" in item).split()
    )
    assert "WHERE case_id = 'case-a' AND account = 'lx' AND symbol = 'NVDA'" in filtered_sql
    assert "ORDER BY created_at_ms ASC, evidence_id ASC" in filtered_sql

    statements.clear()
    decode_count = 0
    assert repo.list_trade_lifecycle_evidence(case_id="   ") == []
    assert decode_count == 0
    whitespace_sql = " ".join(
        next(item for item in statements if "FROM trade_lifecycle_evidence" in item).split()
    )
    assert "WHERE case_id = ''" in whitespace_sql

    statements.clear()
    decode_count = 0
    unfiltered = repo.list_trade_lifecycle_evidence()
    assert {item["evidence_id"] for item in unfiltered} == {
        "evidence-a",
        "evidence-b",
        "evidence-other",
    }
    assert decode_count == 5
    unfiltered_sql = " ".join(
        next(item for item in statements if "FROM trade_lifecycle_evidence" in item).split()
    )
    assert " WHERE " not in f" {unfiltered_sql} "
    assert "ORDER BY" not in unfiltered_sql

    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trade_lifecycle_evidence").fetchone()[0] == 5


def test_reader_is_one_transaction_account_isolated_and_now_is_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path, accounts=("lx", "sy"))
    fact = _case_fact()
    current_inputs = repo.read_current_decision_projection_inputs("lx")
    payload = build_current_decision_projection_payload(
        account="lx",
        current_inputs=current_inputs,
        case_facts=[fact],
        assigned_stock=empty_assigned_stock_fact("lx"),
        lifecycle_quality=build_lifecycle_quality_fact(
            account="lx",
            all_case_facts=[fact],
            operational_case_facts=[fact],
        ),
        updated_at_ms=10_000,
    )
    repo.upsert_current_decision_projection(current_decision_projection_row(payload))
    _bootstrap(repo, "sy")
    with repo._connect() as conn:  # noqa: SLF001 - account-isolation corruption
        conn.execute(
            "UPDATE current_decision_projections SET payload_json = '{}' WHERE account = 'sy'"
        )

    statements: list[str] = []
    connect_count = 0
    original_connect = repo._connect  # noqa: SLF001 - read-transaction proof

    def traced_connect():
        nonlocal connect_count
        connect_count += 1
        conn = original_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repo, "_connect", traced_connect)
    before = hashlib.sha256(repo.db_path.read_bytes()).hexdigest()
    pending = _trusted(repo, 1_500)
    elapsed = _trusted(repo, 2_500)
    after = hashlib.sha256(repo.db_path.read_bytes()).hexdigest()

    assert connect_count == 2
    assert sum(statement.strip().upper() == "BEGIN" for statement in statements) == 2
    assert not any(
        statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
        for statement in statements
    )
    assert not any(
        name in " ".join(statements).lower()
        for name in (
            "trade_events",
            "trade_lifecycle_evidence ",
            "trade_lifecycle_allocations",
            "trade_lifecycle_source_consumptions",
            "assigned_stock_events",
            "strategy_group_identities",
        )
    )
    assert pending["lifecycle_by_case"]["case-a"]["lifecycle_state"] == "settlement_pending"
    assert elapsed["lifecycle_by_case"]["case-a"]["lifecycle_state"] == "needs_review"
    assert pending["payload"] == elapsed["payload"] == payload
    assert before == after
    assert read_current_decision_projection(repo, account="sy", now_ms=2_500)[
        "status"
    ] == "data_unavailable"


def test_legacy_snapshot_attaches_bounded_current_consumer_shadow(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    rows = read_decision_state_rows_many(repo, accounts=("lx",))["lx"]
    current = _trusted(repo, 20_000)
    snapshot = decision_state_snapshot_from_rows(
        rows,
        account="lx",
        portfolio_scope_id="futu:lx",
        source_observed_at="2026-08-16T00:00:20+00:00",
        current_projection=current,
        current_decision_now_ms=20_000,
    )

    assert snapshot["snapshot_status"] == "trusted"
    assert snapshot["current_decision_read"] == current
    assert snapshot["current_decision_shadow"]["status"] == "matched"
    assert snapshot["current_decision_shadow"]["mismatch_count"] == 0
    assert {item["section"] for item in snapshot["current_decision_shadow"]["sections"]} == {
        "assigned_stock",
        "combo",
        "lifecycle",
        "position_lots",
    }
    assert "note" not in CURRENT_DECISION_POSITION_FIELDS
    assert "pairing_until_ms" not in CURRENT_DECISION_LIFECYCLE_FIELDS
    # §7.1: ``position_id`` is retired in favour of the derived ``position_key``.
    # Both halves are asserted so the allowlist cannot silently carry both keys,
    # or neither, without a test noticing.
    assert "position_key" in CURRENT_DECISION_POSITION_FIELDS
    assert "position_id" not in CURRENT_DECISION_POSITION_FIELDS

    tampered = deepcopy(current)
    tampered["position_lots"][0]["fields"]["contracts_open"] = 9
    mismatch = decision_state_snapshot_from_rows(
        rows,
        account="lx",
        portfolio_scope_id="futu:lx",
        source_observed_at="2026-08-16T00:00:20+00:00",
        current_projection=tampered,
        current_decision_now_ms=20_000,
    )
    assert mismatch["snapshot_status"] == "trusted"
    assert mismatch["actionable"] is True
    assert mismatch["current_decision_shadow"]["status"] == "mismatch"
    assert len(mismatch["current_decision_shadow"]["mismatch_samples"]) <= 10
    assert decision_state_snapshot_fingerprint(mismatch) == snapshot[
        "decision_state_fingerprint"
    ]


@pytest.mark.parametrize(
    ("field_path", "value"),
    [
        pytest.param(("premium_open",), "3", id="premium_open"),
        pytest.param(("premium_open",), "0", id="zero_premium"),
        pytest.param(("contracts_opened",), 2, id="contracts_opened"),
        pytest.param(("position_side",), "long", id="position_side"),
        pytest.param(("contract_key", "strike"), "101", id="strike"),
        pytest.param(("contract_key", "expiration_ymd"), "2026-06-26", id="expiration"),
        pytest.param(("contract_key", "underlying_symbol"), "AAPL", id="symbol"),
        pytest.param(("contract_key", "broker"), "other", id="broker"),
        pytest.param(("contract_key", "account"), "other", id="account"),
        pytest.param(("contract_key", "option_type"), "call", id="option_type"),
        pytest.param(("opened_at_ms",), 2_000, id="opened_at_ms"),
        pytest.param(("open_event_id",), "other-open", id="open_event_id"),
        pytest.param(("multiplier",), 101, id="multiplier"),
    ],
)
def test_current_shadow_compares_canonical_position_economics(
    tmp_path: Path, field_path: tuple[str, ...], value: object,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    rows = ledger_api.read_decision_state_rows_many(repo, accounts=("lx",))["lx"]
    current = ledger_api.read_current_decision_projection(repo, account="lx", now_ms=20_000)
    assert current["status"] == "trusted"
    changed = deepcopy(current)
    fields = changed["position_lots"][0]["fields"]
    target = fields
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = value
    frozen = deepcopy((rows, current, changed))

    def snapshot(current_projection):
        return ledger_api.decision_state_snapshot_from_rows(
            rows, account="lx", portfolio_scope_id="futu:lx",
            source_observed_at="2026-08-16T00:00:20+00:00",
            current_projection=current_projection, current_decision_now_ms=20_000,
        )

    baseline = snapshot(current)
    actual = snapshot(changed)
    assert baseline["current_decision_shadow"]["status"] == "matched"
    assert actual["snapshot_status"] == "trusted"
    assert actual["actionable"] is True
    assert actual["decision_state_fingerprint"] == baseline["decision_state_fingerprint"]
    assert actual["current_decision_shadow"]["status"] == "mismatch"
    positions = next(section for section in actual["current_decision_shadow"]["sections"]
                     if section["section"] == "position_lots")
    assert positions["mismatch_count"] == 1
    assert positions["legacy_sha256"] != positions["current_sha256"]
    assert positions["mismatch_samples"][0]["key"] == "lot-lx"
    assert (rows, current, changed) == frozen


def test_current_shadow_prefers_canonical_position_facts_over_flat_aliases(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    rows = ledger_api.read_decision_state_rows_many(repo, accounts=("lx",))["lx"]
    current = ledger_api.read_current_decision_projection(repo, account="lx", now_ms=20_000)
    assert current["status"] == "trusted"
    current["position_lots"][0]["fields"].update({
        "premium": "999", "contracts": 999, "side": "long", "strike": 999,
        "account": "other", "symbol": "AAPL", "note": "display only",
    })
    frozen = deepcopy((rows, current))
    snapshot = ledger_api.decision_state_snapshot_from_rows(
        rows, account="lx", portfolio_scope_id="futu:lx",
        source_observed_at="2026-08-16T00:00:20+00:00",
        current_projection=current, current_decision_now_ms=20_000,
    )
    assert snapshot["snapshot_status"] == "trusted"
    assert snapshot["actionable"] is True
    assert snapshot["current_decision_shadow"]["status"] == "matched"
    assert snapshot["current_decision_shadow"]["mismatch_count"] == 0
    assert (rows, current) == frozen


def test_current_shadow_read_failure_does_not_change_legacy_authority(
    monkeypatch,
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")

    def _fail(*_args, **_kwargs):
        raise RuntimeError("shadow unavailable")

    monkeypatch.setattr(
        current_projection_module,
        "read_current_decision_projection",
        _fail,
    )
    snapshot = decision_state_snapshot(
        repo,
        account="lx",
        portfolio_scope_id="futu:lx",
        source_observed_at="2026-08-16T00:00:20+00:00",
        current_decision_now_ms=20_000,
    )

    assert snapshot["snapshot_status"] == "trusted"
    assert snapshot["actionable"] is True
    assert snapshot["current_decision_shadow"] == {
        "schema_version": "current_decision_shadow.v1",
        "status": "not_available",
        "reason": "current_projection_read_failed:RuntimeError",
        "mismatch_count": 0,
        "mismatch_samples": [],
        "sections": [],
    }


def test_account_scoped_lots_read_final_payload_shape(tmp_path: Path) -> None:
    """Decision-state reads scope the final nested account without healing."""
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")

    rows = repo.read_decision_state_rows(account="lx")
    scoped = {row["record_id"] for row in rows["account_position_lots"]}
    stored = {row["record_id"] for row in rows["stored_position_lots"]}

    assert scoped == stored
    assert scoped == {"lot-lx"}


def test_legacy_snapshot_shadow_compares_lifecycle_quality_at_same_clock(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    lifecycle_case = _discover_projected_case(repo)
    _bind_test_timing(repo, lifecycle_case)
    now_ms = 1_800_000_000_000
    rows = read_decision_state_rows_many(repo, accounts=("lx",))["lx"]
    current = _trusted(repo, now_ms)

    snapshot = decision_state_snapshot_from_rows(
        rows,
        account="lx",
        portfolio_scope_id="futu:lx",
        source_observed_at="2027-01-15T08:00:00+00:00",
        current_projection=current,
        current_decision_now_ms=now_ms,
    )
    quality = next(
        item
        for item in snapshot["current_decision_shadow"]["sections"]
        if item["section"] == "quality:us"
    )
    assert quality["mismatch_samples"] == []
    assert quality["status"] == "matched"

    tampered = deepcopy(current)
    tampered["lifecycle_quality"]["operational_cases"][0][
        "evidence_count"
    ] += 1
    mismatch = decision_state_snapshot_from_rows(
        rows,
        account="lx",
        portfolio_scope_id="futu:lx",
        source_observed_at="2027-01-15T08:00:00+00:00",
        current_projection=tampered,
        current_decision_now_ms=now_ms,
    )
    assert mismatch["snapshot_status"] == "trusted"
    assert mismatch["current_decision_shadow"]["status"] == "mismatch"
    assert len(mismatch["current_decision_shadow"]["mismatch_samples"]) <= 10


def test_fact_and_payload_type_order_and_hash_corruption_fail_closed(tmp_path: Path) -> None:
    fact = _case_fact()
    fact_corruptions = []
    for path, value in (
        (("account",), "LX"),
        (("target_contracts_by_lot", "lot-lx"), -1),
        (("timing", "pending_until_ms"), "2000"),
        (("fact_sha256",), "0" * 64),
    ):
        candidate = deepcopy(fact)
        target = candidate
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        fact_corruptions.append(candidate)
    for candidate in fact_corruptions:
        with pytest.raises(CurrentDecisionProjectionError):
            validate_lifecycle_case_decision_fact(candidate)

    transition = _buy_transition()
    assigned = _assigned_fact(transition)
    negative_basis = deepcopy(assigned)
    negative_basis["lots"][0]["remaining_cost_basis"] = "-1"
    with pytest.raises(CurrentDecisionProjectionError):
        validate_assigned_stock_fact(negative_basis)

    payload = _bootstrap(_repo(tmp_path), "lx")
    payload_corruptions = []
    for path, value in (
        (("normalized_account",), "LX"),
        (("source_bindings", "generation"), "0"),
        (("decision_state_fingerprint",), "0" * 64),
    ):
        candidate = deepcopy(payload)
        target = candidate
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        payload_corruptions.append(candidate)
    for candidate in payload_corruptions:
        with pytest.raises(CurrentDecisionProjectionError):
            validate_current_decision_projection_payload(candidate)


def test_indexed_builder_matches_full_oracle_for_real_lifecycle_case(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    case = {
        "case_id": "case-real",
        "case_key": "case-real",
        "account": "lx",
        "market": "US",
        "broker": "futu",
        "futu_account_id": "1001",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "expiration_ymd": "2026-06-19",
        "contract_key": "futu|lx|NVDA|put|short|100|2026-06-19",
        "currency": "USD",
        "multiplier": 100,
        "contracts": 1,
        "status": "waiting_settlement_evidence",
        "decision_type": "needs_review",
        "target_lot_ids": ["lot-lx"],
        "target_contracts_by_lot": {"lot-lx": 1},
        "derived_summary": {"reason_state": "not_started"},
    }
    assert repo.upsert_trade_lifecycle_case(case)
    seed = _oracle(repo, 1_500)
    fact = seed["lifecycle"]["operational_cases"][0]
    with repo._connect() as conn:  # noqa: SLF001 - transaction-owner proof
        assert write_lifecycle_case_decision_fact(repo, fact=fact, conn=conn)
        assert not write_lifecycle_case_decision_fact(repo, fact=fact, conn=conn)
        assert read_lifecycle_case_decision_fact(
            repo,
            case_id="case-real",
            conn=conn,
        ) == fact

    oracle = _oracle(repo, 1_500)
    indexed = build_current_decision_projection(
        repo,
        account="lx",
        updated_at_ms=1_500,
        assigned_stock_after=empty_assigned_stock_fact("lx"),
        all_quality_case_facts=[fact],
    )
    assert indexed == oracle


def test_discovery_and_timing_bind_publish_one_compact_case_fact(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    lifecycle_case = _discover_projected_case(repo)
    assert lifecycle_case is not None
    case_id = str(lifecycle_case["case_id"])

    with repo._connect() as conn:  # noqa: SLF001 - compact fact read proof
        discovered_fact = read_lifecycle_case_decision_fact(
            repo,
            case_id=case_id,
            conn=conn,
        )
    assert discovered_fact is not None
    assert discovered_fact["resolution"]["status"] == "missing"
    review_until_ms = discovered_fact["timing"]["pending_until_ms"]
    assert isinstance(review_until_ms, int)
    assert discovered_fact["timing"]["settlement_deadline_ms"] is None
    assert discovered_fact["timing"]["timing_policy_hash"] is None
    for now_ms in (review_until_ms - 1, review_until_ms + 1):
        trusted = _trusted(repo, now_ms)
        assert trusted["status"] == "trusted"
        quality = trusted["lifecycle_quality"]["operational_cases"][0]
        assert quality["settlement_deadline_ms"] is None
        assert quality["dataset_status"] == "unavailable"
    assert "lifecycle_timing_policy_unavailable" in trusted["lifecycle_by_case"][case_id][
        "lifecycle_reason_codes"
    ]

    bound = _bind_test_timing(repo, lifecycle_case)
    assert bound["created"] is True
    assert bound["decision_projection"]["statuses"] == {"lx": "published"}
    with repo._connect() as conn:  # noqa: SLF001 - compact fact read proof
        timed_fact = read_lifecycle_case_decision_fact(
            repo,
            case_id=case_id,
            conn=conn,
        )
    assert timed_fact is not None
    assert timed_fact["timing"]["settlement_deadline_ms"] == bound["policy"][
        "settlement_deadline_ms"
    ]
    assert timed_fact["timing"]["timing_policy_hash"] == canonical_payload_hash(
        bound["policy"]
    )
    deadline_ms = bound["policy"]["settlement_deadline_ms"]
    assert _trusted(repo, deadline_ms - 1)["lifecycle_quality"]["operational_cases"][0][
        "dataset_status"
    ] == "partial"
    assert _trusted(repo, deadline_ms + 1)["lifecycle_quality"]["operational_cases"][0][
        "dataset_status"
    ] == "untrusted"
    trusted = _trusted(repo, 1_800_000_000_000)
    oracle = _oracle(repo, 1_800_000_000_000)
    assert trusted["payload"]["lifecycle"]["operational_cases"] == oracle[
        "lifecycle"
    ]["operational_cases"]

    before = repo.read_current_decision_storage_state("lx")
    repeated = _bind_test_timing(repo, lifecycle_case)
    assert repeated["existing"] is True
    assert repeated["decision_projection"] is None
    assert repo.read_current_decision_storage_state("lx") == before



def test_legacy_no_policy_quality_deadline_is_ignored_on_read() -> None:
    fact = _case_fact(timing_policy_hash=None)
    assert fact["timing"]["settlement_deadline_ms"] is None
    quality = build_lifecycle_quality_fact(
        account="lx", all_case_facts=[fact], operational_case_facts=[fact],
    )
    quality["operational_cases"][0]["settlement_deadline_ms"] = 2_000
    quality["detail_fingerprint"] = canonical_sha256(quality["operational_cases"])

    current = derive_lifecycle_quality_view(quality, now_ms=2_500)
    detail = current["operational_cases"][0]
    assert detail["settlement_deadline_ms"] is None
    assert detail["dataset_status"] == "unavailable"

    legacy_fact = deepcopy(fact)
    legacy_fact["timing"]["settlement_deadline_ms"] = 2_000
    legacy_fact["generation"]["generation_token"] = (
        _lifecycle_case_current_generation_token(legacy_fact)
    )
    legacy_fact["fact_sha256"] = _fact_hash(legacy_fact)
    validate_lifecycle_case_decision_fact(legacy_fact)
    review_at_ms = 1_000 + 72 * 60 * 60 * 1_000
    view = derive_lifecycle_case_current_view(
        legacy_fact,
        current_position_lots=[{"record_id": "lot-lx", "fields": {"contracts_open": 1}}],
        now_ms=review_at_ms,
    )
    assert view["pending_until_ms"] == review_at_ms
    assert view["lifecycle_reason_codes"] == ["lifecycle_timing_policy_unavailable"]


def test_zero_price_close_publishes_direct_anchor_once(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    identity = {
        "broker": "futu",
        "account": "lx",
        "futu_account_id": "1001",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "expiration_ymd": "2026-06-19",
        "market": "US",
        "currency": "USD",
        "multiplier": 100,
    }
    evidence = {
        "evidence_id": "zero-close-1",
        "source_type": "futu_broker_deal",
        "source_event_id": "futu:lx:1001:zero-close-1",
        "evidence_type": "option_zero_price_close",
        "contracts": 1,
        "price": 0,
        "event_time_ms": 1_800_000_000_000,
        "received_at_ms": 1_800_000_000_100,
    }

    accepted = writer.accept_option_close_evidence_atomically(
        repo,
        contract_identity=identity,
        evidence=evidence,
    )
    assert accepted["decision_projection"]["statuses"] == {"lx": "published"}
    with repo._connect() as conn:  # noqa: SLF001 - compact fact read proof
        fact = read_lifecycle_case_decision_fact(
            repo,
            case_id=str(accepted["case_id"]),
            conn=conn,
        )
    assert fact is not None
    assert fact["resolution"]["status"] == "direct"
    assert fact["resolution"]["effective_reservations_by_lot"] == {"lot-lx": 1}
    assert len(fact["resolution"]["anchor_facts"]) == 1
    trusted = _trusted(repo, 1_800_000_000_000)
    assert trusted["status"] == "trusted"
    oracle = _oracle(repo, 1_800_000_000_000)
    assert trusted["payload"]["lifecycle"] == oracle["lifecycle"]

    before = repo.read_current_decision_storage_state("lx")
    repeated = writer.accept_option_close_evidence_atomically(
        repo,
        contract_identity=identity,
        evidence=evidence,
    )
    assert repeated["status"] == "existing"
    assert "decision_projection" not in repeated
    assert repo.read_current_decision_storage_state("lx") == before


def test_timing_projection_failure_rolls_back_policy_fact_and_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    lifecycle_case = _discover_projected_case(repo)
    assert lifecycle_case is not None
    case_id = str(lifecycle_case["case_id"])
    with repo._connect() as conn:  # noqa: SLF001 - rollback fixture
        prior_fact = read_lifecycle_case_decision_fact(
            repo,
            case_id=case_id,
            conn=conn,
        )
    prior_storage = repo.read_current_decision_storage_state("lx")

    def fail_projection(*_args: object, **_kwargs: object) -> bool:
        raise RuntimeError("projection fail")

    monkeypatch.setattr(repo, "upsert_current_decision_projection", fail_projection)
    with pytest.raises(RuntimeError, match="projection fail"):
        _bind_test_timing(repo, lifecycle_case)

    assert repo.get_trade_lifecycle_timing_policy(case_id) is None
    with repo._connect() as conn:  # noqa: SLF001 - rollback readback
        assert read_lifecycle_case_decision_fact(
            repo,
            case_id=case_id,
            conn=conn,
        ) == prior_fact
    assert repo.read_current_decision_storage_state("lx") == prior_storage


@pytest.mark.parametrize(
    ("terminal_type", "option_type", "position_side"),
    [("assignment", "put", "short"), ("exercise", "call", "long")],
)
def test_buy_settlement_and_exact_duplicate_are_history_free(
    monkeypatch: pytest.MonkeyPatch,
    terminal_type: str,
    option_type: str,
    position_side: str,
) -> None:
    monkeypatch.setattr(
        "src.application.positions.assigned_stock_view.build_assigned_stock_view",
        lambda *_args, **_kwargs: pytest.fail("history projector was called"),
    )
    prior = empty_assigned_stock_fact("lx")
    transition = _buy_transition(
        terminal_type=terminal_type,
        option_type=option_type,
        position_side=position_side,
    )
    updated = update_assigned_stock_fact(
        prior,
        transition=transition,
        current_position_lots=[_final_option_lot(transition)],
    )
    assert updated["lots"][0]["stock_lot_id"] == "assigned-stock-terminal-a"
    assert updated["lots"][0]["remaining_cost_basis"] == "10001"
    assert update_assigned_stock_fact(
        updated,
        transition={
            "kind": "exact_duplicate",
            "current_view_hash": updated["current_view_hash"],
        },
        current_position_lots=[],
    ) == updated


@pytest.mark.parametrize(
    ("terminal_type", "option_type", "position_side", "stock_side"),
    [
        ("assignment", "put", "short", "buy"),
        ("exercise", "call", "long", "buy"),
        ("assignment", "call", "short", "sell"),
        ("exercise", "put", "long", "sell"),
    ],
)
def test_legacy_oracle_matches_all_incremental_settlement_transitions(
    terminal_type: str,
    option_type: str,
    position_side: str,
    stock_side: str,
) -> None:
    seed = _buy_transition(terminal_event_id="seed-buy")
    seed.update(
        {
            "broker": "富途",
            "contracts": 2,
            "stock_settlement": {
                "side": "buy",
                "shares": 200,
                "price": "100",
                "event_time_ms": 2_000,
                "fees": "1",
            },
        }
    )
    transition = _buy_transition(
        terminal_type=terminal_type,
        option_type=option_type,
        position_side=position_side,
        terminal_event_id=f"{terminal_type}-{option_type}",
    )
    transition["broker"] = "富途"
    for item in (seed, transition):
        item["strategy_fields"].update(
            {
                "strategy": "combo_yield",
                "leg_role": "assigned_stock",
                "strategy_group_id": "combo-yield:lx:mixed-version",
                "yield_enhancement_mode": "vol_convexity_enhancement",
                "source_option_leg_role": "funding_put",
            }
        )
    if stock_side == "sell":
        transition = {
            key: value
            for key, value in transition.items()
            if key != "strategy_fields"
        }
        transition.update(
            {
                "kind": "sell_settlement",
                "target_option_lot_id": f"lot-{terminal_type}-{option_type}",
                "stock_lot_id": "assigned-stock-seed-buy",
                "stock_settlement": {
                    "side": "sell",
                    "shares": 100,
                    "price": "110",
                    "event_time_ms": 4_000,
                    "fees": "0",
                },
            }
        )

    transitions = [transition] if stock_side == "buy" else [seed, transition]
    current_lots = [_final_option_lot(item) for item in transitions]
    incremental = empty_assigned_stock_fact("lx")
    for item in transitions:
        incremental = update_assigned_stock_fact(
            incremental,
            transition=item,
            current_position_lots=current_lots,
        )

    legacy_facts = [_legacy_settlement_facts(item) for item in transitions]
    report = _legacy_report(
        [event for event, _allocation, _lot in legacy_facts],
        allocations=[allocation for _event, allocation, _lot in legacy_facts],
        lots=[lot for _event, _allocation, lot in legacy_facts],
    )

    assert compact_assigned_stock_view(
        report,
        account="lx",
        current_position_lots=current_lots,
        as_of_ms=5_000,
    ) == incremental


def test_assigned_stock_lot_adapter_reads_retired_adjustment_mode_from_events() -> None:
    """``yield_enhancement_mode`` is RECONSTRUCTIBLE: the adapter is fed it.

    It left the lot payload in the convergence batch (``write-side-definition.md``
    §2, plan item 7) and its home is the adjust event; the event-layer
    strategy-metadata reader replays it and the projections fold it into the lot
    fields they hand the adapter.
    """
    key = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100,
        expiration_ymd="2026-06-19",
    )
    events = [
        TradeEvent(
            event_id="mixed-open",
                event_type="open",
                event_time_ms=1_000,
                contract_key=key,
                contracts=1,
                price=1,
                currency="USD",
                source="legacy",
                multiplier=100,
                lot_id="mixed-lot",
                raw_payload={
                    "strategy": "combo_yield",
                    "strategy_group_id": "combo-yield:lx:mixed-version",
                    # §9.2 step 3: the short put side now travels as the trade side.
                    "side": "sell",
                },
            ),
            TradeEvent(
                event_id="mixed-adjust",
                event_type="adjust",
                event_time_ms=2_000,
                contract_key=key,
                contracts=0,
                price=0,
                currency="USD",
                source="legacy",
                multiplier=100,
                target_lot_id="mixed-lot",
                raw_payload={
                    "patch": {"yield_enhancement_mode": "vol_convexity_enhancement"}
                },
            ),
    ]
    projected = writer.project_stored_trade_events_to_position_lots(events)
    current = projected.lots[0]
    assert "yield_enhancement_mode" not in current.fields
    metadata = lot_strategy_metadata_from_trade_events(
        [event.to_dict() for event in events]
    )
    row = assigned_stock_position_lot_row(
        projected.ledger_projection.lots[0],
        current_fields=merge_lot_strategy_metadata(current.fields, metadata.get("mixed-lot", {})),
        at_ms=3_000,
    )

    assert row["yield_enhancement_mode"] == "vol_convexity_enhancement"


def _pre_batch_import_event(*, snapshot_family: dict[str, Any], top_level: dict[str, Any]) -> TradeEvent:
    """An import event shaped the way ``bootstrap`` wrote them before this batch."""

    key = ContractKey.from_values(
        broker="futu",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=100.0,
        expiration_ymd="2026-06-19",
    )
    return TradeEvent(
        event_id="imported-open",
        event_type="open",
        event_time_ms=1_000,
        contract_key=key,
        contracts=1,
        price=1,
        currency="USD",
        source="bootstrap_snapshot",
        multiplier=100,
        lot_id="lot-imported",
        raw_payload={
            "source_type": "bootstrap_snapshot",
            "lot_record_id": "lot-imported",
            # The whole legacy row, seeded verbatim by the pre-batch importer.
            "fields": {"account": "lx", "broker": "futu", "symbol": "NVDA", **snapshot_family},
            "side": "sell",
            **top_level,
        },
    )


def test_a_pre_batch_import_event_serves_its_family_from_the_snapshot() -> None:
    """The family of an already-imported lot must not become unreachable.

    ``bootstrap._bootstrap_trade_event`` used to seed the whole legacy lot row
    under ``fields``, and the retired publisher assembly copied the family out
    of that copy into ``fields_json``. New imports no longer seed it, but the
    events already in a store still carry it — so a reader that only looks at
    the payload's top level strands every imported lot's family the moment
    ``fields_json`` stops carrying it. Only declared patch keys are read back.
    """

    event = _pre_batch_import_event(
        snapshot_family={
            "strategy": "wheel",
            "leg_role": "short_put",
            "strategy_group_id": "group-a",
            "strategy_snapshot": {"strategy": "wheel", "leg_role": "short_put"},
            "exp": "20260619",
        },
        top_level={},
    )

    metadata = lot_strategy_metadata_from_trade_events([event.to_dict()])

    assert metadata["lot-imported"] == {
        "strategy": "wheel",
        "leg_role": "short_put",
        "strategy_group_id": "group-a",
        "strategy_snapshot": {"strategy": "wheel", "leg_role": "short_put"},
    }


def test_the_payload_top_level_wins_over_the_import_snapshot() -> None:
    """The snapshot is a fallback, never an override.

    It is a historical copy of a row; the payload's own keys are what the event
    was actually written to say. Letting the copy win would resurrect a value
    the canonical shape has already replaced.
    """

    event = _pre_batch_import_event(
        snapshot_family={"strategy": "wheel", "leg_role": "short_put"},
        top_level={"strategy": "combo_yield", "leg_role": "funding_put"},
    )

    metadata = lot_strategy_metadata_from_trade_events([event.to_dict()])

    assert metadata["lot-imported"]["strategy"] == "combo_yield"
    assert metadata["lot-imported"]["leg_role"] == "funding_put"


def test_assigned_oracle_does_not_restore_mode_absent_from_bound_source_lot() -> None:
    transition = _buy_transition()
    transition["broker"] = "富途"
    transition["strategy_fields"].update(
        {
            "strategy": "combo_yield",
            "leg_role": "assigned_stock",
            "strategy_group_id": "combo-yield:lx:migrated",
            "source_option_leg_role": "funding_put",
        }
    )
    terminal, allocation, source_lot = _legacy_settlement_facts(transition)
    source_open = {
        "event_id": source_lot["open_event_id"],
        "event_type": "open",
        "trade_time_ms": 1_000,
        "broker": "富途",
        "account": "lx",
        "symbol": "NVDA",
        "option_type": "put",
        "side": "sell",
        "position_effect": "open",
        "contracts": 1,
        "price": 1,
        "strike": 100,
        "expiration_ymd": "2026-06-19",
        "currency": "USD",
        "multiplier": 100,
        "raw_payload": {
            "strategy": "combo_yield",
            "strategy_group_id": "combo-yield:lx:migrated",
            "yield_enhancement_mode": "vol_convexity_enhancement",
        },
    }
    report = _legacy_report([source_open, terminal], allocations=[allocation], lots=[source_lot])
    incremental = _assigned_fact(transition)

    assert "yield_enhancement_mode" not in report["assigned_stock_lots"][0]
    assert compact_assigned_stock_view(
        report,
        account="lx",
        current_position_lots=[_final_option_lot(transition)],
        as_of_ms=5_000,
    ) == incremental


def test_settlement_quantity_mismatch_fails_closed_on_both_authorities() -> None:
    transition = _buy_transition(
        terminal_type="exercise",
        option_type="call",
        position_side="long",
        terminal_event_id="bad-exercise",
    )
    transition["broker"] = "富途"
    transition["stock_settlement"] = {
        **dict(transition["stock_settlement"]),
        "shares": 50,
    }
    event, allocation, lot = _legacy_settlement_facts(transition)

    report = _legacy_report([event], allocations=[allocation], lots=[lot])

    assert report["assigned_stock_lots"] == []
    assert report["assigned_stock_review_rows"][0]["status"] == "incomplete_inventory_basis"
    allocation["source_record_id"] = "missing-option-lot"
    binding_event = deepcopy(event)
    binding_event["raw_payload"]["stock_settlement"]["shares"] = 100
    binding_report = _legacy_report([binding_event], allocations=[allocation], lots=[lot])
    assert binding_report["assigned_stock_lots"] == []
    assert binding_report["assigned_stock_review_rows"][0]["status"] == "incomplete_inventory_basis"
    with pytest.raises(CurrentDecisionProjectionError, match="quantity mismatch"):
        _assigned_fact(transition)


@pytest.mark.parametrize(
    "malformed",
    ("fractional_time", "terminal_type", "open_event", "duplicate_allocation"),
)
def test_legacy_settlement_rejects_malformed_time_or_allocation_binding(
    malformed: str,
) -> None:
    transition = _buy_transition(
        terminal_type="exercise",
        option_type="call",
        position_side="long",
        terminal_event_id="malformed-exercise",
    )
    transition["broker"] = "富途"
    event, allocation, lot = _legacy_settlement_facts(transition)
    allocations = [allocation]
    if malformed == "fractional_time":
        event["raw_payload"]["stock_settlement"]["event_time_ms"] = "4000.5"
    elif malformed == "terminal_type":
        allocation["close_type"] = "assignment"
    elif malformed == "open_event":
        allocation["open_event_id"] = "different-open-event"
    else:
        event["contracts"] = 2
        event["raw_payload"]["stock_settlement"]["shares"] = 200
        lot["contracts"] = 2
        allocation["contracts_closed"] = 1
        allocations.append(deepcopy(allocation))

    report = _legacy_report([event], allocations=allocations, lots=[lot])

    assert report["assigned_stock_lots"] == []
    assert report["assigned_stock_review_rows"]


def test_hkd_settlement_fee_and_embedded_time_match_legacy_oracle() -> None:
    transition = _buy_transition(terminal_event_id="hk-assignment")
    transition.update(
        {
            "broker": "富途",
            "symbol": "0700.HK",
            "currency": "HKD",
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": "100",
                "event_time_ms": 4_000,
                "fees": 0,
            },
        }
    )
    current_lot = _final_option_lot(transition)
    current_lot["fields"]["opened_at"] = 1_000
    event = _assignment_event(
        event_id="hk-assignment",
        contract_key=_contract_key(underlying_symbol="0700.HK"),
        currency="HKD",
        raw_payload={
            "close_type": "assignment",
            "side": "buy",
            "stock_settlement": dict(transition["stock_settlement"]),
        },
    )
    incremental = advance_assigned_stock_fact_for_trade_events(
        empty_assigned_stock_fact("lx"),
        event_mutations=((event, True),),
        current_position_lots=[current_lot],
    )
    legacy_event, allocation, legacy_lot = _legacy_settlement_facts(transition)
    legacy_event["trade_time_ms"] = 2_000
    legacy_event["raw_payload"]["stock_settlement"].pop("fee_provenance")
    report = _legacy_report([legacy_event], allocations=[allocation], lots=[legacy_lot])

    assert incremental["lots"][0]["assigned_at_ms"] == 4_000
    assert incremental["lots"][0]["remaining_cost_basis"] == "10000"
    assert compact_assigned_stock_view(
        report,
        account="lx",
        current_position_lots=[current_lot],
        as_of_ms=5_000,
    ) == incremental


def test_sale_sell_and_covered_call_transitions_are_bounded() -> None:
    transition = _buy_transition()
    assigned = _assigned_fact(transition)
    lot = dict(assigned["lots"][0])
    after = _sale_after(lot, event_id="sale-a", shares=40)
    sold = update_assigned_stock_fact(
        assigned,
        transition={
            "kind": "assigned_stock_sale",
            "stock_event_id": "sale-a",
            "stock_lot_id": lot["stock_lot_id"],
            "shares": 40,
            "trade_time_ms": 3_000,
            "lot_after": after,
        },
        current_position_lots=[],
    )
    assert sold["lots"][0]["shares_remaining"] == 60
    assert sold["applied_sale_fact_count"] == 1

    linked = update_assigned_stock_fact(
        sold,
        transition={
            "kind": "covered_call_linkage",
            "allocations": [
                {
                    "open_event_id": "call-open",
                    "stock_lot_id": lot["stock_lot_id"],
                    "account": "lx",
                    "broker": "futu",
                    "symbol": "NVDA",
                    "currency": "USD",
                    "shares": 60,
                    "start_at_ms": 3_100,
                    "end_at_ms": None,
                    "allocation_status": "explicit",
                    "linkage_basis": "stock_lot_id",
                }
            ],
        },
        current_position_lots=[
            _call_lot()
        ],
    )
    assert linked["covered_call_allocations"][0]["open_event_id"] == "call-open"

    for terminal_type, option_type, position_side in (
        ("assignment", "call", "short"),
        ("exercise", "put", "long"),
    ):
        sell = {
            key: value
            for key, value in _buy_transition().items()
            if key != "strategy_fields"
        }
        sell.update(
            {
                "kind": "sell_settlement",
                "terminal_event_id": f"terminal-{terminal_type}",
                "terminal_type": terminal_type,
                "option_type": option_type,
                "position_side": position_side,
                "target_option_lot_id": "lot-call",
                "multiplier": 60,
                "stock_lot_id": lot["stock_lot_id"],
                "stock_settlement": {
                    "side": "sell",
                    "shares": 60,
                    "price": "100",
                    "event_time_ms": 4_000,
                    "fees": "0",
                },
            }
        )
        closed = update_assigned_stock_fact(
            linked,
            transition=sell,
            current_position_lots=[_final_option_lot(sell)],
        )
        assert closed["lots"] == []
        assert closed["covered_call_allocations"] == []


def test_assigned_transition_validates_final_lot_numeric_and_linkage_identity() -> None:
    transition = _buy_transition()
    transition["expected_contracts_open_after"] = 1
    final_lot = {
        "record_id": "lot-source",
        "fields": {
            "status": "open",
            "contracts_open": 1,
            "source_event_id": "option-open",
            "account": "lx",
            "broker": "futu",
            "symbol": "NVDA",
            "currency": "USD",
            "option_type": "put",
            "side": "short",
            "multiplier": 100,
        },
    }
    update_assigned_stock_fact(
        empty_assigned_stock_fact("lx"),
        transition=transition,
        current_position_lots=[final_lot],
    )
    with pytest.raises(CurrentDecisionProjectionError, match="lot is missing"):
        update_assigned_stock_fact(
            empty_assigned_stock_fact("lx"),
            transition=_buy_transition(),
            current_position_lots=[],
        )

    bad_price = deepcopy(transition)
    bad_price["stock_settlement"]["price"] = "-1"
    bad_identity = deepcopy(final_lot)
    bad_identity["fields"]["symbol"] = "MSFT"
    for candidate, lots in (
        (bad_price, [final_lot]),
        (transition, [bad_identity]),
    ):
        with pytest.raises(CurrentDecisionProjectionError):
            update_assigned_stock_fact(
                empty_assigned_stock_fact("lx"),
                transition=candidate,
                current_position_lots=lots,
            )


def test_covered_call_linkage_enforces_aggregate_option_capacity() -> None:
    assigned = empty_assigned_stock_fact("lx")
    for suffix in ("a", "b"):
        transition = _buy_transition(terminal_event_id=f"terminal-{suffix}")
        transition["target_option_lot_id"] = f"lot-source-{suffix}"
        assigned = update_assigned_stock_fact(
            assigned,
            transition=transition,
            current_position_lots=[_final_option_lot(transition)],
        )
    call_lot = _call_lot()

    def allocations(shares: int) -> list[dict[str, object]]:
        return [
            {
                "open_event_id": "call-open",
                "stock_lot_id": lot["stock_lot_id"],
                "account": "lx",
                "broker": "futu",
                "symbol": "NVDA",
                "currency": "USD",
                "shares": shares,
                "start_at_ms": 3_100 + index,
                "end_at_ms": None,
                "allocation_status": "explicit",
                "linkage_basis": "stock_lot_id",
            }
            for index, lot in enumerate(assigned["lots"])
        ]

    exact = update_assigned_stock_fact(
        assigned,
        transition={"kind": "covered_call_linkage", "allocations": allocations(50)},
        current_position_lots=[call_lot],
    )
    assert sum(row["shares"] for row in exact["covered_call_allocations"]) == 100
    with pytest.raises(CurrentDecisionProjectionError, match="option quantity"):
        update_assigned_stock_fact(
            assigned,
            transition={
                "kind": "covered_call_linkage",
                "allocations": allocations(60),
            },
            current_position_lots=[call_lot],
        )


def test_covered_call_linkage_without_current_identity_fails_closed() -> None:
    transition = _buy_transition()
    assigned = _assigned_fact(transition)
    call_event = _call_event(event_id="call-open-no-stock-identity", lot_id="lot-call-no-stock-identity")
    call_lot = _call_lot(
        record_id="lot-call-no-stock-identity",
        source_event_id=call_event.event_id,
        opened_at=3_000,
    )

    with pytest.raises(CurrentDecisionProjectionError, match="identity is missing"):
        advance_assigned_stock_fact_for_trade_events(
            assigned,
            event_mutations=((call_event, True),),
            current_position_lots=[call_lot],
        )


def test_resolved_covered_call_identity_removes_stale_review() -> None:
    transition = _buy_transition()
    transition["strategy_fields"] = {
        **dict(transition["strategy_fields"]),
        "leg_role": "assigned_stock",
        "strategy_group_id": "group-a",
    }
    assigned = _assigned_fact(transition)
    assigned["review_facts"] = [
        {
            "status": "covered_call_unallocated",
            "event_id": "call-open",
            "stock_lot_id": None,
            "stock_event_id": None,
            "account": "lx",
            "broker": "futu",
            "symbol": "NVDA",
            "details_sha256": canonical_sha256({"required_shares": 100}),
        }
    ]
    _reseal_view(assigned)
    call = _call_event()
    call_lot = _call_lot(opened_at=3_000, strategy_group_id="group-a")

    repaired = advance_assigned_stock_fact_for_trade_events(
        assigned,
        event_mutations=((call, True),),
        current_position_lots=[call_lot],
    )

    assert len(repaired["covered_call_allocations"]) == 1
    assert repaired["review_facts"] == []


def test_converged_call_lot_reads_its_group_from_the_event_layer(
    tmp_path: Path,
) -> None:
    """A converged call lot still links: its group id comes back from the events.

    ``strategy_group_id`` left the lot payload (``write-side-definition.md`` §2
    RECONSTRUCTIBLE), so a call lot opened for an assigned-stock combo no longer
    names its group in ``fields``. The family's home is the event layer, and the
    finalizer hands the advance family-attached lots
    (``read_model.attach_event_strategy_metadata``); without that the option side
    reads empty, the linkage-basis guard raises "covered-call linkage basis
    mismatch" and the user-visible link disappears.
    """
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    writer.persist_trade_event_object(
        repo,
        _assignment_event(
            event_id="assignment-group-a",
            target_lot_id="lot-lx",
            raw_payload={
                "side": "buy",
                "strategy_group_id": "group-a",
                "stock_settlement": {
                    "side": "buy",
                    "shares": 100,
                    "price": 100,
                    "fees": 1,
                    "event_time_ms": 2_000,
                },
            },
        ),
    )
    writer.persist_trade_event_object(
        repo,
        _call_event(
            event_id="call-open",
            raw_payload={"side": "sell", "strategy_group_id": "group-a"},
        ),
    )

    assigned = _trusted(repo, 4_000)["payload"]["assigned_stock"]
    assert [row["stock_lot_id"] for row in assigned["lots"]] == [
        "assigned-stock-assignment-group-a"
    ]
    assert [
        row["linkage_basis"] for row in assigned["covered_call_allocations"]
    ] == ["strategy_group"]


def test_covered_call_group_change_revalidates_prior_allocation() -> None:
    transition = _buy_transition(terminal_event_id="assign-a")
    transition["target_option_lot_id"] = "put-lot-a"
    transition["strategy_fields"] = {
        **dict(transition["strategy_fields"]),
        "leg_role": "assigned_stock",
        "strategy_group_id": "group-a",
    }
    alternate = _buy_transition(terminal_event_id="assign-b")
    alternate["target_option_lot_id"] = "put-lot-b"
    alternate["strategy_fields"] = {
        **dict(alternate["strategy_fields"]),
        "leg_role": "assigned_stock",
        "strategy_group_id": "group-b",
    }
    final_lots = [_final_option_lot(item) for item in (transition, alternate)]
    assigned = update_assigned_stock_fact(
        empty_assigned_stock_fact("lx"),
        transition=transition,
        current_position_lots=final_lots,
    )
    assigned = update_assigned_stock_fact(
        assigned,
        transition=alternate,
        current_position_lots=final_lots,
    )
    call = _call_event()
    call_lot = _call_lot(opened_at=3_000, strategy_group_id="group-a")
    linked = advance_assigned_stock_fact_for_trade_events(
        assigned,
        event_mutations=((call, True),),
        current_position_lots=[call_lot],
    )
    assert linked["covered_call_allocations"][0]["linkage_basis"] == "strategy_group"
    linked["review_facts"] = [
        {
            "status": "covered_call_unallocated",
            "event_id": "call-open",
            "stock_lot_id": None,
            "stock_event_id": None,
            "account": "lx",
            "broker": "futu",
            "symbol": "NVDA",
            "details_sha256": canonical_sha256({"required_shares": 100}),
        }
    ]
    _reseal_view(linked)
    call_lot["fields"]["strategy_group_id"] = "group-b"

    with pytest.raises(CurrentDecisionProjectionError, match="identity mismatch"):
        advance_assigned_stock_fact_for_trade_events(
            linked,
            event_mutations=(),
            current_position_lots=[call_lot],
        )
    assert len(linked["covered_call_allocations"]) == 1
    assert [row["status"] for row in linked["review_facts"]] == [
        "covered_call_unallocated"
    ]


def test_covered_call_explicit_stock_lot_survives_restart_with_conflicting_group() -> None:
    transitions = []
    for suffix in ("a", "b"):
        transition = _buy_transition(terminal_event_id=f"assign-{suffix}")
        transition["target_option_lot_id"] = f"put-lot-{suffix}"
        transition["strategy_fields"] = {
            **dict(transition["strategy_fields"]),
            "leg_role": "assigned_stock",
            "strategy_group_id": f"group-{suffix}",
        }
        transitions.append(transition)
    final_lots = [_final_option_lot(transition) for transition in transitions]
    assigned = empty_assigned_stock_fact("lx")
    for transition in transitions:
        assigned = update_assigned_stock_fact(
            assigned,
            transition=transition,
            current_position_lots=final_lots,
        )

    call = _call_event(lot_id="call-lot", raw_payload={"stock_lot_id": "assigned-stock-assign-a"})
    call_lot = _call_lot(record_id="call-lot", opened_at=3_000, strategy_group_id="group-b")

    first = advance_assigned_stock_fact_for_trade_events(
        assigned,
        event_mutations=((call, True),),
        current_position_lots=[call_lot],
    )
    allocation = first["covered_call_allocations"][0]
    assert allocation["stock_lot_id"] == "assigned-stock-assign-a"
    assert allocation["linkage_basis"] == "stock_lot_id"

    assert advance_assigned_stock_fact_for_trade_events(
        first,
        event_mutations=(),
        current_position_lots=[call_lot],
    ) == first

    unprovenanced = deepcopy(first)
    unprovenanced["covered_call_allocations"][0].pop("linkage_basis")
    _reseal_view(unprovenanced)
    with pytest.raises(CurrentDecisionProjectionError, match="allocation shape"):
        advance_assigned_stock_fact_for_trade_events(
            unprovenanced,
            event_mutations=(),
            current_position_lots=[call_lot],
        )


def test_covered_call_candidate_resolution_is_linear_in_current_lots() -> None:
    class CountingAccount(str):
        comparisons = 0
        __hash__ = str.__hash__

        def __eq__(self, other: object) -> bool:
            type(self).comparisons += 1
            return super().__eq__(other)

    template_transition = _buy_transition()
    template_transition["strategy_fields"] = {
        **dict(template_transition["strategy_fields"]),
        "leg_role": "assigned_stock",
        "strategy_group_id": "group-000",
    }
    template = _assigned_fact(template_transition)["lots"][0]
    size = 40
    lots = [
        {
            **template,
            "stock_lot_id": f"assigned-stock-{index:03d}",
            "source_assignment_event_id": f"assignment-{index:03d}",
            "source_option_lot_id": f"put-lot-{index:03d}",
            "account": CountingAccount("lx"),
            "strategy_group_id": f"group-{index:03d}",
        }
        for index in range(size)
    ]
    assigned = empty_assigned_stock_fact("lx")
    assigned["lots"] = lots
    assigned["applied_sale_fact_chain_sha256"] = canonical_sha256(
        [
            {
                "stock_lot_id": row["stock_lot_id"],
                "sale_fact_count": 0,
                "sale_fact_chain_sha256": row["sale_fact_chain_sha256"],
            }
            for row in lots
        ]
    )
    _reseal_view(assigned)
    call_lots = [
        _call_lot(
            record_id=f"call-lot-{index:03d}",
            source_event_id=f"call-open-{index:03d}",
            opened_at=3_000,
            strategy_group_id=f"group-{index:03d}",
        )
        for index in range(size)
    ]

    updated = advance_assigned_stock_fact_for_trade_events(
        assigned,
        event_mutations=(),
        current_position_lots=call_lots,
    )

    assert len(updated["covered_call_allocations"]) == size
    assert CountingAccount.comparisons < size * 10


@pytest.mark.parametrize("adjustment", ["strike", "expiration", "same_strike", "premium"])
def test_current_combo_checks_active_contract_binding_after_public_manual_adjust(
    tmp_path: Path, adjustment: str,
) -> None:
    repo = _repo(tmp_path)
    group_id = "combo-yield:lx:contract-binding"
    keys = {
        kind: _contract_key(
            option_type=kind,
            strike=100 if kind == "put" else 110,
            expiration_ymd="2030-06-21",
        )
        for kind in ("put", "call")
    }
    writer.persist_trade_event_objects_atomically(
        repo,
        [
            TradeEvent(
                event_id=f"combo-{kind}-open",
                event_type="open",
                event_time_ms=2_000,
                contract_key=keys[kind],
                contracts=1,
                price=2,
                currency="USD",
                source="test",
                multiplier=100,
                lot_id=f"combo-{kind}-lot",
                raw_payload={
                    "side": "sell" if kind == "put" else "buy",
                    "strategy": "combo_yield",
                    "strategy_group_id": group_id,
                    "leg_role": role,
                },
            )
            for kind, role in (("put", "funding_put"), ("call", "participation_call"))
        ],
    )
    from domain.domain.combo_identity import build_combo_identity_intent, identity_from_intent

    first_leg = {
        "strategy_group_id": group_id,
        "strategy": "combo_yield",
        "broker": keys["put"].broker,
        "account": "lx",
        "symbol": "NVDA",
        "leg_role": "funding_put",
        "contracts": 1,
        "open_event_id": "combo-put-open",
        "record_id": "combo-put-lot",
        "contract_key": keys["put"].to_dict(),
        "currency": "USD",
        "multiplier": 100.0,
        "strike": 100.0,
        "expiration_ymd": "2030-06-21",
    }
    second_leg = {
        "strategy_group_id": group_id,
        "strategy": "combo_yield",
        "broker": keys["call"].broker,
        "account": "lx",
        "symbol": "NVDA",
        "leg_role": "participation_call",
        "contracts": 1,
        "open_event_id": "combo-call-open",
        "record_id": "combo-call-lot",
        "contract_key": keys["call"].to_dict(),
        "currency": "USD",
        "multiplier": 100.0,
        "strike": 110.0,
        "expiration_ymd": "2030-06-21",
    }
    intent = build_combo_identity_intent(first_leg=first_leg, second_leg=second_leg)
    identity = identity_from_intent(intent, first_leg=first_leg, second_leg=second_leg)
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.insert_strategy_group_identity(identity, conn=conn)
    _bootstrap(repo, "lx")
    before = read_current_decision_projection(repo, account="lx", now_ms=time_ns() // 1_000_000)
    assert before["status"] == "trusted"
    before_group = before["payload"]["combo"]["current_groups"][0]
    assert before_group["reason_codes"] == []
    assert before_group["status"] == "active_combo"
    identities = deepcopy(repo.read_current_decision_projection_inputs("lx")["identities"])
    adjustments = {
        "strike": {"strike": 120},
        "expiration": {"expiration_ymd": "2030-07-19"},
        "same_strike": {"strike": float(keys["call"].strike)},
        "premium": {"premium_per_share": 3},
    }
    result = ledger_api.record_manual_position_adjust(
        repo, lot_id="combo-call-lot", **adjustments[adjustment],
    )
    assert result.result.to_dict()["decision_projection"]["statuses"] == {"lx": "published"}

    reopened = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    after = read_current_decision_projection(
        reopened, account="lx", now_ms=time_ns() // 1_000_000,
    )
    assert after["status"] == "trusted"
    assert reopened.read_current_decision_projection_inputs("lx")["identities"] == identities
    group = after["payload"]["combo"]["current_groups"][0]
    if adjustment in {"strike", "expiration"}:
        assert group["status"] == "review_required"
        assert group["reason_codes"] == ["combo_current_member_binding_invalid"]
    else:
        assert group == before_group


@pytest.mark.parametrize("nested", [False, True], ids=["legacy-flat", "nested"])
@pytest.mark.parametrize("option_type", ["put", "call"])
@pytest.mark.parametrize("closed", [False, True], ids=["active-leg", "closed-leg"])
@pytest.mark.parametrize(
    "changed_field", [None, "broker", "option_type", "strike", "expiration_ymd", "asset_type"],
)
def test_combo_contract_binding_normalizes_legacy_keys_and_rejects_active_mismatch(
    nested: bool, option_type: str, closed: bool, changed_field: str | None,
) -> None:
    group_id = "combo-yield:lx:legacy-contract-binding"
    keys = {
        kind: _contract_key(option_type=kind, strike=100 if kind == "put" else 110).to_dict()
        for kind in ("put", "call")
    }
    identity = build_combo_identity({
        "group_id": group_id,
        "strategy": "combo_yield",
        "account": "lx",
        "symbol": "NVDA",
        "funding_put_record_id": "put-lot",
        "funding_put_open_event_id": "put-open",
        "funding_put_contract_key": {**keys["put"], "strike": 100.0, "position_side": "short"},
        "participation_call_record_id": "call-lot",
        "participation_call_open_event_id": "call-open",
        "participation_call_contract_key": {**keys["call"], "strike": 110.0, "position_side": "long"},
        "original_contracts": 1,
    })
    lots = []
    for kind, role in (("put", "funding_put"), ("call", "participation_call")):
        contracts_open = 0 if closed and kind == option_type else 1
        fields = {
            "status": "open" if contracts_open else "closed",
            "contracts_open": contracts_open,
            "source_event_id": f"{kind}-open",
            "strategy_group_id": group_id,
            "leg_role": role,
        }
        if nested:
            fields["contract_key"] = keys[kind]
        else:
            fields.update(keys[kind])
            fields["symbol"] = fields.pop("underlying_symbol")
        lots.append({"record_id": f"{kind}-lot", "fields": fields})
    before_group = build_current_combo_facts(
        account="lx", current_position_lots=lots, identities=[identity],
        assigned_stock=empty_assigned_stock_fact("lx"),
    )["current_groups"][0]
    assert before_group["reason_codes"] == []
    if changed_field:
        fields = next(row["fields"] for row in lots if row["record_id"] == f"{option_type}-lot")
        current_key = fields["contract_key"] if nested else fields
        current_key[changed_field] = {
            "broker": "盈透",
            "option_type": "call" if option_type == "put" else "put",
            "strike": "120",
            "expiration_ymd": "2026-07-17",
            "asset_type": "stock",
        }[changed_field]
    group = build_current_combo_facts(
        account="lx", current_position_lots=lots, identities=[identity],
        assigned_stock=empty_assigned_stock_fact("lx"),
    )["current_groups"][0]
    if changed_field and not closed:
        assert group["status"] == "review_required"
        assert group["reason_codes"] == ["combo_current_member_binding_invalid"]
    else:
        assert group == before_group


@pytest.mark.parametrize(
    ("original", "put_open", "call_open", "assigned", "expected"),
    [
        (1, 1, 1, False, "active_combo"),
        (2, 1, 2, False, "partially_decomposed"),
        (1, 0, 1, True, "assigned_stock_with_residual_call"),
        (1, 0, 0, True, "assigned_stock_only"),
    ],
)
def test_combo_facts_use_retained_terminal_lots(
    original: int,
    put_open: int,
    call_open: int,
    assigned: bool,
    expected: str,
) -> None:
    group_id = "combo-yield:lx:group-a"
    contract_keys = {
        "funding_put": _contract_key().to_dict(),
        "participation_call": _contract_key(option_type="call", strike=110).to_dict(),
    }
    identity = build_combo_identity(
        {
            "group_id": group_id,
            "strategy": "combo_yield",
            "account": "lx",
            "symbol": "NVDA",
            "funding_put_record_id": "put-lot",
            "funding_put_open_event_id": "put-open",
            "funding_put_contract_key": contract_keys["funding_put"],
            "participation_call_record_id": "call-lot",
            "participation_call_open_event_id": "call-open",
            "participation_call_contract_key": contract_keys["participation_call"],
            "original_contracts": original,
        }
    )
    assigned_fact = empty_assigned_stock_fact("lx")
    if assigned:
        transition = _buy_transition()
        transition["strategy_fields"] = {
            "strategy": "combo_yield",
            "leg_role": "funding_put",
            "strategy_group_id": group_id,
            "yield_enhancement_mode": "combo_yield",
            "source_option_leg_role": "funding_put",
        }
        assigned_fact = update_assigned_stock_fact(
            assigned_fact,
            transition=transition,
            current_position_lots=[_final_option_lot(transition)],
        )
    lots = [
        {
            "record_id": lot_id,
            "fields": {
                "status": "open" if contracts_open else "closed",
                "contracts_open": contracts_open,
                "source_event_id": open_event_id,
                "contract_key": contract_keys[role],
                "account": "lx",
                "symbol": "NVDA",
                "strategy_group_id": group_id,
                "leg_role": role,
            },
        }
        for lot_id, open_event_id, role, contracts_open in (
            ("put-lot", "put-open", "funding_put", put_open),
            ("call-lot", "call-open", "participation_call", call_open),
        )
    ]
    groups = build_current_combo_facts(
        account="lx",
        current_position_lots=lots,
        identities=[identity],
        assigned_stock=assigned_fact,
    )["current_groups"]
    assert groups[0]["status"] == expected
    assert [row["record_id"] for row in groups[0]["active_member_bindings"]] == sorted(
        lot_id
        for lot_id, contracts_open in (("put-lot", put_open), ("call-lot", call_open))
        if contracts_open
    )


def test_terminal_quality_counts_remain_in_derived_summary() -> None:
    operational = _case_fact()
    facts = [
        _case_fact(
            case_id="terminal-trusted",
            status="ledger_written",
            reason_state="resolved",
        ),
        _case_fact(
            case_id="terminal-legacy",
            status="ledger_written",
            reason_state="resolved",
            legacy_evidence_gap=True,
        ),
        _case_fact(
            case_id="terminal-external",
            status="ledger_written",
            reason_state="resolved",
            decision_type="external_adjustment",
        ),
    ]
    quality = build_lifecycle_quality_fact(
        account="lx",
        all_case_facts=[operational, *facts],
        operational_case_facts=[operational],
    )
    view = derive_lifecycle_quality_view(quality, now_ms=1_500)
    assert view["operational_status_counts"] == {
        "partial": 1,
        "trusted": 1,
        "unavailable": 1,
        "untrusted": 1,
    }
    assert view["blocked_consumer_counts"] == {
        "close_advice": 1,
        "lifecycle_report": 1,
        "option_performance": 2,
    }
    with pytest.raises(CurrentDecisionProjectionError, match="missing detail"):
        derive_lifecycle_quality_view(
            build_lifecycle_quality_fact(
                account="lx",
                all_case_facts=[operational],
                operational_case_facts=[],
            ),
            now_ms=1_500,
        )
    foreign = _case_fact(account="sy")
    with pytest.raises(CurrentDecisionProjectionError, match="account mismatch"):
        build_lifecycle_quality_fact(
            account="lx",
            all_case_facts=[foreign],
            operational_case_facts=[foreign],
        )


@pytest.mark.parametrize(
    "mutation",
    [
        {"kind": "unsupported"},
        {
            "kind": "exact_duplicate",
            "current_view_hash": "0" * 64,
        },
    ],
)
def test_unsupported_or_conflicting_assigned_transition_fails_closed(
    mutation: dict[str, object],
) -> None:
    with pytest.raises(CurrentDecisionProjectionError):
        update_assigned_stock_fact(
            empty_assigned_stock_fact("lx"),
            transition=mutation,
            current_position_lots=[],
        )


def test_fence_finalizer_skips_unchanged_and_rebuilds_global_fanout_once(
    tmp_path: Path,
) -> None:
    accounts = tuple(f"a{index}" for index in range(10))
    repo = _repo(tmp_path, accounts=accounts)
    for account in accounts:
        _bootstrap(repo, account)
    fence = capture_current_decision_projection_fence(repo, accounts=accounts)

    with repo._connect() as conn:  # noqa: SLF001 - transaction owner contract
        conn.execute("BEGIN IMMEDIATE")
        unchanged_statements: list[str] = []
        conn.set_trace_callback(unchanged_statements.append)
        unchanged = finalize_current_decision_projection(
            repo,
            fence=fence,
            updated_at_ms=11_000,
            conn=conn,
        )
        conn.set_trace_callback(None)
        assert not any("SELECT EVENT_JSON FROM TRADE_EVENTS" in " ".join(stmt.upper().split())
                       for stmt in unchanged_statements)
        assert unchanged["projection_dml_count"] == 0
        assert set(unchanged["statuses"].values()) == {"not_required"}
        conn.rollback()

    fence = capture_current_decision_projection_fence(repo, accounts=accounts)
    with repo._connect() as conn:  # noqa: SLF001 - transaction owner contract
        conn.execute("BEGIN IMMEDIATE")
        run_position_projection_in_transaction(
            repo,
            [
                _event(
                    "open-global",
                    account="a0",
                    symbol="MSFT",
                    event_time_ms=2_000,
                    lot_id="lot-global",
                )
            ],
            conn=conn,
            mode="forced_full",
        )
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        published = finalize_current_decision_projection(
            repo,
            fence=fence,
            updated_at_ms=12_000,
            conn=conn,
        )
        conn.set_trace_callback(None)
        conn.commit()
    assert published["published_accounts"] == list(accounts)
    assert published["projection_dml_count"] == len(accounts)
    projection_dml = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith("INSERT INTO CURRENT_DECISION_PROJECTIONS")
    ]
    assert len(projection_dml) == len(accounts)
    history_reads = [statement for statement in statements
                     if " ".join(statement.upper().split()).startswith(
                         "SELECT EVENT_JSON FROM TRADE_EVENTS ORDER BY")]
    assert len(history_reads) == 1
    assert all(
        read_current_decision_projection(repo, account=account, now_ms=13_000)[
            "status"
        ]
        == "trusted"
        for account in accounts
    )


def test_order_identity_binding_and_fee_enrichment_rebuild_every_clean_current_decision_account(
    tmp_path: Path,
) -> None:
    accounts = ("lx", "sy")
    repo = _repo(tmp_path, accounts=accounts)
    for account in accounts:
        _bootstrap(repo, account)
    before_lots = repo.list_position_lots()

    applied = persist_manual_order_identity_binding(
        repo,
        target_event_id="open-lx",
        overrides={"futu_account_id": "123", "order_id": "order-1"},
        repair_reason="OpenD manual evidence: deal-1",
    )

    assert applied["decision_projection"]["statuses"] == {
        "lx": "published",
        "sy": "published",
    }
    assert repo.list_position_lots() == before_lots
    assert all(
        read_current_decision_projection(repo, account=account, now_ms=20_000)[
            "status"
        ]
        == "trusted"
        for account in accounts
    )

    enriched = enrich_order_fees(
        repo,
        account="lx",
        actual_fees=(
            {
                "broker": "富途",
                "account": "lx",
                "futu_account_id": "123",
                "order_id": "order-1",
                "fee_amount": "1.23",
                "currency": "USD",
                "event_kind": "option_trade",
                "dealt_quantity": "1",
                "observed_at_ms": 14_000,
            },
        ),
        apply=True,
        applied_at_ms=15_000,
        target_identity=("富途", "lx", "123", "order-1"),
    )

    assert enriched["status_counts"] == {"committed": 1}
    assert enriched["outcomes"][0]["decision_projection"]["statuses"] == {
        "lx": "published",
        "sy": "published",
    }
    assert repo.list_position_lots() == before_lots
    assert all(
        read_current_decision_projection(repo, account=account, now_ms=20_000)[
            "status"
        ]
        == "trusted"
        for account in accounts
    )


@pytest.mark.parametrize("history_count", [100, 1_000])
def test_fence_finalizer_does_not_scan_unreferenced_combo_identity_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    history_count: int,
) -> None:
    repo = _repo(tmp_path)
    run_position_projection_forced_full(
        repo,
        [_event("identity-anchor", event_time_ms=2_000, lot_id="identity-anchor")],
    )
    with repo._connect() as conn:  # noqa: SLF001 - historical fixture seed
        for index in range(history_count):
            repo.insert_strategy_group_identity(
                build_combo_identity(
                    {
                        "group_id": f"history-{index:04d}",
                        "strategy": "combo_yield",
                        "account": "lx",
                        "symbol": "NVDA",
                        "funding_put_record_id": f"put-{index:04d}",
                        "funding_put_open_event_id": "open-lx",
                        "funding_put_contract_key": {"id": f"put-{index:04d}"},
                        "participation_call_record_id": f"call-{index:04d}",
                        "participation_call_open_event_id": "identity-anchor",
                        "participation_call_contract_key": {
                            "id": f"call-{index:04d}"
                        },
                        "original_contracts": 1,
                    }
                ),
                conn=conn,
            )
    _bootstrap(repo, "lx")
    fence = capture_current_decision_projection_fence(repo, accounts=("lx",))
    validations = 0
    original_validate = current_decision_combo.validate_combo_identity

    def counted_validate(identity: dict[str, object]):
        nonlocal validations
        validations += 1
        return original_validate(identity)

    monkeypatch.setattr(
        current_decision_combo,
        "validate_combo_identity",
        counted_validate,
    )
    statements: list[str] = []
    with repo._connect() as conn:  # noqa: SLF001 - transaction owner contract
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE current_decision_input_generations "
            "SET generation=generation+1,case_generation=case_generation+1 "
            "WHERE account='lx'"
        )
        conn.set_trace_callback(statements.append)
        result = finalize_current_decision_projection(
            repo,
            fence=fence,
            updated_at_ms=11_000,
            conn=conn,
        )
        conn.set_trace_callback(None)
        conn.rollback()

    assert result["statuses"] == {"lx": "published"}
    assert validations == 0
    assert not any(
        "FROM STRATEGY_GROUP_IDENTITIES" in statement.upper()
        for statement in statements
    )


def test_fence_capture_reads_metadata_without_payload_decode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    statements: list[str] = []
    original_connect = repo._connect  # noqa: SLF001 - SQL boundary proof

    def traced_connect():
        conn = original_connect()
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(repo, "_connect", traced_connect)
    monkeypatch.setattr(
        "src.application.ledger.current_decision_runtime._decode_projection_row_payload",
        lambda *_args, **_kwargs: pytest.fail("fence decoded payload"),
    )
    fence = capture_current_decision_projection_fence(repo, accounts=("lx",))
    projection_reads = [
        " ".join(statement.lower().split())
        for statement in statements
        if statement.lstrip().upper().startswith("SELECT")
        and "current_decision_projections" in statement.lower()
    ]
    assert fence.accounts[0].clean_at_start is True
    assert len(projection_reads) == 1
    assert "payload_json" not in projection_reads[0]
    assert not projection_reads[0].startswith("select *")


def test_finalizer_defers_absent_and_preexisting_dirty_but_publishes_local_change(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path, accounts=("absent", "dirty", "local"))
    _bootstrap(repo, "dirty")
    _bootstrap(repo, "local")
    with repo._connect() as conn:  # noqa: SLF001 - create a preexisting mismatch
        conn.execute(
            """
            UPDATE current_decision_input_generations
            SET generation = generation + 1,
                timing_generation = timing_generation + 1
            WHERE account = 'dirty'
            """
        )
    fence = capture_current_decision_projection_fence(
        repo,
        accounts=("absent", "dirty", "local"),
    )
    statements: list[str] = []
    with repo._connect() as conn:  # noqa: SLF001 - publication transaction proof
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE current_decision_input_generations
            SET generation = generation + 1,
                timing_generation = timing_generation + 1
            WHERE account = 'local'
            """
        )
        conn.set_trace_callback(statements.append)
        result = finalize_current_decision_projection(
            repo,
            fence=fence,
            updated_at_ms=12_000,
            conn=conn,
        )
        conn.set_trace_callback(None)
        conn.rollback()

    assert result["statuses"] == {
        "absent": "not_initialized",
        "dirty": "preexisting_dirty",
        "local": "published",
    }
    assert result["published_accounts"] == ["local"]
    assert result["projection_dml_count"] == 1
    assert sum(
        statement.lstrip().upper().startswith("INSERT INTO CURRENT_DECISION_PROJECTIONS")
        for statement in statements
    ) == 1


def test_incremental_owner_fact_surfaces_match_the_frozen_matrix() -> None:
    expectations = {
        writer.rebuild_position_lots_from_trade_events: (
            "run_position_projection_in_transaction",
            "defer_current_decision_projection",
        ),
        writer.persist_trade_event_object: (
            "run_position_projection_in_transaction",
            "_finish_trade_event_decision_projection",
        ),
        writer.persist_trade_event_objects_atomically: (
            "case_update",
            "allocation_rows",
            "run_position_projection_in_transaction",
            "_finish_trade_event_decision_projection",
            "_finish_lifecycle_decision_projection",
        ),
        manual_trades.persist_manual_adjust_event: (
            "get_position_lots_by_ids",
            "_build_manual_adjust_event",
            "_persist_manual_adjust_events_in_transaction",
            "with_sqlite_repo_transaction",
        ),
        manual_trades.persist_manual_adjust_events: (
            "current_by_lot_id",
            "_build_manual_adjust_event",
            "_persist_manual_adjust_events_in_transaction",
            "with_sqlite_repo_transaction",
        ),
        manual_trades._persist_manual_adjust_events_in_transaction: (
            "capture_trade_event_decision_projection_fence",
            "run_position_projection_in_transaction",
            "_finish_trade_event_decision_projection",
        ),
        writer.apply_lifecycle_allocation_atomically: (
            "get_trade_lifecycle_case",
            "derived_summary",
            "admission",
        ),
        writer.accept_option_close_evidence_atomically: (
            "get_trade_lifecycle_case",
            "existing_evidence",
            "contract_identity",
        ),
        writer_lifecycle_evidence._scan_expired_lifecycle_groups: (  # noqa: SLF001 - extracted scan owns these facts
            "position_lots",
            "existing_cases",
            "target_owner",
        ),
        writer.record_lifecycle_evidence_issue_atomically: (
            "get_trade_lifecycle_case",
            "derived_summary",
            "admission",
        ),
        writer.record_lifecycle_observation_attempt_atomically: (
            "get_trade_lifecycle_case",
            "evidence_created",
            "admission",
        ),
        writer.advance_lifecycle_case_state_atomically: (
            "get_trade_lifecycle_case",
            "derived_summary",
            "admission",
        ),
        lifecycle_timing.bind_lifecycle_timing_policy: (
            "record_lifecycle_timing_policy",
            "policy",
        ),
        writer.record_assigned_stock_event_atomically: (
            "read_lifecycle_account_rows",
            "project_assigned_stock_lifecycle_from_rows",
            "prepare_sale",
            "finalize_current_decision_projection",
        ),
        workflows._execute_assigned_stock_sale: (  # noqa: SLF001 - owner inventory
            "before_report",
            "_prepare_sale",
            "record_assigned_stock_event",
        ),
    }
    for owner, required_facts in expectations.items():
        source = inspect.getsource(owner)
        assert all(fact in source for fact in required_facts), owner.__name__

    batch_source = inspect.getsource(writer.persist_trade_event_objects_atomically)
    assert "list_trade_lifecycle_allocations" not in batch_source
    assert "_effective_void_target_ids" not in batch_source
    assigned_sale_source = inspect.getsource(workflows._execute_assigned_stock_sale)  # noqa: SLF001
    assert "list_position_lot_snapshots" not in assigned_sale_source
    assert "read_current_position_projection" not in assigned_sale_source


def test_lifecycle_allocation_delta_uses_only_prior_fact_and_created_rows() -> None:
    updated = writer._lifecycle_resolution_after_allocations(  # noqa: SLF001
        _case_fact(),
        allocations=[
            {
                "target_lot_id": "lot-lx",
                "contracts_allocated": 1,
                "terminal_type": "assignment",
            }
        ],
        created_flags=[True],
    )

    assert updated == {
        "resolved_contracts_by_lot": {"lot-lx": 1},
        "remaining_contracts_by_lot": {"lot-lx": 0},
        "resolved_contracts_by_terminal_type": {"assignment": 1},
        "requested_reservations_by_lot": {},
        "effective_reservations_by_lot": {},
    }


def test_trade_event_owner_publishes_global_fanout_and_duplicate_is_zero_write(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path, accounts=("lx", "sy"))
    for account in ("lx", "sy"):
        _bootstrap(repo, account)

    result = writer.persist_trade_event_object(
        repo,
        _event(
            "open-global-owner",
            account="lx",
            symbol="MSFT",
            event_time_ms=2_000,
            lot_id="lot-global-owner",
        ),
    )
    assert result.details["decision_projection"]["published_accounts"] == [
        "lx",
        "sy",
    ]
    before = {
        account: repo.read_current_decision_storage_state(account)
        for account in ("lx", "sy")
    }

    repeated = writer.persist_trade_event_object(
        repo,
        _event(
            "open-global-owner",
            account="lx",
            symbol="MSFT",
            event_time_ms=2_000,
            lot_id="lot-global-owner",
        ),
    )
    assert repeated.created is False
    assert repeated.details["decision_projection"]["projection_dml_count"] == 0
    assert {
        account: repo.read_current_decision_storage_state(account)
        for account in ("lx", "sy")
    } == before


def test_global_event_fence_includes_a_first_lifecycle_account(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "empty-ledger.sqlite3")
    with repo._connect() as conn:  # noqa: SLF001 - transaction fence proof
        fence = capture_trade_event_decision_projection_fence(
            repo,
            conn=conn,
            account="lx",
        )

    assert fence is not None
    assert [item.account for item in fence.accounts] == ["lx"]
    assert fence.accounts[0].projection_present is False


def test_assignment_event_owner_advances_compact_stock_without_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    _bootstrap(repo, "lx")
    monkeypatch.setattr(
        repo,
        "list_assigned_stock_events",
        lambda **_kwargs: pytest.fail("assigned-stock history was read"),
    )
    event = _assignment_event(
        event_id="assignment-owner",
        target_lot_id="lot-lx",
        raw_payload={
            "record_id": "lot-lx",
            "target_lot_id": "lot-lx",
            "side": "buy",
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": 100,
                "fees": 1,
                "event_time_ms": 2_000,
            },
        },
    )

    result = writer.persist_trade_event_object(repo, event)
    assigned = _trusted(repo, 3_000)["payload"]["assigned_stock"]
    assert result.details["decision_projection"]["statuses"] == {
        "lx": "published"
    }
    assert assigned["lots"][0]["stock_lot_id"] == (
        "assigned-stock-assignment-owner"
    )
    assert assigned["lots"][0]["remaining_cost_basis"] == "10001"


@pytest.mark.parametrize(
    ("stock_time_ms", "event_time_ms", "opened_at_ms", "message"),
    ((999, 999, 1_000, "backdated"), (0, 2_000, 1_000, "integer >= 1")),
)
def test_trade_event_adapter_rejects_invalid_settlement_time(
    stock_time_ms: int,
    event_time_ms: int,
    opened_at_ms: int,
    message: str,
) -> None:
    transition = _buy_transition()
    prior = empty_assigned_stock_fact("lx")
    event = _assignment_event(
        event_id="assignment-backdated",
        event_time_ms=event_time_ms,
        raw_payload={
            "side": "buy",
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": 100,
                "fees": 0,
                "event_time_ms": stock_time_ms,
            }
        },
    )
    final_lot = _final_option_lot(transition)
    final_lot["fields"]["opened_at"] = opened_at_ms
    with pytest.raises(CurrentDecisionProjectionError, match=message):
        advance_assigned_stock_fact_for_trade_events(
            prior,
            event_mutations=((event, True),),
            current_position_lots=[final_lot],
        )


def test_assigned_stock_sale_owner_publishes_partial_full_and_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    writer.persist_trade_event_object(
        repo,
        _event("option-open", lot_id="lot-source"),
    )
    transition = _buy_transition()
    writer.persist_trade_event_object(
        repo,
        _assignment_event(
            raw_payload={
                "side": "buy",
                "stock_settlement": {
                    "side": "buy",
                    "shares": 100,
                    "price": 100,
                    "fees": 1,
                    "event_time_ms": 2_000,
                    "fee_provenance": {"basis": "actual", "source": "test"},
                }
            },
        ),
    )
    with repo._connect() as conn:  # noqa: SLF001 - pre-migration fixture seed
        conn.execute(
            """
            INSERT INTO current_decision_input_generations (
              account, generation, case_generation, evidence_generation,
              allocation_generation, source_consumption_generation,
              timing_generation, combo_identity_generation,
              assigned_stock_generation, updated_at_ms
            ) VALUES ('lx', 0, 0, 0, 0, 0, 0, 0, 0, 1)
            """
        )
    assigned = compact_assigned_stock_view(
        project_assigned_stock_lifecycle_from_rows(
            repo.read_lifecycle_account_rows(account="lx"),
            account="lx",
            as_of_ms=2_000,
        ),
        account="lx",
        current_position_lots=repo.list_position_lots(),
        as_of_ms=2_000,
    )
    payload = build_current_decision_projection(
        repo,
        account="lx",
        updated_at_ms=10_000,
        assigned_stock_after=assigned,
        all_quality_case_facts=[],
    )
    repo.upsert_current_decision_projection(current_decision_projection_row(payload))
    lot = assigned["lots"][0]

    partial_after = update_assigned_stock_fact(
        assigned,
        transition={
            "kind": "assigned_stock_sale",
            "stock_event_id": "sale-owner-a",
            "stock_lot_id": lot["stock_lot_id"],
            "shares": 40,
            "trade_time_ms": 3_000,
            "lot_after": _sale_after(lot, event_id="sale-owner-a", shares=40),
        },
        current_position_lots=[],
    )
    sale_a = {
        "stock_event_id": "sale-owner-a",
        "event_type": "sale",
        "target_stock_lot_id": lot["stock_lot_id"],
        "account": "lx",
        "broker": "futu",
        "symbol": "NVDA",
        "side": "sell",
        "shares": 40,
        "price": 105,
        "fees": 0,
        "currency": "USD",
        "trade_time_ms": 3_000,
        "source": "test",
    }
    first = writer.record_assigned_stock_event_atomically(
        repo,
        sale_event=sale_a,
        assigned_stock_after=partial_after,
    )
    assert first["created"] is True
    assert first["decision_projection"]["statuses"] == {"lx": "published"}
    before_duplicate = repo.read_current_decision_storage_state("lx")
    assert writer.record_assigned_stock_event_atomically(
        repo,
        sale_event=sale_a,
        assigned_stock_after=partial_after,
    )["decision_projection"]["projection_dml_count"] == 0
    assert repo.read_current_decision_storage_state("lx") == before_duplicate

    rollback_after = update_assigned_stock_fact(
        partial_after,
        transition={
            "kind": "assigned_stock_sale",
            "stock_event_id": "sale-owner-rollback",
            "stock_lot_id": lot["stock_lot_id"],
            "shares": 10,
            "trade_time_ms": 3_500,
            "lot_after": _sale_after(
                partial_after["lots"][0],
                event_id="sale-owner-rollback",
                shares=10,
            ),
        },
        current_position_lots=[],
    )
    rollback_event = {
        **sale_a,
        "stock_event_id": "sale-owner-rollback",
        "shares": 10,
        "trade_time_ms": 3_500,
    }
    with monkeypatch.context() as patch:
        patch.setattr(
            repo,
            "upsert_current_decision_projection",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("projection failed")
            ),
        )
        with pytest.raises(RuntimeError, match="projection failed"):
            writer.record_assigned_stock_event_atomically(
                repo,
                sale_event=rollback_event,
                assigned_stock_after=rollback_after,
            )
    assert all(
        row["stock_event_id"] != "sale-owner-rollback"
        for row in repo.list_assigned_stock_events()
    )

    partial_lot = partial_after["lots"][0]
    full_after = update_assigned_stock_fact(
        partial_after,
        transition={
            "kind": "assigned_stock_sale",
            "stock_event_id": "sale-owner-b",
            "stock_lot_id": partial_lot["stock_lot_id"],
            "shares": 60,
            "trade_time_ms": 4_000,
            "lot_after": None,
        },
        current_position_lots=[],
    )
    sale_b = {
        **sale_a,
        "stock_event_id": "sale-owner-b",
        "shares": 60,
        "trade_time_ms": 4_000,
    }
    writer.record_assigned_stock_event_atomically(
        repo,
        sale_event=sale_b,
        assigned_stock_after=full_after,
    )
    assert _trusted(repo, 5_000)["payload"]["assigned_stock"]["lots"] == []


def test_finalizer_shared_history_preserves_account_time_and_prepublication_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import src.application.ledger.current_decision_runtime as runtime

    accounts = ("lx", "sy")
    repo = _repo(tmp_path, accounts=accounts)
    for account in accounts:
        _bootstrap(repo, account)
    fence = capture_current_decision_projection_fence(repo, accounts=accounts)
    observed = []
    real_metadata = runtime.lot_strategy_metadata_from_trade_events
    real_build = runtime.build_current_decision_projection

    def metadata(events):
        observed.append([(event["contract_key"]["account"], event["event_id"]) for event in events])
        return real_metadata(events)

    def fail_second(*args, **kwargs):
        if kwargs["account"] == "sy":
            raise ValueError("second account failed")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(runtime, "lot_strategy_metadata_from_trade_events", metadata)
    monkeypatch.setattr(runtime, "build_current_decision_projection", fail_second)
    with repo._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        run_position_projection_in_transaction(
            repo, [_event("future", account="lx", lot_id="future", event_time_ms=50000)],
            conn=conn, mode="forced_full",
        )
        statements = []
        conn.set_trace_callback(statements.append)
        with pytest.raises(ValueError, match="second account failed"):
            finalize_current_decision_projection(repo, fence=fence, updated_at_ms=12000, conn=conn)
        conn.set_trace_callback(None)
        assert observed == [[("lx", "open-lx")], [("sy", "open-sy")]]
        assert not any("INSERT INTO CURRENT_DECISION_PROJECTIONS" in sql.upper() for sql in statements)
        assert sum(" ".join(sql.upper().split()).startswith(
            "SELECT EVENT_JSON FROM TRADE_EVENTS ORDER BY") for sql in statements) == 1
        conn.rollback()


@pytest.mark.parametrize("drift", ["lot_count", "projection_fingerprint"])
def test_writer_repairs_unrelated_head_without_blessing_dirty_decision_authority(
    tmp_path: Path, drift: str,
) -> None:
    from src.application.ledger.api import record_manual_position_open
    from src.application.ledger.position_projection_publication import read_current_position_projection

    repo = _repo(tmp_path, accounts=("lx", "sy"))
    _bootstrap(repo, "lx")
    _bootstrap(repo, "sy")
    repo.set_position_projection_checkpoint_mode("enabled")
    sy_before = read_current_decision_projection(repo, account="sy", now_ms=5000)
    assert sy_before["status"] == "trusted"
    with repo._connect() as conn:
        conn.execute(f"UPDATE position_projection_heads SET {drift}=? WHERE account='sy'",
                     (999 if drift == "lot_count" else "0" * 64,))
        conn.commit()
    record_manual_position_open(
        repo, broker="futu", account="lx", symbol="NVDA", option_type="put", side="short",
        contracts=1, currency="USD", strike=100, multiplier=100, expiration_ymd="2026-06-19",
        premium_per_share=2, opened_at_ms=3000, request_id="next-lx",
    )
    assert len(repo.list_position_lots()) == 3
    assert read_current_position_projection(repo, account="sy")["status"] == "trusted"
    sy_after = read_current_decision_projection(repo, account="sy", now_ms=5000)
    if drift == "projection_fingerprint":
        assert sy_after["status"] == "data_unavailable"
        assert sy_after["reason"] == "decision projection is dirty"
    else:
        assert sy_after["status"] == "trusted"
        assert sy_after["payload"]["lifecycle"] == sy_before["payload"]["lifecycle"]
    assert read_current_decision_projection(repo, account="lx", now_ms=5000)["status"] == "trusted"
