"""Pure WeChat iLink transport constants and error contract (zero internal dependencies)."""
from __future__ import annotations

from typing import Any, Callable

DEFAULT_ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
HttpJsonFn = Callable[..., dict[str, Any]]
ILINK_CHANNEL_VERSION = "1.0.0"


class WechatClawbotError(RuntimeError):
    def __init__(self, message: str, *, request_attempted: bool = False):
        super().__init__(message)
        self.request_attempted = request_attempted


__all__ = [
    "DEFAULT_ILINK_BASE_URL",
    "HttpJsonFn",
    "ILINK_CHANNEL_VERSION",
    "WechatClawbotError",
]
