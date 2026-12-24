"""Read one restated economic window, isolating errors at their physical scope."""
from collections import defaultdict

from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.performance.evaluation import metric
from domain.domain.performance.evaluation_window import precedes_cutoff
from src.application.ledger.api import valid_void_target_event_id
from src.application.performance.evaluation_inventory import assigned_stock_period_sources


def evaluation_snapshot(snapshot, period, accounts, broker):
    def selected(row):
        scope = row.get("contract_key") or row
        return (not scope.get("account") or scope["account"] in accounts) and (
            not broker or not scope.get("broker") or normalize_broker(scope["broker"]) == broker)

    def inside(at):
        return type(at) is not int or precedes_cutoff(period, at, period.effective_end_exclusive_at_ms)

    candidates = [r for r in snapshot["trade_events"] if selected(r)]
    identities = {r["event_id"] for r in candidates if inside(r.get("event_time_ms"))}
    # The canonical ledger restates voided facts, including late voids.
    trades = [r for r in candidates if r.get("event_id") in identities or valid_void_target_event_id(r) in identities]
    raw_wheel = snapshot.get("wheel_events", [])
    wheel_events = (
        [r for r in raw_wheel if not isinstance(r, dict)
         or not isinstance(r.get("account"), str) or not r["account"].strip()
         or (selected(r) and inside(r.get("occurred_at_ms")))]
        if isinstance(raw_wheel, (list, tuple)) else raw_wheel
    )
    return {**snapshot, "trade_events": trades,
            "assigned_stock_events": [r for r in snapshot["assigned_stock_events"] if selected(r)],
            "wheel_events": wheel_events,
            "strategy_group_identities": [r for r in snapshot.get("strategy_group_identities", []) if selected(r) and inside(r.get("created_at_ms"))]}


def option_account_scopes(snapshot):
    """Use the requested horizon, before an earlier book can hide an unbound currency."""
    events = snapshot["trade_events"]
    voided = {valid_void_target_event_id(r) for r in events if r.get("event_type") == "void"}
    scopes = set()
    for event in events:
        if event.get("event_type") in ("void", "adjust") or event.get("event_id") in voided:
            continue
        key = event.get("contract_key") or {}
        if event.get("asset_type", key.get("asset_type")) == "stock":
            continue
        scopes.add((key.get("account"), normalize_broker(key.get("broker")), normalize_currency(event.get("currency"))))
    return scopes


def issue_scopes(snapshot, diagnostics):
    by_id = {row["event_id"]: row for row in snapshot["trade_events"]}
    issues = []
    for diagnostic in diagnostics:
        row = by_id.get(diagnostic.event_id, {})
        key = row.get("contract_key") or {}
        issues.append({"account": diagnostic.account or key.get("account"), "broker": diagnostic.broker or key.get("broker"),
                       "currency": row.get("currency"), "symbol": key.get("underlying_symbol"),
                       "event_id": diagnostic.event_id, "source_kind": row.get("asset_type", "option"),
                       "reasons": ["effective_trade_projection_conflict", diagnostic.code]})
    return issues


def affects(scope, issues):
    return any(all(not issue.get(k) or issue[k] == v for k, v in zip(("account", "broker", "currency"), scope))
               for issue in issues)


def scoped_inventory(snapshot, facts, *, period, accounts, broker, custody=None, delivery=None):
    groups = defaultdict(list)
    for row in snapshot["trade_events"]:
        key = row.get("contract_key") or {}
        if key.get("account") in accounts and (not broker or key.get("broker") == broker):
            groups[key["account"], key.get("broker"), row.get("currency")].append(row)
    result = {"lots": [], "sales": [], "reviews": [], "issues": []}
    for (account, owner, currency), events in groups.items():
        if not any(r.get("event_type") in ("assignment", "exercise") for r in events):
            continue
        scoped = {**snapshot, "trade_events": events,
                  "assigned_stock_events": [r for r in snapshot["assigned_stock_events"]
                      if r.get("account") == account and normalize_broker(r.get("broker")) == owner
                      and normalize_currency(r.get("currency")) in ("", currency)]}
        try:
            current = assigned_stock_period_sources(scoped, facts, period=period, accounts=[account],
                                                    broker=owner, custody=custody, delivery=delivery)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            result["issues"].append({"account": account, "broker": owner, "currency": currency,
                                     "reasons": ["assigned_stock_projection_unverified"]})
            continue
        for k in ("lots", "sales"):
            result[k].extend(current[k])
        for row in current["reviews"]:
            # Book marks are resolved by strict_price. CC linkage affects cover only.
            if row.get("status") in {"missing_quote", "covered_call_unallocated", "covered_call_unrealized_missing"}:
                continue
            review = {k: row.get(k) for k in ("account", "broker", "symbol", "stock_lot_id", "stock_event_id", "event_id", "status")}
            result["reviews"].append({**review, "currency": currency})
    if result["issues"]:
        result["coverage"] = metric(missing=("assigned_stock_projection_unverified",))
    return result
