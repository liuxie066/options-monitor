"""Reuse the assigned-stock projection, isolating stock economics from its CC subtotal."""
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal

from domain.domain.assigned_stock import (
    assigned_put_remaining_economics, assigned_stock_event_time_ms, assigned_stock_sale_allocations,
    stock_settlement_time_ms,
)
from domain.domain.ledger.events import persisted_stock_settlement
from domain.domain.lifecycle_allocation import allocate_stock_settlement, validate_stock_settlement_allocation_group
from domain.domain.option_position_identity import normalize_account, normalize_broker, normalize_currency
from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.models import StockInstrumentKey
from src.application.ledger.api import import_stored_trade_events, project_assigned_stock_lifecycle_from_rows
from src.application.performance.evaluation_sources import strict_price, evaluation_marks
from domain.domain.performance.evaluation_coverage import coverage_snapshot
from domain.domain.trade_contract_identity import (
    canonical_contract_symbol, normalize_trade_side, require_option_multiplier, stock_settlement_side,
)
from domain.domain.performance.evaluation_income import stock_dividend_contribution
from src.application.futu_position_book import evidence_digest
from src.application.performance.evaluation_capital import contract_delivery_size
from src.application.performance.evaluation_custody import _binding_refs, endpoint_prices
from src.application.performance.evaluation_pool_contract import baseline_deliverable_shares
from src.application.performance.evaluation_attribution import lifecycle_allocation_key, lifecycle_fifo_complete, scope_of
from src.application.performance.evaluation_decisions import event_physical_ref
from domain.domain.ledger.projection import project_resumable_trade_events
from domain.domain.performance.evaluation_window import precedes_cutoff


def _baseline_invalid(row, *, require_top_env=False):
    if not isinstance(row, dict):
        return True
    if require_top_env and row.get("environment", "REAL") != "REAL":
        return True
    containers = [row]
    for field in ("broker_account_ref", "_trade_intake_source"):
        if field in row and row[field] is not None:
            if not isinstance(row[field], dict):
                return True
            containers.append(row[field])
    execution = row.get("execution_input")
    if execution is not None:
        if not isinstance(execution, dict):
            return True
        ref = execution.get("broker_account_ref")
        if ref is not None:
            if not isinstance(ref, dict):
                return True
            containers.append(ref)
    for item in containers:
        if item.get("withdrawn") or item.get("revoked"):
            return True
        if any(item.get(k) not in (None, "", "REAL") for k in ("environment", "trd_env", "trade_env")):
            return True
    return False


def coverage_reports(baselines, *, projection, accounts, broker, at_ms, projection_conflict, balance_boundary="before_events"):
    groups, sources = {}, {}
    for lot in projection.lots:
        key = lot.contract_key
        if (key.account not in accounts or (broker and key.broker != broker)
                or key.option_type != "call" or lot.position_side != "short" or lot.contracts_open <= 0):
            continue
        scope = key.account, key.broker, key.underlying_symbol
        groups.setdefault(scope, []).append(lot)
    for baseline in baselines:
        if (baseline.get("account") not in accounts or (broker and baseline.get("broker") != broker)
                or baseline.get("at_ms") != at_ms or baseline.get("balance_boundary", "before_events") != balance_boundary):
            continue
        scope = baseline["account"], baseline.get("broker"), canonical_contract_symbol(baseline.get("symbol"))
        sources.setdefault(scope, []).append(baseline)
        groups.setdefault(scope, [])
    reports = []
    for scope, lots in sorted(groups.items(), key=lambda item: tuple(str(part or "") for part in item[0])):
        rows = sources.get(scope, [])
        missing = []
        if any(not isinstance(part, str) or not part for part in scope):
            missing.append("stock_inventory_identity_invalid")
        if projection_conflict:
            missing.append("effective_trade_projection_conflict")
        if not rows:
            missing.append("stock_inventory_baseline_missing")
        elif any(row != rows[0] for row in rows):
            missing.append("stock_inventory_baseline_conflict")
        elif _baseline_invalid(rows[0], require_top_env=True):
            missing.append("stock_inventory_evidence_invalid")
        try:
            if missing:
                result = {"locked_shares": metric(missing=missing), "unlocked_deliverable_shares": metric(missing=missing)}
            else:
                baseline = rows[0]
                for section in ("lots", "contract_terms", "cc_allocations"):
                    entries = baseline.get(section, [])
                    if not isinstance(entries, list) or any(_baseline_invalid(item) for item in entries):
                        raise ValueError("invalid baseline item")
                terms = {}
                for term in baseline.get("contract_terms", []):
                    identity = term["open_event_id"]
                    if identity in terms and terms[identity] != term:
                        raise ValueError("conflicting delivery terms")
                    terms[identity] = term
                calls = [{"open_event_id": lot.open_event_id, "contracts": lot.contracts_open,
                          "delivery_shares_per_contract": terms.get(lot.open_event_id, {}).get("delivery_shares_per_contract")}
                         for lot in lots]
                allocations = baseline.get("cc_allocations", [])
                try:
                    deliverable = baseline_deliverable_shares(baseline, calls, allocations)
                except (ValueError, KeyError, TypeError):
                    deliverable = None
                result = coverage_snapshot(total_shares=baseline["total_shares"],
                    deliverable_shares=deliverable, lots=baseline.get("lots", []),
                    calls=calls, allocations=allocations)
        except (ValueError, KeyError, TypeError):
            result = {key: metric(missing=("stock_inventory_evidence_invalid",))
                      for key in ("locked_shares", "unlocked_deliverable_shares")}
        reports.append({"account": scope[0], "broker": scope[1], "symbol": scope[2], **result})
    return reports


