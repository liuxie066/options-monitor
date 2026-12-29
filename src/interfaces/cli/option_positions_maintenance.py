"""Projection maintenance and migration handlers for `om option-positions`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

from src.application.trades.review import replay_trade_events
from src.application.write_contract import attach_write_contract
from src.interfaces.cli.cli_runtime import emit_json


def run_lot_parity_probe_for_report(
    *,
    repo: Any,
    ledger_store: dict[str, object],
    deps: Any,
) -> dict[str, Any]:
    """Run the tier-1 lot parity probe on its own read-only connection."""
    sqlite_path = ledger_store.get("sqlite_path") or getattr(repo, "db_path", None)
    if not sqlite_path:
        raise ValueError("lot parity probe requires a resolvable sqlite store path")
    return cast(dict[str, Any], deps.run_lot_parity_probe(sqlite_path=str(sqlite_path)))


def handle_pre_repo_migration(
    args: argparse.Namespace,
    *,
    base: Path,
    data_config_path: Path,
    deps: Any,
) -> int | None:
    """Handle SQLite-path migration subcommands that run without opening the shared repo."""
    if args.cmd == "decision-projection":
        store = deps.resolve_ledger_store(
            data_config_path,
            runtime_root=deps._runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.decision_projection_cmd)
        if command == "inventory":
            payload = deps.build_current_decision_projection_migration_inventory(sqlite_path)
        elif command == "verify":
            payload = deps.verify_current_decision_projection_migration(sqlite_path)
        elif command == "status":
            payload = deps.current_decision_projection_migration_status(sqlite_path)
        elif command == "apply":
            payload = deps.apply_current_decision_projection_migration(
                sqlite_path,
                deps._load_json_object(deps._resolve_path_under(args.manifest, base=base)),
            )
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported decision projection command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "lot-identity-migration":
        store = deps.resolve_ledger_store(
            data_config_path,
            runtime_root=deps._runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.lot_identity_migration_cmd)
        if command == "inventory":
            payload = deps.build_lot_identity_migration_inventory(sqlite_path)
        elif command == "verify":
            payload = deps.verify_lot_identity_migration(sqlite_path)
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported lot identity migration command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "projection-migration":
        store = deps.resolve_ledger_store(
            data_config_path,
            runtime_root=deps._runtime_root_arg(args),
        )
        sqlite_path = store.sqlite_path
        command = str(args.projection_migration_cmd)
        if command == "inventory":
            payload = deps.build_position_projection_migration_inventory(sqlite_path)
        elif command == "status":
            payload = deps.position_projection_migration_status(sqlite_path)
        elif command == "verify":
            payload = deps.verify_position_projection_migration(
                sqlite_path,
                shadow=bool(args.shadow),
            )
        elif command == "apply":
            payload = deps.apply_position_projection_migration(
                sqlite_path,
                deps._load_json_object(deps._resolve_path_under(args.manifest, base=base)),
            )
        elif command == "activate":
            payload = deps.activate_position_projection_checkpoints(
                sqlite_path,
                acceptance_manifest=deps._load_json_object(
                    deps._resolve_path_under(args.acceptance_manifest, base=base)
                ),
                shadow_manifest=deps._load_json_object(
                    deps._resolve_path_under(args.shadow_manifest, base=base)
                ),
            )
        elif command == "deactivate":
            payload = deps.deactivate_position_projection_checkpoints(sqlite_path)
        else:  # pragma: no cover - argparse owns the command set
            raise SystemExit(f"unsupported projection migration command: {command}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    return None


def handle_repo_maintenance(
    args: argparse.Namespace,
    *,
    repo: Any,
    state_base: Path,
    ledger_store: dict[str, object],
    write_controls: dict[str, dict[str, bool]],
    json_flag: bool,
    deps: Any,
) -> int | None:
    """Handle repo-backed projection maintenance (`rebuild`, `verify-projection`)."""
    if args.cmd == "rebuild":
        control = write_controls["rebuild"]
        should_apply = bool(control["write_requested"])
        if should_apply:
            raw_result = deps.refresh_position_lot_projection(repo)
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
        if args.format == "json" or json_flag:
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

    if args.cmd == "verify-projection":
        try:
            report = deps.verify_position_lot_projection(
                base=state_base,
                repo=repo,
                mode=args.mode,
                publish_evidence=args.publish_evidence,
            )
        except ValueError as e:
            raise SystemExit(str(e))
        report["ledger_store"] = ledger_store
        probe_error: str | None = None
        try:
            probe = run_lot_parity_probe_for_report(
                repo=repo,
                ledger_store=ledger_store,
                deps=deps,
            )
        except Exception as e:  # reported, never swallowed: see probe_error below
            probe = None
            probe_error = f"{type(e).__name__}: {e}"
            report["lot_parity_probe_error"] = probe_error
        else:
            report["lot_parity_probe"] = deps.lot_parity_probe_summary(probe)
        probe_red = not report.get("lot_parity_probe", {}).get("green", True)
        if args.format == "json" or json_flag:
            emit_json(report)
            if probe_error is not None:
                return 2
            return 1 if not report.get("ok") or probe_red else 0
        summary = report.get("summary") or {}
        print(
            "[DONE] verified trade_events projection against position_lots "
            f"report_id={report.get('report_id')} "
            f"ok={bool(report.get('ok'))} "
            f"mode={report.get('mode_used')} "
            f"matched={int(summary.get('matched', 0))} "
            f"missing_in_position_lots={int(summary.get('missing_in_position_lots', 0))} "
            f"extra_in_position_lots={int(summary.get('extra_in_position_lots', 0))} "
            f"field_mismatch={int(summary.get('field_mismatch', 0))} "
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

    return None


__all__ = [
    "handle_pre_repo_migration",
    "handle_repo_maintenance",
    "run_lot_parity_probe_for_report",
]
