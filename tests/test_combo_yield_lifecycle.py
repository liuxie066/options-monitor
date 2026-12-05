from pathlib import Path

import pytest

import src.application.ledger.repository as ledger_repository

from domain.domain.combo_yield_lifecycle import build_full_group_lifecycle, build_option_group_inventory


def _lot(lot_id: str, *, option_type: str, side: str, opened: int = 1, open_count: int = 1, expiration: str = "2026-09-18", group_id: str | None, structure: str | None = "same_expiry", structure_mode: str | None = None) -> dict:
    snapshot: dict = {}
    if structure is not None:
        snapshot["expiry_structure"] = structure
    if structure_mode is not None:
        snapshot["structure_mode"] = structure_mode
    return {
        "record_id": lot_id,
        "account": "lx",
        "symbol": "PDD",
        "option_type": option_type,
        "side": side,
        "contracts": opened,
        "contracts_open": open_count,
        "contracts_closed": opened - open_count,
        "expiration_ymd": expiration,
        "strategy": "combo_yield",
        "leg_role": "sell_put" if option_type == "put" else "enhancement_call",
        "strategy_group_id": group_id,
        "strategy_snapshot": snapshot,
    }


def _stock_lot(stock_lot_id: str, *, group_id: str, shares_remaining: int = 100, shares_sold: int = 0) -> dict:
    return {
        "stock_lot_id": stock_lot_id,
        "strategy_group_id": group_id,
        "account": "lx",
        "symbol": "PDD",
        "shares_opened": 100,
        "shares_remaining": shares_remaining,
        "shares_sold": shares_sold,
    }


def _assignment(event_id: str, *, group_id: str, stock_settlement_valid: bool = True) -> dict:
    return {
        "event_id": event_id,
        "strategy_group_id": group_id,
        "contracts": 1,
        "stock_settlement_valid": stock_settlement_valid,
    }


def _manual_open(
    repo: object,
    *,
    symbol: str,
    option_type: str,
    side: str,
    strike: float,
    expiration_ymd: str,
    dry_run: bool,
    request_id: str,
    premium_per_share: float = 1.0,
    opened_at_ms: int | None = None,
    strategy_snapshot: dict | None = None,
) -> dict:
    from src.application.positions.workflows import execute_manual_open

    return execute_manual_open(
        repo,
        broker="富途",
        account="lx",
        symbol=symbol,
        option_type=option_type,
        side=side,
        contracts=1,
        currency="USD",
        strike=strike,
        multiplier=100,
        expiration_ymd=expiration_ymd,
        premium_per_share=premium_per_share,
        underlying_share_locked=None,
        note=None,
        opened_at_ms=opened_at_ms,
        strategy_snapshot=strategy_snapshot,
        dry_run=dry_run,
        request_id=request_id,
    )


def test_option_group_inventory_aggregates_partial_lots_and_quantities() -> None:
    group_id = "combo_yield:lx:pair-1"
    rows = [
        _lot("put-1", option_type="put", side="short", opened=2, open_count=2, group_id=group_id),
        _lot("call-1", option_type="call", side="long", group_id=group_id),
        _lot("call-2", option_type="call", side="long", group_id=group_id),
    ]

    group = build_option_group_inventory(rows)[0]

    assert group["put_contracts_open"] == 2
    assert group["call_contracts_open"] == 2
    assert group["summary_classification"] == "active_combo"
    assert group["inventory_issues"] == []
    assert group["evidence_scope"] == "option_lots"


def test_option_group_inventory_marks_quantity_and_identity_issues_review_required() -> None:
    group_id = "combo_yield:lx:pair-2"
    mismatch = build_option_group_inventory(
        [
            _lot("put-1", option_type="put", side="short", opened=2, open_count=2, group_id=group_id),
            _lot("call-1", option_type="call", side="long", group_id=group_id),
        ]
    )[0]
    missing = build_option_group_inventory(
        [_lot("call-missing", option_type="call", side="long", group_id=None)]
    )[0]

    assert mismatch["summary_classification"] == "review_required"
    assert "open_quantity_mismatch" in mismatch["inventory_issues"]
    assert missing["summary_classification"] == "review_required"
    assert missing["inventory_issues"] == ["missing_group_identity"]


def test_option_group_inventory_classifies_missing_and_residual_legs() -> None:
    put_only = build_option_group_inventory(
        [_lot("put", option_type="put", side="short", expiration="2026-08-21", group_id="combo_yield:lx:put")]
    )[0]
    call_only = build_option_group_inventory(
        [_lot("call", option_type="call", side="long", group_id="combo_yield:lx:call")]
    )[0]

    assert put_only["summary_classification"] == "missing_call"
    assert call_only["summary_classification"] == "residual_call"


def test_option_group_inventory_fails_closed_on_malformed_quantity_and_missing_evidence() -> None:
    malformed = _lot("bad-call", option_type="call", side="long", group_id="combo_yield:lx:bad")
    malformed["contracts_open"] = "not-a-number"
    missing_expiration = _lot(
        "missing-exp", option_type="put", side="short", expiration="", group_id="combo_yield:lx:missing-exp"
    )

    malformed_group = build_option_group_inventory([malformed])[0]
    missing_group = build_option_group_inventory([missing_expiration])[0]

    assert malformed_group["summary_classification"] == "review_required"
    assert "invalid_contract_quantity" in malformed_group["inventory_issues"]
    assert missing_group["summary_classification"] == "review_required"
    assert "put_expiration_missing" in missing_group["inventory_issues"]


