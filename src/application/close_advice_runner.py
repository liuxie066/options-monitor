from __future__ import annotations

import csv
from collections import OrderedDict
from collections.abc import Mapping
from io import BytesIO
import json
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

from domain.domain.expiration_dates import (
    expiration_timestamp_to_date,
)
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.performance.strategy_evaluation import trading_calendar_dates
from domain.domain.scheduled_calendar_policy import (
    REVIEWED_SCHEDULED_YEAR_ANCHORS,
    validate_native_future_receipt,
    validate_scheduled_next_year_calendar,
)
from domain.domain.close_advice import (
    CloseAdviceInput,
    DECISION_EVIDENCE_NOT_EVALUABLE,
    RECOMMENDATION_NOT_EVALUABLE,
    CLOSE_POLICY_VERSIONS,
    DEFAULT_CLOSE_POLICY,
    V4_CLOSE_POLICY_VERSION,
    safe_float,
    safe_int,
    select_close_advice_notification_rows,
    sort_advice_rows,
)
from domain.domain.position_risk_alerts import (
    evaluate_position_risk_alerts,
    select_position_risk_alert_rows,
    serialize_position_risk_alerts,
)
from domain.domain.fee_calc import (
    FUTU_HK_OPTION_FEE_BASIS,
    FUTU_US_OPTION_FEE_BASIS,
    calc_futu_option_fee,
)
from src.infrastructure.io_utils import atomic_write_text, read_json
from domain.domain.ledger.position_fields import (
    effective_expiration_ymd,
    effective_multiplier,
    normalize_account,
)
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.trade_contract_identity import (
    canonical_contract_symbol,
    contract_key,
    normalize_contract_expiration,
    normalize_contract_option_type,
)
from domain.domain.symbol_identity import symbol_market
from src.application.expiration_normalization import find_unique_near_miss_expiration
from src.application.close_advice_report_manifest import (
    publish_close_advice_report_manifest,
    publish_close_advice_report_status,
)
from src.application.close_advice_required_data import (
    CloseAdviceRequiredDataPlanError,
    account_requirement_index,
    close_advice_market_date,
    cross_year_calendar_input_hash,
    resolve_bound_close_advice_required_data_plan_snapshot,
)
from src.application.position_advice_inputs import advice_position_key, position_economics_sha256, aware_time
from src.application.close_advice_display import v4_close_lines
from src.application.position_advice_evidence import (
    QUOTE_RIGHTS_FIELDS,
    current_position_advice_evidence,
    quote_rights_proven,
)
from src.application.position_advice_plugin import evaluate_close_advice, position_advice_plugin_status, require_position_advice_plugin, PositionAdviceUnavailableError
from src.application.source_receipts import sha256_bytes
from src.application.short_put_roll import evaluate_frozen_position_roll
from src.application.roll_quote_refresh import ROLL_QUOTE_REFRESH_MIN_AGE_SECONDS
from src.application.opening_quote_evidence import OPENING_QUOTE_MAX_AGE_SECONDS
from src.application.provider_admission import resolve_market_data_provider_name
from src.application.required_data_snapshot import assert_required_data_source
from src.application.required_data_snapshot import (
    FrozenProjectionReadScope,
    FrozenRequiredDataBatch,
    FrozenRequiredDataUnavailable,
    RequiredDataSnapshotError,
    resolve_frozen_required_data_csv_bytes_batch,
)
from src.application.symbol_aliases import load_runtime_symbol_aliases
OUTPUT_COLUMNS = [
    "account",
    "position_lot_id",
    "input_source",
    "roll_advice",
    "input_id",
    "input_as_of_utc",
    "position_economics_sha256",
    "market_data_provider",
    "assessment_mode",
    "current_actionable",
    "assessment_as_of_utc",
    *QUOTE_RIGHTS_FIELDS,
    "strategy_group_id",
    "leg_role",
    "source_stock_lot_id",
    "source_wheel_branch_id",
    "strategy",
    "quote_mode",
    "required_data_snapshot_plan_id",
    "required_data_snapshot_manifest_sha256",
    "close_advice_required_data_plan_sha256",
    "required_data_requirement_id",
    "required_data_binding_id",
    "required_data_snapshot_id",
    "required_data_receipt_hash",
    "required_data_payload_sha256",
    "required_data_source_observed_at",
    "required_data_expires_at",
    "required_data_coverage",
    "required_data_expiration_status",
    "ranking_complete",
    "ranking_scope",
    "partial_candidate_policy",
    "symbol",
    "option_type",
    "expiration",
    "strike",
    "contracts_open",
    "multiplier",
    "spot",
    "currency",
    "premium",
    "bid",
    "ask",
    "close_mid",
    "dte",
    "delta",
    "gamma",
    "theta",
    "vega",
    "rho",
    "remaining_trading_sessions",
    "remaining_trading_sessions_min",
    "remaining_trading_sessions_max",
    "trading_calendar_status",
    "trading_calendar_reason",
    "trading_calendar_market",
    "trading_calendar_as_of_market_date",
    "trading_calendar_expiration",
    "trading_calendar_request_start",
    "trading_calendar_request_end",
    "trading_calendar_dates",
    "trading_calendar_input_hash",
    "trading_calendar_receipt",
    "market_state_after_snapshot",
    "market_state_received_at_utc",
    "original_dte",
    "remaining_term_ratio",
    "spread_ratio",
    "position_lifecycle_state",
    "net_capture_ratio",
    "capital_basis",
    "remaining_max_annualized_return",
    "unlock_cost_rate",
    "otm_distance",
    "v4_risk_level",
    "closing_baseline_for",
    "opening_gross_credit",
    "estimated_open_fee",
    "opening_net_credit",
    "all_in_close_cost",
    "close_cost_ratio",
    "is_otm",
    "estimated_close_fee",
    "fee_calc_status",
    "fee_calc_basis",
    "estimated_pnl_if_close_net",
    "evaluation_status",
    "quote_status",
    "reason",
    "policy_version",
    "recommendation_state",
    "decision_basis",
    "decision_evidence_status",
    "broker",
    "position_side",
    "strategy_family",
    "strategy_profile",
    "data_quality_flags",
    "risk_alerts_json",
    "highest_risk_alert_severity",
]

QUOTE_ISSUE_FLAGS = {
    "missing_quote",
    "missing_bid",
    "missing_ask",
    "missing_bid_ask",
    "invalid_bid",
    "invalid_ask",
    "invalid_bid_ask",
    "required_data_missing_expiration",
    "required_data_missing_contract",
    "required_data_fetch_error",
    "required_data_fetch_error_rate_limit",
    "required_data_fetch_skipped_non_futu_source",
    "close_advice_plan_unavailable",
    "required_data_position_not_planned",
    "required_data_symbol_config_missing",
    "required_data_symbol_source_unsupported",
    "required_data_route_conflict",
    "required_data_symbol_not_planned",
    "required_data_snapshot_unavailable",
    "opend_fetch_error",
    "opend_fetch_no_usable_quote",
    "spread_too_wide",
    "invalid_spread",
}


def _norm_symbol(value: Any, *, base_dir: Path | None = None) -> str:
    aliases = load_runtime_symbol_aliases(base_dir) if base_dir is not None else None
    return canonical_contract_symbol(value, symbol_aliases=aliases)


def _norm_option_type(value: Any) -> str:
    return normalize_contract_option_type(value, fallback_raw=True)


def _market_for_symbol(symbol: Any) -> str:
    return symbol_market(symbol) or ""


def normalize_expiration(value: Any) -> str | None:
    return normalize_contract_expiration(value, fallback_raw=True)


def _row_account(value: Any, *, default: str = "当前账户") -> str:
    return normalize_account(value) or default


