"""Documented intent and group identity, independently of direction-based classification."""
from __future__ import annotations

from collections import defaultdict
import json
import re

from domain.domain.assigned_stock import stock_settlement_time_ms
from domain.domain.combo_identity import validate_combo_identity
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.projection import _valid_combo_pair
from domain.domain.performance.evaluation import number
from domain.domain.performance.evaluation_window import precedes_cutoff
from domain.domain.trade_contract_identity import stock_settlement_side
from domain.domain.strategy_membership import resolve_option_strategy_membership, resolve_strategy_metadata
from domain.domain.trade_execution import (
    execution_identity_from_input, ledger_close_allocation_set_is_complete, legacy_open_execution_input_from_event,
)
from domain.domain.wheel.projection import (
    effective_wheel_events, lot_strategy_metadata_from_trade_events, ordinary_attribution_decision,
)
from src.application.futu_position_book import evidence_digest
from src.application.ledger.api import (
    project_trade_event_log, resolve_combo_assignment_proof, resolve_combo_group_membership, valid_void_target_event_id,
)
from src.application.performance.evaluation_decisions import decision_claims, event_physical_ref, execution_for


def scope_of(row):
    return row["account"], row["broker"], row["currency"]


def lifecycle_allocation_key(event):
    """Group only declared siblings of a physical allocation, including historical cases."""
    raw = event.raw_payload
    if raw.get("manual_request_id"):
        return "manual", str(raw["manual_request_id"])
    if raw.get("case_id"):
        return "case", str(raw["case_id"]), str(raw.get("evidence_id") or raw.get("evidence_ids") or "")
    # The Bot records manual expiry under a signed operation's evidence marker,
    # without setting case_id or manual_request_id. Require its writer shape.
    evidence = raw.get("evidence_ids")
    resolution = raw.get("close_target_resolution")
    if (event.event_type == "expire_close" and event.source == "option_lifecycle_decision"
            and raw.get("source") == "om option lifecycle" and raw.get("source_type") == "system_trade_event"
            and isinstance(resolution, dict) and resolution.get("source") == "lifecycle_expire_close"
            and resolution.get("status") == "resolved" and "contracts" in raw
            and isinstance(evidence, list) and len(evidence) == 1 and isinstance(evidence[0], str)
            and re.fullmatch(r"manual-operation:\S+:[0-9a-f]{64}", evidence[0])):
        return "manual_expiry", evidence[0]
    return "event", event.event_id


def lifecycle_fifo_complete(group):
    """A manual FIFO split can carry a target manifest without broker deal keys."""
    resolution = group[0]["raw_payload"]["close_target_resolution"]
    if len({r["event_type"] for r in group}) != 1:
        return False
    if any(row["raw_payload"]["close_target_resolution"] != resolution for row in group):
        return False
    # The lifecycle writer stores the child count here and the source total in
    # the shared resolution. Broker quantities still describe the whole fill.
    rows = []
    for row in group:
        raw = row["raw_payload"]
        if (row["event_type"] in {"expire_close", "assignment", "exercise"}
                and raw.get("source") == "om option lifecycle" and raw.get("source_type") == "system_trade_event"
                and "contracts" in raw):
            if ("targets" not in resolution or number(raw["contracts"]) != row["contracts"]
                    or raw.get("target_lot_id") != row["target_lot_id"] or raw.get("record_id") != row["target_lot_id"]):
                return False
            row = {**row, "raw_payload": {k: v for k, v in raw.items() if k != "contracts"}}
        rows.append(row)
    if not ledger_close_allocation_set_is_complete(rows):
        return False
    if "targets" not in resolution:
        return True
    targets = resolution["targets"]
    return (len(targets) == len(group) and
            {t["record_id"]: t["contracts_to_close"] for t in targets}
            == {r["target_lot_id"]: r["contracts"] for r in group})


def _position_fields_match(raw, event):
    return (raw.get("position_side", event.position_side) == event.position_side
            and raw.get("position_key", event.position_key) == event.position_key)


