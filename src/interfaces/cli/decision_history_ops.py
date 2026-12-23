"""Operator-controlled legacy history import and authorized decision-history read."""
import json
import sys
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.decision_history_import import apply_history_import, preview_history_import
from src.application.runtime_paths import resolve_runtime_root
from src.interfaces.cli.cli_runtime import emit_json, ensure_write_contract_fields, is_json_mode


def add_decision_history_commands(subparsers):
    parser = subparsers.add_parser("decision-history", help="decision history query and migration")
    commands = parser.add_subparsers(dest="history_command", required=True)
    read = commands.add_parser("read", help="read immutable decision history with scope verification")
    read.add_argument("--account", required=True)
    read.add_argument("--market", required=True, choices=("US", "HK", "us", "hk"))
    read.add_argument("--start-date", required=True)
    read.add_argument("--end-date", required=True)
    read.add_argument("--symbol", default=None)
    read.add_argument("--futu-account-id", default=None)
    read.add_argument("--broker-id", default=None)
    read.add_argument("--broker-account-id", default=None)
    read.add_argument("--trade-env", default=None)
    read.add_argument("--cursor", default=None)
    read.add_argument("--limit", type=int, default=10)
    read.add_argument("--reference-json", default=None)
    read.add_argument("--config-key", choices=("us", "hk"), default=None)
    read.add_argument("--config-path", "--config", dest="config_path", default=None)
    read.add_argument("--format", choices=("text", "json"), default="json")

    imp = commands.add_parser("import", help="preview verified legacy JSON import; writes only with --apply and --preview-hash")
    imp.add_argument("--account", required=True)
    imp.add_argument("--market", required=True, choices=("US", "HK", "us", "hk"))
    imp.add_argument("--apply", action="store_true")
    imp.add_argument("--preview-hash")


def handle_decision_history_command(args, *, repo_base_fn):
    if getattr(args, "history_command", "import") == "read":
        from src.application.agent_tools.decision_history import _read as read_history_tool

        if args.limit is not None and not 1 <= int(args.limit) <= 50:
            raise AgentToolError(code="INPUT_ERROR", message="--limit must be between 1 and 50")
        payload: dict[str, Any] = {
            "account": args.account,
            "market": args.market,
            "start_date": args.start_date,
            "end_date": args.end_date,
            "limit": int(args.limit),
        }
        for key in (
            "symbol",
            "futu_account_id",
            "broker_id",
            "broker_account_id",
            "trade_env",
            "cursor",
            "config_key",
            "config_path",
        ):
            val = getattr(args, key, None)
            if val is not None:
                payload[key] = val
        if getattr(args, "reference_json", None):
            try:
                ref = json.loads(args.reference_json)
            except ValueError as exc:
                raise AgentToolError(code="INPUT_ERROR", message=f"invalid --reference-json: {exc}") from exc
            if not isinstance(ref, dict):
                raise AgentToolError(code="INPUT_ERROR", message="--reference-json must decode to a JSON object")
            payload["reference"] = ref
        data, warnings, meta = read_history_tool(payload)
        envelope = build_response(
            tool_name="decision_history.read",
            ok=True,
            data=data,
            warnings=warnings,
            meta=meta,
        )
        if args.format == "json" or is_json_mode():
            return emit_json(envelope)
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        return 0

    base = resolve_runtime_root(repo_root=repo_base_fn()).runtime_root
    try:
        if args.apply:
            if not args.preview_hash:
                raise ValueError("--apply requires --preview-hash from a reviewed preview")
            result = apply_history_import(base=base, account=args.account, market=args.market, preview_hash=args.preview_hash)
        else:
            if args.preview_hash:
                raise ValueError("--preview-hash requires --apply")
            result = preview_history_import(base=base, account=args.account, market=args.market)
    except (ValueError, OSError) as exc:
        raise AgentToolError(code="HISTORY_IMPORT_ERROR", message=str(exc)) from exc
    if is_json_mode() and isinstance(result, dict):
        already_applied = bool(result.get("already_applied", False))
        readback = result.get("readback")
        write_applied = bool(args.apply and not already_applied and readback == "passed")
        rows = result.get("rows") if isinstance(result.get("rows"), list) else []
        result = ensure_write_contract_fields(
            result,
            before_summary={
                "account": result.get("account", args.account),
                "market": result.get("market", args.market),
                "target_state": result.get("target_state"),
                "ready_count": result.get("ready_count"),
            },
            after_summary={
                "ready_count": result.get("ready_count"),
                "applied_count": result.get("applied_count", 0),
                "readback": readback,
                "already_applied": already_applied,
                "row_count": len(rows),
            },
        )
        result["dry_run"] = not bool(args.apply)
        result["write_applied"] = write_applied
        result["audit_id"] = str(result["preview_hash"]) if write_applied and result.get("preview_hash") else None
        result["backup_path"] = None
        result["rollback_hint"] = None
    return emit_json(result)
