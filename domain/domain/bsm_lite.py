"""Pure stdlib European Black-Scholes-Merton reference calculator for stress testing & Greeks diagnostics.

STRICT BOUNDARY:
- Reference / stress / diagnostic use ONLY.
- MUST NEVER replace OpenD market bid/ask/mid/IV/Delta in candidate opening,
  combo yield pricing, close-advice economics, fee calculation, or ledger accounting.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any

BSM_MODEL_NAME = "european_bsm_reference"
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)
_SQRT_2 = math.sqrt(2.0)


class BsmImpliedVolError(ValueError):
    """Explicit fail-closed error for BSM implied volatility inversion (R-26)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)


@dataclass(frozen=True)
class BsmGreeks:
    price: float
    delta: float
    gamma: float
    vega: float
    vega_per_1pct: float
    theta_annual: float
    theta_per_day: float
    rho: float
    pricing_model: str = BSM_MODEL_NAME
    rate: float = 0.0
    dividend_yield: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def _validate_inputs(
    *,
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    dividend_yield: float,
    sigma: float,
    option_type: str,
) -> tuple[float, float, float, float, float, float, str]:
    opt = str(option_type or "").strip().lower()
    if opt not in {"call", "put"}:
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
    s = float(spot)
    k = float(strike)
    t = float(t_years)
    r = float(rate)
    q = float(dividend_yield)
    vol = float(sigma)
    if not all(math.isfinite(v) for v in (s, k, t, r, q, vol)):
        raise ValueError("BSM inputs must be finite real numbers")
    if s <= 0.0 or k <= 0.0:
        raise ValueError("spot and strike must be strictly positive")
    if t < 0.0:
        raise ValueError("t_years must be non-negative")
    if vol < 0.0:
        raise ValueError("sigma must be non-negative")
    return s, k, t, r, q, vol, opt


def _price_from_cdfs(s_df_q: float, k_df_r: float, n1: float, n2: float, *, is_call: bool) -> float:
    return max(0.0, s_df_q * n1 - k_df_r * n2 if is_call else k_df_r * n2 - s_df_q * n1)


def _bsm_d1(log_moneyness: float, rate_spread: float, vol: float, t: float, vol_sqrt_t: float) -> float:
    return (log_moneyness + (rate_spread + 0.5 * vol * vol) * t) / vol_sqrt_t


def _price_at_d1(s_df_q: float, k_df_r: float, d1: float, vol_sqrt_t: float, *, is_call: bool) -> float:
    d2 = d1 - vol_sqrt_t
    n1, n2 = (_norm_cdf(d1), _norm_cdf(d2)) if is_call else (_norm_cdf(-d1), _norm_cdf(-d2))
    return _price_from_cdfs(s_df_q, k_df_r, n1, n2, is_call=is_call)


def _price_grid(
    *, spot: float, strike: float, t_years: float, rate: float, dividend_yield: float,
    sigma: float, option_type: str, shocked_spots: tuple[float, ...], shocked_vols: tuple[float, ...],
) -> tuple[float, list[list[float]]]:
    """Price the base and a stress grid with one set of maturity terms."""
    s, k, t, r, q, vol, opt = _validate_inputs(
        spot=spot, strike=strike, t_years=t_years, rate=rate, dividend_yield=dividend_yield,
        sigma=sigma, option_type=option_type,
    )
    if not all(math.isfinite(value) for value in (*shocked_spots, *shocked_vols)):
        raise ValueError("BSM inputs must be finite real numbers")
    is_call = opt == "call"
    df_q = math.exp(-q * t)
    k_df_r = k * math.exp(-r * t)
    sqrt_t = math.sqrt(t)
    rate_spread = r - q

    def spot_prices(price_spot: float, vols: tuple[float, ...]) -> list[float]:
        if not vols:
            return []
        if t == 0.0:
            payoff = max(0.0, price_spot - k if is_call else k - price_spot)
            return [payoff] * len(vols)
        s_df_q = price_spot * df_q
        log_moneyness = math.log(price_spot / k) if any(vols) else 0.0
        prices = []
        for price_vol in vols:
            if price_vol == 0.0:
                prices.append(max(0.0, s_df_q - k_df_r if is_call else k_df_r - s_df_q))
                continue
            vol_sqrt_t = price_vol * sqrt_t
            d1 = _bsm_d1(log_moneyness, rate_spread, price_vol, t, vol_sqrt_t)
            prices.append(_price_at_d1(s_df_q, k_df_r, d1, vol_sqrt_t, is_call=is_call))
        return prices

    return spot_prices(s, (vol,))[0], [spot_prices(price_spot, shocked_vols) for price_spot in shocked_spots]


