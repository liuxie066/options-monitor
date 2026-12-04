from __future__ import annotations

from pathlib import Path
from typing import Any

import src.application.ledger.repository as ledger_repository

from domain.domain.ledger.position_fields import parse_exp_to_ms
from src.application.trades.normalizer import NormalizedTradeDeal
from src.application.trades.resolver import resolve_trade_deal


class FakeRepo:
    def __init__(self, records: list[dict] | None = None) -> None:
        self.records = list(records or [])
        self.created: list[dict] = []

    def list_records(self, *, page_size: int = 500) -> list[dict]:
        return list(self.records)

    def list_position_lots(self) -> list[dict]:
        return list(self.records)

    def list_trade_events(self) -> list[dict]:
        return []

    def get_record_fields(self, lot_id: str) -> dict:
        raise KeyError(lot_id)

    def create_record(self, fields: dict) -> dict:
        self.created.append(fields)
        return {"record": {"record_id": "rec_open_1"}}


def _deal(**overrides: object) -> NormalizedTradeDeal:
    base = {
        "broker": "富途",
        "futu_account_id": "REAL_1",
        "internal_account": "lx",
        "deal_id": "deal-open-1",
        "order_id": "order-1",
        "symbol": "0700.HK",
        "option_type": "put",
        "side": "sell",
        "position_effect": "open",
        "contracts": 2,
        "price": 3.93,
        "strike": 480.0,
        "multiplier": 100,
        "multiplier_source": "cache",
        "expiration_ymd": "2026-04-29",
        "currency": "HKD",
        "trade_time_ms": 1000,
        "raw_payload": {},
    }
    base.update(overrides)
    return NormalizedTradeDeal(**base)


def _position_record(
    lot_id: str,
    *,
    symbol: str = "PDD",
    option_type: str = "put",
    side: str = "short",
    strike: float = 80.0,
    expiration_ymd: str = "2026-07-17",
    contracts_open: int = 1,
) -> dict:
    expiration = parse_exp_to_ms(expiration_ymd)
    assert expiration is not None
    return {
        "record_id": lot_id,
        "fields": {
            "broker": "富途",
            "account": "lx",
            "symbol": symbol,
            "option_type": option_type,
            "side": side,
            "status": "open",
            "contracts": contracts_open,
            "contracts_open": contracts_open,
            "contracts_closed": 0,
            "strike": strike,
            "currency": "USD",
            "multiplier": 100,
            "expiration": expiration,
            "opened_at": 100,
        },
    }


def _long_call_deal(**overrides: object) -> NormalizedTradeDeal:
    """The unpaired PDD long call this module repeats.

    Call sites name only the fields that differ from that deal.
    """
    base: dict[str, object] = {
        "deal_id": "deal-pdd-long-call",
        "symbol": "PDD",
        "option_type": "call",
        "side": "buy",
        "position_effect": None,
        "contracts": 1,
        "price": 0.73,
        "strike": 100.0,
        "expiration_ymd": "2026-07-17",
        "currency": "USD",
        "raw_payload": {"deal_id": "deal-pdd-long-call", "code": "US.PDD260717C100000"},
    }
    base.update(overrides)
    return _deal(**base)


def _short_put_deal(**overrides: object) -> NormalizedTradeDeal:
    """The PDD short put this module opens, in the shapes it repeats."""
    base: dict[str, object] = {
        "deal_id": "deal-pdd-short-put",
        "symbol": "PDD",
        "option_type": "put",
        "side": "sell",
        "position_effect": "open",
        "contracts": 1,
        "price": 1.5,
        "strike": 80.0,
        "expiration_ymd": "2026-07-17",
        "currency": "USD",
    }
    base.update(overrides)
    return _deal(**base)


def test_resolve_trade_open_dry_run_returns_fields_preview() -> None:
    result = resolve_trade_deal(_deal(), repo=FakeRepo(), state={}, apply_changes=False)

    assert result.status == "dry_run"
    assert result.action == "open"
    assert result.operations[0].to_payload()["fields"]["account"] == "lx"
    assert result.operations[0].to_payload()["fields"]["side"] == "short"
    assert "multiplier_source=cache" in result.operations[0].to_payload()["fields"]["note"]


def test_resolve_trade_long_open_dry_run_returns_long_fields_preview() -> None:
    result = resolve_trade_deal(_deal(side="buy"), repo=FakeRepo(), state={}, apply_changes=False)

    assert result.status == "dry_run"
    assert result.action == "open"
    assert result.operations[0].to_payload()["fields"]["account"] == "lx"
    assert result.operations[0].to_payload()["fields"]["side"] == "long"


def test_explicit_buy_call_with_companion_put_is_independent_open() -> None:
    repo = FakeRepo([_position_record("lot_pdd_short_put")])
    deal = _long_call_deal(position_effect="open")

    result = resolve_trade_deal(deal, repo=repo, state={}, apply_changes=False)

    assert result.status == "dry_run"
    assert result.action == "open"
    fields = result.operations[0].to_payload()["fields"]
    assert fields["side"] == "long"
    assert "strategy" not in fields
    assert "leg_role" not in fields
    assert "strategy_group_id" not in fields
    assert "combo_yield_enrichment" not in result.diagnostics


def test_independent_hk_call_open_still_canonicalizes_symbol_alias() -> None:
    repo = FakeRepo(
        [
            _position_record(
                "lot_tch_short_put",
                symbol="0700.HK",
                strike=440.0,
                expiration_ymd="2026-06-05",
            )
        ]
    )
    deal = _long_call_deal(
        position_effect="open",
        deal_id="deal-tch-long-call",
        symbol="TCH",
        strike=520.0,
        expiration_ymd="2026-06-05",
        currency="HKD",
        raw_payload={"deal_id": "deal-tch-long-call", "code": "HK.TCH260605C520000"},
    )

    result = resolve_trade_deal(deal, repo=repo, state={}, apply_changes=False)

    assert result.status == "dry_run"
    fields = result.operations[0].to_payload()["fields"]
    assert fields["symbol"] == "0700.HK"
    assert "strategy" not in fields
    assert "strategy_group_id" not in fields


def test_unknown_buy_call_without_history_creates_open(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    result = resolve_trade_deal(_long_call_deal(), repo=repo, state={}, apply_changes=True)
    assert result.status == "applied"
    assert result.reason == "applied_open"
    assert len(result.operations) == 1
    assert len(repo.list_trade_events()) == 1


def test_resolve_trade_open_apply_creates_record() -> None:
    repo = FakeRepo()
    result = resolve_trade_deal(
        _deal(),
        repo=repo,
        state={},
        apply_changes=True,
        persist_trade_event_fn=lambda repo, deal: {"event_id": deal.deal_id, "created": True},
    )

    assert result.status == "applied"
    assert result.operations[0].to_payload()["event_id"] == "deal-open-1"
    assert repo.created == []


def test_resolve_trade_open_rejects_missing_trade_time_before_write() -> None:
    result = resolve_trade_deal(_deal(trade_time_ms=None), repo=FakeRepo(), state={}, apply_changes=True)

    assert result.status == "unresolved"
    assert result.reason == "missing_required_fields:trade_time_ms"


def test_resolve_trade_open_apply_uses_ledger_preflight_with_sqlite(tmp_path: Path) -> None:

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "option_positions.sqlite3")

    result = resolve_trade_deal(_deal(), repo=repo, state={}, apply_changes=True)

    assert result.status == "applied"
    operation = result.operations[0].to_payload()
    assert operation["action"] == "open"
    assert operation["event_id"] == "futu:lx:REAL_1:deal-open-1"
    assert operation["ledger_preflight"]["status"] == "ok"
    assert operation["ledger_preflight"]["event_type"] == "open"
    assert operation["ledger_preflight"]["target_lot_id"] == operation["result"]["record_id"]
    lots = repo.list_position_lots()
    assert len(lots) == 1
    assert lots[0]["record_id"] == operation["ledger_preflight"]["target_lot_id"]
    assert lots[0]["fields"]["contracts_open"] == 2


def test_explicit_long_call_apply_preserves_independent_open(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "option_positions.sqlite3")

    put_result = resolve_trade_deal(
        _short_put_deal(),
        repo=repo,
        state={},
        apply_changes=True,
    )
    assert put_result.status == "applied"

    call_result = resolve_trade_deal(
        _long_call_deal(position_effect="open"),
        repo=repo,
        state={},
        apply_changes=True,
    )

    assert call_result.status == "applied"
    lots = repo.list_position_lots()
    call_lot = next(item for item in lots if item["fields"]["contract_key"]["option_type"] == "call")
    assert call_lot["fields"]["position_side"] == "long"
    assert "strategy" not in call_lot["fields"]
    assert "leg_role" not in call_lot["fields"]
    assert "strategy_group_id" not in call_lot["fields"]


def test_resolve_sell_put_open_after_long_call_keeps_both_lots_independent(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "option_positions.sqlite3")

    call_result = resolve_trade_deal(
        _long_call_deal(position_effect="open"),
        repo=repo,
        state={},
        apply_changes=True,
    )
    assert call_result.status == "applied"

    put_result = resolve_trade_deal(
        _short_put_deal(),
        repo=repo,
        state={},
        apply_changes=True,
    )

    assert put_result.status == "applied"
    lots = repo.list_position_lots()
    call_lot = next(item for item in lots if item["fields"]["contract_key"]["option_type"] == "call")
    put_lot = next(item for item in lots if item["fields"]["contract_key"]["option_type"] == "put")
    assert "strategy_group_id" not in call_lot["fields"]
    assert "leg_role" not in call_lot["fields"]
    assert "strategy_group_id" not in put_lot["fields"]
    assert "leg_role" not in put_lot["fields"]


def test_resolve_trade_open_rejects_duplicate_deal_id() -> None:
    result = resolve_trade_deal(
        _deal(),
        repo=FakeRepo(),
        state={
            "processed_deal_ids": {
                "futu:lx:REAL_1:deal-open-1": {"status": "applied"}
            }
        },
        apply_changes=False,
    )

    assert result.status == "skipped"
    assert result.reason == "duplicate_deal_id"


def test_resolve_trade_skips_non_option_deal(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(
        tmp_path / "option_positions.sqlite3"
    )
    result = resolve_trade_deal(
        _deal(symbol="TIGR", option_type=None, strike=None, expiration_ymd=None, multiplier=None),
        repo=repo,
        state={},
        apply_changes=True,
    )

    assert result.status == "skipped"
    assert result.action is None
    assert result.reason == "not_option_deal"
    assert result.operations == []
    assert repo.list_trade_events() == []
    assert repo.list_assigned_stock_events() == []
    assert repo.list_position_lots() == []


def test_resolve_trade_skips_non_option_deal_before_account_mapping() -> None:
    result = resolve_trade_deal(
        _deal(
            internal_account=None,
            futu_account_id="REAL_2",
            symbol="TIGR",
            option_type=None,
            strike=None,
            expiration_ymd=None,
            multiplier=None,
        ),
        repo=FakeRepo(),
        state={},
        apply_changes=True,
    )

    assert result.status == "skipped"
    assert result.reason == "not_option_deal"


def test_resolve_trade_open_retries_retryable_unresolved_deal_id() -> None:
    result = resolve_trade_deal(
        _deal(),
        repo=FakeRepo(),
        state={"unresolved_deal_ids": {"deal-open-1": {"status": "unresolved", "retryable": True}}},
        apply_changes=False,
    )

    assert result.status == "dry_run"
    assert result.reason == "preview_open"


def test_resolve_trade_open_rejects_unknown_side() -> None:
    result = resolve_trade_deal(_deal(side="hold"), repo=FakeRepo(), state={}, apply_changes=False)

    assert result.status == "unresolved"
    assert result.reason == "unsupported_open_side"


def test_resolve_trade_open_missing_multiplier_is_retryable_with_diagnostics() -> None:
    result = resolve_trade_deal(
        _deal(
            multiplier=None,
            multiplier_source=None,
            normalization_diagnostics={
                "symbol": {"canonical": "9992.HK", "raw_fields": {"code": "HK.POP260528P150000"}},
                "multiplier_resolution": {
                    "canonical_symbol": "9992.HK",
                    "selected_source": None,
                    "attempted_sources": [
                        {"source": "payload", "status": "missing"},
                        {"source": "cache", "status": "miss"},
                        {"source": "opend", "status": "error", "error": "multiplier_not_found"},
                    ],
                    "message": "recognized 9992.HK but multiplier could not be resolved",
                },
            },
        ),
        repo=FakeRepo(),
        state={},
        apply_changes=False,
    )

    assert result.status == "unresolved"
    assert result.reason == "missing_required_fields:multiplier"
    assert result.diagnostics["retryable"] is True
    assert result.diagnostics["missing_fields"] == ["multiplier"]
    assert result.diagnostics["multiplier_resolution"]["canonical_symbol"] == "9992.HK"
    assert result.diagnostics["raw_symbol_fields"] == {"code": "HK.POP260528P150000"}


def test_resolve_trade_open_rejects_zero_contracts_as_unresolved() -> None:
    result = resolve_trade_deal(_deal(contracts=0), repo=FakeRepo(), state={}, apply_changes=False)

    assert result.status == "unresolved"
    assert result.reason == "invalid_required_fields:contracts"
    assert result.diagnostics["invalid_fields"] == ["contracts"]


def test_resolve_trade_open_missing_account_mapping_exposes_diagnostics() -> None:
    result = resolve_trade_deal(
        _deal(
            internal_account=None,
            futu_account_id="999000000000000001",
            raw_payload={"deal_id": "deal-open-1", "trade_acc_id": "999000000000000001"},
            visible_account_fields={"trade_acc_id": "999000000000000001"},
            account_mapping_keys=["999999999999999999"],
        ),
        repo=FakeRepo(),
        state={},
        apply_changes=False,
    )

    assert result.status == "unresolved"
    assert result.reason == "missing_account_mapping:futu_account_id=999000000000000001"
    assert result.diagnostics["futu_account_id"] == "999000000000000001"
    assert result.diagnostics["visible_account_fields"] == {"trade_acc_id": "999000000000000001"}
    assert result.diagnostics["account_mapping_keys"] == ["999999999999999999"]


def test_combo_yield_without_pair_intent_records_independent_long_call() -> None:
    deal = _long_call_deal(
        position_effect="open",
        deal_id="deal-combo-call-unpaired",
        expiration_ymd="2026-10-16",
        raw_payload={
            "deal_id": "deal-combo-call-unpaired",
            "code": "US.PDD261016C100000",
            "structure_mode": "same_expiry_pair",
        },
    )

    result = resolve_trade_deal(deal, repo=FakeRepo(), state={}, apply_changes=False)

    assert result.status == "dry_run"
    fields = result.operations[0].to_payload()["fields"]
    assert fields["side"] == "long"
    assert "strategy_group_id" not in fields
    assert "strategy" not in fields
    assert "combo_yield_enrichment" not in result.diagnostics


def test_combo_yield_explicit_pair_intent_records_independent_lots(tmp_path: Path) -> None:
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "option_positions.sqlite3")
    pair_payload = {
        "structure_mode": "same_expiry_pair",
        "pair_intent_id": "intent-pdd-20260717-1",
        "yield_enhancement_mode": "vol_convexity_enhancement",
        "fields": {
            "strategy": "yield_enhancement",
            "yield_enhancement_mode": "vol_convexity_enhancement",
        },
        "strategy_snapshot": {
            "structure_mode": "same_expiry_pair",
            "pair_intent_id": "intent-pdd-20260717-1",
            "yield_enhancement_mode": "vol_convexity_enhancement",
        },
    }

    put_result = resolve_trade_deal(
        _short_put_deal(
            deal_id="deal-pdd-combo-put",
            expiration_ymd="2026-08-21",
            raw_payload={**pair_payload, "deal_id": "deal-pdd-combo-put"},
        ),
        repo=repo,
        state={},
        apply_changes=True,
    )
    call_result = resolve_trade_deal(
        _long_call_deal(
            position_effect="open",
            deal_id="deal-pdd-combo-call",
            expiration_ymd="2026-10-16",
            raw_payload={
                **pair_payload,
                "deal_id": "deal-pdd-combo-call",
                "code": "US.PDD261016C100000",
            },
        ),
        repo=repo,
        state={},
        apply_changes=True,
    )

    assert put_result.status == "applied"
    assert call_result.status == "applied"
    lots = repo.list_position_lots()
    put_lot = next(item for item in lots if item["fields"]["contract_key"]["option_type"] == "put")
    call_lot = next(item for item in lots if item["fields"]["contract_key"]["option_type"] == "call")
    assert "strategy" not in put_lot["fields"]
    assert "leg_role" not in put_lot["fields"]
    assert "strategy_group_id" not in put_lot["fields"]
    assert "strategy" not in call_lot["fields"]
    assert "leg_role" not in call_lot["fields"]
    assert "strategy_group_id" not in call_lot["fields"]
    for event in repo.list_trade_events():
        assert "yield_enhancement_mode" not in event["raw_payload"]
        assert "fields" not in event["raw_payload"]
        assert "yield_enhancement_mode" not in event["raw_payload"]["strategy_snapshot"]
    assert "combo_yield_enrichment" not in put_result.diagnostics
    assert "combo_yield_enrichment" not in call_result.diagnostics


def test_combo_yield_pair_intent_from_strategy_snapshot_records_independent_open() -> None:
    snapshot = {
        "structure_mode": "same_expiry_pair",
        "pair_intent_id": "intent-from-snapshot",
    }
    result = resolve_trade_deal(
        _deal(
            symbol="PDD",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            expiration_ymd="2026-08-21",
            currency="USD",
            raw_payload={"strategy_snapshot": snapshot},
        ),
        repo=FakeRepo(),
        state={},
        apply_changes=False,
    )

    assert result.status == "dry_run"
    fields = result.operations[0].to_payload()["fields"]
    assert "strategy" not in fields
    assert "leg_role" not in fields
    assert "strategy_group_id" not in fields
    assert fields["strategy_snapshot"] == snapshot
    assert "combo_yield_enrichment" not in result.diagnostics


def test_combo_yield_explicit_pair_intent_strips_retired_attribution() -> None:
    snapshot = {
        "strategy": "yield_enhancement",
        "strategy_family": "sell_put",
        "strategy_source": "attacker-source",
        "leg_role": "participation_call",
        "yield_enhancement_mode": "attacker-mode",
        "structure_mode": "same_expiry_pair",
        "pair_intent_id": "attacker-intent",
        "strategy_group_id": "attacker-group",
    }
    result = resolve_trade_deal(
        _deal(
            symbol="PDD",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            expiration_ymd="2026-08-21",
            currency="USD",
            raw_payload={
                "structure_mode": "same_expiry_pair",
                "pair_intent_id": "intent-authoritative",
                "strategy": "yield_enhancement",
                "leg_role": "participation_call",
                "yield_enhancement_mode": "attacker-mode",
                "strategy_group_id": "attacker-group",
                "strategy_snapshot": snapshot,
            },
        ),
        repo=FakeRepo(),
        state={},
        apply_changes=False,
    )

    assert result.status == "dry_run"
    fields = result.operations[0].to_payload()["fields"]
    assert "strategy" not in fields
    assert "leg_role" not in fields
    assert "strategy_group_id" not in fields
    assert "yield_enhancement_mode" not in fields
    assert fields["strategy_snapshot"] == {
        "strategy_family": "sell_put",
        "strategy_source": "attacker-source",
    }
    assert "combo_yield_enrichment" not in result.diagnostics


def test_broker_open_strips_retired_combo_yield_end_to_end_and_preserves_historical_replay(tmp_path) -> None:
    from domain.domain.ledger import ContractKey, TradeEvent
    import pytest
    from src.application.ledger.api import (
        build_trade_attribution_view,
        read_trade_attribution_snapshot,
        record_normalized_trade_event,
    )
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.writer import persist_trade_event_object

    repo = SQLiteOptionPositionsRepository(tmp_path / "broker_open_retire.sqlite3", initialize=True)
    us_cfg = {
        "market": "us",
        "accounts": ["lx"],
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }

    # 1. Resolver preview + commit with top-level & snapshot retired aliases strips attribution, keeps economics.
    resolver_deal = _deal(
        deal_id="deal-retire-resolver-1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=2,
        price=3.25,
        strike=110.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_000_100_000,
        raw_payload={
            "strategy": "ye",
            "leg_role": "funding_put",
            "strategy_group_id": "combo_yield:lx:attacker-1",
            "structure_mode": "same_expiry_pair",
            "strategy_snapshot": {
                "strategy": "yield_enhancement",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:attacker-1",
                "yield_enhancement_mode": "legacy",
            },
        },
    )
    preview = resolve_trade_deal(resolver_deal, repo=repo, state={}, apply_changes=False)
    assert preview.status == "dry_run"
    preview_fields = preview.operations[0].to_payload()["fields"]
    assert "strategy" not in preview_fields
    assert "strategy_group_id" not in preview_fields
    assert "leg_role" not in preview_fields
    assert "strategy_snapshot" not in preview_fields

    applied = resolve_trade_deal(resolver_deal, repo=repo, state={}, apply_changes=True)
    assert applied.status == "applied"
    stored_event = next(
        ev for ev in repo.list_trade_events() if ev["raw_payload"].get("source_deal_id") == "deal-retire-resolver-1"
    )
    assert stored_event["contracts"] == 2
    assert float(stored_event["price"]) == 3.25
    assert "strategy" not in stored_event["raw_payload"]
    assert "strategy_group_id" not in stored_event["raw_payload"]
    assert "leg_role" not in stored_event["raw_payload"]
    assert "strategy_snapshot" not in stored_event["raw_payload"]
    lot_id = applied.operations[0].result.lot_id
    assert lot_id
    lot_fields = repo.get_position_lot_fields(lot_id)
    assert lot_fields is not None
    assert lot_fields["contracts_open"] == 2
    assert float(lot_fields["premium_open"]) == 3.25
    assert "strategy" not in lot_fields
    assert "strategy_group_id" not in lot_fields
    assert "leg_role" not in lot_fields

    # 2. Direct ledger.api.record_normalized_trade_event strips snapshot-only alias too.
    direct_deal = _deal(
        deal_id="deal-retire-direct-1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="call",
        side="buy",
        position_effect="open",
        contracts=1,
        price=1.75,
        strike=140.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_000_200_000,
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo-yield",
                "leg_role": "participation_call",
                "strategy_group_id": "combo_yield:lx:attacker-2",
            }
        },
    )
    direct_res = record_normalized_trade_event(repo, direct_deal)
    assert direct_res.created is True
    direct_event = next(
        ev for ev in repo.list_trade_events() if ev["event_id"] == direct_res.event_id
    )
    assert direct_event["contracts"] == 1
    assert float(direct_event["price"]) == 1.75
    assert "strategy" not in direct_event["raw_payload"]
    assert "strategy_snapshot" not in direct_event["raw_payload"]

    # Attribution view must show neither deal as combo_yield.
    snap = read_trade_attribution_snapshot(repo, account="lx", market="us")
    view = build_trade_attribution_view(snap, config=us_cfg, account="lx", market="us", now_ms=1_780_000_500_000)
    assert all(row.get("strategy") != "combo_yield" for row in view["rows"])
    assert all(not row.get("strategy_group_id") for row in view["rows"])

    # 3. Historical combo_yield event already stored in ledger remains intact on idempotent replay.
    hist_deal_id = "deal-hist-combo-1"
    hist_event_id = f"futu:lx:1001:{hist_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_event_id,
            event_type="open",
            event_time_ms=1_780_000_050_000,
            contract_key=hist_key,
            contracts=1,
            price=4.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_deal_id,
                "futu_account_id": "1001",
                "strategy_snapshot": {
                    "strategy": "combo_yield",
                    "leg_role": "funding_put",
                    "strategy_group_id": "combo_yield:lx:hist-1",
                },
            },
        ),
    )
    replay_deal = _deal(
        deal_id=hist_deal_id,
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=4.0,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_000_050_000,
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:hist-1",
            }
        },
    )
    replay_res = record_normalized_trade_event(repo, replay_deal)
    assert replay_res.created is False
    hist_event_after = next(ev for ev in repo.list_trade_events() if ev["event_id"] == hist_event_id)
    assert hist_event_after["raw_payload"]["strategy_snapshot"]["strategy"] == "combo_yield"
    assert hist_event_after["raw_payload"]["strategy_snapshot"]["strategy_group_id"] == "combo_yield:lx:hist-1"

    # Conflicting economic replay of the same historical event_id still raises conflict.
    with pytest.raises(ValueError, match="trade event conflict"):
        record_normalized_trade_event(
            repo,
            _deal(
                deal_id=hist_deal_id,
                futu_account_id="1001",
                symbol="NVDA",
                option_type="put",
                side="sell",
                position_effect="open",
                contracts=1,
                price=9.99,
                strike=95.0,
                multiplier=100,
                expiration_ymd="2026-09-18",
                currency="USD",
                trade_time_ms=1_780_000_050_000,
            ),
        )


def test_normalized_adjust_rejects_new_retired_combo_attribution_and_preserves_historical_replay(
    tmp_path: Path,
) -> None:
    """R2-1: new normalized adjust cannot inject retired combo attribution; historical adjust replay stays idempotent."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_normalized_trade_event
    from src.application.ledger.trade_attribution import (
        build_trade_attribution_view,
        read_trade_attribution_snapshot,
    )
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    us_cfg = {
        "market": "us",
        "accounts": ["lx"],
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
    }

    open_res = record_normalized_trade_event(
        repo,
        _deal(
            deal_id="deal-adj-base-1",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=2,
            price=3.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_001_000_000,
        ),
    )
    assert open_res.created is True
    lot_id = open_res.lot_id
    assert lot_id
    events_before = list(repo.list_trade_events())
    lot_before = dict(repo.get_position_lot_fields(lot_id))

    retired_payloads = [
        {"target_lot_id": lot_id, "patch": {"strategy": "combo_yield", "leg_role": "funding_put", "strategy_group_id": "combo_yield:lx:bad-1"}},
        {"target_lot_id": lot_id, "patch": {"strategy": "ye"}},
        {"target_lot_id": lot_id, "patch": {"strategy": "收益增强"}},
        {"target_lot_id": lot_id, "patch": {"strategy_group_id": "combo_yield:lx:bad-2"}},
        {"target_lot_id": lot_id, "patch": {"leg_role": "funding_put"}},
        {"target_lot_id": lot_id, "patch": {"leg_role": "participation_call"}},
        {"target_lot_id": lot_id, "patch": {"leg_role": "long_put"}},
        {"target_lot_id": lot_id, "patch": {"strategy_snapshot": {"strategy": "yield_enhancement", "leg_role": "funding_put"}}},
        {"target_lot_id": lot_id, "strategy_snapshot": {"strategy": "combo-yield"}, "patch": {"note": "sneak"}},
    ]
    for idx, raw_payload in enumerate(retired_payloads, start=1):
        with pytest.raises(ValueError, match="retired"):
            record_normalized_trade_event(
                repo,
                _deal(
                    deal_id=f"deal-adj-retired-{idx}",
                    futu_account_id="1001",
                    symbol="NVDA",
                    option_type="put",
                    side="sell",
                    position_effect="adjust",
                    contracts=0,
                    price=0.0,
                    strike=100.0,
                    multiplier=100,
                    expiration_ymd="2026-09-18",
                    currency="USD",
                    trade_time_ms=1_780_001_100_000 + idx,
                    raw_payload=raw_payload,
                ),
            )
    assert repo.list_trade_events() == events_before
    assert repo.get_position_lot_fields(lot_id) == lot_before
    snap = read_trade_attribution_snapshot(repo, account="lx", market="us")
    view = build_trade_attribution_view(snap, config=us_cfg, account="lx", market="us", now_ms=1_780_001_500_000)
    assert all(row.get("strategy") != "combo_yield" for row in view["rows"])

    # Ordinary economic correction via normalized adjust remains permitted.
    ok_adj = record_normalized_trade_event(
        repo,
        _deal(
            deal_id="deal-adj-econ-ok",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=0,
            price=0.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_001_200_000,
            raw_payload={"target_lot_id": lot_id, "patch": {"premium": 3.5}},
        ),
    )
    assert ok_adj.created is True
    assert float(repo.get_position_lot_fields(lot_id)["premium_open"]) == 3.5

    # Pre-existing historical combo adjust event remains idempotent on exact replay.
    hist_adj_deal_id = "deal-adj-hist-combo-1"
    hist_adj_event_id = f"futu:lx:1001:{hist_adj_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=100.0, expiration_ymd="2026-09-18",
    )
    hist_patch = {
        "strategy": "combo_yield",
        "leg_role": "funding_put",
        "strategy_group_id": "combo_yield:lx:hist-adj-1",
    }
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_adj_event_id,
            event_type="adjust",
            event_time_ms=1_780_001_300_000,
            contract_key=hist_key,
            contracts=0,
            price=0.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            target_lot_id=lot_id,
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_adj_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_adj_deal_id,
                "futu_account_id": "1001",
                "target_lot_id": lot_id,
                "patch": dict(hist_patch),
            },
        ),
    )
    events_with_hist = list(repo.list_trade_events())
    replay_adj = record_normalized_trade_event(
        repo,
        _deal(
            deal_id=hist_adj_deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=0,
            price=0.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_001_300_000,
            raw_payload={"target_lot_id": lot_id, "patch": dict(hist_patch)},
        ),
    )
    assert replay_adj.created is False
    assert repo.list_trade_events() == events_with_hist

    # Mutating a replayed historical adjust event_id still raises conflict.
    with pytest.raises(ValueError, match="trade event conflict"):
        record_normalized_trade_event(
            repo,
            _deal(
                deal_id=hist_adj_deal_id,
                futu_account_id="1001",
                symbol="NVDA",
                option_type="put",
                side="sell",
                position_effect="adjust",
                contracts=0,
                price=0.0,
                strike=100.0,
                multiplier=100,
                expiration_ymd="2026-09-18",
                currency="USD",
                trade_time_ms=1_780_001_300_000,
                raw_payload={"target_lot_id": lot_id, "patch": {**hist_patch, "premium": 9.99}},
            ),
        )


def test_historical_combo_open_replay_with_explicit_fee_provenance_and_fee_conflict(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """R2-2: legacy historical combo_yield open with explicit fee_provenance replays idempotently; changed fee conflicts."""
    import pytest

    import src.application.ledger.writer_trade_events as ledger_trade_writer
    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    frozen_at_ms = 1_780_002_000_000
    monkeypatch.setattr(ledger_trade_writer, "utc_now_ms", lambda: frozen_at_ms)

    hist_deal_id = "deal-hist-combo-fee-1"
    hist_event_id = f"futu:lx:1001:{hist_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    explicit_fee = {"basis": "actual", "amount": "2.5", "source": "futu_deal_fee"}
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_event_id,
            event_type="open",
            event_time_ms=1_780_002_000_000,
            contract_key=hist_key,
            contracts=1,
            price=4.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_deal_id,
                "futu_account_id": "1001",
                "fee_provenance": dict(explicit_fee),
                "strategy_snapshot": {
                    "strategy": "combo_yield",
                    "leg_role": "funding_put",
                    "strategy_group_id": "combo_yield:lx:hist-fee-1",
                },
            },
        ),
    )
    events_before = list(repo.list_trade_events())

    replay_deal = _deal(
        deal_id=hist_deal_id,
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=4.0,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_002_000_000,
        raw_payload={
            "fee_provenance": dict(explicit_fee),
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:hist-fee-1",
            },
        },
    )
    assert replay_deal.execution_input == {}

    monkeypatch.setattr(ledger_trade_writer, "utc_now_ms", lambda: frozen_at_ms + 5_000)
    norm_res = record_normalized_trade_event(repo, replay_deal)
    assert norm_res.created is False
    broker_res = record_broker_trade_open(repo, replay_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert broker_res.result.created is False
    assert repo.list_trade_events() == events_before

    # Changing explicit fee amount must still fail with fee evidence conflict.
    changed_fee_deal = _deal(
        deal_id=hist_deal_id,
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=4.0,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_002_000_000,
        raw_payload={
            "fee_provenance": {"basis": "actual", "amount": "9.99", "source": "futu_deal_fee"},
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:hist-fee-1",
            },
        },
    )
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_normalized_trade_event(repo, changed_fee_deal)
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_broker_trade_open(repo, changed_fee_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before


def test_historical_combo_open_replay_preserves_pair_intent_only_snapshot(
    tmp_path: Path,
) -> None:
    """R2-3: top-level combo_yield + pair_intent_id-only snapshot replays idempotently; modified payload conflicts."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    hist_deal_id = "deal-hist-pair-only-1"
    hist_event_id = f"futu:lx:1001:{hist_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_event_id,
            event_type="open",
            event_time_ms=1_780_003_000_000,
            contract_key=hist_key,
            contracts=1,
            price=4.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_deal_id,
                "futu_account_id": "1001",
                "strategy": "combo_yield",
                "strategy_snapshot": {"pair_intent_id": "pair-only-1"},
            },
        ),
    )
    events_before = list(repo.list_trade_events())

    replay_deal = _deal(
        deal_id=hist_deal_id,
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=4.0,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_003_000_000,
        raw_payload={
            "strategy": "combo_yield",
            "strategy_snapshot": {"pair_intent_id": "pair-only-1"},
        },
    )
    norm_res = record_normalized_trade_event(repo, replay_deal)
    assert norm_res.created is False
    broker_res = record_broker_trade_open(repo, replay_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert broker_res.result.created is False
    assert broker_res.fields["strategy"] == "combo_yield"
    assert broker_res.fields["strategy_snapshot"] == {"pair_intent_id": "pair-only-1"}
    stored = next(ev for ev in repo.list_trade_events() if ev["event_id"] == hist_event_id)
    assert stored["raw_payload"]["strategy"] == "combo_yield"
    assert stored["raw_payload"]["strategy_snapshot"] == {"pair_intent_id": "pair-only-1"}
    assert repo.list_trade_events() == events_before

    # Real economic or non-retired metadata modification must still fail with conflict.
    for bad_deal in (
        _deal(
            deal_id=hist_deal_id, futu_account_id="1001", symbol="NVDA", option_type="put",
            side="sell", position_effect="open", contracts=1, price=7.5, strike=95.0,
            multiplier=100, expiration_ymd="2026-09-18", currency="USD",
            trade_time_ms=1_780_003_000_000,
            raw_payload={"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "pair-only-1"}},
        ),
        _deal(
            deal_id=hist_deal_id, futu_account_id="1001", symbol="NVDA", option_type="put",
            side="sell", position_effect="open", contracts=1, price=4.0, strike=95.0,
            multiplier=100, expiration_ymd="2026-09-18", currency="USD",
            trade_time_ms=1_780_003_000_000,
            raw_payload={"strategy": "sell_put", "strategy_snapshot": {"pair_intent_id": "pair-only-1"}},
        ),
        _deal(
            deal_id=hist_deal_id, futu_account_id="1001", symbol="NVDA", option_type="put",
            side="sell", position_effect="open", contracts=1, price=4.0, strike=95.0,
            multiplier=100, expiration_ymd="2026-09-18", currency="USD",
            trade_time_ms=1_780_003_000_000,
            raw_payload={"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "pair-only-1", "extra": "mutated"}},
        ),
    ):
        with pytest.raises(ValueError, match="trade event conflict"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before


def test_record_broker_trade_open_and_normalized_open_reject_conflicting_price_and_return_stored_fields(
    tmp_path: Path,
) -> None:
    """R2-4: both public open entry points reject conflicting price/economics and return authoritative fields on duplicate."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    base_deal = _deal(
        deal_id="deal-r2-4-open-1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=2,
        price=3.25,
        strike=100.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_004_000_000,
    )
    created = record_broker_trade_open(repo, base_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert created.result.created is True
    assert float(created.fields["premium"]) == 3.25
    events_before = list(repo.list_trade_events())

    # Identical retry returns duplicate with authoritative stored fields and does not call writer.
    write_calls: list[object] = []

    def fail_if_written(*args: object) -> None:
        write_calls.append(args)
        raise AssertionError("duplicate open should not invoke persist_trade_event_fn")

    dup_broker = record_broker_trade_open(repo, base_deal, persist_trade_event_fn=fail_if_written)
    assert dup_broker.result.created is False
    assert float(dup_broker.fields["premium"]) == 3.25
    assert int(dup_broker.fields["contracts"]) == 2
    assert not write_calls

    dup_norm = record_normalized_trade_event(repo, base_deal)
    assert dup_norm.created is False
    assert repo.list_trade_events() == events_before

    # Same event_id with modified price or contracts MUST raise conflict on both public facades.
    for mutated in (
        _deal(
            deal_id="deal-r2-4-open-1", futu_account_id="1001", symbol="NVDA", option_type="put",
            side="sell", position_effect="open", contracts=2, price=9.99, strike=100.0,
            multiplier=100, expiration_ymd="2026-09-18", currency="USD", trade_time_ms=1_780_004_000_000,
        ),
        _deal(
            deal_id="deal-r2-4-open-1", futu_account_id="1001", symbol="NVDA", option_type="put",
            side="sell", position_effect="open", contracts=5, price=3.25, strike=100.0,
            multiplier=100, expiration_ymd="2026-09-18", currency="USD", trade_time_ms=1_780_004_000_000,
        ),
    ):
        with pytest.raises(ValueError, match="trade event conflict"):
            record_broker_trade_open(repo, mutated, persist_trade_event_fn=fail_if_written)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_normalized_trade_event(repo, mutated)
    assert not write_calls
    assert repo.list_trade_events() == events_before

    # Historical combo_yield open replayed via record_broker_trade_open returns authoritative historical fields.
    hist_deal_id = "deal-r2-4-hist-combo"
    hist_event_id = f"futu:lx:1001:{hist_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=90.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_event_id,
            event_type="open",
            event_time_ms=1_780_004_100_000,
            contract_key=hist_key,
            contracts=1,
            price=4.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_deal_id,
                "futu_account_id": "1001",
                "strategy_snapshot": {
                    "strategy": "combo_yield",
                    "leg_role": "funding_put",
                    "strategy_group_id": "combo_yield:lx:hist-r2-4",
                },
            },
        ),
    )
    hist_events_before = list(repo.list_trade_events())
    hist_replay = _deal(
        deal_id=hist_deal_id,
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=4.5,
        strike=90.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_004_100_000,
        raw_payload={
            "strategy_snapshot": {
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "combo_yield:lx:hist-r2-4",
            },
        },
    )
    hist_dup = record_broker_trade_open(repo, hist_replay, persist_trade_event_fn=fail_if_written)
    assert hist_dup.result.created is False
    assert float(hist_dup.fields["premium"]) == 4.5
    assert hist_dup.fields["strategy"] == "combo_yield"
    assert hist_dup.fields["strategy_group_id"] == "combo_yield:lx:hist-r2-4"
    assert hist_dup.fields["leg_role"] == "funding_put"
    assert hist_dup.fields["strategy_snapshot"]["strategy"] == "combo_yield"

    with pytest.raises(ValueError, match="trade event conflict"):
        record_broker_trade_open(
            repo,
            _deal(
                deal_id=hist_deal_id, futu_account_id="1001", symbol="NVDA", option_type="put",
                side="sell", position_effect="open", contracts=1, price=8.88, strike=90.0,
                multiplier=100, expiration_ymd="2026-09-18", currency="USD", trade_time_ms=1_780_004_100_000,
            ),
            persist_trade_event_fn=fail_if_written,
        )
    assert not write_calls
    assert repo.list_trade_events() == hist_events_before


def _standard_option_execution_input(
    *,
    external_execution_id: str,
    symbol: str = "NVDA",
    option_type: str = "put",
    strike: str = "95",
    expiration_ymd: str = "2026-09-18",
    side: str = "sell",
    quantity: str = "1",
    price: str = "2.5",
    position_effect: str | None = "open",
    external_order_id: str | None = "order-std-1",
    external_order_namespace: str | None = "futu.order",
    evidence_refs: list[str] | None = None,
    source_code: str = "US.NVDA260918P95000",
    occurred_at_utc: str = "2026-09-07T03:00:00Z",
) -> dict:
    return {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {
            "broker_account_id": "futu:REAL:1001",
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": symbol,
            "market": "US",
            "currency": "USD",
            "option_type": option_type,
            "strike": strike,
            "expiration_ymd": expiration_ymd,
            "multiplier": "100",
            "source_code": source_code,
        },
        "data_type": "execution",
        "external_id_namespace": "futu.deal",
        "external_execution_id": external_execution_id,
        "external_order_namespace": external_order_namespace,
        "external_order_id": external_order_id,
        "side": side,
        "quantity": quantity,
        "quantity_unit": "contract",
        "price": price,
        "currency": "USD",
        "occurred_at_utc": occurred_at_utc,
        "position_effect": position_effect,
        "evidence_refs": list(evidence_refs or ["source:push:1"]),
        "source_time": occurred_at_utc,
        "source_timezone": "UTC",
        "errors": [],
    }


def _standard_deal(
    *,
    external_execution_id: str,
    price: float = 2.5,
    contracts: int = 1,
    exec_price: str | None = None,
    exec_quantity: str | None = None,
    position_effect: str = "open",
    exec_position_effect: str | None = "open",
    side: str = "sell",
    external_order_id: str | None = "order-std-1",
    external_order_namespace: str | None = "futu.order",
    evidence_refs: list[str] | None = None,
    source_code: str = "US.NVDA260918P95000",
    multiplier_source: str = "cache",
    raw_payload_extra: dict | None = None,
    trade_time_ms: int = 1_788_750_000_000,
    occurred_at_utc: str = "2026-09-07T03:00:00Z",
) -> NormalizedTradeDeal:
    execution = _standard_option_execution_input(
        external_execution_id=external_execution_id,
        side=side,
        quantity=exec_quantity if exec_quantity is not None else str(contracts),
        price=exec_price if exec_price is not None else str(price),
        position_effect=exec_position_effect,
        external_order_id=external_order_id,
        external_order_namespace=external_order_namespace,
        evidence_refs=evidence_refs,
        source_code=source_code,
        occurred_at_utc=occurred_at_utc,
    )
    raw_payload = {
        "execution_input": dict(execution),
        **(dict(raw_payload_extra) if raw_payload_extra else {}),
    }
    return NormalizedTradeDeal(
        broker="富途",
        deal_id=external_execution_id,
        order_id=external_order_id,
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side=side,
        position_effect=position_effect,
        contracts=contracts,
        price=price,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_time_ms,
        raw_payload=raw_payload,
        multiplier_source=multiplier_source,
        execution_input=execution,
    )


def test_r3_1_normalized_adjust_rejects_yield_enhancement_mode_and_preserves_historical_replay(
    tmp_path: Path,
) -> None:
    """R3-1: new normalized adjust rejects non-empty yield_enhancement_mode across all payload locations."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_normalized_trade_event
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    open_res = record_normalized_trade_event(
        repo,
        _deal(
            deal_id="deal-r3-1-open",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=3.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_010_000_000,
        ),
    )
    assert open_res.created is True
    lot_id = open_res.lot_id
    assert lot_id
    events_before = list(repo.list_trade_events())
    lot_before = dict(repo.get_position_lot_fields(lot_id))

    bad_payloads = [
        {"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "income_upside_enhancement"}},
        {"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "return_first"}},
        {"target_lot_id": lot_id, "patch": {"strategy_snapshot": {"yield_enhancement_mode": "vol_convexity_enhancement"}}},
        {"target_lot_id": lot_id, "yield_enhancement_mode": "income_upside_enhancement", "patch": {"note": "top-level"}},
        {"target_lot_id": lot_id, "strategy_snapshot": {"yield_enhancement_mode": "income_upside_enhancement"}, "patch": {"note": "snap"}},
        {"target_lot_id": lot_id, "attribution_decision": {"yield_enhancement_mode": "income_upside_enhancement"}, "patch": {"note": "dec"}},
        {"target_lot_id": lot_id, "attribution_decision": {"members": [{"after": {"yield_enhancement_mode": "income_upside_enhancement"}}]}, "patch": {"note": "member"}},
    ]
    for idx, raw_payload in enumerate(bad_payloads, start=1):
        with pytest.raises(ValueError, match="retired"):
            record_normalized_trade_event(
                repo,
                _deal(
                    deal_id=f"deal-r3-1-bad-{idx}",
                    futu_account_id="1001",
                    symbol="NVDA",
                    option_type="put",
                    side="sell",
                    position_effect="adjust",
                    contracts=0,
                    price=0.0,
                    strike=100.0,
                    multiplier=100,
                    expiration_ymd="2026-09-18",
                    currency="USD",
                    trade_time_ms=1_780_010_100_000 + idx,
                    raw_payload=raw_payload,
                ),
            )
    assert repo.list_trade_events() == events_before
    assert repo.get_position_lot_fields(lot_id) == lot_before

    # Mixed atomic batch (1 valid economic adjust + 1 retired yield_enhancement_mode adjust) rolls back completely.
    valid_adj_deal = _deal(
        deal_id="deal-r3-1-batch-ok",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=0,
        price=0.0,
        strike=100.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_010_200_000,
        raw_payload={"target_lot_id": lot_id, "patch": {"premium": 3.25}},
    )
    bad_batch_deal = _deal(
        deal_id="deal-r3-1-batch-bad",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=0,
        price=0.0,
        strike=100.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_780_010_200_001,
        raw_payload={"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "income_upside_enhancement"}},
    )
    with pytest.raises(ValueError, match="retired"):
        persist_normalized_trade_events_atomically(repo, [valid_adj_deal, bad_batch_deal])
    assert repo.list_trade_events() == events_before
    assert repo.get_position_lot_fields(lot_id) == lot_before

    # Clearing yield_enhancement_mode (None / empty) remains allowed.
    clear_res = record_normalized_trade_event(
        repo,
        _deal(
            deal_id="deal-r3-1-clear",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=0,
            price=0.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_010_250_000,
            raw_payload={"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": None}},
        ),
    )
    assert clear_res.created is True

    # Historical adjust carrying patch.yield_enhancement_mode still replays idempotently.
    hist_adj_deal_id = "deal-r3-1-hist-yem"
    hist_adj_event_id = f"futu:lx:1001:{hist_adj_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=100.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_adj_event_id,
            event_type="adjust",
            event_time_ms=1_780_010_300_000,
            contract_key=hist_key,
            contracts=0,
            price=0.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            target_lot_id=lot_id,
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_adj_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_adj_deal_id,
                "futu_account_id": "1001",
                "target_lot_id": lot_id,
                "patch": {"yield_enhancement_mode": "income_upside_enhancement"},
            },
        ),
    )
    events_with_hist = list(repo.list_trade_events())
    replay_res = record_normalized_trade_event(
        repo,
        _deal(
            deal_id=hist_adj_deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=0,
            price=0.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_010_300_000,
            raw_payload={"target_lot_id": lot_id, "patch": {"yield_enhancement_mode": "income_upside_enhancement"}},
        ),
    )
    assert replay_res.created is False
    assert repo.list_trade_events() == events_with_hist


def test_r3_3_historical_combo_open_replay_rejects_explicit_conflicting_pair_intent_and_metadata(
    tmp_path: Path,
) -> None:
    """R3-3: explicit conflicting pair_intent_id/group/role/mode on historical combo replay must conflict."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import (
        persist_trade_event_object,
        verify_existing_normalized_open_replay,
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    hist_deal_id = "deal-r3-3-pair"
    hist_event_id = f"futu:lx:1001:{hist_deal_id}"
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_event_id,
            event_type="open",
            event_time_ms=1_780_011_000_000,
            contract_key=hist_key,
            contracts=1,
            price=4.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_event_id,
                "side": "sell",
                "order_id": "order-1",
                "multiplier_source": "cache",
                "source_deal_id": hist_deal_id,
                "futu_account_id": "1001",
                "strategy": "combo_yield",
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    events_before = list(repo.list_trade_events())
    stored_row = next(ev for ev in events_before if ev["event_id"] == hist_event_id)

    def _make(raw_payload: dict) -> NormalizedTradeDeal:
        return _deal(
            deal_id=hist_deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=4.0,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_780_011_000_000,
            raw_payload=raw_payload,
        )

    # Matching "A", equivalent strategy alias, and omitted strategy fields all replay idempotently returning "A".
    for ok_payload in (
        {"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "A"}},
        {"strategy": "ye", "strategy_snapshot": {"pair_intent_id": "A"}},
        {},
    ):
        ok_deal = _make(ok_payload)
        verified = verify_existing_normalized_open_replay(ok_deal, stored_row)
        assert verified.raw_payload["strategy_snapshot"]["pair_intent_id"] == "A"
        assert record_normalized_trade_event(repo, ok_deal).created is False
        broker_res = record_broker_trade_open(repo, ok_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert broker_res.result.created is False
        assert broker_res.fields["strategy_snapshot"]["pair_intent_id"] == "A"

    # Explicit conflicting pair_intent_id "B" or newly injected retired keys must be rejected across all entry points.
    for bad_payload in (
        {"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "B"}},
        {"strategy": "combo_yield", "pair_intent_id": "B"},
        {"strategy": "combo_yield", "strategy_group_id": "combo_yield:lx:other", "strategy_snapshot": {"pair_intent_id": "A"}},
        {"strategy": "combo_yield", "leg_role": "funding_put", "strategy_snapshot": {"pair_intent_id": "A"}},
        {"strategy": "combo_yield", "yield_enhancement_mode": "income_upside_enhancement", "strategy_snapshot": {"pair_intent_id": "A"}},
        {"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "A", "strategy_group_id": "combo_yield:lx:other"}},
        {"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "A", "leg_role": "funding_put"}},
        {"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "A", "yield_enhancement_mode": "income_upside_enhancement"}},
    ):
        bad_deal = _make(bad_payload)
        with pytest.raises(ValueError, match="trade event conflict"):
            verify_existing_normalized_open_replay(bad_deal, stored_row)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before


def test_r3_4_record_broker_trade_open_standard_execution_replay_diagnostics_late_order_void_and_conflicts(
    tmp_path: Path,
) -> None:
    """R3-4: record_broker_trade_open uses standard execution replay semantics, not literal JSON diffing."""
    import pytest

    from src.application.ledger.api import (
        record_broker_trade_open,
        record_normalized_trade_event,
        record_trade_event_void,
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    initial_deal = _standard_deal(
        external_execution_id="exec-r3-4-open-1",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        evidence_refs=["source:push:1"],
        source_code="US.NVDA260918P95000",
        multiplier_source="cache",
    )
    created = record_broker_trade_open(repo, initial_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert created.result.created is True
    assert float(created.fields["premium"]) == 2.5
    events_after_open = list(repo.list_trade_events())

    write_calls: list[object] = []

    def fail_if_written(*args: object) -> None:
        write_calls.append(args)
        raise AssertionError("pure duplicate should not invoke persist_trade_event_fn")

    # 1. Same execution with different source diagnostics replays idempotently without writing.
    diff_diag_deal = _standard_deal(
        external_execution_id="exec-r3-4-open-1",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        evidence_refs=["source:history:99"],
        source_code="US.NVDA260918P00095000",
        multiplier_source="futu_api",
        raw_payload_extra={"source_diagnostic_tag": "reconcile-pass-2"},
    )
    dup_broker = record_broker_trade_open(repo, diff_diag_deal, persist_trade_event_fn=fail_if_written)
    assert dup_broker.result.created is False
    assert float(dup_broker.fields["premium"]) == 2.5
    assert not write_calls
    assert record_normalized_trade_event(repo, diff_diag_deal).created is False
    assert repo.list_trade_events() == events_after_open

    # 2. Late-arriving compatible order identity enriches the stored event through controlled flow.
    late_order_deal = _standard_deal(
        external_execution_id="exec-r3-4-open-1",
        price=2.5,
        contracts=1,
        external_order_id="late-order-r3-4",
        external_order_namespace="futu.order",
        evidence_refs=["source:history:late-order"],
    )
    enriched_res = record_broker_trade_open(repo, late_order_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert enriched_res.result.created is False
    events_after_enrich = list(repo.list_trade_events())
    stored_enriched = events_after_enrich[0]
    assert stored_enriched["raw_payload"]["order_id"] == "late-order-r3-4"
    assert stored_enriched["raw_payload"]["execution_order_identity_enrichments"]

    # 3. Replaying after order enrichment (now containing storage audit field) is a pure duplicate without writing.
    post_enrich_retry = _standard_deal(
        external_execution_id="exec-r3-4-open-1",
        price=2.5,
        contracts=1,
        external_order_id="late-order-r3-4",
        external_order_namespace="futu.order",
        evidence_refs=["source:history:after-enrich"],
    )
    post_dup = record_broker_trade_open(repo, post_enrich_retry, persist_trade_event_fn=fail_if_written)
    assert post_dup.result.created is False
    assert not write_calls
    assert record_normalized_trade_event(repo, post_enrich_retry).created is False
    assert repo.list_trade_events() == events_after_enrich

    # 4. Real economic / order / fee conflicts are rejected on both public entry points with zero writes.
    conflict_cases = [
        (
            _standard_deal(external_execution_id="exec-r3-4-open-1", price=9.99, contracts=1,
                           external_order_id="late-order-r3-4", external_order_namespace="futu.order"),
            "trade_execution_economic_conflict",
        ),
        (
            _standard_deal(external_execution_id="exec-r3-4-open-1", price=2.5, contracts=3,
                           external_order_id="late-order-r3-4", external_order_namespace="futu.order"),
            "trade_execution_economic_conflict",
        ),
        (
            _standard_deal(external_execution_id="exec-r3-4-open-1", price=2.5, contracts=1,
                           external_order_id="other-order", external_order_namespace="futu.order"),
            "trade_execution_economic_conflict",
        ),
        (
            _standard_deal(
                external_execution_id="exec-r3-4-open-1",
                price=2.5,
                contracts=1,
                external_order_id="late-order-r3-4",
                external_order_namespace="futu.order",
                raw_payload_extra={"fee_provenance": {"basis": "actual", "amount": "9.99", "source": "futu_deal_fee"}},
            ),
            "fee evidence conflict",
        ),
    ]
    for bad_deal, expected_match in conflict_cases:
        with pytest.raises(ValueError, match=expected_match):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=fail_if_written)
        with pytest.raises(ValueError, match=expected_match):
            record_normalized_trade_event(repo, bad_deal)
    assert not write_calls
    assert repo.list_trade_events() == events_after_enrich

    # 5. Historical combo_yield standard execution open rejects explicit conflicting pair_intent_id="B" on both facades.
    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from domain.domain.trade_execution import execution_identity_from_input
    from src.application.ledger.writer import persist_trade_event_object

    hist_std_deal = _standard_deal(
        external_execution_id="exec-r3-4-hist-combo",
        price=3.0,
        contracts=1,
        external_order_id="order-r3-4-hist",
        external_order_namespace="futu.order",
    )
    hist_std_event_id = f"futu:lx:1001:{hist_std_deal.deal_id}"
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id=hist_std_event_id,
            event_type="open",
            event_time_ms=hist_std_deal.trade_time_ms,
            contract_key=ContractKey.from_values(
                broker="富途", account="lx", underlying_symbol="NVDA",
                option_type="put", strike=95.0, expiration_ymd="2026-09-18",
            ),
            contracts=1,
            price=3.0,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "external_event_key": hist_std_event_id,
                "side": "sell",
                "order_id": "order-r3-4-hist",
                "multiplier_source": "cache",
                "source_deal_id": hist_std_deal.deal_id,
                "futu_account_id": "1001",
                "execution_id": execution_identity_from_input(hist_std_deal.execution_input),
                "execution_input": dict(hist_std_deal.execution_input),
                "strategy": "combo_yield",
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    ok_hist_std = _standard_deal(
        external_execution_id="exec-r3-4-hist-combo",
        price=3.0,
        contracts=1,
        external_order_id="order-r3-4-hist",
        external_order_namespace="futu.order",
        evidence_refs=["source:history:diff-diag"],
        raw_payload_extra={"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "A"}},
    )
    assert record_broker_trade_open(repo, ok_hist_std, persist_trade_event_fn=fail_if_written).result.created is False
    assert record_normalized_trade_event(repo, ok_hist_std).created is False

    bad_hist_std = _standard_deal(
        external_execution_id="exec-r3-4-hist-combo",
        price=3.0,
        contracts=1,
        external_order_id="order-r3-4-hist",
        external_order_namespace="futu.order",
        raw_payload_extra={"strategy": "combo_yield", "strategy_snapshot": {"pair_intent_id": "B"}},
    )
    with pytest.raises(ValueError, match="trade event conflict"):
        record_broker_trade_open(repo, bad_hist_std, persist_trade_event_fn=fail_if_written)
    with pytest.raises(ValueError, match="trade event conflict"):
        record_normalized_trade_event(repo, bad_hist_std)

    # 6. Voided standard open event cannot be treated as a valid duplicate.
    record_trade_event_void(
        repo,
        event_id=stored_enriched["event_id"],
        reason="r3-4 void test",
    )
    events_after_void = list(repo.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_broker_trade_open(repo, post_enrich_retry, persist_trade_event_fn=fail_if_written)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_normalized_trade_event(repo, post_enrich_retry)
    assert not write_calls
    assert repo.list_trade_events() == events_after_void


def test_r3_5_standard_execution_rejects_outer_price_or_contracts_mismatch_and_allows_valid_split(
    tmp_path: Path,
) -> None:
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.option_allocation import allocate_broker_option_execution
    from src.application.ledger.writer import persist_normalized_trade_events_atomically

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    base = _standard_deal(
        external_execution_id="exec-r3-5-open-1",
        price=2.5,
        contracts=1,
        external_order_id="order-r3-5-1",
        external_order_namespace="futu.order",
    )
    assert record_normalized_trade_event(repo, base).created is True
    events_before = list(repo.list_trade_events())

    # Outer price tampered (9.99 vs embedded 2.5) or outer contracts tampered (5 vs embedded 1) MUST fail on both facades.
    for contradictory in (
        replace(base, price=9.99),
        replace(base, contracts=5),
    ):
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo, contradictory)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(repo, contradictory, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before

    # Brand-new contradictory standard execution is also rejected before write.
    new_contradictory = replace(
        _standard_deal(external_execution_id="exec-r3-5-brand-new-bad", price=2.5, contracts=1),
        price=7.77,
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, new_contradictory)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, new_contradictory, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before

    # Legitimate split execution replay (across-zero buy 3 closing 1 short put + opening 2 long puts) still passes.
    across_zero_deal = _standard_deal(
        external_execution_id="exec-r3-5-split-1",
        side="buy",
        price=1.5,
        contracts=3,
        position_effect="",
        exec_position_effect=None,
        external_order_id="order-r3-5-split",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_500_000,
        occurred_at_utc="2026-09-07T03:08:20Z",
    )
    ops = allocate_broker_option_execution(repo, across_zero_deal, apply_changes=True)
    assert len(ops) == 2
    split_rows = [
        ev for ev in repo.list_trade_events()
        if (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "exec-r3-5-split-1"
    ]
    assert len(split_rows) == 2
    open_split_row = next(ev for ev in split_rows if ev["event_type"] == "open")
    close_split_row = next(ev for ev in split_rows if ev["event_type"] == "close")
    assert open_split_row["contracts"] == 2
    assert close_split_row["contracts"] == 1

    # Replaying the valid split open child with its broker_deal_completion allocation succeeds.
    valid_split_open_child = replace(
        across_zero_deal,
        position_effect="open",
        contracts=2,
        raw_payload={
            **across_zero_deal.raw_payload,
            "broker_deal_completion": dict(open_split_row["raw_payload"]["broker_deal_completion"]),
        },
    )
    valid_split_close_child = replace(
        across_zero_deal,
        deal_id=f"{across_zero_deal.deal_id}:close:{close_split_row['target_lot_id']}",
        position_effect="close",
        contracts=1,
        raw_payload={
            **across_zero_deal.raw_payload,
            "source_deal_id": across_zero_deal.deal_id,
            "target_lot_id": close_split_row["target_lot_id"],
            "record_id": close_split_row["target_lot_id"],
            "broker_deal_completion": dict(close_split_row["raw_payload"]["broker_deal_completion"]),
        },
    )
    batch_replay = persist_normalized_trade_events_atomically(
        repo,
        [valid_split_close_child, valid_split_open_child],
    )
    assert all(item.created is False for item in batch_replay)

    # Tampering split child's price or contracts must be rejected.
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, replace(valid_split_open_child, price=8.88))
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, replace(valid_split_open_child, contracts=3))


def test_r4_1_single_and_batch_entries_reject_incomplete_split_on_first_publish(
    tmp_path: Path,
) -> None:
    """R4-1: single and batch entries reject incomplete split on first publish with zero writes."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.option_allocation import allocate_broker_option_execution
    from src.application.ledger.writer import persist_normalized_trade_events_atomically

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    full_open_3 = _standard_deal(
        external_execution_id="exec-r4-1-open-3",
        side="sell",
        price=2.5,
        contracts=3,
        external_order_id="order-r4-1-1",
        external_order_namespace="futu.order",
    )
    incomplete_open_1 = replace(
        full_open_3,
        contracts=1,
        raw_payload={
            **full_open_3.raw_payload,
            "broker_deal_completion": {
                "source_deal_id": full_open_3.deal_id,
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 1,
                "allocated_contracts": 1,
            },
        },
    )

    # First-publish incomplete split leg MUST be rejected across single & batch entry points with zero writes.
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_normalized_trade_event(repo, incomplete_open_1)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_broker_trade_open(repo, incomplete_open_1, persist_trade_event_fn=record_normalized_trade_event)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        persist_normalized_trade_events_atomically(repo, [incomplete_open_1])
    assert repo.list_trade_events() == []
    assert repo.list_position_lots() == []

    # Subsequent complete 3-contract original deal succeeds cleanly.
    full_res = record_normalized_trade_event(repo, full_open_3)
    assert full_res.created is True
    lots = repo.list_position_lots()
    assert len(lots) == 1
    assert lots[0]["fields"]["contracts_open"] == 3

    # Also verify across-zero complete 1+2 split works after rejecting a partial 1-of-3 split first.
    seed_short_1 = _standard_deal(
        external_execution_id="exec-r4-1-seed-short-1",
        side="sell",
        price=3.0,
        contracts=1,
        external_order_id="order-r4-1-seed",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_000_000,
        occurred_at_utc="2026-09-07T03:00:00Z",
    )
    repo2 = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger2.sqlite3")
    assert record_normalized_trade_event(repo2, seed_short_1).created is True
    across_zero_3 = _standard_deal(
        external_execution_id="exec-r4-1-across-zero-3",
        side="buy",
        price=1.5,
        contracts=3,
        position_effect="",
        exec_position_effect=None,
        external_order_id="order-r4-1-az",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_500_000,
        occurred_at_utc="2026-09-07T03:08:20Z",
    )
    partial_az_open = replace(
        across_zero_3,
        position_effect="open",
        contracts=2,
        raw_payload={
            **across_zero_3.raw_payload,
            "broker_deal_completion": {
                "source_deal_id": across_zero_3.deal_id,
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 2,
                "allocated_contracts": 2,
            },
        },
    )
    events_before = list(repo2.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_normalized_trade_event(repo2, partial_az_open)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_broker_trade_open(repo2, partial_az_open, persist_trade_event_fn=record_normalized_trade_event)
    assert repo2.list_trade_events() == events_before

    # Complete across-zero 1+2 split persists cleanly, and single-child replay of the complete split succeeds.
    ops = allocate_broker_option_execution(repo2, across_zero_3, apply_changes=True)
    assert len(ops) == 2
    assert record_normalized_trade_event(repo2, partial_az_open).created is False
    assert record_broker_trade_open(repo2, partial_az_open, persist_trade_event_fn=record_normalized_trade_event).result.created is False


def test_r4_2_standard_execution_reconciles_outer_account_order_and_time(
    tmp_path: Path,
) -> None:
    """R4-2: outer and embedded execution_input account, order, and trade_time_ms must agree on write and replay."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    base_exec = _standard_option_execution_input(
        external_execution_id="exec-r4-2-norm-1",
        price="2.5",
        quantity="1",
        external_order_id="order-std-1",
        external_order_namespace="futu.order",
        occurred_at_utc="2026-09-07T03:00:00Z",
    )

    # 1. Real normalize_trade_deal with conflicting outer futu_account_id / order_id MUST fail on first write.
    conflicting_raw_payloads = [
        {"futu_account_id": "2002", "order_id": "order-std-1", "execution_input": dict(base_exec)},
        {"futu_account_id": "1001", "order_id": "wrong", "execution_input": dict(base_exec)},
        {"futu_account_id": "2002", "order_id": "wrong", "execution_input": dict(base_exec)},
    ]
    for payload in conflicting_raw_payloads:
        bad_deal = normalize_trade_deal(payload)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == []

    # 2. Mutating DTO internal_account (lx -> sy) or trade_time_ms (+1 day) MUST fail on first write.
    clean_deal = normalize_trade_deal({"execution_input": dict(base_exec)})
    for bad_dto in (
        replace(clean_deal, internal_account="sy"),
        replace(clean_deal, trade_time_ms=int(clean_deal.trade_time_ms) + 86_400_000),
        replace(clean_deal, futu_account_id="2002"),
        replace(clean_deal, order_id="wrong"),
    ):
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, bad_dto)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo, bad_dto, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == []

    # 3. Clean first write succeeds; replays with tampered outer order/time/account MUST fail on both facades.
    assert record_broker_trade_open(repo, clean_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is True
    events_after_clean = list(repo.list_trade_events())
    assert events_after_clean[0]["contract_key"]["account"] == "lx"
    assert events_after_clean[0]["raw_payload"]["futu_account_id"] == "1001"
    assert events_after_clean[0]["raw_payload"]["order_id"] == "order-std-1"

    for bad_replay in (
        replace(clean_deal, order_id="wrong"),
        replace(clean_deal, raw_payload={**clean_deal.raw_payload, "order_id": "wrong"}),
        replace(clean_deal, trade_time_ms=int(clean_deal.trade_time_ms) + 86_400_000),
        replace(clean_deal, futu_account_id="2002"),
        replace(clean_deal, internal_account="sy"),
    ):
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, bad_replay)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo, bad_replay, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_after_clean

    # 4. Unlabeled execution mapped via futu_account_mapping works, rejects cross-account replay,
    #    and preserves omitted order + late-arriving CAS order enrichment.
    unlabeled_exec = {
        **base_exec,
        "external_execution_id": "exec-r4-2-unlabeled",
        "external_order_id": None,
        "external_order_namespace": None,
        "broker_account_ref": {
            **base_exec["broker_account_ref"],
            "account_label": None,
        },
    }
    mapped_deal = normalize_trade_deal(
        {"execution_input": dict(unlabeled_exec)},
        futu_account_mapping={"1001": "lx"},
    )
    assert mapped_deal.internal_account == "lx"
    assert record_broker_trade_open(repo, mapped_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is True
    # Contradictory outer raw_payload internal_account vs DTO internal_account on unlabeled replay MUST fail.
    cross_acct_replay = replace(
        mapped_deal,
        internal_account="sy",
        raw_payload={**mapped_deal.raw_payload, "internal_account": "lx"},
    )
    with pytest.raises(ValueError, match="trade_execution_"):
        record_normalized_trade_event(repo, cross_acct_replay)
    with pytest.raises(ValueError, match="trade_execution_"):
        record_broker_trade_open(repo, cross_acct_replay, persist_trade_event_fn=record_normalized_trade_event)
    # Valid same-account replay succeeds.
    assert record_normalized_trade_event(repo, mapped_deal).created is False
    # Late-arriving order identity CAS enrichment still succeeds.
    late_order_exec = {
        **unlabeled_exec,
        "external_order_id": "order-r4-2-late",
        "external_order_namespace": "futu.order",
    }
    late_order_deal = normalize_trade_deal(
        {"execution_input": dict(late_order_exec)},
        futu_account_mapping={"1001": "lx"},
    )
    enriched = record_broker_trade_open(repo, late_order_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert enriched.result.created is False
    enriched_row = next(
        ev for ev in repo.list_trade_events()
        if (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "exec-r4-2-unlabeled"
    )
    assert enriched_row["raw_payload"]["order_id"] == "order-r4-2-late"
    # Replay with omitted order after enrichment still succeeds idempotently.
    assert record_broker_trade_open(repo, mapped_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False
    # Replay with conflicting outer order_id (even when execution_input omits order) MUST fail.
    bad_outer_order = replace(mapped_deal, order_id="wrong-late-order")
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, bad_outer_order)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, bad_outer_order, persist_trade_event_fn=record_normalized_trade_event)


def test_r4_4_historical_combo_replay_rejects_mutually_exclusive_csp_lc_and_cc_lp(
    tmp_path: Path,
) -> None:
    """R4-4: mutually exclusive historical structures csp_lc and cc_lp must conflict on both public APIs."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from domain.domain.trade_execution import execution_identity_from_input
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )

    for stored_strategy, bad_strategies, ok_strategies in (
        ("csp_lc", ("cc_lp",), ("csp_lc", "sp_lc")),
        ("cc_lp", ("csp_lc", "sp_lc"), ("cc_lp",)),
    ):
        # Legacy historical open
        legacy_deal_id = f"deal-r4-4-legacy-{stored_strategy}"
        legacy_event_id = f"futu:lx:1001:{legacy_deal_id}"
        persist_trade_event_object(
            repo,
            TradeEvent(
                event_id=legacy_event_id,
                event_type="open",
                event_time_ms=1_780_011_000_000,
                contract_key=key,
                contracts=1,
                price=4.0,
                currency="USD",
                multiplier=100,
                source="opend_push",
                raw_payload={
                    "source_type": "broker_trade_event",
                    "source": "api",
                    "external_event_key": legacy_event_id,
                    "side": "sell",
                    "order_id": "order-1",
                    "multiplier_source": "cache",
                    "source_deal_id": legacy_deal_id,
                    "futu_account_id": "1001",
                    "strategy": stored_strategy,
                },
            ),
        )
        # Standard execution historical open
        std_deal = _standard_deal(
            external_execution_id=f"exec-r4-4-std-{stored_strategy}",
            price=4.0,
            contracts=1,
            external_order_id="order-r4-4-std",
            external_order_namespace="futu.order",
        )
        std_event_id = f"futu:lx:1001:{std_deal.deal_id}"
        persist_trade_event_object(
            repo,
            TradeEvent(
                event_id=std_event_id,
                event_type="open",
                event_time_ms=std_deal.trade_time_ms,
                contract_key=key,
                contracts=1,
                price=4.0,
                currency="USD",
                multiplier=100,
                source="opend_push",
                raw_payload={
                    "source_type": "broker_trade_event",
                    "source": "api",
                    "external_event_key": std_event_id,
                    "side": "sell",
                    "order_id": "order-r4-4-std",
                    "multiplier_source": "cache",
                    "source_deal_id": std_deal.deal_id,
                    "futu_account_id": "1001",
                    "execution_id": execution_identity_from_input(std_deal.execution_input),
                    "execution_input": dict(std_deal.execution_input),
                    "strategy": stored_strategy,
                },
            ),
        )
        events_before = list(repo.list_trade_events())

        # Equivalent aliases and omitted strategy replay idempotently.
        for ok_payload in (*({"strategy": s} for s in ok_strategies), {}):
            ok_legacy = _deal(
                deal_id=legacy_deal_id, futu_account_id="1001", symbol="NVDA",
                option_type="put", side="sell", position_effect="open",
                contracts=1, price=4.0, strike=95.0, multiplier=100,
                expiration_ymd="2026-09-18", currency="USD",
                trade_time_ms=1_780_011_000_000, raw_payload=ok_payload,
            )
            assert record_normalized_trade_event(repo, ok_legacy).created is False
            assert record_broker_trade_open(repo, ok_legacy, persist_trade_event_fn=record_normalized_trade_event).result.created is False

            ok_std = _standard_deal(
                external_execution_id=f"exec-r4-4-std-{stored_strategy}",
                price=4.0, contracts=1,
                external_order_id="order-r4-4-std", external_order_namespace="futu.order",
                raw_payload_extra=ok_payload,
            )
            assert record_normalized_trade_event(repo, ok_std).created is False
            assert record_broker_trade_open(repo, ok_std, persist_trade_event_fn=record_normalized_trade_event).result.created is False

        # Mutually exclusive structures MUST conflict on both entry points (legacy & standard).
        for bad_strategy in bad_strategies:
            bad_legacy = _deal(
                deal_id=legacy_deal_id, futu_account_id="1001", symbol="NVDA",
                option_type="put", side="sell", position_effect="open",
                contracts=1, price=4.0, strike=95.0, multiplier=100,
                expiration_ymd="2026-09-18", currency="USD",
                trade_time_ms=1_780_011_000_000, raw_payload={"strategy": bad_strategy},
            )
            with pytest.raises(ValueError, match="trade event conflict"):
                record_normalized_trade_event(repo, bad_legacy)
            with pytest.raises(ValueError, match="trade event conflict"):
                record_broker_trade_open(repo, bad_legacy, persist_trade_event_fn=record_normalized_trade_event)

            bad_std = _standard_deal(
                external_execution_id=f"exec-r4-4-std-{stored_strategy}",
                price=4.0, contracts=1,
                external_order_id="order-r4-4-std", external_order_namespace="futu.order",
                raw_payload_extra={"strategy": bad_strategy},
            )
            with pytest.raises(ValueError, match="trade event conflict"):
                record_normalized_trade_event(repo, bad_std)
            with pytest.raises(ValueError, match="trade event conflict"):
                record_broker_trade_open(repo, bad_std, persist_trade_event_fn=record_normalized_trade_event)

        assert repo.list_trade_events() == events_before


def test_r4_5_standard_execution_replay_rejects_raw_broker_fee_mutation(
    tmp_path: Path,
) -> None:
    """R4-5: mutating raw broker total_fee/components/nested fee on standard replay conflicts on both facades."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    initial = _standard_deal(
        external_execution_id="exec-r4-5-raw-fee",
        price=2.5,
        contracts=1,
        external_order_id="order-r4-5-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"total_fee": "2"},
    )
    assert record_broker_trade_open(repo, initial, persist_trade_event_fn=record_normalized_trade_event).result.created is True
    events_before = list(repo.list_trade_events())
    assert float(events_before[0]["fees"]) == 2.0
    assert events_before[0]["raw_payload"]["fee_provenance"]["basis"] == "actual"

    # Exact replay and omitted-fee replay both succeed idempotently.
    assert record_normalized_trade_event(repo, initial).created is False
    assert record_broker_trade_open(repo, initial, persist_trade_event_fn=record_normalized_trade_event).result.created is False
    omitted_fee = _standard_deal(
        external_execution_id="exec-r4-5-raw-fee",
        price=2.5,
        contracts=1,
        external_order_id="order-r4-5-1",
        external_order_namespace="futu.order",
    )
    assert record_normalized_trade_event(repo, omitted_fee).created is False
    assert record_broker_trade_open(repo, omitted_fee, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Mutating raw total_fee (2 -> 9, 2 -> 0), components, or nested raw payload MUST fail on both facades.
    for bad_fee_extra in (
        {"total_fee": "9"},
        {"total_fee": "0"},
        {"commission": "-5", "platform_fee": "-4"},
        {"deal": {"total_fee": "9"}},
    ):
        bad_deal = _standard_deal(
            external_execution_id="exec-r4-5-raw-fee",
            price=2.5,
            contracts=1,
            external_order_id="order-r4-5-1",
            external_order_namespace="futu.order",
            raw_payload_extra=bad_fee_extra,
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event)

    assert repo.list_trade_events() == events_before


def test_r4_6_standard_execution_without_order_id_replays_missing_fee_and_rejects_mutation(
    tmp_path: Path,
) -> None:
    """R4-6: no-order-id explicit actual fee stored as missing replays idempotently, while changed fee conflicts."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    no_order_deal = _standard_deal(
        external_execution_id="exec-r4-6-no-order",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={
            "fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"},
        },
    )
    first = record_broker_trade_open(repo, no_order_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert first.result.created is True
    events_before = list(repo.list_trade_events())
    stored_prov = events_before[0]["raw_payload"]["fee_provenance"]
    assert float(events_before[0]["fees"]) == 0.0
    assert stored_prov["basis"] == "missing"
    assert stored_prov["reason"] == "actual_fee_evidence_not_admitted"

    # Exact retry MUST succeed idempotently on both public entry points.
    assert record_normalized_trade_event(repo, no_order_deal).created is False
    assert record_broker_trade_open(repo, no_order_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Mutating the unadmitted fee amount (2 -> 9) or switching to another missing reason MUST fail on both facades.
    for bad_extra in (
        {"fee_provenance": {"basis": "actual", "amount": "9", "source": "futu_deal_fee"}},
        {"fee_provenance": {"basis": "missing", "source": "writer", "reason": "other_reason"}},
    ):
        bad_retry = _standard_deal(
            external_execution_id="exec-r4-6-no-order",
            price=2.5,
            contracts=1,
            external_order_id=None,
            external_order_namespace=None,
            raw_payload_extra=bad_extra,
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo, bad_retry)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo, bad_retry, persist_trade_event_fn=record_normalized_trade_event)

    assert repo.list_trade_events() == events_before


def test_r4_7_across_zero_split_actual_fee_replay_reuses_allocation_and_rejects_mutation(
    tmp_path: Path,
) -> None:
    """R4-7: across-zero split (close 1 + open 2, total actual fee 3 -> 1 & 2) replays idempotently and rejects mutations."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.option_allocation import allocate_broker_option_execution

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    seed_short = _standard_deal(
        external_execution_id="exec-r4-7-seed",
        side="sell",
        price=3.0,
        contracts=1,
        external_order_id="order-r4-7-seed",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_000_000,
        occurred_at_utc="2026-09-07T03:00:00Z",
    )
    assert record_normalized_trade_event(repo, seed_short).created is True

    across_zero_deal = _standard_deal(
        external_execution_id="exec-r4-7-az",
        side="buy",
        price=1.5,
        contracts=3,
        position_effect="",
        exec_position_effect=None,
        external_order_id="order-r4-7-az",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_500_000,
        occurred_at_utc="2026-09-07T03:08:20Z",
        raw_payload_extra={
            "fee_provenance": {"basis": "actual", "amount": "3", "source": "futu_deal_fee"},
        },
    )
    ops = allocate_broker_option_execution(repo, across_zero_deal, apply_changes=True)
    assert len(ops) == 2
    events_before = list(repo.list_trade_events())
    split_rows = [
        ev for ev in events_before
        if (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "exec-r4-7-az"
    ]
    close_row = next(ev for ev in split_rows if ev["event_type"] == "close")
    open_row = next(ev for ev in split_rows if ev["event_type"] == "open")
    assert float(close_row["fees"]) == 1.0
    assert float(open_row["fees"]) == 2.0

    # Replaying open child with original source actual fee=3 MUST succeed idempotently on both facades.
    open_child = replace(
        across_zero_deal,
        position_effect="open",
        contracts=2,
        raw_payload={
            **across_zero_deal.raw_payload,
            "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
        },
    )
    assert record_normalized_trade_event(repo, open_child).created is False
    assert record_broker_trade_open(repo, open_child, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Mutating source total fee (3 -> 9 or 3 -> 2) or changing source MUST conflict on both facades.
    for bad_prov in (
        {"basis": "actual", "amount": "9", "source": "futu_deal_fee"},
        {"basis": "actual", "amount": "2", "source": "futu_deal_fee"},
        {"basis": "actual", "amount": "3", "source": "other_source"},
    ):
        bad_child = replace(
            open_child,
            raw_payload={**open_child.raw_payload, "fee_provenance": bad_prov},
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo, bad_child)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo, bad_child, persist_trade_event_fn=record_normalized_trade_event)

    assert repo.list_trade_events() == events_before

    # Also verify rounding residual (total actual fee 1 across 1+2 -> 0.333333 & 0.666667) replays idempotently.
    repo_res = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger_res.sqlite3")
    assert record_normalized_trade_event(repo_res, seed_short).created is True
    az_res = _standard_deal(
        external_execution_id="exec-r4-7-az-res",
        side="buy",
        price=1.5,
        contracts=3,
        position_effect="",
        exec_position_effect=None,
        external_order_id="order-r4-7-az-res",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_500_000,
        occurred_at_utc="2026-09-07T03:08:20Z",
        raw_payload_extra={"total_fee": "1"},
    )
    assert len(allocate_broker_option_execution(repo_res, az_res, apply_changes=True)) == 2
    res_open_row = next(
        ev for ev in repo_res.list_trade_events()
        if ev["event_type"] == "open"
        and (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "exec-r4-7-az-res"
    )
    res_open_child = replace(
        az_res,
        position_effect="open",
        contracts=2,
        raw_payload={
            **az_res.raw_payload,
            "broker_deal_completion": dict(res_open_row["raw_payload"]["broker_deal_completion"]),
        },
    )
    assert record_normalized_trade_event(repo_res, res_open_child).created is False
    assert record_broker_trade_open(repo_res, res_open_child, persist_trade_event_fn=record_normalized_trade_event).result.created is False
    bad_res_child = replace(res_open_child, raw_payload={**res_open_child.raw_payload, "total_fee": "1.01"})
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_normalized_trade_event(repo_res, bad_res_child)
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_broker_trade_open(repo_res, bad_res_child, persist_trade_event_fn=record_normalized_trade_event)


def test_r5_1_atomic_batch_accepts_existing_split_child_replay_and_rejects_first_publish_incomplete(
    tmp_path: Path,
) -> None:
    """R5-1: batch atomic API accepts already-persisted split child replay while rejecting incomplete first publish."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_normalized_trade_event
    from src.application.ledger.option_allocation import allocate_broker_option_execution
    from src.application.ledger.writer import persist_normalized_trade_events_atomically

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    seed_short = _standard_deal(
        external_execution_id="exec-r5-1-seed",
        side="sell",
        price=3.0,
        contracts=1,
        external_order_id="order-r5-1-seed",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_000_000,
        occurred_at_utc="2026-09-07T03:00:00Z",
    )
    assert record_normalized_trade_event(repo, seed_short).created is True
    seed_lot_id = repo.list_position_lots()[0]["record_id"]

    across_zero_deal = _standard_deal(
        external_execution_id="exec-r5-1-az",
        side="buy",
        price=1.5,
        contracts=3,
        position_effect="",
        exec_position_effect=None,
        external_order_id="order-r5-1-az",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_500_000,
        occurred_at_utc="2026-09-07T03:08:20Z",
    )
    incomplete_first = replace(
        across_zero_deal,
        position_effect="open",
        contracts=1,
        raw_payload={
            **across_zero_deal.raw_payload,
            "broker_deal_completion": {
                "source_deal_id": across_zero_deal.deal_id,
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 2,
                "allocated_contracts": 1,
            },
        },
    )
    events_before_split = list(repo.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        persist_normalized_trade_events_atomically(repo, [incomplete_first])
    assert repo.list_trade_events() == events_before_split

    ops = allocate_broker_option_execution(repo, across_zero_deal, apply_changes=True)
    assert len(ops) == 2
    events_after_split = list(repo.list_trade_events())
    split_rows = [
        ev for ev in events_after_split
        if (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "exec-r5-1-az"
    ]
    open_row = next(ev for ev in split_rows if ev["event_type"] == "open")
    close_row = next(ev for ev in split_rows if ev["event_type"] == "close")

    open_child = replace(
        across_zero_deal,
        position_effect="open",
        contracts=2,
        raw_payload={
            **across_zero_deal.raw_payload,
            "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
        },
    )
    close_child = replace(
        across_zero_deal,
        deal_id=f"{across_zero_deal.deal_id}:close:{seed_lot_id}",
        position_effect="close",
        contracts=1,
        raw_payload={
            **across_zero_deal.raw_payload,
            "source_deal_id": across_zero_deal.deal_id,
            "record_id": seed_lot_id,
            "target_lot_id": seed_lot_id,
            "close_target_resolution": dict(close_row["raw_payload"]["close_target_resolution"]),
            "broker_deal_completion": dict(close_row["raw_payload"]["broker_deal_completion"]),
        },
    )

    open_batch_res = persist_normalized_trade_events_atomically(repo, [open_child])
    assert len(open_batch_res) == 1
    assert open_batch_res[0].created is False
    assert open_batch_res[0].event_id == open_row["event_id"]

    close_batch_res = persist_normalized_trade_events_atomically(repo, [close_child])
    assert len(close_batch_res) == 1
    assert close_batch_res[0].created is False
    assert close_batch_res[0].event_id == close_row["event_id"]
    assert repo.list_trade_events() == events_after_split


def test_r5_2_futu_physical_account_field_maps_to_internal_label_and_rejects_real_conflicts(
    tmp_path: Path,
) -> None:
    """R5-2: Futu raw payload with account='123' mapped 123->lx must succeed on write & replay, while real conflicts fail."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    raw_futu = {
        "account": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "deal-r5-2-1",
        "order_id": "order-r5-2-1",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "occurred_at_utc": "2026-09-07T03:00:00Z",
    }
    deal = normalize_trade_deal(raw_futu, futu_account_mapping={"123": "lx"}, allow_opend_refresh=False)
    assert deal.futu_account_id == "123"
    assert deal.internal_account == "lx"
    assert deal.execution_input["errors"] == []

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    first = record_normalized_trade_event(repo, deal)
    assert first.created is True
    assert record_normalized_trade_event(repo, deal).created is False
    assert record_broker_trade_open(repo, deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    repo2 = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger2.sqlite3")
    first_open = record_broker_trade_open(repo2, deal, persist_trade_event_fn=record_normalized_trade_event)
    assert first_open.result.created is True
    assert record_broker_trade_open(repo2, deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False
    assert record_normalized_trade_event(repo2, deal).created is False

    # Genuine conflicts (different physical account or different ledger label) MUST still be rejected.
    bad_variants = [
        replace(deal, raw_payload={**deal.raw_payload, "account": "456"}),
        replace(deal, raw_payload={**deal.raw_payload, "account": "sy"}),
        replace(deal, raw_payload={**deal.raw_payload, "trd_acc_id": "456"}),
        replace(deal, raw_payload={**deal.raw_payload, "internal_account": "sy"}),
        replace(deal, futu_account_id="456"),
    ]
    for bad in bad_variants:
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_normalized_trade_event(repo, bad)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_broker_trade_open(repo, bad, persist_trade_event_fn=record_normalized_trade_event)


def test_r5_3_corrupted_pre_upgrade_stored_rows_conflict_on_replay_while_audited_corrections_pass(
    tmp_path: Path,
) -> None:
    """R5-3: pre-upgrade stored rows whose outer account/physical/time disagree with embedded execution_input must conflict."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer_trade_events import _trade_event_from_normalized_deal

    def _seed_pre_upgrade_row(repo, deal, mutator) -> None:
        base_event = _trade_event_from_normalized_deal(deal).to_dict()
        payload = copy.deepcopy(base_event)
        mutator(payload)
        assert repo.upsert_trade_event(payload) is True

    # Case 1: embedded account_label='lx' stored under outer account='sy'
    repo_acc = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_3_acc.sqlite3")
    deal_acc = _standard_deal(
        external_execution_id="exec-r5-3-acc",
        external_order_id="order-r5-3-acc",
        external_order_namespace="futu.order",
    )
    _seed_pre_upgrade_row(repo_acc, deal_acc, lambda p: p["contract_key"].__setitem__("account", "sy"))
    events_acc_before = list(repo_acc.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
        record_normalized_trade_event(repo_acc, deal_acc)
    with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
        record_broker_trade_open(repo_acc, deal_acc, persist_trade_event_fn=record_normalized_trade_event)
    assert repo_acc.list_trade_events() == events_acc_before

    # Case 2: outer physical account wrong ('999' vs embedded '1001')
    repo_phys = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_3_phys.sqlite3")
    deal_phys = _standard_deal(
        external_execution_id="exec-r5-3-phys",
        external_order_id="order-r5-3-phys",
        external_order_namespace="futu.order",
    )
    _seed_pre_upgrade_row(repo_phys, deal_phys, lambda p: p["raw_payload"].__setitem__("futu_account_id", "999"))
    events_phys_before = list(repo_phys.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
        record_normalized_trade_event(repo_phys, deal_phys)
    with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
        record_broker_trade_open(repo_phys, deal_phys, persist_trade_event_fn=record_normalized_trade_event)
    assert repo_phys.list_trade_events() == events_phys_before

    # Case 3: outer trade time off by 1 day without audited provenance
    repo_time = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_3_time.sqlite3")
    deal_time = _standard_deal(
        external_execution_id="exec-r5-3-time",
        external_order_id="order-r5-3-time",
        external_order_namespace="futu.order",
    )
    shifted_ms = int(deal_time.trade_time_ms) + 86_400_000
    _seed_pre_upgrade_row(repo_time, deal_time, lambda p: p.__setitem__("event_time_ms", shifted_ms))
    events_time_before = list(repo_time.list_trade_events())
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_time, deal_time)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_time, deal_time, persist_trade_event_fn=record_normalized_trade_event)
    assert repo_time.list_trade_events() == events_time_before

    # Case 4: real controlled persist_manual_opend_trade_time_correction MUST still replay cleanly
    import json
    from src.application.ledger.interventions import persist_manual_opend_trade_time_correction

    repo_audited = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_3_audited.sqlite3")
    assert record_normalized_trade_event(repo_audited, deal_time).created is True
    stored_eid = repo_audited.list_trade_events()[0]["event_id"]
    with repo_audited._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (stored_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "order-r5-3-time",
                    "deal_ids": ["exec-r5-3-time"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), stored_eid),
        )
        conn.commit()
    receipt = persist_manual_opend_trade_time_correction(
        repo_audited,
        target_event_id=stored_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="audited_opend_test_correction",
    )
    assert receipt["mode"] == "applied"
    assert record_normalized_trade_event(repo_audited, deal_time).created is False
    assert record_broker_trade_open(repo_audited, deal_time, persist_trade_event_fn=record_normalized_trade_event).result.created is False


def test_r5_4_legitimate_account_rename_returns_authoritative_stored_lot_and_account(
    tmp_path: Path,
) -> None:
    """R5-4: after renaming physical account mapping lx -> renamed, broker open replay receipt returns real stored lx lot."""
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    raw_futu = {
        "futu_account_id": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "first",
        "order_id": "order-r5-4-1",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "occurred_at_utc": "2026-09-07T03:00:00Z",
    }
    first_deal = normalize_trade_deal(raw_futu, futu_account_mapping={"123": "lx"}, allow_opend_refresh=False)
    renamed_deal = normalize_trade_deal(raw_futu, futu_account_mapping={"123": "renamed"}, allow_opend_refresh=False)

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    created_op = record_broker_trade_open(repo, first_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert created_op.result.created is True
    stored_lots = repo.list_position_lots()
    assert len(stored_lots) == 1
    expected_lot_id = stored_lots[0]["record_id"]
    assert expected_lot_id == "lot_futu:lx:123:first"

    replay_op = record_broker_trade_open(repo, renamed_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert replay_op.result.created is False
    assert replay_op.event_id == "futu:lx:123:first"
    assert replay_op.result.event_id == "futu:lx:123:first"
    assert replay_op.result.lot_id == expected_lot_id
    assert replay_op.result.to_dict()["record_id"] == expected_lot_id
    assert replay_op.fields["account"] == "lx"
    assert replay_op.ledger_preflight is not None
    assert replay_op.ledger_preflight.status == "duplicate"
    assert replay_op.ledger_preflight.target_lot_id == expected_lot_id
    assert replay_op.ledger_preflight.contract_key["account"] == "lx"

    # Also verify the order-enrichment duplicate branch returns the stored lx lot & account.
    raw_no_order = {k: v for k, v in raw_futu.items() if k not in {"order_id", "external_order_namespace"}}
    first_no_order = normalize_trade_deal(raw_no_order, futu_account_mapping={"123": "lx"}, allow_opend_refresh=False)
    repo2 = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger2.sqlite3")
    assert record_broker_trade_open(repo2, first_no_order, persist_trade_event_fn=record_normalized_trade_event).result.created is True
    enrich_replay_op = record_broker_trade_open(repo2, renamed_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert enrich_replay_op.result.created is False
    assert enrich_replay_op.event_id == "futu:lx:123:first"
    assert enrich_replay_op.result.lot_id == expected_lot_id
    assert enrich_replay_op.fields["account"] == "lx"
    assert enrich_replay_op.ledger_preflight is not None
    assert enrich_replay_op.ledger_preflight.status == "duplicate"
    assert enrich_replay_op.ledger_preflight.target_lot_id == expected_lot_id
    assert enrich_replay_op.ledger_preflight.contract_key["account"] == "lx"


def test_r5_5_out_of_order_and_late_adjust_events_checked_in_projection_event_time_order(
    tmp_path: Path,
) -> None:
    """R5-5: out-of-order batch and late-arriving single adjusts are verified via authoritative event-time projection."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_normalized_trade_event
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )

    def _adjust_deal(*, deal_id: str, lot_id: str, trade_time_ms: int, patch: dict, strike: float = 95.0) -> NormalizedTradeDeal:
        return _deal(
            deal_id=deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=strike,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=trade_time_ms,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )

    # Counterexample A: atomic batch submitted in arrival order T3(sell_put), T2(clear), T4(group G)
    # Formal event-time order is T1(open) -> T2(clear) -> T3(sell_put) -> T4(group G) => retired sell_put+G!
    repo_batch = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_5_batch.sqlite3")
    open_deal = _deal(
        deal_id="deal-r5-5-open-a",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_788_750_000_000,
    )
    assert record_normalized_trade_event(repo_batch, open_deal).created is True
    lot_a = repo_batch.list_position_lots()[0]["record_id"]
    before_batch = list(repo_batch.list_trade_events())

    t3_sell_put = _adjust_deal(deal_id="adj-t3", lot_id=lot_a, trade_time_ms=1_788_750_300_000, patch={"leg_role": "sell_put"})
    t2_clear = _adjust_deal(deal_id="adj-t2", lot_id=lot_a, trade_time_ms=1_788_750_200_000, patch={"leg_role": None})
    t4_group = _adjust_deal(deal_id="adj-t4", lot_id=lot_a, trade_time_ms=1_788_750_400_000, patch={"strategy_group_id": "G"})

    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo_batch, [t3_sell_put, t2_clear, t4_group])
    assert repo_batch.list_trade_events() == before_batch

    # Counterexample B: T3(sell_put) already stored, then single late T2(short_put + group G) arrives
    # Formal event-time order is T1(open) -> T2(short_put+G) -> T3(sell_put) => retired sell_put+G!
    repo_late = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_5_late.sqlite3")
    assert record_normalized_trade_event(repo_late, open_deal).created is True
    lot_b = repo_late.list_position_lots()[0]["record_id"]
    assert record_normalized_trade_event(
        repo_late,
        _adjust_deal(deal_id="adj-late-t3", lot_id=lot_b, trade_time_ms=1_788_750_300_000, patch={"leg_role": "sell_put"}),
    ).created is True
    before_late = list(repo_late.list_trade_events())

    late_t2 = _adjust_deal(
        deal_id="adj-late-t2",
        lot_id=lot_b,
        trade_time_ms=1_788_750_200_000,
        patch={"leg_role": "short_put", "strategy_group_id": "G"},
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_normalized_trade_event(repo_late, late_t2)
    assert repo_late.list_trade_events() == before_late

    # Historical combo lot pure economic adjust and explicit clear MUST still succeed.
    repo_hist = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r5_5_hist.sqlite3")
    key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo_hist,
        TradeEvent(
            event_id="hist-combo-open",
            event_type="open",
            event_time_ms=1_788_750_000_000,
            contract_key=key,
            contracts=1,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={"side": "sell", "strategy": "combo_yield", "leg_role": "sell_put", "strategy_group_id": "G-HIST"},
        ),
    )
    hist_lot = repo_hist.list_position_lots()[0]["record_id"]
    assert record_normalized_trade_event(
        repo_hist,
        _adjust_deal(deal_id="adj-hist-econ", lot_id=hist_lot, trade_time_ms=1_788_750_100_000, patch={"strike": 90.0}),
    ).created is True
    assert record_normalized_trade_event(
        repo_hist,
        _adjust_deal(
            deal_id="adj-hist-clear",
            lot_id=hist_lot,
            trade_time_ms=1_788_750_200_000,
            strike=90.0,
            patch={"strategy": None, "leg_role": None, "strategy_group_id": None},
        ),
    ).created is True


def test_r5_6_late_order_enrichment_preserves_original_missing_fee_replay_and_rejects_mutation(
    tmp_path: Path,
) -> None:
    """R5-6: orderless missing-fee deal enriched with late order_id replays idempotently (with or without order_id), rejects mutated fee."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer_trade_events import reconcile_normalized_execution_order_identity

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    original_no_order = _standard_deal(
        external_execution_id="exec-r5-6-1",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={
            "fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"},
        },
    )
    assert record_broker_trade_open(repo, original_no_order, persist_trade_event_fn=record_normalized_trade_event).result.created is True
    stored_initial = repo.list_trade_events()[0]
    assert stored_initial["raw_payload"]["fee_provenance"]["basis"] == "missing"
    assert stored_initial["raw_payload"]["fee_provenance"]["reason"] == "actual_fee_evidence_not_admitted"

    # Late order identity enrichment succeeds.
    late_order_only = _standard_deal(
        external_execution_id="exec-r5-6-1",
        price=2.5,
        contracts=1,
        external_order_id="order-r5-6-late",
        external_order_namespace="futu.order",
    )
    enriched_rows = reconcile_normalized_execution_order_identity(repo, late_order_only)
    assert len(enriched_rows) == 1
    assert enriched_rows[0]["raw_payload"]["order_id"] == "order-r5-6-late"
    events_after_enrich = list(repo.list_trade_events())
    assert events_after_enrich[0]["raw_payload"]["fee_provenance"]["basis"] == "missing"

    # Replaying the original orderless deal (fee=2) MUST succeed idempotently on both facades.
    assert record_normalized_trade_event(repo, original_no_order).created is False
    assert record_broker_trade_open(repo, original_no_order, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Replaying with the enriched order_id + same explicit actual fee=2 MUST also succeed idempotently.
    enriched_with_same_fee = _standard_deal(
        external_execution_id="exec-r5-6-1",
        price=2.5,
        contracts=1,
        external_order_id="order-r5-6-late",
        external_order_namespace="futu.order",
        raw_payload_extra={
            "fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"},
        },
    )
    assert record_normalized_trade_event(repo, enriched_with_same_fee).created is False
    assert record_broker_trade_open(repo, enriched_with_same_fee, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Mutating fee (2 -> 9) with OR without order_id MUST still be rejected on both facades.
    for order_kwargs in (
        {"external_order_id": None, "external_order_namespace": None},
        {"external_order_id": "order-r5-6-late", "external_order_namespace": "futu.order"},
    ):
        mutated = _standard_deal(
            external_execution_id="exec-r5-6-1",
            price=2.5,
            contracts=1,
            **order_kwargs,
            raw_payload_extra={
                "fee_provenance": {"basis": "actual", "amount": "9", "source": "futu_deal_fee"},
            },
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo, mutated)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo, mutated, persist_trade_event_fn=record_normalized_trade_event)

    assert repo.list_trade_events() == events_after_enrich


def test_r5_7_pre_upgrade_missing_fee_without_candidate_diagnostics_rejects_explicit_fee_replay(
    tmp_path: Path,
) -> None:
    """R5-7: pre-upgrade missing-fee row lacking candidate_diagnostics allows omitted-fee retry, rejects explicit fees 2 or 9."""
    import json
    import sqlite3
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    no_order_fee2 = _standard_deal(
        external_execution_id="exec-r5-7-legacy",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={
            "fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"},
        },
    )
    assert record_normalized_trade_event(repo, no_order_fee2).created is True

    # Simulate pre-upgrade writer row: strip candidate_diagnostics so stored missing row has no verifiable amount.
    with repo._connect() as conn:
        row = conn.execute("SELECT event_id, event_json FROM trade_events").fetchone()
        assert row is not None
        eid, raw_json = row["event_id"], row["event_json"]
        payload = json.loads(raw_json)
        payload["raw_payload"]["fee_provenance"].pop("candidate_diagnostics", None)
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), eid),
        )
        conn.commit()

    events_before = list(repo.list_trade_events())
    assert "candidate_diagnostics" not in events_before[0]["raw_payload"]["fee_provenance"]

    # Pure duplicate (no explicit fee facts) MUST still succeed idempotently on both facades.
    omitted_fee = _standard_deal(
        external_execution_id="exec-r5-7-legacy",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
    )
    assert record_normalized_trade_event(repo, omitted_fee).created is False
    assert record_broker_trade_open(repo, omitted_fee, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Replaying explicit actual fee 2 or 9 MUST fail on both public facades because stored row cannot verify it.
    for explicit_extra in (
        {"fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"}},
        {"fee_provenance": {"basis": "actual", "amount": "9", "source": "futu_deal_fee"}},
        {"total_fee": "2"},
        {"total_fee": "9"},
    ):
        retry = _standard_deal(
            external_execution_id="exec-r5-7-legacy",
            price=2.5,
            contracts=1,
            external_order_id=None,
            external_order_namespace=None,
            raw_payload_extra=explicit_extra,
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo, retry)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo, retry, persist_trade_event_fn=record_normalized_trade_event)

    assert repo.list_trade_events() == events_before


def test_r5_p3_batch_manual_adjust_reuses_single_strategy_projection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """P3: batch manual adjustment computes lot strategy projection at most once for strategy batches and zero times for pure economic batches."""
    from src.application.ledger import manual_trades as ledger_manual_trades
    from src.application.ledger import writer_common as ledger_writer_common

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    for idx, sym in enumerate(("NVDA", "AAPL", "MSFT"), start=1):
        ledger_manual_trades.persist_manual_open_event(
            repo,
            broker="富途",
            account="lx",
            symbol=sym,
            option_type="put",
            side="short",
            contracts=1,
            currency="USD",
            strike=100.0 + idx,
            multiplier=100,
            expiration_ymd="2026-09-18",
            premium_per_share=2.0,
            opened_at_ms=1_788_750_000_000 + idx * 1000,
        )
    lots = repo.list_position_lots()
    assert len(lots) == 3

    calls = 0
    original_fn = ledger_writer_common.lot_strategy_metadata_from_trade_events

    def _counting_projection(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_fn(*args, **kwargs)

    monkeypatch.setattr(ledger_writer_common, "lot_strategy_metadata_from_trade_events", _counting_projection)
    monkeypatch.setattr(ledger_manual_trades, "lot_strategy_metadata_from_trade_events", _counting_projection, raising=False)

    # Pure economic batch should NOT invoke strategy projection at all.
    ledger_manual_trades.persist_manual_adjust_events(
        repo,
        [
            {"record_id": lot["record_id"], "fields": dict(lot["fields"]), "premium_per_share": 2.5}
            for lot in lots
        ],
    )
    assert calls == 0

    # Strategy-touching batch across 3 lots should invoke strategy projection at most once.
    lots_after = repo.list_position_lots()
    ledger_manual_trades.persist_manual_adjust_events(
        repo,
        [
            {"record_id": lot["record_id"], "fields": dict(lot["fields"]), "strategy": "short_put"}
            for lot in lots_after
        ],
    )
    assert calls == 1


def test_r6_1_legacy_incomplete_split_without_execution_id_rejected_on_single_and_batch_replay(
    tmp_path: Path,
) -> None:
    """R6-1: legacy stored 1/3 single leg without execution_id must be rejected on both single and batch replay; complete legacy split still passes."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
        persist_trade_event_objects_atomically,
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_1_incomplete.sqlite3")
    legacy_deal = _deal(
        deal_id="legacy-split-1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_788_750_000_000,
        raw_payload={
            "source_deal_id": "legacy-split-1",
            "broker_deal_completion": {
                "source_deal_id": "legacy-split-1",
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 1,
                "allocated_contracts": 1,
            },
        },
    )
    key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )
    legacy_event = TradeEvent(
        event_id="futu:lx:1001:legacy-split-1",
        event_type="open",
        event_time_ms=1_788_750_000_000,
        contract_key=key,
        contracts=1,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        raw_payload={
            "source_type": "broker_trade_event",
            "source": "api",
            "source_deal_id": "legacy-split-1",
            "futu_account_id": "1001",
            "external_event_key": "futu:lx:1001:legacy-split-1",
            "side": "sell",
            "broker_deal_completion": {
                "source_deal_id": "legacy-split-1",
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 1,
                "allocated_contracts": 1,
            },
        },
    )
    # Simulate v4.6.83 writer having persisted only the 1/3 leg without execution_input.
    assert repo.upsert_trade_event(legacy_event.to_dict()) is True
    stored_before = list(repo.list_trade_events())

    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        persist_trade_event_object(repo, legacy_event)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        persist_trade_event_objects_atomically(repo, [legacy_event])
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_normalized_trade_event(repo, legacy_deal)
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        persist_normalized_trade_events_atomically(repo, [legacy_deal])
    with pytest.raises(ValueError, match="trade_execution_split_incomplete"):
        record_broker_trade_open(repo, legacy_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == stored_before

    # Complete legacy 2-leg split (close 1 + open 2 = 3 contracts, no execution_input) MUST still replay cleanly.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_1_complete.sqlite3")
    seed_open = _deal(
        deal_id="legacy-seed-open",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_788_740_000_000,
    )
    assert record_normalized_trade_event(repo_ok, seed_open).created is True
    seed_lot_id = repo_ok.list_position_lots()[0]["record_id"]

    leg_close = TradeEvent(
        event_id=f"futu:lx:1001:legacy-complete-1:target:{seed_lot_id}",
        event_type="close",
        event_time_ms=1_788_750_000_000,
        contract_key=key,
        contracts=1,
        price=2.0,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=seed_lot_id,
        raw_payload={
            "source_type": "broker_trade_event",
            "source": "api",
            "source_deal_id": "legacy-complete-1",
            "futu_account_id": "1001",
            "side": "buy",
            "record_id": seed_lot_id,
            "target_lot_id": seed_lot_id,
            "broker_deal_completion": {
                "source_deal_id": "legacy-complete-1",
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 1,
                "allocated_contracts": 1,
            },
        },
    )
    leg_open = TradeEvent(
        event_id="futu:lx:1001:legacy-complete-1",
        event_type="open",
        event_time_ms=1_788_750_000_000,
        contract_key=key,
        contracts=2,
        price=2.0,
        currency="USD",
        multiplier=100,
        source="opend_push",
        raw_payload={
            "source_type": "broker_trade_event",
            "source": "api",
            "source_deal_id": "legacy-complete-1",
            "futu_account_id": "1001",
            "side": "buy",
            "broker_deal_completion": {
                "source_deal_id": "legacy-complete-1",
                "expected_contracts": 3,
                "split_count": 2,
                "split_index": 2,
                "allocated_contracts": 2,
            },
        },
    )
    first_batch = persist_trade_event_objects_atomically(repo_ok, [leg_close, leg_open])
    assert all(res.created for res in first_batch)
    # Full-group and single-child replay of complete legacy split succeed with created=False.
    replay_batch = persist_trade_event_objects_atomically(repo_ok, [leg_close, leg_open])
    assert all(res.created is False for res in replay_batch)
    assert persist_trade_event_object(repo_ok, leg_open).created is False
    assert persist_trade_event_objects_atomically(repo_ok, [leg_open])[0].created is False


def test_r6_2_real_futu_account_alias_cross_zero_allocation_and_replay_succeed(
    tmp_path: Path,
) -> None:
    """R6-2: real Futu payload using account='123' (no acc_id) mapped to lx crosses zero (close 1 + open 2) and replays cleanly."""
    import pytest

    from src.application.ledger.api import (
        allocate_broker_option_execution,
        record_broker_trade_open,
        record_normalized_trade_event,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"123": "lx"}
    open_raw = {
        "account": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r6-2-open-1",
        "order_id": "ord-r6-2-open-1",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "create_time": "2026-09-07 10:00:00",
    }
    cross_zero_raw = {
        "account": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r6-2-cross-3",
        "order_id": "ord-r6-2-cross-3",
        "code": "US.NVDA260918P95000",
        "trd_side": "BUY",
        "qty": 3,
        "price": 2.0,
        "multiplier": 100,
        "create_time": "2026-09-07 11:00:00",
    }
    open_deal = normalize_trade_deal(open_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    cross_deal = normalize_trade_deal(cross_zero_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert not open_deal.execution_input.get("errors")
    assert not cross_deal.execution_input.get("errors")

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_2.sqlite3")
    assert record_broker_trade_open(
        repo,
        open_deal,
        persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is True

    ops = allocate_broker_option_execution(repo, cross_deal, apply_changes=True)
    assert len(ops) == 2
    assert [op.action for op in ops] == ["buy_close", "buy_open"]
    assert [op.details["contracts"] for op in ops] == [1, 2]
    assert all(op.result.created is True for op in ops)

    # Real intake preview & confirm replay of the cross-zero deal must both succeed cleanly.
    preview_res = resolve_trade_deal(cross_deal, repo=repo, state=None, apply_changes=False)
    assert preview_res.status == "skipped"
    assert preview_res.reason == "ledger_recorded"
    assert preview_res.action == "open_close"

    confirm_res = resolve_trade_deal(cross_deal, repo=repo, state=None, apply_changes=True)
    assert confirm_res.status == "skipped"
    assert confirm_res.reason == "ledger_recorded"
    assert confirm_res.action == "open_close"

    # Real cross-physical-account contradiction MUST still be rejected.
    conflict_raw = {**cross_zero_raw, "deal_id": "r6-2-bad", "account": "456", "futu_account_id": "123"}
    conflict_deal = normalize_trade_deal(conflict_raw, futu_account_mapping={"123": "lx", "456": "sy"}, allow_opend_refresh=False)
    with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
        record_normalized_trade_event(repo, conflict_deal)


def test_r6_3_real_intake_preview_and_confirm_enforce_ledger_replay_verification(
    tmp_path: Path,
) -> None:
    """R6-3: real intake preview and confirm must reject outer-time drift and fee mutation instead of short-circuiting to ledger_recorded, while keeping preview read-only."""
    import json

    from src.application.ledger.api import record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"123": "lx"}
    # Case 1: orderless standard deal whose stored row has outer event_time_ms shifted +1 day without audited provenance.
    repo_time = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_3_time.sqlite3")
    raw_no_order = {
        "futu_account_id": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "deal_id": "r6-3-time-deal",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "create_time": "2026-09-07 10:00:00",
    }
    deal_no_order = normalize_trade_deal(raw_no_order, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert record_normalized_trade_event(repo_time, deal_no_order).created is True

    with repo_time._connect() as conn:
        row = conn.execute("SELECT event_id, event_json, trade_time_ms FROM trade_events").fetchone()
        shifted = int(row["trade_time_ms"]) + 86_400_000
        payload = json.loads(str(row["event_json"]))
        payload["event_time_ms"] = shifted
        conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
        conn.execute(
            "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
            (shifted, json.dumps(payload, ensure_ascii=False, sort_keys=True), row["event_id"]),
        )
        conn.commit()
    events_time_before = list(repo_time.list_trade_events())

    preview_time = resolve_trade_deal(deal_no_order, repo=repo_time, state=None, apply_changes=False)
    assert preview_time.status == "unresolved"
    assert preview_time.reason == "trade_execution_economic_conflict"
    assert repo_time.list_trade_events() == events_time_before

    confirm_time = resolve_trade_deal(deal_no_order, repo=repo_time, state=None, apply_changes=True)
    assert confirm_time.status == "unresolved"
    assert confirm_time.reason == "trade_execution_economic_conflict"
    assert repo_time.list_trade_events() == events_time_before

    # Case 2: normal standard deal with order_id and actual fee 2 -> raw total_fee mutated to 9.
    repo_fee = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_3_fee.sqlite3")
    raw_fee_2 = {
        "futu_account_id": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r6-3-fee-deal",
        "order_id": "ord-r6-3-fee",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "total_fee": "2",
        "create_time": "2026-09-07 10:00:00",
    }
    deal_fee_2 = normalize_trade_deal(raw_fee_2, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert record_normalized_trade_event(repo_fee, deal_fee_2).created is True
    events_fee_before = list(repo_fee.list_trade_events())
    assert float(events_fee_before[0]["fees"]) == 2.0

    deal_fee_9 = normalize_trade_deal(
        {**raw_fee_2, "total_fee": "9"},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    preview_fee = resolve_trade_deal(deal_fee_9, repo=repo_fee, state=None, apply_changes=False)
    assert preview_fee.status == "unresolved"
    assert "fee evidence conflict" in str(preview_fee.reason)
    assert repo_fee.list_trade_events() == events_fee_before

    confirm_fee = resolve_trade_deal(deal_fee_9, repo=repo_fee, state=None, apply_changes=True)
    assert confirm_fee.status == "unresolved"
    assert "fee evidence conflict" in str(confirm_fee.reason)
    assert repo_fee.list_trade_events() == events_fee_before

    # Exact retry with total_fee=2 still returns skipped/ledger_recorded in both preview and confirm.
    assert resolve_trade_deal(deal_fee_2, repo=repo_fee, state=None, apply_changes=False).status == "skipped"
    assert resolve_trade_deal(deal_fee_2, repo=repo_fee, state=None, apply_changes=True).status == "skipped"

    # Case 3: late order enrichment stays zero-write in preview and applies CAS enrichment only in confirm.
    repo_late = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_3_late.sqlite3")
    assert record_normalized_trade_event(repo_late, deal_no_order).created is True
    assert not repo_late.list_trade_events()[0]["raw_payload"].get("order_id")

    deal_with_order = normalize_trade_deal(
        {**raw_no_order, "order_id": "ord-r6-3-late", "external_order_namespace": "futu.order"},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    preview_late = resolve_trade_deal(deal_with_order, repo=repo_late, state=None, apply_changes=False)
    assert preview_late.status == "skipped"
    assert preview_late.reason == "ledger_recorded"
    # Preview MUST NOT mutate stored order_id.
    assert not repo_late.list_trade_events()[0]["raw_payload"].get("order_id")

    confirm_late = resolve_trade_deal(deal_with_order, repo=repo_late, state=None, apply_changes=True)
    assert confirm_late.status == "skipped"
    assert confirm_late.reason == "ledger_recorded"
    assert repo_late.list_trade_events()[0]["raw_payload"].get("order_id") == "ord-r6-3-late"


def test_r6_4_forged_incomplete_trade_time_correction_provenance_rejected_while_controlled_repair_passes(
    tmp_path: Path,
) -> None:
    """R6-4: forged/incomplete trade_time_correction_provenance with only before/after must be rejected on both facades; real controlled repair passes."""
    import copy
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import persist_manual_opend_trade_time_correction
    from src.application.ledger.writer_trade_events import _trade_event_from_normalized_deal

    deal = _standard_deal(
        external_execution_id="exec-r6-4-1",
        external_order_id="order-r6-4-1",
        external_order_namespace="futu.order",
    )
    shifted_ms = int(deal.trade_time_ms) + 86_400_000

    # Forged dict with only before/after (and optional reason) without schema/provider/order evidence.
    repo_forged = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_4_forged.sqlite3")
    forged_row = copy.deepcopy(_trade_event_from_normalized_deal(deal).to_dict())
    forged_row["event_time_ms"] = shifted_ms
    forged_row["raw_payload"]["trade_time_correction_provenance"] = {
        "before_trade_time_ms": int(deal.trade_time_ms),
        "after_trade_time_ms": shifted_ms,
    }
    assert repo_forged.upsert_trade_event(forged_row) is True
    events_before = list(repo_forged.list_trade_events())

    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_forged, deal)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_forged, deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo_forged.list_trade_events() == events_before

    # Real controlled repair via persist_manual_opend_trade_time_correction replays idempotently on both facades.
    repo_real = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_4_real.sqlite3")
    assert record_normalized_trade_event(repo_real, deal).created is True
    stored_eid = repo_real.list_trade_events()[0]["event_id"]
    with repo_real._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (stored_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "order-r6-4-1",
                    "deal_ids": ["exec-r6-4-1"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), stored_eid),
        )
        conn.commit()
    receipt = persist_manual_opend_trade_time_correction(
        repo_real,
        target_event_id=stored_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="controlled_opend_time_repair",
    )
    assert receipt["mode"] == "applied"
    assert record_normalized_trade_event(repo_real, deal).created is False
    assert record_broker_trade_open(repo_real, deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False


def test_r6_5_atomic_batch_intermediate_timepoint_forming_retired_combo_rejected(
    tmp_path: Path,
) -> None:
    """R6-5: atomic batch T1(sell_put) + T2(group G) + T3(clear group) forms retired combo at intermediate T2 and must be rejected with zero writes."""
    import pytest

    from src.application.ledger.api import record_normalized_trade_event
    from src.application.ledger.writer import persist_normalized_trade_events_atomically

    def _adjust_deal(*, deal_id: str, lot_id: str, trade_time_ms: int, patch: dict) -> NormalizedTradeDeal:
        return _deal(
            deal_id=deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=trade_time_ms,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_5.sqlite3")
    open_deal = _deal(
        deal_id="deal-r6-5-open",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=1_788_750_000_000,
    )
    assert record_normalized_trade_event(repo, open_deal).created is True
    lot_id = repo.list_position_lots()[0]["record_id"]
    before_events = list(repo.list_trade_events())

    t1 = _adjust_deal(deal_id="r6-5-t1", lot_id=lot_id, trade_time_ms=1_788_750_100_000, patch={"leg_role": "sell_put"})
    t2 = _adjust_deal(deal_id="r6-5-t2", lot_id=lot_id, trade_time_ms=1_788_750_200_000, patch={"strategy_group_id": "G"})
    t3 = _adjust_deal(deal_id="r6-5-t3", lot_id=lot_id, trade_time_ms=1_788_750_300_000, patch={"strategy_group_id": None})

    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo, [t1, t2, t3])
    assert repo.list_trade_events() == before_events


def test_r6_6_existing_historical_combo_leg_forbids_rebinding_group_or_role_across_all_paths(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """R6-6: historical combo leg forbids rebinding G-OLD -> G-NEW or mutating leg_role/strategy/yield_enhancement_mode across preview, single, batch, CLI, and normalized adjust; pure economic adjust & explicit clear still pass."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )
    import src.interfaces.cli.option_positions as cli_mod

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_6.sqlite3")
    key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="hist-combo-r6-6",
            event_type="open",
            event_time_ms=1_788_750_000_000,
            contract_key=key,
            contracts=1,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "G-OLD",
            },
        ),
    )
    lot = repo.list_position_lots()[0]
    lot_id = lot["record_id"]
    fields = dict(lot["fields"])
    events_before = list(repo.list_trade_events())

    # 1. Rebinding G-OLD -> G-NEW, leg_role, strategy, or yield_enhancement_mode MUST fail in preview, single, and batch.
    for kwargs in (
        {"strategy_group_id": "G-NEW"},
        {"leg_role": "short_put"},
        {"strategy": "csp"},
        {"strategy_snapshot": {"yield_enhancement_mode": "income_upside_enhancement"}},
    ):
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo,
                lot_id=lot_id,
                contracts=None,
                strike=None,
                expiration_ymd=None,
                premium_per_share=None,
                opened_at_ms=None,
                **kwargs,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(repo, lot_id=lot_id, fields=fields, **kwargs)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjustments(repo, [{"record_id": lot_id, "fields": fields, **kwargs}])

    # 2. CLI adjust-lot attempting G-OLD -> G-NEW MUST fail with zero writes.
    monkeypatch.setattr(cli_mod, "resolve_option_positions_repo", lambda **_: (tmp_path / "data.json", repo))
    with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
        cli_mod.main(["adjust-lot", "--record-id", lot_id, "--strategy-group-id", "G-NEW", "--dry-run"])
    with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
        cli_mod.main(["adjust-lot", "--record-id", lot_id, "--strategy-group-id", "G-NEW"])

    # 3. Normalized adjust (single & batch) attempting G-OLD -> G-NEW or leg_role rebind MUST fail with zero writes.
    for idx, patch in enumerate(
        (
            {"strategy_group_id": "G-NEW"},
            {"leg_role": "short_put"},
            {"strategy": "csp"},
        ),
        start=1,
    ):
        norm_adj = _deal(
            deal_id=f"norm-rebind-{idx}",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=1_788_750_100_000 + idx * 1000,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, norm_adj)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [norm_adj])

    assert repo.list_trade_events() == events_before

    # 4. Pure economic adjust, same-relation replay, and explicit clearing MUST still succeed.
    same_rel_res = record_manual_position_adjust(repo, lot_id=lot_id, fields=fields, strategy_group_id="G-OLD")
    assert same_rel_res.result.created is True
    updated_fields = dict(repo.list_position_lots()[0]["fields"])
    econ_res = record_manual_position_adjust(repo, lot_id=lot_id, fields=updated_fields, strike=90.0)
    assert econ_res.result.created is True
    updated_fields = dict(repo.list_position_lots()[0]["fields"])
    # Replacing multiple non-empty fields on a historical combo lot is also forbidden (R7-5).
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_manual_position_adjust(
            repo,
            lot_id=lot_id,
            fields=updated_fields,
            strategy="csp",
            leg_role="short_put",
        )
    next_ts = max(int(row["event_time_ms"]) for row in repo.list_trade_events()) + 1000
    clear_norm = _deal(
        deal_id="norm-clear-r6-6",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=1,
        price=2.5,
        strike=90.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=next_ts,
        raw_payload={
            "target_lot_id": lot_id,
            "record_id": lot_id,
            "patch": {"strategy": None, "leg_role": None, "strategy_group_id": None},
        },
    )
    assert record_normalized_trade_event(repo, clear_norm).created is True


def test_r6_7_missing_fee_provenance_with_extra_raw_fee_does_not_short_circuit(
    tmp_path: Path,
) -> None:
    """R6-7: replaying stored missing fee_provenance alongside extra raw total_fee=9 must fail on both facades (legacy without diagnostics and new with diagnostics=2.0), while pure repeat passes."""
    import copy
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event

    # Case A: pre-upgrade missing row without candidate_diagnostics
    repo_old = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_7_old.sqlite3")
    initial_old = _standard_deal(
        external_execution_id="exec-r6-7-old",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"fee_provenance": {"basis": "actual", "amount": "2", "source": "futu_deal_fee"}},
    )
    assert record_normalized_trade_event(repo_old, initial_old).created is True
    with repo_old._connect() as conn:
        row = conn.execute("SELECT event_id, event_json FROM trade_events").fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["fee_provenance"].pop("candidate_diagnostics", None)
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), row["event_id"]),
        )
        conn.commit()
    stored_old_prov = copy.deepcopy(repo_old.list_trade_events()[0]["raw_payload"]["fee_provenance"])
    assert "candidate_diagnostics" not in stored_old_prov

    # Pure duplicate with identical missing dict (no extra raw fee) passes.
    pure_old = _standard_deal(
        external_execution_id="exec-r6-7-old",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"fee_provenance": copy.deepcopy(stored_old_prov)},
    )
    assert record_normalized_trade_event(repo_old, pure_old).created is False
    assert record_broker_trade_open(repo_old, pure_old, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Identical missing dict + extra raw fee (total_fee=9, component commission=9, nested deal.total_fee=9) MUST fail.
    for extra in (
        {"fee_provenance": copy.deepcopy(stored_old_prov), "total_fee": "9"},
        {"fee_provenance": copy.deepcopy(stored_old_prov), "commission": "9"},
        {"fee_provenance": copy.deepcopy(stored_old_prov), "deal": {"total_fee": "9"}},
    ):
        mixed_old = _standard_deal(
            external_execution_id="exec-r6-7-old",
            price=2.5,
            contracts=1,
            external_order_id=None,
            external_order_namespace=None,
            raw_payload_extra=extra,
        )
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_normalized_trade_event(repo_old, mixed_old)
        with pytest.raises(ValueError, match="fee evidence conflict"):
            record_broker_trade_open(repo_old, mixed_old, persist_trade_event_fn=record_normalized_trade_event)

    # Case B: new missing row WITH candidate_diagnostics (2.00) + identical missing dict + total_fee=9 MUST fail; total_fee=2 passes.
    repo_new = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r6_7_new.sqlite3")
    initial_new = _standard_deal(
        external_execution_id="exec-r6-7-new",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"total_fee": "2"},
    )
    assert record_normalized_trade_event(repo_new, initial_new).created is True
    stored_new_prov = copy.deepcopy(repo_new.list_trade_events()[0]["raw_payload"]["fee_provenance"])
    assert stored_new_prov.get("candidate_diagnostics")

    mixed_new_conflict = _standard_deal(
        external_execution_id="exec-r6-7-new",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"fee_provenance": copy.deepcopy(stored_new_prov), "total_fee": "9"},
    )
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_normalized_trade_event(repo_new, mixed_new_conflict)
    with pytest.raises(ValueError, match="fee evidence conflict"):
        record_broker_trade_open(repo_new, mixed_new_conflict, persist_trade_event_fn=record_normalized_trade_event)

    mixed_new_same = _standard_deal(
        external_execution_id="exec-r6-7-new",
        price=2.5,
        contracts=1,
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"fee_provenance": copy.deepcopy(stored_new_prov), "total_fee": "2"},
    )
    assert record_normalized_trade_event(repo_new, mixed_new_same).created is False
    assert record_broker_trade_open(repo_new, mixed_new_same, persist_trade_event_fn=record_normalized_trade_event).result.created is False


def test_r7_1_execution_event_set_is_complete_rejects_physical_account_conflict_and_quality_flags_it(
    tmp_path: Path,
) -> None:
    """R7-1: physical account conflict (futu_account_id=123 + acc_id=999) in stored cross-zero rows must fail completeness and be flagged by ledger quality checks; legal account=123 cross-zero still passes."""
    import copy
    import json

    from src.application.ledger.api import (
        allocate_broker_option_execution,
        execution_event_set_is_complete,
        record_broker_trade_open,
        record_normalized_trade_event,
    )
    from src.application.quality.ledger_checks import build_ledger_datasets
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"123": "lx"}
    open_raw = {
        "account": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r7-1-open-1",
        "order_id": "ord-r7-1-open-1",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "create_time": "2026-09-07 10:00:00",
    }
    cross_zero_raw = {
        "account": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r7-1-cross-3",
        "order_id": "ord-r7-1-cross-3",
        "code": "US.NVDA260918P95000",
        "trd_side": "BUY",
        "qty": 3,
        "price": 2.0,
        "multiplier": 100,
        "create_time": "2026-09-07 11:00:00",
    }
    open_deal = normalize_trade_deal(open_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    cross_deal = normalize_trade_deal(cross_zero_raw, futu_account_mapping=mapping, allow_opend_refresh=False)

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_1.sqlite3")
    assert record_broker_trade_open(
        repo, open_deal, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is True
    assert len(allocate_broker_option_execution(repo, cross_deal, apply_changes=True)) == 2

    split_rows = [
        ev
        for ev in repo.list_trade_events()
        if (ev.get("raw_payload") or {}).get("execution_input", {}).get("external_execution_id") == "r7-1-cross-3"
    ]
    assert len(split_rows) == 2
    # Legal account=123 cross-zero split passes completeness and quality check.
    assert execution_event_set_is_complete(split_rows) is True
    clean_datasets = build_ledger_datasets(
        repo=repo, accounts=["lx"], market="us", observed_at_utc="2026-09-07T16:00:00Z",
    )
    clean_led002 = next(c for c in clean_datasets[0]["checks"] if c["check_id"] == "OM-LED-002")
    assert clean_led002["status"] == "pass"

    # Inject conflicting physical account acc_id=999 alongside futu_account_id=123 (with raw account omitted).
    conflicted_rows = copy.deepcopy(split_rows)
    conflicted_rows[0]["raw_payload"].pop("account", None)
    conflicted_rows[0]["raw_payload"]["futu_account_id"] = "123"
    conflicted_rows[0]["raw_payload"]["acc_id"] = "999"
    assert execution_event_set_is_complete(conflicted_rows) is False

    # Cross-row physical conflict (leg 0 has 123, leg 1 adds external_account_id=999) also fails.
    cross_leg_conflict = copy.deepcopy(split_rows)
    cross_leg_conflict[1]["raw_payload"]["external_account_id"] = "999"
    assert execution_event_set_is_complete(cross_leg_conflict) is False

    # Persist the conflicted leg into SQLite and confirm ledger quality check OM-LED-002 detects the conflict.
    target_eid = conflicted_rows[0]["event_id"]
    with repo._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (target_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"].pop("account", None)
        payload["raw_payload"]["futu_account_id"] = "123"
        payload["raw_payload"]["acc_id"] = "999"
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), target_eid),
        )
        conn.commit()
    dirty_datasets = build_ledger_datasets(
        repo=repo, accounts=["lx"], market="us", observed_at_utc="2026-09-07T16:00:00Z",
    )
    dirty_led002 = next(c for c in dirty_datasets[0]["checks"] if c["check_id"] == "OM-LED-002")
    assert dirty_led002["status"] == "fail"
    assert dirty_led002["reason_code"] == "LEDGER_CONFLICT_DETECTED"


def test_r7_2_auto_intake_receipt_readback_and_inbox_reconcile_reject_fee_and_time_conflicts(
    tmp_path: Path,
) -> None:
    """R7-2: auto_intake receipt readback and inbox reconciliation must reuse verify_normalized_execution_replay and block fee/time conflicts instead of marking applied/recorded."""
    import json
    from types import SimpleNamespace

    from src.application.ledger.api import record_normalized_trade_event
    from src.application.trades import auto_intake
    from src.application.trades.deal_identity import broker_deal_key
    from src.application.trades.inbox import enqueue_trade_payload, read_trade_payload
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.state import load_trade_intake_state, write_trade_intake_state

    resolve_execution_inbox_path = auto_intake.resolve_execution_inbox_path

    mapping = {"123": "lx"}

    # --- Case 1: actual fee=2 stored, replayed with raw total_fee=9 ---
    repo_fee = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_2_fee.sqlite3")
    raw_fee_2 = {
        "futu_account_id": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "r7-2-fee-deal",
        "order_id": "ord-r7-2-fee",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "total_fee": "2",
        "create_time": "2026-09-07 10:00:00",
    }
    raw_fee_9 = {**raw_fee_2, "total_fee": "9"}
    deal_fee_2 = normalize_trade_deal(raw_fee_2, futu_account_mapping=mapping, allow_opend_refresh=False)
    deal_fee_9 = normalize_trade_deal(raw_fee_9, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert record_normalized_trade_event(repo_fee, deal_fee_2).created is True
    assert float(repo_fee.list_trade_events()[0]["fees"]) == 2.0

    # 1a. Receipt readback with mutated total_fee=9 MUST NOT return applied/recorded (both dataclass & SimpleNamespace snapshot).
    rb_conflict = auto_intake._readback_trade_receipt_result(repo=repo_fee, deal=deal_fee_9, result={})
    assert rb_conflict["status"] != "applied"
    assert rb_conflict["receipt_kind"] == "verification_pending"
    assert "fee evidence conflict" in str(rb_conflict["diagnostics"].get("readback_error") or "")

    snapshot_ns = SimpleNamespace(**{**auto_intake._receipt_deal_snapshot(deal_fee_9), "raw_payload": raw_fee_9})
    rb_ns_conflict = auto_intake._readback_trade_receipt_result(repo=repo_fee, deal=snapshot_ns, result={})
    assert rb_ns_conflict["status"] != "applied"
    assert rb_ns_conflict["receipt_kind"] == "verification_pending"
    assert "fee evidence conflict" in str(rb_ns_conflict["diagnostics"].get("readback_error") or "")

    # 1b. Original fee=2 receipt readback succeeds (both dataclass & SimpleNamespace).
    rb_ok = auto_intake._readback_trade_receipt_result(repo=repo_fee, deal=deal_fee_2, result={})
    assert rb_ok["status"] == "applied"
    assert rb_ok["receipt_kind"] == "recorded"
    snapshot_ns_ok = SimpleNamespace(**{**auto_intake._receipt_deal_snapshot(deal_fee_2), "raw_payload": raw_fee_2})
    rb_ns_ok = auto_intake._readback_trade_receipt_result(repo=repo_fee, deal=snapshot_ns_ok, result={})
    assert rb_ns_ok["status"] == "applied"
    assert rb_ns_ok["receipt_kind"] == "recorded"

    # 1c. Inbox reconciliation with mutated total_fee=9 MUST defer & NOT settle inbox or state.
    fee_key = broker_deal_key(deal_fee_2)
    fee_state_path = tmp_path / "r7_2_fee_state.json"
    fee_inbox_path = resolve_execution_inbox_path(repo_fee, tmp_path / "r7_2_fee_inbox.sqlite3")
    fee_inbox_id = enqueue_trade_payload(fee_inbox_path, payload=raw_fee_9, source="push", broker_deal_key=fee_key, repo=repo_fee)
    write_trade_intake_state(
        fee_state_path,
        {
            "processed_deal_ids": {},
            "failed_deal_ids": {},
            "unresolved_deal_ids": {
                fee_key: {
                    "deal_id": fee_key,
                    "source_deal_id": "r7-2-fee-deal",
                    "account": "lx",
                    "futu_account_id": "123",
                    "status": "unresolved",
                    "reason": "fee_conflict",
                }
            },
        },
    )
    fee_source = {
        "account": "lx",
        "account_mapping": mapping,
        "state_path": fee_state_path,
        "inbox_path": fee_inbox_path,
    }
    rec_preview = auto_intake._reconcile_source_completion(source=fee_source, repo=repo_fee, apply_changes=False)
    assert any(d["deal_id"] == fee_key for d in rec_preview["deferred"])
    rec_apply = auto_intake._reconcile_source_completion(source=fee_source, repo=repo_fee, apply_changes=True)
    assert any(d["deal_id"] == fee_key for d in rec_apply["deferred"])
    assert rec_apply["inbox_updated_count"] == 0
    assert fee_key in load_trade_intake_state(fee_state_path)["unresolved_deal_ids"]
    assert fee_key not in load_trade_intake_state(fee_state_path)["processed_deal_ids"]
    assert read_trade_payload(fee_inbox_path, inbox_id=fee_inbox_id, read_only=True)["status"] == "pending"

    # 1d. Inbox reconciliation with matching total_fee=2 succeeds and settles cleanly.
    repo_fee_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_2_fee_ok.sqlite3")
    assert record_normalized_trade_event(repo_fee_ok, deal_fee_2).created is True
    fee_ok_state = tmp_path / "r7_2_fee_ok_state.json"
    fee_ok_inbox = resolve_execution_inbox_path(repo_fee_ok, tmp_path / "r7_2_fee_ok_inbox.sqlite3")
    fee_ok_inbox_id = enqueue_trade_payload(fee_ok_inbox, payload=raw_fee_2, source="push", broker_deal_key=fee_key, repo=repo_fee_ok)
    write_trade_intake_state(
        fee_ok_state,
        {
            "processed_deal_ids": {},
            "failed_deal_ids": {},
            "unresolved_deal_ids": {
                fee_key: {
                    "deal_id": fee_key,
                    "source_deal_id": "r7-2-fee-deal",
                    "account": "lx",
                    "futu_account_id": "123",
                    "status": "unresolved",
                    "reason": "transient",
                }
            },
        },
    )
    fee_ok_source = {
        "account": "lx",
        "account_mapping": mapping,
        "state_path": fee_ok_state,
        "inbox_path": fee_ok_inbox,
    }
    rec_ok = auto_intake._reconcile_source_completion(source=fee_ok_source, repo=repo_fee_ok, apply_changes=True)
    assert rec_ok["deferred"] == []
    assert rec_ok["inbox_updated_count"] == 1
    assert fee_key in load_trade_intake_state(fee_ok_state)["processed_deal_ids"]
    assert read_trade_payload(fee_ok_inbox, inbox_id=fee_ok_inbox_id, read_only=True)["status"] == "handled"

    # --- Case 2: orderless stored row with outer event_time_ms drifted +1 day without audited provenance ---
    repo_time = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_2_time.sqlite3")
    raw_no_order = {
        "futu_account_id": "123",
        "trd_env": "REAL",
        "broker_account_id": "futu-real-123",
        "external_id_namespace": "futu.deal",
        "deal_id": "r7-2-time-deal",
        "code": "US.NVDA260918P95000",
        "trd_side": "SELL",
        "position_effect": "open",
        "qty": 1,
        "price": 2.5,
        "multiplier": 100,
        "create_time": "2026-09-07 10:00:00",
    }
    deal_time = normalize_trade_deal(raw_no_order, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert record_normalized_trade_event(repo_time, deal_time).created is True
    with repo_time._connect() as conn:
        row = conn.execute("SELECT event_id, event_json, trade_time_ms FROM trade_events").fetchone()
        shifted = int(row["trade_time_ms"]) + 86_400_000
        payload = json.loads(str(row["event_json"]))
        payload["event_time_ms"] = shifted
        conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
        conn.execute(
            "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
            (shifted, json.dumps(payload, ensure_ascii=False, sort_keys=True), row["event_id"]),
        )
        conn.commit()

    rb_time = auto_intake._readback_trade_receipt_result(repo=repo_time, deal=deal_time, result={})
    assert rb_time["status"] != "applied"
    assert rb_time["receipt_kind"] == "verification_pending"
    assert "trade_execution_economic_conflict" in str(rb_time["diagnostics"].get("readback_error") or "")

    time_key = broker_deal_key(deal_time)
    time_state_path = tmp_path / "r7_2_time_state.json"
    time_inbox_path = resolve_execution_inbox_path(repo_time, tmp_path / "r7_2_time_inbox.sqlite3")
    time_inbox_id = enqueue_trade_payload(time_inbox_path, payload=raw_no_order, source="push", broker_deal_key=time_key, repo=repo_time)
    write_trade_intake_state(
        time_state_path,
        {
            "processed_deal_ids": {},
            "failed_deal_ids": {},
            "unresolved_deal_ids": {
                time_key: {
                    "deal_id": time_key,
                    "source_deal_id": "r7-2-time-deal",
                    "account": "lx",
                    "futu_account_id": "123",
                    "status": "unresolved",
                    "reason": "time_drift",
                }
            },
        },
    )
    time_source = {
        "account": "lx",
        "account_mapping": mapping,
        "state_path": time_state_path,
        "inbox_path": time_inbox_path,
    }
    rec_time = auto_intake._reconcile_source_completion(source=time_source, repo=repo_time, apply_changes=True)
    assert any(d["deal_id"] == time_key for d in rec_time["deferred"])
    assert rec_time["inbox_updated_count"] == 0
    assert time_key in load_trade_intake_state(time_state_path)["unresolved_deal_ids"]
    assert read_trade_payload(time_inbox_path, inbox_id=time_inbox_id, read_only=True)["status"] == "pending"


def test_r7_3_opend_trade_time_correction_rejects_cross_physical_account_evidence_on_repair_and_replay(
    tmp_path: Path,
) -> None:
    """R7-3: opend_order_evidence from another physical account (2002 vs 1001) must be rejected by both interventions repair and replay verification; same-account 1001 passes."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )

    deal = _standard_deal(
        external_execution_id="exec-r7-3-1",
        external_order_id="order-r7-3-1",
        external_order_namespace="futu.order",
    )
    shifted_ms = int(deal.trade_time_ms) + 86_400_000

    # 1. Cross-account evidence order (2002 vs event 1001) MUST be rejected by preview & persist interventions.
    repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_3_bad.sqlite3")
    assert record_normalized_trade_event(repo_bad, deal).created is True
    stored_eid = repo_bad.list_trade_events()[0]["event_id"]
    with repo_bad._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (stored_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "2002",
                    "order_id": "order-r7-3-1",
                    "deal_ids": ["exec-r7-3-1"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        before_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        conn.execute("UPDATE trade_events SET event_json = ? WHERE event_id = ?", (before_json, stored_eid))
        conn.commit()
    events_before = list(repo_bad.list_trade_events())

    with pytest.raises(ValueError, match="account"):
        preview_manual_opend_trade_time_correction(
            repo_bad,
            target_event_id=stored_eid,
            overrides={"trade_time_ms": shifted_ms},
            repair_reason="OpenD stored evidence: cross_account_order_evidence",
        )
    with pytest.raises(ValueError, match="account"):
        persist_manual_opend_trade_time_correction(
            repo_bad,
            target_event_id=stored_eid,
            overrides={"trade_time_ms": shifted_ms},
            repair_reason="OpenD stored evidence: cross_account_order_evidence",
        )
    assert repo_bad.list_trade_events() == events_before

    # 2. Even if persisted with syntactically complete provenance referencing cross-account order 2002, replay MUST reject on both facades.
    digest = hashlib.sha256(
        "\x1f".join((stored_eid, str(int(deal.trade_time_ms)), str(shifted_ms))).encode("utf-8")
    ).hexdigest()[:24]
    with repo_bad._connect() as conn:
        payload_forged = json.loads(before_json)
        payload_forged["event_time_ms"] = shifted_ms
        payload_forged["raw_payload"]["trade_time_correction_provenance"] = {
            "schema_version": "opend_trade_time_correction.v1",
            "correction_id": f"opend_trade_time_correction_{digest}",
            "source": "manual_trade_event_repair",
            "provider": "opend",
            "reason": "cross_account_forged",
            "before_trade_time_ms": int(deal.trade_time_ms),
            "after_trade_time_ms": shifted_ms,
            "evidence_schema_version": "opend_order_evidence.v1",
            "evidence_order_ids": ["order-r7-3-1"],
            "evidence_observed_at_ms": shifted_ms + 1000,
            "expected_before_sha256": hashlib.sha256(before_json.encode("utf-8")).hexdigest(),
            "corrected_at_ms": shifted_ms + 2000,
        }
        conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
        conn.execute(
            "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
            (shifted_ms, json.dumps(payload_forged, ensure_ascii=False, sort_keys=True), stored_eid),
        )
        conn.commit()
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_bad, deal)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_bad, deal, persist_trade_event_fn=record_normalized_trade_event)

    # 3. Same-account evidence order (1001 == 1001) passes controlled repair and both replay entry points.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_3_ok.sqlite3")
    assert record_normalized_trade_event(repo_ok, deal).created is True
    ok_eid = repo_ok.list_trade_events()[0]["event_id"]
    with repo_ok._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (ok_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "order-r7-3-1",
                    "deal_ids": ["exec-r7-3-1"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), ok_eid),
        )
        conn.commit()
    receipt = persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="same_account_opend_time_repair",
    )
    assert receipt["mode"] == "applied"
    assert record_normalized_trade_event(repo_ok, deal).created is False
    assert record_broker_trade_open(repo_ok, deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False


def test_r7_4_late_adjust_on_800_row_ledger_stays_fast_and_preserves_intermediate_timepoint_guards(
    tmp_path: Path,
) -> None:
    """R7-4: late pure-economic and strategy-touching adjustments on an 800-row ledger must stay in low-millisecond range without O(N^2) full-ledger replay, while preserving intermediate timepoint guards."""
    import time
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.writer_trade_events import _reject_new_retired_combo_adjust_events

    base_ts = 1_788_750_000_000
    target_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )
    existing_rows: list[dict] = []
    for idx in range(800):
        key = ContractKey.from_values(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=95.0 + idx * 0.5,
            expiration_ymd="2026-09-18",
        )
        ev = TradeEvent(
            event_id=f"futu:lx:1001:r7-4-open-{idx:04d}",
            event_type="open",
            event_time_ms=base_ts + idx * 1000,
            contract_key=key,
            contracts=1,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={"side": "sell", "source_deal_id": f"r7-4-open-{idx:04d}", "futu_account_id": "1001"},
        )
        existing_rows.append(ev.to_dict())

    target_lot_id = f"lot_{existing_rows[0]['event_id']}"
    # 1. Late pure-economic adjust (earlier than 799 unrelated opens) MUST complete in milliseconds.
    econ_adj = TradeEvent(
        event_id="futu:lx:1001:r7-4-late-econ",
        event_type="adjust",
        event_time_ms=base_ts + 500,
        contract_key=target_key,
        contracts=0,
        price=2.8,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"premium": 2.8}},
    )
    t0 = time.perf_counter()
    _reject_new_retired_combo_adjust_events(
        [econ_adj],
        existing_by_id={},
        existing_trade_events=existing_rows,
    )
    econ_elapsed = time.perf_counter() - t0
    assert econ_elapsed < 0.05, f"late pure-economic adjust took {econ_elapsed:.4f}s on 800 rows"

    # 2. Late strategy-touching valid adjust on 800 rows MUST also complete in milliseconds.
    valid_attr_adj = TradeEvent(
        event_id="futu:lx:1001:r7-4-late-valid-attr",
        event_type="adjust",
        event_time_ms=base_ts + 500,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy": "csp"}},
    )
    t1 = time.perf_counter()
    _reject_new_retired_combo_adjust_events(
        [valid_attr_adj],
        existing_by_id={},
        existing_trade_events=existing_rows,
    )
    attr_elapsed = time.perf_counter() - t1
    assert attr_elapsed < 0.05, f"late strategy-touching adjust took {attr_elapsed:.4f}s on 800 rows"

    # 3. Late intermediate-timepoint retired combo formation (T1 sell_put -> T2 group G -> T3 clear G) on 800 rows MUST still be rejected quickly.
    bad_t1 = TradeEvent(
        event_id="futu:lx:1001:r7-4-bad-t1",
        event_type="adjust",
        event_time_ms=base_ts + 100,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"leg_role": "sell_put"}},
    )
    bad_t2 = TradeEvent(
        event_id="futu:lx:1001:r7-4-bad-t2",
        event_type="adjust",
        event_time_ms=base_ts + 200,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy_group_id": "G"}},
    )
    bad_t3 = TradeEvent(
        event_id="futu:lx:1001:r7-4-bad-t3",
        event_type="adjust",
        event_time_ms=base_ts + 300,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy_group_id": None}},
    )
    t2 = time.perf_counter()
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        _reject_new_retired_combo_adjust_events(
            [bad_t1, bad_t2, bad_t3],
            existing_by_id={},
            existing_trade_events=existing_rows,
        )
    bad_elapsed = time.perf_counter() - t2
    assert bad_elapsed < 0.05, f"intermediate retired combo check took {bad_elapsed:.4f}s on 800 rows"


def test_r7_5_historical_combo_relation_preserve_clear_replace_and_p3_snapshot_representation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """R7-5 + P3: reject multi-field combo replacement and pair_intent_id mutation across all entry points; allow single-field explicit group clear and P3 same-group replay with pair_intent_id-only snapshot."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )
    import src.interfaces.cli.option_positions as cli_mod

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r7_5.sqlite3")
    key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="hist-combo-r7-5",
            event_type="open",
            event_time_ms=1_788_750_000_000,
            contract_key=key,
            contracts=1,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": "G-OLD",
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    lot = repo.list_position_lots()[0]
    lot_id = lot["record_id"]
    fields = dict(lot["fields"])
    events_before = list(repo.list_trade_events())
    monkeypatch.setattr(cli_mod, "resolve_option_positions_repo", lambda **_: (tmp_path / "data.json", repo))

    def _norm_adj(deal_id: str, ts: int, patch: dict) -> NormalizedTradeDeal:
        return _deal(
            deal_id=deal_id,
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=ts,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )

    # 1. Multi-field replacement (combo_yield/funding_put/G-OLD -> sell_put/short_put/G-NEW) MUST be rejected across all entry points.
    multi_replace_kwargs = {
        "strategy": "sell_put",
        "leg_role": "short_put",
        "strategy_group_id": "G-NEW",
    }
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        preview_manual_position_adjust(
            repo, lot_id=lot_id, contracts=None, strike=None,
            expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
            **multi_replace_kwargs,
        )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_manual_position_adjust(repo, lot_id=lot_id, fields=fields, **multi_replace_kwargs)
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_manual_position_adjustments(repo, [{"record_id": lot_id, "fields": fields, **multi_replace_kwargs}])
    with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
        cli_mod.main([
            "adjust-lot", "--record-id", lot_id,
            "--strategy", "sell_put", "--leg-role", "short_put", "--strategy-group-id", "G-NEW", "--dry-run",
        ])
    with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
        cli_mod.main([
            "adjust-lot", "--record-id", lot_id,
            "--strategy", "sell_put", "--leg-role", "short_put", "--strategy-group-id", "G-NEW",
        ])
    norm_multi = _norm_adj("r7-5-multi", 1_788_750_100_000, dict(multi_replace_kwargs))
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_normalized_trade_event(repo, norm_multi)
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo, [norm_multi])

    # 2. Mutating strategy_snapshot.pair_intent_id A -> B MUST be rejected across all entry points.
    pair_mut_kwargs = {"strategy_snapshot": {"pair_intent_id": "B"}}
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        preview_manual_position_adjust(
            repo, lot_id=lot_id, contracts=None, strike=None,
            expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
            **pair_mut_kwargs,
        )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_manual_position_adjust(repo, lot_id=lot_id, fields=fields, **pair_mut_kwargs)
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_manual_position_adjustments(repo, [{"record_id": lot_id, "fields": fields, **pair_mut_kwargs}])
    norm_pair_mut = _norm_adj("r7-5-pair-b", 1_788_750_200_000, dict(pair_mut_kwargs))
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_normalized_trade_event(repo, norm_pair_mut)
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo, [norm_pair_mut])

    assert repo.list_trade_events() == events_before

    # 3. P3: top-level G-OLD + non-empty snapshot with only pair_intent_id=A -> setting same G-OLD MUST pass across all entry points.
    p3_preview = preview_manual_position_adjust(
        repo, lot_id=lot_id, contracts=None, strike=None,
        expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
        strategy_group_id="G-OLD",
    )
    assert p3_preview.patch.to_dict()["strategy_group_id"] == "G-OLD"
    assert cli_mod.main(["adjust-lot", "--record-id", lot_id, "--strategy-group-id", "G-OLD", "--dry-run"]) == 0
    p3_manual = record_manual_position_adjust(repo, lot_id=lot_id, fields=fields, strategy_group_id="G-OLD")
    assert p3_manual.result.created is True
    p3_batch = record_manual_position_adjustments(
        repo, [{"record_id": lot_id, "fields": dict(repo.list_position_lots()[0]["fields"]), "strategy_group_id": "G-OLD"}],
    )
    assert len(p3_batch) == 1
    next_ts = max(int(row["event_time_ms"]) for row in repo.list_trade_events()) + 1000
    p3_norm = _norm_adj("r7-5-p3-same-group", next_ts, {"strategy_group_id": "G-OLD"})
    assert record_normalized_trade_event(repo, p3_norm).created is True
    next_ts += 1000
    p3_norm_batch = _norm_adj("r7-5-p3-same-group-batch", next_ts, {"strategy_group_id": "G-OLD"})
    assert persist_normalized_trade_events_atomically(repo, [p3_norm_batch])[0].created is True

    # 4. Single-field explicit clear of strategy_group_id (keeping historical leg_role/strategy) MUST pass.
    next_ts += 1000
    clear_group_only = _norm_adj("r7-5-clear-group-only", next_ts, {"strategy_group_id": None})
    assert record_normalized_trade_event(repo, clear_group_only).created is True
    next_ts += 1000
    clear_group_batch = _norm_adj("r7-5-clear-rest-batch", next_ts, {"strategy": None, "leg_role": None})
    assert persist_normalized_trade_events_atomically(repo, [clear_group_batch])[0].created is True


def test_r8_1_incoming_external_account_id_conflict_rejected_on_first_write_and_both_replay_facades(
    tmp_path: Path,
) -> None:
    """R8-1: conflicting raw_payload.external_account_id=2002 on a 1001 execution must be rejected on both first write and replay across both public facades; legal aliases still replay as created=False."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import verify_existing_normalized_open_replay

    clean_deal = _standard_deal(
        external_execution_id="exec-r8-1-1",
        external_order_id="order-r8-1-1",
        external_order_namespace="futu.order",
    )
    conflicting_deals = [
        _standard_deal(
            external_execution_id="exec-r8-1-1",
            external_order_id="order-r8-1-1",
            external_order_namespace="futu.order",
            raw_payload_extra={"external_account_id": "2002"},
        ),
        _standard_deal(
            external_execution_id="exec-r8-1-1",
            external_order_id="order-r8-1-1",
            external_order_namespace="futu.order",
            raw_payload_extra={"acc_id": "2002"},
        ),
        _standard_deal(
            external_execution_id="exec-r8-1-1",
            external_order_id="order-r8-1-1",
            external_order_namespace="futu.order",
            raw_payload_extra={"trd_acc_id": "2002"},
        ),
    ]

    # 1. On an empty ledger, conflicting raw_payload.external_account_id=2002 MUST be rejected on both facades with zero writes.
    repo_empty = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_1_empty.sqlite3")
    for bad_deal in conflicting_deals:
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_normalized_trade_event(repo_empty, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_broker_trade_open(
                repo_empty, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo_empty.list_trade_events() == []

    # 2. After saving the clean 1001 execution, replaying with external_account_id=2002 MUST also be rejected on both facades.
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_1_stored.sqlite3")
    assert record_normalized_trade_event(repo, clean_deal).created is True
    events_before = list(repo.list_trade_events())
    stored_row = events_before[0]

    for bad_deal in conflicting_deals:
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            verify_existing_normalized_open_replay(bad_deal, stored_row)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_broker_trade_open(
                repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == events_before

    # 3. Clean replay and legal physical-account alias (raw_payload.account="1001" / external_account_id="1001") still return created=False.
    legal_alias_deal = _standard_deal(
        external_execution_id="exec-r8-1-1",
        external_order_id="order-r8-1-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"account": "1001", "external_account_id": "1001"},
    )
    for ok_deal in (clean_deal, legal_alias_deal):
        assert record_normalized_trade_event(repo, ok_deal).created is False
        assert record_broker_trade_open(
            repo, ok_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False
    assert repo.list_trade_events() == events_before


def test_r8_2_opend_trade_time_evidence_rejects_other_order_same_account_on_repair_and_replay(
    tmp_path: Path,
) -> None:
    """R8-2: same-account OTHER-ORDER / OTHER-EXEC evidence cannot shift ORDER-1 / EXEC-1 on controlled repair or replay; matching ORDER-1 and orderless events still succeed."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )

    deal = _standard_deal(
        external_execution_id="EXEC-1",
        external_order_id="ORDER-1",
        external_order_namespace="futu.order",
        price=2.5,
        contracts=1,
    )
    shifted_ms = int(deal.trade_time_ms) + 86_400_000

    # 1. Same-account OTHER-ORDER / OTHER-EXEC evidence (across single_order, contract_lineage, opend_price_override)
    #    and matching ORDER-1 with conflicting deal_ids=["OTHER-EXEC"] MUST all be rejected on preview, persist, and both replay facades.
    bad_evidence_cases = [
        ("single_order", "OTHER-ORDER", ["OTHER-EXEC"]),
        ("contract_lineage", "OTHER-ORDER", ["OTHER-EXEC"]),
        ("opend_price_override", "OTHER-ORDER", ["OTHER-EXEC"]),
        ("single_order", "ORDER-1", ["OTHER-EXEC"]),
    ]
    for idx, (classification, ev_order_id, ev_deal_ids) in enumerate(bad_evidence_cases):
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r8_2_bad_{idx}.sqlite3")
        assert record_normalized_trade_event(repo_bad, deal).created is True
        stored_eid = repo_bad.list_trade_events()[0]["event_id"]
        with repo_bad._connect() as conn:
            row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (stored_eid,)).fetchone()
            payload = json.loads(str(row["event_json"]))
            payload["raw_payload"]["opend_order_evidence"] = {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": classification,
                "observed_at_ms": shifted_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "order_id": ev_order_id,
                        "deal_ids": ev_deal_ids,
                        "quantity": 1,
                        "price": "99.000000",
                        "trade_time_ms": shifted_ms,
                    }
                ],
            }
            before_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            conn.execute("UPDATE trade_events SET event_json = ? WHERE event_id = ?", (before_json, stored_eid))
            conn.commit()
        events_before = list(repo_bad.list_trade_events())

        with pytest.raises(ValueError, match="does not match the event"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=stored_eid,
                overrides={"trade_time_ms": shifted_ms},
                repair_reason="OpenD stored evidence: mismatched_order_or_deal",
            )
        with pytest.raises(ValueError, match="does not match the event"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=stored_eid,
                overrides={"trade_time_ms": shifted_ms},
                repair_reason="OpenD stored evidence: mismatched_order_or_deal",
            )
        assert repo_bad.list_trade_events() == events_before

        # Even if forged directly into SQLite with complete provenance, replay MUST reject on both facades.
        digest = hashlib.sha256(
            "\x1f".join((stored_eid, str(int(deal.trade_time_ms)), str(shifted_ms))).encode("utf-8")
        ).hexdigest()[:24]
        with repo_bad._connect() as conn:
            payload_forged = json.loads(before_json)
            payload_forged["event_time_ms"] = shifted_ms
            payload_forged["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": f"opend_trade_time_correction_{digest}",
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged_other_order",
                "before_trade_time_ms": int(deal.trade_time_ms),
                "after_trade_time_ms": shifted_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": [ev_order_id],
                "evidence_observed_at_ms": shifted_ms + 1000,
                "expected_before_sha256": hashlib.sha256(before_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": shifted_ms + 2000,
            }
            conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
            conn.execute(
                "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
                (shifted_ms, json.dumps(payload_forged, ensure_ascii=False, sort_keys=True), stored_eid),
            )
            conn.commit()
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, deal)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(repo_bad, deal, persist_trade_event_fn=record_normalized_trade_event)

    # 2. Matching ORDER-1 + EXEC-1 passes controlled preview/persist repair and both replay facades.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_2_ok.sqlite3")
    assert record_normalized_trade_event(repo_ok, deal).created is True
    ok_eid = repo_ok.list_trade_events()[0]["event_id"]
    with repo_ok._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (ok_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "ORDER-1",
                    "deal_ids": ["EXEC-1"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), ok_eid),
        )
        conn.commit()
    preview_ok = preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="matching_opend_order_1_repair",
    )
    assert preview_ok["evidence_order_ids"] == ["ORDER-1"]
    receipt = persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="matching_opend_order_1_repair",
    )
    assert receipt["mode"] == "applied"
    assert record_normalized_trade_event(repo_ok, deal).created is False
    assert record_broker_trade_open(
        repo_ok, deal, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False

    # 3. Orderless standard event (external_order_id=None) with matching EXEC-1 still passes controlled repair & replay.
    orderless_deal = _standard_deal(
        external_execution_id="EXEC-ORDERLESS-1",
        external_order_id=None,
        external_order_namespace=None,
        price=2.5,
        contracts=1,
    )
    repo_orderless = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_2_orderless.sqlite3")
    assert record_normalized_trade_event(repo_orderless, orderless_deal).created is True
    ord_eid = repo_orderless.list_trade_events()[0]["event_id"]
    with repo_orderless._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (ord_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "DISCOVERED-ORDER-9",
                    "deal_ids": ["EXEC-ORDERLESS-1"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), ord_eid),
        )
        conn.commit()
    receipt_ord = persist_manual_opend_trade_time_correction(
        repo_orderless,
        target_event_id=ord_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="orderless_event_opend_repair",
    )
    assert receipt_ord["mode"] == "applied"
    assert record_normalized_trade_event(repo_orderless, orderless_deal).created is False
    assert record_broker_trade_open(
        repo_orderless, orderless_deal, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False


def test_r8_3_strategy_adjust_admission_with_valid_void_and_800_lot_batch_stays_fast_and_exact(
    tmp_path: Path,
) -> None:
    """R8-3: 800-row same-lot history with valid void and 800-lot strategy batch must stay low-millisecond (<100ms) with exact prefix equivalence."""
    import time
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.writer import persist_normalized_trade_events_atomically
    from src.application.ledger.writer_trade_events import _reject_new_retired_combo_adjust_events

    base_ts = 1_788_750_000_000
    target_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )

    # --- Benchmark 1: 800 related strategy records on 1 lot + valid void + late valid CSP adjust ---
    open_ev = TradeEvent(
        event_id="futu:lx:1001:r8-3-void-open",
        event_type="open",
        event_time_ms=base_ts,
        contract_key=target_key,
        contracts=1,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        raw_payload={"side": "sell", "source_deal_id": "r8-3-void-open", "futu_account_id": "1001"},
    )
    target_lot_id = f"lot_{open_ev.event_id}"
    voided_adj = TradeEvent(
        event_id="futu:lx:1001:r8-3-voided-adj",
        event_type="adjust",
        event_time_ms=base_ts + 100,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"leg_role": "sell_put"}},
    )
    void_ev = TradeEvent(
        event_id="futu:lx:1001:r8-3-valid-void",
        event_type="void",
        event_time_ms=base_ts + 200,
        contract_key=target_key,
        contracts=0,
        price=0.0,
        currency="USD",
        multiplier=100,
        source="manual_void",
        target_event_id=voided_adj.event_id,
        raw_payload={"reason": "revoke_earlier_sell_put_role"},
    )
    related_history: list[dict] = [open_ev.to_dict(), voided_adj.to_dict(), void_ev.to_dict()]
    for idx in range(800):
        adj = TradeEvent(
            event_id=f"futu:lx:1001:r8-3-hist-adj-{idx:04d}",
            event_type="adjust",
            event_time_ms=base_ts + 1000 + idx * 1000,
            contract_key=target_key,
            contracts=0,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            target_lot_id=target_lot_id,
            raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy": "csp"}},
        )
        related_history.append(adj.to_dict())

    late_valid_csp = TradeEvent(
        event_id="futu:lx:1001:r8-3-late-valid-csp",
        event_type="adjust",
        event_time_ms=base_ts + 50,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy": "csp"}},
    )
    t0 = time.perf_counter()
    _reject_new_retired_combo_adjust_events(
        [late_valid_csp],
        existing_by_id={},
        existing_trade_events=related_history,
    )
    void_800_elapsed = time.perf_counter() - t0
    assert void_800_elapsed < 0.5, f"valid-void 800-row related history check took {void_800_elapsed:.4f}s"

    # Semantic equivalence with void:
    # (a) Inserting strategy_group_id="G" at t=150 (BETWEEN sell_put@100 and void@200) MUST be rejected!
    group_before_void = TradeEvent(
        event_id="futu:lx:1001:r8-3-group-before-void",
        event_type="adjust",
        event_time_ms=base_ts + 150,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy_group_id": "G"}},
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        _reject_new_retired_combo_adjust_events(
            [group_before_void],
            existing_by_id={},
            existing_trade_events=related_history,
        )

    # (b) Inserting strategy_group_id="G" at t=250 (AFTER void@200 revoked sell_put@100) MUST be allowed!
    group_after_void = TradeEvent(
        event_id="futu:lx:1001:r8-3-group-after-void",
        event_type="adjust",
        event_time_ms=base_ts + 250,
        contract_key=target_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=target_lot_id,
        raw_payload={"target_lot_id": target_lot_id, "record_id": target_lot_id, "patch": {"strategy_group_id": "G"}},
    )
    _reject_new_retired_combo_adjust_events(
        [group_after_void],
        existing_by_id={},
        existing_trade_events=related_history,
    )

    # (c) Without the void, inserting strategy_group_id="G" at t=250 MUST be rejected!
    history_without_void = [row for row in related_history if row["event_id"] != void_ev.event_id]
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        _reject_new_retired_combo_adjust_events(
            [group_after_void],
            existing_by_id={},
            existing_trade_events=history_without_void,
        )

    # --- Benchmark 2: 800-lot ordinary strategy batch ---
    batch_existing_opens: list[dict] = []
    batch_new_adjusts: list[TradeEvent] = []
    for idx in range(800):
        key = ContractKey.from_values(
            broker="富途",
            account="lx",
            underlying_symbol="NVDA",
            option_type="put",
            strike=95.0 + idx * 0.5,
            expiration_ymd="2026-09-18",
        )
        op = TradeEvent(
            event_id=f"futu:lx:1001:r8-3-batch-open-{idx:04d}",
            event_type="open",
            event_time_ms=base_ts + idx * 1000,
            contract_key=key,
            contracts=1,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={"side": "sell", "source_deal_id": f"r8-3-batch-open-{idx:04d}", "futu_account_id": "1001"},
        )
        lot_id = f"lot_{op.event_id}"
        batch_existing_opens.append(op.to_dict())
        batch_new_adjusts.append(
            TradeEvent(
                event_id=f"futu:lx:1001:r8-3-batch-adj-{idx:04d}",
                event_type="adjust",
                event_time_ms=base_ts + 1_000_000 + idx * 1000,
                contract_key=key,
                contracts=0,
                price=2.5,
                currency="USD",
                multiplier=100,
                source="opend_push",
                target_lot_id=lot_id,
                raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": {"strategy": "csp"}},
            )
        )

    t1 = time.perf_counter()
    _reject_new_retired_combo_adjust_events(
        batch_new_adjusts,
        existing_by_id={},
        existing_trade_events=batch_existing_opens,
    )
    batch_800_elapsed = time.perf_counter() - t1
    assert batch_800_elapsed < 0.5, f"800-lot strategy batch check took {batch_800_elapsed:.4f}s"

    # Mixing 1 forbidden combo-forming lot into the 800-lot batch MUST reject the entire batch quickly.
    poisoned_lot_id = f"lot_{batch_existing_opens[400]['event_id']}"
    poisoned_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0 + 400 * 0.5,
        expiration_ymd="2026-09-18",
    )
    poisoned_batch = list(batch_new_adjusts)
    poisoned_batch[400] = TradeEvent(
        event_id="futu:lx:1001:r8-3-batch-poison-a",
        event_type="adjust",
        event_time_ms=base_ts + 1_400_000,
        contract_key=poisoned_key,
        contracts=0,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        target_lot_id=poisoned_lot_id,
        raw_payload={"target_lot_id": poisoned_lot_id, "record_id": poisoned_lot_id, "patch": {"leg_role": "sell_put"}},
    )
    poisoned_batch.append(
        TradeEvent(
            event_id="futu:lx:1001:r8-3-batch-poison-b",
            event_type="adjust",
            event_time_ms=base_ts + 1_400_500,
            contract_key=poisoned_key,
            contracts=0,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            target_lot_id=poisoned_lot_id,
            raw_payload={"target_lot_id": poisoned_lot_id, "record_id": poisoned_lot_id, "patch": {"strategy_group_id": "G-POISON"}},
        )
    )
    t2 = time.perf_counter()
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        _reject_new_retired_combo_adjust_events(
            poisoned_batch,
            existing_by_id={},
            existing_trade_events=batch_existing_opens,
        )
    poison_elapsed = time.perf_counter() - t2
    assert poison_elapsed < 0.5, f"poisoned 800-lot batch check took {poison_elapsed:.4f}s"

    # End-to-end atomic persistence check: mixed valid + 1 forbidden combo lot rejects entire batch with zero writes.
    repo_atomic = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_3_atomic.sqlite3")
    seed_deals = [
        _deal(
            deal_id=f"r8-3-e2e-open-{i}",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0 + i,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=base_ts + i * 1000,
            raw_payload={},
        )
        for i in range(5)
    ]
    assert len(persist_normalized_trade_events_atomically(repo_atomic, seed_deals)) == 5
    lots = repo_atomic.list_position_lots()
    events_before_atomic = list(repo_atomic.list_trade_events())
    atomic_adjusts = [
        _deal(
            deal_id=f"r8-3-e2e-adj-{i}",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=95.0 + i,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=base_ts + 100_000 + i * 1000,
            raw_payload={"target_lot_id": lots[i]["record_id"], "record_id": lots[i]["record_id"], "patch": {"strategy": "csp"}},
        )
        for i in range(4)
    ]
    atomic_adjusts.extend(
        [
            _deal(
                deal_id="r8-3-e2e-poison-1",
                futu_account_id="1001",
                symbol="NVDA",
                option_type="put",
                side="sell",
                position_effect="adjust",
                contracts=1,
                price=2.5,
                strike=99.0,
                multiplier=100,
                expiration_ymd="2026-09-18",
                currency="USD",
                trade_time_ms=base_ts + 104_000,
                raw_payload={"target_lot_id": lots[4]["record_id"], "record_id": lots[4]["record_id"], "patch": {"leg_role": "sell_put"}},
            ),
            _deal(
                deal_id="r8-3-e2e-poison-2",
                futu_account_id="1001",
                symbol="NVDA",
                option_type="put",
                side="sell",
                position_effect="adjust",
                contracts=1,
                price=2.5,
                strike=99.0,
                multiplier=100,
                expiration_ymd="2026-09-18",
                currency="USD",
                trade_time_ms=base_ts + 105_000,
                raw_payload={"target_lot_id": lots[4]["record_id"], "record_id": lots[4]["record_id"], "patch": {"strategy_group_id": "G-BAD"}},
            ),
        ]
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo_atomic, atomic_adjusts)
    assert repo_atomic.list_trade_events() == events_before_atomic

    # Differential equivalence vs naive full-prefix lot_strategy_metadata_from_trade_events oracle
    # across randomized histories with valid voids (before/after target), out-of-order timestamps, and multi-lot ties.
    import random
    from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events
    from src.application.ledger.writer_common import retired_combo_attribution_transition_forbidden

    def _naive_oracle_rejects(existing_ev_rows: list[dict], new_evs: list[TradeEvent]) -> bool:
        new_dicts = [ev.to_dict() for ev in new_evs]
        all_rows = [*existing_ev_rows, *new_dicts]
        affected = {ev.target_lot_id for ev in new_evs if ev.event_type == "adjust" and ev.target_lot_id}
        min_key = min((int(row["event_time_ms"]), str(row["event_id"])) for row in new_dicts)
        cutoffs = sorted(
            {
                (int(row["event_time_ms"]), str(row["event_id"]))
                for row in all_rows
                if (int(row["event_time_ms"]), str(row["event_id"])) >= min_key
            }
        )
        for cutoff in cutoffs:
            b = lot_strategy_metadata_from_trade_events(
                [r for r in existing_ev_rows if (int(r["event_time_ms"]), str(r["event_id"])) <= cutoff]
            )
            a = lot_strategy_metadata_from_trade_events(
                [r for r in all_rows if (int(r["event_time_ms"]), str(r["event_id"])) <= cutoff]
            )
            if any(retired_combo_attribution_transition_forbidden(b.get(lid, {}), a.get(lid, {})) for lid in affected):
                return True
        for ts in sorted({c[0] for c in cutoffs}):
            b = lot_strategy_metadata_from_trade_events([r for r in existing_ev_rows if int(r["event_time_ms"]) <= ts])
            a = lot_strategy_metadata_from_trade_events([r for r in all_rows if int(r["event_time_ms"]) <= ts])
            if any(retired_combo_attribution_transition_forbidden(b.get(lid, {}), a.get(lid, {})) for lid in affected):
                return True
        b = lot_strategy_metadata_from_trade_events(existing_ev_rows)
        a = lot_strategy_metadata_from_trade_events(all_rows)
        return any(retired_combo_attribution_transition_forbidden(b.get(lid, {}), a.get(lid, {})) for lid in affected)

    rng = random.Random(20261204)
    patch_pool = [
        {"strategy": "csp"},
        {"leg_role": "sell_put"},
        {"leg_role": None},
        {"strategy_group_id": "G1"},
        {"strategy_group_id": "G2"},
        {"strategy_group_id": None},
    ]
    for seed_idx in range(60):
        lot_keys = [
            ContractKey.from_values(
                broker="富途", account="lx", underlying_symbol="NVDA",
                option_type="put", strike=95.0 + li, expiration_ymd="2026-09-18",
            )
            for li in range(3)
        ]
        ex_rows: list[dict] = []
        lot_ids: list[str] = []
        adj_ids: list[tuple[str, ContractKey]] = []
        for li, lk in enumerate(lot_keys):
            op = TradeEvent(
                event_id=f"futu:lx:1001:fuzz-{seed_idx}-open-{li}",
                event_type="open",
                event_time_ms=base_ts + li * 10,
                contract_key=lk,
                contracts=1,
                price=2.5,
                currency="USD",
                multiplier=100,
                source="opend_push",
                raw_payload={"side": "sell", "source_deal_id": f"fuzz-{seed_idx}-open-{li}", "futu_account_id": "1001"},
            )
            ex_rows.append(op.to_dict())
            lot_ids.append(f"lot_{op.event_id}")
        for step in range(8):
            li = rng.randrange(3)
            ts = base_ts + rng.choice([50, 100, 100, 150, 200, 250])
            eid = f"futu:lx:1001:fuzz-{seed_idx}-ex-adj-{step}"
            adj = TradeEvent(
                event_id=eid,
                event_type="adjust",
                event_time_ms=ts,
                contract_key=lot_keys[li],
                contracts=0,
                price=2.5,
                currency="USD",
                multiplier=100,
                source="opend_push",
                target_lot_id=lot_ids[li],
                raw_payload={"target_lot_id": lot_ids[li], "record_id": lot_ids[li], "patch": dict(rng.choice(patch_pool))},
            )
            ex_rows.append(adj.to_dict())
            adj_ids.append((eid, lot_keys[li]))
        for v_idx in range(2):
            tgt_eid, tgt_key = rng.choice(adj_ids)
            void_ts = base_ts + rng.choice([50, 100, 150, 200, 250, 300])
            ex_rows.append(
                TradeEvent(
                    event_id=f"futu:lx:1001:fuzz-{seed_idx}-void-{v_idx}",
                    event_type="void",
                    event_time_ms=void_ts,
                    contract_key=tgt_key,
                    contracts=0,
                    price=0.0,
                    currency="USD",
                    multiplier=100,
                    source="manual_void",
                    target_event_id=tgt_eid,
                    raw_payload={"reason": "fuzz_void"},
                ).to_dict()
            )
        new_evs: list[TradeEvent] = []
        for ni in range(rng.choice([1, 2, 3])):
            li = rng.randrange(3)
            ts = base_ts + rng.choice([50, 100, 150, 200, 250])
            new_evs.append(
                TradeEvent(
                    event_id=f"futu:lx:1001:fuzz-{seed_idx}-new-{ni}",
                    event_type="adjust",
                    event_time_ms=ts,
                    contract_key=lot_keys[li],
                    contracts=0,
                    price=2.5,
                    currency="USD",
                    multiplier=100,
                    source="opend_push",
                    target_lot_id=lot_ids[li],
                    raw_payload={"target_lot_id": lot_ids[li], "record_id": lot_ids[li], "patch": dict(rng.choice(patch_pool))},
                )
            )
        expected_reject = _naive_oracle_rejects(ex_rows, new_evs)
        actual_reject = False
        try:
            _reject_new_retired_combo_adjust_events(
                new_evs,
                existing_by_id={},
                existing_trade_events=ex_rows,
            )
        except ValueError:
            actual_reject = True
        assert actual_reject == expected_reject, f"mismatch on fuzz seed {seed_idx}"


def test_r8_p3_historical_combo_prefixed_group_id_redeclare_allowed_and_rebind_or_new_rejected(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """R8-P3: existing historical combo lot with combo_yield:-prefixed strategy_group_id can re-declare the exact same group ID across preview/commit/CLI/normalized adjust; rebinding to another combo_yield: group or setting it on a non-combo lot is strictly rejected."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.preflight import preflight_manual_adjust
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )
    import src.interfaces.cli.option_positions as cli_mod

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r8_p3.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="9992.HK",
        option_type="put",
        strike=100.0,
        expiration_ymd="2026-09-29",
    )
    ordinary_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="9992.HK",
        option_type="put",
        strike=90.0,
        expiration_ymd="2026-09-29",
    )
    same_group_id = "combo_yield:9992.HK:g1"
    other_group_id = "combo_yield:9992.HK:g2"

    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="hist-combo-r8-p3",
            event_type="open",
            event_time_ms=1_788_750_000_000,
            contract_key=hist_key,
            contracts=1,
            price=2.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": same_group_id,
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="ordinary-lot-r8-p3",
            event_type="open",
            event_time_ms=1_788_750_001_000,
            contract_key=ordinary_key,
            contracts=1,
            price=1.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={"side": "sell", "strategy": "csp"},
        ),
    )
    lots_by_strike = {float(lot["fields"]["contract_key"]["strike"]): lot for lot in repo.list_position_lots()}
    hist_lot = lots_by_strike[100.0]
    ord_lot = lots_by_strike[90.0]
    hist_lot_id = hist_lot["record_id"]
    ord_lot_id = ord_lot["record_id"]
    hist_fields = dict(hist_lot["fields"])
    ord_fields = dict(ord_lot["fields"])
    events_before = list(repo.list_trade_events())
    monkeypatch.setattr(cli_mod, "resolve_option_positions_repo", lambda **_: (tmp_path / "data.json", repo))

    def _norm_adj(deal_id: str, lot_id: str, strike: float, ts: int, patch: dict) -> NormalizedTradeDeal:
        return _deal(
            deal_id=deal_id,
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=strike,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=ts,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )

    # 1. Non-combo lot setting combo_yield:9992.HK:g1 MUST be rejected across all surfaces.
    for target_lot_id, target_fields, strike, bad_group in (
        (ord_lot_id, ord_fields, 90.0, same_group_id),
        (hist_lot_id, hist_fields, 100.0, other_group_id),
    ):
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo, lot_id=target_lot_id, contracts=None, strike=None,
                expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
                strategy_group_id=bad_group,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preflight_manual_adjust(
                repo, lot_id=target_lot_id, contracts=None, strike=None,
                expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
                strategy_group_id=bad_group,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(repo, lot_id=target_lot_id, fields=target_fields, strategy_group_id=bad_group)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjustments(
                repo, [{"record_id": target_lot_id, "fields": target_fields, "strategy_group_id": bad_group}],
            )
        with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
            cli_mod.main(["adjust-lot", "--record-id", target_lot_id, "--strategy-group-id", bad_group, "--dry-run"])
        with pytest.raises(SystemExit, match="strategy=combo_yield has been retired"):
            cli_mod.main(["adjust-lot", "--record-id", target_lot_id, "--strategy-group-id", bad_group])
        norm_bad = _norm_adj(f"r8-p3-bad-{target_lot_id}", target_lot_id, strike, 1_788_750_100_000, {"strategy_group_id": bad_group})
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, norm_bad)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [norm_bad])

    # Mutating pair_intent_id alongside keeping the same combo_yield: group ID MUST also be rejected.
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        preview_manual_position_adjust(
            repo, lot_id=hist_lot_id, contracts=None, strike=None,
            expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
            strategy_group_id=same_group_id,
            strategy_snapshot={"pair_intent_id": "B"},
        )
    norm_pair_bad = _norm_adj(
        "r8-p3-pair-bad", hist_lot_id, 100.0, 1_788_750_150_000,
        {"strategy_group_id": same_group_id, "strategy_snapshot": {"pair_intent_id": "B"}},
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_normalized_trade_event(repo, norm_pair_bad)
    assert repo.list_trade_events() == events_before

    # 2. Historical combo lot re-declaring the exact same combo_yield:9992.HK:g1 MUST pass across all surfaces.
    preview_ok = preview_manual_position_adjust(
        repo, lot_id=hist_lot_id, contracts=None, strike=None,
        expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
        strategy_group_id=same_group_id,
    )
    assert preview_ok.patch.to_dict()["strategy_group_id"] == same_group_id
    assert cli_mod.main(["adjust-lot", "--record-id", hist_lot_id, "--strategy-group-id", same_group_id, "--dry-run"]) == 0
    assert cli_mod.main(["adjust-lot", "--record-id", hist_lot_id, "--strategy-group-id", same_group_id]) == 0
    latest_hist_fields = next(
        dict(lot["fields"]) for lot in repo.list_position_lots() if lot["record_id"] == hist_lot_id
    )
    assert record_manual_position_adjust(
        repo, lot_id=hist_lot_id, fields=latest_hist_fields, strategy_group_id=same_group_id,
    ).result.created is True
    latest_hist_fields = next(
        dict(lot["fields"]) for lot in repo.list_position_lots() if lot["record_id"] == hist_lot_id
    )
    assert len(
        record_manual_position_adjustments(
            repo, [{"record_id": hist_lot_id, "fields": latest_hist_fields, "strategy_group_id": same_group_id}],
        )
    ) == 1
    next_ts = max(int(row["event_time_ms"]) for row in repo.list_trade_events()) + 1000
    assert record_normalized_trade_event(
        repo, _norm_adj("r8-p3-norm-ok", hist_lot_id, 100.0, next_ts, {"strategy_group_id": same_group_id}),
    ).created is True
    next_ts += 1000
    assert persist_normalized_trade_events_atomically(
        repo, [_norm_adj("r8-p3-norm-batch-ok", hist_lot_id, 100.0, next_ts, {"strategy_group_id": same_group_id})],
    )[0].created is True


def test_r9_1_top_level_and_nested_broker_account_ref_conflict_rejected_in_normalizer_and_both_facades(
    tmp_path: Path,
) -> None:
    """R9-1: conflicting top-level broker_account_ref (sy/2002) and nested execution_input.broker_account_ref (lx/1001) must be rejected by normalize_trade_deal and both ledger write/replay facades; single/identical/alias declarations still succeed."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import verify_existing_normalized_open_replay
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx", "2002": "sy"}
    base_exec = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {
            "broker_account_id": "futu-real-1001",
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": "NVDA",
            "market": "US",
            "currency": "USD",
            "option_type": "put",
            "strike": "95",
            "expiration_ymd": "2026-09-18",
            "multiplier": "100",
        },
        "data_type": "execution",
        "external_id_namespace": "futu.deal",
        "external_execution_id": "exec-r9-1-1",
        "external_order_namespace": "futu.order",
        "external_order_id": "order-r9-1-1",
        "side": "sell",
        "position_effect": "open",
        "quantity": "1",
        "quantity_unit": "contract",
        "price": "2.5",
        "currency": "USD",
        "occurred_at_utc": "2026-09-07T15:00:00Z",
    }
    conflicting_raw = {
        **base_exec,
        "broker_account_ref": {
            "broker_account_id": "futu-real-2002",
            "broker_id": "futu",
            "external_account_id": "2002",
            "environment": "REAL",
            "account_label": "sy",
        },
        "execution_input": dict(base_exec),
    }

    # 1. normalize_trade_deal MUST flag the cross-account conflict in execution_input["errors"].
    bad_norm_deal = normalize_trade_deal(conflicting_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert bad_norm_deal.execution_input["errors"]
    assert bad_norm_deal.normalization_diagnostics["execution_input"]["errors"]

    # Also build a manual DTO with empty errors so ledger write/replay guards are independently verified.
    bad_dto_both = _standard_deal(
        external_execution_id="exec-r9-1-1",
        external_order_id="order-r9-1-1",
        external_order_namespace="futu.order",
        raw_payload_extra={
            "broker_account_ref": {
                "broker_account_id": "futu-real-2002",
                "broker_id": "futu",
                "external_account_id": "2002",
                "environment": "REAL",
                "account_label": "sy",
            },
        },
    )
    bad_dto_label_only = _standard_deal(
        external_execution_id="exec-r9-1-1",
        external_order_id="order-r9-1-1",
        external_order_namespace="futu.order",
        raw_payload_extra={
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "sy",
            },
        },
    )

    # 2. First write on empty repos MUST reject with zero writes across both public facades.
    for idx, bad_deal in enumerate((bad_norm_deal, bad_dto_both, bad_dto_label_only)):
        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r9_1_empty_norm_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_normalized_trade_event(repo_norm, bad_deal)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r9_1_empty_broker_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_broker_trade_open(
                repo_broker, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
        assert repo_broker.list_trade_events() == []

    # 3. Clean single declaration, identical dual declaration, and legal physical alias MUST succeed on normalize + first write + replay.
    single_deal = normalize_trade_deal(dict(base_exec), futu_account_mapping=mapping, allow_opend_refresh=False)
    assert not single_deal.execution_input["errors"]
    identical_dual_raw = {**base_exec, "execution_input": dict(base_exec)}
    identical_dual_deal = normalize_trade_deal(identical_dual_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert not identical_dual_deal.execution_input["errors"]
    alias_raw = {**base_exec, "account": "1001", "execution_input": dict(base_exec)}
    alias_deal = normalize_trade_deal(alias_raw, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert not alias_deal.execution_input["errors"]

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r9_1_stored.sqlite3")
    assert record_normalized_trade_event(repo, single_deal).created is True
    events_before = list(repo.list_trade_events())
    stored_row = events_before[0]

    for ok_deal in (single_deal, identical_dual_deal, alias_deal):
        assert record_normalized_trade_event(repo, ok_deal).created is False
        assert record_broker_trade_open(
            repo, ok_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False

    # 4. Replaying conflicting top-level + nested broker_account_ref against stored lx/1001 MUST reject on all replay surfaces.
    for bad_deal in (bad_norm_deal, bad_dto_both, bad_dto_label_only):
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            verify_existing_normalized_open_replay(bad_deal, stored_row)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_broker_trade_open(
                repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == events_before


def test_r9_2_orderless_opend_time_evidence_rejects_unrelated_other_order_and_preserves_valid_repairs(
    tmp_path: Path,
) -> None:
    """R9-2: orderless TARGET (qty 2) must reject evidence mixing OTHER-ORDER/OTHER-EXEC (qty 1, earlier) + RIGHT-ORDER/TARGET (qty 1, later) on controlled repair and both replay facades, while preserving valid matching orderless repair and independent historical multi_order_aggregate."""
    import hashlib
    import json
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer import persist_trade_event_object

    orderless_target = _standard_deal(
        external_execution_id="TARGET",
        external_order_id=None,
        external_order_namespace=None,
        price=2.5,
        contracts=2,
    )
    earlier_ms = 1_788_836_400_000
    later_ms = 1_788_836_405_000

    # 1. Astra counterexample (OTHER-ORDER/OTHER-EXEC + RIGHT-ORDER/TARGET) and anonymous-other-order variant MUST be rejected on preview, persist, and both replay facades.
    mixed_evidence_variants = [
        [
            {
                "futu_account_id": "1001",
                "order_id": "OTHER-ORDER",
                "deal_ids": ["OTHER-EXEC"],
                "quantity": 1,
                "price": "2.500000",
                "trade_time_ms": earlier_ms,
            },
            {
                "futu_account_id": "1001",
                "order_id": "RIGHT-ORDER",
                "deal_ids": ["TARGET"],
                "quantity": 1,
                "price": "2.500000",
                "trade_time_ms": later_ms,
            },
        ],
        [
            {
                "futu_account_id": "1001",
                "order_id": "OTHER-ORDER",
                "quantity": 1,
                "price": "2.500000",
                "trade_time_ms": earlier_ms,
            },
            {
                "futu_account_id": "1001",
                "order_id": "RIGHT-ORDER",
                "deal_ids": ["TARGET"],
                "quantity": 1,
                "price": "2.500000",
                "trade_time_ms": later_ms,
            },
        ],
    ]

    for idx, bad_orders in enumerate(mixed_evidence_variants):
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r9_2_bad_{idx}.sqlite3")
        assert record_normalized_trade_event(repo_bad, orderless_target).created is True
        eid = repo_bad.list_trade_events()[0]["event_id"]
        with repo_bad._connect() as conn:
            row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()
            payload = json.loads(str(row["event_json"]))
            payload["raw_payload"]["opend_order_evidence"] = {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "multi_order_aggregate",
                "observed_at_ms": later_ms + 1000,
                "orders": bad_orders,
            }
            before_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            conn.execute("UPDATE trade_events SET event_json = ? WHERE event_id = ?", (before_json, eid))
            conn.commit()
        events_before = list(repo_bad.list_trade_events())

        with pytest.raises(ValueError, match="does not match the event"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r9_2_unrelated_other_order_mixed",
            )
        with pytest.raises(ValueError, match="does not match the event"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r9_2_unrelated_other_order_mixed",
            )
        assert repo_bad.list_trade_events() == events_before

        # Forging the shifted earlier_ms with provenance into SQLite MUST still be rejected on both replay facades.
        digest = hashlib.sha256(
            "\x1f".join((eid, str(int(orderless_target.trade_time_ms)), str(earlier_ms))).encode("utf-8")
        ).hexdigest()[:24]
        with repo_bad._connect() as conn:
            payload_forged = json.loads(before_json)
            payload_forged["event_time_ms"] = earlier_ms
            payload_forged["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": f"opend_trade_time_correction_{digest}",
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged_mixed_other_order",
                "before_trade_time_ms": int(orderless_target.trade_time_ms),
                "after_trade_time_ms": earlier_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": ["OTHER-ORDER", "RIGHT-ORDER"],
                "evidence_observed_at_ms": later_ms + 1000,
                "expected_before_sha256": hashlib.sha256(before_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": later_ms + 2000,
            }
            conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
            conn.execute(
                "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
                (earlier_ms, json.dumps(payload_forged, ensure_ascii=False, sort_keys=True), eid),
            )
            conn.commit()
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, orderless_target)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(
                repo_bad, orderless_target, persist_trade_event_fn=record_normalized_trade_event,
            )

    # 2. Genuine matching orderless repair (RIGHT-ORDER with deal_ids=["TARGET"], qty=2) MUST pass and replay cleanly.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r9_2_ok.sqlite3")
    assert record_normalized_trade_event(repo_ok, orderless_target).created is True
    ok_eid = repo_ok.list_trade_events()[0]["event_id"]
    with repo_ok._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (ok_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": later_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "RIGHT-ORDER",
                    "deal_ids": ["TARGET"],
                    "quantity": 2,
                    "price": "2.500000",
                    "trade_time_ms": later_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), ok_eid),
        )
        conn.commit()
    receipt_ok = persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": later_ms},
        repair_reason="OpenD stored evidence: r9_2_valid_orderless_match",
    )
    assert receipt_ok["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == later_ms
    assert record_normalized_trade_event(repo_ok, orderless_target).created is False
    assert record_broker_trade_open(
        repo_ok, orderless_target, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False

    # 3. Independent historical multi_order_aggregate contract (non-standard legacy aggregated event without conflicting deal_ids) MUST still pass.
    repo_hist = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r9_2_hist_agg.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    hist_event = TradeEvent(
        event_id="hist-agg-open-1",
        event_type="open",
        event_time_ms=later_ms + 60_000,
        contract_key=hist_key,
        contracts=2,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="manual",
        raw_payload={
            "side": "sell",
            "futu_account_id": "1001",
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "multi_order_aggregate",
                "observed_at_ms": later_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "order_id": "HIST-ORD-1",
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": earlier_ms,
                    },
                    {
                        "futu_account_id": "1001",
                        "order_id": "HIST-ORD-2",
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": later_ms,
                    },
                ],
            },
        },
    )
    assert persist_trade_event_object(repo_hist, hist_event).created is True
    hist_receipt = persist_manual_opend_trade_time_correction(
        repo_hist,
        target_event_id="hist-agg-open-1",
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r9_2_historical_multi_order_aggregate",
    )
    assert hist_receipt["mode"] == "applied"
    assert int(repo_hist.list_trade_events()[0]["event_time_ms"]) == earlier_ms


def test_r9_3_late_ordinary_adjust_invalidating_two_member_attribution_proof_rejected(
    tmp_path: Path,
) -> None:
    """R9-3: a late ordinary CSP adjust on lot A earlier than a valid two-member attribution_decision proof that cleared lot B's historical combo_yield/funding_put/HIST-G must be rejected with zero writes so lot B cannot regain retired combo attribution."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from domain.domain.strategy_membership import POSITION_LOT_STRATEGY_PATCH_FIELDS
    from domain.domain.trade_execution import execution_identity_from_input
    from domain.domain.wheel.projection import lot_strategy_metadata_from_trade_events
    from src.application.ledger.writer import persist_trade_event, persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r9_3_two_member_proof.sqlite3")
    base_ts = 1_788_750_000_000
    key_a = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )
    key_b = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=90.0, expiration_ymd="2026-09-18",
    )
    exec_a = {
        "external_id_namespace": "futu.deal",
        "external_execution_id": "r9-3-fill-a",
        "broker_account_ref": {
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
        },
    }
    exec_b = {
        "external_id_namespace": "futu.deal",
        "external_execution_id": "r9-3-fill-b",
        "broker_account_ref": {
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
        },
    }
    open_a = TradeEvent(
        event_id="r9-3-open-a",
        event_type="open",
        event_time_ms=base_ts,
        contract_key=key_a,
        contracts=1,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="opend_push",
        raw_payload={
            "side": "sell",
            "execution_id": execution_identity_from_input(exec_a),
            "execution_input": exec_a,
        },
    )
    open_b = TradeEvent(
        event_id="r9-3-open-b",
        event_type="open",
        event_time_ms=base_ts + 1000,
        contract_key=key_b,
        contracts=1,
        price=2.0,
        currency="USD",
        multiplier=100,
        source="opend_push",
        raw_payload={
            "side": "sell",
            "strategy": "combo_yield",
            "leg_role": "funding_put",
            "strategy_group_id": "HIST-G",
            "execution_id": execution_identity_from_input(exec_b),
            "execution_input": exec_b,
        },
    )
    lot_a = f"lot_{open_a.event_id}"
    lot_b = f"lot_{open_b.event_id}"
    empty_strategy = dict.fromkeys(POSITION_LOT_STRATEGY_PATCH_FIELDS)
    before_a = dict(empty_strategy)
    after_a = {**empty_strategy, "strategy": "sell_put"}
    before_b = {
        **empty_strategy,
        "strategy": "combo_yield",
        "leg_role": "funding_put",
        "strategy_group_id": "HIST-G",
    }
    after_b = {**empty_strategy, "strategy": "sell_put"}
    decision = {
        "schema_version": "attribution_decision.v1",
        "account": "lx",
        "manual": True,
        "request_id": "req-r9-3",
        "actor": "operator",
        "input_hash": "hash-r9-3",
        "policy_version": "test-r9-3",
        "branch_generations": {},
        "conflict_event_ids": ["conflict-r9-3"],
        "members": [
            {
                "execution_key": execution_identity_from_input(exec_a),
                "open_event_id": open_a.event_id,
                "lot_id": lot_a,
                "proof_event_id": "r9-3-proof-a",
                "before": before_a,
                "after": after_a,
            },
            {
                "execution_key": execution_identity_from_input(exec_b),
                "open_event_id": open_b.event_id,
                "lot_id": lot_b,
                "proof_event_id": "r9-3-proof-b",
                "before": before_b,
                "after": after_b,
            },
        ],
    }
    proof_ts = base_ts + 10_000
    proof_a = TradeEvent(
        event_id="r9-3-proof-a",
        event_type="adjust",
        event_time_ms=proof_ts,
        contract_key=key_a,
        contracts=0,
        price=0.0,
        currency="USD",
        multiplier=100,
        source="trade_attribution",
        target_lot_id=lot_a,
        raw_payload={
            "patch": after_a,
            "actor": "operator",
            "attribution_decision": decision,
            "adjust_target_source_event_id": open_a.event_id,
            "attribution_policy_version": "test-r9-3",
            "attribution_request_id": "req-r9-3",
            "attribution_origin": "manual",
            "attribution_action": "ordinary",
        },
    )
    proof_b = TradeEvent(
        event_id="r9-3-proof-b",
        event_type="adjust",
        event_time_ms=proof_ts,
        contract_key=key_b,
        contracts=0,
        price=0.0,
        currency="USD",
        multiplier=100,
        source="trade_attribution",
        target_lot_id=lot_b,
        raw_payload={
            "patch": after_b,
            "actor": "operator",
            "attribution_decision": decision,
            "adjust_target_source_event_id": open_b.event_id,
            "attribution_policy_version": "test-r9-3",
            "attribution_request_id": "req-r9-3",
            "attribution_origin": "manual",
            "attribution_action": "ordinary",
        },
    )
    for ev in (open_a, open_b, proof_a, proof_b):
        assert persist_trade_event_object(repo, ev).created is True

    # Confirm precondition: 4 events, proof is active, and lot B has cleared historical combo_yield/funding_put/HIST-G.
    events_before = list(repo.list_trade_events())
    assert len(events_before) == 4
    accepted_before: set[str] = set()
    strategy_before = lot_strategy_metadata_from_trade_events(
        events_before,
        accepted_proof_event_ids=accepted_before,
    )
    assert accepted_before == {"r9-3-proof-a", "r9-3-proof-b"}
    assert strategy_before.get(lot_b, {}).get("strategy") == "sell_put"
    assert not strategy_before.get(lot_b, {}).get("leg_role")
    assert not strategy_before.get(lot_b, {}).get("strategy_group_id")

    # Public persist_trade_event writes an ordinary CSP adjust on lot A EARLIER than the proof.
    late_adj_a = _deal(
        deal_id="r9-3-late-adj-a",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=base_ts + 5_000,
        raw_payload={"target_lot_id": lot_a, "record_id": lot_a, "patch": {"strategy": "csp"}},
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_trade_event(repo, late_adj_a)

    # Verify full rollback: event count stays 4, proof stays accepted, and lot B remains free of retired combo attribution.
    events_after = list(repo.list_trade_events())
    assert events_after == events_before
    accepted_after: set[str] = set()
    strategy_after = lot_strategy_metadata_from_trade_events(
        events_after,
        accepted_proof_event_ids=accepted_after,
    )
    assert accepted_after == {"r9-3-proof-a", "r9-3-proof-b"}
    assert strategy_after.get(lot_b, {}).get("strategy") == "sell_put"
    assert not strategy_after.get(lot_b, {}).get("leg_role")
    assert not strategy_after.get(lot_b, {}).get("strategy_group_id")


def test_r9_4_historical_same_group_exemption_rejects_in_batch_clear_then_restore_and_hidden_snapshot_retired_group(
    tmp_path: Path,
) -> None:
    """R9-4: same-batch clear->restore of historical combo_yield:g1 and hidden combo_yield:g2 inside strategy_snapshot on ordinary/historical lots must be rejected with zero writes, while valid untouched redeclaration of historical g1 still succeeds."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r9_4.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="9992.HK",
        option_type="put", strike=100.0, expiration_ymd="2026-09-29",
    )
    ord_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="9992.HK",
        option_type="put", strike=90.0, expiration_ymd="2026-09-29",
    )
    same_group = "combo_yield:9992.HK:g1"
    hidden_group = "combo_yield:9992.HK:g2"
    base_ts = 1_788_750_000_000

    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="r9-4-hist-open",
            event_type="open",
            event_time_ms=base_ts,
            contract_key=hist_key,
            contracts=1,
            price=2.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": same_group,
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="r9-4-ord-open",
            event_type="open",
            event_time_ms=base_ts + 1000,
            contract_key=ord_key,
            contracts=1,
            price=1.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={"side": "sell", "strategy": "csp"},
        ),
    )
    lots_by_strike = {float(lot["fields"]["contract_key"]["strike"]): lot for lot in repo.list_position_lots()}
    hist_lot_id = lots_by_strike[100.0]["record_id"]
    ord_lot_id = lots_by_strike[90.0]["record_id"]
    hist_fields = dict(lots_by_strike[100.0]["fields"])
    ord_fields = dict(lots_by_strike[90.0]["fields"])
    events_before = list(repo.list_trade_events())

    def _adj(deal_id: str, lot_id: str, strike: float, ts: int, patch: dict) -> NormalizedTradeDeal:
        return _deal(
            deal_id=deal_id,
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=strike,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=ts,
            raw_payload={"target_lot_id": lot_id, "record_id": lot_id, "patch": patch},
        )

    # 1. Historical g1 same-batch clear (T1) -> restore g1 (T2), in-order, out-of-order, full-clear, and same-ms MUST all be rejected with zero writes.
    in_batch_restore_cases = [
        [
            _adj("r9-4-clear-1", hist_lot_id, 100.0, base_ts + 10_000, {"strategy_group_id": None}),
            _adj("r9-4-restore-1", hist_lot_id, 100.0, base_ts + 20_000, {"strategy_group_id": same_group}),
        ],
        [
            _adj("r9-4-restore-ooo", hist_lot_id, 100.0, base_ts + 20_000, {"strategy_group_id": same_group}),
            _adj("r9-4-clear-ooo", hist_lot_id, 100.0, base_ts + 10_000, {"strategy_group_id": None}),
        ],
        [
            _adj("r9-4-fullclear-1", hist_lot_id, 100.0, base_ts + 10_000, {"strategy": None, "leg_role": None, "strategy_group_id": None}),
            _adj("r9-4-fullrestore-1", hist_lot_id, 100.0, base_ts + 20_000, {"strategy_group_id": same_group}),
        ],
        [
            _adj("r9-4-samems-a-clear", hist_lot_id, 100.0, base_ts + 15_000, {"strategy_group_id": None}),
            _adj("r9-4-samems-b-restore", hist_lot_id, 100.0, base_ts + 15_000, {"strategy_group_id": same_group}),
        ],
    ]
    for bad_batch in in_batch_restore_cases:
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, bad_batch)
    assert repo.list_trade_events() == events_before

    # 2. Hidden retired group inside strategy_snapshot (masked by top-level wheel-ok / None / g1) MUST be rejected on normalized & manual surfaces with zero writes.
    hidden_snapshot_cases = [
        (ord_lot_id, 90.0, {"strategy_group_id": "wheel-ok", "strategy_snapshot": {"strategy_group_id": hidden_group}}),
        (ord_lot_id, 90.0, {"strategy_group_id": None, "strategy_snapshot": {"strategy_group_id": hidden_group}}),
        (ord_lot_id, 90.0, {"strategy_snapshot": {"strategy_group_id": hidden_group}}),
        (ord_lot_id, 90.0, {"strategy_group_id": "wheel-ok", "strategy_snapshot": {"strategy_snapshot": {"strategy_group_id": hidden_group}}}),
        (hist_lot_id, 100.0, {"strategy_group_id": same_group, "strategy_snapshot": {"strategy_group_id": hidden_group}}),
        (hist_lot_id, 100.0, {"strategy_group_id": "wheel-ok", "strategy_snapshot": {"strategy_group_id": same_group}}),
        (hist_lot_id, 100.0, {"strategy_group_id": None, "strategy_snapshot": {"strategy_group_id": same_group}}),
    ]
    for idx, (lot_id, strike, bad_patch) in enumerate(hidden_snapshot_cases):
        bad_deal = _adj(f"r9-4-hidden-{idx}", lot_id, strike, base_ts + 30_000 + idx * 1000, bad_patch)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [bad_deal])

    for lot_id, fields_arg, top_gid, snap_gid in (
        (ord_lot_id, ord_fields, "wheel-ok", hidden_group),
        (hist_lot_id, hist_fields, "wheel-ok", same_group),
        (hist_lot_id, hist_fields, same_group, hidden_group),
    ):
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo, lot_id=lot_id, contracts=None, strike=None,
                expiration_ymd=None, premium_per_share=None, opened_at_ms=None,
                strategy_group_id=top_gid, strategy_snapshot={"strategy_group_id": snap_gid},
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(
                repo, lot_id=lot_id, fields=fields_arg,
                strategy_group_id=top_gid, strategy_snapshot={"strategy_group_id": snap_gid},
            )
    assert repo.list_trade_events() == events_before

    # 3. Legitimate redeclaration of untouched historical g1 (single, matching snapshot, and multi-event same-batch redeclare) MUST still pass.
    assert record_normalized_trade_event(
        repo,
        _adj("r9-4-ok-single", hist_lot_id, 100.0, base_ts + 50_000, {"strategy_group_id": same_group}),
    ).created is True
    assert persist_normalized_trade_events_atomically(
        repo,
        [
            _adj(
                "r9-4-ok-batch-1",
                hist_lot_id,
                100.0,
                base_ts + 60_000,
                {"strategy_group_id": same_group, "strategy_snapshot": {"strategy_group_id": same_group, "pair_intent_id": "A"}},
            ),
            _adj("r9-4-ok-batch-2", hist_lot_id, 100.0, base_ts + 70_000, {"strategy_group_id": same_group}),
        ],
    )[0].created is True


def test_r10_1_flat_physical_account_invalid_types_rejected_on_normalize_write_and_replay(
    tmp_path: Path,
) -> None:
    """R10-1: float/bool/non-str-int values in flat physical account fields must be flagged and rejected across normalize_trade_deal, empty-repo first write, and replay on both public facades, while valid int/str and physical alias still pass."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import verify_existing_normalized_open_replay
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx", "2002": "sy"}
    base_exec = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {
            "broker_account_id": "futu-real-1001",
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": "NVDA",
            "market": "US",
            "currency": "USD",
            "option_type": "put",
            "strike": "95",
            "expiration_ymd": "2026-09-18",
            "multiplier": "100",
        },
        "data_type": "execution",
        "external_id_namespace": "futu.deal",
        "external_execution_id": "exec-r10-1-1",
        "external_order_namespace": "futu.order",
        "external_order_id": "order-r10-1-1",
        "side": "sell",
        "position_effect": "open",
        "quantity": "1",
        "quantity_unit": "contract",
        "price": "2.5",
        "currency": "USD",
        "occurred_at_utc": "2026-09-07T15:00:00Z",
    }
    invalid_flat_extras = [
        {"external_account_id": 2002.0},
        {"acc_id": True},
        {"futu_account_id": False},
        {"trd_acc_id": ["2002"]},
        {"account": 2002.0},
        {"account": True},
    ]

    # 1. normalize_trade_deal must flag every invalid flat type in execution_input["errors"].
    bad_deals = []
    for extra in invalid_flat_extras:
        raw_payload = {**base_exec, **extra, "execution_input": dict(base_exec)}
        norm_deal = normalize_trade_deal(raw_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert norm_deal.execution_input["errors"], f"expected error for {extra}"
        assert norm_deal.normalization_diagnostics["execution_input"]["errors"], f"expected diagnostic for {extra}"
        bad_deals.append(norm_deal)
        # Also test hand-crafted DTO with empty errors so ledger boundaries independently reject.
        bad_deals.append(
            _standard_deal(
                external_execution_id="exec-r10-1-1",
                external_order_id="order-r10-1-1",
                external_order_namespace="futu.order",
                raw_payload_extra=extra,
            )
        )
    # Also test invalid type directly on deal.futu_account_id.
    clean_dto = _standard_deal(
        external_execution_id="exec-r10-1-1",
        external_order_id="order-r10-1-1",
        external_order_namespace="futu.order",
    )
    bad_deals.append(replace(clean_dto, futu_account_id=2002.0))
    bad_deals.append(replace(clean_dto, futu_account_id=True))

    # 2. First write on empty repos must reject with zero writes across both public facades.
    for idx, bad_deal in enumerate(bad_deals):
        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r10_1_empty_norm_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_normalized_trade_event(repo_norm, bad_deal)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r10_1_empty_broker_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_broker_trade_open(
                repo_broker, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
        assert repo_broker.list_trade_events() == []

    # 3. Valid int/str flat physical accounts and physical alias must succeed on normalize, first write, and replay.
    ok_payloads = [
        {**base_exec, "external_account_id": 1001, "execution_input": dict(base_exec)},
        {**base_exec, "acc_id": 1001, "execution_input": dict(base_exec)},
        {**base_exec, "external_account_id": "1001", "account": "1001", "execution_input": dict(base_exec)},
    ]
    ok_deals = [
        normalize_trade_deal(p, futu_account_mapping=mapping, allow_opend_refresh=False)
        for p in ok_payloads
    ]
    for ok_deal in ok_deals:
        assert not ok_deal.execution_input["errors"]

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r10_1_stored.sqlite3")
    assert record_normalized_trade_event(repo, ok_deals[0]).created is True
    events_before = list(repo.list_trade_events())
    stored_row = events_before[0]
    for ok_deal in ok_deals:
        assert record_normalized_trade_event(repo, ok_deal).created is False
        assert record_broker_trade_open(
            repo, ok_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False

    # 4. Replaying invalid flat types against stored 1001/lx must reject on all replay surfaces.
    for bad_deal in bad_deals:
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            verify_existing_normalized_open_replay(bad_deal, stored_row)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict|trade_execution_input_invalid"):
            record_broker_trade_open(
                repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == events_before


def test_r10_2_standard_dto_conflicting_raw_nested_execution_account_rejected_consistently(
    tmp_path: Path,
) -> None:
    """R10-2: a standard DTO with execution_input 1001/lx and raw_payload['execution_input'] 2002/sy must be rejected with zero writes on empty repos and raise trade_execution_identity_conflict on replay across BOTH public facades."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import verify_existing_normalized_open_replay

    clean_dto = _standard_deal(
        external_execution_id="exec-r10-2-1",
        external_order_id="order-r10-2-1",
        external_order_namespace="futu.order",
    )
    conflicting_nested_exec = copy.deepcopy(clean_dto.execution_input)
    conflicting_nested_exec["broker_account_ref"] = {
        "broker_account_id": "futu-real-2002",
        "broker_id": "futu",
        "external_account_id": "2002",
        "environment": "REAL",
        "account_label": "sy",
    }
    bad_dto_both = _standard_deal(
        external_execution_id="exec-r10-2-1",
        external_order_id="order-r10-2-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"execution_input": conflicting_nested_exec},
    )
    conflicting_label_exec = copy.deepcopy(clean_dto.execution_input)
    conflicting_label_exec["broker_account_ref"]["account_label"] = "sy"
    bad_dto_label = _standard_deal(
        external_execution_id="exec-r10-2-1",
        external_order_id="order-r10-2-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"execution_input": conflicting_label_exec},
    )

    # 1. First write on empty repos must reject with trade_execution_identity_conflict and zero writes on both facades.
    for idx, bad_dto in enumerate((bad_dto_both, bad_dto_label)):
        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r10_2_empty_norm_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_normalized_trade_event(repo_norm, bad_dto)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r10_2_empty_broker_{idx}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_broker_trade_open(
                repo_broker, bad_dto, persist_trade_event_fn=record_normalized_trade_event,
            )
        assert repo_broker.list_trade_events() == []

    # 2. Clean DTO (including matching nested raw_payload['execution_input']) writes once and replays cleanly on both facades.
    matching_nested_dto = _standard_deal(
        external_execution_id="exec-r10-2-1",
        external_order_id="order-r10-2-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"execution_input": copy.deepcopy(clean_dto.execution_input)},
    )
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r10_2_stored.sqlite3")
    assert record_normalized_trade_event(repo, clean_dto).created is True
    events_before = list(repo.list_trade_events())
    stored_row = events_before[0]
    assert record_normalized_trade_event(repo, matching_nested_dto).created is False
    assert record_broker_trade_open(
        repo, matching_nested_dto, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False

    # 3. Replaying the conflicting DTO against stored 1001/lx must raise trade_execution_identity_conflict on ALL replay surfaces.
    for bad_dto in (bad_dto_both, bad_dto_label):
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            verify_existing_normalized_open_replay(bad_dto, stored_row)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_normalized_trade_event(repo, bad_dto)
        with pytest.raises(ValueError, match="trade_execution_identity_conflict"):
            record_broker_trade_open(
                repo, bad_dto, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == events_before


def test_r10_3_single_opend_order_contradictory_scalar_deal_ids_rejected(
    tmp_path: Path,
) -> None:
    """R10-3: a single OpenD evidence order declaring contradictory scalar deal IDs (e.g. deal_id='OTHER-EXEC' + external_execution_id='TARGET') must be rejected on preview, persist, and both replay facades, while consistent scalar deal IDs still pass."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )

    orderless_target = _standard_deal(
        external_execution_id="TARGET",
        external_order_id=None,
        external_order_namespace=None,
        price=2.5,
        contracts=1,
    )
    shifted_ms = int(orderless_target.trade_time_ms) - 86_400_000

    contradictory_orders = [
        {
            "futu_account_id": "1001",
            "order_id": "ORD-CONFLICT-1",
            "deal_id": "OTHER-EXEC",
            "external_execution_id": "TARGET",
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": shifted_ms,
        },
        {
            "futu_account_id": "1001",
            "order_id": "ORD-CONFLICT-2",
            "deal_id": "OTHER-EXEC",
            "dealID": "TARGET",
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": shifted_ms,
        },
        {
            "futu_account_id": "1001",
            "order_id": "ORD-CONFLICT-3",
            "deal_id": "OTHER-EXEC",
            "deal_ids": ["OTHER-EXEC", "TARGET"],
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": shifted_ms,
        },
        {
            "futu_account_id": "1001",
            "order_id": "ORD-CONFLICT-4",
            "deal_id": "TARGET",
            "deal_ids": ["OTHER-EXEC"],
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": shifted_ms,
        },
    ]

    for idx, bad_order in enumerate(contradictory_orders):
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r10_3_bad_{idx}.sqlite3")
        assert record_normalized_trade_event(repo_bad, orderless_target).created is True
        eid = repo_bad.list_trade_events()[0]["event_id"]
        with repo_bad._connect() as conn:
            row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()
            payload = json.loads(str(row["event_json"]))
            payload["raw_payload"]["opend_order_evidence"] = {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": shifted_ms + 1000,
                "orders": [bad_order],
            }
            before_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            conn.execute("UPDATE trade_events SET event_json = ? WHERE event_id = ?", (before_json, eid))
            conn.commit()
        events_before = list(repo_bad.list_trade_events())

        with pytest.raises(ValueError, match="OpenD.*deal id"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": shifted_ms},
                repair_reason="OpenD stored evidence: r10_3_contradictory_scalar_deal_ids",
            )
        with pytest.raises(ValueError, match="OpenD.*deal id"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": shifted_ms},
                repair_reason="OpenD stored evidence: r10_3_contradictory_scalar_deal_ids",
            )
        assert repo_bad.list_trade_events() == events_before

        # Forged shifted timestamp + provenance must also be rejected on both replay facades.
        digest = hashlib.sha256(
            "\x1f".join((eid, str(int(orderless_target.trade_time_ms)), str(shifted_ms))).encode("utf-8")
        ).hexdigest()[:24]
        with repo_bad._connect() as conn:
            payload_forged = json.loads(before_json)
            payload_forged["event_time_ms"] = shifted_ms
            payload_forged["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": f"opend_trade_time_correction_{digest}",
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged_contradictory_scalar_deal_ids",
                "before_trade_time_ms": int(orderless_target.trade_time_ms),
                "after_trade_time_ms": shifted_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": [bad_order["order_id"]],
                "evidence_observed_at_ms": shifted_ms + 1000,
                "expected_before_sha256": hashlib.sha256(before_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": shifted_ms + 2000,
            }
            conn.execute("DROP TRIGGER IF EXISTS trg_trade_events_query_projection_immutable")
            conn.execute(
                "UPDATE trade_events SET trade_time_ms = ?, event_json = ? WHERE event_id = ?",
                (shifted_ms, json.dumps(payload_forged, ensure_ascii=False, sort_keys=True), eid),
            )
            conn.commit()
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, orderless_target)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(
                repo_bad, orderless_target, persist_trade_event_fn=record_normalized_trade_event,
            )

    # Consistent scalar deal_id == external_execution_id == TARGET must still pass preview, persist, and both replays.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r10_3_ok.sqlite3")
    assert record_normalized_trade_event(repo_ok, orderless_target).created is True
    ok_eid = repo_ok.list_trade_events()[0]["event_id"]
    with repo_ok._connect() as conn:
        row = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (ok_eid,)).fetchone()
        payload = json.loads(str(row["event_json"]))
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": shifted_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "order_id": "ORD-CONSISTENT-1",
                    "deal_id": "TARGET",
                    "external_execution_id": "TARGET",
                    "deal_ids": ["TARGET"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": shifted_ms,
                }
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), ok_eid),
        )
        conn.commit()
    preview_ok = preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="OpenD stored evidence: r10_3_consistent_scalar_deal_ids",
    )
    assert preview_ok["mode"] == "dry_run"
    receipt_ok = persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=ok_eid,
        overrides={"trade_time_ms": shifted_ms},
        repair_reason="OpenD stored evidence: r10_3_consistent_scalar_deal_ids",
    )
    assert receipt_ok["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == shifted_ms
    assert record_normalized_trade_event(repo_ok, orderless_target).created is False
    assert record_broker_trade_open(
        repo_ok, orderless_target, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False


def test_r10_4_historical_multi_order_aggregate_with_per_order_deal_ids_preserved(
    tmp_path: Path,
) -> None:
    """R10-4: historical multi_order_aggregate without execution_input (2 contracts, order_id=O1, source_deal_id=D1) with per-order deal IDs (O1/D1 qty 1 + O2/D2 qty 1) must pass preview, persist, and replay, while still rejecting contradictory scalars and mismatched/unrelated deal IDs."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer import persist_trade_event_object

    earlier_ms = 1_788_836_400_000
    later_ms = 1_788_836_405_000
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )

    def _seed_hist_agg(
        db_name: str, orders: list[dict]
    ) -> tuple[ledger_repository.SQLiteOptionPositionsRepository, str]:
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        eid = "futu:lx:1001:D1"
        hist_event = TradeEvent(
            event_id=eid,
            event_type="open",
            event_time_ms=later_ms + 60_000,
            contract_key=hist_key,
            contracts=2,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "side": "sell",
                "futu_account_id": "1001",
                "order_id": "O1",
                "source_deal_id": "D1",
                "external_event_key": eid,
                "opend_order_evidence": {
                    "schema_version": "opend_order_evidence.v1",
                    "provider": "opend",
                    "classification": "multi_order_aggregate",
                    "observed_at_ms": later_ms + 1000,
                    "orders": orders,
                },
            },
        )
        assert persist_trade_event_object(repo, hist_event).created is True
        return repo, eid

    # 1. Valid historical multi_order_aggregate with per-order scalar deal_id AND deal_ids list forms must pass preview, persist, and both replays.
    valid_variants = [
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_ids": ["D1"], "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_ids": ["D2"], "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
    ]
    for idx, orders in enumerate(valid_variants):
        repo_ok, eid = _seed_hist_agg(f"r10_4_ok_{idx}.sqlite3", orders)
        preview = preview_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r10_4_hist_multi_order_with_deals",
        )
        assert preview["mode"] == "dry_run"
        receipt = persist_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r10_4_hist_multi_order_with_deals",
        )
        assert receipt["mode"] == "applied"
        assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
        # Verify intake replay surface with original pre-repair broker timestamp AND both ledger write facades.
        from src.application.ledger.writer_trade_events import verify_normalized_execution_replay

        stored_after = repo_ok.list_trade_events()[0]
        assert int(stored_after["event_time_ms"]) == earlier_ms
        legacy_replay_deal = _deal(
            deal_id="D1",
            order_id="O1",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=2,
            price=2.5,
            strike=95.0,
            multiplier=100,
            multiplier_source=None,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=later_ms + 60_000,
            raw_payload={"source_type": "broker_trade_event", "source": "api", "side": "sell", "futu_account_id": "1001", "order_id": "O1", "source_deal_id": "D1"},
        )
        assert verify_normalized_execution_replay(
            legacy_replay_deal,
            [stored_after],
            ledger_rows=[stored_after],
        ) == [stored_after]
        assert record_normalized_trade_event(repo_ok, legacy_replay_deal).created is False
        assert record_broker_trade_open(
            repo_ok, legacy_replay_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False
        assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
        incoming_post_raw = {
            k: v
            for k, v in dict(stored_after["raw_payload"]).items()
            if k not in {"fee_provenance", "cash_conversions"}
        }
        legacy_post_deal = _deal(
            deal_id="D1",
            order_id="O1",
            futu_account_id="1001",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=2,
            price=2.5,
            strike=95.0,
            multiplier=100,
            multiplier_source=None,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=earlier_ms,
            raw_payload=incoming_post_raw,
        )
        assert record_normalized_trade_event(repo_ok, legacy_post_deal).created is False
        assert record_broker_trade_open(
            repo_ok, legacy_post_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False

    # 2. Historical multi_order_aggregate must still reject: contradictory scalars on any order, no order matching D1, or O1 contradicting D1.
    invalid_variants = [
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "external_execution_id": "D3", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D9", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D8", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
    ]
    for idx, bad_orders in enumerate(invalid_variants):
        repo_bad, eid = _seed_hist_agg(f"r10_4_bad_{idx}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*deal id"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r10_4_invalid_hist_multi_order",
            )
        with pytest.raises(ValueError, match="OpenD.*deal id"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r10_4_invalid_hist_multi_order",
            )


def test_r10_5_manual_adjust_rejects_contradictory_raw_snapshot_attribution_before_merge(
    tmp_path: Path,
) -> None:
    """R10-5: manual preview, single, batch, and normalized adjust must all reject contradictory raw snapshot declarations (top-level g1 + snapshot wheel-other; snapshot pair_intent_id=A + open_strategy_snapshot.pair_intent_id=B) before merge with zero writes, while preserving legal same-group redeclaration and pure economic edits."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import persist_trade_event_object

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r10_5.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="9992.HK",
        option_type="put", strike=100.0, expiration_ymd="2026-09-29",
    )
    same_group = "combo_yield:9992.HK:g1"
    base_ts = 1_788_750_000_000
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="r10-5-hist-open",
            event_type="open",
            event_time_ms=base_ts,
            contract_key=hist_key,
            contracts=1,
            price=2.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": same_group,
                "strategy_snapshot": {"pair_intent_id": "A"},
            },
        ),
    )
    lot = repo.list_position_lots()[0]
    hist_lot_id = lot["record_id"]
    hist_fields = dict(lot["fields"])
    events_before = list(repo.list_trade_events())

    contradictory_cases = [
        (
            same_group,
            {"strategy_group_id": "wheel-other"},
            {"strategy_group_id": same_group, "strategy_snapshot": {"strategy_group_id": "wheel-other"}},
        ),
        (
            None,
            {"pair_intent_id": "A", "open_strategy_snapshot": {"pair_intent_id": "B"}},
            {"strategy_snapshot": {"pair_intent_id": "A", "open_strategy_snapshot": {"pair_intent_id": "B"}}},
        ),
    ]

    for idx, (top_gid, snap, norm_patch) in enumerate(contradictory_cases):
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                contracts=None,
                strike=None,
                expiration_ymd=None,
                premium_per_share=None,
                opened_at_ms=None,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                fields=hist_fields,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjustments(
                repo,
                [
                    {
                        "record_id": hist_lot_id,
                        "fields": hist_fields,
                        "strategy_group_id": top_gid,
                        "strategy_snapshot": snap,
                    }
                ],
            )
        norm_deal = _deal(
            deal_id=f"r10-5-norm-bad-{idx}",
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=base_ts + 10_000 + idx * 1000,
            raw_payload={"target_lot_id": hist_lot_id, "record_id": hist_lot_id, "patch": norm_patch},
        )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, norm_deal)

    assert repo.list_trade_events() == events_before

    # Legal same-group redeclaration and pure economic adjustment must still succeed on preview, single, and batch.
    ok_preview = preview_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        contracts=None,
        strike=None,
        expiration_ymd=None,
        premium_per_share=None,
        opened_at_ms=None,
        strategy_group_id=same_group,
        strategy_snapshot={"strategy_group_id": same_group, "pair_intent_id": "A"},
    )
    assert ok_preview.ledger_preflight.status == "ok"
    ok_single = record_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        fields=hist_fields,
        strategy_group_id=same_group,
        strategy_snapshot={"strategy_group_id": same_group, "pair_intent_id": "A"},
    )
    assert ok_single.result.created is True

    updated_fields = dict(repo.list_position_lots()[0]["fields"])
    ok_econ = record_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        fields=updated_fields,
        premium_per_share=3.0,
    )
    assert ok_econ.result.created is True

    updated_fields_2 = dict(repo.list_position_lots()[0]["fields"])
    ok_batch = record_manual_position_adjustments(
        repo,
        [
            {
                "record_id": hist_lot_id,
                "fields": updated_fields_2,
                "strategy_group_id": same_group,
                "strategy_snapshot": {"strategy_group_id": same_group, "pair_intent_id": "A"},
            }
        ],
    )
    assert ok_batch[0].result.created is True


def test_r11_1_standard_dto_conflicting_raw_nested_execution_economics_and_order_rejected(
    tmp_path: Path,
) -> None:
    """R11-1: a standard DTO whose raw_payload['execution_input'] conflicts on price, quantity, order_id, or other standard economic facts must be rejected with zero writes on empty repos and on replay across both public write facades, while preserving harmless diagnostic differences and controlled late order enrichment."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer import verify_existing_normalized_open_replay

    clean_dto = _standard_deal(
        external_execution_id="exec-r11-1",
        external_order_id="order-std-1",
        external_order_namespace="futu.order",
    )

    def _dto_with_nested_mut(mutator):
        nested = copy.deepcopy(clean_dto.execution_input)
        mutator(nested)
        return _standard_deal(
            external_execution_id="exec-r11-1",
            external_order_id="order-std-1",
            external_order_namespace="futu.order",
            raw_payload_extra={"execution_input": nested},
        )

    def _set_price(nested: dict) -> None:
        nested["price"] = "9.99"

    def _set_quantity(nested: dict) -> None:
        nested["quantity"] = "5"

    def _set_order(nested: dict) -> None:
        nested["external_order_id"] = "order-other"

    def _set_side(nested: dict) -> None:
        nested["side"] = "buy"

    def _set_time(nested: dict) -> None:
        nested["occurred_at_utc"] = "2026-09-17T14:35:00Z"

    def _set_strike(nested: dict) -> None:
        nested["instrument_ref"]["strike"] = "120"

    def _set_currency(nested: dict) -> None:
        nested["currency"] = "HKD"
        nested["instrument_ref"]["currency"] = "HKD"

    def _set_order_ns(nested: dict) -> None:
        nested["external_order_namespace"] = "ibkr.order"

    # Also test DTO attempting to erase an order_id present on raw_payload['execution_input'].
    erasing_order_dto = _standard_deal(
        external_execution_id="exec-r11-1",
        external_order_id=None,
        external_order_namespace=None,
        raw_payload_extra={"execution_input": copy.deepcopy(clean_dto.execution_input)},
    )

    bad_dtos = [
        ("price_9_99", _dto_with_nested_mut(_set_price)),
        ("quantity_5", _dto_with_nested_mut(_set_quantity)),
        ("order_other", _dto_with_nested_mut(_set_order)),
        ("side_buy", _dto_with_nested_mut(_set_side)),
        ("time_shift", _dto_with_nested_mut(_set_time)),
        ("strike_120", _dto_with_nested_mut(_set_strike)),
        ("currency_hkd", _dto_with_nested_mut(_set_currency)),
        ("order_ns_ibkr", _dto_with_nested_mut(_set_order_ns)),
        ("erase_nested_order", erasing_order_dto),
    ]

    # 1. Empty repos: every conflicting DTO must fail with zero writes on BOTH public facades.
    for label, bad_dto in bad_dtos:
        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(
            tmp_path / f"r11_1_empty_norm_{label}.sqlite3"
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_norm, bad_dto)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(
            tmp_path / f"r11_1_empty_broker_{label}.sqlite3"
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(
                repo_broker, bad_dto, persist_trade_event_fn=record_normalized_trade_event,
            )
        assert repo_broker.list_trade_events() == []

    # 2. Stored repo: clean DTO writes once, then all conflicting DTOs must be rejected on replay.
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r11_1_stored.sqlite3")
    assert record_normalized_trade_event(repo, clean_dto).created is True
    events_before = list(repo.list_trade_events())
    stored_row = events_before[0]

    for _label, bad_dto in bad_dtos:
        with pytest.raises(ValueError, match="trade_execution_"):
            verify_existing_normalized_open_replay(bad_dto, stored_row)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, bad_dto)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(
                repo, bad_dto, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == events_before

    # 3. Harmless diagnostic / canonical-equivalent nested differences must still pass both facades.
    diag_nested = copy.deepcopy(clean_dto.execution_input)
    diag_nested["price"] = "2.50"
    diag_nested["quantity"] = 1
    diag_nested["occurred_at_utc"] = str(clean_dto.execution_input["occurred_at_utc"]).replace("Z", "+00:00")
    diag_nested["evidence_refs"] = ["diag://harmless-ref"]
    diag_nested["source_time"] = "2026-09-17 10:30:00"
    diag_nested["source_timezone"] = "America/New_York"
    diag_nested["instrument_ref"]["source_code"] = "US.NVDA260918P95000"
    diag_nested["instrument_ref"]["source_security_type"] = "OPTION"
    diag_dto = _standard_deal(
        external_execution_id="exec-r11-1",
        external_order_id="order-std-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"execution_input": diag_nested},
    )
    assert record_normalized_trade_event(repo, diag_dto).created is False
    assert record_broker_trade_open(
        repo, diag_dto, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False

    # 4. Controlled late order enrichment: nested execution originally lacked order_id while DTO supplies authoritative order_id.
    repo_enrich = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r11_1_enrich.sqlite3")
    orderless_dto = _standard_deal(
        external_execution_id="exec-r11-1-enrich",
        external_order_id=None,
        external_order_namespace=None,
    )
    assert record_normalized_trade_event(repo_enrich, orderless_dto).created is True
    enriching_dto = _standard_deal(
        external_execution_id="exec-r11-1-enrich",
        external_order_id="order-late-1",
        external_order_namespace="futu.order",
        raw_payload_extra={"execution_input": copy.deepcopy(orderless_dto.execution_input)},
    )
    assert record_normalized_trade_event(repo_enrich, enriching_dto).created is False
    stored_enriched = repo_enrich.list_trade_events()[0]
    assert stored_enriched["raw_payload"]["order_id"] == "order-late-1"
    assert stored_enriched["raw_payload"]["execution_input"]["external_order_id"] == "order-late-1"
    assert record_broker_trade_open(
        repo_enrich, enriching_dto, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False


def test_r11_2_audited_time_correction_preserves_original_pre_repair_replay_idempotency(
    tmp_path: Path,
) -> None:
    """R11-2: after controlled opend_trade_time_correction.v1 on a historical event without execution_input (D1/O1, 2 contracts), replaying the exact original pre-repair request via both record_normalized_trade_event and record_broker_trade_open must return created=False while preserving corrected time/audit evidence, and any economic or wrong-date tampering must still be rejected."""
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import persist_manual_opend_trade_time_correction

    earlier_ms = 1_788_836_400_000
    later_ms = 1_788_836_405_000
    before_ms = later_ms + 60_000

    original_deal = _deal(
        deal_id="D1",
        order_id="O1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=2,
        price=2.5,
        strike=95.0,
        multiplier=100,
        multiplier_source=None,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=before_ms,
        raw_payload={
            "source_type": "broker_trade_event",
            "source": "api",
            "side": "sell",
            "futu_account_id": "1001",
            "order_id": "O1",
            "source_deal_id": "D1",
        },
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r11_2.sqlite3")
    assert record_normalized_trade_event(repo, original_deal).created is True
    # Before repair: both public write facades are idempotent on the original request.
    assert record_normalized_trade_event(repo, original_deal).created is False
    assert record_broker_trade_open(
        repo, original_deal, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False

    eid = repo.list_trade_events()[0]["event_id"]
    with repo._connect() as conn:
        row_json = conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)
        ).fetchone()[0]
        payload = json.loads(row_json)
        payload["raw_payload"]["opend_order_evidence"] = {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "multi_order_aggregate",
            "observed_at_ms": later_ms + 1000,
            "orders": [
                {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
                {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
            ],
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), eid),
        )
        conn.commit()

    receipt = persist_manual_opend_trade_time_correction(
        repo,
        target_event_id=eid,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r11_2_original_replay",
    )
    assert receipt["mode"] == "applied"
    stored_after_repair = list(repo.list_trade_events())
    assert int(stored_after_repair[0]["event_time_ms"]) == earlier_ms
    assert stored_after_repair[0]["raw_payload"]["trade_time_correction_provenance"]["before_trade_time_ms"] == before_ms

    # After repair: replaying the EXACT pre-repair original request must succeed idempotently on BOTH public write facades.
    assert record_normalized_trade_event(repo, original_deal).created is False
    broker_replay = record_broker_trade_open(
        repo, original_deal, persist_trade_event_fn=record_normalized_trade_event,
    )
    assert broker_replay.result.created is False
    assert broker_replay.fields["opened_at"] == earlier_ms
    assert repo.list_trade_events() == stored_after_repair

    # Tampered original requests (price, contracts, order_id, fee, wrong date != before_ms) must all be rejected on BOTH facades.
    tampered_deals = [
        _deal(
            deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=2,
            price=3.0, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms,
            raw_payload=dict(original_deal.raw_payload),
        ),
        _deal(
            deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=3,
            price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms,
            raw_payload=dict(original_deal.raw_payload),
        ),
        _deal(
            deal_id="D1", order_id="O999", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=2,
            price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms,
            raw_payload={**dict(original_deal.raw_payload), "order_id": "O999"},
        ),
        _deal(
            deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=2,
            price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms,
            raw_payload={**dict(original_deal.raw_payload), "fee_amount": "9.99"},
        ),
        _deal(
            deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=2,
            price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms - 1000,
            raw_payload=dict(original_deal.raw_payload),
        ),
        _deal(
            deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
            option_type="put", side="sell", position_effect="open", contracts=2,
            price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
            expiration_ymd="2026-09-18", currency="USD", trade_time_ms=earlier_ms + 1000,
            raw_payload=dict(original_deal.raw_payload),
        ),
    ]
    for bad_deal in tampered_deals:
        with pytest.raises(ValueError, match="trade event .*conflict"):
            record_normalized_trade_event(repo, bad_deal)
        with pytest.raises(ValueError, match="trade event .*conflict"):
            record_broker_trade_open(
                repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event,
            )
    assert repo.list_trade_events() == stored_after_repair


def test_r11_3_historical_aggregate_rejects_cross_order_deal_id_binding(
    tmp_path: Path,
) -> None:
    """R11-3: when a historical multi_order_aggregate event has known order_id=O1 and source_deal_id=D1 and evidence declares deal IDs, O1 itself must match D1 and no other order (O2 != O1) may claim D1; valid O1/D1+O2/D2 and all-omitted deal IDs must still pass."""
    import hashlib
    import json
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer import persist_trade_event_object
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )

    earlier_ms = 1_788_836_400_000
    later_ms = 1_788_836_405_000
    before_ms = later_ms + 60_000
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="NVDA",
        option_type="put", strike=95.0, expiration_ymd="2026-09-18",
    )

    def _seed(db_name: str, orders: list[dict]) -> tuple[ledger_repository.SQLiteOptionPositionsRepository, str]:
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        eid = "futu:lx:1001:D1"
        ev = TradeEvent(
            event_id=eid,
            event_type="open",
            event_time_ms=before_ms,
            contract_key=hist_key,
            contracts=2,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "side": "sell",
                "futu_account_id": "1001",
                "order_id": "O1",
                "source_deal_id": "D1",
                "external_event_key": eid,
                "opend_order_evidence": {
                    "schema_version": "opend_order_evidence.v1",
                    "provider": "opend",
                    "classification": "multi_order_aggregate",
                    "observed_at_ms": later_ms + 1000,
                    "orders": orders,
                },
            },
        )
        assert persist_trade_event_object(repo, ev).created is True
        return repo, eid

    bad_order_sets = [
        # Astra exact counterexample: O1 omits deal_id, O2 claims D1.
        [
            {"futu_account_id": "1001", "order_id": "O1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        # Variant: O1 omits deal_id, O2 claims deal_ids=["D1"].
        [
            {"futu_account_id": "1001", "order_id": "O1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_ids": ["D1"], "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        # Variant: O1 declares D1, but O2 ALSO claims D1 in deal_ids.
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "deal_ids": ["D2", "D1"], "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        # Variant: O1 omits deal_id, O2 declares D2 (no order binds O1 to D1).
        [
            {"futu_account_id": "1001", "order_id": "O1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
    ]

    orig_deal = _deal(
        deal_id="D1", order_id="O1", futu_account_id="1001", symbol="NVDA",
        option_type="put", side="sell", position_effect="open", contracts=2,
        price=2.5, strike=95.0, multiplier=100, multiplier_source=None,
        expiration_ymd="2026-09-18", currency="USD", trade_time_ms=before_ms,
        raw_payload={"source_type": "broker_trade_event", "source": "api", "side": "sell", "futu_account_id": "1001", "order_id": "O1", "source_deal_id": "D1"},
    )

    for idx, bad_orders in enumerate(bad_order_sets):
        repo_bad, eid = _seed(f"r11_3_bad_{idx}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*deal id"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r11_3_bad",
            )
        with pytest.raises(ValueError, match="OpenD.*deal id"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason="OpenD stored evidence: r11_3_bad",
            )
        assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

        # Even if a forged time correction provenance were present in storage, all replay surfaces must reject it.
        with repo_bad._connect() as conn:
            row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()[0]
            payload = json.loads(row_json)
            payload["event_time_ms"] = earlier_ms
            payload["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": _expected_opend_trade_time_correction_id(eid, before_ms, earlier_ms),
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged",
                "before_trade_time_ms": before_ms,
                "after_trade_time_ms": earlier_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": ["O1", "O2"],
                "evidence_observed_at_ms": later_ms + 1000,
                "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": later_ms + 2000,
            }
            conn.execute(
                "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, eid),
            )
            conn.commit()
        stored_bad = repo_bad.list_trade_events()[0]
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            verify_normalized_execution_replay(orig_deal, [stored_bad], ledger_rows=[stored_bad])
        with pytest.raises(ValueError, match="trade event conflict"):
            record_normalized_trade_event(repo_bad, orig_deal)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_broker_trade_open(
                repo_bad, orig_deal, persist_trade_event_fn=record_normalized_trade_event,
            )

    # Valid cases: (a) O1/D1 + O2/D2; (b) all orders omit deal IDs (legacy aggregate contract).
    valid_order_sets = [
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
        [
            {"futu_account_id": "1001", "order_id": "O1", "quantity": 1, "price": "2.500000", "trade_time_ms": earlier_ms},
            {"futu_account_id": "1001", "order_id": "O2", "quantity": 1, "price": "2.500000", "trade_time_ms": later_ms},
        ],
    ]
    for idx, good_orders in enumerate(valid_order_sets):
        repo_ok, eid = _seed(f"r11_3_ok_{idx}.sqlite3", good_orders)
        assert preview_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r11_3_ok",
        )["mode"] == "dry_run"
        assert persist_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r11_3_ok",
        )["mode"] == "applied"
        assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
        assert record_normalized_trade_event(repo_ok, orig_deal).created is False
        assert record_broker_trade_open(
            repo_ok, orig_deal, persist_trade_event_fn=record_normalized_trade_event,
        ).result.created is False


def test_r11_4_unprefixed_historical_combo_group_contradictory_snapshot_rejected_across_all_surfaces(
    tmp_path: Path,
) -> None:
    """R11-4: for a historical combo_yield lot with an unprefixed group ID (G-OLD), an adjust patch that redeclares G-OLD at top-level while declaring wheel-other in strategy_snapshot (or nested snapshots) must be rejected with zero writes across manual preview/single/batch/CLI-workflow and normalized single/batch, while legal unprefixed same-group redeclaration and pure economic edits continue to pass."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )
    from src.application.positions.workflows import execute_manual_adjust

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r11_4.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="9992.HK",
        option_type="put", strike=100.0, expiration_ymd="2026-09-29",
    )
    unprefixed_group = "G-OLD"
    base_ts = 1_788_750_000_000
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="r11-4-hist-open",
            event_type="open",
            event_time_ms=base_ts,
            contract_key=hist_key,
            contracts=1,
            price=2.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": unprefixed_group,
            },
        ),
    )
    lot = repo.list_position_lots()[0]
    hist_lot_id = lot["record_id"]
    hist_fields = dict(lot["fields"])
    events_before = list(repo.list_trade_events())

    contradictory_cases = [
        # Astra exact counterexample: top-level G-OLD + snapshot wheel-other.
        (
            unprefixed_group,
            {"strategy_group_id": "wheel-other"},
            {"strategy_group_id": unprefixed_group, "strategy_snapshot": {"strategy_group_id": "wheel-other"}},
        ),
        # Nested snapshot contradiction under unprefixed top-level G-OLD.
        (
            unprefixed_group,
            {"strategy_group_id": unprefixed_group, "open_strategy_snapshot": {"strategy_group_id": "wheel-other"}},
            {"strategy_group_id": unprefixed_group, "strategy_snapshot": {"strategy_group_id": unprefixed_group, "open_strategy_snapshot": {"strategy_group_id": "wheel-other"}}},
        ),
        # Snapshot-only contradictory non-prefixed strategy_group_id without top-level redeclaration.
        (
            None,
            {"strategy_group_id": "wheel-other"},
            {"strategy_snapshot": {"strategy_group_id": "wheel-other"}},
        ),
    ]

    for idx, (top_gid, snap, norm_patch) in enumerate(contradictory_cases):
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                contracts=None,
                strike=None,
                expiration_ymd=None,
                premium_per_share=None,
                opened_at_ms=None,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                fields=hist_fields,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjustments(
                repo,
                [
                    {
                        "record_id": hist_lot_id,
                        "fields": hist_fields,
                        "strategy_group_id": top_gid,
                        "strategy_snapshot": snap,
                    }
                ],
            )
        for dry_run in (True, False):
            with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
                execute_manual_adjust(
                    repo,
                    lot_id=hist_lot_id,
                    contracts=None,
                    strike=None,
                    expiration_ymd=None,
                    premium_per_share=None,
                    opened_at_ms=None,
                    strategy_group_id=top_gid,
                    strategy_snapshot=snap,
                    dry_run=dry_run,
                )
        norm_deal = _deal(
            deal_id=f"r11-4-norm-bad-{idx}",
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=base_ts + 10_000 + idx * 1000,
            raw_payload={"target_lot_id": hist_lot_id, "record_id": hist_lot_id, "patch": norm_patch},
        )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, norm_deal)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [norm_deal])

    # Normalized adjust clearing top-level strategy_group_id="" while snapshot re-asserts G-OLD must also be rejected.
    clear_vs_snap_deal = _deal(
        deal_id="r11-4-norm-bad-clear-vs-snap",
        futu_account_id="1001",
        symbol="9992.HK",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=1,
        price=2.5,
        strike=100.0,
        multiplier=100,
        expiration_ymd="2026-09-29",
        currency="HKD",
        trade_time_ms=base_ts + 25_000,
        raw_payload={
            "target_lot_id": hist_lot_id,
            "record_id": hist_lot_id,
            "patch": {"strategy_group_id": "", "strategy_snapshot": {"strategy_group_id": unprefixed_group}},
        },
    )
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        record_normalized_trade_event(repo, clear_vs_snap_deal)
    with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
        persist_normalized_trade_events_atomically(repo, [clear_vs_snap_deal])

    assert repo.list_trade_events() == events_before

    # Legal unprefixed G-OLD same-group redeclaration and pure economic adjustment must still succeed.
    ok_preview = preview_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        contracts=None,
        strike=None,
        expiration_ymd=None,
        premium_per_share=None,
        opened_at_ms=None,
        strategy_group_id=unprefixed_group,
        strategy_snapshot={"strategy_group_id": unprefixed_group},
    )
    assert ok_preview.ledger_preflight.status == "ok"
    ok_single = record_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        fields=hist_fields,
        strategy_group_id=unprefixed_group,
        strategy_snapshot={"strategy_group_id": unprefixed_group},
    )
    assert ok_single.result.created is True

    updated_fields = dict(repo.list_position_lots()[0]["fields"])
    ok_econ = record_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        fields=updated_fields,
        premium_per_share=3.0,
    )
    assert ok_econ.result.created is True

    ok_norm = record_normalized_trade_event(
        repo,
        _deal(
            deal_id="r11-4-norm-ok",
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=3.0,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=base_ts + 50_000,
            raw_payload={
                "target_lot_id": hist_lot_id,
                "record_id": hist_lot_id,
                "patch": {"strategy_group_id": unprefixed_group, "strategy_snapshot": {"strategy_group_id": unprefixed_group}},
            },
        ),
    )
    assert ok_norm.created is True


def test_r11_p3_native_futu_normalizer_reports_invalid_physical_account_type_and_conflict() -> None:
    """R11-P3: native Futu payload (code/qty/trd_side) with account='1001' + external_account_id=2002.0 (or bool / conflicting string) must record errors in execution_input['errors'] directly during normalize_trade_deal, matching the standard branch."""
    from src.application.trades.normalizer import normalize_trade_deal

    base_native = {
        "code": "US.NVDA260918P95000",
        "qty": 1,
        "trd_side": "SELL",
        "price": 2.5,
        "deal_id": "deal-r11-p3-1",
        "order_id": "order-r11-p3-1",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "broker_account_id": "futu-real-1001",
        "environment": "REAL",
        "multiplier": 100,
        "create_timestamp": 1789655400,
        "account": "1001",
    }
    mapping = {"1001": "lx"}

    bad_float = normalize_trade_deal(
        {**base_native, "external_account_id": 2002.0},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    assert "invalid:broker_account_ref.external_account_id:string_required" in bad_float.execution_input["errors"]
    assert bad_float.normalization_diagnostics["execution_input"]["errors"] == bad_float.execution_input["errors"]

    bad_bool = normalize_trade_deal(
        {**base_native, "external_account_id": True},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    assert "invalid:broker_account_ref.external_account_id:string_required" in bad_bool.execution_input["errors"]

    bad_conflict = normalize_trade_deal(
        {**base_native, "external_account_id": "2002"},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    assert "invalid:broker_account_ref:external_account_id_conflict" in bad_conflict.execution_input["errors"]

    valid_str = normalize_trade_deal(
        {**base_native, "external_account_id": "1001"},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    assert valid_str.execution_input["errors"] == []
    assert valid_str.internal_account == "lx"

    valid_int = normalize_trade_deal(
        {**base_native, "futu_account_id": 1001},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    assert valid_int.execution_input["errors"] == []
    assert valid_int.internal_account == "lx"


def test_r12_1_dual_standard_execution_top_level_vs_nested_economics_conflict_rejected(
    tmp_path: Path,
) -> None:
    """R12-1: when both top-level and nested execution_input carry full standard execution declarations with conflicting economics or identity (price, quantity, order_id, side, position_effect, currency, time, contract), normalize_trade_deal must record errors and both public write/replay surfaces must reject with zero writes; plain envelopes, identical dual declarations, and legal broker_deal_completion split allocations must continue to pass."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    base_exec = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {
            "broker_account_id": "futu-real-1001",
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": "NVDA",
            "market": "US",
            "currency": "USD",
            "option_type": "put",
            "strike": "95",
            "expiration_ymd": "2026-09-18",
            "multiplier": "100",
        },
        "data_type": "execution",
        "external_id_namespace": "futu.deal",
        "external_execution_id": "deal-r12-1",
        "external_order_namespace": "futu.order",
        "external_order_id": "order-r12-1",
        "side": "sell",
        "quantity": "1",
        "quantity_unit": "contract",
        "price": "2.5",
        "currency": "USD",
        "occurred_at_utc": "2026-09-17T14:30:00Z",
        "position_effect": "open",
    }
    mapping = {"1001": "lx"}

    conflict_mutations: list[tuple[str, dict]] = [
        # Astra exact counterexamples: price 9.99 vs 2.5, quantity 5 vs 1.
        ("price", {**copy.deepcopy(base_exec), "price": "9.99", "execution_input": copy.deepcopy(base_exec)}),
        ("quantity", {**copy.deepcopy(base_exec), "quantity": "5", "execution_input": copy.deepcopy(base_exec)}),
        ("order_id", {**copy.deepcopy(base_exec), "external_order_id": "order-other", "execution_input": copy.deepcopy(base_exec)}),
        ("side", {**copy.deepcopy(base_exec), "side": "buy", "execution_input": copy.deepcopy(base_exec)}),
        ("position_effect", {**copy.deepcopy(base_exec), "position_effect": "close", "execution_input": copy.deepcopy(base_exec)}),
        ("time", {**copy.deepcopy(base_exec), "occurred_at_utc": "2026-09-17T14:31:00Z", "execution_input": copy.deepcopy(base_exec)}),
        (
            "strike",
            {
                **copy.deepcopy(base_exec),
                "instrument_ref": {**base_exec["instrument_ref"], "strike": "100"},
                "execution_input": copy.deepcopy(base_exec),
            },
        ),
        (
            "currency",
            {
                **copy.deepcopy(base_exec),
                "currency": "HKD",
                "instrument_ref": {**base_exec["instrument_ref"], "currency": "HKD"},
                "execution_input": copy.deepcopy(base_exec),
            },
        ),
    ]

    for label, payload in conflict_mutations:
        deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert deal.execution_input["errors"], f"expected normalizer error for {label}"
        assert deal.normalization_diagnostics["execution_input"]["errors"] == deal.execution_input["errors"]

        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r12_1_norm_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_norm, deal)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r12_1_broker_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_broker, deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_broker.list_trade_events() == []

        # Even if a caller clears execution_input.errors to bypass normalizer diagnostics, ledger write/replay must still reject.
        bypassed_exec = {**deal.execution_input, "errors": []}
        bypassed_deal = _deal(
            deal_id="deal-r12-1",
            order_id="order-r12-1",
            futu_account_id="1001",
            internal_account="lx",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=deal.trade_time_ms,
            raw_payload=copy.deepcopy(payload),
            execution_input=bypassed_exec,
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_norm, bypassed_deal)
        assert repo_norm.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_broker, bypassed_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_broker.list_trade_events() == []

    # Legal controls: (1) identical dual declaration; (2) plain wrapper envelope; (3) legal split allocation with broker_deal_completion.
    identical_payload = {**copy.deepcopy(base_exec), "execution_input": copy.deepcopy(base_exec)}
    identical_deal = normalize_trade_deal(identical_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert identical_deal.execution_input["errors"] == []
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_1_ok.sqlite3")
    assert record_normalized_trade_event(repo_ok, identical_deal).created is True
    assert record_broker_trade_open(repo_ok, identical_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    # Replay against stored valid event with top-level price conflict must also be rejected.
    conflict_replay_deal = normalize_trade_deal(
        {**copy.deepcopy(base_exec), "price": "9.99", "execution_input": copy.deepcopy(base_exec)},
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    with pytest.raises(ValueError, match="trade_execution_"):
        record_normalized_trade_event(repo_ok, conflict_replay_deal)
    with pytest.raises(ValueError, match="trade_execution_"):
        record_broker_trade_open(repo_ok, conflict_replay_deal, persist_trade_event_fn=record_normalized_trade_event)

    plain_wrapper = {
        "source_deal_id": "deal-r12-1-wrap",
        "internal_account": "lx",
        "execution_input": {**copy.deepcopy(base_exec), "external_execution_id": "deal-r12-1-wrap"},
    }
    wrap_deal = normalize_trade_deal(plain_wrapper, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert wrap_deal.execution_input["errors"] == []
    assert record_normalized_trade_event(repo_ok, wrap_deal).created is True

    split_nested = {**copy.deepcopy(base_exec), "external_execution_id": "deal-r12-1-split", "quantity": "5"}
    split_payload = {
        **copy.deepcopy(split_nested),
        "quantity": "2",
        "broker_deal_completion": {
            "source_deal_id": "deal-r12-1-split",
            "expected_contracts": 5,
            "allocated_contracts": 2,
            "split_count": 2,
            "split_index": 1,
        },
        "execution_input": split_nested,
    }
    split_deal = normalize_trade_deal(split_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert split_deal.execution_input["errors"] == []


def test_r12_2_explicit_raw_position_effect_cannot_be_flipped_via_none_dto(
    tmp_path: Path,
) -> None:
    """R12-2: when raw_payload.execution_input declares an explicit position_effect ('close' or 'open'), clearing DTO.execution_input.position_effect to None must never allow the outer event to be recorded as the opposite direction (or silently erase the declared direction); raw position_effect=None must still permit legal cross-zero split allocations."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event

    trade_ts = 1_789_655_400_000

    def _base_exec(*, deal_id: str, effect: str | None, quantity: str = "1") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": quantity,
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": effect,
            "errors": [],
        }

    # Astra exact counterexample: raw explicit close + DTO None + outer open.
    raw_close = _base_exec(deal_id="deal-r12-2-close-to-open", effect="close")
    dto_none_for_close = _base_exec(deal_id="deal-r12-2-close-to-open", effect=None)
    bad_close_as_open = _deal(
        deal_id="deal-r12-2-close-to-open",
        order_id="order-deal-r12-2-close-to-open",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts,
        raw_payload={"execution_input": copy.deepcopy(raw_close), "source_deal_id": "deal-r12-2-close-to-open"},
        execution_input=copy.deepcopy(dto_none_for_close),
    )

    repo_a = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_2_a.sqlite3")
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_a, bad_close_as_open)
    assert repo_a.list_trade_events() == []

    repo_b = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_2_b.sqlite3")
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_b, bad_close_as_open, persist_trade_event_fn=record_normalized_trade_event)
    assert repo_b.list_trade_events() == []

    # Symmetric counterexample: raw explicit open + DTO None + outer close.
    raw_open = _base_exec(deal_id="deal-r12-2-open-to-close", effect="open")
    dto_none_for_open = _base_exec(deal_id="deal-r12-2-open-to-close", effect=None)
    bad_open_as_close = _deal(
        deal_id="deal-r12-2-open-to-close",
        order_id="order-deal-r12-2-open-to-close",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="close",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts,
        raw_payload={"execution_input": copy.deepcopy(raw_open), "source_deal_id": "deal-r12-2-open-to-close"},
        execution_input=copy.deepcopy(dto_none_for_open),
    )
    repo_c = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_2_c.sqlite3")
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_c, bad_open_as_close)
    assert repo_c.list_trade_events() == []

    # Replay rejection when a valid open exists and a flipped/erased DTO replays it.
    valid_open_exec = _base_exec(deal_id="deal-r12-2-replay", effect="open")
    valid_open_deal = _deal(
        deal_id="deal-r12-2-replay",
        order_id="order-deal-r12-2-replay",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts,
        raw_payload={"execution_input": copy.deepcopy(valid_open_exec), "source_deal_id": "deal-r12-2-replay"},
        execution_input=copy.deepcopy(valid_open_exec),
    )
    repo_replay = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_2_replay.sqlite3")
    assert record_normalized_trade_event(repo_replay, valid_open_deal).created is True
    flipped_replay = _deal(
        deal_id="deal-r12-2-replay",
        order_id="order-deal-r12-2-replay",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts,
        raw_payload={"execution_input": _base_exec(deal_id="deal-r12-2-replay", effect="close"), "source_deal_id": "deal-r12-2-replay"},
        execution_input=_base_exec(deal_id="deal-r12-2-replay", effect=None),
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_replay, flipped_replay)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_replay, flipped_replay, persist_trade_event_fn=record_normalized_trade_event)

    # Legal control: raw position_effect=None + DTO None allows a real cross-zero split (close 1 + open 1 atomically).
    from src.application.ledger.option_allocation import allocate_broker_option_execution

    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_2_ok.sqlite3")
    seed_long_exec = {**_base_exec(deal_id="deal-r12-2-seed-long", effect="open", quantity="1"), "side": "buy", "occurred_at_utc": "2026-09-17T14:00:00Z"}
    seed_long_deal = _deal(
        deal_id="deal-r12-2-seed-long",
        order_id="order-deal-r12-2-seed-long",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="buy",
        position_effect="open",
        contracts=1,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts - 1_800_000,
        raw_payload={"execution_input": copy.deepcopy(seed_long_exec), "source_deal_id": "deal-r12-2-seed-long"},
        execution_input=copy.deepcopy(seed_long_exec),
    )
    assert record_normalized_trade_event(repo_ok, seed_long_deal).created is True

    unscoped_exec = _base_exec(deal_id="deal-r12-2-cross-zero", effect=None, quantity="2")
    unscoped_cross_zero_deal = _deal(
        deal_id="deal-r12-2-cross-zero",
        order_id="order-deal-r12-2-cross-zero",
        futu_account_id="1001",
        internal_account="lx",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect=None,
        contracts=2,
        price=2.5,
        strike=95.0,
        multiplier=100,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=trade_ts,
        raw_payload={"execution_input": copy.deepcopy(unscoped_exec), "source_deal_id": "deal-r12-2-cross-zero"},
        execution_input=copy.deepcopy(unscoped_exec),
    )
    ops = allocate_broker_option_execution(repo_ok, unscoped_cross_zero_deal, apply_changes=True)
    assert [op.action for op in ops] == ["sell_close", "sell_open"]
    assert all(op.result.created is True for op in ops)


def test_r12_3_manual_historical_open_replays_cleanly_after_audited_trade_time_correction(
    tmp_path: Path,
) -> None:
    """R12-3: a historical source='manual' open event carrying only internal account 'lx' and O1/D1 (physical account 1001 only in opend_order_evidence) must replay identically as created=False through both persist_trade_event_object and persist_trade_event_objects_atomically after controlled trade-time correction is applied; tampered price/qty/date and broker events missing own physical account must still be rejected."""
    from dataclasses import replace
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer import (
        persist_trade_event_object,
        persist_trade_event_objects_atomically,
    )

    earlier_ms = 1_788_836_400_000
    before_ms = earlier_ms + 60_000
    hist_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )
    manual_ev = TradeEvent(
        event_id="manual-hist-open-r12-3",
        event_type="open",
        event_time_ms=before_ms,
        contract_key=hist_key,
        contracts=1,
        price=2.5,
        currency="USD",
        multiplier=100,
        source="manual",
        raw_payload={
            "side": "sell",
            "order_id": "O1",
            "source_deal_id": "D1",
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "order_id": "O1",
                        "deal_id": "D1",
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": earlier_ms,
                    }
                ],
            },
        },
    )

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_3_manual.sqlite3")
    assert persist_trade_event_object(repo, manual_ev).created is True
    assert persist_trade_event_object(repo, manual_ev).created is False
    assert persist_trade_event_objects_atomically(repo, [manual_ev])[0].created is False

    preview = preview_manual_opend_trade_time_correction(
        repo,
        target_event_id=manual_ev.event_id,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: manual historical open",
    )
    assert preview["mode"] == "dry_run"
    applied = persist_manual_opend_trade_time_correction(
        repo,
        target_event_id=manual_ev.event_id,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: manual historical open",
    )
    assert applied["mode"] == "applied"
    stored_after = repo.list_trade_events()
    assert int(stored_after[0]["event_time_ms"]) == earlier_ms

    # Both single and atomic batch object persistence replays of the exact original TradeEvent must succeed with created=False.
    assert persist_trade_event_object(repo, manual_ev).created is False
    assert persist_trade_event_objects_atomically(repo, [manual_ev])[0].created is False
    assert repo.list_trade_events() == stored_after

    # Tampered price, quantity, or wrong date must still be rejected.
    for bad_ev in (
        replace(manual_ev, price=2.6),
        replace(manual_ev, contracts=2),
        replace(manual_ev, event_time_ms=before_ms - 1000),
        replace(manual_ev, event_time_ms=earlier_ms + 1000),
    ):
        with pytest.raises(ValueError, match="trade event .*conflict"):
            persist_trade_event_object(repo, bad_ev)
        with pytest.raises(ValueError, match="trade event .*conflict"):
            persist_trade_event_objects_atomically(repo, [bad_ev])
    assert repo.list_trade_events() == stored_after

    # Standard broker event (source='opend_push') missing its own physical account must still be strictly rejected.
    repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_3_broker_missing_acc.sqlite3")
    broker_missing_acc = replace(
        manual_ev,
        event_id="broker-missing-phys-r12-3",
        source="opend_push",
        raw_payload={**manual_ev.raw_payload, "source_type": "broker_trade_event"},
    )
    assert persist_trade_event_object(repo_broker, broker_missing_acc).created is True
    with pytest.raises(ValueError, match="physical account"):
        preview_manual_opend_trade_time_correction(
            repo_broker,
            target_event_id=broker_missing_acc.event_id,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: broker missing physical account",
        )


def test_r12_4_opend_evidence_rejects_duplicate_non_target_deal_id_across_orders(
    tmp_path: Path,
) -> None:
    """R12-4: in OpenD multi-order evidence, every explicit deal ID (including non-target deals across scalar/list fields) must belong to at most one order within the same physical account and namespace, and deal_ids within an order must not contain duplicates; O1/D1+O2/D2+O3/D2 must be rejected on preview, apply, and replay while O1/D1+O2/D2+O3/D3 passes."""
    import hashlib
    import json
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer import persist_trade_event_object
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )

    t_o3 = 1_788_836_390_000
    t_o1 = 1_788_836_400_000
    t_o2 = 1_788_836_405_000
    before_ms = t_o2 + 60_000
    hist_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="NVDA",
        option_type="put",
        strike=95.0,
        expiration_ymd="2026-09-18",
    )

    def _seed(db_name: str, orders: list[dict]) -> tuple[ledger_repository.SQLiteOptionPositionsRepository, str]:
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        eid = "futu:lx:1001:D1"
        ev = TradeEvent(
            event_id=eid,
            event_type="open",
            event_time_ms=before_ms,
            contract_key=hist_key,
            contracts=3,
            price=2.5,
            currency="USD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "side": "sell",
                "futu_account_id": "1001",
                "order_id": "O1",
                "source_deal_id": "D1",
                "external_event_key": eid,
                "opend_order_evidence": {
                    "schema_version": "opend_order_evidence.v1",
                    "provider": "opend",
                    "classification": "multi_order_aggregate",
                    "observed_at_ms": t_o2 + 1000,
                    "orders": orders,
                },
            },
        )
        assert persist_trade_event_object(repo, ev).created is True
        return repo, eid

    orig_deal = _deal(
        deal_id="D1",
        order_id="O1",
        futu_account_id="1001",
        symbol="NVDA",
        option_type="put",
        side="sell",
        position_effect="open",
        contracts=3,
        price=2.5,
        strike=95.0,
        multiplier=100,
        multiplier_source=None,
        expiration_ymd="2026-09-18",
        currency="USD",
        trade_time_ms=before_ms,
        raw_payload={
            "source_type": "broker_trade_event",
            "source": "api",
            "side": "sell",
            "futu_account_id": "1001",
            "order_id": "O1",
            "source_deal_id": "D1",
        },
    )

    bad_order_sets = [
        # Astra exact counterexample: O1/D1, O2/D2, O3/D2 (O3 earliest).
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o1},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o2},
            {"futu_account_id": "1001", "order_id": "O3", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o3},
        ],
        # Variant: O2 scalar deal_id D2 vs O3 list deal_ids ["D2"].
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o1},
            {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o2},
            {"futu_account_id": "1001", "order_id": "O3", "deal_ids": ["D2"], "quantity": 1, "price": "2.500000", "trade_time_ms": t_o3},
        ],
        # Variant: O2 dealID D2 vs O3 external_execution_id D2.
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o1},
            {"futu_account_id": "1001", "order_id": "O2", "dealID": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o2},
            {"futu_account_id": "1001", "order_id": "O3", "external_execution_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o3},
        ],
        # Variant: duplicate deal_ids inside a single order.
        [
            {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o1},
            {"futu_account_id": "1001", "order_id": "O2", "deal_ids": ["D2", "D2"], "quantity": 2, "price": "2.500000", "trade_time_ms": t_o3},
        ],
    ]

    for idx, bad_orders in enumerate(bad_order_sets):
        repo_bad, eid = _seed(f"r12_4_bad_{idx}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*deal.?id"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": t_o3},
                repair_reason="OpenD stored evidence: r12_4_bad",
            )
        with pytest.raises(ValueError, match="OpenD.*deal.?id"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": t_o3},
                repair_reason="OpenD stored evidence: r12_4_bad",
            )
        assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

        # Forged provenance in storage must also fail on replay surfaces.
        with repo_bad._connect() as conn:
            row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()[0]
            payload = json.loads(row_json)
            payload["event_time_ms"] = t_o3
            payload["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": _expected_opend_trade_time_correction_id(eid, before_ms, t_o3),
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged",
                "before_trade_time_ms": before_ms,
                "after_trade_time_ms": t_o3,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": sorted(o["order_id"] for o in bad_orders),
                "evidence_observed_at_ms": t_o2 + 1000,
                "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": t_o2 + 2000,
            }
            conn.execute(
                "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), t_o3, eid),
            )
            conn.commit()
        stored_bad = repo_bad.list_trade_events()[0]
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            verify_normalized_execution_replay(orig_deal, [stored_bad], ledger_rows=[stored_bad])
        with pytest.raises(ValueError, match="trade event conflict"):
            record_normalized_trade_event(repo_bad, orig_deal)
        with pytest.raises(ValueError, match="trade event conflict"):
            record_broker_trade_open(repo_bad, orig_deal, persist_trade_event_fn=record_normalized_trade_event)

    # Valid control: O1/D1 + O2/D2 + O3/D3 (O3 earliest).
    good_orders = [
        {"futu_account_id": "1001", "order_id": "O1", "deal_id": "D1", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o1},
        {"futu_account_id": "1001", "order_id": "O2", "deal_id": "D2", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o2},
        {"futu_account_id": "1001", "order_id": "O3", "deal_id": "D3", "quantity": 1, "price": "2.500000", "trade_time_ms": t_o3},
    ]
    repo_ok, eid = _seed("r12_4_ok.sqlite3", good_orders)
    assert preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid,
        overrides={"trade_time_ms": t_o3},
        repair_reason="OpenD stored evidence: r12_4_ok",
    )["mode"] == "dry_run"
    assert persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid,
        overrides={"trade_time_ms": t_o3},
        repair_reason="OpenD stored evidence: r12_4_ok",
    )["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == t_o3
    assert record_normalized_trade_event(repo_ok, orig_deal).created is False
    assert record_broker_trade_open(
        repo_ok, orig_deal, persist_trade_event_fn=record_normalized_trade_event,
    ).result.created is False


def test_r12_5_explicit_null_combo_clear_vs_snapshot_reassertion_rejected_across_surfaces(
    tmp_path: Path,
) -> None:
    """R12-5: clearing a historical combo_yield semantic field with explicit null (None) at top-level while any snapshot re-asserts a non-empty old value (or symmetrically top-level re-asserts old value while snapshot explicitly clears with null/empty) must be rejected with zero writes across normalized single/batch and manual preview/single/batch/CLI surfaces; pure null clear and legal same-group redeclaration must still pass."""
    import pytest

    from domain.domain.ledger.events import TradeEvent
    from domain.domain.ledger.identity import ContractKey
    from src.application.ledger.api import (
        preview_manual_position_adjust,
        record_manual_position_adjust,
        record_manual_position_adjustments,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import (
        persist_normalized_trade_events_atomically,
        persist_trade_event_object,
    )
    from src.application.positions.workflows import execute_manual_adjust

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r12_5.sqlite3")
    hist_key = ContractKey.from_values(
        broker="富途",
        account="lx",
        underlying_symbol="9992.HK",
        option_type="put",
        strike=100.0,
        expiration_ymd="2026-09-29",
    )
    unprefixed_group = "G-OLD"
    base_ts = 1_788_750_000_000
    persist_trade_event_object(
        repo,
        TradeEvent(
            event_id="r12-5-hist-open",
            event_type="open",
            event_time_ms=base_ts,
            contract_key=hist_key,
            contracts=1,
            price=2.5,
            currency="HKD",
            multiplier=100,
            source="opend_push",
            raw_payload={
                "side": "sell",
                "strategy": "combo_yield",
                "leg_role": "funding_put",
                "strategy_group_id": unprefixed_group,
                "pair_intent_id": "P-OLD",
            },
        ),
    )
    lot = repo.list_position_lots()[0]
    hist_lot_id = lot["record_id"]
    hist_fields = dict(lot["fields"])
    events_before = list(repo.list_trade_events())

    # Normalized single & atomic batch: explicit None clear vs snapshot re-assertion (plus reverse & nested snapshot & other semantic fields).
    bad_norm_patches = [
        # Astra exact counterexample: top-level strategy_group_id=None + snapshot G-OLD.
        {"strategy_group_id": None, "strategy_snapshot": {"strategy_group_id": unprefixed_group}},
        # Nested snapshot re-assertion under top-level None clear.
        {"strategy_group_id": None, "strategy_snapshot": {"open_strategy_snapshot": {"strategy_group_id": unprefixed_group}}},
        # Reverse symmetry: top-level re-asserts G-OLD while snapshot explicitly clears with None / empty.
        {"strategy_group_id": unprefixed_group, "strategy_snapshot": {"strategy_group_id": None}},
        {"strategy_group_id": unprefixed_group, "strategy_snapshot": {"strategy_group_id": ""}},
        # Snapshot vs nested snapshot contradiction (None vs G-OLD).
        {"strategy_snapshot": {"strategy_group_id": None, "open_strategy_snapshot": {"strategy_group_id": unprefixed_group}}},
        # Other _COMBO_RELATION_SEMANTIC_FIELDS explicit None vs snapshot re-assertion.
        {"leg_role": None, "strategy_snapshot": {"leg_role": "funding_put"}},
        {"pair_intent_id": None, "strategy_snapshot": {"pair_intent_id": "P-OLD"}},
        {"strategy": None, "strategy_snapshot": {"strategy": "combo_yield"}},
        {"yield_enhancement_mode": None, "strategy_snapshot": {"yield_enhancement_mode": "csp_lc"}},
    ]
    for idx, bad_patch in enumerate(bad_norm_patches):
        norm_deal = _deal(
            deal_id=f"r12-5-norm-bad-{idx}",
            futu_account_id="1001",
            symbol="9992.HK",
            option_type="put",
            side="sell",
            position_effect="adjust",
            contracts=1,
            price=2.5,
            strike=100.0,
            multiplier=100,
            expiration_ymd="2026-09-29",
            currency="HKD",
            trade_time_ms=base_ts + 10_000 + idx * 1000,
            raw_payload={"target_lot_id": hist_lot_id, "record_id": hist_lot_id, "patch": bad_patch},
        )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_normalized_trade_event(repo, norm_deal)
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            persist_normalized_trade_events_atomically(repo, [norm_deal])

    # Manual preview / single / batch / CLI workflow surfaces: contradictory top-level vs snapshot None/empty clear.
    manual_bad_cases = [
        (unprefixed_group, {"strategy_group_id": None}),
        (unprefixed_group, {"strategy_group_id": ""}),
        (None, {"strategy_group_id": None, "open_strategy_snapshot": {"strategy_group_id": unprefixed_group}}),
    ]
    for top_gid, snap in manual_bad_cases:
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            preview_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                contracts=None,
                strike=None,
                expiration_ymd=None,
                premium_per_share=None,
                opened_at_ms=None,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjust(
                repo,
                lot_id=hist_lot_id,
                fields=hist_fields,
                strategy_group_id=top_gid,
                strategy_snapshot=snap,
            )
        with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
            record_manual_position_adjustments(
                repo,
                [
                    {
                        "record_id": hist_lot_id,
                        "fields": hist_fields,
                        "strategy_group_id": top_gid,
                        "strategy_snapshot": snap,
                    }
                ],
            )
        for dry_run in (True, False):
            with pytest.raises(ValueError, match="strategy=combo_yield has been retired"):
                execute_manual_adjust(
                    repo,
                    lot_id=hist_lot_id,
                    contracts=None,
                    strike=None,
                    expiration_ymd=None,
                    premium_per_share=None,
                    opened_at_ms=None,
                    strategy_group_id=top_gid,
                    strategy_snapshot=snap,
                    dry_run=dry_run,
                )

    assert repo.list_trade_events() == events_before

    # Legal controls: (a) same-group redeclaration passes; (b) pure None clear passes without re-asserting old group in snapshot.
    from src.application.ledger.writer_common import lot_strategy_metadata_from_trade_events

    assert record_manual_position_adjust(
        repo,
        lot_id=hist_lot_id,
        fields=hist_fields,
        strategy_group_id=unprefixed_group,
        strategy_snapshot={"strategy_group_id": unprefixed_group},
    ).result.created is True
    events_after_reassert = repo.list_trade_events()
    assert lot_strategy_metadata_from_trade_events(events_after_reassert)[hist_lot_id].get("strategy_group_id") == unprefixed_group
    reassert_ts = max(int(row["event_time_ms"]) for row in events_after_reassert)

    pure_clear_deal = _deal(
        deal_id="r12-5-norm-pure-null-clear",
        futu_account_id="1001",
        symbol="9992.HK",
        option_type="put",
        side="sell",
        position_effect="adjust",
        contracts=1,
        price=2.5,
        strike=100.0,
        multiplier=100,
        expiration_ymd="2026-09-29",
        currency="HKD",
        trade_time_ms=max(base_ts + 40_000, reassert_ts + 1_000),
        raw_payload={
            "target_lot_id": hist_lot_id,
            "record_id": hist_lot_id,
            "patch": {"strategy_group_id": None, "strategy_snapshot": {"strategy_group_id": None}},
        },
    )
    assert record_normalized_trade_event(repo, pure_clear_deal).created is True
    final_strategy_meta = lot_strategy_metadata_from_trade_events(repo.list_trade_events()).get(hist_lot_id, {})
    assert final_strategy_meta.get("strategy_group_id") in (None, "")


def test_r13_1_partial_standard_wrapper_and_derived_side_accepted_while_conflicts_rejected(
    tmp_path: Path,
) -> None:
    """R13-1: partial outer wrappers around a full execution_input (e.g. repeating only broker_account_ref, or broker_account_ref + matching price, or matching partial instrument_ref) must never be misclassified as full independent standard declarations—even after write-time derivation adds `side` to raw_payload; explicit field conflicts in partial wrappers must still be rejected with zero writes."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    def _base_exec(deal_id: str) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    mapping = {"1001": "lx"}

    # Astra exact counterexamples + partial wrapper positive controls.
    valid_partial_wrappers = [
        (
            "account_ref_and_price",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-a")["broker_account_ref"]),
                "price": 2.5,
                "execution_input": _base_exec("deal-r13-1-a"),
            },
        ),
        (
            "account_ref_only_derived_side",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-b")["broker_account_ref"]),
                "execution_input": _base_exec("deal-r13-1-b"),
            },
        ),
        (
            "partial_instrument_ref_matching",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-c")["broker_account_ref"]),
                "instrument_ref": {"symbol": "NVDA", "strike": "95"},
                "execution_input": _base_exec("deal-r13-1-c"),
            },
        ),
    ]

    for label, payload in valid_partial_wrappers:
        deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert deal.execution_input["errors"] == [], f"unexpected errors for {label}: {deal.execution_input['errors']}"

        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_1_norm_{label}.sqlite3")
        assert record_normalized_trade_event(repo_norm, deal).created is True
        assert record_normalized_trade_event(repo_norm, deal).created is False

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_1_broker_{label}.sqlite3")
        assert record_broker_trade_open(
            repo_broker, deal, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is True
        assert record_broker_trade_open(
            repo_broker, deal, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False

    # Explicit conflicts in partial wrappers must still be rejected with zero writes on both entry points.
    conflict_partials = [
        (
            "price_conflict",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-bad-price")["broker_account_ref"]),
                "price": 9.99,
                "execution_input": _base_exec("deal-r13-1-bad-price"),
            },
        ),
        (
            "side_conflict",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-bad-side")["broker_account_ref"]),
                "side": "buy",
                "execution_input": _base_exec("deal-r13-1-bad-side"),
            },
        ),
        (
            "quantity_conflict",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r13-1-bad-qty")["broker_account_ref"]),
                "quantity": "5",
                "execution_input": _base_exec("deal-r13-1-bad-qty"),
            },
        ),
        (
            "instrument_strike_conflict",
            {
                "instrument_ref": {"strike": "100"},
                "execution_input": _base_exec("deal-r13-1-bad-strike"),
            },
        ),
        (
            "external_execution_id_conflict",
            {
                "external_execution_id": "deal-other",
                "execution_input": _base_exec("deal-r13-1-bad-eid"),
            },
        ),
        (
            "full_dual_external_id_namespace_conflict",
            {
                **_base_exec("deal-r13-1-bad-ns"),
                "external_id_namespace": "other.deal",
                "execution_input": _base_exec("deal-r13-1-bad-ns"),
            },
        ),
        (
            "quantity_unit_conflict",
            {
                "quantity_unit": "share",
                "execution_input": _base_exec("deal-r13-1-bad-unit"),
            },
        ),
        (
            "data_type_conflict",
            {
                "data_type": "order_summary",
                "execution_input": _base_exec("deal-r13-1-bad-dtype"),
            },
        ),
    ]

    for label, payload in conflict_partials:
        deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert deal.execution_input["errors"], f"expected normalizer error for {label}"
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_1_bad_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_bad, deal)
        assert repo_bad.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_bad, deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_bad.list_trade_events() == []

        # Bypass normalizer diagnostics to verify writer boundary independently rejects.
        bypassed = _deal(
            deal_id=payload["execution_input"]["external_execution_id"],
            order_id=payload["execution_input"]["external_order_id"],
            futu_account_id="1001",
            internal_account="lx",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=deal.trade_time_ms,
            raw_payload=copy.deepcopy(payload),
            execution_input={**deal.execution_input, "errors": []},
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_bad, bypassed)
        assert repo_bad.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_bad, bypassed, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_bad.list_trade_events() == []


def test_r13_2_quantity_aliases_qty_and_contracts_conflicts_rejected_across_wrappers(
    tmp_path: Path,
) -> None:
    """R13-2: outer wrappers declaring conflicting quantity aliases (`qty`, `contracts`, or self-contradictory `quantity` + `qty`/`contracts`) without legal broker_deal_completion split metadata must fail normalization and be rejected with zero writes on both public entry points (first write and replay); consistent aliases and legal split allocations must pass."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    def _base_exec(deal_id: str, qty: str = "1") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": qty,
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    mapping = {"1001": "lx"}

    conflict_cases = [
        ("plain_qty_5", {"qty": 5, "execution_input": _base_exec("deal-r13-2-qty")}),
        ("plain_contracts_5", {"contracts": 5, "execution_input": _base_exec("deal-r13-2-contracts")}),
        ("self_contradictory_quantity_1_qty_5", {"quantity": "1", "qty": 5, "execution_input": _base_exec("deal-r13-2-mixed")}),
        ("self_contradictory_quantity_1_contracts_5", {"quantity": "1", "contracts": 5, "execution_input": _base_exec("deal-r13-2-mixed2")}),
        ("full_dual_with_qty_5", {**_base_exec("deal-r13-2-full-qty"), "qty": 5, "execution_input": _base_exec("deal-r13-2-full-qty")}),
        ("full_dual_with_contracts_5", {**_base_exec("deal-r13-2-full-contracts"), "contracts": 5, "execution_input": _base_exec("deal-r13-2-full-contracts")}),
    ]

    for label, payload in conflict_cases:
        deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert deal.execution_input["errors"], f"expected normalizer error for {label}"

        repo_norm = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_2_norm_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_norm, deal)
        assert repo_norm.list_trade_events() == []

        repo_broker = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_2_broker_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_broker, deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_broker.list_trade_events() == []

        # Also verify writer rejects even when normalizer errors are stripped.
        bypassed = _deal(
            deal_id=payload["execution_input"]["external_execution_id"],
            order_id=payload["execution_input"]["external_order_id"],
            futu_account_id="1001",
            internal_account="lx",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=deal.trade_time_ms,
            raw_payload=copy.deepcopy(payload),
            execution_input={**deal.execution_input, "errors": []},
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_norm, bypassed)
        assert repo_norm.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_broker, bypassed, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_broker.list_trade_events() == []

    # Legal consistent aliases pass on first write and replay; conflicting alias replay against stored row is rejected.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r13_2_ok.sqlite3")
    valid_deal_id = "deal-r13-2-ok"
    valid_alias_payload = {
        "quantity": "1",
        "qty": 1,
        "contracts": 1,
        "execution_input": _base_exec(valid_deal_id, qty="1"),
    }
    valid_deal = normalize_trade_deal(valid_alias_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert valid_deal.execution_input["errors"] == []
    assert record_normalized_trade_event(repo_ok, valid_deal).created is True
    assert record_broker_trade_open(repo_ok, valid_deal, persist_trade_event_fn=record_normalized_trade_event).result.created is False

    for bad_replay_extra in ({"qty": 5}, {"contracts": 5}, {"quantity": "1", "qty": 5}):
        bad_replay = normalize_trade_deal(
            {**bad_replay_extra, "execution_input": _base_exec(valid_deal_id, qty="1")},
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        assert bad_replay.execution_input["errors"]
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_ok, bad_replay)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_ok, bad_replay, persist_trade_event_fn=record_normalized_trade_event)

    # Legal split allocation with qty/contracts matching broker_deal_completion passes.
    for alias_key in ("qty", "contracts", "quantity"):
        split_nested = _base_exec(f"deal-r13-2-split-{alias_key}", qty="5")
        split_payload = {
            alias_key: 2,
            "broker_deal_completion": {
                "source_deal_id": split_nested["external_execution_id"],
                "expected_contracts": 5,
                "allocated_contracts": 2,
                "split_count": 2,
                "split_index": 1,
            },
            "execution_input": split_nested,
        }
        split_deal = normalize_trade_deal(split_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert split_deal.execution_input["errors"] == [], f"unexpected errors for split {alias_key}: {split_deal.execution_input['errors']}"


def test_r13_3_unidirectional_late_order_enrichment_allowed_in_normalizer_and_writer(
    tmp_path: Path,
) -> None:
    """R13-3: saving a no-order standard execution and re-submitting it with top-level retaining empty order fields while nested execution_input enriches external_order_id + external_order_namespace must normalize cleanly and complete controlled CAS enrichment with created=False on both public entry points; erasing, swapping, or cross-namespace order conflicts must still be rejected."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}

    def _base_exec(deal_id: str, *, order_ns: str | None = None, order_id: str | None = None) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": order_ns,
            "external_order_id": order_id,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    # Test both public entry points independently.
    for mode in ("normalized", "broker_open"):
        deal_id = f"deal-r13-3-{mode}"
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_3_{mode}.sqlite3")
        initial_payload = _base_exec(deal_id, order_ns=None, order_id=None)
        initial_deal = normalize_trade_deal(initial_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert initial_deal.execution_input["errors"] == []
        if mode == "normalized":
            assert record_normalized_trade_event(repo, initial_deal).created is True
        else:
            assert record_broker_trade_open(
                repo, initial_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is True
        assert repo.list_trade_events()[0]["raw_payload"]["execution_input"]["external_order_id"] is None

        # Astra exact counterexample: top-level keeps empty order, nested enriches order_id + namespace.
        enriched_nested = _base_exec(deal_id, order_ns="futu.order", order_id="order-r13-3-late")
        late_enrich_payload = {
            **copy.deepcopy(initial_payload),
            "execution_input": copy.deepcopy(enriched_nested),
        }
        late_deal = normalize_trade_deal(late_enrich_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert late_deal.execution_input["errors"] == [], f"unexpected errors: {late_deal.execution_input['errors']}"
        assert late_deal.order_id == "order-r13-3-late"

        if mode == "normalized":
            assert record_normalized_trade_event(repo, late_deal).created is False
        else:
            assert record_broker_trade_open(
                repo, late_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is False

        stored = repo.list_trade_events()[0]
        assert stored["raw_payload"].get("order_id") == "order-r13-3-late"
        assert stored["raw_payload"]["execution_input"]["external_order_id"] == "order-r13-3-late"
        assert stored["raw_payload"]["execution_input"]["external_order_namespace"] == "futu.order"

        # Replaying again stays idempotent with created=False.
        assert record_normalized_trade_event(repo, late_deal).created is False
        assert record_broker_trade_open(
            repo, late_deal, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False

    # Forbidden directions: erasing order, swapping order, cross-namespace conflict.
    forbidden_cases = [
        (
            "erase_order",
            {
                **_base_exec("deal-r13-3-erase", order_ns="futu.order", order_id="order-1"),
                "execution_input": _base_exec("deal-r13-3-erase", order_ns=None, order_id=None),
            },
        ),
        (
            "swap_order",
            {
                **_base_exec("deal-r13-3-swap", order_ns="futu.order", order_id="order-1"),
                "execution_input": _base_exec("deal-r13-3-swap", order_ns="futu.order", order_id="order-2"),
            },
        ),
        (
            "cross_namespace",
            {
                **_base_exec("deal-r13-3-ns", order_ns="other.order", order_id="order-1"),
                "execution_input": _base_exec("deal-r13-3-ns", order_ns="futu.order", order_id="order-1"),
            },
        ),
        (
            "partial_wrapper_erase_order",
            {
                "external_order_id": "order-1",
                "execution_input": _base_exec("deal-r13-3-partial-erase", order_ns=None, order_id=None),
            },
        ),
    ]
    for label, bad_payload in forbidden_cases:
        bad_deal = normalize_trade_deal(bad_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert bad_deal.execution_input["errors"], f"expected normalizer error for {label}"
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r13_3_bad_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_bad, bad_deal)
        assert repo_bad.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_bad, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_bad.list_trade_events() == []


def test_r13_4_opend_trade_time_evidence_binds_deal_identity_by_physical_account_and_namespace(
    tmp_path: Path,
) -> None:
    """R13-4: OpenD trade time correction evidence must match target deals, validate intra-order scalar/list consistency, and deduplicate across orders using the composite `(physical_account, deal_namespace, deal_id)` identity; `bank.fill/TARGET` must never prove `futu.deal/TARGET`, while `futu.deal` scalar match + distinct external-namespace `deal_ids` must legally pass."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    before_iso = "2026-09-17T14:30:00Z"
    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    mapping = {"1001": "lx"}

    def _seed_target(db_name: str, orders: list[dict]):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        base_exec = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": "TARGET",
            "external_order_namespace": None,
            "external_order_id": None,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": before_iso,
            "position_effect": "open",
        }
        orig_deal = normalize_trade_deal(base_exec, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert orig_deal.execution_input["errors"] == []
        seeded_payload = {
            **base_exec,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": orders,
            },
        }
        seeded_deal = normalize_trade_deal(seeded_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert seeded_deal.execution_input["errors"] == []
        res = record_normalized_trade_event(repo, seeded_deal)
        assert res.created is True
        return repo, res.event_id, orig_deal

    # Astra exact counterexample + variants: bank.fill/TARGET must NEVER match futu.deal/TARGET.
    bad_evidence_cases = [
        (
            "bank_fill_scalar_and_list",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-BANK",
                    "external_id_namespace": "bank.fill",
                    "external_execution_id": "TARGET",
                    "deal_ids": ["TARGET"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "bank_fill_list_only",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-BANK-LIST",
                    "external_id_namespace": "bank.fill",
                    "deal_ids": ["TARGET"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "bank_fill_scalar_only",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-BANK-SCALAR",
                    "external_id_namespace": "bank.fill",
                    "external_execution_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "same_external_ns_scalar_list_conflict",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-BANK-CONFLICT",
                    "deal_id": "TARGET",
                    "external_id_namespace": "bank.fill",
                    "external_execution_id": "BANK-1",
                    "deal_ids": ["BANK-2"],
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
    ]

    for label, bad_orders in bad_evidence_cases:
        repo_bad, eid, orig_deal = _seed_target(f"r13_4_bad_{label}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*deal.?id"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r13-4 bad {label}",
            )
        with pytest.raises(ValueError, match="OpenD.*deal.?id"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r13-4 bad {label}",
            )
        assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

        # Forged persisted time-correction provenance must also fail replay on both public surfaces.
        with repo_bad._connect() as conn:
            row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()[0]
            payload = json.loads(row_json)
            payload["event_time_ms"] = earlier_ms
            payload["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": _expected_opend_trade_time_correction_id(eid, before_ms, earlier_ms),
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged",
                "before_trade_time_ms": before_ms,
                "after_trade_time_ms": earlier_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": sorted(o["order_id"] for o in bad_orders),
                "evidence_observed_at_ms": earlier_ms + 1000,
                "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": earlier_ms + 2000,
            }
            conn.execute(
                "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, eid),
            )
            conn.commit()
        stored_bad = repo_bad.list_trade_events()[0]
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            verify_normalized_execution_replay(orig_deal, [stored_bad], ledger_rows=[stored_bad])
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, orig_deal)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(repo_bad, orig_deal, persist_trade_event_fn=record_normalized_trade_event)

    # Reverse control: futu.deal scalar matches TARGET while external-namespace deal_ids carries distinct bank IDs -> must legally pass!
    reverse_ok_orders = [
        {
            "futu_account_id": "1001",
            "order_id": "O-VALID",
            "deal_id": "TARGET",
            "external_id_namespace": "bank.fill",
            "external_execution_id": "BANK-999",
            "deal_ids": ["BANK-999"],
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": earlier_ms,
        }
    ]
    repo_ok, eid_ok, orig_deal_ok = _seed_target("r13_4_reverse_ok.sqlite3", reverse_ok_orders)
    assert preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r13-4 reverse control",
    )["mode"] == "dry_run"
    assert persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r13-4 reverse control",
    )["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
    assert record_normalized_trade_event(repo_ok, orig_deal_ok).created is False
    assert record_broker_trade_open(
        repo_ok, orig_deal_ok, persist_trade_event_fn=record_normalized_trade_event
    ).result.created is False


def test_r14_1_flat_contract_fields_conflict_rejected_across_wrappers_and_replay(
    tmp_path: Path,
) -> None:
    """R14-1: partial or dual outer wrappers supplying flat contract fields (symbol/underlying/underlier/code/option_code/contract_code, option_type/right/put_call, strike/strike_price, expiry/expiration/expiry_date, market, multiplier/contract_multiplier, currency, asset_type) must reconcile every alias against nested execution_input.instrument_ref and against synonymous flat aliases on normalization, first write, writer bypass, and replay against stored rows."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    def _base_exec(deal_id: str) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    mapping = {"1001": "lx"}

    # Astra exact counterexample + per-field & intra-alias self-contradictions.
    conflict_cases = [
        (
            "astra_tsla_call_100_wrapper",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r14-1-astra")["broker_account_ref"]),
                "price": 2.5,
                "symbol": "TSLA",
                "option_type": "call",
                "strike": 100,
                "execution_input": _base_exec("deal-r14-1-astra"),
            },
        ),
        ("flat_symbol_tsla", {"symbol": "TSLA", "execution_input": _base_exec("deal-r14-1-sym")}),
        ("flat_underlying_tsla", {"underlying": "TSLA", "execution_input": _base_exec("deal-r14-1-und")}),
        ("flat_underlier_tsla", {"underlier": "US.TSLA", "execution_input": _base_exec("deal-r14-1-und2")}),
        ("flat_option_type_call", {"option_type": "call", "execution_input": _base_exec("deal-r14-1-ot")}),
        ("flat_right_c", {"right": "C", "execution_input": _base_exec("deal-r14-1-right")}),
        ("flat_put_call_call", {"put_call": "CALL", "execution_input": _base_exec("deal-r14-1-pc")}),
        ("flat_strike_100", {"strike": 100, "execution_input": _base_exec("deal-r14-1-st")}),
        ("flat_strike_price_100", {"strike_price": "100", "execution_input": _base_exec("deal-r14-1-stp")}),
        ("flat_expiry_mismatch", {"expiry": "2026-10-16", "execution_input": _base_exec("deal-r14-1-exp1")}),
        ("flat_expiration_mismatch", {"expiration": "2026-10-16", "execution_input": _base_exec("deal-r14-1-exp2")}),
        ("flat_expiry_date_mismatch", {"expiry_date": "2026-10-16", "execution_input": _base_exec("deal-r14-1-exp3")}),
        ("flat_code_tsla_call", {"code": "US.TSLA260918C100000", "execution_input": _base_exec("deal-r14-1-code")}),
        ("flat_option_code_call", {"option_code": "US.NVDA260918C95000", "execution_input": _base_exec("deal-r14-1-ocode")}),
        ("flat_contract_code_exp", {"contract_code": "US.NVDA261016P95000", "execution_input": _base_exec("deal-r14-1-ccode")}),
        ("flat_market_hk", {"market": "HK", "execution_input": _base_exec("deal-r14-1-mkt")}),
        ("flat_multiplier_200", {"multiplier": 200, "execution_input": _base_exec("deal-r14-1-mult")}),
        ("flat_contract_multiplier_50", {"contract_multiplier": 50, "execution_input": _base_exec("deal-r14-1-cmult")}),
        ("flat_currency_hkd", {"currency": "HKD", "execution_input": _base_exec("deal-r14-1-ccy")}),
        ("flat_asset_type_stock", {"asset_type": "stock", "execution_input": _base_exec("deal-r14-1-at")}),
        (
            "intra_alias_symbol_vs_underlying",
            {"symbol": "NVDA", "underlying": "TSLA", "execution_input": _base_exec("deal-r14-1-alias-sym")},
        ),
        (
            "intra_alias_option_type_vs_right",
            {"option_type": "put", "right": "call", "execution_input": _base_exec("deal-r14-1-alias-ot")},
        ),
        (
            "intra_alias_strike_vs_strike_price",
            {"strike": 95, "strike_price": 100, "execution_input": _base_exec("deal-r14-1-alias-st")},
        ),
        (
            "intra_alias_expiry_vs_expiration",
            {"expiry": "2026-09-18", "expiration": "2026-10-16", "execution_input": _base_exec("deal-r14-1-alias-exp")},
        ),
        (
            "intra_alias_multiplier_vs_contract_multiplier",
            {"multiplier": 100, "contract_multiplier": 200, "execution_input": _base_exec("deal-r14-1-alias-mult")},
        ),
        (
            "intra_alias_currency_vs_ccy",
            {"currency": "USD", "ccy": "HKD", "execution_input": _base_exec("deal-r14-1-alias-ccy")},
        ),
    ]

    for label, payload in conflict_cases:
        deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert deal.execution_input["errors"], f"expected normalizer error for {label}"

        # Empty DB: both entry points reject with zero writes.
        repo_empty = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r14_1_empty_{label}.sqlite3")
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_empty, deal)
        assert repo_empty.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_empty, deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_empty.list_trade_events() == []

        # Bypass normalizer errors: writer boundary still rejects with zero writes.
        bypassed = _deal(
            deal_id=payload["execution_input"]["external_execution_id"],
            order_id=payload["execution_input"]["external_order_id"],
            futu_account_id="1001",
            internal_account="lx",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=deal.trade_time_ms,
            raw_payload=copy.deepcopy(payload),
            execution_input={**deal.execution_input, "errors": []},
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_empty, bypassed)
        assert repo_empty.list_trade_events() == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_empty, bypassed, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_empty.list_trade_events() == []

    # Replay against already-stored consistent row with contradictory flat wrapper must be rejected on both entry points.
    repo_replay = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r14_1_replay.sqlite3")
    consistent_exec = _base_exec("deal-r14-1-replay")
    consistent_deal = normalize_trade_deal(consistent_exec, futu_account_mapping=mapping, allow_opend_refresh=False)
    assert consistent_deal.execution_input["errors"] == []
    assert record_normalized_trade_event(repo_replay, consistent_deal).created is True
    stored_before = repo_replay.list_trade_events()

    for label, extra in (
        (
            "astra_tsla_call_100",
            {
                "broker_account_ref": copy.deepcopy(consistent_exec["broker_account_ref"]),
                "price": 2.5,
                "symbol": "TSLA",
                "option_type": "call",
                "strike": 100,
            },
        ),
        ("single_symbol", {"symbol": "TSLA"}),
        ("single_option_type", {"right": "C"}),
        ("single_strike", {"strike_price": 100}),
        ("single_expiry", {"expiry_date": "2026-10-16"}),
        ("single_option_code", {"option_code": "US.TSLA260918C100000"}),
    ):
        bad_replay_payload = {**extra, "execution_input": copy.deepcopy(consistent_exec)}
        bad_replay_deal = normalize_trade_deal(
            bad_replay_payload, futu_account_mapping=mapping, allow_opend_refresh=False
        )
        assert bad_replay_deal.execution_input["errors"], f"expected replay normalizer error for {label}"
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_replay, bad_replay_deal)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(
                repo_replay, bad_replay_deal, persist_trade_event_fn=record_normalized_trade_event
            )
        bypassed_replay = _deal(
            deal_id=consistent_exec["external_execution_id"],
            order_id=consistent_exec["external_order_id"],
            futu_account_id="1001",
            internal_account="lx",
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=1,
            price=2.5,
            strike=95.0,
            multiplier=100,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=consistent_deal.trade_time_ms,
            raw_payload=copy.deepcopy(bad_replay_payload),
            execution_input={**consistent_deal.execution_input, "errors": []},
        )
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_replay, bypassed_replay)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(
                repo_replay, bypassed_replay, persist_trade_event_fn=record_normalized_trade_event
            )
        assert repo_replay.list_trade_events() == stored_before

    # Positive controls: omitted flat fields and consistent flat contract fields pass first write & replay.
    for label, payload in (
        (
            "omitted_flat_fields",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r14-1-ok-omit")["broker_account_ref"]),
                "price": 2.5,
                "execution_input": _base_exec("deal-r14-1-ok-omit"),
            },
        ),
        (
            "consistent_flat_fields",
            {
                "broker_account_ref": copy.deepcopy(_base_exec("deal-r14-1-ok-flat")["broker_account_ref"]),
                "price": 2.5,
                "symbol": "NVDA",
                "underlying": "US.NVDA",
                "underlier": "NVDA",
                "code": "US.NVDA260918P95000",
                "option_code": "US.NVDA260918P95000",
                "option_type": "put",
                "right": "P",
                "put_call": "PUT",
                "strike": 95,
                "strike_price": "95.0",
                "expiry": "2026-09-18",
                "expiration": "2026-09-18",
                "expiry_date": "2026-09-18",
                "market": "US",
                "multiplier": 100,
                "contract_multiplier": "100",
                "currency": "USD",
                "execution_input": _base_exec("deal-r14-1-ok-flat"),
            },
        ),
    ):
        ok_deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert ok_deal.execution_input["errors"] == [], f"unexpected errors for {label}: {ok_deal.execution_input['errors']}"
        repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r14_1_ok_{label}.sqlite3")
        assert record_normalized_trade_event(repo_ok, ok_deal).created is True
        assert record_normalized_trade_event(repo_ok, ok_deal).created is False
        assert record_broker_trade_open(
            repo_ok, ok_deal, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False


def test_r14_2_cross_zero_split_child_wrappers_replay_through_normalizer_and_both_entries(
    tmp_path: Path,
) -> None:
    """R14-2: after a real cross-zero 3-contract execution (close 1 + open 2) is persisted, replaying the open child leg (qty=2, position_effect=open) and close child leg (qty=1, position_effect=close) through normalize_trade_deal with stored broker_deal_completion must preserve child quantity & direction on the DTO (keeping total quantity 3 inside execution_input) and return created=False on both public entry points; tampered child qty/direction/completion must still be rejected."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.option_allocation import allocate_broker_option_execution
    from src.application.ledger.writer import persist_normalized_trade_events_atomically
    from src.application.ledger.writer_trade_events import verify_normalized_execution_replay
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r14_2.sqlite3")

    # Seed 1 short put so buy 3 crosses zero (close 1 + open 2).
    initial_short = _standard_deal(
        external_execution_id="exec-r14-2-seed-short-1",
        side="sell",
        price=2.5,
        contracts=1,
        position_effect="open",
        exec_position_effect="open",
        external_order_id="order-r14-2-seed",
        external_order_namespace="futu.order",
        trade_time_ms=1_788_750_000_000,
        occurred_at_utc="2026-09-07T03:00:00Z",
    )
    assert record_normalized_trade_event(repo, initial_short).created is True

    across_zero_exec = {
        "schema_version": "trade_execution.v1",
        "broker_account_ref": {
            "broker_account_id": "futu-real-1001",
            "broker_id": "futu",
            "external_account_id": "1001",
            "environment": "REAL",
            "account_label": "lx",
        },
        "instrument_ref": {
            "asset_type": "option",
            "symbol": "NVDA",
            "market": "US",
            "currency": "USD",
            "option_type": "put",
            "strike": "95",
            "expiration_ymd": "2026-09-18",
            "multiplier": "100",
        },
        "data_type": "execution",
        "external_id_namespace": "futu.deal",
        "external_execution_id": "exec-r14-2-cross-3",
        "external_order_namespace": "futu.order",
        "external_order_id": "order-r14-2-cross",
        "side": "buy",
        "quantity": "3",
        "quantity_unit": "contract",
        "price": "1.5",
        "currency": "USD",
        "occurred_at_utc": "2026-09-07T03:08:20Z",
        "position_effect": None,
    }
    across_zero_deal = normalize_trade_deal(
        across_zero_exec, futu_account_mapping=mapping, allow_opend_refresh=False
    )
    assert across_zero_deal.execution_input["errors"] == []
    ops = allocate_broker_option_execution(repo, across_zero_deal, apply_changes=True)
    assert len(ops) == 2

    split_rows = [
        ev
        for ev in repo.list_trade_events()
        if ((ev.get("raw_payload") or {}).get("execution_input") or {}).get("external_execution_id")
        == "exec-r14-2-cross-3"
    ]
    assert len(split_rows) == 2
    open_row = next(ev for ev in split_rows if ev["event_type"] == "open")
    close_row = next(ev for ev in split_rows if ev["event_type"] == "close")
    assert open_row["contracts"] == 2
    assert close_row["contracts"] == 1
    events_before = repo.list_trade_events()

    # Open child leg via normalize_trade_deal (partial wrapper with qty/contracts/quantity + full dual wrapper).
    open_deals_for_batch = []
    for qty_key in ("qty", "contracts", "quantity"):
        open_wrapper = {
            qty_key: 2,
            "position_effect": "open",
            "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
            "execution_input": copy.deepcopy(across_zero_exec),
        }
        open_deal = normalize_trade_deal(open_wrapper, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert open_deal.execution_input["errors"] == [], f"open {qty_key}: {open_deal.execution_input['errors']}"
        assert open_deal.contracts == 2
        assert open_deal.position_effect == "open"
        assert open_deal.execution_input["quantity"] == "3"
        assert open_deal.execution_input["position_effect"] is None
        assert record_normalized_trade_event(repo, open_deal).created is False
        assert record_broker_trade_open(
            repo, open_deal, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False
        open_deals_for_batch.append(open_deal)

    # Full dual standard wrapper for open child leg also succeeds on both public entry points.
    full_dual_open_wrapper = {
        **copy.deepcopy(across_zero_exec),
        "quantity": "2",
        "position_effect": "open",
        "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
        "execution_input": copy.deepcopy(across_zero_exec),
    }
    full_dual_open_deal = normalize_trade_deal(
        full_dual_open_wrapper, futu_account_mapping=mapping, allow_opend_refresh=False
    )
    assert full_dual_open_deal.execution_input["errors"] == [], full_dual_open_deal.execution_input["errors"]
    assert full_dual_open_deal.contracts == 2
    assert full_dual_open_deal.position_effect == "open"
    assert record_normalized_trade_event(repo, full_dual_open_deal).created is False
    assert record_broker_trade_open(
        repo, full_dual_open_deal, persist_trade_event_fn=record_normalized_trade_event
    ).result.created is False

    # Close child leg via normalize_trade_deal (with and without explicit target_lot_id).
    for include_target in (True, False):
        close_wrapper = {
            "qty": 1,
            "position_effect": "close",
            "broker_deal_completion": dict(close_row["raw_payload"]["broker_deal_completion"]),
            "execution_input": copy.deepcopy(across_zero_exec),
            **({"target_lot_id": close_row["target_lot_id"]} if include_target else {}),
        }
        close_deal = normalize_trade_deal(close_wrapper, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert close_deal.execution_input["errors"] == [], close_deal.execution_input["errors"]
        assert close_deal.contracts == 1
        assert close_deal.position_effect == "close"
        assert close_deal.execution_input["quantity"] == "3"
        assert record_normalized_trade_event(repo, close_deal).created is False
        assert verify_normalized_execution_replay(close_deal, split_rows, ledger_rows=repo.list_trade_events())
        batch_res = persist_normalized_trade_events_atomically(repo, [close_deal, open_deals_for_batch[0]])
        assert all(item.created is False for item in batch_res)

    # Tampered child quantity, direction, or completion metadata must still be rejected.
    tampered_cases = [
        (
            "open_wrong_qty_1",
            {
                "qty": 1,
                "position_effect": "open",
                "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "open_wrong_qty_3",
            {
                "qty": 3,
                "position_effect": "open",
                "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "open_flipped_to_close",
            {
                "qty": 2,
                "position_effect": "close",
                "target_lot_id": close_row["target_lot_id"],
                "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "open_flipped_to_close_untargeted",
            {
                "qty": 2,
                "position_effect": "close",
                "broker_deal_completion": dict(open_row["raw_payload"]["broker_deal_completion"]),
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "close_flipped_to_open",
            {
                "qty": 1,
                "position_effect": "open",
                "broker_deal_completion": dict(close_row["raw_payload"]["broker_deal_completion"]),
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "tampered_completion_overflow",
            {
                "qty": 5,
                "position_effect": "open",
                "broker_deal_completion": {
                    **dict(open_row["raw_payload"]["broker_deal_completion"]),
                    "allocated_contracts": 5,
                },
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
        (
            "missing_completion_qty_2",
            {
                "qty": 2,
                "position_effect": "open",
                "execution_input": copy.deepcopy(across_zero_exec),
            },
        ),
    ]
    for label, bad_payload in tampered_cases:
        bad_deal = normalize_trade_deal(bad_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, bad_deal)
        expected_err = (
            "target_lot_id_required|trade_execution_"
            if label == "open_flipped_to_close_untargeted"
            else "trade_execution_"
        )
        with pytest.raises(ValueError, match=expected_err):
            record_broker_trade_open(repo, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
    assert repo.list_trade_events() == events_before


def test_r14_3_late_order_enrichment_rejects_conflicting_stored_futu_orderID_alias(
    tmp_path: Path,
) -> None:
    """R14-3: when a stored standard execution carries a Futu order alias (orderID=O1) with empty nested external_order_id, late order enrichment with a different order O2 must be rejected on both public entry points without mutating storage; same-order normalization (O1) and genuinely orderless enrichment (O2) must still succeed."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer_trade_events import reconcile_normalized_execution_order_identity
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}

    def _base_exec(deal_id: str, *, order_ns: str | None = None, order_id: str | None = None) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": order_ns,
            "external_order_id": order_id,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    for mode in ("normalized", "broker_open"):
        deal_id = f"deal-r14-3-{mode}"
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r14_3_{mode}.sqlite3")
        # Step 1: initial wrapper with Futu orderID=O1 and empty nested order.
        initial_payload = {
            "orderID": "O1",
            "execution_input": _base_exec(deal_id, order_ns=None, order_id=None),
        }
        initial_deal = normalize_trade_deal(initial_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert initial_deal.execution_input["errors"] == []
        if mode == "normalized":
            assert record_normalized_trade_event(repo, initial_deal).created is True
        else:
            assert record_broker_trade_open(
                repo, initial_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is True
        rows_before = repo.list_trade_events()
        assert rows_before[0]["raw_payload"].get("orderID") == "O1"
        assert rows_before[0]["raw_payload"]["execution_input"]["external_order_id"] is None

        # Step 2: Astra exact counterexample — late enrichment with different order O2 MUST be rejected!
        enrich_o2 = normalize_trade_deal(
            _base_exec(deal_id, order_ns="futu.order", order_id="O2"),
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        assert enrich_o2.execution_input["errors"] == []
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo, enrich_o2)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo, enrich_o2, persist_trade_event_fn=record_normalized_trade_event)
        with pytest.raises(ValueError, match="trade_execution_"):
            reconcile_normalized_execution_order_identity(repo, enrich_o2)
        assert repo.list_trade_events() == rows_before

        # Step 3: same-order normalization (O1) MUST succeed with created=False and be replay-idempotent.
        enrich_o1 = normalize_trade_deal(
            _base_exec(deal_id, order_ns="futu.order", order_id="O1"),
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        assert enrich_o1.execution_input["errors"] == []
        if mode == "normalized":
            assert record_normalized_trade_event(repo, enrich_o1).created is False
        else:
            assert record_broker_trade_open(
                repo, enrich_o1, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is False
        stored_after = repo.list_trade_events()[0]
        assert stored_after["raw_payload"].get("order_id") == "O1"
        assert stored_after["raw_payload"].get("orderID") == "O1"
        assert stored_after["raw_payload"]["execution_input"]["external_order_id"] == "O1"
        assert stored_after["raw_payload"]["execution_input"]["external_order_namespace"] == "futu.order"
        assert record_normalized_trade_event(repo, enrich_o1).created is False
        assert record_broker_trade_open(
            repo, enrich_o1, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False

    # Control: genuinely orderless stored row (all order aliases absent) enriches to O2 cleanly on both entries.
    for mode in ("normalized", "broker_open"):
        deal_id = f"deal-r14-3-orderless-{mode}"
        repo_ol = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r14_3_ol_{mode}.sqlite3")
        ol_deal = normalize_trade_deal(
            _base_exec(deal_id, order_ns=None, order_id=None),
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        assert record_normalized_trade_event(repo_ol, ol_deal).created is True
        enrich_ol_o2 = normalize_trade_deal(
            _base_exec(deal_id, order_ns="futu.order", order_id="O2"),
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        if mode == "normalized":
            assert record_normalized_trade_event(repo_ol, enrich_ol_o2).created is False
        else:
            assert record_broker_trade_open(
                repo_ol, enrich_ol_o2, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is False
        assert repo_ol.list_trade_events()[0]["raw_payload"]["execution_input"]["external_order_id"] == "O2"


def test_r14_4_external_namespace_target_deal_rejects_futu_homonym_and_accepts_true_external_evidence(
    tmp_path: Path,
) -> None:
    """R14-4: for a standard event in an external execution namespace (e.g. 1001/bank.fill/TARGET), derived source_deal_id must not reclassify the target deal namespace as futu.deal; Futu deal_id=TARGET evidence must be rejected on preview/commit/replay while genuine bank.fill/TARGET evidence must succeed, and legacy Futu events without execution_input must retain the futu.deal default."""
    from decimal import Decimal
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer_common import validate_opend_trade_time_evidence
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    before_iso = "2026-09-17T14:30:00Z"
    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    mapping = {"1001": "lx"}

    def _seed_bank_target(db_name: str, orders: list[dict]):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        base_exec = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "bank.fill",
            "external_execution_id": "TARGET",
            "external_order_namespace": None,
            "external_order_id": None,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": before_iso,
            "position_effect": "open",
        }
        orig_deal = normalize_trade_deal(base_exec, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert orig_deal.execution_input["errors"] == []
        seeded_payload = {
            **base_exec,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": orders,
            },
        }
        seeded_deal = normalize_trade_deal(seeded_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert seeded_deal.execution_input["errors"] == []
        res = record_normalized_trade_event(repo, seeded_deal)
        assert res.created is True
        return repo, res.event_id, orig_deal

    # Case 1 (Astra counterexample): Futu deal_id=TARGET must NOT prove bank.fill/TARGET.
    futu_homonym_orders = [
        {
            "futu_account_id": "1001",
            "order_id": "O-FUTU-HOMONYM",
            "deal_id": "TARGET",
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": earlier_ms,
        }
    ]
    repo_bad, eid_bad, orig_bad = _seed_bank_target("r14_4_bad_futu.sqlite3", futu_homonym_orders)
    with pytest.raises(ValueError, match="OpenD.*deal.?id"):
        preview_manual_opend_trade_time_correction(
            repo_bad,
            target_event_id=eid_bad,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r14-4 futu homonym",
        )
    with pytest.raises(ValueError, match="OpenD.*deal.?id"):
        persist_manual_opend_trade_time_correction(
            repo_bad,
            target_event_id=eid_bad,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r14-4 futu homonym",
        )
    assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

    # Forged persisted provenance using Futu homonym must also be rejected on replay on both entries.
    with repo_bad._connect() as conn:
        row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid_bad,)).fetchone()[0]
        payload = json.loads(row_json)
        payload["event_time_ms"] = earlier_ms
        payload["raw_payload"]["trade_time_correction_provenance"] = {
            "schema_version": "opend_trade_time_correction.v1",
            "correction_id": _expected_opend_trade_time_correction_id(eid_bad, before_ms, earlier_ms),
            "source": "manual_trade_event_repair",
            "provider": "opend",
            "reason": "forged",
            "before_trade_time_ms": before_ms,
            "after_trade_time_ms": earlier_ms,
            "evidence_schema_version": "opend_order_evidence.v1",
            "evidence_order_ids": ["O-FUTU-HOMONYM"],
            "evidence_observed_at_ms": earlier_ms + 1000,
            "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
            "corrected_at_ms": earlier_ms + 2000,
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, eid_bad),
        )
        conn.commit()
    stored_bad = repo_bad.list_trade_events()[0]
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        verify_normalized_execution_replay(orig_bad, [stored_bad], ledger_rows=[stored_bad])
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_bad, orig_bad)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo_bad, orig_bad, persist_trade_event_fn=record_normalized_trade_event)

    # Case 2 (Positive control): genuine bank.fill/TARGET evidence passes preview, commit, and both replays.
    true_bank_orders = [
        {
            "futu_account_id": "1001",
            "order_id": "O-BANK-TRUE",
            "external_id_namespace": "bank.fill",
            "external_execution_id": "TARGET",
            "deal_ids": ["TARGET"],
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": earlier_ms,
        }
    ]
    repo_ok, eid_ok, orig_ok = _seed_bank_target("r14_4_ok_bank.sqlite3", true_bank_orders)
    assert preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r14-4 true bank.fill",
    )["mode"] == "dry_run"
    assert persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r14-4 true bank.fill",
    )["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
    assert record_normalized_trade_event(repo_ok, orig_ok).created is False
    assert record_broker_trade_open(
        repo_ok, orig_ok, persist_trade_event_fn=record_normalized_trade_event
    ).result.created is False

    # Case 3 (Historical Futu event without execution_input): keeps futu.deal default.
    legacy_raw = {
        "futu_account_id": "1001",
        "source_deal_id": "TARGET",
        "opend_order_evidence": {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "single_order",
            "observed_at_ms": earlier_ms + 1000,
            "orders": futu_homonym_orders,
        },
    }
    ev_time, ev_oids, _obs = validate_opend_trade_time_evidence(
        event_id="futu:lx:1001:TARGET",
        raw_payload=legacy_raw,
        expected_contracts=Decimal("1"),
        internal_account="lx",
        require_event_physical_account=True,
    )
    assert ev_time == earlier_ms
    assert ev_oids == ["O-FUTU-HOMONYM"]


def test_r14_5_contradictory_order_evidence_namespace_aliases_rejected_in_both_orders(
    tmp_path: Path,
) -> None:
    """R14-5: OpenD order evidence declaring conflicting synonymous namespace aliases (external_id_namespace vs execution_id_namespace vs deal_id_namespace vs external_execution_namespace, or order namespace aliases) must be rejected regardless of field order on preview, commit, and replay; consistent dual declarations and single declarations must pass."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    before_iso = "2026-09-17T14:30:00Z"
    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    mapping = {"1001": "lx"}

    def _seed_futu_target(db_name: str, orders: list[dict]):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        base_exec = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": "TARGET",
            "external_order_namespace": None,
            "external_order_id": None,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": before_iso,
            "position_effect": "open",
        }
        orig_deal = normalize_trade_deal(base_exec, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert orig_deal.execution_input["errors"] == []
        seeded_payload = {
            **base_exec,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": orders,
            },
        }
        seeded_deal = normalize_trade_deal(seeded_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert seeded_deal.execution_input["errors"] == []
        res = record_normalized_trade_event(repo, seeded_deal)
        assert res.created is True
        return repo, res.event_id, orig_deal

    contradictory_cases = [
        (
            "astra_ext_futu_exec_bank",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-CONFLICT-1",
                    "external_id_namespace": "futu.deal",
                    "execution_id_namespace": "bank.fill",
                    "external_execution_id": "TARGET",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "astra_swapped_ext_bank_exec_futu",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-CONFLICT-2",
                    "external_id_namespace": "bank.fill",
                    "execution_id_namespace": "futu.deal",
                    "external_execution_id": "TARGET",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "deal_id_namespace_conflict",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-CONFLICT-3",
                    "external_id_namespace": "futu.deal",
                    "deal_id_namespace": "bank.fill",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "external_execution_namespace_conflict",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-CONFLICT-4",
                    "execution_id_namespace": "futu.deal",
                    "external_execution_namespace": "bank.fill",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "order_namespace_alias_conflict",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-CONFLICT-5",
                    "external_order_namespace": "futu.order",
                    "order_id_namespace": "bank.order",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
    ]

    for label, bad_orders in contradictory_cases:
        repo_bad, eid, orig_deal = _seed_futu_target(f"r14_5_bad_{label}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*namespace"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r14-5 bad {label}",
            )
        with pytest.raises(ValueError, match="OpenD.*namespace"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r14-5 bad {label}",
            )
        assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

        with repo_bad._connect() as conn:
            row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid,)).fetchone()[0]
            payload = json.loads(row_json)
            payload["event_time_ms"] = earlier_ms
            payload["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": _expected_opend_trade_time_correction_id(eid, before_ms, earlier_ms),
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged",
                "before_trade_time_ms": before_ms,
                "after_trade_time_ms": earlier_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": sorted(o["order_id"] for o in bad_orders),
                "evidence_observed_at_ms": earlier_ms + 1000,
                "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": earlier_ms + 2000,
            }
            conn.execute(
                "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, eid),
            )
            conn.commit()
        stored_bad = repo_bad.list_trade_events()[0]
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            verify_normalized_execution_replay(orig_deal, [stored_bad], ledger_rows=[stored_bad])
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, orig_deal)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(repo_bad, orig_deal, persist_trade_event_fn=record_normalized_trade_event)

    # Positive controls: consistent dual declaration & single declaration pass.
    for label, ok_orders in (
        (
            "consistent_dual",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-OK-DUAL",
                    "external_id_namespace": "futu.deal",
                    "execution_id_namespace": "futu.deal",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "single_execution_id_ns",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "O-OK-SINGLE",
                    "execution_id_namespace": "futu.deal",
                    "deal_id": "TARGET",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
    ):
        repo_ok, eid_ok, orig_ok = _seed_futu_target(f"r14_5_ok_{label}.sqlite3", ok_orders)
        assert preview_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid_ok,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason=f"OpenD stored evidence: r14-5 ok {label}",
        )["mode"] == "dry_run"
        assert persist_manual_opend_trade_time_correction(
            repo_ok,
            target_event_id=eid_ok,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason=f"OpenD stored evidence: r14-5 ok {label}",
        )["mode"] == "applied"
        assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
        assert record_normalized_trade_event(repo_ok, orig_ok).created is False
        assert record_broker_trade_open(
            repo_ok, orig_ok, persist_trade_event_fn=record_normalized_trade_event
        ).result.created is False


def test_r15_1_display_name_separated_from_explicit_code_declaration(
    tmp_path: Path,
) -> None:
    """R15-1: Futu option execution carrying a display name such as stock_name='NVIDIA' must not conflict with explicit option code US.NVDA... on normalization, first write, or replay on both public entry points; explicit code conflicts (e.g. TSLA vs NVDA) must still be rejected with zero writes."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}

    def _base_futu(deal_id: str, **extra: object) -> dict:
        return {
            "acc_id": "1001",
            "broker_account_id": "futu:REAL:1001",
            "environment": "REAL",
            "external_id_namespace": "futu.deal",
            "external_order_namespace": "futu.order",
            "deal_id": deal_id,
            "order_id": f"order-{deal_id}",
            "code": "US.NVDA260918P95000",
            "qty": "1",
            "price": "2.5",
            "trd_side": "SELL_SHORT",
            "position_effect": "open",
            "multiplier": 100,
            "create_time": "2026-09-17 10:30:00",
            **extra,
        }

    for field_name in ("stock_name", "owner_stock_name", "underlying_stock_name", "owner_name", "name"):
        for mode in ("normalized", "broker_open"):
            repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_1_{field_name}_{mode}.sqlite3")
            payload = _base_futu(f"deal-r15-1-{field_name}-{mode}", **{field_name: "NVIDIA"})
            deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
            assert deal.symbol == "NVDA"
            assert deal.execution_input["errors"] == [], (field_name, deal.execution_input["errors"])
            if mode == "normalized":
                assert record_normalized_trade_event(repo, deal).created is True
                assert record_normalized_trade_event(repo, deal).created is False
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event
                ).result.created is False
            else:
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event
                ).result.created is True
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event
                ).result.created is False
                assert record_normalized_trade_event(repo, deal).created is False
            assert len(repo.list_trade_events()) == 1
            assert repo.list_trade_events()[0]["contract_key"]["underlying_symbol"] == "NVDA"

    # Negative control: explicit symbol/code conflict (TSLA vs NVDA) must still fail on both entries with zero writes.
    for conflict_field in ("underlying_symbol", "symbol", "owner_stock_code"):
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_1_bad_{conflict_field}.sqlite3")
        bad_payload = _base_futu(f"deal-r15-1-bad-{conflict_field}", **{conflict_field: "TSLA"})
        bad_deal = normalize_trade_deal(bad_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert "invalid:execution_input:top_level_economic_conflict" in bad_deal.execution_input["errors"]
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_bad, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_bad, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_bad.list_trade_events() == []


def test_r15_2_standard_wrapper_reuses_configured_symbol_aliases(
    tmp_path: Path,
) -> None:
    """R15-2: standard execution wrappers must reuse configured intake.symbol_aliases (e.g. CHIP->NVDA, GPU->NVDA) symmetrically (outer alias + nested canonical, outer canonical + nested alias, dual aliases) and propagate trusted validation to both write/replay entry points; unconfigured conflicts and untrusted forged metadata must be rejected with zero writes."""
    import copy
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}
    cfg = {"intake": {"symbol_aliases": {"CHIP": "NVDA", "GPU": "NVDA"}}}

    def _base_exec(deal_id: str, *, symbol: str = "NVDA") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    positive_cases = [
        ("outer_alias_nested_canonical", "CHIP", "NVDA"),
        ("outer_canonical_nested_alias", "NVDA", "CHIP"),
        ("dual_aliases", "CHIP", "GPU"),
    ]
    for label, outer_sym, nested_sym in positive_cases:
        for mode in ("normalized", "broker_open"):
            repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_2_{label}_{mode}.sqlite3")
            payload = {
                "underlying_symbol": outer_sym,
                "execution_input": _base_exec(f"deal-r15-2-{label}-{mode}", symbol=nested_sym),
            }
            deal = normalize_trade_deal(
                payload,
                futu_account_mapping=mapping,
                config=cfg,
                allow_opend_refresh=False,
            )
            assert deal.execution_input["errors"] == [], (label, deal.execution_input["errors"])
            if mode == "normalized":
                assert record_normalized_trade_event(repo, deal, config=cfg).created is True
                assert record_normalized_trade_event(repo, deal, config=cfg).created is False
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                ).result.created is False
            else:
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                ).result.created is True
                assert record_broker_trade_open(
                    repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                ).result.created is False
                assert record_normalized_trade_event(repo, deal, config=cfg).created is False
            assert len(repo.list_trade_events()) == 1

    # Negative controls: unconfigured alias, unrelated conflict, and forged _normalized_symbol_aliases.
    for label, bad_payload, bad_cfg in (
        ("unconfigured_alias", {"underlying_symbol": "CHIP", "execution_input": _base_exec("deal-r15-2-unconf")}, None),
        ("configured_unrelated_tsla", {"underlying_symbol": "TSLA", "execution_input": _base_exec("deal-r15-2-tsla")}, cfg),
        (
            "forged_alias_metadata",
            {
                "underlying_symbol": "TSLA",
                "_normalized_symbol_aliases": {"TSLA": "NVDA"},
                "execution_input": _base_exec("deal-r15-2-forged"),
            },
            cfg,
        ),
    ):
        repo_bad = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_2_bad_{label}.sqlite3")
        bad_deal = normalize_trade_deal(
            copy.deepcopy(bad_payload),
            futu_account_mapping=mapping,
            config=bad_cfg,
            allow_opend_refresh=False,
        )
        assert bad_deal.execution_input["errors"], label
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_bad, bad_deal)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_bad, bad_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_bad.list_trade_events() == []


def test_r15_3_pre_upgrade_stored_alias_row_replays_without_rewriting_history(
    tmp_path: Path,
) -> None:
    """R15-3: pre-PR#1374 stored CHIP/NVDA rows lacking _normalized_symbol_aliases must pass real stored-row replay verification on both public write entry points (not Inbox dedupe shortcut) when reconstructed with the same configured alias, without mutating stored history; unconfigured/true conflicts must still be rejected."""
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.writer_trade_events import verify_normalized_execution_replay
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}
    cfg = {"intake": {"symbol_aliases": {"CHIP": "NVDA"}}}

    def _base_exec(deal_id: str) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "source_code": "US.NVDA260918P95000",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r15_3.sqlite3")
    seed_payload = {
        "underlying_symbol": "CHIP",
        "code": "US.NVDA260918P95000",
        "execution_input": _base_exec("deal-r15-3"),
    }
    seed_deal = normalize_trade_deal(seed_payload, futu_account_mapping=mapping, config=cfg, allow_opend_refresh=False)
    assert seed_deal.execution_input["errors"] == []
    res = record_normalized_trade_event(repo, seed_deal, config=cfg)
    assert res.created is True

    # Simulate a pre-PR#1374 historical row by removing _normalized_symbol_aliases from persisted JSON.
    with repo._connect() as conn:
        raw_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (res.event_id,)).fetchone()[0]
        historical = json.loads(raw_json)
        historical["raw_payload"].pop("_normalized_symbol_aliases", None)
        historical_json = json.dumps(historical, ensure_ascii=False, sort_keys=True)
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (historical_json, res.event_id),
        )
        conn.commit()

    # Reconstruct DTO with same config (both with CHIP present and with canonical-only payload) and hit real replay verification.
    replay_with_alias = normalize_trade_deal(
        seed_payload, futu_account_mapping=mapping, config=cfg, allow_opend_refresh=False
    )
    replay_canonical_only = normalize_trade_deal(
        {"code": "US.NVDA260918P95000", "execution_input": _base_exec("deal-r15-3")},
        futu_account_mapping=mapping,
        config=cfg,
        allow_opend_refresh=False,
    )
    assert replay_with_alias.execution_input["errors"] == []
    assert replay_canonical_only.execution_input["errors"] == []

    stored_rows = repo.list_trade_events()
    assert "_normalized_symbol_aliases" not in stored_rows[0]["raw_payload"]
    for incoming in (replay_with_alias, replay_canonical_only):
        assert len(verify_normalized_execution_replay(incoming, stored_rows, ledger_rows=stored_rows, config=cfg)) == 1
        assert record_normalized_trade_event(repo, incoming, config=cfg).created is False
        assert record_broker_trade_open(
            repo, incoming, persist_trade_event_fn=record_normalized_trade_event, config=cfg
        ).result.created is False

    # Historical row must remain untouched (no rewrite).
    with repo._connect() as conn:
        after_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (res.event_id,)).fetchone()[0]
    assert after_json == historical_json

    # Also cover pre-PR#1374 plain Futu auto-intake stored row (no wrapper execution_input in incoming DTO).
    repo_plain = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r15_3_plain_futu.sqlite3")
    plain_futu_payload = {
        "acc_id": "1001",
        "broker_account_id": "futu:REAL:1001",
        "environment": "REAL",
        "external_id_namespace": "futu.deal",
        "external_order_namespace": "futu.order",
        "deal_id": "deal-r15-3-plain",
        "order_id": "order-r15-3-plain",
        "code": "US.NVDA260918P95000",
        "underlying_symbol": "CHIP",
        "owner_stock_code": "US.NVDA",
        "qty": "1",
        "price": "2.5",
        "trd_side": "SELL_SHORT",
        "position_effect": "open",
        "multiplier": 100,
        "create_time": "2026-09-17 10:30:00",
    }
    plain_seed = normalize_trade_deal(
        plain_futu_payload, futu_account_mapping=mapping, config=cfg, allow_opend_refresh=False
    )
    assert plain_seed.execution_input["errors"] == []
    res_plain = record_normalized_trade_event(repo_plain, plain_seed, config=cfg)
    assert res_plain.created is True
    with repo_plain._connect() as conn:
        raw_plain_json = conn.execute(
            "SELECT event_json FROM trade_events WHERE event_id = ?", (res_plain.event_id,)
        ).fetchone()[0]
        hist_plain = json.loads(raw_plain_json)
        hist_plain["raw_payload"].pop("_normalized_symbol_aliases", None)
        hist_plain_json = json.dumps(hist_plain, ensure_ascii=False, sort_keys=True)
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (hist_plain_json, res_plain.event_id),
        )
        conn.commit()
    plain_replay = normalize_trade_deal(
        plain_futu_payload, futu_account_mapping=mapping, config=cfg, allow_opend_refresh=False
    )
    assert plain_replay.execution_input["errors"] == []
    assert record_normalized_trade_event(repo_plain, plain_replay, config=cfg).created is False
    assert record_broker_trade_open(
        repo_plain, plain_replay, persist_trade_event_fn=record_normalized_trade_event, config=cfg
    ).result.created is False
    with repo_plain._connect() as conn:
        assert (
            conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (res_plain.event_id,)).fetchone()[0]
            == hist_plain_json
        )

    # Negative control: without configured alias, replaying against the unannotated historical CHIP row must still fail.
    replay_no_config = normalize_trade_deal(
        {"code": "US.NVDA260918P95000", "execution_input": _base_exec("deal-r15-3")},
        futu_account_mapping=mapping,
        config=None,
        allow_opend_refresh=False,
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, replay_no_config)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, replay_no_config, persist_trade_event_fn=record_normalized_trade_event)


def test_r15_4_fabricated_split_replay_rejected_on_unsplit_stored_open(
    tmp_path: Path,
) -> None:
    """R15-4: against a stored 1-contract unsplit open (without broker_deal_completion), replaying the same execution claiming split_count=2/split_index=1 or split_count=99/split_index=98 with expected=1 and allocated=1 must be rejected on both public entry points—matching empty-DB rejection—rather than returning created=False solely because event_id matches."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}

    def _base_exec(deal_id: str) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    for split_count, split_index in ((2, 1), (99, 98)):
        deal_id = f"deal-r15-4-{split_count}-{split_index}"
        base = _base_exec(deal_id)
        fabricated_comp = {
            "source_deal_id": deal_id,
            "expected_contracts": 1,
            "allocated_contracts": 1,
            "split_count": split_count,
            "split_index": split_index,
        }
        fabricated_payload = {
            "broker_deal_completion": fabricated_comp,
            "execution_input": base,
        }

        # Empty DB: both public entry points must reject with zero writes.
        repo_empty = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_4_empty_{split_count}.sqlite3")
        fab_deal = normalize_trade_deal(fabricated_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_normalized_trade_event(repo_empty, fab_deal)
        with pytest.raises(ValueError, match="trade_execution_"):
            record_broker_trade_open(repo_empty, fab_deal, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_empty.list_trade_events() == []

        # Stored unsplit 1-contract open: both public entry points must reject fabricated split replay (both via normalizer and direct DTO bypass).
        repo_stored = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_4_stored_{split_count}.sqlite3")
        plain_deal = normalize_trade_deal(base, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert record_normalized_trade_event(repo_stored, plain_deal).created is True
        stored_before = repo_stored.list_trade_events()
        assert "broker_deal_completion" not in stored_before[0]["raw_payload"]

        bypass_deal = replace(
            plain_deal,
            raw_payload={**plain_deal.raw_payload, "broker_deal_completion": fabricated_comp},
        )
        for bad_incoming in (fab_deal, bypass_deal):
            with pytest.raises(ValueError, match="trade_execution_"):
                record_normalized_trade_event(repo_stored, bad_incoming)
            with pytest.raises(ValueError, match="trade_execution_"):
                record_broker_trade_open(repo_stored, bad_incoming, persist_trade_event_fn=record_normalized_trade_event)
        assert repo_stored.list_trade_events() == stored_before


def test_r15_5_first_write_and_replay_share_namespaced_order_alias_collection(
    tmp_path: Path,
) -> None:
    """R15-5: first write (normalizer + both public write entry points) must share replay's namespaced order-alias collector so top-level futu_order_id/orderID/order_id/broker_order_id conflicts (including futu.order/O1 + futu_order_id=OTHER and cross-namespace bank.order/O1 + futu_order_id=O1) are rejected on first write with zero writes."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal

    mapping = {"1001": "lx"}

    def _base_exec(deal_id: str, *, order_ns: str = "futu.order", order_id: str = "O1") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": order_ns,
            "external_order_id": order_id,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    bad_cases = [
        ("futu_order_id_conflict", "futu.order", "O1", {"futu_order_id": "OTHER"}),
        ("orderID_conflict", "futu.order", "O1", {"orderID": "OTHER"}),
        ("order_id_conflict", "futu.order", "O1", {"order_id": "OTHER"}),
        ("broker_order_id_conflict", "futu.order", "O1", {"broker_order_id": "OTHER"}),
        ("cross_ns_bank_with_futu_order_id", "bank.order", "O1", {"futu_order_id": "O1"}),
        ("cross_ns_bank_with_orderID", "bank.order", "O1", {"orderID": "O1"}),
    ]
    for label, order_ns, order_id, extra in bad_cases:
        deal_id = f"deal-r15-5-bad-{label}"
        base = _base_exec(deal_id, order_ns=order_ns, order_id=order_id)
        payload = {**extra, "execution_input": base}
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_5_{label}.sqlite3")

        bad_deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert bad_deal.execution_input["errors"], label

        # Also test direct DTO bypass (errors cleared) so writer itself enforces the same contract.
        clean_base = normalize_trade_deal(base, futu_account_mapping=mapping, allow_opend_refresh=False)
        bypass_deal = replace(clean_base, raw_payload={**clean_base.raw_payload, **extra})

        for candidate in (bad_deal, bypass_deal):
            with pytest.raises(ValueError, match="trade_execution_"):
                record_normalized_trade_event(repo, candidate)
            with pytest.raises(ValueError, match="trade_execution_"):
                record_broker_trade_open(repo, candidate, persist_trade_event_fn=record_normalized_trade_event)
        assert repo.list_trade_events() == []

    # Positive control: consistent futu_order_id=O1 succeeds on first write and replay on both entries.
    for mode in ("normalized", "broker_open"):
        repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r15_5_ok_{mode}.sqlite3")
        ok_payload = {
            "futu_order_id": "O1",
            "execution_input": _base_exec(f"deal-r15-5-ok-{mode}", order_ns="futu.order", order_id="O1"),
        }
        ok_deal = normalize_trade_deal(ok_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        assert ok_deal.execution_input["errors"] == []
        if mode == "normalized":
            assert record_normalized_trade_event(repo_ok, ok_deal).created is True
            assert record_normalized_trade_event(repo_ok, ok_deal).created is False
        else:
            assert record_broker_trade_open(
                repo_ok, ok_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is True
            assert record_broker_trade_open(
                repo_ok, ok_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created is False


def test_r15_6_opend_time_evidence_validates_all_namespaced_order_ids(
    tmp_path: Path,
) -> None:
    """R15-6: when target event carries external_order_namespace='bank.order' and external_order_id='ORDER', OpenD time-correction evidence must construct namespaced order identities and reject (1) default-Futu order_id='ORDER' without deal IDs, (2) contradictory bank.order external_order_id='OTHER' with order_id='ORDER', and (3) cross-namespace futu_order_id/orderID aliases across preview, commit, and forged replay; valid bank.order/ORDER evidence must succeed."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    before_iso = "2026-09-17T14:30:00Z"
    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    mapping = {"1001": "lx"}

    def _seed_bank_order_target(db_name: str, orders: list[dict]):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        base_exec = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "bank.fill",
            "external_execution_id": "TARGET",
            "external_order_namespace": "bank.order",
            "external_order_id": "ORDER",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": before_iso,
            "position_effect": "open",
        }
        orig_deal = normalize_trade_deal(base_exec, futu_account_mapping=mapping, allow_opend_refresh=False)
        seeded_payload = {
            **base_exec,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": orders,
            },
        }
        seeded_deal = normalize_trade_deal(seeded_payload, futu_account_mapping=mapping, allow_opend_refresh=False)
        res = record_normalized_trade_event(repo, seeded_deal)
        assert res.created is True
        return repo, res.event_id, orig_deal

    bad_evidence_cases = [
        (
            "default_futu_order_no_deals",
            [
                {
                    "futu_account_id": "1001",
                    "order_id": "ORDER",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "contradictory_bank_external_order_id",
            [
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "OTHER",
                    "order_id": "ORDER",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
        (
            "cross_ns_bank_with_futu_order_id",
            [
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "ORDER",
                    "order_id": "ORDER",
                    "futu_order_id": "ORDER",
                    "quantity": 1,
                    "price": "2.500000",
                    "trade_time_ms": earlier_ms,
                }
            ],
        ),
    ]
    for label, bad_orders in bad_evidence_cases:
        repo_bad, eid_bad, orig_bad = _seed_bank_order_target(f"r15_6_bad_{label}.sqlite3", bad_orders)
        with pytest.raises(ValueError, match="OpenD.*order"):
            preview_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid_bad,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r15-6 {label}",
            )
        with pytest.raises(ValueError, match="OpenD.*order"):
            persist_manual_opend_trade_time_correction(
                repo_bad,
                target_event_id=eid_bad,
                overrides={"trade_time_ms": earlier_ms},
                repair_reason=f"OpenD stored evidence: r15-6 {label}",
            )
        assert int(repo_bad.list_trade_events()[0]["event_time_ms"]) == before_ms

        # Forged provenance replay must also fail on both public entry points.
        with repo_bad._connect() as conn:
            row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid_bad,)).fetchone()[0]
            payload = json.loads(row_json)
            payload["event_time_ms"] = earlier_ms
            payload["raw_payload"]["trade_time_correction_provenance"] = {
                "schema_version": "opend_trade_time_correction.v1",
                "correction_id": _expected_opend_trade_time_correction_id(eid_bad, before_ms, earlier_ms),
                "source": "manual_trade_event_repair",
                "provider": "opend",
                "reason": "forged",
                "before_trade_time_ms": before_ms,
                "after_trade_time_ms": earlier_ms,
                "evidence_schema_version": "opend_order_evidence.v1",
                "evidence_order_ids": ["ORDER"],
                "evidence_observed_at_ms": earlier_ms + 1000,
                "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
                "corrected_at_ms": earlier_ms + 2000,
            }
            conn.execute(
                "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, eid_bad),
            )
            conn.commit()
        stored_bad = repo_bad.list_trade_events()[0]
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            verify_normalized_execution_replay(orig_bad, [stored_bad], ledger_rows=[stored_bad])
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_normalized_trade_event(repo_bad, orig_bad)
        with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
            record_broker_trade_open(repo_bad, orig_bad, persist_trade_event_fn=record_normalized_trade_event)

    # Positive control: exact bank.order/ORDER evidence succeeds across preview, commit, and both replays.
    ok_orders = [
        {
            "futu_account_id": "1001",
            "external_order_namespace": "bank.order",
            "external_order_id": "ORDER",
            "order_id": "ORDER",
            "quantity": 1,
            "price": "2.500000",
            "trade_time_ms": earlier_ms,
        }
    ]
    repo_ok, eid_ok, orig_ok = _seed_bank_order_target("r15_6_ok.sqlite3", ok_orders)
    assert preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r15-6 valid bank.order",
    )["mode"] == "dry_run"
    assert persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r15-6 valid bank.order",
    )["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
    assert record_normalized_trade_event(repo_ok, orig_ok).created is False
    assert record_broker_trade_open(
        repo_ok, orig_ok, persist_trade_event_fn=record_normalized_trade_event
    ).result.created is False

    # Multi-order aggregate evidence path: validate namespaced order identity across aggregate orders.
    from decimal import Decimal
    from src.application.ledger.writer_common import validate_opend_trade_time_evidence

    agg_base_raw = {
        "futu_account_id": "1001",
        "external_order_namespace": "bank.order",
        "external_order_id": "ORDER",
        "order_id": "ORDER",
    }
    bad_agg_default_futu = {
        **agg_base_raw,
        "opend_order_evidence": {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "multi_order_aggregate",
            "observed_at_ms": earlier_ms + 1000,
            "orders": [
                {"futu_account_id": "1001", "order_id": "ORDER", "quantity": 1, "trade_time_ms": earlier_ms},
                {"futu_account_id": "1001", "order_id": "ORDER-2", "quantity": 1, "trade_time_ms": earlier_ms + 500},
            ],
        },
    }
    with pytest.raises(ValueError, match="OpenD.*order"):
        validate_opend_trade_time_evidence(
            event_id="evt-r15-6-agg-bad-ns",
            raw_payload=bad_agg_default_futu,
            expected_contracts=Decimal("2"),
            internal_account="lx",
            require_event_physical_account=True,
        )
    bad_agg_contradictory = {
        **agg_base_raw,
        "opend_order_evidence": {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "multi_order_aggregate",
            "observed_at_ms": earlier_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "OTHER",
                    "order_id": "ORDER",
                    "quantity": 1,
                    "trade_time_ms": earlier_ms,
                },
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "ORDER-2",
                    "order_id": "ORDER-2",
                    "quantity": 1,
                    "trade_time_ms": earlier_ms + 500,
                },
            ],
        },
    }
    with pytest.raises(ValueError, match="OpenD.*order"):
        validate_opend_trade_time_evidence(
            event_id="evt-r15-6-agg-bad-oid",
            raw_payload=bad_agg_contradictory,
            expected_contracts=Decimal("2"),
            internal_account="lx",
            require_event_physical_account=True,
        )
    ok_agg = {
        **agg_base_raw,
        "opend_order_evidence": {
            "schema_version": "opend_order_evidence.v1",
            "provider": "opend",
            "classification": "multi_order_aggregate",
            "observed_at_ms": earlier_ms + 1000,
            "orders": [
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "ORDER",
                    "order_id": "ORDER",
                    "quantity": 1,
                    "trade_time_ms": earlier_ms,
                },
                {
                    "futu_account_id": "1001",
                    "external_order_namespace": "bank.order",
                    "external_order_id": "ORDER-2",
                    "order_id": "ORDER-2",
                    "quantity": 1,
                    "trade_time_ms": earlier_ms + 500,
                },
            ],
        },
    }
    agg_time, agg_oids, _agg_obs = validate_opend_trade_time_evidence(
        event_id="evt-r15-6-agg-ok",
        raw_payload=ok_agg,
        expected_contracts=Decimal("2"),
        internal_account="lx",
        require_event_physical_account=True,
    )
    assert agg_time == earlier_ms
    assert agg_oids == ["ORDER", "ORDER-2"]


def test_r15_7_opend_time_evidence_preserves_domain_namespace_case_sensitivity(
    tmp_path: Path,
) -> None:
    """R15-7: domain ExecutionIdentity treats external_id_namespace (and external_order_namespace) as case-sensitive so bank.fill/TARGET and Bank.Fill/TARGET coexist as two distinct events; OpenD time-correction evidence using lowercase bank.fill must NOT alter Bank.Fill/TARGET on preview, commit, or replay, while exact-case Bank.Fill evidence must succeed."""
    import hashlib
    import json
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.ledger.writer_trade_events import (
        _expected_opend_trade_time_correction_id,
        verify_normalized_execution_replay,
    )
    from src.application.trades.normalizer import normalize_trade_deal

    before_iso = "2026-09-17T14:30:00Z"
    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    mapping = {"1001": "lx"}

    def _exec_for_ns(deal_ns: str, *, order_ns: str | None = None, order_id: str | None = None) -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": deal_ns,
            "external_execution_id": "TARGET",
            "external_order_namespace": order_ns,
            "external_order_id": order_id,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": before_iso,
            "position_effect": "open",
        }

    # Both bank.fill/TARGET and Bank.Fill/TARGET coexist as distinct events in the same account.
    repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r15_7_bad_case.sqlite3")
    lower_deal = normalize_trade_deal(_exec_for_ns("bank.fill"), futu_account_mapping=mapping, allow_opend_refresh=False)
    res_lower = record_normalized_trade_event(repo, lower_deal)
    assert res_lower.created is True

    upper_base = _exec_for_ns("Bank.Fill")
    upper_orig = normalize_trade_deal(upper_base, futu_account_mapping=mapping, allow_opend_refresh=False)
    upper_with_lowercase_evidence = normalize_trade_deal(
        {
            **upper_base,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "order_id": "O-LOWER-EV",
                        "external_id_namespace": "bank.fill",
                        "external_execution_id": "TARGET",
                        "deal_ids": ["TARGET"],
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": earlier_ms,
                    }
                ],
            },
        },
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    res_upper = record_normalized_trade_event(repo, upper_with_lowercase_evidence)
    assert res_upper.created is True
    assert res_upper.event_id != res_lower.event_id
    assert len(repo.list_trade_events()) == 2

    # Lowercase bank.fill evidence MUST NOT alter Bank.Fill/TARGET.
    with pytest.raises(ValueError, match="OpenD.*deal.?id"):
        preview_manual_opend_trade_time_correction(
            repo,
            target_event_id=res_upper.event_id,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r15-7 lowercase evidence on Bank.Fill",
        )
    with pytest.raises(ValueError, match="OpenD.*deal.?id"):
        persist_manual_opend_trade_time_correction(
            repo,
            target_event_id=res_upper.event_id,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r15-7 lowercase evidence on Bank.Fill",
        )
    upper_row = next(row for row in repo.list_trade_events() if row["event_id"] == res_upper.event_id)
    assert int(upper_row["event_time_ms"]) == before_ms

    # Forged provenance using lowercase evidence must also be rejected on replay on both public entry points.
    with repo._connect() as conn:
        row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (res_upper.event_id,)).fetchone()[0]
        payload = json.loads(row_json)
        payload["event_time_ms"] = earlier_ms
        payload["raw_payload"]["trade_time_correction_provenance"] = {
            "schema_version": "opend_trade_time_correction.v1",
            "correction_id": _expected_opend_trade_time_correction_id(res_upper.event_id, before_ms, earlier_ms),
            "source": "manual_trade_event_repair",
            "provider": "opend",
            "reason": "forged",
            "before_trade_time_ms": before_ms,
            "after_trade_time_ms": earlier_ms,
            "evidence_schema_version": "opend_order_evidence.v1",
            "evidence_order_ids": ["O-LOWER-EV"],
            "evidence_observed_at_ms": earlier_ms + 1000,
            "expected_before_sha256": hashlib.sha256(row_json.encode("utf-8")).hexdigest(),
            "corrected_at_ms": earlier_ms + 2000,
        }
        conn.execute(
            "UPDATE trade_events SET event_json = ?, trade_time_ms = ? WHERE event_id = ?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True), earlier_ms, res_upper.event_id),
        )
        conn.commit()
    all_rows = repo.list_trade_events()
    stored_upper = [row for row in all_rows if row["event_id"] == res_upper.event_id]
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        verify_normalized_execution_replay(upper_orig, stored_upper, ledger_rows=all_rows)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, upper_orig)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, upper_orig, persist_trade_event_fn=record_normalized_trade_event)

    # Order namespace case sensitivity: Bank.Order/ORDER rejects lowercase bank.order/ORDER evidence.
    repo_order = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r15_7_order_case.sqlite3")
    upper_order_base = _exec_for_ns("Bank.Fill", order_ns="Bank.Order", order_id="ORDER")
    upper_order_deal = normalize_trade_deal(
        {
            **upper_order_base,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "external_order_namespace": "bank.order",
                        "external_order_id": "ORDER",
                        "order_id": "ORDER",
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": earlier_ms,
                    }
                ],
            },
        },
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    res_order = record_normalized_trade_event(repo_order, upper_order_deal)
    with pytest.raises(ValueError, match="OpenD.*order"):
        preview_manual_opend_trade_time_correction(
            repo_order,
            target_event_id=res_order.event_id,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r15-7 lowercase order ns",
        )

    # Positive control: exact-case Bank.Fill/TARGET evidence succeeds across preview, commit, and both replays.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r15_7_ok_case.sqlite3")
    ok_deal = normalize_trade_deal(
        {
            **upper_base,
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "single_order",
                "observed_at_ms": earlier_ms + 1000,
                "orders": [
                    {
                        "futu_account_id": "1001",
                        "order_id": "O-UPPER-EV",
                        "external_id_namespace": "Bank.Fill",
                        "external_execution_id": "TARGET",
                        "deal_ids": ["TARGET"],
                        "quantity": 1,
                        "price": "2.500000",
                        "trade_time_ms": earlier_ms,
                    }
                ],
            },
        },
        futu_account_mapping=mapping,
        allow_opend_refresh=False,
    )
    res_ok = record_normalized_trade_event(repo_ok, ok_deal)
    assert preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=res_ok.event_id,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r15-7 exact Bank.Fill",
    )["mode"] == "dry_run"
    assert persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=res_ok.event_id,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r15-7 exact Bank.Fill",
    )["mode"] == "applied"
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == earlier_ms
    assert record_normalized_trade_event(repo_ok, upper_orig).created is False
    assert record_broker_trade_open(
        repo_ok, upper_orig, persist_trade_event_fn=record_normalized_trade_event
    ).result.created is False


def test_r16_1_standard_wrapper_canonicalizes_nested_alias_in_dto_event_and_position(
    tmp_path: Path,
) -> None:
    """R16-1: configured symbol alias inside nested/direct standard execution must canonicalize DTO, execution_input, contract_key, and position_key to NVDA while preserving raw spelling in source evidence; all symmetric alias shapes and canonical replay must be idempotent across both public write entry points."""
    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.resolver import resolve_trade_deal

    mapping = {"1001": "lx"}
    cfg = {"intake": {"symbol_aliases": {"CHIP": "NVDA", "GPU": "NVDA"}}}

    def _base_exec(deal_id: str, *, symbol: str = "NVDA") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "source_code": "US.NVDA260918P95000",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    cases = [
        (
            "outer_canonical_nested_alias",
            lambda did: {
                "underlying_symbol": "NVDA",
                "code": "US.NVDA260918P95000",
                "execution_input": _base_exec(did, symbol="CHIP"),
            },
            "CHIP",
        ),
        (
            "outer_alias_nested_canonical",
            lambda did: {
                "underlying_symbol": "CHIP",
                "code": "US.NVDA260918P95000",
                "execution_input": _base_exec(did, symbol="NVDA"),
            },
            "CHIP",
        ),
        (
            "dual_aliases",
            lambda did: {
                "underlying_symbol": "CHIP",
                "code": "US.NVDA260918P95000",
                "execution_input": _base_exec(did, symbol="GPU"),
            },
            "GPU",
        ),
        (
            "direct_standard_alias",
            lambda did: _base_exec(did, symbol="CHIP"),
            "CHIP",
        ),
    ]

    for label, payload_fn, raw_alias in cases:
        for mode in ("normalized", "broker_open"):
            deal_id = f"deal-r16-1-{label}-{mode}"
            repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r16_1_{label}_{mode}.sqlite3")
            payload = payload_fn(deal_id)
            deal = normalize_trade_deal(
                payload,
                futu_account_mapping=mapping,
                config=cfg,
                allow_opend_refresh=False,
            )
            assert deal.execution_input["errors"] == [], (label, deal.execution_input["errors"])
            assert deal.symbol == "NVDA", (label, deal.symbol)
            assert deal.execution_input["instrument_ref"]["symbol"] == "NVDA", (
                label,
                deal.execution_input["instrument_ref"]["symbol"],
            )
            # Raw spelling preserved in source diagnostics / raw_payload.
            raw_fields = deal.normalization_diagnostics["symbol"]["raw_fields"]
            assert raw_alias in raw_fields.values(), (label, raw_fields)

            preview = resolve_trade_deal(deal, repo=repo, state=None, apply_changes=False, config=cfg)
            assert (preview.status, preview.reason) == ("dry_run", "preview_open"), (label, preview)
            assert preview.operations[0].fields["symbol"] == "NVDA"
            assert repo.list_trade_events() == []

            if mode == "normalized":
                assert record_normalized_trade_event(repo, deal, config=cfg).created is True
                assert record_normalized_trade_event(repo, deal, config=cfg).created is False
                assert (
                    record_broker_trade_open(
                        repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                    ).result.created
                    is False
                )
            else:
                assert (
                    record_broker_trade_open(
                        repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                    ).result.created
                    is True
                )
                assert (
                    record_broker_trade_open(
                        repo, deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                    ).result.created
                    is False
                )
                assert record_normalized_trade_event(repo, deal, config=cfg).created is False

            events = repo.list_trade_events()
            lots = repo.list_position_lots()
            assert len(events) == 1
            assert len(lots) == 1
            assert events[0]["contract_key"]["underlying_symbol"] == "NVDA", label
            assert events[0]["raw_payload"]["execution_input"]["instrument_ref"]["symbol"] == "NVDA", label
            assert events[0]["raw_payload"]["_normalized_symbol_aliases"].get(raw_alias) == "NVDA", label
            pos_key = str(lots[0]["fields"].get("position_key") or "")
            assert "NVDA" in pos_key and raw_alias not in pos_key, (label, pos_key)
            assert lots[0]["fields"]["contract_key"]["underlying_symbol"] == "NVDA", (label, lots[0]["fields"])

            # Replaying with canonical NVDA (both with config and without config) must be idempotent.
            canonical_payload = {
                "underlying_symbol": "NVDA",
                "code": "US.NVDA260918P95000",
                "execution_input": _base_exec(deal_id, symbol="NVDA"),
            }
            for replay_cfg in (cfg, None):
                canonical_deal = normalize_trade_deal(
                    canonical_payload,
                    futu_account_mapping=mapping,
                    config=replay_cfg,
                    allow_opend_refresh=False,
                )
                assert canonical_deal.execution_input["errors"] == []
                assert record_normalized_trade_event(repo, canonical_deal, config=replay_cfg).created is False
                assert (
                    record_broker_trade_open(
                        repo, canonical_deal, persist_trade_event_fn=record_normalized_trade_event, config=replay_cfg
                    ).result.created
                    is False
                )

            # Cross-shape alias replay (outer alias + nested canonical, outer canonical + nested alias, dual aliases).
            for cross_label, cross_fn, _ in cases:
                cross_deal = normalize_trade_deal(
                    cross_fn(deal_id),
                    futu_account_mapping=mapping,
                    config=cfg,
                    allow_opend_refresh=False,
                )
                assert cross_deal.execution_input["errors"] == [], (label, cross_label)
                assert record_normalized_trade_event(repo, cross_deal, config=cfg).created is False
                assert (
                    record_broker_trade_open(
                        repo, cross_deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg
                    ).result.created
                    is False
                )


def test_r16_2_writer_rejects_forged_dto_diagnostics_aliases_and_uses_trusted_config(
    tmp_path: Path,
) -> None:
    """R16-2: write boundaries must never trust mutable DTO.normalization_diagnostics or incoming raw _normalized_symbol_aliases; unconfigured TSLA->NVDA forged diagnostics must be rejected with zero writes on both public entry points, while trusted config aliases work even with empty diagnostics."""
    from dataclasses import replace
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.resolver import resolve_trade_deal

    mapping = {"1001": "lx"}
    cfg_chip_only = {"intake": {"symbol_aliases": {"CHIP": "NVDA"}}}

    def _base_exec(deal_id: str, *, symbol: str = "NVDA") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"order-{deal_id}",
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    # Forged DTO diagnostics claiming TSLA -> NVDA when TSLA is NOT configured must fail on first write with zero writes.
    for cfg_label, write_cfg in (("no_config", None), ("only_chip_configured", cfg_chip_only)):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r16_2_forged_{cfg_label}.sqlite3")
        base_deal = normalize_trade_deal(
            _base_exec(f"deal-r16-2-forged-{cfg_label}"),
            futu_account_mapping=mapping,
            config=write_cfg,
            allow_opend_refresh=False,
        )
        forged_deal = replace(
            base_deal,
            raw_payload={
                "underlying_symbol": "TSLA",
                "_normalized_symbol_aliases": {"TSLA": "NVDA"},
                "execution_input": _base_exec(f"deal-r16-2-forged-{cfg_label}"),
            },
            normalization_diagnostics={
                "symbol": {
                    "canonical": "NVDA",
                    "raw_fields": {"underlying_symbol": "TSLA"},
                    "resolved_fields": {"underlying_symbol": "NVDA"},
                    "configured_aliases": {"TSLA": "NVDA"},
                },
                "execution_input": {"errors": []},
            },
        )
        if write_cfg is None:
            with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
                record_normalized_trade_event(repo, forged_deal)
            with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
                record_broker_trade_open(
                    repo, forged_deal, persist_trade_event_fn=record_normalized_trade_event
                )
        else:
            with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
                record_normalized_trade_event(repo, forged_deal, config=write_cfg)
            with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
                record_broker_trade_open(
                    repo, forged_deal, persist_trade_event_fn=record_normalized_trade_event, config=write_cfg
                )
        assert repo.list_trade_events() == []
        assert repo.list_position_lots() == []

    # Forged diagnostics must also fail on replay against an already-stored NVDA event.
    repo_replay = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r16_2_forged_replay.sqlite3")
    clean_deal = normalize_trade_deal(
        _base_exec("deal-r16-2-replay"),
        futu_account_mapping=mapping,
        config=cfg_chip_only,
        allow_opend_refresh=False,
    )
    assert record_normalized_trade_event(repo_replay, clean_deal, config=cfg_chip_only).created is True
    forged_replay = replace(
        clean_deal,
        raw_payload={
            "underlying_symbol": "TSLA",
            "_normalized_symbol_aliases": {"TSLA": "NVDA"},
            "execution_input": _base_exec("deal-r16-2-replay"),
        },
        normalization_diagnostics={
            "symbol": {
                "canonical": "NVDA",
                "raw_fields": {"underlying_symbol": "TSLA"},
                "resolved_fields": {"underlying_symbol": "NVDA"},
                "configured_aliases": {"TSLA": "NVDA"},
            },
            "execution_input": {"errors": []},
        },
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo_replay, forged_replay, config=cfg_chip_only)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(
            repo_replay, forged_replay, persist_trade_event_fn=record_normalized_trade_event, config=cfg_chip_only
        )

    # Positive control: trusted config enables CHIP->NVDA even when DTO.normalization_diagnostics is empty.
    repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / "r16_2_trusted_cfg.sqlite3")
    chip_payload = {
        "underlying_symbol": "CHIP",
        "execution_input": _base_exec("deal-r16-2-trusted"),
    }
    chip_deal = normalize_trade_deal(
        chip_payload,
        futu_account_mapping=mapping,
        config=cfg_chip_only,
        allow_opend_refresh=False,
    )
    stripped_diag_deal = replace(chip_deal, normalization_diagnostics={})
    res = resolve_trade_deal(stripped_diag_deal, repo=repo_ok, state=None, apply_changes=True, config=cfg_chip_only)
    assert (res.status, res.reason) == ("applied", "applied_open")
    stored = repo_ok.list_trade_events()
    assert len(stored) == 1
    assert stored[0]["raw_payload"]["_normalized_symbol_aliases"] == {"CHIP": "NVDA"}
    assert record_normalized_trade_event(repo_ok, stripped_diag_deal, config=cfg_chip_only).created is False
    assert (
        record_broker_trade_open(
            repo_ok, stripped_diag_deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg_chip_only
        ).result.created
        is False
    )


def test_r16_3_standard_declaration_order_alias_conflict_fails_in_normalize_and_preview(
    tmp_path: Path,
) -> None:
    """R16-3: order alias conflict (e.g. futu.order/O1 + futu_order_id=OTHER) and symmetric alias conflicts inside a direct standard declaration or wrapped execution_input must fail in normalize_trade_deal and preview (unresolved/execution_admission_failed), matching commit with zero writes."""
    import pytest

    from src.application.ledger.api import record_broker_trade_open, record_normalized_trade_event
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.resolver import resolve_trade_deal

    mapping = {"1001": "lx"}

    def _base_exec(deal_id: str, *, order_ns: str = "futu.order", order_id: str = "O1") -> dict:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu-real-1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "95",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "data_type": "execution",
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": order_ns,
            "external_order_id": order_id,
            "side": "sell",
            "quantity": "1",
            "quantity_unit": "contract",
            "price": "2.5",
            "currency": "USD",
            "occurred_at_utc": "2026-09-17T14:30:00Z",
            "position_effect": "open",
        }

    conflict_specs = [
        ("futu_order_id_conflict", "futu.order", "O1", {"futu_order_id": "OTHER"}),
        ("orderID_conflict", "futu.order", "O1", {"orderID": "OTHER"}),
        ("order_id_conflict", "futu.order", "O1", {"order_id": "OTHER"}),
        ("broker_order_id_conflict", "futu.order", "O1", {"broker_order_id": "OTHER"}),
        ("cross_ns_bank_with_futu_order_id", "bank.order", "O1", {"futu_order_id": "O1"}),
        ("dealt_price_conflict", "futu.order", "O1", {"dealt_price": "9.9"}),
        ("qty_conflict", "futu.order", "O1", {"qty": "5"}),
        ("trd_side_conflict", "futu.order", "O1", {"trd_side": "BUY"}),
        ("underlying_symbol_conflict", "futu.order", "O1", {"underlying_symbol": "TSLA"}),
        ("futu_account_id_conflict", "futu.order", "O1", {"futu_account_id": "2002"}),
        ("deal_id_conflict", "futu.order", "O1", {"deal_id": "OTHER_DEAL"}),
    ]

    for label, order_ns, order_id, conflict_fields in conflict_specs:
        deal_id = f"deal-r16-3-{label}"
        clean_decl = _base_exec(deal_id, order_ns=order_ns, order_id=order_id)
        shapes = [
            ("direct_standard", {**clean_decl, **conflict_fields}),
            ("wrapped_inside_execution_input", {"execution_input": {**clean_decl, **conflict_fields}}),
            ("outer_wrapper", {**conflict_fields, "execution_input": clean_decl}),
        ]
        for shape_label, payload in shapes:
            repo = ledger_repository.SQLiteOptionPositionsRepository(
                tmp_path / f"r16_3_{label}_{shape_label}.sqlite3"
            )
            deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
            assert deal.execution_input["errors"], (label, shape_label)

            preview = resolve_trade_deal(deal, repo=repo, state=None, apply_changes=False)
            assert (preview.status, preview.reason) == ("unresolved", "execution_admission_failed"), (
                label,
                shape_label,
                preview,
            )
            confirm = resolve_trade_deal(deal, repo=repo, state=None, apply_changes=True)
            assert (confirm.status, confirm.reason) == ("unresolved", "execution_admission_failed"), (
                label,
                shape_label,
                confirm,
            )
            with pytest.raises(ValueError, match="trade_execution_"):
                record_normalized_trade_event(repo, deal)
            with pytest.raises(ValueError, match="trade_execution_"):
                record_broker_trade_open(repo, deal, persist_trade_event_fn=record_normalized_trade_event)
            assert repo.list_trade_events() == []
            assert repo.list_position_lots() == []

    # Positive control: consistent futu_order_id=O1 passes normalize, preview, confirm, and replay across all 3 shapes.
    for shape_label, make_payload in (
        ("direct_standard", lambda did: {**_base_exec(did), "futu_order_id": "O1"}),
        ("wrapped_inside_execution_input", lambda did: {"execution_input": {**_base_exec(did), "futu_order_id": "O1"}}),
        ("outer_wrapper", lambda did: {"futu_order_id": "O1", "execution_input": _base_exec(did)}),
    ):
        repo_ok = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / f"r16_3_ok_{shape_label}.sqlite3")
        ok_deal = normalize_trade_deal(
            make_payload(f"deal-r16-3-ok-{shape_label}"),
            futu_account_mapping=mapping,
            allow_opend_refresh=False,
        )
        assert ok_deal.execution_input["errors"] == [], shape_label
        preview_ok = resolve_trade_deal(ok_deal, repo=repo_ok, state=None, apply_changes=False)
        assert (preview_ok.status, preview_ok.reason) == ("dry_run", "preview_open"), shape_label
        confirm_ok = resolve_trade_deal(ok_deal, repo=repo_ok, state=None, apply_changes=True)
        assert (confirm_ok.status, confirm_ok.reason) == ("applied", "applied_open"), shape_label
        assert record_normalized_trade_event(repo_ok, ok_deal).created is False
        assert (
            record_broker_trade_open(
                repo_ok, ok_deal, persist_trade_event_fn=record_normalized_trade_event
            ).result.created
            is False
        )


def test_r16_4_opend_time_correction_distinguishes_same_order_id_across_namespaces(
    tmp_path: Path,
) -> None:
    """R16-4: historical 2-contract open backed by futu.order/O1 (D1) and bank.order/O1 (D2) must NOT be rejected as duplicate bare order ID; preview, commit, provenance, readback, and dual-entry replay must distinguish (order_namespace, order_id) case-sensitively while still rejecting same-namespace duplicate O1."""
    import json
    import pytest

    from domain.domain.ledger.events import ContractKey, TradeEvent
    from src.application.ledger.api import (
        record_broker_trade_open,
        record_normalized_trade_event,
    )
    from src.application.ledger.writer import persist_trade_event_object
    from src.application.ledger.interventions import (
        persist_manual_opend_trade_time_correction,
        preview_manual_opend_trade_time_correction,
    )
    from src.application.trades.normalizer import NormalizedTradeDeal

    before_ms = 1_789_655_400_000
    earlier_ms = before_ms - 86_400_000
    later_ms = earlier_ms + 500

    def _seed_historical_open(db_name: str, orders: list[dict]):
        repo = ledger_repository.SQLiteOptionPositionsRepository(tmp_path / db_name)
        raw_payload = {
            "source_type": "broker_trade_event",
            "source": "api",
            "futu_account_id": "1001",
            "side": "sell",
            "opend_order_evidence": {
                "schema_version": "opend_order_evidence.v1",
                "provider": "opend",
                "classification": "multi_order_aggregate",
                "observed_at_ms": earlier_ms + 1000,
                "orders": orders,
            },
        }
        event = TradeEvent(
            event_id="futu:lx:1001:D1",
            event_type="open",
            event_time_ms=before_ms,
            contract_key=ContractKey.from_values(
                broker="富途",
                account="lx",
                underlying_symbol="NVDA",
                option_type="put",
                strike=95.0,
                expiration_ymd="2026-09-18",
            ),
            contracts=2,
            price=2.5,
            currency="USD",
            source="opend_push",
            multiplier=100,
            fees=0.0,
            raw_payload=raw_payload,
        )
        res = persist_trade_event_object(repo, event)
        assert res.created is True
        replay_deal = NormalizedTradeDeal(
            broker="富途",
            futu_account_id="1001",
            internal_account="lx",
            deal_id="D1",
            order_id=None,
            symbol="NVDA",
            option_type="put",
            side="sell",
            position_effect="open",
            contracts=2,
            price=2.5,
            strike=95.0,
            multiplier=100,
            multiplier_source=None,
            expiration_ymd="2026-09-18",
            currency="USD",
            trade_time_ms=before_ms,
            raw_payload={
                "source_type": "broker_trade_event",
                "source": "api",
                "futu_account_id": "1001",
                "side": "sell",
                "external_event_key": event.event_id,
                "source_deal_id": "D1",
            },
        )
        return repo, res.event_id, replay_deal

    # Positive case 1: futu.order/O1 (D1) and bank.order/O1 (D2).
    cross_ns_orders = [
        {
            "futu_account_id": "1001",
            "external_order_namespace": "futu.order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D1",
            "quantity": 1,
            "trade_time_ms": earlier_ms,
        },
        {
            "futu_account_id": "1001",
            "external_order_namespace": "bank.order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D2",
            "quantity": 1,
            "trade_time_ms": later_ms,
        },
    ]
    repo_ok, eid_ok, replay_ok = _seed_historical_open("r16_4_cross_ns.sqlite3", cross_ns_orders)
    # Match exact source_deal_id on seeded row so non-standard replay hits audited trade-time correction verification.
    with repo_ok._connect() as conn:
        row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid_ok,)).fetchone()[0]
        seeded_payload = json.loads(row_json)
        seeded_payload["raw_payload"]["external_event_key"] = eid_ok
        seeded_payload["raw_payload"]["source_deal_id"] = replay_ok.deal_id
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(seeded_payload, ensure_ascii=False, sort_keys=True), eid_ok),
        )
        conn.commit()

    expected_identities = [
        {"external_order_namespace": "bank.order", "order_id": "O1"},
        {"external_order_namespace": "futu.order", "order_id": "O1"},
    ]
    preview = preview_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r16-4 cross-namespace O1",
    )
    assert preview["mode"] == "dry_run"
    assert preview["after_trade_time_ms"] == earlier_ms
    assert preview["evidence_order_identities"] == expected_identities
    assert int(repo_ok.list_trade_events()[0]["event_time_ms"]) == before_ms

    applied = persist_manual_opend_trade_time_correction(
        repo_ok,
        target_event_id=eid_ok,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r16-4 cross-namespace O1",
    )
    assert applied["mode"] == "applied"
    assert applied["evidence_order_identities"] == expected_identities

    stored = repo_ok.list_trade_events()[0]
    assert int(stored["event_time_ms"]) == earlier_ms
    prov = stored["raw_payload"]["trade_time_correction_provenance"]
    assert prov["evidence_order_identities"] == expected_identities

    # Both public write entry points replay idempotently after controlled time correction.
    assert record_normalized_trade_event(repo_ok, replay_ok).created is False
    assert (
        record_broker_trade_open(
            repo_ok, replay_ok, persist_trade_event_fn=record_normalized_trade_event
        ).result.created
        is False
    )

    # Tampering with or stripping evidence_order_identities when bare order IDs collide must break replay verification.
    with repo_ok._connect() as conn:
        row_json = conn.execute("SELECT event_json FROM trade_events WHERE event_id = ?", (eid_ok,)).fetchone()[0]
        tampered = json.loads(row_json)
        tampered["raw_payload"]["trade_time_correction_provenance"].pop("evidence_order_identities", None)
        conn.execute(
            "UPDATE trade_events SET event_json = ? WHERE event_id = ?",
            (json.dumps(tampered, ensure_ascii=False, sort_keys=True), eid_ok),
        )
        conn.commit()
    with pytest.raises(ValueError, match="trade event conflict"):
        record_normalized_trade_event(repo_ok, replay_ok)
    with pytest.raises(ValueError, match="trade event conflict"):
        record_broker_trade_open(repo_ok, replay_ok, persist_trade_event_fn=record_normalized_trade_event)

    # Positive case 2 (case-sensitive namespaces): Bank.Order/O1 vs bank.order/O1 are distinct.
    case_orders = [
        {
            "futu_account_id": "1001",
            "external_order_namespace": "Bank.Order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D1",
            "quantity": 1,
            "trade_time_ms": earlier_ms,
        },
        {
            "futu_account_id": "1001",
            "external_order_namespace": "bank.order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D2",
            "quantity": 1,
            "trade_time_ms": later_ms,
        },
    ]
    repo_case, eid_case, _ = _seed_historical_open("r16_4_case_ns.sqlite3", case_orders)
    preview_case = preview_manual_opend_trade_time_correction(
        repo_case,
        target_event_id=eid_case,
        overrides={"trade_time_ms": earlier_ms},
        repair_reason="OpenD stored evidence: r16-4 case-sensitive O1",
    )
    assert preview_case["mode"] == "dry_run"
    assert preview_case["evidence_order_identities"] == [
        {"external_order_namespace": "Bank.Order", "order_id": "O1"},
        {"external_order_namespace": "bank.order", "order_id": "O1"},
    ]

    # Negative control: duplicate same-namespace futu.order/O1 must still be rejected with zero mutation.
    dup_same_ns_orders = [
        {
            "futu_account_id": "1001",
            "external_order_namespace": "futu.order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D1",
            "quantity": 1,
            "trade_time_ms": earlier_ms,
        },
        {
            "futu_account_id": "1001",
            "external_order_namespace": "futu.order",
            "external_order_id": "O1",
            "order_id": "O1",
            "deal_id": "D2",
            "quantity": 1,
            "trade_time_ms": later_ms,
        },
    ]
    repo_dup, eid_dup, _ = _seed_historical_open("r16_4_dup_same_ns.sqlite3", dup_same_ns_orders)
    with pytest.raises(ValueError, match="OpenD order ids must be unique"):
        preview_manual_opend_trade_time_correction(
            repo_dup,
            target_event_id=eid_dup,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r16-4 same-ns dup O1",
        )
    with pytest.raises(ValueError, match="OpenD order ids must be unique"):
        persist_manual_opend_trade_time_correction(
            repo_dup,
            target_event_id=eid_dup,
            overrides={"trade_time_ms": earlier_ms},
            repair_reason="OpenD stored evidence: r16-4 same-ns dup O1",
        )
    assert int(repo_dup.list_trade_events()[0]["event_time_ms"]) == before_ms


def test_r17_1_v4683_legacy_alias_booked_row_compatible_replay(tmp_path: Path) -> None:
    """R17-1: legacy v4.6.83 rows booked with nested alias symbol (CHIP) must replay compatibly under trusted config CHIP->NVDA without mutating history/lots/receipts, while rejecting unconfigured aliases or genuine contract changes."""
    import pytest
    from src.application.ledger.api import (
        record_broker_trade_open,
        record_normalized_trade_event,
    )
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades.normalizer import normalize_trade_deal

    cfg = {"intake": {"symbol_aliases": {"CHIP": "NVDA"}}}

    def _std_exec(deal_id: str, *, symbol: str = "CHIP", strike: str = "100", order_id: str | None = "O1") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu:REAL:1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": strike,
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "side": "sell",
            "position_effect": "open",
            "quantity": "1",
            "price": "2.50",
            "currency": "USD",
            "occurred_at_utc": "2026-09-07T02:30:00Z",
        }
        if order_id is not None:
            payload["external_order_namespace"] = "futu.order"
            payload["external_order_id"] = order_id
        return payload

    # Simulate v4.6.83 (854a4b123): standard execution booked without canonicalizing nested CHIP -> NVDA.
    repo = SQLiteOptionPositionsRepository(tmp_path / "r17_1_legacy_chip.sqlite3")
    raw_chip = _std_exec("deal-r17-1-legacy")
    legacy_deal = normalize_trade_deal(raw_chip, futu_account_mapping={"1001": "lx"}, config=None, allow_opend_refresh=False)
    assert legacy_deal.symbol == "CHIP"
    assert legacy_deal.execution_input["instrument_ref"]["symbol"] == "CHIP"
    first = record_normalized_trade_event(repo, legacy_deal, config=None)
    assert first.created is True
    orig_events = repo.list_trade_events()
    orig_lots = repo.list_position_lots()
    assert len(orig_events) == len(orig_lots) == 1
    assert orig_events[0]["contract_key"]["underlying_symbol"] == "CHIP"
    assert orig_events[0]["raw_payload"]["execution_input"]["instrument_ref"]["symbol"] == "CHIP"
    assert orig_lots[0]["fields"]["contract_key"]["underlying_symbol"] == "CHIP"

    # Under target version + trusted config CHIP->NVDA, incoming normalizes to NVDA.
    incoming_from_chip = normalize_trade_deal(raw_chip, futu_account_mapping={"1001": "lx"}, config=cfg, allow_opend_refresh=False)
    assert incoming_from_chip.symbol == "NVDA"
    assert incoming_from_chip.execution_input["instrument_ref"]["symbol"] == "NVDA"

    # Both public write entry points replay compatibly and preserve original CHIP history, position lot, and receipt.
    replayed_event = record_normalized_trade_event(repo, incoming_from_chip, config=cfg)
    assert replayed_event.created is False
    assert replayed_event.event_id == first.event_id
    assert replayed_event.lot_id == first.lot_id

    replayed_open = record_broker_trade_open(
        repo,
        incoming_from_chip,
        persist_trade_event_fn=record_normalized_trade_event,
        config=cfg,
    )
    assert replayed_open.result.created is False
    assert replayed_open.result.event_id == first.event_id
    assert replayed_open.result.lot_id == first.lot_id
    assert replayed_open.fields["symbol"] == "CHIP"

    # Resolver deduplication against the legacy CHIP row must also succeed with trusted config.
    resolved = resolve_trade_deal(incoming_from_chip, repo=repo, state={}, apply_changes=True, config=cfg)
    assert (resolved.status, resolved.reason) == ("skipped", "ledger_recorded")

    # History and position lots remain completely unchanged.
    assert repo.list_trade_events() == orig_events
    assert repo.list_position_lots() == orig_lots

    # Also verify canonical NVDA spelling replay under trusted config succeeds identically.
    incoming_from_nvda = normalize_trade_deal(
        _std_exec("deal-r17-1-legacy", symbol="NVDA"),
        futu_account_mapping={"1001": "lx"},
        config=cfg,
        allow_opend_refresh=False,
    )
    assert record_normalized_trade_event(repo, incoming_from_nvda, config=cfg).created is False
    assert (
        record_broker_trade_open(
            repo,
            incoming_from_nvda,
            persist_trade_event_fn=record_normalized_trade_event,
            config=cfg,
        ).result.created
        is False
    )

    # Negative controls: without trusted config or with genuine contract change (TSLA / strike change), both entry points reject.
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, incoming_from_nvda, config=None)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, incoming_from_nvda, persist_trade_event_fn=record_normalized_trade_event, config=None)

    wrong_sym_deal = normalize_trade_deal(
        _std_exec("deal-r17-1-legacy", symbol="TSLA"),
        futu_account_mapping={"1001": "lx"},
        config=cfg,
        allow_opend_refresh=False,
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, wrong_sym_deal, config=cfg)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, wrong_sym_deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg)

    wrong_strike_deal = normalize_trade_deal(
        _std_exec("deal-r17-1-legacy", symbol="CHIP", strike="105"),
        futu_account_mapping={"1001": "lx"},
        config=cfg,
        allow_opend_refresh=False,
    )
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_normalized_trade_event(repo, wrong_strike_deal, config=cfg)
    with pytest.raises(ValueError, match="trade_execution_economic_conflict"):
        record_broker_trade_open(repo, wrong_strike_deal, persist_trade_event_fn=record_normalized_trade_event, config=cfg)

    assert repo.list_trade_events() == orig_events
    assert repo.list_position_lots() == orig_lots


def test_r17_2_inbox_alias_replay_bidirectional_without_poisoning(tmp_path: Path) -> None:
    """R17-2: Inbox economic comparison must reuse trusted-config contract normalization so CHIP->NVDA and NVDA->CHIP replays return skipped/duplicate while preserving both raw evidences and still rejecting unconfigured aliases or true conflicts."""
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades import auto_intake
    from src.application.trades.inbox import (
        read_trade_payload,
        read_trade_source_evidence,
        trade_payload_evidence_ref,
    )
    from src.application.trades.inbox_authority import resolve_execution_inbox_path

    cfg = {"intake": {"symbol_aliases": {"CHIP": "NVDA"}}}

    def _std_exec(deal_id: str, *, symbol: str) -> dict[str, Any]:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu:REAL:1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": symbol,
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "100",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"ord-{deal_id}",
            "side": "sell",
            "position_effect": "open",
            "quantity": "1",
            "price": "2.50",
            "currency": "USD",
            "occurred_at_utc": "2026-09-07T02:30:00Z",
            "status": "OK",
        }

    def _run_intake(repo: Any, base: Path, payload: dict[str, Any], *, config: dict[str, Any] | None) -> dict[str, Any]:
        return auto_intake._process_payload(
            payload,
            repo=repo,
            state_path=base / "state.json",
            inbox_path=base / "inbox.sqlite3",
            audit_path=base / "audit.jsonl",
            account_mapping={"1001": "lx"},
            futu_account_ids=["1001"],
            apply_changes=True,
            host="127.0.0.1",
            port=11111,
            config=config,
            allow_external_lookup=False,
            source="push",
        )

    # Forward direction: CHIP -> CHIP -> NVDA -> CHIP
    fwd_dir = tmp_path / "fwd"
    fwd_dir.mkdir()
    repo_fwd = SQLiteOptionPositionsRepository(fwd_dir / "ledger.sqlite3")
    chip_payload = _std_exec("deal-r17-2-fwd", symbol="CHIP")
    nvda_payload = _std_exec("deal-r17-2-fwd", symbol="NVDA")

    r1 = _run_intake(repo_fwd, fwd_dir, chip_payload, config=cfg)
    assert (r1["status"], r1["reason"]) == ("applied", "applied_open"), r1
    r2 = _run_intake(repo_fwd, fwd_dir, chip_payload, config=cfg)
    assert (r2["status"], r2["reason"]) == ("skipped", "duplicate"), r2
    r3 = _run_intake(repo_fwd, fwd_dir, nvda_payload, config=cfg)
    assert (r3["status"], r3["reason"]) == ("skipped", "duplicate"), r3
    r4 = _run_intake(repo_fwd, fwd_dir, chip_payload, config=cfg)
    assert (r4["status"], r4["reason"]) == ("skipped", "duplicate"), r4

    inbox_fwd = resolve_execution_inbox_path(repo_fwd, fwd_dir / "inbox.sqlite3")
    stored_fwd = read_trade_payload(inbox_fwd, inbox_id=r1["inbox_id"])
    assert stored_fwd is not None
    assert (stored_fwd["status"], stored_fwd["result_reason"]) == ("handled", "applied_open")
    ev_fwd = read_trade_source_evidence(inbox_fwd, evidence_ref=trade_payload_evidence_ref(r1["inbox_id"]))
    assert {item["raw_payload"]["instrument_ref"]["symbol"] for item in ev_fwd} == {"CHIP", "NVDA"}
    assert len(repo_fwd.list_trade_events()) == 1
    assert repo_fwd.list_trade_events()[0]["contract_key"]["underlying_symbol"] == "NVDA"

    # Reverse direction: NVDA -> CHIP -> NVDA
    rev_dir = tmp_path / "rev"
    rev_dir.mkdir()
    repo_rev = SQLiteOptionPositionsRepository(rev_dir / "ledger.sqlite3")
    rev_nvda = _std_exec("deal-r17-2-rev", symbol="NVDA")
    rev_chip = _std_exec("deal-r17-2-rev", symbol="CHIP")

    rv1 = _run_intake(repo_rev, rev_dir, rev_nvda, config=cfg)
    assert (rv1["status"], rv1["reason"]) == ("applied", "applied_open"), rv1
    rv2 = _run_intake(repo_rev, rev_dir, rev_chip, config=cfg)
    assert (rv2["status"], rv2["reason"]) == ("skipped", "duplicate"), rv2
    rv3 = _run_intake(repo_rev, rev_dir, rev_nvda, config=cfg)
    assert (rv3["status"], rv3["reason"]) == ("skipped", "duplicate"), rv3

    inbox_rev = resolve_execution_inbox_path(repo_rev, rev_dir / "inbox.sqlite3")
    ev_rev = read_trade_source_evidence(inbox_rev, evidence_ref=trade_payload_evidence_ref(rv1["inbox_id"]))
    assert {item["raw_payload"]["instrument_ref"]["symbol"] for item in ev_rev} == {"CHIP", "NVDA"}
    assert len(repo_rev.list_trade_events()) == 1

    # Negative control 1: real contract conflict (TSLA) still quarantines Inbox.
    tsla_conflict = _run_intake(repo_fwd, fwd_dir, _std_exec("deal-r17-2-fwd", symbol="TSLA"), config=cfg)
    assert (tsla_conflict["status"], tsla_conflict["reason"]) == ("unresolved", "inbox_conflict"), tsla_conflict
    assert read_trade_payload(inbox_fwd, inbox_id=r1["inbox_id"])["result_reason"] == "broker_economic_payload_conflict"

    # Negative control 2: unconfigured alias (config=None) still quarantines CHIP -> NVDA.
    unconf_dir = tmp_path / "unconf"
    unconf_dir.mkdir()
    repo_unconf = SQLiteOptionPositionsRepository(unconf_dir / "ledger.sqlite3")
    u1 = _run_intake(repo_unconf, unconf_dir, _std_exec("deal-r17-2-unconf", symbol="CHIP"), config=None)
    assert (u1["status"], u1["reason"]) == ("applied", "applied_open"), u1
    u2 = _run_intake(repo_unconf, unconf_dir, _std_exec("deal-r17-2-unconf", symbol="NVDA"), config=None)
    assert (u2["status"], u2["reason"]) == ("unresolved", "inbox_conflict"), u2
    inbox_unconf = resolve_execution_inbox_path(repo_unconf, unconf_dir / "inbox.sqlite3")
    assert read_trade_payload(inbox_unconf, inbox_id=u1["inbox_id"])["result_reason"] == "broker_economic_payload_conflict"


def test_r17_3_auto_intake_exception_readback_and_source_recovery_propagate_trusted_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """R17-3: real-time exception readback (:779 and :831) plus source-based receipt recovery and state reconciliation must propagate trusted config so booked alias deals read back as applied/recorded instead of verification_pending."""
    import sqlite3
    import threading

    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades import auto_intake
    from src.application.trades.account_mapping import resolve_trade_intake_config
    from src.application.trades.deal_identity import broker_deal_key_from_payload
    from src.application.trades.inbox import (
        TRADE_INTAKE_ADAPTER_VERSIONS,
        claim_trade_payload,
        enqueue_trade_payload,
        read_trade_payload,
    )
    from src.application.trades.inbox_authority import resolve_execution_inbox_path
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.state import upsert_deal_state, write_trade_intake_state

    cfg = {
        "accounts": ["lx"],
        "account_settings": {
            "lx": {
                "type": "futu",
                "futu": {"account_id": "1001", "host": "127.0.0.1", "port": 11111},
            }
        },
        "intake": {"symbol_aliases": {"CHIP": "NVDA"}},
    }

    def _chip_exec(deal_id: str) -> dict[str, Any]:
        return {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu:REAL:1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "CHIP",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "100",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "external_order_namespace": "futu.order",
            "external_order_id": f"ord-{deal_id}",
            "side": "sell",
            "position_effect": "open",
            "quantity": "1",
            "price": "2.50",
            "currency": "USD",
            "occurred_at_utc": "2026-09-07T02:30:00Z",
            "status": "OK",
        }

    # Case A1: exception raised after resolver commits write, before returning -> hits _before_receipt (:779).
    repo_a1 = SQLiteOptionPositionsRepository(tmp_path / "a1.sqlite3")
    real_resolve = auto_intake.resolve_trade_deal

    def _crash_after_write(deal: Any, **kwargs: Any) -> Any:
        real_resolve(deal, **kwargs)
        raise RuntimeError("simulated crash after ledger commit")

    monkeypatch.setattr(auto_intake, "resolve_trade_deal", _crash_after_write)
    receipt_events: list[dict[str, Any]] = []
    res_a1 = auto_intake._process_payload(
        _chip_exec("deal-r17-3-a1"),
        repo=repo_a1,
        state_path=tmp_path / "a1_state.json",
        inbox_path=tmp_path / "a1_inbox.sqlite3",
        audit_path=tmp_path / "a1_audit.jsonl",
        account_mapping={"1001": "lx"},
        futu_account_ids=["1001"],
        apply_changes=True,
        host="127.0.0.1",
        port=11111,
        config=cfg,
        allow_external_lookup=False,
        source="push",
        on_result_fn=lambda ctx: receipt_events.append(dict(ctx["result"])) or {
            "status": "sent",
            "delivery_confirmed": True,
        },
    )
    assert res_a1["status"] == "applied", res_a1
    assert res_a1["receipt_kind"] == "recorded", res_a1
    assert res_a1["reason"] == "applied_open", res_a1
    assert res_a1["diagnostics"].get("recovered_from_ledger") is True
    assert len(repo_a1.list_trade_events()) == 1
    assert repo_a1.list_trade_events()[0]["contract_key"]["underlying_symbol"] == "NVDA"
    assert len(receipt_events) == 1 and receipt_events[0]["receipt_kind"] == "recorded"

    # Case A2: _receipt (:831) readback when _before_receipt did not populate receipt_kind.
    repo_a2 = SQLiteOptionPositionsRepository(tmp_path / "a2.sqlite3")
    real_process_trade_payload = auto_intake.process_trade_payload
    receipt_a2: list[dict[str, Any]] = []

    def _invoke_receipt_without_before_receipt(
        payload_arg: dict[str, Any],
        *,
        normalize_trade_deal_fn: Any,
        resolve_trade_deal_fn: Any,
        on_result_fn: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        deal_obj = normalize_trade_deal_fn(payload_arg, futu_account_mapping=kwargs.get("account_mapping"))
        resolve_trade_deal_fn(deal_obj, repo=kwargs["repo"], state={}, apply_changes=True)
        res_obj: dict[str, Any] = {
            "status": "failed",
            "reason": "exception:RuntimeError",
            "diagnostics": {"exception_stage": "post_resolve", "retryable": False},
        }
        on_result_fn({"result": res_obj, "deal": deal_obj})
        return res_obj

    monkeypatch.setattr(auto_intake, "resolve_trade_deal", real_resolve)
    monkeypatch.setattr(auto_intake, "process_trade_payload", _invoke_receipt_without_before_receipt)
    res_a2 = auto_intake._process_payload(
        _chip_exec("deal-r17-3-a2"),
        repo=repo_a2,
        state_path=tmp_path / "a2_state.json",
        inbox_path=tmp_path / "a2_inbox.sqlite3",
        audit_path=tmp_path / "a2_audit.jsonl",
        account_mapping={"1001": "lx"},
        futu_account_ids=["1001"],
        apply_changes=True,
        host="127.0.0.1",
        port=11111,
        config=cfg,
        allow_external_lookup=False,
        source="push",
        on_result_fn=lambda ctx: receipt_a2.append(dict(ctx["result"])) or {
            "status": "sent",
            "delivery_confirmed": True,
        },
    )
    monkeypatch.setattr(auto_intake, "process_trade_payload", real_process_trade_payload)
    assert res_a2["status"] == "applied", res_a2
    assert res_a2["receipt_kind"] == "recorded", res_a2
    assert len(receipt_a2) == 1 and receipt_a2[0]["receipt_kind"] == "recorded"

    # Case B: source constructed via resolve_trade_intake_config(cfg) recovers pending receipt AND reconciles state.
    b_dir = tmp_path / "b_source"
    b_dir.mkdir()
    repo_b = SQLiteOptionPositionsRepository(b_dir / "ledger.sqlite3")
    intake_cfg = resolve_trade_intake_config(
        cfg,
        mode_override="apply",
        state_path_override=b_dir / "state.json",
        audit_path_override=b_dir / "audit.jsonl",
        status_path_override=b_dir / "status.json",
    )
    source = intake_cfg["sources"][0]
    inbox_b = resolve_execution_inbox_path(repo_b, source["inbox_path"])
    source = {**source, "inbox_path": inbox_b}

    # Enqueue before booking (matching real live intake) so receipt_recovery_allowed=1 is granted naturally,
    # then book the CHIP->NVDA deal to ledger as if worker crashed right after ledger commit.
    payload_b = _chip_exec("deal-r17-3-b")
    key_b = broker_deal_key_from_payload(payload_b, account_mapping={"1001": "lx"})
    inbox_id_b = enqueue_trade_payload(
        inbox_b,
        payload=payload_b,
        source="push",
        broker_deal_key=key_b,
        repo=repo_b,
        adapter_version=TRADE_INTAKE_ADAPTER_VERSIONS["push"],
        config=cfg,
    )
    claim_b = claim_trade_payload(inbox_b, inbox_id=inbox_id_b, repo=repo_b, owner="crashed-worker")
    assert claim_b is not None
    deal_b = normalize_trade_deal(payload_b, futu_account_mapping={"1001": "lx"}, config=cfg, allow_opend_refresh=False)
    res_b = resolve_trade_deal(deal_b, repo=repo_b, state={}, apply_changes=True, config=cfg)
    assert (res_b.status, res_b.reason) == ("applied", "applied_open")
    with sqlite3.connect(inbox_b) as conn:
        conn.create_function("trade_inbox_writer_version", 0, lambda: 2)
        conn.execute(
            "UPDATE trade_inbox SET claim_until_ms = 1, next_attempt_at_ms = 0, updated_at_ms = 1 WHERE inbox_id = ?",
            (inbox_id_b,),
        )
        conn.commit()

    recovered_receipts: list[dict[str, Any]] = []
    rec_counts = auto_intake.recover_trade_intake_receipts(
        repo=repo_b,
        source=source,
        receipt_callback=lambda ctx: recovered_receipts.append(dict(ctx["result"])) or {
            "status": "sent",
            "delivery_confirmed": True,
        },
        stop_event=threading.Event(),
    )
    assert rec_counts["errors"] == [], rec_counts
    assert rec_counts["sent"] == 1, rec_counts
    assert len(recovered_receipts) == 1
    assert recovered_receipts[0]["status"] == "applied"
    assert recovered_receipts[0]["receipt_kind"] == "recorded"

    # State reconciliation on the same resolved source must also reconcile without inbox_row_evidence_error.
    state_b = upsert_deal_state(
        {},
        bucket="failed_deal_ids",
        deal_id=key_b,
        payload={
            "status": "failed",
            "reason": "exception:RuntimeError",
            "account": "lx",
            "futu_account_id": "1001",
            "source_deal_id": "deal-r17-3-b",
        },
    )
    write_trade_intake_state(Path(source["state_path"]), state_b)
    reconciled = auto_intake._reconcile_source_completion(
        source=source,
        repo=repo_b,
        apply_changes=True,
    )
    assert reconciled["deferred"] == [], reconciled
    assert reconciled["applied_count"] == 1, reconciled
    assert read_trade_payload(inbox_b, inbox_id=inbox_id_b)["status"] == "handled"


def test_r17_4_handled_inbox_detects_order_and_alias_conflicts_before_duplicate_shortcut(tmp_path: Path) -> None:
    """R17-4: after a standard deal with futu.order/O1 is handled, incoming raw evidence adding contradictory futu_order_id=OTHER (direct, nested, or outer wrapper) or other alias conflicts must quarantine Inbox into conflict instead of returning skipped/duplicate, while valid duplicates keep fast-returning."""
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.trades import auto_intake
    from src.application.trades.inbox import (
        read_trade_payload,
        read_trade_source_evidence,
        trade_payload_evidence_ref,
    )
    from src.application.trades.inbox_authority import resolve_execution_inbox_path

    def _std_exec(deal_id: str, *, order_ns: str = "futu.order", order_id: str | None = "O1") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": "trade_execution.v1",
            "broker_account_ref": {
                "broker_account_id": "futu:REAL:1001",
                "broker_id": "futu",
                "external_account_id": "1001",
                "environment": "REAL",
                "account_label": "lx",
            },
            "instrument_ref": {
                "asset_type": "option",
                "symbol": "NVDA",
                "market": "US",
                "currency": "USD",
                "option_type": "put",
                "strike": "100",
                "expiration_ymd": "2026-09-18",
                "multiplier": "100",
            },
            "external_id_namespace": "futu.deal",
            "external_execution_id": deal_id,
            "side": "sell",
            "position_effect": "open",
            "quantity": "1",
            "price": "2.50",
            "currency": "USD",
            "occurred_at_utc": "2026-09-07T02:30:00Z",
            "status": "OK",
        }
        if order_id is not None:
            payload["external_order_namespace"] = order_ns
            payload["external_order_id"] = order_id
        return payload

    def _run(repo: Any, base: Path, payload: dict[str, Any]) -> dict[str, Any]:
        return auto_intake._process_payload(
            payload,
            repo=repo,
            state_path=base / "state.json",
            inbox_path=base / "inbox.sqlite3",
            audit_path=base / "audit.jsonl",
            account_mapping={"1001": "lx"},
            futu_account_ids=["1001"],
            apply_changes=True,
            host="127.0.0.1",
            port=11111,
            config={},
            allow_external_lookup=False,
            source="push",
        )

    cases = [
        ("direct_standard", lambda std: {**std, "futu_order_id": "OTHER"}, "broker_economic_payload_conflict"),
        ("nested_standard", lambda std: {"execution_input": {**std, "futu_order_id": "OTHER"}, "status": "OK"}, "broker_economic_payload_conflict"),
        ("outer_wrapper", lambda std: {"execution_input": std, "futu_order_id": "OTHER", "status": "OK"}, "broker_economic_payload_conflict"),
        ("wrapper_economic_alias", lambda std: {"execution_input": std, "dealt_price": "99.99", "status": "OK"}, "broker_economic_payload_conflict"),
        ("wrapper_account_alias", lambda std: {"execution_input": std, "futu_account_id": "9999", "status": "OK"}, "broker_source_identity_conflict"),
        ("wrapper_deal_alias", lambda std: {"execution_input": std, "deal_id": "OTHER-DEAL", "status": "OK"}, "broker_source_identity_conflict"),
    ]

    for label, build_conflict, expected_reason in cases:
        case_dir = tmp_path / label
        case_dir.mkdir()
        repo = SQLiteOptionPositionsRepository(case_dir / "ledger.sqlite3")
        std = _std_exec(f"deal-r17-4-{label}")

        first = _run(repo, case_dir, std)
        assert (first["status"], first["reason"]) == ("applied", "applied_open"), (label, first)

        # Legitimate duplicate (both exact and with consistent futu_order_id=O1) fast-returns skipped/duplicate.
        dup_exact = _run(repo, case_dir, std)
        assert (dup_exact["status"], dup_exact["reason"]) == ("skipped", "duplicate"), (label, dup_exact)
        dup_consistent = _run(repo, case_dir, {**std, "futu_order_id": "O1"})
        assert (dup_consistent["status"], dup_consistent["reason"]) == ("skipped", "duplicate"), (label, dup_consistent)

        # Contradictory evidence must quarantine Inbox into conflict rather than returning skipped/duplicate.
        bad = _run(repo, case_dir, build_conflict(std))
        assert (bad["status"], bad["reason"]) == ("unresolved", "inbox_conflict"), (label, bad)
        inbox = resolve_execution_inbox_path(repo, case_dir / "inbox.sqlite3")
        stored = read_trade_payload(inbox, inbox_id=first["inbox_id"])
        assert stored is not None
        assert (stored["status"], stored["result_reason"]) == ("conflict", expected_reason), (label, stored)
        assert len(repo.list_trade_events()) == 1
        evidence = read_trade_source_evidence(inbox, evidence_ref=trade_payload_evidence_ref(first["inbox_id"]))
        assert len(evidence) >= 2

    # Cross-namespace order conflict on handled ibkr.order/O1 + incoming futu_order_id=O1.
    xns_dir = tmp_path / "cross_ns"
    xns_dir.mkdir()
    repo_xns = SQLiteOptionPositionsRepository(xns_dir / "ledger.sqlite3")
    ibkr_std = _std_exec("deal-r17-4-xns", order_ns="ibkr.order", order_id="O1")
    first_xns = _run(repo_xns, xns_dir, ibkr_std)
    assert (first_xns["status"], first_xns["reason"]) == ("applied", "applied_open"), first_xns
    bad_xns = _run(repo_xns, xns_dir, {**ibkr_std, "futu_order_id": "O1"})
    assert (bad_xns["status"], bad_xns["reason"]) == ("unresolved", "inbox_conflict"), bad_xns
    assert len(repo_xns.list_trade_events()) == 1

    # Incoming payload omitting external_order_id but supplying conflicting futu_order_id=OTHER against handled O1.
    omit_dir = tmp_path / "omit_order"
    omit_dir.mkdir()
    repo_omit = SQLiteOptionPositionsRepository(omit_dir / "ledger.sqlite3")
    std_with_o1 = _std_exec("deal-r17-4-omit", order_id="O1")
    first_omit = _run(repo_omit, omit_dir, std_with_o1)
    assert (first_omit["status"], first_omit["reason"]) == ("applied", "applied_open"), first_omit
    std_without_o1_plus_other = {**_std_exec("deal-r17-4-omit", order_id=None), "futu_order_id": "OTHER"}
    bad_omit = _run(repo_omit, omit_dir, std_without_o1_plus_other)
    assert (bad_omit["status"], bad_omit["reason"]) == ("unresolved", "inbox_conflict"), bad_omit
    assert len(repo_omit.list_trade_events()) == 1
