"""Pure domain OHLC realized volatility estimators (Parkinson, Yang-Zhang) and 20d RV volatility cone.

Coverage stratification for the rolling 20-day RV cone (RR-04):
- ``cone_sample_count < 60`` -> ``rv_cone_status = "unavailable"`` (``reason = "insufficient_cone_history"``)
- ``60 <= cone_sample_count <= 251`` -> ``rv_cone_status = "partial"`` (exposes ``rv_percentile_observed``,
  ``cone_sample_count``, ``cone_start_date``, ``cone_end_date``; ``rv_percentile_252d`` stays ``None``)
- ``cone_sample_count >= 252`` -> ``rv_cone_status = "complete"`` (uses latest 252 rolling observations;
  sets ``rv_percentile_252d`` and ``rv_percentile_observed``).
"""

from __future__ import annotations

from collections import deque
import math
from numbers import Real
from typing import Any, Iterable, Mapping

from domain.domain.time_conventions import TRADING_DAYS_PER_YEAR

VOL_CONE_WINDOW_SESSIONS = 20
VOL_CONE_MIN_PARTIAL_SAMPLES = 60
VOL_CONE_COMPLETE_SAMPLES = 252
INTRADAY_VOL_UNDERESTIMATION_RATIO = 1.30
LOW_VOL_CONE_PERCENTILE_THRESHOLD = 0.15


def _pos_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Real):
        num = float(value)
        return num if math.isfinite(num) and num > 0.0 else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) and num > 0.0 else None
    return None


def _ohlc_bar(row: Mapping[str, Any], close: float | None) -> dict[str, Any] | None:
    o = _pos_float(row.get("open"))
    h = _pos_float(row.get("high"))
    lo = _pos_float(row.get("low"))
    if close is None or o is None or h is None or lo is None:
        return None
    if h < lo or h < max(o, close) - 1e-12 or lo > min(o, close) + 1e-12:
        return None
    return {"open": o, "high": h, "low": lo, "close": close}


