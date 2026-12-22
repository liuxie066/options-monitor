from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

import pytest

from domain.domain.assigned_stock import assigned_stock_lot_id_for_event, project_assigned_stock_lifecycle
from domain.domain.ledger import project_trade_events
from domain.domain.ledger.events import lot_id_for_open_event
from domain.domain.wheel.projection import (
    effective_wheel_events,
    lot_strategy_metadata_from_trade_events,
)
from domain.domain.wheel.events import build_wheel_event, wheel_event_payload_hash
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.strategy_membership import POSITION_LOT_STRATEGY_PATCH_FIELDS
from src.application.ledger.api import preview_trade_event_repair
from src.application.ledger.combo_membership import resolve_combo_group_membership
from src.application.ledger.event_codec import encode_trade_event_for_storage
from src.application.ledger.position_projection_runtime import (
    run_position_projection_forced_full,
    run_position_projection_fast_if_safe,
)
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer_decision import _event_position_lot_id
from src.application.positions.inspection import _event_record_refs
from tests.test_position_projection_runtime import _event


@pytest.mark.parametrize("explicit", [None, "lot_open", "historical-lot"])
def test_identity_survives_storage_receipts_metadata_partial_close_and_replay(tmp_path, explicit):
    expected = explicit or "lot_open"
    opening = _event("open", "open", 1000, lot_id=explicit, contracts=2,
                     raw_payload={"strategy": "wheel", "strategy_group_id": "group"})
    before = encode_trade_event_for_storage(opening).event_json
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    run_position_projection_forced_full(repo, [opening], seed_checkpoint=True)
    repo.set_position_projection_checkpoint_mode("enabled")
    stored = repo.list_trade_events()[0]
    assert stored["lot_id"] == explicit
    assert lot_id_for_open_event(stored) == _event_position_lot_id(opening) == expected
    assert _event_record_refs(stored) >= {"open", expected}
    assert set(lot_strategy_metadata_from_trade_events([stored])) == {expected}
    membership = resolve_combo_group_membership(
        group_id="group", account="lx", trade_events=[stored],
        projected_position_lots=repo.list_position_lots(),
    )
    assert membership.global_historical_lot_ids == (expected,)
    close = _event("close", "close", 2000, target_lot_id=expected)
    advanced = run_position_projection_fast_if_safe(repo, [close])
    assert advanced.mode_used == "fast_tail"
    lots = repo.list_position_lots()
    assert lots[0]["record_id"] == expected
    assert lots[0]["fields"]["contracts_open"] == 1
    retry = run_position_projection_fast_if_safe(repo, [opening, close])
    assert retry.mode_used == "unchanged"
    assert len(repo.list_trade_events()) == 2
    with repo._connect() as conn:
        actual = conn.execute("SELECT event_json FROM trade_events WHERE event_id='open'").fetchone()[0]
    assert actual == before
    full = project_trade_events([opening, close])
    assert not full.diagnostics
    assert full.lots[0].lot_id == expected
    assert full.lots[0].contracts_open == 1
    # Repair must see the exact downstream target, including historical custom IDs.
    with pytest.raises(ValueError, match="downstream"):
        preview_trade_event_repair(repo, event_id="open", overrides={"strike": 110}, reason="test")


@pytest.mark.parametrize("alias", ["record_id", "lot_record_id", "lot_id"])
def test_conflicting_alias_is_rejected_by_storage_projection_and_metadata(tmp_path, alias):
    opening = _event("open", "open", 1000, lot_id="historical-lot",
                     raw_payload={alias: "other-lot", "strategy": "wheel"})
    projected = project_trade_events([opening])
    assert not projected.lots
    assert "lot_identity_conflict" in {item.code for item in projected.diagnostics}
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    with pytest.raises(ValueError, match="lot_identity_conflict"):
        repo.upsert_trade_event(opening)
    assert repo.list_trade_events() == []
    with pytest.raises(ValueError, match="lot_identity_conflict"):
        lot_strategy_metadata_from_trade_events([opening.to_dict()])
    with pytest.raises(ValueError, match="lot_identity_conflict"):
        resolve_combo_group_membership(group_id="group", account="lx",
            trade_events=[opening.to_dict()], projected_position_lots=[])


