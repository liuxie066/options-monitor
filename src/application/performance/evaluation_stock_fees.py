"""Order receipts supplement a read-only inventory projection, never the ledger."""
from collections import Counter, defaultdict
from decimal import Decimal, DecimalException
import re

from domain.domain.assigned_stock import assigned_stock_sale_allocations
from domain.domain.money import MONEY_QUANTUM
from domain.domain.trade_execution import (
    execution_identity_from_input, execution_instant_milliseconds, execution_source_namespaces,
    normalize_persisted_execution_input,
)
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.performance.evaluation import has_evidence_refs, number
from domain.domain.performance.evaluation_window import precedes_cutoff
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.futu_position_book import evidence_digest as _digest
from src.application.performance.evaluation_attribution import scope_of
from src.application.performance.evaluation_custody import _binding_refs


_BAD = (ValueError, TypeError, KeyError, DecimalException, AttributeError)
_FUTU = normalize_broker("futu")


def _check(ok):
    if not ok:
        raise ValueError("stock_sale_receipt_unverified")


def _money(value, quantum=Decimal(".01")):
    amount = number(value)
    _check(amount >= 0 and amount == amount.quantize(quantum))
    return amount


def _scope(row):
    return row["account"], normalize_broker(row.get("broker")), normalize_currency(row.get("currency"))


def _orders(facts, refs, rejected):
    """Resolve revisions on order identity before testing any prices or amounts."""
    versions = defaultdict(list)
    for row in facts.get("settlement_confirmations", ()):
        if row.get("kind") != "stock_sale_order_fee":
            continue
        key = row.get("order_ref")
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            rejected["order_identity_missing"] += 1
            continue
        versions[key].append(row)
    for key, group in versions.items():
        if any(type(r.get("revision")) is not int or r["revision"] <= 0 for r in group):
            rejected["order_revision_invalid"] += 1
            continue
        top = max(r["revision"] for r in group)
        current = [r for r in group if r["revision"] == top]
        proof = current[0]
        if any(r != proof for r in current) or proof.get("withdrawn") or proof.get("revoked"):
            rejected["order_withdrawn_or_disputed"] += 1
            continue
        try:
            ref = refs.get(scope_of(proof))
            _check(ref and ref == proof["physical_account_ref"] and proof["broker"] == _FUTU
                   and proof["environment"] == "REAL" and proof["source"] == "broker_order_receipt"
                   and proof["status"] == "filled" and proof["side"] == "sell" and has_evidence_refs(proof))
        except _BAD:
            rejected["order_scope_unverified"] += 1
            continue
        yield proof


def _actual(row, amount):
    return {**row, "fees": str(amount), "fee_provenance": {
        "basis": "actual", "amount": str(amount), "source": "broker_order_receipt"}}


def _allocation_proof(fill, children, ref, total):
    """The parent receipt alone proves no distribution between multiple lots."""
    if len(children) == 1:
        child, = children
        _check(fill["lot_ref"] == _digest([ref, "lot", child["target_stock_lot_id"]]))
        if total is not None and "fee_amount" not in fill:
            return [total]
        if "fee_amount" in fill:
            _check(has_evidence_refs(fill))
            return [_money(fill["fee_amount"], MONEY_QUANTUM)]
        return None
    parts = fill["allocations"]
    _check(isinstance(parts, list) and len(parts) == len(children))
    amounts = []
    for child in children:
        matches = [p for p in parts if p["event_ref"] == _digest([ref, "sale", child["stock_event_id"]])]
        _check(len(matches) == 1)
        part, = matches
        _check(part["lot_ref"] == _digest([ref, "lot", child["target_stock_lot_id"]])
               and type(part["shares"]) is int and part["shares"] == child["shares"])
        if "fee_amount" in part:
            _check(has_evidence_refs(part))
            amounts.append(_money(part["fee_amount"], MONEY_QUANTUM))
    _check(not amounts or len(amounts) == len(children))
    if "fee_amount" in fill:
        # A parent-only receipt still has to reconcile when its children are unpriced.
        expected = sum(amounts) if amounts else total
        _check(expected is not None and expected == _money(fill["fee_amount"], MONEY_QUANTUM))
    return amounts or None


