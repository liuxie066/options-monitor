"""Manual ledger write and attribution-batch handlers for `om option-positions`."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from domain.domain.ledger.position_fields import normalize_broker
from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.ledger.api import (
    format_position_money,
    preview_trade_event_void,
    record_trade_event_void,
    resolve_position_data_config_path,
)
from src.application.positions.workflows import (
    ManualCloseMatchError,
    execute_manual_adjust,
    execute_manual_assigned_stock_sale,
    execute_manual_assignment,
    execute_manual_close,
    execute_manual_exercise,
    execute_manual_open,
    format_manual_close_match_error,
)
from src.application.write_contract import attach_write_contract, write_control
from src.interfaces.cli.cli_runtime import emit_error_json, emit_json


def parse_json_object_arg(raw: str | None, *, name: str) -> dict[str, Any] | None:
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


def handle_attribution_batch(
    args: argparse.Namespace,
    *,
    base: Path,
    json_flag: bool,
    deps: Any,
) -> int:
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
            runtime_root=deps._runtime_root_arg(args),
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
        guard = deps.ledger_store_write_guard(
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


def handle_repo_write(
    args: argparse.Namespace,
    *,
    base: Path,
    repo: Any,
    ledger_store: dict[str, object],
    write_controls: dict[str, dict[str, bool]],
    deps: Any,
) -> int | None:
    """Handle direct-repo manual write subcommands (`add`, `buy-close`, `assign`, `exercise`, `assigned-stock-sale`, `void-event`, `adjust-lot`)."""
    if args.cmd == "add":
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
                expiration_ymd=((args.exp or "").strip() or None),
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
        if deps._json_or_text_format(args) == "json":
            return emit_json(payload)

        fields = out["fields"]
        if dry_run:
            print("[DRY_RUN] create fields:")
            print(json.dumps(fields, ensure_ascii=False, indent=2))
            return 0

        res = out["result"]
        print(f"[DONE] created event_id={res.get('event_id')}")
        if fields.get("cash_secured_amount") is not None:
            print(
                f"cash_secured_amount={format_position_money(float(fields['cash_secured_amount']), fields.get('currency') or '')}"
            )
        return 0

    if args.cmd == "buy-close":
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
                expiration_ymd=((args.exp or "").strip() or None),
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
        if deps._json_or_text_format(args) == "json":
            return emit_json(payload)
        if match.get("rule") == "strict_contract_unique":
            print(f"[MATCH] rule={match.get('rule')} record_id={match.get('record_id')}")
        patch = out["patch"]
        if dry_run:
            print("[DRY_RUN] update fields:")
            print(json.dumps(patch, ensure_ascii=False, indent=2))
            return 0
        res = out["result"]
        closed_lot_id = (match.get("record_id") if match else None) or args.record_id
        print(f"[DONE] buy-closed {closed_lot_id} contracts={int(args.contracts)} event_id={res.get('event_id')}")
        return 0

    if args.cmd == "assign":
        control = write_controls["assign"]
        dry_run = not bool(control["write_requested"])
        runtime_config = (
            deps._load_json_object(deps._resolve_path_under(args.config, base=base))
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
                expiration_ymd=((args.exp or "").strip() or None),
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
        if deps._json_or_text_format(args) == "json":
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
            if isinstance(item, dict)
            and isinstance(item.get("result"), dict)
            and (item.get("result") or {}).get("event_id")
        ]
        print(f"[DONE] assignment contracts={int(args.contracts)} events={len(event_ids)} event_ids={','.join(event_ids)}")
        return 0

    if args.cmd == "exercise":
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
                expiration_ymd=((args.exp or "").strip() or None),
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
        if deps._json_or_text_format(args) == "json":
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
            if isinstance(item, dict)
            and isinstance(item.get("result"), dict)
            and (item.get("result") or {}).get("event_id")
        ]
        print(f"[DONE] exercise contracts={int(args.contracts)} events={len(event_ids)} event_ids={','.join(event_ids)}")
        return 0

    if args.cmd == "assigned-stock-sale":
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
        if deps._json_or_text_format(args) == "json":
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

    if args.cmd == "void-event":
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
        if deps._json_or_text_format(args) == "json":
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

    if args.cmd == "adjust-lot":
        control = write_controls["adjust-lot"]
        dry_run = not bool(control["write_requested"])
        try:
            out = execute_manual_adjust(
                repo,
                lot_id=args.record_id,
                contracts=args.contracts,
                strike=args.strike,
                expiration_ymd=((args.exp or "").strip() or None),
                premium_per_share=args.premium_per_share,
                **({"multiplier": args.multiplier} if args.multiplier is not None else {}),
                opened_at_ms=args.opened_at_ms,
                strategy=args.strategy,
                leg_role=args.leg_role,
                strategy_group_id=args.strategy_group_id,
                strategy_snapshot=parse_json_object_arg(args.strategy_snapshot_json, name="--strategy-snapshot-json"),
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
        if deps._json_or_text_format(args) == "json":
            return emit_json(payload)
        patch = out["patch"]
        if dry_run:
            print("[DRY_RUN] adjust fields:")
            print(json.dumps(patch, ensure_ascii=False, indent=2))
            return 0
        res = out["result"]
        print(f"[DONE] adjusted {args.record_id} event_id={res.get('event_id')}")
        return 0

    return None


__all__ = [
    "handle_attribution_batch",
    "handle_repo_write",
    "parse_json_object_arg",
]
