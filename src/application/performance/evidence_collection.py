from __future__ import annotations

from src.application.cash_conversion import cash_fx_observation_facts

import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from domain.domain.performance.models import (
    EvidenceEnvelope,
    FXRateFact,
    OptionInstrumentKey,
    OptionValuationPosition,
    StockInstrumentKey,
    ValuationMarkFact,
    canonical_decimal_text,
    normalize_currency,
    to_decimal,
)


@dataclass(frozen=True)
class CurrentEvidenceCollection:
    status: str
    valuation_marks: tuple[ValuationMarkFact, ...] = ()
    fx_rates: tuple[FXRateFact, ...] = ()
    diagnostics: tuple[dict[str, Any], ...] = ()

    @property
    def envelope(self) -> EvidenceEnvelope:
        return EvidenceEnvelope(valuation_marks=self.valuation_marks, fx_rates=self.fx_rates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "valuation_mark_count": len(self.valuation_marks),
            "fx_rate_count": len(self.fx_rates),
            "valuation_mark_fact_ids": [str(item.fact_id) for item in self.valuation_marks],
            "fx_rate_fact_ids": [str(item.fact_id) for item in self.fx_rates],
            "diagnostics": [dict(item) for item in self.diagnostics],
        }


OptionSnapshotRowsFetcher = Callable[[Sequence[OptionValuationPosition]], list[dict[str, Any]]]
StockPriceFetcher = Callable[[StockInstrumentKey], Mapping[str, Any] | float | None]
FXPayloadFetcher = Callable[[], Mapping[str, Any] | None]


