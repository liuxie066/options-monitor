"""Read economic branch identity from the effective fills after allocation validation."""
from domain.domain.performance.evaluation import number
from domain.domain.performance.evaluation_window import EvaluationWindow, precedes_cutoff
from domain.domain.symbol_identity import symbol_market
from domain.domain.trade_execution import (
    execution_identity_from_input, execution_source_identity_conflicts, futu_order_namespace_issue,
    legacy_open_execution_input_from_event, structured_deal_ids_from_ledger_event, structured_deal_keys_from_ledger_event,
)
from src.application.performance.evaluation_decisions import ExecutionEnvironmentConflict, event_physical_ref, execution_evidence
from src.application.performance.evaluation_stock_fees import sale_receipts


class _Conflict(ValueError):
    """Only internal reason codes may be exposed on an evaluation row."""


def _verify_fill(event, source, execution):
    raw = event.raw_payload
    if source in (None, {}):
        if raw.get("futu_account_id"):
            row = event.to_dict()
            legacy = legacy_open_execution_input_from_event(row)
            if (len(structured_deal_ids_from_ledger_event(row)) > 1
                    or execution_source_identity_conflicts(raw, legacy)):
                raise _Conflict("execution_identity_conflict")
        return
    if not execution and isinstance(source, dict) and source.get("price") is not None and number(source["price"]) != event.price:
        raise _Conflict("execution_price_conflict")
    if isinstance(source, dict) and source.keys() == {
            "broker_account_ref", "external_id_namespace", "external_execution_id"}:
        # Older rows may supply only the immutable identity. They carry no
        # additional price or quantity assertion and cannot prove an order.
        key = execution_identity_from_input(source)
        if not key or key != raw.get("execution_id") or execution_source_identity_conflicts(raw, source):
            raise _Conflict("execution_identity_conflict")
    elif not execution:
        if isinstance(source, dict):
            market = (source.get("instrument_ref") or {}).get("market")
            if market in ("US", "HK") and symbol_market(event.contract_key.underlying_symbol) not in (None, market):
                raise _Conflict("execution_market_conflict")
            if source.get("quantity") is not None and number(source["quantity"]) != event.contracts:
                raise _Conflict("execution_quantity_conflict")
        raise _Conflict("execution_input_conflict")
    elif execution_source_identity_conflicts(raw, execution):
        raise _Conflict("execution_input_conflict")


def _order(event, execution):
    raw = event.raw_payload
    source = raw.get("execution_input")
    try:
        physical = event_physical_ref(event, execution or source)
    except ExecutionEnvironmentConflict as exc:
        raise _Conflict("execution_environment_conflict") from exc
    except ValueError as exc:
        raise _Conflict("execution_physical_account_conflict") from exc
    if event.event_type in ("open", "close"):
        _verify_fill(event, source, execution)
    if isinstance(source, dict) and source.get("external_order_id") and not execution:
        raise ValueError("invalid order association")
    if not physical:
        return None, None
    order = execution.get("external_order_id") if execution else None
    namespace = execution.get("external_order_namespace") if execution else None
    for name in ("order_id", "external_order_id"):
        if raw.get(name) not in (None, ""):
            key = str(raw[name]).strip()
            if order and order != key:
                raise ValueError("conflicting order associations")
            order = key
    if raw.get("external_order_namespace"):
        if namespace and namespace != raw["external_order_namespace"]:
            raise ValueError("conflicting order namespaces")
        namespace = raw["external_order_namespace"]
    if not order:
        return physical, None
    if raw.get("futu_account_id") and not execution:
        # A delivery may carry a separate stock trade. It is never proof of
        # this option's order. Use the ledger's scoped aliases for the option.
        payload = {k: v for k, v in raw.items() if k != "stock_settlement"}
        identities = structured_deal_keys_from_ledger_event({**event.to_dict(), "raw_payload": payload})
        if len(identities) > 1 or futu_order_namespace_issue(payload):
            raise ValueError("unverified historical order association")
        if identities:
            namespace = "futu.order"
    if not isinstance(namespace, str) or not namespace:
        return physical, None
    return physical, (physical, namespace, order)


