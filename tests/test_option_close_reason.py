from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal

import pytest

from domain.domain.lifecycle_allocation import (
    allocation_id_for,
    terminal_event_id_for,
)
from domain.domain.option_close_reason import (
    CloseReasonEvidenceBundle,
    CloseReasonTarget,
    EffectiveLifecycleTiming,
    resolve_close_reason,
)
from domain.domain.option_lifecycle import (
    LifecycleReadModel,
    expiration_observation_start_ms,
    derive_lifecycle_read_model,
)
from src.application.trades.close_reason_evidence import derive_effective_lifecycle_timing


def test_effective_timing_tracks_last_accepted_option_close() -> None:
    timing = derive_effective_lifecycle_timing(
        policy={"policy_schema": "lifecycle_timing_policy.v1"},
        option_close_evidence=[
            {"evidence_type": "option_zero_price_close", "received_at_ms": 100},
            {"evidence_type": "option_zero_price_close", "received_at_ms": 200},
        ],
    )

    assert timing["first_option_close_received_at_ms"] == 100
    assert timing["last_option_close_received_at_ms"] == 200


def _target(**overrides) -> CloseReasonTarget:
    values = {
        "account": "lx",
        "futu_account_id": "REAL_1",
        "position_side": "short",
        "option_type": "put",
        "expiration_ymd": "2026-08-21",
        "target_contracts_by_lot": {"lot-1": 2},
        "frozen_preterminal_remaining_by_lot": {"lot-1": 2},
        "reservation_exclusive": True,
        "competing_effective_consumption": False,
    }
    values.update(overrides)
    return CloseReasonTarget(**values)


def _timing(**overrides) -> EffectiveLifecycleTiming:
    values = {
        "pairing_until_ms": 200,
        "settlement_deadline_ms": 300,
        "last_trade_cutoff_ms": 150,
        "settlement_style": "physical",
    }
    values.update(overrides)
    return EffectiveLifecycleTiming(**values)


def _zero_evidence(**overrides) -> CloseReasonEvidenceBundle:
    values = {
        "evidence_ids": ("zero-1",),
        "option_close_present": True,
        "option_close_price": 0,
        "option_execution_time_ms": 100,
        "option_execution_local_ymd": "2026-08-21",
        "stock_match_status": "none",
    }
    values.update(overrides)
    return CloseReasonEvidenceBundle(**values)


def test_close_reason_requires_complete_target_identity() -> None:
    decision = resolve_close_reason(
        _target(futu_account_id=""),
        _zero_evidence(),
        _timing(),
        100,
    )

    assert decision.status == "needs_review"
    assert decision.reason_codes == ("target_identity_invalid",)


def test_close_reason_not_started_without_close_evidence() -> None:
    decision = resolve_close_reason(
        _target(),
        CloseReasonEvidenceBundle(),
        _timing(),
        100,
    )

    assert decision.status == "not_started"
    assert decision.public_transition is None


def test_exact_nonzero_close_before_expiration_is_trade_close() -> None:
    evidence = CloseReasonEvidenceBundle(
        evidence_ids=("deal-1", "order-1"),
        option_close_present=True,
        option_close_price="1.25",
        option_execution_time_ms=100,
        option_execution_local_ymd="2026-08-20",
        exact_normal_order=True,
        exact_normal_close_deal=True,
    )

    decision = resolve_close_reason(_target(), evidence, None, 100)

    assert decision.status == "resolved"
    assert decision.close_reason == "trade_close"
    assert decision.contracts_resolved == 2


def test_nonzero_close_after_last_trade_cutoff_is_conflict() -> None:
    evidence = CloseReasonEvidenceBundle(
        evidence_ids=("deal-1", "order-1"),
        option_close_present=True,
        option_close_price=1,
        option_execution_time_ms=151,
        option_execution_local_ymd="2026-08-21",
        exact_normal_order=True,
        exact_normal_close_deal=True,
    )

    decision = resolve_close_reason(_target(), evidence, _timing(), 151)

    assert decision.status == "conflict"
    assert decision.reason_codes == ("nonzero_close_after_last_trade_cutoff",)


