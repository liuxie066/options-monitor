from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.engine import build_candidate_decision
from src.application.combo_yield_candidate_snapshot import (
    COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE,
    ComboYieldCandidateSnapshotError,
    load_combo_yield_candidate_snapshot,
    project_combo_yield_candidates,
    project_combo_yield_funding_put_decisions,
    project_combo_yield_pair_diagnostics,
    project_combo_yield_rank_evidence,
    project_combo_yield_rejections,
    seal_combo_yield_candidate_snapshot,
    validate_combo_yield_candidate_snapshot,
)


def _dependencies() -> list[dict]:
    return [
        {"kind": kind, "relpath": None, "sha256": char * 64}
        for kind, char in (
            ("required_data", "a"),
            ("portfolio", "b"),
            ("ledger", "c"),
            ("fx", "d"),
            ("earnings_rv", "e"),
        )
    ]


def _scope(*, status: str = "completed", reason: str | None = None) -> dict:
    return {
        "symbol": "NVDA",
        "strategy_mode": "combo_yield",
        "variant": "sp_lc",
        "status": status,
        "reason": reason,
        "quote_snapshot_id": "quote-1",
        "quote_receipt_relpath": "quotes/quote-1/receipt.json",
    }


def _pair(**overrides) -> dict:
    row = {
        "candidate_pair_id": "combo_yield:NVDA:NVDA_P100:NVDA_C125",
        "symbol": "NVDA",
        "put_contract_symbol": "NVDA_P100",
        "call_contract_symbol": "NVDA_C125",
        "put_strike": 100.0,
        "call_strike": 125.0,
        "net_credit_retention": 0.80,
    }
    row.update(overrides)
    return row


def _pair_evaluation() -> dict:
    return {
        **_pair(),
        "diagnostic_scope": "pair",
        "diagnostic_stage": "pair_filter",
        "accepted": True,
        "reject_reasons": "",
    }


def _rank_record() -> dict:
    return {
        **_pair(),
        "baseline_rank": 1,
        "shadow_rank": 1,
        "baseline_selected": True,
        "shadow_selected": True,
        "rank_changed": False,
    }


def _funding_put_decision() -> dict:
    normalized = {
        "symbol": "NVDA",
        "contract_symbol": "NVDA_P100",
        "expiration": "2026-08-21",
        "strike": 100.0,
    }
    return {
        "normalized_input": normalized,
        "opening_decision": build_candidate_decision(
            mode="put",
            symbol="NVDA",
            contract_symbol="NVDA_P100",
            accepted=True,
            rejects=[],
            normalized_input=normalized,
        ),
    }


def _seal(
    tmp_path: Path,
    *,
    pairs: bool = True,
    status: str = "completed",
    pair_overrides: dict | None = None,
    **overrides,
) -> dict:
    kwargs = {
        "base": tmp_path,
        "run_id": "run-1",
        "account": "lx",
        "market": "us",
        "account_config_sha256": "a" * 64,
        "strategy_policy_sha256": "b" * 64,
        "run_mode": {"scan_mode": "standard", "executable": True},
        "dependencies": _dependencies(),
        "scan_statuses": [
            _scope(
                status=status,
                reason="source_unavailable" if status != "completed" else None,
            )
        ],
        "funding_put_decisions": [],
        "pair_evaluations": [{**_pair_evaluation(), **(pair_overrides or {})}] if pairs else [],
        "rank_records": [{**_rank_record(), **(pair_overrides or {})}] if pairs else [],
        "ranked_pairs": [_pair(**(pair_overrides or {}))] if pairs else [],
    }
    kwargs.update(overrides)
    return seal_combo_yield_candidate_snapshot(**kwargs)


@pytest.mark.parametrize("detail", [None, "Required-data scan retained covered expiration rows."])
@pytest.mark.parametrize("pairs", [True, False])
def test_combo_status_detail_roundtrips_without_changing_candidate_decisions(
    tmp_path: Path, detail: str | None, pairs: bool,
) -> None:
    for base in (tmp_path / "without-detail", tmp_path / "observed"):
        base.mkdir()
    baseline = _seal(tmp_path / "without-detail", pairs=pairs)
    status = {**_scope(), **({"detail": detail} if detail is not None else {})}
    payload = _seal(tmp_path / "observed", pairs=pairs, scan_statuses=[status])

    assert payload["opening_status"] == ("candidates_found" if pairs else "no_candidate")
    assert payload["scope_results"][0]["status"] == "completed"
    if detail is None:
        assert "reason_detail" not in payload["scope_results"][0]
    else:
        assert payload["scope_results"][0]["reason_detail"] == detail
    assert payload == load_combo_yield_candidate_snapshot(
        base=tmp_path / "observed", run_id="run-1", account="lx",
    )
    for field in ("opening_status", "funding_put_decisions", "pair_evaluations", "rank_records", "ranked_pairs"):
        assert payload[field] == baseline[field]
    assert [
        {key: value for key, value in row.items() if key != "reason_detail"}
        for row in payload["scope_results"]
    ] == baseline["scope_results"]