def _held_at_sale(lot, at):
    return not at or (lot["assigned_at_ms"] <= at and
                      (lot["shares_remaining"] > 0 or at <= lot["inventory_end_at_ms"]))


def _sale_gaps(projected, stock_events, disposals, lots, period):
    """Keep only effective, unallocated sales in the relevant physical inventory."""
    gaps = defaultdict(list)
    accepted = {row["stock_event_id"] for row in projected["assigned_stock_sale_rows"]
                if row.get("source") in {"option_assignment_stock_settlement", "option_exercise_stock_settlement"}}
    for (account, broker, currency, symbol), events in disposals.items():
        gaps[account, broker, symbol].extend((at, currency, None) for identity, at in events if identity not in accepted)
    reviews = {row["stock_event_id"]: row for row in projected.get("assigned_stock_review_rows", [])
               if row.get("stock_event_id")}
    if not reviews:
        return gaps
    for event in stock_events:
        at = assigned_stock_event_time_ms(event)
        if not precedes_cutoff(period, at, period.effective_end_exclusive_at_ms):
            continue
        for sale in assigned_stock_sale_allocations(event):
            review = reviews.get(sale.get("stock_event_id"))
            if not review:
                continue
            scope = review["account"], review["broker"], review["symbol"]
            currency = normalize_currency(sale.get("currency"))
            target = review.get("stock_lot_id")
            # An ID that existed by the report date may not have had enough
            # shares at execution. Do not use it to clear the other candidates.
            lot = lots.get(target)
            if (not lot or (lot["account"], lot["broker"], lot["symbol"]) != scope
                    or currency not in ("", lot["currency"]) or not _held_at_sale(lot, at)
                    or "shares_remaining" in review.get("details", {}).get("fields", ())):
                target = None
            gaps[scope].append((at, currency, target))
    return gaps


@dataclass(frozen=True)
class DeliveryEvidence:
    """Resolved physical quantities, receipts and release times for one evaluation."""
    sizes: dict
    settlements: dict
    released_at_ms: dict
    release_uncertain_from_ms: dict

    def economic_projection(self, projection):
        # Keep original events for identity checks and the input digest. Cash,
        # CC comparisons and Wheel must see only their own part of a receipt.
        return replace(projection, effective_cash_events=tuple(
            replace(e, raw_payload={**e.raw_payload, "stock_settlement": self.settlements[e.event_id]})
            if e.event_id in self.settlements else e for e in projection.effective_cash_events))

    def inventory_row(self, row):
        stock = self.settlements.get(row["event_id"])
        if not stock:
            return row
        # The stock projector slices rows before considering settlement times.
        # Include every verified child already delivered at a window boundary,
        # leaving option timestamps and the canonical snapshot untouched.
        at = row["event_time_ms"]
        return {**row, "event_time_ms": min(at, stock_settlement_time_ms(stock, at)),
                "raw_payload": {**row["raw_payload"], "stock_settlement": stock}}


