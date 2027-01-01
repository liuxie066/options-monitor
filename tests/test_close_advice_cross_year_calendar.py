from __future__ import annotations

from copy import deepcopy
import csv
from datetime import date, datetime, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from domain.domain.close_advice import V4_CLOSE_POLICY_VERSION
from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.close_advice_report_manifest import read_close_advice_report_snapshot
from src.application.close_advice_required_data import (
    PLAN_FILE_NAME,
    build_close_advice_required_data_plan,
    close_advice_market_date,
    cross_year_calendar_input_hash,
    enrich_close_advice_required_data_plan,
    load_close_advice_required_data_plan,
    publish_close_advice_required_data_plan,
)
from src.application.close_advice_runner import (
    OUTPUT_COLUMNS,
    _close_advice_calendar_evidence,
    run_close_advice,
)
from src.application.daily_decision_brief_service import _load_close_advice, _position_view
from src.application.position_advice_history import attach_close_changes, find_position_references
from src.application.position_advice_inputs import position_economics_sha256
from src.application.scheduled_market_calendar import (
    build_scheduled_next_year_calendar,
    load_reviewed_scheduled_calendar,
)
from src.infrastructure.fetch_control import _FetchControlTimeout
from src.infrastructure.futu_gateway import _FutuAPIClient, build_futu_gateway


MARKET_SPECS: dict[str, dict[str, Any]] = {
    "US": {
        "symbol": "NVDA",
        "underlier": "US.NVDA",
        "currency": "USD",
        "strike": 100.0,
        "spot": 101.8,
        "multiplier": 100,
        "run_open_2026_12_31": datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc),
        "run_close_2026_12_31": datetime(2026, 12, 31, 21, 0, 10, tzinfo=timezone.utc),
        "run_open_2027_12_31": datetime(2027, 12, 31, 15, 0, tzinfo=timezone.utc),
        "current_row_2026_12_31": {"time": "2026-12-31", "trade_date_type": "WHOLE"},
        "current_row_2027_12_31": {"time": "2027-12-31", "trade_date_type": "WHOLE"},
        "half_day_2027": "2027-11-26",
        "half_day_range_end": "2027-11-30",
        "holiday_2027": "2027-01-18",
        "middle_day_2027": "2027-01-12",
        "tail_day_feb_2027": "2027-02-19",
    },
    "HK": {
        "symbol": "0700.HK",
        "underlier": "HK.00700",
        "currency": "HKD",
        "strike": 400.0,
        "spot": 407.2,
        "multiplier": 100,
        "run_open_2026_12_31": datetime(2026, 12, 31, 2, 0, tzinfo=timezone.utc),
        "run_close_2026_12_31": datetime(2026, 12, 31, 8, 0, 10, tzinfo=timezone.utc),
        "run_open_2027_12_31": datetime(2027, 12, 31, 2, 0, tzinfo=timezone.utc),
        "current_row_2026_12_31": {"time": "2026-12-31", "trade_date_type": "MORNING"},
        "current_row_2027_12_31": {"time": "2027-12-31", "trade_date_type": "MORNING"},
        "half_day_2027": "2027-02-05",
        "half_day_range_end": "2027-02-19",
        "holiday_2027": "2027-02-08",
        "middle_day_2027": "2027-01-12",
        "tail_day_feb_2027": "2027-02-19",
    },
}


def _config(market: str, *, account: str = "lx", host: str = "127.0.0.1", port: int = 11111) -> dict[str, Any]:
    spec = MARKET_SPECS[market]
    return {
        "portfolio": {"broker": "富途", "account": account},
        "close_advice": {"enabled": True, "policy_version": "v4"},
        "symbols": [
            {
                "symbol": spec["symbol"],
                "broker": market,
                "fetch": {"source": "opend", "host": host, "port": port},
                "sell_put": {"enabled": True},
                "sell_call": {"enabled": False},
            }
        ],
    }


def _position(
    market: str,
    *,
    lot_id: str,
    expiration: str,
    account: str = "lx",
    opened_at: datetime = datetime(2026, 12, 1, tzinfo=timezone.utc),
) -> dict[str, Any]:
    spec = MARKET_SPECS[market]
    return {
        "record_id": lot_id,
        "fields": {
            "contract_key": {
                "broker": "富途",
                "account": account,
                "underlying_symbol": spec["symbol"],
                "option_type": "put",
                "strike": str(spec["strike"]),
                "expiration_ymd": expiration,
                "asset_type": "option",
            },
            "status": "open",
            "position_side": "short",
            "contracts_opened": 1,
            "contracts_open": 1,
            "multiplier": spec["multiplier"],
            "currency": spec["currency"],
            "premium_open": "3.010000",
            "opened_at_ms": int(opened_at.timestamp() * 1000),
        },
    }


def _reviewed_native_rows(market: str, *, start: str, end: str) -> list[dict[str, str]]:
    start_d = date.fromisoformat(start)
    end_d = date.fromisoformat(end)
    reviewed = load_reviewed_scheduled_calendar(market, start_d.year)
    assert reviewed is not None
    return [
        {"time": day.isoformat(), "trade_date_type": kind}
        for day, kind in sorted(reviewed.session_types.items())
        if start_d <= day <= end_d
    ]


def _build_and_publish_plan(
    tmp_path: Path,
    *,
    market: str,
    run_started_at_utc: datetime,
    positions: list[dict[str, Any]],
    run_id: str = "run-cross-year",
) -> Path:
    cfg = _config(market)
    plan = build_close_advice_required_data_plan(
        run_id=run_id,
        run_started_at_utc=run_started_at_utc,
        account_configs={"lx": cfg},
        base_config=cfg,
        markets_to_run=[market],
        position_records_by_account={"lx": positions},
    )
    plan_path = tmp_path / PLAN_FILE_NAME
    publish_close_advice_required_data_plan(path=plan_path, payload=plan)
    return plan_path


def _ok_receipt(rows: Any) -> dict[str, Any]:
    return {
        "retcode": 0,
        "coverage_complete": True,
        "pagination_complete": True,
        "page_count": 1,
        "rows": rows,
    }


