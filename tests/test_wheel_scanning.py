from __future__ import annotations

from cash_evidence_helpers import cash_portfolio

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from conftest import phase2_opening_row
from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.daily_decision_brief_service import _load_wheel_snapshot_family
from src.application.wheel import (
    build_shared_coverage_facts,
    finalize_wheel_capacity,
    run_wheel_call_scan,
)
from src.application.wheel.capacity import (
    build_shared_cash_capacity_fact,
    finalize_wheel_put_capacity,
    revalidate_selected_wheel_put_candidate,
    revalidate_selected_wheel_put_candidate_from_rows,
)
from src.application.wheel.config import resolve_wheel_config
from src.application.wheel.scanning import run_wheel_put_scan
from src.application.wheel.candidate_snapshot import (
    WheelCandidateSnapshotError,
    load_wheel_candidate_snapshot,
    seal_wheel_candidate_snapshot,
)
from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates


AS_OF = datetime(2026, 4, 1, 15, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("direction", ["call", "put"])
def test_normal_skip_cannot_hide_missing_coverage_sibling(tmp_path, reverse, direction):
    from copy import deepcopy
    model = _read_model() if direction == "call" else _eligibility_model("put")
    key = "batches" if direction == "call" else "wheel_branches"
    id_key = "stock_lot_id" if direction == "call" else "wheel_branch_id"
    model[key].append({**deepcopy(model[key][0]), id_key: "stock-2"})
    scopes = [
        {id_key: "stock-1", "symbol": "NVDA", "status": "not_applicable", "reason_code": "wheel_disabled"},
        {id_key: "stock-2", "symbol": "NVDA", "status": "not_applicable", "reason_code": "coverage_quantity_unavailable"},
    ]
    if reverse:
        model[key].reverse()
        scopes.reverse()
    kwargs = dict(account="lx", wheel_read_model=model,
                  wheel_scan={"raw_candidates": {}, "capacity_claims": [], "scope_results": scopes})
    if direction == "call":
        captured = finalize_wheel_capacity(**kwargs, opening_call_candidates=[], coverage_facts=[])
    else:
        captured = finalize_wheel_put_capacity(**kwargs, opening_put_candidates=[],
            cash_capacity_fact=cash_portfolio({"account": "lx", "status": "available",
                "cash_by_currency": {"USD": 100_000}, "wheel_intent_reservations": [],
                "capacity_identity_hash": "c" * 64}), exchange_rate_converter=_converter())
    assert captured["scope_results"][0]["reason_code"] == "coverage_quantity_unavailable"
    from src.application.wheel.candidate_snapshot import _opening_status, WHEEL_STATUS_POLICY
    completed = {"symbol": "AMD", "direction": direction, "status": "completed", "candidate_count": 0}
    assert _opening_status([*captured["scope_results"], completed], captured["batches"],
                           status_policy_version=WHEEL_STATUS_POLICY) == "partial_data"


@pytest.mark.parametrize("reason,expected", [
    ("wheel_capacity_fully_committed_or_reserved", "no_candidate"),
    ("wheel_pending_decision", "no_candidate"),
    ("wheel_config_mismatch", "partial_data"),
    ("coverage_quantity_unavailable", "partial_data"),
    ("unknown", "partial_data"),
])
def test_completed_call_with_skipped_sibling_reports_real_data_state(reason, expected):
    from copy import deepcopy
    model = _read_model()
    model["batches"].append({**deepcopy(model["batches"][0]), "stock_lot_id": "stock-2"})
    scan = {"raw_candidates": {}, "capacity_claims": [], "scope_results": [
        {"stock_lot_id": "stock-1", "symbol": "NVDA", "status": "completed", "reason_code": "no_candidate"},
        {"stock_lot_id": "stock-2", "symbol": "NVDA", "status": "not_applicable", "reason_code": reason},
    ]}
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
                                      opening_call_candidates=[], coverage_facts=[])
    assert captured["scope_results"][0]["reason_code"] == expected


@pytest.mark.parametrize("reason,expected", [
    ("wheel_capacity_fully_committed_or_reserved", "no_candidate"),
    ("wheel_pending_decision", "no_candidate"),
    ("wheel_config_mismatch", "partial_data"),
])
def test_completed_put_with_skipped_sibling_reports_real_data_state(reason, expected):
    from copy import deepcopy
    model = _eligibility_model("put")
    model["wheel_branches"].append({**deepcopy(model["wheel_branches"][0]), "wheel_branch_id": "stock-2"})
    scan = {"raw_candidates": {}, "capacity_claims": [], "scope_results": [
        {"wheel_branch_id": "stock-1", "symbol": "NVDA", "status": "completed", "reason_code": "no_candidate"},
        {"wheel_branch_id": "stock-2", "symbol": "NVDA", "status": "not_applicable", "reason_code": reason},
    ]}
    captured = finalize_wheel_put_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_put_candidates=[], cash_capacity_fact=cash_portfolio({
            "account": "lx", "status": "available", "cash_by_currency": {"USD": 100_000},
            "wheel_intent_reservations": [], "capacity_identity_hash": "c" * 64}),
        exchange_rate_converter=_converter())
    assert captured["scope_results"][0]["reason_code"] == expected


@pytest.mark.parametrize("shares,branches,expected", [(300, 1, 0), (200, 1, 0), (300, 2, 0), (400, 3, 0)])
@pytest.mark.parametrize("branch_multiplier", [100, 500])
def test_unresolved_call_blocks_batch_cost_recommendation_despite_account_capacity(shares, branches, expected, branch_multiplier):
    from copy import deepcopy
    from domain.domain.wheel import project_wheel_coverage

    model = _read_model()
    branch = model["batches"][0]
    branch.update(phase="linkage_unresolved", multiplier=branch_multiplier, unresolved_call_lot_ids=["old-1", "old-2"])
    branch["coverage"] = project_wheel_coverage(branch)
    for index in range(1, branches):
        model["batches"].append({**deepcopy(branch), "stock_lot_id": f"stock-{index + 1}"})
        model["assigned_stock_projection"]["_all_assigned_stock_lots"].append({
            **deepcopy(model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]),
            "stock_lot_id": f"stock-{index + 1}",
        })
    before = deepcopy(model)
    facts = build_shared_coverage_facts(
        account="lx", wheel_read_model=model,
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"NVDA": {"shares": shares, "can_sell_qty": shares}}}),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available",
                        "locked_shares_by_symbol": {"NVDA": 300 if shares == 400 else 200}},
    )
    scan = _scan_call_rows(model, [phase2_opening_row(_call_row())], coverage_facts=facts)
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_call_candidates=[], coverage_facts=facts)
    assert sum(row["granted_contracts"] for row in captured["batches"]) == expected
    assert sum(row["final_candidate"] is not None for row in captured["batches"]) == expected
    assert all(row["reason_code"] == "linkage_unresolved" for row in captured["batches"])
    assert not scan["capacity_claims"]
    assert model == before


def test_finalization_rechecks_unresolved_ownership_and_preserves_ordinary_cc_capacity():
    model = _read_model()
    facts = build_shared_coverage_facts(account="lx", wheel_read_model=model,
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"NVDA": {"shares": 400, "can_sell_qty": 400}}}),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available",
                        "locked_shares_by_symbol": {"NVDA": 300}})
    scan = _scan_call_rows(model, [phase2_opening_row(_call_row())], coverage_facts=facts)
    assert scan["capacity_claims"]
    assert scan["raw_candidates"]["stock-1"]
    model["batches"][0]["phase"] = "linkage_unresolved"
    for ordinary in ([], [{"symbol": "NVDA", "multiplier": 100, "max_new_contracts": 1}]):
        result = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
            opening_call_candidates=ordinary, coverage_facts=facts)
        assert result["batches"][0]["final_candidate"] is None
        assert result["batches"][0]["granted_contracts"] == 0
        assert result["batches"][0]["reason_code"] == "linkage_unresolved"
        assert all(row["strategy_family"] != "wheel" for row in result["allocations"])
        if ordinary:
            assert result["allocations"][0]["granted_contracts"] == 1
    model["batches"][0]["phase"] = "ready"
    restored = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_call_candidates=[], coverage_facts=facts)
    assert restored["batches"][0]["final_candidate"] is not None


@pytest.mark.parametrize("kind", ["missing", "stale", "other_account", "reserved", "settlement"])
def test_ready_call_does_not_turn_unknown_or_occupied_capacity_into_executable_candidate(kind, tmp_path):
    model = _read_model()
    if kind == "reserved":
        model["batches"].append({"account": "lx", "symbol": "NVDA", "stock_lot_id": "reserved",
            "lifecycle_status": "active", "active_intent_reserved_shares": 100})
    account = "sy" if kind == "other_account" else "lx"
    facts = build_shared_coverage_facts(account=account, wheel_read_model=model,
        portfolio_context=cash_portfolio({"source_observed_at": AS_OF.isoformat(),
            "stocks_by_symbol": {"NVDA": {"shares": 300, "can_sell_qty": 300}}}, account=account,
            evaluated_at=AS_OF + timedelta(seconds=301 if kind == "stale" else 0)),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available",
            "locked_shares_by_symbol": {"NVDA": 200},
            "locked_shares_unavailable_by_symbol": {"NVDA": "option_close_settlement_pending"} if kind == "settlement" else {}},
    ) if kind != "missing" else []
    scan = _scan_call_rows(model, [phase2_opening_row(_call_row())], coverage_facts=facts)
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_call_candidates=[], coverage_facts=facts)
    assert not any(row["final_candidate"] for row in captured["batches"])
    if kind == "settlement":
        batch = captured["batches"][0]
        assert batch["granted_contracts"] == 0
        assert batch["reason_code"] == "option_close_settlement_pending"
        assert batch["raw_candidates"][0]["settlement_status"] == "pending_confirmation"
        assert batch["raw_candidates"][0]["capacity_status"] == "unverified"
        assert captured["scope_results"][0]["status"] == "completed"
        snapshot = seal_wheel_candidate_snapshot(base=tmp_path, run_id="observe", account="lx", market="us",
            account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64, dependencies=_seal_dependencies(),
            scope_results=captured["scope_results"], batches=captured["batches"],
            run_mode={"scan_mode": "standard", "executable": True})
        views, candidates, _ = _load_wheel_snapshot_family(run_id="observe", account="lx", market="US",
            source_artifacts=[], data_gaps=[], snapshot=snapshot)
        assert not candidates
        assert views[0]["observation_candidate"]["settlement_status"] == "pending_confirmation"
    elif kind != "reserved":
        assert scan["raw_candidates"]["stock-1"][0]["capacity_status"] == "unverified"
        assert captured["batches"][0]["reason_code"] == "share_capacity_fact_unavailable"
        from src.application.daily_decision_brief_renderer import _wheel_reason_text
        assert _wheel_reason_text(captured["batches"][0]["reason_code"]) == "账户净覆盖额度未核实，仅供观察"
        assert captured["batches"][0]["candidate_status"] == "unavailable"
        assert captured["scope_results"][0]["status"] == "unavailable"
        snapshot = seal_wheel_candidate_snapshot(base=tmp_path, run_id="observe", account="lx", market="us",
            account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64, dependencies=_seal_dependencies(),
            scope_results=captured["scope_results"], batches=captured["batches"],
            run_mode={"scan_mode": "standard", "executable": True})
        assert snapshot["opening_status"] == "data_unavailable"
        gaps = []
        views, candidates, _ = _load_wheel_snapshot_family(run_id="observe", account="lx", market="US",
            source_artifacts=[], data_gaps=gaps, snapshot=snapshot)
        assert not candidates
        assert any(gap["reason"] == "share_capacity_fact_unavailable" for gap in gaps)
        from src.application.daily_decision_brief_renderer import _wheel_gap_reminders
        assert any("账户净覆盖额度未核实" in text for text in _wheel_gap_reminders({"wheel_batches": views}))


