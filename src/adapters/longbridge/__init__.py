"""Built-in read-only Longbridge broker adapter package (zero Futu/OpenD imports)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date
from typing import Any

from src.adapters.longbridge.gateway import (
    ACCOUNT_IDENTITY_ERROR,
    LongbridgeGateway,
    credential_binding_fingerprint,
)
from src.application.account_config import ACCOUNT_TYPE_LONGBRIDGE
from src.ports.broker_portfolio import BrokerOptionPositionSnapshot
from src.ports.errors import PortCapabilityUnavailableError, PortErrorCode


def resolve_portfolio_provider() -> Callable[..., dict[str, Any]]:
    from src.adapters.longbridge.portfolio_context import fetch_longbridge_portfolio_context

    return fetch_longbridge_portfolio_context


class LongbridgeBrokerPortfolioAdapter:
    """Real Longbridge BrokerPortfolioPort adapter backed by built-in broker-longbridge capability."""

    broker_id = ACCOUNT_TYPE_LONGBRIDGE

    def __init__(self, *, plugin: Any | None = None) -> None:
        self._plugin = plugin

    def fetch_portfolio_context(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str | None,
        **options: Any,
    ) -> dict[str, Any]:
        provider = (
            self._plugin.resolve_portfolio_provider()
            if self._plugin is not None and hasattr(self._plugin, "resolve_portfolio_provider")
            else resolve_portfolio_provider()
        )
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


def create_broker_portfolio_port(*, plugin: Any | None = None) -> LongbridgeBrokerPortfolioAdapter:
    return LongbridgeBrokerPortfolioAdapter(plugin=plugin)


__all__ = [
    "ACCOUNT_IDENTITY_ERROR",
    "LongbridgeBrokerPortfolioAdapter",
    "LongbridgeGateway",
    "create_broker_portfolio_port",
    "credential_binding_fingerprint",
    "resolve_portfolio_provider",
]
