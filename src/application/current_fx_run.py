"""Immutable current FX quote for one formal tick run."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.performance.cash_conversion import RunFXError, decode_run_fx_snapshot as _decode
from src.application.payload_helpers import canonical_json_bytes_lines
from src.application.tick_run_workspace import (
    AccountRunConfigError,
    read_run_state_bytes_safely,
    write_run_state_bytes_once_safely,
)
from src.infrastructure.exchange_rates import current_exchange_rate_snapshot
from src.infrastructure.fetch_control import check_fetch_control


RUN_FX_NAME = "current_exchange_rates.v1.json"


def positive_fx_rate(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def exchange_rate_scalars_from_option_context(
    context: Mapping[str, Any],
) -> tuple[float | None, float | None]:
    raw_rates = context.get("exchange_rates")
    rates = raw_rates if isinstance(raw_rates, Mapping) else {}
    nested = rates.get("rates")
    rates_map = nested if isinstance(nested, Mapping) else rates
    usdcny = positive_fx_rate(rates_map.get("USDCNY"))
    hkd_cny = positive_fx_rate(rates_map.get("HKDCNY"))
    return ((1.0 / usdcny) if usdcny else None, hkd_cny)


def encode_run_fx_snapshot(snapshot: dict[str, Any], *, run_id: str) -> bytes:
    """Seal the owner's observation without changing its times or pair qualification."""
    return canonical_json_bytes_lines(
        {"schema_version": 1, "run_id": run_id, "snapshot_sha256": canonical_sha256(snapshot), "snapshot": snapshot}
    )


def load_run_fx_snapshot(*, base: Path, run_id: str) -> tuple[dict[str, Any], str]:
    try:
        raw = read_run_state_bytes_safely(base=base, run_id=run_id, name=RUN_FX_NAME)
    except AccountRunConfigError as exc:
        raise RunFXError("sealed FX artifact unavailable") from exc
    return _decode(raw, run_id=run_id)


def seal_run_fx_snapshot(
    *, base: Path, run_id: str, deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[dict[str, Any], str]:
    check_fetch_control(deadline, cancelled)
    path = Path(base).resolve() / "output_runs" / run_id / "state" / RUN_FX_NAME
    try:
        existing = load_run_fx_snapshot(base=base, run_id=run_id)
    except RunFXError as exc:
        if path.exists() or path.is_symlink() or str(exc) != "sealed FX artifact unavailable":
            raise
    else:
        check_fetch_control(deadline, cancelled)
        return existing
    snapshot = current_exchange_rate_snapshot(
        cache_path=Path(base).resolve() / "output_shared" / "state" / "rate_cache.json",
        **({"deadline": deadline, "cancelled": cancelled}
           if deadline is not None or cancelled is not None else {}),
    )
    check_fetch_control(deadline, cancelled)
    payload = encode_run_fx_snapshot(snapshot, run_id=run_id)
    check_fetch_control(deadline, cancelled)
    try:
        write_run_state_bytes_once_safely(
            base=base, run_id=run_id, name=RUN_FX_NAME, payload=payload,
        )
    except AccountRunConfigError as exc:
        raise RunFXError("sealed FX artifact conflicts with this run") from exc
    check_fetch_control(deadline, cancelled)
    sealed = load_run_fx_snapshot(base=base, run_id=run_id)
    check_fetch_control(deadline, cancelled)
    return sealed
