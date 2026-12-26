"""Evaluation orchestration on the existing canonical performance read path."""
from __future__ import annotations

from collections import defaultdict

from domain.domain.performance.evaluation_window import precedes_cutoff, inception_window
from src.application.performance.query_contracts import PerformanceQueryError

from domain.domain.performance.evaluation import account_evaluation, has_evidence_refs, metric
from domain.domain.performance.evaluation_rolls import evaluate_roll_steps, quality_roll_links
from domain.domain.performance.evaluation_risk import evaluate_daily_risk
from domain.domain.performance.evaluation_quality import cycle_quality, cycle_branches
from domain.domain.performance.evaluation_trade_extremes import trade_extremes
from src.application.ledger.api import open_performance_query_repo, project_trade_event_log
from src.application.performance.evaluation_evidence import evaluation_input_digest, load_evaluation_evidence
from src.application.performance.evaluation_inventory import coverage_reports, delivery_evidence
from src.application.performance.evaluation_archive import attach_archives
from src.application.performance.evaluation_resources import resource_evidence
from src.application.performance.evaluation_stock_fees import sale_receipts
from src.application.performance.evaluation_custody import _binding_refs, custody_observations, latest_custody_window
from src.application.performance.evaluation_behavior import behavior_report, classify_openings, unproven_executions, withhold_unverified
from src.application.performance.evaluation_collateral import collateral_report, collateral_summary
from src.application.performance.evaluation_attribution import apply_stock_ownership, attribute_lots
from src.application.performance.evaluation_decisions import annotate_history
from src.application.performance.evaluation_branch_evidence import (
    branch_orders, bind_branch_orders, option_execution_conflict, prior_charge_evidence,
)
from src.application.performance.evaluation_scope import evaluation_snapshot, issue_scopes, scoped_inventory, affects, option_account_scopes
from src.application.performance.evaluation_occupation import StrategyOccupation
from src.application.performance.evaluation_pool import DynamicAllocation
from src.application.performance.evaluation_pool_returns import EconomicSources
from src.application.performance.evaluation_strategy import account_source_groups, strategy_entries, strategy_report, cycle_details, select_details
from src.application.performance.evaluation_lots import option_lot_contributions, aggregate_option_period
from src.application.performance.evaluation_wheel import wheel_perspectives
from src.application.performance.evaluation_capital import current_capital
from src.application.performance.evaluation_capital_history import capital_history, portfolio_concentration, portfolio_utilization
from src.application.performance.evaluation_normalization import normalize_terminal_aliases
from src.application.performance.evaluation_reconciliation import reconcile_sources
from src.application.performance.evaluation_options import option_specialties
from domain.domain.ledger.events import LedgerDiagnostic


def _report_period(requested, effective, automatic):
    after = getattr(effective, "balance_boundary", "before_events") == "after_events"
    result = {**requested.to_dict(), "balance_boundary": "after_events" if after else "before_events",
              "event_inclusion": "(start,end]" if after else "[start,end)",
              "valuation_open_at_ms": effective.effective_start_at_ms,
              "valuation_end_at_ms": effective.effective_end_exclusive_at_ms,
              "freshness_status": "current" if effective.is_current else "historical"}
    if automatic:
        result["requested_end_at_ms"] = requested.effective_end_exclusive_at_ms - 1
        result["snapshot_status"] = "unavailable" if effective.is_current else "matched"
        if not effective.is_current:
            result["status"] = "partial_cutoff"
        # Calendar event bounds stay half-open. Exact balance bounds above retain
        # the book's own timestamps, including an after-events closing tick.
        result["effective_end_exclusive_at_ms"] = effective.effective_end_exclusive_at_ms + int(after)
    return result