def bsm_price(
    *,
    spot: float,
    strike: float,
    t_years: float,
    rate: float = 0.0,
    dividend_yield: float = 0.0,
    sigma: float,
    option_type: str,
) -> float:
    """Compute European Black-Scholes-Merton price.

    Degenerate branches:
    - ``t_years == 0``: exact terminal intrinsic payoff ``max(0, S - K)`` / ``max(0, K - S)``.
    - ``t_years > 0`` and ``sigma == 0``: discounted deterministic payoff
      ``max(0, S*exp(-qT) - K*exp(-rT))`` (call) / ``max(0, K*exp(-rT) - S*exp(-qT))`` (put).
    """

    s, k, t, r, q, vol, opt = _validate_inputs(
        spot=spot,
        strike=strike,
        t_years=t_years,
        rate=rate,
        dividend_yield=dividend_yield,
        sigma=sigma,
        option_type=option_type,
    )
    if t == 0.0:
        return max(0.0, s - k) if opt == "call" else max(0.0, k - s)

    df_q = math.exp(-q * t)
    df_r = math.exp(-r * t)
    if vol == 0.0:
        fwd_diff = s * df_q - k * df_r
        return max(0.0, fwd_diff) if opt == "call" else max(0.0, -fwd_diff)

    vol_sqrt_t = vol * math.sqrt(t)
    d1 = _bsm_d1(math.log(s / k), r - q, vol, t, vol_sqrt_t)
    return _price_at_d1(s * df_q, k * df_r, d1, vol_sqrt_t, is_call=opt == "call")


def bsm_greeks(
    *,
    spot: float,
    strike: float,
    t_years: float,
    rate: float = 0.0,
    dividend_yield: float = 0.0,
    sigma: float,
    option_type: str,
) -> BsmGreeks:
    """Compute European BSM price and first/second-order analytical Greeks."""

    s, k, t, r, q, vol, opt = _validate_inputs(
        spot=spot,
        strike=strike,
        t_years=t_years,
        rate=rate,
        dividend_yield=dividend_yield,
        sigma=sigma,
        option_type=option_type,
    )
    df_q = math.exp(-q * t)
    df_r = math.exp(-r * t)
    is_call = opt == "call"
    if t == 0.0 or vol == 0.0:
        s_df_q, k_df_r = s * df_q, k * df_r
        price = max(0.0, s_df_q - k_df_r if is_call else k_df_r - s_df_q)
        fwd_itm = (s_df_q > k_df_r) if is_call else (k_df_r > s_df_q)
        delta = (df_q if opt == "call" else -df_q) if fwd_itm else 0.0
        return BsmGreeks(
            price=price,
            delta=delta,
            gamma=0.0,
            vega=0.0,
            vega_per_1pct=0.0,
            theta_annual=0.0,
            theta_per_day=0.0,
            rho=0.0,
            rate=r,
            dividend_yield=q,
        )

    sqrt_t = math.sqrt(t)
    vol_sqrt_t = vol * sqrt_t
    d1 = _bsm_d1(math.log(s / k), r - q, vol, t, vol_sqrt_t)
    d2 = d1 - vol_sqrt_t
    pdf_d1 = _norm_pdf(d1)

    gamma = (df_q * pdf_d1) / (s * vol_sqrt_t)
    vega = s * df_q * pdf_d1 * sqrt_t
    if is_call:
        n1, n2 = _norm_cdf(d1), _norm_cdf(d2)
        delta = df_q * n1
        theta_annual = (
            -(s * df_q * pdf_d1 * vol) / (2.0 * sqrt_t)
            - r * k * df_r * n2
            + q * s * df_q * n1
        )
        rho = k * t * df_r * n2
    else:
        n1, n2 = _norm_cdf(-d1), _norm_cdf(-d2)
        delta = df_q * (_norm_cdf(d1) - 1.0)
        theta_annual = (
            -(s * df_q * pdf_d1 * vol) / (2.0 * sqrt_t)
            + r * k * df_r * n2
            - q * s * df_q * n1
        )
        rho = -k * t * df_r * n2

    price = _price_from_cdfs(s * df_q, k * df_r, n1, n2, is_call=is_call)
    return BsmGreeks(
        price=price,
        delta=delta,
        gamma=gamma,
        vega=vega,
        vega_per_1pct=vega / 100.0,
        theta_annual=theta_annual,
        theta_per_day=theta_annual / 365.0,
        rho=rho,
        rate=r,
        dividend_yield=q,
    )


