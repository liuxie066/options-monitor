from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from src.application.research import run_research_collect
from src.application.runtime_paths import repo_base
from src.interfaces.cli.command_environment import command_environment


def add_research_commands(subparsers: Any) -> argparse.ArgumentParser:
    research = subparsers.add_parser("research", help="collect and archive Research evidence")
    commands = research.add_subparsers(dest="research_command", required=True)

    collect = commands.add_parser("collect", help="collect redacted evidence bundle")
    collect.add_argument("--scope", default="full", choices=("ledger", "candidate", "quality", "full"))
    collect.add_argument("--config-key", default=None, choices=("us", "hk"))
    collect.add_argument("--config-path", default=None)
    collect.add_argument("--accounts", nargs="*", default=None)
    collect.add_argument("--profile-path", default=None)
    collect.add_argument("--report-dir", default=None)
    collect.add_argument("--state-dir", default=None)
    collect.add_argument("--shared-state-dir", default=None)
    collect.add_argument("--accounts-root", default=None)
    collect.add_argument("--runs-root", default=None)
    collect.add_argument("--run-id", default=None)
    collect.add_argument("--run-dir", default=None)
    collect.add_argument("--runs-limit", type=int, default=None)
    collect.add_argument("--tail-limit", type=int, default=None)
    collect.add_argument("--max-run-age-minutes", type=int, default=None)
    collect.add_argument("--max-notification-chars", type=int, default=None)
    collect.add_argument("--output", default="handoff", choices=("handoff", "json", "both", "markdown", "md"))
    collect.add_argument("--scheduler-evidence-json", default=None)
    collect.add_argument("--scheduler-evidence-file", default=None)
    collect.add_argument("--trace-path", action="append", dest="trace_paths", default=None)
    collect.add_argument("--candidate-report-dir", default=None)
    collect.add_argument(
        "--ranking-limit", type=int, default=None, help="top candidate rows per report included in ranking evidence"
    )
    collect.add_argument("--include-healthcheck", action="store_true")
    collect.add_argument("--data-config", default=None)
    collect.add_argument("--timeout-sec", type=int, default=None)
    collect.add_argument("--output-dir", default=None)
    collect.add_argument("--current-dir", default=None)
    collect.add_argument("--write-outputs", action="store_true")
    collect.add_argument("--no-write-outputs", action="store_true")
    collect.add_argument("--confirm", action="store_true")

    storage_baseline = commands.add_parser(
        "storage-baseline", help="collect a payload-free read-only runtime storage and capacity baseline"
    )
    storage_baseline.add_argument("--runtime-root", required=True)
    storage_baseline.add_argument("--ledger-sqlite", default=None)
    storage_baseline.add_argument(
        "--history-report",
        dest="history_reports",
        action="append",
        default=None,
        help="prior compatible storage baseline JSON; repeat in chronological order",
    )
    storage_baseline.add_argument("--output", default=None)
    storage_baseline.add_argument("--allow-external-ledger", action="store_true")
    storage_baseline.add_argument("--overwrite", action="store_true")

    storage_gc = commands.add_parser(
        "storage-gc-preview", help="preview reachable and orphaned canonical scan blobs without deleting"
    )
    storage_gc.add_argument("--runtime-root", required=True)
    storage_gc.add_argument("--retired-only", action="store_true")

    gc_retire = commands.add_parser("storage-gc-retire", help="retire exact unreferenced blobs on a stopped runtime")
    gc_retire.add_argument("--runtime-root", required=True)
    gc_retire.add_argument("--expected-plan-sha256", required=True)
    gc_retire.add_argument("--receipt", type=Path, required=True)
    gc_retire.add_argument("--max-candidates", type=int, required=True)
    gc_retire.add_argument("--writers-stopped", action="store_true")
    gc_retire.add_argument("--confirm", action="store_true")

    cleanup = commands.add_parser(
        "storage-cleanup-preview", help="preview gated historical cleanup without moving or deleting data"
    )
    cleanup.add_argument("--runtime-root", required=True)
    cleanup.add_argument("--ledger-sqlite", default=None)
    cleanup.add_argument("--lifecycle-inventory", required=True)
    cleanup.add_argument("--quality-cutover-evidence", default=None)
    cleanup.add_argument("--backup-proof", default=None)
    cleanup.add_argument("--history-report", dest="history_reports", action="append", default=None)
    cleanup.add_argument("--allow-external-ledger", action="store_true")

    handoff = commands.add_parser("handoff", help="render handoff from a collected bundle")
    handoff.add_argument("--bundle", required=True)

    archive = commands.add_parser("archive", help="mirror remote Research evidence locally")
    archive_commands = archive.add_subparsers(dest="archive_command", required=True)
    inventory = archive_commands.add_parser("inventory", help="inspect the local remote-evidence archive")
    inventory.add_argument("--remote", default="prod")
    inventory.add_argument("--archive-root", default=None)

    pull = archive_commands.add_parser("pull", help="dry-run or rsync remote runtime evidence into local archive")
    pull.add_argument("--remote", default="prod")
    pull.add_argument("--archive-root", default=None)
    pull.add_argument(
        "--source-root", default=None, help="local or mounted runtime root; mutually exclusive with --ssh-target"
    )
    pull.add_argument("--ssh-target", default=None, help="ssh target such as deploy@host")
    pull.add_argument("--remote-runtime-root", default="/var/lib/options-monitor")
    pull.add_argument("--since-days", type=int, default=None)
    pull.add_argument("--run-id", dest="run_ids", action="append", default=None)
    pull.add_argument("--no-logs", action="store_true")
    pull.add_argument("--rsync-path", default="rsync")
    pull.add_argument(
        "--ssh-compression", action="store_true", help="bounded SSH transport compression; archive bytes unchanged"
    )
    pull.add_argument(
        "--no-fixed-shared", action="store_true", help="bounded mode: selected runs and referenced blobs only"
    )
    pull.add_argument("--existing-archive-root", default=None, help="read-only prior batch to reverify; never updated")
    pull.add_argument("--expected-source-host", default=None, help="required host identity for bounded SSH source")
    pull.add_argument(
        "--limits-file",
        default=None,
        help="explicit local bounded batch budget; requires new root, no logs and run IDs",
    )
    pull.add_argument("--write", action="store_true", help="execute rsync and write local sync/verify manifests")

    layout = archive_commands.add_parser("layout", help="show a canonical archive path without writing")
    layout.add_argument("--kind", choices=("research", "incidents", "maintenance"), required=True)
    layout.add_argument("--when", required=True)
    layout.add_argument("--batch-id", required=True)
    layout.add_argument("--market")
    layout.add_argument("--dataset")

    verify = archive_commands.add_parser(
        "verify", help="check local archive structure without changing source verification evidence"
    )
    verify.add_argument("--remote", default="prod")
    verify.add_argument("--archive-root", default=None)

    prune = archive_commands.add_parser(
        "prune-remote", help="guarded remote output-run cleanup after local archive verification"
    )
    prune.add_argument("--remote", default="prod")
    prune.add_argument("--archive-root", default=None)
    prune.add_argument("--ssh-target", required=True)
    prune.add_argument("--remote-repo-root", default="/opt/options-monitor/current")
    prune.add_argument("--remote-runtime-root", default="/var/lib/options-monitor")
    prune.add_argument("--keep-days", type=int, default=3)
    prune.add_argument("--keep-count", type=int, default=30)
    prune.add_argument("--no-logs", action="store_true")
    prune.add_argument("--confirm", action="store_true")
    restore = archive_commands.add_parser(
        "restore-batch", help="independently restore a bounded archive into a new local root"
    )
    restore.add_argument("--archive-root", required=True)
    restore.add_argument("--restore-root", required=True)
    restore.add_argument("--limits-file", required=True)
    retire = archive_commands.add_parser(
        "retire-batch", help="preview exact bounded archive runs after independent restore"
    )
    retire.add_argument("--archive-root", required=True)
    retire.add_argument("--restore-root", required=True)
    retire.add_argument("--limits-file", required=True)
    retire.add_argument("--source-root", default=None)
    retire.add_argument("--ssh-target", default=None)
    retire.add_argument("--source-repo-root", default=None)
    retire.add_argument("--remote-runtime-root", default="/var/lib/options-monitor")
    retire.add_argument("--expected-plan-sha256", default=None)
    retire.add_argument("--confirm", action="store_true")
    retire.add_argument(
        "--reference-check-sudo",
        action="store_true",
        help="explicit Linux-only sudo metadata observer; never automatic",
    )
    return research