def _declared_ids(row, kind):
    """Check every declared order or fill identity, including the stored execution."""
    keys = (("order_id", "orderId", "orderID", "external_order_id") if kind == "order" else
            ("source_deal_id", "deal_id", "futu_deal_id", "external_execution_id"))
    data = row.get("execution_input")
    values = [row.get(k) for k in keys]
    if isinstance(data, dict):
        values.append(data.get(keys[-1]))
    return {str(v).strip() for v in values if v not in (None, "")}


def _verify_execution(row, ref, order_ref, deal_ref, currency, symbol):
    _check(all(_digest([ref, "order", key]) == order_ref for key in _declared_ids(row, "order")))
    _check(all(_digest([ref, "deal", key]) == deal_ref for key in _declared_ids(row, "deal")))
    _check(row.get("physical_account_ref", ref) == ref
           and all(row.get(k) in (None, "", "REAL") for k in ("trd_env", "environment"))
           and row.get("external_order_namespace") in (None, "", "futu.order")
           and execution_source_namespaces(row, row.get("execution_input")) <= {"futu.deal"})
    data = row.get("execution_input")
    if data is None:
        return
    _check(isinstance(data, dict) and not data.get("errors"))
    execution = normalize_persisted_execution_input(data, source_payload=row)
    account, instrument = execution["broker_account_ref"], execution["instrument_ref"]
    external = account["external_account_id"]
    _check(not execution["errors"] and account["broker_id"] == "futu" and account["environment"] == "REAL"
           and account["account_label"] in (None, row["account"])
           and account["broker_account_id"] == f"futu:REAL:{external}"
           and _digest(["futu", "REAL", external]) == ref
           and execution["external_id_namespace"] == "futu.deal"
           and execution["external_order_namespace"] in (None, "futu.order")
           and (not row.get("execution_id") or row["execution_id"] == execution_identity_from_input(execution))
           and execution["side"] == "sell" and execution["currency"] == currency
           and instrument["asset_type"] == "stock" and canonical_contract_symbol(instrument["symbol"]) == symbol
           and instrument["market"] == {"USD": "US", "HKD": "HK"}[currency]
           and number(execution["quantity"]) == row["shares"] and number(execution["price"]) == number(row["price"])
           and execution_instant_milliseconds(execution["occurred_at_utc"]) == row["trade_time_ms"])


def verify_native_sale(row, ref, currency, symbol):
    """Cross-check a parent fill without requiring a supplemental order receipt."""
    def identity(kind):
        ids = _declared_ids(row, kind)
        _check(len(ids) <= 1)
        return _digest([ref, kind, next(iter(ids))]) if ids else None
    _verify_execution(row, ref, identity("order"), identity("deal"), currency, symbol)


