"""Read-only CLI entry for built-in OM capabilities and optional SDK readiness."""
from __future__ import annotations

import argparse
import json
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.plugin_runtime import list_plugins


def add_plugin_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_plugins_spec

    build_group_subparser(subparsers, get_plugins_spec())


def handle_plugin_command(args: argparse.Namespace) -> int:
    try:
        if args.plugin_command == "list":
            result = list_plugins()
        else:
            raise ValueError(f"unsupported plugins action: {args.plugin_command}")
    except (ValueError, OSError, TimeoutError) as exc:
        raise AgentToolError(
            code="PLUGIN_ERROR",
            message=str(exc),
            hint="运行 om plugins list 检查内置能力与可选 SDK 就绪状态",
        ) from exc

    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"OM {result['om_version']} · {result['repo_root']}")
        labels = {
            "builtin": "内置（随 OM 安装升级）",
            "invalid": "内置异常",
        }
        sdk_labels = {
            "included": "核心自带",
            "ready": "可选 SDK 就绪",
            "not_installed": "可选 SDK 未安装",
            "incompatible": "可选 SDK 版本不兼容",
        }
        for row in result["plugins"]:
            sdk_status = str(row.get("sdk_status") or "included")
            sdk_text = sdk_labels.get(sdk_status, sdk_status)
            if row.get("sdk_distribution"):
                ver = f"=={row['sdk_version']}" if row.get("sdk_version") else ""
                sdk_text = f"{sdk_text} ({row['sdk_distribution']}{ver})"
            print(f"{row['id']}: {labels.get(row['status'], row['status'])} · {row.get('version') or '-'} · {sdk_text}")
            if row.get("sdk_hint"):
                print(f"  {row['sdk_hint']}")
        for warning in result.get("warnings") or []:
            print(f"告警：{warning}")
        print(result["note"])
    return 0 if result.get("ok") else 2
