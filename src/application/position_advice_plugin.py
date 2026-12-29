"""Business enablement and lazy access boundary for built-in Position Advice."""

from __future__ import annotations

from typing import Any

from domain.domain.close_advice import PositionAdviceUnavailableError
from src.application.plugin_runtime import PluginUnavailableError, plugin_installed, require_plugin


def position_advice_plugin_status(config: dict[str, Any] | None) -> str:
    """Inspect business enablement and built-in availability without importing the policy."""
    advice = config.get("close_advice") if isinstance(config, dict) else None
    if not isinstance(advice, dict) or not advice.get("enabled", False):
        return "disabled"
    return "available" if plugin_installed("position-advice") else "unavailable"


def require_position_advice_plugin() -> Any:
    """Lazily load the built-in Position Advice domain policy module."""
    try:
        return require_plugin("position-advice")
    except PluginUnavailableError as exc:
        raise PositionAdviceUnavailableError(
            "POSITION_ADVICE_UNAVAILABLE: built-in position-advice policy could not be loaded"
        ) from exc


def evaluate_close_advice(inp: Any) -> dict[str, Any]:
    return require_position_advice_plugin().evaluate_close_advice(inp)


__all__ = [
    "PositionAdviceUnavailableError",
    "position_advice_plugin_status",
    "require_position_advice_plugin",
    "evaluate_close_advice",
]