def _validate_order(proof, rows, projected, period):
    scope, ref = scope_of(proof), proof["physical_account_ref"]
    fee = _money(proof["fee_amount"])
    components, fills = proof["fee_components"], proof["fills"]
    _check(isinstance(components, list) and components and isinstance(fills, list) and fills)
    _check(all(isinstance(c["kind"], str) and c["kind"].strip() for c in components)
           and len({c["kind"] for c in components}) == len(components)
           and sum(_money(c["amount"]) for c in components) == fee)
    # Check the *whole* order, even when some fills are after the selected cutoff.
    same_account = [r for r in rows if r.get("account") == scope[0] and normalize_broker(r.get("broker")) == scope[1]]
    expected = {r["stock_event_id"] for r in same_account if any(
        _digest([ref, "order", key]) == proof["order_ref"] for key in _declared_ids(r, "order"))}
    parents, members, copies = set(), {}, {}
    targets, allocated = {}, {}
    known, quantity = Decimal(0), 0
    native = []
    for fill in fills:
        matches = [r for r in same_account if any(
            _digest([ref, "deal", key]) == fill["deal_ref"] for key in _declared_ids(r, "deal"))]
        _check(len(matches) == 1)
        row, = matches
        _verify_execution(row, ref, proof["order_ref"], fill["deal_ref"], proof["currency"], proof["symbol"])
        name = row["stock_event_id"]
        _check(name not in parents and _scope(row) == scope and fill["event_ref"] == _digest([ref, "sale", name])
               and row["event_type"] == "sale" and row["side"] == "sell"
               and canonical_contract_symbol(row["symbol"]) == proof["symbol"]
               and (not row.get("futu_account_id") or _digest(["futu", "REAL", str(row["futu_account_id"])]) == ref)
               and type(fill["trade_time_ms"]) is int and row["trade_time_ms"] == fill["trade_time_ms"]
               and period.contains(row["trade_time_ms"]) and type(fill["shares"]) is int
               and fill["shares"] == row["shares"] > 0 and number(row["price"]) == number(fill["price"]) > 0)
        parents.add(name)
        quantity += row["shares"]
        children = assigned_stock_sale_allocations(row)
        amounts = _allocation_proof(fill, children, ref, fee if len(fills) == 1 else None)
        targets[name] = {c["stock_event_id"] for c in children}
        for child_index, child in enumerate(children):
            sale_id = child["stock_event_id"]
            sales = projected.get((scope, sale_id), ())
            _check(len(sales) == 1 and sale_id not in members)
            sale, = sales
            _check(sale["stock_lot_id"] == child["target_stock_lot_id"] and sale["shares"] == child["shares"]
                   and sale["event_at"] == row["trade_time_ms"] and number(sale["price"]) == number(row["price"]))
            if sale["fee_basis"] == "actual":
                native.append(_money(sale["fees"], MONEY_QUANTUM))
                allocated[sale_id] = native[-1]
                _check(amounts is None or amounts[child_index] == native[-1])
            else:
                _check(sale["fee_basis"] in ("estimated", "missing")
                       and (child.get("fee_provenance") or {}).get("basis") != "actual")
                if amounts is not None:
                    allocated[sale_id] = amounts[child_index]
            members[sale_id] = sale
            targets[sale_id] = {sale_id}
        if amounts is not None:
            item = _actual(row, sum(amounts))
            if "sale_allocations" in row:
                item["sale_allocations"] = [_actual(c, f) for c, f in zip(children, amounts, strict=True)]
                assigned_stock_sale_allocations(item)
            copies[name] = item
            known += sum(amounts)
    _check(expected <= parents and type(proof["filled_shares"]) is int and proof["filled_shares"] == quantity)
    _check(not copies or (copies.keys() == parents and known == fee))
    if native:
        _check(len(native) == len(members) and sum(native) == fee)
        copies.clear()
    return {"scope": scope, "order": proof["order_ref"], "fee": fee, "members": members, "native": bool(native),
            "physical": ref, "parents": parents, "targets": targets, "allocated": allocated, "copies": copies}


def _native_orders(rows, projected, period, refs, seen):
    """Native sale allocations already in inventory need no second receipt."""
    grouped = defaultdict(list)
    for row in rows:
        if row.get("event_type") != "sale":
            continue
        try:
            scope = _scope(row)
            physical = refs[scope]
            if scope[1] != _FUTU:
                continue
            for key in _declared_ids(row, "order"):
                order = _digest([physical, "order", key])
                if order not in seen:
                    grouped[scope, order].append(row)
        except _BAD:
            continue
    for (scope, order), parents in grouped.items():
        physical = refs[scope]
        targets, amounts = {}, {}
        complete = True
        for row in parents:
            # A native fill was charged when it executed, even if an expense
            # statement books it in a later window. Only use the end projection
            # for matching. New order amounts still require all fills in-window.
            try:
                _check(row.get("futu_account_id")
                       and precedes_cutoff(period, row["trade_time_ms"], period.effective_end_exclusive_at_ms)
                       and _digest(["futu", "REAL", str(row["futu_account_id"])]) == physical)
                deal, = _declared_ids(row, "deal")
                _verify_execution(row, physical, order, _digest([physical, "deal", deal]),
                                  scope[2], canonical_contract_symbol(row["symbol"]))
                current = {}
                for child in assigned_stock_sale_allocations(row):
                    key = child["stock_event_id"]
                    sale, = projected[scope, key]
                    _check(sale["fee_basis"] == "actual" and key not in amounts
                           and sale["stock_lot_id"] == child["target_stock_lot_id"])
                    current[key] = _money(sale["fees"], MONEY_QUANTUM)
            except _BAD:
                complete = False
                continue
            amounts.update(current)
            targets[row["stock_event_id"]] = set(current)
            targets.update({key: {key} for key in current})
        if amounts:
            yield {"scope": scope, "physical": physical, "order": order, "native": True, "targets": targets,
                   "parents": {r["stock_event_id"] for r in parents}, "allocated": amounts, "members": amounts,
                   "fee": sum(amounts.values()) if complete else None, "copies": {}}


