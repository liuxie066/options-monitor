from __future__ import annotations
from src.infrastructure.io_utils import utc_now as _utc_now_iso

"""Fetch required option data using Futu OpenD.

This module owns the reusable OpenD symbol-fetch orchestration. The CLI adapter
is ``python -m src.application.opend_symbol_fetching_cli``.

This is intentionally **minimal and pragmatic**:
- Fetch option contracts via `get_option_chain(underlier_code)`
- Choose the first N expirations (closest)
- Fetch per-contract quotes/greeks via `get_market_snapshot(option_codes)` in batches

Notes:
- This module requires `futu-api` + its deps (pandas/numpy/protobuf/pycryptodome/simplejson).
- For US underliers, your OpenD might not have stock quote right; spot may fail.
  In that case you can pass `--spot` manually.
"""

import math
import time
from contextlib import nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Callable, cast

import pandas as pd


# Allow running as a script (python scripts/xxx.py) without package install
# by ensuring repo root is on sys.path.
import sys
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.infrastructure.futu_gateway import build_ready_futu_quote_gateway, retry_futu_gateway_call
from src.infrastructure.fetch_control import check_fetch_control
from src.application.opend_utils import normalize_underlier, get_trading_date
from src.application.opend_call_coordinator import rate_limited_opend_call
from src.application.expiration_normalization import normalize_expiration_ymd
from src.application.opend_fetch_config import OpenDFetchLimits
from src.application.opend_market_snapshot_fetching import (
    MarketSnapshotFetchResult,
    fetch_market_calendar_receipts,
    fetch_option_snapshots,
    get_underlier_observation_opend,
    trading_calendar_dates,
)
from src.application.opend_normalize import normalize_opend_option_type
from src.application.opening_quote_evidence import (
    OPENING_UNDERLIER_OBSERVATION_SCHEMA,
    OpeningUnderlierObservation,
    normalize_option_observation,
)
from src.application.opend_symbol_chain_fetching import (
    fetch_symbol_option_chain, list_option_expirations_with_gateway,
    select_symbol_expirations, SymbolOptionChainResult,
)
from src.application.option_chain_fetching import (
    classify_option_chain_error, QueryFetchCache, FetchRangeExceeded,
    OptionChainFetchRequest, fetch_option_chains,
)
from src.application.short_vol_metrics import RealizedVolatilitySnapshot, fetch_realized_volatility_snapshot


class _PrefetchRVFacts:
    """One tick's RV facts, partitioned by route, trading date and underlier."""

    def __init__(self) -> None:
        self._calendars: dict[tuple, dict[str, Any]] = {}
        self._underliers: dict[tuple, dict[str, Any]] = {}
        self._lock = Lock()

    def for_underlier(self, identity: tuple) -> dict[str, Any]:
        root, host, port, market, underlier, trading_day = identity
        calendar_key = (root, host, port, market, trading_day)
        with self._lock:
            calendar = self._calendars.get(calendar_key)
            if calendar is None:
                calendar = {"lock": Lock()}
                self._calendars[calendar_key] = calendar
            return self._underliers.setdefault(
                (*calendar_key, underlier),
                {"shared_calendar": calendar, "snapshots": {}, "lock": Lock()},
            )


_PREFETCH_RV_FACTS: ContextVar[_PrefetchRVFacts | None] = ContextVar("prefetch_rv_facts", default=None)


def to_float(v):
    try:
        if v is None:
            return None
        if isinstance(v, float) and math.isnan(v):
            return None
        return float(v)
    except Exception:
        return None


def calc_mid(bid, ask, last_price=None):
    if (
        bid is not None
        and ask is not None
        and bid > 0
        and ask >= bid
    ):
        return round((bid + ask) / 2, 6)
    return None


REQUIRED_REALIZED_VOLATILITY_INCOMPLETE = "REQUIRED_REALIZED_VOLATILITY_INCOMPLETE"
SNAPSHOT_COVERAGE_INCOMPLETE = "SNAPSHOT_COVERAGE_INCOMPLETE"
OPTION_CHAIN_SCOPE_COVERAGE_SCHEMA = "option_chain_scope_coverage.v1"


def _no_contracts_realized_volatility() -> RealizedVolatilitySnapshot:
    return RealizedVolatilitySnapshot(
        status="not_applicable_no_contracts",
        reason="not_applicable_no_contracts",
    )


def _required_realized_volatility_error(
    snapshot: RealizedVolatilitySnapshot,
    *,
    expirations: list[str],
) -> dict[str, Any] | None:
    status = str(snapshot.status or "").strip().lower()
    requested_expirations = sorted(set(expirations))
    unbound_expirations = [
        expiration
        for expiration in requested_expirations
        if snapshot.term_matched.get(expiration) is None
    ]
    unavailable_expirations = [
        expiration
        for expiration in requested_expirations
        if snapshot.term_matched.get(expiration) is not None
        and (
            snapshot.term_matched[expiration].status != "ok"
            or snapshot.term_matched[expiration].term_matched_rv is None
        )
    ]
    missing_expirations = [*unbound_expirations, *unavailable_expirations]
    if status == "ok" and not missing_expirations:
        return None
    if status == "partial" and not unbound_expirations and unavailable_expirations:
        return None
    reason = str(snapshot.reason or "").strip()
    detail = reason or (
        f"status={status or 'missing'}, "
        f"missing_expirations={missing_expirations!r}"
    )
    return {
        "stage": "realized_volatility",
        "error_code": REQUIRED_REALIZED_VOLATILITY_INCOMPLETE,
        "message": f"required realized volatility is incomplete: {detail}",
        "realized_volatility_status": status or "missing",
        "missing_expirations": missing_expirations,
    }


def _filter_option_chain_for_request(
    *,
    chain: pd.DataFrame,
    option_types: str,
    min_strike: float | None,
    max_strike: float | None,
    side_strike_windows: dict[str, dict[str, float | None]] | None,
) -> tuple[pd.DataFrame, tuple[str, ...]]:
    """Apply the request-owned filters without turning malformed input into emptiness."""

    requested_types = tuple(
        dict.fromkeys(
            normalized
            for value in str(option_types or "").split(",")
            if (normalized := normalize_opend_option_type(value)) in {"put", "call"}
        )
    )
    if not requested_types:
        raise ValueError("required-data option types are missing or invalid")
    required_columns = {"option_type", "strike_price", "expiration", "code"}
    missing_columns = required_columns.difference(str(column) for column in chain.columns)
    if missing_columns:
        raise ValueError(
            "option chain lacks required filter columns: "
            + ",".join(sorted(missing_columns))
        )

    filtered = cast(pd.DataFrame, chain.copy(deep=False))
    filtered["_ot"] = filtered["option_type"].map(normalize_opend_option_type)
    if filtered["_ot"].isin({"put", "call"}).sum() != len(filtered):
        raise ValueError("option chain contains an invalid option type")
    filtered = cast(
        pd.DataFrame,
        filtered[filtered["_ot"].isin(requested_types)].copy(),
    )
    strikes = pd.to_numeric(filtered["strike_price"], errors="coerce")
    if strikes.isna().any():
        raise ValueError("option chain contains an invalid strike price")

    def _validated_bound(value: object, *, name: str) -> float | None:
        if value is None:
            return None
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError(f"{name} is invalid")
        return parsed

    global_min = _validated_bound(min_strike, name="minimum strike")
    global_max = _validated_bound(max_strike, name="maximum strike")
    if global_min is not None and global_max is not None and global_min > global_max:
        raise ValueError("minimum strike exceeds maximum strike")
    windows = side_strike_windows or {}
    if not isinstance(windows, dict):
        raise ValueError("side strike windows are invalid")
    unknown_sides = set(windows).difference({"put", "call"})
    if unknown_sides:
        raise ValueError("side strike windows contain an invalid option type")

    keep = pd.Series(True, index=filtered.index, dtype=bool)
    for option_type in requested_types:
        raw_window = windows.get(option_type) or {}
        if not isinstance(raw_window, dict):
            raise ValueError("side strike window is invalid")
        side_min = _validated_bound(
            raw_window.get("min_strike"), name=f"{option_type} minimum strike"
        )
        side_max = _validated_bound(
            raw_window.get("max_strike"), name=f"{option_type} maximum strike"
        )
        effective_min = side_min if side_min is not None else global_min
        effective_max = side_max if side_max is not None else global_max
        if effective_min is not None and effective_max is not None and effective_min > effective_max:
            raise ValueError(f"{option_type} minimum strike exceeds maximum strike")
        side_mask = filtered["_ot"] == option_type
        if effective_min is not None:
            keep &= ~side_mask | (strikes >= effective_min)
        if effective_max is not None:
            keep &= ~side_mask | (strikes <= effective_max)
    return cast(pd.DataFrame, filtered[keep].copy()), requested_types


