from __future__ import annotations

from collections.abc import Mapping
import threading
from typing import Any, Callable

from src.infrastructure.fetch_control import check_fetch_control
from src.adapters.futu.retcodes import OpenDRetCode, classify_opend_error


_CONNECTION_ERROR_CODES = frozenset(
    {
        "CONNECTION_ERROR",
        "CONNECTION_RESET",
        "DISCONNECTED",
        "OPEND_TIMEOUT",
        "TIMEOUT",
        "TRANSIENT",
    }
)
_CONNECTION_ERROR_FIELDS = ("errors", "snapshot_errors", "spot_errors")
_CONNECTION_TEXT_HINTS = (
    "broken pipe",
    "cannot connect",
    "connection",
    "disconnected",
    "temporarily unavailable",
    "timed out",
    "timeout",
)


def _has_connection_text(value: Any, *, allow_generic_ret_error: bool) -> bool:
    text = str(value or "")
    low = text.lower()
    if allow_generic_ret_error and "ret_error" in low:
        return True
    return any(key in low for key in _CONNECTION_TEXT_HINTS)


def _has_connection_code(value: Any) -> bool:
    return str(value or "").strip().upper() in _CONNECTION_ERROR_CODES


def _provider_failure_meta(
    failure: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    meta = failure.get("meta")
    if isinstance(meta, Mapping):
        return meta
    if any(key in failure for key in ("error_code", *_CONNECTION_ERROR_FIELDS)):
        return failure
    return None


def _has_structured_provider_connection_error(
    failure: Mapping[str, Any],
) -> bool:
    meta = _provider_failure_meta(failure)
    if meta is None:
        return False

    # A top-level provider classification is health evidence; the top-level
    # human-readable error is not.  In particular, completeness code rewrites
    # must not hide (or fabricate) the nested connection cause.
    if _has_connection_code(meta.get("error_code")):
        return True
    for field in _CONNECTION_ERROR_FIELDS:
        items = meta.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if _has_connection_code(item.get("error_code")):
                return True
            if _has_connection_text(
                item.get("message") or item.get("error"),
                allow_generic_ret_error=False,
            ):
                return True
    return False


def is_gateway_connection_error(
    failure: Exception | Mapping[str, Any],
) -> bool:
    if isinstance(failure, Mapping):
        return _has_structured_provider_connection_error(failure)
    code = classify_opend_error(failure)
    if code is not OpenDRetCode.UNKNOWN:
        return code is OpenDRetCode.TRANSIENT
    return _has_connection_text(failure, allow_generic_ret_error=True)


class ThreadLocalFutuGatewayPool:
    """Reuse one Futu gateway per endpoint in each worker thread."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._registry_lock = threading.Lock()
        self._registry: list[Any] = []

    @staticmethod
    def _key(host: str, port: int, chain_cache: bool) -> tuple[str, int, bool]:
        return (str(host), int(port), bool(chain_cache))

    def _gateways(self) -> dict[tuple[str, int, bool], Any]:
        gateways = getattr(self._local, "gateways", None)
        if not isinstance(gateways, dict):
            gateways = {}
            self._local.gateways = gateways
        return gateways

    def get_gateway(
        self, *, host: str, port: int, chain_cache: bool,
        deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        from src.adapters.futu import gateway as futu_gateway

        check_fetch_control(deadline, cancelled)
        controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
        key = self._key(host, port, chain_cache)
        gateways = self._gateways()
        gateway = gateways.get(key)
        if gateway is not None:
            # Probe a cached proxy under this request, rather than its initialization controls.
            token = futu_gateway._FETCH_CONTROL.set((deadline, cancelled)) if controls else None
            try:
                checker = getattr(gateway, "is_connected", None)
                connected = checker is None or checker()
            except Exception:
                connected = False
            finally:
                if token is not None:
                    futu_gateway._FETCH_CONTROL.reset(token)
            check_fetch_control(deadline, cancelled)
            if connected:
                return gateway
            try:
                gateway.close()
            except Exception:
                pass
            gateways.pop(key, None)

        gateway = futu_gateway.build_ready_futu_quote_gateway(
            host=str(host),
            port=int(port),
            is_option_chain_cache_enabled=bool(chain_cache),
            **controls,
        )
        gateways[key] = gateway
        with self._registry_lock:
            self._registry.append(gateway)
        return gateway

    def close_current_thread(self) -> None:
        gateways = getattr(self._local, "gateways", None)
        if isinstance(gateways, dict):
            values = list(gateways.values())
            gateways.clear()
        else:
            values = []
        seen: set[int] = set()
        for gateway in values:
            if id(gateway) in seen:
                continue
            seen.add(id(gateway))
            try:
                gateway.close()
            except Exception:
                pass
        # Resource cleanup is not evidence of a successful provider result.
        # Reset only the worker-local connection-failure streak here; callers
        # record typed provider success explicitly through ``mark_success``.
        self._local.failure_count = 0

    def close_registered(self) -> None:
        with self._registry_lock:
            gateways = list(self._registry)
            self._registry.clear()
        for gateway in gateways:
            try:
                gateway.close()
            except Exception:
                pass

    def mark_failure(
        self,
        failure: Exception | Mapping[str, Any],
        *,
        close_after: int = 2,
    ) -> None:
        count = int(getattr(self._local, "failure_count", 0) or 0)
        if is_gateway_connection_error(failure):
            count += 1
        else:
            count = 0
        self._local.failure_count = count
        if count >= int(close_after):
            self.close_current_thread()

    def mark_success(self) -> None:
        self._local.failure_count = 0