def _receipt_consistent(stock):
    """Check the original receipt before the allocator rewrites child quantities."""
    for name, alias in (("event_time_ms", "trade_time_ms"), ("shares", "stock_qty"),
                        ("price", "stock_price"), ("fees", "fee"), ("side", "stock_side")):
        if stock.get(name) in (None, "") or stock.get(alias) in (None, ""):
            continue
        normalize = normalize_trade_side if name == "side" else number
        if normalize(stock[name]) != normalize(stock[alias]):
            return False
    return True


def _writer_interval(group, children):
    """The lifecycle writer advances the *ordering* clock once per FIFO target."""
    if len(group) < 2:
        return None
    ordered = sorted(group, key=lambda e: e.event_time_ms)
    first = ordered[0]
    resolution = first.raw_payload.get("close_target_resolution")
    if (not isinstance(resolution, dict) or resolution.get("status") != "resolved"
            or first.source not in ("option_lifecycle_decision", f"manual_{first.event_type}")
            or resolution.get("source") not in (f"lifecycle_{first.event_type}", f"manual_{first.event_type}")
            or resolution.get("target_count") != len(group)
            or resolution.get("record_ids") != [e.target_lot_id for e in ordered]):
        return None
    for i, event in enumerate(ordered):
        raw = event.raw_payload
        if (event.event_time_ms != first.event_time_ms + i or event.contract_key != first.contract_key
                or event.source != first.source or raw.get("source") != "om option lifecycle"
                or raw.get("source_type") != "system_trade_event" or "contracts" not in raw):
            return None
    if (lifecycle_fifo_complete(children)
            and [t["record_id"] for t in resolution["targets"]] == resolution["record_ids"]):
        return first.event_time_ms, ordered[-1].event_time_ms
    return None


def _stock_allocations(events, sizes, openings, *, physical_refs=None):
    """Check both allocation context and physical source before accepting any child."""
    groups = defaultdict(list)
    for event in events:
        raw = event.raw_payload
        scope = event.contract_key.account, event.contract_key.broker, event.currency
        groups[scope, lifecycle_allocation_key(event)].append(event)
        sources = {str(s["source_event_id"]).strip() for s in
                   (raw.get("stock_settlement_source"), raw.get("stock_settlement"))
                   if isinstance(s, dict) and s.get("source_event_id")}
        for source in sources:
            groups[scope, ("stock", source)].append(event)
    checked, parts, ordering = set(), {}, {}
    for group in groups.values():
        ids = frozenset(event.event_id for event in group)
        if ids in checked:
            continue
        checked.add(ids)
        if len(group) == 1 and group[0].raw_payload.get("stock_settlement_source") is None:
            continue  # Stand-alone historical receipts are checked by the stock projector.
        try:
            children = []
            for event in group:
                raw = dict(event.raw_payload)
                if (raw.setdefault("target_lot_id", event.target_lot_id) != event.target_lot_id
                        or (raw.get("stock_settlement_source") is not None and not isinstance(raw["stock_settlement_source"], dict))):
                    raise ValueError("stock allocation identity or source conflicts")
                for field in ("stock_settlement_source", "stock_settlement"):
                    if raw.get(field) is not None:
                        raw[field] = persisted_stock_settlement(raw[field])
                        if not _receipt_consistent(raw[field]):
                            raise ValueError("stock receipt aliases conflict")
                children.append({**event.to_dict(), "multiplier": sizes[event.event_id], "raw_payload": raw})
            source = validate_stock_settlement_allocation_group(children)
            # A receipt with an explicit owner can disambiguate individual
            # children. Otherwise all compatible claims must identify one book.
            source_refs = _delivery_account_refs(group[0].contract_key, source)
            if source_refs is None or len(source_refs) > 1:
                raise ValueError("one receipt spans contradictory physical accounts")
            claims = []
            for event in group:
                pair = openings[event.event_id].raw_payload, event.raw_payload
                if not source_refs or _same_delivery_account(event.contract_key, source, *pair,
                                                             physical_refs=physical_refs, currency=event.currency):
                    claims.extend(pair)
            if not _same_delivery_account(group[0].contract_key, source, *claims,
                                          physical_refs=physical_refs, currency=group[0].currency):
                raise ValueError("one receipt spans contradictory physical accounts")
            interval = _writer_interval(group, children)
            if interval:
                ordering.update(dict.fromkeys(ids, interval))
            if group[0].raw_payload.get("stock_settlement_source") is None:
                # In the old representation each child retained a copy of the
                # same whole receipt, including the *whole* fee.
                split = allocate_stock_settlement(source, (
                    {"target_lot_id": e.target_lot_id, "contracts_allocated": e.contracts,
                     "multiplier": sizes[e.event_id]} for e in group))
                parts.update({e.event_id: split[e.target_lot_id] for e in group})
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            for event in group:
                sizes[event.event_id] = None
    return parts, ordering


