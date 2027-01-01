from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping
from src.application.runtime_trigger_context import resolve_tick_deadline, tick_subprocess_env
from src.infrastructure.external_services import run_command
from src.infrastructure.fetch_control import check_fetch_control

from domain.domain.candidate_defaults import (
    DEFAULT_SELL_CALL_WINDOW,
    DEFAULT_SELL_PUT_WINDOW,
    resolve_candidate_window,
)
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.scheduled_calendar_policy import (
    REVIEWED_SCHEDULED_YEAR_ANCHORS,
    validate_native_future_receipt,
    validate_scheduled_next_year_calendar,
)
from domain.domain.expiration_dates import MARKET_TIMEZONES, expiration_market_date
from domain.domain.fetch_source import (
    is_futu_fetch_source,
    normalize_fetch_source,
)
from domain.domain.ledger.position_fields import normalize_account
from domain.domain.option_position_identity import normalize_broker
from domain.domain.symbol_identity import (
    canonical_symbol,
    symbol_market,
)
from domain.domain.trade_contract_identity import (
    contract_key,
    normalize_contract_expiration,
    normalize_contract_option_type,
)
from src.application.position_advice_plugin import position_advice_plugin_status
from src.application.config_profiles import apply_profiles
from src.application.config_sections import (
    resolve_templates_config,
    resolve_watchlist_config,
)
from src.application.position_advice_inputs import advice_position_key, position_economics_sha256
from src.application.watchlist_runtime_config import (
    resolve_watchlist_item_runtime_config,
)
from src.infrastructure.io_utils import atomic_write_json
from src.application.payload_helpers import required_text
from src.application.opend_utils import normalize_underlier
from domain.domain.performance.strategy_evaluation import trading_calendar_dates
from src.application.provider_admission import (
    market_data_source,
    resolve_market_data_provider_name,
    resolve_market_quote_port,
)
from src.ports.errors import PortDataInvalidError
from src.ports.market_quote import MarketQuotePort, MarketQuoteRoute, TradingCalendarReceipt
from src.application.scheduled_market_calendar import (
    build_scheduled_next_year_calendar,
    reviewed_scheduled_dataset_payload,
)
from src.application.required_data_plan_identity import (
    build_required_data_expected_fetch_contract,
    required_data_plan_id,
)
from src.application.required_data_planning import build_required_data_fetch_plan
from functools import partial


_required_text = partial(required_text, error=lambda m: CloseAdviceRequiredDataPlanError(m))


def position_lot_risk_view(record: dict[str, Any], *, as_of_date: date | None = None):
    # Opening prefetch also imports this planner, without reading position lots.
    from src.application.ledger.api import position_lot_risk_view as project_lot

    return project_lot(record, as_of_date=as_of_date)


CLOSE_ADVICE_REQUIRED_DATA_PLAN_SCHEMA = "close_advice_required_data_plan.v2"
PLAN_FILE_NAME = "close_advice_required_data_plan.json"
_ACCOUNT_STATUSES = frozenset(
    {"not_applicable", "ready", "partial", "unavailable"}
)
_PLAN_STATUSES = frozenset({"complete", "partial", "failed"})
_MARKET_TRADE_DATE_TYPES: dict[str, frozenset[str]] = {
    "HK": frozenset({"WHOLE", "MORNING", "AFTERNOON"}),
    "US": frozenset({"WHOLE", "MORNING"}),
}
_CROSS_YEAR_POLICY_REASONS = frozenset(
    {
        "calendar_cross_year_unsupported",
        "scheduled_next_year_unreviewed",
        "future_calendar_receipt_incomplete",
        "future_calendar_rows_invalid",
        "future_calendar_date_outside_request",
        "future_calendar_row_invalid",
        "calendar_day_type_unsupported",
        "future_calendar_duplicate_date",
        "future_calendar_source_conflict",
        "future_calendar_reviewed_dataset_required",
        "future_calendar_unexpected_reviewed_dataset",
        "scheduled_next_year_dataset_hash_mismatch",
        "scheduled_next_year_dataset_payload_invalid",
        "scheduled_next_year_range_mismatch",
        "scheduled_next_year_sessions_mismatch",
        "scheduled_next_year_sessions_hash_mismatch",
    }
)


def cross_year_calendar_input_hash(
    *,
    market: str,
    start: date,
    end: date,
    dates: list[str],
    current_receipt: Mapping[str, Any],
    future_receipt: Mapping[str, Any],
    scheduled_next_year: Mapping[str, Any] | None,
    reviewed_next_year_dataset: Mapping[str, Any] | None,
) -> str:
    payload: dict[str, Any] = {
        "market": market,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "dates": dates,
        "current_receipt": {
            "start": current_receipt["start"],
            "end": current_receipt["end"],
            "rows": current_receipt["receipt"]["rows"],
        },
        "future_receipt": {
            "start": future_receipt["start"],
            "end": future_receipt["end"],
            "rows": future_receipt["receipt"]["rows"],
        },
    }
    if scheduled_next_year is not None:
        payload["scheduled_next_year"] = scheduled_next_year
    if reviewed_next_year_dataset is not None:
        payload["reviewed_next_year_dataset"] = reviewed_next_year_dataset
    return canonical_sha256(payload)


def _validate_current_year_segment(
    response: Any,
    *,
    market: str,
    start: date,
    end: date,
) -> tuple[list[dict[str, Any]], list[str]]:
    if (
        not isinstance(response, Mapping)
        or type(response.get("retcode")) is not int
        or response.get("retcode") != 0
        or response.get("coverage_complete") is not True
        or response.get("pagination_complete") is not True
        or type(response.get("page_count")) is not int
        or response.get("page_count") != 1
    ):
        raise ValueError("calendar receipt incomplete")
    raw_rows = response.get("rows")
    if hasattr(raw_rows, "to_dict"):
        raw_rows = raw_rows.to_dict("records")
    if type(raw_rows) is not list or any(not isinstance(row, Mapping) for row in raw_rows):
        raise ValueError("provider rows invalid")
    rows = [dict(row) for row in raw_rows]
    dates = trading_calendar_dates({**response, "rows": rows}, start=start, end=end, allow_empty=False)
    if len(dates) != len(rows):
        raise ValueError("duplicate calendar date")
    allowed_types = _MARKET_TRADE_DATE_TYPES.get(market)
    if allowed_types is None:
        raise ValueError("calendar market invalid")
    for row in rows:
        kind = str(row.get("trade_date_type") or "").strip().upper()
        if kind not in allowed_types:
            raise ValueError("calendar_day_type_unsupported")
    return rows, dates


