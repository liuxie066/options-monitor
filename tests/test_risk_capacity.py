from __future__ import annotations

from copy import deepcopy
from hashlib import sha256

import pytest

from domain.domain.decision_state_fingerprint import (
    DecisionStateNormalizationError,
    canonical_json_bytes,
)
from domain.domain.risk_capacity import (
    allocate_opening_share_capacity,
    allocate_portfolio_capacity_shadow,
    allocate_wheel_put_cash_capacity,
    compute_sell_call_share_capacity,
    compute_sell_put_cash_capacity,
    compute_sell_put_effective_cash,
    compute_short_call_locked_shares,
    compute_short_put_cash_secured,
    revalidate_opening_share_coverage,
    withdraw_opening_share_capacity_grants,
)


def _pool(
    shares_eligible: int,
    shares_locked: int,
    shares_reserved: int,
) -> dict[str, object]:
    return {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": shares_eligible,
        "shares_locked": shares_locked,
        "shares_reserved": shares_reserved,
    }


def _claim(
    claim_id: str,
    strategy_family: str,
    requested_contracts: object,
) -> dict[str, object]:
    return {
        "claim_id": claim_id,
        "strategy_family": strategy_family,
        "account": "lx",
        "symbol": "NVDA",
        "requested_contracts": requested_contracts,
        "multiplier": 100,
    }


def _wheel_lot_claim(
    claim_id: str,
    stock_lot_id: str,
    assignment_at_ms: int,
) -> dict[str, object]:
    return {
        "claim_id": claim_id,
        "strategy_family": "wheel",
        "account": "lx",
        "symbol": "NVDA",
        "stock_lot_id": stock_lot_id,
        "assignment_at_ms": assignment_at_ms,
        "requested_contracts": 1,
        "multiplier": 100,
    }


def _no_fx(_amount: object, _source: object, _target: object) -> None:
    return None




def _effective_cash(**overrides: object):
    kwargs: dict[str, object] = {
        "cash_by_currency": {"USD": 20_000, "CNY": 70_000},
        "cash_secured_by_currency": {"USD": 2_000},
        "native_currency": "USD",
        "convert_currency": _no_fx,
    }
    kwargs.update(overrides)
    return compute_sell_put_effective_cash(**kwargs)


def _cash_fact() -> dict[str, object]:
    return {
        "account": "lx",
        "status": "available",
        "cash_authority": {"status": "available", "logical_account": "lx"},
        "cash_authority_hash": "authority-1",
        "cash_by_currency": {"USD": 30_000},
        "cash_secured_by_currency": {},
        "fx_snapshot": {"rates": {}},
    }


def _ordinary_put_claim(claim_id: str, strike: float) -> dict[str, object]:
    return {
        "claim_id": claim_id,
        "account": "lx",
        "currency": "USD",
        "strike": strike,
        "multiplier": 100,
        "requested_contracts": 1,
    }


def _wheel_put_claim(claim_id: str, wheel_branch_id: str, strike: float) -> dict[str, object]:
    return {
        "claim_id": claim_id,
        "wheel_branch_id": wheel_branch_id,
        "direction": "put",
        "account": "lx",
        "currency": "USD",
        "strike": strike,
        "multiplier": 100,
        "requested_contracts": 1,
    }




def test_opening_share_capacity_prioritizes_wheel_and_grants_whole_contracts() -> None:
    allocations = allocate_opening_share_capacity(
        [_pool(300, 100, 0)],
        [
            _claim("cc", "covered_call", 2),
            _wheel_lot_claim("wheel", "stock-1", 1),
        ],
    )

    assert allocations[0]["granted_contracts"] == 1
    assert allocations[0]["allocation_reason"] == "share_capacity_partially_supported"
    assert allocations[1]["granted_contracts"] == 1
    assert allocations[1]["capacity_before"] == 200


def test_withdraw_opening_share_capacity_grant_replays_real_order_without_regrant() -> None:
    allocations = allocate_opening_share_capacity(
        [_pool(300, 0, 100)],
        [
            _claim("covered_call:NVDA", "covered_call", 1),
            _wheel_lot_claim("wheel:late", "late", 2),
            _wheel_lot_claim("wheel:early", "early", 1),
        ],
    )

    withdrawn = withdraw_opening_share_capacity_grants(
        allocations,
        {"wheel:early"},
    )
    by_claim = {row["claim_id"]: row for row in withdrawn}

    assert [row["claim_id"] for row in withdrawn] == [
        "covered_call:NVDA",
        "wheel:late",
        "wheel:early",
    ]
    assert (
        by_claim["wheel:early"]["granted_contracts"],
        by_claim["wheel:early"]["capacity_before"],
        by_claim["wheel:early"]["capacity_after"],
    ) == (0, 200, 200)
    assert (
        by_claim["wheel:late"]["granted_contracts"],
        by_claim["wheel:late"]["capacity_before"],
        by_claim["wheel:late"]["capacity_after"],
    ) == (1, 200, 100)
    assert (
        by_claim["covered_call:NVDA"]["granted_contracts"],
        by_claim["covered_call:NVDA"]["capacity_before"],
        by_claim["covered_call:NVDA"]["capacity_after"],
    ) == (0, 100, 100)
    assert by_claim["wheel:early"]["allocation_reason"] == (
        "wheel_capacity_grant_candidate_rejected"
    )


def test_opening_share_capacity_fails_closed_when_existing_coverage_is_excessive() -> None:
    result = allocate_opening_share_capacity(
        [_pool(100, 200, 0)],
        [_claim("wheel", "wheel", 1)],
    )[0]

    assert result["granted_contracts"] == 0
    assert result["allocation_reason"] == "share_capacity_oversubscribed"
    assert result["risk_level"] == "high"


def test_opening_share_capacity_invalid_claim_blocks_its_whole_pool() -> None:
    allocations = allocate_opening_share_capacity(
        [_pool(200, 0, 0)],
        [
            _claim("broken", "wheel", "bad"),
            _claim("valid", "covered_call", 1),
        ],
    )

    assert allocations[0]["allocation_reason"] == "share_capacity_claim_invalid"
    assert allocations[1]["allocation_reason"] == "share_capacity_pool_invalid"
    assert allocations[1]["granted_contracts"] == 0


def test_opening_share_capacity_duplicate_claim_identity_blocks_pool() -> None:
    allocations = allocate_opening_share_capacity(
        [_pool(200, 0, 0)],
        [
            _claim("duplicate", family, 1)
            for family in ("wheel", "covered_call")
        ],
    )

    assert {row["allocation_reason"] for row in allocations} == {
        "share_capacity_claim_invalid"
    }
    assert {row["granted_contracts"] for row in allocations} == {0}


def test_portfolio_capacity_shadow_allocates_in_existing_order_without_optimizer() -> None:
    rows = [
        {"account": "lx", "symbol": "NVDA", "strategy_family": "sell_put", "cash_free_cny": 10_000, "cash_required_cny": 6_000},
        {"account": "lx", "symbol": "NVDA", "strategy_family": "sell_put", "cash_free_cny": 10_000, "cash_required_cny": 5_000},
        {"account": "lx", "symbol": "PDD", "strategy_family": "sell_put", "cash_free_cny": 10_000, "cash_required_cny": 5_000},
        {"account": "lx", "symbol": "NVDA", "strategy_family": "covered_call", "shares_available_for_cover": 200, "multiplier": 100},
        {"account": "lx", "symbol": "NVDA", "strategy_family": "covered_call", "shares_available_for_cover": 200, "multiplier": 100},
    ]

    allocated = allocate_portfolio_capacity_shadow(rows)

    assert [row["allocation_status"] for row in allocated] == [
        "allocated",
        "alternative_not_allocated",
        "capacity_blocked",
        "allocated",
        "alternative_not_allocated",
    ]
    assert allocated[0]["capacity_after"] == 4_000
    assert allocated[2]["capacity_before"] == 4_000
    assert allocated[3]["capacity_after"] == 100
    assert "allocation_status" not in rows[0]


def test_portfolio_capacity_shadow_fails_closed_on_inconsistent_pool() -> None:
    allocated = allocate_portfolio_capacity_shadow(
        [
            {"account": "lx", "symbol": "NVDA", "strategy_family": "sell_put", "cash_free_cny": 10_000, "cash_required_cny": 5_000},
            {"account": "lx", "symbol": "PDD", "strategy_family": "sell_put", "cash_free_cny": 9_000, "cash_required_cny": 5_000},
        ]
    )

    assert {row["allocation_status"] for row in allocated} == {"not_evaluable"}
    assert {row["allocation_reason"] for row in allocated} == {"capacity_pool_missing_or_inconsistent"}




