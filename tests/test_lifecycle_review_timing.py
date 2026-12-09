from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from domain.domain.lifecycle_timing import canonical_hash, derive_effective_lifecycle_timing
from src.application.trades.close_reason_evidence import build_lifecycle_timing_policy
from src.application.trades.inbox import get_settlement_attempt_state, upsert_settlement_attempt_state
from src.application.trades.lifecycle_reconciliation import lifecycle_case_read_model
from src.application.trades.lifecycle_runtime import reconcile_due_lifecycle_cases_for_source
from src.application.trades.settlement_observation import build_settlement_observation_collector
from tests import test_settlement_observation as fixtures


def _ms(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp() * 1000)


def _policy(market: str, expiration: str, days: list[dict[str, str]]) -> dict:
    zone = ZoneInfo("America/New_York" if market == "US" else "Asia/Hong_Kong")
    cutoff = int(datetime.fromisoformat(expiration).replace(hour=16, tzinfo=zone).timestamp() * 1000)
    return build_lifecycle_timing_policy(
        case_id="fixture", market=market, expiration_ymd=expiration,
        contract_metadata={
            "settlement_style": "physical", "underlying_security_type": "equity",
            "last_trade_cutoff_ms": cutoff,
            "last_trade_cutoff_source": "instrument_policy_registry",
        },
        trading_days=days, calendar_source="fixture", calendar_observed_at_ms=cutoff,
    )


def _effective(policy: dict, received: int) -> dict:
    return derive_effective_lifecycle_timing(
        policy=policy,
        option_close_evidence=[{"evidence_type": "option_zero_price_close", "received_at_ms": received}],
    )


def test_pdd_friday_review_is_saturday_without_advancing_final_expiration_gate() -> None:
    policy = _policy("US", "2026-11-06", [
        {"date": "2026-11-06", "type": "WHOLE"},
        {"date": "2026-11-09", "type": "WHOLE"},
    ])
    original = deepcopy(policy)
    received = _ms("2026-11-07T13:21:49+08:00")
    effective = _effective(policy, received)
    assert effective["last_trade_cutoff_ms"] == _ms("2026-11-07T05:00:00+08:00")
    assert effective["review_after_ms"] == _ms("2026-11-07T13:36:49+08:00")
    assert effective["settlement_deadline_ms"] == _ms("2026-11-10T00:30:00+08:00")
    assert effective["timing_policy_hash"] == canonical_hash(original)
    assert policy == original


@pytest.mark.parametrize(("market", "expiration", "next_day", "cutoff"), [
    ("US", "2026-11-27", "2026-11-30", "2026-11-27T13:00:00-05:00"),
    ("HK", "2026-12-24", "2026-12-28", "2026-12-24T12:00:00+08:00"),
])
def test_expiration_morning_session_corrects_new_and_immutable_legacy_cutoff(
    market: str, expiration: str, next_day: str, cutoff: str,
) -> None:
    policy = _policy(market, expiration, [
        {"date": expiration, "type": "MORNING"},
        {"date": next_day, "type": "WHOLE"},
    ])
    assert policy["last_trade_cutoff_ms"] == _ms(cutoff)
    legacy = deepcopy(policy)
    zone = ZoneInfo(policy["timezone"])
    legacy["last_trade_cutoff_ms"] = int(
        datetime.fromisoformat(expiration).replace(hour=16, tzinfo=zone).timestamp() * 1000
    )
    original = deepcopy(legacy)
    effective = _effective(legacy, _ms(cutoff) - 60 * 60_000)
    assert effective["last_trade_cutoff_ms"] == _ms(cutoff)
    assert effective["review_after_ms"] == _ms(cutoff) - 45 * 60_000
    assert effective["settlement_deadline_ms"] == legacy["settlement_deadline_ms"]
    assert legacy == original


def test_closed_expiration_day_is_a_metadata_conflict_not_silently_rolled() -> None:
    with pytest.raises(ValueError, match="expiration.*trading"):
        _policy("US", "2026-04-03", [
            {"date": "2026-04-03", "type": "REST"},
            {"date": "2026-04-06", "type": "WHOLE"},
        ])


def test_early_assignment_review_does_not_wait_for_expiration() -> None:
    policy = _policy("US", "2026-11-20", [
        {"date": "2026-11-20", "type": "WHOLE"},
        {"date": "2026-11-23", "type": "WHOLE"},
    ])
    received = _ms("2026-11-19T08:00:00+08:00")
    effective = _effective(policy, received)
    assert received < effective["review_after_ms"] < received + 2 * 60 * 60_000
    assert effective["settlement_deadline_ms"] == policy["settlement_deadline_ms"]


@pytest.mark.parametrize("offset_ms", [-300_001, -300_000, 550, 300_000, 300_001])
def test_polled_early_stock_uses_existing_pair_window(offset_ms: int) -> None:
    from src.application.trades.settlement_observation import _stock_settlement_candidate

    anchor = _ms("2026-11-19T00:02:00-05:00")
    candidate = _stock_settlement_candidate(
        fixtures._stock_settlement_deal("early", trade_time_ms=anchor + offset_ms),
        lifecycle_case={"symbol": "NVDA", "option_type": "put", "position_side": "short",
                        "strike": 100, "multiplier": 100, "observation_start_ms": anchor + 86400_000},
        account="lx", futu_account_id="1001", timezone=ZoneInfo("America/New_York"),
        settlement_deadline_ms=anchor + 2 * 86400_000, option_event_time_ms=anchor,
    )
    assert (candidate is not None) == (abs(offset_ms) <= 300_000)