def test_option_group_inventory_fails_closed_on_legacy_staggered_structure() -> None:
    group_id = "combo_yield:lx:pair-legacy"
    rows = [
        _lot("put-1", option_type="put", side="short", expiration="2026-08-21", group_id=group_id, structure="diagonal"),
        _lot("call-1", option_type="call", side="long", group_id=group_id, structure="diagonal"),
    ]

    group = build_option_group_inventory(rows)[0]

    assert group["expiry_structure"] == "diagonal"
    assert group["summary_classification"] == "review_required"
    assert "unsupported_expiry_structure" in group["inventory_issues"]
    assert "same_expiry_mismatch" not in group["inventory_issues"]


def test_option_group_inventory_fails_closed_on_staggered_structure_mode_same_expiry() -> None:
    group_id = "combo_yield:lx:pair-legacy-mode"
    rows = [
        _lot("put-1", option_type="put", side="short", expiration="2026-08-21", group_id=group_id, structure=None, structure_mode="staggered_expiry_pair"),
        _lot("call-1", option_type="call", side="long", expiration="2026-08-21", group_id=group_id, structure=None, structure_mode="staggered_expiry_pair"),
    ]

    group = build_option_group_inventory(rows)[0]

    assert group["expiry_structure"] == "unknown"
    assert group["summary_classification"] == "review_required"
    assert "unsupported_expiry_structure" in group["inventory_issues"]


def _open_combo_yield_legs(repo: object, group_id: str) -> None:
    """Seed one historical ``combo_yield`` group's two legs directly as persisted open events."""

    from domain.domain.ledger import ContractKey, TradeEvent
    from src.application.ledger.writer import persist_trade_event_objects_atomically

    def snapshot(leg_role: str) -> dict:
        return {
            "strategy": "combo_yield",
            "leg_role": leg_role,
            "strategy_group_id": group_id,
            "expiry_structure": "same_expiry",
            "yield_enhancement_mode": "income_upside",
        }

    events = []
    for option_type, side, strike, expiration, role, opened_at_ms in (
        ("put", "short", 80.0, "2026-09-18", "sell_put", 1000),
        ("call", "long", 100.0, "2026-09-18", "enhancement_call", 2000),
    ):
        event_id = f"hist-combo-yield-{role}"
        events.append(
            TradeEvent(
                event_id=event_id,
                event_type="open",
                event_time_ms=opened_at_ms,
                contract_key=ContractKey.from_values(
                    broker="富途",
                    account="lx",
                    underlying_symbol="PDD",
                    option_type=option_type,
                    strike=strike,
                    expiration_ymd=expiration,
                ),
                contracts=1,
                price=1.0,
                currency="USD",
                multiplier=100,
                source="historical_combo_fixture",
                lot_id=f"lot-{role}",
                raw_payload={
                    "side": "sell" if side == "short" else "buy",
                    "strategy": "combo_yield",
                    "leg_role": role,
                    "strategy_group_id": group_id,
                    "strategy_snapshot": snapshot(role),
                },
            )
        )
    persist_trade_event_objects_atomically(repo, events)


def test_manual_open_preview_projection_restart_reconstructs_same_expiry_group(tmp_path: Path) -> None:
    db_path = tmp_path / "option_positions.sqlite3"
    repo = ledger_repository.SQLiteOptionPositionsRepository(db_path)
    group_id = "combo_yield:lx:combo_yield|PDD|PDD_P80_AUG|PDD_C100_SEP"

    _open_combo_yield_legs(repo, group_id)

    restarted = ledger_repository.SQLiteOptionPositionsRepository(db_path)
    lots = restarted.list_position_lots()
    assert len(lots) == 2
    # The strategy family left the lot payload (§2 RECONSTRUCTIBLE / §7), so the
    # restart cannot reconstruct the group from ``fields_json`` any more. The
    # converged payload is what the restart does reconstruct.
    assert all(lot["fields"]["contract_key"] for lot in lots)
    assert not any(
        {"strategy", "strategy_group_id", "strategy_snapshot", "leg_role"}
        & set(lot["fields"])
        for lot in lots
    )


def test_restart_reconstructs_the_same_expiry_group(tmp_path: Path) -> None:
    """A restart must still rebuild the group's expiry structure.

    The family's home is the open event's ``raw_payload``
    (``write-side-definition.md`` §2 RECONSTRUCTIBLE / §7), so the restart reads
    the lots through the read model's own loader
    (``read_model.load_position_lot_records``), which replays the events the same
    way every production context read does. ``build_context`` then finds the
    family on ``fields`` exactly where it used to be.
    """

    from src.application.ledger.read_model import load_position_lot_records
    from src.application.positions.context_builder import build_context

    db_path = tmp_path / "option_positions.sqlite3"
    repo = ledger_repository.SQLiteOptionPositionsRepository(db_path)
    group_id = "combo_yield:lx:combo_yield|PDD|PDD_P80_AUG|PDD_C100_SEP"
    _open_combo_yield_legs(repo, group_id)

    restarted = ledger_repository.SQLiteOptionPositionsRepository(db_path)
    lots = load_position_lot_records(restarted)
    groups = build_context(lots, broker="富途", account="lx")["combo_yield_groups"]
    assert len(groups) == 1
    assert groups[0]["strategy_group_id"] == group_id
    assert groups[0]["summary_classification"] == "active_combo"
    assert groups[0]["expiry_structure"] == "same_expiry"
    assert groups[0]["put_expiration"] == "2026-09-18"
    assert groups[0]["call_expiration"] == "2026-09-18"


