"""Pure domain OHLC realized volatility estimators (Parkinson, Yang-Zhang) and 20d RV volatility cone.

Coverage stratification for the rolling 20-day RV cone (RR-04):
- ``cone_sample_count < 60`` -> ``rv_cone_status = "unavailable"`` (``reason = "insufficient_cone_history"``)
- ``60 <= cone_sample_count <= 251`` -> ``rv_cone_status = "partial"`` (exposes ``rv_percentile_observed``,
  ``cone_sample_count``, ``cone_start_date``, ``cone_end_date``; ``rv_percentile_252d`` stays ``None``)
- ``cone_sample_count >= 252`` -> ``rv_cone_status = "complete"`` (uses latest 252 rolling observations;
  sets ``rv_percentile_252d`` and ``rv_percentile_observed``).
"""

from __future__ import annotations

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


def _extract_valid_ohlc(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        o = _pos_float(row.get("open"))
        h = _pos_float(row.get("high"))
        lo = _pos_float(row.get("low"))
        c = _pos_float(row.get("close"))
        if o is None or h is None or lo is None or c is None:
            continue
        if h < lo or h < max(o, c) - 1e-12 or lo > min(o, c) + 1e-12:
            continue
        out.append({"date": str(row.get("date") or ""), "open": o, "high": h, "low": lo, "close": c})
    return out


def parkinson_rv(
    ohlc_rows: Iterable[Mapping[str, Any]],
    *,
    window: int = VOL_CONE_WINDOW_SESSIONS,
    trading_days_per_year: float = TRADING_DAYS_PER_YEAR,
) -> float | None:
    """Annualized Parkinson high-low range realized volatility over the latest ``window`` bars."""

    if window < 2:
        return None
    bars = _extract_valid_ohlc(ohlc_rows)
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
    bars = _extract_valid_ohlc(ohlc_rows)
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

    valid: list[tuple[str, float]] = []
    for row in close_rows:
        if not isinstance(row, Mapping):
            continue
        c = _pos_float(row.get("close"))
        d = str(row.get("date") or "").strip()[:10]
        if c is not None and d:
            valid.append((d, c))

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

    # Log returns aligned to end date of each return
    log_rets: list[tuple[str, float]] = [
        (valid[i][0], math.log(valid[i][1] / valid[i - 1][1]))
        for i in range(1, len(valid))
    ]
    rolling: list[tuple[str, float]] = []
    ann_factor = math.sqrt(float(trading_days_per_year))
    for end_idx in range(window - 1, len(log_rets)):
        chunk = [log_rets[j][1] for j in range(end_idx - window + 1, end_idx + 1)]
        mean_r = sum(chunk) / float(window)
        var_r = sum((r - mean_r) ** 2 for r in chunk) / float(window - 1)
        rolling.append((log_rets[end_idx][0], math.sqrt(max(0.0, var_r)) * ann_factor))

    total_samples = len(rolling)
    if total_samples < min_partial_samples:
        return {
            "rv_cone_status": "unavailable",
            "rv_cone_reason": "insufficient_cone_history",
            "cone_sample_count": total_samples,
            "cone_start_date": rolling[0][0] if rolling else None,
            "cone_end_date": rolling[-1][0] if rolling else None,
            "current_rv_20": round(rolling[-1][1], 6) if rolling else None,
            "rv_percentile_observed": None,
            "rv_percentile_252d": None,
            "rv_cone_p15": None,
            "rv_cone_p50": None,
            "rv_cone_p85": None,
        }

    if total_samples >= complete_samples:
        used = rolling[-complete_samples:]
        status = "complete"
    else:
        used = rolling
        status = "partial"

    values = [v for _, v in used]
    current = values[-1]
    pct_observed = sum(1 for v in values if v <= current) / float(len(values))
    sorted_vals = sorted(values)
    return {
        "rv_cone_status": status,
        "rv_cone_reason": None,
        "cone_sample_count": len(used),
        "cone_start_date": used[0][0],
        "cone_end_date": used[-1][0],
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

    rows = [row for row in history_rows if isinstance(row, Mapping)]
    p_rv = parkinson_rv(rows, window=window)
    yz_rv = yang_zhang_rv(rows, window=window)
    cone = rolling_20d_rv_cone(rows, window=window)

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
