from __future__ import annotations

import argparse
from typing import Any, Callable

from src.application.account_management import add_account, edit_account, list_accounts, remove_account
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.interfaces.cli.cli_runtime import (
    ensure_write_contract_fields,
    is_json_mode,
    resolve_effective_rebuild_runtime_root,
)
from src.interfaces.cli.setup_ops import add_symbol_policy_arguments, symbol_policies_from_args


def add_account_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.accounts_config import get_accounts_spec

    build_group_subparser(subparsers, get_accounts_spec())


def _enforce_write_gate(args: argparse.Namespace) -> None:
    if not bool(getattr(args, "apply", False)):
        return
    if not bool(getattr(args, "confirm", False)):
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message=f"--confirm is required for accounts {args.accounts_command} --apply",
            hint="Run without --apply to preview, then retry with --apply --confirm.",
        )


def handle_account_command(
    args: argparse.Namespace,
    *,
    add_account_fn: Callable[..., dict[str, Any]] = add_account,
    edit_account_fn: Callable[..., dict[str, Any]] = edit_account,
    remove_account_fn: Callable[..., dict[str, Any]] = remove_account,
    list_accounts_fn: Callable[..., dict[str, Any]] = list_accounts,
) -> dict[str, Any]:
    if args.accounts_command == "list":
        return build_response(tool_name="accounts.list", ok=True,
                              data=list_accounts_fn(market=args.market, config_path=args.config_path))
    _enforce_write_gate(args)
    apply = bool(getattr(args, "apply", False))
    rebuild_runtime_root = resolve_effective_rebuild_runtime_root(getattr(args, "rebuild_runtime_root", None))
    require_sha = is_json_mode()
    if args.accounts_command == "add":
        if args.futu_acc_id and not getattr(args, "trd_env", None):
            raise AgentToolError(code="INPUT_ERROR", message="new account requires --trd-env REAL|SIMULATE")
        selected = getattr(args, "symbols", None)
        policies = symbol_policies_from_args(args, symbols={args.market: selected}, markets=[args.market])
        if not selected:
            policies = None
        add_kwargs: dict[str, Any] = {
            "market": args.market,
            "account_label": args.account_label,
            "account_type": args.account_type,
            "symbols": selected,
            "symbol_policies": policies,
            "config_path": args.config_path,
            "futu_acc_id": args.futu_acc_id,
            "futu_host": args.futu_host,
            "futu_port": args.futu_port,
            "trd_env": getattr(args, "trd_env", None),
            "rebuild_runtime_root": rebuild_runtime_root,
            "apply": apply,
            "expected_source_sha256": getattr(args, "expected_source_sha256", None),
        }
        if add_account_fn is add_account and require_sha:
            add_kwargs["require_expected_source_sha256"] = True
        data = add_account_fn(**add_kwargs)
        if require_sha and isinstance(data, dict):
            summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
            data = ensure_write_contract_fields(
                data,
                before_summary=summary.get("before_account"),
                after_summary=summary.get("after_account"),
            )
        return build_response(tool_name="accounts.add", ok=True, data=data)

    if args.accounts_command == "edit":
        edit_kwargs: dict[str, Any] = {
            "market": args.market,
            "account_label": args.account_label,
            "config_path": args.config_path,
            "account_type": args.account_type,
            "futu_acc_id": args.futu_acc_id,
            "futu_host": args.futu_host,
            "futu_port": args.futu_port,
            "trd_env": getattr(args, "trd_env", None),
            "rebuild_runtime_root": rebuild_runtime_root,
            "apply": apply,
            "expected_source_sha256": getattr(args, "expected_source_sha256", None),
        }
        if edit_account_fn is edit_account and require_sha:
            edit_kwargs["require_expected_source_sha256"] = True
        data = edit_account_fn(**edit_kwargs)
        if require_sha and isinstance(data, dict):
            summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
            data = ensure_write_contract_fields(
                data,
                before_summary=summary.get("before_account"),
                after_summary=summary.get("after_account"),
            )
        return build_response(tool_name="accounts.edit", ok=True, data=data)

    if args.accounts_command == "remove":
        remove_kwargs: dict[str, Any] = {
            "market": args.market,
            "account_label": args.account_label,
            "config_path": args.config_path,
            "rebuild_runtime_root": rebuild_runtime_root,
            "apply": apply,
            "expected_source_sha256": getattr(args, "expected_source_sha256", None),
        }
        if remove_account_fn is remove_account and require_sha:
            remove_kwargs["require_expected_source_sha256"] = True
        data = remove_account_fn(**remove_kwargs)
        if require_sha and isinstance(data, dict):
            summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
            data = ensure_write_contract_fields(
                data,
                before_summary=summary.get("before_account"),
                after_summary=summary.get("after_account"),
            )
        return build_response(tool_name="accounts.remove", ok=True, data=data)

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported accounts command: {args.accounts_command}")