def _original_members(record, group, opens, roles, lot_ids):
    """Verify the signed source before interpreting legacy derived display fields."""
    source = json.loads(record["raw_json"])
    checked = validate_combo_identity(source)
    first = opens[record["funding_put_open_event_id"]]
    key = first.contract_key
    if (checked.status != "valid" or checked.identity_hash != record["identity_hash"]
            or source["group_id"] != group or source["account"] != key.account
            or source["symbol"] != key.underlying_symbol or source["strategy"] != "combo_yield"
            or source["original_contracts"] != first.contracts
            or any(source[k] != record[k] for k in ("schema_version", "account", "symbol", "strategy",
                                                     "original_contracts", "identity_hash"))):
        raise ValueError("pair identity conflict")
    for role in ("funding_put", "participation_call"):
        opening = source[role + "_open_event_id"]
        event = opens[opening]
        lot_id = source[role + "_record_id"]
        raw = source[role + "_contract_key"]
        if (roles[opening] != role or opening != record[role + "_open_event_id"]
                or lot_id != record[role + "_record_id"] or lot_id != lot_ids[opening]
                or json.loads(record[role + "_contract_key"]) != raw
                or not _position_fields_match(raw, event)
                or ContractKey.from_values(**{k: v for k, v in raw.items()
                                               if k not in ("position_side", "position_key")}) != event.contract_key):
            raise ValueError("pair execution conflict")
    return source


def _same_terms(opened, lot):
    return (opened.contract_key == lot.contract_key and opened.currency == lot.currency
            and opened.multiplier == lot.multiplier and opened.position_side == lot.position_side
            and opened.contracts == lot.contracts_opened)


def _exercise_members(event, group, roles, opens, lot_ids, rows):
    """Check the actual long leg and its peer immediately before exercise."""
    prefix = [r for r in rows if r["event_time_ms"] < event.event_time_ms]
    ids = {r["event_id"] for r in prefix}
    prefix.extend(r for r in rows if r["event_id"] not in ids and valid_void_target_event_id(r) in ids)
    projected = project_trade_event_log(prefix)
    membership = resolve_combo_group_membership(group_id=group, account=event.contract_key.account,
        expected_symbol=event.contract_key.underlying_symbol, trade_events=prefix, projected_position_lots=projected.lots)
    prior = {r["open_event_id"]: r["role"] for r in membership.fact["member_bindings_for_current_account"]}
    if membership.fact["status"] != "exact" or prior != roles:
        return False
    lots = {lot.open_event_id: lot for lot in projected.ledger_projection.lots}
    if any(lots[k].lot_id != lot_ids[k] or not _same_terms(opens[k], lots[k]) for k in roles):
        return False
    target, = (lots[k] for k in roles if lots[k].lot_id == event.target_lot_id)
    return (target.position_side == event.position_side == "long" and event.contract_key == target.contract_key
            and event.multiplier == target.multiplier and event.currency == target.currency)