def build_evaluation_report(repo, *, period, accounts, broker, config_key, evidence_file=None, eval_view="overview",
                            eval_strategy=None, eval_symbol=None, config=None):
    reader = getattr(repo, "read_evaluation_inputs", None)
    if reader is None:
        path = getattr(repo, "db_path", None)
        if path is None:
            raise ValueError("evaluation requires a snapshot-capable canonical ledger")
        reader = open_performance_query_repo(path).read_evaluation_inputs
    evidence = load_evaluation_evidence(evidence_file)
    facts = evidence["facts"]
    if period.kind == "inception":
        try:
            period = inception_window(period, facts, accounts, broker)
        except ValueError as exc:
            raise PerformanceQueryError("READ_ERROR", "Strategy inception is unverified.",
                                        details={"reason_codes": ["strategy_inception_unverified"]}) from exc
    native = []
    archive = attach_archives(evidence, native=native, path=getattr(repo, "db_path", None), config=config, config_key=config_key,
                              accounts=accounts, broker=broker, period=period)
    source_snapshot = reader(accounts=tuple(accounts), broker=broker)
    snapshot = evaluation_snapshot(source_snapshot, period, accounts, broker)
    bindings = [r for r in facts.get("physical_account_bindings", []) if r.get("account") in accounts
                and (broker is None or r.get("broker") == broker)]
    bindings_by_scope = {}
    for row in bindings:
        identity = row["account"], row["broker"], row["currency"]
        if identity in bindings_by_scope and row != bindings_by_scope[identity]:
            bindings_by_scope[identity] = {**bindings_by_scope[identity], "_binding_conflict": True}
        else:
            bindings_by_scope[identity] = row
    bindings = list(bindings_by_scope.values())
    requested = period
    automatic = period.is_current and not period.explicit_end
    custody = custody_observations(facts, bindings_by_scope, period, use_archive=archive["status"] == "received")
    if automatic:
        selected = latest_custody_window(period, custody, bindings_by_scope, accounts, option_account_scopes(snapshot))
        if selected is not None:
            period = selected
            snapshot = evaluation_snapshot(source_snapshot, period, accounts, broker)
        else:
            # Keep all requested events, but the exclusive bound is one tick
            # in the future. A book there is not an observation as of now.
            snapshot["valuation_limit_ms"] = period.effective_end_exclusive_at_ms - 1
            custody = {key: [r for r in rows if r["observed_at_ms"] <= snapshot["valuation_limit_ms"]]
                       for key, rows in custody.items()}
    future_open_ids = {r["event_id"] for r in source_snapshot["trade_events"] if r.get("event_type") == "open"
                       and type(r.get("event_time_ms")) is int
                       and not precedes_cutoff(period, r["event_time_ms"], period.effective_end_exclusive_at_ms)}
    snapshot, normalization = normalize_terminal_aliases(snapshot, facts, end_ms=period.effective_end_exclusive_at_ms, include_end=getattr(period, "balance_boundary", "before_events") == "after_events")
    account_results = []
    seen = set()
    for binding in bindings:
        key = (binding["account"], binding["broker"], binding["currency"])
        if key in seen:
            continue
        seen.add(key)
        account_results.append({"account": key[0], "broker": key[1], "currency": key[2],
            **({name: metric(missing=("physical_account_binding_conflict",))
                for name in ("net_pnl", "twr", "annualized_twr")} if binding.get("_binding_conflict") else
               account_evaluation(facts, account=key[0], broker=key[1], currency=key[2],
                                  start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
                                  balance_boundary=getattr(period, "balance_boundary", "before_events")))})
    projected = project_trade_event_log(snapshot["trade_events"])
    projection = projected.ledger_projection
    projection.diagnostics.extend(LedgerDiagnostic(event_id=row["event_id"], severity="error", code=row["code"],
        message="zero-price terminal lacks verified cause", account=row["account"], broker=row["broker"])
        for row in snapshot["evaluation_diagnostics"])
    effective_events = [r for r in projection.effective_cash_events if r.contract_key.account in accounts
                        and (broker is None or r.contract_key.broker == broker)
                        and precedes_cutoff(period, r.event_time_ms, period.effective_end_exclusive_at_ms)]
    event_by_id = {r.event_id: r for r in effective_events}
    links = []
    for link in facts.get("roll_step_links", []):
        if not isinstance(link.get("open_event_id"), str) or not isinstance(link.get("close_event_id"), str):
            continue
        opened = event_by_id.get(link.get("open_event_id"))
        if opened is not None and period.contains(opened.event_time_ms):
            links.append(link)
    scoped_errors = [r for r in projection.diagnostics if r.severity == "error"
                     and (not r.account or r.account in accounts) and (not broker or not r.broker or r.broker == broker)]
    projection_issues = issue_scopes(snapshot, scoped_errors)
    rolls = evaluate_roll_steps(effective_events, links)
    roll_coverage = metric(len(rolls), missing=("effective_trade_projection_conflict",) if scoped_errors else ())
    physical_refs = _binding_refs(bindings_by_scope, facts.get("physical_account_bindings", ()))
    order_refs = {scope: None for scope, binding in bindings_by_scope.items()
                  if binding.get("physical_account_ref") or binding.get("_binding_conflict")}
    order_refs.update(physical_refs)
    delivery = delivery_evidence(projection, facts, period, physical_refs=order_refs)
    end_projection = delivery.economic_projection(projection)
    ownership, decision_versions, pairs = attribute_lots(snapshot, facts, projected=projected, period=period,
        db_path=getattr(repo, "db_path", None), physical_refs=physical_refs)
    bounds, observations, resource_sources, resource_refs = resource_evidence(
        native, period, physical_refs, operator_bound=archive["status"] == "operator_bound")
    digest = evaluation_input_digest(snapshot, evidence, context={"period": [period.effective_start_at_ms,
        period.effective_end_exclusive_at_ms, getattr(period, "balance_boundary", "before_events"),
        period.reporting_timezone], "accounts": list(accounts),
        "broker": broker, "config_key": config_key, "decisions": decision_versions,
        **({"resource_sources": resource_sources} if resource_sources else {})})
    # A disputed execution can look identical to disputed intent after the
    # strategy projector. Recheck the same effective fills, even without orders.
    order_evidence = branch_orders(effective_events, order_refs, end_projection.allocations)
    allocation_openings = defaultdict(set)
    for allocation in end_projection.allocations:
        allocation_openings[allocation.close_event_id].add(allocation.open_event_id)
    # Stock receipt defects are assessed at delivery. A contradictory option
    # event (including expire_close / assignment / exercise) must not be dropped.
    option_disputed = {}
    for key, reason in order_evidence[2].items():
        event = event_by_id[key]
        if event.event_type in ("open", "close", "expire_close"):
            option_disputed[key] = reason
        else:
            opening_refs = tuple(order_evidence[1].get(oid) for oid in allocation_openings[key])
            option_reason = option_execution_conflict(event, order_refs, opening_refs)
            if option_reason is not None:
                option_disputed[key] = option_reason
    disputed_events = unproven_executions(effective_events, disputed_events=option_disputed)
    conflicts = disputed_events & ownership.keys()
    terminal_gaps = {key: option_disputed.get(key) or order_evidence[2].get(key, "execution_allocation_unverified")
                     for key in disputed_events - conflicts}
    option_lots = option_lot_contributions(snapshot, facts, projection=end_projection, period=period,
                                           accounts=accounts, broker=broker, ownership=ownership,
                                           terminal_gaps=terminal_gaps,
                                           archive_custody=custody if archive["status"] == "received" else None)
    withhold_unverified(option_lots, conflicts, order_evidence[2])
    quality_links = quality_roll_links(event_by_id, facts.get("roll_step_links", []))
    assigned = scoped_inventory(snapshot, facts, period=period, accounts=accounts, broker=broker,
                                custody=custody, delivery=delivery)
    snapshot, facts, shared_fees, fee_preview = sale_receipts(
        snapshot, facts, bindings_by_scope, assigned, period)
    if fee_preview["applied_fills"]:
        assigned = scoped_inventory(snapshot, facts, period=period, accounts=accounts, broker=broker,
                                    custody=custody, delivery=delivery)
    if any(fee_preview.values()):
        normalization["stock_sale_fees"] = fee_preview
    all_delivery_gaps, paired_legs = apply_stock_ownership(assigned, option_lots, period, pairs, delivery)
    annotate_history(facts.get("strategy_attribution_links", ()), projection.effective_open_events,
                     snapshot["trade_events"], physical_refs, option_lots)
    classify_openings(option_lots, ownership, assigned, all_delivery_gaps, conflicts)
    delivery_gaps = [row for row in all_delivery_gaps if row["attribution"] != "excluded"]
    branches = cycle_branches(option_lots, quality_links, paired_legs=paired_legs)
    branch_income = []
    reconciliation = reconcile_sources(snapshot, facts, projection=projection, option_lots=option_lots,
        assigned=assigned, accounts_result=account_results, period=period, accounts=accounts, broker=broker,
        projection_issues=projection_issues, delivery_gaps=delivery_gaps, branch_income=branch_income,
        prior_charges=prior_charge_evidence(snapshot, facts, bindings_by_scope, assigned, period))
    specialties = option_specialties(snapshot, facts, projection=end_projection, option_lots=option_lots,
        stocks=assigned.get("lots", []), period=period, accounts=accounts, broker=broker,
        conflict=bool(scoped_errors), roll_links=quality_links, branches=branches)
    sample_groups, outcomes = [], []
    verified_branches = [r for r in branches if r["attribution"] == "verified"
                         and not affects((r["account"], r["broker"], r["currency"]), projection_issues)]
    bind_branch_orders(verified_branches, order_evidence)
    quality = cycle_quality(option_lots, assigned.get("lots", []), start=period.effective_start_at_ms,
                            end=period.effective_end_exclusive_at_ms, include_end=getattr(period, "balance_boundary", "before_events") == "after_events",
                            branches=verified_branches, sample_groups=sample_groups, branch_income=branch_income, outcomes=outcomes)
    quality_missing = (["effective_trade_projection_conflict"] if scoped_errors else [])
    if "coverage" in assigned and assigned["coverage"]["value"] is None:
        quality_missing.append("assigned_stock_projection_unverified")
    wheel_facts = []
    for instance in facts.get("wheel_metadata", []):
        if instance.get("account") not in accounts or (broker and instance.get("broker") != broker):
            continue
        bound = instance.get("option_bindings")
        if isinstance(bound, list):
            instance = {**instance, "option_bindings": [r for r in bound if not isinstance(r, dict)
                or not isinstance(r.get("open_event_id"), str) or r["open_event_id"] not in future_open_ids]}
        wheel_facts.append(instance)
    wheels = wheel_perspectives(wheel_facts, projection=end_projection, option_lots=option_lots,
        stock_lots=assigned.get("lots", []), stock_events=assigned.get("sales", []),
        stock_event_times={row.get("stock_event_id"): row.get("trade_time_ms", 0) for row in snapshot["assigned_stock_events"]},
        accounts=accounts, broker=broker, period=period) if not scoped_errors else []
    coverage = coverage_reports(facts.get("stock_inventory_baselines", []), projection=end_projection,
                                accounts=accounts, broker=broker, at_ms=period.effective_end_exclusive_at_ms,
                                projection_conflict=bool(scoped_errors), balance_boundary=getattr(period, "balance_boundary", "before_events"))
    capital = current_capital(facts, projection=end_projection, accounts=accounts, broker=broker,
                               at_ms=period.effective_end_exclusive_at_ms, projection_conflict=bool(scoped_errors),
                               balance_boundary=getattr(period, "balance_boundary", "before_events"))
    history = capital_history(facts, period=period, accounts=accounts, broker=broker,
        projection_conflict=bool(scoped_errors))
    for execution in capital:
        match = next((r for r in history if all(r[k] == execution[k] for k in ("account", "broker", "currency"))), None)
        if match:
            execution.update({k: v for k, v in match.items() if k not in {"account", "broker", "currency"}})
        execution.pop("investment_concentration", None)
        execution.pop("candidate_scenario", None)
    concentration = portfolio_concentration(snapshot, facts, period=period, accounts=accounts, broker=broker,
        projection=end_projection, projection_conflict=bool(scoped_errors))
    portfolio_capital = portfolio_utilization(facts, period=period, accounts=accounts, broker=broker, projection_conflict=bool(scoped_errors))
    risk, sharpe = [], []
    for binding in bindings:
        daily = []
        cutoffs = binding.get("daily_cutoffs_ms", [])
        valid_calendar = (not binding.get("_binding_conflict") and has_evidence_refs(binding, "calendar_evidence_refs") and len(cutoffs) >= 2
                          and cutoffs == sorted(set(cutoffs)) and cutoffs[0] == period.effective_start_at_ms
                          and cutoffs[-1] == period.effective_end_exclusive_at_ms)
        if valid_calendar:
            for left, right in zip(cutoffs, cutoffs[1:]):
                day = account_evaluation(facts, account=binding["account"], broker=binding["broker"],
                                         currency=binding["currency"], start=left, end=right,
                                         balance_boundary=getattr(period, "balance_boundary", "before_events"))
                rf = [r for r in facts.get("risk_free_rate_series", []) if r.get("at_ms") == right
                      and r.get("currency") == binding["currency"]]
                rf = list({str(sorted(r.items())): r for r in rf}.values())
                daily.append({"twr": day["twr"]["value"], "status": day["twr"]["status"], "evidence_refs": binding.get("calendar_evidence_refs"),
                              "start_at_ms": left, "end_at_ms": right, "net_pnl": day["net_pnl"],
                              "risk_free_daily_return": rf[0].get("daily_return") if len(rf) == 1 else None,
                              "rf_evidence_refs": rf[0].get("evidence_refs") if len(rf) == 1 else None})
        risks, ratio = evaluate_daily_risk(daily, complete=valid_calendar,
                                          start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms,
                                          calendar_timezone=binding.get("calendar_timezone"))
        scope = {k: binding[k] for k in ("account", "broker", "currency")}
        risk.append({**scope, "metrics": risks})
        sharpe.append({**scope, "sharpe": ratio})
    risk_by_scope = {(r["account"], r["broker"], r["currency"]): r for r in risk}
    native_scopes = {(lot.contract_key.account, lot.contract_key.broker, lot.currency) for lot in end_projection.lots
                     if lot.contract_key.account in accounts and (not broker or lot.contract_key.broker == broker)}
    native_scopes.update((g["account"], g["broker"], g["currency"]) for g in sample_groups)
    for account, owner, currency in sorted(native_scopes | set(risk_by_scope), key=lambda key: tuple(str(v or "") for v in key)):
        row = risk_by_scope.get((account, owner, currency))
        if row is None:
            missing_daily, _ = evaluate_daily_risk([], complete=False, start=period.effective_start_at_ms, end=period.effective_end_exclusive_at_ms)
            row = {"account": account, "broker": owner, "currency": currency, "metrics": missing_daily}
            risk.append(row)
        row["metrics"]["single_trade_extremes"] = trade_extremes(sample_groups, facts.get("settlement_confirmations", []),
            account=account, broker=owner, currency=currency, projection_conflict=affects((account, owner, currency), projection_issues),
            assigned_conflict=affects((account, owner, currency), assigned["issues"] + delivery_gaps))
    unbound_accounts = sorted(set(accounts) - {r["account"] for r in bindings})
    capital_missing = (["effective_trade_projection_conflict"] if scoped_errors else [])
    if set(accounts) - {row["account"] for row in capital if row.get("broker") and row.get("currency")}:
        capital_missing.append("capital_account_scope_uncollected")
    wheel_missing = (["effective_trade_projection_conflict"] if scoped_errors else [])
    if not wheels and wheel_facts:
        wheel_missing.append("wheel_instance_metadata_uncollected")
    wheel_missing.extend(reason for view in wheels for reason in view["coverage"]["missing_reasons"])
    contributions = {"option": aggregate_option_period(option_lots, diagnostics=[r.code for r in scoped_errors]),
                     "assigned_stock": assigned, "option_lots": option_lots, **reconciliation}
    entries, originals = strategy_entries(snapshot, facts, period, end_projection, contributions, all_delivery_gaps, projection_issues)
    for row in entries:
        if row.get("open_event_id") in conflicts or row.get("source_assignment_event_id") in terminal_gaps:
            for key in ("value", "realized", "cny"):
                reason = terminal_gaps.get(row.get("source_assignment_event_id")) or order_evidence[2].get(
                    row["open_event_id"], "execution_allocation_unverified")
                row[key] = metric(missing=[*row[key]["missing_reasons"], reason])
    contributions.update(account_source_groups(contributions["sources"], entries, projection_issues, assigned["issues"] + delivery_gaps))
    occupation = StrategyOccupation(snapshot, facts, period, option_lots, assigned, accounts=accounts, broker=broker,
        issues=[r for r in projection_issues if r["source_kind"] != "stock"] + delivery_gaps)
    # An earlier balance observation can be in range even when the paired
    # position is not. Its owner is authoritative only for collateral.
    mismatches = {k for k, owner in order_evidence[1].items()
                  if k in event_by_id and (reference := resource_refs.get((
                      event_by_id[k].contract_key.account, event_by_id[k].contract_key.broker,
                      event_by_id[k].currency))) and reference != owner}
    collateral = collateral_report(option_lots, delivery, period, custody, disputed_events | mismatches, projection_issues,
                                   {row.get("open_event_id") for row in originals}, native=bounds)
    sources = EconomicSources(snapshot, facts, period, end_projection, ownership, option_lots, assigned, delivery,
        custody, use_archive=archive["status"] == "received", accounts=accounts, broker=broker, issues=projection_issues)
    allocation = DynamicAllocation(sources, occupation, physical_refs)
    homepage, details = strategy_report(entries, facts=facts, period=period, quality=quality, capital=occupation,
                                        accounts=accounts, broker=broker, bindings=bindings, allocation=allocation, option_lots=option_lots,
                                        collateral_currencies={r["currency"] for r in collateral if r["currency"]})
    strategy_count = sum(not row.get("collateral_only") for row in homepage)
    details["behavior"] = behavior_report(homepage, entries, originals, option_lots, conflicts, period,
                                          projection_issues, assigned, snapshot["assigned_stock_events"],
                                          shared_fees=shared_fees, fee_preview=fee_preview)
    details["capital"] = allocation.details
    details["collateral"] = collateral
    for row in homepage:
        row["risk"]["collateral"] = collateral_summary([r for r in collateral if r["currency"] == row["currency"]])
    details["gaps"] = [{**r, "reasons": sorted(set(r["attribution_reasons"] + r["value"]["missing_reasons"]
                       + ([r["execution_gap"]] if "execution_gap" in r else [])))}
                       for r in entries if r["attribution"] != "verified" and r["attribution"] != "excluded"
                       or r["value"]["value"] is None or "execution_gap" in r]
    details["gaps"].extend(r for r in originals if r["source_kind"] == "delivery" and r["attribution"] == "excluded")
    details["cycle"] = cycle_details(outcomes, strategy=eval_strategy if eval_view == "cycle" else None)
    selected = select_details(details, eval_view, eval_strategy, eval_symbol, overview=homepage,
                              sources=contributions["sources"])
    return {"schema_version": "performance_evaluation.report.v2", "basis": "evaluation",
            "period": _report_period(requested, period, automatic),
            "scope": {"config_key": config_key, "accounts": list(accounts), "broker": broker},
            "quality": {"input_digest": digest, "source_status": snapshot["source_status"],
                        "supplemental_evidence": evidence["status"], "archive": archive, "normalization": normalization,
                        "strategy_coverage": metric(strategy_count, missing=() if strategy_count else ("strategy_activity_unproven",))},
            "primary_view": "behavior", "homepage": homepage, "detail": selected,
            "accounting": {"equity": {"accounts": account_results,
                           "coverage": metric(len(account_results), missing=("physical_account_binding_uncollected",)
                                              if unbound_accounts else (), unbound_accounts=unbound_accounts)},
                           "contributions": contributions},
            "analysis": {"collateral": {"scope": "native_cash_or_deliverable_stock", "lots": collateral},
                         "account_risk": {"accounts": risk, "coverage": metric(len(risk),
                            missing=("effective_trade_projection_conflict",) if scoped_errors else ())},
                         "account_sharpe": {"accounts": sharpe},
                         "capital": {"execution_accounts": capital, "cc_coverage": coverage,
                            "resource_observations": observations,
                            "capital_accounts": history, "portfolio_concentration": concentration,
                            "portfolio_utilization": portfolio_capital, "coverage": metric(len(capital), missing=capital_missing)},
                         "trade_quality": {"cycles": quality, "sample_groups": sample_groups,
                            "coverage": metric(len(quality), missing=quality_missing),
                            "details": {"roll_steps": rolls, "roll_coverage": roll_coverage, **specialties}}},
            "perspectives": {"wheel": wheels, "wheel_coverage": metric(len(wheels),
                missing=wheel_missing, status="not_applicable" if not wheel_facts and not wheel_missing else None)},
            "policy_assumptions": {"unconfirmed_recommendations": "pending_confirmation"}}
