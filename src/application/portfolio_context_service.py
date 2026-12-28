from __future__ import annotations

import json
from concurrent.futures import CancelledError
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from domain.domain.risk_capacity import evaluate_cash_snapshot, broker_capacity_binding
from domain.domain.position_snapshot import (
    normalize_persisted_position_snapshot_input,
    position_snapshot_scope_errors,
)
from src.application.runtime_paths import resolve_runtime_root
from src.application.account_config import (
    build_account_portfolio_source_plan, resolve_futu_account_ids,
    resolve_account_type, resolve_account_longbridge_settings, resolve_account_broker,
)
from src.application.broker_provider import resolve_broker_portfolio_provider
from src.application.plugin_runtime import PluginUnavailableError
from src.application.config_defaults import cash_snapshot_ttl_sec
from src.application.futu_portfolio_context import infer_futu_portfolio_settings, _runtime_market
from src.infrastructure.exchange_rates import exchange_rate_observation_status, project_exchange_rate_snapshot, shared_exchange_rate_cache_path
from src.infrastructure.io_utils import atomic_write_json
from src.infrastructure.futu_gateway import check_fetch_control

_FX_NOT_PROVIDED = object()


JsonLoader = Callable[[Path], Optional[dict]]
Logger = Callable[[str], None]


def with_context_source(ctx: dict[str, Any], source: str) -> dict[str, Any]:
    out = dict(ctx)
    out["context_source"] = str(source)
    return out


def _read_json_from_path(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"expected JSON object: {path}")
    return payload


def portfolio_context_account_mismatch_reason(
    ctx: dict[str, Any],
    *,
    requested_account: str | None,
) -> str | None:
    account_norm = str(requested_account or "").strip()
    if not account_norm or not isinstance(ctx, dict):
        return None

    filters = ctx.get("filters")
    if isinstance(filters, dict):
        cached_account = str(filters.get("account") or "").strip()
        if cached_account and cached_account != account_norm:
            return f"filters.account requested={account_norm} cached={cached_account}"

    stocks = ctx.get("stocks_by_symbol")
    if not isinstance(stocks, dict):
        return None
    for symbol, row in stocks.items():
        if not isinstance(row, dict):
            continue
        stock_account = str(row.get("account") or "").strip()
        if stock_account and stock_account != account_norm:
            return f"stocks_by_symbol[{symbol}].account requested={account_norm} cached={stock_account}"
    return None


def _validate_portfolio_context_account(
    ctx: dict[str, Any],
    *,
    requested_account: str | None,
    log: Logger,
    source: str,
) -> bool:
    mismatch = portfolio_context_account_mismatch_reason(
        ctx,
        requested_account=requested_account,
    )
    if mismatch is None:
        return True
    log(f"[CTX] portfolio_context cache rejected due to account mismatch source={source} {mismatch}")
    return False


def cash_snapshot_evidence_is_complete(context: Mapping[str, Any]) -> bool:
    """Distinguish a sealed non-fresh verdict from missing qualification evidence."""
    snapshot = context.get("cash_snapshot")
    if not isinstance(snapshot, Mapping) or set(snapshot) != {
        "status", "reason_codes", "source_observed_at", "evaluated_at", "max_age_sec",
    }:
        return False
    if (not isinstance(snapshot["status"], str) or snapshot["status"] not in {"fresh", "stale", "unknown"}
            or not isinstance(snapshot["reason_codes"], list)
            or any(not isinstance(reason, str) or not reason for reason in snapshot["reason_codes"])):
        return False
    if (snapshot["status"] == "fresh") != (not snapshot["reason_codes"]):
        return False
    for key in ("source_observed_at", "evaluated_at"):
        value = snapshot[key]
        if value is None and snapshot["status"] == "unknown":
            continue
        try:
            if not isinstance(value, str) or datetime.fromisoformat(value.replace("Z", "+00:00")).utcoffset() is None:
                return False
        except (ValueError, TypeError, OverflowError):
            return False
    age = snapshot["max_age_sec"]
    return (age is None and snapshot["status"] == "unknown") or (type(age) is int and age > 0)


def cash_snapshot_is_usable(context: Mapping[str, Any]) -> bool:
    """Consume a well-formed shared verdict; never reconstruct one from legacy flags."""
    return cash_snapshot_evidence_is_complete(context) and context["cash_snapshot"]["status"] == "fresh"


