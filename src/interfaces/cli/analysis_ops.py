"""CLI entrypoint for `om analysis weekly`."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.analysis.live_runtime import (
    render_weekly_analysis_markdown,
    run_weekly_analysis,
)
from src.application.runtime_paths import resolve_runtime_root
from src.interfaces.cli.cli_runtime import emit_json, is_json_mode


def add_analysis_commands(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "analysis",
        help="沙箱 AI 分析入口（周报分析）",
    )
    analysis_sub = parser.add_subparsers(dest="analysis_command", required=True)

    weekly = analysis_sub.add_parser("weekly", help="基于 config_review 周报产物运行 Mode B AI 分析")
    weekly.add_argument("--run-id", default=None, help="指定 config_review 的 run_id；默认使用最近一次成功运行")
    weekly.add_argument("--runtime-root", default=None)
    weekly.add_argument("--market", action="append", choices=("US", "HK", "us", "hk"), default=None, help="限定分析市场，可重复传入")
    weekly.add_argument("--account", action="append", default=None, help="限定真实账户名，可重复传入")
    weekly.add_argument("--model", default=None, help="覆盖模型 ID（默认 deepseek-chat）")
    weekly.add_argument("--require-delivered", action="store_true", help="要求源周报已送达后才允许分析")
    weekly.add_argument("--no-analysis", action="store_true", help="显式关闭并跳过本次分析")
    weekly.add_argument("--no-save", action="store_true", help="不写入 <run_dir>/analysis/ 产物文件")
    weekly.add_argument("--json", action="store_true")


def handle_analysis_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path],
) -> int:
    command = str(getattr(args, "analysis_command", "") or "")
    if command != "weekly":
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported analysis command: {command}")

    repo_root = repo_base_fn()
    runtime_root = resolve_runtime_root(
        repo_root=repo_root,
        runtime_root=getattr(args, "runtime_root", None),
    ).runtime_root
    result = run_weekly_analysis(
        runtime_root=runtime_root,
        source_run_id=getattr(args, "run_id", None),
        markets=getattr(args, "market", None),
        accounts=getattr(args, "account", None),
        require_delivered=bool(getattr(args, "require_delivered", False)),
        enabled=False if getattr(args, "no_analysis", False) else None,
        model_id=getattr(args, "model", None),
        save_artifacts=not bool(getattr(args, "no_save", False)),
    )
    if getattr(args, "json", False) or is_json_mode():
        emit_json(result)
    else:
        sys.stdout.write(render_weekly_analysis_markdown(result))
    return 0 if result.get("ok", False) or result.get("status") == "skipped" else 2


__all__ = ["add_analysis_commands", "handle_analysis_command"]
