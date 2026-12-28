from __future__ import annotations

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from src.application.ledger.api import performance_ledger_cache_token
from src.application.performance.query_contracts import (
    COHORT_V5_CONTRACT_VERSIONS,
    COHORT_V5_FILTER_FIELDS,
    COHORT_V5_TIME_FIELDS,
    COHORT_V5_VIEWS,
    EVALUATION_FILTERS, EVALUATION_PERIODS, EVALUATION_STRATEGIES, EVALUATION_VIEWS, EXACT_WINDOW_FIELDS, PerformanceQueryError,
    is_v5_opening_cohort_payload,
)
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.query_cursor import CursorError, decode_cursor, digest, encode_cursor
from src.application.runtime_config_freshness import infer_runtime_config_market, market_from_runtime_config_path
from domain.domain.ledger.position_fields import normalize_account
from domain.domain.performance.opening_cohort import (
    COHORT_GROUP_BY_DIMENSIONS,
    COHORT_LEG_TYPES,
    COHORT_STRATEGIES,
)
from domain.domain.performance.period import (
    OpeningCohortObservationRangeError,
    OpeningCohortOpeningRange,
    OpeningCohortRequest,
    PeriodRequest,
    PeriodWindow,
    normalize_opening_cohort_opening_range,
    normalize_performance_period,
)
from domain.domain.performance.evaluation_window import EvaluationWindow, evaluation_calendar_window
from src.application.account_config import accounts_from_config

_OPTION_PERFORMANCE_INPUT_FIELDS = frozenset(
    {
        "config_key",
        "config_path",
        "data_config",
        "account",
        "broker",
        "period",
        "as_of_date",
        "month",
        "year",
        "include_rows",
        "basis",
        "contract_version",
        *COHORT_V5_TIME_FIELDS,
        *COHORT_V5_FILTER_FIELDS,
        "view",
        "group_by",
        "symbol",
        "limit",
        "cursor",
        "evidence_file",
        *EXACT_WINDOW_FIELDS, *EVALUATION_FILTERS,
    }
)

_PAGE_CACHE_LIMIT = 8
_PAGE_CACHE_LOCK = Lock()
_PAGE_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()