def test_sell_put_cash_capacity_prefers_base_cny_over_total_cny() -> None:
    capacity = compute_sell_put_cash_capacity(
        cash_required_cny=20_000,
        cash_free_cny=15_000,
        cash_free_total_cny=50_000,
    )

    assert not capacity.accepted
    assert capacity.basis == "base_cny"
    assert capacity.reason == "base_cny_cash_insufficient"


def test_sell_put_cash_capacity_uses_total_cny_fallback() -> None:
    capacity = compute_sell_put_cash_capacity(
        cash_required_cny=20_000,
        cash_free_cny=None,
        cash_free_total_cny=50_000,
    )

    assert capacity.accepted
    assert capacity.basis == "total_cny"
    assert capacity.cash_free == 50_000


def test_sell_put_cash_capacity_fails_closed_when_basis_missing() -> None:
    capacity = compute_sell_put_cash_capacity(cash_required_cny=20_000)

    assert not capacity.accepted
    assert capacity.basis is None
    assert capacity.reason == "cash_basis_missing"


def test_sell_put_effective_cash_uses_positive_foreign_cash_without_haircut() -> None:
    rates = {("CNY", "USD"): 1.0 / 7.0}
    result = _effective_cash(
        cash_by_currency={"USD": 10_000, "CNY": 70_000},
        cash_secured_by_currency={"USD": 2_000, "CNY": 7_000},
        convert_currency=lambda amount, source, target: amount * rates[(source, target)],
    )

    assert result.available
    assert result.cash_free == 17_000
    assert result.reason == "cash_supported_by_same_currency_then_fx"




def test_sell_put_effective_cash_marks_stale_fx_while_keeping_native_cash() -> None:
    result = _effective_cash(fx_status="unavailable_stale")

    assert result.available
    assert result.cash_free == 18_000
    assert result.reason == "known_cash_only_cross_currency_fx_stale:CNY"


def test_sell_put_effective_cash_blocks_when_missing_fx_is_needed() -> None:
    result = _effective_cash(cash_required_native=20_000)

    assert not result.available
    assert result.cash_free is None
    assert result.reason == "cross_currency_cash_fx_unavailable:CNY"






def test_sell_put_effective_cash_fails_when_foreign_lock_fx_is_missing() -> None:
    result = _effective_cash(
        cash_by_currency={"USD": 20_000, "HKD": 1_000},
        cash_secured_by_currency={"HKD": 8_800},
        cash_required_native=10_000,
    )

    assert not result.available
    assert result.cash_free is None
    assert result.reason == "cross_currency_secured_cash_fx_unavailable:HKD->USD"






def test_sell_call_share_capacity_uses_lower_of_total_and_can_sell() -> None:
    capacity = compute_sell_call_share_capacity(
        shares_total=600,
        shares_can_sell=520,
        shares_locked=20,
        multiplier=500,
    )

    assert capacity.accepted
    assert capacity.shares_eligible == 520
    assert capacity.shares_available_for_cover == 500
    assert capacity.covered_contracts_available == 1


def test_sell_call_share_capacity_fails_when_lock_exceeds_eligible_shares() -> None:
    capacity = compute_sell_call_share_capacity(
        shares_total=600,
        shares_can_sell=100,
        shares_locked=200,
        multiplier=100,
    )

    assert not capacity.accepted
    assert capacity.reason == "locked_shares_exceed_eligible_underlying"


def test_sell_call_share_capacity_requires_integral_multiplier() -> None:
    capacity = compute_sell_call_share_capacity(
        shares_total=600,
        shares_can_sell=600,
        multiplier=99.5,
    )

    assert not capacity.accepted
    assert capacity.reason == "invalid_multiplier"


def test_short_call_locked_shares_derives_from_multiplier() -> None:
    assert compute_short_call_locked_shares(contracts_open=2, multiplier=500) == 1000


def test_short_call_locked_shares_does_not_guess_default_multiplier() -> None:
    assert compute_short_call_locked_shares(contracts_open=2) is None


def test_short_call_locked_shares_scales_partial_close() -> None:
    locked = compute_short_call_locked_shares(
        contracts_open=1,
        contracts_total=4,
        underlying_share_locked=2000,
    )

    assert locked == 500


def test_short_call_locked_shares_zero_open_contracts_release_explicit_lock() -> None:
    assert compute_short_call_locked_shares(
        contracts_open=0,
        underlying_share_locked=2000,
    ) == 0


def test_short_put_cash_secured_derives_from_strike_multiplier() -> None:
    cash_secured = compute_short_put_cash_secured(
        contracts_open=1,
        strike=480,
        multiplier=500,
    )

    assert cash_secured == 240_000.0


def test_short_put_cash_secured_does_not_guess_missing_multiplier() -> None:
    assert compute_short_put_cash_secured(contracts_open=1, strike=480) is None


def test_short_put_cash_secured_scales_partial_close_after_deriving() -> None:
    cash_secured = compute_short_put_cash_secured(
        contracts_open=1,
        contracts_total=4,
        strike=100,
        multiplier=100,
    )

    assert cash_secured == 10_000.0


def test_short_put_cash_secured_zero_open_contracts_release_explicit_cash() -> None:
    assert compute_short_put_cash_secured(
        contracts_open=0,
        cash_secured_amount=40_000,
    ) == 0.0








def test_revalidate_opening_share_coverage_scales_the_lock_for_legacy_flat_lots() -> None:
    """A legacy flat lot carries the opened total in ``contracts``.

    Without the ``contracts`` fallback the revalidator reads
    ``contracts_total`` as 0 and returns the whole unscaled
    ``underlying_share_locked`` for a partially closed lot, inflating the
    lock. With it, the lock scales by the open share of the opened total and
    matches the same lot stored converged.
    """
    coverage_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": 1000,
        "shares_locked": 0,
        "shares_reserved": 0,
    }
    legacy_lot = {
        "fields": {
            "account": "lx",
            "symbol": "NVDA",
            "option_type": "call",
            "side": "short",
            "status": "open",
            "contracts": 2,
            "contracts_open": 1,
            "multiplier": 100,
            "underlying_share_locked": 200,
        }
    }
    converged_lot = {
        "fields": {
            "contract_key": {
                "broker": "futu",
                "account": "lx",
                "underlying_symbol": "NVDA",
                "option_type": "call",
                "strike": "100",
                "expiration_ymd": "2026-06-19",
                "asset_type": "option",
            },
            "position_side": "short",
            "status": "open",
            "contracts_opened": 2,
            "contracts_open": 1,
            "multiplier": 100,
            "underlying_share_locked": 200,
        }
    }

    legacy = revalidate_opening_share_coverage(
        coverage_fact, [legacy_lot], [], account="lx", symbol="NVDA"
    )
    converged = revalidate_opening_share_coverage(
        coverage_fact, [converged_lot], [], account="lx", symbol="NVDA"
    )

    assert legacy["status"] == "available"
    assert converged["status"] == "available"
    assert legacy["shares_locked"] == converged["shares_locked"] == 100


# Frozen share-revalidation behavior through the public entry point. These
# expectations describe compatibility, including permissive legacy coercions;
# they do not prescribe new validation rules for a later refactor.
def _share_revalidation_fact(**overrides):
    return {
        "account": " LX ",
        "symbol": " nvda ",
        "status": " AVAILABLE ",
        "reason": "previous-observation",
        "shares_eligible": 1000,
        "shares_locked": 0,
        "shares_reserved": 0,
        "shares_available_for_cover": 999,
        "capacity_identity_hash": " prior-identity ",
        "source_evidence": {"ids": ["frozen-observation"]},
        **overrides,
    }


def _share_revalidation_lot(**overrides):
    return {
        "account": " LX ", "symbol": " nvda ", "option_type": " CALL ",
        "side": " SHORT ", "status": "open", "contracts_open": 2,
        "multiplier": 100,
        **overrides,
    }


def _share_revalidation_batch(**overrides):
    return {
        "account": " LX ", "symbol": " nvda ", "lifecycle_status": "active",
        "active_intent_reserved_shares": 50,
        **overrides,
    }