@pytest.mark.parametrize(
    ("position_side", "stock_status", "expected_status", "expected_reason"),
    (
        ("short", "partial", "partially_resolved", "assignment"),
        ("long", "full", "resolved", "exercise"),
    ),
)
def test_zero_close_stock_match_maps_side_to_assignment_or_exercise(
    position_side: str,
    stock_status: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    decision = resolve_close_reason(
        _target(position_side=position_side),
        _zero_evidence(
            stock_match_status=stock_status,
            stock_contracts=(
                2 if stock_status == "full" else 1
            ),
        ),
        _timing(),
        100,
    )

    assert decision.status == expected_status
    assert decision.close_reason == expected_reason


def test_stock_match_status_cannot_self_attest_full_quantity() -> None:
    decision = resolve_close_reason(
        _target(position_side="short"),
        _zero_evidence(
            stock_match_status="full",
            stock_contracts=1,
        ),
        _timing(),
        100,
    )

    assert decision.status == "conflict"
    assert decision.reason_codes == (
        "stock_match_status_quantity_mismatch",
    )


def test_cash_settlement_is_review_only() -> None:
    decision = resolve_close_reason(
        _target(),
        _zero_evidence(),
        _timing(settlement_style="cash"),
        100,
    )

    assert decision.status == "needs_review"
    assert decision.close_reason == "cash_settlement"
    assert decision.reason_codes == ("cash_settlement_unsupported_v1",)


def test_zero_close_waits_silently_until_pairing_then_emits_interim_transition() -> None:
    before = resolve_close_reason(_target(), _zero_evidence(), _timing(), 199)
    after = resolve_close_reason(_target(), _zero_evidence(), _timing(), 200)

    assert before.status == "cause_pending"
    assert before.public_transition is None
    assert after.status == "cause_pending"
    assert after.public_transition == "option_leg_closed"


def test_complete_no_settlement_observation_resolves_expiration() -> None:
    evidence = _zero_evidence(
        observation_complete=True,
        broker_option_position_absent=True,
        projection_matches_frozen_remaining=True,
        no_stock_settlement=True,
        no_normal_order=True,
    )

    decision = resolve_close_reason(_target(), evidence, _timing(), 300)

    assert decision.status == "resolved"
    assert decision.close_reason == "expiration_no_settlement"
    assert decision.contracts_resolved == 2


def test_incomplete_no_settlement_observation_fails_closed() -> None:
    evidence = _zero_evidence(
        observation_complete=True,
        broker_option_position_absent=True,
        projection_matches_frozen_remaining=False,
        no_stock_settlement=True,
        no_normal_order=True,
    )

    decision = resolve_close_reason(_target(), evidence, _timing(), 300)

    assert decision.status == "needs_review"
    assert decision.reason_codes == ("settlement_observation_incomplete",)


def test_terminal_fact_conflict_precedes_reason_resolution() -> None:
    decision = resolve_close_reason(
        _target(),
        _zero_evidence(mutually_exclusive_terminal_facts=True),
        _timing(),
        100,
    )

    assert decision.status == "conflict"
    assert decision.reason_codes == ("mutually_exclusive_terminal_facts",)


def _allocation(*, terminal_type: str = "assignment") -> dict:
    case_id = "case-1"
    evidence_id = "evidence-1"
    lot_id = "lot-1"
    contracts = 2
    return {
        "allocation_id": allocation_id_for(
            case_id=case_id,
            evidence_id=evidence_id,
            target_lot_id=lot_id,
        ),
        "case_id": case_id,
        "evidence_id": evidence_id,
        "target_lot_id": lot_id,
        "terminal_type": terminal_type,
        "contracts_allocated": contracts,
        "canonical_terminal_event_id": terminal_event_id_for(
            case_id=case_id,
            evidence_id=evidence_id,
            target_lot_id=lot_id,
            terminal_type=terminal_type,
            contracts_allocated=contracts,
        ),
    }


def _read_model(**overrides) -> LifecycleReadModel:
    values = {
        "expiration_ymd": "2026-08-21",
        "market": "US",
        "target_contracts_by_lot": {"lot-1": 2},
        "now_ms": expiration_observation_start_ms("2026-08-21", "US"),
    }
    return derive_lifecycle_read_model(**{**values, **overrides})



def test_review_wait_does_not_claim_a_settlement_deadline_without_policy() -> None:
    observation_start = expiration_observation_start_ms("2026-08-21", "US")
    assert observation_start is not None
    review_at = observation_start + 72 * 60 * 60 * 1000

    before = _read_model(now_ms=review_at - 1)
    after = _read_model(now_ms=review_at)
    bound = _read_model(
        now_ms=review_at,
        pending_until_ms_override=review_at,
    )

    assert before.lifecycle_state == "settlement_pending"
    assert before.lifecycle_reason_codes == ("awaiting_settlement_evidence",)
    assert after.lifecycle_state == "needs_review"
    assert after.lifecycle_reason_codes == ("lifecycle_timing_policy_unavailable",)
    assert after.actionable is False
    assert bound.lifecycle_reason_codes == ("settlement_evidence_deadline_elapsed",)


@pytest.mark.parametrize(('target_contracts', 'with_policy', 'deadline_offset_ms'), [
    pytest.param(2, False, -1, id='before-fallback-fully_closed'),
    pytest.param(3, False, -1, id='before-fallback-partially_closed'),
    pytest.param(3, True, 0, id='at-policy-partially_closed'),
])
def test_pending_close_obeys_settlement_deadline(
    target_contracts: int, with_policy: bool, deadline_offset_ms: int,
) -> None:
    observation_start = expiration_observation_start_ms("2026-08-21", "US")
    assert observation_start is not None
    deadline = observation_start + (48 if with_policy else 72) * 60 * 60 * 1000

    read_model = _read_model(
        target_contracts_by_lot={"lot-1": target_contracts},
        allocations=[_allocation(terminal_type="close")],
        pending_close_contracts_by_lot={"lot-1": 2},
        now_ms=deadline + deadline_offset_ms,
        pending_until_ms_override=deadline if with_policy else None,
    )

    assert read_model.pending_until_ms == deadline
    assert read_model.resolved_contracts_by_lot == {"lot-1": 2}
    assert read_model.remaining_contracts_by_lot == {"lot-1": target_contracts - 2}
    assert read_model.resolved_contracts_by_terminal_type == {"close": 2}
    assert read_model.reserved_contracts_by_lot == {"lot-1": 0}
    assert read_model.closure_fact == (
        "option_leg_closed" if target_contracts == 2 else "partial_close_observed"
    )
    assert read_model.close_reason is None
    assert read_model.reason_state == "cause_pending"
    assert read_model.actionable is False
    if deadline_offset_ms < 0:
        assert read_model.lifecycle_state == (
            "settlement_pending" if target_contracts == 2 else "partially_resolved"
        )
        assert read_model.lifecycle_reason_codes == ("close_reason_pending",)
    else:
        assert read_model.lifecycle_state == "needs_review"
        assert read_model.lifecycle_reason_codes == (
            "settlement_evidence_deadline_elapsed"
            if with_policy else "lifecycle_timing_policy_unavailable",
        )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"conflict_reason_codes": ("broker_identity_conflict",)}, "broker_identity_conflict"),
        ({"quantity_drift": True}, "target_lot_quantity_drift"),
        ({"pending_close_contracts_by_lot": {"lot-1": 3}}, "pending_close_quantity_conflict"),
    ],
    ids=["explicit_conflict", "quantity_drift", "invalid_pending_close"],
)
def test_settlement_deadline_does_not_override_conflicts(overrides: dict, reason: str) -> None:
    observation_start = expiration_observation_start_ms("2026-08-21", "US")
    assert observation_start is not None
    values = {
        "target_contracts_by_lot": {"lot-1": 3},
        "allocations": [_allocation(terminal_type="close")],
        "pending_close_contracts_by_lot": {"lot-1": 2},
        "now_ms": observation_start + 1,
        "pending_until_ms_override": observation_start,
    }

    read_model = _read_model(**{**values, **overrides})

    assert read_model.lifecycle_state == "conflict"
    assert read_model.lifecycle_reason_codes == (reason,)
    assert read_model.resolved_contracts_by_lot == {"lot-1": 2}
    assert read_model.remaining_contracts_by_lot == {"lot-1": 1}
    assert read_model.actionable is False