def _quote_key(
    symbol: Any, option_type: Any, expiration: Any, strike: Any, *,
    base_dir: Path | None = None, aliases: Mapping[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    if base_dir is not None:
        aliases = load_runtime_symbol_aliases(base_dir)
    return contract_key(
        symbol,
        option_type,
        expiration,
        strike,
        symbol_aliases=aliases,
        option_type_fallback_raw=True,
        expiration_fallback_raw=True,
    )


def _build_contract_expiration_index(
    covered_keys: set[tuple[str, str, str, str]],
) -> dict[tuple[str, str, str], set[str]]:
    index: dict[tuple[str, str, str], set[str]] = {}
    for symbol, option_type, expiration, strike in covered_keys:
        if not (symbol and option_type and expiration and strike):
            continue
        index.setdefault((symbol, option_type, strike), set()).add(expiration)
    return index


def _quote_number(value: Any) -> float | None:
    num = safe_float(value)
    if num is None:
        return None
    if isinstance(num, float) and math.isnan(num):
        return None
    return num


def _quote_has_usable_price(quote: dict[str, Any] | None) -> bool:
    if not isinstance(quote, dict):
        return False
    bid = _quote_number(quote.get("bid"))
    ask = _quote_number(quote.get("ask"))
    return (
        bid is not None
        and ask is not None
        and bid >= 0
        and ask > 0
        and ask >= bid
    )


def _classify_required_data_coverage(
    positions: list[dict[str, Any]],
    covered_keys: set[tuple[str, str, str, str]],
    expirations_by_symbol: dict[str, set[str]],
    *,
    base_dir: Path,
) -> tuple[dict[tuple[str, str, str, str], str], dict[tuple[str, str, str, str], dict[str, Any]]]:
    reasons: dict[tuple[str, str, str, str], str] = {}
    details: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    contract_expiration_index = _build_contract_expiration_index(covered_keys)
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        key = _quote_key(pos.get("symbol"), pos.get("option_type"), _position_expiration(pos), pos.get("strike"), base_dir=base_dir)
        if not all(key) or key in covered_keys:
            continue
        available_expirations = sorted(expirations_by_symbol.get(key[0]) or set())
        has_expiration = bool(key[2] and key[2] in (expirations_by_symbol.get(key[0]) or set()))
        near_miss = find_unique_near_miss_expiration(
            key[2],
            contract_expiration_index.get((key[0], key[1], key[3])) or set(),
        )
        reasons[key] = "required_data_missing_contract" if has_expiration else "required_data_missing_expiration"
        details[key] = {
            "quote_key": "|".join(key),
            "available_expirations": available_expirations[:5],
        }
        if near_miss:
            details[key]["expiration_near_miss"] = {
                "requested_expiration": key[2],
                "matched_expiration": near_miss,
            }
    return reasons, details


def _quote_observability_flags(
    key: tuple[str, str, str, str],
    quote: dict[str, Any] | None,
    attempted_fetch_reasons: dict[tuple[str, str, str, str], str],
) -> list[str]:
    reason = attempted_fetch_reasons.get(key)
    if not reason:
        return []
    if reason in {
        "close_advice_plan_unavailable",
        "required_data_position_not_planned",
        "required_data_symbol_config_missing",
        "required_data_symbol_source_unsupported",
        "required_data_route_conflict",
        "required_data_symbol_not_planned",
        "required_data_snapshot_unavailable",
    }:
        return [reason]
    if _quote_has_usable_price(quote):
        return []
    if reason == "required_data_fetch_error_rate_limit":
        return ["required_data_fetch_error", reason]
    if reason in {"required_data_fetch_error", "required_data_fetch_skipped_non_futu_source"}:
        return [reason]
    if reason.startswith("opend_fetch_error_"):
        return ["opend_fetch_error", reason]
    return [reason]


def _filter_positions_by_markets(positions: list[dict[str, Any]], markets_to_run: list[str] | None) -> list[dict[str, Any]]:
    allow = {str(x).strip().upper() for x in (markets_to_run or []) if str(x).strip()}
    if not allow:
        return positions
    out: list[dict[str, Any]] = []
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        market = _market_for_symbol(pos.get("symbol"))
        if market and market in allow:
            out.append(pos)
    return out


def _build_quote_issue_samples(
    positions: list[dict[str, Any]],
    issue_reasons: dict[tuple[str, str, str, str], str],
    issue_details: dict[tuple[str, str, str, str], dict[str, Any]],
    *,
    base_dir: Path | None = None,
    limit: int = 3,
) -> list[str]:
    samples: list[str] = []
    for pos in positions:
        if not isinstance(pos, dict):
            continue
        key = _quote_key(pos.get("symbol"), pos.get("option_type"), _position_expiration(pos), pos.get("strike"), base_dir=base_dir)
        reason = issue_reasons.get(key)
        if not reason:
            continue
        opt = _norm_option_type(pos.get("option_type")) or "option"
        exp = _position_expiration(pos) or "-"
        strike = _num(pos.get("strike"))
        suffix = "P" if opt == "put" else ("C" if opt == "call" else "")
        reason_label = {
            "required_data_missing_expiration": "缺少到期日覆盖",
            "required_data_missing_contract": "缺少合约覆盖",
            "required_data_fetch_error": "补拉持仓覆盖失败",
            "required_data_fetch_error_rate_limit": "OpenD 限频",
            "required_data_fetch_skipped_non_futu_source": "非 Futu 行情源，无法补拉持仓覆盖",
            "opend_fetch_no_usable_quote": "无可用报价",
            "opend_fetch_error_rate_limit": "OpenD 限频",
            "opend_fetch_error_retry_budget": "OpenD 重试预算耗尽",
            "opend_fetch_error": "OpenD 拉取失败",
            "opend_fetch_skipped_non_futu_source": "非 Futu 行情源，跳过补拉",
            "opend_fetch_skipped_missing_expiration": "缺少到期日，跳过补拉",
            "opend_fetch_skipped_invalid_strike": "缺少有效行权价，跳过补拉",
        }.get(reason, reason)
        detail = issue_details.get(key) or {}
        diag = ""
        resolved_underlier = str(detail.get("resolved_underlier") or "").strip()
        requested_symbol = str(detail.get("requested_symbol") or "").strip()
        available_expirations = [str(x).strip() for x in (detail.get("available_expirations") or []) if str(x).strip()]
        near_miss_raw = detail.get("expiration_near_miss")
        near_miss: dict[str, Any] = near_miss_raw if isinstance(near_miss_raw, dict) else {}
        matched_expiration = str(near_miss.get("matched_expiration") or "").strip()
        requested_expiration = str(near_miss.get("requested_expiration") or "").strip()
        if "rate_limit" in reason and str(detail.get("message") or "").strip():
            diag = f" | detail={str(detail.get('message')).strip()[:80]}"
        elif matched_expiration:
            diag = f" | near_miss={requested_expiration or exp}->{matched_expiration}"
        elif available_expirations:
            diag = f" | have={','.join(available_expirations[:3])}"
        elif str(detail.get("message") or "").strip():
            diag = f" | detail={str(detail.get('message')).strip()[:80]}"
        elif resolved_underlier:
            diag = f" | opend={resolved_underlier}"
        elif requested_symbol:
            diag = f" | requested={requested_symbol}"
        sample = f"{_norm_symbol(pos.get('symbol'), base_dir=base_dir)} {opt} {exp} {strike}{suffix}: {reason_label}{diag}"
        if sample not in samples:
            samples.append(sample)
        if len(samples) >= max(int(limit), 0):
            break
    return samples


def _mark_not_evaluable(
    row: dict[str, Any],
    *,
    evaluation_status: str,
    quote_status: str,
    reason: str,
) -> dict[str, Any]:
    row["evaluation_status"] = evaluation_status
    row["quote_status"] = quote_status
    row["reason"] = reason
    row["recommendation_state"] = RECOMMENDATION_NOT_EVALUABLE
    row["decision_evidence_status"] = DECISION_EVIDENCE_NOT_EVALUABLE
    row["decision_basis"] = evaluation_status
    return row


def _position_expiration(pos: dict[str, Any]) -> str | None:
    exp = normalize_expiration(pos.get("expiration_ymd"))
    if exp:
        return exp
    exp = normalize_expiration(effective_expiration_ymd(pos))
    if exp:
        return exp
    return normalize_expiration(pos.get("expiration"))


def _position_premium(pos: dict[str, Any]) -> float | None:
    # ``note`` is not a payload key (``write-side-definition.md`` §2/§7,
    # 2026-09-20 ruling), so it carries no ``premium_per_share`` to fall back to.
    return safe_float(pos.get("premium"))


def _is_supported_short_option(pos: dict[str, Any]) -> bool:
    return (
        str(pos.get("side") or "").strip().lower() == "short"
        and _norm_option_type(pos.get("option_type")) in {"put", "call"}
    )


def _is_fully_reserved_settlement_pending(pos: dict[str, Any]) -> bool:
    if (
        str(pos.get("lifecycle_state") or "").strip().lower() == "conflict"
        or str(pos.get("reason_state") or "").strip().lower() == "conflict"
    ):
        return False
    reserved_map = pos.get("reserved_contracts_by_lot")
    if not isinstance(reserved_map, dict):
        return False
    lot_id = advice_position_key(pos)
    if not lot_id:
        return False
    reserved = safe_int(reserved_map.get(lot_id)) or 0
    contracts_open = safe_int(pos.get("contracts_open"))
    if contracts_open is None:
        contracts_open = safe_int(pos.get("contracts")) or 0
    return contracts_open > 0 and reserved >= contracts_open


def _position_lifecycle(
    pos: dict[str, Any],
    *,
    business_date: date,
) -> tuple[str, int | None]:
    expiration = _position_expiration(pos)
    if not expiration:
        return "unknown", None
    try:
        exp_date = datetime.strptime(expiration[:10], "%Y-%m-%d").date()
    except ValueError:
        return "unknown", None
    dte = (exp_date - business_date).days
    if _is_fully_reserved_settlement_pending(pos):
        return "settlement_pending", dte
    if dte < 0:
        return "expired_open", dte
    if dte == 0:
        return "expiry_day", dte
    return "active", dte


def _calc_dte(expiration: str | None, *, business_date: date) -> int | None:
    if not expiration:
        return None
    try:
        exp_date = datetime.strptime(expiration[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (exp_date - business_date).days


def _mid_from_quote(quote: dict[str, Any] | None) -> tuple[float | None, list[str]]:
    if not isinstance(quote, dict):
        return None, ["missing_quote"]
    bid = _quote_number(quote.get("bid"))
    ask = _quote_number(quote.get("ask"))
    if bid is None or ask is None:
        return None, ["missing_bid_ask"]
    if bid < 0 or ask <= 0 or ask < bid:
        return None, ["invalid_bid_ask"]
    return round((bid + ask) / 2, 6), ["mid_from_bid_ask"]


def _original_dte(pos: dict[str, Any], expiration: str | None) -> int | None:
    if not expiration:
        return None
    opened_at = pos.get("opened_at")
    if opened_at in (None, ""):
        return None
    if isinstance(opened_at, bool):
        return -1
    opened_date = expiration_timestamp_to_date(opened_at)
    if opened_date is None:
        return -1
    try:
        expiration_date = datetime.strptime(expiration[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (expiration_date - opened_date).days


def _position_multiplier(pos: dict[str, Any]) -> float | None:
    if isinstance(pos.get("multiplier"), bool):
        return None
    return safe_float(effective_multiplier(pos))


def _strict_fee_estimates(
    pos: dict[str, Any],
    *,
    ask: float | None,
) -> tuple[float | None, float | None, str, str | None]:
    broker = normalize_broker(pos.get("broker"))
    currency = normalize_currency(pos.get("currency"))
    premium = _position_premium(pos)
    contracts = safe_int(pos.get("contracts_open"))
    multiplier = _position_multiplier(pos)
    multiplier_int = safe_int(multiplier)
    if broker != "富途":
        return None, None, "unsupported_broker", None
    if currency not in {"USD", "HKD"}:
        return None, None, "unsupported_currency", None
    if (
        premium is None
        or premium <= 0
        or ask is None
        or ask <= 0
        or contracts is None
        or contracts <= 0
        or multiplier_int is None
        or multiplier_int <= 0
    ):
        return None, None, "unavailable", None
    try:
        open_fee = calc_futu_option_fee(
            currency,
            premium,
            contracts=contracts,
            multiplier=multiplier_int,
            is_sell=True,
        )
        close_fee = calc_futu_option_fee(
            currency,
            ask,
            contracts=contracts,
            multiplier=multiplier_int,
            is_sell=False,
        )
    except (TypeError, ValueError):
        return None, None, "unavailable", None
    if currency == "HKD":
        return (
            float(open_fee),
            float(close_fee),
            "conservative_estimate",
            FUTU_HK_OPTION_FEE_BASIS,
        )
    return (
        float(open_fee),
        float(close_fee),
        "schedule_estimate",
        FUTU_US_OPTION_FEE_BASIS,
    )


_RUNNER_MARKET_TRADE_DATE_TYPES: dict[str, frozenset[str]] = {
    "HK": frozenset({"WHOLE", "MORNING", "AFTERNOON"}),
    "US": frozenset({"WHOLE", "MORNING"}),
}
_CROSS_YEAR_RECEIPT_EXTRA_KEYS = frozenset(
    {"current_receipt", "future_receipt", "scheduled_next_year", "reviewed_next_year_dataset"}
)
_CROSS_YEAR_RECEIPT_BASE_KEYS = frozenset(
    {
        "retcode",
        "coverage_complete",
        "pagination_complete",
        "page_count",
        "row_count",
        "current_receipt",
        "future_receipt",
    }
)
_SEGMENT_RECEIPT_CORE_KEYS = frozenset(
    {
        "retcode",
        "coverage_complete",
        "pagination_complete",
        "page_count",
        "row_count",
        "rows",
    }
)


def _verify_cross_year_calendar_receipt(
    *,
    market: str,
    start: date,
    end: date,
    days: list[str],
    receipt: Mapping[str, Any],
    expected_hash: Any,
) -> None:
    if end.year != start.year + 1:
        raise ValueError("calendar_cross_year_unsupported")
    if (market, end.year) not in REVIEWED_SCHEDULED_YEAR_ANCHORS:
        raise ValueError("scheduled_next_year_unreviewed")
    if (
        type(receipt.get("retcode")) is not int
        or receipt.get("retcode") != 0
        or receipt.get("coverage_complete") is not True
        or receipt.get("pagination_complete") is not True
        or type(receipt.get("page_count")) is not int
        or receipt.get("page_count") != 2
        or type(receipt.get("row_count")) is not int
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")

    core_keys = set(receipt) - {"received_at_utc"}
    has_scheduled = "scheduled_next_year" in receipt
    has_reviewed = "reviewed_next_year_dataset" in receipt
    if has_scheduled == has_reviewed:
        raise ValueError("calendar_receipt_or_hash_mismatch")
    expected_keys = _CROSS_YEAR_RECEIPT_BASE_KEYS | (
        {"scheduled_next_year"} if has_scheduled else {"reviewed_next_year_dataset"}
    )
    if core_keys != expected_keys:
        raise ValueError("calendar_receipt_or_hash_mismatch")

    current_segment = receipt.get("current_receipt")
    if not isinstance(current_segment, Mapping) or set(current_segment) != {"start", "end", "receipt"}:
        raise ValueError("calendar_receipt_or_hash_mismatch")
    cur_start_raw = current_segment.get("start")
    cur_end_raw = current_segment.get("end")
    cur_start = date.fromisoformat(str(cur_start_raw))
    cur_end = date.fromisoformat(str(cur_end_raw))
    if (
        cur_start.isoformat() != cur_start_raw
        or cur_end.isoformat() != cur_end_raw
        or cur_start != start
        or cur_end != date(start.year, 12, 31)
        or cur_start.year != cur_end.year
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")
    cur_inner = current_segment.get("receipt")
    if (
        not isinstance(cur_inner, Mapping)
        or set(cur_inner) - {"received_at_utc"} != _SEGMENT_RECEIPT_CORE_KEYS
        or type(cur_inner.get("retcode")) is not int
        or cur_inner.get("retcode") != 0
        or cur_inner.get("coverage_complete") is not True
        or cur_inner.get("pagination_complete") is not True
        or type(cur_inner.get("page_count")) is not int
        or cur_inner.get("page_count") != 1
        or type(cur_inner.get("row_count")) is not int
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")
    cur_rows = cur_inner.get("rows")
    if (
        type(cur_rows) is not list
        or any(not isinstance(row, Mapping) for row in cur_rows)
        or cur_inner["row_count"] != len(cur_rows)
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")
    current_dates = trading_calendar_dates(cur_inner, start=cur_start, end=cur_end, allow_empty=False)
    if len(current_dates) != len(cur_rows):
        raise ValueError("calendar_receipt_or_hash_mismatch")
    allowed_types = _RUNNER_MARKET_TRADE_DATE_TYPES.get(market)
    if allowed_types is None or any(
        str(row.get("trade_date_type") or "").strip().upper() not in allowed_types
        for row in cur_rows
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")

    future_segment = receipt.get("future_receipt")
    if not isinstance(future_segment, Mapping) or set(future_segment) != {"start", "end", "receipt"}:
        raise ValueError("calendar_receipt_or_hash_mismatch")
    fut_inner = future_segment.get("receipt")
    if (
        not isinstance(fut_inner, Mapping)
        or set(fut_inner) - {"received_at_utc"} != _SEGMENT_RECEIPT_CORE_KEYS
        or type(fut_inner.get("row_count")) is not int
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")
    fut_rows = fut_inner.get("rows")
    if (
        type(fut_rows) is not list
        or any(not isinstance(row, Mapping) for row in fut_rows)
        or fut_inner["row_count"] != len(fut_rows)
    ):
        raise ValueError("calendar_receipt_or_hash_mismatch")

    reviewed_dataset = receipt.get("reviewed_next_year_dataset") if has_reviewed else None
    future_status, future_start, future_end, future_sessions = validate_native_future_receipt(
        future_receipt=future_segment,
        market=market,
        current_end=cur_end,
        reviewed_dataset=reviewed_dataset,
    )
    if future_start != date(end.year, 1, 1) or future_end != end:
        raise ValueError("calendar_receipt_or_hash_mismatch")

    scheduled_next_year = receipt.get("scheduled_next_year") if has_scheduled else None
    if has_scheduled:
        if future_status != "empty":
            raise ValueError("calendar_receipt_or_hash_mismatch")
        scheduled_intervals = validate_scheduled_next_year_calendar(
            scheduled=scheduled_next_year,
            market=market,
            expected_year=end.year,
            expected_request_start=future_start,
            expected_request_end=future_end,
        )
        derived_future_dates = sorted({day.isoformat() for day, _, _ in scheduled_intervals})
    else:
        if future_status != "rows":
            raise ValueError("calendar_receipt_or_hash_mismatch")
        derived_future_dates = sorted(future_sessions)

    if receipt["row_count"] != len(cur_rows) + len(fut_rows):
        raise ValueError("calendar_receipt_or_hash_mismatch")

    derived_dates = sorted(set(current_dates) | set(derived_future_dates))
    if days != derived_dates:
        raise ValueError("calendar_receipt_or_hash_mismatch")

    computed_hash = cross_year_calendar_input_hash(
        market=market,
        start=start,
        end=end,
        dates=derived_dates,
        current_receipt=current_segment,
        future_receipt=future_segment,
        scheduled_next_year=scheduled_next_year,
        reviewed_next_year_dataset=reviewed_dataset,
    )
    if computed_hash != expected_hash:
        raise ValueError("calendar_receipt_or_hash_mismatch")


def _close_advice_calendar_evidence(
    *,
    requirement: Mapping[str, Any] | None,
    quote: Mapping[str, Any] | None,
    market: str,
    market_date: date,
    expiration: str | None,
) -> tuple[dict[str, Any], bool]:
    evidence = {
        key: requirement.get(key)
        for key in (
            "trading_calendar_status", "trading_calendar_reason", "trading_calendar_market",
            "trading_calendar_as_of_market_date", "trading_calendar_expiration",
            "trading_calendar_request_start", "trading_calendar_request_end",
            "trading_calendar_dates", "trading_calendar_input_hash", "trading_calendar_receipt",
            "market_state_after_snapshot", "market_state_received_at_utc",
        )
    } if requirement else {"trading_calendar_status": "unavailable", "trading_calendar_reason": "calendar_plan_missing"}
    evidence.update({"remaining_trading_sessions": None, "remaining_trading_sessions_min": None, "remaining_trading_sessions_max": None})
    if not requirement or not quote:
        return evidence, False
    try:
        snapshot = datetime.fromisoformat(str(quote["snapshot_received_at_utc"]).replace("Z", "+00:00"))
        if (
            snapshot.tzinfo is None
            or str(quote.get("market") or "").upper() != market
            or close_advice_market_date(snapshot, market) != market_date
            or requirement.get("market") != market
            or requirement.get("expiration") != expiration
        ):
            raise ValueError("snapshot_market_date_mismatch")
    except (KeyError, ValueError, TypeError, CloseAdviceRequiredDataPlanError):
        evidence.update({"trading_calendar_status": "unavailable", "trading_calendar_reason": "snapshot_market_date_mismatch"})
        return evidence, False
    if not requirement.get("trading_calendar_status"):
        evidence.update({"trading_calendar_status": "unavailable", "trading_calendar_reason": "calendar_plan_not_enriched"})
        return evidence, True
    if (
        requirement.get("trading_calendar_market") != market
        or requirement.get("trading_calendar_as_of_market_date") != market_date.isoformat()
        or requirement.get("trading_calendar_expiration") != expiration
    ):
        evidence.update({"trading_calendar_status": "unavailable", "trading_calendar_reason": "calendar_binding_mismatch"})
        return evidence, False
    if requirement.get("trading_calendar_status") == "unavailable":
        return evidence, True
    if requirement.get("trading_calendar_status") != "ok":
        evidence.update({"trading_calendar_status": "unavailable", "trading_calendar_reason": "calendar_binding_mismatch"})
        return evidence, False
    try:
        raw_start = requirement["trading_calendar_request_start"]
        raw_end = requirement["trading_calendar_request_end"]
        start = date.fromisoformat(str(raw_start))
        end = date.fromisoformat(str(raw_end))
        expiry = date.fromisoformat(str(expiration))
        days = json.loads(str(requirement["trading_calendar_dates"]))
        receipt = requirement["trading_calendar_receipt"]
        if (
            start.isoformat() != raw_start
            or end.isoformat() != raw_end
            or expiry.isoformat() != expiration
            or start != market_date
            or end < expiry
            or end.year != expiry.year
            or start > end
            or not isinstance(days, list)
            or not days
            or any(not isinstance(item, str) for item in days)
            or days != sorted(set(days))
            or not isinstance(receipt, Mapping)
        ):
            raise ValueError("calendar_receipt_or_hash_mismatch")
        parsed = [date.fromisoformat(item) for item in days]
        if any(day.isoformat() != raw or not start <= day <= end for raw, day in zip(days, parsed)):
            raise ValueError("calendar_date_invalid")
        if start.year == end.year:
            if (
                _CROSS_YEAR_RECEIPT_EXTRA_KEYS & set(receipt)
                or type(receipt.get("retcode")) is not int
                or receipt.get("retcode") != 0
                or receipt.get("coverage_complete") is not True
                or receipt.get("pagination_complete") is not True
                or type(receipt.get("page_count")) is not int
                or receipt.get("page_count") != 1
                or type(receipt.get("row_count")) is not int
                or receipt["row_count"] < len(days)
                or canonical_sha256({
                    "market": market, "start": start.isoformat(), "end": end.isoformat(), "dates": days,
                }) != requirement["trading_calendar_input_hash"]
            ):
                raise ValueError("calendar_receipt_or_hash_mismatch")
        else:
            _verify_cross_year_calendar_receipt(
                market=market,
                start=start,
                end=end,
                days=days,
                receipt=receipt,
                expected_hash=requirement["trading_calendar_input_hash"],
            )
        future = sum(market_date < day <= expiry for day in parsed)
        today_in_calendar = market_date in parsed
        include_today: bool | None = False if not today_in_calendar else None
        state_time_raw = requirement.get("market_state_received_at_utc")
        if today_in_calendar and state_time_raw:
            state_time = datetime.fromisoformat(str(state_time_raw).replace("Z", "+00:00"))
            state = str(requirement.get("market_state_after_snapshot") or "").upper()
            if (
                state_time.tzinfo is not None
                and state_time >= snapshot
                and close_advice_market_date(state_time, market) == market_date
            ):
                if state in {"MORNING", "AFTERNOON"}:
                    include_today = True
                elif state in {"CLOSED", "AFTERNOON_END", "AFTER_HOURS_BEGIN", "AFTER_HOURS_END"}:
                    include_today = False
        minimum = future + int(include_today is True)
        maximum = future + int(include_today is not False and today_in_calendar)
        evidence["remaining_trading_sessions_min"] = minimum
        evidence["remaining_trading_sessions_max"] = maximum
        if minimum == maximum:
            evidence["remaining_trading_sessions"] = minimum
    except (KeyError, ValueError, TypeError, json.JSONDecodeError, CloseAdviceRequiredDataPlanError):
        evidence.update({"trading_calendar_status": "unavailable", "trading_calendar_reason": "calendar_receipt_or_hash_mismatch"})
        return evidence, False
    return evidence, True


def _position_to_input(
    pos: dict[str, Any],
    quote: dict[str, Any] | None,
    *,
    business_date: date,
    calendar_evidence: Mapping[str, Any] | None = None,
    policy_version: str = DEFAULT_CLOSE_POLICY,
) -> tuple[CloseAdviceInput, list[str]]:
    expiration = _position_expiration(pos)
    mid, quote_flags = _mid_from_quote(quote)
    bid = safe_float((quote or {}).get("bid"))
    ask = safe_float((quote or {}).get("ask"))
    open_fee, close_fee, fee_status, fee_basis = _strict_fee_estimates(
        pos,
        ask=ask,
    )
    return (
        CloseAdviceInput(
            policy_version=policy_version,
            account=normalize_account(pos.get("account")),
            position_lot_id=str(pos.get("lot_id") or pos.get("record_id") or "").strip() or None,
            input_source=str(pos.get("input_source") or "ledger"),
            input_id=pos.get("input_id"),
            input_as_of_utc=pos.get("input_as_of_utc"),
            symbol=_norm_symbol(pos.get("symbol")),
            option_type=_norm_option_type(pos.get("option_type")),
            side=str(pos.get("side") or "").strip().lower(),
            expiration=expiration,
            strike=safe_float(pos.get("strike")),
            contracts_open=safe_int(pos.get("contracts_open")),
            premium=_position_premium(pos),
            bid=bid,
            ask=ask,
            dte=_calc_dte(expiration, business_date=business_date),
            delta=safe_float((quote or {}).get("delta")),
            remaining_trading_sessions=safe_int((calendar_evidence or {}).get("remaining_trading_sessions")),
            remaining_trading_sessions_min=safe_int((calendar_evidence or {}).get("remaining_trading_sessions_min")),
            remaining_trading_sessions_max=safe_int((calendar_evidence or {}).get("remaining_trading_sessions_max")),
            multiplier=_position_multiplier(pos),
            spot=safe_float((quote or {}).get("spot")),
            currency=normalize_currency(pos.get("currency") or (quote or {}).get("currency")),
            original_dte=_original_dte(pos, expiration),
            estimated_open_fee=open_fee,
            estimated_close_fee=close_fee,
            fee_calc_status=fee_status,
            fee_calc_basis=fee_basis,
        ),
        quote_flags,
    )


def _evaluate_position_close_advice(
    *,
    inp: CloseAdviceInput,
    pos: dict[str, Any],
    quote: dict[str, Any] | None,
) -> dict[str, Any]:
    del quote
    row = evaluate_close_advice(inp)
    if row["policy_version"] != CLOSE_POLICY_VERSIONS[inp.policy_version]:
        raise PositionAdviceUnavailableError("Installed Position Advice plugin lacks the selected policy")
    row.update(
        {
            "broker": normalize_broker(pos.get("broker")),
            "position_side": str(pos.get("side") or "").strip().lower(),
            **_position_relationship_fields(pos),
            "strategy_family": (
                "sell_put" if inp.option_type == "put" else "covered_call"
            ),
            "strategy_profile": row["policy_version"],
        }
    )
    return row


def _lifecycle_not_evaluable_row(
    *,
    inp: CloseAdviceInput,
    pos: dict[str, Any],
    config: dict[str, Any],
    lifecycle_state: str,
) -> dict[str, Any]:
    reasons = {
        "settlement_pending": "持仓已有待确认的交割或行权平仓预留，等待结算核验；当前不请求常规平仓报价",
        "expiry_day": "持仓已到到期日，已离开提前止盈窗口，当前不请求常规平仓报价",
        "expired_open": "持仓到期日已过但仍标记为 open，需要先核对持仓生命周期；当前不请求行情",
        "unknown": "持仓缺少可解析到期日，当前无法确定生命周期或评估平仓建议",
    }
    flags = {
        "settlement_pending": "option_close_settlement_pending",
        "expiry_day": "expiry_day_lifecycle",
        "expired_open": "expired_position_marked_open",
        "unknown": "missing_expiration",
    }
    row: dict[str, Any] = {
        "account": str(inp.account or "").strip().lower(),
        "position_lot_id": inp.position_lot_id,
        "symbol": str(inp.symbol or "").strip().upper(),
        "option_type": str(inp.option_type or "").strip().lower(),
        "expiration": inp.expiration,
        "strike": safe_float(inp.strike),
        "contracts_open": safe_int(inp.contracts_open),
        "premium": safe_float(inp.premium),
        "close_mid": None,
        "bid": None,
        "ask": None,
        "dte": safe_int(inp.dte),
        "position_lifecycle_state": lifecycle_state,
        "multiplier": safe_float(inp.multiplier),
        "estimated_close_fee": None,
        "fee_calc_status": "not_required",
        "fee_calc_basis": None,
        "estimated_pnl_if_close_net": None,
        "spread_ratio": None,
        "reason": reasons[lifecycle_state],
        "evaluation_status": "not_evaluable",
        "quote_status": "not_required" if lifecycle_state != "unknown" else "not_evaluable",
        "data_quality_flags": flags[lifecycle_state],
        "currency": str(inp.currency or "").strip().upper() or None,
        "spot": safe_float(inp.spot),
        "policy_version": CLOSE_POLICY_VERSIONS[(config.get("close_advice") or {}).get("policy_version", DEFAULT_CLOSE_POLICY)],
        "recommendation_state": RECOMMENDATION_NOT_EVALUABLE,
        "decision_basis": flags[lifecycle_state],
        "decision_evidence_status": DECISION_EVIDENCE_NOT_EVALUABLE,
    }
    row.update(
        {
            "broker": normalize_broker(pos.get("broker")),
            "position_side": str(pos.get("side") or "").strip().lower(),
            **_position_relationship_fields(pos),
            "strategy_family": (
                "sell_put" if inp.option_type == "put" else "covered_call"
            ),
            "strategy_profile": row["policy_version"],
        }
    )
    return row


def _position_relationship_fields(pos: dict[str, Any]) -> dict[str, str | None]:
    return {
        field: str(pos.get(field) or "").strip() or None
        for field in ("strategy_group_id", "leg_role", "source_stock_lot_id", "source_wheel_branch_id", "strategy")
    }


def _with_extra_flags(row: dict[str, Any], flags: list[str]) -> dict[str, Any]:
    cur = [x for x in str(row.get("data_quality_flags") or "").split(";") if x]
    for flag in flags:
        if flag and flag not in cur:
            cur.append(flag)
    row["data_quality_flags"] = ";".join(cur)
    return row


def _money(value: Any, currency: Any) -> str:
    v = safe_float(value)
    if v is None:
        return "-"
    ccy = normalize_currency(currency)
    prefix = "$" if ccy == "USD" else ("HK$" if ccy == "HKD" else "")
    abs_v = abs(v)
    fmt = f"{v:,.2f}" if abs_v < 100 else f"{v:,.0f}"
    if prefix:
        return f"{prefix}{fmt}"
    return f"{fmt} {ccy}".strip()


def _pct(value: Any) -> str:
    v = safe_float(value)
    if v is None:
        return "-"
    return f"{v * 100:.1f}%"


def _num(value: Any) -> str:
    v = safe_float(value)
    if v is None:
        return "-"
    return f"{v:.2f}"


def render_markdown(rows: list[dict[str, Any]], *, max_items: int) -> str:
    selected = select_close_advice_notification_rows(
        rows,
        max_items_per_account=max_items,
    )
    if not selected:
        return ""

    grouped: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for row in selected:
        acct = _row_account(row.get("account"))
        grouped.setdefault(acct, []).append(row)

    lines: list[str] = []
    for acct, acct_rows in grouped.items():
        if lines:
            lines.append("")
        lines.append(f"### [{acct}] 提前止盈提醒")
        for row in acct_rows:
            if row.get("policy_version") == V4_CLOSE_POLICY_VERSION:
                lines.extend(v4_close_lines(row))
                continue
            opt = "Put" if str(row.get("option_type")) == "put" else "Call"
            exp = row.get("expiration") or "-"
            strike = _num(row.get("strike"))
            currency = row.get("currency")
            lines.extend(
                [
                    f"- {row.get('symbol')} {opt} {exp} @{strike} · 建议买回平仓",
                    (
                        f"- 条件: 净兑现 {_pct(row.get('net_capture_ratio'))} | "
                        f"剩余最高年化 {_pct(row.get('remaining_max_annualized_return'))} | "
                        f"{'Put 担保资金代理' if opt == 'Put' else 'Call 标的市值代理'} "
                        f"{_money(row.get('capital_basis'), currency)}"
                    ),
                    (
                        f"- 价格: 当前 ask={_money(row.get('ask'), currency)} | "
                        f"全成本={_money(row.get('all_in_close_cost'), currency)} | "
                        f"预计净锁定={_money(row.get('estimated_pnl_if_close_net'), currency)}"
                    ),
                    f"- 理由: {row.get('reason') or '-'}",
                ]
            )
    return "\n".join(lines).strip() + "\n"


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    from io import StringIO

    buf = StringIO()
    writer = csv.DictWriter(buf, fieldnames=OUTPUT_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        output = dict(row)
        for field in ("trading_calendar_receipt", "roll_advice", "required_data_coverage"):
            if isinstance(output.get(field), Mapping):
                output[field] = json.dumps(
                    output[field], sort_keys=True, separators=(",", ":"), allow_nan=False
                )
        writer.writerow(output)
    atomic_write_text(path, buf.getvalue(), encoding="utf-8")


def _load_context(context_path: Path) -> dict[str, Any]:
    obj = read_json(context_path, default=None)
    return _validate_context(obj)


def _validate_context(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError("close_advice position context is missing or malformed")
    status = str(obj.get("context_status") or "").strip().lower()
    ledger = obj.get("ledger") if isinstance(obj.get("ledger"), dict) else {}
    if status == "unavailable" or bool(ledger.get("fail_closed")):
        raise ValueError("close_advice position context is unavailable")
    if not isinstance(obj.get("open_positions_min"), list):
        raise ValueError("close_advice position context has no valid open_positions_min list")
    return obj


def _snapshot_integrity_failure_result(
    *,
    output_dir: Path,
    run_id: str | None,
    reason: str,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    manifest = publish_close_advice_report_status(
        output_dir=output_dir,
        status="failed",
        run_id=run_id,
        quote_mode="frozen_snapshot",
        reason=reason,
        evidence=evidence,
    )
    return {
        "enabled": True,
        "status": "snapshot_integrity_failed",
        "snapshot_authority": "invalid",
        "quote_mode": "frozen_snapshot",
        "rows": 0,
        "evaluable_rows": 0,
        "evaluation_gap_rows": 0,
        "notify_rows": 0,
        "recommendation_counts": {},
        "evaluation_status_counts": {},
        "flag_counts": {"required_data_snapshot_integrity_failed": 1},
        "quote_issue_rows": 0,
        "quote_issue_samples": [],
        "coverage_summary": {},
        "quote_fetch_diagnostics": {
            "attempted": 0,
            "coverage_missing": 0,
            "coverage_fetch_attempted_symbols": 0,
            "network_fetch_attempts": 0,
            "required_data_write_attempts": 0,
            "position_requirements_total": 0,
            "position_requirements_planned": 0,
            "position_requirements_validated": 0,
            "position_requirements_missing": 0,
            "binding_ids": [],
        },
        "quote_freshness": {
            "enforced": True,
            "authority": "required_data_snapshot_manifest",
            "symbols": {},
        },
        "report_manifest": manifest,
        "integrity_failure": {
            "reason": reason,
            "evidence": dict(evidence or {}),
        },
        "csv": str(Path(output_dir).resolve() / "close_advice.csv"),
        "text": str(Path(output_dir).resolve() / "close_advice.txt"),
        "notification_text": "",
    }


def _frozen_position_plan_reasons(
    *,
    positions: list[dict[str, Any]],
    requirements: dict[str, dict[str, Any]],
    requirement_reasons: dict[str, str],
    account_status: str,
    base_dir: Path,
) -> tuple[
    dict[str, str],
    set[str],
]:
    reasons: dict[str, str] = {}
    symbols_to_validate: set[str] = set()
    for position in positions:
        if not isinstance(position, dict):
            continue
        key = _quote_key(
            position.get("symbol"),
            position.get("option_type"),
            _position_expiration(position),
            position.get("strike"),
            base_dir=base_dir,
        )
        if not all(key):
            continue
        lot_id = advice_position_key(position)
        if account_status == "unavailable":
            reasons[lot_id] = "close_advice_plan_unavailable"
            continue
        requirement = requirements.get(lot_id)
        if requirement is None:
            reasons[lot_id] = "required_data_position_not_planned"
            continue
        if (str(requirement.get("quote_key") or "") != "|".join(key)
            or requirement.get("position_economics_sha256") != position_economics_sha256(position)
            or (requirement.get("input_source") or "ledger") != (position.get("input_source") or "ledger")
            or (position.get("input_source") == "user_provided" and
                aware_time(requirement.get("input_as_of_utc")) != aware_time(position.get("input_as_of_utc")))):
            reasons[lot_id] = "required_data_position_not_planned"
            continue
        planning_reason = (
            requirement_reasons.get(lot_id)
            or str(requirement.get("planning_reason") or "").strip()
        )
        if (
            str(requirement.get("planning_status") or "ready") != "ready"
            or planning_reason
        ):
            reasons[lot_id] = (
                planning_reason or "required_data_position_not_planned"
            )
            continue
        symbols_to_validate.add(key[0])
    return reasons, symbols_to_validate


def _validate_frozen_symbols(
    *,
    batch: FrozenRequiredDataBatch,
    symbols: set[str],
    expected_manifest_sha256: str,
    expected_source: str = "opend",
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, bytes],
]:
    provenance: dict[str, dict[str, Any]] = {}
    unavailable: dict[str, str] = {}
    csv_bytes_by_symbol: dict[str, bytes] = {}
    for symbol in sorted(symbols):
        try:
            (
                symbol_provenance,
                symbol_csv_bytes,
            ) = batch.resolve(symbol)
            assert_required_data_source(symbol_provenance, expected_source=expected_source, symbol=symbol)
            if (
                str(symbol_provenance.get("manifest_sha256") or "")
                != expected_manifest_sha256
            ):
                raise RequiredDataSnapshotError(
                    "required-data snapshot manifest changed during Close Advice"
                )
            provenance[symbol] = symbol_provenance
            csv_bytes_by_symbol[symbol] = symbol_csv_bytes
        except FrozenRequiredDataUnavailable as exc:
            if exc.reason in {
                "manifest_invalid",
                "receipt_or_payload_mismatch",
            }:
                raise RequiredDataSnapshotError(str(exc)) from exc
            unavailable[symbol] = (
                "required_data_symbol_not_planned"
                if exc.reason == "symbol_entry_missing"
                else "required_data_snapshot_unavailable"
            )
    return provenance, unavailable, csv_bytes_by_symbol


def _load_frozen_required_data_quotes(
    *,
    csv_bytes_by_symbol: dict[str, bytes],
    base_dir: Path,
    provenance_by_symbol: dict[str, dict[str, Any]] | None = None,
) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    quotes: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    aliases = load_runtime_symbol_aliases(base_dir) if csv_bytes_by_symbol else None
    for symbol in sorted(csv_bytes_by_symbol):
        try:
            frame = pd.read_csv(BytesIO(csv_bytes_by_symbol[symbol]))
        except (
            UnicodeDecodeError,
            ValueError,
            pd.errors.EmptyDataError,
            pd.errors.ParserError,
        ) as exc:
            raise RequiredDataSnapshotError(
                f"{symbol} sealed required-data CSV is unreadable"
            ) from exc
        coverage = ((provenance_by_symbol or {}).get(symbol) or {}).get("required_data_coverage")
        if isinstance(coverage, dict) and coverage.get("status") == "partial":
            from src.application.required_data_coverage import (
                covered_required_data_frame,
                required_data_candidate_coverage,
            )

            frame = covered_required_data_frame(frame, coverage)
        frame = frame.astype(object).where(pd.notna(frame), None)
        for row in frame.to_dict("records"):
            key = _quote_key(
                row.get("symbol") or symbol,
                row.get("option_type"),
                row.get("expiration"),
                row.get("strike"),
                aliases=aliases,
            )
            if all(key):
                if isinstance(coverage, dict) and coverage.get("status") == "partial":
                    row.update(required_data_candidate_coverage(row, coverage))
                quotes[key] = row
    return quotes


def _roll_quote_refresh(
    *,
    refresh_fn: Any,
    quotes: dict[tuple[str, str, str, str], dict[str, Any]],
    quote_keys_by_symbol: Mapping[str, list[tuple[str, str, str, str]]],
    positions: list[dict[str, Any]],
    requirements: Mapping[str, Mapping[str, Any]],
    provenance: Mapping[str, Mapping[str, Any]],
    market_dates: Mapping[str, date],
    config: Mapping[str, Any],
    base_dir: Path,
    now: datetime,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Re-observe open short-put roll contracts through the plan's fetch route.

    The window re-anchored here is the same one ``evaluate_frozen_position_roll``
    consumes: overlaying a fresh row for an existing sealed identity changes
    only its observation timestamps, never the frozen candidate set. Symbols
    whose sealed evidence is still inside the refresh threshold keep their
    sealed rows and say so in the returned audit block. Fresh market-state and
    quote-rights receipts follow the refreshed snapshots so the evidence
    coherence rules still hold.
    """
    scopes: dict[str, list[tuple[str, str]]] = {}
    for position in positions:
        if str(position.get("option_type") or "").strip().lower() != "put":
            continue
        try:
            contracts = int(position.get("contracts_open") or 0)
        except (TypeError, ValueError):
            continue
        if contracts <= 0:
            continue
        scope = (requirements.get(advice_position_key(position)) or {}).get("roll_scope")
        if not isinstance(scope, Mapping):
            continue
        old_expiry = _position_expiration(position)
        max_expiry = str(scope.get("max_new_expiration") or "").strip()
        if not old_expiry or not max_expiry:
            continue
        symbol = _quote_key(
            position.get("symbol"), "put", old_expiry, position.get("strike"),
            base_dir=base_dir,
        )[0]
        if symbol:
            scopes.setdefault(symbol, []).append((old_expiry, max_expiry))
    if not scopes:
        return {}, {}
    evidence: dict[str, dict[str, Any]] = {}
    receipts: dict[str, dict[str, Any]] = {}
    pending: list[tuple[dict[str, Any], set[tuple[str, str, str, str]], float | None]] = []
    for symbol, ranges in sorted(scopes.items()):
        keys = {
            key
            for key in quote_keys_by_symbol.get(symbol, ())
            if key[1] == "put"
            and any(start <= key[2] <= end for start, end in ranges)
        }
        if not keys:
            evidence[symbol] = {
                "source": "point_of_use_refresh",
                "status": "unavailable",
                "reason_codes": ["quote_refresh_scope_missing"],
                "refreshed_at_utc": now.isoformat(),
            }
            continue
        sealed_observations = [
            value
            for key in keys
            for field in ("snapshot_received_at_utc", "spot_observed_at_utc")
            if (value := aware_time((quotes.get(key) or {}).get(field))) is not None
        ]
        sealed_observed = min(sealed_observations) if sealed_observations else None
        age = (now - sealed_observed).total_seconds() if sealed_observed else None
        if age is not None and age < ROLL_QUOTE_REFRESH_MIN_AGE_SECONDS:
            evidence[symbol] = {
                "source": "sealed_scan",
                "status": "not_needed",
                "observed_at_utc": sealed_observed.isoformat(),
                "sealed_age_seconds": round(age, 3),
            }
            continue
        binding = (
            (
                (provenance.get(symbol) or {}).get("expected_fetch_contract")
                or {}
            ).get("fetch_binding")
            or {}
        )
        host, port = binding.get("host"), binding.get("port")
        route_key = str(binding.get("route_key") or "").strip() or None
        source = str(binding.get("source") or "").strip() or None
        has_address = bool(host) and port not in (None, "")
        if not has_address and not route_key:
            evidence[symbol] = {
                "source": "point_of_use_refresh",
                "status": "unavailable",
                "reason_codes": ["quote_refresh_binding_unavailable"],
                "observed_at_utc": (
                    sealed_observed.isoformat() if sealed_observed else None
                ),
                "sealed_age_seconds": round(age, 3) if age is not None else None,
            }
            continue
        strikes = [value for key in keys if (value := safe_float(key[3])) is not None]
        trading_date = market_dates.get(_market_for_symbol(symbol))
        target_payload: dict[str, Any] = {
            "symbol": symbol,
            "expirations": sorted({key[2] for key in keys}),
            "min_strike": min(strikes) if strikes else None,
            "max_strike": max(strikes) if strikes else None,
            "trading_date": trading_date.isoformat() if trading_date else None,
        }
        if has_address:
            target_payload["host"] = str(host)
            target_payload["port"] = int(port)
        if route_key is not None:
            target_payload["route_key"] = route_key
        if source is not None:
            target_payload["source"] = source
        pending.append((target_payload, keys, age))
    if not pending:
        return evidence, receipts
    try:
        refreshed = refresh_fn(
            targets=[target for target, _keys, _age in pending],
            config=config,
            base_dir=Path(base_dir),
        )
    except Exception:
        refreshed = {
            "status": "unavailable",
            "reason_codes": ["quote_refresh_failed"],
            "rows": {},
        }
    refreshed = refreshed if isinstance(refreshed, Mapping) else {}
    rows_by_symbol = (
        refreshed.get("rows") if isinstance(refreshed.get("rows"), Mapping) else {}
    )
    market_state_by_symbol = (
        refreshed.get("market_state")
        if isinstance(refreshed.get("market_state"), Mapping)
        else {}
    )
    quote_rights_by_symbol = (
        refreshed.get("quote_rights_by_symbol")
        if isinstance(refreshed.get("quote_rights_by_symbol"), Mapping)
        else {}
    )
    has_symbol_reasons = isinstance(refreshed.get("reason_codes_by_symbol"), Mapping)
    reason_codes_by_symbol = (
        refreshed.get("reason_codes_by_symbol")
        if has_symbol_reasons
        else {}
    )
    refresh_reasons = [
        str(reason) for reason in refreshed.get("reason_codes") or [] if str(reason)
    ]
    for target, keys, age in pending:
        symbol = str(target["symbol"])
        symbol_reasons = (
            [str(reason) for reason in reason_codes_by_symbol.get(symbol) or [] if str(reason)]
            if has_symbol_reasons
            else list(refresh_reasons)
        )
        overlaid = 0
        observations: list[datetime] = []
        for row in rows_by_symbol.get(symbol) or []:
            if not isinstance(row, Mapping):
                continue
            quote_key = _quote_key(
                row.get("symbol") or symbol,
                row.get("option_type"),
                row.get("expiration"),
                row.get("strike"),
                base_dir=base_dir,
            )
            if quote_key not in keys:
                continue
            quotes[quote_key] = dict(row)
            overlaid += 1
            for field in ("snapshot_received_at_utc", "spot_observed_at_utc"):
                value = aware_time(row.get(field))
                if value is not None:
                    observations.append(value)
        if overlaid == 0:
            status = "unavailable"
            reasons = [*symbol_reasons, "quote_refresh_unmatched_contracts"]
        elif overlaid < len(keys):
            status = "partial"
            reasons = [*symbol_reasons, "quote_refresh_partial"]
        else:
            status = "refreshed"
            reasons = list(symbol_reasons)
        refreshed_observed = min(observations) if observations else None
        if overlaid and (
            refreshed_observed is None
            or (now - refreshed_observed).total_seconds() > OPENING_QUOTE_MAX_AGE_SECONDS
        ):
            status = "stale"
            reasons = [*reasons, "quote_refresh_observed_stale"]
        evidence[symbol] = {
            "source": "point_of_use_refresh",
            "status": status,
            "observed_at_utc": (
                refreshed_observed.isoformat() if refreshed_observed else None
            ),
            "refreshed_at_utc": now.isoformat(),
            "sealed_age_seconds": round(age, 3) if age is not None else None,
            "contracts_expected": len(keys),
            "contracts_refreshed": overlaid,
            "reason_codes": sorted(set(reasons)),
        }
        symbol_market_state = market_state_by_symbol.get(symbol)
        symbol_quote_rights = quote_rights_by_symbol.get(symbol)
        unavailable_rights = {
            "quote_rights_status": "unavailable",
            "quote_rights_market": _market_for_symbol(symbol),
            "quote_rights_underlier": "UNKNOWN",
            "quote_rights_option": "UNKNOWN",
            "quote_rights_received_at_utc": None,
        }
        unavailable_state = {
            "market_state_after_snapshot": None,
            "market_state_received_at_utc": None,
        }
        if overlaid:
            receipts[symbol] = {
                **(
                    dict(symbol_market_state)
                    if isinstance(symbol_market_state, Mapping) and symbol_market_state
                    else unavailable_state
                ),
                **(
                    dict(symbol_quote_rights)
                    if isinstance(symbol_quote_rights, Mapping) and symbol_quote_rights
                    else unavailable_rights
                ),
            }
        else:
            has_new_rights = isinstance(symbol_quote_rights, Mapping) and bool(symbol_quote_rights)
            rights_invalidated = (
                "quote_refresh_route_mismatch" in symbol_reasons
                or "quote_refresh_rights_unavailable" in symbol_reasons
                or (
                    has_new_rights
                    and not quote_rights_proven(
                        symbol_quote_rights,
                        market=_market_for_symbol(symbol),
                    )
                )
            )
            if rights_invalidated:
                receipts[symbol] = (
                    dict(symbol_quote_rights)
                    if has_new_rights
                    else unavailable_rights
                )
    return evidence, receipts


def _apply_required_data_row_provenance(
    row: dict[str, Any],
    *,
    position: dict[str, Any],
    quote_key: tuple[str, str, str, str] | None,
    frozen_manifest: dict[str, Any] | None,
    frozen_manifest_sha256: str | None,
    frozen_plan_sha256: str | None,
    requirements_by_lot: dict[str, dict[str, Any]],
    provenance_by_symbol: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    row["input_source"] = position.get("input_source") or "ledger"
    row["input_id"] = position.get("input_id")
    input_time = aware_time(position.get("input_as_of_utc"))
    row["input_as_of_utc"] = input_time.isoformat() if input_time else None
    row["position_economics_sha256"] = position_economics_sha256(position)
    row.setdefault("assessment_mode", "unavailable")
    row.setdefault("current_actionable", False)
    row.setdefault("assessment_as_of_utc", None)
    row["quote_mode"] = "frozen_snapshot"
    row["required_data_snapshot_plan_id"] = str((frozen_manifest or {}).get("plan_id") or "") or None
    row["required_data_snapshot_manifest_sha256"] = frozen_manifest_sha256
    row["close_advice_required_data_plan_sha256"] = frozen_plan_sha256
    lot_id = advice_position_key(position)
    requirement = requirements_by_lot.get(lot_id) or {}
    binding = requirement.get("fetch_binding") if isinstance(requirement.get("fetch_binding"), dict) else {}
    row["required_data_requirement_id"] = str(requirement.get("requirement_id") or "") or None
    row["required_data_binding_id"] = str(binding.get("binding_id") or "") or None
    symbol = quote_key[0] if quote_key and all(quote_key) else ""
    provenance = provenance_by_symbol.get(symbol) or {}
    row["required_data_snapshot_id"] = str(provenance.get("snapshot_id") or "") or None
    row["required_data_receipt_hash"] = str(provenance.get("receipt_hash") or "") or None
    row["required_data_payload_sha256"] = str(provenance.get("payload_sha256") or "") or None
    row["required_data_source_observed_at"] = str(provenance.get("source_observed_at") or "") or None
    row["required_data_expires_at"] = str(provenance.get("expires_at") or "") or None
    coverage = provenance.get("required_data_coverage")
    if isinstance(coverage, Mapping) and coverage.get("status") == "partial":
        from src.application.required_data_coverage import required_data_candidate_coverage

        row["required_data_coverage"] = dict(coverage)
        row.update(required_data_candidate_coverage({**position, "expiration": _position_expiration(position)}, coverage))
    return row


def _unlink_if_present(path: Path | None) -> None:
    if path is None:
        return
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


def _paired_legs_by_group(raw_positions: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for pos in raw_positions:
        if not isinstance(pos, dict):
            continue
        group_id = str(pos.get("strategy_group_id") or "").strip()
        if group_id:
            groups.setdefault(group_id, []).append(pos)
    return groups


def _find_paired_leg(
    pos: Mapping[str, Any],
    groups: Mapping[str, list[dict[str, Any]]],
) -> tuple[str | None, str | None, str | None]:
    group_id = str(pos.get("strategy_group_id") or "").strip()
    if not group_id:
        return None, None, None
    my_key = advice_position_key(dict(pos))
    peers = [item for item in groups.get(group_id, []) if advice_position_key(item) != my_key]
    if not peers:
        return None, None, None
    peer = peers[0]
    peer_symbol = str(peer.get("symbol") or "").strip().upper()
    peer_exp = _position_expiration(peer) or ""
    peer_type = str(peer.get("option_type") or "").strip().upper()[:1]
    peer_strike = peer.get("strike")
    peer_contract = str(
        peer.get("contract_symbol") or f"{peer_symbol} {peer_exp} {peer_type}{peer_strike}"
    ).strip()
    peer_role = str(peer.get("leg_role") or "").strip().lower() or None
    my_type = str(pos.get("option_type") or "").strip().lower()
    peer_opt = str(peer.get("option_type") or "").strip().lower()
    peer_side = str(peer.get("side") or "").strip().lower()
    if peer_role == "long_put" or (my_type == "call" and peer_opt == "put" and peer_side == "long"):
        return peer_contract, "cc_lp", "long_put"
    return peer_contract, "csp_lc", peer_role or "participation_call"


def _attach_quote_greeks(row: dict[str, Any], quote: Mapping[str, Any] | None) -> None:
    if not isinstance(quote, Mapping):
        return
    for field in ("gamma", "theta", "vega", "rho"):
        val = safe_float(quote.get(field) if quote.get(field) is not None else quote.get(f"option_{field}"))
        if val is not None:
            row[field] = val


def _attach_core_position_risk_alerts(
    row: dict[str, Any],
    *,
    pos: Mapping[str, Any],
    quote: Mapping[str, Any] | None,
    lifecycle_state: str,
    as_of_date: date,
    groups: Mapping[str, list[dict[str, Any]]],
    ex_dividends_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    symbol = str(row.get("symbol") or pos.get("symbol") or "").strip().upper()
    market = _market_for_symbol(symbol)
    paired_contract, combo_family, paired_role = _find_paired_leg(pos, groups)
    div_entry = (ex_dividends_by_symbol or {}).get(symbol)
    div_events = div_entry.get("events") if isinstance(div_entry, Mapping) else None
    div_status = str(div_entry.get("status") or "not_checked") if isinstance(div_entry, Mapping) else "not_checked"
    spot_val = row.get("spot")
    if spot_val is None and isinstance(quote, Mapping):
        spot_val = safe_float(quote.get("spot"))
    bid_val = row.get("bid")
    if bid_val is None and isinstance(quote, Mapping):
        bid_val = safe_float(quote.get("bid"))
    ask_val = row.get("ask")
    if ask_val is None and isinstance(quote, Mapping):
        ask_val = safe_float(quote.get("ask"))
    delta_val = row.get("delta")
    if delta_val is None and isinstance(quote, Mapping):
        delta_val = safe_float(quote.get("delta"))
    tick_val = safe_float(quote.get("price_tick")) if isinstance(quote, Mapping) else None
    alerts, highest_sev, _diag = evaluate_position_risk_alerts(
        option_type=row.get("option_type") or pos.get("option_type"),
        side=str(pos.get("side") or "short"),
        lifecycle_state=lifecycle_state,
        dte=row.get("dte"),
        remaining_trading_sessions=row.get("remaining_trading_sessions"),
        market=market,
        currency=row.get("currency") or pos.get("currency"),
        exercise_style="american",
        spot=spot_val,
        strike=row.get("strike") or pos.get("strike"),
        bid=bid_val,
        ask=ask_val,
        delta=delta_val,
        price_tick=tick_val,
        as_of_date=as_of_date,
        expiration=row.get("expiration") or _position_expiration(pos),
        ex_dividend_events=div_events,
        dividend_evidence_status=div_status,
        strategy_group_id=pos.get("strategy_group_id"),
        combo_family=combo_family,
        leg_role=pos.get("leg_role"),
        paired_leg_contract=paired_contract,
        paired_leg_role=paired_role,
    )
    row["risk_alerts_json"] = serialize_position_risk_alerts(alerts)
    row["highest_risk_alert_severity"] = highest_sev
    return row


def run_close_advice(
    *,
    config: dict[str, Any],
    context_path: Path,
    required_data_root: Path,
    output_dir: Path,
    base_dir: Path,
    markets_to_run: list[str] | None = None,
    required_data_snapshot_manifest: Path | None = None,
    required_data_snapshot_run_id: str | None = None,
    close_advice_required_data_plan: Path | None = None,
    account: str | None = None,
    context_override: Mapping[str, Any] | None = None,
    portfolio_context_override: Mapping[str, Any] | None = None,
    roll_quote_refresh_fn: Any = None,
    required_data_snapshot_manifest_sha256: str | None = None,
    now_utc: datetime | None = None,
    ex_dividends_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    advice_cfg_raw = config.get("close_advice") if isinstance(config, dict) else {}
    advice_cfg = advice_cfg_raw if isinstance(advice_cfg_raw, dict) else {}
    output_dir = Path(output_dir).resolve()
    csv_path = output_dir / "close_advice.csv"
    text_path = output_dir / "close_advice.txt"
    quote_mode = "frozen_snapshot"

    stop_profit_enabled = bool(advice_cfg.get("enabled", False))
    core_risk_enabled = bool(advice_cfg.get("core_risk_enabled", True))
    plugin_status = position_advice_plugin_status(config) if stop_profit_enabled else "disabled"
    if plugin_status == "available":
        try:
            require_position_advice_plugin()
        except PositionAdviceUnavailableError:
            plugin_status = "unavailable"
    effective_stop_profit = stop_profit_enabled and plugin_status == "available"

    has_frozen_inputs = required_data_snapshot_manifest is not None and bool(
        str(required_data_snapshot_run_id or "").strip()
    )
    if not stop_profit_enabled and (not core_risk_enabled or not has_frozen_inputs):
        report_manifest = publish_close_advice_report_status(
            output_dir=output_dir,
            status="failed",
            run_id=required_data_snapshot_run_id,
            quote_mode=quote_mode,
            reason="close_advice_disabled",
        )
        _write_csv(csv_path, [])
        atomic_write_text(text_path, "", encoding="utf-8")
        return {
            "enabled": False,
            "status": "disabled",
            "rows": 0,
            "notify_rows": 0,
            "report_manifest": report_manifest,
            "csv": str(csv_path),
            "text": str(text_path),
            "notification_text": "",
        }

    if stop_profit_enabled and not effective_stop_profit and (not core_risk_enabled or not has_frozen_inputs):
        report_manifest = publish_close_advice_report_status(
            output_dir=output_dir, status="failed", run_id=required_data_snapshot_run_id,
            quote_mode=quote_mode, reason="position_advice_plugin_unavailable",
        )
        _write_csv(csv_path, [])
        atomic_write_text(text_path, "", encoding="utf-8")
        return {"enabled": True, "status": "unavailable", "reason": "position_advice_plugin_unavailable",
                "rows": 0, "notify_rows": 0, "report_manifest": report_manifest,
                "csv": str(csv_path), "text": str(text_path), "notification_text": ""}

    decision_now = now_utc or datetime.now(timezone.utc)
    if decision_now.tzinfo is None:
        raise ValueError("position advice decision time must be timezone-aware")
    publish_close_advice_report_status(
        output_dir=output_dir,
        status="pending",
        run_id=required_data_snapshot_run_id,
        quote_mode=quote_mode,
    )
    frozen_manifest_path = (
        Path(required_data_snapshot_manifest).resolve() if required_data_snapshot_manifest is not None else None
    )
    frozen_plan: dict[str, Any] | None = None
    frozen_plan_path: Path | None = None
    frozen_manifest_payload: dict[str, Any] | None = None
    projection_scope = FrozenProjectionReadScope()
    frozen_required_data_batch: FrozenRequiredDataBatch | None = None
    frozen_manifest_sha256: str | None = None
    frozen_plan_sha256: str | None = None
    try:
        run_id = str(required_data_snapshot_run_id or "").strip()
        if not run_id or frozen_manifest_path is None:
            raise RequiredDataSnapshotError("frozen Close Advice run identity is unavailable")
        frozen_required_data_batch = resolve_frozen_required_data_csv_bytes_batch(
            projection_scope=projection_scope,
            manifest_path=frozen_manifest_path,
            expected_run_id=run_id,
            required_data_root=Path(required_data_root),
        )
        frozen_manifest_payload = frozen_required_data_batch.manifest
        frozen_manifest_bytes = frozen_required_data_batch.manifest_bytes
        frozen_manifest_sha256 = sha256_bytes(frozen_manifest_bytes)
        expected_manifest_sha256 = str(required_data_snapshot_manifest_sha256 or "").strip().lower()
        if expected_manifest_sha256 and expected_manifest_sha256 != frozen_manifest_sha256:
            raise RequiredDataSnapshotError("required-data snapshot manifest generation mismatch")
        bound_plan = resolve_bound_close_advice_required_data_plan_snapshot(
            manifest_path=frozen_manifest_path,
            manifest=frozen_manifest_payload,
            expected_run_id=run_id,
            expected_plan_path=close_advice_required_data_plan,
        )
        if bound_plan is None:
            raise CloseAdviceRequiredDataPlanError("close-advice required-data plan is unavailable")
        frozen_plan, frozen_plan_path, frozen_plan_bytes = bound_plan
        selected_source = resolve_market_data_provider_name(config)
        if frozen_plan.get("market_data_provider", "opend") != selected_source:
            raise CloseAdviceRequiredDataPlanError("close-advice market-data provider changed")
        frozen_plan_sha256 = sha256_bytes(frozen_plan_bytes)
        market_dates = {
            market: date.fromisoformat(frozen_plan["as_of_market_dates"][market]) for market in ("US", "HK")
        }
    except (
        OSError,
        ValueError,
        FrozenRequiredDataUnavailable,
        RequiredDataSnapshotError,
        CloseAdviceRequiredDataPlanError,
    ) as exc:
        return _snapshot_integrity_failure_result(
            output_dir=output_dir,
            run_id=required_data_snapshot_run_id,
            reason="required_data_snapshot_integrity_failed",
            evidence={
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
    business_date = market_dates["HK"]  # Legacy report metadata; per-lot dates govern decisions.
    ctx = _validate_context(dict(context_override)) if context_override is not None else _load_context(context_path)
    account_norm = normalize_account(account) or normalize_account(
        ((ctx.get("filters") or {}) if isinstance(ctx, dict) else {}).get("account")
    )
    raw_positions_all = ctx.get("open_positions_min") if isinstance(ctx, dict) else []
    raw_positions_all = raw_positions_all if isinstance(raw_positions_all, list) else []
    position_groups = _paired_legs_by_group(
        [pos for pos in raw_positions_all if isinstance(pos, dict)]
    )
    positions = _filter_positions_by_markets(raw_positions_all, markets_to_run)
    positions = [pos for pos in positions if isinstance(pos, dict) and _is_supported_short_option(pos)]
    if len({pos.get("input_source") or "ledger" for pos in positions}) > 1:
        raise ValueError("manual and ledger position modes are exclusive per account")
    seen_lots: set[tuple[str, str]] = set()
    for pos in positions:
        account_key = normalize_account(pos.get("account"))
        if not account_norm or account_key != account_norm:
            raise ValueError("close_advice position context account mismatch")
        if pos.get("input_source") == "user_provided" and (pos.get("lot_id") or pos.get("record_id")):
            raise ValueError("manual advice must not contain ledger lot identity")
        lot_id = advice_position_key(pos)
        if not lot_id:
            raise ValueError("close_advice position context identity missing")
        key = (account_key, lot_id)
        if key in seen_lots:
            raise ValueError("close_advice position context has duplicate account/position identity")
        seen_lots.add(key)
    position_entries = [
        (
            pos,
            *_position_lifecycle(
                pos, business_date=market_dates.get(_market_for_symbol(pos.get("symbol")), business_date)
            ),
        )
        for pos in positions
        if isinstance(pos, dict)
    ]
    coverage_positions = [
        pos for pos, lifecycle_state, _dte in position_entries if lifecycle_state in {"active", "unknown"}
    ]
    quote_positions = [pos for pos, lifecycle_state, _dte in position_entries if lifecycle_state == "active"]
    frozen_requirements_by_lot, requirement_reasons, account_status = account_requirement_index(
        payload=frozen_plan, account=account_norm or "",
    )
    frozen_plan_reasons, symbols_to_validate = _frozen_position_plan_reasons(
        positions=quote_positions,
        requirements=frozen_requirements_by_lot,
        requirement_reasons=requirement_reasons,
        account_status=account_status,
        base_dir=Path(base_dir),
    )
    expiry_day_symbols: set[str] = set()
    batch_symbols = (
        set((frozen_required_data_batch.manifest.get("symbols") or {}).keys())
        if frozen_required_data_batch is not None
        and isinstance(frozen_required_data_batch.manifest.get("symbols"), Mapping)
        else set()
    )
    for pos, lifecycle_state, _dte in position_entries:
        if lifecycle_state == "expiry_day":
            sym = _norm_symbol(pos.get("symbol"), base_dir=Path(base_dir))
            if sym and sym in batch_symbols and sym not in symbols_to_validate:
                expiry_day_symbols.add(sym)
    symbols_with_expiry = sorted(set(symbols_to_validate) | expiry_day_symbols)
    try:
        assert frozen_manifest_path is not None
        assert frozen_required_data_batch is not None
        (
            frozen_provenance,
            frozen_symbol_unavailable,
            frozen_csv_bytes_by_symbol,
        ) = _validate_frozen_symbols(
            batch=frozen_required_data_batch,
            symbols=symbols_with_expiry,
            expected_manifest_sha256=str(frozen_manifest_sha256),
            expected_source=selected_source,
        )
        quotes = _load_frozen_required_data_quotes(
            csv_bytes_by_symbol=frozen_csv_bytes_by_symbol,
            base_dir=Path(base_dir),
            provenance_by_symbol=frozen_provenance,
        )
        quote_keys_by_symbol: dict[str, list[tuple[str, str, str, str]]] = {}
        for quote_key in quotes:
            quote_keys_by_symbol.setdefault(quote_key[0], []).append(quote_key)
        roll_quote_evidence, roll_quote_receipts = _roll_quote_refresh(
            refresh_fn=roll_quote_refresh_fn,
            quotes=quotes,
            quote_keys_by_symbol=quote_keys_by_symbol,
            positions=quote_positions,
            requirements=frozen_requirements_by_lot,
            provenance=frozen_provenance,
            market_dates=market_dates,
            config=config,
            base_dir=Path(base_dir),
            now=decision_now,
        )
    except RequiredDataSnapshotError as exc:
        return _snapshot_integrity_failure_result(
            output_dir=output_dir,
            run_id=required_data_snapshot_run_id,
            reason="required_data_snapshot_integrity_failed",
            evidence={
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
    # Refresh can receive evidence after the runner started. Validate close and
    # roll advice against the same post-refresh time; explicit replay clocks stay fixed.
    if now_utc is None:
        decision_now = datetime.now(timezone.utc)
    quotes_by_symbol = {
        symbol: [quotes[key] for key in keys] for symbol, keys in quote_keys_by_symbol.items()
    }
    for position in quote_positions:
        key = _quote_key(
            position.get("symbol"),
            position.get("option_type"),
            _position_expiration(position),
            position.get("strike"),
            base_dir=Path(base_dir),
        )
        position_key = advice_position_key(position)
        if all(key) and position_key not in frozen_plan_reasons and key[0] in frozen_symbol_unavailable:
            frozen_plan_reasons[position_key] = frozen_symbol_unavailable[key[0]]
    covered_keys = set(quotes)
    expirations_by_symbol: dict[str, set[str]] = {}
    for symbol, _option_type, expiration, _strike in covered_keys:
        expirations_by_symbol.setdefault(symbol, set()).add(expiration)
    quote_freshness_by_symbol = {
        symbol: {
            "ok": True,
            "authority": "required_data_snapshot_manifest",
            **dict(provenance),
        }
        for symbol, provenance in frozen_provenance.items()
    }
    coverage_reasons, coverage_details = _classify_required_data_coverage(
        coverage_positions,
        covered_keys,
        expirations_by_symbol,
        base_dir=Path(base_dir),
    )
    issue_reasons = dict(coverage_reasons)
    for position in quote_positions:
        reason = frozen_plan_reasons.get(advice_position_key(position))
        if reason:
            key = _quote_key(position.get("symbol"), position.get("option_type"),
                             _position_expiration(position), position.get("strike"), base_dir=Path(base_dir))
            issue_reasons[key] = reason
    issue_details = coverage_details

    rows: list[dict[str, Any]] = []
    evaluation_status_counts: dict[str, int] = {}
    for pos0, lifecycle_state, _lifecycle_dte in position_entries:
        exp = _position_expiration(pos0)
        market = _market_for_symbol(pos0.get("symbol"))
        as_of_market_day = market_dates.get(market, business_date)
        key = _quote_key(pos0.get("symbol"), pos0.get("option_type"), exp, pos0.get("strike"), base_dir=Path(base_dir))
        if lifecycle_state != "active":
            expiry_quote = quotes.get(key) if lifecycle_state == "expiry_day" else None
            inp, _quote_flags = _position_to_input(
                pos0,
                expiry_quote,
                business_date=as_of_market_day,
            )
            row = _lifecycle_not_evaluable_row(
                inp=inp,
                pos=pos0,
                config=config,
                lifecycle_state=lifecycle_state,
            )
            if lifecycle_state == "expiry_day" and isinstance(expiry_quote, Mapping):
                row["bid"] = safe_float(expiry_quote.get("bid"))
                row["ask"] = safe_float(expiry_quote.get("ask"))
                if row["bid"] is not None and row["ask"] is not None:
                    row["close_mid"] = round((row["bid"] + row["ask"]) / 2.0, 6)
                row["delta"] = safe_float(expiry_quote.get("delta"))
                _attach_quote_greeks(row, expiry_quote)
            row = _apply_required_data_row_provenance(
                row,
                position=pos0,
                quote_key=key,
                frozen_manifest=frozen_manifest_payload,
                frozen_manifest_sha256=frozen_manifest_sha256,
                frozen_plan_sha256=frozen_plan_sha256,
                requirements_by_lot=frozen_requirements_by_lot,
                provenance_by_symbol=frozen_provenance,
            )
            row["market_data_provider"] = frozen_plan.get("market_data_provider", "opend")
            row = _attach_core_position_risk_alerts(
                row,
                pos=pos0,
                quote=expiry_quote,
                lifecycle_state=lifecycle_state,
                as_of_date=as_of_market_day,
                groups=position_groups,
                ex_dividends_by_symbol=ex_dividends_by_symbol,
            )
            status = str(row.get("evaluation_status") or "unknown").strip().lower() or "unknown"
            evaluation_status_counts[status] = evaluation_status_counts.get(status, 0) + 1
            rows.append(row)
            continue

        quote = quotes.get(key)
        lot_id = advice_position_key(pos0)
        calendar_evidence, snapshot_aligned = _close_advice_calendar_evidence(
            requirement=frozen_requirements_by_lot.get(lot_id),
            quote=quote,
            market=market,
            market_date=as_of_market_day,
            expiration=exp,
        )
        inp, quote_flags = _position_to_input(
            pos0,
            quote,
            business_date=as_of_market_day,
            calendar_evidence=calendar_evidence,
            policy_version=advice_cfg.get("policy_version", DEFAULT_CLOSE_POLICY),
        )
        if effective_stop_profit:
            row = _evaluate_position_close_advice(
                inp=inp,
                pos=pos0,
                quote=quote,
            )
        else:
            row = _lifecycle_not_evaluable_row(
                inp=inp,
                pos=pos0,
                config=config,
                lifecycle_state="unknown",
            )
            row["position_lifecycle_state"] = lifecycle_state
            row["bid"] = safe_float(quote.get("bid")) if isinstance(quote, Mapping) else None
            row["ask"] = safe_float(quote.get("ask")) if isinstance(quote, Mapping) else None
            if row["bid"] is not None and row["ask"] is not None:
                row["close_mid"] = round((row["bid"] + row["ask"]) / 2.0, 6)
            row["delta"] = safe_float(quote.get("delta")) if isinstance(quote, Mapping) else None
            row["recommendation_state"] = RECOMMENDATION_NOT_EVALUABLE
            row["decision_basis"] = (
                "position_advice_plugin_unavailable"
                if stop_profit_enabled
                else "close_advice_disabled"
            )
            row["decision_evidence_status"] = DECISION_EVIDENCE_NOT_EVALUABLE
            row["reason"] = (
                "未安装可选止盈插件，仅运行核心持仓风险监测"
                if stop_profit_enabled
                else "未开启止盈建议，仅运行核心持仓风险监测"
            )
            row["data_quality_flags"] = (
                "position_advice_plugin_unavailable"
                if stop_profit_enabled
                else "close_advice_disabled"
            )
        _attach_quote_greeks(row, quote)
        observation, observation_flags = current_position_advice_evidence(
            position=pos0, quote=quote,
            requirement={
                **(frozen_requirements_by_lot.get(lot_id) or {}),
                **(roll_quote_receipts.get(key[0]) or {}),
            },
            market=market, now_utc=decision_now,
        )
        closing_snapshot = observation.pop("closing_snapshot", False)
        row.update(observation)
        row["market_data_provider"] = frozen_plan.get("market_data_provider", "opend")
        if observation_flags:
            row = _mark_not_evaluable(
                row, evaluation_status="not_evaluable", quote_status="not_evaluable",
                reason="当前行情的时效、连续交易状态或实时权限证据不足：" + ";".join(observation_flags),
            )
            row = _with_extra_flags(row, observation_flags)
        row["position_lifecycle_state"] = lifecycle_state
        row.update(calendar_evidence)
        row = _apply_required_data_row_provenance(
            row,
            position=pos0,
            quote_key=key,
            frozen_manifest=frozen_manifest_payload,
            frozen_manifest_sha256=frozen_manifest_sha256,
            frozen_plan_sha256=frozen_plan_sha256,
            requirements_by_lot=frozen_requirements_by_lot,
            provenance_by_symbol=frozen_provenance,
        )
        row = _with_extra_flags(row, quote_flags)
        if not snapshot_aligned:
            row = _mark_not_evaluable(
                row,
                evaluation_status="not_evaluable",
                quote_status="not_evaluable",
                reason="当前缺少同次封存且市场日期一致的行情与日历证据",
            )
        issue_reason = str(frozen_plan_reasons.get(lot_id) or coverage_reasons.get(key) or "").strip()
        row = _with_extra_flags(row, _quote_observability_flags(key, quote, {key: issue_reason}))
        if (closing_snapshot and snapshot_aligned and not issue_reason
                and row.get("input_source") == "ledger" and row.get("v4_risk_level")
                and calendar_evidence.get("trading_calendar_status") == "ok"):
            days = json.loads(calendar_evidence["trading_calendar_dates"])
            if len(days) > 1 and days[0] == as_of_market_day.isoformat():
                row["closing_baseline_for"] = days[1]
        if issue_reason.startswith("required_data_") or issue_reason == "close_advice_plan_unavailable":
            row = _mark_not_evaluable(
                row,
                evaluation_status="coverage_missing",
                quote_status="coverage_missing",
                reason="持仓对应合约未完成行情覆盖，当前无法评估平仓建议",
            )
        elif issue_reason:
            row = _mark_not_evaluable(
                row,
                evaluation_status="quote_unusable",
                quote_status="quote_unusable",
                reason="持仓对应合约已定位，但当前未取得可用价格，暂无法评估平仓建议",
            )
        elif str(row.get("recommendation_state") or "").strip().lower() == RECOMMENDATION_NOT_EVALUABLE:
            row["evaluation_status"] = "not_evaluable"
            row["quote_status"] = "not_evaluable"
        else:
            row["evaluation_status"] = "priced"
            row["quote_status"] = "priced"
        requirement = {
            **(frozen_requirements_by_lot.get(lot_id) or {}),
            **(roll_quote_receipts.get(key[0]) or {}),
        }
        if requirement.get("roll_scope") and effective_stop_profit:
            roll = evaluate_frozen_position_roll(
                position=pos0, positions_context=ctx, portfolio_context=portfolio_context_override,
                requirement=requirement,
                quotes=quotes_by_symbol.get(key[0], []),
                provenance=frozen_provenance.get(key[0], {}), config=config, now=decision_now,
                unavailable_reason=frozen_plan_reasons.get(advice_position_key(pos0)),
                quote_evidence=roll_quote_evidence.get(key[0]),
            )
            row["roll_advice"] = json.dumps(roll, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        row = _attach_core_position_risk_alerts(
            row,
            pos=pos0,
            quote=quote,
            lifecycle_state=lifecycle_state,
            as_of_date=as_of_market_day,
            groups=position_groups,
            ex_dividends_by_symbol=ex_dividends_by_symbol,
        )
        status = str(row.get("evaluation_status") or "unknown").strip().lower() or "unknown"
        evaluation_status_counts[status] = evaluation_status_counts.get(status, 0) + 1
        rows.append(row)

    for row in rows:
        row["current_actionable"] = bool(
            row.get("current_actionable") and row.get("evaluation_status") == "priced"
            and row.get("decision_evidence_status") == "complete"
            and row.get("recommendation_state") in {"close", "hold"}
        )
        if not row["current_actionable"]:
            row["assessment_mode"] = "unavailable"
    rows = sort_advice_rows(rows)
    max_items_raw = safe_int(advice_cfg.get("max_items_per_account"))
    max_items = 5 if max_items_raw is None else max_items_raw
    text = render_markdown(
        rows,
        max_items=max_items,
    )
    selected_notify_rows = select_close_advice_notification_rows(
        rows,
        max_items_per_account=max_items,
    )
    flag_counts: dict[str, int] = {}
    recommendation_counts: dict[str, int] = {}
    quote_issue_rows = 0
    evaluation_gap_rows = 0
    for row in rows:
        if str(row.get("evaluation_status") or "").strip().lower() == "priced":
            recommendation = str(row.get("recommendation_state") or "").strip().lower() or "unknown"
            recommendation_counts[recommendation] = recommendation_counts.get(recommendation, 0) + 1
        else:
            evaluation_gap_rows += 1
        flags = [x for x in str(row.get("data_quality_flags") or "").split(";") if x]
        if any(flag in QUOTE_ISSUE_FLAGS for flag in flags):
            quote_issue_rows += 1
        for flag in flags:
            flag_counts[flag] = flag_counts.get(flag, 0) + 1

    attempt_csv_path: Path | None = None
    attempt_text_path: Path | None = None
    write_csv_path = csv_path
    write_text_path = text_path
    attempt_id = uuid4().hex
    attempt_csv_path = output_dir / f".close_advice.{attempt_id}.csv.tmp"
    attempt_text_path = output_dir / f".close_advice.{attempt_id}.txt.tmp"
    write_csv_path = attempt_csv_path
    write_text_path = attempt_text_path

    _write_csv(write_csv_path, rows)
    atomic_write_text(write_text_path, text, encoding="utf-8")
    try:
        assert frozen_manifest_path is not None
        revalidated_batch = resolve_frozen_required_data_csv_bytes_batch(
            projection_scope=projection_scope,
            manifest_path=frozen_manifest_path,
            expected_run_id=str(required_data_snapshot_run_id or ""),
            required_data_root=Path(required_data_root),
        )
        manifest_now = revalidated_batch.manifest
        manifest_bytes_now = revalidated_batch.manifest_bytes
        manifest_hash_now = sha256_bytes(manifest_bytes_now)
        if manifest_hash_now != frozen_manifest_sha256:
            raise RequiredDataSnapshotError("required-data snapshot manifest changed during Close Advice")
        plan_now = resolve_bound_close_advice_required_data_plan_snapshot(
            manifest_path=frozen_manifest_path,
            manifest=manifest_now,
            expected_run_id=str(required_data_snapshot_run_id or ""),
            expected_plan_path=frozen_plan_path,
        )
        if plan_now is None:
            raise CloseAdviceRequiredDataPlanError("close-advice required-data plan binding changed")
        plan_payload_now, _plan_path_now, plan_bytes_now = plan_now
        if (
            str(plan_payload_now.get("content_sha256") or "") != str(frozen_plan.get("content_sha256") or "")
            or sha256_bytes(plan_bytes_now) != frozen_plan_sha256
        ):
            raise CloseAdviceRequiredDataPlanError("close-advice required-data plan changed during evaluation")
        (
            _revalidated,
            unavailable_now,
            _revalidated_csv_bytes,
        ) = _validate_frozen_symbols(
            batch=revalidated_batch,
            symbols=symbols_to_validate,
            expected_manifest_sha256=str(frozen_manifest_sha256),
            expected_source=selected_source,
        )
        if unavailable_now != frozen_symbol_unavailable:
            raise RequiredDataSnapshotError("required-data symbol authority changed during Close Advice")
        assert attempt_csv_path is not None
        assert attempt_text_path is not None
        os.replace(attempt_csv_path, csv_path)
        os.replace(attempt_text_path, text_path)
    except (
        OSError,
        FrozenRequiredDataUnavailable,
        RequiredDataSnapshotError,
        CloseAdviceRequiredDataPlanError,
    ) as exc:
        _unlink_if_present(attempt_csv_path)
        _unlink_if_present(attempt_text_path)
        return _snapshot_integrity_failure_result(
            output_dir=output_dir,
            run_id=required_data_snapshot_run_id,
            reason="required_data_snapshot_integrity_failed",
            evidence={
                "error_type": type(exc).__name__,
                "message": str(exc),
            },
        )
    report_manifest = publish_close_advice_report_manifest(
        csv_path=csv_path,
        text_path=text_path,
        context_path=context_path,
        context=ctx,
        rows=rows,
        markets_to_run=markets_to_run,
        run_id=required_data_snapshot_run_id,
        quote_mode=quote_mode,
        required_data_snapshot_manifest_sha256=(frozen_manifest_sha256),
        close_advice_required_data_plan_sha256=(frozen_plan_sha256),
        core_risk_only=(not effective_stop_profit),
    )
    quote_issue_samples = _build_quote_issue_samples(
        coverage_positions,
        issue_reasons,
        issue_details,
        base_dir=Path(base_dir),
    )
    coverage_summary = {
        "covered_contracts": len(covered_keys),
        "positions_missing_expiration": sum(
            1 for reason in coverage_reasons.values() if reason == "required_data_missing_expiration"
        ),
        "positions_missing_contract": sum(
            1 for reason in coverage_reasons.values() if reason == "required_data_missing_contract"
        ),
        "expiration_near_miss_count": sum(
            1
            for detail in coverage_details.values()
            if isinstance(detail, dict) and isinstance(detail.get("expiration_near_miss"), dict)
        ),
        "coverage_fetch_attempted_symbols": 0,
        "coverage_fetch_errors": 0,
    }
    frozen_requirements_validated = 0
    frozen_binding_ids: set[str] = set()
    for requirement in frozen_requirements_by_lot.values():
        binding = requirement.get("fetch_binding") if isinstance(requirement.get("fetch_binding"), dict) else {}
        binding_id = str(binding.get("binding_id") or "").strip()
        if binding_id:
            frozen_binding_ids.add(binding_id)
    for position in quote_positions:
        lot_id = advice_position_key(position)
        requirement = frozen_requirements_by_lot.get(lot_id)
        key = _quote_key(
            position.get("symbol"),
            position.get("option_type"),
            _position_expiration(position),
            position.get("strike"),
            base_dir=Path(base_dir),
        )
        if (
            requirement is not None
            and lot_id not in frozen_plan_reasons
            and str(requirement.get("planning_status") or "") == "ready"
            and all(key)
            and key in covered_keys
            and key[0] in frozen_provenance
        ):
            frozen_requirements_validated += 1

    return {
        "enabled": True,
        "status": ("degraded" if evaluation_gap_rows > 0 else "ok"),
        "snapshot_authority": "valid",
        "quote_mode": quote_mode,
        "rows": len(rows),
        "evaluable_rows": sum(1 for row in rows if str(row.get("evaluation_status") or "").strip().lower() == "priced"),
        "evaluation_gap_rows": evaluation_gap_rows,
        "notify_rows": len(selected_notify_rows),
        "risk_alert_rows": len(select_position_risk_alert_rows(rows, min_severity="red")),
        "recommendation_counts": recommendation_counts,
        "evaluation_status_counts": evaluation_status_counts,
        "flag_counts": flag_counts,
        "quote_issue_rows": quote_issue_rows,
        "quote_issue_samples": quote_issue_samples,
        "coverage_summary": coverage_summary,
        "quote_fetch_diagnostics": {
            "attempted": 0,
            "coverage_missing": len(coverage_reasons),
            "coverage_fetch_attempted_symbols": 0,
            "network_fetch_attempts": 0,
            "required_data_write_attempts": 0,
            "position_requirements_total": len(quote_positions),
            "position_requirements_planned": len(frozen_requirements_by_lot),
            "position_requirements_validated": frozen_requirements_validated,
            "position_requirements_missing": max(
                0,
                len(quote_positions) - frozen_requirements_validated,
            ),
            "binding_ids": sorted(frozen_binding_ids),
        },
        "quote_freshness": {
            "enforced": True,
            "authority": "required_data_snapshot_manifest",
            "max_age_sec": None,
            "symbols": quote_freshness_by_symbol,
        },
        "required_data_snapshot_manifest_sha256": (frozen_manifest_sha256),
        "close_advice_required_data_plan_sha256": frozen_plan_sha256,
        "business_date": business_date.isoformat(),
        "as_of_market_dates": {market: day.isoformat() for market, day in market_dates.items()},
        "report_manifest": report_manifest,
        "csv": str(csv_path),
        "text": str(text_path),
        "notification_text": text,
    }