def _expense_coverage(order, income, period):
    """Resolve all overlaps by identity before considering any claimed amount."""
    indices, owners = defaultdict(set), defaultdict(set)
    conflicts = set()
    invalid = False
    for i, row in enumerate(income):
        if row.get("kind") != "unattributed_fee" or scope_of(row) != order["scope"]:
            continue
        source = row.get("source_event_id")
        linked = isinstance(source, str) and source in order["targets"]
        if not linked and row.get("order_ref") != order["order"]:
            continue
        if order["native"]:
            if type(row.get("at_ms")) is int and not period.contains(row["at_ms"]):
                continue
            if not linked and source is not None and order["fee"] is None:
                continue  # A sibling without a native charge may have its own expense.
        if not (row.get("order_ref", order["order"]) == order["order"]
                and (linked or source is None)
                and row.get("physical_account_ref", order["physical"]) == order["physical"]
                and row.get("environment", "REAL") == "REAL" and row.get("trd_env", "REAL") == "REAL"
                and (not row.get("futu_account_id")
                     or _digest(["futu", "REAL", str(row["futu_account_id"])]) == order["physical"])
                and type(row.get("at_ms")) is int and period.contains(row["at_ms"])
                and row.get("amount_verified") is True and has_evidence_refs(row)
                and isinstance(row.get("fact_id"), str) and row["fact_id"].strip()
                and type(row.get("already_included")) is bool):
            invalid = True
            continue
        if row["already_included"]:
            continue
        identity = row["fact_id"].strip()
        if indices[identity] and income[next(iter(indices[identity]))] != row:
            conflicts.add(identity)
        indices[identity].add(i)
        for key in order["targets"].get(source, order["members"].keys()):
            owners[key].add(identity)
    for identities in owners.values():
        if len(identities) > 1:
            conflicts.update(identities)
    return indices, conflicts, invalid


def _attached_expenses(order, income, period, disputed, rejected):
    """Reject disputed supplements together, but retain disjoint native matches."""
    claims, conflicts, invalid = _expense_coverage(order, income, period)
    matched = set()
    total = Decimal(0)
    for identity, indices in claims.items():
        if identity in conflicts:
            disputed.update(indices)
            continue
        row = income[next(iter(indices))]
        try:
            amount = _money(row["amount"], MONEY_QUANTUM)
            if order["allocated"]:
                source = row.get("source_event_id")
                # An order-only statement may overlap a known partial charge.
                _check(source is not None or order["fee"] is not None)
                legacy_total = ("order_ref" not in row and len(claims) == 1
                                and source in order["parents"] and amount == order["fee"])
                keys = order["targets"].get(source, order["members"].keys())
                _check(legacy_total or amount == sum(order["allocated"][i] for i in keys))
            total += amount
            matched.update(indices)
        except _BAD:
            invalid = True
            if order["native"]:
                disputed.update(indices)
    if invalid or conflicts:
        _check(order["native"])
        rejected["stock_sale_receipt_unverified"] += 1
    if claims and not order["allocated"]:
        _check(total == order["fee"])
    return set(claims), matched