@pytest.mark.parametrize(
    ("terminal_type", "state"),
    [("assignment", "assigned"), ("exercise", "exercised"), ("expire_close", "expired_unassigned")],
)
def test_settlement_deadline_preserves_resolved_terminal_facts(terminal_type: str, state: str) -> None:
    observation_start = expiration_observation_start_ms("2026-08-21", "US")
    assert observation_start is not None

    read_model = _read_model(
        allocations=[_allocation(terminal_type=terminal_type)],
        now_ms=observation_start + 1,
        pending_until_ms_override=observation_start,
    )

    assert read_model.lifecycle_state == state
    assert read_model.reason_state == "resolved"
    assert read_model.remaining_contracts_by_lot == {"lot-1": 0}
    assert read_model.resolved_contracts_by_lot == {"lot-1": 2}
    assert read_model.actionable is False


def test_pending_reservation_is_nonactionable_without_changing_remaining() -> None:
    observation_start = expiration_observation_start_ms("2026-08-21", "US")
    assert observation_start is not None

    model = _read_model(
        accepted_option_close_contracts_by_lot={"lot-1": 2},
        now_ms=observation_start - 1,
    )

    assert model.remaining_contracts_by_lot == {"lot-1": 2}
    assert model.reserved_contracts_by_lot == {"lot-1": 2}
    assert model.closure_fact == "option_leg_closed"
    assert model.reason_state == "cause_pending"
    assert model.actionable is False


