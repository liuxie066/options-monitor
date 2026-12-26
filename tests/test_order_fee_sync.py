from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from domain.domain.ledger import ContractKey, TradeEvent, fee_fact_for_event
from domain.domain.performance.cash_conversion import (
    HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
    MAX_HISTORICAL_CARRY_FORWARD_DISTANCE_MS,
    validate_observed_cash_conversion,
)
from src.application.cash_conversion import build_cash_conversion
from src.application.ledger import api as ledger_api
from src.application.ledger.order_fee_migration import (
    _assigned_after_by_account,
    _conversion_for_amount,
    enrich_order_fees,
)
from src.application.ledger.order_fee_semantics import zero_option_fee_lifecycle_reason
from src.application.ledger.interventions import persist_manual_order_identity_binding
from src.application.ledger.position_projection_runtime import run_position_projection_forced_full
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import persist_trade_event_object
from src.application.positions.assigned_stock_view import build_assigned_stock_view
from src.application.trades import order_fee_sync as order_fee_sync_module
from src.application.trades.order_fee_sync import recover_order_fee_targets, sync_order_fees


EVENT_MS = 1_780_000_000_000

# The account and date window every fee entry point in this module is called with.
_WINDOW: dict[str, object] = {
    "account": "lx",
    "start_ms": EVENT_MS - 1,
    "end_exclusive_ms": EVENT_MS + 1,
}

# §9.2 step 3: the contract key no longer carries the position side, so the
# short put side travels as the trade side on the raw payload.
_NVDA_KEY = ContractKey.from_values(
    broker="富途",
    account="lx",
    underlying_symbol="NVDA",
    option_type="put",
    strike=100,
    expiration_ymd="2026-06-19",
)

_IBKR_KEY = ContractKey.from_values(
    broker="IBKR",
    account="lx",
    underlying_symbol="NVDA",
    option_type="put",
    strike=100,
    expiration_ymd="2026-06-19",
)


def _trade_event(**overrides: object) -> TradeEvent:
    """Build the bare 富途 NVDA short put trade literal this module repeats."""
    base: dict[str, object] = {
        "event_type": "open",
        "contract_key": _NVDA_KEY,
        "contracts": 1,
        "price": 2.5,
        "currency": "USD",
        "multiplier": 100,
    }
    base.update(overrides)
    return TradeEvent(**base)


def _lifecycle_event(**overrides: object) -> TradeEvent:
    """Build the zero-price lifecycle terminal event this module repeats."""
    base: dict[str, object] = {
        "event_id": "expiry-1",
        "event_type": "expire_close",
        "event_time_ms": EVENT_MS,
        "contract_key": _NVDA_KEY,
        "contracts": 1,
        "price": 0,
        "currency": "USD",
        "source": "option_lifecycle_decision",
        "multiplier": 100,
        "target_lot_id": "lot-1",
    }
    base.update(overrides)
    return TradeEvent(**base)


def _frozen_zero_provenance() -> dict:
    """The legacy 'already frozen as actual zero' payload these cases seed."""
    return {
        # §9.2 step 3: the short put side travels as the trade side.
        "side": "sell",
        "fee_provenance": {"basis": "actual", "amount": "0", "source": "test"},
    }


def _repo_with_bare_option_event(
    tmp_path: Path,
    *,
    with_identity: bool = True,
    event_time_ms: int = EVENT_MS,
) -> SQLiteOptionPositionsRepository:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    repo.upsert_trade_event(
        _trade_event(
            event_id="event-1",
            event_time_ms=event_time_ms,
            source="broker",
            lot_id="lot-1",
            raw_payload={
                # §9.2 step 3: the short put side now travels as the trade side.
                "side": "sell",
                **(
                    {"futu_account_id": "123", "order_id": "order-1"}
                    if with_identity
                    else {}
                ),
            },
        )
    )
    return repo


class _Provider:
    def __init__(self, *, fee_amount: str = "1.230000", dealt_qty: str = "1.000000") -> None:
        self.fee_amount = fee_amount
        self.dealt_qty = dealt_qty
        self.terminal_calls = 0
        self.fee_calls = 0
        self.terminal_kwargs: list[dict] = []

    def fetch_terminal_orders(self, **kwargs):  # type: ignore[no-untyped-def]
        self.terminal_calls += 1
        self.terminal_kwargs.append(dict(kwargs))
        order_id = kwargs["order_ids"][0]
        return {
            order_id: {
                "status": "terminal_with_fill",
                "dealt_qty": self.dealt_qty,
                "currency": "USD",
            }
        }, {}

    def fetch_order_fees(self, **kwargs):  # type: ignore[no-untyped-def]
        self.fee_calls += 1
        order_id = kwargs["order_ids"][0]
        return {
            order_id: {
                "fee_amount": self.fee_amount,
                "fee_details": {"commission": self.fee_amount},
            }
        }, {}


def _expiry_event(
    *,
    order_id: str | None = None,
    broker_execution: bool = False,
    settlement_observation: bool = False,
) -> TradeEvent:
    if settlement_observation:
        raw_payload = {
            "schema_version": "lifecycle_terminal_event.v2",
            "source_type": "broker_settlement_observation",
            "close_type": "expire_auto_close",
            "stock_settlement": {},
        }
        source = "lifecycle_reconciliation"
    elif order_id is not None or broker_execution:
        raw_payload = {
            "futu_account_id": "123",
            "source_type": (
                "system_trade_event" if broker_execution else "broker_trade_event"
            ),
            "source_deal_id": "expiry-deal-1",
        }
        if order_id is not None:
            raw_payload["order_id"] = order_id
        source = "opend_push"
    else:
        raw_payload = {"source_type": "system_trade_event"}
        source = "option_lifecycle_decision"
    # §9.2 step 3: the contract key no longer carries the position side, so the
    # short put side travels as the trade side (close of a short put -> buy).
    raw_payload = {"side": "buy", **raw_payload}
    return _lifecycle_event(source=source, raw_payload=raw_payload)