def _build_option_chain_scope_coverage(
    *,
    chain: pd.DataFrame,
    option_types: tuple[str, ...],
    expirations: list[str],
    expiration_statuses: object,
) -> dict[str, object]:
    statuses = expiration_statuses if isinstance(expiration_statuses, dict) else {}
    scopes: list[dict[str, object]] = []
    codes_by_scope: dict[tuple[str, str], set[str]] = {}
    for side, expiration, code in zip(chain["_ot"], chain["expiration"].astype(str), chain["code"]):
        normalized_code = str(code).strip()
        if normalized_code:
            codes_by_scope.setdefault((side, expiration), set()).add(normalized_code)
    for option_type in option_types:
        for expiration in expirations:
            codes = sorted(codes_by_scope.get((option_type, expiration), ()))
            scopes.append(
                {
                    "option_type": option_type,
                    "expiration": expiration,
                    "chain_status": str(statuses.get(expiration) or "").strip(),
                    "filtered_contract_codes": codes,
                    "filtered_contract_count": len(codes),
                }
            )
    return {"schema_version": OPTION_CHAIN_SCOPE_COVERAGE_SCHEMA, "scopes": scopes}


def _snapshot_completeness_meta(
    result: MarketSnapshotFetchResult | None,
    *,
    empty_complete: bool = False,
) -> dict[str, Any]:
    if result is None:
        return {
            "snapshot_requested_codes": 0,
            "snapshot_returned_codes": 0,
            "snapshot_missing_codes": 0,
            "snapshot_unexpected_codes": 0,
            "snapshot_requested_code_set": [],
            "snapshot_returned_code_set": [],
            "snapshot_missing_code_set": [],
            "snapshot_unexpected_code_set": [],
            "snapshot_complete": bool(empty_complete),
        }
    return {
        "snapshot_requested_codes": result.requested_codes_count,
        "snapshot_returned_codes": result.returned_codes_count,
        "snapshot_missing_codes": result.missing_codes_count,
        "snapshot_unexpected_codes": result.unexpected_codes_count,
        "snapshot_requested_code_set": sorted(result.requested_codes),
        "snapshot_returned_code_set": sorted(result.returned_codes),
        "snapshot_missing_code_set": sorted(result.missing_codes),
        "snapshot_unexpected_code_set": sorted(result.unexpected_codes),
        "snapshot_complete": bool(result.complete),
    }


def _as_date(s: str) -> date:
    # futu strike_time is usually 'YYYY-MM-DD'
    return datetime.strptime(s[:10], '%Y-%m-%d').date()


def _resolve_request_trading_date(
    *,
    value: str | None,
    market: str,
) -> date:
    if value is None:
        return get_trading_date(market)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("required-data trading date is invalid")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("required-data trading date is invalid") from exc
    if parsed.isoformat() != value:
        raise ValueError("required-data trading date is invalid")
    return parsed


@dataclass(frozen=True)
class FetchSymbolRequest:
    symbol: str
    limit_expirations: int | None = None
    host: str = '127.0.0.1'
    port: int = 11111
    spot_override: float | None = None
    underlier_observation: dict[str, Any] | None = None
    fetch_spot_if_missing: bool = True
    base_dir: Path | None = None
    option_types: str = 'put,call'
    min_strike: float | None = None
    max_strike: float | None = None
    side_strike_windows: dict[str, dict[str, float | None]] | None = None
    min_dte: int | None = None
    max_dte: int | None = None
    explicit_expirations: list[Any] | None = None
    retry_max_attempts: int = 4
    retry_time_budget_sec: float = 8.0
    retry_base_delay_sec: float = 0.8
    retry_max_delay_sec: float = 6.0
    no_retry: bool = False
    chain_cache: bool = False
    chain_cache_force_refresh: bool = False
    freshness_policy: str = 'cache_first'
    max_wait_sec: float = 90.0
    option_chain_window_sec: float = 30.0
    option_chain_max_calls: int = 10
    snapshot_max_wait_sec: float = 30.0
    snapshot_window_sec: float = 30.0
    snapshot_max_calls: int = 60
    expiration_max_wait_sec: float = 30.0
    expiration_window_sec: float = 30.0
    expiration_max_calls: int = 60
    history_kline_max_wait_sec: float = 30.0
    history_kline_window_sec: float = 30.0
    history_kline_max_calls: int = 60
    gateway: Any = None
    snapshot_batch_size: int | None = None
    snapshot_fallback_max_codes: int = 100
    snapshot_fallback_batch_size: int = 20
    include_realized_volatility: bool = False
    trading_date: str | None = None
    query_filters: list[dict[str, Any]] | None = None
    query_cache: QueryFetchCache | None = None
    allow_closed_market_reference: bool = False
    deadline: float | None = None
    cancelled: Callable[[], bool] | None = None
    market_data_provider: str = "opend"

    @property
    def effective_base_dir(self) -> Path:
        return Path(self.base_dir) if self.base_dir is not None else REPO_ROOT

    @property
    def limits(self) -> OpenDFetchLimits:
        return OpenDFetchLimits.from_flat_kwargs(
            max_wait_sec=self.max_wait_sec,
            option_chain_window_sec=self.option_chain_window_sec,
            option_chain_max_calls=self.option_chain_max_calls,
            snapshot_max_wait_sec=self.snapshot_max_wait_sec,
            snapshot_window_sec=self.snapshot_window_sec,
            snapshot_max_calls=self.snapshot_max_calls,
            expiration_max_wait_sec=self.expiration_max_wait_sec,
            expiration_window_sec=self.expiration_window_sec,
            expiration_max_calls=self.expiration_max_calls,
            history_kline_max_wait_sec=self.history_kline_max_wait_sec,
            history_kline_window_sec=self.history_kline_window_sec,
            history_kline_max_calls=self.history_kline_max_calls,
        )