def _observe_share_revalidation(fact, lots, batches):
    original = deepcopy((fact, lots, batches))
    try:
        return revalidate_opening_share_coverage(
            fact, lots, batches, account=" lX ", symbol=" NvDa ",
        )
    finally:
        # Also enforce immutability on early returns and propagated exceptions.
        assert (fact, lots, batches) == original


def _share_revalidation_result(fact, *, locked=0, reserved=0, available=1000,
                               identity="prior-identity", status="available", reason=None):
    return {
        **fact,
        "status": status,
        "reason": reason,
        "shares_locked": locked,
        "shares_reserved": reserved,
        "shares_available_for_cover": available,
        "capacity_identity_hash": identity,
    }


def _share_revalidation_identity(*, eligible=1000, locked=0, reserved=0, prior="prior-identity"):
    # The expected payload is independent of the observed return value. Reuse
    # only the existing canonical wire-format contract, not capacity helpers.
    return sha256(canonical_json_bytes({
        "prior_capacity_identity_hash": prior,
        "account": "lx",
        "symbol": "NVDA",
        "shares_eligible": eligible,
        "shares_locked": locked,
        "shares_reserved": reserved,
    })).hexdigest()


@pytest.mark.parametrize("change", [
    pytest.param({"account": "other"}, id="wrong-account"),
    pytest.param({"symbol": "TSLA"}, id="wrong-symbol"),
    pytest.param({"status": "unavailable"}, id="unavailable"),
    pytest.param({"status": None}, id="missing-status"),
])
def test_share_revalidation_characterization_invalid_fact_precedes_rows(change):
    fact = _share_revalidation_fact(**change)
    assert _observe_share_revalidation(fact, [None], [None]) == {
        **fact, "status": "unavailable", "reason": "coverage_fact_invalid",
    }


@pytest.mark.parametrize("fact", [None, {}], ids=["none", "empty"])
def test_share_revalidation_characterization_empty_fact(fact):
    assert _observe_share_revalidation(fact, [None], [None]) == {
        "status": "unavailable", "reason": "coverage_fact_invalid",
    }


@pytest.mark.parametrize(("change", "locked"), [
    pytest.param({}, 200, id="flat"),
    pytest.param({"fields": None}, 200, id="nonmapping-fields-falls-back"),
    pytest.param({"fields": []}, 200, id="list-fields-falls-back"),
    pytest.param({"fields": {}}, 0, id="empty-mapping-hides-outer-fields"),
    pytest.param({"contract_key": "legacy"}, 200, id="nonmapping-key-falls-back"),
    pytest.param({"contract_key": {"account": "other"}}, 0, id="nested-account-wins"),
    pytest.param({"contract_key": {"underlying_symbol": "TSLA"}}, 0, id="nested-symbol-wins"),
    pytest.param({"contract_key": {"option_type": "put"}}, 0, id="nested-type-wins"),
    pytest.param({"contract_key": {"account": "", "underlying_symbol": None,
                                   "option_type": ""}}, 200, id="empty-nested-falls-back"),
    pytest.param({"contract_key": {"account": " "}}, 0, id="blank-nested-does-not-fall-back"),
    pytest.param({"contract_key": {"account": False}}, 0, id="false-nested-does-not-fall-back"),
    pytest.param({"account": "other"}, 0, id="other-account"),
    pytest.param({"symbol": "TSLA"}, 0, id="other-symbol"),
    pytest.param({"option_type": "put"}, 0, id="put"),
    pytest.param({"side": "long"}, 0, id="long"),
    pytest.param({"position_side": "long"}, 0, id="position-side-wins"),
    pytest.param({"position_side": " SHORT ", "side": "long"}, 200, id="position-side-normalized"),
    pytest.param({"position_side": ""}, 200, id="empty-position-side-falls-back"),
    pytest.param({"position_side": " "}, 0, id="blank-position-side-does-not-fall-back"),
    pytest.param({"status": " CLOSE "}, 0, id="close-excluded"),
    pytest.param({"status": "closed"}, 200, id="closed-is-not-close"),
    pytest.param({"status": None}, 200, id="absent-status-included"),
])
def test_share_revalidation_characterization_lot_adaptation_and_filtering(change, locked):
    fact = _share_revalidation_fact()
    lot = _share_revalidation_lot(**change)
    identity = _share_revalidation_identity(locked=200) if locked else "prior-identity"
    assert _observe_share_revalidation(fact, [lot], []) == _share_revalidation_result(
        fact, locked=locked, available=1000 - locked, identity=identity,
    )


def test_share_revalidation_characterization_nested_fields_override_outer_and_sum_all_owners():
    fact = _share_revalidation_fact()
    nested = {
        "account": "other", "symbol": "TSLA", "option_type": "put", "side": "long",
        "fields": _share_revalidation_lot(
            account="other", symbol="TSLA", option_type="put", side="long",
            contract_key={"account": " LX ", "underlying_symbol": " nvda ", "option_type": " CALL "},
            position_side="short", multiplier=50,
        ),
    }
    lots = [nested, _share_revalidation_lot(strategy="wheel"),
            _share_revalidation_lot(strategy=None, contracts_open=1)]
    batches = [_share_revalidation_batch(), _share_revalidation_batch(active_intent_reserved_shares=25)]
    assert _observe_share_revalidation(fact, lots, batches) == _share_revalidation_result(
        fact, locked=400, reserved=75, available=525,
        identity=_share_revalidation_identity(locked=400, reserved=75),
    )


@pytest.mark.parametrize(("change", "locked"), [
    pytest.param({"underlying_share_locked": 600, "contracts_opened": 4}, 300, id="partial-explicit-lock"),
    pytest.param({"underlying_share_locked": 600, "contracts": 4}, 300, id="legacy-total"),
    pytest.param({"underlying_share_locked": 600, "contracts_opened": 4,
                  "contracts": 8}, 300, id="opened-total-precedes-contracts"),
    pytest.param({"underlying_share_locked": 600, "contracts_opened": 0,
                  "contracts": 4}, 300, id="zero-total-falls-back"),
    pytest.param({"underlying_share_locked": 600, "contracts_opened": 1}, 600, id="no-scale-above-total"),
    pytest.param({"underlying_share_locked": 600}, 600, id="no-total-no-scale"),
    pytest.param({"underlying_share_locked": 0, "multiplier": None}, 0, id="zero-lock-is-evidence"),
    pytest.param({"underlying_share_locked": -5, "multiplier": None}, 0, id="negative-lock-clamped"),
    pytest.param({"underlying_share_locked": 101, "contracts_opened": 3}, 67, id="fractional-lock-truncated"),
    pytest.param({"underlying_share_locked": "bad"}, 200, id="invalid-lock-uses-multiplier"),
    pytest.param({"contracts_open": None, "contracts_opened": 4,
                  "multiplier": None}, 0, id="explicit-none-open-does-not-fall-back"),
    pytest.param({"contracts_open": 0, "underlying_share_locked": 600,
                  "multiplier": None}, 0, id="zero-open-releases-lock"),
    pytest.param({"contracts_open": -1}, 0, id="negative-open-clamped"),
    pytest.param({"contracts_open": "bad"}, 0, id="invalid-open-coerced-to-zero"),
    pytest.param({"contracts_open": "2.9"}, 200, id="fractional-open-truncated"),
])
def test_share_revalidation_characterization_lock_calculation(change, locked):
    fact = _share_revalidation_fact()
    identity = _share_revalidation_identity(locked=locked) if locked else "prior-identity"
    assert _observe_share_revalidation(fact, [_share_revalidation_lot(**change)], []) == (
        _share_revalidation_result(fact, locked=locked, available=1000 - locked, identity=identity)
    )


def test_share_revalidation_characterization_missing_open_uses_opened_but_not_legacy_total():
    fact = _share_revalidation_fact()
    lot = _share_revalidation_lot(contracts_opened=3)
    del lot["contracts_open"]
    legacy = _share_revalidation_lot(contracts=9, multiplier=None)
    del legacy["contracts_open"]
    assert _observe_share_revalidation(fact, [lot, legacy], []) == _share_revalidation_result(
        fact, locked=300, available=700, identity=_share_revalidation_identity(locked=300),
    )


