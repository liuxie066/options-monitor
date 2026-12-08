"""Valuation-only live-book qualification; all gateways here are offline fakes."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.application.opend_market_snapshot_fetching import (
    OpenDUnderlierObservation, _extract_raw_snapshot_diagnostics, get_stock_valuation_quote,
)
from src.application.opening_quote_evidence import (
    normalize_underlier_observation, stock_valuation_quote_unavailable_reason,
)

UTC = timezone.utc
NOW = datetime.fromisoformat("2026-12-08T07:00:38.409729+00:00")


def calendar(now, market="HK", kind="WHOLE"):
    today = now.date()
    return {
        "start": (today - timedelta(days=14)).isoformat(),
        "end": (today + timedelta(days=14)).isoformat(),
        "source_observed_at_utc": (now - timedelta(seconds=1)).isoformat(),
        "receipt": {"retcode": 0, "coverage_complete": True, "pagination_complete": True,
                    "page_count": 1, "rows": [
                        {"time": (today - timedelta(days=d)).isoformat(), "trade_date_type": kind if d == 0 else "WHOLE"}
                        for d in (1, 0)]},
    }


def observation(now=NOW, market="HK", update="2026-12-08 14:55:18", state="AFTERNOON", **changes):
    code = "HK.09898" if market == "HK" else "US.NVDA"
    raw = {"code": code, "last_price": 38.58, "update_time": update,
           "sec_status": "NORMAL", "suspension": False}
    raw.update({key: value for key, value in changes.items() if key in raw})
    base = normalize_underlier_observation(
        code=code, market=market, snapshot_row=raw,
        market_state_row={"code": code, "market_state": state}, now_utc=now)
    return OpenDUnderlierObservation(
        **base.to_dict(), snapshot_requested_at_utc=(now - timedelta(milliseconds=61)).isoformat(),
        snapshot_received_at_utc=now.isoformat(),
        raw_snapshot_diagnostics={"bid_price": 38.54, "ask_price": 38.60,
                                  "bid_vol": 100, "ask_vol": 200})


class Gateway:
    def __init__(self, now=NOW, **rights):
        self.now, self.rights, self.calls = now, rights, []

    def get_quote_rights(self, *, market, **controls):
        self.calls.append((market, controls))
        return {"status": "ok", "market": market, "underlier_right": "LV1",
                "received_at_utc": self.now.isoformat(), **self.rights}


def quote(tmp_path, obs=None, now=NOW, market="HK", gateway=None, cache=None, cal=None, **kwargs):
    obs = obs or observation(now=now, market=market)
    return get_stock_valuation_quote(
        gateway or Gateway(now), symbol="9898.HK" if market == "HK" else "NVDA",
        underlier=SimpleNamespace(code=obs.code, market=market, currency="HKD" if market == "HK" else "USD"),
        observation=obs, base_dir=tmp_path, calendar_cache={market: cal or calendar(now, market)},
        history_limit=None, now_ms=lambda: int(now.timestamp() * 1000),
        quote_rights_cache=cache, allow_intraday_live_book_mid=True, **kwargs)


def reason(snapshot, now=NOW, **kwargs):
    return stock_valuation_quote_unavailable_reason(
        snapshot, int(now.timestamp() * 1000), allow_intraday_live_book_mid=True, **kwargs)


def test_exact_9898_receipt_accepts_mid_but_opening_gate_stays_stale(tmp_path):
    obs = observation()
    assert obs.status == "data_unavailable"
    assert obs.reason_code == "underlier_quote_stale"
    assert obs.age_seconds == pytest.approx(320.41, abs=0.01)
    snapshot = quote(tmp_path, obs)
    assert snapshot["price_field"] == "bid_ask_mid"
    assert snapshot["quote_status"] == "intraday_live_book_mid"
    assert snapshot["spot"] == "38.57"
    assert snapshot["quote_time_ms"] == int(NOW.timestamp() * 1000)
    assert snapshot["quote_observation"] == obs.to_dict()
    assert snapshot["snapshot_received_at_utc"] == NOW.isoformat()
    assert reason(snapshot) is None
    assert stock_valuation_quote_unavailable_reason(snapshot, int(NOW.timestamp() * 1000)) is not None
    assert obs.reason_code == "underlier_quote_stale"


@pytest.mark.parametrize("market,now,update,state", [
    ("HK", "2026-12-08T02:00:38+00:00", "2026-12-08 09:50:00", "MORNING"),
    ("HK", "2026-12-08T07:00:38+00:00", "2026-12-08 14:50:00", "AFTERNOON"),
    ("US", "2026-08-06T15:00:38+00:00", "2026-08-06 10:50:00", "MORNING"),
    ("US", "2026-12-08T16:00:38+00:00", "2026-12-08 10:50:00", "AFTERNOON"),
    ("HK", "2026-12-08T01:30:38+00:00", "2026-12-07 15:50:00", "MORNING"),
    ("US", "2026-12-08T14:30:38+00:00", "2026-12-07 15:50:00", "MORNING"),
])
def test_hk_us_regular_sessions_and_today_without_first_trade(tmp_path, market, now, update, state):
    now = datetime.fromisoformat(now)
    result = quote(tmp_path, observation(now, market, update, state), now, market)
    assert result["price_field"] == "bid_ask_mid"
    assert reason(result, now) is None


def test_lunch_adjusted_last_price_has_priority(tmp_path):
    now = datetime.fromisoformat("2026-12-08T05:00:38+00:00")
    result = quote(tmp_path, observation(now, update="2026-12-08 11:58:00"), now)
    assert result["price_field"] == "last_price"
    assert Decimal(str(result["spot"])) == Decimal("38.58")
    assert reason(result, now) is None


@pytest.mark.parametrize("field,value", [
    ("suspension", True), ("suspension", None), ("sec_status", "HALTED"),
    ("last_price", True), ("last_price", 0), ("last_price", float("inf")),
    ("update_time", "broken"), ("update_time", "2026-12-08 15:01:00"),
    ("update_time", "2026-12-04 15:50:00"),
])
def test_invalid_observation_never_gets_live_mid(tmp_path, field, value):
    obs = observation(**{field: value})
    # The frozen observation is the public input boundary; preserve a bool here
    # rather than letting the legacy normalizer convert it to float.
    if field == "last_price" and isinstance(value, bool):
        obs = replace(obs, last_price=value)
    result = quote(tmp_path, obs)
    assert result["price_field"] != "bid_ask_mid"
    assert reason(result) is not None


@pytest.mark.parametrize("field,value", [
    ("bid_price", None), ("bid_price", 0), ("ask_price", 0), ("bid_price", 39),
    ("ask_price", 40), ("bid_price", True), ("ask_price", "NaN"),
    ("bid_vol", 0), ("ask_vol", 0), ("bid_vol", -1), ("ask_vol", -1),
    ("bid_vol", True), ("ask_vol", False), ("bid_vol", float("inf")),
    ("ask_vol", "NaN"), ("bid_vol", "garbage"), ("ask_vol", "garbage"),
])
def test_invalid_orderbook_never_gets_live_mid(tmp_path, field, value):
    obs = observation()
    obs = replace(obs, raw_snapshot_diagnostics={**obs.raw_snapshot_diagnostics, field: value})
    result = quote(tmp_path, obs)
    assert result["price_field"] != "bid_ask_mid"
    assert result.get("intraday_fallback_reject_reason")
    assert reason(result) is not None


@pytest.mark.parametrize("value", [None, "", "N/A"])
def test_absent_volume_is_preserved_and_does_not_invalidate_tight_book(tmp_path, value):
    obs = observation()
    obs = replace(obs, raw_snapshot_diagnostics={**obs.raw_snapshot_diagnostics, "bid_vol": value, "ask_vol": value})
    result = quote(tmp_path, obs)
    assert result["price_field"] == "bid_ask_mid"
    assert result["orderbook_evidence"]["bid_vol"] == value
    assert result["orderbook_evidence"]["ask_vol"] == value
    assert reason(result) is None


@pytest.mark.parametrize("changes", [
    {"underlier_right": "BMP"}, {"underlier_right": "NO"}, {"status": "unavailable"},
    {"market": "US"}, {"received_at_utc": "2026-12-08T06:55:38+00:00"},
    {"received_at_utc": "invalid"},
])
def test_unproved_rights_fail_closed(tmp_path, changes):
    rights = {"status": "ok", "market": "HK", "underlier_right": "LV1",
              "received_at_utc": NOW.isoformat(), **changes}
    result = quote(tmp_path, cache={"HK": rights})
    assert result["price_field"] != "bid_ask_mid"
    assert result.get("intraday_fallback_reject_reason")


@pytest.mark.parametrize("received", [None, "invalid", "2026-12-08T07:00:38", "2026-12-08T07:00:38.410000+00:00", "2026-12-08T06:55:38.409000+00:00"])
def test_real_snapshot_receipt_required_and_millisecond_bounds(tmp_path, received):
    obs = replace(observation(), snapshot_received_at_utc=received)
    result = quote(tmp_path, obs)
    assert result["price_field"] != "bid_ask_mid"


@pytest.mark.parametrize("field,value", [
    ("snapshot_requested_at_utc", "2026-12-08T07:00:39+00:00"),
    ("snapshot_requested_at_utc", "2026-12-08T07:00:38"),
])
def test_request_receipt_must_be_aware_and_ordered(tmp_path, field, value):
    result = quote(tmp_path, replace(observation(), **{field: value}))
    assert result["price_field"] != "bid_ask_mid"


@pytest.mark.parametrize("market,now,kind,state", [
    ("HK", "2026-12-08T04:00:00+00:00", "MORNING", "MORNING"),
    ("HK", "2026-12-08T08:00:00+00:00", "WHOLE", "AFTERNOON"),
    ("HK", "2026-12-08T07:00:38+00:00", "WHOLE", "MORNING"),
    ("HK", "2026-12-08T02:00:38+00:00", "WHOLE", "AFTERNOON"),
    ("US", "2026-11-27T18:00:00+00:00", "MORNING", "AFTERNOON"),
    ("US", "2026-12-08T21:00:00+00:00", "WHOLE", "AFTERNOON"),
])
def test_session_state_and_exclusive_close_boundaries(tmp_path, market, now, kind, state):
    now = datetime.fromisoformat(now)
    update = (now - timedelta(minutes=10)).isoformat()
    result = quote(tmp_path, observation(now, market, update, state), now, market, cal=calendar(now, market, kind))
    assert result["price_field"] != "bid_ask_mid"


@pytest.mark.parametrize("field,value", [
    ("spot", "38.58"), ("quote_time_ms", int(NOW.timestamp() * 1000) - 1),
    ("snapshot_received_at_utc", "2026-12-08T07:00:38.410000+00:00"),
])
def test_revalidation_checks_independent_snapshot_fields(tmp_path, field, value):
    result = quote(tmp_path)
    assert reason(result) is None
    result[field] = value
    assert reason(result) is not None


@pytest.mark.parametrize("section,field,value", [
    ("quote_observation", "suspension", None), ("quote_observation", "sec_status", "HALTED"),
    ("orderbook_evidence", "bid_vol", 0), ("orderbook_evidence", "ask_price", 40),
    ("quote_rights_evidence", "underlier_right", "BMP"),
    ("quote_rights_evidence", "market", "US"),
    ("quote_rights_evidence", "received_at_utc", "2026-12-08T06:55:38+00:00"),
])
def test_revalidation_rejects_tampered_evidence(tmp_path, section, field, value):
    result = quote(tmp_path)
    assert reason(result) is None
    result = deepcopy(result)
    result[section][field] = value
    assert reason(result) is not None


def test_rights_are_lazily_cached_per_market_and_controls_forwarded(tmp_path):
    gateway, cache = Gateway(), {}
    cancelled = lambda: False
    quote(tmp_path, gateway=gateway, cache=cache, deadline=1e12, cancelled=cancelled)
    quote(tmp_path, gateway=gateway, cache=cache, deadline=1e12, cancelled=cancelled)
    assert gateway.calls == [("HK", {"deadline": 1e12, "cancelled": cancelled})]


def test_getter_default_never_enables_mid(tmp_path):
    obs = observation()
    result = get_stock_valuation_quote(
        Gateway(), symbol="9898.HK", underlier=SimpleNamespace(market="HK"), observation=obs,
        base_dir=tmp_path, calendar_cache={"HK": calendar(NOW)}, history_limit=None,
        now_ms=lambda: int(NOW.timestamp() * 1000))
    assert result["price_field"] == "last_price"
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) is not None


@pytest.mark.parametrize("value", [True, float("inf"), float("nan"), "garbage"])
def test_raw_diagnostics_do_not_disguise_invalid_volume_as_missing(value):
    diagnostics = _extract_raw_snapshot_diagnostics({"bid_vol": value})
    assert "bid_vol" in diagnostics
    assert diagnostics["bid_vol"] is not None


@pytest.mark.parametrize("market,now,update", [
    ("HK", "2026-12-08T07:00:38+00:00", "2026-12-08 14:50:00"),
    ("US", "2026-12-08T16:00:38+00:00", "2026-12-08 10:50:00"),
])
def test_missing_rights_method_fails_closed(tmp_path, market, now, update):
    now = datetime.fromisoformat(now)
    result = quote(tmp_path, observation(now, market, update), now, market, gateway=object())
    assert result["price_field"] != "bid_ask_mid"
    assert result.get("intraday_fallback_reject_reason")


@pytest.mark.parametrize("mutation", ["incomplete", "future", "no_previous_day", "no_today", "wrong_schema"])
def test_native_calendar_evidence_is_mandatory(tmp_path, mutation):
    cal = calendar(NOW)
    if mutation == "incomplete":
        cal["receipt"]["coverage_complete"] = False
    elif mutation == "future":
        cal["source_observed_at_utc"] = "2026-12-08T07:00:39+00:00"
    elif mutation == "no_previous_day":
        cal["receipt"]["rows"] = cal["receipt"]["rows"][1:]
    elif mutation == "no_today":
        cal["receipt"]["rows"] = cal["receipt"]["rows"][:1]
    elif mutation == "wrong_schema":
        cal["schema_version"] = "legacy"
    result = quote(tmp_path, cal=cal)
    assert result["price_field"] != "bid_ask_mid"
    assert result.get("intraday_fallback_reject_reason")


@pytest.mark.parametrize("bid,ask,accepted", [
    ("0.1", "0.102", True),
    ("98.5", "101.5", True),  # exact 3% boundary
    ("98.499999999", "101.500000001", False),
])
def test_decimal_mid_and_spread_threshold_are_exact(tmp_path, bid, ask, accepted):
    obs = observation()
    obs = replace(obs, raw_snapshot_diagnostics={**obs.raw_snapshot_diagnostics, "bid_price": bid, "ask_price": ask})
    result = quote(tmp_path, obs)
    assert (result["price_field"] == "bid_ask_mid") is accepted
    if accepted:
        assert Decimal(result["spot"]) == (Decimal(bid) + Decimal(ask)) / Decimal(2)
        assert reason(result) is None


@pytest.mark.parametrize("field,value", [
    ("bid_price", None), ("bid_price", True), ("bid_price", float("inf")),
    ("bid_price", 0), ("ask_price", 38), ("ask_price", "garbage"),
    ("bid_vol", False), ("bid_vol", -1), ("ask_vol", float("inf")),
    ("ask_vol", "garbage"),
])
def test_revalidator_independently_rejects_bad_book_values(tmp_path, field, value):
    result = quote(tmp_path)
    assert reason(result) is None
    result["orderbook_evidence"][field] = value
    assert reason(result) is not None


@pytest.mark.parametrize("section,field,value", [
    ("quote_observation", "suspension", True),
    ("quote_observation", "market_state", "MORNING"),
    ("quote_observation", "update_time", "2026-12-04 15:50:00"),
    ("quote_rights_evidence", "status", "unavailable"),
    ("quote_rights_evidence", "underlier_right", "NO"),
    ("quote_rights_evidence", "received_at_utc", "2026-12-08T07:00:38"),
    ("quote_rights_evidence", "received_at_utc", "2026-12-08T07:00:38.410+00:00"),
])
def test_revalidator_independently_rejects_other_bad_receipts(tmp_path, section, field, value):
    result = quote(tmp_path)
    assert reason(result) is None
    result[section][field] = value
    assert reason(result) is not None


@pytest.mark.parametrize("market", ["HK", "US"])
@pytest.mark.parametrize("section,field,value", [
    ("quote_observation", "suspension", True), ("quote_observation", "suspension", None),
    ("quote_observation", "last_price", True),
    ("quote_observation", "sec_status", "HALTED"),
    ("orderbook_evidence", "bid_price", None), ("orderbook_evidence", "bid_price", 0),
    ("orderbook_evidence", "ask_price", 0), ("orderbook_evidence", "bid_price", 39),
    ("orderbook_evidence", "ask_price", 40), ("orderbook_evidence", "bid_vol", 0),
    ("orderbook_evidence", "ask_vol", 0), ("orderbook_evidence", "bid_vol", -1),
    ("orderbook_evidence", "ask_vol", -1), ("orderbook_evidence", "bid_vol", True),
    ("orderbook_evidence", "ask_vol", False), ("orderbook_evidence", "bid_vol", float("inf")),
    ("orderbook_evidence", "ask_vol", "NaN"), ("orderbook_evidence", "bid_vol", "dirty"),
    ("quote_rights_evidence", "underlier_right", "BMP"),
    ("quote_rights_evidence", "underlier_right", "NO"),
    ("quote_rights_evidence", "status", "unavailable"),
])
def test_both_markets_revalidate_full_fail_closed_book_matrix(tmp_path, market, section, field, value):
    now = NOW if market == "HK" else NOW + timedelta(hours=9)
    update = "2026-12-08 14:55:18" if market == "HK" else "2026-12-08 10:55:18"
    obs = observation(now, market, update)
    result = quote(tmp_path, obs, now, market)
    assert reason(result, now) is None
    result[section][field] = value
    assert reason(result, now) is not None


def test_provider_bool_last_price_cannot_be_laundered_by_normalization(tmp_path):
    from src.application.opend_fetch_config import OpenDEndpointRateLimit
    from src.application.opend_market_snapshot_fetching import get_underlier_observations_opend

    class BoolSnapshotGateway(Gateway):
        def get_snapshot(self, codes, **_kwargs):
            return [{"code": "HK.09898", "last_price": True, "update_time": "2026-12-08 14:55:18",
                     "sec_status": "NORMAL", "suspension": False, "bid_price": 38.54, "ask_price": 38.60}]

        def get_market_state(self, codes, **_kwargs):
            return [{"code": "HK.09898", "market_state": "AFTERNOON"}]

    gateway = BoolSnapshotGateway()
    observed = get_underlier_observations_opend(
        gateway, ["HK.09898"], market="HK", base_dir=tmp_path,
        snapshot_limit=OpenDEndpointRateLimit(max_calls=60, window_sec=30.0, max_wait_sec=5.0),
        snapshot_batch_size=10, now_utc=lambda: NOW,
        rate_limited_call=lambda **kw: kw["call"]())["HK.09898"]
    assert observed.raw_snapshot_diagnostics["last_price"] is True
    result = quote(tmp_path, observed, gateway=gateway)
    assert result["price_field"] != "bid_ask_mid"
    assert reason(result) is not None


def test_revalidator_rejects_cross_market_identity_tampering(tmp_path):
    now = NOW + timedelta(hours=9)
    result = quote(tmp_path, observation(now, "US", "2026-12-08 10:55:18"), now, "US")
    assert reason(result, now) is None
    result["symbol"] = "9898.HK"
    result["quote_observation"]["code"] = "HK.09898"
    assert reason(result, now) is not None