def collect_current_performance_evidence(
    *,
    period_status: str,
    refresh_quotes: bool,
    option_positions: Sequence[OptionValuationPosition],
    stock_instruments: Sequence[StockInstrumentKey] = (),
    now_ms: int,
    cfg: Mapping[str, Any] | None = None,
    base_dir: str | Path | None = None,
    option_snapshot_rows_fetcher: OptionSnapshotRowsFetcher | None = None,
    stock_price_fetcher: StockPriceFetcher | None = None,
    fx_payload_fetcher: FXPayloadFetcher | None = None,
    capture_clock_ms: Callable[[], int] | None = None,
) -> CurrentEvidenceCollection:
    if period_status != "partial_current":
        return CurrentEvidenceCollection(status="skipped_historical")
    if not refresh_quotes:
        return CurrentEvidenceCollection(status="skipped_refresh_disabled")
    instant = int(now_ms)
    diagnostics: list[dict[str, Any]] = []
    marks: list[ValuationMarkFact] = []
    rates: list[FXRateFact] = []

    fetch_rows = option_snapshot_rows_fetcher or (
        lambda positions: _default_option_snapshot_rows(positions, cfg=cfg or {}, base_dir=base_dir)
    )
    unique_options_by_key: dict[str, OptionValuationPosition] = {}
    conflicting_option_keys: set[str] = set()
    for position in option_positions:
        key = position.instrument.instrument_key
        existing = unique_options_by_key.get(key)
        if (
            existing is not None
            and existing.market_code
            and position.market_code
            and existing.market_code != position.market_code
        ):
            conflicting_option_keys.add(key)
            diagnostics.append(
                _diag(
                    "option_market_code_conflict",
                    instrument_key=key,
                    market_codes=sorted({existing.market_code, position.market_code}),
                )
            )
            continue
        if existing is None or (not existing.market_code and position.market_code):
            unique_options_by_key[key] = position
    unique_options = tuple(
        position for key, position in unique_options_by_key.items() if key not in conflicting_option_keys
    )
    rows: list[dict[str, Any]] = []
    if unique_options:
        try:
            rows = [dict(item) for item in fetch_rows(unique_options) if isinstance(item, Mapping)]
        except Exception as exc:
            diagnostics.append(_diag("option_snapshot_fetch_failed", error=str(exc)))
    for position in unique_options:
        try:
            marks.append(
                build_option_valuation_mark_fact(
                    position,
                    rows,
                    fallback_ms=instant,
                )
            )
        except ValueError as exc:
            error = str(exc)
            diagnostics.append(
                _diag(
                    (
                        "option_code_resolution_failed"
                        if error.startswith("option snapshot match count")
                        else "option_mark_missing"
                    ),
                    lot_id=position.lot_id,
                    instrument_key=position.instrument.instrument_key,
                    error=error,
                )
            )

    for instrument in stock_instruments:
        fetch_stock = stock_price_fetcher or (
            lambda item: _default_stock_price(
                item,
                cfg=cfg or {},
                base_dir=base_dir,
                capture_clock_ms=capture_clock_ms,
            )
        )
        try:
            payload = fetch_stock(instrument)
        except Exception as exc:
            diagnostics.append(
                _diag("stock_snapshot_fetch_failed", instrument_key=instrument.instrument_key, error=str(exc))
            )
            continue
        if isinstance(payload, Mapping):
            raw = _json_safe(dict(payload))
            price_raw = raw.get("price") or raw.get("last_price") or raw.get("spot")
        else:
            raw = {"price": payload}
            price_raw = payload
        price = _positive_decimal(price_raw)
        if price is None:
            diagnostics.append(_diag("stock_mark_missing", instrument_key=instrument.instrument_key))
            continue
        effective_at_ms, timestamp_fallback = _snapshot_timestamp_ms(raw, fallback_ms=instant)
        _, observed_at_ms, _ = _snapshot_capture_times_ms(raw, fallback_ms=instant)
        price_field = str(raw.get("price_field") or "").strip()
        mark_kind, mark_source, source_diag = _resolve_stock_mark_identity(
            price_field,
            cfg=cfg,
            raw=raw,
        )
        if source_diag is not None or mark_kind is None or mark_source is None:
            diagnostics.append(
                _diag(
                    source_diag or "stock_mark_source_missing",
                    instrument_key=instrument.instrument_key,
                    price_field=price_field,
                    payload_source=raw.get("source"),
                    payload_quote_source=raw.get("quote_source"),
                )
            )
            continue
        quality = {"persistence": "live_unpersisted"}
        if price_field:
            quality["price_field"] = price_field
        if timestamp_fallback:
            quality["timestamp_fallback"] = True
        marks.append(
            ValuationMarkFact(
                fact_id=None,
                instrument=instrument,
                price=price,
                mark_kind=mark_kind,
                effective_at_ms=effective_at_ms,
                observed_at_ms=observed_at_ms,
                source=mark_source,
                source_id=f"{instrument.instrument_key}:{effective_at_ms}",
                quality=quality,
                raw=raw,
            )
        )

    currencies = sorted(
        {position.currency for position in option_positions} | {item.currency for item in stock_instruments}
    )
    currencies = [item for item in currencies if item != "CNY"]
    if currencies:
        fetch_fx = fx_payload_fetcher or (lambda: _default_fx_payload(cfg=cfg or {}, base_dir=base_dir))
        try:
            fx_payload = fetch_fx()
        except Exception as exc:
            fx_payload = None
            diagnostics.append(_diag("fx_fetch_failed", error=str(exc)))
        if not isinstance(fx_payload, Mapping):
            diagnostics.append(_diag("fx_payload_missing"))
        else:
            try:
                captured = cash_fx_observation_facts(fx_payload, observed_at_ms=instant)
            except ValueError:
                captured = ()
            for currency in currencies:
                matching = [fact for fact in captured if fact.base_currency == currency]
                if matching:
                    rates.extend(matching)
                else:
                    diagnostics.append(_diag("fx_timestamp_missing_or_invalid", base_currency=currency, quote_currency="CNY"))

    status = "collected" if marks or rates else "source_unavailable"
    return CurrentEvidenceCollection(
        status=status,
        valuation_marks=tuple(marks),
        fx_rates=tuple(rates),
        diagnostics=tuple(diagnostics),
    )


def capture_current_performance_evidence(**kwargs: Any) -> EvidenceEnvelope:
    result = collect_current_performance_evidence(**kwargs)
    if result.status not in {"collected", "source_unavailable"}:
        raise ValueError("evidence capture is current-only and requires refresh_quotes")
    return result.envelope


