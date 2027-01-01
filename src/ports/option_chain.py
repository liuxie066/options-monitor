"""Option chain port protocol and neutral DTOs."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
import time
from typing import Any, Literal, Protocol, runtime_checkable

from src.ports.market_quote import MarketQuoteRoute, MarketQuoteSession


ExpirationOutcome = Literal[
    "success_rows",
    "success_empty",
    "provider_error",
    "parse_error",
]


def _require_nonempty_source(source: str) -> str:
    normalized = str(source or "").strip()
    if not normalized:
        raise ValueError("source must be a non-empty string")
    return normalized


@dataclass(frozen=True)
class OptionExpirationDiscovery:
    source: str
    symbol: str
    outcome: ExpirationOutcome
    expirations: tuple[str, ...]
    reason_code: str | None
    observed_at_utc: str | None
    completed_at_utc: str
    request_identity: Mapping[str, Any] = field(default_factory=dict)
    error: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)

    @property
    def complete(self) -> bool:
        return self.outcome in {"success_rows", "success_empty"}

    def to_debug_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "symbol": self.symbol,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "expirations": list(self.expirations),
            "observed_at_utc": self.observed_at_utc,
            "completed_at_utc": self.completed_at_utc,
            "request_identity": dict(self.request_identity),
            "error": self.error,
        }


@dataclass(frozen=True)
class OptionChainQuery:
    symbol: str
    underlier_code: str
    expirations: tuple[str, ...]
    option_types: str = "put,call"
    strike_windows: Mapping[str, Any] | None = None
    base_dir: Path | None = None
    asof_date: str | None = None
    freshness_policy: str = "cache_first"
    chain_cache: bool = True
    route: MarketQuoteRoute | None = None
    extra_options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OptionChainResult:
    source: str
    rows: tuple[Mapping[str, Any], ...]
    status: str
    source_outcome: str
    from_cache_expirations: tuple[str, ...] = ()
    fetched_expirations: tuple[str, ...] = ()
    error_code: str | None = None
    errors: tuple[Mapping[str, Any], ...] = ()
    expiration_statuses: Mapping[str, str] = field(default_factory=dict)
    source_observed_at: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require_nonempty_source(self.source)


@dataclass(frozen=True)
class SymbolOptionChainRequest:
    """Neutral request for single-symbol option chain + contract quote fetching."""

    symbol: str
    out_csv: Path | None = None
    market_data_provider: str = "opend"
    route: MarketQuoteRoute | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)


class OptionQueryCache:
    """Neutral in-memory cache handle for option chain queries within one run."""

    def __init__(self, entries: Mapping[str, Any] | None = None) -> None:
        self._entries: dict[str, Any] = dict(entries or {})
        self.underliers: dict[tuple[Any, ...], Any] = {}
        self.expirations: dict[tuple[Any, ...], list[str]] = {}
        self.chains: dict[tuple[Any, ...], tuple[list[dict[str, Any]], str]] = {}
        self.snapshots: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.history: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.chain_units: set[tuple[Any, ...]] = set()
        self.quote_units: set[tuple[Any, ...]] = set()
        self.reuse_hits: int = 0
        self.diagnostics: dict[str, Any] = {
            "phase_ms": {},
            "provider_calls": {},
            "retry_count": 0,
            "reuse_hits": 0,
        }

    def record_phase(self, name: str, started: float) -> None:
        phases = self.diagnostics["phase_ms"]
        phases[name] = phases.get(name, 0.0) + (time.monotonic() - started) * 1000.0

    def record_call(self, endpoint: str) -> None:
        calls = self.diagnostics["provider_calls"]
        calls[endpoint] = calls.get(endpoint, 0) + 1

    def reserve_chain(self, key: tuple[Any, ...]) -> None:
        if key not in self.chain_units and len(self.chain_units) >= 50:
            raise ValueError("query_range_exceeded: more than 50 unique chain work units")
        self.chain_units.add(key)

    def reserve_quotes(self, identity: tuple[Any, ...], codes: list[str]) -> None:
        units = {(*identity, code) for code in codes}
        if len(self.quote_units | units) > 1000:
            raise ValueError("query_range_exceeded: more than 1000 unique quote contracts")
        self.quote_units.update(units)

    def get(self, key: str, default: Any = None) -> Any:
        return self._entries.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._entries[key] = value

    def clear(self) -> None:
        self._entries.clear()
        self.underliers.clear()
        self.expirations.clear()
        self.chains.clear()
        self.snapshots.clear()
        self.history.clear()
        self.chain_units.clear()
        self.quote_units.clear()
        self.reuse_hits = 0


@runtime_checkable
class OptionChainPort(Protocol):
    """Narrow protocol for option expiration discovery and chain/contract fetching."""

    provider_name: str

    def discover_expirations(
        self,
        symbol: str,
        *,
        route: MarketQuoteRoute | None = None,
        **options: Any,
    ) -> OptionExpirationDiscovery: ...

    def fetch_option_chains(
        self,
        query: OptionChainQuery,
        *,
        session: MarketQuoteSession | None = None,
    ) -> OptionChainResult: ...

    def fetch_symbol_chain(
        self,
        request: SymbolOptionChainRequest,
        **options: Any,
    ) -> Mapping[str, Any]: ...


__all__ = [
    "ExpirationOutcome",
    "OptionChainPort",
    "OptionChainQuery",
    "OptionChainResult",
    "OptionExpirationDiscovery",
    "OptionQueryCache",
    "SymbolOptionChainRequest",
]
