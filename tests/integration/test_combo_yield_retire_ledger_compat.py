"""Cross-version SQLite ledger compatibility, 3-way Long Call settlement, pre-write combo rejection, and zero-leakage tests."""
from __future__ import annotations

import shutil
import sqlite3
import struct
from pathlib import Path
from typing import Any

import pytest

from domain.domain.combo_identity import build_combo_identity_intent, identity_from_intent
from domain.domain.combo_yield_lifecycle import build_option_group_inventory
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.trade_execution import execution_identity_from_input
from src.application.daily_decision_brief_renderer import render_fixed_report
from src.application.daily_decision_brief_service import _pending_attribution_for_brief
from src.application.ledger.api import (
    apply_trade_attribution,
    build_trade_attribution_view,
    list_combo_pair_inferences,
    read_trade_attribution_snapshot,
    record_lifecycle_expire_close,
    record_manual_exercise,
    record_manual_position_adjust,
    record_manual_position_close,
    record_manual_position_open,
    validate_combo_group_membership,
    write_trade_attribution_decision,
)
from src.application.ledger.combo_membership import resolve_combo_group_membership
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import persist_trade_event_objects_atomically


BASE_MS = 1_780_000_000_000


def _sqlite_schema_cookie(db_path: Path) -> int:
    header = db_path.read_bytes()[:100]
    assert len(header) >= 44 and header.startswith(b"SQLite format 3\x00")
    return int(struct.unpack(">I", header[40:44])[0])


def _pragma_schema_version(db_path: Path) -> int:
    with sqlite3.connect(db_path) as conn:
        return int(conn.execute("PRAGMA schema_version").fetchone()[0])


def _copy_sqlite_db(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(src) as source_conn, sqlite3.connect(dst) as dest_conn:
        source_conn.backup(dest_conn)


def _table_counts(db_path: Path) -> dict[str, int]:
    tables = (
        "trade_events",
        "wheel_events",
        "strategy_group_identities",
        "combo_pair_inferences",
    )
    with sqlite3.connect(db_path) as conn:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }


