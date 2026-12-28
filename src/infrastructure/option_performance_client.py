"""Transport for the explicitly enabled loopback performance query service."""

from __future__ import annotations

import ipaddress
from http.client import HTTPException
import json
import math
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from src.application.performance.query_contracts import PerformanceQueryError, is_v5_opening_cohort_payload

API_VERSION = "option_performance.api.v1"
QUERY_PATH = "/api/v1/option-performance/query"
MAX_REQUEST_BYTES = 64 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CLIENT_TIMEOUT_SECONDS = 10
ERROR_STATUS = {"INPUT_ERROR": 400, "AUTH_ERROR": 401, "SCOPE_ERROR": 403, "READ_ERROR": 503, "INTERNAL_ERROR": 500}


def decode_protocol_json(raw: bytes):
    def object_pairs(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate JSON field")
        return value

    def invalid_constant(value):
        raise ValueError("nonfinite JSON value")

    def finite_float(raw_value):
        value = float(raw_value)
        if not math.isfinite(value):
            raise ValueError("nonfinite JSON value")
        return value

    return json.loads(raw, parse_constant=invalid_constant, parse_float=finite_float, object_pairs_hook=object_pairs)


def validate_service_origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        loopback = host == "localhost" or (host is not None and ipaddress.ip_address(host).is_loopback)
        if (
            parts.scheme != "http"
            or not loopback
            or parts.username is not None
            or parts.password is not None
            or parts.path
            or parts.query
            or parts.fragment
            or not parts.port
            or "?" in url
            or "#" in url
        ):
            raise ValueError
    except ValueError as exc:
        raise PerformanceQueryError(
            "INPUT_ERROR", "Performance service URL must be an http loopback origin with a port."
        ) from exc
    return url


def validate_service_token(token: str) -> None:
    if not token or any(ord(char) < 33 or ord(char) > 126 for char in token):
        raise PerformanceQueryError("INPUT_ERROR", "OM_PERFORMANCE_SERVICE_TOKEN must be a nonempty printable bearer token.")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_V5_QUALITY_STATUSES = frozenset({"observed", "estimated", "incomplete", "not_applicable"})
_V5_LIFECYCLE_STATUSES = frozenset({"empty", "open", "partial", "completed"})
_V5_COVERAGE_CUTOFF_STATUSES = frozenset(
    {
        "no_events_in_scope",
        "observation_after_latest_event",
        "account_event_dates_divergent",
        "unproven_from_events_only",
    }
)
_V5_CASHFLOW_KEYS = (
    "opening_gross_cashflow",
    "opening_fees",
    "opening_net_cashflow",
    "subsequent_gross_cashflow",
    "subsequent_fees",
    "subsequent_net_cashflow",
    "cumulative_net_cashflow",
)
_V5_LIFECYCLE_INT_KEYS = (
    "opened_lots",
    "opened_contracts",
    "terminated_contracts",
    "remaining_contracts",
    "closed_contracts",
    "expired_contracts",
    "assigned_contracts",
    "exercised_contracts",
)


def _is_nonbool_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_iso_date_str(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    parts = value.split("-")
    return len(parts) == 3 and all(p.isdigit() for p in parts) and len(parts[0]) == 4 and len(parts[1]) == 2 and len(parts[2]) == 2


_V5_ROW_STATES = frozenset({"open", "terminated", "unresolved_after_expiry"})
_V5_CAPITAL_NUMERIC_KEYS = (
    "capital_days",
    "realized_capital_days",
    "remaining_capital_days",
    "cohort_statistic_days",
    "average_occupied_capital",
    "avg_holding_days",
    "realized_statistic_days",
    "realized_average_occupied_capital",
    "realized_return",
    "realized_annualized_return",
    "final_statistic_days",
    "final_average_occupied_capital",
    "final_return",
    "final_annualized_return",
)
_V5_PNL_QUALITY_NUMERIC_KEYS = (
    "win_rate",
    "avg_win_per_contract",
    "avg_loss_per_contract",
    "payoff_ratio",
    "expectancy_per_contract",
    "profit_factor",
    "max_loss_per_contract",
)


def _validate_v5_money_cell(cell: object, *, require_currency: bool = False) -> None:
    if not isinstance(cell, dict):
        raise ValueError
    if require_currency and cell.get("currency") != "CNY":
        raise ValueError
    status = cell.get("status")
    if status not in _V5_QUALITY_STATUSES:
        raise ValueError
    if "amount" not in cell:
        raise ValueError
    amount = cell["amount"]
    if status in {"observed", "estimated"}:
        if not _is_nonbool_number(amount):
            raise ValueError
    elif amount is not None and not _is_nonbool_number(amount):
        raise ValueError
    if "missing" not in cell:
        raise ValueError
    missing = cell["missing"]
    if not isinstance(missing, list) or any(not isinstance(item, str) for item in missing):
        raise ValueError
    if status == "incomplete" and (amount is not None or not missing):
        raise ValueError


def _validate_v5_money_block(block: object, *, require_nonempty: bool = False) -> None:
    if not isinstance(block, dict):
        raise ValueError
    by_ccy = block.get("by_currency")
    if not isinstance(by_ccy, dict):
        raise ValueError
    if require_nonempty and not by_ccy:
        raise ValueError
    for ccy, cell in by_ccy.items():
        if not isinstance(ccy, str) or not ccy:
            raise ValueError
        _validate_v5_money_cell(cell, require_currency=False)
    _validate_v5_money_cell(block.get("cny_total"), require_currency=True)


def _validate_v5_pnl_quality_bucket(bucket: object, *, require_currency: bool = False) -> None:
    if not isinstance(bucket, dict):
        raise ValueError
    if require_currency and bucket.get("currency") != "CNY":
        raise ValueError
    if bucket.get("status") not in _V5_QUALITY_STATUSES:
        raise ValueError
    if "missing" not in bucket or not isinstance(bucket["missing"], list) or any(
        not isinstance(item, str) for item in bucket["missing"]
    ):
        raise ValueError
    if any(
        type(bucket.get(k)) is not int or bucket[k] < 0
        for k in ("winning_contracts", "losing_contracts", "breakeven_contracts", "eligible_contracts")
    ):
        raise ValueError
    for k in _V5_PNL_QUALITY_NUMERIC_KEYS:
        if k not in bucket:
            raise ValueError
        val = bucket[k]
        if val is not None and not _is_nonbool_number(val):
            raise ValueError
    if bucket["eligible_contracts"] > 0 and bucket["status"] == "observed" and not _is_nonbool_number(bucket["win_rate"]):
        raise ValueError


def _validate_v5_capital_bucket(bucket: object, *, require_currency: bool = False) -> None:
    if not isinstance(bucket, dict):
        raise ValueError
    if require_currency and bucket.get("currency") != "CNY":
        raise ValueError
    for status_key in ("status", "realized_status", "final_status"):
        if bucket.get(status_key) not in _V5_QUALITY_STATUSES:
            raise ValueError
    if "missing" not in bucket or not isinstance(bucket["missing"], list) or any(
        not isinstance(item, str) for item in bucket["missing"]
    ):
        raise ValueError
    for k in _V5_CAPITAL_NUMERIC_KEYS:
        if k not in bucket:
            raise ValueError
        val = bucket[k]
        if val is not None and not _is_nonbool_number(val):
            raise ValueError
    if bucket["status"] == "observed":
        if not _is_nonbool_number(bucket["capital_days"]) or not _is_nonbool_number(bucket["average_occupied_capital"]):
            raise ValueError
    if bucket["realized_status"] == "observed":
        if not _is_nonbool_number(bucket["realized_return"]) or not _is_nonbool_number(bucket["realized_annualized_return"]):
            raise ValueError
    if bucket["final_status"] == "observed":
        if not _is_nonbool_number(bucket["final_return"]) or not _is_nonbool_number(bucket["final_annualized_return"]):
            raise ValueError


_V5_ROW_RESEARCH_KEYS = (
    "recommendation_id",
    "policy_version",
    "policy_hash",
    "opening_dte",
    "opening_delta",
    "opening_iv",
    "opening_rv",
    "opening_iv_minus_rv",
    "opening_spread_ratio",
    "attribution_status",
)


def _validate_v5_row(row: object, *, allowed_accounts: frozenset[str]) -> None:
    if not isinstance(row, dict):
        raise ValueError
    for str_key in (
        "fact_id",
        "open_lot_id",
        "open_event_id",
        "account",
        "broker",
        "symbol",
        "currency",
        "leg_type",
        "strategy",
        "expiration_ymd",
    ):
        val = row.get(str_key)
        if not isinstance(val, str) or not val:
            raise ValueError
    if row["account"] not in allowed_accounts:
        raise ValueError
    if type(row.get("contracts")) is not int or row["contracts"] <= 0:
        raise ValueError
    if type(row.get("opened_at_ms")) is not int:
        raise ValueError
    if "terminal_at_ms" not in row or (row["terminal_at_ms"] is not None and type(row["terminal_at_ms"]) is not int):
        raise ValueError
    for nullable_str_key in ("terminal_event_id", "strategy_group_id", "source_stock_lot_id", "terminal_kind"):
        if nullable_str_key not in row or (row[nullable_str_key] is not None and not isinstance(row[nullable_str_key], str)):
            raise ValueError
    for req_num_key in ("strike", "multiplier"):
        if not _is_nonbool_number(row.get(req_num_key)):
            raise ValueError
    if row.get("state") not in _V5_ROW_STATES:
        raise ValueError
    if row.get("status") not in _V5_QUALITY_STATUSES:
        raise ValueError
    if "missing" not in row or not isinstance(row["missing"], list) or any(
        not isinstance(item, str) for item in row["missing"]
    ):
        raise ValueError
    for cash_key in (
        "opening_gross_cashflow",
        "opening_fees",
        "opening_net_cashflow",
        "subsequent_gross_cashflow",
        "subsequent_fees",
        "subsequent_net_cashflow",
        "cumulative_net_cashflow",
        "occupied_capital",
        "holding_days",
        "capital_days",
    ):
        if cash_key not in row:
            raise ValueError
        val = row[cash_key]
        if val is not None and not _is_nonbool_number(val):
            raise ValueError
    for research_key in _V5_ROW_RESEARCH_KEYS:
        if research_key not in row:
            raise ValueError
        val = row[research_key]
        if val is not None and not isinstance(val, str) and not _is_nonbool_number(val):
            raise ValueError


def _validate_v5_group(
    grp: object,
    *,
    allowed_accounts: frozenset[str],
    expected_group_dims: tuple[str, ...],
) -> None:
    if not isinstance(grp, dict):
        raise ValueError
    key = grp.get("key")
    if not isinstance(key, dict) or not expected_group_dims or set(key.keys()) != set(expected_group_dims):
        raise ValueError
    for dim, val in key.items():
        if not isinstance(dim, str) or not isinstance(val, str) or not val:
            raise ValueError
    if "account" in key and key["account"] not in allowed_accounts:
        raise ValueError
    grp_quality = grp.get("quality")
    if (
        not isinstance(grp_quality, dict)
        or grp_quality.get("status") not in _V5_QUALITY_STATUSES
        or "missing" not in grp_quality
        or not isinstance(grp_quality["missing"], list)
        or any(not isinstance(item, str) for item in grp_quality["missing"])
    ):
        raise ValueError
    _validate_v5_bundle_blocks(grp)


def _validate_v5_bundle_blocks(container: dict) -> None:
    lifecycle = container.get("lifecycle")
    if not isinstance(lifecycle, dict):
        raise ValueError
    if any(type(lifecycle.get(key)) is not int or lifecycle[key] < 0 for key in _V5_LIFECYCLE_INT_KEYS):
        raise ValueError
    lc_status = lifecycle.get("lifecycle_status")
    if lc_status not in _V5_LIFECYCLE_STATUSES:
        raise ValueError
    if "completion_rate" not in lifecycle:
        raise ValueError
    comp = lifecycle["completion_rate"]
    if lc_status == "empty":
        if lifecycle["opened_contracts"] != 0 or comp is not None:
            raise ValueError
    else:
        if lifecycle["opened_contracts"] <= 0 or not _is_nonbool_number(comp):
            raise ValueError

    non_empty = lc_status != "empty"
    cashflow = container.get("cohort_cashflow")
    if not isinstance(cashflow, dict) or "option_net_cashflow" in cashflow:
        raise ValueError
    for key in _V5_CASHFLOW_KEYS:
        _validate_v5_money_block(cashflow.get(key), require_nonempty=non_empty)

    income = container.get("cohort_income")
    if not isinstance(income, dict):
        raise ValueError
    _validate_v5_money_block(income.get("realized_net_income"), require_nonempty=non_empty)
    _validate_v5_money_block(income.get("remaining_net_cashflow"), require_nonempty=non_empty)
    if "final_net_income" not in income:
        raise ValueError
    final_inc = income["final_net_income"]
    if lc_status == "completed":
        _validate_v5_money_block(final_inc, require_nonempty=True)
    elif final_inc is not None:
        raise ValueError

    trade_quality = container.get("trade_quality")
    if not isinstance(trade_quality, dict):
        raise ValueError
    for side in ("sell", "buy"):
        side_obj = trade_quality.get(side)
        if not isinstance(side_obj, dict):
            raise ValueError
        if side_obj.get("status") not in _V5_QUALITY_STATUSES:
            raise ValueError
        if "missing" not in side_obj or not isinstance(side_obj["missing"], list) or any(
            not isinstance(item, str) for item in side_obj["missing"]
        ):
            raise ValueError
        if any(
            type(side_obj.get(k)) is not int or side_obj[k] < 0
            for k in ("winning_contracts", "losing_contracts", "breakeven_contracts", "eligible_contracts")
        ):
            raise ValueError
        for rate_key in ("win_rate", "put_assignment_rate", "call_assignment_rate", "expiry_rate", "early_close_rate"):
            if rate_key not in side_obj:
                raise ValueError
            rate_val = side_obj[rate_key]
            if rate_val is not None and not _is_nonbool_number(rate_val):
                raise ValueError
        if side_obj["eligible_contracts"] > 0 and not _is_nonbool_number(side_obj["win_rate"]):
            raise ValueError
        by_ccy = side_obj.get("by_currency")
        if not isinstance(by_ccy, dict):
            raise ValueError
        for ccy, b in by_ccy.items():
            if not isinstance(ccy, str) or not ccy:
                raise ValueError
            _validate_v5_pnl_quality_bucket(b, require_currency=False)
        _validate_v5_pnl_quality_bucket(side_obj.get("cny_total"), require_currency=True)

    cap = container.get("capital_efficiency")
    if not isinstance(cap, dict):
        raise ValueError
    cap_by_ccy = cap.get("by_currency")
    if not isinstance(cap_by_ccy, dict):
        raise ValueError
    for ccy, b in cap_by_ccy.items():
        if not isinstance(ccy, str) or not ccy:
            raise ValueError
        _validate_v5_capital_bucket(b, require_currency=False)
    _validate_v5_capital_bucket(cap.get("cny_total"), require_currency=True)
    if lc_status != "empty" and not cap_by_ccy:
        raise ValueError


def _validate_v5_opening_cohort_page(data: dict, payload: dict) -> None:
    def object_rows(value):
        return isinstance(value, list) and all(isinstance(row, dict) for row in value)

    if data.get("schema_version") != "option_performance.report.v5" or data.get("basis") != "opening_cohort":
        raise ValueError
    if "option_net_cashflow" in data:
        raise ValueError
    if (
        not isinstance(data.get("metric_semantics"), dict)
        or data["metric_semantics"].get("opening_cohort") != "opening_cohort_dual_window.v5"
    ):
        raise ValueError
    if any(not isinstance(data.get(name), dict) for name in ("metadata", "scope", "coverage", "freshness", "quality")):
        raise ValueError

    metadata = data["metadata"]
    if (
        metadata.get("schema_version") != "option_performance.report.v5"
        or metadata.get("basis") != "opening_cohort"
        or not _is_iso_date_str(metadata.get("opening_start"))
        or not _is_iso_date_str(metadata.get("opening_end"))
        or not _is_iso_date_str(metadata.get("observation_date"))
        or ("data_as_of" not in metadata)
        or (metadata["data_as_of"] is not None and not isinstance(metadata["data_as_of"], str))
        or metadata.get("timezone") != "Asia/Shanghai"
        or not isinstance(metadata.get("accounts"), list)
        or not metadata["accounts"]
        or any(not isinstance(acc, str) or not acc.strip() for acc in metadata["accounts"])
        or not isinstance(metadata.get("ledger_input_hash"), str)
        or not metadata["ledger_input_hash"]
        or metadata.get("coverage_cutoff_status") not in _V5_COVERAGE_CUTOFF_STATUSES
    ):
        raise ValueError
    for field in ("opening_start", "opening_end", "observation_date"):
        req_val = payload.get(field)
        if isinstance(req_val, str) and req_val.strip() and metadata[field] != req_val.strip():
            raise ValueError

    scope = data["scope"]
    if (
        not isinstance(scope.get("accounts"), list)
        or not scope["accounts"]
        or any(not isinstance(acc, str) or not acc.strip() for acc in scope["accounts"])
        or not isinstance(scope.get("brokers"), list)
        or not isinstance(scope.get("filters"), dict)
    ):
        raise ValueError
    if metadata["accounts"] != scope["accounts"]:
        raise ValueError
    req_account = payload.get("account")
    if isinstance(req_account, str) and req_account.strip():
        expected_acc = req_account.strip().lower()
        if metadata["accounts"] != [expected_acc] or scope["accounts"] != [expected_acc]:
            raise ValueError
    allowed_accounts = frozenset(metadata["accounts"])

    raw_req_group_by = payload.get("group_by")
    if isinstance(raw_req_group_by, list):
        req_group_dims = tuple(str(d).strip() for d in raw_req_group_by if isinstance(d, str) and d.strip())
    elif isinstance(raw_req_group_by, str) and raw_req_group_by.strip():
        req_group_dims = tuple(d.strip() for d in raw_req_group_by.split(",") if d.strip())
    else:
        req_group_dims = ()
    scope_group_by = scope["filters"].get("group_by")
    if not isinstance(scope_group_by, list) or any(not isinstance(d, str) or not d.strip() for d in scope_group_by):
        raise ValueError
    if req_group_dims and tuple(scope_group_by) != req_group_dims:
        raise ValueError
    expected_group_dims = req_group_dims or tuple(scope_group_by)
    freshness = data["freshness"]
    if not isinstance(freshness.get("status"), str) or not isinstance(freshness.get("as_of"), str):
        raise ValueError
    quality = data["quality"]
    if (
        quality.get("status") not in _V5_QUALITY_STATUSES
        or not isinstance(quality.get("missing"), list)
        or any(not isinstance(item, str) for item in quality["missing"])
        or not isinstance(quality.get("ledger_input_hash"), str)
        or not quality["ledger_input_hash"]
    ):
        raise ValueError
    if not isinstance(data["coverage"].get("status"), str):
        raise ValueError

    has_page_options = any(name in payload for name in ("view", "limit", "cursor"))
    expected_view = str(
        payload.get("view")
        or (("groups" if payload.get("group_by") else "rows") if has_page_options else "summary")
    )
    if data.get("view", "summary") != expected_view or ("view" not in data and has_page_options):
        raise ValueError
    if expected_view == "summary":
        _validate_v5_bundle_blocks(data)
        if payload.get("group_by") and not has_page_options and not object_rows(data.get("groups")):
            raise ValueError
        if "groups" in data:
            if not object_rows(data["groups"]):
                raise ValueError
            for grp in data["groups"]:
                _validate_v5_group(
                    grp,
                    allowed_accounts=allowed_accounts,
                    expected_group_dims=expected_group_dims,
                )
        rows_required = payload.get("include_rows") is True and not has_page_options
        if "rows" in data or rows_required:
            if not object_rows(data.get("rows")):
                raise ValueError
            for row in data["rows"]:
                _validate_v5_row(row, allowed_accounts=allowed_accounts)
        return
    if expected_view not in {"groups", "rows"}:
        raise ValueError
    items_key = "rows" if expected_view == "rows" else "groups"
    if (
        not object_rows(data.get(items_key))
        or not isinstance(data.get("source"), dict)
        or not isinstance(data.get("pagination"), dict)
    ):
        raise ValueError
    if expected_view == "groups":
        if not expected_group_dims:
            raise ValueError
        for grp in data["groups"]:
            _validate_v5_group(
                grp,
                allowed_accounts=allowed_accounts,
                expected_group_dims=expected_group_dims,
            )
    else:
        for row in data["rows"]:
            _validate_v5_row(row, allowed_accounts=allowed_accounts)
    if not isinstance(data["source"].get("content_hash"), str) or not data["source"]["content_hash"]:
        raise ValueError
    pagination = data["pagination"]
    if any(
        type(pagination.get(name)) is not int or pagination[name] < 0
        for name in ("offset", "total_count", "matched_count", "returned_count", "scanned_count")
    ) or type(pagination.get("has_more")) is not bool:
        raise ValueError
    if (
        "next_cursor" not in data
        or (data["next_cursor"] is not None and not isinstance(data["next_cursor"], str))
        or (pagination.get("page_cursor") is not None and not isinstance(pagination["page_cursor"], str))
    ):
        raise ValueError


def _validate_business_page(data: dict, payload: dict) -> None:
    if is_v5_opening_cohort_payload(payload):
        _validate_v5_opening_cohort_page(data, payload)
        return
    if payload.get("basis") == "evaluation":
        if (data.get("schema_version") != "performance_evaluation.report.v2" or data.get("basis") != "evaluation"
                or data.get("primary_view") != "behavior"):
            raise ValueError
        if any(not isinstance(data.get(key), dict) for key in ("period", "scope", "quality", "accounting", "analysis", "detail", "policy_assumptions")):
            raise ValueError
        expected = payload.get("eval_view", "overview")
        if expected == "overview" and (payload.get("eval_strategy") or payload.get("eval_symbol")):
            expected = "trade"
        detail = data["detail"]
        if (not isinstance(data.get("homepage"), list) or not isinstance(detail.get("rows"), list)
                or detail.get("count") != len(detail["rows"]) or detail.get("view") != expected
                or not isinstance(data["quality"].get("strategy_coverage"), dict)
                or any(not isinstance(row, dict) or not isinstance(row.get("currency"), str)
                    or not all(isinstance(row.get(key), dict) for key in ("behavior", "earnings", "risk", "capital_efficiency", "trade_quality"))
                    or not isinstance(row["behavior"].get("by_behavior"), list)
                    or not isinstance(row["risk"].get("collateral"), dict)
                    or not isinstance(row["earnings"].get("net_pnl"), dict) or not isinstance(row["risk"].get("sharpe"), dict)
                    for row in data["homepage"])):
            raise ValueError
        if (not isinstance(data["quality"].get("input_digest"), str) or not data["quality"]["input_digest"]
                or data["period"].get("freshness_status") not in {"current", "historical"}):
            raise ValueError
        return
    has_page_options = any(name in payload for name in ("group_by", "symbol", "limit", "cursor"))
    expected_view = str(payload.get("view") or ("breakdowns" if has_page_options else "summary"))
    # Only unpaged requests may receive a legacy report without view.
    if (
        data.get("view", "summary") != expected_view
        or ("view" not in data and ("view" in payload or has_page_options))
    ):
        raise ValueError
    if any(not isinstance(data.get(name), dict) for name in (
        "period", "scope", "coverage", "freshness", "quality", "breakdowns",
    )):
        raise ValueError
    basis = payload.get("basis", "terminated")
    if data.get("schema_version") != "option_performance.report.v4" or data.get("basis") != basis:
        raise ValueError
    if not isinstance(data.get("metric_semantics"), dict):
        raise ValueError
    income_key = "terminated_option_net_income" if basis == "terminated" else "option_net_cashflow"
    primary = "period_option_net_cashflow" if basis == "cashflow" else income_key
    selection = {"terminated": "terminal_event_time", "opening_cohort": "opening_cohort",
                 "cashflow": "cash_event_effective_time"}.get(basis)
    if selection is None or data["metric_semantics"].get(primary) != selection:
        raise ValueError
    if any(name in data for name in {"period_option_net_cashflow", "option_net_cashflow",
                                    "terminated_option_net_income"} - {primary}):
        raise ValueError

    def object_rows(value):
        return isinstance(value, list) and all(isinstance(row, dict) for row in value)

    if any(not object_rows(rows) for rows in data["breakdowns"].values()):
        raise ValueError
    rows_required = payload.get("include_rows") is True and "view" not in payload and not has_page_options
    if ("rows" in data or rows_required) and not object_rows(data.get("rows")):
        raise ValueError
    if expected_view == "summary":
        metrics = (primary,) if basis == "cashflow" else (
            primary, "sell_option_win_rate", "buy_option_win_rate", "option_return", "daily_occupied_capital",
        )
        if any(not isinstance(data.get(name), dict) for name in metrics):
            raise ValueError
        return
    if expected_view not in {"rows", "breakdowns"}:
        raise ValueError
    if (
        not object_rows(data.get("rows"))
        or not isinstance(data.get("source"), dict)
        or not isinstance(data.get("pagination"), dict)
    ):
        raise ValueError
    if not isinstance(data["source"].get("content_hash"), str) or not data["source"]["content_hash"]:
        raise ValueError
    pagination = data["pagination"]
    if any(type(pagination.get(name)) is not int or pagination[name] < 0 for name in (
        "offset", "total_count", "matched_count", "returned_count", "scanned_count",
    )) or type(pagination.get("has_more")) is not bool:
        raise ValueError
    if (
        "next_cursor" not in data
        or (data["next_cursor"] is not None and not isinstance(data["next_cursor"], str))
        or (pagination.get("page_cursor") is not None and not isinstance(pagination["page_cursor"], str))
    ):
        raise ValueError
    if expected_view == "breakdowns" and (
        data.get("group_by") != str(payload.get("group_by") or "symbols")
        or data.get("group_by") not in data["breakdowns"]
    ):
        raise ValueError


def query_option_performance(payload: dict, *, url: str, token: str,
                             replay_at_ms: int | None = None) -> tuple[dict, list[str], dict]:
    origin = validate_service_origin(url)
    validate_service_token(token)
    if "evidence_file" in payload or any(payload.get(name) not in (None, "") for name in ("config_path", "data_config")):
        raise PerformanceQueryError("INPUT_ERROR", "Service mode does not accept config_path, data_config, or evidence_file overrides.")
    try:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PerformanceQueryError("INPUT_ERROR", "Performance query must be valid JSON.") from exc
    if len(body) > MAX_REQUEST_BYTES:
        raise PerformanceQueryError("INPUT_ERROR", "Performance query is too large.")
    request = Request(
        origin + QUERY_PATH,
        data=body,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        method="POST",
    )
    if replay_at_ms is not None:
        request.add_header("X-OM-Evaluation-Replay-Ms", str(replay_at_ms))
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        try:
            response = opener.open(request, timeout=CLIENT_TIMEOUT_SECONDS)
        except HTTPError as exc:
            response = exc
        with response:
            status = response.code
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except (URLError, OSError, HTTPException) as exc:
        raise PerformanceQueryError(
            "SERVICE_ERROR",
            "Performance query service is unavailable.",
            details={"reason_codes": ["service_unavailable"]},
        ) from exc
    try:
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError
        result = decode_protocol_json(raw)
        if (
            not isinstance(result, dict)
            or result.get("schema_version") != API_VERSION
            or type(result.get("ok")) is not bool
        ):
            raise ValueError
        if result["ok"]:
            if (
                status != 200
                or not isinstance(result.get("data"), dict)
                or not isinstance(result.get("meta"), dict)
                or not isinstance(result.get("warnings"), list)
                or any(not isinstance(v, str) for v in result["warnings"])
                or result.get("error") is not None
            ):
                raise ValueError
            _validate_business_page(result["data"], payload)
            return result["data"], result["warnings"], result["meta"]
        error = result.get("error")
        if (
            not isinstance(error, dict)
            or error.get("code") not in ERROR_STATUS
            or status != ERROR_STATUS[error["code"]]
            or not isinstance(error.get("message"), str)
            or not error["message"]
            or ("hint" in error and not isinstance(error["hint"], str))
            or ("details" in error and not isinstance(error["details"], dict))
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise PerformanceQueryError(
            "SERVICE_ERROR",
            "Performance query service returned an invalid response.",
            details={"reason_codes": ["service_protocol_invalid"]},
        ) from exc
    raise PerformanceQueryError(error["code"], error["message"], hint=error.get("hint"), details=error.get("details"))