def test_holiday_adjusted_contract_date_keeps_local_expiration_and_dst() -> None:
    policy = _policy("US", "2026-04-02", [
        {"date": "2026-04-02", "type": "WHOLE"},
        {"date": "2026-04-03", "type": "REST"},
        {"date": "2026-04-06", "type": "WHOLE"},
    ])
    effective = _effective(policy, _ms("2026-04-03T08:00:00+08:00"))
    assert effective["last_trade_cutoff_ms"] == _ms("2026-04-03T04:00:00+08:00")
    assert effective["review_after_ms"] == _ms("2026-04-03T08:15:00+08:00")
    assert effective["settlement_deadline_ms"] == _ms("2026-04-06T23:30:00+08:00")


def test_old_local_attempt_wakes_before_final_deadline_and_keeps_repolling(
    tmp_path: Path,
) -> None:
    repo, case, policy, anchor_ms = fixtures._repo_with_pending_case(tmp_path)
    case_id = case["case_id"]
    now = max(anchor_ms + 16 * 60_000, int(case["observation_start_ms"]))
    gateway = fixtures._Gateway()
    collector = build_settlement_observation_collector(
        repo=repo, gateway=gateway, futu_account_id="1001", now_ms_fn=lambda: now, source_id="lx",
    )
    inbox = tmp_path / "inbox.sqlite3"
    source = {
        "id": "lx", "account": "lx", "futu_account_ids": ["1001"],
        "inbox_path": inbox, "settlement_observation": {"enabled": True},
    }
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=now)
    from src.application.ledger.api import list_trade_lifecycle_due_candidates

    candidate = list_trade_lifecycle_due_candidates(repo, account="lx")[0]
    timing = candidate["timing_policy"]
    lifecycle_case = candidate["lifecycle_case"]
    # Exact old v2 fingerprint and Monday local wakeup, persisted before the upgrade.
    old_fingerprint = canonical_hash({
        "schema_version": "case_scope_fingerprint.v2",
        "case": {
            key: lifecycle_case.get(key)
            for key in ("case_id", "account", "status", "decision_type", "target_contracts_by_lot",
                        "observation_start_ms", "pending_until_ms")
        } | {"derived_reason_state": (lifecycle_case.get("derived_summary") or {}).get("reason_state")},
        "case_updated_at_ms": candidate.get("case_updated_at_ms"),
        "timing": {key: timing.get(key) for key in ("policy_schema", "settlement_deadline_ms", "calendar_hash")},
        "evidence_revision": int(candidate.get("evidence_revision") or 0),
    })
    upsert_settlement_attempt_state(inbox, state={
        "source_id": "lx", "account": "lx", "case_id": case_id,
        "case_scope_fingerprint": old_fingerprint, "classification": "local",
        "collector_contract_version": collector.contract.contract_version,
        "capability_fingerprint": collector.capability.capability_fingerprint,
        "next_attempt_at_ms": policy["settlement_deadline_ms"], "updated_at_ms": now - 1,
    })
    raw_policy = deepcopy(repo.get_trade_lifecycle_timing_policy(case_id))
    events = repo.list_trade_events()
    seals: list[dict] = []

    def run() -> dict:
        return reconcile_due_lifecycle_cases_for_source(
            repo, source=source, now_ms=now, apply_changes=True,
            settlement_collector=collector, settlement_control_now_ms_fn=lambda: now,
            seal_sink=seals.append,
        )

    result = run()
    assert result["provider_attempt_count"] == 1
    assert len(gateway.history_deal_queries) == 1
    assert lifecycle_case_read_model(repo, case_id=case_id, now_ms=now)["reason_state"] == "cause_pending"
    state = get_settlement_attempt_state(inbox, source_id="lx", account="lx", case_id=case_id)
    assert now < state["next_attempt_at_ms"] < policy["settlement_deadline_ms"]
    now = state["next_attempt_at_ms"]
    assert run()["provider_attempt_count"] == 1
    assert len(gateway.history_deal_queries) == 2
    assert repo.get_trade_lifecycle_timing_policy(case_id) == raw_policy
    assert repo.list_trade_events() == events


def test_late_stock_leg_remains_eligible_after_early_review(tmp_path: Path) -> None:
    repo, case, policy, anchor_ms = fixtures._repo_with_pending_case(tmp_path)
    now = max(anchor_ms + 16 * 60_000, int(case["observation_start_ms"]))
    early = fixtures._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case["case_id"], gateway=fixtures._Gateway(), now_ms=now,
    )
    assert not early["complete"]
    assert "settlement_deadline_not_reached" in early["incomplete_reason_codes"]
    stock = fixtures._stock_settlement_deal("late-stock", trade_time_ms=now + 60 * 60_000)
    gateway = fixtures._settlement_gateway(stock)
    late = fixtures._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case["case_id"], gateway=gateway,
        now_ms=policy["settlement_deadline_ms"],
    )
    assert len(late["stock_settlement_candidates"]) == 1


@pytest.mark.parametrize("after_deadline", [False, True])
def test_early_incomplete_retry_is_bounded_only_before_final_deadline(after_deadline: bool) -> None:
    from src.application.trades.settlement_attempts import (
        SettlementAttemptOutcome, settlement_attempt_updates_after_outcome,
    )

    deadline = _ms("2026-11-10T05:00:00+08:00")
    now = deadline + 1 if after_deadline else deadline - 1
    outcome = SettlementAttemptOutcome(
        kind="observed_incomplete", source_id="lx", account="lx", case_id="fixture",
        contract_version="fixture", capability_fingerprint="fixture",
    )
    updates = settlement_attempt_updates_after_outcome(
        current={}, outcome=outcome, now_ms=now, retry_deadline_ms=deadline,
        case_scope_fingerprint_value="fixture", provider_input_scope_fingerprint_value="fixture",
    )
    assert updates["next_attempt_at_ms"] == (now + 5 * 60_000 if after_deadline else deadline)


