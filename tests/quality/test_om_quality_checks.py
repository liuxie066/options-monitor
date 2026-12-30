from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from copy import deepcopy
from dataclasses import replace
import json
import sqlite3

import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.ledger import ContractKey, TradeEvent
from src.application.ledger.api import derive_lifecycle_quality_view
from src.application.quality.intake_checks import build_trade_intake_datasets
from src.application.quality.model import sha256_json
from src.application.quality.ledger_checks import (
    build_current_ledger_dataset,
    build_ledger_datasets,
)
from src.application.quality.lifecycle_checks import (
    build_current_lifecycle_quality_dataset,
    build_lifecycle_datasets,
    build_lifecycle_quality_migration_summary,
    lifecycle_deadline,
)
from src.application.quality.position_checks import (
    build_position_dataset,
    normalize_opend_positions,
)
from src.application.quality.runtime_checks import build_runtime_checks, runtime_verdict
from src.application.quality.opend_position_adapter import OpenDOptionSnapshot

import test_trades_resolver_close
import test_ledger_current_decision_projection as current_projection_tests
from domain.domain.option_lifecycle import expiration_observation_start_ms
from domain.domain.trade_execution import execution_identity_from_input
from src.application.ledger.api import project_trade_event_log, refresh_position_lot_projection
from src.application.ledger.manual_trades import persist_manual_open_event
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.trades.deal_identity import completed_ledger_deal_keys
from src.application.trades.lifecycle_reconciliation import discover_lifecycle_cases
from src.application.trades.resolver import resolve_trade_deal
from src.application.trades.state_reconcile import preview_trade_intake_reconciliation_from_sqlite
from test_trades_resolver_close import _deal


def test_current_quality_datasets_fail_closed_without_history() -> None:
    ledger = build_current_ledger_dataset(
        current_projection={"status": "absent", "reason": "missing"},
        account="lx",
        market="us",
        observed_at_utc="2026-08-16T00:00:00Z",
    )
    lifecycle = build_current_lifecycle_quality_dataset(
        current_quality={
            "aggregate_by_market": [
                {
                    "market": "US",
                    "total_case_count": 1,
                    "status_counts": {"needs_review": 1},
                    "trust_class_counts": {"trusted": 1},
                    "dataset_status_counts": {"untrusted": 1},
                    "blocked_consumer_counts": {"close_advice": 1},
                }
            ],
            "operational_cases": [],
        },
        projection_status="trusted",
        projection_reason=None,
        account="lx",
        market="us",
        observed_at_utc="2026-08-16T00:00:00Z",
    )

    assert ledger["status"] == "unavailable"
    assert ledger["blocked_by"] == ["OM-LED-001"]
    assert lifecycle["status"] == "untrusted"
    assert lifecycle["blocked_consumers"] == ["close_advice"]
    assert lifecycle["blocked_by"] == ["OM-LCY-CURRENT-001"]


class _LedgerRepo:
    def __init__(self, events: list[dict], lots: list[dict]) -> None:
        self.events = events
        self.lots = lots

    def list_trade_events(self) -> list[dict]:
        return list(self.events)

    def list_position_lots(self) -> list[dict]:
        return list(self.lots)


def _local_lot(*, contracts: int = 1) -> dict:
    return {
        "record_id": "lot-nvda",
        "fields": {
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "option_type": "put",
            "side": "short",
            "contracts": contracts,
            "contracts_open": contracts,
            "contracts_closed": 0,
            "strike": 100,
            "multiplier": 100,
            "expiration_ymd": "2026-07-17",
            "status": "open",
        },
    }


def _snapshot(*, qty: int = 1, trading_days: list[date] | None = None) -> OpenDOptionSnapshot:
    return OpenDOptionSnapshot(
        account="lx",
        market="us",
        environment="REAL",
        account_fingerprint="sha256:" + ("a" * 64),
        observed_at_utc="2026-07-13T10:00:00Z",
        snapshot_id="snapshot-test",
        complete=True,
        refresh_cache=True,
        rows=[
            {
                "code": "US.NVDA260717P100000",
                "qty": qty,
                "position_side": "SHORT",
                "options_per_contract": 100,
                "sec_type": "DRVT",
            }
        ],
        trading_days=trading_days or [],
    )


def _position_dataset(
    *,
    snapshot: OpenDOptionSnapshot,
    local_lots: list[dict] | None = None,
    now: datetime | None = None,
    **overrides: object,
) -> tuple[dict, dict]:
    # Shared preamble of the position-drift and position-lifecycle fixtures.
    # `local_lots` is built per call so each caller gets a fresh lot dict.
    return build_position_dataset(
        **{
            "snapshot": snapshot,
            "local_lots": [_local_lot()] if local_lots is None else local_lots,
            "account": "lx",
            "market": "us",
            "observed_at_utc": "2026-07-13T10:00:00Z",
            "now": now if now is not None else datetime(2026, 7, 13, 10, tzinfo=timezone.utc),
            "control_state": {"position_mismatches": {}},
            **overrides,
        }
    )


def test_public_source_snapshot_allowlists_internal_position_input() -> None:
    snapshot = replace(
        _snapshot(),
        snapshot_input={
            "scope": {"markets": ["US"], "asset_types": ["option"]},
            "completeness": "complete",
            "quality": {"status": "ready"},
            "source_as_of_utc": "2026-07-13T09:59:00Z",
            "internal_sentinel": "must-not-cross-public-boundary",
        },
    )

    public = snapshot.public_source_snapshot()

    assert set(public) == {
        "provider",
        "snapshot_id",
        "observed_at_utc",
        "complete",
        "refresh_cache",
        "account_fingerprint",
        "environment",
        "market",
    }
    assert snapshot.snapshot_input["internal_sentinel"] == (
        "must-not-cross-public-boundary"
    )


def test_position_convergence_matches_exact_identity_and_quantity() -> None:
    dataset, state = _position_dataset(snapshot=_snapshot())
    assert dataset["status"] == "trusted"
    assert dataset["checks"][1]["reason_code"] == "POSITIONS_RECONCILED"
    assert state["position_mismatches"] == {}


def test_position_divergence_is_transient_then_persistent_without_rewrite() -> None:
    first = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    dataset, state = _position_dataset(snapshot=_snapshot(qty=2), now=first)
    assert dataset["status"] == "partial"
    assert dataset["checks"][1]["reason_code"] == "POSITION_DIVERGENCE_TRANSIENT"
    assert state["position_mismatches"]["us:lx"]["next_recheck_at_utc"] == "2026-07-13T10:01:00Z"

    dataset, _state = _position_dataset(
        snapshot=replace(_snapshot(qty=2), observed_at_utc="2026-07-13T10:05:01Z"),
        observed_at_utc="2026-07-13T10:05:01Z",
        now=first + timedelta(seconds=301),
        control_state=state,
    )
    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] == "POSITION_DIVERGENCE_PERSISTENT"
    assert "close_advice" in dataset["blocked_consumers"]


def test_position_identity_errors_report_local_and_opend_sources() -> None:
    local = _local_lot()
    local["fields"].pop("multiplier")
    snapshot = _snapshot()
    snapshot.rows[0].pop("options_per_contract")
    hk_local = _local_lot()
    hk_local["record_id"] = "lot-hk"
    hk_local["fields"]["symbol"] = "0700.HK"
    hk_local["fields"].pop("multiplier")
    snapshot.rows.append(
        {
            "code": "HK.12345",
            "qty": 1,
            "position_side": "SHORT",
            "sec_type": "DRVT",
        }
    )
    dataset, _state = _position_dataset(
        snapshot=snapshot, local_lots=[local, hk_local]
    )

    convergence = dataset["checks"][1]
    assert dataset["status"] == "unavailable"
    assert convergence["reason_code"] == "POSITION_IDENTITY_INCOMPLETE"
    assert convergence["observed"] == {
        "normalization_error_count": 2,
        "local_normalization_error_count": 1,
        "opend_normalization_error_count": 1,
    }


def test_position_market_filter_keeps_unknown_market_identity_errors() -> None:
    local = _local_lot()
    local["fields"]["symbol"] = ""
    snapshot = _snapshot()
    snapshot.rows[0]["code"] = ""
    dataset, _state = _position_dataset(snapshot=snapshot, local_lots=[local])

    convergence = dataset["checks"][1]
    assert dataset["status"] == "unavailable"
    assert convergence["observed"] == {
        "normalization_error_count": 2,
        "local_normalization_error_count": 1,
        "opend_normalization_error_count": 1,
    }


def test_zero_quantity_opend_row_does_not_require_contract_identity() -> None:
    normalized, errors = normalize_opend_positions(
        [
            {
                "code": "HK.TCH260731P440000",
                "qty": 0,
                "position_side": "SHORT",
            }
        ],
        market="hk",
    )

    assert normalized == {}
    assert errors == []


def test_opend_multiplier_uses_first_positive_authoritative_field() -> None:
    normalized, errors = normalize_opend_positions(
        [
            {
                "code": "HK.POP260828P145000",
                "qty": -1,
                "position_side": "SHORT",
                "options_per_contract": None,
                "option_contract_multiplier": 200,
            }
        ],
        market="hk",
    )

    assert normalized == {"9992.HK|put|2026-08-28|145|200": -1}
    assert errors == []


def test_opend_current_terms_override_option_code_terms() -> None:
    normalized, errors = normalize_opend_positions(
        [
            {
                "code": "US.NVDA260717P100000",
                "stock_owner": "US.NVDA",
                "option_type": "PUT",
                "strike_time": "2026-07-17",
                "option_strike_price": 99.5,
                "qty": -1,
                "position_side": "SHORT",
                "options_per_contract": 101,
            }
        ],
        market="us",
    )

    assert normalized == {"NVDA|put|2026-07-17|99.5|101": -1}
    assert errors == []


def test_position_contract_terms_drift_blocks_consumers_immediately() -> None:
    snapshot = _snapshot()
    snapshot.rows[0].update(
        {
            "stock_owner": "US.NVDA",
            "option_type": "PUT",
            "strike_time": "2026-07-17",
            "option_strike_price": 99.5,
            "options_per_contract": 101,
        }
    )

    dataset, state = _position_dataset(snapshot=snapshot)

    convergence = dataset["checks"][1]
    assert dataset["status"] == "untrusted"
    assert set(dataset["blocked_consumers"]) == {
        "option_position_report",
        "lifecycle",
        "close_advice",
    }
    assert convergence["reason_code"] == "POSITION_CONTRACT_TERMS_DRIFT"
    assert convergence["observed"]["contract_terms_drifts"] == [
        {
            "symbol": "NVDA",
            "option_type": "put",
            "expiration": "2026-07-17",
            "quantity": "-1",
            "local_contracts": "100@100:-1",
            "opend_contracts": "99.5@101:-1",
            "broker_code": "US.NVDA260717P100000",
            "mapping": "code_lineage",
        }
    ]
    assert state["position_mismatches"]["us:lx"]["kind"] == (
        "contract_terms_drift"
    )


def test_multi_strike_contract_terms_drift_uses_each_broker_code_lineage() -> None:
    second_lot = _local_lot(contracts=2)
    second_lot["record_id"] = "lot-nvda-110"
    second_lot["fields"]["strike"] = 110
    snapshot = _snapshot()
    snapshot.rows[0].update(
        {
            "stock_owner": "US.NVDA",
            "option_type": "PUT",
            "strike_time": "2026-07-17",
            "option_strike_price": 99.5,
        }
    )
    snapshot.rows.append(
        {
            "code": "US.NVDA260717P110000",
            "stock_owner": "US.NVDA",
            "option_type": "PUT",
            "strike_time": "2026-07-17",
            "option_strike_price": 109.5,
            "qty": 2,
            "position_side": "SHORT",
            "options_per_contract": 100,
            "sec_type": "DRVT",
        }
    )

    dataset, _state = _position_dataset(
        snapshot=snapshot, local_lots=[_local_lot(), second_lot]
    )

    convergence = dataset["checks"][1]
    assert dataset["status"] == "untrusted"
    assert convergence["reason_code"] == "POSITION_CONTRACT_TERMS_DRIFT"
    assert convergence["observed"]["contract_terms_drifts"] == [
        {
            "symbol": "NVDA",
            "option_type": "put",
            "expiration": "2026-07-17",
            "quantity": "-1",
            "local_contracts": "100@100:-1",
            "opend_contracts": "99.5@100:-1",
            "broker_code": "US.NVDA260717P100000",
            "mapping": "code_lineage",
        },
        {
            "symbol": "NVDA",
            "option_type": "put",
            "expiration": "2026-07-17",
            "quantity": "-2",
            "local_contracts": "110@100:-2",
            "opend_contracts": "109.5@100:-2",
            "broker_code": "US.NVDA260717P110000",
            "mapping": "code_lineage",
        },
    ]


