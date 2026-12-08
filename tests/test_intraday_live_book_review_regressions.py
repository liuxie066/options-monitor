"""Regression receipts for the independent live-book review findings F1–F4."""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from test_intraday_live_book_valuation import Gateway, NOW, calendar, observation, quote, reason
from src.application import opend_market_snapshot_fetching as fetching
from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason


def resolve(tmp_path, obs, gateway, now_ms, *, allow=False, cache=None):
    return fetching.get_stock_valuation_quote(
        gateway, symbol="9898.HK", underlier=SimpleNamespace(market="HK", code="HK.09898", currency="HKD"),
        observation=obs, base_dir=tmp_path, calendar_cache={} if cache is None else cache,
        history_limit=SimpleNamespace(call_kwargs=lambda: {}), now_ms=now_ms,
        allow_intraday_live_book_mid=allow)


def test_cold_lunch_calendar_advancing_clock_preserves_last_price_without_rights(tmp_path, monkeypatch):
    now = datetime.fromisoformat("2026-12-08T05:00:38+00:00")
    clock = [int(now.timestamp() * 1000)]
    calls = []

    class DelayedCalendarGateway(Gateway):
        def get_trading_days_with_receipt(self, **_kwargs):
            calls.append("calendar")
            clock[0] += 40
            return calendar(now)["receipt"]

        def get_quote_rights(self, **_kwargs):
            calls.append("rights")
            raise AssertionError("lunch-qualified last_price needs no rights RPC")

    monkeypatch.setattr(fetching, "rate_limited_opend_call", lambda **kw: kw["call"]())
    obs = observation(now, update="2026-12-08 11:58:00")
    def advancing_now_ms():
        clock[0] += 1
        return clock[0]

    result = resolve(tmp_path, obs, DelayedCalendarGateway(now), advancing_now_ms, allow=True)
    assert result["price_field"] == "last_price"
    assert result["spot"] == 38.58
    assert calls == ["calendar"]
    assert "intraday_fallback_reject_reason" not in result
    assert "orderbook_evidence" not in result
    assert stock_valuation_quote_unavailable_reason(result, clock[0]) is None


@pytest.mark.parametrize("allow", [False, True])
def test_fresh_unknown_suspension_retains_regular_last_price_behavior(tmp_path, allow):
    obs = observation(update="2026-12-08 15:00:35", suspension=None)
    assert obs.status == "ready"
    result = resolve(tmp_path, obs, Gateway(), lambda: int(NOW.timestamp() * 1000), allow=allow)
    assert result["price_field"] == "last_price"
    assert "intraday_fallback_reject_reason" not in result
    assert "orderbook_evidence" not in result
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) is None


@pytest.mark.parametrize("sec_status,state,expected", [
    (None, "CLOSED", "market_closed"),
    (None, "AFTERNOON", "underlier_sec_status_missing"),
    ("HALTED", "AFTERNOON", "underlier_security_not_normal"),
    (None, "UNKNOWN", "market_state_missing_or_invalid"),
])
def test_default_last_price_revalidation_keeps_canonical_reasons(sec_status, state, expected):
    obs = observation(update="2026-12-08 15:00:35", state=state, sec_status=sec_status)
    result = {"symbol": "9898.HK", "spot": obs.last_price, "price_field": "last_price",
              "quote_observation": obs.to_dict(), "quote_time_ms": int(
                  datetime.fromisoformat(obs.observed_at_utc).timestamp() * 1000)}
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) == expected


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("suspension", [None, False])
def test_raw_diagnostics_none_is_safe_without_normal_path_fallback_audit(tmp_path, allow, suspension):
    obs = replace(observation(update="2026-12-08 15:00:35", suspension=suspension), raw_snapshot_diagnostics=None)
    result = resolve(tmp_path, obs, Gateway(), lambda: int(NOW.timestamp() * 1000), allow=allow)
    assert result["price_field"] == "last_price"
    assert "intraday_fallback_reject_reason" not in result
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) is None


def test_stale_default_path_does_not_claim_intraday_fallback_attempt(tmp_path):
    obs = observation(suspension=None)
    result = resolve(tmp_path, obs, Gateway(), lambda: int(NOW.timestamp() * 1000))
    assert result["price_field"] == "last_price"
    assert "intraday_fallback_reject_reason" not in result
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) == "underlier_quote_stale"


def test_unallowed_mid_reports_scope_before_security_status(tmp_path):
    result = quote(tmp_path)
    result["quote_observation"]["suspension"] = None
    assert stock_valuation_quote_unavailable_reason(result, int(NOW.timestamp() * 1000)) == "valuation_live_book_not_allowed"
    assert reason(result) == "valuation_security_not_normal"


@pytest.mark.parametrize("bid,ask,expected", [
    (None, 38.6, "valuation_orderbook_invalid"),
    ("N/A", 38.6, "valuation_orderbook_invalid"),
    ("", 38.6, "valuation_orderbook_invalid"),
    (True, 38.6, "valuation_orderbook_invalid"),
    (0, 38.6, "valuation_orderbook_invalid"),
    (38.54, 0, "valuation_orderbook_invalid"),
    (39, 38, "valuation_orderbook_crossed"),
])
def test_invalid_book_rejects_before_any_calendar_or_rights_rpc(tmp_path, monkeypatch, bid, ask, expected):
    calls = []

    class NoRpcGateway(Gateway):
        def get_trading_days_with_receipt(self, **_kwargs):
            calls.append("calendar")
            raise AssertionError("invalid book must fail before calendar RPC")

        def get_quote_rights(self, **_kwargs):
            calls.append("rights")
            raise AssertionError("invalid book must fail before rights RPC")

    monkeypatch.setattr(fetching, "rate_limited_opend_call", lambda **kw: kw["call"]())
    obs = replace(observation(), raw_snapshot_diagnostics={"bid_price": bid, "ask_price": ask})
    result = resolve(tmp_path, obs, NoRpcGateway(), lambda: int(NOW.timestamp() * 1000), allow=True)
    assert result["intraday_fallback_reject_reason"] == expected
    assert result.get("orderbook_evidence", {}).get("spread_ratio") is None
    assert result["price_field"] == "last_price"
    assert calls == []


@pytest.mark.parametrize("status", [None, "data_unavailable", "ready"])
def test_mid_quote_status_is_independently_verified(tmp_path, status):
    result = quote(tmp_path)
    if status is None:
        result.pop("quote_status")
    else:
        result["quote_status"] = status
    assert reason(result) == "valuation_live_book_status_invalid"


@pytest.mark.parametrize("stamp", ["2020-01-01T00:00:00+00:00", "2026-12-08T06:55:18.001000+00:00"])
def test_mid_original_observed_stamp_must_match_reparsed_trade_time(tmp_path, stamp):
    result = quote(tmp_path)
    result["quote_observation"]["observed_at_utc"] = stamp
    assert reason(result) == "quote_observation_time_mismatch"
