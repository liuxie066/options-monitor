"""Verified occupation intervals, with physical and strategy views kept separate."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import has_evidence_refs, metric, number, occupied_capital
from domain.domain.trade_contract_identity import canonical_contract_symbol
from domain.domain.option_position_identity import normalize_broker
from src.application.performance.evaluation_capital import contract_delivery_size
from src.application.performance.evaluation_sources import evaluation_marks, strict_price
from domain.domain.performance.models import StockInstrumentKey

KINDS = {"execution_snapshot", "capital_segment", "capital_endpoint", "cross_broker_non_option_snapshot", "candidate_scenario"}


def _unique(rows):
    result = []
    for row in rows:
        if row not in result:
            result.append(row)
    return result


def occupation(row):
    if row.get("occupation_complete_verified") is not True or not has_evidence_refs(row):
        raise ValueError("occupation completeness missing")
    if not isinstance(row.get("assets"), list):
        raise ValueError("occupied assets missing")
    physical, strategies = {}, defaultdict(dict)
    for asset in row["assets"]:
        identity = asset.get("asset_id")
        amount = number(asset.get("occupied_value"))
        if not isinstance(identity, str) or not identity.strip() or identity in physical or amount < 0 or not has_evidence_refs(asset):
            raise ValueError("physical occupation duplicate or unverified")
        physical[identity] = amount
        exposures = asset.get("strategy_exposures", [])
        if not isinstance(exposures, list):
            raise ValueError("strategy occupation malformed")
        used = set()
        for exposure in exposures:
            strategy, value = exposure.get("strategy"), number(exposure.get("value"))
            if not isinstance(strategy, str) or not strategy or strategy == "wheel" or strategy in used or not 0 <= value <= amount:
                raise ValueError("strategy occupation invalid")
            strategies[strategy][identity] = value
            used.add(strategy)
        if not exposures:
            strategies["unattributed"][identity] = amount
    return physical, strategies


def _ratio(amount, equity):
    if equity is None:
        return metric(missing=("capital_net_equity_unverified",))
    return metric(amount / equity) if equity > 0 else metric(status="not_applicable")


def _equity(row):
    return number(row.get("net_equity")) if row.get("net_equity_verified") is True else None


def capital_history(facts, *, period, accounts, broker, projection_conflict=False):
    groups = defaultdict(list)
    bindings = {(r.get("account"), r.get("broker"), r.get("currency")) for r in facts.get("physical_account_bindings", [])
                if r.get("account") in accounts and (not broker or r.get("broker") == broker)}
    for row in facts.get("cross_broker_asset_snapshots", []):
        if row.get("account") in accounts and (not broker or row.get("broker") == broker):
            groups[row["account"], row["broker"], row["currency"]].append(row)
    results = []
    for scope in sorted(set(groups) | bindings):
        identity = dict(zip(("account", "broker", "currency"), scope))
        rows = groups[scope]
        raw_segments = _unique([r for r in rows if r.get("kind") == "capital_segment"
                               and type(r.get("start_at_ms")) is int and type(r.get("end_exclusive_at_ms")) is int
                               and r["start_at_ms"] < period.effective_end_exclusive_at_ms
                               and r["end_exclusive_at_ms"] > period.effective_start_at_ms])
        endpoints = _unique([r for r in rows if r.get("kind") == "capital_endpoint"
                            and r.get("at_ms") == period.effective_end_exclusive_at_ms
                            and r.get("balance_boundary", "before_events") == getattr(period, "balance_boundary", "before_events")])
        try:
            if projection_conflict or any(r.get("kind", "execution_snapshot") not in KINDS for r in rows):
                raise ValueError("capital source conflict")
            if any(r.get("kind") == "capital_segment" and
                   (type(r.get("start_at_ms")) is not int or type(r.get("end_exclusive_at_ms")) is not int) for r in rows):
                raise ValueError("capital interval invalid")
            segments, ratios, cash = [], [], []
            for row in sorted(raw_segments, key=lambda r: r["start_at_ms"]):
                if row.get("interval_complete_verified") is not True:
                    raise ValueError("capital interval proof missing")
                assets, _ = occupation(row)
                left, right = max(period.effective_start_at_ms, row["start_at_ms"]), min(period.effective_end_exclusive_at_ms, row["end_exclusive_at_ms"])
                segments.append({"start_at_ms": left, "end_exclusive_at_ms": right, "assets": assets})
                ratios.append((_ratio(sum(assets.values(), Decimal(0)), _equity(row)), right - left))
                cash.append(number(row["available_cash"]) if row.get("available_cash_verified") is True else None)
            denominator = occupied_capital(segments, start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms, pnl=None)
            history_missing = denominator["full_period_average"]["missing_reasons"]
            result = {**identity, "full_period_average": denominator["full_period_average"],
                      "holding_period_average": denominator["holding_period_average"], "capital_days": denominator["capital_days"],
                      "historical_peak": metric(max((sum(s["assets"].values(), Decimal(0)) for s in segments), default=Decimal(0)), missing=history_missing),
                      "minimum_available_cash": metric(min(cash) if cash and None not in cash else None,
                          missing=history_missing + (["continuous_available_cash_unverified"] if not cash or None in cash else [])),
                      "evidence_refs": [ref for row in raw_segments for ref in row.get("evidence_refs", [])]}
            if history_missing:
                average = peak = metric(missing=history_missing)
            elif any(v["status"] == "not_applicable" for v, _ in ratios):
                average = peak = metric(status="not_applicable")
            elif any(v["value"] is None for v, _ in ratios):
                average = peak = metric(missing=("capital_net_equity_unverified",))
            else:
                average = metric(sum((number(v["value"]) * duration for v, duration in ratios), Decimal(0)) /
                                 (period.effective_end_exclusive_at_ms - period.effective_start_at_ms))
                peak = metric(max(number(v["value"]) for v, _ in ratios))
            result.update(average_utilization=average, peak_utilization=peak)
            current = metric(missing=("capital_endpoint_unverified",))
            try:
                if endpoints:
                    if len(endpoints) != 1:
                        raise ValueError("capital endpoint conflict")
                    assets, _claims = occupation(endpoints[0])
                    current = _ratio(sum(assets.values(), Decimal(0)), _equity(endpoints[0]))
            except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
                current = metric(missing=("capital_endpoint_unverified",))
            result["current_utilization"] = current
            results.append(result)
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            results.append({**identity, **{key: metric(missing=("capital_interval_or_asset_evidence_invalid",)) for key in
                ("full_period_average", "holding_period_average", "historical_peak", "minimum_available_cash", "current_utilization", "average_utilization", "peak_utilization")}})
    return results


def portfolio_concentration(snapshot, facts, *, period, accounts, broker, projection, projection_conflict):
    groups = defaultdict(list)
    at = period.effective_end_exclusive_at_ms
    phase = getattr(period, "balance_boundary", "before_events")
    for row in facts.get("cross_broker_asset_snapshots", []):
        if (row.get("kind") == "cross_broker_non_option_snapshot" and row.get("account") in accounts
                and row.get("at_ms") == at and row.get("balance_boundary", "before_events") == phase):
            groups[row["account"], row["currency"]].append(row)
    results = []
    scopes = set(groups) | {(r["account"], r["currency"]) for r in facts.get("physical_account_bindings", []) if r.get("account") in accounts}
    for account, currency in sorted(scopes):
        rows = _unique(groups[account, currency])
        expected = {r["broker"] for r in facts.get("physical_account_bindings", []) if r.get("account") == account}
        expected.update(lot.contract_key.broker for lot in projection.lots
                        if lot.contract_key.account == account and
                        ((lot.asset_type == "option" and lot.contracts_open > 0)
                         or (lot.asset_type == "stock" and lot.shares_open is not None and lot.shares_open > 0)))
        observed = {r["broker"] for r in rows}
        missing = []
        if broker:
            missing.append("portfolio_scope_restricted_by_broker")
        if projection_conflict:
            missing.append("effective_trade_projection_conflict")
        if not expected or expected != observed:
            missing.append("portfolio_broker_scope_incomplete")
        denominator, stocks, prices, quantities = Decimal(0), defaultdict(Decimal), {}, defaultdict(Decimal)
        try:
            seen_brokers = set()
            for row in rows:
                if row["broker"] in seen_brokers or row.get("non_option_assets_complete_verified") is not True or not has_evidence_refs(row):
                    raise ValueError("non option snapshot conflict or incomplete")
                declared = row.get("declared_brokers")
                if (not isinstance(declared, list) or not all(isinstance(v, str) for v in declared)
                        or {normalize_broker(v) for v in declared} != expected):
                    raise ValueError("complete broker scope unproven")
                seen_brokers.add(row["broker"])
                ids = set()
                if not isinstance(row.get("assets"), list):
                    raise ValueError("non option assets missing")
                for asset in row["assets"]:
                    identity = asset.get("asset_id")
                    if not isinstance(identity, str) or not identity or identity in ids or not has_evidence_refs(asset):
                        raise ValueError("duplicate non option asset")
                    ids.add(identity)
                    kind = asset.get("asset_type")
                    if kind not in {"cash", "fund", "stock", "other"}:
                        raise ValueError("non option asset type unverified")
                    if asset.get("currency") == currency:
                        value = number(asset["value"])
                    elif (asset.get("reporting_value_verified") is True and asset.get("conversion_at_ms") == at
                          and has_evidence_refs(asset, "conversion_evidence_refs")):
                        value = number(asset["reporting_value"])
                    else:
                        raise ValueError("same cutoff conversion unverified")
                    denominator += value
                    if kind == "stock":
                        symbol = canonical_contract_symbol(asset.get("symbol"))
                        qty, price = number(asset["quantity"]), number(asset["reporting_unit_price"])
                        if not symbol or qty < 0 or price <= 0 or qty * price != value or (symbol in prices and prices[symbol] != price):
                            raise ValueError("physical stock value unverified")
                        stocks[symbol] += value
                        quantities[row["broker"], symbol] += qty
                        prices[symbol] = price
            if not rows:
                raise ValueError("non option assets absent")
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            missing.append("non_option_asset_or_conversion_evidence_invalid")
        symbols = set(stocks) | {lot.contract_key.underlying_symbol for lot in projection.lots
                                if lot.contract_key.account == account and lot.asset_type == "option" and lot.contracts_open > 0}
        symbols.update(canonical_contract_symbol(r.get("symbol")) for r in facts.get("cross_broker_asset_snapshots", [])
                       if r.get("kind") == "candidate_scenario" and r.get("account") == account and r.get("currency") == currency
                       and r.get("at_ms") == at and r.get("balance_boundary", "before_events") == phase
                       and isinstance(r.get("symbol"), str) and r["symbol"])
        positions = []
        for symbol in sorted(symbols):
            price_conflict = False
            if symbol not in prices:
                observations = [strict_price(evaluation_marks(snapshot, facts), instrument_key=StockInstrumentKey(symbol, currency).instrument_key,
                    at_ms=at, account=account, broker=owner, balance_boundary=phase) for owner in observed]
                quotes = {number(v["value"]) for v in observations if v["value"] is not None}
                price_conflict = len(quotes) > 1 or any(any("conflict" in reason or "overrides_ledger" in reason for reason in v["missing_reasons"]) for v in observations)
                if len(quotes) == 1 and not price_conflict:
                    prices[symbol] = next(iter(quotes))
            value = stocks[symbol]
            scenarios = []
            for side in ("put", "call"):
                obligations = [lot for lot in projection.lots if lot.contract_key.account == account and lot.asset_type == "option"
                    and lot.contract_key.underlying_symbol == symbol and lot.contract_key.option_type == side
                    and lot.position_side == "short" and lot.contracts_open > 0]
                candidates = _unique([r for r in facts.get("cross_broker_asset_snapshots", []) if r.get("kind") == "candidate_scenario"
                    and r.get("account") == account and r.get("currency") == currency and r.get("at_ms") == at
                    and r.get("balance_boundary", "before_events") == phase and canonical_contract_symbol(r.get("symbol")) == symbol
                    and r.get("option_type") == side])
                problem = list(missing)
                if price_conflict:
                    problem.append("scenario_valuation_conflict")
                changed_cash, shares, cash_by_broker, shares_by_broker = Decimal(0), Decimal(0), defaultdict(Decimal), defaultdict(Decimal)
                try:
                    for lot in obligations:
                        if lot.currency != currency or symbol not in prices:
                            raise ValueError("scenario currency or price unverified")
                        delivered = lot.contracts_open * contract_delivery_size(facts, lot.open_event_id)
                        cash_delta = (-1 if side == "put" else 1) * lot.contract_key.strike * delivered
                        changed_cash += cash_delta
                        shares += delivered
                        cash_by_broker[lot.contract_key.broker] += cash_delta
                        shares_by_broker[lot.contract_key.broker] += delivered
                    if side == "call" and any(qty > quantities[owner, symbol] for owner, qty in shares_by_broker.items()):
                        raise ValueError("existing call physical coverage insufficient")
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    problem.append("existing_assignment_scenario_evidence_missing")
                sign = 1 if side == "put" else -1
                price = prices.get(symbol)
                next_stock = value + sign * shares * price if price is not None else None
                next_total = denominator + changed_cash + sign * shares * price if price is not None else None
                existing = _scenario(next_stock, next_total, problem)
                existing["execution_cash_changes"] = {owner: str(v) for owner, v in cash_by_broker.items()}
                candidate = metric(status="not_applicable")
                if candidates:
                    try:
                        if len(candidates) != 1 or price is None:
                            raise ValueError("candidate identity conflict")
                        c = candidates[0]
                        if (c.get("candidate_verified") is not True or not has_evidence_refs(c) or c["broker"] not in expected
                                or type(c.get("contracts", 1)) is not int or c.get("contracts", 1) != 1):
                            raise ValueError("candidate unverified")
                        size, strike, premium = number(c["delivery_shares_per_contract"]), number(c["strike"]), number(c["net_premium"])
                        if size <= 0 or size != size.to_integral_value() or strike <= 0:
                            raise ValueError("candidate terms invalid")
                        if side == "call" and shares_by_broker[c["broker"]] + size > quantities[c["broker"], symbol]:
                            raise ValueError("candidate call coverage insufficient")
                        delta = (-1 if side == "put" else 1) * size * strike
                        candidate = _scenario(next_stock + sign * size * price, next_total + delta + sign * size * price + premium, problem)
                        cash_source = [r for r in facts.get("cross_broker_asset_snapshots", []) if r.get("kind", "execution_snapshot") == "execution_snapshot"
                            and r.get("account") == account and r.get("broker") == c["broker"] and r.get("currency") == currency
                            and r.get("at_ms") == at and r.get("balance_boundary", "before_events") == phase]
                        cash_source = _unique(cash_source)
                        if len(cash_source) != 1 or cash_source[0].get("cash_verified") is not True or not has_evidence_refs(cash_source[0]):
                            raise ValueError("candidate execution cash unverified")
                        e = cash_source[0]
                        if type(e.get("available_cash_excludes_frozen")) is not bool:
                            raise ValueError("cash semantics missing")
                        available, frozen_total = number(e["available_cash"]), number(e["csp_frozen_cash"])
                        if frozen_total < 0:
                            raise ValueError("frozen cash invalid")
                        free = available if e["available_cash_excludes_frozen"] else available - frozen_total
                        candidate["additional_csp_pressure"] = (metric(missing=problem) if problem else _ratio(size * strike, free)) if side == "put" else metric(status="not_applicable")
                        released = Decimal(0)
                        cash_problem = list(problem)
                        if side == "put" and frozen_total:
                            other_puts = [lot for lot in projection.lots if lot.asset_type == "option" and lot.position_side == "short"
                                and lot.contracts_open > 0 and lot.contract_key.account == account and lot.contract_key.broker == c["broker"]
                                and lot.currency == currency and lot.contract_key.option_type == "put" and lot.contract_key.underlying_symbol != symbol]
                            if other_puts:
                                breakdown = e.get("csp_frozen_by_symbol")
                                if e.get("frozen_breakdown_verified") is not True or not isinstance(breakdown, dict):
                                    cash_problem.append("symbol_frozen_collateral_breakdown_unverified")
                                else:
                                    amounts = {}
                                    for name, frozen_value in breakdown.items():
                                        canonical = canonical_contract_symbol(name)
                                        if canonical in amounts or number(frozen_value) < 0:
                                            raise ValueError("frozen breakdown invalid")
                                        amounts[canonical] = number(frozen_value)
                                    if sum(amounts.values(), Decimal(0)) != frozen_total or symbol not in amounts:
                                        cash_problem.append("symbol_frozen_collateral_breakdown_unverified")
                                    else:
                                        released = amounts[symbol]
                            elif shares_by_broker[c["broker"]] > 0:
                                released = frozen_total
                        candidate["execution_cash_after_assignment"] = metric(free + released + cash_by_broker[c["broker"]] + delta + premium, missing=cash_problem)
                        candidate["candidate_net_premium_count"] = 1
                    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
                        candidate = metric(missing=problem + ["candidate_scenario_evidence_missing"])
                scenarios.append({"option_type": side, "existing_same_side_assigned": existing, "with_candidate_assigned": candidate})
            positions.append({"symbol": symbol, "current": _scenario(value, denominator, missing), "scenarios": scenarios})
        results.append({"account": account, "currency": currency, "declared_brokers": sorted(expected), "observed_brokers": sorted(observed),
                        "missing_brokers": sorted(expected - observed), "coverage": metric(len(rows), missing=missing),
                        "non_option_net_assets": metric(denominator, missing=missing), "positions": positions})
    return results


def _scenario(stock, total, missing):
    ratio = metric(missing=missing) if missing or stock is None or total is None else _ratio(stock, total)
    return {"stock_value": metric(stock, missing=missing), "non_option_net_assets": metric(total, missing=missing),
            "investment_concentration": ratio, "assumptions": {"stock_price": "fixed_at_verified_cutoff", "future_delivery_fees": "not_estimated"}}


def portfolio_utilization(facts, *, period, accounts, broker, projection_conflict):
    results = []
    bindings = facts.get("physical_account_bindings", [])
    for account, currency in sorted({(r["account"], r["currency"]) for r in bindings if r.get("account") in accounts}):
        owners = {r["broker"] for r in bindings if r["account"] == account}
        source = [r for r in facts.get("cross_broker_asset_snapshots", []) if r.get("account") == account and r.get("currency") == currency]
        try:
            if broker or not owners:
                raise ValueError("portfolio capital scope restricted")
            histories = {owner: _unique([r for r in source if r.get("broker") == owner and r.get("kind") == "capital_segment"
                         and type(r.get("start_at_ms")) is int and type(r.get("end_exclusive_at_ms")) is int
                         and r["start_at_ms"] < period.effective_end_exclusive_at_ms and r["end_exclusive_at_ms"] > period.effective_start_at_ms]) for owner in owners}
            cuts = sorted({period.effective_start_at_ms, period.effective_end_exclusive_at_ms} |
                          {max(period.effective_start_at_ms, r["start_at_ms"]) for rows in histories.values() for r in rows} |
                          {min(period.effective_end_exclusive_at_ms, r["end_exclusive_at_ms"]) for rows in histories.values() for r in rows})
            combined = []
            def combine(rows, *, require_cash=True):
                assets, equity, cash = [], Decimal(0), Decimal(0)
                refs = []
                for row in rows:
                    occupation(row)
                    if row.get("net_equity_verified") is not True or (require_cash and row.get("available_cash_verified") is not True):
                        raise ValueError("portfolio equity or cash missing")
                    equity += number(row["net_equity"])
                    cash += number(row["available_cash"]) if require_cash else Decimal(0)
                    assets.extend({**asset, "asset_id": row["broker"] + ":" + asset["asset_id"]} for asset in row["assets"])
                    refs.extend(row["evidence_refs"])
                return {"account": account, "broker": "portfolio", "currency": currency, "assets": assets,
                        "occupation_complete_verified": True, "net_equity_verified": True, "net_equity": str(equity),
                        "available_cash_verified": True, "available_cash": str(cash), "evidence_refs": refs}
            for left, right in zip(cuts, cuts[1:]):
                rows = []
                for owner in owners:
                    cover = [r for r in histories[owner] if r["start_at_ms"] <= left and r["end_exclusive_at_ms"] >= right]
                    if len(cover) != 1 or cover[0].get("interval_complete_verified") is not True:
                        raise ValueError("portfolio capital interval gap or overlap")
                    rows.append(cover[0])
                combined.append({**combine(rows), "kind": "capital_segment", "start_at_ms": left,
                                 "end_exclusive_at_ms": right, "interval_complete_verified": True})
            endpoints = []
            for owner in owners:
                rows = _unique([r for r in source if r.get("broker") == owner and r.get("kind") == "capital_endpoint"
                                and r.get("at_ms") == period.effective_end_exclusive_at_ms
                                and r.get("balance_boundary", "before_events") == getattr(period, "balance_boundary", "before_events")])
                if len(rows) != 1:
                    break
                endpoints.append(rows[0])
            if len(endpoints) == len(owners):
                try:
                    combined.append({**combine(endpoints, require_cash=False), "kind": "capital_endpoint", "at_ms": period.effective_end_exclusive_at_ms,
                                     "balance_boundary": getattr(period, "balance_boundary", "before_events")})
                except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
                    pass  # Only current utilization depends on an endpoint; verified intervals stay usable.
            computed = capital_history({"cross_broker_asset_snapshots": combined}, period=period,
                accounts=[account], broker=None, projection_conflict=projection_conflict)
            results.append({**computed[0], "brokers": sorted(owners), "scope": "logical_account_all_brokers"})
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            results.append({"account": account, "currency": currency, "brokers": sorted(owners),
                            "coverage": metric(missing=("portfolio_capital_scope_or_interval_unverified",))})
    return results