def test_same_quantity_close_and_open_is_not_classified_as_contract_terms_drift() -> None:
    snapshot = _snapshot()
    snapshot.rows[0]["code"] = "US.NVDA260717P090000"

    dataset, _state = _position_dataset(snapshot=snapshot)

    assert dataset["status"] == "partial"
    assert dataset["checks"][1]["reason_code"] == (
        "POSITION_DIVERGENCE_TRANSIENT"
    )


def _pending_lifecycle_case(*, contracts: int = 1) -> tuple[dict, dict]:
    case = {
        "case_id": "case-nvda",
        "account": "lx",
        "market": "US",
        "status": "waiting_settlement_evidence",
        "symbol": "NVDA",
        "option_type": "put",
        "position_side": "short",
        "strike": 100,
        "multiplier": 100,
        "expiration_ymd": "2026-07-17",
    }
    read_model = {
        "pending_until_ms": int(
            datetime(2026, 7, 13, 11, tzinfo=timezone.utc).timestamp()
            * 1000
        ),
        "remaining_contracts_by_lot": {"lot-nvda": contracts},
    }
    return case, read_model


def test_position_lifecycle_exact_coverage_is_partial_but_non_blocking() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case()
    read_model["timing_policy_hash"] = "2" * 64
    dataset, state = _position_dataset(
        snapshot=_snapshot(qty=0),
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
        day_end_strict=True,
    )

    convergence = dataset["checks"][1]
    assert dataset["status"] == "partial"
    assert dataset["blocked_consumers"] == []
    assert convergence["reason_code"] == "POSITIONS_PENDING_LIFECYCLE"
    assert convergence["observed"] == {
        "mismatch_count": 0,
        "observed_mismatch_count": 1,
        "expected_lifecycle_pending_count": 1,
    }
    assert state["position_mismatches"] == {}


def test_position_lifecycle_unbound_review_wait_does_not_cover_mismatch() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case()
    dataset, _state = _position_dataset(
        snapshot=_snapshot(qty=0),
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
        day_end_strict=True,
    )

    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] != "POSITIONS_PENDING_LIFECYCLE"
    assert dataset["checks"][1]["observed"]["mismatch_count"] == 1


def test_contract_terms_drift_precedes_active_lifecycle_coverage() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case()
    snapshot = _snapshot()
    snapshot.rows[0].update(
        {
            "stock_owner": "US.NVDA",
            "option_type": "PUT",
            "strike_time": "2026-07-17",
            "option_strike_price": 99.5,
        }
    )

    dataset, _state = _position_dataset(
        snapshot=snapshot,
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
    )

    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] == (
        "POSITION_CONTRACT_TERMS_DRIFT"
    )
    assert "close_advice" in dataset["blocked_consumers"]


def test_position_mismatch_fails_closed_when_coherent_lifecycle_read_is_unavailable() -> None:
    dataset, state = _position_dataset(
        snapshot=_snapshot(qty=0),
        lifecycle_coherent_read_available=False,
        day_end_strict=True,
    )

    convergence = dataset["checks"][1]
    assert dataset["status"] == "unavailable"
    assert convergence["status"] == "unknown"
    assert convergence["reason_code"] == (
        "POSITION_LIFECYCLE_COHERENT_READ_UNAVAILABLE"
    )
    assert state["position_mismatches"] == {}


def test_position_lifecycle_partial_quantity_does_not_hide_divergence() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case(contracts=1)
    read_model["timing_policy_hash"] = "2" * 64
    dataset, _state = _position_dataset(
        snapshot=_snapshot(qty=0),
        local_lots=[_local_lot(contracts=2)],
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
        day_end_strict=True,
    )

    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] == (
        "POSITION_DIVERGENCE_PERSISTENT"
    )


def test_position_lifecycle_overdue_case_does_not_hide_divergence() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case()
    read_model["timing_policy_hash"] = "2" * 64
    read_model["pending_until_ms"] = int(
        datetime(2026, 7, 13, 9, tzinfo=timezone.utc).timestamp() * 1000
    )
    dataset, _state = _position_dataset(
        snapshot=_snapshot(qty=0),
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
        day_end_strict=True,
    )

    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] == (
        "POSITION_DIVERGENCE_PERSISTENT"
    )


def test_position_lifecycle_conflict_does_not_hide_divergence() -> None:
    lifecycle_case, read_model = _pending_lifecycle_case()
    read_model["timing_policy_hash"] = "2" * 64
    read_model["lifecycle_state"] = "conflict"
    dataset, _state = _position_dataset(
        snapshot=_snapshot(qty=0),
        lifecycle_cases=[lifecycle_case],
        lifecycle_read_models_by_case={"case-nvda": read_model},
        day_end_strict=True,
    )

    assert dataset["status"] == "untrusted"
    assert dataset["checks"][1]["reason_code"] == (
        "POSITION_DIVERGENCE_PERSISTENT"
    )


def _open_event(*, event_id: str, deal_id: str, strike: float = 100) -> dict:
    return TradeEvent(
        event_id=event_id,
        event_type="open",
        event_time_ms=1_700_000_000_000,
        contract_key=ContractKey.from_values(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=strike,
            expiration_ymd="2026-07-17",
                ),
        contracts=1,
        price=1,
        currency="USD",
        source="futu",
        multiplier=100,
        lot_id=f"lot-{event_id}",
        # §9.2 step 3: the contract key no longer carries the position side, so the
        # event must declare the trade side the lot direction is derived from.
        raw_payload={"deal_id": deal_id, "side": "sell"},
    ).to_dict()


def test_full_replay_mismatch_blocks_position_consumers() -> None:
    datasets = build_ledger_datasets(
        repo=_LedgerRepo([_open_event(event_id="event-1", deal_id="deal-1")], []),
        accounts=["lx"],
        market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )
    assert datasets[0]["status"] == "untrusted"
    assert datasets[0]["checks"][0]["reason_code"] == "LEDGER_REPLAY_MISMATCH"
    assert "close_advice" in datasets[0]["blocked_consumers"]


def _void_event(*, event_id: str, target_event_id: str) -> dict:
    return TradeEvent(
        multiplier=100,
        event_id=event_id,
        event_type="void",
        event_time_ms=1_700_000_001_000,
        contract_key=ContractKey.from_values(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=100,
            expiration_ymd="2026-07-17",
        ),
        contracts=0,
        price=0,
        currency="USD",
        source="futu",
        target_event_id=target_event_id,
    ).to_dict()


def test_vacuous_replay_guard_fails_an_active_open_that_materializes_nothing() -> None:
    """The G-M3 guard's failing path: an active ``open`` with evidence on neither side.

    ``open`` is the only lot-materializing event type, so an account whose active
    events include one must leave evidence on at least one side of the comparison.
    Here the open's contract key cannot produce a lot at all -- the projector
    reports a projection error and builds nothing -- and the materialized side is
    empty too, so the comparison is a 0/0 that must not read as a match.

    The two mutations this pair of tests holds, which no single one of them holds
    alone: dropping the guard leg entirely (``vacuous_comparison = False``) turns
    this verdict into ``LEDGER_REPLAY_MISMATCH`` and reddens *this* test, while
    keeping the leg but dropping its two ``not ...`` conditions reddens
    ``test_full_replay_mismatch_blocks_position_consumers`` (:581) instead, which
    asserts the mismatch verdict for an account whose open does materialize a lot.
    """
    malformed_open = _open_event(event_id="event-1", deal_id="deal-1")
    malformed_open["contract_key"].pop("option_type")
    datasets = build_ledger_datasets(
        repo=_LedgerRepo([malformed_open], []),
        accounts=["lx"],
        market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )
    dataset = datasets[0]
    check = dataset["checks"][0]
    assert check["status"] == "fail"
    assert check["reason_code"] == "LEDGER_REPLAY_EMPTY"
    assert check["observed"]["summary"] == {"projection_error": 1}
    assert "close_advice" in dataset["blocked_consumers"]


def test_void_cleared_account_is_not_a_vacuous_replay_failure() -> None:
    datasets = build_ledger_datasets(
        repo=_LedgerRepo(
            [
                _open_event(event_id="event-1", deal_id="deal-1"),
                _void_event(event_id="event-2", target_event_id="event-1"),
            ],
            [],
        ),
        accounts=["lx"],
        market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )
    assert datasets[0]["status"] == "trusted"
    assert datasets[0]["checks"][0]["status"] == "pass"
    assert datasets[0]["checks"][0]["reason_code"] == "LEDGER_REPLAY_MATCHED"


def test_non_lot_materializing_events_alone_do_not_fail_the_replay_check() -> None:
    """``open`` is the only lot-materializing event type.

    An account whose active events are only closes/adjustments/verifications
    compares empty-vs-empty legitimately: those types edit or observe a lot an
    open must have created. The vacuous guard must key off active opens, not
    every active event, or it blocks position consumers for such accounts.
    """
    datasets = build_ledger_datasets(
        repo=_LedgerRepo(
            [
                TradeEvent(
                    multiplier=100,
                    event_id="event-verify-1",
                    event_type="verification",
                    event_time_ms=1_700_000_000_000,
                    contract_key=ContractKey.from_values(
                        broker="富途",
                        account="lx",
                        underlying_symbol="NVDA",
                        option_type="put",
                        strike=100,
                        expiration_ymd="2026-07-17",
                    ),
                    contracts=0,
                    price=0,
                    currency="USD",
                    source="futu",
                    lot_id="lot-1",
                    raw_payload={"deal_id": "deal-1"},
                ).to_dict(),
            ],
            [],
        ),
        accounts=["lx"],
        market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )
    # OM-LED-002 has its own verdict for a lone verification event; the replay
    # check under test here must not be the one failing it.
    replay = _replay_check(datasets[0])
    assert replay["status"] == "pass"
    assert replay["reason_code"] == "LEDGER_REPLAY_MATCHED"


def _replay_check(dataset: dict) -> dict:
    return next(item for item in dataset["checks"] if item["check_id"] == "OM-LED-001")


def test_duplicate_broker_identity_with_economic_conflict_is_blocking() -> None:
    events = [
        _open_event(event_id="event-1", deal_id="same-deal", strike=100),
        _open_event(event_id="event-2", deal_id="same-deal", strike=101),
    ]
    datasets = build_ledger_datasets(
        repo=_LedgerRepo(events, []),
        accounts=["lx"],
        market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )
    conflict = datasets[0]["checks"][1]
    assert conflict["status"] == "fail"
    assert conflict["observed"]["economic_conflict_count"] == 1


def test_lifecycle_deadline_handles_friday_weekend_and_holiday() -> None:
    expiration = date(2026, 7, 3)
    trading_days = [date(2026, 7, 7), date(2026, 7, 8)]
    first_deep = datetime(2026, 7, 7, 13, tzinfo=timezone.utc)
    assert lifecycle_deadline(
        expiration=expiration,
        trading_days=trading_days,
        first_deep_reconcile_at=first_deep,
    ) == datetime(2026, 7, 7, 15, tzinfo=timezone.utc)



