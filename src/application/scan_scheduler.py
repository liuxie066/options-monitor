#!/usr/bin/env python3
from __future__ import annotations

import json
from dataclasses import dataclass, asdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.application.agent_tool_contracts import AgentToolError
from src.application.scheduled_market_calendar import (
    half_day_close_time,
    market_code_for_timezone,
    scheduled_market_day_status,
)


@dataclass
class SchedulerDecision:
    now_utc: str
    now_market: str
    now_beijing: str
    in_run_window: bool
    should_run_scan: bool
    is_notify_window_open: bool
    reason: str
    next_run_utc: str
    next_run_market: str
    next_run_beijing: str
    run_window_start_beijing: str
    run_window_end_beijing: str
    schedule_key: str
    scheduled_scan_target_market: str | None
    scheduled_target_market: str | None


STATE_DEFAULT = {
    'last_run_utc_by_account': {},
    'last_processed_scan_target_utc_by_account': {},
    'last_notify_utc': None,  # legacy
    'last_notify_utc_by_account': {},
}


def read_state(path: Path) -> dict:
    if path.exists() and path.stat().st_size > 0:
        return json.loads(path.read_text(encoding='utf-8'))
    return STATE_DEFAULT.copy()


def write_state(path: Path, state: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    from src.infrastructure.io_utils import atomic_write_text
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _resolve_base(base_dir: Path | None = None) -> Path:
    return (base_dir or Path(__file__).resolve().parents[2]).resolve()


def _resolve_config_path(config: str | Path, *, base: Path) -> Path:
    config_path = Path(config)
    if not config_path.is_absolute():
        config_path = (base / config_path).resolve()
    return config_path


def _resolve_state_path(
    *,
    base: Path,
    state_dir: str | Path = 'output_shared/state',
    state: str | Path | None = None,
) -> Path:
    state_dir_path = Path(state_dir)
    if not state_dir_path.is_absolute():
        state_dir_path = (base / state_dir_path).resolve()
    state_dir_path.mkdir(parents=True, exist_ok=True)

    if state:
        state_path = Path(state)
        if not state_path.is_absolute():
            state_path = (base / state_path).resolve()
        return state_path
    return (state_dir_path / 'scheduler_state.json').resolve()


def _load_scheduler_config(config: str | Path | dict, *, base: Path) -> dict:
    if isinstance(config, dict):
        return config
    config_path = _resolve_config_path(config, base=base)
    if config_path.suffix.lower() != '.json':
        raise SystemExit('[CONFIG_ERROR] scheduler config must be a .json file')
    return json.loads(config_path.read_text(encoding='utf-8'))


def build_scheduler_decision_payload(
    *,
    config: str | Path | dict,
    state: str | Path,
    schedule_key: str = 'schedule',
    account: str | None = None,
    force: bool = False,
    base_dir: Path | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """Build one scheduler decision without spawning the scheduler CLI."""
    base = _resolve_base(base_dir)
    cfg = _load_scheduler_config(config, base=base)
    state_path = Path(state)
    if not state_path.is_absolute():
        state_path = (base / state_path).resolve()

    schedule_key_val = str(schedule_key or 'schedule')
    schedule_cfg = cfg.get(schedule_key_val, {}) or {}
    state_data = read_state(state_path)
    decision = decide(
        schedule_cfg,
        state_data,
        now_utc or datetime.now(timezone.utc),
        account=(str(account) if account else None),
        schedule_key=schedule_key_val,
        force=bool(force),
    )
    payload = asdict(decision)
    payload['should_notify'] = bool(payload.get('is_notify_window_open'))
    return payload


def mark_scheduler_accounts(
    *,
    config: str | Path | dict,
    state: str | Path,
    state_dir: str | Path = 'output_shared/state',
    schedule_key: str = 'schedule',
    accounts: list[str],
    mark_notified: bool = False,
    mark_scanned: bool = False,
    processed_scan_targets_by_account: dict[str, str | None] | None = None,
    force: bool = False,
    base_dir: Path | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """Batch account scheduler state writes in-process.

    This keeps multi-account tick from spawning one scheduler process per
    account for simple state updates.
    """
    base = _resolve_base(base_dir)
    cfg = _load_scheduler_config(config, base=base)
    state_path = Path(state)
    if not state_path.is_absolute():
        state_path = _resolve_state_path(base=base, state_dir=state_dir, state=state)

    schedule_cfg = cfg.get(str(schedule_key or 'schedule'), {}) or {}
    schedule_enabled = bool(schedule_cfg.get('enabled', True))
    processed_targets = {
        str(account).strip(): (str(target).strip() if target else None)
        for account, target in (processed_scan_targets_by_account or {}).items()
        if str(account).strip()
    }
    account_ids = list(dict.fromkeys(
        [str(a).strip() for a in accounts if str(a).strip()] + list(processed_targets)
    ))
    if not account_ids or not (mark_notified or mark_scanned):
        return {
            'updated': False,
            'state_path': str(state_path),
            'accounts': account_ids,
            'mark_notified': bool(mark_notified),
            'mark_scanned': bool(mark_scanned),
            'processed_scan_targets_by_account': processed_targets,
        }

    state_data = read_state(state_path)
    if not schedule_enabled and not force:
        return {
            'updated': False,
            'state_path': str(state_path),
            'reason': 'schedule_disabled',
            'accounts': account_ids,
        }

    now_s = to_iso(now_utc or datetime.now(timezone.utc))
    if mark_notified:
        state_data['last_notify_utc'] = now_s
        if account_ids:
            m = state_data.get('last_notify_utc_by_account')
            if not isinstance(m, dict):
                m = {}
            for account in account_ids:
                m[str(account)] = now_s
            state_data['last_notify_utc_by_account'] = m
    if mark_scanned:
        if account_ids:
            m = state_data.get('last_run_utc_by_account')
            if not isinstance(m, dict):
                m = {}
            for account in account_ids:
                m[str(account)] = now_s
            state_data['last_run_utc_by_account'] = m
        if processed_targets:
            processed = state_data.get('last_processed_scan_target_utc_by_account')
            if not isinstance(processed, dict):
                processed = {}
            for account, target in processed_targets.items():
                if not target:
                    continue
                parsed = maybe_parse_dt(target)
                if parsed is None or parsed.tzinfo is None:
                    raise ValueError(f'processed scan target must be timezone-aware: {account}')
                existing = maybe_parse_dt(processed.get(account))
                if existing is None or existing.astimezone(timezone.utc) < parsed.astimezone(timezone.utc):
                    processed[account] = to_iso(parsed)
            state_data['last_processed_scan_target_utc_by_account'] = processed

    if mark_notified or mark_scanned:
        write_state(state_path, state_data)
    return {
        'updated': bool(mark_notified or mark_scanned),
        'state_path': str(state_path),
        'accounts': account_ids,
        'mark_notified': bool(mark_notified),
        'mark_scanned': bool(mark_scanned),
        'processed_scan_targets_by_account': processed_targets,
    }


def parse_hhmm(value: str) -> time:
    hour, minute = value.split(':', 1)
    return time(hour=int(hour), minute=int(minute))


def _parse_breaks(raw_breaks: object) -> list[tuple[time, time]]:
    if not isinstance(raw_breaks, list):
        return []
    out: list[tuple[time, time]] = []
    for item in raw_breaks:
        if not isinstance(item, dict):
            continue
        start = item.get('start')
        end = item.get('end')
        if not start or not end:
            continue
        out.append((parse_hhmm(str(start)), parse_hhmm(str(end))))
    return out


def _resolve_run_window(schedule_cfg: dict) -> tuple[time, time, list[tuple[time, time]]]:
    run_window = schedule_cfg.get('run_window') if isinstance(schedule_cfg.get('run_window'), dict) else {}
    start = parse_hhmm(str(run_window.get('start') or '09:30'))
    end = parse_hhmm(str(run_window.get('end') or '16:00'))
    return start, end, _parse_breaks(run_window.get('breaks'))


def _resolve_day_window(
    day: date,
    *,
    market: str | None,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]] | None,
) -> tuple[bool, time, time, list[tuple[time, time]], bool]:
    """Resolve effective session bounds for one market-local date.

    Returns (is_trading_day, effective_start, effective_end, effective_breaks, is_early_close).
    """
    day_breaks = list(breaks or [])
    status = scheduled_market_day_status(market, day)
    if status == "closed":
        return False, run_start, run_end, day_breaks, False
    if status == "half_day":
        early_close = half_day_close_time(market)
        if early_close is not None and early_close < run_end:
            narrowed_breaks = [(bs, be) for bs, be in day_breaks if bs < early_close]
            return True, run_start, early_close, narrowed_breaks, True
    return True, run_start, run_end, day_breaks, False


def is_run_window_open(
    now_market: datetime,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]] | None = None,
    *,
    market: str | None = None,
) -> bool:
    """Return whether the business run window is open."""
    is_trading_day, effective_start, effective_end, effective_breaks, is_early_close = _resolve_day_window(
        now_market.date(),
        market=market,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
    )
    if not is_trading_day:
        return False
    current = now_market.time()
    if is_early_close:
        if not (effective_start <= current < effective_end):
            return False
    elif not (effective_start <= current <= effective_end):
        return False

    for break_start, break_end in effective_breaks:
        if _time_in_range(current, break_start, break_end) and current != break_end:
            return False
    return True


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def maybe_parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def _time_in_range(t: time, start: time, end: time) -> bool:
    # inclusive range; supports wrap-around
    if start <= end:
        return start <= t <= end
    return t >= start or t <= end