def test_voided_terminal_allocation_becomes_pending_reservation() -> None:
    allocation = _allocation()
    terminal_event_id = allocation["canonical_terminal_event_id"]
    resolved = _read_model(allocations=[allocation])
    corrected = _read_model(
        allocations=[allocation],
        void_event_ids=(terminal_event_id,),
        accepted_option_close_contracts_by_lot={"lot-1": 2},
    )

    assert resolved.reason_state == "resolved"
    assert resolved.close_reason == "assignment"
    assert resolved.remaining_contracts_by_lot == {"lot-1": 0}
    assert corrected.reason_state == "cause_pending"
    assert corrected.remaining_contracts_by_lot == {"lot-1": 2}
    assert corrected.reserved_contracts_by_lot == {"lot-1": 2}
    assert corrected.actionable is False


def test_close_terminal_allocation_maps_to_trade_close() -> None:
    model = _read_model(allocations=[_allocation(terminal_type="close")])

    assert model.lifecycle_state == "closed"
    assert model.reason_state == "resolved"
    assert model.close_reason == "trade_close"


# Frozen public-entry characterization for the in-module refactor. Expected
# outputs below are explicit snapshots, not another implementation of the rules.
# Deliberately distinguish original target (9) from frozen remaining (3), and
# keep allocations out of lot order so sorting/reallocation cannot go unnoticed.
_CHARACTERIZATION_IDS = ("a-evidence", "z-evidence")
_CHARACTERIZATION_ALLOCATIONS = (
    {"target_lot_id": "lot-b", "contracts_allocated": 1, "source": "stock-b"},
    {"target_lot_id": "lot-a", "contracts_allocated": 2, "source": "stock-a"},
)


def _characterization_target(**overrides) -> CloseReasonTarget:
    return _target(**{
        "target_contracts_by_lot": {"lot-a": 5, "lot-b": 3, "lot-empty": 1},
        "frozen_preterminal_remaining_by_lot": {"lot-a": 2, "lot-b": 1, "lot-empty": 0},
        **overrides,
    })


def _characterization_evidence(**overrides) -> CloseReasonEvidenceBundle:
    return _zero_evidence(**{
        "evidence_ids": (" z-evidence ", "a-evidence", "z-evidence", "", "  "),
        "proposed_allocations": deepcopy(_CHARACTERIZATION_ALLOCATIONS),
        **overrides,
    })


def _characterization_output(
    status: str,
    *,
    close_reason: str | None = None,
    contracts: int = 0,
    allocations: tuple = (),
    codes: tuple[str, ...] = (),
    transition: str | None = None,
) -> dict:
    """Spell out all seven public output fields, including empty/default fields."""
    return {
        "status": status,
        "close_reason": close_reason,
        "contracts_resolved": contracts,
        "proposed_allocations": deepcopy(allocations),
        "evidence_ids": _CHARACTERIZATION_IDS,
        "reason_codes": codes,
        "public_transition": transition,
    }


@pytest.mark.parametrize("overrides", [
    pytest.param({"account": " "}, id="blank-account"),
    pytest.param({"futu_account_id": None}, id="missing-broker-account"),
    pytest.param({"position_side": "both"}, id="invalid-side"),
    pytest.param({"option_type": "stock"}, id="invalid-option-type"),
    pytest.param({"expiration_ymd": ""}, id="missing-expiration"),
])
def test_resolve_characterization_identity_validation_precedes_evidence(overrides: dict) -> None:
    decision = resolve_close_reason(
        _characterization_target(**overrides),
        _characterization_evidence(
            stock_match_status="invalid", stock_contracts="invalid",
            mutually_exclusive_terminal_facts=True,
        ),
        None,
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", codes=("target_identity_invalid",), transition="needs_review",
    )


@pytest.mark.parametrize("overrides", [
    pytest.param({"target_contracts_by_lot": {}}, id="empty-target"),
    pytest.param({"target_contracts_by_lot": {" ": 2}}, id="blank-lot-id"),
    pytest.param({"target_contracts_by_lot": {"lot-1": True}}, id="boolean-target"),
    pytest.param({"target_contracts_by_lot": {"lot-1": 0}}, id="zero-target"),
    pytest.param({"target_contracts_by_lot": {"lot-1": -1}}, id="negative-target"),
    pytest.param({"target_contracts_by_lot": {"lot-1": "1.5"}}, id="fractional-target"),
    pytest.param({"target_contracts_by_lot": {"lot-1": "NaN"}}, id="nonfinite-target"),
    pytest.param({"target_contracts_by_lot": {"lot-1": "bad"}}, id="nonnumeric-target"),
    pytest.param({"frozen_preterminal_remaining_by_lot": None}, id="missing-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"other": 2}}, id="different-lots"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": True}}, id="boolean-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": -1}}, id="negative-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": 3}}, id="excess-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": 0}}, id="exhausted-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": "1.5"}}, id="fractional-remaining"),
    pytest.param({"frozen_preterminal_remaining_by_lot": {"lot-1": "Infinity"}}, id="nonfinite-remaining"),
])
def test_resolve_characterization_quantity_validation_precedes_evidence(overrides: dict) -> None:
    decision = resolve_close_reason(
        _target(**overrides),
        _characterization_evidence(stock_contracts="invalid", projection_drift=True),
        None,
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", codes=("target_quantity_invalid",), transition="needs_review",
    )


