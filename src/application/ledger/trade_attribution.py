from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any, Callable, Iterator, Mapping, Sequence
import time
from zoneinfo import ZoneInfo

from domain.domain.decision_state_fingerprint import canonical_json_bytes, canonical_sha256
from domain.domain.fee_calc import calc_futu_stock_fee
from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.position_fields import effective_contracts_open
from domain.domain.trade_execution import execution_identity_from_input, legacy_open_execution_input_from_event
from domain.domain.strategy_membership import strategy_metadata_has_owner, POSITION_LOT_STRATEGY_PATCH_FIELDS, validate_attribution_decision
from domain.domain.strategy_vocab import STRATEGY_COMBO_YIELD, canonical_strategy_id
from domain.domain.wheel.projection import ordinary_attribution_decision as _ordinary_decision
from domain.domain.ledger.events import lot_id_for_open_event
from domain.domain.wheel import (
    lot_strategy_metadata_from_trade_events,
    effective_wheel_events,
    build_wheel_event,
    evaluate_wheel_call_cost_floor,
)
from .event_codec import valid_void_target_event_id
from .publisher import project_stored_trade_events_to_position_lots
from .repository import require_option_positions_event_read_repo, with_sqlite_repo_transaction
from .position_projection_migration import _store_identity, _read_only_connection, _repository
from .position_projection_runtime import run_position_projection_in_transaction
from .current_decision_projection import capture_trade_event_decision_projection_fence
from .writer import _finish_trade_event_decision_projection
from .read_only_evidence import open_trade_reconciliation_evidence_repo
from .repository_wheel_policy import effective_wheel_window
from .combo_membership import resolve_combo_group_membership
from src.application.account_config import resolve_futu_account_ids
from src.application.broker_identity import infer_futu_broker_settings_offline as infer_futu_portfolio_settings
from domain.domain.strategy_membership import (resolve_trade_attribution, resolve_option_strategy_membership,
    trade_attribution_conflict_execution_keys)
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from domain.domain.wheel.intents import resolve_wheel_fill_intent, plan_wheel_call_intent_consume, plan_wheel_put_intent_consume
from domain.domain.wheel import project_wheel_linkage_candidates
from domain.domain.ledger.position_fields import build_open_adjustment_patch_contract
from domain.domain.wheel_call_allocation import parse_wheel_call_allocations
from domain.domain.trade_contract_identity import contract_share_quantity
from domain.domain import risk_capacity
from src.application.portfolio_context_service import evaluate_account_cash_snapshot, cash_snapshot_is_usable
from src.infrastructure.exchange_rates import capacity_currency_converter
from .assigned_stock_projection import (
    _HistoricalTradeRows,
    _historical_attribution_branches,
    build_wheel_read_model_from_rows,
    build_wheel_read_model_with_capacity_from_rows,
)
from .ordinary_attribution import ordinary_attribution_basis, ordinary_attribution_is_unopposed


ATTRIBUTION_POLICY_VERSION = "trade_attribution.v2"
_POLICY_SCOPE = ("broker", "physical_account_id", "environment", "account", "market")


def read_trade_attribution_policy(repo: Any, *, scope: Mapping[str, Any], conn: Any = None) -> dict[str, Any] | None:
    with nullcontext(conn) if conn is not None else _read_only_connection(repo.db_path.resolve()) as active:
        if not active.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_attribution_policy_enablings'").fetchone():
            return None
        row = active.execute("SELECT * FROM trade_attribution_policy_enablings WHERE "
            + " AND ".join(f"{key} = ?" for key in _POLICY_SCOPE) + " AND policy_version = ?",
            (*[scope.get(key) for key in _POLICY_SCOPE], ATTRIBUTION_POLICY_VERSION)).fetchone()
        return dict(row) if row else None


def ledger_resource_identity(repo: Any) -> dict[str, Any]:
    candidate = require_option_positions_event_read_repo(repo)
    return _store_identity(candidate.db_path.resolve())


def read_trade_attribution_snapshot(repo: Any, *, account: str, market: str, conn: Any = None) -> dict[str, Any]:
    """All competing facts are read together; callers may not paginate this snapshot."""
    with nullcontext(conn) if conn is not None else _read_only_connection(repo.db_path.resolve()) as active:
        if conn is None:
            from .repository_schema import initialize_ledger_connection
            initialize_ledger_connection(active)
            active.execute("BEGIN")
        reader = _repository(repo.db_path.resolve())
        rows = reader.read_lifecycle_account_rows(account=account, conn=active)
        rows["account_combo_inferences"] = reader.list_combo_pair_inferences(account=account, conn=active)
        rows["wheel_activation_window"] = reader.get_current_wheel_activation_window(market=market, account=account, conn=active)
        if rows["wheel_activation_window"] is None:
            windows = reader.list_wheel_activation_windows(market=market, account=account, conn=active)
            if windows:
                bindings = reader.list_wheel_policy_bindings(market=market, account=account, conn=active)
                rows["wheel_activation_window"] = effective_wheel_window(windows[-1], bindings)
        if active.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_attribution_policy_enablings'").fetchone():
            rows["attribution_policy_enablings"] = [dict(row) for row in active.execute(
                "SELECT * FROM trade_attribution_policy_enablings WHERE account = ? AND market = ? AND policy_version = ?",
                (account, market, ATTRIBUTION_POLICY_VERSION))]
        else:
            rows["attribution_policy_enablings"] = []
        return rows


@contextmanager
def open_trade_attribution_snapshot_reader(
    repo: Any, *, account: str, market: str,
) -> Iterator[Callable[..., dict[str, Any] | None]]:
    """Observe committed changes on one read-only connection for one batch.

    None means unchanged since this reader's last full observation. The caller
    owns snapshot rows; this reader retains only a connection-local data_version.
    No transaction spans calls and no version is a policy or time-validity lease.
    """
    path = repo.db_path.resolve()
    identity = _store_identity(path)

    def check_identity() -> None:
        if repo.db_path.resolve() != path or _store_identity(path) != identity:
            raise ValueError("trade attribution ledger identity changed during observation")

    with _read_only_connection(path) as observer:
        version: int | None = None

        def read_if_changed(*, force: bool = False) -> dict[str, Any] | None:
            nonlocal version
            check_identity()
            row = observer.execute("PRAGMA data_version").fetchone()
            if row is None or len(row) != 1 or type(row[0]) is not int or row[0] < 0:
                raise ValueError("trade attribution ledger data_version is unavailable")
            sampled_version = row[0]
            check_identity()
            if not force and version == sampled_version:
                return None
            rows = read_trade_attribution_snapshot(repo, account=account, market=market)
            check_identity()
            # Remember the BEFORE-read version: a commit during materialization
            # must cause another observation, even if this snapshot includes it.
            version = sampled_version
            return rows

        yield read_if_changed