def test_lifecycle_quality_does_not_use_unbound_review_wait_as_deadline() -> None:
    case = {
        "case_id": "unbound-us",
        "account": "lx",
        "market": "US",
        "symbol": "NVDA",
        "status": "waiting_settlement_evidence",
    }
    review_until_ms = int(datetime(2026, 7, 7, tzinfo=timezone.utc).timestamp() * 1000)
    for now_ms in (review_until_ms - 1, review_until_ms + 1):
        now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        datasets = build_lifecycle_datasets(
            cases=[case],
            evidence_rows=[],
            account="lx",
            market="us",
            observed_at_utc=now.isoformat(),
            now=now,
            trading_days=[],
            first_deep_by_case={},
            read_models_by_case={
                "unbound-us": {
                    "pending_until_ms": review_until_ms,
                    "timing_policy_hash": None,
                }
            },
        )
        assert datasets[0]["status"] == "unavailable"
        assert datasets[0]["checks"][0]["reason_code"] == "LIFECYCLE_DEADLINE_UNAVAILABLE"


def test_regression_eleven_overdue_lifecycle_cases_are_classified_stale() -> None:
    now = datetime(2026, 7, 8, 16, tzinfo=timezone.utc)
    cases = [
        {
            "case_id": f"stale-{index:02d}",
            "account": "lx",
            "symbol": "NVDA",
            "expiration_ymd": "2026-07-03",
            "status": "waiting_settlement_evidence",
        }
        for index in range(1, 12)
    ]
    first_deep = {item["case_id"]: "2026-07-07T13:00:00Z" for item in cases}
    datasets = build_lifecycle_datasets(
        cases=cases,
        evidence_rows=[],
        account="lx",
        market="us",
        observed_at_utc="2026-07-08T16:00:00Z",
        now=now,
        trading_days=[date(2026, 7, 7), date(2026, 7, 8)],
        first_deep_by_case=first_deep,
        timing_policies_by_case={
            item["case_id"]: {
                "settlement_deadline_ms": int(
                    datetime(
                        2026,
                        7,
                        7,
                        15,
                        tzinfo=timezone.utc,
                    ).timestamp()
                    * 1000
                )
            }
            for item in cases
        },
    )
    assert len(datasets) == 11
    assert {item["status"] for item in datasets} == {"untrusted"}
    assert {item["checks"][0]["reason_code"] for item in datasets} == {
        "LIFECYCLE_EVIDENCE_OVERDUE"
    }


def test_lifecycle_external_adjustment_and_legacy_gap_are_separate() -> None:
    now = datetime(2026, 7, 8, 16, tzinfo=timezone.utc)
    datasets = build_lifecycle_datasets(
        cases=[
            {
                "case_id": "external",
                "account": "lx",
                "symbol": "NVDA",
                "expiration_ymd": "2026-07-03",
                "status": "external_adjustment_pending_review",
            },
            {
                "case_id": "legacy",
                "account": "lx",
                "symbol": "NVDA",
                "expiration_ymd": "2025-01-01",
                "status": "pending",
                "legacy_evidence_gap": True,
            },
        ],
        evidence_rows=[],
        account="lx",
        market="us",
        observed_at_utc="2026-07-08T16:00:00Z",
        now=now,
        trading_days=[date(2026, 7, 7)],
        first_deep_by_case={},
    )
    by_case = {item["scope"]["lifecycle_case_id"]: item for item in datasets}
    assert by_case["external"]["status"] == "unavailable"
    assert by_case["external"]["checks"][0]["check_id"] == "OM-LCY-002"
    assert by_case["legacy"]["dataset_id"] == "om.lifecycle_history"
    assert by_case["legacy"]["checks"][0]["check_id"] == "OM-LCY-003"


def test_lifecycle_excludes_superseded_and_other_market_cases() -> None:
    now = datetime(2026, 7, 8, 16, tzinfo=timezone.utc)
    datasets = build_lifecycle_datasets(
        cases=[
            {
                "case_id": "superseded-us",
                "account": "lx",
                "market": "US",
                "symbol": "NVDA",
                "status": "superseded",
            },
            {
                "case_id": "pending-hk",
                "account": "lx",
                "market": "HK",
                "symbol": "0700.HK",
                "status": "waiting_settlement_evidence",
            },
            {
                "case_id": "pending-us",
                "account": "lx",
                "market": "US",
                "symbol": "NVDA",
                "status": "waiting_settlement_evidence",
            },
        ],
        evidence_rows=[],
        account="lx",
        market="us",
        observed_at_utc="2026-07-08T16:00:00Z",
        now=now,
        trading_days=[],
        first_deep_by_case={},
    )

    assert [item["scope"]["lifecycle_case_id"] for item in datasets] == ["pending-us"]


@pytest.mark.parametrize("close_target", [False, True], ids=["waiting", "quantity-conflict"])
@pytest.mark.parametrize("offset_ms", [-1, 0, 1], ids=["before-deadline", "at-deadline", "after-deadline"])
def test_current_quantity_conflict_blocks_quality_consumers_before_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_target: bool, offset_ms: int,
) -> None:
    repo, case_ids, deadline_ms = current_projection_tests._current_quantity_conflict_repo(
        tmp_path, monkeypatch, close_target=close_target,
    )
    consumers = ["close_advice", "lifecycle_report", "option_performance"]
    now_ms = deadline_ms + offset_ms
    for account in case_ids:
        current = current_projection_tests.ledger_api.read_current_decision_projection(
            repo, account=account, now_ms=now_ms,
        )
        assert current["status"] == "trusted"
        dataset = build_current_lifecycle_quality_dataset(
            current_quality=current["lifecycle_quality"], projection_status=current["status"],
            projection_reason=current["reason"], account=account, market="us",
            observed_at_utc=datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat(),
        )
        blocked = close_target and account == "lx" or offset_ms > 0
        assert dataset["status"] == ("untrusted" if blocked else "partial")
        assert dataset["blocked_consumers"] == (consumers if blocked else [])
        assert dataset["usable_for"] == ([] if blocked else consumers)
        assert dataset["checks"][0]["status"] == ("fail" if blocked else "pass")


@pytest.mark.parametrize("needs_review", [False, True])
@pytest.mark.parametrize("legacy_gap", [False, True])
def test_current_quality_conflict_blocks_all_consumers_without_mutating_stored_fact(
    needs_review: bool, legacy_gap: bool,
) -> None:
    fact = current_projection_tests._case_fact(
        status="needs_review" if needs_review else "pending",
        reason_state="needs_review" if needs_review else "not_started",
        legacy_evidence_gap=legacy_gap,
    )
    current = current_projection_tests.derive_lifecycle_case_current_view(
        fact, current_position_lots=[], now_ms=1_500,
    )
    assert current["lifecycle_state"] == "conflict"
    assert "target_lot_quantity_drift" in current["lifecycle_reason_codes"]
    quality = current_projection_tests.build_lifecycle_quality_fact(
        account="lx", all_case_facts=[fact], operational_case_facts=[fact],
    )
    stored = deepcopy(quality)
    view = derive_lifecycle_quality_view(
        quality, now_ms=1_500, current_case_views={fact["case_id"]: current},
    )
    consumers = ["close_advice", "lifecycle_report", "option_performance"]
    detail = view["operational_cases"][0]
    assert detail["reason_state"] == current["reason_state"]
    assert detail["dataset_status"] == "untrusted"
    assert detail["blocked_consumers"] == consumers
    assert view["aggregate_by_market"][0]["blocked_consumer_counts"] == {name: 1 for name in consumers}
    assert quality == stored
    offline = derive_lifecycle_quality_view(quality, now_ms=1_500)
    assert offline["operational_cases"][0]["dataset_status"] == ("untrusted" if legacy_gap else "partial")
    assert offline["operational_cases"][0]["blocked_consumers"] == (["option_performance"] if legacy_gap else [])


def _lifecycle_quality_fact(aggregates: list[dict], details: list[dict]) -> dict:
    return {
        "schema_version": "current_lifecycle_quality.v1",
        "account": "lx",
        "aggregate_by_market": aggregates,
        "operational_cases": details,
        "aggregate_fingerprint": canonical_sha256(aggregates),
        "detail_fingerprint": canonical_sha256(details),
    }


def _lifecycle_shadow_inputs(
    case_id: str,
    *,
    status: str,
    reason_state: str,
    pending_until_ms: int,
    timing_policy_hash: str | None,
    settlement_deadline_ms: int | None,
) -> tuple[dict, dict, dict]:
    case = {
        "case_id": case_id,
        "account": "lx",
        "market": "US",
        "symbol": "NVDA",
        "status": status,
    }
    read_model = {
        "pending_until_ms": pending_until_ms,
        "reason_state": reason_state,
        "timing_policy_hash": timing_policy_hash,
    }
    aggregates = [{
        "market": "US",
        "total_case_count": 1,
        "status_counts": {status: 1},
        "trust_class_counts": {"trusted": 1},
    }]
    details = [{
        "case_id": case_id,
        "market": "US",
        "status": status,
        "trust_class": "trusted",
        "evidence_count": 0,
        "settlement_deadline_ms": settlement_deadline_ms,
        "reason_state": reason_state,
        "timing_policy_hash": timing_policy_hash,
    }]
    return case, read_model, _lifecycle_quality_fact(aggregates, details)


def test_lifecycle_quality_shadow_matches_without_timing_policy() -> None:
    deadline_ms = 1_800_000
    now_ms = deadline_ms + 1
    now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    case, read_model, current_quality = _lifecycle_shadow_inputs(
        "unbound-us",
        status="waiting_settlement_evidence",
        reason_state="cause_pending",
        pending_until_ms=deadline_ms,
        timing_policy_hash=None,
        settlement_deadline_ms=None,
    )
    legacy = build_lifecycle_datasets(
        cases=[case],
        evidence_rows=[],
        account="lx",
        market="us",
        observed_at_utc=now.isoformat(),
        now=now,
        trading_days=[],
        first_deep_by_case={},
        read_models_by_case={"unbound-us": read_model},
    )
    summary, comparison = build_lifecycle_quality_migration_summary(
        legacy_datasets=legacy,
        current_quality=derive_lifecycle_quality_view(current_quality, now_ms=now_ms),
        account="lx",
        market="us",
        observed_at_utc=now.isoformat(),
        now_ms=now_ms,
        case_status_by_id={"unbound-us": "waiting_settlement_evidence"},
        read_models_by_case={"unbound-us": read_model},
    )

    assert comparison["status"] == "matched"
    assert summary["status"] == "unavailable"
    assert summary["extensions"]["operational_cases"][0]["settlement_deadline_ms"] is None


def test_lifecycle_quality_shadow_matches_both_sides_of_deadline() -> None:
    deadline_ms = 1_800_000
    case, read_model, current_quality = _lifecycle_shadow_inputs(
        "pending-us",
        status="waiting_settlement_evidence",
        reason_state="cause_pending",
        pending_until_ms=deadline_ms,
        timing_policy_hash="a" * 64,
        settlement_deadline_ms=deadline_ms,
    )

    for now_ms, expected_status in (
        (deadline_ms, "partial"),
        (deadline_ms + 1, "untrusted"),
    ):
        now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        legacy = build_lifecycle_datasets(
            cases=[case],
            evidence_rows=[],
            account="lx",
            market="us",
            observed_at_utc=now.isoformat(),
            now=now,
            trading_days=[],
            first_deep_by_case={},
            read_models_by_case={"pending-us": read_model},
        )
        frozen_legacy = deepcopy(legacy)
        summary, comparison = build_lifecycle_quality_migration_summary(
            legacy_datasets=legacy,
            current_quality=derive_lifecycle_quality_view(
                current_quality,
                now_ms=now_ms,
            ),
            account="lx",
            market="us",
            observed_at_utc=now.isoformat(),
            now_ms=now_ms,
            case_status_by_id={
                "pending-us": "waiting_settlement_evidence"
            },
            read_models_by_case={"pending-us": read_model},
        )

        assert legacy == frozen_legacy
        assert comparison["status"] == "matched"
        assert comparison["mismatch_samples"] == []
        assert summary["status"] == expected_status
        assert len(summary["extensions"]["operational_cases"]) == 1

    mismatched = deepcopy(current_quality)
    mismatched["operational_cases"][0]["evidence_count"] = 1
    mismatched["detail_fingerprint"] = canonical_sha256(
        mismatched["operational_cases"]
    )
    summary, comparison = build_lifecycle_quality_migration_summary(
        legacy_datasets=legacy,
        current_quality=derive_lifecycle_quality_view(
            mismatched,
            now_ms=now_ms,
        ),
        account="lx",
        market="us",
        observed_at_utc=now.isoformat(),
        now_ms=now_ms,
        case_status_by_id={"pending-us": "waiting_settlement_evidence"},
        read_models_by_case={"pending-us": read_model},
    )
    assert comparison["status"] == "mismatch"
    assert len(comparison["mismatch_samples"]) <= 10
    assert summary["status"] == "unavailable"


