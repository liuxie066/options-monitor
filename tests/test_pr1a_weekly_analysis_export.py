"""Weekly single-account analysis export, artifact integrity, error scoping, distances, and fact table tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from src.application.analysis import (
    ALLOWED_BOUNDARY_PATHS,
    ALLOWED_PROJECTED_REASONS,
    AnalysisExportError,
    DEFAULT_MAX_OUTBOUND_BYTES,
    EXPORT_BUNDLE_SCHEMA_VERSION,
    FACT_TABLE_SCHEMA_VERSION,
    GAP_CODES,
    MAX_ADAPTER_INPUT_TARGET_BYTES,
    SNAPSHOT_SCHEMA_VERSION,
    build_weekly_analysis_request,
    canonical_json_bytes,
    canonical_json_sha256,
    export_weekly_analysis_snapshot,
    load_strict_json_bytes,
    reject_forbidden_literals,
)
from src.application.analysis import weekly_export
from src.application.reports.config_review import CONFIG_REVIEW_SCHEMA_VERSION
from src.application.reports.registry import report_definition
from src.application.reports.runner import ReportRunContext, execute_report
from src.application.reports.store import RUN_SCHEMA_VERSION
from src.application.reports.strike_metrics import (
    EVIDENCE_SCHEMA,
    RULES,
    review_window,
    unavailable_evidence,
)


NOW = datetime(2026, 11, 12, 4, 0, 0, tzinfo=timezone.utc)
END_CUTOFF = NOW - timedelta(minutes=5)
EXPORTED_AT = NOW - timedelta(minutes=2)
MONDAY_COMPLETE = datetime(2026, 11, 8, 16, 0, 0, tzinfo=timezone.utc)  # 2026-11-09 00:00 Asia/Shanghai


def _decision(
    *,
    candidate_id: str,
    symbol: str,
    strategy_mode: str = "put",
    contract_symbol: str = "US.AAPL261120P200000",
    accepted: bool = False,
    rejects: list[dict[str, Any]] | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if rejects is None:
        rejects = (
            []
            if accepted
            else [
                {
                    "reason": "put_strike_above_max" if strategy_mode == "put" else "call_strike_below_min",
                    "stage": "stage1_hard_constraints",
                    "threshold": 200.0,
                }
            ]
        )
    return {
        "candidate_id": candidate_id,
        "symbol": symbol,
        "strategy_mode": strategy_mode,
        "contract_symbol": contract_symbol,
        "normalized_input": policy if policy is not None else {"policy_min_strike": 180.0, "policy_max_strike": 200.0},
        "opening_decision": {"accepted": accepted, "rejects": rejects},
    }


def _snapshot(
    *,
    run_id: str,
    account: str,
    market: str = "US",
    sealed_at_utc: str = "2026-11-10T04:00:00Z",
    decisions: list[dict[str, Any]] | None = None,
    scope_keys: list[list[str]] | None = None,
    universe_status: str = "complete",
    affected_scopes: list[dict[str, str]] | None = None,
    reason_version: int | None = 1,
    source_path: str | None = None,
    content_sha256: str | None = None,
) -> dict[str, Any]:
    decs = decisions if decisions is not None else []
    skeys = scope_keys if scope_keys is not None else sorted({(d["symbol"], d["strategy_mode"]) for d in decs})
    snap: dict[str, Any] = {
        "run_id": run_id,
        "account": account,
        "market": market,
        "sealed_at_utc": sealed_at_utc,
        "scan_mode": "standard",
        "content_sha256": content_sha256 or hashlib.sha256(f"{run_id}:{account}:{market}".encode()).hexdigest(),
        "strike_boundary_reason_codes_version": reason_version,
        "universe": {
            "status": universe_status,
            "affected_scopes": list(affected_scopes or []),
        },
        "scope_keys": [[s, m] for s, m in skeys],
        "candidate_decisions": decs,
    }
    if source_path is not None:
        snap["source_path"] = source_path
    return snap


def _symbol_row(
    *,
    symbol: str,
    market: str = "US",
    price: float | None = 210.0,
    observed_at_utc: str | None = None,
    put_min: float | None = 180.0,
    put_max: float | None = 200.0,
    put_enabled: bool | None = True,
    call_min: float | None = 220.0,
    call_max: float | None = 240.0,
    call_enabled: bool | None = True,
    distances_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sell_put = {
        "configured": True,
        "enabled": put_enabled,
        "min_strike": put_min,
        "max_strike": put_max,
        "min_dte": 14,
        "max_dte": 45,
    }
    sell_call = {
        "configured": True,
        "enabled": call_enabled,
        "min_strike": call_min,
        "max_strike": call_max,
        "min_dte": 14,
        "max_dte": 45,
    }
    price_obs = observed_at_utc if observed_at_utc is not None else (END_CUTOFF - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    return {
        "symbol": symbol,
        "canonical_symbol": symbol,
        "market": market,
        "price": {
            "value": price,
            "observed_at_utc": price_obs if price is not None else None,
            "source_path": "/private/cache/price.json",
        },
        "strategies": {"sell_put": sell_put, "sell_call": sell_call},
        "distances": distances_override,
    }


def _write_source_run(
    runtime_root: Path,
    *,
    source_run_id: str = "20261112T040000Z-config-review",
    market: str = "US",
    now_dt: datetime = NOW,
    symbols: list[dict[str, Any]] | None = None,
    snapshots: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    evidence_override: dict[str, Any] | None = None,
    run_status: str = "succeeded",
    delivery: dict[str, Any] | None = None,
    config_source: str = "runtime",
) -> Path:
    end_dt = now_dt - timedelta(minutes=5) if now_dt == NOW else now_dt
    period = review_window(end_dt)
    report_symbols = symbols if symbols is not None else [_symbol_row(symbol="AAPL", market=market)]
    report_payload = {
        "schema_version": CONFIG_REVIEW_SCHEMA_VERSION,
        "generated_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
        "config_source": config_source,
        "period": period,
        "rules": dict(RULES),
        "markets": [{"market": market, "symbols": report_symbols}],
    }
    if evidence_override is not None:
        evidence_payload = evidence_override
    else:
        evidence_payload = {
            "schema_version": EVIDENCE_SCHEMA,
            "period": period,
            "exported_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
            "source": {"runs_root": str(runtime_root / "output_runs")},
            "snapshots": snapshots if snapshots is not None else [],
            "errors": errors if errors is not None else [],
            "excluded_runs": 0,
        }
    run_dir = runtime_root / "reports" / "config_review" / source_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    report_bytes = json.dumps(report_payload, ensure_ascii=False, indent=2).encode("utf-8")
    evidence_bytes = json.dumps(evidence_payload, ensure_ascii=False, indent=2).encode("utf-8")
    (run_dir / "report.json").write_bytes(report_bytes)
    (run_dir / "candidate_evidence.json").write_bytes(evidence_bytes)
    run_manifest = {
        "schema_version": RUN_SCHEMA_VERSION,
        "report_id": "config_review",
        "run_id": source_run_id,
        "status": run_status,
        "started_at_utc": (now_dt - timedelta(seconds=30)).isoformat().replace("+00:00", "Z"),
        "finished_at_utc": now_dt.isoformat().replace("+00:00", "Z"),
        "delivery": delivery if delivery is not None else {"status": "delivered", "message_id": "msg_001"},
        "artifacts": [
            {
                "name": "report.json",
                "sha256": hashlib.sha256(report_bytes).hexdigest(),
                "bytes": len(report_bytes),
            },
            {
                "name": "candidate_evidence.json",
                "sha256": hashlib.sha256(evidence_bytes).hexdigest(),
                "bytes": len(evidence_bytes),
            },
        ],
    }
    (run_dir / "run.json").write_text(json.dumps(run_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return run_dir


def test_single_account_projection_isolates_other_account_and_omits_real_identifiers(tmp_path: Path) -> None:
    snap_lx = _snapshot(
        run_id="run_lx_01",
        account="lx_real",
        market="US",
        decisions=[
            _decision(
                candidate_id="cand_secret_01",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P205000",
            )
        ],
    )
    snap_other = _snapshot(
        run_id="run_sy_01",
        account="sy_other",
        market="US",
        decisions=[
            _decision(
                candidate_id="cand_other_99",
                symbol="NVDA",
                strategy_mode="put",
                contract_symbol="US.NVDA261120P130000",
            )
        ],
    )
    _write_source_run(
        tmp_path,
        symbols=[_symbol_row(symbol="AAPL"), _symbol_row(symbol="NVDA", price=120.0, put_min=100.0, put_max=110.0, call_min=130.0, call_max=140.0)],
        snapshots=[snap_lx, snap_other],
    )

    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx_real",
        authorized_symbols=["AAPL"],
        known_other_accounts=["sy_other"],
    )

    assert exported.outbound_package["schema_version"] == EXPORT_BUNDLE_SCHEMA_VERSION
    assert exported.outbound_package["fact_table_version"] == FACT_TABLE_SCHEMA_VERSION
    assert exported.snapshot["scope"]["account_alias"] == "account_a"
    assert exported.snapshot["scope"]["market"] == "US"
    assert exported.snapshot["scope"]["schema_version"] == SNAPSHOT_SCHEMA_VERSION
    assert [s["canonical_symbol"] for s in exported.snapshot["symbols"]] == ["AAPL"]
    assert len(exported.snapshot["snapshots"]) == 1
    snap_summary = exported.snapshot["snapshots"][0]
    assert snap_summary["snapshot_ref"] == "snap_001"
    assert "candidate_decisions" not in snap_summary
    assert snap_summary["decision_count"] == 1
    assert snap_summary["rejected_count"] == 1
    assert snap_summary["directional_rejected_count"] == 1

    cand_summary = exported.snapshot["candidate_summary"]
    assert cand_summary["aggregation_mode"] == "compact_host_aggregated"
    assert len(cand_summary["scope_summaries"]) == 1
    scope_summary = cand_summary["scope_summaries"][0]
    assert scope_summary["symbol"] == "AAPL"
    assert scope_summary["strategy_mode"] == "put"
    assert scope_summary["decision_count"] == 1
    assert scope_summary["rejected_count"] == 1
    assert scope_summary["reason_counts"] == {"put_strike_above_max": 1}
    dec = scope_summary["representative_samples"][0]
    assert dec["snapshot_ref"] == "snap_001"
    assert dec["candidate_ref"] == "snap_001:cand_0001"
    assert dec["contract_ref"] == "ctr_0001"
    assert dec["occurrence_count"] == 1
    assert exported.snapshot["rejection_stats"]["coverage"] == "complete"
    assert exported.snapshot["rejection_stats"]["count"] == 1
    assert exported.scope.real_account == "lx_real"
    assert exported.facts

    serialized = json.dumps(exported.outbound_package, ensure_ascii=False)
    for forbidden in ("lx_real", "sy_other", "cand_secret_01", "US.AAPL261120P205000", "/private/cache", "NVDA"):
        assert forbidden not in serialized


def test_real_formal_weekly_report_compatibility_and_zero_mutation(tmp_path: Path) -> None:
    configs_root = tmp_path / "configs"
    configs_root.mkdir()
    (configs_root / "user.hk.json").write_text('{"symbols":[]}', encoding="utf-8")
    (configs_root / "user.us.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {"symbol": "NVDA", "sell_put": {"enabled": True, "min_strike": 90, "max_strike": 100}},
                ]
            }
        ),
        encoding="utf-8",
    )
    prices_file = tmp_path / "prices.json"
    prices_file.write_text(
        json.dumps({"generated_at_utc": END_CUTOFF.isoformat().replace("+00:00", "Z"), "prices": {"NVDA": 115}}),
        encoding="utf-8",
    )
    evidence_file = tmp_path / "evidence.json"
    evidence_file.write_text(
        json.dumps(
            {
                "schema_version": EVIDENCE_SCHEMA,
                "period": review_window(END_CUTOFF),
                "exported_at_utc": EXPORTED_AT.isoformat().replace("+00:00", "Z"),
                "source": {"fixture": True},
                "snapshots": [
                    _snapshot(
                        run_id="scan-formal-1",
                        account="lx",
                        market="US",
                        decisions=[
                            _decision(
                                candidate_id="formal-c1",
                                symbol="NVDA",
                                strategy_mode="put",
                                contract_symbol="US.NVDA261120P100000",
                                rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 100.0}],
                            )
                        ],
                        scope_keys=[["NVDA", "put"]],
                    )
                ],
                "errors": [],
                "excluded_runs": 0,
            }
        ),
        encoding="utf-8",
    )

    runtime_root = tmp_path / "runtime"
    receipt = execute_report(
        report_definition("config_review"),
        ReportRunContext(
            runtime_root=runtime_root,
            configs_root=configs_root,
            prices_file=prices_file,
            candidate_evidence_file=evidence_file,
            now=NOW,
        ),
        command=["om", "report", "run", "config_review", "--no-deliver"],
        deliver=False,
        run_analysis=False,
    )
    run_dir = Path(receipt["run_dir"])
    assert {p.name for p in run_dir.iterdir()} == {"report.json", "candidate_evidence.json", "run.json"}
    raw = json.loads((run_dir / "report.json").read_text())
    assert "conclusion" not in raw and "boundary_assessments" not in raw
    assert receipt["delivery"]["channel"] == "none"
    before_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
    exported = export_weekly_analysis_snapshot(
        runtime_root=runtime_root,
        source_run_id=receipt["run_id"],
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    after_hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
    assert before_hashes == after_hashes
    assert exported.snapshot["scope"]["market"] == "US"
    assert [s["canonical_symbol"] for s in exported.snapshot["symbols"]] == ["NVDA"]
    assert exported.snapshot["rejection_stats"]["count"] == 1


def test_scope_validation_and_unauthorized_snapshot_symbols_rejected(tmp_path: Path) -> None:
    snap_bad_sym = _snapshot(
        run_id="run_01",
        account="lx",
        decisions=[_decision(candidate_id="c1", symbol="NVDA")],
    )
    _write_source_run(
        tmp_path,
        symbols=[_symbol_row(symbol="AAPL"), _symbol_row(symbol="NVDA")],
        snapshots=[snap_bad_sym],
    )

    with pytest.raises(AnalysisExportError) as exc_market:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="JP",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_market.value.code == "INVALID_MARKET"

    with pytest.raises(AnalysisExportError) as exc_alias:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_z",
            real_account="lx",
        )
    assert exc_alias.value.code == "INVALID_ACCOUNT_ALIAS"

    with pytest.raises(AnalysisExportError) as exc_conflict:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
            known_other_accounts=["lx"],
        )
    assert exc_conflict.value.code == "ACCOUNT_SCOPE_CONFLICT"

    with pytest.raises(AnalysisExportError) as exc_unauth:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
            authorized_symbols=["AAPL"],
        )
    assert exc_unauth.value.code == "UNAUTHORIZED_SYMBOL_IN_SNAPSHOT"


def test_source_run_delivery_symlink_and_integrity_checks(tmp_path: Path) -> None:
    run_dir = _write_source_run(tmp_path, delivery={"status": "skipped"})
    with pytest.raises(AnalysisExportError) as exc_deliv:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
            require_delivered=True,
        )
    assert exc_deliv.value.code == "RUN_NOT_DELIVERED"

    # Tamper report.json after run.json hash was sealed
    (run_dir / "report.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc_sha:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_sha.value.code == "RUN_ARTIFACT_SIZE_MISMATCH"

    # Symlinked reports directory rejected
    real_reports = tmp_path / "real_reports"
    real_reports.mkdir()
    alt_root = tmp_path / "alt_runtime"
    alt_root.mkdir(parents=True)
    (alt_root / "reports").symlink_to(real_reports)
    with pytest.raises(AnalysisExportError) as exc_sym:
        export_weekly_analysis_snapshot(
            runtime_root=alt_root,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_sym.value.code == "SYMLINK_REJECTED"


def test_error_scoping_ignores_other_account_and_degrades_own_or_global_errors(tmp_path: Path) -> None:
    snap_lx = _snapshot(
        run_id="run_lx_01",
        account="lx",
        decisions=[_decision(candidate_id="c1", symbol="AAPL")],
    )
    _write_source_run(
        tmp_path,
        snapshots=[snap_lx],
        errors=[
            {
                "reason": "snapshot_unreadable",
                "path": "output_runs/run_sy_99/accounts/sy/state/opening_candidate_snapshot.json",
                "detail": "corrupt sy file",
            }
        ],
    )
    clean_export = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
        known_other_accounts=["sy"],
    )
    assert clean_export.snapshot["rejection_stats"]["coverage"] == "complete"
    assert "account_snapshot_error" not in clean_export.snapshot["gaps"]

    # Own-account error degrades to partial/unavailable without leaking path or detail
    _write_source_run(
        tmp_path,
        snapshots=[snap_lx],
        errors=[
            {
                "reason": "snapshot_unreadable",
                "path": "output_runs/run_lx_99/accounts/lx/state/opening_candidate_snapshot.json",
                "detail": "/secret/path/trace",
            }
        ],
    )
    degraded = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
        known_other_accounts=["sy"],
    )
    assert "account_snapshot_error" in degraded.snapshot["gaps"]
    assert "/secret/path/trace" not in json.dumps(degraded.outbound_package)

    # Valid unavailable evidence produces restricted export
    _write_source_run(
        tmp_path,
        evidence_override=unavailable_evidence(END_CUTOFF, "candidate_evidence_unavailable"),
    )
    unavail = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert unavail.snapshot["rejection_stats"]["coverage"] == "unavailable"
    assert "coverage_unavailable" in unavail.snapshot["gaps"]
    assert set(unavail.snapshot["gaps"]).issubset(GAP_CODES)


def test_complete_calendar_week_distances_fact_lineage_and_formal_non_numeric_thresholds(tmp_path: Path) -> None:
    snap_lx = _snapshot(
        run_id="run_mon",
        account="lx",
        sealed_at_utc="2026-11-05T04:00:00Z",
        decisions=[
            _decision(
                candidate_id="c_dir",
                symbol="AAPL",
                strategy_mode="put",
                rejects=[
                    {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0},
                    {
                        "reason": "risk_earnings_event",
                        "stage": "stage3_risk_filter",
                        "threshold": "no pending event within six calendar days of expiration",
                    },
                ],
            )
        ],
    )
    _write_source_run(
        tmp_path,
        now_dt=MONDAY_COMPLETE,
        symbols=[_symbol_row(symbol="AAPL", observed_at_utc="2026-11-08T15:50:00Z")],
        snapshots=[snap_lx],
    )
    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert exported.snapshot["period"]["window_kind"] == "complete_calendar_week"
    assert exported.snapshot["period"]["complete_week"] is True
    assert "candidate_decisions" not in exported.snapshot["snapshots"][0]
    scope_summary = exported.snapshot["candidate_summary"]["scope_summaries"][0]
    assert scope_summary["reason_counts"] == {"other": 1, "put_strike_above_max": 1}
    rejects = scope_summary["representative_samples"][0]["rejects"]
    assert [r["reason"] for r in rejects] == ["put_strike_above_max", "other"]
    assert all(r["reason"] in ALLOWED_PROJECTED_REASONS for r in rejects)
    assert rejects[1]["threshold"] is None

    # Fact table links distances back to spot_price & config_boundary facts
    fact_ids = {f["fact_id"] for f in exported.facts}
    dist_facts = [f for f in exported.facts if f["semantic_kind"] == "distance_pct"]
    assert len(dist_facts) == len(ALLOWED_BOUNDARY_PATHS)
    for df in dist_facts:
        assert df["depends_on"]
        assert set(df["depends_on"]).issubset(fact_ids)


def test_directional_mismatch_microseconds_and_strict_json_guards(tmp_path: Path) -> None:
    # Microseconds in generated_at_utc are accepted cleanly
    now_micro = NOW.replace(microsecond=123456)
    _write_source_run(tmp_path, now_dt=now_micro)
    ok_exp = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert ok_exp.snapshot["generated_at_utc"].endswith("Z")

    # Directional reason mismatch (call_strike_below_min on put mode) fails closed
    bad_dir_snap = _snapshot(
        run_id="run_bad_dir",
        account="lx",
        decisions=[
            _decision(
                candidate_id="c_bad",
                symbol="AAPL",
                strategy_mode="put",
                rejects=[{"reason": "call_strike_below_min", "stage": "stage1_hard_constraints", "threshold": 220.0}],
            )
        ],
    )
    _write_source_run(tmp_path, snapshots=[bad_dir_snap])
    with pytest.raises(AnalysisExportError) as exc_dir:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_dir.value.code == "EVIDENCE_DIRECTION_MISMATCH"

    # Strict JSON rejects duplicate keys and non-finite floats
    with pytest.raises(AnalysisExportError) as exc_dup:
        load_strict_json_bytes(b'{"a": 1, "a": 2}', label="dup")
    assert exc_dup.value.code == "DUPLICATE_JSON_KEY"

    with pytest.raises(AnalysisExportError) as exc_inf:
        load_strict_json_bytes(b'{"x": 1e999}', label="inf")
    assert exc_inf.value.code == "NON_FINITE_JSON_NUMBER"

    # Lightweight literal guard blocks real account label leaks
    reject_forbidden_literals({"summary": "account_a AAPL put review"}, ["lx_real_secret"])
    with pytest.raises(AnalysisExportError) as exc_lit:
        reject_forbidden_literals({"summary": "account lx_real_secret review"}, ["lx_real_secret"])
    assert exc_lit.value.code == "EGRESS_FORBIDDEN_LITERAL"


def test_evidence_and_report_artifact_size_limits_unpatched_defaults(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert weekly_export.MAX_ARTIFACT_BYTES == 64 * 1024 * 1024
    assert weekly_export.MAX_EVIDENCE_ARTIFACT_BYTES == 256 * 1024 * 1024

    run_dir = _write_source_run(tmp_path)
    observed_limits: dict[str, int | None] = {}
    real_read = weekly_export.read_regular_file_bytes_nofollow

    def _spy_read(path: Path, *, label: str, max_bytes: int | None = None) -> bytes:
        observed_limits[label] = max_bytes
        return real_read(path, label=label, max_bytes=max_bytes)

    monkeypatch.setattr(weekly_export, "read_regular_file_bytes_nofollow", _spy_read)
    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert exported.snapshot["scope"]["market"] == "US"
    assert observed_limits == {
        "run.json": 64 * 1024 * 1024,
        "report.json": 64 * 1024 * 1024,
        "candidate_evidence.json": 256 * 1024 * 1024,
    }
    monkeypatch.undo()

    # Lightweight fstat size override verifying unpatched 64 MiB / 256 MiB gates without writing huge files
    evidence_stat = (run_dir / "candidate_evidence.json").stat()
    report_stat = (run_dir / "report.json").stat()
    real_fstat = os.fstat
    override_sizes: dict[tuple[int, int], int] = {}

    def _fake_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        key = (st.st_dev, st.st_ino)
        if key in override_sizes:
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    override_sizes[key],
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    monkeypatch.setattr(os, "fstat", _fake_fstat)

    # candidate_evidence.json above 64 MiB (e.g. ~131.5 MiB observed in production) and at 256 MiB passes
    for allowed_size in (64 * 1024 * 1024 + 1, 137_854_448, 256 * 1024 * 1024):
        override_sizes.clear()
        override_sizes[(evidence_stat.st_dev, evidence_stat.st_ino)] = allowed_size
        ok_exp = export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
        assert ok_exp.snapshot["scope"]["market"] == "US"

    # candidate_evidence.json strictly above 256 MiB fails closed with FILE_TOO_LARGE
    override_sizes.clear()
    override_sizes[(evidence_stat.st_dev, evidence_stat.st_ino)] = 256 * 1024 * 1024 + 1
    with pytest.raises(AnalysisExportError) as exc_ev_too_large:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_ev_too_large.value.code == "FILE_TOO_LARGE"
    assert "candidate_evidence.json" in str(exc_ev_too_large.value)

    # report.json remains strictly bounded by 64 MiB (MAX_ARTIFACT_BYTES)
    override_sizes.clear()
    override_sizes[(report_stat.st_dev, report_stat.st_ino)] = 64 * 1024 * 1024 + 1
    with pytest.raises(AnalysisExportError) as exc_rep_too_large:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_rep_too_large.value.code == "FILE_TOO_LARGE"
    assert "report.json" in str(exc_rep_too_large.value)


def test_evidence_and_report_size_limits_real_bytes_enforcement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Build a run whose candidate_evidence.json is strictly larger than report.json and run.json
    snap_lx = _snapshot(
        run_id="run_size_01",
        account="lx",
        market="US",
        decisions=[
            _decision(candidate_id=f"cand_{idx:03d}", symbol="AAPL")
            for idx in range(12)
        ],
    )
    run_dir = _write_source_run(tmp_path, snapshots=[snap_lx])
    run_size = (run_dir / "run.json").stat().st_size
    report_size = (run_dir / "report.json").stat().st_size
    evidence_size = (run_dir / "candidate_evidence.json").stat().st_size
    assert evidence_size > max(run_size, report_size)

    # candidate_evidence.json exceeds MAX_ARTIFACT_BYTES but is within MAX_EVIDENCE_ARTIFACT_BYTES -> passes
    artifact_cap = max(run_size, report_size)
    monkeypatch.setattr(weekly_export, "MAX_ARTIFACT_BYTES", artifact_cap)
    monkeypatch.setattr(weekly_export, "MAX_EVIDENCE_ARTIFACT_BYTES", evidence_size)
    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert exported.snapshot["rejection_stats"]["count"] == 12

    # candidate_evidence.json exceeding MAX_EVIDENCE_ARTIFACT_BYTES by 1 byte -> FILE_TOO_LARGE
    monkeypatch.setattr(weekly_export, "MAX_EVIDENCE_ARTIFACT_BYTES", evidence_size - 1)
    with pytest.raises(AnalysisExportError) as exc_ev:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_ev.value.code == "FILE_TOO_LARGE"
    assert "candidate_evidence.json" in str(exc_ev.value)

    # report.json exceeding MAX_ARTIFACT_BYTES by 1 byte (even when evidence cap is large) -> FILE_TOO_LARGE
    monkeypatch.setattr(weekly_export, "MAX_ARTIFACT_BYTES", report_size - 1)
    monkeypatch.setattr(weekly_export, "MAX_EVIDENCE_ARTIFACT_BYTES", evidence_size * 4)
    with pytest.raises(AnalysisExportError) as exc_rep:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
        )
    assert exc_rep.value.code == "FILE_TOO_LARGE"
    assert "report.json" in str(exc_rep.value)


def test_high_volume_production_scale_compact_aggregation_and_byte_budget(tmp_path: Path) -> None:
    """Simulate ECS production scale: 60 scans x 10 symbols x 2 modes x 25 contracts (~12 MiB raw)."""
    symbols_list = ["AAPL", "AMD", "AMZN", "AVGO", "GOOGL", "META", "MSFT", "NFLX", "NVDA", "TSLA"]
    symbol_rows = [
        _symbol_row(
            symbol=sym,
            market="US",
            price=210.0 + idx * 5.0,
            put_min=180.0 + idx * 5.0,
            put_max=200.0 + idx * 5.0,
            call_min=220.0 + idx * 5.0,
            call_max=240.0 + idx * 5.0,
        )
        for idx, sym in enumerate(symbols_list)
    ]

    snapshots: list[dict[str, Any]] = []
    expected_direction_counts = {
        "put_strike_below_min": 0,
        "put_strike_above_max": 0,
        "call_strike_below_min": 0,
        "call_strike_above_max": 0,
    }
    expected_scope_counts: dict[tuple[str, str], dict[str, Any]] = {}
    expected_total_decisions = 0
    expected_directional_total = 0
    expected_strike_only_total = 0
    expected_directional_contracts: set[tuple[str, str, str, str]] = set()

    base_seal = datetime(2026, 11, 9, 1, 0, 0, tzinfo=timezone.utc)
    contracts_per_scope = 25
    scan_count = 60

    for scan_idx in range(scan_count):
        sealed_iso = (base_seal + timedelta(hours=scan_idx)).isoformat().replace("+00:00", "Z")
        own_decisions: list[dict[str, Any]] = []
        scope_keys: list[list[str]] = []

        for s_idx, sym in enumerate(symbols_list):
            p_min = 180.0 + s_idx * 5.0
            p_max = 200.0 + s_idx * 5.0
            c_min = 220.0 + s_idx * 5.0
            c_max = 240.0 + s_idx * 5.0
            for mode in ("put", "call"):
                scope_keys.append([sym, mode])
                sc = expected_scope_counts.setdefault(
                    (sym, mode),
                    {
                        "decision_count": 0,
                        "accepted_count": 0,
                        "rejected_count": 0,
                        "directional_rejected_count": 0,
                        "strike_only_rejected_count": 0,
                        "reason_counts": {},
                        "stage_counts": {},
                        "contracts": set(),
                    },
                )
                for c_idx in range(contracts_per_scope):
                    opt_letter = "P" if mode == "put" else "C"
                    strike_int = int((p_min if mode == "put" else c_min) + c_idx)
                    contract_sym = f"US.{sym}261120{opt_letter}{strike_int:06d}"
                    cand_id = f"cand_{scan_idx:02d}_{sym}_{mode}_{c_idx:02d}"
                    bucket = c_idx % 5
                    if bucket == 0:
                        accepted = True
                        rejects: list[dict[str, Any]] = []
                    elif bucket == 1:
                        accepted = False
                        dir_reason = "put_strike_above_max" if mode == "put" else "call_strike_below_min"
                        thr = p_max if mode == "put" else c_min
                        rejects = [{"reason": dir_reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                    elif bucket == 2:
                        accepted = False
                        dir_reason = "put_strike_below_min" if mode == "put" else "call_strike_above_max"
                        thr = p_min if mode == "put" else c_max
                        rejects = [
                            {"reason": dir_reason, "stage": "stage1_hard_constraints", "threshold": thr},
                            {
                                "reason": "risk_earnings_event",
                                "stage": "stage3_risk_filter",
                                "threshold": "no pending event within six calendar days of expiration",
                            },
                        ]
                    elif bucket == 3:
                        accepted = False
                        dir_reason = "put_strike_above_max" if mode == "put" else "call_strike_below_min"
                        thr = p_max if mode == "put" else c_min
                        rejects = [{"reason": dir_reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                    else:
                        accepted = False
                        rejects = [{"reason": "spread_too_wide", "stage": "stage1_hard_constraints", "threshold": 0.2}]

                    own_decisions.append(
                        _decision(
                            candidate_id=cand_id,
                            symbol=sym,
                            strategy_mode=mode,
                            contract_symbol=contract_sym,
                            accepted=accepted,
                            rejects=rejects,
                            policy={
                                "policy_min_strike": p_min if mode == "put" else c_min,
                                "policy_max_strike": p_max if mode == "put" else c_max,
                            },
                        )
                    )

                    expected_total_decisions += 1
                    sc["decision_count"] += 1
                    sc["contracts"].add(contract_sym)
                    if accepted:
                        sc["accepted_count"] += 1
                    else:
                        sc["rejected_count"] += 1
                        proj_reasons = set()
                        proj_stages = set()
                        for r in rejects:
                            rr = r["reason"]
                            pr = rr if rr in expected_direction_counts else "other"
                            proj_reasons.add(pr)
                            proj_stages.add(r["stage"])
                        for pr in proj_reasons:
                            sc["reason_counts"][pr] = sc["reason_counts"].get(pr, 0) + 1
                        for ps in proj_stages:
                            sc["stage_counts"][ps] = sc["stage_counts"].get(ps, 0) + 1
                        dirs_hit = proj_reasons & expected_direction_counts.keys()
                        if dirs_hit:
                            expected_directional_total += 1
                            sc["directional_rejected_count"] += 1
                            expected_directional_contracts.add(("US", sym, mode, contract_sym))
                            for d_code in dirs_hit:
                                expected_direction_counts[d_code] += 1
                            if not (proj_reasons - expected_direction_counts.keys()):
                                expected_strike_only_total += 1
                                sc["strike_only_rejected_count"] += 1

        snapshots.append(
            _snapshot(
                run_id=f"run_prod_lx_{scan_idx:03d}",
                account="lx_prod_secret",
                market="US",
                sealed_at_utc=sealed_iso,
                decisions=own_decisions,
                scope_keys=scope_keys,
            )
        )

    # Also include another account's snapshots to assert strict cross-account isolation at scale.
    snapshots.append(
        _snapshot(
            run_id="run_prod_sy_001",
            account="sy_secret_acct",
            market="US",
            sealed_at_utc=base_seal.isoformat().replace("+00:00", "Z"),
            decisions=[
                _decision(
                    candidate_id="sy_cand_secret_1",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P199000",
                )
            ],
        )
    )

    run_dir = _write_source_run(tmp_path, symbols=symbol_rows, snapshots=snapshots)
    raw_evidence_bytes = (run_dir / "candidate_evidence.json").stat().st_size
    assert raw_evidence_bytes >= 8 * 1024 * 1024, f"expected multi-MB raw evidence, got {raw_evidence_bytes}"

    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx_prod_secret",
        known_other_accounts=["sy_secret_acct"],
    )
    exported_repeat = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx_prod_secret",
        known_other_accounts=["sy_secret_acct"],
    )

    # 1. Exact determinism
    outbound_bytes = canonical_json_bytes(exported.outbound_package)
    assert exported.snapshot_sha256 == exported_repeat.snapshot_sha256
    assert outbound_bytes == canonical_json_bytes(exported_repeat.outbound_package)

    # 2. Strict byte budgets (outbound_package <= 88 KiB, full live_runtime adapter request <= 96 KiB)
    assert len(outbound_bytes) <= DEFAULT_MAX_OUTBOUND_BYTES
    task_req = build_weekly_analysis_request(
        exported=exported,
        run_id="0123456789abcdef0123456789abcdef",
        real_account_labels=("lx_prod_secret", "sy_secret_acct"),
    )
    adapter_input_bytes = canonical_json_bytes(task_req.input_payload)
    assert len(adapter_input_bytes) <= MAX_ADAPTER_INPUT_TARGET_BYTES
    assert len(adapter_input_bytes) <= 96 * 1024

    # 3. Never inline candidate_decisions in snapshots[]
    for snap_entry in exported.snapshot["snapshots"]:
        assert "candidate_decisions" not in snap_entry

    # 4. 100% exact reconciliation of rejection_stats, snapshot_timeline, scope_summaries, and fact_table
    rstats = exported.snapshot["rejection_stats"]
    assert rstats["coverage"] == "complete"
    assert rstats["snapshot_count"] == scan_count
    assert rstats["decision_count"] == expected_total_decisions == 30_000
    assert rstats["count"] == expected_directional_total
    assert rstats["observed_count"] == expected_directional_total
    assert rstats["strike_only_count"] == expected_strike_only_total
    assert rstats["unique_contracts"] == len(expected_directional_contracts)
    assert rstats["direction_counts"] == expected_direction_counts
    assert rstats["observed_direction_counts"] == expected_direction_counts

    timeline = exported.snapshot["snapshot_timeline"]
    assert timeline["total_snapshots"] == scan_count
    assert timeline["complete_snapshots"] == scan_count
    assert timeline["partial_snapshots"] == 0
    assert timeline["total_decisions"] == expected_total_decisions
    assert timeline["total_directional_rejected"] == expected_directional_total

    summaries_by_key = {
        (item["symbol"], item["strategy_mode"]): item
        for item in exported.snapshot["candidate_summary"]["scope_summaries"]
    }
    assert set(summaries_by_key.keys()) == set(expected_scope_counts.keys())
    for key, exp in expected_scope_counts.items():
        actual = summaries_by_key[key]
        assert actual["snapshot_count"] == scan_count
        assert actual["partial_snapshot_count"] == 0
        assert actual["decision_count"] == exp["decision_count"]
        assert actual["accepted_count"] == exp["accepted_count"]
        assert actual["rejected_count"] == exp["rejected_count"]
        assert actual["directional_rejected_count"] == exp["directional_rejected_count"]
        assert actual["strike_only_rejected_count"] == exp["strike_only_rejected_count"]
        assert actual["unique_contracts"] == len(exp["contracts"])
        assert actual["reason_counts"] == exp["reason_counts"]
        assert actual["stage_counts"] == exp["stage_counts"]
        assert actual["policy_boundaries"]
        assert actual["reject_thresholds"]
        assert "other" not in actual["reject_thresholds"]
        assert actual["representative_samples"]
        for sample in actual["representative_samples"]:
            assert sample["contract_ref"].startswith("ctr_")
            assert sample["occurrence_count"] == scan_count

    # Fact table retains all 10 symbols' prices, boundaries, distances (with lineage), and rejection_stats
    fact_by_field = {f["field"]: f for f in exported.facts}
    fact_ids = {f["fact_id"] for f in exported.facts}
    assert fact_by_field["rejection_stats.decision_count"]["value"] == expected_total_decisions
    assert fact_by_field["rejection_stats.count"]["value"] == expected_directional_total
    assert fact_by_field["rejection_stats.strike_only_count"]["value"] == expected_strike_only_total
    for d_code, d_val in expected_direction_counts.items():
        assert fact_by_field[f"rejection_stats.direction_counts.{d_code}"]["value"] == d_val
    dist_facts = [f for f in exported.facts if f["semantic_kind"] == "distance_pct"]
    assert len(dist_facts) == len(symbols_list) * len(ALLOWED_BOUNDARY_PATHS)
    for df in dist_facts:
        assert df["depends_on"]
        assert set(df["depends_on"]).issubset(fact_ids)

    # 5. Zero leakage of real accounts, raw contract symbols, candidate_ids, run_ids, or private paths
    reject_forbidden_literals(exported.outbound_package, ["lx_prod_secret", "sy_secret_acct"])
    serialized = outbound_bytes.decode("utf-8")
    for forbidden in (
        "lx_prod_secret",
        "sy_secret_acct",
        "run_prod_lx_",
        "run_prod_sy_",
        "cand_00_AAPL",
        "sy_cand_secret_1",
        "US.AAPL261120P",
        "/private/cache",
    ):
        assert forbidden not in serialized


def test_progressive_compaction_ladder_preserves_core_structures_and_fails_closed(tmp_path: Path) -> None:
    """Verify deterministic compaction steps shrink samples/snapshots without dropping gaps or core stats."""
    base_seal = datetime(2026, 11, 9, 1, 0, 0, tzinfo=timezone.utc)
    snapshots: list[dict[str, Any]] = []
    for s_idx in range(12):
        sealed_iso = (base_seal + timedelta(hours=s_idx)).isoformat().replace("+00:00", "Z")
        decs = [
            _decision(
                candidate_id=f"c_{s_idx}_{c_idx}",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol=f"US.AAPL261120P{190 + c_idx:03d}000",
                accepted=(c_idx == 0),
                rejects=(
                    []
                    if c_idx == 0
                    else (
                        [{"reason": "custom_unknown_reason_xyz", "stage": "stage3_risk_filter", "threshold": None}]
                        if (s_idx == 5 and c_idx == 4)
                        else [{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}]
                    )
                ),
            )
            for c_idx in range(6)
        ]
        is_partial = s_idx == 4
        snapshots.append(
            _snapshot(
                run_id=f"run_cmp_{s_idx:02d}",
                account="lx",
                market="US",
                sealed_at_utc=sealed_iso,
                decisions=decs,
                universe_status="partial" if is_partial else "complete",
                affected_scopes=[{"symbol": "AAPL", "strategy_mode": "put"}] if is_partial else [],
            )
        )

    _write_source_run(tmp_path, symbols=[_symbol_row(symbol="AAPL")], snapshots=snapshots)

    full_exp = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    full_size = len(canonical_json_bytes(full_exp.outbound_package))
    assert full_exp.snapshot["candidate_summary"]["compaction"]["level"] == 0
    assert full_exp.snapshot["candidate_summary"]["compaction"]["snapshots_mode"] == "full"
    assert len(full_exp.snapshot["snapshots"]) == 12

    # Tight budget forces timeline_rollup + sample reduction while keeping partial snapshot, gaps, facts, and counts.
    tight_budget = full_size - 2200
    compacted_exp = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
        max_outbound_bytes=tight_budget,
    )
    compacted_bytes = canonical_json_bytes(compacted_exp.outbound_package)
    assert len(compacted_bytes) <= tight_budget
    comp = compacted_exp.snapshot["candidate_summary"]["compaction"]
    assert comp["compacted"] is True
    assert comp["level"] >= 1
    assert comp["snapshots_mode"] in {"timeline_rollup", "summary_only"}
    assert comp["samples_truncated"] is True

    # Core structures & host-side gaps remain 100% intact across compaction levels.
    assert compacted_exp.snapshot["symbols"] == full_exp.snapshot["symbols"]
    assert compacted_exp.snapshot["rejection_stats"] == full_exp.snapshot["rejection_stats"]
    assert compacted_exp.facts == full_exp.facts
    assert compacted_exp.snapshot["gaps"] == full_exp.snapshot["gaps"]
    assert "partial_universe" in compacted_exp.snapshot["gaps"]
    assert "unknown_reject_reason" in compacted_exp.snapshot["gaps"]
    assert compacted_exp.snapshot["snapshot_timeline"] == full_exp.snapshot["snapshot_timeline"]
    if comp["snapshots_mode"] == "timeline_rollup":
        assert any(s["universe"]["status"] == "partial" for s in compacted_exp.snapshot["snapshots"])
    assert (
        compacted_exp.snapshot["candidate_summary"]["scope_summaries"][0]["reason_counts"]
        == full_exp.snapshot["candidate_summary"]["scope_summaries"][0]["reason_counts"]
    )

    # Impossible tiny budget fails closed rather than silently corrupting symbols/facts/rejection_stats/gaps.
    with pytest.raises(AnalysisExportError) as exc_budget:
        export_weekly_analysis_snapshot(
            runtime_root=tmp_path,
            source_run_id="20261112T040000Z-config-review",
            market="US",
            account_alias="account_a",
            real_account="lx",
            max_outbound_bytes=512,
        )
    assert exc_budget.value.code == "OUTBOUND_PACKAGE_TOO_LARGE"


def test_reject_thresholds_excludes_other_mixed_unit_reasons(tmp_path: Path) -> None:
    """[F2] Non-strike 'other' reasons have incompatible units and must never be aggregated in reject_thresholds."""
    snap = _snapshot(
        run_id="run_f2_01",
        account="lx",
        market="US",
        decisions=[
            _decision(
                candidate_id="c_dir_high",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P205000",
                rejects=[
                    {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0},
                    {"reason": "spread_too_wide", "stage": "stage1_hard_constraints", "threshold": 0.2},
                ],
            ),
            _decision(
                candidate_id="c_dir_low",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P175000",
                rejects=[
                    {"reason": "put_strike_below_min", "stage": "stage1_hard_constraints", "threshold": 180.0},
                    {"reason": "min_open_interest", "stage": "stage1_hard_constraints", "threshold": 50},
                ],
            ),
            _decision(
                candidate_id="c_other_only",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P190000",
                rejects=[
                    {"reason": "max_abs_delta", "stage": "stage2_delta_filter", "threshold": 0.35},
                    {"reason": "min_net_premium_cny", "stage": "stage3_risk_filter", "threshold": 50.0},
                ],
            ),
            _decision(
                candidate_id="c_hard_strike",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P195000",
                rejects=[
                    {"reason": "hard_strike", "stage": "stage1_hard_constraints", "threshold": 195.0},
                ],
            ),
        ],
    )
    _write_source_run(tmp_path, symbols=[_symbol_row(symbol="AAPL")], snapshots=[snap])

    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    scope_summary = exported.snapshot["candidate_summary"]["scope_summaries"][0]
    assert scope_summary["reason_counts"]["other"] == 3
    thresholds = scope_summary["reject_thresholds"]
    assert "other" not in thresholds
    assert thresholds == {
        "hard_strike": {"min": 195.0, "max": 195.0, "latest": 195.0},
        "put_strike_above_max": {"min": 200.0, "max": 200.0, "latest": 200.0},
        "put_strike_below_min": {"min": 180.0, "max": 180.0, "latest": 180.0},
    }


def test_high_volume_20_symbols_with_dte_and_full_policy_keys_stays_within_budget(tmp_path: Path) -> None:
    """[F1] 60 scans x 20 symbols x 2 modes x 25 contracts with full DTE and all 6 policy_* keys stays <= 88/96 KiB."""
    symbols_list = [
        "AAPL", "AMD", "AMZN", "AVGO", "COST",
        "CRM", "GOOGL", "INTC", "JPM", "KO",
        "LLY", "META", "MSFT", "NFLX", "NVDA",
        "ORCL", "PLTR", "QCOM", "TSLA", "TSM",
    ]
    symbol_rows = [
        _symbol_row(
            symbol=sym,
            market="US",
            price=210.0 + idx * 5.0,
            put_min=180.0 + idx * 5.0,
            put_max=200.0 + idx * 5.0,
            call_min=220.0 + idx * 5.0,
            call_max=240.0 + idx * 5.0,
        )
        for idx, sym in enumerate(symbols_list)
    ]

    snapshots: list[dict[str, Any]] = []
    expected_direction_counts = {
        "put_strike_below_min": 0,
        "put_strike_above_max": 0,
        "call_strike_below_min": 0,
        "call_strike_above_max": 0,
    }
    expected_scope_reasons: dict[tuple[str, str], dict[str, int]] = {}
    expected_directional_total = 0
    expected_strike_only_total = 0

    base_seal = datetime(2026, 11, 9, 1, 0, 0, tzinfo=timezone.utc)
    scan_count = 60
    contracts_per_scope = 25

    for scan_idx in range(scan_count):
        sealed_iso = (base_seal + timedelta(hours=scan_idx)).isoformat().replace("+00:00", "Z")
        own_decisions: list[dict[str, Any]] = []
        scope_keys: list[list[str]] = []

        for s_idx, sym in enumerate(symbols_list):
            p_min, p_max = 180.0 + s_idx * 5.0, 200.0 + s_idx * 5.0
            c_min, c_max = 220.0 + s_idx * 5.0, 240.0 + s_idx * 5.0
            full_policy = {
                "policy_min_strike": p_min,
                "policy_max_strike": p_max,
                "policy_put_min_strike": p_min,
                "policy_put_max_strike": p_max,
                "policy_call_min_strike": c_min,
                "policy_call_max_strike": c_max,
            }
            for mode in ("put", "call"):
                scope_keys.append([sym, mode])
                rc = expected_scope_reasons.setdefault((sym, mode), {})
                for c_idx in range(contracts_per_scope):
                    opt_letter = "P" if mode == "put" else "C"
                    strike_int = int((p_min if mode == "put" else c_min) + c_idx)
                    contract_sym = f"US.{sym}261120{opt_letter}{strike_int:06d}"
                    bucket = c_idx % 5
                    if bucket == 0:
                        accepted = True
                        rejects: list[dict[str, Any]] = []
                    elif bucket in (1, 3):
                        accepted = False
                        dir_reason = "put_strike_above_max" if mode == "put" else "call_strike_below_min"
                        thr = p_max if mode == "put" else c_min
                        rejects = [{"reason": dir_reason, "stage": "stage1_hard_constraints", "threshold": thr}]
                        rc[dir_reason] = rc.get(dir_reason, 0) + 1
                        expected_direction_counts[dir_reason] += 1
                        expected_directional_total += 1
                        expected_strike_only_total += 1
                    elif bucket == 2:
                        accepted = False
                        dir_reason = "put_strike_below_min" if mode == "put" else "call_strike_above_max"
                        thr = p_min if mode == "put" else c_max
                        rejects = [
                            {"reason": dir_reason, "stage": "stage1_hard_constraints", "threshold": thr},
                            {"reason": "spread_too_wide", "stage": "stage1_hard_constraints", "threshold": 0.25},
                        ]
                        rc[dir_reason] = rc.get(dir_reason, 0) + 1
                        rc["other"] = rc.get("other", 0) + 1
                        expected_direction_counts[dir_reason] += 1
                        expected_directional_total += 1
                    else:
                        accepted = False
                        rejects = [{"reason": "min_open_interest", "stage": "stage1_hard_constraints", "threshold": 50}]
                        rc["other"] = rc.get("other", 0) + 1

                    own_decisions.append(
                        _decision(
                            candidate_id=f"hv20_{scan_idx:02d}_{sym}_{mode}_{c_idx:02d}",
                            symbol=sym,
                            strategy_mode=mode,
                            contract_symbol=contract_sym,
                            accepted=accepted,
                            rejects=rejects,
                            policy=full_policy,
                        )
                    )

        snapshots.append(
            _snapshot(
                run_id=f"run_hv20_{scan_idx:03d}",
                account="lx_hv20_secret",
                market="US",
                sealed_at_utc=sealed_iso,
                decisions=own_decisions,
                scope_keys=scope_keys,
            )
        )

    run_dir = _write_source_run(tmp_path, symbols=symbol_rows, snapshots=snapshots)
    raw_evidence_bytes = (run_dir / "candidate_evidence.json").stat().st_size
    assert raw_evidence_bytes >= 20 * 1024 * 1024

    exported = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx_hv20_secret",
    )
    exported_repeat = export_weekly_analysis_snapshot(
        runtime_root=tmp_path,
        source_run_id="20261112T040000Z-config-review",
        market="US",
        account_alias="account_a",
        real_account="lx_hv20_secret",
    )

    outbound_bytes = canonical_json_bytes(exported.outbound_package)
    assert len(outbound_bytes) <= DEFAULT_MAX_OUTBOUND_BYTES
    task_req = build_weekly_analysis_request(
        exported=exported,
        run_id="0123456789abcdef0123456789abcdef",
        real_account_labels=("lx_hv20_secret",),
    )
    adapter_input_bytes = canonical_json_bytes(task_req.input_payload)
    assert len(adapter_input_bytes) <= MAX_ADAPTER_INPUT_TARGET_BYTES

    # Determinism & snapshot_sha256 consistency with final compacted facts
    assert exported.snapshot_sha256 == exported_repeat.snapshot_sha256
    assert outbound_bytes == canonical_json_bytes(exported_repeat.outbound_package)
    assert exported.facts == exported.outbound_package["facts"]
    assert exported.snapshot_sha256 == canonical_json_sha256(
        {"snapshot": exported.snapshot, "facts": exported.facts}
    )

    # High-pressure compaction metadata & compact scope/facts semantics
    comp = exported.snapshot["candidate_summary"]["compaction"]
    assert comp["compacted"] is True
    assert comp["level"] >= 7
    assert comp["scope_detail_mode"] == "compact"
    assert comp["facts_mode"] == "compact"

    # Exact reconciliation across all 20 symbols x 2 modes = 40 scopes & 60,000 decisions
    rstats = exported.snapshot["rejection_stats"]
    assert rstats["coverage"] == "complete"
    assert rstats["snapshot_count"] == scan_count
    assert rstats["decision_count"] == scan_count * len(symbols_list) * 2 * contracts_per_scope == 60_000
    assert rstats["count"] == expected_directional_total
    assert rstats["strike_only_count"] == expected_strike_only_total
    assert rstats["direction_counts"] == expected_direction_counts

    actual_scope_reasons = {}
    for scope_item in exported.snapshot["candidate_summary"]["scope_summaries"]:
        actual_scope_reasons[(scope_item["symbol"], scope_item["strategy_mode"])] = scope_item["reason_counts"]
        assert "policy_boundaries" not in scope_item
        assert "stage_counts" not in scope_item
        assert "representative_samples" not in scope_item
        assert "other" not in scope_item.get("reject_thresholds", {})
    assert actual_scope_reasons == expected_scope_reasons

    # Compact facts preserve downstream required keys, lineage, and all spot/boundary/distance/rejection facts
    assert all(f["semantic_kind"] != "config_dte" for f in exported.facts)
    fact_ids = {f["fact_id"] for f in exported.facts}
    dist_facts = [f for f in exported.facts if f["semantic_kind"] == "distance_pct"]
    assert len(dist_facts) == len(symbols_list) * len(ALLOWED_BOUNDARY_PATHS)
    for fact in exported.facts:
        for req_key in ("fact_id", "field", "value", "unit", "precision", "semantic_kind"):
            assert req_key in fact
    for df in dist_facts:
        assert df["symbol"] in symbols_list
        assert df["boundary_path"] in ALLOWED_BOUNDARY_PATHS
        assert df["depends_on"] and set(df["depends_on"]).issubset(fact_ids)

    # Zero leakage
    reject_forbidden_literals(exported.outbound_package, ["lx_hv20_secret"])
    serialized = outbound_bytes.decode("utf-8")
    for forbidden in ("lx_hv20_secret", "run_hv20_", "hv20_00_AAPL", "US.AAPL261120P", "/private/cache"):
        assert forbidden not in serialized


def test_weekly_export_accepts_build_config_review_monday_microsecond_boundary(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo
    from src.application.reports.config_review import build_config_review
    from src.application.reports.store import ReportArtifact, create_run, finalize_run, write_artifacts

    runtime = tmp_path / "runtime"
    configs = tmp_path / "configs"
    runtime.mkdir()
    configs.mkdir()
    (configs / "user.us.json").write_text(
        json.dumps({"symbols": [{"symbol": "AAPL", "sell_put": {"enabled": True, "max_strike": 220.0}}]}),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps({"generated_at_utc": "2026-11-15T15:00:00Z", "prices": {"AAPL": 225.0}}),
        encoding="utf-8",
    )

    now_monday = datetime(2026, 11, 16, 0, 0, 0, 654321, tzinfo=ZoneInfo("Asia/Shanghai"))
    built = build_config_review(
        runtime_root=runtime,
        configs_root=configs,
        prices_file=prices,
        now=now_monday,
    )
    handle = create_run(
        runtime_root=runtime,
        report_id="config_review",
        now=now_monday,
        command=["om", "report", "run", "config_review"],
    )
    artifacts = write_artifacts(
        handle,
        [
            ReportArtifact(name="report.json", content=json.dumps(built.payload, ensure_ascii=False)),
            ReportArtifact(name="candidate_evidence.json", content=json.dumps(built.evidence, ensure_ascii=False)),
        ],
    )
    finalize_run(
        handle,
        status="succeeded",
        artifacts=artifacts,
        summary=built.summary,
        finished_at=now_monday,
    )

    exported = export_weekly_analysis_snapshot(
        runtime_root=runtime,
        source_run_id=handle.run_id,
        market="US",
        account_alias="account_a",
        real_account="lx",
    )
    assert exported.snapshot["generated_at_utc"] == "2026-11-15T16:00:00.654321Z"
    assert exported.snapshot["period"]["end_utc"] == "2026-11-15T16:00:00.654321Z"
    assert exported.snapshot["period"]["complete_week"] is False
    assert exported.snapshot["period"]["window_kind"] == "week_to_as_of"
