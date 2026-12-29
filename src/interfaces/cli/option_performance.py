from __future__ import annotations

import argparse
import json
import os
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from src.application.agent_tool_config import load_runtime_config, repo_base
from src.application.agent_tool_contracts import AgentToolError, mask_path
from src.application.agent_tools.materialization_impl import (
    capture_option_performance_evidence,
    option_performance_report_tool,
)
from src.application.agent_tools.runtime_helpers import (
    normalize_broker,
    resolve_public_data_config_path,
)
from src.application.ledger.api import (
    backfill_cash_conversions,
    correct_superseded_cash_conversions,
    open_performance_evidence_repository,
    open_position_ledger_from_data_config,
    open_performance_query_ledger_from_data_config,
)
from domain.domain.performance_query_enums import (
    COHORT_LEG_TYPES as COHORT_LEG_TYPES,
    COHORT_STRATEGIES as COHORT_STRATEGIES,
    COHORT_V5_CONTRACT_VERSIONS as COHORT_V5_CONTRACT_VERSIONS,
    EVALUATION_STRATEGIES as EVALUATION_STRATEGIES,
    EVALUATION_VIEWS as EVALUATION_VIEWS,
    PERFORMANCE_PERIODS as PERFORMANCE_PERIODS,
)
from src.application.performance.service import build_option_period_performance
from src.application.performance.query_contracts import (
    EVALUATION_FILTERS,
    PerformanceQueryError,
    is_v5_opening_cohort_payload,
)
from src.application.runtime_config_freshness import infer_runtime_config_market
from src.interfaces.cli.command_spec import build_group_subparser
from src.interfaces.cli.ledger_write_safety import (
    add_write_flags as add_write_flags,
    guard_ledger_write,
    resolve_cli_write_control,
)
from src.interfaces.cli.specs.option_performance import get_spec as get_option_performance_spec


_REPORT_TZ = ZoneInfo("Asia/Shanghai")


def _effective_config_key(args: argparse.Namespace) -> str | None:
    if args.config_key not in (None, ""):
        return args.config_key
    if isinstance(args.config_path, (str, Path)) and bool(str(args.config_path).strip()):
        return None
    return "us"


def add_option_performance_commands(subparsers: argparse._SubParsersAction) -> None:
    build_group_subparser(subparsers, get_option_performance_spec())


def _scope_payload(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "config_key": _effective_config_key(args),
        "config_path": args.config_path,
        "data_config": args.data_config,
        "account": args.account,
        "broker": args.broker,
    }


def _parse_cli_group_by(raw_group_by: Any, *, is_v5: bool) -> str | list[str] | None:
    if raw_group_by is None:
        return None
    if isinstance(raw_group_by, str):
        items = [part.strip() for part in raw_group_by.split(",") if part.strip()]
        return items if is_v5 else (items[0] if len(items) == 1 and "," not in raw_group_by else items)
    if isinstance(raw_group_by, list):
        items: list[str] = []
        for entry in raw_group_by:
            for part in str(entry).split(","):
                stripped = part.strip()
                if stripped:
                    items.append(stripped)
        if not is_v5 and len(raw_group_by) == 1 and "," not in str(raw_group_by[0]):
            return str(raw_group_by[0]).strip()
        return items
    return raw_group_by


