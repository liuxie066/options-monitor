"""Offline self-describing CLI schema compatibility facade for `./om --schema`.

All public CLI commands are declared via single-source `CommandGroupSpec`
definitions under `src.interfaces.cli.specs` and indexed by
`src.interfaces.cli.registry`. This module preserves the historical public
symbols and delegates directly to `src.interfaces.cli.registry`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from domain.domain.version_format import VERSION_RE as VERSION_RE
from src.application.agent_tool_contracts import AgentToolError as AgentToolError
from src.application.runtime_paths import repo_base as repo_base
from src.interfaces.cli.cli_runtime import (
    emit_error_json as emit_error_json,
    emit_json as emit_json,
    extract_command_tokens as extract_command_tokens,
)
from src.interfaces.cli.command_spec import (
    APPROVAL_MODEL,
    APPROVAL_NOTE,
    GLOBAL_FLAGS,
    SCHEMA_VERSION,
)


def build_root_schema(*, repo_root: Path | None = None) -> dict[str, Any]:
    from src.interfaces.cli.registry import build_root_schema as _build_root_schema

    return _build_root_schema(repo_root=repo_root)


def resolve_schema(tokens: list[str], *, repo_root: Path | None = None) -> dict[str, Any]:
    """Resolve top-level, resource-level, or action-level schema offline."""
    from src.interfaces.cli.registry import resolve_schema as _resolve_schema

    return _resolve_schema(tokens, repo_root=repo_root)


def handle_schema_request(argv: list[str], *, repo_root: Path | None = None) -> int:
    """Resolve and emit schema JSON strictly offline without touching .env or user_record."""
    from src.interfaces.cli.registry import handle_schema_request as _handle_schema_request

    return _handle_schema_request(argv, repo_root=repo_root)


__all__ = [
    "APPROVAL_MODEL",
    "APPROVAL_NOTE",
    "GLOBAL_FLAGS",
    "SCHEMA_VERSION",
    "build_root_schema",
    "handle_schema_request",
    "resolve_schema",
]
