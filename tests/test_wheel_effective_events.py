"""Characterize the frozen effective-event reader through the public Wheel facade.

All facts are synthetic and in memory. Expected rows are complete canonical event
dicts, not just IDs; error maps and caller-owned status/cache effects are checked
separately so a stage extraction cannot silently change their meaning.
"""

from collections import defaultdict
from copy import deepcopy

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.strategy_membership import POSITION_LOT_STRATEGY_PATCH_FIELDS
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.wheel import (
    build_legacy_wheel_event,
    build_wheel_event,
    effective_wheel_events,
)
import domain.domain.wheel.projection as owner


def _event(event_id="event", *, account="lx", branch="branch", at=2000,
           recorded=5000, kind="wheel_branch_created", payload=None):
    return build_wheel_event(
        event_id=event_id, account=account, wheel_branch_id=branch, lot_id=None,
        event_type=kind, occurred_at_ms=at, recorded_at_ms=recorded,
        payload={"direction": "put"} if payload is None else payload,
    )


def _conflict(event_id="conflict", **kwargs):
    return _event(event_id, kind="wheel_attribution_conflict", payload={
        "actor": "intake", "request_id": "intake-request",
        "branch_generation_hash": "generation", "input_hash": "input",
        "execution_keys": ["execution-z", "execution-a"],
        "candidate_ids": ["candidate-b", "candidate-a"],
    }, **kwargs)


def _resolution(event_id="resolution", *, target="conflict", proof="proof-0", **kwargs):
    return _event(event_id, kind="wheel_attribution_conflict_resolved", payload={
        "actor": "operator", "request_id": "request",
        "branch_generation_hash": "generation", "input_hash": "input",
        "conflict_event_id": target, "resolution_evidence_event_id": proof,
    }, **kwargs)


def _proof_history(member_count=1):
    """Construct the same durable manifest shape as the attribution writer.

    Use real TradeEvent/ContractKey values and the real proof validator, without
    invoking a writer, repository, broker, clock or capacity adapter.
    """
    key = ContractKey.from_values(broker="futu", account="lx", underlying_symbol="NVDA",
                                  option_type="put", strike=100, expiration_ymd="2026-08-21")
    openings = []
    members = []
    for index in range(member_count):
        execution = {
            "broker_account_ref": {"broker_id": "futu", "external_account_id": "fixture-account",
                                   "environment": "SIMULATE"},
            "external_id_namespace": "futu.deal", "external_execution_id": f"fill-{index}",
        }
        opening = TradeEvent(
            event_id=f"open-{index}", event_type="open", event_time_ms=1000,
            contract_key=key, contracts=1, price=2, currency="USD", multiplier=100,
            source="test", lot_id=f"lot-{index}",
            raw_payload={"side": "sell", "execution_input": execution},
        ).to_dict()
        openings.append(opening)
        before = dict.fromkeys(POSITION_LOT_STRATEGY_PATCH_FIELDS)
        members.append({
            "execution_key": execution_identity_from_input(execution),
            "open_event_id": opening["event_id"], "lot_id": f"lot-{index}",
            "proof_event_id": f"proof-{index}", "before": before,
            "after": {**before, "strategy": "sell_put"},
        })
    decision = {
        "schema_version": "attribution_decision.v1", "account": "lx", "manual": True,
        "actor": "operator", "request_id": "request", "input_hash": "input",
        "policy_version": "test", "branch_generations": {"branch": "generation"},
        "conflict_event_ids": ["conflict"], "members": members,
    }
    proofs = [TradeEvent(
        event_id=member["proof_event_id"], event_type="adjust", event_time_ms=3000,
        contract_key=key, contracts=0, price=0, currency="USD", multiplier=100,
        source="trade_attribution", target_lot_id=member["lot_id"], raw_payload={
            "patch": member["after"], "actor": "operator", "attribution_request_id": "request",
            "attribution_origin": "manual", "attribution_policy_version": "test",
            "adjust_target_source_event_id": member["open_event_id"],
            "attribution_candidate_ids": ["candidate-a", "candidate-b"],
            "attribution_decision": decision,
        },
    ).to_dict() for member in members]
    conflict = _conflict()
    # Deliberately preserve non-sorted execution identity order in status output.
    conflict = _event("conflict", kind=conflict["event_type"], payload={
        **conflict["payload"], "execution_keys": [member["execution_key"] for member in reversed(members)],
    })
    resolution = _resolution(at=4000)
    if member_count > 1:
        resolution = _event("resolution", at=4000, kind=resolution["event_type"], payload={
            **resolution["payload"], "resolution_evidence_event_ids": [row["event_id"] for row in reversed(proofs)],
        })
    return conflict, resolution, [*openings, *proofs]


def test_empty_input_preserves_caller_statuses_and_default_set_map():
    statuses = {"unrelated": {"resolved": True}}
    memo = {}
    events, invalid = effective_wheel_events([], conflict_statuses=statuses, _normalization_memo=memo)
    assert (events, invalid) == ([], {})
    assert isinstance(invalid, defaultdict)
    assert invalid.default_factory is set
    assert statuses == {"unrelated": {"resolved": True}}
    assert memo == {}