def _resolve_performance_quote_route(
    quote_port: Any,
    cfg: Mapping[str, Any],
) -> Any:
    """Resolve quote route fail-closed; only legacy empty OpenD configs may use localhost default."""
    from src.ports.errors import PortRouteUnavailableError
    from src.ports.market_quote import MarketQuoteRoute

    route = quote_port.resolve_route(cfg)
    if route.ok:
        return route
    provider_name = str(getattr(quote_port, "provider_name", "") or "").strip()
    if provider_name == "opend" and str(getattr(route, "status", "") or "").strip() == "missing":
        return MarketQuoteRoute(
            provider=provider_name,
            source=quote_port.source_name(),
            status="ok",
            opaque_binding={
                "host": str(cfg.get("opend_host") or cfg.get("host") or "127.0.0.1"),
                "port": int(cfg.get("opend_port") or cfg.get("port") or 11111),
            },
        )
    errors = "; ".join(str(e) for e in getattr(route, "errors", ()) or ())
    detail = f": {errors}" if errors else ""
    raise PortRouteUnavailableError(
        f"market quote route {getattr(route, 'status', 'unavailable')}{detail}",
        provider=provider_name or None,
    )


def _default_option_snapshot_rows(
    positions: Sequence[OptionValuationPosition],
    *,
    cfg: Mapping[str, Any],
    base_dir: str | Path | None,
) -> list[dict[str, Any]]:
    from src.application.opend_fetch_config import resolve_opend_batch_config, resolve_opend_fetch_limits
    from src.application.opend_utils import get_trading_date, normalize_underlier
    from src.application.provider_admission import (
        require_market_quote_port,
        require_option_chain_port,
    )
    from src.ports.option_chain import OptionChainQuery

    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
    quote_port = require_market_quote_port(cfg)
    route = _resolve_performance_quote_route(quote_port, cfg)
    limits = resolve_opend_fetch_limits(dict(cfg))
    batch = resolve_opend_batch_config(dict(cfg))
    code_by_key = {
        position.instrument.instrument_key: position.market_code for position in positions if position.market_code
    }
    unresolved_by_symbol: dict[str, list[OptionValuationPosition]] = {}
    for position in positions:
        if not position.market_code:
            unresolved_by_symbol.setdefault(position.instrument.symbol, []).append(position)
    chain_port = require_option_chain_port(cfg) if unresolved_by_symbol else None
    session = quote_port.open_session(route, chain_cache=False)
    try:
        for symbol, symbol_positions in sorted(unresolved_by_symbol.items()):
            assert chain_port is not None
            underlier = normalize_underlier(symbol, base_dir=root)
            chain = chain_port.fetch_option_chains(
                OptionChainQuery(
                    symbol=symbol,
                    underlier_code=underlier.code,
                    expirations=tuple(sorted({item.instrument.expiration_ymd for item in symbol_positions})),
                    option_types=",".join(sorted({item.instrument.option_type for item in symbol_positions})),
                    base_dir=root,
                    asof_date=get_trading_date(underlier.market).isoformat(),
                    freshness_policy="cache_first",
                    chain_cache=True,
                    route=route,
                    extra_options={
                        "max_wait_sec": 0.0,
                        "window_sec": limits.option_chain.window_sec,
                        "max_calls": limits.option_chain.max_calls,
                        "no_retry": True,
                    },
                ),
                session=session,
            )
            chain_rows = [dict(item) for item in chain.rows if isinstance(item, Mapping)]
            for position in symbol_positions:
                candidates = [row for row in chain_rows if _row_matches_position(row, position)]
                if len(candidates) == 1:
                    code = str(candidates[0].get("code") or candidates[0].get("contract_symbol") or "").strip()
                    if code:
                        code_by_key[position.instrument.instrument_key] = code

        exact_codes = sorted(set(code_by_key.values()))
        if not exact_codes:
            return []
        snapshots = quote_port.fetch_option_snapshots(
            session,
            exact_codes,
            snapshot_limit=replace(limits.market_snapshot, max_wait_sec=0.0),
            base_dir=root,
            snapshot_batch_size=batch.market_snapshot,
            snapshot_fallback_max_codes=0,
            snapshot_fallback_batch_size=batch.market_snapshot_fallback_batch_size,
            no_retry=True,
        )
        out = []
        for position in positions:
            key = position.instrument.instrument_key
            code = code_by_key.get(key)
            if not code:
                continue
            snapshot_row = snapshots.snap_map.get(code) or {}
            out.append(
                {
                    **dict(snapshot_row),
                    "code": code,
                    "_requested_instrument_key": key,
                    "_snapshot_requested_at_utc": snapshot_row.get("snapshot_requested_at_utc"),
                    "_snapshot_received_at_utc": snapshot_row.get("snapshot_received_at_utc"),
                }
            )
        return out
    finally:
        session.close()


