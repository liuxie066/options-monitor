from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

if TYPE_CHECKING:
    import pandas as pd

from domain.domain.vol_estimators import (
    evaluate_rv_jump_contamination,
    evaluate_vol_regime_diagnostics,
)
from src.application.provider_admission import rate_limited_market_call
from src.application.scheduled_market_calendar import (
    REVIEWED_SCHEDULED_CALENDARS as _SCHEDULED_CALENDARS,
    load_reviewed_scheduled_calendar,
)
from src.infrastructure.fetch_control import check_fetch_control
from src.infrastructure.io_utils import atomic_write_json


TRADING_DAYS_PER_YEAR = 252
DEFAULT_RV_WINDOWS = (20, 60, 120)
RV_DTE_WEIGHTS: tuple[tuple[int, tuple[tuple[int, float], ...]], ...] = (
    (30, ((20, 0.70), (60, 0.30))),
    (60, ((20, 0.30), (60, 0.50), (120, 0.20))),
    (90, ((20, 0.20), (60, 0.40), (120, 0.40))),
)
TERM_MATCHED_RV_SCHEMA = "term_matched_rv.v1"
QFQ_HISTORY_CACHE_SCHEMA = "opend_qfq_history_cache.v3"
QFQ_HISTORY_AUTYPE = "QFQ"
QFQ_RECHECK_SESSIONS = 5


@dataclass(frozen=True)
class TermMatchedRVObservation:
    schema_version: str
    expiration: str
    status: str
    reason: str | None
    term_matched_rv: float | None
    remaining_sessions: int | None
    lookback_sessions: int | None
    input_start: str | None
    input_end: str | None
    input_close_session_count: int
    input_return_count: int
    input_hash: str | None
    missing_sessions: tuple[str, ...] = ()
    legacy_weighted_rv: float | None = None
    shadow_difference: float | None = None
    rv_jump_contaminated: bool = False
    rv_jump_max_var_share: float | None = None
    rv_jump_cleaned_rv: float | None = None
    rv_jump_inflation_ratio: float | None = None
    rv_jump_peak_date: str | None = None
    rv_jump_peak_return: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["missing_sessions"] = list(self.missing_sessions)
        return payload


@dataclass(frozen=True)
class RealizedVolatilitySnapshot:
    rv_20: float | None = None
    rv_60: float | None = None
    rv_120: float | None = None
    rv_estimate: float | None = None
    sample_count: int = 0
    status: str = "missing"
    reason: str | None = None
    term_matched: dict[str, TermMatchedRVObservation] = field(default_factory=dict)
    qfq_history_evidence: dict[str, Any] = field(default_factory=dict)
    trading_calendar_evidence: dict[str, Any] = field(default_factory=dict)
    vol_regime_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_row_fields(
        self,
        *,
        dte: int | None = None,
        expiration: str | None = None,
    ) -> dict[str, Any]:
        estimate = (
            realized_volatility_estimate_for_dte(
                dte=dte,
                rv_20=self.rv_20,
                rv_60=self.rv_60,
                rv_120=self.rv_120,
            )
            if dte is not None
            else self.rv_estimate
        )
        fields = {
            "realized_volatility_20": self.rv_20,
            "realized_volatility_60": self.rv_60,
            "realized_volatility_120": self.rv_120,
            "realized_volatility_estimate": estimate,
        }
        if self.vol_regime_diagnostics:
            for key in (
                "ohlc_rv_status",
                "ohlc_rv_parkinson",
                "ohlc_rv_yang_zhang",
                "intraday_vol_ratio",
                "intraday_vol_underestimation_alert",
                "rv_cone_status",
                "rv_cone_reason",
                "cone_sample_count",
                "cone_start_date",
                "cone_end_date",
                "rv_percentile_observed",
                "rv_percentile_252d",
                "low_vol_cone_alert",
                "rv_direction_status",
                "rv_direction_reason",
                "rv_20_60_ratio",
                "rv_20_5d_delta",
                "rv_20_5d_rel_change",
                "rv_20_5d_slope",
            ):
                if key in self.vol_regime_diagnostics:
                    fields[key] = self.vol_regime_diagnostics[key]
        term = self.term_matched.get(str(expiration or ""))
        if term is not None:
            fields.update(
                {
                    "term_matched_rv": term.term_matched_rv,
                    "term_matched_rv_status": term.status,
                    "term_matched_rv_reason": term.reason,
                    "term_matched_rv_remaining_sessions": term.remaining_sessions,
                    "term_matched_rv_lookback_sessions": term.lookback_sessions,
                    "term_matched_rv_input_start": term.input_start,
                    "term_matched_rv_input_end": term.input_end,
                    "term_matched_rv_input_session_count": (
                        term.input_close_session_count
                    ),
                    "term_matched_rv_input_hash": term.input_hash,
                    "term_matched_rv_legacy_shadow": term.legacy_weighted_rv,
                    "term_matched_rv_shadow_difference": term.shadow_difference,
                    "rv_jump_contaminated": term.rv_jump_contaminated,
                    "rv_jump_max_var_share": term.rv_jump_max_var_share,
                    "rv_jump_cleaned_rv": term.rv_jump_cleaned_rv,
                    "rv_jump_inflation_ratio": term.rv_jump_inflation_ratio,
                    "rv_jump_peak_date": term.rv_jump_peak_date,
                    "rv_jump_peak_return": term.rv_jump_peak_return,
                }
            )
        return fields

    def to_meta(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "sample_count": self.sample_count,
            **self.to_row_fields(),
            "estimation_policy": "term_matched_sessions_v1",
            "term_matched": {
                expiration: observation.to_dict()
                for expiration, observation in sorted(self.term_matched.items())
            },
            "qfq_history": dict(self.qfq_history_evidence),
            "trading_calendar": dict(self.trading_calendar_evidence),
        }


