from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, InvalidOperation, Overflow
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance.cash_conversion import (
    DAILY_CASH_FX_METHOD,
    HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
    MAX_HISTORICAL_CARRY_FORWARD_DISTANCE_MS,
    validate_observed_cash_conversion,
)
from src.application.cash_conversion import build_cash_conversion
from src.application.ledger import writer_trade_events as ledger_writer
from src.application.ledger.commands import record_manual_assignment
from src.application.ledger.manual_trades import persist_manual_open_event
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import persist_trade_event_object
from src.application.positions.workflows import execute_broker_assigned_stock_sale, execute_manual_assigned_stock_sale
from src.application.trades.normalizer import normalize_trade_deal
from src.infrastructure.performance_evidence_sqlite import PerformanceEvidenceSQLiteRepository


TZ = ZoneInfo("Asia/Shanghai")
NOW_MS = int(datetime(2026, 7, 23, 12, 0, tzinfo=TZ).timestamp() * 1000)


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).replace(tzinfo=TZ).timestamp() * 1000)


def _open_nvda_lot(repo) -> None:
    """Persist the short NVDA put this module opens before lifecycle assertions."""
    persist_manual_open_event(
        repo,
        broker="富途", account="lx", symbol="NVDA", option_type="put", side="short",
        contracts=1, currency="USD", strike=100, multiplier=100,
        expiration_ymd="2026-08-21", premium_per_share=2.5,
        opened_at_ms=_ms("2026-07-23T08:00:00"),
    )


def _open_event(event_id: str, *, price: float) -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        event_type="open",
        event_time_ms=_ms("2026-07-03T10:00:00"),
        contract_key=ContractKey.from_values(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=100,
            expiration_ymd="2026-08-21",
                ),
        contracts=1,
        price=price,
        currency="USD",
        source="test",
        multiplier=100,
        fees=0.0,
        lot_id=f"lot-{event_id}",
        # §9.2 step 3: the short put side travels as the trade side.
        raw_payload={"side": "sell"},
    )


def test_trade_write_freezes_cny_and_duplicate_keeps_original_booking_rate(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "output_shared" / "state" / "option_positions.sqlite3")
    event = _open_event("open-1", price=2.0)
    fx_payloads = iter(
        [
            {"rates": {"USDCNY": 7.2}, "timestamp": "2026-07-03T02:00:00+00:00"},
            {"rates": {"USDCNY": 8.0}, "timestamp": "2026-07-04T02:00:00+00:00"},
        ]
    )
    observed_times = iter([_ms("2026-07-03T10:00:01"), _ms("2026-07-04T10:00:00")])
    monkeypatch.setattr(ledger_writer, "load_cash_fx_payload", lambda _repo, **_kwargs: next(fx_payloads))
    monkeypatch.setattr(ledger_writer, "utc_now_ms", lambda: next(observed_times))

    first = persist_trade_event_object(repo, event)
    duplicate = persist_trade_event_object(repo, event)

    assert first.created is True
    assert duplicate.created is False
    stored = repo.list_trade_events()[0]["raw_payload"]["cash_conversions"]
    assert stored["option_trade_cash_gross"]["fx_rate"] == "7.2"
    assert stored["option_trade_cash_gross"]["amount_cny"] == "1440"
    assert stored["option_fee_cash"]["amount_cny"] == "-18.16776"