def _default_stock_price(
    instrument: StockInstrumentKey,
    *,
    cfg: Mapping[str, Any],
    base_dir: str | Path | None,
    capture_clock_ms: Callable[[], int] | None = None,
) -> Mapping[str, Any] | float | None:
    from domain.domain.ledger.position_fields import norm_symbol
    from src.application.opend_fetch_config import OpenDFetchLimits
    from src.application.opend_utils import normalize_underlier
    from src.application.opening_quote_evidence import stock_valuation_quote_unavailable_reason
    from src.application.provider_admission import require_market_quote_port

    quote_port = require_market_quote_port(cfg)
    effective_base_dir = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
    route = _resolve_performance_quote_route(quote_port, cfg)
    session = quote_port.open_session(route, chain_cache=False)
    try:
        underlier = normalize_underlier(instrument.symbol, base_dir=effective_base_dir)
        snapshot_limit = OpenDFetchLimits.from_flat_kwargs().market_snapshot
        observations = quote_port.get_underlier_observations(
            session,
            [underlier.code],
            market=underlier.market,
            base_dir=effective_base_dir,
            snapshot_limit=snapshot_limit,
            snapshot_batch_size=1,
        )
        observed = observations.get(underlier.code)
        if observed is None:
            return None
        val_kwargs: dict[str, Any] = {
            "symbol": norm_symbol(instrument.symbol),
            "underlier": underlier,
            "observation": observed,
            "base_dir": effective_base_dir,
            "calendar_cache": {},
            "history_limit": OpenDFetchLimits.from_flat_kwargs().history_kline,
        }
        if capture_clock_ms is not None:
            val_kwargs["now_ms"] = capture_clock_ms
        quote = quote_port.get_stock_valuation_quote(
            session,
            **val_kwargs,
        )
        observed_at_ms = quote.get("quote_observed_at_ms")
        check_ms = (
            int(observed_at_ms)
            if isinstance(observed_at_ms, (int, float)) and not isinstance(observed_at_ms, bool) and observed_at_ms > 0
            else (int(capture_clock_ms()) if capture_clock_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000))
        )
        if stock_valuation_quote_unavailable_reason(quote, check_ms, expected_currency=underlier.currency):
            return None
        received_at = datetime.fromtimestamp(check_ms / 1000, timezone.utc).isoformat()
        # Preserve raw quote provenance verbatim: never backfill missing source with configured provider.
        raw_out = dict(quote)
        raw_out["price"] = quote["spot"]
        raw_out["effective_at_ms"] = quote["quote_time_ms"]
        raw_out["_snapshot_received_at_utc"] = received_at
        return raw_out
    finally:
        session.close()


def _default_fx_payload(*, cfg: Mapping[str, Any], base_dir: str | Path | None) -> Mapping[str, Any] | None:
    from src.application.runtime_paths import resolve_runtime_root
    from src.infrastructure.exchange_rates import get_exchange_rates_or_fetch_latest, shared_exchange_rate_cache_path

    root = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parents[3]
    cache_path = shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=root).runtime_root)
    return get_exchange_rates_or_fetch_latest(
        cache_path=cache_path,
        max_age_hours=24,
        write_cache=False,
    )