def test_combo_yield_snapshot_seals_full_evidence_and_loads(tmp_path: Path) -> None:
    payload = _seal(tmp_path)

    assert payload["schema_version"] == "combo_yield_candidate_snapshot.v4"
    assert payload["candidate_owner"] == "sp_lc"
    assert payload["opening_status"] == "candidates_found"
    assert payload["pair_evaluations"][0]["eligibility_status"] == "eligible"
    assert payload["pair_evaluations"][0]["selection_state"] == "selected"
    assert len(payload["ranked_pairs"]) == 1

    loaded = load_combo_yield_candidate_snapshot(
        base=tmp_path,
        run_id="run-1",
        account="lx",
    )
    assert loaded["content_sha256"] == payload["content_sha256"]


def test_combo_yield_snapshot_empty_result_seals_no_candidate(tmp_path: Path) -> None:
    payload = _seal(tmp_path, pairs=False)

    assert payload["opening_status"] == "no_candidate"
    assert payload["ranked_pairs"] == []


def test_current_owner_rejects_legacy_run_before_writing(tmp_path: Path) -> None:
    state_dir = tmp_path / "output_runs" / "run-1" / "accounts" / "lx" / "state"
    state_dir.mkdir(parents=True)
    legacy = state_dir / "candidate_snapshot_manifest.v1.json"
    legacy.write_bytes(b"legacy-manifest-bytes")

    with pytest.raises(
        ComboYieldCandidateSnapshotError,
        match="conflicts or cannot be published",
    ):
        _seal(tmp_path)

    assert legacy.read_bytes() == b"legacy-manifest-bytes"
    assert not (state_dir / COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE).exists()


def test_combo_snapshot_derives_pair_from_legs_and_preserves_real_group(tmp_path: Path) -> None:
    _seal(
        tmp_path,
        pair_overrides={"candidate_pair_id": None, "strategy_group_id": "confirmed-group"},
    )
    loaded = load_combo_yield_candidate_snapshot(base=tmp_path, run_id="run-1", account="lx")
    pair = loaded["ranked_pairs"][0]
    assert pair["candidate_pair_id"] == "combo_yield:NVDA:NVDA_P100:NVDA_C125"
    assert pair["strategy_group_id"] == "confirmed-group"

    with pytest.raises(ComboYieldCandidateSnapshotError, match="pair identity is missing"):
        _seal(
            tmp_path / "incomplete",
            pair_overrides={
                "candidate_pair_id": None,
                "strategy_group_id": "confirmed-group",
                "call_contract_symbol": None,
            },
        )


def test_combo_yield_snapshot_derives_data_unavailable_from_scope(tmp_path: Path) -> None:
    payload = _seal(tmp_path, pairs=False, status="unavailable")
    assert payload["opening_status"] == "data_unavailable"


def test_combo_yield_snapshot_rejects_tampered_payload(tmp_path: Path) -> None:
    _seal(tmp_path)
    path = (
        tmp_path
        / "output_runs"
        / "run-1"
        / "accounts"
        / "lx"
        / "state"
        / COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["ranked_pairs"][0]["net_credit_retention"] = 0.9
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ComboYieldCandidateSnapshotError, match="content hash mismatch"):
        load_combo_yield_candidate_snapshot(
            base=tmp_path,
            run_id="run-1",
            account="lx",
        )


def test_combo_yield_snapshot_rejects_rehashed_wrong_owner(tmp_path: Path) -> None:
    payload = dict(_seal(tmp_path))
    payload["candidate_owner"] = "cc_lp"
    payload["content_sha256"] = canonical_sha256(
        {key: value for key, value in payload.items() if key != "content_sha256"}
    )

    with pytest.raises(ComboYieldCandidateSnapshotError, match="owner mismatch"):
        validate_combo_yield_candidate_snapshot(
            payload,
            expected_run_id="run-1",
            expected_account="lx",
        )


def test_combo_yield_snapshot_rejects_selected_pair_without_evidence(
    tmp_path: Path,
) -> None:
    with pytest.raises(ComboYieldCandidateSnapshotError, match="not eligible"):
        _seal(tmp_path, pairs=False, ranked_pairs=[_pair()])


def test_combo_yield_snapshot_rejects_non_finite_evidence(tmp_path: Path) -> None:
    with pytest.raises(ComboYieldCandidateSnapshotError, match="non-finite"):
        _seal(
            tmp_path,
            pairs=False,
            pair_evaluations=[{**_pair_evaluation(), "put_delta": float("inf")}],
            rank_records=[_rank_record()],
            ranked_pairs=[_pair()],
        )