def test_legacy_persisted_policy_retains_frozen_close_deadline_in_effective_timing() -> None:
    policy = _policy("HK", "2026-10-02", [
        {"date": "2026-10-02", "type": "WHOLE"},
        {"date": "2026-10-05", "type": "WHOLE"},
    ])
    assert policy["settlement_deadline_ms"] == _ms("2026-10-05T11:30:00+08:00")
    legacy = deepcopy(policy)
    legacy["settlement_deadline_ms"] = _ms("2026-10-05T16:00:00+08:00")
    effective = _effective(legacy, _ms("2026-10-03T08:00:00+08:00"))
    assert effective["settlement_deadline_ms"] == _ms("2026-10-05T16:00:00+08:00")
    assert effective["timing_policy_hash"] == canonical_hash(legacy)


@pytest.mark.parametrize(
    ("stock_time_iso", "expected_reason"),
    [
        ("2026-08-24T14:00:00-04:00", "late_settlement_conflicts_with_expire_close"),
        ("2026-08-24T11:00:00-04:00", "late_settlement_conflicts_with_expire_close"),
        ("2026-08-26T14:00:00-04:00", "stock_settlement_outside_lifecycle_window"),
    ],
)
def test_late_stock_settlement_after_expire_close_triggers_passive_guardrail(
    tmp_path: Path, stock_time_iso: str, expected_reason: str,
) -> None:
    from src.application.trades.close_reason_reconciliation import reconcile_lifecycle_close_reason
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal
    from src.application.trades.normalizer import normalize_trade_deal
    from src.application.trades.receipt import build_trade_intake_receipt_message

    repo, case, policy, _anchor_ms = fixtures._repo_with_pending_case(tmp_path)
    case_id = str(case["case_id"])
    deadline_ms = int(policy["settlement_deadline_ms"])
    assert deadline_ms == _ms("2026-08-24T11:30:00-04:00")
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=deadline_ms)
    observation = fixtures._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case_id,
        gateway=fixtures._Gateway(), now_ms=deadline_ms,
    )
    resolved = reconcile_lifecycle_close_reason(
        repo, case_id=case_id, now_ms=deadline_ms,
        observation=observation, apply_changes=True,
    )
    assert resolved["decision"]["close_reason"] == "expiration_no_settlement"

    stock_time_ms = _ms(stock_time_iso)
    deal = normalize_trade_deal(
        {
            "deal_id": f"late-stock-{stock_time_ms}",
            "order_id": f"order-late-{stock_time_ms}",
            "futu_account_id": "1001",
            "environment": "REAL",
            "code": "US.NVDA",
            "trd_side": "BUY",
            "qty": 100,
            "price": 100.0,
            "trade_time_ms": stock_time_ms,
        },
        futu_account_mapping={"1001": "lx"},
        allow_opend_refresh=False,
    )
    resolution = resolve_lifecycle_trade_deal(
        deal, repo=repo, apply_changes=True,
    )
    assert resolution is not None
    assert resolution.handled is True
    assert resolution.status == "unresolved"
    assert resolution.reason == expected_reason
    assert resolution.diagnostics["retryable"] is False
    if expected_reason == "late_settlement_conflicts_with_expire_close":
        if stock_time_ms > deadline_ms:
            assert resolution.diagnostics["conflicting_case_id"] == case_id
            assert resolution.diagnostics["conflicting_expire_close_event_id"]
            assert resolution.diagnostics["late_assignment_after_expire_close"] is True
        receipt = build_trade_intake_receipt_message(
            deal={"account": "lx", "deal_id": "deal-late", "symbol": "NVDA", "side": "buy", "contracts": 100, "price": 100.0},
            result={"status": "unresolved", "action": "lifecycle", "reason": expected_reason},
            payload={"symbol": "NVDA", "side": "buy", "qty": 100, "price": 100.0},
        )
        assert "延迟正股交割成交" in receipt


