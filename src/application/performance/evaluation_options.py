"""Option specialty metrics consume effective allocations and settled stock facts."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from domain.domain.ledger.cash_facts import cash_facts_for_trade_event
from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_quality import cycle_branches
from domain.domain.performance.evaluation_window import precedes_cutoff
from domain.domain.performance.models import StockInstrumentKey
from domain.domain.symbol_identity import symbol_market
from src.application.performance.evaluation_sources import evaluation_marks, strict_price
from src.application.performance.evaluation_holding_path import holding_paths


def option_specialties(snapshot, facts, *, projection, option_lots, stocks, period, accounts, broker, conflict, roll_links, branches=None):
    if conflict:
        return {"assignment_rates": [], "assigned_stock_risk": [], "stock_and_csp_breakeven": [], "cc_opportunity_cost": [],
                "coverage": metric(missing=("effective_trade_projection_conflict",)),
                "missing_indicators": {key: metric(missing=("effective_trade_projection_conflict",)) for key in ("08.1", "08.2", "08.3", "08.5")}}
    rates = defaultdict(lambda: {"ended": 0, "assigned": 0, "unknown": 0})
    for lot in option_lots:
        for terminal in lot["terminal_allocations"]:
            if not period.contains(terminal["closed_at_ms"]):
                continue
            values = rates[lot["option_type"], lot["position_side"], lot["currency"]]
            values["ended"] += terminal["contracts"]
            if terminal["kind"] in {"assignment", "exercise"}:
                values["assigned"] += terminal["contracts"]
            if terminal["kind"] in {"cause_pending", "unknown"}:
                values["unknown"] += terminal["contracts"]
    assignment_rates = [{"option_type": key[0], "position_side": key[1], "currency": key[2],
        "effective_terminated_contracts": value["ended"], "assigned_or_exercised_contracts": value["assigned"],
        "rate": metric(Decimal(value["assigned"]) / value["ended"], missing=("terminal_cause_unverified",) if value["unknown"] else ())}
        for key, value in rates.items()]
    marks = evaluation_marks(snapshot, facts)
    risk, breakeven = [], []
    branches = branches if branches is not None else cycle_branches(option_lots, roll_links)
    paths, recovery = holding_paths(snapshot, facts, stocks=[s for s in stocks if s["shares_remaining"]
        or (s["closed_at_ms"] is not None and period.contains(s["closed_at_ms"]))], branches=branches, period=period)
    for stock in stocks:
        if type(stock.get("assigned_at_ms")) is int and period.contains(stock["assigned_at_ms"]):
            price = strict_price(marks, instrument_key=StockInstrumentKey(stock["symbol"], stock["currency"]).instrument_key,
                at_ms=stock["assigned_at_ms"], account=stock["account"], broker=stock["broker"], balance_boundary="after_events")
            missing = list(price["missing_reasons"])
            if not stock["stock_settlement_fee_complete"]:
                missing.append("actual_stock_settlement_fee_missing")
            value = number(price["value"]) * number(stock["shares_opened"]) - number(stock["stock_cost_basis_total"]) if price["value"] is not None else None
            strike = number(stock["assignment_price"])
            loss_rate = metric(min(Decimal(0), number(price["value"]) / strike - 1)) if price["value"] is not None and strike > 0 else metric(missing=price["missing_reasons"] or ("assignment_strike_invalid",))
            loss_amount = metric(min(Decimal(0), number(price["value"]) - strike) * number(stock["shares_opened"])) if price["value"] is not None else metric(missing=price["missing_reasons"])
            risk.append({"stock_lot_id": stock["stock_lot_id"], "currency": stock["currency"],
                         "floating_loss_rate_at_assignment": loss_rate, "floating_loss_at_assignment": loss_amount,
                         "net_stock_pnl_at_assignment": metric(value, missing=missing),
                         **{k: v for k, v in paths.get(stock["stock_lot_id"], {}).items() if k.startswith("holding_worst")}})
        if not stock["shares_remaining"] and (stock["closed_at_ms"] is None or not period.contains(stock["closed_at_ms"])):
            continue
        option = [r for r in branches if r.get("terminal_close_event_id") == stock["source_assignment_event_id"]]
        amounts = [stock["cycle_stock_pnl"], stock["cycle_income_pnl"]] + [r["cycle_option_pnl"] for r in option]
        missing = [reason for amount in amounts for reason in amount["missing_reasons"]]
        if len(option) != 1:
            missing.append("csp_put_chain_ambiguous")
        value = sum((number(v["value"]) for v in amounts if v["value"] is not None), Decimal(0))
        price_at_end = strict_price(marks, instrument_key=StockInstrumentKey(stock["symbol"], stock["currency"]).instrument_key,
            at_ms=period.effective_end_exclusive_at_ms, account=stock["account"], broker=stock["broker"],
            balance_boundary=getattr(period, "balance_boundary", "before_events"))
        price_recovered = (metric(number(price_at_end["value"]) >= number(stock["stock_cost_basis_total"]) / number(stock["shares_opened"]),
            label="股价回到接股成本") if price_at_end["value"] is not None and stock["stock_settlement_fee_complete"] else
            metric(missing=price_at_end["missing_reasons"] + ([] if stock["stock_settlement_fee_complete"] else ["actual_stock_settlement_fee_missing"]), label="股价回到接股成本")) if stock["shares_remaining"] else metric(status="not_applicable", label="股价回到接股成本")
        if stock.get("unresolved_sale_at_ms"):
            price_recovered = metric(missing=("stock_sale_allocation_unverified",), label="股价回到接股成本")
        breakeven.append({"stock_lot_id": stock["stock_lot_id"], "currency": stock["currency"],
            "stock_current_breakeven": price_recovered,
            "csp_current_pnl_excluding_cc": metric(value, missing=missing) if stock["strategy"] == "csp" else metric(status="not_applicable"),
            **paths.get(stock["stock_lot_id"], {"first_stock_breakeven_days": metric(missing=("holding_path_unverified",)),
                                              "first_csp_breakeven_days": metric(missing=("holding_path_unverified",))})})
    comparisons = facts.get("corporate_actions_and_income", [])
    events = {r.event_id: r for r in projection.effective_cash_events}
    opportunities = []
    for allocation in projection.allocations:
        key = allocation.contract_key
        if (key.account not in accounts or (broker and key.broker != broker) or key.option_type != "call"
                or allocation.position_side != "short" or allocation.close_type != "assignment"
                or not period.contains(allocation.closed_at_ms)):
            continue
        sources = [r for r in comparisons if r.get("kind") == "cc_comparison" and r.get("source_trade_event_id") == allocation.close_event_id
                   and r.get("account") == key.account and r.get("broker") == key.broker and r.get("currency") == allocation.currency]
        missing, value = [], None
        try:
            if not sources or any(r != sources[0] for r in sources):
                raise ValueError("original expiry comparison evidence missing or conflicting")
            source = sources[0]
            at = source["expiry_at_ms"]
            market = symbol_market(key.underlying_symbol)
            if market not in {"HK", "US"}:
                raise ValueError("market calendar unproven")
            zone = ZoneInfo("Asia/Hong_Kong" if market == "HK" else "America/New_York")
            if (type(at) is not int or not precedes_cutoff(period, at, period.effective_end_exclusive_at_ms)
                    or datetime.fromtimestamp(at / 1000, zone).date().isoformat() != key.expiration_ymd
                    or source.get("expiry_cutoff_verified") is not True or not has_evidence_refs(source, "calendar_evidence_refs")
                    or source.get("income_paths_verified") is not True or not has_evidence_refs(source)):
                raise ValueError("original expiry or income paths unverified")
            price = strict_price(marks, instrument_key=StockInstrumentKey(key.underlying_symbol, allocation.currency).instrument_key,
                                 at_ms=at, account=key.account, broker=key.broker, balance_boundary="after_events")
            terminal = events[allocation.close_event_id]
            settlement = {f.fact_kind: f for f in cash_facts_for_trade_event(terminal)}
            cash, fee = settlement["stock_settlement_cash_gross"], settlement["stock_settlement_fee_cash"]
            if price["value"] is None or cash.amount is None or fee.amount is None or allocation.realized_pnl_net is None:
                raise ValueError("comparison valuation or actual fees missing")
            ratio = Decimal(allocation.contracts) / Decimal(terminal.contracts)
            shares = number(terminal.raw_payload["stock_settlement"]["shares"]) * ratio
            actual = (cash.amount + fee.amount) * ratio + allocation.realized_pnl_net + number(source["called_path_dividend_net"]) + number(source["called_path_interest_net"])
            held = shares * number(price["value"]) + number(source["hold_dividend_net"])
            value = held - actual
        except (ValueError, KeyError, TypeError, ArithmeticError, OSError):
            missing.append("cc_original_expiry_price_income_or_fee_evidence_missing")
        opportunities.append({"terminal_event_id": allocation.close_event_id, "currency": allocation.currency,
            "net_opportunity_cost": metric(value, missing=missing), "original_stock_cost_required": False,
            "deducted_from_account_pnl": False})
    observed_rates = [number(r["floating_loss_rate_at_assignment"]["value"]) for r in risk if r["floating_loss_rate_at_assignment"]["value"] is not None]
    mean_assignment = metric(sum(observed_rates) / len(observed_rates), sample_n=len(observed_rates),
        status="partial_warning" if len(observed_rates) != len(risk) else "observed") if observed_rates else metric(status="not_applicable" if not risk else None, missing=() if not risk else ("assignment_price_unverified",))
    return {"assignment_rates": assignment_rates, "assigned_stock_risk": risk, "stock_and_csp_breakeven": breakeven,
            "assignment_mean_floating_loss_rate": mean_assignment, "holding_paths": paths, "recovery_summary": recovery,
            "cc_opportunity_cost": opportunities, "roll_frequency": metric(missing=("roll_frequency_denominator_policy_unconfirmed",)),
            "coverage": metric(len(assignment_rates), missing=("effective_trade_projection_conflict",) if conflict else ())}
