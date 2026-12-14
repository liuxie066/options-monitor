from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
import subprocess
import sys

import pytest

from domain.domain.daily_decision_brief import (
    build_daily_brief_action_id,
    build_daily_brief_candidate_identity,
    daily_brief_compatible_digests,
    daily_brief_digest,
    decide_daily_brief_notification,
    diff_daily_decision_briefs,
    effective_daily_brief_actionability,
    normalize_daily_decision_brief,
    normalize_persisted_daily_decision_brief,
    reconcile_daily_decision_brief_evidence,
)
from domain.domain.wheel import deterministic_wheel_branch_id


def _action(
    *,
    priority: str = "P1",
    state: str = "active",
    action_type: str = "open_candidate",
    symbol: str = "NVDA",
    contract_symbol: str = "NVDA260821P00100000",
    rank: int = 1,
    annualized_return: float = 0.20,
    contracts_available: int | None = 1,
    event_risk: dict | None = None,
) -> dict:
    return {
        "priority": priority,
        "state": state,
        "action_type": action_type,
        "strategy_family": "sell_put",
        "account": "lx",
        "symbol": symbol,
        "option_type": "put",
        "side": "short",
        "expiration": "2026-08-21",
        "strike": 100.0,
        "contract_symbol": contract_symbol,
        "title": "CSP candidate",
        "reason": "passed canonical filter",
        "metrics": {
            "rank": rank,
            "annualized_return": annualized_return,
            **(
                {"capacity": {"contracts_available": contracts_available}}
                if contracts_available is not None
                else {}
            ),
        },
        **({"event_risk": event_risk} if event_risk is not None else {}),
    }


def _combo_action(
    *,
    symbol: str = "NVDA",
    pair_id: str | None = "pair-nvda-100-110",
    put_contract: str = "NVDA260821P00100000",
    call_contract: str = "NVDA260821C00110000",
    strategy_group_id: str = "",
    state: str = "active",
) -> dict:
    action = {
        "priority": "P1",
        "state": state,
        "action_type": "open_combo_yield",
        "strategy_family": "combo_yield",
        "account": "lx",
        "symbol": symbol,
        "option_type": "",
        "side": "",
        "expiration": "2026-08-21",
        "strike": 100,
        "contract_symbol": put_contract,
        "strategy_group_id": strategy_group_id,
        "leg_role": "pair",
        "metrics": {
            "put_contract_symbol": put_contract,
            "call_contract_symbol": call_contract,
            "capacity": {"contracts_available": 1},
        },
    }
    if pair_id is not None:
        action["candidate_pair_id"] = pair_id
    return action


def _legacy_combo_action_id(action: dict) -> str:
    identity = {
        "action_type": str(action.get("action_type") or "").strip().lower(),
        "strategy_family": str(action.get("strategy_family") or "").strip().lower(),
        "account": str(action.get("account") or "").strip().lower(),
        "symbol": str(action.get("symbol") or "").strip().upper(),
        "option_type": str(action.get("option_type") or "").strip().lower(),
        "side": str(action.get("side") or "").strip().lower(),
        "expiration": str(action.get("expiration") or "").strip(),
        "strike": str(action.get("strike") or "").strip(),
        "contract_symbol": str(action.get("contract_symbol") or "").strip().upper(),
        "position_lot_id": str(action.get("position_lot_id") or "").strip(),
        "strategy_group_id": str(action.get("strategy_group_id") or "").strip(),
        "leg_role": str(action.get("leg_role") or "").strip().lower(),
    }
    digest = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return "action-" + digest[:24]


def _combo_candidate_item(
    *,
    symbol: str = "NVDA",
    pair_id: str | None = "pair-nvda-100-110",
    put_contract: str = "NVDA260821P00100000",
    call_contract: str = "NVDA260821C00110000",
    strategy_group_id: str = "",
) -> dict:
    representative = {
        "symbol": symbol,
        "strategy_family": "combo_yield",
        "structure_mode": "same_expiry_pair",
        "put_contract_symbol": put_contract,
        "call_contract_symbol": call_contract,
        "put_expiration": "2026-08-21",
        "call_expiration": "2026-08-21",
        "put_strike": 100,
        "call_strike": 110,
        "currency": "USD",
        "multiplier": 100,
        "strategy_group_id": strategy_group_id,
        "capacity": {"contracts_available": 1},
    }
    if pair_id is not None:
        representative["candidate_pair_id"] = pair_id
    return {
        "identity": f"candidate:v1:lx:US:{symbol}:combo_yield",
        "symbol": symbol,
        "strategy_family": "combo_yield",
        "representative": representative,
        "contract_count": 1,
    }


def _combo_brief(
    *,
    revision: int,
    actions: list[dict],
    candidate_items: list[dict] | None = None,
    data_gaps: list[dict] | None = None,
) -> dict:
    brief = _brief(revision=revision, actions=actions)
    brief["candidate_index"] = list(candidate_items or [])
    brief["candidates"] = {"combo_yield": []}
    brief["data_gaps"] = list(data_gaps or [])
    return brief


def _event_risk(state: str, *, date: str | None = None, chain: str = "event-chain-futu") -> dict:
    event = (
        {
            "event_id": "event-q2",
            "event_series_id": "event-series-earnings",
            "event_type": "earnings",
            "event_date": date,
            "occurrence_anchor": "2026|Q2",
            "anchored": True,
        }
        if date
        else None
    )
    return {
        "user_state": state,
        "reason_code": state,
        "reliable": state != "unknown",
        "evidence_chain_id": chain,
        "nearest_event": event,
        "events": [event] if event else [],
        "expiration_relations": (
            {
                "contract": {
                    "expiration": "2026-08-21",
                    "relation": "before_expiration",
                    "days_before_expiration": 16,
                }
            }
            if event
            else {}
        ),
        "in_attention_window": bool(event),
    }


def _brief(
    *,
    revision: int,
    actionability: str = "live_actionable",
    actions: list[dict] | None = None,
    put_contracts: int = 1,
    call_contracts: int = 2,
) -> dict:
    return {
        "schema_version": "daily_decision_brief.v1",
        "market": "US",
        "market_trading_date": "2026-07-20",
        "account": "lx",
        "revision": revision,
        "run_id": f"run-{revision}",
        "generated_at_utc": "2026-07-20T13:40:00+00:00",
        "data_as_of_utc": "2026-07-20T13:39:30+00:00",
        "valid_until_utc": "2026-07-20T20:00:00+00:00",
        "status": "ready" if actionability != "blocked" else "blocked",
        "actionability": actionability,
        "strategy_summary": "manage risk before new positions",
        "actions": actions or [],
        "positions": [],
        "capacity": {
            "sell_put": {"contracts_available": put_contracts, "cash_free": 20000.0},
            "covered_call": {"contracts_available": call_contracts, "shares_available": 200},
        },
        "candidates": {},
        "rejections": {},
        "events": [],
        "data_gaps": [],
        "source_artifacts": [],
    }


def test_action_identity_ignores_price_rank_and_return_changes() -> None:
    first = _action(rank=1, annualized_return=0.20)
    second = _action(rank=3, annualized_return=0.15)
    second["metrics"]["mid"] = 2.5

    assert build_daily_brief_action_id(first) == build_daily_brief_action_id(second)


