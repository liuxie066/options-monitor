from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timezone
import importlib
import json
import logging
import multiprocessing
from pathlib import Path
import time
from typing import Any, Callable

from domain.domain.tool_boundary import SCHEMA_VERSION_V1, normalize_tool_execution_payload
from domain.domain.fetch_source import is_futu_fetch_source, resolve_symbol_fetch_source
from domain.domain.symbol_identity import resolve_symbol_identity
from domain.storage.repositories import state_repo
from src.application.config_sections import (
    resolve_templates_config,
    resolve_watchlist_config,
)
from src.application.config_profiles import apply_profiles
from src.application.provider_admission import (
    ProviderQuoteSessionPool,
    fetch_symbol_with_provider as fetch_symbol,
    is_market_rate_limit_error,
    market_data_source,
    open_quote_session_pool,
    own_provider_worker_scope,
    require_market_quote_port,
    resolve_market_data_provider_name,
    resolve_market_quote_port,
    resolve_option_chain_port,
    retry_quote_call,
    unavailable_underlier_observation,
)
from src.ports.errors import PortRouteUnavailableError
from src.ports.market_quote import MarketQuoteRoute
from src.ports.option_chain import OptionChainQuery
from src.application.account_config import build_account_runtime_config
from src.application.multi_tick.opening_chain_warmup import (
    _opening_chain_warmup_summary,
    warm_required_data_chain_cache,
)
from src.application.opend_fetch_config import resolve_opend_batch_config, resolve_opend_fetch_config
from src.application.opend_fetch_config import OpenDEndpointRateLimit
from src.application import opend_utils
from src.application.expiration_normalization import within_option_chain_window
from src.application.provider_admission import (
    build_market_symbol_fetch_command,
    classify_market_error,
)
from src.application.required_data_fetching import (
    RequiredDataFetchRequest,
    bind_merged_payload_evidence,
    bind_required_data_child_request_evidence,
    build_fetch_request_from_spec,
    merge_required_data_payloads,
)
from src.application.required_data_planning import (
    RequiredDataFetchPlanBundle,
    RequiredDataPlanningIdentity,
    _merge_same_side_plans as _merge_required_data_side_plans,
    _merge_side_plans as _merge_required_data_fetch_specs,
    build_required_data_fetch_plan,
    freeze_required_data_planning_identity,
)
from src.infrastructure.fetch_control import check_fetch_control, wait_fetch_control
from src.application.required_data_plan_identity import (
    build_required_data_fetch_binding,
    validate_required_data_failed_planning_scopes,
    build_required_data_expected_fetch_contract,
    required_data_planned_empty_reason,
)
from src.application.required_data_prefetch_planning import (
    _has_any_market_demand,
    build_cross_account_prefetch_config,
    build_prefetch_budget_plan,
    build_prefetch_symbol_plan,
    estimate_prefetch_option_chain_calls,
    required_data_plan_id,
)
from src.infrastructure.io_utils import has_shared_required_data as _has_shared_required_data
from src.infrastructure.private_storage import exclusive_private_file_lock


_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "ToolExecutionIntent": ("domain.services", "ToolExecutionIntent"),
    "ToolExecutionService": ("domain.services", "ToolExecutionService"),
    "adapt_opend_tool_payload": ("domain.services", "adapt_opend_tool_payload"),
    "prepared_context_phase": ("src.application.multi_tick_audit", "prepared_context_phase"),
    "earnings_calendar_scan_date": ("src.application.earnings_calendar", "earnings_calendar_scan_date"),
    "PrefetchCoordinator": ("src.application.multi_tick.prefetch_coordinator", "PrefetchCoordinator"),
    "PrefetchCoordinatorResult": ("src.application.multi_tick.prefetch_coordinator", "PrefetchCoordinatorResult"),
    "finalize_required_data_quote_candidate": ("src.application.opend_symbol_outputs", "finalize_required_data_quote_candidate"),
    "find_fresh_required_data_quote_receipts": ("src.application.opend_symbol_outputs", "find_fresh_required_data_quote_receipts"),
    "validate_required_data_payload_candidate": ("src.application.opend_symbol_outputs", "validate_required_data_payload_candidate"),
    "summarize_prefetch_fetch_metrics": ("src.application.required_data_observability", "summarize_prefetch_fetch_metrics"),
    "summarize_required_data_prefetch_run": ("src.application.required_data_observability", "summarize_required_data_prefetch_run"),
    "record_atm_iv_from_payload": ("src.application.atm_iv_history", "record_atm_iv_from_payload"),
    "run_command": ("src.infrastructure.external_services", "run_command"),
    "tick_subprocess_env": ("src.application.runtime_trigger_context", "tick_subprocess_env"),
}


def _lazy(name: str) -> Any:
    if name in globals():
        return globals()[name]
    module_name, attr = _LAZY_IMPORTS[name]
    value = getattr(importlib.import_module(module_name), attr)
    globals()[name] = value
    return value


