from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
import math
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, MutableMapping

from src.infrastructure.fetch_control import check_fetch_control

from domain.domain.candidate_defaults import (
    DEFAULT_SELL_CALL_WINDOW,
    DEFAULT_SELL_PUT_WINDOW,
    CandidateWindowDefaults,
    resolve_candidate_window,
)
from domain.domain.fetch_source import normalize_fetch_source
from src.application import opend_utils
from src.application.provider_admission import (
    market_data_source,
    resolve_market_quote_port,
    resolve_option_chain_port,
)
from src.application.opening_quote_evidence import OpeningUnderlierObservation
from src.ports.errors import PortRouteUnavailableError
from src.ports.market_quote import MarketQuoteRoute
from src.ports.option_chain import OptionExpirationDiscovery
from src.application.strategy_policy import (
    SELL_CALL_FAMILY,
    SELL_PUT_FAMILY,
    assert_strategy_config_resolved,
    strategy_semantics_for_side_config,
)
from src.application.payload_helpers import as_float_or_none as _safe_float


OptionSide = Literal["put", "call"]
FetchPlanOutcome = Literal[
    "success_rows",
    "success_empty",
    "projection_empty",
    "provider_error",
    "parse_error",
]
ExpirationDiscoveryCacheKey = tuple[str, str, str, int, str]
SpotObservationCacheKey = tuple[str, str, str, int, str]

DEFAULT_SELL_CALL_SPOT_FALLBACK_MIN_PCT = 0.03
DEFAULT_FETCH_NEAR_BOUND_EXPAND_PCT = 0.20


def _route_isolation_key_str(route: MarketQuoteRoute) -> str:
    return "|".join(str(part) for part in route.isolation_key())


def _resolve_planning_quote_route(
    quote_port: Any,
    *,
    market_data_provider: str,
    symbol: str,
    symbol_cfg: Mapping[str, Any] | None = None,
    host: str = "127.0.0.1",
    port: int = 11111,
) -> MarketQuoteRoute:
    if str(market_data_provider or "opend").strip().lower() == "opend":
        return MarketQuoteRoute(
            provider=quote_port.provider_name,
            source=quote_port.source_name(),
            status="ok",
            opaque_binding={"host": _physical_host(host or "127.0.0.1"), "port": int(port)},
        )
    sealed_rk = (
        str(symbol_cfg.get("_sealed_fetch_binding_route_key") or "").strip()
        if isinstance(symbol_cfg, Mapping)
        else ""
    )
    cfg = {
        "market_data": {"provider": market_data_provider},
        "symbols": [dict(symbol_cfg)] if isinstance(symbol_cfg, Mapping) else [{"symbol": symbol}],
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
        fetch_cfg = symbol_cfg.get("fetch") if isinstance(symbol_cfg, Mapping) and isinstance(symbol_cfg.get("fetch"), Mapping) else {}
        explicit_host = _physical_host(fetch_cfg.get("host"))
        explicit_port = _safe_int(fetch_cfg.get("port"))
        route_source = str(fetch_cfg.get("source") or quote_port.source_name()).strip() or quote_port.source_name()
        return MarketQuoteRoute(
            provider=quote_port.provider_name,
            source=route_source,
            status="ok",
            route_key=sealed_rk,
            opaque_binding=(
                {"host": explicit_host, "port": explicit_port}
                if explicit_host and explicit_port is not None and explicit_port > 0
                else {}
            ),
        )
    raise PortRouteUnavailableError(
        f"market quote route unavailable for {symbol!r}: "
        f"status={route.status} errors={list(route.errors)}",
        provider=quote_port.provider_name,
    )


@dataclass(frozen=True)
class RequiredDataPlanningIdentity:
    symbol: str
    source: str
    host: str
    port: int
    trading_date: str
    provider_code: str
    market: str
    route_isolation_key: str = ""
    route: MarketQuoteRoute | None = field(default=None, compare=False, hash=False)

    @property
    def planning_key(self) -> tuple[str, str, str, int]:
        if self.route_isolation_key:
            return (self.symbol, self.source, self.route_isolation_key, 0)
        return (self.symbol, self.source, self.host, self.port)

    @property
    def cache_key(self) -> SpotObservationCacheKey:
        if self.route_isolation_key:
            return (
                self.symbol,
                self.source,
                self.route_isolation_key,
                0,
                self.trading_date,
            )
        return (
            self.symbol,
            self.source,
            self.host,
            self.port,
            self.trading_date,
        )

    @property
    def binding_key(self) -> tuple[str, str, int]:
        if self.route_isolation_key:
            return (self.source, self.route_isolation_key, 0)
        return (self.source, self.host, self.port)


def freeze_required_data_planning_identity(
    *,
    base: Path,
    symbol: str,
    source: str,
    host: str,
    port: int,
    route_isolation_key: str = "",
    route: MarketQuoteRoute | None = None,
) -> RequiredDataPlanningIdentity:
    underlier = opend_utils.normalize_underlier(symbol, base_dir=base)
    trading_date = _strict_iso_expiration(
        opend_utils.get_trading_date(underlier.market).isoformat()
    )
    if trading_date is None:
        raise ValueError(
            f"invalid expiration-discovery trading date for {symbol}"
        )
    rk_iso = str(route_isolation_key or "").strip()
    return RequiredDataPlanningIdentity(
        symbol=underlier.symbol.upper(),
        source=normalize_fetch_source(source),
        host=_physical_host(host) if rk_iso else _physical_host(host or "127.0.0.1"),
        port=int(port),
        trading_date=trading_date,
        provider_code=underlier.code.upper(),
        market=underlier.market.upper(),
        route_isolation_key=rk_iso,
        route=route,
    )


class RequiredDataPlanningError(RuntimeError):
    """Raised when required-data demand cannot be projected without loss."""

    def __init__(
        self,
        *,
        symbol: str,
        requirement_index: int,
        field_name: str,
        reason_code: str = "invalid_ready_position_requirement",
    ) -> None:
        self.symbol = str(symbol or "").strip().upper()
        self.reason_code = str(reason_code or "").strip()
        self.requirement_index = int(requirement_index)
        self.field_name = str(field_name or "").strip()
        super().__init__(
            f"{self.symbol or 'UNKNOWN'}: {self.reason_code}: "
            f"position_requirements[{self.requirement_index}].{self.field_name}"
        )


@dataclass(frozen=True)
class ExpirationPlan:
    requested: list[str]
    source: str
    min_dte: int | None
    max_dte: int | None


@dataclass(frozen=True)
class StrikeWindowPlan:
    min_strike: float | None
    max_strike: float | None
    source: str
    buffer_applied: bool = False
    buffer_pct: float = 0.0
    base_min_strike: float | None = None
    base_max_strike: float | None = None


@dataclass(frozen=True)
class OptionSideFetchPlan:
    option_type: OptionSide
    min_dte: int | None
    max_dte: int | None
    explicit_expirations: list[str]
    strike_window: StrikeWindowPlan
    planning_reason: str
    required_exact_strikes_by_expiration: dict[str, list[float]] = field(
        default_factory=dict
    )
    source_fields: list[str] = field(default_factory=list)
    spot_reference: float | None = None

    def to_debug_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["min_strike"] = self.strike_window.min_strike
        payload["max_strike"] = self.strike_window.max_strike
        payload["expiration_count"] = len(self.explicit_expirations)
        return payload


@dataclass(frozen=True)
class RequiredDataFetchSpec:
    symbol: str
    limit_expirations: int
    host: str
    port: int
    option_types: tuple[OptionSide, ...]
    explicit_expirations: list[str]
    min_dte: int | None
    max_dte: int | None
    side_strike_windows: dict[str, dict[str, float | None]]
    include_realized_volatility: bool = False
    side_plans: list[OptionSideFetchPlan] = field(default_factory=list)
    planning_reason: str = ""
    trading_date: str | None = None
    route_key: str | None = None

    def to_debug_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "limit_expirations": self.limit_expirations,
            "option_types": list(self.option_types),
            "explicit_expirations": list(self.explicit_expirations),
            "min_dte": self.min_dte,
            "max_dte": self.max_dte,
            "side_strike_windows": {k: dict(v) for k, v in self.side_strike_windows.items()},
            "include_realized_volatility": self.include_realized_volatility,
            "side_plans": [plan.to_debug_dict() for plan in self.side_plans],
            "planning_reason": self.planning_reason,
            "trading_date": self.trading_date,
        }
        if self.route_key:
            payload["route_key"] = self.route_key
            if self.host and self.port > 0:
                payload["host"] = self.host
                payload["port"] = self.port
        else:
            payload["host"] = self.host
            payload["port"] = self.port
        return payload