def test_wheel_candidate_identity_is_scoped_to_stock_lot() -> None:
    assert build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="wheel",
        position_lot_id="stock-lot-1",
    ) == "candidate:v1:lx:US:NVDA:wheel:stock-lot-1"
    with pytest.raises(ValueError, match="position_lot_id"):
        build_daily_brief_candidate_identity(account="lx", market="US", symbol="NVDA", strategy_family="wheel")
    assert build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="wheel",
        wheel_branch_id="put-branch-1",
    ) == "candidate:v1:lx:US:NVDA:wheel:put-branch-1"

    action = _action()
    action.update(
        {
            "strategy_family": "wheel",
            "option_type": "call",
            "contract_symbol": "NVDA260821C00110000",
            "position_lot_id": "stock-lot-1",
        }
    )
    candidate = normalize_daily_decision_brief(_brief(revision=0, actions=[action]))["candidate_index"][0]
    assert candidate["identity"] == "candidate:v1:lx:US:NVDA:wheel:stock-lot-1"
    assert candidate["representative"]["position_lot_id"] == "stock-lot-1"

    put_branch_id = deterministic_wheel_branch_id("lx", "assignment-1", "put")
    assert ":" not in put_branch_id
    assert build_daily_brief_candidate_identity(
        account="lx",
        market="US",
        symbol="NVDA",
        strategy_family="wheel",
        wheel_branch_id=put_branch_id,
    ).endswith(f":{put_branch_id}")


def test_legacy_wheel_call_branch_alias_preserves_action_identity() -> None:
    legacy = _action()
    legacy.update(
        {
            "strategy_family": "wheel",
            "option_type": "call",
            "contract_symbol": "NVDA260821C00110000",
            "position_lot_id": "stock-lot-1",
        }
    )
    aliased = {**legacy, "wheel_branch_id": "stock-lot-1"}
    put = {**legacy, "wheel_branch_id": "wheel-put-1"}

    assert build_daily_brief_action_id(aliased) == build_daily_brief_action_id(legacy)
    assert build_daily_brief_action_id(put) != build_daily_brief_action_id(legacy)


def test_action_identity_normalizes_case_and_strike_representation() -> None:
    first = _action()
    second = deepcopy(first)
    second.update({"account": "LX", "symbol": "nvda", "option_type": "PUT", "strike": "100.000"})

    assert build_daily_brief_action_id(first) == build_daily_brief_action_id(second)


def test_combo_action_identity_adds_only_pair_and_preserves_ordinary_frozen_ids() -> None:
    first = _combo_action()
    second = _combo_action(pair_id="pair-nvda-100-111", call_contract="NVDA260821C00111000")
    noisy = deepcopy(first)
    noisy["metrics"].update({"rank": 9, "mid": 2.75})
    noisy["run_id"] = "another-run"

    assert build_daily_brief_action_id(first) != build_daily_brief_action_id(second)
    assert build_daily_brief_action_id(first) == build_daily_brief_action_id(noisy)
    with pytest.raises(ValueError, match="candidate_pair_id"):
        build_daily_brief_action_id(_combo_action(pair_id=None))

    ordinary = {
        "csp": _action(),
        "covered_call": {
            **_action(),
            "strategy_family": "covered_call",
            "option_type": "call",
            "strike": 110,
            "contract_symbol": "NVDA260821C00110000",
        },
        "close": {
            **_action(priority="P0", action_type="close_position"),
            "position_lot_id": "lot-baseline-put-1",
        },
    }
    assert {
        name: build_daily_brief_action_id(action)
        for name, action in ordinary.items()
    } == {
        "csp": "action-549581c47d9d4b532d021d4e",
        "covered_call": "action-49fe4dec6252b50a32f3f628",
        "close": "action-a8d565d8ea34ecbc4107248c",
    }


def test_strict_and_persisted_combo_action_id_validation_are_separate() -> None:
    current_action = _combo_action(strategy_group_id="real-group-1")
    current_action["action_id"] = build_daily_brief_action_id(current_action)
    current = _combo_brief(
        revision=0,
        actions=[current_action],
        candidate_items=[_combo_candidate_item(strategy_group_id="real-group-1")],
    )
    assert normalize_daily_decision_brief(current)["actions"][0]["action_id"] == current_action["action_id"]

    legacy_action = _combo_action(pair_id=None, strategy_group_id="pair-nvda-100-110")
    legacy_action["action_id"] = _legacy_combo_action_id(legacy_action)
    legacy = _combo_brief(
        revision=0,
        actions=[legacy_action],
        candidate_items=[
            _combo_candidate_item(
                pair_id="pair-nvda-100-110",
                strategy_group_id="pair-nvda-100-110",
            )
        ],
    )
    with pytest.raises(ValueError, match="candidate_pair_id"):
        normalize_daily_decision_brief(legacy)
    persisted = normalize_persisted_daily_decision_brief(legacy)
    assert persisted["actions"][0]["action_id"] == legacy_action["action_id"]
    assert "candidate_pair_id" not in persisted["actions"][0]

    tampered = deepcopy(legacy)
    tampered["actions"][0]["contract_symbol"] = "NVDA260821P00101000"
    with pytest.raises(ValueError, match="supported algorithm"):
        normalize_persisted_daily_decision_brief(tampered)


def test_persisted_combo_representative_accepts_old_group_shape_read_only() -> None:
    legacy_action = _combo_action(pair_id=None, strategy_group_id="old-group")
    legacy_action["action_id"] = _legacy_combo_action_id(legacy_action)
    legacy = _combo_brief(
        revision=0,
        actions=[legacy_action],
        candidate_items=[_combo_candidate_item(pair_id=None, strategy_group_id="old-group")],
    )
    normalized = normalize_persisted_daily_decision_brief(legacy)
    representative = normalized["candidate_index"][0]["representative"]
    assert representative["strategy_group_id"] == "old-group"
    assert "candidate_pair_id" not in representative
    with pytest.raises(ValueError, match="candidate_pair_id"):
        normalize_daily_decision_brief(legacy)


@pytest.mark.parametrize("raw_pair", [None, "  pair-nvda-100-110  "])
def test_persisted_legacy_combo_preserves_raw_pair_representation_for_digest(
    raw_pair: str | None,
) -> None:
    action = _combo_action(pair_id=None, strategy_group_id="pair-nvda-100-110")
    action["candidate_pair_id"] = raw_pair
    action["action_id"] = _legacy_combo_action_id(action)
    raw = _combo_brief(
        revision=0,
        actions=[action],
        candidate_items=[
            _combo_candidate_item(strategy_group_id="pair-nvda-100-110")
        ],
    )

    compatible_before = daily_brief_compatible_digests(raw)
    normalized = normalize_persisted_daily_decision_brief(raw)

    assert normalized["actions"][0]["candidate_pair_id"] == raw_pair
    assert daily_brief_compatible_digests(normalized) == compatible_before


def test_normalize_brief_builds_stable_ids_and_rejects_invalid_contracts() -> None:
    normalized = normalize_daily_decision_brief(_brief(revision=0, actions=[_action()]))
    assert normalized["brief_id"].startswith("daily-brief-")
    assert normalized["actions"][0]["action_id"].startswith("action-")
    assert normalized["actions"][0]["strike"] == "100"

    invalid = _brief(revision=0)
    invalid["actionability"] = "trade_now"
    with pytest.raises(ValueError, match="unsupported daily brief actionability"):
        normalize_daily_decision_brief(invalid)


def test_current_brief_requires_version_and_persisted_history_accepts_absence() -> None:
    versionless = _brief(revision=0, actions=[_action()])
    versionless.pop("schema_version")

    with pytest.raises(ValueError, match="requires schema_version"):
        normalize_daily_decision_brief(versionless)
    persisted = normalize_persisted_daily_decision_brief(versionless)
    assert persisted["schema_version"] == "daily_decision_brief.v1"