def __getattr__(name: str) -> Any:
    if name in _LAZY_IMPORTS:
        return _lazy(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_PREFETCH_GATEWAYS: ContextVar[ProviderQuoteSessionPool | None] = ContextVar(
    "prefetch_gateways", default=None,
)


class _PrefetchGatewayPool:
    """Route scheduled work to its invocation's pool and allow standalone calls."""

    def __init__(self) -> None:
        self._fallback: ProviderQuoteSessionPool | None = None

    def _active(self) -> ProviderQuoteSessionPool:
        pool = _PREFETCH_GATEWAYS.get()
        if pool is not None:
            return pool
        if self._fallback is None:
            self._fallback = open_quote_session_pool(provider="opend")
        return self._fallback

    @property
    def _pool(self) -> Any:
        return self._active()._pool

    def open_session(
        self,
        quote_port: Any,
        route: MarketQuoteRoute | None = None,
        *,
        chain_cache: bool = True,
        **controls: Any,
    ) -> Any:
        return self._active().open_session(
            quote_port,
            route,
            chain_cache=chain_cache,
            **controls,
        )

    def get_gateway(self, **kwargs: Any) -> Any:
        return self._active().get_gateway(**kwargs)

    def mark_success(self) -> None:
        self._active().mark_success()

    def mark_failure(self, failure: Any, *, close_after: int | None = None) -> None:
        if close_after is None:
            self._active().mark_failure(failure)
        else:
            self._active().mark_failure(failure, close_after=close_after)

    def close_current_thread(self) -> None:
        self._active().close_current_thread()

    def close_registered(self) -> None:
        if self._fallback is not None:
            self._fallback.close_registered()


_gateway_pool = _PrefetchGatewayPool()
_logger = logging.getLogger(__name__)
_DEFAULT_PREFETCH_MAX_WORKERS = 2

# Compatibility surface for older tests and operational monkeypatches.
has_shared_required_data = _has_shared_required_data


def _to_int(v: Any, default: int) -> int:
    try:
        return int(v)
    except Exception:
        return int(default)


def _as_dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _resolve_prefetch_max_workers(cfg: dict[str, Any]) -> int:
    runtime = _as_dict(cfg.get("runtime"))
    runtime_prefetch_cfg = _as_dict(runtime.get("prefetch"))
    prefetch_cfg = _as_dict(cfg.get("prefetch"))
    v = runtime.get("prefetch_max_workers")
    if v is None:
        v = runtime_prefetch_cfg.get("max_workers")
    if v is None:
        v = prefetch_cfg.get("max_workers")
    n = _to_int(v, _DEFAULT_PREFETCH_MAX_WORKERS)
    return n if n > 0 else _DEFAULT_PREFETCH_MAX_WORKERS


def _resolve_execution_mode(cfg: dict[str, Any]) -> str:
    runtime = _as_dict(cfg.get("runtime"))
    prefetch_cfg = _as_dict(runtime.get("prefetch"))
    mode = str(prefetch_cfg.get("execution_mode") or "inprocess").strip().lower()
    return mode if mode in {"inprocess", "subprocess"} else "inprocess"


def _resolve_failure_budget(cfg: dict[str, Any]) -> tuple[int, int]:
    runtime = _as_dict(cfg.get("runtime"))
    prefetch_cfg = _as_dict(cfg.get("prefetch"))
    max_consecutive = runtime.get("prefetch_fail_budget_consecutive")
    if max_consecutive is None:
        max_consecutive = prefetch_cfg.get("fail_budget_consecutive")
    max_total = runtime.get("prefetch_fail_budget_total")
    if max_total is None:
        max_total = prefetch_cfg.get("fail_budget_total")
    return (max(1, _to_int(max_consecutive, 3)), max(1, _to_int(max_total, 5)))


def _resolve_opend_fetch_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    resolved = resolve_opend_fetch_config(cfg)
    return {
        "option_chain": dict(resolved["option_chain"]),
        "market_snapshot": dict(resolved["market_snapshot"]),
        "option_expiration": dict(resolved["option_expiration"]),
        "history_kline": dict(resolved["history_kline"]),
    }


PlanningIdentityKey = tuple[str, str, str, int]


def _planning_identity_key(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    market_data_provider: str = "opend",
) -> PlanningIdentityKey:
    fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
    source, _decision = resolve_symbol_fetch_source(fetch_cfg)
    underlier = opend_utils.normalize_underlier(
        str(symbol_cfg.get("symbol") or ""),
        base_dir=base,
    )
    if str(market_data_provider or "opend").strip().lower() != "opend":
        route = _resolve_prefetch_quote_route(
            market_data_provider=market_data_provider,
            symbol=underlier.symbol,
            symbol_cfg=symbol_cfg,
            host=str(fetch_cfg.get("host") or ""),
            port=_to_int(fetch_cfg.get("port"), 0),
        )
        return (
            underlier.symbol.upper(),
            market_data_source(market_data_provider, source),
            _route_isolation_key_str(route),
            0,
        )
    return (
        underlier.symbol.upper(),
        market_data_source(market_data_provider, source),
        str(fetch_cfg.get("host") or "127.0.0.1").strip().lower(),
        _to_int(fetch_cfg.get("port") or 11111, 11111),
    )


def _planning_identity_for_symbol_cfg(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    identities: dict[PlanningIdentityKey, RequiredDataPlanningIdentity],
    market_data_provider: str = "opend",
) -> RequiredDataPlanningIdentity | None:
    try:
        return identities.get(_planning_identity_key(symbol_cfg, base=base, market_data_provider=market_data_provider))
    except Exception:
        return None


def _route_isolation_key_str(route: MarketQuoteRoute) -> str:
    return "|".join(str(part) for part in route.isolation_key())


def _resolve_prefetch_quote_route(
    *,
    market_data_provider: str,
    symbol: str,
    symbol_cfg: dict[str, Any] | None = None,
    host: str = "127.0.0.1",
    port: int = 11111,
) -> MarketQuoteRoute:
    provider = str(market_data_provider or "opend").strip().lower()
    if provider == "opend":
        return MarketQuoteRoute(
            provider=market_data_provider,
            source=market_data_source(market_data_provider),
            status="ok",
            opaque_binding={"host": str(host or "127.0.0.1").strip().lower(), "port": int(port)},
        )
    quote_port = resolve_market_quote_port(provider=market_data_provider)
    sealed_rk = (
        str(symbol_cfg.get("_sealed_fetch_binding_route_key") or "").strip()
        if isinstance(symbol_cfg, dict)
        else ""
    )
    cfg = {
        "market_data": {"provider": market_data_provider},
        "symbols": [dict(symbol_cfg)] if isinstance(symbol_cfg, dict) else [{"symbol": symbol}],
    }
    route = quote_port.resolve_route(cfg, symbol=symbol)
    if route.ok:
        if sealed_rk and route.neutral_route_key() != sealed_rk:
            raise PortRouteUnavailableError(
                f"market quote route mismatch for {symbol!r}: expected={sealed_rk!r} actual={route.neutral_route_key()!r}",
                provider=quote_port.provider_name,
            )
        return route
    if sealed_rk and route.status == "missing":
        fetch_cfg = _as_dict(symbol_cfg.get("fetch")) if isinstance(symbol_cfg, dict) else {}
        explicit_host = str(fetch_cfg.get("host") or "").strip().lower()
        explicit_port = _to_int(fetch_cfg.get("port"), 0)
        route_source = str(fetch_cfg.get("source") or quote_port.source_name()).strip() or quote_port.source_name()
        return MarketQuoteRoute(
            provider=quote_port.provider_name,
            source=route_source,
            status="ok",
            route_key=sealed_rk,
            opaque_binding=(
                {"host": explicit_host, "port": explicit_port}
                if explicit_host and explicit_port > 0
                else {}
            ),
        )
    raise PortRouteUnavailableError(
        f"market quote route unavailable for {symbol!r}: "
        f"status={route.status} errors={list(route.errors)}",
        provider=quote_port.provider_name,
    )


def _prefill_spot_observation_cache(
    *,
    symbol_cfgs: list[dict[str, Any]],
    base: Path,
    opend_fetch_cfg: dict[str, Any],
    snapshot_batch_size: int,
    spot_observation_cache: dict[tuple[Any, ...], Any],
    stop_monotonic: float | None = None,
    pooled_opener: Callable[..., Any] | None = None,
    market_data_provider: str = "opend",
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[
    dict[PlanningIdentityKey, RequiredDataPlanningIdentity],
    set[str],
]:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    if deadline is not None:
        stop_monotonic = deadline if stop_monotonic is None else min(deadline, stop_monotonic)
    is_non_opend = str(market_data_provider or "opend").strip().lower() != "opend"
    identities: dict[PlanningIdentityKey, RequiredDataPlanningIdentity] = {}
    routes_by_binding: dict[tuple[str, str, int], MarketQuoteRoute] = {}
    routes_seen_by_symbol: dict[str, set[str]] = {}
    identity_failed_symbols: set[str] = set()

    def _unavailable(
        identity: RequiredDataPlanningIdentity,
        diagnostics: list[dict[str, Any]],
    ) -> Any:
        return unavailable_underlier_observation(
            code=identity.provider_code,
            market=identity.market,
            fetch_diagnostics=diagnostics,
        )

    for merged_cfg in symbol_cfgs:
        source_cfgs = merged_cfg.get("_prefetch_source_symbol_cfgs")
        items = (
            [item for item in source_cfgs if isinstance(item, dict)]
            if isinstance(source_cfgs, list)
            else [merged_cfg]
        )
        for symbol_cfg in items:
            symbol = str(symbol_cfg.get("symbol") or "").strip()
            if not (
                _has_any_market_demand(symbol_cfg)
                or bool(symbol_cfg.get("_close_advice_position_requirements"))
            ):
                continue
            fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
            source, _decision = resolve_symbol_fetch_source(fetch_cfg)
            if not is_non_opend and not is_futu_fetch_source(source):
                continue
            source = market_data_source(market_data_provider, source)
            if is_non_opend:
                raw_host = str(fetch_cfg.get("host") or "").strip()
                raw_port = fetch_cfg.get("port")
                host = raw_host if (raw_host and raw_port not in (None, "")) else ""
                port = _to_int(raw_port, 0) if host else 0
                if not port:
                    host = ""
            else:
                host = str(fetch_cfg.get("host") or "127.0.0.1")
                port = _to_int(fetch_cfg.get("port") or 11111, 11111)
            try:
                route = _resolve_prefetch_quote_route(
                    market_data_provider=market_data_provider,
                    symbol=symbol,
                    symbol_cfg=symbol_cfg,
                    host=host,
                    port=port,
                )
                route_isolation_key = _route_isolation_key_str(route) if is_non_opend else ""
                identity = freeze_required_data_planning_identity(
                    base=base,
                    symbol=symbol,
                    source=source,
                    host=host,
                    port=port,
                    route_isolation_key=route_isolation_key,
                    route=route,
                )
            except Exception:
                identity_failed_symbols.add(symbol.upper())
                continue
            route_token = (
                route.neutral_route_key()
                if is_non_opend
                else f"{identity.source}|{identity.host}|{identity.port}"
            )
            routes_seen_by_symbol.setdefault(identity.symbol, set()).add(route_token)
            identities[identity.planning_key] = identity
            routes_by_binding.setdefault(identity.binding_key, route)

    # Single-artifact-per-symbol prefetch cannot express multiple routes for one symbol.
    # Detect conflicts order-independently BEFORE opening any provider session.
    if is_non_opend:
        conflicted_symbols = {
            sym for sym, rkeys in routes_seen_by_symbol.items() if len(rkeys) > 1
        }
        if conflicted_symbols:
            identity_failed_symbols.update(conflicted_symbols)
    if identity_failed_symbols:
        identities = {
            k: v
            for k, v in identities.items()
            if v.symbol not in identity_failed_symbols
        }

    by_binding: dict[
        tuple[str, str, int],
        list[RequiredDataPlanningIdentity],
    ] = {}
    for identity in identities.values():
        by_binding.setdefault(identity.binding_key, []).append(identity)

    snapshot_cfg = _as_dict(opend_fetch_cfg.get("market_snapshot"))
    snapshot_limit = OpenDEndpointRateLimit(
        window_sec=float(snapshot_cfg.get("window_sec") or 30.0),
        max_calls=int(snapshot_cfg.get("max_calls") or 60),
        max_wait_sec=float(snapshot_cfg.get("max_wait_sec") or 30.0),
    )
    for binding_key, binding_identities in sorted(by_binding.items()):
        _source, host, port = binding_key
        check_fetch_control(deadline, cancelled)
        if stop_monotonic is not None and time.monotonic() >= stop_monotonic:
            break
        started = time.monotonic()
        quote_port = resolve_market_quote_port(provider=market_data_provider)
        route = routes_by_binding[binding_key]
        try:
            if pooled_opener is not None:
                gateway = pooled_opener(host=host, port=port, chain_cache=False, **controls)
            else:
                gateway = quote_port.open_session(
                    route,
                    chain_cache=False,
                    **controls,
                )
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            for identity in binding_identities:
                spot_observation_cache[identity.cache_key] = _unavailable(identity, [{
                    "endpoint": "build_ready_futu_quote_gateway",
                    "error_code": classify_market_error(exc),
                    "error_class": type(exc).__name__,
                    "message": str(exc),
                    "attempts": 1,
                    "elapsed_sec": max(0.0, time.monotonic() - started),
                    "stop_reason": "gateway_error",
                }])
            continue
        try:
            by_market: dict[str, list[RequiredDataPlanningIdentity]] = {}
            for identity in binding_identities:
                by_market.setdefault(identity.market, []).append(identity)
            for market, market_identities in sorted(by_market.items()):
                if (
                    stop_monotonic is not None
                    and time.monotonic() >= stop_monotonic
                ):
                    break
                diagnostics: list[dict[str, Any]] = []
                started = time.monotonic()
                try:
                    observations = quote_port.get_underlier_observations(
                        gateway,
                        [item.provider_code for item in market_identities],
                        market=market,
                        base_dir=base,
                        snapshot_limit=snapshot_limit,
                        snapshot_batch_size=snapshot_batch_size,
                        stop_monotonic=stop_monotonic,
                        diagnostics=diagnostics,
                        **controls,
                    )
                    check_fetch_control(deadline, cancelled)
                    mark_success = getattr(pooled_opener, "mark_success", None)
                    if callable(mark_success):
                        mark_success()
                except Exception as exc:
                    mark_failure = getattr(pooled_opener, "mark_failure", None)
                    if callable(mark_failure):
                        mark_failure(exc)
                    check_fetch_control(deadline, cancelled)
                    diagnostics.append({
                        "endpoint": "get_underlier_observations_opend",
                        "error_code": classify_market_error(exc),
                        "error_class": type(exc).__name__,
                        "message": str(exc),
                        "attempts": 0,
                        "elapsed_sec": max(0.0, time.monotonic() - started),
                        "stop_reason": "observation_error",
                    })
                    observations = {
                        identity.provider_code: _unavailable(identity, diagnostics)
                        for identity in market_identities
                    }
                for identity in market_identities:
                    observation = observations.get(identity.provider_code)
                    if observation is not None:
                        spot_observation_cache[identity.cache_key] = observation
        finally:
            if pooled_opener is None:
                try:
                    gateway.close()
                except Exception:
                    pass
    # Cache skipped demand as unavailable so planning cannot start an unbounded fetch.
    for identity in identities.values():
        if identity.cache_key not in spot_observation_cache:
            stopped = stop_monotonic is not None and time.monotonic() >= stop_monotonic
            spot_observation_cache[identity.cache_key] = _unavailable(identity, [{
                "endpoint": "get_underlier_observations_opend",
                "attempts": 0,
                "elapsed_sec": 0.0,
                "error_code": "TRANSIENT" if stopped else "UNDERLIER_OBSERVATION_MISSING",
                "error_class": "TimeoutError" if stopped else None,
                "message": "underlier observation deadline reached" if stopped else "underlier observation missing",
                "stop_reason": "stop_monotonic" if stopped else "missing_observation",
            }])
    return identities, identity_failed_symbols


def _planning_gateway_opener(resources: ExitStack, market_data_provider: str) -> Callable[..., Any] | None:
    if market_data_provider != "opend":
        return None
    pool = open_quote_session_pool(provider=market_data_provider)
    resources.callback(pool.close_registered)
    return resources.enter_context(pool.bind_expiration_opener())


def _build_prefetch_fetch_plan(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    shared_required: Path,
    opend_fetch_cfg: dict[str, Any],
    expiration_discovery_cache: dict[tuple[Any, ...], Any] | None = None,
    spot_observation_cache: dict[tuple[Any, ...], Any] | None = None,
    planning_identities: (
        dict[PlanningIdentityKey, RequiredDataPlanningIdentity] | None
    ) = None,
    market_data_provider: str = "opend",
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> RequiredDataFetchPlanBundle:
    source_cfgs = symbol_cfg.get("_prefetch_source_symbol_cfgs")
    if isinstance(source_cfgs, list) and len(source_cfgs) > 1:
        bundles = [
            _build_single_prefetch_fetch_plan(
                item,
                market_data_provider=market_data_provider,
                base=base,
                shared_required=shared_required,
                opend_fetch_cfg=opend_fetch_cfg,
                expiration_discovery_cache=expiration_discovery_cache,
                spot_observation_cache=spot_observation_cache,
                deadline=deadline,
                cancelled=cancelled,
                planning_identity=_planning_identity_for_symbol_cfg(
                    item,
                    market_data_provider=market_data_provider,
                    base=base,
                    identities=planning_identities or {},
                ),
            )
            for item in source_cfgs
            if isinstance(item, dict)
        ]
        if bundles:
            if any(
                not isinstance(
                    bundle.require_realized_volatility,
                    bool,
                )
                for bundle in bundles
            ):
                raise RuntimeError(
                    "required-data source plan RV authority is invalid"
                )
            trading_dates = {
                raw_trading_date
                for bundle in bundles
                if (
                    raw_trading_date := _required_data_plan_trading_date(
                        bundle
                    )
                )
                is not None
            }
            if len(trading_dates) != 1 or len(trading_dates) != len(
                {
                    _required_data_plan_trading_date(bundle)
                    for bundle in bundles
                }
            ):
                raise RuntimeError(
                    "required-data source plans have inconsistent trading dates"
                )
            trading_date = next(iter(trading_dates))
            require_realized_volatility = any(
                bundle.require_realized_volatility for bundle in bundles
            )
            spot_reference = next(
                (bundle.spot_reference for bundle in bundles if bundle.spot_reference is not None),
                None,
            )
            underlier_observations = [
                bundle.underlier_observation
                for bundle in bundles
                if bundle.underlier_observation is not None
            ]
            if underlier_observations and any(
                item != underlier_observations[0]
                for item in underlier_observations[1:]
            ):
                raise RuntimeError(
                    "required-data source plans have inconsistent underlier observations"
                )
            underlier_observation = (
                underlier_observations[0]
                if underlier_observations
                else None
            )
            merged_side_plans = _merge_required_data_side_plans([
                side_plan
                for bundle in bundles
                for side_plan in bundle.side_plans
            ])
            fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
            expiration_discovery = bundles[0].expiration_discovery
            projected_expirations = sorted(
                {
                    str(expiration)
                    for bundle in bundles
                    for expiration in (
                        [
                            expiration
                            for side_plan in bundle.side_plans
                            for expiration in side_plan.explicit_expirations
                        ]
                        if bundle.side_plans
                        else bundle.projected_expirations
                    )
                    if str(expiration).strip()
                }
            )
            discovery_outcome = str(
                getattr(expiration_discovery, "outcome", "") or ""
            )
            source_projection_outcomes = {
                str(bundle.projection_outcome or "").strip()
                for bundle in bundles
            }
            failed_scopes = [scope for bundle in bundles for scope in bundle.failed_planning_scopes]
            if failed_scopes and merged_side_plans and all(
                plan.source_fields == ["close_advice.position_requirements"] for plan in merged_side_plans
            ):
                projection_outcome = "success_rows"
            elif "provider_error" in source_projection_outcomes:
                projection_outcome = "provider_error"
            elif "parse_error" in source_projection_outcomes:
                projection_outcome = "parse_error"
            elif discovery_outcome == "success_empty":
                projection_outcome = "success_empty"
            elif discovery_outcome in {"provider_error", "parse_error"}:
                projection_outcome = discovery_outcome
            elif source_projection_outcomes == {"success_empty"}:
                projection_outcome = "success_empty"
            elif merged_side_plans and not projected_expirations:
                projection_outcome = "projection_empty"
            else:
                projection_outcome = "success_rows"
            if str(market_data_provider or "opend").strip().lower() != "opend":
                bundle_route_keys = {bundle.route_key for bundle in bundles}
                if len(bundle_route_keys) != 1 or None in bundle_route_keys:
                    raise RuntimeError(
                        "required_data_route_conflict: inconsistent routes in merged symbol plan"
                    )
            merged_host, merged_port, merged_route_key = _plan_binding_fields(
                symbol_cfg,
                bundles[0],
                market_data_provider,
            )
            return RequiredDataFetchPlanBundle(
                symbol=str(symbol_cfg.get("symbol") or bundles[0].symbol),
                spot_reference=spot_reference,
                side_plans=merged_side_plans,
                merged_specs=_merge_required_data_fetch_specs(
                    symbol=str(symbol_cfg.get("symbol") or bundles[0].symbol),
                    limit_expirations=0,
                    host=(merged_host or ""),
                    port=(merged_port or 0),
                    side_plans=(
                        merged_side_plans
                        if projection_outcome == "success_rows"
                        else []
                    ),
                    trading_date=trading_date,
                    include_realized_volatility=(
                        require_realized_volatility
                    ),
                    route_key=merged_route_key,
                ),
                underlier_observation=underlier_observation,
                expiration_discovery_complete=all(
                    bundle.expiration_discovery_complete for bundle in bundles
                ),
                expiration_discovery_error="; ".join(dict.fromkeys(
                    str(bundle.expiration_discovery_error)
                    for bundle in bundles
                    if bundle.expiration_discovery_error
                ))
                or None,
                expiration_discovery=expiration_discovery,
                failed_planning_scopes=failed_scopes,
                projection_outcome=projection_outcome,
                projected_expirations=projected_expirations,
                require_realized_volatility=(
                    require_realized_volatility
                ),
                spot_observation_complete=all(
                    bundle.spot_observation_complete for bundle in bundles
                ),
                spot_observation_error="; ".join(
                    str(bundle.spot_observation_error)
                    for bundle in bundles
                    if bundle.spot_observation_error
                )
                or None,
                route_key=merged_route_key,
                route=bundles[0].route,
            )
    return _build_single_prefetch_fetch_plan(
        symbol_cfg,
        market_data_provider=market_data_provider,
        base=base,
        shared_required=shared_required,
        opend_fetch_cfg=opend_fetch_cfg,
        expiration_discovery_cache=expiration_discovery_cache,
        spot_observation_cache=spot_observation_cache,
        deadline=deadline,
        cancelled=cancelled,
        planning_identity=_planning_identity_for_symbol_cfg(
            symbol_cfg,
            market_data_provider=market_data_provider,
            base=base,
            identities=planning_identities or {},
        ),
    )


def _build_single_prefetch_fetch_plan(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    shared_required: Path,
    opend_fetch_cfg: dict[str, Any],
    expiration_discovery_cache: dict[tuple[Any, ...], Any] | None = None,
    spot_observation_cache: dict[tuple[Any, ...], Any] | None = None,
    planning_identity: RequiredDataPlanningIdentity | None = None,
    market_data_provider: str = "opend",
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> RequiredDataFetchPlanBundle:
    symbol = str(symbol_cfg.get("symbol") or "").strip()
    fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
    # Strategy required-data planning is bounded by resolved DTE/expiry
    # requirements, not by a per-symbol "first N expirations" cap.
    limit_exp = 0
    sell_put_cfg = _as_dict(symbol_cfg.get("sell_put"))
    sell_call_cfg = _as_dict(symbol_cfg.get("sell_call"))
    wheel_call_cfg = _as_dict(symbol_cfg.get("_wheel_call"))
    wheel_put_cfg = _as_dict(symbol_cfg.get("_wheel_put"))
    want_put = bool(sell_put_cfg.get("enabled", False))
    want_call = bool(sell_call_cfg.get("enabled", False))
    position_requirements = [
        dict(item)
        for item in list(
            symbol_cfg.get("_close_advice_position_requirements") or []
        )
        if isinstance(item, dict)
    ]
    snapshot_cfg = _as_dict(opend_fetch_cfg.get("market_snapshot"))
    expiration_cfg = _as_dict(opend_fetch_cfg.get("option_expiration"))
    is_non_opend = str(market_data_provider or "opend").strip().lower() != "opend"
    if is_non_opend:
        raw_host = str(fetch_cfg.get("host") or "").strip()
        raw_port = fetch_cfg.get("port")
        plan_fetch_host = raw_host if (raw_host and raw_port not in (None, "")) else ""
        plan_fetch_port = _to_int(raw_port, 0) if plan_fetch_host else 0
        if not plan_fetch_port:
            plan_fetch_host = ""
    else:
        plan_fetch_host = str(fetch_cfg.get("host") or "127.0.0.1")
        plan_fetch_port = _to_int(fetch_cfg.get("port") or 11111, 11111)
    return build_required_data_fetch_plan(
        market_data_provider=market_data_provider,
        base=base,
        required_data_dir=shared_required,
        symbol=symbol,
        limit_expirations=limit_exp,
        want_put=want_put,
        want_call=want_call,
        sell_put_cfg=sell_put_cfg,
        sell_call_cfg=sell_call_cfg,
        wheel_call_cfg=wheel_call_cfg,
        wheel_put_cfg=wheel_put_cfg,
        position_requirements=position_requirements,
        symbol_cfg=symbol_cfg,
        fetch_host=plan_fetch_host,
        fetch_port=plan_fetch_port,
        fetch_source=resolve_symbol_fetch_source(fetch_cfg)[0],
        expiration_discovery_cache=expiration_discovery_cache,
        spot_observation_cache=spot_observation_cache,
        snapshot_max_wait_sec=float(snapshot_cfg.get("max_wait_sec") or 30.0),
        snapshot_window_sec=float(snapshot_cfg.get("window_sec") or 30.0),
        snapshot_max_calls=int(snapshot_cfg.get("max_calls") or 60),
        expiration_max_wait_sec=float(expiration_cfg.get("max_wait_sec") or 30.0),
        expiration_window_sec=float(expiration_cfg.get("window_sec") or 30.0),
        expiration_max_calls=int(expiration_cfg.get("max_calls") or 60),
        planning_identity=planning_identity,
        deadline=deadline,
        cancelled=cancelled,
    )


def _prefetch_fetch_kwargs_from_plan(fetch_plan: RequiredDataFetchPlanBundle | None) -> dict[str, Any]:
    if fetch_plan is None:
        return {
            "option_types": "put,call",
            "min_dte": None,
            "max_dte": None,
            "side_strike_windows": None,
            "explicit_expirations": None,
            "spot_override": None,
            "underlier_observation": None,
            "include_realized_volatility": False,
            "trading_date": None,
        }
    if not isinstance(fetch_plan.require_realized_volatility, bool):
        raise RuntimeError("required-data plan RV authority is invalid")

    option_types: list[str] = []
    min_dtes: list[int] = []
    max_dtes: list[int] = []
    expirations: list[str] = []
    side_strike_windows: dict[str, dict[str, float | None]] = {}
    executable_side_plans = [
        side_plan
        for spec in fetch_plan.merged_specs
        for side_plan in spec.side_plans
    ]
    for side_plan in executable_side_plans:
        option_type = str(side_plan.option_type)
        if option_type not in option_types:
            option_types.append(option_type)
        if side_plan.min_dte is not None:
            min_dtes.append(int(side_plan.min_dte))
        if side_plan.max_dte is not None:
            max_dtes.append(int(side_plan.max_dte))
        for expiration in side_plan.explicit_expirations:
            exp = str(expiration)
            if exp and exp not in expirations:
                expirations.append(exp)
        side_strike_windows[option_type] = {
            "min_strike": side_plan.strike_window.min_strike,
            "max_strike": side_plan.strike_window.max_strike,
        }
    if not executable_side_plans:
        expirations = list(fetch_plan.projected_expirations)

    projection_outcome = str(
        fetch_plan.projection_outcome or ""
    ).strip()
    if projection_outcome == "success_rows" and not expirations:
        raise RuntimeError(
            "success-rows scheduled plan lacks exact expiration targets"
        )
    if projection_outcome not in {
        "success_rows",
        "success_empty",
        "projection_empty",
        "provider_error",
        "parse_error",
    }:
        raise RuntimeError(
            "scheduled plan lacks typed discovery evidence"
        )

    return {
        "option_types": ",".join([side for side in ("put", "call") if side in set(option_types)]) or "put,call",
        "min_dte": min(min_dtes) if min_dtes else None,
        "max_dte": max(max_dtes) if max_dtes else None,
        "side_strike_windows": side_strike_windows or None,
        "explicit_expirations": (
            expirations if projection_outcome == "success_rows" else []
        ),
        "scheduled_outcome": projection_outcome,
        "spot_override": fetch_plan.spot_reference,
        "underlier_observation": (
            fetch_plan.underlier_observation.to_dict()
            if fetch_plan.underlier_observation is not None
            else None
        ),
        "include_realized_volatility": (
            fetch_plan.require_realized_volatility
        ),
        "trading_date": (
            trading_date.isoformat()
            if (
                trading_date := _required_data_plan_trading_date(fetch_plan)
            )
            is not None
            else None
        ),
    }


def _required_data_plan_trading_date(
    fetch_plan: RequiredDataFetchPlanBundle,
) -> date | None:
    discovery = fetch_plan.expiration_discovery
    identity = (
        discovery.request_identity
        if discovery is not None
        else None
    )
    raw_value = (
        identity.get("trading_date")
        if isinstance(identity, dict)
        else None
    )
    if not isinstance(raw_value, str) or raw_value != raw_value.strip():
        return None
    try:
        parsed = date.fromisoformat(raw_value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == raw_value else None


def _earnings_calendar_market_requests(
    *,
    symbol_cfgs: list[dict[str, Any]],
    fetch_plans_by_config_id: dict[int, RequiredDataFetchPlanBundle],
    scan_at_utc: datetime,
) -> dict[str, dict[str, Any]]:
    """Build the run-shared market requests from the frozen fetch plans."""

    requests: dict[str, dict[str, Any]] = {}
    for symbol_cfg in symbol_cfgs:
        fetch_plan = fetch_plans_by_config_id[id(symbol_cfg)]
        expirations = sorted(
            {
                str(value).strip()
                for value in fetch_plan.projected_expirations
                if str(value).strip()
            }
        )
        if not expirations:
            continue
        identity = resolve_symbol_identity(symbol_cfg.get("symbol"))
        if identity is None or identity.market not in {"US", "HK"}:
            raise RuntimeError(
                "earnings calendar underlier identity is unavailable for "
                f"{symbol_cfg.get('symbol')}"
            )
        scan_date = _lazy("earnings_calendar_scan_date")(identity.market, scan_at_utc)
        fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
        endpoint = (
            str(fetch_cfg.get("host") or "127.0.0.1"),
            _to_int(fetch_cfg.get("port") or 11111, 11111),
        )
        request = requests.setdefault(
            identity.market,
            {
                "host": endpoint[0],
                "port": endpoint[1],
                "scan_date": scan_date.isoformat(),
                "expirations_by_underlier": {},
            },
        )
        if request["scan_date"] != scan_date.isoformat():
            raise RuntimeError(
                f"earnings calendar {identity.market} trading date is inconsistent"
            )
        expirations_by_underlier = request["expirations_by_underlier"]
        if not isinstance(expirations_by_underlier, dict):
            raise RuntimeError("earnings calendar request is invalid")
        current = expirations_by_underlier.setdefault(identity.futu_code, [])
        current.extend(expirations)
        expirations_by_underlier[identity.futu_code] = sorted(set(current))
    return requests


def _flat_opend_fetch_config(
    opend_fetch_cfg: dict[str, Any],
) -> dict[str, float | int]:
    option_chain = _as_dict(opend_fetch_cfg.get("option_chain"))
    snapshot = _as_dict(opend_fetch_cfg.get("market_snapshot"))
    expiration = _as_dict(opend_fetch_cfg.get("option_expiration"))
    return {
        "max_wait_sec": float(option_chain["max_wait_sec"]),
        "option_chain_window_sec": float(option_chain["window_sec"]),
        "option_chain_max_calls": int(option_chain["max_calls"]),
        "snapshot_max_wait_sec": float(snapshot["max_wait_sec"]),
        "snapshot_window_sec": float(snapshot["window_sec"]),
        "snapshot_max_calls": int(snapshot["max_calls"]),
        "expiration_max_wait_sec": float(expiration["max_wait_sec"]),
        "expiration_window_sec": float(expiration["window_sec"]),
        "expiration_max_calls": int(expiration["max_calls"]),
    }


def _fetch_symbol_for_required_data_request(
    *,
    request: RequiredDataFetchRequest,
    base: Path,
    gateway: Any,
    batch_cfg: Any,
    market_data_provider: str = "opend",
    route: MarketQuoteRoute | None = None,
) -> dict[str, Any]:
    effective_gateway = (
        getattr(gateway, "raw_session", gateway)
        if str(market_data_provider or "opend").strip().lower() == "opend"
        else gateway
    )
    return fetch_symbol(
        request.symbol,
        market_data_provider=market_data_provider,
        limit_expirations=request.limit_expirations,
        host=request.host,
        port=request.port,
        spot_override=request.spot_override,
        underlier_observation=(
            dict(request.underlier_observation)
            if request.underlier_observation is not None
            else None
        ),
        fetch_spot_if_missing=request.fetch_spot_if_missing,
        base_dir=base,
        option_types=request.option_types,
        min_strike=request.min_strike,
        max_strike=request.max_strike,
        side_strike_windows=request.side_strike_windows,
        min_dte=request.min_dte,
        max_dte=request.max_dte,
        explicit_expirations=request.explicit_expirations,
        trading_date=request.trading_date,
        no_retry=request.no_retry,
        chain_cache=request.chain_cache,
        chain_cache_force_refresh=request.chain_cache_force_refresh,
        freshness_policy=request.freshness_policy,
        gateway=effective_gateway,
        route=route,
        snapshot_batch_size=int(getattr(batch_cfg, "market_snapshot", 0) or 0),
        snapshot_fallback_max_codes=int(
            getattr(batch_cfg, "market_snapshot_fallback_max_codes", 100)
            or 0
        ),
        snapshot_fallback_batch_size=int(
            getattr(batch_cfg, "market_snapshot_fallback_batch_size", 20)
            or 20
        ),
        max_wait_sec=request.max_wait_sec,
        option_chain_window_sec=request.option_chain_window_sec,
        option_chain_max_calls=request.option_chain_max_calls,
        snapshot_max_wait_sec=request.snapshot_max_wait_sec,
        snapshot_window_sec=request.snapshot_window_sec,
        snapshot_max_calls=request.snapshot_max_calls,
        expiration_max_wait_sec=request.expiration_max_wait_sec,
        expiration_window_sec=request.expiration_window_sec,
        expiration_max_calls=request.expiration_max_calls,
        history_kline_max_wait_sec=request.history_kline_max_wait_sec,
        history_kline_window_sec=request.history_kline_window_sec,
        history_kline_max_calls=request.history_kline_max_calls,
        include_realized_volatility=request.include_realized_volatility,
        **({"deadline": request.deadline, "cancelled": request.cancelled}
           if request.deadline is not None or request.cancelled is not None else {}),
    )


def _prefetch_limit_expirations(
    symbol_cfg: dict[str, Any],
    fetch_plan: RequiredDataFetchPlanBundle | None,
) -> int:
    if fetch_plan is not None:
        return 0
    source_cfgs = symbol_cfg.get("_prefetch_source_symbol_cfgs")
    if isinstance(source_cfgs, list):
        configured = [
            _to_int(_as_dict(item.get("fetch")).get("limit_expirations"), 0)
            for item in source_cfgs
            if isinstance(item, dict)
        ]
        positive = [value for value in configured if value > 0]
        if positive:
            return max(positive)
    fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
    return max(1, _to_int(fetch_cfg.get("limit_expirations") or 8, 8))


def _plan_binding_fields(
    symbol_cfg: dict[str, Any],
    fetch_plan: RequiredDataFetchPlanBundle | None,
    market_data_provider: str = "opend",
) -> tuple[str | None, int | None, str | None]:
    fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
    if str(market_data_provider or "opend").strip().lower() == "opend":
        host = str(fetch_cfg.get("host") or "127.0.0.1")
        port = _to_int(fetch_cfg.get("port") or 11111, 11111)
        if fetch_plan is not None:
            if fetch_plan.merged_specs:
                spec_host = str(getattr(fetch_plan.merged_specs[0], "host", "") or "").strip()
                spec_port = getattr(fetch_plan.merged_specs[0], "port", None)
                if spec_host:
                    host = spec_host
                if spec_port is not None:
                    port = _to_int(spec_port, port)
            elif fetch_plan.expiration_discovery is not None:
                req_id = getattr(fetch_plan.expiration_discovery, "request_identity", None)
                if isinstance(req_id, dict):
                    id_host = str(req_id.get("host") or "").strip()
                    id_port = req_id.get("port")
                    if id_host:
                        host = id_host
                    if id_port is not None:
                        port = _to_int(id_port, port)
        return host, port, None

    route_key: str | None = None
    if fetch_plan is not None:
        plan_rk = getattr(fetch_plan, "route_key", None)
        plan_route = getattr(fetch_plan, "route", None)
        plan_specs = getattr(fetch_plan, "merged_specs", None) or []
        plan_disc = getattr(fetch_plan, "expiration_discovery", None)
        if plan_rk:
            route_key = str(plan_rk).strip() or None
        elif isinstance(plan_route, MarketQuoteRoute):
            route_key = plan_route.neutral_route_key()
        elif plan_specs and getattr(plan_specs[0], "route_key", None):
            route_key = str(plan_specs[0].route_key).strip() or None
        elif plan_disc is not None:
            req_id = getattr(plan_disc, "request_identity", None)
            if isinstance(req_id, dict) and req_id.get("route_key"):
                route_key = str(req_id.get("route_key")).strip() or None
    if not route_key:
        raw_rk = str(
            symbol_cfg.get("_sealed_fetch_binding_route_key")
            or symbol_cfg.get("_prefetch_route_key")
            or fetch_cfg.get("route_key")
            or ""
        ).strip()
        route_key = raw_rk or None
    return None, None, route_key


def _global_required_data_plan_summary(
    *,
    symbol_cfgs: list[dict[str, Any]],
    fetch_plans_by_config_id: dict[int, RequiredDataFetchPlanBundle],
    expected_contracts_by_config_id: dict[int, dict[str, Any]] | None = None,
    market_data_provider: str = "opend",
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for symbol_cfg in symbol_cfgs:
        fetch_plan = fetch_plans_by_config_id[id(symbol_cfg)]
        fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
        executable = fetch_plan.projection_outcome in {"success_rows", "success_empty"}
        expected_fetch_contract = (
            (expected_contracts_by_config_id or {}).get(id(symbol_cfg))
            or _expected_fetch_contract(symbol_cfg, fetch_plan, market_data_provider)
        ) if executable else None
        source, _decision = resolve_symbol_fetch_source(fetch_cfg)
        plan_host, plan_port, plan_route_key = _plan_binding_fields(
            symbol_cfg, fetch_plan, market_data_provider
        )
        binding_payload = build_required_data_fetch_binding(
            source=market_data_source(market_data_provider, source),
            host=plan_host,
            port=plan_port,
            route_key=plan_route_key,
        )
        binding_source = binding_payload["source"]
        if not executable:
            validate_required_data_failed_planning_scopes(
                fetch_plan.to_debug_dict(), symbol=fetch_plan.symbol.upper(), binding=binding_payload,
            )
        expirations = sorted({
            str(expiration)
            for side_plan in fetch_plan.side_plans
            for expiration in side_plan.explicit_expirations
            if str(expiration).strip()
        })
        has_strategy_requirements = bool(fetch_plan.side_plans)
        option_chain_calls = estimate_prefetch_option_chain_calls(
            symbol_cfg,
            fetch_plan=fetch_plan,
        )
        projection_outcome = str(
            fetch_plan.projection_outcome or ""
        ).strip()
        items.append(
            {
                "symbol": str(symbol_cfg.get("symbol") or "").strip(),
                "source": binding_source,
                "fetch_binding": {
                    **binding_payload,
                },
                "close_advice_requirement_plan_hash": (
                    str(
                        symbol_cfg.get(
                            "_close_advice_requirement_plan_hash"
                        )
                        or ""
                    ).strip()
                    or None
                ),
                "planning_mode": (
                    "strategy_exact_expirations"
                    if has_strategy_requirements
                    else "generic_compatibility_window"
                ),
                "option_chain_calls": option_chain_calls,
                "expiration_count": len(expirations),
                "discovery_status": (
                    "complete"
                    if fetch_plan.expiration_discovery_complete
                    else "incomplete"
                ),
                "discovery_outcome": str(
                    getattr(
                        fetch_plan.expiration_discovery,
                        "outcome",
                        "",
                    )
                    or "missing"
                ),
                "discovery_error": fetch_plan.expiration_discovery_error,
                "projection_outcome": projection_outcome or "missing",
                "fetch_plan": fetch_plan.to_debug_dict(),
                "expected_fetch_contract": expected_fetch_contract,
            }
        )
    return {
        "plan_id": required_data_plan_id(items),
        "planning_scope": "run",
        "strategy_expiration_limit": None,
        "symbols": items,
        "symbols_count": len(items),
        "estimated_option_chain_calls": sum(
            int(item["option_chain_calls"])
            for item in items
        ),
        "discovery_complete": all(
            item["discovery_status"] == "complete"
            for item in items
        ),
        "planning_complete": all(
            item["projection_outcome"]
            in {"success_rows", "success_empty"}
            and not item["fetch_plan"].get("failed_planning_scopes")
            for item in items
        ),
    }


def _expected_fetch_contract(
    symbol_cfg: dict[str, Any],
    fetch_plan: RequiredDataFetchPlanBundle,
    market_data_provider: str = "opend",
) -> dict[str, Any]:
    fetch_cfg = _as_dict(symbol_cfg.get("fetch"))
    source, _decision = resolve_symbol_fetch_source(fetch_cfg)
    source = market_data_source(market_data_provider, source)
    plan_host, plan_port, plan_route_key = _plan_binding_fields(
        symbol_cfg, fetch_plan, market_data_provider
    )
    return build_required_data_expected_fetch_contract(
        symbol=str(symbol_cfg.get("symbol") or fetch_plan.symbol),
        fetch_plan=fetch_plan.to_debug_dict(),
        source=source,
        host=plan_host,
        port=plan_port,
        route_key=plan_route_key,
    )


def _publish_planned_success_empty(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    shared_required: Path,
    opend_fetch_cfg: dict[str, Any],
    fetch_plan: RequiredDataFetchPlanBundle,
    expected_fetch_contract: dict[str, Any],
    producer_run_id: str | None,
    execution_mode: str,
) -> dict[str, Any]:
    symbol = str(symbol_cfg.get("symbol") or "").strip()
    contract_binding = dict(expected_fetch_contract.get("fetch_binding") or {})
    source = str(contract_binding["source"])
    discovery = fetch_plan.expiration_discovery
    empty_reason = required_data_planned_empty_reason(fetch_plan.to_debug_dict())
    if (
        empty_reason not in {"no_expirations", "no_feasible_strikes"}
        or discovery is None
        or not str(discovery.observed_at_utc or "").strip()
    ):
        raise RuntimeError(
            "success-empty scheduled plan lacks valid discovery evidence"
        )
    binding_meta: dict[str, Any] = {"source": source}
    if "host" in contract_binding:
        binding_meta["host"] = contract_binding["host"]
    if "port" in contract_binding:
        binding_meta["port"] = contract_binding["port"]
    if "route_key" in contract_binding:
        binding_meta["route_key"] = contract_binding["route_key"]
    payload0 = {
        "symbol": symbol,
        "underlier_code": discovery.request_identity.get("underlier"),
        "spot": fetch_plan.spot_reference,
        "expiration_count": 0,
        "expirations": [],
        "rows": [],
        "meta": {
            **binding_meta,
            "status": "ok",
            "source_outcome": "success_empty",
            "reason_code": empty_reason,
            "error_code": None,
            "error": None,
            "expiration_statuses": {},
            "errors": [],
            "diagnostics": [
                {
                    "diagnostic_code": empty_reason.upper(),
                    "message": empty_reason,
                }
            ],
            "expiration_opend_calls": 0,
            "expiration_cache_hits": 0,
            "opend_call_count": 0,
            "snapshot_requested_codes": 0,
            "snapshot_returned_codes": 0,
            "snapshot_missing_codes": 0,
            "snapshot_unexpected_codes": 0,
            "snapshot_requested_code_set": [],
            "snapshot_returned_code_set": [],
            "snapshot_missing_code_set": [],
            "snapshot_unexpected_code_set": [],
            "snapshot_complete": True,
            "underlier_observation": (
                fetch_plan.underlier_observation.to_dict()
                if fetch_plan.underlier_observation is not None
                else None
            ),
            "realized_volatility": {
                "status": "not_applicable_no_contracts",
                "reason": "not_applicable_no_contracts",
                "sample_count": 0,
                "realized_volatility_20": None,
                "realized_volatility_60": None,
                "realized_volatility_120": None,
                "realized_volatility_estimate": None,
            },
            "source_observed_at": discovery.observed_at_utc,
            "completed_at_utc": discovery.completed_at_utc,
            "trading_date": discovery.request_identity.get("trading_date"),
        },
    }
    finalized = _lazy("finalize_required_data_quote_candidate")(
        base=base,
        producer_root=shared_required,
        producer_run_id=producer_run_id,
        symbol=symbol,
        expected_fetch_contract=expected_fetch_contract,
        fetch_policy={
            **binding_meta,
            "limit_expirations": 0,
            "fetch_kwargs": _prefetch_fetch_kwargs_from_plan(fetch_plan),
            "opend_fetch": opend_fetch_cfg,
            "execution_mode": execution_mode,
        },
        mode="success_empty",
        payload=payload0,
    )
    quote_receipt_path = finalized.get("quote_receipt_path")
    quote_receipt_relpath = (
        Path(quote_receipt_path).resolve()
        .relative_to(shared_required.resolve())
        .as_posix()
        if quote_receipt_path is not None
        else None
    )
    payload = normalize_tool_execution_payload(
        tool_name="required_data_prefetch",
        symbol=symbol,
        source=source,
        limit_exp=0,
        status="fetched",
        ok=True,
        message=f"success_empty:{empty_reason}",
        returncode=0,
    )
    payload["payload"] = payload0
    if quote_receipt_relpath is not None:
        payload["quote_source_receipt"] = quote_receipt_relpath
    source_snapshot = _lazy("adapt_opend_tool_payload")(payload, **(
        {"market_data_provider": source} if source != "opend" else {}))
    payload["source_snapshot"] = source_snapshot
    try:
        state_repo.append_source_snapshot_event(base, source_snapshot)
    except Exception as exc:
        try:
            _logger.warning(
                "source_snapshot_event_append_failed symbol=%r error_type=%s",
                symbol,
                type(exc).__name__,
            )
        except Exception:
            pass
    return payload


def _fetch_one_inprocess(
    symbol_cfg: dict[str, Any],
    *,
    base: Path,
    shared_required: Path,
    opend_fetch_cfg: dict[str, Any],
    batch_cfg: Any,
    fetch_plan: RequiredDataFetchPlanBundle | None = None,
    expected_fetch_contract: dict[str, Any] | None = None,
    producer_run_id: str | None = None,
    market_data_provider: str = "opend",
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    allow_atm_iv_history_write: bool = True,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}

    symbol = str(symbol_cfg.get('symbol')).strip()
    if not symbol:
        payload = normalize_tool_execution_payload(
            tool_name='required_data_prefetch',
            symbol='',
            source=market_data_provider,
            limit_exp=0,
            status='error',
            ok=False,
            message='empty_symbol',
            returncode=None,
        )
        source_snapshot = _lazy("adapt_opend_tool_payload")(payload, **(
            {"market_data_provider": market_data_provider} if market_data_provider != "opend" else {}))
        payload["source_snapshot"] = source_snapshot
        try:
            state_repo.append_source_snapshot_event(base, source_snapshot)
        except Exception as exc:
            try:
                _logger.warning(
                    "source_snapshot_event_append_failed symbol=%r error_type=%s",
                    symbol,
                    type(exc).__name__,
                )
            except Exception:
                pass
        return payload

    fetch_cfg = (symbol_cfg.get('fetch') or {}) if isinstance(symbol_cfg, dict) else {}
    src, _decision = resolve_symbol_fetch_source(fetch_cfg)
    src = market_data_source(market_data_provider, src)
    limit_exp = _prefetch_limit_expirations(symbol_cfg, fetch_plan)
    host = str(fetch_cfg.get('host') or '127.0.0.1')
    port = _to_int(fetch_cfg.get('port') or 11111, 11111)
    fetch_kwargs = _prefetch_fetch_kwargs_from_plan(fetch_plan)
    provider_succeeded = False
    provider_payload: dict[str, Any] | None = None
    owned_standalone_session: Any | None = None
    try:
        if (
            fetch_plan is not None
            and fetch_plan.projection_outcome == "success_empty"
        ):
            return _publish_planned_success_empty(
                symbol_cfg,
                base=base,
                shared_required=shared_required,
                opend_fetch_cfg=opend_fetch_cfg,
                fetch_plan=fetch_plan,
                expected_fetch_contract=(
                    expected_fetch_contract
                    or _expected_fetch_contract(symbol_cfg, fetch_plan, market_data_provider)
                ),
                producer_run_id=producer_run_id,
                execution_mode="inprocess_short_circuit",
            )
        if fetch_plan is not None and fetch_plan.projection_outcome != "success_rows":
            raise RuntimeError(
                "scheduled fetch plan is not executable"
            )
        quote_port = resolve_market_quote_port(provider=market_data_provider)
        plan_route = getattr(fetch_plan, "route", None) if fetch_plan is not None else None
        if isinstance(plan_route, MarketQuoteRoute) and plan_route.ok:
            route = plan_route
        else:
            route = _resolve_prefetch_quote_route(
                market_data_provider=market_data_provider,
                symbol=symbol,
                symbol_cfg=symbol_cfg,
                host=host,
                port=port,
            )
        if (
            not isinstance(_gateway_pool, _PrefetchGatewayPool)
            or str(market_data_provider or "opend").strip().lower() == "opend"
        ):
            gateway = quote_port.open_session(
                route, pool=_gateway_pool, chain_cache=True, **controls,
            )
        else:
            active_pool = _PREFETCH_GATEWAYS.get()
            if active_pool is not None:
                gateway = active_pool.open_session(
                    quote_port, route, chain_cache=True, **controls,
                )
            else:
                gateway = quote_port.open_session(
                    route, chain_cache=True, **controls,
                )
                owned_standalone_session = gateway
        effective_gateway = (
            getattr(gateway, "raw_session", gateway)
            if str(market_data_provider or "opend").strip().lower() == "opend"
            else gateway
        )
        if fetch_plan is None:
            rv_fetch_kwargs = (
                {
                    "history_kline_max_wait_sec": float(
                        opend_fetch_cfg["history_kline"]["max_wait_sec"]
                    ),
                    "history_kline_window_sec": float(
                        opend_fetch_cfg["history_kline"]["window_sec"]
                    ),
                    "history_kline_max_calls": int(
                        opend_fetch_cfg["history_kline"]["max_calls"]
                    ),
                }
                if fetch_kwargs.get("include_realized_volatility")
                else {}
            )
            payload0 = fetch_symbol(
                symbol,
                market_data_provider=market_data_provider,
                limit_expirations=limit_exp,
                host=host,
                port=port,
                spot_override=fetch_kwargs.get("spot_override"),
                underlier_observation=fetch_kwargs.get("underlier_observation"),
                base_dir=base,
                option_types=str(fetch_kwargs["option_types"]),
                side_strike_windows=fetch_kwargs.get("side_strike_windows"),
                min_dte=fetch_kwargs.get("min_dte"),
                max_dte=fetch_kwargs.get("max_dte"),
                explicit_expirations=fetch_kwargs.get("explicit_expirations"),
                chain_cache=True,
                chain_cache_force_refresh=False,
                freshness_policy='cache_first',
                gateway=effective_gateway,
                route=route,
                snapshot_batch_size=int(getattr(batch_cfg, 'market_snapshot', 0) or 0),
                snapshot_fallback_max_codes=int(getattr(batch_cfg, 'market_snapshot_fallback_max_codes', 100) or 0),
                snapshot_fallback_batch_size=int(getattr(batch_cfg, 'market_snapshot_fallback_batch_size', 20) or 20),
                max_wait_sec=float(opend_fetch_cfg['option_chain']['max_wait_sec']),
                option_chain_window_sec=float(opend_fetch_cfg['option_chain']['window_sec']),
                option_chain_max_calls=int(opend_fetch_cfg['option_chain']['max_calls']),
                snapshot_max_wait_sec=float(opend_fetch_cfg['market_snapshot']['max_wait_sec']),
                snapshot_window_sec=float(opend_fetch_cfg['market_snapshot']['window_sec']),
                snapshot_max_calls=int(opend_fetch_cfg['market_snapshot']['max_calls']),
                expiration_max_wait_sec=float(opend_fetch_cfg['option_expiration']['max_wait_sec']),
                expiration_window_sec=float(opend_fetch_cfg['option_expiration']['window_sec']),
                expiration_max_calls=int(opend_fetch_cfg['option_expiration']['max_calls']),
                include_realized_volatility=bool(fetch_kwargs.get("include_realized_volatility")),
                **rv_fetch_kwargs,
                **controls,
            )
        else:
            specs = list(fetch_plan.merged_specs)
            if not specs:
                raise RuntimeError("success-rows scheduled plan has no fetch specs")
            child_payloads: list[dict[str, object]] = []
            for request_index, spec in enumerate(specs):
                request = build_fetch_request_from_spec(
                    spec=spec,
                    output_root=shared_required,
                    chain_cache=True,
                    chain_cache_force_refresh=False,
                    opend_fetch_config=_flat_opend_fetch_config(
                        opend_fetch_cfg
                    ),
                    spot_override=fetch_plan.spot_reference,
                    underlier_observation=(
                        fetch_plan.underlier_observation.to_dict()
                        if fetch_plan.underlier_observation is not None
                        else None
                    ),
                    fetch_spot_if_missing=(
                        not fetch_plan.spot_observation_complete
                    ),
                )
                request = replace(request, deadline=deadline, cancelled=cancelled)
                check_fetch_control(deadline, cancelled)
                if spec.include_realized_volatility:
                    request = replace(
                        request,
                        history_kline_max_wait_sec=float(
                            opend_fetch_cfg["history_kline"]["max_wait_sec"]
                        ),
                        history_kline_window_sec=float(
                            opend_fetch_cfg["history_kline"]["window_sec"]
                        ),
                        history_kline_max_calls=int(
                            opend_fetch_cfg["history_kline"]["max_calls"]
                        ),
                    )
                child_payload = _fetch_symbol_for_required_data_request(
                    request=request,
                    market_data_provider=market_data_provider,
                    base=base,
                    gateway=gateway,
                    batch_cfg=batch_cfg,
                    route=route,
                )
                if not isinstance(child_payload, dict):
                    raise RuntimeError(
                        "required-data provider returned an invalid child payload"
                    )
                child_meta = child_payload.get("meta")
                child_meta = child_meta if isinstance(child_meta, dict) else {}
                if str(child_meta.get("status") or "").strip().lower() != "ok":
                    provider_payload = child_payload
                    raise RuntimeError(
                        str(
                            child_meta.get("error")
                            or child_meta.get("message")
                            or child_meta.get("error_code")
                            or "required-data provider returned an error payload"
                        )
                    )
                if len(specs) > 1:
                    child_payload = bind_required_data_child_request_evidence(
                        payload=child_payload,
                        planned_request=spec.to_debug_dict(),
                        request_index=request_index,
                    )
                child_payloads.append(child_payload)
                del child_payload
            if len(child_payloads) == 1:
                payload0 = child_payloads[0]
            else:
                payload0 = merge_required_data_payloads(
                    symbol=symbol,
                    payloads=child_payloads,
                )
                bind_merged_payload_evidence(
                    merged_payload=payload0,
                    payloads=child_payloads,
                )
            del child_payloads
        provider_payload = payload0 if isinstance(payload0, dict) else None
        raw_meta = payload0.get('meta')
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        ok = str(meta.get('status') or '').strip().lower() == 'ok'
        if not ok:
            raise RuntimeError(
                str(
                    meta.get("error")
                    or meta.get("error_code")
                    or "required-data provider returned an error payload"
                )
            )
        contract = expected_fetch_contract
        if contract is None:
            if fetch_plan is None:
                raise RuntimeError("required-data expected fetch contract is missing")
            contract = _expected_fetch_contract(symbol_cfg, fetch_plan, market_data_provider)
        _lazy("validate_required_data_payload_candidate")(
            payload=payload0,
            expected_fetch_contract=contract,
            require_fresh=True,
        )
        provider_succeeded = True
        _gateway_pool.mark_success()
        message = str(meta.get('error') or meta.get('status') or 'fetched')
        contract_binding = dict(contract.get("fetch_binding") or {})
        policy_binding: dict[str, Any] = {"source": src}
        if "host" in contract_binding:
            policy_binding["host"] = contract_binding["host"]
        if "port" in contract_binding:
            policy_binding["port"] = contract_binding["port"]
        if "route_key" in contract_binding:
            policy_binding["route_key"] = contract_binding["route_key"]
        finalized = _lazy("finalize_required_data_quote_candidate")(
            base=base,
            producer_root=shared_required,
            producer_run_id=producer_run_id,
            symbol=symbol,
            expected_fetch_contract=contract,
            fetch_policy={
                **policy_binding,
                "limit_expirations": limit_exp,
                "fetch_kwargs": fetch_kwargs,
                "opend_fetch": opend_fetch_cfg,
                "snapshot_batch_size": int(
                    getattr(batch_cfg, 'market_snapshot', 0) or 0
                ),
                "snapshot_fallback_max_codes": int(
                    getattr(
                        batch_cfg,
                        'market_snapshot_fallback_max_codes',
                        100,
                    )
                    or 0
                ),
                "snapshot_fallback_batch_size": int(
                    getattr(
                        batch_cfg,
                        'market_snapshot_fallback_batch_size',
                        20,
                    )
                    or 20
                ),
                "execution_mode": "inprocess",
            },
            mode="fresh",
            payload=payload0,
        )
        if allow_atm_iv_history_write:
            _lazy("record_atm_iv_from_payload")(
                base_dir=base,
                payload=payload0,
                allow_write=True,
            )
        quote_receipt_path = finalized.get("quote_receipt_path")
        quote_receipt_relpath = (
            Path(quote_receipt_path).resolve()
            .relative_to(shared_required.resolve())
            .as_posix()
            if quote_receipt_path is not None
            else None
        )
        payload = normalize_tool_execution_payload(
            tool_name='required_data_prefetch',
            symbol=symbol,
            source=src,
            limit_exp=limit_exp,
            status=('fetched' if ok else 'error'),
            ok=ok,
            message=message,
            returncode=(0 if ok else 1),
        )
        if isinstance(payload0, dict):
            payload['payload'] = payload0
        if quote_receipt_relpath is not None:
            payload["quote_source_receipt"] = quote_receipt_relpath
    except Exception as exc:
        if not provider_succeeded:
            _gateway_pool.mark_failure(
                provider_payload if provider_payload is not None else exc
            )
        message = str(exc or '')
        payload = normalize_tool_execution_payload(
            tool_name='required_data_prefetch',
            symbol=symbol,
            source=src,
            limit_exp=limit_exp,
            status='error',
            ok=False,
            message=message,
            returncode=None,
        )
        if provider_payload is not None:
            payload["payload"] = provider_payload
        if is_market_rate_limit_error({"message": message}):
            payload['error_code'] = 'RATE_LIMIT'
    finally:
        if owned_standalone_session is not None:
            close_fn = getattr(owned_standalone_session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
    source_snapshot = _lazy("adapt_opend_tool_payload")(payload, **(
        {"market_data_provider": market_data_provider} if market_data_provider != "opend" else {}))
    payload["source_snapshot"] = source_snapshot
    try:
        state_repo.append_source_snapshot_event(base, source_snapshot)
    except Exception as exc:
        try:
            _logger.warning(
                "source_snapshot_event_append_failed symbol=%r error_type=%s",
                symbol,
                type(exc).__name__,
            )
        except Exception:
            pass
    return payload


def _merge_coordinator_results(
    results: list[Any],
    *,
    fail_budget_consecutive: int,
    fail_budget_total: int,
) -> Any:
    merged = _lazy("PrefetchCoordinatorResult")(
        fail_budget_consecutive=fail_budget_consecutive,
        fail_budget_total=fail_budget_total,
    )
    for result in results:
        merged.fetched_ok += int(result.fetched_ok)
        merged.errors += int(result.errors)
        merged.skipped += int(result.skipped)
        merged.submitted_count += int(result.submitted_count)
        merged.completed_count += int(result.completed_count)
        merged.budget_triggered = bool(merged.budget_triggered or result.budget_triggered)
        merged.opend_rate_limit_classes.update(result.opend_rate_limit_classes)
        merged.opend_rate_limit_items.extend(result.opend_rate_limit_items)
        merged.results.update(result.results)
        merged.audit_items.extend(result.audit_items)
    return merged


def _sleep_after_rate_limit_wave(
    wait_sec: float, *, deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> None:
    wait_fetch_control(max(0.0, float(wait_sec)), deadline=deadline, cancelled=cancelled)


def _has_option_chain_rate_limit(items: list[dict[str, Any]]) -> bool:
    for item in items:
        endpoint = str(item.get("endpoint") or "").strip().lower()
        if endpoint in {"option_chain", "opend", ""}:
            return True
    return False


def _previous_call_demand(
    base: Path, run_id: str, account: str, config_hash: str, market: str,
) -> set[str]:
    """Use only completed, quote-bound scopes as evidence of previous market demand."""
    from src.application.strategy_scan_status import (
        STRATEGY_SCAN_STATUS_INDEX_V5_FILE, StrategyScanStatusError, validate_strategy_scan_status_index,
    )
    from src.application.tick_run_workspace import AccountRunConfigError, read_account_run_report_bytes_safely

    try:
        index = json.loads(read_account_run_report_bytes_safely(
            base=base, run_id=run_id, account=account, name=STRATEGY_SCAN_STATUS_INDEX_V5_FILE,
        ))
        if not isinstance(index, dict) or index.get("scan_mode") != "standard":
            return set()
        validate_strategy_scan_status_index(
            index, expected_run_id=run_id, expected_account=account,
            expected_account_config_sha256=config_hash,
        )
    except (AccountRunConfigError, StrategyScanStatusError, OSError, ValueError, TypeError):
        return set()
    return {
        str(item["symbol"]).upper() for item in index["items"]
        if item.get("strategy_family") == "covered_call" and item.get("status") == "completed"
        and str(item.get("market")).upper() == market.upper()
        and item.get("snapshot_id") and item.get("receipt_relpath") and not item.get("source_outcome")
    }


def _first_run_call_overflow(
    items: list[dict[str, Any]], *, planned: set[str], window: int, config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Limit speculative first-run targets to one window's worth of routes."""
    from src.application.symbol_mutations import normalize_symbol_read

    candidates = []
    for item in items:
        symbol = normalize_symbol_read(item.get("symbol"), config=config)
        if not symbol or symbol in planned:
            continue
        source, _ = resolve_symbol_fetch_source(item.get("fetch"))
        if is_futu_fetch_source(source):
            candidates.append(item)
    if len(candidates) <= window:
        return []
    # Count physical routes after merging accounts. A native range needs at
    # least one request per route. Leave one window for formal discovery.
    routes = build_prefetch_symbol_plan(candidates).symbol_cfgs
    return routes[:min(window, max(0, len(routes) - window))]


def _warmup_hints(
    base: Path, account_configs: dict[str, dict[str, Any]], markets: list[str],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Recent holdings and previous demand only select cache targets for warmup."""
    from src.application.tick_run_workspace import (
        AccountRunConfigError, canonical_account_run_config_bytes, last_run_id_hint,
    )

    run_id = last_run_id_hint(base)
    if not run_id or len(markets) != 1:
        return {}, []

    from src.application.portfolio_context_service import portfolio_position_snapshot_errors
    from src.application.prepared_portfolio_context import (
        PreparedPortfolioContextError, load_prepared_portfolio_context,
    )
    from src.application.source_receipts import sha256_bytes
    from src.application.watchlist_runtime_config import resolve_watchlist_item_runtime_config

    hints = {}
    additional = []
    for account, config in account_configs.items():
        try:
            config_hash = sha256_bytes(canonical_account_run_config_bytes(config))
        except AccountRunConfigError:
            continue
        try:
            context = load_prepared_portfolio_context(
                manifest_path=(base.resolve() / "output_runs" / run_id / "accounts" / account
                               / "state" / "prepared_portfolio_context.v1.json"),
                expected_base=base, expected_run_id=run_id, expected_account=account,
                expected_account_config_sha256=config_hash,
            )
            # Frozen receipts may carry an earlier cash evaluation clock. Check
            # the stock snapshot against the actual warmup time instead.
            if context and not portfolio_position_snapshot_errors(
                context, account=account, market=markets[0], now_utc=datetime.now(timezone.utc),
            ):
                hints[account] = context
                continue
        except (AccountRunConfigError, PreparedPortfolioContextError, OSError, ValueError, TypeError):
            pass

        # No historical holding or strike becomes a formal input. Only append
        # currently configured call-only symbols after the normal warmup plan.
        demand = _previous_call_demand(base, run_id, account, config_hash, markets[0])
        if not demand:
            continue
        profiles = resolve_templates_config(config)
        from src.application.symbol_mutations import normalize_symbol_read

        for raw in resolve_watchlist_config(config):
            if (
                not isinstance(raw, dict)
                or normalize_symbol_read(raw.get("symbol"), config=config) not in demand
            ):
                continue
            item = resolve_watchlist_item_runtime_config(
                item=raw, profiles=profiles, apply_profiles_fn=apply_profiles,
            )
            if item["sell_call"].get("enabled") and not _has_any_market_demand({**item, "sell_call": {}}):
                additional.append(item)
    return hints, additional


def _warm_required_data_chain_cache_inprocess(
    *,
    base: Path,
    base_cfg: dict[str, Any],
    cfg_path: Path,
    accounts: list[str],
    markets_to_run: list[str],
    symbols_arg: str | None,
    next_formal_target_utc: str,
    worker_stop_at_utc: str,
    lock_release_by_utc: str,
    progress_fn: Callable[[dict[str, Any]], None] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    summary = _opening_chain_warmup_summary(
        next_formal_target_utc=next_formal_target_utc,
        worker_stop_at_utc=worker_stop_at_utc,
        lock_release_by_utc=lock_release_by_utc,
    )
    try:
        stop_at = datetime.fromisoformat(worker_stop_at_utc.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        stop_at = None
    if stop_at is None or stop_at.tzinfo is None:
        summary["status"] = "degraded"
        summary["reason_codes"] = ["invalid_worker_deadline"]
        return summary
    remaining_at_start = max(
        0.0,
        (stop_at - datetime.now(timezone.utc)).total_seconds(),
    )
    stop_monotonic = started + remaining_at_start
    if deadline is not None:
        stop_monotonic = min(stop_monotonic, deadline)

    def publish_progress() -> None:
        summary["duration_ms"] = max(0, int((time.monotonic() - started) * 1000))
        if progress_fn is not None:
            progress_fn(dict(summary))

    def add_reason(code: str) -> None:
        reasons = summary["reason_codes"]
        if code not in reasons and len(reasons) < 8:
            reasons.append(code)

    account_ids = list(
        dict.fromkeys(
            str(account or "").strip().lower()
            for account in accounts
            if str(account or "").strip()
        )
    )
    if not account_ids:
        add_reason("invalid_account_scope")
        summary["status"] = "degraded"
        publish_progress()
        return summary

    planning_resources = ExitStack()
    try:
        account_configs = {
            account: build_account_runtime_config(
                base_cfg=base_cfg,
                cfg_path=cfg_path,
                account=account,
                markets_to_run=markets_to_run,
                symbols_arg=symbols_arg,
            )
            for account in account_ids
        }
        holdings, additional = _warmup_hints(base, account_configs, markets_to_run)
        call_only = []
        union_cfg = build_cross_account_prefetch_config(
            base_config=base_cfg,
            account_configs=account_configs,
            prepared_portfolio_contexts=holdings, warmup_call_only=call_only,
        )
        market_data_provider = resolve_market_data_provider_name(union_cfg)
        profiles = resolve_templates_config(union_cfg)
        warmup_items = [
            apply_profiles(item, profiles)
            for item in resolve_watchlist_config(union_cfg)
            if isinstance(item, dict) and item.get("symbol")
        ] + additional
        warmup_plan = (
            build_prefetch_symbol_plan(warmup_items)
            if str(market_data_provider or "opend").strip().lower() == "opend"
            else build_prefetch_symbol_plan(warmup_items, market_data_provider=market_data_provider)
        )
        warmup_symbols = warmup_plan.symbol_cfgs
        if getattr(warmup_plan, "route_conflicts", ()):
            add_reason("required_data_route_conflict")
            summary["status"] = "degraded"
        opend_fetch_cfg = _resolve_opend_fetch_cfg(union_cfg)
        flat_opend_cfg = _flat_opend_fetch_config(opend_fetch_cfg)
        if (call_only and market_data_provider == "opend" and len(markets_to_run) == 1
                and not holdings and not additional
                and not (base / "output_shared/state/last_run_dir.txt").exists(follow_symlinks=False)):
            from src.application.symbol_mutations import normalize_symbol_read

            warmup_symbols += _first_run_call_overflow(
                call_only,
                planned={normalize_symbol_read(item["symbol"], config=union_cfg) for item in warmup_symbols},
                window=int(flat_opend_cfg["option_chain_max_calls"]),
                config=union_cfg,
            )
        expiration_discovery_cache: dict[tuple[Any, ...], Any] = {}
        spot_observation_cache: dict[tuple[Any, ...], Any] = {}
        shared_required = Path(base) / "output_shared" / "required_data"
        planning_identities, identity_failed = _prefill_spot_observation_cache(
            pooled_opener=_planning_gateway_opener(planning_resources, market_data_provider),
            market_data_provider=market_data_provider,
            symbol_cfgs=warmup_symbols,
            base=base,
            opend_fetch_cfg=opend_fetch_cfg,
            snapshot_batch_size=resolve_opend_batch_config(
                union_cfg
            ).market_snapshot,
            spot_observation_cache=spot_observation_cache,
            stop_monotonic=stop_monotonic,
            deadline=stop_monotonic,
            cancelled=cancelled,
        )
        if identity_failed:
            add_reason("plan_identity_error")
            summary["status"] = "degraded"
        if time.monotonic() >= stop_monotonic:
            summary["status"] = "deadline_reached"
            add_reason("worker_deadline_reached")
            publish_progress()
            return summary
        tasks: list[tuple[str, Any, Any, str, MarketQuoteRoute]] = []
        for symbol_cfg in warmup_symbols:
            if time.monotonic() >= stop_monotonic:
                summary["status"] = "deadline_reached"
                add_reason("worker_deadline_reached")
                break
            if str(symbol_cfg.get("symbol") or "").strip().upper() in identity_failed:
                continue
            symbol_tasks: list[tuple[str, Any, Any, str, MarketQuoteRoute]] = []
            try:
                fetch_plan = _build_prefetch_fetch_plan(
                    symbol_cfg,
                    market_data_provider=market_data_provider,
                    base=base,
                    shared_required=shared_required,
                    opend_fetch_cfg=opend_fetch_cfg,
                    expiration_discovery_cache=expiration_discovery_cache,
                    spot_observation_cache=spot_observation_cache,
                    planning_identities=planning_identities,
                    deadline=stop_monotonic,
                    cancelled=cancelled,
                )
                if fetch_plan.projection_outcome == "success_empty":
                    continue
                if fetch_plan.projection_outcome != "success_rows":
                    raise RuntimeError(
                        f"plan_projection_{fetch_plan.projection_outcome or 'invalid'}"
                    )
                identity = resolve_symbol_identity(fetch_plan.symbol)
                if identity is None:
                    raise RuntimeError("symbol_identity_unavailable")
                plan_id = _planning_identity_for_symbol_cfg(
                    symbol_cfg,
                    base=base,
                    identities=planning_identities,
                    market_data_provider=market_data_provider,
                )
                for spec in fetch_plan.merged_specs:
                    request = build_fetch_request_from_spec(
                        spec=spec,
                        chain_cache=True,
                        chain_cache_force_refresh=False,
                        opend_fetch_config=flat_opend_cfg,
                        spot_override=fetch_plan.spot_reference,
                        underlier_observation=(
                            fetch_plan.underlier_observation.to_dict()
                            if fetch_plan.underlier_observation is not None
                            else None
                        ),
                        fetch_spot_if_missing=False,
                    )
                    plan_route = getattr(fetch_plan, "route", None)
                    task_route = (
                        plan_route
                        if isinstance(plan_route, MarketQuoteRoute) and plan_route.ok
                        else (
                            plan_id.route
                            if plan_id is not None and isinstance(plan_id.route, MarketQuoteRoute)
                            else _resolve_prefetch_quote_route(
                                market_data_provider=market_data_provider,
                                symbol=fetch_plan.symbol,
                                symbol_cfg=symbol_cfg,
                                host=request.host,
                                port=request.port,
                            )
                        )
                    )
                    for expiration in request.explicit_expirations or []:
                        symbol_tasks.append(
                            (fetch_plan.symbol, request, identity, expiration, task_route)
                        )
            except Exception as exc:
                code = str(exc).strip()
                add_reason(
                    code
                    if code.startswith("plan_")
                    or code == "symbol_identity_unavailable"
                    else "plan_error"
                )
                summary["status"] = "degraded"
                continue
            tasks.extend(symbol_tasks)
    except Exception as exc:
        code = str(exc).strip()
        add_reason(code if code.startswith("plan_") or code == "symbol_identity_unavailable" else "plan_error")
        summary["status"] = "degraded"
        publish_progress()
        return summary
    finally:
        planning_resources.close()

    planned_symbols = {symbol for symbol, _request, _identity, _expiration, _route in tasks}
    remaining_by_symbol = Counter(task[0] for task in tasks)
    completed_symbols: set[str] = set()
    summary["planned_shards"] = len(tasks)
    summary["planned_symbols"] = len(planned_symbols)
    publish_progress()
    if not tasks:
        return summary

    gateway_pool = open_quote_session_pool(provider=market_data_provider)
    quote_port = resolve_market_quote_port(provider=market_data_provider)
    chain_port = resolve_option_chain_port(provider=market_data_provider)
    try:
        index = 0
        while index < len(tasks):
            symbol, request, identity, expiration, route = tasks[index]
            expirations = [expiration]
            remaining = stop_monotonic - time.monotonic()
            if remaining <= 0:
                summary["deadline_skipped_shards"] = len(tasks) - index
                summary["status"] = "deadline_reached"
                add_reason("worker_deadline_reached")
                publish_progress()
                break
            try:
                gateway = gateway_pool.open_session(
                    quote_port,
                    route,
                    chain_cache=True,
                    deadline=stop_monotonic,
                    cancelled=cancelled,
                )
                # Publish progress after each native date window, before the next deadline check.
                if getattr(gateway, "supports_batched_chain_window", False):
                    end = index + 1
                    while (end < len(tasks) and tasks[end][1] is request
                           and within_option_chain_window(expiration, tasks[end][3])):
                        expirations.append(tasks[end][3])
                        end += 1
                result = chain_port.fetch_option_chains(
                    OptionChainQuery(
                        symbol=request.symbol,
                        underlier_code=identity.futu_code,
                        expirations=tuple(expirations),
                        option_types="put,call",
                        strike_windows={},
                        base_dir=base,
                        asof_date=request.trading_date,
                        freshness_policy="cache_first",
                        chain_cache=True,
                        route=route,
                        extra_options={
                            "max_wait_sec": min(float(request.max_wait_sec), max(0.0, remaining)),
                            "window_sec": float(request.option_chain_window_sec),
                            "max_calls": int(request.option_chain_max_calls),
                            "no_retry": True,
                            "deadline": stop_monotonic,
                            "cancelled": cancelled,
                        },
                    ),
                    session=gateway,
                )
                opend_call_count = int(result.extra.get("opend_call_count", 0))
                rate_gate_wait_sec = float(result.extra.get("rate_gate_wait_sec", 0.0))
                summary["option_chain_opend_calls"] += opend_call_count
                summary["option_chain_rate_gate_wait_ms"] += max(
                    0,
                    int(rate_gate_wait_sec * 1000),
                )
                for expiration in expirations:
                    shard_status = str(result.expiration_statuses.get(expiration) or "")
                    if shard_status == "cache":
                        summary["cache_hit_shards"] += 1
                    elif shard_status == "fetched":
                        summary["fetched_shards"] += 1
                    else:
                        summary["failed_shards"] += 1
                        add_reason(
                            "chain_stale_cache"
                            if shard_status == "stale_cache"
                            else "chain_empty"
                            if shard_status == "empty"
                            else f"chain_{str(result.error_code or 'failed').strip().lower()}"
                        )
                if opend_call_count:
                    if result.source_outcome in {"success_rows", "success_empty"}:
                        gateway_pool.mark_success()
                    elif result.errors:
                        gateway_pool.mark_failure(result.extra.get("meta") or {})
                del result  # Release this chain before fetching the next symbol.
            except Exception as exc:
                summary["failed_shards"] += len(expirations)
                add_reason("chain_fetch_failed")
                gateway_pool.mark_failure(exc)
            index += len(expirations)
            remaining_by_symbol[symbol] -= len(expirations)
            if remaining_by_symbol[symbol] == 0:
                completed_symbols.add(symbol)
                summary["completed_symbols"] = len(completed_symbols)
            publish_progress()
    finally:
        gateway_pool.close_registered()

    if summary["status"] != "deadline_reached":
        summary["status"] = (
            "degraded"
            if summary["failed_shards"] or summary["reason_codes"]
            else "ready"
        )
    publish_progress()
    return summary


def _warm_required_data_chain_cache_child(
    send_conn: Any,
    kwargs: dict[str, Any],
) -> None:
    def send(summary: dict[str, Any], *, final: bool = False) -> None:
        try:
            send_conn.send({"summary": summary, "final": final})
        except Exception:
            pass

    try:
        with own_provider_worker_scope(provider="opend", deadline=kwargs["deadline"]):
            pass
        with exclusive_private_file_lock(
            Path(kwargs["base"])
            / "output_shared"
            / "state"
            / "required_data_prefetch.lock"
        ):
            summary = _warm_required_data_chain_cache_inprocess(
                **kwargs,
                progress_fn=send,
            )
        send(summary, final=True)
    except BaseException as exc:
        summary = _opening_chain_warmup_summary(
            next_formal_target_utc=str(kwargs["next_formal_target_utc"]),
            worker_stop_at_utc=str(kwargs["worker_stop_at_utc"]),
            lock_release_by_utc=str(kwargs["lock_release_by_utc"]),
        )
        summary["status"] = "degraded"
        summary["reason_codes"] = [f"child_{type(exc).__name__.lower()}"]
        send(summary, final=True)
    finally:
        try:
            send_conn.close()
        except Exception:
            pass


_ORIGINAL_WARM_INPROCESS = _warm_required_data_chain_cache_inprocess
_ORIGINAL_WARM_CHILD = _warm_required_data_chain_cache_child


def _build_prefetch_fetch_plans(
    fetch_syms: list[dict[str, Any]], *, market_data_provider: str,
    base: Path, shared_required: Path, opend_fetch_cfg: dict[str, Any],
    snapshot_batch_size: int, deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[int, RequiredDataFetchPlanBundle]:
    """Reuse the same planning connection for spot and expiration requests."""
    expiration_discovery_cache: dict[tuple[Any, ...], Any] = {}
    spot_observation_cache: dict[tuple[Any, ...], Any] = {}
    with ExitStack() as planning_resources:
        pooled_opener = _planning_gateway_opener(planning_resources, market_data_provider)
        planning_identities, _identity_failed = _prefill_spot_observation_cache(
            market_data_provider=market_data_provider,
            symbol_cfgs=fetch_syms,
            base=base,
            opend_fetch_cfg=opend_fetch_cfg,
            snapshot_batch_size=snapshot_batch_size,
            pooled_opener=pooled_opener,
            spot_observation_cache=spot_observation_cache,
            deadline=deadline,
            cancelled=cancelled,
        )
        if _identity_failed:
            raise RuntimeError(
                "global required-data planning identity incomplete for: "
                + ", ".join(sorted(_identity_failed))
            )
        return {
            id(symbol_cfg): _build_prefetch_fetch_plan(
                symbol_cfg,
                market_data_provider=market_data_provider,
                base=base,
                shared_required=shared_required,
                opend_fetch_cfg=opend_fetch_cfg,
                expiration_discovery_cache=expiration_discovery_cache,
                spot_observation_cache=spot_observation_cache,
                planning_identities=planning_identities,
                deadline=deadline,
                cancelled=cancelled,
            )
            for symbol_cfg in fetch_syms
        }


def prefetch_required_data(
    *,
    vpy: Path,
    base: Path,
    repo_root: Path | None = None,
    cfg: dict[str, Any],
    shared_required: Path,
    force_refresh: bool = False,
    producer_run_id: str | None = None,
    scan_at_utc: datetime | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    runlog: Any = None,
    allow_atm_iv_history_write: bool = True,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    require_market_quote_port(cfg)
    with ExitStack() as lock_scope:
        # Acquisition includes private-file preparation; release is outside held work.
        with _lazy("prepared_context_phase")("required_data_lock_wait", runlog=runlog):
            lock_scope.enter_context(exclusive_private_file_lock(
                Path(base) / "output_shared" / "state" / "required_data_prefetch.lock"
            ))
        with _lazy("prepared_context_phase")("required_data_lock_held", runlog=runlog):
            return _prefetch_required_data_unlocked(
                vpy=vpy,
                base=base,
                repo_root=repo_root,
                cfg=cfg,
                shared_required=shared_required,
                force_refresh=force_refresh,
                producer_run_id=producer_run_id,
                scan_at_utc=scan_at_utc,
                deadline=deadline,
                cancelled=cancelled,
                allow_atm_iv_history_write=allow_atm_iv_history_write,
            )


def _prefetch_required_data_unlocked(
    *,
    vpy: Path,
    base: Path,
    repo_root: Path | None = None,
    cfg: dict[str, Any],
    shared_required: Path,
    force_refresh: bool = False,
    producer_run_id: str | None = None,
    scan_at_utc: datetime | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    allow_atm_iv_history_write: bool = True,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    market_data_provider = resolve_market_data_provider_name(cfg)
    profiles = resolve_templates_config(cfg)
    syms = [apply_profiles(it, profiles) for it in resolve_watchlist_config(cfg) if it.get('symbol')]
    symbols = [str(it.get('symbol')).strip() for it in syms if str(it.get('symbol')).strip()]
    symbol_plan = (
        build_prefetch_symbol_plan(syms)
        if str(market_data_provider or "opend").strip().lower() == "opend"
        else build_prefetch_symbol_plan(syms, market_data_provider=market_data_provider)
    )
    if getattr(symbol_plan, "route_conflicts", ()):
        conflict_symbols = ", ".join(
            str(item.get("symbol") or "")
            for item in symbol_plan.route_conflicts
        )
        raise RuntimeError(f"required_data_route_conflict: {conflict_symbols}")
    fetch_syms = symbol_plan.symbol_cfgs

    raw_dir = (shared_required / 'raw').resolve()
    parsed_dir = (shared_required / 'parsed').resolve()
    raw_dir.mkdir(parents=True, exist_ok=True)
    parsed_dir.mkdir(parents=True, exist_ok=True)

    process_root = (repo_root or base).resolve()
    if deadline is not None or cancelled is not None:
        def controlled_runner(cmd, *, cwd, timeout=None, capture_output=False, text=False):
            return _lazy("run_command")(
                cmd, cwd=Path(cwd), timeout_sec=timeout, capture_output=capture_output, text=text,
                deadline=deadline, cancelled=cancelled, env=_lazy("tick_subprocess_env")(deadline=deadline),
            )
        exec_service = _lazy("ToolExecutionService")(base=base, runner=controlled_runner)
    else:
        exec_service = _lazy("ToolExecutionService")(base=base)
    opend_fetch_cfg = _resolve_opend_fetch_cfg(cfg)
    batch_cfg = resolve_opend_batch_config(cfg)
    execution_mode = _resolve_execution_mode(cfg)
    if execution_mode == "subprocess" and market_data_provider != "opend":
        raise ValueError("subprocess market data supports only opend")
    option_chain_fetch_cfg = opend_fetch_cfg["option_chain"]
    snapshot_fetch_cfg = opend_fetch_cfg["market_snapshot"]
    expiration_fetch_cfg = opend_fetch_cfg["option_expiration"]
    fetch_plan_cache = _build_prefetch_fetch_plans(
        fetch_syms, market_data_provider=market_data_provider, base=base,
        shared_required=shared_required, opend_fetch_cfg=opend_fetch_cfg,
        snapshot_batch_size=batch_cfg.market_snapshot, deadline=deadline, cancelled=cancelled,
    )
    invalid_plan_symbols = [
        str(symbol_cfg.get("symbol") or "").strip()
        for symbol_cfg in fetch_syms
        if str(
            fetch_plan_cache[id(symbol_cfg)].projection_outcome or ""
        ).strip()
        not in {"success_rows", "success_empty"}
        and not fetch_plan_cache[id(symbol_cfg)].failed_planning_scopes
    ]
    if invalid_plan_symbols:
        raise RuntimeError(
            "global required-data plan incomplete; discovery or projection failed for: "
            + ", ".join(invalid_plan_symbols)
        )
    expected_contract_cache: dict[int, dict[str, Any]] = {
        id(symbol_cfg): _expected_fetch_contract(
            symbol_cfg,
            fetch_plan_cache[id(symbol_cfg)],
            market_data_provider,
        )
        for symbol_cfg in fetch_syms
        if fetch_plan_cache[id(symbol_cfg)].projection_outcome in {"success_rows", "success_empty"}
    }
    global_required_data_plan = _global_required_data_plan_summary(
        symbol_cfgs=fetch_syms,
        fetch_plans_by_config_id=fetch_plan_cache,
        expected_contracts_by_config_id=expected_contract_cache,
        market_data_provider=market_data_provider,
    )

    earnings_scan_at_utc = scan_at_utc or datetime.now(timezone.utc)
    earnings_calendar = resolve_market_quote_port(provider=market_data_provider).prefetch_earnings_calendars(
        market_requests=_earnings_calendar_market_requests(
            symbol_cfgs=fetch_syms,
            fetch_plans_by_config_id=fetch_plan_cache,
            scan_at_utc=earnings_scan_at_utc,
        ),
        output_dir=shared_required / "earnings_calendar",
        scan_at_utc=earnings_scan_at_utc,
        **({"deadline": deadline, "cancelled": cancelled}
           if deadline is not None or cancelled is not None else {}),
    )

    def _get_fetch_plan(symbol_cfg: dict[str, Any]) -> RequiredDataFetchPlanBundle:
        cache_key = id(symbol_cfg)
        cached = fetch_plan_cache.get(cache_key)
        if cached is not None:
            return cached
        raise RuntimeError("symbol is missing from the global required-data plan")

    def _get_expected_contract(symbol_cfg: dict[str, Any]) -> dict[str, Any]:
        cached = expected_contract_cache.get(id(symbol_cfg))
        if cached is not None:
            return cached
        raise RuntimeError("symbol expected fetch contract is unavailable")

    def _fetch_one(symbol_cfg: dict[str, Any]) -> dict[str, Any]:
        symbol = str(symbol_cfg.get('symbol')).strip()
        if not symbol:
            return normalize_tool_execution_payload(
                tool_name='required_data_prefetch',
                symbol='',
                source='unknown',
                limit_exp=0,
                status='error',
                ok=False,
                message='empty_symbol',
                returncode=None,
            )
        fetch_cfg = (symbol_cfg.get('fetch') or {}) if isinstance(symbol_cfg, dict) else {}
        src, _decision = resolve_symbol_fetch_source(fetch_cfg)
        fetch_plan = _get_fetch_plan(symbol_cfg)
        if fetch_plan.projection_outcome == "success_empty":
            return _publish_planned_success_empty(
                symbol_cfg,
                base=base,
                shared_required=shared_required,
                opend_fetch_cfg=opend_fetch_cfg,
                fetch_plan=fetch_plan,
                expected_fetch_contract=_get_expected_contract(symbol_cfg),
                producer_run_id=producer_run_id,
                execution_mode="subprocess_short_circuit",
            )
        if fetch_plan.projection_outcome != "success_rows":
            raise RuntimeError(
                "scheduled fetch plan is not executable"
            )
        if len(fetch_plan.merged_specs) > 1:
            payload = normalize_tool_execution_payload(
                tool_name="required_data_prefetch",
                symbol=symbol,
                source=src,
                limit_exp=0,
                status="error",
                ok=False,
                message="required_data_multi_spec_subprocess_unsupported",
                returncode=None,
            )
            payload["error_code"] = (
                "REQUIRED_DATA_MULTI_SPEC_SUBPROCESS_UNSUPPORTED"
            )
            return payload
        fetch_kwargs = _prefetch_fetch_kwargs_from_plan(fetch_plan)
        limit_exp = _prefetch_limit_expirations(symbol_cfg, fetch_plan)
        opt_types = str(fetch_kwargs["option_types"])

        cmd = build_market_symbol_fetch_command(
            python_executable=vpy,
            args=[
                '--symbols', symbol,
                '--limit-expirations', str(limit_exp),
                '--host', str(fetch_cfg.get('host') or '127.0.0.1'),
                '--port', str(int(fetch_cfg.get('port') or 11111)),
                '--option-types', opt_types,
                '--output-root', str(shared_required),
                '--chain-cache',
                '--option-chain-window-sec', str(option_chain_fetch_cfg["window_sec"]),
                '--option-chain-max-calls', str(option_chain_fetch_cfg["max_calls"]),
                '--option-chain-max-wait-sec', str(option_chain_fetch_cfg["max_wait_sec"]),
                '--snapshot-window-sec', str(snapshot_fetch_cfg["window_sec"]),
                '--snapshot-max-calls', str(snapshot_fetch_cfg["max_calls"]),
                '--snapshot-max-wait-sec', str(snapshot_fetch_cfg["max_wait_sec"]),
                '--snapshot-batch-size', str(int(getattr(batch_cfg, 'market_snapshot', 0) or 0)),
                '--snapshot-fallback-max-codes', str(int(getattr(batch_cfg, 'market_snapshot_fallback_max_codes', 100) or 0)),
                '--snapshot-fallback-batch-size', str(int(getattr(batch_cfg, 'market_snapshot_fallback_batch_size', 20) or 20)),
                '--expiration-window-sec', str(expiration_fetch_cfg["window_sec"]),
                '--expiration-max-calls', str(expiration_fetch_cfg["max_calls"]),
                '--expiration-max-wait-sec', str(expiration_fetch_cfg["max_wait_sec"]),
                '--quiet',
            ],
        )
        if fetch_kwargs.get("spot_override") is not None:
            cmd.extend(['--spot', str(fetch_kwargs["spot_override"])])
        if isinstance(fetch_kwargs.get("underlier_observation"), dict):
            cmd.extend(
                [
                    '--underlier-observation-json',
                    json.dumps(
                        fetch_kwargs["underlier_observation"],
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                ]
            )
        if fetch_kwargs.get("min_dte") is not None:
            cmd.extend(['--min-dte', str(fetch_kwargs["min_dte"])])
        if fetch_kwargs.get("max_dte") is not None:
            cmd.extend(['--max-dte', str(fetch_kwargs["max_dte"])])
        if fetch_kwargs.get("side_strike_windows"):
            cmd.extend(['--side-strike-windows-json', json.dumps(fetch_kwargs["side_strike_windows"])])
        if fetch_kwargs.get("explicit_expirations"):
            cmd.extend(['--explicit-expirations', *[str(exp) for exp in fetch_kwargs["explicit_expirations"]]])
        if fetch_kwargs.get("include_realized_volatility"):
            cmd.extend(
                [
                    '--history-kline-window-sec',
                    str(opend_fetch_cfg["history_kline"]["window_sec"]),
                    '--history-kline-max-calls',
                    str(opend_fetch_cfg["history_kline"]["max_calls"]),
                    '--history-kline-max-wait-sec',
                    str(opend_fetch_cfg["history_kline"]["max_wait_sec"]),
                    '--include-realized-volatility',
                ]
            )
        trading_date = fetch_kwargs.get("trading_date")
        if isinstance(trading_date, str) and trading_date:
            cmd.extend(['--trading-date', trading_date])

        payload = exec_service.execute(
            _lazy("ToolExecutionIntent")(
                tool_name='required_data_prefetch',
                symbol=symbol,
                source=src,
                limit_exp=limit_exp,
                cmd=cmd,
                cwd=process_root,
                capture_output=True,
                text=True,
                idempotency_scope='required_data_prefetch',
                force_refresh=True,
            )
        )
        if bool(payload.get("ok")):
            finalized = _lazy("finalize_required_data_quote_candidate")(
                base=base,
                producer_root=shared_required,
                producer_run_id=producer_run_id,
                symbol=symbol,
                expected_fetch_contract=_get_expected_contract(symbol_cfg),
                fetch_policy={
                    "source": src,
                    "host": str(fetch_cfg.get('host') or '127.0.0.1'),
                    "port": int(fetch_cfg.get('port') or 11111),
                    "limit_expirations": limit_exp,
                    "fetch_kwargs": fetch_kwargs,
                    "opend_fetch": opend_fetch_cfg,
                    "execution_mode": "subprocess",
                },
                mode="subprocess",
            )
            if allow_atm_iv_history_write:
                try:
                    raw_path = raw_dir / f"{symbol}_required_data.json"
                    if raw_path.is_file() and not raw_path.is_symlink():
                        sub_payload = json.loads(raw_path.read_text(encoding="utf-8"))
                        _lazy("record_atm_iv_from_payload")(
                            base_dir=base,
                            payload=sub_payload,
                            allow_write=True,
                        )
                except Exception:
                    pass
            quote_receipt_path = finalized.get("quote_receipt_path")
            if quote_receipt_path is not None:
                payload["quote_source_receipt"] = (
                    Path(quote_receipt_path).resolve()
                    .relative_to(shared_required.resolve())
                    .as_posix()
                )
        # Canonical adapter validation before entering next layer.
        source_snapshot = _lazy("adapt_opend_tool_payload")(payload)
        payload["source_snapshot"] = source_snapshot
        try:
            state_repo.append_source_snapshot_event(base, source_snapshot)
        except Exception as exc:
            try:
                _logger.warning(
                    "source_snapshot_event_append_failed symbol=%r error_type=%s",
                    symbol,
                    type(exc).__name__,
                )
            except Exception:
                pass
        return payload

    budget_plan = build_prefetch_budget_plan(
        fetch_syms,
        option_chain_cfg=option_chain_fetch_cfg,
        fetch_plans_by_config_id=fetch_plan_cache,
    )
    option_chain_fetch_cfg = dict(option_chain_fetch_cfg)
    option_chain_fetch_cfg["max_calls"] = int(budget_plan.safe_option_chain_calls_per_window)
    opend_fetch_cfg = dict(opend_fetch_cfg)
    opend_fetch_cfg["option_chain"] = option_chain_fetch_cfg

    configured_max_workers = _resolve_prefetch_max_workers(cfg)
    fail_budget_consecutive, fail_budget_total = _resolve_failure_budget(cfg)
    invocation_pool = open_quote_session_pool(provider=market_data_provider) if execution_mode == "inprocess" else None
    rv_facts = invocation_pool.new_rv_facts() if invocation_pool is not None else None

    def _dispatch(symbol_cfg: dict[str, Any]) -> dict[str, Any]:
        check_fetch_control(deadline, cancelled)
        fetch_plan = _get_fetch_plan(symbol_cfg)
        if fetch_plan.projection_outcome in {"provider_error", "parse_error"}:
            discovery = fetch_plan.expiration_discovery
            assert discovery is not None
            payload = normalize_tool_execution_payload(
                tool_name="required_data_prefetch", symbol=fetch_plan.symbol,
                source=market_data_provider, limit_exp=0, status="error", ok=False,
                message=discovery.error or discovery.outcome, returncode=None,
            )
            payload["error_type"] = discovery.outcome
            return payload
        if execution_mode == 'subprocess':
            return _fetch_one(symbol_cfg)
        pool_token = _PREFETCH_GATEWAYS.set(invocation_pool)
        rv_ctx = invocation_pool.bind_rv_facts(rv_facts) if invocation_pool is not None else nullcontext()
        try:
            with rv_ctx:
                return _fetch_one_inprocess(
                    symbol_cfg,
                    market_data_provider=market_data_provider,
                    base=base,
                    shared_required=shared_required,
                    opend_fetch_cfg=opend_fetch_cfg,
                    batch_cfg=batch_cfg,
                    fetch_plan=_get_fetch_plan(symbol_cfg),
                    expected_fetch_contract=_get_expected_contract(symbol_cfg),
                    producer_run_id=producer_run_id,
                    deadline=deadline,
                    cancelled=cancelled,
                    allow_atm_iv_history_write=allow_atm_iv_history_write,
                )
        finally:
            _PREFETCH_GATEWAYS.reset(pool_token)

    wave_results: list[Any] = []
    rate_limit_cooldowns: list[dict[str, Any]] = []
    effective_max_workers = 0
    with ExitStack() as wave_resources:
        if invocation_pool is not None:
            wave_resources.callback(invocation_pool.close_registered)
        executor = wave_resources.enter_context(ThreadPoolExecutor(max_workers=configured_max_workers))
        for wave_idx, wave in enumerate(budget_plan.waves):
            check_fetch_control(deadline, cancelled)
            wave_workers = max(1, min(configured_max_workers, len(wave.symbol_cfgs)))
            effective_max_workers = max(effective_max_workers, wave_workers)
            coordinator = _lazy("PrefetchCoordinator")(
                symbol_cfgs=wave.symbol_cfgs,
                max_workers=wave_workers,
                execution_mode=execution_mode,
                fail_budget_consecutive=fail_budget_consecutive,
                fail_budget_total=fail_budget_total,
                dispatch_fn=_dispatch,
                short_circuit_rate_limits=False,
                stop_on_failure_budget=False,
            )
            wave_result = coordinator._run_with_executor(executor)
            wave_results.append(wave_result)
            if wave_idx < len(budget_plan.waves) - 1 and _has_option_chain_rate_limit(wave_result.opend_rate_limit_items):
                wait_sec = float(option_chain_fetch_cfg.get("window_sec") or 30.0)
                rate_limit_cooldowns.append(
                    {
                        "after_wave": int(wave.index),
                        "reason": "opend_rate_limit",
                        "wait_sec": wait_sec,
                    }
                )
                _sleep_after_rate_limit_wave(wait_sec, **(
                    {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
                ))
    max_workers = effective_max_workers
    coordinator_result = _merge_coordinator_results(
        wave_results,
        fail_budget_consecutive=fail_budget_consecutive,
        fail_budget_total=fail_budget_total,
    )
    fetch_metrics = _lazy("summarize_prefetch_fetch_metrics")(coordinator_result.audit_items)
    run_fetch_summary = _lazy("summarize_required_data_prefetch_run")(
        symbols_total=len(symbols),
        unique_symbols_total=len(fetch_syms),
        to_fetch=len(fetch_syms),
        cached_unique_symbols=0,
        submitted_count=coordinator_result.submitted_count,
        completed_count=coordinator_result.completed_count,
        skipped_count=coordinator_result.skipped,
        failed_count=coordinator_result.errors,
        fetch_metrics=fetch_metrics,
        dedupe=symbol_plan.summary(),
    )

    return {
        'schema_version': SCHEMA_VERSION_V1,
        'symbols_total': len(symbols),
        'unique_symbols_total': len(fetch_syms),
        'deduped_count': symbol_plan.deduped_count,
        'dedupe': symbol_plan.summary(),
        'to_fetch': len(fetch_syms),
        'cached_unique_symbols': 0,
        'max_workers': max_workers,
        'prefetch_max_workers': configured_max_workers,
        'effective_prefetch_workers': max_workers,
        'execution_mode': execution_mode,
        'fetched_ok': coordinator_result.fetched_ok,
        'errors': coordinator_result.errors,
        'skipped': coordinator_result.skipped,
        'submitted_count': coordinator_result.submitted_count,
        'completed_count': coordinator_result.completed_count,
        'skipped_count': coordinator_result.skipped,
        'failed_count': coordinator_result.errors,
        'fail_budget_consecutive': fail_budget_consecutive,
        'fail_budget_total': fail_budget_total,
        'budget_triggered': coordinator_result.budget_triggered,
        'opend_rate_limit_classes': sorted(coordinator_result.opend_rate_limit_classes),
        'opend_rate_limit_items': list(coordinator_result.opend_rate_limit_items),
        'prefetch_budget_plan': budget_plan.summary(),
        'global_required_data_plan': global_required_data_plan,
        'earnings_calendar': earnings_calendar,
        'rate_limit_cooldowns': rate_limit_cooldowns,
        'fetch_metrics': fetch_metrics,
        'run_fetch_summary': run_fetch_summary,
        'force_refresh': bool(force_refresh),
        'results': coordinator_result.results,
        'symbols': coordinator_result.symbol_items,
        'audit': coordinator_result.audit_items,
        'quote_receipts': _lazy("find_fresh_required_data_quote_receipts")(
            producer_root=shared_required,
            symbols=symbols,
            expected_source=market_data_provider,
        ),
    }
