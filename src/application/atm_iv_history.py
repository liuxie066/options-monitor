"""Lightweight local daily ATM IV observation log (read-only safe, zero OpenD calls)."""

from __future__ import annotations

from datetime import date
import json
import logging
import math
import os
from pathlib import Path
import re
from typing import Any, Mapping

from domain.domain.symbol_identity import resolve_symbol_identity
from domain.domain.vol_estimators import (
    ATM_IV_MAX_VALID,
    ATM_IV_MIN_VALID,
    extract_reference_atm_iv,
)
from domain.storage.paths import shared_state_dir
from src.infrastructure.private_storage import (
    atomic_write_private_text,
    ensure_private_directory,
)

LOG = logging.getLogger(__name__)

ATM_IV_HISTORY_SCHEMA = "atm_iv_history.v1"
ATM_IV_HISTORY_MAX_SESSIONS = 30
_SAFE_COMPONENT_RE = re.compile(r"^[A-Z0-9_-]{1,64}$")


def _normalize_storage_key(
    *,
    symbol: str,
    market: str | None = None,
) -> tuple[str, str, str]:
    raw_symbol = str(symbol or "").strip()
    identity = resolve_symbol_identity(raw_symbol)
    if identity is not None:
        market_code = str(identity.market or "").strip().upper()
        canonical = str(identity.canonical or "").strip().upper()
    else:
        market_code = str(market or "").strip().upper()
        canonical = raw_symbol.upper()
    if not market_code or not _SAFE_COMPONENT_RE.fullmatch(market_code):
        raise ValueError(f"invalid atm_iv_history market: {market!r}")
    safe_name = canonical.replace(".", "_")
    if not safe_name or not _SAFE_COMPONENT_RE.fullmatch(safe_name):
        raise ValueError(f"invalid atm_iv_history symbol: {symbol!r}")
    return market_code, canonical, safe_name


def atm_iv_history_path(
    base_dir: Path,
    *,
    symbol: str,
    market: str | None = None,
) -> Path:
    """Return the canonical isolated path for one symbol's local ATM IV history."""

    market_code, _canonical, safe_name = _normalize_storage_key(
        symbol=symbol,
        market=market,
    )
    root = shared_state_dir(Path(base_dir))
    return root / "atm_iv_history" / market_code / f"{safe_name}.json"


def _assert_no_symlink_components(root: Path, target: Path) -> None:
    """Verify every existing component from root down to target is not a symlink."""

    root_abs = Path(os.path.abspath(os.fspath(root)))
    target_abs = Path(os.path.abspath(os.fspath(target)))
    try:
        rel = target_abs.relative_to(root_abs)
    except ValueError as exc:
        raise OSError("atm_iv_history path escapes shared state root") from exc
    cursor = root_abs
    if cursor.is_symlink():
        raise OSError("shared state root must not be a symlink")
    for part in rel.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise OSError(f"atm_iv_history path component must not be a symlink: {part}")


def _valid_trading_date(value: Any) -> str | None:
    raw = str(value or "").strip()[:10]
    if len(raw) != 10:
        return None
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError:
        return None


def _sanitize_observation(row: Mapping[str, Any]) -> dict[str, Any] | None:
    trading_date = _valid_trading_date(row.get("trading_date") or row.get("date"))
    raw_iv = row.get("atm_iv")
    if isinstance(raw_iv, bool):
        return None
    try:
        atm_iv = float(raw_iv) if raw_iv is not None else math.nan
    except (TypeError, ValueError):
        return None
    if trading_date is None or not math.isfinite(atm_iv) or not (ATM_IV_MIN_VALID <= atm_iv <= ATM_IV_MAX_VALID):
        return None

    def _opt_finite(key: str) -> float | None:
        val = row.get(key)
        if val is None or isinstance(val, bool):
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        return round(num, 6) if math.isfinite(num) else None

    raw_dte = row.get("reference_dte") if row.get("reference_dte") is not None else row.get("dte")
    ref_dte: int | None = None
    if raw_dte is not None and not isinstance(raw_dte, bool):
        try:
            dte_val = int(raw_dte)
            if dte_val >= 1:
                ref_dte = dte_val
        except (TypeError, ValueError):
            ref_dte = None

    return {
        "trading_date": trading_date,
        "atm_iv": round(atm_iv, 6),
        "selection_method": str(row.get("selection_method") or "").strip() or None,
        "contract_symbol": str(row.get("contract_symbol") or "").strip().upper() or None,
        "expiration": _valid_trading_date(row.get("expiration")),
        "reference_dte": ref_dte,
        "reference_strike": _opt_finite("reference_strike")
        if row.get("reference_strike") is not None
        else _opt_finite("strike"),
        "spot": _opt_finite("spot"),
        "reference_delta": _opt_finite("reference_delta")
        if row.get("reference_delta") is not None
        else _opt_finite("abs_delta"),
    }