def _load_scheduler_evidence(*, json_text: str | None, file_path: str | None) -> dict[str, Any] | None:
    raw = Path(file_path).read_text(encoding="utf-8") if file_path else json_text
    if not raw:
        return None
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise AgentToolError(code="INPUT_ERROR", message="scheduler evidence must be a JSON object")
    return payload


def _research_collect_payload(args: argparse.Namespace) -> dict[str, Any]:
    payload = {
        "scope": args.scope,
        "config_key": args.config_key,
        "config_path": args.config_path,
        "accounts": args.accounts,
        "profile_path": args.profile_path,
        "report_dir": args.report_dir,
        "state_dir": args.state_dir,
        "shared_state_dir": args.shared_state_dir,
        "accounts_root": args.accounts_root,
        "runs_root": args.runs_root,
        "run_id": args.run_id,
        "run_dir": args.run_dir,
        "runs_limit": args.runs_limit,
        "tail_limit": args.tail_limit,
        "max_run_age_minutes": args.max_run_age_minutes,
        "max_notification_chars": args.max_notification_chars,
        "output": args.output,
        "trace_paths": args.trace_paths,
        "candidate_report_dir": args.candidate_report_dir,
        "ranking_limit": args.ranking_limit,
        "include_healthcheck": bool(args.include_healthcheck),
        "data_config": args.data_config,
        "timeout_sec": args.timeout_sec,
        "research_output_dir": args.output_dir,
        "research_current_dir": args.current_dir,
        "write_outputs": bool(args.write_outputs),
        "confirm": bool(args.confirm),
    }
    if args.no_write_outputs:
        payload["write_outputs"] = False
    scheduler = _load_scheduler_evidence(json_text=args.scheduler_evidence_json, file_path=args.scheduler_evidence_file)
    if scheduler is not None:
        payload["scheduler_evidence"] = scheduler
    return {key: value for key, value in payload.items() if value not in (None, [])}