@pytest.mark.parametrize("explicit", [None, "lot_open", "historical-lot"])
@pytest.mark.parametrize("fault", [None, "other_account", "duplicate", "alias"])
def test_wheel_proof_uses_unique_canonical_opening_in_same_account(explicit, fault):
    execution = {"external_id_namespace": "futu.deal", "external_execution_id": "fill",
                 "broker_account_ref": {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}}
    opening = _event("open", "open", 1000, lot_id=explicit,
                     account="sy" if fault == "other_account" else "lx",
                     raw_payload={"execution_input": execution})
    expected = explicit or "lot_open"
    before = dict.fromkeys(POSITION_LOT_STRATEGY_PATCH_FIELDS)
    after = {**before, "strategy": "sell_put"}
    decision = {"schema_version": "attribution_decision.v1", "account": "lx", "manual": True,
        "request_id": "request", "actor": "operator", "input_hash": "hash", "policy_version": "test",
        "branch_generations": {"stock": "generation"}, "conflict_event_ids": ["conflict"],
        "members": [{"execution_key": execution_identity_from_input(execution), "open_event_id": "open",
            "lot_id": expected, "proof_event_id": "proof", "before": before, "after": after}]}
    proof = _event("proof", "adjust", 3000, target_lot_id=expected, contracts=0, price=0,
        raw_payload={"patch": after, "actor": "operator",
                     "attribution_decision": decision, "adjust_target_source_event_id": "open",
                     "attribution_policy_version": "test",
                     "attribution_request_id": "request", "attribution_origin": "manual",
                     "attribution_action": "ordinary"})
    proof = replace(proof, source="trade_attribution")
    common = dict(account="lx", lot_id="stock", occurred_at_ms=2000, recorded_at_ms=2000)
    conflict = build_wheel_event(event_id="conflict", event_type="wheel_attribution_conflict", **common,
        payload={"actor": "intake", "request_id": "request", "branch_generation_hash": "generation",
                 "input_hash": "hash", "execution_keys": [execution_identity_from_input(execution)]})
    resolution = build_wheel_event(event_id="resolved", event_type="wheel_attribution_conflict_resolved",
        **{**common, "occurred_at_ms": 4000, "recorded_at_ms": 4000},
        payload={"actor": "operator", "request_id": "request", "branch_generation_hash": "generation",
                 "input_hash": "hash", "conflict_event_id": "conflict", "resolution_evidence_event_id": "proof"})
    rows = [opening.to_dict(), proof.to_dict()]
    if fault == "duplicate":
        rows.append(replace(opening, event_id="other-open", lot_id=expected).to_dict())
    elif fault == "alias":
        rows[0]["raw_payload"]["record_id"] = "wrong"
    else:
        rows.append(opening.to_dict())  # Replay of identical input is harmless.
    _, issues = effective_wheel_events([conflict, resolution], trade_events=rows,
        known_trade_event_ids={"open", "proof"}, as_of_ms=5000)
    assert ("strategy_attribution_conflict" in issues.get(("lx", "stock"), set())) == bool(fault)


def test_assigned_stock_identity_requires_source_and_retains_existing_format():
    assert assigned_stock_lot_id_for_event("assignment") == "assigned-stock-assignment"
    with pytest.raises(ValueError, match="source event_id"):
        assigned_stock_lot_id_for_event("")
    result = project_assigned_stock_lifecycle(
        [{"event_type": "assignment", "position_effect": "close", "account": "lx",
          "raw_payload": {"close_type": "assignment"}}],
        assignment_option_rows=[], option_open_lots=[], assigned_stock_events=[],
        account_norm="lx", broker_norm=None, month=None,
    )
    assert result["assigned_stock_lots"] == []
    assert result["assigned_stock_review_rows"][0]["details"]["reason"] == "event_id_required"


def test_metadata_readers_reject_duplicate_lots_across_accounts():
    opening = _event("open", "open", 1000, lot_id="shared",
                     raw_payload={"strategy": "wheel", "strategy_group_id": "group"})
    other = _event("other", "open", 2000, lot_id="shared", account="sy")
    rows = [opening.to_dict(), other.to_dict()]
    with pytest.raises(ValueError, match="duplicate_lot_id"):
        lot_strategy_metadata_from_trade_events(rows)
    with pytest.raises(ValueError, match="duplicate_lot_id"):
        resolve_combo_group_membership(group_id="group", account="lx",
            trade_events=rows, projected_position_lots=[])