def test_candidate_evidence_hold_lifecycle_preserves_identity_without_false_invalidation() -> None:
    active = normalize_daily_decision_brief(_brief(revision=0, actions=[_action()]))
    unavailable_source = _brief(revision=1)
    unavailable_source["status"] = "degraded"
    unavailable_source["data_gaps"] = [
        {
            "scope": "strategy",
            "market": "US",
            "symbol": "NVDA",
            "strategy_family": "sell_put",
            "reason": "empty_chain",
        }
    ]
    held = reconcile_daily_decision_brief_evidence(active, unavailable_source)
    held_action = held["actions"][0]

    assert held_action["action_id"] == active["actions"][0]["action_id"]
    assert held_action["state"] == "observe"
    assert held_action["evidence_state"] == "unavailable"
    first_diff = diff_daily_decision_briefs(active, held)
    assert [item["change_type"] for item in first_diff["changes"]] == [
        "candidate_evidence_unavailable"
    ]

    held_again = reconcile_daily_decision_brief_evidence(held, {**unavailable_source, "revision": 2, "run_id": "run-2"})
    assert diff_daily_decision_briefs(held, held_again)["changes"] == []

    recovered = normalize_daily_decision_brief(_brief(revision=3, actions=[_action()]))
    assert [
        item["change_type"]
        for item in diff_daily_decision_briefs(held_again, recovered)["changes"]
    ] == ["candidate_evidence_recovered"]

    absent = normalize_daily_decision_brief(_brief(revision=3))
    assert [
        item["change_type"]
        for item in diff_daily_decision_briefs(held_again, absent)["changes"]
    ] == ["candidate_invalidated"]


def test_legacy_combo_hold_aligns_to_current_pair_and_recovers_with_real_ids() -> None:
    legacy = _combo_action(pair_id=None, strategy_group_id="pair-nvda-100-110", state="observe")
    legacy.update(
        {
            "action_id": _legacy_combo_action_id(legacy),
            "evidence_state": "unavailable",
            "evidence_gap_key": "US:NVDA:combo_yield:snapshot_unavailable",
            "evidence_reason": "snapshot_unavailable",
        }
    )
    current = _combo_action()
    current["action_id"] = build_daily_brief_action_id(current)
    previous_brief = _combo_brief(
        revision=0,
        actions=[legacy],
        candidate_items=[_combo_candidate_item(strategy_group_id="pair-nvda-100-110")],
    )
    current_brief = _combo_brief(revision=1, actions=[current], candidate_items=[_combo_candidate_item()])

    normalized_previous = normalize_persisted_daily_decision_brief(previous_brief)
    changes = diff_daily_decision_briefs(normalized_previous, current_brief)["changes"]
    assert [item["change_type"] for item in changes] == ["candidate_evidence_recovered"]
    assert changes[0]["before_action_id"] == legacy["action_id"]
    assert changes[0]["after_action_id"] == current["action_id"]
    assert changes[0]["action"]["action_id"] == current["action_id"]


def test_reconcile_combo_alignment_holds_only_the_still_missing_pair() -> None:
    nvda_legacy = _combo_action(pair_id=None, strategy_group_id="fake-group-nvda")
    nvda_legacy["action_id"] = _legacy_combo_action_id(nvda_legacy)
    amd_legacy = _combo_action(
        symbol="AMD",
        pair_id=None,
        put_contract="AMD260821P00100000",
        call_contract="AMD260821C00110000",
        strategy_group_id="fake-group-amd",
    )
    amd_legacy["action_id"] = _legacy_combo_action_id(amd_legacy)
    previous = _combo_brief(
        revision=0,
        actions=[nvda_legacy, amd_legacy],
        candidate_items=[
            _combo_candidate_item(strategy_group_id="fake-group-nvda"),
            _combo_candidate_item(
                symbol="AMD",
                pair_id="pair-amd-100-110",
                put_contract="AMD260821P00100000",
                call_contract="AMD260821C00110000",
                strategy_group_id="fake-group-amd",
            ),
        ],
    )
    nvda_current = _combo_action(strategy_group_id="real-trade-group")
    nvda_current["action_id"] = build_daily_brief_action_id(nvda_current)
    current = _combo_brief(
        revision=1,
        actions=[nvda_current],
        candidate_items=[_combo_candidate_item(strategy_group_id="real-trade-group")],
        data_gaps=[
            {
                "market": "US",
                "symbol": "AMD",
                "strategy_family": "combo_yield",
                "reason": "snapshot_unavailable",
            },
            {
                "market": "US",
                "symbol": "NVDA",
                "strategy_family": "combo_yield",
                "reason": "other_pair_partial_gap",
            },
        ],
    )

    reconciled = reconcile_daily_decision_brief_evidence(previous, current)

    assert [item["symbol"] for item in reconciled["actions"]] == ["NVDA", "AMD"]
    held = reconciled["actions"][1]
    assert held["action_id"] == amd_legacy["action_id"]
    assert held["state"] == "observe"
    assert held["evidence_reason"] == "snapshot_unavailable"
    assert held["strategy_group_id"] == "fake-group-amd"


@pytest.mark.parametrize("conflict", ["pair_binding", "missing_legs", "ambiguous"])
def test_combo_cross_algorithm_alignment_never_guesses(conflict: str) -> None:
    legacy = _combo_action(pair_id=None, strategy_group_id="legacy-group")
    legacy["action_id"] = _legacy_combo_action_id(legacy)
    previous_actions = [legacy]
    current = _combo_action()
    current["action_id"] = build_daily_brief_action_id(current)
    current_items = [_combo_candidate_item()]
    if conflict == "pair_binding":
        current["candidate_pair_id"] = "pair-conflicting"
        current["action_id"] = build_daily_brief_action_id(current)
        current_items = [_combo_candidate_item(pair_id="pair-conflicting")]
    elif conflict == "missing_legs":
        legacy["metrics"].pop("call_contract_symbol")
        legacy["action_id"] = _legacy_combo_action_id(legacy)
    else:
        duplicate = deepcopy(legacy)
        duplicate["strategy_group_id"] = "another-legacy-group"
        duplicate["action_id"] = _legacy_combo_action_id(duplicate)
        previous_actions.append(duplicate)

    previous = _combo_brief(
        revision=0,
        actions=previous_actions,
        candidate_items=[_combo_candidate_item(strategy_group_id="legacy-group")],
    )
    current_brief = _combo_brief(revision=1, actions=[current], candidate_items=current_items)
    change_types = {
        item["change_type"]
        for item in diff_daily_decision_briefs(previous, current_brief)["changes"]
    }
    assert change_types == {"candidate_added", "candidate_invalidated"}




def test_candidate_identity_is_canonical_stable_and_contract_independent() -> None:
    first = build_daily_brief_candidate_identity(account="LX", market="hk", symbol="POP", strategy_family="sell_put")
    second = build_daily_brief_candidate_identity(
        account="lx", market="HK", symbol="9992.HK", strategy_family="sell_put"
    )

    assert first == second == "candidate:v1:lx:HK:9992.HK:sell_put"
    assert build_daily_brief_candidate_identity(
        account="lx", market="US", symbol="NVDA", strategy_family="sell_call"
    ) == "candidate:v1:lx:US:NVDA:covered_call"


def test_candidate_identity_is_stable_across_python_hash_seeds() -> None:
    code = (
        "from domain.domain.daily_decision_brief import build_daily_brief_candidate_identity as f;"
        "print(f(account='lx', market='HK', symbol='9992.HK', strategy_family='sell_put'))"
    )
    outputs = {
        subprocess.check_output(
            [sys.executable, "-c", code],
            text=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).strip()
        for seed in ("1", "987654")
    }

    assert outputs == {"candidate:v1:lx:HK:9992.HK:sell_put"}


def test_candidate_identity_rejects_cross_market_or_unknown_family() -> None:
    with pytest.raises(ValueError, match="does not belong"):
        build_daily_brief_candidate_identity(account="lx", market="HK", symbol="NVDA", strategy_family="sell_put")
    with pytest.raises(ValueError, match="unsupported candidate strategy"):
        build_daily_brief_candidate_identity(account="lx", market="US", symbol="NVDA", strategy_family="close_advice")


