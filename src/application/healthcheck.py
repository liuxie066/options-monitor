from __future__ import annotations

from typing import Any

from src.application.wheel.runtime_readiness import build_wheel_activation_readiness


def healthcheck_readiness_ok(payload: dict[str, Any]) -> bool:
    """Require successful execution and reject an explicit readiness failure."""
    if payload.get("ok") is not True:
        return False
    data = payload.get("data")
    summary = data.get("summary") if isinstance(data, dict) else None
    return not isinstance(summary, dict) or summary.get("ok") is not False


def run_healthcheck(
    *,
    config_key: str | None = None,
    config_path: str | None = None,
    data_config: str | None = None,
    accounts: list[str] | None = None,
    timeout_sec: int | None = None,
    opend_telnet_host: str | None = None,
    opend_telnet_port: int | None = None,
    audit_db: str | None = None,
    profile_path: str | None = None,
    env_file: str | None = None,
    include_service_status: bool = False,
) -> dict[str, Any]:
    from src.application.tool_execution import execute_tool

    payload: dict[str, Any] = {}
    if config_key:
        payload["config_key"] = str(config_key)
    if config_path:
        payload["config_path"] = str(config_path)
    if data_config:
        payload["data_config"] = str(data_config)
    if accounts:
        payload["accounts"] = list(accounts)
    if timeout_sec is not None:
        payload["timeout_sec"] = int(timeout_sec)
    if opend_telnet_host:
        payload["opend_telnet_host"] = str(opend_telnet_host)
    if opend_telnet_port:
        payload["opend_telnet_port"] = int(opend_telnet_port)
    if audit_db:
        payload["audit_db"] = str(audit_db)
    if profile_path:
        payload["profile_path"] = str(profile_path)
    if env_file:
        payload["env_file"] = str(env_file)
    if include_service_status:
        payload["include_service_status"] = True
    return execute_tool("healthcheck", payload)
