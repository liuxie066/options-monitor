"""Broker portfolio port protocol and neutral option position snapshot DTO."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class BrokerOptionPositionSnapshot:
    """Neutral broker option position snapshot replacing vendor-named snapshot types."""

    provider: str
    broker_id: str
    account: str
    market: str
    environment: str
    account_fingerprint: str
    observed_at_utc: str
    snapshot_id: str
    complete: bool
    refresh_cache: bool
    rows: tuple[Mapping[str, Any], ...]
    trading_days: tuple[date, ...]
    error_code: str | None = None
    error_message: str | None = None
    snapshot_input: Mapping[str, Any] = field(default_factory=dict)

    def public_source_snapshot(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "snapshot_id": self.snapshot_id,
            "observed_at_utc": self.observed_at_utc,
            "complete": self.complete,
            "refresh_cache": self.refresh_cache,
            "account_fingerprint": self.account_fingerprint,
            "environment": self.environment,
            "market": self.market,
        }


@runtime_checkable
class BrokerPortfolioPort(Protocol):
    """Narrow protocol for read-only broker portfolio, cash-flow, and position snapshots."""

    broker_id: str

    def fetch_portfolio_context(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str | None,
        **options: Any,
    ) -> dict[str, Any]: ...

    def fetch_option_positions_snapshot(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        market: str,
        calendar_start: date | None = None,
        calendar_end: date | None = None,
    ) -> BrokerOptionPositionSnapshot: ...

    def fetch_daily_cash_flows(
        self,
        *,
        physical_account_id: str,
        environment: str,
        clearing_date: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]: ...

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
    ) -> Mapping[str, Any]: ...

    def fetch_fresh_positions_receipt(
        self,
        *,
        physical_account_id: str,
        environment: str,
        refresh_cache: bool = True,
    ) -> Mapping[str, Any]: ...

    def release_idle(self, *, idle_before: float) -> None: ...

    def close(self) -> None: ...


__all__ = [
    "BrokerOptionPositionSnapshot",
    "BrokerPortfolioPort",
]
