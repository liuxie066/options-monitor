"""OpenD vendor probe construction, scope key, alert-family, and remediation semantics.

Pure Tick scheduling, rate-limit persistence, locking, and alert delivery remain
in core ``src/application/multi_tick_watchdog.py`` and
``src/application/multi_tick/opend_guard.py``; they access these OpenD semantics
exclusively through ``src/application/provider_admission.py``.
"""
from __future__ import annotations

import subprocess
from typing import Any, Callable, Iterable, Mapping

from src.application.account_config import (
    build_account_portfolio_source_plan,
    resolve_futu_account_ids,
)
from src.application.broker_identity import infer_futu_broker_settings_offline
from src.application import plugin_runtime

ProbeKey = tuple[str, int, str, tuple[str, ...], str]

OPEND_SKIP_CONSECUTIVE_GATE_CODES: frozenset[str] = frozenset({
    "OPEND_LOGIN_INVALID",
    "OPEND_NEEDS_PHONE_VERIFY",
    "OPEND_NEEDS_PIC_VERIFY",
})

_OPEND_REMEDIATION_HINTS: dict[str, str] = {
    "OPEND_NEEDS_PHONE_VERIFY": "请在 OpenD 完成手机验证",
    "OPEND_NEEDS_PIC_VERIFY": "请在 OpenD 完成图片验证",
    "OPEND_LOGIN_INVALID": "登录已失效，请重新登录 OpenD",
    "OPEND_RATE_LIMIT": "数据请求受限，请稍后重试",
    "OPEND_QOT_NOT_LOGINED": "OpenD 行情未登录，请登录后重试",
    "OPEND_TRD_NOT_LOGINED": "OpenD 交易未登录，请登录后重试",
    "OPEND_PORT_CLOSED": "无法连接 OpenD，请检查服务是否运行",
    "OPEND_NOT_READY": "OpenD 尚未就绪，请检查连接状态",
    "OPEND_API_ERROR": "OpenD 数据接口异常，请检查连接状态",
}


def build_opend_broker_probe_owners(
    base_cfg: Mapping[str, Any],
    accounts: Iterable[Any],
    *,
    require_installed_plugin: bool = True,
) -> dict[ProbeKey, list[str]]:
    owners_by_probe: dict[ProbeKey, list[str]] = {}
    if require_installed_plugin and not plugin_runtime.plugin_installed("broker-futu"):
        return owners_by_probe
    for raw_account in accounts:
        account = str(raw_account).strip()
        if not account:
            continue
        if build_account_portfolio_source_plan(base_cfg, account=account).primary_source != "futu":
            continue
        settings = infer_futu_broker_settings_offline(
            base_cfg,
            account=account,
            allow_shared_portfolio_in_multi_account=True,
        )
        key: ProbeKey = (
            str(settings.get("host") or "127.0.0.1"),
            int(settings.get("port") or 11111),
            "broker",
            tuple(sorted(resolve_futu_account_ids(base_cfg, account=account))),
            str(settings.get("trd_env") or "REAL"),
        )
        owners = owners_by_probe.setdefault(key, [])
        if account not in owners:
            owners.append(account)
    return owners_by_probe


def resolve_required_opend_probes(
    base_cfg: Mapping[str, Any],
    accounts: Iterable[Any],
    *,
    quote_provider_name: str,
    resolve_watchlist_config: Callable[[Any], Iterable[Any]],
    is_futu_fetch_source: Callable[[Any], bool],
    require_installed_broker_plugin: bool = True,
) -> list[ProbeKey]:
    probes: set[ProbeKey] = set()
    if quote_provider_name == "opend":
        for sym in resolve_watchlist_config(base_cfg):
            fetch = (sym or {}).get("fetch") or {}
            if is_futu_fetch_source(fetch.get("source")):
                probes.add(
                    (
                        str(fetch.get("host") or "127.0.0.1"),
                        int(fetch.get("port") or 11111),
                        "quote",
                        (),
                        "REAL",
                    )
                )
    probes.update(
        build_opend_broker_probe_owners(
            base_cfg,
            accounts,
            require_installed_plugin=require_installed_broker_plugin,
        ).keys()
    )
    return sorted(probes)


def opend_probe_scope_id(
    *,
    capability: str,
    host: str,
    port: int,
    account_ids: tuple[str, ...] | list[str] = (),
    trd_env: str = "REAL",
) -> str:
    cap = str(capability or "").strip().lower() or "both"
    host_key = str(host or "127.0.0.1").strip()
    port_num = int(port)
    if cap == "broker":
        env_key = str(trd_env or "REAL").strip().upper() or "REAL"
        ids_key = ",".join(sorted({str(v).strip() for v in (account_ids or ()) if str(v).strip()}))
        return f"broker:{host_key}:{port_num}:{env_key}:{ids_key}"
    return f"{cap}:{host_key}:{port_num}"


def classify_opend_alert_family(error_code: str) -> str:
    code = str(error_code or "").strip().upper()
    if code in {"OPEND_NEEDS_PHONE_VERIFY", "OPEND_NEEDS_PIC_VERIFY", "OPEND_LOGIN_INVALID"}:
        return "OPEND_LOGIN_ACTION_REQUIRED"
    if code in {"OPEND_PORT_CLOSED", "OPEND_NOT_READY", "OPEND_QOT_NOT_LOGINED", "OPEND_API_ERROR"}:
        return "OPEND_UNHEALTHY"
    if code.startswith("OPEND_"):
        return code
    return code or "OPEND_UNKNOWN"


def opend_error_remediation_hint(error_code: str) -> str:
    return _OPEND_REMEDIATION_HINTS.get(str(error_code), "请检查 OpenD 连接状态")


def is_opend_skip_consecutive_gate_code(error_code: str) -> bool:
    return str(error_code or "").strip().upper() in OPEND_SKIP_CONSECUTIVE_GATE_CODES


def classify_opend_watchdog_exception(exc: BaseException) -> str:
    return "OPEND_TIMEOUT" if isinstance(exc, subprocess.TimeoutExpired) else "OPEND_API_ERROR"


__all__ = [
    "OPEND_SKIP_CONSECUTIVE_GATE_CODES",
    "ProbeKey",
    "build_opend_broker_probe_owners",
    "classify_opend_alert_family",
    "classify_opend_watchdog_exception",
    "is_opend_skip_consecutive_gate_code",
    "opend_error_remediation_hint",
    "opend_probe_scope_id",
    "resolve_required_opend_probes",
]