def _enrich_adjacent_next_year_calendar(
    *,
    quote_port: MarketQuotePort,
    gateway: Any,
    market: str,
    start: date,
    end: date,
    controls: Mapping[str, Any],
    deadline: float | None,
    cancelled: Callable[[], bool] | None,
) -> dict[str, Any]:
    current_end = date(start.year, 12, 31)
    future_start = date(end.year, 1, 1)
    future_end = end

    check_fetch_control(deadline, cancelled)
    current_raw = quote_port.get_trading_days(
        gateway,
        market=market,
        start=start.isoformat(),
        end=current_end.isoformat(),
        **controls,
    )
    check_fetch_control(deadline, cancelled)
    if isinstance(current_raw, TradingCalendarReceipt):
        current_raw = current_raw.to_dict()
    current_received_at_utc = _utc_iso(datetime.now(timezone.utc))
    current_rows, current_dates = _validate_current_year_segment(
        current_raw,
        market=market,
        start=start,
        end=current_end,
    )

    check_fetch_control(deadline, cancelled)
    try:
        future_raw = quote_port.get_trading_days(
            gateway,
            market=market,
            start=future_start.isoformat(),
            end=future_end.isoformat(),
            **controls,
        )
    except PortDataInvalidError as exc:
        raise ValueError("future_calendar_rows_invalid") from exc
    if isinstance(future_raw, TradingCalendarReceipt):
        future_raw = future_raw.to_dict()
    check_fetch_control(deadline, cancelled)
    future_received_at_utc = _utc_iso(datetime.now(timezone.utc))

    # Next-year receipt must carry a raw Python list; never coerce DataFrames via to_dict.
    if (
        not isinstance(future_raw, Mapping)
        or type(future_raw.get("retcode")) is not int
        or future_raw.get("retcode") != 0
        or future_raw.get("coverage_complete") is not True
        or future_raw.get("pagination_complete") is not True
        or type(future_raw.get("page_count")) is not int
        or future_raw.get("page_count") != 1
    ):
        raise ValueError("future_calendar_receipt_incomplete")
    raw_future_rows = future_raw.get("rows")
    if type(raw_future_rows) is not list or any(
        not isinstance(row, Mapping) for row in raw_future_rows
    ):
        raise ValueError("future_calendar_rows_invalid")
    future_rows = [dict(row) for row in raw_future_rows]

    future_segment = {
        "start": future_start.isoformat(),
        "end": future_end.isoformat(),
        "receipt": {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "row_count": len(future_rows),
            "rows": future_rows,
            "received_at_utc": future_received_at_utc,
        },
    }

    if (market, future_start.year) not in REVIEWED_SCHEDULED_YEAR_ANCHORS:
        raise ValueError("scheduled_next_year_unreviewed")
    reviewed_dataset = reviewed_scheduled_dataset_payload(market, future_start.year)
    if reviewed_dataset is None:
        raise ValueError("scheduled_next_year_unreviewed")

    scheduled_next_year: dict[str, Any] | None = None
    reviewed_dataset_for_receipt: dict[str, Any] | None = None
    if not future_rows:
        future_status, f_start, f_end, _ = validate_native_future_receipt(
            future_receipt=future_segment,
            market=market,
            current_end=current_end,
            reviewed_dataset=None,
        )
        if future_status != "empty" or f_start != future_start or f_end != future_end:
            raise ValueError("future_calendar_rows_invalid")
        scheduled_next_year = build_scheduled_next_year_calendar(
            market=market,
            year=future_start.year,
            request_start=future_start,
            request_end=future_end,
        )
        if scheduled_next_year is None:
            raise ValueError("scheduled_next_year_unreviewed")
        scheduled_intervals = validate_scheduled_next_year_calendar(
            scheduled=scheduled_next_year,
            market=market,
            expected_year=future_start.year,
            expected_request_start=future_start,
            expected_request_end=future_end,
        )
        future_dates = sorted({day.isoformat() for day, _, _ in scheduled_intervals})
    else:
        future_status, f_start, f_end, future_sessions = validate_native_future_receipt(
            future_receipt=future_segment,
            market=market,
            current_end=current_end,
            reviewed_dataset=reviewed_dataset,
        )
        if future_status != "rows" or f_start != future_start or f_end != future_end:
            raise ValueError("future_calendar_rows_invalid")
        future_dates = sorted(future_sessions)
        reviewed_dataset_for_receipt = reviewed_dataset

    dates = sorted(set(current_dates) | set(future_dates))
    current_segment = {
        "start": start.isoformat(),
        "end": current_end.isoformat(),
        "receipt": {
            "retcode": 0,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
            "row_count": len(current_rows),
            "rows": current_rows,
            "received_at_utc": current_received_at_utc,
        },
    }
    receipt_payload: dict[str, Any] = {
        "retcode": 0,
        "coverage_complete": True,
        "pagination_complete": True,
        "page_count": 2,
        "row_count": len(current_rows) + len(future_rows),
        "received_at_utc": _utc_iso(datetime.now(timezone.utc)),
        "current_receipt": current_segment,
        "future_receipt": future_segment,
    }
    if scheduled_next_year is not None:
        receipt_payload["scheduled_next_year"] = scheduled_next_year
    else:
        receipt_payload["reviewed_next_year_dataset"] = reviewed_dataset_for_receipt

    return {
        "trading_calendar_status": "ok",
        "trading_calendar_dates": json.dumps(dates, separators=(",", ":")),
        "trading_calendar_input_hash": cross_year_calendar_input_hash(
            market=market,
            start=start,
            end=end,
            dates=dates,
            current_receipt=current_segment,
            future_receipt=future_segment,
            scheduled_next_year=scheduled_next_year,
            reviewed_next_year_dataset=reviewed_dataset_for_receipt,
        ),
        "trading_calendar_receipt": receipt_payload,
    }