def _groups(snapshot, opens, lot_ids, metadata, projected, executions, physical_refs):
    """Resolve native membership first. An orphaned group leg is never ordinary by default."""
    group_members, identities, claims = defaultdict(set), defaultdict(list), defaultdict(list)
    pairs = []
    lots = {lot.open_event_id: lot for lot in projected.ledger_projection.lots}
    rejected, rejected_lots = set(), set()
    for diagnostic in projected.ledger_projection.diagnostics:
        if diagnostic.code in ("csp_lc_membership_incomplete", "cc_lp_membership_incomplete", "combo_membership_incomplete"):
            rejected.add(diagnostic.details.get("strategy_group_id"))
            rejected_lots.update(diagnostic.details.get("target_lot_ids", ()))
    stored = {r["event_id"]: r for r in snapshot["trade_events"] if r["event_type"] == "open"}
    for key in opens:
        group = resolve_strategy_metadata(metadata.get(lot_ids[key])).metadata.strategy_group_id
        if group:
            group_members[group].add(key)
    for record in snapshot.get("strategy_group_identities", []):
        group = record["group_id"]
        group_members[group].update((record["funding_put_open_event_id"], record["participation_call_open_event_id"]))
        identities[group].append(record)
    for group, ids in group_members.items():
        selected = sorted(ids & opens.keys())
        if not selected:
            continue
        owner = None
        try:
            first = opens[selected[0]]
            key = first.contract_key
            if group in rejected or any(lot_ids[i] in rejected_lots for i in selected):
                raise ValueError("pair rejected by ledger projection")
            membership = resolve_combo_group_membership(group_id=group, account=key.account,
                expected_symbol=key.underlying_symbol, trade_events=snapshot["trade_events"], projected_position_lots=projected.lots)
            roles = {b["open_event_id"]: b["role"] for b in membership.fact["member_bindings_for_current_account"]}
            if membership.fact["status"] != "exact" or len(ids) != 2 or set(roles) != ids or len(selected) != 2:
                raise ValueError("incomplete pair")
            families, physical = set(), set()
            native = set()
            for identity in selected:
                event = opens[identity]
                member = resolve_option_strategy_membership(event.contract_key, event.position_side,
                    metadata[lot_ids[identity]], valid_combo_group_ids={group})
                if (member.issues or member.leg_role != roles[identity] or event.contract_key.broker != key.broker
                        or not _position_fields_match(stored[identity]["contract_key"], event)
                        or not _same_terms(TradeEvent.from_dict(stored[identity]), lots[identity])
                        or event.contracts != first.contracts or event.currency != first.currency):
                    raise ValueError("pair conflict")
                families.add(member.strategy)
                ref = event_physical_ref(event, executions[identity])
                if ref:
                    physical.add(ref)
                    execution = executions[identity] or {}
                    if any(source.get(field) == "REAL" for source in (
                            event.raw_payload, execution.get("broker_account_ref", {}), event.raw_payload.get("broker_account_ref"))
                            if isinstance(source, dict) for field in ("environment", "trade_env", "trd_env")):
                        native.add(identity)
            scope = (key.account, key.broker, first.currency)
            if scope in physical_refs:
                if not physical_refs[scope]:
                    raise ValueError("conflicting physical binding")
                physical.add(physical_refs[scope])
            if len(physical) > 1:
                raise ValueError("physical account conflict")
            if len(families) != 1 or not families <= {"csp_lc", "cc_lp"}:
                raise ValueError("pair direction conflict")
            family = families.pop()
            members = {roles[i]: lots[i] for i in selected}
            put, call = ("funding_put", "participation_call") if family == "csp_lc" else ("long_put", "short_call")
            if not _valid_combo_pair(members[put], members[call], kind=family):
                raise ValueError("invalid pair structure")
            originals = []
            # A canonical signature may describe an opening stored with a legacy key, or vice versa.
            contract_keys = [stored[i]["contract_key"] for i in selected]
            if family == "csp_lc" or identities[group]:
                record, = identities[group]
                source = _original_members(record, group, opens, roles, lot_ids)
                contract_keys.extend(source[role + "_contract_key"] for role in (put, call))
                originals.append(source)
            if (any("position_key" in raw for raw in contract_keys)
                    and scope not in physical_refs and native != ids):
                raise ValueError("unbound historical pair")
            for event in projected.ledger_projection.effective_cash_events:
                if (event.event_type not in ("exercise", "assignment")
                        or event.target_lot_id not in membership.global_current_lot_ids):
                    continue
                ref = event_physical_ref(event, event.raw_payload.get("execution_input"))
                if ref:
                    physical.add(ref)
                    if len(physical) > 1:
                        raise ValueError("delivery account conflict")
                if event.event_type == "exercise":
                    if not _exercise_members(event, group, roles, opens, lot_ids, snapshot["trade_events"]):
                        raise ValueError("pair not effective at exercise")
                elif event.event_type == "assignment" and event.position_side == "short":
                    proof, _ = resolve_combo_assignment_proof(assignment=event, group_id=group,
                        trade_events=snapshot["trade_events"], identities=originals)
                    if proof != family:
                        raise ValueError("pair not effective at assignment")
            owner = family
            pairs.append((family, roles))
        except (KeyError, TypeError, ValueError, AttributeError):
            pass
        for identity in selected:
            claims[identity].append((group, owner))
    return claims, pairs


def _require_complete_pairs(option_lots, pairs, invalid_deliveries, deferred):
    """Keep branch roles separate from recognition of period stock and cash."""
    by_open = {lot["open_event_id"]: lot for lot in option_lots}
    names = {"funding_put": "csp", "short_call": "cc", "participation_call": "long_call", "long_put": "long_put"}
    legs = {}
    for family, roles in pairs:
        members = [by_open[key] for key in roles if key in by_open]
        if (len(members) == 2 and invalid_deliveries.isdisjoint(roles)
                and all(lot["attribution"] == "verified" and lot["strategy"] == family
                        and lot["verified_contracts"] == lot["contracts_opened"] for lot in members)):
            for key, role in roles.items():
                legs[key] = (family, names[role])
            if deferred.isdisjoint(roles):
                for lot in members:
                    lot["leg"] = legs[lot["open_event_id"]][1]
                continue
            # A proved later delivery can leave the period pair unresolved.
            # Only independent, already completed allocations retain a vote.
        for lot in members:
            reasons = set(lot["attribution_reasons"]) | {"strategy_group_identity_conflict"}
            lot.update(strategy="unattributed", attribution="pending", verified_contracts=0,
                       attribution_reasons=sorted(reasons))
    return legs