def compute_realized_volatility_snapshot(
    rows: Iterable[dict[str, Any]] | pd.DataFrame | Any,
    *,
    windows: tuple[int, ...] = DEFAULT_RV_WINDOWS,
) -> RealizedVolatilitySnapshot:
    closes = _close_prices(rows)
    if len(closes) < 2:
        return RealizedVolatilitySnapshot(sample_count=len(closes), status="missing", reason="insufficient_close_prices")

    returns: list[float] = []
    for prev, cur in zip(closes[:-1], closes[1:]):
        if prev <= 0 or cur <= 0:
            continue
        returns.append(math.log(cur / prev))
    if len(returns) < 2:
        return RealizedVolatilitySnapshot(sample_count=len(closes), status="missing", reason="insufficient_returns")

    values: dict[int, float | None] = {}
    for window in windows:
        values[int(window)] = _annualized_std(returns[-int(window) :]) if len(returns) >= int(window) else None

    rv20 = values.get(20)
    rv60 = values.get(60)
    rv120 = values.get(120)
    usable = [v for v in (rv20, rv60, rv120) if v is not None and v > 0]
    if not usable:
        return RealizedVolatilitySnapshot(
            rv_20=rv20,
            rv_60=rv60,
            rv_120=rv120,
            sample_count=len(closes),
            status="missing",
            reason="insufficient_window_returns",
        )

    return RealizedVolatilitySnapshot(
        rv_20=_round_optional(rv20),
        rv_60=_round_optional(rv60),
        rv_120=_round_optional(rv120),
        rv_estimate=None,
        sample_count=len(closes),
        status="ok",
    )


def fetch_realized_volatility_snapshot(
    gateway: Any,
    *,
    underlier_code: str,
    trading_day: date,
    market: str | None = None,
    expirations: Iterable[str] | None = None,
    base_dir: Path | None = None,
    lookback_calendar_days: int = 240,
    history_kline_max_wait_sec: float = 30.0,
    history_kline_window_sec: float = 30.0,
    history_kline_max_calls: int = 60,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    facts_cache: dict[str, Any] | None = None,
    provider_source: str = "opend",
    quote_port: Any | None = None,
    quote_session: Any | None = None,
) -> RealizedVolatilitySnapshot:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    expiration_dates = _normalize_expiration_dates(expirations)
    if not expiration_dates or not str(market or "").strip():
        return _fetch_legacy_diagnostic_snapshot(
            gateway,
            diagnostics=facts_cache.get("diagnostics") if facts_cache is not None else None,
            underlier_code=underlier_code,
            trading_day=trading_day,
            lookback_calendar_days=lookback_calendar_days,
            base_dir=base_dir,
            history_kline_max_wait_sec=history_kline_max_wait_sec,
            history_kline_window_sec=history_kline_window_sec,
            history_kline_max_calls=history_kline_max_calls,
            **controls,
        )

    market_code = str(market or "").strip().upper()
    max_remaining_calendar_days = max(
        0,
        (max(expiration_dates.values()) - trading_day).days,
    )
    history_calendar_days = max(
        420,
        int(lookback_calendar_days),
        (max(20, max_remaining_calendar_days) * 2) + 30,
    )
    history_start = trading_day - timedelta(days=history_calendar_days)
    requested_calendar_end = max(expiration_dates.values())
    # OpenD provides future trading dates only through the current market year.
    # A final returned session cannot prove coverage: the boundary may be a holiday.
    calendar_end = min(requested_calendar_end, date(trading_day.year, 12, 31))
    calendar_evidence = {
        "status": "ok",
        "market": market_code,
        "start": history_start.isoformat(),
        "end": calendar_end.isoformat(),
        "requested_end": requested_calendar_end.isoformat(),
        "coverage_end": calendar_end.isoformat(),
    }
    next_year = trading_day.year + 1
    future_start, future_limit = date(next_year, 1, 1), date(next_year, 12, 31)
    supplement_future = (
        str(underlier_code).upper().startswith(f"{market_code}.")
        and (market_code, next_year) in _SCHEDULED_CALENDARS
        and requested_calendar_end > calendar_end
    )
    if not supplement_future and all(expiration > calendar_end for expiration in expiration_dates.values()):
        return _unavailable_term_snapshot(
            expiration_dates,
            reason="calendar_coverage_incomplete",
            calendar_evidence={**calendar_evidence, "status": "unavailable"},
        )

    source_tag = str(provider_source or "opend").strip() or "opend"
    cal_cache_key = "calendar" if source_tag == "opend" else f"calendar:{source_tag}"
    cal_future_cache_key = "calendar_future" if source_tag == "opend" else f"calendar_future:{source_tag}"
    active_session = quote_session if quote_session is not None else gateway
    try:
        calendar_rows = _provider_calendar_rows(gateway, market=market_code,
            trading_year=trading_day.year, start=history_start, end=calendar_end,
            facts_cache=facts_cache, cache_key=cal_cache_key, deadline=deadline, cancelled=cancelled,
            quote_port=quote_port, quote_session=active_session, expected_source=source_tag)
        calendar_dates = _trading_calendar_dates(calendar_rows)
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        return _unavailable_term_snapshot(
            expiration_dates,
            reason=f"trading_calendar_error:{type(exc).__name__}",
            calendar_evidence={
                **calendar_evidence,
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
            },
        )

    provider_end = calendar_end
    calendar_evidence = {
        **calendar_evidence,
        "sources": [{"source": source_tag, "coverage_start": history_start.isoformat(),
            "coverage_end": provider_end.isoformat(), "input_hash": _hash_values(calendar_rows)}],
        "session_count": len(calendar_dates),
        "input_hash": _hash_values([item.isoformat() for item in calendar_dates]),
    }
    if not calendar_dates:
        return _unavailable_term_snapshot(
            expiration_dates,
            reason="trading_calendar_empty",
            calendar_evidence=calendar_evidence,
        )

    future_reason = None
    if supplement_future:
        future_end = min(requested_calendar_end, future_limit)
        try:
            schedule, source_evidence = _scheduled_calendar(market_code, next_year)
        except (OSError, ValueError, TypeError, KeyError):
            future_reason = "calendar_source_integrity_error"
            calendar_evidence["sources"].append({"source": _SCHEDULED_CALENDARS[(market_code, next_year)][2], "status": "unavailable",
                "coverage_start": future_start.isoformat(), "coverage_end": future_end.isoformat(), "reason": future_reason})
        else:
            try:
                future_rows = _provider_calendar_rows(gateway, market=market_code,
                    trading_year=trading_day.year, start=future_start, end=future_end,
                    accepts_rows=lambda rows: _future_calendar_agrees(rows, schedule),
                    facts_cache=facts_cache, cache_key=cal_future_cache_key, deadline=deadline, cancelled=cancelled,
                    quote_port=quote_port, quote_session=active_session, expected_source=source_tag)
            except Exception as exc:
                check_fetch_control(deadline, cancelled)
                future_reason = f"trading_calendar_error:{type(exc).__name__}"
                calendar_evidence["future_opend"] = {"source": source_tag, "start": future_start.isoformat(),
                    "end": future_end.isoformat(), "status": "error", "reason": future_reason}
            else:
                if not _future_calendar_agrees(future_rows, schedule):
                    future_reason = "calendar_source_conflict"
                else:
                    calendar_end = future_end
                    calendar_dates.extend(day for day in schedule if day <= future_end)
                    calendar_dates = sorted(set(calendar_dates))
                calendar_evidence["future_opend"] = {
                    "source": source_tag, "start": future_start.isoformat(), "end": future_end.isoformat(),
                    "status": "rows" if future_rows else "empty", "input_hash": _hash_values(future_rows),
                }
            calendar_evidence["sources"].append({**source_evidence,
                "coverage_start": future_start.isoformat(), "coverage_end": future_end.isoformat(),
                "status": "unavailable" if future_reason else "ok"})
        calendar_evidence.update({"end": calendar_end.isoformat(), "coverage_end": calendar_end.isoformat(),
            "session_count": len(calendar_dates), "input_hash": _hash_values([day.isoformat() for day in calendar_dates])})
        if future_reason:
            calendar_evidence["future_reason"] = future_reason

    try:
        history_rows, history_evidence = _load_refresh_qfq_history(
            gateway,
            facts_cache=facts_cache,
            market=market_code,
            underlier_code=str(underlier_code),
            trading_day=trading_day,
            history_start=history_start,
            base_dir=base_dir,
            history_kline_max_wait_sec=history_kline_max_wait_sec,
            history_kline_window_sec=history_kline_window_sec,
            history_kline_max_calls=history_kline_max_calls,
            provider_source=source_tag,
            quote_port=quote_port,
            quote_session=active_session,
            **controls,
        )
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        return _unavailable_term_snapshot(
            expiration_dates,
            reason=f"qfq_history_error:{type(exc).__name__}",
            calendar_evidence=calendar_evidence,
            history_evidence={
                "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "market": market_code,
                "underlier_code": str(underlier_code),
                "autype": QFQ_HISTORY_AUTYPE,
            },
        )

    check_fetch_control(deadline, cancelled)
    diagnostic = compute_realized_volatility_snapshot(history_rows)
    term_matched = _compute_term_matched_observations(
        expiration_dates=expiration_dates,
        trading_day=trading_day,
        calendar_dates=calendar_dates,
        calendar_coverage_end=calendar_end,
        history_rows=history_rows,
        diagnostic=diagnostic,
    )
    if future_reason:
        for expiration, expiration_date in expiration_dates.items():
            if provider_end < expiration_date <= future_limit:
                term_matched[expiration] = _missing_term_observation(expiration=expiration,
                    reason=future_reason, remaining_sessions=None, lookback_sessions=None)
    missing = [
        item.expiration
        for item in term_matched.values()
        if item.status != "ok"
    ]
    status = "ok" if not missing else "partial"
    reason = None if not missing else "term_matched_rv_incomplete"
    vol_regime = evaluate_vol_regime_diagnostics(
        history_rows=history_rows,
        reference_c2c_rv=diagnostic.rv_20,
    )
    return RealizedVolatilitySnapshot(
        rv_20=diagnostic.rv_20,
        rv_60=diagnostic.rv_60,
        rv_120=diagnostic.rv_120,
        rv_estimate=None,
        sample_count=diagnostic.sample_count,
        status=status,
        reason=reason,
        term_matched=term_matched,
        qfq_history_evidence=history_evidence,
        trading_calendar_evidence=calendar_evidence,
        vol_regime_diagnostics=vol_regime,
    )


