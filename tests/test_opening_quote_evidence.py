from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.application.opening_quote_evidence import (
    normalize_option_observation,
    normalize_underlier_observation,
)

_RECEIPT = {
    "snapshot_requested_at_utc": "2026-08-06T14:59:58+00:00",
    "snapshot_received_at_utc": "2026-08-06T14:59:59+00:00",
}

_RECEIPT_HK = {
    "snapshot_requested_at_utc": "2026-08-06T01:59:58+00:00",
    "snapshot_received_at_utc": "2026-08-06T01:59:59+00:00",
}

_US_NOW = datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc)
_HK_NOW = datetime(2026, 8, 6, 2, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("market", "code", "update_time"),
    [
        ("US", "US.NVDA", "2026-08-06 10:56:00"),
        ("HK", "HK.00700", "2026-08-06 22:56:00+00:00"),
    ],
)
def test_underlier_observation_uses_opend_state_and_five_minute_freshness(
    market: str,
    code: str,
    update_time: str,
) -> None:
    now = (
        datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc)
        if market == "US"
        else datetime(2026, 8, 6, 23, 0, tzinfo=timezone.utc)
    )
    observation = normalize_underlier_observation(
        code=code,
        market=market,
        snapshot_row={
            "code": code,
            "last_price": 100.0,
            "update_time": update_time,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": code, "market_state": "MORNING"},
        now_utc=now,
    )

    assert observation.status == "ready"
    assert observation.reason_code is None
    assert observation.age_seconds == 240


def test_underlier_observation_projects_closed_market_without_local_clock_guess() -> None:
    observation = normalize_underlier_observation(
        code="US.NVDA",
        market="US",
        snapshot_row={
            "code": "US.NVDA",
            "last_price": 100.0,
            "update_time": None,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "US.NVDA", "market_state": "CLOSED"},
        now_utc=datetime(2026, 8, 6, 23, 0, tzinfo=timezone.utc),
    )

    assert observation.status == "market_closed"
    assert observation.reason_code == "market_closed"


def test_underlier_observation_missing_state_or_stale_spot_is_unavailable() -> None:
    missing = normalize_underlier_observation(
        code="US.NVDA",
        market="US",
        snapshot_row={
            "code": "US.NVDA",
            "last_price": 100.0,
            "update_time": "2026-08-06 10:59:00",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "US.NVDA", "market_state": "N/A"},
        now_utc=datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc),
    )
    stale = normalize_underlier_observation(
        code="US.NVDA",
        market="US",
        snapshot_row={
            "code": "US.NVDA",
            "last_price": 100.0,
            "update_time": "2026-08-06 10:54:59",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "US.NVDA", "market_state": "MORNING"},
        now_utc=datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc),
    )

    assert (missing.status, missing.reason_code) == (
        "data_unavailable",
        "market_state_missing_or_invalid",
    )
    assert (stale.status, stale.reason_code) == (
        "data_unavailable",
        "underlier_quote_stale",
    )


def _ready_underlier():  # type: ignore[no-untyped-def]
    return normalize_underlier_observation(
        code="US.NVDA",
        market="US",
        snapshot_row={
            "code": "US.NVDA",
            "last_price": 180.0,
            "update_time": "2026-08-06 10:59:00",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "US.NVDA", "market_state": "MORNING"},
        now_utc=_US_NOW,
    )


def _hk_underlier(  # type: ignore[no-untyped-def]
    now_utc, *, update_time="2026-08-06 09:59:00", market_state="MORNING"
):
    return normalize_underlier_observation(
        code="HK.00700",
        market="HK",
        snapshot_row={
            "code": "HK.00700",
            "last_price": 550.0,
            "update_time": update_time,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "HK.00700", "market_state": market_state},
        now_utc=now_utc,
    )


def _chain(**overrides):  # type: ignore[no-untyped-def]
    return {
        "code": "US.NVDA260821P00170000",
        "lot_size": 100,
        "stock_type": "DRVT",
        "stock_owner": "US.NVDA",
        "option_standard_type": "STANDARD",
        "suspension": False,
        **overrides,
    }


