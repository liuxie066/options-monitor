"""Ledger and runtime-config bridge helpers for Short Put assignment cash reserves."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Mapping

from src.application.account_config import resolve_futu_account_ids
from src.application.agent_tool_config import load_runtime_config
from src.application.assignment_cash_reserve import (
    database_path as assignment_database_path,
    observe_assignment_cash_reserves,
    persisted_state_fingerprint_for_row,
    read_state as read_assignment_reserve_state,
    transaction as assignment_reserve_transaction,
    verify_current_assignment_reserves_local,
)
from src.application.broker_identity import infer_futu_broker_settings_offline as infer_futu_portfolio_settings
from src.application.ledger.api import (
    ReserveVerificationDriftError,
    log_cash_position_snapshot_mismatch,
    read_coherent_ledger_assignment_snapshot,
    read_ledger_generation_watermark_readonly,
    resolve_position_ledger_sqlite_path,
    verify_current_futu_reserves_readonly as _verify_current_futu_reserves_readonly_impl,
)
from src.application.runtime_paths import resolve_runtime_root
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.application.withdrawal_reserve import verify_current_withdrawal_state_local


_LOGGER = logging.getLogger(__name__)


def verify_current_futu_reserves_readonly(
    *,
    account: str,
    context: Mapping[str, Any],
    runtime_root: str | Path,
    decision_state_fingerprint: str | None = None,
    ledger_sqlite_path: str | Path | None = None,
    trade_events: Any | None = None,
) -> dict[str, Any] | None:
    """Thin public bridge wrapper delegating to ledger.api.verify_current_futu_reserves_readonly."""
    return _verify_current_futu_reserves_readonly_impl(
        account=account,
        context=context,
        runtime_root=runtime_root,
        decision_state_fingerprint=decision_state_fingerprint,
        ledger_sqlite_path=ledger_sqlite_path,
        trade_events=trade_events,
        read_coherent_snapshot_fn=read_coherent_ledger_assignment_snapshot,
        read_watermark_fn=read_ledger_generation_watermark_readonly,
        assignment_reserve_transaction_fn=assignment_reserve_transaction,
        read_assignment_reserve_state_fn=read_assignment_reserve_state,
        assignment_database_path_fn=assignment_database_path,
        persisted_state_fingerprint_fn=persisted_state_fingerprint_for_row,
        verify_withdrawal_fn=verify_current_withdrawal_state_local,
        verify_assignment_fn=verify_current_assignment_reserves_local,
    )


def load_live_assignment_write_context(
    *,
    account: str,
    config: Mapping[str, Any] | None = None,
    config_key: str | None = None,
    config_path: str | Path | None = None,
    data_config: str | Path | None = None,
    base: Path | None = None,
    runtime_root: str | Path | None = None,
) -> tuple[str | None, list[dict[str, Any]] | None, bool, Path]:
    """Resolve live Futu physical binding and strictly read-only ledger events for write verification."""
    repo_root = (base or Path(__file__).resolve().parents[2]).resolve()
    resolved_root = (
        Path(runtime_root).resolve()
        if runtime_root is not None
        else resolve_runtime_root(repo_root=repo_root).runtime_root
    )
    cfg_dict: dict[str, Any] | None = dict(config) if isinstance(config, Mapping) else None
    resolved_cfg_path: Path | None = Path(config_path).resolve() if config_path else None
    if cfg_dict is None and (config_path or config_key):
        resolved_cfg_path, cfg_dict = load_runtime_config(
            config_key=config_key or "us",
            config_path=str(config_path) if config_path else None,
        )

    current_binding: str | None = None
    if cfg_dict is not None:
        ids = resolve_futu_account_ids(cfg_dict, account=account)
        if len(ids) != 1:
            raise ValueError(f"assignment_reserve_binding_unavailable: account={account}")
        settings = infer_futu_portfolio_settings(cfg_dict, account=account)
        trd_env = str(settings.get("trd_env") or "REAL").strip().upper()
        current_binding = f"futu:{trd_env}:{ids[0]}"

    live_events: list[dict[str, Any]] | None = None
    ledger_trusted = True
    if data_config is not None or cfg_dict is not None:
        ledger_base = resolved_cfg_path.parent if resolved_cfg_path is not None else repo_root
        sqlite_path = resolve_position_ledger_sqlite_path(
            base=ledger_base,
            cfg=cfg_dict,
            data_config=data_config,
            config_path=resolved_cfg_path,
            runtime_root=resolved_root,
        )
        coherent = read_coherent_ledger_assignment_snapshot(
            sqlite_path,
            account=account,
            use_writer_lock=False,
        )
        live_events = list(coherent["trade_events"])
        ledger_trusted = bool(coherent["trusted"])

    return current_binding, live_events, ledger_trusted, resolved_root


def attach_futu_assignment_cash_reserve(
    *,
    context: Mapping[str, Any],
    account: str | None,
    data_config: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
    base: Path | None = None,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
    ledger_repo: Any | None = None,
    persist: bool = False,
    now_ms: int | None = None,
    expected_decision_state_fingerprint: str | None = None,
    market_day_status_fn: Callable[..., Any] | None = scheduled_market_day_status,
) -> dict[str, Any]:
    """Attach canonical Bucket 3 assignment reserve summary & runtime root to a Futu portfolio context.

    Longbridge and non-Futu contexts are returned unchanged.
    Any missing/untrusted Futu ledger or binding fails closed (status='unavailable'),
    never silently substituted with zero.
    """
    out = dict(context)
    if out.get("portfolio_source_name") != "futu":
        return out

    repo_root = (base or Path(__file__).resolve().parents[2]).resolve()
    effective_root = (
        Path(runtime_root).resolve()
        if runtime_root is not None
        else resolve_runtime_root(repo_root=repo_root).runtime_root
    )
    out["reserve_runtime_root"] = str(effective_root)

    account_norm = str(
        account
        or out.get("portfolio_source_account")
        or (out.get("filters") or {}).get("account")
        or ""
    ).strip().lower()
    authority = out.get("capacity_authority") if isinstance(out.get("capacity_authority"), Mapping) else {}
    acc_id = str(authority.get("futu_account_id") or "").strip()
    trd_env = str(authority.get("trd_env") or "").strip()
    if not account_norm or not acc_id or not trd_env:
        out["assignment_cash_reserve"] = {
            "status": "unavailable",
            "reason": "assignment_reserve_binding_unavailable",
            "account": account_norm,
            "binding": "",
            "reserved_by_currency": {},
            "blocked_currencies": [],
        }
        return out

    binding = f"futu:{trd_env}:{acc_id}"
    try:
        target_repo: Any
        if ledger_repo is not None:
            target_repo = ledger_repo
        else:
            target_repo = resolve_position_ledger_sqlite_path(
                base=repo_root,
                cfg=dict(cfg) if isinstance(cfg, Mapping) else None,
                data_config=data_config,
                config_path=config_path,
                runtime_root=effective_root,
            )
        coherent = read_coherent_ledger_assignment_snapshot(
            target_repo,
            account=account_norm,
            as_of_ms=now_ms,
            use_writer_lock=bool(persist),
        )
        if not coherent.get("trusted"):
            out["assignment_cash_reserve"] = {
                "status": "unavailable",
                "reason": f"assignment_reserve_ledger_untrusted:{coherent.get('snapshot_status') or coherent.get('error') or 'unknown'}",
                "account": account_norm,
                "binding": binding,
                "reserved_by_currency": {},
                "blocked_currencies": [],
            }
            return out
        live_fp = str((coherent.get("ledger_watermark") or {}).get("decision_state_fingerprint") or "").strip() or None
        if (
            expected_decision_state_fingerprint
            and live_fp
            and live_fp != str(expected_decision_state_fingerprint).strip()
        ):
            log_cash_position_snapshot_mismatch(
                _LOGGER,
                consumer="attach_futu_assignment_cash_reserve",
                account=account_norm,
                drift_source="ledger",
                sub_reason="attach_expected_decision_fingerprint_mismatch",
                expected_fp=str(expected_decision_state_fingerprint).strip(),
                observed_fp=live_fp,
                live_inbox_fp=str((coherent.get("ledger_watermark") or {}).get("inbox_state_fingerprint") or "") or None,
            )
            out["assignment_cash_reserve"] = {
                "status": "unavailable",
                "reason": "cash_position_snapshot_mismatch",
                "account": account_norm,
                "binding": binding,
                "reserved_by_currency": {},
                "blocked_currencies": [],
                "expected_decision_state_fingerprint": str(expected_decision_state_fingerprint).strip(),
                "observed_decision_state_fingerprint": live_fp,
            }
            return out
        summary = observe_assignment_cash_reserves(
            account=account_norm,
            binding=binding,
            trade_events=coherent["trade_events"],
            ledger_watermark=coherent["ledger_watermark"],
            runtime_root=effective_root,
            persist=persist,
            now_ms=now_ms,
            market_day_status_fn=market_day_status_fn,
        )
        out["assignment_cash_reserve"] = summary
        return out
    except Exception as exc:
        out["assignment_cash_reserve"] = {
            "status": "unavailable",
            "reason": f"assignment_reserve_ledger_unavailable:{type(exc).__name__}",
            "account": account_norm,
            "binding": binding,
            "reserved_by_currency": {},
            "blocked_currencies": [],
        }
        return out


__all__ = [
    "ReserveVerificationDriftError",
    "attach_futu_assignment_cash_reserve",
    "load_live_assignment_write_context",
    "log_cash_position_snapshot_mismatch",
    "verify_current_futu_reserves_readonly",
]