@pytest.mark.parametrize(("status", "quantity", "code"), [
    pytest.param("invalid", "bad", "stock_match_status_invalid", id="invalid-status-before-int"),
    pytest.param("", 0, "stock_match_status_invalid", id="empty-status"),
    pytest.param(None, 0, "stock_match_status_invalid", id="missing-status"),
    pytest.param("none", -1, "stock_settlement_quantity_conflict", id="negative-quantity"),
    pytest.param("full", 4, "stock_settlement_quantity_conflict", id="above-frozen-remaining"),
    pytest.param("none", 1, "stock_match_status_quantity_mismatch", id="none-with-partial"),
    pytest.param("none", 3, "stock_match_status_quantity_mismatch", id="none-with-full"),
    pytest.param("partial", 0, "stock_match_status_quantity_mismatch", id="partial-with-zero"),
    pytest.param("partial", 3, "stock_match_status_quantity_mismatch", id="partial-with-full"),
    pytest.param("full", 0, "stock_match_status_quantity_mismatch", id="full-with-zero"),
    pytest.param("full", 2, "stock_match_status_quantity_mismatch", id="full-with-partial"),
    pytest.param("conflict", 0, "stock_match_status_quantity_mismatch", id="declared-conflict-zero"),
    pytest.param("conflict", 1, "stock_match_status_quantity_mismatch", id="declared-conflict-partial"),
    pytest.param("conflict", 3, "stock_match_status_quantity_mismatch", id="declared-conflict-full"),
])
def test_resolve_characterization_stock_precheck_precedence(status, quantity, code: str) -> None:
    # Even absent option evidence and all other conflict flags do not supersede
    # the stock status/quantity checks. Literal "conflict" is a mismatch here.
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            option_close_present=False, stock_match_status=status, stock_contracts=quantity,
            mutually_exclusive_terminal_facts=True, duplicate_source_consumption=True,
            over_allocation=True, projection_drift=True,
        ),
        None,
        "invalid",
    )

    expected_status = "needs_review" if code == "stock_match_status_invalid" else "conflict"
    assert asdict(decision) == _characterization_output(
        expected_status, codes=(code,), transition=expected_status,
    )


@pytest.mark.parametrize(("flags", "codes"), [
    ({"mutually_exclusive_terminal_facts": True}, ("mutually_exclusive_terminal_facts",)),
    ({"duplicate_source_consumption": True}, ("duplicate_source_consumption",)),
    ({"over_allocation": True}, ("allocation_exceeds_target",)),
    ({"projection_drift": True}, ("target_projection_drift",)),
    (
        {"mutually_exclusive_terminal_facts": True, "duplicate_source_consumption": True,
         "over_allocation": True, "projection_drift": True},
        ("allocation_exceeds_target", "duplicate_source_consumption",
         "mutually_exclusive_terminal_facts", "target_projection_drift"),
    ),
], ids=["terminal-facts", "source-consumption", "allocation", "projection", "all-sorted"])
@pytest.mark.parametrize("stage", ["not-started", "normal-trade", "cash", "stock", "expiration"])
def test_resolve_characterization_conflicts_precede_all_reason_paths(flags, codes, stage: str) -> None:
    evidence_overrides = {
        "observation_complete": True,
        "broker_option_position_absent": True,
        "projection_matches_frozen_remaining": True,
        "no_stock_settlement": True,
        "no_normal_order": True,
        **flags,
    }
    timing = _timing()
    if stage == "not-started":
        evidence_overrides["option_close_present"] = False
    elif stage == "normal-trade":
        evidence_overrides.update(
            option_close_price=1, exact_normal_order=True, exact_normal_close_deal=True,
        )
    elif stage == "cash":
        timing = _timing(settlement_style="cash")
    elif stage == "stock":
        evidence_overrides.update(stock_match_status="full", stock_contracts=3)

    decision = resolve_close_reason(
        _characterization_target(), _characterization_evidence(**evidence_overrides), timing, 300,
    )

    assert asdict(decision) == _characterization_output("conflict", codes=codes, transition="conflict")