def branch_orders(events, physical_refs, allocations):
    """Opaque keys stay internal. Never merge on the date, symbol or price alone."""
    orders, physical, disputed = {}, {}, {}
    for event in events:
        if event.asset_type != "option" or event.event_type not in {"open", "close", "assignment", "expire_close", "exercise"}:
            continue
        try:
            execution, conflict = execution_evidence(event, allocated=True)
            if event.event_type not in ("open", "close") and conflict:
                # Stock delivery economics belong to the receipt verifier.
                execution, conflict = None, None
            owner, order = _order(event, execution)
            key = event.contract_key
            scope = key.account, key.broker, event.currency
            if owner:
                if scope in physical_refs and owner != physical_refs[scope]:
                    raise _Conflict("execution_physical_account_conflict")
                physical[event.event_id] = owner
            if order:
                # A broker order can contain a closing and a new opening fill.
                # Merge fills only within the same contract and position effect.
                orders[event.event_id] = (order, key, event.position_side, event.multiplier, event.event_type)
            if conflict:
                # The surviving part of a disputed order is a known subtotal,
                # never a complete economic branch on its own.
                disputed[event.event_id] = conflict
        except _Conflict as exc:
            disputed[event.event_id] = str(exc)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
            disputed[event.event_id] = "execution_identity_conflict"
    # Even without a binding file, two explicit, different real accounts
    # cannot prove an exit of the same position.
    for allocation in allocations:
        entry = physical.get(allocation.open_event_id)
        exit_id = allocation.close_event_id
        if entry and exit_id in physical and physical[exit_id] != entry:
            disputed[exit_id] = "execution_physical_account_conflict"
    return orders, physical, disputed


def option_execution_conflict(event, physical_refs, opening_physicals=()):
    """Return the conflict reason if the option event itself violates REAL or physical account scope."""
    raw = event.raw_payload
    try:
        owner = event_physical_ref(event, raw.get("execution_input"), include_receipt=False)
    except ExecutionEnvironmentConflict:
        return "execution_environment_conflict"
    except (ValueError, TypeError):
        return "execution_physical_account_conflict"
    if owner:
        key = event.contract_key
        scope = key.account, key.broker, event.currency
        if scope in physical_refs and owner != physical_refs[scope]:
            return "execution_physical_account_conflict"
        if any(opening and owner != opening for opening in opening_physicals):
            return "execution_physical_account_conflict"
    return None


def bind_branch_orders(branches, evidence):
    orders, physical, disputed = evidence
    for branch in branches:
        path = branch.get("chain_open_ids") or (branch["open_event_id"],)
        ids = (*path, *branch.get("roll_close_ids", ()), branch.get("terminal_close_event_id"))
        if disputed.keys() & set(ids) or len({physical[key] for key in ids if key in physical}) > 1:
            branch["order_disputed"] = True
        branch["branch_key"] = (branch["account"], branch["broker"], branch["currency"], branch["strategy"],
                                tuple(orders.get(key, key) for key in ids))


def prior_charge_evidence(snapshot, facts, bindings, assigned, period):
    """Recognize pre-window duplicate fees against native sales up to the same cutoff.

    The period preview is deliberately narrower. Reuse its matcher for lifetime
    claims, never its whole-order increments or private sale replacements.
    """
    income = facts.get("corporate_actions_and_income", ())
    if not any(r.get("kind") == "unattributed_fee" and r.get("source_open_event_id")
               and type(r.get("at_ms")) is int and precedes_cutoff(period, r["at_ms"], period.effective_start_at_ms)
               for r in income):
        return {}
    after = getattr(period, "balance_boundary", "before_events") == "after_events"
    lifetime = EvaluationWindow("observation" if after else "statement", 1, period.effective_end_exclusive_at_ms)
    _, matched, _, _ = sale_receipts(snapshot, facts, bindings, assigned, lifetime)
    return {(row["account"], row["broker"], row["currency"], row["fact_id"].strip()): row
            for old, row in zip(income, matched["corporate_actions_and_income"], strict=True)
            if old != row and isinstance(row.get("fact_id"), str)}
