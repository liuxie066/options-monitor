"""Single business-side admission and port factory for market-data and broker capabilities.

All business modules obtain narrow ``src.ports`` protocols through this module.
No vendor SDKs or heavyweight vendor adapters are imported at module import time.
Missing online capabilities fail closed by propagating ``PluginUnavailableError``
before any online portfolio cache read or network access.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any

from src.application.account_config import (
    ACCOUNT_TYPE_FUTU,
    ACCOUNT_TYPE_LONGBRIDGE,
    build_account_portfolio_source_plan,
    resolve_account_type,
    resolve_futu_account_ids,
)
from src.application.broker_identity import (
    infer_futu_broker_settings_offline,
    normalize_broker_environment,
)
from src.application.plugin_runtime import PluginUnavailableError, require_plugin
from src.infrastructure.fetch_control import check_fetch_control
from src.infrastructure.tabular_records import dataframe_records
from src.ports.broker_portfolio import (
    BrokerOptionPositionSnapshot,
    BrokerPortfolioPort,
)
from src.ports.broker_trade import (
    BrokerTradeHistoryPort,
    BrokerTradePushPort,
    DealAccountEnrichmentResult,
)
from src.ports.errors import (
    PortAuthRequiredError,
    PortCancelledError,
    PortCapabilityUnavailableError,
    PortDataInvalidError,
    PortError,
    PortErrorCode,
    PortRateLimitError,
    PortRouteUnavailableError,
)
from src.ports.market_quote import (
    HistoricalCloseSeries,
    MarketQuotePort,
    MarketQuoteRoute,
    MarketQuoteSession,
    OptionSnapshotBatch,
    TradingCalendarReceipt,
)
from src.ports.option_chain import (
    OptionChainPort,
    OptionChainQuery,
    OptionChainResult,
    OptionExpirationDiscovery,
    SymbolOptionChainRequest,
)


def _extract_gateway(session: Any) -> Any:
    """Unwrap an OpenD quote session to its underlying gateway inside the adapter."""
    if isinstance(session, _OpenDMarketQuoteSession):
        return session._gateway
    return session


def _wrap_opend_route(raw: Any, *, provider: str = "opend", source: str = "opend") -> MarketQuoteRoute:
    if isinstance(raw, MarketQuoteRoute):
        return raw
    raw_status = getattr(raw, "status", None)
    if raw_status is None and getattr(raw, "ok", False) is True:
        status = "ok"
    else:
        status = str(raw_status or "missing")
    if status not in ("ok", "missing", "conflict"):
        status = "conflict"
    host = getattr(raw, "host", None)
    port = getattr(raw, "port", None)
    members = tuple(getattr(raw, "members", ()) or ())
    errors = tuple(str(item) for item in (getattr(raw, "errors", ()) or ()))
    opaque: dict[str, Any] = {}
    if host is not None:
        opaque["host"] = host
    if port is not None:
        opaque["port"] = port
    if members:
        opaque["members"] = members
    route_key = f"{host}:{port}" if host and port else None
    return MarketQuoteRoute(
        provider=provider,
        source=source,
        status=status,  # type: ignore[arg-type]
        route_key=route_key,
        errors=errors,
        opaque_binding=opaque,
    )


def _extract_host_port(
    route: MarketQuoteRoute | Mapping[str, Any] | None,
    *,
    config: Mapping[str, Any] | None = None,
    account: str | None = None,
    default_host: str = "127.0.0.1",
    default_port: int = 11111,
) -> tuple[str, int]:
    host: Any = None
    port: Any = None
    if isinstance(route, MarketQuoteRoute):
        host = route.opaque_binding.get("host")
        port = route.opaque_binding.get("port")
    elif isinstance(route, Mapping):
        host = route.get("host")
        port = route.get("port")
    elif route is not None:
        host = getattr(route, "host", None)
        port = getattr(route, "port", None)
    if (not host or not port) and isinstance(config, Mapping):
        settings = infer_futu_broker_settings_offline(config, account=account)
        host = host or settings.get("host")
        port = port or settings.get("port")
    resolved_host = str(host or default_host).strip()
    resolved_port = int(port or default_port)
    return resolved_host, resolved_port


def _extract_broker_host_port(
    route: MarketQuoteRoute | Mapping[str, Any] | None,
    *,
    config: Mapping[str, Any] | None = None,
    account: str | None = None,
) -> tuple[str, int]:
    """Fail-closed broker endpoint extraction: never silently falls back to localhost when unbound."""
    host: Any = None
    port: Any = None
    if isinstance(route, MarketQuoteRoute):
        host = route.opaque_binding.get("host")
        port = route.opaque_binding.get("port")
    elif isinstance(route, Mapping):
        host = route.get("host")
        port = route.get("port")
    elif route is not None:
        host = getattr(route, "host", None)
        port = getattr(route, "port", None)
    if (host in (None, "") or port in (None, "")) and isinstance(config, Mapping):
        settings = infer_futu_broker_settings_offline(config, account=account)
        if host in (None, ""):
            host = settings.get("host")
        if port in (None, ""):
            port = settings.get("port")
    resolved_host = str(host or "").strip()
    try:
        resolved_port = int(port) if port not in (None, "") and not isinstance(port, bool) else 0
    except (TypeError, ValueError):
        resolved_port = 0
    if not resolved_host or not (1 <= resolved_port <= 65535):
        raise PortRouteUnavailableError(
            "futu broker host/port binding unavailable",
            provider=ACCOUNT_TYPE_FUTU,
        )
    return resolved_host, resolved_port


class _OpenDMarketQuoteSession:
    """Adapter-owned quote session wrapping an OpenD quote gateway."""

    def __init__(self, gateway: Any, *, owned: bool = True) -> None:
        self._gateway = gateway
        self._owned = owned

    @property
    def raw_session(self) -> Any:
        return self._gateway

    @property
    def supports_batched_chain_window(self) -> bool:
        from src.infrastructure.futu_gateway import FutuGateway

        return isinstance(self._gateway, FutuGateway)

    def close(self) -> None:
        if not self._owned:
            return
        close = getattr(self._gateway, "close", None)
        if callable(close):
            close()

    def release_idle(self, *, idle_before: float) -> None:
        release = getattr(self._gateway, "release_idle_queries", None) or getattr(
            self._gateway, "release_idle", None
        )
        if callable(release):
            release(idle_before=idle_before)
            return
        if self._owned:
            self.close()

    def __enter__(self) -> _OpenDMarketQuoteSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        # Allow existing OpenD internal helpers that expect gateway methods inside adapters.
        return getattr(self._gateway, name)


class _OpenDMarketQuoteAdapter:
    """Real OpenD MarketQuotePort adapter backed by built-in market-opend capability."""

    provider_name = "opend"

    def __init__(self, provider: Any | None = None) -> None:
        self._provider = provider

    def _load(self) -> Any:
        if self._provider is None:
            self._provider = require_plugin("market-opend").OpenDMarketDataProvider()
        return self._provider

    def source_name(self, *, legacy_alias: str | None = None) -> str:
        return legacy_alias if legacy_alias else "opend"

    def resolve_route(
        self,
        config: Mapping[str, Any],
        *,
        market: str | None = None,
        symbol: str | None = None,
        config_key: str | None = None,
    ) -> MarketQuoteRoute:
        kwargs: dict[str, Any] = {}
        if market is not None:
            kwargs["market"] = market
        if symbol is not None:
            kwargs["symbol"] = symbol
        if config_key is not None:
            kwargs["config_key"] = config_key
        raw = self._load().resolve_quote_route(config, **kwargs)
        return _wrap_opend_route(raw, provider="opend", source="opend")

    def open_session(
        self,
        route: MarketQuoteRoute | None = None,
        *,
        config: Mapping[str, Any] | None = None,
        pool: Any | None = None,
        chain_cache: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        **extra: Any,
    ) -> MarketQuoteSession:
        provider = self._load()
        kwargs: dict[str, Any] = dict(extra)
        if route is not None or config is not None:
            host, port = _extract_host_port(route, config=config)
            kwargs.setdefault("host", host)
            kwargs.setdefault("port", port)
        if deadline is not None:
            kwargs["deadline"] = deadline
        if cancelled is not None:
            kwargs["cancelled"] = cancelled
        if pool is not None:
            kwargs.setdefault("chain_cache", bool(chain_cache))
            kwargs.pop("is_option_chain_cache_enabled", None)
            raw_pool = getattr(pool, "_pool", pool)
            gw = provider.get_pooled_quote_gateway(raw_pool, **kwargs)
            return _OpenDMarketQuoteSession(gw, owned=False)
        if "is_option_chain_cache_enabled" not in kwargs:
            kwargs["is_option_chain_cache_enabled"] = bool(chain_cache)
        kwargs.pop("chain_cache", None)
        gw = provider.open_quote_gateway(**kwargs)
        return _OpenDMarketQuoteSession(gw, owned=True)

    def get_underlier_observation(
        self,
        symbol: str,
        *,
        route: MarketQuoteRoute | None = None,
        **options: Any,
    ) -> Any:
        kwargs = dict(options)
        if route is not None:
            host, port = _extract_host_port(route)
            kwargs.setdefault("host", host)
            kwargs.setdefault("port", port)
        return self._load().get_underlier_observation(symbol, **kwargs)

    def get_underlier_observations(
        self,
        session: MarketQuoteSession,
        codes: Sequence[str],
        *,
        market: str,
        **options: Any,
    ) -> Mapping[str, Any]:
        gateway = _extract_gateway(session)
        return self._load().get_underlier_observations(gateway, list(codes), market=market, **options)

    def get_stock_valuation_quote(
        self,
        session: MarketQuoteSession,
        *,
        symbol: str,
        underlier: Any,
        observation: Any,
        **options: Any,
    ) -> Mapping[str, Any]:
        gateway = _extract_gateway(session)
        call_options = dict(options)
        if call_options.get("now_ms") is None:
            from datetime import timezone
            from src.application import opend_market_snapshot_fetching as _omf

            call_options["now_ms"] = lambda: int(_omf.datetime.now(timezone.utc).timestamp() * 1000)
        raw = self._load().get_stock_valuation_quote(
            gateway,
            symbol=symbol,
            underlier=underlier,
            observation=observation,
            **call_options,
        )
        if isinstance(raw, Mapping) and not str(raw.get("source") or "").strip():
            enriched = dict(raw)
            enriched["source"] = "opend"
            return enriched
        return raw

    def get_stock_spot(
        self,
        session: MarketQuoteSession,
        code: str,
        **options: Any,
    ) -> Any:
        gateway = _extract_gateway(session)
        return self._load().get_stock_spot(gateway, code, **options)

    def fetch_option_snapshots(
        self,
        session: MarketQuoteSession,
        option_codes: Sequence[str],
        **options: Any,
    ) -> OptionSnapshotBatch:
        from src.application.opend_market_snapshot_fetching import fetch_option_snapshots

        self._load()
        gateway = _extract_gateway(session)
        codes = list(option_codes)
        result = fetch_option_snapshots(gateway=gateway, option_codes=codes, **options)
        if isinstance(result, OptionSnapshotBatch):
            return result
        if isinstance(result, Mapping):
            snap_map = {str(k): dict(v) for k, v in result.items() if isinstance(v, Mapping)}
            req = frozenset(str(c) for c in codes)
            ret = frozenset(snap_map.keys())
            return OptionSnapshotBatch(
                source="opend",
                snap_map=snap_map,
                requested_codes=req,
                returned_codes=ret,
                missing_codes=req - ret,
                unexpected_codes=ret - req,
                complete=not bool(req - ret),
            )
        snap_map = {
            str(k): dict(v)
            for k, v in (getattr(result, "snap_map", None) or {}).items()
            if isinstance(v, Mapping)
        }
        req = frozenset(getattr(result, "requested_codes", codes) or codes)
        ret = frozenset(getattr(result, "returned_codes", snap_map.keys()) or snap_map.keys())
        missing = frozenset(getattr(result, "missing_codes", req - ret) or ())
        unexpected = frozenset(getattr(result, "unexpected_codes", ret - req) or ())
        complete = bool(getattr(result, "complete", not missing))
        return OptionSnapshotBatch(
            source="opend",
            snap_map=snap_map,
            requested_codes=req,
            returned_codes=ret,
            missing_codes=missing,
            unexpected_codes=unexpected,
            complete=complete,
            observed_at_utc=getattr(result, "observed_at_utc", None),
            error_code=getattr(result, "error_code", None),
            error_message=getattr(result, "error_message", None),
        )

    def fetch_historical_closes(
        self,
        session: MarketQuoteSession,
        *,
        code: str,
        start: str,
        end: str,
        adjusted: bool = False,
        fields: Sequence[str] | None = None,
        max_count: int = 300,
        base_dir: Any | None = None,
        max_wait_sec: float | None = None,
        window_sec: float | None = None,
        max_calls: int | None = None,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> HistoricalCloseSeries:
        from datetime import timezone

        self._load()
        check_fetch_control(deadline, cancelled)
        gateway = _extract_gateway(session)
        autype = "QFQ" if adjusted else "NONE"
        controls = {
            k: v
            for k, v in (("deadline", deadline), ("cancelled", cancelled))
            if v is not None
        }
        req_fields = list(fields) if fields is not None else ["time_key", "open", "high", "low", "close"]
        raw_rows: list[dict[str, Any]] = []
        page_req_key: Any = None
        for _ in range(20):
            check_fetch_control(deadline, cancelled)

            def _call(page_req_key: Any = page_req_key) -> Any:
                check_fetch_control(deadline, cancelled)
                if diagnostics is not None:
                    calls = diagnostics.setdefault("opend_calls", {})
                    calls["history_kline"] = calls.get("history_kline", 0) + 1
                return gateway.request_history_kline(
                    code=str(code),
                    start=str(start),
                    end=str(end),
                    ktype="K_DAY",
                    autype=autype,
                    fields=req_fields,
                    max_count=int(max_count),
                    page_req_key=page_req_key,
                    **controls,
                )

            try:
                if base_dir is not None and max_wait_sec is not None and window_sec is not None and max_calls is not None:
                    result = rate_limited_market_call(
                        base_dir=Path(base_dir),
                        endpoint="history_kline",
                        max_wait_sec=float(max_wait_sec),
                        window_sec=float(window_sec),
                        max_calls=int(max_calls),
                        call=_call,
                        **controls,
                        **({"diagnostics": diagnostics} if diagnostics is not None else {}),
                    )
                else:
                    result = _call()
            finally:
                check_fetch_control(deadline, cancelled)
            check_fetch_control(deadline, cancelled)
            chunk = result.get("data") if isinstance(result, Mapping) else result
            if isinstance(chunk, Mapping) and isinstance(chunk.get("rows"), list):
                chunk = chunk["rows"]
            if hasattr(chunk, "to_dict"):
                chunk = dataframe_records(chunk)
            if chunk is None:
                chunk = []
            if not isinstance(chunk, list) or any(
                not isinstance(row, Mapping)
                or not isinstance(row.get("code"), str)
                or not row["code"]
                or row["code"] != code
                for row in chunk
            ):
                raise PortDataInvalidError(
                    f"historical close security identity invalid for {code}",
                    provider="opend",
                )
            raw_rows.extend(dict(row) for row in chunk)
            next_key = result.get("page_req_key") if isinstance(result, Mapping) else None
            if next_key in (None, ""):
                break
            if next_key == page_req_key:
                raise PortDataInvalidError(
                    "history kline pagination did not advance",
                    provider="opend",
                )
            page_req_key = next_key
        else:
            raise PortDataInvalidError(
                "history kline pagination exceeded 20 pages",
                provider="opend",
            )
        return HistoricalCloseSeries(
            source="opend",
            code=str(code),
            autype=autype,
            rows=tuple(raw_rows),
            pagination_complete=True,
            received_at_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
        )

    def get_trading_days(
        self,
        session: MarketQuoteSession,
        *,
        market: str,
        start: str,
        end: str,
        **controls: Any,
    ) -> TradingCalendarReceipt:
        gateway = _extract_gateway(session)
        call_controls = dict(controls)
        allow_tabular_rows = bool(call_controls.pop("allow_tabular_rows", False))
        try:
            raw = self._load().get_trading_days_with_receipt(
                gateway,
                market=market,
                start=start,
                end=end,
                **call_controls,
            )
        except Exception as exc:
            if not allow_tabular_rows or "Futu trading calendar rows are invalid" not in str(exc):
                raise
            tabular = gateway.get_trading_days(
                market=market,
                start=start,
                end=end,
                **call_controls,
            )
            if hasattr(tabular, "to_dict"):
                tabular = dataframe_records(tabular)
            if not isinstance(tabular, list):
                raise PortDataInvalidError(
                    f"trading calendar rows invalid: {type(tabular).__name__}",
                    provider="opend",
                ) from exc
            raw = {
                "retcode": 0,
                "rows": tabular,
                "coverage_complete": True,
                "pagination_complete": True,
                "page_count": 1,
            }
        if isinstance(raw, TradingCalendarReceipt):
            return raw
        if not isinstance(raw, Mapping):
            raise PortDataInvalidError(
                f"invalid trading calendar receipt type: {type(raw).__name__}",
                provider="opend",
            )
        raw_cov = raw.get("coverage_complete", False)
        raw_pag = raw.get("pagination_complete", False)
        if not isinstance(raw_cov, bool) or not isinstance(raw_pag, bool):
            raise PortDataInvalidError(
                "trading calendar receipt completeness flags must be booleans",
                provider="opend",
            )
        raw_retcode = raw.get("retcode") if "retcode" in raw else None
        raw_rows = raw.get("rows")
        if isinstance(raw_rows, list):
            if any(not isinstance(r, Mapping) for r in raw_rows):
                raise PortDataInvalidError(
                    "trading calendar receipt contains non-mapping row",
                    provider="opend",
                )
            rows_tuple: tuple[Mapping[str, Any], ...] = tuple(dict(r) for r in raw_rows)
        elif raw_rows is None and not raw_cov and raw_retcode != 0:
            rows_tuple = ()
        else:
            raise PortDataInvalidError(
                f"trading calendar receipt rows must be a list, got {type(raw_rows).__name__}",
                provider="opend",
            )
        raw_page_count = raw.get("page_count", 0)
        if isinstance(raw_page_count, bool):
            raise PortDataInvalidError(
                "trading calendar receipt page_count must be an integer",
                provider="opend",
            )
        raw_stale = raw.get("stale", False)
        raw_fallback = raw.get("fallback_cache", False)
        raw_retry_after = raw.get("retry_after_ms")
        retry_after_ms = (
            int(raw_retry_after)
            if isinstance(raw_retry_after, int) and not isinstance(raw_retry_after, bool) and raw_retry_after > 0
            else None
        )
        return TradingCalendarReceipt(
            source="opend",
            market=str(raw.get("market") or market),
            start=str(raw.get("start") or start),
            end=str(raw.get("end") or end),
            coverage_complete=raw_cov,
            pagination_complete=raw_pag,
            page_count=int(raw_page_count or 0),
            rows=rows_tuple,
            retcode=raw_retcode,
            error_code=str(raw.get("error_code")).strip() if raw.get("error_code") not in (None, "") else None,
            error_message=(
                str(raw.get("error_message") or raw.get("error")).strip()
                if (raw.get("error_message") or raw.get("error")) not in (None, "")
                else None
            ),
            error_class=str(raw.get("error_class")).strip() if raw.get("error_class") not in (None, "") else None,
            provider_code=str(raw.get("provider_code")).strip() if raw.get("provider_code") not in (None, "") else None,
            retry_after_ms=retry_after_ms,
            stale=raw_stale is True,
            fallback_cache=raw_fallback is True,
        )

    def get_market_state(
        self,
        session: MarketQuoteSession,
        codes: Sequence[str],
        **controls: Any,
    ) -> Sequence[Mapping[str, Any]]:
        gateway = _extract_gateway(session)
        filtered = {k: v for k, v in controls.items() if k in ("deadline", "cancelled") and v is not None}
        return self._load().get_market_state(gateway, list(codes), **filtered)

    def get_quote_rights(
        self,
        session: MarketQuoteSession,
        *,
        market: str,
        **controls: Any,
    ) -> Mapping[str, Any]:
        gateway = _extract_gateway(session)
        filtered = {k: v for k, v in controls.items() if k in ("deadline", "cancelled") and v is not None}
        return self._load().get_quote_rights(gateway, market=market, **filtered)

    def prefetch_earnings_calendars(self, **options: Any) -> Mapping[str, Any]:
        return self._load().prefetch_earnings_calendars(**options)

    def fetch_earnings_calendar(self, **options: Any) -> Mapping[str, Any]:
        return self._load().fetch_earnings_calendar(**options)


class _OpenDOptionChainAdapter:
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
        from src.application.option_chain_fetching import OptionChainFetchRequest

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
            **({"retry_call": lambda *a, **kw: retry_quote_call(*a, provider="opend", **kw)} if "retry_call" not in kwargs else {}),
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


def _require_opend_quote_port() -> MarketQuotePort:
    provider = require_plugin("market-opend").OpenDMarketDataProvider()
    return _OpenDMarketQuoteAdapter(provider)


def _require_opend_chain_port() -> OptionChainPort:
    provider = require_plugin("market-opend").OpenDMarketDataProvider()
    return _OpenDOptionChainAdapter(provider)


_REGISTERED_MARKET_PROVIDERS: dict[str, _RegisteredMarketProviderEntry] = {
    "opend": _RegisteredMarketProviderEntry(
        "opend",
        quote_factory=_OpenDMarketQuoteAdapter,
        chain_factory=_OpenDOptionChainAdapter,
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
        from src.application.futu_quote_routing import resolve_futu_quote_route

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
        from src.infrastructure.futu_gateway import own_futu_sdk_in_current_worker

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
            from src.infrastructure.futu_gateway_pool import ThreadLocalFutuGatewayPool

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
        from src.application.opend_symbol_chain_fetching import _use_pooled_expiration_gateway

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
        from src.application.option_chain_fetching import QueryFetchCache

        return QueryFetchCache()
    from src.ports.option_chain import OptionQueryCache

    return OptionQueryCache()


def unavailable_underlier_observation(
    *,
    code: str,
    market: str,
    fetch_diagnostics: list[dict[str, Any]],
) -> Any:
    from src.application.opend_market_snapshot_fetching import OpenDUnderlierObservation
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
        from src.infrastructure.opend_retcodes import classify_opend_error

        return str(classify_opend_error(exc_or_code))
    if isinstance(exc_or_code, PortError):
        return exc_or_code.code.value
    return PortErrorCode.PROVIDER_ERROR.value


def is_market_rate_limit_error(
    candidate: Any,
    *,
    provider: str = "opend",
) -> bool:
    if provider == "opend":
        from src.infrastructure.opend_retcodes import classify_opend_error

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
        # Non-OpenD provider: construct a neutral request directly without loading market-opend.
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
        from src.infrastructure.futu_gateway import retry_futu_gateway_call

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
        from src.application.opend_call_coordinator import rate_limited_opend_call

        return rate_limited_opend_call(
            base_dir=base_dir,
            endpoint=endpoint,
            call=call,
            **kwargs,
        )
    return call()


# ---------------------------------------------------------------------------
# Broker portfolio, trade-history, and trade-push adapters
# ---------------------------------------------------------------------------


def _map_opend_snapshot_to_port(raw: Any) -> BrokerOptionPositionSnapshot:
    if isinstance(raw, BrokerOptionPositionSnapshot):
        return raw
    return BrokerOptionPositionSnapshot(
        provider="futu-opend",
        broker_id=ACCOUNT_TYPE_FUTU,
        account=str(raw.account),
        market=str(raw.market),
        environment=str(raw.environment),
        account_fingerprint=str(raw.account_fingerprint),
        observed_at_utc=str(raw.observed_at_utc),
        snapshot_id=str(raw.snapshot_id),
        complete=bool(raw.complete),
        refresh_cache=bool(raw.refresh_cache),
        rows=tuple(dict(r) for r in (raw.rows or []) if isinstance(r, Mapping)),
        trading_days=tuple(raw.trading_days or ()),
        error_code=raw.error_code,
        error_message=raw.error_message,
        snapshot_input=dict(raw.snapshot_input or {}),
    )


class _FutuBrokerPortfolioAdapter:
    """Real Futu BrokerPortfolioPort adapter backed by built-in broker-futu capability."""

    broker_id = ACCOUNT_TYPE_FUTU

    def __init__(
        self,
        *,
        plugin: Any,
        config: Mapping[str, Any] | None = None,
        account: str | None = None,
        futu_provider: Callable[..., dict[str, Any]] | None = None,
        gateway: Any | None = None,
        route_binding: Mapping[str, Any] | None = None,
    ) -> None:
        self._plugin = plugin
        self._config = dict(config) if isinstance(config, Mapping) else {}
        self._account = account
        self._futu_provider = futu_provider
        self._gateway = gateway
        self._owned_gateway = False
        self._route_binding = dict(route_binding) if isinstance(route_binding, Mapping) else None

    def _ensure_gateway(
        self,
        *,
        physical_account_id: str | None = None,
        physical_account_ids: Sequence[str] | None = None,
        environment: str,
        route: Mapping[str, Any] | None = None,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        if self._gateway is not None:
            return self._gateway
        from src.infrastructure import futu_gateway

        host, port = _extract_broker_host_port(
            route if route is not None else self._route_binding,
            config=self._config,
            account=self._account,
        )
        env_norm = normalize_broker_environment(environment)
        expected_ids = (
            [str(x) for x in physical_account_ids]
            if physical_account_ids is not None
            else ([str(physical_account_id)] if physical_account_id is not None else [])
        )
        controls = {
            k: v
            for k, v in (("deadline", deadline), ("cancelled", cancelled))
            if v is not None
        }
        self._gateway = futu_gateway.build_ready_futu_broker_gateway(
            host=host,
            port=port,
            expected_account_ids=expected_ids,
            trd_env=env_norm,
            is_option_chain_cache_enabled=False,
            **controls,
        )
        self._owned_gateway = True
        return self._gateway

    def fetch_portfolio_context(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str | None,
        **options: Any,
    ) -> dict[str, Any]:
        provider_fn = self._futu_provider
        if provider_fn is None:
            from src.application.futu_portfolio_context import fetch_futu_portfolio_context

            provider_fn = fetch_futu_portfolio_context
        resolved = self._plugin.resolve_portfolio_provider(provider_fn)
        return resolved(cfg=cfg, account=account, **options)

    def fetch_option_positions_snapshot(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        market: str,
        calendar_start: date | None = None,
        calendar_end: date | None = None,
    ) -> BrokerOptionPositionSnapshot:
        # Independent admission: broker-futu never grants market-opend and vice versa.
        require_plugin("broker-futu")
        require_plugin("market-opend")
        from src.application.quality.opend_position_adapter import OpenDOptionPositionAdapter

        raw = OpenDOptionPositionAdapter().fetch(
            cfg=cfg,
            account=account,
            market=market,
            calendar_start=calendar_start,
            calendar_end=calendar_end,
        )
        return _map_opend_snapshot_to_port(raw)

    def fetch_daily_cash_flows(
        self,
        *,
        physical_account_id: str,
        environment: str,
        clearing_date: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        from src.application.futu_portfolio_context import fetch_futu_daily_cash_flows

        check_fetch_control(deadline, cancelled)
        expected_acc = str(physical_account_id or "").strip()
        expected_env = normalize_broker_environment(environment)
        day = str(clearing_date or "").strip()
        if not expected_acc or not day:
            raise PortDataInvalidError(
                "physical_account_id and clearing_date are required for cash flows",
                provider=ACCOUNT_TYPE_FUTU,
            )
        gateway = self._ensure_gateway(
            physical_account_id=expected_acc,
            environment=expected_env,
            deadline=deadline,
            cancelled=cancelled,
        )
        return fetch_futu_daily_cash_flows(
            gateway,
            physical_account_id=expected_acc,
            environment=expected_env,
            clearing_date=day,
            deadline=deadline,
            cancelled=cancelled,
        )

    def fetch_fresh_cash_balance(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        physical_account_id: str,
        environment: str,
        currency: str = "CNH",
        observed_at: str | None = None,
        require_unmixed_raw: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]:
        """Withdrawal-only fresh balance read with signed pending_asset validation."""
        from src.application.futu_portfolio_context import fetch_futu_fresh_cash_balance

        check_fetch_control(deadline, cancelled)
        expected_acc = str(physical_account_id or "").strip()
        expected_env = normalize_broker_environment(environment)
        gateway = self._ensure_gateway(
            physical_account_id=expected_acc,
            environment=expected_env,
            deadline=deadline,
            cancelled=cancelled,
        )
        return fetch_futu_fresh_cash_balance(
            gateway,
            cfg=cfg,
            account=account,
            physical_account_id=expected_acc,
            environment=expected_env,
            currency=currency,
            observed_at=observed_at,
            require_unmixed_raw=require_unmixed_raw,
            deadline=deadline,
            cancelled=cancelled,
        )

    def fetch_fresh_positions_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        refresh_cache: bool = True,
    ) -> Mapping[str, Any]:
        expected_acc = str(physical_account_id or "").strip()
        expected_env = normalize_broker_environment(environment)
        gateway = self._ensure_gateway(
            physical_account_id=expected_acc,
            environment=expected_env,
        )
        acc_arg: Any = int(expected_acc) if expected_acc.isdigit() else expected_acc
        return gateway.get_positions_with_receipt(
            acc_id=acc_arg,
            trd_env=expected_env,
            refresh_cache=refresh_cache,
        )

    def release_idle(self, *, idle_before: float) -> None:
        if self._gateway is None:
            return
        release = getattr(self._gateway, "release_idle_queries", None) or getattr(
            self._gateway, "release_idle", None
        )
        if callable(release):
            release(idle_before=idle_before)
        elif self._owned_gateway:
            self.close()

    def close(self) -> None:
        if self._gateway is not None and self._owned_gateway:
            close = getattr(self._gateway, "close", None)
            if callable(close):
                close()
            self._gateway = None
            self._owned_gateway = False


class _LongbridgeBrokerPortfolioAdapter:
    """Real Longbridge BrokerPortfolioPort adapter backed by built-in broker-longbridge capability."""

    broker_id = ACCOUNT_TYPE_LONGBRIDGE

    def __init__(self, *, plugin: Any) -> None:
        self._plugin = plugin

    def fetch_portfolio_context(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str | None,
        **options: Any,
    ) -> dict[str, Any]:
        provider = self._plugin.resolve_portfolio_provider()
        return provider(cfg=cfg, account=account, **options)

    def fetch_option_positions_snapshot(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        market: str,
        calendar_start: date | None = None,
        calendar_end: date | None = None,
    ) -> BrokerOptionPositionSnapshot:
        raise PortCapabilityUnavailableError(
            "longbridge does not support broker option positions snapshots",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )

    def fetch_daily_cash_flows(
        self,
        *,
        physical_account_id: str,
        environment: str,
        clearing_date: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        raise PortCapabilityUnavailableError(
            "longbridge does not support daily cash-flow queries",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )

    def fetch_fresh_cash_balance(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        physical_account_id: str,
        environment: str,
        currency: str = "CNH",
        observed_at: str | None = None,
        require_unmixed_raw: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]:
        raise PortCapabilityUnavailableError(
            "longbridge does not support withdrawal fresh-cash-balance refresh",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )

    def fetch_fresh_positions_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        refresh_cache: bool = True,
    ) -> Mapping[str, Any]:
        raise PortCapabilityUnavailableError(
            "longbridge does not support settlement fresh-positions receipts",
            code=PortErrorCode.CAPABILITY_UNSUPPORTED,
            provider=ACCOUNT_TYPE_LONGBRIDGE,
        )

    def release_idle(self, *, idle_before: float) -> None:
        return None

    def close(self) -> None:
        return None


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
    """Admit broker portfolio capability and return a narrow BrokerPortfolioPort.

    Propagates ``PluginUnavailableError`` directly when the selected broker
    built-in capability is missing or disabled (fail-closed before online cache reads).
    """
    cfg = dict(config) if isinstance(config, Mapping) else {}
    provider = (
        str(broker_id).strip().lower()
        if broker_id is not None
        else build_account_portfolio_source_plan(cfg, account=account).primary_source
    )
    if provider == ACCOUNT_TYPE_FUTU:
        plugin = require_plugin("broker-futu")
        adapter = _FutuBrokerPortfolioAdapter(
            plugin=plugin,
            config=cfg,
            account=account,
            futu_provider=futu_provider,
            gateway=gateway,
            route_binding=route_binding if route_binding is not None else eager_ready_route,
        )
        if eager_ready_account_ids is not None and eager_ready_environment is not None:
            adapter._ensure_gateway(
                physical_account_ids=eager_ready_account_ids,
                environment=eager_ready_environment,
                route=eager_ready_route if eager_ready_route is not None else route_binding,
                deadline=eager_ready_deadline,
                cancelled=eager_ready_cancelled,
            )
        return adapter
    if provider == ACCOUNT_TYPE_LONGBRIDGE:
        plugin = require_plugin("broker-longbridge")
        return _LongbridgeBrokerPortfolioAdapter(plugin=plugin)
    raise ValueError(f"unsupported broker portfolio provider: {provider}")


class _FutuBrokerTradeHistoryAdapter:
    """Real Futu BrokerTradeHistoryPort adapter wrapping OpenDHistoryDealClient & broker gateway."""

    broker_id = ACCOUNT_TYPE_FUTU

    def __init__(
        self,
        *,
        host: str,
        port: int,
        history_client: Any | None = None,
        receipt_gateway: Any | None = None,
        plugin: Any | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._history_client = history_client
        self._owned_history_client = history_client is None
        self._receipt_gateway = receipt_gateway
        self._owned_receipt_gateway = False
        self._plugin = plugin

    def _client(self) -> Any:
        if self._history_client is None:
            from src.infrastructure.futu_history_deals import OpenDHistoryDealClient

            self._history_client = OpenDHistoryDealClient(host=self._host, port=self._port)
            self._owned_history_client = True
        return self._history_client

    def _gateway(self, *, physical_account_id: str, environment: str) -> Any:
        if self._receipt_gateway is not None:
            return self._receipt_gateway
        from src.infrastructure import futu_gateway

        env_norm = normalize_broker_environment(environment)
        self._receipt_gateway = futu_gateway.build_ready_futu_broker_gateway(
            host=self._host,
            port=self._port,
            expected_account_ids=[str(physical_account_id)],
            trd_env=env_norm,
            is_option_chain_cache_enabled=False,
        )
        self._owned_receipt_gateway = True
        return self._receipt_gateway

    def _translate_rate_limit(self, exc: Exception) -> None:
        from src.infrastructure.futu_gateway import FutuGatewayRateLimitError

        if isinstance(exc, FutuGatewayRateLimitError):
            raw_code = getattr(exc, "code", None)
            if raw_code is not None and hasattr(raw_code, "value"):
                provider_code = str(raw_code.value or "").strip().upper()
            else:
                provider_code = str(raw_code or "").strip().upper()
            retry_after = getattr(exc, "retry_after_ms", None)
            raise PortRateLimitError(
                str(exc),
                provider=ACCOUNT_TYPE_FUTU,
                detail=str(exc),
                retry_after_ms=retry_after,
                provider_code=provider_code or "RATE_LIMIT",
            ) from exc

    def fetch_history_deals(
        self,
        *,
        physical_account_ids: Sequence[str],
        lookback_hours: float,
        now: datetime | None = None,
        targeted_deals: Sequence[Mapping[str, str]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        try:
            targets = [dict(t) for t in targeted_deals] if targeted_deals is not None else None
            return self._client().fetch(
                futu_account_ids=[str(x) for x in physical_account_ids],
                lookback_hours=lookback_hours,
                now=now,
                targeted_deals=targets,
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def fetch_history_deals_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        start: str,
        end: str,
    ) -> Mapping[str, Any]:
        env_norm = normalize_broker_environment(environment)
        gw = self._gateway(physical_account_id=physical_account_id, environment=env_norm)
        acc_arg: Any = int(physical_account_id) if str(physical_account_id).isdigit() else str(physical_account_id)
        try:
            return gw.get_history_deals(
                start=str(start),
                end=str(end),
                trd_env=env_norm,
                acc_id=acc_arg,
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def fetch_history_orders_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        start: str,
        end: str,
    ) -> Mapping[str, Any]:
        env_norm = normalize_broker_environment(environment)
        gw = self._gateway(physical_account_id=physical_account_id, environment=env_norm)
        acc_arg: Any = int(physical_account_id) if str(physical_account_id).isdigit() else str(physical_account_id)
        try:
            return gw.get_history_orders(
                start=str(start),
                end=str(end),
                trd_env=env_norm,
                acc_id=acc_arg,
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def fetch_attribution_evidence(
        self,
        *,
        physical_account_id: str,
        start_ms: int,
    ) -> dict[str, Any]:
        try:
            return self._client().fetch_attribution_evidence(
                futu_account_id=str(physical_account_id),
                start_ms=int(start_ms),
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def probe_order_hint(
        self,
        *,
        physical_account_id: str,
        order_id: str,
    ) -> dict[str, Any]:
        try:
            return self._client().probe_order_hint(
                futu_account_id=str(physical_account_id),
                order_id=str(order_id),
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def fetch_terminal_orders(
        self,
        *,
        physical_account_id: str,
        order_ids: Sequence[str],
        start: str,
        end: str,
        exact: bool = False,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        try:
            return self._client().fetch_terminal_orders(
                futu_account_id=str(physical_account_id),
                order_ids=[str(x) for x in order_ids],
                start=str(start),
                end=str(end),
                exact=exact,
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def fetch_order_fees(
        self,
        *,
        physical_account_id: str,
        order_ids: Sequence[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        try:
            return self._client().fetch_order_fees(
                futu_account_id=str(physical_account_id),
                order_ids=[str(x) for x in order_ids],
            )
        except Exception as exc:
            self._translate_rate_limit(exc)
            raise

    def enrich_deal_account_identity(
        self,
        payload: Mapping[str, Any],
        *,
        cfg: Mapping[str, Any] | None = None,
        physical_account_ids: Sequence[str] | None = None,
        symbol_aliases: Mapping[str, Any] | None = None,
    ) -> DealAccountEnrichmentResult:
        from src.application.trades.futu_detail_lookup import (
            enrich_trade_push_payload_with_account_id,
        )

        resolved_aliases = symbol_aliases
        if resolved_aliases is None and cfg is not None:
            from src.application.symbol_aliases import symbol_aliases_from_config

            resolved_aliases = symbol_aliases_from_config(cfg)
        raw = enrich_trade_push_payload_with_account_id(
            dict(payload),
            host=self._host,
            port=self._port,
            futu_account_ids=list(physical_account_ids or ()),
            symbol_aliases=resolved_aliases,
        )
        if isinstance(raw, DealAccountEnrichmentResult):
            return raw
        if isinstance(raw, Mapping):
            raw_payload = raw.get("payload")
            raw_diag = raw.get("diagnostics")
            if isinstance(raw_payload, Mapping):
                return DealAccountEnrichmentResult(
                    payload=dict(raw_payload),
                    diagnostics=dict(raw_diag) if isinstance(raw_diag, Mapping) else {},
                )
            return DealAccountEnrichmentResult(payload=dict(raw), diagnostics={})
        return DealAccountEnrichmentResult(
            payload=dict(raw.payload),
            diagnostics=dict(raw.diagnostics),
        )

    def release_idle(self, *, idle_before: float) -> None:
        for obj in (self._history_client, self._receipt_gateway):
            if obj is None:
                continue
            release = getattr(obj, "release_idle_queries", None) or getattr(obj, "release_idle", None)
            if callable(release):
                release(idle_before=idle_before)

    def close(self) -> None:
        if self._history_client is not None and self._owned_history_client:
            close = getattr(self._history_client, "close", None)
            if callable(close):
                close()
        self._history_client = None
        if self._receipt_gateway is not None and self._owned_receipt_gateway:
            close = getattr(self._receipt_gateway, "close", None)
            if callable(close):
                close()
        self._receipt_gateway = None


class _FutuBrokerTradePushAdapter:
    """Real Futu BrokerTradePushPort adapter wrapping OpenDTradePushListener."""

    broker_id = ACCOUNT_TYPE_FUTU

    def __init__(self, listener: Any) -> None:
        self._listener = listener

    def start(
        self,
        *,
        cancel_event: threading.Event | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> None:
        import inspect
        from src.infrastructure.futu_trade_push import (
            TradeIntakeAuthRequired,
            TradeIntakeStartCancelled,
        )

        start_kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(self._listener.start)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_kw or "cancel_event" in sig.parameters:
                start_kwargs["cancel_event"] = cancel_event
            if has_var_kw or "on_wait" in sig.parameters:
                start_kwargs["on_wait"] = on_wait
        except (TypeError, ValueError):
            start_kwargs = {"cancel_event": cancel_event, "on_wait": on_wait}

        try:
            self._listener.start(**start_kwargs)
        except TradeIntakeAuthRequired as exc:
            raise PortAuthRequiredError(
                error_code=exc.error_code,
                message=exc.message,
                detail=exc.detail,
                provider=ACCOUNT_TYPE_FUTU,
            ) from exc
        except TradeIntakeStartCancelled as exc:
            raise PortCancelledError(
                str(exc),
                provider=ACCOUNT_TYPE_FUTU,
                detail=str(exc),
            ) from exc

    def check_health(self) -> None:
        from src.infrastructure.futu_trade_push import TradeIntakeAuthRequired

        try:
            self._listener.check_health()
        except TradeIntakeAuthRequired as exc:
            raise PortAuthRequiredError(
                error_code=exc.error_code,
                message=exc.message,
                detail=exc.detail,
                provider=ACCOUNT_TYPE_FUTU,
            ) from exc
        except PortError:
            raise
        except Exception as exc:
            raise PortError(
                str(exc),
                code=PortErrorCode.PROVIDER_ERROR,
                provider=ACCOUNT_TYPE_FUTU,
                detail=str(exc),
            ) from exc

    def close(self) -> None:
        self._listener.close()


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
    host, port = _extract_broker_host_port(route_binding, config=config, account=account)
    owned_history = history_client is None
    if history_client is None:
        from src.infrastructure.futu_history_deals import OpenDHistoryDealClient

        history_client = OpenDHistoryDealClient(host=host, port=port)
    owned_receipt = False
    if receipt_gateway is None and eager_receipt_gateway:
        from src.infrastructure.futu_gateway import build_futu_gateway

        receipt_gateway = build_futu_gateway(
            host=host,
            port=port,
            is_option_chain_cache_enabled=False,
        )
        owned_receipt = True
    adapter = _FutuBrokerTradeHistoryAdapter(
        host=host,
        port=port,
        history_client=history_client,
        receipt_gateway=receipt_gateway,
        plugin=plugin,
    )
    adapter._owned_history_client = owned_history
    adapter._owned_receipt_gateway = owned_receipt
    return adapter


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
    host, port = _extract_broker_host_port(route_binding, config=config, account=account)
    shared_gateway = None
    if eager_receipt_gateway:
        from src.infrastructure.futu_gateway import build_futu_gateway

        shared_gateway = build_futu_gateway(
            host=host,
            port=port,
            is_option_chain_cache_enabled=False,
        )
    from src.infrastructure.futu_history_deals import OpenDHistoryDealClient

    history_client = OpenDHistoryDealClient(host=host, port=port)
    history_adapter = _FutuBrokerTradeHistoryAdapter(
        host=host,
        port=port,
        history_client=history_client,
        receipt_gateway=shared_gateway,
        plugin=plugin,
    )
    history_adapter._owned_history_client = True
    history_adapter._owned_receipt_gateway = shared_gateway is not None
    portfolio_adapter = _FutuBrokerPortfolioAdapter(
        plugin=plugin,
        config=config,
        account=account,
        gateway=shared_gateway,
        route_binding={"host": host, "port": port},
    )
    # History adapter owns shared_gateway lifecycle; portfolio_adapter borrows it cleanly.
    portfolio_adapter._owned_gateway = False
    return history_adapter, portfolio_adapter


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
    require_plugin("broker-futu")
    if listener is None:
        import inspect
        from src.infrastructure.futu_trade_push import OpenDTradePushListener

        host, port = _extract_broker_host_port(route_binding, config=config, account=account)
        init_kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "on_deal": on_deal,
        }
        if on_order_hint is not None:
            try:
                sig = inspect.signature(OpenDTradePushListener)
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_var_kw or "on_order_hint" in sig.parameters:
                    init_kwargs["on_order_hint"] = on_order_hint
            except (TypeError, ValueError):
                init_kwargs["on_order_hint"] = on_order_hint
        listener = OpenDTradePushListener(**init_kwargs)
    return _FutuBrokerTradePushAdapter(listener)


__all__ = [
    "PluginUnavailableError",
    "ProviderQuoteSessionPool",
    "classify_market_error",
    "fetch_symbol_with_provider",
    "is_market_rate_limit_error",
    "market_data_source",
    "new_option_query_cache",
    "open_broker_settlement_ports",
    "open_broker_trade_history_port",
    "open_broker_trade_push_port",
    "open_quote_session_pool",
    "override_market_provider_for_test",
    "own_provider_worker_scope",
    "project_market_quote_route_offline",
    "rate_limited_market_call",
    "require_broker_portfolio_port",
    "require_market_quote_port",
    "require_option_chain_port",
    "resolve_market_data_provider_name",
    "resolve_market_quote_port",
    "resolve_option_chain_port",
    "retry_quote_call",
    "unavailable_underlier_observation",
]