@pytest.mark.parametrize(("present", "order", "deal", "expected"), [
    (False, False, False, _characterization_output("not_started")),
    (False, True, False, _characterization_output("not_started")),
    (False, False, True, _characterization_output(
        "needs_review", codes=("nonzero_close_order_evidence_missing",), transition="needs_review",
    )),
    (True, False, False, _characterization_output(
        "needs_review", codes=("nonzero_close_order_evidence_missing",), transition="needs_review",
    )),
    (True, True, False, _characterization_output(
        "needs_review", codes=("nonzero_close_order_evidence_missing",), transition="needs_review",
    )),
    (True, False, True, _characterization_output(
        "needs_review", codes=("nonzero_close_order_evidence_missing",), transition="needs_review",
    )),
    (False, True, True, _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    )),
], ids=["absent", "order-only", "deal-only", "present-only", "present-order", "present-deal", "exact-deal"])
def test_resolve_characterization_normal_evidence_gates(present, order, deal, expected) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            option_close_present=present, exact_normal_order=order, exact_normal_close_deal=deal,
            option_close_price="1.25", option_execution_local_ymd="2026-08-20",
        ),
        None,
        "invalid",
    )

    assert asdict(decision) == expected


@pytest.mark.parametrize(("ymd", "execution", "timing", "expected"), [
    pytest.param(" 2026-08-20 ", "bad", None, _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    ), id="prior-date-bypasses-missing-policy-and-invalid-execution"),
    pytest.param("2026-08-21", None, None, _characterization_output(
        "needs_review", codes=("last_trade_cutoff_unavailable",), transition="needs_review",
    ), id="missing-policy-before-missing-execution"),
    pytest.param("2026-08-21", None, _timing(), _characterization_output(
        "needs_review", codes=("option_execution_time_missing",), transition="needs_review",
    ), id="missing-execution"),
    pytest.param("2026-08-21", 149, _timing(settlement_style="cash"), _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    ), id="before-cutoff-trade-precedes-cash"),
    pytest.param("2026-08-21", "150", _timing(), _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    ), id="at-cutoff-inclusive-coerced-time"),
    pytest.param("2026-08-21", 151, _timing(), _characterization_output(
        "conflict", codes=("nonzero_close_after_last_trade_cutoff",), transition="conflict",
    ), id="after-cutoff"),
    pytest.param(None, 150, _timing(), _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    ), id="missing-local-date-uses-cutoff"),
    pytest.param("2026-08-22", 150, _timing(), _characterization_output(
        "resolved", close_reason="trade_close", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    ), id="later-local-date-still-uses-cutoff"),
])
def test_resolve_characterization_trade_date_and_cutoff(ymd, execution, timing, expected) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            exact_normal_order=True, exact_normal_close_deal=True, option_close_price="1.25",
            option_execution_local_ymd=ymd, option_execution_time_ms=execution,
            stock_match_status="full", stock_contracts=3,
        ),
        timing,
        "invalid",
    )

    assert asdict(decision) == expected


@pytest.mark.parametrize("price", [None, True, False, "bad", "NaN", "sNaN", "Infinity", "-Infinity", -1],
                         ids=["none", "true", "false", "text", "nan", "snan", "inf", "negative-inf", "negative"])
def test_resolve_characterization_invalid_price_precedes_settlement(price) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            option_close_price=price, exact_normal_order=True, exact_normal_close_deal=True,
            stock_match_status="full", stock_contracts=3,
        ),
        _timing(settlement_style="cash"),
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", codes=("option_close_price_invalid",), transition="needs_review",
    )


@pytest.mark.parametrize("price", [0, " 0.00 ", "-0", Decimal("0E-8")],
                         ids=["integer", "decimal-string", "signed-zero", "decimal"])
def test_resolve_characterization_zero_price_ignores_normal_order_and_cutoff(price) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            option_close_present=False, exact_normal_order=True, exact_normal_close_deal=True,
            option_close_price=price, option_execution_time_ms="invalid",
        ),
        _timing(last_trade_cutoff_ms="invalid", settlement_style=" CaSh "),
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", close_reason="cash_settlement",
        codes=("cash_settlement_unsupported_v1",), transition="needs_review",
    )


@pytest.mark.parametrize(("side", "reason"), [(" ShOrT ", "assignment"), (" LoNg ", "exercise")])
@pytest.mark.parametrize(("status", "quantity", "expected_status", "transition"), [
    (" PARTIAL ", "1", "partially_resolved", "option_leg_closed"),
    ("partial", 2, "partially_resolved", "option_leg_closed"),
    ("full", 3, "resolved", "resolution_confirmed"),
])
@pytest.mark.parametrize("timing", [None, _timing(), _timing(settlement_style="unknown")],
                         ids=["no-policy", "physical", "unknown-style"])