@pytest.mark.parametrize("stock_time_iso", ["2026-08-24T11:00:00-04:00", "2026-08-24T14:00:00-04:00"])
def test_after_deadline_stock_settlement_persists_conflict_in_case_and_trusted_snapshot(
    tmp_path: Path, stock_time_iso: str,
) -> None:
    from src.application.ledger.api import build_lifecycle_read_models_from_decision_snapshot
    from src.application.ledger.current_decision_projection import read_lifecycle_case_decision_fact
    from src.application.ledger.decision_snapshot import decision_state_snapshot
    from src.application.trades.close_reason_reconciliation import reconcile_lifecycle_close_reason
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal
    from src.application.trades.normalizer import normalize_trade_deal

    repo, case, policy, _anchor_ms = fixtures._repo_with_pending_case(tmp_path)
    case_id = str(case["case_id"])
    deadline_ms = int(policy["settlement_deadline_ms"])
    assert deadline_ms == _ms("2026-08-24T11:30:00-04:00")
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=deadline_ms)
    observation = fixtures._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case_id,
        gateway=fixtures._Gateway(), now_ms=deadline_ms,
    )
    assert observation["complete"] is True
    resolved = reconcile_lifecycle_close_reason(
        repo, case_id=case_id, now_ms=deadline_ms,
        observation=observation, apply_changes=True,
    )
    assert resolved["decision"]["close_reason"] == "expiration_no_settlement"
    state_fields = ("lifecycle_state", "reason_state", "lifecycle_evidence_status")
    before = lifecycle_case_read_model(repo, case_id=case_id, now_ms=deadline_ms)
    assert tuple(before[field] for field in state_fields) == ("expired_unassigned", "resolved", "complete")
    events_before = deepcopy(repo.list_trade_events())
    allocations_before = deepcopy(repo.list_trade_lifecycle_allocations(case_id=case_id))
    expire_event = next(event for event in events_before if event["event_type"] == "expire_close")

    # Both sides of the negative-evidence gate remain inside the T+1 session.
    stock_time_ms = _ms(stock_time_iso)
    deal = normalize_trade_deal(
        {
            "deal_id": "late-stock-after-deadline",
            "order_id": "order-late-after-deadline",
            "futu_account_id": "1001",
            "environment": "REAL",
            "code": "US.NVDA",
            "trd_side": "BUY",
            "qty": 100,
            "price": 100.0,
            "trade_time_ms": stock_time_ms,
        },
        futu_account_mapping={"1001": "lx"},
        allow_opend_refresh=False,
    )
    resolution = resolve_lifecycle_trade_deal(deal, repo=repo, apply_changes=True)
    assert resolution is not None
    assert resolution.handled is True
    assert resolution.status == "unresolved"
    reason = "late_settlement_conflicts_with_expire_close"
    assert resolution.reason == reason
    assert resolution.diagnostics["retryable"] is False
    assert resolution.diagnostics["conflicting_case_id"] == case_id
    assert resolution.diagnostics["conflicting_expire_close_event_id"] == expire_event["event_id"]
    assert resolution.diagnostics["late_assignment_after_expire_close"] is True

    # Reopen the isolated ledger and use production readers, without rebuilding the shadow.
    repo = type(repo)(tmp_path / "ledger.sqlite3")
    assert repo.list_trade_events() == events_before
    assert repo.list_trade_lifecycle_allocations(case_id=case_id) == allocations_before
    persisted_case = repo.get_trade_lifecycle_case(case_id)
    assert persisted_case is not None
    live_model = lifecycle_case_read_model(repo, case_id=case_id, now_ms=stock_time_ms)
    snapshot = decision_state_snapshot(
        repo, account="lx", portfolio_scope_id="futu:lx",
        current_decision_now_ms=stock_time_ms,
    )
    assert snapshot["snapshot_status"] == "trusted"
    assert snapshot["current_decision_read"]["status"] == "trusted"
    frozen_model = build_lifecycle_read_models_from_decision_snapshot(snapshot, now_ms=stock_time_ms)["lot-1"]
    assert frozen_model["lifecycle_case_id"] == case_id
    assert frozen_model["lifecycle_generation_token"] == live_model["lifecycle_generation_token"]
    with repo._connect() as conn:
        decision_fact = read_lifecycle_case_decision_fact(repo, case_id=case_id, conn=conn)
    assert decision_fact is not None
    assert {
        "case_status": persisted_case["status"],
        "conflict_reason_persisted": reason in persisted_case["derived_summary"].get("lifecycle_reason_codes", []),
        "decision_status": decision_fact["status"],
        "decision_reason_state": decision_fact["decision"]["reason_state"],
        "live_state": tuple(live_model[field] for field in state_fields),
        "snapshot_state": tuple(frozen_model[field] for field in state_fields),
    } == {
        "case_status": "conflict",
        "conflict_reason_persisted": True,
        "decision_status": "conflict",
        "decision_reason_state": "conflict",
        "live_state": ("conflict", "conflict", "conflict"),
        "snapshot_state": ("conflict", "conflict", "conflict"),
    }

    for view in (snapshot["current_decision_read"]["lifecycle_by_lot"]["lot-1"],
                 snapshot["current_decision_read"]["lifecycle_by_case"][case_id]):
        assert tuple(view[field] for field in state_fields) == ("conflict", "conflict", "conflict")


def _expired_case_for_late_stock(tmp_path: Path):
    from src.application.trades.close_reason_reconciliation import reconcile_lifecycle_close_reason

    repo, case, policy, _ = fixtures._repo_with_pending_case(tmp_path)
    deadline = int(policy["settlement_deadline_ms"])
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=deadline)
    observation = fixtures._collect_broker_observation(
        repo, lifecycle_case=case, case_id=case["case_id"],
        gateway=fixtures._Gateway(), now_ms=deadline,
    )
    reconcile_lifecycle_close_reason(repo, case_id=case["case_id"], now_ms=deadline,
                                     observation=observation, apply_changes=True)
    return repo, repo.get_trade_lifecycle_case(case["case_id"]), observation


def _late_stock_deal(**overrides):
    from src.application.trades.normalizer import normalize_trade_deal

    return normalize_trade_deal({
        "deal_id": "late-stock", "order_id": "late-order", "futu_account_id": "1001",
        "environment": "REAL", "code": "US.NVDA", "trd_side": "BUY", "qty": 100,
        "price": 100.0, "trade_time_ms": _ms("2026-08-24T14:00:00-04:00"), **overrides,
    }, futu_account_mapping={"1001": "lx", "1002": "lx"}, allow_opend_refresh=False)