@pytest.mark.parametrize("state", ["oversubscribed", "own_call", "own_intent"])
def test_call_finalization_preserves_risk_and_intent_readiness(state):
    model = _read_model()
    branch = model["batches"][0]
    branch.update(shares_remaining=300)
    if state == "own_call":
        branch.update(active_call_lot_ids=["linked"], active_option_committed_shares=100)
    if state == "own_intent":
        branch.update(active_intent_ids=["pending"], active_intent_reserved_shares=100)
    shares = 100 if state == "oversubscribed" else 300
    facts = build_shared_coverage_facts(account="lx", wheel_read_model=model,
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"NVDA": {"shares": shares, "can_sell_qty": shares}}}),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available",
            "locked_shares_by_symbol": {"NVDA": 200 if state != "own_intent" else 100}})
    scan = _scan_call_rows(model, [phase2_opening_row(_call_row())], coverage_facts=facts)
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
        opening_call_candidates=[{"symbol": "NVDA", "multiplier": 100, "max_new_contracts": 1}], coverage_facts=facts)
    batch = captured["batches"][0]
    assert batch["final_candidate"] is None
    assert batch["reason_code"] == {"oversubscribed": "share_capacity_oversubscribed",
        "own_call": "wheel_call_open", "own_intent": "wheel_call_pending"}[state]
    if state != "oversubscribed":
        assert scan["raw_candidates"]["stock-1"]
        assert batch["granted_contracts"] == 0
        assert next(row for row in captured["allocations"] if row["claim_id"] == "covered_call:NVDA")["granted_contracts"] == 1


def _read_model() -> dict:
    return {
        "account": "lx",
        "batches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": "stock-1",
                "lifecycle_status": "active",
                "integrity_status": "trusted",
                "phase": "ready",
                "monitoring_gate": "enabled",
                "shares_remaining": 100,
                "multiplier": 100,
                "batch_generation_hash": "a" * 64,
                "projection_hash": "b" * 64,
            }
        ],
        "assigned_stock_projection": {
            "_all_assigned_stock_lots": [
                {
                    "stock_lot_id": "stock-1",
                    "account": "lx",
                    "broker": "富途",
                    "symbol": "NVDA",
                    "currency": "USD",
                    "assigned_at_ms": 1_000,
                    "assignment_price": 100,
                    "remaining_stock_cost_basis": 10_010,
                    "option_premium_attribution": 250,
                    "covered_call_realized_pnl": 100,
                    "assigned_stock_realized_pnl": 0,
                    "fee_evidence": [
                        {"component": "put_open_option_fee", "basis": "actual", "amount": 10},
                        {"component": "put_assignment_stock_fee", "basis": "estimated", "amount": 10},
                        {"component": "covered_call_open_option_fee", "basis": "actual", "amount": 5},
                    ],
                }
            ]
        },
    }


def _policy() -> dict:
    return {
        "enabled_for_new_lifecycle": True,
        "min_dte": 30,
        "max_dte": 45,
        "min_abs_delta": 0.25,
        "max_abs_delta": 0.35,
        "min_open_interest": 0,
        "min_volume": 0,
        "min_annualized_net_premium_return": 0.10,
        "min_net_premium_cny": 50,
        "max_spread_ratio": 0.40,
        "min_iv_rv_ratio": 1.10,
        "min_iv_minus_rv": 0.05,
    }


def _converter() -> CurrencyConverter:
    return CurrencyConverter(ExchangeRates(usd_per_cny=0.14, cny_per_hkd=0.92))


def _seal_dependencies() -> list[dict]:
    return [
        {"kind": kind, "relpath": None, "sha256": "d" * 64}
        for kind in ("required_data", "portfolio", "ledger", "fx", "earnings_rv")
    ]


def _call_row(**overrides: object) -> dict:
    return {
        "symbol": "NVDA",
        "option_type": "call",
        "expiration": "2026-05-06",
        "dte": 35,
        "contract_symbol": "NVDA-CALL-110",
        "multiplier": 100,
        "currency": "USD",
        "strike": 110,
        "spot": 100,
        "bid": 2.0,
        "ask": 2.2,
        "last_price": 2.1,
        "mid": 2.1,
        "open_interest": 500,
        "volume": 50,
        "implied_volatility": 0.30,
        "term_matched_rv": 0.20,
        "delta": 0.35,
        **overrides,
    }


def _eligibility_model(direction: str, **overrides: object) -> dict:
    model = _read_model()
    branch = model["batches"][0]
    branch.update(
        direction=direction, wheel_branch_id="stock-1", remaining_contracts=1,
        principal_anchor=10_010, realized_put_net_pnl_in_current_stage=0, currency="USD",
    )
    branch.update(overrides)
    model["wheel_branches"] = [branch]
    return model


def _scan_call_rows(model, rows, *, coverage_facts=(), decision_time=AS_OF):
    return run_wheel_call_scan(
        model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}},
        {fact["symbol"]: fact for fact in coverage_facts},
        {"exchange_rate_converter": _converter()},
        decision_time_ms=int(decision_time.timestamp() * 1000),
    )


def _scan_eligibility_model(model: dict, direction: str) -> dict:
    row = phase2_opening_row({
        **_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110,
        "delta": -0.3 if direction == "put" else 0.3,
    })
    args = (model, _policy(), {"frames": {"NVDA": pd.DataFrame([row])}})
    fees = {"exchange_rate_converter": _converter()}
    decision_time_ms = int(AS_OF.timestamp() * 1000)
    if direction == "put":
        return run_wheel_put_scan(*args, fees, decision_time_ms=decision_time_ms)
    return run_wheel_call_scan(*args, {}, fees, decision_time_ms=decision_time_ms)


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("phase", ["ready", "data_unavailable", "option_open", "intent_pending"])
@pytest.mark.parametrize("reasons", [
    ["multiplier_unproven"],
    ["assignment_cash_facts_unavailable"],
    ["multiplier_unproven", "assignment_cash_facts_unavailable"],
])
def test_canonical_branch_reasons_block_scan_before_candidate_calculation(
    direction, phase, reasons, monkeypatch,
):
    from src.application.wheel import scanning

    model = _eligibility_model(direction, phase=phase, reason_codes=reasons)
    calls = []
    original = scanning._scan_symbols

    def record_symbols(**kwargs):
        calls.append(kwargs["symbols"])
        return original(**kwargs)

    monkeypatch.setattr(scanning, "_scan_symbols", record_symbols)
    result = _scan_eligibility_model(model, direction)

    assert calls == [[]]
    assert result["capacity_claims"] == []
    assert not result["raw_candidates"].get("stock-1")
    scope = result["scope_results"][0]
    assert (scope["status"], scope["reason_code"], scope["candidate_count"]) == (
        "unavailable", sorted(reasons)[0], 0,
    )
    assert scope["wheel_branch_id"] == "stock-1"
    assert scope["account"] == "lx" and scope["direction"] == direction
    assert scope["batch_generation_hash"] == "a" * 64
    assert model["wheel_branches"][0]["reason_codes"] == reasons


@pytest.mark.parametrize("coverage", [None, {"status": "success", "reason_code": None}])
@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_complete_or_legacy_frozen_coverage_keeps_clean_status(direction, coverage):
    from src.application.required_data_snapshot import FrozenRequiredDataBatch
    from src.application.wheel.scanning import _frames_from_snapshot

    row = phase2_opening_row({
        **_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110,
        "delta": -0.3 if direction == "put" else 0.3,
    })
    entry = {"required_data_coverage": coverage} if coverage is not None else {}
    raw = pd.DataFrame([row]).to_csv(index=False).encode()
    snapshot = FrozenRequiredDataBatch(
        manifest={}, manifest_bytes=b"{}", entries={"NVDA": (entry, raw)},
        unavailable={}, require_fresh=False,
    )
    frames, unavailable = _frames_from_snapshot(snapshot, ["NVDA"])
    assert not unavailable
    assert len(frames["NVDA"]) == 1
    assert "required_data_coverage" not in frames["NVDA"].attrs
    args = (_eligibility_model(direction), _policy(), snapshot)
    fees = {"exchange_rate_converter": _converter()}
    now_ms = int(AS_OF.timestamp() * 1000)
    scan = (run_wheel_put_scan(*args, fees, decision_time_ms=now_ms) if direction == "put"
            else run_wheel_call_scan(*args, {}, fees, decision_time_ms=now_ms))
    scope = scan["scope_results"][0]
    assert scope["status"] == "completed" and scope["reason_code"] == "candidates_found"
    assert "required_data_coverage" not in scope


@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_direct_consumer_rejects_exact_only_directory_failure(direction):
    from src.application.required_data_snapshot import FrozenRequiredDataBatch

    row = phase2_opening_row({
        **_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110,
        "delta": -0.3 if direction == "put" else 0.3,
    })
    evidence = {}
    snapshot = FrozenRequiredDataBatch(
        manifest={}, manifest_bytes=b"{}", entries={
            "NVDA": (evidence, pd.DataFrame([row]).to_csv(index=False).encode("utf-8")),
        }, unavailable={}, require_fresh=False,
    )
    def scan():
        args = (_eligibility_model(direction), _policy(), snapshot)
        fees = {"exchange_rate_converter": _converter()}
        now_ms = int(AS_OF.timestamp() * 1000)
        return (run_wheel_put_scan(*args, fees, decision_time_ms=now_ms) if direction == "put"
                else run_wheel_call_scan(*args, {}, fees, decision_time_ms=now_ms))
    baseline = scan()
    assert baseline["scope_results"][0]["reason_code"] == "candidates_found"
    assert baseline["raw_candidates"]["stock-1"]
    evidence["expected_fetch_contract"] = {"fetch_plan": {
        "side_plans": [{"source_fields": ["close_advice.position_requirements"]}],
        "failed_planning_scopes": [{"outcome": "provider_error", "error": "TimeoutError: directory timed out"}],
    }}
    result = scan()
    assert not result["raw_candidates"].get("stock-1")
    assert result["scope_results"][0]["status"] == "unavailable"
    assert result["scope_results"][0]["reason_code"] == "provider_error"


