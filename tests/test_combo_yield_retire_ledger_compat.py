from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time
from typing import Any

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.events import lot_id_for_open_event
from src.application.ledger import api
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.application.ledger.writer import (
    _trade_event_from_normalized_deal,
    persist_normalized_trade_events_atomically,
    persist_trade_event,
    persist_trade_event_object,
)
from src.application.trades.normalizer import NormalizedTradeDeal


def _deal(
    *,
    deal_id: str,
    effect: str = "open",
    price: float = 2.0,
    contracts: int = 1,
    strike: float = 100.0,
    trade_time_ms: int = 1_750_000_000_000,
    raw_payload: dict[str, Any] | None = None,
) -> NormalizedTradeDeal:
    payload = {"source_deal_id": deal_id, "futu_account_id": "1001", **(raw_payload or {})}
    return NormalizedTradeDeal(
        broker="富途",
        futu_account_id="1001",
        internal_account="lx",
        deal_id=deal_id,
        order_id=f"ord-{deal_id}",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect=effect,
        contracts=contracts,
        price=price,
        strike=strike,
        multiplier=100,
        multiplier_source="cache",
        expiration_ymd="2026-06-19",
        currency="USD",
        trade_time_ms=trade_time_ms,
        raw_payload=payload,
    )


def _seed_historical_open(
    repo: SQLiteOptionPositionsRepository,
    *,
    deal_id: str,
    raw_payload: dict[str, Any],
    price: float = 2.0,
    trade_time_ms: int = 1_750_000_000_000,
) -> tuple[str, str]:
    deal = _deal(deal_id=deal_id, price=price, trade_time_ms=trade_time_ms, raw_payload=raw_payload)
    base_event = _trade_event_from_normalized_deal(deal)
    event = replace(base_event, raw_payload={**(base_event.raw_payload or {}), **raw_payload})
    persist_trade_event_object(repo, event)
    return event.event_id, str(event.lot_id or lot_id_for_open_event({"event_id": event.event_id}))


