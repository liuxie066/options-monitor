"""Independent source contributions reconcile to equity; Wheel is never added again."""
from decimal import Decimal

from domain.domain.ledger.fees import FeeBasis, fee_fact_for_event
from domain.domain.ledger.events import CLOSE_EVENT_TYPES
from domain.domain.ledger.projection import project_resumable_trade_events, project_trade_events
from src.application.ledger.event_codec import import_stored_trade_events
from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_income import stock_dividend_contribution
from domain.domain.performance.evaluation_window import precedes_cutoff, window_matches
from domain.domain.performance.models import StockInstrumentKey
from src.application.performance.evaluation_sources import evaluation_marks, strict_price
from src.application.performance.evaluation_scope import affects

SOURCE_KINDS = {"option", "stock", "dividend", "interest", "fund", "unattributed_fee", "fx"}


def stock_trade_sources(snapshot, facts, *, projection, period, accounts, broker):
    rows, marks = [], evaluation_marks(snapshot, facts)
    decoded, _diagnostics = import_stored_trade_events(snapshot["trade_events"])
    replay = project_resumable_trade_events(decoded)
    events = [row.event for row in replay.transitions if row.applied and row.event.asset_type == "stock"]
    opens = {r.event_id: r for r in events if r.event_type == "open"}
    endpoints = {at: {r.lot_id: r for r in project_trade_events([e for e in events if precedes_cutoff(period, e.event_time_ms, at)]).lots}
                 for at in (period.effective_start_at_ms, period.effective_end_exclusive_at_ms)}
    for lot in projection.lots:
        key = lot.contract_key
        if (lot.asset_type != "stock" or key.account not in accounts or (broker and key.broker != broker)
                or not precedes_cutoff(period, lot.opened_at_ms, period.effective_end_exclusive_at_ms)):
            continue
        opened = opens[lot.open_event_id]
        if not lot.currency:
            rows.append({"account": key.account, "broker": key.broker, "currency": None, "strategy": "unattributed",
                         "fact_id": "stock:" + lot.lot_id, "source_kind": "stock", "value": metric(missing=("currency_unproven",))})
            continue
        related = [r for r in events if r.event_id == lot.open_event_id or r.target_lot_id == lot.lot_id]
        missing, cash = [], Decimal(0)
        if any(r.event_type == "adjust" for r in related):
            missing.append("stock_cash_revision_not_exposed")
        for event in related:
            if not period.contains(event.event_time_ms) or event.event_type not in {"open", *CLOSE_EVENT_TYPES}:
                continue
            fee = fee_fact_for_event(event)
            if fee.basis != FeeBasis.ACTUAL or fee.amount is None:
                missing.append("stock_actual_fee_missing")
            sign = -1 if event.side == "buy" else 1
            cash += sign * event.price * event.contracts - (fee.amount or 0)
        values = []
        for at in (period.effective_start_at_ms, period.effective_end_exclusive_at_ms):
            position = endpoints[at].get(lot.lot_id)
            quantity = position.shares_open if position is not None else Decimal(0)
            if quantity == 0:
                values.append(Decimal(0))
                continue
            quote = strict_price(marks, instrument_key=StockInstrumentKey(key.underlying_symbol, lot.currency).instrument_key,
                at_ms=at, account=key.account, broker=key.broker, balance_boundary=getattr(period, "balance_boundary", "before_events"))
            missing.extend(quote["missing_reasons"])
            values.append(quantity * number(quote["value"]) * (1 if lot.position_side == "long" else -1)
                          if quote["value"] is not None else Decimal(0))
        strategy = "active_stock" if opened.raw_payload.get("acquisition_method") == "active_buy" else "unattributed"
        scope = {"account": key.account, "broker": key.broker, "currency": lot.currency, "strategy": strategy,
                 "symbol": key.underlying_symbol, "stock_lot_id": lot.lot_id}
        rows.append({**scope, "fact_id": "stock:" + lot.lot_id, "source_kind": "stock", "value": metric(cash + values[1] - values[0], missing=missing)})
        dividend = stock_dividend_contribution(facts.get("corporate_actions_and_income", []),
            account=key.account, broker=key.broker, currency=lot.currency, stock_lot_id=lot.lot_id,
            start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
            balance_boundary=getattr(period, "balance_boundary", "before_events"))
        rows.append({**scope, "fact_id": "dividend:" + lot.lot_id, "source_kind": "dividend", "value": dividend})
    return rows