def qfq_history_cache_path(
    base_dir: Path,
    *,
    market: str,
    underlier_code: str,
    provider_source: str = "opend",
) -> Path:
    safe_market = str(market or "").strip().upper() or "UNKNOWN"
    safe_underlier = str(underlier_code or "").strip().upper().replace(".", "_")
    safe_source = str(provider_source or "opend").strip().lower() or "opend"
    bucket = "opend_qfq_history" if safe_source == "opend" else f"{safe_source}_qfq_history"
    return (
        Path(base_dir)
        / "cache"
        / bucket
        / safe_market
        / f"{safe_underlier}.json"
    )


def _fetch_legacy_diagnostic_snapshot(
    gateway: Any,
    *,
    underlier_code: str,
    trading_day: date,
    lookback_calendar_days: int,
    base_dir: Path | None,
    history_kline_max_wait_sec: float,
    history_kline_window_sec: float,
    history_kline_max_calls: int,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> RealizedVolatilitySnapshot:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    start = trading_day - timedelta(days=max(140, int(lookback_calendar_days)))
    try:
        data = _fetch_qfq_history_rows(
            gateway,
            underlier_code=underlier_code,
            start=start,
            end=trading_day,
            base_dir=base_dir,
            history_kline_max_wait_sec=history_kline_max_wait_sec,
            history_kline_window_sec=history_kline_window_sec,
            history_kline_max_calls=history_kline_max_calls,
            **controls,
            diagnostics=diagnostics,
        )
        snapshot = compute_realized_volatility_snapshot(data)
        if snapshot.status == "ok":
            return snapshot
        return RealizedVolatilitySnapshot(
            rv_20=snapshot.rv_20,
            rv_60=snapshot.rv_60,
            rv_120=snapshot.rv_120,
            rv_estimate=snapshot.rv_estimate,
            sample_count=snapshot.sample_count,
            status="missing",
            reason=snapshot.reason or "history_kline_unusable",
        )
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        return RealizedVolatilitySnapshot(
            status="error",
            reason=f"{type(exc).__name__}: {exc}",
        )


def _normalize_expiration_dates(
    values: Iterable[str] | None,
) -> dict[str, date]:
    normalized: dict[str, date] = {}
    for value in values or ():
        raw = str(value or "").strip()[:10]
        try:
            parsed = date.fromisoformat(raw)
        except ValueError:
            continue
        normalized[parsed.isoformat()] = parsed
    return dict(sorted(normalized.items()))


def _rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict) and isinstance(value.get("rows"), list):
        value = value["rows"]
    if isinstance(value, list):
        return [dict(item) for item in value if isinstance(item, dict)]
    if hasattr(value, "to_dict"):
        try:
            rows = value.to_dict("records")
        except Exception:
            return []
        return [dict(item) for item in rows if isinstance(item, dict)]
    return []