def _row_matches_position(row: Mapping[str, Any], position: OptionValuationPosition) -> bool:
    requested = str(row.get("_requested_instrument_key") or "").strip()
    if requested:
        return requested == position.instrument.instrument_key
    code = str(row.get("code") or row.get("contract_symbol") or "").strip()
    if position.market_code:
        return code == position.market_code
    option_type = str(row.get("option_type") or row.get("type") or "").strip().lower()
    if option_type not in {position.instrument.option_type, position.instrument.option_type[0]}:
        return False
    expiration = str(row.get("expiration_ymd") or row.get("expiration") or row.get("strike_time") or "")[:10]
    if expiration != position.instrument.expiration_ymd:
        return False
    strike = _positive_decimal(row.get("strike") or row.get("strike_price"))
    if strike is None or strike != position.instrument.strike:
        return False
    multiplier_raw = row.get("multiplier") or row.get("option_contract_multiplier") or row.get("lot_size")
    if multiplier_raw not in (None, ""):
        multiplier = _positive_decimal(multiplier_raw)
        if multiplier is None or multiplier != position.instrument.multiplier:
            return False
    return bool(code)


def build_option_valuation_mark_fact(
    position: OptionValuationPosition,
    snapshot_rows: Sequence[Mapping[str, Any]],
    *,
    fallback_ms: int | None = None,
) -> ValuationMarkFact:
    """Normalize one exact live option mark."""

    candidates = [dict(row) for row in snapshot_rows if _row_matches_position(row, position)]
    if len(candidates) != 1:
        raise ValueError(f"option snapshot match count is {len(candidates)}")
    row = candidates[0]
    code = str(row.get("code") or row.get("contract_symbol") or position.market_code or "").strip()
    if not code:
        raise ValueError("option snapshot code is missing")
    price, mark_kind, mark_error = _option_mark(row)
    if price is None or mark_kind is None:
        raise ValueError(mark_error or "option mark is missing")

    if fallback_ms is None:
        raise ValueError("live option mark requires fallback_ms")
    effective_at_ms, observed_at_ms, timestamp_fallback = _snapshot_capture_times_ms(
        row,
        fallback_ms=int(fallback_ms),
    )
    quality: dict[str, Any] = {"persistence": "live_unpersisted"}
    if timestamp_fallback:
        quality["timestamp_fallback"] = True
    source = "realtime_snapshot"
    source_id = f"{code}:{observed_at_ms}"
    raw = _json_safe(row)

    return ValuationMarkFact(
        fact_id=None,
        instrument=position.instrument,
        price=price,
        mark_kind=mark_kind,
        effective_at_ms=effective_at_ms,
        observed_at_ms=observed_at_ms,
        source=source,
        source_id=source_id,
        revision=1,
        quality=quality,
        raw=raw,
    )


def _option_mark(row: Mapping[str, Any]) -> tuple[Any | None, str | None, str | None]:
    bid = _positive_decimal(row.get("bid_price") or row.get("bid"))
    ask = _positive_decimal(row.get("ask_price") or row.get("ask"))
    if bid is not None and ask is not None:
        if ask < bid:
            return None, None, "crossed market"
        return (bid + ask) / 2, "midpoint", None
    last = _positive_decimal(row.get("last_price") or row.get("price") or row.get("cur_price"))
    if last is not None:
        return last, "last_fallback", None
    return None, None, "snapshot has no positive midpoint or last price"


def _positive_decimal(value: Any):
    try:
        out = to_decimal(value, field_name="value")
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def _is_opend_or_futu_label(value: str) -> bool:
    norm = value.strip().lower()
    return norm in {"opend", "futu"} or norm.startswith(("opend_", "futu_"))


def _configured_market_provider(cfg: Mapping[str, Any] | None) -> str:
    if not isinstance(cfg, Mapping):
        return "opend"
    section = cfg.get("market_data")
    if isinstance(section, Mapping):
        raw = str(section.get("provider") or "").strip()
        if raw:
            return raw
    return "opend"


