from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timezone
from pathlib import Path
import time
from typing import Any, Callable, Mapping

from src.application.opening_quote_evidence import (
    OpeningUnderlierObservation,
    normalize_underlier_observation,
)
from src.application.opend_call_coordinator import rate_limited_opend_call
from src.application.opend_fetch_config import (
    DEFAULT_OPEND_BATCH_MARKET_SNAPSHOT,
    OpenDEndpointRateLimit,
    OpenDFetchLimits,
)
from src.application.opend_utils import normalize_underlier
from src.application.option_chain_fetching import classify_option_chain_error
from src.application.plugin_runtime import PluginUnavailableError
from src.infrastructure.futu_gateway import build_ready_futu_quote_gateway, retry_futu_gateway_call
from src.infrastructure.fetch_control import check_fetch_control
from src.infrastructure.tabular_records import dataframe_records
from src.infrastructure.opend_retcodes import classify_opend_error


@dataclass(frozen=True)
class OpenDUnderlierObservation(OpeningUnderlierObservation):
    fetch_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    snapshot_requested_at_utc: str | None = None
    snapshot_received_at_utc: str | None = None
    raw_snapshot_diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        # Provider diagnostics travel separately from the frozen business contract.
        return {item.name: getattr(self, item.name) for item in fields(OpeningUnderlierObservation)}


_UNDERLIER_RAW_DIAGNOSTIC_FIELDS = (
    "last_price",
    "bid_price",
    "ask_price",
    "bid_vol",
    "ask_vol",
    "prev_close_price",
    "open_price",
    "volume",
    "turnover",
)