def _seed_v4_6_83_fixture_db(db_path: Path) -> dict[str, Any]:
    """Seed a v4.6.83-era DB with 11 historical combo groups, 2 open 9992.HK 2026-12-30 Long Calls, and 1 expired_unresolved inference."""
    repo = SQLiteOptionPositionsRepository(db_path, initialize=True)
    group_ids: list[str] = []
    open_long_call_lot_ids: list[str] = []

    for idx in range(11):
        group_id = f"combo_yield:hist_{idx:02d}"
        group_ids.append(group_id)
        is_open_9992 = idx >= 9  # Last 2 groups carry the 2 open 9992.HK 2026-12-30 Long Calls
        symbol = "9992.HK" if is_open_9992 else "NVDA"
        currency = "HKD" if is_open_9992 else "USD"
        multiplier = 200 if is_open_9992 else 100
        exp_put = "2026-09-29" if is_open_9992 else f"2026-06-{10 + idx:02d}"
        exp_call = "2026-12-30" if is_open_9992 else f"2026-06-{10 + idx:02d}"
        put_strike = 180.0 + idx if is_open_9992 else 100.0 + idx
        call_strike = 260.0 + (idx - 9) * 10.0 if is_open_9992 else 130.0 + idx
        t0 = BASE_MS + idx * 10_000

        put_key = ContractKey.from_values(
            broker="富途", account="lx", underlying_symbol=symbol,
            option_type="put", strike=put_strike, expiration_ymd=exp_put,
        )
        call_key = ContractKey.from_values(
            broker="富途", account="lx", underlying_symbol=symbol,
            option_type="call", strike=call_strike, expiration_ymd=exp_call,
        )
        put_event_id = f"hist-put-open-{idx:02d}"
        call_event_id = f"hist-call-open-{idx:02d}"
        put_lot_id = f"lot-put-{idx:02d}"
        call_lot_id = f"lot-call-{idx:02d}"

        put_open = TradeEvent(
            event_id=put_event_id,
            event_type="open",
            event_time_ms=t0,
            contract_key=put_key,
            contracts=1,
            price=6.5,
            currency=currency,
            multiplier=multiplier,
            source="futu",
            lot_id=put_lot_id,
            raw_payload={
                "side": "sell",
                "strategy_snapshot": {
                    "strategy": "combo_yield",
                    "leg_role": "funding_put",
                    "strategy_group_id": group_id,
                },
            },
        )
        call_open = TradeEvent(
            event_id=call_event_id,
            event_type="open",
            event_time_ms=t0 + 100,
            contract_key=call_key,
            contracts=1,
            price=2.2,
            currency=currency,
            multiplier=multiplier,
            source="futu",
            lot_id=call_lot_id,
            raw_payload={
                "side": "buy",
                "strategy_snapshot": {
                    "strategy": "combo_yield",
                    "leg_role": "participation_call",
                    "strategy_group_id": group_id,
                },
            },
        )
        events = [put_open, call_open]
        # Close funding put for all 11 groups; close participation call for the first 9 historical groups.
        events.append(
            TradeEvent(
                event_id=f"hist-put-close-{idx:02d}",
                event_type="close",
                event_time_ms=t0 + 500,
                contract_key=put_key,
                contracts=1,
                price=0.5,
                currency=currency,
                multiplier=multiplier,
                source="futu",
                target_lot_id=put_lot_id,
                raw_payload={"side": "buy"},
            )
        )
        if not is_open_9992:
            events.append(
                TradeEvent(
                    event_id=f"hist-call-close-{idx:02d}",
                    event_type="close",
                    event_time_ms=t0 + 600,
                    contract_key=call_key,
                    contracts=1,
                    price=4.1,
                    currency=currency,
                    multiplier=multiplier,
                    source="futu",
                    target_lot_id=call_lot_id,
                    raw_payload={"side": "sell"},
                )
            )
        else:
            open_long_call_lot_ids.append(call_lot_id)

        persist_trade_event_objects_atomically(repo, events)

        first_leg = {
            "strategy_group_id": group_id,
            "strategy": "combo_yield",
            "broker": "富途",
            "account": "lx",
            "symbol": symbol,
            "leg_role": "funding_put",
            "contracts": 1,
            "open_event_id": put_event_id,
            "record_id": put_lot_id,
            "contract_key": put_key.to_dict(),
            "currency": currency,
            "multiplier": float(multiplier),
            "strike": put_strike,
            "expiration_ymd": exp_put,
        }
        second_leg = {
            "strategy_group_id": group_id,
            "strategy": "combo_yield",
            "broker": "富途",
            "account": "lx",
            "symbol": symbol,
            "leg_role": "participation_call",
            "contracts": 1,
            "open_event_id": call_event_id,
            "record_id": call_lot_id,
            "contract_key": call_key.to_dict(),
            "currency": currency,
            "multiplier": float(multiplier),
            "strike": call_strike,
            "expiration_ymd": exp_call,
        }
        intent = build_combo_identity_intent(first_leg=first_leg, second_leg=second_leg)
        identity = identity_from_intent(intent, first_leg=first_leg, second_leg=second_leg)
        with repo._writer_connection(begin_immediate=True) as conn:
            repo.insert_strategy_group_identity(identity, conn=conn)

    # Insert one historical expired_unresolved row into combo_pair_inferences plus an unlinked ordinary fill.
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    ord_exec = {
        "external_id_namespace": "futu.deal",
        "external_execution_id": "ord-open-1",
        "broker_account_ref": ref,
    }
    ord_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-11-20",
    )
    persist_trade_event_objects_atomically(
        repo,
        [
            TradeEvent(
                event_id="ord-open-1",
                event_type="open",
                event_time_ms=BASE_MS + 500_000,
                contract_key=ord_key,
                contracts=1,
                price=3.0,
                currency="USD",
                multiplier=100,
                source="futu",
                lot_id="lot-ord-1",
                raw_payload={
                    "side": "sell",
                    "execution_input": ord_exec,
                    "execution_id": execution_identity_from_input(ord_exec),
                },
            )
        ],
    )
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.upsert_combo_pair_inference(
            {
                "schema_version": "combo_pair_inference.v1",
                "algorithm_version": "post_trade_combo.v1",
                "inference_id": "hist-expired-inf-1",
                "account": "lx",
                "symbol": "NVDA",
                "market": "US",
                "market_date": "2026-06-01",
                "runtime_environment": "runtime",
                "put_record_id": "lot-ord-1",
                "put_open_event_id": "ord-open-1",
                "call_record_id": open_long_call_lot_ids[0],
                "call_open_event_id": "hist-call-open-09",
                "contracts": 1,
                "status": "expired_unresolved",
                "evidence_grade": "exact_delivered_candidate",
                "input_snapshot_hash": "a" * 64,
                "strategy_group_id": "combo_yield:expired_hist",
                "put_lot_snapshot": {"lot_id": "lot-ord-1"},
                "call_lot_snapshot": {"lot_id": open_long_call_lot_ids[0]},
                "candidate_exposure_ids": ["exp-hist-1"],
                "proposal_expires_at_ms": BASE_MS + 1000,
                "created_at_ms": BASE_MS,
                "updated_at_ms": BASE_MS + 2000,
            },
            conn=conn,
        )

    return {
        "group_ids": group_ids,
        "open_long_call_lot_ids": open_long_call_lot_ids,
        "ordinary_execution_key": execution_identity_from_input(ord_exec),
    }


