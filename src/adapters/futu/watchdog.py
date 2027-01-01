from __future__ import annotations

"""OpenD health probing owned by infrastructure, not scripts."""

import argparse
import json
import logging
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from src.infrastructure.net_port import port_open
from src.infrastructure.external_services import run_command
from src.infrastructure.fetch_control import (
    _FetchControlTimeout,
    check_fetch_control,
    wait_fetch_control,
)

LOG = logging.getLogger(__name__)

_HARD_NON_RETRYABLE_CODES = frozenset({
    "OPEND_NEEDS_PHONE_VERIFY",
    "OPEND_NEEDS_PIC_VERIFY",
    "OPEND_LOGIN_INVALID",
    "OPEND_RATE_LIMIT",
})
HARD_NON_RETRYABLE_OPEND_ERROR_CODES = _HARD_NON_RETRYABLE_CODES
_TRANSIENT_READINESS_RETRY_CODES = frozenset({
    "OPEND_TRD_NOT_LOGINED",
    "OPEND_QOT_NOT_LOGINED",
    "OPEND_NOT_READY",
})
_NON_RETRYABLE_CONFIG_HINTS = (
    "expected_account_ids is empty",
    "trd_env is empty",
    "trd_env unsupported",
    "invalid trd_env",
    "unsupported trd_env",
    "not losslessly comparable",
    "required broker identities are unavailable",
    "plugin_unavailable",
    "install broker-futu",
    "invalid socket config",
    "invalid config",
    "valueerror:",
    "typeerror:",
)
_FAIL_FAST_CONFIG_ACTION = "fail_fast_config_error"
_FAIL_FAST_ACTIONS = {
    "OPEND_LOGIN_INVALID": "fail_fast_login_invalid",
    "OPEND_NEEDS_PHONE_VERIFY": "fail_fast_phone_verify",
    "OPEND_NEEDS_PIC_VERIFY": "fail_fast_pic_verify",
    "OPEND_RATE_LIMIT": "no_retry_rate_limit",
}
_MAX_READINESS_RETRIES = 2
_READINESS_RETRY_DELAYS_SEC = (1.0, 2.0)
_PHONE_VERIFY_TOKEN_RE = re.compile(r"(?<![a-z0-9])(2fa|need_2fa|two[\s_-]?factor|mfa)(?![a-z0-9])")


def is_hard_non_retryable_opend_error(error_code: str | None) -> bool:
    return str(error_code or "").strip().upper() in HARD_NON_RETRYABLE_OPEND_ERROR_CODES