def _assignment_event() -> TradeEvent:
    return _lifecycle_event(
        event_id="assignment-1",
        event_type="assignment",
        raw_payload={
            "side": "buy",
            "stock_settlement": {
                "side": "buy",
                "shares": 100,
                "price": 100,
                "currency": "USD",
            }
        },
    )


@pytest.mark.parametrize("fee_amount", ["0.000000", "1.230000"])
def test_fee_sync_dry_run_is_read_only_and_apply_persists_actual_fee(
    tmp_path: Path,
    fee_amount: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    provider = _Provider(fee_amount=fee_amount)
    kwargs = _WINDOW | {
        "provider": provider,
        "observed_at_ms": EVENT_MS + 10,
        "futu_account_id": "123",
        "max_orders": 400,
    }

    preview = sync_order_fees(repo, apply=False, **kwargs)

    assert preview["actual_observation_count"] == 1
    assert fee_fact_for_event(TradeEvent.from_dict(repo.list_trade_events()[0])).basis.value == "missing"
    with repo._connect() as conn:  # noqa: SLF001 - dry-run schema proof
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='broker_fee_enrichment_audit'"
        ).fetchone() is None

    read_events = repo.list_trade_events
    transactional_reads = []

    def observe_read(*, conn=None):
        if conn is not None and conn.in_transaction:
            transactional_reads.append(conn)
        return read_events(conn=conn)

    monkeypatch.setattr(repo, "list_trade_events", observe_read)
    applied = sync_order_fees(repo, apply=True, **kwargs)

    event = TradeEvent.from_dict(repo.list_trade_events()[0])
    fee = fee_fact_for_event(event)
    assert applied["migration"]["status_counts"] == {"committed": 1}
    assert not transactional_reads
    assert fee.basis.value == "actual"
    assert str(fee.amount) == fee_amount
    assert event.fees == Decimal(fee_amount)
    assert event.raw_payload["fee_provenance"]["source"] == "opend.order_fee_query"
    with repo._connect() as conn:  # noqa: SLF001 - audit proof
        assert conn.execute("SELECT COUNT(*) FROM broker_fee_enrichment_audit").fetchone()[0] == 1


def test_bound_order_identity_flows_into_existing_fee_sync(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path, with_identity=False)
    legacy_fee = {"basis": "missing", "reason": "legacy top-level evidence"}
    with repo._connect() as conn:  # noqa: SLF001 - byte-level compatibility fixture
        row = conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["legacy_extension"] = {"keep": True}
        payload["fee_provenance"] = legacy_fee
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), "event-1"),
        )
    run_position_projection_forced_full(repo)
    persist_manual_order_identity_binding(
        repo,
        target_event_id="event-1",
        overrides={"futu_account_id": "123", "order_id": "order-1"},
        repair_reason="OpenD manual evidence: deal-1",
    )
    kwargs = _WINDOW | {
        "observed_at_ms": EVENT_MS + 10,
        "allowed_futu_account_ids": ("123",),
    }

    preview = sync_order_fees(repo, provider=_Provider(), apply=False, **kwargs)
    applied = sync_order_fees(repo, provider=_Provider(), apply=True, **kwargs)
    converged_provider = _Provider()
    converged = sync_order_fees(
        repo,
        provider=converged_provider,
        apply=False,
        **(kwargs | {"observed_at_ms": EVENT_MS + 20}),
    )
    with repo._connect() as conn:  # noqa: SLF001 - byte-level compatibility proof
        row = conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()
        after_sync_json = str(row["event_json"])
        after_sync = json.loads(after_sync_json)
    source_generation = repo.read_position_projection_source_state()["source_generation"]
    retry = persist_manual_order_identity_binding(
        repo,
        target_event_id="event-1",
        overrides={"futu_account_id": "123", "order_id": "order-1"},
        repair_reason="OpenD manual evidence: deal-1",
    )

    assert preview["actual_observation_count"] == 1
    assert applied["migration"]["status_counts"] == {"committed": 1}
    assert converged["selected_order_count"] == 0
    assert converged["actual_observation_count"] == 0
    assert converged_provider.terminal_calls == converged_provider.fee_calls == 0
    assert after_sync["legacy_extension"] == {"keep": True}
    assert after_sync["fee_provenance"] == legacy_fee
    assert after_sync["raw_payload"]["order_identity_provenance"]["source"] == (
        "manual_trade_event_repair"
    )
    assert after_sync["raw_payload"]["fee_provenance"]["basis"] == "actual"
    assert retry["mode"] == "no_op"
    with repo._connect() as conn:  # noqa: SLF001 - no-op byte proof
        assert conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?",
            ("event-1",),
        ).fetchone()["event_json"] == after_sync_json
    assert repo.read_position_projection_source_state()["source_generation"] == source_generation


def test_order_backed_expiry_reaches_actual_fee_provider(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "expiry-order.sqlite3")
    repo.upsert_trade_event(_expiry_event(order_id="expiry-order-1"))
    provider = _Provider(fee_amount="0.50")

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=EVENT_MS + 10, allowed_futu_account_ids=("123",),
    )

    assert receipt["actual_observation_count"] == 1
    assert provider.terminal_calls == provider.fee_calls == 1