def sale_receipts(snapshot, facts, bindings, assigned, period):
    """Verify projected targets before touching even the private evaluation copy."""
    rejected = Counter()
    candidates, projected = [], defaultdict(list)
    for sale in assigned["sales"]:
        projected[scope_of(sale), sale["stock_event_id"]].append(sale)
    rows = snapshot["assigned_stock_events"]
    income = facts.get("corporate_actions_and_income", [])
    disputed = set()
    refs = _binding_refs(bindings, facts.get("physical_account_bindings", ()))
    orders = []
    for proof in _orders(facts, refs, rejected):
        try:
            orders.append(_validate_order(proof, rows, projected, period))
        except _BAD:
            rejected["stock_sale_receipt_unverified"] += 1
    if any(r.get("kind") == "unattributed_fee" and scope_of(r) in refs for r in income):
        orders.extend(_native_orders(rows, projected, period, refs, {o["order"] for o in orders}))
    for order in orders:
        try:
            order["expenses"], order["expense_indices"] = _attached_expenses(order, income, period, disputed, rejected)
            candidates.append(order)
        except _BAD:
            rejected["stock_sale_receipt_unverified"] += 1
    claims = Counter((o["scope"], i) for o in candidates for i in o["members"])
    copies, attached, groups = {}, set(), []
    for order in candidates:
        scope = order["scope"]
        if any(claims[scope, i] != 1 for i in order["members"]):
            rejected["stock_sale_claim_conflict"] += 1
        elif order["copies"] or order["native"]:
            copies.update({(scope, name): row for name, row in order["copies"].items()})
            attached.update(order["expense_indices"])
        else:
            groups.append(order)
    if copies:
        snapshot = {**snapshot, "assigned_stock_events": [
            copies.get((_scope(r), r.get("stock_event_id")), r) if r.get("event_type") == "sale" else r
            for r in rows]}
    if attached or disputed:
        updated = list(income)
        for index in attached:
            updated[index] = {**income[index], "already_included": True}
        for index in disputed:
            updated[index] = {**income[index], "amount_verified": False}
        facts = {**facts, "corporate_actions_and_income": updated}
    preview = {"applied_fills": len(copies), "pending_orders": len(groups), "rejected": dict(rejected)}
    if attached:
        preview["existing_expenses_matched"] = len(attached)
    return snapshot, facts, groups, preview


def _group_amount(order, assigned, sources, conflicts, period):
    scope = order["scope"]
    sales = order["members"]
    lot_ids = {s["stock_lot_id"] for s in sales.values()}
    lots = [r for r in assigned["lots"] if scope_of(r) == scope and r["stock_lot_id"] in lot_ids]
    linked = [r for r in sources if scope_of(r) == scope and r["source_kind"] == "stock"
              and r.get("stock_lot_id") in lot_ids]
    _check(len(lots) == len(linked) == len(lot_ids))
    _check(all(period.contains(r["assigned_at_ms"]) and r["shares_remaining"] == 0
               and r["stock_settlement_fee_complete"] and not r.get("unresolved_sale_at_ms")
               and set(r["period_stock_pnl"]["missing_reasons"]) == {"actual_stock_sale_fee_missing"} for r in lots))
    _check(all(r.get("behavior") and r["open_event_id"] not in conflicts
               and r["value"]["value"] is None and "verified_subtotal" not in r["value"] for r in linked))
    dimensions = {(r["behavior"], r["opening_group"]) for r in linked}
    _check(len(dimensions) == 1)
    all_sales = [r for r in assigned["sales"] if scope_of(r) == scope and r["stock_lot_id"] in lot_ids]
    _check(len(all_sales) == len(sales) and {r["stock_event_id"] for r in all_sales} == sales.keys())
    _check(all(sum(s["shares"] for s in all_sales if s["stock_lot_id"] == r["stock_lot_id"]) == r["shares_opened"]
               for r in lots))
    expenses = [r for r in sources if scope_of(r) == scope and r["source_kind"] == "unattributed_fee"
                and r["fact_id"] in order["expenses"]]
    _check(len(expenses) == len(order["expenses"]) and all(
        (r.get("behavior"), r.get("opening_group")) in dimensions and r["open_event_id"] not in conflicts
        for r in expenses))
    charged = -sum((number(r["value"]["value"]) for r in expenses), Decimal(0))
    _check(not expenses or charged == order["fee"])
    # All participating lots are sold in full. A per-sale rounded basis can
    # leave a residual on the last share. Use the fee-inclusive lot total once.
    profit = sum(number(r["cash_in_gross"]) for r in all_sales) - sum(number(r["stock_cost_basis_total"]) for r in lots)
    return {"scope": scope, "lots": lot_ids, "sales": set(sales), "amount": profit - order["fee"] + charged,
            "summary": {"lots": len(lots), "allocations": len(sales), "gross_less_basis": str(profit),
                        "fee": str(order["fee"]), "previously_charged": str(charged),
                        "increment": str(profit - order["fee"] + charged)}}


def group_adjustments(orders, assigned, sources, conflicts, period, preview):
    """Do not attach a shared fee or a winner to an arbitrary member of a group."""
    resolved = []
    for order in orders:
        try:
            resolved.append(_group_amount(order, assigned, sources, conflicts, period))
        except _BAD:
            continue
    if orders:
        preview.update(applied_orders=len(resolved), pending_orders=len(orders) - len(resolved))
    return resolved