def _income_candidates(income, dividend_lots, issues, accounts, broker, period):
    """Resolve identity across the evidence pack before deciding which window it affects."""
    grouped = {}
    for index, row in enumerate(income):
        if row.get("account") not in accounts or (broker and row.get("broker") != broker):
            continue
        kind = row.get("kind")
        if not isinstance(kind, str):
            kind = "unsupported_kind"
        lot_id = row.get("stock_lot_id")
        known_dividend_lot = isinstance(lot_id, str) and (row.get("account"), row.get("broker"), row.get("currency"), lot_id) in dividend_lots
        if kind == "dividend_entitlement" and not known_dividend_lot:
            row = {**row, "fact_id": "unattributed-dividend:" + str(row.get("entitlement_id")),
                   "amount_verified": row.get("net_amount_verified") is True and isinstance(row.get("entitlement_id"), str)
                   and isinstance(lot_id, str)
                   and not affects((row["account"], row["broker"], row["currency"]), issues)}
            kind = "unattributed_dividend"
        if kind == "dividend_payment" and not any(
            r.get("kind") == "dividend_entitlement" and r.get("account") == row["account"] and r.get("broker") == row["broker"]
            and r.get("currency") == row["currency"] and r.get("entitlement_id") == row.get("entitlement_id") for r in income
        ):
            kind = "orphan_dividend_payment"
        if kind in {"coverage", "account_source_coverage", "dividend_entitlement", "dividend_payment", "cc_comparison"}:
            continue
        raw = row.get("fact_id")
        identity = raw.strip() if isinstance(raw, str) else ""
        key = (row["account"], row["broker"], row["currency"], identity or index)
        candidates = grouped.setdefault(key, [])
        if kind == "fund_period":
            valid = window_matches(row, start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
                                   balance_boundary=getattr(period, "balance_boundary", "before_events"))
            relevant = valid or type(row.get("start_at_ms")) is not int or type(row.get("end_exclusive_at_ms", row.get("end_at_ms"))) is not int
        else:
            relevant = type(row.get("at_ms")) is not int or period.contains(row["at_ms"])
            valid = True
        candidate = ({**row, "fact_id": identity or None}, kind, relevant, valid)
        if candidate not in candidates:
            candidates.append(candidate)
    for candidates in grouped.values():
        in_period = any(relevant for _, _, relevant, _ in candidates)
        # A carry-in may have linked, booked income before the period. Resolve
        # the same identity once, but never add those rows to period cash.
        history = any(row.get("source_open_event_id") and type(row.get("at_ms")) is int
                      and precedes_cutoff(period, row["at_ms"], period.effective_end_exclusive_at_ms)
                      for row, _, _, _ in candidates)
        if in_period or history:
            for row, kind, _, valid in candidates:
                yield row, kind, valid, len(candidates) > 1, in_period