class _RecordingGateway:
    def __init__(self, market: str, handler: Any, *, market_state: str = "MORNING") -> None:
        self.market = market
        self.handler = handler
        self.market_state = market_state
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def get_trading_days_with_receipt(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        return self.handler(kwargs)

    def get_quote_rights(self, *, market: str, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "market": market, "underlier_right": "LV1", "option_right": "LV2"}

    def get_market_state(self, codes: list[str], **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"code": code, "market_state": self.market_state} for code in codes]

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("market", ["HK", "US"])
def test_same_year_calendar_query_and_receipt_unchanged(tmp_path: Path, market: str) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-same", expiration="2026-12-31")],
    )
    gateway = _RecordingGateway(
        market,
        lambda kw: _ok_receipt([spec["current_row_2026_12_31"]]),
    )
    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: gateway,
    )
    assert len(gateway.calls) == 1
    assert gateway.calls[0] == {"market": market, "start": "2026-12-31", "end": "2026-12-31"}
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "ok"
    assert json.loads(req["trading_calendar_dates"]) == ["2026-12-31"]
    assert req["trading_calendar_input_hash"] == canonical_sha256(
        {"market": market, "start": "2026-12-31", "end": "2026-12-31", "dates": ["2026-12-31"]}
    )
    receipt = req["trading_calendar_receipt"]
    assert set(receipt) == {
        "retcode",
        "coverage_complete",
        "pagination_complete",
        "page_count",
        "row_count",
        "received_at_utc",
    }
    assert receipt["page_count"] == 1
    assert receipt["row_count"] == 1

    quote = {
        "market": market,
        "snapshot_received_at_utc": spec["run_open_2026_12_31"].isoformat(),
    }
    req_open = {
        **req,
        "market_state_after_snapshot": "MORNING",
        "market_state_received_at_utc": (spec["run_open_2026_12_31"] + timedelta(seconds=5)).isoformat(),
    }
    ev, aligned = _close_advice_calendar_evidence(
        requirement=req_open,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 31),
        expiration="2026-12-31",
    )
    assert aligned is True
    assert ev["trading_calendar_status"] == "ok"
    assert ev["remaining_trading_sessions"] == 1


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_empty_native_future_uses_reviewed_2027_schedule(tmp_path: Path, market: str) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[
            _position(market, lot_id="lot-jan", expiration="2027-01-05"),
            _position(market, lot_id="lot-feb", expiration="2027-02-19"),
        ],
    )
    calls: list[dict[str, Any]] = []

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        calls.append(dict(kw))
        if kw["start"] == "2026-12-31":
            assert kw["end"] == "2026-12-31"
            return _ok_receipt([spec["current_row_2026_12_31"]])
        assert kw["start"] == "2027-01-01"
        assert kw["end"] == "2027-02-19"
        return _ok_receipt([])

    deadline = 1e12
    cancelled = lambda: False
    gateway = _RecordingGateway(market, handler)
    enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: gateway,
        deadline=deadline,
        cancelled=cancelled,
    )
    loaded = load_close_advice_required_data_plan(path=plan_path, expected_run_id="run-cross-year")
    assert len(calls) == 2
    assert calls[0]["deadline"] == deadline and calls[0]["cancelled"] is cancelled
    assert calls[1]["deadline"] == deadline and calls[1]["cancelled"] is cancelled

    by_lot = {r["position_lot_id"]: r for r in loaded["accounts"]["lx"]["requirements"]}
    expected_scheduled = build_scheduled_next_year_calendar(
        market=market,
        year=2027,
        request_start=date(2027, 1, 1),
        request_end=date(2027, 2, 19),
    )
    assert expected_scheduled is not None
    expected_dates = ["2026-12-31", *sorted(expected_scheduled["sessions"])]

    for lot_id, exp in (("lot-jan", "2027-01-05"), ("lot-feb", "2027-02-19")):
        req = by_lot[lot_id]
        assert req["trading_calendar_status"] == "ok"
        assert req["trading_calendar_request_start"] == "2026-12-31"
        assert req["trading_calendar_request_end"] == "2027-02-19"
        assert req["trading_calendar_expiration"] == exp
        assert json.loads(req["trading_calendar_dates"]) == expected_dates
        assert "2027-01-01" not in expected_dates
        assert spec["holiday_2027"] not in expected_dates
        receipt = req["trading_calendar_receipt"]
        assert receipt["retcode"] == 0
        assert receipt["coverage_complete"] is True
        assert receipt["pagination_complete"] is True
        assert receipt["page_count"] == 2
        # True native OpenD row_count (1 current + 0 future), never fabricated from scheduled days.
        assert receipt["row_count"] == 1
        assert receipt["current_receipt"]["start"] == "2026-12-31"
        assert receipt["current_receipt"]["end"] == "2026-12-31"
        assert receipt["current_receipt"]["receipt"]["row_count"] == 1
        assert receipt["current_receipt"]["receipt"]["rows"] == [spec["current_row_2026_12_31"]]
        assert receipt["future_receipt"]["start"] == "2027-01-01"
        assert receipt["future_receipt"]["end"] == "2027-02-19"
        assert receipt["future_receipt"]["receipt"]["row_count"] == 0
        assert receipt["future_receipt"]["receipt"]["rows"] == []
        assert receipt["scheduled_next_year"] == expected_scheduled
        assert "reviewed_next_year_dataset" not in receipt

    quote = {
        "market": market,
        "snapshot_received_at_utc": spec["run_open_2026_12_31"].isoformat(),
    }
    jan_open = {
        **by_lot["lot-jan"],
        "market_state_after_snapshot": "MORNING",
        "market_state_received_at_utc": (spec["run_open_2026_12_31"] + timedelta(seconds=5)).isoformat(),
    }
    ev_jan_open, aligned = _close_advice_calendar_evidence(
        requirement=jan_open,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 31),
        expiration="2027-01-05",
    )
    assert aligned is True and ev_jan_open["trading_calendar_status"] == "ok"
    # 2026-12-31 (open) + 2027-01-04 + 2027-01-05 = 3 sessions
    assert ev_jan_open["remaining_trading_sessions"] == 3

    jan_closed = {**jan_open, "market_state_after_snapshot": "CLOSED"}
    ev_jan_closed, aligned = _close_advice_calendar_evidence(
        requirement=jan_closed,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 31),
        expiration="2027-01-05",
    )
    assert aligned is True and ev_jan_closed["remaining_trading_sessions"] == 2

    feb_open = {
        **by_lot["lot-feb"],
        "market_state_after_snapshot": "MORNING",
        "market_state_received_at_utc": (spec["run_open_2026_12_31"] + timedelta(seconds=5)).isoformat(),
    }
    ev_feb, aligned = _close_advice_calendar_evidence(
        requirement=feb_open,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 31),
        expiration="2027-02-19",
    )
    assert aligned is True and ev_feb["trading_calendar_status"] == "ok"
    assert ev_feb["remaining_trading_sessions"] == len(expected_dates)


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_through_real_futu_gateway_adapter(tmp_path: Path, market: str) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-gw", expiration="2027-01-15")],
    )
    recorded: list[dict[str, Any]] = []

    class FakeBackend:
        def __init__(self, *, host: str, port: int) -> None:
            self.host = host
            self.port = port

        def _ensure_quote_client(self) -> Any:
            class FakeQuote:
                def request_trading_days(self, **kwargs: Any) -> tuple[int, list[dict[str, Any]]]:
                    recorded.append(dict(kwargs))
                    if kwargs["start"] == "2026-12-31":
                        return 0, [spec["current_row_2026_12_31"]]
                    return 0, []

                def get_market_state(self, _codes: list[str]) -> tuple[int, pd.DataFrame]:
                    return 0, pd.DataFrame([{"code": spec["underlier"], "market_state": "MORNING"}])

                def get_global_state(self) -> tuple[int, dict[str, Any]]:
                    return 0, {}

            return FakeQuote()

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **kwargs: build_futu_gateway(
            **kwargs, backend_cls=FakeBackend, client_cls=_FutuAPIClient
        ),
    )
    assert len(recorded) == 2
    assert recorded[0]["start"] == "2026-12-31" and recorded[0]["end"] == "2026-12-31"
    assert recorded[1]["start"] == "2027-01-01" and recorded[1]["end"] == "2027-01-15"
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "ok"
    assert req["trading_calendar_receipt"]["row_count"] == 1
    assert req["trading_calendar_receipt"]["scheduled_next_year"]["market"] == market


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_non_empty_native_future_verified_against_reviewed_2027(
    tmp_path: Path, market: str
) -> None:
    spec = MARKET_SPECS[market]
    range_end = spec["half_day_range_end"]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-native", expiration=range_end)],
    )
    native_future = _reviewed_native_rows(market, start="2027-01-01", end=range_end)

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-31":
            return _ok_receipt([spec["current_row_2026_12_31"]])
        return _ok_receipt(native_future)

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler),
    )
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "ok"
    receipt = req["trading_calendar_receipt"]
    assert receipt["page_count"] == 2
    assert receipt["row_count"] == 1 + len(native_future)
    assert receipt["future_receipt"]["receipt"]["row_count"] == len(native_future)
    assert receipt["future_receipt"]["receipt"]["rows"] == native_future
    assert "scheduled_next_year" not in receipt
    assert receipt["reviewed_next_year_dataset"]["market"] == market

    expected_dates = ["2026-12-31", *[row["time"] for row in native_future]]
    assert json.loads(req["trading_calendar_dates"]) == expected_dates

    quote = {"market": market, "snapshot_received_at_utc": spec["run_open_2026_12_31"].isoformat()}
    req_open = {
        **req,
        "market_state_after_snapshot": "MORNING",
        "market_state_received_at_utc": (spec["run_open_2026_12_31"] + timedelta(seconds=5)).isoformat(),
    }
    ev, aligned = _close_advice_calendar_evidence(
        requirement=req_open,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 31),
        expiration=range_end,
    )
    assert aligned is True and ev["trading_calendar_status"] == "ok"
    assert ev["remaining_trading_sessions"] == len(expected_dates)


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize(
    "mismatch",
    [
        "missing_middle_day",
        "missing_tail_day",
        "weekend_included",
        "holiday_included",
        "half_day_mislabeled_whole",
        "regular_day_mislabeled_morning",
    ],
)
def test_cross_year_non_empty_native_future_rejects_full_range_mismatches(
    tmp_path: Path, market: str, mismatch: str
) -> None:
    spec = MARKET_SPECS[market]
    range_end = spec["half_day_range_end"]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-bad-native", expiration=range_end)],
    )
    rows = _reviewed_native_rows(market, start="2027-01-01", end=range_end)
    if mismatch == "missing_middle_day":
        rows = [r for r in rows if r["time"] != spec["middle_day_2027"]]
    elif mismatch == "missing_tail_day":
        rows = rows[:-1]
    elif mismatch == "weekend_included":
        rows = sorted([*rows, {"time": "2027-01-09", "trade_date_type": "WHOLE"}], key=lambda r: r["time"])
    elif mismatch == "holiday_included":
        rows = sorted([*rows, {"time": spec["holiday_2027"], "trade_date_type": "WHOLE"}], key=lambda r: r["time"])
    elif mismatch == "half_day_mislabeled_whole":
        rows = [
            {**r, "trade_date_type": "WHOLE"} if r["time"] == spec["half_day_2027"] else r
            for r in rows
        ]
    elif mismatch == "regular_day_mislabeled_morning":
        rows = [
            {**r, "trade_date_type": "MORNING"} if r["time"] == "2027-01-05" else r
            for r in rows
        ]

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-31":
            return _ok_receipt([spec["current_row_2026_12_31"]])
        return _ok_receipt(rows)

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler),
    )
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "unavailable"
    assert req["trading_calendar_reason"] == "future_calendar_source_conflict"
    assert "trading_calendar_dates" not in req
    assert "trading_calendar_receipt" not in req


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize("future_mode", ["empty", "non_empty_native"])
def test_cross_year_unreviewed_year_always_rejected(
    tmp_path: Path, market: str, future_mode: str
) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2027_12_31"],
        positions=[_position(market, lot_id="lot-2028", expiration="2028-01-14")],
    )
    future_rows = [] if future_mode == "empty" else [{"time": "2028-01-03", "trade_date_type": "WHOLE"}]

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2027-12-31":
            return _ok_receipt([spec["current_row_2027_12_31"]])
        return _ok_receipt(future_rows)

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler),
    )
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "unavailable"
    assert req["trading_calendar_reason"] == "scheduled_next_year_unreviewed"

    # Runner also independently rejects any crafted unreviewed 2027->2028 requirement.
    crafted_days = ["2027-12-31", "2028-01-03"]
    crafted_cur = {
        "start": "2027-12-31",
        "end": "2027-12-31",
        "receipt": {**_ok_receipt([spec["current_row_2027_12_31"]]), "row_count": 1},
    }
    crafted_fut = {
        "start": "2028-01-01",
        "end": "2028-01-14",
        "receipt": {**_ok_receipt([{"time": "2028-01-03", "trade_date_type": "WHOLE"}]), "row_count": 1},
    }
    crafted_req = {
        "market": market,
        "expiration": "2028-01-14",
        "trading_calendar_market": market,
        "trading_calendar_as_of_market_date": "2027-12-31",
        "trading_calendar_expiration": "2028-01-14",
        "trading_calendar_request_start": "2027-12-31",
        "trading_calendar_request_end": "2028-01-14",
        "trading_calendar_status": "ok",
        "trading_calendar_dates": json.dumps(crafted_days, separators=(",", ":")),
        "trading_calendar_input_hash": canonical_sha256(
            {"market": market, "start": "2027-12-31", "end": "2028-01-14", "dates": crafted_days}
        ),
        "trading_calendar_receipt": {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 2,
            "row_count": 2,
            "current_receipt": crafted_cur,
            "future_receipt": crafted_fut,
        },
    }
    ev, aligned = _close_advice_calendar_evidence(
        requirement=crafted_req,
        quote={"market": market, "snapshot_received_at_utc": spec["run_open_2027_12_31"].isoformat()},
        market=market,
        market_date=date(2027, 12, 31),
        expiration="2028-01-14",
    )
    assert aligned is False and ev["trading_calendar_status"] == "unavailable"


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_spanning_two_years_rejected_without_query(tmp_path: Path, market: str) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-2yr", expiration="2028-01-21")],
    )
    gateway = _RecordingGateway(
        market,
        lambda _kw: (_ for _ in ()).throw(AssertionError("should not query OpenD for 2-year span")),
    )
    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: gateway,
    )
    assert gateway.calls == []
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "unavailable"
    assert req["trading_calendar_reason"] == "calendar_cross_year_unsupported"


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize(
    "fault",
    [
        "current_raises",
        "future_raises",
        "current_incomplete_coverage",
        "future_incomplete_pagination",
        "current_empty_list",
        "current_empty_dataframe",
        "future_empty_dataframe",
        "future_non_empty_dataframe",
        "current_duplicate_date",
        "current_retcode_nonzero",
        "future_page_count_two",
    ],
)
def test_cross_year_segment_error_incomplete_or_empty_dataframe_rejected(
    tmp_path: Path, market: str, fault: str
) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-fault", expiration="2027-01-15")],
    )
    valid_future = _reviewed_native_rows(market, start="2027-01-01", end="2027-01-15")

    def handler(kw: dict[str, Any]) -> Any:
        is_current = kw["start"] == "2026-12-31"
        if is_current:
            if fault == "current_raises":
                raise RuntimeError("opend current down")
            if fault == "current_incomplete_coverage":
                return {**_ok_receipt([spec["current_row_2026_12_31"]]), "coverage_complete": False}
            if fault == "current_empty_list":
                return _ok_receipt([])
            if fault == "current_empty_dataframe":
                return _ok_receipt(pd.DataFrame())
            if fault == "current_duplicate_date":
                return _ok_receipt([spec["current_row_2026_12_31"], spec["current_row_2026_12_31"]])
            if fault == "current_retcode_nonzero":
                return {**_ok_receipt([spec["current_row_2026_12_31"]]), "retcode": -1}
            return _ok_receipt([spec["current_row_2026_12_31"]])
        if fault == "future_raises":
            raise RuntimeError("opend future down")
        if fault == "future_incomplete_pagination":
            return {**_ok_receipt([]), "pagination_complete": False}
        if fault == "future_empty_dataframe":
            return _ok_receipt(pd.DataFrame())
        if fault == "future_non_empty_dataframe":
            return _ok_receipt(pd.DataFrame(valid_future))
        if fault == "future_page_count_two":
            return {**_ok_receipt([]), "page_count": 2}
        return _ok_receipt([])

    gateway = _RecordingGateway(market, handler)
    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: gateway,
    )
    req = enriched["accounts"]["lx"]["requirements"][0]
    assert req["trading_calendar_status"] == "unavailable"
    assert req["trading_calendar_reason"]
    assert "trading_calendar_dates" not in req
    if fault == "current_raises":
        assert len(gateway.calls) == 1
        assert req["trading_calendar_reason"] == "calendar_unavailable:RuntimeError"
    if fault == "future_raises":
        assert req["trading_calendar_reason"] == "calendar_unavailable:RuntimeError"
    if fault in {"future_empty_dataframe", "future_non_empty_dataframe"}:
        assert req["trading_calendar_reason"] == "future_calendar_rows_invalid"


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_preserves_fetch_controls_between_segments(tmp_path: Path, market: str) -> None:
    spec = MARKET_SPECS[market]
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-ctrl", expiration="2027-01-15")],
    )
    state = {"cancel": False}

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-31":
            state["cancel"] = True
            return _ok_receipt([spec["current_row_2026_12_31"]])
        raise AssertionError("second segment should not execute after cancellation")

    gateway = _RecordingGateway(market, handler)
    with pytest.raises(_FetchControlTimeout):
        enrich_close_advice_required_data_plan(
            plan_path=plan_path,
            expected_run_id="run-cross-year",
            gateway_factory=lambda **_kw: gateway,
            cancelled=lambda: state["cancel"],
        )
    assert len(gateway.calls) == 1
    assert gateway.closed is True