def _resolve_stock_mark_identity(
    price_field: str,
    *,
    cfg: Mapping[str, Any] | None,
    raw: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Classify a stock mark with fail-closed non-OpenD close provenance."""
    if price_field == "prev_close_price":
        return "close_estimate", "prev_close_fallback", None
    if price_field != "close":
        return "spot", "realtime_snapshot", None

    configured_provider = _configured_market_provider(cfg)
    payload_source = str(raw.get("source") or "").strip() or None
    payload_quote_source = str(raw.get("quote_source") or "").strip() or None

    # Step 2: conflict and anti-spoofing gate prior to any legacy alias.
    if configured_provider != "opend":
        if payload_source is not None and payload_source != configured_provider:
            return None, None, "stock_mark_source_conflict"
        if payload_quote_source is not None and _is_opend_or_futu_label(payload_quote_source):
            return None, None, "stock_mark_source_conflict"
        if payload_source is None and payload_quote_source is None:
            return None, None, "stock_mark_source_missing"
        if payload_quote_source is not None:
            return "close", payload_quote_source, None
        if _is_opend_or_futu_label(configured_provider):
            return None, None, "stock_mark_source_conflict"
        return "close", f"{configured_provider}_unadjusted_daily_close", None

    # configured_provider == "opend":
    if payload_source not in (None, "opend"):
        if payload_quote_source is not None and _is_opend_or_futu_label(payload_quote_source):
            return None, None, "stock_mark_source_conflict"
        if _is_opend_or_futu_label(payload_source):
            return None, None, "stock_mark_source_conflict"
        if payload_quote_source is not None:
            return "close", payload_quote_source, None
        return "close", f"{payload_source}_unadjusted_daily_close", None

    # Step 3: default OpenD historical alias only when quote_source does not declare another provider.
    if payload_quote_source not in (None, "opend", "opend_unadjusted_daily_close"):
        return None, None, "stock_mark_source_conflict"
    return "close", "opend_unadjusted_daily_close", None


def _snapshot_timestamp_ms(payload: Mapping[str, Any], *, fallback_ms: int) -> tuple[int, bool]:
    for key in ("effective_at_ms", "snapshot_time_ms", "timestamp_ms", "update_time_ms"):
        try:
            value = int(payload.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if 0 < value <= int(fallback_ms):
            return value, False
    for key in ("timestamp", "update_time", "data_time", "time"):
        raw = str(payload.get(key) or "").strip()
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                continue
            value = int(parsed.astimezone(timezone.utc).timestamp() * 1000)
            if value <= int(fallback_ms):
                return value, False
        except ValueError:
            continue
    return int(fallback_ms), True


def _snapshot_capture_times_ms(
    payload: Mapping[str, Any],
    *,
    fallback_ms: int,
) -> tuple[int, int, bool]:
    requested_at_ms = _aware_datetime_ms(payload.get("_snapshot_requested_at_utc"))
    received_at_ms = _aware_datetime_ms(payload.get("_snapshot_received_at_utc"))
    if requested_at_ms is None and received_at_ms is None:
        return int(fallback_ms), int(fallback_ms), True
    effective_at_ms = requested_at_ms or received_at_ms
    observed_at_ms = received_at_ms or requested_at_ms
    assert effective_at_ms is not None and observed_at_ms is not None
    if observed_at_ms < effective_at_ms:
        return int(fallback_ms), int(fallback_ms), True
    return effective_at_ms, observed_at_ms, False


def _aware_datetime_ms(value: Any) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    timestamp_ms = int(parsed.astimezone(timezone.utc).timestamp() * 1000)
    return timestamp_ms if timestamp_ms > 0 else None


def _diag(code: str, **details: Any) -> dict[str, Any]:
    return {"code": code, **details}


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, Decimal):
        return canonical_decimal_text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    scalar = getattr(value, "item", None)
    if callable(scalar):
        try:
            return _json_safe(scalar())
        except (TypeError, ValueError):
            pass
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        try:
            return str(isoformat())
        except (TypeError, ValueError):
            pass
    return str(value)


__all__ = [
    "CurrentEvidenceCollection",
    "build_option_valuation_mark_fact",
    "capture_current_performance_evidence",
    "collect_current_performance_evidence",
]