def test_non_live_brief_cannot_expose_alertable_candidate_index() -> None:
    planning = _brief(revision=0, actionability="planning_only", actions=[_action()])
    assert normalize_daily_decision_brief(planning)["candidate_index"] == []

    planning["candidate_index"] = [
        {
            "identity": "candidate:v1:lx:US:NVDA:sell_put",
            "symbol": "NVDA",
            "strategy_family": "sell_put",
            "representative": {
                "contract_symbol": "NVDA260821P00100000",
                "expiration": "2026-08-21",
                "strike": 100,
                "capacity": {"contracts_available": 1},
            },
            "contract_count": 1,
        }
    ]
    with pytest.raises(ValueError, match="only valid for live_actionable"):
        normalize_daily_decision_brief(planning)


def test_explicit_candidate_index_rejects_ineligible_representative() -> None:
    payload = _brief(revision=0)
    payload["candidate_index"] = [
        {
            "identity": "candidate:v1:lx:US:NVDA:sell_put",
            "symbol": "NVDA",
            "strategy_family": "sell_put",
            "representative": {},
            "contract_count": 1,
        }
    ]
    with pytest.raises(ValueError, match="capacity must be at least one"):
        normalize_daily_decision_brief(payload)

    payload["candidate_index"][0]["representative"] = {
        "contract_symbol": "NVDA260821P00100000",
        "expiration": "2026-08-21",
        "strike": 100,
        "capacity": {"contracts_available": 0},
    }
    with pytest.raises(ValueError, match="capacity must be at least one"):
        normalize_daily_decision_brief(payload)


def test_old_brief_without_additive_fields_remains_readable() -> None:
    normalized = normalize_daily_decision_brief(_brief(revision=0, actions=[_action()]))

    assert normalized["funds"] == {
        "as_of_utc": "",
        "cash_total_by_currency": {},
        "option_opening_available_by_currency": {},
        "available": False,
        "reason": "not_recorded",
    }
    assert normalized["candidate_index"][0]["identity"] == "candidate:v1:lx:US:NVDA:sell_put"
    assert normalized["candidate_index"][0]["contract_count"] == 1


@pytest.fixture(params=[normalize_daily_decision_brief, normalize_persisted_daily_decision_brief],
                ids=["current", "persisted"])
def funds_normalizer(request):
    return request.param


def _characterized_funds(**fields) -> dict:
    return {
        "as_of_utc": "",
        "cash_total_by_currency": {},
        "option_opening_available_by_currency": {},
        "available": False,
        "reason": "unavailable",
        **fields,
    }


def _assert_funds_characterization(normalize, fields: dict, expected_funds: dict) -> None:
    payload = {**_brief(revision=0), **deepcopy(fields)}
    original = deepcopy(payload)
    expected = {
        **_brief(revision=0),
        "brief_id": "daily-brief-ec8386876fb6e20d4972d3a2",
        "candidate_index": [],
        "funds": expected_funds,
    }
    actual = normalize(payload)
    assert actual == expected
    # Also distinguish float conversion and signed zero from equal int values.
    assert json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(
        expected, sort_keys=True, allow_nan=False
    )
    assert payload == original


@pytest.mark.parametrize(("fields", "expected"), [
    pytest.param({}, _characterized_funds(reason="not_recorded"), id="absent"),
    pytest.param({"funds": None}, _characterized_funds(reason="not_recorded"), id="null"),
    pytest.param({"funds": {}}, _characterized_funds(), id="empty-object"),
    pytest.param({"funds": {"assignment_pending": None}}, _characterized_funds(), id="null-pending"),
    pytest.param({"funds": {"available": "false", "reason": 0}},
                 _characterized_funds(available=True, reason="ok"), id="truthy-available"),
    pytest.param({"funds": {"available": [], "reason": "  "}},
                 _characterized_funds(reason=""), id="blank-reason"),
    pytest.param({"funds": {
        "cash_total_by_currency": None, "option_opening_available_by_currency": None,
        "cash_secured_unavailable_by_symbol": None, "cash_secured_unavailable_by_ccy": None,
        "cash_secured_pending_by_symbol_by_ccy": None, "fx_pairs": None,
        "cash_total_cny_unavailable_reason": None, "option_opening_cny_unavailable_reason": False,
        "fx_snapshot_sha256": 0,
    }}, _characterized_funds(
        cash_secured_unavailable_by_symbol={}, cash_secured_unavailable_by_ccy={},
        cash_secured_pending_by_symbol_by_ccy={}, fx_pairs={},
        cash_total_cny_unavailable_reason="", option_opening_cny_unavailable_reason="",
        fx_snapshot_sha256="",
    ), id="explicit-null-maps-and-falsy-text"),
])
def test_funds_characterization_defaults(funds_normalizer, fields, expected) -> None:
    _assert_funds_characterization(funds_normalizer, fields, expected)


def test_funds_characterization_complete_output(funds_normalizer) -> None:
    funds = {
        "as_of_utc": " 2026-07-20T21:39:30+08:00 ", "available": 1, "reason": " ok ",
        "cash_total_by_currency": {" usd ": "12.5", "hkd": -3, "USD": "15.5"},
        "option_opening_available_by_currency": {" hkd ": "-4.25", "USD": 0},
        "assignment_pending": {
            "status": " verified_mmf ", "reason": " reconciled ", "currency": " usd ",
            "pending_amount": "12.5", "adjustment": 0, "ignored": True,
            "items": [
                {"status": " none ", "reason": None, "currency": " hkd ", "pending_amount": None},
                {"status": "matched", "reason": " settled ", "currency": " usd ",
                 "pending_amount": 2, "adjustment": "1.25", "ignored": True},
                {"status": "unmatched", "pending_amount": "0", "adjustment": "-0.0"},
            ],
        },
        "cash_secured_unavailable_by_symbol": {" PDD ": " missing ", 7: None},
        "cash_secured_unavailable_by_ccy": {" usd ": [" PDD ", 7, None]},
        "cash_secured_pending_by_symbol_by_ccy": {" PDD ": {" usd ": "-1.25"}, 7: None},
        "cash_total_cny": "100.5", "cash_secured_total_cny": None, "option_opening_available_cny": -5,
        "cash_total_reliable": True, "option_opening_reliable": False,
        "cash_total_cny_unavailable_reason": " stale ", "option_opening_cny_unavailable_reason": 7,
        "fx_snapshot_sha256": " snapshot ",
        "fx_pairs": {
            "USDCNY": {"source": " batch ", "quote_at_utc": " not-a-date ",
                       "quality": " verified ", "reason": None, "rate": "ignored"},
            "HKDCNY": None, "EURCNY": [], "usdcny": [],
        },
        "ignored": "discarded",
    }
    expected = _characterized_funds(
        as_of_utc="2026-07-20T13:39:30+00:00", available=True, reason="ok",
        cash_total_by_currency={"HKD": -3.0, "USD": 15.5},
        option_opening_available_by_currency={"HKD": -4.25, "USD": 0.0},
        assignment_pending={
            "status": "verified_mmf", "reason": "reconciled", "currency": "USD",
            "pending_amount": 12.5, "adjustment": 0.0,
            "items": [
                {"status": "none", "reason": "", "currency": "HKD", "pending_amount": None, "adjustment": None},
                {"status": "matched", "reason": "settled", "currency": "USD", "pending_amount": 2.0,
                 "adjustment": 1.25},
                {"status": "unmatched", "reason": "", "currency": "", "pending_amount": 0.0, "adjustment": -0.0},
            ],
        },
        cash_secured_unavailable_by_symbol={" PDD ": "missing", "7": ""},
        cash_secured_unavailable_by_ccy={" usd ": [" PDD ", "7", "None"]},
        cash_secured_pending_by_symbol_by_ccy={" PDD ": {"USD": -1.25}, "7": {}},
        cash_total_cny=100.5, cash_secured_total_cny=None, option_opening_available_cny=-5.0,
        cash_total_reliable=True, option_opening_reliable=False,
        cash_total_cny_unavailable_reason="stale", option_opening_cny_unavailable_reason="7",
        fx_snapshot_sha256="snapshot",
        fx_pairs={
            "USDCNY": {"source": "batch", "quote_at_utc": "not-a-date", "quality": "verified", "reason": ""},
            "HKDCNY": {"source": "", "quote_at_utc": "", "quality": "", "reason": ""},
        },
    )
    _assert_funds_characterization(funds_normalizer, {"funds": funds}, expected)