@pytest.mark.parametrize("market", ["HK", "US"])
def test_runner_rejects_single_segment_cross_year_bypass_directly(market: str) -> None:
    spec = MARKET_SPECS[market]
    exp = "2027-01-15"
    days = ["2026-12-31", "2027-01-04", "2027-01-05", "2027-01-15"]
    req = {
        "market": market,
        "expiration": exp,
        "trading_calendar_market": market,
        "trading_calendar_as_of_market_date": "2026-12-31",
        "trading_calendar_expiration": exp,
        "trading_calendar_request_start": "2026-12-31",
        "trading_calendar_request_end": exp,
        "trading_calendar_status": "ok",
        "trading_calendar_dates": json.dumps(days, separators=(",", ":")),
        "trading_calendar_input_hash": canonical_sha256(
            {"market": market, "start": "2026-12-31", "end": exp, "dates": days}
        ),
        "trading_calendar_receipt": {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "row_count": len(days),
        },
    }
    ev, aligned = _close_advice_calendar_evidence(
        requirement=req,
        quote={"market": market, "snapshot_received_at_utc": spec["run_open_2026_12_31"].isoformat()},
        market=market,
        market_date=date(2026, 12, 31),
        expiration=exp,
    )
    assert aligned is False
    assert ev["trading_calendar_status"] == "unavailable"
    assert ev["trading_calendar_reason"] == "calendar_receipt_or_hash_mismatch"


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize(
    "tamper",
    [
        "single_segment_bypass",
        "first_segment_crosses_year",
        "tampered_input_hash",
        "tampered_dates_self_reported",
        "tampered_scheduled_dataset_hash",
        "tampered_scheduled_dataset_payload",
        "tampered_scheduled_sessions_summary",
        "tampered_native_future_missing_day",
        "tampered_native_reviewed_dataset",
        "tampered_row_count_fabricated",
        "tampered_row_count_bool",
        "both_scheduled_and_reviewed_present",
        "scheduled_with_non_empty_future_rows",
    ],
)
def test_runner_rejects_cross_year_tampering_and_single_segment_bypass(
    tmp_path: Path, market: str, tamper: str
) -> None:
    spec = MARKET_SPECS[market]
    exp = "2027-01-15"
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=spec["run_open_2026_12_31"],
        positions=[_position(market, lot_id="lot-tamper", expiration=exp)],
    )
    use_native_future = tamper in {"tampered_native_future_missing_day", "tampered_native_reviewed_dataset"}
    native_rows = _reviewed_native_rows(market, start="2027-01-01", end=exp)

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-31":
            return _ok_receipt([spec["current_row_2026_12_31"]])
        return _ok_receipt(native_rows if use_native_future else [])

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler),
    )
    base_req = deepcopy(enriched["accounts"]["lx"]["requirements"][0])
    assert base_req["trading_calendar_status"] == "ok"

    req = deepcopy(base_req)
    days = json.loads(req["trading_calendar_dates"])
    receipt = req["trading_calendar_receipt"]

    if tamper == "single_segment_bypass":
        req["trading_calendar_receipt"] = {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "row_count": len(days),
        }
        req["trading_calendar_input_hash"] = canonical_sha256(
            {"market": market, "start": "2026-12-31", "end": exp, "dates": days}
        )
    elif tamper == "first_segment_crosses_year":
        receipt["current_receipt"]["end"] = "2027-01-04"
    elif tamper == "tampered_input_hash":
        req["trading_calendar_input_hash"] = "0" * 64
    elif tamper == "tampered_dates_self_reported":
        bad_days = days[:-1]
        req["trading_calendar_dates"] = json.dumps(bad_days, separators=(",", ":"))
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=bad_days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=receipt.get("scheduled_next_year"),
            reviewed_next_year_dataset=receipt.get("reviewed_next_year_dataset"),
        )
    elif tamper == "tampered_scheduled_dataset_hash":
        receipt["scheduled_next_year"]["dataset_hash"] = "f" * 64
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=receipt.get("scheduled_next_year"),
            reviewed_next_year_dataset=None,
        )
    elif tamper == "tampered_scheduled_dataset_payload":
        payload = receipt["scheduled_next_year"]["dataset_payload"]
        payload["closed_dates"] = [d for d in payload["closed_dates"] if d != "2027-01-01"]
        receipt["scheduled_next_year"]["dataset_hash"] = canonical_sha256(payload)
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=receipt.get("scheduled_next_year"),
            reviewed_next_year_dataset=None,
        )
    elif tamper == "tampered_scheduled_sessions_summary":
        sessions = dict(receipt["scheduled_next_year"]["sessions"])
        sessions.pop("2027-01-05")
        receipt["scheduled_next_year"]["sessions"] = sessions
        receipt["scheduled_next_year"]["sessions_sha256"] = canonical_sha256(sessions)
        bad_days = [d for d in days if d != "2027-01-05"]
        req["trading_calendar_dates"] = json.dumps(bad_days, separators=(",", ":"))
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=bad_days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=receipt.get("scheduled_next_year"),
            reviewed_next_year_dataset=None,
        )
    elif tamper == "tampered_native_future_missing_day":
        f_rows = [r for r in receipt["future_receipt"]["receipt"]["rows"] if r["time"] != "2027-01-12"]
        receipt["future_receipt"]["receipt"]["rows"] = f_rows
        receipt["future_receipt"]["receipt"]["row_count"] = len(f_rows)
        receipt["row_count"] = 1 + len(f_rows)
        bad_days = [d for d in days if d != "2027-01-12"]
        req["trading_calendar_dates"] = json.dumps(bad_days, separators=(",", ":"))
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=bad_days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=None,
            reviewed_next_year_dataset=receipt.get("reviewed_next_year_dataset"),
        )
    elif tamper == "tampered_native_reviewed_dataset":
        receipt["reviewed_next_year_dataset"]["closed_dates"] = []
        req["trading_calendar_input_hash"] = cross_year_calendar_input_hash(
            market=market,
            start=date(2026, 12, 31),
            end=date.fromisoformat(exp),
            dates=days,
            current_receipt=receipt["current_receipt"],
            future_receipt=receipt["future_receipt"],
            scheduled_next_year=None,
            reviewed_next_year_dataset=receipt.get("reviewed_next_year_dataset"),
        )
    elif tamper == "tampered_row_count_fabricated":
        receipt["row_count"] = len(days)
    elif tamper == "tampered_row_count_bool":
        receipt["row_count"] = True
    elif tamper == "both_scheduled_and_reviewed_present":
        receipt["reviewed_next_year_dataset"] = deepcopy(receipt["scheduled_next_year"]["dataset_payload"])
    elif tamper == "scheduled_with_non_empty_future_rows":
        receipt["future_receipt"]["receipt"]["rows"] = native_rows
        receipt["future_receipt"]["receipt"]["row_count"] = len(native_rows)
        receipt["row_count"] = 1 + len(native_rows)

    ev, aligned = _close_advice_calendar_evidence(
        requirement=req,
        quote={"market": market, "snapshot_received_at_utc": spec["run_open_2026_12_31"].isoformat()},
        market=market,
        market_date=date(2026, 12, 31),
        expiration=exp,
    )
    assert aligned is False
    assert ev["trading_calendar_status"] == "unavailable"
    assert ev["trading_calendar_reason"] == "calendar_receipt_or_hash_mismatch"
    assert ev["remaining_trading_sessions"] is None


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize("fail_group", ["none", "2027_fails", "2026_fails"])
def test_same_year_and_cross_year_isolated_in_same_batch(
    tmp_path: Path, market: str, fail_group: str
) -> None:
    spec = MARKET_SPECS[market]
    # Use 2026-12-30 so same-year lot (exp 2026-12-30) queries 2026-12-30..2026-12-30 while
    # cross-year 2027 lot queries 2026-12-30..2026-12-31 and 2027-01-01..2027-01-15.
    run_dec_30 = spec["run_open_2026_12_31"] - timedelta(days=1)
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=run_dec_30,
        positions=[
            _position(market, lot_id="lot-2026", expiration="2026-12-30"),
            _position(market, lot_id="lot-2027", expiration="2027-01-15"),
            _position(market, lot_id="lot-2028", expiration="2028-01-21"),
        ],
    )
    row_dec_30 = {"time": "2026-12-30", "trade_date_type": "WHOLE"}

    def handler_dec_30(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-30" and kw["end"] == "2026-12-30":
            if fail_group == "2026_fails":
                raise RuntimeError("same-year failed")
            return _ok_receipt([row_dec_30])
        if kw["start"] == "2026-12-30" and kw["end"] == "2026-12-31":
            return _ok_receipt([row_dec_30, spec["current_row_2026_12_31"]])
        if kw["start"] == "2027-01-01" and kw["end"] == "2027-01-15":
            if fail_group == "2027_fails":
                raise RuntimeError("next-year failed")
            return _ok_receipt([])
        raise AssertionError(f"unexpected call: {kw}")

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler_dec_30),
    )
    by_lot = {r["position_lot_id"]: r for r in enriched["accounts"]["lx"]["requirements"]}
    assert by_lot["lot-2028"]["trading_calendar_status"] == "unavailable"
    assert by_lot["lot-2028"]["trading_calendar_reason"] == "calendar_cross_year_unsupported"

    if fail_group == "none":
        assert by_lot["lot-2026"]["trading_calendar_status"] == "ok"
        assert by_lot["lot-2026"]["trading_calendar_receipt"]["page_count"] == 1
        assert "current_receipt" not in by_lot["lot-2026"]["trading_calendar_receipt"]
        assert by_lot["lot-2027"]["trading_calendar_status"] == "ok"
        assert by_lot["lot-2027"]["trading_calendar_receipt"]["page_count"] == 2
        assert by_lot["lot-2027"]["trading_calendar_receipt"]["row_count"] == 2
    elif fail_group == "2027_fails":
        assert by_lot["lot-2026"]["trading_calendar_status"] == "ok"
        assert by_lot["lot-2026"]["trading_calendar_receipt"]["page_count"] == 1
        assert by_lot["lot-2027"]["trading_calendar_status"] == "unavailable"
    elif fail_group == "2026_fails":
        assert by_lot["lot-2026"]["trading_calendar_status"] == "unavailable"
        assert by_lot["lot-2027"]["trading_calendar_status"] == "ok"
        assert by_lot["lot-2027"]["trading_calendar_receipt"]["page_count"] == 2


