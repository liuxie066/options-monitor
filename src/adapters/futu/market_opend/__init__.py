"""Built-in OpenD market-data capability; account access belongs to broker plugins."""
from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from src.adapters.futu.market_quote_port import (
    OpenDMarketQuoteAdapter,
    OpenDMarketQuoteSession,
    _extract_gateway,
    _extract_host_port,
)
from src.application.plugin_runtime import require_plugin
from src.ports.market_quote import MarketQuoteRoute, MarketQuoteSession
from src.ports.option_chain import (
    OptionChainQuery,
    OptionChainResult,
    OptionExpirationDiscovery,
    SymbolOptionChainRequest,
)


class OpenDMarketDataProvider:
    name = "opend"

    def resolve_quote_route(self, config, **kwargs):
        from src.adapters.futu.quote_routing import resolve_futu_quote_route
        return resolve_futu_quote_route(config, **kwargs)

    def open_quote_gateway(self, **kwargs):
        from src.adapters.futu.gateway import build_ready_futu_quote_gateway
        return build_ready_futu_quote_gateway(**kwargs)

    def get_pooled_quote_gateway(self, pool, **kwargs):
        return pool.get_gateway(**kwargs)

    def fetch_symbol_request(self, request, **kwargs):
        from src.adapters.futu.symbol_fetching import fetch_symbol_request
        return fetch_symbol_request(request, **kwargs)

    def build_fetch_symbol_request(self, **payload):
        from src.adapters.futu.symbol_fetching import FetchSymbolRequest
        return FetchSymbolRequest(**payload)

    def fetch_symbol(self, *args, **kwargs):
        from src.adapters.futu.symbol_fetching import fetch_symbol
        return fetch_symbol(*args, **kwargs)

    def new_prefetch_rv_facts(self):
        from src.adapters.futu.symbol_fetching import _PrefetchRVFacts
        return _PrefetchRVFacts()

    def bind_prefetch_rv_facts(self, rv_facts=None):
        from contextlib import contextmanager
        from src.adapters.futu.symbol_fetching import _PREFETCH_RV_FACTS, _PrefetchRVFacts

        @contextmanager
        def _ctx():
            token = _PREFETCH_RV_FACTS.set(rv_facts if rv_facts is not None else _PrefetchRVFacts())
            try:
                yield
            finally:
                _PREFETCH_RV_FACTS.reset(token)

        return _ctx()

    def get_underlier_observations(self, *args, **kwargs):
        from src.adapters.futu.market_snapshot_fetching import get_underlier_observations_opend
        return get_underlier_observations_opend(*args, **kwargs)

    def get_underlier_observation(self, *args, **kwargs):
        from src.adapters.futu.market_snapshot_fetching import get_underlier_observation
        return get_underlier_observation(*args, **kwargs)

    def get_stock_valuation_quote(self, *args, **kwargs):
        from src.adapters.futu.market_snapshot_fetching import get_stock_valuation_quote
        return get_stock_valuation_quote(*args, **kwargs)

    def get_stock_spot(self, *args, **kwargs):
        from src.adapters.futu.market_snapshot_fetching import get_spot_opend
        return get_spot_opend(*args, **kwargs)

    def get_trading_days_with_receipt(self, gateway, **kwargs):
        return gateway.get_trading_days_with_receipt(**kwargs)

    def get_market_state(self, gateway, codes, *, deadline=None, cancelled=None):
        controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
        return gateway.get_market_state(codes, **controls)

    def get_quote_rights(self, gateway, *, market, deadline=None, cancelled=None):
        controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
        return gateway.get_quote_rights(market=market, **controls)

    def discover_option_expirations(self, *args, **kwargs):
        from src.adapters.futu.symbol_chain_fetching import discover_option_expirations
        return discover_option_expirations(*args, **kwargs)

    def fetch_option_chains(self, **kwargs):
        from src.adapters.futu.option_chain_fetching import fetch_option_chains
        return fetch_option_chains(**kwargs)

    def fetch_earnings_calendar(self, **kwargs):
        from src.adapters.futu.earnings_calendar import fetch_market_earnings_calendar
        return fetch_market_earnings_calendar(**kwargs)

    def prefetch_earnings_calendars(self, **kwargs):
        from src.adapters.futu.earnings_calendar import prefetch_market_earnings_calendars
        return prefetch_market_earnings_calendars(**kwargs)