class CloseAdviceRequiredDataPlanError(RuntimeError):
    pass


def close_advice_market_date(value: datetime, market: str) -> date:
    try:
        result = expiration_market_date(value, market)
    except ValueError as exc:
        raise CloseAdviceRequiredDataPlanError("market date requires aware UTC time and supported market") from exc
    if result is None:
        raise CloseAdviceRequiredDataPlanError("market date requires aware UTC time and supported market")
    return result


def _provider_rows(value: Any) -> list[dict[str, Any]]:
    if hasattr(value, "to_dict"):
        value = value.to_dict("records")
    if isinstance(value, list) and all(isinstance(row, Mapping) for row in value):
        return [dict(row) for row in value]
    raise ValueError("provider rows invalid")


def enrich_close_advice_required_data_plan(
    *,
    plan_path: Path,
    expected_run_id: str,
    gateway_factory: Any = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Seal independent calendar and post-prefetch market-state observations."""
    deadline = resolve_tick_deadline(deadline=deadline)
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    plan = load_close_advice_required_data_plan(path=plan_path, expected_run_id=expected_run_id)
    provider = str(plan.get("market_data_provider") or "opend").strip().lower()
    quote_port = resolve_market_quote_port(provider=provider)
    groups: dict[tuple[str, str, int, str, int], list[dict[str, Any]]] = {}
    for account in plan["accounts"].values():
        for requirement in account.get("requirements") or []:
            binding = requirement.get("fetch_binding") or {}
            if requirement.get("planning_status") != "ready" or not binding:
                continue
            b_host = str(binding.get("host") or "").strip()
            b_port = int(binding["port"]) if binding.get("port") not in (None, "") else 0
            b_route_key = str(binding.get("route_key") or "").strip()
            key = (
                str(requirement["market"]),
                b_host,
                b_port,
                b_route_key,
                date.fromisoformat(requirement["expiration"]).year,
            )
            groups.setdefault(key, []).append(requirement)
    for (market, host, port, route_key, _year), requirements in groups.items():
        start = date.fromisoformat(plan["as_of_market_dates"][market])
        end = max(date.fromisoformat(item["expiration"]) for item in requirements)
        calendar: dict[str, Any] = {
            "trading_calendar_market": market,
            "trading_calendar_as_of_market_date": start.isoformat(),
            "trading_calendar_request_start": start.isoformat(),
            "trading_calendar_request_end": end.isoformat(),
            "trading_calendar_status": "unavailable",
        }
        gateway = None
        try:
            check_fetch_control(deadline, cancelled)
            try:
                if gateway_factory is not None:
                    gateway = gateway_factory(host=host, port=port)
                else:
                    binding0 = requirements[0].get("fetch_binding") or {}
                    route_source = str(binding0.get("source") or quote_port.source_name()).strip() or quote_port.source_name()
                    opaque: dict[str, Any] = (
                        {"host": host, "port": port}
                        if (provider == "opend" or (host and port > 0))
                        else {}
                    )
                    route = MarketQuoteRoute(
                        provider=quote_port.provider_name,
                        source=route_source,
                        status="ok",
                        route_key=(route_key or None),
                        opaque_binding=opaque,
                    )
                    gateway = quote_port.open_session(route)
                if end.year == start.year:
                    response = quote_port.get_trading_days(
                        gateway, market=market, start=start.isoformat(), end=end.isoformat(), **controls,
                    )
                    if isinstance(response, TradingCalendarReceipt):
                        response = response.to_dict()
                    dates = trading_calendar_dates(response, start=start, end=end)
                    calendar.update({
                        "trading_calendar_status": "ok",
                        "trading_calendar_dates": json.dumps(dates, separators=(",", ":")),
                        "trading_calendar_input_hash": canonical_sha256({
                            "market": market, "start": start.isoformat(), "end": end.isoformat(), "dates": dates,
                        }),
                        "trading_calendar_receipt": {
                            "retcode": 0, "coverage_complete": True, "pagination_complete": True,
                            "page_count": 1, "row_count": len(response["rows"]),
                            "received_at_utc": _utc_iso(datetime.now(timezone.utc)),
                        },
                    })
                elif end.year == start.year + 1:
                    calendar.update(
                        _enrich_adjacent_next_year_calendar(
                            quote_port=quote_port,
                            gateway=gateway,
                            market=market,
                            start=start,
                            end=end,
                            controls=controls,
                            deadline=deadline,
                            cancelled=cancelled,
                        )
                    )
                else:
                    raise ValueError("calendar_cross_year_unsupported")
            except Exception as exc:
                check_fetch_control(deadline, cancelled)
                if end.year != start.year and end.year != start.year + 1:
                    calendar["trading_calendar_reason"] = "calendar_cross_year_unsupported"
                elif end.year == start.year + 1 and isinstance(exc, ValueError) and str(exc) in _CROSS_YEAR_POLICY_REASONS:
                    calendar["trading_calendar_reason"] = str(exc)
                else:
                    calendar["trading_calendar_reason"] = f"calendar_unavailable:{type(exc).__name__}"
            check_fetch_control(deadline, cancelled)
            rights = {"quote_rights_status": "unavailable", "quote_rights_market": market,
                      "quote_rights_underlier": "UNKNOWN", "quote_rights_option": "UNKNOWN"}
            if gateway is not None:
                try:
                    response = quote_port.get_quote_rights(gateway, market=market, **controls)
                    if isinstance(response, Mapping) and response.get("market") == market:
                        allowed = {"LV1", "LV2", "LV3", "BMP", "NO", "SF"}
                        rights["quote_rights_status"] = "ok" if response.get("status") == "ok" else "unavailable"
                        for scope in ("underlier", "option"):
                            value = str(response.get(f"{scope}_right") or "").upper()
                            rights[f"quote_rights_{scope}"] = value if value in allowed else "UNKNOWN"
                except Exception:
                    pass
            check_fetch_control(deadline, cancelled)
            rights["quote_rights_received_at_utc"] = _utc_iso(datetime.now(timezone.utc))
            states_by_symbol: dict[str, tuple[str, str] | None] = {}
            for requirement in requirements:
                check_fetch_control(deadline, cancelled)
                requirement.update(calendar)
                requirement.update(rights)
                requirement["trading_calendar_expiration"] = requirement["expiration"]
                if gateway is None:
                    continue
                symbol = str(requirement["symbol"])
                if symbol not in states_by_symbol:
                    states_by_symbol[symbol] = None
                    try:
                        code = normalize_underlier(symbol).code
                        state_rows = _provider_rows(quote_port.get_market_state(gateway, [code], **controls))
                        received = datetime.now(timezone.utc)
                        matching = [row for row in state_rows if str(row.get("code") or "") == code]
                        if len(matching) == 1:
                            states_by_symbol[symbol] = (
                                str(matching[0].get("market_state") or "").strip().upper(),
                                _utc_iso(received),
                            )
                    except Exception:
                        pass
                check_fetch_control(deadline, cancelled)
                state = states_by_symbol[symbol]
                if state is not None:
                    requirement["market_state_after_snapshot"] = state[0]
                    requirement["market_state_received_at_utc"] = state[1]
        finally:
            if gateway is not None:
                try:
                    gateway.close()
                except Exception:
                    pass
    check_fetch_control(deadline, cancelled)
    return publish_close_advice_required_data_plan(path=plan_path, payload=plan)


def enrich_close_advice_required_data_plan_bounded(
    *, plan_path: Path, expected_run_id: str, python: Path, repo_root: Path,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> str | None:
    """Bound the existing worker by both its stage cap and the remaining tick."""
    deadline = resolve_tick_deadline(deadline=deadline)
    try:
        result = run_command(
            [str(python), "-m", "src.application.close_advice_required_data", str(plan_path), expected_run_id],
            cwd=repo_root, capture_output=True, timeout_sec=30,
            env=tick_subprocess_env(deadline=deadline), deadline=deadline, cancelled=cancelled,
        )
        result.check_returncode()
    except subprocess.TimeoutExpired:
        check_fetch_control(deadline, cancelled)
        return "calendar_enrichment_timeout"
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"calendar_enrichment_failed:{type(exc).__name__}"
    return None


def _collect_account_advice_positions(
    *,
    account: str,
    expected_broker: str | None,
    market_dates: Mapping[str, date],
    position_records: list[dict[str, Any]],
    manual_positions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if manual_positions and position_records:
        raise CloseAdviceRequiredDataPlanError("manual and ledger position modes are exclusive per account")
    positions: list[dict[str, Any]] = []
    for record in position_records:
        try:
            view = position_lot_risk_view(record)
            market_hint = str(symbol_market(view.canonical_underlying_symbol) or "").upper()
            if market_hint not in market_dates:
                continue
            as_of_date = market_dates[market_hint]
            view = position_lot_risk_view(record, as_of_date=as_of_date)
            if not view.fields or not view.is_open or int(view.contracts_open or 0) <= 0:
                continue
            if normalize_account(view.account) != account:
                continue
            if expected_broker and normalize_broker(view.broker) != expected_broker:
                continue
            positions.append(view.as_open_position_min(as_of_date=as_of_date))
        except Exception:
            continue
    for position in manual_positions:
        if (position.get("input_source") != "user_provided"
            or not str(position.get("input_id") or "").strip()
            or position.get("lot_id") or position.get("record_id")
            or normalize_account(position.get("account")) != account
            or (expected_broker and normalize_broker(position.get("broker")) != expected_broker)):
            raise CloseAdviceRequiredDataPlanError("manual position identity/account/broker mismatch")
        positions.append(dict(position))
    return positions


def _build_position_advice_requirement(
    *,
    account: str,
    position: Mapping[str, Any],
    position_key: str,
    config: Mapping[str, Any],
    base_config: Mapping[str, Any],
    market_dates: Mapping[str, date],
    market_allow: set[str],
    blocked_markets: Mapping[str, Mapping[str, str]],
    effective_stop_profit: bool,
    include_roll_candidates: bool,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if str(position.get("side") or "").strip().lower() != "short":
        return None, None
    symbol = canonical_symbol(position.get("symbol")) or str(
        position.get("symbol") or ""
    ).strip().upper()
    market = str(symbol_market(symbol) or "").strip().upper()
    if market not in market_dates or (market_allow and market not in market_allow):
        return None, None
    as_of_date = market_dates[market]
    expiration = normalize_contract_expiration(
        position.get("expiration_ymd")
        or position.get("expiration"),
        fallback_raw=False,
    )
    option_type = normalize_contract_option_type(
        position.get("option_type"),
        fallback_raw=False,
    )
    strike = _canonical_strike(position.get("strike"))
    lot_id = str(position.get("lot_id") or position.get("record_id") or "").strip()
    try:
        expiration_date = datetime.strptime(
            str(expiration or ""),
            "%Y-%m-%d",
        ).date()
    except ValueError:
        expiration_date = None
    if expiration_date is None or expiration_date < as_of_date:
        return None, None
    is_expiry_day = expiration_date == as_of_date
    core_risk_only = is_expiry_day or (not effective_stop_profit)
    allow_roll_here = include_roll_candidates and effective_stop_profit and not is_expiry_day
    if not (position_key and symbol and option_type in {"put", "call"} and strike):
        return None, {
            "reason": "required_data_position_identity_invalid",
            "position_lot_id": lot_id or None,
            "input_source": position.get("input_source") or "ledger",
            "input_id": position.get("input_id"),
            "quote_key": None,
        }
    binding, binding_error = resolve_position_fetch_binding(
        symbol=symbol,
        account_config=config,
        base_config=base_config,
        roll_option_type=option_type if allow_roll_here else None,
    )
    quote_key = "|".join(
        contract_key(
            symbol,
            option_type,
            expiration,
            strike,
            option_type_fallback_raw=False,
            expiration_fallback_raw=False,
        )
    )
    blocked_reason = blocked_markets.get(account, {}).get(market)
    if blocked_reason:
        return None, {
            "reason": blocked_reason,
            "position_lot_id": lot_id,
            "input_source": position.get("input_source") or "ledger",
            "input_id": position.get("input_id"),
            "quote_key": quote_key,
        }
    requirement: dict[str, Any] = {
        "position_lot_id": lot_id or None,
        "input_source": position.get("input_source") or "ledger",
        "input_id": position.get("input_id"),
        "input_as_of_utc": _utc_iso(position["input_as_of_utc"]) if isinstance(position.get("input_as_of_utc"), datetime) else position.get("input_as_of_utc"),
        "position_economics_sha256": position_economics_sha256(position),
        "market": market,
        "symbol": symbol,
        "option_type": option_type,
        "expiration": expiration,
        "strike": strike,
        "requires_realized_volatility": False,
        "quote_key": quote_key,
        "planning_status": (
            "ready" if binding_error is None else "unavailable"
        ),
    }
    if core_risk_only:
        requirement["requirement_purpose"] = "core_risk_only"
    if binding is not None:
        if allow_roll_here:
            max_dte = binding.pop("roll_max_dte")
            requirement["roll_scope"] = {
                "max_dte": max_dte,
                "max_new_expiration": (as_of_date + timedelta(days=max_dte)).isoformat(),
                "direction": "up" if option_type == "call" else "down",
            }
        requirement["fetch_binding"] = binding
    if binding_error is not None:
        requirement["planning_reason"] = binding_error
    requirement["requirement_id"] = _requirement_id(
        account=account,
        requirement=requirement,
    )
    error_entry = (
        {
            "reason": binding_error,
            "position_lot_id": lot_id,
            "input_source": position.get("input_source") or "ledger",
            "input_id": position.get("input_id"),
            "quote_key": quote_key,
            "requirement_id": requirement["requirement_id"],
        }
        if binding_error is not None
        else None
    )
    return requirement, error_entry


def _build_account_close_advice_plan(
    *,
    account: str,
    config: dict[str, Any],
    base_config: Mapping[str, Any],
    market_dates: Mapping[str, date],
    market_allow: set[str],
    unavailable: Mapping[str, str],
    blocked_markets: Mapping[str, Mapping[str, str]],
    position_records: list[dict[str, Any]],
    manual_positions: list[dict[str, Any]],
    include_roll_candidates: bool,
) -> dict[str, Any]:
    close_cfg = (
        config.get("close_advice")
        if isinstance(config.get("close_advice"), Mapping)
        else {}
    )
    enabled = bool(close_cfg.get("enabled", False))
    core_risk_allowed = bool(close_cfg.get("core_risk_enabled", True))
    plugin_state = position_advice_plugin_status(config) if enabled else "disabled"
    effective_stop_profit = enabled and plugin_state == "available"
    if not enabled and not core_risk_allowed:
        return {
            "close_advice_enabled": False,
            "status": "not_applicable",
            "requirements": [],
            "planning_errors": [],
        }
    if enabled and not effective_stop_profit and not core_risk_allowed:
        return {
            "close_advice_enabled": True, "status": "unavailable", "requirements": [],
            "planning_errors": [{"reason": "position_advice_plugin_unavailable",
                                 "position_lot_id": None, "quote_key": None}],
        }
    if account in unavailable:
        if not enabled:
            return {
                "close_advice_enabled": False,
                "status": "not_applicable",
                "requirements": [],
                "planning_errors": [],
            }
        return {
            "close_advice_enabled": True,
            "status": "unavailable",
            "requirements": [],
            "planning_errors": [
                {
                    "reason": unavailable[account],
                    "position_lot_id": None,
                    "quote_key": None,
                }
            ],
        }

    portfolio_cfg = (
        config.get("portfolio")
        if isinstance(config.get("portfolio"), Mapping)
        else {}
    )
    expected_broker = normalize_broker(portfolio_cfg.get("broker"))
    positions = _collect_account_advice_positions(
        account=account,
        expected_broker=expected_broker,
        market_dates=market_dates,
        position_records=position_records,
        manual_positions=manual_positions,
    )
    if not enabled and not any(
        str(pos.get("side") or "").strip().lower() == "short" for pos in positions
    ):
        return {
            "close_advice_enabled": False,
            "status": "not_applicable",
            "requirements": [],
            "planning_errors": [],
        }
    requirements: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_positions: set[str] = set()
    for position in positions:
        position_key = advice_position_key(position)
        if position_key in seen_positions:
            raise CloseAdviceRequiredDataPlanError("duplicate advice position identity")
        if position_key:
            seen_positions.add(position_key)
        requirement, error_entry = _build_position_advice_requirement(
            account=account,
            position=position,
            position_key=position_key,
            config=config,
            base_config=base_config,
            market_dates=market_dates,
            market_allow=market_allow,
            blocked_markets=blocked_markets,
            effective_stop_profit=effective_stop_profit,
            include_roll_candidates=include_roll_candidates,
        )
        if requirement is not None:
            requirements.append(requirement)
        if error_entry is not None:
            errors.append(error_entry)
    account_entry: dict[str, Any] = {
        "close_advice_enabled": enabled,
        "status": "ready",
        "requirements": requirements,
        "planning_errors": errors,
    }
    if not effective_stop_profit:
        account_entry["stop_profit_enabled"] = False
        account_entry["core_risk_enabled"] = True
        if enabled and plugin_state != "available":
            account_entry["stop_profit_plugin_status"] = plugin_state
    return account_entry


def build_close_advice_required_data_plan(
    *,
    run_id: str,
    run_started_at_utc: datetime,
    account_configs: Mapping[str, Mapping[str, Any]],
    base_config: Mapping[str, Any],
    markets_to_run: list[str] | None,
    position_records_by_account: Mapping[str, list[dict[str, Any]]],
    unavailable_by_account: Mapping[str, str] | None = None,
    blocked_markets_by_account: Mapping[str, Mapping[str, str]] | None = None,
    manual_positions_by_account: Mapping[str, list[dict[str, Any]]] | None = None,
    include_roll_candidates: bool = False,
) -> dict[str, Any]:
    run_id_norm = _required_text(run_id, "run_id")
    market_dates = {
        market: close_advice_market_date(run_started_at_utc, market)
        for market in MARKET_TIMEZONES
    }
    market_allow = {
        str(value or "").strip().upper()
        for value in (markets_to_run or [])
        if str(value or "").strip().upper() in {"US", "HK"}
    }
    unavailable = {
        normalize_account(account): str(reason or "position_ledger_unavailable")
        for account, reason in (unavailable_by_account or {}).items()
        if normalize_account(account)
    }
    blocked_markets = {
        normalize_account(account): {
            str(market or "").strip().upper(): str(reason or "").strip()
            for market, reason in reasons.items()
            if str(market or "").strip().upper() in {"US", "HK"}
            and str(reason or "").strip()
        }
        for account, reasons in (blocked_markets_by_account or {}).items()
        if normalize_account(account) and isinstance(reasons, Mapping)
    }
    accounts: dict[str, dict[str, Any]] = {}
    for raw_account in sorted(account_configs):
        account = normalize_account(raw_account)
        if not account:
            continue
        accounts[account] = _build_account_close_advice_plan(
            account=account,
            config=dict(account_configs[raw_account]),
            base_config=base_config,
            market_dates=market_dates,
            market_allow=market_allow,
            unavailable=unavailable,
            blocked_markets=blocked_markets,
            position_records=list(position_records_by_account.get(account, [])),
            manual_positions=list((manual_positions_by_account or {}).get(account, [])),
            include_roll_candidates=include_roll_candidates,
        )

    payload = {
        "schema_version": CLOSE_ADVICE_REQUIRED_DATA_PLAN_SCHEMA,
        "market_data_provider": resolve_market_data_provider_name(base_config),
        "run_id": run_id_norm,
        "run_started_at_utc": _utc_iso(run_started_at_utc),
        "as_of_market_dates": {market: day.isoformat() for market, day in market_dates.items()},
        "accounts": accounts,
    }
    return finalize_close_advice_required_data_plan(payload)


def resolve_position_fetch_binding(
    *,
    symbol: str,
    account_config: Mapping[str, Any],
    base_config: Mapping[str, Any],
    roll_option_type: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    symbol_norm = canonical_symbol(symbol) or str(symbol or "").strip().upper()
    provider = resolve_market_data_provider_name(base_config)
    for scope, config in (
        ("account", account_config),
        ("base", base_config),
    ):
        profiles = resolve_templates_config(dict(config))
        matches: list[dict[str, Any]] = []
        for raw in resolve_watchlist_config(dict(config)):
            if not isinstance(raw, dict):
                continue
            resolved = resolve_watchlist_item_runtime_config(
                item=raw,
                profiles=profiles,
                apply_profiles_fn=apply_profiles,
            )
            candidate = canonical_symbol(resolved.get("symbol")) or str(
                resolved.get("symbol") or ""
            ).strip().upper()
            if candidate == symbol_norm:
                matches.append(resolved)
        if not matches:
            continue
        if provider == "opend":
            resolved = matches[0]
            fetch_cfg = (
                resolved.get("fetch")
                if isinstance(resolved.get("fetch"), Mapping)
                else {}
            )
            raw_source = str(fetch_cfg.get("source") or "").strip()
            host = str(fetch_cfg.get("host") or "").strip().lower()
            port = _positive_int(fetch_cfg.get("port"))
            if not (raw_source and host and port is not None):
                return None, "required_data_symbol_config_missing"
            source = normalize_fetch_source(market_data_source(provider, raw_source))
            if not is_futu_fetch_source(source):
                return None, "required_data_symbol_source_unsupported"
            binding_payload: dict[str, Any] = {
                "source": source,
                "host": host,
                "port": port,
            }
            binding = {
                **binding_payload,
                "config_scope": scope,
                "binding_id": canonical_sha256(binding_payload),
            }
            if roll_option_type in {"put", "call"}:
                defaults = DEFAULT_SELL_CALL_WINDOW if roll_option_type == "call" else DEFAULT_SELL_PUT_WINDOW
                side_cfg = resolved.get("sell_call" if roll_option_type == "call" else "sell_put")
                binding["roll_max_dte"] = resolve_candidate_window(side_cfg, defaults=defaults).max_dte
            return binding, None

        quote_port = resolve_market_quote_port(provider=provider)
        resolved_bindings: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for resolved in matches:
            route = quote_port.resolve_route(
                {
                    "market_data": {"provider": provider},
                    "symbols": [dict(resolved)],
                },
                symbol=symbol_norm,
            )
            if not route.ok:
                return (
                    None,
                    "required_data_route_conflict"
                    if route.status == "conflict"
                    else "required_data_symbol_config_missing",
                )
            source = normalize_fetch_source(route.source)
            route_key = route.neutral_route_key()
            binding_payload = {
                "source": source,
                "route_key": route_key,
            }
            resolved_bindings.append((binding_payload, resolved))
        distinct_ids = {canonical_sha256(bp) for bp, _ in resolved_bindings}
        if len(distinct_ids) > 1:
            return None, "required_data_route_conflict"
        binding_payload, resolved = resolved_bindings[0]
        binding = {
            **binding_payload,
            "config_scope": scope,
            "binding_id": canonical_sha256(binding_payload),
        }
        if roll_option_type in {"put", "call"}:
            defaults = DEFAULT_SELL_CALL_WINDOW if roll_option_type == "call" else DEFAULT_SELL_PUT_WINDOW
            side_cfg = resolved.get("sell_call" if roll_option_type == "call" else "sell_put")
            binding["roll_max_dte"] = resolve_candidate_window(side_cfg, defaults=defaults).max_dte
        return binding, None
    return None, "required_data_symbol_config_missing"


def finalize_close_advice_required_data_plan(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    out = deepcopy(dict(payload))
    accounts_raw = out.get("accounts")
    accounts_in = accounts_raw if isinstance(accounts_raw, Mapping) else {}
    accounts: dict[str, dict[str, Any]] = {}
    for raw_account in sorted(accounts_in):
        account = normalize_account(raw_account)
        raw = accounts_in[raw_account]
        if not account or not isinstance(raw, Mapping):
            continue
        item = deepcopy(dict(raw))
        enabled = bool(item.get("close_advice_enabled", False))
        core_risk_enabled = bool(item.get("core_risk_enabled", False))
        any_enabled = enabled or core_risk_enabled
        requirements = [
            dict(requirement)
            for requirement in list(item.get("requirements") or [])
            if isinstance(requirement, Mapping)
        ]
        requirements.sort(key=lambda value: str(value.get("requirement_id") or ""))
        errors = [
            dict(error)
            for error in list(item.get("planning_errors") or [])
            if isinstance(error, Mapping)
        ]
        errors.sort(
            key=lambda value: (
                str(value.get("reason") or ""),
                str(value.get("position_lot_id") or ""),
                str(value.get("quote_key") or ""),
            )
        )
        if not any_enabled:
            status = "not_applicable"
            requirements = []
            errors = []
        elif str(item.get("status") or "") == "unavailable":
            status = "unavailable"
        elif errors:
            status = "partial"
        else:
            status = "ready"
        finalized_account: dict[str, Any] = {
            "close_advice_enabled": enabled,
            "status": status,
            "requirements": requirements,
            "planning_errors": errors,
        }
        if "stop_profit_enabled" in item:
            finalized_account["stop_profit_enabled"] = bool(item.get("stop_profit_enabled"))
        if "core_risk_enabled" in item:
            finalized_account["core_risk_enabled"] = core_risk_enabled
        if item.get("stop_profit_plugin_status") is not None:
            finalized_account["stop_profit_plugin_status"] = str(item["stop_profit_plugin_status"])
        accounts[account] = finalized_account

    eligible = [
        item for item in accounts.values() if item["status"] != "not_applicable"
    ]
    ready = [item for item in eligible if item["status"] == "ready"]
    unavailable = [item for item in eligible if item["status"] == "unavailable"]
    partial = [item for item in eligible if item["status"] == "partial"]
    ready_requirements = [
        requirement
        for item in eligible
        for requirement in item["requirements"]
        if str(requirement.get("planning_status") or "ready") == "ready"
    ]
    if not eligible or (len(ready) == len(eligible)):
        status = "complete"
    elif len(unavailable) == len(eligible):
        status = "failed"
    else:
        status = "partial"
    out["accounts"] = accounts
    out["status"] = status
    out["summary"] = {
        "accounts_total": len(accounts),
        "accounts_eligible": len(eligible),
        "accounts_not_applicable": len(accounts) - len(eligible),
        "accounts_ready": len(ready),
        "accounts_partial": len(partial),
        "accounts_unavailable": len(unavailable),
        "requirements_total": sum(
            len(item["requirements"]) for item in eligible
        ),
        "requirements_ready": len(ready_requirements),
    }
    out.pop("content_sha256", None)
    out["content_sha256"] = canonical_sha256(out)
    return out


def publish_close_advice_required_data_plan(
    *,
    path: Path,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    finalized = finalize_close_advice_required_data_plan(payload)
    target = Path(path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, finalized, sort_keys=True)
    return finalized


def load_close_advice_required_data_plan(
    *,
    path: Path,
    expected_run_id: str,
) -> dict[str, Any]:
    target = Path(path).resolve()
    try:
        payload_bytes = target.read_bytes()
    except OSError as exc:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan is unreadable"
        ) from exc
    return _load_close_advice_required_data_plan_bytes(
        payload_bytes=payload_bytes,
        expected_run_id=expected_run_id,
    )


def _load_close_advice_required_data_plan_bytes(
    *,
    payload_bytes: bytes,
    expected_run_id: str,
) -> dict[str, Any]:
    try:
        payload = json.loads(payload_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan is unreadable"
        ) from exc
    if not isinstance(payload, dict):
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan must be an object"
        )
    if payload.get("schema_version") != CLOSE_ADVICE_REQUIRED_DATA_PLAN_SCHEMA:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan schema mismatch"
        )
    if str(payload.get("run_id") or "").strip() != _required_text(
        expected_run_id,
        "expected_run_id",
    ):
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan run mismatch"
        )
    status = str(payload.get("status") or "").strip()
    if status not in _PLAN_STATUSES:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan status is invalid"
        )
    content_sha256 = str(payload.get("content_sha256") or "").strip()
    content = {
        key: value
        for key, value in payload.items()
        if key != "content_sha256"
    }
    if not _is_sha256(content_sha256) or canonical_sha256(content) != content_sha256:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan content hash mismatch"
        )
    market_dates = payload.get("as_of_market_dates")
    if not isinstance(market_dates, dict) or set(market_dates) != set(MARKET_TIMEZONES):
        raise CloseAdviceRequiredDataPlanError("close-advice market dates are invalid")
    for raw in market_dates.values():
        try:
            if date.fromisoformat(str(raw)).isoformat() != raw:
                raise ValueError
        except ValueError as exc:
            raise CloseAdviceRequiredDataPlanError("close-advice market date is invalid") from exc
    try:
        started = datetime.fromisoformat(str(payload["run_started_at_utc"]).replace("Z", "+00:00"))
        if any(
            close_advice_market_date(started, market).isoformat() != market_dates[market]
            for market in MARKET_TIMEZONES
        ):
            raise ValueError
    except (KeyError, ValueError, CloseAdviceRequiredDataPlanError) as exc:
        raise CloseAdviceRequiredDataPlanError("close-advice market dates do not match run time") from exc
    accounts = payload.get("accounts")
    if not isinstance(accounts, dict):
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan accounts are invalid"
        )
    for account, raw in accounts.items():
        if not normalize_account(account) or not isinstance(raw, dict):
            raise CloseAdviceRequiredDataPlanError(
                "close-advice required-data plan account entry is invalid"
            )
        if str(raw.get("status") or "") not in _ACCOUNT_STATUSES:
            raise CloseAdviceRequiredDataPlanError(
                "close-advice required-data plan account status is invalid"
            )
    return payload


def resolve_bound_close_advice_required_data_plan(
    *,
    manifest_path: Path,
    manifest: Mapping[str, Any],
    expected_run_id: str,
    expected_plan_path: Path | None = None,
) -> tuple[dict[str, Any], Path] | None:
    snapshot = resolve_bound_close_advice_required_data_plan_snapshot(
        manifest_path=manifest_path,
        manifest=manifest,
        expected_run_id=expected_run_id,
        expected_plan_path=expected_plan_path,
    )
    if snapshot is None:
        return None
    payload, candidate, _payload_bytes = snapshot
    return payload, candidate


def resolve_bound_close_advice_required_data_plan_snapshot(
    *,
    manifest_path: Path,
    manifest: Mapping[str, Any],
    expected_run_id: str,
    expected_plan_path: Path | None = None,
) -> tuple[dict[str, Any], Path, bytes] | None:
    relpath_raw = manifest.get("close_advice_required_data_plan_relpath")
    sha_raw = manifest.get("close_advice_required_data_plan_sha256")
    if relpath_raw in (None, "") and sha_raw in (None, ""):
        return None
    relpath = Path(_required_text(relpath_raw, "plan relpath"))
    if relpath.is_absolute() or ".." in relpath.parts:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan path is unsafe"
        )
    root = Path(manifest_path).resolve().parent
    candidate = (root / relpath).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan escapes run state"
        ) from exc
    if (
        not candidate.is_file()
        or candidate.is_symlink()
        or (
            expected_plan_path is not None
            and candidate != Path(expected_plan_path).resolve()
        )
    ):
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan binding is unavailable"
        )
    expected_sha = _required_text(sha_raw, "plan sha256")
    try:
        payload_bytes = candidate.read_bytes()
    except OSError as exc:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan binding is unavailable"
        ) from exc
    if not _is_sha256(expected_sha) or hashlib.sha256(
        payload_bytes
    ).hexdigest() != expected_sha:
        raise CloseAdviceRequiredDataPlanError(
            "close-advice required-data plan file hash mismatch"
        )
    payload = _load_close_advice_required_data_plan_bytes(
        payload_bytes=payload_bytes,
        expected_run_id=expected_run_id,
    )
    return payload, candidate, payload_bytes


def account_requirement_index(
    *,
    payload: Mapping[str, Any],
    account: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, str], str]:
    account_norm = normalize_account(account)
    raw = (
        (payload.get("accounts") or {}).get(account_norm)
        if isinstance(payload.get("accounts"), Mapping)
        else None
    )
    if not isinstance(raw, Mapping):
        return {}, {}, "unavailable"
    requirements: dict[str, dict[str, Any]] = {}
    reasons: dict[str, str] = {}
    for item in list(raw.get("requirements") or []):
        if not isinstance(item, Mapping):
            continue
        lot_id = advice_position_key({**item, "lot_id": item.get("position_lot_id")})
        if not lot_id:
            continue
        requirement = dict(item)
        if lot_id in requirements:
            raise CloseAdviceRequiredDataPlanError("duplicate advice requirement identity")
        requirements[lot_id] = requirement
        reason = str(requirement.get("planning_reason") or "").strip()
        if reason:
            reasons[lot_id] = reason
    for item in list(raw.get("planning_errors") or []):
        if not isinstance(item, Mapping):
            continue
        lot_id = advice_position_key({**item, "lot_id": item.get("position_lot_id")})
        reason = str(item.get("reason") or "").strip()
        if lot_id and reason:
            reasons.setdefault(lot_id, reason)
    return requirements, reasons, str(raw.get("status") or "unavailable")


def _requirement_id(
    *,
    account: str,
    requirement: Mapping[str, Any],
) -> str:
    binding = (
        requirement.get("fetch_binding")
        if isinstance(requirement.get("fetch_binding"), Mapping)
        else {}
    )
    return canonical_sha256(
        {
            "account": account,
            "position_lot_id": requirement.get("position_lot_id"),
            "input_source": requirement.get("input_source"),
            "input_id": requirement.get("input_id"),
            "input_as_of_utc": requirement.get("input_as_of_utc"),
            "position_economics_sha256": requirement.get("position_economics_sha256"),
            "quote_key": requirement.get("quote_key"),
            "requires_realized_volatility": bool(
                requirement.get("requires_realized_volatility")
            ),
            "binding_id": binding.get("binding_id"),
        }
    )


def _canonical_strike(value: Any) -> str | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return format(number, ".12g")


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise CloseAdviceRequiredDataPlanError(
            "run_started_at_utc must be timezone-aware"
        )
    return value.isoformat().replace("+00:00", "Z")


from src.application.payload_helpers import is_sha256 as _is_sha256


__all__ = [
    "CLOSE_ADVICE_REQUIRED_DATA_PLAN_SCHEMA",
    "CloseAdviceRequiredDataPlanError",
    "PLAN_FILE_NAME",
    "account_requirement_index",
    "close_advice_market_date",
    "cross_year_calendar_input_hash",
    "build_close_advice_required_data_plan",
    "finalize_close_advice_required_data_plan",
    "load_close_advice_required_data_plan",
    "publish_close_advice_required_data_plan",
    "resolve_bound_close_advice_required_data_plan",
    "resolve_bound_close_advice_required_data_plan_snapshot",
    "resolve_position_fetch_binding",
]


if __name__ == "__main__":
    enrich_close_advice_required_data_plan(
        plan_path=Path(sys.argv[1]), expected_run_id=sys.argv[2]
    )
