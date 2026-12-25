"""Manage position lots via trade events.

Supports open, buy-to-close, and list flows on top of the
trade-events / position-lots model.
"""

from __future__ import annotations

from src.application.trades.attribution import apply_referenced_trade_attribution

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, cast

from domain.domain.trade_contract_identity import require_option_multiplier
from domain.domain.ledger.position_fields import (
    normalize_account,
    normalize_broker,
)
from src.application.config_loader import resolve_data_config_path
from src.application.ledger.api import (
    activate_position_projection_checkpoints,
    apply_current_decision_projection_migration,
    apply_position_projection_migration,
    build_current_decision_projection_migration_inventory,
    build_lot_identity_migration_inventory,
    build_position_projection_migration_inventory,
    current_decision_projection_migration_status,
    deactivate_position_projection_checkpoints,
    format_position_cash_secured,
    format_position_money,
    inspect_ledger_stores,
    ledger_store_payload,
    ledger_store_write_guard,
    lot_parity_probe_summary,
    run_lot_parity_probe,
    list_trade_lifecycle_cases,
    list_trade_lifecycle_evidence,
    list_position_rows,
    list_combo_pair_inferences,
    open_position_ledger_from_runtime_config,
    open_position_query_ledger_from_data_config,
    open_trade_reconciliation_evidence_repo,
    position_projection_migration_status,
    record_trade_event_void,
    refresh_position_lot_projection,
    resolve_ledger_store,
    resolve_position_data_config_path,
    resolve_position_ledger_sqlite_path,
    preview_trade_event_void,
    verify_position_lot_projection,
    verify_current_decision_projection_migration,
    verify_lot_identity_migration,
    verify_position_projection_migration,
)
from src.application.ledger.api import (
    apply_lifecycle_migration_manifest,
    build_lifecycle_migration_inventory,
    select_lifecycle_migration_targets,
)
from src.application.positions.auto_close import main as run_option_positions_auto_close
from src.application.positions.workflows import (
    ManualCloseMatchError,
    execute_manual_adjust,
    execute_manual_assignment,
    execute_manual_assigned_stock_sale,
    execute_manual_close,
    execute_manual_exercise,
    execute_manual_open,
    format_manual_close_match_error,
)
from src.application.positions.inspection import build_lot_event_history, inspect_projection_state
from src.application.trade_time_format import add_trade_time_beijing
from src.application.trades.lifecycle_reconciliation import (
    discover_lifecycle_cases,
    lifecycle_case_read_model,
    reconcile_lifecycle_evidence,
)
from src.application.trades.account_mapping import (
    resolve_trade_intake_config,
)
from src.application.account_config import resolve_account_broker_binding_sets
from src.application.futu_quote_routing import resolve_futu_quote_route
from src.application.trades.lifecycle_runtime import (
    reconcile_due_lifecycle_cases_for_source,
)
from src.application.trades.lifecycle_batch_dispatcher import (
    resolve_lifecycle_receipt_dispatch_scope,
)
from src.application.trades.inbox import (
    SettlementAttemptClaimOwnershipLost,
    resolve_ambiguous_settlement_attempt,
)
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.trades.state import (
    append_lifecycle_attempt_checkpoint_seal,
    append_settlement_observation_failures,
    append_trade_intake_audit,
)
from src.application.trades.lifecycle_outbox import (
    dispatch_notification_batch_once,
    plan_notification_batch,
    reconcile_notification_batch,
    reconcile_unknown_notification,
)
from src.application.trades.manual_lifecycle_resolution import (
    resolve_lifecycle_manually,
)
from src.application.trades.receipt import (
    resolve_trade_lifecycle_notification_batch_route,
    send_trade_lifecycle_outbox_payload,
)
from src.application.cash_conversion import utc_now_ms
from src.application.wheel.config import resolve_wheel_config
from src.infrastructure.futu_gateway import (
    build_ready_futu_broker_gateway,
    build_ready_futu_quote_gateway,
)
from src.application.trades.review import replay_trade_events
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.write_contract import attach_write_contract, write_control
from src.interfaces.cli.cli_runtime import (
    apply_json_mode_to_namespace,
    attach_global_flags_to_parser,
    capture_argparse_stderr,
    emit_error_json,
    emit_json,
    is_json_mode,
)
from src.interfaces.cli.ledger_write_safety import add_write_flags as _add_local_write_flags
from src.interfaces.cli.ledger_write_safety import guard_ledger_write as _guard_write
from src.interfaces.cli.ledger_write_safety import resolve_cli_write_control as _resolve_write_control
from src.interfaces.cli.ledger_write_safety import runtime_root_arg as _runtime_root_arg


def _resolve_path_under(path: str | Path, *, base: Path) -> Path:
    resolved = Path(path).expanduser()
    if not resolved.is_absolute():
        resolved = (base / resolved).resolve()
    return resolved


def _load_json_object(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"expected JSON object: {path}")
    return payload


def _lifecycle_receipt_enabled_accounts(
    intake_config: dict[str, Any],
) -> set[str]:
    return set(resolve_lifecycle_receipt_dispatch_scope(intake_config)["allowed_accounts"])


def _lifecycle_dispatch_write_applied(
    result: dict[str, Any],
) -> bool:
    if isinstance(result.get("batch"), dict):
        return True
    planning = result.get("planning")
    if isinstance(planning, dict) and str(
        planning.get("status") or ""
    ) == "created":
        return True
    recovery = result.get("recovery")
    if not isinstance(recovery, dict):
        return False
    return any(
        int(recovery.get(key) or 0) > 0
        for key in (
            "reclaimed_claimed_count",
            "frozen_unknown_count",
        )
    )


def _high_risk_write_control(args: argparse.Namespace, *, command_name: str) -> dict[str, bool]:
    """Resolve the write control for a high-risk subcommand, or exit before any write."""

    if (
        bool(getattr(args, "confirm", False)) or bool(getattr(args, "yes", False))
    ) and not bool(getattr(args, "apply", False)):
        raise SystemExit(f"{command_name} requires --apply together with --confirm or --yes")
    control = _resolve_write_control(args, command_name=command_name, high_risk=True)
    if not control["write_requested"]:
        raise SystemExit(f"{command_name} requires --apply and --confirm or --yes")
    return control


def _parse_json_object_arg(raw: str | None, *, name: str) -> dict[str, Any] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"{name} must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict) or not payload:
        raise SystemExit(f"{name} must be a non-empty JSON object")
    return dict(payload)


def _store_inspect_data_config(args: argparse.Namespace, *, base: Path) -> tuple[Path, Path | None]:
    config_ref = str(getattr(args, "store_config", "") or "").strip()
    explicit_data_config = str(getattr(args, "store_data_config", "") or getattr(args, "data_config", "") or "").strip()
    if not config_ref:
        return resolve_data_config_path(base=base, data_config=(explicit_data_config or None)), None

    config_path = _resolve_path_under(config_ref, base=base)
    if explicit_data_config:
        return _resolve_path_under(explicit_data_config, base=base), config_path

    cfg = _load_json_object(config_path)
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}
    data_ref = str(portfolio_cfg.get("data_config") or "").strip() if isinstance(portfolio_cfg, dict) else ""
    if data_ref:
        data_path = Path(data_ref).expanduser()
        if not data_path.is_absolute():
            data_path = (config_path.parent / data_path).resolve()
        return data_path, config_path
    return (config_path.parent / "portfolio.runtime.json").resolve(), config_path


def _run_lot_parity_probe_for_report(
    *,
    repo: Any,
    ledger_store: dict[str, object],
) -> dict[str, Any]:
    """Run the tier-1 lot parity probe on its own read-only connection.

    Deliberately *not* through ``repo``: that object is the write-capable repo
    the surrounding write commands share, and reusing it would make "zero
    writes" an intention rather than a property of the connection. The repo is
    consulted only to locate the store file.
    """
    sqlite_path = ledger_store.get("sqlite_path") or getattr(repo, "db_path", None)
    if not sqlite_path:
        raise ValueError("lot parity probe requires a resolvable sqlite store path")
    return cast(dict[str, Any], run_lot_parity_probe(sqlite_path=str(sqlite_path)))


def _print_store_inspect_text(payload: dict[str, object]) -> None:
    active_raw = payload.get("active")
    summary_raw = payload.get("summary")
    active = cast(dict[str, object], active_raw) if isinstance(active_raw, dict) else {}
    summary = cast(dict[str, object], summary_raw) if isinstance(summary_raw, dict) else {}
    print("# option_positions store")
    print(f"active: {active.get('sqlite_path')}")
    print(f"runtime_root: {active.get('runtime_root')} ({active.get('runtime_root_source')})")
    print(
        "active_counts: "
        f"trade_events={active.get('trade_event_count')} "
        f"position_lots={active.get('position_lot_count')} "
        f"exists={active.get('db_exists')}"
    )
    print(
        "summary: "
        f"existing={summary.get('existing_candidate_count')} "
        f"populated={summary.get('populated_candidate_count')} "
        f"multiple_populated={summary.get('multiple_populated')}"
    )
    candidates = payload.get("candidates")
    if isinstance(candidates, list):
        print("# candidates")
        for item in candidates:
            if not isinstance(item, dict):
                continue
            item_map = cast(dict[str, object], item)
            roles_raw = item_map.get("roles")
            roles = ",".join(str(role) for role in roles_raw) if isinstance(roles_raw, list) else ""
            print(
                f"- {roles or '-'} | exists={item_map.get('exists')} "
                f"trade_events={item_map.get('trade_event_count')} "
                f"position_lots={item_map.get('position_lot_count')} | {item_map.get('path')}"
            )
    warnings = payload.get("warnings")
    if isinstance(warnings, list) and warnings:
        print("# warnings")
        for warning in warnings:
            print(f"- {warning}")


def _json_or_text_format(args: argparse.Namespace) -> str:
    return str(getattr(args, "format", "") or "text")


def _add_runtime_root_arg(
    parser: argparse.ArgumentParser,
    *,
    default: Any = argparse.SUPPRESS,
    help_text: str = "runtime root for active ledger store, e.g. /var/lib/options-monitor",
) -> None:
    parser.add_argument("--runtime-root", default=default, help=help_text)


def resolve_option_positions_repo(*, read_only: bool = False, **kwargs: Any) -> tuple[Path, Any]:
    """Resolve the query or controlled-write ledger for the selected command."""
    if read_only:
        return open_position_query_ledger_from_data_config(**kwargs)
    return open_position_ledger_from_runtime_config(**kwargs)


