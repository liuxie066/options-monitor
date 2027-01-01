from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from domain.domain.ledger.position_fields import norm_symbol
from src.application.provider_admission import resolve_market_quote_port
from src.ports.market_quote import MarketQuoteRoute
from src.application.opend_fetch_config import resolve_opend_fetch_limits
from src.application.opend_utils import normalize_underlier
from src.application.opening_quote_evidence import (
    stock_valuation_quote_unavailable_reason as assigned_stock_quote_unavailable_reason,
)


@dataclass(frozen=True)
class AssignedStockQuoteRefreshResult:
    quote_snapshots: list[dict[str, Any]]
    diagnostics: dict[str, Any]
    warnings: list[str]


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _positive_int(value: Any) -> int:
    try:
        out = int(float(value or 0))
    except Exception:
        return 0
    return max(0, out)


def _open_symbols(rows: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _positive_int(row.get("shares_remaining")) <= 0:
            continue
        symbol = norm_symbol(row.get("symbol") or "")
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        out.append(symbol)
    return out



def refresh_assigned_stock_quote_snapshots(
    lifecycle_rows: list[dict[str, Any]],
    *,
    cfg: Mapping[str, Any] | Any,
    account: str | None = None,
    host: str | None = None,
    port: int | None = None,
    base_dir: Path | None = None,
    state_base_dir: Path | None = None,
    now_ms: Callable[[], int] = _now_ms,
) -> AssignedStockQuoteRefreshResult:
    """Fetch qualified stock valuation quotes for open assigned-stock lots.

    Closed-market prices are never relabelled as fresh snapshots.
    The returned snapshots are valuation inputs only. They are not persisted and
    do not alter trade events, assigned-stock events, or projections.
    """

    symbols = _open_symbols(lifecycle_rows)
    diagnostics: dict[str, Any] = {
        "enabled": True,
        "quote_source": "opend_realtime",
        "requested_symbols": symbols,
        "refreshed_symbols": [],
        "received_symbols": [],
        "qualified_symbols": [],
        "observation_status": {},
        "missing_symbols": [],
        "errors": [],
    }
    if not symbols:
        diagnostics["status"] = "skipped_no_open_assigned_stock"
        return AssignedStockQuoteRefreshResult([], diagnostics, [])

    config = dict(cfg) if isinstance(cfg, Mapping) else {}
    quote_port = resolve_market_quote_port(config)
    provider_name = quote_port.provider_name
    quote_source = "opend_realtime" if provider_name == "opend" else f"{provider_name}_realtime"
    diagnostics["quote_source"] = quote_source
    quote_route = quote_port.resolve_route(config)
    route_host = quote_route.opaque_binding.get("host")
    route_port = quote_route.opaque_binding.get("port")
    explicit_override = host is not None or port is not None
    neutral_non_opend_route = (not explicit_override) and provider_name != "opend" and quote_route.ok
    if host is not None and port is not None:
        effective_host = str(host).strip()
        try:
            effective_port = int(port)
        except Exception:
            effective_port = 0
    elif explicit_override:
        effective_host = str(host if host is not None else route_host or "").strip()
        try:
            effective_port = int(port if port is not None else route_port or 0)
        except Exception:
            effective_port = 0
    else:
        effective_host = str(route_host or "").strip()
        effective_port = int(route_port or 0)
    diagnostics["route_source"] = (
        "explicit_diagnostic_override" if explicit_override else "canonical_fetch_binding"
    )
    if not neutral_non_opend_route and (
        not effective_host or effective_port <= 0 or (
            explicit_override and (host is None or port is None) and not quote_route.ok
        ) or (not explicit_override and not quote_route.ok)
    ):
        diagnostics["status"] = "source_unavailable"
        diagnostics["missing_symbols"] = list(symbols)
        diagnostics["errors"].append(
            {
                "stage": "route",
                "error_code": "FUTU_QUOTE_ROUTE_UNAVAILABLE",
                "message": "canonical Futu quote route is missing or conflicting",
            }
        )
        return AssignedStockQuoteRefreshResult(
            [], diagnostics, ["assigned stock quote refresh unavailable: canonical Futu quote route"]
        )
    effective_base_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
    effective_state_base_dir = Path(state_base_dir) if state_base_dir is not None else effective_base_dir
    fetch_limits = resolve_opend_fetch_limits(config)
    limits = fetch_limits.market_snapshot
    if effective_host:
        diagnostics["host"] = effective_host
    if effective_port > 0:
        diagnostics["port"] = effective_port

    effective_route = (
        quote_route
        if neutral_non_opend_route
        else MarketQuoteRoute(
            provider=provider_name,
            source=quote_port.source_name(),
            status="ok",
            route_key=quote_route.route_key if not explicit_override else f"{effective_host}:{effective_port}",
            opaque_binding={"host": effective_host, "port": effective_port},
        )
    )
    try:
        gateway = quote_port.open_session(
            effective_route,
            chain_cache=False,
        )
    except Exception as exc:
        diagnostics["status"] = "source_unavailable"
        for symbol in symbols:
            diagnostics["missing_symbols"].append(symbol)
        diagnostics["errors"].append(
            {
                "stage": "gateway",
                "error_code": type(exc).__name__,
                "message": str(exc),
            }
        )
        warnings = [f"assigned stock quote refresh failed: {type(exc).__name__}: {exc}"]
        return AssignedStockQuoteRefreshResult([], diagnostics, warnings)

    quote_snapshots: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    calendars: dict[str, Any] = {}
    try:
        for symbol in symbols:
            try:
                underlier = normalize_underlier(symbol, base_dir=effective_base_dir)
                observations = quote_port.get_underlier_observations(
                    gateway, [underlier.code], market=underlier.market,
                    base_dir=effective_state_base_dir, snapshot_limit=limits,
                    snapshot_batch_size=1,
                )
                observation = observations.get(underlier.code)
                if observation is None:
                    diagnostics["missing_symbols"].append(symbol)
                    errors.append({'stage': 'underlier_snapshot', 'code': symbol,
                                   'error_code': 'underlier_observation_missing'})
                    continue
                evidence = observation.to_dict()
                diagnostics['received_symbols'].append(symbol)
                diagnostics['observation_status'][symbol] = {
                    key: evidence.get(key) for key in ('status', 'reason_code', 'market_state', 'observed_at_utc')}
                snapshot = quote_port.get_stock_valuation_quote(
                    gateway, symbol=symbol, underlier=underlier, observation=observation,
                    base_dir=effective_state_base_dir, calendar_cache=calendars,
                    history_limit=fetch_limits.history_kline, now_ms=now_ms,
                )
                reason = assigned_stock_quote_unavailable_reason(snapshot, int(now_ms()))
                if reason is None:
                    quote_snapshots.append(snapshot)
                    diagnostics['qualified_symbols'].append(symbol)
                    diagnostics["refreshed_symbols"].append(symbol)
                else:
                    diagnostics['missing_symbols'].append(symbol)
                    errors.append({'stage': 'quote_qualification', 'code': symbol, 'error_code': reason})
            except Exception as exc:
                errors.append(
                    {
                        "stage": "underlier_snapshot",
                        "code": symbol,
                        "error_code": type(exc).__name__,
                        "message": str(exc),
                    }
                )
                diagnostics["missing_symbols"].append(symbol)
    finally:
        try:
            gateway.close()
        except Exception:
            pass

    diagnostics["errors"] = errors
    diagnostics["quote_count"] = len(quote_snapshots)
    usable = diagnostics['qualified_symbols']
    diagnostics["status"] = ('partial' if diagnostics['missing_symbols'] else 'ok') if usable else "missing_quote"
    warnings: list[str] = []
    if diagnostics["missing_symbols"]:
        warnings.append(
            "assigned stock quote refresh missing: "
            + ", ".join(str(symbol) for symbol in diagnostics["missing_symbols"])
        )
    return AssignedStockQuoteRefreshResult(quote_snapshots, diagnostics, warnings)


__all__ = ["AssignedStockQuoteRefreshResult", "refresh_assigned_stock_quote_snapshots"]


def assigned_stock_quote_is_usable(
    snapshot: Mapping[str, Any], valuation_at_ms: int, *, expected_currency: str | None = None,
) -> bool:
    return assigned_stock_quote_unavailable_reason(snapshot, valuation_at_ms, expected_currency=expected_currency) is None