def _conflicts(snapshot, end, trade_rows):
    raw_events = snapshot.get("wheel_events", [])
    if not isinstance(raw_events, (list, tuple)):
        return set(), {}, {None}
    rows, corrupted_accounts = [], set()
    for record in raw_events:
        if not isinstance(record, dict):
            corrupted_accounts.add(None)
            continue
        raw_account = record.get("account")
        account = raw_account.strip().lower() if isinstance(raw_account, str) and raw_account.strip() else None
        row = dict(record)
        try:
            lot_id = row.pop("lot_id")
            if lot_id is not None and not isinstance(lot_id, str):
                raise ValueError("invalid wheel event lot_id")
            branch_raw = row.get("wheel_branch_id")
            if branch_raw is not None and not isinstance(branch_raw, str):
                raise ValueError("invalid wheel event wheel_branch_id")
            payload_raw = row.pop("payload_json")
            if not isinstance(payload_raw, str):
                raise ValueError("invalid wheel event payload_json")
            payload = json.loads(payload_raw)
            if not isinstance(payload, dict):
                raise ValueError("invalid wheel event payload")
            row["stock_lot_id"] = lot_id
            row["payload"] = payload
        except (KeyError, ValueError, TypeError):
            corrupted_accounts.add(account)
            continue
        if account is None:
            corrupted_accounts.add(None)
            continue
        branch = (branch_raw or lot_id or "").strip()
        if not branch:
            corrupted_accounts.add(account)
            continue
        rows.append(row)
    statuses = {}
    _, errors = effective_wheel_events(rows, as_of_ms=end, trade_events=trade_rows,
        known_trade_event_ids={r["event_id"] for r in trade_rows}, conflict_statuses=statuses)
    for (acc, _), codes in errors.items():
        if {"invalid_wheel_event", "wheel_event_id_conflict"} & codes:
            corrupted_accounts.add(acc or None)
    return ({key for row in statuses.values() if not row["resolved"] for key in row["execution_keys"]},
            errors, corrupted_accounts)


def _ownership(opened, original, payload, ordinary, groups, claims, blocked):
    resolved = resolve_strategy_metadata(payload)
    meta = resolved.metadata
    # The effective event already contains adjust patches, including ordinary
    # leg defaults. Inspect the actual opening for independent explicit proof.
    explicit = resolve_strategy_metadata(original)
    member = resolve_option_strategy_membership(opened.contract_key, opened.position_side, payload)
    sources, issues, owners = [], [], set()
    quantity = opened.contracts
    if blocked or resolved.issues or explicit.issues:
        issues.append("strategy_attribution_conflict")
    if groups:
        sources.extend("group:ref_" + evidence_digest(group)[:20] for group, _ in groups)
        if len(groups) != 1 or not groups[0][1]:
            issues.append("strategy_group_identity_conflict")
        else:
            owners.add(groups[0][1])
    elif meta.strategy_group_id or meta.strategy == "combo_yield":
        issues.append("strategy_group_identity_unverified")
    elif member.issues:
        issues.extend(member.issues)
    elif meta.strategy in {"other", "non_strategy", "excluded"}:
        owners.add("other")
        sources.append("explicit_other")
    elif meta.strategy == "wheel" and member.strategy == "wheel":
        owners.add(member.parent_universe)
        sources.append("wheel_link")
    elif meta.strategy in {"sell_put", "sell_call"}:
        # The ordinary reconciliation patch writes a default leg name to exit
        # competing groups. It does not assert involvement in a managed strategy.
        declared = explicit.metadata.strategy
        if declared in {"sell_put", "sell_call"} and declared != meta.strategy:
            issues.append("strategy_attribution_conflict")
        if declared == meta.strategy or not ordinary:
            owners.add(member.strategy)
            sources.append("explicit_strategy")
    elif meta.strategy or meta.leg_role or meta.source_wheel_branch_id:
        issues.append("unsupported_strategy_relationship")
    unique = set(claims)
    if unique:
        sources.extend("decision:ref_" + evidence_digest(item[2:])[:20] for item in unique if item)
        if len(unique) != 1 or None in unique:
            issues.append("decision_execution_chain_unverified")
        else:
            owner, count, _, _ = next(iter(unique))
            if not owners:
                quantity = count
            owners.add(owner)
    if len(owners) > 1:
        issues.append("strategy_attribution_conflict")
    if not owners and not issues:
        issues.append("strategy_ownership_unproven")
    owner = next(iter(owners)) if not issues else "unattributed"
    status = "pending" if issues else "excluded" if owner == "other" else "verified"
    if status == "verified" and quantity != opened.contracts:
        status = "partial"
        issues.append("strategy_execution_partially_attributed")
    return {"strategy": owner, "declared_strategy": meta.strategy or None, "attribution": status,
            "verified_contracts": quantity if status in {"verified", "partial"} else 0,
            "attribution_reasons": sorted(set(issues)), "attribution_sources": sorted(set(sources))}