def withdrawal_reserve_is_usable(context: Mapping[str, Any]) -> bool:
    """Keep withdrawal qualification separate from raw broker cash freshness."""
    reserve = context.get("withdrawal_reserve")
    if reserve is None:
        return context.get("portfolio_source_name") != "futu"
    return isinstance(reserve, Mapping) and reserve.get("status") == "available"


def assignment_cash_reserve_is_usable(context: Mapping[str, Any]) -> bool:
    """Keep assignment debit-confirmation reserve qualification explicit and fail closed for Futu."""
    reserve = context.get("assignment_cash_reserve")
    if reserve is None:
        return context.get("portfolio_source_name") != "futu"
    return isinstance(reserve, Mapping) and reserve.get("status") == "available"


def _expected_capacity_authority(config: Mapping[str, Any], *, account: str | None) -> dict[str, Any]:
    if resolve_account_type(dict(config), account=account) == "longbridge":
        settings = resolve_account_longbridge_settings(config, account=account)
        from src.infrastructure.longbridge_gateway import credential_binding_fingerprint

        fingerprint = None
        try:
            current = credential_binding_fingerprint(settings)
            if current == settings.get("credential_binding_sha256"):
                fingerprint = current
        except ValueError:
            pass
        return {"logical_account": str(account or "").strip().lower(),
                "broker_id": "longbridge", "broker_account_id": settings["account_id"],
                "credential_binding_sha256": fingerprint,
                "trd_env": settings["trd_env"], "market": _runtime_market(config, fallback="CNY")}
    try:
        ids = resolve_futu_account_ids(config, account=account)
        settings = infer_futu_portfolio_settings(config, account=account)
    except ValueError:
        ids, settings = [], {}
    portfolio_cfg = config.get("portfolio") or {}
    base_currency = str(portfolio_cfg.get("base_currency") or "CNY")
    return {
        "logical_account": str(account or "").strip().lower(),
        "futu_account_id": str(ids[0]) if len(ids) == 1 else None,
        "trd_env": settings.get("trd_env"),
        "market": _runtime_market(config, fallback=base_currency),
    }


def evaluate_account_cash_snapshot(
    context: Mapping[str, Any], *, config: Mapping[str, Any], account: str | None,
    evaluated_at: datetime,
) -> dict[str, Any]:
    """Evaluate retained or live cash with the same effective account policy."""
    try:
        ttl = cash_snapshot_ttl_sec(config)
    except ValueError:
        ttl = None
    expected = _expected_capacity_authority(config, account=account)

    return evaluate_cash_snapshot(
        context, expected_authority=expected, evaluated_at=evaluated_at, max_age_sec=ttl,
    )


def cash_snapshot_evidence(context: Mapping[str, Any]) -> dict[str, Any]:
    """Stable decision inputs; evaluation time and the derived verdict are excluded."""
    keys = (
        "portfolio_source_name", "capacity_authority", "capacity_identity_hash",
        "filters", "source_account_identifiers", "cash_by_currency",
        "cash_native_by_currency", "cash_native_effective_by_currency",
        "cash_aggregate_by_display_currency", "cash_aggregate_total_by_display_currency",
        "cash_display_currency",
        "cash_balance_reliable", "cash_balance_unavailable_by_row",
        "cash_source_observed_at", "cash_source_observation_status",
        "source_observation_status", "cash_provider_error",
        "assignment_pending", "withdrawal_reserve", "assignment_cash_reserve",
        "reserve_runtime_root", "cash_gross_by_currency",
    )
    snapshot = context.get("cash_snapshot")
    return {**{key: deepcopy(context[key]) for key in keys if key in context},
            "max_age_sec": snapshot.get("max_age_sec") if isinstance(snapshot, Mapping) else None}