@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_frozen_partial_expirations_filter_rows_and_retain_gap(direction):
    from src.application.required_data_snapshot import FrozenRequiredDataBatch
    from src.application.wheel.scanning import _frames_from_snapshot

    row = phase2_opening_row({
        **_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110,
        "delta": -0.3 if direction == "put" else 0.3,
    })
    covered = row["expiration"]
    rejected = (datetime.fromisoformat(covered) + timedelta(days=7)).date().isoformat()
    coverage = {
        "status": "partial", "reason_code": "required_data_partial_coverage",
        "covered_expirations": [covered], "incomplete_expirations": [rejected],
        "per_expiration": [
            {"expiration": covered, "status": "covered", "missing_requirements": []},
            {"expiration": rejected, "status": "incomplete", "missing_requirements": [
                {"request_index": 0, "option_type": direction, "missing": ["upper_bound"]}
            ]},
        ],
    }
    raw = pd.DataFrame([row, {**row, "expiration": rejected}]).to_csv(index=False).encode()
    snapshot = FrozenRequiredDataBatch(
        manifest={}, manifest_bytes=b"{}", entries={"NVDA": ({"required_data_coverage": coverage}, raw)},
        unavailable={}, require_fresh=False,
    )
    frames, unavailable = _frames_from_snapshot(snapshot, ["NVDA"])
    assert not unavailable
    assert frames["NVDA"]["expiration"].tolist() == [covered]
    assert snapshot.resolve("NVDA")[1] == raw
    args = (_eligibility_model(direction), _policy(), snapshot)
    fees = {"exchange_rate_converter": _converter()}
    now_ms = int(AS_OF.timestamp() * 1000)
    scan = (run_wheel_put_scan(*args, fees, decision_time_ms=now_ms) if direction == "put"
            else run_wheel_call_scan(*args, {}, fees, decision_time_ms=now_ms))
    scope = scan["scope_results"][0]
    assert scope["status"] == "completed"
    assert scope["reason_code"] == "partial_data"
    assert scope["required_data_coverage"] == coverage
    assert len(scan["raw_candidates"]["stock-1"]) == 1


@pytest.mark.parametrize("direction", ["call", "put"])
def test_wheel_partial_date_retains_candidates_with_actual_range_provenance(direction):
    from src.application.required_data_snapshot import FrozenRequiredDataBatch
    from src.application.required_data_coverage import evaluate_required_data_frame_fetch_plan_debug
    from src.application.wheel.scanning import _frames_from_snapshot
    from tests.test_required_data_exact_coverage import _plan, _window_request

    row = phase2_opening_row({
        **_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110,
        "delta": -0.3 if direction == "put" else 0.3,
    })
    # Retain the observed strike while keeping its unseen lower window visible
    # on both candidate evidence and the Wheel scope.
    row_date = datetime.fromisoformat(row["expiration"]).date()
    dte = (row_date - AS_OF.date()).days
    frame = pd.DataFrame([{**row, "dte": dte, "spot": 110.0}])
    request = _window_request(
        option_type=direction, minimum=row["strike"] - 20.0, maximum=row["strike"],
        expirations=[row["expiration"]], min_dte=0, max_dte=100,
    )
    request["trading_date"] = AS_OF.date().isoformat()
    plan = _plan(requests=[request])
    plan["expiration_discovery"]["request_identity"]["trading_date"] = AS_OF.date().isoformat()
    coverage = evaluate_required_data_frame_fetch_plan_debug(frame, plan).to_dict()
    assert coverage["status"] == "partial" and coverage["covered_expirations"] == []
    # The scan receives its existing strategy fixture DTE; coverage selection
    # independently binds the same expiration, option side and actual strike.
    raw = pd.DataFrame([row]).to_csv(index=False).encode()
    snapshot = FrozenRequiredDataBatch(
        manifest={}, manifest_bytes=b"{}", entries={"NVDA": ({"required_data_coverage": coverage}, raw)},
        unavailable={}, require_fresh=False,
    )
    frames, unavailable = _frames_from_snapshot(snapshot, ["NVDA"])
    assert not unavailable and len(frames["NVDA"]) == 1
    args = (_eligibility_model(direction), _policy(), snapshot)
    fees = {"exchange_rate_converter": _converter()}
    now_ms = int(AS_OF.timestamp() * 1000)
    scan = (run_wheel_put_scan(*args, fees, decision_time_ms=now_ms) if direction == "put"
            else run_wheel_call_scan(*args, {}, fees, decision_time_ms=now_ms))
    scope = scan["scope_results"][0]
    assert scope["status"] == "completed" and scope["reason_code"] == "partial_data"
    candidates = scan["raw_candidates"]["stock-1"]
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate["required_data_expiration_status"] == "incomplete"
    assert candidate["ranking_complete"] is False
    assert candidate["required_data_coverage"]["per_expiration"][0]["covered_ranges"] == [[row["strike"], row["strike"]]]


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("phase", ["ready", "data_unavailable", "option_open", "intent_pending"])
@pytest.mark.parametrize("reason_fields", [{}, {"reason_codes": None}, {"reason_codes": []}])
def test_absent_branch_reasons_preserve_legacy_remaining_capacity(direction, phase, reason_fields):
    model = _eligibility_model(direction, phase=phase, **reason_fields)
    result = _scan_eligibility_model(model, direction)
    assert len(result["capacity_claims"]) == 1
    assert result["capacity_claims"][0]["requested_contracts"] == 1
    assert len(result["raw_candidates"]["stock-1"]) == 1
    assert result["scope_results"][0]["reason_code"] == "candidates_found"


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize(("overrides", "status", "reason"), [
    ({"lifecycle_status": "pending_decision"}, "not_applicable", "wheel_pending_decision"),
    ({"lifecycle_status": "ended"}, None, None),
    ({"integrity_status": "conflict"}, "failed", "multiplier_unproven"),
    ({"monitoring_gate": "disabled"}, "not_applicable", "wheel_disabled"),
    ({"monitoring_gate": "config_mismatch"}, "not_applicable", "wheel_config_mismatch"),
    ({"active_option_committed_shares": 100}, "not_applicable", "wheel_capacity_fully_committed_or_reserved"),
])
def test_branch_reasons_preserve_existing_gate_precedence(direction, overrides, status, reason):
    model = _eligibility_model(direction, reason_codes=["multiplier_unproven"], **overrides)
    result = _scan_eligibility_model(model, direction)
    assert result["capacity_claims"] == []
    if status is None:
        assert result["scope_results"] == []
    else:
        scope = result["scope_results"][0]
        assert (scope["status"], scope["reason_code"]) == (status, reason)


@pytest.mark.parametrize("direction", ["call", "put"])
def test_blocked_branch_keeps_healthy_same_symbol_sibling_eligible(direction):
    model = _eligibility_model(direction, reason_codes=["multiplier_unproven"])
    model["wheel_branches"].append({
        **model["wheel_branches"][0], "wheel_branch_id": "healthy", "stock_lot_id": "healthy",
        "reason_codes": [],
    })
    stock = model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]
    model["assigned_stock_projection"]["_all_assigned_stock_lots"].append({
        **stock, "stock_lot_id": "healthy",
    })
    result = _scan_eligibility_model(model, direction)
    assert len(result["capacity_claims"]) == 1
    assert result["capacity_claims"][0]["wheel_branch_id"] == "healthy"
    assert not result["raw_candidates"].get("stock-1")
    assert len(result["raw_candidates"]["healthy"]) == 1


