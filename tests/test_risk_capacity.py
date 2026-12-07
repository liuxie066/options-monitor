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


def _identity_fx(amount: object, _source: object, _target: object) -> object:
    return amount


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


def _wheel_capacity(
    cash_capacity_fact: dict[str, object],
    *,
    ordinary_put_claims: list[dict[str, object]],
    active_wheel_put_intents: list[dict[str, object]],
    wheel_put_claims: list[dict[str, object]],
):
    return allocate_wheel_put_cash_capacity(
        cash_capacity_fact=cash_capacity_fact,
        ordinary_put_claims=ordinary_put_claims,
        active_wheel_put_intents=active_wheel_put_intents,
        wheel_put_claims=wheel_put_claims,
        convert_currency=_identity_fx,
    )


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


def test_portfolio_capacity_shadow_fails_closed_when_pool_is_missing() -> None:
    allocated = allocate_portfolio_capacity_shadow(
        [
            {
                "account": "lx",
                "symbol": "NVDA",
                "strategy_family": "sell_put",
                "cash_required_cny": 5_000,
            }
        ]
    )

    assert allocated[0]["allocation_status"] == "not_evaluable"
    assert allocated[0]["allocation_reason"] == "capacity_pool_missing_or_inconsistent"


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


def test_sell_put_effective_cash_keeps_native_cash_when_foreign_fx_is_missing() -> None:
    result = _effective_cash()

    assert result.available
    assert result.cash_free == 18_000
    assert result.reason == "known_cash_only_cross_currency_fx_unavailable:CNY"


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


def test_sell_put_effective_cash_keeps_native_pool_when_stale_fx_is_not_needed() -> None:
    result = _effective_cash(cash_required_native=10_000, fx_status="unavailable_stale")

    assert result.available
    assert result.cash_free == 18_000
    assert result.reason == "known_cash_only_cross_currency_fx_stale:CNY"


def test_sell_put_effective_cash_deducts_foreign_short_put_deficit() -> None:
    rates = {("HKD", "USD"): 1.0 / 7.8}
    result = _effective_cash(
        cash_by_currency={"USD": 20_000, "HKD": 1_000},
        cash_secured_by_currency={"HKD": 8_800},
        cash_required_native=10_000,
        convert_currency=lambda amount, source, target: amount * rates[(source, target)],
    )

    assert result.available
    assert result.cash_free == 19_000


def test_sell_put_effective_cash_fails_when_foreign_lock_fx_is_missing() -> None:
    result = _effective_cash(
        cash_by_currency={"USD": 20_000, "HKD": 1_000},
        cash_secured_by_currency={"HKD": 8_800},
        cash_required_native=10_000,
    )

    assert not result.available
    assert result.cash_free is None
    assert result.reason == "cross_currency_secured_cash_fx_unavailable:HKD->USD"


def test_sell_put_capacity_uses_same_currency_then_fx_algorithm_for_us_and_hk() -> None:
    scenarios = (
        (
            "USD",
            {"USD": 10_000, "CNY": 70_000},
            lambda amount, source, target: (
                amount / 7.0 if (source, target) == ("CNY", "USD") else None
            ),
        ),
        (
            "HKD",
            {"HKD": 10_000, "CNY": 9_200},
            lambda amount, source, target: (
                amount / 0.92 if (source, target) == ("CNY", "HKD") else None
            ),
        ),
    )

    for native_currency, cash, converter in scenarios:
        effective = compute_sell_put_effective_cash(
            cash_by_currency=cash,
            cash_secured_by_currency={},
            native_currency=native_currency,
            cash_required_native=10_000,
            convert_currency=converter,
        )
        capacity = compute_sell_put_cash_capacity(
            cash_required_native=10_000,
            cash_free_effective_native=effective.cash_free,
            cash_native_currency=native_currency,
        )
        assert effective.available
        assert effective.cash_free == 20_000
        assert capacity.max_new_contracts == 2


def test_sell_call_share_capacity_uses_actual_multiplier() -> None:
    capacity = compute_sell_call_share_capacity(
        shares_total=600,
        shares_can_sell=600,
        shares_locked=100,
        multiplier=500,
    )

    assert capacity.accepted
    assert capacity.shares_available_for_cover == 500
    assert capacity.covered_contracts_available == 1
    assert capacity.is_fully_covered_available is True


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


