"""Broker trade history and live trade push port protocols."""
from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class DealAccountEnrichmentResult:
    """Neutral result returned by BrokerTradeHistoryPort.enrich_deal_account_identity."""

    payload: dict[str, Any]
    diagnostics: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class BrokerTradeHistoryPort(Protocol):
    """Narrow protocol for read-only historical deals, orders, fees, and settlement receipts."""

    broker_id: str

    def fetch_history_deals(
        self,
        *,
        physical_account_ids: Sequence[str],
        lookback_hours: float,
        now: datetime | None = None,
        targeted_deals: Sequence[Mapping[str, str]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]: ...

    def fetch_history_deals_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        start: str,
        end: str,
    ) -> Mapping[str, Any]: ...

    def fetch_history_orders_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        start: str,
        end: str,
    ) -> Mapping[str, Any]: ...

    def fetch_attribution_evidence(
        self,
        *,
        physical_account_id: str,
        start_ms: int,
    ) -> dict[str, Any]: ...

    def probe_order_hint(
        self,
        *,
        physical_account_id: str,
        order_id: str,
    ) -> dict[str, Any]: ...

    def fetch_terminal_orders(
        self,
        *,
        physical_account_id: str,
        order_ids: Sequence[str],
        start: str,
        end: str,
        exact: bool = False,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]: ...

    def fetch_order_fees(
        self,
        *,
        physical_account_id: str,
        order_ids: Sequence[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]: ...

    def enrich_deal_account_identity(
        self,
        payload: Mapping[str, Any],
        *,
        cfg: Mapping[str, Any] | None = None,
        physical_account_ids: Sequence[str] | None = None,
        symbol_aliases: Mapping[str, Any] | None = None,
    ) -> DealAccountEnrichmentResult: ...

    def release_idle(self, *, idle_before: float) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class BrokerTradePushPort(Protocol):
    """Narrow protocol for live broker trade-push streaming and health monitoring."""

    broker_id: str

    def start(
        self,
        *,
        cancel_event: threading.Event | None = None,
        on_wait: Callable[[], None] | None = None,
    ) -> None: ...

    def check_health(self) -> None: ...

    def close(self) -> None: ...


__all__ = [
    "BrokerTradeHistoryPort",
    "BrokerTradePushPort",
    "DealAccountEnrichmentResult",
]
