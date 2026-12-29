"""CLI handlers for `om version` and `om version update`."""
from __future__ import annotations

import argparse
from collections.abc import Callable
import json
from pathlib import Path
import sys
from typing import Any

from src.application.agent_tool_contracts import AgentToolError, build_response, mask_path
from src.application.runtime_paths import repo_base
from src.application.write_contract import attach_write_contract
from src.interfaces.cli.cli_runtime import emit_error_json, emit_json, is_json_mode


def handle_version_update_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path] = repo_base,
) -> int:
    from src.application.agent_tools.operations_impl import version_update_tool
    from src.application.agent_tools.runtime import _validate_version_update_input
    from src.application.version_check import update_local_version

    apply_flag = bool(getattr(args, "apply", False))
    confirm_flag = bool(getattr(args, "confirm", False))
    if apply_flag and not confirm_flag:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="version update --apply requires --confirm",
            hint="Run without --apply to preview, then retry with --apply --confirm.",
        )
    if confirm_flag and not apply_flag:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="version update requires --apply together with --confirm",
        )
    payload: dict[str, Any] = {
        "apply": apply_flag,
        "confirm": confirm_flag,
        "allow_downgrade": bool(getattr(args, "allow_downgrade", False)),
        "remote_name": getattr(args, "remote_name", "origin") or "origin",
    }
    for key in ("target_version", "bump", "recommendation_digest", "expected_base_version", "expected_target_version"):
        val = getattr(args, key, None)
        if val is not None:
            payload[key] = val
    _validate_version_update_input(payload)
    data, warnings, meta = version_update_tool(
        payload,
        update_local_version=update_local_version,
        repo_base=repo_base_fn,
        mask_path=lambda value: mask_path(value) or "...",
    )
    if isinstance(data, dict) and data.get("status") == "stale":
        return emit_error_json(
            AgentToolError(
                code="STALE_PREVIEW",
                message=str(data.get("message") or "release version recommendation is stale"),
                details=data,
            ),
            tool_name="version.update",
            exit_code=2,
            extra_data=data,
        )
    write_info = data.get("write") if isinstance(data, dict) and isinstance(data.get("write"), dict) else {}
    write_applied = bool(data.get("changed")) if "changed" in data else bool(write_info.get("changed"))
    before_ver = (
        data.get("current_version")
        or (data.get("base") or {}).get("version")
        if isinstance(data, dict)
        else None
    )
    after_ver = (
        data.get("target_version")
        or (data.get("recommendation") or {}).get("target_version")
        if isinstance(data, dict)
        else None
    )
    contracted = attach_write_contract(
        dict(data) if isinstance(data, dict) else {"result": data},
        dry_run=not apply_flag,
        write_applied=write_applied,
        audit_id=None,
        generate_audit_id=bool(apply_flag and write_applied),
        rollback_hint="restore previous VERSION value if needed",
        before_summary={"version": before_ver},
        after_summary={"version": after_ver},
    )
    return emit_json(
        build_response(tool_name="version.update", ok=True, data=contracted, warnings=warnings, meta=meta)
    )


def handle_version_command(
    args: argparse.Namespace,
    *,
    check_version_update_fn: Callable[..., dict[str, Any]],
    repo_base_fn: Callable[[], Path] = repo_base,
) -> int:
    if getattr(args, "version_command", None) == "update":
        return handle_version_update_command(args, repo_base_fn=repo_base_fn)
    remote_name = getattr(args, "remote_name", "origin")
    payload = check_version_update_fn(remote_name=remote_name) if remote_name != "origin" else check_version_update_fn()
    if is_json_mode():
        return emit_json(payload)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return 0


__all__ = [
    "handle_version_command",
    "handle_version_update_command",
]