def _validate_port_calendar_receipt(
    response: Any,
    *,
    market: str,
    query_start: date,
    query_end: date,
    expected_source: str | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(response, Mapping):
        raise ValueError("trading calendar receipt must be a mapping")
    if (
        response.get("retcode") != 0
        or response.get("coverage_complete") is not True
        or response.get("pagination_complete") is not True
    ):
        raise ValueError("trading calendar receipt incomplete or failed")
    page_count = response.get("page_count")
    if isinstance(page_count, bool) or not isinstance(page_count, int) or page_count < 1:
        raise ValueError("trading calendar receipt page_count invalid")
    if response.get("stale") is True or response.get("fallback_cache") is True:
        raise ValueError("trading calendar receipt is stale or fallback cache")
    for err_key in ("error_code", "error_message", "error", "error_class"):
        if str(response.get(err_key) or "").strip():
            raise ValueError(f"trading calendar receipt reported error ({err_key})")
    rec_market = str(response.get("market") or "").strip().upper()
    if rec_market and rec_market != str(market).strip().upper():
        raise ValueError(f"trading calendar market mismatch: {rec_market} != {market}")
    if "market" in response and not rec_market:
        raise ValueError("trading calendar receipt missing market")
    rec_start = str(response.get("start") or "").strip()
    rec_end = str(response.get("end") or "").strip()
    if rec_start and rec_start != query_start.isoformat():
        raise ValueError(f"trading calendar start mismatch: {rec_start} != {query_start.isoformat()}")
    if rec_end and rec_end != query_end.isoformat():
        raise ValueError(f"trading calendar end mismatch: {rec_end} != {query_end.isoformat()}")
    if expected_source:
        rec_source = str(response.get("source") or "").strip()
        if rec_source and rec_source != str(expected_source).strip():
            raise ValueError(f"trading calendar source mismatch: {rec_source} != {expected_source}")
    raw_rows = response.get("rows")
    if not isinstance(raw_rows, list) or any(not isinstance(row, Mapping) for row in raw_rows):
        raise ValueError("trading calendar rows must be a list of mappings")
    normalized = [dict(row) for row in raw_rows]
    for row in normalized:
        day_text = _calendar_row_date(row)
        try:
            day_val = date.fromisoformat(day_text)
        except ValueError as exc:
            raise ValueError(f"trading calendar row date invalid: {day_text!r}") from exc
        if day_val.isoformat() != day_text or not (query_start <= day_val <= query_end):
            raise ValueError("trading calendar row is outside requested range")
    return normalized


def _provider_calendar_rows(gateway: Any, *, market: str, trading_year: int,
        start: date, end: date, facts_cache: dict[str, Any] | None, cache_key: str,
        deadline: float | None, cancelled: Callable[[], bool] | None,
        accepts_rows: Callable[[list[dict[str, Any]]], bool] | None = None,
        _shared_read: bool = False,
        quote_port: Any | None = None,
        quote_session: Any | None = None,
        expected_source: str | None = None,
) -> list[dict[str, Any]]:
    shared = facts_cache.get("shared_calendar") if facts_cache is not None else None
    if shared is not None:
        with shared["lock"]:
            check_fetch_control(deadline, cancelled)
            return _provider_calendar_rows(
                gateway, market=market, trading_year=trading_year, start=start, end=end,
                facts_cache=shared, cache_key=cache_key, deadline=deadline, cancelled=cancelled,
                accepts_rows=accepts_rows, _shared_read=True,
                quote_port=quote_port, quote_session=quote_session,
                expected_source=expected_source,
            )
    cached = facts_cache.get(cache_key) if facts_cache is not None else None
    if not isinstance(cached, dict) or cached.get("market") != market or cached.get("trading_year") != trading_year:
        cached = None
    rows = list(cached["rows"]) if cached else []
    ranges = [(start, end)]
    if cached:
        ranges = []
        if start < cached["start"]:
            ranges.append((start, cached["start"] - timedelta(days=1)))
        if end > cached["end"]:
            ranges.append((cached["end"] + timedelta(days=1), end))
    cacheable = True
    is_future_calendar = cache_key == "calendar_future" or cache_key.startswith("calendar_future:")
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    for query_start, query_end in ranges:
        check_fetch_control(deadline, cancelled)
        used_port = False
        try:
            if facts_cache is not None and "diagnostics" in facts_cache:
                calls = facts_cache["diagnostics"].setdefault("opend_calls", {})
                calls["trading_days"] = calls.get("trading_days", 0) + 1
            if quote_port is not None and quote_session is not None and (
                getattr(quote_port, "provider_name", None) != "opend"
                or hasattr(getattr(quote_session, "raw_session", quote_session), "get_trading_days_with_receipt")
            ):
                used_port = True
                receipt = quote_port.get_trading_days(
                    quote_session,
                    market=market,
                    start=query_start.isoformat(),
                    end=query_end.isoformat(),
                    allow_tabular_rows=True,
                    **controls,
                )
                response = receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
            else:
                response = gateway.get_trading_days(
                    market=market,
                    start=query_start.isoformat(),
                    end=query_end.isoformat(),
                )
        finally:
            check_fetch_control(deadline, cancelled)
        if used_port:
            incoming = _validate_port_calendar_receipt(
                response,
                market=market,
                query_start=query_start,
                query_end=query_end,
                expected_source=expected_source,
            )
        else:
            incoming = _rows(response)
            if is_future_calendar:
                container = response.get("rows") if isinstance(response, dict) else response
                if (not isinstance(container, list) and not hasattr(container, "to_dict")
                        or isinstance(container, list) and any(not isinstance(row, dict) for row in container)):
                    raise ValueError("future trading calendar rows are malformed")
                if any(not query_start.isoformat() <= _calendar_row_date(row) <= query_end.isoformat() for row in incoming):
                    raise ValueError("future trading calendar row is outside requested range")
        from_day, to_day = query_start.isoformat(), query_end.isoformat()
        observed = [row for row in incoming if from_day <= _calendar_row_date(row) <= to_day]
        accepted = accepts_rows(observed) if accepts_rows is not None else bool(_trading_calendar_dates(observed))
        if not accepted:
            cacheable = False
        rows.extend(incoming)
    if facts_cache is not None and ranges and cacheable:
        # A response must pass full semantic validation before committing coverage.
        facts_cache[cache_key] = {"market": market, "trading_year": trading_year,
            "start": min(start, cached["start"]) if cached else start,
            "end": max(end, cached["end"]) if cached else end, "rows": rows}
    return [row for row in rows if start.isoformat() <= _calendar_row_date(row) <= end.isoformat()]


def _calendar_row_date(row: dict[str, Any]) -> str:
    return str(row.get("time") or row.get("date") or row.get("trade_date") or "").strip()[:10]


def _scheduled_calendar(market: str, year: int) -> tuple[dict[date, str], dict[str, Any]]:
    reviewed = load_reviewed_scheduled_calendar(market, year)
    if reviewed is None:
        raise KeyError((market, year))
    return dict(reviewed.sessions), {
        "source": reviewed.source,
        "dataset_version": reviewed.dataset_version,
        "dataset_hash": reviewed.dataset_hash,
        "source_document": dict(reviewed.source_document),
        "attested_coverage_start": reviewed.coverage_start.isoformat(),
        "attested_coverage_end": reviewed.coverage_end.isoformat(),
        "session_type_granularity": "full_or_half",
        "scheduled_session_count": len(reviewed.sessions),
        "input_hash": reviewed.input_hash,
    }


def _future_calendar_agrees(rows: list[dict[str, Any]], schedule: dict[date, str]) -> bool:
    seen = {}
    for row in rows:
        try:
            day = date.fromisoformat(_calendar_row_date(row))
        except ValueError:
            return False
        raw_kind = row.get("trade_date_type")
        kind = str(raw_kind).strip().upper() if isinstance(raw_kind, str) else ""
        if day in seen and seen[day] != kind:
            return False
        seen[day] = kind
        declared = {"WHOLE": "WHOLE", "MORNING": "HALF", "AFTERNOON": "HALF", "NON_TRADING": None}
        if kind not in declared or schedule.get(day) != declared[kind]:
            return False
    return True


def _trading_calendar_dates(value: Any) -> list[date]:
    dates: set[date] = set()
    for row in _rows(value):
        raw = str(
            row.get("time")
            or row.get("date")
            or row.get("trade_date")
            or ""
        ).strip()[:10]
        raw_kind = row.get("trade_date_type")
        kind = "" if raw_kind is None else str(raw_kind).strip().upper()
        if kind == "NON_TRADING":
            continue
        if kind not in {"", "WHOLE", "MORNING", "AFTERNOON", "TRADING"}:
            raise ValueError("unknown trading calendar date type")
        try:
            dates.add(date.fromisoformat(raw))
        except ValueError:
            continue
    return sorted(dates)


def _fetch_qfq_history_rows(
    gateway: Any,
    *,
    underlier_code: str,
    start: date,
    end: date,
    base_dir: Path | None,
    history_kline_max_wait_sec: float,
    history_kline_window_sec: float,
    history_kline_max_calls: int,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    diagnostics: dict[str, Any] | None = None,
    quote_port: Any | None = None,
    quote_session: Any | None = None,
    expected_source: str | None = None,
) -> list[dict[str, Any]]:
    check_fetch_control(deadline, cancelled)
    if quote_port is not None and quote_session is not None:
        series = quote_port.fetch_historical_closes(
            quote_session,
            code=str(underlier_code),
            start=start.isoformat(),
            end=end.isoformat(),
            adjusted=True,
            fields=["time_key", "open", "high", "low", "close"],
            max_count=300,
            base_dir=base_dir,
            max_wait_sec=history_kline_max_wait_sec,
            window_sec=history_kline_window_sec,
            max_calls=history_kline_max_calls,
            deadline=deadline,
            cancelled=cancelled,
            diagnostics=diagnostics,
        )
        if getattr(series, "pagination_complete", False) is not True:
            raise RuntimeError("history kline pagination incomplete")
        series_code = str(getattr(series, "code", "") or "").strip()
        if series_code != str(underlier_code).strip():
            raise ValueError(f"QFQ history series code mismatch: {series_code!r} != {underlier_code!r}")
        series_autype = str(getattr(series, "autype", "") or "").strip().upper()
        if series_autype != "QFQ":
            raise ValueError(f"QFQ history series autype mismatch: {series_autype!r} != 'QFQ'")
        if expected_source:
            series_source = str(getattr(series, "source", "") or "").strip()
            if series_source != str(expected_source).strip():
                raise ValueError(
                    f"QFQ history series source mismatch: {series_source!r} != {expected_source!r}"
                )
        raw_rows = [dict(row) for row in getattr(series, "rows", ())]
        if any(
            not isinstance(row.get("code"), str)
            or not row["code"]
            or row["code"] != underlier_code
            for row in raw_rows
        ):
            raise ValueError("QFQ history security identity invalid")
        return _normalize_history_rows(
            raw_rows,
            start=start,
            completed_before=end,
        )
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    raw_rows: list[dict[str, Any]] = []
    page_req_key = None
    for _ in range(20):
        check_fetch_control(deadline, cancelled)
        def call(page_req_key=page_req_key):
            check_fetch_control(deadline, cancelled)
            if diagnostics is not None:
                calls = diagnostics.setdefault("opend_calls", {})
                calls["history_kline"] = calls.get("history_kline", 0) + 1
            return gateway.request_history_kline(
                code=str(underlier_code),
                start=start.isoformat(),
                end=end.isoformat(),
                ktype="K_DAY",
                autype=QFQ_HISTORY_AUTYPE,
                fields=["time_key", "open", "high", "low", "close"],
                max_count=300,
                page_req_key=page_req_key,
            )
        try:
            result = (
                rate_limited_market_call(
                    base_dir=base_dir,
                    endpoint="history_kline",
                    max_wait_sec=history_kline_max_wait_sec,
                    window_sec=history_kline_window_sec,
                    max_calls=history_kline_max_calls,
                    call=call,
                    **controls,
                    **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                )
                if base_dir is not None
                else call()
            )
        finally:
            check_fetch_control(deadline, cancelled)
        check_fetch_control(deadline, cancelled)
        chunk = result.get("data") if isinstance(result, dict) else result
        if isinstance(chunk, dict) and isinstance(chunk.get("rows"), list):
            chunk = chunk["rows"]
        if hasattr(chunk, "to_dict"):
            chunk = chunk.to_dict("records")
        if chunk is None:
            chunk = []
        if not isinstance(chunk, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("code"), str)
            or not row["code"]
            or row["code"] != underlier_code
            for row in chunk
        ):
            raise ValueError("QFQ history security identity invalid")
        raw_rows.extend(chunk)
        next_key = result.get("page_req_key") if isinstance(result, dict) else None
        if next_key in (None, ""):
            break
        if next_key == page_req_key:
            raise RuntimeError("history kline pagination did not advance")
        page_req_key = next_key
    else:
        raise RuntimeError("history kline pagination exceeded 20 pages")
    return _normalize_history_rows(
        raw_rows,
        start=start,
        completed_before=end,
    )