def _market_session_dt(now_market: datetime, market_tz: ZoneInfo, session_time: time) -> datetime:
    return datetime.combine(now_market.date(), session_time, tzinfo=market_tz)


def _next_trading_day(day: date, *, market: str | None = None) -> date:
    next_day = day + timedelta(days=1)
    while scheduled_market_day_status(market, next_day) == "closed":
        next_day += timedelta(days=1)
    return next_day


def _gate_cutoff_dt(
    *,
    gate: dict,
    window_start_dt: datetime,
) -> datetime | None:
    if str(gate.get('type') or '').strip().lower() != 'before':
        return None
    gate_tz = ZoneInfo(str(gate.get('timezone') or 'Asia/Shanghai'))
    gate_time = parse_hhmm(str(gate.get('time') or '02:00'))
    try:
        day_offset = int(gate.get('day_offset_from_window_start') or 0)
    except Exception:
        day_offset = 0
    base_date = window_start_dt.astimezone(gate_tz).date() + timedelta(days=day_offset)
    return datetime.combine(base_date, gate_time, tzinfo=gate_tz)


def _target_allowed_by_gates(*, target: datetime, window_start_dt: datetime, gates: object) -> bool:
    if not isinstance(gates, list):
        return True
    for gate in gates:
        if not isinstance(gate, dict):
            continue
        gate_type = str(gate.get('type') or '').strip().lower()
        if gate_type == 'before':
            cutoff = _gate_cutoff_dt(gate=gate, window_start_dt=window_start_dt)
            if cutoff is not None and not (target.astimezone(cutoff.tzinfo) < cutoff):
                return False
    return True