def test_late_stock_replay_accumulates_evidence_and_preserves_economics_and_receipt(tmp_path: Path):
    from src.application.trades import auto_intake
    from src.application.trades.resolver import resolve_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    case_id = case["case_id"]
    repo.upsert_trade_lifecycle_case({**case, "derived_summary": {
        **case["derived_summary"], "lifecycle_reason_codes": ["prior_conflict_reason"],
    }})
    events = deepcopy(repo.list_trade_events())
    allocations = deepcopy(repo.list_trade_lifecycle_allocations(case_id=case_id))
    callback = auto_intake._build_receipt_callback(
        base=tmp_path, cfg={}, receipt_config={"enabled": True}, repo=repo,
    )
    deal = _late_stock_deal()
    first = resolve_trade_deal(deal, repo=repo, state={}, apply_changes=True).to_dict()
    assert first["reason"] == "late_settlement_conflicts_with_expire_close"
    summary = deepcopy(repo.get_trade_lifecycle_case(case_id)["derived_summary"])
    notifications = deepcopy(repo.list_trade_lifecycle_notifications(case_id=case_id))
    evidence = deepcopy(repo.list_trade_lifecycle_evidence())
    replay = resolve_trade_deal(deal, repo=repo, state={}, apply_changes=True).to_dict()
    assert replay["diagnostics"]["ledger_result"]["business_state_changed"] is False
    assert repo.get_trade_lifecycle_case(case_id)["derived_summary"] == summary
    assert repo.list_trade_lifecycle_notifications(case_id=case_id) == notifications
    assert repo.list_trade_lifecycle_evidence() == evidence
    for result in (first, replay):
        receipt = callback({"apply_changes": True, "state": {}, "deal": deal,
                            "result": result, "effective_payload": deal.raw_payload})
        assert receipt["status"] == "outbox_managed"
        assert receipt["outbox_readback_confirmed"] is True
    second = resolve_trade_deal(_late_stock_deal(deal_id="late-second", order_id="second"),
                                repo=repo, state={}, apply_changes=True).to_dict()
    assert second["reason"] == first["reason"]
    summary = repo.get_trade_lifecycle_case(case_id)["derived_summary"]
    assert summary["lifecycle_reason_codes"] == ["late_settlement_conflicts_with_expire_close", "prior_conflict_reason"]
    assert len(summary["conflict_evidence_ids"]) == 2
    for evidence_id in summary["conflict_evidence_ids"]:
        assert repo.get_trade_lifecycle_evidence(evidence_id)["case_id"] is None
    outside = resolve_trade_deal(_late_stock_deal(deal_id="outside", trade_time_ms=_ms("2026-08-26T14:00:00-04:00")),
                                 repo=repo, state={}, apply_changes=True).to_dict()
    assert outside["reason"] == "stock_settlement_outside_lifecycle_window"
    assert outside["diagnostics"]["retryable"] is False
    assert repo.list_trade_events() == events
    assert repo.list_trade_lifecycle_allocations(case_id=case_id) == allocations


def test_late_stock_ambiguous_expired_cases_do_not_change_either_case(tmp_path: Path):
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    repo.upsert_trade_lifecycle_case({**case, "case_id": "second-expired", "case_key": "second-expired", "decision_type": "expire_close",
                                      "settlement_deadline_ms": _ms("2026-08-24T11:30:00-04:00")})
    before = deepcopy(repo.list_trade_lifecycle_cases())
    evidence_before = deepcopy(repo.list_trade_lifecycle_evidence())
    result = resolve_lifecycle_trade_deal(_late_stock_deal(), repo=repo, apply_changes=True)
    assert result.reason == "ambiguous_lifecycle_case_match"
    assert result.diagnostics["retryable"] is False
    assert repo.list_trade_lifecycle_cases() == before
    assert repo.list_trade_lifecycle_evidence() == evidence_before


@pytest.mark.parametrize("with_audit", [False, True])
@pytest.mark.parametrize("hour", [11, 14])
def test_late_polled_stock_rejects_foreign_case_before_attempt_or_generation_check(tmp_path: Path, with_audit: bool, hour: int):
    from types import SimpleNamespace
    from src.application.trades.lifecycle import _evidence_from_deal, reconcile_polled_stock_settlement_evidence

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    before = deepcopy(repo.list_trade_lifecycle_cases())
    evidence = _evidence_from_deal(_late_stock_deal(), evidence_type="stock_settlement_leg", case_id=None)
    evidence["trade_time_ms"] = _ms(f"2026-08-24T{hour}:00:00-04:00")
    evidence["observed_case_id"] = "unrelated-case"
    result = reconcile_polled_stock_settlement_evidence(
        repo, evidence=evidence, apply_changes=True, expected_lifecycle_generation_token="foreign-token",
        consume_unresolved_attempt=False,
        attempt_evidence={"evidence_id": "unpersisted"} if with_audit else None,
        attempt_audit=SimpleNamespace(case_id="unrelated-case") if with_audit else None,
    )
    assert result.reason == "polled_settlement_case_mismatch"
    assert result.diagnostics["retryable"] is False
    assert repo.list_trade_lifecycle_cases() == before
    assert repo.get_trade_lifecycle_evidence("unpersisted") is None


def test_late_polled_stock_does_not_consume_disallowed_attempt(tmp_path: Path):
    from types import SimpleNamespace
    from src.application.trades.lifecycle import _evidence_from_deal, reconcile_polled_stock_settlement_evidence

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    evidence = _evidence_from_deal(_late_stock_deal(), evidence_type="stock_settlement_leg", case_id=None)
    evidence["observed_case_id"] = case["case_id"]
    result = reconcile_polled_stock_settlement_evidence(
        repo, evidence=evidence, apply_changes=True, consume_unresolved_attempt=False,
        attempt_evidence={"evidence_id": "unpersisted"}, attempt_audit=SimpleNamespace(case_id=case["case_id"]),
    )
    assert result.reason == "late_settlement_conflicts_with_expire_close"
    assert "attempt_result" not in result.diagnostics
    assert repo.get_trade_lifecycle_evidence("unpersisted") is None
    assert repo.get_trade_lifecycle_evidence(evidence["evidence_id"]) is not None
    assert repo.get_trade_lifecycle_case(case["case_id"])["derived_summary"]["conflict_evidence_ids"] == [evidence["evidence_id"]]