def _snapshot(**overrides):  # type: ignore[no-untyped-def]
    return {
        "code": "US.NVDA260821P00170000",
        "bid_price": 1.0,
        "ask_price": 1.2,
        "bid_vol": 4,
        "ask_vol": 6,
        "last_price": 1.1,
        "update_time": "2026-08-06 10:59:00",
        "price_spread": 0.01,
        "option_implied_volatility": 25.0,
        "option_delta": -0.2,
        "option_gamma": 0.03,
        "option_theta": -0.04,
        "option_vega": 0.08,
        "option_rho": -0.01,
        "option_open_interest": 0,
        "volume": 0,
        "option_contract_size": 100,
        "sec_status": "NORMAL",
        "suspension": False,
        **overrides,
    }


def _us_option(**overrides):  # type: ignore[no-untyped-def]
    params = {
        "expected_owner": "US.NVDA",
        "market": "US",
        "currency": "USD",
        "chain_row": _chain(),
        "snapshot_row": _snapshot(),
        "underlier_observation": _ready_underlier(),
        "now_utc": _US_NOW,
    }
    params.update(overrides)
    return normalize_option_observation(**params)


def _hk_chain():  # type: ignore[no-untyped-def]
    return _chain(code="HK.TCH260827P00500000", stock_owner="HK.00700")


def _hk_snapshot(**overrides):  # type: ignore[no-untyped-def]
    return {
        "code": "HK.TCH260827P00500000",
        "bid_price": 4.0,
        "ask_price": 4.2,
        "last_price": 4.1,
        "update_time": "2026-08-06 09:59:00",
        "price_spread": 0.2,
        "option_implied_volatility": 20.0,
        "option_delta": -0.1,
        "option_open_interest": 0,
        "volume": 0,
        "option_contract_size": 100,
        "sec_status": "NORMAL",
        "suspension": False,
        **overrides,
    }


def _hk_option(underlier_observation, now_utc, **overrides):  # type: ignore[no-untyped-def]
    params = {
        "expected_owner": "HK.00700",
        "market": "HK",
        "currency": "HKD",
        "chain_row": _hk_chain(),
        "snapshot_row": _hk_snapshot(),
        "underlier_observation": underlier_observation,
        "now_utc": now_utc,
    }
    params.update(overrides)
    return normalize_option_observation(**params)


def test_option_observation_preserves_zero_optional_values_and_normalizes_iv_only() -> None:
    observation = _us_option(**_RECEIPT)

    assert observation.status == "ready"
    assert observation.reason_codes == ()
    assert observation.last_price_activity_status == "recent"
    assert observation.snapshot_age_seconds == 1.0
    assert observation.implied_volatility == 0.25
    assert observation.delta == -0.2
    assert observation.bid_volume == 4
    assert observation.ask_volume == 6
    assert observation.gamma == 0.03
    assert observation.theta == -0.04
    assert observation.vega == 0.08
    assert observation.rho == -0.01
    assert observation.open_interest == 0
    assert observation.volume == 0
    assert observation.price_tick == 0.01
    assert observation.multiplier == 100