def _scheduled_report_targets(
    *,
    now_market: datetime,
    market_tz: ZoneInfo,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]],
    run_points: dict,
    gates: object,
    market: str | None = None,
) -> list[datetime]:
    is_trading_day, eff_start, eff_end, eff_breaks, _is_early_close = _resolve_day_window(
        now_market.date(),
        market=market,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
    )
    if not is_trading_day:
        return []
    start_dt = _market_session_dt(now_market, market_tz, eff_start)
    end_dt = _market_session_dt(now_market, market_tz, eff_end)
    targets: list[datetime] = []
    if 'start_plus_min' in run_points:
        targets.append(start_dt + timedelta(minutes=max(int(run_points.get('start_plus_min') or 0), 0)))

    if 'hourly_minute' in run_points:
        minute = max(0, min(59, int(run_points.get('hourly_minute') or 0)))
        cursor = start_dt.replace(minute=minute, second=0, microsecond=0)
        if cursor <= start_dt:
            cursor += timedelta(hours=1)
        while cursor < end_dt:
            targets.append(cursor)
            cursor += timedelta(hours=1)

    if 'end_minus_min' in run_points:
        targets.append(end_dt - timedelta(minutes=max(int(run_points.get('end_minus_min') or 0), 0)))

    targets = sorted(set(targets))
    return [
        target
        for target in targets
        if is_run_window_open(target, run_start, run_end, eff_breaks, market=market)
        and _target_allowed_by_gates(target=target, window_start_dt=start_dt, gates=gates)
    ]