@pytest.mark.parametrize(("stock_currency", "candidate_currency", "options", "granted", "lifecycle_pnl"), [
    ("USD", "USD", {}, 1, 1529.6403),
    ("HKD", "HKD", {}, 1, 1483.303),
    (" usd ", "uSd", {}, 1, 1529.6403),
    ("hkd ", " hKd", {}, 1, 1483.303),
    ("USD", "US$", {}, 1, 1529.6403),
    ("HKD", "HK$", {}, 1, 1483.303),
    ("USD", "HKD", {}, 0, None),
    ("HKD", "USD", {}, 0, None),
    (None, "USD", {}, 0, None),
    ("USD", None, {}, 0, None),
    (None, "USD", {"custom_fee": True}, 0, None),
    ("USD", "USD", {"branch_currency": "HKD"}, 1, 1529.6403),
    ("HKD", "USD", {"branch_currency": "USD"}, 0, None),
    ("USD", "USD", {"shares": 200}, 2, 2726.2706),
    ("USD", "USD", {"shares": 200, "committed": 100}, 1, 1529.6403),
    ("USD", "USD", {"sibling_currency": "HKD"}, 1, 1529.6403),
    ("USD", "USD", {"reasons": ["multiplier_unproven"]}, 0, None),
])
def test_wheel_call_currency_guard_reaches_final_capacity(
    stock_currency, candidate_currency, options, granted, lifecycle_pnl,
):
    model = _read_model()
    branch = model["batches"][0]
    stock = model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]
    symbol = "0700.HK" if str(stock_currency or "").strip().upper() == "HKD" else "NVDA"
    shares = options.get("shares", 100)
    branch.update(symbol=symbol, wheel_branch_id="stock-1", shares_remaining=shares,
        currency=options.get("branch_currency", stock_currency), reason_codes=options.get("reasons", []),
        active_option_committed_shares=options.get("committed", 0))
    if options.get("committed"):
        branch["phase"] = "option_open"
    stock.update(symbol=symbol, currency=stock_currency, remaining_stock_cost_basis=10_010 * shares / 100)
    if options.get("sibling_currency"):
        model["batches"].append({**branch, "stock_lot_id": "sibling", "wheel_branch_id": "sibling"})
        model["assigned_stock_projection"]["_all_assigned_stock_lots"].append({
            **stock, "stock_lot_id": "sibling", "currency": options["sibling_currency"],
        })
    row = phase2_opening_row(_call_row(
        symbol=symbol, currency=candidate_currency, contract_symbol=symbol + "-CALL-110",
    ))
    fees = {"exchange_rate_converter": _converter()}
    if options.get("custom_fee"):
        fees["stock_exit_fee_fact_fn"] = lambda *_: {"basis": "estimated", "amount": 15}
    before = json.dumps(model, sort_keys=True)
    scan = run_wheel_call_scan(
        model, _policy(), {"frames": {symbol: pd.DataFrame([row])}}, {}, fees,
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    final = finalize_wheel_capacity(
        account="lx", wheel_read_model=model, wheel_scan=scan, opening_call_candidates=[],
        coverage_facts=[{"account": "lx", "symbol": symbol, "status": "available",
            "shares_eligible": 1000, "shares_locked": 0, "shares_reserved": 0, "capacity_identity_hash": "c" * 64}],
    )
    assert json.dumps(model, sort_keys=True) == before
    finals = [b["final_candidate"] for b in final["batches"] if b["final_candidate"]]
    assert len(scan["capacity_claims"]) == len(finals) == (1 if granted else 0)
    if granted:
        assert scan["capacity_claims"][0]["wheel_branch_id"] == "stock-1"
        assert scan["capacity_claims"][0]["requested_contracts"] == granted
        assert finals[0]["stock_lot_id"] == "stock-1"
        assert finals[0]["granted_contracts"] == granted
        assert finals[0]["projected_lifecycle_net_pnl_if_called"] == lifecycle_pnl
        assert finals[0]["currency"] == str(stock_currency).strip().upper()
    for batch in final["batches"]:
        if not granted or batch["wheel_branch_id"] == "sibling":
            assert batch["candidate_status"] == "unavailable"
            assert batch["raw_candidates"] == [] and batch["granted_contracts"] == 0
            assert batch["final_candidate"] is None
    if not granted:
        assert all(not rows for rows in scan["raw_candidates"].values())
        assert all(scope["status"] == "unavailable" for scope in scan["scope_results"])


@pytest.mark.parametrize(("delta", "reason"), [
    (0.12, None), (0.12, "delta_source_unverified"), (-0.12, "delta_sign_invalid"),
])
def test_hk_wheel_call_scan_with_legacy_floor(delta, reason):
    model = _read_model()
    symbol = "0700.HK"
    model["batches"][0].update(symbol=symbol, currency="HKD", wheel_branch_id="stock-1")
    stock = model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]
    stock.update(symbol=symbol, currency="HKD", remaining_stock_cost_basis=10_010)
    policy = resolve_wheel_config(
        {"wheel": {"call": {"min_abs_delta": 0.30}}}, "lx", market="hk",
    )
    assert policy["call"]["min_abs_delta"] == 0.30
    row = phase2_opening_row(_call_row(
        symbol=symbol, currency="HKD", contract_symbol="0700.HK-CALL-110",
        delta=delta, delta_reason_code=reason,
    ))
    scan = run_wheel_call_scan(
        model, policy, {"frames": {symbol: pd.DataFrame([row])}}, {},
        {"exchange_rate_converter": _converter()}, decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    if reason:
        assert not scan["capacity_claims"]
        assert scan["scope_results"][0]["reason_code"] == "wheel_candidate_data_unavailable"
    else:
        assert len(scan["capacity_claims"]) == 1
        assert scan["raw_candidates"]["stock-1"][0]["delta"] == delta


def test_wheel_scan_reuses_frozen_call_universe_and_builds_one_claim(tmp_path: Path) -> None:
    row = phase2_opening_row(_call_row())
    result = _scan_call_rows(_read_model(), [row])

    assert result["scope_results"][0]["reason_code"] == "candidates_found"
    assert len(result["raw_candidates"]["stock-1"]) == 1
    assert result["capacity_claims"][0]["requested_shares"] == 100

    removed_model = _read_model()
    removed_model["batches"][0]["monitoring_gate"] = "disabled"
    closed = _scan_call_rows(removed_model, [row])
    assert not closed["raw_candidates"].get("stock-1")

    captured = finalize_wheel_capacity(
        account="lx",
        wheel_read_model=_read_model(),
        wheel_scan=result,
        opening_call_candidates=[],
        coverage_facts=[{
            "account": "lx", "symbol": "NVDA", "status": "available",
            "shares_eligible": 100, "shares_locked": 0, "shares_reserved": 0,
            "capacity_identity_hash": "c" * 64,
        }],
    )
    seal_args = dict(
        base=tmp_path, run_id="finite-rank", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(),
        run_mode={"scan_mode": "standard", "executable": True},
        scope_results=captured["scope_results"], batches=captured["batches"],
        capacity_allocations=captured["allocations"], sealed_at=AS_OF,
    )
    payload = seal_wheel_candidate_snapshot(**seal_args)
    assert load_wheel_candidate_snapshot(base=tmp_path, run_id="finite-rank", account="lx") == payload
    assert payload["opening_status"] == "candidates_found"
    source = result["raw_candidates"]["stock-1"][0]
    expected_key = json.loads(json.dumps(source["rank_key"], allow_nan=False))
    batch = payload["batches"][0]
    assert {key: batch[key] for key in (
        "broker", "currency", "assignment_price", "assigned_at_ms"
    )} == {
        "broker": "富途", "currency": "USD",
        "assignment_price": 100, "assigned_at_ms": 1_000,
    }
    views, _, available = _load_wheel_snapshot_family(
        run_id="finite-rank", account="lx", market="US",
        source_artifacts=[], data_gaps=[], snapshot=payload,
    )
    assert available
    assert views[0]["assignment_price"] == 100
    assert views[0]["assigned_at_ms"] == 1_000
    assert views[0]["has_final_candidate"] is True
    assert batch["granted_contracts"] == 1
    for candidate in (batch["raw_candidates"][0], batch["final_candidate"]):
        assert "_grant_evaluations" not in candidate
        assert candidate["rank_key"] == expected_key
        assert candidate["rank_key"]["covered_call_rank_key"]["sort_tuple"]
        for field in ("remaining_symbol_concentration_after", "symbol_concentration_after_call", "symbol_concentration_after"):
            assert candidate.get(field) is None

    captured["batches"][0]["raw_candidates"][0]["rank_key"]["sort_tuple"] = (float("inf"),)
    with pytest.raises(WheelCandidateSnapshotError, match="non-finite"):
        seal_wheel_candidate_snapshot(**{**seal_args, "run_id": "invalid-rank"})


def test_wheel_snapshot_omits_ambiguous_assignment_facts() -> None:
    scan = {
        "scope_results": [{"stock_lot_id": "stock-1", "symbol": "NVDA", "status": "completed"}],
        "capacity_claims": [], "raw_candidates": {},
    }
    for change in ("duplicate", "wrong_account", "missing_price"):
        model = _read_model()
        rows = model["assigned_stock_projection"]["_all_assigned_stock_lots"]
        if change == "duplicate":
            rows.append(dict(rows[0]))
        elif change == "wrong_account":
            rows[0]["account"] = "sy"
        else:
            rows[0].pop("assignment_price")
        batch = finalize_wheel_capacity(
            account="lx", wheel_read_model=model, wheel_scan=scan,
            opening_call_candidates=[], coverage_facts=[],
        )["batches"][0]
        assert "assignment_price" not in batch
        assert "assigned_at_ms" not in batch


def test_wheel_scan_uses_decision_time_and_ignores_ineligible_sibling() -> None:
    model = _read_model()
    model["as_of_ms"] = int((AS_OF - timedelta(minutes=5)).timestamp() * 1000)
    valid = phase2_opening_row(_call_row(snapshot_received_at_utc="2026-04-01T15:00:10Z"))
    ineligible = {
        **valid,
        "contract_symbol": "NVDA-CALL-115",
        "bid": 0.0,
        "opening_contract_status": "ineligible",
        "opening_contract_reason_codes": ["option_no_current_bid"],
    }

    result = _scan_call_rows(model, [valid, ineligible], decision_time=AS_OF + timedelta(minutes=1))

    decision = result["calculation_decisions"][0]
    reject = decision["opening_decision"]["rejects"][0]
    assert reject["reason"] == "contract_ineligible"
    assert "option_no_current_bid" in str(decision["normalized_input"]["opening_contract_reason_codes"])
    assert result["scope_results"][0]["reason_code"] == "candidates_found"
    assert len(result["raw_candidates"]["stock-1"]) == 1


@pytest.mark.parametrize("age,expected", [(0, "no_candidate"), (300, "no_candidate"), (301, "data_unavailable")])
@pytest.mark.parametrize("stale_field", ["snapshot_received_at_utc", "spot_observed_at_utc"])
def test_no_bid_evidence_is_rechecked_at_wheel_decision_time(age, expected, stale_field):
    row = phase2_opening_row(_call_row(bid=0, ask=0, opening_contract_status="ineligible",
        opening_contract_reason_codes=["option_no_current_bid", "option_ask_missing_or_invalid"],
        snapshot_received_at_utc=AS_OF.isoformat(), spot_observed_at_utc=AS_OF.isoformat()))
    row[stale_field] = (AS_OF - timedelta(seconds=age)).isoformat()
    scan = _scan_call_rows(_read_model(), [row])
    assert scan["scope_results"][0]["reason_code"] == expected


def test_shared_coverage_and_finalization_prioritize_wheel_over_ordinary_cc() -> None:
    model = {
        "account": "lx",
        "batches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": "stock-1",
                "lifecycle_status": "active",
                "active_intent_reserved_shares": 0,
                "batch_generation_hash": "a" * 64,
                "projection_hash": "b" * 64,
            }
        ],
    }
    facts = build_shared_coverage_facts(
        account="lx",
        portfolio_context=cash_portfolio({
            "source_observed_at": "2026-04-01T00:00:00+00:00",
            "stocks_by_symbol": {
                "NVDA": {"shares": 200, "can_sell_qty": 200}
            },
        }),
        option_context={
            "decision_snapshot_status": "trusted",
            "locked_shares_status": "available",
            "locked_shares_by_symbol": {"NVDA": 100},
            "locked_shares_unavailable_by_symbol": {},
            "prepared_authority": {"ledger_generation_sha256": "c" * 64},
        },
        wheel_read_model=model,
    )
    ordinary = [
        {
            "symbol": "NVDA",
            "contract_symbol": "NVDA-CC",
            "multiplier": 100,
            "max_new_contracts": 1,
        }
    ]
    captured = finalize_wheel_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan={
            "scope_results": [
                {
                    "symbol": "NVDA",
                    "stock_lot_id": "stock-1",
                    "status": "completed",
                    "reason_code": "partial_data",
                }
            ],
            "raw_candidates": {
                "stock-1": [
                    {
                        "candidate_id": "wheel-candidate",
                        "symbol": "NVDA",
                        "multiplier": 100,
                        "contracts": 1,
                        "accepted": True,
                    }
                ]
            },
            "capacity_claims": [
                {
                    "claim_id": "wheel:stock-1",
                    "strategy_family": "wheel",
                    "account": "lx",
                    "symbol": "NVDA",
                    "stock_lot_id": "stock-1",
                    "assignment_at_ms": 1,
                    "requested_contracts": 1,
                    "multiplier": 100,
                }
            ],
        },
        opening_call_candidates=ordinary,
        coverage_facts=facts,
    )

    assert captured["batches"][0]["granted_contracts"] == 1
    ordinary_allocation = next(row for row in captured["allocations"] if row["claim_id"] == "covered_call:NVDA")
    assert ordinary_allocation["granted_contracts"] == 0
    assert captured["scope_results"][0]["candidate_count"] == 1
    assert captured["scope_results"][0]["reason_code"] == "partial_data"


@pytest.mark.parametrize("early_evaluations", [{}, {"1": {"accepted": False, "contracts": 1, "multiplier": 100}}])
def test_rejected_wheel_grant_recomputes_pool_without_regranting_later_claims(
    early_evaluations: dict,
) -> None:
    model = {
        "account": "lx",
        "batches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": lot_id,
                "lifecycle_status": "active",
                "active_intent_reserved_shares": reserved,
                "assignment_at_ms": assignment_at,
                "batch_generation_hash": char * 64,
                "projection_hash": char.upper() * 64,
            }
            for lot_id, assignment_at, reserved, char in (
                ("early", 1, 100, "a"),
                ("late", 2, 0, "b"),
            )
        ],
    }
    wheel_scan = {
        "scope_results": [
            {
                "symbol": "NVDA",
                "stock_lot_id": lot_id,
                "status": "completed",
                "reason_code": "candidates_found",
            }
            for lot_id in ("late", "early")
        ],
        "raw_candidates": {
            "early": [
                {
                    "candidate_id": "candidate-early",
                    "symbol": "NVDA",
                    "contracts": 1,
                    "multiplier": 100,
                    "accepted": True,
                    "_grant_evaluations": early_evaluations,
                }
            ],
            "late": [
                {
                    "candidate_id": "candidate-late",
                    "symbol": "NVDA",
                    "contracts": 1,
                    "multiplier": 100,
                    "accepted": True,
                    "_grant_evaluations": {
                        "1": {"accepted": True, "contracts": 1, "multiplier": 100}
                    },
                }
            ],
        },
        "capacity_claims": [
            {
                "claim_id": f"wheel:{lot_id}",
                "strategy_family": "wheel",
                "account": "lx",
                "symbol": "NVDA",
                "stock_lot_id": lot_id,
                "assignment_at_ms": assignment_at,
                "requested_contracts": 1,
                "multiplier": 100,
            }
            for lot_id, assignment_at in (("late", 2), ("early", 1))
        ],
    }

    captured = finalize_wheel_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=wheel_scan,
        opening_call_candidates=[
            {
                "symbol": "NVDA",
                "contract_symbol": "NVDA-CC",
                "multiplier": 100,
                "max_new_contracts": 1,
            }
        ],
        coverage_facts=[
            {
                "account": "lx",
                "symbol": "NVDA",
                "status": "available",
                "shares_eligible": 300,
                "shares_locked": 0,
                "shares_reserved": 100,
                "capacity_identity_hash": "capacity-1",
            }
        ],
    )
    allocations = {row["claim_id"]: row for row in captured["allocations"]}
    batches = {row["stock_lot_id"]: row for row in captured["batches"]}

    assert (
        allocations["wheel:early"]["granted_contracts"],
        allocations["wheel:early"]["capacity_before"],
        allocations["wheel:early"]["capacity_after"],
    ) == (0, 200, 200)
    assert allocations["wheel:early"]["allocation_reason"] == (
        "wheel_capacity_grant_candidate_rejected"
    )
    assert (
        allocations["wheel:late"]["granted_contracts"],
        allocations["wheel:late"]["capacity_before"],
        allocations["wheel:late"]["capacity_after"],
    ) == (1, 200, 100)
    assert (
        allocations["covered_call:NVDA"]["granted_contracts"],
        allocations["covered_call:NVDA"]["capacity_before"],
        allocations["covered_call:NVDA"]["capacity_after"],
    ) == (0, 100, 100)
    assert batches["early"]["granted_contracts"] == 0
    assert batches["early"]["final_candidate"] is None
    assert batches["early"]["allocation"] == allocations["wheel:early"]
    assert batches["early"]["reason_code"] == "wheel_capacity_grant_candidate_rejected"
    assert batches["late"]["granted_contracts"] == 1
    assert batches["late"]["final_candidate"]["candidate_id"] == "candidate-late"
    assert captured["allocation_hash"] == canonical_sha256(captured["allocations"])