def test_manual_open_invalidates_position_context_cache(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(
        tmp_path / "option_positions.sqlite3"
    )
    cache_path = (
        tmp_path
        / "output_shared"
        / "state"
        / "option_positions_context.json"
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text('{"stale": true}', encoding="utf-8")

    result = _manual_open(
        repo,
        symbol="NVDA",
        option_type="put",
        side="short",
        strike=100.0,
        expiration_ymd="2027-08-21",
        premium_per_share=2.0,
        dry_run=False,
        request_id="cache-invalidation-open-001",
    )

    assert result["context_cache_invalidation"]["ok"] is True
    assert not cache_path.exists()


def test_full_group_lifecycle_classifies_residual_and_assignment_states() -> None:
    group_id = "combo_yield:lx:pair-full"
    residual_options = build_option_group_inventory(
        [
            _lot("put", option_type="put", side="short", open_count=0, group_id=group_id),
            _lot("call", option_type="call", side="long", group_id=group_id),
        ]
    )
    residual = build_full_group_lifecycle(residual_options)[0]
    assigned = build_full_group_lifecycle(
        residual_options,
        assigned_stock_lots=[_stock_lot("stock-1", group_id=group_id)],
        assignment_events=[_assignment("assign-1", group_id=group_id)],
    )[0]

    assert residual["summary_classification"] == "residual_call"
    assert residual["residual_call_contracts"] == 1
    assert assigned["summary_classification"] == "assigned_stock_with_residual_call"
    assert assigned["assigned_contracts"] == 1
    assert assigned["assigned_shares_remaining"] == 100


def test_full_group_lifecycle_reconciles_partial_assignment_quantities() -> None:
    group_id = "combo_yield:lx:pair-partial"
    option_groups = build_option_group_inventory(
        [
            _lot("put", option_type="put", side="short", opened=2, open_count=1, group_id=group_id),
            _lot("call", option_type="call", side="long", opened=2, open_count=2, group_id=group_id),
        ]
    )
    lifecycle = build_full_group_lifecycle(
        option_groups,
        assigned_stock_lots=[_stock_lot("stock-partial", group_id=group_id)],
        assignment_events=[_assignment("assign-partial", group_id=group_id)],
    )[0]

    assert lifecycle["summary_classification"] == "assigned_stock_with_residual_call"
    assert lifecycle["put_contracts_open"] == 1
    assert lifecycle["call_contracts_open"] == 2
    assert lifecycle["residual_call_contracts"] == 1
    assert lifecycle["lifecycle_issues"] == []


def test_full_group_lifecycle_keeps_assignment_history_after_stock_sale() -> None:
    group_id = "combo_yield:lx:pair-closed"
    option_groups = build_option_group_inventory(
        [
            _lot("put", option_type="put", side="short", open_count=0, group_id=group_id),
            _lot("call", option_type="call", side="long", open_count=0, group_id=group_id),
        ]
    )
    lifecycle = build_full_group_lifecycle(
        option_groups,
        assigned_stock_lots=[
            _stock_lot("stock-sold", group_id=group_id, shares_remaining=0, shares_sold=100)
        ],
        assignment_events=[_assignment("assign-closed", group_id=group_id)],
    )[0]

    assert lifecycle["summary_classification"] == "closed"
    assert lifecycle["assigned_shares_opened"] == 100
    assert lifecycle["assigned_shares_sold"] == 100
    assert lifecycle["assignment_event_ids"] == ["assign-closed"]
    assert lifecycle["assigned_stock_lot_ids"] == ["stock-sold"]


def test_full_group_lifecycle_fails_closed_when_assignment_settlement_missing() -> None:
    group_id = "combo_yield:lx:pair-missing-settlement"
    option_groups = build_option_group_inventory(
        [_lot("call", option_type="call", side="long", group_id=group_id)]
    )
    lifecycle = build_full_group_lifecycle(
        option_groups,
        assignment_events=[
            _assignment("assign-missing", group_id=group_id, stock_settlement_valid=False)
        ],
    )[0]

    assert lifecycle["summary_classification"] == "review_required"
    assert "missing_assignment_settlement" in lifecycle["lifecycle_issues"]


def test_full_group_lifecycle_classifies_assigned_stock_without_open_call() -> None:
    group_id = "combo_yield:lx:assigned-stock-only"
    option_groups = build_option_group_inventory(
        [
            _lot("put", option_type="put", side="short", open_count=0, group_id=group_id),
            _lot("call", option_type="call", side="long", open_count=0, group_id=group_id),
        ]
    )
    lifecycle = build_full_group_lifecycle(
        option_groups,
        assigned_stock_lots=[_stock_lot("assigned-only", group_id=group_id)],
        assignment_events=[_assignment("assign-only", group_id=group_id)],
    )[0]

    assert lifecycle["summary_classification"] == "assigned_stock_only"
    assert lifecycle["residual_call_contracts"] == 0


def test_option_group_inventory_baseline_full_outputs_and_immutability() -> None:
    import copy

    rows = [
        # Ignored non-combo row and empty/None row
        {
            "record_id": "ignored-csp",
            "account": "lx",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "contracts": 1,
            "contracts_open": 1,
            "contracts_closed": 0,
            "expiration_ymd": "2026-09-18",
            "strategy": "sell_put",
            "strategy_group_id": "wheel:lx:1",
        },
        None,
        # Active combo (US, funding_put + participation_call, strategy alias "ye", canonicalized US.NVDA)
        {
            "record_id": "us-put-1",
            "account": "LX",
            "symbol": "US.NVDA",
            "option_type": "put",
            "side": "short",
            "contracts": 1,
            "contracts_open": 2,
            "contracts_closed": 1,
            "expiration_ymd": "2026-09-18",
            "strategy": "ye",
            "leg_role": "funding_put",
            "strategy_group_id": "combo_yield:lx:01-us-active",
            "strategy_snapshot": {"expiry_structure": "same_expiry"},
            "resolved_contracts_by_lot": {"lot-x": 0},
            "lifecycle_state": "open",
        },
        {
            "record_id": "us-call-1",
            "account": "lx",
            "symbol": "nvda",
            "option_type": "call",
            "side": "long",
            "contracts": 3,
            "contracts_open": 2,
            "contracts_closed": "",
            "expiration_ymd": "2026-09-18",
            "strategy": "combo-yield",
            "leg_role": "participation_call",
            "strategy_group_id": "combo_yield:lx:01-us-active",
            "strategy_snapshot": {"structure_mode": "same_expiry_pair"},
        },
        # In-flight HK 9992.HK Long Call (residual_call; put closed, call open; alias normalization POP -> 9992.HK)
        {
            "record_id": "hk-put-1",
            "account": "lx",
            "symbol": "HK.09992",
            "option_type": "put",
            "side": "short",
            "contracts": 1,
            "contracts_open": 0,
            "contracts_closed": 1,
            "expiration_ymd": "2026-12-30",
            "strategy": "combo_yield",
            "leg_role": "funding_put",
            "strategy_group_id": "combo_yield:lx:02-hk-residual",
        },
        {
            "record_id": "hk-call-1",
            "account": "lx",
            "symbol": "POP",
            "option_type": "call",
            "side": "long",
            "contracts": 1,
            "contracts_open": 1,
            "contracts_closed": 0,
            "expiration_ymd": "2026-12-30",
            "strategy": "",
            "leg_role": "",
            "strategy_group_id": "combo_yield:lx:02-hk-residual",
        },
        # Fully closed group
        _lot("closed-put", option_type="put", side="short", opened=2, open_count=0, group_id="combo_yield:lx:03-closed"),
        _lot("closed-call", option_type="call", side="long", opened=2, open_count=0, group_id="combo_yield:lx:03-closed"),
        # Missing group identity isolated by record_id vs row index
        _lot("orphan-a", option_type="put", side="short", opened=1, open_count=1, group_id=None),
        {
            "record_id": "",
            "account": "lx",
            "symbol": "PDD",
            "option_type": "call",
            "side": "long",
            "contracts": 1,
            "contracts_open": 1,
            "contracts_closed": 0,
            "expiration_ymd": "2026-09-18",
            "strategy": "combo_yield",
            "strategy_group_id": "",
        },
    ]
    snapshot_before = copy.deepcopy(rows)

    result = build_option_group_inventory(rows)

    assert rows == snapshot_before
    assert result == [
        {
            "strategy_group_id": None,
            "strategy": "combo_yield",
            "symbol": "PDD",
            "account": "lx",
            "expiry_structure": "same_expiry",
            "put_expiration": None,
            "call_expiration": "2026-09-18",
            "put_contracts_opened": 0,
            "put_contracts_open": 0,
            "put_contracts_closed": 0,
            "call_contracts_opened": 1,
            "call_contracts_open": 1,
            "call_contracts_closed": 0,
            "inventory_labels": ["call_open"],
            "inventory_issues": ["missing_group_identity"],
            "summary_classification": "review_required",
            "evidence_scope": "option_lots",
            "record_ids": [],
        },
        {
            "strategy_group_id": None,
            "strategy": "combo_yield",
            "symbol": "PDD",
            "account": "lx",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": None,
            "put_contracts_opened": 1,
            "put_contracts_open": 1,
            "put_contracts_closed": 0,
            "call_contracts_opened": 0,
            "call_contracts_open": 0,
            "call_contracts_closed": 0,
            "inventory_labels": ["put_open"],
            "inventory_issues": ["missing_group_identity"],
            "summary_classification": "review_required",
            "evidence_scope": "option_lots",
            "record_ids": ["orphan-a"],
        },
        {
            "strategy_group_id": "combo_yield:lx:01-us-active",
            "strategy": "combo_yield",
            "symbol": "NVDA",
            "account": "lx",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_opened": 3,
            "put_contracts_open": 2,
            "put_contracts_closed": 1,
            "call_contracts_opened": 3,
            "call_contracts_open": 2,
            "call_contracts_closed": 1,
            "inventory_labels": ["call_closed", "call_open", "put_closed", "put_open"],
            "inventory_issues": [],
            "summary_classification": "active_combo",
            "evidence_scope": "option_lots",
            "record_ids": ["us-call-1", "us-put-1"],
        },
        {
            "strategy_group_id": "combo_yield:lx:02-hk-residual",
            "strategy": "combo_yield",
            "symbol": "9992.HK",
            "account": "lx",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-12-30",
            "call_expiration": "2026-12-30",
            "put_contracts_opened": 1,
            "put_contracts_open": 0,
            "put_contracts_closed": 1,
            "call_contracts_opened": 1,
            "call_contracts_open": 1,
            "call_contracts_closed": 0,
            "inventory_labels": ["call_open", "put_closed"],
            "inventory_issues": [],
            "summary_classification": "residual_call",
            "evidence_scope": "option_lots",
            "record_ids": ["hk-call-1", "hk-put-1"],
        },
        {
            "strategy_group_id": "combo_yield:lx:03-closed",
            "strategy": "combo_yield",
            "symbol": "PDD",
            "account": "lx",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_opened": 2,
            "put_contracts_open": 0,
            "put_contracts_closed": 2,
            "call_contracts_opened": 2,
            "call_contracts_open": 0,
            "call_contracts_closed": 2,
            "inventory_labels": ["call_closed", "put_closed"],
            "inventory_issues": [],
            "summary_classification": "closed",
            "evidence_scope": "option_lots",
            "record_ids": ["closed-call", "closed-put"],
        },
    ]
    # Verify exact key ordering is preserved
    expected_keys = [
        "strategy_group_id",
        "strategy",
        "symbol",
        "account",
        "expiry_structure",
        "put_expiration",
        "call_expiration",
        "put_contracts_opened",
        "put_contracts_open",
        "put_contracts_closed",
        "call_contracts_opened",
        "call_contracts_open",
        "call_contracts_closed",
        "inventory_labels",
        "inventory_issues",
        "summary_classification",
        "evidence_scope",
        "record_ids",
    ]
    assert all(list(item.keys()) == expected_keys for item in result)


def test_option_group_inventory_issue_matrix_and_multi_issue_priority() -> None:
    # 1. Group account mismatch + invalid role + invalid quantities + lifecycle terminal allocation + not-open + same-expiry mismatch + open qty mismatch
    multi_issue_rows = [
        {
            "record_id": "lot-p1",
            "account": "lx",
            "symbol": "9992.HK",
            "option_type": "put",
            "side": "short",
            "contracts": -2,
            "contracts_open": 2,
            "contracts_closed": 0,
            "expiration_ymd": "2026-09-29",
            "strategy": "combo_yield",
            "leg_role": "enhancement_call",
            "strategy_group_id": "combo_yield:other:multi",
            "resolved_contracts_by_lot": {"r1": 1, "r2": "bad"},
            "lifecycle_state": "assigned",
        },
        {
            "record_id": "lot-c1",
            "account": "lx",
            "symbol": "9992.HK",
            "option_type": "call",
            "side": "long",
            "contracts": 1.5,
            "contracts_open": 1,
            "contracts_closed": 0,
            "expiration_ymd": "2026-12-30",
            "strategy": "combo_yield",
            "leg_role": "sell_put",
            "strategy_group_id": "combo_yield:other:multi",
            "resolved_contracts_by_lot": {"r3": 2},
            "lifecycle_state": "expired",
        },
        {
            "record_id": "lot-unsupported",
            "account": "lx",
            "symbol": "9992.HK",
            "option_type": "call",
            "side": "short",
            "contracts": 1,
            "contracts_open": 1,
            "contracts_closed": 0,
            "expiration_ymd": "2026-12-30",
            "strategy": "combo_yield",
            "strategy_group_id": "combo_yield:other:multi",
        },
    ]
    multi = build_option_group_inventory(multi_issue_rows)[0]
    assert multi == {
        "strategy_group_id": "combo_yield:other:multi",
        "strategy": "combo_yield",
        "symbol": "9992.HK",
        "account": "lx",
        "expiry_structure": "same_expiry",
        "put_expiration": "2026-09-29",
        "call_expiration": "2026-12-30",
        "put_contracts_opened": 2,
        "put_contracts_open": 2,
        "put_contracts_closed": 0,
        "call_contracts_opened": 1,
        "call_contracts_open": 1,
        "call_contracts_closed": 0,
        "inventory_labels": ["call_open", "put_open"],
        "inventory_issues": [
            "call_leg_role_invalid",
            "group_account_mismatch",
            "invalid_contract_quantity",
            "invalid_lifecycle_resolved_quantity",
            "lifecycle_not_open:assigned",
            "lifecycle_not_open:expired",
            "lifecycle_terminal_allocation",
            "open_quantity_mismatch",
            "put_leg_role_invalid",
            "same_expiry_mismatch",
            "unsupported_option_leg",
        ],
        "summary_classification": "review_required",
        "evidence_scope": "option_lots",
        "record_ids": ["lot-c1", "lot-p1", "lot-unsupported"],
    }

    # 2. Missing symbol, missing account, missing call expiration (even when closed)
    missing_fields = build_option_group_inventory(
        [
            {
                "record_id": "mf-1",
                "account": "",
                "symbol": "",
                "option_type": "call",
                "side": "long",
                "contracts": 1,
                "contracts_open": 0,
                "contracts_closed": 1,
                "expiration_ymd": "",
                "strategy": "combo_yield",
                "strategy_group_id": "custom-group-id",
            }
        ]
    )[0]
    assert missing_fields["inventory_issues"] == [
        "account_missing",
        "call_expiration_missing",
        "symbol_missing",
    ]
    assert missing_fields["summary_classification"] == "review_required"

    # 3. Multiple symbols, multiple accounts, multiple put/call expirations, mixed expiry structure
    conflicts = build_option_group_inventory(
        [
            {
                **_lot("p1", option_type="put", side="short", expiration="2026-08-21", group_id="combo_yield:lx:conflicts"),
                "account": "lx",
                "symbol": "PDD",
            },
            {
                **_lot("p2", option_type="put", side="short", expiration="2026-09-18", group_id="combo_yield:lx:conflicts", structure="diagonal"),
                "account": "alt",
                "symbol": "NVDA",
            },
            {
                **_lot("c1", option_type="call", side="long", expiration="2026-08-21", group_id="combo_yield:lx:conflicts"),
                "account": "lx",
                "symbol": "PDD",
            },
            {
                **_lot("c2", option_type="call", side="long", expiration="2026-09-18", group_id="combo_yield:lx:conflicts"),
                "account": "alt",
                "symbol": "NVDA",
            },
        ]
    )[0]
    assert {
        "mixed_expiry_structure",
        "multiple_accounts",
        "multiple_call_expirations",
        "multiple_put_expirations",
        "multiple_symbols",
    }.issubset(set(conflicts["inventory_issues"]))
    assert "group_account_mismatch" not in conflicts["inventory_issues"]
    assert conflicts["summary_classification"] == "review_required"


def test_full_group_lifecycle_baseline_full_outputs_and_immutability() -> None:
    import copy

    option_groups = [
        # Ignored empty group_id
        {"strategy_group_id": "   ", "account": "lx", "symbol": "PDD", "put_contracts_open": 1, "call_contracts_open": 1},
        # Duplicate option group: first row must be overwritten by second row
        {
            "strategy_group_id": "combo_yield:lx:01-dup-offset",
            "account": "stale",
            "symbol": "OLD",
            "put_contracts_open": 9,
            "call_contracts_open": 9,
            "inventory_issues": ["stale_issue"],
            "record_ids": ["stale-rec"],
        },
        {
            "strategy_group_id": "combo_yield:lx:01-dup-offset",
            "account": "LX",
            "symbol": "9992.HK",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-29",
            "call_expiration": "2026-09-29",
            "put_contracts_open": 1,
            "call_contracts_open": 2,
            "inventory_issues": ["open_quantity_mismatch"],
            "summary_classification": "review_required",
            "record_ids": ["rec-b", "rec-a"],
        },
        # Non-terminal active combo with no assigned stock
        {
            "strategy_group_id": "combo_yield:lx:02-not-terminal",
            "account": "lx",
            "symbol": "NVDA",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_open": 1,
            "call_contracts_open": 1,
            "inventory_issues": [],
            "summary_classification": "active_combo",
            "record_ids": ["nt-1"],
        },
        # Mixed active combo and assigned stock (put_open > 0, residual_call == 0, shares_remaining > 0)
        {
            "strategy_group_id": "combo_yield:lx:03-mixed",
            "account": "lx",
            "symbol": "PDD",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_open": 1,
            "call_contracts_open": 1,
            "inventory_issues": [],
            "summary_classification": "active_combo",
            "record_ids": ["mix-1"],
        },
    ]
    assigned_stock_lots = [
        # Ignored empty group_id
        {"strategy_group_id": "", "stock_lot_id": "ignored-stock", "account": "lx", "symbol": "PDD", "shares_opened": 100, "shares_remaining": 100, "shares_sold": 0},
        # Valid HK stock lot matching canonical 9992.HK via POP alias + one invalid stock lot skipped completely (even its bad account/symbol/lot_id!)
        {
            "stock_lot_id": "hk-stock-1",
            "strategy_group_id": "combo_yield:lx:01-dup-offset",
            "account": "lx",
            "symbol": "POP",
            "shares_opened": 200,
            "shares_remaining": 200,
            "shares_sold": 0,
        },
        {
            "stock_lot_id": "hk-stock-invalid",
            "strategy_group_id": "combo_yield:lx:01-dup-offset",
            "account": "wrong-acct",
            "symbol": "0700.HK",
            "shares_opened": 200,
            "shares_remaining": "bad",
            "shares_sold": 0,
        },
        # Mixed group stock lot
        _stock_lot("mix-stock-1", group_id="combo_yield:lx:03-mixed", shares_remaining=100, shares_sold=0),
        # Missing-option group (stock only)
        {
            "stock_lot_id": "orphan-stock-1",
            "strategy_group_id": "combo_yield:lx:04-no-option",
            "account": "lx",
            "symbol": "HK.00700",
            "shares_opened": 100,
            "shares_remaining": 100,
            "shares_sold": 0,
        },
    ]
    assignment_events = [
        # Ignored empty group_id
        {"strategy_group_id": None, "event_id": "ignored-ev", "contracts": 1},
        # Offsets open_quantity_mismatch (put_open=1 + assignment=1 == call_open=2)
        {"event_id": "ev-hk-1", "strategy_group_id": "combo_yield:lx:01-dup-offset", "contracts": 1, "stock_settlement_valid": True},
        # Missing option group assignment
        {"event_id": "ev-no-opt-1", "strategy_group_id": "combo_yield:lx:04-no-option", "contracts": 1, "stock_settlement_valid": True},
        # Assignment without stock lots -> missing_assigned_stock_lot (valid settlement)
        {"event_id": "ev-missing-lot", "strategy_group_id": "combo_yield:lx:05-missing-lot", "contracts": "bad", "stock_settlement_valid": True},
    ]

    opt_before = copy.deepcopy(option_groups)
    stk_before = copy.deepcopy(assigned_stock_lots)
    asg_before = copy.deepcopy(assignment_events)

    result = build_full_group_lifecycle(
        option_groups,
        assigned_stock_lots=assigned_stock_lots,
        assignment_events=assignment_events,
    )

    assert option_groups == opt_before
    assert assigned_stock_lots == stk_before
    assert assignment_events == asg_before

    assert result == [
        {
            "strategy_group_id": "combo_yield:lx:01-dup-offset",
            "strategy": "combo_yield",
            "account": "LX",
            "symbol": "9992.HK",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-29",
            "call_expiration": "2026-09-29",
            "put_contracts_open": 1,
            "call_contracts_open": 2,
            "residual_call_contracts": 1,
            "assigned_contracts": 1,
            "assigned_shares_opened": 200,
            "assigned_shares_remaining": 200,
            "assigned_shares_sold": 0,
            "option_inventory_classification": "review_required",
            "summary_classification": "review_required",
            "lifecycle_issues": ["invalid_assigned_stock_quantity"],
            "evidence_scope": "trade_events_and_assigned_stock_lots",
            "option_record_ids": ["rec-b", "rec-a"],
            "assignment_event_ids": ["ev-hk-1"],
            "assigned_stock_lot_ids": ["hk-stock-1"],
        },
        {
            "strategy_group_id": "combo_yield:lx:02-not-terminal",
            "strategy": "combo_yield",
            "account": "lx",
            "symbol": "NVDA",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_open": 1,
            "call_contracts_open": 1,
            "residual_call_contracts": 0,
            "assigned_contracts": 0,
            "assigned_shares_opened": 0,
            "assigned_shares_remaining": 0,
            "assigned_shares_sold": 0,
            "option_inventory_classification": "active_combo",
            "summary_classification": "review_required",
            "lifecycle_issues": ["full_lifecycle_not_terminal"],
            "evidence_scope": "trade_events_and_assigned_stock_lots",
            "option_record_ids": ["nt-1"],
            "assignment_event_ids": [],
            "assigned_stock_lot_ids": [],
        },
        {
            "strategy_group_id": "combo_yield:lx:03-mixed",
            "strategy": "combo_yield",
            "account": "lx",
            "symbol": "PDD",
            "expiry_structure": "same_expiry",
            "put_expiration": "2026-09-18",
            "call_expiration": "2026-09-18",
            "put_contracts_open": 1,
            "call_contracts_open": 1,
            "residual_call_contracts": 0,
            "assigned_contracts": 0,
            "assigned_shares_opened": 100,
            "assigned_shares_remaining": 100,
            "assigned_shares_sold": 0,
            "option_inventory_classification": "active_combo",
            "summary_classification": "review_required",
            "lifecycle_issues": ["mixed_active_combo_and_assigned_stock"],
            "evidence_scope": "trade_events_and_assigned_stock_lots",
            "option_record_ids": ["mix-1"],
            "assignment_event_ids": [],
            "assigned_stock_lot_ids": ["mix-stock-1"],
        },
        {
            "strategy_group_id": "combo_yield:lx:04-no-option",
            "strategy": "combo_yield",
            "account": "lx",
            "symbol": "0700.HK",
            "expiry_structure": None,
            "put_expiration": None,
            "call_expiration": None,
            "put_contracts_open": 0,
            "call_contracts_open": 0,
            "residual_call_contracts": 0,
            "assigned_contracts": 1,
            "assigned_shares_opened": 100,
            "assigned_shares_remaining": 100,
            "assigned_shares_sold": 0,
            "option_inventory_classification": None,
            "summary_classification": "assigned_stock_only",
            "lifecycle_issues": [],
            "evidence_scope": "trade_events_and_assigned_stock_lots",
            "option_record_ids": [],
            "assignment_event_ids": ["ev-no-opt-1"],
            "assigned_stock_lot_ids": ["orphan-stock-1"],
        },
        {
            "strategy_group_id": "combo_yield:lx:05-missing-lot",
            "strategy": "combo_yield",
            "account": None,
            "symbol": None,
            "expiry_structure": None,
            "put_expiration": None,
            "call_expiration": None,
            "put_contracts_open": 0,
            "call_contracts_open": 0,
            "residual_call_contracts": 0,
            "assigned_contracts": 0,
            "assigned_shares_opened": 0,
            "assigned_shares_remaining": 0,
            "assigned_shares_sold": 0,
            "option_inventory_classification": None,
            "summary_classification": "review_required",
            "lifecycle_issues": [
                "invalid_assignment_contract_quantity",
                "missing_assigned_stock_lot",
            ],
            "evidence_scope": "trade_events_and_assigned_stock_lots",
            "option_record_ids": [],
            "assignment_event_ids": ["ev-missing-lot"],
            "assigned_stock_lot_ids": [],
        },
    ]
    expected_keys = [
        "strategy_group_id",
        "strategy",
        "account",
        "symbol",
        "expiry_structure",
        "put_expiration",
        "call_expiration",
        "put_contracts_open",
        "call_contracts_open",
        "residual_call_contracts",
        "assigned_contracts",
        "assigned_shares_opened",
        "assigned_shares_remaining",
        "assigned_shares_sold",
        "option_inventory_classification",
        "summary_classification",
        "lifecycle_issues",
        "evidence_scope",
        "option_record_ids",
        "assignment_event_ids",
        "assigned_stock_lot_ids",
    ]
    assert all(list(item.keys()) == expected_keys for item in result)


def test_full_group_lifecycle_cross_source_identity_conflicts_and_invalid_stock_only() -> None:
    group_id = "combo_yield:lx:conflicts"
    option_groups = [
        {
            "strategy_group_id": group_id,
            "account": "lx",
            "symbol": "PDD",
            "put_contracts_open": 1,
            "call_contracts_open": 3,
            "inventory_issues": ["open_quantity_mismatch"],
            "summary_classification": "review_required",
            "record_ids": ["opt-1"],
        }
    ]
    # Assignment contracts (1) does NOT equal call_open - put_open (2) -> open_quantity_mismatch retained.
    # Also stock lots have multiple accounts/symbols AND mismatch option account/symbol.
    lifecycle = build_full_group_lifecycle(
        option_groups,
        assigned_stock_lots=[
            {"stock_lot_id": "s1", "strategy_group_id": group_id, "account": "acct-a", "symbol": "NVDA", "shares_opened": 100, "shares_remaining": 100, "shares_sold": 0},
            {"stock_lot_id": "s2", "strategy_group_id": group_id, "account": "acct-b", "symbol": "AAPL", "shares_opened": 100, "shares_remaining": 100, "shares_sold": 0},
        ],
        assignment_events=[
            {"event_id": "a1", "strategy_group_id": group_id, "contracts": 1, "stock_settlement_valid": True},
        ],
    )[0]
    assert lifecycle["summary_classification"] == "review_required"
    assert lifecycle["account"] == "lx"
    assert lifecycle["symbol"] == "PDD"
    assert lifecycle["lifecycle_issues"] == [
        "assigned_stock_account_mismatch",
        "assigned_stock_symbol_mismatch",
        "multiple_assigned_stock_accounts",
        "multiple_assigned_stock_symbols",
        "open_quantity_mismatch",
    ]

    # When assignments exist and all stock lots are invalid (skipped), missing_assigned_stock_lot is NOT added.
    invalid_only = build_full_group_lifecycle(
        [],
        assigned_stock_lots=[
            {"stock_lot_id": "bad-s", "strategy_group_id": "combo_yield:lx:inv-only", "account": "lx", "symbol": "PDD", "shares_opened": -1, "shares_remaining": 0, "shares_sold": 0},
        ],
        assignment_events=[
            {"event_id": "a-inv", "strategy_group_id": "combo_yield:lx:inv-only", "contracts": -1, "stock_settlement_valid": False},
        ],
    )[0]
    assert invalid_only["summary_classification"] == "review_required"
    assert invalid_only["assigned_stock_lot_ids"] == []
    assert invalid_only["assignment_event_ids"] == ["a-inv"]
    assert invalid_only["lifecycle_issues"] == [
        "invalid_assigned_stock_quantity",
        "invalid_assignment_contract_quantity",
        "missing_assignment_settlement",
    ]

    # Even with valid settlement, invalid stock lot row still counts as present stock_lots (no missing_assigned_stock_lot).
    invalid_stock_valid_settlement = build_full_group_lifecycle(
        [],
        assigned_stock_lots=[
            {"stock_lot_id": "bad-s2", "strategy_group_id": "combo_yield:lx:inv-only-2", "account": "lx", "symbol": "PDD", "shares_opened": 100, "shares_remaining": 1.5, "shares_sold": 0},
        ],
        assignment_events=[
            {"event_id": "a-ok", "strategy_group_id": "combo_yield:lx:inv-only-2", "contracts": 1, "stock_settlement_valid": True},
        ],
    )[0]
    assert invalid_stock_valid_settlement["lifecycle_issues"] == ["invalid_assigned_stock_quantity"]
    assert invalid_stock_valid_settlement["assigned_stock_lot_ids"] == []
    assert invalid_stock_valid_settlement["account"] is None
    assert invalid_stock_valid_settlement["symbol"] is None


def test_option_group_inventory_and_lifecycle_boundary_mutations() -> None:
    # 1. Non-finite floats (nan/inf/-inf), invalid contracts_closed, and non-dict strategy_snapshot top-level structure fallback
    inv = build_option_group_inventory(
        [
            {
                "record_id": "nan-put",
                "account": "lx",
                "symbol": "PDD",
                "option_type": "put",
                "side": "short",
                "contracts": float("nan"),
                "contracts_open": 1,
                "contracts_closed": "bad-closed",
                "expiration_ymd": "2026-09-18",
                "strategy": "combo_yield",
                "strategy_group_id": "combo_yield:lx:01-nan",
                "strategy_snapshot": "legacy-non-dict",
                "expiry_structure": "diagonal",
                "resolved_contracts_by_lot": {"inf-lot": float("inf")},
            },
            {
                "record_id": "inf-call",
                "account": "lx",
                "symbol": "PDD",
                "option_type": "call",
                "side": "long",
                "contracts": 1,
                "contracts_open": 1,
                "contracts_closed": float("-inf"),
                "expiration_ymd": "2026-09-18",
                "strategy": "combo_yield",
                "strategy_group_id": "combo_yield:lx:02-mode-fallback",
                "strategy_snapshot": None,
                "structure_mode": "staggered_expiry_pair",
            },
        ]
    )
    assert len(inv) == 2
    assert inv[0]["expiry_structure"] == "diagonal"
    assert inv[0]["inventory_issues"] == [
        "invalid_contract_quantity",
        "invalid_lifecycle_resolved_quantity",
        "unsupported_expiry_structure",
    ]
    assert inv[0]["summary_classification"] == "review_required"

    assert inv[1]["expiry_structure"] == "unknown"
    assert inv[1]["inventory_issues"] == [
        "invalid_contract_quantity",
        "unsupported_expiry_structure",
    ]
    assert inv[1]["summary_classification"] == "review_required"

    # 2. stock_settlement_valid omitted / None / 0 must NOT trigger missing_assignment_settlement (strict `is False` guard)
    settlement_cases = build_full_group_lifecycle(
        [],
        assigned_stock_lots=[],
        assignment_events=[
            {"event_id": "ev-omitted", "strategy_group_id": "combo_yield:lx:s1-omitted", "contracts": 1},
            {"event_id": "ev-none", "strategy_group_id": "combo_yield:lx:s2-none", "contracts": float("nan"), "stock_settlement_valid": None},
            {"event_id": "ev-zero", "strategy_group_id": "combo_yield:lx:s3-zero", "contracts": float("inf"), "stock_settlement_valid": 0},
        ],
    )
    assert [row["lifecycle_issues"] for row in settlement_cases] == [
        ["missing_assigned_stock_lot"],
        ["invalid_assignment_contract_quantity", "missing_assigned_stock_lot"],
        ["invalid_assignment_contract_quantity", "missing_assigned_stock_lot"],
    ]

    # 3. Invalid shares_sold skips entire stock lot (shares, lot_id, account, symbol)
    invalid_sold = build_full_group_lifecycle(
        [],
        assigned_stock_lots=[
            {
                "stock_lot_id": "bad-sold-lot",
                "strategy_group_id": "combo_yield:lx:s4-bad-sold",
                "account": "lx",
                "symbol": "9992.HK",
                "shares_opened": 200,
                "shares_remaining": 100,
                "shares_sold": float("nan"),
            }
        ],
        assignment_events=[],
    )[0]
    assert invalid_sold["summary_classification"] == "review_required"
    assert invalid_sold["lifecycle_issues"] == ["invalid_assigned_stock_quantity"]
    assert invalid_sold["assigned_shares_opened"] == 0
    assert invalid_sold["assigned_shares_remaining"] == 0
    assert invalid_sold["assigned_shares_sold"] == 0
    assert invalid_sold["assigned_stock_lot_ids"] == []
    assert invalid_sold["account"] is None
    assert invalid_sold["symbol"] is None

    # 4. Empty/None top-level option_groups returns [], while None elements inside sequences preserve AttributeError parity
    assert build_full_group_lifecycle(None) == []
    with pytest.raises(AttributeError):
        build_full_group_lifecycle([None])  # type: ignore[list-item]