def next_daily_brief_fixed_report(*, schedule_cfg: dict, now_utc: datetime) -> str | None:
    """Return the next configured fixed report, excluding candidate checks and send cutoffs."""
    if not schedule_cfg or not schedule_cfg.get('enabled', True):
        return None
    tz_name = str(schedule_cfg.get('timezone') or 'America/New_York')
    market_tz = ZoneInfo(tz_name)
    market = market_code_for_timezone(tz_name)
    now_market = now_utc.astimezone(market_tz)
    run_start, run_end, breaks = _resolve_run_window(schedule_cfg)
    run_points = schedule_cfg.get('run_points')
    if not isinstance(run_points, dict) or not run_points:
        run_points = {'start_plus_min': 10, 'hourly_minute': 0, 'end_minus_min': 10}
    gates = schedule_cfg.get('gates') if isinstance(schedule_cfg.get('gates'), list) else []
    day_cursor = now_market
    for _ in range(15):
        reports = _scheduled_report_targets(
            now_market=day_cursor, market_tz=market_tz, run_start=run_start,
            run_end=run_end, breaks=breaks, run_points=run_points, gates=gates,
            market=market,
        )
        following = [target for target in reports if target > now_market]
        if following:
            return to_iso(min(following))
        day_cursor = datetime.combine(_next_trading_day(day_cursor.date(), market=market), time(0), tzinfo=market_tz)
    return None


def daily_brief_recovery_cutoff(*, schedule_cfg: dict, scheduled_target_market: str) -> str:
    """Return the original report's same-day replacement/send-window boundary."""
    target = datetime.fromisoformat(scheduled_target_market)
    if target.tzinfo is None:
        raise ValueError("scheduled report target must include a timezone")
    tz_name = str(schedule_cfg.get('timezone') or 'America/New_York')
    market_tz = ZoneInfo(tz_name)
    market = market_code_for_timezone(tz_name)
    target = target.astimezone(market_tz)
    run_start, run_end, breaks = _resolve_run_window(schedule_cfg)
    _is_open, eff_start, eff_end, _eff_breaks, _is_early = _resolve_day_window(
        target.date(),
        market=market,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
    )
    run_points = schedule_cfg.get('run_points')
    if not isinstance(run_points, dict) or not run_points:
        run_points = {'start_plus_min': 10, 'hourly_minute': 0, 'end_minus_min': 10}
    gates = schedule_cfg.get('gates') if isinstance(schedule_cfg.get('gates'), list) else []
    reports = _scheduled_report_targets(
        now_market=target, market_tz=market_tz, run_start=run_start,
        run_end=run_end, breaks=breaks, run_points=run_points, gates=gates,
        market=market,
    )
    start = _market_session_dt(target, market_tz, eff_start)
    boundaries = [_market_session_dt(target, market_tz, eff_end)]
    boundaries.extend(report for report in reports if report > target)
    boundaries.extend(
        cutoff for gate in gates if isinstance(gate, dict)
        if (cutoff := _gate_cutoff_dt(gate=gate, window_start_dt=start)) is not None
    )
    return to_iso(min(boundaries))