@pytest.mark.parametrize(("change", "reserved"), [
    pytest.param({}, 50, id="matching-active"),
    pytest.param({"active_intent_reserved_shares": "50.0"}, 50, id="integral-string"),
    pytest.param({"account": "other", "active_intent_reserved_shares": None}, 0, id="other-account-invalid-ignored"),
    pytest.param({"symbol": "TSLA", "active_intent_reserved_shares": None}, 0, id="other-symbol-invalid-ignored"),
    pytest.param({"lifecycle_status": "inactive", "active_intent_reserved_shares": None}, 0, id="inactive-invalid-ignored"),
    pytest.param({"lifecycle_status": "ACTIVE"}, 0, id="lifecycle-case-sensitive"),
    pytest.param({"lifecycle_status": " active "}, 0, id="lifecycle-not-trimmed"),
    pytest.param({"lifecycle_status": None}, 0, id="missing-lifecycle"),
])
def test_share_revalidation_characterization_wheel_filtering(change, reserved):
    fact = _share_revalidation_fact()
    identity = _share_revalidation_identity(reserved=reserved) if reserved else "prior-identity"
    assert _observe_share_revalidation(fact, [], [_share_revalidation_batch(**change)]) == (
        _share_revalidation_result(fact, reserved=reserved, available=1000 - reserved, identity=identity)
    )


def test_share_revalidation_characterization_missing_reservation_defaults_to_zero():
    fact = _share_revalidation_fact()
    batch = _share_revalidation_batch()
    del batch["active_intent_reserved_shares"]
    assert _observe_share_revalidation(fact, [], [batch]) == _share_revalidation_result(fact)


@pytest.mark.parametrize("reserved", [None, True, -1, "100.5", "bad", float("inf")],
                         ids=["none", "boolean", "negative", "fractional", "nonnumeric", "infinite"])
def test_share_revalidation_characterization_invalid_reservation_precedes_eligible(reserved):
    fact = _share_revalidation_fact(shares_eligible="bad")
    assert _observe_share_revalidation(
        fact, [_share_revalidation_lot()],
        [_share_revalidation_batch(active_intent_reserved_shares=reserved), None],
    ) == {**fact, "status": "unavailable", "reason": "wheel_intent_reserved_shares_invalid"}


@pytest.mark.parametrize("multiplier", [None, "bad", 0, 1.5],
                         ids=["missing", "nonnumeric", "zero", "fractional"])
def test_share_revalidation_characterization_missing_lock_basis_precedes_wheel(multiplier):
    fact = _share_revalidation_fact(shares_eligible="bad")
    assert _observe_share_revalidation(
        fact, [_share_revalidation_lot(), _share_revalidation_lot(multiplier=multiplier), None],
        [_share_revalidation_batch(active_intent_reserved_shares=None)],
    ) == {**fact, "status": "unavailable", "reason": "short_call_locked_shares_basis_missing"}


@pytest.mark.parametrize(("change", "eligible", "available", "status", "reason"), [
    pytest.param({}, 1000, 750, "available", None, id="explicit-eligible-overrides-stale-available"),
    pytest.param({"shares_eligible": None, "shares_available_for_cover": "850",
                  "shares_locked": "100", "shares_reserved": "50"},
                 1000, 750, "available", None, id="legacy-none-eligible-reconstructed"),
    pytest.param({"shares_eligible": "1000", "shares_locked": None, "shares_reserved": ""},
                 1000, 750, "available", None, id="numeric-strings-and-empty-priors"),
    pytest.param({"shares_locked": [], "shares_reserved": []},
                 1000, 750, "available", None, id="falsey-priors-treated-as-zero"),
    pytest.param({"shares_locked": -100, "shares_reserved": -50},
                 1000, 750, "available", None, id="negative-priors-do-not-reject-current-capacity"),
    pytest.param({"shares_eligible": 1000.9}, 1000, 750, "available", None, id="eligible-int-truncation"),
    pytest.param({"shares_eligible": 250}, 250, 0, "available", None, id="exactly-covered"),
    pytest.param({"shares_eligible": 249}, 249, 0, "unavailable", "share_capacity_oversubscribed", id="combined-overbooked"),
    pytest.param({"shares_eligible": -1}, -1, 0, "unavailable", "share_capacity_oversubscribed", id="negative-eligible"),
])
def test_share_revalidation_characterization_eligible_and_capacity(change, eligible, available, status, reason):
    fact = _share_revalidation_fact(**change)
    assert _observe_share_revalidation(
        fact, [_share_revalidation_lot()], [_share_revalidation_batch()],
    ) == _share_revalidation_result(
        fact, locked=200, reserved=50, available=available, status=status, reason=reason,
        identity=_share_revalidation_identity(eligible=eligible, locked=200, reserved=50),
    )


def test_share_revalidation_characterization_absent_eligible_is_not_added_to_output():
    fact = _share_revalidation_fact(shares_available_for_cover=850, shares_locked=100, shares_reserved=50)
    del fact["shares_eligible"]
    assert _observe_share_revalidation(
        fact, [_share_revalidation_lot()], [_share_revalidation_batch()],
    ) == _share_revalidation_result(
        fact, locked=200, reserved=50, available=750,
        identity=_share_revalidation_identity(locked=200, reserved=50),
    )


@pytest.mark.parametrize("change", [
    pytest.param({"shares_locked": "bad"}, id="invalid-prior-locked-even-with-explicit-eligible"),
    pytest.param({"shares_reserved": [1]}, id="invalid-prior-reserved-even-with-explicit-eligible"),
    pytest.param({"shares_eligible": "1000.5"}, id="fractional-eligible-string"),
    pytest.param({"shares_eligible": []}, id="eligible-type"),
    pytest.param({"shares_eligible": None, "shares_available_for_cover": None}, id="missing-legacy-basis"),
    pytest.param({"shares_eligible": None, "shares_available_for_cover": "bad"}, id="invalid-legacy-basis"),
    pytest.param({"shares_locked": "bad", "shares_reserved": float("inf")}, id="prior-locked-checked-first"),
])
def test_share_revalidation_characterization_invalid_eligible_preserves_original_fact(change):
    fact = _share_revalidation_fact(**change)
    assert _observe_share_revalidation(
        fact, [_share_revalidation_lot()], [_share_revalidation_batch()],
    ) == {**fact, "status": "unavailable", "reason": "shares_eligible_invalid"}


@pytest.mark.parametrize(("prior_locked", "prior_reserved", "identity"), [
    pytest.param(200, 50, "prior-identity", id="unchanged-prior-identity-trimmed"),
    pytest.param(0, 50, None, id="locked-changed"),
    pytest.param(200, 0, None, id="reserved-changed"),
    pytest.param(250, 0, None, id="same-total-redistributed"),
])
def test_share_revalidation_characterization_identity_and_replay(prior_locked, prior_reserved, identity):
    fact = _share_revalidation_fact(shares_locked=prior_locked, shares_reserved=prior_reserved)
    # Frozen digest for normalized lx/NVDA, eligible=1000, locked=200,
    # reserved=50 and prior="prior-identity". Anchor the wire-format expectation
    # as well as the complete identity payload used by the other scenarios.
    expected_identity = identity or "00d1211b825ac923656fc577151afeca43de038a5b098d8c0bb10de4b6727e27"
    lots, batches = [_share_revalidation_lot()], [_share_revalidation_batch()]
    expected = _share_revalidation_result(
        fact, locked=200, reserved=50, available=750, identity=expected_identity,
    )
    assert _observe_share_revalidation(fact, lots, batches) == expected
    assert _observe_share_revalidation(expected, lots, batches) == expected


@pytest.mark.parametrize("locked", [0, 200], ids=["unchanged", "changed"])
def test_share_revalidation_characterization_missing_prior_fields_and_zero_capacity(locked):
    fact = {"account": "lx", "symbol": "NVDA", "status": "available", "shares_eligible": 0}
    lots = [_share_revalidation_lot()] if locked else []
    assert _observe_share_revalidation(fact, lots, []) == _share_revalidation_result(
        fact, locked=locked, available=0,
        identity=_share_revalidation_identity(eligible=0, locked=locked, prior="") if locked else "",
        status="unavailable" if locked else "available",
        reason="share_capacity_oversubscribed" if locked else None,
    )


def test_share_revalidation_characterization_row_order_preserves_complete_result():
    fact = _share_revalidation_fact()
    lots = [_share_revalidation_lot(), _share_revalidation_lot(contracts_open=1, multiplier=50)]
    batches = [_share_revalidation_batch(), _share_revalidation_batch(active_intent_reserved_shares=25)]
    expected = _share_revalidation_result(
        fact, locked=250, reserved=75, available=675,
        identity=_share_revalidation_identity(locked=250, reserved=75),
    )
    assert _observe_share_revalidation(fact, lots, batches) == expected
    assert _observe_share_revalidation(fact, lots[::-1], batches[::-1]) == expected


