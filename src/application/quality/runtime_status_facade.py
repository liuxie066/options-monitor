from __future__ import annotations

from typing import Any

from src.application.agent_tools.diagnostics import _private_runtime_status_tool
from src.application.trades.state_reconcile import trade_intake_preview_read_scope


def read_runtime_status(
    _tool_name: str,
    payload: dict[str, Any],
    *,
    include_legacy_llm_diagnostics: bool = False,
) -> dict[str, Any]:
    """Read the existing runtime-status application facade without the tool registry."""

    try:
        data, warnings, meta = _private_runtime_status_tool(
            payload,
            include_legacy_llm_diagnostics=include_legacy_llm_diagnostics,
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    return {
        "ok": True,
        "data": data,
        "warnings": warnings,
        "meta": meta,
    }


__all__ = ["read_runtime_status", "trade_intake_preview_read_scope"]