def fetch_symbol(symbol: str, limit_expirations: int | None = None, host: str = '127.0.0.1', port: int = 11111, spot_override: float | None = None, *, underlier_observation: dict[str, Any] | None = None, fetch_spot_if_missing: bool = True, base_dir: Path | None = None, option_types: str = 'put,call', min_strike: float | None = None, max_strike: float | None = None, side_strike_windows: dict[str, dict[str, float | None]] | None = None, min_dte: int | None = None, max_dte: int | None = None, explicit_expirations: list[str] | None = None, trading_date: str | None = None, retry_max_attempts: int = 4, retry_time_budget_sec: float = 8.0, retry_base_delay_sec: float = 0.8, retry_max_delay_sec: float = 6.0, no_retry: bool = False, chain_cache: bool = False, chain_cache_force_refresh: bool = False, freshness_policy: str = 'cache_first', max_wait_sec: float = 90.0, option_chain_window_sec: float = 30.0, option_chain_max_calls: int = 10, snapshot_max_wait_sec: float = 30.0, snapshot_window_sec: float = 30.0, snapshot_max_calls: int = 60, expiration_max_wait_sec: float = 30.0, expiration_window_sec: float = 30.0, expiration_max_calls: int = 60, history_kline_max_wait_sec: float = 30.0, history_kline_window_sec: float = 30.0, history_kline_max_calls: int = 60, gateway: Any = None, snapshot_batch_size: int | None = None, snapshot_fallback_max_codes: int = 100, snapshot_fallback_batch_size: int = 20, include_realized_volatility: bool = False, market_data_provider: str = "opend", fetch_symbol_request_fn: Callable[..., dict[str, Any]] | None = None, deadline: float | None = None, cancelled: Callable[[], bool] | None = None) -> dict[str, Any]:
    return (fetch_symbol_request_fn or fetch_symbol_request)(
        FetchSymbolRequest(
            symbol=symbol,
            market_data_provider=market_data_provider,
            deadline=deadline,
            cancelled=cancelled,
            limit_expirations=limit_expirations,
            host=host,
            port=port,
            spot_override=spot_override,
            underlier_observation=underlier_observation,
            fetch_spot_if_missing=fetch_spot_if_missing,
            base_dir=base_dir,
            option_types=option_types,
            min_strike=min_strike,
            max_strike=max_strike,
            side_strike_windows=side_strike_windows,
            min_dte=min_dte,
            max_dte=max_dte,
            explicit_expirations=explicit_expirations,
            trading_date=trading_date,
            retry_max_attempts=retry_max_attempts,
            retry_time_budget_sec=retry_time_budget_sec,
            retry_base_delay_sec=retry_base_delay_sec,
            retry_max_delay_sec=retry_max_delay_sec,
            no_retry=no_retry,
            chain_cache=chain_cache,
            chain_cache_force_refresh=chain_cache_force_refresh,
            freshness_policy=freshness_policy,
            max_wait_sec=max_wait_sec,
            option_chain_window_sec=option_chain_window_sec,
            option_chain_max_calls=option_chain_max_calls,
            snapshot_max_wait_sec=snapshot_max_wait_sec,
            snapshot_window_sec=snapshot_window_sec,
            snapshot_max_calls=snapshot_max_calls,
            expiration_max_wait_sec=expiration_max_wait_sec,
            expiration_window_sec=expiration_window_sec,
            expiration_max_calls=expiration_max_calls,
            history_kline_max_wait_sec=history_kline_max_wait_sec,
            history_kline_window_sec=history_kline_window_sec,
            history_kline_max_calls=history_kline_max_calls,
            gateway=gateway,
            snapshot_batch_size=snapshot_batch_size,
            snapshot_fallback_max_codes=snapshot_fallback_max_codes,
            snapshot_fallback_batch_size=snapshot_fallback_batch_size,
            include_realized_volatility=bool(include_realized_volatility),
        )
    )


def _query_filter_mask(chain: pd.DataFrame, filters: list[dict[str, Any]], today: date) -> pd.Series:
    """OR complete query predicates, never their strike/DTE bounding boxes."""
    keep = pd.Series(False, index=chain.index, dtype=bool)
    strikes = pd.to_numeric(chain["strike_price"], errors="raise")
    dtes = chain["expiration"].map(lambda value: (date.fromisoformat(value) - today).days)
    for item in filters:
        if not isinstance(item, dict) or set(item) - {"option_type", "min_strike", "max_strike", "min_dte", "max_dte"}:
            raise ValueError("invalid query filter")
        side = item.get("option_type")
        if side not in {"put", "call"}:
            raise ValueError("invalid query filter option_type")
        mask = chain["_ot"] == side
        for field, values in (("strike", strikes), ("dte", dtes)):
            lower, upper = item.get("min_" + field), item.get("max_" + field)
            for bound in (lower, upper):
                if bound is not None and (isinstance(bound, bool) or not isinstance(bound, (int, float)) or not math.isfinite(bound) or bound < 0 or (field == "strike" and bound == 0) or (field == "dte" and int(bound) != bound)):
                    raise ValueError("invalid query filter " + field)
            if lower is not None and upper is not None and lower > upper:
                raise ValueError("invalid query filter bounds")
            if lower is not None:
                mask &= values >= lower
            if upper is not None:
                mask &= values <= upper
        keep |= mask
    return keep