def _delivery_account_refs(key, *payloads):
    """Extract normalized REAL physical account refs; return None on any invalid/non-REAL declaration."""
    broker = "futu" if key.broker == normalize_broker("futu") else key.broker
    refs = set()
    for raw in payloads:
        if not isinstance(raw, dict):
            continue
        execution = raw.get("execution_input")
        for row in (raw, raw.get("broker_account_ref"), raw.get("_trade_intake_source"),
                    execution.get("broker_account_ref") if isinstance(execution, dict) else None):
            if not isinstance(row, dict):
                continue
            if any(row.get(k) not in (None, "", "REAL") for k in ("environment", "trd_env", "trade_env")):
                return None
            if (row.get("broker_id") and normalize_broker(row["broker_id"]) != key.broker
                    or row.get("account_label") and normalize_account(row["account_label"]) != key.account
                    or row.get("futu_account_id") and broker != "futu"):
                return None
            if row.get("physical_account_ref") not in (None, ""):
                ref = row["physical_account_ref"]
                if not isinstance(ref, str) or not ref.strip():
                    return None
                refs.add(ref.strip())
            for field in ("external_account_id", "futu_account_id", "trd_acc_id", "acc_id"):
                if row.get(field) not in (None, ""):
                    refs.add(evidence_digest([broker, "REAL", str(row[field]).strip()]))
    return refs


def _same_delivery_account(key, *payloads, physical_refs=None, currency=None):
    """Compare declared identities across native executions and historical Futu fields."""
    refs = _delivery_account_refs(key, *payloads)
    if refs is None or len(refs) > 1:
        return False
    if refs and physical_refs is not None and currency is not None:
        scope = (key.account, key.broker, currency)
        if scope in physical_refs and next(iter(refs)) != physical_refs[scope]:
            return False
    return True


def _matches_delivery(opened, event, stock, earliest, *, physical_refs=None):
    key = event.contract_key
    side = stock_settlement_side(event.event_type, key.option_type, event.position_side)
    at = stock_settlement_time_ms(stock, event.event_time_ms)
    return (_receipt_consistent(stock) and side is not None and normalize_trade_side(stock.get("side")) == side
            and _same_delivery_account(key, opened.raw_payload, event.raw_payload, stock,
                                       physical_refs=physical_refs, currency=event.currency)
            and at is not None and at >= earliest and at >= opened.event_time_ms
            and (not stock.get("account") or normalize_account(stock["account"]) == key.account)
            and (not stock.get("broker") or normalize_broker(stock["broker"]) == key.broker)
            and (not stock.get("currency") or normalize_currency(stock["currency"]) == event.currency)
            and (not stock.get("symbol") or canonical_contract_symbol(stock["symbol"]) == key.underlying_symbol)
            and number(stock["price"]) == number(key.strike))


def _binding_order_refs(facts):
    bindings_by_scope = {}
    all_bindings = facts.get("physical_account_bindings", ())
    for row in all_bindings:
        identity = scope_of(row)
        if identity in bindings_by_scope and row != bindings_by_scope[identity]:
            bindings_by_scope[identity] = {**bindings_by_scope[identity], "_binding_conflict": True}
        else:
            bindings_by_scope[identity] = row
    resolved = _binding_refs(bindings_by_scope, all_bindings)
    order_refs = {scope: None for scope, row in bindings_by_scope.items()
                  if row.get("physical_account_ref") or row.get("_binding_conflict")}
    order_refs.update(resolved)
    return order_refs


