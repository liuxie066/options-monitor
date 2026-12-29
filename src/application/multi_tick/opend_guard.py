from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.application.notification_shells import render_system_notice
from src.application.system_alerts import SystemAlertPreSendFailure, report_system_failure, report_system_recovery
from src.application.trade_time_format import format_iso_time_beijing
from src.infrastructure.io_utils import read_json, atomic_write_json as write_json, utc_now  # noqa: F401


class OpenDAlertInfraError(RuntimeError):
    """Raised when OpenD alert/recovery lock or state storage fails and caller requests fail-closed propagation."""


def _read_strict_json_dict(path: Path, *, label: str) -> dict[str, Any]:
    """Read a JSON object strictly; only FileNotFoundError yields {}.

    Any OSError (other than FileNotFoundError), JSONDecodeError, or non-dict
    payload raises so callers never overwrite or misinterpret existing state.
    """
    try:
        raw = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as exc:
        raise OSError(f"{label} unreadable: {exc}") from exc
    try:
        parsed = json.loads(raw)
    except Exception as exc:
        raise ValueError(f"{label} malformed JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{label} must be a JSON object")
    return parsed


def opend_alert_rl_path(base: Path) -> Path:
    return (base / 'output_shared' / 'state' / 'opend_alert_rate_limit.json').resolve()


