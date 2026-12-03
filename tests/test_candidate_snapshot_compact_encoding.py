from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from domain.domain.engine import build_candidate_decision
from src.application import cc_lp_candidate_snapshot as cc_lp
from src.application import combo_yield_candidate_snapshot as sp_lc
from src.application.candidate_snapshot_manifest import (
    load_candidate_snapshot_bundle,
    publish_candidate_snapshot_manifest,
)
from src.application.payload_helpers import canonical_json_bytes_lines, readable_json_bytes
from src.application.research.archive_bounded import bounded_pull, restore_batch
from src.application.strategy_scan_status import (
    publish_strategy_scan_status,
    publish_strategy_scan_status_index,
)
from tests.candidate_snapshot_test_support import (
    snapshot_dependency_rows,
    write_historical_cc_lp_snapshot,
    write_historical_combo_yield_snapshot,
)
from tests.test_archive_bounded import limits_file


SEALED_AT = "2026-08-12T01:00:00Z"


def _funding_put_decision() -> dict:
    normalized = {
        "symbol": "NVDA",
        "contract_symbol": "NVDA260821P100",
        "expiration": "2026-08-21",
        "strike": 100.0,
    }
    return {
        "normalized_input": dict(normalized),
        "opening_decision": build_candidate_decision(
            mode="put",
            symbol="NVDA",
            contract_symbol="NVDA260821P100",
            accepted=True,
            normalized_input=normalized,
        ),
    }


def _write_sp_lc(
    base: Path,
    *,
    pairs: bool = True,
    funding_put_decisions: list[dict] | None = None,
    compact_single_funding_input: bool = False,
    pretty: bool = False,
) -> dict:
    pair = {
        "candidate_pair_id": "combo_yield:NVDA:P:C",
        "symbol": "NVDA",
        "put_contract_symbol": "P",
        "call_contract_symbol": "C",
    }
    ranked_pairs = [pair] if pairs else []
    pair_evaluations = (
        [
            {
                **pair,
                "diagnostic_scope": "pair",
                "diagnostic_stage": "pair_filter",
                "accepted": True,
                "reject_reasons": "",
            }
        ]
        if pairs
        else []
    )
    rank_records = (
        [
            {
                **pair,
                "baseline_rank": 1,
                "shadow_rank": 1,
                "baseline_selected": True,
                "shadow_selected": True,
                "rank_changed": False,
            }
        ]
        if pairs
        else []
    )
    return write_historical_combo_yield_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market="us",
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=snapshot_dependency_rows("12345"),
        scan_statuses=[
            {
                "symbol": "NVDA",
                "strategy_mode": "combo_yield",
                "variant": "sp_lc",
                "status": "completed",
                "quote_snapshot_id": "quote-1",
                "quote_receipt_relpath": "quotes/quote-1/receipt.json",
            }
        ],
        funding_put_decisions=funding_put_decisions or [],
        pair_evaluations=pair_evaluations,
        rank_records=rank_records,
        ranked_pairs=ranked_pairs,
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at=SEALED_AT,
        compact_single_funding_input=compact_single_funding_input,
        pretty=pretty,
    )


def _write_cc_lp(
    base: Path,
    *,
    pairs: bool = True,
    pretty: bool = False,
) -> dict:
    pair = {
        "candidate_pair_id": "cc_lp:NVDA:C:P",
        "symbol": "NVDA",
        "call_contract_symbol": "C",
        "put_contract_symbol": "P",
    }
    return write_historical_cc_lp_snapshot(
        base=base,
        run_id="run-1",
        account="lx",
        market="us",
        account_config_sha256="a" * 64,
        strategy_policy_sha256="b" * 64,
        dependencies=snapshot_dependency_rows("12345"),
        scan_statuses=[
            {
                "symbol": "NVDA",
                "strategy_mode": "combo_yield",
                "variant": "cc_lp",
                "status": "completed",
                "quote_snapshot_id": "quote-1",
                "quote_receipt_relpath": "quotes/quote-1/receipt.json",
            }
        ],
        ranked_pairs=[pair] if pairs else [],
        run_mode={"scan_mode": "standard", "executable": True},
        sealed_at=SEALED_AT,
        pretty=pretty,
    )


@pytest.fixture(params=["sp_lc", "cc_lp"])
def owner(request):
    if request.param == "sp_lc":
        return (
            request.param,
            _write_sp_lc,
            sp_lc.load_combo_yield_candidate_snapshot,
            sp_lc.COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE,
            sp_lc.ComboYieldCandidateSnapshotError,
        )
    return (
        request.param,
        _write_cc_lp,
        cc_lp.load_cc_lp_candidate_snapshot,
        cc_lp.CC_LP_CANDIDATE_SNAPSHOT_FILE,
        cc_lp.CcLpCandidateSnapshotError,
    )