@pytest.mark.parametrize("status", ["none", "matched", "unmatched", "verified_mmf"])
def test_funds_characterization_summary_status(funds_normalizer, status) -> None:
    _assert_funds_characterization(
        funds_normalizer, {"funds": {"assignment_pending": {"status": f" {status} ", "items": []}}},
        _characterized_funds(assignment_pending={
            "status": status, "reason": "", "currency": "", "pending_amount": None, "adjustment": None, "items": [],
        }),
    )


@pytest.mark.parametrize("items", [None, (), ({"status": "invalid"},), {}, "invalid", 1, False])
def test_funds_characterization_nonlist_items_are_omitted(funds_normalizer, items) -> None:
    _assert_funds_characterization(
        funds_normalizer, {"funds": {"assignment_pending": {"status": "none", "items": items}}},
        _characterized_funds(assignment_pending={
            "status": "none", "reason": "", "currency": "", "pending_amount": None, "adjustment": None,
        }),
    )


@pytest.mark.parametrize("location", ["summary", "item"])
@pytest.mark.parametrize("key", ["pending_amount", "adjustment"])
@pytest.mark.parametrize(("raw", "amount"), [
    pytest.param(None, None, id="null"), pytest.param(0, 0.0, id="zero"),
    pytest.param("-0.0", -0.0, id="negative-zero"), pytest.param(12, 12.0, id="integer"),
    pytest.param(" 1.25e2 ", 125.0, id="numeric-string"),
    pytest.param(Decimal("0.125"), 0.125, id="decimal"), pytest.param(1e308, 1e308, id="large-finite"),
])
def test_funds_characterization_valid_pending_amount(funds_normalizer, location, key, raw, amount) -> None:
    pending = {"status": "matched", key: raw}
    expected = {"status": "matched", "reason": "", "currency": "", "pending_amount": None, "adjustment": None,
                key: amount}
    if location == "item":
        pending = {"status": "none", "items": [pending]}
        expected = {"status": "none", "reason": "", "currency": "", "pending_amount": None, "adjustment": None,
                    "items": [expected]}
    _assert_funds_characterization(funds_normalizer, {"funds": {"assignment_pending": pending}},
                                 _characterized_funds(assignment_pending=expected))


@pytest.mark.parametrize("location", ["summary", "item"])
@pytest.mark.parametrize("key", ["pending_amount", "adjustment"])
@pytest.mark.parametrize(("raw", "message", "cause_type"), [
    pytest.param(True, "must be finite", type(None), id="true"),
    pytest.param(False, "must be finite", type(None), id="false"),
    pytest.param("bad", "must be finite", ValueError, id="invalid-string"),
    pytest.param([], "must be finite", TypeError, id="invalid-type"),
    pytest.param(10 ** 400, "must be finite", OverflowError, id="overflow"),
    pytest.param(float("nan"), "must be nonnegative and finite", type(None), id="nan"),
    pytest.param(float("inf"), "must be nonnegative and finite", type(None), id="infinity"),
    pytest.param("-inf", "must be nonnegative and finite", type(None), id="negative-infinity-string"),
    pytest.param(-1, "must be nonnegative and finite", type(None), id="negative"),
])
def test_funds_characterization_invalid_pending_amount(funds_normalizer, location, key, raw, message, cause_type):
    pending = {"status": "matched", key: raw}
    path = "funds.assignment_pending"
    if location == "item":
        pending = {"status": "none", "items": [{"status": "none"}, pending]}
        path += ".items[1]"
    with pytest.raises(ValueError) as caught:
        funds_normalizer({**_brief(revision=0), "funds": {"assignment_pending": pending}})
    assert type(caught.value) is ValueError
    assert str(caught.value) == f"{path}.{key} {message}"
    assert type(caught.value.__cause__) is cause_type


@pytest.mark.parametrize(("funds", "message"), [
    pytest.param([], "funds must be an object", id="funds-object"),
    pytest.param({"as_of_utc": "bad"}, "invalid ISO datetime: bad", id="timestamp"),
    pytest.param({"cash_total_by_currency": []}, "funds.cash_total_by_currency must be an object", id="cash-map"),
    pytest.param({"option_opening_available_by_currency": {"": 1}},
                 "funds.option_opening_available_by_currency contains an invalid currency or amount", id="empty-currency"),
    pytest.param({"cash_total_by_currency": {"usd": True}},
                 "funds.cash_total_by_currency contains an invalid currency or amount", id="boolean-cash"),
    pytest.param({"cash_total_by_currency": {"usd": "bad"}},
                 "funds.cash_total_by_currency.USD must be a finite number", id="invalid-cash"),
    pytest.param({"option_opening_available_by_currency": {"usd": float("inf")}},
                 "funds.option_opening_available_by_currency.USD must be a finite number", id="infinite-available"),
    pytest.param({"assignment_pending": []}, "funds.assignment_pending must be an object", id="pending-object"),
    pytest.param({"assignment_pending": {}}, "funds.assignment_pending has invalid status", id="missing-status"),
    pytest.param({"assignment_pending": {"status": "MATCHED"}},
                 "funds.assignment_pending has invalid status", id="case-sensitive-summary-status"),
    pytest.param({"assignment_pending": {"status": "none", "items": [None]}},
                 "funds.assignment_pending.items has invalid status", id="null-item-status"),
    pytest.param({"assignment_pending": {"status": "none", "items": [{"status": "verified_mmf"}]}},
                 "funds.assignment_pending.items has invalid status", id="summary-only-status"),
    pytest.param({"assignment_pending": {"status": "none", "items": [{"status": "MATCHED"}]}},
                 "funds.assignment_pending.items has invalid status", id="case-sensitive-item-status"),
    pytest.param({"assignment_pending": {"status": "none", "items": [{"status": "none"}, []]}},
                 "funds.assignment_pending.items[1] must be an object", id="indexed-item-object"),
    pytest.param({"cash_secured_unavailable_by_symbol": []},
                 "funds.cash_secured_unavailable_by_symbol must be an object", id="unavailable-symbol-map"),
    pytest.param({"cash_secured_unavailable_by_ccy": []},
                 "funds.cash_secured_unavailable_by_ccy must be an object", id="unavailable-currency-map"),
    pytest.param({"cash_secured_unavailable_by_ccy": {"USD": ()}},
                 "funds.cash_secured_unavailable_by_ccy symbols must be a list", id="symbols-list"),
    pytest.param({"cash_secured_pending_by_symbol_by_ccy": []},
                 "funds.cash_secured_pending_by_symbol_by_ccy must be an object", id="secured-symbol-map"),
    pytest.param({"cash_secured_pending_by_symbol_by_ccy": {"PDD": []}},
                 "funds.cash_secured_pending_by_symbol_by_ccy.amounts must be an object", id="secured-amount-map"),
    pytest.param({"cash_secured_pending_by_symbol_by_ccy": {"PDD": {"usd": float("nan")}}},
                 "funds.cash_secured_pending_by_symbol_by_ccy.amounts.USD must be a finite number", id="secured-nan"),
    pytest.param({"fx_pairs": []}, "funds.fx_pairs must be an object", id="fx-map"),
    pytest.param({"fx_pairs": {"USDCNY": []}}, "funds.fx_pairs.USDCNY must be an object", id="usd-fx-row"),
    pytest.param({"fx_pairs": {"HKDCNY": []}}, "funds.fx_pairs.HKDCNY must be an object", id="hkd-fx-row"),
])
def test_funds_characterization_invalid_structure(funds_normalizer, funds, message) -> None:
    with pytest.raises(ValueError) as caught:
        funds_normalizer({**_brief(revision=0), "funds": funds})
    assert type(caught.value) is ValueError
    assert str(caught.value) == message


