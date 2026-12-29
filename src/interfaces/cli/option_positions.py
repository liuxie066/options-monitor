"""Manage position lots via trade events.

Thin CLI facade: parses arguments from the single-source declarative spec,
resolves central write controls and ledger write guards, and dispatches by
responsibility to:
- `option_positions_query` (readback & inspection)
- `option_positions_write` (manual ledger writes & attribution-batch)
- `option_positions_lifecycle` (settlement lifecycle, auto-close & receipts)
- `option_positions_maintenance` (projection maintenance & migrations)
"""
from __future__ import annotations

import argparse
from importlib import import_module
import json
from pathlib import Path
import sys
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.interfaces.cli.cli_runtime import (
    apply_json_mode_to_namespace,
    attach_global_flags_to_parser,
    capture_argparse_stderr,
    emit_error_json,
    is_json_mode,
)
from src.interfaces.cli.command_spec import build_standalone_parser, populate_subparsers_from_actions
from src.interfaces.cli.specs.option_positions import get_spec as _get_option_positions_spec

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ledger_store_payload": ("src.application.ledger.api", "ledger_store_payload"),
    "open_position_ledger_from_runtime_config": ("src.application.ledger.api", "open_position_ledger_from_runtime_config"),
    "open_position_query_ledger_from_data_config": ("src.application.ledger.api", "open_position_query_ledger_from_data_config"),
    "resolve_position_data_config_path": ("src.application.ledger.api", "resolve_position_data_config_path"),
    "_guard_write": ("src.interfaces.cli.ledger_write_safety", "guard_ledger_write"),
    "_resolve_write_control": ("src.interfaces.cli.ledger_write_safety", "resolve_cli_write_control"),
    "_runtime_root_arg": ("src.interfaces.cli.ledger_write_safety", "runtime_root_arg"),
    "apply_referenced_trade_attribution": ("src.application.trades.attribution", "apply_referenced_trade_attribution"),
    "require_option_multiplier": ("domain.domain.trade_contract_identity", "require_option_multiplier"),
    "normalize_account": ("domain.domain.ledger.position_fields", "normalize_account"),
    "normalize_broker": ("domain.domain.ledger.position_fields", "normalize_broker"),
    "resolve_data_config_path": ("src.application.config_loader", "resolve_data_config_path"),
    "activate_position_projection_checkpoints": ("src.application.ledger.api", "activate_position_projection_checkpoints"),
    "apply_current_decision_projection_migration": ("src.application.ledger.api", "apply_current_decision_projection_migration"),
    "apply_position_projection_migration": ("src.application.ledger.api", "apply_position_projection_migration"),
    "build_current_decision_projection_migration_inventory": ("src.application.ledger.api", "build_current_decision_projection_migration_inventory"),
    "build_lot_identity_migration_inventory": ("src.application.ledger.api", "build_lot_identity_migration_inventory"),
    "build_position_projection_migration_inventory": ("src.application.ledger.api", "build_position_projection_migration_inventory"),
    "current_decision_projection_migration_status": ("src.application.ledger.api", "current_decision_projection_migration_status"),
    "deactivate_position_projection_checkpoints": ("src.application.ledger.api", "deactivate_position_projection_checkpoints"),
    "format_position_cash_secured": ("src.application.ledger.api", "format_position_cash_secured"),
    "format_position_money": ("src.application.ledger.api", "format_position_money"),
    "inspect_ledger_stores": ("src.application.ledger.api", "inspect_ledger_stores"),
    "ledger_store_write_guard": ("src.application.ledger.api", "ledger_store_write_guard"),
    "lot_parity_probe_summary": ("src.application.ledger.api", "lot_parity_probe_summary"),
    "run_lot_parity_probe": ("src.application.ledger.api", "run_lot_parity_probe"),
    "list_trade_lifecycle_cases": ("src.application.ledger.api", "list_trade_lifecycle_cases"),
    "list_trade_lifecycle_evidence": ("src.application.ledger.api", "list_trade_lifecycle_evidence"),
    "list_position_rows": ("src.application.ledger.api", "list_position_rows"),
    "list_combo_pair_inferences": ("src.application.ledger.api", "list_combo_pair_inferences"),
    "open_trade_reconciliation_evidence_repo": ("src.application.ledger.api", "open_trade_reconciliation_evidence_repo"),
    "position_projection_migration_status": ("src.application.ledger.api", "position_projection_migration_status"),
    "record_trade_event_void": ("src.application.ledger.api", "record_trade_event_void"),
    "refresh_position_lot_projection": ("src.application.ledger.api", "refresh_position_lot_projection"),
    "resolve_ledger_store": ("src.application.ledger.api", "resolve_ledger_store"),
    "resolve_position_ledger_sqlite_path": ("src.application.ledger.api", "resolve_position_ledger_sqlite_path"),
    "preview_trade_event_void": ("src.application.ledger.api", "preview_trade_event_void"),
    "verify_position_lot_projection": ("src.application.ledger.api", "verify_position_lot_projection"),
    "verify_current_decision_projection_migration": ("src.application.ledger.api", "verify_current_decision_projection_migration"),
    "verify_lot_identity_migration": ("src.application.ledger.api", "verify_lot_identity_migration"),
    "verify_position_projection_migration": ("src.application.ledger.api", "verify_position_projection_migration"),
    "apply_lifecycle_migration_manifest": ("src.application.ledger.api", "apply_lifecycle_migration_manifest"),
    "build_lifecycle_migration_inventory": ("src.application.ledger.api", "build_lifecycle_migration_inventory"),
    "select_lifecycle_migration_targets": ("src.application.ledger.api", "select_lifecycle_migration_targets"),
    "run_option_positions_auto_close": ("src.application.positions.auto_close", "main"),
    "ManualCloseMatchError": ("src.application.positions.workflows", "ManualCloseMatchError"),
    "execute_manual_adjust": ("src.application.positions.workflows", "execute_manual_adjust"),
    "execute_manual_assignment": ("src.application.positions.workflows", "execute_manual_assignment"),
    "execute_manual_assigned_stock_sale": ("src.application.positions.workflows", "execute_manual_assigned_stock_sale"),
    "execute_manual_close": ("src.application.positions.workflows", "execute_manual_close"),
    "execute_manual_exercise": ("src.application.positions.workflows", "execute_manual_exercise"),
    "execute_manual_open": ("src.application.positions.workflows", "execute_manual_open"),
    "format_manual_close_match_error": ("src.application.positions.workflows", "format_manual_close_match_error"),
    "build_lot_event_history": ("src.application.positions.inspection", "build_lot_event_history"),
    "inspect_projection_state": ("src.application.positions.inspection", "inspect_projection_state"),
    "add_trade_time_beijing": ("src.application.trade_time_format", "add_trade_time_beijing"),
    "discover_lifecycle_cases": ("src.application.trades.lifecycle_reconciliation", "discover_lifecycle_cases"),
    "lifecycle_case_read_model": ("src.application.trades.lifecycle_reconciliation", "lifecycle_case_read_model"),
    "reconcile_lifecycle_evidence": ("src.application.trades.lifecycle_reconciliation", "reconcile_lifecycle_evidence"),
    "resolve_trade_intake_config": ("src.application.trades.account_mapping", "resolve_trade_intake_config"),
    "resolve_account_broker_binding_sets": ("src.application.account_config", "resolve_account_broker_binding_sets"),
    "resolve_futu_quote_route": ("src.application.futu_quote_routing", "resolve_futu_quote_route"),
    "reconcile_due_lifecycle_cases_for_source": ("src.application.trades.lifecycle_runtime", "reconcile_due_lifecycle_cases_for_source"),
    "resolve_lifecycle_receipt_dispatch_scope": ("src.application.trades.lifecycle_batch_dispatcher", "resolve_lifecycle_receipt_dispatch_scope"),
    "SettlementAttemptClaimOwnershipLost": ("src.application.trades.inbox", "SettlementAttemptClaimOwnershipLost"),
    "resolve_ambiguous_settlement_attempt": ("src.application.trades.inbox", "resolve_ambiguous_settlement_attempt"),
    "resolve_execution_inbox_path": ("src.application.trades.inbox_authority", "resolve_execution_inbox_path"),
    "append_lifecycle_attempt_checkpoint_seal": ("src.application.trades.state", "append_lifecycle_attempt_checkpoint_seal"),
    "append_settlement_observation_failures": ("src.application.trades.state", "append_settlement_observation_failures"),
    "append_trade_intake_audit": ("src.application.trades.state", "append_trade_intake_audit"),
    "dispatch_notification_batch_once": ("src.application.trades.lifecycle_outbox", "dispatch_notification_batch_once"),
    "plan_notification_batch": ("src.application.trades.lifecycle_outbox", "plan_notification_batch"),
    "reconcile_notification_batch": ("src.application.trades.lifecycle_outbox", "reconcile_notification_batch"),
    "reconcile_unknown_notification": ("src.application.trades.lifecycle_outbox", "reconcile_unknown_notification"),
    "resolve_lifecycle_manually": ("src.application.trades.manual_lifecycle_resolution", "resolve_lifecycle_manually"),
    "resolve_trade_lifecycle_notification_batch_route": ("src.application.trades.receipt", "resolve_trade_lifecycle_notification_batch_route"),
    "send_trade_lifecycle_outbox_payload": ("src.application.trades.receipt", "send_trade_lifecycle_outbox_payload"),
    "utc_now_ms": ("src.application.cash_conversion", "utc_now_ms"),
    "resolve_wheel_config": ("src.application.wheel.config", "resolve_wheel_config"),
    "build_ready_futu_broker_gateway": ("src.infrastructure.futu_gateway", "build_ready_futu_broker_gateway"),
    "build_ready_futu_quote_gateway": ("src.infrastructure.futu_gateway", "build_ready_futu_quote_gateway"),
    "replay_trade_events": ("src.application.trades.review", "replay_trade_events"),
    "build_response": ("src.application.agent_tool_contracts", "build_response"),
    "attach_write_contract": ("src.application.write_contract", "attach_write_contract"),
    "write_control": ("src.application.write_contract", "write_control"),
    "emit_json": ("src.interfaces.cli.cli_runtime", "emit_json"),
    "_add_local_write_flags": ("src.interfaces.cli.ledger_write_safety", "add_write_flags"),
    "_lifecycle_receipt_enabled_accounts": ("src.interfaces.cli.option_positions_lifecycle", "lifecycle_receipt_enabled_accounts"),
    "_lifecycle_dispatch_write_applied": ("src.interfaces.cli.option_positions_lifecycle", "lifecycle_dispatch_write_applied"),
    "_parse_json_object_arg": ("src.interfaces.cli.option_positions_write", "parse_json_object_arg"),
    "_print_store_inspect_text": ("src.interfaces.cli.option_positions_query", "print_store_inspect_text"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is not None:
        module_name, attr_name = target
        return getattr(import_module(module_name), attr_name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _lazy_dep(name: str) -> Any:
    if name in globals():
        return globals()[name]
    return __getattr__(name)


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


def _high_risk_write_control(args: argparse.Namespace, *, command_name: str) -> dict[str, bool]:
    """Resolve the write control for a high-risk subcommand, or exit before any write."""
    if (
        bool(getattr(args, "confirm", False)) or bool(getattr(args, "yes", False))
    ) and not bool(getattr(args, "apply", False)):
        raise SystemExit(f"{command_name} requires --apply together with --confirm or --yes")
    control = _lazy_dep("_resolve_write_control")(args, command_name=command_name, high_risk=True)
    if not control["write_requested"]:
        raise SystemExit(f"{command_name} requires --apply and --confirm or --yes")
    return control


def _json_or_text_format(args: argparse.Namespace) -> str:
    return str(getattr(args, "format", "") or "text")


def _register_spec_subset(sub: Any, top_names: set[str]) -> None:
    spec = _get_option_positions_spec()
    selected = tuple(act for act in spec.actions if act.name.split()[0] in top_names)
    populate_subparsers_from_actions(sub, spec, selected)


def _register_basic_ledger_parsers(sub: Any) -> None:
    _register_spec_subset(
        sub,
        {
            "list",
            "add",
            "buy-close",
            "assign",
            "exercise",
            "assigned-stock-sale",
            "events",
            "history",
            "assigned-stock",
            "attribution",
            "attribution-batch",
        },
    )


def _register_projection_parsers(sub: Any) -> None:
    _register_spec_subset(
        sub,
        {
            "rebuild",
            "projection-migration",
            "lot-identity-migration",
            "decision-projection",
            "inspect",
        },
    )


def _register_lifecycle_parsers(sub: Any) -> None:
    _register_spec_subset(sub, {"lifecycle"})


def _register_store_maintenance_parsers(sub: Any) -> None:
    _register_spec_subset(sub, {"store", "verify-projection", "void-event", "adjust-lot"})


def _register_combo_parsers(sub: Any) -> None:
    _register_spec_subset(sub, {"combo-inferences"})


def _register_auto_close_parser(sub: Any) -> None:
    _register_spec_subset(sub, {"auto-close-expired"})


def _store_inspect_data_config(args: argparse.Namespace, *, base: Path) -> tuple[Path, Path | None]:
    from src.interfaces.cli.option_positions_query import store_inspect_data_config

    return store_inspect_data_config(args, base=base, deps=sys.modules[__name__])


def _run_lot_parity_probe_for_report(*, repo: Any, ledger_store: dict[str, object]) -> dict[str, Any]:
    from src.interfaces.cli.option_positions_maintenance import run_lot_parity_probe_for_report

    return run_lot_parity_probe_for_report(repo=repo, ledger_store=ledger_store, deps=sys.modules[__name__])


def resolve_option_positions_repo(*, read_only: bool = False, **kwargs: Any) -> tuple[Path, Any]:
    """Resolve the query or controlled-write ledger for the selected command."""
    if read_only:
        return _lazy_dep("open_position_query_ledger_from_data_config")(**kwargs)
    return _lazy_dep("open_position_ledger_from_runtime_config")(**kwargs)


def _resolve_write_controls(args: argparse.Namespace) -> tuple[str, dict[str, dict[str, bool]]]:
    write_controls: dict[str, dict[str, bool]] = {}
    write_control_key = str(args.cmd)
    if args.cmd == "decision-projection" and getattr(args, "decision_projection_cmd", None) == "apply":
        write_control_key = "decision-projection:apply"
        write_controls[write_control_key] = _high_risk_write_control(
            args,
            command_name="option-positions decision-projection apply",
        )
    elif args.cmd == "projection-migration" and getattr(args, "projection_migration_cmd", None) in {
        "apply",
        "activate",
        "deactivate",
    }:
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
            and getattr(args, "receipt_cmd", None) in {"reconcile", "dispatch"}
        )
        or (
            getattr(args, "lifecycle_cmd", None) == "migration"
            and getattr(args, "migration_cmd", None) == "apply"
        )
    ):
        lifecycle_command = str(args.lifecycle_cmd)
        if lifecycle_command == "receipts":
            lifecycle_command = f"receipts:{str(args.receipt_cmd)}"
        if lifecycle_command == "migration":
            lifecycle_command = f"migration:{str(args.migration_cmd)}"
        write_control_key = f"lifecycle:{lifecycle_command}"
        if (
            lifecycle_command != "confirm-expired"
            and (bool(getattr(args, "confirm", False)) or bool(getattr(args, "yes", False)))
            and not bool(getattr(args, "apply", False))
        ):
            raise SystemExit(
                "option-positions lifecycle "
                + lifecycle_command.replace(":", " ")
                + " requires --apply together with --confirm or --yes"
            )
        write_controls[write_control_key] = _lazy_dep("_resolve_write_control")(
            args,
            command_name="option-positions lifecycle " + lifecycle_command.replace(":", " "),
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
        write_controls[args.cmd] = _lazy_dep("_resolve_write_control")(
            args,
            command_name=f"option-positions {args.cmd}",
            high_risk=True,
        )
    elif args.cmd == "rebuild":
        write_controls[args.cmd] = _lazy_dep("_resolve_write_control")(
            args,
            command_name="option-positions rebuild",
            high_risk=False,
        )
    return write_control_key, write_controls


def main(argv: list[str] | None = None) -> int:
    ap = build_standalone_parser(
        _get_option_positions_spec(),
        description="Manage position lots via trade events",
    )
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
                    AgentToolError(
                        code="INPUT_ERROR",
                        message=err_buf.getvalue().strip() or "invalid option-positions arguments",
                    ),
                    tool_name="option-positions",
                    exit_code=2,
                )
        args = apply_json_mode_to_namespace(args)
        if hasattr(args, "format"):
            args.format = "json"
    else:
        args = apply_json_mode_to_namespace(ap.parse_args(argv))

    deps = sys.modules[__name__]
    base = Path(__file__).resolve().parents[3]

    if args.cmd in {"store", "assigned-stock", "attribution", "events", "history", "inspect", "list"}:
        from src.interfaces.cli.option_positions_query import handle_pre_repo_query

        handled = handle_pre_repo_query(args, base=base, json_flag=json_flag, deps=deps)
        if handled is not None:
            return handled

    if args.cmd == "attribution-batch":
        from src.interfaces.cli.option_positions_write import handle_attribution_batch

        return handle_attribution_batch(args, base=base, json_flag=json_flag, deps=deps)

    if args.cmd == "auto-close-expired":
        from src.interfaces.cli.option_positions_lifecycle import handle_auto_close_expired

        return handle_auto_close_expired(args, deps=deps)

    write_control_key, write_controls = _resolve_write_controls(args)
    write_cmd = bool(write_controls.get(write_control_key, {}).get("write_requested", False))
    data_config_path = _lazy_dep("resolve_position_data_config_path")(base=base, data_config=args.data_config)
    ambiguous_resolution = args.cmd == "lifecycle" and args.lifecycle_cmd == "resolve-ambiguous"
    if write_cmd and not ambiguous_resolution:
        guard = _lazy_dep("_guard_write")(
            data_config=data_config_path,
            args=args,
            as_json=(str(getattr(args, "format", "") or "") == "json"),
        )
        if guard is None:
            return 2

    if ambiguous_resolution:
        from src.interfaces.cli.option_positions_lifecycle import handle_resolve_ambiguous

        return handle_resolve_ambiguous(
            args,
            base=base,
            control=write_controls["lifecycle:resolve-ambiguous"],
            deps=deps,
        )

    if args.cmd in {"decision-projection", "lot-identity-migration", "projection-migration"}:
        from src.interfaces.cli.option_positions_maintenance import handle_pre_repo_migration

        handled = handle_pre_repo_migration(
            args,
            base=base,
            data_config_path=data_config_path,
            deps=deps,
        )
        if handled is not None:
            return handled

    _data_config, repo = resolve_option_positions_repo(
        base=base,
        cfg=None,
        data_config=args.data_config,
        runtime_root=_lazy_dep("_runtime_root_arg")(args),
        read_only=args.cmd in {"list", "events", "history", "inspect"},
    )
    state_base = Path(str(_data_config)).resolve().parent
    ledger_store = _lazy_dep("ledger_store_payload")(_data_config, repo)

    if args.cmd in {"list", "events", "history", "inspect", "combo-inferences"}:
        from src.interfaces.cli.option_positions_query import handle_repo_query

        handled = handle_repo_query(
            args,
            repo=repo,
            state_base=state_base,
            ledger_store=ledger_store,
            json_flag=json_flag,
            deps=deps,
        )
        if handled is not None:
            return handled

    if args.cmd in {"add", "buy-close", "assign", "exercise", "assigned-stock-sale", "void-event", "adjust-lot"}:
        from src.interfaces.cli.option_positions_write import handle_repo_write

        handled = handle_repo_write(
            args,
            base=base,
            repo=repo,
            ledger_store=ledger_store,
            write_controls=write_controls,
            deps=deps,
        )
        if handled is not None:
            return handled

    if args.cmd == "lifecycle":
        from src.interfaces.cli.option_positions_lifecycle import handle_lifecycle

        return handle_lifecycle(
            args,
            base=base,
            repo=repo,
            ledger_store=ledger_store,
            write_controls=write_controls,
            json_flag=json_flag,
            deps=deps,
        )

    if args.cmd in {"rebuild", "verify-projection"}:
        from src.interfaces.cli.option_positions_maintenance import handle_repo_maintenance

        handled = handle_repo_maintenance(
            args,
            repo=repo,
            state_base=state_base,
            ledger_store=ledger_store,
            write_controls=write_controls,
            json_flag=json_flag,
            deps=deps,
        )
        if handled is not None:
            return handled

    raise SystemExit("unknown cmd")


if __name__ == "__main__":
    raise SystemExit(main())