def reconcile_sources(snapshot, facts, *, projection, option_lots, assigned, accounts_result, period, accounts, broker,
                      projection_issues, delivery_gaps, branch_income=None, prior_charges=None):
    rows = []
    for lot in option_lots:
        rows.append({**{k: lot[k] for k in ("account", "broker", "currency", "strategy")}, "fact_id": "option:" + lot["lot_id"],
                     "source_kind": "option", "value": lot["period_pnl"]})
    for lot in assigned.get("lots", []):
        scope = {**{k: lot[k] for k in ("account", "broker", "currency")}, "strategy": lot["strategy"]}
        rows.extend([{**scope, "fact_id": "assigned:" + lot["stock_lot_id"], "source_kind": "stock", "value": lot["period_stock_pnl"]},
                     {**scope, "fact_id": "dividend:" + lot["stock_lot_id"], "source_kind": "dividend", "value": lot["period_income_pnl"]}])
    rows.extend(stock_trade_sources(snapshot, facts, projection=projection, period=period, accounts=accounts, broker=broker))
    income = facts.get("corporate_actions_and_income", [])
    openings = {lot["open_event_id"]: lot for lot in option_lots}
    ledger_sources = {(r["account"], r["broker"], r["currency"], r["fact_id"]): r for r in rows}
    dividend_lots = {(r["account"], r["broker"], r["currency"], r["fact_id"][len("dividend:"):])
                     for r in rows if r["fact_id"].startswith("dividend:")}
    for row, kind, valid, conflict, in_period in _income_candidates(
            income, dividend_lots, assigned["issues"] + projection_issues, accounts, broker, period):
        if prior_charges and not in_period and not conflict and kind == "unattributed_fee":
            row = prior_charges.get((row["account"], row["broker"], row["currency"], row["fact_id"]), row)
        recognized = valid and kind in {"interest", "financing", "fx", "other_net_income",
                                         "fund_period", "unattributed_fee", "unattributed_dividend"}
        identity = row["fact_id"]
        existing = ledger_sources.get((row["account"], row["broker"], row["currency"], identity))
        if existing is not None:
            if in_period:
                existing["value"] = metric(missing=("non_trade_source_conflict",))
            conflict = True
        invalid = conflict or not identity or not has_evidence_refs(row)
        problems = []
        try:
            if invalid or not recognized or row.get("amount_verified") is not True:
                raise ValueError("unverified source")
            if kind == "fund_period":
                if row.get("cashflows_complete") is not True or row.get("fees_verified") is not True:
                    raise ValueError("fund cashflows or fees incomplete")
                amount = (number(row["closing_value"]) - number(row["opening_value"]) + number(row["redemptions"])
                          - number(row["subscriptions"]) + number(row["distributions"]) - number(row["fees_not_included"]))
            elif kind in {"interest", "financing", "fx", "other_net_income", "unattributed_dividend"}:
                if (kind != "unattributed_dividend" and row.get("recognition") != "booked") or type(row.get("at_ms")) is not int:
                    raise ValueError("interest must be booked")
                amount = number(row["net_amount"])
            else:
                if type(row.get("already_included")) is not bool or type(row.get("at_ms")) is not int:
                    raise ValueError("fee inclusion unverified")
                amount = Decimal(0) if row["already_included"] else -number(row["amount"])
                if not row["already_included"] and row.get("source_event_id") in {e.event_id for e in projection.effective_cash_events}:
                    raise ValueError("attached trade fees cannot be deducted twice")
                if amount > 0:
                    raise ValueError("expense must not be negative")
        except (KeyError, ValueError, TypeError):
            amount, problems = None, ["non_trade_source_conflict" if conflict else "non_trade_source_unverified"]
        strategy = "unattributed" if kind in {"unattributed_fee", "unattributed_dividend"} else "other"
        details = {}
        if kind in {"interest", "financing", "fx", "other_net_income", "unattributed_fee"} and row.get("source_open_event_id"):
            link = row["source_open_event_id"]
            option = openings.get(link) if isinstance(link, str) else None
            allowed = (option and all(row.get(k) == option[k] for k in ("account", "broker", "currency"))
                       and row.get("policy_allowed") is True and row.get("attribution_verified") is True
                       and row.get("recognition") == "booked" and type(row.get("already_included")) is bool
                       and type(row.get("at_ms")) is int and (conflict or row["at_ms"] >= option["opened_at_ms"]))
            if allowed:
                strategy = option["strategy"]
                if row["already_included"]:
                    amount = Decimal(0)
                details = {"open_event_id": link, "symbol": option["symbol"], "attribution": option["attribution"],
                           "attribution_reasons": option["attribution_reasons"], "at_ms": row["at_ms"]}
            elif row.get("policy_allowed") is not False:
                details = {"attribution": "pending", "attribution_reasons": ["other_income_ownership_unverified"],
                           "at_ms": row.get("at_ms")}
            if (branch_income is not None and option and row.get("policy_allowed") is not False
                    and all(row.get(k) == option[k] for k in ("account", "broker", "currency"))
                    and (conflict or type(row.get("at_ms")) is not int
                         or (row["at_ms"] >= option["opened_at_ms"]
                             and precedes_cutoff(period, row["at_ms"], period.effective_end_exclusive_at_ms)))):
                if not allowed:
                    problems.append("other_income_ownership_unverified")
                branch_income.append({"open_event_id": link, "at_ms": row.get("at_ms"),
                                      "value": metric(amount, missing=problems)})
        if not in_period:
            continue
        rows.append({"account": row.get("account"), "broker": row.get("broker"), "currency": row.get("currency"),
                     "strategy": strategy, **details,
                     "fact_id": identity, "source_kind": "fund" if kind == "fund_period" else "dividend" if kind == "unattributed_dividend" else str(kind),
                     "value": metric(amount, missing=problems)})
    reconciliation = []
    for account in accounts_result:
        scoped = [r for r in rows if r["account"] == account["account"] and r["broker"] == account["broker"]]
        proofs = [r for r in income if r.get("kind") == "account_source_coverage" and r.get("account") == account["account"]
                  and r.get("broker") == account["broker"] and r.get("currency") == account["currency"] and window_matches(r, start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms, balance_boundary=getattr(period, "balance_boundary", "before_events"))]
        missing = []
        scope = account["account"], account["broker"], account["currency"]
        if affects(scope, projection_issues):
            missing.append("effective_trade_projection_conflict")
        if not proofs or any(not isinstance(r.get("complete_for"), list) or not all(isinstance(k, str) for k in r["complete_for"])
                             or not SOURCE_KINDS <= set(r["complete_for"])
                             or r.get("status") != "completeness_proven" or not r.get("evidence_refs") for r in proofs):
            missing.append("source_completeness_unproven")
        if not proofs or any(r.get("fx_activity") != "none" or r.get("assets_currency") != account["currency"] for r in proofs):
            missing.append("fx_attribution_policy_or_evidence_pending")
        if any(r["currency"] != account["currency"] for r in scoped):
            missing.append("source_currency_conversion_unverified")
        if any(r["value"]["value"] is None for r in scoped) or affects(scope, assigned.get("issues", [])) or affects(scope, delivery_gaps):
            missing.append("source_components_missing")
        if account["net_pnl"]["value"] is None:
            missing.append("account_pnl_unavailable")
        subtotal = sum((number(r["value"]["value"]) for r in scoped if r["currency"] == account["currency"] and r["value"]["value"] is not None), Decimal(0))
        residual = number(account["net_pnl"]["value"]) - subtotal if account["net_pnl"]["value"] is not None else None
        reconciliation.append({"account": account["account"], "broker": account["broker"], "currency": account["currency"],
            "source_total": metric(subtotal, missing=missing), "residual": metric(residual, missing=missing),
            "reconciled": residual == 0 if not missing else None, "wheel_added": False})
    return {"sources": rows, "account_reconciliation": reconciliation}
