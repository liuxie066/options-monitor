"""Settlement lifecycle, auto-close, and receipt delivery handlers for `om option-positions`."""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
from typing import Any

from src.application.ledger.api import (
    apply_lifecycle_migration_manifest,
    build_lifecycle_migration_inventory,
    list_trade_lifecycle_cases,
    list_trade_lifecycle_evidence,
    open_trade_reconciliation_evidence_repo,
    resolve_position_data_config_path,
    resolve_position_ledger_sqlite_path,
    select_lifecycle_migration_targets,
)
from src.application.trades.inbox import (
    SettlementAttemptClaimOwnershipLost,
    resolve_ambiguous_settlement_attempt,
)
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.trades.lifecycle_batch_dispatcher import (
    resolve_lifecycle_receipt_dispatch_scope,
)
from src.application.trades.lifecycle_outbox import (
    dispatch_notification_batch_once,
    plan_notification_batch,
    reconcile_notification_batch,
    reconcile_unknown_notification,
)
from src.application.trades.lifecycle_reconciliation import (
    discover_lifecycle_cases,
    lifecycle_case_read_model,
    reconcile_lifecycle_evidence,
)
from src.application.trades.manual_lifecycle_resolution import (
    resolve_lifecycle_manually,
)
from src.application.trades.receipt import (
    resolve_trade_lifecycle_notification_batch_route,
)
from src.application.trades.state import (
    append_settlement_observation_failures,
    append_trade_intake_audit,
)
from src.application.wheel.config import resolve_wheel_config
from src.application.write_contract import attach_write_contract
from src.interfaces.cli.cli_runtime import emit_json


def lifecycle_receipt_enabled_accounts(intake_config: dict[str, Any]) -> set[str]:
    return set(resolve_lifecycle_receipt_dispatch_scope(intake_config)["allowed_accounts"])


def lifecycle_dispatch_write_applied(result: dict[str, Any]) -> bool:
    if isinstance(result.get("batch"), dict):
        return True
    planning = result.get("planning")
    if isinstance(planning, dict) and str(planning.get("status") or "") == "created":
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


def handle_auto_close_expired(args: argparse.Namespace, *, deps: Any) -> int:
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
    return int(deps.run_option_positions_auto_close(auto_close_argv))