@pytest.mark.parametrize("market", ["US", "HK"])
@pytest.mark.parametrize(
    ("size", "multiplier", "expected_reason"),
    [
        (100, "N/A", None),
        (100, " N/A ", None),
        (100, None, None),
        (100, 100, None),
        (100, 50, "option_snapshot_multiplier_conflict"),
        (100, 0, "option_snapshot_multiplier_missing"),
        (100, 100.5, "option_snapshot_multiplier_missing"),
        (100, True, "option_snapshot_multiplier_missing"),
        (100, "invalid", "option_snapshot_multiplier_missing"),
        (100, float("nan"), "option_snapshot_multiplier_missing"),
        (None, "N/A", "option_snapshot_multiplier_missing"),
        ("N/A", "N/A", "option_snapshot_multiplier_missing"),
    ],
)
def test_sdk_optional_multiplier_sentinel_preserves_verified_size_only(
    market, size, multiplier, expected_reason,
):
    make_option, make_snapshot, receipt = (
        (_us_option, _snapshot, _RECEIPT) if market == "US" else (_hk_option, _hk_snapshot, _RECEIPT_HK)
    )
    context = {} if market == "US" else {"underlier_observation": _hk_underlier(_HK_NOW), "now_utc": _HK_NOW}
    observation = make_option(snapshot_row=make_snapshot(
        option_contract_size=size, option_contract_multiplier=multiplier,
    ), **receipt, **context)
    if expected_reason is None:
        assert observation.status == "ready"
        assert observation.multiplier == observation.snapshot_multiplier == observation.chain_multiplier == 100
    else:
        assert observation.status == "data_unavailable"
        assert expected_reason in observation.reason_codes
        assert observation.multiplier is None


@pytest.mark.parametrize("sec_status", [None, float("nan"), "N/A"])
@pytest.mark.parametrize("suspension", [False, True])
def test_missing_security_state_remains_unavailable_even_when_suspended(sec_status, suspension):
    observation = _us_option(snapshot_row=_snapshot(sec_status=sec_status, suspension=suspension), **_RECEIPT)
    assert observation.status == "data_unavailable"
    assert "option_sec_status_missing" in observation.reason_codes
    if suspension:
        assert "option_suspended" in observation.reason_codes


@pytest.mark.parametrize(
    ("chain_overrides", "snapshot_overrides", "expected_reason"),
    [
        ({"option_standard_type": "NON_STANDARD"}, {}, "option_non_standard"),
        ({"stock_owner": "US.AMD"}, {}, "option_stock_owner_mismatch"),
        ({"suspension": True}, {}, "option_suspended"),
        ({"lot_size": 50}, {}, "option_multiplier_conflict"),
        ({}, {"price_spread": None}, "option_price_tick_missing_or_invalid"),
    ],
)
def test_option_observation_scopes_contract_failures(
    chain_overrides: dict[str, object],
    snapshot_overrides: dict[str, object],
    expected_reason: str,
) -> None:
    observation = _us_option(
        chain_row=_chain(**chain_overrides),
        snapshot_row=_snapshot(**snapshot_overrides),
        **_RECEIPT,
    )

    assert observation.status in {"ineligible", "data_unavailable"}
    assert expected_reason in observation.reason_codes
    if expected_reason == "option_multiplier_conflict":
        assert observation.multiplier is None


def test_option_observation_never_uses_last_as_bid_or_ask() -> None:
    observation = _us_option(
        snapshot_row=_snapshot(bid_price=None, ask_price=None, last_price=9.9),
        **_RECEIPT,
    )

    assert observation.status == "data_unavailable"
    assert observation.bid is None
    assert observation.ask is None
    assert observation.last_price == 9.9


def test_option_observation_explicit_zero_bid_is_ineligible_not_unavailable() -> None:
    observation = _us_option(snapshot_row=_snapshot(bid_price=0.0), **_RECEIPT)

    assert observation.status == "ineligible"
    assert observation.bid == 0.0
    assert "option_no_current_bid" in observation.reason_codes
    assert "option_bid_missing_or_invalid" not in observation.reason_codes


@pytest.mark.parametrize("market", ["US", "HK"])
def test_live_double_zero_quote_is_ineligible_with_ask_diagnostic(market):
    observation = (_us_option(snapshot_row=_snapshot(bid_price=0.0, ask_price=0.0), **_RECEIPT)
                   if market == "US" else _hk_option(_hk_underlier(_HK_NOW), _HK_NOW,
                       snapshot_row=_hk_snapshot(bid_price=0.0, ask_price=0.0), **_RECEIPT_HK))
    assert observation.status == "ineligible"
    assert set(observation.reason_codes) == {"option_no_current_bid", "option_ask_missing_or_invalid"}