def test_wheel_scan_disabled_keeps_batch_status_without_candidate_demand() -> None:
    model = _read_model()
    model["batches"][0]["monitoring_gate"] = "disabled"
    result = run_wheel_call_scan(
        model,
        _policy(),
        {"frames": {}},
        {},
        {},
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )

    assert result["scope_results"][0]["reason_code"] == "wheel_disabled"
    assert result["raw_candidates"] == {}
    assert result["capacity_claims"] == []


@pytest.mark.parametrize("missing_field", ["term_matched_rv", "implied_volatility", "multiplier", "bid", "ask"])
def test_wheel_scan_marks_missing_candidate_evidence_unavailable(
    missing_field: str,
) -> None:
    row = phase2_opening_row(_call_row())
    row[missing_field] = None
    result = _scan_call_rows(_read_model(), [row])

    assert result["scope_results"][0]["status"] == "unavailable"
    assert result["scope_results"][0]["reason_code"] == "data_unavailable"


def test_wheel_scan_preserves_partial_data_when_another_candidate_is_valid() -> None:
    valid = phase2_opening_row(_call_row())
    unavailable = {**valid, "contract_symbol": "NVDA-CALL-115", "bid": None}
    result = _scan_call_rows(_read_model(), [valid, unavailable])

    assert len(result["raw_candidates"]["stock-1"]) == 1
    assert result["scope_results"][0]["status"] == "completed"
    assert result["scope_results"][0]["reason_code"] == "partial_data"


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize("kind", ["no_bid", "missing_ask", "economics"])
def test_wheel_diagnostics_reach_sealed_snapshot_and_brief(tmp_path, direction, kind):
    model = _eligibility_model(direction)
    row = phase2_opening_row(_call_row(option_type=direction,
        delta=-0.3 if direction == "put" else 0.3, strike=99 if direction == "put" else 110))
    fees = {"exchange_rate_converter": _converter()}
    if kind == "no_bid":
        row.update(bid=0, ask=0, opening_contract_status="ineligible",
                   opening_contract_reason_codes=["option_no_current_bid", "option_ask_missing_or_invalid"])
        expected = "无当前买盘，已排除"
    elif kind == "missing_ask":
        row.update(ask=None)
        expected = "卖价缺失或无效"
    else:
        fee_key = "stock_exit_fee_fact_fn" if direction == "call" else "stock_assignment_fee_fact_fn"
        fees[fee_key] = lambda *_: {"basis": "missing", "amount": None}
        expected = "卖股费用不可用" if direction == "call" else "指派买股费用不可用"
    args = (model, _policy(), {"frames": {"NVDA": pd.DataFrame([row])}})
    if direction == "call":
        scan = run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
        captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
                                           opening_call_candidates=[], coverage_facts=[])
    else:
        scan = run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
        captured = finalize_wheel_put_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
            opening_put_candidates=[], cash_capacity_fact=cash_portfolio({
                "account": "lx", "status": "available", "cash_by_currency": {"USD": 100_000},
                "wheel_intent_reservations": [], "capacity_identity_hash": "c" * 64}),
            exchange_rate_converter=_converter())
    diagnostics = captured["batches"][0]["candidate_diagnostics"]
    assert diagnostics and all(item["contract_count"] == 1 for item in diagnostics)
    if kind == "no_bid":
        assert captured["batches"][0]["reason_code"] == "no_candidate"
        assert {item["outcome"] for item in diagnostics} == {"ineligible"}
    payload = seal_wheel_candidate_snapshot(base=tmp_path, run_id="diagnostics", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(), scope_results=captured["scope_results"],
        batches=captured["batches"], capacity_allocations=captured["allocations"],
        run_mode={"scan_mode": "standard", "executable": True}, sealed_at=AS_OF)
    assert load_wheel_candidate_snapshot(base=tmp_path, run_id="diagnostics", account="lx") == payload
    views, _, available = _load_wheel_snapshot_family(run_id="diagnostics", account="lx", market="US",
        source_artifacts=[], data_gaps=[], snapshot=payload)
    assert available and views[0]["candidate_diagnostics"] == diagnostics
    from src.application.daily_decision_brief_renderer import render_fixed_report
    message = render_fixed_report({"account": "lx", "market": "US", "wheel_batches": views})
    if kind == "no_bid":
        assert expected not in message
        assert f"1 份 {direction.title()}" not in message
    else:
        assert "部分合约数据不可用，相关候选评估不完整" in message
        assert expected not in message
        assert f"1 份 {direction.title()}" not in message
    assert "排除说明" not in message
    assert "暂停建议" not in message


@pytest.mark.parametrize("direction", ["put", "call"])
@pytest.mark.parametrize("ages,status,reason,count", [
    ([300], "completed", "candidates_found", 1),
    ([301], "unavailable", "data_unavailable", 0),
    ([300, 301], "completed", "partial_data", 1),
    ([None], "unavailable", "data_unavailable", 0),
])
def test_wheel_rechecks_underlier_source_age_at_decision(direction, ages, status, reason, count):
    rows = [phase2_opening_row(_call_row(
        option_type=direction, contract_symbol=f"NVDA-{direction}-{index}",
        strike=99 if direction == "put" else 110, delta=-0.3 if direction == "put" else 0.3,
        snapshot_received_at_utc=AS_OF.isoformat(), spot_age_seconds=0,
        spot_observed_at_utc=None if age is None else (AS_OF - timedelta(seconds=age)).isoformat(),
    )) for index, age in enumerate(ages)]
    model = _read_model()
    fee_context = {"exchange_rate_converter": _converter(),
                   "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10}}
    if direction == "put":
        model["wheel_branches"] = [{
            **model["batches"][0], "direction": "put", "wheel_branch_id": "stock-1",
            "remaining_contracts": 1, "multiplier": 100, "principal_anchor": 10_010,
            "realized_put_net_pnl_in_current_stage": 0, "currency": "USD",
        }]
        result = run_wheel_put_scan(
            model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}}, fee_context,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
    else:
        result = run_wheel_call_scan(
            model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}}, {}, fee_context,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
    scope = result["scope_results"][0]
    assert (scope["status"], scope["reason_code"]) == (status, reason)
    assert len(result["raw_candidates"]["stock-1"]) == len(result["capacity_claims"]) == count
    for record in result["calculation_decisions"]:
        assert record["opening_decision"]["rejects"][0]["reason"] == "evidence_unavailable"


def test_partial_capacity_grant_recomputes_final_candidate_economics() -> None:
    model = _read_model()
    model["batches"][0]["shares_remaining"] = 200
    model["assigned_stock_projection"]["_all_assigned_stock_lots"][0][
        "remaining_stock_cost_basis"
    ] = 20_020
    row = phase2_opening_row(_call_row())
    scan = run_wheel_call_scan(
        model,
        _policy(),
        {"frames": {"NVDA": pd.DataFrame([row])}},
        {},
        {
            "exchange_rate_converter": _converter(),
            "stock_exit_fee_fact_fn": lambda _stock, _candidate, shares: {
                "basis": "estimated",
                "amount": 10 if shares == 100 else 100,
            },
        },
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    captured = finalize_wheel_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=scan,
        opening_call_candidates=[],
        coverage_facts=[
            {
                "account": "lx",
                "symbol": "NVDA",
                "status": "available",
                "shares_eligible": 100,
                "shares_locked": 0,
                "shares_reserved": 0,
                "capacity_identity_hash": "capacity-1",
            }
        ],
    )

    raw = captured["batches"][0]["raw_candidates"][0]
    final = captured["batches"][0]["final_candidate"]
    assert raw["contracts"] == 2
    assert final["granted_contracts"] == 1
    assert final["candidate_covered_shares"] == 100
    assert final["estimated_stock_exit_fees"] == 10
    assert final["candidate_call_net_premium"] * 2 == raw["candidate_call_net_premium"]