def test_strategy_replay_keeps_opening_ids_by_row(monkeypatch):
    from domain.domain.wheel import projection

    opening = _event("open", "open", 1000, lot_id="first",
                     raw_payload={"strategy": "wheel", "strategy_group_id": "group"})
    rows = [opening.to_dict(), replace(opening, lot_id="second").to_dict(),
            {**replace(opening, lot_id="legacy").to_dict(), "event_type": " OPEN "}]
    resolve = projection.lot_id_for_open_event
    resolved = []

    def count(row):
        resolved.append(row["lot_id"])
        return resolve(row)

    monkeypatch.setattr(projection, "lot_id_for_open_event", count)
    assert set(lot_strategy_metadata_from_trade_events(rows)) == {"first", "second", "legacy"}
    assert resolved == ["first", "second", "legacy"]


def test_history_does_not_invent_lot_ids_from_arbitrary_references():
    assert _event_record_refs({"event_id": "adjust", "event_type": "adjust",
                              "raw_payload": {"record_id": "historical"}}) == {"adjust", "historical"}


def _wheel_resolution_case(*, members=2, covered=None):
    """A complete in-memory decision; the conflict may name only some members."""
    openings = []
    decision_members = []
    for index in range(members):
        execution = {
            "external_id_namespace": "futu.deal", "external_execution_id": f"fill-{index}",
            "broker_account_ref": {
                "broker_id": "futu", "external_account_id": "1001", "environment": "REAL",
            },
        }
        opening = _event(f"open-{index}", "open", 1000,
                         raw_payload={"execution_input": execution}).to_dict()
        openings.append(opening)
        before = dict.fromkeys(POSITION_LOT_STRATEGY_PATCH_FIELDS)
        decision_members.append({
            "execution_key": execution_identity_from_input(execution),
            "open_event_id": opening["event_id"], "lot_id": f"lot_open-{index}",
            "proof_event_id": f"proof-{index}", "before": before,
            "after": {**before, "strategy": "sell_put"},
        })
    decision = {
        "schema_version": "attribution_decision.v1", "account": "lx", "manual": True,
        "request_id": "request", "actor": "operator", "input_hash": "hash", "policy_version": "test",
        "branch_generations": {"stock": "generation"}, "conflict_event_ids": ["conflict"],
        "members": decision_members,
    }
    proofs = [replace(_event(
        member["proof_event_id"], "adjust", 3000, target_lot_id=member["lot_id"], contracts=0, price=0,
        raw_payload={
            "patch": deepcopy(member["after"]), "actor": "operator",
            "attribution_decision": deepcopy(decision),
            "adjust_target_source_event_id": member["open_event_id"], "attribution_policy_version": "test",
            "attribution_request_id": "request", "attribution_origin": "manual",
            "attribution_action": "ordinary", "attribution_candidate_ids": ["candidate", "extra"],
        },
    ), source="trade_attribution").to_dict() for member in decision_members]
    selected = decision_members[:members if covered is None else covered]
    common = {"account": "lx", "lot_id": "stock", "occurred_at_ms": 2000, "recorded_at_ms": 2000}
    conflict = build_wheel_event(
        event_id="conflict", event_type="wheel_attribution_conflict", **common,
        payload={"actor": "intake", "request_id": "intake-request", "branch_generation_hash": "generation",
                 "input_hash": "hash", "candidate_ids": ["candidate"],
                 "execution_keys": [member["execution_key"] for member in selected]},
    )
    resolution = build_wheel_event(
        event_id="resolved", event_type="wheel_attribution_conflict_resolved",
        **{**common, "occurred_at_ms": 4000, "recorded_at_ms": 4000},
        payload={"actor": "operator", "request_id": "request", "branch_generation_hash": "generation",
                 "input_hash": "hash", "conflict_event_id": "conflict",
                 "resolution_evidence_event_id": "proof-0",
                 "resolution_evidence_event_ids": [member["proof_event_id"] for member in selected]},
    )
    return [conflict, resolution], [*openings, *proofs]


def _assert_wheel_resolution(wheel, rows, *, resolved):
    """Pin the complete public result and its owner boolean, without replacing replay."""
    from domain.domain.wheel.projection import _conflict_resolution_has_proof

    for event in wheel:
        event["payload_hash"] = wheel_event_payload_hash(event)
    original = deepcopy((wheel, rows))
    statuses = {}
    result = effective_wheel_events(
        wheel, trade_events=rows, known_trade_event_ids={row["event_id"] for row in rows},
        conflict_statuses=statuses,
    )
    assert result == (wheel, {} if resolved else {("lx", "stock"): {
        "strategy_attribution_conflict", "invalid_attribution_conflict_resolution",
    }})
    assert statuses == {"conflict": {
        "resolved": resolved, "invalid_resolution_event_ids": [] if resolved else ["resolved"],
        "execution_keys": wheel[0]["payload"]["execution_keys"],
    }}
    assert (wheel, rows) == original
    # Direct coverage additionally freezes the owner's actual bool return type.
    assert _conflict_resolution_has_proof(wheel[1], wheel[0], rows) is resolved