def portfolio_position_snapshot_errors(
    context: Mapping[str, Any], *, account: str | None = None,
    asset_type: str = "stock", now_utc: datetime | None = None,
    max_age_seconds: int = 300, market: str | None = None,
) -> list[str]:
    """Adapt current or frozen account evidence to the canonical holdings contract."""
    authority = broker_capacity_binding(context)
    snapshot = context.get("position_snapshot_input")
    if (authority.get("status") != "available"
            or not authority.get("broker_account_id") or not authority.get("trd_env")
            or not isinstance(snapshot, Mapping)):
        return ["position_snapshot_authority_unavailable"]
    if context.get("position_refresh_error"):
        return ["position_snapshot_refresh_unavailable"]
    filters = context.get("filters")
    filters = filters if isinstance(filters, Mapping) else {}
    account_value = str(account or context.get("portfolio_source_account") or filters.get("account") or "").strip().lower()
    if not account_value:
        return ["position_snapshot_account_unavailable"]
    if (context.get("portfolio_source_account") not in (None, "", account_value)
            or str(authority.get("logical_account") or "").lower() != account_value
            or portfolio_context_account_mismatch_reason(dict(context), requested_account=account_value)):
        return ["position_snapshot_account_mismatch"]
    try:
        if now_utc is None:
            evaluation = context.get("cash_snapshot")
            evaluated_at = evaluation.get("evaluated_at") if isinstance(evaluation, Mapping) else None
            now_utc = datetime.fromisoformat(str(evaluated_at).replace("Z", "+00:00")) if evaluated_at is not None else datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            return ["position_snapshot_evaluation_time_invalid"]
        return position_snapshot_scope_errors(
            snapshot, account_label=account_value,
            external_account_id=authority["broker_account_id"], environment=str(authority["trd_env"]),
            broker_id=authority["broker_id"],
            market=str(market or authority.get("market") or ""), asset_type=asset_type,
            now_utc=now_utc, max_age_seconds=max_age_seconds,
        )
    except (TypeError, ValueError, OverflowError):
        return ["position_snapshot_invalid"]