def test_combo_yield_snapshot_normalizes_pandas_missing_values(tmp_path: Path) -> None:
    payload = _seal(
        tmp_path,
        pair_evaluations=[
            {
                **_pair_evaluation(),
                "spot": pd.NA,
                "expiration": pd.NaT,
            }
        ],
    )

    assert payload["pair_evaluations"][0]["spot"] is None
    assert payload["pair_evaluations"][0]["expiration"] is None


def test_combo_yield_snapshot_rejects_unknown_evidence_type(tmp_path: Path) -> None:
    with pytest.raises(ComboYieldCandidateSnapshotError, match="unsupported type"):
        _seal(tmp_path, pair_evaluations=[{**_pair_evaluation(), "spot": object()}])


def test_combo_yield_snapshot_validates_funding_put_candidate_decision(
    tmp_path: Path,
) -> None:
    payload = _seal(
        tmp_path,
        pairs=False,
        funding_put_decisions=[_funding_put_decision()],
    )

    assert payload["funding_put_decisions"][0]["opening_decision"]["mode"] == "put"


def test_combo_yield_snapshot_rejects_mismatched_funding_put_decision(
    tmp_path: Path,
) -> None:
    decision = _funding_put_decision()
    decision["normalized_input"] = {
        **decision["normalized_input"],
        "contract_symbol": "OTHER",
    }

    with pytest.raises(ComboYieldCandidateSnapshotError, match="input mismatch"):
        _seal(tmp_path, pairs=False, funding_put_decisions=[decision])


def test_combo_yield_snapshot_rejects_funding_put_outside_scope(
    tmp_path: Path,
) -> None:
    normalized = {
        "symbol": "AAPL",
        "contract_symbol": "AAPL_P100",
        "expiration": "2026-08-21",
        "strike": 100.0,
    }
    decision = {
        "normalized_input": normalized,
        "opening_decision": build_candidate_decision(
            mode="put",
            symbol="AAPL",
            contract_symbol="AAPL_P100",
            accepted=False,
            rejects=[],
            normalized_input=normalized,
        ),
    }

    with pytest.raises(ComboYieldCandidateSnapshotError, match="escapes snapshot scope"):
        _seal(tmp_path, pairs=False, funding_put_decisions=[decision])


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        (
            {
                "symbol": "AAPL",
                "candidate_pair_id": "combo_yield:AAPL:AAPL_P100:AAPL_C125",
                "put_contract_symbol": "AAPL_P100",
                "call_contract_symbol": "AAPL_C125",
            },
            "escapes snapshot scope",
        ),
        ({"account": "sy"}, "account identity mismatch"),
        ({"run_id": "run-other"}, "run identity mismatch"),
        ({"candidate_pair_id": "combo_yield:NVDA:WRONG:PAIR"}, "pair identity mismatch"),
    ],
)
def test_combo_yield_snapshot_rejects_pair_evidence_identity_mismatch(
    tmp_path: Path,
    overrides: dict,
    error: str,
) -> None:
    evaluation = {
        **_pair(),
        "diagnostic_scope": "pair",
        "diagnostic_stage": "pair_filter",
        "accepted": False,
        "reject_reasons": "test_rejection",
        **overrides,
    }

    with pytest.raises(ComboYieldCandidateSnapshotError, match=error):
        _seal(tmp_path, pairs=False, pair_evaluations=[evaluation])


def test_combo_yield_snapshot_projections_preserve_sealed_facts(
    tmp_path: Path,
) -> None:
    rejected = {
        **_pair(candidate_pair_id="combo_yield:NVDA:NVDA_P100:NVDA_C130"),
        "call_contract_symbol": "NVDA_C130",
        "diagnostic_scope": "pair",
        "diagnostic_stage": "pair_filter",
        "accepted": False,
        "reject_reasons": "min_net_credit_retention",
    }
    payload = _seal(
        tmp_path,
        funding_put_decisions=[_funding_put_decision()],
        pair_evaluations=[_pair_evaluation(), rejected],
    )

    assert project_combo_yield_candidates(payload) == payload["ranked_pairs"]
    assert project_combo_yield_funding_put_decisions(payload) == payload[
        "funding_put_decisions"
    ]
    assert project_combo_yield_pair_diagnostics(payload) == payload[
        "pair_evaluations"
    ]
    assert project_combo_yield_rank_evidence(payload) == payload["rank_records"]
    assert project_combo_yield_rejections(payload) == [
        item
        for item in payload["pair_evaluations"]
        if item["eligibility_status"] == "rejected"
    ]