@contextmanager
def _alert_state_lock(base: Path):
    path = opend_alert_rl_path(base).with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("OpenD alert lock is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _parse_utc_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _bounded_int(value: Any, *, default: int, minimum: int) -> int:
    if value is None:
        return default
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


def opend_phone_verify_pending_path(base: Path) -> Path:
    return (base / 'output_shared' / 'state' / 'opend_phone_verify_pending.json').resolve()


@contextmanager
def _phone_verify_pending_lock(base: Path):
    path = opend_phone_verify_pending_path(base).with_suffix('.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("OpenD phone verify pending lock is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def opend_probe_scope_id(
    *,
    capability: str,
    host: str,
    port: int,
    account_ids: tuple[str, ...] | list[str] = (),
    trd_env: str = 'REAL',
) -> str:
    cap = str(capability or '').strip().lower() or 'both'
    host_key = str(host or '127.0.0.1').strip()
    port_num = int(port)
    if cap == 'broker':
        env_key = str(trd_env or 'REAL').strip().upper() or 'REAL'
        ids_key = ','.join(sorted({str(v).strip() for v in (account_ids or ()) if str(v).strip()}))
        return f'broker:{host_key}:{port_num}:{env_key}:{ids_key}'
    return f'{cap}:{host_key}:{port_num}'


def read_opend_phone_verify_pending_state(base: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {
        'pending': False,
        'global_pending': False,
        'unreadable': False,
        'version': None,
        'detected_at_utc': None,
        'detail': '',
        'entries': {},
    }
    unreadable_state: dict[str, Any] = {
        'pending': True,
        'global_pending': True,
        'unreadable': True,
        'version': None,
        'detected_at_utc': None,
        'detail': 'opend_phone_verify_pending.json unreadable or malformed',
        'entries': {},
    }
    p = opend_phone_verify_pending_path(base)
    try:
        raw = p.read_text(encoding='utf-8')
    except FileNotFoundError:
        return empty
    except (OSError, UnicodeError, ValueError):
        return unreadable_state
    if not raw.strip():
        return unreadable_state
    try:
        st = json.loads(raw)
    except Exception:
        return unreadable_state
    if not isinstance(st, dict):
        return unreadable_state
    if not st.get('pending'):
        return empty
    raw_entries = st.get('entries')
    entries: dict[str, dict[str, Any]] = {}
    if isinstance(raw_entries, dict):
        for key, value in raw_entries.items():
            if isinstance(key, str) and key.strip() and isinstance(value, dict):
                entries[key] = dict(value)
    global_pending = bool(st.get('global_pending')) or (not entries)
    return {
        'pending': True,
        'global_pending': global_pending,
        'unreadable': False,
        'version': st.get('version'),
        'detected_at_utc': st.get('detected_at_utc'),
        'detail': str(st.get('detail') or ''),
        'entries': entries,
    }


def mark_opend_phone_verify_pending(
    base: Path,
    *,
    detail: str | None = None,
    scope_id: str | None = None,
    capability: str | None = None,
    host: str | None = None,
    port: int | None = None,
    trd_env: str | None = None,
    account_ids: tuple[str, ...] | list[str] | None = None,
    accounts: list[str] | tuple[str, ...] | None = None,
) -> None:
    with _phone_verify_pending_lock(base):
        p = opend_phone_verify_pending_path(base)
        p.parent.mkdir(parents=True, exist_ok=True)
        existing = _read_strict_json_dict(p, label='opend_phone_verify_pending')
        if not existing.get('pending'):
            existing = {}
        entries: dict[str, dict[str, Any]] = {}
        raw_entries = existing.get('entries')
        if isinstance(raw_entries, dict):
            for key, value in raw_entries.items():
                if isinstance(key, str) and key.strip() and isinstance(value, dict):
                    entries[key] = dict(value)
        existing_global = bool(existing.get('pending')) and (
            bool(existing.get('global_pending')) or not entries
        )
        now = utc_now()
        detail_text = (detail or '')[:2000]
        cap = str(capability or '').strip().lower()
        is_scoped_broker = bool(scope_id and cap == 'broker')
        if scope_id:
            sid_key = str(scope_id)
            prev_entry = entries.get(sid_key) if isinstance(entries.get(sid_key), dict) else {}
            prev_cap = str(prev_entry.get('capability') or '').strip().lower()
            merged_account_ids = {str(v).strip() for v in (account_ids or ()) if str(v).strip()}
            merged_accounts = {str(a).strip().lower() for a in (accounts or ()) if str(a).strip()}
            if prev_entry and prev_cap == (cap or 'both'):
                merged_account_ids.update(
                    str(v).strip() for v in (prev_entry.get('account_ids') or ()) if str(v).strip()
                )
                merged_accounts.update(
                    str(a).strip().lower() for a in (prev_entry.get('accounts') or ()) if str(a).strip()
                )
            entries[sid_key] = {
                'scope_id': sid_key,
                'capability': cap or 'both',
                'host': str(host) if host is not None else None,
                'port': int(port) if port is not None else None,
                'trd_env': str(trd_env or 'REAL') if cap == 'broker' else None,
                'account_ids': sorted(merged_account_ids),
                'accounts': sorted(merged_accounts),
                'detected_at_utc': now,
                'detail': detail_text,
                'token': uuid.uuid4().hex,
            }
        global_pending = existing_global or (not is_scoped_broker)
        payload: dict[str, Any] = {
            'pending': True,
            'detected_at_utc': now,
            'detail': detail_text,
            'version': uuid.uuid4().hex,
            'global_pending': global_pending,
            'entries': entries,
        }
        write_json(p, payload)


def clear_opend_phone_verify_pending(
    base: Path,
    *,
    verified_scope_ids: set[str] | frozenset[str] | None = None,
    expected_version: str | None = None,
    expected_detected_at_utc: str | None = None,
    expected_detail: str | None = None,
    expected_entry_tokens: dict[str, str | None] | None = None,
    clear_global: bool = False,
) -> bool:
    with _phone_verify_pending_lock(base):
        p = opend_phone_verify_pending_path(base)
        if not p.exists():
            return False
        is_cas_call = any(
            value is not None
            for value in (
                verified_scope_ids,
                expected_version,
                expected_detected_at_utc,
                expected_detail,
                expected_entry_tokens,
            )
        ) or clear_global
        if not is_cas_call:
            p.unlink()
            return True

        live = _read_strict_json_dict(p, label='opend_phone_verify_pending')
        if not live.get('pending'):
            return False
        live_version = live.get('version')
        if expected_version is not None:
            if live_version != expected_version:
                return False
        elif expected_detected_at_utc is not None or expected_detail is not None:
            if live_version is not None:
                return False
            if (
                expected_detected_at_utc is not None
                and live.get('detected_at_utc') != expected_detected_at_utc
            ) or (
                expected_detail is not None
                and str(live.get('detail') or '') != str(expected_detail)
            ):
                return False
        raw_entries = live.get('entries')
        live_entries: dict[str, dict[str, Any]] = {}
        if isinstance(raw_entries, dict):
            for key, value in raw_entries.items():
                if isinstance(key, str) and key.strip() and isinstance(value, dict):
                    live_entries[key] = dict(value)
        live_global = bool(live.get('global_pending')) or (not live_entries)
        original_global = live_global
        original_keys = set(live_entries)

        if verified_scope_ids is not None:
            for sid in list(live_entries):
                if sid not in verified_scope_ids:
                    continue
                if expected_entry_tokens is not None:
                    if sid not in expected_entry_tokens:
                        continue
                    if live_entries[sid].get('token') != expected_entry_tokens.get(sid):
                        continue
                del live_entries[sid]

        if live_global and clear_global:
            live_global = False

        if not live_global and not live_entries:
            p.unlink()
            return True
        if live_global != original_global or set(live_entries) != original_keys:
            latest_entry = max(
                live_entries.values(),
                key=lambda item: str(item.get('detected_at_utc') or ''),
                default={},
            )
            updated: dict[str, Any] = {
                'pending': True,
                'detected_at_utc': str(latest_entry.get('detected_at_utc') or live.get('detected_at_utc') or utc_now()),
                'detail': str(latest_entry.get('detail') or live.get('detail') or '')[:2000],
                'version': uuid.uuid4().hex,
                'global_pending': live_global,
                'entries': live_entries,
            }
            write_json(p, updated)
            return True
        return False


def is_opend_phone_verify_pending(base: Path) -> bool:
    return bool(read_opend_phone_verify_pending_state(base).get('pending'))


def record_opend_failure(base: Path, scope: str = 'project') -> int:
    """Increment the consecutive failure counter for *scope* and return the new count."""
    with _alert_state_lock(base):
        return _record_opend_failure_unlocked(base, scope)


def _record_opend_failure_unlocked(base: Path, scope: str) -> int:
    p = opend_alert_rl_path(base)
    p.parent.mkdir(parents=True, exist_ok=True)
    st = _read_strict_json_dict(p, label='opend_alert_rate_limit')
    fail_st = st.get('consecutive_fail_state')
    if not isinstance(fail_st, dict):
        fail_st = {}
    scope_key = str(scope or 'project')
    entry = fail_st.get(scope_key)
    if not isinstance(entry, dict):
        entry = {'count': 0}
    count = _bounded_int(entry.get('count'), default=0, minimum=0) + 1
    entry['count'] = count
    entry['last_fail_utc'] = datetime.now(timezone.utc).isoformat()
    fail_st[scope_key] = entry
    st['consecutive_fail_state'] = fail_st
    write_json(p, st)
    return count


def record_opend_recovery(base: Path, scope: str = 'project') -> int:
    """Reset the consecutive failure counter for *scope*; return the count before reset."""
    with _alert_state_lock(base):
        return _record_opend_recovery_unlocked(base, scope)


def _record_opend_recovery_unlocked(base: Path, scope: str) -> int:
    p = opend_alert_rl_path(base)
    st = _read_strict_json_dict(p, label='opend_alert_rate_limit')
    if not st:
        return 0
    fail_st = st.get('consecutive_fail_state')
    if not isinstance(fail_st, dict):
        fail_st = {}
    scope_key = str(scope or 'project')
    entry = fail_st.get(scope_key)
    prev_count = _bounded_int(entry.get('count'), default=0, minimum=0) if isinstance(entry, dict) else 0
    sent = st.get('last_sent_utc_by_error')
    has_sent_latch = isinstance(sent, dict) and any(
        str(key).startswith(f'{scope_key}::') for key in sent
    )
    if prev_count == 0 and not has_sent_latch:
        return 0
    if not isinstance(entry, dict):
        entry = {'count': 0}
    entry['count'] = 0
    entry['last_ok_utc'] = datetime.now(timezone.utc).isoformat()
    fail_st[scope_key] = entry
    st['consecutive_fail_state'] = fail_st
    # A successful probe closes the incident.  Clear the incident latch and
    # burst history so a later failure is eligible for one fresh alert.
    if isinstance(sent, dict):
        st['last_sent_utc_by_error'] = {
            key: value
            for key, value in sent.items()
            if not str(key).startswith(f'{scope_key}::')
        }
    statuses = st.get('last_delivery_status_by_error')
    if isinstance(statuses, dict):
        st['last_delivery_status_by_error'] = {
            key: value for key, value in statuses.items()
            if not str(key).startswith(f'{scope_key}::')
        }
    recent = st.get('recent_sent')
    if isinstance(recent, list):
        st['recent_sent'] = [
            item for item in recent
            if not isinstance(item, dict) or str(item.get('scope') or 'project') != scope_key
        ]
    write_json(p, st)
    return prev_count


def _opend_alert_family(error_code: str) -> str:
    code = str(error_code or '').strip().upper()
    if code in {'OPEND_NEEDS_PHONE_VERIFY', 'OPEND_NEEDS_PIC_VERIFY', 'OPEND_LOGIN_INVALID'}:
        return 'OPEND_LOGIN_ACTION_REQUIRED'
    if code in {'OPEND_PORT_CLOSED', 'OPEND_NOT_READY', 'OPEND_QOT_NOT_LOGINED', 'OPEND_API_ERROR'}:
        return 'OPEND_UNHEALTHY'
    if code.startswith('OPEND_'):
        return code
    return (code or 'OPEND_UNKNOWN')


def should_send_opend_alert(
    base: Path,
    error_code: str,
    cooldown_sec: int = 600,
    *,
    burst_window_sec: int = 900,
    burst_max: int = 3,
    scope: str = 'project',
    record: bool = True,
) -> bool:
    p = opend_alert_rl_path(base)
    now = datetime.now(timezone.utc)
    st = _read_strict_json_dict(p, label='opend_alert_rate_limit')

    m = st.get('last_sent_utc_by_error')
    if not isinstance(m, dict):
        m = {}

    family = _opend_alert_family(str(error_code))
    error_key = f"{str(scope or 'project')}::{family}"
    prev_dt = _parse_utc_iso(m.get(error_key))
    if prev_dt is not None:
        fail_st = st.get('consecutive_fail_state')
        entry = fail_st.get(str(scope or 'project')) if isinstance(fail_st, dict) else None
        last_ok = _parse_utc_iso(entry.get('last_ok_utc')) if isinstance(entry, dict) else None
        # One alert per incident; recovery clears this latch.
        if last_ok is None or prev_dt >= last_ok:
            return False

    # Project-level burst limit: cap total alert sends in a rolling window to avoid spam storms.
    rec = st.get('recent_sent')
    if not isinstance(rec, list):
        rec = []
    window_start = now.timestamp() - max(60, int(burst_window_sec))
    recent: list[dict] = []
    for item in rec:
        if not isinstance(item, dict):
            continue
        item_dt = _parse_utc_iso(item.get('ts'))
        if item_dt is not None and item_dt.timestamp() >= window_start:
            recent.append(item)
    scope_key = str(scope or 'project')
    recent_count = sum(1 for item in recent if str(item.get('scope') or 'project') == scope_key)
    if recent_count >= max(1, int(burst_max)):
        return False

    if record:
        m[error_key] = now.isoformat()
        st['last_sent_utc_by_error'] = m
        statuses = st.get('last_delivery_status_by_error')
        if not isinstance(statuses, dict):
            statuses = {}
        statuses[error_key] = 'delivery_unknown'
        st['last_delivery_status_by_error'] = statuses
        recent.append({'ts': now.isoformat(), 'scope': scope_key, 'error_code': str(error_code), 'family': family})
        st['recent_sent'] = recent[-200:]
        write_json(p, st)
    return True


def send_opend_alert(
    base: Path,
    cfg: dict,
    *,
    error_code: str,
    message_text: str,
    detail: str = '',
    no_send: bool = False,
    skip_consecutive_gate: bool = False,
    scope: str = 'project',
    account: str | None = None,
    raise_on_infra_error: bool = False,
) -> bool:
    scope_key = str(scope or 'project').strip() or 'project'
    account_key = str(account).strip().lower() if account and str(account).strip() else 'all'
    notif_cfg = cfg.get('notifications') if isinstance(cfg, dict) and isinstance(cfg.get('notifications'), dict) else {}
    cooldown_sec = _bounded_int(notif_cfg.get('opend_alert_cooldown_sec'), default=600, minimum=60)
    burst_window_sec = _bounded_int(notif_cfg.get('opend_alert_burst_window_sec'), default=900, minimum=60)
    burst_max = _bounded_int(notif_cfg.get('opend_alert_burst_max'), default=3, minimum=1)
    consecutive_threshold = _bounded_int(notif_cfg.get('opend_alert_after_consecutive_failures'), default=3, minimum=1)

    # Gate: only alert after consecutive_threshold watchdog failures.
    if not skip_consecutive_gate:
        try:
            fail_count = record_opend_failure(base, scope=scope_key)
            if fail_count < consecutive_threshold:
                return False
        except Exception as exc:
            print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
            if raise_on_infra_error:
                raise OpenDAlertInfraError(
                    f"record_opend_failure failed: {type(exc).__name__}: {exc}"
                ) from exc
            return False

    if no_send:
        return False

    now_utc = utc_now()
    fields: list[tuple[str, object]] = [
        ("时间", format_iso_time_beijing(now_utc) or now_utc),
        ("影响", "本轮行情与交易数据可能不完整"),
        ("处理", {
            "OPEND_NEEDS_PHONE_VERIFY": "请在 OpenD 完成手机验证",
            "OPEND_NEEDS_PIC_VERIFY": "请在 OpenD 完成图片验证",
            "OPEND_LOGIN_INVALID": "登录已失效，请重新登录 OpenD",
            "OPEND_RATE_LIMIT": "数据请求受限，请稍后重试",
            "OPEND_QOT_NOT_LOGINED": "OpenD 行情未登录，请登录后重试",
            "OPEND_TRD_NOT_LOGINED": "OpenD 交易未登录，请登录后重试",
            "OPEND_PORT_CLOSED": "无法连接 OpenD，请检查服务是否运行",
            "OPEND_NOT_READY": "OpenD 尚未就绪，请检查连接状态",
            "OPEND_API_ERROR": "OpenD 数据接口异常，请检查连接状态",
        }.get(str(error_code), "请检查 OpenD 连接状态")),
    ]
    msg = render_system_notice(
        component="OpenD",
        status="❌ 不可用",
        fields=fields,
    )

    try:
        with _alert_state_lock(base):
            # Reserve the incident before contacting the provider. An ambiguous
            # response remains reserved; only a proven initial-read failure can
            # release this reservation without recovery.
            if not should_send_opend_alert(
                base,
                str(error_code),
                cooldown_sec=cooldown_sec,
                burst_window_sec=burst_window_sec,
                burst_max=burst_max,
                scope=scope_key,
                record=False,
            ):
                return False
            should_send_opend_alert(
                base, str(error_code), cooldown_sec=cooldown_sec,
                burst_window_sec=burst_window_sec, burst_max=burst_max,
                scope=scope_key,
            )
            key = f'{scope_key}::{_opend_alert_family(error_code)}'
            reserved_at = (_read_strict_json_dict(opend_alert_rl_path(base), label='opend_alert_rate_limit')
                           .get('last_sent_utc_by_error', {}).get(key))
    except Exception as exc:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        if raise_on_infra_error:
            raise OpenDAlertInfraError(
                f"alert reservation lock/state failed: {type(exc).__name__}: {exc}"
            ) from exc
        return False
    try:
        outcome = report_system_failure(
            base=base, config=cfg, unit='OpenD', market='all', account=account_key,
            failure_code=_opend_alert_family(error_code), stage='watchdog',
            run_id=now_utc, rc=1, first_error_at=reserved_at or now_utc,
            opend_login_state=str(error_code), message=msg,
        )
    except SystemAlertPreSendFailure as pre_exc:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        try:
            with _alert_state_lock(base):
                path = opend_alert_rl_path(base)
                state = _read_strict_json_dict(path, label='opend_alert_rate_limit')
                if not state:
                    raise ValueError('OpenD reservation release state unavailable')
                sent = state.get('last_sent_utc_by_error', {})
                statuses = state.get('last_delivery_status_by_error', {})
                if not isinstance(sent, dict) or not isinstance(statuses, dict):
                    raise ValueError('OpenD reservation release maps invalid')
                if (reserved_at
                        and sent.get(key) == reserved_at and statuses.get(key) == 'delivery_unknown'):
                    del sent[key]
                    del statuses[key]
                    recent = state.get('recent_sent')
                    if isinstance(recent, list):
                        state['recent_sent'] = [
                            item for item in recent
                            if not (isinstance(item, dict) and item.get('scope') == scope_key
                                    and item.get('family') == _opend_alert_family(error_code)
                                    and item.get('ts') == reserved_at)
                        ]
                    write_json(path, state)
        except Exception:
            print('<3>OPEND_ALERT_RELEASE_FAILED', file=sys.stderr)
        if raise_on_infra_error:
            raise OpenDAlertInfraError(
                f"report_system_failure pre-send failed: {type(pre_exc).__name__}: {pre_exc}"
            ) from pre_exc
        return False
    except Exception as exc:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        if raise_on_infra_error:
            raise OpenDAlertInfraError(
                f"report_system_failure failed: {type(exc).__name__}: {exc}"
            ) from exc
        return False
    confirmed = outcome == 'confirmed'
    if confirmed:
        try:
            with _alert_state_lock(base):
                path = opend_alert_rl_path(base)
                state = _read_strict_json_dict(path, label='opend_alert_rate_limit')
                statuses = state.get('last_delivery_status_by_error')
                sent = state.get('last_sent_utc_by_error')
                if isinstance(statuses, dict) and isinstance(sent, dict) and sent.get(key) == reserved_at:
                    statuses[key] = 'delivery_confirmed'
                    write_json(path, state)
        except Exception as exc:
            print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
            if raise_on_infra_error:
                raise OpenDAlertInfraError(
                    f"post-send alert confirmation lock/state failed: {type(exc).__name__}: {exc}"
                ) from exc
    return confirmed


def send_opend_recovery_notice(
    base: Path,
    cfg: dict,
    *,
    scope: str = 'project',
    account: str | None = None,
    no_send: bool = False,
    raise_on_infra_error: bool = False,
) -> bool:
    """Reset consecutive failure counter and send a recovery notice if configured.

    Only sends when:
    - ``opend_alert_send_recovery_notice`` is true (default true).
    - The previous consecutive failure count was >= ``opend_alert_after_consecutive_failures``.
    """
    scope_key = str(scope or 'project').strip() or 'project'
    account_key = str(account).strip().lower() if account and str(account).strip() else 'all'
    notif_cfg = cfg.get('notifications') if isinstance(cfg, dict) and isinstance(cfg.get('notifications'), dict) else {}
    raw_send_recovery = notif_cfg.get('opend_alert_send_recovery_notice')
    send_recovery = True if raw_send_recovery is None else bool(raw_send_recovery)
    consecutive_threshold = _bounded_int(notif_cfg.get('opend_alert_after_consecutive_failures'), default=3, minimum=1)

    state_path = opend_alert_rl_path(base)
    try:
        state = _read_strict_json_dict(state_path, label='opend_alert_rate_limit')
    except Exception:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        raise
    if not state:
        return False
    sent = state.get('last_sent_utc_by_error')
    families = sorted({str(key).split('::', 1)[1] for key in sent
                       if str(key).startswith(f'{scope_key}::')}) if isinstance(sent, dict) else []
    fail_st = state.get('consecutive_fail_state')
    entry = fail_st.get(scope_key) if isinstance(fail_st, dict) else None
    has_pending_count = isinstance(entry, dict) and _bounded_int(entry.get('count'), default=0, minimum=0) > 0
    if not families and not has_pending_count:
        return False
    try:
        prev_count = record_opend_recovery(base, scope=scope_key)
    except Exception:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        raise

    should_notify = send_recovery and prev_count >= consecutive_threshold and not no_send
    if not families and not should_notify:
        return False

    now_utc = utc_now()
    msg = render_system_notice(
        component="OpenD",
        status="✅ 已恢复",
        fields=(
            ("时间", format_iso_time_beijing(now_utc) or now_utc),
            ("结果", "数据连接已恢复，将在下次扫描时更新结果"),
        ),
    )

    try:
        outcomes = [report_system_recovery(
            base=base, config=cfg, unit='OpenD', market='all', account=account_key,
            failure_code=family, stage='watchdog', message=msg,
            notify=should_notify and index == 0,
            allow_without_incident=should_notify and index == 0,
        ) for index, family in enumerate(families)]
        if not families and should_notify:
            outcomes.append(report_system_recovery(
                base=base, config=cfg, unit='OpenD', market='all', account=account_key,
                failure_code='OPEND_RECOVERY_ONLY', stage='watchdog', message=msg,
                allow_without_incident=True,
            ))
    except Exception as exc:
        print('<3>OPEND_ALERT_INFRA_FAILED', file=sys.stderr)
        if raise_on_infra_error:
            raise OpenDAlertInfraError(
                f"report_system_recovery failed: {type(exc).__name__}: {exc}"
            ) from exc
        return False
    return 'confirmed' in outcomes