@pytest.mark.parametrize("prior", [None, "", "   "], ids=["none", "empty", "blank"])
@pytest.mark.parametrize("locked", [0, 200], ids=["unchanged", "changed"])
def test_share_revalidation_characterization_empty_identity(prior, locked):
    fact = _share_revalidation_fact(capacity_identity_hash=prior)
    lots = [_share_revalidation_lot()] if locked else []
    assert _observe_share_revalidation(fact, lots, []) == _share_revalidation_result(
        fact, locked=locked, available=1000 - locked,
        identity=_share_revalidation_identity(locked=locked, prior="") if locked else "",
    )


@pytest.mark.parametrize(("fact_change", "lots", "batches", "exception", "message"), [
    pytest.param({}, [None], [_share_revalidation_batch(active_intent_reserved_shares=None)],
                 AttributeError, "'NoneType' object has no attribute 'get'", id="malformed-lot-before-wheel"),
    pytest.param({}, [_share_revalidation_lot(contracts_open=float("inf"))], [],
                 OverflowError, "cannot convert float infinity to integer", id="open-count-overflow-propagates"),
    pytest.param({}, [_share_revalidation_lot(underlying_share_locked=float("inf"))], [],
                 OverflowError, "cannot convert float infinity to integer", id="explicit-lock-overflow-propagates"),
    pytest.param({}, [_share_revalidation_lot(contracts_open=0, contracts_opened=float("inf"))], [],
                 OverflowError, "cannot convert float infinity to integer", id="total-overflow-even-with-zero-open"),
    pytest.param({"shares_eligible": "bad"}, [], [None, _share_revalidation_batch(active_intent_reserved_shares=None)],
                 AttributeError, "'NoneType' object has no attribute 'get'", id="malformed-wheel-before-invalid-reservation"),
    pytest.param({"shares_locked": float("inf"), "shares_reserved": "bad"}, [], [],
                 OverflowError, "cannot convert float infinity to integer", id="prior-locked-overflow-before-reserved"),
    pytest.param({"shares_reserved": float("inf"), "shares_eligible": "bad"}, [], [],
                 OverflowError, "cannot convert float infinity to integer", id="prior-reserved-overflow-before-eligible"),
    pytest.param({"shares_eligible": float("inf")}, [], [],
                 OverflowError, "cannot convert float infinity to integer", id="eligible-overflow-propagates"),
    pytest.param({"shares_eligible": None, "shares_available_for_cover": float("inf")}, [], [],
                 OverflowError, "cannot convert float infinity to integer", id="legacy-available-overflow-propagates"),
])
def test_share_revalidation_characterization_exception_type_and_order(fact_change, lots, batches, exception, message):
    with pytest.raises(exception) as caught:
        _observe_share_revalidation(_share_revalidation_fact(**fact_change), lots, batches)
    assert type(caught.value) is exception
    assert str(caught.value) == message


# Pre-refactor observations through the public allocator. Expected hashes use
# explicit identity payloads, never values read back from the allocator.
def _characterized_cash_identity(**overrides):
    return {
        "schema_version": "wheel_put_cash_capacity.v1",
        "account": "lx",
        "cash_authority": {"status": "available", "logical_account": "lx"},
        "cash_authority_hash": "authority-1",
        "cash_capacity_fact_identity_hash": None,
        "cash_by_currency": {"USD": 30_000.0},
        "cash_secured_by_currency": {},
        "ordinary_put_claims": [],
        "active_wheel_put_intents": [],
        "fx_snapshot": {"rates": {}},
        **overrides,
    }


def _characterized_cash_allocation(
    claim, *, requested=1, currency="USD", granted=0, amount=0.0,
    before=None, after=None, reason="cash_capacity_fact_unavailable",
):
    return {
        **claim,
        "requested_contracts": requested,
        "granted_contracts": granted,
        "cash_reservation_amount": amount,
        "cash_reservation_currency": currency,
        "capacity_before": before,
        "capacity_after": after,
        "allocation_status": "allocated" if granted else "blocked",
        "allocation_reason": reason,
    }


def _characterized_cash_result(
    identity, identity_claims, allocations, *, secured_after, status="available",
):
    capacity_hash = sha256(canonical_json_bytes(identity)).hexdigest()
    input_hash = sha256(canonical_json_bytes({
        "capacity_identity_hash": capacity_hash,
        "wheel_put_claims": identity_claims,
    })).hexdigest()
    return {
        "account": identity["account"],
        "status": status,
        "capacity_identity_hash": capacity_hash,
        "allocation_input_hash": input_hash,
        "allocations": [
            {**row, "capacity_identity_hash": capacity_hash, "allocation_input_hash": input_hash}
            for row in allocations
        ],
        "cash_secured_after_by_currency": secured_after,
    }


@pytest.mark.parametrize(("fact_change", "identity_change"), [
    pytest.param({"cash_by_currency": {"USD": True}}, {"cash_by_currency": None}, id="cash-invalid"),
    pytest.param({"cash_secured_by_currency": {"USD": "bad"}},
                 {"cash_secured_by_currency": None}, id="secured-invalid"),
])
def test_wheel_put_characterization_fact_gates(fact_change, identity_change):
    fact = {**_cash_fact(), **fact_change}
    claim = _wheel_put_claim("one", "one", 100)
    if fact_change.get("account") == " ":
        claim["account"] = " "
    calls = []
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=lambda *args: calls.append(args),
        accept_grant=lambda row: calls.append(row),
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(**identity_change), [claim],
        [_characterized_cash_allocation(claim)], secured_after={}, status="unavailable",
    )
    assert calls == []


def test_wheel_put_characterization_normalized_facts_and_raw_claim_are_distinct():
    fact = {
        **_cash_fact(), "account": " LX ", "status": " Available ",
        "cash_authority": {"status": " Available ", "logical_account": "LX", "proof": "source-a"},
        "cash_authority_hash": " authority-1 ", "capacity_identity_hash": "fact-7",
        "cash_by_currency": {" usd ": "15000", "USD": 15000, "rmb": 0, " ": "ignored"},
        "cash_secured_by_currency": None, "ignored_fact_metadata": "not identity",
    }
    claim = {
        **_wheel_put_claim(" one ", " raw branch ", 100),
        "account": " LX ", "currency": " usd ", "requested_contracts": "1.9",
        "metadata": {"proof": ["preserved"]}, "cash_reservation_amount": 0,
        "capacity_identity_hash": "caller-forged", "allocation_input_hash": "caller-forged",
        "granted_contracts": 999, "capacity_before": -1, "allocation_status": "caller-forged",
    }
    original = deepcopy((fact, claim))
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=_no_fx,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(
            cash_authority=fact["cash_authority"], cash_authority_hash=" authority-1 ",
            cash_capacity_fact_identity_hash="fact-7", cash_by_currency={"USD": 30000.0, "CNY": 0.0},
        ), [claim], [_characterized_cash_allocation(
            claim, granted=1, amount=10000.0, before=30000.0, after=20000.0,
            reason="cash_capacity_supported",
        )], secured_after={"USD": 10000.0},
    )
    assert (fact, claim) == original
    assert result["allocations"][0] is not claim
    assert result["allocations"][0]["metadata"] is claim["metadata"]


@pytest.mark.parametrize(("change", "requested", "currency"), [
    pytest.param({"claim_id": None}, 1, "USD", id="missing-id"),
    pytest.param({"requested_contracts": "bad"}, 0, "USD", id="invalid-count"),
    pytest.param({"strike": 0}, 1, None, id="zero-reservation"),
    pytest.param({"multiplier": 1.5}, 1, None, id="fractional-multiplier"),
])
def test_wheel_put_characterization_invalid_claim_precedes_other_gates(change, requested, currency):
    claim = {**_wheel_put_claim("one", "one", 100), "account": "other", **change}
    fact = {**_cash_fact(), "status": "unavailable"}
    invalid_prior = {"account": "wrong"}
    calls = []
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[invalid_prior], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=lambda *args: calls.append(args),
        accept_grant=lambda row: calls.append(row),
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(ordinary_put_claims=[invalid_prior]), [claim],
        [_characterized_cash_allocation(
            claim, requested=requested, currency=currency, reason="cash_capacity_claim_invalid",
        )], secured_after={}, status="unavailable",
    )
    assert calls == []