def _read_observations_unchecked(
    *,
    root: Path,
    target: Path,
    expected_market: str,
    expected_canonical: str,
) -> list[dict[str, Any]]:
    _assert_no_symlink_components(root, target)
    if not target.exists() or not target.is_file():
        return []
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(target, flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except Exception:
        return []
    if not isinstance(payload, dict) or payload.get("schema_version") != ATM_IV_HISTORY_SCHEMA:
        return []
    if str(payload.get("market") or "").strip().upper() != expected_market:
        return []
    stored_symbol = str(payload.get("symbol") or "").strip().upper()
    if stored_symbol and stored_symbol != expected_canonical:
        return []
    raw_obs = payload.get("observations")
    if not isinstance(raw_obs, list):
        return []
    deduped: dict[str, dict[str, Any]] = {}
    for item in raw_obs:
        if not isinstance(item, Mapping):
            continue
        clean = _sanitize_observation(item)
        if clean is not None:
            deduped[str(clean["trading_date"])] = clean
    return [deduped[day] for day in sorted(deduped)]


def load_atm_iv_observations(
    *,
    base_dir: Path,
    symbol: str,
    market: str | None = None,
    as_of_date: str | None = None,
) -> list[dict[str, Any]]:
    """Strictly read-only load of local ATM IV observations (never creates dirs or files)."""

    try:
        market_code, canonical, _safe_name = _normalize_storage_key(
            symbol=symbol,
            market=market,
        )
        root = shared_state_dir(Path(base_dir))
        target = atm_iv_history_path(Path(base_dir), symbol=symbol, market=market)
        observations = _read_observations_unchecked(
            root=root,
            target=target,
            expected_market=market_code,
            expected_canonical=canonical,
        )
    except Exception:
        return []

    cutoff = _valid_trading_date(as_of_date) if as_of_date is not None else None
    if cutoff is not None:
        observations = [
            item for item in observations if str(item.get("trading_date") or "") <= cutoff
        ]
    return observations


def record_atm_iv_observation(
    *,
    base_dir: Path,
    symbol: str,
    trading_date: str,
    observation: Mapping[str, Any],
    market: str | None = None,
    max_sessions: int = ATM_IV_HISTORY_MAX_SESSIONS,
    read_only: bool = False,
) -> dict[str, Any] | None:
    """Atomically append/dedupe one daily ATM IV observation (fail-safe, never raises)."""

    if read_only:
        return None
    day = _valid_trading_date(trading_date)
    if day is None or not isinstance(observation, Mapping):
        return None
    clean = _sanitize_observation({**dict(observation), "trading_date": day})
    if clean is None:
        return None

    try:
        market_code, canonical, _safe_name = _normalize_storage_key(
            symbol=symbol,
            market=market,
        )
        root = shared_state_dir(Path(base_dir))
        target = atm_iv_history_path(Path(base_dir), symbol=symbol, market=market)
        _assert_no_symlink_components(root, target)
        existing = _read_observations_unchecked(
            root=root,
            target=target,
            expected_market=market_code,
            expected_canonical=canonical,
        )
        by_date = {str(item["trading_date"]): item for item in existing}
        by_date[day] = clean
        limit = max(1, int(max_sessions))
        retained = [by_date[key] for key in sorted(by_date)[-limit:]]
        payload = {
            "schema_version": ATM_IV_HISTORY_SCHEMA,
            "market": market_code,
            "symbol": canonical,
            "max_sessions": limit,
            "observations": retained,
        }
        ensure_private_directory(root / "atm_iv_history")
        ensure_private_directory(target.parent)
        _assert_no_symlink_components(root, target)
        atomic_write_private_text(
            target,
            json.dumps(payload, allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )
        return clean
    except Exception as exc:
        LOG.warning(
            "atm_iv_history_write_skipped symbol=%r error_type=%s",
            symbol,
            type(exc).__name__,
        )
        return None


def record_atm_iv_from_payload(
    *,
    base_dir: Path | None,
    payload: Mapping[str, Any] | None,
    allow_write: bool = True,
    allow_closed_market_reference: bool = False,
) -> dict[str, Any] | None:
    """Extract reference ATM IV from a verified live scan payload and persist atomically."""

    if not allow_write or allow_closed_market_reference or base_dir is None:
        return None
    if not isinstance(payload, Mapping):
        return None
    meta = payload.get("meta")
    if not isinstance(meta, Mapping):
        return None
    if str(meta.get("status") or "").strip().lower() != "ok":
        return None
    if str(meta.get("source_outcome") or "").strip().lower() != "success_rows":
        return None
    if meta.get("closed_market_reference"):
        return None
    underlier_obs = meta.get("underlier_observation")
    if (
        isinstance(underlier_obs, Mapping)
        and str(underlier_obs.get("status") or "").strip().lower() == "market_closed"
    ):
        return None
    trading_date = _valid_trading_date(meta.get("trading_date"))
    if trading_date is None:
        return None
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        return None
    symbol_hint = str(payload.get("underlier_code") or payload.get("symbol") or "").strip()
    if not symbol_hint:
        return None
    extracted = extract_reference_atm_iv(rows, spot=payload.get("spot"))
    if extracted is None:
        return None
    market_hint = None
    for row in rows:
        if isinstance(row, Mapping) and str(row.get("market") or "").strip():
            market_hint = str(row.get("market")).strip().upper()
            break
    return record_atm_iv_observation(
        base_dir=Path(base_dir),
        symbol=symbol_hint,
        market=market_hint,
        trading_date=trading_date,
        observation=extracted,
    )


__all__ = [
    "ATM_IV_HISTORY_MAX_SESSIONS",
    "ATM_IV_HISTORY_SCHEMA",
    "atm_iv_history_path",
    "load_atm_iv_observations",
    "record_atm_iv_from_payload",
    "record_atm_iv_observation",
]