def _extract_raw_snapshot_diagnostics(row: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in _UNDERLIER_RAW_DIAGNOSTIC_FIELDS:
        if key not in row:
            continue
        raw = row.get(key)
        # Preserve missing markers and invalid values for fail-closed valuation
        # checks; never turn a dirty supplied quantity into an absent one.
        if raw is None or isinstance(raw, (str, bool, int, float)):
            out[key] = raw if not isinstance(raw, float) or math.isfinite(raw) else str(raw)
        else:
            out[key] = str(raw)
    return out


REPO_ROOT = Path(__file__).resolve().parents[2]

SNAPSHOT_KEEP_COLUMNS = [
    "code",
    "last_price",
    "bid_price",
    "ask_price",
    "ask_vol",
    "bid_vol",
    "volume",
    "option_open_interest",
    "option_implied_volatility",
    "option_delta",
    "option_gamma",
    "option_theta",
    "option_vega",
    "option_rho",
    "option_contract_multiplier",
    "option_contract_size",
    "lot_size",
    "price_spread",
    "stock_owner",
    "stock_type",
    "suspension",
    "sec_status",
    "open_interest",
    "implied_volatility",
    "delta",
    "gamma",
    "theta",
    "vega",
    "rho",
    "bid",
    "ask",
    "effective_at_ms",
    "snapshot_time_ms",
    "timestamp_ms",
    "update_time_ms",
    "timestamp",
    "update_time",
    "data_time",
    "time",
]


@dataclass(frozen=True)
class MarketSnapshotFetchResult:
    snap_map: dict[str, dict[str, Any]]
    errors: list[dict[str, Any]]
    requested_codes: frozenset[str]
    returned_codes: frozenset[str]
    missing_codes: frozenset[str]
    unexpected_codes: frozenset[str]
    complete: bool
    fallback_filled: int = 0
    fallback_failed: int = 0
    opend_call_count: int = 0
    requested_at_utc: str | None = None
    received_at_utc: str | None = None
    code_receipts: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    batch_receipts: tuple[dict[str, Any], ...] = ()
    provider_responses: tuple[dict[str, Any], ...] = ()
    attempt_errors: tuple[dict[str, Any], ...] = ()

    @property
    def requested_codes_count(self) -> int:
        return len(self.requested_codes)

    @property
    def returned_codes_count(self) -> int:
        return len(self.returned_codes)

    @property
    def missing_codes_count(self) -> int:
        return len(self.missing_codes)

    @property
    def unexpected_codes_count(self) -> int:
        return len(self.unexpected_codes)


def trading_calendar_dates(receipt: Any, *, start: date, end: date, allow_empty: bool = False) -> list[str]:
    # Live option quotes don't need the closed-market performance module.
    from domain.domain.performance.strategy_evaluation import trading_calendar_dates as resolve_dates

    return resolve_dates(receipt, start=start, end=end, allow_empty=allow_empty)


def _capture_snapshot_provider_response(result, receipts, provider_responses):
    response = {"batch_receipt_index": len(receipts) - 1, "rows": None, "capture_error": None}
    provider_responses.append(response)
    try:
        response["rows"] = [] if result is None else dataframe_records(result)
    except Exception as exc:
        # Capturing extra provider fields must not change the quote owner's result.
        response["capture_error"] = type(exc).__name__


def _record_snapshot_call(
    gateway, codes, receipts, *, stage, batch_start, provider_responses,
    deadline=None, cancelled=None,
):
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    receipt = {
        "stage": stage,
        "batch_start": batch_start,
        "requested_codes": list(codes),
        "provider_call_started": False,
        "requested_at_utc": None,
        "received_at_utc": None,
        "status": "failed",
        "error_code": None,
    }
    receipts.append(receipt)

    def before_request():
        receipt["provider_call_started"] = True
        receipt["requested_at_utc"] = datetime.now(timezone.utc).isoformat()

    try:
        guarded_request = getattr(gateway, "get_snapshot_with_request_hook", None)
        if callable(guarded_request):
            result = guarded_request(codes, before_request=before_request, **controls)
        else:
            before_request()
            result = gateway.get_snapshot(codes, **controls)
        receipt["received_at_utc"] = datetime.now(timezone.utc).isoformat()
        receipt["status"] = "empty" if result is None or result.empty else "received"
        if provider_responses is not None:
            _capture_snapshot_provider_response(result, receipts, provider_responses)
        return result
    except BaseException as exc:
        receipt["error_code"] = type(exc).__name__
        receipt["message"] = str(exc)
        raise
    finally:
        if receipt["provider_call_started"] and receipt["received_at_utc"] is None:
            receipt["received_at_utc"] = datetime.now(timezone.utc).isoformat()


_SPOT_PRICE_FIELDS = ("last_price", "price", "cur_price", "close_price_5min", "open_price", "prev_close_price")


def get_spot_opend_quote(
    gateway: Any,
    underlier_code: str,
    *,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    errors: list[dict[str, Any]] | None = None,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    metrics: dict[str, Any] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    """Return the selected spot price with the field identity that supplied it.

    The fallback order is unchanged; callers that need to classify an estimate
    (``prev_close_price``) must use this instead of the bare-float facade.
    """
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    snapshot_limit = OpenDFetchLimits.from_flat_kwargs(
        snapshot_max_wait_sec=snapshot_max_wait_sec,
        snapshot_window_sec=snapshot_window_sec,
        snapshot_max_calls=snapshot_max_calls,
    ).market_snapshot
    requested_at: str | None = None
    received_at: str | None = None
    try:

        def _call_snapshot() -> Any:
            nonlocal requested_at, received_at
            _increment_metric(metrics, "spot_snapshot_opend_calls")
            _increment_metric(metrics, "spot_snapshot_requested_codes")
            check_fetch_control(deadline, cancelled)
            requested_at = datetime.now(timezone.utc).isoformat()
            try:
                result = gateway.get_snapshot([underlier_code], **controls)
            finally:
                received_at = datetime.now(timezone.utc).isoformat()
                check_fetch_control(deadline, cancelled)
            return result

        if base_dir is not None:
            df = rate_limited_call(
                base_dir=Path(base_dir),
                endpoint="market_snapshot",
                **snapshot_limit.call_kwargs(),
                **controls,
                call=_call_snapshot,
            )
        else:
            df = _call_snapshot()
        if df is None or df.empty:
            _append_opend_observation_error(
                errors,
                stage="underlier_snapshot",
                code=underlier_code,
                error_code="EMPTY_SNAPSHOT",
                message="empty underlier snapshot",
            )
            return None
        row = df.iloc[0]
        for key in _SPOT_PRICE_FIELDS:
            value = _to_float(row.get(key))
            if value is not None and value > 0:
                quote: dict[str, Any] = {"price": value, "price_field": key}
                update_time = row.get("update_time")
                if update_time not in (None, ""):
                    quote["update_time"] = str(update_time)
                if requested_at is not None:
                    quote["_snapshot_requested_at_utc"] = requested_at
                if received_at is not None:
                    quote["_snapshot_received_at_utc"] = received_at
                return quote
        _append_opend_observation_error(
            errors,
            stage="underlier_snapshot",
            code=underlier_code,
            error_code="MISSING_PRICE",
            message="underlier snapshot has no positive price field",
        )
        return None
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        _append_opend_observation_error(
            errors,
            stage="underlier_snapshot",
            code=underlier_code,
            error_code=classify_option_chain_error(exc),
            message=str(exc),
        )
        return None


def get_spot_opend(
    gateway: Any,
    underlier_code: str,
    *,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    errors: list[dict[str, Any]] | None = None,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    metrics: dict[str, Any] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> float | None:
    """Try to get underlying spot from OpenD."""
    quote = get_spot_opend_quote(
        gateway,
        underlier_code,
        base_dir=base_dir,
        snapshot_max_wait_sec=snapshot_max_wait_sec,
        snapshot_window_sec=snapshot_window_sec,
        snapshot_max_calls=snapshot_max_calls,
        errors=errors,
        rate_limited_call=rate_limited_call,
        metrics=metrics,
        deadline=deadline,
        cancelled=cancelled,
    )
    return float(quote["price"]) if quote is not None else None


def get_underlier_observation_opend(
    gateway: Any,
    underlier_code: str,
    *,
    market: str,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    errors: list[dict[str, Any]] | None = None,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    metrics: dict[str, Any] | None = None,
    now_utc: datetime | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> OpeningUnderlierObservation:
    """Fetch one run-scoped OpenD spot observation without fallback prices."""
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}

    snapshot_limit = OpenDFetchLimits.from_flat_kwargs(
        snapshot_max_wait_sec=snapshot_max_wait_sec,
        snapshot_window_sec=snapshot_window_sec,
        snapshot_max_calls=snapshot_max_calls,
    ).market_snapshot

    def _limited(call: Callable[[], Any]) -> Any:
        if base_dir is None:
            return call()
        return rate_limited_call(
            base_dir=Path(base_dir),
            endpoint="market_snapshot",
            **snapshot_limit.call_kwargs(),
            **controls,
            call=call,
        )

    snapshot_row: dict[str, Any] | None = None
    market_state_row: dict[str, Any] | None = None
    try:

        def _snapshot_call() -> Any:
            _increment_metric(metrics, "spot_snapshot_opend_calls")
            _increment_metric(metrics, "spot_snapshot_requested_codes")
            check_fetch_control(deadline, cancelled)
            try:
                result = gateway.get_snapshot([underlier_code], **controls)
            finally:
                check_fetch_control(deadline, cancelled)
            return result

        snapshot = _limited(_snapshot_call)
        snapshot_row = _single_provider_row(snapshot, expected_code=underlier_code)
        if snapshot_row is None:
            _append_opend_observation_error(
                errors,
                stage="underlier_snapshot",
                code=underlier_code,
                error_code="UNDERLIER_SNAPSHOT_INVALID",
                message="underlier snapshot does not contain exactly one requested row",
            )
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        _append_opend_observation_error(
            errors,
            stage="underlier_snapshot",
            code=underlier_code,
            error_code=classify_option_chain_error(exc),
            message=str(exc),
        )

    try:

        def _market_state_call() -> Any:
            _increment_metric(metrics, "spot_market_state_opend_calls")
            _increment_metric(metrics, "spot_market_state_requested_codes")
            check_fetch_control(deadline, cancelled)
            try:
                result = gateway.get_market_state([underlier_code], **controls)
            finally:
                check_fetch_control(deadline, cancelled)
            return result

        market_state = _limited(_market_state_call)
        market_state_row = _single_provider_row(
            market_state,
            expected_code=underlier_code,
        )
        if market_state_row is None:
            _append_opend_observation_error(
                errors,
                stage="underlier_market_state",
                code=underlier_code,
                error_code="UNDERLIER_MARKET_STATE_INVALID",
                message="market-state response does not contain exactly one requested row",
            )
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        _append_opend_observation_error(
            errors,
            stage="underlier_market_state",
            code=underlier_code,
            error_code=classify_option_chain_error(exc),
            message=str(exc),
        )

    return normalize_underlier_observation(
        code=underlier_code,
        market=market,
        snapshot_row=snapshot_row,
        market_state_row=market_state_row,
        now_utc=now_utc,
    )


def get_underlier_observations_opend(
    gateway: Any,
    underlier_codes: list[str],
    *,
    market: str,
    base_dir: Path,
    snapshot_limit: OpenDEndpointRateLimit,
    snapshot_batch_size: int,
    stop_monotonic: float | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    now_utc: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    diagnostics: list[dict[str, Any]] | None = None,
) -> dict[str, OpeningUnderlierObservation]:
    """Fetch exact run-scoped underlier observations in bounded batches."""
    check_fetch_control(deadline, cancelled)
    codes = list(dict.fromkeys(code for raw_code in underlier_codes if (code := str(raw_code or "").strip().upper())))
    batch_size = max(1, int(snapshot_batch_size))
    observations: dict[str, OpeningUnderlierObservation] = {}

    def _limited(call: Callable[[], Any], endpoint_stop: float) -> Any:
        kwargs = snapshot_limit.call_kwargs()
        remaining = endpoint_stop - monotonic()
        if remaining <= 0:
            raise TimeoutError("underlier observation deadline reached")
        kwargs["max_wait_sec"] = min(float(kwargs["max_wait_sec"]), remaining)

        def _call_before_deadline() -> Any:
            if monotonic() >= endpoint_stop:
                raise TimeoutError("underlier observation deadline reached")
            check_fetch_control(deadline, cancelled)
            try:
                return call()
            finally:
                check_fetch_control(deadline, cancelled)
                if monotonic() >= endpoint_stop:
                    raise TimeoutError("underlier observation deadline reached")

        return rate_limited_call(
            base_dir=Path(base_dir),
            endpoint="market_snapshot",
            **kwargs,
            deadline=endpoint_stop,
            cancelled=cancelled,
            call=_call_before_deadline,
        )

    def _fetch(endpoint: str, batch: list[str], endpoint_diagnostics: list[dict[str, Any]]) -> Any:
        started = monotonic()
        endpoint_stop = min(value for value in (started + 30.0, deadline, stop_monotonic) if value is not None)
        evidence: dict[str, Any] = {
            "endpoint": endpoint,
            "attempts": 0,
            "errors": [],
            "stop_reason": "success",
        }
        retry_diagnostics: dict[str, Any] = {}

        def _attempt() -> Any:
            def _provider_call() -> Any:
                evidence["attempts"] += 1
                try:
                    controls = {"deadline": endpoint_stop, "cancelled": cancelled} if deadline is not None or cancelled is not None or stop_monotonic is not None else {}
                    return getattr(gateway, endpoint)(batch, **controls)
                except Exception as exc:
                    evidence["errors"].append(
                        {
                            "attempt": evidence["attempts"],
                            "error_code": classify_option_chain_error(exc),
                            "error_class": type(exc).__name__,
                            "message": str(exc),
                        }
                    )
                    raise

            return _limited(_provider_call, endpoint_stop)

        try:
            return retry_futu_gateway_call(
                endpoint,
                _attempt,
                retry_max_attempts=2,
                retry_time_budget_sec=30.0,
                deadline=endpoint_stop,
                cancelled=cancelled,
                quiet=True,
                diagnostics=retry_diagnostics,
            )
        except Exception as exc:
            evidence.update(
                error_code=classify_option_chain_error(exc),
                error_class=type(exc).__name__,
                message=str(exc),
            )
            if cancelled is not None and cancelled():
                evidence["stop_reason"] = "cancelled"
            elif deadline is not None and monotonic() >= deadline:
                evidence["stop_reason"] = "deadline"
            elif stop_monotonic is not None and monotonic() >= stop_monotonic:
                evidence["stop_reason"] = "stop_monotonic"
            elif monotonic() >= endpoint_stop:
                evidence["stop_reason"] = "time_budget"
            elif retry_diagnostics.get("retry_count", 0) >= 1:
                evidence["stop_reason"] = "max_attempts"
            elif classify_opend_error(exc).is_retryable:
                evidence["stop_reason"] = "time_budget"
            else:
                evidence["stop_reason"] = "non_retryable"
            check_fetch_control(deadline, cancelled)
            return None
        finally:
            evidence["elapsed_sec"] = max(0.0, monotonic() - started)
            endpoint_diagnostics.append(evidence)
            if diagnostics is not None:
                diagnostics.extend({**evidence, "symbol": code} for code in batch)

    for start in range(0, len(codes), batch_size):
        check_fetch_control(deadline, cancelled)
        if stop_monotonic is not None and monotonic() >= stop_monotonic:
            break
        batch = codes[start : start + batch_size]
        endpoint_diagnostics: list[dict[str, Any]] = []
        snapshot_requested_at = now_utc().isoformat()
        snapshot = _fetch("get_snapshot", batch, endpoint_diagnostics)
        snapshot_received_at = now_utc().isoformat()
        market_state = _fetch("get_market_state", batch, endpoint_diagnostics)
        observed_at = now_utc()
        expected_codes = frozenset(batch)
        snapshot_rows = _provider_rows_by_code(
            snapshot,
            expected_codes=expected_codes,
        )
        market_state_rows = _provider_rows_by_code(
            market_state,
            expected_codes=expected_codes,
        )
        for code in batch:
            raw_snapshot_row = snapshot_rows.get(code)
            observation = normalize_underlier_observation(
                code=code,
                market=market,
                snapshot_row=raw_snapshot_row,
                market_state_row=market_state_rows.get(code),
                now_utc=observed_at,
            )
            observations[code] = OpenDUnderlierObservation(
                **observation.to_dict(),
                fetch_diagnostics=[{**item, "symbol": code} for item in endpoint_diagnostics],
                snapshot_requested_at_utc=snapshot_requested_at,
                snapshot_received_at_utc=snapshot_received_at,
                raw_snapshot_diagnostics=_extract_raw_snapshot_diagnostics(raw_snapshot_row),
            )
    return observations


def _provider_rows_by_code(
    value: Any,
    *,
    expected_codes: frozenset[str],
) -> dict[str, dict[str, Any]]:
    if value is None:
        return {}
    rows: list[dict[str, Any]] = []
    if isinstance(value, list):
        rows = [dict(item) for item in value if isinstance(item, dict)]
    elif hasattr(value, "to_dict"):
        try:
            raw_rows = dataframe_records(value)
        except TypeError:
            raw_rows = value.to_dict("records")
        if isinstance(raw_rows, list):
            rows = [dict(item) for item in raw_rows if isinstance(item, dict)]
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        code = str(row.get("code") or "").strip().upper()
        if not code:
            continue
        normalized_rows.append({**row, "code": code})
    indexed: dict[str, dict[str, Any]] = {}
    _merge_snapshot_records(
        records=normalized_rows,
        requested_codes=expected_codes,
        returned_codes=set(),
        duplicate_codes=set(),
        snap_map=indexed,
    )
    return indexed


def _single_provider_row(value: Any, *, expected_code: str) -> dict[str, Any] | None:
    code = str(expected_code or "").strip().upper()
    return _provider_rows_by_code(value, expected_codes=frozenset({code})).get(code)


def _increment_metric(metrics: dict[str, Any] | None, key: str, value: int = 1) -> None:
    if metrics is None:
        return
    try:
        metrics[key] = int(metrics.get(key) or 0) + int(value)
    except Exception:
        metrics[key] = int(value)


def get_underlier_spot_quote(
    symbol: str,
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    gateway = build_ready_futu_quote_gateway(
        host=host,
        port=int(port),
        is_option_chain_cache_enabled=False,
        **controls,
    )
    try:
        effective_base_dir = Path(base_dir) if base_dir is not None else REPO_ROOT
        from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason
        from domain.domain.ledger.position_fields import norm_symbol

        underlier = normalize_underlier(symbol, base_dir=effective_base_dir)
        snapshot_limit = OpenDFetchLimits.from_flat_kwargs(
            snapshot_max_wait_sec=snapshot_max_wait_sec, snapshot_window_sec=snapshot_window_sec,
            snapshot_max_calls=snapshot_max_calls).market_snapshot
        observations = get_underlier_observations_opend(
            gateway, [underlier.code], market=underlier.market, base_dir=effective_base_dir,
            snapshot_limit=snapshot_limit, snapshot_batch_size=1, **controls)
        observed = observations.get(underlier.code)
        if observed is None:
            return None
        now_ms = lambda: int(datetime.now(timezone.utc).timestamp() * 1000)
        quote = get_stock_valuation_quote(
            gateway, symbol=norm_symbol(symbol), underlier=underlier, observation=observed,
            base_dir=effective_base_dir, calendar_cache={},
            history_limit=OpenDFetchLimits.from_flat_kwargs().history_kline, now_ms=now_ms, **controls)
        if stock_valuation_quote_unavailable_reason(quote, now_ms(), expected_currency=underlier.currency):
            return None
        received_at = datetime.fromtimestamp(quote['quote_observed_at_ms'] / 1000, timezone.utc).isoformat()
        return {**quote, 'price': quote['spot'], 'effective_at_ms': quote['quote_time_ms'],
                '_snapshot_received_at_utc': received_at}

    finally:
        try:
            gateway.close()
        except Exception:
            pass


def get_underlier_spot(
    symbol: str,
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> float | None:
    quote = get_underlier_spot_quote(
        symbol,
        host=host,
        port=port,
        base_dir=base_dir,
        snapshot_max_wait_sec=snapshot_max_wait_sec,
        snapshot_window_sec=snapshot_window_sec,
        snapshot_max_calls=snapshot_max_calls,
        deadline=deadline,
        cancelled=cancelled,
    )
    return float(quote["price"]) if quote is not None else None


def get_underlier_observation(
    symbol: str,
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    base_dir: Path | None = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> OpeningUnderlierObservation:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    effective_base_dir = Path(base_dir) if base_dir is not None else REPO_ROOT
    underlier = normalize_underlier(symbol, base_dir=effective_base_dir)
    gateway = build_ready_futu_quote_gateway(
        host=host,
        port=int(port),
        is_option_chain_cache_enabled=False,
        **controls,
    )
    try:
        return get_underlier_observation_opend(
            gateway,
            underlier.code,
            market=underlier.market,
            base_dir=effective_base_dir,
            snapshot_max_wait_sec=snapshot_max_wait_sec,
            snapshot_window_sec=snapshot_window_sec,
            snapshot_max_calls=snapshot_max_calls,
            rate_limited_call=rate_limited_opend_call,
            **controls,
        )
    finally:
        try:
            gateway.close()
        except Exception:
            pass


def fetch_option_snapshots(
    *,
    option_codes: list[str],
    gateway: Any,
    snapshot_limit: OpenDEndpointRateLimit,
    base_dir: Path,
    snapshot_batch_size: int | None = None,
    snapshot_fallback_max_codes: int = 100,
    snapshot_fallback_batch_size: int = 20,
    no_retry: bool = False,
    retry_max_attempts: int = 4,
    retry_time_budget_sec: float = 8.0,
    retry_base_delay_sec: float = 0.8,
    retry_max_delay_sec: float = 6.0,
    retry_call: Callable[..., Any] = retry_futu_gateway_call,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    classify_error: Callable[[Any], str] = classify_option_chain_error,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    snapshot_cache: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
    capture_provider_responses: bool = True,
) -> MarketSnapshotFetchResult:
    """Always keep batch receipts, even when the caller skips raw provider rows."""
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    snap_map: dict[str, dict[str, Any]] = {}
    snapshot_errors: list[dict[str, Any]] = []
    failed_requests: list[tuple[list[str], dict[str, Any]]] = []
    batch_requested_at: list[datetime] = []
    batch_received_at: list[datetime] = []
    requested_code_order = tuple(
        dict.fromkeys(code for raw_code in option_codes if (code := str(raw_code or "").strip()))
    )
    requested_codes = frozenset(requested_code_order)
    code_receipts: dict[str, tuple[str | None, str | None]] = {}
    if snapshot_cache is not None:
        for code in requested_code_order:
            if code in snapshot_cache:
                row, requested_at, received_at = snapshot_cache[code]
                snap_map[code] = dict(row)
                snap_map[code]["snapshot_requested_at_utc"] = requested_at
                snap_map[code]["snapshot_received_at_utc"] = received_at
                code_receipts[code] = (requested_at, received_at)
    if diagnostics is not None:
        diagnostics["reuse_hits"] = diagnostics.get("reuse_hits", 0) + len(snap_map)
    missing_order = [code for code in requested_code_order if code not in snap_map]
    returned_codes: set[str] = set(snap_map)
    duplicate_codes: set[str] = set()
    batch_size = int(snapshot_batch_size) if snapshot_batch_size else DEFAULT_OPEND_BATCH_MARKET_SNAPSHOT
    batch_size = max(1, batch_size)
    keep_columns = list(SNAPSHOT_KEEP_COLUMNS)
    batch_receipts: list[dict[str, Any]] = []
    provider_responses: list[dict[str, Any]] | None = [] if capture_provider_responses else None

    fallback_filled = fallback_failed = 0

    def build_result(*, completed: bool) -> MarketSnapshotFetchResult:
        requested_times = [value.isoformat() for value in batch_requested_at]
        received_times = [value.isoformat() for value in batch_received_at]
        requested_times.extend(r[0] for r in code_receipts.values() if r[0])
        received_times.extend(r[1] for r in code_receipts.values() if r[1])
        if batch_receipts:
            requested_times = [r["requested_at_utc"] for r in batch_receipts if r["requested_at_utc"]]
            received_times = [r["received_at_utc"] for r in batch_receipts if r["received_at_utc"]]
            requested_times.extend(r[0] for r in code_receipts.values() if r[0])
            received_times.extend(r[1] for r in code_receipts.values() if r[1])
        returned_code_set = requested_codes if returned_codes == requested_codes else frozenset(returned_codes)
        missing_codes = frozenset(requested_codes.difference(snap_map))
        unexpected_codes = frozenset(returned_code_set.difference(requested_codes))
        if unexpected_codes:
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_completeness",
                    "error_code": "SNAPSHOT_UNEXPECTED_CODES",
                    "message": f"provider returned {len(unexpected_codes)} unrequested snapshot codes",
                    "unexpected_codes": sorted(unexpected_codes),
                }
            )
        if missing_codes:
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_completeness",
                    "error_code": "SNAPSHOT_COVERAGE_INCOMPLETE",
                    "message": f"missing {len(missing_codes)} requested snapshot codes after fallback",
                    "missing_codes": sorted(missing_codes),
                }
            )
        if duplicate_codes:
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_completeness",
                    "error_code": "SNAPSHOT_DUPLICATE_CODES",
                    "message": (f"provider returned duplicate rows for {len(duplicate_codes)} requested snapshot codes"),
                    "duplicate_codes": sorted(duplicate_codes),
                }
            )

        return MarketSnapshotFetchResult(
            snap_map=snap_map,
            errors=[
                *(error for batch, error in failed_requests if missing_codes.intersection(batch)),
                *snapshot_errors,
            ],
            requested_codes=requested_codes,
            returned_codes=returned_code_set,
            missing_codes=missing_codes,
            unexpected_codes=unexpected_codes,
            complete=completed and not missing_codes and not duplicate_codes,
            fallback_filled=fallback_filled,
            fallback_failed=fallback_failed,
            opend_call_count=sum(r["provider_call_started"] for r in batch_receipts),
            requested_at_utc=min(requested_times, default=None),
            received_at_utc=max(received_times, default=None),
            code_receipts=code_receipts,
            batch_receipts=tuple(batch_receipts),
            provider_responses=tuple(provider_responses or ()),
            attempt_errors=tuple(
                [error for _batch, error in failed_requests]
                + [error for error in snapshot_errors if error.get("stage") == "market_snapshot_fallback"]
            ),
        )

    try:
        for start in range(0, len(missing_order), batch_size):
            check_fetch_control(deadline, cancelled)
            batch = list(missing_order[start : start + batch_size])
            requested_at = datetime.now(timezone.utc)
            batch_requested_at.append(requested_at)
            receipt_start = len(batch_receipts)
            try:

                def _call_snapshot(batch0: list[str] = batch) -> Any:
                    def _gateway_snapshot_call() -> Any:
                        if diagnostics is not None:
                            calls = diagnostics.setdefault("opend_calls", {})
                            calls["market_snapshot"] = calls.get("market_snapshot", 0) + 1
                        check_fetch_control(deadline, cancelled)
                        result = _record_snapshot_call(
                            gateway,
                            batch0,
                            batch_receipts,
                            stage="market_snapshot",
                            batch_start=start,
                            provider_responses=provider_responses,
                            **controls,
                        )
                        check_fetch_control(deadline, cancelled)
                        return result

                    return rate_limited_call(
                        base_dir=base_dir,
                        endpoint="market_snapshot",
                        **snapshot_limit.call_kwargs(),
                        **controls,
                        **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                        call=_gateway_snapshot_call,
                    )

                snap = retry_call(
                    "get_market_snapshot(batch)",
                    _call_snapshot,
                    no_retry=no_retry,
                    retry_max_attempts=retry_max_attempts,
                    retry_time_budget_sec=retry_time_budget_sec,
                    retry_base_delay_sec=retry_base_delay_sec,
                    retry_max_delay_sec=retry_max_delay_sec,
                    quiet=True,
                    **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                    **controls,
                )
            except PluginUnavailableError:
                raise
            except Exception as exc:
                check_fetch_control(deadline, cancelled)
                failed_requests.append(
                    (
                        batch,
                        {
                            "stage": "market_snapshot",
                            "batch_start": start,
                            "batch_size": len(batch),
                            "error_code": classify_error(exc),
                            "message": str(exc),
                        },
                    )
                )
                snap = None
            if len(batch_receipts) == receipt_start:
                batch_receipts.append(
                    {
                        "stage": "market_snapshot",
                        "batch_start": start,
                        "requested_codes": batch,
                        "provider_call_started": False,
                        "requested_at_utc": None,
                        "received_at_utc": None,
                        "status": "failed",
                        "error_code": "PROVIDER_NOT_CALLED",
                    }
                )
            received_at = datetime.now(timezone.utc)
            batch_received_at.append(received_at)
            if snap is None or snap.empty:
                continue

            records, keep = keep_snapshot_record_columns(snap, keep_columns)
            if not keep:
                continue

            for record in records:
                record["snapshot_requested_at_utc"] = batch_receipts[-1]["requested_at_utc"]
                record["snapshot_received_at_utc"] = batch_receipts[-1]["received_at_utc"]
            _merge_snapshot_records(
                records=records,
                requested_codes=requested_codes,
                returned_codes=returned_codes,
                duplicate_codes=duplicate_codes,
                snap_map=snap_map,
                code_receipts=code_receipts,
                receipt=(batch_receipts[-1]["requested_at_utc"], batch_receipts[-1]["received_at_utc"]),
            )

        if requested_code_order and int(snapshot_fallback_max_codes) > 0:
            missing = [code for code in requested_code_order if code not in snap_map]
            if missing:
                (
                    fallback_filled,
                    fallback_failed,
                    _,
                    fallback_requested_at,
                    fallback_received_at,
                ) = _fallback_fetch_missing_snapshots(
                    batch_receipts=batch_receipts,
                    provider_responses=provider_responses,
                    missing_codes=missing,
                    gateway=gateway,
                    snapshot_limit=snapshot_limit,
                    base_dir=base_dir,
                    snap_map=snap_map,
                    snapshot_errors=snapshot_errors,
                    max_fallback_codes=snapshot_fallback_max_codes,
                    fallback_batch_size=snapshot_fallback_batch_size,
                    keep_columns=keep_columns,
                    no_retry=no_retry,
                    retry_max_attempts=retry_max_attempts,
                    retry_time_budget_sec=retry_time_budget_sec,
                    retry_base_delay_sec=retry_base_delay_sec,
                    retry_max_delay_sec=retry_max_delay_sec,
                    retry_call=retry_call,
                    rate_limited_call=rate_limited_call,
                    requested_codes=requested_codes,
                    returned_codes=returned_codes,
                    duplicate_codes=duplicate_codes,
                    code_receipts=code_receipts,
                    diagnostics=diagnostics,
                    **controls,
                )
                batch_requested_at.extend(fallback_requested_at)
                batch_received_at.extend(fallback_received_at)

        check_fetch_control(deadline, cancelled)
    except BaseException as exc:
        exc.partial_result = build_result(completed=False)
        raise

    if snapshot_cache is not None:
        for code, row in snap_map.items():
            if code not in snapshot_cache:
                snapshot_cache[code] = (dict(row), *code_receipts[code])
    return build_result(completed=True)