def _effective_events(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    voided = {target for row in events if (target := valid_void_target_event_id(row))}
    return sorted((dict(row) for row in events if row.get("event_id") not in voided
                   and row.get("event_type") != "void"),
                  key=lambda row: (int(row.get("event_time_ms") or 0), str(row.get("event_id") or "")))


def assert_trade_attribution_unclaimed(events: Sequence[Mapping[str, Any]], lot_ids: Sequence[str]) -> None:
    effective = _effective_events(events)
    accepted: set[str] = set()
    metadata = lot_strategy_metadata_from_trade_events(effective, accepted_proof_event_ids=accepted)
    for lot_id in lot_ids:
        current = metadata.get(lot_id) or {}
        if strategy_metadata_has_owner(current):
            raise ValueError("trade attribution already claimed: " + lot_id)
        if _ordinary_decision(effective, lot_id, metadata=metadata, accepted=accepted):
            raise ValueError("trade attribution manually excluded: " + lot_id)


def _legacy_manual_wheel_call_confirmation(
    related: Sequence[Mapping[str, Any]], *, opening: Mapping[str, Any],
    lot_id: str, membership: Mapping[str, Any],
) -> bool:
    """Recognize the original durable confirmation, never infer it from a link alone."""
    latest = next((row for row in reversed(related) if row.get("event_type") == "adjust"
        and any(key in ((row.get("raw_payload") or {}).get("patch") or {})
                for key in POSITION_LOT_STRATEGY_PATCH_FIELDS)), None)
    if latest is None:
        return False
    raw = latest.get("raw_payload") or {}
    patch = raw.get("patch") or {}
    if (latest.get("source") != "wheel_linkage"
            or "attribution_decision" in raw
            or not all(raw.get(key) for key in ("actor", "wheel_linkage_request_id", "input_snapshot_hash"))
            or latest.get("target_lot_id") != lot_id or raw.get("target_lot_id") != lot_id
            or raw.get("adjust_target_source_event_id") != opening.get("event_id")
            or patch.get("strategy") != "wheel" or patch.get("leg_role") != "wheel_call"
            or set(patch) - {*POSITION_LOT_STRATEGY_PATCH_FIELDS, "last_action_at"}
            or any(membership.get(key) != patch.get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS)
            or latest.get("event_time_ms", 0) < opening.get("event_time_ms", 0)):
        return False
    try:
        if raw.get("schema_version") == "wheel_call_linkage_confirmed.v1":
            branch = patch.get("source_wheel_branch_id")
            if (not branch or patch.get("source_stock_lot_id") != branch
                    or raw.get("source_wheel_branch_id") != branch or raw.get("source_stock_lot_id") != branch
                    or not raw.get("batch_generation_hash") or not raw.get("linkage_candidate_id")):
                return False
        elif raw.get("schema_version") == "wheel_call_allocations_confirmed.v1":
            allocations = parse_wheel_call_allocations(patch.get("wheel_call_allocations"))
            branches = sorted(branch for _stock, branch, count in allocations for _ in range(count))
            if (raw.get("attribution_origin") != "manual"
                    or raw.get("attribution_request_id") != raw["wheel_linkage_request_id"]
                    or raw.get("attribution_policy_version") != ATTRIBUTION_POLICY_VERSION
                    or raw.get("attribution_candidate_id") != "wheel-multi:" + canonical_sha256(branches)[:24]
                    or len(branches) != opening.get("contracts")):
                return False
        else:
            return False
        proof, fill = TradeEvent.from_dict(latest), TradeEvent.from_dict(opening)
        return (proof.contract_key == fill.contract_key and proof.currency == fill.currency
            and proof.multiplier == fill.multiplier and proof.contracts == 0
            and proof.price == 0 and proof.fees == 0)
    except (TypeError, ValueError, KeyError):
        return False


def _preserved_manual_wheel_call(
    *, fact: Mapping[str, Any], proposed: Mapping[str, Any], decision: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]], metadata: Mapping[str, Any], accepted: set[str],
    branches: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Qualify the exact last confirmed relationship, not a historical manual flag."""
    if (fact["status"] != "linked" or fact["origin"] != "manual" or fact["strategy"] != "wheel"
            or fact["position_side"] != "short" or fact["contract_key"]["option_type"] != "call"
            or fact["reason_codes"] or fact["strategy_group_id"] or fact["contracts_open"] != fact["contracts"]
            or proposed["status"] != "linked"
            or set(proposed["reason_codes"]) - {"existing_attribution_preserved"}):
        return None
    related = [row for row in events if row["event_id"] == fact["open_event_id"]
               or row.get("target_lot_id") == fact["lot_id"]]
    opening = next((row for row in related if row["event_id"] == fact["open_event_id"]), None)
    latest = next((row for row in reversed(related) if row.get("event_type") == "adjust"
        and any(key in ((row.get("raw_payload") or {}).get("patch") or {})
                for key in POSITION_LOT_STRATEGY_PATCH_FIELDS)), None)
    if opening is None or latest is None:
        return None
    raw = latest.get("raw_payload") or {}
    patch = raw.get("patch") or {}
    membership = metadata.get(fact["lot_id"], {})
    if any(membership.get(key) != patch.get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS):
        return None
    if "attribution_decision" in raw:
        if (latest["event_id"] not in accepted or raw.get("attribution_origin") != "manual"
                or raw["attribution_decision"].get("manual") is not True):
            return None
    elif not _legacy_manual_wheel_call_confirmation(related, opening=opening,
            lot_id=fact["lot_id"], membership=membership):
        return None
    if membership.get("wheel_call_allocations"):
        original = parse_wheel_call_allocations(membership["wheel_call_allocations"])
        if "wheel_call_allocations" not in decision or parse_wheel_call_allocations(decision["wheel_call_allocations"]) != original:
            return None
        wanted = sorted(branch for _stock, branch, count in original for _ in range(count))
        if (decision["wheel_branch_ids"] != wanted
                or decision["candidate_id"] != "wheel-multi:" + canonical_sha256(wanted)[:24]
                or any(branches.get(branch, {}).get("stock_lot_id") != stock for stock, branch, _count in original)):
            return None
    else:
        branch = membership.get("source_wheel_branch_id")
        if (not branch or decision["candidate_id"] != "wheel:" + branch or decision["wheel_branch_ids"]
                or "wheel_call_allocations" in decision
                or branches.get(branch, {}).get("stock_lot_id") != membership.get("source_stock_lot_id")):
            return None
    return membership


def trade_attribution_facts_from_events(events: Sequence[Mapping[str, Any]], *, account: str) -> list[dict[str, Any]]:
    effective = _effective_events(events)
    accepted: set[str] = set()
    metadata = lot_strategy_metadata_from_trade_events(effective, accepted_proof_event_ids=accepted)
    projection = project_stored_trade_events_to_position_lots(list(events))
    lots = {lot.lot_id: dict(lot.fields) for lot in projection.lots}
    by_open_event: dict[str, list[str]] = {}
    for lot_id, fields in lots.items():
        open_event_id = str(fields.get("open_event_id") or fields.get("source_event_id") or "")
        if open_event_id:
            by_open_event.setdefault(open_event_id, []).append(lot_id)
    # Keep ledger order for proof hashes and last-decision selection. An event
    # can reference the same lot through both its opening and its target.
    events_by_lot: dict[str, list[dict[str, Any]]] = {}
    for event in effective:
        related_ids = set(by_open_event.get(event.get("event_id"), ()))
        for field in ("lot_id", "target_lot_id"):
            value = event.get(field)
            if isinstance(value, str) and value in lots:
                related_ids.add(value)
        for related_id in related_ids:
            events_by_lot.setdefault(related_id, []).append(event)
    out = []
    for event in effective:
        contract = event.get("contract_key") or {}
        if event.get("event_type") != "open" or contract.get("account") != account:
            continue
        mapped_lots = by_open_event.get(str(event.get("event_id") or ""), [])
        if len(mapped_lots) != 1:
            continue
        lot_id = mapped_lots[0]
        if event.get("lot_id") and event["lot_id"] != lot_id:
            continue
        raw = event.get("raw_payload") or {}
        execution = raw.get("execution_input") or legacy_open_execution_input_from_event(event)
        execution_key = execution_identity_from_input(execution)
        ref = execution.get("broker_account_ref") or {}
        fields = lots[lot_id]
        membership = metadata.get(lot_id) or {}
        related = events_by_lot[lot_id]
        ordinary = _ordinary_decision(related, lot_id, metadata=metadata, accepted=accepted, allow_rule=True)
        allocations = membership.get("wheel_call_allocations") or []
        linked = bool(allocations or membership.get("source_wheel_branch_id") or membership.get("source_stock_lot_id")
                      or membership.get("strategy_group_id"))
        decisions = [row for row in related if row.get("event_type") == "adjust"
            and row.get("source") in {"trade_attribution", "wheel_linkage", "post_trade_combo_reconciliation"}
            and (row.get("raw_payload") or {}).get("attribution_origin") in {"manual", "rule", "intent"}
            and (row.get("raw_payload") or {}).get("attribution_request_id")
            and ("attribution_decision" not in (row.get("raw_payload") or {}) or row["event_id"] in accepted)]
        origin = (decisions[-1]["raw_payload"]["attribution_origin"] if decisions else
            "manual" if _legacy_manual_wheel_call_confirmation(related, opening=event,
                lot_id=lot_id, membership=membership) else "inherited") if linked else None
        narrowing_basis = (
            dict(decisions[-1]["raw_payload"]["attribution_narrowing_basis"])
            if linked and decisions and origin in {"rule", "intent"}
            and decisions[-1]["event_id"] in accepted
            and isinstance(decisions[-1]["raw_payload"].get("attribution_narrowing_basis"), Mapping)
            else None
        )
        reasons = []
        if not execution_key or execution.get("errors") or ref.get("account_label") not in (None, "", account):
            reasons.append("execution_identity_unproven")
        if effective_contracts_open(fields) != int(event.get("contracts") or 0):
            reasons.append("execution_not_fully_open")
        if any(row.get("event_type") in {"close", "expire_close", "assignment", "exercise"} for row in related):
            reasons.append("execution_has_successors")
        if projection.diagnostics:
            reasons.append("ledger_projection_diagnostics")
        out.append({
            "schema_version": ATTRIBUTION_POLICY_VERSION, "execution_key": execution_key or None,
            "open_event_id": event["event_id"], "lot_id": lot_id, "account": account,
            "broker_account_ref": {key: ref.get(key) for key in ("broker_id", "external_account_id", "environment")},
            "contract_key": TradeEvent.from_dict(event).contract_key.to_dict(), "contracts": int(event.get("contracts") or 0),
            "contracts_open": effective_contracts_open(fields), "position_side": fields.get("position_side"), "price": event.get("price"),
            "multiplier": event.get("multiplier"), "currency": event.get("currency"),
            "event_time_ms": event.get("event_time_ms"),
            "status": "linked" if linked else "ordinary" if ordinary else "pending",
            "strategy": membership.get("strategy") if linked else None,
            "wheel_branch_id": membership.get("source_wheel_branch_id") or membership.get("source_stock_lot_id"),
            "strategy_group_id": membership.get("strategy_group_id"),
            "origin": ordinary["raw_payload"]["attribution_origin"] if ordinary else origin,
            "acknowledged_candidate_ids": (
                list((decisions[-1]["raw_payload"].get("attribution_candidate_ids") or []))
                if decisions and (origin == "manual" or (origin in {"rule", "intent"} and narrowing_basis is not None))
                else []
            ),
            "reason_codes": reasons, "candidate_ids": [],
            "input_hash": canonical_sha256(related), "policy_version": ATTRIBUTION_POLICY_VERSION,
            "ledger_event_ids": [row["event_id"] for row in related if row.get("event_type") == "adjust"],
            "ordinary_previewable": not reasons and not linked,
            **({"wheel_call_allocations": allocations} if allocations else {}),
            **({"narrowing_basis": narrowing_basis} if narrowing_basis is not None else {}),
        })
    return sorted(out, key=lambda row: (str(row["execution_key"] or ""), row["open_event_id"]))


def read_trade_attribution_facts(repo: Any, *, account: str) -> list[dict[str, Any]]:
    candidate = require_option_positions_event_read_repo(repo)
    evidence = open_trade_reconciliation_evidence_repo(candidate.db_path).read_trade_receipt_evidence()
    facts = trade_attribution_facts_from_events(evidence["trade_events"], account=account)
    stored = {row["lot_id"]: row["fields"] for row in evidence["position_lots"]}
    for fact in facts:
        fields = stored.get(fact["lot_id"])
        if fields is None or effective_contracts_open(fields) != fact["contracts_open"]:
            fact["reason_codes"].append("ledger_projection_mismatch")
            fact["ordinary_previewable"] = False
    return facts


def record_trade_attribution_conflict(repo: Any, *, account: str, execution_key: str,
    branch: Mapping[str, Any], candidate_ids: Sequence[str], input_hash: str, now_ms: int, conn: Any,
    execution_keys: Sequence[str] = (), diagnostic: Mapping[str, Any] | None = None) -> str:
    from domain.domain.wheel import build_wheel_event

    if conn is None or not conn.in_transaction or not execution_key or not candidate_ids:
        raise ValueError("attribution conflict requires a transaction and competing evidence")
    branch_id = branch["wheel_branch_id"]
    keys = sorted(set([execution_key, *execution_keys]))
    request_id = canonical_sha256({"account": account, "execution_keys": keys,
                                  "branch_id": branch_id, "candidates": sorted(set(candidate_ids)), "policy_version": ATTRIBUTION_POLICY_VERSION})
    event_id = "wheel-attribution-conflict:" + request_id
    existing = [row for row in repo.list_wheel_events(account=account, conn=conn) if row["event_id"] == event_id]
    if existing:
        return event_id
    event = build_wheel_event(event_id=event_id, account=account, lot_id=branch.get("stock_lot_id"),
        wheel_branch_id=branch_id, event_type="wheel_attribution_conflict", occurred_at_ms=now_ms, recorded_at_ms=now_ms,
        payload={"actor": "trade_intake:attribution", "request_id": request_id, "execution_keys": keys,
                 "policy_version": ATTRIBUTION_POLICY_VERSION, "reason": "late_attribution_conflict",
                 "candidate_ids": sorted(set(candidate_ids)), "branch_generation_hash": branch["batch_generation_hash"],
                 "input_hash": input_hash, **({"diagnostic": dict(diagnostic)} if diagnostic is not None else {})})
    repo.append_wheel_event_once(event, conn=conn)
    return event_id


def read_trade_attribution_decision(rows: Mapping[str, Any], *, account: str, request_id: str,
    request_content: Mapping[str, Any], now_ms: int) -> dict[str, Any] | None:
    prior = [event for event in rows["trade_events"] if (event.get("raw_payload") or {}).get("attribution_request_id") == request_id]
    if not prior:
        return None
    if any((event.get("raw_payload") or {}).get("attribution_request") != request_content
           or (event.get("contract_key") or {}).get("account") != account for event in prior):
        raise ValueError("attribution request identity conflicts")
    valid = _effective_events([row for row in rows["trade_events"] if int(row.get("event_time_ms") or 0) <= now_ms])
    valid_ids = {row["event_id"] for row in valid}
    if any(event["event_id"] not in valid_ids for event in prior):
        raise ValueError("attribution decision proof is no longer effective")
    decision = prior[0]["raw_payload"].get("attribution_decision")
    if not isinstance(decision, Mapping):
        raise ValueError("attribution request has no complete decision proof")
    accepted: set[str] = set()
    current = lot_strategy_metadata_from_trade_events(valid, accepted_proof_event_ids=accepted)
    if any(row["event_id"] not in accepted for row in prior):
        raise ValueError("attribution decision proof was not accepted by replay")
    if {member["proof_event_id"] for member in decision["members"]} != {row["event_id"] for row in prior}:
        raise ValueError("attribution request proof set differs")
    for event in prior:
        patch = event["raw_payload"]["patch"]
        if any(current.get(event["target_lot_id"], {}).get(key) != patch.get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS):
            raise ValueError("attribution durable decision is no longer effective")
    statuses: dict[str, Any] = {}
    effective_wheel, _ = effective_wheel_events(
        rows["account_wheel_events"], as_of_ms=now_ms, trade_events=valid,
        known_trade_event_ids=valid_ids, conflict_statuses=statuses,
    )
    if any(not statuses.get(key, {}).get("resolved") for key in request_content["conflict_event_ids"]):
        raise ValueError("attribution conflict decision is no longer effective")
    selected_conflicts = set(request_content["conflict_event_ids"])
    resolution_event_ids = sorted(
        ev["event_id"]
        for ev in effective_wheel
        if ev["event_type"] == "wheel_attribution_conflict_resolved"
        and (ev.get("payload") or {}).get("request_id") == request_id
        and (conflict_id := (ev.get("payload") or {}).get("conflict_event_id")) in selected_conflicts
        and ev["event_id"] not in set((statuses.get(conflict_id) or {}).get("invalid_resolution_event_ids") or ())
    )
    return {
        "decision": decision,
        "proof_event_ids": sorted(event["event_id"] for event in prior),
        "resolution_event_ids": resolution_event_ids,
    }


def write_trade_attribution_decision(
    repo: Any, *, conn: Any, account: str, request_id: str, actor: str,
    input_hash: str, plans: Sequence[Mapping[str, Any]], conflicts: Sequence[Mapping[str, Any]],
    branch_generations: Mapping[str, str], now_ms: int, manual: bool,
    wheel_events: Sequence[Mapping[str, Any]] = (),
    request_content: Mapping[str, Any] | None = None,
    confirmation_receipt_route: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Publish every member and conflict proof together under the caller's lock."""
    if conn is None or not conn.in_transaction or not plans or conflicts and not manual:
        raise ValueError("attribution decision requires transaction authority")
    for plan in plans:
        patch = plan.get("patch") if isinstance(plan.get("patch"), Mapping) else {}
        if (
            plan.get("action") == "combo"
            or plan.get("inference")
            or str(plan.get("candidate_id") or "").startswith("combo:")
            or canonical_strategy_id(patch.get("strategy")) == STRATEGY_COMBO_YIELD
            or bool(str(patch.get("strategy_group_id") or "").strip())
        ):
            raise ValueError("combo_yield attribution write has been retired")
    before_events = repo.list_trade_events(conn=conn)
    metadata = lot_strategy_metadata_from_trade_events(before_events)
    members = []
    for plan in plans:
        fact = plan["fact"]
        patch = plan["patch"]
        members.append({key: fact[key] for key in ("execution_key", "open_event_id", "lot_id")} | {
            "proof_event_id": "trade-attribution:" + canonical_sha256({"account": account,
                "request_id": request_id, "open_event_id": fact["open_event_id"]}),
            "before": {key: metadata.get(fact["lot_id"], {}).get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS},
            "after": {key: patch.get(key) for key in POSITION_LOT_STRATEGY_PATCH_FIELDS},
        })
    decision = {"schema_version": "attribution_decision.v1", "request_id": request_id,
        "actor": actor, "account": account, "input_hash": input_hash, "manual": manual,
        "policy_version": ATTRIBUTION_POLICY_VERSION, "branch_generations": dict(branch_generations),
        "conflict_event_ids": sorted(row["event_id"] for row in conflicts), "members": members}
    events = []
    for plan, member in zip(plans, members):
        fact = plan["fact"]
        patch = {**plan["patch"], **member["after"]}
        event = TradeEvent(event_id=member["proof_event_id"], event_type="adjust", event_time_ms=now_ms,
            contract_key=ContractKey.from_values(**fact["contract_key"]), contracts=0, price=0,
            currency=fact["currency"], multiplier=fact["multiplier"],
            source={"wheel": "wheel_linkage"}.get(plan["action"], "trade_attribution"),
            target_lot_id=fact["lot_id"], raw_payload={
                "patch": patch, "adjust_target_source_event_id": fact["open_event_id"],
                "actor": actor, "attribution_request_id": request_id,
                "attribution_policy_version": ATTRIBUTION_POLICY_VERSION,
                "attribution_origin": "manual" if manual else plan.get("origin", "rule"),
                "attribution_action": plan["action"], "attribution_candidate_id": plan.get("candidate_id"),
                "attribution_request": dict(request_content or {}),
                "attribution_candidate_ids": sorted(set(plan.get("candidate_ids", [])) |
                    {candidate for conflict in conflicts for candidate in conflict["payload"]["candidate_ids"]}),
                "attribution_decision": decision,
                **({"ordinary_basis": plan["ordinary_basis"]} if plan.get("ordinary_basis") else {}),
                **({"attribution_narrowing_basis": plan["narrowing_basis"]} if plan.get("narrowing_basis") else {}),
            })
        events.append(event)
    active = _effective_events([*before_events, *(event.to_dict() for event in events)])
    validate_attribution_decision(decision, events=active,
        opening_lot_ids={row["event_id"]: lot_id_for_open_event(row) for row in active if row["event_type"] == "open"},
        as_of_ms=now_ms)
    resolutions = []
    for conflict in conflicts:
        keys = set(conflict["payload"]["execution_keys"])
        covered = [member for member in members if member["execution_key"] in keys]
        if {member["execution_key"] for member in covered} != keys:
            raise ValueError("attribution decision does not cover the conflict")
        proof_ids = [member["proof_event_id"] for member in covered]
        resolutions.append(build_wheel_event(
            event_id="wheel-attribution-resolved:" + canonical_sha256({"account": account,
                "request_id": request_id, "conflict_event_id": conflict["event_id"]}),
            account=account, lot_id=conflict.get("stock_lot_id"), wheel_branch_id=conflict.get("wheel_branch_id"),
            event_type="wheel_attribution_conflict_resolved", occurred_at_ms=now_ms, recorded_at_ms=now_ms,
            payload={"actor": actor, "request_id": request_id, "conflict_event_id": conflict["event_id"],
                "input_hash": input_hash, "branch_generation_hash": branch_generations[conflict["wheel_branch_id"]],
                "resolution_evidence_event_id": proof_ids[0], "resolution_evidence_event_ids": proof_ids}))
    prior_statuses: dict[str, Any] = {}
    effective_wheel_events(repo.list_wheel_events(account=account, conn=conn), as_of_ms=now_ms,
        trade_events=before_events, known_trade_event_ids={row["event_id"] for row in before_events},
        conflict_statuses=prior_statuses)
    fence = capture_trade_event_decision_projection_fence(repo, conn=conn)
    # All strategy proofs are visible before the single projection publication.
    for event in [*wheel_events, *resolutions]:
        repo.append_wheel_event_once(event, conn=conn)
    runtime = run_position_projection_in_transaction(repo, events, conn=conn, mode="forced_full")
    stored = repo.list_trade_events(conn=conn)
    combo_groups = {
        member[side].get("strategy_group_id")
        for member in members
        for side in ("before", "after")
    } - {None, ""}
    if combo_groups:
        projected_lots = repo.list_position_lots(conn=conn)
        for group in combo_groups:
            membership = resolve_combo_group_membership(
                group_id=group,
                account=account,
                trade_events=stored,
                projected_position_lots=projected_lots,
            )
            if membership.fact["status"] not in {"exact", "released"}:
                raise ValueError("attribution final Combo membership is invalid")
    _finish_trade_event_decision_projection(repo, conn=conn, fence=fence, events=events,
        created_flags=runtime.created_flags)
    accepted: set[str] = set()
    current = lot_strategy_metadata_from_trade_events(stored, accepted_proof_event_ids=accepted)
    if any(member["proof_event_id"] not in accepted for member in members):
        raise ValueError("attribution proof readback was not accepted by replay")
    for member in members:
        if any(current.get(member["lot_id"], {}).get(key) != value for key, value in member["after"].items()):
            raise ValueError("attribution membership readback failed")
    after_statuses: dict[str, Any] = {}
    effective_wheel_events(repo.list_wheel_events(account=account, conn=conn), as_of_ms=now_ms,
        trade_events=stored, known_trade_event_ids={row["event_id"] for row in stored},
        conflict_statuses=after_statuses)
    selected = set(decision["conflict_event_ids"])
    if any(not after_statuses.get(key, {}).get("resolved") for key in selected):
        raise ValueError("attribution conflict resolution readback failed")
    if any(after_statuses.get(key) != value for key, value in prior_statuses.items() if key not in selected):
        raise ValueError("attribution decision changed another conflict")
    return {"decision": decision, "proof_event_ids": [event.event_id for event in events],
        "resolution_event_ids": [row["event_id"] for row in resolutions], "write_applied": any(runtime.created_flags)}