@pytest.mark.parametrize(("delta", "reason", "anchor", "expected"), [
    (-0.12, None, 9_910, "candidates_found"),
    (0.0, None, 9_910, "candidates_found"),
    (-0.25, None, 9_910, "candidates_found"),
    (-0.35, None, 9_910, "candidates_found"),
    (-0.3501, None, 9_910, "no_candidate"),
    (-0.12, None, 9_909, "no_candidate"),
    (-0.12, "delta_source_unverified", 9_910, "wheel_candidate_data_unavailable"),
    (0.12, "delta_sign_invalid", 9_910, "wheel_candidate_data_unavailable"),
    (None, None, 9_910, "wheel_candidate_data_unavailable"),
    (float("inf"), None, 9_910, "wheel_candidate_data_unavailable"),
])
def test_hk_wheel_put_scan_keeps_delta_cap_and_assignment_cost(delta, reason, anchor, expected):
    symbol = "0700.HK"
    model = _eligibility_model("put", symbol=symbol, currency="HKD", principal_anchor=anchor)
    policy = resolve_wheel_config({"wheel": {"put": {"min_abs_delta": 0.30}}}, "lx", market="hk")
    assert policy["put"]["min_abs_delta"] == 0.30
    row = phase2_opening_row(_call_row(
        symbol=symbol, currency="HKD", option_type="put", contract_symbol="0700.HK-PUT-99",
        strike=99, delta=delta, delta_reason_code=reason,
    ))
    scan = run_wheel_put_scan(
        model, policy, {"frames": {symbol: pd.DataFrame([row])}},
        {"exchange_rate_converter": _converter(),
         "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10}},
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    assert scan["scope_results"][0]["reason_code"] == expected
    assert len(scan["capacity_claims"]) == int(expected == "candidates_found")
    if expected == "candidates_found":
        candidate = scan["raw_candidates"]["stock-1"][0]
        assert candidate["projected_assignment_total"] == 9_910
        assert candidate["cash_reservation_amount"] == 9_900


def test_wheel_put_scan_and_account_cash_grant_are_direction_aware(tmp_path: Path) -> None:
    model = {
        "account": "lx",
        "wheel_branches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "wheel_branch_id": branch_id,
                "direction": "put",
                "lifecycle_status": "active",
                "integrity_status": "trusted",
                "phase": "ready",
                "monitoring_gate": "enabled",
                "remaining_contracts": 1,
                "multiplier": 100,
                "principal_anchor": 10_010,
                "realized_put_net_pnl_in_current_stage": 0,
                "currency": "USD",
                "batch_generation_hash": generation * 64,
                "projection_hash": projection * 64,
            }
            for branch_id, generation, projection in (
                ("branch-a", "a", "c"),
                ("branch-b", "b", "d"),
            )
        ],
    }
    row = phase2_opening_row(
        {
            "symbol": "NVDA",
            "option_type": "put",
            "expiration": "2026-05-06",
            "dte": 35,
            "contract_symbol": "NVDA-PUT-99",
            "multiplier": 100,
            "currency": "USD",
            "strike": 99,
            "spot": 100,
            "bid": 2.0,
            "ask": 2.2,
            "last_price": 2.1,
            "mid": 2.1,
            "open_interest": 500,
            "volume": 50,
            "implied_volatility": 0.30,
            "term_matched_rv": 0.20,
            "delta": -0.30,
        }
    )
    converter = _converter()
    scan = run_wheel_put_scan(
        model,
        _policy(),
        {"frames": {"NVDA": pd.DataFrame([row])}},
        {
            "exchange_rate_converter": converter,
            "stock_assignment_fee_fact_fn": lambda _branch, _candidate, _shares: {
                "basis": "estimated",
                "amount": 10,
            },
        },
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    captured = finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=scan,
        opening_put_candidates=[],
        cash_capacity_fact=cash_portfolio({
            "account": "lx",
            "status": "available",
            "cash_authority": {"status": "available", "logical_account": "lx"},
            "cash_authority_hash": "authority-1",
            "cash_by_currency": {"USD": 15_000},
            "cash_secured_by_currency": {},
            "wheel_intent_reservations": [],
            "fx_snapshot": {"rates": {}},
        }),
        exchange_rate_converter=converter,
    )

    allocations = {
        row["wheel_branch_id"]: row for row in captured["allocations"]
    }
    batches = {row["wheel_branch_id"]: row for row in captured["batches"]}
    assert len(scan["capacity_claims"]) == 2
    assert allocations["branch-a"]["granted_contracts"] == 1
    assert allocations["branch-b"]["granted_contracts"] == 0
    assert batches["branch-a"]["final_candidate"]["direction"] == "put"
    assert batches["branch-a"]["final_candidate"]["cash_reservation_amount"] == 9_900
    assert batches["branch-b"]["final_candidate"] is None
    payload = seal_wheel_candidate_snapshot(
        base=tmp_path, run_id="finite-put-rank", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(),
        run_mode={"scan_mode": "standard", "executable": True},
        scope_results=captured["scope_results"], batches=captured["batches"],
        capacity_allocations=captured["allocations"],
        ordinary_put_claims=captured["ordinary_put_claims"], sealed_at=AS_OF,
    )
    assert load_wheel_candidate_snapshot(base=tmp_path, run_id="finite-put-rank", account="lx") == payload
    final = payload["batches"][0]["final_candidate"]
    assert "_grant_evaluations" not in final
    assert final["rank_key"] == json.loads(json.dumps(
        scan["raw_candidates"]["branch-a"][0]["rank_key"], allow_nan=False,
    ))
    assert [(row["symbol"], row["direction"]) for row in captured["scope_results"]] == [
        ("NVDA", "put")
    ]


@pytest.mark.parametrize(
    "principal_anchor,cash,boundary_count,healthy_count,expected_grants",
    [
        (19_803, 15_000, 1, 0, [0]),
        (19_803, 15_000, 1, 1, [0, 1]),
        (19_803, 15_000, 2, 2, [0, 0, 1, 0]),
        (19_803, 20_000, 1, 0, [2]),
        (20_020, 15_000, 1, 0, [1]),
    ],
)
def test_wheel_put_rejected_partial_grants_release_cash_before_sealing(
    tmp_path: Path,
    principal_anchor: int,
    cash: int,
    boundary_count: int,
    healthy_count: int,
    expected_grants: list[int],
) -> None:
    branches = [
        {
            "account": "lx",
            "symbol": "NVDA",
            "wheel_branch_id": f"branch-{index}",
            "direction": "put",
            "lifecycle_status": "active",
            "integrity_status": "trusted",
            "phase": "ready",
            "monitoring_gate": "enabled",
            "remaining_contracts": 2 if index < boundary_count else 1,
            "multiplier": 100,
            "principal_anchor": principal_anchor if index < boundary_count else 10_010,
            "realized_put_net_pnl_in_current_stage": 0,
            "currency": "USD",
            "batch_generation_hash": "a" * 64,
            "projection_hash": "b" * 64,
            "assignment_at_ms": index + 1,
        }
        for index in range(boundary_count + healthy_count)
    ]
    model = {"account": "lx", "wheel_branches": list(reversed(branches))}
    row = phase2_opening_row(_call_row(
        option_type="put", contract_symbol="NVDA-PUT-99", strike=99, delta=-0.30,
    ))
    converter = _converter()
    scan = run_wheel_put_scan(
        model,
        _policy(),
        {"frames": {"NVDA": pd.DataFrame([row])}},
        {"exchange_rate_converter": converter},
        decision_time_ms=int(AS_OF.timestamp() * 1000),
    )
    assert len(scan["capacity_claims"]) == len(branches)
    evaluations = scan["raw_candidates"]["branch-0"][0]["_grant_evaluations"]
    assert evaluations["2"]["accepted"] is True
    assert evaluations["1"]["accepted"] is (principal_anchor != 19_803)
    captured = finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model=model,
        wheel_scan=scan,
        opening_put_candidates=[],
        cash_capacity_fact=cash_portfolio({
            "account": "lx",
            "status": "available",
            "cash_authority": {"status": "available", "logical_account": "lx"},
            "cash_authority_hash": "authority-1",
            "cash_by_currency": {"USD": cash},
            "cash_secured_by_currency": {},
            "wheel_intent_reservations": [],
            "fx_snapshot": {"rates": {}},
        }),
        exchange_rate_converter=converter,
    )
    payload = seal_wheel_candidate_snapshot(
        base=tmp_path, run_id="put-rejected-grant", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(),
        run_mode={"scan_mode": "standard", "executable": True},
        scope_results=captured["scope_results"], batches=captured["batches"],
        capacity_allocations=captured["allocations"],
        ordinary_put_claims=captured["ordinary_put_claims"], sealed_at=AS_OF,
    )
    assert load_wheel_candidate_snapshot(
        base=tmp_path, run_id="put-rejected-grant", account="lx",
    ) == payload
    allocations = {item["wheel_branch_id"]: item for item in payload["capacity_allocations"]}
    batches = {item["wheel_branch_id"]: item for item in payload["batches"]}
    remaining_cash = cash
    for index, expected in enumerate(expected_grants):
        branch_id = f"branch-{index}"
        allocation = allocations[branch_id]
        batch = batches[branch_id]
        assert allocation["granted_contracts"] == batch["granted_contracts"] == expected
        assert allocation["cash_reservation_amount"] == 9_900 * expected
        assert allocation["capacity_before"] == remaining_cash
        remaining_cash -= 9_900 * expected
        assert allocation["capacity_after"] == remaining_cash
        if expected:
            assert batch["final_candidate"]["granted_contracts"] == expected
            assert "_grant_evaluations" not in batch["final_candidate"]
        else:
            assert batch["final_candidate"] is None
        if principal_anchor == 19_803 and cash == 15_000 and index < boundary_count:
            assert allocation["allocation_reason"] == "wheel_capacity_grant_candidate_rejected"
            assert batch["reason_code"] == "wheel_capacity_grant_candidate_rejected"


def test_wheel_pending_put_branch_remains_visible_without_required_data() -> None:
    model = {
        "account": "lx",
        "wheel_branches": [
            {
                "account": "lx",
                "symbol": "NVDA",
                "wheel_branch_id": "pending-put",
                "direction": "put",
                "lifecycle_status": "pending_decision",
                "integrity_status": "trusted",
                "phase": "pending_decision",
                "monitoring_gate": "enabled",
                "remaining_contracts": 1,
                "batch_generation_hash": "a" * 64,
                "projection_hash": "b" * 64,
            }
        ],
    }

    scan = run_wheel_put_scan(model, _policy(), {"frames": {}}, {}, decision_time_ms=int(AS_OF.timestamp() * 1000))

    assert scan["capacity_claims"] == []
    assert scan["scope_results"][0]["status"] == "not_applicable"
    assert scan["scope_results"][0]["reason_code"] == "wheel_pending_decision"


def test_wheel_put_revalidation_rejects_historical_facts_for_current_capacity() -> None:
    with pytest.raises(ValueError, match="no longer has cash capacity"):
        revalidate_selected_wheel_put_candidate(
            cash_capacity_fact=cash_portfolio({
                "account": "lx",
                "status": "available",
                "cash_authority": {"status": "available", "logical_account": "lx"},
                "cash_authority_hash": "authority-1",
                "cash_by_currency": {"CNY": 70_000},
                "cash_secured_by_currency": {},
                "wheel_intent_reservations": [],
                "fx_snapshot": {
                    "fx_rate_facts": [
                        {
                            "fact_id": "fx-usd-cny",
                            "base_currency": "USD",
                            "quote_currency": "CNY",
                            "rate": 7,
                            "effective_at_ms": 1_000,
                            "observed_at_ms": 1_001,
                            "revision": 1,
                        }
                    ]
                },
            }),
            final_candidate={
                "claim_id": "wheel:put:branch-a",
                "wheel_branch_id": "branch-a",
                "symbol": "NVDA",
                "currency": "USD",
                "strike": 100,
                "multiplier": 100,
                "granted_contracts": 1,
            },
        )


def test_wheel_finalizers_preserve_homogeneous_scan_failure_reason() -> None:
    call_result = finalize_wheel_capacity(
        account="lx",
        wheel_read_model=_read_model(),
        wheel_scan={
            "scope_results": [
                {
                    "symbol": "NVDA",
                    "stock_lot_id": "stock-1",
                    "status": "failed",
                    "reason_code": "wheel_scan_failed",
                }
            ],
            "raw_candidates": {},
            "capacity_claims": [],
        },
        opening_call_candidates=[],
        coverage_facts=[],
    )
    put_result = finalize_wheel_put_capacity(
        account="lx",
        wheel_read_model={
            "account": "lx",
            "wheel_branches": [
                {
                    "account": "lx",
                    "symbol": "NVDA",
                    "wheel_branch_id": "put-1",
                    "direction": "put",
                    "batch_generation_hash": "a" * 64,
                    "projection_hash": "b" * 64,
                }
            ],
        },
        wheel_scan={
            "scope_results": [
                {
                    "symbol": "NVDA",
                    "wheel_branch_id": "put-1",
                    "status": "failed",
                    "reason_code": "wheel_scan_failed",
                }
            ],
            "raw_candidates": {},
            "capacity_claims": [],
        },
        opening_put_candidates=[],
        cash_capacity_fact=cash_portfolio({
            "account": "lx",
            "status": "available",
            "cash_authority": {"status": "available", "logical_account": "lx"},
            "cash_authority_hash": "authority-1",
            "cash_by_currency": {"USD": 15_000},
            "cash_secured_by_currency": {},
            "wheel_intent_reservations": [],
            "fx_snapshot": {"rates": {}},
        }),
        exchange_rate_converter=_converter(),
    )

    assert call_result["scope_results"][0]["reason_code"] == "wheel_scan_failed"
    assert put_result["scope_results"][0]["reason_code"] == "wheel_scan_failed"


