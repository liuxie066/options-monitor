"""Execution cash is evaluated in the broker's settlement currency, never pooled FX."""
from collections import defaultdict
from decimal import Decimal

from domain.domain.performance.evaluation import has_evidence_refs, metric, number


def contract_delivery_size(facts, *event_ids):
    values = {number(row["delivery_shares_per_contract"]) for row in facts.get("settlement_confirmations", [])
              if row.get("kind") == "contract_terms" and row.get("source_trade_event_id") in event_ids and has_evidence_refs(row)}
    if len(values) != 1 or next(iter(values)) <= 0 or next(iter(values)) != next(iter(values)).to_integral_value():
        raise ValueError("actual delivery terms missing or conflicting")
    return next(iter(values))


def current_capital(facts, *, projection, accounts, broker, at_ms, projection_conflict, balance_boundary="before_events"):
    snapshots = defaultdict(list)
    for row in facts.get("cross_broker_asset_snapshots", []):
        if (row.get("kind", "execution_snapshot") == "execution_snapshot"
                and row.get("account") in accounts and (broker is None or row.get("broker") == broker) and row.get("at_ms") == at_ms
                and row.get("balance_boundary", "before_events") == balance_boundary):
            snapshots[row["account"], row.get("broker"), row.get("currency")].append(row)
    demands, gaps = defaultdict(Decimal), defaultdict(list)
    for lot in projection.lots:
        key = lot.contract_key
        if (key.account not in accounts or (broker and key.broker != broker) or lot.asset_type != "option"
                or lot.position_side != "short" or key.option_type != "put" or lot.contracts_open <= 0):
            continue
        scope = key.account, key.broker, lot.currency
        try:
            demands[scope] += key.strike * lot.contracts_open * contract_delivery_size(facts, lot.open_event_id)
        except (ValueError, KeyError, TypeError):
            gaps[scope].append("csp_actual_delivery_terms_unverified")
    results = []
    for scope in sorted(set(snapshots) | set(demands) | set(gaps), key=lambda key: tuple(str(v or "") for v in key)):
        missing = list(gaps[scope])
        if any(not isinstance(part, str) or not part for part in scope):
            missing.append("capital_snapshot_identity_unverified")
            gaps[scope].append("capital_snapshot_identity_unverified")
        rows = snapshots.get(scope, [])
        if projection_conflict:
            missing.append("effective_trade_projection_conflict")
        if not rows:
            missing.append("execution_cash_snapshot_missing")
        elif any(row != rows[0] for row in rows):
            missing.append("execution_cash_snapshot_conflict")
        cash = None
        try:
            if rows:
                row = rows[0]
                if (not row.get("evidence_refs") or row.get("cash_verified") is not True
                        or type(row.get("available_cash_excludes_frozen")) is not bool):
                    missing.append("execution_cash_semantics_unverified")
                else:
                    cash = number(row["available_cash"])
                    if row["available_cash_excludes_frozen"]:
                        frozen = number(row["csp_frozen_cash"])
                        if frozen < 0:
                            raise ValueError("negative frozen collateral")
                        cash += frozen
        except (ValueError, TypeError, KeyError):
            missing.append("execution_cash_evidence_invalid")
        results.append({"account": scope[0], "broker": scope[1], "currency": scope[2],
                        "csp_delivery_demand": metric(demands[scope], missing=gaps[scope] +
                            (["effective_trade_projection_conflict"] if projection_conflict else [])),
                        "cash_after_all_csp_delivery": metric(cash - demands[scope] if cash is not None else None, missing=missing),
                        "cross_currency_cash_netting": False})
    return results