@pytest.mark.parametrize("legacy", [True, False])
def test_late_stock_legacy_or_non_sqlite_repo_returns_nonretryable_conflict(tmp_path: Path, legacy: bool):
    from types import SimpleNamespace
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    if legacy:
        repo.upsert_trade_lifecycle_case({**case, "schema_version": "lifecycle_case.v1", "target_contracts_by_lot": {}, "contracts": 1})
        case = repo.get_trade_lifecycle_case(case["case_id"])
    else:
        repo = SimpleNamespace(list_trade_lifecycle_cases=repo.list_trade_lifecycle_cases,
                               list_trade_lifecycle_evidence=repo.list_trade_lifecycle_evidence,
                               list_trade_events=repo.list_trade_events,
                               list_position_lots=repo.list_position_lots,
                               get_trade_lifecycle_timing_policy=repo.get_trade_lifecycle_timing_policy)
    result = resolve_lifecycle_trade_deal(_late_stock_deal(), repo=repo, apply_changes=True)
    assert result.reason == "late_settlement_conflicts_with_expire_close"
    assert result.diagnostics["retryable"] is False
    assert repo.list_trade_lifecycle_cases()[0] == case


@pytest.mark.parametrize("overrides", [
    {"futu_account_id": "1002"}, {"price": 101}, {"qty": 50}, {"qty": 200}, {"trd_side": "SELL"},
])
def test_late_stock_contract_mismatch_does_not_mark_expired_case_conflict(tmp_path: Path, overrides: dict):
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    result = resolve_lifecycle_trade_deal(_late_stock_deal(**overrides), repo=repo, apply_changes=True)
    assert result is None or result.reason != "late_settlement_conflicts_with_expire_close"
    assert repo.get_trade_lifecycle_case(case["case_id"]) == case


def test_late_stock_assigned_or_superseded_case_does_not_trigger_expiry_conflict(tmp_path: Path):
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    for update in ({"decision_type": "assignment"}, {"superseded_by_case_id": "replacement"}):
        repo.upsert_trade_lifecycle_case({**case, **update})
        before = repo.get_trade_lifecycle_case(case["case_id"])
        result = resolve_lifecycle_trade_deal(_late_stock_deal(), repo=repo, apply_changes=True)
        assert result is None or result.reason != "late_settlement_conflicts_with_expire_close"
        assert repo.get_trade_lifecycle_case(case["case_id"]) == before


def test_late_stock_atomic_failure_does_not_leave_evidence_or_summary(tmp_path: Path, monkeypatch):
    from src.application.trades.lifecycle import _evidence_from_deal, resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    deal = _late_stock_deal()
    evidence = _evidence_from_deal(deal, evidence_type="stock_settlement_leg", case_id=None)
    before = deepcopy(repo.list_trade_lifecycle_notifications())

    def fail(**kwargs):
        raise RuntimeError("injected state update failure")

    monkeypatch.setattr(repo, "update_trade_lifecycle_case_derived_status", fail)
    with pytest.raises(RuntimeError, match="injected state update failure"):
        resolve_lifecycle_trade_deal(deal, repo=repo, apply_changes=True)
    assert repo.get_trade_lifecycle_evidence(evidence["evidence_id"]) is None
    assert repo.get_trade_lifecycle_case(case["case_id"]) == case
    assert repo.list_trade_lifecycle_notifications() == before


def test_late_stock_same_source_economic_drift_returns_nonretryable_conflict(tmp_path: Path):
    from src.application.trades.lifecycle import resolve_lifecycle_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    resolve_lifecycle_trade_deal(_late_stock_deal(), repo=repo, apply_changes=True)
    before = deepcopy(repo.get_trade_lifecycle_case(case["case_id"]))
    result = resolve_lifecycle_trade_deal(
        _late_stock_deal(trade_time_ms=_ms("2026-08-24T15:00:00-04:00")), repo=repo, apply_changes=True,
    )
    assert result.reason == "broker_evidence_economic_conflict"
    assert result.diagnostics["retryable"] is False
    assert repo.get_trade_lifecycle_case(case["case_id"]) == before


