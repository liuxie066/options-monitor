"""Build the period bridge for the evaluated strategy, independently of account P&L."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_quality import branch_rates, group_outcome
from domain.domain.performance.evaluation_risk import evaluate_strategy_sharpe, strategy_daily_scope, verified_strategy_activity
from domain.domain.performance.evaluation_window import window_matches
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_fx import ReportingCurrency
from src.application.performance.evaluation_scope import affects


_PRICE_ISSUES = {"book_mark_at_cutoff_missing", "valuation_fact_conflict", "supplemental_valuation_overrides_ledger"}


def _scale(row, count, total):
    return {**row, "value": str(number(row["value"]) * count / total)} if row["value"] is not None else dict(row)


def _intent(entry, lot):
    """Retain partial documentary coverage without splitting a direction or a vote."""
    proof = lot["intent"]
    if proof["attribution"] != "partial":
        return proof
    if (lot["assigned"] or len(lot["terminal_allocations"]) > 1
            or 0 < lot["contracts_open"] < lot["contracts_opened"]):
        return {**proof, "allocation_gap": "execution_share_allocation_unverified"}
    total = lot["contracts_opened"]
    known = proof["verified_contracts"]
    return {**proof, "allocations": [{"attribution": status, "contracts": count,
             **{k: _scale(entry[k], count, total) for k in ("value", "cny", "realized")}}
            for status, count in (("verified", known), ("pending", total - known))]}


def strategy_entries(snapshot, facts, period, projection, contributions, gaps, projection_issues):
    options = contributions["option_lots"]
    assigned = contributions["assigned_stock"]
    lots = {(scope_of(r), "option:" + r["lot_id"]): r for r in options}
    for stock in assigned["lots"]:
        for prefix in ("assigned:", "dividend:"):
            lots[scope_of(stock), prefix + stock["stock_lot_id"]] = stock
    fx = ReportingCurrency(snapshot, facts, {e.event_id: e for e in projection.effective_cash_events}, period, assigned["sales"])
    entries, original_rows = [], []
    for source in contributions["sources"]:
        key = scope_of(source), source["fact_id"] if isinstance(source["fact_id"], str) else None
        lot = None if "attribution" in source else lots.get(key)
        if lot is not None and not lot["period_active"]:
            continue
        if lot is None and "attribution" not in source:
            continue  # active stock and unlinked income remain account-only source facts
        parent = lot or source
        row = {**source, **{k: parent.get(k) for k in ("symbol", "open_event_id", "attribution", "attribution_reasons")}}
        if lot:
            if row["source_kind"] in ("option", "stock"):
                missing_at = [end for end in ("opening", "closing")
                              if _PRICE_ISSUES.intersection(lot[end + "_signed_value"]["missing_reasons"])]
                if missing_at:
                    row["missing_price_at"] = missing_at
            row["realized"] = lot["period_realized_pnl"] if row["source_kind"] != "dividend" else source["value"]
            if "stock_lot_id" in lot:
                row.update({k: lot[k] for k in ("stock_lot_id", "source_assignment_event_id", "assigned_at_ms",
                                               "assignment_price", "shares_opened", "shares_remaining")})
                if lot.get("unresolved_sale_at_ms"):
                    row["shares_remaining"] = None
                if row["source_kind"] == "stock":
                    row["sales"] = [{k: sale[k] for k in ("stock_event_id", "event_at", "shares")}
                                    for sale in fx.sales[lot["stock_lot_id"]]]
            else:
                row["contracts"] = lot["contracts_opened"]
                if "history_declaration" in lot:
                    row["history_declaration"] = lot["history_declaration"]
                row.update({k: lot[k] for k in ("attribution_sources", "opened_at_ms", "option_type", "strike",
                                               "expiration_ymd", "position_side", "multiplier")})
                row["terminals"] = [{k: terminal[k] for k in ("event_id", "allocation_id", "kind", "closed_at_ms",
                                                                 "contracts", "execution_gap") if k in terminal}
                                    for terminal in lot["terminal_allocations"] if period.contains(terminal["closed_at_ms"])]
        else:
            row["realized"] = source["value"]
        row["cny"] = fx.translate(row, lot)
        if lot and source["source_kind"] == "option":
            row["intent"] = _intent(row, lot)
            for field in ("declared_strategy", "classification_source", "opening_strategy"):
                if lot.get(field):
                    row[field] = lot[field]
        original_rows.append(row)
        entries.append(row)
    for gap in gaps:
        row = {**gap, "attribution_reasons": [], "value": metric(missing=gap["reasons"]),
               "cny": metric(missing=gap["reasons"]), "realized": metric(missing=gap["reasons"])}
        original_rows.append(row)
        if row["attribution"] != "excluded":
            entries.append(row)
    by_id = {lot["open_event_id"]: lot for lot in options}
    for row in original_rows:
        parent = by_id.get(row.get("open_event_id"))
        if parent:
            row.setdefault("intent", parent["intent"])
            if "group_strategy" in parent:
                row.update(leg=row["strategy"], group_strategy=parent["group_strategy"])
    # A bad active stock quote or unrelated physical account is never a strategy error.
    for issue in projection_issues:
        if issue["source_kind"] == "stock":
            continue
        entries.append({**issue, "strategy": "unattributed", "attribution": "pending",
                        "fact_id": "projection:" + issue["event_id"], "attribution_reasons": issue["reasons"],
                        "value": metric(missing=issue["reasons"]), "cny": metric(missing=issue["reasons"])})
    return entries, original_rows


def _total(rows, key="value"):
    return sum((number(r[key]["value"]) for r in rows if r[key]["value"] is not None), Decimal(0))


def contribution_subtotal(rows, key="value"):
    components = (r[key].get("verified_subtotal", r[key]) for r in rows)
    known = [number(component["value"]) for component in components if component["value"] is not None]
    if not known:
        return metric(missing=("no_verified_contributions",))
    return metric(sum(known, Decimal(0)), source_n=len(known))


def earnings(entries):
    verified = [r for r in entries if r["attribution"] == "verified"]
    pending = [r for r in entries if r["attribution"] in {"pending", "partial"}]
    missing = [reason for r in verified for reason in r["value"]["missing_reasons"]]
    missing.extend(reason for r in pending for reason in r["attribution_reasons"] + r["value"]["missing_reasons"])
    if pending:
        missing.append("strategy_ownership_pending")
    if not verified:
        missing.append("no_verified_contributions")
    realized_missing = [reason for r in verified for reason in r["realized"]["missing_reasons"]]
    cny_missing = [reason for r in verified for reason in r["cny"]["missing_reasons"]]
    component_rows = defaultdict(list)
    for row in verified:
        kind = row["source_kind"]
        if kind == "delivery":
            kind = "stock"
        component_rows[kind if kind in ("stock", "option", "dividend") else "other_net_income"].append(row)
    subtotal = contribution_subtotal(verified)
    return {"net_pnl": metric(_total(verified), missing=missing),
            "verified_subtotal": subtotal, "pending_amount": contribution_subtotal(pending) if pending else metric(status="not_applicable"),
            "net_pnl_cny": metric(_total(verified, "cny"), missing=missing + cny_missing),
            "verified_subtotal_cny": contribution_subtotal(verified, "cny"),
            "realized_including_income": metric(_total(verified, "realized"), missing=missing + realized_missing),
            "unrealized_change": metric(_total(verified) - _total(verified, "realized"), missing=missing + realized_missing),
            "components": {kind: metric(_total(rows), missing=[reason for r in rows for reason in r["value"]["missing_reasons"]])
                           for kind, rows in component_rows.items()},
            "coverage": {"verified_sources": len(verified), "pending_sources": len(pending),
                         "excluded_sources": len(entries) - len(verified) - len(pending),
                         "amounts_missing": sum(r["value"]["value"] is None for r in verified)}}


def account_source_groups(sources, entries, projection_issues, inventory_issues):
    """Account components include other trades. Managed ones reuse the exact split strategy facts."""
    grouped = defaultdict(list)
    unlinked = {"other", "active_stock", "unattributed"}
    for collection, account_only in ((sources, True), (entries, False)):
        for row in collection:
            if (row["strategy"] in unlinked) == account_only:
                grouped[(*scope_of(row), row["strategy"])].append(row)
    result, gaps = [], []
    for (account, broker, currency, strategy), rows in grouped.items():
        scope = account, broker, currency
        missing = []
        if affects(scope, projection_issues):
            missing.append("effective_trade_projection_conflict")
        if strategy == "csp" and affects(scope, inventory_issues):
            missing.append("assigned_stock_projection_unverified")
        if strategy in unlinked:
            period = metric(_total(rows), missing=[r for row in rows for r in row["value"]["missing_reasons"]])
            details = {}
        else:
            income = earnings(rows)
            period = income["net_pnl"]
            details = {"verified_subtotal": income["verified_subtotal"], "pending_amount": income["pending_amount"]}
        if missing:
            period = metric(missing=missing + period["missing_reasons"])
        result.append({"account": account, "broker": broker, "currency": currency, "strategy": strategy,
                       "period_pnl": period, **details})
        gaps.extend(period["missing_reasons"])
    if projection_issues:
        gaps.append("effective_trade_projection_conflict")
    if inventory_issues:
        gaps.append("assigned_stock_projection_unverified")
    return {"strategies": result, "strategy_coverage": metric(len(result), missing=gaps)}


def _by(rows, keys):
    grouped = defaultdict(list)
    for row in rows:
        group = tuple(row[k] for k in keys)
        if row.get("attribution") != "excluded" and all(group):
            grouped[group].append(row)
    return [{**dict(zip(keys, group)), "earnings": earnings(grouped[group])} for group in sorted(grouped)]


def _risk_scopes(scopes, bindings, currency, period, *, active, capital, series):
    """A bound account can have idle strategy capital even if it never traded."""
    result = set(scopes)
    for row in bindings:
        if row["currency"] != currency:
            continue
        member = row["account"], row["broker"]
        proof = row.get("strategy_exclusion")
        if (isinstance(proof, dict) and not row.get("_binding_conflict") and has_evidence_refs(row)
                and proof.get("verified") is True and proof.get("no_allocated_funds") is True
                and has_evidence_refs(proof) and window_matches(proof, start=period.effective_start_at_ms,
                    end=period.effective_end_exclusive_at_ms, balance_boundary=getattr(period, "balance_boundary", "before_events"))):
            if verified_strategy_activity(series, member=member, currency=currency, period=period):
                result.add(member)
                continue
            # Only an independent exclusion can remove a member. A verified
            # flat segment may coexist with it, a positive claim cannot.
            if member in result and member not in active and member in capital.scopes_for(currency):
                held = capital.returns(currency, {member}, metric(status="not_applicable"))["holding_days"]
                if held is not None and number(held) == 0:
                    result.discard(member)
            continue
        result.add(member)
    return result


def strategy_report(entries, *, facts, period, quality, capital, accounts, broker, bindings, allocation,
                    option_lots, collateral_currencies=()):
    """All drilldowns consume the same rows. A Wheel perspective never enters these sums."""
    currencies = {r["currency"] for r in entries if r["currency"]} | set(capital.currencies)
    # Discover candidate currencies before testing membership. A different
    # currency or a proven exclusion may account for a selected name.
    selected = set(accounts)
    bound = {row["account"] for row in bindings}
    independent = defaultdict(set)
    daily_returns = facts.get("strategy_daily_returns", [])
    for series in daily_returns:
        currency = series.get("currency")
        declared = strategy_daily_scope(series)
        if (currency and declared and series.get("strategy_scope") == "overall_option_strategy"
                and all(a in selected for a, _ in declared)
                and (not broker or all(b == broker for _, b in declared))
                and series.get("start_at_ms") == period.effective_start_at_ms
                and series.get("end_at_ms") == period.effective_end_exclusive_at_ms
                and series.get("balance_boundary", "before_events") == getattr(period, "balance_boundary", "before_events")):
            independent[currency].add(frozenset(declared))
    currencies.update(independent)
    currencies.update(allocation.currencies)
    currencies.update(r["currency"] for r in quality if r["currency"] and (r["sample_n"] or r["open_n"] or r["pending_n"]))
    overview = []
    dimensions = {"strategy": _by(entries, ("currency", "strategy")),
                  "symbol": _by(entries, ("currency", "symbol")),
                  "account": _by(entries, ("currency", "account", "broker"))}
    contributing = {r.get("open_event_id") for r in entries}
    for row in dimensions["strategy"]:
        lots = [lot for lot in option_lots if lot["open_event_id"] in contributing
                and lot["currency"] == row["currency"] and lot["strategy"] == row["strategy"]]
        row.update(lots=len(lots), contracts=sum(lot["contracts_opened"] for lot in lots),
                   documented_lots=sum(lot["intent"]["attribution"] == "verified" for lot in lots),
                   documented_contracts=sum(lot["intent"]["verified_contracts"] for lot in lots))
    grouped = [r for r in entries if r.get("group_strategy")]
    families = _by(grouped, ("currency", "group_strategy"))
    legs = _by(grouped, ("currency", "group_strategy", "leg"))
    for group in families:
        parts = [{"leg": leg["leg"], "net_pnl": leg["earnings"]["net_pnl"],
                  "verified_subtotal": leg["earnings"]["verified_subtotal"]} for leg in legs
                 if leg["currency"] == group["currency"] and leg["group_strategy"] == group["group_strategy"]]
        if parts:
            group["legs"] = parts
    for currency in sorted(currencies.union(collateral_currencies)):
        rows = [r for r in entries if r["currency"] in {currency, None, ""}]
        active = {(r["account"], r["broker"]) for r in rows if r["account"] and r["broker"] and r["attribution"] != "excluded"}
        scopes = active | capital.scopes_for(currency)
        risk_seed = scopes
        if not scopes and len(independent[currency]) == 1:
            declared = next(iter(independent[currency]))
            # Never let a series override a binding or supply an empty capital
            # segment. Without bindings, require proof for every selected name.
            names = {a for a, _ in declared}
            if names == selected:
                scopes = set(declared)
            if selected <= names | bound:
                risk_seed = {member for member in declared if member[0] not in bound}
        income = earnings(rows)
        risk_scopes = _risk_scopes(risk_seed, bindings, currency, period, active=active, capital=capital, series=daily_returns)
        allocated, derived = allocation.evaluate(risk_scopes, currency, rows)
        risk_scopes.update(allocation.exclusion_conflicts.get(currency, ()))
        ratio = evaluate_strategy_sharpe(daily_returns, facts.get("risk_free_rate_series", []), derived=derived,
            scopes=risk_scopes, currency=currency, start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
            reporting_timezone=period.reporting_timezone, balance_boundary=getattr(period, "balance_boundary", "before_events"))
        # A disputed pre-period release adds a scope to the occupation
        # check alone. It supplies neither earnings nor a daily series.
        scopes = scopes | capital.release_scopes(currency)
        if risk_scopes != scopes:
            ratio["physical_accounts"] = [{"account": a, "broker": b} for a, b in sorted(risk_scopes)]
        cycles = [r for r in quality if r["currency"] == currency and r["strategy"] in {"csp", "cc"}]
        unverified = {r["open_event_id"] for r in rows if r.get("open_event_id")
                      and r["attribution"] in {"pending", "partial"}}
        overview.append({"currency": currency, **({"collateral_only": True} if currency not in currencies else {}),
            "physical_accounts": [{"account": a, "broker": b} for a, b in sorted(scopes)],
            "earnings": income, "risk": {"sharpe": ratio},
            "capital_efficiency": {**capital.returns(currency, scopes, income["net_pnl"]), "allocated_return": allocated},
            "trade_quality": {**branch_rates(cycles, pending_attribution_lots=len(unverified)), "cycles": cycles},
            "by_group": [{"strategy": r["group_strategy"], "legs": r["legs"],
                          "net_pnl": r["earnings"]["net_pnl"],
                          "verified_subtotal": r["earnings"]["verified_subtotal"]} for r in families
                         if r["currency"] == currency],
            "by_strategy": [{"strategy": r["strategy"], "lots": r["lots"], "contracts": r["contracts"],
                             "net_pnl": r["earnings"]["net_pnl"],
                             "verified_subtotal": r["earnings"]["verified_subtotal"]} for r in dimensions["strategy"]
                            if r["currency"] == currency and r["strategy"] in {"csp", "cc", "long_call", "long_put"}]})
    for dimension, groups in dimensions.items():
        for row in groups:
            currency = row["currency"]
            if dimension == "account":
                scopes = {(row["account"], row["broker"])}
            else:
                scopes = {scope_of(r)[:2] for r in entries if r.get(dimension) == row[dimension]
                          and r["currency"] == currency and r["attribution"] != "excluded"}
                scopes.update(capital.release_scopes(currency, strategy=row.get("strategy"), symbol=row.get("symbol")))
            row["capital_efficiency"] = capital.returns(currency, scopes, row["earnings"]["net_pnl"],
                strategy=row.get("strategy"), symbol=row.get("symbol"))
            if dimension == "strategy" and row["strategy"] in {"csp", "cc"}:
                row["trade_quality"] = branch_rates([r for r in quality if r["currency"] == currency
                                                     and r["strategy"] == row["strategy"]])
    return overview, {**dimensions, "trade": entries}


def cycle_details(outcomes, *, strategy=None):
    """The page and the two rates share a completed/open decision and a net amount."""
    rows = []
    for outcome in outcomes:
        if strategy in {"csp_lc", "cc_lp"}:
            outcome = group_outcome(outcome, strategy)
            if not outcome or outcome["state"] in {"outside", "historical_unresolved"}:
                continue
        branch, fills, net = outcome["branch"], outcome["fills"], outcome["net"]
        state = outcome["state"]
        allocation_ids = [f["branch"]["sample_id"] for f in fills if f["branch"].get("sample_id")]
        paired = branch if "group_strategy" in branch and all(
            f["branch"].get("group_strategy") == branch["group_strategy"] for f in fills) else None
        rows.append({**{k: branch[k] for k in ("currency", "strategy", "account", "broker", "symbol", "open_event_id")},
                     **({k: paired[k] for k in ("leg", "group_strategy")} if paired else {}),
                     "status": "completed" if state == "closed" else state,
                     "stock_lot_ids": [s["stock_lot_id"] for f in fills for s in f["stocks"]],
                     "closed_cycle_pnl": net if state != "open" else metric(status="not_applicable"),
                     "current_cycle_pnl": net,
                     "opening_at_ms": min(f["branch"].get("cycle_opened_at_ms") or f["branch"]["opened_at_ms"] for f in fills),
                     "source_open_event_id": branch.get("cycle_source_open_event_id") or branch["open_event_id"],
                     "terminal_event_id": branch.get("terminal_close_event_id"), "sample_id": branch.get("sample_id"),
                     "contracts": sum(f["branch"]["sample_contracts"] for f in fills),
                     **({"allocation_ids": allocation_ids} if len(fills) > 1 else {}),
                     "completed_at_ms": outcome["at"] if state == "closed" else None})
    return rows


def _metric_gaps(overview):
    """Keep metric gaps separate from trades with an unknown owner or amount."""
    missing = []
    for row in overview:
        capital = row["capital_efficiency"]
        metrics = {"net_pnl": row["earnings"]["net_pnl"], "net_pnl_cny": row["earnings"]["net_pnl_cny"],
                   "strategy_sharpe": row["risk"]["sharpe"],
                   **{k: capital[k] for k in ("full_period_average", "holding_period_average",
                                               "full_period_return", "holding_period_return")}}
        if capital["allocated_return"]["missing_reasons"] != ["pool_history_missing"]:
            metrics["allocated_return"] = capital["allocated_return"]
        for key, value in metrics.items():
            if value["missing_reasons"]:
                item = {"currency": row["currency"], "indicator": key, "reasons": value["missing_reasons"]}
                if value.get("missing_intervals"):
                    item.update(missing_interval_count=len(value["missing_intervals"]),
                                missing_intervals=value["missing_intervals"])
                missing.append(item)
    return missing


def select_details(details, view, strategy, symbol, *, overview, sources):
    if view != "overview" and view not in details:
        raise ValueError("unsupported evaluation detail")
    if view == "overview" and (strategy or symbol):
        view = "trade"
    if view in ("behavior", "strategy", "symbol", "account", "capital") and (strategy or symbol):
        raise ValueError("detail selectors require individual rows")
    candidates = list(details.get(view, []))
    if view in {"trade", "gaps"}:
        # The custody record alone proves neither an assignment nor a strategy
        # claim. Expose it separately without adding it to pending option P&L.
        candidates.extend({**r, "attribution": "unattributed", "account_only": True,
                           "attribution_reasons": ["stock_origin_unverified"]}
                          for r in sources if r["strategy"] == "unattributed"
                          and r["source_kind"] == "stock" and r["fact_id"].startswith("stock:"))
    rows = [row for row in candidates if (not strategy or row.get("strategy") == strategy
            or row.get("group_strategy") == strategy)
            and (not symbol or row.get("symbol") == symbol)]
    metrics = {"metric_gaps": _metric_gaps(overview)} if view == "gaps" and not (strategy or symbol) else {}
    return {"view": view, "strategy": strategy, "symbol": symbol, "rows": rows, "count": len(rows), **metrics}