def _scheduled_candidate_check_targets(
    *,
    now_market: datetime,
    market_tz: ZoneInfo,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]],
    gates: object,
    market: str | None = None,
) -> list[datetime]:
    is_trading_day, eff_start, eff_end, eff_breaks, _is_early_close = _resolve_day_window(
        now_market.date(),
        market=market,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
    )
    if not is_trading_day:
        return []
    start_dt = _market_session_dt(now_market, market_tz, eff_start)
    end_dt = _market_session_dt(now_market, market_tz, eff_end)
    cursor = start_dt.replace(minute=30, second=0, microsecond=0)
    if cursor < start_dt:
        cursor += timedelta(hours=1)
    targets: list[datetime] = []
    while cursor < end_dt:
        if cursor.time() != time(9, 30):
            targets.append(cursor)
        cursor += timedelta(hours=1)
    return [
        target
        for target in targets
        if is_run_window_open(target, run_start, run_end, eff_breaks, market=market)
        and _target_allowed_by_gates(target=target, window_start_dt=start_dt, gates=gates)
    ]


def _scheduled_scan_targets(
    *,
    now_market: datetime,
    market_tz: ZoneInfo,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]],
    run_points: dict,
    gates: object,
    market: str | None = None,
) -> tuple[list[datetime], set[datetime]]:
    report_targets = _scheduled_report_targets(
        now_market=now_market,
        market_tz=market_tz,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
        run_points=run_points,
        gates=gates,
        market=market,
    )
    candidate_targets = _scheduled_candidate_check_targets(
        now_market=now_market,
        market_tz=market_tz,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
        gates=gates,
        market=market,
    )
    return sorted(set(report_targets) | set(candidate_targets)), set(report_targets)


def _apply_trade_date_type(
    targets: list[datetime],
    *,
    trade_date_type: str,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]],
) -> list[datetime]:
    if trade_date_type == 'WHOLE':
        return targets
    if trade_date_type not in {'MORNING', 'AFTERNOON'}:
        raise ValueError("trade_date_type is invalid")
    if len(breaks) != 1:
        raise ValueError("partial trading day requires one session break")
    break_start, break_end = breaks[0]
    if not run_start < break_start < break_end < run_end:
        raise ValueError("partial trading day session break is invalid")
    return [
        target
        for target in targets
        if (
            target.time() < break_start
            if trade_date_type == 'MORNING'
            else target.time() >= break_end
        )
    ]


def scheduled_session_slots_for_date(
    schedule_cfg: dict[str, Any],
    trading_date: date | str,
    *,
    trade_date_type: str = 'WHOLE',
) -> list[datetime]:
    """Return exact UTC minute starts for one declared market session."""

    if not isinstance(schedule_cfg, dict):
        raise ValueError("schedule_cfg must be an object")
    try:
        raw_day = None if isinstance(trading_date, date) else trading_date
        day = trading_date if isinstance(trading_date, date) else date.fromisoformat(trading_date)
    except ValueError as exc:
        raise ValueError("trading_date must be an ISO date") from exc
    if raw_day is not None and day.isoformat() != raw_day:
        raise ValueError("trading_date must be a canonical ISO date")
    if trade_date_type not in {'WHOLE', 'MORNING', 'AFTERNOON'}:
        raise ValueError("trade_date_type is invalid")
    if not bool(schedule_cfg.get('enabled', True)):
        return []
    try:
        market_tz = ZoneInfo(str(schedule_cfg.get('timezone') or 'America/New_York'))
    except ZoneInfoNotFoundError as exc:
        raise ValueError("schedule timezone is invalid") from exc
    run_start, run_end, breaks = _resolve_run_window(schedule_cfg)
    start = datetime.combine(day, run_start, tzinfo=market_tz)
    end = datetime.combine(day, run_end, tzinfo=market_tz)
    slots: list[datetime] = []
    cursor = start
    while cursor < end:
        if is_run_window_open(cursor, run_start, run_end, breaks):
            slots.append(cursor)
        cursor += timedelta(minutes=1)
    return [
        value.astimezone(timezone.utc)
        for value in _apply_trade_date_type(
            slots,
            trade_date_type=trade_date_type,
            run_start=run_start,
            run_end=run_end,
            breaks=breaks,
        )
    ]