@pytest.mark.parametrize(("raw", "amount"), [
    pytest.param(None, None, id="null"), pytest.param("-12.5", -12.5, id="negative-string"),
    pytest.param(0, 0.0, id="zero"), pytest.param(Decimal("1.25"), 1.25, id="decimal"),
    pytest.param(float("nan"), None, id="nan"), pytest.param(float("inf"), None, id="infinity"),
    pytest.param("-inf", None, id="negative-infinity-string"), pytest.param("NaN", None, id="nan-string"),
])
def test_funds_characterization_cny_conversion_and_cleanup(funds_normalizer, raw, amount) -> None:
    keys = ("cash_total_cny", "cash_secured_total_cny", "option_opening_available_cny")
    _assert_funds_characterization(funds_normalizer, {"funds": dict.fromkeys(keys, raw)},
                                 _characterized_funds(**dict.fromkeys(keys, amount)))


@pytest.mark.parametrize("key", ["cash_total_cny", "cash_secured_total_cny", "option_opening_available_cny"])
@pytest.mark.parametrize(("raw", "error_type", "cause_type"), [
    pytest.param(True, ValueError, type(None), id="true"),
    pytest.param(False, ValueError, type(None), id="false"),
    pytest.param("bad", ValueError, type(None), id="invalid-string"),
    pytest.param([], ValueError, type(None), id="invalid-type"),
    pytest.param(10 ** 400, OverflowError, type(None), id="uncaught-overflow"),
])
def test_funds_characterization_cny_error_contract(funds_normalizer, key, raw, error_type, cause_type) -> None:
    with pytest.raises(error_type) as caught:
        funds_normalizer({**_brief(revision=0), "funds": {key: raw}})
    assert type(caught.value) is error_type
    assert str(caught.value) == (
        "int too large to convert to float" if error_type is OverflowError else f"funds.{key} must be a number"
    )
    assert type(caught.value.__cause__) is cause_type


@pytest.mark.parametrize("key", ["cash_total_reliable", "option_opening_reliable"])
@pytest.mark.parametrize("raw", [None, 0, 1, "true"])
def test_funds_characterization_reliability_requires_bool(funds_normalizer, key, raw) -> None:
    with pytest.raises(ValueError) as caught:
        funds_normalizer({**_brief(revision=0), "funds": {key: raw}})
    assert type(caught.value) is ValueError
    assert str(caught.value) == f"funds.{key} must be a boolean"


@pytest.mark.parametrize(("funds", "message"), [
    pytest.param({"as_of_utc": "bad", "cash_total_by_currency": []},
                 "invalid ISO datetime: bad", id="timestamp-before-cash"),
    pytest.param({"cash_total_by_currency": [], "option_opening_available_by_currency": []},
                 "funds.cash_total_by_currency must be an object", id="cash-before-available"),
    pytest.param({"option_opening_available_by_currency": [], "assignment_pending": {}},
                 "funds.option_opening_available_by_currency must be an object", id="available-before-pending"),
    pytest.param({"assignment_pending": {"status": "bad", "pending_amount": True}},
                 "funds.assignment_pending has invalid status", id="status-before-summary-amount"),
    pytest.param({"assignment_pending": {"status": "none", "pending_amount": True, "adjustment": True}},
                 "funds.assignment_pending.pending_amount must be finite", id="summary-amount-before-adjustment"),
    pytest.param({"assignment_pending": {"status": "none", "adjustment": True, "items": [[]]}},
                 "funds.assignment_pending.adjustment must be finite", id="summary-before-items"),
    pytest.param({"assignment_pending": {"status": "none", "items": [{"status": "bad", "pending_amount": True}]}},
                 "funds.assignment_pending.items has invalid status", id="item-status-before-amount"),
    pytest.param({"assignment_pending": {"status": "none", "items": [
        {"status": "none", "pending_amount": True, "adjustment": True}]}},
        "funds.assignment_pending.items[0].pending_amount must be finite", id="item-amount-before-adjustment"),
    pytest.param({"assignment_pending": {"status": "none", "items": [
        {"status": "none", "adjustment": True}, {"status": "bad"}]}},
        "funds.assignment_pending.items[0].adjustment must be finite", id="item-list-order"),
    pytest.param({"assignment_pending": {}, "cash_secured_unavailable_by_symbol": []},
                 "funds.assignment_pending has invalid status", id="pending-before-secured"),
    pytest.param({"cash_secured_unavailable_by_symbol": [], "cash_secured_unavailable_by_ccy": []},
                 "funds.cash_secured_unavailable_by_symbol must be an object", id="symbol-before-currency"),
    pytest.param({"cash_secured_unavailable_by_ccy": [], "cash_secured_pending_by_symbol_by_ccy": []},
                 "funds.cash_secured_unavailable_by_ccy must be an object", id="unavailable-before-pending-secured"),
    pytest.param({"cash_secured_pending_by_symbol_by_ccy": [], "cash_total_cny": True},
                 "funds.cash_secured_pending_by_symbol_by_ccy must be an object", id="secured-before-cny"),
    pytest.param({"cash_total_cny": True, "cash_secured_total_cny": True},
                 "funds.cash_total_cny must be a number", id="cash-before-secured-cny"),
    pytest.param({"cash_secured_total_cny": True, "option_opening_available_cny": True},
                 "funds.cash_secured_total_cny must be a number", id="secured-before-opening-cny"),
    pytest.param({"option_opening_available_cny": True, "cash_total_reliable": None},
                 "funds.option_opening_available_cny must be a number", id="cny-before-reliability"),
    pytest.param({"cash_total_reliable": None, "option_opening_reliable": None},
                 "funds.cash_total_reliable must be a boolean", id="cash-before-opening-reliability"),
    pytest.param({"option_opening_reliable": None, "fx_pairs": []},
                 "funds.option_opening_reliable must be a boolean", id="reliability-before-fx"),
    pytest.param({"fx_pairs": {"HKDCNY": [], "USDCNY": []}},
                 "funds.fx_pairs.USDCNY must be an object", id="usd-before-hkd-regardless-of-input-order"),
])
def test_funds_characterization_validation_order(funds_normalizer, funds, message) -> None:
    with pytest.raises(ValueError) as caught:
        funds_normalizer({**_brief(revision=0), "funds": funds})
    assert type(caught.value) is ValueError
    assert str(caught.value) == message


def test_effective_actionability_downgrades_expired_live_brief() -> None:
    brief = _brief(revision=0, actions=[_action()])
    assert effective_daily_brief_actionability(
        brief,
        now_utc=datetime(2026, 7, 20, 19, 59, tzinfo=timezone.utc),
    ) == "live_actionable"
    assert effective_daily_brief_actionability(
        brief,
        now_utc=datetime(2026, 7, 20, 20, 0, tzinfo=timezone.utc),
    ) == "planning_only"

    missing_expiry = deepcopy(brief)
    missing_expiry["valid_until_utc"] = ""
    assert effective_daily_brief_actionability(missing_expiry) == "planning_only"


def test_diff_marks_blocked_and_recovered_as_material() -> None:
    ready = _brief(revision=0, actions=[_action()])
    blocked = _brief(revision=1, actionability="blocked", actions=[])
    blocked_change = diff_daily_decision_briefs(ready, blocked)
    assert blocked_change["material"] is True
    assert {item["change_type"] for item in blocked_change["changes"]} >= {"blocked", "candidate_invalidated"}

    recovered = _brief(revision=2, actions=[_action()])
    recovery_change = diff_daily_decision_briefs(blocked, recovered)
    assert recovery_change["material"] is True
    assert "recovered" in {item["change_type"] for item in recovery_change["changes"]}


