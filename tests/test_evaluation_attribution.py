"""Real ledger and decision-history adapters. Neither a candidate nor the default short leg is proof."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import json

import pytest

from domain.domain.ledger import TradeEvent
from domain.domain.performance.evaluation_window import EvaluationWindow
from domain.domain.trade_execution import execution_identity_from_input, normalize_execution_input, EXECUTION_INPUT_VERSION
from src.application.ledger.repository import SQLiteOptionPositionsRepository
from src.infrastructure.decision_history_sqlite import DecisionHistoryStore
from test_decision_history_query import history_path, save
from test_evaluation_phase1 import SCOPE, option, report, val

EXECUTED = "2026-07-21T14:30:00Z"
AT = int(datetime.fromisoformat(EXECUTED).timestamp() * 1000)
PERIOD = EvaluationWindow("statement", AT - 60_000, AT + 60_000)


def decision_case(tmp_path, *, tag=None, count=1, fills=1):
    save(tmp_path, "decision-1")
    decision = DecisionHistoryStore(history_path(tmp_path)).get(account="lx", market="US", run_id="decision-1", successful=True)
    action = decision["input"]["actions"][0]
    writer = SQLiteOptionPositionsRepository(tmp_path / "output_shared/state/option_positions.sqlite3")
    links = []
    for i in range(fills):
        execution = normalize_execution_input({"schema_version": EXECUTION_INPUT_VERSION,
            "broker_account_ref": {"broker_account_id": "synthetic", "broker_id": "futu", "external_account_id": "1001",
                                   "account_label": "lx", "environment": "REAL"},
            "instrument_ref": {"asset_type": "option", "symbol": "NVDA", "option_type": "put", "market": "US",
                "strike": 100, "expiration_ymd": "2026-08-21", "currency": "USD", "multiplier": 100},
            "external_id_namespace": "futu.deal", "external_execution_id": f"fill-{i}",
            "external_order_namespace": "futu.order", "external_order_id": "order-1", "side": "sell",
            "quantity": count, "price": "1.50", "occurred_at_utc": EXECUTED, "position_effect": "open", "currency": "USD"})
        assert not execution["errors"]
        event = option(f"fill{i}", "open", 1, symbol="NVDA", strike="100", expiration="2026-08-21", price="1.50",
                       strategy=tag, contracts=count)
        event = replace(event, event_time_ms=AT, raw_payload={**event.raw_payload, "execution_input": execution, "execution_id": execution_identity_from_input(execution)})
        close = option(f"close{i}", "close", 2, symbol="NVDA", strike="100", expiration="2026-08-21",
                       target=event.lot_id, price="1.20", contracts=count)
        writer.upsert_trade_event(event)
        writer.upsert_trade_event(replace(close, event_time_ms=AT + i + 1000))
        links.append({**SCOPE, "open_event_id": event.event_id, "run_id": decision["run_id"], "action_id": action["action_id"],
                      "execution_key": execution_identity_from_input(execution), "contracts": count,
                      "external_order_namespace": "futu.order", "external_order_id": "order-1"})
    return writer, {"schema_version": "performance_evaluation_evidence.v1", "strategy_attribution_links": links}


def query(writer, facts):
    return report(writer, facts, period=PERIOD, eval_view="trade")


@pytest.mark.parametrize("tag", [None, "csp"])
def test_effective_order_to_multiple_fills_and_explicit_proof_count_once(tmp_path, tag):
    writer, facts = decision_case(tmp_path, tag=tag, fills=2)
    history = history_path(tmp_path)
    before = history.read_bytes()
    facts["strategy_attribution_links"] *= 2
    result = query(writer, facts)
    assert history.read_bytes() == before
    assert val(result["homepage"][0]["earnings"], "net_pnl") == 60
    assert len(result["detail"]["rows"]) == 2
    assert all(any(source.startswith("decision:") for source in row["attribution_sources"]) for row in result["detail"]["rows"])
    assert json.dumps("1001") not in json.dumps(result["detail"])
    assert "broker_account_ref" not in json.dumps(result)
    assert "external_order_id" not in json.dumps(result)
    no_links = query(writer, None)["homepage"][0]
    assert val(no_links["earnings"], "net_pnl") == 60
    assert no_links["behavior"]["documented_lots"] == (2 if tag else 0)


@pytest.mark.parametrize("change", [dict(account="sy"), dict(broker="other"), dict(currency="HKD"),
    dict(execution_key="unrelated"), dict(external_order_namespace="unrelated"), dict(external_order_id="wrong"),
    dict(action_id="wrong"), dict(contracts=2), dict(run_id="unknown"), dict(revision=8), dict(evidence_refs=[])])
def test_incomplete_chain_cannot_be_joined_by_symbol_or_direction(tmp_path, change):
    writer, facts = decision_case(tmp_path)
    facts["strategy_attribution_links"][0].update(change)
    result = query(writer, facts)
    home, = result["homepage"]
    assert val(home["earnings"], "net_pnl") == 30
    assert home["behavior"]["documented_lots"] == 0
    assert result["detail"]["rows"][0]["intent"]["attribution"] == "pending"


def test_explicit_other_conflicts_with_decision_and_partial_fill_remains_pending(tmp_path):
    writer, facts = decision_case(tmp_path, tag="other")
    conflict = query(writer, facts)["detail"]["rows"][0]["intent"]
    assert conflict["attribution"] == "pending" and conflict["attribution_reasons"] == ["strategy_attribution_conflict"]
    writer, facts = decision_case(tmp_path / "partial", count=2)
    facts["strategy_attribution_links"][0]["contracts"] = 1
    result = query(writer, facts)
    income = result["homepage"][0]["earnings"]
    row, = result["detail"]["rows"]
    assert row["intent"]["attribution"] == "partial" and row["intent"]["verified_contracts"] == 1
    assert [(r["attribution"], val(r, "value")) for r in row["intent"]["allocations"]] == [
        ("verified", 30), ("pending", 30)]
    assert val(income, "net_pnl") == val(income, "verified_subtotal") == 60
    csp, = result["accounting"]["contributions"]["strategies"]
    assert val(csp, "period_pnl") == val(csp, "verified_subtotal") == 60
    assert csp["pending_amount"]["value"] is None and result["homepage"][0]["trade_quality"]["closed_n"] == 1


@pytest.mark.parametrize("variant", ["csp_lc", "cc_lp"])
def test_combo_membership_checked_before_ordinary_legs(tmp_path, variant):
    from test_combo_membership import _assignment_pair
    writer = SQLiteOptionPositionsRepository(tmp_path / "combo.sqlite3")
    _, events, identities = _assignment_pair(variant)
    for index, row in enumerate(events):
        opening = TradeEvent.from_dict(row)
        opening = replace(opening, raw_payload={**opening.raw_payload,
            "fee_provenance": {"basis": "actual", "amount": "0", "source": "synthetic"}})
        writer.upsert_trade_event(opening)
        writer.upsert_trade_event(replace(opening, event_id=f"x{index}", event_type="close", event_time_ms=3000+index,
            price=Decimal(1 + index), lot_id=None, target_lot_id=opening.lot_id,
            raw_payload={**opening.raw_payload, "side": "buy" if opening.position_side == "short" else "sell"}))
    window = EvaluationWindow("statement", 500, 5000)
    if identities:
        unverified = report(writer, period=window)["homepage"][0]
        assert not unverified["by_group"] and unverified["behavior"]["documented_lots"] == 0
        assert val(unverified["earnings"], "net_pnl") == 100
        writer.insert_strategy_group_identity({**identities[0], "created_at_ms": 1200})
    result = report(writer, period=window)
    assert {lot["intent"]["strategy"] for lot in result["accounting"]["contributions"]["option_lots"]} == {variant}
    assert {r["strategy"] for r in result["homepage"][0]["by_strategy"]} == (
        {"csp", "long_call"} if variant == "csp_lc" else {"cc", "long_put"})
    assert val(result["homepage"][0]["earnings"], "net_pnl") == (100 if variant == "csp_lc" else -100)
    behavior = result["homepage"][0]["behavior"]
    assert behavior["lots"] == behavior["contracts"] == 2
    assert {r["behavior"] for r in behavior["by_behavior"]} == (
        {"sell_put", "buy_call"} if variant == "csp_lc" else {"sell_call", "buy_put"})
    assert sum(val(r, "net_pnl") for r in behavior["by_behavior"]) == val(behavior, "net_pnl") == (
        100 if variant == "csp_lc" else -100)
    quality = result["homepage"][0]["trade_quality"]
    assert quality["closed_n"] == 1
    assert quality["completed_win_rate"]["numerator"] == int(variant == "csp_lc")
    assert quality["breakeven_n"] == int(variant == "cc_lp")


@pytest.mark.parametrize(("tag", "expected"), [(None, "pending"), ("csp", "verified")])
def test_ordinary_reconciliation_patch_is_not_proof_of_strategy_ownership(tmp_path, tag, expected):
    from test_evaluation_phase1 import DAY, START
    writer = SQLiteOptionPositionsRepository(tmp_path / "ledger.sqlite3")
    opened = option("put", "open", 1, strategy=tag, price="2")
    adjust = replace(opened, event_id="ordinary", lot_id=None, target_lot_id="put", event_type="adjust",
        event_time_ms=START + 2 * DAY, contracts=0, price=Decimal("0"), source="trade_attribution",
        raw_payload={"patch": {"strategy": "sell_put"}, "attribution_action": "ordinary",
                     "attribution_origin": "manual", "adjust_target_source_event_id": "put"})
    for event in (opened, adjust, option("buy", "close", 4, target="put", price="1")):
        writer.upsert_trade_event(event)
    result = report(writer, eval_view="trade")
    row, = result["detail"]["rows"]
    assert row["intent"]["attribution"] == expected
    assert row["attribution"] == "verified" and row["classification_source"] == "opening_direction"
    assert val(row, "value") == 100
    assert result["homepage"][0]["trade_quality"]["closed_n"] == 1


def test_different_account_claim_cannot_override_confirmed_lot(tmp_path):
    writer, facts = decision_case(tmp_path, tag="csp")
    facts["strategy_attribution_links"][0].update(account="sy", external_order_id="unknown")
    assert val(query(writer, facts)["homepage"][0]["earnings"], "net_pnl") == 30


@pytest.mark.parametrize("refs", ["claim", [""], [None]])
def test_decision_chain_needs_a_real_source_reference(tmp_path, refs):
    writer, facts = decision_case(tmp_path)
    facts["strategy_attribution_links"][0].update(evidence_refs=refs)
    home, = query(writer, facts)["homepage"]
    assert val(home["earnings"], "net_pnl") == 30
    assert not home["behavior"]["documented_contracts"]


@pytest.mark.parametrize("bad_events,blocks_other", [
    ([{"account": "lx", "lot_id": "B1", "payload_json": "{not-json", "occurred_at_ms": AT}], False),
    ([{"account": "lx", "lot_id": "B1", "payload_json": "[]", "occurred_at_ms": AT}], False),
    ([{"account": "lx", "lot_id": "B1", "payload_json": None, "occurred_at_ms": AT}], False),
    ([{"account": "lx", "payload_json": "{}", "occurred_at_ms": AT}], False),
    ([{"account": "lx", "lot_id": 123, "payload_json": "{}", "occurred_at_ms": AT}], False),
    ([{"account": "lx", "lot_id": None, "wheel_branch_id": "", "payload_json": "{}", "occurred_at_ms": AT}], False),
    ([{"account": 123, "lot_id": "B1", "payload_json": "{not-json", "occurred_at_ms": AT}], True),
    ([{"account": "", "lot_id": "B1", "payload_json": "{}", "occurred_at_ms": AT}], True),
    (["not-a-dict"], True),
    ({}, True),
    (None, True),
    ("", True),
])
def test_corrupted_wheel_events_fail_closed_with_account_isolation(tmp_path, monkeypatch, bad_events, blocks_other):
    from src.application.ledger.read_only_evidence import open_performance_query_repo
    from test_evaluation_phase1 import DAY, END, START

    writer = SQLiteOptionPositionsRepository(tmp_path / "wheel_corrupt.sqlite3")
    for acct in ("lx", "sy"):
        writer.upsert_trade_event(option(f"p-{acct}", "open", 1, account=acct, price="2", strategy="csp"))
        writer.upsert_trade_event(option(f"x-{acct}", "close", 5, account=acct, target=f"p-{acct}", price="1"))
    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs(accounts=("lx", "sy"), broker="futu")
    if isinstance(bad_events, list):
        bad_events = [
            {**row, "occurred_at_ms": START + DAY} if isinstance(row, dict) else row
            for row in bad_events
        ]
    frozen["wheel_events"] = bad_events
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **kw: frozen)
    result = report(writer, accounts=("lx", "sy"), eval_view="trade")
    by_acct = {row["account"]: row["intent"] for row in result["detail"]["rows"]}
    assert by_acct["lx"]["attribution"] == "pending"
    assert "strategy_attribution_conflict" in by_acct["lx"]["attribution_reasons"]
    if blocks_other:
        assert by_acct["sy"]["attribution"] == "pending"
        assert "strategy_attribution_conflict" in by_acct["sy"]["attribution_reasons"]
    else:
        assert by_acct["sy"]["attribution"] == "verified"


def test_wheel_event_id_conflict_blocks_ordinary_lot_and_valid_v2_null_lot_id_passes(tmp_path, monkeypatch):
    from domain.domain.wheel.events import build_wheel_event
    from src.application.ledger.read_only_evidence import open_performance_query_repo
    from test_evaluation_phase1 import DAY, START

    writer = SQLiteOptionPositionsRepository(tmp_path / "wheel_v2.sqlite3")
    writer.upsert_trade_event(option("p", "open", 1, price="2", strategy="csp"))
    writer.upsert_trade_event(option("x", "close", 5, target="p", price="1"))
    valid_v2 = build_wheel_event(
        event_id="we-1", account="lx", wheel_branch_id="B1", lot_id=None,
        event_type="wheel_branch_created", occurred_at_ms=START + DAY, recorded_at_ms=START + DAY,
        payload={"symbol": "SYNTH", "direction": "put", "origin": "put_open", "policy_version": "v1"},
    )
    row_v2 = {**valid_v2, "lot_id": valid_v2["stock_lot_id"], "payload_json": json.dumps(valid_v2["payload"])}
    row_v2.pop("stock_lot_id")
    row_v2.pop("payload")

    repo = open_performance_query_repo(writer.db_path)
    frozen = repo.read_evaluation_inputs(accounts=("lx",), broker="futu")
    frozen["wheel_events"] = [row_v2]
    monkeypatch.setattr(type(repo), "read_evaluation_inputs", lambda self, **kw: frozen)
    ok = report(writer, accounts=("lx",), eval_view="trade")
    assert ok["detail"]["rows"][0]["intent"]["attribution"] == "verified"

    # Conflicting event_id with different payload_hash triggers wheel_event_id_conflict -> blocks ordinary lot.
    dup_v2 = build_wheel_event(
        event_id="we-1", account="lx", wheel_branch_id="B1", lot_id=None,
        event_type="wheel_branch_created", occurred_at_ms=START + DAY, recorded_at_ms=START + DAY + 1,
        payload={"symbol": "OTHER", "direction": "put", "origin": "put_open", "policy_version": "v1"},
    )
    row_dup = {**dup_v2, "lot_id": dup_v2["stock_lot_id"], "payload_json": json.dumps(dup_v2["payload"])}
    row_dup.pop("stock_lot_id")
    row_dup.pop("payload")
    frozen["wheel_events"] = [row_v2, row_dup]
    blocked = report(writer, accounts=("lx",), eval_view="trade")
    intent = blocked["detail"]["rows"][0]["intent"]
    assert intent["attribution"] == "pending"
    assert "strategy_attribution_conflict" in intent["attribution_reasons"]