def test_r2_1_and_r3_1_normalized_adjust_rejects_retired_combo_and_preserves_historical_replay(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    lot_id = persist_trade_event(repo, _deal(deal_id="open-1")).lot_id
    assert lot_id
    events_before = list(repo.list_trade_events())

    bad_payloads = [
        {"target_lot_id": lot_id, "patch": {"strategy": "combo_yield"}},
        {"target_lot_id": lot_id, "patch": {"strategy_group_id": "combo_yield:lx:g1"}},
        {"target_lot_id": lot_id, "patch": {"leg_role": "funding_put"}},
        {"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "income_upside_enhancement"}},
        {"target_lot_id": lot_id, "patch": {"strategy_snapshot": {"yield_enhancement_mode": "csp_lc"}}},
        {
            "target_lot_id": lot_id,
            "attribution_decision": {"target_strategy": "combo_yield", "members": [{"after": {"strategy": "combo_yield"}}]},
        },
    ]
    for idx, raw in enumerate(bad_payloads):
        adj = _deal(deal_id=f"adj-bad-{idx}", effect="adjust", price=0.0, contracts=0, raw_payload=raw)
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_trade_event(repo, adj)
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [adj])
    assert repo.list_trade_events() == events_before

    # Pre-existing historical combo adjust replays idempotently.
    hist_adj = _deal(
        deal_id="adj-hist-1", effect="adjust", price=0.0, contracts=0,
        trade_time_ms=1_750_000_000_100,
        raw_payload={"target_lot_id": lot_id, "patch": {"strategy": "combo_yield", "yield_enhancement_mode": "csp_lc"}},
    )
    persist_trade_event_object(repo, _trade_event_from_normalized_deal(hist_adj))
    replay_res = persist_trade_event(repo, hist_adj)
    assert replay_res.created is False


def test_r2_2_r2_3_r3_3_r4_4_historical_combo_open_replay_and_conflict_rules(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")

    # R2-2 + R2-3: explicit fee_provenance + pair_intent_id-only snapshot replays idempotently.
    hist_raw = {
        "strategy": "combo_yield",
        "strategy_group_id": "G-OLD",
        "leg_role": "funding_put",
        "strategy_snapshot": {"pair_intent_id": "pair-A"},
        "fee_amount": 1.25,
    }
    _seed_historical_open(repo, deal_id="hist-open-1", raw_payload=hist_raw)
    assert persist_trade_event(repo, _deal(deal_id="hist-open-1", raw_payload=hist_raw)).created is False
    # Already-stripped replay also succeeds idempotently.
    assert persist_trade_event(repo, _deal(deal_id="hist-open-1", raw_payload={"fee_amount": 1.25})).created is False

    # R3-3: changing group G-OLD -> G-NEW or pair_intent_id A -> B or fee conflicts.
    for conflicting_raw in (
        {**hist_raw, "strategy_group_id": "G-NEW"},
        {**hist_raw, "strategy_snapshot": {"pair_intent_id": "pair-B"}},
        {**hist_raw, "fee_amount": 9.99},
    ):
        with pytest.raises(ValueError, match="trade event conflict|fee"):
            persist_trade_event(repo, _deal(deal_id="hist-open-1", raw_payload=conflicting_raw))

    # R4-4: mutually exclusive historical structures csp_lc vs cc_lp must conflict.
    _seed_historical_open(
        repo,
        deal_id="hist-csp-lc",
        trade_time_ms=1_750_000_001_000,
        raw_payload={"strategy": "csp_lc", "strategy_group_id": "G-CSP"},
    )
    assert persist_trade_event(
        repo,
        _deal(deal_id="hist-csp-lc", trade_time_ms=1_750_000_001_000, raw_payload={"strategy": "sp_lc", "strategy_group_id": "G-CSP"}),
    ).created is False
    with pytest.raises(ValueError, match="trade event conflict"):
        persist_trade_event(
            repo,
            _deal(deal_id="hist-csp-lc", trade_time_ms=1_750_000_001_000, raw_payload={"strategy": "cc_lp", "strategy_group_id": "G-CSP"}),
        )


def test_r6_6_r7_5_historical_combo_forbids_rebind_and_allows_explicit_clear(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    _event_id, lot_id = _seed_historical_open(
        repo,
        deal_id="hist-rebind-1",
        raw_payload={
            "strategy": "combo_yield",
            "strategy_group_id": "G-OLD",
            "leg_role": "funding_put",
            "strategy_snapshot": {"strategy": "combo_yield", "strategy_group_id": "G-OLD", "pair_intent_id": "pair-A"},
        },
    )
    events_before = list(repo.list_trade_events())

    # Forbid rebinding G-OLD -> G-NEW or mutating pair_intent_id A -> B via manual & normalized adjust.
    for bad_manual in (
        {"strategy_group_id": "G-NEW"},
        {"strategy_snapshot": {"pair_intent_id": "pair-B"}},
    ):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            api.preview_manual_position_adjust(
                repo, lot_id=lot_id, contracts=None, strike=None, expiration_ymd=None,
                premium_per_share=None, opened_at_ms=None, **bad_manual,
            )
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            api.record_manual_position_adjust(repo, lot_id=lot_id, **bad_manual)
    for idx, patch in enumerate(({"strategy_group_id": "G-NEW"}, {"strategy_snapshot": {"pair_intent_id": "pair-B"}})):
        with pytest.raises(ValueError, match="combo_yield has been retired"):
            persist_trade_event(
                repo,
                _deal(deal_id=f"norm-rebind-{idx}", effect="adjust", price=0.0, contracts=0,
                      trade_time_ms=1_750_000_002_000 + idx, raw_payload={"target_lot_id": lot_id, "patch": patch}),
            )
    assert repo.list_trade_events() == events_before

    # Same-group re-declaration (P3) and explicit single-field clear of strategy_group_id are permitted.
    same_group = api.record_manual_position_adjust(repo, lot_id=lot_id, strategy_group_id="G-OLD")
    assert same_group.result.created is True
    cleared = persist_trade_event(
        repo,
        _deal(
            deal_id="norm-clear-group", effect="adjust", price=0.0, contracts=0,
            trade_time_ms=1_750_000_003_000,
            raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": ""}},
        ),
    )
    assert cleared.created is True


def test_r4_3_normalized_sequential_and_800_row_ledger_o_n_performance(tmp_path: Path) -> None:
    repo = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    lot_id = persist_trade_event(repo, _deal(deal_id="seq-open")).lot_id
    assert lot_id
    before = list(repo.list_trade_events())

    # Intra-batch T1(sell_put) + T2(group) + T3(clear group) forms retired combo at intermediate T2 -> rejected atomically.
    with pytest.raises(ValueError, match="combo_yield has been retired"):
        persist_normalized_trade_events_atomically(
            repo,
            [
                _deal(deal_id="seq-1", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_010,
                      raw_payload={"target_lot_id": lot_id, "patch": {"leg_role": "sell_put"}}),
                _deal(deal_id="seq-2", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_020,
                      raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": "G-TEMP"}}),
                _deal(deal_id="seq-3", effect="adjust", price=0.0, contracts=0, trade_time_ms=1_750_000_000_030,
                      raw_payload={"target_lot_id": lot_id, "patch": {"strategy_group_id": ""}}),
            ],
        )
    assert repo.list_trade_events() == before

    # 800-row ledger O(N) check: pure economic adjust stays fast without quadratic replay.
    base_ts = 1_750_000_100_000
    bulk_events = [
        TradeEvent(
            event_id=f"bulk-open-{i}",
            event_type="open",
            event_time_ms=base_ts + i,
            contract_key=ContractKey.from_values(
                broker="富途", account="lx", underlying_symbol="NVDA",
                option_type="put", strike=90.0 + (i % 20), expiration_ymd="2026-06-19",
            ),
            contracts=1,
            price=1.5,
            currency="USD",
            source="synthetic",
            multiplier=100,
            lot_id=lot_id_for_open_event({"event_id": f"bulk-open-{i}"}),
            raw_payload={"source_type": "synthetic", "side": "sell"},
        )
        for i in range(800)
    ]
    for ev in bulk_events:
        repo.upsert_trade_event(ev)
    api.refresh_position_lot_projection(repo)

    t0 = time.perf_counter()
    res = api.record_manual_position_adjust(repo, lot_id=lot_id, premium_per_share=2.1)
    elapsed = time.perf_counter() - t0
    assert res.result.created is True
    assert elapsed < 3.0