def _symbol_combo_bundle(symbol: str, *, retention: float, call_delta: float = 0.20, funding_accepted: bool = True):
    pair = _pair(
        candidate_pair_id=f"combo_yield:{symbol}:{symbol}_P100:{symbol}_C125",
        symbol=symbol,
        put_contract_symbol=f"{symbol}_P100",
        call_contract_symbol=f"{symbol}_C125",
        funding_accepted=funding_accepted,
        net_credit_retention=retention,
        call_delta=call_delta,
    )
    scope = {**_scope(), "symbol": symbol}
    evaluation = {
        **pair,
        "diagnostic_scope": "pair",
        "diagnostic_stage": "pair_filter",
        "accepted": True,
        "reject_reasons": "",
    }
    rank_record = {
        **pair,
        "baseline_rank": 1,
        "shadow_rank": 1,
        "baseline_selected": True,
        "shadow_selected": True,
        "rank_changed": False,
    }
    return scope, pair, evaluation, rank_record


def test_combo_yield_snapshot_ranks_pairs_across_symbols_canonically(tmp_path: Path) -> None:
    bundles = [
        _symbol_combo_bundle("NVDA", retention=0.60),
        _symbol_combo_bundle("MSFT", retention=0.75),
        _symbol_combo_bundle("AAPL", retention=0.90),
        _symbol_combo_bundle("META", retention=0.80),
    ]
    payload = _seal(
        tmp_path,
        scan_statuses=[b[0] for b in bundles],
        ranked_pairs=[b[1] for b in bundles],
        pair_evaluations=[b[2] for b in bundles],
        rank_records=[b[3] for b in bundles],
    )

    assert [row["symbol"] for row in payload["ranked_pairs"]] == [
        "AAPL",
        "META",
        "MSFT",
        "NVDA",
    ]
    loaded = load_combo_yield_candidate_snapshot(base=tmp_path, run_id="run-1", account="lx")
    assert [row["symbol"] for row in loaded["ranked_pairs"]] == [
        "AAPL",
        "META",
        "MSFT",
        "NVDA",
    ]


def test_combo_yield_snapshot_cross_symbol_tie_break_is_input_order_independent(tmp_path: Path) -> None:
    a = _symbol_combo_bundle("AAPL", retention=0.80)
    b = _symbol_combo_bundle("NVDA", retention=0.80)
    (tmp_path / "ab").mkdir()
    (tmp_path / "ba").mkdir()

    first = _seal(
        tmp_path / "ab",
        scan_statuses=[a[0], b[0]],
        ranked_pairs=[a[1], b[1]],
        pair_evaluations=[a[2], b[2]],
        rank_records=[a[3], b[3]],
    )
    second = _seal(
        tmp_path / "ba",
        scan_statuses=[b[0], a[0]],
        ranked_pairs=[b[1], a[1]],
        pair_evaluations=[b[2], a[2]],
        rank_records=[b[3], a[3]],
    )
    assert [row["symbol"] for row in first["ranked_pairs"]] == ["AAPL", "NVDA"]
    assert [row["symbol"] for row in second["ranked_pairs"]] == ["AAPL", "NVDA"]


def test_combo_yield_experience_snapshot_ranks_pairs_across_symbols(tmp_path: Path) -> None:
    bundles = [
        _symbol_combo_bundle("NVDA", retention=0.60),
        _symbol_combo_bundle("AAPL", retention=0.90),
    ]
    payload = _seal(
        tmp_path,
        run_mode={
            "scan_mode": "experience",
            "capacity_source": "demo_scenario",
            "executable": False,
            "account_display_name": "Demo",
        },
        dependencies=[item for item in _dependencies() if item["kind"] in {"required_data", "fx", "earnings_rv"}],
        scan_statuses=[b[0] for b in bundles],
        ranked_pairs=[b[1] for b in bundles],
        pair_evaluations=[b[2] for b in bundles],
        rank_records=[b[3] for b in bundles],
    )
    assert [row["symbol"] for row in payload["ranked_pairs"]] == ["AAPL", "NVDA"]


def test_combo_yield_validator_accepts_historical_unranked_snapshot(tmp_path: Path) -> None:
    bundles = [
        _symbol_combo_bundle("NVDA", retention=0.60),
        _symbol_combo_bundle("AAPL", retention=0.90),
    ]
    payload = dict(
        _seal(
            tmp_path,
            scan_statuses=[b[0] for b in bundles],
            ranked_pairs=[b[1] for b in bundles],
            pair_evaluations=[b[2] for b in bundles],
            rank_records=[b[3] for b in bundles],
        )
    )
    # Simulate a historical sealed v4 file whose ranked_pairs were stored in watchlist order.
    payload["ranked_pairs"] = list(reversed(payload["ranked_pairs"]))
    payload["content_sha256"] = canonical_sha256(
        {key: value for key, value in payload.items() if key != "content_sha256"}
    )
    validate_combo_yield_candidate_snapshot(payload, expected_run_id="run-1", expected_account="lx")