def test_wheel_put_cash_capacity_rejected_grant_preserves_prior_claims_and_order() -> None:
    checked = []

    def accept_grant(allocation):
        checked.append((allocation["wheel_branch_id"], allocation["granted_contracts"]))
        return allocation["wheel_branch_id"] != "a"

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(),
        ordinary_put_claims=[_ordinary_put_claim("ordinary", 100)],
        active_wheel_put_intents=[{
            "intent_id": "intent-1", "account": "lx", "currency": "USD",
            "cash_reservation_amount": 5_000,
        }],
        wheel_put_claims=[
            _wheel_put_claim("wheel-c", "c", 80),
            _wheel_put_claim("wheel-b", "b", 120),
            _wheel_put_claim("wheel-a", "a", 100),
        ],
        convert_currency=_identity_fx,
        accept_grant=accept_grant,
    )
    allocations = {row["wheel_branch_id"]: row for row in result["allocations"]}

    assert checked == [("a", 1), ("b", 1)]
    assert allocations["a"]["granted_contracts"] == 0
    assert allocations["a"]["cash_reservation_amount"] == 0
    assert allocations["a"]["capacity_before"] == allocations["a"]["capacity_after"] == 15_000
    assert allocations["a"]["allocation_status"] == "blocked"
    assert allocations["a"]["allocation_reason"] == "wheel_capacity_grant_candidate_rejected"
    assert allocations["b"]["granted_contracts"] == 1
    assert allocations["b"]["capacity_before"] == 15_000
    assert allocations["b"]["capacity_after"] == 3_000
    assert allocations["c"]["granted_contracts"] == 0
    assert allocations["c"]["allocation_reason"] == "effective_native_cash_insufficient"
    assert result["cash_secured_after_by_currency"] == {"USD": 27_000}


def test_wheel_put_cash_capacity_reserves_ordinary_and_intents_before_wheel() -> None:
    result = _wheel_capacity(
        _cash_fact(),
        ordinary_put_claims=[_ordinary_put_claim("ordinary", 100)],
        active_wheel_put_intents=[
            {
                "intent_id": "intent-1",
                "account": "lx",
                "currency": "USD",
                "cash_reservation_amount": 5_000,
            }
        ],
        wheel_put_claims=[
            _wheel_put_claim("wheel-b", "b", 120),
            _wheel_put_claim("wheel-a", "a", 100),
        ],
    )
    allocations = {row["wheel_branch_id"]: row for row in result["allocations"]}

    assert allocations["a"]["granted_contracts"] == 1
    assert allocations["a"]["capacity_before"] == 15_000
    assert allocations["a"]["capacity_after"] == 5_000
    assert allocations["b"]["granted_contracts"] == 0
    assert allocations["b"]["capacity_before"] == 5_000
    assert result["capacity_identity_hash"]
    assert result["allocation_input_hash"]


def test_wheel_put_capacity_identity_changes_with_prior_claims_not_current_order() -> None:
    fact = _cash_fact()
    claim_a = _wheel_put_claim("wheel-a", "a", 100)
    claim_b = {**claim_a, "claim_id": "wheel-b", "wheel_branch_id": "b"}
    first = _wheel_capacity(
        fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[claim_a, claim_b],
    )
    reordered = _wheel_capacity(
        fact,
        ordinary_put_claims=[],
        active_wheel_put_intents=[],
        wheel_put_claims=[claim_b, claim_a],
    )
    with_prior = _wheel_capacity(
        fact,
        ordinary_put_claims=[_ordinary_put_claim("ordinary", 50)],
        active_wheel_put_intents=[],
        wheel_put_claims=[claim_a, claim_b],
    )

    assert first["capacity_identity_hash"] == reordered["capacity_identity_hash"]
    assert first["capacity_identity_hash"] != with_prior["capacity_identity_hash"]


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
    pytest.param({"account": " "}, {"account": ""}, id="account-missing"),
    pytest.param({"status": "stale"}, {}, id="fact-unavailable"),
    pytest.param({"cash_authority": None}, {"cash_authority": {}}, id="authority-missing"),
    pytest.param({"cash_authority": []}, {"cash_authority": {}}, id="authority-not-mapping"),
    pytest.param({"cash_authority": {"status": "stale"}},
                 {"cash_authority": {"status": "stale"}}, id="authority-unavailable"),
    pytest.param({"cash_authority_hash": " "}, {"cash_authority_hash": " "}, id="authority-hash-empty"),
    pytest.param({"cash_by_currency": None}, {"cash_by_currency": None}, id="cash-missing"),
    pytest.param({"cash_by_currency": {}}, {"cash_by_currency": {}}, id="cash-empty"),
    pytest.param({"cash_by_currency": {"USD": True}}, {"cash_by_currency": None}, id="cash-invalid"),
    pytest.param({"cash_secured_by_currency": {"USD": "bad"}},
                 {"cash_secured_by_currency": None}, id="secured-invalid"),
    pytest.param({"fx_snapshot": None}, {"fx_snapshot": None}, id="fx-missing"),
    pytest.param({"fx_snapshot": []}, {"fx_snapshot": None}, id="fx-not-mapping"),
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
    pytest.param({"claim_id": " "}, 1, "USD", id="blank-id"),
    pytest.param({"claim_id": None}, 1, "USD", id="missing-id"),
    pytest.param({"requested_contracts": None}, 0, "USD", id="missing-count"),
    pytest.param({"requested_contracts": True}, 0, "USD", id="boolean-count"),
    pytest.param({"requested_contracts": "bad"}, 0, "USD", id="invalid-count"),
    pytest.param({"requested_contracts": -2}, 0, "USD", id="negative-count"),
    pytest.param({"requested_contracts": 0.9}, 0, "USD", id="truncated-zero-count"),
    pytest.param({"currency": None}, 1, None, id="missing-currency"),
    pytest.param({"strike": "bad"}, 1, None, id="invalid-strike"),
    pytest.param({"strike": 0}, 1, None, id="zero-reservation"),
    pytest.param({"multiplier": None}, 1, None, id="missing-multiplier"),
    pytest.param({"multiplier": 1.5}, 1, None, id="fractional-multiplier"),
    pytest.param({"cash_reservation_amount": "0"}, 1, None, id="explicit-zero-string"),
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