def normalize_option_performance_request(
    payload: dict[str, Any],
    *,
    normalize_broker,
    now_ms: int | None = None,
) -> tuple[dict[str, Any], PeriodWindow | OpeningCohortOpeningRange]:
    extras = sorted(str(key) for key in payload if key not in _OPTION_PERFORMANCE_INPUT_FIELDS)
    if extras:
        raise PerformanceQueryError(
            "INPUT_ERROR",
            f"option_performance_report does not accept: {', '.join(extras)}",
        )
    raw_config_key = payload.get("config_key")
    raw_config_path = payload.get("config_path")
    has_config_path = isinstance(raw_config_path, (str, Path)) and bool(str(raw_config_path).strip())
    if raw_config_key not in (None, ""):
        config_key: str | None = str(raw_config_key).strip().lower()
        if config_key not in {"us", "hk"}:
            raise PerformanceQueryError("INPUT_ERROR", "config_key must be us or hk")
    elif has_config_path:
        config_key = market_from_runtime_config_path(raw_config_path)
    else:
        config_key = "us"
    basis = payload.get("basis", "terminated")
    if basis not in ("terminated", "opening_cohort", "cashflow", "evaluation"):
        raise PerformanceQueryError("INPUT_ERROR", "basis must be terminated, opening_cohort, cashflow, or evaluation")

    raw_contract_version = payload.get("contract_version")
    if raw_contract_version not in (None, ""):
        if not isinstance(raw_contract_version, str) or raw_contract_version not in COHORT_V5_CONTRACT_VERSIONS:
            raise PerformanceQueryError("INPUT_ERROR", "contract_version must be v4 or v5")
        if raw_contract_version == "v5" and basis != "opening_cohort":
            raise PerformanceQueryError(
                "INPUT_ERROR",
                "contract_version='v5' is only supported for basis='opening_cohort'.",
            )
    v5_only_present = [
        name
        for name in (*COHORT_V5_TIME_FIELDS, *COHORT_V5_FILTER_FIELDS)
        if payload.get(name) not in (None, "")
    ]
    if isinstance(payload.get("group_by"), list):
        v5_only_present.append("group_by(array)")
    if basis != "opening_cohort" and v5_only_present:
        raise PerformanceQueryError(
            "INPUT_ERROR",
            f"{', '.join(sorted(v5_only_present))} require basis='opening_cohort'.",
        )
    if basis == "opening_cohort" and raw_contract_version == "v4" and v5_only_present:
        raise PerformanceQueryError(
            "INPUT_ERROR",
            f"contract_version='v4' does not accept {', '.join(sorted(v5_only_present))}.",
            hint="Pass contract_version='v5' to use v5 dual-window opening_cohort parameters.",
        )

    is_v5 = is_v5_opening_cohort_payload(payload)
    if basis == "opening_cohort" and not is_v5 and v5_only_present:
        raise PerformanceQueryError(
            "INPUT_ERROR",
            f"v5 opening_cohort parameters ({', '.join(sorted(v5_only_present))}) require explicit v5 selection.",
            hint="Pass contract_version='v5' to enable v5 dual-window semantics with period/month/year shortcuts, or supply explicit opening_start and opening_end.",
        )

    if is_v5:
        return _normalize_v5_opening_cohort_request(
            payload,
            config_key=config_key,
            normalize_broker=normalize_broker,
            now_ms=now_ms,
        )

    if basis == "evaluation" and (payload.get("include_rows") or any(
        name in payload for name in ("view", "group_by", "symbol", "limit", "cursor")
    )):
        raise PerformanceQueryError("INPUT_ERROR", "Evaluation does not use legacy row pagination.")
    if "evidence_file" in payload and basis != "evaluation":
        raise PerformanceQueryError("INPUT_ERROR", "evidence_file requires basis=evaluation.")
    if "evidence_file" in payload and (not isinstance(payload["evidence_file"], str) or not payload["evidence_file"].strip()):
        raise PerformanceQueryError("INPUT_ERROR", "evidence_file must be a nonempty local file path.")
    if basis != "evaluation" and any(k in payload for k in EVALUATION_FILTERS):
        raise PerformanceQueryError("INPUT_ERROR", "Evaluation filters require basis=evaluation.")
    selectors = {}
    if basis == "evaluation":
        view = payload.get("eval_view", "overview")
        if view not in EVALUATION_VIEWS:
            raise PerformanceQueryError("INPUT_ERROR", "Invalid evaluation view.")
        selectors["eval_view"] = view
        if "eval_symbol" in payload:
            symbol = payload["eval_symbol"]
            if not isinstance(symbol, str) or not 0 < len(symbol.strip()) <= 128 or not canonical_contract_symbol(symbol):
                raise PerformanceQueryError("INPUT_ERROR", "Invalid evaluation symbol.")
            selectors["eval_symbol"] = canonical_contract_symbol(symbol)
        if "eval_strategy" in payload:
            owner = payload["eval_strategy"]
            if not isinstance(owner, str) or owner.lower() not in EVALUATION_STRATEGIES:
                raise PerformanceQueryError("INPUT_ERROR", "Invalid evaluation strategy.")
            selectors["eval_strategy"] = owner.lower()
        if view in ("strategy", "symbol", "account", "behavior", "capital") and len(selectors) > 1:
            raise PerformanceQueryError("INPUT_ERROR", "Use a cycle, trade, collateral or gaps view for detail filters.")
    exact_fields = set(EXACT_WINDOW_FIELDS)
    exact = bool(exact_fields & payload.keys())
    if exact and (basis != "evaluation" or not exact_fields <= payload.keys()):
        raise PerformanceQueryError("INPUT_ERROR", "Exact windows require basis=evaluation, window_kind, start_at_ms, and end_at_ms.")
    if exact and any(key in payload for key in ("period", "as_of_date", "month", "year")):
        raise PerformanceQueryError("INPUT_ERROR", "Choose an exact window or a calendar period, not both.")
    if basis == "cashflow" and (payload.get("include_rows") or payload.get("view", "summary") != "summary"
                               or any(name in payload for name in ("group_by", "symbol", "limit", "cursor"))):
        raise PerformanceQueryError("INPUT_ERROR", "Cashflow reconciliation supports summary only.")
    include_rows = payload.get("include_rows")
    if include_rows is not None and not isinstance(include_rows, bool):
        raise PerformanceQueryError("INPUT_ERROR", "include_rows must be a boolean")
    try:
        kind = str(payload.get("period") or ("ytd" if basis == "evaluation" else "mtd")).strip().lower()
        extended = basis == "evaluation" and kind in EVALUATION_PERIODS
        period_request = PeriodRequest.from_mapping({"period": "ytd" if extended else kind,
            **{name: payload[name] for name in ("as_of_date", "month", "year") if name in payload}})
        window = normalize_performance_period(
            period_request,
            report_now_ms=now_ms,
        )
        if extended:
            window = evaluation_calendar_window(kind, window)
        if exact:
            window = EvaluationWindow(payload["window_kind"], payload["start_at_ms"], payload["end_at_ms"])
            cutoff_now = now_ms if now_ms is not None else int(datetime.now(timezone.utc).timestamp() * 1000)
            # A current calendar page freezes [start, now + 1). Its last
            # included millisecond is now, including a same-tick replay.
            last_included = window.effective_end_exclusive_at_ms - int(window.balance_boundary == "before_events")
            if last_included > cutoff_now:
                raise ValueError("evaluation window cannot end in the future")
    except ValueError as exc:
        raise PerformanceQueryError("INPUT_ERROR", str(exc)) from exc

    raw_account = str(payload.get("account") or "").strip()
    account = normalize_account(raw_account) if raw_account else None
    if raw_account and not account:
        raise PerformanceQueryError("INPUT_ERROR", "account is invalid")
    raw_broker = str(payload.get("broker") or "").strip()
    broker = normalize_broker(raw_broker) if raw_broker else None
    if raw_broker and not broker:
        raise PerformanceQueryError("INPUT_ERROR", "broker is invalid")
    normalized = {
        "config_key": config_key,
        "config_path": payload.get("config_path"),
        "data_config": payload.get("data_config"),
        "account": account,
        "broker": broker,
        "period": kind, **selectors,
        "as_of_date": period_request.as_of_date,
        "month": period_request.month,
        "year": period_request.year,
        "include_rows": bool(include_rows),
        "basis": basis,
        "contract_version": "v4",
    }
    normalized.update(
        {name: payload[name] for name in ("view", "group_by", "symbol", "limit", "cursor") if name in payload}
    )
    if "evidence_file" in payload:
        normalized["evidence_file"] = payload["evidence_file"]
    if exact:
        for key in ("period", "as_of_date", "month", "year"):
            normalized.pop(key, None)
        normalized.update({key: payload[key] for key in exact_fields})
    return normalized, window


