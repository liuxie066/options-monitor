"""Human entry for built-in and external official OM capabilities."""
from __future__ import annotations

import argparse
import json
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.plugin_distribution import install_plugin, list_plugins, uninstall_plugin
from src.application.plugin_runtime import external_plugin_ids


def add_plugin_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_plugins_spec

    build_group_subparser(subparsers, get_plugins_spec(external_plugin_ids()))


def handle_plugin_command(args: argparse.Namespace) -> int:
    try:
        if args.plugin_command == "list":
            result = list_plugins()
        else:
            fn = install_plugin if args.plugin_command == "install" else uninstall_plugin
            result = fn(args.plugin, confirm=bool(args.confirm))
    except (ValueError, OSError, TimeoutError) as exc:
        raise AgentToolError(code="PLUGIN_ERROR", message=str(exc),
                             hint="检查所用 OM 版本的官方 Release 与插件清单；内置能力随 OM 安装升级，不可独立安装/卸载；不要向运行包内置 Python 手动安装") from exc
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.plugin_command == "list":
        print(f"OM {result['om_version']} · {result['repo_root']}")
        labels = {
            "builtin": "内置（随 OM 安装升级）",
            "installed": "已安装",
            "not_installed": "未安装",
            "incompatible": "版本不兼容",
            "invalid": "安装损坏",
        }
        for row in result["plugins"]:
            print(f"{row['id']}: {labels[row['status']]} · {row.get('version') or '-'} · {row.get('source') or '-'}")
        print(result["note"])
    else:
        print(f"{result['plugin']}: {result['status']}")
        if result.get("directory"):
            print(f"插件目录：{result['directory']}")
        if result.get("asset"):
            print(f"官方资产：{result['release_tag']}/{result['asset']}\nSHA256：{result['sha256']}")
        if result.get("status") == "preview":
            print(f"确认执行：om plugins {args.plugin_command} {args.plugin} --confirm")
        print(result.get("note", ""))
    return 0 if result.get("ok") else 2