def _fetch_query_chain(
    *, gateway: Any, request: FetchSymbolRequest, underlier_code: str, today: date,
    explicit_expirations_norm: list[str], limits: OpenDFetchLimits, identity: tuple,
) -> SymbolOptionChainResult:
    """Assemble the bounded request with existing discovery, selection and chain owners."""
    controls = {"deadline": request.deadline, "cancelled": request.cancelled}
    cache = request.query_cache
    diagnostic_kwargs = {"diagnostics": cache.diagnostics} if cache is not None else {}
    retry = partial(retry_futu_gateway_call, **controls, **diagnostic_kwargs)
    limited = partial(rate_limited_opend_call, **controls, **diagnostic_kwargs)
    metrics: dict[str, Any] = {"expiration_opend_calls": 0, "expiration_cache_hits": 0}
    check_fetch_control(**controls)
    phase_started = time.monotonic()
    try:
        if explicit_expirations_norm:
            all_expirations = list(explicit_expirations_norm)
        elif cache is not None and identity in cache.expirations:
            all_expirations = list(cache.expirations[identity])
            cache.reuse_hits += 1
        else:
            all_expirations = list_option_expirations_with_gateway(
                gateway, underlier_code=underlier_code, base_dir=request.effective_base_dir,
                expiration_limit=limits.option_expiration, no_retry=request.no_retry,
                retry_max_attempts=request.retry_max_attempts,
                retry_time_budget_sec=request.retry_time_budget_sec,
                retry_base_delay_sec=request.retry_base_delay_sec,
                retry_max_delay_sec=request.retry_max_delay_sec,
                retry_call=retry, rate_limited_call=limited, asof_date=today.isoformat(), metrics=metrics,
            )
            check_fetch_control(**controls)
            if cache is not None:
                cache.expirations[identity] = list(all_expirations)
    finally:
        if cache is not None:
            cache.record_phase("expiration", phase_started)
            calls = cache.diagnostics["opend_calls"]
            calls["option_expiration"] = calls.get("option_expiration", 0) + metrics.get("expiration_opend_calls", 0)
            cache.diagnostics["persistent_cache_hits"] = cache.diagnostics.get("persistent_cache_hits", 0) + metrics.get("expiration_cache_hits", 0)
    selected = select_symbol_expirations(
        expirations_all=all_expirations, explicit_expirations_norm=explicit_expirations_norm,
        limit_expirations=request.limit_expirations, min_dte=request.min_dte,
        max_dte=request.max_dte, today=today,
    )
    if request.query_filters is not None:
        # Apply the exact DTE union before consuming unique chain work too.
        synthetic = pd.DataFrame([
            {"expiration": exp, "strike_price": 1, "_ot": item["option_type"]}
            for exp in selected for item in request.query_filters
        ], columns=["expiration", "strike_price", "_ot"])
        dte_filters = [{**item, "min_strike": None, "max_strike": None} for item in request.query_filters]
        selected = sorted(set(synthetic.loc[_query_filter_mask(synthetic, dte_filters, today), "expiration"]))
    metrics.update(expiration_enumeration_complete=True, requested_expirations=list(selected),
                   available_expirations=list(all_expirations))
    if not selected:
        metrics.update(status="ok", source_outcome="success_empty", reason_code="no_expirations",
                       expiration_statuses={}, enumeration_complete=True)
        return SymbolOptionChainResult([], all_expirations, selected, metrics)
    phase_started = time.monotonic()
    try:
        result = fetch_option_chains(
            gateway=gateway,
            request=OptionChainFetchRequest(
                symbol=request.symbol, underlier_code=underlier_code, expirations=selected,
                host=request.host, port=request.port, option_types=request.option_types,
                base_dir=request.effective_base_dir, asof_date=today.isoformat(),
                freshness_policy=request.freshness_policy, chain_cache=request.chain_cache,
                is_force_refresh=request.chain_cache_force_refresh,
                max_wait_sec=limits.option_chain.max_wait_sec, window_sec=limits.option_chain.window_sec,
                max_calls=limits.option_chain.max_calls, no_retry=request.no_retry,
                retry_max_attempts=request.retry_max_attempts,
                retry_time_budget_sec=request.retry_time_budget_sec,
                retry_base_delay_sec=request.retry_base_delay_sec,
                retry_max_delay_sec=request.retry_max_delay_sec,
                query_cache=cache, **controls,
            ),
            retry_call=retry_futu_gateway_call,
        )
    finally:
        if cache is not None:
            cache.record_phase("chain", phase_started)
    check_fetch_control(**controls)
    metrics.update(result.to_meta())
    metrics["enumeration_complete"] = all(result.expiration_statuses.get(exp) in {"cache", "fetched", "empty"} for exp in selected)
    return SymbolOptionChainResult(result.rows, all_expirations, selected, metrics, result.frame)


def _should_resolve_closed_market_reference(
    request: FetchSymbolRequest, observation: OpeningUnderlierObservation,
) -> bool:
    """An explicit opt-in is enough; required-data scans are not query mode."""
    return bool(request.allow_closed_market_reference) and observation.status == "market_closed"


def _closed_market_reference(request: FetchSymbolRequest, observation: OpeningUnderlierObservation,
                             gateway: Any, now: datetime) -> dict[str, Any]:
    """Bind a just-fetched closed snapshot to its latest provider trading date."""
    from domain.domain.opening_quote_policy import resolve_closed_market_reference
    from domain.domain.expiration_dates import expiration_market_date

    today = expiration_market_date(now, observation.market)
    if today is None:
        raise ValueError("closed_market_invalid_market")
    source = datetime.fromisoformat(str(observation.observed_at_utc).replace("Z", "+00:00"))
    if source.tzinfo is None or source > now:
        raise ValueError("closed_market_source_time_invalid")
    source_day = expiration_market_date(source, observation.market)
    start, end = min(source_day, today) - timedelta(days=1), today + timedelta(days=14)
    fetched = fetch_market_calendar_receipts(
        market=observation.market,
        start=start,
        end=end,
        gateway=gateway,
        state_base_dir=request.effective_base_dir,
        limits_kwargs=request.limits.history_kline.call_kwargs(),
        deadline=request.deadline,
        cancelled=request.cancelled,
        pass_controls_to_gateway=False,
    )
    current_end = date.fromisoformat(fetched["end"])
    receipt = fetched["receipt"]
    dates = trading_calendar_dates(receipt, start=start, end=current_end)
    rows = receipt["rows"]
    if hasattr(rows, "to_dict"):
        rows = rows.to_dict("records")
    sessions = {}
    for row in rows:
        day = row.get("time") or row.get("date") or row.get("trade_date")
        kind = str(row["trade_date_type"]).strip().upper()
        if day in sessions and sessions[day] != kind:
            raise ValueError("closed_market_calendar_conflict")
        sessions[day] = kind
    calendar: dict[str, Any] = {
        "request_start": start.isoformat(),
        "request_end": current_end.isoformat(),
        "sessions": {day: sessions[day] for day in dates},
        "coverage_complete": True,
        "pagination_complete": True,
    }
    if "future_receipt" in fetched:
        calendar["future_receipt"] = fetched["future_receipt"]
    if "reviewed_next_year_dataset" in fetched:
        calendar["reviewed_next_year_dataset"] = fetched["reviewed_next_year_dataset"]
    if "scheduled_next_year" in fetched:
        calendar["scheduled_next_year"] = fetched["scheduled_next_year"]
    reference = resolve_closed_market_reference(observation=observation.to_dict(), calendar=calendar, now_utc=now)
    return {**reference, "calendar": calendar}


