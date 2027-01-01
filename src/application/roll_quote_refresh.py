"""Point-of-use re-observation of roll quote evidence.

The scheduled evaluation is sealed to the scan-time required-data receipts.
Short-put roll advice keeps a 300s action window anchored on those receipts,
so a slow tick can spend most of the window before the candidate is sent.
This owner re-observes the same contract identities through the plan's own
market-data fetch route and returns fresh rows for the caller to overlay.

The rows keep the provider's own observation timestamps; no timestamp is
invented here. Refresh is best effort: an unavailable or empty symbol keeps
its sealed rows and reports a reason code so the caller can stay fail-closed.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from src.infrastructure.fetch_control import check_fetch_control

from domain.domain.fetch_source import normalize_fetch_source
from domain.domain.symbol_identity import symbol_market
from src.application.provider_admission import resolve_market_quote_port
from src.ports.market_quote import MarketQuoteRoute
from src.application.opend_utils import normalize_underlier
from src.application.required_data_fetching import (
    RequiredDataFetchRequest,
    execute_required_data_opend,
)


ROLL_QUOTE_REFRESH_SCHEMA = "roll_quote_refresh.v1"
# Mirrors the covered-call portfolio refresh threshold: re-observe only when
# the sealed evidence has consumed a meaningful part of the action window.
ROLL_QUOTE_REFRESH_MIN_AGE_SECONDS = 120


def _timestamp(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _received_after(received: datetime, rows: list[Mapping[str, Any]]) -> datetime:
    """Keep the receipt coherent with a provider clock ahead of the local one."""
    observed = [
        value
        for row in rows
        for field in ("snapshot_received_at_utc", "spot_observed_at_utc")
        if (value := _timestamp(row.get(field))) is not None
    ]
    return max([received, *observed])


def _quote_rights_receipt(
    provider: Any, gateway: Any, *, market: str, received: datetime,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    try:
        response = provider.get_quote_rights(gateway, market=market, **controls)
    except Exception:
        check_fetch_control(deadline, cancelled)
        return None
    check_fetch_control(deadline, cancelled)
    if not isinstance(response, Mapping) or response.get("market") != market:
        return None
    allowed = {"LV1", "LV2", "LV3", "BMP", "NO", "SF"}
    rights = {
        "quote_rights_status": (
            "ok" if response.get("status") == "ok" else "unavailable"
        ),
        "quote_rights_market": market,
    }
    for scope in ("underlier", "option"):
        value = str(response.get(f"{scope}_right") or "").upper()
        rights[f"quote_rights_{scope}"] = value if value in allowed else "UNKNOWN"
    rights["quote_rights_received_at_utc"] = received.isoformat()
    return rights


def _market_state_receipt_from_rows(
    rows: Any, *, code: str, received: datetime,
) -> dict[str, Any] | None:
    matching = [
        row
        for row in rows or []
        if isinstance(row, Mapping) and str(row.get("code") or "") == code
    ]
    if len(matching) != 1:
        return None
    state = str(matching[0].get("market_state") or "").strip().upper()
    if not state:
        return None
    return {
        "market_state_after_snapshot": state,
        "market_state_received_at_utc": received.isoformat(),
    }


def _market_state_receipt(
    provider: Any, gateway: Any, *, symbol: str, received: datetime,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    try:
        code = normalize_underlier(symbol).code
        rows = provider.get_market_state(gateway, [code], **controls)
    except Exception:
        check_fetch_control(deadline, cancelled)
        return None
    check_fetch_control(deadline, cancelled)
    return _market_state_receipt_from_rows(rows, code=code, received=received)


def _unavailable_quote_rights_receipt(market: str) -> dict[str, Any]:
    return {
        "quote_rights_status": "unavailable",
        "quote_rights_market": market,
        "quote_rights_underlier": "UNKNOWN",
        "quote_rights_option": "UNKNOWN",
        "quote_rights_received_at_utc": None,
    }


def _unavailable_market_state_receipt() -> dict[str, Any]:
    return {
        "market_state_after_snapshot": None,
        "market_state_received_at_utc": None,
    }


def _normalize_refresh_source(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return normalize_fetch_source(text)


def _classify_refresh_payload_meta(
    payload: Mapping[str, Any],
    *,
    target_source: str,
    target_route_key: str | None,
    target_host: str,
    target_port: Any,
) -> str:
    """Validate route/source identity before payload status.

    Returns ``"route_mismatch"`` on missing/conflicting identity (which must
    invalidate stale frozen rights), ``"payload_error"`` when identity matches
    but the provider returned an error status (keeping ordinary failure policy),
    or ``"ok"`` when both identity and status are valid.
    """
    meta = payload.get("meta")
    if not isinstance(meta, Mapping):
        return "route_mismatch"
    observed_source = str(meta.get("source") or "").strip()
    if not observed_source or _normalize_refresh_source(observed_source) != _normalize_refresh_source(target_source):
        return "route_mismatch"
    if target_route_key is not None:
        observed_route_key = str(meta.get("route_key") or "").strip()
        if observed_route_key != target_route_key:
            return "route_mismatch"
    if target_host and target_port not in (None, ""):
        observed_host = str(meta.get("host") or "").strip()
        if observed_host and observed_host != target_host:
            return "route_mismatch"
        observed_port = meta.get("port")
        if observed_port not in (None, ""):
            if isinstance(observed_port, bool) or not isinstance(observed_port, int):
                return "route_mismatch"
            if observed_port != int(target_port):
                return "route_mismatch"
    status = str(meta.get("status") or "").strip().lower()
    if status and status != "ok":
        return "payload_error"
    return "ok"


def refresh_roll_quote_evidence(
    *,
    targets: list[Mapping[str, Any]],
    config: Mapping[str, Any],
    base_dir: Path,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Re-fetch the requested put contracts and their post-snapshot receipts.

    Phase 1 fetches and validates every target payload against its planned route
    and source binding. Phase 2 groups valid targets by ``(market, route)`` and
    observes market state and quote rights after the last snapshot in each group
    so ``rights_time >= snapshot_time`` holds without rewriting timestamps.
    """
    quote_port = resolve_market_quote_port(dict(config))
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    rows_by_symbol: dict[str, list[dict[str, Any]]] = {}
    market_state: dict[str, dict[str, Any]] = {}
    quote_rights_by_symbol: dict[str, dict[str, Any]] = {}
    reason_codes: list[str] = []
    reason_codes_by_symbol: dict[str, list[str]] = {}
    observations: list[datetime] = []
    refreshed_contracts = 0
    phase2_groups: dict[tuple[str, Any], list[tuple[str, MarketQuoteRoute, list[dict[str, Any]]]]] = {}

    def _add_reason(symbol_name: str | None, code: str) -> None:
        reason_codes.append(code)
        if symbol_name:
            reason_codes_by_symbol.setdefault(symbol_name, []).append(code)

    # Phase 1: fetch and strictly validate all requested symbols before observing group receipts.
    for target in targets:
        check_fetch_control(deadline, cancelled)
        symbol = str(target.get("symbol") or "").strip()
        expirations = [str(value) for value in target.get("expirations") or []]
        if not symbol or not expirations:
            _add_reason(symbol or None, "quote_refresh_target_invalid")
            continue
        market = str(symbol_market(symbol) or "").upper()
        target_route_key = str(target.get("route_key") or "").strip() or None
        target_host = str(target.get("host") or "").strip()
        target_port = target.get("port")
        default_source = (
            quote_port.source_name()
            if callable(getattr(quote_port, "source_name", None))
            else str(getattr(quote_port, "provider_name", "opend") or "opend")
        )
        target_source = str(target.get("source") or default_source).strip() or default_source
        is_opend = str(quote_port.provider_name or "opend").strip().lower() == "opend"
        opaque_binding: dict[str, Any] = (
            {"host": target_host or "127.0.0.1", "port": int(target_port or 11111)}
            if is_opend
            else (
                {"host": target_host, "port": int(target_port)}
                if target_host and target_port not in (None, "")
                else {}
            )
        )
        refresh_route = MarketQuoteRoute(
            provider=quote_port.provider_name,
            source=target_source,
            status="ok",
            route_key=target_route_key,
            opaque_binding=opaque_binding,
        )
        try:
            payload = execute_required_data_opend(
                base=Path(base_dir),
                request=RequiredDataFetchRequest(
                    symbol=symbol,
                    limit_expirations=max(1, len(expirations)),
                    host=target_host or ("127.0.0.1" if is_opend else ""),
                    port=int(target_port) if target_port not in (None, "") else (11111 if is_opend else 0),
                    option_types="put",
                    min_strike=target.get("min_strike"),
                    max_strike=target.get("max_strike"),
                    explicit_expirations=expirations,
                    trading_date=target.get("trading_date"),
                    chain_cache=True,
                    market_data_provider=quote_port.provider_name,
                    route=refresh_route,
                    deadline=deadline,
                    cancelled=cancelled,
                ),
            )
        except Exception:
            check_fetch_control(deadline, cancelled)
            _add_reason(symbol, "quote_refresh_failed")
            continue
        meta_status = (
            _classify_refresh_payload_meta(
                payload,
                target_source=target_source,
                target_route_key=target_route_key,
                target_host=target_host,
                target_port=target_port,
            )
            if isinstance(payload, Mapping)
            else "route_mismatch"
        )
        if meta_status == "route_mismatch":
            _add_reason(symbol, "quote_refresh_route_mismatch")
            quote_rights_by_symbol[symbol] = _unavailable_quote_rights_receipt(market)
            continue
        if meta_status == "payload_error":
            _add_reason(symbol, "quote_refresh_failed")
            continue
        rows = [
            dict(row)
            for row in payload.get("rows") or []
            if isinstance(row, Mapping)
            and str(row.get("expiration") or "") in expirations
            and str(row.get("option_type") or "").strip().lower() == "put"
        ]
        if not rows:
            _add_reason(symbol, "quote_refresh_empty")
            continue
        rows_by_symbol[symbol] = rows
        refreshed_contracts += len(rows)
        for row in rows:
            for field in ("snapshot_received_at_utc", "spot_observed_at_utc"):
                value = _timestamp(row.get(field))
                if value is not None:
                    observations.append(value)
        phase2_groups.setdefault(
            (market, refresh_route.isolation_key()), []
        ).append((symbol, refresh_route, rows))

    # Phase 2: observe market state per symbol and quote rights once per (market, route)
    # after all snapshots in the group have completed.
    for (market, _isolation_key), entries in phase2_groups.items():
        check_fetch_control(deadline, cancelled)
        group_route = entries[0][1]
        group_rows = [row for _sym, _route, sym_rows in entries for row in sym_rows]
        try:
            gateway = quote_port.open_session(group_route, **controls)
        except Exception:
            check_fetch_control(deadline, cancelled)
            gateway = None
        if gateway is None:
            for sym, _route, _sym_rows in entries:
                market_state[sym] = _unavailable_market_state_receipt()
                _add_reason(sym, "quote_refresh_state_unavailable")
                if market:
                    quote_rights_by_symbol[sym] = _unavailable_quote_rights_receipt(market)
                    _add_reason(sym, "quote_refresh_rights_unavailable")
            continue
        try:
            for sym, _route, sym_rows in entries:
                state_received = _received_after(datetime.now(timezone.utc), sym_rows)
                state = _market_state_receipt(
                    quote_port, gateway, symbol=sym, received=state_received,
                    deadline=deadline, cancelled=cancelled,
                )
                if state is not None:
                    market_state[sym] = state
                else:
                    market_state[sym] = _unavailable_market_state_receipt()
                    _add_reason(sym, "quote_refresh_state_unavailable")
            if market:
                rights_received = _received_after(datetime.now(timezone.utc), group_rows)
                rights = _quote_rights_receipt(
                    quote_port, gateway, market=market, received=rights_received,
                    deadline=deadline, cancelled=cancelled,
                )
                for sym, _route, _sym_rows in entries:
                    if rights is not None:
                        quote_rights_by_symbol[sym] = dict(rights)
                    else:
                        quote_rights_by_symbol[sym] = _unavailable_quote_rights_receipt(market)
                        _add_reason(sym, "quote_refresh_rights_unavailable")
        finally:
            try:
                gateway.close()
            except Exception:
                pass
    check_fetch_control(deadline, cancelled)
    if not rows_by_symbol:
        status = "unavailable"
    elif reason_codes:
        status = "partial"
    else:
        status = "refreshed"
    return {
        "schema_version": ROLL_QUOTE_REFRESH_SCHEMA,
        "status": status,
        "reason_codes": sorted(set(reason_codes)),
        "reason_codes_by_symbol": {
            sym: sorted(set(codes))
            for sym, codes in reason_codes_by_symbol.items()
        },
        "rows": rows_by_symbol,
        "market_state": market_state,
        "quote_rights_by_symbol": quote_rights_by_symbol,
        "observed_at_utc": min(observations).isoformat() if observations else None,
        "refreshed_contracts": refreshed_contracts,
    }


__all__ = [
    "ROLL_QUOTE_REFRESH_MIN_AGE_SECONDS",
    "ROLL_QUOTE_REFRESH_SCHEMA",
    "refresh_roll_quote_evidence",
]