def load_account_portfolio_context(
    *,
    market: str,
    account: str | None,
    state_dir: Path,
    log: Logger,
    runtime_config: dict[str, Any] | None,
    portfolio_source: str | None,
    fetch_futu_portfolio_context_fn: Callable[..., dict[str, Any]],
    load_json_fn: JsonLoader = _read_json_from_path,
    write_cache: bool = True,
    persist_withdrawals: bool | None = None,
    exchange_rate_observation: Mapping[str, Any] | None | object = _FX_NOT_PROVIDED,
    exchange_rate_cache_path: Path | None = None,
    include_options: bool = False,
    required_position_asset_types: tuple[str, ...] = (),
    now_utc: datetime | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    config = runtime_config or {}
    port_path = (state_dir / "portfolio_context.json").resolve()
    source_plan = build_account_portfolio_source_plan(config, account=account, portfolio_source=portfolio_source)
    ttl = None
    try:
        ttl = cash_snapshot_ttl_sec(config)
    except ValueError as exc:
        log(f"[CTX] cash config unavailable: {exc}")

    assets = required_position_asset_types or (("stock", "option") if include_options else ())
    position_max_age = 60 if include_options else 300
    expected_authority = _expected_capacity_authority(config, account=account) if assets else {}

    def position_errors(context: dict[str, Any]) -> list[str]:
        authority = context.get("capacity_authority")
        if assets and (not isinstance(authority, Mapping)
                or any(not value or authority.get(key) != value for key, value in expected_authority.items())):
            return ["position_snapshot_authority_mismatch"]
        return sorted({error for asset in assets for error in portfolio_position_snapshot_errors(
            context, account=account, asset_type=asset, max_age_seconds=position_max_age,
        )})

    def evaluate(context: dict[str, Any], source: str) -> dict[str, Any]:
        result = deepcopy(context)
        result["context_source"] = source
        result["cash_snapshot"] = evaluate_account_cash_snapshot(
            result, config=config, account=account,
            evaluated_at=now_utc or datetime.now(timezone.utc),
        )
        fx = exchange_rate_observation if exchange_rate_observation is not _FX_NOT_PROVIDED else result.get("exchange_rates")
        result["exchange_rates"] = project_exchange_rate_snapshot(fx, purpose="capacity", now=now_utc) if isinstance(fx, Mapping) else None
        result["exchange_rate_status"] = exchange_rate_observation_status(result["exchange_rates"])
        check_fetch_control(deadline, cancelled)
        return result

    try:
        provider = resolve_broker_portfolio_provider(config, account=account, futu_provider=fetch_futu_portfolio_context_fn)
    except PluginUnavailableError as exc:
        log(f"[CTX] broker portfolio unavailable: {exc}")
        return evaluate({"cash_provider_error": type(exc).__name__, "errors": [str(exc)]}, "unavailable")

    if ttl is None:
        return evaluate({}, "unavailable")
    trusted_cached_cash = None
    try:
        cached = load_json_fn(port_path)
    except (TimeoutError, CancelledError):
        raise
    except Exception:
        cached = None
    # A cached amount cannot attest that PM has no new withdrawal or correction.
    needs_current_pending_evidence = source_plan.primary_source == "futu"
    if needs_current_pending_evidence and isinstance(cached, dict):
        _validate_portfolio_context_account(cached, requested_account=account, log=log, source="account_cache")
    if (
        isinstance(cached, dict)
        and cached.get("cash_source") != "futu_cash_like_assets_with_pm_mmf"
        and not (isinstance(cached.get("assignment_pending"), dict)
                 and cached["assignment_pending"].get("status") not in {None, "none"})
    ):
        cached_snapshot = cached.get("position_snapshot_input")
        if isinstance(cached_snapshot, Mapping):
            cached = deepcopy(cached)
            cached["position_snapshot_input"] = (
                normalize_persisted_position_snapshot_input(cached_snapshot)
            )
        result = evaluate(cached, "account_cache")
        errors = position_errors(result)
        account_valid = _validate_portfolio_context_account(result, requested_account=account, log=log, source="account_cache")
        if cash_snapshot_is_usable(result) and not errors and account_valid and not needs_current_pending_evidence:
            log(f"[CTX] portfolio_context source=account_cache account={account or '-'}")
            check_fetch_control(deadline, cancelled)
            return result
        if cash_snapshot_is_usable(result) and account_valid and (errors or needs_current_pending_evidence):
            trusted_cached_cash = result
    kwargs: dict[str, Any] = {
        "cfg": config, "account": account, "market": resolve_account_broker(config, account=account) if source_plan.primary_source != "futu" else str(market), "base_currency": str((config.get("portfolio") or {}).get("base_currency") or "CNY"),
        "write_cache": write_cache,
        "exchange_rate_cache_path": exchange_rate_cache_path or shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=Path(__file__).resolve().parents[2]).runtime_root),
    }
    if source_plan.primary_source == "futu" and persist_withdrawals is not None:
        kwargs["persist_withdrawals"] = persist_withdrawals
    if include_options:
        kwargs["include_options"] = True
    if exchange_rate_observation is not _FX_NOT_PROVIDED:
        kwargs["exchange_rate_observation"] = exchange_rate_observation
    if source_plan.primary_source == "futu" and (deadline is not None or cancelled is not None):
        kwargs.update(deadline=deadline, cancelled=cancelled)
    try:
        check_fetch_control(deadline, cancelled)
        context = provider(**kwargs)
        check_fetch_control(deadline, cancelled)
        if not isinstance(context, dict):
            raise ValueError("portfolio response is not an object")
    except (TimeoutError, CancelledError):
        raise
    except PluginUnavailableError as exc:
        log(f"[WARN] broker portfolio unavailable: {exc}")
        return evaluate({"cash_provider_error": type(exc).__name__, "errors": [str(exc)]}, "unavailable")
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        log(f"[WARN] portfolio cash provider unavailable: {exc}")
        if trusted_cached_cash is not None:
            result = {**trusted_cached_cash, "position_refresh_error": type(exc).__name__}
            if needs_current_pending_evidence:
                result["withdrawal_reserve"] = {"status": "unavailable", "reason": "withdrawal_pm_unavailable",
                                                "reserved_by_currency": {}}
            return result
        return evaluate({"cash_provider_error": type(exc).__name__}, "unavailable")
    direct_source = source_plan.primary_source + "_direct"
    result = evaluate(context, direct_source)
    if not _validate_portfolio_context_account(result, requested_account=account, log=log, source=direct_source):
        raise ValueError(f"{direct_source} account mismatch")
    errors = position_errors(result)
    if errors and isinstance(result.get("position_snapshot_input"), dict):
        result["position_snapshot_input"]["errors"] = errors
    check_fetch_control(deadline, cancelled)
    if write_cache:
        atomic_write_json(port_path, result)
    log(f"[CTX] portfolio_context source={direct_source} account={account or '-'}")
    check_fetch_control(deadline, cancelled)
    return result