def delivery_evidence(projection, facts, period, *, physical_refs=None):
    """Resolve actual shares for inventory and collateral from the same effective events."""
    if physical_refs is None and facts.get("physical_account_bindings"):
        physical_refs = _binding_order_refs(facts)
    terms, terminals = defaultdict(list), defaultdict(list)
    for row in facts.get("settlement_confirmations", []):
        source = row.get("source_trade_event_id")
        if row.get("kind") == "contract_terms" and isinstance(source, str):
            terms[source].append(row)
    events = [e for e in projection.effective_cash_events if e.event_type in {"assignment", "exercise"}
              and precedes_cutoff(period, e.event_time_ms, period.effective_end_exclusive_at_ms)]
    targets = {a.close_event_id: a.target_lot_id for a in projection.allocations}
    for event in events:
        terminals[targets.get(event.event_id)].append(event)
    sizes = {event.event_id: None for event in events}
    openings = {}
    lot_ids = {lot.open_event_id: lot.lot_id for lot in projection.lots}
    for opened in projection.effective_open_events:
        if opened.asset_type != "option":
            continue
        key = opened.contract_key
        related = terminals[lot_ids.get(opened.event_id, opened.lot_id)]
        ids = [opened.event_id, *(e.event_id for e in related)]
        claims = [row for identity in ids for row in terms[identity]
                  if row.get("account", key.account) == key.account and row.get("broker", key.broker) == key.broker
                  and row.get("currency", opened.currency) == opened.currency]
        adjusted = any(e.raw_payload.get("contract_adjustment_evidence") for e in [opened, *related])
        try:
            if any(has_evidence_refs(row) for row in claims):
                size = contract_delivery_size({"settlement_confirmations": claims}, *ids)
            elif adjusted:
                size = None
            else:
                size = Decimal(require_option_multiplier(opened.multiplier))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            size = None
        # A broken capital reference cannot void a separately confirmed receipt.
        # It also cannot prove that its size applied at opening.
        opening_proven = not adjusted or any(row["source_trade_event_id"] == opened.event_id for row in claims)
        sizes[opened.event_id] = size if opening_proven and all(has_evidence_refs(row) for row in claims) else None
        for event in related:
            sizes[event.event_id] = size
            openings[event.event_id] = opened
    parts, ordering = _stock_allocations(events, sizes, openings, physical_refs=physical_refs)
    settlements, releases, uncertain = {}, {}, {}
    for event in events:
        identity = event.event_id
        stock = persisted_stock_settlement(parts.get(identity, event.raw_payload.get("stock_settlement")))
        opened, size = openings.get(identity), sizes[identity]
        earliest, last = ordering.get(identity, (event.event_time_ms, event.event_time_ms))
        verified = False
        if size is not None and stock.get("shares") is not None:
            try:
                if number(stock["shares"]) != size * event.contracts:
                    sizes[opened.event_id] = None
                else:
                    verified = _matches_delivery(opened, event, stock, earliest, physical_refs=physical_refs)
            except (KeyError, ValueError, TypeError, ArithmeticError):
                verified = False
        if not verified:
            sizes[identity] = None
        settlements[identity] = stock if verified else {}
        # Historic receipts may establish stock economics without proving
        # exactly when the broker debited cash or delivered the shares.
        if (verified and stock.get("currency") == event.currency
                and any(stock.get(k) is not None for k in ("event_time_ms", "trade_time_ms"))):
            at = stock_settlement_time_ms(stock, event.event_time_ms)
            if at < last:
                uncertain[identity] = at
            releases[identity] = max(at, last)
    return DeliveryEvidence(sizes, settlements, releases, uncertain)