def test_normalization_legacy_fallback_and_complete_current_rows_do_not_mutate_inputs():
    legacy = build_legacy_wheel_event(
        event_id="legacy", account="lx", lot_id="stock", event_type="wheel_manual_ended",
        occurred_at_ms=1000, recorded_at_ms=6000, payload={"reason": "fixture"},
    )
    unversioned = {key: value for key, value in legacy.items()
                   if key not in {"event_schema_version", "wheel_branch_id"}}
    current = _event("current")
    raw = {**current, "event_id": " current ", "account": " lx ",
           "wheel_branch_id": " branch ", "occurred_at_ms": "2000", "extra": "discarded"}
    rows = [raw, unversioned, legacy]
    original = deepcopy(rows)
    assert effective_wheel_events(rows) == ([current, legacy], {})
    assert rows == original


@pytest.mark.parametrize("fault", ["hash", "schema", "payload-type", "payload-not-json", "account-case"])
def test_normalization_errors_are_grouped_even_for_future_events(fault):
    bad = {**_event(at=9000), "wheel_branch_id": " branch "}
    if fault == "hash":
        bad["payload_hash"] = "tampered"
    elif fault == "schema":
        bad["event_schema_version"] = "wheel_event.future"
    elif fault == "payload-type":
        bad["payload"] = []
    elif fault == "payload-not-json":
        bad["payload"] = {"direction": "put", "bad": object()}
    else:
        bad["account"] = " LX "
    good = _event("good")
    assert effective_wheel_events([bad, good, bad], as_of_ms=2000) == (
        [good], {("lx", "branch"): {"invalid_wheel_event"}},
    )


@pytest.mark.parametrize("account,branch,stock,expected", [
    (" LX ", "", " stock ", {("lx", "stock"): {"invalid_wheel_event"}}),
    ("lx", " preferred ", "stock", {("lx", "preferred"): {"invalid_wheel_event"}}),
    ("", "branch", "stock", {}),
    ("lx", "", None, {}),
    ("lx", "   ", "stock", {}),
])
def test_invalid_raw_group_uses_branch_then_stock_and_requires_both_parts(account, branch, stock, expected):
    raw = {"account": account, "wheel_branch_id": branch, "stock_lot_id": stock}
    assert effective_wheel_events([raw]) == ([], expected)


def test_duplicate_uses_earliest_recording_without_reordering_first_seen_ids():
    first = _event("z-first", at=3000, recorded=9000)
    second = _event("a-second", at=1000)
    earliest = {**first, "recorded_at_ms": 4000}
    rows = [first, second, {**first, "recorded_at_ms": 9500}, earliest, dict(earliest)]
    original = deepcopy(rows)
    assert effective_wheel_events(rows) == ([earliest, second], {})
    assert rows == original


@pytest.mark.parametrize("other_account,other_branch", [("sy", "other"), ("lx", "other"), ("lx", "branch")])
@pytest.mark.parametrize("reverse", [False, True])
def test_id_conflict_marks_both_groups_and_retains_first_payload(other_account, other_branch, reverse):
    first = _event("duplicate")
    different = _event("duplicate", account=other_account, branch=other_branch,
                       recorded=1000, payload={"direction": "call"})
    rows = [different, first] if reverse else [first, different]
    # An earlier recording may replace the retained row only for the same hash.
    retained = {**rows[0], "recorded_at_ms": 2}
    rows.append(retained)
    expected = {("lx", "branch"): {"wheel_event_id_conflict"},
                (other_account, other_branch): {"wheel_event_id_conflict"}}
    assert effective_wheel_events(rows) == ([retained], expected)


def test_as_of_is_inclusive_uses_occurrence_and_excludes_future_conflicts_and_voids():
    present = _event("present", at=2000, recorded=9000)
    future_collision = _event("present", at=2001, payload={"direction": "call"})
    future_void = _event("future-void", at=2001, kind="wheel_event_voided",
                         payload={"target_wheel_event_id": "present"})
    earlier = _event("earlier", at=1999)
    assert effective_wheel_events([present, future_collision, future_void, earlier], as_of_ms=2000) == (
        [present, earlier], {},
    )
    assert effective_wheel_events([present, future_collision, future_void, earlier]) == (
        [future_void, earlier], {("lx", "branch"): {"wheel_event_id_conflict"}},
    )


def test_void_can_precede_target_in_input_and_time_and_multiple_voids_remain_in_order():
    target = _event("target", at=3000)
    void = _event("void", at=1000, kind="wheel_event_voided", payload={"target_wheel_event_id": " target "})
    another = _event("another-void", kind="wheel_event_voided", payload={"target_wheel_event_id": "target"})
    other = _event("other")
    rows = [void, other, target, another]
    assert effective_wheel_events(rows) == ([void, other, another], {})
    assert effective_wheel_events(rows, as_of_ms=2000) == (
        [other], {("lx", "branch"): {"wheel_void_target_invalid"}},
    )


