"""Market quote port protocol and neutral DTOs."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Literal, Protocol, runtime_checkable


def _require_nonempty_source(source: str) -> str:
    normalized = str(source or "").strip()
    if not normalized:
        raise ValueError("source must be a non-empty string")
    return normalized


@dataclass(frozen=True)
class MarketQuoteRoute:
    provider: str
    source: str
    status: Literal["ok", "missing", "conflict"]
    route_key: str | None = None
    errors: tuple[str, ...] = ()
    opaque_binding: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_nonempty_source(self.provider)
        _require_nonempty_source(self.source)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def isolation_key(self) -> tuple[Any, ...]:
        """Stable neutral key isolating distinct routes without requiring host/port."""
        if self.route_key is not None and str(self.route_key).strip():
            return (self.provider, self.source, "route_key", str(self.route_key).strip())
        if isinstance(self.opaque_binding, Mapping) and self.opaque_binding:
            items = tuple(sorted((str(k), repr(v)) for k, v in self.opaque_binding.items()))
            return (self.provider, self.source, "binding", items)
        return (self.provider, self.source, "default")

    def neutral_route_key(self) -> str:
        """Stable neutral route identity for plans and seals without exposing opaque bindings."""
        if self.route_key is not None and str(self.route_key).strip():
            return str(self.route_key).strip()
        if isinstance(self.opaque_binding, Mapping) and self.opaque_binding:
            canonical = json.dumps(
                sorted((str(k), repr(v)) for k, v in self.opaque_binding.items()),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            return "opaque:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        return "default"


@runtime_checkable
class MarketQuoteSession(Protocol):
    """Minimal lifecycle session for market-data quote queries."""

    def close(self) -> None: ...

    def release_idle(self, *, idle_before: float) -> None: ...


@dataclass(frozen=True)
class StockSpotQuote:
    source: str
    code: str
    price: float | None
    observed_at_utc: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)


@dataclass(frozen=True)
class HistoricalCloseSeries:
    source: str
    code: str
    autype: str
    rows: tuple[Mapping[str, Any], ...]
    pagination_complete: bool
    received_at_ms: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)


@dataclass(frozen=True)
class TradingCalendarReceipt:
    source: str
    market: str
    start: str
    end: str
    coverage_complete: bool
    pagination_complete: bool
    page_count: int
    rows: tuple[Mapping[str, Any], ...]
    retcode: int | str | None = 0
    error_code: str | None = None
    error_message: str | None = None
    error_class: str | None = None
    provider_code: str | None = None
    retry_after_ms: int | None = None
    stale: bool = False
    fallback_cache: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source": self.source,
            "market": self.market,
            "start": self.start,
            "end": self.end,
            "coverage_complete": self.coverage_complete,
            "pagination_complete": self.pagination_complete,
            "page_count": self.page_count,
            "rows": [dict(row) for row in self.rows],
            "retcode": self.retcode,
            "stale": self.stale,
            "fallback_cache": self.fallback_cache,
        }
        if self.error_code is not None:
            payload["error_code"] = self.error_code
        if self.error_message is not None:
            payload["error_message"] = self.error_message
            payload["error"] = self.error_message
        if self.error_class is not None:
            payload["error_class"] = self.error_class
        if self.provider_code is not None:
            payload["provider_code"] = self.provider_code
        if self.retry_after_ms is not None:
            payload["retry_after_ms"] = self.retry_after_ms
        return payload


@dataclass(frozen=True)
class OptionSnapshotBatch:
    source: str
    snap_map: Mapping[str, Mapping[str, Any]]
    requested_codes: frozenset[str]
    returned_codes: frozenset[str]
    missing_codes: frozenset[str]
    unexpected_codes: frozenset[str]
    complete: bool
    observed_at_utc: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)


@runtime_checkable
class MarketQuotePort(Protocol):
    """Narrow protocol for market snapshots, historical closes, and trading calendars."""

    provider_name: str

    def source_name(self, *, legacy_alias: str | None = None) -> str: ...

    def resolve_route(
        self,
        config: Mapping[str, Any],
        *,
        market: str | None = None,
        symbol: str | None = None,
        config_key: str | None = None,
    ) -> MarketQuoteRoute: ...

    def open_session(
        self,
        route: MarketQuoteRoute | None = None,
        *,
        config: Mapping[str, Any] | None = None,
        pool: Any | None = None,
        chain_cache: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> MarketQuoteSession: ...

    def get_underlier_observation(
        self,
        symbol: str,
        *,
        route: MarketQuoteRoute | None = None,
        **options: Any,
    ) -> Any: ...

    def get_underlier_observations(
        self,
        session: MarketQuoteSession,
        codes: Sequence[str],
        *,
        market: str,
        **options: Any,
    ) -> Mapping[str, Any]: ...

    def get_stock_valuation_quote(
        self,
        session: MarketQuoteSession,
        *,
        symbol: str,
        underlier: Any,
        observation: Any,
        **options: Any,
    ) -> Mapping[str, Any]: ...

    def fetch_option_snapshots(
        self,
        session: MarketQuoteSession,
        option_codes: Sequence[str],
        **options: Any,
    ) -> OptionSnapshotBatch: ...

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
    ) -> HistoricalCloseSeries: ...

    def get_trading_days(
        self,
        session: MarketQuoteSession,
        *,
        market: str,
        start: str,
        end: str,
        **controls: Any,
    ) -> TradingCalendarReceipt: ...

    def get_market_state(
        self,
        session: MarketQuoteSession,
        codes: Sequence[str],
        **controls: Any,
    ) -> Sequence[Mapping[str, Any]]: ...

    def get_quote_rights(
        self,
        session: MarketQuoteSession,
        *,
        market: str,
        **controls: Any,
    ) -> Mapping[str, Any]: ...

    def prefetch_earnings_calendars(self, **options: Any) -> Mapping[str, Any]: ...

    def fetch_earnings_calendar(self, **options: Any) -> Mapping[str, Any]: ...


__all__ = [
    "HistoricalCloseSeries",
    "MarketQuotePort",
    "MarketQuoteRoute",
    "MarketQuoteSession",
    "OptionSnapshotBatch",
    "StockSpotQuote",
    "TradingCalendarReceipt",
]
