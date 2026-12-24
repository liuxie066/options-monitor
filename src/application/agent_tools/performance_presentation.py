"""Tool-only display pages over complete, authenticated performance query pages."""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError
from src.application.read_content import page_text
from src.application.query_cursor import CursorError, decode_cursor, digest, encode_cursor

_KIND = "performance_tool_page.v1"
_CURRENT_PERIOD_FIELDS = ("kind", "reporting_timezone", "requested_start_date", "requested_end_date",
                          "effective_start_at_ms", "effective_end_exclusive_at_ms", "valuation_open_at_ms",
                          "valuation_end_at_ms", "status", "balance_boundary", "event_inclusion", "freshness_status")
_SNAPSHOT_PERIOD_FIELDS = (*_CURRENT_PERIOD_FIELDS, "snapshot_status", "requested_end_at_ms")


def _size(value: dict[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _summary(data: dict[str, Any]) -> dict[str, Any]:
    if _size(data) <= 6000:
        return data
    result = {**data, "breakdowns": {},
              "detail_query": {"view": "breakdowns", "group_by": "symbols", "limit": 20}}
    if _size(result) > 6000:
        raise AgentToolError("READ_ERROR", "scope_too_broad")
    for group in ("currencies", "leg_types", "accounts", "symbols", "opening_months",
                  "opening_years", "attribution_strategies", "parent_universes"):
        candidate = {**result, "breakdowns": {**result["breakdowns"], group: data["breakdowns"].get(group, [])}}
        if _size(candidate) <= 6000:
            result = candidate
    return result


def _evaluation_row_parts(row, offset):
    """One signed position spans all arrays, while each displayed range is field-local."""
    summary = dict(row)
    arrays = {k: summary.pop(k) for k in ("terminals", "sales", "missing_intervals", "allocation_ids", "stock_lot_ids")
              if row.get(k)}
    if "cny" in row:
        cny = summary["cny"] = dict(row["cny"])
        for key in ("missing_at_ms", "fact_ids"):
            # Keep a small opening/closing pair inline. Intraday FX evidence
            # can grow as fast as the allocations even when the rate is absent.
            if len(cny.get(key, ())) > 2:
                arrays["cny." + key] = cny.pop(key)
                cny[key + "_count"] = len(arrays["cny." + key])
    if not arrays:
        raise AgentToolError("READ_ERROR", "scope_too_broad")
    if offset and "indicator" not in row:
        summary = {k: row[k] for k in ("fact_id", "open_event_id", "sample_id", "symbol", "account", "broker",
                                       "behavior", "opening_group", "currency", "strategy", "source_kind",
                                       "group_strategy", "leg") if k in row}
    for field, records in arrays.items():
        count = len(records)
        if offset >= count:
            offset -= count
            continue
        for right in range(min(count, offset + 40), offset, -1):
            portion = records[offset:right]
            if field.startswith("cny."):
                portion = {"cny": {**summary.get("cny", {}), field[4:]: portion}}
            else:
                portion = {field: portion}
            part = {"field": field, "offset": offset, "end_exclusive": right, "total": count}
            yield {**summary, **portion}, part, right == count and field == next(reversed(arrays))
        return
    raise AgentToolError("INPUT_ERROR", "cursor_invalidated")


def _page(data: dict[str, Any], state: dict[str, Any] | None, binding: str, *, byte_limit=5000) -> dict[str, Any]:
    rows = data["rows"]
    index = state["index"] if state else 0
    if type(index) is not int or not 0 <= index <= len(rows) or (state and rows and index == len(rows)):
        raise AgentToolError("INPUT_ERROR", "cursor_invalidated")
    body_cursor = state.get("body_cursor") if state else None
    if body_cursor is not None and (not isinstance(body_cursor, str) or not body_cursor or index >= len(rows)):
        raise AgentToolError("INPUT_ERROR", "cursor_invalidated")
    evaluation = data.get("basis") == "evaluation"
    offset = state.get("item_offset", 0) if state else 0
    if type(offset) is not int or offset < 0 or (offset and not evaluation) or (evaluation and body_cursor):
        raise AgentToolError("INPUT_ERROR", "cursor_invalidated")

    def result_for(end: int, fragment: dict[str, Any] | None = None, *, part=None, partial_row=None) -> dict[str, Any]:
        selected = [] if fragment else rows[index:end]
        if part:
            selected = [partial_row]
        result = {**data, "rows": selected,
                  "breakdowns": {data["group_by"]: selected} if data["view"] == "breakdowns" and not fragment else {},
                  "pagination": {k: v for k, v in data["pagination"].items() if k not in {"page_cursor", "next_cursor"}},
                  "coverage": {**data["coverage"], "status": "complete",
                               "complete_for": "point" if fragment else "requested_page",
                               "included_count": len(selected), "omitted_count": data["pagination"]["matched_count"] - len(selected)}}
        result.pop("continuation_status", None)
        if evaluation and data["view"] == "overview":
            # Budget the actual public keys together with the signed cursor.
            result["homepage"] = result.pop("rows")
            # The authenticated hash already travels in quality.input_digest.
            result.pop("source", None)
            result.pop("breakdowns", None)
        if fragment:
            result.update({name: fragment[name] for name in ("text", "body_range", "body_complete")})
        if part:
            result["row_page"] = part
            result["coverage"]["complete_for"] = "point"
        within_page = end < len(rows)
        has_more = within_page or data["pagination"]["has_more"]
        result["pagination"].update(returned_count=len(selected), has_more=has_more)
        result["coverage"]["has_more"] = has_more
        result["next_cursor"] = None
        if has_more:
            replay = data["pagination"]["page_cursor"] if within_page else data["next_cursor"]
            try:
                if not replay or (fragment and fragment.get("continuation_status")):
                    raise CursorError("continuation_unavailable")
                result["next_cursor"] = encode_cursor({
                    "kind": _KIND, "binding": binding, "page_cursor": replay,
                    "index": end if within_page else 0,
                    # An evaluation page never carries a text fragment. Older
                    # signed continuations with an explicit null still decode.
                    **({} if evaluation else {"body_cursor": (
                        fragment.get("next_cursor") if fragment and not fragment["body_complete"] else None)}),
                    **({"item_offset": offset + part["end_exclusive"] - part["offset"]} if part and end == index else {}),
                })
            except CursorError as exc:
                if exc.code != "continuation_unavailable":
                    raise AgentToolError("READ_ERROR", exc.code) from exc
                result["continuation_status"] = exc.code
                result["coverage"].update(status="partial", complete=False)
                if fragment:
                    result["body_complete"] = False
        # Evaluation clients consume the signed top-level cursor. Avoid sending a
        # second copy if it alone would push an entire currency off the page.
        if not evaluation or _size(result) + _size({"next_cursor": result["next_cursor"]}) <= byte_limit:
            result["pagination"]["next_cursor"] = result["next_cursor"]
        return result

    if body_cursor is None and not offset:
        for end in range(min(len(rows), index + 40), index, -1):
            result = result_for(end)
            if _size(result) <= byte_limit:
                return result
        if index == len(rows):
            result = result_for(index)
            if _size(result) <= byte_limit:
                return result
            raise AgentToolError("READ_ERROR", "scope_too_broad")
    if evaluation and data["view"] == "overview":
        # Do not split a currency into rows that look like separate totals.
        # On an unusually gap-heavy page, keep an example and the full count
        # per metric. The existing gaps query exposes all reasons.
        result = result_for(index + 1)
        home = _bounded_evaluation_home(rows[index])
        result["homepage"] = [home]
        result["detail"] = {**result["detail"], "gap_query": {"eval_view": "gaps"}}
        # Price the actual signed page. Daily gap samples are a preview only.
        # Their full count and the metric's evidence status always stay visible.
        intervals = home["risk"]["sharpe"].get("missing_intervals")
        while intervals and _size(result) > byte_limit:
            intervals.pop()
        if _size(result) > byte_limit:
            # Keep every value, warning, sample count and gap reason. A present
            # amount with an empty list of reasons needs no success marker.
            for group in ("capital_efficiency", "earnings", "behavior"):
                for field in home[group].values():
                    if not isinstance(field, dict):
                        continue
                    if field.get("missing_reasons") and field.get("status") == "paused_missing_evidence":
                        field.pop("status")
                    elif field.get("value") is not None and field.get("status") == "observed" and not field.get("missing_reasons"):
                        field.pop("status")
                        field.pop("missing_reasons", None)
        if _size(result) > byte_limit:
            # The signed report carries the currency and exact period already.
            # Never split the two fractions or remove their sample counts.
            for key in ("currency", "start_at_ms", "end_at_ms"):
                home["risk"]["sharpe"].pop(key, None)
        if _size(result) > byte_limit:
            _compact_breakdowns(home)
        if _size(result) > byte_limit:
            # On a dense overview keep the view once in detail and the
            # returned count and continuation flag once in pagination.
            result.pop("view")
            result["detail"] = {k: v for k, v in result["detail"].items() if v is not None and k != "count"}
            result["coverage"].pop("included_count")
            result["coverage"].pop("has_more")
            # Counts, disputed fees, both fractions and the signed continuation
            # stay on this page. Trim only empty previews and repeated success.
            coverage = _bounded_evaluation_home(result["quality"]["strategy_coverage"])
            result["quality"] = {**result["quality"], "strategy_coverage": coverage}
            for item in (home["risk"]["sharpe"], home["behavior"].get("estimated_stock_sale_fees"), coverage):
                if not isinstance(item, dict):
                    continue
                for key in ("missing_reasons", "missing_intervals"):
                    if item.get(key) == []:
                        item.pop(key)
                if item.get("value") is not None and item.get("status") == "observed":
                    item.pop("status")
        if _size(result) > byte_limit:
            # These rates share one sample warning and all three counts remain
            # visible. Preserve distinct statuses, including a zero denominator.
            quality = home["trade_quality"]
            if quality.get("sample_only"):
                for key in ("completed_win_rate", "current_profit_share", "open_impact_pp"):
                    if quality.get(key, {}).get("status") == "partial_warning":
                        quality[key].pop("status")
            ratio = home["risk"]["sharpe"]
            if ratio.get("missing_reasons") and ratio.get("status") == "paused_missing_evidence":
                ratio.pop("status")
            if home["capital_efficiency"].get("holding_days") is None:
                home["capital_efficiency"].pop("holding_days", None)
        if _size(result) <= byte_limit:
            return result
    if evaluation and data["view"] == "strategy" and not offset:
        # A strategy can repeat the same evidence gaps in the total and
        # components. Preview reasons as on the homepage, retaining counts.
        result = result_for(index + 1)
        result["rows"] = [_bounded_evaluation_home(rows[index])]
        result["detail"] = {**result["detail"], "gap_query": {"eval_view": "gaps"}}
        if _size(result) <= byte_limit:
            return result
    if evaluation:
        # Serialized fragments lose typed IDs and timestamps in model observation.
        # Only split complete records, never the JSON representation of a row.
        for row, part, complete in _evaluation_row_parts(rows[index], offset):
            result = result_for(index + int(complete), part=part, partial_row=row)
            if _size(result) <= byte_limit:
                return result
        raise AgentToolError("READ_ERROR", "scope_too_broad")
    raw = json.dumps(rows[index], ensure_ascii=False, sort_keys=True).encode("utf-8")
    max_chars = 4000
    while True:
        try:
            fragment = page_text(raw, relative_name=data["view"] + "/" + str(data["pagination"]["offset"] + index),
                                 resource="option_performance_report",
                                 scope={**data["scope"], "source_hash": data["source"]["content_hash"]},
                                 cursor=body_cursor, max_chars=max_chars)
        except CursorError as exc:
            raise AgentToolError("READ_ERROR", exc.code) from exc
        end = index + 1 if fragment["body_complete"] else index
        result = result_for(end, fragment)
        if _size(result) <= byte_limit:
            return result
        if max_chars == 1:
            raise AgentToolError("READ_ERROR", "scope_too_broad")
        max_chars = max(1, max_chars // 2)


def present_option_performance(
    payload: dict[str, Any], *, query: Callable[..., tuple[dict[str, Any], list[str], dict[str, Any]]]
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    if payload.get("basis") == "evaluation":
        return _present_evaluation(payload, query)
    if not any(name in payload for name in ("view", "group_by", "symbol", "limit", "cursor")):
        return query(payload)
    request = {name: value for name, value in payload.items() if name != "cursor"}
    binding = digest({"kind": _KIND, "query": request})
    try:
        state = decode_cursor(payload.get("cursor"), binding)
    except CursorError as exc:
        raise AgentToolError("INPUT_ERROR", exc.code) from exc
    if state:
        if (state.get("kind") != _KIND or not isinstance(state.get("page_cursor"), str)
                or not state["page_cursor"] or type(state.get("index")) is not int):
            raise AgentToolError("INPUT_ERROR", "cursor_invalidated")
        request["cursor"] = state["page_cursor"]
    data, warnings, meta = query(request)
    return (_summary(data) if data["view"] == "summary" else _page(data, state, binding)), warnings, meta


def _display_precision(item):
    """Avoid long fractional strings being masked as identifiers in the existing Bot redactor."""
    if isinstance(item, list):
        return [_display_precision(v) for v in item]
    if not isinstance(item, dict):
        return item
    result = {}
    for key, value in item.items():
        if (key in {"value", "elapsed_days", "holding_days", "capital_days", "daily_return", "segment_return"}
                and isinstance(value, str)
                and "." in value and len(value.rsplit(".", 1)[1]) > 9):
            value = format(Decimal(value), ".9f")
        result[key] = _display_precision(value)
    return result


def _bounded_evaluation_home(item):
    if isinstance(item, list):
        return [_bounded_evaluation_home(row) for row in item]
    if not isinstance(item, dict):
        return item
    result = {k: _bounded_evaluation_home(v) for k, v in item.items()}
    reasons = result.get("missing_reasons", ())
    if len(reasons) > 1:
        # Opening and closing fee gaps can coexist on one branch.
        preview = reasons[:1]
        if preview == ["actual_close_fee_missing"] and "actual_open_fee_missing" in reasons:
            preview.append("actual_open_fee_missing")
        result.update(missing_reason_count=len(reasons), missing_reasons=preview)
    return result


def _compact_breakdowns(home):
    """Trim duplicate summaries only on the bounded copy of a dense currency page."""
    behavior = home["behavior"]
    # The direction and documentary counts are the actual coverage shown on
    # this page. Preserve exclusions and conflicts, elide legacy duplicates.
    if behavior.get("verified_strategy_lots") == behavior["classified_lots"]:
        behavior.pop("verified_strategy_lots", None)
    for key in ("pending_strategy_lots", "unverified_execution_lots"):
        if not behavior.get(key):
            behavior.pop(key, None)
    # The strategy risk section has a single scope. Keep the exact member
    # list when it differs, along with the return source and all gap counts.
    ratio = home["risk"]["sharpe"]
    if ratio.get("strategy_scope") == "overall_option_strategy" and ratio.get("borrowed_from_account") is False:
        ratio.pop("strategy_scope")
        ratio.pop("borrowed_from_account")
    fee = behavior.get("estimated_stock_sale_fees")
    if fee and not fee.get("legacy_count"):
        fee.pop("legacy_count", None)
    income = home["earnings"]
    if income["pending_amount"].get("missing_reasons") == ["no_verified_contributions"]:
        income["pending_amount"] = {"value": None}
    groups = behavior["by_opening"]
    unlinked = groups.get("unlinked")
    if unlinked and not unlinked["lots"] and not unlinked["missing_lots"]:
        # No trade belongs to an unattached cash source. Keep the count,
        # missing count and withheld amount once, under its actual heading.
        for key in ("lots", "contracts", "open_contracts", "missing_lots", "net_pnl", "known_subtotal"):
            unlinked.pop(key, None)
        behavior["by_behavior"] = [r for r in behavior["by_behavior"]
            if r["behavior"] != "unclassified" or r["lots"] or r["missing_lots"]]
    paired = home.get("by_group", ())
    legs = [leg for item in paired for leg in item["legs"]]
    for part in [*groups.values(), *behavior["by_behavior"], *home["by_strategy"], *paired, *legs]:
        net = part.get("net_pnl")
        if net == {"value": None}:
            part.pop("net_pnl")  # only the labelled subtotal is available
        elif net:
            for key in ("known_subtotal", "verified_subtotal"):
                if part.get(key) == net:
                    part.pop(key)
        for key in ("net_pnl", "known_subtotal", "verified_subtotal"):
            value = part.get(key, {}).get("value")
            if isinstance(value, str) and value.partition(".")[2].isdigit():
                part[key]["value"] = value.rstrip("0").rstrip(".")
    # The two returns share their own denominator's gap on some dense
    # pages. Leave the value unavailable and keep that reason once per basis.
    capital = home["capital_efficiency"]
    for prefix in ("full", "holding"):
        average = capital[prefix + "_period_average"]
        rate = capital[prefix + "_period_return"]
        if rate["value"] is None and rate == average:
            capital[prefix + "_period_return"] = {"value": None}
    collateral = home["risk"]["collateral"]
    if collateral.get("first_observed_at_ms") is None:
        collateral.pop("first_observed_at_ms", None)
        collateral.pop("last_observed_at_ms", None)


def _order_totals(part):
    """One stock sale order may be priced only as a whole. Keep model pages bounded."""
    groups = part.get("order_adjustments")
    if not groups:
        return {}
    return {"order_adjustment": {"orders": len(groups), **{
        k: str(sum(Decimal(item[k]) for item in groups))
        for k in ("fee", "previously_charged", "increment")}}}


def _compact_orders(part):
    if "order_adjustments" not in part:
        return part
    return {**{k: v for k, v in part.items() if k != "order_adjustments"}, **_order_totals(part)}


def _opening_groups(behavior):
    """Cohorts have the report's period and currency. Details retain the full reasons."""
    groups = {}
    for name, part in behavior["by_opening"].items():
        if not part["sources"] and not part["lots"]:
            groups[name] = {"sources": 0}
            continue
        groups[name] = {key: part[key] for key in ("lots", "contracts", "open_contracts", "sources",
                                                     "missing_sources", "missing_lots")}
        for key in ("net_pnl", "known_subtotal", "withheld_amount"):
            if key in part:
                groups[name][key] = {"value": part[key]["value"]}
        groups[name].update(_order_totals(part))
        if part["unverified_execution_lots"]:
            groups[name]["unverified_execution_lots"] = part["unverified_execution_lots"]
    return groups


def _quality_summary(quality):
    summary = {k: v for k, v in quality.items() if k != "cycles"}
    for key in ("completed_win_rate", "current_profit_share", "open_impact_pp"):
        if key in summary:
            summary[key] = {k: v for k, v in summary[key].items() if k != "missing_reasons"}
    return summary


def _strategy_amounts(row):
    amounts = {k: {"value": row[k]["value"]} for k in ("net_pnl", "verified_subtotal")}
    if row.get("legs"):
        amounts["legs"] = [{"leg": leg["leg"], **_strategy_amounts(leg)} for leg in row["legs"]]
    return amounts


def _evaluation_home(row: dict) -> dict:
    earnings = row["earnings"]
    capital = row["capital_efficiency"]
    ratio = dict(row["risk"]["sharpe"])
    if "missing_intervals" in ratio:
        intervals = ratio["missing_intervals"]
        ratio.update(missing_interval_count=len(intervals), missing_intervals=intervals[:3])
    behavior = row["behavior"]
    summary = {k: behavior[k] for k in ("lots", "contracts", "open_contracts", "missing_lots", "known_subtotal",
                                       "net_pnl", "verified_strategy_lots", "pending_strategy_lots", "unverified_execution_lots",
                                       "classified_lots", "classified_contracts", "documented_lots", "documented_contracts",
                                       "disputed_pair_lots")}
    summary.update(by_opening=_opening_groups(behavior), sources=behavior["sources"], missing_sources=behavior["missing_sources"])
    summary.update(_order_totals(behavior))
    if behavior["estimated_stock_sale_fees"]:
        summary["estimated_stock_sale_fees"] = behavior["estimated_stock_sale_fees"]
    summary["by_behavior"] = [{**{k: item[k] for k in ("behavior", "lots", "contracts", "open_contracts", "missing_lots")},
                              **{k: {"value": item[k]["value"]} for k in ("net_pnl", "known_subtotal")}}
                              for item in behavior["by_behavior"]]
    return {"currency": row["currency"], "behavior": summary, "physical_accounts": row["physical_accounts"],
            **({"collateral_only": True} if row.get("collateral_only") else {}),
            "earnings": {key: earnings[key] for key in ("net_pnl", "verified_subtotal", "pending_amount",
                                                        "net_pnl_cny", "coverage")},
            "by_strategy": [{"strategy": group["strategy"], **_strategy_amounts(group)} for group in row["by_strategy"]],
            **({"by_group": [{"strategy": g["strategy"], **_strategy_amounts(g)} for g in row["by_group"]]}
               if row["by_group"] else {}),
            "risk": {"sharpe": ratio, "collateral": row["risk"]["collateral"]},
            "capital_efficiency": {k: capital[k] for k in ("elapsed_days", "holding_days", "full_period_average",
                "holding_period_average", "full_period_return", "holding_period_return", "allocated_return") if k in capital},
            "trade_quality": _quality_summary(row["trade_quality"])}


def _present_evaluation(payload, query):
    """Keep economic behavior, strategy identity and collateral distinct on bounded pages."""
    request = {name: value for name, value in payload.items() if name != "cursor"}
    # Bind the same evaluation request across direct, model and control calls.
    # The Bot injects a legacy false flag and makes the calendar default explicit.
    if request.get("include_rows") is False:
        request.pop("include_rows")
    if "window_kind" not in request:
        request.setdefault("period", "ytd")
    binding = digest({"kind": "evaluation", "request": request})
    try:
        state = decode_cursor(payload.get("cursor"), binding)
    except CursorError as exc:
        raise AgentToolError("INPUT_ERROR", exc.code) from exc
    replay = None
    replay_at = None
    if state:
        try:
            replay = json.loads(state["page_cursor"])
            if state["kind"] != _KIND or type(state["index"]) is not int or not isinstance(replay, dict):
                raise ValueError
            frozen = replay.get("period")
            if isinstance(frozen, list):
                fields = _CURRENT_PERIOD_FIELDS if len(frozen) == len(_CURRENT_PERIOD_FIELDS) else _SNAPSHOT_PERIOD_FIELDS
                frozen = replay["period"] = dict(zip(fields, frozen, strict=True))
            if "requested_at" in replay or (frozen and "snapshot_status" in frozen):
                replay_at = replay["requested_at"] if "requested_at" in replay else frozen["requested_end_at_ms"]
                if type(replay_at) is not int or replay_at <= 0:
                    raise ValueError
            elif frozen and frozen["freshness_status"] == "current":
                end_exclusive = frozen["effective_end_exclusive_at_ms"]
                if type(end_exclusive) is not int or end_exclusive <= 1:
                    raise ValueError
                replay_at = end_exclusive - 1
        except (TypeError, ValueError, KeyError) as exc:
            raise AgentToolError("INPUT_ERROR", "cursor_invalidated") from exc
    data, warnings, meta = query(request, now_ms=replay_at) if replay_at is not None else query(request)
    quality = data["quality"]
    if replay:
        if "requested_at" in replay:
            # Re-evaluate at the original clock and authenticate the entire
            # resulting window, including both valuation cutoffs and inclusion.
            if replay.get("digest") != digest([data["period"], quality["input_digest"]]):
                raise AgentToolError("INPUT_ERROR", "cursor_invalidated")
        elif (replay.get("digest") != quality["input_digest"]
              or (replay_at is not None and replay["period"] != data["period"])):
            raise AgentToolError("INPUT_ERROR", "cursor_invalidated")
        if replay.get("period"):
            data = {**data, "period": replay["period"]}
    detail = data["detail"]
    result = {k: data[k] for k in ("basis", "schema_version", "period", "scope", "primary_view")}
    result.update(quality={k: quality[k] for k in ("input_digest", "strategy_coverage", "supplemental_evidence")},
                  detail={k: v for k, v in detail.items() if k != "rows"})
    if quality.get("archive", {}).get("status") not in (None, "operator_bound", "not_applicable"):
        result["quality"]["archive"] = {"status": quality["archive"]["status"]}
    overview = detail["view"] == "overview"
    if overview:
        rows = _display_precision([_evaluation_home(row) for row in data["homepage"]])
        if not state and _size({**result, "homepage": rows}) <= 6000:
            return {**result, "homepage": rows}, warnings, meta
    elif detail["view"] == "behavior":
        rows = _display_precision([{**_compact_orders(row), "by_opening": _opening_groups(row),
                                    "components": {k: _compact_orders(v) for k, v in row["components"].items()}}
                                   for row in detail["rows"]])
    else:
        rows = _display_precision(detail["rows"])
    # Put metric gaps on the same signed timeline as missing trade sources.
    # Repeating every metric for every currency can exceed the tool budget
    # before even one source fits. Keep the two row types distinct on output.
    gaps = result["detail"].pop("metric_gaps", [])
    if gaps:
        result["detail"]["metric_gap_count"] = len(gaps)
        rows = rows + gaps
    # Same signed continuation and byte budget as other performance pages.
    # Reapply the original rolling request at its signed time. The source digest
    # binds the selected balance boundary and both actual endpoints. Converting
    # to a statement would change the last tick or admit the following book.
    period = data["period"]
    if "snapshot_status" in period:
        anchor = {"requested_at": period["requested_end_at_ms"], "digest": digest([period, quality["input_digest"]])}
    elif period["freshness_status"] == "current":
        anchor = {"requested_at": period["effective_end_exclusive_at_ms"] - 1,
                  "digest": digest([period, quality["input_digest"]])}
    else:
        anchor = {"period": None, "digest": quality["input_digest"]}
    replay = json.dumps(anchor, separators=(",", ":"))
    result.update(view=detail["view"], rows=rows, coverage={}, source={"content_hash": quality["input_digest"]},
                  pagination={"offset": 0, "matched_count": len(rows), "has_more": False, "page_cursor": replay})
    # Strategy summaries have no trade references that expand during redaction.
    budget = 6000 if overview or detail["view"] == "strategy" else 4980 if detail["view"] == "gaps" else 5000
    page = _page(result, state, binding, byte_limit=budget)
    if detail["view"] == "gaps":
        page["detail"]["metric_gaps"] = [r for r in page["rows"] if "indicator" in r]
        page["rows"] = [r for r in page["rows"] if "indicator" not in r]
    return page, warnings, meta