# Compatibility for tests/operators that still inspect the old private helper.


def _next_target_after(
    *,
    now_market: datetime,
    market_tz: ZoneInfo,
    run_start: time,
    run_end: time,
    breaks: list[tuple[time, time]],
    run_points: dict,
    gates: object,
    market: str | None = None,
) -> datetime:
    day_cursor = now_market
    for _ in range(15):
        targets, _report_targets = _scheduled_scan_targets(
            now_market=day_cursor,
            market_tz=market_tz,
            run_start=run_start,
            run_end=run_end,
            breaks=breaks,
            run_points=run_points,
            gates=gates,
            market=market,
        )
        for target in targets:
            if target > now_market:
                return target.astimezone(timezone.utc)

        next_day = _next_trading_day(day_cursor.date(), market=market)
        day_cursor = datetime.combine(next_day, time(0, 0), tzinfo=market_tz)

    return now_market.astimezone(timezone.utc) + timedelta(days=1)


def _last_run_for_account(state: dict, account: str | None) -> datetime | None:
    if not account:
        return maybe_parse_dt(state.get('last_run_utc') or state.get('last_scan_utc'))
    account_key = str(account)
    for map_key in ('last_run_utc_by_account', 'last_scan_utc_by_account'):
        raw_map = state.get(map_key)
        if not isinstance(raw_map, dict):
            continue
        raw_value = raw_map.get(account_key)
        if raw_value:
            return maybe_parse_dt(raw_value)
    return None


def _last_processed_scan_target_for_account(state: dict, account: str | None) -> datetime | None:
    processed_map = state.get('last_processed_scan_target_utc_by_account')
    if isinstance(processed_map, dict):
        if not account:
            return maybe_parse_dt(state.get('last_processed_scan_target_utc'))
        raw_value = processed_map.get(str(account))
        if raw_value:
            return maybe_parse_dt(raw_value)
    return _last_run_for_account(state, account)


