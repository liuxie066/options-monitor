"""Pure account evaluation. Missing source proof never means zero activity."""
from __future__ import annotations

from decimal import Decimal, DecimalException
from enum import Enum
from domain.domain.performance.evaluation_window import window_matches

DAY_MS = Decimal(86400000)


class EvaluationStatus(str, Enum):
    OBSERVED = "observed"
    PARTIAL_WARNING = "partial_warning"
    PAUSED = "paused_missing_evidence"
    NOT_APPLICABLE = "not_applicable"
    NOT_COVERED = "not_covered"
    OUT_OF_SCOPE = "out_of_scope"


def has_evidence_refs(row, field="evidence_refs"):
    refs = row.get(field)
    return isinstance(refs, list) and bool(refs) and all(isinstance(v, str) and v.strip() for v in refs)


def number(value) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError("finite decimal required")
    try:
        result = Decimal(str(value))
    except DecimalException as exc:
        raise ValueError("finite decimal required") from exc
    if not result.is_finite():
        raise ValueError("finite decimal required")
    return result


def metric(value=None, *, missing=(), status=None, **details):
    reasons = sorted(set(missing))
    if reasons:
        value = None
    return {"value": str(value) if isinstance(value, Decimal) else value,
            "status": status or (EvaluationStatus.PAUSED.value if reasons else EvaluationStatus.OBSERVED.value),
            "missing_reasons": reasons, **details}


def account_evaluation(facts, *, account, broker, currency, start, end, balance_boundary="before_events"):
    try:
        return _account_evaluation(facts, account=account, broker=broker, currency=currency, start=start, end=end,
                                   balance_boundary=balance_boundary)
    except (ValueError, DecimalException, KeyError, TypeError):
        return {key: metric(missing=("account_numeric_evidence_invalid",))
                for key in ("net_pnl", "twr", "annualized_twr")}


def _account_evaluation(facts, *, account, broker, currency, start, end, balance_boundary):
    """Input monetary amounts are already in this account's declared reporting currency.

    A proof covers exactly one account, currency and half-open event interval.
    Endpoint observations explicitly precede events at their millisecond.
    """
    def scoped(section):
        return [r for r in facts.get(section, []) if r.get("account") == account
                and r.get("broker") == broker and r.get("currency") == currency]

    missing = []
    after = balance_boundary == "after_events"
    in_window = lambda at: start < at <= end if after else start <= at < end
    if type(start) is not int or type(end) is not int or start >= end:
        raise ValueError("positive evaluation window required")
    observations = scoped("account_equity_observations")
    endpoints = []
    for at in (start, end):
        rows = [r for r in observations if r.get("at_ms") == at and r.get("net_equity_verified") is True
                and r.get("balance_boundary") == balance_boundary and has_evidence_refs(r)]
        if not rows or len({number(r["net_equity"]) for r in rows}) != 1:
            endpoints.append(None)
            missing.append("equity_endpoint_missing_or_conflicting")
        else:
            endpoints.append(number(rows[0]["net_equity"]))
    proofs = [r for r in scoped("cash_flow_completeness_proofs")
              if window_matches(r, start=start, end=end, balance_boundary=balance_boundary)
              and r.get("status") == "completeness_proven" and has_evidence_refs(r)]
    if not proofs:
        missing.append("external_flow_completeness_unproven")
    if not proofs or any(r.get("external_security_transfers") not in ("none", "present") for r in proofs):
        missing.append("security_transfer_status_unproven")
    transferred = any(r.get("external_security_transfers") == "present" for r in proofs)
    def window_rows(section):
        selected = []
        for row in scoped(section):
            if type(row.get("at_ms")) is not int:
                missing.append(f"{section}_time_unverified")
            elif in_window(row["at_ms"]):
                selected.append(row)
        return selected
    movements = window_rows("security_non_trade_movements")
    if any(type(r.get("external")) is not bool for r in movements):
        missing.append("security_movement_boundary_unverified")
    transferred = transferred or any(r.get("external") is True for r in movements)
    flows = window_rows("external_cash_flows")
    unique = {}
    for flow in flows:
        raw_identity = flow.get("fact_id")
        identity = raw_identity.strip() if isinstance(raw_identity, str) else ""
        if not identity or not has_evidence_refs(flow) or flow.get("boundary_verified") is not True:
            missing.append("external_flow_boundary_unverified")
            if not identity:
                continue
        if identity in unique and unique[identity] != flow:
            missing.append("external_flow_conflict")
        unique[identity] = flow
    flows = sorted(unique.values(), key=lambda r: (r["at_ms"], str(r.get("fact_id") or "").strip()))
    if transferred:
        result = metric(status="out_of_scope", missing=("external_security_transfer",))
        return {"net_pnl": result, "twr": result, "annualized_twr": result}
    if missing:
        result = metric(missing=missing)
        return {"net_pnl": result, "twr": result, "annualized_twr": result}
    initial, final = endpoints
    net_flow = sum((number(r["amount"]) for r in flows), Decimal(0))
    pnl = metric(final - initial - net_flow, currency=currency, external_net_flow=str(net_flow))
    current, factor = initial, Decimal(1)
    twr_missing = []
    # Same-time flows need a sequence proving intermediate balances, not ID sorting.
    if len({r["at_ms"] for r in flows}) != len(flows):
        twr_missing.append("same_time_flow_order_unverified")
    for flow in flows:
        if flow.get("equity_before") is None or flow.get("equity_after") is None:
            twr_missing.append("flow_cut_equity_missing")
            continue
        try:
            before, after = number(flow["equity_before"]), number(flow["equity_after"])
        except ValueError:
            twr_missing.append("flow_cut_equity_invalid")
            continue
        if after - before != number(flow["amount"]):
            twr_missing.append("flow_cut_equity_conflict")
        if current <= 0 or before <= 0 or after <= 0:
            twr_missing.append("nonpositive_segment_equity")
        else:
            factor *= before / current
        current = after
    if current <= 0 or final <= 0:
        twr_missing.append("nonpositive_segment_equity")
    if twr_missing:
        return {"net_pnl": pnl, "twr": metric(missing=twr_missing),
                "annualized_twr": metric(missing=twr_missing)}
    factor *= final / current
    twr = factor - 1
    days = Decimal(end - start) / DAY_MS
    try:
        annual = metric(factor ** (Decimal(365) / days) - 1) if factor > 0 else metric(status="not_applicable")
    except DecimalException:
        annual = metric(missing=("annualization_outside_numeric_range",))
    return {"net_pnl": pnl, "twr": metric(twr), "annualized_twr": annual,
            "elapsed_days": str(days), "short_term_annualization": days < 365}