@pytest.mark.parametrize("pairs", [True, False])
def test_historical_compact_and_pretty_snapshots_load_identically(tmp_path, owner, pairs):
    _, write_fixture, load, filename, _ = owner
    payload = write_fixture(tmp_path, pairs=pairs, pretty=False)
    path = tmp_path / "output_runs/run-1/accounts/lx/state" / filename
    raw = path.read_bytes()
    assert raw == canonical_json_bytes_lines(payload)
    assert len(raw) < len(readable_json_bytes(payload))
    assert load(base=tmp_path, run_id="run-1", account="lx") == payload

    path.write_bytes(readable_json_bytes(payload))
    assert load(base=tmp_path, run_id="run-1", account="lx") == payload


@pytest.mark.parametrize("failure", ["tampered", "symlink"])
def test_historical_loader_rejects_tampered_or_symlink_snapshot(tmp_path, owner, failure):
    _, write_fixture, load, filename, error = owner
    payload = write_fixture(tmp_path, pretty=True)
    path = tmp_path / "output_runs/run-1/accounts/lx/state" / filename
    if failure == "tampered":
        payload["strategy_policy_sha256"] = "f" * 64
        path.write_bytes(readable_json_bytes(payload))
    elif failure == "symlink":
        original = tmp_path / "original.json"
        path.rename(original)
        path.symlink_to(original)
    with pytest.raises(error):
        load(base=tmp_path, run_id="run-1", account="lx")


def test_compact_snapshot_manifest_and_independent_archive_restore(tmp_path, owner):
    name, write_fixture, load, _filename, _ = owner
    source = tmp_path / "source"
    source.mkdir()
    extra = (
        {"funding_put_decisions": [_funding_put_decision()], "compact_single_funding_input": True}
        if name == "sp_lc"
        else {}
    )
    payload = write_fixture(source, **extra)
    account_dir = source / "output_runs/run-1/accounts/lx"
    publish_strategy_scan_status(
        report_dir=account_dir, run_id="run-1", account="lx", market="US", symbol="NVDA",
        strategy_family="combo_yield", status="completed", candidate_count=1,
        snapshot_id="quote-1", receipt_relpath="quotes/quote-1/receipt.json",
    )
    publish_strategy_scan_status_index(
        report_dir=account_dir, run_id="run-1", account="lx", account_config_sha256="a" * 64,
        run_mode={"scan_mode": "standard", "executable": True},
        expected=[dict(market="US", symbol="NVDA", strategy_family="combo_yield",
                       strategy_mode="combo_yield", candidate_owner=name, account_config_sha256="a" * 64)],
    )
    manifest = publish_candidate_snapshot_manifest(
        base=source, run_id="run-1", account="lx", strategy_policy_sha256="b" * 64,
        sealed_at="2026-08-12T01:00:01Z",
    )
    bundle = load_candidate_snapshot_bundle(base=source, run_id="run-1", account="lx")
    assert bundle["manifest"] == manifest
    run = source / "output_runs/run-1"
    os.utime(run, (1, 1))
    for index in range(200):
        (source / "output_runs" / f"new-{index}").mkdir()
    before = {str(p.relative_to(source)): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    budget = limits_file(tmp_path)
    batch, restored = tmp_path / "batch", tmp_path / "restored"
    copied = bounded_pull(
        repo_root=Path.cwd(), archive_root=batch, source_root=source, run_ids=["run-1"],
        include_logs=False, write=True, limits_file=budget, include_fixed_shared=False,
    )
    assert copied["ok"], copied
    result = restore_batch(archive_root=batch, target=restored, limits_file=budget)
    assert result["ok"], result
    assert result["source_deleted"] is False
    for relative, raw in before.items():
        assert (source / relative).read_bytes() == raw
        assert (restored / relative).read_bytes() == raw
    assert load(base=restored, run_id="run-1", account="lx") == payload
    assert load_candidate_snapshot_bundle(base=restored, run_id="run-1", account="lx") == bundle
    assert bundle["owners"][name] == payload


@pytest.mark.parametrize("pretty", [False, True])
def test_combo_single_input_round_trips_and_rejects_tampered_compact_bytes(tmp_path, pretty):
    logical = _write_sp_lc(
        tmp_path,
        funding_put_decisions=[_funding_put_decision()],
        compact_single_funding_input=True,
        pretty=pretty,
    )
    relative = Path("output_runs/run-1/accounts/lx/state") / sp_lc.COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE
    target = tmp_path / relative
    compact = target.read_bytes()
    raw = json.loads(compact)
    assert raw["storage_encoding"] == "single_funding_input.v1"
    assert "normalized_input" not in raw["funding_put_decisions"][0]
    assert sp_lc.load_combo_yield_candidate_snapshot(base=tmp_path, run_id="run-1", account="lx") == logical

    raw["funding_put_decisions"][0]["opening_decision"]["normalized_input"]["strike"] = 101
    target.write_bytes(canonical_json_bytes_lines(raw))
    with pytest.raises(sp_lc.ComboYieldCandidateSnapshotError):
        sp_lc.load_combo_yield_candidate_snapshot(base=tmp_path, run_id="run-1", account="lx")