def keep_snapshot_record_columns(snap: Any, keep_columns: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    cols = set(snap.columns)
    keep = [column for column in keep_columns if column in cols]
    if not keep or "code" not in keep:
        return [], []
    records: list[dict[str, Any]] = []
    try:
        records = [dict(rec) for rec in dataframe_records(snap[keep]) if isinstance(rec, dict)]
    except Exception:
        try:
            for row in snap.to_dict("records"):
                records.append({column: row.get(column) for column in keep})
        except Exception:
            return [], keep
    return records, keep


def _merge_snapshot_records(
    *,
    records: list[dict[str, Any]],
    requested_codes: frozenset[str],
    returned_codes: set[str],
    duplicate_codes: set[str],
    snap_map: dict[str, dict[str, Any]],
    code_receipts: dict[str, tuple[str | None, str | None]] | None = None,
    receipt: tuple[str, str] | None = None,
) -> None:
    """Merge one provider response without hiding duplicate code evidence."""

    for rec in records:
        code = str(rec.get("code") or "").strip()
        if code:
            returned_codes.add(code)
        if code not in requested_codes or code in duplicate_codes:
            continue
        if code in snap_map:
            duplicate_codes.add(code)
            snap_map.pop(code, None)
            if code_receipts is not None:
                code_receipts.pop(code, None)
            continue
        snap_map[code] = rec
        if code_receipts is not None and receipt is not None:
            code_receipts[code] = receipt


def _fallback_fetch_missing_snapshots(
    *,
    missing_codes: list[str],
    gateway: Any,
    snapshot_limit: OpenDEndpointRateLimit,
    base_dir: Path,
    snap_map: dict[str, dict[str, Any]],
    snapshot_errors: list[dict[str, Any]],
    max_fallback_codes: int,
    fallback_batch_size: int,
    keep_columns: list[str],
    no_retry: bool,
    retry_max_attempts: int,
    retry_time_budget_sec: float,
    retry_base_delay_sec: float,
    retry_max_delay_sec: float,
    retry_call: Callable[..., Any],
    rate_limited_call: Callable[..., Any],
    requested_codes: frozenset[str],
    returned_codes: set[str],
    duplicate_codes: set[str],
    code_receipts: dict[str, tuple[str | None, str | None]],
    batch_receipts: list[dict[str, Any]],
    provider_responses: list[dict[str, Any]] | None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> tuple[int, int, int, list[datetime], list[datetime]]:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    if not missing_codes or int(max_fallback_codes) <= 0:
        return 0, 0, 0, [], []

    allowed = list(missing_codes[: int(max_fallback_codes)])
    fallback_requested_at: list[datetime] = []
    fallback_received_at: list[datetime] = []
    dropped = max(0, len(missing_codes) - len(allowed))
    failed_count = 0
    opend_call_count = 0
    if dropped > 0:
        snapshot_errors.append(
            {
                "stage": "market_snapshot_fallback",
                "batch_start": len(allowed),
                "batch_size": dropped,
                "error_code": "FALLBACK_BUDGET_EXCEEDED",
                "message": f"fallback budget exceeded: dropped {dropped} codes",
            }
        )
        failed_count += dropped

    filled_count = 0
    batch_size = max(1, int(fallback_batch_size))
    for start in range(0, len(allowed), batch_size):
        check_fetch_control(deadline, cancelled)
        batch = allowed[start : start + batch_size]
        requested_at = datetime.now(timezone.utc)
        fallback_requested_at.append(requested_at)
        receipt_start = len(batch_receipts)
        try:

            def _call_fallback_snapshot(batch0: list[str] = batch) -> Any:
                def _gateway_fallback_snapshot_call() -> Any:
                    nonlocal opend_call_count
                    opend_call_count += 1
                    if diagnostics is not None:
                        calls = diagnostics.setdefault("opend_calls", {})
                        calls["market_snapshot"] = calls.get("market_snapshot", 0) + 1
                    check_fetch_control(deadline, cancelled)
                    result = _record_snapshot_call(
                        gateway,
                        batch0,
                        batch_receipts,
                        stage="market_snapshot_fallback",
                        batch_start=start,
                        provider_responses=provider_responses,
                        **controls,
                    )
                    check_fetch_control(deadline, cancelled)
                    return result

                return rate_limited_call(
                    base_dir=base_dir,
                    endpoint="market_snapshot",
                    **snapshot_limit.call_kwargs(),
                    **controls,
                    **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                    call=_gateway_fallback_snapshot_call,
                )

            snap = retry_call(
                "get_market_snapshot(fallback)",
                _call_fallback_snapshot,
                no_retry=no_retry,
                retry_max_attempts=retry_max_attempts,
                retry_time_budget_sec=retry_time_budget_sec,
                retry_base_delay_sec=retry_base_delay_sec,
                retry_max_delay_sec=retry_max_delay_sec,
                quiet=True,
                **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                **controls,
            )
        except PluginUnavailableError:
            raise
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            if len(batch_receipts) == receipt_start:
                batch_receipts.append(
                    {
                        "stage": "market_snapshot_fallback",
                        "batch_start": start,
                        "requested_codes": batch,
                        "provider_call_started": False,
                        "requested_at_utc": None,
                        "received_at_utc": None,
                        "status": "failed",
                        "error_code": "PROVIDER_NOT_CALLED",
                    }
                )
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_fallback",
                    "batch_start": start,
                    "batch_size": len(batch),
                    "error_code": "FALLBACK_FAILED",
                    "message": str(exc),
                }
            )
            failed_count += len(batch)
            fallback_received_at.append(datetime.now(timezone.utc))
            continue

        received_at = datetime.now(timezone.utc)
        fallback_received_at.append(received_at)
        if snap is None or snap.empty:
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_fallback",
                    "batch_start": start,
                    "batch_size": len(batch),
                    "error_code": "FALLBACK_FAILED",
                    "message": "empty fallback snapshot",
                }
            )
            failed_count += len(batch)
            continue

        records, keep = keep_snapshot_record_columns(snap, keep_columns)
        if not keep:
            snapshot_errors.append(
                {
                    "stage": "market_snapshot_fallback",
                    "batch_start": start,
                    "batch_size": len(batch),
                    "error_code": "FALLBACK_FAILED",
                    "message": "fallback snapshot missing code column",
                }
            )
            failed_count += len(batch)
            continue

        for record in records:
            record["snapshot_requested_at_utc"] = batch_receipts[-1]["requested_at_utc"]
            record["snapshot_received_at_utc"] = batch_receipts[-1]["received_at_utc"]
        batch_codes = set(batch)
        filled_before = len(batch_codes.intersection(snap_map))
        _merge_snapshot_records(
            records=records,
            requested_codes=requested_codes,
            returned_codes=returned_codes,
            duplicate_codes=duplicate_codes,
            snap_map=snap_map,
            code_receipts=code_receipts,
            receipt=(batch_receipts[-1]["requested_at_utc"], batch_receipts[-1]["received_at_utc"]),
        )
        filled_after = len(batch_codes.intersection(snap_map))
        filled_count += max(0, filled_after - filled_before)
        failed_count += max(0, len(batch_codes) - filled_after)

    return (
        filled_count,
        failed_count,
        opend_call_count,
        fallback_requested_at,
        fallback_received_at,
    )