def _ordinary_defaults(events, metadata, accepted):
    """An incomplete ordinary patch can write a leg name without a valid attribution decision."""
    defaults, prior = {}, defaultdict(list)
    voided = {valid_void_target_event_id(r) for r in events if r.get("event_type") == "void"}
    updates = [r for r in events if r.get("event_type") == "adjust" and r["event_id"] not in voided]
    for row in sorted(updates, key=lambda r: (r.get("event_time_ms") or 0, r["event_id"])):
        raw = row.get("raw_payload") or {}
        patch = raw.get("patch")
        lot = row.get("target_lot_id") or raw.get("target_lot_id")
        prior[lot].append(row)
        if not isinstance(patch, dict) or "strategy" not in patch:
            continue
        if "attribution_decision" in raw and row["event_id"] not in accepted:
            continue
        if raw.get("attribution_action") == "ordinary":
            defaults[lot] = "ordinary_default"
        else:
            defaults.pop(lot, None)
    for lot, rows in prior.items():
        decision = ordinary_attribution_decision(rows, lot, metadata=metadata, accepted=accepted, allow_rule=True)
        if decision:
            defaults[lot] = "ordinary_" + decision["raw_payload"]["attribution_origin"]
    return defaults


def attribute_lots(snapshot, facts, *, projected, period, db_path, physical_refs):
    projection = projected.ledger_projection
    opens = {e.event_id: e for e in projection.effective_open_events if e.asset_type == "option"}
    lot_ids = {lot.open_event_id: lot.lot_id for lot in projection.lots}
    trade_rows = snapshot["trade_events"]
    original = {r["event_id"]: r.get("raw_payload") or {} for r in trade_rows if r["event_type"] == "open"}
    by_scope, metadata, ordinary, invalid = defaultdict(list), {}, {}, set()
    for row in trade_rows:
        key = row.get("contract_key") or {}
        by_scope[key.get("account"), key.get("broker")].append(row)
    for scope, events in by_scope.items():
        try:
            accepted = set()
            resolved = lot_strategy_metadata_from_trade_events(events, accepted_proof_event_ids=accepted)
            metadata.update(resolved)
            ordinary.update(_ordinary_defaults(events, resolved, accepted))
        except (KeyError, TypeError, ValueError):
            invalid.add(scope)
    executions = {key: execution_for(opened) for key, opened in opens.items()}
    # Absence of archive metadata preserves native ledger proofs. An explicit
    # but disputed physical binding must not behave like absence.
    refs = {scope_of(r): None for r in facts.get("physical_account_bindings", ()) if r.get("physical_account_ref")}
    refs.update(physical_refs)
    groups, pairs = _groups(snapshot, opens, lot_ids, metadata, projected, executions, refs)
    aliases, keys = defaultdict(set), {}
    for key, event in opens.items():
        raw = event.raw_payload.get("execution_input") or legacy_open_execution_input_from_event(event.to_dict())
        identity = execution_identity_from_input(raw)
        if identity:
            aliases[identity].add(key)
            keys[key] = identity
    decisions = [r for r in facts.get("strategy_attribution_links", []) if r.get("kind") != "user_history"]
    claims, versions = decision_claims(db_path, decisions, opens, executions)
    end = period.effective_end_exclusive_at_ms - (getattr(period, "balance_boundary", "before_events") != "after_events")
    conflicts, branch_errors, corrupted_accounts = _conflicts(snapshot, end, trade_rows)
    results = {}
    for identity, opened in opens.items():
        lot = lot_ids[identity]
        payload = metadata.get(lot, {})
        key = keys.get(identity)
        physical = opened.contract_key.account, opened.contract_key.broker
        branch = payload.get("source_wheel_branch_id")
        blocked = (physical in invalid or key in conflicts or (key and len(aliases[key]) > 1)
                   or physical[0] in corrupted_accounts or None in corrupted_accounts
                   or (branch and (physical[0], branch) in branch_errors))
        results[identity] = _ownership(opened, original[identity], payload, lot in ordinary,
                                       groups[identity], claims[identity], blocked)
        if lot in ordinary:
            results[identity]["ordinary_origin"] = ordinary[lot]
    return results, versions, pairs