@pytest.mark.parametrize("source", ["trade_attribution", "wheel_linkage", "post_trade_combo_reconciliation"])
@pytest.mark.parametrize("proof_time", [2000, 3000, 4000])
def test_wheel_resolution_accepts_source_whitelist_and_inclusive_times(source, proof_time):
    wheel, rows = _wheel_resolution_case()
    for proof in rows[2:]:
        proof.update(source=source, event_time_ms=proof_time)
    # Supersets of candidates are valid; identical replays and input order are harmless.
    _assert_wheel_resolution(wheel, [*reversed(rows), deepcopy(rows[0]), deepcopy(rows[2])], resolved=True)


@pytest.mark.parametrize("fault", [
    "missing_proof", "event_type", "source", "origin", "actor", "request", "candidate",
    "too_early", "too_late", "proof_account", "target", "missing_opening", "opening_account",
    "duplicate_lot", "alias", "event_id_collision", "no_manifest", "different_manifests",
    "manifest_conflict", "manifest_request", "manifest_actor", "manifest_input", "manifest_generation",
    "missing_execution", "extra_execution", "duplicate_execution", "missing_evidence", "extra_evidence",
    "member_proof_id", "unaccepted_proof", "prior_relationship", "physical_account", "proof_times",
])
def test_wheel_resolution_rejects_incomplete_or_inconsistent_proofs(fault):
    wheel, rows = _wheel_resolution_case()
    opening, other_opening, proof, other_proof = rows
    raw = proof["raw_payload"]
    decision = raw["attribution_decision"]
    if fault == "missing_proof":
        rows.remove(other_proof)
    elif fault == "event_type":
        proof["event_type"] = "close"
    elif fault == "source":
        proof["source"] = "manual"
    elif fault == "origin":
        raw["attribution_origin"] = "rule"
    elif fault == "actor":
        raw["actor"] = ""
    elif fault == "request":
        raw["attribution_request_id"] = ""
    elif fault == "candidate":
        raw["attribution_candidate_ids"] = ["extra"]
    elif fault in {"too_early", "too_late"}:
        proof["event_time_ms"] = 1999 if fault == "too_early" else 4001
    elif fault == "proof_account":
        proof["contract_key"]["account"] = "sy"
    elif fault == "target":
        proof["target_lot_id"] = "unknown"
    elif fault == "missing_opening":
        rows.remove(opening)
    elif fault == "opening_account":
        opening["contract_key"]["account"] = "sy"
    elif fault == "duplicate_lot":
        rows.append({**deepcopy(opening), "event_id": "duplicate", "lot_id": "lot_open-0"})
    elif fault == "alias":
        opening["raw_payload"]["record_id"] = "different"
    elif fault == "event_id_collision":
        rows.append({**deepcopy(proof), "price": 1})
    elif fault == "no_manifest":
        del raw["attribution_decision"]
    elif fault == "different_manifests":
        other_proof["raw_payload"]["attribution_decision"]["policy_version"] = "other"
    elif fault.startswith("manifest_"):
        field = {"manifest_conflict": "conflict_event_ids", "manifest_request": "request_id",
                 "manifest_actor": "actor", "manifest_input": "input_hash",
                 "manifest_generation": "branch_generations"}[fault]
        decision[field] = {"stock": "wrong"} if field == "branch_generations" else (
            ["other-conflict"] if field == "conflict_event_ids" else "wrong")
    elif fault == "missing_execution":
        wheel[0]["payload"]["execution_keys"] = wheel[0]["payload"]["execution_keys"][:1]
    elif fault == "extra_execution":
        wheel[0]["payload"]["execution_keys"].append("extra-execution")
    elif fault == "duplicate_execution":
        other_opening["raw_payload"]["execution_input"] = deepcopy(opening["raw_payload"]["execution_input"])
    elif fault == "missing_evidence":
        wheel[1]["payload"]["resolution_evidence_event_ids"] = ["proof-0"]
    elif fault == "extra_evidence":
        wheel[1]["payload"]["resolution_evidence_event_ids"].append("unknown")
    elif fault == "member_proof_id":
        # Keep both manifests equal, so this reaches the selected-proof set check.
        for item in (proof, other_proof):
            item["raw_payload"]["attribution_decision"]["members"][0]["proof_event_id"] = "wrong"
    elif fault == "unaccepted_proof":
        other_proof["contracts"] = 1
    elif fault == "prior_relationship":
        opening["raw_payload"]["strategy"] = "covered_call"
    elif fault == "physical_account":
        other_opening["raw_payload"]["execution_input"]["broker_account_ref"]["external_account_id"] = "2002"
        key = execution_identity_from_input(other_opening["raw_payload"]["execution_input"])
        wheel[0]["payload"]["execution_keys"][1] = key
        for item in (proof, other_proof):
            item["raw_payload"]["attribution_decision"]["members"][1]["execution_key"] = key
    elif fault == "proof_times":
        other_proof["event_time_ms"] = 3001
    else:
        raise AssertionError(fault)
    _assert_wheel_resolution(wheel, rows, resolved=False)


