from src.application.ledger import trade_attribution as ledger_attribution
"""Full Wheel branches must not compete with the only unclaimed Call target."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.trade_execution import execution_identity_from_input
from src.application.futu_portfolio_context import build_futu_position_snapshot
from src.application.ledger.api import read_trade_attribution_facts, read_trade_attribution_snapshot
from src.application.trades import attribution
from src.application.trades.auto_intake import _process_payload
from src.application.wheel.capacity import trade_attribution_capacity_check
from test_trade_attribution_meituan import _call_payload, _meituan_repo, _ms

EVIDENCE = {"complete": True, "exposures": []}
NOW = _ms("2026-10-06T07:34:10Z")


def _ingest(repo, config, tmp_path, *, deal_id, occurred_at, contracts=1):
    payload = _call_payload(deal_id=deal_id, contracts=contracts)
    payload["occurred_at_utc"] = occurred_at
    if deal_id.startswith("new-"):
        payload["instrument_ref"].update(strike="82.5", expiration_ymd="2026-12-30")
    result = _process_payload(payload, repo=repo, state_path=tmp_path / "state.json",
        audit_path=tmp_path / "audit.jsonl", account_mapping={"1001": "lx"}, futu_account_ids=["1001"],
        apply_changes=True, host="127.0.0.1", port=11111, allow_external_lookup=False,
        config=config, runtime_root=tmp_path)
    assert result["status"] == "applied", result
    return execution_identity_from_input(payload), result


def _view(repo, config, *, now_ms=NOW, evidence=EVIDENCE, observation=None):
    return attribution.build_trade_attribution_view(
        read_trade_attribution_snapshot(repo, account="lx", market="hk"),
        config=config, account="lx", market="hk", now_ms=now_ms, combo_evidence=evidence,
        capacity_observation=observation or {}, combo_mode="confirm")


def _observation(repo, *, now_ms=NOW):
    positions = [{"code": "HK.03690", "sec_type": "STOCK", "qty": 2500, "can_sell_qty": 0}]
    for fact in read_trade_attribution_facts(repo, account="lx"):
        if fact["contracts_open"] <= 0:
            continue
        contract = fact["contract_key"]
        expiry = contract["expiration_ymd"]
        strike = contract["strike"]
        positions.append({"code": f"HK.03690{expiry.replace('-', '')[2:]}C{int(float(strike) * 1000):08d}",
            "stock_owner": "HK.03690", "sec_type": "OPTION", "qty": -fact["contracts_open"],
            "option_type": "CALL", "option_strike_price": strike, "strike_time": expiry, "multiplier": 500})
    snapshot = build_futu_position_snapshot(rows=positions,
        broker_account_ref={"broker_id": "futu", "external_account_id": "1001", "environment": "REAL",
            "account_label": "lx", "broker_account_id": "futu:REAL:1001"},
        markets=["HK"], asset_types=["stock", "option"], completeness="complete",
        observed_at_utc=datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat())
    return {"portfolio": {"capacity_authority": {"status": "available", "logical_account": "lx",
        "futu_account_id": "1001", "trd_env": "REAL", "market": "hk"}, "position_snapshot_input": snapshot}}


def _occupied_scope(tmp_path, monkeypatch, *, covered=4, policy_effective_from_ms=None):
    # Reuse real ingress, five Put assignments and the existing multi-allocation writer.
    monkeypatch.setattr(attribution.time, "time", lambda: _ms("2026-09-28T00:00:00Z") / 1000)
    repo, config, _ = _meituan_repo(tmp_path, call_contracts=3)
    monkeypatch.setattr(ledger_attribution, "trade_attribution_capacity_check",
        lambda **_: {"status": "available", "reason_codes": []})
    view = _view(repo, config, now_ms=_ms("2026-09-28T00:00:00Z"))
    call = next(row for row in view["rows"] if row["contracts_open"] == 3)
    branches = sorted(candidate["wheel_branch_id"] for candidate in call["candidates"])
    chosen = tuple(branches[:3])
    attribution.apply_trade_attribution(repo, account="lx", market="hk", config=config,
        execution_key=call["execution_key"], candidate_id="wheel-multi:" + canonical_sha256(sorted(chosen))[:24],
        expected_input_hash=call["input_hash"], request_id="fixture:three", actor="fixture:operator",
        combo_evidence=EVIDENCE, capacity_observation={}, combo_mode="confirm", manual=True,
        wheel_branch_ids=chosen)
    if covered == 4:
        monkeypatch.setattr(attribution.time, "time", lambda: _ms("2026-09-29T00:00:10Z") / 1000)
        execution, _ = _ingest(repo, config, tmp_path, deal_id="prior-single",
            occurred_at="2026-09-29T00:00:00Z")
        view = _view(repo, config, now_ms=_ms("2026-09-29T00:00:10Z"))
        call = next(row for row in view["rows"] if row["execution_key"] == execution)
        attribution.apply_trade_attribution(repo, account="lx", market="hk", config=config,
            execution_key=execution, candidate_id="wheel:" + branches[3], expected_input_hash=call["input_hash"],
            request_id="fixture:single", actor="fixture:operator", combo_evidence=EVIDENCE,
            capacity_observation={}, combo_mode="confirm", manual=True)
    with repo._writer_connection(begin_immediate=True) as conn:
        enabled_at = policy_effective_from_ms if policy_effective_from_ms is not None else _ms("2026-10-01T00:00:00Z")
        conn.execute("""INSERT INTO trade_attribution_policy_enablings
            (broker, physical_account_id, environment, account, market, policy_version,
             effective_from_ms, created_at_ms, actor, request_id, request_hash)
            VALUES ('futu', '1001', 'REAL', 'lx', 'hk', 'trade_attribution.v2', ?, ?,
                    'fixture', 'fixture:cutover', ?)""", (enabled_at, enabled_at, "a" * 64))
    monkeypatch.setattr(attribution.time, "time", lambda: NOW / 1000)
    monkeypatch.setattr(ledger_attribution, "trade_attribution_capacity_check", trade_attribution_capacity_check)
    execution, receipt = _ingest(repo, config, tmp_path, deal_id="new-call",
        occurred_at="2026-10-06T07:34:03Z")
    return repo, config, branches, execution, receipt


def test_only_unclaimed_branch_is_selected_and_existing_links_do_not_conflict(tmp_path, monkeypatch):
    repo, config, branches, execution, receipt = _occupied_scope(tmp_path, monkeypatch)
    view = _view(repo, config, observation=_observation(repo))
    assert [branch["coverage"]["available_shares"] for branch in
            sorted(view["wheel_model"]["wheel_branches"], key=lambda row: row["wheel_branch_id"])] == [0, 0, 0, 0, 500]
    target = next(row for row in view["rows"] if row["execution_key"] == execution)
    assert target["candidate_ids"] == ["wheel:" + branches[-1]]
    assert target["selected_candidate_id"] == "wheel:" + branches[-1]
    assert target["status"] == "pending" and target["reason_codes"] == ["awaiting_ledger_commit"]
    assert all(row["status"] == "linked" for row in view["rows"]
               if row["contracts_open"] > 0 and row["execution_key"] != execution)
    # Ingress does not observe live broker capacity; the receipt must remain pending.
    assert receipt["attribution_result"]["status"] == "pending"
    assert receipt["attribution_result"]["candidate_ids"] == ["wheel:" + branches[-1]]


def test_reconcile_links_last_branch_once_and_preserves_economics(tmp_path, monkeypatch):
    repo, config, branches, execution, _ = _occupied_scope(tmp_path, monkeypatch)
    observation = _observation(repo)
    monkeypatch.setattr("src.application.wheel.capacity.observe_trade_attribution_capacity", lambda **_: observation)
    before = repo.list_trade_events()
    opens = [row for row in before if row["event_type"] == "open"]
    kwargs = dict(config=config, account="lx", market="hk", runtime_root=tmp_path,
        inbox_path=tmp_path / "inbox.sqlite3", combo_mode="confirm")
    result = attribution.reconcile_trade_attribution_account(repo, **kwargs)
    assert result["linked"] == 1 and result["conflicts"] == 0 and result["errors"] == [], result
    linked = next(row for row in read_trade_attribution_facts(repo, account="lx") if row["execution_key"] == execution)
    assert linked["status"] == "linked" and linked["wheel_branch_id"] == branches[-1]
    assert linked["origin"] == "rule"
    assert len(repo.list_trade_events()) == len(before) + 1
    assert [row for row in repo.list_trade_events() if row["event_type"] == "open"] == opens
    view = _view(repo, config, observation=observation)
    assert all(branch["coverage"]["status"] == "full" for branch in view["wheel_model"]["wheel_branches"])
    retry = attribution.reconcile_trade_attribution_account(repo, **kwargs)
    assert retry["linked"] == 0 and retry["conflicts"] == 0 and retry["errors"] == [], retry
    assert len(repo.list_trade_events()) == len(before) + 1


def test_two_unclaimed_branches_still_require_manual_choice(tmp_path, monkeypatch):
    repo, config, branches, execution, _ = _occupied_scope(tmp_path, monkeypatch, covered=3)
    target = next(row for row in _view(repo, config, observation=_observation(repo))["rows"]
                  if row["execution_key"] == execution)
    assert target["candidate_ids"] == ["wheel:" + branch for branch in branches[3:]]
    assert target["selected_candidate_id"] is None and target["reason_codes"] == ["multiple_strategy_candidates"]


@pytest.mark.parametrize("missing", ["capacity", "stale_capacity"])
def test_unique_remaining_branch_cannot_bypass_incomplete_or_stale_evidence(tmp_path, monkeypatch, missing):
    repo, config, _, execution, _ = _occupied_scope(tmp_path, monkeypatch)
    observation = {} if missing == "capacity" else _observation(repo, now_ms=NOW - 61000)
    target = next(row for row in _view(repo, config, observation=observation)["rows"]
                  if row["execution_key"] == execution)
    assert target["status"] == "pending" and target["selected_candidate_id"] is None


def test_two_pending_calls_against_last_branch_remain_blocked(tmp_path, monkeypatch):
    repo, config, branches, execution, _ = _occupied_scope(tmp_path, monkeypatch)
    second, _ = _ingest(repo, config, tmp_path, deal_id="new-second", occurred_at="2026-10-06T07:34:04Z")
    view = _view(repo, config, observation=_observation(repo))
    for row in view["rows"]:
        if row["execution_key"] in {execution, second}:
            assert row["candidate_ids"] == ["wheel:" + branches[-1]]
            assert row["selected_candidate_id"] is None
            assert "competing_fills_exceed_capacity" in row["reason_codes"]


@pytest.mark.parametrize("uncertainty", [
    "historical_not_full", "historical_unknown", "historical_untrusted", "current_unknown", "current_untrusted",
    "reservation_only", "partial", "overallocated", "invalid_intent", "matching_intent",
])
def test_full_branch_exclusion_requires_unambiguous_owner_evidence(tmp_path, monkeypatch, uncertainty):
    repo, config, branches, execution, _ = _occupied_scope(tmp_path, monkeypatch)
    branch_id = branches[0]
    current_owner = ledger_attribution.build_wheel_read_model_with_capacity_from_rows
    historical_owner = ledger_attribution._historical_attribution_branches
    intent_owner = ledger_attribution.resolve_wheel_fill_intent

    def change(model, *, historical):
        model = deepcopy(model)
        if historical != uncertainty.startswith("historical_"):
            return model
        branch = model[branch_id] if historical else next(
            row for row in model["wheel_branches"] if row["wheel_branch_id"] == branch_id
        )
        coverage = branch["coverage"]
        if uncertainty.endswith("untrusted"):
            branch["integrity_status"] = "conflict"
            branch["reason_codes"] = ["wheel_option_units_invalid"]
        elif uncertainty.endswith("unknown"):
            coverage["status"] = "unavailable"
        elif uncertainty == "historical_not_full":
            branch.update(active_option_committed_shares=0, active_option_lot_ids=[])
            coverage.update(status="none", committed_shares=0, available_shares=500)
        elif uncertainty == "reservation_only":
            branch.update(active_option_committed_shares=0, active_option_lot_ids=[], active_intent_reserved_shares=500)
            coverage.update(status="none", committed_shares=0, reserved_shares=500, available_shares=0)
        elif uncertainty == "partial":
            branch["active_option_committed_shares"] = 250
            coverage.update(status="partial", committed_shares=250, available_shares=250)
        elif uncertainty == "overallocated":
            branch["active_option_committed_shares"] = 1000
            coverage.update(status="overallocated", committed_shares=1000, available_shares=0)
        return model

    def current(*args, **kwargs):
        return tuple(change(model, historical=False) for model in current_owner(*args, **kwargs))

    def historical(*args, **kwargs):
        model = historical_owner(*args, **kwargs)
        # Change only the target fill-time view, not the history of prior linked calls.
        return change(model, historical=True) if kwargs["as_of_ms"] == NOW - 7000 else model

    def intent(branch, fill, *args, **kwargs):
        if branch["wheel_branch_id"] == branch_id and fill["event_time_ms"] == NOW - 7000:
            if uncertainty == "invalid_intent":
                return {"intent": None, "reserved_contracts_to_consume": 0,
                        "reason_codes": ["multiple_or_invalid_wheel_intents"]}
            if uncertainty == "matching_intent":
                return {"intent": {"intent_id": "fixture:matching", "remaining_contracts": 1},
                        "reserved_contracts_to_consume": 1, "reason_codes": []}
        return intent_owner(branch, fill, *args, **kwargs)

    monkeypatch.setattr(ledger_attribution, "build_wheel_read_model_with_capacity_from_rows", current)
    monkeypatch.setattr(ledger_attribution, "_historical_attribution_branches", historical)
    monkeypatch.setattr(ledger_attribution, "resolve_wheel_fill_intent", intent)
    target = next(row for row in _view(repo, config, observation=_observation(repo))["rows"]
                  if row["execution_key"] == execution)
    assert "wheel:" + branch_id in target["candidate_ids"]
    assert target["status"] == "pending" and target["selected_candidate_id"] is None


def test_new_competing_fill_invalidates_previous_unique_target_preview(tmp_path, monkeypatch):
    repo, config, branches, execution, _ = _occupied_scope(tmp_path, monkeypatch)
    observation = _observation(repo)
    preview = next(row for row in _view(repo, config, observation=observation)["rows"]
                   if row["execution_key"] == execution)
    assert preview["selected_candidate_id"] == "wheel:" + branches[-1]
    _ingest(repo, config, tmp_path, deal_id="new-concurrent", occurred_at="2026-10-06T07:34:04Z")
    before = read_trade_attribution_snapshot(repo, account="lx", market="hk")
    with pytest.raises(ValueError, match="evidence changed"):
        attribution.apply_trade_attribution(repo, account="lx", market="hk", config=config,
            execution_key=execution, candidate_id=preview["selected_candidate_id"],
            expected_input_hash=preview["input_hash"], request_id="fixture:old-preview", actor="fixture:rule",
            combo_evidence=EVIDENCE, capacity_observation=observation, combo_mode="confirm")
    assert read_trade_attribution_snapshot(repo, account="lx", market="hk") == before


def test_rule_settled_ordinary_call_not_reopened_when_unrelated_wheel_branch_later_releases(
    tmp_path, monkeypatch,
):
    from dataclasses import replace

    from domain.domain.ledger import TradeEvent
    from src.application.ledger.api import ordinary_attribution_window
    from src.application.ledger.writer import persist_trade_event_objects_atomically
    from src.application.wheel.read_model import build_wheel_read_model

    repo, config, branches, fifth_execution, _ = _occupied_scope(tmp_path, monkeypatch)
    # Link the 5th branch so all 5 Wheel branches are full before the ordinary Call arrives.
    preview_fifth = next(
        row for row in _view(repo, config, observation=_observation(repo))["rows"]
        if row["execution_key"] == fifth_execution
    )
    attribution.apply_trade_attribution(
        repo, account="lx", market="hk", config=config,
        execution_key=fifth_execution, candidate_id="wheel:" + branches[-1],
        expected_input_hash=preview_fifth["input_hash"], request_id="fixture:fifth",
        actor="fixture:rule", combo_evidence=EVIDENCE,
        capacity_observation=_observation(repo), combo_mode="confirm",
    )
    fifth_open = next(
        row for row in repo.list_trade_events()
        if row["event_type"] == "open"
        and (row.get("raw_payload") or {}).get("execution_id") == fifth_execution
    )

    # Ingest an unrelated 6th ordinary Call while all 5 branches are full.
    ordinary_fill_ms = _ms("2026-10-06T07:35:00Z")
    ordinary_payload = _call_payload(deal_id="ordinary-call", contracts=1)
    ordinary_payload["occurred_at_utc"] = "2026-10-06T07:35:00Z"
    ordinary_payload["instrument_ref"].update(strike="85", expiration_ymd="2026-12-30")
    ordinary_execution = execution_identity_from_input(ordinary_payload)
    receipt = _process_payload(
        ordinary_payload, repo=repo, state_path=tmp_path / "state.json",
        audit_path=tmp_path / "audit.jsonl", account_mapping={"1001": "lx"},
        futu_account_ids=["1001"], apply_changes=True, host="127.0.0.1", port=11111,
        allow_external_lookup=False, config=config, runtime_root=tmp_path,
    )
    assert receipt["status"] == "applied", receipt

    # Settle the 6th Call as rule-origin ordinary after market day end.
    day_start, day_end = ordinary_attribution_window({
        "contract_key": {"underlying_symbol": "3690.HK"},
        "event_time_ms": ordinary_fill_ms,
    })
    settle_ms = day_end + 60_000
    monkeypatch.setattr(attribution.time, "time", lambda: settle_ms / 1000)
    obs = _observation(repo, now_ms=settle_ms)
    # Add 500 extra free stock shares so broker shares cover all 6 Calls (3000 shares).
    obs["portfolio"]["position_snapshot_input"]["rows"][0]["quantity"] = "3000"
    obs["portfolio"]["position_snapshot_input"]["rows"][0]["qty"] = 3000
    scope = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL", "account": "lx"}
    day_execs = [
        (row.get("raw_payload") or {}).get("execution_input")
        for row in repo.list_trade_events()
        if row["event_type"] == "open" and day_start <= int(row["event_time_ms"]) < day_end
    ]
    orders = {
        "scope": scope, "retcode": 0, "coverage_complete": True, "pagination_complete": True,
        "rows": [
            {
                "order_id": item["external_order_id"],
                "status": "terminal_with_fill",
                "dealt_qty": str(item["quantity"]),
                "created_at_ms": ordinary_fill_ms,
            }
            for item in day_execs
        ],
    }
    history = {
        "dataset": "executions", "request_id": "source-query", "trd_env": "REAL",
        "window_start_utc": datetime.fromtimestamp(day_start / 1000, timezone.utc).isoformat(),
        "window_end_utc": datetime.fromtimestamp(settle_ms / 1000, timezone.utc).isoformat(),
        "account_results": [{
            "futu_account_id": "1001", "trd_env": "REAL", "coverage_status": "complete",
            "coverage_complete": True, "pagination_complete": True,
            "row_count": len(day_execs), "accepted_row_count": len(day_execs),
            "covered_start_utc": datetime.fromtimestamp(day_start / 1000, timezone.utc).isoformat(),
            "covered_end_utc": datetime.fromtimestamp(settle_ms / 1000, timezone.utc).isoformat(),
        }],
    }
    obs["ordinary_evidence"] = {
        "scope": scope, "window_start_ms": day_start, "window_end_ms": settle_ms,
        "observed_at_ms": settle_ms, "history": history, "executions": day_execs,
        "current_orders": deepcopy(orders), "history_orders": deepcopy(orders),
    }
    preview_ord = next(
        row for row in _view(repo, config, now_ms=settle_ms, observation=obs)["rows"]
        if row["execution_key"] == ordinary_execution
    )
    assert preview_ord["selected_candidate_id"] == "ordinary", preview_ord
    applied = attribution.apply_trade_attribution(
        repo, account="lx", market="hk", config=config,
        execution_key=ordinary_execution, candidate_id="ordinary",
        expected_input_hash=preview_ord["input_hash"],
        request_id="rule:ordinary-call", actor="trade_intake:attribution_rule",
        combo_evidence=EVIDENCE, capacity_observation=obs, combo_mode="confirm",
    )
    assert applied["status"] == "ordinary" and applied["origin"] == "rule"

    # Weeks later, close the 5th Wheel branch's Call, freeing 500 shares on branches[-1].
    close_ms = settle_ms + 7 * 86_400_000
    monkeypatch.setattr(attribution.time, "time", lambda: close_ms / 1000)
    fifth_event = TradeEvent.from_dict(fifth_open)
    close_event = replace(
        fifth_event,
        event_id="close-fifth-wheel-call",
        event_type="close",
        event_time_ms=close_ms,
        target_lot_id=fifth_event.lot_id,
        target_event_id=None,
        raw_payload={"side": "buy"},
    )
    persist_trade_event_objects_atomically(repo, [close_event])

    after_obs = _observation(repo, now_ms=close_ms + 1000)
    after_obs["portfolio"]["position_snapshot_input"]["rows"][0]["quantity"] = "3000"
    after_obs["portfolio"]["position_snapshot_input"]["rows"][0]["qty"] = 3000
    after_view = _view(repo, config, now_ms=close_ms + 1000, observation=after_obs)
    ordinary_row = next(
        row for row in after_view["rows"] if row["execution_key"] == ordinary_execution
    )
    assert ordinary_row["status"] == "ordinary", ordinary_row
    assert ordinary_row["origin"] == "rule"
    assert ordinary_row["candidate_ids"] == []

    # Freed Wheel branch must enter ready, not linkage_unresolved, while rule ordinary stands.
    wheel_after = build_wheel_read_model(repo, "lx", close_ms + 1000, market="hk")
    freed = next(b for b in wheel_after["wheel_branches"] if b["wheel_branch_id"] == branches[-1])
    assert freed["phase"] == "ready", freed
    assert wheel_after["linkage_candidates"] == []

    # Even when a new unlinked Call arrives on the freed branch (making it temporarily
    # linkage_unresolved), the older rule-settled ordinary Call must NOT reopen or compete.
    new_call_ms = close_ms + 1500
    monkeypatch.setattr(attribution.time, "time", lambda: new_call_ms / 1000)
    new_call_exec, _ = _ingest(
        repo, config, tmp_path, deal_id="new-wheel-call",
        occurred_at=datetime.fromtimestamp(new_call_ms / 1000, timezone.utc).isoformat(),
    )
    obs_with_new = _observation(repo, now_ms=new_call_ms + 100)
    obs_with_new["portfolio"]["position_snapshot_input"]["rows"][0]["quantity"] = "3000"
    obs_with_new["portfolio"]["position_snapshot_input"]["rows"][0]["qty"] = 3000
    view_with_new = _view(repo, config, now_ms=new_call_ms + 100, observation=obs_with_new)
    ordinary_still = next(
        row for row in view_with_new["rows"] if row["execution_key"] == ordinary_execution
    )
    new_call_row = next(
        row for row in view_with_new["rows"] if row["execution_key"] == new_call_exec
    )
    assert ordinary_still["status"] == "ordinary", ordinary_still
    assert ordinary_still["candidate_ids"] == []
    assert new_call_row["selected_candidate_id"] == "wheel:" + branches[-1], new_call_row

    # Voiding the rule ordinary proof must restore linkage_unresolved on the freed branch.
    proof = next(
        TradeEvent.from_dict(row) for row in repo.list_trade_events()
        if row["event_type"] == "adjust"
        and (row.get("raw_payload") or {}).get("attribution_action") == "ordinary"
    )
    void_ms = close_ms + 2000
    persist_trade_event_objects_atomically(repo, [replace(
        proof, event_id="void-rule-ordinary", event_type="void",
        event_time_ms=void_ms, target_lot_id=None, target_event_id=proof.event_id, raw_payload={},
    )])
    wheel_restored = build_wheel_read_model(repo, "lx", void_ms + 1, market="hk")
    freed_restored = next(b for b in wheel_restored["wheel_branches"] if b["wheel_branch_id"] == branches[-1])
    assert freed_restored["phase"] == "linkage_unresolved", freed_restored


def _setup_sequential_rule_calls_repo(tmp_path, monkeypatch, *, market: str):
    from cash_evidence_helpers import cash_portfolio
    from domain.domain.ledger import ContractKey, TradeEvent
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.ledger.writer import persist_trade_event_objects_atomically
    from src.application.wheel import capacity
    from src.application.wheel.config import resolve_wheel_activation_descriptor

    symbol = "FUTU" if market == "us" else "0700.HK"
    stock_code = "US.FUTU" if market == "us" else "HK.00700"
    currency = "USD" if market == "us" else "HKD"
    ledger = tmp_path / "output_shared" / "state" / "option_positions.sqlite3"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    repo = SQLiteOptionPositionsRepository(ledger)
    t0 = _ms("2026-11-01T00:00:00Z")
    config = {
        "market": market,
        "_resolved": {"market": market},
        "accounts": ["lx"],
        "portfolio": {"source": "futu", "base_currency": "CNY"},
        "account_settings": {"lx": {"futu": {"account_id": "1001", "trd_env": "REAL"}}},
        "wheel": {
            "accounts": ["lx"],
            "min_dte": 7,
            "call": {"min_dte": 7},
            "put": {"min_dte": 7},
            "activation_by_account": {
                "lx": {"generation": 1, "activated_at_ms": t0, "deactivated_at_ms": None},
            },
        },
    }
    desc = resolve_wheel_activation_descriptor(config, market=market, account="lx")
    monkeypatch.setattr("src.application.ledger.repository_assigned_stock.now_ms", lambda: t0)
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.open_wheel_activation_window(
            market=market, account="lx", expected_current_generation=0,
            policy_hash=desc["policy_hash"], request_id=f"{market}-win-dte7",
            request_hash="b" * 64, conn=conn,
        )
        conn.execute(
            """INSERT INTO trade_attribution_policy_enablings
            (broker, physical_account_id, environment, account, market, policy_version,
             effective_from_ms, created_at_ms, actor, request_id, request_hash)
            VALUES ('futu', '1001', 'REAL', 'lx', ?, 'trade_attribution.v2', ?, ?, 'fixture', ?, ?)""",
            (market, t0, t0, f"{market}-v2", "a" * 64),
        )

    def make_obs(now_ms: int, stock_qty: int) -> dict:
        ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
        observed_iso = datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat()
        positions = [{"code": stock_code, "sec_type": "STOCK", "qty": stock_qty, "can_sell_qty": stock_qty}]
        for fact in read_trade_attribution_facts(repo, account="lx"):
            if fact["contracts_open"] <= 0:
                continue
            c = fact["contract_key"]
            expiry = c["expiration_ymd"]
            strike = float(c["strike"])
            positions.append({
                "code": f"{stock_code}{expiry.replace('-', '')[2:]}C{int(round(strike * 1000)):08d}",
                "stock_owner": stock_code,
                "sec_type": "OPTION",
                "qty": -fact["contracts_open"],
                "option_type": "CALL",
                "option_strike_price": strike,
                "strike_time": expiry,
                "multiplier": int(fact["multiplier"]),
            })
        snapshot = build_futu_position_snapshot(
            rows=positions,
            broker_account_ref={**ref, "account_label": "lx", "broker_account_id": "futu:REAL:1001"},
            markets=[market.upper()],
            asset_types=["stock", "option"],
            completeness="complete",
            observed_at_utc=observed_iso,
        )
        portfolio = cash_portfolio({
            "cash_source_observed_at": observed_iso,
            "capacity_authority": {
                "status": "available", "logical_account": "lx",
                "futu_account_id": "1001", "trd_env": "REAL", "market": market,
            },
            "position_snapshot_input": snapshot,
            "cash_by_currency": {currency: 100_000.0},
            "exchange_rates": {
                "rates": {"USDCNY": 7.2, "HKDCNY": 0.92},
                "pairs": {
                    "USDCNY": {"rate": 7.2, "source": "tencent_quote", "quote_at_utc": observed_iso, "observed_at_utc": observed_iso},
                    "HKDCNY": {"rate": 0.92, "source": "tencent_quote", "quote_at_utc": observed_iso, "observed_at_utc": observed_iso},
                },
            },
            "exchange_rate_status": "ready",
        }, account_id="1001")
        portfolio["cash_snapshot"]["max_age_sec"] = 300
        return {"portfolio": portfolio}

    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    stages = [
        ("105C", 105.0, "2026-11-05T15:00:00Z", "2026-11-20T21:00:00Z", 105.0, "2027-02-19", "2026-11-24T15:00:00Z", "2026-11-24T16:00:00Z", 100),
        ("100.5C", 100.5, "2026-11-06T15:00:00Z", "2026-11-24T21:00:00Z", 100.5, "2027-01-15", "2026-11-25T15:00:00Z", "2026-11-25T16:00:00Z", 200),
        ("97.45C", 97.45, "2026-12-01T15:00:00Z", "2026-12-18T21:00:00Z", 97.45, "2027-01-15", "2026-12-22T15:00:00Z", "2026-12-23T03:01:00Z", 300),
    ]
    exec_by_label: dict[str, str] = {}
    for idx, (label, p_strike, p_open, a_iso, c_strike, c_exp, c_open, rec_iso, qty) in enumerate(stages):
        put_id = f"{market}-put-{idx}"
        put_contract = ContractKey.from_values(
            broker="富途", account="lx", underlying_symbol=symbol,
            option_type="put", strike=p_strike, expiration_ymd=a_iso[:10],
        )
        put_exec = {"external_id_namespace": "futu.deal", "external_execution_id": put_id, "broker_account_ref": ref}
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=put_id, event_type="open", event_time_ms=_ms(p_open),
            contract_key=put_contract, contracts=1, price=2.0, multiplier=100, currency=currency,
            source="test", lot_id=f"lot-{put_id}",
            raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": put_id,
                         "external_event_key": f"futu:{put_id}", "execution_input": put_exec,
                         "execution_id": execution_identity_from_input(put_exec), "multiplier_source": "payload"},
        )])
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=f"{market}-assign-{idx}", event_type="assignment", event_time_ms=_ms(a_iso),
            contract_key=put_contract, contracts=1, price=0, multiplier=100, currency=currency,
            source="test", target_lot_id=f"lot-{put_id}",
            raw_payload={"side": "buy", "target_lot_id": f"lot-{put_id}",
                         "stock_settlement": {"side": "buy", "shares": 100, "price": p_strike, "fees": 0,
                                              "currency": currency, "fee_provenance": {"basis": "actual", "source": "test"}}},
        )], wheel_start_enabled=True)
        call_id = f"{market}-call-{idx}"
        call_exec = {"external_id_namespace": "futu.deal", "external_execution_id": call_id, "broker_account_ref": ref}
        call_ek = execution_identity_from_input(call_exec)
        exec_by_label[label] = call_ek
        persist_trade_event_objects_atomically(repo, [TradeEvent(
            event_id=call_id, event_type="open", event_time_ms=_ms(c_open),
            contract_key=ContractKey.from_values(
                broker="富途", account="lx", underlying_symbol=symbol,
                option_type="call", strike=c_strike, expiration_ymd=c_exp,
            ),
            contracts=1, price=5.0, multiplier=100, currency=currency,
            source="test", lot_id=f"lot-{call_id}",
            raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": call_id,
                         "external_event_key": f"futu:{call_id}", "execution_input": call_exec,
                         "execution_id": call_ek, "multiplier_source": "payload"},
        )])
        rec_ms = _ms(rec_iso)
        obs = make_obs(rec_ms, qty)
        monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda _o=obs, **_: _o)
        monkeypatch.setattr(attribution.time, "time", lambda _ms_val=rec_ms: _ms_val / 1000)
        monkeypatch.setattr(ledger_attribution.time, "time", lambda _ms_val=rec_ms: _ms_val / 1000)
        res = attribution.reconcile_trade_attribution_account(
            repo, config=config, account="lx", market=market,
            runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
        )
        assert res["linked"] == 1 and res["conflicts"] == 0 and res["errors"] == [], (label, res)

    facts = {f["execution_key"]: f for f in read_trade_attribution_facts(repo, account="lx")}
    for label, ek in exec_by_label.items():
        assert facts[ek]["status"] == "linked", label
        assert facts[ek]["origin"] == "rule", label
        assert "narrowing_basis" not in facts[ek], label
    return repo, config, desc, exec_by_label, make_obs


@pytest.mark.parametrize("market", ["us", "hk"])
def test_1586_three_rule_wheel_calls_stay_linked_across_policy_drift_accept_and_reconciles(
    tmp_path, monkeypatch, market,
):
    from src.application.ledger.repository_wheel_policy import WINDOW_FIELDS
    from src.application.wheel import capacity
    from src.application.wheel.config import resolve_wheel_activation_descriptor

    repo, config_dte7, desc7, exec_by_label, make_obs = _setup_sequential_rule_calls_repo(
        tmp_path, monkeypatch, market=market,
    )
    config_dte14 = deepcopy(config_dte7)
    config_dte14["wheel"]["min_dte"] = 14
    config_dte14["wheel"]["call"]["min_dte"] = 14
    config_dte14["wheel"]["put"]["min_dte"] = 14
    desc14 = resolve_wheel_activation_descriptor(config_dte14, market=market, account="lx")
    assert desc14["policy_hash"] != desc7["policy_hash"]

    drift_ms = _ms("2026-12-24T01:00:00Z")
    obs_drift = make_obs(drift_ms, 300)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **_: obs_drift)
    monkeypatch.setattr(attribution.time, "time", lambda: drift_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: drift_ms / 1000)

    # During policy drift (readiness.ready == False -> wheel_branch_not_ready),
    # 97.45C sees full branches alongside its own branch, yet stays linked (not late_competing_evidence).
    snap_drift = read_trade_attribution_snapshot(repo, account="lx", market=market)
    view_drift = ledger_attribution.build_trade_attribution_view(
        snap_drift, config=config_dte14, account="lx", market=market,
        now_ms=drift_ms, capacity_observation=obs_drift,
    )
    rows_drift = {r["execution_key"]: r for r in view_drift["rows"]}
    assert len(rows_drift[exec_by_label["97.45C"]]["candidates"]) == 3
    for label, ek in exec_by_label.items():
        assert rows_drift[ek]["status"] == "linked", (market, label, rows_drift[ek])
        assert rows_drift[ek]["reason_codes"] == ["existing_attribution_preserved"]

    # Repeated reconciles during policy drift must write 0 conflicts
    for _ in range(2):
        rec = attribution.reconcile_trade_attribution_account(
            repo, config=config_dte14, account="lx", market=market,
            runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
        )
        assert rec["conflicts"] == 0 and rec["errors"] == [], rec
    assert [e for e in repo.list_wheel_events(account="lx") if e["event_type"] == "wheel_attribution_conflict"] == []

    # Simulate accept-policy (bind DTE=14 policy_hash -> readiness.ready == True again)
    accept_ms = _ms("2026-12-24T01:05:00Z")
    monkeypatch.setattr("src.application.ledger.repository_assigned_stock.now_ms", lambda: accept_ms)
    raw_window = repo.list_wheel_activation_windows(market=market, account="lx")[-1]
    ledger_path = repo.db_path.resolve()
    st = ledger_path.stat()
    bind_req = {
        "schema_version": "wheel_policy_rebind_request.v1",
        "market": market,
        "account": "lx",
        "expected_revision": 0,
        "effective_policy_hash": desc7["policy_hash"],
        "target_policy_hash": desc14["policy_hash"],
        "request_id": f"accept-{market}-dte14",
        "actor": "test",
        "window": {k: raw_window[k] for k in WINDOW_FIELDS},
        "source": {"path": str(tmp_path / "config.yaml"), "device": st.st_dev, "inode": st.st_ino, "sha256": "c" * 64},
        "runtime": {"path": str(tmp_path / f"config.{market}.json"), "device": st.st_dev, "inode": st.st_ino, "sha256": "d" * 64},
        "ledger": {"path": str(ledger_path), "device": st.st_dev, "inode": st.st_ino},
    }
    with repo._writer_connection(begin_immediate=True) as conn:
        repo.append_wheel_policy_binding(
            request=bind_req, request_hash=canonical_sha256(bind_req), conn=conn,
        )

    obs_after = make_obs(accept_ms, 300)
    monkeypatch.setattr(capacity, "observe_trade_attribution_capacity", lambda **_: obs_after)
    monkeypatch.setattr(attribution.time, "time", lambda: accept_ms / 1000)
    monkeypatch.setattr(ledger_attribution.time, "time", lambda: accept_ms / 1000)
    rec_after = attribution.reconcile_trade_attribution_account(
        repo, config=config_dte14, account="lx", market=market,
        runtime_root=tmp_path, inbox_path=tmp_path / "inbox.sqlite3",
    )
    assert rec_after["conflicts"] == 0 and rec_after["errors"] == [], rec_after
    snap_after = read_trade_attribution_snapshot(repo, account="lx", market=market)
    view_after = ledger_attribution.build_trade_attribution_view(
        snap_after, config=config_dte14, account="lx", market=market,
        now_ms=accept_ms, capacity_observation=obs_after,
    )
    for br in view_after["wheel_model"]["wheel_branches"]:
        assert br["integrity_status"] == "trusted", br
        assert "strategy_attribution_conflict" not in (br.get("reason_codes") or [])
    rows_after = {r["execution_key"]: r for r in view_after["rows"]}
    for label, ek in exec_by_label.items():
        assert rows_after[ek]["status"] == "linked", (market, label, rows_after[ek])
        assert rows_after[ek]["reason_codes"] == ["existing_attribution_preserved"]


def test_1586_unclaimed_free_branch_still_flags_late_competing_evidence_and_pending_keeps_candidates(
    tmp_path, monkeypatch,
):
    from domain.domain.ledger import ContractKey, TradeEvent
    from src.application.ledger.writer import persist_trade_event_objects_atomically

    repo, config_dte7, _desc7, exec_by_label, make_obs = _setup_sequential_rule_calls_repo(
        tmp_path, monkeypatch, market="us",
    )
    # Introduce a 4th active branch assigned BEFORE 97.45C opened (free 100 shares, NOT exhausted!)
    ref = {"broker_id": "futu", "external_account_id": "1001", "environment": "REAL"}
    put_contract = ContractKey.from_values(
        broker="富途", account="lx", underlying_symbol="FUTU",
        option_type="put", strike=95.0, expiration_ymd="2026-12-18",
    )
    put_exec = {"external_id_namespace": "futu.deal", "external_execution_id": "us-put-free", "broker_account_ref": ref}
    persist_trade_event_objects_atomically(repo, [TradeEvent(
        event_id="us-put-free", event_type="open", event_time_ms=_ms("2026-12-02T15:00:00Z"),
        contract_key=put_contract, contracts=1, price=2.0, multiplier=100, currency="USD",
        source="test", lot_id="lot-us-put-free",
        raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": "us-put-free",
                     "external_event_key": "futu:us-put-free", "execution_input": put_exec,
                     "execution_id": execution_identity_from_input(put_exec), "multiplier_source": "payload"},
    )])
    persist_trade_event_objects_atomically(repo, [TradeEvent(
        event_id="us-assign-free", event_type="assignment", event_time_ms=_ms("2026-12-19T21:00:00Z"),
        contract_key=put_contract, contracts=1, price=0, multiplier=100, currency="USD",
        source="test", target_lot_id="lot-us-put-free",
        raw_payload={"side": "buy", "target_lot_id": "lot-us-put-free",
                     "stock_settlement": {"side": "buy", "shares": 100, "price": 95.0, "fees": 0,
                                          "currency": "USD", "fee_provenance": {"basis": "actual", "source": "test"}}},
    )], wheel_start_enabled=True)

    check_ms = _ms("2026-12-24T01:10:00Z")
    obs = make_obs(check_ms, 400)
    snap = read_trade_attribution_snapshot(repo, account="lx", market="us")
    view = ledger_attribution.build_trade_attribution_view(
        snap, config=config_dte7, account="lx", market="us", now_ms=check_ms, capacity_observation=obs,
    )
    row_97 = next(r for r in view["rows"] if r["execution_key"] == exec_by_label["97.45C"])
    assert row_97["status"] == "conflict"
    assert "late_competing_evidence" in row_97["reason_codes"]

    # Also verify a brand-new pending Call during policy drift still sees full branches in proposals (proposal layer untouched)
    config_dte14 = deepcopy(config_dte7)
    config_dte14["wheel"]["min_dte"] = 14
    config_dte14["wheel"]["call"]["min_dte"] = 14
    new_exec = {"external_id_namespace": "futu.deal", "external_execution_id": "us-call-pending", "broker_account_ref": ref}
    new_ek = execution_identity_from_input(new_exec)
    persist_trade_event_objects_atomically(repo, [TradeEvent(
        event_id="us-call-pending", event_type="open", event_time_ms=check_ms,
        contract_key=ContractKey.from_values(
            broker="富途", account="lx", underlying_symbol="FUTU",
            option_type="call", strike=96.0, expiration_ymd="2027-01-15",
        ),
        contracts=1, price=5.0, multiplier=100, currency="USD",
        source="test", lot_id="lot-us-call-pending",
        raw_payload={"side": "sell", "source_type": "broker_trade_event", "source_deal_id": "us-call-pending",
                     "external_event_key": "futu:us-call-pending", "execution_input": new_exec,
                     "execution_id": new_ek, "multiplier_source": "payload"},
    )])
    obs_new = make_obs(check_ms + 1000, 400)
    snap_new = read_trade_attribution_snapshot(repo, account="lx", market="us")
    view_new = ledger_attribution.build_trade_attribution_view(
        snap_new, config=config_dte14, account="lx", market="us", now_ms=check_ms + 1000, capacity_observation=obs_new,
    )
    pending_row = next(r for r in view_new["rows"] if r["execution_key"] == new_ek)
    assert pending_row["status"] == "pending"
    assert len(pending_row["candidates"]) == 4
    assert sum("wheel_branch_capacity_exceeded" in c["reason_codes"] for c in pending_row["candidates"]) == 3