def occupied_capital(segments, *, start, end, pnl):
    """Segments must partition the whole window; each physical asset appears once."""
    def unavailable(reason):
        return {"capital_days": None, "holding_days": None,
                "short_term_annualization": None,
                **{key: metric(missing=(reason,)) for key in ("full_period_average", "holding_period_average",
                    "full_period_return", "holding_period_return", "full_period_annualized_return", "holding_period_annualized_return")}}
    if type(start) is not int or type(end) is not int or start >= end:
        return unavailable("capital_window_invalid")
    cursor, total, held = start, Decimal(0), Decimal(0)
    for segment in sorted(segments, key=lambda r: r["start_at_ms"]):
        left, right = segment["start_at_ms"], segment["end_exclusive_at_ms"]
        if left != cursor or not left < right <= end:
            return unavailable("capital_interval_gap_or_overlap")
        assets = segment.get("assets")
        if not isinstance(assets, dict) or any(v is None for v in assets.values()):
            return unavailable("capital_valuation_missing")
        if any(number(v) < 0 for v in assets.values()):
            return unavailable("negative_asset_occupied_capital")
        amount = sum((number(v) for v in assets.values()), Decimal(0))
        if amount < 0:
            raise ValueError("negative occupied capital")
        duration = Decimal(right - left) / DAY_MS
        total += amount * duration
        held += duration if amount > 0 else 0
        cursor = right
    if cursor != end:
        return unavailable("capital_interval_gap_or_overlap")
    days = Decimal(end - start) / DAY_MS
    full = total / days
    active = total / held if held else None
    missing_pnl = (list(pnl.get("missing_reasons", [])) if isinstance(pnl, dict) else [])
    raw_pnl = pnl.get("value") if isinstance(pnl, dict) else pnl
    if raw_pnl is None:
        missing_pnl.append("strategy_period_pnl_missing")
    full_return = metric(number(raw_pnl) / full, missing=missing_pnl) if full and raw_pnl is not None else (
        metric(missing=missing_pnl) if missing_pnl else metric(status="not_applicable"))
    held_return = metric(number(raw_pnl) / active, missing=missing_pnl) if active and raw_pnl is not None else (
        metric(missing=missing_pnl) if missing_pnl else metric(status="not_applicable"))
    def annualized(result):
        return metric(number(result["value"]) * 365 / days, missing=result["missing_reasons"], status=result["status"]) if result["value"] is not None else dict(result)
    return {"capital_days": str(total), "holding_days": str(held),
            "full_period_average": metric(full),
            "holding_period_average": metric(active, status="observed" if held else "not_applicable"),
            "full_period_return": full_return, "holding_period_return": held_return,
            "full_period_annualized_return": annualized(full_return),
            "holding_period_annualized_return": annualized(held_return),
            "short_term_annualization": days < 365}