@pytest.mark.parametrize("polled", [False, True])
def test_active_case_with_expired_peer_keeps_stock_evidence_and_accepts_its_poll(tmp_path: Path, polled: bool):
    from src.application.trades.lifecycle import (
        _evidence_from_deal, reconcile_polled_stock_settlement_evidence, resolve_lifecycle_trade_deal,
    )

    from dataclasses import replace
    from domain.domain.ledger import TradeEvent
    from src.application.ledger.writer import persist_trade_event_object

    repo, expired, _ = _expired_case_for_late_stock(tmp_path)
    opening = TradeEvent.from_dict(next(row for row in repo.list_trade_events() if row["event_type"] == "open"))
    persist_trade_event_object(repo, replace(opening, event_id="reopen", lot_id="active-lot"))
    active = {**expired, "case_id": "active-case", "case_key": "active-case",
              "status": "waiting_settlement_evidence", "decision_type": None,
              "target_lot_ids": ["active-lot"], "target_contracts_by_lot": {"active-lot": 1},
              "derived_summary": {}}
    repo.upsert_trade_lifecycle_case(active)
    anchor = {**repo.get_trade_lifecycle_evidence("anchor-1"),
              "evidence_id": "active-anchor", "case_id": active["case_id"],
              "source_event_id": "futu:lx:1001:active-option-source", "target_contracts_by_lot": {"active-lot": 1}}
    repo.insert_trade_lifecycle_evidence_once(anchor)
    repo.insert_trade_lifecycle_source_consumption_once(fixtures.build_source_consumption_claim(
        source_key=anchor["source_event_id"], case_id=active["case_id"], owner_evidence_id=anchor["evidence_id"],
        source_role="option_anchor", economic_payload=anchor,
    ))
    policy = {**repo.get_trade_lifecycle_timing_policy(expired["case_id"]),
              "case_id": active["case_id"], "settlement_deadline_ms": _ms("2026-08-24T16:00:00-04:00")}
    repo.insert_trade_lifecycle_timing_policy_once(policy)
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=policy["settlement_deadline_ms"])
    expired_before = repo.get_trade_lifecycle_case(expired["case_id"])
    deal = _late_stock_deal()
    stock = _evidence_from_deal(deal, evidence_type="stock_settlement_leg", case_id=None)
    if polled:
        stock["observed_case_id"] = active["case_id"]
        result = reconcile_polled_stock_settlement_evidence(repo, evidence=stock, apply_changes=True)
    else:
        result = resolve_lifecycle_trade_deal(deal, repo=repo, apply_changes=True)
    assert result.status == "applied"
    assert result.action == "assignment"
    assert repo.get_trade_lifecycle_evidence(stock["evidence_id"]) is not None
    for row in repo.list_trade_lifecycle_evidence(case_id=active["case_id"]):
        for evidence_id in row.get("source_evidence_ids") or []:
            assert repo.get_trade_lifecycle_evidence(evidence_id) is not None
    assert repo.get_trade_lifecycle_case(expired["case_id"]) == expired_before


def test_before_deadline_polled_ambiguity_keeps_regular_diagnostics(tmp_path: Path):
    from src.application.trades.lifecycle import _evidence_from_deal, reconcile_polled_stock_settlement_evidence

    repo, active, policy, _ = fixtures._repo_with_pending_case(tmp_path)
    peer_id = "expired-peer"
    repo.upsert_trade_lifecycle_case({**active, "case_id": peer_id, "case_key": peer_id,
                                     "status": "ledger_written", "decision_type": "expire_close",
                                     "settlement_deadline_ms": policy["settlement_deadline_ms"]})
    anchor = deepcopy(repo.get_trade_lifecycle_evidence("anchor-1"))
    repo.insert_trade_lifecycle_evidence_once({**anchor, "evidence_id": "peer-anchor", "case_id": peer_id,
                                              "source_event_id": "peer-source"})
    before = deepcopy(repo.list_trade_lifecycle_cases())
    stock = _evidence_from_deal(_late_stock_deal(trade_time_ms=_ms("2026-08-24T11:00:00-04:00")),
                              evidence_type="stock_settlement_leg", case_id=None)
    stock["observed_case_id"] = active["case_id"]
    result = reconcile_polled_stock_settlement_evidence(
        repo, evidence=stock, apply_changes=True, consume_unresolved_attempt=False,
    )
    assert result.reason == "ambiguous_lifecycle_case_match"
    assert result.diagnostics["retryable"] is False
    assert result.operations[0].action == "lifecycle_case_match_conflict"
    assert len(result.diagnostics["matching_case_ids"]) == 2
    assert repo.list_trade_lifecycle_cases() == before


def test_existing_conflict_outbox_is_returned_for_late_stock_and_replay(tmp_path: Path):
    from src.application.ledger.api import advance_lifecycle_case_state
    from src.application.trades import auto_intake
    from src.application.trades.resolver import resolve_trade_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    seeded = advance_lifecycle_case_state(
        repo, case_id=case["case_id"], status="conflict", public_transition="conflict",
        derived_summary={"reason_state": "conflict", "lifecycle_reason_codes": ["existing_conflict"]},
    )
    persisted = repo.get_trade_lifecycle_notification_by_transition(
        transition_key=f"lifecycle:{case['case_id']}:conflict", delivery_revision=0,
    )
    assert persisted["outbox_id"] == seeded["notification_outbox_id"]
    callback = auto_intake._build_receipt_callback(base=tmp_path, cfg={}, receipt_config={"enabled": True}, repo=repo)
    deal = _late_stock_deal()
    for _ in range(2):
        result = resolve_trade_deal(deal, repo=repo, state={}, apply_changes=True).to_dict()
        assert result["diagnostics"]["ledger_result"]["notification_outbox_id"] == persisted["outbox_id"]
        receipt = callback({"apply_changes": True, "state": {}, "deal": deal,
                            "result": result, "effective_payload": deal.raw_payload})
        assert receipt["status"] == "outbox_managed"
        assert receipt["outbox_readback_confirmed"] is True
        assert receipt["outbox_id"] == persisted["outbox_id"]
    assert repo.get_trade_lifecycle_notification_by_transition(
        transition_key=f"lifecycle:{case['case_id']}:conflict", delivery_revision=0,
    ) == persisted