def test_cross_version_sqlite_schema_cookie_11_groups_3_settlements_and_retired_write_guards(tmp_path: Path) -> None:
    base_db = tmp_path / "base_v4_6_83.sqlite3"
    seeded = _seed_v4_6_83_fixture_db(base_db)

    # 1. Verify PRAGMA schema_version and sqlite_schema_cookie remain identical across reopen with initialize=True.
    schema_version_before = _pragma_schema_version(base_db)
    schema_cookie_before = _sqlite_schema_cookie(base_db)
    reopened = SQLiteOptionPositionsRepository(base_db, initialize=True)
    assert _pragma_schema_version(base_db) == schema_version_before
    assert _sqlite_schema_cookie(base_db) == schema_cookie_before

    # 2. Verify all 11 historical groups' identities, memberships, inventory, and read-only inference adapter.
    identities = reopened.list_strategy_group_identities(account="lx")
    assert len(identities) == 11
    assert {row["group_id"] for row in identities} == set(seeded["group_ids"])
    all_events = reopened.list_trade_events()
    all_lots = reopened.list_position_lots()
    for group_id in seeded["group_ids"]:
        membership = resolve_combo_group_membership(
            group_id=group_id,
            account="lx",
            trade_events=all_events,
            projected_position_lots=all_lots,
        )
        assert membership.fact["status"] == "exact"
        assert validate_combo_group_membership(membership.fact).status == "valid"

    from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events

    strategy_meta = lot_strategy_metadata_from_trade_events(all_events)
    lot_rows = []
    for row in all_lots:
        fields = dict(reopened.get_position_lot_fields(row["record_id"]) or {})
        ck = fields.get("contract_key") or {}
        meta = dict(strategy_meta.get(row["record_id"]) or {})
        lot_rows.append(
            {
                "record_id": row["record_id"],
                "account": ck.get("account"),
                "symbol": ck.get("underlying_symbol"),
                "option_type": ck.get("option_type"),
                "side": fields.get("position_side"),
                "contracts": fields.get("contracts_opened"),
                "contracts_open": fields.get("contracts_open"),
                "contracts_closed": fields.get("contracts_closed"),
                "expiration_ymd": ck.get("expiration_ymd"),
                **meta,
            }
        )
    inventory = build_option_group_inventory(lot_rows)
    assert len(inventory) == 11

    class _WrappedRepo:
        def __init__(self, primary_repo: Any) -> None:
            self.primary_repo = primary_repo

    inferences = list_combo_pair_inferences(repo=_WrappedRepo(reopened), account="lx")
    assert len(inferences) == 1 and inferences[0]["status"] == "expired_unresolved"

    # 3. Verify 3 independent settlement paths (close / expire / exercise) on the open 9992.HK 2026-12-30 Long Call.
    target_lot_id = seeded["open_long_call_lot_ids"][0]
    target_fields = reopened.get_position_lot_fields(target_lot_id)
    assert target_fields is not None
    assert target_fields["contracts_open"] == 1

    # 3a. Close copy
    close_db = tmp_path / "settle_close.sqlite3"
    _copy_sqlite_db(base_db, close_db)
    close_repo = SQLiteOptionPositionsRepository(close_db, initialize=True)
    close_res = record_manual_position_close(
        close_repo,
        lot_id=target_lot_id,
        fields=close_repo.get_position_lot_fields(target_lot_id),
        contracts_to_close=1,
        close_price=5.5,
        close_reason="manual_take_profit",
        as_of_ms=BASE_MS + 900_000,
    )
    assert close_res.result.event_id
    closed_fields = close_repo.get_position_lot_fields(target_lot_id)
    assert closed_fields["contracts_open"] == 0
    assert closed_fields["status"] == "close"

    # 3b. Expire copy
    expire_db = tmp_path / "settle_expire.sqlite3"
    _copy_sqlite_db(base_db, expire_db)
    expire_repo = SQLiteOptionPositionsRepository(expire_db, initialize=True)
    expire_res = record_lifecycle_expire_close(
        expire_repo,
        broker="富途",
        account="lx",
        symbol="9992.HK",
        option_type="call",
        position_side="long",
        strike=float(target_fields["contract_key"]["strike"]),
        expiration_ymd="2026-12-30",
        contracts_to_close=1,
        event_time_ms=BASE_MS + 950_000,
        case_id="case-expire-9992",
        evidence_ids=["ev-expire-1"],
    )
    assert expire_res["writes"]
    expired_fields = expire_repo.get_position_lot_fields(target_lot_id)
    assert expired_fields["contracts_open"] == 0

    # 3c. Exercise copy (verifies assigned stock lineage is created cleanly)
    exercise_db = tmp_path / "settle_exercise.sqlite3"
    _copy_sqlite_db(base_db, exercise_db)
    exercise_repo = SQLiteOptionPositionsRepository(exercise_db, initialize=True)
    multiplier = int(target_fields.get("multiplier") or 200)
    exercise_res = record_manual_exercise(
        exercise_repo,
        lot_id=target_lot_id,
        broker="富途",
        account="lx",
        symbol="9992.HK",
        option_type="call",
        position_side="long",
        strike=float(target_fields["contract_key"]["strike"]),
        expiration_ymd="2026-12-30",
        contracts_to_close=1,
        stock_side="buy",
        stock_qty=multiplier,
        stock_price=float(target_fields["contract_key"]["strike"]),
        as_of_ms=BASE_MS + 990_000,
    )
    assert exercise_res["operations"]
    assert exercise_res["stock_settlement"]["shares"] == multiplier
    exercised_fields = exercise_repo.get_position_lot_fields(target_lot_id)
    assert exercised_fields["contracts_open"] == 0
    exercise_events = [
        ev for ev in exercise_repo.list_trade_events()
        if ev.get("event_type") == "exercise" and ev.get("target_lot_id") == target_lot_id
    ]
    assert len(exercise_events) == 1
    assert exercise_events[0]["raw_payload"]["stock_settlement"]["shares"] == multiplier
    from src.application.positions.assigned_stock_view import build_assigned_stock_view

    stock_view = build_assigned_stock_view(
        exercise_repo, broker="富途", account="lx", as_of_ms=BASE_MS + 995_000
    )
    assert any(
        row.get("symbol") == "9992.HK" and row.get("shares_remaining") == multiplier
        for row in stock_view["assigned_stock_lots"]
    )

    # 4. Pre-write rejection of new combo plans via ledger/api.py::write_trade_attribution_decision -> ZERO rows added!
    reject_db = tmp_path / "reject_combo_write.sqlite3"
    _copy_sqlite_db(base_db, reject_db)
    reject_repo = SQLiteOptionPositionsRepository(reject_db, initialize=True)
    counts_before = _table_counts(reject_db)
    for bad_plan in (
        {"action": "combo", "fact": {}, "patch": {}},
        {"action": "ordinary", "inference": {"inference_id": "new-inf"}, "fact": {}, "patch": {}},
        {"action": "ordinary", "candidate_id": "combo:combo_yield:lx:new", "fact": {}, "patch": {}},
        {
            "action": "ordinary",
            "fact": {},
            "patch": {"strategy": "combo_yield", "strategy_group_id": "combo_yield:lx:new"},
        },
        {
            "action": "ordinary",
            "fact": {},
            "patch": {"strategy": "ye"},
        },
    ):
        with pytest.raises(ValueError, match="combo_yield attribution write has been retired"):
            with reject_repo._writer_connection(begin_immediate=True) as conn:
                write_trade_attribution_decision(
                    reject_repo,
                    conn=conn,
                    account="lx",
                    request_id="req-combo-blocked",
                    actor="test",
                    input_hash="h" * 64,
                    plans=[bad_plan],
                    conflicts=[],
                    branch_generations={},
                    now_ms=BASE_MS + 1_000_000,
                    manual=True,
                )
    assert _table_counts(reject_db) == counts_before

    # Also verify manual open & manual adjust reject strategy=combo_yield, aliases, and combo_yield: group IDs cleanly.
    for bad_snapshot in (
        {"strategy": "combo_yield"},
        {"strategy": "ye"},
        {"strategy": "combo-yield"},
        {"strategy_group_id": "combo_yield:lx:new-pair", "leg_role": "funding_put"},
    ):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            record_manual_position_open(
                reject_repo,
                broker="富途",
                account="lx",
                symbol="NVDA",
                option_type="put",
                side="short",
                contracts=1,
                currency="USD",
                strike=100.0,
                multiplier=100,
                expiration_ymd="2026-12-18",
                premium_per_share=2.5,
                strategy_snapshot=bad_snapshot,
            )
    for bad_adjust_kwargs in (
        {"strategy": "combo_yield"},
        {"strategy": "ye"},
        {"strategy": "combo-yield"},
        {"strategy_group_id": "combo_yield:lx:new-pair"},
        {"strategy_snapshot": {"strategy": "ye"}},
    ):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            record_manual_position_adjust(
                reject_repo,
                lot_id="lot-ord-1",
                fields=reject_repo.get_position_lot_fields("lot-ord-1"),
                **bad_adjust_kwargs,
            )
    assert _table_counts(reject_db) == counts_before

    # 5. Ordinary attribution preview -> commit -> readback works cleanly on the same DB.
    us_cfg = {
        "market": "us",
        "accounts": ["lx"],
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }
    snapshot = read_trade_attribution_snapshot(reject_repo, account="lx", market="us")
    view = build_trade_attribution_view(
        snapshot, config=us_cfg, account="lx", market="us", now_ms=BASE_MS + 1_100_000
    )
    ord_row = next(r for r in view["rows"] if r["execution_key"] == seeded["ordinary_execution_key"])
    assert ord_row["evidence_complete"] is True
    assert not any(c.get("strategy") == "combo_yield" for c in ord_row["candidates"])
    assert "combo_confirmation_required" not in ord_row["reason_codes"]
    assert "combo_proposal_expired" not in ord_row["reason_codes"]

    preview = apply_trade_attribution(
        reject_repo,
        account="lx",
        market="us",
        config=us_cfg,
        execution_key=ord_row["execution_key"],
        candidate_id="ordinary",
        expected_input_hash=ord_row["input_hash"],
        request_id="req-ord-1",
        actor="test:operator",
        manual=True,
        apply_changes=False,
    )
    assert preview["write_applied"] is False
    assert _table_counts(reject_db) == counts_before

    committed = apply_trade_attribution(
        reject_repo,
        account="lx",
        market="us",
        config=us_cfg,
        execution_key=ord_row["execution_key"],
        candidate_id="ordinary",
        expected_input_hash=ord_row["input_hash"],
        request_id="req-ord-1",
        actor="test:operator",
        manual=True,
        apply_changes=True,
    )
    assert committed["write_applied"] is True
    assert committed["status"] == "ordinary"

    # 6. Historical expired_unresolved inference row must NOT leak into current Daily Brief.
    brief_root = tmp_path / "brief_root"
    brief_db = brief_root / "output_shared" / "state" / "option_positions.sqlite3"
    _copy_sqlite_db(base_db, brief_db)
    SQLiteOptionPositionsRepository(brief_db, initialize=True)
    pending, err = _pending_attribution_for_brief(
        base=brief_root,
        config=us_cfg,
        account="lx",
        market="US",
        now_ms=BASE_MS + 1_100_000,
    )
    assert err is None
    for row in pending:
        assert "combo_proposal_expired" not in (row.get("reason_codes") or [])
        assert "combo_confirmation_required" not in (row.get("reason_codes") or [])
    brief_payload = {
        "account": "lx",
        "market": "US",
        "actionability": "actionable",
        "candidates": {"sell_put": [], "covered_call": []},
        "positions": [],
        "attribution_pending": pending,
        "funds": {},
        "data_gaps": [],
    }
    rendered = render_fixed_report(brief_payload)
    assert "组合提案已过期" not in rendered
    assert "重新核验确认" not in rendered
