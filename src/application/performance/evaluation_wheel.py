"""Bind verified Wheel metadata to canonical facts; never infer membership from a symbol."""
from domain.domain.performance.evaluation_window import precedes_cutoff
from collections import defaultdict
from decimal import Decimal

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event, parse_event_at_ms
from domain.domain.ledger.events import persisted_stock_settlement
from domain.domain.ledger.events import lot_id_for_open_event
from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_wheel import project_evaluation_wheel


def wheel_perspectives(metadata, **kwargs):
    unique, conflicts, results = {}, set(), []
    for row in metadata:
        if row.get("account") not in kwargs["accounts"] or (kwargs["broker"] and row.get("broker") != kwargs["broker"]):
            continue
        identity = row.get("wheel_instance_id")
        if not isinstance(identity, str) or not identity:
            results.append({"wheel_instance_id": identity, "coverage": metric(missing=("wheel_instance_identity_missing",))})
        elif identity in unique and unique[identity] != row:
            conflicts.add(identity)
        else:
            unique[identity] = row
    claims, claimants = defaultdict(Decimal), defaultdict(set)
    opens = {r.event_id: r for r in kwargs["projection"].effective_open_events}
    for identity, instance in unique.items():
        bindings = instance.get("option_bindings", [])
        if not isinstance(bindings, list) or any(not isinstance(row, dict) or
                not isinstance(row.get("open_event_id"), str) for row in bindings):
            conflicts.add(identity)
            continue
        for binding in bindings:
            opened = opens.get(binding.get("open_event_id"))
            if opened is not None and precedes_cutoff(kwargs["period"], opened.event_time_ms, kwargs["period"].effective_end_exclusive_at_ms):
                try:
                    claims[opened.event_id] += number(binding.get("contracts", opened.contracts))
                    claimants[opened.event_id].add(identity)
                except (ValueError, TypeError):
                    conflicts.add(identity)
    for event_id, amount in claims.items():
        if amount > opens[event_id].contracts:
            conflicts.update(claimants[event_id])
    for identity, instance in unique.items():
        try:
            if identity in conflicts:
                raise ValueError("conflicting Wheel instance metadata")
            results.extend(_wheel_perspectives([instance], **kwargs))
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            results.append({"wheel_instance_id": identity, "coverage": metric(missing=("wheel_instance_evidence_invalid",))})
    return results


