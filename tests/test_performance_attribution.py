from __future__ import annotations

from domain.domain.ledger.events import TradeEvent, lot_id_for_open_event
from domain.domain.ledger.identity import ContractKey
from domain.domain.performance.attribution import resolve_event_attribution, valid_combo_group_ids


def _open_event(*, event_id: str = "put-open", raw_payload: dict | None = None) -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        event_type="open",
        event_time_ms=1_780_000_000_000,
        contract_key=ContractKey.from_values(
            broker="futu",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=100,
            expiration_ymd="2026-07-31",
                ),
        contracts=1,
        price=5,
        currency="USD",
        multiplier=100,
        source="test",
        raw_payload=raw_payload or {},
    )


def test_combo_groups_count_only_consistent_effective_openings() -> None:
    group = "combo_yield:pair"
    first = _open_event(event_id="first", raw_payload={"strategy_group_id": group})
    second = _open_event(event_id="second", raw_payload={"strategy_snapshot": {"strategy_group_id": group}})
    conflict = _open_event(event_id="conflict", raw_payload={
        "strategy_group_id": "different", "strategy_snapshot": {"strategy_group_id": group},
    })
    extra = _open_event(event_id="extra", raw_payload={"strategy_group_id": group})
    explicit = [_open_event(event_id=key, raw_payload={"strategy": "combo_yield", "strategy_group_id": "old"})
                for key in ("left", "right")]

    assert valid_combo_group_ids([first, conflict]) == set()
    assert valid_combo_group_ids([first, second, *explicit]) == {group, "old"}
    assert valid_combo_group_ids([second, extra, first, *explicit]) == {"old"}


def test_combo_yield_funding_cycle_identity_comes_from_open_lot() -> None:
    event = _open_event(
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:pair-1",
                "expiry_structure": "same_expiry",
            }
        }
    )

    resolved = resolve_event_attribution(event, lifecycle_source_id=lot_id_for_open_event(event))

    assert resolved.issues == ()
    assert resolved.attribution is not None
    assert resolved.attribution.lifecycle_id == f"funding_cycle:{lot_id_for_open_event(event)}"
    assert resolved.attribution.expiry_structure == "same_expiry"


def test_production_form_without_expiry_structure_keeps_none() -> None:
    event = _open_event(
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:pair-1",
            }
        }
    )

    resolved = resolve_event_attribution(event, lifecycle_source_id=lot_id_for_open_event(event))

    assert resolved.issues == ()
    assert resolved.attribution is not None
    assert resolved.attribution.expiry_structure is None


def test_structure_mode_maps_to_expiry_structure() -> None:
    same_expiry = _open_event(
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:pair-1",
                "structure_mode": "same_expiry_pair",
            }
        }
    )

    same_expiry_resolved = resolve_event_attribution(
        same_expiry, lifecycle_source_id=lot_id_for_open_event(same_expiry)
    )

    assert same_expiry_resolved.issues == ()
    assert same_expiry_resolved.attribution is not None
    assert same_expiry_resolved.attribution.expiry_structure == "same_expiry"


def test_snapshot_and_top_level_conflict_fails_closed_for_attribution() -> None:
    event = _open_event(
        raw_payload={
            "strategy_group_id": "combo_yield:lx:other",
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:pair-1",
            },
        }
    )

    resolved = resolve_event_attribution(event, lifecycle_source_id=lot_id_for_open_event(event))

    assert resolved.attribution is None
    assert resolved.issues == (f"strategy_metadata_conflict:{event.event_id}:strategy_group_id",)


def test_tagged_close_without_target_lot_fails_closed_for_attribution() -> None:
    event = TradeEvent(
        event_id="orphan-close",
        event_type="close",
        event_time_ms=1_782_000_000_000,
        contract_key=_open_event().contract_key,
        contracts=1,
        price=1,
        currency="USD",
        multiplier=100,
        source="test",
        raw_payload={
            "strategy": "combo_yield",
            "leg_role": "funding_put",
            "strategy_group_id": "combo_yield:lx:pair-1",
        },
    )

    resolved = resolve_event_attribution(event)

    assert resolved.attribution is None
    assert resolved.issues == ("strategy_lifecycle_source_missing:orphan-close",)