def _register_basic_ledger_parsers(sub: Any) -> None:
    p_list = sub.add_parser('list', help='list records')
    _add_runtime_root_arg(p_list)
    p_list.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_list.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_list.add_argument('--broker', default='富途')
    p_list.add_argument('--account', default=None)
    p_list.add_argument('--status', default='open', choices=['open', 'close', 'all'])
    p_list.add_argument('--query', default=None)
    p_list.add_argument('--symbol', default=None)
    p_list.add_argument('--option-type', choices=['put', 'call'], default=None)
    p_list.add_argument('--side', choices=['short', 'long', 'buy', 'sell'], default=None)
    p_list.add_argument('--strike', type=float, default=None)
    p_list.add_argument('--exp', default=None)
    p_list.add_argument('--expiration-month', default=None)
    p_list.add_argument('--expiration-start', default=None)
    p_list.add_argument('--expiration-end', default=None)
    p_list.add_argument('--format', default='text', choices=['text', 'json'])
    p_list.add_argument('--limit', type=int, default=50)
    p_list.add_argument('--exp-within-days', type=int, default=None, help='only include rows expiring within N days from today')

    p_add = sub.add_parser('add', help='add a record')
    _add_runtime_root_arg(p_add)
    p_add.add_argument('--broker', default='富途')
    p_add.add_argument('--account', required=True)
    p_add.add_argument('--symbol', required=True)
    p_add.add_argument('--option-type', required=True, choices=['put', 'call'])
    p_add.add_argument('--side', required=True, choices=['short', 'long'])
    p_add.add_argument('--contracts', type=int, required=True)
    p_add.add_argument('--currency', default=None, choices=['USD', 'HKD', 'CNY'], help='optional; inferred from symbol when omitted (.HK => HKD, otherwise USD)')
    p_add.add_argument('--strike', type=float, required=True, help='option strike')
    p_add.add_argument('--multiplier', type=require_option_multiplier, required=True, help='contract multiplier')
    p_add.add_argument('--exp', required=True, help='YYYY-MM-DD')
    p_add.add_argument('--premium-per-share', type=float, required=True, help='premium per share; positive, up to 3 decimals')
    p_add.add_argument('--underlying-share-locked', type=int, default=None, help='for CC locking shares')
    p_add.add_argument('--note', default=None)
    p_add.add_argument(
        '--request-id',
        required=True,
        help='stable idempotency key reused for preview, apply, and retry',
    )
    p_add.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_add, high_risk=True)

    p_buy_close = sub.add_parser('buy-close', help='buy to close a position by record_id or strict unique selector')
    _add_runtime_root_arg(p_buy_close)
    p_buy_close.add_argument('--record-id', default=None)
    p_buy_close.add_argument('--broker', default='富途')
    p_buy_close.add_argument('--account', default=None, help='required when --record-id is omitted')
    p_buy_close.add_argument('--symbol', default=None, help='required when --record-id is omitted')
    p_buy_close.add_argument('--option-type', default=None, choices=['put', 'call'], help='required when --record-id is omitted')
    p_buy_close.add_argument('--side', default='short', choices=['short', 'long'], help='target position side; buy-close normally targets short')
    p_buy_close.add_argument('--strike', type=float, default=None, help='required when --record-id is omitted')
    p_buy_close.add_argument('--exp', default=None, help='YYYY-MM-DD; required when --record-id is omitted')
    p_buy_close.add_argument('--contracts', type=int, required=True, help='contracts to close; supports partial close')
    p_buy_close.add_argument('--close-price', type=float, required=True, help='close price per share/contract unit; positive, up to 3 decimals')
    p_buy_close.add_argument('--close-reason', default='manual_buy_to_close')
    p_buy_close.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_buy_close, high_risk=True)

    p_assign = sub.add_parser('assign', help='record an option assignment by record_id or strict selector')
    _add_runtime_root_arg(p_assign)
    p_assign.add_argument('--record-id', default=None)
    p_assign.add_argument('--broker', default='富途')
    p_assign.add_argument('--account', default=None, help='required when --record-id is omitted')
    p_assign.add_argument('--symbol', default=None, help='required when --record-id is omitted')
    p_assign.add_argument('--option-type', default=None, choices=['put', 'call'], help='required when --record-id is omitted')
    p_assign.add_argument('--side', default='short', choices=['short'], help='assignment currently targets short option lots')
    p_assign.add_argument('--strike', type=float, default=None, help='required when --record-id is omitted')
    p_assign.add_argument('--exp', default=None, help='YYYY-MM-DD; required when --record-id is omitted')
    p_assign.add_argument('--contracts', type=int, required=True, help='assigned option contracts')
    p_assign.add_argument('--stock-side', required=True, choices=['buy', 'sell'], help='stock settlement side; short put => buy, short call => sell')
    p_assign.add_argument('--stock-qty', type=int, required=True, help='settled stock shares')
    p_assign.add_argument('--stock-price', type=float, required=True, help='settlement stock price; should be close to strike')
    p_assign.add_argument(
        '--config',
        default=None,
        help='runtime config used to decide whether this assignment starts Wheel',
    )
    p_assign.add_argument(
        '--request-id',
        required=True,
        help='stable idempotency key reused for preview, apply, and retry',
    )
    p_assign.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_assign, high_risk=True)

    p_exercise = sub.add_parser('exercise', help='record an option exercise by record_id or strict selector')
    _add_runtime_root_arg(p_exercise)
    p_exercise.add_argument('--record-id', default=None)
    p_exercise.add_argument('--broker', default='富途')
    p_exercise.add_argument('--account', default=None, help='required when --record-id is omitted')
    p_exercise.add_argument('--symbol', default=None, help='required when --record-id is omitted')
    p_exercise.add_argument('--option-type', default=None, choices=['put', 'call'], help='required when --record-id is omitted')
    p_exercise.add_argument('--side', default='long', choices=['long'], help='exercise currently targets long option lots')
    p_exercise.add_argument('--strike', type=float, default=None, help='required when --record-id is omitted')
    p_exercise.add_argument('--exp', default=None, help='YYYY-MM-DD; required when --record-id is omitted')
    p_exercise.add_argument('--contracts', type=int, required=True, help='exercised option contracts')
    p_exercise.add_argument('--stock-side', required=True, choices=['buy', 'sell'], help='stock settlement side; long call => buy, long put => sell')
    p_exercise.add_argument('--stock-qty', type=int, required=True, help='settled stock shares')
    p_exercise.add_argument('--stock-price', type=float, required=True, help='settlement stock price; should be close to strike')
    p_exercise.add_argument(
        '--request-id',
        required=True,
        help='stable idempotency key reused for preview, apply, and retry',
    )
    p_exercise.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_exercise, high_risk=True)

    p_assigned_stock_sale = sub.add_parser(
        'assigned-stock-sale',
        help='record a sale of stock created by a CSP assignment',
    )
    _add_runtime_root_arg(p_assigned_stock_sale)
    p_assigned_stock_sale.add_argument('--target-stock-lot-id', required=True)
    p_assigned_stock_sale.add_argument('--broker', default='富途')
    p_assigned_stock_sale.add_argument('--account', default=None)
    p_assigned_stock_sale.add_argument('--symbol', default=None)
    p_assigned_stock_sale.add_argument('--currency', default=None, choices=['USD', 'HKD', 'CNY'])
    p_assigned_stock_sale.add_argument('--shares', type=int, required=True)
    p_assigned_stock_sale.add_argument('--price', type=float, required=True)
    p_assigned_stock_sale.add_argument('--trade-time-ms', type=int, required=True)
    p_assigned_stock_sale.add_argument('--source-deal-id', default=None)
    p_assigned_stock_sale.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_assigned_stock_sale, high_risk=True)

    p_events = sub.add_parser('events', help='list canonical trade events')
    _add_runtime_root_arg(p_events)
    p_events.add_argument('--paged', action='store_true', help='enable quality-gated cursor-paged envelope mode (limit 1..20)')
    p_events.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_events.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_events.add_argument('--broker', default=None)
    p_events.add_argument('--account', default=None)
    p_events.add_argument('--symbol', default=None)
    p_events.add_argument('--option-type', choices=['put', 'call'], default=None)
    p_events.add_argument('--strike', type=float, default=None)
    p_events.add_argument('--exp', default=None)
    p_events.add_argument('--position-effect', choices=['close'], default=None)
    p_events.add_argument('--include-total', action='store_true')
    p_events.add_argument('--cursor', default=None)
    p_events.add_argument('--format', default='text', choices=['text', 'json'])
    p_events.add_argument('--limit', type=int, default=None)

    p_history = sub.add_parser('history', help='show related trade events for a position lot')
    _add_runtime_root_arg(p_history)
    p_history.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_history.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_history.add_argument('--account', default=None)
    p_history.add_argument('--record-id', required=True)
    p_history.add_argument('--format', default='text', choices=['text', 'json'])

    p_assigned_stock = sub.add_parser('assigned-stock', help='list assigned stock lots with quality admission')
    _add_runtime_root_arg(p_assigned_stock)
    p_assigned_stock.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_assigned_stock.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_assigned_stock.add_argument('--broker', default=None)
    p_assigned_stock.add_argument('--account', default=None)
    p_assigned_stock.add_argument('--symbol', default=None)
    p_assigned_stock.add_argument('--stock-lot-id', default=None)
    p_assigned_stock.add_argument('--assignment-year', type=int, default=None)
    p_assigned_stock.add_argument('--assignment-month', default=None)
    p_assigned_stock.add_argument('--assignment-start-date', default=None)
    p_assigned_stock.add_argument('--assignment-end-date', default=None)
    p_assigned_stock.add_argument('--refresh-quotes', action='store_true')
    p_assigned_stock.add_argument('--opend-host', default=None)
    p_assigned_stock.add_argument('--opend-port', type=int, default=None)
    p_assigned_stock.add_argument('--as-of-ms', type=int, default=None)
    p_assigned_stock.add_argument('--format', default='json', choices=['text', 'json'])

    p_attribution = sub.add_parser('attribution', help='read trade attribution status and optional confirmation snapshot')
    _add_runtime_root_arg(p_attribution)
    p_attribution.add_argument('--account', required=True)
    p_attribution.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_attribution.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_attribution.add_argument('--prepare-confirmation', action='store_true')
    p_attribution.add_argument('--execution-key', default=None)
    p_attribution.add_argument('--symbol', default=None)
    p_attribution.add_argument('--status', default=None)
    p_attribution.add_argument('--cursor', default=None)
    p_attribution.add_argument('--limit', type=int, default=None)
    p_attribution.add_argument('--format', default='json', choices=['text', 'json'])

    p_attr_batch = sub.add_parser(
        'attribution-batch',
        help='preview or apply manual batch trade attribution conflict resolution',
    )
    _add_runtime_root_arg(p_attr_batch)
    p_attr_batch.add_argument('--account', required=True)
    attr_batch_cfg = p_attr_batch.add_mutually_exclusive_group(required=True)
    attr_batch_cfg.add_argument('--config-key', choices=['us', 'hk'], default=None)
    attr_batch_cfg.add_argument('--config-path', '--config', dest='config_path', default=None)
    attr_batch_payload = p_attr_batch.add_mutually_exclusive_group(required=True)
    attr_batch_payload.add_argument('--batch-json', default=None, help='JSON object with conflict_event_ids and members (max 16 KiB)')
    attr_batch_payload.add_argument('--batch-file', default=None, help='path to batch JSON file, or - for stdin (max 16 KiB)')
    p_attr_batch.add_argument('--expected-input-hash', default=None, help='primary member input_hash from option-positions attribution --prepare-confirmation or preview')
    p_attr_batch.add_argument('--request-id', default=None, help='stable idempotency key required with --apply')
    p_attr_batch.add_argument('--actor', default=None, help='operator identity required with --apply')
    p_attr_batch.add_argument('--format', default='json', choices=['text', 'json'])
    _add_local_write_flags(p_attr_batch, high_risk=True)


def _register_projection_parsers(sub: Any) -> None:
    p_rebuild = sub.add_parser('rebuild', help='rebuild position_lots projection from trade_events')
    _add_runtime_root_arg(p_rebuild)
    p_rebuild.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_rebuild, high_risk=False)

    p_projection_migration = sub.add_parser(
        'projection-migration',
        help='inventory, verify, activate, or deactivate checkpoint/tail projection',
    )
    projection_migration_sub = p_projection_migration.add_subparsers(
        dest='projection_migration_cmd',
        required=True,
    )
    for command_name, help_text in (
        ('inventory', 'emit an exact read-only migration inventory'),
        ('status', 'read current content/checkpoint readiness (read-only)'),
    ):
        command = projection_migration_sub.add_parser(command_name, help=help_text)
        _add_runtime_root_arg(command)
        command.add_argument('--format', default='json', choices=['json'])
    p_projection_verify = projection_migration_sub.add_parser(
        'verify',
        help='run read-only full-oracle and optional runtime-shadow verification',
    )
    _add_runtime_root_arg(p_projection_verify)
    p_projection_verify.add_argument('--shadow', action='store_true')
    p_projection_verify.add_argument('--format', default='json', choices=['json'])
    p_projection_apply = projection_migration_sub.add_parser(
        'apply',
        help='apply an exact frozen inventory and seed a disabled checkpoint',
    )
    _add_runtime_root_arg(p_projection_apply)
    p_projection_apply.add_argument('--manifest', required=True)
    p_projection_apply.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_projection_apply, high_risk=True)
    p_projection_activate = projection_migration_sub.add_parser(
        'activate',
        help='enable checkpoint mode from exact acceptance and shadow evidence',
    )
    _add_runtime_root_arg(p_projection_activate)
    p_projection_activate.add_argument('--acceptance-manifest', required=True)
    p_projection_activate.add_argument('--shadow-manifest', required=True)
    p_projection_activate.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_projection_activate, high_risk=True)
    p_projection_deactivate = projection_migration_sub.add_parser(
        'deactivate',
        help='disable checkpoint mode without deleting projection state',
    )
    _add_runtime_root_arg(p_projection_deactivate)
    p_projection_deactivate.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_projection_deactivate, high_risk=True)

    # §13.2 row 8: preserve the separate parent group and read-only commands.
    p_lot_identity = sub.add_parser(
        'lot-identity-migration',
        help='inventory or verify the D1-D4 lot identity migration (read-only)',
    )
    lot_identity_sub = p_lot_identity.add_subparsers(
        dest='lot_identity_migration_cmd',
        required=True,
    )
    for command_name, help_text in (
        ('inventory', 'emit a read-only D1-D4 pending-work inventory'),
        (
            'verify',
            'replay the projection from trade_events and judge the D3 drop set '
            '(never reuses a checkpoint)',
        ),
    ):
        command = lot_identity_sub.add_parser(command_name, help=help_text)
        _add_runtime_root_arg(command)
        command.add_argument('--format', default='json', choices=['json'])

    p_decision_projection = sub.add_parser(
        'decision-projection',
        help='inventory, verify, apply, or inspect the current decision projection',
    )
    decision_projection_sub = p_decision_projection.add_subparsers(
        dest='decision_projection_cmd',
        required=True,
    )
    for command_name, help_text in (
        ('inventory', 'emit an exact read-only migration inventory'),
        ('verify', 'compare the legacy oracle with proposed compact facts'),
        ('status', 'read migration readiness without changing SQLite'),
    ):
        command = decision_projection_sub.add_parser(command_name, help=help_text)
        _add_runtime_root_arg(command)
        command.add_argument('--format', default='json', choices=['json'])
    p_decision_apply = decision_projection_sub.add_parser(
        'apply',
        help='apply one exact frozen inventory and publish initial current facts',
    )
    _add_runtime_root_arg(p_decision_apply)
    p_decision_apply.add_argument('--manifest', required=True)
    p_decision_apply.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_decision_apply, high_risk=True)

    p_inspect = sub.add_parser('inspect', help='inspect projected lot state and related trade events')
    _add_runtime_root_arg(p_inspect)
    p_inspect.add_argument('--config-key', choices=['us', 'hk'], default=None)
    p_inspect.add_argument('--config-path', '--config', dest='config_path', default=None)
    p_inspect.add_argument('--record-id', default=None)
    p_inspect.add_argument('--account', default=None)
    p_inspect.add_argument('--symbol', default=None)
    p_inspect.add_argument('--option-type', default=None, choices=['put', 'call'])
    p_inspect.add_argument('--strike', type=float, default=None)
    p_inspect.add_argument('--exp', default=None, help='YYYY-MM-DD')
    p_inspect.add_argument('--format', default='json', choices=['json'])