@pytest.mark.parametrize("fact_status", ["available"])
def test_wheel_put_characterization_account_mismatch_precedes_fact_and_prior(fact_status):
    claim = {**_wheel_put_claim("one", "one", 100), "account": "other"}
    invalid_prior = {"account": "wrong"}
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact={**_cash_fact(), "status": fact_status},
        ordinary_put_claims=[invalid_prior], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=_no_fx,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(ordinary_put_claims=[invalid_prior]), [claim],
        [_characterized_cash_allocation(claim, reason="cash_capacity_claim_account_mismatch")],
        secured_after={}, status="unavailable",
    )


@pytest.mark.parametrize(('source', 'invalid', 'fact_status'), [
    pytest.param("intent", {"currency": "USD", "cash_reservation_amount": 1, "account": " "}, "available", id='available-whitespace-account'),
    pytest.param("ordinary", {"currency": "USD", "cash_reservation_amount": -1}, "unavailable", id='unavailable-ordinary-amount'),
])
def test_wheel_put_characterization_invalid_prior_keeps_other_reservations(source, invalid, fact_status):
    valid_ordinary = {"currency": "usd", "cash_reservation_amount": 3000, "account": " LX "}
    valid_intent = {"cash_reservation_currency": "USD", "reserved_cash_amount": "2000"}
    ordinary = [invalid, valid_ordinary] if source == "ordinary" else [valid_ordinary]
    intents = [invalid, valid_intent] if source == "intent" else [valid_intent]
    claim = _wheel_put_claim("one", "one", 100)
    identity_ordinary = sorted(ordinary, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest())
    identity_intents = sorted(intents, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest())
    calls = []
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact={**_cash_fact(), "status": fact_status, "cash_secured_by_currency": {"USD": 1000}},
        ordinary_put_claims=ordinary, active_wheel_put_intents=intents, wheel_put_claims=[claim],
        convert_currency=lambda *args: calls.append(args), accept_grant=lambda row: calls.append(row),
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(
            cash_secured_by_currency={"USD": 1000.0}, ordinary_put_claims=identity_ordinary,
            active_wheel_put_intents=identity_intents,
        ), [claim], [_characterized_cash_allocation(
            claim, reason="prior_cash_claim_invalid" if fact_status == "available" else "cash_capacity_fact_unavailable",
        )], secured_after={"USD": 6000.0}, status="unavailable",
    )
    assert calls == []




@pytest.mark.parametrize("valid_fact", [False])
def test_wheel_put_characterization_empty_claims_still_process_prior_claims(valid_fact):
    fact = _cash_fact() if valid_fact else {}
    ordinary = [{"currency": "RMB", "cash_reservation_amount": 7}]
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=ordinary,
        active_wheel_put_intents=[], wheel_put_claims=[], convert_currency=_no_fx,
    )
    identity = _characterized_cash_identity(ordinary_put_claims=ordinary)
    if not valid_fact:
        identity.update(account="", cash_authority={}, cash_authority_hash=None,
                        cash_by_currency=None, fx_snapshot=None)
    assert result == _characterized_cash_result(
        identity, [], [], secured_after={"CNY": 7.0},
        status="available" if valid_fact else "unavailable",
    )


def test_wheel_put_characterization_sort_callback_identity_and_input_order():
    claims = [
        {**_wheel_put_claim("late", "0", 100), "assignment_at_ms": 2},
        {**_wheel_put_claim("b", "b", 100), "assignment_at_ms": "bad"},
        {**_wheel_put_claim("a", "b", 100), "assignment_at_ms": 0},
        {**_wheel_put_claim("missing", "a", 100), "metadata": {"source": "kept"}},
        {**_wheel_put_claim("negative", "z", 100), "assignment_at_ms": -1},
    ]
    original = deepcopy(claims)
    seen = []
    proposed = []

    def accept(row):
        seen.append(row)
        proposed.append(deepcopy(row))
        row["callback_note"] = row["claim_id"]
        return row["claim_id"] != "negative"

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(), ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=claims, convert_currency=_no_fx, accept_grant=accept,
    )
    identity_claims = sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest())
    expected_rows = [
        _characterized_cash_allocation(claims[0], before=0.0, after=0.0,
                                       reason="effective_native_cash_insufficient"),
        _characterized_cash_allocation(claims[1], granted=1, amount=10000.0, before=10000.0, after=0.0,
                                       reason="cash_capacity_supported"),
        _characterized_cash_allocation(claims[2], granted=1, amount=10000.0, before=20000.0, after=10000.0,
                                       reason="cash_capacity_supported"),
        _characterized_cash_allocation(claims[3], granted=1, amount=10000.0, before=30000.0, after=20000.0,
                                       reason="cash_capacity_supported"),
        _characterized_cash_allocation(claims[4], before=30000.0, after=30000.0,
                                       reason="wheel_capacity_grant_candidate_rejected"),
    ]
    for row in expected_rows[1:]:
        row["callback_note"] = row["claim_id"]
    expected = _characterized_cash_result(
        _characterized_cash_identity(), identity_claims, expected_rows, secured_after={"USD": 30000.0},
    )
    assert result == expected
    assert [row["claim_id"] for row in seen] == ["negative", "missing", "a", "b"]
    for observed, output_index in zip(seen, [4, 3, 2, 1], strict=True):
        assert observed is result["allocations"][output_index]
    expected_proposed = [deepcopy(expected["allocations"][index]) for index in [4, 3, 2, 1]]
    for row in expected_proposed:
        row.pop("callback_note")
    expected_proposed[0].update(granted_contracts=1, cash_reservation_amount=10000.0,
                                capacity_after=20000.0, allocation_status="allocated",
                                allocation_reason="cash_capacity_supported")
    assert proposed == expected_proposed
    assert claims == original
    assert seen[1]["metadata"] is claims[3]["metadata"]




def test_wheel_put_characterization_partial_grant_rounding_does_not_round_shared_pool():
    fact = {**_cash_fact(), "cash_by_currency": {"USD": 1.00000004}}
    claims = [
        {**_wheel_put_claim("first", "a", 0.33333335), "multiplier": 1, "requested_contracts": 3},
        {**_wheel_put_claim("second", "b", 0.33333335), "multiplier": 1},
    ]
    seen = []
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=claims, convert_currency=_no_fx,
        accept_grant=lambda row: seen.append(deepcopy(row)) or True,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(cash_by_currency={"USD": 1.00000004}),
        sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest()),
        [_characterized_cash_allocation(
            claims[0], requested=3, granted=2, amount=0.666667, before=1.0, after=0.333333,
            reason="cash_capacity_partially_supported",
        ), _characterized_cash_allocation(
            claims[1], before=0.333333, after=0.333333, reason="effective_native_cash_insufficient",
        )], secured_after={"USD": 0.6666667},
    )
    assert seen == result["allocations"][:1]




@pytest.mark.parametrize(("count_fields", "reserved"), [
    pytest.param({"requested_contracts": 0, "granted_contracts": 2, "contracts": 8}, 2000.0,
                 id="granted-fallback"),
    pytest.param({"contracts": 2}, 2000.0, id="contracts-fallback"),
    pytest.param({}, 1000.0, id="one-contract-fallback"),
])
def test_wheel_put_characterization_prior_contract_count_fallbacks(count_fields, reserved):
    prior = {"cash_native_currency": " usd ", "strike": 10, "multiplier": 100, **count_fields}
    claim = _wheel_put_claim("one", "one", 100)
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(), ordinary_put_claims=[prior], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=_no_fx,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(ordinary_put_claims=[prior]), [claim],
        [_characterized_cash_allocation(
            claim, granted=1, amount=10000.0, before=30000.0 - reserved,
            after=20000.0 - reserved, reason="cash_capacity_supported",
        )], secured_after={"USD": reserved + 10000.0},
    )