def _report_payload(args: argparse.Namespace) -> dict[str, Any]:
    v5_probe = {
        "basis": args.basis,
        "contract_version": getattr(args, "contract_version", None),
        "opening_start": getattr(args, "opening_start", None),
        "opening_end": getattr(args, "opening_end", None),
    }
    is_v5 = is_v5_opening_cohort_payload(v5_probe)
    has_explicit_opening = any(
        getattr(args, key, None) is not None for key in ("opening_start", "opening_end")
    )
    has_exact = any(
        getattr(args, key, None) is not None for key in ("window_kind", "start_at_ms", "end_at_ms")
    )
    result: dict[str, Any] = {
        **({"evidence_file": args.evidence_file} if getattr(args, "evidence_file", None) else {}),
        **({key: getattr(args, key) for key in ("window_kind", "start_at_ms", "end_at_ms")}
           if has_exact else {}),
        **_scope_payload(args),
        **{key: getattr(args, key) for key in EVALUATION_FILTERS if getattr(args, key, None) is not None},
        "basis": args.basis,
        "include_rows": bool(args.include_rows),
    }
    if not has_exact and not has_explicit_opening:
        result["period"] = args.period or ("ytd" if args.basis == "evaluation" else "mtd")
        result["as_of_date"] = args.as_of_date
        result["month"] = args.month
        result["year"] = args.year
    elif has_explicit_opening:
        for key in ("period", "as_of_date", "month", "year"):
            val = getattr(args, key, None)
            if val is not None:
                result[key] = val
    elif has_exact:
        for key in ("period", "as_of_date", "month", "year"):
            val = getattr(args, key, None)
            if val is not None:
                result[key] = val

    for key in ("contract_version", "opening_start", "opening_end", "observation_date", "leg_type", "strategy"):
        val = getattr(args, key, None)
        if val is not None:
            result[key] = val
    if is_v5:
        if getattr(args, "symbol", None) is not None:
            result["symbol"] = args.symbol
        parsed_group = _parse_cli_group_by(getattr(args, "group_by", None), is_v5=True)
        if parsed_group is not None:
            result["group_by"] = parsed_group
        if result.get("as_of_date") is None:
            result.pop("as_of_date", None)
    return result