def fetch_symbol_request(
    request: FetchSymbolRequest,
    *,
    snapshot_fallback_max_codes: int | None = None,
    snapshot_fallback_batch_size: int | None = None,
) -> dict[str, Any]:
    check_fetch_control(request.deadline, request.cancelled)
    if request.query_filters is not None and request.query_cache is None:
        request = replace(request, query_cache=QueryFetchCache())
    controls = {"deadline": request.deadline, "cancelled": request.cancelled} if request.deadline is not None or request.cancelled is not None else {}
    query_mode = request.query_cache is not None or request.query_filters is not None or bool(controls)
    cache = request.query_cache
    diagnostics_before = deepcopy(cache.diagnostics) if cache is not None else {}
    reuse_before = cache.reuse_hits if cache is not None else 0
    fetch_diagnostics: dict[str, Any] = {}
    phase_name: str | None = "underlier"
    phase_started = time.monotonic()
    if not isinstance(request.fetch_spot_if_missing, bool):
        raise TypeError("fetch_spot_if_missing must be a bool")
    if snapshot_fallback_max_codes is not None or snapshot_fallback_batch_size is not None:
        request = replace(
            request,
            snapshot_fallback_max_codes=(
                int(snapshot_fallback_max_codes)
                if snapshot_fallback_max_codes is not None
                else request.snapshot_fallback_max_codes
            ),
            snapshot_fallback_batch_size=(
                int(snapshot_fallback_batch_size)
                if snapshot_fallback_batch_size is not None
                else request.snapshot_fallback_batch_size
            ),
        )
    symbol = request.symbol
    host = request.host
    port = request.port
    spot_override = request.spot_override
    option_types = request.option_types
    min_strike = request.min_strike
    max_strike = request.max_strike
    side_strike_windows = request.side_strike_windows
    min_dte = request.min_dte
    max_dte = request.max_dte
    explicit_expirations = request.explicit_expirations
    retry_max_attempts = request.retry_max_attempts
    retry_time_budget_sec = request.retry_time_budget_sec
    retry_base_delay_sec = request.retry_base_delay_sec
    retry_max_delay_sec = request.retry_max_delay_sec
    no_retry = request.no_retry
    chain_cache = request.chain_cache
    effective_base_dir = request.effective_base_dir
    u = normalize_underlier(symbol, base_dir=effective_base_dir)
    opend_limits = request.limits
    snapshot_limit = opend_limits.market_snapshot
    external_gateway = request.gateway is not None
    explicit_expirations_norm = sorted({
        exp
        for exp in (normalize_expiration_ymd(x) for x in (explicit_expirations or []))
        if exp
    })
    if request.trading_date is not None and not explicit_expirations_norm and not query_mode:
        raise ValueError(
            "anchored required-data request lacks explicit expirations"
        )
    spot_errors: list[dict[str, Any]] = []
    spot_fetch_meta: dict[str, Any] = {
        "spot_snapshot_opend_calls": 0,
        "spot_snapshot_requested_codes": 0,
        "spot_market_state_opend_calls": 0,
        "spot_market_state_requested_codes": 0,
    }
    today = _resolve_request_trading_date(value=request.trading_date, market=u.market)
    identity = (str(effective_base_dir.resolve()), host, int(port), u.market, u.code, today.isoformat())
    enumeration_meta: dict[str, Any] = {"expiration_enumeration_complete": False, "enumeration_complete": False, "query_scope_validated": False} if query_mode else {}
    rv_snapshot = RealizedVolatilitySnapshot(status="skipped", reason="not_requested")
    if external_gateway:
        gateway = request.gateway
    else:
        gateway = build_ready_futu_quote_gateway(
            host=host,
            port=int(port),
            is_option_chain_cache_enabled=bool(chain_cache),
            **controls,
        )

    try:
        check_fetch_control(**controls)
        if cache is not None and request.underlier_observation is None and spot_override is None and request.fetch_spot_if_missing and identity in cache.underliers:
            request = replace(request, underlier_observation=cache.underliers[identity].to_dict())
            cache.reuse_hits += 1
        underlier_observation: OpeningUnderlierObservation
        if request.underlier_observation is not None:
            underlier_observation = OpeningUnderlierObservation.from_mapping(
                request.underlier_observation
            )
            if (
                underlier_observation.code != u.code
                or underlier_observation.market != u.market
            ):
                raise ValueError("underlier observation identity mismatch")
            if (
                spot_override is not None
                and underlier_observation.last_price is not None
                and float(spot_override) != float(underlier_observation.last_price)
            ):
                raise ValueError("spot override contradicts underlier observation")
        elif spot_override is None and request.fetch_spot_if_missing:
            underlier_observation = get_underlier_observation_opend(
                gateway,
                u.code,
                market=u.market,
                base_dir=effective_base_dir,
                snapshot_max_wait_sec=snapshot_limit.max_wait_sec,
                snapshot_window_sec=snapshot_limit.window_sec,
                snapshot_max_calls=snapshot_limit.max_calls,
                errors=spot_errors,
                rate_limited_call=partial(rate_limited_opend_call, diagnostics=cache.diagnostics) if cache is not None else rate_limited_opend_call,
                metrics=spot_fetch_meta,
                **controls,
            )
        else:
            underlier_observation = OpeningUnderlierObservation(
                schema_version=OPENING_UNDERLIER_OBSERVATION_SCHEMA,
                code=u.code,
                market=u.market,
                last_price=to_float(spot_override),
                update_time=None,
                observed_at_utc=None,
                age_seconds=None,
                market_state=None,
                sec_status=None,
                suspension=None,
                status="data_unavailable",
                reason_code="underlier_observation_unattested",
            )
        check_fetch_control(**controls)
        if cache is not None and underlier_observation.status == "ready":
            cache.underliers[identity] = underlier_observation
        spot = underlier_observation.last_price
        if cache is not None:
            cache.record_phase("underlier", phase_started)
        phase_name = None
        closed_market_reference = None
        reference_error = None
        if _should_resolve_closed_market_reference(request, underlier_observation):
            try:
                closed_market_reference = _closed_market_reference(
                    request, underlier_observation, gateway, datetime.now(timezone.utc))
            except TimeoutError:
                raise
            except Exception as exc:
                reference_error = str(exc) if isinstance(exc, ValueError) else "closed_market_calendar_unavailable"
        if query_mode and underlier_observation.status != "ready" and closed_market_reference is None:
            return {
                "symbol": symbol, "underlier_code": u.code, "spot": spot,
                "expiration_count": 0, "expirations": [], "rows": [],
                "meta": {**enumeration_meta, "source": "opend", "status": "error",
                         "source_outcome": "not_attempted", "reason_code": reference_error or underlier_observation.reason_code,
                         "error_code": reference_error or underlier_observation.reason_code,
                         "underlier_observation": underlier_observation.to_dict(),
                         "fetch_diagnostics": fetch_diagnostics},
            }

        if request.query_filters is not None:
            _query_filter_mask(pd.DataFrame(columns=["_ot", "strike_price", "expiration"]), request.query_filters, today)
        if query_mode:
            chain_bundle = _fetch_query_chain(
                gateway=gateway, request=request, underlier_code=u.code, today=today,
                explicit_expirations_norm=explicit_expirations_norm, limits=opend_limits, identity=identity,
            )
            enumeration_meta = {key: chain_bundle.fetch_meta.get(key) for key in (
                "expiration_enumeration_complete", "enumeration_complete", "requested_expirations", "available_expirations",
            )}
        else:
            chain_bundle = fetch_symbol_option_chain(
                gateway=gateway, request=request, underlier_code=u.code, today=today,
                explicit_expirations_norm=explicit_expirations_norm, limits=opend_limits,
                retry_call=retry_futu_gateway_call, rate_limited_call=rate_limited_opend_call,
            )
        check_fetch_control(**controls)

        phase_name, phase_started = "filter", time.monotonic()
        # Reuse the fetched DataFrame when available to avoid records <-> DataFrame round trips.
        raw_chain = chain_bundle.frame
        chain: pd.DataFrame = raw_chain if isinstance(raw_chain, pd.DataFrame) else pd.DataFrame(chain_bundle.rows or [])
        fetch_result_meta = chain_bundle.fetch_meta or {}
        # Keep the frame and metadata, release the parallel row dictionaries.
        del raw_chain, chain_bundle
        if chain.empty:
            fetch_meta = dict(fetch_result_meta)
            status = str(fetch_meta.get('status') or 'error')
            source_outcome = str(
                fetch_meta.get('source_outcome') or 'provider_error'
            )
            reason_code = (
                str(fetch_meta.get('reason_code') or '').strip() or None
            )
            error_code = (
                str(fetch_meta.get('error_code') or '').strip() or None
            )
            raw_fetch_errors = fetch_meta.get('errors')
            fetch_errors = [item for item in raw_fetch_errors if isinstance(item, dict)] if isinstance(raw_fetch_errors, list) else []
            if request.include_realized_volatility and source_outcome == "success_empty":
                rv_snapshot = _no_contracts_realized_volatility()
            elif request.include_realized_volatility:
                rv_snapshot = RealizedVolatilitySnapshot(
                    status="skipped",
                    reason="option_chain_unavailable",
                )
            error_message = next(
                (
                    str(item.get('message'))
                    for item in fetch_errors
                    if isinstance(item, dict) and str(item.get('message') or '').strip()
                ),
                error_code.lower() if error_code else None,
            )
            return {
                'symbol': symbol,
                'underlier_code': u.code,
                'spot': spot,
                'expiration_count': 0,
                'expirations': [],
                'rows': [],
                'meta': {
                    "fetch_diagnostics": fetch_diagnostics,
                **enumeration_meta,
                    # Query scope is validated above; per-expiry statuses attest coverage.
                    'query_scope_validated': query_mode or source_outcome == 'success_empty',
                    **({'closed_market_reference': closed_market_reference} if closed_market_reference else {}),
                    'source': 'opend',
                    'host': host,
                    'port': port,
                    'status': status,
                    'error_code': error_code,
                    'error': error_message,
                    'source_outcome': source_outcome,
                    'reason_code': reason_code,
                    'expiration_statuses': fetch_meta.get('expiration_statuses') or {},
                    'errors': fetch_errors,
                    'diagnostics': fetch_meta.get('diagnostics') or [],
                    'spot_errors': spot_errors,
                    'from_cache_expirations': fetch_meta.get('from_cache_expirations') or [],
                    'fetched_expirations': fetch_meta.get('fetched_expirations') or [],
                    'stale_cache_expirations': fetch_meta.get('stale_cache_expirations') or [],
                    'stale_cache_asof_dates': fetch_meta.get('stale_cache_asof_dates') or {},
                    'expiration_opend_calls': int(fetch_meta.get('expiration_opend_calls') or 0),
                    'expiration_cache_hits': int(fetch_meta.get('expiration_cache_hits') or 0),
                    'opend_call_count': int(fetch_meta.get('opend_call_count') or 0),
                    'rate_gate_wait_sec': float(fetch_meta.get('rate_gate_wait_sec') or 0.0),
                    'spot_snapshot_opend_calls': int(spot_fetch_meta.get('spot_snapshot_opend_calls') or 0),
                    'spot_snapshot_requested_codes': int(spot_fetch_meta.get('spot_snapshot_requested_codes') or 0),
                    'spot_market_state_opend_calls': int(spot_fetch_meta.get('spot_market_state_opend_calls') or 0),
                    'spot_market_state_requested_codes': int(spot_fetch_meta.get('spot_market_state_requested_codes') or 0),
                    'underlier_observation': underlier_observation.to_dict(),
                    **_snapshot_completeness_meta(None, empty_complete=(source_outcome == "success_empty")),
                    'realized_volatility': rv_snapshot.to_meta(),
                    'source_observed_at': fetch_meta.get('source_observed_at'),
                    'completed_at_utc': fetch_meta.get('completed_at_utc'),
                    'trading_date': today.isoformat(),
                },
            }

        # Carry only filter and quote-evidence inputs through the strike masks.
        # Keep missing columns absent so existing validation still detects them.
        chain_inputs = (
            "code", "strike_time", "strike_price", "option_type", "lot_size",
            "option_standard_type", "stock_owner", "stock_type", "suspension",
        )
        chain = chain.loc[:, chain.columns.isin(chain_inputs)].copy(deep=False)
        chain['expiration'] = chain['strike_time'].astype(str).str.slice(0, 10)
        available_expirations = {x for x in chain['expiration'] if isinstance(x, str) and len(x) >= 10}
        if explicit_expirations_norm:
            expirations = [exp for exp in explicit_expirations_norm if exp in available_expirations]
        else:
            expirations = sorted(available_expirations)
            if request.limit_expirations:
                expirations = expirations[: int(request.limit_expirations)]

        chain = cast(pd.DataFrame, chain[chain['expiration'].isin(expirations)].copy())

        # Early filters BEFORE snapshots (performance-critical). Malformed provider
        # data or request bounds are provider failures, never proof of emptiness.
        chain, requested_option_types = _filter_option_chain_for_request(
            chain=chain,
            option_types=option_types,
            min_strike=min_strike,
            max_strike=max_strike,
            side_strike_windows=side_strike_windows,
        )
        if request.query_filters is not None:
            chain = chain.loc[_query_filter_mask(chain, request.query_filters, today)].copy()
            expirations = sorted(set(chain["expiration"]))
        # Box each string once for scope coverage, quote requests and output rows.
        if isinstance(chain["code"].dtype, pd.StringDtype):
            chain["code"] = chain["code"].astype(object)
        option_chain_scope_coverage = _build_option_chain_scope_coverage(
            chain=chain,
            option_types=requested_option_types,
            expirations=enumeration_meta.get("requested_expirations", expirations),
            expiration_statuses=fetch_result_meta.get("expiration_statuses"),
        )

        # Fetch snapshots for option codes in batches
        option_codes = list(dict.fromkeys(str(x) for x in chain['code'].tolist() if isinstance(x, str) and x))
        if cache is not None:
            cache.reserve_quotes(identity, option_codes)

        if cache is not None:
            cache.record_phase("filter", phase_started)
        phase_name, phase_started = "history_rv", time.monotonic()
        if request.include_realized_volatility:
            if option_codes:
                rv_date = date.fromisoformat(closed_market_reference["reference_date"]) if closed_market_reference else today
                rv_identity = (*identity[:-1], rv_date.isoformat())
                prefetch_facts = _PREFETCH_RV_FACTS.get()
                facts_cache = None
                if cache is not None:
                    facts_cache = cache.history.setdefault(rv_identity, {"diagnostics": cache.diagnostics})
                elif prefetch_facts is not None:
                    facts_cache = prefetch_facts.for_underlier(rv_identity)
                with (facts_cache or {}).get("lock", nullcontext()):
                    check_fetch_control(**controls)
                    snapshots = (facts_cache or {}).get("snapshots")
                    rv_scope = tuple(expirations)
                    if snapshots is not None and rv_scope in snapshots:
                        rv_snapshot = deepcopy(snapshots[rv_scope])
                    else:
                        from src.application.provider_admission import (
                            market_data_source,
                            resolve_market_quote_port,
                        )

                        rv_provider = str(request.market_data_provider or "opend").strip() or "opend"
                        rv_quote_port = resolve_market_quote_port(provider=rv_provider)
                        rv_snapshot = fetch_realized_volatility_snapshot(
                            gateway,
                            underlier_code=u.code,
                            trading_day=rv_date,
                            market=u.market,
                            expirations=expirations,
                            base_dir=effective_base_dir,
                            history_kline_max_wait_sec=opend_limits.history_kline.max_wait_sec,
                            history_kline_window_sec=opend_limits.history_kline.window_sec,
                            history_kline_max_calls=opend_limits.history_kline.max_calls,
                            provider_source=market_data_source(rv_provider),
                            quote_port=rv_quote_port,
                            **({"facts_cache": facts_cache} if facts_cache is not None else {}),
                            **controls,
                        )
                        if snapshots is not None and rv_snapshot.status == "ok":
                            snapshots[rv_scope] = deepcopy(rv_snapshot)
            else:
                rv_snapshot = _no_contracts_realized_volatility()

        if cache is not None:
            cache.record_phase("history_rv", phase_started)
        phase_name, phase_started = "snapshot", time.monotonic()
        snapshot_result = fetch_option_snapshots(
            # This path publishes selected quote fields and receipts only.
            capture_provider_responses=False,
            **({"diagnostics": cache.diagnostics} if cache is not None else {}),
            **controls,
            **({"snapshot_cache": cache.snapshots.setdefault(identity, {})} if cache is not None else {}),
            option_codes=option_codes,
            gateway=gateway,
            snapshot_limit=snapshot_limit,
            base_dir=effective_base_dir,
            snapshot_batch_size=request.snapshot_batch_size,
            snapshot_fallback_max_codes=request.snapshot_fallback_max_codes,
            snapshot_fallback_batch_size=request.snapshot_fallback_batch_size,
            no_retry=no_retry,
            retry_max_attempts=retry_max_attempts,
            retry_time_budget_sec=retry_time_budget_sec,
            retry_base_delay_sec=retry_base_delay_sec,
            retry_max_delay_sec=retry_max_delay_sec,
            retry_call=retry_futu_gateway_call,
            rate_limited_call=partial(rate_limited_opend_call, snapshot_gate_observation=fetch_diagnostics),
            classify_error=classify_option_chain_error,
        )
        if cache is not None:
            cache.record_phase("snapshot", phase_started)
        phase_name, phase_started = "normalization", time.monotonic()
        snapshot_fetch_diagnostics = {
            "batch_receipts": list(snapshot_result.batch_receipts),
            "attempt_errors": list(snapshot_result.attempt_errors),
            "errors": list(snapshot_result.errors),
        }
        snap_map = snapshot_result.snap_map
        snapshot_errors = snapshot_result.errors
        snapshot_meta = {
            **_snapshot_completeness_meta(snapshot_result),
            'snapshot_opend_call_count': int(snapshot_result.opend_call_count),
            'snapshot_requested_at_utc': snapshot_result.requested_at_utc,
            'snapshot_received_at_utc': snapshot_result.received_at_utc,
            'snapshots_rows': int(len(snap_map)),
            'snapshot_fallback_filled': int(snapshot_result.fallback_filled),
            'snapshot_fallback_failed': int(snapshot_result.fallback_failed),
            'snapshot_errors': snapshot_errors,
        }
        # Raw provider responses can be much wider than the selected quote fields.
        del snapshot_result

        rows: list[dict[str, Any]] = []

        chain_columns = tuple(map(str, chain.columns))
        # A duplicate chain row still needs the same quote. Otherwise consume
        # this request's private map as the normalized output grows.
        take_snapshot = snap_map.pop if len(option_codes) == len(chain) else snap_map.get
        # Most contracts share batch timestamps and security metadata. Bound
        # this per-request pool even when every last trade has a distinct time.
        quote_text: dict[str | None, str | None] = {}

        def shared_text(value: str | None) -> str | None:
            if len(quote_text) >= 1024:
                quote_text.clear()
            return quote_text.setdefault(value, value)

        expiry_fields: dict[str, tuple[str, int | None, dict[str, Any]]] = {}
        check_fetch_control(**controls)
        for r in chain.itertuples(index=False, name=None):
            check_fetch_control(**controls)
            chain_record = dict(zip(chain_columns, r, strict=True))
            opt_code = str(chain_record.get('code'))
            exp = str(chain_record.get('expiration'))
            if exp not in expiry_fields:
                try:
                    dte = (_as_date(exp) - today).days
                except Exception:
                    dte = None
                expiry_fields[exp] = (exp, dte, rv_snapshot.to_row_fields(dte=dte, expiration=exp))
            exp, dte, rv_fields = expiry_fields[exp]

            strike = to_float(chain_record.get('strike_price'))
            option_type = shared_text(chain_record["_ot"])

            srow = take_snapshot(opt_code, None)
            option_observation = normalize_option_observation(
                expected_owner=u.code,
                market=u.market,
                currency=u.currency,
                chain_row=chain_record,
                snapshot_row=srow,
                underlier_observation=underlier_observation,
                snapshot_requested_at_utc=(srow or {}).get("snapshot_requested_at_utc"),
                snapshot_received_at_utc=(srow or {}).get("snapshot_received_at_utc"),
                **({"closed_market_reference": closed_market_reference} if closed_market_reference else {}),
            )
            last_price = option_observation.last_price
            bid = option_observation.bid
            ask = option_observation.ask
            bid_volume = option_observation.bid_volume
            ask_volume = option_observation.ask_volume
            vol = option_observation.volume
            oi = option_observation.open_interest
            iv = option_observation.implied_volatility
            delta = option_observation.delta
            gamma = option_observation.gamma
            theta = option_observation.theta
            vega = option_observation.vega
            rho = option_observation.rho
            multiplier = option_observation.multiplier

            row = {
                'symbol': symbol,
                'market': u.market,
                'option_type': option_type,
                'expiration': exp,
                'dte': dte,
                'contract_symbol': opt_code,  # keep column name, value becomes futu option code
                'strike': strike,
                'spot': spot,
                'spot_update_time': underlier_observation.update_time,
                'spot_observed_at_utc': underlier_observation.observed_at_utc,
                'spot_age_seconds': underlier_observation.age_seconds,
                'market_state': underlier_observation.market_state,
                'underlier_sec_status': underlier_observation.sec_status,
                'underlier_suspension': underlier_observation.suspension,
                'underlier_observation_status': underlier_observation.status,
                'underlier_observation_reason_code': underlier_observation.reason_code,
                'bid': bid,
                'ask': ask,
                'bid_volume': bid_volume,
                'ask_volume': ask_volume,
                'last_price': last_price,
                'mid': calc_mid(bid, ask, last_price),
                'volume': vol,
                'open_interest': oi,
                'implied_volatility': iv,
                **rv_fields,
                'in_the_money': None,
                'currency': u.currency,
                'otm_pct': None,
                'delta': delta,
                'delta_source': option_observation.delta_source,
                'delta_unit': option_observation.delta_unit,
                'delta_reason_code': option_observation.delta_reason_code,
                'gamma': gamma,
                'theta': theta,
                'vega': vega,
                'rho': rho,
                # contract multiplier (shares per contract)
                'multiplier': multiplier,
                'last_price_update_time': shared_text(option_observation.last_price_update_time),
                'last_price_observed_at_utc': shared_text(option_observation.last_price_observed_at_utc),
                'last_price_age_seconds': option_observation.last_price_age_seconds,
                'last_price_activity_status': option_observation.last_price_activity_status,
                'snapshot_requested_at_utc': shared_text(option_observation.snapshot_requested_at_utc),
                'snapshot_received_at_utc': shared_text(option_observation.snapshot_received_at_utc),
                'snapshot_age_seconds': option_observation.snapshot_age_seconds,
                'price_tick': option_observation.price_tick,
                'option_standard_type': shared_text(option_observation.option_standard_type),
                'stock_owner': shared_text(option_observation.stock_owner),
                'stock_type': shared_text(option_observation.stock_type),
                'option_sec_status': shared_text(option_observation.sec_status),
                'option_suspension': option_observation.suspension,
                'chain_multiplier': option_observation.chain_multiplier,
                'snapshot_multiplier': option_observation.snapshot_multiplier,
                'opening_contract_status': option_observation.status,
                'opening_contract_reason_codes': list(option_observation.reason_codes),
            }

            if strike is not None and spot is not None and spot > 0 and option_type in ('put','call'):
                if option_type == 'put':
                    row['otm_pct'] = (spot - strike) / spot
                else:
                    row['otm_pct'] = (strike - spot) / spot

            if closed_market_reference:
                row["closed_market_reference"] = closed_market_reference
                row["reference_dte"] = (_as_date(exp) - date.fromisoformat(closed_market_reference["reference_date"])).days
            rows.append(row)

        raw_fetch_errors = fetch_result_meta.get('errors')
        fetch_errors = [item for item in raw_fetch_errors if isinstance(item, dict)] if isinstance(raw_fetch_errors, list) else []
        rv_error = (
            _required_realized_volatility_error(
                rv_snapshot,
                expirations=[str(row.get("expiration") or "") for row in rows],
            )
            if request.include_realized_volatility and option_codes
            else None
        )
        combined_errors = [*fetch_errors, *snapshot_errors, *([rv_error] if rv_error is not None else [])]
        status = str(fetch_result_meta.get('status') or 'ok')
        error_code = fetch_result_meta.get('error_code')
        if not snapshot_meta["snapshot_complete"]:
            status = 'error'
            error_code = SNAPSHOT_COVERAGE_INCOMPLETE
        elif rv_error is not None:
            status = 'error'
            error_code = REQUIRED_REALIZED_VOLATILITY_INCOMPLETE
        fetch_error_message = next(
            (
                str(item.get('message'))
                for item in combined_errors
                if isinstance(item, dict)
                and str(item.get('error_code') or '').strip() == str(error_code or '').strip()
                and str(item.get('message') or '').strip()
            ),
            next(
                (
                    str(item.get('message'))
                    for item in combined_errors
                    if status != 'ok'
                    and isinstance(item, dict)
                    and str(item.get('message') or '').strip()
                ),
                None,
            ),
        )
        completed_at_utc = _utc_now_iso()
        source_observed_at = fetch_result_meta.get('source_observed_at') or completed_at_utc
        scope_rows = [
            scope
            for scope in option_chain_scope_coverage['scopes']
            if isinstance(scope, dict)
        ]
        filtered_empty = (
            not option_codes
            and str(fetch_result_meta.get('source_outcome') or '').strip().lower()
            == 'success_rows'
            and (bool(scope_rows) or bool(enumeration_meta.get("enumeration_complete")))
            and all(
                str(scope.get('chain_status') or '').strip()
                in {'cache', 'fetched', 'empty'}
                for scope in scope_rows
            )
        )
        source_outcome = (
            'success_empty'
            if filtered_empty
            else fetch_result_meta.get('source_outcome')
        )
        reason_code = (
            'no_contract_rows'
            if filtered_empty
            else fetch_result_meta.get('reason_code')
        )

        check_fetch_control(**controls)
        return {
            'symbol': symbol,
            'underlier_code': u.code,
            'spot': spot,
            'expiration_count': len(expirations),
            'expirations': expirations,
            'rows': rows,
            'meta': {
                "fetch_diagnostics": fetch_diagnostics,
                "snapshot_fetch_diagnostics": snapshot_fetch_diagnostics,
                **enumeration_meta,
                'query_scope_validated': True,
                **({'closed_market_reference': closed_market_reference} if closed_market_reference else {}),
                'source': 'opend',
                'host': host,
                'port': port,
                'status': status,
                'error_code': error_code,
                'error': fetch_error_message,
                'source_outcome': source_outcome,
                'reason_code': reason_code,
                'expiration_statuses': fetch_result_meta.get('expiration_statuses') or {},
                'errors': combined_errors,
                'diagnostics': fetch_result_meta.get('diagnostics') or [],
                'from_cache_expirations': fetch_result_meta.get('from_cache_expirations') or [],
                'fetched_expirations': fetch_result_meta.get('fetched_expirations') or [],
                'stale_cache_expirations': fetch_result_meta.get('stale_cache_expirations') or [],
                'stale_cache_asof_dates': fetch_result_meta.get('stale_cache_asof_dates') or {},
                'expiration_opend_calls': int(fetch_result_meta.get('expiration_opend_calls') or 0),
                'expiration_cache_hits': int(fetch_result_meta.get('expiration_cache_hits') or 0),
                'opend_call_count': int(fetch_result_meta.get('opend_call_count') or 0),
                'rate_gate_wait_sec': float(fetch_result_meta.get('rate_gate_wait_sec') or 0.0),
                'spot_snapshot_opend_calls': int(spot_fetch_meta.get('spot_snapshot_opend_calls') or 0),
                'spot_snapshot_requested_codes': int(spot_fetch_meta.get('spot_snapshot_requested_codes') or 0),
                'spot_market_state_opend_calls': int(spot_fetch_meta.get('spot_market_state_opend_calls') or 0),
                'spot_market_state_requested_codes': int(spot_fetch_meta.get('spot_market_state_requested_codes') or 0),
                'underlier_observation': underlier_observation.to_dict(),
                'option_codes': len(option_codes),
                **snapshot_meta,
                'spot_errors': spot_errors,
                'realized_volatility': rv_snapshot.to_meta(),
                'side_strike_windows': side_strike_windows or {},
                'option_chain_scope_coverage': option_chain_scope_coverage,
                'source_observed_at': source_observed_at,
                'completed_at_utc': completed_at_utc,
                'trading_date': today.isoformat(),
            },
        }
    except Exception as e:
        check_fetch_control(**controls)
        error_text = f'{type(e).__name__}: {e}'
        return {
            'symbol': symbol,
            'underlier_code': (u.code if 'u' in locals() else None),
            'spot': spot_override,
            'expiration_count': 0,
            'expirations': [],
            'rows': [],
            'meta': {
                'source': 'opend',
                'host': host,
                'port': port,
                'status': 'error',
                "fetch_diagnostics": fetch_diagnostics,
                **enumeration_meta,
                'enumeration_complete': False,
                'query_scope_validated': False,
                'error_code': 'query_range_exceeded' if isinstance(e, FetchRangeExceeded) else classify_option_chain_error(e),
                'error': error_text,
                'spot_errors': spot_errors,
                **_snapshot_completeness_meta(None, empty_complete=False),
                'realized_volatility': rv_snapshot.to_meta(),
            },
        }

    finally:
        if cache is not None:
            if phase_name is not None:
                cache.record_phase(phase_name, phase_started)
            calls = cache.diagnostics["opend_calls"]
            for endpoint, key in (("market_snapshot", "spot_snapshot_opend_calls"), ("market_state", "spot_market_state_opend_calls")):
                calls[endpoint] = calls.get(endpoint, 0) + spot_fetch_meta.get(key, 0)
            cache.diagnostics["reuse_hits"] += cache.reuse_hits - reuse_before
            for key, value in cache.diagnostics.items():
                before = diagnostics_before.get(key, {} if isinstance(value, dict) else 0)
                fetch_diagnostics[key] = ({name: count - before.get(name, 0) for name, count in value.items()}
                                          if isinstance(value, dict) else value - before)
            fetch_diagnostics["unique_chain_units"] = len(cache.chain_units)
            fetch_diagnostics["unique_quote_contracts"] = len(cache.quote_units)
        if not external_gateway:
            try:
                gateway.close()
            except Exception:
                pass
