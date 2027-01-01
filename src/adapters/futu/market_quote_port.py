"""Acyclic leaf OpenD MarketQuotePort adapter and session wrapper.

This module intentionally has zero imports from ``src.adapters.futu.market_opend``,
``src.adapters.futu.symbol_fetching``, or ``src.application.provider_admission``
so both ``market_opend`` and standalone ``symbol_fetching`` can use it without
introducing module cycles.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.application.broker_identity import infer_futu_broker_settings_offline
from src.application.plugin_runtime import require_plugin
from src.infrastructure.fetch_control import check_fetch_control
from src.infrastructure.tabular_records import dataframe_records
from src.ports.errors import PortDataInvalidError
from src.ports.market_quote import (
    HistoricalCloseSeries,
    MarketQuoteRoute,
    MarketQuoteSession,
    OptionSnapshotBatch,
    TradingCalendarReceipt,
)


def _extract_gateway(session: Any) -> Any:
    """Unwrap an OpenD quote session to its underlying gateway inside the adapter."""
    if isinstance(session, OpenDMarketQuoteSession):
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


class OpenDMarketQuoteSession:
    """Adapter-owned quote session wrapping an OpenD quote gateway."""

    def __init__(self, gateway: Any, *, owned: bool = True) -> None:
        self._gateway = gateway
        self._owned = owned

    @property
    def raw_session(self) -> Any:
        return self._gateway

    @property
    def supports_batched_chain_window(self) -> bool:
        from src.adapters.futu.gateway import FutuGateway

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

    def __enter__(self) -> OpenDMarketQuoteSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._gateway, name)


class OpenDMarketQuoteAdapter:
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
            return OpenDMarketQuoteSession(gw, owned=False)
        if "is_option_chain_cache_enabled" not in kwargs:
            kwargs["is_option_chain_cache_enabled"] = bool(chain_cache)
        kwargs.pop("chain_cache", None)
        gw = provider.open_quote_gateway(**kwargs)
        return OpenDMarketQuoteSession(gw, owned=True)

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
            from src.adapters.futu import market_snapshot_fetching as _omf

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
        from src.adapters.futu.market_snapshot_fetching import fetch_option_snapshots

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
        from src.adapters.futu.call_coordinator import rate_limited_opend_call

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
                    result = rate_limited_opend_call(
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


__all__ = [
    "OpenDMarketQuoteAdapter",
    "OpenDMarketQuoteSession",
    "_extract_gateway",
    "_extract_host_port",
    "_wrap_opend_route",
]