@pytest.mark.parametrize(('fx_status', 'cash', 'secured', 'haircut', 'reason', 'before', 'granted', 'fx_calls'), [
    pytest.param("stale", {"USD": 100, "CNY": 70}, {}, 0.0, "cash_capacity_supported", 100.0, 1, [(70.0, "CNY", "USD")], id='known-native-sufficient-stale'),
    pytest.param("stale", {"CNY": 70}, {}, 0.0, "cross_currency_cash_{fx}:CNY", None, 0, [(70.0, "CNY", "USD")], id='no-known-native-pool-stale'),
    pytest.param("fresh", {"USD": 100}, {"CNY": 7}, 0.0, "cross_currency_secured_cash_{fx}:CNY->USD", None, 0, [(-7.0, "CNY", "USD")], id='foreign-secured-deficit-fresh'),
    pytest.param("fresh", {"USD": -10, "CNY": 0}, {}, 0.0, "effective_native_cash_insufficient", 0.0, 0, [], id='negative-native-clamped-fresh'),
    pytest.param("stale", {"USD": 100}, {}, 0.51, "cross_currency_fx_haircut_invalid", None, 0, [], id='invalid-haircut-stale'),
])
def test_wheel_put_characterization_fx_unavailable_and_cash_shortage(
    fx_status, cash, secured, haircut, reason, before, granted, fx_calls,
):
    fact = {**_cash_fact(), "cash_by_currency": cash, "cash_secured_by_currency": secured,
            "fx_status": fx_status, "cross_currency_fx_haircut_pct": haircut}
    claim = {**_wheel_put_claim("one", "one", 100), "multiplier": 1}
    calls = []
    accepted = []

    def convert(*args):
        calls.append(args)
        return None

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=convert,
        accept_grant=lambda row: accepted.append(row) or True,
    )
    reason = reason.format(fx="fx_stale" if fx_status == "stale" else "fx_unavailable")
    assert result == _characterized_cash_result(
        _characterized_cash_identity(
            cash_by_currency={key: float(value) for key, value in cash.items()},
            cash_secured_by_currency={key: float(value) for key, value in secured.items()},
        ), [claim], [_characterized_cash_allocation(
            claim, granted=granted, amount=100.0 * granted, before=before,
            after=0.0 if granted else before, reason=reason,
        )], secured_after={**secured, **({"USD": 100.0} if granted else {})},
    )
    assert calls == fx_calls
    assert accepted == (result["allocations"] if granted else [])


def test_wheel_put_characterization_cross_currency_sequential_pool_and_haircut():
    fact = {
        **_cash_fact(), "cash_by_currency": {"USD": 120, "HKD": 700, "CNY": 70},
        "cash_secured_by_currency": {"USD": 20}, "cross_currency_fx_haircut_pct": 0.1,
        "fx_snapshot": {"rates": {"HKD/CNY": 0.5, "USD/CNY": 5, "CNY/USD": 0.2, "HKD/USD": 0.1}},
    }
    ordinary = [{"currency": "USD", "cash_reservation_amount": 10}]
    intents = [{"currency": "HKD", "cash_reservation_amount": 140}]
    claims = [
        {**_wheel_put_claim("usd", "b", 1), "requested_contracts": 2},
        {**_wheel_put_claim("cny", "a", 1), "currency": " rmb "},
    ]
    original = deepcopy((fact, ordinary, intents, claims))
    events = []

    def convert(amount, source, target):
        events.append(("fx", amount, source, target))
        return amount * fact["fx_snapshot"]["rates"][f"{source}/{target}"]

    def accept(row):
        events.append(("accept", deepcopy(row)))
        return True

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=ordinary, active_wheel_put_intents=intents,
        wheel_put_claims=claims, convert_currency=convert, accept_grant=accept,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(
            cash_by_currency={"USD": 120.0, "HKD": 700.0, "CNY": 70.0},
            cash_secured_by_currency={"USD": 20.0}, ordinary_put_claims=ordinary,
            active_wheel_put_intents=intents, fx_snapshot=fact["fx_snapshot"],
        ), sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest()),
        [_characterized_cash_allocation(
            claims[0], requested=2, granted=1, amount=100.0, before=134.4, after=34.4,
            reason="cash_capacity_partially_supported",
        ), _characterized_cash_allocation(
            claims[1], currency="CNY", granted=1, amount=100.0, before=727.0, after=627.0,
            reason="cash_capacity_supported",
        )], secured_after={"CNY": 100.0, "HKD": 140.0, "USD": 130.0},
    )
    assert events == [
        ("fx", 560.0, "HKD", "CNY"), ("fx", 90.0, "USD", "CNY"),
        ("accept", result["allocations"][1]),
        ("fx", -30.0, "CNY", "USD"), ("fx", 560.0, "HKD", "USD"),
        ("accept", result["allocations"][0]),
    ]
    assert list(result["cash_secured_after_by_currency"]) == ["CNY", "HKD", "USD"]
    assert (fact, ordinary, intents, claims) == original


@pytest.mark.parametrize("failure_site", ["convert", "accept", "truth-value"])
def test_wheel_put_characterization_callback_exceptions_stop_in_allocation_order(failure_site):
    fact = {**_cash_fact(), "cash_by_currency": {"USD": 100, "CNY": 100}}
    claims = [{**_wheel_put_claim(name, name, 50), "multiplier": 1} for name in ["c", "b", "a"]]
    original = deepcopy((fact, claims))
    failure = ValueError("frozen FX failure") if failure_site == "convert" else RuntimeError("frozen grant failure")
    events = []
    converted = []

    class FailingTruthValue:
        def __bool__(self):
            events.append(("truth-value", "b"))
            raise failure

    def convert(*args):
        events.append(("fx", *args))
        converted.append(args)
        if failure_site == "convert" and len(converted) == 2:
            raise failure
        return args[0]

    def accept(row):
        events.append(("accept", row))
        if row["claim_id"] == "b":
            if failure_site == "truth-value":
                return FailingTruthValue()
            raise failure
        return True

    with pytest.raises(type(failure)) as caught:
        allocate_wheel_put_cash_capacity(
            cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
            wheel_put_claims=claims, convert_currency=convert, accept_grant=accept,
        )
    assert caught.value is failure
    assert caught.value.__cause__ is None
    expected = _characterized_cash_result(
        _characterized_cash_identity(cash_by_currency={"USD": 100.0, "CNY": 100.0}),
        sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest()),
        [_characterized_cash_allocation(
            claims[2], granted=1, amount=50.0, before=200.0, after=150.0, reason="cash_capacity_supported",
        ), _characterized_cash_allocation(
            claims[1], granted=1, amount=50.0, before=150.0, after=100.0, reason="cash_capacity_supported",
        )], secured_after={"USD": 50.0},
    )["allocations"]
    expected_events = [("fx", 100.0, "CNY", "USD"), ("accept", expected[0]), ("fx", 100.0, "CNY", "USD")]
    if failure_site != "convert":
        expected_events.append(("accept", expected[1]))
    if failure_site == "truth-value":
        expected_events.append(("truth-value", "b"))
    assert events == expected_events
    assert (fact, claims) == original


@pytest.mark.parametrize(("source", "field", "value", "message"), [
    pytest.param("fact", "cash_by_currency", {"USD": float("inf")},
                 "non-finite numeric value in decision state at USD", id="cash-infinity"),
    pytest.param("ordinary", "strike", float("nan"),
                 "non-finite numeric value in decision state at strike", id="ordinary-nan"),
    pytest.param("intent", "cash_reservation_amount", object(),
                 "unsupported decision state value: object", id="intent-unsupported-value"),
    pytest.param("wheel", "requested_contracts", float("inf"),
                 "non-finite numeric value in decision state at requested_contracts", id="wheel-infinity"),
])
def test_wheel_put_characterization_identity_errors_precede_callbacks(source, field, value, message):
    fact = _cash_fact()
    ordinary = [_ordinary_put_claim("ordinary", 10)]
    intents = [{"currency": "USD", "cash_reservation_amount": 1000}]
    claims = [_wheel_put_claim("one", "one", 100)]
    targets = {"fact": fact, "ordinary": ordinary[0], "intent": intents[0], "wheel": claims[0]}
    targets[source][field] = value
    calls = []
    with pytest.raises(DecisionStateNormalizationError) as caught:
        allocate_wheel_put_cash_capacity(
            cash_capacity_fact=fact, ordinary_put_claims=ordinary, active_wheel_put_intents=intents,
            wheel_put_claims=claims, convert_currency=lambda *args: calls.append(args),
            accept_grant=lambda row: calls.append(row),
        )
    assert type(caught.value) is DecisionStateNormalizationError
    assert str(caught.value) == message
    assert calls == []