def _normalize_history_rows(
    rows: Iterable[dict[str, Any]],
    *,
    start: date,
    completed_before: date,
) -> list[dict[str, Any]]:
    by_date: dict[date, dict[str, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_date = str(
            row.get("time_key")
            or row.get("time")
            or row.get("date")
            or row.get("trade_date")
            or ""
        ).strip()[:10]
        try:
            session = date.fromisoformat(raw_date)
        except ValueError:
            continue
        close = _first_float(row, "close", "close_price")
        if (
            session < start
            or session >= completed_before
            or close is None
            or close <= 0
        ):
            continue
        existing = by_date.get(session)
        if existing is not None and not math.isclose(
            existing["close"],
            close,
            rel_tol=0.0,
            abs_tol=1e-12,
        ):
            raise RuntimeError(f"conflicting QFQ close for {session.isoformat()}")
        entry: dict[str, float] = {"close": float(close)}
        open_px = _first_float(row, "open", "open_price")
        high_px = _first_float(row, "high", "high_price")
        low_px = _first_float(row, "low", "low_price")
        if open_px is not None and open_px > 0:
            entry["open"] = float(open_px)
        if high_px is not None and high_px > 0:
            entry["high"] = float(high_px)
        if low_px is not None and low_px > 0:
            entry["low"] = float(low_px)
        if existing is not None:
            for k in ("open", "high", "low"):
                if k not in entry and k in existing:
                    entry[k] = existing[k]
        by_date[session] = entry
    return [
        {"date": session.isoformat(), **by_date[session]}
        for session in sorted(by_date)
    ]


def _load_refresh_qfq_history(
    gateway: Any,
    *,
    market: str,
    underlier_code: str,
    trading_day: date,
    history_start: date,
    base_dir: Path | None,
    history_kline_max_wait_sec: float,
    history_kline_window_sec: float,
    history_kline_max_calls: int,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    facts_cache: dict[str, Any] | None = None,
    provider_source: str = "opend",
    quote_port: Any | None = None,
    quote_session: Any | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    check_fetch_control(deadline, cancelled)
    source_tag = str(provider_source or "opend").strip() or "opend"
    history_cache_key = "history" if source_tag == "opend" else f"history:{source_tag}"
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    diagnostics = facts_cache.get("diagnostics") if facts_cache is not None else None
    cached_fact = facts_cache.get(history_cache_key) if facts_cache is not None else None
    if cached_fact is not None:
        covered_start, cached_rows, evidence = cached_fact
        if history_start < covered_start:
            prefix = _fetch_qfq_history_rows(
                gateway, underlier_code=underlier_code, start=history_start, end=covered_start,
                base_dir=base_dir, history_kline_max_wait_sec=history_kline_max_wait_sec,
                history_kline_window_sec=history_kline_window_sec,
                history_kline_max_calls=history_kline_max_calls, diagnostics=diagnostics,
                quote_port=quote_port, quote_session=quote_session, **controls,
            )
            cached_rows = [*prefix, *cached_rows]
            covered_start = history_start
        check_fetch_control(deadline, cancelled)
        required_rows = _normalize_history_rows(cached_rows, start=history_start, completed_before=trading_day)
        evidence = {**evidence, "session_count": len(required_rows), "input_hash": _hash_values(required_rows)}
        facts_cache[history_cache_key] = (covered_start, cached_rows, evidence)
        return required_rows, evidence
    cache_path = (
        qfq_history_cache_path(
            base_dir,
            market=market,
            underlier_code=underlier_code,
            provider_source=source_tag,
        )
        if base_dir is not None
        else None
    )
    cached_rows, cached_covered_from = _load_qfq_history_cache(
        cache_path,
        market=market,
        underlier_code=underlier_code,
        completed_before=trading_day,
        provider_source=source_tag,
    )
    cached_dates = [date.fromisoformat(str(item["date"])) for item in cached_rows]
    cache_lacks_required_horizon = bool(
        cached_dates
        and (
            cached_covered_from is None
            or cached_covered_from > history_start
        )
    )
    refresh_start = history_start
    if len(cached_dates) >= QFQ_RECHECK_SESSIONS and not cache_lacks_required_horizon:
        refresh_start = max(history_start, cached_dates[-QFQ_RECHECK_SESSIONS])
    refreshed = _fetch_qfq_history_rows(
        gateway,
        underlier_code=underlier_code,
        start=refresh_start,
        end=trading_day,
        base_dir=base_dir,
        history_kline_max_wait_sec=history_kline_max_wait_sec,
        history_kline_window_sec=history_kline_window_sec,
        history_kline_max_calls=history_kline_max_calls,
        **controls,
        diagnostics=diagnostics,
        quote_port=quote_port,
        quote_session=quote_session,
        expected_source=source_tag,
    )
    revision_detected = _history_revision_detected(
        cached_rows,
        refreshed,
        overlap_start=refresh_start,
    )
    if revision_detected and refresh_start > history_start:
        refresh_start = history_start
        refreshed = _fetch_qfq_history_rows(
            gateway,
            underlier_code=underlier_code,
            start=history_start,
            end=trading_day,
            base_dir=base_dir,
            history_kline_max_wait_sec=history_kline_max_wait_sec,
            history_kline_window_sec=history_kline_window_sec,
            history_kline_max_calls=history_kline_max_calls,
            **controls,
            diagnostics=diagnostics,
            quote_port=quote_port,
            quote_session=quote_session,
            expected_source=source_tag,
        )
    cached_merged = _merge_history_rows(
        ([] if revision_detected else cached_rows),
        refreshed,
        replace_from=(date.min if revision_detected else refresh_start),
        completed_before=trading_day,
    )
    required_rows = _normalize_history_rows(
        cached_merged,
        start=history_start,
        completed_before=trading_day,
    )
    cache_status = "disabled"
    covered_from = (
        history_start
        if revision_detected or cached_covered_from is None
        else min(cached_covered_from, history_start)
    )
    check_fetch_control(deadline, cancelled)
    if cache_path is not None:
        atomic_write_json(
            cache_path,
            {
                "schema_version": QFQ_HISTORY_CACHE_SCHEMA,
                "source": source_tag,
                "market": market,
                "underlier_code": underlier_code,
                "autype": QFQ_HISTORY_AUTYPE,
                "covered_from": covered_from.isoformat(),
                "completed_before": trading_day.isoformat(),
                "rows": cached_merged,
                "rows_hash": _hash_values(cached_merged),
            },
            sort_keys=True,
        )
        cache_status = "refreshed" if cached_rows else "created"
    cache_identity = (
        f"{market}:{underlier_code}:{QFQ_HISTORY_AUTYPE}"
        if source_tag == "opend"
        else f"{source_tag}:{market}:{underlier_code}:{QFQ_HISTORY_AUTYPE}"
    )
    evidence = {
        "status": "ok",
        "source": source_tag,
        "market": market,
        "underlier_code": underlier_code,
        "autype": QFQ_HISTORY_AUTYPE,
        "cache_identity": cache_identity,
        "cache_status": cache_status,
        "refresh_start": refresh_start.isoformat(),
        "completed_before": trading_day.isoformat(),
        "revision_detected": revision_detected,
        "session_count": len(required_rows),
        "input_hash": _hash_values(required_rows),
        "cached_session_count": len(cached_merged),
        "cache_hash": _hash_values(cached_merged),
    }
    check_fetch_control(deadline, cancelled)
    if facts_cache is not None:
        facts_cache[history_cache_key] = (history_start, required_rows, dict(evidence))
    return required_rows, evidence


def _load_qfq_history_cache(
    path: Path | None,
    *,
    market: str,
    underlier_code: str,
    completed_before: date,
    provider_source: str = "opend",
) -> tuple[list[dict[str, Any]], date | None]:
    if path is None or not path.exists():
        return [], None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return [], None
    expected_source = str(provider_source or "opend").strip().lower() or "opend"
    raw_source = str(payload.get("source") or "opend").strip().lower() or "opend"
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != QFQ_HISTORY_CACHE_SCHEMA
        or raw_source != expected_source
        or str(payload.get("market") or "").strip().upper() != market
        or str(payload.get("underlier_code") or "").strip().upper()
        != underlier_code.upper()
        or str(payload.get("autype") or "").strip().upper()
        != QFQ_HISTORY_AUTYPE
        or not isinstance(payload.get("rows"), list)
        or payload.get("rows_hash") != _hash_values(payload.get("rows"))
    ):
        return [], None
    try:
        covered_from = date.fromisoformat(str(payload.get("covered_from") or ""))
    except ValueError:
        covered_from = None
    return (
        _normalize_history_rows(
            payload["rows"],
            start=date.min,
            completed_before=completed_before,
        ),
        covered_from,
    )


def _history_revision_detected(
    cached: list[dict[str, Any]],
    refreshed: list[dict[str, Any]],
    *,
    overlap_start: date,
) -> bool:
    cached_map = {
        str(item.get("date")): float(item["close"])
        for item in cached
        if date.fromisoformat(str(item.get("date"))) >= overlap_start
    }
    refreshed_map = {
        str(item.get("date")): float(item["close"])
        for item in refreshed
    }
    overlap = set(cached_map).intersection(refreshed_map)
    return any(
        not math.isclose(
            cached_map[key],
            refreshed_map[key],
            rel_tol=0.0,
            abs_tol=1e-12,
        )
        for key in overlap
    )


def _merge_history_rows(
    cached: list[dict[str, Any]],
    refreshed: list[dict[str, Any]],
    *,
    replace_from: date,
    completed_before: date,
) -> list[dict[str, Any]]:
    retained = [
        item
        for item in cached
        if date.fromisoformat(str(item["date"])) < replace_from
    ]
    return _normalize_history_rows(
        [*retained, *refreshed],
        start=date.min,
        completed_before=completed_before,
    )


def _compute_term_matched_observations(
    *,
    expiration_dates: dict[str, date],
    trading_day: date,
    calendar_dates: list[date],
    calendar_coverage_end: date,
    history_rows: list[dict[str, Any]],
    diagnostic: RealizedVolatilitySnapshot,
) -> dict[str, TermMatchedRVObservation]:
    close_by_date = {
        date.fromisoformat(str(item["date"])): float(item["close"])
        for item in history_rows
    }
    completed_sessions = [item for item in calendar_dates if item < trading_day]
    observations: dict[str, TermMatchedRVObservation] = {}
    for expiration, expiration_date in expiration_dates.items():
        if expiration_date > calendar_coverage_end:
            observations[expiration] = _missing_term_observation(
                expiration=expiration,
                reason="calendar_coverage_incomplete",
                remaining_sessions=None,
                lookback_sessions=None,
            )
            continue
        remaining = [
            item
            for item in calendar_dates
            if trading_day <= item <= expiration_date
        ]
        remaining_count = len(remaining)
        lookback = max(20, remaining_count)
        legacy = realized_volatility_estimate_for_dte(
            dte=(expiration_date - trading_day).days,
            rv_20=diagnostic.rv_20,
            rv_60=diagnostic.rv_60,
            rv_120=diagnostic.rv_120,
        )
        if expiration_date < trading_day or not remaining:
            observations[expiration] = _missing_term_observation(
                expiration=expiration,
                reason="future_trading_sessions_missing",
                remaining_sessions=remaining_count,
                lookback_sessions=lookback,
                legacy_weighted_rv=legacy,
            )
            continue
        required_sessions = completed_sessions[-(lookback + 1) :]
        if len(required_sessions) < lookback + 1:
            observations[expiration] = _missing_term_observation(
                expiration=expiration,
                reason="historical_calendar_horizon_insufficient",
                remaining_sessions=remaining_count,
                lookback_sessions=lookback,
                legacy_weighted_rv=legacy,
            )
            continue
        missing_sessions = tuple(
            item.isoformat()
            for item in required_sessions
            if item not in close_by_date
        )
        if missing_sessions:
            observations[expiration] = _missing_term_observation(
                expiration=expiration,
                reason="qfq_history_session_gap",
                remaining_sessions=remaining_count,
                lookback_sessions=lookback,
                missing_sessions=missing_sessions,
                legacy_weighted_rv=legacy,
            )
            continue
        input_rows = [
            {"date": item.isoformat(), "close": close_by_date[item]}
            for item in required_sessions
        ]
        returns = [
            math.log(float(cur["close"]) / float(prev["close"]))
            for prev, cur in zip(input_rows[:-1], input_rows[1:])
        ]
        rv = _annualized_std(returns)
        if rv is None:
            observations[expiration] = _missing_term_observation(
                expiration=expiration,
                reason="term_matched_returns_insufficient",
                remaining_sessions=remaining_count,
                lookback_sessions=lookback,
                legacy_weighted_rv=legacy,
            )
            continue
        rounded_rv = _round_optional(rv)
        jump_diag = evaluate_rv_jump_contamination(
            returns,
            return_dates=[str(item["date"]) for item in input_rows[1:]],
        )
        observations[expiration] = TermMatchedRVObservation(
            schema_version=TERM_MATCHED_RV_SCHEMA,
            expiration=expiration,
            status="ok",
            reason=None,
            term_matched_rv=rounded_rv,
            remaining_sessions=remaining_count,
            lookback_sessions=lookback,
            input_start=str(input_rows[0]["date"]),
            input_end=str(input_rows[-1]["date"]),
            input_close_session_count=len(input_rows),
            input_return_count=len(returns),
            input_hash=_hash_values(input_rows),
            legacy_weighted_rv=legacy,
            shadow_difference=(
                _round_optional(float(rounded_rv) - float(legacy))
                if rounded_rv is not None and legacy is not None
                else None
            ),
            rv_jump_contaminated=bool(jump_diag["rv_jump_contaminated"]),
            rv_jump_max_var_share=jump_diag["rv_jump_max_var_share"],
            rv_jump_cleaned_rv=jump_diag["rv_jump_cleaned_rv"],
            rv_jump_inflation_ratio=jump_diag["rv_jump_inflation_ratio"],
            rv_jump_peak_date=jump_diag["rv_jump_peak_date"],
            rv_jump_peak_return=jump_diag["rv_jump_peak_return"],
        )
    return observations


def _missing_term_observation(
    *,
    expiration: str,
    reason: str,
    remaining_sessions: int | None,
    lookback_sessions: int | None,
    missing_sessions: tuple[str, ...] = (),
    legacy_weighted_rv: float | None = None,
) -> TermMatchedRVObservation:
    return TermMatchedRVObservation(
        schema_version=TERM_MATCHED_RV_SCHEMA,
        expiration=expiration,
        status="data_unavailable",
        reason=reason,
        term_matched_rv=None,
        remaining_sessions=remaining_sessions,
        lookback_sessions=lookback_sessions,
        input_start=None,
        input_end=None,
        input_close_session_count=0,
        input_return_count=0,
        input_hash=None,
        missing_sessions=missing_sessions,
        legacy_weighted_rv=legacy_weighted_rv,
    )


def _unavailable_term_snapshot(
    expiration_dates: dict[str, date],
    *,
    reason: str,
    calendar_evidence: dict[str, Any] | None = None,
    history_evidence: dict[str, Any] | None = None,
) -> RealizedVolatilitySnapshot:
    return RealizedVolatilitySnapshot(
        status="error",
        reason=reason,
        term_matched={
            expiration: _missing_term_observation(
                expiration=expiration,
                reason=reason,
                remaining_sessions=None,
                lookback_sessions=None,
            )
            for expiration in expiration_dates
        },
        qfq_history_evidence=dict(history_evidence or {}),
        trading_calendar_evidence=dict(calendar_evidence or {}),
    )


def _hash_values(value: Any) -> str:
    canonical = json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _close_prices(rows: Iterable[dict[str, Any]] | pd.DataFrame | Any) -> list[float]:
    if hasattr(rows, "to_dict"):
        try:
            raw_rows = rows.to_dict("records")
        except Exception:
            raw_rows = []
    elif isinstance(rows, list):
        raw_rows = rows
    else:
        raw_rows = []

    closes: list[float] = []
    for row in raw_rows:
        if not isinstance(row, dict):
            continue
        value = _first_float(row, "close", "close_price", "last_close", "price")
        if value is not None and value > 0:
            closes.append(float(value))
    return closes


def _first_float(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key not in row:
            continue
        try:
            value = row.get(key)
            if value in (None, ""):
                continue
            parsed = float(value)
        except Exception:
            continue
        if math.isfinite(parsed):
            return parsed
    return None


def _annualized_std(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(max(0.0, variance)) * math.sqrt(TRADING_DAYS_PER_YEAR)


def _round_optional(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 6)


def realized_volatility_weights_for_dte(dte: int | float) -> tuple[tuple[int, float], ...]:
    try:
        dte_value = int(dte)
    except (TypeError, ValueError) as exc:
        raise ValueError("dte must be an integer in [1, 90]") from exc
    if dte_value <= 0 or dte_value > 90:
        raise ValueError("dte must be in [1, 90]")
    for upper_bound, weights in RV_DTE_WEIGHTS:
        if dte_value <= upper_bound:
            return weights
    raise ValueError("dte must be in [1, 90]")


def realized_volatility_estimate_for_dte(
    *,
    dte: int | float,
    rv_20: float | None,
    rv_60: float | None,
    rv_120: float | None,
) -> float | None:
    values = {20: rv_20, 60: rv_60, 120: rv_120}
    try:
        weights = realized_volatility_weights_for_dte(dte)
    except ValueError:
        return None
    weighted = 0.0
    for window, weight in weights:
        value = values.get(window)
        if value is None or not math.isfinite(float(value)) or float(value) <= 0:
            return None
        weighted += float(value) * float(weight)
    return _round_optional(weighted)