def _append_opend_observation_error(
    errors: list[dict[str, Any]] | None,
    *,
    stage: str,
    code: str,
    error_code: str,
    message: str,
) -> None:
    if errors is None:
        return
    errors.append(
        {
            "stage": stage,
            "code": code,
            "error_code": error_code,
            "message": message,
        }
    )


def _to_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        if isinstance(value, float) and math.isnan(value):
            return None
        return float(value)
    except Exception:
        return None


def _normalize_calendar_receipt(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise ValueError("calendar receipt incomplete")
    rows = raw.get("rows")
    if hasattr(rows, "to_dict"):
        rows = rows.to_dict("records")
    return {**raw, "rows": rows}


def _strict_calendar_receipt_complete(receipt: Any) -> bool:
    if not isinstance(receipt, Mapping):
        return False
    rows = receipt.get("rows")
    return (
        type(receipt.get("retcode")) is int
        and receipt.get("retcode") == 0
        and receipt.get("coverage_complete") is True
        and receipt.get("pagination_complete") is True
        and type(receipt.get("page_count")) is int
        and receipt.get("page_count") == 1
        and type(rows) is list
        and all(isinstance(row, Mapping) for row in rows)
    )


def fetch_market_calendar_receipts(
    *,
    market: str,
    start: date,
    end: date,
    gateway: Any,
    state_base_dir: Path,
    limits_kwargs: Mapping[str, Any],
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    pass_controls_to_gateway: bool = True,
) -> dict[str, Any]:
    """Fetch native trading-day receipts, splitting cross-year queries by year.

    Preserves unmodified native receipts without fabricating rows. When a
    cross-year query succeeds for the current year and OpenD returns a strictly
    complete empty receipt (with raw Python ``list`` ``rows == []``) for the
    next year, attaches the SHA256-verified reviewed next-year schedule in an
    independent ``scheduled_next_year`` field if that market/year is registered.
    """
    from src.application.scheduled_market_calendar import (
        build_scheduled_next_year_calendar,
        native_future_rows_agree_with_reviewed_schedule,
        reviewed_scheduled_dataset_payload,
    )

    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    gw_controls = controls if pass_controls_to_gateway else {}
    if start.year == end.year:
        raw = rate_limited_opend_call(
            base_dir=state_base_dir,
            endpoint="trading_days",
            **limits_kwargs,
            **controls,
            call=lambda: gateway.get_trading_days_with_receipt(
                market=market,
                start=start.isoformat(),
                end=end.isoformat(),
                **gw_controls,
            ),
        )
        check_fetch_control(deadline, cancelled)
        rows = raw.get("rows") if isinstance(raw, Mapping) else None
        if hasattr(rows, "to_dict"):
            rows = rows.to_dict("records")
        receipt = {**raw, "rows": rows} if isinstance(raw, Mapping) else raw
        return {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "receipt": receipt,
        }

    if end.year != start.year + 1:
        raise ValueError("cross_year_calendar_range_unsupported")

    current_end = date(start.year, 12, 31)
    future_start = date(end.year, 1, 1)
    future_end = end

    current_raw = rate_limited_opend_call(
        base_dir=state_base_dir,
        endpoint="trading_days",
        **limits_kwargs,
        **controls,
        call=lambda: gateway.get_trading_days_with_receipt(
            market=market,
            start=start.isoformat(),
            end=current_end.isoformat(),
            **gw_controls,
        ),
    )
    check_fetch_control(deadline, cancelled)
    current_receipt = _normalize_calendar_receipt(current_raw)
    if not _strict_calendar_receipt_complete(current_receipt):
        raise ValueError("calendar receipt incomplete")
    current_dates = trading_calendar_dates(current_receipt, start=start, end=current_end, allow_empty=False)
    if len(current_dates) != len(current_receipt["rows"]):
        raise ValueError("duplicate closed market calendar date")

    check_fetch_control(deadline, cancelled)
    future_raw = rate_limited_opend_call(
        base_dir=state_base_dir,
        endpoint="trading_days",
        **limits_kwargs,
        **controls,
        call=lambda: gateway.get_trading_days_with_receipt(
            market=market,
            start=future_start.isoformat(),
            end=future_end.isoformat(),
            **gw_controls,
        ),
    )
    check_fetch_control(deadline, cancelled)
    # Strictly require a raw Python list for next-year rows; never coerce empty DataFrames via to_dict.
    if not _strict_calendar_receipt_complete(future_raw):
        raise ValueError("future_calendar_receipt_incomplete")
    future_rows = list(future_raw["rows"])
    future_receipt = {**future_raw, "rows": future_rows}

    payload: dict[str, Any] = {
        "start": start.isoformat(),
        "end": current_end.isoformat(),
        "receipt": current_receipt,
        "future_receipt": {
            "start": future_start.isoformat(),
            "end": future_end.isoformat(),
            "receipt": future_receipt,
        },
    }
    if future_rows:
        future_dates = trading_calendar_dates(
            future_receipt,
            start=future_start,
            end=future_end,
            allow_empty=False,
        )
        if len(future_dates) != len(future_rows):
            raise ValueError("future_calendar_duplicate_date")
        if not native_future_rows_agree_with_reviewed_schedule(
            market=market,
            year=future_start.year,
            rows=future_rows,
            request_start=future_start,
            request_end=future_end,
        ):
            raise ValueError("future_calendar_source_conflict")
        reviewed_dataset = reviewed_scheduled_dataset_payload(market, future_start.year)
        if reviewed_dataset is not None:
            payload["reviewed_next_year_dataset"] = reviewed_dataset
        return payload

    scheduled_next_year = build_scheduled_next_year_calendar(
        market=market,
        year=future_start.year,
        request_start=future_start,
        request_end=future_end,
    )
    if scheduled_next_year is not None:
        payload["scheduled_next_year"] = scheduled_next_year
    return payload


def _ensure_market_calendar(*, market, calendars, gateway, state_base_dir, limits, now_ms, deadline=None, cancelled=None):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from domain.domain.lifecycle_timing import INSTRUMENT_POLICY_REGISTRY

    check_fetch_control(deadline, cancelled)
    if market not in calendars:
        now = datetime.fromtimestamp(now_ms() / 1000, timezone.utc)
        zone = ZoneInfo(INSTRUMENT_POLICY_REGISTRY[f"{market}:standard_equity_option"]["timezone"])
        today = now.astimezone(zone).date()
        start, end = today - timedelta(days=14), today + timedelta(days=14)
        payload = fetch_market_calendar_receipts(
            market=market,
            start=start,
            end=end,
            gateway=gateway,
            state_base_dir=state_base_dir,
            limits_kwargs=limits.call_kwargs(),
            deadline=deadline,
            cancelled=cancelled,
            pass_controls_to_gateway=True,
        )
        calendars[market] = {
            **payload,
            "source_observed_at_utc": datetime.fromtimestamp(now_ms() / 1000, timezone.utc).isoformat(),
        }
    return calendars[market]


def _completed_close_quote(*, symbol, underlier, evidence, observation_received, gateway, calendars,
                              state_base_dir, limits, now_ms, deadline=None, cancelled=None):
    """Acquire only the one completed unadjusted day selected by the domain."""
    from domain.domain.performance.strategy_evaluation import completed_stock_close_reference, completed_daily_close_market
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    market = underlier.market
    calendar = _ensure_market_calendar(
        market=market, calendars=calendars, gateway=gateway,
        state_base_dir=state_base_dir, limits=limits, now_ms=now_ms,
        deadline=deadline, cancelled=cancelled,
    )
    reference = completed_stock_close_reference(symbol=symbol, calendar=calendar, at_ms=now_ms())
    request = {'code': underlier.code, 'start': reference['session_date'], 'end': reference['session_date'],
               'ktype': 'K_DAY', 'autype': 'NONE', 'max_count': 2}
    response = rate_limited_opend_call(
        base_dir=state_base_dir, endpoint='history_kline', **limits.call_kwargs(), **controls,
        call=lambda: gateway.request_history_kline(**request, **controls))
    check_fetch_control(deadline, cancelled)
    received = int(now_ms())
    if not isinstance(response, dict) or 'page_req_key' not in response or response['page_req_key'] not in (None, '', b''):
        raise ValueError('completed_close_history_pagination_incomplete')
    rows = response.get('data')
    if hasattr(rows, 'to_dict'):
        rows = rows.to_dict('records')
    receipt = {'source': 'futu.request_history_kline', 'request': request, 'retcode': 0,
               'page_count': 1, 'pagination_complete': True, 'rows': rows, 'received_at_ms': received}
    market_evidence = completed_daily_close_market(symbol=symbol, calendar=calendar, receipt=receipt,
        observation=evidence, observation_received_at_ms=observation_received, at_ms=received)
    mark = market_evidence['stocks'][0]
    return {'symbol': symbol, 'currency': mark['currency'], 'spot': rows[0]['close'],
            'quote_time_ms': mark['effective_at_ms'], 'quote_observed_at_ms': received,
            'quote_source': 'opend_unadjusted_daily_close', 'quote_status': 'closed_market_carry',
            'price_field': 'close', 'market_evidence': market_evidence, 'quote_observation': evidence}



def get_stock_valuation_quote(
    gateway, *, symbol, underlier, observation, base_dir, calendar_cache,
    history_limit, now_ms, deadline=None, cancelled=None,
    quote_rights_cache: dict[str, Any] | None = None,
    allow_intraday_live_book_mid: bool = False,
):
    """Resolve a received stock observation into a valuation quote.

    Live observations retain their market time. Closed observations use only the
    last completed unadjusted daily close proved by the provider's calendar.
    HK afternoon observations whose latest trade occurred before the lunch break
    on the same trading day lazily attach the native provider calendar receipt
    and snapshot receipt timestamp so valuation revalidation can exclude only
    the scheduled lunch interval without changing opening-quote readiness.
    Explicit portfolio valuation callers may qualify stale trades using a
    received tight live book, real-time rights and the native regular calendar.
    Qualification keeps the original frozen trading observation unchanged.
    Callers keep the original observation even if close acquisition raises.
    """
    from copy import deepcopy
    from zoneinfo import ZoneInfo

    check_fetch_control(deadline, cancelled)
    evidence = observation.to_dict()
    received = int(now_ms())
    quote_source = "opend_realtime"
    if evidence.get("status") == "market_closed":
        return _completed_close_quote(
            symbol=symbol, underlier=underlier, evidence=evidence,
            observation_received=received, gateway=gateway, calendars=calendar_cache,
            state_base_dir=base_dir, limits=history_limit, now_ms=now_ms,
            deadline=deadline, cancelled=cancelled,
        )
    market_at = evidence.get("observed_at_utc")
    market_dt = datetime.fromisoformat(str(market_at)) if market_at else None
    market_ms = int(market_dt.timestamp() * 1000) if market_dt is not None else None
    snapshot_received_at = (
        getattr(observation, "snapshot_received_at_utc", None)
        or datetime.fromtimestamp(received / 1000, timezone.utc).isoformat()
    )
    out = {"symbol": symbol, "spot": evidence.get("last_price"),
           "quote_time_ms": market_ms, "quote_observed_at_ms": received,
           "quote_source": quote_source, "quote_status": evidence.get("status"),
           "price_field": "last_price", "quote_observation": evidence,
           "snapshot_received_at_utc": snapshot_received_at}
    if (
        evidence.get("status") == "data_unavailable"
        and evidence.get("reason_code") == "underlier_quote_stale"
        and evidence.get("market") == "HK"
        and evidence.get("market_state") == "AFTERNOON"
        and market_dt is not None
    ):
        hk_zone = ZoneInfo("Asia/Hong_Kong")
        now_dt = datetime.fromtimestamp(received / 1000, timezone.utc)
        obs_hk = market_dt.astimezone(hk_zone)
        now_hk = now_dt.astimezone(hk_zone)
        if obs_hk.date() == now_hk.date() and obs_hk.hour < 13 and now_hk.hour >= 13:
            try:
                calendar = _ensure_market_calendar(
                    market="HK", calendars=calendar_cache, gateway=gateway,
                    state_base_dir=base_dir, limits=history_limit, now_ms=now_ms,
                    deadline=deadline, cancelled=cancelled,
                )
                out["session_calendar_evidence"] = deepcopy(calendar)
            except Exception:
                # Fail closed on calendar failure; keep the original stale observation.
                pass
    if (allow_intraday_live_book_mid and evidence.get("status") == "data_unavailable"
            and evidence.get("reason_code") == "underlier_quote_stale"):
        from decimal import Decimal, InvalidOperation
        from src.application.opening_quote_evidence import (
            _parse_receipt_time, stock_valuation_quote_unavailable_reason,
        )

        raw_diag = getattr(observation, "raw_snapshot_diagnostics", None)
        book = deepcopy(dict(raw_diag)) if isinstance(raw_diag, Mapping) else {}
        if isinstance(book.get("last_price"), bool):
            out.update(spot=None, intraday_fallback_reject_reason="quote_price_invalid")
            return out
        if observation.suspension is not False or observation.sec_status != "NORMAL":
            out["intraday_fallback_reject_reason"] = "valuation_security_not_normal"
            return out
        # Preserve the existing lunch-adjusted last-price preference.
        if stock_valuation_quote_unavailable_reason(out, int(now_ms())) is None:
            return out
        out["orderbook_evidence"] = book
        try:
            def positive_number(raw):
                if isinstance(raw, bool):
                    raise ValueError("valuation_orderbook_invalid")
                try:
                    value = Decimal(str(raw))
                except (InvalidOperation, ValueError, TypeError):
                    raise ValueError("valuation_orderbook_invalid") from None
                if not value.is_finite() or value <= 0:
                    raise ValueError("valuation_orderbook_invalid")
                return value

            bid, ask = positive_number(book.get("bid_price")), positive_number(book.get("ask_price"))
            if bid > ask:
                raise ValueError("valuation_orderbook_crossed")
            mid = (bid + ask) / Decimal("2")
            spread = (ask - bid) / mid
            book["spread_ratio"] = format(spread, "f")
            if spread > Decimal("0.03"):
                raise ValueError("valuation_orderbook_spread_too_wide")
            for key in ("bid_vol", "ask_vol"):
                raw = book.get(key)
                if raw is not None and not (isinstance(raw, str) and raw.strip() in {"", "N/A"}):
                    positive_number(raw)
            calendar = _ensure_market_calendar(
                market=observation.market, calendars=calendar_cache, gateway=gateway,
                state_base_dir=base_dir, limits=history_limit, now_ms=now_ms,
                deadline=deadline, cancelled=cancelled,
            )
            out["session_calendar_evidence"] = deepcopy(calendar)
            rights_cache = quote_rights_cache if quote_rights_cache is not None else {}
            if observation.market not in rights_cache:
                controls = {}
                if deadline is not None:
                    controls["deadline"] = deadline
                if cancelled is not None:
                    controls["cancelled"] = cancelled
                rights = gateway.get_quote_rights(market=observation.market, **controls)
                rights_cache[observation.market] = {
                    "status": rights.get("status"), "market": rights.get("market"),
                    "underlier_right": rights.get("underlier_right"),
                    "received_at_utc": datetime.fromtimestamp(int(now_ms()) / 1000, timezone.utc).isoformat(),
                }
            out["quote_rights_evidence"] = deepcopy(rights_cache[observation.market])
            real_received = getattr(observation, "snapshot_received_at_utc", None)
            candidate = {**out, "spot": format(mid.normalize(), "f"),
                         "price_field": "bid_ask_mid", "quote_status": "intraday_live_book_mid",
                         "snapshot_received_at_utc": real_received,
                         "snapshot_requested_at_utc": getattr(observation, "snapshot_requested_at_utc", None)}
            parsed = _parse_receipt_time(real_received)
            candidate["quote_time_ms"] = int(parsed.timestamp() * 1000) if parsed is not None else None
            reason = stock_valuation_quote_unavailable_reason(
                candidate, int(now_ms()), allow_intraday_live_book_mid=True)
            if reason is None:
                return candidate
            out["intraday_fallback_reject_reason"] = reason
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            out["intraday_fallback_reject_reason"] = str(exc) or type(exc).__name__
    return out
