from __future__ import annotations

import argparse
import json
import sys
from importlib import import_module
from pathlib import Path

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from src.application.agent_tool_config import repo_base, write_tools_enabled
from src.application.settings import bootstrap_process_env

_CLI_SYMBOL_MODULES = {
    "src.application.account_management": ('add_account', 'edit_account', 'remove_account',),
    "src.application.tool_execution": ('build_tool_manifest', 'execute_tool',),
}
_CLI_SYMBOL_OWNERS = {name: module for module, names in _CLI_SYMBOL_MODULES.items() for name in names}


def __getattr__(name: str):
    module = _CLI_SYMBOL_OWNERS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def _lazy_cli_symbol(name: str):
    # Resolve through the module namespace so callers can still replace a dependency.
    if name in globals():
        return globals()[name]
    return __getattr__(name)


def dumps_json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def add_gateway_commands(parser: argparse.ArgumentParser, *, command_dest: str = "command") -> None:
    sub = parser.add_subparsers(dest=command_dest, required=True)
    sub.add_parser("spec", help="print public tool manifest")

    run_parser = sub.add_parser("run", help="run one public tool and print JSON envelope")
    run_parser.add_argument("--tool", required=True)
    run_parser.add_argument("--input-json", default="{}")
    run_parser.add_argument("--input-file", default=None, help="optional JSON file; overrides --input-json")
    run_parser.add_argument("--env-file", default=None, help="explicit env file to load before running the tool")
    run_parser.add_argument("--no-local-env-file", action="store_true", help="do not auto-load .env/options-monitor.env")

    add_account_parser = sub.add_parser("add-account", help="append one account to authoritative config.yaml")
    add_account_parser.add_argument("--market", required=True, choices=("us", "hk"))
    add_account_parser.add_argument("--account-label", required=True)
    add_account_parser.add_argument("--account-type", required=True, choices=("futu",))
    add_account_parser.add_argument("--config-yaml", "--config-path", dest="config_path", default=None)
    add_account_parser.add_argument("--rebuild-runtime-root", default=None)
    add_account_parser.add_argument("--futu-acc-id", default=None)
    add_account_parser.add_argument("--futu-host", default=None)
    add_account_parser.add_argument("--futu-port", type=int, default=None)
    add_account_parser.add_argument("--dry-run", action="store_true", help="validate and preview the mutation without writing")
    add_account_parser.add_argument("--confirm", action="store_true", help="required with OM_AGENT_ENABLE_WRITE_TOOLS=true for writes")

    edit_account_parser = sub.add_parser("edit-account", help="edit one existing account in authoritative config.yaml")
    edit_account_parser.add_argument("--market", required=True, choices=("us", "hk"))
    edit_account_parser.add_argument("--account-label", required=True)
    edit_account_parser.add_argument("--config-yaml", "--config-path", dest="config_path", default=None)
    edit_account_parser.add_argument("--rebuild-runtime-root", default=None)
    edit_account_parser.add_argument("--account-type", default=None, choices=("futu",))
    edit_account_parser.add_argument("--futu-acc-id", default=None)
    edit_account_parser.add_argument("--futu-host", default=None)
    edit_account_parser.add_argument("--futu-port", type=int, default=None)
    edit_account_parser.add_argument("--dry-run", action="store_true", help="validate and preview the mutation without writing")
    edit_account_parser.add_argument("--confirm", action="store_true", help="required with OM_AGENT_ENABLE_WRITE_TOOLS=true for writes")

    remove_account_parser = sub.add_parser("remove-account", help="remove one account from authoritative config.yaml")
    remove_account_parser.add_argument("--market", required=True, choices=("us", "hk"))
    remove_account_parser.add_argument("--account-label", required=True)
    remove_account_parser.add_argument("--config-yaml", "--config-path", dest="config_path", default=None)
    remove_account_parser.add_argument("--rebuild-runtime-root", default=None)
    remove_account_parser.add_argument("--dry-run", action="store_true", help="validate and preview the mutation without writing")
    remove_account_parser.add_argument("--confirm", action="store_true", help="required with OM_AGENT_ENABLE_WRITE_TOOLS=true for writes")


