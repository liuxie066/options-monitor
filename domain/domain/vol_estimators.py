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
from datetime import date
import math
from numbers import Real
from typing import Any, Iterable, Mapping, Sequence

from domain.domain.time_conventions import TRADING_DAYS_PER_YEAR

VOL_CONE_WINDOW_SESSIONS = 20
VOL_CONE_MIN_PARTIAL_SAMPLES = 60
VOL_CONE_COMPLETE_SAMPLES = 252
INTRADAY_VOL_UNDERESTIMATION_RATIO = 1.30
LOW_VOL_CONE_PERCENTILE_THRESHOLD = 0.15

RV_DIRECTION_SHORT_WINDOW = 20
RV_DIRECTION_LONG_WINDOW = 60
RV_DIRECTION_SLOPE_SESSIONS = 5
RV_EXPANDING_RATIO_THRESHOLD = 1.15
RV_EXPANDING_REL_SLOPE_THRESHOLD = 0.05
RV_SURGE_REL_SLOPE_THRESHOLD = 0.15
RV_SURGE_ABS_DELTA_THRESHOLD = 0.03
RV_FALLING_REL_SLOPE_THRESHOLD = -0.08
RV_FALLING_ABS_DELTA_THRESHOLD = -0.02
RV_HIGH_LEVEL_RATIO_THRESHOLD = 1.10
RV_HIGH_FALLING_REL_SLOPE_THRESHOLD = -0.05
RV_SURGE_OVERRIDE_RATIO_THRESHOLD = 1.25

RV_JUMP_MIN_RETURNS = 5
RV_JUMP_MAX_SINGLE_DAY_VAR_SHARE = 0.35
RV_JUMP_MIN_INFLATION_RATIO = 1.20
RV_JUMP_ZERO_EPSILON = 1e-12

ATM_IV_MIN_VALID = 0.01
ATM_IV_MAX_VALID = 5.0
ATM_IV_TARGET_DTE = 30
ATM_IV_WINDOW_MIN_DTE = 14
ATM_IV_WINDOW_MAX_DTE = 60
ATM_IV_MIN_HISTORY_SESSIONS = 3
ATM_IV_LOOKBACK_SESSIONS = 5
ATM_IV_PAIR_DELTA_TOLERANCE = 0.15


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
    close_list = list(closes)
    p_rv = _parkinson_from_bars(recent, window, TRADING_DAYS_PER_YEAR) if window >= 2 else None
    yz_rv = _yang_zhang_from_bars(recent, window, TRADING_DAYS_PER_YEAR) if window >= 2 else None
    cone = _rolling_rv_cone(
        close_list, close_count, window=window, complete_samples=VOL_CONE_COMPLETE_SAMPLES,
        min_partial_samples=VOL_CONE_MIN_PARTIAL_SAMPLES, trading_days_per_year=TRADING_DAYS_PER_YEAR,
    )
    rv_direction = _evaluate_rv_direction_from_closes(close_list)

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
        **rv_direction,
    }


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Real):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _valid_iso_date(value: Any) -> str | None:
    raw = str(value or "").strip()[:10]
    if len(raw) != 10:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.isoformat()


def _round_finite(value: float | None, digits: int = 6) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _sample_annualized_rv(returns: Sequence[float], trading_days_per_year: float) -> float | None:
    n = len(returns)
    if n < 2:
        return None
    mean = math.fsum(returns) / float(n)
    ss = math.fsum((r - mean) ** 2 for r in returns)
    variance = ss / float(n - 1)
    if not math.isfinite(variance) or variance < 0.0:
        return None
    rv = math.sqrt(variance * float(trading_days_per_year))
    return rv if math.isfinite(rv) else None


