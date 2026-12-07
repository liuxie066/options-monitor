"""Underlier price observations for reports that need a current reference price.

The default source is a committed successful scan under ``output_runs``.
An explicit JSON ``--prices-file`` remains available for tests/manual snapshots.
The legacy brief reader is retained as a public helper, not a default fallback.

A missing price is never treated as zero.  Consumers must render it as
unavailable and keep the boundary rows visible.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import csv
import io
import json
import math
from pathlib import Path
from typing import Any, Iterable

from domain.domain.symbol_identity import canonical_symbol, symbol_market
from src.application.agent_tool_contracts import AgentToolError
from src.application.required_data_snapshot import (
    FrozenRequiredDataBatch,
    FrozenRequiredDataUnavailable,
    resolve_frozen_required_data_csv_bytes_batch,
)


RUNTIME_BRIEF_SOURCE = "runtime_daily_brief"
PRICES_FILE_SOURCE = "prices_file"


@dataclass(frozen=True)
class PriceObservation:
    symbol: str
    price: float
    source: str
    observed_at_utc: str | None = None
    source_path: str | None = None


@dataclass(frozen=True)
class PriceSnapshot:
    observations: dict[str, PriceObservation]
    source: str
    observed_at_utc: str | None = None
    runs: dict[str, str] = field(default_factory=dict)
    data_gaps: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def get(self, symbol: str) -> PriceObservation | None:
        return self.observations.get(canonical_symbol(symbol))


def resolve_price_snapshot(
    *,
    runtime_root: str | Path,
    prices_file: str | Path | None = None,
    markets: Iterable[str] = ("HK", "US"),
    now: datetime | None = None,
) -> PriceSnapshot:
    if prices_file:
        return load_prices_file(prices_file)
    return load_runtime_scan_prices(runtime_root, markets=markets, now=now)


def load_prices_file(path: str | Path) -> PriceSnapshot:
    source_path = Path(path).expanduser().resolve()
    try:
        payload = json.loads(source_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AgentToolError(
            code="REPORT_PRICES_INVALID",
            message=f"prices file not found: {source_path}",
        ) from exc
    except (OSError, ValueError) as exc:
        raise AgentToolError(
            code="REPORT_PRICES_INVALID",
            message=f"prices file is not valid JSON: {source_path}",
            details={"error": f"{type(exc).__name__}: {exc}"},
        ) from exc
    if not isinstance(payload, dict):
        raise AgentToolError(
            code="REPORT_PRICES_INVALID",
            message="prices file must contain a JSON object",
        )
    generated_at = _text_or_none(payload.get("generated_at_utc"))
    raw_prices = payload.get("prices") if isinstance(payload.get("prices"), dict) else payload
    observations: dict[str, PriceObservation] = {}
    errors: list[str] = []
    for raw_symbol, raw_value in raw_prices.items():
        symbol = str(raw_symbol or "").strip()
        if not symbol or symbol in {"generated_at_utc", "schema_version", "source"}:
            continue
        price_value: Any = raw_value
        observed_at = generated_at
        if isinstance(raw_value, dict):
            price_value = raw_value.get("price")
            observed_at = _text_or_none(raw_value.get("observed_at_utc")) or generated_at
        price = _finite_positive(price_value)
        if not symbol or price is None:
            errors.append(f"{symbol or '<empty>'}: price must be a positive finite number")
            continue
        try:
            key = canonical_symbol(symbol)
        except Exception as exc:
            errors.append(f"{symbol}: invalid symbol ({exc})")
            continue
        observations[key] = PriceObservation(
            symbol=key,
            price=price,
            source=PRICES_FILE_SOURCE,
            observed_at_utc=observed_at,
            source_path=str(source_path),
        )
    if errors:
        raise AgentToolError(
            code="REPORT_PRICES_INVALID",
            message="prices file contains invalid entries",
            details={"errors": errors, "path": str(source_path)},
        )
    if not observations:
        raise AgentToolError(
            code="REPORT_PRICES_INVALID",
            message="prices file contains no usable prices",
            details={"path": str(source_path)},
        )
    return PriceSnapshot(observations=observations, source=f"{PRICES_FILE_SOURCE}:{source_path}", observed_at_utc=generated_at)


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("must contain a JSON object")
        return payload, None
    except (OSError, ValueError, TypeError) as exc:
        return None, f"{path.name}: {exc}"


def _infer_failed_markets(manifest: dict[str, Any], metrics: dict[str, Any]) -> set[str]:
    market_scope = metrics.get("markets_to_run")
    if isinstance(market_scope, list):
        scoped = {str(value).strip().upper() for value in market_scope if str(value or "").strip()}
        if scoped:
            return scoped
    symbols = manifest.get("symbols")
    if isinstance(symbols, dict):
        return {scope for symbol in symbols if (scope := symbol_market(symbol))}
    return set()


def _discover_scan_candidates(
    root: Path,
    generated_at: datetime,
) -> tuple[
    list[tuple[datetime, str, Path, dict[str, Any], dict[str, Any]]],
    list[str],
    list[tuple[datetime | None, set[str], str]],
]:
    candidates: list[tuple[datetime, str, Path, dict[str, Any], dict[str, Any]]] = []
    diagnostics: list[str] = []
    admission_failures: list[tuple[datetime | None, set[str], str]] = []
    for path in sorted((root / "output_runs").glob("*/state/required_data_snapshot_manifest.json")):
        run = path.parent.parent
        manifest_obj, manifest_err = _read_json_object(path)
        metrics_obj, metrics_err = _read_json_object(path.parent / "tick_metrics.json")
        errors = [err for err in (manifest_err, metrics_err) if err is not None]
        manifest = manifest_obj or {}
        metrics = metrics_obj or {}
        sealed_at: datetime | None = None
        if manifest_obj is not None:
            try:
                if manifest.get("run_id") != run.name:
                    raise ValueError("manifest run identity mismatch")
                sealed_at = _scan_timestamp(manifest.get("sealed_at_utc"))
                if sealed_at > generated_at:
                    raise ValueError("scan seal is in the future")
            except (ValueError, TypeError) as exc:
                errors.append(str(exc))
        if errors:
            diagnostic = f"{run.name}: " + "; ".join(errors)
            diagnostics.append(diagnostic)
            failed_markets = _infer_failed_markets(manifest, metrics)
            admission_failures.append((sealed_at, failed_markets, diagnostic))
            continue
        assert sealed_at is not None
        candidates.append((sealed_at, run.name, path, manifest, metrics))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates, diagnostics, admission_failures


def _admission_failure_gaps(
    *,
    market: str,
    selected_run: str | None,
    selected_seal: datetime | None,
    admission_failures: list[tuple[datetime | None, set[str], str]],
) -> list[str]:
    gaps: list[str] = []
    for failed_seal, failed_markets, diagnostic in admission_failures:
        if failed_markets and market not in failed_markets:
            continue
        if selected_seal is not None and failed_seal is not None and failed_seal < selected_seal:
            continue
        scope_note = "" if failed_markets else "；市场范围未知"
        time_note = "" if failed_seal is not None else "；封存时间未知"
        fallback_note = f"；采用 {selected_run}" if selected_run else ""
        gaps.append(f"{market} 扫描元数据不可用{scope_note}{time_note}{fallback_note}：{diagnostic}")
    return gaps


def load_runtime_scan_prices(
    runtime_root: str | Path,
    *,
    markets: Iterable[str] = ("HK", "US"),
    now: datetime | None = None,
) -> PriceSnapshot:
    """Read one committed successful scan per market using the frozen-data owner.

    Intraday receipt TTL is intentionally disabled for historical decoding; the
    report's existing age policy still applies to each actual quote timestamp.
    Admission failures remain market data gaps when they may supersede the
    selected scan. Unreadable metadata cannot establish a clean latest scan;
    unknown market/time scope is reported rather than inferred from file mtime.
    """
    root = Path(runtime_root).expanduser().resolve()
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    candidates, diagnostics, admission_failures = _discover_scan_candidates(root, generated_at)
    observations: dict[str, PriceObservation] = {}
    runs: dict[str, str] = {}
    gaps: list[str] = []
    batches: dict[Path, FrozenRequiredDataBatch] = {}
    batch_errors: dict[Path, str] = {}
    for market in dict.fromkeys(str(value).upper() for value in markets):
        skipped: list[str] = []
        selected_seal: datetime | None = None
        for _sealed, run_id, path, manifest, metrics in candidates:
            market_scope = metrics.get("markets_to_run")
            if not isinstance(market_scope, list) or market not in market_scope:
                continue
            accounts = metrics.get("accounts")
            outcomes = metrics.get("scan_outcomes")
            successful = isinstance(accounts, list) and isinstance(outcomes, dict) and any(
                isinstance(row, dict) and row.get("ran_scan") is True
                and outcomes.get(str(row.get("account") or "").strip().lower()) is True
                for row in accounts
            )
            if manifest.get("status") != "complete" or not successful:
                skipped.append(f"{run_id}: incomplete or unsuccessful scan")
                continue
            if path not in batches and path not in batch_errors:
                try:
                    batches[path] = resolve_frozen_required_data_csv_bytes_batch(
                        manifest_path=path, expected_run_id=run_id,
                        required_data_root=path.parent.parent / "required_data",
                        require_fresh=False,
                    )
                except (FrozenRequiredDataUnavailable, OSError, ValueError) as exc:
                    batch_errors[path] = str(exc)
            if path in batch_errors:
                skipped.append(f"{run_id}: {batch_errors[path]}")
                continue
            batch = batches[path]
            runs[market] = run_id
            selected_seal = _sealed
            for symbol in batch.manifest["symbols"]:
                key = canonical_symbol(symbol)
                if key is None:
                    gaps.append(f"{run_id} 扫描标的身份不可用：{symbol}")
                    continue
                if symbol_market(symbol) != market:
                    continue
                try:
                    _entry, content = batch.resolve(symbol)
                    price, observed_at = _scan_csv_price(content, generated_at)
                except (FrozenRequiredDataUnavailable, ValueError, csv.Error, UnicodeError) as exc:
                    gaps.append(f"{market} {key} 扫描行情不可用（{run_id}）：{exc}")
                    continue
                observations[key] = PriceObservation(
                    symbol=key, price=price, source="runtime_scan",
                    observed_at_utc=observed_at.isoformat(), source_path=str(path),
                )
            if skipped:
                gaps.append(f"{market} 最近扫描不可用，采用 {run_id}；" + "；".join(skipped[:3]))
            break
        if market not in runs:
            gaps.append(f"{market} 没有可用的成功扫描行情" + ("：" + "；".join(skipped[:3]) if skipped else ""))
        gaps.extend(
            _admission_failure_gaps(
                market=market,
                selected_run=runs.get(market),
                selected_seal=selected_seal,
                admission_failures=admission_failures,
            )
        )
    newest = max((item.observed_at_utc for item in observations.values() if item.observed_at_utc), default=None)
    return PriceSnapshot(
        observations=observations, source="runtime_scan", observed_at_utc=newest,
        runs=runs, data_gaps=tuple(gaps), diagnostics=tuple(diagnostics[:10]),
    )


def _scan_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("quote/scan timestamp is missing")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("quote/scan timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _scan_csv_price(content: bytes, now: datetime) -> tuple[float, datetime]:
    quotes: set[tuple[float, datetime]] = set()
    for row in csv.DictReader(io.StringIO(content.decode("utf-8-sig"))):
        price = _finite_positive(row.get("spot"))
        observed_at = _scan_timestamp(row.get("spot_observed_at_utc"))
        if price is None or observed_at > now or row.get("underlier_observation_status") != "ready":
            raise ValueError("invalid or unavailable underlier observation")
        quotes.add((price, observed_at))
    if len(quotes) != 1:
        raise ValueError("scan must contain one consistent underlier price and quote timestamp")
    return quotes.pop()


def load_runtime_brief_prices(
    runtime_root: str | Path,
    *,
    markets: Iterable[str] = ("HK", "US"),
) -> PriceSnapshot:
    root = Path(runtime_root).expanduser().resolve()
    observations: dict[str, PriceObservation] = {}
    observed_at_by_symbol: dict[str, datetime] = {}
    newest_overall: datetime | None = None
    accounts_root = root / "output_accounts"
    if not accounts_root.is_dir():
        return PriceSnapshot(observations={}, source=RUNTIME_BRIEF_SOURCE)
    for market in markets:
        market_norm = str(market or "").strip().upper()
        if not market_norm:
            continue
        for path in sorted(accounts_root.glob(f"*/state/daily_decision_brief.{market_norm}.current.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            generated = _parse_iso(payload.get("generated_at_utc")) or _file_mtime(path)
            if generated is None:
                continue
            newest_overall = generated if newest_overall is None or generated > newest_overall else newest_overall
            for item in payload.get("candidate_index") or []:
                if not isinstance(item, dict):
                    continue
                representative = item.get("representative") if isinstance(item.get("representative"), dict) else {}
                metrics = representative.get("metrics") if isinstance(representative.get("metrics"), dict) else {}
                event_risk = representative.get("event_risk") if isinstance(representative.get("event_risk"), dict) else {}
                symbol = str(metrics.get("symbol") or event_risk.get("symbol") or "").strip()
                price = _finite_positive(metrics.get("spot"))
                if not symbol or price is None:
                    continue
                try:
                    key = canonical_symbol(symbol)
                except Exception:
                    continue
                previous = observed_at_by_symbol.get(key)
                if previous is not None and generated <= previous:
                    continue
                observed_at_by_symbol[key] = generated
                observations[key] = PriceObservation(
                    symbol=key,
                    price=price,
                    source=RUNTIME_BRIEF_SOURCE,
                    observed_at_utc=generated.isoformat(timespec="seconds").replace("+00:00", "Z"),
                    source_path=str(path.resolve()),
                )
    observed_at = (
        newest_overall.isoformat(timespec="seconds").replace("+00:00", "Z")
        if newest_overall is not None
        else None
    )
    return PriceSnapshot(
        observations=observations,
        source=RUNTIME_BRIEF_SOURCE,
        observed_at_utc=observed_at,
    )


def _finite_positive(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _text_or_none(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _parse_iso(value: Any) -> datetime | None:
    text = _text_or_none(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _file_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


__all__ = [
    "PRICES_FILE_SOURCE",
    "RUNTIME_BRIEF_SOURCE",
    "PriceObservation",
    "PriceSnapshot",
    "load_prices_file",
    "load_runtime_brief_prices",
    "resolve_price_snapshot",
]
