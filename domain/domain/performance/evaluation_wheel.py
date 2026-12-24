"""Read-side Wheel lifecycle. Controls constrain reported permissions, never facts."""
from decimal import Decimal

from domain.domain.performance.evaluation import metric, number


def project_evaluation_wheel(actions, *, control_history=(), at_ms, include_cutoff=False):
    rounds, positions, seen = [], {}, {}
    conflicts = []

    def new_round():
        row = {"round_id": len(rounds) + 1, "branches": {}, "ever_stock": False,
               "partial_release": False, "closed": False, "exit_kind": None, "closed_at_ms": None,
               "option_allocations": {}, "stock_allocations": {}}
        rounds.append(row)
        return row

    def branch(round_, identity):
        return round_["branches"].setdefault(identity, {"put_contracts": Decimal(0), "stock_shares": Decimal(0),
            "call_shares": Decimal(0), "pending_receive": Decimal(0), "pending_deliver": Decimal(0)})

    def outstanding(round_):
        return any(any(value != 0 for value in b.values()) for b in round_["branches"].values())

    for action in sorted(actions, key=lambda row: (row["at_ms"], row["sequence"], row["fact_id"])):
        if action["at_ms"] > at_ms or (not include_cutoff and action["at_ms"] == at_ms):
            continue
        identity = action["fact_id"]
        if identity in seen:
            if seen[identity] != action:
                conflicts.append("wheel_fact_identity_conflict")
            continue
        seen[identity] = action
        kind, opening_id = action["kind"], action.get("position_id", action["open_event_id"])
        if kind in {"put_open", "call_open"}:
            if opening_id in positions:
                conflicts.append("wheel_position_rebound")
                continue
            if kind == "put_open":
                current = rounds[-1] if rounds else None
                if current is None or current["closed"] or (current["partial_release"] and current["ever_stock"]):
                    current = new_round()
            else:
                source_round = action.get("source_round_open_event_id")
                if source_round not in positions:
                    conflicts.append("wheel_call_stock_source_unverified")
                    continue
                current = positions[source_round][0]
            state = branch(current, action["branch_id"])
            quantity = number(action["quantity"])
            if quantity <= 0:
                conflicts.append("wheel_quantity_invalid")
                continue
            if kind == "put_open":
                state["put_contracts"] += quantity
            else:
                # The explicit stock allocation may be in a sibling branch of the same round.
                available = state["stock_shares"] - state["call_shares"] - state["pending_deliver"]
                if quantity > available:
                    conflicts.append("wheel_call_coverage_exceeds_stock")
                    continue
                state["call_shares"] += quantity
            positions[opening_id] = current, action["branch_id"]
            actual_open = action["open_event_id"]
            current["option_allocations"][actual_open] = str(
                number(current["option_allocations"].get(actual_open, "0")) + number(action["fraction"]))
        else:
            if opening_id not in positions:
                conflicts.append("wheel_opening_reference_missing")
                continue
            current, branch_id = positions[opening_id]
            state = branch(current, branch_id)
            quantity = number(action["quantity"])
            if quantity <= 0:
                conflicts.append("wheel_quantity_invalid")
                continue
            if kind in {"put_close", "put_assign"}:
                shares = number(action["shares"]) if kind == "put_assign" else None
                if shares is not None and shares <= 0:
                    conflicts.append("wheel_quantity_invalid")
                    continue
                if quantity > state["put_contracts"]:
                    conflicts.append("wheel_put_quantity_conflict")
                    continue
                state["put_contracts"] -= quantity
                if kind == "put_assign":
                    state["pending_receive"] += shares
            elif kind in {"call_close", "call_assign"}:
                if quantity > state["call_shares"]:
                    conflicts.append("wheel_call_quantity_conflict")
                    continue
                state["call_shares"] -= quantity
                if kind == "call_assign":
                    state["pending_deliver"] += quantity
            elif kind == "stock_receive":
                if quantity > state["pending_receive"]:
                    conflicts.append("wheel_receive_quantity_conflict")
                    continue
                state["pending_receive"] -= quantity
                state["stock_shares"] += quantity
                current["ever_stock"] = True
                stock_id = action["stock_lot_id"]
                current["stock_allocations"][stock_id] = str(
                    number(current["stock_allocations"].get(stock_id, "0")) + number(action["fraction"]))
            elif kind in {"stock_deliver", "stock_sale"}:
                # A stock sale is bound to its acquisition branch, not its Call branch.
                available = state["stock_shares"] - state["call_shares"] - state["pending_deliver"]
                if kind == "stock_deliver":
                    # Deliver the locked pending shares; ordinary sales cannot use them.
                    available += state["pending_deliver"]
                if kind == "stock_deliver" and action.get("stock_lot_id") not in current["stock_allocations"]:
                    conflicts.append("wheel_delivery_stock_lot_unverified")
                    continue
                if quantity > available or (kind == "stock_deliver" and quantity > state["pending_deliver"]):
                    conflicts.append("wheel_delivery_quantity_conflict")
                    continue
                state["stock_shares"] -= quantity
                if kind == "stock_deliver":
                    state["pending_deliver"] -= quantity
                current["exit_kind"] = "called_away" if kind == "stock_deliver" else "manual_exit"
                current["partial_release"] = outstanding(current)
            else:
                conflicts.append("wheel_action_unsupported")
            if current["ever_stock"] and not outstanding(current):
                current["closed"] = True
                current["closed_at_ms"] = action["at_ms"]
    control = "ACTIVE"
    for item in sorted(control_history, key=lambda r: r["at_ms"]):
        if item["at_ms"] > at_ms or (not include_cutoff and item["at_ms"] == at_ms):
            continue
        if item.get("state") not in {"ACTIVE", "PAUSED", "STOPPING", "STOPPED"}:
            conflicts.append("wheel_control_unverified")
        else:
            control = item["state"]
    if control in {"STOPPING", "STOPPED"}:
        for row in rounds:
            if not row["ever_stock"] and not outstanding(row):
                row["exit_kind"] = "put_only_closed"
        control = "STOPPING" if any(outstanding(r) for r in rounds) else "STOPPED"
    for row in rounds:
        for state in row["branches"].values():
            idle_shares = state["stock_shares"] - state["call_shares"]
            state["states"] = (["SETTLEMENT_PENDING"] if state["pending_receive"] or state["pending_deliver"] else
                               [label for active, label in ((state["put_contracts"] > 0, "PUT_OPEN"),
                                                            (idle_shares > 0, "STOCK_IDLE"),
                                                            (state["call_shares"] > 0, "CC_OPEN")) if active] or ["CASH_IDLE"])
            for key in tuple(state):
                if isinstance(state[key], Decimal):
                    state[key] = str(state[key])
    return {"control_state": control, "automatic_open_allowed": control == "ACTIVE",
            "automatic_roll_allowed": control == "ACTIVE", "rounds": rounds,
            "coverage": metric(len(rounds), missing=conflicts), "facts_processed": len(seen)}