@pytest.mark.parametrize("change", [{"sec_status": None}, {"code": "wrong"},
                                   {"ask_price": None}, {"ask_price": -1.0}])
def test_double_zero_exception_does_not_hide_untrusted_or_missing_quote(change):
    observation = _us_option(snapshot_row=_snapshot(**{"bid_price": 0.0, "ask_price": 0.0, **change}), **_RECEIPT)
    assert observation.status == "data_unavailable"


def test_double_zero_stale_receipt_and_closed_market_stay_unavailable():
    stale = _us_option(snapshot_row=_snapshot(bid_price=0, ask_price=0),
        snapshot_requested_at_utc="2026-08-06T14:50:00Z", snapshot_received_at_utc="2026-08-06T14:50:01Z")
    assert stale.status == "data_unavailable"
    assert "option_snapshot_stale" in stale.reason_codes
    closed = _hk_option(_hk_underlier(_HK_NOW, market_state="CLOSED"), _HK_NOW,
                         snapshot_row=_hk_snapshot(bid_price=0, ask_price=0), **_RECEIPT_HK)
    assert closed.status == "market_closed"


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_double_zero_normalization_cannot_authorize_either_order_side(side):
    from conftest import phase2_opening_row
    from domain.domain.engine.candidate_engine import CandidateCalculationError, validate_option_contract_evidence
    observation = _us_option(snapshot_row=_snapshot(bid_price=0, ask_price=0), **_RECEIPT)
    row = phase2_opening_row({"symbol": "NVDA", "option_type": "put", "dte": 30,
        "strike": 100, "spot": 110, "bid": observation.bid, "ask": observation.ask,
        "multiplier": 100, "opening_contract_status": observation.status,
        "opening_contract_reason_codes": list(observation.reason_codes),
        "snapshot_received_at_utc": _RECEIPT["snapshot_received_at_utc"],
        "spot_observed_at_utc": _RECEIPT["snapshot_received_at_utc"]})
    with pytest.raises(CandidateCalculationError) as caught:
        validate_option_contract_evidence(row, mode="put", quote_side=side, now_utc=_US_NOW)
    assert caught.value.reason == "contract_ineligible"
    assert caught.value.metric_value == {"status": "ineligible", "reason_codes": list(observation.reason_codes)}
    positive_ask = _us_option(snapshot_row=_snapshot(bid_price=0, ask_price=1), **_RECEIPT)
    buyback = {**row, "ask": positive_ask.ask,
               "opening_contract_reason_codes": list(positive_ask.reason_codes)}
    assert validate_option_contract_evidence(buyback, mode="put", quote_side="buy", now_utc=_US_NOW)["ask"] == 1


def test_option_observation_zero_bid_does_not_mask_other_unavailable_evidence() -> None:
    observation = _us_option(snapshot_row=_snapshot(bid_price=0.0, sec_status=None), **_RECEIPT)

    assert observation.status == "data_unavailable"
    assert "option_sec_status_missing" in observation.reason_codes


def test_option_observation_missing_or_negative_bid_is_data_unavailable() -> None:
    missing = _us_option(snapshot_row=_snapshot(bid_price=None), **_RECEIPT)
    negative = _us_option(snapshot_row=_snapshot(bid_price=-1.0), **_RECEIPT)

    assert missing.status == "data_unavailable"
    assert "option_bid_missing_or_invalid" in missing.reason_codes
    assert negative.status == "data_unavailable"
    assert "option_bid_missing_or_invalid" in negative.reason_codes


def test_hk_option_observation_explicit_zero_bid_is_ineligible() -> None:
    now = _HK_NOW
    underlier = _hk_underlier(now)
    option = _hk_option(underlier, now, snapshot_row=_hk_snapshot(bid_price=0.0), **_RECEIPT_HK)

    assert option.status == "ineligible"
    assert "option_no_current_bid" in option.reason_codes
    assert "option_bid_missing_or_invalid" not in option.reason_codes


