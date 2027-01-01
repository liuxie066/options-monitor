"""OpenD earnings-calendar fetch & prefetch adapter.

Core snapshot construction, validation, candidate projection, and annotation
remain in ``src/application/earnings_calendar.py`` with zero Futu/OpenD imports.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from time import monotonic
from types import MappingProxyType
from typing import Any

from src.adapters.futu.gateway import (
    FutuGatewayCapabilityUnavailableError,
    build_ready_futu_quote_gateway,
)
from src.application.earnings_calendar import (
    EARNINGS_CALENDAR_SCHEMA_VERSION,
    _MARKET_TIMEZONES,
    _aware_utc,
    _build_earnings_calendar_snapshot,
    _clean_optional_text,
    _deduplicate_events,
    _first_value,
    _iso_utc,
    _normalize_expirations,
    _normalize_timestamp,
    _normalize_underlier_code,
    _payload_hash,
    _rows,
    _security_value,
    _strict_date,
    _unavailable_interval,
    earnings_calendar_intervals,
    earnings_calendar_scan_date,
)
from src.infrastructure.io_utils import atomic_write_json


def _check_earnings_budget(
    deadline: float | None,
    cancelled: Callable[[], bool] | None,
) -> None:
    if cancelled is not None and cancelled():
        raise TimeoutError("earnings calendar cancelled")
    if deadline is not None and monotonic() >= deadline:
        raise TimeoutError("earnings calendar deadline exceeded")


class _UnavailableEarningsGateway:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def get_earnings_calendar(self, **_kwargs: Any) -> Any:
        raise self.error

    def close(self) -> None:
        return None


def _normalize_provider_rows(
    payload: Any,
    *,
    market: str,
    interval_start: date,
    interval_end: date,
) -> list[dict[str, Any]]:
    rows = _rows(payload)
    normalized: list[dict[str, Any]] = []
    for raw in rows:
        security_raw = _first_value(raw, "security", "code")
        event_date_raw = _first_value(raw, "earnings_date", "earning_date")
        if security_raw is None or event_date_raw is None:
            raise ValueError("earnings calendar row lacks security or earnings_date")
        security = _normalize_underlier_code(
            _security_value(security_raw),
            expected_market=market,
        )
        event_date = _strict_date(event_date_raw, field="earnings_date")
        if not interval_start <= event_date <= interval_end:
            raise ValueError("earnings calendar row falls outside requested interval")
        timestamp = _normalize_timestamp(
            _first_value(
                raw,
                "earnings_timestamp",
                "earning_timestamp",
                "earning_time",
            ),
            market=market,
            event_date=event_date,
        )
        normalized.append(
            {
                "security": security,
                "earnings_date": event_date.isoformat(),
                "earnings_timestamp": timestamp,
                "pub_type": _clean_optional_text(raw.get("pub_type")),
            }
        )
    return _deduplicate_events(normalized)


def fetch_market_earnings_calendar(
    *,
    gateway: Any,
    market: str,
    scan_date: date,
    scan_at_utc: datetime,
    expirations_by_underlier: Mapping[str, Iterable[str]],
    now_fn: Callable[[], datetime] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_interval: Callable[[Mapping[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Fetch one market calendar and project its coverage to exact expiries."""

    _check_earnings_budget(deadline, cancelled)
    controls = (
        {"deadline": deadline, "cancelled": cancelled}
        if deadline is not None or cancelled is not None
        else {}
    )
    market_norm = str(market or "").strip().upper()
    if market_norm not in _MARKET_TIMEZONES:
        raise ValueError(f"unsupported earnings calendar market: {market}")
    scan_at = _aware_utc(scan_at_utc)
    if earnings_calendar_scan_date(market_norm, scan_at) != scan_date:
        raise ValueError("earnings calendar scan date mismatch")
    normalized_expirations = _normalize_expirations(
        market=market_norm,
        expirations_by_underlier=expirations_by_underlier,
    )
    all_expirations = [
        expiration
        for expirations in normalized_expirations.values()
        for expiration in expirations
    ]
    if not all_expirations:
        raise ValueError("earnings calendar requires at least one exact expiration")
    max_expiration = max(all_expirations)
    if min(all_expirations) < scan_date:
        raise ValueError("earnings calendar expiration precedes scan date")

    observed_now = now_fn or (lambda: datetime.now(timezone.utc))
    intervals: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    unsupported_reason: str | None = None
    for interval_start, interval_end in earnings_calendar_intervals(
        scan_date,
        max_expiration,
    ):
        _check_earnings_budget(deadline, cancelled)
        observed_at = _iso_utc(observed_now())
        normalized_rows: list[dict[str, Any]] = []
        if unsupported_reason is not None:
            interval = _unavailable_interval(
                interval_start,
                interval_end,
                observed_at=observed_at,
                reason_code=unsupported_reason,
                error="OpenD earnings calendar capability is unavailable",
            )
        else:
            try:
                raw = gateway.get_earnings_calendar(
                    market=market_norm,
                    begin_date=interval_start.isoformat(),
                    end_date=interval_end.isoformat(),
                    **controls,
                )
            except FutuGatewayCapabilityUnavailableError as exc:
                unsupported_reason = str(
                    exc.reason_code or "opend_earnings_calendar_unsupported"
                )
                interval = _unavailable_interval(
                    interval_start,
                    interval_end,
                    observed_at=observed_at,
                    reason_code=unsupported_reason,
                    error=str(exc),
                )
            except Exception as exc:
                interval = _unavailable_interval(
                    interval_start,
                    interval_end,
                    observed_at=observed_at,
                    reason_code="opend_earnings_calendar_interval_failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            else:
                # Control signals stay outside the provider-error fallback.
                _check_earnings_budget(deadline, cancelled)
                try:
                    normalized_rows = _normalize_provider_rows(
                        raw,
                        market=market_norm,
                        interval_start=interval_start,
                        interval_end=interval_end,
                    )
                except Exception as exc:
                    interval = _unavailable_interval(
                        interval_start,
                        interval_end,
                        observed_at=observed_at,
                        reason_code="opend_earnings_calendar_interval_failed",
                        error=f"{type(exc).__name__}: {exc}",
                    )
                else:
                    interval = {
                        "start": interval_start.isoformat(),
                        "end": interval_end.isoformat(),
                        "status": "ok",
                        "reason_code": None,
                        "error": None,
                        "observed_at_utc": observed_at,
                        "row_count": len(normalized_rows),
                        "result_hash": _payload_hash(normalized_rows),
                    }
        _check_earnings_budget(deadline, cancelled)
        intervals.append(interval)
        events.extend(normalized_rows)
        if on_interval is not None:
            target_events = [
                row for row in normalized_rows if row["security"] in normalized_expirations
            ]
            handoff = {
                **interval,
                "source": "opend",
                "market": market_norm,
                "scan_date": scan_date.isoformat(),
                "events": tuple(MappingProxyType(dict(row)) for row in target_events),
            }
            if interval["status"] == "ok":
                handoff.update(
                    row_count=len(target_events),
                    result_hash=_payload_hash(target_events),
                )
            _check_earnings_budget(deadline, cancelled)
            on_interval(MappingProxyType(handoff))

    _check_earnings_budget(deadline, cancelled)
    snapshot = _build_earnings_calendar_snapshot(
        market=market_norm,
        scan_date=scan_date,
        scan_at_utc=scan_at,
        normalized_expirations=normalized_expirations,
        intervals=intervals,
        events=events,
    )
    _check_earnings_budget(deadline, cancelled)
    return snapshot


def prefetch_market_earnings_calendars(
    *,
    market_requests: Mapping[str, Mapping[str, Any]],
    output_dir: Path,
    scan_at_utc: datetime,
    gateway_builder: Callable[..., Any] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Fetch and publish one shared earnings snapshot per market and run."""
    _check_earnings_budget(deadline, cancelled)
    controls = (
        {"deadline": deadline, "cancelled": cancelled}
        if deadline is not None or cancelled is not None
        else {}
    )

    builder = gateway_builder or build_ready_futu_quote_gateway
    root = Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    market_results: dict[str, Any] = {}
    for market in sorted(market_requests):
        _check_earnings_budget(deadline, cancelled)
        request = market_requests[market]
        host = str(request.get("host") or "127.0.0.1")
        port = int(request.get("port") or 11111)
        gateway: Any | None = None
        try:
            gateway = builder(
                host=host,
                port=port,
                is_option_chain_cache_enabled=False,
                **controls,
            )
        except Exception as exc:
            _check_earnings_budget(deadline, cancelled)
            gateway = _UnavailableEarningsGateway(exc)
        try:
            snapshot = fetch_market_earnings_calendar(
                gateway=gateway,
                market=market,
                scan_date=_strict_date(
                    request.get("scan_date"),
                    field="scan_date",
                ),
                scan_at_utc=scan_at_utc,
                expirations_by_underlier=(
                    request.get("expirations_by_underlier")
                    if isinstance(request.get("expirations_by_underlier"), Mapping)
                    else {}
                ),
                **controls,
            )
        finally:
            try:
                gateway.close()
            except Exception:
                pass
        path = root / f"{market.upper()}.json"
        atomic_write_json(path, snapshot, sort_keys=True)
        market_results[market.upper()] = {
            "status": snapshot["status"],
            "absence_authoritative": snapshot["absence_authoritative"],
            "interval_count": len(snapshot["intervals"]),
            "failed_interval_count": sum(
                item["status"] != "ok" for item in snapshot["intervals"]
            ),
            "artifact_path": path.relative_to(root.parent).as_posix(),
            "snapshot_hash": snapshot["snapshot_hash"],
        }
    return {
        "schema_version": EARNINGS_CALENDAR_SCHEMA_VERSION,
        "source": "opend",
        "market_count": len(market_results),
        "markets": market_results,
    }


__all__ = [
    "fetch_market_earnings_calendar",
    "prefetch_market_earnings_calendars",
]