def test_exact_fee_sync_changes_only_target_order_without_date_range(
    tmp_path: Path,
) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    target = TradeEvent.from_dict(repo.list_trade_events()[0])
    repo.upsert_trade_event(
        replace(
            target,
            event_id="event-2",
            lot_id="lot-2",
            # §9.2 step 3: keep the trade side the source event declares; only
            # the broker order identity is being overridden here.
            raw_payload={
                **target.raw_payload,
                "futu_account_id": "123",
                "order_id": "order-2",
            },
        )
    )
    with repo._connect() as conn:  # noqa: SLF001 - byte-level isolation proof
        other_before = conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?",
            ("event-2",),
        ).fetchone()["event_json"]
    provider = _Provider()

    receipt = sync_order_fees(
        repo,
        account="lx",
        provider=provider,
        apply=True,
        observed_at_ms=EVENT_MS + 10,
        target_identity=("富途", "lx", "123", "order-1"),
    )

    events = {
        row["event_id"]: TradeEvent.from_dict(row)
        for row in repo.list_trade_events()
    }
    assert fee_fact_for_event(events["event-1"]).basis.value == "actual"
    assert fee_fact_for_event(events["event-2"]).basis.value == "missing"
    assert receipt["start_ms"] is receipt["end_exclusive_ms"] is None
    assert receipt["migration"]["newly_frozen_estimated_event_count"] == 0
    assert provider.terminal_kwargs[0]["exact"] is True
    with repo._connect() as conn:  # noqa: SLF001 - byte-level isolation proof
        assert conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?",
            ("event-2",),
        ).fetchone()["event_json"] == other_before
        assert conn.execute(
            "SELECT COUNT(*) FROM broker_fee_enrichment_audit"
        ).fetchone()[0] == 1


def test_exact_fee_sync_queries_complete_broker_day_for_millisecond_fill(
    tmp_path: Path,
) -> None:
    event_time_ms = 1_789_126_473_793
    repo = _repo_with_bare_option_event(tmp_path, event_time_ms=event_time_ms)
    provider = _Provider()

    sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=event_time_ms + 10, target_identity=("富途", "lx", "123", "order-1"),
    )

    assert provider.terminal_kwargs[0]["start"] == "2026-09-11 00:00:00"
    assert provider.terminal_kwargs[0]["end"] == "2026-09-11 23:59:59"
    assert provider.terminal_kwargs[0]["exact"] is True


def test_exact_fee_sync_uses_complete_order_group_across_dates(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    first = TradeEvent.from_dict(repo.list_trade_events()[0])
    repo.upsert_trade_event(
        replace(
            first,
            event_id="event-2",
            event_time_ms=EVENT_MS + 86_400_000,
            lot_id="lot-2",
        )
    )
    provider = _Provider(dealt_qty="2")

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=True,
        observed_at_ms=EVENT_MS + 86_400_010, target_identity=("富途", "lx", "123", "order-1"),
    )

    events = [TradeEvent.from_dict(row) for row in repo.list_trade_events()]
    assert receipt["migration"]["status_counts"] == {"committed": 1}
    assert all(fee_fact_for_event(event).basis.value == "actual" for event in events)
    assert provider.terminal_kwargs[0]["start"] != provider.terminal_kwargs[0]["end"]


def test_exact_fee_sync_skips_provider_when_target_is_already_actual(
    tmp_path: Path,
) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    sync_order_fees(
        repo, **_WINDOW, provider=_Provider(), apply=True,
        observed_at_ms=EVENT_MS + 10, target_identity=("富途", "lx", "123", "order-1"),
    )
    provider = _Provider()

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=True,
        observed_at_ms=EVENT_MS + 20, target_identity=("富途", "lx", "123", "order-1"),
    )

    assert provider.terminal_calls == provider.fee_calls == 0
    assert receipt["reason_counts"] == {"already_actual": 1}


def test_fee_enrichment_does_not_reissue_invalid_cash_conversion() -> None:
    prior = build_cash_conversion(
        cash_fact_id="option_fee_cash:event-1",
        amount=Decimal("-1"),
        currency="USD",
        fx_payload={
            "rates": {"USDCNY": "7.2"},
            "timestamp": datetime.fromtimestamp(EVENT_MS / 1000, tz=timezone.utc).isoformat(),
        },
        effective_at_ms=EVENT_MS,
        observed_at_ms=EVENT_MS + 1,
    )
    prior["fx_rate"] = "99"

    conversion = _conversion_for_amount(
        fact_id="option_fee_cash:event-1",
        amount=Decimal("-1.23"),
        currency="USD",
        effective_at_ms=EVENT_MS,
        previous=prior,
        previous_amount=Decimal("-1"),
        applied_at_ms=EVENT_MS + 10,
    )
    assert conversion["status"] == "pending"
    assert conversion["amount_cny"] is None


def test_fee_enrichment_preserves_valid_carry_forward_conversion() -> None:
    rate_time_ms = EVENT_MS - 3 * 86_400_000
    prior = build_cash_conversion(
        cash_fact_id="option_fee_cash:event-1",
        amount=Decimal("-1"),
        currency="USD",
        fx_payload={
            "rates": {"USDCNY": "7.2"},
            "timestamp": datetime.fromtimestamp(rate_time_ms / 1000, tz=timezone.utc).isoformat(),
        },
        effective_at_ms=EVENT_MS,
        observed_at_ms=EVENT_MS + 1,
        rate_source="pbc_central_parity",
        rate_source_id="pbc:usd-cny:prior-business-day",
        rate_evidence_fact_id="fxrate:pbc:usd-cny:prior-business-day",
        method=HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
        max_rate_distance_ms=MAX_HISTORICAL_CARRY_FORWARD_DISTANCE_MS,
    )

    conversion = _conversion_for_amount(
        fact_id="option_fee_cash:event-1",
        amount=Decimal("-1.23"),
        currency="USD",
        effective_at_ms=EVENT_MS,
        previous=prior,
        previous_amount=Decimal("-1"),
        applied_at_ms=EVENT_MS + 10,
    )
    converted, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id="option_fee_cash:event-1",
        native_amount=Decimal("-1.23"),
        native_currency="USD",
        effective_at_ms=EVENT_MS,
    )
    assert issue is None
    assert converted == Decimal("-8.856000")
    assert conversion["method"] == HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD


