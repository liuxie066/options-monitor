from __future__ import annotations

import argparse
from typing import Any

from src.application.quality.cutover import (
    activate_quality_hot_path_cutover,
    quality_hot_path_cutover_preview,
)
from src.application.quality.paths import (
    default_quality_hot_path_cutover_receipt_path,
)
from src.application.quality.service import OMQualityService


def add_quality_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.quality import get_spec

    build_group_subparser(subparsers, get_spec())


def handle_quality_command(args: argparse.Namespace) -> dict[str, Any]:
    service = OMQualityService()
    if args.quality_command == "status":
        account = getattr(args, "account", None)
        market = getattr(args, "market", None)
        dataset_id = getattr(args, "dataset_id", None)
        if any((account, market, dataset_id)):
            from src.application.agent_tools.quality import _quality_status_tool

            data, _warnings, _meta = _quality_status_tool(
                {
                    **({"account": account} if account else {}),
                    **({"market": market} if market else {}),
                    **({"dataset_id": dataset_id} if dataset_id else {}),
                }
            )
            return data
        payload = service.read_published()
        if payload is None:
            return {
                "ok": False,
                "error": {
                    "code": "QUALITY_STATUS_UNAVAILABLE",
                    "message": "No valid published OM quality status is available.",
                },
            }
        return payload
    if args.quality_command == "refresh":
        return service.refresh(
            config_keys=args.config_keys,
            deep=not bool(args.no_deep),
            day_end_strict=bool(args.day_end_strict),
        )
    if args.quality_command == "integrity-status":
        payload = service.read_integrity_published()
        return payload or {
            "ok": False,
            "error": {
                "code": "QUALITY_INTEGRITY_STATUS_UNAVAILABLE",
                "message": "No valid published OM quality integrity artifact is available.",
            },
        }
    if args.quality_command == "integrity":
        return service.refresh_integrity(
            config_keys=args.config_keys,
            deep=not bool(args.no_deep),
            day_end_strict=bool(args.day_end_strict),
        )
    if args.quality_command == "cutover":
        if not args.apply:
            return quality_hot_path_cutover_preview(args.evidence)
        return activate_quality_hot_path_cutover(
            args.evidence,
            receipt_path=default_quality_hot_path_cutover_receipt_path(),
        )
    if args.quality_command == "recheck-due":
        return service.refresh_if_due(config_keys=args.config_keys)
    raise ValueError(f"unsupported quality command: {args.quality_command}")


__all__ = ["add_quality_commands", "handle_quality_command"]