def _normalize_v5_opening_cohort_request(
    payload: dict[str, Any],
    *,
    config_key: str | None,
    normalize_broker,
    now_ms: int | None = None,
) -> tuple[dict[str, Any], OpeningCohortOpeningRange]:
    if "evidence_file" in payload:
        raise PerformanceQueryError("INPUT_ERROR", "evidence_file requires basis=evaluation.")
    if any(k in payload for k in EVALUATION_FILTERS):
        raise PerformanceQueryError("INPUT_ERROR", "Evaluation filters require basis=evaluation.")
    if any(k in payload for k in EXACT_WINDOW_FIELDS):
        raise PerformanceQueryError("INPUT_ERROR", "Exact windows require basis=evaluation.")
    if payload.get("as_of_date") not in (None, ""):
        raise PerformanceQueryError(
            "INPUT_ERROR",
            "v5 opening_cohort does not accept as_of_date.",
            hint="Use observation_date (YYYY-MM-DD) instead of as_of_date.",
        )
    include_rows = payload.get("include_rows")
    if include_rows is not None and not isinstance(include_rows, bool):
        raise PerformanceQueryError("INPUT_ERROR", "include_rows must be a boolean")

    try:
        cohort_request = OpeningCohortRequest.from_mapping(payload)
        opening_range = normalize_opening_cohort_opening_range(
            cohort_request,
            report_now_ms=now_ms,
        )
    except ValueError as exc:
        raise PerformanceQueryError("INPUT_ERROR", str(exc)) from exc

    raw_account = str(payload.get("account") or "").strip()
    account = normalize_account(raw_account) if raw_account else None
    if raw_account and not account:
        raise PerformanceQueryError("INPUT_ERROR", "account is invalid")
    raw_broker = str(payload.get("broker") or "").strip()
    broker = normalize_broker(raw_broker) if raw_broker else None
    if raw_broker and not broker:
        raise PerformanceQueryError("INPUT_ERROR", "broker is invalid")

    symbol: str | None = None
    if payload.get("symbol") not in (None, ""):
        raw_symbol = payload["symbol"]
        if not isinstance(raw_symbol, str) or not 0 < len(raw_symbol.strip()) <= 128:
            raise PerformanceQueryError("INPUT_ERROR", "symbol is invalid")
        symbol = canonical_contract_symbol(raw_symbol)
        if not symbol:
            raise PerformanceQueryError("INPUT_ERROR", "symbol is invalid")

    leg_type: str | None = None
    if payload.get("leg_type") not in (None, ""):
        raw_leg = payload["leg_type"]
        if not isinstance(raw_leg, str) or raw_leg.strip().lower() not in COHORT_LEG_TYPES:
            raise PerformanceQueryError(
                "INPUT_ERROR",
                f"leg_type must be one of: {', '.join(COHORT_LEG_TYPES)}",
            )
        leg_type = raw_leg.strip().lower()

    strategy: str | None = None
    if payload.get("strategy") not in (None, ""):
        raw_strategy = payload["strategy"]
        if not isinstance(raw_strategy, str) or raw_strategy.strip().lower() not in COHORT_STRATEGIES:
            raise PerformanceQueryError(
                "INPUT_ERROR",
                f"strategy must be one of: {', '.join(COHORT_STRATEGIES)}",
            )
        strategy = raw_strategy.strip().lower()

    group_by: list[str] | None = None
    if "group_by" in payload and payload["group_by"] is not None:
        raw_group_by = payload["group_by"]
        if not isinstance(raw_group_by, list):
            raise PerformanceQueryError(
                "INPUT_ERROR",
                "v5 opening_cohort requires group_by to be an array of dimension names.",
            )
        seen: set[str] = set()
        group_by = []
        for item in raw_group_by:
            if not isinstance(item, str) or not item.strip():
                raise PerformanceQueryError("INPUT_ERROR", "group_by dimensions must be nonblank strings")
            dim = item.strip().lower()
            if dim not in COHORT_GROUP_BY_DIMENSIONS:
                raise PerformanceQueryError(
                    "INPUT_ERROR",
                    f"group_by dimension must be one of: {', '.join(COHORT_GROUP_BY_DIMENSIONS)}",
                )
            if dim in seen:
                raise PerformanceQueryError("INPUT_ERROR", f"duplicate group_by dimension: {dim}")
            seen.add(dim)
            group_by.append(dim)

    normalized: dict[str, Any] = {
        "config_key": config_key,
        "config_path": payload.get("config_path"),
        "data_config": payload.get("data_config"),
        "account": account,
        "broker": broker,
        "symbol": symbol,
        "leg_type": leg_type,
        "strategy": strategy,
        "group_by": group_by,
        "opening_start": opening_range.opening_start,
        "opening_end": opening_range.opening_end,
        "observation_date": opening_range.explicit_observation_date,
        "period": cohort_request.period,
        "month": cohort_request.month,
        "year": cohort_request.year,
        "include_rows": bool(include_rows),
        "basis": "opening_cohort",
        "contract_version": "v5",
    }
    normalized.update(
        {name: payload[name] for name in ("view", "limit", "cursor") if name in payload}
    )
    return normalized, opening_range