@dataclass(frozen=True)
class RequiredDataFetchPlanBundle:
    symbol: str
    spot_reference: float | None
    side_plans: list[OptionSideFetchPlan]
    merged_specs: list[RequiredDataFetchSpec]
    underlier_observation: OpeningUnderlierObservation | None = None
    expiration_discovery_complete: bool = True
    expiration_discovery_error: str | None = None
    expiration_discovery: OptionExpirationDiscovery | None = None
    projection_outcome: FetchPlanOutcome | None = None
    projected_expirations: list[str] = field(default_factory=list)
    require_realized_volatility: bool = False
    spot_observation_complete: bool = False
    spot_observation_error: str | None = None
    failed_planning_scopes: list[dict[str, Any]] = field(default_factory=list)
    route_key: str | None = None
    route: MarketQuoteRoute | None = field(default=None, compare=False, hash=False)

    def to_debug_dict(self) -> dict[str, Any]:
        payload = {
            "symbol": self.symbol,
            "spot_reference": self.spot_reference,
            "side_plans": [plan.to_debug_dict() for plan in self.side_plans],
            "merged_requests": [spec.to_debug_dict() for spec in self.merged_specs],
            "expiration_discovery_complete": bool(self.expiration_discovery_complete),
            "expiration_discovery_error": self.expiration_discovery_error,
            "expiration_discovery": (
                self.expiration_discovery.to_debug_dict()
                if self.expiration_discovery is not None
                else None
            ),
            "projection_outcome": self.projection_outcome,
            "projected_expirations": list(self.projected_expirations),
            "require_realized_volatility": self.require_realized_volatility,
            "spot_observation_complete": bool(self.spot_observation_complete),
            "spot_observation_error": self.spot_observation_error,
        }
        if self.underlier_observation is not None:
            payload["underlier_observation"] = self.underlier_observation.to_dict()
            diagnostics = getattr(self.underlier_observation, "fetch_diagnostics", None)
            if diagnostics:
                payload["spot_observation_diagnostics"] = list(diagnostics)
        if self.failed_planning_scopes:
            payload["failed_planning_scopes"] = [dict(scope) for scope in self.failed_planning_scopes]
        return payload