def _extract_valid_ohlc(rows: Iterable[Mapping[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    bars: deque[dict[str, Any]] = deque(maxlen=limit)
    for row in rows:
        if isinstance(row, Mapping) and (bar := _ohlc_bar(row, _pos_float(row.get("close")))) is not None:
            bars.append(bar)
    return list(bars)


def parkinson_rv(
    ohlc_rows: Iterable[Mapping[str, Any]],
    *,
    window: int = VOL_CONE_WINDOW_SESSIONS,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> float | None:
    """Annualized Parkinson high-low range realized volatility over the latest ``window`` bars."""

    if window < 2:
        return None
    bars = _extract_valid_ohlc(ohlc_rows, limit=window)
    return _parkinson_from_bars(bars, window, trading_days_per_year)


def _parkinson_from_bars(
    bars: list[dict[str, Any]], window: int, trading_days_per_year: float,
) -> float | None:
    if len(bars) < window:
        return None
    recent = bars[-window:]
    sq_sum = sum(math.log(bar["high"] / bar["low"]) ** 2 for bar in recent)
    var_daily = sq_sum / (4.0 * float(window) * math.log(2.0))
    if var_daily < 0.0:
        return None
    return round(math.sqrt(var_daily * float(trading_days_per_year)), 6)


def yang_zhang_rv(
    ohlc_rows: Iterable[Mapping[str, Any]],
    *,
    window: int = VOL_CONE_WINDOW_SESSIONS,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> float | None:
    """Annualized Yang-Zhang OHLC realized volatility (drift- and jump-independent)."""

    if window < 2:
        return None
    bars = _extract_valid_ohlc(ohlc_rows, limit=window + 1)
    return _yang_zhang_from_bars(bars, window, trading_days_per_year)


def _yang_zhang_from_bars(
    bars: list[dict[str, Any]], window: int, trading_days_per_year: float,
) -> float | None:
    if len(bars) < window + 1:
        return None
    recent = bars[-(window + 1):]
    overnight: list[float] = []
    open_close: list[float] = []
    rs_terms: list[float] = []
    for idx in range(1, len(recent)):
        prev_c = recent[idx - 1]["close"]
        bar = recent[idx]
        o, h, lo, c = bar["open"], bar["high"], bar["low"], bar["close"]
        overnight.append(math.log(o / prev_c))
        open_close.append(math.log(c / o))
        rs_terms.append(
            math.log(h / c) * math.log(h / o) + math.log(lo / c) * math.log(lo / o)
        )
    n = float(window)
    mean_o = sum(overnight) / n
    mean_c = sum(open_close) / n
    var_o = sum((x - mean_o) ** 2 for x in overnight) / (n - 1.0)
    var_c = sum((x - mean_c) ** 2 for x in open_close) / (n - 1.0)
    var_rs = sum(rs_terms) / n
    k = 0.34 / (1.34 + (n + 1.0) / (n - 1.0))
    var_yz = max(0.0, var_o + k * var_c + (1.0 - k) * var_rs)
    return round(math.sqrt(var_yz * float(trading_days_per_year)), 6)


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty series")
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def rolling_20d_rv_cone(
    close_rows: Iterable[Mapping[str, Any]],
    *,
    window: int = VOL_CONE_WINDOW_SESSIONS,
    complete_samples: int = VOL_CONE_COMPLETE_SAMPLES,
    min_partial_samples: int = VOL_CONE_MIN_PARTIAL_SAMPLES,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> dict[str, Any]:
    """Compute rolling 20-day close-to-close RV cone with strict coverage stratification."""

    close_limit = max(complete_samples, min_partial_samples) + max(1, window)
    valid: deque[tuple[str, float]] = deque(maxlen=close_limit if complete_samples > 0 else None)
    valid_count = 0
    for row in close_rows:
        if not isinstance(row, Mapping):
            continue
        c = _pos_float(row.get("close"))
        d = str(row.get("date") or "").strip()[:10]
        if c is not None and d:
            valid.append((d, c))
            valid_count += 1
    return _rolling_rv_cone(
        list(valid), valid_count, window=window, complete_samples=complete_samples,
        min_partial_samples=min_partial_samples, trading_days_per_year=trading_days_per_year,
    )


def _rolling_rv_cone(
    valid: list[tuple[str, float]], valid_count: int, *, window: int,
    complete_samples: int, min_partial_samples: int, trading_days_per_year: float,
) -> dict[str, Any]:
    if len(valid) < window + 1:
        return {
            "rv_cone_status": "unavailable",
            "rv_cone_reason": "insufficient_cone_history",
            "cone_sample_count": 0,
            "cone_start_date": None,
            "cone_end_date": None,
            "current_rv_20": None,
            "rv_percentile_observed": None,
            "rv_percentile_252d": None,
            "rv_cone_p15": None,
            "rv_cone_p50": None,
            "rv_cone_p85": None,
        }

    total_samples = valid_count - window
    first_sample_date = valid[window][0]
    if total_samples >= max(min_partial_samples, complete_samples) and complete_samples > 0:
        valid = valid[-(complete_samples + window):]
    returns = [math.log(valid[i][1] / valid[i - 1][1]) for i in range(1, len(valid))]
    ann_factor = math.sqrt(float(trading_days_per_year))

    def exact_volatility(start: int) -> float:
        chunk = returns[start:start + window]
        mean = sum(chunk) / float(window)
        variance = sum((value - mean) ** 2 for value in chunk) / float(window - 1)
        return math.sqrt(max(0.0, variance)) * ann_factor

    current = exact_volatility(len(returns) - window)
    if total_samples < min_partial_samples:
        return {
            "rv_cone_status": "unavailable",
            "rv_cone_reason": "insufficient_cone_history",
            "cone_sample_count": total_samples,
            "cone_start_date": first_sample_date,
            "cone_end_date": valid[-1][0],
            "current_rv_20": round(current, 6),
            "rv_percentile_observed": None,
            "rv_percentile_252d": None,
            "rv_cone_p15": None,
            "rv_cone_p50": None,
            "rv_cone_p85": None,
        }

    status = "complete" if total_samples >= complete_samples else "partial"
    rolling_count = len(returns) - window + 1
    # Center the returns before computing sliding first and second moments.
    # The final observation and any near-tie that affects rank use the original two-pass calculation.
    center = returns[-1]
    centered = [value - center for value in returns]
    squares = [value * value for value in centered]
    sum_r = math.fsum(centered[:window])
    sum_r2 = math.fsum(squares[:window])
    max_square = max(squares)
    variance_error = max_square * math.ulp(1.0) * (window + len(returns)) * 16 / (window - 1)
    # Convert an absolute variance error bound to a bound in volatility units.
    vol_error = math.sqrt(variance_error) * ann_factor
    if max_square == 0.0:
        values = [current] * rolling_count
    else:
        values = []
        for start in range(rolling_count):
            if start:
                end = start + window - 1
                sum_r += centered[end] - centered[start - 1]
                sum_r2 += squares[end] - squares[start - 1]
            variance = (sum_r2 - sum_r * sum_r / window) / (window - 1)
            values.append(math.sqrt(max(0.0, variance)) * ann_factor)

        # Resolve near ties with the old summation so percentile counts and quantile order stay stable.
        values[-1] = current
        ordered = sorted(range(rolling_count), key=values.__getitem__)
        quantile_values = [
            values[ordered[index]]
            for q in (0.15, 0.50, 0.85)
            for index in {math.floor((rolling_count - 1) * q), math.ceil((rolling_count - 1) * q)}
        ]
        for index, approx in enumerate(values[:-1]):
            if abs(approx - current) <= vol_error or any(abs(approx - value) <= 2 * vol_error for value in quantile_values):
                values[index] = exact_volatility(index)

    pct_observed = sum(1 for value in values if value <= current) / float(rolling_count)
    sorted_vals = sorted(values)
    return {
        "rv_cone_status": status,
        "rv_cone_reason": None,
        "cone_sample_count": rolling_count,
        "cone_start_date": valid[window][0],
        "cone_end_date": valid[-1][0],
        "current_rv_20": round(current, 6),
        "rv_percentile_observed": round(pct_observed, 6),
        "rv_percentile_252d": round(pct_observed, 6) if status == "complete" else None,
        "rv_cone_p15": round(_quantile(sorted_vals, 0.15), 6),
        "rv_cone_p50": round(_quantile(sorted_vals, 0.50), 6),
        "rv_cone_p85": round(_quantile(sorted_vals, 0.85), 6),
    }


def evaluate_vol_regime_diagnostics(
    *,
    history_rows: Iterable[Mapping[str, Any]],
    reference_c2c_rv: float | None = None,
    window: int = VOL_CONE_WINDOW_SESSIONS,
) -> dict[str, Any]:
    """Compute OHLC RV diagnostics and 20d RV cone without affecting close-to-close RV."""

    bars: deque[dict[str, Any]] = deque(maxlen=max(0, window + 1))
    closes: deque[tuple[str, float]] = deque(maxlen=VOL_CONE_COMPLETE_SAMPLES + max(1, window))
    close_count = 0
    for row in history_rows:
        if not isinstance(row, Mapping):
            continue
        close = _pos_float(row.get("close"))
        if window >= 2 and (bar := _ohlc_bar(row, close)) is not None:
            bars.append(bar)
        day = str(row.get("date") or "").strip()[:10]
        if close is not None and day:
            closes.append((day, close))
            close_count += 1
    recent = list(bars)
    p_rv = _parkinson_from_bars(recent, window, TRADING_DAYS_PER_YEAR) if window >= 2 else None
    yz_rv = _yang_zhang_from_bars(recent, window, TRADING_DAYS_PER_YEAR) if window >= 2 else None
    cone = _rolling_rv_cone(
        list(closes), close_count, window=window, complete_samples=VOL_CONE_COMPLETE_SAMPLES,
        min_partial_samples=VOL_CONE_MIN_PARTIAL_SAMPLES, trading_days_per_year=TRADING_DAYS_PER_YEAR,
    )

    ref_rv = _pos_float(reference_c2c_rv) or _pos_float(cone.get("current_rv_20"))
    ratio = (yz_rv / ref_rv) if (yz_rv is not None and ref_rv is not None and ref_rv > 0) else None
    intraday_alert = bool(ratio is not None and ratio > INTRADAY_VOL_UNDERESTIMATION_RATIO)
    pct = cone.get("rv_percentile_252d") if cone["rv_cone_status"] == "complete" else cone.get("rv_percentile_observed")
    low_vol_alert = bool(
        cone["rv_cone_status"] in {"complete", "partial"}
        and pct is not None
        and pct <= LOW_VOL_CONE_PERCENTILE_THRESHOLD
    )
    return {
        "ohlc_rv_status": "ok" if (p_rv is not None and yz_rv is not None) else "unavailable",
        "ohlc_rv_parkinson": p_rv,
        "ohlc_rv_yang_zhang": yz_rv,
        "intraday_vol_ratio": round(ratio, 6) if ratio is not None else None,
        "intraday_vol_underestimation_alert": intraday_alert,
        "low_vol_cone_alert": low_vol_alert,
        **cone,
    }


__all__ = [
    "INTRADAY_VOL_UNDERESTIMATION_RATIO",
    "LOW_VOL_CONE_PERCENTILE_THRESHOLD",
    "VOL_CONE_COMPLETE_SAMPLES",
    "VOL_CONE_MIN_PARTIAL_SAMPLES",
    "VOL_CONE_WINDOW_SESSIONS",
    "evaluate_vol_regime_diagnostics",
    "parkinson_rv",
    "rolling_20d_rv_cone",
    "yang_zhang_rv",
]