def decide(
    schedule_cfg: dict,
    state: dict,
    now_utc: datetime,
    account: str | None = None,
    *,
    schedule_key: str = 'schedule',
    force: bool = False,
) -> SchedulerDecision:
    schedule_enabled = bool(schedule_cfg.get('enabled', True))
    tz_name = str(schedule_cfg.get('timezone') or 'America/New_York')
    market_tz = ZoneInfo(tz_name)
    market = market_code_for_timezone(tz_name)
    now_market = now_utc.astimezone(market_tz)

    bj_tz = ZoneInfo(str(schedule_cfg.get('beijing_timezone') or 'Asia/Shanghai'))
    now_bj = now_utc.astimezone(bj_tz)

    run_start, run_end, breaks = _resolve_run_window(schedule_cfg)
    _is_trading_day, eff_start, eff_end, _eff_breaks, _is_early_close = _resolve_day_window(
        now_market.date(),
        market=market,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
    )
    in_run_window = bool(
        schedule_enabled
        and is_run_window_open(now_market, run_start, run_end, breaks, market=market)
    )
    run_points = schedule_cfg.get('run_points') if isinstance(schedule_cfg.get('run_points'), dict) else {}
    if not run_points:
        run_points = {'start_plus_min': 10, 'hourly_minute': 0, 'end_minus_min': 10}
    gates = schedule_cfg.get('gates') if isinstance(schedule_cfg.get('gates'), list) else []
    try:
        cron_interval_min = int(schedule_cfg.get('cron_interval_min') or 10)
    except Exception:
        cron_interval_min = 10
    catchup_grace = timedelta(minutes=max(1, cron_interval_min) + 2)

    last_processed_target = _last_processed_scan_target_for_account(state, account)

    targets, report_targets = _scheduled_scan_targets(
        now_market=now_market,
        market_tz=market_tz,
        run_start=run_start,
        run_end=run_end,
        breaks=breaks,
        run_points=run_points,
        gates=gates,
        market=market,
    )
    due_targets = [
        target for target in targets
        if target <= now_market and now_market <= target + catchup_grace
    ]
    due_target = due_targets[-1] if due_targets else None
    next_target = next(
        (target for target in targets if target > now_market),
        None,
    )

    if force:
        should_run_scan = True
        is_notify_window_open = True
        reason = 'force 模式：忽略交易时段目标点直接执行。'
        next_run = now_utc
    elif not schedule_enabled:
        should_run_scan = False
        is_notify_window_open = False
        reason = '调度已禁用：不扫描、不通知。'
        next_run = _next_target_after(
            now_market=now_market,
            market_tz=market_tz,
            run_start=run_start,
            run_end=run_end,
            breaks=breaks,
            run_points=run_points,
            gates=gates,
            market=market,
        )
    elif not in_run_window:
        should_run_scan = False
        is_notify_window_open = False
        reason = '业务运行窗口外：不扫描、不通知。'
        next_run = _next_target_after(
            now_market=now_market,
            market_tz=market_tz,
            run_start=run_start,
            run_end=run_end,
            breaks=breaks,
            run_points=run_points,
            gates=gates,
            market=market,
        )
    elif due_target is None:
        should_run_scan = False
        is_notify_window_open = False
        reason = '业务运行窗口内，当前没有待执行运行点。'
        next_run = (
            next_target.astimezone(timezone.utc)
            if next_target
            else _next_target_after(
                now_market=now_market,
                market_tz=market_tz,
                run_start=run_start,
                run_end=run_end,
                breaks=breaks,
                run_points=run_points,
                gates=gates,
                market=market,
            )
        )
    else:
        due_target_utc = due_target.astimezone(timezone.utc)
        already_processed = (
            last_processed_target is not None
            and last_processed_target.astimezone(timezone.utc) >= due_target_utc
        )
        is_report_target = due_target in report_targets
        should_run_scan = not already_processed
        is_notify_window_open = bool(is_report_target and not already_processed)
        if already_processed:
            reason = f'当前运行点 {due_target.strftime("%H:%M")} 已处理，等待下一个运行点。'
            if next_target is None:
                next_run = _next_target_after(
                    now_market=now_market,
                    market_tz=market_tz,
                    run_start=run_start,
                    run_end=run_end,
                    breaks=breaks,
                    run_points=run_points,
                    gates=gates,
                    market=market,
                )
            else:
                next_run = next_target.astimezone(timezone.utc)
        else:
            reason = (
                f'到达运行点 {due_target.strftime("%H:%M")}：执行扫描并允许通知。'
                if is_report_target
                else f'到达候选检查点 {due_target.strftime("%H:%M")}：执行扫描。'
            )
            next_run = now_utc

    start_dt_market = datetime.combine(now_market.date(), eff_start, tzinfo=market_tz)
    end_dt_market = datetime.combine(now_market.date(), eff_end, tzinfo=market_tz)

    return SchedulerDecision(
        now_utc=to_iso(now_utc),
        now_market=now_market.isoformat(),
        now_beijing=now_bj.isoformat(),
        in_run_window=in_run_window,
        should_run_scan=should_run_scan,
        is_notify_window_open=is_notify_window_open,
        reason=reason,
        next_run_utc=to_iso(next_run),
        next_run_market=next_run.astimezone(market_tz).isoformat(),
        next_run_beijing=next_run.astimezone(bj_tz).isoformat(),
        run_window_start_beijing=start_dt_market.astimezone(bj_tz).isoformat(),
        run_window_end_beijing=end_dt_market.astimezone(bj_tz).isoformat(),
        schedule_key=str(schedule_key),
        scheduled_scan_target_market=(
            due_target.isoformat() if due_target is not None and not force else None
        ),
        scheduled_target_market=(
            due_target.isoformat()
            if due_target is not None and due_target in report_targets and not force
            else None
        ),
    )