@pytest.mark.parametrize("fact_status", ["available", "unavailable"])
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


@pytest.mark.parametrize(("source", "invalid"), [
    pytest.param("ordinary", {"currency": "USD", "cash_reservation_amount": -1}, id="ordinary-amount"),
    pytest.param("intent", {"currency": "USD", "cash_reservation_amount": 1, "account": "other"},
                 id="intent-account"),
    pytest.param("intent", {"currency": "USD", "cash_reservation_amount": 1, "account": " "},
                 id="whitespace-account"),
    pytest.param("ordinary", {"currency": "USD", "strike": 1}, id="ordinary-multiplier"),
])
@pytest.mark.parametrize("fact_status", ["available", "unavailable"])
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


def test_wheel_put_characterization_duplicate_ids_only_block_their_own_claims():
    claims = [
        _wheel_put_claim(" same ", "a", 100), _wheel_put_claim("same", "b", 100),
        _wheel_put_claim("", "c", 100), _wheel_put_claim("healthy", "d", 100),
    ]
    identity_claims = sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest())
    called = []
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(), ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=claims, convert_currency=_no_fx,
        accept_grant=lambda row: called.append(row) or True,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(), identity_claims,
        [*[_characterized_cash_allocation(row, reason="cash_capacity_claim_invalid") for row in claims[:3]],
         _characterized_cash_allocation(claims[3], granted=1, amount=10000.0, before=30000.0, after=20000.0,
                                       reason="cash_capacity_supported")],
        secured_after={"USD": 10000.0},
    )
    assert len(called) == 1
    assert called[0] is result["allocations"][3]


@pytest.mark.parametrize("valid_fact", [False, True])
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


@pytest.mark.parametrize(("answer", "granted", "reason"), [
    pytest.param(None, 0, "wheel_capacity_grant_candidate_rejected", id="none"),
    pytest.param(0, 0, "wheel_capacity_grant_candidate_rejected", id="zero"),
    pytest.param([], 0, "wheel_capacity_grant_candidate_rejected", id="empty-list"),
    pytest.param("false", 1, "cash_capacity_supported", id="truthy-string"),
])
def test_wheel_put_characterization_callback_uses_truth_value(answer, granted, reason):
    claim = _wheel_put_claim("one", "one", 100)
    seen = []

    def accept(row):
        seen.append(row)
        return answer

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(), ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=_no_fx, accept_grant=accept,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(), [claim], [_characterized_cash_allocation(
            claim, granted=granted, amount=10000.0 * granted, before=30000.0,
            after=30000.0 - 10000.0 * granted, reason=reason,
        )], secured_after={"USD": 10000.0} if granted else {},
    )
    assert len(seen) == 1
    assert seen[0] is result["allocations"][0]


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


@pytest.mark.parametrize(("change", "unit"), [
    pytest.param({"cash_reservation_amount": 6000, "reserved_cash_amount": 9000}, 6000,
                 id="explicit-amount-first"),
    pytest.param({"cash_reservation_amount": 0, "reserved_cash_amount": 6000}, 6000,
                 id="numeric-zero-falls-back"),
    pytest.param({"cash_reservation_amount": "bad", "reserved_cash_amount": 6000}, 10000,
                 id="invalid-explicit-amount-derives-from-strike"),
    pytest.param({"multiplier": None, "cash_reservation_amount": 6000}, 6000,
                 id="explicit-amount-bypasses-multiplier"),
    pytest.param({"estimated_assignment_fees": 999999}, 10000, id="fees-not-reserved"),
])
def test_wheel_put_characterization_unit_reservation_precedence(change, unit):
    claim = {**_wheel_put_claim("one", "one", 100), "requested_contracts": 2, **change}
    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=_cash_fact(), ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=[claim], convert_currency=_no_fx,
    )
    assert result == _characterized_cash_result(
        _characterized_cash_identity(), [claim], [_characterized_cash_allocation(
            claim, requested=2, granted=2, amount=unit * 2.0, before=30000.0,
            after=30000.0 - unit * 2.0, reason="cash_capacity_supported",
        )], secured_after={"USD": unit * 2.0},
    )