def _register_lifecycle_parsers(sub: Any) -> None:
    p_lifecycle = sub.add_parser('lifecycle', help='inspect option lifecycle cases and evidence')
    lifecycle_sub = p_lifecycle.add_subparsers(dest='lifecycle_cmd', required=True)
    p_lifecycle_list = lifecycle_sub.add_parser('list', help='list pending/reviewed assignment/expiry lifecycle cases')
    _add_runtime_root_arg(p_lifecycle_list)
    p_lifecycle_list.add_argument('--status', default=None)
    p_lifecycle_list.add_argument('--account', default=None)
    p_lifecycle_list.add_argument('--symbol', default=None)
    p_lifecycle_list.add_argument('--include-evidence', action='store_true')
    p_lifecycle_list.add_argument('--format', default='json', choices=['json', 'text'])
    p_lifecycle_inspect = lifecycle_sub.add_parser('inspect', help='inspect one lifecycle case with evidence')
    _add_runtime_root_arg(p_lifecycle_inspect)
    p_lifecycle_inspect.add_argument('--case-id', required=True)
    p_lifecycle_inspect.add_argument('--format', default='json', choices=['json', 'text'])
    p_lifecycle_reconcile = lifecycle_sub.add_parser(
        'reconcile',
        help='discover expired-open cases and optionally reconcile one canonical evidence payload',
    )
    _add_runtime_root_arg(p_lifecycle_reconcile)
    p_lifecycle_reconcile.add_argument('--account', default=None)
    p_lifecycle_reconcile.add_argument('--case-id', default=None)
    p_lifecycle_reconcile.add_argument('--target-lot-id', default=None)
    p_lifecycle_reconcile.add_argument(
        '--evidence-json',
        default=None,
        help='path to one canonical lifecycle evidence JSON object',
    )
    p_lifecycle_reconcile.add_argument('--observed-at-ms', type=int, default=None)
    p_lifecycle_reconcile.add_argument('--config', default=None)
    p_lifecycle_reconcile.add_argument('--format', default='json', choices=['json', 'text'])
    _add_local_write_flags(p_lifecycle_reconcile, high_risk=True)
    p_lifecycle_confirm_expired = lifecycle_sub.add_parser(
        'confirm-expired',
        help='confirm a pending zero-price option lifecycle case expired without assignment/exercise',
    )
    p_lifecycle_confirm_expired.add_argument('--case-id', default=None)
    p_lifecycle_confirm_expired.add_argument('--deal-id', default=None)
    _add_runtime_root_arg(p_lifecycle_confirm_expired)
    p_lifecycle_confirm_expired.add_argument('--format', default='json', choices=['json', 'text'])
    _add_local_write_flags(p_lifecycle_confirm_expired, high_risk=True)
    p_lifecycle_due = lifecycle_sub.add_parser(
        'reconcile-due',
        help=(
            'preview due lifecycle cases locally without provider I/O; '
            'only --apply --confirm uses providers and writes'
        ),
        description=(
            'Default/--dry-run is a local plan: it does not require ready '
            'broker/quote routes and does not construct or query provider '
            'gateways. Only --apply --confirm (or --apply --yes) uses '
            'providers and writes.'
        ),
    )
    _add_runtime_root_arg(p_lifecycle_due)
    p_lifecycle_due.add_argument('--account', required=True)
    p_lifecycle_due.add_argument(
        '--config',
        required=True,
        help='runtime config used to bind the account to one OpenD source',
    )
    p_lifecycle_due.add_argument('--observed-at-ms', type=int, default=None)
    p_lifecycle_due.add_argument('--format', default='json', choices=['json', 'text'])
    _add_local_write_flags(p_lifecycle_due, high_risk=True)
    p_lifecycle_ambiguous = lifecycle_sub.add_parser(
        'resolve-ambiguous',
        help='preview or apply one evidence-backed ambiguous settlement invocation resolution',
    )
    _add_runtime_root_arg(p_lifecycle_ambiguous)
    p_lifecycle_ambiguous.add_argument('--config', required=True)
    p_lifecycle_ambiguous.add_argument('--account', required=True)
    p_lifecycle_ambiguous.add_argument('--source-id', required=True)
    p_lifecycle_ambiguous.add_argument('--case-id', required=True)
    p_lifecycle_ambiguous.add_argument('--invocation-id', required=True)
    p_lifecycle_ambiguous.add_argument('--resolution', required=True, choices=['committed', 'not-executed'])
    p_lifecycle_ambiguous.add_argument('--provider-evidence-ref', default=None)
    p_lifecycle_ambiguous.add_argument(
        '--worker-quiescence-ref', default=None,
        help='required for not-executed apply: operator evidence that the old source/account worker is drained',
    )
    p_lifecycle_ambiguous.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_lifecycle_ambiguous, high_risk=True)
    for command_name, help_text in (
        (
            'resolve',
            'resolve one lifecycle case with persisted broker evidence',
        ),
        (
            'correct',
            'atomically void and replace one lifecycle terminal result',
        ),
    ):
        command = lifecycle_sub.add_parser(
            command_name,
            help=help_text,
        )
        _add_runtime_root_arg(command)
        command.add_argument('--case-id', required=True)
        command.add_argument(
            '--expected-revision',
            required=True,
            type=int,
        )
        command.add_argument(
            '--reason',
            required=True,
            choices=[
                'assignment',
                'exercise',
                'expiration-no-settlement',
                'trade-close',
            ],
        )
        command.add_argument('--broker-ref', default=None)
        command.add_argument('--note', default=None)
        command.add_argument('--config', default=None)
        if command_name == 'correct':
            command.add_argument(
                '--void-terminal-event-id',
                required=True,
            )
        command.add_argument(
            '--observed-at-ms',
            type=int,
            default=None,
        )
        command.add_argument(
            '--format',
            default='json',
            choices=['json'],
        )
        _add_local_write_flags(command, high_risk=True)
    p_lifecycle_receipts = lifecycle_sub.add_parser(
        'receipts',
        help='inspect, dispatch, or reconcile lifecycle notification Outbox rows',
    )
    receipt_sub = p_lifecycle_receipts.add_subparsers(
        dest='receipt_cmd',
        required=True,
    )
    p_receipt_inspect = receipt_sub.add_parser(
        'inspect',
        help='inspect one Outbox row or delivery batch',
    )
    _add_runtime_root_arg(p_receipt_inspect)
    inspect_identity = p_receipt_inspect.add_mutually_exclusive_group(
        required=True
    )
    inspect_identity.add_argument('--outbox-id')
    inspect_identity.add_argument('--batch-id')
    p_receipt_inspect.add_argument('--format', default='json', choices=['json'])
    p_receipt_reconcile = receipt_sub.add_parser(
        'reconcile',
        help='reconcile accepted/unknown delivery or create an explicit resend',
    )
    _add_runtime_root_arg(p_receipt_reconcile)
    reconcile_identity = p_receipt_reconcile.add_mutually_exclusive_group(
        required=True
    )
    reconcile_identity.add_argument('--outbox-id')
    reconcile_identity.add_argument('--batch-id')
    p_receipt_reconcile.add_argument(
        '--mark',
        '--action',
        dest='action',
        required=True,
        choices=['confirmed', 'unknown', 'resend'],
    )
    p_receipt_reconcile.add_argument('--broker-ref', required=True)
    p_receipt_reconcile.add_argument('--note', required=True)
    p_receipt_reconcile.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_receipt_reconcile, high_risk=True)
    p_receipt_dispatch = receipt_sub.add_parser(
        'dispatch',
        help='dispatch at most one due lifecycle delivery batch',
    )
    _add_runtime_root_arg(p_receipt_dispatch)
    p_receipt_dispatch.add_argument('--once', action='store_true', required=True)
    p_receipt_dispatch.add_argument(
        '--account',
        default=None,
        help='dry-run observation filter only; applied dispatch is global',
    )
    p_receipt_dispatch.add_argument('--config', required=True)
    p_receipt_dispatch.add_argument('--format', default='json', choices=['json'])
    _add_local_write_flags(p_receipt_dispatch, high_risk=True)
    p_lifecycle_migration = lifecycle_sub.add_parser(
        'migration',
        help='inventory and apply explicit lifecycle cutover manifests',
    )
    migration_sub = p_lifecycle_migration.add_subparsers(
        dest='migration_cmd',
        required=True,
    )
    p_migration_inventory = migration_sub.add_parser(
        'inventory',
        help='build a read-only explicit migration manifest',
    )
    _add_runtime_root_arg(p_migration_inventory)
    p_migration_inventory.add_argument(
        '--select-target',
        action='append',
        default=[],
    )
    p_migration_inventory.add_argument(
        '--mapping-manifest',
        default=None,
        help=(
            'operator-curated lifecycle_explicit_mapping.v1 '
            'used to resolve legacy rows'
        ),
    )
    p_migration_inventory.add_argument(
        '--format',
        default='json',
        choices=['json'],
    )
    p_migration_apply = migration_sub.add_parser(
        'apply',
        help='apply selected exact rows from a frozen manifest',
    )
    _add_runtime_root_arg(p_migration_apply)
    p_migration_apply.add_argument('--manifest', required=True)
    p_migration_apply.add_argument(
        '--format',
        default='json',
        choices=['json'],
    )
    _add_local_write_flags(p_migration_apply, high_risk=True)


def _register_store_maintenance_parsers(sub: Any) -> None:
    p_store = sub.add_parser('store', help='inspect option-position SQLite store resolution')
    store_sub = p_store.add_subparsers(dest='store_cmd', required=True)
    p_store_inspect = store_sub.add_parser('inspect', help='diagnose active SQLite store candidates')
    p_store_inspect.add_argument("--config", dest="store_config", default=None, help="runtime config path; resolves portfolio.data_config relative to the config file")
    p_store_inspect.add_argument("--data-config", dest="store_data_config", default=None, help="portfolio data config path override")
    _add_runtime_root_arg(p_store_inspect, help_text="override runtime root for standard ledger path resolution")
    p_store_inspect.add_argument("--format", default="json", choices=["json", "text"])

    p_verify = sub.add_parser('verify-projection', help='verify position_lots by replaying trade_events')
    _add_runtime_root_arg(p_verify)
    p_verify.add_argument('--mode', default='auto', choices=['auto', 'full'], help='auto may reuse a trusted checkpoint when events and lots are unchanged')
    p_verify.add_argument(
        '--publish-evidence',
        action='store_true',
        help='persist the verification report and a successful replay checkpoint; omitted by default for a pure read-only verification',
    )
    p_verify.add_argument('--format', default='text', choices=['text', 'json'])

    p_void_event = sub.add_parser('void-event', help='append a void event for a canonical trade event')
    _add_runtime_root_arg(p_void_event)
    p_void_event.add_argument('--event-id', required=True)
    p_void_event.add_argument('--void-reason', default='manual_void')
    p_void_event.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_void_event, high_risk=True)

    p_adjust = sub.add_parser('adjust-lot', help='append an adjustment event for an existing position lot')
    _add_runtime_root_arg(p_adjust)
    p_adjust.add_argument('--record-id', required=True)
    p_adjust.add_argument('--contracts', type=int, default=None)
    p_adjust.add_argument('--strike', type=float, default=None)
    p_adjust.add_argument('--exp', default=None, help='YYYY-MM-DD')
    p_adjust.add_argument('--premium-per-share', type=float, default=None)
    p_adjust.add_argument('--multiplier', type=require_option_multiplier, default=None)
    p_adjust.add_argument('--opened-at-ms', type=int, default=None)
    p_adjust.add_argument('--strategy', default=None, help='strategy marker, e.g. sell_put')
    p_adjust.add_argument('--leg-role', default=None, help='strategy leg role')
    p_adjust.add_argument('--strategy-group-id', default=None)
    p_adjust.add_argument('--strategy-snapshot-json', default=None, help='JSON object stored as strategy_snapshot')
    p_adjust.add_argument('--format', default='text', choices=['text', 'json'])
    _add_local_write_flags(p_adjust, high_risk=True)


def _register_combo_parsers(sub: Any) -> None:
    p_combo_inferences = sub.add_parser(
        "combo-inferences",
        help="list historical post-trade Combo inference records (read-only audit)",
    )
    _add_runtime_root_arg(p_combo_inferences)
    p_combo_inferences.add_argument("--account", required=True)
    p_combo_inferences.add_argument(
        "--status",
        default=None,
        choices=[
            "proposal_ready",
            "ambiguous",
            "user_confirmed",
            "user_rejected",
            "expired_unresolved",
            "superseded",
        ],
    )
    p_combo_inferences.add_argument("--format", default="json", choices=["text", "json"])