def _evaluate_rv_direction_from_closes(
    closes: Sequence[tuple[str, float]],
    *,
    short_window: int = RV_DIRECTION_SHORT_WINDOW,
    long_window: int = RV_DIRECTION_LONG_WINDOW,
    slope_sessions: int = RV_DIRECTION_SLOPE_SESSIONS,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> dict[str, Any]:
    """Compute read-only RV direction diagnostics from deduplicated ascending closes."""

    by_date: dict[str, float] = {}
    for raw_day, raw_close in closes:
        day = _valid_iso_date(raw_day)
        close = _pos_float(raw_close)
        if day is not None and close is not None:
            by_date[day] = close
    ordered = [by_date[day] for day in sorted(by_date)]
    returns: list[float] = []
    for prev_c, cur_c in zip(ordered[:-1], ordered[1:]):
        r = math.log(cur_c / prev_c)
        if math.isfinite(r):
            returns.append(r)

    min_slope_returns = short_window + slope_sessions
    rv_20_now = (
        _sample_annualized_rv(returns[-short_window:], trading_days_per_year)
        if len(returns) >= short_window
        else None
    )
    rv_60_now = (
        _sample_annualized_rv(returns[-long_window:], trading_days_per_year)
        if len(returns) >= long_window
        else None
    )
    rv_20_prev = (
        _sample_annualized_rv(
            returns[-min_slope_returns:-slope_sessions],
            trading_days_per_year,
        )
        if len(returns) >= min_slope_returns
        else None
    )

    rv_20_60_ratio = (
        (rv_20_now / rv_60_now)
        if (rv_20_now is not None and rv_60_now is not None and rv_60_now > 0.0)
        else None
    )
    rv_20_5d_delta = (
        (rv_20_now - rv_20_prev)
        if (rv_20_now is not None and rv_20_prev is not None)
        else None
    )
    rv_20_5d_rel_change = (
        (rv_20_5d_delta / rv_20_prev)
        if (rv_20_5d_delta is not None and rv_20_prev is not None and rv_20_prev > 0.0)
        else None
    )
    rv_20_5d_slope = (
        (rv_20_5d_delta / float(slope_sessions))
        if (rv_20_5d_delta is not None and slope_sessions > 0)
        else None
    )

    if len(returns) < min_slope_returns:
        status = "insufficient_history"
        reason: str | None = "insufficient_rv_20_slope_history"
    elif len(returns) < long_window:
        status = "insufficient_history"
        reason = "insufficient_rv_60_history"
    elif (
        rv_20_60_ratio is None
        or rv_20_5d_delta is None
        or rv_20_5d_rel_change is None
    ):
        status = "insufficient_history"
        reason = "non_positive_baseline_rv"
    elif (
        (
            rv_20_60_ratio >= RV_EXPANDING_RATIO_THRESHOLD
            and rv_20_5d_rel_change >= RV_EXPANDING_REL_SLOPE_THRESHOLD
        )
        or (
            rv_20_5d_rel_change >= RV_SURGE_REL_SLOPE_THRESHOLD
            and rv_20_5d_delta >= RV_SURGE_ABS_DELTA_THRESHOLD
        )
    ):
        status = "expanding"
        reason = None
    elif (
        (
            rv_20_5d_rel_change <= RV_FALLING_REL_SLOPE_THRESHOLD
            and rv_20_5d_delta <= RV_FALLING_ABS_DELTA_THRESHOLD
        )
        or (
            rv_20_60_ratio >= RV_HIGH_LEVEL_RATIO_THRESHOLD
            and rv_20_5d_rel_change <= RV_HIGH_FALLING_REL_SLOPE_THRESHOLD
        )
    ):
        status = "falling"
        reason = None
    else:
        status = "stable"
        reason = None

    return {
        "rv_direction_status": status,
        "rv_direction_reason": reason,
        "rv_20_60_ratio": _round_finite(rv_20_60_ratio, 6),
        "rv_20_5d_delta": _round_finite(rv_20_5d_delta, 6),
        "rv_20_5d_rel_change": _round_finite(rv_20_5d_rel_change, 6),
        "rv_20_5d_slope": _round_finite(rv_20_5d_slope, 6),
    }


def evaluate_rv_direction(
    history_rows: Iterable[Mapping[str, Any]],
    *,
    short_window: int = RV_DIRECTION_SHORT_WINDOW,
    long_window: int = RV_DIRECTION_LONG_WINDOW,
    slope_sessions: int = RV_DIRECTION_SLOPE_SESSIONS,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> dict[str, Any]:
    """Evaluate realized-volatility regime direction using rv_20/rv_60 and 5-session rv_20 slope."""

    closes: list[tuple[str, float]] = []
    for row in history_rows:
        if not isinstance(row, Mapping):
            continue
        day = _valid_iso_date(row.get("date") or row.get("time_key"))
        close = _pos_float(row.get("close"))
        if day is not None and close is not None:
            closes.append((day, close))
    return _evaluate_rv_direction_from_closes(
        closes,
        short_window=short_window,
        long_window=long_window,
        slope_sessions=slope_sessions,
        trading_days_per_year=trading_days_per_year,
    )


def evaluate_rv_jump_contamination(
    returns: Sequence[float],
    *,
    return_dates: Sequence[str] | None = None,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
    max_single_day_var_share: float = RV_JUMP_MAX_SINGLE_DAY_VAR_SHARE,
    min_rv_inflation_ratio: float = RV_JUMP_MIN_INFLATION_RATIO,
) -> dict[str, Any]:
    """Read-only jump-contamination diagnostic for an exact term_matched_rv return window.

    Under normal uniform volatility in a 20-session window, expected single-day variance share
    is 5% (typical maximum ~15-22%). With leave-one-out re-centering, a 35% single-day variance
    share implies a theoretical inflation ratio of sqrt((18/19)/(1 - (20/19)*0.35)) ~= 1.225,
    cross-validating ``min_rv_inflation_ratio = 1.20``.
    """

    clean_returns: list[float] = []
    clean_dates: list[str | None] = []
    has_dates = return_dates is not None and len(return_dates) == len(returns)
    for idx, value in enumerate(returns):
        num = _finite_float(value)
        if num is None:
            return {
                "rv_jump_contaminated": False,
                "rv_jump_max_var_share": None,
                "rv_jump_cleaned_rv": None,
                "rv_jump_inflation_ratio": None,
                "rv_jump_peak_date": None,
                "rv_jump_peak_return": None,
            }
        clean_returns.append(num)
        clean_dates.append(_valid_iso_date(return_dates[idx]) if has_dates else None)

    n = len(clean_returns)
    if n < RV_JUMP_MIN_RETURNS:
        return {
            "rv_jump_contaminated": False,
            "rv_jump_max_var_share": None,
            "rv_jump_cleaned_rv": None,
            "rv_jump_inflation_ratio": None,
            "rv_jump_peak_date": None,
            "rv_jump_peak_return": None,
        }

    mean_all = math.fsum(clean_returns) / float(n)
    sq_devs = [(r - mean_all) ** 2 for r in clean_returns]
    total_ss = math.fsum(sq_devs)
    if not math.isfinite(total_ss) or total_ss <= 1e-24:
        return {
            "rv_jump_contaminated": False,
            "rv_jump_max_var_share": 0.0,
            "rv_jump_cleaned_rv": 0.0,
            "rv_jump_inflation_ratio": None,
            "rv_jump_peak_date": None,
            "rv_jump_peak_return": None,
        }

    # Break exact ties deterministically in favor of the latest session.
    peak_idx = 0
    peak_sq = sq_devs[0]
    for idx in range(1, n):
        if sq_devs[idx] >= peak_sq:
            peak_sq = sq_devs[idx]
            peak_idx = idx

    var_share = peak_sq / total_ss
    raw_rv = math.sqrt((total_ss / float(n - 1)) * float(trading_days_per_year))
    leave_one_out = [clean_returns[idx] for idx in range(n) if idx != peak_idx]
    cleaned_rv = _sample_annualized_rv(leave_one_out, trading_days_per_year)
    if cleaned_rv is None or cleaned_rv <= RV_JUMP_ZERO_EPSILON:
        cleaned_rv = 0.0
        inflation_ratio: float | None = None
    else:
        inflation_ratio = raw_rv / cleaned_rv

    contaminated = bool(
        var_share >= float(max_single_day_var_share)
        and (
            cleaned_rv == 0.0
            or (
                inflation_ratio is not None
                and math.isfinite(inflation_ratio)
                and inflation_ratio >= float(min_rv_inflation_ratio)
            )
        )
    )
    return {
        "rv_jump_contaminated": contaminated,
        "rv_jump_max_var_share": _round_finite(var_share, 6),
        "rv_jump_cleaned_rv": _round_finite(cleaned_rv, 6),
        "rv_jump_inflation_ratio": _round_finite(inflation_ratio, 6),
        "rv_jump_peak_date": clean_dates[peak_idx],
        "rv_jump_peak_return": _round_finite(clean_returns[peak_idx], 6),
    }


def extract_reference_atm_iv(
    option_rows: Iterable[Mapping[str, Any]],
    *,
    spot: float | None = None,
    min_dte: int = ATM_IV_WINDOW_MIN_DTE,
    max_dte: int = ATM_IV_WINDOW_MAX_DTE,
    target_dte: int = ATM_IV_TARGET_DTE,
) -> dict[str, Any] | None:
    """Deterministically select a reference ATM IV observation from already-fetched chain rows."""

    spot_ref = _pos_float(spot)
    valid: list[dict[str, Any]] = []
    for row in option_rows:
        if not isinstance(row, Mapping):
            continue
        status = str(row.get("opening_contract_status") or "").strip().lower()
        if status and status != "ready":
            continue
        iv = _pos_float(row.get("implied_volatility"))
        if iv is None or not (ATM_IV_MIN_VALID <= iv <= ATM_IV_MAX_VALID):
            continue
        raw_dte = _finite_float(row.get("dte"))
        if raw_dte is None or raw_dte < 1:
            continue
        dte = int(round(raw_dte))
        if dte < 1:
            continue
        bid = _finite_float(row.get("bid"))
        ask = _finite_float(row.get("ask"))
        mid = _finite_float(row.get("mid"))
        if bid is not None or ask is not None:
            if bid is None or ask is None or bid <= 0.0 or ask <= 0.0 or ask < bid:
                continue
        elif mid is None or mid <= 0.0:
            continue
        row_spot = _pos_float(row.get("spot")) or spot_ref
        strike = _pos_float(row.get("strike"))
        raw_delta = _finite_float(row.get("delta"))
        abs_delta = abs(raw_delta) if (raw_delta is not None and 0.10 <= abs(raw_delta) <= 0.90) else None
        option_type = str(row.get("option_type") or "").strip().lower()
        contract_symbol = str(row.get("contract_symbol") or row.get("code") or "").strip().upper()
        expiration = _valid_iso_date(row.get("expiration")) or str(row.get("expiration") or "").strip()[:10]
        valid.append(
            {
                "iv": iv,
                "dte": dte,
                "spot": row_spot,
                "strike": strike,
                "abs_delta": abs_delta,
                "option_type": option_type,
                "contract_symbol": contract_symbol,
                "expiration": expiration,
            }
        )

    if not valid:
        return None

    pool = [item for item in valid if min_dte <= item["dte"] <= max_dte]
    if not pool:
        pool = [item for item in valid if item["dte"] >= 7]
    if not pool:
        pool = valid

    delta_pool = [item for item in pool if item["abs_delta"] is not None]
    if delta_pool:
        delta_pool.sort(
            key=lambda item: (
                round(abs(float(item["abs_delta"]) - 0.50), 8),
                abs(int(item["dte"]) - int(target_dte)),
                (
                    round(abs(float(item["strike"]) - float(item["spot"])) / float(item["spot"]), 8)
                    if (item["strike"] is not None and item["spot"] is not None and item["spot"] > 0)
                    else 0.0
                ),
                0 if item["option_type"] == "put" else 1,
                item["contract_symbol"],
            )
        )
        best = delta_pool[0]
        peer = next(
            (
                item
                for item in delta_pool[1:]
                if item["expiration"] == best["expiration"]
                and item["strike"] is not None
                and best["strike"] is not None
                and math.isclose(float(item["strike"]), float(best["strike"]), rel_tol=0.0, abs_tol=1e-9)
                and item["option_type"] != best["option_type"]
                and item["option_type"] in {"put", "call"}
                and best["option_type"] in {"put", "call"}
                and abs(float(best["abs_delta"]) - 0.50) <= ATM_IV_PAIR_DELTA_TOLERANCE
                and abs(float(item["abs_delta"]) - 0.50) <= ATM_IV_PAIR_DELTA_TOLERANCE
            ),
            None,
        )
        if peer is not None:
            atm_iv = (float(best["iv"]) + float(peer["iv"])) / 2.0
            method = "delta_atm_pair_mean"
        else:
            atm_iv = float(best["iv"])
            method = "delta_nearest_0.50"
        return {
            "atm_iv": _round_finite(atm_iv, 6),
            "selection_method": method,
            "contract_symbol": best["contract_symbol"],
            "expiration": best["expiration"],
            "reference_dte": int(best["dte"]),
            "reference_strike": _round_finite(best["strike"], 6),
            "spot": _round_finite(best["spot"], 6),
            "reference_delta": _round_finite(best["abs_delta"], 6),
        }

    strike_pool = [item for item in pool if item["strike"] is not None and item["spot"] is not None]
    if not strike_pool:
        return None
    strike_pool.sort(
        key=lambda item: (
            round(abs(float(item["strike"]) - float(item["spot"])) / float(item["spot"]), 8),
            abs(int(item["dte"]) - int(target_dte)),
            0 if item["option_type"] == "put" else 1,
            item["contract_symbol"],
        )
    )
    best = strike_pool[0]
    peer = next(
        (
            item
            for item in strike_pool[1:]
            if item["expiration"] == best["expiration"]
            and math.isclose(float(item["strike"]), float(best["strike"]), rel_tol=0.0, abs_tol=1e-9)
            and item["option_type"] != best["option_type"]
            and item["option_type"] in {"put", "call"}
            and best["option_type"] in {"put", "call"}
        ),
        None,
    )
    if peer is not None:
        atm_iv = (float(best["iv"]) + float(peer["iv"])) / 2.0
        method = "strike_atm_pair_mean"
    else:
        atm_iv = float(best["iv"])
        method = "strike_nearest_spot"
    return {
        "atm_iv": _round_finite(atm_iv, 6),
        "selection_method": method,
        "contract_symbol": best["contract_symbol"],
        "expiration": best["expiration"],
        "reference_dte": int(best["dte"]),
        "reference_strike": _round_finite(best["strike"], 6),
        "spot": _round_finite(best["spot"], 6),
        "reference_delta": None,
    }


def evaluate_atm_iv_direction(
    observations: Iterable[Mapping[str, Any]],
    *,
    as_of_date: str | None = None,
    min_sessions: int = ATM_IV_MIN_HISTORY_SESSIONS,
    lookback_sessions: int = ATM_IV_LOOKBACK_SESSIONS,
    rv_60: float | None = None,
    rv_20_60_ratio: float | None = None,
) -> dict[str, Any]:
    """Evaluate 3-5 session ATM IV direction and high-level turn-down without lookahead."""

    cutoff = _valid_iso_date(as_of_date) if as_of_date is not None else None
    by_date: dict[str, float] = {}
    for row in observations:
        if not isinstance(row, Mapping):
            continue
        day = _valid_iso_date(row.get("trading_date") or row.get("date"))
        iv = _pos_float(row.get("atm_iv"))
        if day is None or iv is None or not (ATM_IV_MIN_VALID <= iv <= ATM_IV_MAX_VALID):
            continue
        if cutoff is not None and day > cutoff:
            continue
        by_date[day] = iv

    ordered_days = sorted(by_date)
    ordered_ivs = [by_date[day] for day in ordered_days]
    session_count = len(ordered_ivs)
    latest_iv = ordered_ivs[-1] if ordered_ivs else None

    if session_count < max(2, int(min_sessions)):
        return {
            "iv_direction_status": "insufficient_history",
            "iv_direction_reason": "insufficient_atm_iv_history",
            "iv_history_sessions": session_count,
            "atm_iv_latest": _round_finite(latest_iv, 6),
            "atm_iv_change_abs": None,
            "atm_iv_change_rel": None,
            "atm_iv_drawdown_from_peak_abs": None,
            "atm_iv_drawdown_from_peak_rel": None,
        }

    k = min(max(int(min_sessions), int(lookback_sessions)), session_count)
    window = ordered_ivs[-k:]
    iv_start = window[0]
    iv_now = window[-1]
    peak_idx = 0
    iv_peak = window[0]
    for idx in range(1, len(window)):
        if window[idx] >= iv_peak:
            iv_peak = window[idx]
            peak_idx = idx

    change_abs = iv_now - iv_start
    change_rel = change_abs / iv_start if iv_start > 0.0 else 0.0
    dd_abs = iv_now - iv_peak
    dd_rel = dd_abs / iv_peak if iv_peak > 0.0 else 0.0

    rv60_val = _pos_float(rv_60)
    rv_ratio_val = _pos_float(rv_20_60_ratio)
    high_by_prior_surge = iv_peak >= iv_start * 1.03
    high_by_rv = bool(
        (rv60_val is not None and iv_peak / rv60_val >= 1.15)
        or (rv_ratio_val is not None and rv_ratio_val >= RV_HIGH_LEVEL_RATIO_THRESHOLD)
    )
    high_by_history_pct = False
    if session_count >= 10:
        pct = sum(1 for val in ordered_ivs if val <= iv_peak) / float(session_count)
        high_by_history_pct = pct >= 0.70

    if (
        (change_rel >= 0.08 and change_abs >= 0.02 and dd_rel > -0.03)
        or (
            iv_now == iv_peak
            and iv_now > window[-2]
            and change_rel >= 0.05
            and change_abs >= 0.015
        )
    ):
        status = "expanding"
    elif (
        peak_idx < len(window) - 1
        and dd_rel <= -0.05
        and dd_abs <= -0.015
        and (high_by_prior_surge or high_by_rv or high_by_history_pct)
    ):
        status = "falling_from_high"
    elif change_rel <= -0.06 and change_abs <= -0.015:
        status = "falling"
    else:
        status = "stable"

    return {
        "iv_direction_status": status,
        "iv_direction_reason": None,
        "iv_history_sessions": session_count,
        "atm_iv_latest": _round_finite(iv_now, 6),
        "atm_iv_change_abs": _round_finite(change_abs, 6),
        "atm_iv_change_rel": _round_finite(change_rel, 6),
        "atm_iv_drawdown_from_peak_abs": _round_finite(dd_abs, 6),
        "atm_iv_drawdown_from_peak_rel": _round_finite(dd_rel, 6),
    }


def synthesize_vol_regime_state(
    *,
    rv_direction: Mapping[str, Any] | None = None,
    iv_direction: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize one read-only volatility direction label from IV direction and RV slope."""

    rv_map = rv_direction if isinstance(rv_direction, Mapping) else {}
    iv_map = iv_direction if isinstance(iv_direction, Mapping) else {}
    rv_status = str(rv_map.get("rv_direction_status") or "insufficient_history").strip().lower()
    iv_status = str(iv_map.get("iv_direction_status") or "insufficient_history").strip().lower()
    rv_ratio = _pos_float(rv_map.get("rv_20_60_ratio"))

    if iv_status == "expanding":
        status, basis = "expanding", "iv_expanding"
    elif iv_status == "insufficient_history" and rv_status == "expanding":
        status, basis = "expanding", "rv_only_iv_cold_start"
    elif (
        iv_status == "stable"
        and rv_status == "expanding"
        and rv_ratio is not None
        and rv_ratio >= RV_SURGE_OVERRIDE_RATIO_THRESHOLD
    ):
        status, basis = "expanding", "rv_surge_override"
    elif iv_status == "falling_from_high":
        status, basis = "falling_from_high", "iv_falling_from_high"
    elif (
        iv_status == "falling"
        and rv_ratio is not None
        and rv_ratio >= RV_EXPANDING_RATIO_THRESHOLD
    ):
        status, basis = "falling_from_high", "iv_falling_with_elevated_rv"
    elif (
        iv_status == "insufficient_history"
        and rv_status == "falling"
        and rv_ratio is not None
        and rv_ratio >= RV_HIGH_LEVEL_RATIO_THRESHOLD
    ):
        status, basis = "falling_from_high", "rv_only_iv_cold_start"
    elif iv_status == "insufficient_history":
        status = "insufficient_history"
        basis = (
            "rv_and_iv_insufficient"
            if rv_status == "insufficient_history"
            else "iv_cold_start_rv_non_expanding"
        )
    else:
        status, basis = "stable", "iv_and_rv_stable"

    return {
        "vol_direction_status": status,
        "vol_direction_basis": basis,
    }


__all__ = [
    "ATM_IV_LOOKBACK_SESSIONS",
    "ATM_IV_MAX_VALID",
    "ATM_IV_MIN_HISTORY_SESSIONS",
    "ATM_IV_MIN_VALID",
    "ATM_IV_PAIR_DELTA_TOLERANCE",
    "ATM_IV_TARGET_DTE",
    "ATM_IV_WINDOW_MAX_DTE",
    "ATM_IV_WINDOW_MIN_DTE",
    "INTRADAY_VOL_UNDERESTIMATION_RATIO",
    "LOW_VOL_CONE_PERCENTILE_THRESHOLD",
    "RV_DIRECTION_LONG_WINDOW",
    "RV_DIRECTION_SHORT_WINDOW",
    "RV_DIRECTION_SLOPE_SESSIONS",
    "RV_EXPANDING_RATIO_THRESHOLD",
    "RV_EXPANDING_REL_SLOPE_THRESHOLD",
    "RV_FALLING_ABS_DELTA_THRESHOLD",
    "RV_FALLING_REL_SLOPE_THRESHOLD",
    "RV_HIGH_FALLING_REL_SLOPE_THRESHOLD",
    "RV_HIGH_LEVEL_RATIO_THRESHOLD",
    "RV_JUMP_MAX_SINGLE_DAY_VAR_SHARE",
    "RV_JUMP_MIN_INFLATION_RATIO",
    "RV_JUMP_MIN_RETURNS",
    "RV_JUMP_ZERO_EPSILON",
    "RV_SURGE_ABS_DELTA_THRESHOLD",
    "RV_SURGE_OVERRIDE_RATIO_THRESHOLD",
    "RV_SURGE_REL_SLOPE_THRESHOLD",
    "VOL_CONE_COMPLETE_SAMPLES",
    "VOL_CONE_MIN_PARTIAL_SAMPLES",
    "VOL_CONE_WINDOW_SESSIONS",
    "evaluate_atm_iv_direction",
    "evaluate_rv_direction",
    "evaluate_rv_jump_contamination",
    "evaluate_vol_regime_diagnostics",
    "extract_reference_atm_iv",
    "parkinson_rv",
    "rolling_20d_rv_cone",
    "synthesize_vol_regime_state",
    "yang_zhang_rv",
]