def test_hk_provider_shape_uses_drvt_and_preserves_zero_values() -> None:
    now = _HK_NOW
    underlier = _hk_underlier(now)
    option = _hk_option(underlier, now, **_RECEIPT_HK)

    assert option.status == "ready"
    assert option.stock_type == "DRVT"
    assert option.multiplier == 100
    assert option.implied_volatility == 0.2
    assert option.delta == -0.1
    assert option.open_interest == 0
    assert option.volume == 0


def test_option_observation_quiet_latest_price_stays_ready() -> None:
    """A quiet HK option (last trade 09:30, decision 15:00) must not be gated
    by latest-price age when bid/ask evidence is valid."""
    now = datetime(2026, 8, 6, 7, 0, tzinfo=timezone.utc)  # 15:00 HK
    underlier = _hk_underlier(now, update_time="2026-08-06 14:59:00", market_state="AFTERNOON")
    option = _hk_option(
        underlier,
        now,
        snapshot_row=_hk_snapshot(update_time="2026-08-06 09:30:00"),  # 5.5h old latest price
        snapshot_requested_at_utc="2026-08-06T06:59:58+00:00",
        snapshot_received_at_utc="2026-08-06T06:59:59+00:00",
    )

    assert option.status == "ready"
    assert option.last_price_activity_status == "quiet"
    assert option.snapshot_age_seconds == 1.0


def test_option_observation_missing_update_time_is_unknown_activity_not_unavailable() -> None:
    observation = _us_option(snapshot_row=_snapshot(update_time=None), **_RECEIPT)

    assert observation.status == "ready"
    assert observation.last_price_activity_status == "unknown"


def test_option_observation_future_update_time_is_anomalous_activity() -> None:
    observation = _us_option(snapshot_row=_snapshot(update_time="2026-08-06 15:30:00"), **_RECEIPT)

    assert observation.status == "ready"
    assert observation.last_price_activity_status == "anomalous"


def test_option_observation_stale_snapshot_receipt_is_unavailable() -> None:
    observation = _us_option(
        snapshot_requested_at_utc="2026-08-06T14:50:00+00:00",
        snapshot_received_at_utc="2026-08-06T14:50:01+00:00",  # 599s before decision
        now_utc=datetime(2026, 8, 6, 15, 0, tzinfo=timezone.utc),
    )

    assert observation.status == "data_unavailable"
    assert "option_snapshot_stale" in observation.reason_codes


def test_option_observation_missing_snapshot_receipt_is_unavailable() -> None:
    observation = _us_option()

    assert observation.status == "data_unavailable"
    assert "option_snapshot_receipt_missing" in observation.reason_codes


def _hk_session_calendar(
    *,
    day: str = "2026-12-02",
    day_type: str = "WHOLE",
    source_observed_at_utc: str = "2026-12-02T05:00:38+00:00",
    coverage_complete: bool = True,
) -> dict[str, object]:
    return {
        "start": "2026-11-18",
        "end": "2026-12-16",
        "source_observed_at_utc": source_observed_at_utc,
        "receipt": {
            "retcode": 0,
            "coverage_complete": coverage_complete,
            "pagination_complete": True,
            "page_count": 1,
            "rows": [
                {"time": "2026-12-01", "trade_date_type": "WHOLE"},
                {"time": day, "trade_date_type": day_type},
                {"time": "2026-12-03", "trade_date_type": "WHOLE"},
            ],
        },
    }