def test_expiry_without_executed_order_is_frozen_as_actual_zero(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "expiry-writer.sqlite3")
    expiry = _expiry_event()
    persist_trade_event_object(
        repo,
        _trade_event(
            event_id="open-for-expiry",
            event_time_ms=EVENT_MS - 1,
            source="manual",
            lot_id="lot-1",
            raw_payload={"side": "sell"},
        ),
    )

    persist_trade_event_object(repo, expiry)

    event = next(
        TradeEvent.from_dict(row)
        for row in repo.list_trade_events()
        if row["event_id"] == "expiry-1"
    )
    fee = fee_fact_for_event(event)
    assert fee.basis.value == "actual"
    assert fee.amount == 0
    provenance = event.raw_payload["fee_provenance"]
    assert provenance["source"] == "option_expiry_lifecycle"
    assert provenance["reason"] == "expired_without_executed_order"
    conversion = event.raw_payload["cash_conversions"]["option_fee_cash"]
    assert conversion["status"] == "observed"
    assert conversion["method"] == "zero_identity"


def test_broker_settlement_expiry_is_frozen_as_actual_zero(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "settled-expiry.sqlite3")
    expiry = _expiry_event(settlement_observation=True)
    persist_trade_event_object(
        repo,
        _trade_event(
            event_id="open-for-settled-expiry",
            event_time_ms=EVENT_MS - 1,
            source="manual",
            lot_id="lot-1",
            raw_payload={"side": "sell"},
        ),
    )

    persist_trade_event_object(repo, expiry)

    event = next(
        TradeEvent.from_dict(row)
        for row in repo.list_trade_events()
        if row["event_id"] == "expiry-1"
    )
    fee = fee_fact_for_event(event)
    assert fee.basis.value == "actual"
    assert fee.amount == 0
    assert event.raw_payload["fee_provenance"]["reason"] == (
        "expired_without_executed_order"
    )
    assert zero_option_fee_lifecycle_reason(
        replace(
            expiry,
            raw_payload=expiry.raw_payload
            | {"stock_settlement": {"side": "buy", "shares": 100}},
        )
    ) is None


def test_legacy_assignment_migrates_to_actual_zero(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "assignment-migration.sqlite3")
    assignment = _assignment_event()
    repo.upsert_trade_event(
        _trade_event(
            event_id="open-for-assignment",
            event_time_ms=EVENT_MS - 1,
            source="legacy",
            lot_id="lot-1",
            raw_payload=_frozen_zero_provenance(),
        )
    )
    repo.upsert_trade_event(assignment)

    receipt = enrich_order_fees(repo, **_WINDOW, apply=True, applied_at_ms=EVENT_MS + 10)

    assert receipt["status_counts"] == {"committed": 1}
    event = next(
        TradeEvent.from_dict(row)
        for row in repo.list_trade_events()
        if row["event_id"] == "assignment-1"
    )
    fee = fee_fact_for_event(event)
    assert fee.basis.value == "actual"
    assert fee.amount == 0
    assert event.raw_payload["fee_provenance"] == {
        "basis": "actual",
        "amount": "0",
        "source": "option_assignment_lifecycle",
        "reason": "assignment_without_option_trade",
        "frozen_at_ms": EVENT_MS + 10,
    }


def test_assigned_view_keeps_converged_covered_calls_after_fee_migration(
    tmp_path: Path,
) -> None:
    """The migration's account filter must read the converged lot payload.

    ``repo.list_position_lots`` hands back the stored payload untouched, and a
    converged row carries ``account`` only under ``contract_key``. A flat read
    there drops every lot, so the assigned-stock view the fee migration
    finalises loses its covered-call allocations.
    """
    repo = SQLiteOptionPositionsRepository(tmp_path / "assigned-view.sqlite3")
    ledger_api.record_manual_position_open(
        repo,
        broker="富途", account="lx", symbol="NVDA", option_type="put", side="short",
        contracts=2, currency="USD", strike=100, multiplier=100, expiration_ymd="2026-08-21",
        premium_per_share=2, opened_at_ms=1_000,
    )
    put_id = repo.list_position_lots()[0]["record_id"]
    ledger_api.record_manual_assignment(
        repo, lot_id=put_id, contracts_to_close=2,
        stock_side="buy", stock_qty=200, stock_price=100, as_of_ms=2_000,
    )
    stock_id = build_assigned_stock_view(
        repo, account="lx", as_of_ms=2_000
    )["assigned_stock_lots"][0]["stock_lot_id"]
    ledger_api.record_manual_position_open(
        repo,
        broker="富途", account="lx", symbol="NVDA", option_type="call", side="short",
        contracts=2, currency="USD", strike=110, multiplier=100, expiration_ymd="2026-08-21",
        premium_per_share=2, opened_at_ms=3_000,
        strategy_snapshot={"source_stock_lot_id": stock_id},
    )
    # Premise: the newest row is the call lot, stored in the converged shape.
    assert "account" not in repo.list_position_lots()[0]["fields"]

    view = _assigned_after_by_account(
        repo, conn=None, accounts=["lx"], as_of_ms=3_000
    )["lx"]

    assert [row["shares"] for row in view["covered_call_allocations"]] == [200]


