"""Single business-side admission, port factory, and explicit adapter assembly root.

All business modules obtain narrow ``src.ports`` protocols and explicitly bridged
provider operations through this module. Zero vendor adapter classes and zero
vendor SDKs are defined or imported at module import time. Missing online
capabilities fail closed by propagating ``PluginUnavailableError`` before any
online portfolio cache read or network access.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
import threading
from typing import Any

from src.application.account_config import (
    ACCOUNT_TYPE_FUTU,
    ACCOUNT_TYPE_LONGBRIDGE,
    build_account_portfolio_source_plan,
    resolve_account_type,
)
from src.application.plugin_runtime import PluginUnavailableError, require_plugin
from src.ports.broker_portfolio import BrokerPortfolioPort
from src.ports.broker_trade import BrokerTradeHistoryPort, BrokerTradePushPort
from src.ports.errors import (
    PortCapabilityUnavailableError,
    PortError,
    PortErrorCode,
    PortRouteUnavailableError,
)
from src.ports.market_quote import MarketQuotePort, MarketQuoteRoute, MarketQuoteSession
from src.ports.option_chain import (
    OptionChainPort,
    OptionChainQuery,
    OptionChainResult,
    OptionExpirationDiscovery,
    SymbolOptionChainRequest,
)


class _LazyOpenDOptionChainProxy:
    """Lazy OptionChainPort proxy resolving built-in market-opend only on live method calls."""

    provider_name = "opend"

    def _adapter(self) -> OptionChainPort:
        plugin = require_plugin("market-opend")
        return plugin.OpenDOptionChainAdapter(plugin.OpenDMarketDataProvider())

    def discover_expirations(
        self,
        symbol: str,
        *,
        route: MarketQuoteRoute | None = None,
        **options: Any,
    ) -> OptionExpirationDiscovery:
        return self._adapter().discover_expirations(symbol, route=route, **options)

    def fetch_option_chains(
        self,
        query: OptionChainQuery,
        *,
        session: MarketQuoteSession | None = None,
        **options: Any,
    ) -> OptionChainResult:
        return self._adapter().fetch_option_chains(query, session=session, **options)

    def fetch_symbol_chain(
        self,
        request: SymbolOptionChainRequest,
        **options: Any,
    ) -> Mapping[str, Any]:
        return self._adapter().fetch_symbol_chain(request, **options)


class _RegisteredMarketProviderEntry:
    """Registry entry binding independent quote and option-chain port factories."""

    def __init__(
        self,
        name: str,
        *,
        quote_factory: Callable[[], MarketQuotePort],
        chain_factory: Callable[[], OptionChainPort],
        require_quote_fn: Callable[[], MarketQuotePort] | None = None,
        require_chain_fn: Callable[[], OptionChainPort] | None = None,
    ) -> None:
        self.name = name
        self.quote_factory = quote_factory
        self.chain_factory = chain_factory
        self.require_quote_fn = require_quote_fn
        self.require_chain_fn = require_chain_fn


def _resolve_opend_quote_port() -> MarketQuotePort:
    from src.adapters.futu.market_quote_port import OpenDMarketQuoteAdapter

    return OpenDMarketQuoteAdapter()


def _resolve_opend_chain_port() -> OptionChainPort:
    return _LazyOpenDOptionChainProxy()


def _require_opend_quote_port() -> MarketQuotePort:
    plugin = require_plugin("market-opend")
    return plugin.OpenDMarketQuoteAdapter(plugin.OpenDMarketDataProvider())


def _require_opend_chain_port() -> OptionChainPort:
    plugin = require_plugin("market-opend")
    return plugin.OpenDOptionChainAdapter(plugin.OpenDMarketDataProvider())


_REGISTERED_MARKET_PROVIDERS: dict[str, _RegisteredMarketProviderEntry] = {
    "opend": _RegisteredMarketProviderEntry(
        "opend",
        quote_factory=_resolve_opend_quote_port,
        chain_factory=_resolve_opend_chain_port,
        require_quote_fn=_require_opend_quote_port,
        require_chain_fn=_require_opend_chain_port,
    ),
}


@contextmanager
def override_market_provider_for_test(
    name: str,
    *,
    quote_port: MarketQuotePort,
    option_chain_port: OptionChainPort | None = None,
) -> Iterator[None]:
    """Scoped test injection hook for non-OpenD or fake market providers."""
    normalized = str(name or "").strip()
    if not normalized:
        raise ValueError("provider name must be non-empty")
    had_prev = normalized in _REGISTERED_MARKET_PROVIDERS
    prev = _REGISTERED_MARKET_PROVIDERS.get(normalized)

    def _missing_chain() -> OptionChainPort:
        raise PortCapabilityUnavailableError(
            f"option chain capability unsupported for provider={normalized}",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=normalized,
        )

    chain_hook: Callable[[], OptionChainPort] = (
        (lambda: option_chain_port) if option_chain_port is not None else _missing_chain
    )
    entry = _RegisteredMarketProviderEntry(
        normalized,
        quote_factory=lambda: quote_port,
        chain_factory=chain_hook,
        require_quote_fn=lambda: quote_port,
        require_chain_fn=chain_hook,
    )
    _REGISTERED_MARKET_PROVIDERS[normalized] = entry
    try:
        yield
    finally:
        if had_prev and prev is not None:
            _REGISTERED_MARKET_PROVIDERS[normalized] = prev
        else:
            _REGISTERED_MARKET_PROVIDERS.pop(normalized, None)


def resolve_market_data_provider_name(config: Mapping[str, Any] | None = None) -> str:
    section = (config or {}).get("market_data", {})
    if not isinstance(section, Mapping):
        raise ValueError("market_data must be an object")
    name = section.get("provider", "opend")
    if not isinstance(name, str) or name not in _REGISTERED_MARKET_PROVIDERS:
        raise ValueError(f"unsupported market_data.provider: {name!r}")
    return name


def market_data_source(provider: str = "opend", legacy_source: str = "opend") -> str:
    """Keep historical OpenD source aliases; non-OpenD providers own their real source."""
    name = resolve_market_data_provider_name({"market_data": {"provider": provider}})
    return legacy_source if name == "opend" else name


def resolve_market_quote_port(
    config: Mapping[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> MarketQuotePort:
    name = (
        resolve_market_data_provider_name({"market_data": {"provider": provider}})
        if provider is not None
        else resolve_market_data_provider_name(config)
    )
    return _REGISTERED_MARKET_PROVIDERS[name].quote_factory()


def project_market_quote_route_offline(
    config: Mapping[str, Any],
    *,
    market: str | None = None,
    symbol: str | None = None,
    config_key: str | None = None,
) -> MarketQuoteRoute:
    """Pure offline config projection for market quote route; never loads market-opend plugin."""
    name = resolve_market_data_provider_name(config)
    if name == "opend":
        from src.adapters.futu.market_quote_port import _wrap_opend_route
        from src.adapters.futu.quote_routing import resolve_futu_quote_route

        kwargs: dict[str, Any] = {}
        if market is not None:
            kwargs["market"] = market
        if symbol is not None:
            kwargs["symbol"] = symbol
        if config_key is not None:
            kwargs["config_key"] = config_key
        raw = resolve_futu_quote_route(config, **kwargs)
        return _wrap_opend_route(raw, provider="opend", source="opend")
    quote_port = resolve_market_quote_port(config)
    return quote_port.resolve_route(config, market=market, symbol=symbol, config_key=config_key)


def inspect_market_quote_route_offline(
    config: Mapping[str, Any],
    *,
    market: str | None = None,
    symbol: str | None = None,
    config_key: str | None = None,
) -> Any:
    """Offline route inspection returning detailed route members/errors for diagnostics."""
    from src.adapters.futu.quote_routing import resolve_futu_quote_route

    kwargs: dict[str, Any] = {}
    if market is not None:
        kwargs["market"] = market
    if symbol is not None:
        kwargs["symbol"] = symbol
    if config_key is not None:
        kwargs["config_key"] = config_key
    return resolve_futu_quote_route(config, **kwargs)


def require_market_quote_port(
    config: Mapping[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> MarketQuotePort:
    """Admit live market-quote capability (triggers plugin admission for built-in providers)."""
    name = (
        resolve_market_data_provider_name({"market_data": {"provider": provider}})
        if provider is not None
        else resolve_market_data_provider_name(config)
    )
    entry = _REGISTERED_MARKET_PROVIDERS[name]
    if entry.require_quote_fn is not None:
        return entry.require_quote_fn()
    return entry.quote_factory()


def resolve_option_chain_port(
    config: Mapping[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> OptionChainPort:
    name = (
        resolve_market_data_provider_name({"market_data": {"provider": provider}})
        if provider is not None
        else resolve_market_data_provider_name(config)
    )
    return _REGISTERED_MARKET_PROVIDERS[name].chain_factory()


def require_option_chain_port(
    config: Mapping[str, Any] | None = None,
    *,
    provider: str | None = None,
) -> OptionChainPort:
    """Admit live option-chain capability (triggers plugin admission for built-in providers)."""
    name = (
        resolve_market_data_provider_name({"market_data": {"provider": provider}})
        if provider is not None
        else resolve_market_data_provider_name(config)
    )
    entry = _REGISTERED_MARKET_PROVIDERS[name]
    if entry.require_chain_fn is not None:
        return entry.require_chain_fn()
    return entry.chain_factory()


@contextmanager
def own_provider_worker_scope(
    *,
    provider: str | None = None,
    config: Mapping[str, Any] | None = None,
    deadline: float | None = None,
) -> Iterator[None]:
    """Own SDK worker-thread lifecycle cleanly without leaking vendor gateway imports."""
    name = provider if provider is not None else resolve_market_data_provider_name(config)
    if name in ("opend", "futu"):
        from src.adapters.futu.gateway import own_futu_sdk_in_current_worker

        own_futu_sdk_in_current_worker(deadline=deadline)
        yield
        return
    with nullcontext():
        yield


class ProviderQuoteSessionPool:
    """Neutral lifecycle handle for pooled market-data quote sessions."""

    def __init__(self, *, provider: str = "opend", **pool_kwargs: Any) -> None:
        self.provider = provider
        self.supports_batched_chain_window = provider == "opend"
        self._pool: Any = None
        self._lock = threading.Lock()
        self._non_opend_by_thread: dict[int, dict[tuple[Any, ...], Any]] = {}
        self._non_opend_sessions: list[Any] = []
        self._closed_session_ids: set[int] = set()
        if provider == "opend":
            from src.adapters.futu.gateway_pool import ThreadLocalFutuGatewayPool

            self._pool = ThreadLocalFutuGatewayPool(**pool_kwargs)

    def open_session(
        self,
        quote_port: MarketQuotePort,
        route: MarketQuoteRoute | None = None,
        *,
        chain_cache: bool = True,
        **controls: Any,
    ) -> Any:
        if self.provider == "opend":
            return quote_port.open_session(route, pool=self, chain_cache=chain_cache, **controls)
        route_key = (
            route.isolation_key()
            if isinstance(route, MarketQuoteRoute)
            else (self.provider, "default")
        )
        tid = threading.get_ident()
        with self._lock:
            existing = self._non_opend_by_thread.get(tid, {}).get(route_key)
            if existing is not None and id(existing) not in self._closed_session_ids:
                return existing
        session = quote_port.open_session(route, chain_cache=chain_cache, **controls)
        with self._lock:
            self._non_opend_by_thread.setdefault(tid, {})[route_key] = session
            self._non_opend_sessions.append(session)
        return session

    def get_gateway(self, **kwargs: Any) -> Any:
        if self._pool is None:
            return None
        return self._pool.get_gateway(**kwargs)

    def mark_success(self) -> None:
        if self._pool is not None:
            self._pool.mark_success()

    def mark_failure(self, failure: Any, *, close_after: int | None = None) -> None:
        if self._pool is not None:
            if close_after is None:
                self._pool.mark_failure(failure)
            else:
                self._pool.mark_failure(failure, close_after=close_after)

    def _close_sessions(self, sessions: list[Any]) -> None:
        for session in sessions:
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def close_current_thread(self) -> None:
        if self._pool is not None:
            self._pool.close_current_thread()
        tid = threading.get_ident()
        to_close: list[Any] = []
        with self._lock:
            thread_map = self._non_opend_by_thread.pop(tid, None) or {}
            closing_ids: set[int] = set()
            for session in thread_map.values():
                sid = id(session)
                if sid not in self._closed_session_ids:
                    self._closed_session_ids.add(sid)
                    closing_ids.add(sid)
                    to_close.append(session)
            if closing_ids:
                self._non_opend_sessions = [
                    s for s in self._non_opend_sessions if id(s) not in closing_ids
                ]
        self._close_sessions(to_close)

    def close_registered(self) -> None:
        if self._pool is not None:
            self._pool.close_registered()
        to_close: list[Any] = []
        with self._lock:
            candidates = list(self._non_opend_sessions)
            for thread_map in self._non_opend_by_thread.values():
                candidates.extend(thread_map.values())
            self._non_opend_by_thread.clear()
            self._non_opend_sessions.clear()
            for session in candidates:
                sid = id(session)
                if sid not in self._closed_session_ids:
                    self._closed_session_ids.add(sid)
                    to_close.append(session)
        self._close_sessions(to_close)

    @contextmanager
    def bind_expiration_opener(self) -> Iterator[Callable[..., Any] | None]:
        if self.provider != "opend" or self._pool is None:
            yield None
            return
        from src.adapters.futu.symbol_chain_fetching import _use_pooled_expiration_gateway

        quote_port = resolve_market_quote_port(provider=self.provider)

        def _opener(**kwargs: Any) -> Any:
            host = kwargs.pop("host", None)
            port = kwargs.pop("port", None)
            route = (
                MarketQuoteRoute(
                    provider=self.provider,
                    source=quote_port.source_name(),
                    status="ok",
                    opaque_binding={"host": host, "port": port},
                )
                if host is not None or port is not None
                else None
            )
            return quote_port.open_session(route, pool=self, **kwargs)

        _opener.mark_success = self.mark_success  # type: ignore[attr-defined]
        _opener.mark_failure = self.mark_failure  # type: ignore[attr-defined]
        with _use_pooled_expiration_gateway(_opener):
            yield _opener

    def new_rv_facts(self) -> Any:
        if self.provider != "opend":
            return None
        plugin = require_plugin("market-opend").OpenDMarketDataProvider()
        return plugin.new_prefetch_rv_facts()

    @contextmanager
    def bind_rv_facts(self, rv_facts: Any | None = None) -> Iterator[None]:
        if self.provider != "opend":
            yield
            return
        plugin = require_plugin("market-opend").OpenDMarketDataProvider()
        with plugin.bind_prefetch_rv_facts(rv_facts):
            yield

    def close_all(self) -> None:
        if self._pool is not None and not callable(getattr(self._pool, "close_registered", None)):
            close_fn = getattr(self._pool, "close_all", None)
            if callable(close_fn):
                close_fn()
        self.close_registered()

    def __enter__(self) -> ProviderQuoteSessionPool:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close_all()


def new_option_query_cache(*, provider: str = "opend") -> Any:
    if provider == "opend":
        from src.adapters.futu.option_chain_fetching import QueryFetchCache

        return QueryFetchCache()
    from src.ports.option_chain import OptionQueryCache

    return OptionQueryCache()


def unavailable_underlier_observation(
    *,
    code: str,
    market: str,
    fetch_diagnostics: list[dict[str, Any]],
) -> Any:
    from src.adapters.futu.market_snapshot_fetching import OpenDUnderlierObservation
    from src.application.opening_quote_evidence import normalize_underlier_observation

    observation = normalize_underlier_observation(
        code=code,
        market=market,
        snapshot_row=None,
        market_state_row=None,
    )
    return OpenDUnderlierObservation(
        **observation.to_dict(),
        fetch_diagnostics=[
            {**item, "symbol": code}
            for item in fetch_diagnostics
            if item.get("symbol", code) == code
        ],
    )


def open_quote_session_pool(
    *,
    config: Mapping[str, Any] | None = None,
    provider: str | None = None,
    **pool_kwargs: Any,
) -> ProviderQuoteSessionPool:
    name = (
        resolve_market_data_provider_name({"market_data": {"provider": provider}})
        if provider is not None
        else resolve_market_data_provider_name(config)
    )
    return ProviderQuoteSessionPool(provider=name, **pool_kwargs)


def classify_market_error(
    exc_or_code: Any,
    *,
    provider: str = "opend",
) -> str:
    if provider == "opend":
        from src.adapters.futu.retcodes import classify_opend_error

        return classify_opend_error(exc_or_code).value
    if isinstance(exc_or_code, PortError):
        return exc_or_code.code.value
    return PortErrorCode.PROVIDER_ERROR.value


def is_market_rate_limit_error(
    candidate: Any,
    *,
    provider: str = "opend",
) -> bool:
    if provider == "opend":
        from src.adapters.futu.retcodes import classify_opend_error

        return bool(classify_opend_error(candidate).is_rate_limit)
    if isinstance(candidate, PortError):
        return candidate.code == PortErrorCode.RATE_LIMITED
    return False


def fetch_symbol_with_provider(
    *args: Any,
    market_data_provider: str = "opend",
    **kwargs: Any,
) -> Any:
    """Orchestrate single-symbol option fetch via the admitted OptionChainPort."""
    chain_port = resolve_option_chain_port(provider=market_data_provider)
    if str(market_data_provider or "opend").strip().lower() != "opend":
        symbol = str(kwargs.get("symbol") or (args[0] if args else ""))
        out_csv = kwargs.get("out_csv") or (args[1] if len(args) > 1 else None)
        payload = dict(kwargs)
        incoming_route = payload.pop("route", None)
        payload["symbol"] = symbol
        if out_csv is not None:
            payload["out_csv"] = out_csv
        payload["market_data_provider"] = market_data_provider
        if isinstance(incoming_route, MarketQuoteRoute):
            route = incoming_route
        else:
            quote_port = resolve_market_quote_port(provider=market_data_provider)
            route = quote_port.resolve_route(
                {
                    "market_data": {"provider": market_data_provider},
                    "symbols": [{"symbol": symbol}],
                },
                symbol=symbol,
            )
        if not route.ok:
            raise PortRouteUnavailableError(
                f"market quote route unavailable for {symbol!r}: "
                f"status={route.status} errors={list(route.errors)}",
                provider=chain_port.provider_name,
            )
        neutral = SymbolOptionChainRequest(
            symbol=symbol,
            out_csv=Path(out_csv) if out_csv is not None else None,
            market_data_provider=market_data_provider,
            route=route,
            payload=payload,
        )
        return chain_port.fetch_symbol_chain(neutral)
    kwargs.pop("route", None)
    build_and_fetch = require_plugin("market-opend").OpenDMarketDataProvider().fetch_symbol

    def _fetch_request(req: Any, **req_kwargs: Any) -> Mapping[str, Any]:
        if isinstance(req, SymbolOptionChainRequest):
            return chain_port.fetch_symbol_chain(req, **req_kwargs)
        payload = {
            k: getattr(req, k)
            for k in getattr(req, "__dataclass_fields__", {})
        }
        route = MarketQuoteRoute(
            provider=chain_port.provider_name,
            source=market_data_source(chain_port.provider_name),
            status="ok",
            opaque_binding={
                "host": payload.get("host", "127.0.0.1"),
                "port": payload.get("port", 11111),
            },
        )
        neutral = SymbolOptionChainRequest(
            symbol=str(payload.get("symbol") or ""),
            out_csv=Path(payload["out_csv"]) if payload.get("out_csv") is not None else None,
            market_data_provider=str(payload.get("market_data_provider") or market_data_provider),
            route=route,
            payload=payload,
        )
        return chain_port.fetch_symbol_chain(neutral, **req_kwargs)

    return build_and_fetch(
        *args,
        market_data_provider=market_data_provider,
        fetch_symbol_request_fn=_fetch_request,
        **kwargs,
    )


def retry_quote_call(
    *args: Any,
    provider: str = "opend",
    **kwargs: Any,
) -> Any:
    if provider == "opend":
        from src.adapters.futu.gateway import retry_futu_gateway_call

        if len(args) == 1 and callable(args[0]):
            return retry_futu_gateway_call("quote_call", args[0], **kwargs)
        return retry_futu_gateway_call(*args, **kwargs)
    for item in reversed(args):
        if callable(item):
            return item()
    raise TypeError("retry_quote_call requires a callable")


def rate_limited_market_call(
    *,
    base_dir: Path | None,
    endpoint: str,
    call: Callable[[], Any],
    provider: str = "opend",
    **kwargs: Any,
) -> Any:
    if provider == "opend" and base_dir is not None:
        from src.adapters.futu.call_coordinator import rate_limited_opend_call

        return rate_limited_opend_call(
            base_dir=base_dir,
            endpoint=endpoint,
            call=call,
            **kwargs,
        )
    return call()


# ---------------------------------------------------------------------------
# Broker portfolio, trade-history, and trade-push port factories
# ---------------------------------------------------------------------------


def require_broker_portfolio_port(
    config: Mapping[str, Any],
    *,
    account: str | None,
    futu_provider: Callable[..., dict[str, Any]] | None = None,
    broker_id: str | None = None,
    gateway: Any | None = None,
    route_binding: Mapping[str, Any] | None = None,
    eager_ready_account_ids: Sequence[str] | None = None,
    eager_ready_environment: str | None = None,
    eager_ready_route: Mapping[str, Any] | None = None,
    eager_ready_deadline: float | None = None,
    eager_ready_cancelled: Callable[[], bool] | None = None,
) -> BrokerPortfolioPort:
    """Admit broker portfolio capability and return a narrow BrokerPortfolioPort."""
    cfg = dict(config) if isinstance(config, Mapping) else {}
    provider = (
        str(broker_id).strip().lower()
        if broker_id is not None
        else build_account_portfolio_source_plan(cfg, account=account).primary_source
    )
    if provider == ACCOUNT_TYPE_FUTU:
        plugin = require_plugin("broker-futu")
        return plugin.create_broker_portfolio_port(
            plugin=plugin,
            config=cfg,
            account=account,
            futu_provider=futu_provider,
            gateway=gateway,
            route_binding=route_binding,
            eager_ready_account_ids=eager_ready_account_ids,
            eager_ready_environment=eager_ready_environment,
            eager_ready_route=eager_ready_route,
            eager_ready_deadline=eager_ready_deadline,
            eager_ready_cancelled=eager_ready_cancelled,
        )
    if provider == ACCOUNT_TYPE_LONGBRIDGE:
        plugin = require_plugin("broker-longbridge")
        return plugin.create_broker_portfolio_port(plugin=plugin)
    raise ValueError(f"unsupported broker portfolio provider: {provider}")


def _resolve_trade_broker_id(
    config: Mapping[str, Any] | None,
    *,
    account: str | None = None,
    broker_id: str | None = None,
) -> str:
    if broker_id is not None and str(broker_id).strip():
        return str(broker_id).strip().lower()
    if isinstance(config, Mapping) and account:
        return resolve_account_type(dict(config), account=account)
    return ACCOUNT_TYPE_FUTU


def open_broker_trade_history_port(
    config: Mapping[str, Any] | None = None,
    *,
    account: str | None = None,
    broker_id: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    history_client: Any | None = None,
    receipt_gateway: Any | None = None,
    eager_receipt_gateway: bool = False,
) -> BrokerTradeHistoryPort:
    """Admit broker trade-history capability and return a narrow BrokerTradeHistoryPort."""
    resolved_broker = _resolve_trade_broker_id(config, account=account, broker_id=broker_id)
    if resolved_broker == ACCOUNT_TYPE_LONGBRIDGE:
        raise PortCapabilityUnavailableError(
            "longbridge does not support broker trade history queries",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )
    if resolved_broker != ACCOUNT_TYPE_FUTU:
        raise ValueError(f"unsupported broker trade history provider: {resolved_broker}")
    plugin = require_plugin("broker-futu")
    return plugin.create_broker_trade_history_port(
        plugin=plugin,
        config=config,
        account=account,
        route_binding=route_binding,
        history_client=history_client,
        receipt_gateway=receipt_gateway,
        eager_receipt_gateway=eager_receipt_gateway,
    )


def open_broker_settlement_ports(
    config: Mapping[str, Any] | None = None,
    *,
    account: str | None = None,
    broker_id: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    eager_receipt_gateway: bool = True,
) -> tuple[BrokerTradeHistoryPort, BrokerPortfolioPort]:
    """Open coordinated settlement history + portfolio ports sharing one internal broker gateway."""
    resolved_broker = _resolve_trade_broker_id(config, account=account, broker_id=broker_id)
    if resolved_broker == ACCOUNT_TYPE_LONGBRIDGE:
        raise PortCapabilityUnavailableError(
            "longbridge does not support settlement observation ports",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )
    if resolved_broker != ACCOUNT_TYPE_FUTU:
        raise ValueError(f"unsupported broker settlement provider: {resolved_broker}")
    plugin = require_plugin("broker-futu")
    return plugin.create_broker_settlement_ports(
        plugin=plugin,
        config=config,
        account=account,
        route_binding=route_binding,
        eager_receipt_gateway=eager_receipt_gateway,
    )


def open_broker_trade_push_port(
    config: Mapping[str, Any] | None = None,
    *,
    account: str | None = None,
    broker_id: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    on_deal: Callable[[dict[str, Any]], None],
    on_order_hint: Callable[[dict[str, str]], None] | None = None,
    listener: Any | None = None,
) -> BrokerTradePushPort:
    """Admit broker live trade-push capability and return a narrow BrokerTradePushPort."""
    resolved_broker = _resolve_trade_broker_id(config, account=account, broker_id=broker_id)
    if resolved_broker == ACCOUNT_TYPE_LONGBRIDGE:
        raise PortCapabilityUnavailableError(
            "longbridge does not support live broker trade push",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )
    if resolved_broker != ACCOUNT_TYPE_FUTU:
        raise ValueError(f"unsupported broker trade push provider: {resolved_broker}")
    plugin = require_plugin("broker-futu")
    return plugin.create_broker_trade_push_port(
        config=config,
        account=account,
        route_binding=route_binding,
        on_deal=on_deal,
        on_order_hint=on_order_hint,
        listener=listener,
    )


# ---------------------------------------------------------------------------
# Explicit operational / diagnostics assembly bridges (single core->adapters root)
# ---------------------------------------------------------------------------


def probe_broker_readiness(**kwargs: Any) -> Any:
    """Open a readiness-verified Futu broker gateway via the admitted broker-futu capability."""
    plugin = require_plugin("broker-futu")
    return plugin.build_ready_broker_gateway(**kwargs)


def get_broker_account_metadata(
    *,
    host: str,
    port: int,
    expected_account_id: str,
    trd_env: str,
    expected_market: str,
) -> dict[str, Any]:
    """Query broker account metadata through the OpenD gateway adapter and close cleanly."""
    from src.adapters.futu.gateway import build_futu_gateway

    gateway = build_futu_gateway(
        host=str(host or "127.0.0.1"),
        port=int(port or 11111),
        is_option_chain_cache_enabled=False,
    )
    try:
        return dict(
            gateway.get_account_metadata(
                expected_account_id=expected_account_id,
                trd_env=trd_env,
                expected_market=expected_market,
            )
        )
    finally:
        gateway.close()


def inspect_market_earnings_calendar_capability() -> dict[str, Any]:
    from src.adapters.futu.gateway import inspect_futu_sdk_earnings_calendar_capability

    return inspect_futu_sdk_earnings_calendar_capability()


def run_provider_doctor_checks(**kwargs: Any) -> dict[str, Any]:
    from src.adapters.futu.doctor import run_futu_doctor_checks

    return run_futu_doctor_checks(**kwargs)


def discover_broker_account_candidates(**kwargs: Any) -> dict[str, Any]:
    from src.adapters.futu.doctor import discover_account_candidates

    return discover_account_candidates(**kwargs)


def build_provider_routing_audit(**kwargs: Any) -> dict[str, Any]:
    from src.adapters.futu.routing_audit import build_futu_routing_audit

    return build_futu_routing_audit(**kwargs)


def run_market_watchdog(**kwargs: Any) -> Any:
    from src.adapters.futu.watchdog import run_opend_watchdog

    return run_opend_watchdog(**kwargs)


def build_market_watchdog_command(
    *,
    python_executable: str | Path,
    host: str,
    port: int,
    required_capability: str = "both",
    retry_enabled: bool = False,
    retry_interval_sec: float | None = None,
    retry_timeout_sec: float | None = None,
    success_threshold: int | None = None,
    ensure: bool = False,
    expected_account_ids: Sequence[str] | None = None,
    trd_env: str = "REAL",
    module: str = "src.adapters.futu.watchdog",
) -> list[str]:
    cmd = [
        str(python_executable),
        "-m",
        str(module),
        "--json",
        "--host",
        str(host),
        "--port",
        str(port),
        "--required-capability",
        str(required_capability),
    ]
    if retry_interval_sec is not None:
        cmd.extend(["--retry-interval-sec", str(retry_interval_sec)])
    if retry_timeout_sec is not None:
        cmd.extend(["--retry-timeout-sec", str(retry_timeout_sec)])
    if success_threshold is not None:
        cmd.extend(["--success-threshold", str(success_threshold)])
    if ensure:
        cmd.append("--ensure")
    if retry_enabled:
        cmd.append("--retry-enabled")
    if required_capability == "broker":
        cmd.extend(["--trd-env", str(trd_env)])
        for account_id in expected_account_ids or ():
            cmd.extend(["--expected-account-id", str(account_id)])
    return cmd


def is_non_retryable_market_watchdog_payload(payload: Mapping[str, Any] | None) -> bool:
    from src.adapters.futu.watchdog import is_non_retryable_opend_watchdog_payload

    return is_non_retryable_opend_watchdog_payload(payload)


def build_market_symbol_fetch_command(
    *,
    python_executable: str | Path,
    args: Sequence[str],
) -> list[str]:
    return [
        str(python_executable),
        "-m",
        "src.adapters.futu.symbol_fetching_cli",
        *[str(a) for a in args],
    ]


def build_market_broker_probe_owners(
    base_cfg: Mapping[str, Any],
    accounts: Iterable[Any],
    *,
    require_installed_plugin: bool = True,
) -> dict[tuple[str, int, str, tuple[str, ...], str], list[str]]:
    from src.adapters.futu.watchdog_ops import build_opend_broker_probe_owners

    return build_opend_broker_probe_owners(
        base_cfg,
        accounts,
        require_installed_plugin=require_installed_plugin,
    )


def resolve_required_market_probes(
    base_cfg: Mapping[str, Any],
    accounts: Iterable[Any],
    *,
    quote_provider_name: str,
    resolve_watchlist_config: Callable[[Any], Iterable[Any]],
    is_futu_fetch_source: Callable[[Any], bool],
    require_installed_broker_plugin: bool = True,
) -> list[tuple[str, int, str, tuple[str, ...], str]]:
    from src.adapters.futu.watchdog_ops import resolve_required_opend_probes

    return resolve_required_opend_probes(
        base_cfg,
        accounts,
        quote_provider_name=quote_provider_name,
        resolve_watchlist_config=resolve_watchlist_config,
        is_futu_fetch_source=is_futu_fetch_source,
        require_installed_broker_plugin=require_installed_broker_plugin,
    )


def market_probe_scope_id(
    *,
    capability: str,
    host: str,
    port: int,
    account_ids: tuple[str, ...] | list[str] = (),
    trd_env: str = "REAL",
) -> str:
    from src.adapters.futu.watchdog_ops import opend_probe_scope_id

    return opend_probe_scope_id(
        capability=capability,
        host=host,
        port=port,
        account_ids=account_ids,
        trd_env=trd_env,
    )


def classify_market_alert_family(error_code: str) -> str:
    from src.adapters.futu.watchdog_ops import classify_opend_alert_family

    return classify_opend_alert_family(error_code)


def market_error_remediation_hint(error_code: str) -> str:
    from src.adapters.futu.watchdog_ops import opend_error_remediation_hint

    return opend_error_remediation_hint(error_code)


def is_market_skip_consecutive_gate_code(error_code: str) -> bool:
    from src.adapters.futu.watchdog_ops import is_opend_skip_consecutive_gate_code

    return is_opend_skip_consecutive_gate_code(error_code)


def classify_market_watchdog_exception(exc: BaseException) -> str:
    from src.adapters.futu.watchdog_ops import classify_opend_watchdog_exception

    return classify_opend_watchdog_exception(exc)


__all__ = [
    "PluginUnavailableError",
    "ProviderQuoteSessionPool",
    "build_market_broker_probe_owners",
    "build_market_symbol_fetch_command",
    "build_market_watchdog_command",
    "build_provider_routing_audit",
    "classify_market_alert_family",
    "classify_market_error",
    "classify_market_watchdog_exception",
    "discover_broker_account_candidates",
    "fetch_symbol_with_provider",
    "get_broker_account_metadata",
    "inspect_market_earnings_calendar_capability",
    "inspect_market_quote_route_offline",
    "is_market_rate_limit_error",
    "is_market_skip_consecutive_gate_code",
    "is_non_retryable_market_watchdog_payload",
    "market_data_source",
    "market_error_remediation_hint",
    "market_probe_scope_id",
    "new_option_query_cache",
    "open_broker_settlement_ports",
    "open_broker_trade_history_port",
    "open_broker_trade_push_port",
    "open_quote_session_pool",
    "override_market_provider_for_test",
    "own_provider_worker_scope",
    "probe_broker_readiness",
    "project_market_quote_route_offline",
    "rate_limited_market_call",
    "require_broker_portfolio_port",
    "require_market_quote_port",
    "require_option_chain_port",
    "resolve_market_data_provider_name",
    "resolve_market_quote_port",
    "resolve_option_chain_port",
    "resolve_required_market_probes",
    "retry_quote_call",
    "run_market_watchdog",
    "run_provider_doctor_checks",
    "unavailable_underlier_observation",
]