@pytest.mark.parametrize("evidence_list", [False, True])
@pytest.mark.parametrize("candidates", [[], ["candidate"], ["candidate", "extra"]])
def test_wheel_resolution_single_proof_fallback_and_candidate_subset(evidence_list, candidates):
    wheel, rows = _wheel_resolution_case(members=1)
    if not evidence_list:
        del wheel[1]["payload"]["resolution_evidence_event_ids"]
    wheel[0]["payload"]["candidate_ids"] = candidates
    _assert_wheel_resolution(wheel, rows, resolved=True)


@pytest.mark.parametrize("fault", [None, "missing", "invalid", "voided", "current_changed", "matching_without_proof"])
def test_wheel_resolution_requires_the_whole_decision_beyond_selected_execution(fault):
    wheel, rows = _wheel_resolution_case(covered=1)
    # Only proof-0 is evidence for this conflict, but proof-1 must also replay.
    if fault == "missing":
        rows.pop()
    elif fault == "invalid":
        rows[-1]["raw_payload"]["patch"]["strategy"] = "covered_call"
    elif fault == "voided":
        rows.append(_event("void", "void", 4500, target_event_id="proof-1").to_dict())
    elif fault == "current_changed":
        rows.append(_event("later", "adjust", 4500, target_lot_id="lot_open-1", contracts=0, price=0,
                           raw_payload={"patch": {"strategy": "covered_call"}}).to_dict())
    elif fault == "matching_without_proof":
        rows.pop()
        # Matching final labels cannot substitute for acceptance of the missing proof.
        rows.append(_event("later", "adjust", 4500, target_lot_id="lot_open-1", contracts=0, price=0,
                           raw_payload={"patch": {"strategy": "sell_put"}}).to_dict())
    _assert_wheel_resolution(wheel, rows, resolved=fault is None)


@pytest.mark.parametrize("field,value", [
    ("strategy", "covered_call"), ("leg_role", "other"), ("strategy_group_id", "other"),
    ("source_stock_lot_id", "other"), ("source_wheel_branch_id", "other"),
    ("wheel_call_allocations", []), ("strategy_snapshot", {"note": "changed"}),
])
def test_wheel_resolution_compares_every_after_field_to_current_metadata(field, value):
    wheel, rows = _wheel_resolution_case()
    rows.append(_event("later", "adjust", 4500, target_lot_id="lot_open-1", contracts=0, price=0,
                       raw_payload={"patch": {field: value}}).to_dict())
    _assert_wheel_resolution(wheel, rows, resolved=False)


@pytest.mark.parametrize("fault", ["type", "value", "key", "attribute"])
def test_wheel_resolution_contains_proof_validation_exceptions(fault):
    wheel, rows = _wheel_resolution_case()
    proof = rows[2]
    if fault == "type":
        proof["event_time_ms"] = [3000]
    elif fault == "value":
        proof["event_time_ms"] = "not-a-time"
    elif fault == "key":
        del proof["raw_payload"]["attribution_decision"]["request_id"]
    elif fault == "attribute":
        proof["raw_payload"] = ["not-a-mapping"]
    # No as_of filter here: these exceptions occur inside the proof owner.
    _assert_wheel_resolution(wheel, rows, resolved=False)