def test_legacy_expiry_without_executed_order_migrates_to_actual_zero(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "expiry-migration.sqlite3")
    expiry = _expiry_event()
    repo.upsert_trade_event(
        _trade_event(
            event_id="legacy-open-for-expiry",
            event_time_ms=EVENT_MS - 2,
            source="legacy",
            lot_id="lot-1",
            raw_payload=_frozen_zero_provenance(),
        )
    )
    repo.upsert_trade_event(expiry)

    receipt = enrich_order_fees(repo, **_WINDOW, apply=True, applied_at_ms=EVENT_MS + 10)

    assert receipt["status_counts"] == {"committed": 1}
    assert receipt["basis_counts"] == {"actual": 1, "estimated": 0, "missing": 0}
    assert receipt["reason_counts"] == {}
    event = next(
        TradeEvent.from_dict(row)
        for row in repo.list_trade_events()
        if row["event_id"] == "expiry-1"
    )
    assert fee_fact_for_event(event).basis.value == "actual"
    assert event.raw_payload["fee_provenance"]["reason"] == (
        "expired_without_executed_order"
    )
    assert event.raw_payload["cash_conversions"]["option_fee_cash"]["status"] == (
        "observed"
    )


def test_broker_expiry_without_order_identity_stays_missing(
    tmp_path: Path,
) -> None:
    expiry = _expiry_event(broker_execution=True)
    writer_repo = SQLiteOptionPositionsRepository(tmp_path / "broker-expiry-writer.sqlite3")
    writer_repo.upsert_trade_event(
        _trade_event(
            event_id="broker-open-for-expiry",
            event_time_ms=EVENT_MS - 2,
            source="legacy",
            lot_id="lot-1",
            raw_payload=_frozen_zero_provenance(),
        )
    )

    persist_trade_event_object(writer_repo, expiry)

    persisted = next(
        TradeEvent.from_dict(row)
        for row in writer_repo.list_trade_events()
        if row["event_id"] == "expiry-1"
    )
    fee = fee_fact_for_event(persisted)
    assert fee.basis.value == "missing"
    assert fee.reason == "broker_order_identity_missing"
    provider = _Provider()
    sync_receipt = sync_order_fees(
        writer_repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=EVENT_MS + 10, allowed_futu_account_ids=("123",),
    )
    assert sync_receipt["reason_counts"] == {"order_identity_missing": 1}
    assert provider.terminal_calls == provider.fee_calls == 0

    migration_repo = SQLiteOptionPositionsRepository(
        tmp_path / "broker-expiry-migration.sqlite3"
    )
    migration_repo.upsert_trade_event(expiry)
    migration_receipt = enrich_order_fees(
        migration_repo, **_WINDOW, apply=True, applied_at_ms=EVENT_MS + 10,
    )
    assert migration_receipt["unit_count"] == 0
    migrated = TradeEvent.from_dict(migration_repo.list_trade_events()[0])
    assert fee_fact_for_event(migrated).basis.value == "missing"


def test_fee_sync_rejects_quantity_mismatch_before_fee_query(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    provider = _Provider(dealt_qty="2.000000")

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=EVENT_MS + 10, futu_account_id="123",
    )

    assert provider.terminal_calls == 1
    assert provider.fee_calls == 0
    assert receipt["actual_observation_count"] == 0
    assert receipt["reason_counts"]["option_order_quantity_mismatch"] == 1


def test_formula_migration_groups_split_close_by_writer_order_group() -> None:
    from src.application.ledger.order_fee_migration import _formula_option_groups, _unit_identity

    events = tuple(
        _trade_event(
            event_id=f"close-{index}",
            event_type="close",
            event_time_ms=EVENT_MS,
            price=1,
            source="manual",
            raw_payload={"fee_order_group_id": "close-both"},
        )
        for index in (1, 2)
    )

    assert _formula_option_groups(events) == {
        _unit_identity("writer", ("富途", "lx", "", "close-both")): events,
    }


def test_non_futu_event_stays_missing_and_never_reaches_provider(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "non-futu.sqlite3")
    event = _trade_event(
        event_id="ibkr-event",
        event_time_ms=EVENT_MS,
        contract_key=_IBKR_KEY,
        source="broker",
        lot_id="ibkr-lot",
        raw_payload={
            # §9.2 step 3: the short put side travels as the trade side.
            "side": "sell",
            "futu_account_id": "123",
            "order_id": "order-1",
        },
    )
    persist_trade_event_object(repo, event)
    provider = _Provider()

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=EVENT_MS + 10, allowed_futu_account_ids=("123",),
    )

    persisted = TradeEvent.from_dict(repo.list_trade_events()[0])
    assert fee_fact_for_event(persisted).basis.value == "missing"
    assert provider.terminal_calls == provider.fee_calls == 0
    assert receipt["reason_counts"] == {"unsupported_broker_fee_schedule": 1}