def _active_reserve(custody, replay, delivery, period, at):
    """Keep proven active shares out of the portion available to assigned lots."""
    balances, opened_at, sold = {}, {}, defaultdict(Decimal)

    def holding(event):
        key = event.contract_key
        scope = key.account, key.broker, event.currency
        books = custody.get((scope, "stock"))
        if books:
            try:
                owner = event_physical_ref(event, event.raw_payload.get("execution_input"))
            except (ValueError, TypeError):
                return None
            if owner is None or owner == books[0]["physical_account_ref"]:
                return scope, key.underlying_symbol
        return None

    for step in replay.transitions:
        event = step.event
        if (not step.applied or event.asset_type != "stock" or not step.lot_after
                or not precedes_cutoff(period, event.event_time_ms, at)):
            continue
        position = holding(event)
        if not position:
            continue
        lot = position, step.lot_after.lot_id
        if event.is_open:
            if event.side == "buy" and event.raw_payload.get("acquisition_method") == "active_buy":
                balances[lot] = step.lot_after.shares_open
                opened_at[lot] = event.event_time_ms
        elif lot in balances:
            balances[lot] += step.lot_after.shares_open - step.lot_before.shares_open
            opened_at[lot] = step.lot_after.opened_at_ms
            if event.event_type == "close" and event.side == "sell":
                sold[lot, event.event_time_ms, event.price] += event.contracts

    if not balances:
        return {}
    openings = {e.event_id: e for e in replay.effective_open_events}
    parents = {a.close_event_id: openings.get(a.open_event_id) for a in replay.allocations}
    deliveries = defaultdict(lambda: defaultdict(Decimal))
    for event in replay.effective_cash_events:
        receipt = delivery.settlements.get(event.event_id)
        released = delivery.released_at_ms.get(event.event_id)
        if (not receipt or not released or event.event_id in delivery.release_uncertain_from_ms
                or not precedes_cutoff(period, released, at) or normalize_trade_side(receipt.get("side")) != "sell"):
            continue
        target = receipt.get("target_stock_lot_id")
        parent = parents.get(event.event_id)
        position = holding(event)
        lot = position, target
        if (not isinstance(target, str) or lot not in balances or released < opened_at[lot]
                or parent is None or holding(parent) != position):
            continue
        # A CC delivery may also have a stock close. Consume a matching
        # quantity once, without relying on a separate pool cash statement.
        key = lot, released, number(receipt["price"])
        shares = number(receipt["shares"])
        mirrored = min(sold[key], shares)
        sold[key] -= mirrored
        deliveries[lot][released] += shares - mirrored
    reserved = defaultdict(Decimal)
    for lot, shares in balances.items():
        # An active buy opens one lot. Native sales can only reduce its
        # shares. Keep those sales, then accept whole releases in time order
        # if that lot covers them through the cutoff. Never clip a receipt.
        for _, due in sorted(deliveries[lot].items()):
            if due <= shares:
                shares -= due
        reserved[lot[0]] += shares
    return reserved