def test_lifecycle_quality_shadow_keeps_terminal_aggregate_counts() -> None:
    now_ms = 1_800_000
    now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    cases = [
        {
            "case_id": "terminal-trusted",
            "account": "lx",
            "market": "US",
            "symbol": "NVDA",
            "status": "ledger_written",
        },
        {
            "case_id": "terminal-legacy",
            "account": "lx",
            "market": "HK",
            "symbol": "0700.HK",
            "status": "ledger_written",
            "legacy_evidence_gap": True,
        },
        {
            "case_id": "terminal-external",
            "account": "lx",
            "market": "US",
            "symbol": "NVDA",
            "status": "ledger_written",
            "decision_type": "external_adjustment",
        },
    ]
    aggregates = [
        {
            "market": "HK",
            "total_case_count": 1,
            "status_counts": {"ledger_written": 1},
            "trust_class_counts": {"legacy_gap": 1},
        },
        {
            "market": "US",
            "total_case_count": 2,
            "status_counts": {"ledger_written": 2},
            "trust_class_counts": {
                "external_review": 1,
                "trusted": 1,
            },
        }
    ]
    current_quality = _lifecycle_quality_fact(aggregates, [])
    current_view = derive_lifecycle_quality_view(
        current_quality,
        now_ms=now_ms,
    )
    expected = {
        "hk": (
            {"untrusted": 1},
            {"option_performance": 1},
        ),
        "us": (
            {"trusted": 1, "unavailable": 1},
            {
                "close_advice": 1,
                "lifecycle_report": 1,
                "option_performance": 1,
            },
        ),
    }
    for market, (status_counts, blocked_counts) in expected.items():
        legacy = build_lifecycle_datasets(
            cases=cases,
            evidence_rows=[],
            account="lx",
            market=market,
            observed_at_utc=now.isoformat(),
            now=now,
            trading_days=[],
            first_deep_by_case={},
        )
        summary, comparison = build_lifecycle_quality_migration_summary(
            legacy_datasets=legacy,
            current_quality=current_view,
            account="lx",
            market=market,
            observed_at_utc=now.isoformat(),
            now_ms=now_ms,
            case_status_by_id={
                item["case_id"]: "ledger_written" for item in cases
            },
            read_models_by_case={},
        )

        aggregate = summary["extensions"]["aggregate"]
        assert comparison["status"] == "matched"
        assert aggregate["dataset_status_counts"] == status_counts
        assert aggregate["blocked_consumer_counts"] == blocked_counts
        assert summary["extensions"]["operational_cases"] == []


def test_lifecycle_quality_conflict_never_gets_deadline_grace() -> None:
    deadline_ms = 1_800_000
    case, read_model, current_quality = _lifecycle_shadow_inputs(
        "conflict-us",
        status="conflict",
        reason_state="conflict",
        pending_until_ms=deadline_ms,
        timing_policy_hash="a" * 64,
        settlement_deadline_ms=deadline_ms,
    )

    for now_ms in (deadline_ms - 1, deadline_ms, deadline_ms + 1):
        now = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
        legacy = build_lifecycle_datasets(
            cases=[case],
            evidence_rows=[],
            account="lx",
            market="us",
            observed_at_utc=now.isoformat(),
            now=now,
            trading_days=[],
            first_deep_by_case={},
            read_models_by_case={"conflict-us": read_model},
        )
        summary, comparison = build_lifecycle_quality_migration_summary(
            legacy_datasets=legacy,
            current_quality=derive_lifecycle_quality_view(
                current_quality,
                now_ms=now_ms,
            ),
            account="lx",
            market="us",
            observed_at_utc=now.isoformat(),
            now_ms=now_ms,
            case_status_by_id={"conflict-us": "conflict"},
            read_models_by_case={"conflict-us": read_model},
        )

        assert comparison["status"] == "matched"
        assert summary["status"] == "untrusted"
        assert summary["blocked_consumers"] == [
            "close_advice",
            "lifecycle_report",
            "option_performance",
        ]


def _runtime_checks(services: list[dict], **overrides: object) -> list[dict]:
    # Shared preamble of the runtime service/timer fixtures.
    return build_runtime_checks(
        **{
            "runtime_statuses": [
                {
                    "service_profile": {
                        "loaded": True,
                        "status_checked": True,
                        "services": services,
                    },
                    "trade_intake": {"enabled": False},
                }
            ],
            "observed_at_utc": "2026-07-13T10:00:00Z",
            "now": datetime(2026, 7, 13, 10, tzinfo=timezone.utc),
            **overrides,
        }
    )


def _listener_runtime(sources: list[dict], *, enabled: bool = True, market: str = "us") -> dict:
    return {
        "config": {"config_key": market},
        "service_profile": {"services": [
            {"name": "synthetic.service", "status": "ok"},
            {"name": "synthetic.timer", "status": "ok"},
        ]},
        "tick_health": {"status": "ok", "market": market},
        "trade_intake": {"enabled": enabled, "sources": sources},
    }


def _listener_source(label: str, *, heartbeat: str | None, enabled: bool = True,
                     account: str = "reviewer", source: str = "synthetic") -> dict:
    return {"id": source, "account": account, "enabled": enabled,
            "summary": {"listener_status": label, "last_heartbeat_utc": heartbeat,
                        "attribution_observations": [{"account": account, "market": "us",
                            "status": "ok", "observed_at_utc": "2026-07-13T10:00:00+00:00"}]}}