@pytest.mark.parametrize(('reverse_ordinary', 'reverse_intents', 'reverse_wheel'), [
    pytest.param(True, False, False, id='False-False-True'),
    pytest.param(False, True, True, id='True-True-False'),
])
def test_wheel_put_characterization_golden_hashes_ignore_all_three_input_orders(
    reverse_ordinary, reverse_intents, reverse_wheel,
):
    ordinary = [_ordinary_put_claim("p1", 10), _ordinary_put_claim("p2", 5)]
    intents = [
        {"intent_id": "i1", "currency": "USD", "cash_reservation_amount": 1000},
        {"intent_id": "i2", "currency": "USD", "cash_reservation_amount": 500},
    ]
    claims = [{**_wheel_put_claim("a", "a", 100), "requested_contracts": 2},
              _wheel_put_claim("b", "b", 120)]
    expected_rows = [
        _characterized_cash_allocation(
            claims[0], requested=2, granted=2, amount=20000.0, before=27000.0, after=7000.0,
            reason="cash_capacity_supported",
        ),
        _characterized_cash_allocation(
            claims[1], before=7000.0, after=7000.0, reason="effective_native_cash_insufficient",
        ),
    ]
    # Frozen literal content-hash order, deliberately different from input order.
    expected = _characterized_cash_result(
        _characterized_cash_identity(ordinary_put_claims=[ordinary[1], ordinary[0]],
                                     active_wheel_put_intents=[intents[1], intents[0]]),
        claims, expected_rows[::-1] if reverse_wheel else expected_rows, secured_after={"USD": 23000.0},
    )
    original = deepcopy((ordinary, intents, claims))
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(),
        ordinary_put_claims=ordinary[::-1] if reverse_ordinary else ordinary,
        active_wheel_put_intents=intents[::-1] if reverse_intents else intents,
        wheel_put_claims=claims[::-1] if reverse_wheel else claims, convert_currency=_no_fx,
    )
    assert result == expected
    assert result["capacity_identity_hash"] == "89db978d60a13396ef50b31bf041a848d2645d4c7ca52d07a20e82b784f59445"
    assert result["allocation_input_hash"] == "d47cf62d8a8c32a608b2b7e00b51bc1cc8cf3450018fd24fb56f400d5a599453"
    assert (ordinary, intents, claims) == original


def test_sell_put_effective_cash_fx_call_order_early_stop_and_rmb_haircut_boundaries() -> None:
    calls: list[tuple[float, str, str]] = []

    def fail_on_cny(amount: float, source: str, target: str) -> float | None:
        calls.append((amount, source, target))
        return None

    # Sorted currencies: CNY then HKD; negative CNY deficit stops before HKD is converted.
    blocked_deficit = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 10_000, "RMB": 1_000, "HKD": 50_000},
        cash_secured_by_currency={"CNY": 2_000},
        native_currency="usd",
        convert_currency=fail_on_cny,
        fx_status="stale",
    )
    assert blocked_deficit.available is False
    assert blocked_deficit.reason == "cross_currency_secured_cash_fx_stale:CNY->USD"
    assert calls == [(-1_000.0, "CNY", "USD")]

    # Positive foreign cash is discounted while negative foreign deficit is never discounted.
    fx_calls: list[tuple[float, str, str]] = []

    def linear_fx(amount: float, source: str, target: str) -> float | None:
        fx_calls.append((amount, source, target))
        rates = {("CNY", "USD"): 0.14, ("HKD", "USD"): 0.128}
        return amount * rates[(source, target)]

    discounted = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 10_000, "RMB": 1_000, "HKD": 10_000},
        cash_secured_by_currency={"CNY": 2_000},
        native_currency="USD",
        convert_currency=linear_fx,
        cash_required_native=10_000,
        cross_currency_fx_haircut_pct=0.25,
    )
    assert fx_calls == [(-1_000.0, "CNY", "USD"), (10_000.0, "HKD", "USD")]
    assert discounted.available is True
    assert discounted.reason == "cash_supported_by_same_currency_then_fx"
    assert discounted.cash_free == pytest.approx(10_000.0 - 140.0 + 1_280.0 * 0.75)

    # Falsy cash_secured_by_currency=[] falls back to empty mapping; truthy list is rejected.
    falsy_secured = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 5_000},
        cash_secured_by_currency=[],  # type: ignore[arg-type]
        native_currency="USD",
        convert_currency=_no_fx,
    )
    assert falsy_secured.available is True
    assert falsy_secured.cash_free == 5_000.0

    truthy_secured = compute_sell_put_effective_cash(
        cash_by_currency={"USD": 5_000},
        cash_secured_by_currency=["USD"],  # type: ignore[arg-type]
        native_currency="USD",
        convert_currency=_no_fx,
    )
    assert truthy_secured.available is False
    assert truthy_secured.reason == "cash_by_currency_invalid"


def test_sell_put_effective_cash_blocked_isolation_does_not_increment_usable_components() -> None:
    calls: list[tuple[float, str, str]] = []

    def fx(amount: float, source: str, target: str) -> float | None:
        calls.append((amount, source, target))
        return amount * 0.14

    # Native USD absent; HKD is blocked, CNY has a third-currency deficit.
    # Deducting the CNY deficit must not mark USD as having a usable component.
    result = compute_sell_put_effective_cash(
        cash_by_currency={"CNY": 1_000, "HKD": 50_000},
        cash_secured_by_currency={"CNY": 2_000},
        native_currency="USD",
        convert_currency=fx,
        blocked_currencies=("HKD",),
    )
    assert calls == [(-1_000.0, "CNY", "USD")]
    assert result.available is False
    assert result.cash_free is None
    assert result.reason == "cross_currency_cash_blocked_by_unavailable_currency:HKD"
    assert result.skipped_positive_currencies == ("HKD",)


def test_opening_share_capacity_oversubscribed_invalid_fact_status_and_duplicates() -> None:
    # Oversubscribed pool: first claim (Wheel priority) emits oversubscribed + risk_level=high
    # and initializes remaining=0; second claim sees remaining=0 -> insufficient without risk_level.
    oversub = allocate_opening_share_capacity(
        [_pool(100, 150, 0)],
        [
            _claim("cc-1", "covered_call", 1),
            _wheel_lot_claim("wheel-1", "lot-1", 10),
        ],
    )
    assert [row["claim_id"] for row in oversub] == ["cc-1", "wheel-1"]
    assert oversub[1]["allocation_reason"] == "share_capacity_oversubscribed"
    assert oversub[1]["risk_level"] == "high"
    assert oversub[1]["capacity_before"] is None
    assert oversub[1]["capacity_after"] is None
    assert oversub[0]["allocation_reason"] == "share_capacity_insufficient"
    assert "risk_level" not in oversub[0]
    assert oversub[0]["capacity_before"] == 0
    assert oversub[0]["capacity_after"] == 0

    # Invalid integer fields never initialize remaining, so every claim in that pool gets fact_invalid.
    bad_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": "not-an-int",
        "shares_locked": 0,
        "shares_reserved": 0,
    }
    invalid_facts = allocate_opening_share_capacity(
        [bad_fact],
        [_claim("cc-1", "covered_call", 1), _wheel_lot_claim("wheel-1", "lot-1", 10)],
    )
    assert [row["allocation_reason"] for row in invalid_facts] == [
        "share_capacity_fact_invalid",
        "share_capacity_fact_invalid",
    ]

    # Non-stripping status check: padded " available " stays unavailable.
    padded_status = {**_pool(200, 0, 0), "status": " available "}
    assert (
        allocate_opening_share_capacity([padded_status], [_claim("cc-1", "covered_call", 1)])[0][
            "allocation_reason"
        ]
        == "share_capacity_fact_unavailable"
    )

    # Duplicate facts for the same (account, symbol) degrade to unavailable while isolated pools succeed.
    dup_and_other = allocate_opening_share_capacity(
        [_pool(200, 0, 0), _pool(300, 0, 0), {**_pool(200, 0, 0), "symbol": "AAPL"}],
        [
            _claim("nvda-1", "covered_call", 1),
            {**_claim("aapl-1", "covered_call", 1), "symbol": "AAPL"},
        ],
    )
    assert dup_and_other[0]["allocation_reason"] == "share_capacity_fact_unavailable"
    assert dup_and_other[1]["allocation_status"] == "allocated"
    assert dup_and_other[1]["granted_contracts"] == 1
