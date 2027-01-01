"""Cross-year closed-market calendar tests for OM #1662 (HK/US, both entrypoints)."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.opening_quote_policy import resolve_closed_market_reference
from domain.domain.performance.strategy_evaluation import (
    completed_daily_close_market,
    completed_stock_close_reference,
    eligible_stock_marks,
    intraday_trading_age_from_calendar,
)
from domain.domain.scheduled_calendar_policy import REVIEWED_SCHEDULED_YEAR_ANCHORS
from src.adapters.futu import market_snapshot_fetching as snapshot_fetching
from src.adapters.futu import symbol_fetching as symbol_fetching
from src.application import scheduled_market_calendar as cal_mod
from src.application import short_vol_metrics as rv_mod
from src.application.opend_fetch_config import OpenDFetchLimits
from src.application.opening_quote_evidence import (
    normalize_underlier_observation,
    stock_valuation_quote_unavailable_reason,
)
from src.application.opend_utils import normalize_underlier
from src.adapters.futu import gateway as futu_gateway


MARKET_CASES = [
    (
        "HK",
        "0700.HK",
        "HK.00700",
        "2026-12-31T05:00:00+00:00",  # 2026-12-31 13:00 HKT (after HK MORNING close 12:00 HKT)
        "2026-12-31 12:00:00",
        "2026-12-31T04:00:00+00:00",
        "2027-01-04T01:30:00+00:00",  # 2027-01-04 09:30 HKT
    ),
    (
        "US",
        "NVDA",
        "US.NVDA",
        "2026-12-31T22:00:00+00:00",  # 2026-12-31 17:00 EST (after US WHOLE close 16:00 EST)
        "2026-12-31 16:00:00",
        "2026-12-31T21:00:00+00:00",
        "2027-01-04T14:30:00+00:00",  # 2027-01-04 09:30 EST
    ),
]


class _CrossYearCalendarGateway:
    """Mimics ECS OpenD across year boundaries: 2026 rows up to 12/31; 2027 configurable."""

    def __init__(
        self,
        market: str,
        *,
        future_rows: list[dict[str, Any]] | None = None,
        current_year: int = 2026,
        current_override: dict[str, Any] | None = None,
        future_override: dict[str, Any] | None = None,
        current_exc: Exception | None = None,
        future_exc: Exception | None = None,
        omit_current_completed: bool = False,
    ) -> None:
        self.market = market
        self.current_year = current_year
        self.future_rows = list(future_rows) if future_rows is not None else []
        self.current_override = current_override
        self.future_override = future_override
        self.current_exc = current_exc
        self.future_exc = future_exc
        self.omit_current_completed = omit_current_completed
        self.calendar_calls: list[dict[str, Any]] = []
        self.history_calls: list[dict[str, Any]] = []

    def _current_year_rows(self, start: date, end: date) -> list[dict[str, Any]]:
        if self.omit_current_completed:
            return [{"time": f"{self.current_year}-12-31", "trade_date_type": "MORNING" if self.market == "HK" else "WHOLE"}]
        rows: list[dict[str, Any]] = []
        cursor = start
        while cursor <= end:
            if cursor.year == self.current_year and cursor.weekday() < 5 and cursor != date(self.current_year, 12, 25):
                kind = "WHOLE"
                if self.market == "HK" and cursor in {date(self.current_year, 12, 24), date(self.current_year, 12, 31)}:
                    kind = "MORNING"
                elif self.market == "US" and self.current_year == 2026 and cursor == date(2026, 12, 24):
                    kind = "MORNING"
                elif self.market == "US" and self.current_year == 2027 and cursor == date(2027, 12, 24):
                    cursor += timedelta(days=1)
                    continue
                rows.append({"time": cursor.isoformat(), "trade_date_type": kind})
            cursor += timedelta(days=1)
        return rows

    def get_trading_days_with_receipt(self, **kwargs: Any) -> dict[str, Any]:
        self.calendar_calls.append(dict(kwargs))
        start = date.fromisoformat(kwargs["start"])
        end = date.fromisoformat(kwargs["end"])
        if start.year == self.current_year + 1:
            if self.future_exc is not None:
                raise self.future_exc
            if self.future_override is not None:
                return deepcopy(self.future_override)
            rows = [
                row
                for row in self.future_rows
                if start.isoformat() <= str(row.get("time") or "") <= end.isoformat()
            ]
            return {
                "retcode": 0,
                "coverage_complete": True,
                "pagination_complete": True,
                "page_count": 1,
                "rows": rows,
            }
        if self.current_exc is not None:
            raise self.current_exc
        if self.current_override is not None:
            return deepcopy(self.current_override)
        return {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "rows": self._current_year_rows(start, end),
        }

    def request_history_kline(self, **kwargs: Any) -> dict[str, Any]:
        self.history_calls.append(dict(kwargs))
        code = kwargs["code"]
        close = 400.0 if self.market == "HK" else 135.5
        return {
            "data": pd.DataFrame([{"code": code, "time_key": f"{kwargs['start']} 00:00:00", "close": close}]),
            "page_req_key": None,
        }


def _make_obs(market: str, code: str, now: datetime, obs_update: str, *, market_state: str = "CLOSED"):
    obs = normalize_underlier_observation(
        code=code,
        market=market,
        snapshot_row={
            "code": code,
            "last_price": 400.0 if market == "HK" else 135.5,
            "update_time": obs_update,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": code, "market_state": market_state},
        now_utc=now,
    )
    assert obs.status == "market_closed"
    return obs


def _native_2027_rows(
    market: str = "HK",
    start_day: str = "2027-01-01",
    end_day: str = "2027-01-14",
) -> list[dict[str, str]]:
    reviewed = cal_mod.load_reviewed_scheduled_calendar(market, 2027)
    assert reviewed is not None
    start = date.fromisoformat(start_day)
    end = date.fromisoformat(end_day)
    return [
        {"time": day.isoformat(), "trade_date_type": kind}
        for day, kind in sorted(reviewed.session_types.items())
        if start <= day <= end
    ]


# 1. Single-source reviewed 2027 calendar integrity & domain anchor parity


def test_single_source_reviewed_2027_calendars_and_domain_anchor_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert rv_mod._SCHEDULED_CALENDARS is cal_mod.REVIEWED_SCHEDULED_CALENDARS
    for market in ("HK", "US"):
        reviewed = cal_mod.load_reviewed_scheduled_calendar(market, 2027)
        assert reviewed is not None
        anchor = REVIEWED_SCHEDULED_YEAR_ANCHORS[(market, 2027)]
        assert set(anchor) == {"source", "dataset_version", "dataset_hash"}
        assert reviewed.source == anchor["source"]
        assert reviewed.dataset_version == anchor["dataset_version"]
        assert reviewed.dataset_hash == anchor["dataset_hash"]
        assert cal_mod.canonical_calendar_hash(reviewed.raw_payload) == anchor["dataset_hash"]
        assert reviewed.first_open_date == date(2027, 1, 4)
        assert reviewed.first_open_utc == (
            "2027-01-04T01:30:00+00:00" if market == "HK" else "2027-01-04T14:30:00+00:00"
        )

    # Tampering the pinned 2027 JSON must fail both load_reviewed_scheduled_calendar and load_scheduled_market_calendar.
    bad_file = tmp_path / "tampered_2027.json"
    bad_file.write_text('{"market": "HK"}', encoding="utf-8")
    _, digest, source = cal_mod.REVIEWED_SCHEDULED_CALENDARS[("HK", 2027)]
    monkeypatch.setitem(cal_mod.REVIEWED_SCHEDULED_CALENDARS, ("HK", 2027), (bad_file, digest, source))
    cal_mod.load_scheduled_market_calendar.cache_clear()
    try:
        with pytest.raises(ValueError, match="integrity mismatch"):
            cal_mod.load_reviewed_scheduled_calendar("HK", 2027)
        with pytest.raises(ValueError, match="integrity mismatch"):
            cal_mod.load_scheduled_market_calendar("HK", 2027)
    finally:
        cal_mod.load_scheduled_market_calendar.cache_clear()


# 2. Core cross-year empty 2027 -> reviewed scheduled plan (both markets, both entrypoints)


@pytest.mark.parametrize(
    ("market", "symbol", "code", "now_iso", "obs_update", "expected_effective", "expected_valid_until"),
    MARKET_CASES,
)
def test_cross_year_empty_2027_valuation_succeeds(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    expected_effective: str,
    expected_valid_until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    gw = _CrossYearCalendarGateway(market)
    quote = snapshot_fetching.get_stock_valuation_quote(
        gw,
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    assert quote["quote_status"] == "closed_market_carry"
    assert len(gw.calendar_calls) == 2
    assert gw.calendar_calls[0]["start"] == "2026-12-17"
    assert gw.calendar_calls[0]["end"] == "2026-12-31"
    assert gw.calendar_calls[1]["start"] == "2027-01-01"
    assert gw.calendar_calls[1]["end"] == "2027-01-14"

    carry = quote["market_evidence"]["closed_market_carry"]
    cal = carry["calendars"][market]
    # Real native receipts preserved unmodified; no fake 2027 rows spliced into Call 1.
    assert cal["end"] == "2026-12-31"
    assert all(row["time"] <= "2026-12-31" for row in cal["receipt"]["rows"])
    assert cal["future_receipt"]["start"] == "2027-01-01"
    assert cal["future_receipt"]["end"] == "2027-01-14"
    assert cal["future_receipt"]["receipt"]["rows"] == []
    scheduled = cal["scheduled_next_year"]
    assert scheduled["future_opend_status"] == "empty"
    assert scheduled["dataset_version"] == REVIEWED_SCHEDULED_YEAR_ANCHORS[(market, 2027)]["dataset_version"]
    assert scheduled["dataset_hash"] == REVIEWED_SCHEDULED_YEAR_ANCHORS[(market, 2027)]["dataset_hash"]
    assert scheduled["coverage_start"] == "2027-01-01"
    assert scheduled["coverage_end"] == "2027-12-31"
    assert scheduled["first_open_utc"] == expected_valid_until
    assert "2027-01-04" in scheduled["sessions"]

    mark = quote["market_evidence"]["stocks"][0]
    assert mark["effective_at_ms"] == int(datetime.fromisoformat(expected_effective).timestamp() * 1000)
    assert mark["valid_until_ms"] == int(datetime.fromisoformat(expected_valid_until).timestamp() * 1000)
    assert stock_valuation_quote_unavailable_reason(quote, now_ms) is None


@pytest.mark.parametrize(
    ("market", "symbol", "code", "now_iso", "obs_update", "_expected_effective", "expected_valid_until"),
    MARKET_CASES,
)
def test_cross_year_empty_2027_closed_reference_succeeds(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _expected_effective: str,
    expected_valid_until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    obs = _make_obs(market, code, now, obs_update)
    gw = _CrossYearCalendarGateway(market)
    req = symbol_fetching.FetchSymbolRequest(
        symbol=symbol,
        base_dir=tmp_path,
        allow_closed_market_reference=True,
    )
    ref = symbol_fetching._closed_market_reference(req, obs, gw, now)
    assert len(gw.calendar_calls) == 2
    assert gw.calendar_calls[0]["start"] == "2026-12-30"
    assert gw.calendar_calls[0]["end"] == "2026-12-31"
    assert gw.calendar_calls[1]["start"] == "2027-01-01"
    assert gw.calendar_calls[1]["end"] == "2027-01-14"
    assert ref["reference_date"] == "2026-12-31"
    assert ref["valid_until_utc"] == expected_valid_until
    cal = ref["calendar"]
    assert cal["request_end"] == "2026-12-31"
    assert all(day <= "2026-12-31" for day in cal["sessions"])
    assert cal["future_receipt"]["receipt"]["rows"] == []
    assert cal["scheduled_next_year"]["future_opend_status"] == "empty"
    assert cal["scheduled_next_year"]["first_open_utc"] == expected_valid_until


# 3. Holiday weekend (Jan 1-3) and exact expiry at 2027-01-04 09:30 local time & after


@pytest.mark.parametrize(
    ("market", "symbol", "code", "now_iso", "obs_update", "_expected_effective", "expected_valid_until"),
    MARKET_CASES,
)
def test_cross_year_expiry_at_jan4_0930_and_after_both_entrypoints(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _expected_effective: str,
    expected_valid_until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    valid_until_dt = datetime.fromisoformat(expected_valid_until)
    valid_until_ms = int(valid_until_dt.timestamp() * 1000)

    # Entrypoint 1: Build v2 quote on 2026-12-31, then revalidate across holiday & expiry boundaries.
    gw1 = _CrossYearCalendarGateway(market)
    quote = snapshot_fetching.get_stock_valuation_quote(
        gw1,
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    # Valid on Jan 1, Jan 2, Jan 3, and 1ms before Jan 4 09:30 local time.
    assert stock_valuation_quote_unavailable_reason(quote, valid_until_ms - 86_400_000) is None
    assert stock_valuation_quote_unavailable_reason(quote, valid_until_ms - 1) is None
    # Expired at exact Jan 4 09:30 local time, during Jan 4 lunch/midday, after Jan 4 close, and Jan 5.
    for expired_ms in (
        valid_until_ms,
        valid_until_ms + 3 * 3_600_000,   # Jan 4 12:30 local (HK lunch / US midday)
        valid_until_ms + 9 * 3_600_000,   # Jan 4 18:30 local (post-close)
        valid_until_ms + 30 * 3_600_000,  # Jan 5
    ):
        assert stock_valuation_quote_unavailable_reason(quote, expired_ms) is not None
        with pytest.raises(ValueError):
            eligible_stock_marks(market=quote["market_evidence"], at_ms=expired_ms)

    # Fresh fetch on Jan 2 (holiday weekend) also succeeds with valid_until == Jan 4 09:30.
    jan2 = valid_until_dt - timedelta(days=2)
    jan2_ms = int(jan2.timestamp() * 1000)
    obs_jan2 = _make_obs(market, code, jan2, obs_update)
    quote_jan2 = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs_jan2,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: jan2_ms,
    )
    assert quote_jan2["market_evidence"]["stocks"][0]["valid_until_ms"] == valid_until_ms

    # Entrypoint 2: Revalidate closed_market_reference before, at, and after Jan 4 09:30 local time.
    gw2 = _CrossYearCalendarGateway(market)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    ref = symbol_fetching._closed_market_reference(req, obs, gw2, now)
    cal = ref["calendar"]
    assert resolve_closed_market_reference(
        observation=obs.to_dict(), calendar=cal, now_utc=valid_until_dt - timedelta(seconds=1),
    )["valid_until_utc"] == expected_valid_until
    with pytest.raises(ValueError, match="^regular_session_active$"):
        resolve_closed_market_reference(observation=obs.to_dict(), calendar=cal, now_utc=valid_until_dt)
    for after_dt in (
        valid_until_dt + timedelta(hours=3),   # HK lunch / US midday on Jan 4
        valid_until_dt + timedelta(hours=9),   # Post-close Jan 4
        valid_until_dt + timedelta(days=1, hours=9),  # Jan 5
    ):
        with pytest.raises(ValueError):
            resolve_closed_market_reference(observation=obs.to_dict(), calendar=cal, now_utc=after_dt)


# 4. Real FutuGateway with ONLY SDK transport replaced (L001)


@pytest.mark.parametrize(
    ("market", "symbol", "code", "now_iso", "obs_update", "expected_effective", "expected_valid_until"),
    MARKET_CASES,
)
@pytest.mark.parametrize("sdk_mode", ["empty_2027", "native_2027", "error_2027"])
def test_real_futu_gateway_sdk_transport_only_both_markets_and_entrypoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    expected_effective: str,
    expected_valid_until: str,
    sdk_mode: str,
) -> None:
    forbidden = {"trade": 0, "quote": 0}

    def deny(kind: str):
        def _blocked(*args: Any, **kwargs: Any):
            forbidden[kind] += 1
            raise AssertionError(f"forbidden {kind}")
        return _blocked

    monkeypatch.setattr(futu_gateway, "build_futu_trade_context", deny("trade"))
    monkeypatch.setattr(futu_gateway, "build_futu_quote_context", deny("quote"))

    fixture = _CrossYearCalendarGateway(
        market,
        future_rows=_native_2027_rows(market) if sdk_mode == "native_2027" else [],
    )
    sdk_calls: list[dict[str, Any]] = []

    class _QuoteSDK:
        def request_trading_days(self, **kwargs: Any):
            sdk_calls.append(dict(kwargs))
            if str(kwargs.get("start", "")).startswith("2027") and sdk_mode == "error_2027":
                return -1, "synthetic opend 2027 failure"
            receipt = fixture.get_trading_days_with_receipt(**kwargs)
            return 0, receipt["rows"]

        def request_history_kline(self, **kwargs: Any):
            result = fixture.request_history_kline(**kwargs)
            return 0, result["data"], None

    gw = futu_gateway.build_futu_gateway(host="127.0.0.1", port=19999)
    gw.backend._quote_client = _QuoteSDK()

    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)

    if sdk_mode == "error_2027":
        with pytest.raises(futu_gateway.FutuGatewayError):
            snapshot_fetching.get_stock_valuation_quote(
                gw,
                symbol=symbol,
                underlier=normalize_underlier(symbol, base_dir=tmp_path),
                observation=obs,
                base_dir=tmp_path,
                calendar_cache={},
                history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
                now_ms=lambda: now_ms,
            )
        with pytest.raises(futu_gateway.FutuGatewayError):
            symbol_fetching._closed_market_reference(req, obs, gw, now)
    else:
        quote = snapshot_fetching.get_stock_valuation_quote(
            gw,
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
        ref = symbol_fetching._closed_market_reference(req, obs, gw, now)
        assert quote["market_evidence"]["stocks"][0]["effective_at_ms"] == int(
            datetime.fromisoformat(expected_effective).timestamp() * 1000
        )
        assert quote["market_evidence"]["stocks"][0]["valid_until_ms"] == int(
            datetime.fromisoformat(expected_valid_until).timestamp() * 1000
        )
        assert ref["valid_until_utc"] == expected_valid_until
        cal1 = quote["market_evidence"]["closed_market_carry"]["calendars"][market]
        cal2 = ref["calendar"]
        if sdk_mode == "native_2027":
            assert "scheduled_next_year" not in cal1
            assert "scheduled_next_year" not in cal2
            assert len(cal1["future_receipt"]["receipt"]["rows"]) > 0
            assert len(cal2["future_receipt"]["receipt"]["rows"]) > 0
            assert all(row["time"] <= "2026-12-31" for row in cal1["receipt"]["rows"])
            assert all(day <= "2026-12-31" for day in cal2["sessions"])
        else:
            assert cal1["scheduled_next_year"]["future_opend_status"] == "empty"
            assert cal2["scheduled_next_year"]["future_opend_status"] == "empty"
    assert forbidden == {"trade": 0, "quote": 0}
    assert len(sdk_calls) == 4  # 2 per entrypoint (2026 + 2027)


# 5. Native 2027 conflicts rejected (both markets, both entrypoints)


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
@pytest.mark.parametrize(
    "bad_future_rows",
    [
        [{"time": "2027-01-01", "trade_date_type": "WHOLE"}],  # New Year holiday marked trading
        [{"time": "2027-01-04", "trade_date_type": "MORNING"}],  # Scheduled WHOLE marked MORNING
        [{"time": "2027-01-04", "trade_date_type": "NON_TRADING"}],  # Trading day marked NON_TRADING
        [{"time": "2027-01-04", "trade_date_type": "N/A"}],  # Unknown day type
        [{"time": "2027-01-04", "trade_date_type": "WHOLE"}, {"time": "2027-01-04", "trade_date_type": "MORNING"}],
        [{"time": "2027-01-04", "trade_date_type": "WHOLE"}, {"time": "2027-01-04", "trade_date_type": "WHOLE"}],
        [{"time": "2027-01-05", "trade_date_type": "WHOLE"}],  # Skips scheduled first open 2027-01-04
    ],
)
def test_native_2027_conflicts_rejected_both_entrypoints(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
    bad_future_rows: list[dict[str, str]],
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    gw1 = _CrossYearCalendarGateway(market, future_rows=bad_future_rows)
    with pytest.raises(ValueError):
        snapshot_fetching.get_stock_valuation_quote(
            gw1,
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    gw2 = _CrossYearCalendarGateway(market, future_rows=bad_future_rows)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError):
        symbol_fetching._closed_market_reference(req, obs, gw2, now)


# 6. Error, Timeout/Cancellation, Incomplete receipts never fall back to scheduled plan


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
@pytest.mark.parametrize(
    "bad_receipt",
    [
        {"retcode": -1, "coverage_complete": True, "pagination_complete": True, "page_count": 1, "rows": []},
        {"retcode": True, "coverage_complete": True, "pagination_complete": True, "page_count": 1, "rows": []},
        {"retcode": 0, "coverage_complete": False, "pagination_complete": True, "page_count": 1, "rows": []},
        {"retcode": 0, "coverage_complete": True, "pagination_complete": False, "page_count": 1, "rows": []},
        {"retcode": 0, "coverage_complete": True, "pagination_complete": True, "page_count": 2, "rows": []},
        {"retcode": 0, "coverage_complete": True, "pagination_complete": True, "page_count": 0, "rows": []},
        {"retcode": 0, "coverage_complete": True, "pagination_complete": True, "page_count": True, "rows": []},
        {"retcode": 0, "coverage_complete": True, "pagination_complete": True, "page_count": 1, "rows": None},
    ],
)
def test_incomplete_future_receipt_rejected_without_scheduled_fallback(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
    bad_receipt: dict[str, Any],
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    gw1 = _CrossYearCalendarGateway(market, future_override=bad_receipt)
    with pytest.raises(ValueError, match="future_calendar_receipt_incomplete"):
        snapshot_fetching.get_stock_valuation_quote(
            gw1,
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    gw2 = _CrossYearCalendarGateway(market, future_override=bad_receipt)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="future_calendar_receipt_incomplete"):
        symbol_fetching._closed_market_reference(req, obs, gw2, now)


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_current_year_failure_stops_before_future_query_and_timeout_propagates(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)

    # Current year incomplete -> never calls 2027.
    gw_inc = _CrossYearCalendarGateway(
        market,
        current_override={"retcode": 0, "coverage_complete": False, "pagination_complete": True, "page_count": 1, "rows": []},
    )
    with pytest.raises(ValueError):
        snapshot_fetching.get_stock_valuation_quote(
            gw_inc, symbol=symbol, underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs, base_dir=tmp_path, calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline, now_ms=lambda: now_ms,
        )
    assert len(gw_inc.calendar_calls) == 1

    # Future timeout propagates on both entrypoints.
    gw_to1 = _CrossYearCalendarGateway(market, future_exc=TimeoutError("future timeout"))
    with pytest.raises(TimeoutError, match="future timeout"):
        snapshot_fetching.get_stock_valuation_quote(
            gw_to1, symbol=symbol, underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs, base_dir=tmp_path, calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline, now_ms=lambda: now_ms,
        )
    gw_to2 = _CrossYearCalendarGateway(market, future_exc=TimeoutError("future timeout"))
    with pytest.raises(TimeoutError, match="future timeout"):
        symbol_fetching._closed_market_reference(req, obs, gw_to2, now)

    # Cancellation between Call 1 and Call 2 propagates without falling back.
    cancel_flag = {"stopped": False}
    base_gw = _CrossYearCalendarGateway(market)
    orig = base_gw.get_trading_days_with_receipt

    def cancelling_call(**kwargs: Any):
        res = orig(**kwargs)
        cancel_flag["stopped"] = True
        return res

    base_gw.get_trading_days_with_receipt = cancelling_call  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="cancelled"):
        snapshot_fetching.get_stock_valuation_quote(
            base_gw, symbol=symbol, underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs, base_dir=tmp_path, calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline, now_ms=lambda: now_ms,
            cancelled=lambda: cancel_flag["stopped"],
        )
    assert len(base_gw.calendar_calls) == 1


# 7. Native following wins, missing completed rejected, intraday & HK lunch, 2028 rejected


@pytest.mark.parametrize(
    ("market", "symbol", "code", "dec30_now", "dec30_obs", "expected_dec31_open"),
    [
        ("HK", "0700.HK", "HK.00700", "2026-12-30T10:00:00+00:00", "2026-12-30 16:00:00", "2026-12-31T01:30:00+00:00"),
        ("US", "NVDA", "US.NVDA", "2026-12-30T22:00:00+00:00", "2026-12-30 16:00:00", "2026-12-31T14:30:00+00:00"),
    ],
)
def test_native_following_takes_precedence_over_scheduled_next_year(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    dec30_now: str,
    dec30_obs: str,
    expected_dec31_open: str,
) -> None:
    now = datetime.fromisoformat(dec30_now)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, dec30_obs)
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    assert quote["market_evidence"]["stocks"][0]["valid_until_ms"] == int(
        datetime.fromisoformat(expected_dec31_open).timestamp() * 1000
    )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    ref = symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market), now)
    assert ref["reference_date"] == "2026-12-30"
    assert ref["valid_until_utc"] == expected_dec31_open


def test_dec18_cross_year_window_ending_on_jan1_holiday_uses_native_dec21(tmp_path: Path) -> None:
    # 2026-12-18 + 14d == 2027-01-01 (holiday, 0 scheduled sessions in [2027-01-01, 2027-01-01]).
    now = datetime.fromisoformat("2026-12-18T10:00:00+00:00")
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs("HK", "HK.00700", now, "2026-12-18 16:00:00")
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway("HK"),
        symbol="0700.HK",
        underlier=normalize_underlier("0700.HK", base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    assert quote["market_evidence"]["stocks"][0]["valid_until_ms"] == int(
        datetime.fromisoformat("2026-12-21T01:30:00+00:00").timestamp() * 1000
    )


def test_missing_completed_session_never_uses_scheduled_plan(tmp_path: Path) -> None:
    # Pre-open 2026-12-31 08:00 HKT when native 2026 only lists 2026-12-31 (no prior completed day).
    now = datetime.fromisoformat("2026-12-31T00:00:00+00:00")
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs("HK", "HK.00700", now, "2026-12-30 16:00:00")
    gw = _CrossYearCalendarGateway("HK", omit_current_completed=True)
    with pytest.raises(ValueError, match="completed_close_session_unavailable"):
        snapshot_fetching.get_stock_valuation_quote(
            gw,
            symbol="0700.HK",
            underlier=normalize_underlier("0700.HK", base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    req = symbol_fetching.FetchSymbolRequest(symbol="0700.HK", base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="reference_session_unavailable"):
        symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway("HK", omit_current_completed=True), now)


def test_intraday_regular_session_and_hk_lunch_boundaries_across_year_end(tmp_path: Path) -> None:
    # HK 2026-12-31 11:00 HKT (morning regular session) -> rejected on both entrypoints.
    hk_morning = datetime.fromisoformat("2026-12-31T03:00:00+00:00")
    obs_hk = _make_obs("HK", "HK.00700", hk_morning, "2026-12-31 10:55:00")
    with pytest.raises(ValueError, match="completed_close_regular_session_not_ended"):
        snapshot_fetching.get_stock_valuation_quote(
            _CrossYearCalendarGateway("HK"),
            symbol="0700.HK",
            underlier=normalize_underlier("0700.HK", base_dir=tmp_path),
            observation=obs_hk,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: int(hk_morning.timestamp() * 1000),
        )
    req_hk = symbol_fetching.FetchSymbolRequest(symbol="0700.HK", base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="regular_session_active"):
        symbol_fetching._closed_market_reference(req_hk, obs_hk, _CrossYearCalendarGateway("HK"), hk_morning)

    # US 2026-12-31 12:00 EST (regular session) -> rejected on both entrypoints.
    us_midday = datetime.fromisoformat("2026-12-31T17:00:00+00:00")
    obs_us = _make_obs("US", "US.NVDA", us_midday, "2026-12-31 11:55:00")
    with pytest.raises(ValueError, match="completed_close_regular_session_not_ended"):
        snapshot_fetching.get_stock_valuation_quote(
            _CrossYearCalendarGateway("US"),
            symbol="NVDA",
            underlier=normalize_underlier("NVDA", base_dir=tmp_path),
            observation=obs_us,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: int(us_midday.timestamp() * 1000),
        )
    req_us = symbol_fetching.FetchSymbolRequest(symbol="NVDA", base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="regular_session_active"):
        symbol_fetching._closed_market_reference(req_us, obs_us, _CrossYearCalendarGateway("US"), us_midday)

    # HK 2026-12-30 12:30 HKT (WHOLE day lunch break, cross-year calendar):
    # - BOTH completed_stock_close_reference AND cross-year resolve_closed_market_reference must fail closed!
    hk_lunch = datetime.fromisoformat("2026-12-30T04:30:00+00:00")
    obs_lunch = _make_obs("HK", "HK.00700", hk_lunch, "2026-12-30 12:00:00", market_state="REST")
    with pytest.raises(ValueError, match="completed_close_regular_session_not_ended"):
        snapshot_fetching.get_stock_valuation_quote(
            _CrossYearCalendarGateway("HK"),
            symbol="0700.HK",
            underlier=normalize_underlier("0700.HK", base_dir=tmp_path),
            observation=obs_lunch,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: int(hk_lunch.timestamp() * 1000),
        )
    with pytest.raises(ValueError, match="cross_year_intraday_break_unavailable"):
        symbol_fetching._closed_market_reference(req_hk, obs_lunch, _CrossYearCalendarGateway("HK"), hk_lunch)

    # Same-year HK lunch contract (e.g. 2026-07-06 12:30 HKT) remains preserved for candidate reference.
    same_year_lunch = datetime.fromisoformat("2026-07-06T04:30:00+00:00")
    obs_same_year_lunch = _make_obs("HK", "HK.00700", same_year_lunch, "2026-07-06 12:00:00", market_state="REST")
    same_year_cal = {
        "request_start": "2026-07-01",
        "request_end": "2026-07-10",
        "sessions": {"2026-07-06": "WHOLE", "2026-07-07": "WHOLE"},
        "coverage_complete": True,
        "pagination_complete": True,
    }
    same_year_ref = resolve_closed_market_reference(
        observation=obs_same_year_lunch.to_dict(),
        calendar=same_year_cal,
        now_utc=same_year_lunch,
    )
    assert same_year_ref["reference_date"] == "2026-07-06"
    assert same_year_ref["valid_until_utc"] == "2026-07-06T05:00:00+00:00"

    # HK 2026-12-30 13:02 HKT afternoon intraday lunch-adjusted trading age still works with cross-year calendar.
    hk_aft = datetime.fromisoformat("2026-12-30T05:02:00+00:00")
    cal = snapshot_fetching._ensure_market_calendar(
        market="HK",
        calendars={},
        gateway=_CrossYearCalendarGateway("HK"),
        state_base_dir=tmp_path,
        limits=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: int(hk_aft.timestamp() * 1000),
    )
    age = intraday_trading_age_from_calendar(
        market="HK",
        observed_at_utc=datetime.fromisoformat("2026-12-30T03:58:00+00:00"),
        now_utc=hk_aft,
        calendar=cal,
        at_ms=int(hk_aft.timestamp() * 1000),
    )
    assert age == 240.0


@pytest.mark.parametrize(
    ("market", "symbol", "code", "now_iso", "obs_update"),
    [
        ("HK", "0700.HK", "HK.00700", "2027-12-31T05:00:00+00:00", "2027-12-31 12:00:00"),
        ("US", "NVDA", "US.NVDA", "2027-12-31T22:00:00+00:00", "2027-12-31 16:00:00"),
    ],
)
def test_2028_empty_fails_closed_while_native_2028_works(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)

    # Empty 2028 -> fails closed on both entrypoints (no 2028 reviewed schedule).
    with pytest.raises(ValueError, match="completed_close_next_open_unavailable"):
        snapshot_fetching.get_stock_valuation_quote(
            _CrossYearCalendarGateway(market, current_year=2027, future_rows=[]),
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    with pytest.raises(ValueError, match="next_open_unavailable"):
        symbol_fetching._closed_market_reference(
            req, obs, _CrossYearCalendarGateway(market, current_year=2027, future_rows=[]), now,
        )

    # Valid native 2028 rows -> accepted directly on both entrypoints without scheduled_next_year.
    native_2028 = [{"time": "2028-01-03", "trade_date_type": "WHOLE"}]
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market, current_year=2027, future_rows=native_2028),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    assert "scheduled_next_year" not in quote["market_evidence"]["closed_market_carry"]["calendars"][market]
    ref = symbol_fetching._closed_market_reference(
        req, obs, _CrossYearCalendarGateway(market, current_year=2027, future_rows=native_2028), now,
    )
    assert "scheduled_next_year" not in ref["calendar"]
    assert ref["valid_until_utc"] == ("2028-01-03T01:30:00+00:00" if market == "HK" else "2028-01-03T14:30:00+00:00")


# 8. v2 tamper revalidation (market, year, hash, range, sessions, future_receipt) & v1 unchanged


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
@pytest.mark.parametrize(
    "tamper",
    [
        "market_swap",
        "year_2028",
        "year_bool",
        "dataset_hash",
        "dataset_version",
        "source",
        "coverage_end",
        "request_start",
        "request_end",
        "first_open_utc",
        "first_open_date",
        "future_opend_status",
        "sessions_mutated_only",
        "sessions_hash_mutated_only",
        "sessions_and_hash_shift_first_open",
        "sessions_and_hash_change_first_open_type",
        "sessions_and_hash_add_holiday",
        "sessions_and_hash_add_weekend",
        "missing_future_receipt",
        "non_empty_future_receipt_with_scheduled",
        "incomplete_future_receipt_with_scheduled",
        "extra_key",
    ],
)
def test_tampering_scheduled_next_year_rejected_in_domain_v2_and_opening_policy(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
    tamper: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)

    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    ref = symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market), now)

    def apply_tamper(cal: dict[str, Any]) -> None:
        sched = cal["scheduled_next_year"]
        if tamper == "market_swap":
            sched["market"] = "US" if market == "HK" else "HK"
        elif tamper == "year_2028":
            sched["year"] = 2028
        elif tamper == "year_bool":
            sched["year"] = True
        elif tamper == "dataset_hash":
            sched["dataset_hash"] = "0" * 64
        elif tamper == "dataset_version":
            sched["dataset_version"] = "TAMPERED_v1"
        elif tamper == "source":
            sched["source"] = "tampered_source"
        elif tamper == "coverage_end":
            sched["coverage_end"] = "2027-06-30"
        elif tamper == "request_start":
            sched["request_start"] = "2027-01-02"
        elif tamper == "request_end":
            sched["request_end"] = "2027-01-15"
        elif tamper == "first_open_utc":
            sched["first_open_utc"] = "2027-01-05T01:30:00+00:00"
        elif tamper == "first_open_date":
            sched["first_open_date"] = "2027-01-05"
        elif tamper == "future_opend_status":
            sched["future_opend_status"] = "error"
        elif tamper == "sessions_mutated_only":
            sched["sessions"]["2027-01-05"] = "MORNING"
        elif tamper == "sessions_hash_mutated_only":
            sched["sessions_sha256"] = "f" * 64
        elif tamper == "sessions_and_hash_shift_first_open":
            sched["sessions"].pop("2027-01-04")
            sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
        elif tamper == "sessions_and_hash_change_first_open_type":
            sched["sessions"]["2027-01-04"] = "MORNING"
            sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
        elif tamper == "sessions_and_hash_add_holiday":
            sched["sessions"]["2027-01-01"] = "WHOLE"
            sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
        elif tamper == "sessions_and_hash_add_weekend":
            sched["sessions"]["2027-01-02"] = "WHOLE"
            sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
        elif tamper == "missing_future_receipt":
            cal.pop("future_receipt")
        elif tamper == "non_empty_future_receipt_with_scheduled":
            cal["future_receipt"]["receipt"]["rows"] = [{"time": "2027-01-04", "trade_date_type": "WHOLE"}]
        elif tamper == "incomplete_future_receipt_with_scheduled":
            cal["future_receipt"]["receipt"]["coverage_complete"] = False
        elif tamper == "extra_key":
            sched["extra"] = "injected"

    # 1) v2 completed close revalidation
    tampered_quote = deepcopy(quote)
    cal_v2 = tampered_quote["market_evidence"]["closed_market_carry"]["calendars"][market]
    apply_tamper(cal_v2)
    with pytest.raises(ValueError):
        eligible_stock_marks(market=tampered_quote["market_evidence"], at_ms=now_ms)
    assert stock_valuation_quote_unavailable_reason(tampered_quote, now_ms) is not None

    # 2) opening_quote_policy revalidation
    tampered_cal = deepcopy(ref["calendar"])
    apply_tamper(tampered_cal)
    with pytest.raises(ValueError):
        resolve_closed_market_reference(observation=obs.to_dict(), calendar=tampered_cal, now_utc=now)


def test_v1_closed_market_carry_contract_remains_strictly_unchanged() -> None:
    observed = int(datetime.fromisoformat("2026-12-31T03:56:00+00:00").timestamp() * 1000)
    at_ms = int(datetime.fromisoformat("2027-01-01T03:56:00+00:00").timestamp() * 1000)
    basis = {
        "source": "synthetic-v1",
        "time_basis": "received_snapshot",
        "effective_at_ms": None,
        "available_at_ms": observed,
        "valid_until_ms": observed + 300_000,
    }
    scheduled = cal_mod.build_scheduled_next_year_calendar(
        market="HK",
        year=2027,
        request_start=date(2027, 1, 1),
        request_end=date(2027, 1, 14),
    )
    raw_v1 = {
        "stocks": [{"symbol": "0700.HK", "currency": "HKD", "price": "400", **basis}],
        "options": [],
        "fx": [],
        "closed_market_carry": {
            "schema_version": "om.closed-market-carry.v1",
            "observation_at_ms": observed,
            "calendars": {
                "HK": {
                    "start": "2026-12-17",
                    "end": "2026-12-31",
                    "source_observed_at_utc": "2026-12-31T04:00:00+00:00",
                    "receipt": {
                        "retcode": 0,
                        "coverage_complete": True,
                        "pagination_complete": True,
                        "page_count": 1,
                        "rows": [{"time": "2026-12-31", "trade_date_type": "MORNING"}],
                    },
                    "future_receipt": {
                        "start": "2027-01-01",
                        "end": "2027-01-14",
                        "receipt": {
                            "retcode": 0,
                            "coverage_complete": True,
                            "pagination_complete": True,
                            "page_count": 1,
                            "rows": [],
                        },
                    },
                    "scheduled_next_year": scheduled,
                }
            },
        },
    }
    with pytest.raises(ValueError, match="invalid closed market calendar"):
        eligible_stock_marks(market=raw_v1, at_ms=at_ms)


def test_cross_year_closed_reference_revalidates_through_candidate_engine_and_timeout_propagates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from domain.domain.engine.candidate_engine import (
        CandidateCalculationError,
        calculate_opening_candidate_metrics,
    )

    now = datetime.fromisoformat("2026-12-31T22:00:00+00:00")
    obs = _make_obs("US", "US.NVDA", now, "2026-12-31 16:00:00")

    class _FrozenDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    from src.application import opening_quote_evidence as oqe

    monkeypatch.setattr(symbol_fetching, "datetime", _FrozenDT)
    monkeypatch.setattr(snapshot_fetching, "datetime", _FrozenDT)
    monkeypatch.setattr(oqe, "datetime", _FrozenDT)

    class _FullCrossYearGateway(_CrossYearCalendarGateway):
        def get_option_chain(self, **kwargs: Any):
            return pd.DataFrame(
                [
                    {
                        "code": "US.NVDA270129P120000",
                        "strike_time": "2027-01-29",
                        "strike_price": 120.0,
                        "stock_owner": "US.NVDA",
                        "stock_type": "DRVT",
                        "option_type": "PUT",
                        "option_standard_type": "STANDARD",
                        "suspension": False,
                        "lot_size": 100,
                    }
                ]
            )

        def get_snapshot(self, codes: list[str], *, deadline=None, cancelled=None):
            return pd.DataFrame(
                [
                    {
                        "code": "US.NVDA270129P120000",
                        "stock_owner": "US.NVDA",
                        "strike_time": "2027-01-29",
                        "bid_price": 2.4,
                        "ask_price": 2.6,
                        "last_price": 2.5,
                        "bid_vol": 10,
                        "ask_vol": 10,
                        "price_spread": 0.01,
                        "sec_status": "NORMAL",
                        "suspension": False,
                        "option_valid": True,
                        "option_contract_size": 100,
                        "option_contract_multiplier": 100,
                        "option_delta": -0.22,
                        "option_implied_volatility": 45.0,
                        "volume": 100,
                        "option_open_interest": 500,
                        "update_time": "2026-12-31 16:00:00",
                    }
                ]
            )

    bundle = symbol_fetching.fetch_symbol_request(
        symbol_fetching.FetchSymbolRequest(
            symbol="NVDA",
            explicit_expirations=["2027-01-29"],
            trading_date="2026-12-31",
            underlier_observation=obs.to_dict(),
            base_dir=tmp_path,
            gateway=_FullCrossYearGateway("US"),
            no_retry=True,
            allow_closed_market_reference=True,
        )
    )
    assert bundle["meta"]["closed_market_reference"]["reference_date"] == "2026-12-31"
    assert bundle["meta"]["closed_market_reference"]["valid_until_utc"] == "2027-01-04T14:30:00+00:00"
    assert len(bundle["rows"]) == 1
    raw_row = {
        **bundle["rows"][0],
        "term_matched_rv_status": "ok",
        "term_matched_rv": 0.25,
    }
    metrics = calculate_opening_candidate_metrics(
        raw_row,
        mode="put",
        cny_per_currency_unit=7.2,
        now_utc=now,
        allow_closed_market_reference=True,
    )
    assert metrics["period_net_return"] > 0

    # At exact 2027-01-04 09:30 EST expiry, candidate_engine must reject the closed-market reference.
    expiry_now = datetime.fromisoformat("2027-01-04T14:30:00+00:00")
    with pytest.raises(CandidateCalculationError):
        calculate_opening_candidate_metrics(
            {**raw_row, "snapshot_received_at_utc": expiry_now.isoformat()},
            mode="put",
            cny_per_currency_unit=7.2,
            now_utc=expiry_now,
            allow_closed_market_reference=True,
        )

    # In fetch_symbol_request, a TimeoutError on the 2027 calendar call must fail closed (never fall back),
    # and cancellation must propagate as TimeoutError.
    timeout_bundle = symbol_fetching.fetch_symbol_request(
        symbol_fetching.FetchSymbolRequest(
            symbol="NVDA",
            explicit_expirations=["2027-01-29"],
            trading_date="2026-12-31",
            underlier_observation=obs.to_dict(),
            base_dir=tmp_path,
            gateway=_CrossYearCalendarGateway("US", future_exc=TimeoutError("future timeout")),
            no_retry=True,
            allow_closed_market_reference=True,
        )
    )
    assert timeout_bundle["meta"]["status"] == "error"
    assert "closed_market_reference" not in timeout_bundle["meta"]
    assert "TimeoutError: future timeout" in str(timeout_bundle["meta"]["error"])

    cancel_flag = {"stopped": False}
    cancel_gw = _CrossYearCalendarGateway("US")
    orig_cal = cancel_gw.get_trading_days_with_receipt

    def _cancel_after_first(**kwargs: Any):
        res = orig_cal(**kwargs)
        cancel_flag["stopped"] = True
        return res

    cancel_gw.get_trading_days_with_receipt = _cancel_after_first  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="cancelled"):
        symbol_fetching.fetch_symbol_request(
            symbol_fetching.FetchSymbolRequest(
                symbol="NVDA",
                explicit_expirations=["2027-01-29"],
                trading_date="2026-12-31",
                underlier_observation=obs.to_dict(),
                base_dir=tmp_path,
                gateway=cancel_gw,
                no_retry=True,
                allow_closed_market_reference=True,
                cancelled=lambda: cancel_flag["stopped"],
            )
        )


# 9. R1 counterexamples: missing intermediate day, recomputed self-reported digest, empty DataFrame


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r1_native_2027_missing_intermediate_day_rejected_app_and_domain(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    # Valid 2027-01-04..2027-01-14 EXCEPT 2027-01-05 is missing!
    missing_jan5 = [row for row in _native_2027_rows(market, "2027-01-01", "2027-01-14") if row["time"] != "2027-01-05"]
    gw1 = _CrossYearCalendarGateway(market, future_rows=missing_jan5)
    with pytest.raises(ValueError, match="future_calendar_source_conflict"):
        snapshot_fetching.get_stock_valuation_quote(
            gw1,
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="future_calendar_source_conflict"):
        symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market, future_rows=missing_jan5), now)

    # Direct domain call with missing 2027-01-05 on 2027-01-04 post-close must ALSO fail closed (never extend to Jan 6!).
    jan4_post_close = datetime.fromisoformat("2027-01-04T09:00:00+00:00" if market == "HK" else "2027-01-04T22:00:00+00:00")
    jan4_ms = int(jan4_post_close.timestamp() * 1000)
    jan4_obs = _make_obs(market, code, jan4_post_close, "2027-01-04 16:00:00")
    reviewed = cal_mod.load_reviewed_scheduled_calendar(market, 2027)
    assert reviewed is not None
    direct_v2_cal = {
        "start": "2026-12-21",
        "end": "2026-12-31",
        "source_observed_at_utc": jan4_post_close.isoformat(),
        "receipt": {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "rows": [
                {"time": "2026-12-30", "trade_date_type": "WHOLE"},
                {"time": "2026-12-31", "trade_date_type": "MORNING" if market == "HK" else "WHOLE"},
            ],
        },
        "future_receipt": {
            "start": "2027-01-01",
            "end": "2027-01-14",
            "receipt": {
                "retcode": 0,
                "coverage_complete": True,
                "pagination_complete": True,
                "page_count": 1,
                "rows": missing_jan5,
            },
        },
    }
    with pytest.raises(ValueError):
        completed_stock_close_reference(symbol=symbol, calendar=direct_v2_cal, at_ms=jan4_ms)
    direct_ref_cal = {
        "request_start": "2026-12-30",
        "request_end": "2026-12-31",
        "sessions": {"2026-12-31": "MORNING" if market == "HK" else "WHOLE"},
        "coverage_complete": True,
        "pagination_complete": True,
        "future_receipt": direct_v2_cal["future_receipt"],
    }
    with pytest.raises(ValueError):
        resolve_closed_market_reference(observation=jan4_obs.to_dict(), calendar=direct_ref_cal, now_utc=jan4_post_close)


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r1_recomputed_sessions_digest_on_intermediate_day_rejected_in_domain(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    ref = symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market), now)

    for mutation in ("drop_jan5", "flip_jan5_half_day"):
        tampered_quote = deepcopy(quote)
        sched_v2 = tampered_quote["market_evidence"]["closed_market_carry"]["calendars"][market]["scheduled_next_year"]
        tampered_ref_cal = deepcopy(ref["calendar"])
        sched_ref = tampered_ref_cal["scheduled_next_year"]
        for sched in (sched_v2, sched_ref):
            if mutation == "drop_jan5":
                sched["sessions"].pop("2027-01-05")
            else:
                sched["sessions"]["2027-01-05"] = "MORNING"
            sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
        with pytest.raises(ValueError):
            eligible_stock_marks(market=tampered_quote["market_evidence"], at_ms=now_ms)
        with pytest.raises(ValueError):
            resolve_closed_market_reference(observation=obs.to_dict(), calendar=tampered_ref_cal, now_utc=now)


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r1_empty_dataframe_future_rows_rejected_never_coerced_to_empty_list(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    df_receipt = {
        "retcode": 0,
        "coverage_complete": True,
        "pagination_complete": True,
        "page_count": 1,
        "rows": pd.DataFrame(),
    }
    gw1 = _CrossYearCalendarGateway(market, future_override=df_receipt)
    with pytest.raises(ValueError, match="future_calendar_receipt_incomplete"):
        snapshot_fetching.get_stock_valuation_quote(
            gw1,
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: now_ms,
        )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    with pytest.raises(ValueError, match="future_calendar_receipt_incomplete"):
        symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market, future_override=df_receipt), now)


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r1_native_2027_tail_gap_weekend_and_half_day_mismatch_rejected(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    full_rows = _native_2027_rows(market, "2027-01-01", "2027-01-14")
    # 1) Missing last day 2027-01-14
    missing_tail = [row for row in full_rows if row["time"] != "2027-01-14"]
    # 2) Extra weekend day 2027-01-09 (Saturday)
    extra_weekend = [*full_rows, {"time": "2027-01-09", "trade_date_type": "WHOLE"}]
    # 3) Regular day 2027-01-06 marked MORNING (half-day mismatch)
    wrong_half = [
        {"time": row["time"], "trade_date_type": "MORNING" if row["time"] == "2027-01-06" else row["trade_date_type"]}
        for row in full_rows
    ]
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    for bad_rows in (missing_tail, extra_weekend, wrong_half):
        with pytest.raises(ValueError, match="future_calendar_source_conflict"):
            snapshot_fetching.get_stock_valuation_quote(
                _CrossYearCalendarGateway(market, future_rows=bad_rows),
                symbol=symbol,
                underlier=normalize_underlier(symbol, base_dir=tmp_path),
                observation=obs,
                base_dir=tmp_path,
                calendar_cache={},
                history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
                now_ms=lambda: now_ms,
            )
        with pytest.raises(ValueError, match="future_calendar_source_conflict"):
            symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market, future_rows=bad_rows), now)

    # 4) Reviewed half-day marked WHOLE (HK 2027-02-05, US 2027-11-26) rejected directly in app & domain.
    half_day = date(2027, 2, 5) if market == "HK" else date(2027, 11, 26)
    full_through_half = _native_2027_rows(market, "2027-01-01", half_day.isoformat())
    half_marked_whole = [
        {"time": row["time"], "trade_date_type": "WHOLE" if row["time"] == half_day.isoformat() else row["trade_date_type"]}
        for row in full_through_half
    ]
    assert not cal_mod.native_future_rows_agree_with_reviewed_schedule(
        market=market,
        year=2027,
        rows=half_marked_whole,
        request_start=date(2027, 1, 1),
        request_end=half_day,
    )
    from domain.domain.scheduled_calendar_policy import validate_native_future_receipt

    reviewed = cal_mod.load_reviewed_scheduled_calendar(market, 2027)
    assert reviewed is not None
    with pytest.raises(ValueError, match="future_calendar_source_conflict"):
        validate_native_future_receipt(
            future_receipt={
                "start": "2027-01-01",
                "end": half_day.isoformat(),
                "receipt": {
                    "retcode": 0,
                    "coverage_complete": True,
                    "pagination_complete": True,
                    "page_count": 1,
                    "rows": half_marked_whole,
                },
            },
            market=market,
            current_end=date(2026, 12, 31),
            reviewed_dataset=reviewed.raw_payload,
        )


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r1_tampering_dataset_payload_or_reviewed_dataset_rejected(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)

    # Tampering dataset_payload inside scheduled_next_year (even with recomputed sessions + sessions_sha256) fails.
    quote_empty = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    ref_empty = symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market), now)
    for cal_obj in (
        quote_empty["market_evidence"]["closed_market_carry"]["calendars"][market],
        ref_empty["calendar"],
    ):
        sched = cal_obj["scheduled_next_year"]
        sched["dataset_payload"]["closed_dates"].append("2027-01-05")
        sched["sessions"].pop("2027-01-05")
        sched["sessions_sha256"] = canonical_sha256(sched["sessions"])
    with pytest.raises(ValueError, match="scheduled_next_year_dataset_hash_mismatch"):
        eligible_stock_marks(market=quote_empty["market_evidence"], at_ms=now_ms)
    with pytest.raises(ValueError, match="scheduled_next_year_dataset_hash_mismatch"):
        resolve_closed_market_reference(observation=obs.to_dict(), calendar=ref_empty["calendar"], now_utc=now)

    # Removing or tampering reviewed_next_year_dataset on native 2027 calendar fails in domain.
    full_native = _native_2027_rows(market, "2027-01-01", "2027-01-14")
    quote_native = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market, future_rows=full_native),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    ref_native = symbol_fetching._closed_market_reference(
        req, obs, _CrossYearCalendarGateway(market, future_rows=full_native), now,
    )
    for mode in ("remove", "tamper"):
        q_copy = deepcopy(quote_native)
        c_v2 = q_copy["market_evidence"]["closed_market_carry"]["calendars"][market]
        r_copy = deepcopy(ref_native["calendar"])
        for c in (c_v2, r_copy):
            if mode == "remove":
                c.pop("reviewed_next_year_dataset")
            else:
                c["reviewed_next_year_dataset"]["closed_dates"].append("2027-01-05")
        with pytest.raises(ValueError):
            eligible_stock_marks(market=q_copy["market_evidence"], at_ms=now_ms)
        with pytest.raises(ValueError):
            resolve_closed_market_reference(observation=obs.to_dict(), calendar=r_copy, now_utc=now)


@pytest.mark.parametrize(
    ("market", "symbol", "code", "jan4_close_now", "jan4_obs_update", "jan4_eff", "jan5_open", "jan5_intraday"),
    [
        (
            "HK",
            "0700.HK",
            "HK.00700",
            "2027-01-04T09:00:00+00:00",  # 2027-01-04 17:00 HKT
            "2027-01-04 16:00:00",
            "2027-01-04T08:00:00+00:00",  # 2027-01-04 16:00 HKT
            "2027-01-05T01:30:00+00:00",  # 2027-01-05 09:30 HKT
            "2027-01-05T02:30:00+00:00",  # 2027-01-05 10:30 HKT (intraday)
        ),
        (
            "US",
            "NVDA",
            "US.NVDA",
            "2027-01-04T22:00:00+00:00",  # 2027-01-04 17:00 EST
            "2027-01-04 16:00:00",
            "2027-01-04T21:00:00+00:00",  # 2027-01-04 16:00 EST
            "2027-01-05T14:30:00+00:00",  # 2027-01-05 09:30 EST
            "2027-01-05T15:30:00+00:00",  # 2027-01-05 10:30 EST (intraday)
        ),
    ],
)
def test_r1_complete_native_2027_jan4_close_to_jan5_intraday_replay_v2_and_candidate(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    jan4_close_now: str,
    jan4_obs_update: str,
    jan4_eff: str,
    jan5_open: str,
    jan5_intraday: str,
) -> None:
    # Full native 2027 rows through 2027-01-18 (note: US 2027-01-18 is MLK holiday, automatically excluded).
    full_native = _native_2027_rows(market, "2027-01-01", "2027-01-18")
    jan4_dt = datetime.fromisoformat(jan4_close_now)
    jan4_ms = int(jan4_dt.timestamp() * 1000)
    jan5_open_dt = datetime.fromisoformat(jan5_open)
    jan5_open_ms = int(jan5_open_dt.timestamp() * 1000)
    jan5_intraday_dt = datetime.fromisoformat(jan5_intraday)
    jan5_intraday_ms = int(jan5_intraday_dt.timestamp() * 1000)
    obs_jan4 = _make_obs(market, code, jan4_dt, jan4_obs_update)

    # 1) Valuation v2 on 2027-01-04 post-close (cross-year window 2026-12-21..2027-01-18) with complete native 2027.
    gw_v2 = _CrossYearCalendarGateway(market, future_rows=full_native)
    quote = snapshot_fetching.get_stock_valuation_quote(
        gw_v2,
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs_jan4,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: jan4_ms,
    )
    assert len(gw_v2.calendar_calls) == 2
    assert gw_v2.calendar_calls[0]["start"] == "2026-12-21"
    assert gw_v2.calendar_calls[0]["end"] == "2026-12-31"
    assert gw_v2.calendar_calls[1]["start"] == "2027-01-01"
    assert gw_v2.calendar_calls[1]["end"] == "2027-01-18"
    cal_v2 = quote["market_evidence"]["closed_market_carry"]["calendars"][market]
    assert "scheduled_next_year" not in cal_v2
    assert "reviewed_next_year_dataset" in cal_v2
    mark = quote["market_evidence"]["stocks"][0]
    assert mark["effective_at_ms"] == int(datetime.fromisoformat(jan4_eff).timestamp() * 1000)
    assert mark["valid_until_ms"] == jan5_open_ms
    # Replay across Jan 4 close -> Jan 5 pre-open -> Jan 5 exact open -> Jan 5 intraday!
    assert stock_valuation_quote_unavailable_reason(quote, jan4_ms) is None
    assert stock_valuation_quote_unavailable_reason(quote, jan5_open_ms - 1) is None
    assert stock_valuation_quote_unavailable_reason(quote, jan5_open_ms) is not None
    assert stock_valuation_quote_unavailable_reason(quote, jan5_intraday_ms) is not None
    with pytest.raises(ValueError, match="completed_close_regular_session_not_ended"):
        eligible_stock_marks(market=quote["market_evidence"], at_ms=jan5_intraday_ms)

    # 2) Candidate closed-market reference with complete native 2027 cross-year calendar:
    #    valid on Jan 4 post-close through Jan 5 09:29:59, rejected at Jan 5 09:30 and Jan 5 intraday!
    reviewed = cal_mod.load_reviewed_scheduled_calendar(market, 2027)
    assert reviewed is not None
    cross_year_native_cal = {
        "request_start": "2026-12-30",
        "request_end": "2026-12-31",
        "sessions": {
            "2026-12-30": "WHOLE",
            "2026-12-31": "MORNING" if market == "HK" else "WHOLE",
        },
        "coverage_complete": True,
        "pagination_complete": True,
        "future_receipt": {
            "start": "2027-01-01",
            "end": "2027-01-18",
            "receipt": {
                "retcode": 0,
                "coverage_complete": True,
                "pagination_complete": True,
                "page_count": 1,
                "rows": full_native,
            },
        },
        "reviewed_next_year_dataset": deepcopy(reviewed.raw_payload),
    }
    ref_jan4 = resolve_closed_market_reference(
        observation=obs_jan4.to_dict(), calendar=cross_year_native_cal, now_utc=jan4_dt,
    )
    assert ref_jan4["reference_date"] == "2027-01-04"
    assert ref_jan4["valid_until_utc"] == jan5_open
    assert resolve_closed_market_reference(
        observation=obs_jan4.to_dict(),
        calendar=cross_year_native_cal,
        now_utc=jan5_open_dt - timedelta(seconds=1),
    )["valid_until_utc"] == jan5_open
    with pytest.raises(ValueError, match="^regular_session_active$"):
        resolve_closed_market_reference(
            observation=obs_jan4.to_dict(), calendar=cross_year_native_cal, now_utc=jan5_open_dt,
        )
    with pytest.raises(ValueError, match="^regular_session_active$"):
        resolve_closed_market_reference(
            observation=obs_jan4.to_dict(), calendar=cross_year_native_cal, now_utc=jan5_intraday_dt,
        )

    # HK Jan 4 lunch break (12:30 HKT) on cross-year native 2027 calendar must also fail closed!
    if market == "HK":
        jan4_lunch = datetime.fromisoformat("2027-01-04T04:30:00+00:00")
        obs_jan4_lunch = _make_obs("HK", "HK.00700", jan4_lunch, "2027-01-04 12:00:00", market_state="REST")
        with pytest.raises(ValueError, match="cross_year_intraday_break_unavailable"):
            resolve_closed_market_reference(
                observation=obs_jan4_lunch.to_dict(), calendar=cross_year_native_cal, now_utc=jan4_lunch,
            )

    # Missing 2027-01-05 on Jan 4 post-close MUST fail closed on BOTH v2 and candidate reference (never extend to Jan 6!).
    missing_jan5_rows = [row for row in full_native if row["time"] != "2027-01-05"]
    with pytest.raises(ValueError, match="future_calendar_source_conflict"):
        snapshot_fetching.get_stock_valuation_quote(
            _CrossYearCalendarGateway(market, future_rows=missing_jan5_rows),
            symbol=symbol,
            underlier=normalize_underlier(symbol, base_dir=tmp_path),
            observation=obs_jan4,
            base_dir=tmp_path,
            calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
            now_ms=lambda: jan4_ms,
        )
    tampered_missing_cal = deepcopy(cross_year_native_cal)
    tampered_missing_cal["future_receipt"]["receipt"]["rows"] = missing_jan5_rows
    with pytest.raises(ValueError, match="future_calendar_source_conflict"):
        resolve_closed_market_reference(
            observation=obs_jan4.to_dict(), calendar=tampered_missing_cal, now_utc=jan4_dt,
        )


# 10. R2 counterexamples: single-segment cross-year merge bypass & multi-year first segment


@pytest.mark.parametrize(
    ("market", "symbol", "code", "jan4_close_now", "jan4_obs_update", "jan5_intraday", "jan6_open"),
    [
        (
            "HK",
            "0700.HK",
            "HK.00700",
            "2027-01-04T09:00:00+00:00",  # 2027-01-04 17:00 HKT
            "2027-01-04 16:00:00",
            "2027-01-05T02:30:00+00:00",  # 2027-01-05 10:30 HKT
            "2027-01-06T01:30:00+00:00",  # 2027-01-06 09:30 HKT
        ),
        (
            "US",
            "NVDA",
            "US.NVDA",
            "2027-01-04T22:00:00+00:00",  # 2027-01-04 17:00 EST
            "2027-01-04 16:00:00",
            "2027-01-05T15:30:00+00:00",  # 2027-01-05 10:30 EST
            "2027-01-06T14:30:00+00:00",  # 2027-01-06 09:30 EST
        ),
    ],
)
def test_r2_single_segment_cross_year_merge_bypass_rejected_both_entrypoints_and_v2(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    jan4_close_now: str,
    jan4_obs_update: str,
    jan5_intraday: str,
    jan6_open: str,
) -> None:
    full_native = _native_2027_rows(market, "2027-01-01", "2027-01-18")
    jan4_dt = datetime.fromisoformat(jan4_close_now)
    jan4_ms = int(jan4_dt.timestamp() * 1000)
    jan5_intraday_dt = datetime.fromisoformat(jan5_intraday)
    jan5_intraday_ms = int(jan5_intraday_dt.timestamp() * 1000)
    jan6_open_ms = int(datetime.fromisoformat(jan6_open).timestamp() * 1000)
    obs_jan4 = _make_obs(market, code, jan4_dt, jan4_obs_update)

    # Start from a legitimate complete Jan 4 v2 quote on 2026-12-21..2027-01-18.
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market, future_rows=full_native),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs_jan4,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: jan4_ms,
    )

    # Forge a single-segment cross-year calendar (2026-12-21..2027-01-18):
    # merge both native segments into one receipt, drop 2027-01-05, drop future_receipt & reviewed_next_year_dataset,
    # and push v2 mark valid_until_ms to 2027-01-06 09:30!
    forged_quote = deepcopy(quote)
    cal = forged_quote["market_evidence"]["closed_market_carry"]["calendars"][market]
    merged_rows = [
        *cal["receipt"]["rows"],
        *[row for row in cal["future_receipt"]["receipt"]["rows"] if row["time"] != "2027-01-05"],
    ]
    cal["end"] = "2027-01-18"
    cal["receipt"]["rows"] = merged_rows
    cal.pop("future_receipt")
    cal.pop("reviewed_next_year_dataset")
    forged_quote["market_evidence"]["stocks"][0]["valid_until_ms"] = jan6_open_ms

    with pytest.raises(ValueError, match="cross_year_calendar_requires_split_receipts"):
        completed_stock_close_reference(symbol=symbol, calendar=cal, at_ms=jan5_intraday_ms)
    with pytest.raises(ValueError, match="cross_year_calendar_requires_split_receipts"):
        eligible_stock_marks(market=forged_quote["market_evidence"], at_ms=jan5_intraday_ms)
    assert stock_valuation_quote_unavailable_reason(forged_quote, jan5_intraday_ms) == (
        "cross_year_calendar_requires_split_receipts"
    )

    # Equivalent single-segment cross-year sessions dict for candidate reference:
    # must reject both Jan 5 10:30 intraday AND HK Jan 4 12:30 REST lunch!
    forged_candidate_cal = {
        "request_start": "2026-12-21",
        "request_end": "2027-01-18",
        "sessions": {row["time"]: row["trade_date_type"] for row in merged_rows},
        "coverage_complete": True,
        "pagination_complete": True,
    }
    with pytest.raises(ValueError, match="cross_year_calendar_requires_split_receipts"):
        resolve_closed_market_reference(
            observation=obs_jan4.to_dict(), calendar=forged_candidate_cal, now_utc=jan5_intraday_dt,
        )
    if market == "HK":
        jan4_lunch = datetime.fromisoformat("2027-01-04T04:30:00+00:00")
        obs_jan4_lunch = _make_obs("HK", "HK.00700", jan4_lunch, "2027-01-04 12:00:00", market_state="REST")
        with pytest.raises(ValueError, match="cross_year_calendar_requires_split_receipts"):
            resolve_closed_market_reference(
                observation=obs_jan4_lunch.to_dict(), calendar=forged_candidate_cal, now_utc=jan4_lunch,
            )


@pytest.mark.parametrize("market,symbol,code,now_iso,obs_update,_eff,_until", MARKET_CASES)
def test_r2_split_calendar_first_segment_spanning_years_rejected_both_entrypoints_and_v2(
    tmp_path: Path,
    market: str,
    symbol: str,
    code: str,
    now_iso: str,
    obs_update: str,
    _eff: str,
    _until: str,
) -> None:
    now = datetime.fromisoformat(now_iso)
    now_ms = int(now.timestamp() * 1000)
    obs = _make_obs(market, code, now, obs_update)
    quote = snapshot_fetching.get_stock_valuation_quote(
        _CrossYearCalendarGateway(market),
        symbol=symbol,
        underlier=normalize_underlier(symbol, base_dir=tmp_path),
        observation=obs,
        base_dir=tmp_path,
        calendar_cache={},
        history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline,
        now_ms=lambda: now_ms,
    )
    req = symbol_fetching.FetchSymbolRequest(symbol=symbol, base_dir=tmp_path, allow_closed_market_reference=True)
    ref = symbol_fetching._closed_market_reference(req, obs, _CrossYearCalendarGateway(market), now)

    # First segment spans 2025-12-30..2026-12-31 (multi-year first segment) -> must be rejected!
    bad_v2 = deepcopy(quote)
    bad_v2_cal = bad_v2["market_evidence"]["closed_market_carry"]["calendars"][market]
    bad_v2_cal["start"] = "2025-12-30"
    with pytest.raises(ValueError, match="cross_year_calendar_first_segment_must_stay_within_single_year"):
        completed_stock_close_reference(symbol=symbol, calendar=bad_v2_cal, at_ms=now_ms)
    with pytest.raises(ValueError, match="cross_year_calendar_first_segment_must_stay_within_single_year"):
        eligible_stock_marks(market=bad_v2["market_evidence"], at_ms=now_ms)

    bad_ref_cal = deepcopy(ref["calendar"])
    bad_ref_cal["request_start"] = "2025-12-30"
    with pytest.raises(ValueError, match="cross_year_calendar_first_segment_must_stay_within_single_year"):
        resolve_closed_market_reference(observation=obs.to_dict(), calendar=bad_ref_cal, now_utc=now)


def test_r2_v1_independent_path_still_accepts_archived_single_segment_cross_year_carry() -> None:
    observed = int(datetime.fromisoformat("2026-12-31T03:56:00+00:00").timestamp() * 1000)
    at_ms = int(datetime.fromisoformat("2027-01-01T03:56:00+00:00").timestamp() * 1000)
    basis = {
        "source": "synthetic-v1",
        "time_basis": "received_snapshot",
        "effective_at_ms": None,
        "available_at_ms": observed,
        "valid_until_ms": observed + 300_000,
    }
    raw_v1 = {
        "stocks": [{"symbol": "0700.HK", "currency": "HKD", "price": "400", **basis}],
        "options": [],
        "fx": [],
        "closed_market_carry": {
            "schema_version": "om.closed-market-carry.v1",
            "observation_at_ms": observed,
            "calendars": {
                "HK": {
                    "start": "2026-12-31",
                    "end": "2027-01-04",
                    "source_observed_at_utc": "2026-12-31T04:00:00+00:00",
                    "receipt": {
                        "retcode": 0,
                        "coverage_complete": True,
                        "pagination_complete": True,
                        "page_count": 1,
                        "rows": [
                            {"time": "2026-12-31", "trade_date_type": "MORNING"},
                            {"time": "2027-01-04", "trade_date_type": "WHOLE"},
                        ],
                    },
                }
            },
        },
    }
    marks = eligible_stock_marks(market=raw_v1, at_ms=at_ms)
    assert len(marks) == 1 and marks[0]["symbol"] == "0700.HK"
