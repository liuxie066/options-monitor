from __future__ import annotations

from typing import Any

import src.application.tool_execution as tool_execution


def run_scan(
    *,
    config_key: str | None = None,
    config_path: str | None = None,
    data_config: str | None = None,
    output_dir: str | None = None,
    symbols: list[str] | None = None,
    top_n: int | None = None,
    no_context: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if config_key:
        payload["config_key"] = str(config_key)
    if config_path:
        payload["config_path"] = str(config_path)
    if data_config:
        payload["data_config"] = str(data_config)
    if output_dir:
        payload["output_dir"] = str(output_dir)
    if symbols:
        payload["symbols"] = list(symbols)
    if top_n is not None:
        payload["top_n"] = int(top_n)
    if no_context:
        payload["no_context"] = True
    return tool_execution.execute_tool("scan_opportunities", payload)