def is_non_retryable_opend_watchdog_payload(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    error_code = payload.get("error_code")
    if is_hard_non_retryable_opend_error(error_code):
        return True
    action = str(payload.get("action_taken") or "").strip().lower()
    if action == _FAIL_FAST_CONFIG_ACTION:
        return True
    if str(error_code or "").strip().upper() == "OPEND_API_ERROR" and _looks_like_invalid_config_error(
        None,
        payload.get("error"),
    ):
        return True
    return False


def _close_probe_resource(resource: Any, *, label: str) -> str | None:
    if resource is None:
        return None
    errors: list[str] = []
    try:
        resource.close()
    except Exception as exc:
        detail = f"{label}.close() failed: {type(exc).__name__}: {exc}"
        LOG.warning("[opend_watchdog] %s", detail)
        errors.append(detail)
    recorded = getattr(resource, "last_close_errors", None)
    if isinstance(recorded, (list, tuple)):
        for item in recorded:
            text = str(item or "").strip()
            if text and text not in errors:
                errors.append(text)
    return "; ".join(errors) if errors else None


@dataclass
class Health:
    ok: bool
    ports_open: bool
    state: dict | None = None
    error: str | None = None
    action_taken: str | None = None
    error_code: str | None = None
    message: str | None = None
    retrycount: int | None = None
    retryelapsedms: int | None = None
    firstfailts: float | None = None
    recoveredts: float | None = None
    startedbywatchdog: bool | None = None
    cleanup_error: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        if not payload.get("error_code") and not bool(payload.get("ok")):
            payload["error_code"], payload["message"] = classify_watchdog_result(
                payload.get("state") if isinstance(payload.get("state"), dict) else None,
                payload.get("error"),
            )
        return payload


def _looks_like_rate_limit(msg: str) -> bool:
    s = msg or ""
    sl = s.lower()
    keys = ["频率太高", "最多10次", "too frequent", "rate limit", "频率限制", "请求过快"]
    return any(k in s for k in keys) or any(k in sl for k in ["too frequent", "rate limit"])


def _looks_like_phone_verify(msg: str, *, exc: Exception | None = None) -> bool:
    if exc is not None and str(getattr(exc, "code", "") or "").strip().upper() == "NEED_2FA":
        return True
    s = msg or ""
    sl = s.lower()
    keys = [
        "phone verify",
        "phone verification",
        "verify code",
        "sms verify",
        "sms verification",
    ]
    return (
        any(k in s for k in ("验证码", "手机验证", "短信验证"))
        or any(k in sl for k in keys)
        or bool(_PHONE_VERIFY_TOKEN_RE.search(sl))
    )


def _looks_like_pic_verify(msg: str, *, exc: Exception | None = None) -> bool:
    if exc is not None and str(getattr(exc, "code", "") or "").strip().upper() == "NEED_PIC_VERIFY":
        return True
    s = msg or ""
    low = s.lower()
    return any(k in s for k in ("图形验证码", "图片验证码")) or any(
        k in low
        for k in ("picture captcha", "image captcha", "graphic captcha", "pic verify", "need_pic_verify")
    )


def _looks_like_invalid_login(msg: str) -> bool:
    s = msg or ""
    low = s.lower()
    if any(k in s for k in ("登录密码被修改", "登录已失效", "登录已过期", "会话已过期")):
        return True
    # Do NOT blanket-match bare AUTH_EXPIRED / FutuGatewayAuthExpiredError because
    # transient "trade not logged in" is also wrapped as AUTH_EXPIRED by FutuGateway.
    return any(k in low for k in ("login expired", "session expired", "token expired", "auth expired"))


def _looks_like_invalid_config_error(exc: Exception | None, error_text: str | None) -> bool:
    if isinstance(exc, (ValueError, TypeError)):
        return True
    if exc is not None and getattr(exc, "code", None) == "PLUGIN_UNAVAILABLE":
        return True
    low = str(error_text or "").lower()
    return any(hint in low for hint in _NON_RETRYABLE_CONFIG_HINTS)


def _is_retryable_readiness_failure(
    *,
    error_code: str | None,
    error_text: str | None,
    capability: str,
    exc: Exception | None = None,
) -> bool:
    del capability
    if error_code in _HARD_NON_RETRYABLE_CODES:
        return False
    if _looks_like_invalid_config_error(exc, error_text):
        return False
    if error_code in _TRANSIENT_READINESS_RETRY_CODES:
        return True
    if _looks_like_disconnect_error(error_text or "", exc=exc):
        return True
    return False


def _readiness_retry_delay_sec(
    retry_index: int,
    retry_interval_sec: float,
    remaining_budget_sec: float,
) -> float:
    preferred = _READINESS_RETRY_DELAYS_SEC[min(retry_index, len(_READINESS_RETRY_DELAYS_SEC) - 1)]
    interval = max(0.0, float(retry_interval_sec))
    target = min(interval, preferred) if interval > 0 else 0.0
    return min(target, max(0.0, remaining_budget_sec))


def classify_watchdog_result(
    state: dict | None,
    error_text: str | None,
    *,
    exc: Exception | None = None,
) -> tuple[str, str]:
    err = str(error_text or "").strip()
    st = state if isinstance(state, dict) else {}

    if err or exc is not None:
        if _looks_like_invalid_config_error(exc, err):
            return ("OPEND_API_ERROR", "OpenD 接口异常")
        low = err.lower()
        if _looks_like_invalid_login(err):
            return ("OPEND_LOGIN_INVALID", "OpenD 登录已失效，需人工重新登录")
        if _looks_like_pic_verify(err, exc=exc):
            return ("OPEND_NEEDS_PIC_VERIFY", "OpenD 需要图形验证码登录")
        if _looks_like_rate_limit(err):
            return ("OPEND_RATE_LIMIT", "OpenD 请求频率受限")
        if _looks_like_phone_verify(err, exc=exc):
            return ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录")
        if any(hint in low for hint in ("port not open", "cannot connect", "connection refused", "opend unreachable")):
            return ("OPEND_PORT_CLOSED", "OpenD 端口不可达")
        if "not ready" in low:
            return ("OPEND_NOT_READY", "OpenD 未就绪")
        if "quote not logged in" in low:
            return ("OPEND_QOT_NOT_LOGINED", "OpenD 行情未登录")
        if "trade not logged in" in low:
            return ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录")
        if any(
            hint in low
            for hint in (
                "qot_logined': false",
                'qot_logined": false',
                "qot not logged",
                "qot_not_logined",
            )
        ):
            return ("OPEND_QOT_NOT_LOGINED", "OpenD 行情未登录")
        if any(
            hint in low
            for hint in (
                "trd_logined': false",
                'trd_logined": false',
                "trd not logged",
                "trd_not_logined",
            )
        ):
            return ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录")

    status = st.get("program_status_type")
    if status not in (None, "", "READY"):
        st_text = str(st)
        if _looks_like_invalid_login(st_text):
            return ("OPEND_LOGIN_INVALID", "OpenD 登录已失效，需人工重新登录")
        if _looks_like_pic_verify(st_text):
            return ("OPEND_NEEDS_PIC_VERIFY", "OpenD 需要图形验证码登录")
        if _looks_like_phone_verify(st_text):
            return ("OPEND_NEEDS_PHONE_VERIFY", "OpenD 需要手机验证码登录")
        return ("OPEND_NOT_READY", "OpenD 未就绪")

    if not bool(st.get("qot_logined", True)):
        return ("OPEND_QOT_NOT_LOGINED", "OpenD 行情未登录")
    if not bool(st.get("trd_logined", True)):
        return ("OPEND_TRD_NOT_LOGINED", "OpenD 交易未登录")

    return ("OPEND_API_ERROR", "OpenD 接口异常")


def _looks_like_disconnect_error(msg: str, *, exc: Exception | None = None) -> bool:
    s = (msg or "").strip()
    sl = s.lower()
    if _looks_like_invalid_config_error(exc, s):
        return False
    # Login absence and hard auth/rate errors suppress disconnect retries.
    if (
        _looks_like_phone_verify(s, exc=exc)
        or _looks_like_pic_verify(s, exc=exc)
        or _looks_like_invalid_login(s)
        or _looks_like_rate_limit(s)
        or "not login" in sl
        or "not logged" in sl
    ):
        return False
    keys = [
        "opend unreachable",
        "econnrefused",
        "connection refused",
        "econnreset",
        "connection reset",
        "broken pipe",
        "timed out",
        "timeout",
        "socket",
        "disconnected",
        "remote closed",
        "callclose",
        "eof",
    ]
    return any(k in sl for k in keys)


def _port_open_before_deadline(host, port, *, deadline=None):
    check_fetch_control(deadline)
    kwargs = {"timeout": min(0.8, max(0.0, deadline - time.monotonic()))} if deadline is not None else {}
    result = port_open(host, port, **kwargs)
    check_fetch_control(deadline)
    return result


def get_global_state_once(
    host: str,
    port: int,
    *,
    deadline: float | None = None,
    _cleanup_errors: list[str] | None = None,
) -> dict:
    from src.adapters.futu.gateway import build_futu_quote_context

    check_fetch_control(deadline)
    ctx = build_futu_quote_context(host=host, port=int(port), **({"deadline": deadline} if deadline is not None else {}))
    try:
        ret, data = ctx.get_global_state()
        check_fetch_control(deadline)
        if ret != 0:
            raise RuntimeError(f"get_global_state ret={ret} data={data}")
        if not isinstance(data, dict):
            raise RuntimeError(f"get_global_state invalid: {data}")
        return data
    finally:
        cleanup_err = _close_probe_resource(ctx, label="quote_context")
        if cleanup_err and _cleanup_errors is not None:
            _cleanup_errors.append(cleanup_err)


def get_global_state(
    host: str,
    port: int,
    *,
    retry_once: bool = True,
    ensure: bool = False,
    deadline: float | None = None,
    _cleanup_errors: list[str] | None = None,
) -> tuple[dict | None, str | None, str | None]:
    once_kwargs: dict[str, Any] = {}
    if deadline is not None:
        once_kwargs["deadline"] = deadline
    if _cleanup_errors is not None:
        once_kwargs["_cleanup_errors"] = _cleanup_errors
    try:
        st = get_global_state_once(host, port, **once_kwargs)
        return (st, None, None)
    except _FetchControlTimeout:
        raise
    except Exception as exc:
        check_fetch_control(deadline)
        err1 = f"get_global_state failed: {type(exc).__name__}: {exc}"
        code1, _ = classify_watchdog_result(None, err1, exc=exc)
        if code1 in _FAIL_FAST_ACTIONS:
            return (None, err1, _FAIL_FAST_ACTIONS[code1])
        if _looks_like_invalid_config_error(exc, err1):
            return (None, err1, _FAIL_FAST_CONFIG_ACTION)
        if retry_once and _looks_like_disconnect_error(err1, exc=exc):
            if ensure and not _port_open_before_deadline(host, port, deadline=deadline):
                ok, _msg = try_start_opend(**({"deadline": deadline} if deadline is not None else {}))
                if ok:
                    wait_fetch_control(1.0, deadline=deadline)
            wait_fetch_control(0.3, deadline=deadline)
            try:
                st2 = get_global_state_once(host, port, **once_kwargs)
                return (st2, None, "retry_once")
            except _FetchControlTimeout:
                raise
            except Exception as exc2:
                check_fetch_control(deadline)
                err2 = f"get_global_state failed after retry: {type(exc2).__name__}: {exc2}"
                code2, _ = classify_watchdog_result(None, err2, exc=exc2)
                return (None, err2, _FAIL_FAST_ACTIONS.get(code2) or "retry_once_failed")
        return (None, err1, None)


def try_start_opend(*, deadline: float | None = None) -> tuple[bool, str]:
    check_fetch_control(deadline)
    start_sh = str(os.environ.get("OPEND_START_SCRIPT") or "").strip()
    if not start_sh:
        return (False, "OPEND_START_SCRIPT is not configured")
    try:
        proc = subprocess.run(["bash", start_sh], capture_output=True, text=True,
                              timeout=min(20, max(0.0, deadline - time.monotonic())) if deadline is not None else 20)
        check_fetch_control(deadline)
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return (proc.returncode == 0, out[-500:])
    except Exception as exc:
        check_fetch_control(deadline)
        return (False, f"start_opend exception: {type(exc).__name__}: {exc}")


def _port_retry_loop(
    h: Health,
    host: str,
    port: int,
    *,
    ensure: bool,
    retry_interval_sec: float,
    retry_timeout_sec: float,
    success_threshold: int,
    deadline: float | None = None,
    budget_deadline_mono: float | None = None,
) -> bool:
    firstfail = time.time()
    firstfail_mono = time.monotonic()
    h.firstfailts = firstfail
    h.retrycount = 0

    def _effective_deadline() -> float | None:
        if budget_deadline_mono is None:
            return deadline
        if deadline is None:
            return budget_deadline_mono
        return min(deadline, budget_deadline_mono)

    def _remaining_budget() -> float:
        if budget_deadline_mono is not None:
            return budget_deadline_mono - time.monotonic()
        return (firstfail + retry_timeout_sec) - time.time()

    def _elapsed_ms() -> int:
        if budget_deadline_mono is not None:
            return max(0, int((time.monotonic() - firstfail_mono) * 1000))
        return max(0, int((time.time() - firstfail) * 1000))

    if ensure:
        if _remaining_budget() <= 0:
            check_fetch_control(deadline)
            h.retryelapsedms = _elapsed_ms()
            return False
        start_deadline = _effective_deadline()
        try:
            ok_start, _msg = try_start_opend(
                **({"deadline": start_deadline} if start_deadline is not None else {})
            )
        except _FetchControlTimeout:
            check_fetch_control(deadline)
            h.retryelapsedms = _elapsed_ms()
            return False
        h.startedbywatchdog = ok_start
        h.action_taken = "start_opend" if ok_start else "start_opend_failed"

    consecutive_success = 0

    while True:
        remaining = _remaining_budget()
        if remaining <= 0:
            break
        sleep_duration = min(retry_interval_sec, max(0.0, remaining))
        wait_fetch_control(sleep_duration, deadline=deadline)
        if _remaining_budget() <= 0:
            check_fetch_control(deadline)
            break
        h.retrycount += 1
        probe_deadline = _effective_deadline()
        try:
            opened = _port_open_before_deadline(host, port, deadline=probe_deadline)
        except _FetchControlTimeout:
            check_fetch_control(deadline)
            break
        if opened:
            consecutive_success += 1
            if consecutive_success >= success_threshold:
                h.recoveredts = time.time()
                h.retryelapsedms = _elapsed_ms()
                return True
        else:
            consecutive_success = 0

    h.retryelapsedms = _elapsed_ms()
    return False


def _probe_broker_once(
    *,
    host: str,
    port: int,
    expected_account_ids: list[str] | tuple[str, ...] | None,
    trd_env: str,
    deadline: float | None = None,
) -> tuple[bool, dict | None, str | None, str | None, str | None, str | None, Exception | None, str | None]:
    gateway = None
    exc_cleanup_err: str | None = None
    cleanup_err: str | None = None
    try:
        from src.adapters.futu.gateway import (
            build_ready_futu_broker_gateway,
        )

        check_fetch_control(deadline)
        gateway = build_ready_futu_broker_gateway(
            host=str(host),
            port=int(port),
            expected_account_ids=list(expected_account_ids or []),
            trd_env=str(trd_env),
            is_option_chain_cache_enabled=False,
            **({"deadline": deadline} if deadline is not None else {}),
        )
        check_fetch_control(deadline)
        state = {
            "program_status_type": "READY",
            "trd_logined": True,
            "required_capability": "broker",
        }
        result = (True, state, None, None, "OpenD broker capability healthy", None, None)
    except _FetchControlTimeout:
        raise
    except Exception as exc:
        check_fetch_control(deadline)
        raw_cleanup = getattr(exc, "cleanup_error", None)
        if isinstance(raw_cleanup, str) and raw_cleanup.strip():
            exc_cleanup_err = raw_cleanup.strip()
        error_text = f"broker readiness failed: {type(exc).__name__}: {exc}"
        error_code, message = classify_watchdog_result(None, error_text, exc=exc)
        action = _FAIL_FAST_ACTIONS.get(error_code) or (
            _FAIL_FAST_CONFIG_ACTION if _looks_like_invalid_config_error(exc, error_text) else None
        )
        result = (False, None, error_text, error_code, message, action, exc)
    finally:
        close_err = _close_probe_resource(gateway, label="broker_gateway")
        parts = [part for part in (exc_cleanup_err, close_err) if part]
        cleanup_err = "; ".join(dict.fromkeys(parts)) if parts else None
    return (*result, cleanup_err)


def _probe_global_state_once(
    *,
    host: str,
    port: int,
    capability: str,
    ensure: bool,
    deadline: float | None = None,
) -> tuple[bool, dict | None, str | None, str | None, str | None, str | None, Exception | None, str | None]:
    cleanup_errors: list[str] = []
    try:
        gs_kwargs: dict[str, Any] = {"retry_once": False, "ensure": bool(ensure)}
        if deadline is not None:
            gs_kwargs["deadline"] = deadline
        if get_global_state is _DEFAULT_GET_GLOBAL_STATE:
            gs_kwargs["_cleanup_errors"] = cleanup_errors
        st, err, action = get_global_state(host, port, **gs_kwargs)
        check_fetch_control(deadline)
        cleanup_err = "; ".join(cleanup_errors) if cleanup_errors else None
        if st:
            ready = st.get("program_status_type") == "READY"
            qot = st.get("qot_logined") is True
            trd = st.get("trd_logined") is True
            capability_ready = ready and qot and (
                trd if capability == "both" else True
            )
            if capability_ready:
                message = (
                    "OpenD quote capability healthy"
                    if capability == "quote"
                    else "OpenD 健康"
                )
                return (True, st, None, None, message, action, None, cleanup_err)
            error_text = err
            if not ready:
                error_text = f"OpenD not READY: {st}"
            elif not qot:
                error_text = f"OpenD quote not logged in: {st}"
            elif capability == "both" and not trd:
                error_text = f"OpenD trade not logged in: {st}"
            error_code, message = classify_watchdog_result(st, error_text)
            fail_action = action or _FAIL_FAST_ACTIONS.get(error_code)
            return (False, st, error_text, error_code, message, fail_action, None, cleanup_err)
        error_code, message = classify_watchdog_result(None, err)
        fail_action = action or _FAIL_FAST_ACTIONS.get(error_code) or (
            _FAIL_FAST_CONFIG_ACTION if _looks_like_invalid_config_error(None, err) else None
        )
        return (False, None, err, error_code, message, fail_action, None, cleanup_err)
    except _FetchControlTimeout:
        raise
    except Exception as exc:
        check_fetch_control(deadline)
        cleanup_err = "; ".join(cleanup_errors) if cleanup_errors else None
        error_text = f"get_global_state wrapper failed: {type(exc).__name__}: {exc}"
        error_code, message = classify_watchdog_result(None, error_text, exc=exc)
        fail_action = _FAIL_FAST_ACTIONS.get(error_code) or (
            _FAIL_FAST_CONFIG_ACTION if _looks_like_invalid_config_error(exc, error_text) else None
        )
        return (False, None, error_text, error_code, message, fail_action, exc, cleanup_err)


_DEFAULT_GET_GLOBAL_STATE = get_global_state


def run_watchdog_check(
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    ensure: bool = False,
    retry_enabled: bool = False,
    retry_interval_sec: float = 3.0,
    retry_timeout_sec: float = 25.0,
    success_threshold: int = 2,
    required_capability: str = "both",
    expected_account_ids: list[str] | tuple[str, ...] | None = None,
    trd_env: str = "REAL",
    deadline: float | None = None,
) -> Health:
    capability = str(required_capability or "").strip().lower()
    if capability not in {"quote", "broker", "both"}:
        raise ValueError("required_capability must be quote, broker, or both")
    h = Health(ok=False, ports_open=False)
    started_mono = time.monotonic()
    retry_budget_deadline = started_mono + max(0.0, float(retry_timeout_sec))
    port_retried = False

    if not _port_open_before_deadline(host, port, deadline=deadline):
        h.ports_open = False
        if retry_enabled:
            port_retried = True
            recovered = _port_retry_loop(
                h,
                host,
                port,
                ensure=ensure,
                retry_interval_sec=retry_interval_sec,
                retry_timeout_sec=retry_timeout_sec,
                success_threshold=success_threshold,
                deadline=deadline,
                budget_deadline_mono=retry_budget_deadline,
            )
            if not recovered:
                h.error = f"OpenD port not open: {host}:{port}"
                h.error_code, h.message = classify_watchdog_result(None, h.error)
                return h
        else:
            if not ensure:
                h.error = f"OpenD port not open: {host}:{port}"
                h.error_code, h.message = classify_watchdog_result(None, h.error)
                return h
            ok, _msg = try_start_opend(**({"deadline": deadline} if deadline is not None else {}))
            h.action_taken = "start_opend" if ok else "start_opend_failed"
            if ok:
                start_until = time.time() + 8.0
                while time.time() < start_until and not _port_open_before_deadline(host, port, deadline=deadline):
                    wait_fetch_control(0.8, deadline=deadline)
            else:
                wait_fetch_control(1.0, deadline=deadline)
            if not _port_open_before_deadline(host, port, deadline=deadline):
                h.error = f"OpenD port not open: {host}:{port}"
                h.error_code, h.message = classify_watchdog_result(None, h.error)
                return h

    h.ports_open = True
    max_readiness_retries = _MAX_READINESS_RETRIES if retry_enabled else 0
    base_retry_count = int(h.retrycount or 0)
    readiness_retries_done = 0
    first_fail_mono: float | None = started_mono if h.firstfailts is not None else None

    for attempt in range(max_readiness_retries + 1):
        budget_active = attempt > 0 or port_retried
        if not budget_active:
            attempt_deadline = deadline
        else:
            attempt_deadline = (
                retry_budget_deadline
                if deadline is None
                else min(deadline, retry_budget_deadline)
            )
            if attempt_deadline <= time.monotonic():
                check_fetch_control(deadline)
                h.ok = False
                if not h.error:
                    h.error = f"OpenD readiness budget exhausted after port recovery: {host}:{port}"
                    h.error_code, h.message = ("OPEND_NOT_READY", "OpenD 未就绪")
                if first_fail_mono is not None:
                    h.retryelapsedms = max(0, int((time.monotonic() - first_fail_mono) * 1000))
                if (readiness_retries_done > 0 or port_retried) and h.action_taken not in _FAIL_FAST_ACTIONS.values():
                    h.action_taken = "readiness_retry_exhausted"
                return h

        try:
            if capability == "broker":
                ok, st, err, error_code, message, action, exc, cleanup_err = _probe_broker_once(
                    host=host,
                    port=port,
                    expected_account_ids=expected_account_ids,
                    trd_env=trd_env,
                    deadline=attempt_deadline,
                )
            else:
                ok, st, err, error_code, message, action, exc, cleanup_err = _probe_global_state_once(
                    host=host,
                    port=port,
                    capability=capability,
                    ensure=bool(ensure),
                    deadline=attempt_deadline,
                )
        except _FetchControlTimeout:
            check_fetch_control(deadline)
            if not budget_active or time.monotonic() < retry_budget_deadline:
                raise
            # Only our internal retry_timeout_sec budget expired during a retry attempt.
            h.ok = False
            if not h.error:
                h.error = f"OpenD readiness retry budget exhausted: {host}:{port}"
                h.error_code, h.message = ("OPEND_NOT_READY", "OpenD 未就绪")
            if first_fail_mono is not None:
                h.retryelapsedms = max(0, int((time.monotonic() - first_fail_mono) * 1000))
            if readiness_retries_done > 0 or port_retried:
                h.action_taken = "readiness_retry_exhausted"
            return h

        h.ok = ok
        h.state = st
        h.error = err
        h.error_code = error_code
        h.message = message
        if cleanup_err:
            h.cleanup_error = cleanup_err

        if ok:
            if readiness_retries_done > 0:
                h.recoveredts = time.time()
                h.retryelapsedms = max(
                    0,
                    int((time.monotonic() - (first_fail_mono or started_mono)) * 1000),
                )
                h.action_taken = "readiness_retry_recovered"
            elif action is not None:
                h.action_taken = action
            return h

        if readiness_retries_done > 0:
            h.retryelapsedms = max(
                0,
                int((time.monotonic() - (first_fail_mono or started_mono)) * 1000),
            )

        remaining_budget = retry_budget_deadline - time.monotonic()
        delay = _readiness_retry_delay_sec(
            readiness_retries_done,
            retry_interval_sec,
            remaining_budget,
        )
        has_budget_for_retry = remaining_budget > 0 and (
            delay < remaining_budget or delay == 0.0
        )
        should_retry = (
            attempt < max_readiness_retries
            and has_budget_for_retry
            and _is_retryable_readiness_failure(
                error_code=error_code,
                error_text=err,
                capability=capability,
                exc=exc,
            )
        )
        if not should_retry:
            if action is not None:
                h.action_taken = action
            elif readiness_retries_done > 0:
                h.action_taken = "readiness_retry_exhausted"
            return h

        if first_fail_mono is None:
            first_fail_mono = time.monotonic()
        if h.firstfailts is None:
            h.firstfailts = time.time()

        if (
            ensure
            and capability != "broker"
            and _looks_like_disconnect_error(err or "", exc=exc)
        ):
            start_deadline = (
                retry_budget_deadline
                if deadline is None
                else min(deadline, retry_budget_deadline)
            )
            try:
                if not _port_open_before_deadline(host, port, deadline=start_deadline):
                    ok_start, _msg = try_start_opend(deadline=start_deadline)
                    h.startedbywatchdog = ok_start
                    if ok_start:
                        remaining_for_start = retry_budget_deadline - time.monotonic()
                        if remaining_for_start > 1.0:
                            wait_fetch_control(1.0, deadline=deadline)
            except _FetchControlTimeout:
                check_fetch_control(deadline)
                h.retryelapsedms = max(0, int((time.monotonic() - first_fail_mono) * 1000))
                if readiness_retries_done > 0:
                    h.action_taken = "readiness_retry_exhausted"
                return h

        remaining_budget = retry_budget_deadline - time.monotonic()
        delay = _readiness_retry_delay_sec(
            readiness_retries_done,
            retry_interval_sec,
            remaining_budget,
        )
        if remaining_budget <= 0 or (delay > 0 and delay >= remaining_budget):
            h.retryelapsedms = max(0, int((time.monotonic() - first_fail_mono) * 1000))
            if readiness_retries_done > 0:
                h.action_taken = "readiness_retry_exhausted"
            return h
        wait_fetch_control(delay, deadline=deadline)
        if retry_budget_deadline - time.monotonic() <= 0:
            check_fetch_control(deadline)
            h.retryelapsedms = max(0, int((time.monotonic() - first_fail_mono) * 1000))
            if readiness_retries_done > 0:
                h.action_taken = "readiness_retry_exhausted"
            return h
        readiness_retries_done += 1
        h.retrycount = base_retry_count + readiness_retries_done

    return h


def _emit(h: Health, as_json: bool) -> None:
    payload = h.to_payload()
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif h.ok:
        print("[OPEND_OK] OpenD healthy")
    else:
        print(f"[OPEND_UNHEALTHY] {payload.get('error_code')}: {payload.get('message') or payload.get('error')}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OpenD watchdog")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11111)
    parser.add_argument("--ensure", action="store_true", help="try to start OpenD if port closed")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--retry-enabled", action="store_true", default=False)
    parser.add_argument("--retry-interval-sec", type=float, default=3.0)
    parser.add_argument("--retry-timeout-sec", type=float, default=25.0)
    parser.add_argument("--success-threshold", type=int, default=2)
    parser.add_argument("--required-capability", choices=("quote", "broker", "both"), default="both")
    parser.add_argument("--expected-account-id", action="append", default=[])
    parser.add_argument("--trd-env", default="REAL")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.required_capability == "broker" and not any(value.strip() for value in args.expected_account_id):
        parser.error("--required-capability broker requires at least one non-empty --expected-account-id")
    h = run_watchdog_check(
        host=str(args.host),
        port=int(args.port),
        ensure=bool(args.ensure),
        retry_enabled=bool(args.retry_enabled),
        retry_interval_sec=float(args.retry_interval_sec),
        retry_timeout_sec=float(args.retry_timeout_sec),
        success_threshold=int(args.success_threshold),
        required_capability=args.required_capability,
        **({"expected_account_ids": args.expected_account_id, "trd_env": args.trd_env}
           if args.required_capability == "broker" else {}),
    )
    _emit(h, bool(args.json))
    return 0 if h.ok else 2


