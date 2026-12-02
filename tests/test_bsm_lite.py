from __future__ import annotations

import math

import pytest

from domain.domain.bsm_lite import (
    BSM_MODEL_NAME,
    BsmImpliedVolError,
    bsm_greeks,
    bsm_implied_vol,
    bsm_price,
)


def test_bsm_reference_test_vectors_and_put_call_parity() -> None:
    # TV-1: ATM 1-year Call/Put with r=5%, q=0%, sigma=20%
    c1 = bsm_price(spot=100.0, strike=100.0, t_years=1.0, rate=0.05, dividend_yield=0.0, sigma=0.20, option_type="call")
    p1 = bsm_price(spot=100.0, strike=100.0, t_years=1.0, rate=0.05, dividend_yield=0.0, sigma=0.20, option_type="put")
    assert c1 == pytest.approx(10.45058357, rel=1e-6)
    assert p1 == pytest.approx(5.57352602, rel=1e-6)
    # Put-Call parity: C - P == S*exp(-qT) - K*exp(-rT)
    assert (c1 - p1) == pytest.approx(100.0 - 100.0 * math.exp(-0.05), rel=1e-9)

    # TV-2: Dividend-paying Call/Put (q=2%, r=4%, T=0.5, sigma=30%, S=120, K=110)
    c2 = bsm_price(spot=120.0, strike=110.0, t_years=0.5, rate=0.04, dividend_yield=0.02, sigma=0.30, option_type="call")
    p2 = bsm_price(spot=120.0, strike=110.0, t_years=0.5, rate=0.04, dividend_yield=0.02, sigma=0.30, option_type="put")
    assert (c2 - p2) == pytest.approx(
        120.0 * math.exp(-0.02 * 0.5) - 110.0 * math.exp(-0.04 * 0.5),
        rel=1e-9,
    )

    # TV-3: Analytical Greeks finite-difference verification
    g = bsm_greeks(spot=100.0, strike=100.0, t_years=0.25, rate=0.045, dividend_yield=0.01, sigma=0.35, option_type="put")
    assert g.pricing_model == BSM_MODEL_NAME
    eps = 1e-4
    p_up = bsm_price(spot=100.0 + eps, strike=100.0, t_years=0.25, rate=0.045, dividend_yield=0.01, sigma=0.35, option_type="put")
    p_dn = bsm_price(spot=100.0 - eps, strike=100.0, t_years=0.25, rate=0.045, dividend_yield=0.01, sigma=0.35, option_type="put")
    assert g.delta == pytest.approx((p_up - p_dn) / (2.0 * eps), rel=1e-4)
    assert g.gamma == pytest.approx((p_up - 2.0 * g.price + p_dn) / (eps * eps), rel=1e-3)


def test_bsm_degenerate_sigma_zero_uses_discounted_deterministic_payoff() -> None:
    # RR-03: t_years > 0 and sigma == 0 MUST use discounted payoff, NOT undiscounted max(0, S-K)
    s, k, t, r, q = 100.0, 100.0, 1.0, 0.05, 0.0
    call_zero_vol = bsm_price(spot=s, strike=k, t_years=t, rate=r, dividend_yield=q, sigma=0.0, option_type="call")
    expected_call = max(0.0, s * math.exp(-q * t) - k * math.exp(-r * t))
    assert call_zero_vol == pytest.approx(expected_call, rel=1e-12)
    assert call_zero_vol > 4.8  # ~4.877, NOT 0.0

    put_zero_vol = bsm_price(spot=80.0, strike=100.0, t_years=1.0, rate=0.05, dividend_yield=0.0, sigma=0.0, option_type="put")
    expected_put = max(0.0, 100.0 * math.exp(-0.05) - 80.0)
    assert put_zero_vol == pytest.approx(expected_put, rel=1e-12)

    # t_years == 0 returns exact terminal intrinsic
    assert bsm_price(spot=105.0, strike=100.0, t_years=0.0, rate=0.05, sigma=0.30, option_type="call") == 5.0
    assert bsm_price(spot=95.0, strike=100.0, t_years=0.0, rate=0.05, sigma=0.30, option_type="put") == 5.0


def test_bsm_rejects_negative_time_or_vol_and_iv_inverts_with_r26_errors() -> None:
    with pytest.raises(ValueError):
        bsm_price(spot=100.0, strike=100.0, t_years=-0.1, sigma=0.2, option_type="call")
    with pytest.raises(ValueError):
        bsm_price(spot=100.0, strike=100.0, t_years=0.5, sigma=-0.2, option_type="put")

    # Round-trip IV inversion
    px = bsm_price(spot=100.0, strike=95.0, t_years=0.25, rate=0.04, dividend_yield=0.0, sigma=0.42, option_type="put")
    iv = bsm_implied_vol(market_price=px, spot=100.0, strike=95.0, t_years=0.25, rate=0.04, dividend_yield=0.0, option_type="put")
    assert iv == pytest.approx(0.42, abs=1e-5)

    # Below European discounted lower bound -> explicit R-26 error code
    with pytest.raises(BsmImpliedVolError) as exc_low:
        bsm_implied_vol(market_price=10.0, spot=50.0, strike=100.0, t_years=1.0, rate=0.05, dividend_yield=0.0, option_type="put")
    assert exc_low.value.code == "below_european_lower_bound"

    # Above upper bound -> explicit R-26 error code
    with pytest.raises(BsmImpliedVolError) as exc_hi:
        bsm_implied_vol(market_price=105.0, spot=100.0, strike=100.0, t_years=1.0, rate=0.05, dividend_yield=0.0, option_type="call")
    assert exc_hi.value.code == "above_upper_bound"