@pytest.mark.parametrize("market", ["HK", "US"])
def test_runner_rejects_reverse_cross_group_year_borrowing(
    tmp_path: Path, market: str
) -> None:
    """R1 regression: a same-year lot whose group failed must not borrow a next-year group's receipt."""
    spec = MARKET_SPECS[market]
    run_dec_30 = spec["run_open_2026_12_31"] - timedelta(days=1)
    plan_path = _build_and_publish_plan(
        tmp_path,
        market=market,
        run_started_at_utc=run_dec_30,
        positions=[
            _position(market, lot_id="lot-2026", expiration="2026-12-30"),
            _position(market, lot_id="lot-2027-jan", expiration="2027-01-05"),
            _position(market, lot_id="lot-2027-feb", expiration="2027-02-19"),
        ],
    )
    row_dec_30 = {"time": "2026-12-30", "trade_date_type": "WHOLE"}

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-30" and kw["end"] == "2026-12-30":
            raise RuntimeError("same-year calendar failed")
        if kw["start"] == "2026-12-30" and kw["end"] == "2026-12-31":
            return _ok_receipt([row_dec_30, spec["current_row_2026_12_31"]])
        if kw["start"] == "2027-01-01" and kw["end"] == "2027-02-19":
            return _ok_receipt([])
        raise AssertionError(f"unexpected call: {kw}")

    enriched = enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id="run-cross-year",
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler),
    )
    by_lot = {r["position_lot_id"]: r for r in enriched["accounts"]["lx"]["requirements"]}
    assert by_lot["lot-2026"]["trading_calendar_status"] == "unavailable"
    assert by_lot["lot-2027-jan"]["trading_calendar_status"] == "ok"
    assert by_lot["lot-2027-feb"]["trading_calendar_status"] == "ok"

    quote = {
        "market": market,
        "snapshot_received_at_utc": run_dec_30.isoformat(),
    }
    state_stamp = (run_dec_30 + timedelta(seconds=5)).isoformat()

    # Same expiration year sharing farthest group end (2027-01-05 using 2027-02-19 group) must still pass.
    jan_req = {
        **by_lot["lot-2027-jan"],
        "market_state_after_snapshot": "MORNING",
        "market_state_received_at_utc": state_stamp,
    }
    ev_jan, aligned_jan = _close_advice_calendar_evidence(
        requirement=jan_req,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 30),
        expiration="2027-01-05",
    )
    assert aligned_jan is True
    assert ev_jan["trading_calendar_status"] == "ok"
    # 2026-12-30 (open) + 2026-12-31 + 2027-01-04 + 2027-01-05 = 4 sessions
    assert ev_jan["remaining_trading_sessions"] == 4

    # Reverse cross-group borrowing: keep 2026 lot identity/expiration/market/start,
    # copy 2027 group's real request_end, receipt, dates, input_hash, status without recomputing hash.
    borrowed_2026 = deepcopy(by_lot["lot-2026"])
    donor_2027 = by_lot["lot-2027-feb"]
    borrowed_2026.pop("trading_calendar_reason", None)
    borrowed_2026.update(
        {
            "trading_calendar_request_end": donor_2027["trading_calendar_request_end"],
            "trading_calendar_receipt": deepcopy(donor_2027["trading_calendar_receipt"]),
            "trading_calendar_dates": donor_2027["trading_calendar_dates"],
            "trading_calendar_input_hash": donor_2027["trading_calendar_input_hash"],
            "trading_calendar_status": donor_2027["trading_calendar_status"],
            "market_state_after_snapshot": "MORNING",
            "market_state_received_at_utc": state_stamp,
        }
    )
    ev_borrowed, aligned_borrowed = _close_advice_calendar_evidence(
        requirement=borrowed_2026,
        quote=quote,
        market=market,
        market_date=date(2026, 12, 30),
        expiration="2026-12-30",
    )
    assert aligned_borrowed is False
    assert ev_borrowed["trading_calendar_status"] == "unavailable"
    assert ev_borrowed["trading_calendar_reason"] == "calendar_receipt_or_hash_mismatch"
    assert ev_borrowed["remaining_trading_sessions"] is None