def test_resolve_characterization_stock_settlement_without_waiting(
    side, reason, status, quantity, expected_status, transition, timing,
) -> None:
    decision = resolve_close_reason(
        _characterization_target(position_side=side, option_type=" CaLl "),
        _characterization_evidence(stock_match_status=status, stock_contracts=quantity),
        timing,
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        expected_status, close_reason=reason, contracts=int(quantity),
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition=transition,
    )


@pytest.mark.parametrize("quantity", [0, 1, 3], ids=["no-stock", "partial-stock", "full-stock"])
def test_resolve_characterization_cash_precedes_stock(quantity: int) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            stock_match_status={0: "none", 1: "partial", 3: "full"}[quantity], stock_contracts=quantity,
        ),
        _timing(settlement_style=" CASH "),
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", close_reason="cash_settlement",
        codes=("cash_settlement_unsupported_v1",), transition="needs_review",
    )


@pytest.mark.parametrize(("timing", "code"), [
    (None, "lifecycle_timing_policy_unavailable"),
    (_timing(settlement_style=""), "physical_settlement_not_proven"),
    (_timing(settlement_style=None), "physical_settlement_not_proven"),
    (_timing(settlement_style="unknown"), "physical_settlement_not_proven"),
], ids=["missing-policy", "empty-style", "missing-style", "unknown-style"])
def test_resolve_characterization_missing_physical_proof_precedes_clock(timing, code) -> None:
    decision = resolve_close_reason(
        _characterization_target(), _characterization_evidence(), timing, "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", codes=(code,), transition="needs_review",
    )


@pytest.mark.parametrize(("now", "expected"), [
    (199, _characterization_output("cause_pending", codes=("awaiting_out_of_order_pair",))),
    (200, _characterization_output(
        "cause_pending", codes=("awaiting_settlement_evidence",), transition="option_leg_closed",
    )),
    (299, _characterization_output(
        "cause_pending", codes=("awaiting_settlement_evidence",), transition="option_leg_closed",
    )),
    ("300", _characterization_output(
        "resolved", close_reason="expiration_no_settlement", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    )),
    (301, _characterization_output(
        "resolved", close_reason="expiration_no_settlement", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    )),
], ids=["before-pairing", "at-pairing", "before-deadline", "at-deadline", "after-deadline"])
def test_resolve_characterization_expiration_time_boundaries(now, expected) -> None:
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(
            observation_complete=True, broker_option_position_absent=True,
            projection_matches_frozen_remaining=True, no_stock_settlement=True, no_normal_order=True,
        ),
        _timing(settlement_style=" PHYSICAL "),
        now,
    )

    assert asdict(decision) == expected


@pytest.mark.parametrize(("target_overrides", "evidence_overrides"), [
    ({}, {"observation_complete": False}),
    ({}, {"broker_option_position_absent": False}),
    ({}, {"projection_matches_frozen_remaining": False}),
    ({"reservation_exclusive": False}, {}),
    ({"competing_effective_consumption": True}, {}),
    ({}, {"no_stock_settlement": False}),
    ({}, {"no_normal_order": False}),
], ids=["observation", "position", "projection", "reservation", "consumption", "stock", "order"])
def test_resolve_characterization_each_expiration_proof_is_required(target_overrides, evidence_overrides) -> None:
    decision = resolve_close_reason(
        _characterization_target(**target_overrides),
        _characterization_evidence(**{
            "observation_complete": True,
            "broker_option_position_absent": True,
            "projection_matches_frozen_remaining": True,
            "no_stock_settlement": True,
            "no_normal_order": True,
            **evidence_overrides,
        }),
        _timing(),
        300,
    )

    assert asdict(decision) == _characterization_output(
        "needs_review", codes=("settlement_observation_incomplete",), transition="needs_review",
    )


@pytest.mark.parametrize(("timing", "now", "expected"), [
    (_timing(pairing_until_ms=300, settlement_deadline_ms=200), 250, _characterization_output(
        "cause_pending", codes=("awaiting_out_of_order_pair",),
    )),
    (_timing(pairing_until_ms=300, settlement_deadline_ms=300), 300, _characterization_output(
        "needs_review", codes=("settlement_observation_incomplete",), transition="needs_review",
    )),
    (_timing(settlement_deadline_ms="invalid"), 199, _characterization_output(
        "cause_pending", codes=("awaiting_out_of_order_pair",),
    )),
], ids=["pairing-checked-before-deadline", "coincident-boundaries", "deadline-not-read-before-pairing"])
def test_resolve_characterization_wait_check_order(timing, now, expected) -> None:
    decision = resolve_close_reason(
        _characterization_target(), _characterization_evidence(), timing, now,
    )

    assert asdict(decision) == expected