@pytest.mark.parametrize(("count_fields", "reserved"), [
    pytest.param({"requested_contracts": 2, "granted_contracts": 9, "contracts": 8}, 2000.0,
                 id="requested-first"),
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


@pytest.mark.parametrize("fx_status", ["fresh", "stale"])
@pytest.mark.parametrize(("cash", "secured", "haircut", "reason", "before", "granted", "fx_calls"), [
    pytest.param({"USD": 100, "CNY": 70}, {}, 0.0, "cash_capacity_supported", 100.0, 1,
                 [(70.0, "CNY", "USD")], id="known-native-sufficient"),
    pytest.param({"USD": 99, "CNY": 70}, {}, 0.0, "cross_currency_cash_{fx}:CNY", None, 0,
                 [(70.0, "CNY", "USD")], id="missing-positive-fx-needed"),
    pytest.param({"CNY": 70}, {}, 0.0, "cross_currency_cash_{fx}:CNY", None, 0,
                 [(70.0, "CNY", "USD")], id="no-known-native-pool"),
    pytest.param({"USD": 100, "CNY": -7}, {}, 0.0,
                 "cross_currency_secured_cash_{fx}:CNY->USD", None, 0,
                 [(-7.0, "CNY", "USD")], id="foreign-negative-balance"),
    pytest.param({"USD": 100}, {"CNY": 7}, 0.0,
                 "cross_currency_secured_cash_{fx}:CNY->USD", None, 0,
                 [(-7.0, "CNY", "USD")], id="foreign-secured-deficit"),
    pytest.param({"USD": -10, "CNY": 0}, {}, 0.0, "effective_native_cash_insufficient", 0.0, 0,
                 [], id="negative-native-clamped"),
    pytest.param({"USD": 100}, {"USD": 120}, 0.0, "effective_native_cash_insufficient", 0.0, 0,
                 [], id="native-oversubscribed"),
    pytest.param({"USD": 100}, {}, 0.51, "cross_currency_fx_haircut_invalid", None, 0,
                 [], id="invalid-haircut"),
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


@pytest.mark.parametrize("reverse_ordinary", [False, True])
@pytest.mark.parametrize("reverse_intents", [False, True])
@pytest.mark.parametrize("reverse_wheel", [False, True])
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


@pytest.mark.parametrize("rejected_count", [1, 2])
def test_wheel_put_characterization_rejected_partial_grants_leave_cash_for_next_claim(rejected_count):
    rejected = [
        {**_wheel_put_claim(f"a{index}", f"a{index}", 100), "requested_contracts": 2}
        for index in range(rejected_count)
    ]
    healthy = _wheel_put_claim("b", "b", 100)
    insufficient = _wheel_put_claim("c", "c", 100)
    claims = [insufficient, healthy, *reversed(rejected)]
    fact = {**_cash_fact(), "cash_by_currency": {"USD": 15000}}
    proposed = []

    def accept(row):
        proposed.append(deepcopy(row))
        return row["claim_id"] == "b"

    result = allocate_wheel_put_cash_capacity(
        cash_capacity_fact=fact, ordinary_put_claims=[], active_wheel_put_intents=[],
        wheel_put_claims=claims, convert_currency=_no_fx, accept_grant=accept,
    )
    expected_rows = [
        _characterized_cash_allocation(insufficient, before=5000.0, after=5000.0,
                                       reason="effective_native_cash_insufficient"),
        _characterized_cash_allocation(healthy, granted=1, amount=10000.0, before=15000.0, after=5000.0,
                                       reason="cash_capacity_supported"),
        *[_characterized_cash_allocation(
            row, requested=2, before=15000.0, after=15000.0, reason="wheel_capacity_grant_candidate_rejected",
        ) for row in reversed(rejected)],
    ]
    expected = _characterized_cash_result(
        _characterized_cash_identity(cash_by_currency={"USD": 15000.0}),
        sorted(claims, key=lambda row: sha256(canonical_json_bytes(row)).hexdigest()),
        expected_rows, secured_after={"USD": 10000.0},
    )
    assert result == expected
    expected_proposed = [deepcopy(row) for row in reversed(expected["allocations"][2:])]
    for row in expected_proposed:
        row.update(granted_contracts=1, cash_reservation_amount=10000.0, capacity_after=5000.0,
                   allocation_status="allocated", allocation_reason="cash_capacity_partially_supported")
    assert proposed == [*expected_proposed, expected["allocations"][1]]