def _import_evidence(args: argparse.Namespace) -> dict[str, Any]:
    payload = {
        "config_key": _effective_config_key(args),
        "config_path": args.config_path,
        "data_config": args.data_config,
    }
    config_path, cfg = load_runtime_config(
        config_key=payload["config_key"],
        config_path=payload.get("config_path"),
    )
    resolved_config_key = (
        payload["config_key"]
        or infer_runtime_config_market(config_path=config_path, config=cfg)
        or "us"
    )
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}
    data_config_path = resolve_public_data_config_path(payload, portfolio_cfg)
    _resolved_data_config, repo = open_position_ledger_from_data_config(
        base=repo_base(),
        data_config=data_config_path,
    )
    evidence_repo = open_performance_evidence_repository(repo)
    file_path = Path(args.file).expanduser()
    if not file_path.is_absolute():
        file_path = file_path.resolve()
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AgentToolError("INVALID_ARGUMENT", f"evidence file not found: {file_path}") from exc
    except json.JSONDecodeError as exc:
        raise AgentToolError("INVALID_ARGUMENT", f"evidence file is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise AgentToolError("INVALID_ARGUMENT", "evidence file must contain a JSON object")
    try:
        result = evidence_repo.import_envelope(
            raw,
            apply=bool(args.apply),
            migrated_at_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
        )
    except ValueError as exc:
        raise AgentToolError("INVALID_ARGUMENT", str(exc)) from exc
    data = result.to_dict()
    data["schema_version"] = "option_performance_evidence_import.output.v1"
    data["dry_run"] = not bool(args.apply)
    data["source_file"] = mask_path(file_path)
    data["scope"] = {
        "config_key": resolved_config_key,
    }
    data["meta"] = {
        "config_path": mask_path(config_path),
        "data_config": mask_path(data_config_path),
    }
    return data


def _date_boundary_ms(value: str | None, *, end: bool) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise AgentToolError("INVALID_ARGUMENT", f"invalid date {raw!r}; expected YYYY-MM-DD") from exc
    instant = datetime.combine(parsed, time.min, tzinfo=_REPORT_TZ)
    if end:
        instant = instant + timedelta(days=1) - timedelta(milliseconds=1)
    return int(instant.timestamp() * 1000)


def _migrate_cash_conversion(args: argparse.Namespace, *, correct: bool) -> dict[str, Any]:
    if correct and (bool(args.confirm) or bool(args.yes)) and not bool(args.apply):
        raise SystemExit(
            "cash-conversion correct writes require --apply together with --confirm or --yes"
        )
    apply = bool(args.apply)
    if correct:
        apply = bool(
            resolve_cli_write_control(
                args,
                command_name="option-performance cash-conversion correct",
                high_risk=True,
            )["write_requested"]
        )
    payload = {
        "config_key": _effective_config_key(args),
        "config_path": args.config_path,
        "data_config": args.data_config,
    }
    config_path, cfg = load_runtime_config(
        config_key=payload["config_key"],
        config_path=payload.get("config_path"),
    )
    resolved_config_key = (
        payload["config_key"]
        or infer_runtime_config_market(config_path=config_path, config=cfg)
        or "us"
    )
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}
    data_config_path = resolve_public_data_config_path(payload, portfolio_cfg)
    if correct and apply and guard_ledger_write(
        data_config=data_config_path,
        args=args,
        as_json=True,
    ) is None:
        raise SystemExit(2)
    _resolved_data_config, repo = open_position_ledger_from_data_config(
        base=repo_base(),
        data_config=data_config_path,
    )
    evidence_repo = open_performance_evidence_repository(repo)
    start_ms = _date_boundary_ms(args.start_date, end=False)
    end_ms = _date_boundary_ms(args.end_date, end=True)
    if start_ms is not None and end_ms is not None and start_ms > end_ms:
        raise AgentToolError("INVALID_ARGUMENT", "start-date must be on or before end-date")
    migrated_at_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        migrate = (
            correct_superseded_cash_conversions
            if correct
            else backfill_cash_conversions
        )
        result = migrate(
            repo,
            evidence_repo,
            account=str(args.account or "").strip().lower() or None,
            broker=str(args.broker or "").strip() or None,
            start_ms=start_ms,
            end_ms=end_ms,
            apply=apply,
            migrated_at_ms=migrated_at_ms,
        )
    except (TypeError, ValueError) as exc:
        raise AgentToolError("INVALID_ARGUMENT", str(exc)) from exc
    data = result.to_dict()
    unresolved_by_reason: dict[str, int] = {}
    for item in data.get("unresolved") or []:
        reason = str(item.get("reason") or "unknown")
        unresolved_by_reason[reason] = unresolved_by_reason.get(reason, 0) + 1
    data["unresolved_by_reason"] = [
        {"reason": reason, "count": count}
        for reason, count in sorted(unresolved_by_reason.items())
    ]
    data["include_rows"] = bool(args.include_rows)
    if not args.include_rows:
        data.pop("unresolved", None)
        data.pop("changes", None)
    data["schema_version"] = (
        "option_performance_cash_conversion_correction.output.v1"
        if correct
        else "option_performance_cash_conversion_backfill.output.v1"
    )
    data["dry_run"] = not apply
    if correct:
        data["correctable_conversion_count"] = data["preview_conversion_count"]
        data["corrected_conversion_count"] = data["migrated_conversion_count"]
        data["audit_id"] = data.get("batch_id") if apply else None
    data["scope"] = {
        "config_key": resolved_config_key,
        "account": str(args.account or "").strip().lower() or None,
        "broker": str(args.broker or "").strip() or None,
        "start_date": str(args.start_date or "").strip() or None,
        "end_date": str(args.end_date or "").strip() or None,
    }
    data["meta"] = {
        "config_path": mask_path(config_path),
        "data_config": mask_path(data_config_path),
    }
    return data


def _backfill_cash_conversion(args: argparse.Namespace) -> dict[str, Any]:
    return _migrate_cash_conversion(args, correct=False)


def _correct_cash_conversion(args: argparse.Namespace) -> dict[str, Any]:
    return _migrate_cash_conversion(args, correct=True)


