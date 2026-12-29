from __future__ import annotations

from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.operation_store import InboundOperationStore


def handle_model_operation(
    intent: Any,
    request: BotInboundRequest,
    *,
    command_id: str,
    store: InboundOperationStore,
    deps: Any = None,
) -> dict[str, Any]:
    """Retired entrypoint for /model commands."""
    del request, command_id, store, deps
    raise AgentToolError(
        code="UNSUPPORTED_OPERATION",
        message="/model 及模型切换确认入口已退役，历史预览只读，禁止写入模型配置。",
        hint="使用 /help 查看支持的命令。",
        details={"intent_name": intent.intent_name, "retired": True},
    )


__all__ = ["handle_model_operation"]