__all__ = [
    "HARD_NON_RETRYABLE_OPEND_ERROR_CODES",
    "Health",
    "build_parser",
    "classify_watchdog_result",
    "get_global_state",
    "get_global_state_once",
    "is_hard_non_retryable_opend_error",
    "main",
    "port_open",
    "run_watchdog_check",
    "try_start_opend",
    "_port_retry_loop",
]




def run_opend_watchdog(
    *,
    vpy: Path,
    base: Path,
    host: str,
    port: int,
    ensure: bool = True,
    timeout_sec: int = 35,
    retry_enabled: bool = False,
    retry_interval_sec: float = 3.0,
    retry_timeout_sec: float = 25.0,
    success_threshold: int = 2,
    required_capability: str = "both",
    expected_account_ids: list[str] | None = None,
    trd_env: str = "REAL",
    deadline: float | None = None,
    cancelled: Any | None = None,
) -> subprocess.CompletedProcess[Any] | dict[str, Any]:
    command = [
        str(vpy), "-m", "src.adapters.futu.watchdog", "--json",
        "--host", str(host), "--port", str(port),
        "--retry-interval-sec", str(retry_interval_sec),
        "--retry-timeout-sec", str(retry_timeout_sec),
        "--success-threshold", str(success_threshold),
        "--required-capability", required_capability,
    ]
    if ensure:
        command.append("--ensure")
    if retry_enabled:
        command.append("--retry-enabled")
    if required_capability == "broker":
        command.extend(["--trd-env", trd_env])
        for account_id in expected_account_ids or []:
            command.extend(["--expected-account-id", str(account_id)])
    try:
        controls = (
            {"deadline": deadline, "cancelled": cancelled}
            if deadline is not None or cancelled is not None
            else {}
        )
        return run_command(
            command,
            cwd=base,
            capture_output=True,
            text=True,
            timeout_sec=timeout_sec,
            **controls,
        )
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(
            part.decode("utf-8", errors="replace") if isinstance(part, bytes) else str(part)
            for part in (exc.stdout, exc.stderr) if part
        )
        code, message = classify_watchdog_result(None, output)
        if code == "OPEND_LOGIN_INVALID":
            return {"ok": False, "error_code": code, "message": message}
        raise


if __name__ == "__main__":
    raise SystemExit(main())