def test_diff_marks_p0_add_upgrade_and_high_priority_invalidation() -> None:
    empty = _brief(revision=0)
    p0 = _brief(revision=1, actions=[_action(priority="P0")])
    assert "candidate_added" in {item["change_type"] for item in diff_daily_decision_briefs(empty, p0)["changes"]}

    p1 = _brief(revision=0, actions=[_action(priority="P1")])
    upgraded = _brief(revision=1, actions=[_action(priority="P0")])
    assert "candidate_priority_upgraded_to_p0" in {
        item["change_type"] for item in diff_daily_decision_briefs(p1, upgraded)["changes"]
    }

    invalid = _brief(revision=1, actions=[_action(priority="P1", state="invalidated")])
    assert "candidate_invalidated" in {item["change_type"] for item in diff_daily_decision_briefs(p1, invalid)["changes"]}


def test_diff_new_p1_candidate_is_material_but_p2_observe_is_not() -> None:
    empty = _brief(revision=0)
    p1 = _brief(revision=1, actions=[_action(priority="P1")])
    p2 = _brief(revision=1, actions=[_action(priority="P2", state="observe")])

    assert diff_daily_decision_briefs(empty, p1)["material"] is True
    assert diff_daily_decision_briefs(empty, p2)["material"] is False


@pytest.mark.parametrize("prior_state", ["blocked", "observe", "invalidated"])
def test_diff_marks_existing_high_priority_action_becoming_active_as_material(prior_state: str) -> None:
    previous = _brief(revision=0, actions=[_action(priority="P0", state=prior_state)])
    current = _brief(revision=1, actions=[_action(priority="P0", state="active")])

    diff = diff_daily_decision_briefs(previous, current)

    assert diff["material"] is True
    assert "candidate_added" in {item["change_type"] for item in diff["changes"]}


def test_diff_marks_existing_p2_action_crossing_into_active_p1_as_material() -> None:
    previous = _brief(revision=0, actions=[_action(priority="P2", state="active")])
    current = _brief(revision=1, actions=[_action(priority="P1", state="active")])

    diff = diff_daily_decision_briefs(previous, current)

    assert diff["material"] is True
    assert "candidate_added" in {item["change_type"] for item in diff["changes"]}


def test_diff_capacity_uses_candidate_whole_contracts_not_top_level_cash_noise() -> None:
    first = _brief(revision=0, actions=[_action(contracts_available=1)])
    top_level_noise = _brief(revision=1, actions=[_action(contracts_available=1)], put_contracts=9, call_contracts=7)
    top_level_noise["capacity"]["sell_put"]["cash_free"] = 20500.0
    assert diff_daily_decision_briefs(first, top_level_noise)["material"] is False

    changed = _brief(revision=2, actions=[_action(contracts_available=2)])
    diff = diff_daily_decision_briefs(first, changed)
    assert diff["material"] is True
    capacity_change = next(item for item in diff["changes"] if item["change_type"] == "candidate_capacity_changed")
    assert (capacity_change["before"], capacity_change["after"]) == (1, 2)
    assert capacity_change["action"]["expiration"] == "2026-08-21"
    assert capacity_change["action"]["strike"] == "100"


def test_diff_ignores_same_action_price_rank_and_return_changes() -> None:
    first = _brief(revision=0, actions=[_action(rank=1, annualized_return=0.20)])
    second = _brief(revision=1, actions=[_action(rank=5, annualized_return=0.11)])
    second["actions"][0]["metrics"]["mid"] = 1.25

    diff = diff_daily_decision_briefs(first, second)
    assert diff["material"] is False
    assert diff["changes"] == []


def test_diff_rejects_cross_market_or_cross_account_comparison() -> None:
    first = _brief(revision=0)
    second = _brief(revision=1)
    second["market"] = "HK"
    with pytest.raises(ValueError, match="identity mismatch"):
        diff_daily_decision_briefs(first, second)


def test_normalize_rejects_duplicate_stable_action_identity() -> None:
    duplicate = _brief(revision=0, actions=[_action(), _action(rank=2, annualized_return=0.15)])
    with pytest.raises(ValueError, match="duplicate daily brief action_id"):
        normalize_daily_decision_brief(duplicate)


def test_diff_marks_high_priority_downgrade_as_material() -> None:
    p0 = _brief(revision=0, actions=[_action(priority="P0")])
    p1 = _brief(revision=1, actions=[_action(priority="P1")])
    p2 = _brief(revision=2, actions=[_action(priority="P2")])

    assert "candidate_priority_downgraded" in {item["change_type"] for item in diff_daily_decision_briefs(p0, p1)["changes"]}
    assert "candidate_priority_downgraded" in {item["change_type"] for item in diff_daily_decision_briefs(p1, p2)["changes"]}


def test_candidate_transition_emits_one_semantic_change_before_capacity() -> None:
    previous = _brief(revision=0, actions=[_action(priority="P1", state="active", contracts_available=2)])
    blocked = _brief(revision=1, actions=[_action(priority="P0", state="blocked", contracts_available=1)])

    diff = diff_daily_decision_briefs(previous, blocked)

    assert [item["change_type"] for item in diff["changes"]] == ["candidate_invalidated"]


def test_true_close_actions_keep_action_vocabulary() -> None:
    close = _action(priority="P0", action_type="close_position")
    added = diff_daily_decision_briefs(_brief(revision=0), _brief(revision=1, actions=[close]))
    assert "p0_added" in {item["change_type"] for item in added["changes"]}

    invalid = deepcopy(close)
    invalid["state"] = "observe"
    removed = diff_daily_decision_briefs(_brief(revision=1, actions=[close]), _brief(revision=2, actions=[invalid]))
    assert "action_invalidated" in {item["change_type"] for item in removed["changes"]}


def test_material_diff_digest_ignores_title_and_reason_copy_changes() -> None:
    previous = _brief(revision=0, actions=[_action(priority="P1")])
    first_invalid = _action(priority="P1", state="invalidated")
    first_invalid.update({"title": "候选失效", "reason": "价格越过阈值"})
    second_invalid = deepcopy(first_invalid)
    second_invalid.update({"title": "主行动已失效", "reason": "最新价格不再满足条件"})

    first = _brief(revision=1, actions=[first_invalid])
    second = _brief(revision=2, actions=[second_invalid])
    assert diff_daily_decision_briefs(previous, first)["material_diff_digest"] == diff_daily_decision_briefs(
        previous, second
    )["material_diff_digest"]


def test_daily_brief_digest_handles_non_finite_nested_values_deterministically() -> None:
    with_nan = _brief(revision=0)
    with_nan["capacity"]["sell_put"]["cash_free"] = float("nan")
    with_none = _brief(revision=0)
    with_none["capacity"]["sell_put"]["cash_free"] = None

    assert daily_brief_digest(with_nan) == daily_brief_digest(with_none)
    assert normalize_daily_decision_brief(with_nan) == normalize_daily_decision_brief(with_none)
    assert with_nan["capacity"]["sell_put"]["cash_free"] != with_nan["capacity"]["sell_put"]["cash_free"]


def test_daily_brief_digest_compatibility_preserves_exact_retired_overlay_shape() -> None:
    historical = _brief(revision=0)
    historical["ai_decision_advice"] = {"status": "completed", "opaque": {"value": 1}}
    historical["ai_decision_advice_evidence_index"] = {"symbols": []}
    compatible = daily_brief_compatible_digests(historical)
    assert len(compatible) == 2

    materialized = normalize_daily_decision_brief(historical)
    assert "ai_decision_advice" not in materialized
    assert "ai_decision_advice_evidence_index" not in materialized
    assert daily_brief_compatible_digests(materialized) == (compatible[0],)

    tampered = deepcopy(historical)
    tampered["strategy_summary"] = "different strategy facts"
    assert compatible[1] not in daily_brief_compatible_digests(tampered)

    tampered_overlay = deepcopy(historical)
    tampered_overlay["ai_decision_advice"]["opaque"]["value"] = 2
    assert compatible[1] not in daily_brief_compatible_digests(tampered_overlay)