def _register_auto_close_parser(sub: Any) -> None:
    p_auto_close = sub.add_parser('auto-close-expired', help='auto-close expired option position lots')
    p_auto_close.add_argument("--config", dest="auto_close_config", default=None, help="runtime config path; provides accounts and portfolio.data_config")
    p_auto_close.add_argument("--data-config", dest="auto_close_data_config", default=None, help="portfolio data config path; overrides runtime config when provided")
    p_auto_close.add_argument("--accounts", nargs="+", default=None, help="accounts to process; defaults to runtime config accounts")
    p_auto_close.add_argument("--broker", default=None, help="optional broker filter override")
    p_auto_close.add_argument("--apply", action="store_true", help="append close events for expired lots")
    p_auto_close.add_argument("--confirm", action="store_true", help="confirm high-risk close-event writes and receipts")
    p_auto_close.add_argument("--yes", action="store_true", help="non-interactive confirmation; emits an audit_id")
    p_auto_close.add_argument("--dry-run", action="store_true", help="preview without writing close events")
    p_auto_close.add_argument("--as-of-utc", default=None, help="ISO datetime; default is current UTC")
    p_auto_close.add_argument("--no-send", action="store_true", help="do not send auto-close receipt notifications")
    p_auto_close.add_argument("--format", choices=["json", "text"], default="json")
    p_auto_close.add_argument("--quiet", action="store_true", help="suppress stdout")
    p_auto_close.add_argument(
        "--runtime-root",
        default=argparse.SUPPRESS,
        help="runtime root for state, audit, output, and active ledger store",
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Manage position lots via trade events')
    ap.add_argument('--data-config', default=None, help='portfolio data config path; auto-resolves when omitted')
    _add_runtime_root_arg(ap, default=None)

    sub = ap.add_subparsers(dest='cmd', required=True)
    _register_basic_ledger_parsers(sub)
    _register_projection_parsers(sub)
    _register_lifecycle_parsers(sub)
    _register_store_maintenance_parsers(sub)
    _register_combo_parsers(sub)
    _register_auto_close_parser(sub)

    attach_global_flags_to_parser(ap)
    json_flag = is_json_mode() or bool(argv and "--json" in argv)
    if json_flag:
        with capture_argparse_stderr() as err_buf:
            try:
                args = ap.parse_args(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 2
                if code == 0:
                    return 0
                return emit_error_json(
                    AgentToolError(code="INPUT_ERROR", message=err_buf.getvalue().strip() or "invalid option-positions arguments"),
                    tool_name="option-positions",
                    exit_code=2,
                )
        args = apply_json_mode_to_namespace(args)
        if hasattr(args, "format"):
            args.format = "json"
    else:
        args = apply_json_mode_to_namespace(ap.parse_args(argv))

    base = Path(__file__).resolve().parents[3]
    if args.cmd == 'store':
        data_config_path, config_path = _store_inspect_data_config(args, base=base)
        payload = inspect_ledger_stores(
            data_config_path,
            runtime_root=getattr(args, "runtime_root", None),
            config_path=config_path,
        )
        if args.format == "json" or json_flag:
            return emit_json(payload)
        _print_store_inspect_text(payload)
        return 0

    if args.cmd == 'assigned-stock':
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload: dict[str, Any] = {"action": "assigned-stock"}
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "stock_lot_id",
            "assignment_year",
            "assignment_month",
            "assignment_start_date",
            "assignment_end_date",
            "opend_host",
            "opend_port",
            "as_of_ms",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "refresh_quotes", False):
            payload["refresh_quotes"] = True
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.assigned-stock", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.assigned-stock", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'attribution':
        from src.application.trades.attribution import trade_attribution_read

        payload = {"account": args.account}
        for key in ("config_key", "config_path", "execution_key", "symbol", "status", "cursor", "limit"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        runtime_root = _runtime_root_arg(args)
        if runtime_root is not None:
            payload["runtime_root"] = runtime_root
        if getattr(args, "prepare_confirmation", False):
            payload["prepare_confirmation"] = True
        try:
            data, warnings, meta = trade_attribution_read(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.attribution", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.attribution", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'attribution-batch':
        from src.application.trades.attribution import (
            apply_batch_trade_attribution,
            attribution_runtime,
            load_attribution_batch_payload,
        )

        as_json = bool(json_flag or args.format == "json")

        def _fail_batch(err: AgentToolError) -> int:
            if as_json:
                return emit_error_json(err, tool_name="option-positions.attribution-batch", exit_code=2)
            sys.stderr.write(f"{err.code}: {err.message}\n")
            return 2

        has_write_flag = bool(args.apply or args.confirm or args.yes)
        if args.dry_run and has_write_flag:
            return _fail_batch(
                AgentToolError(
                    code="INPUT_ERROR",
                    message="--dry-run cannot be combined with --apply, --confirm, or --yes",
                )
            )
        if (args.confirm or args.yes) and not args.apply:
            return _fail_batch(
                AgentToolError(
                    code="CONFIRMATION_REQUIRED",
                    message="option-positions attribution-batch requires --apply together with --confirm or --yes",
                )
            )
        control = write_control(
            apply=bool(args.apply),
            confirm=bool(args.confirm),
            yes=bool(args.yes),
            high_risk=True,
        )
        if control["confirmation_required"]:
            return _fail_batch(
                AgentToolError(
                    code="CONFIRMATION_REQUIRED",
                    message="option-positions attribution-batch writes local ledger state; use --confirm or --yes to apply",
                )
            )
        should_apply = bool(control["write_requested"])
        expected_input_hash = str(args.expected_input_hash or "").strip() or None
        request_id = str(args.request_id or "").strip() or None
        actor = str(args.actor or "").strip() or None
        if should_apply and not (expected_input_hash and request_id and actor):
            return _fail_batch(
                AgentToolError(
                    code="CONFIRMATION_REQUIRED",
                    message="option-positions attribution-batch apply requires --expected-input-hash, --request-id, and --actor",
                )
            )
        try:
            batch_payload = load_attribution_batch_payload(
                batch_json=args.batch_json,
                batch_file=args.batch_file,
            )
        except (ValueError, TypeError, RecursionError, OSError) as exc:
            return _fail_batch(AgentToolError(code="INPUT_ERROR", message=f"批量归属输入无效：{exc}"))

        try:
            repo, config, authority, mapping = attribution_runtime(
                config_key=args.config_key,
                config_path=args.config_path,
                account=args.account,
                runtime_root=_runtime_root_arg(args),
                data_config=args.data_config,
            )
        except AgentToolError as err:
            return _fail_batch(err)
        except (ValueError, OSError) as exc:
            return _fail_batch(AgentToolError(code="INPUT_ERROR", message=str(exc)))

        if should_apply:
            bound_config_path = Path(authority["config_path"])
            bound_data_config = resolve_position_data_config_path(
                base=base,
                cfg=config,
                data_config=args.data_config,
                config_path=bound_config_path,
            )
            guard = ledger_store_write_guard(
                bound_data_config,
                config_path=bound_config_path,
                runtime_root=authority["runtime_root"],
            )
            if not bool(guard.get("ok")):
                raw_errors = guard.get("errors")
                err_items = [str(item) for item in raw_errors] if isinstance(raw_errors, list) else []
                err_msg = "ledger store write guard failed" + (": " + "; ".join(err_items) if err_items else "")
                if as_json:
                    return _fail_batch(
                        AgentToolError(
                            code="CONFIG_ERROR",
                            message=err_msg,
                            details={"ledger_store_guard": guard},
                        )
                    )
                for item in err_items:
                    sys.stderr.write(f"[LEDGER_FAIL] {item}\n")
                active = guard.get("active") if isinstance(guard.get("active"), dict) else {}
                sys.stderr.write(
                    f"[LEDGER] sqlite={active.get('sqlite_path') or '-'} "
                    f"runtime_root={active.get('runtime_root') or '-'} "
                    f"source={active.get('runtime_root_source') or '-'}\n"
                )
                remediation = guard.get("remediation") if isinstance(guard.get("remediation"), list) else []
                for item in remediation:
                    sys.stderr.write(f"[REMEDIATION] {item}\n")
                return 2

        try:
            result = apply_batch_trade_attribution(
                repo,
                account=args.account,
                config=config,
                runtime_root=Path(authority["runtime_root"]),
                mapping=mapping,
                batch=batch_payload,
                expected_input_hash=expected_input_hash,
                request_id=request_id,
                actor=actor,
                apply_changes=should_apply,
                expected_ledger_identity=authority["ledger"],
            )
        except AgentToolError as err:
            return _fail_batch(err)
        except ValueError as exc:
            msg = str(exc)
            code = "STALE_PREVIEW" if "attribution evidence changed" in msg else "INPUT_ERROR"
            return _fail_batch(AgentToolError(code=code, message=msg))
        except OSError as exc:
            return _fail_batch(AgentToolError(code="INPUT_ERROR", message=str(exc)))

        data = attach_write_contract(
            result,
            dry_run=bool(result["dry_run"]),
            write_applied=bool(result["write_applied"]),
            audit_id=request_id or result.get("request_id"),
            before_summary=result.get("before_summary"),
            after_summary=result.get("after_summary"),
            rollback_hint="attribution-batch appends immutable adjust and conflict-resolution events; verify with option-positions attribution and restore from backup if accidental",
        )
        envelope = build_response(
            tool_name="option-positions.attribution-batch",
            ok=True,
            data=data,
            warnings=[],
            meta={"read_only": not should_apply},
        )
        if as_json:
            return emit_json(envelope)
        mode_tag = "DRY_RUN" if data["dry_run"] else ("DONE" if data["write_applied"] else "IDEMPOTENT")
        print(
            f"[{mode_tag}] account={data['account']} market={data['market']} "
            f"status={data['status']} members={data['member_count']} "
            f"conflicts={len(data['conflict_event_ids'])} remaining_conflicts={len(data['remaining_conflict_event_ids'])} "
            f"expected_input_hash={data['expected_input_hash']}"
        )
        return 0

    if args.cmd == 'events' and getattr(args, 'paged', False):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "events"}
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "option_type",
            "strike",
            "exp",
            "position_effect",
            "cursor",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "include_total", False):
            payload["include_total"] = True
        if args.limit is not None:
            payload["limit"] = int(args.limit)
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.events", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.events", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'events' and not getattr(args, 'paged', False):
        paged_only = [
            flag
            for flag, present in (
                ("--config-key", getattr(args, "config_key", None) is not None),
                ("--config-path/--config", getattr(args, "config_path", None) is not None),
                ("--symbol", getattr(args, "symbol", None) is not None),
                ("--option-type", getattr(args, "option_type", None) is not None),
                ("--strike", getattr(args, "strike", None) is not None),
                ("--exp", getattr(args, "exp", None) is not None),
                ("--cursor", getattr(args, "cursor", None) is not None),
                ("--include-total", bool(getattr(args, "include_total", False))),
                ("--position-effect", getattr(args, "position_effect", None) is not None),
            )
            if present
        ]
        if paged_only:
            err = AgentToolError(
                code="INPUT_ERROR",
                message=f"events requires --paged when using: {', '.join(paged_only)}",
                hint="Add --paged to enter config-scoped cursor-paged envelope mode.",
            )
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.events", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}")

    if args.cmd == 'history' and any(getattr(args, key, None) is not None for key in ("config_key", "config_path")):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "history", "record_id": args.record_id}
        for key in ("config_key", "config_path", "data_config", "account"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.history", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.history", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'inspect' and any(getattr(args, key, None) is not None for key in ("config_key", "config_path")):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload = {"action": "inspect"}
        for key in ("config_key", "config_path", "data_config", "record_id", "account", "symbol", "option_type", "strike", "exp"):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.inspect", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.inspect", ok=True, data=data, warnings=warnings, meta=meta)
        return emit_json(envelope)

    if args.cmd == 'list' and any(
        getattr(args, key, None) is not None
        for key in (
            "config_key",
            "config_path",
            "query",
            "symbol",
            "option_type",
            "side",
            "strike",
            "exp",
            "expiration_month",
            "expiration_start",
            "expiration_end",
        )
    ):
        from src.application.agent_tools.positions import _option_positions_read_tool

        payload: dict[str, Any] = {"action": "list", "status": args.status, "limit": args.limit}
        raw_query = getattr(args, "query", None)
        if raw_query is not None:
            try:
                parsed_query = json.loads(str(raw_query))
            except json.JSONDecodeError as exc:
                err = AgentToolError(code="INPUT_ERROR", message=f"--query must be a valid JSON object: {exc}")
                if json_flag or args.format == "json":
                    return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
                raise SystemExit(f"{err.code}: {err.message}") from exc
            if not isinstance(parsed_query, dict):
                err = AgentToolError(code="INPUT_ERROR", message="--query must be a JSON object")
                if json_flag or args.format == "json":
                    return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
                raise SystemExit(f"{err.code}: {err.message}")
            payload["query"] = parsed_query
        for key in (
            "config_key",
            "config_path",
            "data_config",
            "broker",
            "account",
            "symbol",
            "option_type",
            "side",
            "strike",
            "expiration_month",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "exp", None) is not None:
            payload["expiration_exact"] = args.exp
        if getattr(args, "expiration_start", None) is not None:
            payload["expiration_after"] = args.expiration_start
        if getattr(args, "expiration_end", None) is not None:
            payload["expiration_before"] = args.expiration_end
        if getattr(args, "exp_within_days", None) is not None:
            payload["expiration_within_days"] = int(args.exp_within_days)
        try:
            data, warnings, meta = _option_positions_read_tool(payload)
        except AgentToolError as err:
            if json_flag or args.format == "json":
                return emit_error_json(err, tool_name="option-positions.list", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}") from err
        envelope = build_response(tool_name="option-positions.list", ok=True, data=data, warnings=warnings, meta=meta)
        if args.format == "json" or json_flag:
            return emit_json(envelope)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == 'auto-close-expired':
        auto_close_argv: list[str] = []
        if args.auto_close_config:
            auto_close_argv.extend(["--config", str(args.auto_close_config)])
        if args.auto_close_data_config:
            auto_close_argv.extend(["--data-config", str(args.auto_close_data_config)])
        elif args.data_config:
            auto_close_argv.extend(["--data-config", str(args.data_config)])
        if args.runtime_root:
            auto_close_argv.extend(["--runtime-root", str(args.runtime_root)])
        if args.accounts:
            auto_close_argv.append("--accounts")
            auto_close_argv.extend(str(item) for item in args.accounts)
        if args.broker:
            auto_close_argv.extend(["--broker", str(args.broker)])
        if args.apply:
            auto_close_argv.append("--apply")
        if args.confirm:
            auto_close_argv.append("--confirm")
        if args.yes:
            auto_close_argv.append("--yes")
        if args.dry_run:
            auto_close_argv.append("--dry-run")
        if args.as_of_utc:
            auto_close_argv.extend(["--as-of-utc", str(args.as_of_utc)])
        if args.no_send:
            auto_close_argv.append("--no-send")
        if args.format:
            auto_close_argv.extend(["--format", str(args.format)])
        if args.quiet:
            auto_close_argv.append("--quiet")
        return int(run_option_positions_auto_close(auto_close_argv))

    write_controls: dict[str, dict[str, bool]] = {}
    write_control_key = str(args.cmd)
    if args.cmd == "decision-projection" and getattr(
        args, "decision_projection_cmd", None
    ) == "apply":
        write_control_key = "decision-projection:apply"
        write_controls[write_control_key] = _high_risk_write_control(
            args,
            command_name="option-positions decision-projection apply",
        )
    elif args.cmd == "projection-migration" and getattr(
        args, "projection_migration_cmd", None
    ) in {"apply", "activate", "deactivate"}:
        migration_command = str(args.projection_migration_cmd)
        write_control_key = f"projection-migration:{migration_command}"
        write_controls[write_control_key] = _high_risk_write_control(
            args,
            command_name=f"option-positions projection-migration {migration_command}",
        )
    elif args.cmd == "lifecycle" and (
        getattr(args, "lifecycle_cmd", None)
        in {
            "confirm-expired",
            "reconcile",
            "reconcile-due",
            "resolve-ambiguous",
            "resolve",
            "correct",
        }
        or (
            getattr(args, "lifecycle_cmd", None) == "receipts"
            and getattr(args, "receipt_cmd", None)
            in {"reconcile", "dispatch"}
        )
        or (
            getattr(args, "lifecycle_cmd", None) == "migration"
            and getattr(args, "migration_cmd", None) == "apply"
        )
    ):
        lifecycle_command = str(args.lifecycle_cmd)
        if lifecycle_command == "receipts":
            lifecycle_command = (
                f"receipts:{str(args.receipt_cmd)}"
            )
        if lifecycle_command == "migration":
            lifecycle_command = (
                f"migration:{str(args.migration_cmd)}"
            )
        write_control_key = f"lifecycle:{lifecycle_command}"
        if (
            lifecycle_command != "confirm-expired"
            and (
                bool(getattr(args, "confirm", False))
                or bool(getattr(args, "yes", False))
            )
            and not bool(getattr(args, "apply", False))
        ):
            raise SystemExit(
                "option-positions lifecycle "
                + lifecycle_command.replace(":", " ")
                + " requires --apply together with --confirm or --yes"
            )
        write_controls[write_control_key] = _resolve_write_control(
            args,
            command_name=(
                "option-positions lifecycle "
                + lifecycle_command.replace(":", " ")
            ),
            high_risk=True,
        )
    elif args.cmd in {
        "add",
        "buy-close",
        "assign",
        "exercise",
        "assigned-stock-sale",
        "void-event",
        "adjust-lot",
    }:
        write_controls[args.cmd] = _resolve_write_control(args, command_name=f"option-positions {args.cmd}", high_risk=True)
    elif args.cmd == "rebuild":
        write_controls[args.cmd] = _resolve_write_control(args, command_name="option-positions rebuild", high_risk=False)
    write_cmd = bool(write_controls.get(write_control_key, {}).get("write_requested", False))
    data_config_path = resolve_position_data_config_path(base=base, data_config=args.data_config)
    ambiguous_resolution = args.cmd == 'lifecycle' and args.lifecycle_cmd == 'resolve-ambiguous'
    if write_cmd and not ambiguous_resolution:
        guard = _guard_write(
            data_config=data_config_path,
            args=args,
            as_json=(str(getattr(args, "format", "") or "") == "json"),
        )
        if guard is None:
            return 2

    if ambiguous_resolution:
        control = write_controls['lifecycle:resolve-ambiguous']
        if control['write_requested'] and not bool(args.confirm):
            raise SystemExit('resolve-ambiguous apply requires --confirm')
        config_path = _resolve_path_under(args.config, base=base)
        cfg = _load_json_object(config_path)
        bound_data_config = resolve_position_data_config_path(
            base=base,
            cfg=cfg,
            data_config=args.data_config,
            config_path=config_path,
        )
        if control['write_requested']:
            guard = _guard_write(data_config=bound_data_config, args=args, as_json=True)
            if guard is None:
                return 2
        account_value = str(args.account).strip().lower()
        source_id = str(args.source_id).strip()
        intake_cfg = resolve_trade_intake_config(cfg)
        sources = [
            dict(item)
            for item in intake_cfg.get('sources') or []
            if isinstance(item, dict)
            and str(item.get('id') or account_value).strip() == source_id
            and (
                str(item.get('account') or '').strip().lower() == account_value
                or account_value in {
                    str(value or '').strip().lower()
                    for value in dict(item.get('account_mapping') or {}).values()
                }
            )
        ]
        if len(sources) != 1:
            raise SystemExit('resolve-ambiguous requires exactly one configured source/account binding')
        ledger_path = resolve_position_ledger_sqlite_path(
            base=base,
            cfg=cfg,
            data_config=bound_data_config,
            config_path=config_path,
            runtime_root=_runtime_root_arg(args),
        )
        if not ledger_path.is_file():
            raise SystemExit(f'ledger store is unavailable: {ledger_path}')
        repo = open_trade_reconciliation_evidence_repo(ledger_path)
        requested_path = Path(sources[0]['inbox_path'])
        if not requested_path.is_absolute():
            requested_path = ledger_path.parents[2] / requested_path
        try:
            inbox_path = resolve_execution_inbox_path(repo, requested_path)
            audit = repo.get_trade_lifecycle_attempt_audit_by_invocation(
                case_id=str(args.case_id),
                invocation_id=str(args.invocation_id),
            )
            result = resolve_ambiguous_settlement_attempt(
                inbox_path,
                source_id=source_id,
                account=account_value,
                case_id=str(args.case_id),
                invocation_id=str(args.invocation_id),
                resolution=str(args.resolution),
                audit=audit,
                provider_evidence_ref=str(args.provider_evidence_ref or ''),
                worker_quiescence_ref=str(args.worker_quiescence_ref or ''),
                apply_changes=bool(control['write_requested']),
            )
        except (ValueError, sqlite3.Error, SettlementAttemptClaimOwnershipLost) as exc:
            raise SystemExit(f'resolve-ambiguous refused: {exc}') from exc
        payload = attach_write_contract(
            {'operation': 'lifecycle_resolve_ambiguous', **result,
             'ledger_path': str(ledger_path), 'inbox_path': str(inbox_path)},
            dry_run=not bool(control['write_requested']),
            write_applied=result['status'] == 'applied',
            rollback_hint='review the durable resolution receipt; a completed provider effect cannot be undone here',
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "decision-projection":
        store = resolve_ledger_store(
            data_config_path,
            runtime_root=_runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.decision_projection_cmd)
        if command == "inventory":
            payload = build_current_decision_projection_migration_inventory(
                sqlite_path
            )
        elif command == "verify":
            payload = verify_current_decision_projection_migration(sqlite_path)
        elif command == "status":
            payload = current_decision_projection_migration_status(sqlite_path)
        elif command == "apply":
            payload = apply_current_decision_projection_migration(
                sqlite_path,
                _load_json_object(_resolve_path_under(args.manifest, base=base)),
            )
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported decision projection command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "lot-identity-migration":
        store = resolve_ledger_store(
            data_config_path,
            runtime_root=_runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.lot_identity_migration_cmd)
        if command == "inventory":
            payload = build_lot_identity_migration_inventory(sqlite_path)
        elif command == "verify":
            payload = verify_lot_identity_migration(sqlite_path)
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported lot identity migration command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "projection-migration":
        store = resolve_ledger_store(
            data_config_path,
            runtime_root=_runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.projection_migration_cmd)
        if command == "inventory":
            payload = build_position_projection_migration_inventory(sqlite_path)
        elif command == "status":
            payload = position_projection_migration_status(sqlite_path)
        elif command == "verify":
            payload = verify_position_projection_migration(
                sqlite_path,
                shadow=bool(args.shadow),
            )
        elif command == "apply":
            payload = apply_position_projection_migration(
                sqlite_path,
                _load_json_object(_resolve_path_under(args.manifest, base=base)),
            )
        elif command == "activate":
            payload = activate_position_projection_checkpoints(
                sqlite_path,
                acceptance_manifest=_load_json_object(
                    _resolve_path_under(args.acceptance_manifest, base=base)
                ),
                shadow_manifest=_load_json_object(
                    _resolve_path_under(args.shadow_manifest, base=base)
                ),
            )
        elif command == "deactivate":
            payload = deactivate_position_projection_checkpoints(sqlite_path)
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported projection migration command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    _data_config, repo = resolve_option_positions_repo(
        base=base,
        cfg=None,
        data_config=args.data_config,
        runtime_root=_runtime_root_arg(args),
        read_only=args.cmd in {"list", "events", "history", "inspect"},
    )
    state_base = Path(str(_data_config)).resolve().parent
    ledger_store = ledger_store_payload(_data_config, repo)

    if args.cmd == 'list':
        broker = normalize_broker(args.broker)
        account = normalize_account(args.account) if args.account else None
        rows = list_position_rows(
            repo,
            broker=broker,
            account=account,
            status=args.status,
            limit=args.limit,
            expiration_within_days=args.exp_within_days,
        )
        if args.format == 'json' or json_flag:
            return emit_json(rows)

        if not rows:
            print('(no records)')
            return 0
        print('# position_lots')
        for r in rows:
            ccy = str(r.get('currency') or 'USD').upper()
            cash_txt = format_position_cash_secured(r.get('cash_secured_amount'), ccy)
            print(
                f"- {r.get('lot_id') or r.get('record_id')} | {r.get('account')} | {r.get('symbol')} | {r.get('side')} {r.get('option_type')} | "
                f"exp {r.get('expiration_ymd') or '-'} | strike {r.get('strike') if r.get('strike') is not None else '-'} | "
                f"contracts {r.get('contracts')} open {r.get('contracts_open')} closed {r.get('contracts_closed')} | "
                f"{ccy} cash_secured {cash_txt} | status {r.get('status')}"
            )
        return 0

    if args.cmd == 'add':
        broker = normalize_broker(args.broker)
        control = write_controls["add"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_open(
                repo,
                broker=broker,
                account=args.account,
                symbol=args.symbol,
                option_type=args.option_type,
                side=args.side,
                contracts=int(args.contracts),
                currency=args.currency,
                strike=args.strike,
                multiplier=args.multiplier,
                expiration_ymd=((args.exp or '').strip() or None),
                premium_per_share=args.premium_per_share,
                underlying_share_locked=args.underlying_share_locked,
                note=args.note,
                dry_run=dry_run,
                request_id=args.request_id,
            )
        except ValueError as e:
            raise SystemExit(str(e))

        payload = attach_write_contract(
            {"operation": "manual_open", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="void the created open trade event with option-positions void-event --confirm",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)

        fields = out["fields"]
        if dry_run:
            print('[DRY_RUN] create fields:')
            print(json.dumps(fields, ensure_ascii=False, indent=2))
            return 0

        res = out["result"]
        print(f"[DONE] created event_id={res.get('event_id')}")
        if fields.get('cash_secured_amount') is not None:
            print(
                f"cash_secured_amount={format_position_money(float(fields['cash_secured_amount']), fields.get('currency') or '')}"
            )
        return 0

    if args.cmd == 'buy-close':
        control = write_controls["buy-close"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_close(
                repo,
                lot_id=args.record_id,
                contracts_to_close=int(args.contracts),
                close_price=args.close_price,
                close_reason=args.close_reason,
                dry_run=dry_run,
                broker=args.broker,
                account=args.account,
                symbol=args.symbol,
                option_type=args.option_type,
                position_side=args.side,
                strike=args.strike,
                expiration_ymd=((args.exp or '').strip() or None),
            )
        except ManualCloseMatchError as e:
            raise SystemExit(format_manual_close_match_error(e))
        except ValueError as e:
            raise SystemExit(str(e))
        raw_match = out.get("match")
        match: dict[str, Any] = raw_match if isinstance(raw_match, dict) else {}
        payload = attach_write_contract(
            {"operation": "manual_close", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="void the created close trade event with option-positions void-event --confirm",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)
        if match.get("rule") == "strict_contract_unique":
            print(f"[MATCH] rule={match.get('rule')} record_id={match.get('record_id')}")
        patch = out["patch"]
        if dry_run:
            print('[DRY_RUN] update fields:')
            print(json.dumps(patch, ensure_ascii=False, indent=2))
            return 0
        res = out["result"]
        closed_lot_id = (match.get("record_id") if match else None) or args.record_id
        print(f"[DONE] buy-closed {closed_lot_id} contracts={int(args.contracts)} event_id={res.get('event_id')}")
        return 0

    if args.cmd == 'assign':
        control = write_controls["assign"]
        dry_run = not bool(control["write_requested"])
        runtime_config = (
            _load_json_object(_resolve_path_under(args.config, base=base))
            if args.config
            else None
        )
        try:
            out = execute_manual_assignment(
                repo,
                lot_id=args.record_id,
                broker=args.broker,
                account=args.account,
                symbol=args.symbol,
                option_type=args.option_type,
                position_side=args.side,
                strike=args.strike,
                expiration_ymd=((args.exp or '').strip() or None),
                contracts_to_close=int(args.contracts),
                stock_side=args.stock_side,
                stock_qty=int(args.stock_qty),
                stock_price=float(args.stock_price),
                dry_run=dry_run,
                request_id=args.request_id,
                runtime_config=runtime_config,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        payload = attach_write_contract(
            {"operation": "manual_assignment", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="void the created assignment trade event(s) with option-positions void-event --confirm",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)
        if dry_run:
            print("[DRY_RUN] assignment target:")
            print(json.dumps(out.get("close_target_resolution") or {}, ensure_ascii=False, indent=2))
            print("[DRY_RUN] stock settlement:")
            print(json.dumps(out.get("stock_settlement") or {}, ensure_ascii=False, indent=2))
            return 0
        operations = out.get("operations") if isinstance(out.get("operations"), list) else []
        event_ids = [
            str((item.get("result") or {}).get("event_id"))
            for item in operations
            if isinstance(item, dict) and isinstance(item.get("result"), dict) and (item.get("result") or {}).get("event_id")
        ]
        print(f"[DONE] assignment contracts={int(args.contracts)} events={len(event_ids)} event_ids={','.join(event_ids)}")
        return 0

    if args.cmd == 'exercise':
        control = write_controls["exercise"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_exercise(
                repo,
                lot_id=args.record_id,
                broker=args.broker,
                account=args.account,
                symbol=args.symbol,
                option_type=args.option_type,
                position_side=args.side,
                strike=args.strike,
                expiration_ymd=((args.exp or '').strip() or None),
                contracts_to_close=int(args.contracts),
                stock_side=args.stock_side,
                stock_qty=int(args.stock_qty),
                stock_price=float(args.stock_price),
                dry_run=dry_run,
                request_id=args.request_id,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        payload = attach_write_contract(
            {"operation": "manual_exercise", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="void the created exercise trade event(s) with option-positions void-event --confirm",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)
        if dry_run:
            print("[DRY_RUN] exercise target:")
            print(json.dumps(out.get("close_target_resolution") or {}, ensure_ascii=False, indent=2))
            print("[DRY_RUN] stock settlement:")
            print(json.dumps(out.get("stock_settlement") or {}, ensure_ascii=False, indent=2))
            return 0
        operations = out.get("operations") if isinstance(out.get("operations"), list) else []
        event_ids = [
            str((item.get("result") or {}).get("event_id"))
            for item in operations
            if isinstance(item, dict) and isinstance(item.get("result"), dict) and (item.get("result") or {}).get("event_id")
        ]
        print(f"[DONE] exercise contracts={int(args.contracts)} events={len(event_ids)} event_ids={','.join(event_ids)}")
        return 0

    if args.cmd == 'assigned-stock-sale':
        control = write_controls["assigned-stock-sale"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_assigned_stock_sale(
                repo,
                target_lot_id=args.target_stock_lot_id,
                shares=int(args.shares),
                price=float(args.price),
                trade_time_ms=int(args.trade_time_ms),
                account=args.account,
                broker=args.broker,
                symbol=args.symbol,
                currency=args.currency,
                source_deal_id=args.source_deal_id,
                dry_run=dry_run,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        payload = attach_write_contract(
            {"operation": "manual_assigned_stock_sale", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="record a future assigned stock repair/void event; do not edit assigned_stock_lots directly",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)
        if dry_run:
            print("[DRY_RUN] assigned stock sale:")
            print(json.dumps(out.get("sale_event") or {}, ensure_ascii=False, indent=2))
            return 0
        result = out.get("result") if isinstance(out.get("result"), dict) else {}
        print(
            "[DONE] assigned-stock-sale "
            f"stock_event_id={result.get('stock_event_id')} "
            f"created={result.get('created')}"
        )
        return 0

    if args.cmd == 'events':
        broker = normalize_broker(args.broker) if args.broker else None
        account = normalize_account(args.account) if args.account else None
        events = repo.list_trade_events()
        rows: list[dict[str, object]] = []
        for event in reversed(events):
            event_broker = normalize_broker(event.get('broker'))
            event_account = normalize_account(event.get('account')) if event.get('account') else None
            if broker and event_broker != broker:
                continue
            if account and event_account != account:
                continue
            rows.append(
                add_trade_time_beijing({
                    'event_id': event.get('event_id'),
                    'trade_time_ms': event.get('trade_time_ms'),
                    'source_type': event.get('source_type'),
                    'source_name': event.get('source_name'),
                    'broker': event_broker,
                    'account': event_account,
                    'symbol': event.get('symbol'),
                    'option_type': event.get('option_type'),
                    'side': event.get('side'),
                    'position_effect': event.get('position_effect'),
                    'contracts': event.get('contracts'),
                    'price': event.get('price'),
                    'strike': event.get('strike'),
                    'expiration_ymd': event.get('expiration_ymd'),
                    'currency': event.get('currency'),
                })
            )
            if len(rows) >= max(args.limit if args.limit is not None else 50, 1):
                break
        if args.format == 'json' or json_flag:
            return emit_json(rows)
        if not rows:
            print('(no events)')
            return 0
        print('# trade_events')
        for row in rows:
            print(
                f"- {row.get('event_id')} | {row.get('account')} | {row.get('symbol')} | "
                f"{row.get('side')} {row.get('option_type')} {row.get('position_effect')} | "
                f"contracts {row.get('contracts')} | time {row.get('trade_time_beijing') or '-'} | "
                f"source {row.get('source_type')}:{row.get('source_name')}"
            )
        return 0

    if args.cmd == 'history':
        try:
            history = build_lot_event_history(repo, base=state_base, lot_id=args.record_id)
        except ValueError as e:
            raise SystemExit(str(e))
        requested_account = str(getattr(args, "account", None) or "").strip().lower()
        if requested_account and any(
            str(row.get("account") or "").strip().lower() != requested_account
            for row in history
        ):
            err = AgentToolError(
                code="PERMISSION_DENIED",
                message="Lot history is outside the requested account scope",
            )
            if args.format == 'json' or json_flag:
                return emit_error_json(err, tool_name="option-positions.history", exit_code=2)
            raise SystemExit(f"{err.code}: {err.message}")
        if args.format == 'json' or json_flag:
            return emit_json(history)
        if not history:
            print('(no related events)')
            return 0
        print(f'# lot_history {args.record_id}')
        for row in history:
            extra = []
            if row.get('void_target_event_id'):
                extra.append(f"void_target={row.get('void_target_event_id')}")
            if row.get('adjust_target_source_event_id'):
                extra.append(f"adjust_target={row.get('adjust_target_source_event_id')}")
            if row.get('close_target_source_event_id'):
                extra.append(f"close_target_src={row.get('close_target_source_event_id')}")
            print(
                f"- {row.get('event_id')} | {row.get('side')} {row.get('option_type')} {row.get('position_effect')} | "
                f"contracts {row.get('contracts')} | time {row.get('trade_time_beijing') or '-'} | "
                f"source {row.get('source_type')}:{row.get('source_name')}"
                + (f" | {' '.join(extra)}" if extra else "")
            )
        return 0

    if args.cmd == 'rebuild':
        control = write_controls["rebuild"]
        should_apply = bool(control["write_requested"])
        if should_apply:
            raw_result = refresh_position_lot_projection(repo)
            result = dict(raw_result) if isinstance(raw_result, dict) else raw_result.to_dict()
            result["mode"] = "canonical_position_lots_rebuild"
        else:
            result = replay_trade_events(repo, apply=False)
            result["mode"] = "canonical_position_lots_rebuild_dry_run"
        result["source_of_truth"] = "trade_events"
        result["projection"] = "position_lots"
        result["ledger_store"] = ledger_store
        result = attach_write_contract(
            result,
            dry_run=not should_apply,
            write_applied=should_apply,
            rollback_hint="rerun option-positions rebuild from canonical trade_events",
        )
        if args.format == 'json' or json_flag:
            return emit_json(result)
        prefix = "[DONE]" if should_apply else "[DRY_RUN]"
        verb = "rebuilt" if should_apply else "would rebuild"
        print(
            f"{prefix} {verb} canonical position_lots projection "
            f"trade_events={result.get('trade_event_count')} "
            f"position_lots={result.get('position_lot_count')} "
            f"diagnostics={result.get('projection_diagnostic_count')} "
            f"unmatched_explicit_close={result.get('unmatched_explicit_close_count')} "
            f"unmatched_heuristic_close={result.get('unmatched_heuristic_close_count')}"
        )
        return 0

    if args.cmd == 'inspect':
        if not any(
            value is not None and str(value).strip()
            for value in (args.record_id, args.account, args.symbol, args.option_type, args.exp)
        ) and args.strike is None:
            if json_flag:
                return emit_error_json(
                    AgentToolError(code="INPUT_ERROR", message="inspect requires at least one selector"),
                    tool_name="option-positions.inspect",
                    exit_code=2,
                )
            raise SystemExit("inspect requires at least one selector")
        payload = inspect_projection_state(
            repo,
            base=state_base,
            lot_id=args.record_id,
            account=args.account,
            symbol=args.symbol,
            option_type=args.option_type,
            strike=args.strike,
            expiration_ymd=((args.exp or '').strip() or None),
        )
        payload["ledger_store"] = ledger_store
        return emit_json(payload)

    if args.cmd == 'lifecycle':
        if args.lifecycle_cmd == 'list':
            rows = list_trade_lifecycle_cases(
                repo,
                status=args.status,
                account=args.account,
                symbol=args.symbol,
            )
            if args.include_evidence:
                for row in rows:
                    case_id = str(row.get("case_id") or "").strip()
                    row["evidence"] = list_trade_lifecycle_evidence(repo, case_id=case_id) if case_id else []
            payload = {"cases": rows, "count": len(rows), "ledger_store": ledger_store}
            if args.format == 'json' or json_flag:
                return emit_json(payload)
            if not rows:
                print("(no lifecycle cases)")
                return 0
            print("# trade_lifecycle_cases")
            for row in rows:
                print(
                    f"- {row.get('case_id')} | {row.get('account')} | {row.get('symbol')} | "
                    f"{row.get('position_side')} {row.get('option_type')} | "
                    f"exp {row.get('expiration_ymd') or '-'} | strike {row.get('strike') if row.get('strike') is not None else '-'} | "
                    f"status {row.get('status')} decision {row.get('decision_type') or '-'}"
                )
            return 0
        if args.lifecycle_cmd == 'inspect':
            case_id = str(args.case_id or '').strip()
            rows = [row for row in list_trade_lifecycle_cases(repo) if str(row.get('case_id') or '').strip() == case_id]
            if not rows:
                raise SystemExit(f"lifecycle case not found: {case_id}")
            row = dict(rows[0])
            row["evidence"] = list_trade_lifecycle_evidence(repo, case_id=case_id)
            payload = {"case": row, "ledger_store": ledger_store}
            if args.format == 'json' or json_flag:
                return emit_json(payload)
            print("# trade_lifecycle_case")
            print(
                f"{row.get('case_id')} | {row.get('account')} | {row.get('symbol')} | "
                f"{row.get('position_side')} {row.get('option_type')} | "
                f"exp {row.get('expiration_ymd') or '-'} | strike {row.get('strike') if row.get('strike') is not None else '-'} | "
                f"status {row.get('status')} decision {row.get('decision_type') or '-'}"
            )
            evidence_rows = row.get("evidence") if isinstance(row.get("evidence"), list) else []
            if evidence_rows:
                print("# evidence")
                for evidence in evidence_rows:
                    if not isinstance(evidence, dict):
                        continue
                    print(
                        f"- {evidence.get('evidence_id')} | {evidence.get('evidence_type')} | "
                        f"source={evidence.get('source_event_id') or '-'}"
                    )
            return 0
        if args.lifecycle_cmd == 'reconcile':
            control = write_controls["lifecycle:reconcile"]
            dry_run = not bool(control["write_requested"])
            evidence_path = str(args.evidence_json or "").strip()
            evidence = None
            wheel_start_enabled = False
            if evidence_path:
                evidence = _load_json_object(
                    _resolve_path_under(evidence_path, base=base)
                )
                if args.config:
                    lifecycle_cfg = _load_json_object(
                        _resolve_path_under(args.config, base=base)
                    )
                    wheel_start_enabled = bool(
                        resolve_wheel_config(
                            lifecycle_cfg,
                            str(evidence.get("account") or args.account or ""),
                        ).get("enabled_for_new_lifecycle")
                    )
            discovery = discover_lifecycle_cases(
                repo,
                account=args.account,
                observed_at_ms=args.observed_at_ms,
                apply_changes=not dry_run,
            )
            reconciliation = None
            if evidence is not None:
                reconciliation = reconcile_lifecycle_evidence(
                    repo,
                    evidence=evidence,
                    case_id=args.case_id,
                    target_lot_id=args.target_lot_id,
                    apply_changes=not dry_run,
                    now_ms=args.observed_at_ms,
                    wheel_start_enabled=wheel_start_enabled,
                ).to_dict()
            cases = list_trade_lifecycle_cases(
                repo,
                account=args.account,
            )
            read_models = []
            for row in cases:
                case_id = str(row.get("case_id") or "").strip()
                if not case_id or str(row.get("schema_version") or "").strip() != "lifecycle_case.v2":
                    continue
                read_models.append(
                    lifecycle_case_read_model(
                        repo,
                        case_id=case_id,
                        now_ms=args.observed_at_ms,
                    )
                )
            write_applied = bool(
                not dry_run
                and (
                    discovery.get("created_case_ids")
                    or discovery.get("refreshed_case_ids")
                    or (
                        isinstance(reconciliation, dict)
                        and isinstance(reconciliation.get("ledger_result"), dict)
                        and any(
                            reconciliation["ledger_result"].get(field)
                            for field in (
                                "evidence_created",
                                "evidence_bound",
                                "terminal_events_created",
                                "allocations_created",
                                "status_changed",
                            )
                        )
                    )
                )
            )
            payload = attach_write_contract(
                {
                    "operation": "lifecycle_reconcile",
                    "mode": "dry_run" if dry_run else "apply",
                    "discovery": discovery,
                    "reconciliation": reconciliation,
                    "read_models": read_models,
                    "ledger_store": ledger_store,
                },
                dry_run=dry_run,
                write_applied=write_applied,
                rollback_hint=(
                    "lifecycle facts are append-only; repair mistakes with controlled "
                    "void/repair commands, never delete allocations"
                ),
            )
            if args.format == 'json':
                print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            else:
                prefix = "[DRY_RUN]" if dry_run else "[DONE]"
                print(
                    f"{prefix} lifecycle reconcile "
                    f"created={len(discovery.get('created_case_ids') or [])} "
                    f"would_create={len(discovery.get('would_create_case_ids') or [])} "
                    f"refreshed={len(discovery.get('refreshed_case_ids') or [])} "
                    f"cases={len(read_models)}"
                )
                if reconciliation is not None:
                    print(
                        f"reconciliation={reconciliation.get('status')} "
                        f"reasons={','.join(reconciliation.get('reason_codes') or []) or '-'}"
                    )
            return 0
        if args.lifecycle_cmd in {'resolve', 'correct'}:
            command_name = str(args.lifecycle_cmd)
            control = write_controls[
                f"lifecycle:{command_name}"
            ]
            dry_run = not bool(control["write_requested"])
            observed_at_ms = int(
                args.observed_at_ms
                if args.observed_at_ms is not None
                else utc_now_ms()
            )
            wheel_start_enabled = False
            if args.config:
                lifecycle_cfg = _load_json_object(
                    _resolve_path_under(args.config, base=base)
                )
                lifecycle_case = next(
                    (
                        row
                        for row in list_trade_lifecycle_cases(repo)
                        if str(row.get("case_id") or "") == str(args.case_id)
                    ),
                    None,
                )
                if lifecycle_case is None:
                    raise SystemExit(f"lifecycle case not found: {args.case_id}")
                wheel_start_enabled = bool(
                    resolve_wheel_config(
                        lifecycle_cfg,
                        str(lifecycle_case.get("account") or ""),
                    ).get("enabled_for_new_lifecycle")
                )
            result = resolve_lifecycle_manually(
                repo,
                case_id=str(args.case_id),
                expected_revision=int(args.expected_revision),
                reason=str(args.reason),
                broker_ref=str(args.broker_ref or ""),
                note=str(args.note or ""),
                void_terminal_event_id=(
                    str(args.void_terminal_event_id)
                    if command_name == 'correct'
                    else None
                ),
                apply_changes=not dry_run,
                now_ms=observed_at_ms,
                wheel_start_enabled=wheel_start_enabled,
            )
            payload = attach_write_contract(
                {
                    "operation": (
                        f"lifecycle_{command_name}"
                    ),
                    **result,
                    "ledger_store": ledger_store,
                },
                dry_run=dry_run,
                write_applied=bool(
                    not dry_run
                    and result.get("status") == "applied"
                ),
                rollback_hint=(
                    "lifecycle corrections are append-only; correct "
                    "again with the new revision instead of deleting "
                    "events, evidence, or allocations"
                ),
            )
            print(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0
        if args.lifecycle_cmd == 'reconcile-due':
            control = write_controls["lifecycle:reconcile-due"]
            dry_run = not bool(control["write_requested"])
            observed_at_ms = int(
                args.observed_at_ms
                if args.observed_at_ms is not None
                else utc_now_ms()
            )
            config_path = _resolve_path_under(
                str(args.config),
                base=base,
            )
            cfg = _load_json_object(config_path)
            intake_cfg = resolve_trade_intake_config(cfg)
            account_value = str(args.account).strip().lower()
            sources = [
                dict(item)
                for item in intake_cfg.get("sources") or []
                if isinstance(item, dict)
                and (
                    str(
                        item.get("account") or ""
                    ).strip().lower()
                    == account_value
                    or account_value
                    in {
                        str(value or "").strip().lower()
                        for value in dict(
                            item.get("account_mapping") or {}
                        ).values()
                    }
                )
            ]
            if len(sources) != 1:
                raise SystemExit(
                    "lifecycle reconcile-due requires exactly one "
                    "configured OpenD source for account="
                    f"{account_value}; matched={len(sources)}"
                )
            source = sources[0]
            if not str(source.get("account") or "").strip():
                source["account"] = account_value
            source_base = (
                Path(str(args.runtime_root)).expanduser().resolve()
                if getattr(args, "runtime_root", None)
                else base
            )
            requested_inbox = _resolve_path_under(
                source.get("inbox_path")
                or "output_shared/state/trade_intake_inbox.sqlite3",
                base=source_base,
            )
            try:
                source["inbox_path"] = resolve_execution_inbox_path(
                    repo, requested_inbox
                )
            except (ValueError, sqlite3.Error) as exc:
                raise SystemExit(
                    f"lifecycle reconcile-due refused: {exc}"
                ) from exc
            wheel_start_enabled = bool(
                resolve_wheel_config(cfg, account_value).get(
                    "enabled_for_new_lifecycle"
                )
            )
            if dry_run:
                result = reconcile_due_lifecycle_cases_for_source(
                    repo,
                    source=source,
                    now_ms=observed_at_ms,
                    apply_changes=False,
                    wheel_start_enabled=wheel_start_enabled,
                )
            else:
                binding = resolve_account_broker_binding_sets(
                    [(None, cfg)]
                ).get(account_value)
                quote_route = resolve_futu_quote_route(cfg)
                if (
                    binding is None
                    or not binding.ok
                    or not quote_route.ok
                ):
                    raise SystemExit(
                        "lifecycle reconcile-due requires valid broker and canonical quote routes"
                    )
                audit_path = _resolve_path_under(
                    source.get("audit_path")
                    or "output_shared/state/auto_trade_intake_audit.jsonl",
                    base=source_base,
                )

                def seal_sink(payload: dict[str, Any]) -> None:
                    append_trade_intake_audit(
                        audit_path,
                        payload,
                        durable=True,
                    )

                try:
                    append_lifecycle_attempt_checkpoint_seal(
                        audit_path,
                        repo,
                        account=account_value,
                        source_id=str(
                            source.get("id") or account_value
                        ),
                        completed_at_ms=max(1, utc_now_ms()),
                        reason="cli_apply",
                    )
                except Exception as exc:
                    raise SystemExit(
                        "lifecycle reconcile-due seal_persist_failed: "
                        f"{type(exc).__name__}"
                    ) from exc
                broker_gateway = build_ready_futu_broker_gateway(
                    host=str(binding.host),
                    port=int(binding.port or 0),
                    expected_account_ids=(
                        binding.required_account_ids
                    ),
                    trd_env=str(binding.trd_env),
                    is_option_chain_cache_enabled=False,
                )
                quote_gateway = None
                try:
                    quote_gateway = build_ready_futu_quote_gateway(
                        host=str(quote_route.host),
                        port=int(quote_route.port or 0),
                        is_option_chain_cache_enabled=False,
                    )
                    result = (
                        reconcile_due_lifecycle_cases_for_source(
                            repo,
                            source=source,
                            broker_gateway=broker_gateway,
                            quote_gateway=quote_gateway,
                            trd_env=str(binding.trd_env),
                            now_ms=observed_at_ms,
                            apply_changes=True,
                            seal_sink=seal_sink,
                            wheel_start_enabled=wheel_start_enabled,
                        )
                    )
                    append_settlement_observation_failures(
                        audit_path,
                        source_id=str(source.get("id") or account_value),
                        account=account_value,
                        provider_results=result.get("provider_results", []),
                    )
                finally:
                    broker_gateway.close()
                    if quote_gateway is not None:
                        quote_gateway.close()
            payload = attach_write_contract(
                {
                    "operation": "lifecycle_reconcile_due",
                    **result,
                    "ledger_store": ledger_store,
                },
                dry_run=dry_run,
                write_applied=bool(
                    not dry_run
                    and any(
                        isinstance(item, dict)
                        and isinstance(
                            item.get("write_result"),
                            dict,
                        )
                        and bool(
                            item["write_result"].get(
                                "business_state_changed"
                            )
                            or item["write_result"].get(
                                "status_changed"
                            )
                            or item["write_result"].get(
                                "notification_outbox_created"
                            )
                        )
                        for item in result.get("results") or []
                    )
                ),
                rollback_hint=(
                    "lifecycle derived state and notifications are "
                    "append-only/CAS controlled; reconcile corrections "
                    "through lifecycle correct"
                ),
            )
            print(
                json.dumps(
                    payload,
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return (
                1
                if not dry_run
                and result.get("seal_status")
                == "seal_persist_failed"
                else 0
            )
        if args.lifecycle_cmd == 'migration':
            if args.migration_cmd == 'inventory':
                explicit_mapping = None
                if args.mapping_manifest:
                    explicit_mapping = _load_json_object(
                        _resolve_path_under(
                            str(args.mapping_manifest),
                            base=base,
                        )
                    )
                manifest = build_lifecycle_migration_inventory(
                    repo,
                    explicit_mapping=explicit_mapping,
                )
                selected_targets = [
                    str(item)
                    for item in args.select_target or []
                ]
                if selected_targets:
                    manifest = select_lifecycle_migration_targets(
                        manifest,
                        target_keys=selected_targets,
                    )
                print(
                    json.dumps(
                        {
                            "operation": (
                                "lifecycle_migration_inventory"
                            ),
                            "mode": "dry_run",
                            "manifest": manifest,
                            "ledger_store": ledger_store,
                        },
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
            if args.migration_cmd == 'apply':
                control = write_controls[
                    "lifecycle:migration:apply"
                ]
                dry_run = not bool(control["write_requested"])
                manifest = _load_json_object(
                    _resolve_path_under(
                        str(args.manifest),
                        base=base,
                    )
                )
                if isinstance(manifest.get("manifest"), dict):
                    manifest = dict(manifest["manifest"])
                result = apply_lifecycle_migration_manifest(
                    repo,
                    manifest=manifest,
                    apply_changes=not dry_run,
                )
                payload = attach_write_contract(
                    {
                        "operation": (
                            "lifecycle_migration_apply"
                        ),
                        **result,
                        "ledger_store": ledger_store,
                    },
                    dry_run=dry_run,
                    write_applied=bool(
                        not dry_run
                        and int(result.get("applied_count") or 0)
                        > 0
                    ),
                    rollback_hint=(
                        "keep trade-intake stopped; restore the "
                        "WAL-safe ledger snapshot or repair forward"
                    ),
                )
                print(
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
        if args.lifecycle_cmd == 'receipts':
            if args.receipt_cmd == 'inspect':
                if args.batch_id:
                    batch = (
                        repo.get_trade_lifecycle_notification_batch(
                            str(args.batch_id)
                        )
                    )
                    if not isinstance(batch, dict):
                        raise SystemExit(
                            "notification delivery batch not found: "
                            f"{args.batch_id}"
                        )
                    members = (
                        repo.list_trade_lifecycle_notification_batch_members(
                            str(args.batch_id)
                        )
                    )
                    inspection = {
                        "batch": batch,
                        "members": members,
                        "outbox": None,
                    }
                else:
                    row = repo.get_trade_lifecycle_notification(
                        str(args.outbox_id)
                    )
                    if not isinstance(row, dict):
                        raise SystemExit(
                            "notification outbox row not found: "
                            f"{args.outbox_id}"
                        )
                    batch_id = str(
                        row.get("delivery_batch_id") or ""
                    ).strip()
                    inspection = {
                        "outbox": row,
                        "batch": (
                            repo.get_trade_lifecycle_notification_batch(
                                batch_id
                            )
                            if batch_id
                            else None
                        ),
                        "members": (
                            repo.list_trade_lifecycle_notification_batch_members(
                                batch_id
                            )
                            if batch_id
                            else []
                        ),
                    }
                print(
                    json.dumps(
                        {
                            "operation": (
                                "lifecycle_receipt_inspect"
                            ),
                            **inspection,
                            "ledger_store": ledger_store,
                        },
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
            if args.receipt_cmd == 'reconcile':
                control = write_controls[
                    "lifecycle:receipts:reconcile"
                ]
                dry_run = not bool(control["write_requested"])
                batch_id = str(args.batch_id or "").strip()
                if not batch_id:
                    row = repo.get_trade_lifecycle_notification(
                        str(args.outbox_id)
                    )
                    if not isinstance(row, dict):
                        raise SystemExit(
                            "notification outbox row not found: "
                            f"{args.outbox_id}"
                        )
                    batch_id = str(
                        row.get("delivery_batch_id") or ""
                    ).strip()
                    if batch_id:
                        batch = (
                            repo.get_trade_lifecycle_notification_batch(
                                batch_id
                            )
                        )
                        if not isinstance(batch, dict):
                            raise SystemExit(
                                "notification delivery batch not found: "
                                f"{batch_id}"
                            )
                        if int(batch.get("member_count") or 0) != 1:
                            raise SystemExit(
                                "outbox row belongs to a multi-member batch; "
                                f"re-run with --batch-id {batch_id}"
                            )
                if batch_id:
                    result = reconcile_notification_batch(
                        repo,
                        batch_id=batch_id,
                        action=str(args.action),
                        broker_ref=str(args.broker_ref),
                        note=str(args.note),
                        apply_changes=not dry_run,
                        now_ms=utc_now_ms(),
                    )
                else:
                    result = reconcile_unknown_notification(
                        repo,
                        outbox_id=str(args.outbox_id),
                        action=str(args.action),
                        broker_ref=str(args.broker_ref),
                        note=str(args.note),
                        apply_changes=not dry_run,
                        now_ms=utc_now_ms(),
                    )
                payload = attach_write_contract(
                    {
                        "operation": (
                            "lifecycle_receipt_reconcile"
                        ),
                        **result,
                        "ledger_store": ledger_store,
                    },
                    dry_run=dry_run,
                    write_applied=not dry_run,
                    rollback_hint=(
                        "manual confirmation is append-only audit "
                        "metadata; resend creates a compensating intent "
                        "and never reopens the original row"
                    ),
                )
                print(
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
            if args.receipt_cmd == 'dispatch':
                control = write_controls[
                    "lifecycle:receipts:dispatch"
                ]
                dry_run = not bool(control["write_requested"])
                account_value = str(
                    args.account or ""
                ).strip().lower()
                if not dry_run and account_value:
                    raise SystemExit(
                        "applied lifecycle receipt dispatch is global; "
                        "remove --account to preserve same-route batching"
                    )
                config_path = _resolve_path_under(
                    str(args.config),
                    base=base,
                )
                cfg = _load_json_object(config_path)
                intake_config = resolve_trade_intake_config(cfg)
                receipt_config = dict(
                    intake_config.get("receipt") or {}
                )
                enabled_accounts = (
                    _lifecycle_receipt_enabled_accounts(intake_config)
                )
                dispatch_accounts = (
                    enabled_accounts & {account_value}
                    if account_value
                    else enabled_accounts
                )
                route = (
                    resolve_trade_lifecycle_notification_batch_route(
                        config=cfg
                    )
                    if dispatch_accounts
                    else {}
                )
                if not dispatch_accounts:
                    result = {
                        "status": (
                            "dry_run" if dry_run else "idle"
                        ),
                        "reason": (
                            "requested_account_receipt_disabled"
                            if account_value
                            else "notification_receipt_disabled"
                        ),
                        "preview": None,
                    }
                elif not bool(route.get("route_available")):
                    result = {
                        "status": (
                            "dry_run" if dry_run else "explicit_failed"
                        ),
                        "reason": "notification_route_unavailable",
                        "preview": None,
                    }
                elif dry_run:
                    result = {
                        "status": "dry_run",
                        "preview": plan_notification_batch(
                            repo,
                            route=route,
                            now_ms=utc_now_ms(),
                            allowed_accounts=dispatch_accounts,
                            apply_changes=False,
                        ),
                    }
                else:
                    result = dispatch_notification_batch_once(
                        repo,
                        route=route,
                        send_fn=lambda frozen_payload: (
                            send_trade_lifecycle_outbox_payload(
                                base=base,
                                config=cfg,
                                receipt_config=receipt_config,
                                payload=frozen_payload,
                            )
                        ),
                        now_ms=utc_now_ms(),
                        allowed_accounts=dispatch_accounts,
                    )
                payload = attach_write_contract(
                    {
                        "operation": (
                            "lifecycle_receipt_dispatch_once"
                        ),
                        **result,
                        "ledger_store": ledger_store,
                    },
                    dry_run=dry_run,
                    write_applied=bool(
                        not dry_run
                        and _lifecycle_dispatch_write_applied(result)
                    ),
                    rollback_hint=(
                        "delivery state is durable; unknown must be "
                        "reconciled manually and is never auto-retried"
                    ),
                )
                print(
                    json.dumps(
                        payload,
                        ensure_ascii=False,
                        indent=2,
                        default=str,
                    )
                )
                return 0
        if args.lifecycle_cmd == 'confirm-expired':
            raise SystemExit(
                "lifecycle confirm-expired is retired: expiration without "
                "settlement requires a complete broker settlement "
                "observation via lifecycle reconcile-due"
            )

    if args.cmd == 'verify-projection':
        try:
            report = verify_position_lot_projection(
                base=state_base,
                repo=repo,
                mode=args.mode,
                publish_evidence=args.publish_evidence,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        report["ledger_store"] = ledger_store
        # Slice 1 (lot-parity-probe) enforcement channel. The probe result goes
        # under its own key and must never be folded into ``ok``: ``ok`` also
        # drives the checkpoint write and the ``--mode auto`` fast path, so
        # widening it would change both receipts and checkpoint reuse.
        #
        # The probe runs on every verified run, including a checkpoint reuse: the
        # cadence's contract is "the replay reproduces the store", and a reused
        # checkpoint is a statement about the replay's inputs, not about the
        # projection's fidelity.
        #
        # Its failure modes are isolated on purpose. A probe that *cannot run*
        # (an unmigrated store shape, a missing table) is not the same fact as a
        # probe that ran and came back red, and neither of them may take the
        # verification report down with it: the report is the evidence, and
        # losing it is the regression this guard exists to prevent.
        probe_error: str | None = None
        try:
            probe = _run_lot_parity_probe_for_report(repo=repo, ledger_store=ledger_store)
        except Exception as e:  # reported, never swallowed: see probe_error below
            probe = None
            probe_error = f"{type(e).__name__}: {e}"
            report["lot_parity_probe_error"] = probe_error
        else:
            report["lot_parity_probe"] = lot_parity_probe_summary(probe)
        probe_red = not report.get("lot_parity_probe", {}).get("green", True)
        if args.format == 'json' or json_flag:
            # Printed before the non-zero exit so the report still reaches stdout.
            emit_json(report)
            if probe_error is not None:
                return 2
            return 1 if not report.get("ok") or probe_red else 0
        summary = report.get('summary') or {}
        print(
            "[DONE] verified trade_events projection against position_lots "
            f"report_id={report.get('report_id')} "
            f"ok={bool(report.get('ok'))} "
            f"mode={report.get('mode_used')} "
            f"matched={int(summary.get('matched', 0))} "
            f"missing_in_position_lots={int(summary.get('missing_in_position_lots', 0))} "
            f"extra_in_position_lots={int(summary.get('extra_in_position_lots', 0))} "
            f"field_mismatch={int(summary.get('field_mismatch', 0))} "
            # A3's two verdicts print here too: this line is the whole human side
            # of the production enforcement channel, and a red run whose reason is
            # absent from it reads as an unexplained failure.
            f"column_differs_unexplained={int(summary.get('column_differs_unexplained', 0))} "
            f"count_mismatch={int(summary.get('count_mismatch', 0))} "
            f"duplicate_lot_id={int(summary.get('duplicate_lot_id', 0))} "
            f"empty_lot_id={int(summary.get('empty_lot_id', 0))}"
        )
        if probe_error is not None:
            print(f"lot parity probe could not run: {probe_error}", file=sys.stderr)
            return 2
        probe_result = report["lot_parity_probe"]
        probe_attribution = probe_result.get("c_attribution") or {}
        print(
            "[DONE] lot parity probe (tier-1) "
            f"green={bool(probe_result.get('green'))} "
            f"connection_mode={probe_result.get('connection_mode')} "
            f"a_payload={int(probe_result.get('a_payload_difference_count', 0))} "
            f"b_columns={int(probe_result.get('b_columns_difference_count', 0))} "
            f"c_rows={int(probe_result.get('c_rows_difference_count', 0))} "
            f"count_mismatch={bool(probe_result.get('c_count_mismatch'))} "
            f"writer_raises={int(probe_result.get('b_writer_raises_count', 0))} "
            f"null_source_event_id={int(probe_attribution.get('null_source_event_id', 0))} "
            f"ledger_missing_row={int(probe_attribution.get('ledger_missing_row', 0))} "
            f"projection_omission={int(probe_attribution.get('projection_omission', 0))} "
            f"other={int(probe_attribution.get('other', 0))}"
        )
        samples = probe_result.get("samples") or {}
        for face, items in samples.items():
            for item in list(items)[:3]:
                print(
                    "[SAMPLE] lot parity probe "
                    f"{face}: {json.dumps(item, ensure_ascii=False, default=str)}"
                )
        if probe_red:
            print(
                "lot parity probe is red: replayed position_lots do not reproduce "
                "the stored rows (see the lot_parity_probe report key)",
                file=sys.stderr,
            )
            return 1
        return 0 if report.get("ok") else 1

    if args.cmd == 'void-event':
        control = write_controls["void-event"]
        should_apply = bool(control["write_requested"])
        try:
            result = (
                record_trade_event_void(repo, event_id=args.event_id, reason=args.void_reason)
                if should_apply
                else preview_trade_event_void(repo, event_id=args.event_id, reason=args.void_reason)
            )
        except ValueError as e:
            raise SystemExit(str(e))
        result["ledger_store"] = ledger_store
        result = attach_write_contract(
            result,
            dry_run=not should_apply,
            write_applied=should_apply,
            rollback_hint="void-event appends an immutable correction; restore from backup if this was accidental",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(result)
        if not should_apply:
            print(f"[DRY_RUN] would void event_id={args.event_id} reason={args.void_reason}")
            return 0
        print(
            f"[DONE] voided event_id={args.event_id} "
            f"via={result.get('event_id')} "
            f"position_lots={result.get('position_lot_count')}"
        )
        return 0

    if args.cmd == 'adjust-lot':
        control = write_controls["adjust-lot"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_adjust(
                repo,
                lot_id=args.record_id,
                contracts=args.contracts,
                strike=args.strike,
                expiration_ymd=((args.exp or '').strip() or None),
                premium_per_share=args.premium_per_share,
                **({"multiplier": args.multiplier} if args.multiplier is not None else {}),
                opened_at_ms=args.opened_at_ms,
                strategy=args.strategy,
                leg_role=args.leg_role,
                strategy_group_id=args.strategy_group_id,
                strategy_snapshot=_parse_json_object_arg(args.strategy_snapshot_json, name="--strategy-snapshot-json"),
                dry_run=dry_run,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        payload = attach_write_contract(
            {"operation": "manual_adjust", **out, "ledger_store": ledger_store},
            dry_run=dry_run,
            write_applied=not dry_run,
            rollback_hint="void the created adjust trade event with option-positions void-event --confirm",
        )
        if _json_or_text_format(args) == "json":
            return emit_json(payload)
        patch = out["patch"]
        if dry_run:
            print('[DRY_RUN] adjust fields:')
            print(json.dumps(patch, ensure_ascii=False, indent=2))
            return 0
        res = out["result"]
        print(f"[DONE] adjusted {args.record_id} event_id={res.get('event_id')}")
        return 0

    if args.cmd == "combo-inferences":
        rows = list_combo_pair_inferences(
            repo=repo,
            account=normalize_account(args.account),
            status=args.status,
        )
        payload = {
            "ok": True,
            "count": len(rows),
            "inferences": rows,
            "ledger_store": ledger_store,
        }
        if _json_or_text_format(args) == "json":
            emit_json(payload)
        else:
            for item in rows:
                print(
                    f"{item.get('status')} {item.get('inference_id')} "
                    f"{item.get('put_record_id')} + {item.get('call_record_id')} "
                    f"evidence={item.get('evidence_grade')} "
                    f"hash={item.get('input_snapshot_hash')}"
                )
        return 0

    raise SystemExit("unknown cmd")

if __name__ == '__main__':
    raise SystemExit(main())