def assigned_stock_period_sources(snapshot, facts, *, period, accounts, broker, custody=None, delivery=None):
    marks = evaluation_marks(snapshot, facts)
    result, sales, reviews = [], [], []
    decoded, _ = import_stored_trade_events(snapshot["trade_events"])
    replay = project_resumable_trade_events(decoded)
    projected = replay.to_projection_result()
    if delivery is None:
        delivery = delivery_evidence(projected, facts, period)
    disposals, settlement_kinds = defaultdict(list), {}
    for event in projected.effective_cash_events:
        key = event.contract_key
        if (event.event_type not in {"assignment", "exercise"} or event.contracts <= 0
                or key.account not in accounts or (broker and key.broker != broker)
                or not precedes_cutoff(period, event.event_time_ms, period.effective_end_exclusive_at_ms)):
            continue
        settlement_kinds[event.event_id] = event.event_type
        if stock_settlement_side(event.event_type, key.option_type, event.position_side) == "sell":
            stock = persisted_stock_settlement(event.raw_payload.get("stock_settlement"))
            at = stock_settlement_time_ms(stock, event.event_time_ms) or event.event_time_ms
            if precedes_cutoff(period, at, period.effective_end_exclusive_at_ms):
                disposals[key.account, key.broker, event.currency, key.underlying_symbol].append((event.event_id, at))
    rows = {"trade_events": [delivery.inventory_row(row) for row in snapshot["trade_events"]],
            "account_assigned_stock_events": snapshot["assigned_stock_events"]}
    for account in accounts:
        endpoints = []
        for at in (period.effective_start_at_ms, period.effective_end_exclusive_at_ms):
            # Existing projector has inclusive as_of semantics; the query window is half-open.
            projected = project_assigned_stock_lifecycle_from_rows(rows, as_of_ms=at if getattr(period, "balance_boundary", "before_events") == "after_events" else at - 1,
                                                                  account=account, broker=broker, delivery_shares_by_event=delivery.sizes)
            if at == period.effective_end_exclusive_at_ms:
                sales.extend(projected["assigned_stock_sale_rows"])
                reviews.extend(projected.get("assigned_stock_review_rows", []))
            endpoints.append({r["stock_lot_id"]: r for r in projected["assigned_stock_lots"]})
        boundary = getattr(period, "balance_boundary", "before_events")
        dates = period.effective_start_at_ms, period.effective_end_exclusive_at_ms
        custody_prices = {at: endpoint_prices(custody or {}, ep, at=at, boundary=boundary,
                             active=_active_reserve(custody, replay, delivery, period, at) if custody else {})
                          for at, ep in zip(dates, endpoints)}
        offsets = defaultdict(Decimal)
        gaps = _sale_gaps(projected, snapshot["assigned_stock_events"], disposals, endpoints[1], period)
        collected = snapshot["source_status"].get("assigned_stock_events") == "received"
        for lot_id in sorted(set(endpoints[0]) | set(endpoints[1])):
            lot = endpoints[1].get(lot_id, endpoints[0].get(lot_id))
            settlement_kind = settlement_kinds[lot["source_assignment_event_id"]]
            closed_at = lot.get("inventory_end_at_ms") if lot["shares_remaining"] == 0 else None
            # A rejected sale is not proof that all candidate lots remained in
            # custody. Preserve quantities and rights before the first gap.
            scope = account, lot["broker"], lot["symbol"]
            uncertain_at = min((at or lot["assigned_at_ms"] for at, currency, target in gaps[scope]
                                if currency in ("", lot["currency"]) and target in (None, lot_id)
                                and _held_at_sale(lot, at)), default=None)
            if not collected:
                uncertain_at = lot["assigned_at_ms"]
            totals, endpoint_missing, market_values, realized = [], [], [], []
            book_evidence = {}
            for at, endpoint in zip(dates, endpoints):
                current = endpoint.get(lot_id)
                if current is None:
                    totals.append(Decimal(0))
                    market_values.append(Decimal(0))
                    realized.append(Decimal(0))
                    endpoint_missing.append([])
                    continue
                key = StockInstrumentKey(current["symbol"], current["currency"])
                custody_state = custody_prices[at].get((scope_of(current), current["symbol"]))
                book = custody_state.mark if custody_state is not None else None
                if custody_state is not None and custody_state.conflict:
                    price = strict_price(marks, instrument_key=key.instrument_key, at_ms=at,
                                         account=current["account"], broker=current["broker"],
                                         balance_boundary=boundary)
                    if price["missing_reasons"] != ["supplemental_valuation_overrides_ledger"]:
                        price = metric(missing=("valuation_fact_conflict",))
                elif book is not None:
                    local_marks = [*marks, {"_origin": "supplement", "account": account, "broker": current["broker"],
                        "instrument_key": key.instrument_key, "price_basis": "broker_book", "balance_boundary": boundary,
                        "fact_id": f"custody:{at}:{key.instrument_key}", "effective_at_ms": at, "price": str(book.unit_price)}]
                    price = strict_price(local_marks, instrument_key=key.instrument_key, at_ms=at,
                                         account=current["account"], broker=current["broker"],
                                         balance_boundary=boundary)
                else:
                    price = strict_price(marks, instrument_key=key.instrument_key, at_ms=at,
                                         account=current["account"], broker=current["broker"],
                                         balance_boundary=boundary)
                    if custody_state is not None and custody_state.candidates and price["value"] is not None:
                        if any(number(price["value"]) != m.unit_price for m in custody_state.candidates):
                            price = metric(missing=("valuation_fact_conflict",))
                        elif any(m.needs_allocation for m in custody_state.candidates):
                            price = metric(missing=("book_mark_at_cutoff_missing",))
                shares = number(current["shares_remaining"])
                allocated = None
                if (book is not None and book.needs_allocation and shares and price["value"] is not None
                        and number(price["value"]) == book.unit_price):
                    # Lots are ordered by their stable identities. Unassigned
                    # shares stay outside this prefix, even in a mixed book.
                    cursor = at, scope_of(current), current["symbol"]
                    allocated = book.portion(offsets[cursor], shares)
                    book_evidence["opening" if at == dates[0] else "closing"] = book.evidence(offsets[cursor])
                    offsets[cursor] += shares
                economy = assigned_put_remaining_economics(
                    current, price=price["value"] if allocated is None else None, settlement_kind=settlement_kind,
                    allocated_market_value=allocated, allocated_cost_sold=current["stock_cost_basis_sold"])
                reasons = list(economy["reasons"])
                if not collected:
                    reasons.append("stock_sale_events_uncollected")
                elif uncertain_at is not None and precedes_cutoff(period, uncertain_at, at):
                    reasons.append("stock_sale_allocation_unverified")
                if current["shares_remaining"] > 0:
                    reasons.extend(price["missing_reasons"])
                endpoint_missing.append(reasons)
                market_values.append(allocated if allocated is not None else
                                     shares * number(price["value"]) if shares and price["value"] is not None else Decimal(0))
                realized.append(number(economy["stock_realized_pnl"]) if economy["stock_realized_pnl"] is not None else None)
                amounts = [economy["stock_unrealized_pnl"], economy["stock_realized_pnl"]]
                totals.append(sum((number(v) for v in amounts if v is not None), Decimal(0)))
            result.append({"stock_lot_id": lot_id, "source_option_lot_id": lot.get("source_option_lot_id"),
                           "source_assignment_event_id": lot.get("source_assignment_event_id"),
                           "assigned_at_ms": lot.get("assigned_at_ms"), "assignment_price": lot.get("assignment_price"),
                           "shares_opened": lot.get("shares_opened"), "stock_cost_basis_total": lot.get("stock_cost_basis_total"),
                           "stock_settlement_fee_complete": any(r.get("component") == f"{settlement_kind}_stock_fee"
                               and r.get("basis") == "actual" for r in lot.get("fee_evidence", [])),
                           "account": account, "broker": lot["broker"], "symbol": lot["symbol"],
                           "currency": lot["currency"], "strategy": "unattributed",
                           "period_active": lot["shares_remaining"] > 0 or period.contains(lot["assigned_at_ms"])
                                or period.contains(lot.get("inventory_end_at_ms") or 0),
                           "opening_signed_value": metric(market_values[0], missing=endpoint_missing[0]),
                           "closing_signed_value": metric(market_values[1], missing=endpoint_missing[1]),
                           **({"stock_book_allocation": book_evidence} if book_evidence else {}),
                           "period_realized_pnl": metric(realized[1] - realized[0] if None not in realized else None,
                               missing=("stock_realized_unverified",) if None in realized or uncertain_at is not None else ()),
                           "shares_remaining": lot["shares_remaining"],
                           "period_stock_pnl": metric(totals[1] - totals[0], missing=endpoint_missing[0] + endpoint_missing[1]),
                           "cycle_stock_pnl": metric(totals[1], missing=endpoint_missing[1]),
                           "cycle_closed": lot["shares_remaining"] == 0,
                           "period_income_pnl": stock_dividend_contribution(facts.get("corporate_actions_and_income", []),
                               account=account, broker=lot["broker"], currency=lot["currency"], stock_lot_id=lot_id,
                               start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
                               held_from=lot["assigned_at_ms"], held_until=closed_at, uncertain_at=uncertain_at,
                               balance_boundary=getattr(period, "balance_boundary", "before_events")),
                           "cycle_income_pnl": stock_dividend_contribution(facts.get("corporate_actions_and_income", []),
                               account=account, broker=lot["broker"], currency=lot["currency"], stock_lot_id=lot_id,
                               start=lot["assigned_at_ms"], uncertain_at=uncertain_at,
                               end=closed_at if not lot["shares_remaining"] else period.effective_end_exclusive_at_ms,
                               balance_boundary=getattr(period, "balance_boundary", "before_events") if lot["shares_remaining"] else "after_events"),
                           "closed_at_ms": closed_at,
                           **({"unresolved_sale_at_ms": uncertain_at} if uncertain_at is not None else {}),
                           "covered_call_excluded": True})
    return {"lots": result, "sales": sales, "reviews": reviews}
