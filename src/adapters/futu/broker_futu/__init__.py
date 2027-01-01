"""Built-in Futu broker capability; independent from market-opend admission."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, datetime
import inspect
import logging
import threading
from typing import Any

from src.application.account_config import ACCOUNT_TYPE_FUTU
from src.application.broker_identity import (
    infer_futu_broker_settings_offline,
    normalize_broker_environment,
)
from src.application.plugin_runtime import require_plugin
from src.infrastructure.fetch_control import check_fetch_control
from src.ports.broker_portfolio import BrokerOptionPositionSnapshot
from src.ports.broker_trade import DealAccountEnrichmentResult
from src.ports.errors import (
    PortAuthRequiredError,
    PortCancelledError,
    PortDataInvalidError,
    PortError,
    PortErrorCode,
    PortRateLimitError,
    PortRouteUnavailableError,
)
from src.ports.market_quote import MarketQuoteRoute

LOG = logging.getLogger(__name__)


def resolve_portfolio_provider(futu_provider: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    return futu_provider


def build_ready_broker_gateway(
    *,
    expected_account_ids: Iterable[str],
    trd_env: str,
    host: str = "127.0.0.1",
    port: int = 11111,
    is_option_chain_cache_enabled: bool = False,
    backend_cls: Any | None = None,
    client_cls: Any | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Build a gateway and verify only broker identity/readiness."""
    from src.adapters.futu import gateway as futu_gateway

    check_fetch_control(deadline, cancelled)
    gateway = futu_gateway.build_futu_gateway(
        host=host,
        port=port,
        is_option_chain_cache_enabled=is_option_chain_cache_enabled,
        backend_cls=backend_cls,
        client_cls=client_cls,
    )
    try:
        gateway.ensure_broker_ready(
            expected_account_ids=expected_account_ids,
            trd_env=trd_env,
            **(
                {"deadline": deadline, "cancelled": cancelled}
                if deadline is not None or cancelled is not None
                else {}
            ),
        )
        check_fetch_control(deadline, cancelled)
        return gateway
    except BaseException as exc:
        cleanup_errors: list[str] = []
        try:
            gateway.close()
        except Exception as close_exc:
            detail = f"broker_gateway.close() failed: {type(close_exc).__name__}: {close_exc}"
            cleanup_errors.append(detail)
            LOG.warning("[broker_futu] %s (original=%s: %s)", detail, type(exc).__name__, exc)
        recorded = getattr(gateway, "last_close_errors", None)
        if isinstance(recorded, (list, tuple)):
            for item in recorded:
                text = str(item or "").strip()
                if text and text not in cleanup_errors:
                    cleanup_errors.append(text)
        if cleanup_errors:
            try:
                setattr(exc, "cleanup_error", "; ".join(cleanup_errors))
            except Exception:
                pass
        raise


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


class FutuBrokerPortfolioAdapter:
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
        from src.adapters.futu import gateway as futu_gateway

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
            from src.adapters.futu.portfolio_context import fetch_futu_portfolio_context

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
        from src.adapters.futu.position_adapter import OpenDOptionPositionAdapter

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
        from src.adapters.futu.portfolio_context import fetch_futu_daily_cash_flows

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
        from src.adapters.futu.portfolio_context import fetch_futu_fresh_cash_balance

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