def test_fee_sync_only_queries_configured_provider_accounts(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    provider = _Provider()

    receipt = sync_order_fees(
        repo, **_WINDOW, provider=provider, apply=False,
        observed_at_ms=EVENT_MS + 10, allowed_futu_account_ids=("999",),
    )

    assert receipt["selected_order_count"] == 0
    assert receipt["outside_scope_order_count"] == 1
    assert receipt["provider_call_count"] == 0
    assert provider.terminal_calls == provider.fee_calls == 0
    assert receipt["reason_counts"] == {"provider_account_outside_scope": 1}


def test_fee_sync_rate_limits_combined_provider_calls(tmp_path: Path, monkeypatch) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "rate-limit.sqlite3")
    candidates = [
        {
            "broker": "富途",
            "account": "lx",
            "futu_account_id": "123",
            "order_id": f"order-{index}",
            "identity_sha256": f"hash-{index}",
            "oldest_event_time_ms": EVENT_MS,
            "row_count": 1,
            "event_kind": "option_trade",
            "quantity": 1,
            "currency": "USD",
            "sort_key": f"{EVENT_MS:020d}:{index:05d}",
        }
        for index in range(2001)
    ]
    monkeypatch.setattr(
        order_fee_sync_module,
        "_select_candidates",
        lambda *_args, **_kwargs: (candidates, []),
    )

    class BatchProvider:
        def fetch_terminal_orders(self, **kwargs):  # type: ignore[no-untyped-def]
            return {
                order_id: {
                    "status": "terminal_with_fill",
                    "dealt_qty": "1",
                    "currency": "USD",
                }
                for order_id in kwargs["order_ids"]
            }, {}

        def fetch_order_fees(self, **kwargs):  # type: ignore[no-untyped-def]
            return {
                order_id: {"fee_amount": "1", "fee_details": {}}
                for order_id in kwargs["order_ids"]
            }, {}

    sleeps: list[float] = []
    receipt = sync_order_fees(
        repo, **_WINDOW, provider=BatchProvider(), apply=False,
        observed_at_ms=EVENT_MS + 10, allowed_futu_account_ids=("123",),
        sleep_fn=sleeps.append,
    )

    assert receipt["provider_call_count"] == 12
    assert receipt["provider_fee_call_count"] == 6
    assert sleeps == [30.0]


@pytest.mark.parametrize(
    ("event_kind", "dealt_quantity", "reason"),
    [
        ("assigned_stock_sale", "1", "order_event_kind_changed_after_admission"),
        ("option_trade", "2", "order_quantity_changed_after_admission"),
    ],
)
def test_migration_rechecks_admitted_event_kind_and_quantity(
    tmp_path: Path,
    event_kind: str,
    dealt_quantity: str,
    reason: str,
) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    observation = {
        "broker": "富途",
        "account": "lx",
        "futu_account_id": "123",
        "order_id": "order-1",
        "fee_amount": "1.23",
        "currency": "USD",
        "event_kind": event_kind,
        "dealt_quantity": dealt_quantity,
        "observed_at_ms": EVENT_MS + 10,
    }

    receipt = enrich_order_fees(
        repo, **_WINDOW, actual_fees=(observation,), apply=False, applied_at_ms=EVENT_MS + 10,
    )

    assert receipt["reason_counts"][reason] == 1
    assert receipt["unit_count"] == 0
    event = TradeEvent.from_dict(repo.list_trade_events()[0])
    assert fee_fact_for_event(event).basis.value == "missing"