def handle_research_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path] = repo_base,
    research_collect_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if args.research_command == "storage-cleanup-preview":
        from src.application.research.historical_cleanup import build_historical_cleanup_preview

        data = build_historical_cleanup_preview(
            repo_root=repo_base_fn(),
            runtime_root=args.runtime_root,
            ledger_sqlite=args.ledger_sqlite,
            lifecycle_inventory=args.lifecycle_inventory,
            quality_cutover_evidence=args.quality_cutover_evidence,
            backup_proof=args.backup_proof,
            history_reports=args.history_reports,
            allow_external_ledger=bool(args.allow_external_ledger),
        )
        return build_response(tool_name="research.storage-cleanup-preview", ok=True, data=data)
    if args.research_command == "storage-gc-preview":
        from src.application.research.storage_baseline import preview_scan_blob_gc

        if args.retired_only:
            data = preview_scan_blob_gc(runtime_root=args.runtime_root, retired_only=True)
        else:
            data = preview_scan_blob_gc(runtime_root=args.runtime_root)
        return build_response(tool_name="research.storage-gc-preview", ok=True, data=data)
    if args.research_command == "storage-gc-retire":
        from src.application.research.storage_gc import retire_scan_blobs

        try:
            data = retire_scan_blobs(
                runtime_root=args.runtime_root, expected_plan_sha256=args.expected_plan_sha256,
                receipt=args.receipt, writers_stopped=args.writers_stopped, confirm=args.confirm,
                max_candidates=args.max_candidates,
            )
        except OSError as exc:
            raise AgentToolError(
                code="SCAN_BLOB_RETIREMENT_BLOCKED",
                message="Blob retirement could not finish; check the exact target and progress receipt.",
            ) from exc
        return build_response(tool_name="research.storage-gc-retire", ok=True, data=data)
    if args.research_command == "storage-baseline":
        from src.application.research.storage_baseline import collect_storage_runtime_baseline

        data = collect_storage_runtime_baseline(
            repo_root=repo_base_fn(),
            runtime_root=args.runtime_root,
            ledger_sqlite=args.ledger_sqlite,
            history_reports=args.history_reports,
            output=args.output,
            allow_external_ledger=bool(args.allow_external_ledger),
            overwrite=bool(args.overwrite),
        )
        return build_response(tool_name="research.storage-baseline", ok=True, data=data)
    if args.research_command == "collect":
        collect = research_collect_fn or (lambda payload: run_research_collect(payload, repo_base_fn=repo_base_fn))
        return collect(_research_collect_payload(args))
    if args.research_command == "handoff":
        from src.application.research.service import render_research_handoff

        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
        if not isinstance(bundle, dict):
            raise AgentToolError(code="INPUT_ERROR", message="research bundle must be a JSON object")
        return build_response(
            tool_name="research.handoff", ok=True, data={"handoff_markdown": render_research_handoff(bundle)}
        )
    if args.research_command == "archive":
        if args.archive_command == "layout":
            from src.application.storage_layout import plan_archive_layout

            try:
                data = plan_archive_layout(
                    kind=args.kind, when=args.when, batch_id=args.batch_id,
                    market=args.market, dataset=args.dataset,
                )
            except ValueError as exc:
                raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
            return build_response(tool_name="research.archive.layout", ok=True, data=data)
        from src.application.research.archive import (
            archive_inventory,
            archive_prune_remote,
            archive_pull,
            archive_verify,
        )

        base = repo_base_fn()
        if args.archive_command == "inventory":
            data = archive_inventory(repo_root=base, remote=args.remote, archive_root=args.archive_root)
        elif args.archive_command == "pull":
            if args.limits_file is not None:
                from src.application.research.archive_bounded import bounded_pull
                from src.application.research.archive_stream import TransferError

                if args.since_days is not None:
                    raise AgentToolError(
                        code="INPUT_ERROR", message="bounded mode requires explicit run IDs, not since-days"
                    )
                try:
                    data = bounded_pull(
                        repo_root=base,
                        archive_root=args.archive_root,
                        source_root=args.source_root,
                        ssh_target=args.ssh_target,
                        remote_runtime_root=args.remote_runtime_root,
                        run_ids=args.run_ids,
                        include_logs=not args.no_logs,
                        write=args.write,
                        limits_file=args.limits_file,
                        expected_source_host=args.expected_source_host,
                        existing_archive_root=args.existing_archive_root,
                        ssh_compression=args.ssh_compression,
                        include_fixed_shared=not args.no_fixed_shared,
                    )
                except (TransferError, OSError, ValueError) as exc:
                    raise AgentToolError(
                        code="INPUT_ERROR", message=f"bounded archive unavailable: {type(exc).__name__}"
                    ) from exc
            else:
                if (
                    args.ssh_compression
                    or args.no_fixed_shared
                    or args.expected_source_host
                    or args.existing_archive_root
                ):
                    raise AgentToolError(code="INPUT_ERROR", message="bounded archive options require --limits-file")
                data = archive_pull(
                    repo_root=base,
                    remote=args.remote,
                    archive_root=args.archive_root,
                    source_root=args.source_root,
                    ssh_target=args.ssh_target,
                    remote_runtime_root=args.remote_runtime_root,
                    since_days=args.since_days,
                    run_ids=args.run_ids,
                    include_logs=not bool(args.no_logs),
                    write=bool(args.write),
                    rsync_path=args.rsync_path,
                )
        elif args.archive_command in {"restore-batch", "retire-batch"}:
            from src.application.research.archive_stream import TransferError

            try:
                if args.archive_command == "restore-batch":
                    from src.application.research.archive_bounded import restore_batch

                    data = restore_batch(
                        archive_root=Path(args.archive_root),
                        target=Path(args.restore_root),
                        limits_file=Path(args.limits_file),
                    )
                else:
                    from src.application.research.archive_retirement import retire_batch

                    data = retire_batch(
                        archive_root=args.archive_root,
                        restore_root=args.restore_root,
                        limits_file=args.limits_file,
                        source_root=args.source_root,
                        ssh_target=args.ssh_target,
                        source_repo_root=args.source_repo_root,
                        remote_runtime_root=args.remote_runtime_root,
                        confirm=args.confirm,
                        expected_plan_sha256=args.expected_plan_sha256,
                        reference_check_sudo=args.reference_check_sudo,
                    )
            except (TransferError, OSError, ValueError, KeyError) as exc:
                raise AgentToolError(
                    code="INPUT_ERROR", message=f"bounded retirement unavailable: {type(exc).__name__}"
                ) from exc
        elif args.archive_command == "verify":
            data = archive_verify(repo_root=base, remote=args.remote, archive_root=args.archive_root)
        elif args.archive_command == "prune-remote":
            data = archive_prune_remote(
                repo_root=base,
                remote=args.remote,
                archive_root=args.archive_root,
                ssh_target=args.ssh_target,
                remote_repo_root=args.remote_repo_root,
                remote_runtime_root=args.remote_runtime_root,
                keep_days=args.keep_days,
                keep_count=args.keep_count,
                include_logs=not bool(args.no_logs),
                confirm=bool(args.confirm),
            )
        else:
            raise AgentToolError(
                code="INPUT_ERROR", message=f"unsupported research archive command: {args.archive_command}"
            )
        return build_response(tool_name=f"research.archive.{args.archive_command}", ok=bool(data.get("ok")), data=data)
    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported research command: {args.research_command}")


def main(argv: list[str] | None = None) -> int:
    """Run the existing research commands without loading unrelated live commands."""
    import sys

    parser = argparse.ArgumentParser(prog="om")
    add_research_commands(parser.add_subparsers(dest="command", required=True))
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        with command_environment(arguments, repo_root=repo_base(), discover_local=argv is None):
            result = handle_research_command(parser.parse_args(arguments))
    except AgentToolError as exc:
        result = build_response(tool_name="om", ok=False, error=build_error_payload(exc))
    except ValueError as exc:
        error = AgentToolError(code="CONFIG_ERROR", message=str(exc))
        result = build_response(tool_name="om", ok=False, error=build_error_payload(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 2


if __name__ == "__main__":
    raise SystemExit(main())