def apply_stock_ownership(assigned, option_lots, period, pairs, delivery):
    """Complete physical delivery requires an actual, uniquely projected receipt or disposal."""
    by_terminal, sales = defaultdict(list), defaultdict(list)
    by_id = {lot["lot_id"]: lot for lot in option_lots}
    stocks = assigned["lots"]
    for stock in stocks:
        parent = by_id.get(stock.get("source_option_lot_id"))
        stock.update(strategy="unattributed", attribution="pending", attribution_reasons=["assignment_source_unverified"])
        if not parent or scope_of(stock) != scope_of(parent) or stock["symbol"] != parent["symbol"]:
            continue
        by_terminal[parent["lot_id"], stock["source_assignment_event_id"]].append(stock)
    for sale in assigned["sales"]:
        if sale.get("source") in {"option_assignment_stock_settlement", "option_exercise_stock_settlement"}:
            sales[scope_of(sale), sale["symbol"], sale["stock_event_id"]].append(sale)
    rejected = {r.get("stock_event_id") or r.get("event_id") for r in assigned["reviews"]}
    gaps, inherited, invalid_deliveries, deferred = [], [], set(), set()
    failed = {scope_of(issue) for issue in assigned["issues"]}
    for option in option_lots:
        for allocated in option["terminal_allocations"]:
            kind = allocated["kind"]
            if kind not in {"assignment", "exercise"}:
                continue
            event_id = allocated["event_id"]
            side = stock_settlement_side(kind, option["option_type"], option["position_side"])
            linked = False
            if side == "buy":
                batches = by_terminal[option["lot_id"], event_id]
                if len(batches) == 1:
                    inherited.append((batches[0], option))
                    linked = True
            elif side == "sell":
                matched = sales[scope_of(option), option["symbol"], event_id]
                linked = len(matched) == 1 and type(matched[0].get("event_at")) is int and matched[0]["event_at"] > 0
            # A missing fee blocks the economic result, not the physical link.
            receipt = delivery.settlements.get(event_id)
            if not receipt or event_id in rejected:
                invalid_deliveries.add(option["open_event_id"])
            elif not linked:
                at = stock_settlement_time_ms(receipt, allocated["closed_at_ms"])
                if (scope_of(option) not in failed and at is not None
                        and not precedes_cutoff(period, at, period.effective_end_exclusive_at_ms)):
                    deferred.add(option["open_event_id"])
                else:
                    invalid_deliveries.add(option["open_event_id"])
            elif side == "buy":
                allocated["receipt_verified"] = True
                allocated["delivered_at_ms"] = batches[0]["assigned_at_ms"]
            else:
                # The projector already checked the account, currency and quantity.
                # The sale fee belongs to the stock lot, not the short Call.
                allocated["delivered_at_ms"] = max(matched[0]["event_at"], delivery.released_at_ms.get(event_id, 0))
            called_away = side == "sell" and kind == "assignment"
            complete = (bool(receipt) and linked and event_id not in rejected
                        and (called_away or option["delivery_events"].get(event_id, False)))
            option["delivery_events"][event_id] = complete
            if complete:
                continue
            if period.contains(allocated["closed_at_ms"]) or (side == "buy" and not linked):
                gaps.append((option, allocated))
    legs = _require_complete_pairs(option_lots, pairs, invalid_deliveries, deferred)
    for stock, option in inherited:
        stock.update(strategy=option["strategy"], attribution=option["attribution"],
                     attribution_reasons=option["attribution_reasons"], open_event_id=option["open_event_id"])
    return [{**{k: option[k] for k in ("account", "broker", "currency", "symbol", "strategy", "open_event_id")},
             "fact_id": "delivery:" + allocated["allocation_id"], "source_kind": "delivery",
             "attribution": option["attribution"], "terminal_event_id": allocated["event_id"],
             "reasons": ["assigned_stock_delivery_unverified"]} for option, allocated in gaps], legs