def _multi_wheel_call_attribution(
    *, view: Mapping[str, Any], current: Mapping[str, Any], branch_ids: tuple[str, ...],
    decided_execution_keys: set[str],
    preserved_allocations: tuple[tuple[str, str, int], ...] = (),
) -> dict[str, Any]:
    preserved = bool(preserved_allocations and current.get("wheel_call_allocations")
        and parse_wheel_call_allocations(current["wheel_call_allocations"]) == preserved_allocations)
    if (current["status"] not in {"pending", "conflict"} or current["position_side"] != "short"
            or current["contract_key"]["option_type"] != "call" or not current["evidence_complete"] and not preserved
            or current["reason_codes"] and set(current["reason_codes"]) != {"multiple_strategy_candidates"}):
        raise ValueError("Wheel Call allocation requires one complete, unclaimed short Call fill")
    if len(branch_ids) != current["contracts"] or not branch_ids:
        raise ValueError("Wheel Call allocation must account for every contract")
    if current["contracts_open"] != current["contracts"]:
        raise ValueError("Wheel Call allocation requires the original fill to be fully open")
    multiplier = int(current["multiplier"])
    if multiplier <= 0 or multiplier != current["multiplier"]:
        raise ValueError("Wheel Call multiplier is invalid")
    branch_by_id = {row["wheel_branch_id"]: row for row in view["wheel_model"]["wheel_branches"]}
    allocations = []
    for branch_id in sorted(set(branch_ids)):
        count = branch_ids.count(branch_id)
        candidate = next((row for row in current["candidates"]
                          if row["candidate_id"] == "wheel:" + branch_id), None)
        branch = branch_by_id.get(branch_id)
        if candidate is None or branch is None or branch["direction"] != "call" or candidate.get("intent_id"):
            raise ValueError("Wheel Call allocation branch is unavailable")
        if set(candidate["reason_codes"]) - {"wheel_branch_capacity_exceeded", "competing_fills_exceed_capacity"}:
            raise ValueError("Wheel Call allocation branch evidence is incomplete")
        competing = [row for row in view["rows"] if row["lot_id"] != current["lot_id"]
                     and row["execution_key"] not in decided_execution_keys
                     and row["status"] in {"pending", "conflict"}
                     and not (row.get("wheel_branch_id") or row.get("wheel_call_allocations")
                              or row.get("strategy_group_id"))
                     and any(item["candidate_id"] == "wheel:" + branch_id for item in row["candidates"])]
        own = sum(row["contracts"] for row in current.get("wheel_call_allocations") or [] if row["wheel_branch_id"] == branch_id)
        own += current["contracts_open"] if current.get("wheel_branch_id") == branch_id else 0
        if (competing or candidate["competition_available_shares"] is None
                or len(decided_execution_keys) == 1
                and count * multiplier > candidate["competition_available_shares"] + own * multiplier):
            raise ValueError("Wheel Call allocation exceeds unclaimed branch capacity")
        allocations.append({"stock_lot_id": branch["stock_lot_id"], "wheel_branch_id": branch_id,
                            "contracts": count})
    normalized = parse_wheel_call_allocations(allocations)
    if sum(row[2] for row in normalized) != current["contracts"]:
        raise ValueError("Wheel Call allocation quantity does not match the fill")
    if preserved_allocations and normalized != preserved_allocations:
        raise ValueError("Wheel Call allocation differs from the original confirmed stock identity")
    candidate_id = "wheel-multi:" + canonical_sha256(sorted(branch_ids))[:24]
    preview = {**current, "candidate_id": candidate_id, "wheel_call_allocations": allocations,
               "write_applied": False}
    return preview



def _branch_account_ref(branch: Mapping[str, Any], rows: Mapping[str, Any]) -> dict[str, Any] | None:
    events = {row["event_id"]: row for row in rows["trade_events"]}
    opens = {lot_id_for_open_event(row): row
             for row in events.values() if row.get("event_type") == "open"}
    starts = {row["event_id"]: row for row in rows["account_wheel_events"]}
    start = starts.get(branch.get("start_event_id"), {})
    source = events.get(branch.get("source_assignment_event_id") or start.get("source_trade_event_id"), {})
    # Settlement events may inherit physical identity from their exact source lot.
    references = []
    for event in (source, opens.get(source.get("target_lot_id"), {})):
        raw = event.get("raw_payload") or {}
        ref = (raw.get("execution_input") or {}).get("broker_account_ref") or {}
        if not ref and event.get("event_type") == "open":
            account_id = str(raw.get("futu_account_id") or "").strip()
            deal_id = str(raw.get("source_deal_id") or raw.get("deal_id") or "").strip()
            environment = str(raw.get("trd_env") or "").strip().upper()
            if (account_id and deal_id and environment in {"REAL", "SIMULATE"}
                    and event.get("broker") in {"futu", "富途"}
                    and event.get("event_id") == f"futu:{event.get('account')}:{account_id}:{deal_id}"):
                ref = {"broker_id": "futu", "external_account_id": account_id, "environment": environment}
        if all(ref.get(key) for key in ("broker_id", "external_account_id", "environment")):
            references.append({key: ref[key] for key in ("broker_id", "external_account_id", "environment")})
    return references[0] if references and all(ref == references[0] for ref in references) else None