@pytest.mark.parametrize("direction", ["call", "put"])
@pytest.mark.parametrize(
    ("kinds", "status", "reason", "candidate_count"),
    [
        (["negative"], "completed", "no_candidate", 0),
        (["missing"], "unavailable", "data_unavailable", 0),
        (["negative", "missing"], "completed", "partial_data", 0),
        (["negative", "valid"], "completed", "candidates_found", 1),
        (["negative", "missing", "negative", "valid"], "completed", "partial_data", 1),
        (["nonstandard"], "completed", "no_candidate", 0),
        (["nonstandard", "valid"], "completed", "candidates_found", 1),
    ],
)
def test_wheel_calculation_reasons_preserve_scan_outcomes(
    direction, kinds, status, reason, candidate_count,
) -> None:
    row = phase2_opening_row({
        "symbol": "NVDA", "option_type": direction,
        "expiration": "2026-05-06", "dte": 35,
        "multiplier": 100, "currency": "USD",
        "strike": 110 if direction == "call" else 99, "spot": 100,
        "bid": 2.0, "ask": 2.2, "last_price": 2.1, "mid": 2.1,
        "open_interest": 500, "volume": 50,
        "implied_volatility": 0.30, "term_matched_rv": 0.20,
        "delta": 0.30 if direction == "call" else -0.30,
    })
    overrides = {
        "negative": {"bid": 0.01, "ask": 0.02, "mid": 0.015, "last_price": 0.01},
        "missing": {"term_matched_rv_status": "missing"},
        "nonstandard": {"option_standard_type": "NON_STANDARD"},
        "valid": {},
    }
    rows = [
        {**row, **overrides[kind], "contract_symbol": f"NVDA-{direction}-{index}"}
        for index, kind in enumerate(kinds)
    ]
    model = _read_model()
    fee_context = {
        "exchange_rate_converter": _converter(),
        "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10},
    }
    if direction == "put":
        model["wheel_branches"] = [{
            **model["batches"][0], "direction": "put", "wheel_branch_id": "stock-1",
            "remaining_contracts": 1, "multiplier": 100, "principal_anchor": 10_010,
            "realized_put_net_pnl_in_current_stage": 0, "currency": "USD",
        }]
        result = run_wheel_put_scan(
            model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}}, fee_context,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
    else:
        result = run_wheel_call_scan(
            model, _policy(), {"frames": {"NVDA": pd.DataFrame(rows)}}, {}, fee_context,
            decision_time_ms=int(AS_OF.timestamp() * 1000),
        )
    scope = result["scope_results"][0]
    assert (scope["status"], scope["reason_code"]) == (status, reason)
    assert len(result["raw_candidates"]["stock-1"]) == candidate_count
    assert len(result["capacity_claims"]) == candidate_count
    failures = [(index, kind) for index, kind in enumerate(kinds) if kind != "valid"]
    assert len(result["calculation_decisions"]) == len(failures)
    expected = {
        "negative": ("policy_rejected", "net_premium_non_positive", "estimated net premium must be positive", 0),
        "missing": ("input_invalid", "term_matched_rv_unavailable", "term-matched realized volatility is not available", "ok"),
        "nonstandard": ("contract_ineligible", "option_non_standard", "only OpenD STANDARD option contracts are eligible", "STANDARD"),
    }
    for record, (index, kind) in zip(result["calculation_decisions"], failures):
        decision = record["opening_decision"]
        reject = decision["rejects"][0]
        category, rule, message, threshold = expected[kind]
        assert decision["contract_symbol"] == rows[index]["contract_symbol"]
        assert reject["reason"] == category
        assert reject["metric_value"]["reason_code"] == rule
        assert reject["message"] == message
        assert reject["threshold"] == threshold
        metric = reject["metric_value"]["metric_value"]
        if kind == "negative":
            assert metric <= 0
        elif kind == "missing":
            assert metric["status"] == "missing"
        else:
            assert metric == "NON_STANDARD"


def test_unknown_wheel_reservation_blocks_scan_and_transaction_coverage():
    from domain.domain.risk_capacity import revalidate_opening_share_coverage

    for reserved in (None, "100.5", -1, 0):
        batch = {"account": "lx", "symbol": "NVDA", "lifecycle_status": "active",
                 "active_intent_reserved_shares": reserved}
        fact = build_shared_coverage_facts(
            account="lx",
            portfolio_context=cash_portfolio({"stocks_by_symbol": {"NVDA": {"shares": 200, "can_sell_qty": 200}}}),
            option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available", "locked_shares_by_symbol": {}},
            wheel_read_model={"batches": [batch]},
        )[0]
        rechecked = revalidate_opening_share_coverage(
            {"account": "lx", "symbol": "NVDA", "status": "available",
             "shares_eligible": 200, "shares_locked": 0, "shares_reserved": 0},
            [], [batch], account="lx", symbol="NVDA",
        )
        for result in (fact, rechecked):
            assert result["status"] == ("available" if reserved == 0 else "unavailable")
            if reserved != 0:
                assert result["reason"] == "wheel_intent_reserved_shares_invalid"


@pytest.mark.parametrize("direction", ["call", "put"])
def test_partial_coverage_scans_only_uncommitted_unreserved_shares(direction):
    from domain.domain.wheel import project_wheel_coverage
    model = _read_model()
    branch = model["batches"][0]
    branch.update(direction=direction, wheel_branch_id="stock-1", phase="option_open", shares_remaining=350,
        remaining_contracts=3, active_option_committed_shares=100, active_intent_reserved_shares=100,
        principal_anchor=30_030, realized_put_net_pnl_in_current_stage=0, currency="USD")
    model["wheel_branches"] = [branch]
    branch["coverage"] = project_wheel_coverage(branch)
    row = phase2_opening_row({**_call_row(), "option_type": direction,
        "strike": 99 if direction == "put" else 110, "delta": -0.3 if direction == "put" else 0.3})
    def scan():
        args = (model, _policy(), {"frames": {"NVDA": pd.DataFrame([row])}})
        fees = {"exchange_rate_converter": _converter(), "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10}}
        return (run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp()*1000)) if direction == "call"
            else run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp()*1000)))
    result = scan()
    assert result["capacity_claims"][0]["requested_contracts"] == 1, result
    assert branch["coverage"]["status"] == "partial"
    branch["active_option_committed_shares"] = 300 if direction == "put" else 350
    branch["active_intent_reserved_shares"] = 0
    branch["coverage"] = project_wheel_coverage(branch)
    assert not scan()["capacity_claims"]


def test_shared_wheel_capacity_blocks_pending_settlement_even_after_cash_or_stock_refresh() -> None:
    put_fact = build_shared_cash_capacity_fact(
        account="lx",
        portfolio_context=cash_portfolio({
            "capacity_authority": {"status": "available", "logical_account": "lx"},
            "cash_by_currency": {"HKD": 100_000},
            "source_observed_at": "2026-09-30T03:00:48+00:00",
        }),
        option_context={
            "decision_snapshot_status": "trusted",
            "cash_secured_total_by_ccy": {},
            "cash_secured_unavailable_by_symbol": {"3690.HK": "option_close_settlement_pending"},
        },
        wheel_read_model={"wheel_branches": []},
        fx_snapshot={},
    )
    assert put_fact["status"] == "unavailable"
    assert put_fact["reason"] == "option_cash_secured_unavailable"

    call_fact = build_shared_coverage_facts(
        account="lx",
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"3690.HK": {"shares": 500, "can_sell_qty": 500}}}),
        option_context={
            "decision_snapshot_status": "trusted",
            "locked_shares_status": "available",
            "locked_shares_by_symbol": {},
            "locked_shares_unavailable_by_symbol": {"3690.HK": "option_close_settlement_pending"},
        },
        wheel_read_model={"batches": []},
    )[0]
    assert call_fact["status"] == "unavailable"
    assert call_fact["reason"] == "option_close_settlement_pending"


def test_wheel_put_preview_invalidates_when_source_evidence_changes_without_cash_change() -> None:
    def fact(fingerprint: str) -> dict:
        return build_shared_cash_capacity_fact(
            account="lx",
            portfolio_context=cash_portfolio({
                "capacity_authority": {"status": "available", "logical_account": "lx"},
                "cash_by_currency": {"USD": 20_000},
            }),
            option_context={
                "decision_snapshot_status": "trusted",
                "decision_state_fingerprint": fingerprint,
                "cash_secured_total_by_ccy": {},
                "cash_secured_unavailable_by_symbol": {},
            },
            wheel_read_model={"wheel_branches": []},
            fx_snapshot={},
        )

    candidate = {
        "claim_id": "wheel:put:branch-a", "wheel_branch_id": "branch-a", "symbol": "NVDA",
        "currency": "USD", "strike": 100, "multiplier": 100, "granted_contracts": 1,
    }
    original = revalidate_selected_wheel_put_candidate(cash_capacity_fact=fact("source-a"), final_candidate=candidate)
    with pytest.raises(ValueError, match="cash capacity facts changed"):
        revalidate_selected_wheel_put_candidate(
            cash_capacity_fact=fact("source-b"),
            final_candidate={**candidate, "capacity_identity_hash": original["capacity_identity_hash"]},
        )


def test_wheel_call_blocks_unknown_overlap_between_broker_sellable_and_ledger_lock() -> None:
    fact = build_shared_coverage_facts(
        account="lx",
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"3690.HK": {"shares": 1000, "can_sell_qty": 500}}}),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available", "locked_shares_by_symbol": {"3690.HK": 500}},
        wheel_read_model={"batches": []},
    )[0]
    assert fact["status"] == "unavailable"
    assert fact["reason"] == "broker_ledger_stock_lock_overlap_unproven"


def test_wheel_put_transaction_rejects_untrusted_source_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.application.ledger.wheel_capacity.build_wheel_read_model_from_rows",
        lambda *_args, **_kwargs: {"wheel_branches": []},
    )
    with pytest.raises(ValueError, match="no longer has cash capacity"):
        revalidate_selected_wheel_put_candidate_from_rows(
            account="lx",
            portfolio_context=cash_portfolio({
                "capacity_authority": {"status": "available", "logical_account": "lx"},
                "cash_by_currency": {"USD": 20_000},
            }),
            position_lots=[], lifecycle_rows={}, broker="futu", as_of_ms=1_000,
            fx_snapshot={}, decision_snapshot={"snapshot_status": "source_untrusted"},
            final_candidate={
                "claim_id": "wheel:put:branch-a", "wheel_branch_id": "branch-a", "symbol": "NVDA",
                "currency": "USD", "strike": 100, "multiplier": 100, "granted_contracts": 1,
            },
        )