_OPTION_PERFORMANCE_REPORT_NOW_MS: ContextVar[int | None] = ContextVar(
    "option_performance_report_now_ms",
    default=None,
)


@contextmanager
def option_performance_report_now_ms(now_ms: int):
    token = _OPTION_PERFORMANCE_REPORT_NOW_MS.set(int(now_ms))
    try:
        yield
    finally:
        _OPTION_PERFORMANCE_REPORT_NOW_MS.reset(token)


_PERFORMANCE_GROUPS = (
    "opening_years",
    "opening_months",
    "accounts",
    "currencies",
    "leg_types",
    "attribution_strategies",
    "parent_universes",
    "symbols",
)


def _performance_page_request(request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    view = str(
        request.get("view")
        or ("breakdowns" if any(name in request for name in ("group_by", "symbol", "limit", "cursor")) else "summary")
    )
    group = str(request.get("group_by") or "symbols")
    limit = request.get("limit", 20)
    if view not in {"summary", "breakdowns", "rows"} or group not in _PERFORMANCE_GROUPS:
        raise PerformanceQueryError("INPUT_ERROR", "Choose view=summary|breakdowns|rows and a declared group_by.")
    if type(limit) is not int or not 1 <= limit <= 40:
        raise PerformanceQueryError("INPUT_ERROR", "limit must be between 1 and 40")
    if view == "summary" and any(name in request for name in ("group_by", "symbol", "limit", "cursor")):
        raise PerformanceQueryError("INPUT_ERROR", "Summary has no filters; use view=breakdowns or rows.")
    if view == "rows" and "group_by" in request:
        raise PerformanceQueryError("INPUT_ERROR", "group_by requires view=breakdowns")
    symbol = str(request.get("symbol") or "").strip().upper() or None
    if symbol and view == "breakdowns" and group != "symbols":
        raise PerformanceQueryError("INPUT_ERROR", "symbol filters require group_by=symbols or view=rows")
    query = {name: value for name, value in request.items() if name not in {"cursor", "include_rows"}}
    query.update(view=view, group_by=group if view == "breakdowns" else None, symbol=symbol, limit=limit)
    binding = digest({"tool": "option_performance_report", "query": query})
    try:
        state = decode_cursor(request.get("cursor"), binding)
        if state and state.get("body_cursor") is not None:
            raise CursorError("cursor_invalidated")
    except CursorError as exc:
        raise PerformanceQueryError("INPUT_ERROR", exc.code) from exc
    return {"view": view, "group_by": group, "symbol": symbol, "limit": limit, "binding": binding}, state


def _page_option_performance(
    data: dict[str, Any], query: dict[str, Any], state: dict[str, Any] | None, *, report_now_ms: int
) -> dict[str, Any]:
    view, group = query["view"], query["group_by"]
    if view == "summary":
        return {**data, "view": "summary", "available_breakdowns": list(data.get("breakdowns") or {})}
    all_rows = list(data.get("rows") or []) if view == "rows" else list((data.get("breakdowns") or {}).get(group) or [])
    rows = [
        row
        for row in all_rows
        if not query["symbol"] or str(row.get("symbol" if view == "rows" else "key") or "").upper() == query["symbol"]
    ]
    source_hash = digest(
        {
            "ledger_input_hash": data["quality"]["ledger_input_hash"],
            "schema_version": data.get("schema_version"),
            "metric_semantics": data.get("metric_semantics"),
            "period": data["period"],
            "scope": data["scope"],
            "rows": all_rows,
        }
    )
    if state and state.get("hash") != source_hash:
        raise PerformanceQueryError(
            "READ_ERROR", "source_changed", hint="Discard the old cursor and query the updated ledger."
        )
    offset = state.get("offset", 0) if state else 0
    if type(offset) is not int or not 0 <= offset <= len(rows):
        raise PerformanceQueryError("INPUT_ERROR", "cursor_invalidated")
    end = min(len(rows), offset + query["limit"])
    result = {name: data[name] for name in ("period", "scope", "freshness", "quality")}
    result.update({name: data[name] for name in ("schema_version", "metric_semantics", "basis") if name in data})
    result.update(
        view=view,
        group_by=group if view == "breakdowns" else None,
        source={
            "label": "OM canonical option performance",
            "content_hash": source_hash,
            "ledger_input_hash": data["quality"]["ledger_input_hash"],
        },
    )
    result["scope"] = {**data["scope"], "view": view, "group_by": result["group_by"], "symbol": query["symbol"]}
    selected = rows[offset:end]
    result["rows"] = selected
    result["breakdowns"] = {group: selected} if view == "breakdowns" else {}
    has_more = end < len(rows)
    result["pagination"] = {
        "offset": offset,
        "total_count": len(all_rows),
        "matched_count": len(rows),
        "returned_count": len(result["rows"]),
        "scanned_count": len(all_rows),
        "has_more": has_more,
    }
    result["coverage"] = {
        "status": "complete",
        "complete_for": "requested_page",
        "included_count": len(result["rows"]),
        "total_count": len(rows),
        "omitted_count": len(rows) - len(result["rows"]),
        "has_more": has_more,
    }
    def continuation(at: int) -> str | None:
        try:
            return encode_cursor({"binding": query["binding"], "hash": source_hash,
                                  "offset": at, "report_now_ms": report_now_ms})
        except CursorError as exc:
            if exc.code != "continuation_unavailable":
                raise PerformanceQueryError("READ_ERROR", exc.code) from exc
            return None

    result["pagination"]["page_cursor"] = continuation(offset)
    result["next_cursor"] = continuation(end) if has_more else None
    if has_more and result["next_cursor"] is None:
        result["continuation_status"] = "continuation_unavailable"
        result["coverage"].update(status="partial", complete=False)
    result["pagination"]["next_cursor"] = result["next_cursor"]
    return result


def _v5_page_request(request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    view = str(
        request.get("view")
        or ("groups" if request.get("group_by") else "rows")
    )
    limit = request.get("limit", 20)
    if view not in COHORT_V5_VIEWS:
        raise PerformanceQueryError("INPUT_ERROR", "Choose view=summary|groups|rows for v5 opening_cohort.")
    if type(limit) is not int or not 1 <= limit <= 40:
        raise PerformanceQueryError("INPUT_ERROR", "limit must be between 1 and 40")
    if view == "summary" and any(name in request for name in ("limit", "cursor")):
        raise PerformanceQueryError("INPUT_ERROR", "Summary view does not accept limit or cursor; use view=groups or rows.")
    if view == "groups" and not request.get("group_by"):
        raise PerformanceQueryError("INPUT_ERROR", "view=groups requires a non-empty group_by array.")
    if view == "rows" and request.get("group_by"):
        raise PerformanceQueryError(
            "INPUT_ERROR",
            "view=rows does not accept group_by.",
            hint="Use view='groups' to paginate group_by results, or omit view for a complete report with both groups and rows.",
        )
    binding_query = {
        name: request.get(name)
        for name in (
            "config_key",
            "config_path",
            "data_config",
            "account",
            "broker",
            "symbol",
            "leg_type",
            "strategy",
            "group_by",
            "opening_start",
            "opening_end",
            "observation_date",
            "period",
            "month",
            "year",
            "basis",
            "contract_version",
        )
    }
    binding_query.update(view=view, limit=limit)
    binding = digest({"tool": "option_performance_report.v5", "query": binding_query})
    try:
        state = decode_cursor(request.get("cursor"), binding)
        if state and state.get("body_cursor") is not None:
            raise CursorError("cursor_invalidated")
    except CursorError as exc:
        raise PerformanceQueryError("INPUT_ERROR", exc.code) from exc
    return {"view": view, "limit": limit, "binding": binding}, state


def _page_v5_opening_cohort(
    data: dict[str, Any],
    query: dict[str, Any],
    state: dict[str, Any] | None,
    *,
    report_now_ms: int,
) -> dict[str, Any]:
    view = query["view"]
    if view == "summary":
        return {**data, "view": "summary"}
    all_items = list(data.get("rows") or []) if view == "rows" else list(data.get("groups") or [])
    source_hash = digest(
        {
            "ledger_input_hash": data["quality"]["ledger_input_hash"],
            "schema_version": data.get("schema_version"),
            "metric_semantics": data.get("metric_semantics"),
            "metadata": data["metadata"],
            "scope": data["scope"],
            "items": all_items,
        }
    )
    if state and state.get("hash") != source_hash:
        raise PerformanceQueryError(
            "READ_ERROR", "source_changed", hint="Discard the old cursor and query the updated ledger."
        )
    offset = state.get("offset", 0) if state else 0
    if type(offset) is not int or not 0 <= offset <= len(all_items):
        raise PerformanceQueryError("INPUT_ERROR", "cursor_invalidated")
    end = min(len(all_items), offset + query["limit"])
    selected = all_items[offset:end]
    has_more = end < len(all_items)

    def continuation(at: int) -> str | None:
        try:
            return encode_cursor({
                "binding": query["binding"],
                "hash": source_hash,
                "offset": at,
                "report_now_ms": report_now_ms,
            })
        except CursorError as exc:
            if exc.code != "continuation_unavailable":
                raise PerformanceQueryError("READ_ERROR", exc.code) from exc
            return None

    result: dict[str, Any] = {
        "schema_version": data["schema_version"],
        "basis": data["basis"],
        "metric_semantics": data["metric_semantics"],
        "metadata": data["metadata"],
        "scope": {**data["scope"], "view": view},
        "freshness": data["freshness"],
        "quality": data["quality"],
        "view": view,
        "source": {
            "label": "OM canonical option performance v5",
            "content_hash": source_hash,
            "ledger_input_hash": data["quality"]["ledger_input_hash"],
        },
        "pagination": {
            "offset": offset,
            "total_count": len(all_items),
            "matched_count": len(all_items),
            "returned_count": len(selected),
            "scanned_count": len(all_items),
            "has_more": has_more,
            "page_cursor": continuation(offset),
        },
        "coverage": {
            "status": "complete",
            "complete_for": "requested_page",
            "included_count": len(selected),
            "total_count": len(all_items),
            "omitted_count": len(all_items) - len(selected),
            "has_more": has_more,
        },
    }
    if view == "rows":
        result["rows"] = selected
    else:
        result["groups"] = selected
    result["next_cursor"] = continuation(end) if has_more else None
    if has_more and result["next_cursor"] is None:
        result["continuation_status"] = "continuation_unavailable"
        result["coverage"].update(status="partial", complete=False)
    result["pagination"]["next_cursor"] = result["next_cursor"]
    return result


def option_performance_report_tool(
    payload: dict[str, Any],
    *,
    load_runtime_config,
    resolve_public_data_config_path,
    normalize_broker,
    resolve_option_positions_repo,
    build_option_period_performance,
    repo_base,
    mask_path,
    now_ms: int | None = None,
    evaluation_evidence_file=None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    from src.application.performance.service import OptionPerformanceReadError, build_option_period_performance as canonical_report

    contextual_now_ms = _OPTION_PERFORMANCE_REPORT_NOW_MS.get()
    report_now_ms = int(
        now_ms
        if now_ms is not None
        else contextual_now_ms
        if contextual_now_ms is not None
        else datetime.now(timezone.utc).timestamp() * 1000
    )
    request, window = normalize_option_performance_request(
        payload,
        normalize_broker=normalize_broker,
        now_ms=report_now_ms,
    )
    is_v5 = request.get("contract_version") == "v5"
    if is_v5:
        paged = any(name in payload for name in ("view", "limit", "cursor"))
        query, page_state = _v5_page_request(request) if paged else ({}, None)
    else:
        paged = any(name in payload for name in ("view", "group_by", "symbol", "limit", "cursor"))
        query, page_state = _performance_page_request(request) if paged else ({}, None)
    if page_state:
        instant = page_state.get("report_now_ms")
        if type(instant) is not int or instant <= 0 or instant > report_now_ms:
            raise PerformanceQueryError("INPUT_ERROR", "cursor_invalidated")
        report_now_ms = instant
        request, window = normalize_option_performance_request(
            payload, normalize_broker=normalize_broker, now_ms=instant
        )
    if paged and query["view"] == "rows":
        request["include_rows"] = True
    try:
        config_path, cfg = load_runtime_config(
            config_key=request["config_key"],
            config_path=request.get("config_path"),
        )
        portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}
        data_config_path = resolve_public_data_config_path(request, portfolio_cfg)
        _resolved_data_config, repo = resolve_option_positions_repo(
            base=repo_base(),
            data_config=data_config_path,
        )
    except Exception as exc:
        raise PerformanceQueryError(
            code="READ_ERROR",
            message="option performance ledger input is unavailable",
            details={"reason_codes": ["ledger_read_failed"]},
        ) from exc
    try:
        resolved_config_key = (
            request["config_key"]
            or infer_runtime_config_market(config_path=config_path, config=cfg)
            or "us"
        )
        arguments: dict[str, Any] = {
            "period": window,
            "config_key": resolved_config_key,
            "configured_accounts": accounts_from_config(cfg, fallback=()),
            "account": request.get("account"),
            "broker": request.get("broker"),
            "include_rows": request["include_rows"],
            "basis": request["basis"],
        }
        if is_v5:
            arguments.update(
                contract_version="v5",
                symbol=request.get("symbol"),
                leg_type=request.get("leg_type"),
                strategy=request.get("strategy"),
                group_by=request.get("group_by"),
            )
        if request["basis"] == "evaluation":
            arguments["evidence_file"] = evaluation_evidence_file or request.get("evidence_file")
            if build_option_period_performance is canonical_report:
                arguments["evaluation_config"] = cfg
            arguments.update({k: request[k] for k in EVALUATION_FILTERS if k in request})
        observation = (performance_ledger_cache_token(repo)
                       if paged and query["view"] != "summary" and build_option_period_performance is canonical_report
                       else None)
        cache_key = (
            observation,
            request.get("contract_version", "v4"),
            window,
            arguments["config_key"],
            tuple(arguments["configured_accounts"]),
            arguments["account"],
            arguments["broker"],
            arguments.get("symbol"),
            arguments.get("leg_type"),
            arguments.get("strategy"),
            tuple(arguments["group_by"]) if arguments.get("group_by") else None,
            arguments["include_rows"],
            arguments["basis"],
        ) if observation is not None else None
        data = None
        if cache_key is not None:
            with _PAGE_CACHE_LOCK:
                data = _PAGE_CACHE.get(cache_key)
                if data is not None:
                    _PAGE_CACHE.move_to_end(cache_key)
        if data is None:
            data = build_option_period_performance(repo, **arguments)
            if cache_key is not None and observation == performance_ledger_cache_token(repo):
                with _PAGE_CACHE_LOCK:
                    _PAGE_CACHE[cache_key] = data
                    _PAGE_CACHE.move_to_end(cache_key)
                    if len(_PAGE_CACHE) > _PAGE_CACHE_LIMIT:
                        _PAGE_CACHE.popitem(last=False)
    except OpeningCohortObservationRangeError as exc:
        raise PerformanceQueryError(
            code="INPUT_ERROR",
            message=str(exc),
            hint=exc.hint,
            details=exc.details,
        ) from exc
    except OptionPerformanceReadError as exc:
        raise PerformanceQueryError(
            code="READ_ERROR",
            message="option performance ledger input is unavailable",
            details={"reason_codes": list(exc.reason_codes)},
        ) from exc
    if paged:
        data = (
            _page_v5_opening_cohort(data, query, page_state, report_now_ms=report_now_ms)
            if is_v5
            else _page_option_performance(data, query, page_state, report_now_ms=report_now_ms)
        )
        if cache_key is not None:
            data = deepcopy(data)
    freshness_status = (
        data["freshness"]["status"]
        if isinstance(data.get("freshness"), dict) and "status" in data["freshness"]
        else data["period"]["freshness_status"]
    )
    return (
        data,
        [],
        {
            "config_path": mask_path(config_path),
            "data_config": mask_path(data_config_path),
            "freshness_status": freshness_status,
        },
    )