_SCAN_MARKET_TIMEZONES = {"hk": "Asia/Hong_Kong", "us": "America/New_York"}
_UNUSABLE_SCAN_BRANCH_EVIDENCE = frozenset({
    "partial_data",
    "data_unavailable",
    "wheel_candidate_data_unavailable",
})


def _call_cost_floor_evidence(
    *,
    fact: Mapping[str, Any],
    branch: Mapping[str, Any],
    stock_by_lot_id: Mapping[str, list[Mapping[str, Any]]],
) -> dict[str, Any]:
    lot_id = str(branch.get("stock_lot_id") or "").strip()
    matches = stock_by_lot_id.get(lot_id) or []
    stock = matches[0] if len(matches) == 1 else None
    stock_currency = str((stock or {}).get("currency") or branch.get("currency") or "").strip().upper() or None
    fact_currency = str(fact.get("currency") or "").strip().upper() or None
    if stock is None:
        return {
            "stock_lot_id": lot_id or None,
            "currency": stock_currency,
            "cost_per_share": None,
            "meets_cost_floor": None,
            "cost_floor_reason_code": "assigned_stock_lot_unavailable",
        }
    if not stock_currency or not fact_currency or stock_currency != fact_currency:
        return {
            "stock_lot_id": lot_id or None,
            "currency": stock_currency,
            "cost_per_share": None,
            "meets_cost_floor": None,
            "cost_floor_reason_code": "currency_mismatch" if (stock_currency and fact_currency) else "currency_unavailable",
        }
    try:
        covered_shares = contract_share_quantity(fact.get("contracts"), fact.get("multiplier"))
        strike_val = float(fact["contract_key"]["strike"])
    except (KeyError, TypeError, ValueError):
        return {
            "stock_lot_id": lot_id or None,
            "currency": stock_currency,
            "cost_per_share": None,
            "meets_cost_floor": None,
            "cost_floor_reason_code": "strike_or_quantity_unavailable",
        }
    try:
        fee_amount = calc_futu_stock_fee(stock_currency, strike_val, shares=covered_shares, is_sell=True)
        fee_basis = "estimated"
    except (TypeError, ValueError):
        fee_amount = None
        fee_basis = "missing"
    evaluated = evaluate_wheel_call_cost_floor(
        strike=strike_val,
        covered_shares=covered_shares,
        shares_remaining=stock.get("shares_remaining"),
        remaining_stock_cost_basis=stock.get("remaining_stock_cost_basis"),
        stock_exit_fee_amount=fee_amount,
        stock_exit_fee_basis=fee_basis,
    )
    cost_per_share = evaluated["cost_per_share"]
    if cost_per_share is None:
        try:
            rem_shares = float(stock.get("shares_remaining"))
            rem_basis = float(stock.get("remaining_stock_cost_basis"))
            if rem_shares > 0 and rem_basis >= 0:
                cost_per_share = round(rem_basis / rem_shares, 6)
        except (TypeError, ValueError):
            cost_per_share = None
    return {
        "stock_lot_id": lot_id or None,
        "currency": stock_currency,
        "cost_per_share": cost_per_share,
        "meets_cost_floor": evaluated["meets_cost_floor"],
        "cost_floor_reason_code": evaluated["reason_code"],
    }