def test_migration_reports_idempotent_actual_noop_by_event_kind(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    observation = {
        "broker": "富途",
        "account": "lx",
        "futu_account_id": "123",
        "order_id": "order-1",
        "fee_amount": "1.23",
        "currency": "USD",
        "event_kind": "option_trade",
        "dealt_quantity": "1",
        "observed_at_ms": EVENT_MS + 10,
    }
    enrich_order_fees(
        repo, **_WINDOW, actual_fees=(observation,), apply=True, applied_at_ms=EVENT_MS + 10,
    )

    receipt = enrich_order_fees(
        repo, **_WINDOW, actual_fees=(observation,), apply=False, applied_at_ms=EVENT_MS + 20,
    )

    assert receipt["status_counts"] == {"no_op": 1}
    assert receipt["status_counts_by_event_kind"] == {"option_trade": {"no_op": 1}}
    expected = {"actual": 1, "estimated": 0, "missing": 0}
    assert receipt["basis_counts"] == expected
    assert receipt["basis_counts_by_event_kind"] == {"option_trade": expected}
    assert receipt["fee_basis_event_counts_before"] == {
        "total": expected,
        "option_trade": expected,
    }
    assert receipt["fee_basis_event_counts_after"] == {
        "total": expected,
        "option_trade": expected,
    }
    assert receipt["newly_frozen_estimated_event_count"] == 0


def test_formula_preview_reports_effective_fee_basis_coverage(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)

    receipt = enrich_order_fees(repo, **_WINDOW, apply=False, applied_at_ms=EVENT_MS + 10)

    assert receipt["fee_basis_event_counts_before"] == {
        "total": {"actual": 0, "estimated": 0, "missing": 1},
        "option_trade": {"actual": 0, "estimated": 0, "missing": 1},
    }
    assert receipt["fee_basis_event_counts_after"] == {
        "total": {"actual": 0, "estimated": 1, "missing": 0},
        "option_trade": {"actual": 0, "estimated": 1, "missing": 0},
    }
    assert receipt["basis_counts"] == {"actual": 0, "estimated": 1, "missing": 0}
    assert receipt["newly_frozen_estimated_event_count"] == 1


def test_migration_receipt_counts_all_existing_fee_bases_by_event_kind(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "mixed-bases.sqlite3")
    for event_id, basis, fees in (
        ("actual-option", "actual", 1.0),
        ("estimated-option", "estimated", 0.0),
    ):
        repo.upsert_trade_event(
            _trade_event(
                event_id=event_id,
                event_time_ms=EVENT_MS,
                source="test",
                fees=fees,
                lot_id=f"lot-{event_id}",
                raw_payload={
                    # §9.2 step 3: the short put side travels as the trade side.
                    "side": "sell",
                    "fee_provenance": {
                        "basis": basis,
                        "amount": "1.000000",
                        "source": "test",
                    }
                },
            )
        )
    repo.upsert_assigned_stock_event(
        {
            "stock_event_id": "missing-stock-sale",
            "event_type": "sale",
            "trade_time_ms": EVENT_MS,
            "account": "lx",
            "broker": "富途",
            "symbol": "NVDA",
            "currency": "USD",
            "shares": 100,
            "price": 105,
            "fees": 0,
            "fee_provenance": {
                "basis": "missing",
                "source": "test",
                "reason": "provider_fee_unavailable",
            },
        }
    )

    receipt = enrich_order_fees(repo, **_WINDOW, apply=False, applied_at_ms=EVENT_MS + 10)

    expected = {
        "total": {"actual": 1, "estimated": 1, "missing": 1},
        "option_trade": {"actual": 1, "estimated": 1, "missing": 0},
        "assigned_stock_sale": {"actual": 0, "estimated": 0, "missing": 1},
    }
    assert receipt["fee_basis_event_counts_before"] == expected
    assert receipt["fee_basis_event_counts_after"] == expected
    assert receipt["basis_counts"] == expected["total"]
    assert receipt["basis_counts_by_event_kind"] == {
        key: value for key, value in expected.items() if key != "total"
    }


def test_formula_migration_reports_unsupported_broker_instead_of_silent_skip(
    tmp_path: Path,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "unsupported-formula.sqlite3")
    repo.upsert_trade_event(
        _trade_event(
            event_id="ibkr-bare",
            event_time_ms=EVENT_MS,
            contract_key=_IBKR_KEY,
            source="broker",
            lot_id="ibkr-bare-lot",
        )
    )

    receipt = enrich_order_fees(repo, **_WINDOW, apply=False, applied_at_ms=EVENT_MS + 10)

    assert receipt["unit_count"] == 0
    assert receipt["reason_counts"] == {"unsupported_broker_fee_schedule": 1}


def test_migration_rollback_receipt_redacts_exception_message(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from src.application.ledger import order_fee_migration as migration

    repo = _repo_with_bare_option_event(tmp_path)
    monkeypatch.setattr(
        migration,
        "_apply_unit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("secret-order-id=/private/path")
        ),
    )

    receipt = enrich_order_fees(repo, **_WINDOW, apply=True, applied_at_ms=EVENT_MS + 10)

    outcome = receipt["outcomes"][0]
    assert outcome["reason"] == "fee_enrichment_unit_rolled_back"
    assert outcome["error_type"] == "RuntimeError"
    assert "secret-order-id" not in str(receipt)


def test_listener_fee_cycle_counts_ledger_outcomes_and_redacts_errors() -> None:
    from src.application.trades.auto_intake import _run_fee_sync_cycle

    receipts = iter(
        [
            {
                "target_identity_sha256": "actual-hash",
                "reason_counts": {},
                "migration": {"status_counts": {"committed": 1}},
            },
            {
                "target_identity_sha256": "pending-hash",
                "reason_counts": {"fee_pending": 1},
            },
        ]
    )

    def sync_fn(*_args, **_kwargs):
        target = _kwargs["target_identity"]
        if target[-1] == "order-secret":
            raise RuntimeError("secret-order-id=/private/path")
        return next(receipts)

    status, rows = _run_fee_sync_cycle(
        repo=object(),
        provider=object(),
        targets=[
            ("富途", "lx", "123", "order-actual"),
            ("富途", "lx", "123", "order-pending"),
            ("富途", "lx", "123", "order-secret"),
        ],
        apply_changes=True,
        observed_at_ms=EVENT_MS,
        sync_fn=sync_fn,
    )

    assert status == {
        "attempted_at_ms": EVENT_MS,
        "target_count": 3,
        "actual_count": 1,
        "already_actual_count": 0,
        "pending_count": 1,
        "failed_count": 1,
        "reason_counts": {"fee_pending": 1, "fee_sync_failed": 1},
        "last_error": "fee_sync_failed",
        "last_error_type": "RuntimeError",
    }
    assert "secret-order-id" not in str(rows)


def test_empty_backfill_does_not_overwrite_last_fee_cycle() -> None:
    from src.application.trades.auto_intake import _update_status_from_backfill

    last_fee_sync = {"actual_count": 1, "last_error": None}
    status = _update_status_from_backfill(
        {"last_fee_sync": last_fee_sync},
        {"diagnostics": {}, "applied_count": 0},
    )

    assert status["last_fee_sync"] == last_fee_sync


@pytest.mark.parametrize("failure", ["pending", "query_failed"])
def test_fee_recovery_reopens_old_pending_order_from_ledger(tmp_path: Path, failure: str) -> None:
    old_event_ms = int(datetime(2020, 1, 2, tzinfo=timezone.utc).timestamp() * 1000)
    repo = _repo_with_bare_option_event(tmp_path, event_time_ms=old_event_ms)
    selection = recover_order_fee_targets(repo, account="lx", allowed_futu_account_ids=["123"], max_orders=1)
    target = selection["targets"][0]

    class PendingProvider(_Provider):
        def fetch_order_fees(self, **kwargs):
            if failure == "query_failed":
                raise RuntimeError("temporary failure")
            return {}, {}

    first = sync_order_fees(repo, account="lx", provider=PendingProvider(), apply=True, observed_at_ms=EVENT_MS, target_identity=target)
    assert first["actual_observation_count"] == 0
    restarted = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    retry = recover_order_fee_targets(
        restarted, account="lx", allowed_futu_account_ids=["123"],
        selection_after=selection["selection_cursor"]["after"], max_orders=1,
    )
    assert retry["targets"] == [target]
    provider = _Provider()
    sync_order_fees(restarted, account="lx", provider=provider, apply=True, observed_at_ms=EVENT_MS + 1, target_identity=target)

    final = restarted.list_trade_events()
    assert len(final) == 1
    assert final[0]["event_id"] == "event-1"
    assert fee_fact_for_event(TradeEvent.from_dict(final[0])).basis.value == "actual"
    assert provider.terminal_kwargs[0]["start"].startswith("2020-01-02")
    assert recover_order_fee_targets(restarted, account="lx")["targets"] == []


def test_fee_recovery_round_robin_preserves_scope_and_retries_pending(tmp_path: Path) -> None:
    repo = _repo_with_bare_option_event(tmp_path)
    event = TradeEvent.from_dict(repo.list_trade_events()[0])
    for number, physical_account in ((2, "123"), (3, "456")):
        repo.upsert_trade_event(replace(
            event, event_id=f"event-{number}", lot_id=f"lot-{number}",
            event_time_ms=EVENT_MS + number,
            raw_payload={"futu_account_id": physical_account, "order_id": f"order-{number}"},
        ))
    cursor = None
    order_ids = []
    for _ in range(3):
        recovered = recover_order_fee_targets(
            SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3"),
            account="lx", allowed_futu_account_ids=["123"], selection_after=cursor, max_orders=1,
        )
        assert recovered["candidate_count"] == 2
        order_ids.append(recovered["targets"][0][3])
        cursor = recovered["selection_cursor"]["after"]
    assert order_ids == ["order-1", "order-2", "order-1"]
    assert recover_order_fee_targets(repo, account="sy")["targets"] == []


def test_fee_pass_reuses_decoded_events_and_refreshes_next_pass(monkeypatch):
    from src.application.trades.auto_intake import _run_fee_sync_cycle

    event = _trade_event(
        event_id="one", event_time_ms=EVENT_MS, source="broker", lot_id="lot",
        raw_payload={"side": "sell", "order_id": "first", "futu_account_id": "123"},
    )
    second = replace(event, event_id="two", raw_payload={**event.raw_payload, "order_id": "second"})
    other = replace(event, event_id="three", contract_key=replace(_NVDA_KEY, account="sy"))
    rows = [event.to_dict(), second.to_dict(), other.to_dict(), {}]
    repo = SimpleNamespace(list_trade_events=lambda: rows, list_assigned_stock_events=lambda: [])
    monkeypatch.setattr(order_fee_sync_module, "enrich_order_fees", lambda *a, **kw: {})
    decoded = []
    decode = TradeEvent.from_dict

    def counted(row):
        decoded.append(row.get("event_id"))
        return decode(row)

    monkeypatch.setattr(TradeEvent, "from_dict", staticmethod(counted))
    targets = [("富途", "lx", "123", order) for order in ("first", "second")]
    _, receipts = _run_fee_sync_cycle(
        repo=repo, provider=None, targets=targets, apply_changes=False, observed_at_ms=EVENT_MS,
    )
    assert decoded == ["one", "two", "three", None]
    assert [receipt["candidate_order_count"] for receipt in receipts] == [1, 1]

    rows.append(replace(event, event_type="void", event_id="void", target_event_id="one").to_dict())
    history = order_fee_sync_module.preload_fee_selection(repo)
    assert recover_order_fee_targets(repo, account="lx", **history)["targets"] == targets[1:]
    assert recover_order_fee_targets(repo, account="sy", **history)["targets"] == [("富途", "sy", "123", "first")]
    assert len(decoded) == 9


def test_run_fee_sync_cycle_preloads_ledger_once_for_multiple_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application.trades.auto_intake import _run_fee_sync_cycle

    repo = _repo_with_bare_option_event(tmp_path)
    event = TradeEvent.from_dict(repo.list_trade_events()[0])
    repo.upsert_trade_event(replace(
        event, event_id="event-2", lot_id="lot-2", event_time_ms=EVENT_MS + 1,
        raw_payload={"side": "sell", "futu_account_id": "123", "order_id": "order-2"},
    ))

    trade_reads = 0
    stock_reads = 0
    orig_trade_events = repo.list_trade_events
    orig_stock_events = repo.list_assigned_stock_events

    def _count_trades(*args, **kwargs):
        nonlocal trade_reads
        trade_reads += 1
        return orig_trade_events(*args, **kwargs)

    def _count_stocks(*args, **kwargs):
        nonlocal stock_reads
        if kwargs.get("conn") is None:
            stock_reads += 1
        return orig_stock_events(*args, **kwargs)

    monkeypatch.setattr(repo, "list_trade_events", _count_trades)
    monkeypatch.setattr(repo, "list_assigned_stock_events", _count_stocks)

    from src.application.trades import order_fee_sync as fee_sync_mod

    select_preloaded: list[tuple[bool, bool]] = []
    orig_select = fee_sync_mod._select_candidates

    def _spy_select(*args, **kwargs):
        select_preloaded.append((
            kwargs.get("preloaded_trade_rows") is not None,
            kwargs.get("preloaded_stock_rows") is not None,
        ))
        return orig_select(*args, **kwargs)

    monkeypatch.setattr(fee_sync_mod, "_select_candidates", _spy_select)

    class _EmptyProvider(_Provider):
        def fetch_order_fees(self, **_kwargs):
            return {}, {}

    targets = [
        ("富途", "lx", "123", "order-1"),
        ("富途", "lx", "123", "order-2"),
    ]
    summary, receipts = _run_fee_sync_cycle(
        repo=repo,
        provider=_EmptyProvider(),
        targets=targets,
        apply_changes=False,
        observed_at_ms=EVENT_MS + 10,
    )
    assert len(receipts) == 2
    assert summary["failed_count"] == 0
    assert trade_reads == 1
    assert select_preloaded == [(True, True), (True, True)]

    # Also verify preloaded rows still produce full actual observations when provider returns fees.
    summary_actual, receipts_actual = _run_fee_sync_cycle(
        repo=repo,
        provider=_Provider(),
        targets=targets,
        apply_changes=True,
        observed_at_ms=EVENT_MS + 20,
    )
    assert len(receipts_actual) == 2
    assert summary_actual["failed_count"] == 0
    assert summary_actual["actual_count"] == 2