def parse_args(argv: list[str] | None = None, *, prog: str | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=prog, description="options-monitor public local Tool Gateway tools")
    add_gateway_commands(parser)
    return parser.parse_args(argv)


def _load_input_payload(args: argparse.Namespace) -> dict:
    try:
        if args.input_file:
            payload = json.loads(Path(args.input_file).read_text(encoding="utf-8"))
        else:
            raw = str(args.input_json or "{}").strip() or "{}"
            payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("tool input must be a JSON object")
        return payload
    except (OSError, ValueError) as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc


def _enforce_account_write_gate(args: argparse.Namespace) -> None:
    if bool(args.dry_run):
        return
    if not write_tools_enabled():
        raise AgentToolError(
            code="PERMISSION_DENIED",
            message=f"{args.command} write mode is disabled",
            hint="Set OM_AGENT_ENABLE_WRITE_TOOLS=true and pass --confirm, or pass --dry-run to preview without writing.",
        )
    if not bool(args.confirm):
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message=f"--confirm is required for {args.command} writes",
            hint="Run with --dry-run first, then retry with --confirm only when the config write is intended.",
        )


def _should_bootstrap_process_env(actual_argv: list[str]) -> bool:
    if "--no-local-env-file" in actual_argv:
        return False
    if "--env-file" in actual_argv:
        return False
    return True


def _bootstrap_runtime_env_from_args(args: argparse.Namespace) -> None:
    if not getattr(args, "env_file", None):
        return
    bootstrap_process_env(
        repo_root=repo_base(),
        env_file=getattr(args, "env_file", None),
        include_local_env_file=not bool(getattr(args, "no_local_env_file", False)),
    )


def main(argv: list[str] | None = None, *, discover_local: bool = False, prog: str | None = None) -> int:
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    if (argv is None or discover_local) and _should_bootstrap_process_env(actual_argv):
        bootstrap_process_env(repo_root=repo_base(), include_local_env_file=True)
    args = parse_args(actual_argv, prog=prog)
    _bootstrap_runtime_env_from_args(args)
    if args.command == "spec":
        sys.stdout.write(dumps_json(_lazy_cli_symbol("build_tool_manifest")()))
        return 0
    try:
        if args.command == "add-account":
            _enforce_account_write_gate(args)
            result = _lazy_cli_symbol("add_account")(
                market=str(args.market),
                account_label=str(args.account_label),
                account_type=str(args.account_type),
                config_path=args.config_path,
                futu_acc_id=args.futu_acc_id,
                futu_host=args.futu_host,
                futu_port=args.futu_port,
                rebuild_runtime_root=args.rebuild_runtime_root,
                dry_run=bool(args.dry_run),
            )
            sys.stdout.write(dumps_json(build_response(tool_name="add-account", ok=True, data=result)))
            return 0
        if args.command == "edit-account":
            _enforce_account_write_gate(args)
            result = _lazy_cli_symbol("edit_account")(
                market=str(args.market),
                account_label=str(args.account_label),
                config_path=args.config_path,
                account_type=args.account_type,
                futu_acc_id=args.futu_acc_id,
                futu_host=args.futu_host,
                futu_port=args.futu_port,
                rebuild_runtime_root=args.rebuild_runtime_root,
                dry_run=bool(args.dry_run),
            )
            sys.stdout.write(dumps_json(build_response(tool_name="edit-account", ok=True, data=result)))
            return 0
        if args.command == "remove-account":
            _enforce_account_write_gate(args)
            result = _lazy_cli_symbol("remove_account")(
                market=str(args.market),
                account_label=str(args.account_label),
                config_path=args.config_path,
                rebuild_runtime_root=args.rebuild_runtime_root,
                dry_run=bool(args.dry_run),
            )
            sys.stdout.write(dumps_json(build_response(tool_name="remove-account", ok=True, data=result)))
            return 0
        payload = _load_input_payload(args)
        out = _lazy_cli_symbol("execute_tool")(str(args.tool), payload)
        sys.stdout.write(dumps_json(out))
        return 0 if out.get("ok") else 2
    except AgentToolError as err:
        sys.stdout.write(dumps_json(build_response(tool_name=str(args.command), ok=False, error=build_error_payload(err))))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