class OpenDOptionChainAdapter:
    """Real OpenD OptionChainPort adapter backed by built-in market-opend capability."""

    provider_name = "opend"

    def __init__(self, provider: Any | None = None) -> None:
        self._provider = provider

    def _load(self) -> Any:
        if self._provider is None:
            self._provider = require_plugin("market-opend").OpenDMarketDataProvider()
        return self._provider

    def discover_expirations(
        self,
        symbol: str,
        *,
        route: MarketQuoteRoute | None = None,
        **options: Any,
    ) -> OptionExpirationDiscovery:
        kwargs = dict(options)
        if route is not None:
            host, port = _extract_host_port(route)
            kwargs.setdefault("host", host)
            kwargs.setdefault("port", port)
        raw = self._load().discover_option_expirations(symbol, **kwargs)
        if isinstance(raw, OptionExpirationDiscovery):
            return raw
        return OptionExpirationDiscovery(
            source="opend",
            symbol=symbol,
            outcome=getattr(raw, "outcome", "provider_error"),
            expirations=tuple(getattr(raw, "expirations", ()) or ()),
            reason_code=getattr(raw, "reason_code", None),
            observed_at_utc=getattr(raw, "observed_at_utc", None),
            completed_at_utc=str(getattr(raw, "completed_at_utc", "")),
            request_identity=dict(getattr(raw, "request_identity", {}) or {}),
            error=getattr(raw, "error", None),
        )

    def fetch_option_chains(
        self,
        query: OptionChainQuery,
        *,
        session: MarketQuoteSession | None = None,
        **options: Any,
    ) -> OptionChainResult:
        from src.adapters.futu.gateway import retry_futu_gateway_call
        from src.adapters.futu.option_chain_fetching import OptionChainFetchRequest

        kwargs = dict(query.extra_options)
        kwargs.update(options)
        if query.route is not None:
            host, port = _extract_host_port(query.route)
            kwargs.setdefault("host", host)
            kwargs.setdefault("port", port)
        if session is not None:
            kwargs.setdefault("gateway", _extract_gateway(session))
        req = OptionChainFetchRequest(
            symbol=query.symbol,
            underlier_code=query.underlier_code,
            expirations=list(query.expirations),
            option_types=query.option_types,
            strike_windows=dict(query.strike_windows) if query.strike_windows is not None else None,
            base_dir=query.base_dir,
            asof_date=query.asof_date,
            freshness_policy=query.freshness_policy,
            chain_cache=query.chain_cache,
            **{
                k: kwargs.pop(k)
                for k in list(kwargs)
                if k in OptionChainFetchRequest.__dataclass_fields__
            },
        )
        raw = self._load().fetch_option_chains(
            request=req,
            **(
                {
                    "retry_call": lambda *a, **kw: (
                        retry_futu_gateway_call("quote_call", a[0], **kw)
                        if len(a) == 1 and callable(a[0])
                        else retry_futu_gateway_call(*a, **kw)
                    )
                }
                if "retry_call" not in kwargs
                else {}
            ),
            **kwargs,
        )
        if isinstance(raw, OptionChainResult):
            return raw
        return OptionChainResult(
            source="opend",
            rows=tuple(dict(r) for r in (getattr(raw, "rows", ()) or ()) if isinstance(r, Mapping)),
            status=str(getattr(raw, "status", "ok")),
            source_outcome=str(getattr(raw, "source_outcome", "ok")),
            from_cache_expirations=tuple(getattr(raw, "from_cache_expirations", ()) or ()),
            fetched_expirations=tuple(getattr(raw, "fetched_expirations", ()) or ()),
            error_code=getattr(raw, "error_code", None),
            errors=tuple(getattr(raw, "errors", ()) or ()),
            expiration_statuses=dict(getattr(raw, "expiration_statuses", {}) or {}),
            source_observed_at=getattr(raw, "source_observed_at", None),
            extra={
                "opend_call_count": int(getattr(raw, "opend_call_count", 0) or 0),
                "rate_gate_wait_sec": float(getattr(raw, "rate_gate_wait_sec", 0.0) or 0.0),
                "meta": raw.to_meta() if hasattr(raw, "to_meta") else {},
            },
        )

    def fetch_symbol_chain(
        self,
        request: SymbolOptionChainRequest,
        **options: Any,
    ) -> Mapping[str, Any]:
        provider = self._load()
        payload = dict(request.payload)
        if request.route is not None:
            host, port = _extract_host_port(request.route)
            payload.setdefault("host", host)
            payload.setdefault("port", port)
        payload.setdefault("symbol", request.symbol)
        if request.out_csv is not None:
            payload.setdefault("out_csv", request.out_csv)
        payload.setdefault("market_data_provider", request.market_data_provider)
        if "gateway" in payload and payload["gateway"] is not None:
            payload["gateway"] = _extract_gateway(payload["gateway"])
        if hasattr(provider, "build_fetch_symbol_request"):
            legacy_req = provider.build_fetch_symbol_request(**payload)
        else:
            legacy_req = SimpleNamespace(**payload)
        return provider.fetch_symbol_request(legacy_req, **options)


def run_opend_upgrade(**kwargs):
    from .upgrade import run_upgrade
    return run_upgrade(**kwargs)


__all__ = [
    "OpenDMarketDataProvider",
    "OpenDMarketQuoteAdapter",
    "OpenDMarketQuoteSession",
    "OpenDOptionChainAdapter",
    "run_opend_upgrade",
]