def test_conflict_issue_with_prior_reasons_accepts_semantic_duplicate(tmp_path: Path):
    from src.application.ledger.api import record_lifecycle_evidence_issue
    from src.application.ledger.decision_snapshot import decision_state_snapshot

    repo, case, policy, _ = fixtures._repo_with_pending_case(tmp_path)
    case_id = case["case_id"]
    repo.upsert_trade_lifecycle_case({**case, "derived_summary": {
        **(case.get("derived_summary") or {}), "lifecycle_reason_codes": ["prior_reason"],
    }})
    now = policy["settlement_deadline_ms"] + 1
    fixtures._bootstrap_current_decision_shadow(repo, now_ms=now)
    observation = fixtures._collect_broker_observation(
        repo, lifecycle_case=repo.get_trade_lifecycle_case(case_id), case_id=case_id,
        gateway=fixtures._IncompleteGateway(), now_ms=now,
    )

    def write(obs):
        return record_lifecycle_evidence_issue(
            repo, case_id=case_id, evidence=fixtures._settlement_issue_evidence(obs),
            status="conflict", reason_codes=["new_reason"],
            expected_lifecycle_generation_token=obs["expected_lifecycle_generation_token"],
        )

    first = write(observation)
    assert first["reason_codes"] == ["new_reason", "prior_reason"]
    outbox = repo.get_trade_lifecycle_notification_by_transition(
        transition_key=f"lifecycle:{case_id}:conflict", delivery_revision=0,
    )
    assert outbox["payload"]["reason_codes"] == first["reason_codes"]
    before = deepcopy(repo.get_trade_lifecycle_case(case_id))
    notifications = deepcopy(repo.list_trade_lifecycle_notifications(case_id=case_id))
    duplicate_observation = fixtures._rebase_observation(
        repo, case_id=case_id, observation=observation, previous_evidence_id=observation["observation_id"],
    )
    duplicate = write(duplicate_observation)
    assert duplicate["admission_status"] == "duplicate_semantic"
    assert duplicate["business_state_changed"] is False
    assert duplicate["reason_codes"] == first["reason_codes"]
    assert repo.get_trade_lifecycle_case(case_id) == before
    assert repo.list_trade_lifecycle_notifications(case_id=case_id) == notifications
    snapshot = decision_state_snapshot(repo, account="lx", portfolio_scope_id="futu:lx", current_decision_now_ms=now)
    for view in (snapshot["current_decision_read"]["lifecycle_by_lot"]["lot-1"],
                 snapshot["current_decision_read"]["lifecycle_by_case"][case_id]):
        assert tuple(view[field] for field in ("lifecycle_state", "reason_state", "lifecycle_evidence_status")) == (
            "conflict", "conflict", "conflict",
        )


def test_audited_polled_legacy_case_requires_semantic_authority(tmp_path: Path):
    from types import SimpleNamespace
    from src.application.ledger.api import LegacySettlementSemanticUnavailable
    from src.application.trades.lifecycle import _evidence_from_deal, reconcile_polled_stock_settlement_evidence

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    repo.upsert_trade_lifecycle_case({**case, "schema_version": "lifecycle_case.v1",
                                     "target_contracts_by_lot": {}, "contracts": 1})
    before = deepcopy(repo.list_trade_lifecycle_cases())
    stock = _evidence_from_deal(_late_stock_deal(), evidence_type="stock_settlement_leg", case_id=None)
    stock["observed_case_id"] = case["case_id"]
    with pytest.raises(LegacySettlementSemanticUnavailable, match="legacy_semantic_unavailable"):
        reconcile_polled_stock_settlement_evidence(
            repo, evidence=stock, apply_changes=True, consume_unresolved_attempt=True,
            attempt_evidence={"evidence_id": "unpersisted"}, attempt_audit=SimpleNamespace(case_id=case["case_id"]),
        )
    assert repo.list_trade_lifecycle_cases() == before
    assert repo.get_trade_lifecycle_evidence("unpersisted") is None


def test_conflict_writer_validates_evidence_identity_before_indexing(tmp_path: Path):
    from src.application.ledger.api import advance_lifecycle_case_state

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    with pytest.raises(ValueError, match="direct stock settlement evidence is invalid"):
        advance_lifecycle_case_state(
            repo, case_id=case["case_id"], status="conflict", derived_summary={}, public_transition="conflict",
            conflict_evidence={"evidence_type": "stock_settlement_leg", "source_event_id": "invalid"},
        )
    assert repo.get_trade_lifecycle_case(case["case_id"]) == case


def test_evidence_issue_returns_existing_persisted_outbox_and_effective_reasons(tmp_path: Path):
    from src.application.ledger.api import record_lifecycle_evidence_issue
    from src.application.trades.lifecycle import _evidence_from_deal

    repo, case, _ = _expired_case_for_late_stock(tmp_path)
    first = record_lifecycle_evidence_issue(
        repo, case_id=case["case_id"], status="conflict", reason_codes=["prior_reason"],
        evidence=_evidence_from_deal(_late_stock_deal(), evidence_type="stock_settlement_leg", case_id=None),
    )
    second = record_lifecycle_evidence_issue(
        repo, case_id=case["case_id"], status="conflict", reason_codes=["new_reason"],
        evidence=_evidence_from_deal(_late_stock_deal(deal_id="second"), evidence_type="stock_settlement_leg", case_id=None),
    )
    assert second["notification_outbox_created"] is False
    assert second["notification_outbox_id"] == first["notification_outbox_id"]
    assert second["reason_codes"] == ["new_reason", "prior_reason"]
    persisted = repo.get_trade_lifecycle_notification_by_transition(
        transition_key=f"lifecycle:{case['case_id']}:conflict", delivery_revision=0,
    )
    assert second["notification_outbox_id"] == persisted["outbox_id"]
