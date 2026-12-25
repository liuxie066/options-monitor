"""Daily stock recovery observations replay the same canonical stock lifecycle."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from domain.domain.performance.evaluation import has_evidence_refs, metric, number
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.performance.models import StockInstrumentKey
from domain.domain.trade_contract_identity import canonical_contract_symbol
from src.application.performance.evaluation_inventory import assigned_stock_period_sources
from src.application.performance.evaluation_sources import strict_price, evaluation_marks


def holding_paths(snapshot, facts, *, stocks, branches, period):
    paths = {}
    marks = evaluation_marks(snapshot, facts)
    for stock in stocks:
        identity = stock["stock_lot_id"]
        csp_applicable = stock["strategy"] == "csp"
        start = stock["assigned_at_ms"]
        end = stock["closed_at_ms"] if stock["cycle_closed"] else period.effective_end_exclusive_at_ms
        matching = [r for r in facts.get("settlement_confirmations", []) if r.get("kind") == "holding_path_coverage"
                    and r.get("stock_lot_id") == identity and r.get("account") == stock["account"]
                    and r.get("broker") == stock["broker"] and r.get("currency") == stock["currency"]]
        proofs = []
        for row in matching:
            if row not in proofs:
                proofs.append(row)
        try:
            if stock.get("unresolved_sale_at_ms") or len(proofs) != 1:
                raise ValueError("holding path coverage missing or conflicting")
            proof = proofs[0]
            cutoffs = proof["cutoffs_ms"]
            if (proof.get("start_at_ms") != start or proof.get("end_at_ms") != end or proof.get("calendar_complete_verified") is not True
                    or not has_evidence_refs(proof) or not has_evidence_refs(proof, "calendar_evidence_refs")
                    or proof.get("observation_resolution") != "daily_cutoff" or not isinstance(cutoffs, list)
                    or not cutoffs or any(type(at) is not int for at in cutoffs) or cutoffs != sorted(set(cutoffs))
                    or cutoffs[0] != start or cutoffs[-1] != end):
                raise ValueError("complete assignment-to-end calendar unverified")
            zone = ZoneInfo(proof["calendar_timezone"])
            for movement in facts.get("security_non_trade_movements", []):
                if (movement.get("account") == stock["account"] and movement.get("broker") == stock["broker"]
                        and canonical_contract_symbol(movement.get("symbol")) == stock["symbol"]
                        and (type(movement.get("at_ms")) is not int or start <= movement["at_ms"] <= end)):
                    raise ValueError("stock share-basis adjustment not supported by canonical path")
            put = [r for r in branches if r.get("terminal_close_event_id") == stock["source_assignment_event_id"]
                   and r.get("position_side") == "short" and r.get("option_type") == "put"]
            put_missing = ["csp_put_chain_ambiguous"] if len(put) != 1 else list(put[0]["cycle_option_pnl"]["missing_reasons"])
            worst_rate, worst_amount, first_stock, first_csp = Decimal(0), Decimal(0), None, None
            stock_missing, csp_missing = [], list(put_missing)
            final_stock, final_csp = None, None
            for at in cutoffs:
                boundary = getattr(period, "balance_boundary", "before_events") if at == period.effective_end_exclusive_at_ms else "after_events"
                instant = EvaluationWindow("observation" if boundary == "after_events" else "statement", start - 1, at)
                selected = assigned_stock_period_sources(snapshot, facts, period=instant, accounts=[stock["account"]], broker=stock["broker"])
                sample = next((r for r in selected["lots"] if r["stock_lot_id"] == identity), None)
                if sample is None:
                    raise ValueError("canonical holding sample missing")
                remaining = number(sample["shares_remaining"])
                quote = strict_price(marks, instrument_key=StockInstrumentKey(stock["symbol"], stock["currency"]).instrument_key,
                    at_ms=at, account=stock["account"], broker=stock["broker"], balance_boundary=boundary)
                if remaining > 0:
                    if quote["value"] is None:
                        raise ValueError("holding path quote missing")
                    price, strike = number(quote["value"]), number(stock["assignment_price"])
                    if strike <= 0:
                        raise ValueError("assignment strike invalid")
                    worst_rate = min(worst_rate, price / strike - 1)
                    worst_amount = min(worst_amount, (price - strike) * remaining)
                    if (sample["stock_settlement_fee_complete"] and price >= number(stock["stock_cost_basis_total"]) / number(stock["shares_opened"])
                            and first_stock is None):
                        first_stock = at
                elif at != end:
                    raise ValueError("holding path extends beyond stock clearance")
                stock_missing.extend(sample["cycle_stock_pnl"]["missing_reasons"])
                final_stock = sample["cycle_stock_pnl"]["value"]
                components = [sample["cycle_stock_pnl"], sample["cycle_income_pnl"]]
                if len(put) == 1:
                    components.append(put[0]["cycle_option_pnl"])
                csp_missing.extend(reason for component in components for reason in component["missing_reasons"])
                if not put_missing and all(component["value"] is not None for component in components):
                    final_csp = sum((number(c["value"]) for c in components), Decimal(0))
                    if final_csp >= 0 and first_csp is None:
                        first_csp = at
            def days(at):
                return (datetime.fromtimestamp(at / 1000, zone).date() - datetime.fromtimestamp(start / 1000, zone).date()).days
            paths[identity] = {
                "csp_applicable": csp_applicable,
                "holding_worst_floating_loss_rate": metric(worst_rate), "holding_worst_floating_loss": metric(worst_amount),
                "first_stock_breakeven_days": metric(days(first_stock) if first_stock is not None else None, missing=stock_missing,
                    label="股价回到接股成本", basis="price_vs_original_fee_inclusive_unit_cost",
                    status="paused_missing_evidence" if stock_missing else "observed" if first_stock is not None else "unrecovered"),
                "first_csp_breakeven_days": metric(days(first_csp) if first_csp is not None else None, missing=csp_missing,
                    status="paused_missing_evidence" if csp_missing else "observed" if first_csp is not None else "unrecovered"),
                "observed_days": days(end), "still_held": not stock["cycle_closed"],
                "final_stock_pnl": metric(number(final_stock) if final_stock is not None else None, missing=stock_missing),
                "final_csp_pnl": metric(final_csp, missing=csp_missing),
                "observation_resolution": "daily_cutoff", "evidence_refs": proof["evidence_refs"]}
        except (ValueError, TypeError, KeyError, ArithmeticError, AttributeError, OSError):
            paths[identity] = {key: metric(missing=("assignment_to_clearance_price_or_share_basis_path_unverified",)) for key in
                ("holding_worst_floating_loss_rate", "holding_worst_floating_loss", "first_stock_breakeven_days", "first_csp_breakeven_days")}
            paths[identity]["csp_applicable"] = csp_applicable
        if not csp_applicable:
            paths[identity]["first_csp_breakeven_days"] = metric(status="not_applicable")
            paths[identity]["final_csp_pnl"] = metric(status="not_applicable")
    return paths, recovery_summary(paths)


def recovery_summary(paths):
    result = {}
    for kind in ("stock", "csp"):
        population = [r for r in paths.values() if kind != "csp" or r["csp_applicable"]]
        usable = [r for r in population if not r["first_" + kind + "_breakeven_days"]["missing_reasons"]]
        recovered = [number(r["first_" + kind + "_breakeven_days"]["value"]) for r in usable
                     if r["first_" + kind + "_breakeven_days"]["value"] is not None]
        still = sum(r["still_held"] and r["first_" + kind + "_breakeven_days"]["value"] is None for r in usable)
        sold_loss = sum(not r["still_held"] and r["final_" + kind + "_pnl"]["value"] is not None
                        and number(r["final_" + kind + "_pnl"]["value"]) < 0 for r in usable)
        durations = [number(r["first_" + kind + "_breakeven_days"]["value"]) if r["first_" + kind + "_breakeven_days"]["value"] is not None
                     else Decimal(r["observed_days"]) for r in usable]
        count = len(usable)
        status = "partial_warning" if count < len(population) else "observed"
        unavailable = metric(missing=("holding_path_unverified",)) if population else metric(status="not_applicable")
        result[kind] = {"evaluable_batches": count, "missing_batches": len(population) - count,
            "average_recovered_days": metric(sum(recovered) / len(recovered), status=status) if recovered else metric(status="not_applicable"),
            "longest_trapped_days": metric(max(durations), status=status) if durations else unavailable,
            "unrecovered_still_held": metric(Decimal(still) / count, status=status, numerator=still, denominator=count) if count else {**unavailable, "numerator": 0, "denominator": 0},
            "sold_at_loss": metric(Decimal(sold_loss) / count, status=status, numerator=sold_loss, denominator=count) if count else {**unavailable, "numerator": 0, "denominator": 0}}
    return result