def test_wheel_capacity_facts_require_trusted_decision_snapshot() -> None:
    put = build_shared_cash_capacity_fact(
        account="lx", portfolio_context=cash_portfolio({
            "capacity_authority": {"status": "available", "logical_account": "lx"},
            "cash_by_currency": {"USD": 20_000},
        }),
        option_context={"cash_secured_total_by_ccy": {}},
        wheel_read_model={"wheel_branches": []}, fx_snapshot={},
    )
    call = build_shared_coverage_facts(
        account="lx",
        portfolio_context=cash_portfolio({"stocks_by_symbol": {"NVDA": {"shares": 100, "can_sell_qty": 100}}}),
        option_context={"locked_shares_status": "available", "locked_shares_by_symbol": {}},
        wheel_read_model={"batches": []},
    )[0]
    assert put["status"] == "unavailable"
    assert put["reason"] == "option_decision_snapshot_unavailable"
    assert call["status"] == "unavailable"
    assert call["reason"] == "short_call_coverage_unavailable"


def test_covered_wheel_contracts_reach_sealed_snapshot_and_brief(tmp_path: Path) -> None:
    model = _read_model()
    contract = {"lot_id": "open-call", "underlying_symbol": "NVDA", "option_type": "call",
                "strike": "110", "expiration_ymd": "2026-05-06"}
    batch = model["batches"][0]
    batch.update(active_option_contracts=[contract], active_option_committed_shares=100,
                 phase="option_open", active_call_lot_ids=["open-call"])
    scan = run_wheel_call_scan(model, _policy(), {}, {}, {}, decision_time_ms=int(AS_OF.timestamp()*1000))
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
                                      opening_call_candidates=[], coverage_facts=[])
    payload = seal_wheel_candidate_snapshot(
        base=tmp_path, run_id="covered", account="lx", market="us",
        account_config_sha256="a"*64, strategy_policy_sha256="b"*64,
        dependencies=_seal_dependencies(), scope_results=captured["scope_results"],
        run_mode={"scan_mode": "standard", "executable": True},
        batches=captured["batches"], capacity_allocations=captured["allocations"], sealed_at=AS_OF,
    )
    assert load_wheel_candidate_snapshot(base=tmp_path,run_id="covered",account="lx") == payload
    views, candidates, available = _load_wheel_snapshot_family(
        run_id="covered", account="lx", market="US", source_artifacts=[],data_gaps=[],snapshot=payload)
    assert available and not candidates
    assert views[0]["active_option_contracts"] == [contract]
    from src.application.daily_decision_brief_renderer import render_fixed_report
    message = render_fixed_report({"account":"lx", "market":"US", "wheel_batches":views})
    assert "2026-05-06 110 Call" in message
    assert "建议：卖出" not in message


@pytest.mark.parametrize("holding_shares", [0, 100])
def test_pending_settlement_candidates_are_observations_not_executable(tmp_path: Path, holding_shares: int) -> None:
    model = _read_model()
    scan = _scan_eligibility_model(model, "call")
    assert scan["raw_candidates"]["stock-1"]
    facts = build_shared_coverage_facts(
        account="lx", wheel_read_model=model,
        portfolio_context=cash_portfolio({"stocks_by_symbol": {
            "NVDA": {"shares": holding_shares, "can_sell_qty": holding_shares},
        }}),
        option_context={"decision_snapshot_status": "trusted", "locked_shares_status": "available",
                        "locked_shares_by_symbol": {},
                        "locked_shares_unavailable_by_symbol": {"NVDA": "option_close_settlement_pending"}},
    )
    assert facts[0]["status"] == "unavailable"
    assert facts[0]["shares_available_for_cover"] == 0
    captured = finalize_wheel_capacity(account="lx", wheel_read_model=model, wheel_scan=scan,
                                      opening_call_candidates=[], coverage_facts=facts)
    batch = captured["batches"][0]
    assert batch["granted_contracts"] == 0 and batch["final_candidate"] is None
    assert (batch["raw_candidates"][0].get("settlement_status") == "pending_confirmation") == bool(holding_shares)
    payload = seal_wheel_candidate_snapshot(
        base=tmp_path, run_id="pending", account="lx", market="us",
        account_config_sha256="a"*64, strategy_policy_sha256="b"*64,
        dependencies=_seal_dependencies(), scope_results=captured["scope_results"],
        run_mode={"scan_mode": "standard", "executable": True},
        batches=captured["batches"], capacity_allocations=captured["allocations"], sealed_at=AS_OF,
    )
    payload = load_wheel_candidate_snapshot(base=tmp_path, run_id="pending", account="lx")
    views, candidates, available = _load_wheel_snapshot_family(
        run_id="pending", account="lx", market="US", source_artifacts=[], data_gaps=[], snapshot=payload)
    assert available and not candidates
    assert views[0]["recommended_contracts"] == 0 and not views[0]["has_final_candidate"]
    assert bool(views[0]["observation_candidate"]) == bool(holding_shares)
    from src.application.daily_decision_brief_renderer import render_fixed_report
    message = render_fixed_report({"account": "lx", "market": "US", "wheel_batches": views, "status": "ready"})
    assert ("观察候选" in message) == bool(holding_shares), message
    if holding_shares:
        assert "待交收确认，额度确认前不可执行" in message
        assert "本轮无符合条件的候选" not in message
    assert "建议：卖出" not in message
    from src.application.ledger.wheel_commands import _snapshot_final_candidate
    with pytest.raises(ValueError, match="final candidate changed"):
        _snapshot_final_candidate(
            payload, current_strategy_policy_sha256="b"*64, account="lx", lot_id="stock-1",
            final_candidate_id=batch["raw_candidates"][0]["candidate_id"],
            expected_snapshot_hash=payload["snapshot_hash"],
            expected_batch_generation_hash=batch["batch_generation_hash"],
        )


@pytest.mark.parametrize("failure_at", ["symbol", "branch"])
@pytest.mark.parametrize("direction", ["put", "call"])
def test_wheel_internal_failure_preserves_healthy_sibling(monkeypatch, direction, failure_at):
    from copy import deepcopy
    from src.application.wheel import scanning
    model = _read_model()
    first = model["batches"][0]
    first.update(direction=direction, wheel_branch_id="branch-1", remaining_contracts=1,
                 principal_anchor=10010, realized_put_net_pnl_in_current_stage=0, currency="USD")
    second = {**deepcopy(first), "stock_lot_id": "stock-2", "wheel_branch_id": "branch-2"}
    if failure_at == "symbol":
        first["symbol"] = "AMD"
    model["wheel_branches"] = [first, second]
    stock = model["assigned_stock_projection"]["_all_assigned_stock_lots"][0]
    stock["symbol"] = first["symbol"]
    model["assigned_stock_projection"]["_all_assigned_stock_lots"].append({**deepcopy(stock), "stock_lot_id": "stock-2", "symbol": "NVDA"})
    frames = {symbol: pd.DataFrame([phase2_opening_row(_call_row(symbol=symbol,
              option_type=direction, strike=99 if direction == "put" else 110,
              delta=-0.3 if direction == "put" else 0.3))]) for symbol in {first["symbol"], "NVDA"}}
    if failure_at == "symbol":
        real = scanning._candidate_universe
        def failing(**kwargs):
            if kwargs["symbols"] == ["NVDA"]:
                raise RuntimeError("one symbol computation failed")
            return real(**kwargs)
        monkeypatch.setattr(scanning, "_candidate_universe", failing)
    else:
        name = f"evaluate_wheel_{direction}_candidate"
        real = getattr(scanning, name)
        def failing(branch, *args):
            if branch["wheel_branch_id"] == "branch-2":
                raise RuntimeError("one branch evaluation failed")
            return real(branch, *args)
        monkeypatch.setattr(scanning, name, failing)
    extra = [{}] if direction == "call" else []
    result = getattr(scanning, f"run_wheel_{direction}_scan")(model, _policy(), {"frames": frames}, *extra,
        {"exchange_rate_converter": _converter(),
         "stock_assignment_fee_fact_fn": lambda *_args: {"basis": "estimated", "amount": 10}},
        decision_time_ms=int(AS_OF.timestamp() * 1000))
    scopes = {row["wheel_branch_id"]: row for row in result["scope_results"]}
    assert scopes["branch-1"]["status"] == "completed"
    assert scopes["branch-1"]["candidate_count"] == 1
    assert scopes["branch-2"]["status"] == "failed"
    assert [row["wheel_branch_id"] for row in result["capacity_claims"]] == ["branch-1"]
    assert not result["raw_candidates"].get("stock-2" if direction == "call" else "branch-2")


def test_frozen_missing_symbol_never_reads_live_csv(tmp_path):
    from src.application.candidate_scanning import _load_required_data_rows
    from src.application.required_data_snapshot import FrozenRequiredDataUnavailable
    path = tmp_path / "parsed/NVDA_required_data.csv"
    path.parent.mkdir()
    path.write_text("symbol,option_type\nNVDA,call\n")
    with pytest.raises(FrozenRequiredDataUnavailable, match="symbol_entry_missing"):
        _load_required_data_rows(input_root=tmp_path, symbol="NVDA", mode="call", frames={})


def test_wheel_capacity_has_no_duplicate_dict_keys_and_preserves_batch_generation_hash():
    import ast
    from pathlib import Path
    from src.application.wheel.capacity import finalize_wheel_capacity

    source = Path("src/application/wheel/capacity.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    duplicates: list[tuple[str, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            seen: dict[str, int] = {}
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if key.value in seen:
                        duplicates.append((key.value, seen[key.value], key.lineno))
                    seen[key.value] = key.lineno
    assert duplicates == []

    expected_hash = "b" * 64
    result = finalize_wheel_capacity(
        account="lx",
        wheel_read_model={
            "wheel_branches": [
                {
                    "symbol": "NVDA",
                    "stock_lot_id": "lot-1",
                    "wheel_branch_id": "branch-1",
                    "direction": "call",
                    "batch_generation_hash": expected_hash,
                    "projection_hash": "c" * 64,
                    "shares_remaining": 100,
                    "phase": "covered_call_ready",
                    "reason_codes": [],
                }
            ],
            "assigned_stock_projection": {"_all_assigned_stock_lots": []},
        },
        wheel_scan={
            "scope_results": [
                {
                    "stock_lot_id": "lot-1",
                    "symbol": "NVDA",
                    "status": "completed",
                    "reason_code": None,
                }
            ],
            "raw_candidates": {},
            "capacity_claims": [],
        },
        opening_call_candidates=[],
        coverage_facts=[],
    )
    assert len(result["batches"]) == 1
    assert result["batches"][0]["batch_generation_hash"] == expected_hash


def test_wheel_scanning_has_no_duplicate_dict_keys_and_preserves_batch_generation_hash():
    import ast
    from pathlib import Path

    source = Path("src/application/wheel/scanning.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    duplicates: list[tuple[str, int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            seen: dict[str, int] = {}
            for key in node.keys:
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    if key.value in seen:
                        duplicates.append((key.value, seen[key.value], key.lineno))
                    seen[key.value] = key.lineno
    assert duplicates == []

    expected_hash = "d" * 64
    model = _eligibility_model("call", phase="covered_call_ready", reason_codes=["wheel_branch_evidence_missing"])
    model["wheel_branches"][0]["batch_generation_hash"] = expected_hash
    result = _scan_eligibility_model(model, "call")
    assert len(result["scope_results"]) == 1
    assert result["scope_results"][0]["batch_generation_hash"] == expected_hash
