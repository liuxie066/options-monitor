"""Neutral error codes and exceptions for provider ports."""
from __future__ import annotations

from enum import Enum


class PortErrorCode(str, Enum):
    CAPABILITY_UNAVAILABLE = "capability_unavailable"
    CAPABILITY_UNSUPPORTED = "capability_unsupported"
    ROUTE_UNAVAILABLE = "route_unavailable"
    AUTH_REQUIRED = "auth_required"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    UNREACHABLE = "unreachable"
    DATA_INVALID = "data_invalid"
    PROVIDER_ERROR = "provider_error"


class PortError(RuntimeError):
    """Base error raised across provider port boundaries."""

    def __init__(
        self,
        message: str,
        *,
        code: PortErrorCode = PortErrorCode.PROVIDER_ERROR,
        provider: str | None = None,
        detail: str = "",
        retry_after_ms: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        self.code = code
        self.provider = str(provider).strip() if provider is not None and str(provider).strip() else None
        self.detail = str(detail or "")
        self.retry_after_ms = retry_after_ms
        self.provider_code = provider_code
        super().__init__(message)


class PortCapabilityUnavailableError(PortError):
    """Raised when a capability or sub-capability is unavailable or unsupported."""

    def __init__(
        self,
        message: str,
        *,
        code: PortErrorCode = PortErrorCode.CAPABILITY_UNSUPPORTED,
        provider: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, code=code, provider=provider, detail=detail)


class PortRouteUnavailableError(PortError):
    """Raised when a required provider route is missing or conflicting."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, code=PortErrorCode.ROUTE_UNAVAILABLE, provider=provider, detail=detail)


class PortRateLimitError(PortError):
    """Raised when a provider rejects a request due to rate limiting."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        detail: str = "",
        retry_after_ms: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(
            message,
            code=PortErrorCode.RATE_LIMITED,
            provider=provider,
            detail=detail,
            retry_after_ms=retry_after_ms,
            provider_code=provider_code,
        )


class PortAuthRequiredError(PortError):
    """Raised when terminal broker/provider authentication or verification is required."""

    def __init__(
        self,
        *,
        error_code: str,
        message: str,
        detail: str = "",
        provider: str | None = None,
    ) -> None:
        self.error_code = str(error_code)
        self.message = str(message)
        suffix = f": {detail}" if detail else ""
        super().__init__(
            f"{self.error_code} {self.message}{suffix}",
            code=PortErrorCode.AUTH_REQUIRED,
            provider=provider,
            detail=detail,
            provider_code=self.error_code,
        )


class PortCancelledError(PortError):
    """Raised when a provider startup or stream wait is cancelled by caller control."""

    def __init__(
        self,
        message: str = "provider operation cancelled",
        *,
        provider: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, code=PortErrorCode.CANCELLED, provider=provider, detail=detail)


class PortDataInvalidError(PortError):
    """Raised when provider payloads are malformed, incomplete, or mismatched in scope."""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        detail: str = "",
    ) -> None:
        super().__init__(message, code=PortErrorCode.DATA_INVALID, provider=provider, detail=detail)


__all__ = [
    "PortAuthRequiredError",
    "PortCancelledError",
    "PortCapabilityUnavailableError",
    "PortDataInvalidError",
    "PortError",
    "PortErrorCode",
    "PortRateLimitError",
    "PortRouteUnavailableError",
]