def test_missing_fx_is_pending_but_zero_cash_needs_no_rate(tmp_path: Path, monkeypatch) -> None:
    pending_repo = SQLiteOptionPositionsRepository(tmp_path / "pending.sqlite3")
    monkeypatch.setattr(ledger_writer, "load_cash_fx_payload", lambda _repo, **_kwargs: {})
    monkeypatch.setattr(ledger_writer, "utc_now_ms", lambda: NOW_MS)
    persist_trade_event_object(pending_repo, _open_event("pending", price=2.0))
    zero = build_cash_conversion(
        cash_fact_id="option_trade_cash_gross:zero",
        amount=0,
        currency="USD",
        fx_payload={},
        effective_at_ms=NOW_MS,
        observed_at_ms=NOW_MS,
    )
    stale = build_cash_conversion(
        cash_fact_id="option_trade_cash_gross:stale",
        amount=200,
        currency="USD",
        fx_payload={"rates": {"USDCNY": 7.2}, "timestamp": "2026-07-20T02:00:00+00:00"},
        effective_at_ms=NOW_MS,
        observed_at_ms=NOW_MS,
    )

    pending = pending_repo.list_trade_events()[0]["raw_payload"]["cash_conversions"]["option_trade_cash_gross"]
    assert pending["status"] == "pending"
    assert pending["amount_cny"] is None
    assert zero["status"] == "observed"
    assert zero["method"] == "zero_identity"
    assert zero["amount_cny"] == "0"
    assert stale["status"] == "pending"
    assert stale["amount_cny"] is None
    assert stale["missing_reason"] == "USDCNY booking FX outside 24h event window"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("conversion_id", "cashfx_forged", "conversion_id_mismatch"),
        ("amount_cny", "999999", "fx_arithmetic_mismatch"),
        ("fx_rate", "-7.2", "fx_rate_invalid"),
        ("fx_rate", "1e999999", "invalid_numeric_contract"),
        ("native_amount", "1e999999", "invalid_numeric_contract"),
        ("amount_cny", "1e999999", "invalid_numeric_contract"),
        ("method", "unknown", "fx_provenance_invalid"),
        ("native_currency", "?", "identity_contract_mismatch"),
        ("rate_timestamp", "2026-07-10T02:00:00+00:00", "rate_timestamp_outside_booking_window"),
    ],
)
def test_observed_cash_conversion_rejects_tampered_contract(
    field: str,
    value: str,
    reason: str,
) -> None:
    effective_at_ms = _ms("2026-07-03T10:00:00")
    conversion = build_cash_conversion(
        cash_fact_id="option_trade_cash_gross:tamper",
        amount=200,
        currency="USD",
        fx_payload={
            "rates": {"USDCNY": 7.2},
            "timestamp": "2026-07-03T02:00:00+00:00",
        },
        effective_at_ms=effective_at_ms,
        observed_at_ms=effective_at_ms + 1_000,
    )
    conversion[field] = value

    amount_cny, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id="option_trade_cash_gross:tamper",
        native_amount=200,
        native_currency="USD",
        effective_at_ms=effective_at_ms,
    )

    assert amount_cny is None
    assert issue == reason


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("rate_timestamp", "2026-07-06T02:00:00+00:00", "fx_provenance_invalid"),
        (
            "rate_timestamp",
            "2026-06-27T01:59:59+00:00",
            "rate_timestamp_outside_booking_window",
        ),
        ("rate_evidence_fact_id", None, "fx_provenance_invalid"),
        ("rate_source", "broker_snapshot", "fx_provenance_invalid"),
    ],
)
def test_historical_business_day_cash_conversion_rejects_invalid_provenance(
    field: str,
    value: str | None,
    reason: str,
) -> None:
    effective_at_ms = _ms("2026-07-05T10:00:00")
    conversion = build_cash_conversion(
        cash_fact_id="option_trade_cash_gross:carry",
        amount=200,
        currency="USD",
        fx_payload={
            "rates": {"USDCNY": 7.2},
            "timestamp": "2026-07-03T01:15:00+00:00",
        },
        effective_at_ms=effective_at_ms,
        observed_at_ms=effective_at_ms + 1_000,
        rate_source="manual_correction",
        rate_source_id="manual:carry:2026-07-05",
        rate_evidence_fact_id="fx-official",
        method=HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
        max_rate_distance_ms=MAX_HISTORICAL_CARRY_FORWARD_DISTANCE_MS,
    )
    conversion[field] = value

    amount_cny, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id="option_trade_cash_gross:carry",
        native_amount=200,
        native_currency="USD",
        effective_at_ms=effective_at_ms,
    )

    assert amount_cny is None
    assert issue == reason


def test_forged_cny_is_rejected_at_conversion_boundary() -> None:
    event = _open_event("forged", price=2.0)
    conversion = build_cash_conversion(
        cash_fact_id="option_trade_cash_gross:forged",
        amount=200,
        currency="USD",
        fx_payload={
            "rates": {"USDCNY": 7.2},
            "timestamp": "2026-07-03T02:00:00+00:00",
        },
        effective_at_ms=event.event_time_ms,
        observed_at_ms=event.event_time_ms + 1_000,
    )
    conversion["amount_cny"] = "999999"
    amount_cny, issue = validate_observed_cash_conversion(
        conversion,
        cash_fact_id="option_trade_cash_gross:forged",
        native_amount=200,
        native_currency="USD",
        effective_at_ms=event.event_time_ms,
    )

    assert amount_cny is None
    assert issue == "fx_arithmetic_mismatch"