def _safe_int(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except Exception:
        return None


def _resolve_underlier_observation(
    *,
    symbol: str,
    host: str,
    port: int,
    base_dir: Path,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    market_data_provider: str = "opend",
    route: MarketQuoteRoute | None = None,
    symbol_cfg: Mapping[str, Any] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> OpeningUnderlierObservation | None:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    try:
        quote_port = resolve_market_quote_port(provider=market_data_provider)
        resolved_route = (
            route
            if isinstance(route, MarketQuoteRoute)
            else _resolve_planning_quote_route(
                quote_port,
                market_data_provider=market_data_provider,
                symbol=symbol,
                symbol_cfg=symbol_cfg,
                host=host,
                port=port,
            )
        )
        observed = quote_port.get_underlier_observation(
            symbol,
            route=resolved_route,
            base_dir=base_dir,
            snapshot_max_wait_sec=snapshot_max_wait_sec,
            snapshot_window_sec=snapshot_window_sec,
            snapshot_max_calls=snapshot_max_calls,
            **controls,
        )
        check_fetch_control(deadline, cancelled)
        if isinstance(observed, OpeningUnderlierObservation):
            return observed
        legacy_spot = _safe_float(observed)
        if legacy_spot is None or not math.isfinite(legacy_spot) or legacy_spot <= 0:
            return None
        underlier = opend_utils.normalize_underlier(symbol, base_dir=base_dir)
        return OpeningUnderlierObservation(
            schema_version="opening_underlier_observation.v1",
            code=underlier.code,
            market=underlier.market,
            last_price=legacy_spot,
            update_time=None,
            observed_at_utc=None,
            age_seconds=None,
            market_state="MORNING",
            sec_status="NORMAL",
            suspension=False,
            status="ready",
            reason_code="legacy_test_observation",
        )
    except Exception:
        check_fetch_control(deadline, cancelled)
    return None


def _filter_expirations_by_dte(
    *,
    symbol: str,
    available_expirations: list[str],
    trading_date: date | None,
    min_dte: int | None,
    max_dte: int | None,
) -> list[str]:
    if not available_expirations:
        return []
    if trading_date is None:
        raise RuntimeError(f"failed to resolve trading date for {symbol}")

    out: list[str] = []
    for exp in available_expirations:
        try:
            d0 = datetime.fromisoformat(str(exp)[:10]).date()
            dte0 = int((d0 - trading_date).days)
        except Exception:
            continue
        if min_dte is not None and dte0 < int(min_dte):
            continue
        if max_dte is not None and dte0 > int(max_dte):
            continue
        out.append(str(exp)[:10])
    return out


def _strict_iso_expiration(value: Any) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _strict_positive_finite_strike(value: Any) -> float | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _resolve_put_side_plan(
    *,
    symbol: str,
    sell_put_cfg: dict,
    limit_expirations: int,
    available_expirations: list[str],
    trading_date: date | None,
    spot_reference: float | None,
    defaults: CandidateWindowDefaults = DEFAULT_SELL_PUT_WINDOW,
    source_prefix: str = "sell_put",
) -> OptionSideFetchPlan:
    window = resolve_candidate_window(sell_put_cfg, defaults=defaults)
    filtered = _filter_expirations_by_dte(
        symbol=symbol,
        available_expirations=available_expirations,
        trading_date=trading_date,
        min_dte=window.min_dte,
        max_dte=window.max_dte,
    )
    expirations = filtered
    configured_min_strike = _safe_float(sell_put_cfg.get("min_strike"))
    configured_max_strike = _safe_float(sell_put_cfg.get("max_strike"))
    if not expirations:
        return OptionSideFetchPlan(
            option_type="put",
            min_dte=window.min_dte,
            max_dte=window.max_dte,
            explicit_expirations=[],
            strike_window=StrikeWindowPlan(
                min_strike=None,
                max_strike=None,
                source=f"{source_prefix}.no_expirations",
                buffer_applied=False,
                buffer_pct=0.0,
                base_min_strike=None,
                base_max_strike=None,
            ),
            planning_reason="no eligible expirations; spot not required",
            source_fields=[
                f"{source_prefix}.min_dte",
                f"{source_prefix}.max_dte",
            ],
            spot_reference=spot_reference,
        )
    if spot_reference is None or spot_reference <= 0:
        raise RuntimeError(f"OpenD spot unavailable for {symbol} sell-put recall")
    max_strike = min(
        value
        for value in (configured_max_strike, spot_reference)
        if value is not None
    )
    derived_min_strike = max_strike * (1.0 - DEFAULT_FETCH_NEAR_BOUND_EXPAND_PCT)
    min_strike = max(
        value
        for value in (configured_min_strike, derived_min_strike)
        if value is not None
    )
    planning_reason = f"use configured {source_prefix} near/far bounds"
    source_fields = [f"{source_prefix}.min_strike", f"{source_prefix}.max_strike", f"{source_prefix}.min_dte", f"{source_prefix}.max_dte"]
    planning_reason = (
        f"derive {source_prefix} recall window from min(configured max, OpenD spot) and -20%"
    )
    source_fields = source_fields + ["spot"]
    return OptionSideFetchPlan(
        option_type="put",
        min_dte=window.min_dte,
        max_dte=window.max_dte,
        explicit_expirations=expirations,
        strike_window=StrikeWindowPlan(
            min_strike=min_strike,
            max_strike=max_strike,
            source=f"{source_prefix}.configured_bounds",
            buffer_applied=False,
            buffer_pct=0.0,
            base_min_strike=min_strike,
            base_max_strike=max_strike,
        ),
        planning_reason=planning_reason,
        source_fields=source_fields,
        spot_reference=spot_reference,
    )


def _resolve_sell_call_strike_window(
    *,
    sell_call_cfg: dict,
    spot_reference: float | None,
    source_prefix: str = "sell_call",
    fallback_max_pct: float = DEFAULT_FETCH_NEAR_BOUND_EXPAND_PCT,
    strike_buffer_pct: float = 0.0,
    unbounded_max: bool = False,
) -> tuple[StrikeWindowPlan, str, list[str]]:
    min_strike = _safe_float(sell_call_cfg.get("min_strike"))
    max_strike = _safe_float(sell_call_cfg.get("max_strike"))
    has_spot = spot_reference is not None and spot_reference > 0
    if has_spot:
        base_min = max(
            value for value in (min_strike, spot_reference) if value is not None
        )
        derived_max = base_min * (1.0 + float(fallback_max_pct))
        base_max = (
            None
            if unbounded_max and max_strike is None
            else min(max_strike, derived_max)
            if max_strike is not None
            else derived_max
        )
        buffer_pct = max(float(strike_buffer_pct), 0.0)
        fetch_max = (
            None
            if base_max is None
            else base_max
            if base_max < base_min
            else base_max * (1.0 + buffer_pct)
        )
        source = f"{source_prefix}.configured_bounds" if min_strike is not None or max_strike is not None else f"{source_prefix}.spot_derived_bounds"
        if buffer_pct > 0:
            reason = (
                f"use configured {source_prefix} bounds with {buffer_pct:.0%} fetch buffer"
                if min_strike is not None or max_strike is not None
                else f"derive {source_prefix} bounds from spot with {buffer_pct:.0%} fetch buffer"
            )
        else:
            reason = (
                f"use configured {source_prefix} bounds with exact spot-based 20% cap"
                if min_strike is not None or max_strike is not None
                else f"derive {source_prefix} exact 20% bounds from spot reference"
            )
        if base_max is not None and base_max < base_min:
            reason = f"{source_prefix} has no feasible strike window because configured max is below recall min"
        fields = [f"{source_prefix}.min_strike", f"{source_prefix}.max_strike"] if min_strike is not None or max_strike is not None else ["spot"]
        if has_spot and "spot" not in fields:
            fields = fields + ["spot"]
        return (
            StrikeWindowPlan(
                min_strike=base_min,
                max_strike=fetch_max,
                source=source,
                buffer_applied=buffer_pct > 0,
                buffer_pct=buffer_pct,
                base_min_strike=base_min,
                base_max_strike=base_max,
            ),
            reason,
            fields,
        )
    return (
        StrikeWindowPlan(
            min_strike=None,
            max_strike=None,
            source=f"{source_prefix}.no_spot_no_bounds",
            buffer_applied=False,
            buffer_pct=0.0,
            base_min_strike=None,
            base_max_strike=None,
        ),
        "spot unavailable; no near/far bounds could be derived",
        ["spot"],
    )


def _resolve_call_side_plan(
    *,
    symbol: str,
    sell_call_cfg: dict,
    limit_expirations: int,
    available_expirations: list[str],
    trading_date: date | None,
    spot_reference: float | None,
    defaults: CandidateWindowDefaults = DEFAULT_SELL_CALL_WINDOW,
    source_prefix: str = "sell_call",
    dte_source_prefix: str | None = None,
    fallback_max_pct: float = DEFAULT_FETCH_NEAR_BOUND_EXPAND_PCT,
    strike_buffer_pct: float = 0.0,
    unbounded_max: bool = False,
) -> OptionSideFetchPlan:
    window = resolve_candidate_window(sell_call_cfg, defaults=defaults)
    filtered = _filter_expirations_by_dte(
        symbol=symbol,
        available_expirations=available_expirations,
        trading_date=trading_date,
        min_dte=window.min_dte,
        max_dte=window.max_dte,
    )
    expirations = filtered
    strike_window, reason, source_fields = _resolve_sell_call_strike_window(
        sell_call_cfg=sell_call_cfg,
        spot_reference=spot_reference,
        source_prefix=source_prefix,
        fallback_max_pct=fallback_max_pct,
        strike_buffer_pct=strike_buffer_pct,
        unbounded_max=unbounded_max,
    )
    return OptionSideFetchPlan(
        option_type="call",
        min_dte=window.min_dte,
        max_dte=window.max_dte,
        explicit_expirations=expirations,
        strike_window=strike_window,
        planning_reason=reason,
        source_fields=source_fields + [
            f"{dte_source_prefix or source_prefix}.min_dte",
            f"{dte_source_prefix or source_prefix}.max_dte",
        ],
        spot_reference=spot_reference,
    )


def _unique_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _physical_host(value: Any) -> str:
    return str(value or "").strip().lower()


def _expiration_discovery_cache_key(
    *,
    symbol: str,
    source: str,
    host: str,
    port: int,
    trading_date: str,
) -> ExpirationDiscoveryCacheKey:
    return (
        str(symbol or "").strip().upper(),
        str(source or "").strip().lower(),
        _physical_host(host),
        int(port),
        trading_date,
    )


def _cached_spot_observation(
    *,
    cache: MutableMapping[
        SpotObservationCacheKey,
        OpeningUnderlierObservation | None,
    ],
    cache_key: SpotObservationCacheKey,
    expected_code: str | None = None,
    expected_market: str | None = None,
) -> OpeningUnderlierObservation | None:
    cached = cache[cache_key]
    if cached is None:
        return None
    if not isinstance(cached, OpeningUnderlierObservation):
        raise RuntimeError("spot-observation cache contains an invalid value")
    if (
        expected_code is not None
        and cached.code != str(expected_code).strip().upper()
    ) or (
        expected_market is not None
        and cached.market != str(expected_market).strip().upper()
    ):
        raise RuntimeError("spot-observation cache contains an invalid value")
    if cached.status == "ready":
        spot = _safe_float(cached.last_price)
        if spot is None or not math.isfinite(spot) or spot <= 0:
            raise RuntimeError("spot-observation cache contains an invalid value")
    return cached


def _expiration_discovery_cache_entries(
    cache: MutableMapping[
        ExpirationDiscoveryCacheKey,
        OptionExpirationDiscovery,
    ],
    *,
    symbol: str,
    source: str,
    host: str,
    port: int,
) -> list[tuple[ExpirationDiscoveryCacheKey, Any]]:
    prefix = (
        str(symbol or "").strip().upper(),
        str(source or "").strip().lower(),
        _physical_host(host),
        int(port),
    )
    return [
        (key, value)
        for key, value in cache.items()
        if isinstance(key, tuple)
        and len(key) == 5
        and key[:4] == prefix
    ]


def _expiration_discovery_cache_identity_matches(
    *,
    cache_key: ExpirationDiscoveryCacheKey,
    result: Any,
) -> bool:
    if not (
        isinstance(result, OptionExpirationDiscovery)
        or (
            hasattr(result, "outcome")
            and hasattr(result, "request_identity")
            and hasattr(result, "expirations")
        )
    ):
        return False
    identity = result.request_identity
    if not isinstance(identity, Mapping):
        return False
    expected_symbol, expected_source, expected_host, expected_port, expected_date = (
        cache_key
    )
    if expected_port == 0 and "|" in expected_host:
        return (
            identity.get("symbol") == expected_symbol
            and identity.get("source") == expected_source
            and identity.get("trading_date") == expected_date
            and _strict_iso_expiration(expected_date) == expected_date
        )
    return (
        identity.get("symbol") == expected_symbol
        and identity.get("source") == expected_source
        and _physical_host(identity.get("host")) == expected_host
        and identity.get("port") == expected_port
        and identity.get("trading_date") == expected_date
        and _strict_iso_expiration(expected_date) == expected_date
    )


def _expiration_discovery_cache_failure(
    *,
    symbol: str,
    source: str,
    host: str,
    port: int,
    trading_date: str | None,
    reason_code: str,
    error: str,
) -> OptionExpirationDiscovery:
    return OptionExpirationDiscovery(
        source=str(source or "opend").strip().lower() or "opend",
        symbol=str(symbol or "").strip().upper(),
        outcome="parse_error",
        reason_code=reason_code,
        expirations=(),
        observed_at_utc=None,
        completed_at_utc=(
            datetime.now(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        ),
        request_identity={
            "symbol": str(symbol or "").strip().upper(),
            "underlier": None,
            "source": str(source or "").strip().lower(),
            "host": _physical_host(host),
            "port": int(port),
            "trading_date": trading_date,
        },
        error=error,
    )


def _freeze_expiration_discovery_trading_date(
    *,
    base: Path,
    symbol: str,
) -> str:
    underlier = opend_utils.normalize_underlier(symbol, base_dir=base)
    raw_trading_date = opend_utils.get_trading_date(
        underlier.market
    ).isoformat()
    trading_date = _strict_iso_expiration(raw_trading_date)
    if trading_date is None:
        raise ValueError(
            f"invalid expiration-discovery trading date for {symbol}"
        )
    return trading_date


def _merge_same_side_plans(side_plans: list[OptionSideFetchPlan]) -> list[OptionSideFetchPlan]:
    grouped: dict[OptionSide, list[OptionSideFetchPlan]] = {"put": [], "call": []}
    for plan in side_plans:
        grouped.setdefault(plan.option_type, []).append(plan)

    merged: list[OptionSideFetchPlan] = []
    for option_type in ("put", "call"):
        plans = grouped.get(option_type) or []
        if not plans:
            continue
        active_plans = [plan for plan in plans if plan.explicit_expirations]
        if active_plans:
            plans = active_plans
        if len(plans) == 1:
            merged.append(plans[0])
            continue

        expirations = _unique_preserve_order([exp for plan in plans for exp in plan.explicit_expirations])
        min_dte_values = [
            plan.min_dte for plan in plans if plan.min_dte is not None
        ]
        max_dte_values = [
            plan.max_dte for plan in plans if plan.max_dte is not None
        ]
        merged_min_dte = (
            None
            if any(plan.min_dte is None for plan in plans)
            else min(min_dte_values)
        )
        merged_max_dte = (
            None
            if any(plan.max_dte is None for plan in plans)
            else max(max_dte_values)
        )
        min_values = [
            plan.strike_window.min_strike
            for plan in plans
            if plan.strike_window.min_strike is not None
        ]
        max_values = [
            plan.strike_window.max_strike
            for plan in plans
            if plan.strike_window.max_strike is not None
        ]
        merged_min_strike = (
            None
            if any(
                plan.strike_window.min_strike is None for plan in plans
            )
            else min(min_values)
        )
        merged_max_strike = (
            None
            if any(
                plan.strike_window.max_strike is None for plan in plans
            )
            else max(max_values)
        )
        base_min_values = [plan.strike_window.base_min_strike for plan in plans if plan.strike_window.base_min_strike is not None]
        base_max_values = [plan.strike_window.base_max_strike for plan in plans if plan.strike_window.base_max_strike is not None]
        source_fields = _unique_preserve_order([field for plan in plans for field in plan.source_fields])
        exact_strikes_by_expiration: dict[str, set[float]] = {}
        for plan in plans:
            for expiration, strikes in (
                plan.required_exact_strikes_by_expiration.items()
            ):
                exact_strikes_by_expiration.setdefault(expiration, set()).update(
                    float(strike) for strike in strikes
                )
        merged.append(
            OptionSideFetchPlan(
                option_type=option_type,
                min_dte=merged_min_dte,
                max_dte=merged_max_dte,
                explicit_expirations=expirations,
                strike_window=StrikeWindowPlan(
                    min_strike=merged_min_strike,
                    max_strike=merged_max_strike,
                    source="+".join(_unique_preserve_order([plan.strike_window.source for plan in plans])),
                    buffer_applied=any(plan.strike_window.buffer_applied for plan in plans),
                    buffer_pct=max((plan.strike_window.buffer_pct for plan in plans), default=0.0),
                    base_min_strike=(min(base_min_values) if base_min_values else None),
                    base_max_strike=(max(base_max_values) if base_max_values else None),
                ),
                planning_reason=f"merged {option_type} requirements across enabled strategies",
                required_exact_strikes_by_expiration={
                    expiration: sorted(strikes)
                    for expiration, strikes in sorted(
                        exact_strikes_by_expiration.items()
                    )
                },
                source_fields=source_fields,
                spot_reference=next((plan.spot_reference for plan in plans if plan.spot_reference is not None), None),
            )
        )
    return merged


def _validate_ready_position_requirements(
    requirements: list[dict[str, Any]] | None,
    *,
    symbol: str,
) -> list[dict[str, Any]]:
    ready: list[dict[str, Any]] = []
    for index, requirement in enumerate(requirements or []):
        if not isinstance(requirement, dict):
            raise RequiredDataPlanningError(
                symbol=symbol,
                requirement_index=index,
                field_name="requirement",
            )
        if str(requirement.get("planning_status") or "ready") != "ready":
            continue
        option_type = requirement.get("option_type")
        if not isinstance(option_type, str) or option_type not in {"put", "call"}:
            raise RequiredDataPlanningError(
                symbol=symbol,
                requirement_index=index,
                field_name="option_type",
            )
        expiration = _strict_iso_expiration(requirement.get("expiration"))
        if expiration is None:
            raise RequiredDataPlanningError(
                symbol=symbol,
                requirement_index=index,
                field_name="expiration",
            )
        strike = _strict_positive_finite_strike(requirement.get("strike"))
        if strike is None:
            raise RequiredDataPlanningError(
                symbol=symbol,
                requirement_index=index,
                field_name="strike",
            )
        ready.append(
            {
                **requirement,
                "option_type": option_type,
                "expiration": expiration,
                "strike": strike,
            }
        )
    return ready


def _position_requirement_side_plans(
    requirements: list[dict[str, Any]],
    *,
    trading_date: date | None,
    symbol: str,
    available_expirations: list[str] | None = None,
) -> list[OptionSideFetchPlan]:
    grouped: dict[OptionSide, list[dict[str, Any]]] = {
        "put": [],
        "call": [],
    }
    for requirement in requirements:
        option_type = requirement["option_type"]
        grouped[option_type].append(requirement)

    plans: list[OptionSideFetchPlan] = []
    for option_type in ("put", "call"):
        items = grouped[option_type]
        if not items:
            continue
        expirations = sorted(
            {
                str(item.get("expiration") or "").strip()
                for item in items
                if str(item.get("expiration") or "").strip()
            }
        )
        strikes = [float(item["strike"]) for item in items]
        dtes: list[int] = []
        if trading_date is not None:
            for requirement_index, item in enumerate(items):
                expiration_date = date.fromisoformat(item["expiration"])
                dte = (expiration_date - trading_date).days
                if dte < 0:
                    raise RequiredDataPlanningError(
                        symbol=symbol,
                        requirement_index=requirement_index,
                        field_name="expiration",
                        reason_code=(
                            "position_expiration_before_trading_date"
                        ),
                    )
                dtes.append(dte)
        exact_strikes_by_expiration = {
            expiration: sorted(
                {
                    float(item["strike"])
                    for item in items
                    if item["expiration"] == expiration
                }
            )
            for expiration in expirations
        }
        plans.append(
            OptionSideFetchPlan(
                option_type=option_type,
                min_dte=(min(dtes) if dtes else None),
                max_dte=(max(dtes) if dtes else None),
                explicit_expirations=expirations,
                strike_window=StrikeWindowPlan(
                    min_strike=(min(strikes) if strikes else None),
                    max_strike=(max(strikes) if strikes else None),
                    source="close_advice.position_requirements",
                ),
                planning_reason="cover active Close Advice position contracts",
                required_exact_strikes_by_expiration=(
                    exact_strikes_by_expiration
                ),
                source_fields=["close_advice.position_requirements"],
            )
        )
    for index, requirement in enumerate(requirements):
        scope = requirement.get("roll_scope")
        if scope is None:
            continue
        try:
            if not isinstance(scope, dict):
                raise ValueError("roll scope missing")
            max_expiration = date.fromisoformat(scope["max_new_expiration"])
            option_type = requirement["option_type"]
            if scope["direction"] != ("up" if option_type == "call" else "down"):
                raise ValueError("roll direction mismatch")
            if trading_date is not None and (max_expiration - trading_date).days != scope["max_dte"]:
                raise ValueError("roll horizon mismatch")
        except (KeyError, ValueError, TypeError):
            raise RequiredDataPlanningError(
                symbol=symbol, requirement_index=index, field_name="roll_scope",
            ) from None
        if trading_date is None:
            continue
        old_expiration = requirement["expiration"]
        expirations = [
            expiry for expiry in (available_expirations or [])
            if expiry >= old_expiration
            and expiry <= max_expiration.isoformat()
        ]
        if not expirations:
            continue
        strike = float(requirement["strike"])
        plans.append(OptionSideFetchPlan(
            option_type=option_type,
            min_dte=min((date.fromisoformat(expiry) - trading_date).days for expiry in expirations),
            max_dte=scope["max_dte"],
            explicit_expirations=expirations,
            strike_window=StrikeWindowPlan(
                min_strike=strike if option_type == "call" else None,
                max_strike=strike if option_type == "put" else None,
                source="position_advice.roll_scope",
            ),
            planning_reason="same-scan position roll replacement scope",
            source_fields=["position_advice.roll_scope"],
        ))
    return plans


def _expiration_discovery_trading_date(
    *,
    expiration_discovery: OptionExpirationDiscovery,
    symbol: str,
    has_ready_requirements: bool,
    expected_trading_date: str | None,
) -> date | None:
    raw_trading_date = expiration_discovery.request_identity.get(
        "trading_date"
    )
    normalized = _strict_iso_expiration(raw_trading_date)
    if normalized is not None:
        if (
            expected_trading_date is not None
            and normalized != expected_trading_date
        ):
            raise RequiredDataPlanningError(
                symbol=symbol,
                requirement_index=0,
                field_name="expiration_discovery.trading_date",
                reason_code="expiration_discovery_trading_date_mismatch",
            )
        return date.fromisoformat(normalized)
    if expiration_discovery.complete:
        raise RequiredDataPlanningError(
            symbol=symbol,
            requirement_index=0,
            field_name="expiration_discovery.trading_date",
            reason_code=(
                "position_dte_unavailable"
                if has_ready_requirements
                else "strategy_dte_unavailable"
            ),
        )
    return None


def _merge_side_plans(
    *,
    symbol: str,
    limit_expirations: int,
    host: str,
    port: int,
    side_plans: list[OptionSideFetchPlan],
    trading_date: date | None = None,
    include_realized_volatility: bool = False,
    route_key: str | None = None,
) -> list[RequiredDataFetchSpec]:
    if not isinstance(include_realized_volatility, bool):
        raise TypeError("required-data RV authority must be a bool")
    active_plans = [plan for plan in side_plans if plan.explicit_expirations]
    expirations = _unique_preserve_order(
        [
            expiration
            for plan in active_plans
            for expiration in plan.explicit_expirations
        ]
    )
    groups: dict[tuple[int, ...], list[str]] = {}
    for expiration in expirations:
        key = tuple(
            index
            for index, plan in enumerate(active_plans)
            if expiration in plan.explicit_expirations
        )
        groups.setdefault(key, []).append(expiration)
    merged: list[RequiredDataFetchSpec] = []
    for plan_indexes, group_expirations in groups.items():
        plans: list[OptionSideFetchPlan] = []
        for index in plan_indexes:
            plan = active_plans[index]
            if plan.explicit_expirations != group_expirations:
                plan = replace(
                    plan,
                    explicit_expirations=list(group_expirations),
                    required_exact_strikes_by_expiration={
                        expiration: list(
                            plan.required_exact_strikes_by_expiration[expiration]
                        )
                        for expiration in sorted(group_expirations)
                        if expiration
                        in plan.required_exact_strikes_by_expiration
                    },
                )
            plans.append(plan)
        option_types = tuple(plan.option_type for plan in plans)
        side_strike_windows = {
            plan.option_type: {
                "min_strike": plan.strike_window.min_strike,
                "max_strike": plan.strike_window.max_strike,
            }
            for plan in plans
        }
        merged.append(
            RequiredDataFetchSpec(
                symbol=symbol,
                limit_expirations=0,
                host=host,
                port=port,
                option_types=option_types,
                explicit_expirations=list(group_expirations),
                min_dte=min((plan.min_dte for plan in plans if plan.min_dte is not None), default=None),
                max_dte=max((plan.max_dte for plan in plans if plan.max_dte is not None), default=None),
                side_strike_windows=side_strike_windows,
                include_realized_volatility=include_realized_volatility,
                side_plans=list(plans),
                planning_reason=("shared expirations -> merged request" if len(plans) > 1 else "single-side request"),
                trading_date=(
                    trading_date.isoformat()
                    if trading_date is not None
                    else None
                ),
                route_key=route_key,
            )
        )
    return merged


def build_required_data_fetch_plan(
    *,
    base: Path,
    required_data_dir: Path,
    symbol: str,
    limit_expirations: int,
    want_put: bool,
    want_call: bool,
    sell_put_cfg: dict | None = None,
    sell_call_cfg: dict | None = None,
    wheel_call_cfg: dict | None = None,
    wheel_put_cfg: dict | None = None,
    position_requirements: list[dict[str, Any]] | None = None,
    symbol_cfg: dict[str, Any] | None = None,
    fetch_host: str = "127.0.0.1",
    fetch_port: int = 11111,
    fetch_source: str = "futu",
    expiration_discovery_cache: (
        MutableMapping[
            ExpirationDiscoveryCacheKey,
            OptionExpirationDiscovery,
        ]
        | None
    ) = None,
    spot_observation_cache: (
        MutableMapping[
            SpotObservationCacheKey,
            OpeningUnderlierObservation | None,
        ]
        | None
    ) = None,
    snapshot_max_wait_sec: float = 30.0,
    snapshot_window_sec: float = 30.0,
    snapshot_max_calls: int = 60,
    expiration_max_wait_sec: float = 30.0,
    expiration_window_sec: float = 30.0,
    expiration_max_calls: int = 60,
    planning_identity: RequiredDataPlanningIdentity | None = None,
    market_data_provider: str = "opend",
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> RequiredDataFetchPlanBundle:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    fetch_source = market_data_source(market_data_provider, fetch_source)
    assert_strategy_config_resolved(symbol_cfg)
    is_non_opend = str(market_data_provider or "opend").strip().lower() != "opend"
    if planning_identity is not None:
        underlier = opend_utils.normalize_underlier(symbol, base_dir=base)
        common_mismatch = (
            planning_identity.symbol != underlier.symbol.upper()
            or planning_identity.source != normalize_fetch_source(fetch_source)
            or planning_identity.provider_code != underlier.code.upper()
            or planning_identity.market != underlier.market.upper()
            or _strict_iso_expiration(planning_identity.trading_date)
            != planning_identity.trading_date
        )
        if is_non_opend:
            expected_cfg_rk = (
                str(
                    (symbol_cfg or {}).get("_sealed_fetch_binding_route_key")
                    or (symbol_cfg or {}).get("_prefetch_route_key")
                    or ""
                ).strip()
            )
            route_mismatch = (
                not planning_identity.route_isolation_key
                or not isinstance(planning_identity.route, MarketQuoteRoute)
                or (
                    bool(expected_cfg_rk)
                    and planning_identity.route.neutral_route_key() != expected_cfg_rk
                )
            )
            if common_mismatch or route_mismatch:
                raise RuntimeError("required-data planning identity mismatch")
        elif (
            common_mismatch
            or planning_identity.host != _physical_host(fetch_host)
            or planning_identity.port != int(fetch_port)
        ):
            raise RuntimeError("required-data planning identity mismatch")
    ready_position_requirements = _validate_ready_position_requirements(
        position_requirements,
        symbol=symbol,
    )
    sell_put_cfg = dict(sell_put_cfg or {})
    sell_call_cfg = dict(sell_call_cfg or {})
    wheel_call_cfg = dict(wheel_call_cfg or {})
    wheel_put_cfg = dict(wheel_put_cfg or {})
    sell_put_semantics = strategy_semantics_for_side_config(family=SELL_PUT_FAMILY, side_cfg=sell_put_cfg)
    sell_call_semantics = strategy_semantics_for_side_config(family=SELL_CALL_FAMILY, side_cfg=sell_call_cfg)
    effective_route: MarketQuoteRoute | None = (
        planning_identity.route
        if planning_identity is not None and isinstance(planning_identity.route, MarketQuoteRoute)
        else None
    )
    route_resolution_error: Exception | None = None
    if effective_route is None and str(market_data_provider or "opend").strip().lower() != "opend":
        try:
            effective_route = _resolve_planning_quote_route(
                resolve_market_quote_port(provider=market_data_provider),
                market_data_provider=market_data_provider,
                symbol=symbol,
                symbol_cfg=symbol_cfg,
                host=fetch_host,
                port=fetch_port,
            )
        except Exception as exc:
            route_resolution_error = exc
    cache_host = (
        planning_identity.route_isolation_key
        if planning_identity is not None and planning_identity.route_isolation_key
        else (
            _route_isolation_key_str(effective_route)
            if str(market_data_provider or "opend").strip().lower() != "opend"
            and effective_route is not None
            else fetch_host
        )
    )
    cache_port = (
        0
        if (
            (planning_identity is not None and planning_identity.route_isolation_key)
            or (
                str(market_data_provider or "opend").strip().lower() != "opend"
                and effective_route is not None
            )
        )
        else fetch_port
    )
    expiration_discovery: OptionExpirationDiscovery | None = None
    discovery_cache_key: ExpirationDiscoveryCacheKey | None = None
    frozen_trading_date: str | None = None
    trading_date_resolution_error: Exception | None = None
    cache_entries = (
        _expiration_discovery_cache_entries(
            expiration_discovery_cache,
            symbol=symbol,
            source=fetch_source,
            host=cache_host,
            port=cache_port,
        )
        if expiration_discovery_cache is not None
        else []
    )
    if len(cache_entries) > 1:
        expiration_discovery = _expiration_discovery_cache_failure(
            symbol=symbol,
            source=fetch_source,
            host=fetch_host,
            port=fetch_port,
            trading_date=None,
            reason_code="expiration_discovery_cache_ambiguous",
            error=(
                "multiple expiration-discovery cache dates exist for one "
                "physical binding"
            ),
        )
    elif cache_entries:
        candidate_key, candidate_result = cache_entries[0]
        candidate_date = _strict_iso_expiration(candidate_key[4])
        if (
            candidate_date is None
            or (
                planning_identity is not None
                and candidate_date != planning_identity.trading_date
            )
            or not _expiration_discovery_cache_identity_matches(
                cache_key=candidate_key,
                result=candidate_result,
            )
        ):
            expiration_discovery = _expiration_discovery_cache_failure(
                symbol=symbol,
                source=fetch_source,
                host=fetch_host,
                port=fetch_port,
                trading_date=None,
                reason_code=(
                    "expiration_discovery_cache_identity_invalid"
                ),
                error=(
                    "expiration-discovery cache identity does not match "
                    "its physical binding and trading-date key"
                ),
            )
        else:
            frozen_trading_date = candidate_date
            discovery_cache_key = candidate_key
            expiration_discovery = candidate_result
    else:
        if planning_identity is not None:
            frozen_trading_date = planning_identity.trading_date
        else:
            try:
                frozen_trading_date = (
                    _freeze_expiration_discovery_trading_date(
                        base=base,
                        symbol=symbol,
                    )
                )
            except Exception as exc:
                trading_date_resolution_error = exc
    underlier_observation: OpeningUnderlierObservation | None = None
    spot_reference: float | None = None
    if frozen_trading_date is not None:
        spot_cache_key = (
            planning_identity.cache_key
            if planning_identity is not None
            else _expiration_discovery_cache_key(
                symbol=symbol,
                source=fetch_source,
                host=cache_host,
                port=cache_port,
                trading_date=frozen_trading_date,
            )
        )
        if (
            spot_observation_cache is not None
            and spot_cache_key in spot_observation_cache
        ):
            underlier_observation = _cached_spot_observation(
                cache=spot_observation_cache,
                cache_key=spot_cache_key,
                expected_code=(
                    planning_identity.provider_code
                    if planning_identity is not None
                    else None
                ),
                expected_market=(
                    planning_identity.market
                    if planning_identity is not None
                    else None
                ),
            )
        else:
            underlier_observation = _resolve_underlier_observation(
                symbol=symbol, market_data_provider=market_data_provider,
                host=fetch_host,
                port=fetch_port,
                base_dir=base,
                snapshot_max_wait_sec=snapshot_max_wait_sec,
                snapshot_window_sec=snapshot_window_sec,
                snapshot_max_calls=snapshot_max_calls,
                route=effective_route,
                symbol_cfg=symbol_cfg,
                **controls,
            )
            if spot_observation_cache is not None:
                spot_observation_cache[spot_cache_key] = underlier_observation
    if underlier_observation is not None:
        spot_reference = _safe_float(underlier_observation.last_price)
    spot_observation_complete = (
        underlier_observation is not None
        and underlier_observation.status == "ready"
        and spot_reference is not None
        and math.isfinite(float(spot_reference))
        and float(spot_reference) > 0
    )
    if (
        discovery_cache_key is None
        and frozen_trading_date is not None
        and expiration_discovery is None
    ):
        try:
            discovery_cache_key = _expiration_discovery_cache_key(
                symbol=symbol,
                source=fetch_source,
                host=cache_host,
                port=cache_port,
                trading_date=frozen_trading_date,
            )
        except Exception:
            discovery_cache_key = None
    if expiration_discovery is None:
        chain_port = resolve_option_chain_port(provider=market_data_provider)
        if route_resolution_error is not None:
            expiration_discovery = OptionExpirationDiscovery(
                source=market_data_source(chain_port.provider_name),
                symbol=str(symbol or "").strip().upper(),
                outcome="provider_error",
                reason_code="route_unavailable",
                expirations=(),
                observed_at_utc=None,
                completed_at_utc=(
                    datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                ),
                request_identity={
                    "symbol": str(symbol or "").strip().upper(),
                    "source": fetch_source,
                    "trading_date": frozen_trading_date,
                },
                error=f"{type(route_resolution_error).__name__}: {route_resolution_error}",
            )
        else:
            discovery_route = (
                effective_route
                if effective_route is not None
                else MarketQuoteRoute(
                    provider=chain_port.provider_name,
                    source=market_data_source(chain_port.provider_name),
                    status="ok",
                    opaque_binding={"host": fetch_host, "port": fetch_port},
                )
            )
            expiration_discovery = chain_port.discover_expirations(
                symbol,
                route=discovery_route,
                source=fetch_source,
                base_dir=base,
                expiration_max_wait_sec=expiration_max_wait_sec,
                expiration_window_sec=expiration_window_sec,
                expiration_max_calls=expiration_max_calls,
                trading_date=(frozen_trading_date or ""),
                **controls,
            )
        check_fetch_control(deadline, cancelled)
        if is_non_opend and effective_route is not None and isinstance(expiration_discovery.request_identity, Mapping):
            expected_rk = effective_route.neutral_route_key()
            existing_rk = str(expiration_discovery.request_identity.get("route_key") or "").strip()
            if existing_rk and existing_rk != expected_rk:
                expiration_discovery = _expiration_discovery_cache_failure(
                    symbol=symbol,
                    source=fetch_source,
                    host=fetch_host,
                    port=fetch_port,
                    trading_date=frozen_trading_date,
                    reason_code="expiration_discovery_route_key_mismatch",
                    error=f"expiration discovery route_key mismatch: {existing_rk!r} != {expected_rk!r}",
                )
            elif not existing_rk:
                expiration_discovery = replace(
                    expiration_discovery,
                    request_identity={
                        **dict(expiration_discovery.request_identity),
                        "route_key": expected_rk,
                    },
                )
        if (
            trading_date_resolution_error is not None
            and expiration_discovery.reason_code
            == "request_identity_invalid"
        ):
            expiration_discovery = replace(
                expiration_discovery,
                error=(
                    f"{type(trading_date_resolution_error).__name__}: "
                    f"{trading_date_resolution_error}"
                ),
            )
        if (
            expiration_discovery_cache is not None
            and discovery_cache_key is not None
            and _expiration_discovery_cache_identity_matches(
                cache_key=discovery_cache_key,
                result=expiration_discovery,
            )
        ):
            expiration_discovery_cache[discovery_cache_key] = (
                expiration_discovery
            )
    trading_date = _expiration_discovery_trading_date(
        expiration_discovery=expiration_discovery,
        symbol=symbol,
        has_ready_requirements=bool(ready_position_requirements),
        expected_trading_date=frozen_trading_date,
    )
    position_side_plans = _position_requirement_side_plans(
        ready_position_requirements,
        trading_date=trading_date,
        symbol=symbol,
        available_expirations=list(expiration_discovery.expirations),
    )
    available_expirations = list(expiration_discovery.expirations)

    side_plans: list[OptionSideFetchPlan] = []
    spot_observation_error: str | None = None
    if want_put:
        try:
            side_plans.append(
                _resolve_put_side_plan(
                    symbol=symbol,
                    sell_put_cfg=sell_put_cfg,
                    limit_expirations=limit_expirations,
                    available_expirations=available_expirations,
                    trading_date=trading_date,
                    spot_reference=spot_reference,
                )
            )
        except RuntimeError as exc:
            spot_observation_error = str(exc)
    if want_call:
        side_plans.append(
            _resolve_call_side_plan(
                symbol=symbol,
                sell_call_cfg=sell_call_cfg,
                limit_expirations=limit_expirations,
                available_expirations=available_expirations,
                trading_date=trading_date,
                spot_reference=spot_reference,
            )
        )
    if bool(wheel_call_cfg.get("enabled", False)):
        side_plans.append(
            _resolve_call_side_plan(
                symbol=symbol,
                sell_call_cfg=wheel_call_cfg,
                limit_expirations=limit_expirations,
                available_expirations=available_expirations,
                trading_date=trading_date,
                spot_reference=spot_reference,
                source_prefix="wheel.call",
                fallback_max_pct=0.0,
                unbounded_max=True,
            )
        )
    if bool(wheel_put_cfg.get("enabled", False)):
        try:
            side_plans.append(
                _resolve_put_side_plan(
                    symbol=symbol,
                    sell_put_cfg=wheel_put_cfg,
                    limit_expirations=limit_expirations,
                    available_expirations=available_expirations,
                    trading_date=trading_date,
                    spot_reference=spot_reference,
                    source_prefix="wheel.put",
                )
            )
        except RuntimeError as exc:
            spot_observation_error = str(exc)
    # A spot-clipped opening window can be empty even with valid config.
    # Keep its configured bounds as evidence, but give it no fetch demand.
    for index, plan in enumerate(side_plans):
        strike_window = plan.strike_window
        if (
            strike_window.min_strike is not None
            and strike_window.max_strike is not None
            and strike_window.min_strike > strike_window.max_strike
        ):
            source_prefix = strike_window.source.rsplit(".", 1)[0]
            config = {
                "sell_put": sell_put_cfg,
                "sell_call": sell_call_cfg,
                "wheel.put": wheel_put_cfg,
                "wheel.call": wheel_call_cfg,
            }[source_prefix]
            configured_min = _safe_float(config.get("min_strike"))
            configured_max = _safe_float(config.get("max_strike"))
            side_plans[index] = replace(
                plan,
                explicit_expirations=[],
                strike_window=StrikeWindowPlan(
                    min_strike=configured_min,
                    max_strike=configured_max,
                    base_min_strike=configured_min,
                    base_max_strike=configured_max,
                    source=f"{source_prefix}.no_feasible_strikes",
                ),
                planning_reason=f"{source_prefix} has no opening strikes at current spot",
            )
    side_plans.extend(position_side_plans)
    failed_planning_scopes: list[dict[str, Any]] = []
    discovery_failed = expiration_discovery.outcome in {"provider_error", "parse_error"}
    if discovery_failed:
        directory_plans = [plan for plan in side_plans
                           if plan.source_fields != ["close_advice.position_requirements"]]
        sources = _unique_preserve_order([
            *[source for plan in directory_plans for source in plan.source_fields],
            *(["position_advice.roll_scope"] if any(item.get("roll_scope") for item in ready_position_requirements) else []),
        ])
        failed_planning_scopes.append({
            "source_fields": sources or ["generic_compatibility_window"],
            "outcome": expiration_discovery.outcome,
            "reason_code": expiration_discovery.reason_code,
            "error": expiration_discovery.error,
            "request_identity": dict(expiration_discovery.request_identity),
            "side_plans": [plan.to_debug_dict() for plan in directory_plans],
        })
        # Exact held contracts have their own bound dates/strikes. Directory
        # failure blocks opening/roll enumeration, not these independent quotes.
        side_plans = [plan for plan in position_side_plans
                      if plan.source_fields == ["close_advice.position_requirements"]]
    side_plans = _merge_same_side_plans(side_plans)
    projected_expirations = _unique_preserve_order(
        [
            expiration
            for side_plan in side_plans
            for expiration in side_plan.explicit_expirations
        ]
    )
    if not side_plans and expiration_discovery.outcome == "success_rows":
        projected_expirations = list(expiration_discovery.expirations)
    if expiration_discovery.outcome == "success_empty":
        projection_outcome: FetchPlanOutcome = "success_empty"
    elif discovery_failed:
        projection_outcome = "success_rows" if side_plans and trading_date is not None else expiration_discovery.outcome
    elif spot_observation_error is not None:
        projection_outcome = "provider_error"
    elif side_plans and not projected_expirations:
        projection_outcome = (
            "success_empty"
            if all(
                all(source.endswith(".no_feasible_strikes") for source in plan.strike_window.source.split("+"))
                for plan in side_plans
            )
            else "projection_empty"
        )
    else:
        projection_outcome = "success_rows"
    directory_requires_rv = bool(
        (want_put and sell_put_semantics.scan_requires_rv)
        or (want_call and sell_call_semantics.scan_requires_rv)
        or bool(wheel_call_cfg.get("requires_realized_volatility", False))
        or bool(wheel_put_cfg.get("requires_realized_volatility", False))
    )
    exact_requires_rv = any(
        bool(item.get("requires_realized_volatility")) for item in ready_position_requirements
    )
    require_realized_volatility = directory_requires_rv or exact_requires_rv
    if discovery_failed:
        failed_planning_scopes[0]["require_realized_volatility"] = directory_requires_rv
        require_realized_volatility = exact_requires_rv
    check_fetch_control(deadline, cancelled)
    plan_route_key: str | None = (
        effective_route.neutral_route_key()
        if is_non_opend and effective_route is not None
        else None
    )
    if is_non_opend:
        effective_host = ""
        effective_port = 0
    else:
        effective_host = fetch_host
        effective_port = fetch_port
    return RequiredDataFetchPlanBundle(
        symbol=symbol,
        spot_reference=spot_reference,
        underlier_observation=underlier_observation,
        side_plans=side_plans,
        merged_specs=_merge_side_plans(
            symbol=symbol,
            limit_expirations=limit_expirations,
            host=effective_host,
            port=effective_port,
            side_plans=(
                side_plans if projection_outcome == "success_rows" else []
            ),
            trading_date=trading_date,
            include_realized_volatility=require_realized_volatility,
            route_key=plan_route_key,
        ),
        expiration_discovery_complete=expiration_discovery.complete,
        expiration_discovery_error=expiration_discovery.error,
        expiration_discovery=expiration_discovery,
        projection_outcome=projection_outcome,
        projected_expirations=projected_expirations,
        require_realized_volatility=require_realized_volatility,
        spot_observation_complete=spot_observation_complete,
        spot_observation_error=spot_observation_error,
        failed_planning_scopes=failed_planning_scopes,
        route_key=plan_route_key,
        route=effective_route,
    )