@pytest.mark.parametrize(("stock_contracts", "exception_type"), [
    (None, TypeError), ("1.0", ValueError), ("bad", ValueError),
    (float("nan"), ValueError), (float("inf"), OverflowError),
], ids=["none", "decimal-string", "text", "nan", "inf"])
def test_resolve_characterization_stock_conversion_exceptions_precede_conflicts(
    stock_contracts, exception_type,
) -> None:
    with pytest.raises(exception_type) as caught:
        resolve_close_reason(
            _characterization_target(),
            _characterization_evidence(
                option_close_present=False, stock_contracts=stock_contracts, projection_drift=True,
            ),
            None,
            "invalid",
        )

    assert type(caught.value) is exception_type


@pytest.mark.parametrize("stock_contracts", [True, 1.9, " 1 "], ids=["bool", "fraction", "padded-string"])
def test_resolve_characterization_stock_int_coercion(stock_contracts) -> None:
    # The typed input is normally an int. Freeze the existing coercion at this
    # public boundary too; this refactor must not silently add stricter checks.
    decision = resolve_close_reason(
        _characterization_target(),
        _characterization_evidence(stock_match_status="partial", stock_contracts=stock_contracts),
        None,
        "invalid",
    )

    assert asdict(decision) == _characterization_output(
        "partially_resolved", close_reason="assignment", contracts=1,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="option_leg_closed",
    )


@pytest.mark.parametrize(("evidence_overrides", "timing", "now", "exception_type"), [
    pytest.param(
        {"option_close_price": 1, "exact_normal_order": True, "exact_normal_close_deal": True,
         "option_execution_time_ms": "bad"},
        _timing(last_trade_cutoff_ms=None), 100, ValueError, id="execution-before-cutoff",
    ),
    pytest.param(
        {"option_close_price": 1, "exact_normal_order": True, "exact_normal_close_deal": True},
        _timing(last_trade_cutoff_ms=None), 100, TypeError, id="cutoff-conversion",
    ),
    pytest.param({}, _timing(pairing_until_ms=None), "bad", ValueError, id="now-before-pairing"),
    pytest.param({}, _timing(pairing_until_ms=None), 100, TypeError, id="pairing-conversion"),
    pytest.param({}, _timing(settlement_deadline_ms=None), 200, TypeError, id="deadline-conversion"),
    pytest.param(
        {"stock_match_status": "full", "stock_contracts": 3, "proposed_allocations": (None,)},
        None, "bad", TypeError, id="resolved-allocation-copy",
    ),
    pytest.param(
        {"option_close_present": False, "evidence_ids": None},
        None, "bad", TypeError, id="evidence-id-normalization-even-when-not-started",
    ),
])
def test_resolve_characterization_conversion_exceptions(evidence_overrides, timing, now, exception_type) -> None:
    with pytest.raises(exception_type) as caught:
        resolve_close_reason(
            _characterization_target(), _characterization_evidence(**evidence_overrides), timing, now,
        )

    assert type(caught.value) is exception_type


@pytest.mark.parametrize(("remaining", "evidence_overrides", "exception_type"), [
    ("2.0", {"option_close_present": False}, ValueError),
    ("2", {"stock_match_status": "full", "stock_contracts": 2,
           "option_close_price": 1, "exact_normal_order": True, "exact_normal_close_deal": True}, TypeError),
], ids=["remaining-int-conversion", "trade-raw-remaining-sum"])
def test_resolve_characterization_remaining_conversion_exceptions(remaining, evidence_overrides, exception_type) -> None:
    with pytest.raises(exception_type) as caught:
        resolve_close_reason(
            _target(frozen_preterminal_remaining_by_lot={"lot-1": remaining}),
            _characterization_evidence(**evidence_overrides),
            _timing(),
            100,
        )

    assert type(caught.value) is exception_type


def test_resolve_characterization_decision_copies_allocations_and_preserves_inputs() -> None:
    target = _characterization_target()
    evidence = _characterization_evidence(stock_match_status="full", stock_contracts=3)
    before_target = deepcopy(target)
    before_evidence = deepcopy(evidence)

    decision = resolve_close_reason(target, evidence, None, "invalid")

    assert asdict(decision) == _characterization_output(
        "resolved", close_reason="assignment", contracts=3,
        allocations=_CHARACTERIZATION_ALLOCATIONS, transition="resolution_confirmed",
    )
    assert target == before_target
    assert evidence == before_evidence
    for output_allocation, input_allocation in zip(decision.proposed_allocations, evidence.proposed_allocations):
        assert output_allocation is not input_allocation
    decision.proposed_allocations[0]["contracts_allocated"] = 999
    assert evidence == before_evidence