def test_assignment_and_assigned_stock_sale_store_their_own_cny_cash(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state_dir = tmp_path / "output_shared" / "state"
    repo = SQLiteOptionPositionsRepository(state_dir / "option_positions.sqlite3")
    fx_payload = {
        "rates": {"USDCNY": 7.2},
        "timestamp": "2026-07-23T01:00:00+00:00",
    }
    monkeypatch.setattr(ledger_writer, "load_cash_fx_payload", lambda _repo, **_kwargs: fx_payload)
    monkeypatch.setattr("src.application.positions.workflows.load_cash_fx_payload", lambda _repo, **_kwargs: fx_payload)
    monkeypatch.setattr("src.application.ledger.writer_lifecycle_evidence.load_cash_fx_payload", lambda _repo, **_kwargs: fx_payload)
    _open_nvda_lot(repo)
    lot = repo.list_position_lots()[0]
    persist_trade_event_object(repo, replace(
        _open_event("later-unrelated", price=0), event_type="verification", contracts=0,
        event_time_ms=_ms("2026-07-24T09:00:00"), lot_id=None,
    ))
    request = dict(
        lot_id=lot["record_id"], contracts_to_close=1,
        stock_side="buy", stock_qty=100, stock_price=100.0,
        request_id="historical-assignment",
    )
    record_manual_assignment(
        repo,
        **request,
        as_of_ms=_ms("2026-07-23T09:00:00"),
    )
    assignment = next(item for item in repo.list_trade_events() if item.get("event_type") == "assignment")
    assert assignment["event_time_ms"] == _ms("2026-07-23T09:00:00")
    events = repo.list_trade_events()
    notifications = repo.list_trade_lifecycle_notifications()
    replay = record_manual_assignment(repo, **request, as_of_ms=_ms("2026-07-25T09:00:00"))
    assert replay["result"]["created"] is False
    assert repo.list_trade_events() == events
    assert repo.list_trade_lifecycle_notifications() == notifications
    lot_id = f"assigned-stock-{assignment['event_id']}"
    execute_manual_assigned_stock_sale(
        repo,
        target_lot_id=lot_id,
        shares=100,
        price=105.0,
        trade_time_ms=_ms("2026-07-23T10:00:00"),
        dry_run=False,
    )

    assignment_conversions = assignment["raw_payload"]["cash_conversions"]
    sale_conversions = repo.list_assigned_stock_events()[0]["cash_conversions"]
    assert assignment_conversions["stock_settlement_cash_gross"]["amount_cny"] == "-72000"
    assert sale_conversions["assigned_stock_sale_cash_gross"]["amount_cny"] == "75600"


def _sale_fx_fixture(tmp_path: Path, monkeypatch, *, initialized: bool = True):
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    with monkeypatch.context() as patch:
        if not initialized:
            # Represent an existing ledger from before FX evidence persistence.
            patch.setattr(ledger_writer, "load_cash_fx_payload", lambda *_args, **_kwargs: None)
        _open_nvda_lot(repo)
        record_manual_assignment(repo, lot_id=repo.list_position_lots()[0]["record_id"],
            contracts_to_close=1, stock_side="buy", stock_qty=100, stock_price=100,
            as_of_ms=_ms("2026-07-23T09:00:00"))
    assignment = next(row for row in repo.list_trade_events() if row["event_type"] == "assignment")
    monkeypatch.setattr("src.application.cash_conversion.utc_now_ms", lambda: NOW_MS)
    cache = tmp_path / "rate_cache.json"
    _write_sale_fx_cache(cache, "7.2")
    return repo, f"assigned-stock-{assignment['event_id']}", cache


def _write_sale_fx_cache(path: Path, rate: str) -> None:
    quote = "2026-07-23T02:30:00+00:00" if rate == "7.8" else "2026-07-23T02:00:00+00:00"
    path.write_text(json.dumps({
        "source": "tencent_quote", "rates": {"USDCNY": rate, "HKDCNY": "0.92"},
        "timestamp": quote, "quote_timestamps": {"USDCNY": quote, "HKDCNY": quote},
        "observed_at": quote,
    }))


def _sale_request(repo, lot_id: str, *, broker: bool, dry_run: bool, identity: str = "sale-1", shares: int = 40):
    if not broker:
        return execute_manual_assigned_stock_sale(repo, target_lot_id=lot_id,
            shares=shares, price=105, trade_time_ms=_ms("2026-07-23T11:00:00"),
            source_deal_id=identity, dry_run=dry_run)
    deal = normalize_trade_deal({
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {"broker_account_id": "futu:REAL:123", "broker_id": "futu",
            "external_account_id": "123", "environment": "REAL", "account_label": "lx"},
        "instrument_ref": {"asset_type": "stock", "symbol": "NVDA", "market": "US", "currency": "USD"},
        "external_id_namespace": "futu.deal", "external_execution_id": identity,
        "external_order_namespace": "futu.order", "external_order_id": f"order-{identity}",
        "side": "sell", "quantity": str(shares), "price": "105", "currency": "USD",
        "occurred_at_utc": "2026-07-23T03:00:00Z",
    })
    return execute_broker_assigned_stock_sale(repo, deal, dry_run=dry_run)


def _ledger_dump(repo) -> tuple[str, ...]:
    with sqlite3.connect(f"file:{repo.db_path}?mode=ro", uri=True) as conn:
        return tuple(conn.iterdump())


@pytest.mark.parametrize("broker", [False, True], ids=["manual", "broker"])
@pytest.mark.parametrize("initialized", [False, True], ids=["legacy-schema", "current-schema"])
def test_stock_sale_preview_and_invalid_request_do_not_write_fx(tmp_path, monkeypatch, broker, initialized) -> None:
    repo, lot_id, _cache = _sale_fx_fixture(tmp_path, monkeypatch, initialized=initialized)
    evidence = PerformanceEvidenceSQLiteRepository(repo.db_path)
    assert evidence.schema_state() == ("initialized_v1" if initialized else "not_initialized")
    before = _ledger_dump(repo)

    preview = _sale_request(repo, lot_id, broker=broker, dry_run=True)
    assert preview["mode"] == "dry_run"
    assert preview["sale_event"]["cash_conversions"]["assigned_stock_sale_cash_gross"]["status"] == "pending"
    assert _ledger_dump(repo) == before
    for dry_run in (True, False):
        with pytest.raises(ValueError):
            _sale_request(repo, lot_id, broker=broker, dry_run=dry_run, shares=101)
        assert _ledger_dump(repo) == before


@pytest.mark.parametrize("broker", [False, True], ids=["manual", "broker"])
def test_stock_sale_apply_fixes_daily_fx_in_transaction_and_returns_stored_winner(tmp_path, monkeypatch, broker) -> None:
    repo, lot_id, cache = _sale_fx_fixture(tmp_path, monkeypatch)
    preview = _sale_request(repo, lot_id, broker=broker, dry_run=True)
    assert preview["sale_event"]["cash_conversions"]["assigned_stock_sale_cash_gross"]["status"] == "pending"
    _write_sale_fx_cache(cache, "7.3")
    from src.application.ledger import writer_lifecycle_evidence as stock_writer

    actual_load = stock_writer.load_cash_fx_payload
    connections = []

    def transactional_load(candidate, *, conn):
        assert conn.in_transaction
        connections.append(conn)
        return actual_load(candidate, conn=conn)

    monkeypatch.setattr(stock_writer, "load_cash_fx_payload", transactional_load)
    applied = _sale_request(repo, lot_id, broker=broker, dry_run=False)
    stored = repo.list_assigned_stock_events()[0]
    assert applied["sale_event"] == stored
    assert stored["cash_conversions"]["assigned_stock_sale_cash_gross"]["fx_rate"] == "7.3"
    assert len(connections) == 1
    evidence = PerformanceEvidenceSQLiteRepository(repo.db_path)
    first_rates = evidence.read_all().fx_rates
    assert len(first_rates) == 2

    _write_sale_fx_cache(cache, "7.8")
    before = _ledger_dump(repo)
    replay = _sale_request(repo, lot_id, broker=broker, dry_run=False)
    assert replay["idempotent_duplicate"] is True
    assert replay["sale_event"] == stored
    assert len(connections) == 1
    assert _ledger_dump(repo) == before
    preview = _sale_request(repo, lot_id, broker=broker, dry_run=True, identity="sale-2")
    assert preview["sale_event"]["cash_conversions"]["assigned_stock_sale_cash_gross"]["fx_rate"] == "7.3"
    assert _ledger_dump(repo) == before
    second = _sale_request(repo, lot_id, broker=broker, dry_run=False, identity="sale-2")
    assert second["sale_event"]["cash_conversions"]["assigned_stock_sale_cash_gross"]["fx_rate"] == "7.8"
    assert len(evidence.read_all().fx_rates) == 4
    assert repo.list_assigned_stock_events()[0] == stored


@pytest.mark.parametrize("broker", [False, True], ids=["manual", "broker"])
def test_stock_sale_failed_commit_rolls_back_daily_fx(tmp_path, monkeypatch, broker) -> None:
    repo, lot_id, _cache = _sale_fx_fixture(tmp_path, monkeypatch, initialized=False)
    from src.application.ledger import writer_lifecycle_evidence as stock_writer

    before = _ledger_dump(repo)
    with monkeypatch.context() as patch:
        def fail_publication(*_args, **_kwargs):
            raise RuntimeError("injected stock publication failure")

        patch.setattr(stock_writer, "finalize_current_decision_projection", fail_publication)
        with pytest.raises(RuntimeError, match="injected stock publication failure"):
            _sale_request(repo, lot_id, broker=broker, dry_run=False)
    assert _ledger_dump(repo) == before
    assert PerformanceEvidenceSQLiteRepository(repo.db_path).schema_state() == "not_initialized"
    applied = _sale_request(repo, lot_id, broker=broker, dry_run=False)
    assert applied["sale_event"] == repo.list_assigned_stock_events()[0]
    assert len(PerformanceEvidenceSQLiteRepository(repo.db_path).read_all().fx_rates) == 2


def _observed_validation_case(**overrides):
    """Produce persisted evidence through the public builder, without any I/O."""
    inputs = dict(
        cash_fact_id="cash:characterization",
        amount="200",
        currency="USD",
        fx_payload={"rates": {"USDCNY": "7.2"}, "timestamp": "2026-07-03T02:00:00+00:00"},
        effective_at_ms=_ms("2026-07-03T10:00:00"),
        observed_at_ms=_ms("2026-07-03T10:00:01"),
        rate_source="tencent_quote",
        rate_source_id="quote:characterization",
        rate_evidence_fact_id="fx:characterization",
    )
    inputs.update(overrides)
    conversion = build_cash_conversion(**inputs)
    assert conversion["status"] == "observed"
    request = dict(
        cash_fact_id=inputs["cash_fact_id"],
        native_amount=inputs["amount"],
        native_currency=inputs["currency"],
        effective_at_ms=inputs["effective_at_ms"],
    )
    return conversion, request


def _rate_timestamp_at(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat()


class TestObservedCashConversionCharacterization:
    """Pre-refactor public-boundary results, including first-error precedence.

    Expected results are literals, not a second implementation of the validator.
    Tampering after construction models persisted evidence; no ledger is written.
    """

    @pytest.mark.parametrize(
        "inputs,expected",
        [
            pytest.param({}, "1440.000000", id="booking"),
            pytest.param({"method": "historical_fx_evidence_backfill"}, "1440.000000", id="backfill"),
            pytest.param({"method": DAILY_CASH_FX_METHOD}, "1440.000000", id="daily"),
            pytest.param(
                {"method": DAILY_CASH_FX_METHOD, "effective_at_ms": _ms("2026-07-03T08:00:00")},
                "1440.000000",
                id="legacy-daily-later-quote",
            ),
            pytest.param(
                {
                    "method": HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD,
                    "rate_source": "manual_correction",
                    "effective_at_ms": _ms("2026-07-05T10:00:00"),
                    "max_rate_distance_ms": MAX_HISTORICAL_CARRY_FORWARD_DISTANCE_MS,
                },
                "1440.000000",
                id="official-carry",
            ),
            pytest.param({"amount": "0", "fx_payload": {}}, "0.000000", id="zero-foreign"),
            pytest.param({"amount": "0", "currency": "CNY", "fx_payload": {}}, "0.000000", id="zero-cny"),
            pytest.param({"amount": "0.00000049", "fx_payload": {}}, "0.000000", id="round-to-zero"),
            pytest.param({"currency": "CNY", "amount": "1.2345675", "fx_payload": {}}, "1.234568", id="cny-half-up"),
            pytest.param(
                {"currency": "CNY", "amount": "-1.2345675", "fx_payload": {}}, "-1.234568", id="cny-negative-half-up"
            ),
            pytest.param({"amount": "200.00000049"}, "1440.000000", id="native-quantized-before-fx"),
            pytest.param(
                {
                    "amount": "-2.3456785",
                    "currency": "HKD",
                    "fx_payload": {"rates": {"HKDCNY": "0.92"}, "timestamp": "2026-07-03T02:00:00+00:00"},
                },
                "-2.158025",
                id="negative-native-and-product-rounding",
            ),
        ],
    )
    def test_complete_success_result_and_money_scale(self, inputs, expected):
        conversion, request = _observed_validation_case(**inputs)
        before = json.dumps(conversion, sort_keys=True)

        result = validate_observed_cash_conversion(conversion, **request)

        assert result == (Decimal(expected), None)
        assert type(result[0]) is Decimal
        assert result[0].as_tuple() == Decimal(expected).as_tuple()
        assert json.dumps(conversion, sort_keys=True) == before

    @pytest.mark.parametrize(
        "field,value,reason",
        [
            ("schema_version", "cash_conversion.v2", "identity_contract_mismatch"),
            ("status", "pending", "identity_contract_mismatch"),
            ("cash_fact_id", "cash:other", "identity_contract_mismatch"),
            ("quote_currency", "USD", "identity_contract_mismatch"),
            ("native_amount", "200.000001", "identity_contract_mismatch"),
            ("native_currency", "HKD", "identity_contract_mismatch"),
            ("native_currency", "?", "identity_contract_mismatch"),
            ("effective_at_ms", _ms("2026-07-03T10:00:00") + 1, "identity_contract_mismatch"),
            ("observed_at_ms", 0, "identity_contract_mismatch"),
            ("observed_at_ms", -1, "identity_contract_mismatch"),
            ("rate_source_id", "  ", "rate_source_id_missing"),
            ("method", "unknown", "fx_provenance_invalid"),
            ("rate_source", "  ", "fx_provenance_invalid"),
            ("fx_rate", None, "fx_rate_invalid"),
            ("fx_rate", "0", "fx_rate_invalid"),
            ("fx_rate", "-7.2", "fx_rate_invalid"),
            ("amount_cny", "1440.000001", "fx_arithmetic_mismatch"),
            ("rate_timestamp", "not-a-date", "rate_timestamp_invalid"),
            ("rate_timestamp", None, "rate_timestamp_invalid"),
            ("conversion_id", "cashfx_forged", "conversion_id_mismatch"),
        ],
    )
    def test_individual_contract_guards(self, field, value, reason):
        conversion, request = _observed_validation_case()
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    @pytest.mark.parametrize(
        "field,reason",
        [
            ("native_amount", "invalid_numeric_contract"),
            ("amount_cny", "invalid_numeric_contract"),
            ("fx_rate", "fx_rate_invalid"),
            ("native_currency", "identity_contract_mismatch"),
            ("effective_at_ms", "identity_contract_mismatch"),
            ("observed_at_ms", "identity_contract_mismatch"),
            ("schema_version", "identity_contract_mismatch"),
            ("status", "identity_contract_mismatch"),
            ("cash_fact_id", "identity_contract_mismatch"),
            ("quote_currency", "identity_contract_mismatch"),
            ("method", "fx_provenance_invalid"),
            ("rate_source", "fx_provenance_invalid"),
            ("rate_source_id", "rate_source_id_missing"),
            ("rate_timestamp", "rate_timestamp_invalid"),
            ("conversion_id", "conversion_id_mismatch"),
        ],
    )
    def test_missing_fields_keep_their_specific_reason(self, field, reason):
        conversion, request = _observed_validation_case()
        conversion.pop(field)
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    @pytest.mark.parametrize("field", ["native_amount", "amount_cny", "fx_rate"])
    @pytest.mark.parametrize("value", [True, None, "", "NaN", "Infinity", "1e999999", [], {}])
    def test_numeric_failures_are_total_for_persisted_values(self, field, value):
        conversion, request = _observed_validation_case()
        conversion[field] = value
        reason = "fx_rate_invalid" if field == "fx_rate" and value is None else "invalid_numeric_contract"
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    @pytest.mark.parametrize(
        "inputs,changes,request_changes,reason",
        [
            pytest.param(
                {},
                {"native_amount": "NaN", "schema_version": "bad"},
                {},
                "invalid_numeric_contract",
                id="numeric-before-identity",
            ),
            pytest.param(
                {},
                {"rate_source_id": ""},
                {"native_currency": "?"},
                "invalid_numeric_contract",
                id="expected-currency-before-provenance",
            ),
            pytest.param(
                {},
                {"schema_version": "bad", "rate_source_id": ""},
                {},
                "identity_contract_mismatch",
                id="identity-before-source",
            ),
            pytest.param(
                {},
                {"schema_version": "bad"},
                {"effective_at_ms": "bad"},
                "identity_contract_mismatch",
                id="identity-short-circuits-event-coercion",
            ),
            pytest.param({}, {}, {"effective_at_ms": "bad"}, "invalid_numeric_contract", id="event-coercion-reached"),
            pytest.param(
                {"amount": "0"},
                {"rate_source_id": "", "method": "wrong"},
                {},
                "rate_source_id_missing",
                id="source-before-zero",
            ),
            pytest.param(
                {"currency": "CNY"},
                {"rate_source_id": "", "method": "wrong"},
                {},
                "rate_source_id_missing",
                id="source-before-cny",
            ),
            pytest.param(
                {"amount": "0", "currency": "CNY"},
                {"method": "cny_identity", "fx_rate": "1"},
                {},
                "zero_identity_mismatch",
                id="zero-before-cny",
            ),
            pytest.param(
                {"amount": "0"},
                {"method": "wrong", "conversion_id": "forged"},
                {},
                "zero_identity_mismatch",
                id="zero-before-id",
            ),
            pytest.param(
                {"currency": "CNY"},
                {"rate_source": "wrong", "conversion_id": "forged"},
                {},
                "cny_identity_mismatch",
                id="cny-before-id",
            ),
            pytest.param(
                {}, {"method": "wrong", "fx_rate": "-1"}, {}, "fx_provenance_invalid", id="method-before-rate"
            ),
            pytest.param(
                {}, {"rate_source": "", "fx_rate": None}, {}, "fx_provenance_invalid", id="source-before-rate"
            ),
            pytest.param(
                {}, {"fx_rate": None, "amount_cny": "999"}, {}, "fx_rate_invalid", id="rate-before-arithmetic"
            ),
            pytest.param(
                {},
                {"amount_cny": "999", "rate_timestamp": "bad"},
                {},
                "fx_arithmetic_mismatch",
                id="arithmetic-before-timestamp",
            ),
            pytest.param(
                {"method": DAILY_CASH_FX_METHOD},
                {"rate_timestamp": "bad", "fx_policy": "bad"},
                {},
                "rate_timestamp_invalid",
                id="timestamp-before-daily-policy",
            ),
            pytest.param(
                {"method": DAILY_CASH_FX_METHOD},
                {"rate_timestamp": "2026-06-01T02:00:00+00:00", "conversion_id": "forged"},
                {},
                "fx_provenance_invalid",
                id="daily-date-before-window-and-id",
            ),
            pytest.param(
                {"method": HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD, "rate_source": "manual_correction"},
                {"rate_timestamp": "2026-07-12T02:00:00+00:00", "conversion_id": "forged"},
                {},
                "fx_provenance_invalid",
                id="carry-future-before-window-and-id",
            ),
            pytest.param(
                {"method": HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD},
                {"rate_timestamp": "2026-06-01T02:00:00+00:00"},
                {},
                "fx_provenance_invalid",
                id="carry-source-before-window",
            ),
            pytest.param(
                {},
                {"rate_timestamp": "2026-06-01T02:00:00+00:00", "conversion_id": "forged"},
                {},
                "rate_timestamp_outside_booking_window",
                id="booking-window-before-id",
            ),
            pytest.param(
                {"method": HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD, "rate_source": "manual_correction"},
                {"rate_timestamp": "2026-06-01T02:00:00+00:00", "conversion_id": "forged"},
                {},
                "rate_timestamp_outside_booking_window",
                id="carry-window-before-id",
            ),
        ],
    )
    def test_first_error_precedence(self, inputs, changes, request_changes, reason):
        conversion, request = _observed_validation_case(**inputs)
        conversion.update(changes)
        request.update(request_changes)
        assert validate_observed_cash_conversion(conversion, **request) == (None, reason)

    @pytest.mark.parametrize("field,value", [("method", "cny_identity"), ("fx_rate", "1"), ("amount_cny", "0.000001")])
    def test_zero_identity_guards(self, field, value):
        conversion, request = _observed_validation_case(amount="0")
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, "zero_identity_mismatch")

    @pytest.mark.parametrize(
        "field,value",
        [
            ("method", "zero_identity"),
            ("fx_rate", None),
            ("fx_rate", "2"),
            ("amount_cny", "201"),
            ("rate_source", "tencent_quote"),
        ],
    )
    def test_cny_identity_guards(self, field, value):
        conversion, request = _observed_validation_case(currency="CNY")
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, "cny_identity_mismatch")

    @pytest.mark.parametrize("inputs", [{"amount": "0"}, {"currency": "CNY"}], ids=["zero", "cny"])
    def test_identity_methods_do_not_require_foreign_quote_evidence(self, inputs):
        conversion, request = _observed_validation_case(**inputs)
        conversion.update(rate_timestamp="bad", rate_evidence_fact_id=None, fx_policy="bad")
        if inputs.get("amount") == "0":
            conversion["rate_source"] = "unrecognized"
        assert validate_observed_cash_conversion(conversion, **request) == (
            Decimal("0" if "amount" in inputs else "200"),
            None,
        )

    @pytest.mark.parametrize("method", ["booking_fx_snapshot", "historical_fx_evidence_backfill"])
    @pytest.mark.parametrize(
        "delta_ms,reason",
        [
            (-86_400_001, "rate_timestamp_outside_booking_window"),
            (-86_400_000, None),
            (86_400_000, None),
            (86_400_001, "rate_timestamp_outside_booking_window"),
        ],
    )
    def test_ordinary_methods_have_symmetric_inclusive_24h_window(self, method, delta_ms, reason):
        conversion, request = _observed_validation_case(
            method=method, rate_source="custom_legacy_source", rate_evidence_fact_id=None
        )
        conversion["rate_timestamp"] = _rate_timestamp_at(request["effective_at_ms"] + delta_ms)
        expected = (None, reason) if reason else (Decimal("1440.000000"), None)
        assert validate_observed_cash_conversion(conversion, **request) == expected

    @pytest.mark.parametrize("method", ["booking_fx_snapshot", "historical_fx_evidence_backfill"])
    def test_ordinary_methods_do_not_inherit_market_rate_ceiling(self, method):
        conversion, request = _observed_validation_case(
            method=method, fx_payload={"rates": {"USDCNY": "1000"}, "timestamp": "2026-07-03T02:00:00+00:00"}
        )
        assert validate_observed_cash_conversion(conversion, **request) == (Decimal("200000.000000"), None)

    @pytest.mark.parametrize(
        "field,value",
        [
            ("fx_policy", "unknown"),
            ("cash_fx_date", "2026-07-02"),
            ("rate_evidence_fact_id", "  "),
            ("rate_source", "rate_cache"),
            ("rate_source", "manual_correction"),
        ],
    )
    def test_daily_provenance_guards(self, field, value):
        conversion, request = _observed_validation_case(method=DAILY_CASH_FX_METHOD)
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, "fx_provenance_invalid")

    @pytest.mark.parametrize("source", ["tencent_quote", "sina_quote"])
    @pytest.mark.parametrize(
        "timestamp,reason",
        [
            ("2026-07-02T15:59:59.999+00:00", "fx_provenance_invalid"),
            ("2026-07-02T16:00:00+00:00", None),
            ("2026-07-03T15:59:59.999+00:00", None),
            ("2026-07-03T16:00:00+00:00", "fx_provenance_invalid"),
        ],
    )
    def test_daily_uses_shanghai_date_and_both_market_sources(self, source, timestamp, reason):
        conversion, request = _observed_validation_case(
            method=DAILY_CASH_FX_METHOD, rate_source=source, effective_at_ms=_ms("2026-07-03T00:00:00")
        )
        conversion["rate_timestamp"] = timestamp
        assert validate_observed_cash_conversion(conversion, **request) == (
            (None, reason) if reason else (Decimal("1440.000000"), None)
        )

    @pytest.mark.parametrize("source", ["pbc_central_parity", "manual_correction"])
    @pytest.mark.parametrize(
        "delta_ms,reason",
        [
            (-604_800_001, "rate_timestamp_outside_booking_window"),
            (-604_800_000, None),
            (0, None),
            (1, "fx_provenance_invalid"),
        ],
    )
    def test_carry_has_inclusive_seven_day_past_only_window(self, source, delta_ms, reason):
        conversion, request = _observed_validation_case(
            method=HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD, rate_source=source
        )
        conversion["rate_timestamp"] = _rate_timestamp_at(request["effective_at_ms"] + delta_ms)
        assert validate_observed_cash_conversion(conversion, **request) == (
            (None, reason) if reason else (Decimal("1440.000000"), None)
        )

    @pytest.mark.parametrize(
        "field,value",
        [
            ("rate_source", "tencent_quote"),
            ("rate_source", "rate_cache"),
            ("rate_evidence_fact_id", None),
            ("rate_evidence_fact_id", "  "),
        ],
    )
    def test_carry_requires_official_source_and_evidence(self, field, value):
        conversion, request = _observed_validation_case(
            method=HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD, rate_source="manual_correction"
        )
        conversion[field] = value
        assert validate_observed_cash_conversion(conversion, **request) == (None, "fx_provenance_invalid")

    @pytest.mark.parametrize(
        "inputs",
        [
            {},
            {"amount": "0"},
            {"currency": "CNY"},
            {"method": "historical_fx_evidence_backfill"},
            {"method": DAILY_CASH_FX_METHOD},
            {"method": HISTORICAL_BUSINESS_DAY_FX_CARRY_FORWARD_METHOD, "rate_source": "manual_correction"},
        ],
        ids=["booking", "zero", "cny", "backfill", "daily", "carry"],
    )
    def test_every_method_reaches_final_conversion_id_check(self, inputs):
        conversion, request = _observed_validation_case(**inputs)
        conversion["conversion_id"] = "cashfx_forged"
        assert validate_observed_cash_conversion(conversion, **request) == (None, "conversion_id_mismatch")

    def test_accepted_normalization_and_unused_metadata_do_not_change_result(self):
        conversion, request = _observed_validation_case()
        conversion.update(
            status=" OBSERVED ",
            quote_currency=" cny ",
            native_currency=" usd ",
            native_amount="200.0000004",
            amount_cny="1440.0000004",
            fx_rate="7.2000",
            effective_at_ms=str(request["effective_at_ms"]),
            observed_at_ms="1",
            method=" booking_fx_snapshot ",
            rate_source=" tencent_quote ",
            rate_source_id=" quote:characterization ",
            conversion_id=f" {conversion['conversion_id']} ",
            rate_timestamp="2026-07-03T02:00:00",
            arbitrary_metadata={"ignored": True},
        )
        request.update(native_amount="200.00000049", native_currency=" usd ")
        assert validate_observed_cash_conversion(conversion, **request) == (Decimal("1440.000000"), None)

    @pytest.mark.parametrize("instant", [0, -1])
    def test_nonpositive_event_time_is_invalid_even_when_identity_matches(self, instant):
        conversion, request = _observed_validation_case()
        conversion["effective_at_ms"] = request["effective_at_ms"] = instant
        assert validate_observed_cash_conversion(conversion, **request) == (None, "identity_contract_mismatch")

    @pytest.mark.parametrize(
        "error_type",
        [
            DecimalException,
            InvalidOperation,
            Overflow,
            OverflowError,
            TypeError,
            ValueError,
            AttributeError,
            KeyError,
            RuntimeError,
        ],
    )
    def test_public_exception_boundary(self, error_type):
        conversion, request = _observed_validation_case()
        error = error_type("synthetic mapping read failure")

        class FailingMapping(dict):
            def get(self, key, default=None):
                raise error

        # Exercise the real public validator: numeric failures are translated,
        # while unrelated caller failures retain their exception type and object.
        failing = FailingMapping(conversion)
        if error_type in (AttributeError, KeyError, RuntimeError):
            with pytest.raises(error_type) as caught:
                validate_observed_cash_conversion(failing, **request)
            assert type(caught.value) is error_type
            assert caught.value is error
        else:
            assert validate_observed_cash_conversion(failing, **request) == (None, "invalid_numeric_contract")