def bsm_implied_vol(
    *,
    market_price: float,
    spot: float,
    strike: float,
    t_years: float,
    rate: float = 0.0,
    dividend_yield: float = 0.0,
    option_type: str,
    tol: float = 1e-7,
    max_iter: int = 100,
    low: float = 1e-5,
    high: float = 5.0,
) -> float:
    """Invert European BSM implied volatility with fail-closed R-26 error codes."""

    try:
        s, k, t, r, q, _vol, opt = _validate_inputs(
            spot=spot,
            strike=strike,
            t_years=t_years,
            rate=rate,
            dividend_yield=dividend_yield,
            sigma=0.2,
            option_type=option_type,
        )
        px = float(market_price)
    except (TypeError, ValueError) as exc:
        raise BsmImpliedVolError("invalid_input", str(exc)) from exc
    if not math.isfinite(px) or px <= 0.0 or t <= 0.0:
        raise BsmImpliedVolError("invalid_input", "market_price and t_years must be strictly positive")

    df_q = math.exp(-q * t)
    df_r = math.exp(-r * t)
    lower_bound = max(0.0, s * df_q - k * df_r) if opt == "call" else max(0.0, k * df_r - s * df_q)
    upper_bound = s * df_q if opt == "call" else k * df_r
    if px < lower_bound - 1e-10:
        raise BsmImpliedVolError(
            "below_european_lower_bound",
            f"market_price {px} is below European discounted lower bound {lower_bound:.6f}",
        )
    if px > upper_bound + 1e-10:
        raise BsmImpliedVolError(
            "above_upper_bound",
            f"market_price {px} exceeds European upper bound {upper_bound:.6f}",
        )

    low_vol, high_vol = float(low), float(high)
    if not all(math.isfinite(v) for v in (low_vol, high_vol)):
        raise ValueError("BSM inputs must be finite real numbers")
    if min(low_vol, high_vol) < 0.0:
        raise ValueError("sigma must be non-negative")
    sqrt_t = math.sqrt(t)
    log_moneyness = math.log(s / k) if low_vol or high_vol else 0.0
    s_df_q, k_df_r = s * df_q, k * df_r
    is_call = opt == "call"
    rate_spread = r - q

    def price_at(vol: float) -> tuple[float, float | None]:
        if vol == 0.0:
            return lower_bound, None
        vol_sqrt_t = vol * sqrt_t
        d1 = _bsm_d1(log_moneyness, rate_spread, vol, t, vol_sqrt_t)
        return _price_at_d1(s_df_q, k_df_r, d1, vol_sqrt_t, is_call=is_call), d1

    f_lo = price_at(low_vol)[0] - px
    f_hi = price_at(high_vol)[0] - px
    if abs(f_lo) <= tol:
        return low
    if abs(f_hi) <= tol:
        return high
    if f_lo * f_hi > 0.0:
        raise BsmImpliedVolError(
            "bracket_failed",
            f"market_price {px} cannot be bracketed within sigma in [{low}, {high}]",
        )

    a, b = low, high
    sigma = min(max(0.3, a), b)
    for _ in range(max_iter):
        price, d1 = price_at(float(sigma))
        diff = price - px
        if abs(diff) <= tol:
            return sigma
        if diff > 0.0:
            b = sigma
        else:
            a = sigma
        vega = s_df_q * _norm_pdf(d1) * sqrt_t if d1 is not None else 0.0
        if vega > 1e-10:
            candidate = sigma - diff / vega
            if a < candidate < b:
                sigma = candidate
                continue
        sigma = 0.5 * (a + b)
        if abs(b - a) <= tol:
            return sigma
    raise BsmImpliedVolError("convergence_failed", "BSM implied volatility solver did not converge")


__all__ = [
    "BSM_MODEL_NAME",
    "BsmGreeks",
    "BsmImpliedVolError",
    "bsm_greeks",
    "bsm_implied_vol",
    "bsm_price",
]
