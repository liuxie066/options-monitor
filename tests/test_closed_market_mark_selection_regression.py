"""Closed-market identity and candidate selection through the domain owner."""

from copy import deepcopy
from decimal import Decimal

import pytest

from domain.domain.performance.strategy_evaluation import eligible_stock_marks
from tests.test_closed_market_valuation import market, ms


AT = ms("2026-10-24T07:56:00Z")




@pytest.mark.parametrize("contract", [
    "HK.ABCD", "HK.ABCD261230X390000", "HK.ABCD261230P390000tail",
    "HK.ABCD261230P390000\ninvalid", "ZZ.ABCD261230P390000",
    "US.ABCD261230P390000",
])
def test_invalid_or_uncovered_option_market_is_rejected(contract):
    raw = market()
    raw["options"][0]["contract_id"] = contract
    with pytest.raises(ValueError):
        eligible_stock_marks(market=raw, at_ms=AT)


def test_us_option_uses_its_own_close_calendar():
    raw = market()
    observed = ms("2026-10-23T19:56:00Z")
    raw["stocks"][0].update(symbol="US.ABCD", currency="USD")
    raw["options"][0].update(contract_id="US.ABCD261230P390000", currency="USD")
    for kind in ("stocks", "options"):
        raw[kind][0].update(available_at_ms=observed, valid_until_ms=observed + 300_000)
    carry = raw["closed_market_carry"]
    carry["observation_at_ms"] = observed
    carry["calendars"]["US"] = carry["calendars"].pop("HK")
    stock_marks = eligible_stock_marks(market=raw, at_ms=ms("2026-10-24T19:56:00Z"))
    assert stock_marks[0]["price"] == Decimal("400")


def test_unsupported_contract_market_is_rejected_even_with_calendar():
    raw = market()
    raw["options"][0]["contract_id"] = "ZZ.ABCD261230P390000"
    raw["closed_market_carry"]["calendars"]["ZZ"] = raw["closed_market_carry"]["calendars"]["HK"]
    with pytest.raises(ValueError, match="calendar missing for asset"):
        eligible_stock_marks(market=raw, at_ms=AT)


@pytest.mark.parametrize(('kind', 'offset', 'reverse', 'approximate'), [
    pytest.param("stocks", 1, False, False, id='False-False-1-stocks'),
    pytest.param("options", 1, False, False, id='False-False-1-options'),
])
def test_ineligible_history_does_not_poison_eligible_close(kind, offset, reverse, approximate):
    raw = market()
    valid = raw[kind][0]
    if not approximate:
        valid.pop("time_basis")
        valid["effective_at_ms"] = valid["available_at_ms"]
    ineligible = deepcopy(valid)
    ineligible["available_at_ms"] += offset
    ineligible["valid_until_ms"] += offset
    if not approximate:
        ineligible["effective_at_ms"] += offset
    ineligible.update({"price": "999"} if kind == "stocks" else {"bid": "98", "ask": "100"})
    raw[kind] = [valid, ineligible] if reverse else [ineligible, valid]
    before = deepcopy(raw)
    stock_marks = eligible_stock_marks(market=raw, at_ms=AT)
    assert stock_marks[0]["price"] == Decimal("400")
    assert stock_marks[0]["available_at_ms"] == raw["closed_market_carry"]["observation_at_ms"]
    assert raw == before




@pytest.mark.parametrize("kind", ["stocks"])
def test_eligible_quote_cannot_cover_another_currency(kind):
    raw = market()
    stale = deepcopy(raw[kind][0])
    stale.update(currency="USD", available_at_ms=stale["available_at_ms"] - 360_000,
                 valid_until_ms=stale["valid_until_ms"] - 360_000)
    raw[kind].append(stale)
    with pytest.raises(ValueError, match="original mark was not eligible"):
        eligible_stock_marks(market=raw, at_ms=AT)


@pytest.mark.parametrize(('kind', 'offset'), [
    pytest.param("stocks", 0, id='0-stocks'),
    pytest.param("options", 1, id='1-options'),
])
def test_conflicting_prices_are_rejected_even_outside_observation(kind, offset):
    raw = market()
    first = deepcopy(raw[kind][0])
    first["available_at_ms"] += offset
    first["valid_until_ms"] += offset
    conflict = deepcopy(first)
    conflict.update({"price": "999"} if kind == "stocks" else {"bid": "98", "ask": "100"})
    raw[kind].extend([first, conflict])
    with pytest.raises(ValueError, match=f"conflicting {kind} mark"):
        eligible_stock_marks(market=raw, at_ms=AT)


@pytest.mark.parametrize(('kind', 'reverse'), [
    pytest.param("stocks", True, id='True-stocks'),
])
def test_latest_eligible_original_wins_with_inclusive_expiry(kind, reverse):
    raw = market()
    newest = raw[kind][0]
    older = deepcopy(newest)
    older["available_at_ms"] -= 300_000
    older["valid_until_ms"] -= 300_000
    older.update({"price": "999"} if kind == "stocks" else {"bid": "98", "ask": "100"})
    raw[kind] = [newest, older] if reverse else [older, newest]
    stock_marks = eligible_stock_marks(market=raw, at_ms=AT)
    assert stock_marks[0]["price"] == Decimal("400")
