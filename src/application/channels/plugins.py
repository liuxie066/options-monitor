"""Optional message transports and current authoring controls.

Importing this module never imports an SDK or enables a channel.
"""
from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.plugin_runtime import PLUGINS, plugin_installed

CHANNEL_PLUGIN_IDS = {"feishu": "feishu", "wechat_clawbot": "wechat"}
CHANNEL_PACKAGES = {channel: (PLUGINS[key]["distribution"], PLUGINS[key]["module"])
                    for channel, key in CHANNEL_PLUGIN_IDS.items()}
CHANNEL_FLAGS = frozenset({"enabled", "receive_enabled", "notify_enabled"})


def canonical_channel(channel: str) -> str:
    channel = {"feishu_app": "feishu", "wechat": "wechat_clawbot"}.get(channel, channel)
    if channel not in CHANNEL_PACKAGES:
        raise ValueError(f"unsupported message channel: {channel}")
    return channel


def channel_plugin_installed(channel: str) -> bool:
    return plugin_installed(CHANNEL_PLUGIN_IDS[canonical_channel(channel)])


def load_channel_plugin(channel: str, module: str | None = None) -> ModuleType:
    channel = canonical_channel(channel)
    plugin_id = CHANNEL_PLUGIN_IDS[channel]
    _distribution, root = CHANNEL_PACKAGES[channel]
    if not channel_plugin_installed(channel):
        raise AgentToolError(
            code="CHANNEL_PLUGIN_NOT_INSTALLED",
            message=f"{channel} built-in channel capability ({plugin_id}) is unavailable in this OM release",
            hint="运行 om plugins list 检查内置能力与可选依赖状态",
        )
    # An available capability's broken dependencies are genuine failures, not absence.
    return importlib.import_module(root + (f".{module}" if module else ""))


def channel_activity_enabled(config: dict[str, Any] | None, channel: str,
                             activity: str) -> bool:
    channel = canonical_channel(channel)
    if activity not in {"receive", "notify"}:
        raise ValueError(f"unsupported channel activity: {activity}")
    cfg = config or {}
    if "channels" not in cfg:
        # Preserve legacy explicitly invoked inbound and existing outbound gate.
        return activity == "receive" or (
            isinstance(cfg.get("notifications"), dict)
            and cfg["notifications"].get("enabled") is True)
    channels = cfg.get("channels")
    selected = channels.get(channel) if isinstance(channels, dict) else None
    if not isinstance(selected, dict):
        return False
    return selected.get("enabled") is True and selected.get(f"{activity}_enabled") is True
