"""Native CLI command for previewing and applying withdrawal reserve corrections."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.agent_tools.withdrawals import handle as withdrawal_correct_handle
from src.application.write_contract import attach_write_contract
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_withdrawal_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser("withdrawals", help="manage withdrawal reservation corrections")
    sub = parser.add_subparsers(dest="withdrawals_command", required=True)
    correct = sub.add_parser("correct", help="preview or apply a withdrawal reservation correction")
    correct.add_argument("--config-key", choices=("us", "hk"), default=None)
    correct.add_argument("--config-path", "--config", dest="config_path", default=None)
    correct.add_argument("--account", required=True)
    correct.add_argument("--record-id", required=True)
    correct.add_argument("--action", required=True, choices=("settle", "restore", "cancel"))
    correct.add_argument("--flow-id", action="append", dest="flow_ids", default=None)
    correct.add_argument("--reason", required=True)
    correct.add_argument("--actor", required=True)
    correct.add_argument("--expected-hash", default=None)
    correct.add_argument("--operation-id", default=None)
    correct.add_argument("--apply", action="store_true")
    correct.add_argument("--confirm", action="store_true")
    correct.add_argument("--format", choices=("text", "json"), default="json")


def handle_withdrawal_command(args: argparse.Namespace) -> int:
    if args.withdrawals_command != "correct":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported withdrawals command: {args.withdrawals_command}")

    apply_flag = bool(args.apply)
    confirm_flag = bool(args.confirm)
    if apply_flag and not confirm_flag:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="withdrawals correct --apply requires --confirm, --expected-hash, and --operation-id",
            hint="Run without --apply to preview first, then retry with --apply --confirm --expected-hash <hash> --operation-id <id>.",
        )
    if confirm_flag and not apply_flag:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="withdrawals correct requires --apply together with --confirm",
        )
    commit_requested = apply_flag and confirm_flag
    if commit_requested and (not str(args.expected_hash or "").strip() or not str(args.operation_id or "").strip()):
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="withdrawals correct --apply --confirm requires both --expected-hash and --operation-id",
        )

    # Preview mode NEVER forwards expected_hash or operation_id into the correction service.
    payload: dict[str, Any] = {
        "account": args.account,
        "record_id": args.record_id,
        "action": args.action,
        "flow_ids": list(args.flow_ids or []),
        "reason": args.reason,
        "actor": args.actor,
        "confirm": commit_requested,
    }
    if args.config_key:
        payload["config_key"] = args.config_key
    if args.config_path:
        payload["config_path"] = args.config_path
    if commit_requested:
        payload["expected_hash"] = str(args.expected_hash).strip()
        payload["operation_id"] = str(args.operation_id).strip()

    try:
        result, warnings, meta = withdrawal_correct_handle(payload)
    except ValueError as exc:
        msg = str(exc)
        lowered = msg.lower()
        code = (
            "STALE_PREVIEW"
            if ("hash" in lowered or "preview changed" in lowered)
            else ("CONFLICT_ERROR" if ("operation" in lowered or "conflict" in lowered) else "INPUT_ERROR")
        )
        raise AgentToolError(code=code, message=msg) from exc

    applied = bool(result.get("applied")) if isinstance(result, dict) else False
    before_summary = result.get("before") if isinstance(result, dict) and isinstance(result.get("before"), dict) else None
    after_summary = result.get("after") if isinstance(result, dict) and isinstance(result.get("after"), dict) else None
    contracted = attach_write_contract(
        dict(result) if isinstance(result, dict) else {"result": result},
        dry_run=not commit_requested,
        write_applied=applied,
        audit_id=(str(args.operation_id).strip() if commit_requested else None),
        generate_audit_id=False,
        rollback_hint="inspect withdrawal_reserve SQLite audit trail before issuing a compensating correction",
        before_summary=before_summary or {"record_id": args.record_id, "account": args.account},
        after_summary=after_summary or {"action": args.action, "applied": applied},
    )
    envelope = build_response(
        tool_name="withdrawals.correct",
        ok=True,
        data=contracted,
        warnings=warnings,
        meta=meta,
    )
    if args.format == "json" or is_json_mode():
        return emit_json(envelope)
    sys.stdout.write(json.dumps(contracted, ensure_ascii=False, indent=2) + "\n")
    return 0


__all__ = ["add_withdrawal_commands", "handle_withdrawal_command"]