def test_diff_emits_candidate_bound_event_material_changes() -> None:
    previous = _brief(revision=0, actions=[_action(event_risk=_event_risk("confirmed_none"))])
    current = _brief(revision=1, actions=[_action(event_risk=_event_risk("confirmed_event", date="2026-08-05"))])
    previous["market_trading_date"] = current["market_trading_date"] = "2026-07-21"

    diff = diff_daily_decision_briefs(previous, current)
    change = next(item for item in diff["changes"] if item["change_type"] == "candidate_event_added")

    assert diff["material"] is True
    assert change["action"]["contract_symbol"] == "NVDA260821P00100000"
    assert change["after_event_risk"]["nearest_event"]["event_date"] == "2026-08-05"


def test_diff_ignores_event_changes_for_never_important_candidate() -> None:
    previous_action = _action(priority="P2", state="observe", event_risk=_event_risk("confirmed_none"))
    current_action = _action(
        priority="P2",
        state="observe",
        event_risk=_event_risk("confirmed_event", date="2026-08-05"),
    )
    previous = _brief(revision=0, actions=[previous_action])
    current = _brief(revision=1, actions=[current_action])
    previous["market_trading_date"] = current["market_trading_date"] = "2026-07-21"

    diff = diff_daily_decision_briefs(previous, current)

    assert diff["material"] is False
    assert not any(item["change_type"].startswith("candidate_event_") for item in diff["changes"])


def test_daily_brief_notification_decision_matrix() -> None:
    cases = [
        ({"ran_scan": False, "pipeline_reliable": False, "fixed_due": False, "pending_candidate_identities": [], "retryable_envelope_kind": "fixed_report"}, "retry_exact"),
        ({"ran_scan": False, "pipeline_reliable": False, "fixed_due": False, "pending_candidate_identities": []}, "none"),
        ({"ran_scan": True, "pipeline_reliable": False, "fixed_due": True, "pending_candidate_identities": []}, "fixed_failure"),
        ({"ran_scan": True, "pipeline_reliable": False, "fixed_due": False, "pending_candidate_identities": ["candidate:v1:lx:US:NVDA:sell_put"]}, "none"),
        ({"ran_scan": True, "pipeline_reliable": True, "fixed_due": True, "pending_candidate_identities": ["candidate:v1:lx:US:NVDA:sell_put"]}, "fixed_report"),
        ({"ran_scan": True, "pipeline_reliable": True, "fixed_due": False, "pending_candidate_identities": ["candidate:v1:lx:US:NVDA:sell_put"]}, "candidate_alert"),
        ({"ran_scan": True, "pipeline_reliable": True, "fixed_due": False, "pending_candidate_identities": []}, "none"),
    ]

    for inputs, expected in cases:
        assert decide_daily_brief_notification(**inputs)["action"] == expected


def test_combined_persisted_normalization_derives_exact_legacy_digest_once(monkeypatch):
    import hashlib
    import json
    import domain.domain.daily_decision_brief as domain

    raw = _brief(revision=0)
    raw["ai_decision_advice"] = {"opaque": [1, {"different": None}]}
    expected_brief = normalize_persisted_daily_decision_brief(raw)
    payload = {key: value for key, value in expected_brief.items()
               if key not in {"generated_at_utc", "data_as_of_utc", "run_id"}}

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()

    expected = (digest(payload), digest({**payload, "ai_decision_advice": raw["ai_decision_advice"]}))
    original = domain.normalize_persisted_daily_decision_brief
    calls = []

    def counted(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(domain, "normalize_persisted_daily_decision_brief", counted)
    normalized, digests = domain.normalize_persisted_daily_decision_brief_with_digests(raw)
    assert normalized == expected_brief
    assert digests == expected
    assert calls == [raw]


@pytest.mark.parametrize("gap_scope", ["direction", "branch", "contract"])
def test_candidate_history_holds_only_the_affected_wheel_scope(gap_scope):
    put = {**_action(), "strategy_family": "wheel", "wheel_branch_id": "branch-put"}
    call = {**_action(contract_symbol="NVDA260821C00100000"), "strategy_family": "wheel",
            "option_type": "call", "wheel_branch_id": "branch-call"}
    previous = normalize_daily_decision_brief(_brief(revision=0, actions=[put, call]))
    gap = {"scope": "strategy", "symbol": "NVDA", "strategy_family": "wheel", "reason": "wheel_scan_failed"}
    gap.update({"direction": "put"} if gap_scope == "direction" else
               {"wheel_branch_id": "branch-put"} if gap_scope == "branch" else
               {"scope": "contract", "contract_symbol": put["contract_symbol"], "expiration": put["expiration"]})
    current = {**_brief(revision=1), "data_gaps": [gap]}
    reconciled = reconcile_daily_decision_brief_evidence(previous, current)
    assert [row["option_type"] for row in reconciled["actions"]] == ["put"]
    assert reconciled["actions"][0]["evidence_state"] == "unavailable"
    changes = diff_daily_decision_briefs(previous, reconciled)["changes"]
    assert sorted(row["change_type"] for row in changes) == ["candidate_evidence_unavailable", "candidate_invalidated"]


def test_cc_lp_gap_does_not_hold_historical_sp_lc_candidate():
    previous = normalize_daily_decision_brief(_combo_brief(revision=0, actions=[_combo_action()]))
    current = _combo_brief(revision=1, actions=[], data_gaps=[{"scope": "strategy", "symbol": "NVDA",
        "strategy_family": "combo_yield", "variant": "cc_lp", "reason": "combo_scan_failed"}])
    assert reconcile_daily_decision_brief_evidence(previous, current)["actions"] == []
    current["data_gaps"][0]["variant"] = "sp_lc"
    assert len(reconcile_daily_decision_brief_evidence(previous, current)["actions"]) == 1


def test_recovery_report_precedes_candidates_but_fixed_point_takes_over():
    arguments = dict(ran_scan=True, pipeline_reliable=True, pending_candidate_identities=['candidate'], recovery_due=True)
    assert decide_daily_brief_notification(**arguments, fixed_due=False)['action'] == 'fixed_recovery_report'
    assert decide_daily_brief_notification(**arguments, fixed_due=True)['action'] == 'fixed_report'
    arguments['pipeline_reliable'] = False
    assert decide_daily_brief_notification(**arguments, fixed_due=False)['action'] == 'none'


def test_brief_symbol_identity_helper_caches_builtin_str_and_falls_back_safely():
    from domain.domain.daily_decision_brief import (
        _canonical_symbol,
        _resolve_symbol_identity_cached,
        _resolve_symbol_identity_cached_str,
        _symbol_market,
    )
    from domain.domain.symbol_identity import (
        canonical_symbol,
        resolve_symbol_identity,
        symbol_market,
    )

    _resolve_symbol_identity_cached_str.cache_clear()
    first = _resolve_symbol_identity_cached("  0700.HK  ")
    second = _resolve_symbol_identity_cached("0700.HK")
    assert first is not None and first == second and first is second
    info = _resolve_symbol_identity_cached_str.cache_info()
    assert info.hits >= 1 and info.misses == 1

    # Unhashable custom str subclass and non-str values must bypass LRU without error.
    class UnhashableStr(str):
        __hash__ = None  # type: ignore[assignment]

    for sample in (
        UnhashableStr("0700.HK"),
        None,
        "",
        "   ",
        700,
        "NVDA",
        "US.NVDA",
        "HK.00700",
        "NVDA260821P00100000",
        "invalid ??? symbol",
    ):
        assert _resolve_symbol_identity_cached(sample) == resolve_symbol_identity(sample)
        assert _canonical_symbol(sample) == canonical_symbol(sample)
        assert _symbol_market(sample) == symbol_market(sample)