@pytest.mark.parametrize("intake", [
    None, [], False, {}, {"enabled": None}, {"enabled": 0}, {"enabled": 1},
    {"enabled": "false"}, {"enabled": []},
    *[{"enabled": enabled, "config_error": error}
      for enabled in (False, True) for error in ("invalid config", "", None)],
])
@pytest.mark.parametrize("companion", [None, False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_intake_runtime_evidence_unavailable_is_not_disable(
    intake: object, companion: bool | None, reverse: bool,
) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    unavailable = {"config": {"config_key": "hk"}, "trade_intake": intake}
    runtimes = [unavailable]
    if companion is not None:
        runtimes.append(_listener_runtime([
            _listener_source("listening", heartbeat=now.isoformat()),
        ], enabled=companion))
    if reverse:
        runtimes.reverse()
    datasets = build_trade_intake_datasets(
        runtime_statuses=runtimes, accounts=["alpha", "beta"], market="hk",
        repo_root=Path("."), observed_at_utc=now.isoformat(), now=now,
    )
    assert [row["scope"]["account"] for row in datasets] == ["alpha", "beta"]
    for row in datasets:
        assert row["scope"]["market"] == "hk"
        assert row["status"] == "unavailable"
        assert row["required_evidence_complete"] is False
        assert row["usable_for"] == []
        assert row["blocked_consumers"] == ["close_advice", "lifecycle", "option_position_report"]
        assert row["blocked_by"] == ["OM-INT-001", "OM-INT-002", "OM-INT-003"]
        assert row["reason_codes"] == ["TRADE_INTAKE_RUNTIME_UNAVAILABLE"]
        assert row["evidence_refs"] == []
        for check in row["checks"]:
            assert (check["status"], check["reason_code"]) == ("unknown", "TRADE_INTAKE_RUNTIME_UNAVAILABLE")
            assert "observed" not in check
    checks = build_runtime_checks(runtime_statuses=runtimes, observed_at_utc=now.isoformat(), now=now)
    listeners = [row for row in checks if row["check_id"] == "RT-OM-002"]
    missing = [row for row in listeners if row["reason_code"] == "LISTENER_RUNTIME_UNAVAILABLE"]
    assert len(missing) == 1
    assert missing[0]["scope"] == {"market": "hk", "source": "trade-intake"}
    assert missing[0]["status"] == "unknown"
    assert all(row["reason_code"] != "LISTENER_NOT_APPLICABLE" for row in listeners)
    assert sum(row["reason_code"] == "LISTENER_HEARTBEAT_FRESH" for row in listeners) == int(companion is True)


@pytest.mark.parametrize("runtimes", [[], [{}]])
def test_intake_runtime_evidence_absent_scopes_are_unknown(runtimes: list[dict]) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    rows = build_trade_intake_datasets(
        runtime_statuses=runtimes, accounts=["alpha"], market="us",
        repo_root=Path("."), observed_at_utc=now.isoformat(), now=now,
    )
    assert rows[0]["status"] == "unavailable"
    checks = build_runtime_checks(runtime_statuses=runtimes, observed_at_utc=now.isoformat(), now=now)
    listener = next(row for row in checks if row["check_id"] == "RT-OM-002")
    assert (listener["status"], listener["scope"]) == ("unknown", {"source": "trade-intake"})


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("failed_market", ["us", "hk"])
def test_intake_runtime_evidence_errors_only_affect_listener(
    enabled: bool, failed_market: str,
) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    runtime = _listener_runtime([
        _listener_source("once", heartbeat=now.isoformat()),
    ], enabled=enabled, market="hk" if failed_market == "us" else "us")
    kwargs = {"runtime_statuses": [runtime], "observed_at_utc": now.isoformat(), "now": now}
    before = build_runtime_checks(**kwargs)
    after = build_runtime_checks(**kwargs, runtime_status_errors=[{
        "config_key": failed_market.upper(), "reason": "private-error-canary",
    }])
    assert [row for row in before if row["check_id"] != "RT-OM-002"] == [
        row for row in after if row["check_id"] != "RT-OM-002"
    ]
    missing = next(row for row in after if row["reason_code"] == "LISTENER_RUNTIME_UNAVAILABLE")
    assert missing["scope"] == {"market": failed_market, "source": "trade-intake"}
    assert "private-error-canary" not in json.dumps(after)
    assert runtime_verdict(after) == "unknown"
    assert all(row["reason_code"] != "LISTENER_NOT_APPLICABLE" for row in after)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("state_complete", [None, True, False])
@pytest.mark.parametrize("audit_available", [False, True])
def test_intake_runtime_evidence_valid_zero_and_disable_compatibility(
    enabled: bool, state_complete: bool | None, audit_available: bool,
) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    summary = {"pending_count": 0, "failed_count": 0, "unresolved_count": 0,
               "audit_reconciliation": {"available": audit_available, "pending_after_reconcile_count": 0}}
    if state_complete is not None:
        summary["state_counts_complete"] = state_complete
    rows = build_trade_intake_datasets(
        runtime_statuses=[{"trade_intake": {"enabled": enabled, "summary": summary}}],
        accounts=["alpha"], market="us", repo_root=Path("."),
        observed_at_utc=now.isoformat(), now=now,
    )
    row = rows[0]
    trusted = not enabled or (state_complete is not False and audit_available)
    assert row["status"] == ("trusted" if trusted else "unavailable")
    assert row["required_evidence_complete"] is trusted
    assert bool(row["usable_for"]) is trusted
    if not enabled:
        assert all(check["reason_code"] == "TRADE_INTAKE_NOT_APPLICABLE" for check in row["checks"])
    else:
        assert [check["status"] for check in row["checks"]] == [
            "unknown" if state_complete is False else "pass",
            "unknown" if state_complete is False else "pass",
            "pass" if audit_available else "unknown",
        ]


@pytest.mark.parametrize(("label", "fresh_status", "fresh_reason", "fresh_verdict"), [
    ("listening", "pass", "LISTENER_HEARTBEAT_FRESH", "healthy"),
    ("starting", "pass", "LISTENER_HEARTBEAT_FRESH", "healthy"),
    ("once", "pass", "LISTENER_HEARTBEAT_FRESH", "healthy"),
    ("reconnecting", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("blocked", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("error", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("stopped", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("failed", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("  ReConnecting  ", "warn", "LISTENER_NOT_WORKING", "degraded"),
    ("future-label", "pass", "LISTENER_HEARTBEAT_FRESH", "healthy"),
    ("", "pass", "LISTENER_HEARTBEAT_FRESH", "healthy"),
])
@pytest.mark.parametrize("age", [-61, 0, 5, 600, 601, 1500, 1501, None, "invalid"])
def test_listener_quality_status_and_existing_time_grace(
    label: str, fresh_status: str, fresh_reason: str, fresh_verdict: str, age: int | str | None,
) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    heartbeat = (now - timedelta(seconds=age)).isoformat() if isinstance(age, int) else age
    checks = build_runtime_checks(runtime_statuses=[_listener_runtime([
        _listener_source(label, heartbeat=heartbeat),
    ])], observed_at_utc=now.isoformat(), now=now)
    listener = next(check for check in checks if check["check_id"] == "RT-OM-002")
    expected = (fresh_status, fresh_reason, fresh_verdict)
    if age is None or age == "invalid":
        expected = ("unknown", "LISTENER_HEARTBEAT_MISSING", "unknown")
    elif age == 1501:
        expected = ("fail", "LISTENER_HEARTBEAT_STALE", "unhealthy")
    elif age in {601, 1500}:
        expected = ("warn", "LISTENER_HEARTBEAT_DELAYED", "degraded")
    assert (listener["status"], listener["reason_code"], runtime_verdict(checks)) == expected
    assert listener["observed"] == {
        "heartbeat_age_seconds": age if isinstance(age, int) else None,
        "listener_status": label.strip().lower() or None,
        "attribution_observations": [{"account": "reviewer", "market": "us", "status": "ok",
                                     "observed_at_utc": now.isoformat()}],
    }
    assert listener["scope"] == {"account": "reviewer", "source": "synthetic"}
    assert listener["thresholds"] == {"healthy_max_seconds": 600, "unhealthy_after_seconds": 1500}
    evidence = listener["evidence_refs"][0]
    assert evidence["kind"] == "listener-heartbeat"
    assert evidence["artifact_ref"] == "om-evidence:listener:synthetic"
    assert evidence["sha256"] == sha256_json({"source": "synthetic", **listener["observed"]})
    if expected[1] == "LISTENER_NOT_WORKING":
        assert label.strip().lower() in listener["message"]


@pytest.mark.parametrize(("label", "age", "reason"), [
    ("starting", 20, "LISTENER_HEARTBEAT_FRESH"),
    ("blocked", 20, "LISTENER_NOT_WORKING"),
    ("blocked", 21, "LISTENER_HEARTBEAT_DELAYED"),
    ("blocked", 51, "LISTENER_HEARTBEAT_STALE"),
])
def test_listener_quality_respects_configured_time_bands(label: str, age: int, reason: str) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    checks = build_runtime_checks(runtime_statuses=[_listener_runtime([
        _listener_source(label, heartbeat=(now - timedelta(seconds=age)).isoformat()),
    ])], observed_at_utc=now.isoformat(), now=now, heartbeat_expected_seconds=10)
    listener = next(check for check in checks if check["check_id"] == "RT-OM-002")
    assert listener["reason_code"] == reason
    assert listener["thresholds"] == {"healthy_max_seconds": 20, "unhealthy_after_seconds": 50}


@pytest.mark.parametrize(("scenario", "verdict", "reasons"), [
    ("disabled", "healthy", ["LISTENER_NOT_APPLICABLE"]),
    ("no-sources", "unknown", ["LISTENER_EVIDENCE_MISSING"]),
    ("all-disabled", "unknown", ["LISTENER_EVIDENCE_MISSING"]),
    ("disabled-bad", "healthy", ["LISTENER_HEARTBEAT_FRESH"]),
    ("mixed", "degraded", ["LISTENER_HEARTBEAT_FRESH", "LISTENER_NOT_WORKING"]),
    ("markets", "degraded", ["LISTENER_HEARTBEAT_FRESH", "LISTENER_NOT_WORKING"]),
])
def test_listener_quality_preserves_enabled_source_scope(scenario: str, verdict: str, reasons: list[str]) -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    good = _listener_source("starting", heartbeat=now.isoformat(), source="good")
    bad = _listener_source("blocked", heartbeat=now.isoformat(), source="bad", account="second")
    runtimes = [_listener_runtime([good, bad])]
    if scenario == "disabled":
        runtimes = [_listener_runtime([bad], enabled=False)]
    elif scenario == "no-sources":
        runtimes = [_listener_runtime([])]
    elif scenario in {"all-disabled", "disabled-bad"}:
        bad["enabled"] = False
        runtimes = [_listener_runtime([bad] if scenario == "all-disabled" else [good, bad])]
    elif scenario == "markets":
        runtimes = [_listener_runtime([good]), _listener_runtime([bad], market="hk")]
    checks = build_runtime_checks(runtime_statuses=runtimes, observed_at_utc=now.isoformat(), now=now)
    listeners = [check for check in checks if check["check_id"] == "RT-OM-002"]
    assert [check["reason_code"] for check in listeners] == reasons
    assert runtime_verdict(checks) == verdict
    if scenario in {"mixed", "markets"}:
        assert listeners[1]["scope"] == {"account": "second", "source": "bad"}


def test_runtime_service_and_timer_checks_require_checked_active_units() -> None:
    checks = _runtime_checks(
        [
            {"name": "options-monitor.service", "status": "ok"},
            {"name": "options-monitor-us.timer", "status": "ok"},
        ]
    )
    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "pass"
    assert by_id["RT-OM-002"]["reason_code"] == "LISTENER_NOT_APPLICABLE"
    assert by_id["RT-OM-003"]["status"] == "pass"

    failed = _runtime_checks(
        [
            {"name": "options-monitor.service", "status": "warn"},
            {"name": "options-monitor-us.timer", "status": "warn"},
        ]
    )
    failed_by_id = {item["check_id"]: item for item in failed}
    assert failed_by_id["RT-OM-001"]["status"] == "fail"
    assert failed_by_id["RT-OM-001"]["observed"]["inactive_services"] == ["options-monitor.service"]
    assert failed_by_id["RT-OM-003"]["status"] == "fail"
    assert failed_by_id["RT-OM-003"]["observed"]["inactive_timers"] == ["options-monitor-us.timer"]


def test_runtime_service_check_accepts_inactive_timer_triggered_oneshot() -> None:
    checks = _runtime_checks(
        [
            {
                "name": "options-monitor-quality-refresh.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
                "exec_main_status": "0",
            },
            {
                "name": "options-monitor-quality-refresh.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
            {
                "name": "options-monitor-trade-intake.service",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
                "result": "success",
                "exec_main_status": "0",
            },
        ]
    )

    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "pass"
    assert by_id["RT-OM-001"]["reason_code"] == "OM_SERVICES_ACTIVE"
    assert by_id["RT-OM-001"]["observed"] == {
        "service_count": 2,
        "statuses": ["ok"],
        "normally_inactive_oneshot_service_count": 1,
    }
    assert by_id["RT-OM-003"]["status"] == "pass"


def test_runtime_service_check_rejects_failed_timer_triggered_oneshot() -> None:
    checks = _runtime_checks(
        [
            {
                "name": "options-monitor-quality-refresh.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "failed",
                "result": "exit-code",
            },
            {
                "name": "options-monitor-quality-refresh.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
        ]
    )

    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "fail"
    assert by_id["RT-OM-001"]["reason_code"] == "OM_SERVICE_INACTIVE"


def test_runtime_service_check_accepts_activating_timer_triggered_oneshot() -> None:
    checks = _runtime_checks(
        [
            {
                "name": "options-monitor-quality-refresh.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "activating",
                "result": "success",
                "exec_main_status": "0",
            },
            {
                "name": "options-monitor-quality-refresh.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
        ]
    )

    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "pass"
    assert by_id["RT-OM-001"]["reason_code"] == "OM_SERVICES_ACTIVE"


def test_runtime_service_check_accepts_nonfailed_on_failure_and_boot_oneshots() -> None:
    checks = _runtime_checks(
        [
            {
                "name": "options-monitor-trade-intake.service",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
                "result": "success",
            },
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
                "exec_main_status": "0",
            },
            {
                "name": "options-monitor-feishu-agent-credential.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
                "exec_main_status": "0",
            },
            {
                "name": "options-monitor-tick-us.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
        ]
    )

    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "pass"
    assert by_id["RT-OM-001"]["reason_code"] == "OM_SERVICES_ACTIVE"
    assert by_id["RT-OM-001"]["observed"] == {
        "service_count": 3,
        "statuses": ["ok"],
        "normally_inactive_oneshot_service_count": 2,
    }


@pytest.mark.parametrize(
    "service_row,expected_status,expected_reason,expected_inactive",
    [
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
                "result": "exit-code",
                "exec_main_status": "1",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-active-with-failed-result",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
            "unknown",
            "OM_SERVICE_STATUS_UNAVAILABLE",
            None,
            id="alert-active-missing-result",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-inactive-missing-exec-main-status",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "SUCCESS",
                "exec_main_status": "0",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-inactive-uppercase-result",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "failed",
                "result": "exit-code",
                "exec_main_status": "1",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-failed",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "exit-code",
                "exec_main_status": "1",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-result-exit-code",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "unknown",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-result-unknown",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake-alert.service"],
            id="alert-result-missing",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake-alert.service",
                "status": "unknown",
                "reason": "probe_failed",
            },
            "unknown",
            "OM_SERVICE_STATUS_UNAVAILABLE",
            None,
            id="alert-probe-unknown",
        ),
        pytest.param(
            {
                "name": "options-monitor-tick-hk.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "failed",
                "result": "exit-code",
                "exec_main_status": "1",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-tick-hk.service"],
            id="tick-hk-failed",
        ),
        pytest.param(
            {
                "name": "options-monitor-trade-intake.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
                "exec_main_status": "0",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-trade-intake.service"],
            id="resident-inactive-fail-closed",
        ),
        pytest.param(
            {
                "name": "options-monitor-unregistered.service",
                "status": "warn",
                "returncode": 3,
                "stdout": "inactive",
                "result": "success",
                "exec_main_status": "0",
            },
            "fail",
            "OM_SERVICE_INACTIVE",
            ["options-monitor-unregistered.service"],
            id="unregistered-inactive-fail-closed",
        ),
    ],
)
def test_runtime_service_check_fails_closed_for_failed_unknown_or_resident_units(
    service_row: dict[str, object],
    expected_status: str,
    expected_reason: str,
    expected_inactive: list[str] | None,
) -> None:
    checks = _runtime_checks(
        [
            service_row,
            {
                "name": "options-monitor-tick-hk.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
            {
                "name": "options-monitor-unregistered.timer",
                "status": "ok",
                "returncode": 0,
                "stdout": "active",
            },
        ]
    )

    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == expected_status
    assert by_id["RT-OM-001"]["reason_code"] == expected_reason
    if expected_inactive is not None:
        assert by_id["RT-OM-001"]["observed"]["inactive_services"] == expected_inactive
    else:
        assert runtime_verdict(checks) == "unknown"


def test_runtime_service_check_end_to_end_rejects_nonzero_systemctl_show_with_stale_stdout() -> None:
    import subprocess

    from src.application.service_deploy import service_status_from_profile

    def failing_show(command, **_kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            stdout=(
                "Id=options-monitor-trade-intake-alert.service\n"
                "ActiveState=inactive\n"
                "UnitFileState=static\n"
                "Result=success\n"
                "ExecMainStatus=0\n"
            ),
            stderr="Failed to get properties",
        )

    probed = service_status_from_profile(
        {
            "service_provider": "systemd",
            "services": [{"name": "options-monitor-trade-intake-alert.service"}],
        },
        include_status=True,
        run_cmd=failing_show,
    )
    assert probed["services"][0]["status"] == "unknown"
    assert probed["services"][0]["reason"] == "probe_failed"

    checks = _runtime_checks(probed["services"])
    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "unknown"
    assert by_id["RT-OM-001"]["reason_code"] == "OM_SERVICE_STATUS_UNAVAILABLE"


def test_runtime_service_check_does_not_regress_launchd_active_rows() -> None:
    now = datetime(2026, 7, 13, 10, tzinfo=timezone.utc)
    checks = build_runtime_checks(
        runtime_statuses=[
            {
                "service_profile": {
                    "loaded": True,
                    "status_checked": True,
                    "provider": "launchd",
                    "services": [
                        {
                            "name": "com.options-monitor.trade-intake",
                            "status": "ok",
                            "stdout": "state = running\npid = 4242",
                        },
                        {
                            "name": "options-monitor-tick-us.timer",
                            "status": "ok",
                            "stdout": "active",
                        },
                    ],
                },
                "trade_intake": {"enabled": False},
            }
        ],
        observed_at_utc=now.isoformat(),
        now=now,
    )
    by_id = {item["check_id"]: item for item in checks}
    assert by_id["RT-OM-001"]["status"] == "pass"
    assert by_id["RT-OM-003"]["status"] == "pass"


def _trade_intake_datasets(
    *,
    state: dict,
    summary: dict,
    tmp_path: Path,
    **overrides: object,
) -> list[dict]:
    # Shared preamble of the trade-intake runtime fixtures.
    summary = dict(summary)
    summary.setdefault("audit_reconciliation", {
        "available": summary.get("reconciliation_preview_available"),
        "pending_after_reconcile_count": summary.get("pending_after_reconcile_count"),
        "delegated_lifecycle_pending_deal_ids": summary.get(
            "delegated_lifecycle_pending_deal_ids"
        ),
    })
    return build_trade_intake_datasets(
        **{
            "runtime_statuses": [
                {
                    "trade_intake": {
                        "enabled": True,
                        "sources": [
                            {
                                "id": "lx",
                                "account": "lx",
                                "enabled": True,
                                "state": state,
                                "summary": summary,
                            }
                        ],
                    }
                }
            ],
            "accounts": ["lx"],
            "market": "us",
            "repo_root": tmp_path,
            "observed_at_utc": "2026-07-13T10:00:00Z",
            "now": datetime(2026, 7, 13, 10, tzinfo=timezone.utc),
            **overrides,
        }
    )


def test_trade_intake_audit_reconciliation_prevents_unrepairable_terminal_fail(
    tmp_path: Path,
) -> None:
    from src.application.agent_tools.runtime_status_impl import _trade_intake_reconciliation_summaries

    state_path = tmp_path / "state.json"
    state = {
        "processed_deal_ids": {},
        "failed_deal_ids": {},
        "unresolved_deal_ids": {
            "deal-non-option": {
                "account": "lx",
                "futu_account_id": "123",
                "source_deal_id": "deal-non-option",
                "status": "unresolved",
                "reason": "source_classification_pending",
                "updated_at": "2026-07-13T09:00:00+00:00",
            }
        },
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    audit_path = tmp_path / "audit.jsonl"
    audit_path.write_text(
        json.dumps({
            "phase": "resolved",
            "deal_id": "deal-non-option",
            "account": "lx",
            "futu_account_id": "123",
            "result": {"reason": "not_option_deal"},
        }) + "\n",
        encoding="utf-8",
    )
    ledger_path = tmp_path / "ledger.sqlite3"
    with sqlite3.connect(ledger_path):
        pass
    no_audit = preview_trade_intake_reconciliation_from_sqlite(
        state_path=state_path, sqlite_path=ledger_path,
    )
    with_audit = preview_trade_intake_reconciliation_from_sqlite(
        state_path=state_path, sqlite_path=ledger_path, audit_path=audit_path,
    )
    assert no_audit["pending_after_reconcile_count"] == 1
    assert with_audit["pending_after_reconcile_count"] == 0
    args = {
        "state_path": state_path,
        "audit_path": audit_path,
        "ledger_store": {"sqlite_path": str(ledger_path)},
    }
    paired = _trade_intake_reconciliation_summaries(**args)
    assert paired["pending_after_reconcile_count"] == 1
    assert paired["audit_reconciliation"]["pending_after_reconcile_count"] == 0
    audit_path.write_bytes(b"\xff")
    invalid_audit = _trade_intake_reconciliation_summaries(**args)
    assert invalid_audit["pending_after_reconcile_count"] == 1
    assert invalid_audit["audit_reconciliation"]["available"] is False
    assert "UnicodeDecodeError" in invalid_audit["audit_reconciliation"]["reason"]

    datasets = _trade_intake_datasets(
        tmp_path=tmp_path,
        state={"path": str(state_path), "json": state},
        summary={
            "pending_count": 1,
            "unresolved_count": 1,
            "reconciliation_preview_available": True,
            "pending_after_reconcile_count": 1,
            "audit_reconciliation": with_audit,
        },
    )
    check = next(item for item in datasets[0]["checks"] if item["check_id"] == "OM-INT-003")
    assert check["status"] == "pass"
    assert check["observed"]["pending_after_reconcile_count"] == 0
    assert check["observed"]["missing_local_terminal_count"] == 0

    legacy = build_trade_intake_datasets(
        runtime_statuses=[{"trade_intake": {
            "enabled": True,
            "state": {"path": str(state_path), "json": state},
            "summary": {
                "pending_count": 1,
                "unresolved_count": 1,
                "reconciliation_preview_available": True,
                "pending_after_reconcile_count": 1,
                "audit_reconciliation": with_audit,
            },
        }}],
        accounts=["lx"],
        market="us",
        repo_root=tmp_path,
        observed_at_utc="2026-07-13T10:00:00Z",
        now=datetime(2026, 7, 13, 10, tzinfo=timezone.utc),
    )
    legacy_check = next(item for item in legacy[0]["checks"] if item["check_id"] == "OM-INT-003")
    assert legacy_check["status"] == "pass"


@pytest.mark.parametrize("audit_reconciliation", [
    None,
    {"available": False, "reason": "audit_unreadable"},
    {"available": True, "pending_after_reconcile_count": None},
])
def test_trade_intake_terminal_check_is_unknown_without_audit_evidence(
    tmp_path: Path, audit_reconciliation: dict | None,
) -> None:
    datasets = _trade_intake_datasets(
        tmp_path=tmp_path,
        state={"json": {"unresolved_deal_ids": {"deal-1": {"account": "lx"}}}},
        summary={
            "pending_count": 1,
            "unresolved_count": 1,
            "reconciliation_preview_available": True,
            "pending_after_reconcile_count": 1,
            "audit_reconciliation": audit_reconciliation,
        },
    )
    check = next(item for item in datasets[0]["checks"] if item["check_id"] == "OM-INT-003")
    assert check["status"] == "unknown"
    assert check["observed"]["missing_local_terminal_count"] is None


def test_trade_intake_uses_embedded_state_for_pending_age(tmp_path: Path) -> None:
    datasets = _trade_intake_datasets(
        tmp_path=tmp_path,
        state={
            "path": ".../trade_intake_state.json",
            "json": {
                "unresolved_deal_ids": {
                    "deal-1": {
                        "updated_at": "2026-07-13T09:50:00+00:00"
                    },
                    "legacy-deal": {
                        "receipt": {
                            "updated_at": "2026-07-13T09:55:00+00:00"
                        }
                    }
                }
            },
        },
        summary={
            "pending_count": 2,
            "failed_count": 0,
            "unresolved_count": 2,
            "reconciliation_preview_available": True,
            "pending_after_reconcile_count": 0,
        },
    )

    pending = datasets[0]["checks"][0]
    assert pending["status"] == "fail"
    assert pending["reason_code"] == "INTAKE_PENDING_OVERDUE"
    assert pending["observed"]["oldest_pending_age_seconds"] == 600


@pytest.mark.parametrize("scenario,reason", [
    ("canonical", "INTAKE_PENDING_CLEAR"),
    ("other_physical", "INTAKE_PENDING_OVERDUE"),
])
def test_trade_intake_pending_quality_uses_verified_execution_identity(
    tmp_path: Path, scenario: str, reason: str, monkeypatch,
) -> None:
    from tests.test_trades_state_reconcile import _pending_lifecycle_identity_fixture
    from src.application.agent_tools.runtime_status_impl import _trade_intake_reconciliation_summaries
    from src.application.trades import state_reconcile

    state_path, ledger_path = _pending_lifecycle_identity_fixture(tmp_path, scenario)
    before = {path: path.read_bytes() for path in (state_path, ledger_path)}
    store = {"sqlite_path": str(ledger_path)}
    reads = []
    original = state_reconcile.lifecycle_account_coherent_facts

    def counted(repo, *, account):
        reads.append(account)
        return original(repo, account=account)

    monkeypatch.setattr(state_reconcile, "lifecycle_account_coherent_facts", counted)
    summary = _trade_intake_reconciliation_summaries(
        state_path=state_path, audit_path=tmp_path / "absent-audit.jsonl", ledger_store=store,
    )
    assert reads == ["lx"]
    summary.update(pending_count=1, failed_count=0, unresolved_count=1)
    datasets = build_trade_intake_datasets(
        runtime_statuses=[{"trade_intake": {"enabled": True, "sources": [{
            "id": "fixture", "account": "lx", "enabled": True,
            "state": {"json": json.loads(state_path.read_text())}, "summary": summary,
        }]}}],
        accounts=["lx"], market="us", repo_root=tmp_path,
        observed_at_utc="2026-07-13T10:00:00Z",
        now=datetime(2026, 7, 13, 10, tzinfo=timezone.utc),
    )
    pending = next(check for check in datasets[0]["checks"] if check["check_id"] == "OM-INT-001")

    assert pending["reason_code"] == reason
    assert pending["status"] == ("pass" if reason == "INTAKE_PENDING_CLEAR" else "fail")
    assert {path: path.read_bytes() for path in before} == before


def test_quality_status_scope_reuses_unchanged_ledger_and_reloads_after_commit(tmp_path, monkeypatch):
    from src.application.agent_tools.runtime_status_impl import _trade_intake_reconciliation_summaries
    from src.application.quality.runtime_status_facade import trade_intake_preview_read_scope
    from src.application.trades import state_reconcile
    from tests.test_trades_state_reconcile import _pending_lifecycle_identity_fixture

    state_path, ledger_path = _pending_lifecycle_identity_fixture(tmp_path, "canonical")
    other_root = tmp_path / "other"
    other_root.mkdir()
    other_state, other_ledger = _pending_lifecycle_identity_fixture(other_root, "other_physical")
    reads = []
    original = state_reconcile.lifecycle_account_coherent_facts

    def counted(repo, *, account):
        reads.append(repo.db_path)
        return original(repo, account=account)

    monkeypatch.setattr(state_reconcile, "lifecycle_account_coherent_facts", counted)

    def summary(state, ledger):
        return _trade_intake_reconciliation_summaries(
            state_path=state, audit_path=state.parent / "absent-audit.jsonl",
            ledger_store={"sqlite_path": str(ledger)},
        )

    with trade_intake_preview_read_scope():
        us = summary(state_path, ledger_path)
        assert summary(state_path, ledger_path) == us
        assert reads == [ledger_path.resolve()]
        hk_other = summary(other_state, other_ledger)
        assert hk_other["delegated_lifecycle_pending_count"] == 0
        assert reads == [ledger_path.resolve(), other_ledger.resolve()]
        with sqlite3.connect(ledger_path) as conn:
            conn.execute("CREATE TABLE test_quality_scope_commit(value INTEGER)")
        assert summary(state_path, ledger_path) == us
        assert reads[-1] == ledger_path.resolve() and len(reads) == 3

    with trade_intake_preview_read_scope():
        assert summary(state_path, ledger_path) == us
    assert reads[-2:] == [ledger_path.resolve(), ledger_path.resolve()]


def test_trade_intake_does_not_trust_state_only_lifecycle_delegation(
    tmp_path: Path,
) -> None:
    datasets = _trade_intake_datasets(
        tmp_path=tmp_path,
        state={
            "json": {
                "unresolved_deal_ids": {
                    "deal-1": {
                        "reason": "waiting_settlement_evidence",
                        "updated_at": "2026-07-13T09:00:00+00:00",
                        "diagnostics": {
                            "broker_evidence_accepted": True,
                            "lifecycle_adoption": {
                                "status": "accepted",
                                "case_id": "case-1",
                            },
                        },
                    }
                }
            }
        },
        summary={
            "pending_count": 1,
            "failed_count": 0,
            "unresolved_count": 1,
            "reconciliation_preview_available": True,
            "pending_after_reconcile_count": 1,
        },
    )

    dataset = datasets[0]
    assert dataset["status"] == "untrusted"
    assert set(dataset["blocked_consumers"]) == {
        "option_position_report",
        "lifecycle",
        "close_advice",
    }
    by_id = {item["check_id"]: item for item in dataset["checks"]}
    assert by_id["OM-INT-001"]["reason_code"] == "INTAKE_PENDING_OVERDUE"
    assert by_id["OM-INT-001"]["observed"]["delegated_lifecycle_pending_count"] == 0
    assert by_id["OM-INT-002"]["reason_code"] == "INTAKE_UNRESOLVED_ROWS"
    assert by_id["OM-INT-003"]["reason_code"] == "BROKER_DEAL_LOCAL_EVENT_MISSING"


def test_trade_intake_uses_bridge_aware_reconciliation_delegation(
    tmp_path: Path,
) -> None:
    datasets = _trade_intake_datasets(
        tmp_path=tmp_path,
        state={
            "json": {
                "unresolved_deal_ids": {
                    "futu:lx:1001:deal-legacy": {
                        "reason": "lifecycle_case_futu_account_mismatch",
                        "updated_at": "2026-07-13T09:00:00+00:00",
                    }
                }
            }
        },
        summary={
            "pending_count": 1,
            "failed_count": 0,
            "unresolved_count": 1,
            "reconciliation_preview_available": True,
            "delegated_lifecycle_pending_count": 1,
            "delegated_lifecycle_pending_deal_ids": [
                "futu:lx:1001:deal-legacy"
            ],
            "pending_after_reconcile_count": 1,
            "actionable_pending_after_reconcile_count": 0,
        },
    )

    dataset = datasets[0]
    assert dataset["status"] == "trusted"
    assert dataset["blocked_consumers"] == []
    by_id = {item["check_id"]: item for item in dataset["checks"]}
    assert by_id["OM-INT-001"]["observed"]["delegated_lifecycle_pending_count"] == 1
    assert by_id["OM-INT-002"]["reason_code"] == "INTAKE_NO_UNRESOLVED_ROWS"
    assert by_id["OM-INT-003"]["observed"]["missing_local_terminal_count"] == 0


def _quality_split_events(*, quantities=(1, 2), account="lx", canonical=False):
    # Sanitized shapes of the confirmed lx HK 1+2 and sy US 1+1 close groups.
    events = []
    closes = []
    for index, quantity in enumerate(quantities, 1):
        opened = _open_event(event_id=f"open-{index}", deal_id=f"open-{index}")
        opened["contract_key"]["account"] = account
        opened["contracts"] = quantity
        opened["raw_payload"]["futu_account_id"] = "123"
        events.append(opened)
        closed = deepcopy(opened)
        closed.update(event_id=f"close-{index}", event_type="close", lot_id=None,
                      target_lot_id=opened["lot_id"], event_time_ms=opened["event_time_ms"] + 1)
        closed["raw_payload"] = {
            "source_deal_id": "split-close", "futu_account_id": "123", "qty": sum(quantities),
            "side": "buy", "internal_account": account,
            "broker_deal_completion": {
                "source_deal_id": "split-close", "split_index": index,
                "split_count": len(quantities), "allocated_contracts": quantity,
                "expected_contracts": sum(quantities),
            },
        }
        if canonical:
            closed["raw_payload"]["execution_input"] = {
                "broker_account_ref": {"broker_account_id": "futu:REAL:123", "broker_id": "futu",
                                       "external_account_id": "123", "environment": "REAL"},
                "instrument_ref": {"asset_type": "option", "symbol": "NVDA", "market": "US",
                                   "currency": "USD", "option_type": "put", "strike": "100",
                                   "expiration_ymd": "2026-07-17", "multiplier": "100"},
                "external_id_namespace": "futu.deal", "external_execution_id": "split-close",
                "quantity": str(sum(quantities)), "price": "1", "side": "buy",
                "currency": "USD", "position_effect": "close", "occurred_at_utc": "2023-11-14T22:13:20.001Z",
            }
        closes.append(closed)
    return events + closes


def _split_conservation_check(events, *, account="lx"):
    projected = project_trade_event_log(events)
    dataset = build_ledger_datasets(
        repo=_LedgerRepo(events, projected.lots), accounts=[account], market="us",
        observed_at_utc="2026-07-13T10:00:00Z",
    )[0]
    return dataset, dataset["checks"][1]


@pytest.mark.parametrize("account,quantities", [("lx", (1, 2)), ("sy", (1, 1))])
@pytest.mark.parametrize("canonical", [False, True])
def test_valid_split_close_is_conserved_by_full_ledger_quality(account, quantities, canonical):
    dataset, check = _split_conservation_check(
        _quality_split_events(quantities=quantities, account=account, canonical=canonical), account=account,
    )
    assert check["observed"] == {
        "duplicate_broker_identity_count": 0, "economic_conflict_count": 0,
        "projection_error_count": 0,
    }
    assert dataset["status"] == "trusted"


@pytest.mark.parametrize("change", [
    "missing_leg", "void", "duplicate_index", "duplicate_target", "actual_quantity",
    "fractional_allocation", "boolean_allocation", "nonfinite_allocation", "price", "contract",
    "account", "physical", "environment", "namespace", "missing_identity", "broker_quantity",
    "raw_environment", "raw_namespace", "raw_account", "invalid_completion", "missing_all_identity",
    "fractional_quantity", "boolean_quantity", "nonfinite_quantity",
])
def test_invalid_split_close_remains_blocking_in_full_ledger_quality(change):
    events = _quality_split_events(quantities=(1, 1), canonical=True)
    row = events[-1]
    completion = row["raw_payload"]["broker_deal_completion"]
    if change == "missing_leg":
        events.pop()
    elif change == "void":
        events.append({**deepcopy(row), "event_id": "void", "event_type": "void",
                       "contracts": 0, "target_event_id": row["event_id"], "raw_payload": {},
                       "event_time_ms": row["event_time_ms"] + 1})
    elif change == "duplicate_index":
        completion["split_index"] = 1
    elif change == "duplicate_target":
        row["target_lot_id"] = events[-2]["target_lot_id"]
    elif change == "actual_quantity":
        row["contracts"] = 2
    elif change in {"fractional_quantity", "boolean_quantity", "nonfinite_quantity"}:
        row["contracts"] = {"fractional_quantity": 1.5, "boolean_quantity": True,
                            "nonfinite_quantity": float("inf")}[change]
    elif change.endswith("_allocation"):
        completion["allocated_contracts"] = {
            "fractional_allocation": 1.5, "boolean_allocation": True,
            "nonfinite_allocation": float("inf"),
        }[change]
    elif change == "price":
        row["price"] = 2
    elif change == "contract":
        row["contract_key"]["strike"] = 101
    elif change == "account":
        row["contract_key"]["account"] = "sy"
        row["raw_payload"]["internal_account"] = "sy"
    elif change == "raw_account":
        row["raw_payload"]["internal_account"] = "sy"
    elif change == "physical":
        row["raw_payload"]["execution_input"]["broker_account_ref"]["external_account_id"] = "999"
    elif change == "environment":
        row["raw_payload"]["execution_input"]["broker_account_ref"]["environment"] = "SIMULATE"
    elif change == "namespace":
        row["raw_payload"]["execution_input"]["external_id_namespace"] = "other.deal"
    elif change == "missing_identity":
        row["raw_payload"].pop("execution_input")
        row["raw_payload"].pop("futu_account_id")
    elif change == "missing_all_identity":
        for key in ("source_deal_id", "futu_account_id", "execution_input"):
            row["raw_payload"].pop(key)
    elif change == "broker_quantity":
        row["raw_payload"]["qty"] = 3
    elif change in {"raw_environment", "raw_namespace"}:
        row["raw_payload"]["environment" if change == "raw_environment" else "external_id_namespace"] = (
            "SIMULATE" if change == "raw_environment" else "other.deal"
        )
    else:
        row["raw_payload"]["broker_deal_completion"] = "invalid"
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "fail"
    assert dataset["status"] == "untrusted"
    assert "OM-LED-002" in dataset["blocked_by"]


def test_scoped_execution_aliases_count_true_duplicate_once():
    events = _quality_split_events(quantities=(1, 1), canonical=True)
    events[-1]["target_lot_id"] = events[-2]["target_lot_id"]
    _dataset, check = _split_conservation_check(events)
    assert check["observed"]["duplicate_broker_identity_count"] == 1


def test_same_naked_deal_id_in_different_physical_scopes_is_not_duplicate():
    events = [_open_event(event_id=f"event-{index}", deal_id="shared") for index in (1, 2)]
    for index, event in enumerate(events, 1):
        event["raw_payload"]["futu_account_id"] = str(index)
    _dataset, check = _split_conservation_check(events)
    assert check["observed"]["duplicate_broker_identity_count"] == 0
    assert check["observed"]["economic_conflict_count"] == 0


def test_quality_uses_one_complete_group_for_mixed_canonical_and_legacy_aliases():
    events = _quality_split_events(canonical=True)
    events[-1]["raw_payload"].pop("execution_input")
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "pass"
    assert dataset["status"] == "trusted"


def test_legacy_single_alias_does_not_exempt_canonical_duplicate_group():
    events = _quality_split_events(quantities=(1, 1), canonical=True)
    for row in events[-2:]:
        row["raw_payload"].pop("broker_deal_completion")
    events[-1]["raw_payload"].pop("execution_input")
    _dataset, check = _split_conservation_check(events)
    assert check["status"] == "fail"
    assert check["observed"]["duplicate_broker_identity_count"] == 1


@pytest.mark.parametrize("canonical", [False, True])
@pytest.mark.parametrize("change", ["price", "quantity_missing", "multiplier", "strike", "side", "currency"])
def test_split_quality_requires_source_economics_not_only_agreement_between_events(canonical, change):
    events = _quality_split_events(canonical=canonical)
    for row in events[-2:]:
        raw = row["raw_payload"]
        if change == "price":
            raw["price"] = "1"
            row["price"] = 2
        elif change == "multiplier":
            raw["multiplier"] = "100"
            row["multiplier"] = 10
        elif change in {"strike", "side", "currency"}:
            raw[change] = {"strike": "101", "side": "sell", "currency": "HKD"}[change]
            if canonical:
                target = raw["execution_input"]["instrument_ref"] if change == "strike" else raw["execution_input"]
                target[change] = raw[change]
        else:
            raw.pop("qty")
            if canonical:
                raw["execution_input"].pop("quantity")
    if change == "side":
        # §9.2 step 3: the close side is no longer redundant with the contract key,
        # so a coherent row pair declaring ``sell`` is a valid long close. Only the
        # target lot knows it is short, so the tamper surfaces as a projection-level
        # ``target_contract_mismatch`` and the dataset still fails closed. The exact
        # counts are the point: the economic layer is blind to this tamper by
        # construction (step 3 removed ``position_side`` from deal identity), so all
        # of the detection is projection-level and must cover both legs.
        dataset, check = _split_conservation_check(events)
        assert check["observed"] == {
            "duplicate_broker_identity_count": 0,
            "economic_conflict_count": 0,
            "projection_error_count": 2,
        }
        assert check["status"] == "fail"
        assert dataset["status"] == "untrusted"
        return
    assert completed_ledger_deal_keys(events[-2:]) == set()
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "fail"
    assert dataset["status"] == "untrusted"


def test_complete_split_with_conflicting_canonical_and_source_ids_remains_untrusted():
    events = _quality_split_events(canonical=True)
    for row in events[-2:]:
        raw = row["raw_payload"]
        raw["source_deal_id"] = "different-execution"
        raw["broker_deal_completion"]["source_deal_id"] = "different-execution"
    assert completed_ledger_deal_keys(events[-2:]) == set()
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "fail"
    assert dataset["status"] == "untrusted"


@pytest.mark.parametrize("namespace_field", ["external_id_namespace", "execution_id_namespace"])
def test_split_quality_treats_explicit_and_implicit_source_namespace_equally(namespace_field):
    events = _quality_split_events(canonical=True)
    events[-1]["raw_payload"][namespace_field] = "futu.deal"
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "pass"
    assert dataset["status"] == "trusted"
    events[-1]["raw_payload"][namespace_field] = "other.deal"
    dataset, check = _split_conservation_check(events)
    assert check["status"] == "fail"
    assert dataset["status"] == "untrusted"


@pytest.mark.parametrize("second_identity", ["same", "legacy", "physical", "namespace", "environment"])
def test_persisted_split_quality_checks_physical_execution_before_account_scope(tmp_path, second_identity):
    # One physical account assigned to two internal labels represents historical
    # misattribution, not a supported account mapping. Distinct scope is a control.
    events = []
    for account in ("lx", "sy"):
        group = _quality_split_events(canonical=account == "sy" and second_identity != "legacy", account=account)
        for event in group:
            for field in ("event_id", "lot_id", "target_lot_id"):
                if event.get(field):
                    event[field] = account + "-" + event[field]
            raw = event["raw_payload"]
            if event["event_type"] == "open":
                raw["deal_id"] = account + "-" + raw["deal_id"]
            execution = raw.get("execution_input")
            if execution:
                ref = execution["broker_account_ref"]
                if second_identity == "physical":
                    raw["futu_account_id"] = ref["external_account_id"] = "456"
                    ref["broker_account_id"] = "futu:REAL:456"
                elif second_identity == "namespace":
                    execution["external_id_namespace"] = "other.deal"
                elif second_identity == "environment":
                    raw["environment"] = ref["environment"] = "SIMULATE"
                    ref["broker_account_id"] = "futu:SIMULATE:123"
                raw["execution_id"] = execution_identity_from_input(execution)
        events.extend(group)
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for event in events:
        assert repo.upsert_trade_event(event)
    refresh_position_lot_projection(repo)
    persisted = repo.list_trade_events()
    assert len(persisted) == 8
    assert sum(event["contracts"] for event in persisted if event["event_type"] == "close") == 6
    expected = "fail" if second_identity in {"same", "legacy"} else "pass"
    for accounts in (["lx", "sy"], ["lx"], ["sy"]):
        datasets = build_ledger_datasets(
            repo=repo, accounts=accounts, market="us", observed_at_utc="2026-09-13T14:00:00Z",
        )
        for dataset in datasets:
            assert dataset["checks"][0]["status"] == "pass"
            assert dataset["checks"][1]["status"] == expected
            assert dataset["status"] == ("untrusted" if expected == "fail" else "trusted")


def _public_assignment_repo(tmp_path):
    repo = SQLiteOptionPositionsRepository(tmp_path / "assignment.sqlite3")
    for index, count in enumerate((1, 2)):
        persist_manual_open_event(
            repo,
            broker="富途", account="lx", symbol="TIGR", option_type="put",
            side="short", contracts=count, currency="USD", strike=6.0,
            multiplier=100, expiration_ymd="2026-05-22", premium_per_share=0.2,
            opened_at_ms=1779129617118 + index * 1000,
        )
    observed = expiration_observation_start_ms("2026-05-22", "US")
    discovery = discover_lifecycle_cases(repo, account="lx", observed_at_ms=observed, apply_changes=True)
    assert len(discovery["created_case_ids"]) == 1
    option = resolve_trade_deal(_deal(
        deal_id="quality-option", symbol="TIGR", contracts=3, price=0.0,
        strike=6.0, expiration_ymd="2026-05-22", currency="USD",
        trade_time_ms=observed + 1000,
        raw_payload={"deal_id": "quality-option", "code": "US.TIGR260522P6000"},
    ), repo=repo, state={}, apply_changes=True)
    assert option.status == "applied"
    stock = resolve_trade_deal(_deal(
        deal_id="quality-stock", order_id="stock-order", symbol="TIGR",
        option_type=None, side="buy", position_effect=None, contracts=300,
        price=6.0, strike=None, multiplier=None, expiration_ymd=None,
        currency="USD", trade_time_ms=observed + 2000,
        raw_payload={"deal_id": "quality-stock", "code": "US.TIGR"},
    ), repo=repo, state={}, apply_changes=True)
    assert stock.status == "applied"
    assert stock.action == "assignment"
    terminal = [row for row in repo.list_trade_events() if row["event_type"] == "assignment"]
    assert len(terminal) == 2
    assert sorted(row["raw_payload"]["stock_settlement"]["shares"] for row in terminal) == [100, 200]
    return repo


def _assignment_conservation(repo):
    datasets = build_ledger_datasets(repo=repo, accounts=["lx"], market="us", observed_at_utc="2026-05-23T00:00:00Z")
    return next(check for check in datasets[0]["checks"] if check["check_id"] == "OM-LED-002")


def test_public_assignment_complete_stock_allocation_passes_ledger_quality(tmp_path):
    repo = _public_assignment_repo(tmp_path)
    check = _assignment_conservation(repo)
    assert check["status"] == "pass", check


class _AssignmentEvidenceRepo(_LedgerRepo):
    def __init__(self, repo):
        super().__init__(deepcopy(repo.list_trade_events()), deepcopy(repo.list_position_lots()))
        self.rows = deepcopy(repo.read_lifecycle_account_rows(account="lx"))
        self.read_accounts = []

    def read_lifecycle_account_rows(self, *, account):
        self.read_accounts.append(account)
        return deepcopy(self.rows)


def test_public_assignment_reads_one_coherent_snapshot_and_requires_history(tmp_path):
    repo = _public_assignment_repo(tmp_path)
    snapshot = _AssignmentEvidenceRepo(repo)
    assert _assignment_conservation(snapshot)["status"] == "pass"
    assert snapshot.read_accounts == ["lx"]
    assert _assignment_conservation(_LedgerRepo(snapshot.events, snapshot.lots))["status"] == "fail"


@pytest.mark.parametrize("mutation", [
    "missing_evidence", "missing_claim", "partial_allocation", "partial_log",
    "claim_hash", "claim_account", "claim_physical", "stock_shares", "stock_source",
    "stock_physical", "stock_price", "stock_malformed", "missing_stock_identity",
    "snapshot_content", "snapshot_void", "snapshot_extra_source", "other_account_source",
])
def test_public_assignment_quality_rejects_unproven_or_changed_stock_group(tmp_path, mutation):
    repo = _AssignmentEvidenceRepo(_public_assignment_repo(tmp_path))
    terminal = [row for row in repo.events if row["event_type"] == "assignment"]
    snapshots = [row for row in repo.rows["trade_events"] if row["event_type"] == "assignment"]
    claim = next(row for row in repo.rows["account_lifecycle_source_consumptions"] if row["source_role"] == "stock_settlement")
    if mutation == "missing_evidence":
        repo.rows["account_lifecycle_evidence"] = []
    elif mutation == "missing_claim":
        repo.rows["account_lifecycle_source_consumptions"].remove(claim)
    elif mutation == "partial_allocation":
        repo.rows["account_lifecycle_allocations"].pop()
    elif mutation == "partial_log":
        repo.events.remove(terminal[0])
    elif mutation == "claim_hash":
        claim["source_payload_hash"] = "invalid"
    elif mutation in {"claim_account", "claim_physical"}:
        claim["source_payload"]["account" if mutation == "claim_account" else "futu_account_id"] = "another"
    elif mutation in {"stock_shares", "stock_source", "stock_physical", "stock_price"}:
        field, value = {
            "stock_shares": ("shares", 3), "stock_source": ("source_event_id", "futu:sy:REAL_1:quality-stock"),
            "stock_physical": ("futu_account_id", "OTHER"), "stock_price": ("price", 7),
        }[mutation]
        for event in (*terminal, *snapshots):
            event["raw_payload"]["stock_settlement"][field] = value
    elif mutation == "stock_malformed":
        for event in (*terminal, *snapshots):
            event["raw_payload"]["stock_settlement"] = "invalid"
    elif mutation == "missing_stock_identity":
        for event in (*terminal, *snapshots):
            event["raw_payload"].pop("stock_settlement")
            event["raw_payload"].pop("source_event_id", None)
    elif mutation == "snapshot_content":
        snapshots[0]["raw_payload"]["concurrent_change"] = True
    elif mutation == "snapshot_void":
        void = deepcopy(snapshots[0])
        void.update(event_id="concurrent-void", event_type="void", contracts=0, target_event_id=snapshots[0]["event_id"])
        repo.rows["trade_events"].append(void)
    elif mutation in {"snapshot_extra_source", "other_account_source"}:
        extra = deepcopy(snapshots[0])
        extra["event_id"] = "extra-source-consumer"
        extra["raw_payload"]["case_id"] = "another-case"
        if mutation == "other_account_source":
            extra["account"] = "sy"
            extra["contract_key"]["account"] = "sy"
            extra["raw_payload"]["stock_settlement"]["source_event_id"] = "futu:sy:REAL_1:quality-stock"
            repo.events.append(deepcopy(extra))
        repo.rows["trade_events"].append(extra)
    check = _assignment_conservation(repo)
    assert check["status"] == "fail", (mutation, check)
    assert check["observed"]["duplicate_broker_identity_count"] > 0


@pytest.mark.parametrize("fixture_name", [
    "test_resolve_trade_lifecycle_long_call_exercise_records_exercise",
    "test_resolve_trade_lifecycle_stock_first_then_long_put_exercise_records_exercise",
    "test_resolve_trade_lifecycle_option_first_records_early_assignment_before_expiration",
])
def test_public_lifecycle_settlement_quality_supports_existing_public_flows(tmp_path, fixture_name):
    getattr(test_trades_resolver_close, fixture_name)(tmp_path)
    repo = SQLiteOptionPositionsRepository(tmp_path / "option_positions.sqlite3")
    assert _assignment_conservation(repo)["status"] == "pass"


def test_r4_p2_3_runtime_checks_filter_sensitive_token_unit_names() -> None:
    """RT-OM-001/003 filter long opaque/spoofed token unit names via sanitize_unit_name."""
    from src.application.quality.runtime_checks import build_runtime_checks

    spoofed_body = "_".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    dot_body = ".".join(["kqwvz" + "982", "rxpjt" + "573", "yqhkz" + "316", "tnfqp" + "498"])
    spoofed_svc = f"options-monitor-{spoofed_body}.service"
    spoofed_tmr = f"options-monitor-{spoofed_body}.timer"
    dot_svc = f"options-monitor-{dot_body}.service"
    dot_tmr = f"options-monitor-{dot_body}.timer"
    checks = build_runtime_checks(
        runtime_statuses=[
            {
                "service_profile": {
                    "services": [
                        {"name": "options-monitor-trade-intake-lx01.service", "status": "warn"},
                        {"name": "options-monitor-report-config-review.service", "status": "warn"},
                        {"name": spoofed_svc, "status": "warn"},
                        {"name": dot_svc, "status": "warn"},
                        {"name": "options-monitor-tick-us.timer", "status": "warn"},
                        {"name": spoofed_tmr, "status": "warn"},
                        {"name": dot_tmr, "status": "warn"},
                    ]
                }
            }
        ],
        observed_at_utc="2026-12-26T01:00:00Z",
        now=datetime(2026, 12, 26, 1, 0, 0, tzinfo=timezone.utc),
    )
    by_id = {row["check_id"]: row for row in checks}
    assert by_id["RT-OM-001"]["observed"]["inactive_services"] == [
        "options-monitor-report-config-review.service",
        "options-monitor-trade-intake-lx01.service",
    ]
    assert by_id["RT-OM-003"]["observed"]["inactive_timers"] == [
        "options-monitor-tick-us.timer"
    ]
