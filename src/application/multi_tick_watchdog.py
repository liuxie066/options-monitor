from __future__ import annotations

import inspect
import json
import subprocess
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable

from src.application.account_config import build_account_portfolio_source_plan, resolve_futu_account_ids
from src.application.futu_portfolio_context import infer_futu_portfolio_settings
from src.application.provider_admission import require_market_quote_port
from src.application.multi_tick.opend_guard import (
    mark_opend_phone_verify_pending as _default_mark_opend_phone_verify_pending,
    opend_probe_scope_id,
    send_opend_alert as _default_send_opend_alert,
    send_opend_recovery_notice as _default_send_opend_recovery_notice,
)
from src.application.plugin_runtime import plugin_installed
from src.infrastructure.fetch_control import _FetchControlTimeout

_ProbeKey = tuple[str, int, str, tuple[str, ...], str]
_SKIP_CONSECUTIVE_GATE_CODES = frozenset({
    "OPEND_LOGIN_INVALID",
    "OPEND_NEEDS_PHONE_VERIFY",
    "OPEND_NEEDS_PIC_VERIFY",
})


def _broker_probe_owners(
    base_cfg,
    accounts,
    *,
    require_installed_plugin: bool = True,
) -> dict[_ProbeKey, list[str]]:
    owners_by_probe: dict[_ProbeKey, list[str]] = {}
    if require_installed_plugin and not plugin_installed("broker-futu"):
        return owners_by_probe
    for raw_account in accounts:
        account = str(raw_account).strip()
        if not account:
            continue
        if build_account_portfolio_source_plan(base_cfg, account=account).primary_source != "futu":
            continue
        settings = infer_futu_portfolio_settings(base_cfg, account=account)
        key: _ProbeKey = (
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


def required_opend_probes(
    base_cfg,
    accounts,
    *,
    resolve_watchlist_config,
    is_futu_fetch_source,
    require_installed_broker_plugin: bool = True,
):
    """Quote selection and broker authority are independent capability requirements."""
    probes: set[_ProbeKey] = set()
    if require_market_quote_port(base_cfg).provider_name == "opend":
        for sym in resolve_watchlist_config(base_cfg):
            fetch = (sym or {}).get("fetch") or {}
            if is_futu_fetch_source(fetch.get("source")):
                probes.add((str(fetch.get("host") or "127.0.0.1"),
                            int(fetch.get("port") or 11111), "quote", (), "REAL"))
    probes.update(
        _broker_probe_owners(
            base_cfg,
            accounts,
            require_installed_plugin=require_installed_broker_plugin,
        ).keys()
    )
    return sorted(probes)


@dataclass(frozen=True)
class MultiTickWatchdogOutcome:
    should_continue: bool
    return_code: int
    healthy_accounts: tuple[str, ...] = ()
    blocked_accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    verified_probe_scope_ids: frozenset[str] = frozenset()


def _invoke_mark_phone_verify_pending(
    fn,
    base,
    *,
    detail: str,
    scope_id: str | None = None,
    capability: str | None = None,
    host: str | None = None,
    port: int | None = None,
    trd_env: str | None = None,
    account_ids: tuple[str, ...] = (),
    accounts: list[str] | None = None,
) -> None:
    scoped_kwargs = {
        "detail": detail,
        "scope_id": scope_id,
        "capability": capability,
        "host": host,
        "port": port,
        "trd_env": trd_env,
        "account_ids": account_ids,
        "accounts": accounts,
    }
    if fn is _default_mark_opend_phone_verify_pending:
        fn(base, **scoped_kwargs)
        return
    try:
        sig = inspect.signature(fn)
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if has_var_kw or "scope_id" in sig.parameters:
            fn(base, **scoped_kwargs)
            return
    except (TypeError, ValueError):
        pass
    fn(base, detail=detail)


def _execute_single_probe(
    probe: _ProbeKey,
    *,
    vpy,
    base,
    allow_operational_side_effects: bool,
    watchdog_timeout_sec: int,
    retry_enabled: bool,
    retry_interval_sec: float,
    retry_timeout_sec: float,
    success_threshold: int,
    run_opend_watchdog,
    parse_last_json_obj,
    classify_failure,
    audit_fn: Callable[..., Any],
    owner_accounts: list[str] | None = None,
) -> dict[str, Any] | None:
    host, port, capability, account_ids, trd_env = probe
    try:
        broker_binding = (
            {"expected_account_ids": list(account_ids), "trd_env": trd_env}
            if capability == "broker"
            else {}
        )
        wd0 = run_opend_watchdog(
            vpy=vpy,
            base=base,
            host=str(host),
            port=int(port),
            ensure=allow_operational_side_effects,
            timeout_sec=watchdog_timeout_sec,
            retry_enabled=retry_enabled,
            retry_interval_sec=retry_interval_sec,
            retry_timeout_sec=retry_timeout_sec,
            success_threshold=success_threshold,
            required_capability=capability,
            **broker_binding,
        )
        if isinstance(wd0, dict):
            payload0 = wd0
            ok0 = bool(payload0.get("ok"))
            returncode = 0 if ok0 else 2
            detail_text = json.dumps(payload0, ensure_ascii=False)
        else:
            payload0 = parse_last_json_obj((wd0.stdout or "") + "\n" + (wd0.stderr or ""))
            ok0 = bool(payload0.get("ok")) if payload0 else (wd0.returncode == 0)
            returncode = int(wd0.returncode)
            detail_text = ((wd0.stdout or "") + "\n" + (wd0.stderr or "")).strip()
        extra: dict[str, Any] = {
            "host": str(host),
            "port": int(port),
            "capability": capability,
            "returncode": returncode,
        }
        if owner_accounts is not None:
            extra["accounts"] = list(owner_accounts)
        audit_fn(
            "tool_call",
            "opend_watchdog_result",
            status=("ok" if ok0 else "error"),
            tool_name="opend_watchdog",
            extra=extra,
        )
        if not ok0:
            return {
                "host": host,
                "port": port,
                "capability": capability,
                "account_ids": account_ids,
                "trd_env": trd_env,
                "scope_id": opend_probe_scope_id(
                    capability=capability,
                    host=host,
                    port=port,
                    account_ids=account_ids,
                    trd_env=trd_env,
                ),
                "payload": payload0,
                "detail": detail_text,
            }
        return None
    except _FetchControlTimeout:
        raise
    except Exception as exc:
        watchdog_timed_out = isinstance(exc, subprocess.TimeoutExpired)
        classified = classify_failure(
            exc=exc,
            upstream="opend",
            error_code=("OPEND_TIMEOUT" if watchdog_timed_out else "OPEND_API_ERROR"),
            message=str(exc),
        )
        return {
            "host": host,
            "port": port,
            "capability": capability,
            "account_ids": account_ids,
            "trd_env": trd_env,
            "scope_id": opend_probe_scope_id(
                capability=capability,
                host=host,
                port=port,
                account_ids=account_ids,
                trd_env=trd_env,
            ),
            "payload": {
                "ok": False,
                "error_code": str(classified.get("error_code") or "OPEND_API_ERROR"),
                "message": "OpenD 看门狗执行失败",
                "category": classified.get("category"),
            },
            "detail": f"{type(exc).__name__}: {exc}",
        }


def _resolve_unhealthy_record(
    unhealthy: dict[str, Any],
    *,
    resolve_multi_tick_engine_entrypoint,
    build_opend_unhealthy_execution_plan,
) -> dict[str, Any]:
    payload = unhealthy.get("payload") or {}
    error_code = str(payload.get("error_code") or "OPEND_API_ERROR")
    msg = str(payload.get("message") or payload.get("error") or "OpenD 不健康")
    detail = str(unhealthy.get("detail") or "")
    host = unhealthy.get("host")
    port = unhealthy.get("port")
    opend_plan = resolve_multi_tick_engine_entrypoint(
        opend_unhealthy={
            "error_code": error_code,
            "degraded": False,
            "message_text": msg,
            "detail_text": detail,
            "host": host,
            "port": port,
        }
    ).get("watchdog") or build_opend_unhealthy_execution_plan(
        error_code=error_code,
        degraded=False,
        message_text=msg,
        detail_text=detail,
        host=host,
        port=port,
    )
    return {
        "host": host,
        "port": port,
        "capability": unhealthy.get("capability"),
        "account_ids": tuple(unhealthy.get("account_ids") or ()),
        "trd_env": str(unhealthy.get("trd_env") or "REAL"),
        "scope_id": unhealthy.get("scope_id"),
        "error_code": error_code,
        "message": msg,
        "detail": detail,
        "opend_plan": opend_plan,
        "alert_message_text": str(opend_plan.get("alert_message_text") or msg),
        "alert_detail": str(opend_plan.get("alert_detail") or detail),
        "skip_alert": False,
    }


def _write_blocked_account_last_run(
    *,
    base,
    account: str,
    now: str,
    error_code: str,
    message: str,
    state_repo,
    audit_fn: Callable[..., Any],
    runlog,
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
) -> bool:
    acct0 = str(account).strip().lower()
    if not acct0:
        return True
    try:
        state_repo.write_account_last_run(
            base,
            acct0,
            {
                "last_run_utc": now,
                "sent": False,
                "reason": "opend_unhealthy",
                "error_code": error_code,
                "detail": message,
            },
        )
        audit_fn("write", "write_account_last_run", account=acct0, error_code=error_code)
        return True
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        audit_fn(
            "write",
            "write_account_last_run_failed",
            account=acct0,
            status="error",
            error_code="ACCOUNT_LAST_RUN_WRITE_FAILED",
            message=err_text,
            extra={"source_error_code": error_code},
        )
        runlog.safe_event(
            "watchdog",
            "error",
            error_code="ACCOUNT_LAST_RUN_WRITE_FAILED",
            message=f"write_account_last_run failed for {acct0}: {err_text}",
            data=safe_data_fn({"account": acct0, "source_error_code": error_code}),
        )
        return False


def _accepts_kwarg(fn, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return (
        name in sig.parameters
        or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    )


def _send_opend_alert_safely(
    *,
    send_opend_alert,
    base,
    base_cfg: dict[str, Any],
    error_code: str,
    message_text: str,
    detail: str,
    no_send: bool,
    skip_consecutive_gate: bool,
    audit_fn: Callable[..., Any],
    runlog,
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
    scope: str | None = None,
    account: str | None = None,
) -> tuple[bool, bool]:
    extra_kwargs: dict[str, Any] = {}
    if scope is not None:
        extra_kwargs["scope"] = scope
    if account is not None:
        extra_kwargs["account"] = account
    if send_opend_alert is _default_send_opend_alert or _accepts_kwarg(send_opend_alert, "raise_on_infra_error"):
        extra_kwargs["raise_on_infra_error"] = True
    try:
        submitted = bool(send_opend_alert(
            base,
            base_cfg,
            error_code=error_code,
            message_text=message_text,
            detail=detail,
            no_send=no_send,
            skip_consecutive_gate=skip_consecutive_gate,
            **extra_kwargs,
        ))
        audit_kwargs: dict[str, Any] = {
            "status": "ok" if submitted else "skip",
            "error_code": error_code,
            "message": "submitted" if submitted else "not_submitted",
        }
        if account is not None:
            audit_kwargs["account"] = account
        audit_fn("notify", "send_opend_alert", **audit_kwargs)
        return submitted, False
    except Exception as exc:
        err_text = f"{type(exc).__name__}: {exc}"
        audit_kwargs = {
            "status": "error",
            "error_code": "OPEND_ALERT_INFRA_FAILED",
            "message": err_text,
            "extra": {"source_error_code": error_code},
        }
        if account is not None:
            audit_kwargs["account"] = account
        audit_fn("notify", "send_opend_alert_failed", **audit_kwargs)
        runlog.safe_event(
            "watchdog",
            "error",
            error_code="OPEND_ALERT_INFRA_FAILED",
            message=f"send_opend_alert failed: {err_text}",
            data=safe_data_fn({
                "source_error_code": error_code,
                **({"account": account} if account is not None else {}),
            }),
        )
        return False, True


def run_multi_tick_watchdog(
    *,
    base,
    base_cfg: dict[str, Any],
    accounts: list[str],
    no_send: bool,
    vpy,
    runlog,
    safe_data_fn: Callable[[dict[str, Any]], dict[str, Any]],
    utc_now_fn: Callable[[], str],
    audit_fn: Callable[..., Any],
    on_guard_failure: Callable[[str, str], Any],
    run_opend_watchdog,
    parse_last_json_obj,
    classify_failure,
    resolve_watchlist_config,
    is_futu_fetch_source,
    resolve_multi_tick_engine_entrypoint,
    build_opend_unhealthy_execution_plan,
    mark_opend_phone_verify_pending,
    send_opend_alert,
    send_opend_recovery_notice,
    state_repo,
    allow_operational_side_effects: bool = True,
    paused_phone_verify_accounts: dict[str, dict[str, Any]] | None = None,
) -> MultiTickWatchdogOutcome:
    t_watchdog0 = monotonic()
    normalized_accounts = [str(a).strip() for a in (accounts or []) if str(a).strip()]
    paused_map = dict(paused_phone_verify_accounts or {})
    verified_probe_scope_ids: set[str] = set()
    runlog.safe_event("watchdog", "start")
    audit_fn("tool_call", "opend_watchdog_start", tool_name="opend_watchdog")
    try:
        probes = required_opend_probes(
            base_cfg,
            normalized_accounts,
            resolve_watchlist_config=resolve_watchlist_config,
            is_futu_fetch_source=is_futu_fetch_source,
        )
        if probes:
            wd_cfg = (base_cfg or {}).get("watchdog") or {}
            retry_enabled = bool(wd_cfg.get("retry_enabled", True))
            retry_interval_sec = float(wd_cfg.get("retry_interval_sec", 3.0))
            retry_timeout_sec = float(wd_cfg.get("retry_timeout_sec", 25.0))
            success_threshold = int(wd_cfg.get("success_threshold", 2))
            # Base watchdog timeout budget; enough for port check + get_global_state.
            # When retry is enabled the watchdog itself runs the window, so add
            # the retry budget on top.
            _BASE_WATCHDOG_TIMEOUT_SEC = 35
            watchdog_timeout_sec = (
                int(retry_timeout_sec) + _BASE_WATCHDOG_TIMEOUT_SEC if retry_enabled else _BASE_WATCHDOG_TIMEOUT_SEC
            )
            shared_probes = [probe for probe in probes if probe[2] != "broker"]
            broker_probes = [probe for probe in probes if probe[2] == "broker"]

            # Layer 1: shared quote (or combined) probes fail closed for the whole batch.
            shared_unhealthy = None
            for probe in shared_probes:
                shared_unhealthy = _execute_single_probe(
                    probe,
                    vpy=vpy,
                    base=base,
                    allow_operational_side_effects=allow_operational_side_effects,
                    watchdog_timeout_sec=watchdog_timeout_sec,
                    retry_enabled=retry_enabled,
                    retry_interval_sec=retry_interval_sec,
                    retry_timeout_sec=retry_timeout_sec,
                    success_threshold=success_threshold,
                    run_opend_watchdog=run_opend_watchdog,
                    parse_last_json_obj=parse_last_json_obj,
                    classify_failure=classify_failure,
                    audit_fn=audit_fn,
                )
                if shared_unhealthy is not None:
                    break
                verified_probe_scope_ids.add(
                    opend_probe_scope_id(capability=probe[2], host=probe[0], port=probe[1])
                )

            if shared_unhealthy is not None:
                record = _resolve_unhealthy_record(
                    shared_unhealthy,
                    resolve_multi_tick_engine_entrypoint=resolve_multi_tick_engine_entrypoint,
                    build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
                )
                error_code = record["error_code"]
                msg = record["message"]
                opend_plan = record["opend_plan"]
                alert_submitted = False
                if allow_operational_side_effects:
                    now = utc_now_fn()
                    for acct in normalized_accounts:
                        _write_blocked_account_last_run(
                            base=base,
                            account=acct,
                            now=now,
                            error_code=error_code,
                            message=msg,
                            state_repo=state_repo,
                            audit_fn=audit_fn,
                            runlog=runlog,
                            safe_data_fn=safe_data_fn,
                        )
                    if bool(opend_plan.get("should_mark_phone_verify_pending")):
                        try:
                            _invoke_mark_phone_verify_pending(
                                mark_opend_phone_verify_pending,
                                base,
                                detail=record["alert_detail"],
                                scope_id=record.get("scope_id"),
                                capability=record.get("capability"),
                                host=record.get("host"),
                                port=record.get("port"),
                                accounts=normalized_accounts,
                            )
                        except Exception as exc:
                            audit_fn(
                                "write",
                                "mark_opend_phone_verify_pending_failed",
                                status="error",
                                error_code="OPEND_ALERT_INFRA_FAILED",
                                message=f"{type(exc).__name__}: {exc}",
                            )
                            runlog.safe_event(
                                "watchdog",
                                "error",
                                error_code="OPEND_PHONE_VERIFY_MARKER_WRITE_FAILED",
                                message=f"{type(exc).__name__}: {exc}",
                                data=safe_data_fn({"scope_id": record.get("scope_id")}),
                            )
                    alert_submitted, _infra_failed = _send_opend_alert_safely(
                        send_opend_alert=send_opend_alert,
                        base=base,
                        base_cfg=base_cfg,
                        error_code=error_code,
                        message_text=record["alert_message_text"],
                        detail=record["alert_detail"],
                        no_send=no_send,
                        skip_consecutive_gate=error_code in _SKIP_CONSECUTIVE_GATE_CODES,
                        audit_fn=audit_fn,
                        runlog=runlog,
                        safe_data_fn=safe_data_fn,
                    )
                    on_guard_failure(error_code, "opend_watchdog")

                runlog.safe_event(
                    "watchdog",
                    "error",
                    duration_ms=int((monotonic() - t_watchdog0) * 1000),
                    error_code=error_code,
                    message=msg,
                    data=safe_data_fn({"degraded": False, "host": record["host"], "port": record["port"]}),
                )
                runlog.safe_event(
                    "run_end",
                    "error",
                    error_code=error_code,
                    message="opend watchdog unhealthy",
                    data=safe_data_fn({"sent": False, "reason": "opend_unhealthy", "alert_submitted": alert_submitted}),
                )
                audit_fn(
                    "fallback",
                    "opend_unhealthy_no_fallback",
                    status="error",
                    error_code=error_code,
                    fallback_used=bool(opend_plan.get("fallback_used")),
                    message=msg,
                )
                blocked_all = {
                    acct: {
                        "host": record["host"],
                        "port": record["port"],
                        "error_code": error_code,
                        "message": msg,
                        "detail": record["detail"],
                    }
                    for acct in normalized_accounts
                }
                return MultiTickWatchdogOutcome(
                    should_continue=False,
                    return_code=2,
                    healthy_accounts=(),
                    blocked_accounts=blocked_all,
                    verified_probe_scope_ids=frozenset(verified_probe_scope_ids),
                )

            # Layer 2: per-account broker probes isolate failed accounts without collateral damage.
            # Defer shared quote recovery notices until all probes complete without control cancellation.
            broker_owners = _broker_probe_owners(base_cfg, normalized_accounts) if broker_probes else {}
            blocked_records: dict[str, dict[str, Any]] = {}
            healthy_broker_accounts: list[str] = []
            unowned_broker_failure: dict[str, Any] | None = None

            for acct, paused_info in paused_map.items():
                if acct not in normalized_accounts:
                    continue
                detail = str(paused_info.get("detail") or "opend phone verify pending")
                host = paused_info.get("host")
                port = paused_info.get("port")
                opend_plan = resolve_multi_tick_engine_entrypoint(
                    opend_unhealthy={
                        "error_code": "OPEND_NEEDS_PHONE_VERIFY",
                        "degraded": False,
                        "message_text": "OpenD 需要手机验证码登录",
                        "detail_text": detail,
                        "host": host,
                        "port": port,
                    }
                ).get("watchdog") or build_opend_unhealthy_execution_plan(
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                    degraded=False,
                    message_text="OpenD 需要手机验证码登录",
                    detail_text=detail,
                    host=host,
                    port=port,
                )
                blocked_records[acct] = {
                    "host": host,
                    "port": port,
                    "capability": "broker",
                    "account_ids": tuple(paused_info.get("account_ids") or ()),
                    "trd_env": str(paused_info.get("trd_env") or "REAL"),
                    "scope_id": paused_info.get("scope_id"),
                    "error_code": "OPEND_NEEDS_PHONE_VERIFY",
                    "message": "OpenD 需要手机验证码登录",
                    "detail": detail,
                    "opend_plan": opend_plan,
                    "alert_message_text": str(opend_plan.get("alert_message_text") or "OpenD 需要手机验证码登录"),
                    "alert_detail": str(opend_plan.get("alert_detail") or detail),
                    "skip_alert": True,
                }
                audit_fn(
                    "guard",
                    "opend_phone_verify_pending",
                    account=acct.strip().lower(),
                    status="error",
                    error_code="OPEND_NEEDS_PHONE_VERIFY",
                )

            for probe in broker_probes:
                owners = broker_owners.get(probe) or list(normalized_accounts)
                if owners and all(acct in paused_map for acct in owners):
                    continue
                unhealthy = _execute_single_probe(
                    probe,
                    vpy=vpy,
                    base=base,
                    allow_operational_side_effects=allow_operational_side_effects,
                    watchdog_timeout_sec=watchdog_timeout_sec,
                    retry_enabled=retry_enabled,
                    retry_interval_sec=retry_interval_sec,
                    retry_timeout_sec=retry_timeout_sec,
                    success_threshold=success_threshold,
                    run_opend_watchdog=run_opend_watchdog,
                    parse_last_json_obj=parse_last_json_obj,
                    classify_failure=classify_failure,
                    audit_fn=audit_fn,
                    owner_accounts=owners,
                )
                if unhealthy is None:
                    verified_probe_scope_ids.add(
                        opend_probe_scope_id(
                            capability=probe[2],
                            host=probe[0],
                            port=probe[1],
                            account_ids=probe[3],
                            trd_env=probe[4],
                        )
                    )
                    for acct in owners:
                        if acct not in healthy_broker_accounts:
                            healthy_broker_accounts.append(acct)
                    continue
                record = _resolve_unhealthy_record(
                    unhealthy,
                    resolve_multi_tick_engine_entrypoint=resolve_multi_tick_engine_entrypoint,
                    build_opend_unhealthy_execution_plan=build_opend_unhealthy_execution_plan,
                )
                if owners:
                    for acct in owners:
                        blocked_records[acct] = record
                elif unowned_broker_failure is None:
                    unowned_broker_failure = record

            healthy_accounts = [acct for acct in normalized_accounts if acct not in blocked_records]

            alert_infra_failed = False
            recovery_extra_kwargs = (
                {"raise_on_infra_error": True}
                if (
                    send_opend_recovery_notice is _default_send_opend_recovery_notice
                    or _accepts_kwarg(send_opend_recovery_notice, "raise_on_infra_error")
                )
                else {}
            )
            if allow_operational_side_effects:
                if shared_probes and unowned_broker_failure is None:
                    try:
                        send_opend_recovery_notice(
                            base, base_cfg, no_send=no_send, **recovery_extra_kwargs
                        )
                    except Exception as exc:
                        alert_infra_failed = True
                        audit_fn(
                            "alert",
                            "opend_recovery_notice_failed",
                            status="error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message=f"{type(exc).__name__}: {exc}",
                        )
                        runlog.safe_event(
                            "watchdog",
                            "error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message=f"{type(exc).__name__}: {exc}",
                            data=safe_data_fn({"scope": "project"}),
                        )
                for acct in healthy_broker_accounts:
                    if acct in blocked_records:
                        continue
                    acct0 = acct.strip().lower()
                    if not acct0:
                        continue
                    if alert_infra_failed:
                        audit_fn(
                            "alert",
                            "opend_recovery_suppressed_after_infra_failure",
                            account=acct0,
                            status="error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message="OpenD recovery notice suppressed fail-closed after alert state lock error",
                        )
                        runlog.safe_event(
                            "watchdog",
                            "error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message="OpenD recovery notice suppressed fail-closed after alert state lock error",
                            data=safe_data_fn({"scope": f"account:{acct0}", "account": acct0}),
                        )
                        continue
                    try:
                        send_opend_recovery_notice(
                            base,
                            base_cfg,
                            scope=f"account:{acct0}",
                            account=acct0,
                            no_send=no_send,
                            **recovery_extra_kwargs,
                        )
                    except Exception as exc:
                        alert_infra_failed = True
                        audit_fn(
                            "alert",
                            "opend_recovery_notice_failed",
                            account=acct0,
                            status="error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message=f"{type(exc).__name__}: {exc}",
                        )
                        runlog.safe_event(
                            "watchdog",
                            "error",
                            error_code="OPEND_ALERT_INFRA_FAILED",
                            message=f"{type(exc).__name__}: {exc}",
                            data=safe_data_fn({"scope": f"account:{acct0}", "account": acct0}),
                        )

            if blocked_records or unowned_broker_failure is not None:
                now = utc_now_fn()
                any_alert_submitted = False
                is_project_wide_failure = not healthy_accounts
                if allow_operational_side_effects:
                    if unowned_broker_failure is not None and not blocked_records:
                        rec = unowned_broker_failure
                        if bool(rec["opend_plan"].get("should_mark_phone_verify_pending")):
                            try:
                                _invoke_mark_phone_verify_pending(
                                    mark_opend_phone_verify_pending,
                                    base,
                                    detail=rec["alert_detail"],
                                    scope_id=rec.get("scope_id"),
                                    capability=rec.get("capability"),
                                    host=rec.get("host"),
                                    port=rec.get("port"),
                                    trd_env=rec.get("trd_env"),
                                    account_ids=rec.get("account_ids") or (),
                                )
                            except Exception as exc:
                                audit_fn(
                                    "write",
                                    "mark_opend_phone_verify_pending_failed",
                                    status="error",
                                    error_code="OPEND_ALERT_INFRA_FAILED",
                                    message=f"{type(exc).__name__}: {exc}",
                                )
                                runlog.safe_event(
                                    "watchdog",
                                    "error",
                                    error_code="OPEND_PHONE_VERIFY_MARKER_WRITE_FAILED",
                                    message=f"{type(exc).__name__}: {exc}",
                                    data=safe_data_fn({"scope_id": rec.get("scope_id")}),
                                )
                        if alert_infra_failed:
                            audit_fn(
                                "alert",
                                "opend_alert_suppressed_after_infra_failure",
                                status="error",
                                error_code="OPEND_ALERT_INFRA_FAILED",
                                message="OpenD alert suppressed fail-closed after alert state lock error",
                            )
                            runlog.safe_event(
                                "watchdog",
                                "error",
                                error_code="OPEND_ALERT_INFRA_FAILED",
                                message="OpenD alert suppressed fail-closed after alert state lock error",
                                data=safe_data_fn({"scope": "project"}),
                            )
                        else:
                            any_alert_submitted, infra_failed = _send_opend_alert_safely(
                                send_opend_alert=send_opend_alert,
                                base=base,
                                base_cfg=base_cfg,
                                error_code=rec["error_code"],
                                message_text=rec["alert_message_text"],
                                detail=rec["alert_detail"],
                                no_send=no_send,
                                skip_consecutive_gate=rec["error_code"] in _SKIP_CONSECUTIVE_GATE_CODES,
                                audit_fn=audit_fn,
                                runlog=runlog,
                                safe_data_fn=safe_data_fn,
                            )
                            if infra_failed:
                                alert_infra_failed = True
                        on_guard_failure(rec["error_code"], "opend_watchdog")
                    else:
                        # Step 1: Persist per-account failure attribution first (independent of alert infra).
                        for acct, rec in blocked_records.items():
                            _write_blocked_account_last_run(
                                base=base,
                                account=acct,
                                now=now,
                                error_code=rec["error_code"],
                                message=rec["message"],
                                state_repo=state_repo,
                                audit_fn=audit_fn,
                                runlog=runlog,
                                safe_data_fn=safe_data_fn,
                            )
                        # Step 2: Persist scoped phone-verify markers (grouped by probe scope so shared
                        # broker probes retain all owning accounts) and send alerts safely.
                        phone_verify_by_scope: dict[str, tuple[dict[str, Any], list[str]]] = {}
                        for acct, rec in blocked_records.items():
                            if rec.get("skip_alert"):
                                continue
                            acct0 = acct.strip().lower()
                            if bool(rec["opend_plan"].get("should_mark_phone_verify_pending")):
                                scope_key = str(rec.get("scope_id") or f"broker:{acct0}")
                                if scope_key not in phone_verify_by_scope:
                                    phone_verify_by_scope[scope_key] = (rec, [])
                                if acct0 and acct0 not in phone_verify_by_scope[scope_key][1]:
                                    phone_verify_by_scope[scope_key][1].append(acct0)
                        for scope_key, (rec, scope_accounts) in phone_verify_by_scope.items():
                            try:
                                _invoke_mark_phone_verify_pending(
                                    mark_opend_phone_verify_pending,
                                    base,
                                    detail=rec["alert_detail"],
                                    scope_id=rec.get("scope_id"),
                                    capability=rec.get("capability") or "broker",
                                    host=rec.get("host"),
                                    port=rec.get("port"),
                                    trd_env=rec.get("trd_env") or "REAL",
                                    account_ids=rec.get("account_ids") or (),
                                    accounts=sorted(scope_accounts),
                                )
                            except Exception as exc:
                                for acct0 in scope_accounts or [""]:
                                    audit_fn(
                                        "write",
                                        "mark_opend_phone_verify_pending_failed",
                                        account=acct0 or None,
                                        status="error",
                                        error_code="OPEND_ALERT_INFRA_FAILED",
                                        message=f"{type(exc).__name__}: {exc}",
                                    )
                                runlog.safe_event(
                                    "watchdog",
                                    "error",
                                    error_code="OPEND_PHONE_VERIFY_MARKER_WRITE_FAILED",
                                    message=f"{type(exc).__name__}: {exc}",
                                    data=safe_data_fn({
                                        "scope_id": rec.get("scope_id") or scope_key,
                                        "accounts": sorted(scope_accounts),
                                    }),
                                )
                        for acct, rec in blocked_records.items():
                            if rec.get("skip_alert"):
                                continue
                            acct0 = acct.strip().lower()
                            if alert_infra_failed:
                                audit_fn(
                                    "alert",
                                    "opend_alert_suppressed_after_infra_failure",
                                    account=acct0,
                                    status="error",
                                    error_code="OPEND_ALERT_INFRA_FAILED",
                                    message="OpenD alert suppressed fail-closed after alert state lock error",
                                )
                                runlog.safe_event(
                                    "watchdog",
                                    "error",
                                    error_code="OPEND_ALERT_INFRA_FAILED",
                                    message="OpenD alert suppressed fail-closed after alert state lock error",
                                    data=safe_data_fn({"account": acct0, "scope": f"account:{acct0}"}),
                                )
                                continue
                            submitted, infra_failed = _send_opend_alert_safely(
                                send_opend_alert=send_opend_alert,
                                base=base,
                                base_cfg=base_cfg,
                                error_code=rec["error_code"],
                                message_text=rec["alert_message_text"],
                                detail=rec["alert_detail"],
                                no_send=no_send,
                                skip_consecutive_gate=rec["error_code"] in _SKIP_CONSECUTIVE_GATE_CODES,
                                scope=f"account:{acct0}",
                                account=acct0,
                                audit_fn=audit_fn,
                                runlog=runlog,
                                safe_data_fn=safe_data_fn,
                            )
                            if infra_failed:
                                alert_infra_failed = True
                            any_alert_submitted = any_alert_submitted or submitted
                        # Step 3: Only record project-level circuit breaker failure when NO healthy accounts remain.
                        if is_project_wide_failure:
                            first_rec = next(iter(blocked_records.values()))
                            on_guard_failure(first_rec["error_code"], "opend_watchdog")

                primary = next(iter(blocked_records.values())) if blocked_records else unowned_broker_failure
                assert primary is not None
                primary_code = primary["error_code"]
                primary_msg = primary["message"]
                blocked_summary = {
                    acct: {
                        "host": rec["host"],
                        "port": rec["port"],
                        "error_code": rec["error_code"],
                        "message": rec["message"],
                        "detail": rec["detail"],
                    }
                    for acct, rec in blocked_records.items()
                }

                if not healthy_accounts:
                    runlog.safe_event(
                        "watchdog",
                        "error",
                        duration_ms=int((monotonic() - t_watchdog0) * 1000),
                        error_code=primary_code,
                        message=primary_msg,
                        data=safe_data_fn({
                            "degraded": False,
                            "host": primary["host"],
                            "port": primary["port"],
                            "blocked_accounts": sorted(blocked_summary),
                        }),
                    )
                    runlog.safe_event(
                        "run_end",
                        "error",
                        error_code=primary_code,
                        message="opend watchdog unhealthy",
                        data=safe_data_fn({
                            "sent": False,
                            "reason": "opend_unhealthy",
                            "alert_submitted": any_alert_submitted,
                            "blocked_accounts": sorted(blocked_summary),
                        }),
                    )
                    audit_fn(
                        "fallback",
                        "opend_unhealthy_no_fallback",
                        status="error",
                        error_code=primary_code,
                        fallback_used=bool(primary["opend_plan"].get("fallback_used")),
                        message=primary_msg,
                    )
                    return MultiTickWatchdogOutcome(
                        should_continue=False,
                        return_code=2,
                        healthy_accounts=(),
                        blocked_accounts=blocked_summary,
                        verified_probe_scope_ids=frozenset(verified_probe_scope_ids),
                    )

                runlog.safe_event(
                    "watchdog",
                    "degraded",
                    duration_ms=int((monotonic() - t_watchdog0) * 1000),
                    error_code=primary_code,
                    message="opend broker watchdog isolated unhealthy accounts",
                    data=safe_data_fn({
                        "degraded": True,
                        "healthy_accounts": healthy_accounts,
                        "blocked_accounts": {
                            acct: {
                                "error_code": info["error_code"],
                                "host": info["host"],
                                "port": info["port"],
                            }
                            for acct, info in blocked_summary.items()
                        },
                    }),
                )
                audit_fn(
                    "guard",
                    "opend_watchdog_account_isolated",
                    status="error",
                    error_code=primary_code,
                    extra={
                        "healthy_accounts": healthy_accounts,
                        "blocked_accounts": sorted(blocked_summary),
                    },
                )
                return MultiTickWatchdogOutcome(
                    should_continue=True,
                    return_code=2,
                    healthy_accounts=tuple(healthy_accounts),
                    blocked_accounts=blocked_summary,
                    verified_probe_scope_ids=frozenset(verified_probe_scope_ids),
                )
    except (SystemExit, _FetchControlTimeout):
        raise
    except Exception as exc:
        if allow_operational_side_effects:
            on_guard_failure("WATCHDOG_EXCEPTION", "opend_watchdog")
        runlog.safe_event(
            "watchdog",
            "error",
            duration_ms=int((monotonic() - t_watchdog0) * 1000),
            error_code="WATCHDOG_EXCEPTION",
            message=str(exc),
        )
        runlog.safe_event(
            "run_end",
            "error",
            error_code="WATCHDOG_EXCEPTION",
            message="opend watchdog execution failed",
        )
        return MultiTickWatchdogOutcome(should_continue=False, return_code=2)
    runlog.safe_event("watchdog", "ok", duration_ms=int((monotonic() - t_watchdog0) * 1000))
    return MultiTickWatchdogOutcome(
        should_continue=True,
        return_code=0,
        healthy_accounts=tuple(normalized_accounts),
        blocked_accounts={},
        verified_probe_scope_ids=frozenset(verified_probe_scope_ids),
    )