class FutuBrokerTradeHistoryAdapter:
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
            from src.adapters.futu.history_deals import OpenDHistoryDealClient

            self._history_client = OpenDHistoryDealClient(host=self._host, port=self._port)
            self._owned_history_client = True
        return self._history_client

    def _gateway(self, *, physical_account_id: str, environment: str) -> Any:
        if self._receipt_gateway is not None:
            return self._receipt_gateway
        from src.adapters.futu import gateway as futu_gateway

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
        from src.adapters.futu.gateway import FutuGatewayRateLimitError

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
        from src.adapters.futu.detail_lookup import (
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


class FutuBrokerTradePushAdapter:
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
        from src.adapters.futu.trade_push import (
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
        from src.adapters.futu.trade_push import TradeIntakeAuthRequired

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


def create_broker_portfolio_port(
    *,
    plugin: Any,
    config: Mapping[str, Any],
    account: str | None = None,
    futu_provider: Callable[..., dict[str, Any]] | None = None,
    gateway: Any | None = None,
    route_binding: Mapping[str, Any] | None = None,
    eager_ready_account_ids: Sequence[str] | None = None,
    eager_ready_environment: str | None = None,
    eager_ready_route: Mapping[str, Any] | None = None,
    eager_ready_deadline: float | None = None,
    eager_ready_cancelled: Callable[[], bool] | None = None,
) -> FutuBrokerPortfolioAdapter:
    adapter = FutuBrokerPortfolioAdapter(
        plugin=plugin,
        config=config,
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


def create_broker_trade_history_port(
    *,
    plugin: Any,
    config: Mapping[str, Any] | None = None,
    account: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    history_client: Any | None = None,
    receipt_gateway: Any | None = None,
    eager_receipt_gateway: bool = False,
) -> FutuBrokerTradeHistoryAdapter:
    host, port = _extract_broker_host_port(route_binding, config=config, account=account)
    owned_history = history_client is None
    if history_client is None:
        from src.adapters.futu.history_deals import OpenDHistoryDealClient

        history_client = OpenDHistoryDealClient(host=host, port=port)
    owned_receipt = False
    if receipt_gateway is None and eager_receipt_gateway:
        from src.adapters.futu.gateway import build_futu_gateway

        receipt_gateway = build_futu_gateway(
            host=host,
            port=port,
            is_option_chain_cache_enabled=False,
        )
        owned_receipt = True
    adapter = FutuBrokerTradeHistoryAdapter(
        host=host,
        port=port,
        history_client=history_client,
        receipt_gateway=receipt_gateway,
        plugin=plugin,
    )
    adapter._owned_history_client = owned_history
    adapter._owned_receipt_gateway = owned_receipt
    return adapter


def create_broker_settlement_ports(
    *,
    plugin: Any,
    config: Mapping[str, Any] | None = None,
    account: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    eager_receipt_gateway: bool = True,
) -> tuple[FutuBrokerTradeHistoryAdapter, FutuBrokerPortfolioAdapter]:
    host, port = _extract_broker_host_port(route_binding, config=config, account=account)
    shared_gateway = None
    if eager_receipt_gateway:
        from src.adapters.futu.gateway import build_futu_gateway

        shared_gateway = build_futu_gateway(
            host=host,
            port=port,
            is_option_chain_cache_enabled=False,
        )
    from src.adapters.futu.history_deals import OpenDHistoryDealClient

    history_client = OpenDHistoryDealClient(host=host, port=port)
    history_adapter = FutuBrokerTradeHistoryAdapter(
        host=host,
        port=port,
        history_client=history_client,
        receipt_gateway=shared_gateway,
        plugin=plugin,
    )
    history_adapter._owned_history_client = True
    history_adapter._owned_receipt_gateway = shared_gateway is not None
    portfolio_adapter = FutuBrokerPortfolioAdapter(
        plugin=plugin,
        config=config,
        account=account,
        gateway=shared_gateway,
        route_binding={"host": host, "port": port},
    )
    portfolio_adapter._owned_gateway = False
    return history_adapter, portfolio_adapter


def create_broker_trade_push_port(
    *,
    config: Mapping[str, Any] | None = None,
    account: str | None = None,
    route_binding: Mapping[str, Any] | None = None,
    on_deal: Callable[[dict[str, Any]], None],
    on_order_hint: Callable[[dict[str, str]], None] | None = None,
    listener: Any | None = None,
) -> FutuBrokerTradePushAdapter:
    if listener is None:
        from src.adapters.futu.trade_push import OpenDTradePushListener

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
    return FutuBrokerTradePushAdapter(listener)


__all__ = [
    "FutuBrokerPortfolioAdapter",
    "FutuBrokerTradeHistoryAdapter",
    "FutuBrokerTradePushAdapter",
    "build_ready_broker_gateway",
    "create_broker_portfolio_port",
    "create_broker_settlement_ports",
    "create_broker_trade_history_port",
    "create_broker_trade_push_port",
    "resolve_portfolio_provider",
]