def reject_scheduler_run_if_due(run_if_due: bool) -> None:
    """Reject the retired scheduler-owned scan execution path."""
    if not run_if_due:
        return
    raise AgentToolError(
        code="UNSUPPORTED_OPERATION",
        message="scheduler --run-if-due is retired; scheduler is decision/mark-only",
        hint="Use `./om run tick ...` or `./om run tick-cron ...` for scan execution.",
    )


def run_scheduler(
    *,
    config: str | Path,
    state_dir: str | Path = 'output_shared/state',
    state: str | Path | None = None,
    schedule_key: str = 'schedule',
    account: str | None = None,
    run_if_due: bool = False,
    mark_notified: bool = False,
    mark_scanned: bool = False,
    jsonl: bool = False,
    force: bool = False,
    base_dir: Path | None = None,
) -> dict:
    """执行调度判定并处理状态副作用。"""
    reject_scheduler_run_if_due(run_if_due)
    base = _resolve_base(base_dir)
    config_path = _resolve_config_path(config, base=base)
    state_path = _resolve_state_path(base=base, state_dir=state_dir, state=state)

    if config_path.suffix.lower() != '.json':
        raise SystemExit('[CONFIG_ERROR] scheduler config must be a .json file')
    cfg = json.loads(config_path.read_text(encoding='utf-8'))
    if not isinstance(cfg, dict):
        raise SystemExit('[CONFIG_ERROR] scheduler config root must be a JSON object')

    schedule_key_val = str(schedule_key or 'schedule')
    raw_schedule_cfg = cfg.get(schedule_key_val)
    if raw_schedule_cfg is None:
        schedule_cfg = {}
    elif isinstance(raw_schedule_cfg, dict):
        schedule_cfg = raw_schedule_cfg
    else:
        raise SystemExit(f'[CONFIG_ERROR] scheduler config field {schedule_key_val!r} must be a JSON object')
    schedule_enabled = bool(schedule_cfg.get('enabled', True))

    now_utc = datetime.now(timezone.utc)
    state_data = read_state(state_path)
    decision = decide(
        schedule_cfg,
        state_data,
        now_utc,
        account=(str(account) if account else None),
        schedule_key=schedule_key_val,
        force=bool(force),
    )

    payload = asdict(decision)
    payload['should_notify'] = bool(payload.get('is_notify_window_open'))

    if jsonl:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if not schedule_enabled and not force:
        if not jsonl:
            print('[INFO] schedule disabled in config; no scheduling enforcement applied.')
        return payload

    if mark_notified:
        now_s = to_iso(datetime.now(timezone.utc))
        state_data['last_notify_utc'] = now_s
        if account:
            m = state_data.get('last_notify_utc_by_account')
            if not isinstance(m, dict):
                m = {}
            m[str(account)] = now_s
            state_data['last_notify_utc_by_account'] = m
        write_state(state_path, state_data)
        print(f'[DONE] marked notified -> {state_path}')
        return payload

    if mark_scanned:
        now_s = to_iso(datetime.now(timezone.utc))
        if account:
            account_key = str(account)
            m = state_data.get('last_run_utc_by_account')
            if not isinstance(m, dict):
                m = {}
            m[account_key] = now_s
            state_data['last_run_utc_by_account'] = m
            if decision.scheduled_scan_target_market:
                processed = state_data.get('last_processed_scan_target_utc_by_account')
                if not isinstance(processed, dict):
                    processed = {}
                processed[account_key] = to_iso(maybe_parse_dt(decision.scheduled_scan_target_market))
                state_data['last_processed_scan_target_utc_by_account'] = processed
        write_state(state_path, state_data)
        print(f'[DONE] marked scanned -> {state_path}')
        return payload

    return payload


# NOTE: market-session selection lives in domain.domain.select_markets_to_run.