def _wheel_perspectives(metadata, *, projection, option_lots, stock_lots, accounts, broker, period, stock_events, stock_event_times):
    opens = {r.event_id: r for r in projection.effective_open_events}
    cash_events = {r.event_id: r for r in projection.effective_cash_events}
    option_by_id = {r["open_event_id"]: r for r in option_lots}
    stock_by_id = {r["stock_lot_id"]: r for r in stock_lots}
    allocations = defaultdict(list)
    for row in projection.allocations:
        allocations[row.open_event_id].append(row)
    perspectives = []
    for instance in metadata:
        if instance.get("account") not in accounts or (broker and instance.get("broker") != broker):
            continue
        actions, missing, bound, financial_missing = [], [], {}, []
        bindings = instance.get("option_bindings", [])
        for binding in bindings:
            opened = opens.get(binding.get("open_event_id"))
            if opened is not None and not precedes_cutoff(period, opened.event_time_ms, period.effective_end_exclusive_at_ms):
                continue
            if opened is None:
                missing.append("wheel_opening_not_effective")
                continue
            key = opened.contract_key
            if (key.account != instance["account"] or key.broker != instance.get("broker")
                    or key.underlying_symbol != instance.get("symbol") or opened.currency != instance.get("currency")
                    or opened.position_side != "short" or key.option_type not in {"put", "call"}
                    or not has_evidence_refs(binding) or not binding.get("branch_id")):
                missing.append("wheel_binding_unverified")
                continue
            try:
                delivery = number(binding["delivery_shares_per_contract"])
                contracts = number(binding.get("contracts", opened.contracts))
                if delivery <= 0 or not 0 < contracts <= opened.contracts:
                    raise ValueError("invalid Wheel allocation")
                fraction = contracts / opened.contracts
            except (ValueError, KeyError, TypeError):
                missing.append("wheel_delivery_terms_missing")
                continue
            position_id = opened.event_id + ":" + binding["branch_id"]
            if position_id in bound:
                missing.append("wheel_binding_duplicate")
                continue
            bound[position_id] = binding
            if key.option_type == "put" and fraction != 1:
                financial_missing.append("wheel_partial_put_economics_unverified")
            source_put = binding.get("source_put_open_event_id")
            if key.option_type == "call":
                source_open = opens.get(source_put)
                source_stock = stock_by_id.get(binding.get("source_stock_lot_id"))
                if (source_open is None or source_stock is None or
                        source_stock["source_option_lot_id"] != lot_id_for_open_event(source_open)):
                    missing.append("wheel_call_source_stock_unverified")
                    continue
            source_branch = binding.get("source_branch_id", binding["branch_id"])
            put_position = (source_put + ":" + source_branch) if source_put else None
            base = {"open_event_id": opened.event_id, "position_id": position_id,
                    "branch_id": source_branch if key.option_type == "call" else binding["branch_id"], "fraction": str(fraction)}
            actions.append({**base, "kind": "put_open" if key.option_type == "put" else "call_open",
                            "quantity": str(contracts if key.option_type == "put" else contracts * delivery),
                            "source_round_open_event_id": put_position, "at_ms": opened.event_time_ms,
                            "sequence": 0, "fact_id": position_id + ":open"})
            for allocation in allocations[opened.event_id]:
                terminal = cash_events.get(allocation.close_event_id)
                if terminal is not None and not precedes_cutoff(period, terminal.event_time_ms, period.effective_end_exclusive_at_ms):
                    continue
                if terminal is None:
                    missing.append("wheel_terminal_fact_missing")
                    continue
                allocated = number(binding.get("terminal_contracts", {}).get(allocation.close_event_id,
                                   allocation.contracts if fraction == 1 else allocation.contracts * fraction
                                   if key.option_type == "call" else 0))
                if not 0 <= allocated <= allocation.contracts:
                    missing.append("wheel_terminal_allocation_conflict")
                    continue
                if allocated != allocation.contracts * fraction:
                    financial_missing.append("wheel_nonuniform_terminal_economics_unverified")
                if fraction != 1 and key.option_type == "put" and allocation.close_event_id not in binding.get("terminal_contracts", {}):
                    missing.append("wheel_partial_put_terminal_unverified")
                    continue
                if allocated == 0:
                    continue
                quantity = allocated if key.option_type == "put" else allocated * delivery
                assigned = allocation.close_type in {"assignment", "exercise"}
                if allocation.close_type in {"cause_pending", "unknown"}:
                    missing.append("wheel_terminal_cause_unverified")
                action = {**base, "quantity": str(quantity), "at_ms": terminal.event_time_ms, "sequence": 1,
                          "kind": ("put_assign" if key.option_type == "put" else "call_assign") if assigned else
                                  ("put_close" if key.option_type == "put" else "call_close"),
                          "fact_id": position_id + ":" + terminal.event_id, "shares": str(allocated * delivery)}
                actions.append(action)
                if not assigned:
                    continue
                settlement = persisted_stock_settlement(terminal.raw_payload.get("stock_settlement"))
                try:
                    shares, price = number(settlement["shares"]), number(settlement["price"])
                    side = "buy" if key.option_type == "put" else "sell"
                    verified = (settlement.get("side") == side and shares == terminal.contracts * delivery and price == key.strike
                                and (key.option_type == "put" or bool(binding.get("source_stock_lot_id"))))
                except (ValueError, KeyError, TypeError):
                    verified = False
                if verified:
                    settlement_at = parse_event_at_ms(settlement.get("event_time_ms", settlement.get("trade_time_ms")))
                    if settlement_at is None:
                        settlement_at = terminal.event_time_ms
                    settlement_at = max(settlement_at, terminal.event_time_ms)
                    stock_lot = assigned_stock_lot_id_for_event(terminal.event_id) if key.option_type == "put" else binding.get("source_stock_lot_id")
                    actions.append({**base, "position_id": position_id if key.option_type == "put" else put_position,
                        "kind": "stock_receive" if key.option_type == "put" else "stock_deliver",
                        "quantity": str(allocated * delivery), "fraction": str(allocated / allocation.contracts),
                        "stock_lot_id": stock_lot, "at_ms": settlement_at, "sequence": 2,
                        "fact_id": position_id + ":" + terminal.event_id + ":settlement"})
        stock_by_event = {r.get("stock_event_id"): r for r in stock_events}
        sold_claims = defaultdict(Decimal)
        sale_bindings = {str(sorted(row.items())): row for row in instance.get("stock_sale_bindings", [])}
        for sale_binding in sale_bindings.values():
            source_id = sale_binding.get("stock_event_id")
            if not precedes_cutoff(period, stock_event_times.get(source_id, 0), period.effective_end_exclusive_at_ms):
                continue
            sale = stock_by_event.get(sale_binding.get("stock_event_id"))
            if (sale is None or sale.get("account") != instance["account"] or sale.get("broker") != instance["broker"]
                    or sale.get("stock_lot_id") != sale_binding.get("stock_lot_id") or not has_evidence_refs(sale_binding)):
                missing.append("wheel_stock_sale_binding_unverified")
                continue
            shares = number(sale_binding["shares"])
            sold_claims[source_id] += shares
            if not 0 < shares or sold_claims[source_id] > number(sale["shares"]):
                missing.append("wheel_stock_sale_quantity_conflict")
                continue
            source_put = sale_binding["source_put_open_event_id"]
            actions.append({"open_event_id": source_put, "position_id": source_put + ":" + sale_binding["branch_id"],
                "branch_id": sale_binding["branch_id"], "kind": "stock_sale", "quantity": str(shares),
                "at_ms": sale["event_at"], "sequence": 2,
                "fact_id": sale["stock_event_id"] + ":" + source_put + ":" + sale_binding["branch_id"],
                "stock_lot_id": sale_binding["stock_lot_id"]})
        view = project_evaluation_wheel(actions, control_history=instance.get("control_history", []),
                                        at_ms=period.effective_end_exclusive_at_ms, include_cutoff=getattr(period, "balance_boundary", "before_events") == "after_events")
        if missing:
            view["coverage"] = metric(missing=missing + view["coverage"]["missing_reasons"])
        for round_ in view["rounds"]:
            amounts = {"period_pnl": Decimal(0), "cycle_pnl": Decimal(0)}
            gaps = {"period_pnl": [], "cycle_pnl": []}
            for identity, fraction in round_["option_allocations"].items():
                lot = option_by_id.get(identity)
                for output, source in (("period_pnl", "period_pnl"), ("cycle_pnl", "cycle_option_pnl")):
                    if lot is None or lot[source]["value"] is None:
                        gaps[output].append("wheel_option_economics_missing")
                    else:
                        amounts[output] += number(lot[source]["value"]) * number(fraction)
            for identity, fraction in round_["stock_allocations"].items():
                lot = stock_by_id.get(identity)
                for output, source in (("period_pnl", "period_stock_pnl"), ("cycle_pnl", "cycle_stock_pnl")):
                    if lot is None or lot[source]["value"] is None:
                        gaps[output].append("wheel_stock_economics_missing")
                    else:
                        amounts[output] += number(lot[source]["value"]) * number(fraction)
                    income_key = "period_income_pnl" if output == "period_pnl" else "cycle_income_pnl"
                    if lot is None or lot.get(income_key, {}).get("value") is None:
                        gaps[output].append("wheel_dividend_evidence_missing")
                    else:
                        amounts[output] += number(lot[income_key]["value"]) * number(fraction)
            for output in amounts:
                round_[output] = metric(amounts[output], missing=gaps[output] + view["coverage"]["missing_reasons"] + financial_missing)
            eligible = round_["closed"] and round_["cycle_pnl"]["value"] is not None
            round_["win_eligible"] = eligible
            round_["win"] = number(round_["cycle_pnl"]["value"]) > 0 if eligible else None
        perspectives.append({"wheel_instance_id": instance.get("wheel_instance_id"),
                             "account": instance["account"], "broker": instance.get("broker"),
                             "currency": instance.get("currency"), "included_in_account_strategy_sum": False, **view})
    return perspectives
