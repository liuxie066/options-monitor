"""Restated option period contribution from canonical effective trades and marks."""
import json

from domain.domain.performance.evaluation import metric, number


def evaluation_marks(snapshot, facts):
    marks = ([{**r, "_origin": "ledger"} for r in snapshot["performance_valuation_marks"]]
             + [{**r, "_origin": "supplement"} for r in facts.get("supplemental_valuation_marks", [])])
    limit = snapshot.get("valuation_limit_ms")
    if limit is not None:
        for mark in marks:
            at = mark.get("effective_at_ms")
            if type(at) in (int, float) and at > limit:
                # Retain the supersession link so an old price cannot reappear.
                mark["_after_request"] = True
    return marks


def strict_price(marks, *, instrument_key, at_ms, account, broker, balance_boundary="before_events", through_ms=None,
                 selected_marks=None):
    """Resolve revisions before cutoff selection, without supplementary overrides."""
    from domain.domain.option_position_identity import normalize_broker
    relevant = []
    for row in marks:
        if row.get("instrument_key") != instrument_key:
            continue
        try:
            raw = row.get("raw")
            if raw is None:
                if "raw_json" in row:
                    raw = json.loads(row["raw_json"])
                    raw = raw.get("raw", raw) if isinstance(raw, dict) else raw
                else:
                    raw = {}
            if not isinstance(raw, dict):
                raise ValueError("invalid mark metadata")
            owner = raw.get("account", row.get("account"))
            venue = raw.get("broker", row.get("broker"))
            if not isinstance(owner, str) or owner.strip().lower() != account or normalize_broker(venue) != normalize_broker(broker):
                continue
            if row.get("_invalid_fact"):
                raise ValueError("invalid persisted mark")
            relevant.append({**row, "raw": raw})
        except (TypeError, ValueError):
            return metric(missing=("valuation_fact_conflict",))
    if any(not isinstance(r.get("fact_id"), str) or not r["fact_id"]
           or (r.get("supersedes_fact_id") is not None and not isinstance(r["supersedes_fact_id"], str)) for r in relevant):
        return metric(missing=("valuation_fact_conflict",))
    native_ids = {r.get("fact_id") for r in relevant if r.get("_origin") == "ledger"}
    if any(r.get("_origin") == "supplement" and
           (r.get("fact_id") in native_ids or r.get("supersedes_fact_id") in native_ids) for r in relevant):
        return metric(missing=("supplemental_valuation_overrides_ledger",))
    replaced = {r.get("supersedes_fact_id") for r in relevant if r.get("supersedes_fact_id")}
    eligible = []
    try:
        for mark in relevant:
            if mark.get("fact_id") in replaced or mark.get("_after_request"):
                continue
            raw = mark["raw"]
            if raw.get("price_basis", mark.get("price_basis")) != "broker_book":
                continue
            mark_boundary = raw.get("balance_boundary", mark.get("balance_boundary", "before_events"))
            if mark_boundary not in {balance_boundary, "both"}:
                continue
            effective = mark.get("effective_at_ms")
            until = raw.get("valid_until_ms", mark.get("valid_until_ms"))
            if through_ms is not None and (type(until) is not int or until < through_ms):
                continue
            if effective == at_ms or (type(effective) is int and type(until) is int and effective <= at_ms < until):
                eligible.append(mark)
        if not eligible:
            return metric(missing=("book_mark_at_cutoff_missing",))
        if selected_marks is not None:
            selected_marks.extend(eligible)
        by_id = {}
        for mark in eligible:
            identity = mark.get("fact_id")
            price = number(mark.get("price", mark.get("price_text")))
            if price < 0 or not identity or (identity in by_id and by_id[identity] != price):
                raise ValueError("valuation identity conflict")
            by_id[identity] = price
        prices = set(by_id.values())
        return metric(prices.pop()) if len(prices) == 1 else metric(missing=("valuation_fact_conflict",))
    except (ValueError, TypeError):
        return metric(missing=("valuation_fact_conflict",))