@pytest.mark.parametrize("target_kind", ["missing", "self", "void", "conflict", "resolution", "account", "branch"])
def test_invalid_void_is_omitted_and_diagnosed_in_its_own_group(target_kind):
    target = _event("target")
    if target_kind == "void":
        target = _event("target", kind="wheel_event_voided", payload={"target_wheel_event_id": "absent"})
    elif target_kind == "conflict":
        target = _conflict("target")
    elif target_kind == "resolution":
        target = _resolution("target", target="absent")
    elif target_kind == "account":
        target = _event("target", account="sy")
    elif target_kind == "branch":
        target = _event("target", branch="other")
    target_id = "void" if target_kind == "self" else "absent" if target_kind == "missing" else "target"
    void = _event("void", kind="wheel_event_voided", payload={"target_wheel_event_id": target_id})
    expected_rows = [] if target_kind == "void" else [target]
    errors = {"wheel_void_target_invalid"}
    if target_kind == "conflict":
        errors.add("strategy_attribution_conflict")
    elif target_kind == "resolution":
        errors.add("invalid_attribution_conflict_resolution")
    statuses = {}
    assert effective_wheel_events([void, target], conflict_statuses=statuses) == (
        expected_rows, {("lx", "branch"): errors},
    )
    assert statuses == ({"target": {"resolved": False, "invalid_resolution_event_ids": [],
                                    "execution_keys": ["execution-z", "execution-a"]}}
                        if target_kind == "conflict" else {})


def test_unresolved_status_overwrites_current_key_preserves_unrelated_and_sorts_invalid_ids():
    conflict = _conflict()
    bad_z = _resolution("z-invalid", proof="missing")
    bad_a = _resolution("a-invalid", proof="missing")
    other = _conflict("other-conflict", branch="other")
    rows = [bad_z, conflict, bad_a, other]
    statuses = {"conflict": {"stale": True}, "unrelated": {"resolved": True}}
    assert effective_wheel_events(rows, conflict_statuses=statuses) == (rows, {
        ("lx", "branch"): {"strategy_attribution_conflict", "invalid_attribution_conflict_resolution"},
        ("lx", "other"): {"strategy_attribution_conflict"},
    })
    assert statuses == {
        "unrelated": {"resolved": True},
        "conflict": {"resolved": False, "invalid_resolution_event_ids": ["a-invalid", "z-invalid"],
                     "execution_keys": ["execution-z", "execution-a"]},
        "other-conflict": {"resolved": False, "invalid_resolution_event_ids": [],
                           "execution_keys": ["execution-z", "execution-a"]},
    }


@pytest.mark.parametrize("fault", ["missing-target", "account", "branch"])
def test_unmatched_resolution_is_a_current_group_error_not_a_target_invalid_id(fault):
    conflict = _conflict()
    resolution = _resolution(target="absent" if fault == "missing-target" else "conflict",
                             account="sy" if fault == "account" else "lx",
                             branch="other" if fault == "branch" else "branch")
    statuses = {}
    errors = {("lx", "branch"): {"strategy_attribution_conflict"}}
    group = (resolution["account"], resolution["wheel_branch_id"])
    errors.setdefault(group, set()).add("invalid_attribution_conflict_resolution")
    assert effective_wheel_events([resolution, conflict], conflict_statuses=statuses) == (
        [resolution, conflict], errors,
    )
    assert statuses == {"conflict": {"resolved": False, "invalid_resolution_event_ids": [],
                                     "execution_keys": ["execution-z", "execution-a"]}}


