from __future__ import annotations

from pathlib import Path
from typing import Mapping

from src.application.agent_tool_config import repo_base
from src.application.agent_tool_contracts import AgentToolError, mask_path
from src.application.settings import build_effective_env
from src.infrastructure.private_storage import private_path


def default_audit_db_path(
    *,
    repo_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    root = Path(repo_root).expanduser() if repo_root is not None else repo_base()
    values = environ if environ is not None else build_effective_env(repo_root=repo_root).values
    raw = str(values.get("OM_INBOUND_AUDIT_DB") or "").strip()
    if raw:
        path = Path(raw).expanduser()
        return private_path(path if path.is_absolute() else root / path)
    return private_path(root / "output_shared" / "state" / "inbound_control.sqlite3")


def resolve_audit_db_path(
    audit_db: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    if audit_db is not None and str(audit_db).strip():
        return private_path(audit_db)
    return default_audit_db_path(repo_root=repo_root, environ=environ)


def inbound_sqlite_error(path: Path, exc: BaseException) -> AgentToolError:
    return AgentToolError(
        code="CONFIG_ERROR",
        message="failed to open inbound audit SQLite database",
        hint="Set OM_INBOUND_AUDIT_DB to a writable SQLite path, or pass --audit-db for local one-shot testing.",
        details={
            "audit_db": mask_path(path),
            "error_type": type(exc).__name__,
        },
    )


__all__ = ["default_audit_db_path", "inbound_sqlite_error", "resolve_audit_db_path"]
