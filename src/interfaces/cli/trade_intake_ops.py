"""Trade-intake CLI adaptation without loading other long-lived workflows."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from src.application.runtime_paths import repo_base
from src.interfaces.cli.command_environment import command_environment


def _run_trade_intake_cli(argv: list[str]) -> int | None:
    parser = argparse.ArgumentParser(prog="om")
    run = parser.add_subparsers(dest="command", required=True).add_parser("run")
    add_trade_intake_command(run.add_subparsers(dest="run_command", required=True))
    try:
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            args = parser.parse_args(argv)
    except SystemExit:
        # The full CLI owns help (including abbreviations) and invalid usage,
        # preserving its environment/error ordering before argparse exits.
        return None
    try:
        with command_environment(argv, repo_root=repo_base(), discover_local=True):
            from src.application.trades.process_supervisor import run_trade_intake_process

            return int(run_trade_intake_process(_trade_intake_argv(args)))
    except AgentToolError as err:
        return _print_error(err)
    except ValueError as exc:
        return _print_error(AgentToolError(code="CONFIG_ERROR", message=str(exc)))


def _print_error(err: AgentToolError) -> int:
    print(json.dumps(build_response(tool_name="om", ok=False, error=build_error_payload(err)),
                     ensure_ascii=False, indent=2))
    return 2


def add_trade_intake_command(run_sub: Any) -> None:
    from src.interfaces.cli.command_spec import add_action_arguments
    from src.interfaces.cli.specs.run import get_trade_intake_action

    action = get_trade_intake_action()
    trade_intake = run_sub.add_parser(action.name, help=action.help or action.description)
    add_action_arguments(trade_intake, action)


def _trade_intake_argv(args: argparse.Namespace) -> list[str]:
    intake_argv: list[str] = ["--config", str(args.config)]
    if getattr(args, "action", "listen") != "listen":
        intake_argv.append(args.action)
    for name in ("effective_from_ms", "actor", "manifest", "backup_path"):
        value = getattr(args, name, None)
        if value is not None:
            intake_argv.extend(["--" + name.replace("_", "-"), str(value)])
    if getattr(args, "writers_stopped", False):
        intake_argv.append("--writers-stopped")
    if args.data_config:
        intake_argv.extend(["--data-config", str(args.data_config)])
    if args.runtime_root:
        intake_argv.extend(["--runtime-root", str(args.runtime_root)])
    if args.mode:
        intake_argv.extend(["--mode", str(args.mode)])
    if args.confirm:
        intake_argv.append("--confirm")
    if args.yes:
        intake_argv.append("--yes")
    if args.state_path:
        intake_argv.extend(["--state-path", str(args.state_path)])
    if args.audit_path:
        intake_argv.extend(["--audit-path", str(args.audit_path)])
    if args.status_path:
        intake_argv.extend(["--status-path", str(args.status_path)])
    if args.host:
        intake_argv.extend(["--host", str(args.host)])
    if args.port:
        intake_argv.extend(["--port", str(args.port)])
    if args.once:
        intake_argv.append("--once")
    if args.deal_json:
        intake_argv.extend(["--deal-json", str(args.deal_json)])
    if args.execution_file:
        intake_argv.extend(["--execution-file", str(args.execution_file)])
    if args.inbox_id:
        intake_argv.extend(["--inbox-id", str(args.inbox_id)])
    if args.recover_skipped:
        intake_argv.append("--recover-skipped")
    if args.expected_recovery_hash:
        intake_argv.extend(["--expected-recovery-hash", str(args.expected_recovery_hash)])
    if args.retry_failed:
        intake_argv.append("--retry-failed")
    if args.reconcile_state:
        intake_argv.append("--reconcile-state")
    if args.compensate_receipts:
        intake_argv.append("--compensate-receipts")
        intake_argv.extend(
            ["--compensation-reason", str(args.compensation_reason)]
        )
    if args.account:
        intake_argv.extend(["--account", str(args.account)])
    for deal_id in args.deal_id or []:
        intake_argv.extend(["--deal-id", str(deal_id)])
    if args.expected_payload_hash:
        intake_argv.extend(
            ["--expected-payload-hash", str(args.expected_payload_hash)]
        )
    if args.apply:
        intake_argv.append("--apply")
    if args.dry_run:
        intake_argv.append("--dry-run")
    return intake_argv


def handle_trade_inbox_compact_command(args: argparse.Namespace) -> int:
    """Preview or apply guarded legacy compaction for trade_inbox_evidence."""
    from pathlib import Path
    import sqlite3
    from src.application.ledger.queries import resolve_position_ledger_sqlite_path
    from src.application.ledger.store_resolution import LEDGER_DB_RELATIVE_PATH
    from src.application.runtime_paths import resolve_runtime_root
    from src.application.trades.inbox_compaction import compact_trade_inbox_evidence

    if args.apply and args.dry_run:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "--dry-run cannot be combined with --apply",
                    "dry_run": True,
                    "write_applied": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if args.confirm and not args.apply:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "--confirm requires --apply",
                    "dry_run": True,
                    "write_applied": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    if args.apply and not args.confirm:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "trade-inbox-compact --apply requires --confirm",
                    "dry_run": False,
                    "write_applied": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2

    base = repo_base()
    explicit_rr = args.runtime_root
    cfg_path: Path | None = None
    cfg: dict[str, Any] | None = None
    try:
        if args.config:
            cfg_path = Path(args.config)
            if not cfg_path.is_absolute():
                cfg_path = (base / cfg_path).resolve()
            loaded_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if not isinstance(loaded_cfg, dict):
                raise ValueError("config file must contain a JSON object")
            cfg = loaded_cfg
        if args.config or args.data_config:
            resolved_rr = (
                Path(explicit_rr).expanduser().resolve()
                if explicit_rr is not None
                else None
            )
            ledger_path = resolve_position_ledger_sqlite_path(
                base=resolved_rr or (cfg_path.parent if cfg_path is not None else base),
                cfg=cfg,
                data_config=args.data_config,
                config_path=cfg_path,
                runtime_root=resolved_rr,
            )
        else:
            rr = resolve_runtime_root(repo_root=base, runtime_root=explicit_rr)
            ledger_path = (rr.runtime_root / LEDGER_DB_RELATIVE_PATH).resolve()

        result = compact_trade_inbox_evidence(
            ledger_sqlite_path=ledger_path,
            apply=bool(args.apply),
            confirm=bool(args.confirm),
            backup_path=args.backup_path,
        )
    except (ValueError, FileNotFoundError, OSError, sqlite3.Error, RuntimeError) as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "can_apply": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "dry_run": not bool(args.apply),
                    "write_applied": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if bool(result.get("ok")) else 2