def _hk_valuation_snapshot(
    *,
    update_time: str = "2026-12-02 11:58:00",
    now_utc: datetime = datetime(2026, 12, 2, 5, 0, 38, tzinfo=timezone.utc),
    market_state: str = "AFTERNOON",
    received_at_utc: str | None = "2026-12-02T05:00:37+00:00",
    calendar: dict[str, object] | None = None,
) -> dict[str, object]:
    obs = normalize_underlier_observation(
        code="HK.09898",
        market="HK",
        snapshot_row={
            "code": "HK.09898",
            "last_price": 38.92,
            "update_time": update_time,
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "HK.09898", "market_state": market_state},
        now_utc=now_utc,
    )
    assert obs.observed_at_utc is not None
    quote_time_ms = int(datetime.fromisoformat(obs.observed_at_utc).timestamp() * 1000)
    payload: dict[str, object] = {
        "symbol": "9898.HK",
        "currency": "HKD",
        "spot": 38.92,
        "quote_time_ms": quote_time_ms,
        "quote_observation": obs.to_dict(),
    }
    if received_at_utc is not None:
        payload["snapshot_received_at_utc"] = received_at_utc
    if calendar is not None:
        payload["session_calendar_evidence"] = calendar
    return payload


def test_hk_lunch_session_aware_valuation_accepts_within_300s_and_keeps_opening_gate_strict() -> None:
    from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason

    now_utc = datetime(2026, 12, 2, 5, 0, 38, tzinfo=timezone.utc)  # 13:00:38 HKT
    now_ms = int(now_utc.timestamp() * 1000)

    # Opening-quote readiness MUST stay strictly 300s wall-clock (never relaxed).
    opening = normalize_underlier_observation(
        code="HK.09898",
        market="HK",
        snapshot_row={
            "code": "HK.09898",
            "last_price": 38.92,
            "update_time": "2026-12-02 11:58:00",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "HK.09898", "market_state": "AFTERNOON"},
        now_utc=now_utc,
    )
    assert (opening.status, opening.reason_code) == ("data_unavailable", "underlier_quote_stale")

    # Valuation layer accepts 11:58:00 -> 13:00:38 (158s trading age) with native calendar + fresh receipt.
    snap_ok = _hk_valuation_snapshot(
        update_time="2026-12-02 11:58:00",
        now_utc=now_utc,
        calendar=_hk_session_calendar(),
    )
    assert stock_valuation_quote_unavailable_reason(snap_ok, now_ms, expected_currency="HKD") is None

    # Exact 300s trading-age boundary: 11:59:00 -> 13:04:00 (60s + 240s = 300s) passes; +1s fails.
    at_300 = datetime(2026, 12, 2, 5, 4, 0, tzinfo=timezone.utc)
    snap_300 = _hk_valuation_snapshot(
        update_time="2026-12-02 11:59:00",
        now_utc=at_300,
        received_at_utc="2026-12-02T05:03:59+00:00",
        calendar=_hk_session_calendar(source_observed_at_utc="2026-12-02T05:03:59+00:00"),
    )
    assert stock_valuation_quote_unavailable_reason(
        snap_300, int(at_300.timestamp() * 1000), expected_currency="HKD"
    ) is None
    assert stock_valuation_quote_unavailable_reason(
        snap_300, int(at_300.timestamp() * 1000) + 1000, expected_currency="HKD"
    ) == "underlier_quote_stale"

    # 11:50:00 -> 13:00:38 has 638s trading age > 300s -> stays stale.
    snap_too_old = _hk_valuation_snapshot(
        update_time="2026-12-02 11:50:00",
        now_utc=now_utc,
        calendar=_hk_session_calendar(),
    )
    assert stock_valuation_quote_unavailable_reason(
        snap_too_old, now_ms, expected_currency="HKD"
    ) == "underlier_quote_stale"


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("half_day", "session_age_outside_regular_session"),
        ("missing_calendar", "underlier_quote_stale"),
        ("incomplete_calendar", "calendar receipt incomplete"),
        ("future_calendar", "session_calendar_in_future"),
        ("cross_day", "session_age_cross_day"),
        ("missing_receipt", "valuation_snapshot_receipt_missing_or_invalid"),
        ("stale_receipt", "valuation_snapshot_receipt_stale"),
        ("future_receipt", "valuation_snapshot_receipt_in_future"),
    ],
)
def test_hk_lunch_session_aware_valuation_fails_closed_on_invalid_evidence(
    case: str, expected_reason: str
) -> None:
    from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason

    now_utc = datetime(2026, 12, 2, 5, 0, 38, tzinfo=timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    update_time = "2026-12-01 15:59:00" if case == "cross_day" else "2026-12-02 11:58:00"
    received_at = (
        None
        if case == "missing_receipt"
        else "2026-12-02T04:55:37+00:00"
        if case == "stale_receipt"
        else "2026-12-02T05:00:39+00:00"
        if case == "future_receipt"
        else "2026-12-02T05:00:37+00:00"
    )
    calendar = (
        None
        if case == "missing_calendar"
        else _hk_session_calendar(day_type="MORNING")
        if case == "half_day"
        else _hk_session_calendar(coverage_complete=False)
        if case == "incomplete_calendar"
        else _hk_session_calendar(source_observed_at_utc="2026-12-02T05:01:00+00:00")
        if case == "future_calendar"
        else _hk_session_calendar()
    )
    snap = _hk_valuation_snapshot(
        update_time=update_time,
        now_utc=now_utc,
        received_at_utc=received_at,
        calendar=calendar,
    )
    assert stock_valuation_quote_unavailable_reason(snap, now_ms, expected_currency="HKD") == expected_reason


def test_us_session_has_no_lunch_deduction_and_handles_half_day_and_dst() -> None:
    from domain.domain.lifecycle_timing import effective_intraday_trading_age_seconds
    from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason

    us_cal = {
        "request_start": "2026-11-01",
        "request_end": "2026-11-30",
        "coverage_complete": True,
        "pagination_complete": True,
        "sessions": {
            "2026-11-02": "WHOLE",    # Post-DST standard time (UTC-5)
            "2026-11-27": "MORNING",  # Thanksgiving half-day (09:30-13:00 ET)
        },
    }
    # US regular session: wall age == trading age (no lunch break).
    obs_us = datetime(2026, 11, 2, 17, 0, 0, tzinfo=timezone.utc)   # 12:00:00 EST
    now_us = datetime(2026, 11, 2, 17, 5, 1, tzinfo=timezone.utc)   # 12:05:01 EST
    assert effective_intraday_trading_age_seconds(
        market="US", observed_at_utc=obs_us, now_utc=now_us, calendar=us_cal,
    ) == 301.0

    # US half-day post-close (13:05 EST) rejected.
    with pytest.raises(ValueError, match="session_age_outside_regular_session"):
        effective_intraday_trading_age_seconds(
            market="US",
            observed_at_utc=datetime(2026, 11, 27, 17, 58, 0, tzinfo=timezone.utc),
            now_utc=datetime(2026, 11, 27, 18, 5, 0, tzinfo=timezone.utc),
            calendar=us_cal,
        )

    # US valuation quote at 301s never gets lunch deduction.
    obs = normalize_underlier_observation(
        code="US.NVDA",
        market="US",
        snapshot_row={
            "code": "US.NVDA",
            "last_price": 120.0,
            "update_time": "2026-11-02 12:00:00",
            "sec_status": "NORMAL",
            "suspension": False,
        },
        market_state_row={"code": "US.NVDA", "market_state": "AFTERNOON"},
        now_utc=now_us,
    )
    snap = {
        "symbol": "NVDA",
        "currency": "USD",
        "spot": 120.0,
        "quote_time_ms": int(datetime.fromisoformat(obs.observed_at_utc).timestamp() * 1000),
        "quote_observation": obs.to_dict(),
        "snapshot_received_at_utc": "2026-11-02T17:05:00+00:00",
        "session_calendar_evidence": _hk_session_calendar(day="2026-11-02", source_observed_at_utc="2026-11-02T17:05:00+00:00"),
    }
    assert stock_valuation_quote_unavailable_reason(
        snap, int(now_us.timestamp() * 1000), expected_currency="USD"
    ) == "underlier_quote_stale"