def handle_resolve_ambiguous(
    args: argparse.Namespace,
    *,
    base: Path,
    control: dict[str, bool],
    deps: Any,
) -> int:
    if control["write_requested"] and not bool(args.confirm):
        raise SystemExit("resolve-ambiguous apply requires --confirm")
    config_path = deps._resolve_path_under(args.config, base=base)
    cfg = deps._load_json_object(config_path)
    bound_data_config = resolve_position_data_config_path(
        base=base,
        cfg=cfg,
        data_config=args.data_config,
        config_path=config_path,
    )
    if control["write_requested"]:
        guard = deps._guard_write(data_config=bound_data_config, args=args, as_json=True)
        if guard is None:
            return 2
    account_value = str(args.account).strip().lower()
    source_id = str(args.source_id).strip()
    intake_cfg = deps.resolve_trade_intake_config(cfg)
    sources = [
        dict(item)
        for item in intake_cfg.get("sources") or []
        if isinstance(item, dict)
        and str(item.get("id") or account_value).strip() == source_id
        and (
            str(item.get("account") or "").strip().lower() == account_value
            or account_value
            in {
                str(value or "").strip().lower()
                for value in dict(item.get("account_mapping") or {}).values()
            }
        )
    ]
    if len(sources) != 1:
        raise SystemExit("resolve-ambiguous requires exactly one configured source/account binding")
    ledger_path = resolve_position_ledger_sqlite_path(
        base=base,
        cfg=cfg,
        data_config=bound_data_config,
        config_path=config_path,
        runtime_root=deps._runtime_root_arg(args),
    )
    if not ledger_path.is_file():
        raise SystemExit(f"ledger store is unavailable: {ledger_path}")
    repo = open_trade_reconciliation_evidence_repo(ledger_path)
    requested_path = Path(sources[0]["inbox_path"])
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
            provider_evidence_ref=str(args.provider_evidence_ref or ""),
            worker_quiescence_ref=str(args.worker_quiescence_ref or ""),
            apply_changes=bool(control["write_requested"]),
        )
    except (ValueError, sqlite3.Error, SettlementAttemptClaimOwnershipLost) as exc:
        raise SystemExit(f"resolve-ambiguous refused: {exc}") from exc
    payload = attach_write_contract(
        {
            "operation": "lifecycle_resolve_ambiguous",
            **result,
            "ledger_path": str(ledger_path),
            "inbox_path": str(inbox_path),
        },
        dry_run=not bool(control["write_requested"]),
        write_applied=result["status"] == "applied",
        rollback_hint="review the durable resolution receipt; a completed provider effect cannot be undone here",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def handle_lifecycle(
    args: argparse.Namespace,
    *,
    base: Path,
    repo: Any,
    ledger_store: dict[str, object],
    write_controls: dict[str, dict[str, bool]],
    json_flag: bool,
    deps: Any,
) -> int:
    if args.lifecycle_cmd == "list":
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
        if args.format == "json" or json_flag:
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

    if args.lifecycle_cmd == "inspect":
        case_id = str(args.case_id or "").strip()
        rows = [row for row in list_trade_lifecycle_cases(repo) if str(row.get("case_id") or "").strip() == case_id]
        if not rows:
            raise SystemExit(f"lifecycle case not found: {case_id}")
        row = dict(rows[0])
        row["evidence"] = list_trade_lifecycle_evidence(repo, case_id=case_id)
        payload = {"case": row, "ledger_store": ledger_store}
        if args.format == "json" or json_flag:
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

    if args.lifecycle_cmd == "reconcile":
        control = write_controls["lifecycle:reconcile"]
        dry_run = not bool(control["write_requested"])
        evidence_path = str(args.evidence_json or "").strip()
        evidence = None
        wheel_start_enabled = False
        if evidence_path:
            evidence = deps._load_json_object(deps._resolve_path_under(evidence_path, base=base))
            if args.config:
                lifecycle_cfg = deps._load_json_object(deps._resolve_path_under(args.config, base=base))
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
        cases = list_trade_lifecycle_cases(repo, account=args.account)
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
        if args.format == "json":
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

    if args.lifecycle_cmd in {"resolve", "correct"}:
        command_name = str(args.lifecycle_cmd)
        control = write_controls[f"lifecycle:{command_name}"]
        dry_run = not bool(control["write_requested"])
        observed_at_ms = int(
            args.observed_at_ms if args.observed_at_ms is not None else deps.utc_now_ms()
        )
        wheel_start_enabled = False
        if args.config:
            lifecycle_cfg = deps._load_json_object(deps._resolve_path_under(args.config, base=base))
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
                str(args.void_terminal_event_id) if command_name == "correct" else None
            ),
            apply_changes=not dry_run,
            now_ms=observed_at_ms,
            wheel_start_enabled=wheel_start_enabled,
        )
        payload = attach_write_contract(
            {
                "operation": f"lifecycle_{command_name}",
                **result,
                "ledger_store": ledger_store,
            },
            dry_run=dry_run,
            write_applied=bool(not dry_run and result.get("status") == "applied"),
            rollback_hint=(
                "lifecycle corrections are append-only; correct "
                "again with the new revision instead of deleting "
                "events, evidence, or allocations"
            ),
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 0

    if args.lifecycle_cmd == "reconcile-due":
        control = write_controls["lifecycle:reconcile-due"]
        dry_run = not bool(control["write_requested"])
        observed_at_ms = int(
            args.observed_at_ms if args.observed_at_ms is not None else deps.utc_now_ms()
        )
        config_path = deps._resolve_path_under(str(args.config), base=base)
        cfg = deps._load_json_object(config_path)
        intake_cfg = deps.resolve_trade_intake_config(cfg)
        account_value = str(args.account).strip().lower()
        sources = [
            dict(item)
            for item in intake_cfg.get("sources") or []
            if isinstance(item, dict)
            and (
                str(item.get("account") or "").strip().lower() == account_value
                or account_value
                in {
                    str(value or "").strip().lower()
                    for value in dict(item.get("account_mapping") or {}).values()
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
        requested_inbox = deps._resolve_path_under(
            source.get("inbox_path") or "output_shared/state/trade_intake_inbox.sqlite3",
            base=source_base,
        )
        try:
            source["inbox_path"] = resolve_execution_inbox_path(repo, requested_inbox)
        except (ValueError, sqlite3.Error) as exc:
            raise SystemExit(f"lifecycle reconcile-due refused: {exc}") from exc
        wheel_start_enabled = bool(
            resolve_wheel_config(cfg, account_value).get("enabled_for_new_lifecycle")
        )
        if dry_run:
            result = deps.reconcile_due_lifecycle_cases_for_source(
                repo,
                source=source,
                now_ms=observed_at_ms,
                apply_changes=False,
                wheel_start_enabled=wheel_start_enabled,
            )
        else:
            binding = deps.resolve_account_broker_binding_sets([(None, cfg)]).get(account_value)
            quote_route = deps.resolve_futu_quote_route(cfg)
            if binding is None or not binding.ok or not quote_route.ok:
                raise SystemExit(
                    "lifecycle reconcile-due requires valid broker and canonical quote routes"
                )
            audit_path = deps._resolve_path_under(
                source.get("audit_path") or "output_shared/state/auto_trade_intake_audit.jsonl",
                base=source_base,
            )

            def seal_sink(payload: dict[str, Any]) -> None:
                append_trade_intake_audit(audit_path, payload, durable=True)

            try:
                deps.append_lifecycle_attempt_checkpoint_seal(
                    audit_path,
                    repo,
                    account=account_value,
                    source_id=str(source.get("id") or account_value),
                    completed_at_ms=max(1, deps.utc_now_ms()),
                    reason="cli_apply",
                )
            except Exception as exc:
                raise SystemExit(
                    f"lifecycle reconcile-due seal_persist_failed: {type(exc).__name__}"
                ) from exc
            broker_gateway = deps.build_ready_futu_broker_gateway(
                host=str(binding.host),
                port=int(binding.port or 0),
                expected_account_ids=binding.required_account_ids,
                trd_env=str(binding.trd_env),
                is_option_chain_cache_enabled=False,
            )
            quote_gateway = None
            try:
                quote_gateway = deps.build_ready_futu_quote_gateway(
                    host=str(quote_route.host),
                    port=int(quote_route.port or 0),
                    is_option_chain_cache_enabled=False,
                )
                result = deps.reconcile_due_lifecycle_cases_for_source(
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
                    and isinstance(item.get("write_result"), dict)
                    and bool(
                        item["write_result"].get("business_state_changed")
                        or item["write_result"].get("status_changed")
                        or item["write_result"].get("notification_outbox_created")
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
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
        return 1 if not dry_run and result.get("seal_status") == "seal_persist_failed" else 0

    if args.lifecycle_cmd == "migration":
        if args.migration_cmd == "inventory":
            explicit_mapping = None
            if args.mapping_manifest:
                explicit_mapping = deps._load_json_object(
                    deps._resolve_path_under(str(args.mapping_manifest), base=base)
                )
            manifest = build_lifecycle_migration_inventory(
                repo,
                explicit_mapping=explicit_mapping,
            )
            selected_targets = [str(item) for item in args.select_target or []]
            if selected_targets:
                manifest = select_lifecycle_migration_targets(
                    manifest,
                    target_keys=selected_targets,
                )
            print(
                json.dumps(
                    {
                        "operation": "lifecycle_migration_inventory",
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
        if args.migration_cmd == "apply":
            control = write_controls["lifecycle:migration:apply"]
            dry_run = not bool(control["write_requested"])
            manifest = deps._load_json_object(deps._resolve_path_under(str(args.manifest), base=base))
            if isinstance(manifest.get("manifest"), dict):
                manifest = dict(manifest["manifest"])
            result = apply_lifecycle_migration_manifest(
                repo,
                manifest=manifest,
                apply_changes=not dry_run,
            )
            payload = attach_write_contract(
                {
                    "operation": "lifecycle_migration_apply",
                    **result,
                    "ledger_store": ledger_store,
                },
                dry_run=dry_run,
                write_applied=bool(not dry_run and int(result.get("applied_count") or 0) > 0),
                rollback_hint=(
                    "keep trade-intake stopped; restore the "
                    "WAL-safe ledger snapshot or repair forward"
                ),
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0

    if args.lifecycle_cmd == "receipts":
        if args.receipt_cmd == "inspect":
            if args.batch_id:
                batch = repo.get_trade_lifecycle_notification_batch(str(args.batch_id))
                if not isinstance(batch, dict):
                    raise SystemExit(f"notification delivery batch not found: {args.batch_id}")
                members = repo.list_trade_lifecycle_notification_batch_members(str(args.batch_id))
                inspection = {"batch": batch, "members": members, "outbox": None}
            else:
                row = repo.get_trade_lifecycle_notification(str(args.outbox_id))
                if not isinstance(row, dict):
                    raise SystemExit(f"notification outbox row not found: {args.outbox_id}")
                batch_id = str(row.get("delivery_batch_id") or "").strip()
                inspection = {
                    "outbox": row,
                    "batch": (
                        repo.get_trade_lifecycle_notification_batch(batch_id) if batch_id else None
                    ),
                    "members": (
                        repo.list_trade_lifecycle_notification_batch_members(batch_id)
                        if batch_id
                        else []
                    ),
                }
            print(
                json.dumps(
                    {
                        "operation": "lifecycle_receipt_inspect",
                        **inspection,
                        "ledger_store": ledger_store,
                    },
                    ensure_ascii=False,
                    indent=2,
                    default=str,
                )
            )
            return 0
        if args.receipt_cmd == "reconcile":
            control = write_controls["lifecycle:receipts:reconcile"]
            dry_run = not bool(control["write_requested"])
            batch_id = str(args.batch_id or "").strip()
            if not batch_id:
                row = repo.get_trade_lifecycle_notification(str(args.outbox_id))
                if not isinstance(row, dict):
                    raise SystemExit(f"notification outbox row not found: {args.outbox_id}")
                batch_id = str(row.get("delivery_batch_id") or "").strip()
                if batch_id:
                    batch = repo.get_trade_lifecycle_notification_batch(batch_id)
                    if not isinstance(batch, dict):
                        raise SystemExit(f"notification delivery batch not found: {batch_id}")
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
                    now_ms=deps.utc_now_ms(),
                )
            else:
                result = reconcile_unknown_notification(
                    repo,
                    outbox_id=str(args.outbox_id),
                    action=str(args.action),
                    broker_ref=str(args.broker_ref),
                    note=str(args.note),
                    apply_changes=not dry_run,
                    now_ms=deps.utc_now_ms(),
                )
            payload = attach_write_contract(
                {
                    "operation": "lifecycle_receipt_reconcile",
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
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0
        if args.receipt_cmd == "dispatch":
            control = write_controls["lifecycle:receipts:dispatch"]
            dry_run = not bool(control["write_requested"])
            account_value = str(args.account or "").strip().lower()
            if not dry_run and account_value:
                raise SystemExit(
                    "applied lifecycle receipt dispatch is global; "
                    "remove --account to preserve same-route batching"
                )
            config_path = deps._resolve_path_under(str(args.config), base=base)
            cfg = deps._load_json_object(config_path)
            intake_config = deps.resolve_trade_intake_config(cfg)
            receipt_config = dict(intake_config.get("receipt") or {})
            enabled_accounts = lifecycle_receipt_enabled_accounts(intake_config)
            dispatch_accounts = (
                enabled_accounts & {account_value} if account_value else enabled_accounts
            )
            route = (
                resolve_trade_lifecycle_notification_batch_route(config=cfg)
                if dispatch_accounts
                else {}
            )
            if not dispatch_accounts:
                result = {
                    "status": "dry_run" if dry_run else "idle",
                    "reason": (
                        "requested_account_receipt_disabled"
                        if account_value
                        else "notification_receipt_disabled"
                    ),
                    "preview": None,
                }
            elif not bool(route.get("route_available")):
                result = {
                    "status": "dry_run" if dry_run else "explicit_failed",
                    "reason": "notification_route_unavailable",
                    "preview": None,
                }
            elif dry_run:
                result = {
                    "status": "dry_run",
                    "preview": plan_notification_batch(
                        repo,
                        route=route,
                        now_ms=deps.utc_now_ms(),
                        allowed_accounts=dispatch_accounts,
                        apply_changes=False,
                    ),
                }
            else:
                result = dispatch_notification_batch_once(
                    repo,
                    route=route,
                    send_fn=lambda frozen_payload: deps.send_trade_lifecycle_outbox_payload(
                        base=base,
                        config=cfg,
                        receipt_config=receipt_config,
                        payload=frozen_payload,
                    ),
                    now_ms=deps.utc_now_ms(),
                    allowed_accounts=dispatch_accounts,
                )
            payload = attach_write_contract(
                {
                    "operation": "lifecycle_receipt_dispatch_once",
                    **result,
                    "ledger_store": ledger_store,
                },
                dry_run=dry_run,
                write_applied=bool(not dry_run and lifecycle_dispatch_write_applied(result)),
                rollback_hint=(
                    "delivery state is durable; unknown must be "
                    "reconciled manually and is never auto-retried"
                ),
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return 0

    if args.lifecycle_cmd == "confirm-expired":
        raise SystemExit(
            "lifecycle confirm-expired is retired: expiration without "
            "settlement requires a complete broker settlement "
            "observation via lifecycle reconcile-due"
        )

    raise SystemExit(f"unsupported lifecycle command: {args.lifecycle_cmd}")


__all__ = [
    "handle_auto_close_expired",
    "handle_lifecycle",
    "handle_resolve_ambiguous",
    "lifecycle_dispatch_write_applied",
    "lifecycle_receipt_enabled_accounts",
]