def _select_same_day_call_scan_snapshot(
    *,
    fact: Mapping[str, Any],
    account: str,
    market: str,
    wheel_scan_evidence: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    if not isinstance(wheel_scan_evidence, Mapping):
        return None, None
    tz_name = _SCAN_MARKET_TIMEZONES.get(market)
    if not tz_name:
        return None, None
    try:
        fill_ms = int(fact["event_time_ms"])
    except (KeyError, TypeError, ValueError):
        return None, None
    if fill_ms <= 0:
        return None, None
    fill_date = datetime.fromtimestamp(fill_ms / 1000, tz=ZoneInfo(tz_name)).date().isoformat()
    symbol = canonical_symbol(fact["contract_key"]["underlying_symbol"]) or str(fact["contract_key"]["underlying_symbol"]).strip().upper()
    snapshots = [
        row for row in wheel_scan_evidence.get("snapshots") or []
        if isinstance(row, Mapping)
    ]
    snapshots.sort(
        key=lambda row: (int(row.get("sealed_at_ms") or 0), str(row.get("run_id") or "")),
        reverse=True,
    )
    expected_account = str(account or "").strip().lower()
    expected_market = str(market or "").strip().lower()
    for snap in snapshots:
        if (
            str(snap.get("account") or "").strip().lower() != expected_account
            or str(snap.get("market") or "").strip().lower() != expected_market
        ):
            continue
        try:
            sealed_ms = int(snap.get("sealed_at_ms") or 0)
        except (TypeError, ValueError):
            continue
        if sealed_ms <= 0 or sealed_ms > fill_ms:
            continue
        snap_date = str(snap.get("sealed_local_date") or "").strip()
        if not snap_date:
            snap_date = datetime.fromtimestamp(sealed_ms / 1000, tz=ZoneInfo(tz_name)).date().isoformat()
        if snap_date != fill_date:
            continue
        scopes = snap.get("scopes") if isinstance(snap.get("scopes"), Mapping) else {}
        scope = scopes.get(symbol)
        if not isinstance(scope, Mapping):
            continue
        if str(scope.get("status") or "").strip().lower() in {"completed", "not_applicable"}:
            return snap, scope
    return None, None


def _attach_call_scan_recommendation_evidence(
    *,
    fact: Mapping[str, Any],
    proposals: Sequence[dict[str, Any]],
    account: str,
    market: str,
    wheel_scan_evidence: Mapping[str, Any] | None,
) -> None:
    if fact["contract_key"]["option_type"] != "call":
        return
    wheel_proposals = [item for item in proposals if item.get("strategy") == "wheel"]
    if not wheel_proposals:
        return
    snap, scope = _select_same_day_call_scan_snapshot(
        fact=fact, account=account, market=market, wheel_scan_evidence=wheel_scan_evidence,
    )
    if snap is None or scope is None:
        for item in wheel_proposals:
            item["scan_recommendation_matched"] = False
            item["scan_recommendation"] = None
        return
    scope_complete = (
        str(scope.get("status") or "").strip().lower() == "completed"
        and str(scope.get("reason_code") or "").strip().lower() != "partial_data"
    )
    scanned_branches = snap.get("scanned_branches") if isinstance(snap.get("scanned_branches"), Mapping) else {}
    competing_branch_ids = {
        str(item.get("wheel_branch_id") or "").strip()
        for item in wheel_proposals
        if str(item.get("wheel_branch_id") or "").strip()
    }
    # Note-1: every competing branch must exist in scanned_branches with candidate_status == "completed"
    # and clean evidence so a branch activated/released after the scan cannot be silently skipped.
    all_candidates_scanned = bool(competing_branch_ids) and all(
        isinstance(scanned_branches.get(branch_id), Mapping)
        and str(scanned_branches[branch_id].get("candidate_status") or "").strip().lower() == "completed"
        and str(scanned_branches[branch_id].get("candidate_evidence_reason") or "").strip().lower()
        not in _UNUSABLE_SCAN_BRANCH_EVIDENCE
        for branch_id in competing_branch_ids
    )
    symbol = canonical_symbol(fact["contract_key"]["underlying_symbol"]) or str(fact["contract_key"]["underlying_symbol"]).strip().upper()
    expiration_ymd = str(fact["contract_key"].get("expiration_ymd") or "").strip()
    try:
        fill_strike = Decimal(str(fact["contract_key"]["strike"]))
        fill_multiplier = int(fact["multiplier"])
        fill_contracts = int(fact["contracts"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        for item in wheel_proposals:
            item["scan_recommendation_matched"] = False
            item["scan_recommendation"] = None
        return
    recs_by_branch: dict[str, Mapping[str, Any]] = {}
    for rec in snap.get("recommendations") or []:
        if not isinstance(rec, Mapping):
            continue
        rec_branch = str(rec.get("wheel_branch_id") or "").strip()
        rec_sym = canonical_symbol(rec.get("symbol")) or str(rec.get("symbol") or "").strip().upper()
        rec_exp = str(rec.get("expiration_ymd") or "").strip()
        try:
            rec_strike = Decimal(str(rec.get("strike")))
            rec_mult = int(rec.get("multiplier") or 0)
            rec_granted = int(rec.get("granted_contracts") or 0)
        except (TypeError, ValueError, InvalidOperation):
            continue
        if (
            rec_branch
            and rec_sym == symbol
            and rec_exp == expiration_ymd
            and rec_strike == fill_strike
            and rec_mult == fill_multiplier
            and rec_granted > 0
        ):
            recs_by_branch[rec_branch] = rec
    for item in wheel_proposals:
        branch_id = str(item.get("wheel_branch_id") or "").strip()
        matched_rec = recs_by_branch.get(branch_id)
        if matched_rec is None:
            item["scan_recommendation_matched"] = False
            item["scan_recommendation"] = None
            continue
        granted = int(matched_rec["granted_contracts"])
        item["scan_recommendation_matched"] = True
        item["scan_recommendation"] = {
            "run_id": str(snap.get("run_id") or ""),
            "snapshot_hash": str(snap.get("snapshot_hash") or ""),
            "sealed_at_utc": str(snap.get("sealed_at_utc") or ""),
            "candidate_id": str(matched_rec.get("candidate_id") or ""),
            "granted_contracts": granted,
            "covers_fill": granted >= fill_contracts,
            "scan_complete": scope_complete,
            "all_candidates_scanned": all_candidates_scanned,
        }


def _proposal_sort_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
    scan_hit = item.get("scan_recommendation_matched") is True
    meets_floor = item.get("meets_cost_floor")
    floor_rank = 0 if meets_floor is True else (1 if meets_floor is None else 2)
    available = item.get("available_shares")
    cost = item.get("cost_per_share")
    return (
        0 if (scan_hit and meets_floor is True) else 1,
        0 if scan_hit else 1,
        floor_rank,
        0 if item.get("eligible") is True else 1,
        -(int(available)) if available is not None else 1,
        cost is None,
        float(cost) if cost is not None else 0.0,
        str(item.get("candidate_id") or ""),
    )


def build_trade_attribution_view(
    rows: Mapping[str, Any], *, config: Mapping[str, Any], account: str, market: str, now_ms: int,
    combo_evidence: Mapping[str, Any] | None = None, capacity_observation: Mapping[str, Any] | None = None,
    wheel_scan_evidence: Mapping[str, Any] | None = None,
    combo_mode: str = "off", revalidate_expired: bool = False,
    _account_facts: Sequence[dict[str, Any]] | None = None,
    _reuse_ordinary_events: bool = False,
) -> dict[str, Any]:
    """Collect every competitor before selecting any execution; this function never writes."""
    # The Wheel package initializes its application workflows; load config after the ledger facade.
    from src.application.wheel.config import resolve_wheel_config, evaluate_wheel_activation_readiness
    combo_evidence = dict(combo_evidence or {})
    # Batch selection may already have projected this snapshot. Give the
    # view its own facts and reason lists before adding view-specific evidence.
    account_facts = (
        trade_attribution_facts_from_events(rows["trade_events"], account=account)
        if _account_facts is None else
        [{**fact, "reason_codes": list(fact["reason_codes"])} for fact in _account_facts]
    )
    facts = [row for row in account_facts
             if str(symbol_market(row["contract_key"]["underlying_symbol"]) or "").lower() == market]
    physical_ids = resolve_futu_account_ids(config, account=account)
    settings = infer_futu_portfolio_settings(config, account=account)
    for fact in facts:
        ref = fact["broker_account_ref"]
        if (len(physical_ids) != 1 or ref.get("external_account_id") not in physical_ids
                or ref.get("environment") != str(settings.get("trd_env") or "").upper()
                or ref.get("broker_id") != "futu"):
            fact["reason_codes"].append("configured_physical_account_mismatch")
            fact["ordinary_previewable"] = False
    stored = {row["record_id"]: row["fields"] for row in rows["stored_position_lots"]}
    wheel_config = resolve_wheel_config(config, account, market=market)
    readiness = evaluate_wheel_activation_readiness(
        wheel_config.get("activation_descriptor"), rows.get("wheel_activation_window"),
        account_configured=wheel_config["account_configured"],
    )
    intent_history_readiness = (readiness if wheel_config["account_configured"] else
        evaluate_wheel_activation_readiness(wheel_config.get("activation_descriptor"),
            rows.get("wheel_activation_window"), account_configured=True))
    late_intent_allowed = (readiness["reason_code"] in {"closed_window", "account_not_configured"}
        and intent_history_readiness["reason_code"] in {None, "closed_window"}
        and not intent_history_readiness.get("policy_drift"))
    model, capacity_model = build_wheel_read_model_with_capacity_from_rows(
        rows, account=account, as_of_ms=now_ms, market=market, monitoring_readiness=readiness,
    )
    branches = model["wheel_branches"]
    assigned_stock = model.get("assigned_stock_projection")
    assigned_stock = assigned_stock if isinstance(assigned_stock, Mapping) else {}
    stock_by_lot_id: dict[str, list[Mapping[str, Any]]] = {}
    for stock_row in assigned_stock.get("_all_assigned_stock_lots") or []:
        if isinstance(stock_row, Mapping):
            lot_key = str(stock_row.get("stock_lot_id") or "").strip()
            if lot_key:
                stock_by_lot_id.setdefault(lot_key, []).append(stock_row)
    events_by_id = {}
    for event in rows["trade_events"]:
        events_by_id.setdefault(event["event_id"], event)
    known_event_ids = set(events_by_id)
    conflict_statuses = {}
    wheel_events, _wheel_errors = effective_wheel_events(rows["account_wheel_events"], as_of_ms=now_ms, trade_events=rows["trade_events"],
        conflict_statuses=conflict_statuses,
        known_trade_event_ids=known_event_ids)
    blocked_executions = {execution for event in wheel_events if event["event_type"] == "wheel_attribution_conflict"
        and not conflict_statuses[event["event_id"]]["resolved"]
        for execution in event["payload"]["execution_keys"]}
    trusted_call_branches = {branch["wheel_branch_id"] for branch in branches
                            if branch["direction"] == "call" and branch["integrity_status"] == "trusted"}
    consumed_call_fills = {(event.get("wheel_branch_id") or event.get("stock_lot_id"), event["source_trade_event_id"])
                          for event in wheel_events if event["event_type"] == "wheel_call_intent_consumed"
                          and (event.get("wheel_branch_id") or event.get("stock_lot_id")) in trusted_call_branches}
    confirmed_members_by_group: dict[str, list[str]] = {}
    for row in facts:
        group_id = str(row.get("strategy_group_id") or "").strip()
        if group_id:
            confirmed_members_by_group.setdefault(group_id, []).append(row["lot_id"])
    candidates: dict[str, list[dict[str, Any]]] = {row["lot_id"]: [] for row in facts}
    booked_positions: dict = {}

    def check_capacity(fact, **kwargs):
        return trade_attribution_capacity_check(
            config=config, fact=fact, facts=account_facts, wheel_read_model=capacity_model,
            observation=capacity_observation or {}, now_ms=now_ms, _booked_positions=booked_positions, **kwargs,
        )

    # Rows/account/market are fixed for this invocation. Historical branches may
    # be reused only at the identical fill instant, never across distinct times.
    branch_account_refs: dict[str, dict[str, Any] | None] = {}
    historical_branches_by_time: dict[int, dict[str, Any]] = {}
    historical_rows = None
    # Current intent snapshots share one time and one observed event set.
    current_intents: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for fact in facts:
        lot = fact["lot_id"]
        if effective_contracts_open(stored.get(lot) or {}) != fact["contracts_open"]:
            fact["reason_codes"].append("ledger_projection_mismatch")
        group_id = str(fact.get("strategy_group_id") or "").strip()
        if group_id and group_id in confirmed_members_by_group:
            fact["combo_members"] = sorted(confirmed_members_by_group[group_id])
        if fact["position_side"] != "short" or fact["contracts_open"] <= 0:
            continue
        contract = fact["contract_key"]
        matching_branches = [branch for branch in branches
            if branch["symbol"] == contract["underlying_symbol"] and branch["direction"] == contract["option_type"]
            and branch["lifecycle_status"] == "active"]
        if not matching_branches:
            continue
        fill_time = fact["event_time_ms"]
        if fill_time not in historical_branches_by_time:
            if not historical_branches_by_time:
                historical_rows = _HistoricalTradeRows.from_rows(rows)
            historical_branches_by_time[fill_time] = _historical_attribution_branches(
                rows, account=account, as_of_ms=fill_time, market=market,
                historical_rows=historical_rows,
            )
        history = historical_branches_by_time[fill_time]
        for branch in matching_branches:
            branch_id = branch["wheel_branch_id"]
            reasons = []
            prior = history.get(branch_id)
            if prior is None or prior["lifecycle_status"] != "active":
                continue
            if prior["integrity_status"] != "trusted":
                reasons.append("wheel_branch_not_trusted_at_fill")
            if branch_id not in branch_account_refs:
                branch_account_refs[branch_id] = _branch_account_ref(branch, rows)
            branch_ref = branch_account_refs[branch_id]
            if branch_ref is not None and branch_ref != fact["broker_account_ref"]:
                continue
            if branch_ref is None:
                reasons.append("wheel_physical_account_unproven")
            rejected = [event for event in wheel_events
                if event["event_type"] == f"wheel_{branch['direction']}_linkage_rejected"
                and (event.get("wheel_branch_id") or event.get("stock_lot_id")) == branch_id
                and fact["open_event_id"] in {(event.get("payload") or {}).get(key)
                    for key in ("call_open_event_id", "option_open_event_id", "put_open_event_id")}]
            if rejected:
                continue
            fill = events_by_id[fact["open_event_id"]]
            intent_check = resolve_wheel_fill_intent(branch, fill, rows["account_wheel_events"], now_ms=now_ms,
                known_trade_event_ids=known_event_ids, _current_intents=current_intents)
            reasons.extend(intent_check["reason_codes"])
            intent = intent_check["intent"]
            if branch["integrity_status"] != "trusted" or (not readiness["ready"]
                    and not (late_intent_allowed and intent is not None)):
                reasons.append("wheel_branch_not_ready")
            consumed_reservation = ({"wheel_branch_id": branch_id, "intent_id": intent["intent_id"],
                "contracts": intent_check["reserved_contracts_to_consume"]} if intent else None)
            try:
                multiplier = int(fact["multiplier"])
                if multiplier <= 0 or multiplier != fact["multiplier"]:
                    raise ValueError("invalid multiplier")
                available = (int(branch["shares_remaining"]) - int(branch.get("active_option_committed_shares") or 0)
                             - int(branch.get("active_intent_reserved_shares") or 0)) if branch["direction"] == "call" else (
                    int(branch["remaining_contracts"]) - int(branch.get("active_option_committed_contracts") or 0)
                    - int(branch.get("active_intent_reserved_contracts") or 0)) * multiplier
                available += intent_check["reserved_contracts_to_consume"] * multiplier
                if fact["wheel_branch_id"] == branch_id:
                    available += fact["contracts_open"] * multiplier
                if fact["contracts"] * multiplier > available:
                    reasons.append("wheel_branch_capacity_exceeded")
            except (KeyError, TypeError, ValueError):
                available = None
                reasons.append("wheel_branch_capacity_unavailable")
            # Trusted coverage at both times proves this unrelated branch is
            # already occupied, not an alternative target or competing demand.
            # Keep unknown evidence, intents and prior single/multi ownership.
            already_linked_to_branch = (
                fact["wheel_branch_id"] == branch_id
                or any(item["wheel_branch_id"] == branch_id
                       for item in fact.get("wheel_call_allocations") or [])
            )
            other_reasons = [
                code for code in reasons
                if code != "wheel_branch_capacity_exceeded"
            ]
            if (branch["direction"] == "call" and intent is None
                    and not already_linked_to_branch and not other_reasons
                    and prior.get("coverage", {}).get("status") == "full"
                    and lot not in prior.get("active_option_lot_ids", [])
                    and lot not in branch.get("active_option_lot_ids", [])):
                if (available == 0 and reasons == ["wheel_branch_capacity_exceeded"]
                        and branch.get("coverage", {}).get("status") == "full"):
                    continue
                coverage = branch.get("coverage") or {}
                coverage_status = coverage.get("status")
                coverage_reasons = set(coverage.get("reason_codes") or ())
                if (fact["status"] == "ordinary"
                        and (coverage_status in {"full", "partial", "none", "not_applicable"}
                             or (coverage_status == "unavailable"
                                 and coverage_reasons == {"linkage_unresolved"}))):
                    continue
            check = check_capacity(fact, consumed_reservation=consumed_reservation)
            reasons.extend(check["reason_codes"])
            call_evidence = (
                _call_cost_floor_evidence(fact=fact, branch=branch, stock_by_lot_id=stock_by_lot_id)
                if branch["direction"] == "call"
                else {}
            )
            candidates[lot].append({"candidate_id": "wheel:" + branch_id, "strategy": "wheel", "eligible": not reasons,
                "reason_codes": sorted(set(reasons)), "wheel_branch_id": branch_id, "member_lot_ids": [lot],
                "branch_generation_hash": branch["batch_generation_hash"], "available_shares": available,
                "competition_available_shares": None if available is None else available - (fact["contracts_open"] * multiplier if fact["wheel_branch_id"] == branch_id else 0),
                "intent_id": intent["intent_id"] if intent else None, "consumed_reservation": consumed_reservation,
                "intent_remaining_contracts": intent["remaining_contracts"] if intent else None,
                "capacity_evidence_complete": check.get("evidence_complete") is True,
                "capacity_reason_codes": check["reason_codes"],
                **call_evidence})
    # Same-intent executions transfer reservation together in one ledger transaction.
    intent_groups: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for fact in facts:
        if fact["status"] != "pending" or fact["reason_codes"]:
            continue
        for candidate in candidates[fact["lot_id"]]:
            if candidate.get("intent_id"):
                intent_groups.setdefault((candidate["wheel_branch_id"], candidate["intent_id"]), []).append((fact, candidate))
    for group in intent_groups.values():
        total = sum(fact["contracts"] for fact, _ in group)
        credit = sum(candidate["consumed_reservation"]["contracts"] for _, candidate in group)
        member_ids = sorted(fact["lot_id"] for fact, _ in group)
        for fact, candidate in group:
            reasons = set(candidate["reason_codes"]) - set(candidate.pop("capacity_reason_codes"))
            reasons.discard("wheel_branch_capacity_exceeded")
            if total > candidate["intent_remaining_contracts"]:
                reasons.add("competing_fills_exceed_intent_remainder")
            if candidate["available_shares"] is not None:
                extra_credit = (credit - candidate["consumed_reservation"]["contracts"]) * int(fact["multiplier"])
                candidate["available_shares"] += extra_credit
                candidate["competition_available_shares"] += extra_credit
                if total * int(fact["multiplier"]) > candidate["available_shares"]:
                    reasons.add("wheel_branch_capacity_exceeded")
            candidate["consumed_reservation"]["contracts"] = credit
            candidate["member_lot_ids"] = member_ids
            check = check_capacity(fact, consumed_reservation=candidate["consumed_reservation"])
            reasons.update(check["reason_codes"])
            candidate["capacity_evidence_complete"] = check.get("evidence_complete") is True
            candidate["reason_codes"] = sorted(reasons)
            candidate["eligible"] = not reasons
    for proposals in candidates.values():
        for proposal in proposals:
            proposal.pop("capacity_reason_codes", None)
    demands: dict[str, int] = {}
    reserved_call_demands: dict[tuple[str, str], int] = {}
    for fact in facts:
        if fact["status"] != "pending":
            continue
        for candidate in candidates[fact["lot_id"]]:
            if candidate["strategy"] == "wheel" and candidate["capacity_evidence_complete"]:
                key = candidate["candidate_id"]
                demands[key] = demands.get(key, 0) + fact["contracts"] * int(fact["multiplier"])
                if (fact["contract_key"]["option_type"] == "call" and candidate.get("intent_id")
                        and (candidate.get("consumed_reservation") or {}).get("contracts", 0) > 0):
                    intent_key = (key, candidate["intent_id"])
                    reserved_call_demands[intent_key] = reserved_call_demands.get(intent_key, 0) + fact["contracts"] * int(fact["multiplier"])
    portfolio = (capacity_observation or {}).get("portfolio") or {}
    snapshot = portfolio.get("position_snapshot_input") or {}
    from src.application.portfolio_context_service import cash_snapshot_evidence
    capacity_semantic = {
        "authority": {key: value for key, value in (portfolio.get("capacity_authority") or {}).items() if key != "source_observed_at"},
        "positions": sorted(({key: row.get(key) for key in ("instrument_ref", "position_side", "quantity")}
                             for row in snapshot.get("rows") or []), key=canonical_sha256),
        "scope": snapshot.get("scope"), "completeness": snapshot.get("completeness"), "errors": snapshot.get("errors"),
        # Re-observation clocks and sub-pip FX ticks may move without changing capacity eligibility;
        # live FX rates are always rechecked by evaluate_booked_option_capacity before commit.
        "cash_evidence": {key: value for key, value in cash_snapshot_evidence(portfolio).items()
                          if key not in {"cash_source_observed_at", "capacity_identity_hash", "capacity_authority"}},
        "fx_status": portfolio.get("exchange_rate_status"),
    }
    results = []
    ordinary_events = None
    if facts:
        # account_facts is the first member in the sorted canonical object.
        # Its string pairs are unchanged for every attribution in this view.
        account_facts_prefix = sha256(canonical_json_bytes({
            "account_facts": sorted((item["open_event_id"], item["input_hash"]) for item in account_facts),
        })[:-1] + b",")
    for fact in facts:
        proposals = sorted(candidates[fact["lot_id"]], key=lambda row: row["candidate_id"])
        for proposal in proposals:
            demand = demands.get(proposal["candidate_id"], 0)
            # An active reservation belongs to its matching fills, not older unbound Calls.
            if (fact["contract_key"]["option_type"] == "call" and proposal.get("intent_id")
                    and (proposal.get("consumed_reservation") or {}).get("contracts", 0) > 0):
                demand = reserved_call_demands.get((proposal["candidate_id"], proposal["intent_id"]), 0)
            elif (fact["status"] == "linked" and fact.get("wheel_branch_id") == proposal.get("wheel_branch_id")
                    and (fact.get("wheel_branch_id"), fact["open_event_id"]) in consumed_call_fills):
                # Consumption releases the reservation, not the proven ownership of its fill.
                demand = 0
            if (proposal["strategy"] == "wheel" and proposal["capacity_evidence_complete"]
                    and proposal["available_shares"] is not None
                    and demand > proposal["competition_available_shares"]):
                proposal["reason_codes"] = sorted(set(proposal["reason_codes"]) | {"competing_fills_exceed_capacity"})
                proposal["eligible"] = False
        _attach_call_scan_recommendation_evidence(
            fact=fact, proposals=proposals, account=account, market=market,
            wheel_scan_evidence=wheel_scan_evidence,
        )
        proposals.sort(key=_proposal_sort_key)
        existing = {**fact, "candidate_id": "wheel:" + fact["wheel_branch_id"] if fact["wheel_branch_id"]
                    else "combo:" + fact["strategy_group_id"] if fact["strategy_group_id"] else None}
        if fact["execution_key"] in blocked_executions:
            existing["status"] = "conflict"
        complete = (combo_evidence.get("complete") is not False) and not fact["reason_codes"]
        unopposed = ordinary_attribution_is_unopposed(fact=fact, facts=account_facts, proposals=proposals)
        effective_complete = complete and (unopposed or bool(proposals))
        preserving_ordinary = (fact["status"] == "ordinary" and fact["origin"] == "rule"
            and existing["status"] != "conflict" and not fact["reason_codes"]
            and unopposed)
        ordinary_basis = None
        if complete and existing["status"] != "conflict":
            if ordinary_events is None or not _reuse_ordinary_events:
                ordinary_events = _effective_events(rows["trade_events"])
            ordinary_basis = ordinary_attribution_basis(fact=fact, facts=account_facts,
                events=ordinary_events, proposals=proposals, exposures=(),
                exposure_ids=(),
                observation=capacity_observation or {}, now_ms=now_ms)
            if ordinary_basis is not None and check_capacity(fact)["status"] != "available":
                ordinary_basis = None
        resolution = resolve_trade_attribution(
            candidates=tuple([] if ordinary_basis else proposals),
            evidence_complete=effective_complete,
            existing=existing, applicable=fact["contracts_open"] > 0)
        selecting_ordinary = ordinary_basis is not None and fact["status"] != "ordinary"
        ref = fact["broker_account_ref"]
        enabled = any(row["broker"] == ref.get("broker_id") and row["physical_account_id"] == ref.get("external_account_id")
            and row["environment"] == ref.get("environment") and row["account"] == account and row["market"] == market
            and row["policy_version"] == ATTRIBUTION_POLICY_VERSION and row["effective_from_ms"] <= fact["event_time_ms"]
            for row in rows.get("attribution_policy_enablings") or [])
        capacity_evidence = capacity_semantic
        if ordinary_basis is None and not any(proposal["strategy"] == "wheel" for proposal in proposals):
            # Only position evidence can change an existing Combo membership decision.
            capacity_evidence = {key: capacity_semantic[key] for key in (
                "authority", "scope", "completeness", "errors")}
            capacity_evidence["positions"] = [row for row in capacity_semantic["positions"]
                if (row.get("instrument_ref") or {}).get("asset_type") == "option"]
            capacity_evidence["scope"] = {**(snapshot.get("scope") or {}),
                "asset_types": [asset for asset in (snapshot.get("scope") or {}).get("asset_types", [])
                                if asset == "option"]}
        elif fact["contract_key"]["option_type"] == "call":
            # Covered Call attribution verifies stock/option inventory only, never cash or FX.
            capacity_evidence = {key: capacity_semantic[key] for key in (
                "authority", "positions", "scope", "completeness", "errors")}
        narrowing_basis = fact.get("narrowing_basis")
        if (
            not selecting_ordinary
            and "wheel_call_narrowed_by_cost_floor_and_scan" in resolution.reason_codes
            and resolution.selected_candidate_id
        ):
            winner = next(
                (item for item in proposals if item["candidate_id"] == resolution.selected_candidate_id),
                None,
            )
            if winner is not None:
                narrowing_basis = {
                    "reason": "wheel_call_narrowed_by_cost_floor_and_scan",
                    "wheel_branch_id": winner.get("wheel_branch_id"),
                    "candidate_id": winner["candidate_id"],
                    "cost_per_share": winner.get("cost_per_share"),
                    "meets_cost_floor": winner.get("meets_cost_floor"),
                    "scan_recommendation": winner.get("scan_recommendation"),
                }
        semantic = {"fact_hash": fact["input_hash"], "candidates": proposals, "policy": wheel_config.get("policy_hash"),
                    "complete": effective_complete, "enabled": enabled, "capacity": capacity_evidence, "ordinary_basis": ordinary_basis,
                    "combo_inferences": sorted(({key: pair.get(key) for key in (
                        "inference_id", "status", "input_snapshot_hash", "put_lot_snapshot", "call_lot_snapshot",
                        "proposal_expires_at_ms", "strategy_group_id")} for pair in rows.get("account_combo_inferences") or []),
                        key=lambda pair: pair["inference_id"]),
                    "wheel_evidence": sorted((event["event_id"], event["payload_hash"]) for event in wheel_events)}
        input_digest = account_facts_prefix.copy()
        input_digest.update(canonical_json_bytes(semantic)[1:])
        results.append({**fact, "status": "ordinary" if preserving_ordinary else "pending" if selecting_ordinary else resolution.status,
            "candidate_ids": [item["candidate_id"] for item in proposals] if (ordinary_basis or resolution.candidate_ids) else [],
            "candidates": proposals, "ordinary_basis": ordinary_basis,
            **({"narrowing_basis": narrowing_basis} if narrowing_basis is not None else {}),
            "reason_codes": sorted(set(fact["reason_codes"]) | ({"existing_ordinary_preserved"} if preserving_ordinary else {"awaiting_ledger_commit"} if selecting_ordinary else set(resolution.reason_codes))),
            "ordinary_previewable": fact["ordinary_previewable"] and not fact["reason_codes"],
            "selected_candidate_id": ("ordinary" if selecting_ordinary else resolution.selected_candidate_id) if enabled and not preserving_ordinary else None, "rules_enabled": enabled,
            "input_hash": input_digest.hexdigest(), "evaluated_at_ms": now_ms, "evidence_complete": effective_complete,
            "capacity_evidence": {
                "semantic_sha256": canonical_sha256(capacity_evidence),
                "authority": dict(portfolio.get("capacity_authority") or {}),
                "snapshot": {key: snapshot.get(key) for key in
                    ("snapshot_id", "source_id", "observed_at_utc", "completeness")},
            },
            "coverage": next((branch.get("coverage") for branch in branches if branch["wheel_branch_id"] == fact["wheel_branch_id"]), None),
            "direction": fact["contract_key"]["option_type"]})
    return {"rows": results, "wheel_model": capacity_model, "combo_evidence": dict(combo_evidence),
            "conflict_statuses": conflict_statuses}




def apply_trade_attribution(
    repo: Any, *, account: str, market: str, config: Mapping[str, Any], execution_key: str,
    candidate_id: str, expected_input_hash: str, request_id: str, actor: str,
    combo_evidence: Mapping[str, Any] | None = None, capacity_observation: Mapping[str, Any] | None = None,
    wheel_scan_evidence: Mapping[str, Any] | None = None,
    combo_mode: str = "off",
    stop_event: Any = None, manual: bool = False, apply_changes: bool = True,
    wheel_branch_ids: tuple[str, ...] = (), conflict_event_ids: tuple[str, ...] = (),
    member_decisions: tuple[Mapping[str, Any], ...] = (),
    before_read: Any = None,
    before_commit: Any = None,
    reference: Mapping[str, Any] | None = None,
    confirmation_receipt_route: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """One arbitration and patch path for preview, single and complete decisions."""

    if not all((execution_key, candidate_id, expected_input_hash, request_id, actor)):
        raise ValueError("attribution requires complete request identity")
    if (not isinstance(manual, bool) or any(not isinstance(value, str) or not value.strip()
                                           for value in conflict_event_ids)):
        raise ValueError("attribution decision mode or conflict identity is invalid")
    if conflict_event_ids and not manual:
        raise ValueError("conflict resolution requires a manual decision")
    requested = list(member_decisions) or [{"execution_key": execution_key, "candidate_id": candidate_id,
                                          "wheel_branch_ids": list(wheel_branch_ids)}]
    if any(not isinstance(item, Mapping) or set(item) - {"execution_key", "candidate_id", "wheel_branch_ids", "wheel_call_allocations"}
           or any(not isinstance(item.get(key), str) or not item[key].strip() for key in ("execution_key", "candidate_id"))
           or not isinstance(item.get("wheel_branch_ids", []), (list, tuple))
           or any(not isinstance(value, str) or not value.strip() for value in item.get("wheel_branch_ids", []))
           for item in requested):
        raise ValueError("attribution member decision is invalid")
    requested = [{"execution_key": item["execution_key"], "candidate_id": item["candidate_id"],
                  "wheel_branch_ids": sorted(item.get("wheel_branch_ids") or []),
                  **({"wheel_call_allocations": [dict(stock_lot_id=stock, wheel_branch_id=branch, contracts=count)
                       for stock, branch, count in parse_wheel_call_allocations(item["wheel_call_allocations"])]}
                     if "wheel_call_allocations" in item else {})} for item in requested]
    primary = [item for item in requested if item["execution_key"] == execution_key]
    if len(primary) != 1 or primary[0]["candidate_id"] != candidate_id:
        raise ValueError("attribution primary member differs from the decision")
    if wheel_branch_ids and sorted(wheel_branch_ids) != primary[0]["wheel_branch_ids"]:
        raise ValueError("attribution primary allocation differs from the decision")
    if (len({item["execution_key"] for item in requested}) != len(requested)
            or len(set(conflict_event_ids)) != len(conflict_event_ids)):
        raise ValueError("attribution decision contains duplicate members or conflicts")
    request_content = {"account": account, "market": market, "actor": actor, "manual": manual,
        "members": sorted(requested, key=lambda item: item["execution_key"]),
        "conflict_event_ids": sorted(conflict_event_ids), "input_hash": expected_input_hash}
    if reference is not None:
        request_content["reference"] = dict(reference)

    def run(active: Any, conn: Any) -> dict[str, Any]:
        if before_read is not None:
            before_read(active)
        rows = read_trade_attribution_snapshot(active, account=account, market=market, conn=conn)
        facts = trade_attribution_facts_from_events(rows["trade_events"], account=account)
        by_key = {row["execution_key"]: row for row in facts if row["execution_key"]}
        if execution_key not in by_key or len(by_key) != len([row for row in facts if row["execution_key"]]):
            raise ValueError("attribution execution is not unique")
        instant = int(time.time() * 1000)
        prior = read_trade_attribution_decision(rows, account=account, request_id=request_id,
            request_content=request_content, now_ms=instant)
        if prior is not None:
            return {**by_key[execution_key], **prior, "write_applied": False}
        if any(item["candidate_id"].startswith("combo:") for item in requested):
            raise ValueError("combo_yield attribution write has been retired")
        if stop_event is not None and stop_event.is_set():
            raise ValueError("attribution cancelled")
        view = build_trade_attribution_view(rows, config=config, account=account, market=market, now_ms=instant,
            combo_evidence=combo_evidence, capacity_observation=capacity_observation,
            wheel_scan_evidence=wheel_scan_evidence, combo_mode=combo_mode,
            revalidate_expired=manual)
        current = next(row for row in view["rows"] if row["execution_key"] == execution_key)
        if reference is None and not conflict_event_ids and not member_decisions and current["status"] == "linked" and not by_key[execution_key]["reason_codes"]:
            fact = by_key[execution_key]
            existing_target = ("wheel:" + fact["wheel_branch_id"] if fact["wheel_branch_id"] else
                               "combo:" + fact["strategy_group_id"] if fact["strategy_group_id"] else None)
            if fact.get("wheel_call_allocations"):
                existing_branches = sorted(row["wheel_branch_id"] for row in fact["wheel_call_allocations"]
                                           for _ in range(row["contracts"]))
                existing_target = "wheel-multi:" + canonical_sha256(existing_branches)[:24]
                if not manual or sorted(wheel_branch_ids) != existing_branches:
                    if not (manual and fact.get("origin") == "rule"):
                        raise ValueError("Wheel Call allocation conflicts with durable membership")
            if candidate_id == existing_target:
                return {**fact, "write_applied": False}
            if not (manual and fact.get("origin") == "rule" and fact.get("narrowing_basis")):
                raise ValueError("attribution target conflicts with durable membership")
        if current["input_hash"] != expected_input_hash:
            raise ValueError("attribution evidence changed; use trade_attribution_read prepare_confirmation=true input_hash to create a new preview")
        if reference is not None:
            if reference.get("kind") == "combo":
                raise ValueError("combo_yield attribution write has been retired")
            elif reference.get("kind") == "wheel":
                model = view["wheel_model"]
                proposals = (model["linkage_candidates"] if reference.get("direction") == "call" else
                    project_wheel_linkage_candidates(model["wheel_branches"], rows["account_position_lots"], rows["account_wheel_events"]))
                matches = [item for item in proposals
                    if item.get("call_record_id", item.get("option_record_id")) == current["lot_id"]
                    and item.get("linkage_candidate_id") == reference.get("linkage_candidate_id")
                    and item.get("batch_generation_hash") == reference.get("batch_generation_hash")
                    and "wheel:" + str(item.get("wheel_branch_id") or item.get("stock_lot_id")) == candidate_id]
            else:
                raise ValueError("unknown attribution reference")
            if len(matches) != 1:
                raise ValueError("attribution reference is stale or unavailable")
        conflicts = [row for row in rows["account_wheel_events"] if row["event_id"] in conflict_event_ids]
        if (len(conflicts) != len(conflict_event_ids) or any(row["event_type"] != "wheel_attribution_conflict"
                or row["account"] != account or view["conflict_statuses"].get(row["event_id"], {}).get("resolved") for row in conflicts)):
            raise ValueError("attribution conflict target is unavailable")
        generations = {branch["wheel_branch_id"]: branch["batch_generation_hash"] for branch in view["wheel_model"]["wheel_branches"]}
        if any(row["wheel_branch_id"] not in generations for row in conflicts):
            raise ValueError("attribution conflict branch generation is unavailable")
        if conflicts:
            # Exclude only selected conflict records, after binding the real snapshot.
            selected = set(conflict_event_ids)
            evaluation_rows = {**rows, "account_wheel_events": [row for row in rows["account_wheel_events"]
                if row["event_id"] not in selected and (row.get("payload") or {}).get("conflict_event_id") not in selected]}
            view = build_trade_attribution_view(evaluation_rows, config=config, account=account, market=market,
                now_ms=instant, combo_evidence=combo_evidence, capacity_observation=capacity_observation,
                wheel_scan_evidence=wheel_scan_evidence, combo_mode=combo_mode,
                revalidate_expired=manual)
        else:
            evaluation_rows = rows
        evaluated = {row["execution_key"]: row for row in view["rows"]}
        decisions = {item["execution_key"]: dict(item) for item in requested}
        if not conflicts and len(decisions) == 1:
            chosen = next((item for item in evaluated[execution_key]["candidates"] if item["candidate_id"] == candidate_id), None)
            if chosen:
                decisions = {row["execution_key"]: {"execution_key": row["execution_key"], "candidate_id": candidate_id}
                             for row in view["rows"] if row["lot_id"] in chosen["member_lot_ids"]}
                if wheel_branch_ids:
                    decisions[execution_key]["wheel_branch_ids"] = list(wheel_branch_ids)
        required = {key for row in conflicts for key in row["payload"]["execution_keys"]} if conflicts else set(decisions)
        expanded = set()
        while required - expanded:
            key = next(iter(required - expanded))
            expanded.add(key)
            fact = by_key.get(key)
            if fact is None or key not in decisions:
                continue
            item = decisions[key]
            if fact["strategy_group_id"]:
                required.update(row["execution_key"] for row in facts if row["strategy_group_id"] == fact["strategy_group_id"])
            chosen = next((value for value in evaluated[key]["candidates"] if value["candidate_id"] == item["candidate_id"]), None)
            if chosen and chosen["strategy"] == "combo_yield":
                required.update(row["execution_key"] for row in facts if row["lot_id"] in chosen["member_lot_ids"])
        if required != decisions.keys():
            raise ValueError("attribution requires an explicit complete member decision: " + str(sorted(required)))
        plans, intent_events = [], []
        branches = {row["wheel_branch_id"]: row for row in view["wheel_model"]["wheel_branches"]}
        restorations = {}
        if manual and conflicts:
            effective = _effective_events([row for row in rows["trade_events"] if row["event_time_ms"] <= instant])
            accepted: set[str] = set()
            metadata = lot_strategy_metadata_from_trade_events(effective, accepted_proof_event_ids=accepted)
            restorations = {key: _preserved_manual_wheel_call(fact=by_key[key], proposed=evaluated[key],
                decision=item, events=effective, metadata=metadata, accepted=accepted, branches=branches)
                for key, item in decisions.items()}
        preserving_wheel_batch = bool(restorations) and all(restorations.values())
        for key, item in sorted(decisions.items()):
            fact, proposed = by_key[key], evaluated[key]
            target = item["candidate_id"]
            manual_rule_rebind = (
                manual and reference is None and not conflicts
                and fact["status"] == "linked" and fact["origin"] == "rule"
                and bool(fact.get("narrowing_basis"))
                and not fact["reason_codes"]
                and bool(proposed["evidence_complete"])
            )
            manual_ordinary = manual and target == "ordinary" and proposed["ordinary_previewable"]
            if fact["reason_codes"] or not proposed["evidence_complete"] and not (manual_ordinary or preserving_wheel_batch):
                raise ValueError("attribution member identity or dependencies changed")
            if not conflicts and not manual_rule_rebind:
                assert_trade_attribution_unclaimed(rows["trade_events"], [fact["lot_id"]])
            fields = active.get_position_lot_fields(fact["lot_id"], conn=conn)
            choice = next((value for value in proposed["candidates"] if value["candidate_id"] == target), None)
            allocations = item.get("wheel_branch_ids") or []
            if target == "ordinary":
                if not manual and (proposed["selected_candidate_id"] != "ordinary" or not proposed["ordinary_basis"]):
                    raise ValueError("ordinary attribution requires complete automatic evidence or a manual decision")
                kwargs = {"strategy": resolve_option_strategy_membership(fact["contract_key"], fact["position_side"], {}).strategy}
                action = "ordinary"
            elif allocations:
                if not manual or target != "wheel-multi:" + canonical_sha256(sorted(allocations))[:24]:
                    raise ValueError("Wheel Call allocation identity is invalid")
                multi = _multi_wheel_call_attribution(view=view,
                    current={**proposed, "status": "pending", "reason_codes": []}, branch_ids=tuple(allocations),
                    decided_execution_keys=set(decisions),
                    preserved_allocations=(parse_wheel_call_allocations(restorations[key]["wheel_call_allocations"])
                        if preserving_wheel_batch else ()))
                if "wheel_call_allocations" in item and parse_wheel_call_allocations(item["wheel_call_allocations"]) != parse_wheel_call_allocations(multi["wheel_call_allocations"]):
                    raise ValueError("Wheel allocation stock identity differs from the decision")
                kwargs = {"strategy": "wheel", "leg_role": "wheel_call", "wheel_call_allocations": multi["wheel_call_allocations"]}
                action = "wheel"
            else:
                allowed = {"combo_confirmation_required", "combo_not_unique_delivered_pair"} if manual else set()
                if conflicts:
                    allowed |= {"combo_member_unavailable", "wheel_branch_capacity_exceeded", "competing_fills_exceed_capacity"}
                if (choice is None or set(choice["reason_codes"]) - allowed
                        or not manual and proposed["selected_candidate_id"] != target):
                    raise ValueError("attribution candidate is not admissible")
                action = "wheel" if choice["strategy"] == "wheel" else "combo"
                if action == "wheel":
                    branch = branches[choice["wheel_branch_id"]]
                    direction = fact["contract_key"]["option_type"]
                    kwargs = {"strategy": "wheel", "leg_role": "wheel_" + direction,
                        "source_wheel_branch_id": branch["wheel_branch_id"],
                        "source_lot_id": branch.get("stock_lot_id") if direction == "call" else None}
                    fill = next(row for row in rows["trade_events"] if row["event_id"] == fact["open_event_id"])
                    intent = resolve_wheel_fill_intent(branch, fill, [*evaluation_rows["account_wheel_events"], *intent_events],
                        now_ms=instant, known_trade_event_ids={row["event_id"] for row in rows["trade_events"]})
                    if intent["reason_codes"]:
                        raise ValueError("Wheel intent is unavailable")
                    if intent["intent"]:
                        planner = plan_wheel_call_intent_consume if direction == "call" else plan_wheel_put_intent_consume
                        payload = intent["intent"].get("payload") or {}
                        intent_events.append(planner(branch, intent["intent"], fill,
                            {"account": account, "symbol": branch["symbol"], "status": "available",
                             "shares_available_for_cover": fact["contracts"] * fact["multiplier"],
                             **{field: payload.get(field) for field in ("capacity_identity_hash", "cash_reservation_currency", "cash_reservation_amount")}},
                            recorded_at_ms=instant))
                else:
                    raise ValueError("combo_yield attribution write has been retired")
            patch = build_open_adjustment_patch_contract(fields, as_of_ms=instant, **kwargs).to_dict()
            plans.append({"fact": fact, "patch": patch, "action": action, "candidate_id": target,
                "candidate_ids": proposed["candidate_ids"], "origin": "intent" if choice and choice.get("intent_id") else "rule",
                "inference": choice.get("inference") if choice else None,
                "ordinary_basis": proposed.get("ordinary_basis") if not manual and action == "ordinary" else None,
                "narrowing_basis": proposed.get("narrowing_basis") if not manual and action == "wheel" else None})
        if before_commit is not None:
            before_commit()
        if not apply_changes:
            conn.execute("SAVEPOINT attribution_preview")
        result = write_trade_attribution_decision(active, conn=conn, account=account, request_id=request_id,
            actor=actor, input_hash=expected_input_hash, plans=plans, conflicts=conflicts,
            branch_generations=generations, now_ms=instant, manual=manual, wheel_events=intent_events,
            request_content=request_content, confirmation_receipt_route=confirmation_receipt_route)
        after_rows = read_trade_attribution_snapshot(active, account=account, market=market, conn=conn)
        after_model = build_wheel_read_model_from_rows(after_rows, account=account, as_of_ms=instant)
        after_facts = trade_attribution_facts_from_events(after_rows["trade_events"], account=account)
        targets = {plan["patch"].get("source_wheel_branch_id") for plan in plans}
        targets.update(value["wheel_branch_id"] for plan in plans for value in plan["patch"].get("wheel_call_allocations") or [])
        for branch in after_model["wheel_branches"]:
            if branch["wheel_branch_id"] in targets and branch["integrity_status"] != "trusted":
                raise ValueError("attribution final Wheel capacity or membership is invalid")
            if branch["wheel_branch_id"] in targets:
                unit = "shares" if branch["direction"] == "call" else "contracts"
                available = branch.get("shares_remaining" if unit == "shares" else "remaining_contracts")
                committed = branch.get("active_option_committed_" + unit)
                reserved = branch.get("active_intent_reserved_" + unit)
                if available is None or committed is None or committed + (reserved or 0) > available:
                    raise ValueError("attribution final Wheel capacity exceeded")
        for plan in plans:
            if plan["action"] != "ordinary" and plan["fact"]["position_side"] == "short":
                check = trade_attribution_capacity_check(config=config, fact=plan["fact"], facts=after_facts, wheel_read_model=after_model,
                    observation=capacity_observation, now_ms=int(time.time() * 1000),
                    check_account_capacity=plan["action"] == "wheel")
                if check["status"] != "available":
                    raise ValueError("attribution capacity changed before commit")
        if stop_event is not None and stop_event.is_set():
            raise ValueError("attribution cancelled before commit")
        if before_commit is not None:
            before_commit()
        if not manual and any(plan["action"] == "ordinary" for plan in plans):
            final = build_trade_attribution_view(after_rows, config=config, account=account, market=market,
                now_ms=int(time.time() * 1000), combo_evidence=combo_evidence,
                capacity_observation=capacity_observation, wheel_scan_evidence=wheel_scan_evidence, combo_mode=combo_mode)
            for plan in plans:
                member = next(row for row in final["rows"] if row["execution_key"] == plan["fact"]["execution_key"])
                if not plan["ordinary_basis"] or member["ordinary_basis"] != plan["ordinary_basis"]:
                    raise ValueError("ordinary attribution evidence changed before commit")
            if stop_event is not None and stop_event.is_set():
                raise ValueError("attribution cancelled before commit")
        after = next(row for row in after_facts
                     if row["execution_key"] == execution_key)
        if not apply_changes:
            conn.execute("ROLLBACK TO attribution_preview")
            conn.execute("RELEASE attribution_preview")
            return {**current, **result, "write_applied": False, "members": plans,
                "request_content": request_content,
                "conflict_event_ids": list(conflict_event_ids), "branch_generations": generations,
                **({"wheel_call_allocations": plans[0]["patch"]["wheel_call_allocations"]}
                   if plans[0]["patch"].get("wheel_call_allocations") else {})}
        return {**after, **result}

    return with_sqlite_repo_transaction(repo, run, require_projection_publication=True)


def trade_attribution_capacity_check(
    *, fact: Mapping[str, Any], facts: Sequence[Mapping[str, Any]],
    wheel_read_model: Mapping[str, Any], observation: Mapping[str, Any], now_ms: int,
    config: Mapping[str, Any],
    consumed_reservation: Mapping[str, Any] | None = None,
    check_account_capacity: bool = True,
    _booked_positions: dict | None = None,
) -> dict[str, Any]:
    """Verify booked positions; Wheel additionally requires account coverage."""
    from datetime import datetime, timezone
    from domain.domain.position_snapshot import position_snapshot_scope_errors
    from domain.domain.risk_capacity import broker_capacity_binding
    from domain.domain.symbol_identity import symbol_market

    reasons: set[str] = set()
    portfolio = observation.get("portfolio") or {}
    snapshot = portfolio.get("position_snapshot_input") or {}
    ref = fact.get("broker_account_ref") or {}
    market = str(symbol_market(fact["contract_key"]["underlying_symbol"]) or "").lower()
    authority = broker_capacity_binding(portfolio)
    if ref.get("broker_id") == "futu":
        # Ledger callers supply qualified snapshot scope without cash-source metadata.
        legacy = portfolio.get("capacity_authority") or {}
        authority = {**legacy, "broker_id": "futu", "broker_account_id": legacy.get("futu_account_id")}
    if (observation.get("error") or authority.get("status") != "available"
            or authority.get("logical_account") != fact["account"]
            or authority.get("broker_account_id") != ref.get("external_account_id")
            or authority.get("broker_id") != ref.get("broker_id")
            or authority.get("trd_env") != ref.get("environment") or authority.get("market") != market):
        reasons.add("capacity_authority_unavailable")
    pooled_cash = fact["contract_key"]["option_type"] == "put"
    markets = {"us", "hk"} if pooled_cash else {market}
    for required_market in markets:
        for asset in (("stock", "option") if check_account_capacity else ("option",)):
            reasons.update(position_snapshot_scope_errors(snapshot, account_label=fact["account"],
                environment=str(ref.get("environment") or ""), market=required_market, asset_type=asset,
                external_account_id=ref.get("external_account_id"),
                broker_id=ref.get("broker_id"),
                now_utc=datetime.fromtimestamp(now_ms / 1000, timezone.utc), max_age_seconds=60))
    if reasons:
        return {"status": "unavailable", "reason_codes": sorted(reasons), "evidence_complete": False}

    cash_usable = False
    if pooled_cash and check_account_capacity:
        try:
            cash_snapshot = evaluate_account_cash_snapshot(
                portfolio, config=config, account=fact["account"],
                evaluated_at=datetime.fromtimestamp(now_ms / 1000, timezone.utc),
            )
            from src.application.portfolio_context_service import withdrawal_reserve_is_usable

            cash_usable = (cash_snapshot_is_usable({"cash_snapshot": cash_snapshot})
                           and withdrawal_reserve_is_usable(portfolio))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            # Preserve reconciliation/reservation failures ahead of cash errors.
            cash_usable = None
    return risk_capacity.evaluate_booked_option_capacity(
        fact=fact, facts=facts, snapshot=snapshot, wheel_read_model=wheel_read_model,
        cash_usable=cash_usable, cash_by_currency=portfolio.get("cash_by_currency"),
        convert_currency=capacity_currency_converter(portfolio.get("exchange_rates") or {}),
        fx_status=portfolio.get("exchange_rate_status"),
        consumed_reservation=consumed_reservation, check_account_capacity=check_account_capacity,
        _booked_positions=_booked_positions,
    )


def record_trade_attribution_conflicts(
    repo: Any, *, account: str, market: str, config: Mapping[str, Any],
    execution_key: str, expected_input_hash: str, combo_evidence: Mapping[str, Any] | None = None,
    capacity_observation: Mapping[str, Any] | None = None,
    wheel_scan_evidence: Mapping[str, Any] | None = None,
    combo_mode: str = "off", stop_event: Any = None,
) -> list[str]:
    """Revalidate and record all affected conflicts in one ledger transaction.

    The application supplies authorized, frozen external observations. Ledger
    facts, member selection, idempotent writes and final expiry/cancellation
    checks stay under this owner; callers never receive a connection callback.
    """
    def record_conflicts(active: Any, conn: Any) -> list[str]:
        fresh = read_trade_attribution_snapshot(active, account=account, market=market, conn=conn)
        check = build_trade_attribution_view(fresh, config=config, account=account, market=market,
            now_ms=int(time.time() * 1000), combo_evidence=combo_evidence, capacity_observation=capacity_observation,
            wheel_scan_evidence=wheel_scan_evidence, combo_mode=combo_mode)
        fact = next(row for row in check["rows"] if row["execution_key"] == execution_key)
        if (fact["input_hash"] != expected_input_hash or fact["status"] != "conflict"
                or not fact["rules_enabled"] or "unresolved_attribution_conflict" in fact["reason_codes"]):
            raise ValueError("conflict evidence changed")
        ids = list(fact["candidate_ids"])
        if fact["wheel_branch_id"]:
            ids.append("wheel:" + fact["wheel_branch_id"])
        if fact["strategy_group_id"]:
            ids.append("combo:" + fact["strategy_group_id"])
        claimed_branches = {allocation["wheel_branch_id"] for allocation in fact.get("wheel_call_allocations") or []}
        if fact["wheel_branch_id"]:
            claimed_branches.add(fact["wheel_branch_id"])
        affected_branches = (claimed_branches if "late_capacity_conflict" in fact["reason_codes"] else
            {item["wheel_branch_id"] for item in fact["candidates"] if item["strategy"] == "wheel"} | claimed_branches)
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("attribution conflict recording cancelled")
        events = [record_trade_attribution_conflict(active, account=account, execution_key=fact["execution_key"],
            branch=branch, candidate_ids=ids, input_hash=fact["input_hash"], now_ms=int(time.time() * 1000), conn=conn,
            execution_keys=trade_attribution_conflict_execution_keys(check["rows"], branch["wheel_branch_id"], fact,
                account_facts=trade_attribution_facts_from_events(fresh["trade_events"], account=account)),
            diagnostic={"reason_codes": fact["reason_codes"], "evaluated_at_ms": fact["evaluated_at_ms"],
                "candidate_reason_codes": {item["candidate_id"]: item["reason_codes"]
                    for item in fact["candidates"]}, "capacity_evidence": fact["capacity_evidence"]})
            for branch in check["wheel_model"]["wheel_branches"] if branch["wheel_branch_id"] in affected_branches]
        # Validate the source snapshot again, excluding our provisional
        # conflict events; cancellation/expiry rolls back the whole write.
        final_view = build_trade_attribution_view(fresh, config=config, account=account, market=market,
            now_ms=int(time.time() * 1000), combo_evidence=combo_evidence,
            capacity_observation=capacity_observation, wheel_scan_evidence=wheel_scan_evidence, combo_mode=combo_mode)
        final_fact = next(row for row in final_view["rows"] if row["execution_key"] == fact["execution_key"])
        if final_fact["input_hash"] != fact["input_hash"] or final_fact["status"] != "conflict":
            raise ValueError("conflict evidence changed before commit")
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("attribution conflict recording cancelled")
        return events

    return with_sqlite_repo_transaction(repo, record_conflicts)
