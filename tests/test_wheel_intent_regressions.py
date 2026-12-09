"""Temporal intent matching and effective cancellation receipts on isolated SQLite."""
from copy import deepcopy
import socket
import subprocess

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.portfolio_scope import portfolio_scope_id
from domain.domain.trade_execution import execution_identity_from_input
from domain.domain.wheel import build_wheel_event, project_wheel_intents
from domain.domain.wheel.intents import (
    plan_wheel_call_intent_consume, plan_wheel_put_intent_consume, resolve_wheel_fill_intent,
)
from src.application.ledger import api, wheel_capacity, wheel_commands
from src.application.ledger.writer import persist_trade_event_objects_atomically
from src.application.wheel import build_wheel_read_model
from tests.test_wheel_intent_policy_binding import _cash
from tests.test_wheel_ledger_commands import _cancel_request, _intent_scope
from tests.test_wheel_workflows import _trusted_multiplier_payload


@pytest.fixture(autouse=True)
def _no_external_effects(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Wheel regressions must not contact external services or launch processes")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def _refresh_request(repo, request, *, instant, request_id):
    request = deepcopy(request)
    branch = build_wheel_read_model(repo, "lx", instant, market="us")["wheel_branches"][0]
    assert branch["integrity_status"] == "trusted" and branch["phase"] == "ready"
    request.update(as_of_ms=instant, request_id=request_id,
                   expected_batch_generation_hash=branch["batch_generation_hash"],
                   expected_snapshot_hash=f"snapshot-{request_id}", broker_order_id=f"order-{request_id}")
    snapshot = request["candidate_snapshot"]
    candidate = snapshot["batches"][0]["final_candidate"]
    candidate["batch_generation_hash"] = branch["batch_generation_hash"]
    snapshot["batches"] = [{**branch, "final_candidate": candidate}]
    snapshot["snapshot_hash"] = request["expected_snapshot_hash"]
    decision = api.decision_state_snapshot(repo, account="lx", portfolio_scope_id=portfolio_scope_id("lx"),
        source_observed_at=request["capacity_fact"]["source_observed_at"], current_decision_now_ms=instant)
    request["capacity_fact"]["decision_state_fingerprint"] = decision["decision_state_fingerprint"]
    if request["direction"] == "put":
        candidate.pop("capacity_identity_hash", None)
        allocation = api.revalidate_selected_wheel_put_candidate_from_rows(
            account="lx", portfolio_context=_cash(), position_lots=repo.list_position_lots(),
            lifecycle_rows=repo.read_lifecycle_account_rows(account="lx"), broker="futu", as_of_ms=instant,
            fx_snapshot={}, final_candidate=candidate, decision_snapshot=decision)
        identity = allocation["capacity_identity_hash"]
    else:
        identity = f"capacity-{request_id}"
    candidate["capacity_identity_hash"] = identity
    request["capacity_fact"]["capacity_identity_hash"] = identity
    return request


def _scope(tmp_path, monkeypatch, direction):
    repo, request = _intent_scope(tmp_path, monkeypatch)(direction)
    # Use the real Put allocation/validation too; only external observations are fixtures.
    monkeypatch.setattr(wheel_commands, "revalidate_selected_wheel_put_candidate_from_rows",
                        wheel_capacity.revalidate_selected_wheel_put_candidate_from_rows)
    return repo, _refresh_request(repo, request, instant=5_000, request_id="A")


def _summaries(repo, request, instant):
    rows = repo.read_lifecycle_account_rows(account="lx")
    return project_wheel_intents(rows["account_wheel_events"], account="lx",
        wheel_branch_id=request["wheel_branch_id"], direction=request["direction"], as_of_ms=instant,
        known_trade_event_ids={event["event_id"] for event in rows["trade_events"]})


@pytest.mark.parametrize("direction,entry", [("call", "generic"), ("call", "call_specific"), ("put", "generic")])
@pytest.mark.parametrize("now_ms", [8_000, 11_000])
def test_cancel_retry_requires_effective_original_cancellation(tmp_path, monkeypatch, direction, now_ms, entry):
    repo, request = _scope(tmp_path, monkeypatch, direction)
    created = api.create_wheel_intent(repo, **request, apply_changes=True)
    cancel = _cancel_request(repo, created, request)
    command = api.cancel_wheel_intent
    if entry == "call_specific":
        command = api.cancel_wheel_call_intent
        cancel = {key: value for key, value in cancel.items()
                  if key not in {"wheel_branch_id", "direction", "capacity_fact"}}
        cancel["lot_id"] = request["wheel_branch_id"]
    result = command(repo, **cancel, apply_changes=True)
    replay = command(repo, **cancel, apply_changes=True)
    assert result["write_applied"] and not replay["write_applied"]
    assert replay["status"] == "idempotent" and replay["event_id"] == result["event_id"]
    assert _summaries(repo, request, now_ms)[0]["status"] == "cancelled"
    assert command(repo, **{**cancel, "as_of_ms": now_ms}, apply_changes=True)["status"] == "idempotent"
    cancellation = next(event for event in repo.list_wheel_events(account="lx")
                        if event["event_id"] == result["event_id"])
    void = build_wheel_event(event_id="void-cancellation", account="lx",
        wheel_branch_id=cancellation["wheel_branch_id"], lot_id=cancellation.get("stock_lot_id"),
        event_type="wheel_event_voided", occurred_at_ms=7_000, recorded_at_ms=7_000,
        payload={"target_wheel_event_id": result["event_id"]})
    with repo._writer_connection(begin_immediate=True) as conn:
        assert repo.append_wheel_event_once(void, conn=conn)
    # A future void cannot invalidate an earlier retry's effective result.
    assert command(repo, **{**cancel, "as_of_ms": 6_500}, apply_changes=True)["status"] == "idempotent"
    summary = _summaries(repo, request, now_ms)[0]
    assert summary["status"] == ("active" if now_ms == 8_000 else "expired")
    branch = build_wheel_read_model(repo, "lx", now_ms, market="us")["wheel_branches"][0]
    assert branch["integrity_status"] == "trusted"
    assert branch["active_intent_reserved_shares"] == (100 if now_ms == 8_000 else 0)
    before = repo.read_lifecycle_account_rows(account="lx")
    for apply in (False, True):
        with pytest.raises(ValueError, match="cancellation.*no longer effective.*new request"):
            command(repo, **{**cancel, "as_of_ms": now_ms}, apply_changes=apply)
        assert repo.read_lifecycle_account_rows(account="lx") == before
    if now_ms == 8_000:
        renewed = {**cancel, "as_of_ms": now_ms, "request_id": "new-cancellation",
                   "expected_batch_generation_hash": branch["batch_generation_hash"]}
        fresh = command(repo, **renewed, apply_changes=True)
        assert fresh["write_applied"] and fresh["event_id"] != result["event_id"]
        assert len(repo.list_wheel_events(account="lx")) == len(before["account_wheel_events"]) + 1
        assert _summaries(repo, request, now_ms)[0]["status"] == "cancelled"
        # Another effective cancellation does not revive the voided request's identity.
        after = repo.read_lifecycle_account_rows(account="lx")
        with pytest.raises(ValueError, match="cancellation.*no longer effective.*new request"):
            command(repo, **{**cancel, "as_of_ms": now_ms}, apply_changes=True)
        assert repo.read_lifecycle_account_rows(account="lx") == after


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("now_ms", [8_500, 12_000])
def test_cancel_recreate_matches_persisted_fill_in_public_attribution(tmp_path, monkeypatch, direction, now_ms):
    repo, first = _scope(tmp_path, monkeypatch, direction)
    created_a = api.create_wheel_intent(repo, **first, apply_changes=True)
    api.cancel_wheel_intent(repo, **_cancel_request(repo, created_a, first), apply_changes=True)
    fresh = _refresh_request(repo, first, instant=7_000, request_id="B")
    assert fresh["expected_batch_generation_hash"] != first["expected_batch_generation_hash"]
    if direction == "call":
        assert fresh["capacity_fact"]["capacity_identity_hash"] != first["capacity_fact"]["capacity_identity_hash"]
    created_b = api.create_wheel_intent(repo, **fresh, apply_changes=True)
    execution = {"external_id_namespace": "futu.deal", "external_execution_id": "B-fill",
                 "broker_account_ref": {"broker_id": "futu", "external_account_id": "123", "environment": "REAL"}}
    fill = TradeEvent(event_id="B-fill", event_type="open", event_time_ms=8_000,
        contract_key=ContractKey.from_values(broker="futu", account="lx", underlying_symbol="NVDA",
            option_type=direction, strike=100, expiration_ymd="2026-09-18"),
        contracts=1, price=1, currency="USD", source="test", multiplier=100, lot_id="B-fill-lot",
        raw_payload=_trusted_multiplier_payload("B-fill", side="sell", order_id="order-B",
            external_order_namespace="futu.order", futu_account_id="123",
            execution_input=execution, execution_id=execution_identity_from_input(execution)))
    persist_trade_event_objects_atomically(repo, [fill])
    rows = api.read_trade_attribution_snapshot(repo, account="lx", market="us")
    branch = build_wheel_read_model(repo, "lx", now_ms, market="us")["wheel_branches"][0]
    result = resolve_wheel_fill_intent(branch, fill, rows["account_wheel_events"], now_ms=now_ms,
                                     known_trade_event_ids={event["event_id"] for event in rows["trade_events"]})
    assert result["reason_codes"] == []
    assert result["intent"]["intent_id"] == created_b["intent_id"]
    assert result["reserved_contracts_to_consume"] == (1 if now_ms < 10_000 else 0)
    view = api.build_trade_attribution_view(rows, config={"wheel": {"accounts": ["lx"]}},
        account="lx", market="us", now_ms=now_ms, combo_evidence={"complete": True, "exposures": []})
    fact = next(item for item in view["rows"] if item["open_event_id"] == fill.event_id)
    candidate = next(item for item in fact["candidates"] if item["candidate_id"] == "wheel:" + branch["wheel_branch_id"])
    assert candidate["intent_id"] == created_b["intent_id"]
    assert "multiple_or_invalid_wheel_intents" not in fact["reason_codes"]
    assert "wheel_intent_fill_mismatch_or_consumed" not in fact["reason_codes"]
    planner = plan_wheel_call_intent_consume if direction == "call" else plan_wheel_put_intent_consume
    bound_capacity = {**fresh["capacity_fact"], **{key: result["intent"]["payload"].get(key)
                      for key in ("cash_reservation_currency", "cash_reservation_amount")}}
    consumed = planner(branch, result["intent"], fill, bound_capacity, recorded_at_ms=now_ms)
    with repo._writer_connection(begin_immediate=True) as conn:
        assert repo.append_wheel_event_once(consumed, conn=conn)
    statuses = {item["intent_id"]: item["status"] for item in _summaries(repo, fresh, now_ms)}
    assert statuses == {created_a["intent_id"]: "cancelled", created_b["intent_id"]: "consumed"}


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("case,expected,reason", [
    ("cancelled", "B", None), ("expired", "B", None),
    ("cancel_at_fill", "B", None),
    ("overlap", None, "multiple_or_invalid_wheel_intents"),
    ("late_cancel", None, "multiple_or_invalid_wheel_intents"),
    ("late_old_fill", "A", None),
    ("wrong_order", None, "wheel_intent_fill_mismatch_or_consumed"),
    ("consumed", None, "wheel_intent_fill_mismatch_or_consumed"),
    ("over_quantity", None, "wheel_intent_fill_mismatch_or_consumed"),
    ("unknown_history", None, "multiple_or_invalid_wheel_intents"),
    ("only_cancelled", None, "wheel_intent_fill_mismatch_or_consumed"),
])
def test_fill_time_selection_preserves_fail_closed_guards(direction, case, expected, reason):
    branch = {"account": "lx", "symbol": "NVDA", "wheel_branch_id": "branch", "stock_lot_id": "branch",
              "direction": direction, "market": "us", "lifecycle_status": "active", "integrity_status": "trusted"}

    def event(intent, kind, instant, **payload):
        return build_wheel_event(event_id=f"{intent}-{kind}-{instant}", account="lx", lot_id="branch",
            wheel_branch_id="branch", event_type=f"wheel_{direction}_intent_{kind}",
            occurred_at_ms=instant, recorded_at_ms=instant, intent_id=intent, payload=payload,
            source_trade_event_id="already-booked" if kind == "consumed" else None)

    def creation(intent, instant, expires):
        return event(intent, "created", instant, contracts=1, multiplier=100, expires_at_ms=expires,
            expiration_ymd="2026-09-18", strike=100, broker_order_id=f"order-{intent}",
            capacity_identity_hash=f"capacity-{intent}", cash_reservation_currency="USD",
            cash_reservation_amount=10_000)

    history = [creation("A", 5_000, 6_000 if case == "expired" else 10_000)]
    if case not in {"overlap", "expired"}:
        history.append(event("A", "cancelled", 9_000 if case == "late_cancel" else
                             8_000 if case == "cancel_at_fill" else 6_000))
    if case != "only_cancelled":
        history.append(creation("B", 7_000, 10_000))
    if case == "unknown_history":
        history.append(creation("A", 5_100, 10_000))
    if case == "consumed":
        history.append(event("B", "consumed", 7_500, contracts=1))
    fill = {"event_id": "fill", "event_type": "open", "account": "lx", "symbol": "NVDA",
            "option_type": direction, "position_side": "short", "event_time_ms": 5_500 if case == "late_old_fill" else 8_000,
            "expiration_ymd": "2026-09-18", "strike": 100, "multiplier": 100,
            "contracts": 2 if case == "over_quantity" else 1,
            "raw_payload": {"order_id": "order-A" if case in {"late_old_fill", "wrong_order"} else "order-B"}}
    result = resolve_wheel_fill_intent(branch, fill, history, now_ms=9_500,
                                     known_trade_event_ids={"fill", "already-booked"})
    assert result["reason_codes"] == ([reason] if reason else [])
    assert (result["intent"] or {}).get("intent_id") == expected
    assert result["reserved_contracts_to_consume"] == (1 if expected == "B" else 0)


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("foreign", ["account", "branch"])
def test_foreign_void_does_not_invalidate_cancellation_retry(tmp_path, monkeypatch, direction, foreign):
    repo, request = _scope(tmp_path, monkeypatch, direction)
    created = api.create_wheel_intent(repo, **request, apply_changes=True)
    cancel = _cancel_request(repo, created, request)
    cancelled = api.cancel_wheel_intent(repo, **cancel, apply_changes=True)
    void = build_wheel_event(event_id="foreign-void", account="sy" if foreign == "account" else "lx",
        lot_id=None, wheel_branch_id="foreign-branch" if foreign == "branch" else request["wheel_branch_id"],
        event_type="wheel_event_voided", occurred_at_ms=7_000, recorded_at_ms=7_000,
        payload={"target_wheel_event_id": cancelled["event_id"]})
    with repo._writer_connection(begin_immediate=True) as conn:
        assert repo.append_wheel_event_once(void, conn=conn)
    before = repo.read_lifecycle_account_rows(account="lx")
    replay = api.cancel_wheel_intent(repo, **{**cancel, "as_of_ms": 8_000}, apply_changes=True)
    assert replay["status"] == "idempotent" and not replay["write_applied"]
    assert replay["event_id"] == cancelled["event_id"]
    assert _summaries(repo, request, 8_000)[0]["status"] == "cancelled"
    assert repo.read_lifecycle_account_rows(account="lx") == before


# Frozen at 46560b6128bb9feb59355e9693b24461e5931e6a through the public planners.
# Expected events/hashes below are independent literals, never rebuilt by a
# production event builder. These are compatibility observations, not new rules.
_CONSUME_MODES = ("call", "put", "legacy_call")


def _consume_inputs(mode):
    direction = "put" if mode == "put" else "call"
    source = {
        "account": "lx", "symbol": "NVDA", "market": "us", "direction": direction,
        "lifecycle_status": "active", "integrity_status": "trusted",
        "wheel_branch_id": "put-branch" if direction == "put" else "stock-lot",
        "stock_lot_id": None if direction == "put" else "stock-lot",
        "legacy_call_adapter": mode == "legacy_call",
    }
    intent = {
        "intent_id": "intent-1", "status": "active", "remaining_contracts": 3,
        "created_at_ms": 5_000, "expires_at_ms": 10_000,
        "payload": {
            "strike": 100.123456789, "expiration_ymd": "2026-09-18", "multiplier": 100,
            "broker_order_id": "order-1", "capacity_identity_hash": "capacity-1",
            "cash_reservation_currency": "USD", "cash_reservation_amount": 30037.037037,
        },
    }
    fill = {
        "event_id": "fill-1", "event_type": "open", "event_time_ms": 8_000,
        "account": "lx", "symbol": "NVDA", "option_type": direction, "position_side": "short",
        "strike": 100.123456789, "expiration_ymd": "2026-09-18", "multiplier": 100,
        "contracts": 1, "lot_id": "fill-lot", "raw_payload": {"order_id": "order-1", "side": "sell"},
    }
    capacity = {
        "account": "lx", "symbol": "NVDA", "capacity_identity_hash": "capacity-1",
        "status": "available", "shares_available_for_cover": 300,
        "cash_reservation_currency": "USD", "cash_reservation_amount": 30037.037037,
    }
    return source, intent, fill, capacity


def _consume_public(mode, source, intent, fill, capacity, *, recorded_at_ms=12_000):
    planner = plan_wheel_put_intent_consume if mode == "put" else plan_wheel_call_intent_consume
    return planner(source, intent, fill, capacity, recorded_at_ms=recorded_at_ms)


def _consume_expected(mode, payload_hash, *, contracts=1, occurred_at_ms=8_000,
                      option_lot_id="fill-lot", stock_lot_id=None):
    direction = "put" if mode == "put" else "call"
    payload = {
        "schema_version": f"wheel_{direction}_intent_consumed.v1", "market": "us",
        "contracts": contracts, "multiplier": 100, f"{direction}_lot_id": option_lot_id,
    }
    if direction == "put":
        payload.update(capacity_identity_hash="capacity-1", cash_reservation_currency="USD",
                       cash_reservation_amount={1: 10012.345679, 3: 30037.037037}[contracts])
    return {
        "event_id": f"wheel-{direction}-intent-consumed:intent-1:fill-1",
        "event_schema_version": "wheel_event.v1" if mode == "legacy_call" else "wheel_event.v2",
        "account": "lx", "wheel_branch_id": "put-branch" if direction == "put" else "stock-lot",
        "stock_lot_id": stock_lot_id if direction == "put" else "stock-lot",
        "event_type": f"wheel_{direction}_intent_consumed", "occurred_at_ms": occurred_at_ms,
        "recorded_at_ms": 12_000, "intent_id": "intent-1", "source_trade_event_id": "fill-1",
        "payload": payload, "payload_hash": payload_hash,
    }


_CONSUME_HASHES = {
    "call": {
        "partial": "aa53dbe29678434bc4de0416fa6805ecebbc07b656a4cf2d1dd250144aec1ee0",
        "full": "b2b6cb5ca7e287ee84d4a8ba0402823d857ff6cdd8b79bbcb6126f57af7235e0",
        "start": "6c549babf84b8c9215abfbd1dcbcbb9f3b52eafaf4c735aba4e7fdfdf84d7691",
        "end": "92f21d357c0fd2658dc52b19d5e964ab689719873023c7d6b188f8b9d1ecceaa",
        "fallback_lot": "2946d92fa6c7b0f9673e68e9652e18d58264f15a67f146994d5a92f168a10329",
        "hk": "fa2c6559045d9d42c0540f92680c1e7368d124390c4a8984ae103aaae93d7801",
    },
    "put": {
        "partial": "9088edd2a97be2b2e94178dc69cf4400895f987e260bfcbc73396e13bc09cdfb",
        "full": "52803c19fd6b942589d20dfdd207c43001e8225c2addf899d705bf958dc63664",
        "start": "d66849a82a45e3023d0f3398ec065221e42ba165fe3dbadb163b30a90748e13e",
        "end": "27711de761fa5ff2da16638c4ad3125560febc3498340dc4c5ea5d797fdb3431",
        "fallback_lot": "d1b9ba54a6d5106dcc452f1c6d058896015c6ceec7056b93239207533fe50312",
        "hk": "39f81c425df0718d206a30bd0fbdaa6ea831118da07478498b3dc117f5dc97f8",
        "put_stock": "efa002af4334a4566c180350f134e0051f9ccfca3e677b45f779ad7b98ed4cca",
        "put_currency": "c8584b196c29196ad47e6248602f5a806bbd0083ff9ce4f9f2f756c643594b07",
    },
    "legacy_call": {
        "partial": "6334513d2ee410f19fcecf87a291e585608e53befee79fcdced438b203710e61",
        "full": "ffca40fe962ebf2559b46fa881902a5088c8ecd34daf728e4e7f95f82571aee7",
        "start": "c854e267753c97db6150baa3721a20b2df1e4388b2ad15acae36dd925ea68569",
        "end": "0be5bd70cec06ad83731b52164e3f94e7483786c0c3cf32a3e4635dc31cc4bec",
        "fallback_lot": "c61470ed57e0a04ed7449a3c70ddc2b0a28519148ea8e81ca714fea85cc34365",
        "hk": "1c1994328f0bfbb7b33d534ab01b310e2850fd7a6855acd8aafdd23b675e1662",
    },
}


@pytest.mark.parametrize("mode", _CONSUME_MODES)
@pytest.mark.parametrize("contracts", [1, 3], ids=["partial", "full"])
@pytest.mark.parametrize("intent_form", ["nested", "flat", "non_mapping_payload"])
@pytest.mark.parametrize("fill_form", ["flat", "contract_mapping", "trade_event"])
def test_consume_characterization_complete_event(mode, contracts, intent_form, fill_form):
    source, intent, fill, capacity = _consume_inputs(mode)
    fill["contracts"] = contracts
    if intent_form == "nested":
        # A nested payload wins over conflicting top-level compatibility fields.
        intent.update(strike=-1, multiplier=-1, broker_order_id="wrong-order")
    else:
        intent.update(intent.pop("payload"))
        if intent_form == "non_mapping_payload":
            intent["payload"] = []
    if fill_form == "contract_mapping":
        fill["contract_key"] = {
            "account": fill.pop("account"), "underlying_symbol": fill.pop("symbol"),
            **{key: fill.pop(key) for key in ("option_type", "position_side", "strike", "expiration_ymd")},
        }
    elif fill_form == "trade_event":
        fill = TradeEvent(
            event_id=fill["event_id"], event_type="open", event_time_ms=fill["event_time_ms"],
            contract_key=ContractKey.from_values(
                broker="futu", account="lx", underlying_symbol="NVDA", option_type=fill["option_type"],
                strike=fill["strike"], expiration_ymd=fill["expiration_ymd"]),
            contracts=contracts, multiplier=100, price=1, currency="USD", source="test",
            lot_id=fill["lot_id"], raw_payload=fill["raw_payload"],
        )
    before = deepcopy((source, intent, fill, capacity))
    expected = _consume_expected(mode, _CONSUME_HASHES[mode]["partial" if contracts == 1 else "full"],
                                 contracts=contracts)
    assert _consume_public(mode, source, intent, fill, capacity) == expected
    assert (source, intent, fill, capacity) == before


@pytest.mark.parametrize("mode,case", [
    (mode, case) for mode in _CONSUME_MODES for case in ("start", "end", "fallback_lot", "hk")
] + [("put", "put_stock"), ("put", "put_currency")])
def test_consume_characterization_event_boundaries(mode, case):
    source, intent, fill, capacity = _consume_inputs(mode)
    expected = _consume_expected(mode, _CONSUME_HASHES[mode][case])
    if case in {"start", "end"}:
        fill["event_time_ms"] = expected["occurred_at_ms"] = 5_000 if case == "start" else 10_000
    elif case == "fallback_lot":
        fill.pop("lot_id")
        fill["raw_payload"] = None
        intent["payload"]["broker_order_id"] = ""
        expected["payload"]["put_lot_id" if mode == "put" else "call_lot_id"] = "lot_fill-1"
    elif case == "hk":
        source.update(symbol="00700.HK", market="hk")
        fill["symbol"] = capacity["symbol"] = "00700.HK"
        expected["payload"]["market"] = "hk"
    elif case == "put_stock":
        source["stock_lot_id"] = " stock-origin "
        expected["stock_lot_id"] = "stock-origin"
    elif case == "put_currency":
        source["account"] = " LX "
        intent["payload"]["cash_reservation_currency"] = " usd "
        capacity["cash_reservation_amount"] += 0.0000004
        # Comparison normalizes currency, but the event preserves its original encoding.
        expected["payload"]["cash_reservation_currency"] = " usd "
    assert _consume_public(mode, source, intent, fill, capacity) == expected


@pytest.mark.parametrize("mode", _CONSUME_MODES)
@pytest.mark.parametrize("case", ["normalized", "standard_order", "unbound_order", "capacity", "recorded_time"])
def test_consume_characterization_accepted_inputs(mode, case):
    source, intent, fill, capacity = _consume_inputs(mode)
    expected = _consume_expected(mode, _CONSUME_HASHES[mode]["partial"])
    if case == "normalized":
        source["direction"] = " PUT " if mode == "put" else " CALL "
        fill.update(event_type=" OPEN ", account=" LX ", symbol=" nvda ",
                    option_type=" PUT " if mode == "put" else " CALL ", position_side=" SHORT ",
                    contracts=1.0, multiplier=100.0, event_time_ms=8000.0)
        intent["payload"]["broker_order_id"] = " order-1 "
        fill["raw_payload"]["order_id"] = " order-1 "
        capacity.update(account=" LX ", symbol=" nvda ", status=" AVAILABLE ")
    elif case == "standard_order":
        fill["raw_payload"].update(external_order_namespace="futu.order", futu_account_id="123",
                                   schema_version="trade_execution.v1",
                                   broker_account_ref={"broker_id": "futu", "external_account_id": "123",
                                                       "environment": "REAL"})
    elif case == "unbound_order":
        intent["payload"]["broker_order_id"] = None
        fill["raw_payload"].update(order_id="different-order", external_order_namespace="unsupported")
    elif case == "capacity":
        if mode == "put":
            # Put revalidates the reservation, not the Call coverage status/quantity.
            capacity.update(status="unavailable", shares_available_for_cover=0)
        else:
            # Call checks available shares; it does not compare the intent's capacity hash.
            capacity.update(capacity_identity_hash="refreshed-capacity", shares_available_for_cover=100)
    else:
        # Event-time eligibility is independent of when a late receipt is recorded.
        expected["recorded_at_ms"] = 7_999
    assert _consume_public(mode, source, intent, fill, capacity,
                           recorded_at_ms=expected["recorded_at_ms"]) == expected


def _assert_consume_rejected(mode, changes, message):
    source, intent, fill, capacity = _consume_inputs(mode)
    inputs = {"source": source, "intent": intent, "fill": fill, "capacity": capacity,
              "payload": intent["payload"], "raw_payload": fill["raw_payload"]}
    recorded_at_ms = changes.get("recorded_at_ms", 12_000)
    for target, patch in changes.items():
        if target != "recorded_at_ms":
            inputs[target].update(patch)
    before = deepcopy((source, intent, fill, capacity))
    with pytest.raises(ValueError) as error:
        _consume_public(mode, source, intent, fill, capacity, recorded_at_ms=recorded_at_ms)
    assert type(error.value) is ValueError
    assert str(error.value) == message.format(label="Put" if mode == "put" else "Call",
                                             owner="branch" if mode == "put" else "batch")
    assert (source, intent, fill, capacity) == before


@pytest.mark.parametrize("mode", _CONSUME_MODES)
@pytest.mark.parametrize("changes,message", [
    pytest.param({"source": {"lifecycle_status": "converted"}},
                 "Wheel {owner} is not an active trusted lifecycle", id="inactive_source"),
    pytest.param({"source": {"integrity_status": "conflict"}},
                 "Wheel {owner} is not an active trusted lifecycle", id="untrusted_source"),
    pytest.param({"intent": {"status": "cancelled"}}, "Wheel {label} intent is not active", id="inactive_intent"),
    pytest.param({"fill": {"event_type": "close"}},
                 "Wheel {label} intent can only consume a Short {label} open", id="not_open"),
    pytest.param({"fill": {"option_type": "stock"}},
                 "Wheel {label} intent can only consume a Short {label} open", id="wrong_option_type"),
    pytest.param({"fill": {"position_side": "long"}},
                 "Wheel {label} intent can only consume a Short {label} open", id="not_short"),
    pytest.param({"fill": {"event_id": " "}}, "wheel event requires source_trade_event_id", id="missing_fill_id"),
    pytest.param({"fill": {"contracts": 0}}, "fill contracts must be a positive integer", id="zero_contracts"),
    pytest.param({"fill": {"contracts": True}}, "fill contracts must be a positive integer", id="boolean_contracts"),
    pytest.param({"fill": {"contracts": 1.5}}, "fill contracts must be a positive integer", id="fractional_contracts"),
    pytest.param({"fill": {"contracts": "1.0"}},
                 "fill contracts must be a positive integer", id="decimal_string_contracts"),
    pytest.param({"fill": {"multiplier": None}}, "fill multiplier must be a positive integer", id="missing_multiplier"),
    pytest.param({"fill": {"multiplier": "100.0"}},
                 "fill multiplier must be a positive integer", id="decimal_string_multiplier"),
    pytest.param({"fill": {"event_time_ms": 0}}, "fill occurred_at_ms must be a positive integer", id="invalid_time"),
    pytest.param({"fill": {"event_time_ms": "8000.0"}},
                 "fill occurred_at_ms must be a positive integer", id="decimal_string_time"),
    pytest.param({"fill": {"contracts": 4}}, "Wheel {label} fill exceeds intent remainder", id="over_remainder"),
    pytest.param({"intent": {"remaining_contracts": None}},
                 "Wheel {label} fill exceeds intent remainder", id="missing_remainder"),
    pytest.param({"fill": {"event_time_ms": 4_999}},
                 "Wheel {label} fill is outside the intent window", id="before_window"),
    pytest.param({"fill": {"event_time_ms": 10_001}},
                 "Wheel {label} fill is outside the intent window", id="after_window"),
    pytest.param({"fill": {"account": "other"}},
                 "Wheel {label} fill does not match the intent contract", id="contract_account"),
    pytest.param({"fill": {"symbol": "AAPL"}},
                 "Wheel {label} fill does not match the intent contract", id="contract_symbol"),
    pytest.param({"fill": {"strike": 101}},
                 "Wheel {label} fill does not match the intent contract", id="contract_strike"),
    pytest.param({"fill": {"expiration_ymd": "2026-09-19"}},
                 "Wheel {label} fill does not match the intent contract", id="contract_expiration"),
    pytest.param({"fill": {"multiplier": 10}},
                 "Wheel {label} fill does not match the intent contract", id="contract_multiplier"),
    pytest.param({"raw_payload": {"order_id": "wrong"}},
                 "Wheel {label} fill does not match the bound order", id="order_id"),
    pytest.param({"raw_payload": {"external_order_namespace": "other.order"}},
                 "Wheel {label} fill does not match the bound order", id="order_namespace"),
    pytest.param({"raw_payload": {"schema_version": "trade_execution.v1"}},
                 "Wheel {label} fill does not match the bound order", id="standard_order_missing_namespace"),
    pytest.param({"raw_payload": {"schema_version": "trade_execution.v1",
                                  "external_order_namespace": "futu.order", "futu_account_id": "123"}},
                 "Wheel {label} fill does not match the bound order", id="standard_order_missing_account_ref"),
    pytest.param({"intent": {"intent_id": None}}, "wheel event requires intent_id", id="missing_intent_id"),
    pytest.param({"source": {"market": "hk"}}, "Wheel symbol market is invalid", id="market_mismatch"),
    pytest.param({"raw_payload": {"record_id": "different-lot"}}, "lot_identity_conflict", id="lot_identity"),
    pytest.param({"recorded_at_ms": 0}, "recorded_at_ms must be a positive integer", id="recorded_time"),
])
def test_consume_characterization_rejections(mode, changes, message):
    _assert_consume_rejected(mode, changes, message)


@pytest.mark.parametrize("changes,message", [
    pytest.param({"source": {"direction": "call"}}, "Wheel Put intent requires a Put branch", id="direction"),
    pytest.param({"source": {"account": None}}, "wheel event requires account", id="missing_account"),
    pytest.param({"capacity": {"account": "other"}}, "Wheel Put cash capacity account mismatch", id="capacity_account"),
    pytest.param({"payload": {"capacity_identity_hash": ""}},
                 "wheel event requires intent capacity_identity_hash", id="missing_intent_identity"),
    pytest.param({"capacity": {"capacity_identity_hash": "changed"}},
                 "Wheel Put cash capacity identity changed", id="capacity_identity"),
    pytest.param({"payload": {"cash_reservation_currency": ""}},
                 "wheel event requires intent cash_reservation_currency", id="missing_intent_currency"),
    pytest.param({"capacity": {"cash_reservation_currency": ""}},
                 "wheel event requires cash_reservation_currency", id="missing_capacity_currency"),
    pytest.param({"capacity": {"cash_reservation_currency": "HKD"}},
                 "Wheel Put cash reservation changed", id="currency_mismatch"),
    pytest.param({"capacity": {"cash_reservation_amount": 30037.037038}},
                 "Wheel Put cash reservation changed", id="amount_outside_rounding"),
    pytest.param({"payload": {"cash_reservation_amount": None}},
                 "Wheel Put cash reservation changed", id="missing_intent_amount"),
    pytest.param({"capacity": {"cash_reservation_amount": "nan"}},
                 "Wheel Put cash reservation changed", id="nonfinite_capacity_amount"),
    pytest.param({"capacity": {"cash_reservation_amount": True}},
                 "Wheel Put cash reservation changed", id="boolean_capacity_amount"),
    pytest.param({"source": {"wheel_branch_id": " "}},
                 "wheel event requires wheel_branch_id", id="missing_branch_id"),
])
def test_consume_characterization_put_capacity_rejections(changes, message):
    _assert_consume_rejected("put", changes, message)


@pytest.mark.parametrize("mode", ["call", "legacy_call"])
@pytest.mark.parametrize("changes,message", [
    pytest.param({"capacity": {"account": "other"}}, "Wheel Call coverage account mismatch", id="capacity_account"),
    pytest.param({"capacity": {"symbol": "AAPL"}}, "Wheel Call coverage symbol mismatch", id="capacity_symbol"),
    pytest.param({"capacity": {"capacity_identity_hash": " "}},
                 "Wheel Call coverage identity is unavailable", id="capacity_identity"),
    pytest.param({"capacity": {"status": "unavailable"}}, "Wheel Call coverage is unavailable", id="coverage_status"),
    pytest.param({"capacity": {"shares_available_for_cover": None}},
                 "Wheel Call available shares are invalid", id="invalid_shares"),
    pytest.param({"capacity": {"shares_available_for_cover": 99}},
                 "Wheel Call coverage is insufficient", id="insufficient_shares"),
    pytest.param({"source": {"account": "LX"}},
                 "Wheel Call fill does not match the intent contract", id="source_account_not_normalized"),
])
def test_consume_characterization_call_capacity_rejections(mode, changes, message):
    _assert_consume_rejected(mode, changes, message)


@pytest.mark.parametrize("mode", _CONSUME_MODES)
@pytest.mark.parametrize("changes,message", [
    pytest.param({"source": {"integrity_status": "conflict"}, "intent": {"status": "cancelled"}},
                 "Wheel {owner} is not an active trusted lifecycle", id="lifecycle_before_intent"),
    pytest.param({"source": {"direction": "call"}, "intent": {"status": "cancelled"}},
                 {"call": "Wheel Call intent is not active", "put": "Wheel Put intent requires a Put branch"},
                 id="put_direction_before_intent"),
    pytest.param({"intent": {"status": "cancelled"}, "fill": {"event_type": "close"}},
                 "Wheel {label} intent is not active", id="intent_before_fill_kind"),
    pytest.param({"fill": {"position_side": "long"}, "capacity": {"capacity_identity_hash": ""}},
                 "Wheel {label} intent can only consume a Short {label} open", id="fill_kind_before_capacity"),
    pytest.param({"fill": {"strike": 101}, "capacity": {"capacity_identity_hash": ""}},
                 {"call": "Wheel Call fill does not match the intent contract",
                  "put": "Wheel Put cash capacity identity changed"}, id="directional_capacity_before_contract"),
    pytest.param({"fill": {"event_id": None}, "capacity": {"capacity_identity_hash": ""}},
                 {"call": "wheel event requires source_trade_event_id",
                  "put": "Wheel Put cash capacity identity changed"}, id="directional_capacity_before_fill_id"),
    pytest.param({"fill": {"event_id": None, "contracts": 0}},
                 "wheel event requires source_trade_event_id", id="fill_id_before_quantity"),
    pytest.param({"fill": {"contracts": 0, "multiplier": 0}},
                 "fill contracts must be a positive integer", id="quantity_before_multiplier"),
    pytest.param({"fill": {"multiplier": 0, "event_time_ms": 0}},
                 "fill multiplier must be a positive integer", id="multiplier_before_time"),
    pytest.param({"fill": {"event_time_ms": 0}, "intent": {"remaining_contracts": 0}},
                 "fill occurred_at_ms must be a positive integer", id="time_before_remainder"),
    pytest.param({"fill": {"contracts": 4, "event_time_ms": 4_999}},
                 "Wheel {label} fill exceeds intent remainder", id="remainder_before_window"),
    pytest.param({"fill": {"event_time_ms": 4_999, "strike": 101}},
                 "Wheel {label} fill is outside the intent window", id="window_before_contract"),
    pytest.param({"fill": {"strike": 101}, "raw_payload": {"order_id": "wrong"}},
                 "Wheel {label} fill does not match the intent contract", id="contract_before_order"),
    pytest.param({"raw_payload": {"order_id": "wrong"}, "capacity": {"status": "unavailable"}},
                 "Wheel {label} fill does not match the bound order", id="order_before_call_coverage"),
    pytest.param({"capacity": {"status": "unavailable"}, "intent": {"intent_id": None}},
                 {"call": "Wheel Call coverage is unavailable", "put": "wheel event requires intent_id"},
                 id="call_coverage_before_intent_id"),
    pytest.param({"intent": {"intent_id": None}, "source": {"market": "hk"}},
                 "wheel event requires intent_id", id="intent_id_before_encoding"),
    pytest.param({"source": {"market": "hk"}, "raw_payload": {"record_id": "wrong"}},
                 "Wheel symbol market is invalid", id="market_before_lot_identity"),
    pytest.param({"raw_payload": {"record_id": "wrong"}, "recorded_at_ms": 0},
                 "lot_identity_conflict", id="lot_identity_before_recorded_time"),
])
def test_consume_characterization_validation_order(mode, changes, message):
    if isinstance(message, dict):
        message = message["put" if mode == "put" else "call"]
    _assert_consume_rejected(mode, changes, message)


@pytest.mark.parametrize("mode,message", [
    ("call", "wheel event requires wheel_branch_id"),
    ("put", "wheel event requires wheel_branch_id"),
    ("legacy_call", "wheel event requires stock_lot_id"),
])
def test_consume_characterization_owner_before_recorded_time(mode, message):
    field = "wheel_branch_id" if mode == "put" else "stock_lot_id"
    _assert_consume_rejected(mode, {"source": {field: None}, "recorded_at_ms": 0}, message)


@pytest.mark.parametrize("mode", ["call", "legacy_call"])
def test_consume_characterization_missing_call_coverage(mode):
    source, intent, fill, _ = _consume_inputs(mode)
    with pytest.raises(ValueError) as error:
        _consume_public(mode, source, intent, fill, None)
    assert type(error.value) is ValueError
    assert str(error.value) == "Wheel Call requires coverage_fact"
