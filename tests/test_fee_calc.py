from __future__ import annotations

import pytest

from datetime import datetime, timezone

import pandas as pd

from domain.domain.fee_calc import (
    FUTU_HK_FEE_SCHEDULE_URL,
    FUTU_HK_TERMINAL_FEE_SCHEDULE_VERSION,
    calc_futu_hk_terminal_fee,
    estimate_futu_option_buy_fee,
    estimate_futu_option_sell_fee,
)


def _formal_metric_row(*, mode: str, currency: str, **overrides):  # type: ignore[no-untyped-def]
    market = "HK" if currency == "HKD" else "US"
    owner = "HK.00700" if market == "HK" else "US.NVDA"
    row = {
        "symbol": "0700.HK" if market == "HK" else "NVDA",
        "market": market,
        "option_type": mode,
        "expiration": "2026-06-19",
        "contract_symbol": f"{owner}-{mode}",
        "currency": currency,
        "dte": 21,
        "strike": 100.0,
        "spot": 110.0,
        "bid": 1.0,
        "ask": 1.2,
        "price_tick": 0.01,
        "implied_volatility": 0.30,
        "term_matched_rv": 0.20,
        "term_matched_rv_status": "ok",
        "underlier_observation_status": "ready",
        "option_standard_type": "STANDARD",
        "stock_owner": owner,
        "stock_type": "DRVT",
        "chain_multiplier": 100,
        "snapshot_multiplier": 100,
        "multiplier": 100,
        "opening_contract_status": "ready",
        "snapshot_received_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    row.update(overrides)
    row.setdefault("spot_observed_at_utc", row["snapshot_received_at_utc"])
    return row


def test_calc_futu_hk_option_fee_applies_minimum_commission_and_system_fee() -> None:
    from domain.domain.fee_calc import calc_futu_hk_option_fee

    # 交易金额 1 * 100 * 1 = 100，佣金 0.2 = 最低 3.0，另加平台费 15 和系统费 3
    out = calc_futu_hk_option_fee(1.0, contracts=1, multiplier=100, is_sell=True)

    assert out == 21.0


def test_calc_futu_hk_option_fee_scales_system_fee_by_contracts() -> None:
    from domain.domain.fee_calc import calc_futu_hk_option_fee

    # 交易金额 2 * 100 * 3 = 600，佣金 1.2 -> 最低 3.0，平台费 15，系统费 9
    out = calc_futu_hk_option_fee(2.0, contracts=3, multiplier=100, is_sell=False)

    assert out == 27.0


def test_calc_futu_hk_option_fee_waives_tariff_at_exact_one_cent() -> None:
    from domain.domain.fee_calc import calc_futu_hk_option_fee

    out = calc_futu_hk_option_fee(0.01, contracts=3, multiplier=100, is_sell=True)

    assert out == 18.0


def test_calc_futu_us_option_fee_uses_standard_commission_and_sell_regulatory_fees() -> None:
    from domain.domain.fee_calc import calc_futu_us_option_fee

    out = calc_futu_us_option_fee(0.5, contracts=2, multiplier=100, is_sell=True)

    assert round(out, 6) == round(1.99 + 0.6 + 0.026 + 0.04 + 0.36 + 0.0006 + 0.01 + 0.01, 6)


def test_calc_futu_us_option_fee_uses_low_premium_tier_and_buy_has_no_sell_only_fees() -> None:
    from domain.domain.fee_calc import calc_futu_us_option_fee

    out = calc_futu_us_option_fee(0.05, contracts=1, multiplier=100, is_sell=False)

    assert round(out, 6) == round(1.99 + 0.3 + 0.013 + 0.02 + 0.18 + 0.0003, 6)


def test_calc_futu_us_option_fee_caps_occ_fee_per_order() -> None:
    from domain.domain.fee_calc import calc_futu_us_option_fee

    out = calc_futu_us_option_fee(1.0, contracts=3000, multiplier=100, is_sell=False)

    assert out == round(1950.0 + 900.0 + 39.0 + 55.0 + 540.0 + 0.9, 6)


def test_calc_futu_option_fee_requires_positive_multiplier() -> None:
    from domain.domain.fee_calc import calc_futu_option_fee

    with pytest.raises(ValueError) as _caught:
        calc_futu_option_fee("USD", 1.0, contracts=1, multiplier=0, is_sell=True)
    exc = _caught.value
    assert "multiplier" in str(exc)


def test_calc_futu_option_fee_uses_shared_currency_aliases() -> None:
    from domain.domain.fee_calc import calc_futu_option_fee

    out = calc_futu_option_fee("港币", 1.0, contracts=1, multiplier=100, is_sell=True)

    assert out == 21.0


def test_calc_futu_option_fee_rejects_missing_or_unsupported_currency() -> None:
    from domain.domain.fee_calc import calc_futu_option_fee

    for currency in (None, "", "CNY", "EUR"):
        with pytest.raises(ValueError) as _caught:
            calc_futu_option_fee(currency, 1.0, contracts=1, multiplier=100, is_sell=True)
        exc = _caught.value
        assert "USD or HKD" in str(exc)


@pytest.mark.parametrize(("currency", "price", "contracts", "multiplier", "amount", "basis", "url"), [
    ("USD", 1.0, 1, 100, 2.8233, "futu_us_candidate_upper_bound_2026-08-06", "https://www.futuhk.com/en/support/topic2_283"),
    ("USD", 1.0, 3, 100, 4.4499, "futu_us_candidate_upper_bound_2026-08-06", "https://www.futuhk.com/en/support/topic2_283"),
    ("USD", 0.05, 20, 10, 19.3418, "futu_us_candidate_upper_bound_2026-08-06", "https://www.futuhk.com/en/support/topic2_283"),
    ("HKD", 1.0, 1, 100, 21.0, "futu_hk_tier1_upper_bound_2026-07-22", "https://www.futuhk.com/en/support/topic2_335"),
    ("HKD", 2.0, 3, 500, 30.0, "futu_hk_tier1_upper_bound_2026-07-22", "https://www.futuhk.com/en/support/topic2_335"),
    ("HKD", 0.01, 3, 500, 18.0, "futu_hk_tier1_upper_bound_2026-07-22", "https://www.futuhk.com/en/support/topic2_335"),
])
def test_candidate_sell_facade_preserves_existing_amounts_and_provenance(currency, price, contracts, multiplier, amount, basis, url):
    out = estimate_futu_option_sell_fee(currency, price, contracts=contracts, multiplier=multiplier)
    assert out.to_dict() == {
        "amount": amount,
        "currency": currency,
        "fee_schedule_version": "futu_option_sell_fee.v1",
        "fee_basis": basis,
        "fee_schedule_url": url,
    }


@pytest.mark.parametrize(("price", "contracts", "multiplier", "expected"), [
    (1.0, 1, 100, 2.8033),
    (1.0, 3, 100, 4.4299),
    (0.05, 20, 10, 19.266),
    (1.0, 3000, 100, 4384.9),
], ids=['1.0-1-100-2.8033', '1.0-3-100-4.4299', '0.05-20-10-19.266', '1.0-3000-100-4384.9'])
def test_candidate_buy_uses_canonical_us_fees_and_conservative_platform_bound(price, contracts, multiplier, expected):
    out = estimate_futu_option_buy_fee("USD", price, contracts=contracts, multiplier=multiplier)
    assert out.to_dict() == {
        "amount": expected,
        "currency": "USD",
        "fee_schedule_version": "futu_option_buy_fee.v1",
        "fee_basis": "futu_us_candidate_upper_bound_2026-08-06",
        "fee_schedule_url": "https://www.futuhk.com/en/support/topic2_283",
    }
    sell = estimate_futu_option_sell_fee("USD", price, contracts=contracts, multiplier=multiplier)
    # The candidate platform assumption is identical on both sides; only the
    # canonical SEC and TAF sell charges account for this difference.
    sell_only_fees = max(price * contracts * multiplier * 0.0000206, 0.01) + max(0.00329 * contracts, 0.01)
    assert sell.amount - out.amount == pytest.approx(sell_only_fees, abs=1e-6)


@pytest.mark.parametrize("estimate", [estimate_futu_option_buy_fee, estimate_futu_option_sell_fee])
def test_candidate_actual_q_is_not_one_contract_fee_times_q(estimate):
    single_us = estimate("USD", 1, contracts=1, multiplier=100).amount
    triple_us = estimate("USD", 1, contracts=3, multiplier=100).amount
    assert triple_us < single_us * 3
    assert triple_us == pytest.approx(4.4299 if estimate is estimate_futu_option_buy_fee else 4.4499)
    # HK's platform fee is per order, while the tariff is per contract.
    assert estimate("HKD", 1, contracts=3, multiplier=100).amount == 27
    assert estimate("HKD", 1, contracts=1, multiplier=100).amount * 3 == 63


@pytest.mark.parametrize(("price", "contracts", "multiplier", "expected"), [
    (1.0, 1, 100, 21.0),
    (2.0, 3, 100, 27.0),
    (2.0, 3, 500, 30.0),
    (0.01, 3, 500, 18.0),
    (0.010001, 3, 500, 27.0),
])
def test_candidate_buy_retains_hk_commission_tier_tariff_and_provenance(price, contracts, multiplier, expected):
    out = estimate_futu_option_buy_fee("港币", price, contracts=contracts, multiplier=multiplier)
    sell = estimate_futu_option_sell_fee("HKD", price, contracts=contracts, multiplier=multiplier)
    assert out.amount == expected == sell.amount
    assert out.currency == "HKD"
    assert out.fee_basis == sell.fee_basis == "futu_hk_tier1_upper_bound_2026-07-22"
    assert out.fee_schedule_url == sell.fee_schedule_url == FUTU_HK_FEE_SCHEDULE_URL
    assert out.fee_schedule_version == "futu_option_buy_fee.v1"


@pytest.mark.parametrize(('estimate', 'contracts', 'multiplier'), [
    pytest.param(estimate_futu_option_sell_fee, 0, 100, id='0-100-estimate_futu_option_sell_fee'),
    pytest.param(estimate_futu_option_buy_fee, 1.5, 100, id='1.5-100-estimate_futu_option_buy_fee'),
    pytest.param(estimate_futu_option_buy_fee, True, 100, id='True-100-estimate_futu_option_buy_fee'),
    pytest.param(estimate_futu_option_sell_fee, True, 100, id='True-100-estimate_futu_option_sell_fee'),
    pytest.param(estimate_futu_option_buy_fee, 1, 0, id='1-0-estimate_futu_option_buy_fee'),
    pytest.param(estimate_futu_option_buy_fee, 1, None, id='1-None-estimate_futu_option_buy_fee'),
    pytest.param(estimate_futu_option_buy_fee, 1, 1.5, id='1-1.5-estimate_futu_option_buy_fee'),
])
def test_candidate_fee_requires_actual_integral_quantity_and_observed_multiplier(estimate, contracts, multiplier):
    with pytest.raises((ValueError, TypeError)):
        estimate("USD", 1, contracts=contracts, multiplier=multiplier)


def test_candidate_buy_requires_multiplier_and_supported_currency():
    with pytest.raises(TypeError):
        estimate_futu_option_buy_fee("USD", 1, contracts=1)
    for currency in (None, "", "CNY", "EUR"):
        with pytest.raises(ValueError, match="USD or HKD"):
            estimate_futu_option_buy_fee(currency, 1, contracts=1, multiplier=100)


def test_calc_futu_us_stock_fee_includes_sell_only_regulatory_fees() -> None:
    from domain.domain.fee_calc import calc_futu_us_stock_fee

    sell = calc_futu_us_stock_fee(105.0, shares=100, is_sell=True)
    buy = calc_futu_us_stock_fee(105.0, shares=100, is_sell=False)

    assert sell == 2.5261
    assert buy == 2.2903


def test_calc_futu_hk_stock_fee_rounds_stamp_duty_up() -> None:
    from domain.domain.fee_calc import calc_futu_hk_stock_fee

    out = calc_futu_hk_stock_fee(10.01, shares=100, is_sell=True)

    assert out == round(3.0 + 15.0 + 1001 * 0.000042 + 2.0 + 1001 * 0.0000565 + 1001 * 0.000027 + 1001 * 0.0000015, 6)


def test_broker_trade_normalization_does_not_admit_raw_fee_components_as_actual() -> None:
    from types import SimpleNamespace

    from src.application.ledger.writer import _trade_event_from_normalized_deal

    event = _trade_event_from_normalized_deal(
        SimpleNamespace(
            broker="富途",
            futu_account_id="1",
            internal_account="lx",
            deal_id="deal-fee-1",
            order_id="order-fee-1",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=100.0,
            multiplier=100,
            multiplier_source="payload",
            expiration_ymd="2026-06-19",
            currency="USD",
            trade_time_ms=1_780_000_000_000,
            raw_payload={"commission": 1.99, "platform_fee": 0.3},
        )
    )

    assert event.fees == 0
    assert "fee_provenance" not in event.raw_payload


def test_sell_put_compute_metrics_uses_full_fee_formula() -> None:
    from datetime import datetime, timezone
    from src.application.scan_sell_put import compute_metrics

    row = pd.Series(
        _formal_metric_row(
            mode="put", currency="USD", bid=0.49, ask=0.51, strike=90.0, spot=100.0, dte=14,
            snapshot_received_at_utc="2026-04-01T14:59:00Z",
        )
    )

    out = compute_metrics(row, now_utc=datetime(2026, 4, 1, 15, 0, tzinfo=timezone.utc))

    assert out is not None
    assert round(out["futu_fee"], 6) == round(1.99 + 0.6 + 0.013 + 0.02 + 0.18 + 0.0003 + 0.01 + 0.01, 6)
    assert round(out["net_income"], 6) == round(50.0 - out["futu_fee"], 6)


def test_sell_call_compute_metrics_uses_full_fee_formula() -> None:
    from src.application.scan_sell_call import compute_metrics

    row = pd.Series(
        _formal_metric_row(
            mode="call", currency="HKD", bid=7.9, ask=8.1, strike=480.0, spot=500.0, dte=21
        )
    )

    out = compute_metrics(row, avg_cost=430.0)

    assert out is not None
    assert out["futu_fee"] == 21.0
    assert out["net_income"] == 779.0
    assert round(out["annualized_net_premium_return"], 6) == round((779.0 / (500.0 * 100)) * (365 / 21), 6)
    assert round(out["if_exercised_total_return"], 6) == round((((480.0 - 430.0) * 100) + 779.0) / (430.0 * 100), 6)


_STANDARD_FIXED_PLAN = {
    "commission_free": False,
    "platform_fee": 15.0,
    "fee_plan_ref": "futu_hk_standard_fixed",
}
_COMMISSION_FREE_PLAN = {
    "commission_free": True,
    "platform_fee": 15.0,
    "fee_plan_ref": "futu_hk_commission_free",
}
_TERMINAL_RESULT_KEYS = {
    "kind",
    "currency",
    "source",
    "schedule_version",
    "complete",
    "basis",
    "amount",
    "reason",
    "fee_plan_ref",
    "missing_plan_facts",
    "components",
    "estimated_components",
    "estimated_amount",
    "estimated_basis",
}


def _assert_terminal_result_contract(out: dict) -> None:
    assert set(out) == _TERMINAL_RESULT_KEYS
    if out["amount"] is not None:
        assert out["amount"] == round(sum(out["components"].values()), 6)
    if out["estimated_amount"] is not None:
        assert out["estimated_amount"] == round(sum(out["estimated_components"].values()), 6)


def _terminal(
    kind: str = "assignment",
    *,
    order_price: float | None = 450.0,
    shares: int = 100,
    contracts: int = 1,
    account_fee_plan: dict | None = _STANDARD_FIXED_PLAN,
) -> dict:
    return calc_futu_hk_terminal_fee(
        kind,
        order_price=order_price,
        shares=shares,
        contracts=contracts,
        account_fee_plan=account_fee_plan,
    )


def test_hk_terminal_assignment_standard_fixed_plan_hand_computed() -> None:
    out = _terminal()

    assert out["complete"] is True
    assert out["basis"] == "estimated"
    assert out["amount"] == 79.215
    assert out["components"]["exercise_fee"] == 0.0
    assert out["source"] == FUTU_HK_FEE_SCHEDULE_URL
    assert out["schedule_version"] == FUTU_HK_TERMINAL_FEE_SCHEDULE_VERSION
    assert out["fee_plan_ref"] == "futu_hk_standard_fixed"
    assert out["estimated_amount"] == 79.215
    _assert_terminal_result_contract(out)


def test_hk_terminal_exercise_adds_two_hkd_per_contract() -> None:
    out = _terminal("exercise")

    assert out["complete"] is True
    assert out["amount"] == 81.215
    assert out["components"]["exercise_fee"] == 2.0
    _assert_terminal_result_contract(out)


def test_hk_terminal_expired_worthless_is_zero() -> None:
    out = _terminal("expired_worthless", order_price=None, shares=0)

    assert out["complete"] is True
    assert out["basis"] == "estimated"
    assert out["amount"] == 0.0
    assert out["estimated_amount"] == 0.0
    assert out["fee_plan_ref"] is None
    _assert_terminal_result_contract(out)


def test_hk_terminal_assignment_commission_free_plan_zeroes_commission() -> None:
    out = _terminal(account_fee_plan=_COMMISSION_FREE_PLAN)

    assert out["complete"] is True
    # Standard fixed total 79.215 includes 13.5 commission; commission-free drops it.
    assert out["amount"] == round(79.215 - 13.5, 6)
    assert out["fee_plan_ref"] == "futu_hk_commission_free"
    # Audit estimate keeps the standard fixed non-commission-free number.
    assert out["estimated_amount"] == 79.215
    _assert_terminal_result_contract(out)


def test_hk_terminal_missing_plan_facts_fail_closed_but_keep_estimate() -> None:
    for plan in (
        None,
        {},
        {"commission_free": False, "platform_fee": 15.0},
        {"commission_free": False, "fee_plan_ref": "x"},
        {"platform_fee": 15.0, "fee_plan_ref": "x"},
    ):
        out = _terminal(account_fee_plan=plan)
        assert out["complete"] is False
        assert out["basis"] == "missing"
        assert out["amount"] is None
        assert out["reason"] == "hk_account_fee_plan_missing"
        assert out["estimated_amount"] == 79.215
        assert out["missing_plan_facts"]
        _assert_terminal_result_contract(out)


def test_hk_terminal_rejects_lossy_or_nonfinite_economic_inputs() -> None:
    for field, value in (
        ("order_price", True),
        ("order_price", float("nan")),
        ("order_price", float("inf")),
        ("order_price", 1e308),
        ("shares", True),
        ("shares", 100.5),
        ("shares", float("inf")),
        ("contracts", True),
        ("contracts", 1.5),
        ("contracts", -1),
    ):
        inputs = {"order_price": 450.0, "shares": 100, "contracts": 1}
        inputs[field] = value
        out = _terminal(**inputs)
        assert out["complete"] is False
        assert out["reason"] == "stock_fee_inputs_incomplete"
        assert out["amount"] is None
        assert out["estimated_amount"] is None
        _assert_terminal_result_contract(out)


def test_hk_terminal_rejects_invalid_plan_fact_types() -> None:
    for plan in (
        {"commission_free": 1, "platform_fee": 15.0, "fee_plan_ref": "x"},
        {"commission_free": False, "platform_fee": "15", "fee_plan_ref": "x"},
        {"commission_free": False, "platform_fee": float("inf"), "fee_plan_ref": "x"},
        {"commission_free": False, "platform_fee": 15.0, "fee_plan_ref": 1},
    ):
        out = _terminal(account_fee_plan=plan)
        assert out["complete"] is False
        assert out["reason"] == "hk_account_fee_plan_missing"
        assert out["amount"] is None
        assert out["estimated_amount"] == 79.215
        _assert_terminal_result_contract(out)


def test_hk_terminal_rejects_unknown_kind() -> None:
    try:
        _terminal("sale", order_price=1.0, shares=1)
    except ValueError:
        return
    raise AssertionError("expected ValueError for unsupported terminal kind")


@pytest.mark.parametrize(('currency', 'raw'), [
    pytest.param("USD", True, id='True-USD'),
    pytest.param("USD", "100.00000000000000001", id='100.00000000000000001-USD'),
    pytest.param("USD", float("inf"), id='inf-USD'),
])
def test_option_fee_validates_original_multiplier(currency, raw):
    from domain.domain.fee_calc import calc_futu_option_fee

    with pytest.raises(ValueError, match="multiplier"):
        calc_futu_option_fee(currency, 1, multiplier=raw)


def test_all_option_fee_entry_points_require_explicit_multiplier():
    from domain.domain.fee_calc import calc_futu_option_fee, calc_futu_us_option_fee, calc_futu_hk_option_fee

    for fn, args in [(calc_futu_option_fee, ("USD", 1)), (calc_futu_us_option_fee, (1,)), (calc_futu_hk_option_fee, (1,))]:
        with pytest.raises(TypeError, match="multiplier"):
            fn(*args)