@pytest.mark.parametrize("members", [1, 2])
@pytest.mark.parametrize("reverse", [False, True])
def test_complete_real_proof_resolves_without_removing_events_or_reordering_execution_keys(members, reverse):
    conflict, resolution, trades = _proof_history(members)
    rows = [resolution, conflict] if reverse else [conflict, resolution]
    if reverse:
        trades.reverse()
    original = deepcopy((rows, trades))
    statuses = {}
    known = {row["event_id"] for row in trades}
    assert effective_wheel_events(rows, as_of_ms=4000, known_trade_event_ids=known,
                                  trade_events=trades, conflict_statuses=statuses) == (rows, {})
    assert statuses == {"conflict": {"resolved": True, "invalid_resolution_event_ids": [],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}
    assert (rows, trades) == original


@pytest.mark.parametrize("fault", [
    "early-resolution", "known-none", "known-empty", "known-missing", "missing-proof", "future-proof",
    "wrong-source", "automatic", "missing-actor", "missing-candidate", "missing-manifest",
    "request", "generation", "input-hash", "manifest-conflict", "policy", "opening-account",
    "duplicate-opening", "duplicate-trade-id", "void-proof", "later-relationship",
])
def test_incomplete_or_stale_real_proof_keeps_full_rows_and_reports_target_invalid_resolution(fault):
    conflict, resolution, trades = _proof_history()
    known = {row["event_id"] for row in trades}
    proof = trades[-1]
    raw = proof["raw_payload"]
    if fault == "early-resolution":
        resolution = _resolution(at=1999)
    elif fault == "known-none":
        known = None
    elif fault == "known-empty":
        known = set()
    elif fault == "known-missing":
        known.remove("proof-0")
    elif fault == "missing-proof":
        trades.pop()
    elif fault == "future-proof":
        proof["event_time_ms"] = 4001
    elif fault == "wrong-source":
        proof["source"] = "test"
    elif fault == "automatic":
        raw["attribution_origin"] = "rule"
    elif fault == "missing-actor":
        raw.pop("actor")
    elif fault == "missing-candidate":
        raw["attribution_candidate_ids"] = ["candidate-a"]
    elif fault == "missing-manifest":
        raw.pop("attribution_decision")
    elif fault == "request":
        raw["attribution_decision"]["request_id"] = "different"
    elif fault == "generation":
        raw["attribution_decision"]["branch_generations"]["branch"] = "different"
    elif fault == "input-hash":
        raw["attribution_decision"]["input_hash"] = "different"
    elif fault == "manifest-conflict":
        raw["attribution_decision"]["conflict_event_ids"] = []
    elif fault == "policy":
        raw["attribution_policy_version"] = "different"
    elif fault == "opening-account":
        trades[0]["contract_key"]["account"] = "sy"
    elif fault == "duplicate-opening":
        trades.append({**deepcopy(trades[0]), "event_id": "another-open"})
    elif fault == "duplicate-trade-id":
        trades.append({**deepcopy(trades[0]), "price": "99"})
    elif fault == "void-proof":
        trades.append({**deepcopy(proof), "event_id": "void-proof", "event_type": "void",
                       "target_lot_id": None, "target_event_id": "proof-0", "raw_payload": {}})
    else:
        trades.append({**deepcopy(proof), "event_id": "later-adjust", "event_time_ms": 3500,
                       "raw_payload": {"patch": {"strategy": "wheel"}}})
    original = deepcopy((conflict, resolution, trades))
    statuses = {}
    assert effective_wheel_events([resolution, conflict], as_of_ms=4000,
                                  known_trade_event_ids=known, trade_events=trades,
                                  conflict_statuses=statuses) == ([resolution, conflict], {
        ("lx", "branch"): {"strategy_attribution_conflict", "invalid_attribution_conflict_resolution"},
    })
    assert statuses == {"conflict": {"resolved": False, "invalid_resolution_event_ids": ["resolution"],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}
    assert (conflict, resolution, trades) == original


@pytest.mark.parametrize("bad_first", [False, True])
def test_valid_resolution_keeps_old_invalid_ids_but_clears_blocking_group_diagnostics(bad_first):
    conflict, resolution, trades = _proof_history(2)
    bad = _resolution("old-invalid", proof="absent")
    rows = [bad, conflict, resolution] if bad_first else [resolution, conflict, bad]
    statuses = {}
    assert effective_wheel_events(rows, known_trade_event_ids={row["event_id"] for row in trades},
                                  trade_events=trades, conflict_statuses=statuses) == (rows, {})
    assert statuses == {"conflict": {"resolved": True, "invalid_resolution_event_ids": ["old-invalid"],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}


@pytest.mark.parametrize("fault", ["missing-secondary", "unlisted-secondary", "extra-listed-proof"])
def test_multi_member_resolution_requires_exact_complete_proof_set(fault):
    conflict, resolution, trades = _proof_history(2)
    if fault == "missing-secondary":
        trades = [row for row in trades if row["event_id"] != "proof-1"]
    else:
        proof_ids = ["proof-0"] if fault == "unlisted-secondary" else ["proof-0", "proof-1", "absent"]
        resolution = _event("resolution", at=4000, kind=resolution["event_type"], payload={
            **resolution["payload"], "resolution_evidence_event_ids": proof_ids,
        })
    statuses = {}
    assert effective_wheel_events([conflict, resolution], known_trade_event_ids={"proof-0", "proof-1"},
                                  trade_events=trades, conflict_statuses=statuses) == ([conflict, resolution], {
        ("lx", "branch"): {"strategy_attribution_conflict", "invalid_attribution_conflict_resolution"},
    })
    assert statuses == {"conflict": {"resolved": False, "invalid_resolution_event_ids": ["resolution"],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}


def test_identical_trade_replays_and_invalid_trade_void_do_not_invalidate_real_proof():
    conflict, resolution, trades = _proof_history(2)
    invalid_void = {**deepcopy(trades[-1]), "event_id": "bad-void", "event_type": "void",
                    "target_lot_id": None, "target_event_id": "proof-0", "currency": "BAD", "raw_payload": {}}
    trades.extend([deepcopy(trades[0]), deepcopy(trades[-1]), invalid_void])
    statuses = {}
    assert effective_wheel_events([conflict, resolution], known_trade_event_ids={"proof-0", "proof-1"},
                                  trade_events=trades, conflict_statuses=statuses) == ([conflict, resolution], {})
    assert statuses == {"conflict": {"resolved": True, "invalid_resolution_event_ids": [],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}


def test_independent_stage_errors_accumulate_in_one_group_without_losing_rows():
    good = _event("good")
    bad = {**good, "event_id": "malformed", "payload_hash": "tampered"}
    collision = _event("good", payload={"direction": "call"})
    void = _event("bad-void", kind="wheel_event_voided", payload={"target_wheel_event_id": "absent"})
    conflict = _conflict()
    resolution = _resolution(proof="absent")
    assert effective_wheel_events([bad, good, collision, void, resolution, conflict]) == (
        [good, resolution, conflict], {("lx", "branch"): {
            "invalid_wheel_event", "wheel_event_id_conflict", "wheel_void_target_invalid",
            "strategy_attribution_conflict", "invalid_attribution_conflict_resolution",
        }},
    )


@pytest.mark.parametrize("instant,resolved", [(2999, False), (3000, True), (3499, True), (3500, False)])
def test_trade_proof_and_valid_void_are_selected_at_inclusive_as_of_boundary(instant, resolved):
    conflict, resolution, trades = _proof_history()
    resolution = _event("resolution", at=3000, kind=resolution["event_type"], payload=resolution["payload"])
    trades.append({**deepcopy(trades[-1]), "event_id": "void-proof", "event_type": "void",
                   "event_time_ms": 3500, "target_lot_id": None, "target_event_id": "proof-0", "raw_payload": {}})
    statuses = {}
    expected_rows = [conflict] if instant < 3000 else [conflict, resolution]
    errors = {} if resolved else {("lx", "branch"): {"strategy_attribution_conflict"}}
    if instant == 3500:
        errors[("lx", "branch")].add("invalid_attribution_conflict_resolution")
    assert effective_wheel_events([conflict, resolution], as_of_ms=instant,
                                  known_trade_event_ids={row["event_id"] for row in trades},
                                  trade_events=trades, conflict_statuses=statuses) == (expected_rows, errors)
    assert statuses == {"conflict": {"resolved": resolved,
                                     "invalid_resolution_event_ids": ["resolution"] if instant == 3500 else [],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}


def test_normalization_memo_reuses_success_and_failure_but_recomputes_time_and_group_diagnostics(monkeypatch):
    normalize = owner.normalize_persisted_wheel_event
    calls = []

    def counted(raw):
        calls.append(raw)
        return normalize(raw)

    monkeypatch.setattr(owner, "normalize_persisted_wheel_event", counted)
    good = _event("good", at=3000)
    bad = {**_event("bad"), "payload_hash": "tampered"}
    rows = [good, bad, good, bad]
    original = deepcopy(rows)
    memo = {}
    assert effective_wheel_events(rows, as_of_ms=2000, _normalization_memo=memo) == (
        [], {("lx", "branch"): {"invalid_wheel_event"}},
    )
    assert memo == {id(good): (good, good), id(bad): (bad, None)}
    assert memo[id(good)][0] is good
    assert memo[id(bad)][0] is bad
    assert effective_wheel_events(rows, as_of_ms=3000, _normalization_memo=memo) == (
        [good], {("lx", "branch"): {"invalid_wheel_event"}},
    )
    assert len(calls) == 2
    assert calls[0] is good and calls[1] is bad
    # Equal but separately allocated mappings have separate identity cache slots.
    copied = deepcopy(good)
    assert effective_wheel_events([copied], _normalization_memo=memo) == ([good], {})
    assert len(calls) == 3 and calls[2] is copied
    assert memo[id(copied)][0] is copied
    assert rows == original


def test_normalization_cache_does_not_cache_proof_acceptance_or_status_diagnostics():
    conflict, resolution, trades = _proof_history()
    rows = [conflict, resolution]
    memo = {}
    statuses = {}
    assert effective_wheel_events(rows, known_trade_event_ids={"proof-0"}, trade_events=trades,
                                  conflict_statuses=statuses, _normalization_memo=memo) == (rows, {})
    assert statuses == {"conflict": {"resolved": True, "invalid_resolution_event_ids": [],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}
    assert effective_wheel_events(rows, known_trade_event_ids={"proof-0"}, trade_events=[],
                                  conflict_statuses=statuses, _normalization_memo=memo) == (rows, {
        ("lx", "branch"): {"strategy_attribution_conflict", "invalid_attribution_conflict_resolution"},
    })
    assert statuses == {"conflict": {"resolved": False, "invalid_resolution_event_ids": ["resolution"],
                                     "execution_keys": conflict["payload"]["execution_keys"]}}


@pytest.mark.parametrize("case,error,message", [
    ("non-mapping", AttributeError, "'NoneType' object has no attribute 'get'"),
    ("bad-cutoff", ValueError, "invalid literal for int() with base 10: 'cutoff'"),
    ("bad-first-trade", ValueError, "invalid literal for int() with base 10: 'first-time'"),
    ("null-trade", AttributeError, "'NoneType' object has no attribute 'get'"),
])
def test_exceptions_escape_in_input_stage_order_before_status_updates(case, error, message):
    good = _event()
    rows = [None] if case == "non-mapping" else [good]
    instant = "cutoff" if case == "bad-cutoff" else 4000
    trades = [None] if case == "null-trade" else [
        {"event_time_ms": "first-time"}, {"event_time_ms": "second-time"},
    ]
    memo = {}
    statuses = {"untouched": {"resolved": True}}
    with pytest.raises(error) as caught:
        effective_wheel_events(rows, as_of_ms=instant, trade_events=trades,
                               conflict_statuses=statuses, _normalization_memo=memo)
    assert type(caught.value) is error
    assert str(caught.value) == message
    assert statuses == {"untouched": {"resolved": True}}
    assert memo == ({} if case == "non-mapping" else {id(good): (good, good)})


def test_no_cutoff_does_not_parse_unrelated_trade_times():
    good = _event()
    assert effective_wheel_events([good], trade_events=[None, {"event_time_ms": "bad"}]) == ([good], {})


def _intent_event(direction, kind, *, intent_id="intent-1", at=1000, event_id=None,
                  source_trade_event_id=None, payload=None):
    return {
        "event_id": event_id or f"{direction}-{kind}-{intent_id}-{at}",
        "event_type": f"wheel_{direction}_intent_{kind}",
        "intent_id": intent_id,
        "occurred_at_ms": at,
        "source_trade_event_id": source_trade_event_id,
        "payload": {} if payload is None else payload,
    }


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("case,as_of,expected_active,expected_reasons,expected_statuses", [
    ("active_at_expiry_boundary", 2000, ["i1"], [], ["active"]),
    ("expired_after_expiry", 2001, [], [], ["expired"]),
    ("consumed_at_creation_and_expiry_boundaries", 2500, [], [], ["consumed"]),
    ("cancelled_outranks_consumed_and_expired", 2500, [], [], ["cancelled"]),
    ("cancel_at_creation_allowed", 1500, [], [], ["cancelled"]),
    ("consume_at_cancel_instant_rejected", 1500, [], ["intent_consumption_conflict"], ["conflict"]),
    ("unknown_trade_source_rejected", 1500, [], ["intent_consumption_conflict"], ["conflict"]),
    ("over_consumed_rejected", 1500, [], ["intent_consumption_conflict"], ["conflict"]),
    ("duplicate_create_outranks_all", 1500, [], ["intent_creation_conflict"], ["conflict"]),
    ("invalid_contract_outranks_cancel_conflict", 1500, [], ["intent_contract_invalid"], ["conflict"]),
    ("duplicate_cancel_outranks_causality", 1500, [], ["intent_cancellation_conflict"], ["conflict"]),
    ("cancel_before_create_rejected", 1500, [], ["intent_causality_conflict"], ["conflict"]),
])
def test_intent_state_table_driven_boundaries_and_conflict_priorities(
    direction, case, as_of, expected_active, expected_reasons, expected_statuses,
):
    known = {"t1", "t2"}
    created = _intent_event(direction, "created", intent_id="i1", at=1000,
                            payload={"contracts": 2, "expires_at_ms": 2000})
    events = [created]
    if case == "consumed_at_creation_and_expiry_boundaries":
        events.extend([
            _intent_event(direction, "consumed", intent_id="i1", at=1000,
                          source_trade_event_id="t1", payload={"granted_contracts": 1}),
            _intent_event(direction, "consumed", intent_id="i1", at=2000,
                          source_trade_event_id="t2", payload={"quantity": 1}),
        ])
    elif case == "cancelled_outranks_consumed_and_expired":
        events.extend([
            _intent_event(direction, "consumed", intent_id="i1", at=1200,
                          source_trade_event_id="t1", payload={"contracts": 2}),
            _intent_event(direction, "cancelled", intent_id="i1", at=1500),
        ])
    elif case == "cancel_at_creation_allowed":
        events.append(_intent_event(direction, "cancelled", intent_id="i1", at=1000))
    elif case == "consume_at_cancel_instant_rejected":
        events.extend([
            _intent_event(direction, "cancelled", intent_id="i1", at=1500),
            _intent_event(direction, "consumed", intent_id="i1", at=1500,
                          source_trade_event_id="t1", payload={"contracts": 1}),
        ])
    elif case == "unknown_trade_source_rejected":
        events.append(_intent_event(direction, "consumed", intent_id="i1", at=1200,
                                    source_trade_event_id="unknown", payload={"contracts": 1}))
    elif case == "over_consumed_rejected":
        events.extend([
            _intent_event(direction, "consumed", intent_id="i1", at=1100,
                          source_trade_event_id="t1", payload={"contracts": 2}),
            _intent_event(direction, "consumed", intent_id="i1", at=1200,
                          source_trade_event_id="t2", payload={"contracts": 1}),
        ])
    elif case == "duplicate_create_outranks_all":
        events.extend([
            _intent_event(direction, "created", intent_id="i1", at=1001,
                          payload={"contracts": 0, "expires_at_ms": 500}),
            _intent_event(direction, "cancelled", intent_id="i1", at=900),
        ])
    elif case == "invalid_contract_outranks_cancel_conflict":
        events = [
            _intent_event(direction, "created", intent_id="i1", at=1000,
                          payload={"contracts": 1, "expires_at_ms": 1000}),
            _intent_event(direction, "cancelled", intent_id="i1", at=1100),
            _intent_event(direction, "cancelled", intent_id="i1", at=1200),
        ]
    elif case == "duplicate_cancel_outranks_causality":
        events.extend([
            _intent_event(direction, "cancelled", intent_id="i1", at=900),
            _intent_event(direction, "cancelled", intent_id="i1", at=1100),
        ])
    elif case == "cancel_before_create_rejected":
        events.append(_intent_event(direction, "cancelled", intent_id="i1", at=999))

    active, reasons, summaries = owner._intent_state(
        events, as_of_ms=as_of, known_trade_event_ids=known, direction=direction,
    )
    assert active == expected_active
    assert reasons == expected_reasons
    assert [row["status"] for row in summaries] == expected_statuses


def test_intent_state_direction_validation_missing_ids_and_exception_boundaries():
    with pytest.raises(ValueError, match="Wheel intent direction must be call or put"):
        owner._intent_state([], as_of_ms=1000, known_trade_event_ids=set(), direction="strangle")

    # Missing intent_id reasons precede sorted per-intent conflict reasons.
    events = [
        _intent_event("call", "created", intent_id="", at=1000, payload={"contracts": 1, "expires_at_ms": 2000}),
        _intent_event("call", "created", intent_id="b", at=1000, payload={"contracts": 1, "expires_at_ms": 2000}),
        _intent_event("call", "consumed", intent_id="a", at=1100, source_trade_event_id="t1", payload={"contracts": 1}),
    ]
    active, reasons, summaries = owner._intent_state(
        events, as_of_ms=1500, known_trade_event_ids={"t1"}, direction="call",
    )
    assert active == ["b"]
    assert reasons == ["intent_id_missing", "intent_creation_conflict"]
    assert [row["intent_id"] for row in summaries] == ["a", "b"]

    # Over-consumption check stays after loop so malformed later consumption still raises.
    bad_tail = [
        _intent_event("call", "created", intent_id="i1", at=1000, payload={"contracts": 1, "expires_at_ms": 2000}),
        _intent_event("call", "consumed", intent_id="i1", at=1100, source_trade_event_id="t1", payload={"contracts": 2}),
        {"event_id": "bad", "event_type": "wheel_call_intent_consumed", "intent_id": "i1",
         "source_trade_event_id": "t1", "payload": {"contracts": 1}},
    ]
    with pytest.raises(KeyError, match="occurred_at_ms"):
        owner._intent_state(bad_tail, as_of_ms=1500, known_trade_event_ids={"t1"}, direction="call")

    # Invalid contracts short-circuits before reading creation occurred_at_ms.
    short_circuit = [
        {"event_id": "c1", "event_type": "wheel_call_intent_created", "intent_id": "i1",
         "payload": {"contracts": 0, "expires_at_ms": 2000}},
    ]
    assert owner._intent_state(short_circuit, as_of_ms=1500, known_trade_event_ids=set(), direction="call") == (
        [], ["intent_contract_invalid"], [{"intent_id": "i1", "status": "conflict"}],
    )


def test_lot_strategy_metadata_replay_edge_cases_and_partial_proof_failure(monkeypatch):
    _, _, trades = _proof_history(member_count=2)
    # Pre-batch snapshot fallback on open, then ordinary adjust trimming unknown keys.
    open_snap = deepcopy(trades[0])
    open_snap["event_id"] = "open-snap"
    open_snap["lot_id"] = "lot-snap"
    open_snap["raw_payload"] = {"fields": {"strategy": "covered_call", "yield_enhancement_mode": "legacy_ignored"}}
    adj_plain = {
        "event_id": "adj-plain", "event_type": "adjust", "event_time_ms": 1500,
        "target_lot_id": "lot-snap",
        "raw_payload": {"patch": {"leg_role": "wheel_call", "ignored_extra": 123}},
    }
    meta = owner.lot_strategy_metadata_from_trade_events([open_snap, adj_plain])
    assert meta == {"lot-snap": {"strategy": "covered_call", "leg_role": "wheel_call"}}

    # Duplicate differing open event raises duplicate_lot_id.
    conflicting_open = {**deepcopy(trades[0]), "price": 99}
    with pytest.raises(ValueError, match="duplicate_lot_id"):
        owner.lot_strategy_metadata_from_trade_events([*trades, conflicting_open])

    # Source identity conflict on a non-open event skips attribution_decision proofs.
    accepted: set[str] = set()
    conflicting_proof = {**deepcopy(trades[-1]), "price": 99}
    meta_conflict = owner.lot_strategy_metadata_from_trade_events(
        [*trades, conflicting_proof], accepted_proof_event_ids=accepted,
    )
    assert meta_conflict == {}
    assert accepted == set()

    # Partial failure during proof application preserves earlier target mutation without accepting proofs.
    real_apply = owner.apply_strategy_metadata_patch
    calls = []

    def fail_second(current, patch, **kwargs):
        calls.append(len(calls))
        if len(calls) == 2:
            raise ValueError("mid-proof failure")
        return real_apply(current, patch, **kwargs)

    monkeypatch.setattr(owner, "apply_strategy_metadata_patch", fail_second)
    accepted_partial: set[str] = set()
    partial = owner.lot_strategy_metadata_from_trade_events(trades, accepted_proof_event_ids=accepted_partial)
    assert len(partial) == 1
    assert accepted_partial == set()


def test_project_wheel_linkage_candidates_call_put_mixed_and_unresolved_modes():
    branches = [
        {"direction": "call", "stock_lot_id": "stock-1", "wheel_branch_id": "branch-call-1",
         "account": "lx", "symbol": "NVDA", "lifecycle_status": "active", "integrity_status": "trusted",
         "shares_remaining": 200, "active_option_committed_shares": 0, "batch_generation_hash": "g-call-1"},
        {"direction": "call", "stock_lot_id": "stock-small", "wheel_branch_id": "branch-call-small",
         "account": "lx", "symbol": "NVDA", "lifecycle_status": "active", "integrity_status": "trusted",
         "shares_remaining": 100, "active_option_committed_shares": 0, "batch_generation_hash": "g-call-small"},
        {"direction": "put", "wheel_branch_id": "branch-put-1", "account": "lx", "symbol": "NVDA",
         "lifecycle_status": "active", "integrity_status": "trusted", "remaining_contracts": 2,
         "active_option_committed_contracts": 0, "multiplier": 100, "currency": "usd",
         "batch_generation_hash": "g-put-1"},
        {"direction": "put", "wheel_branch_id": "branch-put-rejected", "account": "lx", "symbol": "NVDA",
         "lifecycle_status": "active", "integrity_status": "trusted", "remaining_contracts": 2,
         "active_option_committed_contracts": 0, "multiplier": 100, "currency": "usd",
         "batch_generation_hash": "g-put-rej"},
        {"direction": "put", "wheel_branch_id": "branch-put-bad-mult", "account": "lx", "symbol": "NVDA",
         "lifecycle_status": "active", "integrity_status": "trusted", "remaining_contracts": 2,
         "active_option_committed_contracts": 0, "multiplier": 50, "currency": "usd",
         "batch_generation_hash": "g-put-mult"},
        {"direction": "put", "wheel_branch_id": "branch-put-untrusted", "account": "lx", "symbol": "NVDA",
         "lifecycle_status": "active", "integrity_status": "untrusted", "remaining_contracts": 2,
         "active_option_committed_contracts": 0, "multiplier": 100, "currency": "usd",
         "batch_generation_hash": "g-put-ut"},
    ]
    lots = [
        {"record_id": "call-lot-1", "fields": {
            "lot_id": "call-lot-1", "open_event_id": "open-call-1", "position_side": "short",
            "status": "open", "contracts_open": 2, "multiplier": 100,
            "contract_key": {"account": "lx", "underlying_symbol": "NVDA", "option_type": "call",
                             "strike": "120", "expiration_ymd": "2026-08-21"},
        }},
        {"record_id": "put-lot-1", "fields": {
            "lot_id": "put-lot-1", "open_event_id": "open-put-1", "position_side": "short",
            "status": "open", "contracts_open": 1, "multiplier": 100,
            "contract_key": {"account": "lx", "underlying_symbol": "NVDA", "option_type": "put",
                             "strike": "95.5", "expiration_ymd": "2026-08-21"},
        }},
        {"record_id": "owned-put", "fields": {
            "lot_id": "owned-put", "open_event_id": "open-owned", "position_side": "short",
            "status": "open", "contracts_open": 1, "multiplier": 100,
            "strategy": "wheel", "leg_role": "wheel_put", "source_wheel_branch_id": "other-branch",
            "contract_key": {"account": "lx", "underlying_symbol": "NVDA", "option_type": "put",
                             "strike": "90", "expiration_ymd": "2026-08-21"},
        }},
    ]
    rejected = [
        build_wheel_event(
            event_id="rej-put", account="lx", wheel_branch_id="branch-put-rejected", lot_id=None,
            event_type="wheel_put_linkage_rejected", occurred_at_ms=2000, recorded_at_ms=2000,
            payload={"put_open_event_id": "open-put-1"},
        ),
    ]
    unresolved_only: set[str] = set()
    assert owner.project_wheel_linkage_candidates(
        branches, lots, rejected, _unresolved_branch_ids=unresolved_only, _include_candidates=False,
    ) == []
    assert unresolved_only == {"branch-call-1", "branch-call-small", "branch-put-1"}

    unresolved_full: set[str] = set()
    candidates = owner.project_wheel_linkage_candidates(
        branches, lots, rejected, _unresolved_branch_ids=unresolved_full, _include_candidates=True,
    )
    assert unresolved_full == {"branch-call-1", "branch-call-small", "branch-put-1"}
    assert [(row["direction"], row["wheel_branch_id"], row["option_record_id"]) for row in candidates] == [
        ("call", "branch-call-1", "call-lot-1"),
        ("put", "branch-put-1", "put-lot-1"),
    ]
    assert candidates[1]["cash_reservation_amount"] == 9550.0
    assert candidates[1]["cash_reservation_currency"] == "USD"