def handle_option_performance_command(args: argparse.Namespace) -> dict[str, Any]:
    if args.option_performance_command == "serve":
        from src.application.performance.query_http import create_performance_query_server

        try:
            server = create_performance_query_server(
                config_key=_effective_config_key(args), config_path=args.config_path,
                data_config=args.data_config, port=args.port,
                token=os.environ.get("OM_PERFORMANCE_SERVICE_TOKEN", ""),
                **({"evidence_file": args.evidence_file} if getattr(args, "evidence_file", None) else {}),
            )
        except PerformanceQueryError as exc:
            raise AgentToolError(exc.code, exc.message, hint=exc.hint, details=exc.details) from exc
        with server:
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
        return {"status": "stopped"}

    if args.option_performance_command == "report":
        report_payload = _report_payload(args)
        is_v5 = is_v5_opening_cohort_payload(report_payload)
        presentation_keys = (
            ("view", "limit", "cursor")
            if is_v5
            else ("view", "group_by", "symbol", "limit", "cursor")
        )
        presentation_args: dict[str, Any] = {}
        for key in presentation_keys:
            val = getattr(args, key, None)
            if val is not None:
                presentation_args[key] = (
                    _parse_cli_group_by(val, is_v5=is_v5) if key == "group_by" else val
                )
        try:
            if presentation_args:
                if args.basis == "evaluation":
                    raise AgentToolError("INPUT_ERROR", "Evaluation does not use legacy row pagination.")
                from src.application.agent_tools.performance_presentation import present_option_performance

                base_payload = {k: v for k, v in report_payload.items() if v is not None}
                if not args.include_rows:
                    base_payload.pop("include_rows", None)
                req_payload = {**base_payload, **presentation_args}
                data, _warnings, _meta = present_option_performance(
                    req_payload,
                    query=lambda request, now_ms=None: option_performance_report_tool(
                        request,
                        now_ms=now_ms,
                        load_runtime_config=load_runtime_config,
                        resolve_public_data_config_path=resolve_public_data_config_path,
                        normalize_broker=normalize_broker,
                        resolve_option_positions_repo=open_performance_query_ledger_from_data_config,
                        build_option_period_performance=build_option_period_performance,
                        repo_base=repo_base,
                        mask_path=mask_path,
                    ),
                )
            else:
                data, _warnings, _meta = option_performance_report_tool(
                    report_payload,
                    load_runtime_config=load_runtime_config,
                    resolve_public_data_config_path=resolve_public_data_config_path,
                    normalize_broker=normalize_broker,
                    resolve_option_positions_repo=open_performance_query_ledger_from_data_config,
                    build_option_period_performance=build_option_period_performance,
                    repo_base=repo_base,
                    mask_path=mask_path,
                )
        except PerformanceQueryError as exc:
            raise AgentToolError(exc.code, exc.message, hint=exc.hint, details=exc.details) from exc
        return data

    if args.option_performance_command == "evidence" and args.evidence_command == "import":
        return _import_evidence(args)

    if args.option_performance_command == "evidence" and args.evidence_command == "capture":
        data, _warnings, _meta = capture_option_performance_evidence(
            _scope_payload(args),
            apply=bool(args.apply),
            load_runtime_config=load_runtime_config,
            resolve_public_data_config_path=resolve_public_data_config_path,
            normalize_broker=normalize_broker,
            resolve_option_positions_repo=open_position_ledger_from_data_config,
            open_performance_evidence_repository=open_performance_evidence_repository,
            repo_base=repo_base,
            mask_path=mask_path,
        )
        return data

    if (
        args.option_performance_command == "cash-conversion"
        and args.cash_conversion_command == "backfill"
    ):
        return _backfill_cash_conversion(args)

    if (
        args.option_performance_command == "cash-conversion"
        and args.cash_conversion_command == "correct"
    ):
        return _correct_cash_conversion(args)

    raise AgentToolError("INVALID_ARGUMENT", "unsupported option-performance command")


__all__ = ["add_option_performance_commands", "handle_option_performance_command"]