def test_wheel_resolution_preserves_public_prefilter_and_active_event_exception_boundaries():
    from domain.domain.wheel.projection import _conflict_resolution_has_proof

    wheel, rows = _wheel_resolution_case()
    rows[2]["event_time_ms"] = "not-a-time"
    assert _conflict_resolution_has_proof(wheel[1], wheel[0], rows) is False
    with pytest.raises(ValueError, match="invalid literal"):
        effective_wheel_events(wheel, trade_events=rows, known_trade_event_ids={"proof-0"}, as_of_ms=5000)
    # Active-event preparation is outside the owner's exception handler.
    with pytest.raises(AttributeError, match="get"):
        effective_wheel_events(wheel, trade_events=[None], known_trade_event_ids={"proof-0"})
    with pytest.raises(AttributeError, match="get"):
        _conflict_resolution_has_proof(wheel[1], wheel[0], [None])


@pytest.mark.parametrize("guard", [
    "none", "event_id_collision", "opening_identity", "source", "manifest", "proof_order",
])
def test_wheel_resolution_validation_order_precedes_uncaught_time_overflow(guard):
    wheel, rows = _wheel_resolution_case()
    rows[3]["event_time_ms"] = float("inf")
    if guard == "event_id_collision":
        rows.append({**deepcopy(rows[0]), "price": 2})
    elif guard == "opening_identity":
        rows[0]["raw_payload"]["record_id"] = "different"
    elif guard in {"source", "proof_order"}:
        rows[2]["source"] = "untrusted"
    elif guard == "manifest":
        rows[2]["raw_payload"]["attribution_decision"]["request_id"] = "wrong"
    if guard == "proof_order":
        wheel[1]["payload"]["resolution_evidence_event_ids"].reverse()
        wheel[1]["payload_hash"] = wheel_event_payload_hash(wheel[1])
    if guard in {"none", "proof_order"}:
        with pytest.raises(OverflowError, match="infinity"):
            effective_wheel_events(wheel, trade_events=rows, known_trade_event_ids={"proof-0"})
    else:
        _assert_wheel_resolution(wheel, rows, resolved=False)


@pytest.mark.parametrize("guard", [None, "execution_coverage", "manifest_proof_set"])
def test_wheel_resolution_checks_coverage_before_full_replay(guard):
    wheel, rows = _wheel_resolution_case()
    # An unrelated future event is inspected only by full replay when no cutoff is supplied.
    rows.append(_event("unrelated", "close", 5000).to_dict())
    rows[-1]["event_time_ms"] = float("inf")
    if guard == "execution_coverage":
        wheel[0]["payload"]["execution_keys"].append("extra")
    elif guard == "manifest_proof_set":
        for proof in rows[2:4]:
            proof["raw_payload"]["attribution_decision"]["members"][1]["proof_event_id"] = "wrong"
    if guard:
        _assert_wheel_resolution(wheel, rows, resolved=False)
    else:
        with pytest.raises(OverflowError, match="infinity"):
            effective_wheel_events(wheel, trade_events=rows, known_trade_event_ids={"proof-0"})


@pytest.mark.parametrize("later_event", ["void", "metadata"])
@pytest.mark.parametrize("as_of_ms", [1999, 2000, 3999, 4000, 4499, 4500])
def test_wheel_resolution_public_history_cutoff_and_later_invalidation(later_event, as_of_ms):
    wheel, rows = _wheel_resolution_case()
    if later_event == "void":
        rows.append(_event("later", "void", 4500, target_event_id="proof-1").to_dict())
    else:
        rows.append(_event("later", "adjust", 4500, target_lot_id="lot_open-1", contracts=0, price=0,
                           raw_payload={"patch": {"strategy": "covered_call"}}).to_dict())
    statuses = {}
    actual = effective_wheel_events(wheel, trade_events=rows, known_trade_event_ids={"proof-0", "proof-1"},
                                    conflict_statuses=statuses, as_of_ms=as_of_ms)
    if as_of_ms < 2000:
        assert actual == ([], {})
        assert statuses == {}
        return
    resolved = 4000 <= as_of_ms < 4500
    invalid = as_of_ms >= 4500
    reasons = set() if resolved else {"strategy_attribution_conflict"}
    if invalid:
        reasons.add("invalid_attribution_conflict_resolution")
    assert actual == (wheel if as_of_ms >= 4000 else wheel[:1], {("lx", "stock"): reasons} if reasons else {})
    assert statuses == {"conflict": {
        "resolved": resolved, "invalid_resolution_event_ids": ["resolved"] if invalid else [],
        "execution_keys": wheel[0]["payload"]["execution_keys"],
    }}