@pytest.mark.parametrize("market", ["HK", "US"])
def test_cross_year_end_to_end_runner_history_and_brief_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, market: str
) -> None:
    from src.application import close_advice_required_data as plan_mod
    from src.application import required_data_snapshot as snap_mod
    from src.application.opend_symbol_outputs import publish_required_data_quote_snapshot, save_outputs
    from src.application.positions.context_builder import build_context
    from src.application.required_data_plan_identity import (
        build_required_data_expected_fetch_contract,
        required_data_plan_id,
    )
    from src.application.required_data_snapshot import seal_required_data_snapshot

    clock_state = {"now": MARKET_SPECS[market]["run_open_2026_12_31"] + timedelta(seconds=2)}

    class _FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            current = clock_state["now"]
            return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)

    monkeypatch.setattr(plan_mod, "datetime", _FrozenClock)
    monkeypatch.setattr(snap_mod, "datetime", _FrozenClock)

    spec = MARKET_SPECS[market]
    run_id = "run-2026-12-31"
    run_dir = tmp_path / "output_runs" / run_id
    required_root = run_dir / "required_data"
    (required_root / "raw").mkdir(parents=True)
    (required_root / "parsed").mkdir(parents=True)
    state_dir = run_dir / "state"
    state_dir.mkdir()
    account_state = run_dir / "accounts" / "lx" / "state"
    account_state.mkdir(parents=True)
    output_dir = run_dir / "accounts" / "lx"

    cfg = _config(market)
    started = spec["run_open_2026_12_31"]
    observed_at = started
    completed_at = started + timedelta(seconds=1)
    market_day = close_advice_market_date(started, market)
    assert market_day == date(2026, 12, 31)

    exp_near = "2027-01-05"
    exp_far = "2027-02-19"
    pos_near = _position(market, lot_id="lot-near", expiration=exp_near)
    pos_far = _position(market, lot_id="lot-far", expiration=exp_far)
    position_records = [pos_near, pos_far]

    plan = build_close_advice_required_data_plan(
        run_id=run_id,
        run_started_at_utc=started,
        account_configs={"lx": cfg},
        base_config=cfg,
        markets_to_run=[market],
        position_records_by_account={"lx": position_records},
    )
    plan_path = state_dir / PLAN_FILE_NAME
    publish_close_advice_required_data_plan(path=plan_path, payload=plan)

    dte_near = (date.fromisoformat(exp_near) - market_day).days
    dte_far = (date.fromisoformat(exp_far) - market_day).days
    strike = spec["strike"]
    spot = spec["spot"]
    side_plan = {
        "option_type": "put",
        "min_dte": dte_near,
        "max_dte": dte_far,
        "explicit_expirations": [exp_near, exp_far],
        "strike_window": {
            "min_strike": strike,
            "max_strike": strike,
            "source": "close_advice_fixture",
            "buffer_applied": False,
            "buffer_pct": 0.0,
            "base_min_strike": strike,
            "base_max_strike": strike,
        },
        "planning_reason": "close_advice_fixture",
        "source_fields": ["open_position"],
        "spot_reference": spot,
        "min_strike": strike,
        "max_strike": strike,
        "expiration_count": 2,
        "required_exact_strikes_by_expiration": {exp_near: [strike], exp_far: [strike]},
    }
    fetch_plan = {
        "symbol": spec["symbol"],
        "spot_reference": spot,
        "require_realized_volatility": False,
        "side_plans": [side_plan],
        "merged_requests": [
            {
                "symbol": spec["symbol"],
                "limit_expirations": 8,
                "host": "127.0.0.1",
                "port": 11111,
                "option_types": ["put"],
                "explicit_expirations": [exp_near, exp_far],
                "trading_date": market_day.isoformat(),
                "min_dte": dte_near,
                "max_dte": dte_far,
                "side_strike_windows": {"put": {"min_strike": strike, "max_strike": strike}},
                "include_realized_volatility": False,
                "side_plans": [side_plan],
                "planning_reason": "close_advice_fixture",
            }
        ],
        "expiration_discovery_complete": True,
        "expiration_discovery_error": None,
        "expiration_discovery": {
            "outcome": "success_rows",
            "reason_code": None,
            "expirations": [exp_near, exp_far],
            "observed_at_utc": observed_at.isoformat(),
            "completed_at_utc": completed_at.isoformat(),
            "request_identity": {
                "symbol": spec["symbol"],
                "underlier": spec["underlier"],
                "source": "opend",
                "host": "127.0.0.1",
                "port": 11111,
                "trading_date": market_day.isoformat(),
            },
            "error": None,
        },
        "projection_outcome": "success_rows",
        "projected_expirations": [exp_near, exp_far],
    }
    expected_contract = build_required_data_expected_fetch_contract(
        symbol=spec["symbol"],
        fetch_plan=fetch_plan,
        source="opend",
        host="127.0.0.1",
        port=11111,
    )
    rows_payload = [
        {
            "symbol": spec["symbol"],
            "market": market,
            "option_type": "put",
            "expiration": exp_near,
            "dte": dte_near,
            "contract_symbol": f"{spec['symbol']}-P-NEAR",
            "strike": strike,
            "spot": spot,
            "bid": 0.01,
            "ask": 0.05,
            "mid": 0.03,
            "last_price": 0.05,
            "implied_volatility": 0.3,
            "delta": -0.04,  # |delta| <= 0.05 -> near-expiry 3-session hold!
            "snapshot_requested_at_utc": observed_at.isoformat(),
            "snapshot_received_at_utc": completed_at.isoformat(),
            "spot_observed_at_utc": observed_at.isoformat(),
            "market_state": "MORNING",
            "underlier_observation_status": "ready",
            "underlier_sec_status": "NORMAL",
            "underlier_suspension": False,
            "option_sec_status": "NORMAL",
            "option_suspension": False,
            "multiplier": spec["multiplier"],
            "currency": spec["currency"],
        },
        {
            "symbol": spec["symbol"],
            "market": market,
            "option_type": "put",
            "expiration": exp_far,
            "dte": dte_far,
            "contract_symbol": f"{spec['symbol']}-P-FAR",
            "strike": strike,
            "spot": spot,
            "bid": 0.05,
            "ask": 0.10,
            "mid": 0.075,
            "last_price": 0.10,
            "implied_volatility": 0.3,
            "delta": -0.22,
            "snapshot_requested_at_utc": observed_at.isoformat(),
            "snapshot_received_at_utc": completed_at.isoformat(),
            "spot_observed_at_utc": observed_at.isoformat(),
            "market_state": "MORNING",
            "underlier_observation_status": "ready",
            "underlier_sec_status": "NORMAL",
            "underlier_suspension": False,
            "option_sec_status": "NORMAL",
            "option_suspension": False,
            "multiplier": spec["multiplier"],
            "currency": spec["currency"],
        },
    ]
    quote_payload = {
        "symbol": spec["symbol"],
        "underlier_code": spec["underlier"],
        "meta": {
            "status": "ok",
            "source": "opend",
            "host": "127.0.0.1",
            "port": 11111,
            "trading_date": market_day.isoformat(),
            "source_outcome": "success_rows",
            "source_observed_at": observed_at.isoformat(),
            "completed_at_utc": completed_at.isoformat(),
            "snapshot_requested_codes": 2,
            "snapshot_returned_codes": 2,
            "snapshot_missing_codes": 0,
            "snapshot_unexpected_codes": 0,
            "snapshot_requested_code_set": [f"{spec['symbol']}-P-NEAR", f"{spec['symbol']}-P-FAR"],
            "snapshot_returned_code_set": [f"{spec['symbol']}-P-NEAR", f"{spec['symbol']}-P-FAR"],
            "snapshot_missing_code_set": [],
            "snapshot_unexpected_code_set": [],
            "snapshot_complete": True,
        },
        "rows": rows_payload,
    }
    raw_path, csv_path = save_outputs(tmp_path, spec["symbol"], quote_payload, output_root=required_root)
    publish_required_data_quote_snapshot(
        runtime_root=tmp_path,
        producer_root=required_root,
        producer_run_id=run_id,
        symbol=spec["symbol"],
        raw_path=raw_path,
        csv_path=csv_path,
        fetch_plan=fetch_plan,
        fetch_policy={"source": "opend", "host": "127.0.0.1", "port": 11111},
        expected_fetch_contract=expected_contract,
        source_observed_at=observed_at,
        completed_at=completed_at,
        now=completed_at,
    )

    def handler(kw: dict[str, Any]) -> dict[str, Any]:
        if kw["start"] == "2026-12-31":
            return _ok_receipt([spec["current_row_2026_12_31"]])
        return _ok_receipt([])

    enrich_close_advice_required_data_plan(
        plan_path=plan_path,
        expected_run_id=run_id,
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler, market_state="MORNING"),
    )
    # Pin post-snapshot timestamps cleanly to the simulated 2026-12-31 clock so
    # current_position_advice_evidence accepts the frozen quotes as current.
    plan_data = load_close_advice_required_data_plan(path=plan_path, expected_run_id=run_id)
    stamp = (completed_at + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    for req in plan_data["accounts"]["lx"]["requirements"]:
        req["market_state_received_at_utc"] = stamp
        req["quote_rights_received_at_utc"] = stamp
    publish_close_advice_required_data_plan(path=plan_path, payload=plan_data)

    manifest_path = state_dir / "required_data_snapshot_manifest.json"
    plan_items = [
        {
            "symbol": spec["symbol"],
            "source": "opend",
            "fetch_plan": fetch_plan,
            "fetch_binding": expected_contract["fetch_binding"],
            "expected_fetch_contract": expected_contract,
            "projection_outcome": "success_rows",
            "discovery_status": "complete",
        }
    ]
    seal_required_data_snapshot(
        manifest_path=manifest_path,
        required_data_root=required_root,
        run_id=run_id,
        prefetch_summary={
            "global_required_data_plan": {
                "plan_id": required_data_plan_id(plan_items),
                "symbols": plan_items,
            },
            "symbols": [],
            "results": [],
        },
        close_advice_required_data_plan_path=plan_path,
    )
    context_path = account_state / "positions_context.json"
    context = build_context(
        position_records,
        broker="富途",
        account="lx",
        observed_at=started,
    )
    context_path.write_text(json.dumps(context, ensure_ascii=False), encoding="utf-8")

    result = run_close_advice(
        config=cfg,
        context_path=context_path,
        required_data_root=required_root,
        output_dir=output_dir,
        base_dir=tmp_path,
        markets_to_run=[market],
        required_data_snapshot_manifest=manifest_path,
        required_data_snapshot_run_id=run_id,
        close_advice_required_data_plan=plan_path,
        account="lx",
        now_utc=completed_at + timedelta(seconds=5),
    )
    assert result["status"] == "ok"

    report_csv = output_dir / "close_advice.csv"
    snapshot = read_close_advice_report_snapshot(
        csv_path=report_csv,
        account="lx",
        desired_market=market,
        expected_run_id=run_id,
        expected_quote_mode="frozen_snapshot",
    )
    assert snapshot["validation"]["ok"] is True
    reader = csv.DictReader(StringIO(snapshot["csv_bytes"].decode("utf-8")))
    assert list(reader.fieldnames or []) == OUTPUT_COLUMNS
    rows_by_lot = {row["position_lot_id"]: row for row in reader}
    assert rows_by_lot["lot-near"]["policy_version"] == V4_CLOSE_POLICY_VERSION
    assert rows_by_lot["lot-near"]["trading_calendar_status"] == "ok"
    assert rows_by_lot["lot-near"]["remaining_trading_sessions"] == "3"
    assert rows_by_lot["lot-near"]["recommendation_state"] == "hold"

    assert rows_by_lot["lot-far"]["policy_version"] == V4_CLOSE_POLICY_VERSION
    assert rows_by_lot["lot-far"]["trading_calendar_status"] == "ok"
    assert int(rows_by_lot["lot-far"]["remaining_trading_sessions"]) > 3
    assert rows_by_lot["lot-far"]["recommendation_state"] == "close"

    # Consumer 1: daily_decision_brief_service loads and projects sealed cross-year close_advice.csv.
    source_artifacts: list[dict[str, Any]] = []
    data_gaps: list[dict[str, Any]] = []
    brief_rows, available = _load_close_advice(
        path=report_csv,
        run_account_dir=output_dir,
        market=market,
        account="lx",
        run_id=run_id,
        source_artifacts=source_artifacts,
        data_gaps=data_gaps,
    )
    assert available is True and not data_gaps and len(brief_rows) == 2
    projected = {
        r["position_lot_id"]: _position_view(r, notification_eligible=False, close_actionable=True)
        for r in brief_rows
    }
    assert projected["lot-near"]["trading_calendar_status"] == "ok"
    assert projected["lot-near"]["remaining_trading_sessions"] == 3
    assert projected["lot-far"]["trading_calendar_status"] == "ok"

    # Consumer 2: position_advice_history resolves sealed cross-year reference cleanly.
    ref_pos = {
        "lot_id": "lot-far",
        "account": "lx",
        "broker": "富途",
        "symbol": spec["symbol"],
        "option_type": "put",
        "side": "short",
        "expiration": exp_far,
        "strike": strike,
        "contracts_open": 1,
        "multiplier": spec["multiplier"],
        "currency": spec["currency"],
        "premium": 3.01,
        "opened_at": int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp() * 1000),
    }
    refs = find_position_references(
        [ref_pos],
        report_paths=[report_csv],
        provider="opend",
        now_utc=datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc),
    )
    assert refs[0] is not None
    assert refs[0]["reference_recommendation_state"] == "close"
    assert refs[0]["trading_calendar_status"] == "ok"

    # Consumer 3: closing_baseline_for crosses 2026-12-31 -> 2027-01-04 for attach_close_changes.
    close_run_id = "run-2026-12-31-close"
    close_run_dir = tmp_path / "output_runs" / close_run_id
    close_output_dir = close_run_dir / "accounts" / "lx"
    close_state_dir = close_run_dir / "state"
    close_state_dir.mkdir(parents=True)
    close_required_root = close_run_dir / "required_data"
    (close_required_root / "raw").mkdir(parents=True)
    (close_required_root / "parsed").mkdir(parents=True)

    close_at = spec["run_close_2026_12_31"]
    clock_state["now"] = close_at + timedelta(seconds=2)
    close_plan = build_close_advice_required_data_plan(
        run_id=close_run_id,
        run_started_at_utc=close_at,
        account_configs={"lx": cfg},
        base_config=cfg,
        markets_to_run=[market],
        position_records_by_account={"lx": [pos_far]},
    )
    close_plan_path = close_state_dir / PLAN_FILE_NAME
    publish_close_advice_required_data_plan(path=close_plan_path, payload=close_plan)
    enrich_close_advice_required_data_plan(
        plan_path=close_plan_path,
        expected_run_id=close_run_id,
        gateway_factory=lambda **_kw: _RecordingGateway(market, handler, market_state="CLOSED"),
    )
    close_plan_data = load_close_advice_required_data_plan(path=close_plan_path, expected_run_id=close_run_id)
    close_stamp = (close_at + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    for req in close_plan_data["accounts"]["lx"]["requirements"]:
        req["market_state_received_at_utc"] = close_stamp
        req["quote_rights_received_at_utc"] = close_stamp
    publish_close_advice_required_data_plan(path=close_plan_path, payload=close_plan_data)

    close_spot = strike / (1 - 0.035)
    close_side_plan = {
        **side_plan,
        "spot_reference": close_spot,
        "min_dte": dte_far,
        "max_dte": dte_far,
        "explicit_expirations": [exp_far],
        "expiration_count": 1,
        "required_exact_strikes_by_expiration": {exp_far: [strike]},
    }
    close_fetch_plan = {
        **fetch_plan,
        "spot_reference": close_spot,
        "side_plans": [close_side_plan],
        "merged_requests": [{**fetch_plan["merged_requests"][0], "explicit_expirations": [exp_far], "min_dte": dte_far, "side_plans": [close_side_plan]}],
        "expiration_discovery": {
            **fetch_plan["expiration_discovery"],
            "expirations": [exp_far],
            "observed_at_utc": close_at.isoformat(),
            "completed_at_utc": close_at.isoformat(),
        },
        "projected_expirations": [exp_far],
    }
    close_expected = build_required_data_expected_fetch_contract(
        symbol=spec["symbol"],
        fetch_plan=close_fetch_plan,
        source="opend",
        host="127.0.0.1",
        port=11111,
    )
    close_quote_payload = {
        "symbol": spec["symbol"],
        "underlier_code": spec["underlier"],
        "meta": {
            **{k: v for k, v in quote_payload["meta"].items() if k != "required_data_coverage"},
            "source_observed_at": close_at.isoformat(),
            "completed_at_utc": close_at.isoformat(),
            "snapshot_requested_codes": 1,
            "snapshot_returned_codes": 1,
            "snapshot_requested_code_set": [f"{spec['symbol']}-P-FAR"],
            "snapshot_returned_code_set": [f"{spec['symbol']}-P-FAR"],
        },
        "rows": [
            {
                **rows_payload[1],
                "spot": strike / (1 - 0.035),
                "bid": 0.20,
                "ask": 0.25,
                "mid": 0.225,
                "delta": -0.12,  # regular risk at close
                "market_state": "CLOSED",
                "underlier_observation_status": "market_closed",
                "snapshot_requested_at_utc": close_at.isoformat(),
                "snapshot_received_at_utc": close_at.isoformat(),
                "spot_observed_at_utc": close_at.isoformat(),
            }
        ],
    }
    c_raw, c_csv = save_outputs(tmp_path, spec["symbol"], close_quote_payload, output_root=close_required_root)
    publish_required_data_quote_snapshot(
        runtime_root=tmp_path,
        producer_root=close_required_root,
        producer_run_id=close_run_id,
        symbol=spec["symbol"],
        raw_path=c_raw,
        csv_path=c_csv,
        fetch_plan=close_fetch_plan,
        fetch_policy={"source": "opend", "host": "127.0.0.1", "port": 11111},
        expected_fetch_contract=close_expected,
        source_observed_at=close_at,
        completed_at=close_at,
        now=close_at,
    )
    close_manifest = close_state_dir / "required_data_snapshot_manifest.json"
    close_plan_items = [
        {
            "symbol": spec["symbol"],
            "source": "opend",
            "fetch_plan": close_fetch_plan,
            "fetch_binding": close_expected["fetch_binding"],
            "expected_fetch_contract": close_expected,
            "projection_outcome": "success_rows",
            "discovery_status": "complete",
        }
    ]
    seal_required_data_snapshot(
        manifest_path=close_manifest,
        required_data_root=close_required_root,
        run_id=close_run_id,
        prefetch_summary={
            "global_required_data_plan": {
                "plan_id": required_data_plan_id(close_plan_items),
                "symbols": close_plan_items,
            },
            "symbols": [],
            "results": [],
        },
        close_advice_required_data_plan_path=close_plan_path,
    )
    close_ctx = close_output_dir / "state" / "positions_context.json"
    close_ctx.parent.mkdir(parents=True, exist_ok=True)
    close_ctx.write_text(
        json.dumps(build_context([pos_far], broker="富途", account="lx", observed_at=close_at), ensure_ascii=False),
        encoding="utf-8",
    )
    close_res = run_close_advice(
        config=cfg,
        context_path=close_ctx,
        required_data_root=close_required_root,
        output_dir=close_output_dir,
        base_dir=tmp_path,
        markets_to_run=[market],
        required_data_snapshot_manifest=close_manifest,
        required_data_snapshot_run_id=close_run_id,
        close_advice_required_data_plan=close_plan_path,
        account="lx",
        now_utc=close_at + timedelta(seconds=5),
    )
    # A CLOSED snapshot is not currently actionable, so run_close_advice marks status=degraded
    # while still sealing closing_baseline_for="2027-01-04" for next-day change tracking.
    assert close_res["status"] == "degraded"
    close_snap = read_close_advice_report_snapshot(
        csv_path=close_output_dir / "close_advice.csv",
        account="lx",
        desired_market=market,
        expected_run_id=close_run_id,
        expected_quote_mode="frozen_snapshot",
    )
    assert close_snap["validation"]["ok"] is True
    close_rows = list(csv.DictReader(StringIO(close_snap["csv_bytes"].decode("utf-8"))))
    assert close_rows[0]["closing_baseline_for"] == "2027-01-04"
    assert close_rows[0]["v4_risk_level"] == "regular"

    next_day_row = {
        "account": "lx",
        "position_lot_id": "lot-far",
        "input_source": "ledger",
        "position_economics_sha256": position_economics_sha256(ref_pos),
        "market_data_provider": "opend",
        "policy_version": V4_CLOSE_POLICY_VERSION,
        "recommendation_state": "close",
        "v4_risk_level": "high",
        "assessment_mode": "current",
        "all_in_close_cost": 12.0,
        "delta": -0.23,
        "otm_distance": 0.018,
    }
    attach_close_changes(
        [next_day_row],
        base=tmp_path,
        account="lx",
        market=market,
        market_date="2027-01-04",
    )
    assert next_day_row["previous_abs_delta"] == pytest.approx(0.12)
    assert next_day_row["previous_otm_distance"] == pytest.approx(0.035)
