"""Stage 1a offline tests: single-account weekly export, Q1 scope-manifest, error scoping, distances, fact table, and P1 egress guard (T05-T08)."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import shutil
from typing import Any

import pytest

from src.application.analysis import (
    ALLOWED_BOUNDARY_PATHS,
    ALLOWED_PROJECTED_REASONS,
    AnalysisExportError,
    EXPORT_BUNDLE_SCHEMA_VERSION,
    FACT_TABLE_SCHEMA_VERSION,
    GAP_CODES,
    GenerationChainRecord,
    KNOWN_STAGE_CODES,
    SCOPE_MANIFEST_SCHEMA_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    ScopeManifestTrustStore,
    compute_symbol_authorizations_sha256,
    export_weekly_analysis_snapshot,
    issue_scope_manifest,
    load_strict_json_bytes,
    sign_scope_manifest_payload,
    validate_egress_payload,
    validate_egress_text,
)
from src.application.reports.config_review import CONFIG_REVIEW_SCHEMA_VERSION
from src.application.reports.registry import report_definition
from src.application.reports.runner import ReportRunContext, execute_report
from src.application.reports.store import RUN_SCHEMA_VERSION
from src.application.reports.strike_metrics import (
    DIRECTIONS,
    EVIDENCE_SCHEMA,
    RULES,
    _validate_evidence as formal_validate_evidence,
    review_window,
    unavailable_evidence,
)


NOW = datetime(2026, 11, 12, 4, 0, 0, tzinfo=timezone.utc)
END_CUTOFF = NOW - timedelta(minutes=5)
EXPORTED_AT = NOW - timedelta(minutes=2)
MONDAY_COMPLETE = datetime(2026, 11, 8, 16, 0, 0, tzinfo=timezone.utc)  # 2026-11-09 00:00 Asia/Shanghai
TEST_SIGNING_KEY = b"stage1a-offline-synthetic-hmac-key-0123456789"
TEST_ISSUER = "synthetic-config-archive"
TEST_KEY_ID = "key-2026-q4"
TEST_CONFIG_SHA = "a" * 64


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
        "opening_decision": {
            "accepted": accepted,
            "rejects": rejects,
        },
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
        "enabled_source": "symbol",
        "min_strike": put_min,
        "max_strike": put_max,
        "min_dte": 7,
        "max_dte": 45,
        "dte_source": "symbol",
    }
    sell_call = {
        "configured": True,
        "enabled": call_enabled,
        "enabled_source": "symbol",
        "min_strike": call_min,
        "max_strike": call_max,
        "min_dte": 7,
        "max_dte": 30,
        "dte_source": "symbol",
    }
    price_obj = (
        {
            "value": price,
            "source": "synthetic_fixture",
            "observed_at_utc": observed_at_utc if observed_at_utc is not None else END_CUTOFF.isoformat().replace("+00:00", "Z"),
            "source_path": "/tmp/synthetic-private-prices/latest.json",
        }
        if price is not None
        else None
    )
    distances: list[dict[str, Any]] = []
    if distances_override is not None:
        distances = distances_override
    elif price_obj is not None:
        for side_name, side_cfg, bkey in (
            ("sell_put", sell_put, "max_strike"),
            ("sell_put", sell_put, "min_strike"),
            ("sell_call", sell_call, "min_strike"),
            ("sell_call", sell_call, "max_strike"),
        ):
            val = side_cfg[bkey]
            if val is None or val <= 0:
                continue
            signed_pct = (float(price) - float(val)) / float(val) * 100.0
            relation = "above" if signed_pct > 0 else "below" if signed_pct < 0 else "equal"
            binding = None
            if side_name == "sell_put" and bkey == "max_strike":
                binding = "config_bound" if price > val else "spot_bound"
            elif side_name == "sell_call" and bkey == "min_strike":
                binding = "config_bound" if price < val else "spot_bound"
            if side_cfg["enabled"] is False:
                binding = None
            distances.append(
                {
                    "path": f"{side_name}.{bkey}",
                    "label": "synthetic",
                    "value": float(val),
                    "signed_pct": round(signed_pct, 2),
                    "relation": relation,
                    "binding": binding,
                }
            )
    return {
        "symbol": symbol,
        "canonical_symbol": symbol,
        "market": market,
        "use": ["sell_put", "sell_call"],
        "price": price_obj,
        "strategies": {
            "sell_put": sell_put,
            "sell_call": sell_call,
        },
        "distances": distances,
    }


def _build_fixture_run(
    tmp_path: Path,
    *,
    source_run_id: str = "20261112T040000Z-feedcafe",
    generated_at: datetime = NOW,
    end_cutoff: datetime = END_CUTOFF,
    exported_at: datetime = EXPORTED_AT,
    config_source: str = "runtime",
    us_symbols: list[dict[str, Any]] | None = None,
    hk_symbols: list[dict[str, Any]] | None = None,
    snapshots: list[dict[str, Any]] | None = None,
    errors: list[dict[str, Any]] | None = None,
    market: str = "US",
    market_accounts: tuple[str, ...] = ("acct_alpha", "acct_beta"),
    symbol_auths: list[dict[str, Any]] | None = None,
    delivery: dict[str, Any] | None = None,
    run_status: str = "succeeded",
) -> dict[str, Any]:
    runtime_root = tmp_path / "runtime"
    run_dir = runtime_root / "reports" / "config_review" / source_run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    period = review_window(end_cutoff)
    generated_iso = generated_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    exported_iso = exported_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    us_rows = us_symbols if us_symbols is not None else [
        _symbol_row(symbol="NVDA", market="US", price=120.0, put_min=90.0, put_max=100.0, call_min=130.0, call_max=140.0),
        _symbol_row(symbol="AAPL", market="US", price=210.0, put_min=180.0, put_max=200.0, call_min=220.0, call_max=240.0),
        _symbol_row(symbol="MSFT", market="US", price=400.0, put_min=360.0, put_max=390.0, call_min=420.0, call_max=450.0),
    ]
    hk_rows = hk_symbols if hk_symbols is not None else [
        _symbol_row(symbol="0700.HK", market="HK", price=420.0, put_min=380.0, put_max=400.0, call_min=440.0, call_max=460.0),
    ]

    report_payload: dict[str, Any] = {
        "schema_version": CONFIG_REVIEW_SCHEMA_VERSION,
        "generated_at_utc": generated_iso,
        "config_source": config_source,
        "configs_root": str(runtime_root),
        "config_files": [{"market": "US", "path": str(runtime_root / "config.us.json"), "exists": True, "symbol_count": len(us_rows)}],
        "period": period,
        "rules": dict(RULES),
        "summary": {"leaked_cross_account_total": 999},
        "conclusion": {"state": "观察", "reasons": ["cross-account"]},
        "strike_rejections": {"count": 999, "source": {"hostname": "internal-host.local"}},
        "boundary_assessments": [{"symbol": "MSFT", "N": 100}],
        "markets": [
            {"market": "HK", "symbols": hk_rows},
            {"market": "US", "symbols": us_rows},
        ],
    }

    default_snapshots = [
        _snapshot(
            run_id="scan-us-01",
            account="acct_alpha",
            market="US",
            sealed_at_utc="2026-11-10T04:00:00Z",
            source_path="output_runs/scan-us-01/accounts/acct_alpha/state/opening_candidate_snapshot.json",
            decisions=[
                _decision(
                    candidate_id="alpha-c1",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    accepted=False,
                    rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
                ),
                _decision(
                    candidate_id="alpha-c2",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    accepted=False,
                    rejects=[
                        {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0},
                        {"reason": "return_annualized", "stage": "stage2_return_floor", "threshold": 0.12},
                    ],
                ),
            ],
            scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        ),
        _snapshot(
            run_id="scan-us-02",
            account="acct_beta",
            market="US",
            sealed_at_utc="2026-11-10T05:00:00Z",
            source_path="output_runs/scan-us-02/accounts/acct_beta/state/opening_candidate_snapshot.json",
            decisions=[
                _decision(
                    candidate_id="beta-c1",
                    symbol="MSFT",
                    strategy_mode="call",
                    contract_symbol="US.MSFT261120C420000",
                    accepted=False,
                    rejects=[{"reason": "call_strike_below_min", "stage": "stage1_hard_constraints", "threshold": 420.0}],
                ),
            ],
            scope_keys=[["MSFT", "call"], ["AAPL", "call"]],
        ),
        _snapshot(
            run_id="scan-hk-01",
            account="acct_alpha",
            market="HK",
            sealed_at_utc="2026-11-10T06:00:00Z",
            source_path="output_runs/scan-hk-01/accounts/acct_alpha/state/opening_candidate_snapshot.json",
            decisions=[
                _decision(
                    candidate_id="alpha-hk-c1",
                    symbol="0700.HK",
                    strategy_mode="put",
                    contract_symbol="HK.00700261120P400000",
                    accepted=False,
                    rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 400.0}],
                ),
            ],
            scope_keys=[["0700.HK", "put"]],
        ),
    ]

    evidence_payload: dict[str, Any] = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": period,
        "exported_at_utc": exported_iso,
        "source": {"runtime_root": str(runtime_root), "hostname": "prod-om-01.internal"},
        "snapshots": default_snapshots if snapshots is None else snapshots,
        "errors": list(errors or []),
        "excluded_runs": 2,
    }

    report_text = json.dumps(report_payload, ensure_ascii=False, indent=2) + "\n"
    evidence_text = json.dumps(evidence_payload, ensure_ascii=False, indent=2) + "\n"
    report_sha = _sha256_text(report_text)
    evidence_sha = _sha256_text(evidence_text)

    (run_dir / "report.json").write_text(report_text, encoding="utf-8")
    (run_dir / "candidate_evidence.json").write_text(evidence_text, encoding="utf-8")
    (run_dir / "report.md").write_text("# Private formal report with acct_alpha /Users/secret\n", encoding="utf-8")

    run_manifest = {
        "schema_version": RUN_SCHEMA_VERSION,
        "report_id": "config_review",
        "run_id": source_run_id,
        "status": run_status,
        "started_at_utc": generated_iso,
        "finished_at_utc": generated_iso,
        "trigger": "manual",
        "command": ["om", "report", "run", "config_review", "--runtime-root", str(runtime_root)],
        "artifacts": [
            {
                "name": "report.md",
                "path": "report.md",
                "bytes": len((run_dir / "report.md").read_bytes()),
                "sha256": hashlib.sha256((run_dir / "report.md").read_bytes()).hexdigest(),
            },
            {
                "name": "report.json",
                "path": "report.json",
                "bytes": len(report_text.encode("utf-8")),
                "sha256": report_sha,
            },
            {
                "name": "candidate_evidence.json",
                "path": "candidate_evidence.json",
                "bytes": len(evidence_text.encode("utf-8")),
                "sha256": evidence_sha,
            },
        ],
        "summary": {"conclusion": "观察"},
        "delivery": delivery,
        "error": None,
    }
    (run_dir / "run.json").write_text(json.dumps(run_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if symbol_auths is None:
        if market == "US":
            symbol_auths = [
                {
                    "canonical_symbol": "NVDA",
                    "source": "explicit",
                    "accounts": ["acct_alpha"],
                    "accounts_key_absent_verified": False,
                },
                {
                    "canonical_symbol": "MSFT",
                    "source": "explicit",
                    "accounts": ["acct_beta"],
                    "accounts_key_absent_verified": False,
                },
                {
                    "canonical_symbol": "AAPL",
                    "source": "inherited_market",
                    "accounts": list(market_accounts),
                    "accounts_key_absent_verified": True,
                },
            ]
        else:
            symbol_auths = [
                {
                    "canonical_symbol": "0700.HK",
                    "source": "inherited_market",
                    "accounts": list(market_accounts),
                    "accounts_key_absent_verified": True,
                },
            ]

    generation_id = f"cfg-gen-{source_run_id}-{market.lower()}"
    archive_record_id = f"release-archive-{source_run_id}"
    manifest_dir = tmp_path / "trusted_scope_manifests"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = manifest_dir / f"{source_run_id}.{market.lower()}.scope-manifest.json"
    manifest_doc = issue_scope_manifest(
        issuer=TEST_ISSUER,
        key_id=TEST_KEY_ID,
        signing_key=TEST_SIGNING_KEY,
        source_run_id=source_run_id,
        report_sha256=report_sha,
        evidence_sha256=evidence_sha,
        generated_at_utc=generated_iso,
        config_source=config_source,
        generation_id=generation_id,
        config_sha256=TEST_CONFIG_SHA,
        archive_record_id=archive_record_id,
        market=market,
        market_accounts=market_accounts,
        symbol_authorizations=symbol_auths,
    )
    manifest_path.write_text(json.dumps(manifest_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    trust_store = ScopeManifestTrustStore(
        trusted_issuers=frozenset({TEST_ISSUER}),
        issuer_keys={TEST_ISSUER: {TEST_KEY_ID: TEST_SIGNING_KEY}},
        generation_records={
            generation_id: GenerationChainRecord(
                generation_id=generation_id,
                issuer=TEST_ISSUER,
                market=market,
                config_source=config_source,
                config_sha256=TEST_CONFIG_SHA,
                archive_record_id=archive_record_id,
                source_run_id=source_run_id,
                generated_at_utc=generated_iso,
                market_accounts=tuple(market_accounts),
                symbol_authorizations_sha256=compute_symbol_authorizations_sha256(symbol_auths),
            )
        },
    )

    return {
        "runtime_root": runtime_root,
        "run_dir": run_dir,
        "source_run_id": source_run_id,
        "manifest_path": manifest_path,
        "manifest_doc": manifest_doc,
        "trust_store": trust_store,
        "report_payload": report_payload,
        "evidence_payload": evidence_payload,
        "report_sha": report_sha,
        "evidence_sha": evidence_sha,
        "generation_id": generation_id,
        "archive_record_id": archive_record_id,
        "alias_map": {"account_a": "acct_alpha", "account_b": "acct_beta"},
    }


def _assert_closed_weekly_schema(snapshot: dict[str, Any]) -> None:
    assert set(snapshot.keys()) == {
        "kind",
        "scope",
        "report_version",
        "evidence_version",
        "generated_at_utc",
        "exported_at_utc",
        "period",
        "rules",
        "symbols",
        "snapshots",
        "rejection_stats",
        "gaps",
    }
    assert snapshot["kind"] == "weekly"
    assert set(snapshot["scope"].keys()) == {"account_alias", "market", "as_of", "schema_version"}
    assert snapshot["scope"]["schema_version"] == SNAPSHOT_SCHEMA_VERSION
    assert set(snapshot["period"].keys()) == {
        "timezone",
        "start_utc",
        "end_utc",
        "as_of_utc",
        "complete_week",
        "window_kind",
    }
    assert snapshot["rules"] == dict(RULES)
    for sym in snapshot["symbols"]:
        assert set(sym.keys()) == {"canonical_symbol", "price", "strategies", "distances"}
        if sym["price"] is not None:
            assert set(sym["price"].keys()) == {"value", "observed_at_utc"}
        assert set(sym["strategies"].keys()) == {"sell_put", "sell_call"}
        for side in sym["strategies"].values():
            assert set(side.keys()) == {"configured", "enabled", "min_strike", "max_strike", "min_dte", "max_dte"}
        for dist in sym["distances"]:
            assert set(dist.keys()) == {"path", "value", "signed_pct", "relation", "binding"}
            assert dist["path"] in ALLOWED_BOUNDARY_PATHS
    for snap in snapshot["snapshots"]:
        assert set(snap.keys()) == {
            "snapshot_ref",
            "sealed_at_utc",
            "scan_mode",
            "strike_boundary_reason_codes_version",
            "universe",
            "scope_keys",
            "candidate_decisions",
        }
        assert set(snap["universe"].keys()) == {"status", "affected_scopes"}
        for pair in snap["universe"]["affected_scopes"] + snap["scope_keys"]:
            assert set(pair.keys()) == {"symbol", "strategy_mode"}
        for dec in snap["candidate_decisions"]:
            assert set(dec.keys()) == {
                "candidate_ref",
                "symbol",
                "strategy_mode",
                "contract_ref",
                "normalized_input",
                "opening_decision",
            }
            assert set(dec["normalized_input"].keys()) == {
                "policy_min_strike",
                "policy_max_strike",
                "policy_call_min_strike",
                "policy_call_max_strike",
                "policy_put_min_strike",
                "policy_put_max_strike",
            }
            assert set(dec["opening_decision"].keys()) == {"accepted", "rejects"}
            for rej in dec["opening_decision"]["rejects"]:
                assert set(rej.keys()) == {"reason", "stage", "threshold"}
                assert rej["reason"] in ALLOWED_PROJECTED_REASONS
                assert rej["stage"] is None or rej["stage"] in KNOWN_STAGE_CODES
    stats = snapshot["rejection_stats"]
    assert set(stats.keys()) == {
        "coverage",
        "snapshot_count",
        "decision_count",
        "count",
        "observed_count",
        "strike_only_count",
        "unique_contracts",
        "direction_counts",
        "observed_direction_counts",
    }
    assert set(stats["direction_counts"].keys()) == set(DIRECTIONS.keys())
    assert set(stats["observed_direction_counts"].keys()) == set(DIRECTIONS.keys())
    assert set(snapshot["gaps"]).issubset(GAP_CODES)


# ---------------------------------------------------------------------------
# T05: Same-market multi-account isolation & Q1 same-generation scope-manifest
# ---------------------------------------------------------------------------


def test_t05_same_market_multi_account_projection_and_closed_schema(tmp_path: Path) -> None:
    fx = _build_fixture_run(tmp_path)

    res_a = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(res_a.snapshot)
    assert res_a.outbound_package["schema_version"] == EXPORT_BUNDLE_SCHEMA_VERSION
    assert res_a.outbound_package["fact_table_version"] == FACT_TABLE_SCHEMA_VERSION

    # Account A sees AAPL + NVDA (zero candidates this week still retained), ZERO MSFT, ZERO 0700.HK.
    symbols_a = [row["canonical_symbol"] for row in res_a.snapshot["symbols"]]
    assert symbols_a == ["AAPL", "NVDA"]
    assert res_a.snapshot["scope"]["account_alias"] == "account_a"
    assert res_a.snapshot["scope"]["market"] == "US"
    assert res_a.snapshot["scope"]["as_of"] == res_a.snapshot["period"]["end_utc"]

    # Stats belong strictly to Account A / US.
    stats_a = res_a.snapshot["rejection_stats"]
    assert stats_a["coverage"] == "complete"
    assert stats_a["snapshot_count"] == 1
    assert stats_a["decision_count"] == 2
    assert stats_a["count"] == 2
    assert stats_a["observed_count"] == 2
    # c1 is strike-only, c2 also has return_annualized -> strike_only_count == 1 (computed before projection!).
    assert stats_a["strike_only_count"] == 1
    assert stats_a["unique_contracts"] == 1
    assert stats_a["direction_counts"]["put_strike_above_max"] == 2
    assert stats_a["observed_direction_counts"]["put_strike_above_max"] == 2

    # Same contract across two decisions gets consistent task-local contract_ref; candidate_ref includes snapshot_ref.
    decs_a = res_a.snapshot["snapshots"][0]["candidate_decisions"]
    assert decs_a[0]["contract_ref"] == decs_a[1]["contract_ref"] == "ctr_0001"
    assert decs_a[0]["candidate_ref"].startswith("snap_001:cand_")
    assert decs_a[1]["candidate_ref"].startswith("snap_001:cand_")
    assert decs_a[1]["opening_decision"]["rejects"][1]["reason"] == "other"
    assert decs_a[1]["opening_decision"]["rejects"][1]["stage"] == "stage2_return_floor"

    # Zero leakage of real accounts, other symbols, HK, source_run_id, paths, raw contracts, or internal hashes.
    outbound_text = json.dumps(res_a.outbound_package, ensure_ascii=False)
    for forbidden in (
        "acct_alpha",
        "acct_beta",
        "MSFT",
        "0700.HK",
        fx["source_run_id"],
        "US.AAPL261120P200000",
        "alpha-c1",
        "scan-us-01",
        "prod-om-01",
        str(fx["runtime_root"]),
        str(fx["manifest_path"]),
        fx["generation_id"],
        TEST_CONFIG_SHA,
        res_a.authorization.manifest_sha256,
        res_a.trusted_versions_sha256,
    ):
        assert forbidden not in outbound_text

    # Trusted local version record binds scope_manifest_sha256 & source artifacts without leaving trusted domain.
    assert res_a.trusted_versions["scope_manifest_sha256"] == res_a.authorization.manifest_sha256
    assert res_a.trusted_versions["report_sha256"] == fx["report_sha"]
    assert res_a.trusted_versions["evidence_sha256"] == fx["evidence_sha"]
    assert res_a.trusted_versions["snapshot_sha256"] == res_a.snapshot_sha256

    # Account B sees AAPL + MSFT, ZERO NVDA, ZERO 0700.HK.
    res_b = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_b",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_beta"],
    )
    _assert_closed_weekly_schema(res_b.snapshot)
    assert [row["canonical_symbol"] for row in res_b.snapshot["symbols"]] == ["AAPL", "MSFT"]
    assert res_b.snapshot["rejection_stats"]["count"] == 1
    assert res_b.snapshot["rejection_stats"]["direction_counts"]["call_strike_below_min"] == 1
    assert "NVDA" not in json.dumps(res_b.outbound_package)


def test_t05_real_formal_weekly_report_compatibility_and_zero_mutation(tmp_path: Path) -> None:
    """Exporting from an actual `execute_report(config_review)` run works and never mutates formal artifacts."""
    configs_root = tmp_path / "configs"
    configs_root.mkdir()
    (configs_root / "system.json").write_text("{}", encoding="utf-8")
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
    ev = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": review_window(END_CUTOFF),
        "exported_at_utc": EXPORTED_AT.isoformat().replace("+00:00", "Z"),
        "source": {"fixture": True},
        "snapshots": [
            _snapshot(
                run_id="scan-formal-1",
                account="acct_alpha",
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
    evidence_file.write_text(json.dumps(ev), encoding="utf-8")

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
    )
    run_dir = Path(receipt["run_dir"])
    before_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}

    report_sha = before_files["report.json"]
    evidence_sha = before_files["candidate_evidence.json"]
    report_doc = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    source_run_id = receipt["run_id"]
    sym_auths = [
        {
            "canonical_symbol": "NVDA",
            "source": "explicit",
            "accounts": ["acct_alpha"],
            "accounts_key_absent_verified": False,
        }
    ]
    gen_id = "gen-formal-1"
    manifest_path = tmp_path / "manifests" / "formal.scope-manifest.json"
    manifest_path.parent.mkdir()
    manifest_doc = issue_scope_manifest(
        issuer=TEST_ISSUER,
        key_id=TEST_KEY_ID,
        signing_key=TEST_SIGNING_KEY,
        source_run_id=source_run_id,
        report_sha256=report_sha,
        evidence_sha256=evidence_sha,
        generated_at_utc=report_doc["generated_at_utc"],
        config_source=report_doc["config_source"],
        generation_id=gen_id,
        config_sha256=TEST_CONFIG_SHA,
        archive_record_id="rel-formal-1",
        market="US",
        market_accounts=["acct_alpha"],
        symbol_authorizations=sym_auths,
    )
    manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")
    trust = ScopeManifestTrustStore(
        trusted_issuers=frozenset({TEST_ISSUER}),
        issuer_keys={TEST_ISSUER: {TEST_KEY_ID: TEST_SIGNING_KEY}},
        generation_records={
            gen_id: GenerationChainRecord(
                generation_id=gen_id,
                issuer=TEST_ISSUER,
                market="US",
                config_source=report_doc["config_source"],
                config_sha256=TEST_CONFIG_SHA,
                archive_record_id="rel-formal-1",
                source_run_id=source_run_id,
                generated_at_utc=report_doc["generated_at_utc"],
            )
        },
    )

    exported = export_weekly_analysis_snapshot(
        runtime_root=runtime_root,
        source_run_id=source_run_id,
        market="US",
        account_alias="account_a",
        scope_manifest_path=manifest_path,
        trust_store=trust,
        account_alias_map={"account_a": "acct_alpha"},
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(exported.snapshot)
    assert exported.snapshot["rejection_stats"]["coverage"] == "complete"
    assert exported.snapshot["rejection_stats"]["count"] == 1

    # Formal report directory is 100% untouched.
    after_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
    assert after_files == before_files


def test_t05_rejects_missing_or_invalid_same_generation_scope_manifest(tmp_path: Path) -> None:
    fx = _build_fixture_run(tmp_path)

    def _call(**overrides: Any) -> Any:
        kwargs: dict[str, Any] = {
            "runtime_root": fx["runtime_root"],
            "source_run_id": fx["source_run_id"],
            "market": "US",
            "account_alias": "account_a",
            "scope_manifest_path": fx["manifest_path"],
            "trust_store": fx["trust_store"],
            "account_alias_map": fx["alias_map"],
            "operator_authorized_accounts": ["acct_alpha"],
        }
        kwargs.update(overrides)
        return export_weekly_analysis_snapshot(**kwargs)

    # 1. Missing manifest file.
    with pytest.raises(AnalysisExportError) as exc:
        _call(scope_manifest_path=tmp_path / "does-not-exist.json")
    assert exc.value.code == "SCOPE_MANIFEST_MISSING"

    # 2. Manifest placed inside formal reports/config_review/ directory.
    inside_manifest = fx["run_dir"] / "scope-manifest.json"
    inside_manifest.write_text(fx["manifest_path"].read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc:
        _call(scope_manifest_path=inside_manifest)
    assert exc.value.code == "SCOPE_MANIFEST_IN_FORMAL_REPORT_DIR"
    inside_manifest.unlink()

    # 3. Symlinked manifest.
    sym_manifest = tmp_path / "symlink-manifest.json"
    sym_manifest.symlink_to(fx["manifest_path"])
    with pytest.raises(AnalysisExportError) as exc:
        _call(scope_manifest_path=sym_manifest)
    assert exc.value.code == "SYMLINK_REJECTED"

    # 4. Untrusted issuer.
    untrusted_store = ScopeManifestTrustStore(
        trusted_issuers=frozenset({"other-issuer"}),
        issuer_keys=fx["trust_store"].issuer_keys,
        generation_records=fx["trust_store"].generation_records,
    )
    with pytest.raises(AnalysisExportError) as exc:
        _call(trust_store=untrusted_store)
    assert exc.value.code == "SCOPE_MANIFEST_UNTRUSTED_ISSUER"

    # 5. Tampered signature.
    bad_sig_path = tmp_path / "bad-sig.json"
    bad_doc = deepcopy(fx["manifest_doc"])
    bad_doc["proof"]["signature"] = "0" * 64
    bad_sig_path.write_text(json.dumps(bad_doc), encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc:
        _call(scope_manifest_path=bad_sig_path)
    assert exc.value.code == "SCOPE_MANIFEST_BAD_SIGNATURE"

    # 6. Broken generation chain (post-hoc self-signed without trusted generation record).
    empty_gen_store = ScopeManifestTrustStore(
        trusted_issuers=fx["trust_store"].trusted_issuers,
        issuer_keys=fx["trust_store"].issuer_keys,
        generation_records={},
    )
    with pytest.raises(AnalysisExportError) as exc:
        _call(trust_store=empty_gen_store)
    assert exc.value.code == "SCOPE_MANIFEST_GENERATION_CHAIN_BROKEN"

    # 7. Generation drift (config_sha256 in archive differs).
    drifted_record = GenerationChainRecord(
        generation_id=fx["generation_id"],
        issuer=TEST_ISSUER,
        market="US",
        config_source="runtime",
        config_sha256="b" * 64,
        archive_record_id=fx["archive_record_id"],
        source_run_id=fx["source_run_id"],
        generated_at_utc=fx["report_payload"]["generated_at_utc"],
    )
    drifted_store = ScopeManifestTrustStore(
        trusted_issuers=fx["trust_store"].trusted_issuers,
        issuer_keys=fx["trust_store"].issuer_keys,
        generation_records={fx["generation_id"]: drifted_record},
    )
    with pytest.raises(AnalysisExportError) as exc:
        _call(trust_store=drifted_store)
    assert exc.value.code == "SCOPE_MANIFEST_GENERATION_DRIFT"

    # 8. Operator not authorized for resolved account.
    with pytest.raises(AnalysisExportError) as exc:
        _call(operator_authorized_accounts=["acct_beta"])
    assert exc.value.code == "OPERATOR_ACCOUNT_UNAUTHORIZED"

    # 9. Ambiguous alias map (two aliases mapped to same real account).
    with pytest.raises(AnalysisExportError) as exc:
        _call(account_alias_map={"account_a": "acct_alpha", "account_b": "acct_alpha"})
    assert exc.value.code == "ALIAS_MAP_AMBIGUOUS"


def test_t05_rejects_symbol_auth_flaws_and_unauthorized_snapshot_symbols(tmp_path: Path) -> None:
    # 1. Inherited market without proving accounts key was absent.
    bad_inherit = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": ["acct_alpha", "acct_beta"], "accounts_key_absent_verified": False},
    ]
    fx1 = _build_fixture_run(tmp_path / "case1", symbol_auths=bad_inherit)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx1["runtime_root"],
            source_run_id=fx1["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx1["manifest_path"],
            trust_store=fx1["trust_store"],
            account_alias_map=fx1["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SCOPE_MANIFEST_INHERITANCE_UNPROVED"

    # 2. Missing symbol in manifest (omits MSFT).
    missing_sym = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": ["acct_alpha", "acct_beta"], "accounts_key_absent_verified": True},
    ]
    fx2 = _build_fixture_run(tmp_path / "case2", symbol_auths=missing_sym)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx2["runtime_root"],
            source_run_id=fx2["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx2["manifest_path"],
            trust_store=fx2["trust_store"],
            account_alias_map=fx2["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SCOPE_MANIFEST_SYMBOL_SET_MISMATCH"

    # 3. Account A has empty authorized symbol set (all symbols belong to acct_beta only).
    only_beta = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "AAPL", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
    ]
    fx3 = _build_fixture_run(tmp_path / "case3", symbol_auths=only_beta)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx3["runtime_root"],
            source_run_id=fx3["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx3["manifest_path"],
            trust_store=fx3["trust_store"],
            account_alias_map=fx3["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "AUTHORIZED_SYMBOL_SET_EMPTY"

    # 4. Account A's own snapshot contains unauthorized symbol MSFT -> reject whole export!
    unauth_snap = [
        _snapshot(
            run_id="scan-unauth-1",
            account="acct_alpha",
            market="US",
            decisions=[
                _decision(candidate_id="c-ok", symbol="AAPL"),
                _decision(candidate_id="c-unauth", symbol="MSFT", contract_symbol="US.MSFT261120P390000"),
            ],
            scope_keys=[["AAPL", "put"], ["MSFT", "put"]],
        )
    ]
    fx4 = _build_fixture_run(tmp_path / "case4", snapshots=unauth_snap)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx4["runtime_root"],
            source_run_id=fx4["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx4["manifest_path"],
            trust_store=fx4["trust_store"],
            account_alias_map=fx4["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "UNAUTHORIZED_SYMBOL_IN_SNAPSHOT"

    # 5. Conflicting source_path on Account A's snapshot -> reject.
    bad_sp = [
        _snapshot(
            run_id="scan-sp-1",
            account="acct_alpha",
            market="US",
            source_path="output_runs/scan-sp-1/accounts/acct_beta/state/opening_candidate_snapshot.json",
            decisions=[_decision(candidate_id="c-1", symbol="AAPL")],
            scope_keys=[["AAPL", "put"]],
        )
    ]
    fx5 = _build_fixture_run(tmp_path / "case5", snapshots=bad_sp)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx5["runtime_root"],
            source_run_id=fx5["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx5["manifest_path"],
            trust_store=fx5["trust_store"],
            account_alias_map=fx5["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SNAPSHOT_SOURCE_PATH_CONFLICT"


def test_t05_source_run_delivery_and_artifact_integrity_checks(tmp_path: Path) -> None:
    # Delivered run missing message_id is rejected even when require_delivered=False.
    fx_deliv = _build_fixture_run(tmp_path / "bad_deliv", delivery={"status": "delivered", "message_id": ""})
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_deliv["runtime_root"],
            source_run_id=fx_deliv["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_deliv["manifest_path"],
            trust_store=fx_deliv["trust_store"],
            account_alias_map=fx_deliv["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "RUN_DELIVERY_UNVERIFIED"

    # Delivered run with valid message_id succeeds with require_delivered=True.
    fx_ok = _build_fixture_run(tmp_path / "ok_deliv", delivery={"status": "delivered", "message_id": "om_msg_12345"})
    res = export_weekly_analysis_snapshot(
        runtime_root=fx_ok["runtime_root"],
        source_run_id=fx_ok["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_ok["manifest_path"],
        trust_store=fx_ok["trust_store"],
        account_alias_map=fx_ok["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
        require_delivered=True,
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"

    # Tampered artifact bytes -> size/sha mismatch rejected.
    fx_tamper = _build_fixture_run(tmp_path / "tamper")
    (fx_tamper["run_dir"] / "report.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_tamper["runtime_root"],
            source_run_id=fx_tamper["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_tamper["manifest_path"],
            trust_store=fx_tamper["trust_store"],
            account_alias_map=fx_tamper["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code in {"RUN_ARTIFACT_SIZE_MISMATCH", "RUN_ARTIFACT_SHA_MISMATCH"}

    # Duplicate JSON key in report.json -> rejected even if run.json sha256 matches!
    fx_dup = _build_fixture_run(tmp_path / "dupkey")
    dup_json = '{"schema_version": "config_review.v2", "schema_version": "config_review.v2"}\n'
    (fx_dup["run_dir"] / "report.json").write_text(dup_json, encoding="utf-8")
    rm = json.loads((fx_dup["run_dir"] / "run.json").read_text(encoding="utf-8"))
    for art in rm["artifacts"]:
        if art["name"] == "report.json":
            art["bytes"] = len(dup_json.encode("utf-8"))
            art["sha256"] = _sha256_text(dup_json)
    (fx_dup["run_dir"] / "run.json").write_text(json.dumps(rm), encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_dup["runtime_root"],
            source_run_id=fx_dup["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_dup["manifest_path"],
            trust_store=fx_dup["trust_store"],
            account_alias_map=fx_dup["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "DUPLICATE_JSON_KEY"

    # Non-finite NaN in candidate_evidence.json -> rejected.
    fx_nan = _build_fixture_run(tmp_path / "nanval")
    nan_json = '{"schema_version": "config_review_candidate_evidence.v1", "x": NaN}\n'
    (fx_nan["run_dir"] / "candidate_evidence.json").write_text(nan_json, encoding="utf-8")
    rm2 = json.loads((fx_nan["run_dir"] / "run.json").read_text(encoding="utf-8"))
    for art in rm2["artifacts"]:
        if art["name"] == "candidate_evidence.json":
            art["bytes"] = len(nan_json.encode("utf-8"))
            art["sha256"] = _sha256_text(nan_json)
    (fx_nan["run_dir"] / "run.json").write_text(json.dumps(rm2), encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_nan["runtime_root"],
            source_run_id=fx_nan["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_nan["manifest_path"],
            trust_store=fx_nan["trust_store"],
            account_alias_map=fx_nan["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "NON_FINITE_JSON_NUMBER"


# ---------------------------------------------------------------------------
# T06: Error scoping, other-account invariance, prefix/malformed/global errors
# ---------------------------------------------------------------------------


def test_t06_other_account_bad_snapshot_does_not_alter_own_projection(tmp_path: Path) -> None:
    fx_clean = _build_fixture_run(tmp_path / "clean", errors=[])
    res_clean = export_weekly_analysis_snapshot(
        runtime_root=fx_clean["runtime_root"],
        source_run_id=fx_clean["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_clean["manifest_path"],
        trust_store=fx_clean["trust_store"],
        account_alias_map=fx_clean["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )

    # Add bad snapshot error for acct_beta AND a degraded partial/legacy snapshot for acct_beta.
    beta_degraded_snap = _snapshot(
        run_id="scan-beta-bad",
        account="acct_beta",
        market="US",
        universe_status="partial",
        affected_scopes=[{"symbol": "MSFT", "strategy_mode": "call"}],
        reason_version=None,
        decisions=[
            _decision(
                candidate_id="beta-legacy",
                symbol="MSFT",
                strategy_mode="call",
                contract_symbol="US.MSFT261120C420000",
                rejects=[{"reason": "hard_strike", "stage": "stage1_hard_constraints", "threshold": None}],
            )
        ],
        scope_keys=[["MSFT", "call"]],
    )
    fx_beta_err = _build_fixture_run(
        tmp_path / "beta_err",
        snapshots=fx_clean["evidence_payload"]["snapshots"] + [beta_degraded_snap],
        errors=[
            {
                "path": "output_runs/run-20261110/accounts/acct_beta/state/opening_candidate_snapshot.json",
                "reason": "ValueError",
                "detail": "corrupt beta snapshot at /var/lib/om/secret-beta",
            }
        ],
    )
    res_with_beta_err = export_weekly_analysis_snapshot(
        runtime_root=fx_beta_err["runtime_root"],
        source_run_id=fx_beta_err["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_beta_err["manifest_path"],
        trust_store=fx_beta_err["trust_store"],
        account_alias_map=fx_beta_err["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )

    assert res_with_beta_err.outbound_package == res_clean.outbound_package
    assert res_with_beta_err.snapshot_sha256 == res_clean.snapshot_sha256
    assert res_with_beta_err.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res_with_beta_err.snapshot["gaps"] == []


@pytest.mark.parametrize(
    "case_name,error_entry,expected_gap",
    [
        (
            "own_account_error",
            {
                "path": "output_runs/run-20261110/accounts/acct_alpha/state/opening_candidate_snapshot.json",
                "reason": "ValueError",
                "detail": "own corrupt /Users/example/private",
            },
            "account_snapshot_error",
        ),
        (
            "same_prefix_unknown_account",
            {
                "path": "output_runs/run-20261110/accounts/acct_alpha_2/state/opening_candidate_snapshot.json",
                "reason": "ValueError",
                "detail": "prefix lookalike must never match acct_alpha or be dropped",
            },
            "global_evidence_error",
        ),
        (
            "missing_path_error",
            {"reason": "candidate_fetch_failed:timeout on 10.0.0.1"},
            "candidate_fetch_failed",
        ),
        (
            "malformed_traversal_path",
            {
                "path": "output_runs/../accounts/acct_beta/state/opening_candidate_snapshot.json",
                "reason": "ValueError",
                "detail": "traversal",
            },
            "global_evidence_error",
        ),
        (
            "unknown_tail_file",
            {
                "path": "output_runs/run-20261110/accounts/acct_beta/state/other_snapshot.json",
                "reason": "ValueError",
                "detail": "unexpected tail",
            },
            "global_evidence_error",
        ),
        (
            "contradictory_account_metadata",
            {
                "path": "output_runs/run-20261110/accounts/acct_beta/state/opening_candidate_snapshot.json",
                "account": "acct_alpha",
                "reason": "ValueError",
                "detail": "contradiction",
            },
            "global_evidence_error",
        ),
        (
            "global_evidence_unavailable",
            {"reason": "candidate_evidence_unavailable:OSError:/etc/passwd"},
            "candidate_evidence_unavailable",
        ),
    ],
)
def test_t06_own_and_unattributable_errors_degrade_without_leaking_path_or_detail(
    tmp_path: Path,
    case_name: str,
    error_entry: dict[str, Any],
    expected_gap: str,
) -> None:
    fx = _build_fixture_run(tmp_path / case_name, errors=[error_entry])
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    stats = res.snapshot["rejection_stats"]
    assert stats["coverage"] == "partial"
    assert stats["count"] is None
    assert all(v is None for v in stats["direction_counts"].values())
    assert stats["observed_count"] == 2
    assert expected_gap in res.snapshot["gaps"]
    assert "coverage_partial" in res.snapshot["gaps"]

    # No null values become facts in fact table.
    fact_fields = {f["field"] for f in res.facts}
    assert "rejection_stats.count" not in fact_fields
    assert not any(f.startswith("rejection_stats.direction_counts.") for f in fact_fields)
    assert "rejection_stats.observed_count" in fact_fields

    # Neither path nor detail leaks into outbound package.
    outbound_text = json.dumps(res.outbound_package, ensure_ascii=False)
    for leaked in ("output_runs", "/Users/", "/etc/passwd", "10.0.0.1", "acct_alpha_2", "corrupt", "traversal"):
        assert leaked not in outbound_text


def test_t06_valid_unavailable_evidence_produces_restricted_export(tmp_path: Path) -> None:
    unavail = unavailable_evidence(END_CUTOFF, "no_candidate_snapshots")
    fx = _build_fixture_run(
        tmp_path / "unavail",
        snapshots=[],
        errors=unavail["errors"],
    )
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(res.snapshot)
    stats = res.snapshot["rejection_stats"]
    assert stats["coverage"] == "unavailable"
    assert stats["snapshot_count"] == 0
    assert stats["count"] is None
    assert all(v is None for v in stats["direction_counts"].values())
    assert "no_candidate_snapshots" in res.snapshot["gaps"]
    assert "coverage_unavailable" in res.snapshot["gaps"]
    assert not any(f["semantic_kind"] == "complete_total" for f in res.facts)


# ---------------------------------------------------------------------------
# T07: Time windows, staleness, conflicts, legacy/partial, distances & facts
# ---------------------------------------------------------------------------


def test_t07_complete_calendar_week_and_left_closed_right_open_window(tmp_path: Path) -> None:
    # Monday 00:00 Asia/Shanghai (2026-11-08T16:00:00Z) -> complete previous calendar week [Nov 1 16:00Z, Nov 8 16:00Z).
    snap_at_start = _snapshot(
        run_id="scan-start",
        account="acct_alpha",
        market="US",
        sealed_at_utc="2026-11-01T16:00:00Z",  # exact left boundary: included
        decisions=[_decision(candidate_id="c-start", symbol="AAPL")],
        scope_keys=[["AAPL", "put"]],
    )
    fx = _build_fixture_run(
        tmp_path / "complete_week",
        generated_at=MONDAY_COMPLETE,
        end_cutoff=MONDAY_COMPLETE,
        exported_at=MONDAY_COMPLETE,
        us_symbols=[
            _symbol_row(symbol="NVDA", market="US", price=120.0, observed_at_utc="2026-11-08T15:00:00Z"),
            _symbol_row(symbol="AAPL", market="US", price=210.0, observed_at_utc="2026-11-08T15:00:00Z"),
            _symbol_row(symbol="MSFT", market="US", price=400.0, observed_at_utc="2026-11-08T15:00:00Z"),
        ],
        snapshots=[snap_at_start],
    )
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["period"]["complete_week"] is True
    assert res.snapshot["period"]["window_kind"] == "complete_calendar_week"
    assert res.snapshot["period"]["start_utc"] == "2026-11-01T16:00:00Z"
    assert res.snapshot["period"]["end_utc"] == "2026-11-08T16:00:00Z"

    # Snapshot sealed at exact end_utc (right-open boundary) -> rejected!
    snap_at_end = _snapshot(
        run_id="scan-end",
        account="acct_alpha",
        market="US",
        sealed_at_utc="2026-11-08T16:00:00Z",
        decisions=[_decision(candidate_id="c-end", symbol="AAPL")],
        scope_keys=[["AAPL", "put"]],
    )
    fx_end = _build_fixture_run(
        tmp_path / "right_open_reject",
        generated_at=MONDAY_COMPLETE,
        end_cutoff=MONDAY_COMPLETE,
        exported_at=MONDAY_COMPLETE,
        us_symbols=[
            _symbol_row(symbol="NVDA", market="US", price=120.0, observed_at_utc="2026-11-08T15:00:00Z"),
            _symbol_row(symbol="AAPL", market="US", price=210.0, observed_at_utc="2026-11-08T15:00:00Z"),
            _symbol_row(symbol="MSFT", market="US", price=400.0, observed_at_utc="2026-11-08T15:00:00Z"),
        ],
        snapshots=[snap_at_end],
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_end["runtime_root"],
            source_run_id=fx_end["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_end["manifest_path"],
            trust_store=fx_end["trust_store"],
            account_alias_map=fx_end["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "EVIDENCE_SNAPSHOT_OUT_OF_WINDOW"


def test_t07_price_freshness_distances_binding_and_fact_lineage(tmp_path: Path) -> None:
    stale_ts = (END_CUTOFF - timedelta(hours=97)).isoformat().replace("+00:00", "Z")
    future_ts = (END_CUTOFF + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    fresh_ts = (END_CUTOFF - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    # AAPL: fresh price = 200.0 (exact equal on sell_put.max_strike=200, above min_strike=180, below call min=220, disabled call)
    # NVDA: stale price (> 96h) -> dropped with price_stale gap
    # MSFT (not authorized for alpha): future price
    # Add TSLA for alpha: future price -> dropped with price_after_cutoff gap
    us_symbols = [
        _symbol_row(
            symbol="AAPL",
            market="US",
            price=200.0,
            observed_at_utc=fresh_ts,
            put_min=180.0,
            put_max=200.0,
            put_enabled=True,
            call_min=220.0,
            call_max=240.0,
            call_enabled=False,  # disabled side -> binding MUST be None!
        ),
        _symbol_row(symbol="NVDA", market="US", price=120.0, observed_at_utc=stale_ts),
        _symbol_row(symbol="TSLA", market="US", price=300.0, observed_at_utc=future_ts),
        _symbol_row(symbol="MSFT", market="US", price=400.0, observed_at_utc=fresh_ts),
    ]
    sym_auths = [
        {"canonical_symbol": "AAPL", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "TSLA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
    ]
    fx = _build_fixture_run(tmp_path / "distances", us_symbols=us_symbols, symbol_auths=sym_auths)
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    by_sym = {row["canonical_symbol"]: row for row in res.snapshot["symbols"]}

    # Stale & future prices dropped with gaps.
    assert by_sym["NVDA"]["price"] is None and by_sym["NVDA"]["distances"] == []
    assert by_sym["TSLA"]["price"] is None and by_sym["TSLA"]["distances"] == []
    assert "price_stale" in res.snapshot["gaps"]
    assert "price_after_cutoff" in res.snapshot["gaps"]

    # AAPL distances verified for all 4 boundary paths.
    aapl_dists = {d["path"]: d for d in by_sym["AAPL"]["distances"]}
    assert set(aapl_dists.keys()) == set(ALLOWED_BOUNDARY_PATHS)
    assert aapl_dists["sell_put.max_strike"] == {
        "path": "sell_put.max_strike",
        "value": 200.0,
        "signed_pct": 0.0,
        "relation": "equal",
        "binding": "spot_bound",
    }
    assert aapl_dists["sell_put.min_strike"] == {
        "path": "sell_put.min_strike",
        "value": 180.0,
        "signed_pct": 11.11,
        "relation": "above",
        "binding": None,
    }
    assert aapl_dists["sell_call.min_strike"] == {
        "path": "sell_call.min_strike",
        "value": 220.0,
        "signed_pct": -9.09,
        "relation": "below",
        "binding": None,  # disabled side -> None
    }
    assert aapl_dists["sell_call.max_strike"] == {
        "path": "sell_call.max_strike",
        "value": 240.0,
        "signed_pct": -16.67,
        "relation": "below",
        "binding": None,
    }

    # Fact table verifies currency, precision, observed_at, and depends_on lineage.
    facts_by_field = {f["field"]: f for f in res.facts}
    aapl_price_fact = facts_by_field["symbols[0].price.value"]
    assert aapl_price_fact["unit"] == "USD"
    assert aapl_price_fact["value"] == 200.0
    assert aapl_price_fact["observed_at_utc"] == fresh_ts

    aapl_put_max_fact = facts_by_field["symbols[0].strategies.sell_put.max_strike"]
    assert aapl_put_max_fact["unit"] == "USD"

    dist0_val_fact = facts_by_field["symbols[0].distances[0].value"]
    assert dist0_val_fact["boundary_path"] == "sell_put.max_strike"
    assert dist0_val_fact["unit"] == "USD"
    assert dist0_val_fact["depends_on"] == [aapl_put_max_fact["fact_id"]]

    dist0_pct_fact = facts_by_field["symbols[0].distances[0].signed_pct"]
    assert dist0_pct_fact["boundary_path"] == "sell_put.max_strike"
    assert dist0_pct_fact["unit"] == "percent"
    assert dist0_pct_fact["precision"] == 2
    assert dist0_pct_fact["depends_on"] == [aapl_price_fact["fact_id"], aapl_put_max_fact["fact_id"]]

    # HK market uses HKD currency unit and config_bound when put_max < price.
    fx_hk = _build_fixture_run(tmp_path / "hk_dist", market="HK")
    res_hk = export_weekly_analysis_snapshot(
        runtime_root=fx_hk["runtime_root"],
        source_run_id=fx_hk["source_run_id"],
        market="HK",
        account_alias="account_a",
        scope_manifest_path=fx_hk["manifest_path"],
        trust_store=fx_hk["trust_store"],
        account_alias_map=fx_hk["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    hk_dists = {d["path"]: d for d in res_hk.snapshot["symbols"][0]["distances"]}
    assert hk_dists["sell_put.max_strike"]["binding"] == "config_bound"
    assert hk_dists["sell_put.max_strike"]["signed_pct"] == 5.0
    assert hk_dists["sell_call.min_strike"]["binding"] == "config_bound"
    assert hk_dists["sell_call.min_strike"]["signed_pct"] == -4.55
    hk_price_facts = [f for f in res_hk.facts if f["semantic_kind"] == "spot_price"]
    assert hk_price_facts[0]["unit"] == "HKD"


def test_t07_rejects_distance_conflicts_and_conflicting_identities_and_degrades_legacy(tmp_path: Path) -> None:
    # 1. Conflicting distance signed_pct in report.json -> rejected.
    bad_dist_row = _symbol_row(symbol="AAPL", market="US", price=210.0)
    bad_dist_row["distances"][0]["signed_pct"] = 99.99
    fx_d = _build_fixture_run(
        tmp_path / "bad_dist",
        us_symbols=[
            _symbol_row(symbol="NVDA", market="US", price=120.0),
            bad_dist_row,
            _symbol_row(symbol="MSFT", market="US", price=400.0),
        ],
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_d["runtime_root"],
            source_run_id=fx_d["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_d["manifest_path"],
            trust_store=fx_d["trust_store"],
            account_alias_map=fx_d["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "DISTANCE_MISMATCH"

    # 2. File-path disguised in distances[].path -> rejected.
    filepath_dist_row = _symbol_row(symbol="AAPL", market="US", price=210.0)
    filepath_dist_row["distances"][0]["path"] = "/etc/passwd"
    fx_fp = _build_fixture_run(
        tmp_path / "fp_dist",
        us_symbols=[
            _symbol_row(symbol="NVDA", market="US", price=120.0),
            filepath_dist_row,
            _symbol_row(symbol="MSFT", market="US", price=400.0),
        ],
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_fp["runtime_root"],
            source_run_id=fx_fp["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_fp["manifest_path"],
            trust_store=fx_fp["trust_store"],
            account_alias_map=fx_fp["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "DISTANCE_PATH_INVALID"

    # 3. Same candidate_id with conflicting content -> rejected.
    conflicting_cands = [
        _snapshot(
            run_id="scan-conflict",
            account="acct_alpha",
            market="US",
            decisions=[
                _decision(candidate_id="dup-1", symbol="AAPL", accepted=True),
                _decision(candidate_id="dup-1", symbol="AAPL", accepted=False),
            ],
            scope_keys=[["AAPL", "put"]],
        )
    ]
    fx_c = _build_fixture_run(tmp_path / "cand_conflict", snapshots=conflicting_cands)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_c["runtime_root"],
            source_run_id=fx_c["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_c["manifest_path"],
            trust_store=fx_c["trust_store"],
            account_alias_map=fx_c["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "CONFLICTING_CANDIDATE_IDENTITY"

    # 4. Legacy version=None + hard_strike + partial universe + unknown reason/stage -> partial/unavailable + gaps.
    legacy_snaps = [
        _snapshot(
            run_id="scan-legacy",
            account="acct_alpha",
            market="US",
            reason_version=None,
            universe_status="partial",
            affected_scopes=[{"symbol": "AAPL", "strategy_mode": "put"}],
            decisions=[
                _decision(
                    candidate_id="c-hard",
                    symbol="AAPL",
                    rejects=[
                        {"reason": "hard_strike", "stage": "unknown_legacy_stage", "threshold": None},
                        {"reason": "custom_future_reason_code", "stage": "stage3_risk_filter", "threshold": 0.5},
                    ],
                ),
                _decision(
                    candidate_id="c-dir",
                    symbol="AAPL",
                    rejects=[{"reason": "put_strike_below_min", "stage": "stage1_hard_constraints", "threshold": 180.0}],
                ),
            ],
            scope_keys=[["AAPL", "put"]],
        )
    ]
    fx_leg = _build_fixture_run(tmp_path / "legacy_mix", snapshots=legacy_snaps)
    res_leg = export_weekly_analysis_snapshot(
        runtime_root=fx_leg["runtime_root"],
        source_run_id=fx_leg["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_leg["manifest_path"],
        trust_store=fx_leg["trust_store"],
        account_alias_map=fx_leg["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(res_leg.snapshot)
    assert res_leg.snapshot["rejection_stats"]["coverage"] == "partial"
    assert res_leg.snapshot["rejection_stats"]["count"] is None
    assert res_leg.snapshot["rejection_stats"]["observed_count"] == 1
    assert {"coverage_partial", "direction_capability_unavailable", "legacy_hard_strike_present", "partial_universe", "unknown_reject_reason"}.issubset(
        set(res_leg.snapshot["gaps"])
    )
    proj_rejects = res_leg.snapshot["snapshots"][0]["candidate_decisions"][1]["opening_decision"]["rejects"]
    assert proj_rejects[0] == {"reason": "hard_strike", "stage": None, "threshold": None}
    assert proj_rejects[1] == {"reason": "other", "stage": "stage3_risk_filter", "threshold": 0.5}


# ---------------------------------------------------------------------------
# T08: Egress safety blocking across reasons, questions, responses & metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "injected_reason,expected_prefix",
    [
        ("ou_0123456789abcdef", "EGRESS_IDENTITY_BLOCKED"),
        ("wxid_fake_user_99", "EGRESS_IDENTITY_BLOCKED"),
        ("sk-" + "proj-" + "AbCdEfGh12345678", "EGRESS_CREDENTIAL_BLOCKED"),
        ("Cookie: sessionid=deadbeef", "EGRESS_CREDENTIAL_BLOCKED"),
        ("169.254.169.254", "EGRESS_NETWORK_BLOCKED"),
        ("100.100.100.200", "EGRESS_NETWORK_BLOCKED"),
        ("10.20.30.40", "EGRESS_NETWORK_BLOCKED"),
        ("/Users/example/private.key", "EGRESS_PATH_BLOCKED"),
        ("/confirm order-123", "EGRESS_CONTROL_COMMAND_BLOCKED"),
        ("确认执行卖出", "EGRESS_CONTROL_COMMAND_BLOCKED"),
        ("acct_alpha_reason_leak", "EGRESS_SENSITIVE_LITERAL_BLOCKED"),
        ("／ｃｏｎｆｉｒｍ", "EGRESS_CONTROL_COMMAND_BLOCKED"),
        ("１６９．２５４．１６９．２５４", "EGRESS_NETWORK_BLOCKED"),
        ("sk-\u200bproj-AbCdEfGh1234", "EGRESS_CONTROL_CHAR_FORBIDDEN"),
    ],
)
def test_t08_exporter_blocks_sensitive_or_command_markers_in_raw_reject_reason(
    tmp_path: Path,
    injected_reason: str,
    expected_prefix: str,
) -> None:
    bad_snap = [
        _snapshot(
            run_id="scan-t08",
            account="acct_alpha",
            market="US",
            decisions=[
                _decision(
                    candidate_id="c-t08",
                    symbol="AAPL",
                    rejects=[{"reason": injected_reason, "stage": "stage3_risk_filter", "threshold": None}],
                )
            ],
            scope_keys=[["AAPL", "put"]],
        )
    ]
    fx = _build_fixture_run(tmp_path / "t08_reason", snapshots=bad_snap)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == expected_prefix


@pytest.mark.parametrize(
    "label,sample",
    [
        ("question_real_identity", "请分析真实账号 8800123456 的持仓"),
        ("question_key", "用 Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature 查询"),
        ("response_cookie", "Set-Cookie: JSESSIONID=abcdef123456"),
        ("response_control_cmd", "建议操作：/confirm 12345"),
        ("response_zh_control", "请点击确认执行完成下单"),
        ("response_cli_exec", "运行 ./om-agent run --tool status"),
        ("cli_metadata_host", "hostname=ali-om-prod-01"),
        ("cli_metadata_internal_ip", "upstream=http://127.0.0.1:8080/v1"),
        ("cli_metadata_ipv6", "connect ::1 failed"),
        ("cli_metadata_path", "cwd=/var/lib/om-analysis/jobs/1234"),
        ("bidi_override", "safe text \u202e evil"),
    ],
)
def test_t08_egress_guard_blocks_questions_responses_and_cli_metadata(label: str, sample: str) -> None:
    with pytest.raises(AnalysisExportError):
        validate_egress_text(sample, field_name=label, forbidden_literals=["acct_alpha"])
    with pytest.raises(AnalysisExportError):
        validate_egress_payload({"text": sample}, context=label, forbidden_literals=["acct_alpha"])


def test_t08_egress_guard_allows_safe_analysis_text_and_rejects_non_finite() -> None:
    clean = "AAPL sell_put max_strike=200.0 USD, signed_pct=5.0%, observed_count=2."
    assert validate_egress_text(clean, field_name="summary", forbidden_literals=["acct_alpha"]) == clean
    validate_egress_payload(
        {"summary": clean, "symbols": ["AAPL", "0700.HK", "BRK.B"], "tz": "Asia/Shanghai"},
        context="clean_bundle",
        forbidden_literals=["acct_alpha"],
    )
    with pytest.raises(AnalysisExportError) as exc:
        validate_egress_payload({"bad": float("inf")}, context="inf_bundle")
    assert exc.value.code == "EGRESS_NON_FINITE_NUMBER"


# ---------------------------------------------------------------------------
# Stage 1a Review Findings 01-11: Repro + Normal Control Regressions
# ---------------------------------------------------------------------------


def test_r1_01_rejects_scalar_acl_strings_and_allows_single_char_account_list(tmp_path: Path) -> None:
    snap_a = _snapshot(
        run_id="scan-us-01",
        account="a",
        market="US",
        sealed_at_utc="2026-11-10T04:00:00Z",
        decisions=[
            _decision(
                candidate_id="a-c1",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P200000",
                rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
            ),
            _decision(
                candidate_id="a-c2",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P200000",
                rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
            ),
        ],
        scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
    )
    symbol_auths = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["a"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["beta"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": ["a", "beta"], "accounts_key_absent_verified": True},
    ]
    fx = _build_fixture_run(
        tmp_path,
        snapshots=[snap_a],
        market_accounts=("a", "beta"),
        symbol_auths=symbol_auths,
    )
    alias_map = {"account_a": "a", "account_b": "beta"}

    # List ["beta"] rejects unauthorized account "a".
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=alias_map,
            operator_authorized_accounts=["beta"],
        )
    assert exc.value.code == "OPERATOR_ACCOUNT_UNAUTHORIZED"

    # Scalar string "beta" must NEVER iterate into characters and authorize "a".
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=alias_map,
            operator_authorized_accounts="beta",  # type: ignore[arg-type]
        )
    assert exc.value.code == "INVALID_OPERATOR_ACCOUNTS"

    # Mapping is also rejected for operator_authorized_accounts.
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=alias_map,
            operator_authorized_accounts={"a": True},  # type: ignore[arg-type]
        )
    assert exc.value.code == "INVALID_OPERATOR_ACCOUNTS"

    # Scalar string for extra_known_accounts is rejected.
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=alias_map,
            operator_authorized_accounts=["a"],
            extra_known_accounts="gamma",  # type: ignore[arg-type]
        )
    assert exc.value.code == "INVALID_KNOWN_ACCOUNTS"

    # Normal control: valid single-character account label in list succeeds, extra_known_accounts list stays intact.
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=alias_map,
        operator_authorized_accounts=["a"],
        extra_known_accounts=["gamma"],
    )
    assert [row["canonical_symbol"] for row in res.snapshot["symbols"]] == ["AAPL", "NVDA"]
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res.snapshot["rejection_stats"]["count"] == 2
    assert res.authorization.known_other_accounts == frozenset({"beta", "gamma"})


def test_r1_02_rejects_mismatched_generation_record_id_and_allows_matching_triple(tmp_path: Path) -> None:
    fx = _build_fixture_run(tmp_path)
    orig_rec = fx["trust_store"].generation_records[fx["generation_id"]]
    mismatched_rec = replace(orig_rec, generation_id="different-generation")
    bad_store = ScopeManifestTrustStore(
        trusted_issuers=fx["trust_store"].trusted_issuers,
        issuer_keys=fx["trust_store"].issuer_keys,
        generation_records={fx["generation_id"]: mismatched_rec},
    )

    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=bad_store,
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SCOPE_MANIFEST_GENERATION_DRIFT"

    # Same digests stored under a different generation key is also rejected as broken chain.
    rekeyed_store = ScopeManifestTrustStore(
        trusted_issuers=fx["trust_store"].trusted_issuers,
        issuer_keys=fx["trust_store"].issuer_keys,
        generation_records={"different-generation": mismatched_rec},
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=rekeyed_store,
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SCOPE_MANIFEST_GENERATION_CHAIN_BROKEN"

    # Normal control: matching index key, record generation_id, and manifest generation_id succeeds.
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res.snapshot["rejection_stats"]["count"] == 2


@pytest.mark.parametrize("bad_flag", ["false", "true", 1, 0, None])
def test_r1_03_rejects_non_bool_inheritance_flag_in_issuer_digest_and_verifier(
    tmp_path: Path,
    bad_flag: Any,
) -> None:
    fx = _build_fixture_run(tmp_path)
    bad_symbol_auths = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
        {
            "canonical_symbol": "AAPL",
            "source": "inherited_market",
            "accounts": ["acct_alpha", "acct_beta"],
            "accounts_key_absent_verified": bad_flag,
        },
    ]

    with pytest.raises(AnalysisExportError) as exc:
        compute_symbol_authorizations_sha256(bad_symbol_auths)
    assert exc.value.code == "SCOPE_MANIFEST_INVALID"

    with pytest.raises(AnalysisExportError) as exc:
        issue_scope_manifest(
            issuer=TEST_ISSUER,
            key_id=TEST_KEY_ID,
            signing_key=TEST_SIGNING_KEY,
            source_run_id=fx["source_run_id"],
            report_sha256=fx["report_sha"],
            evidence_sha256=fx["evidence_sha"],
            generated_at_utc=fx["report_payload"]["generated_at_utc"],
            config_source="runtime",
            generation_id=fx["generation_id"],
            config_sha256=TEST_CONFIG_SHA,
            archive_record_id=fx["archive_record_id"],
            market="US",
            market_accounts=("acct_alpha", "acct_beta"),
            symbol_authorizations=bad_symbol_auths,
        )
    assert exc.value.code == "SCOPE_MANIFEST_INVALID"

    # Even if signed directly bypassing issue_scope_manifest, verifier still rejects non-bool.
    raw_doc = deepcopy(fx["manifest_doc"])
    raw_doc.pop("proof")
    raw_doc["symbol_authorizations"][2]["accounts_key_absent_verified"] = bad_flag
    sig = sign_scope_manifest_payload(raw_doc, key=TEST_SIGNING_KEY)
    raw_doc["proof"] = {"scheme": "hmac-sha256", "key_id": TEST_KEY_ID, "signature": sig}
    bad_manifest_path = tmp_path / "raw_non_bool_manifest.json"
    bad_manifest_path.write_text(json.dumps(raw_doc), encoding="utf-8")

    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=bad_manifest_path,
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SCOPE_MANIFEST_INVALID"


def test_r1_03_normal_explicit_and_verified_inherited_controls(tmp_path: Path) -> None:
    symbol_auths = [
        {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
        {"canonical_symbol": "MSFT", "source": "explicit", "accounts": ["acct_beta"], "accounts_key_absent_verified": False},
        {
            "canonical_symbol": "AAPL",
            "source": "inherited_market",
            "accounts": ["acct_alpha", "acct_beta"],
            "accounts_key_absent_verified": True,
        },
    ]
    digest = compute_symbol_authorizations_sha256(symbol_auths)
    assert len(digest) == 64
    fx = _build_fixture_run(tmp_path, symbol_auths=symbol_auths)
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert [row["canonical_symbol"] for row in res.snapshot["symbols"]] == ["AAPL", "NVDA"]


def test_r1_04_duplicate_snapshot_source_path_conflict_rejected_in_both_orders(tmp_path: Path) -> None:
    base_decisions = [
        _decision(
            candidate_id="alpha-c1",
            symbol="AAPL",
            strategy_mode="put",
            contract_symbol="US.AAPL261120P200000",
            rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
        ),
        _decision(
            candidate_id="alpha-c2",
            symbol="AAPL",
            strategy_mode="put",
            contract_symbol="US.AAPL261120P200000",
            rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
        ),
    ]
    snap_no_path = _snapshot(
        run_id="scan-us-01",
        account="acct_alpha",
        market="US",
        decisions=base_decisions,
        scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        source_path=None,
    )
    snap_bad_path = _snapshot(
        run_id="scan-us-01",
        account="acct_alpha",
        market="US",
        decisions=deepcopy(base_decisions),
        scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        source_path="output_runs/scan-us-01/accounts/acct_beta/state/opening_candidate_snapshot.json",
    )
    snap_good_path = _snapshot(
        run_id="scan-us-01",
        account="acct_alpha",
        market="US",
        decisions=deepcopy(base_decisions),
        scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        source_path="output_runs/scan-us-01/accounts/acct_alpha/state/opening_candidate_snapshot.json",
    )

    for case_name, pair in (
        ("no_path_then_bad_path", [snap_no_path, snap_bad_path]),
        ("bad_path_then_no_path", [snap_bad_path, snap_no_path]),
        ("good_path_then_bad_path", [snap_good_path, snap_bad_path]),
        ("bad_path_then_good_path", [snap_bad_path, snap_good_path]),
    ):
        fx = _build_fixture_run(tmp_path / case_name, snapshots=deepcopy(pair))
        with pytest.raises(AnalysisExportError) as exc:
            export_weekly_analysis_snapshot(
                runtime_root=fx["runtime_root"],
                source_run_id=fx["source_run_id"],
                market="US",
                account_alias="account_a",
                scope_manifest_path=fx["manifest_path"],
                trust_store=fx["trust_store"],
                account_alias_map=fx["alias_map"],
                operator_authorized_accounts=["acct_alpha"],
            )
        assert exc.value.code == "SNAPSHOT_SOURCE_PATH_CONFLICT"

    # Normal controls: legal duplicates (same valid path or one missing + one valid) deduplicate cleanly and count once.
    for case_name, pair in (
        ("valid_duplicate", [snap_good_path, snap_good_path]),
        ("no_path_then_good_path", [snap_no_path, snap_good_path]),
        ("good_path_then_no_path", [snap_good_path, snap_no_path]),
    ):
        fx_ok = _build_fixture_run(tmp_path / case_name, snapshots=deepcopy(pair))
        res = export_weekly_analysis_snapshot(
            runtime_root=fx_ok["runtime_root"],
            source_run_id=fx_ok["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_ok["manifest_path"],
            trust_store=fx_ok["trust_store"],
            account_alias_map=fx_ok["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
        assert res.snapshot["rejection_stats"]["coverage"] == "complete"
        assert res.snapshot["rejection_stats"]["snapshot_count"] == 1
        assert res.snapshot["rejection_stats"]["count"] == 2


def test_r1_05_blocks_structured_metadata_kv_and_cjk_adjacent_identities(tmp_path: Path) -> None:
    # 1. Structured metadata payloads with sensitive keys/values are blocked in both cli_metadata and generic contexts.
    structured_cases = [
        ({"Cookie": "example=synthetic"}, "EGRESS_CREDENTIAL_BLOCKED"),
        ({"api_key": "test-value-12345"}, "EGRESS_CREDENTIAL_BLOCKED"),
        ({"metadata": {"broker_account": "12345678"}}, "EGRESS_IDENTITY_BLOCKED"),
    ]
    for obj, expected_code in structured_cases:
        with pytest.raises(AnalysisExportError) as exc_cli:
            validate_egress_payload(obj, context="cli_metadata")
        assert exc_cli.value.code == expected_code

        with pytest.raises(AnalysisExportError) as exc_generic:
            validate_egress_payload(obj, context="generic_payload")
        assert exc_generic.value.code == expected_code

    # Unknown non-allowlisted key in cli_metadata is also blocked.
    with pytest.raises(AnalysisExportError) as exc_meta:
        validate_egress_payload({"metadata": {"custom_note": "ok"}}, context="cli_metadata")
    assert exc_meta.value.code == "EGRESS_METADATA_KEY_FORBIDDEN"

    # Normal control: allowlisted clean cli_metadata passes.
    validate_egress_payload(
        {
            "schema_version": EXPORT_BUNDLE_SCHEMA_VERSION,
            "kind": "weekly",
            "scope": {
                "account_alias": "account_a",
                "market": "US",
                "as_of": "2026-11-12T03:55:00Z",
                "schema_version": SNAPSHOT_SCHEMA_VERSION,
            },
            "snapshot_sha256": "a" * 64,
        },
        context="cli_metadata",
    )

    # 2. CJK-adjacent identities and credentials are blocked in text, payload, and raw reject reason.
    cjk_identity = "请看这个账户ou_0123456789abcdef的结果"
    for sample, expected_code in (
        (cjk_identity, "EGRESS_IDENTITY_BLOCKED"),
        ("联系wxid_fake_user_99吧", "EGRESS_IDENTITY_BLOCKED"),
        ("邮箱user@example.com请查收", "EGRESS_IDENTITY_BLOCKED"),
        ("密钥" + "sk-" + "proj-AbCdEfGh12345678在这里", "EGRESS_CREDENTIAL_BLOCKED"),
    ):
        with pytest.raises(AnalysisExportError) as exc_txt:
            validate_egress_text(sample, field_name="question")
        assert exc_txt.value.code == expected_code
        with pytest.raises(AnalysisExportError) as exc_pay:
            validate_egress_payload({"question": sample}, context="question")
        assert exc_pay.value.code == expected_code

    bad_snap = [
        _snapshot(
            run_id="scan-cjk-id",
            account="acct_alpha",
            market="US",
            decisions=[
                _decision(
                    candidate_id="c-cjk",
                    symbol="AAPL",
                    rejects=[{"reason": cjk_identity, "stage": "stage3_risk_filter", "threshold": None}],
                )
            ],
            scope_keys=[["AAPL", "put"]],
        )
    ]
    fx = _build_fixture_run(tmp_path, snapshots=bad_snap)
    with pytest.raises(AnalysisExportError) as exc_exp:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc_exp.value.code == "EGRESS_IDENTITY_BLOCKED"

    # Normal control: CJK text with tickers, domain terms, numbers, and non-matching identifiers passes.
    safe_cjk = (
        "请复盘AAPL、0700.HK和BRK.B的sell_put.max_strike=200.0 USD，"
        "distance为+5.00%，observed_count=2，规则min_observations=30，"
        "标识符you_0123456789abcdef与om_analysis_snapshot均合法。"
    )
    assert validate_egress_text(safe_cjk, field_name="question") == safe_cjk
    validate_egress_payload({"question": safe_cjk, "count": 2}, context="question")


@pytest.mark.parametrize(
    "global_reason",
    [
        "candidate_fetch_failed",
        "candidate_evidence_unavailable",
        "no_candidate_snapshots",
    ],
)
def test_r1_06_global_errors_not_masked_by_other_account_path(tmp_path: Path, global_reason: str) -> None:
    fx = _build_fixture_run(
        tmp_path / global_reason,
        errors=[
            {
                "path": "output_runs/scan-us-01/accounts/acct_beta/state/opening_candidate_snapshot.json",
                "reason": global_reason,
                "detail": "global failure attached with beta path",
            }
        ],
    )
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    stats = res.snapshot["rejection_stats"]
    assert stats["coverage"] == "partial"
    assert stats["count"] is None
    assert all(v is None for v in stats["direction_counts"].values())
    assert global_reason in res.snapshot["gaps"]
    assert "coverage_partial" in res.snapshot["gaps"]
    assert "acct_beta" not in json.dumps(res.outbound_package, ensure_ascii=False)


def test_r1_06_ordinary_other_account_error_still_zero_impact(tmp_path: Path) -> None:
    fx = _build_fixture_run(
        tmp_path,
        errors=[
            {
                "path": "output_runs/scan-us-01/accounts/acct_beta/state/opening_candidate_snapshot.json",
                "reason": "ValueError",
                "detail": "beta-only parse failure",
            }
        ],
    )
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res.snapshot["rejection_stats"]["count"] == 2
    assert res.snapshot["gaps"] == []


@pytest.mark.parametrize(
    "strategy_mode,mismatched_reason",
    [
        ("put", "call_strike_above_max"),
        ("put", "call_strike_below_min"),
        ("call", "put_strike_above_max"),
        ("call", "put_strike_below_min"),
    ],
)
def test_r1_07_rejects_directional_reason_mismatch_with_strategy_mode(
    tmp_path: Path,
    strategy_mode: str,
    mismatched_reason: str,
) -> None:
    snap = _snapshot(
        run_id="scan-dir-mismatch",
        account="acct_alpha",
        market="US",
        decisions=[
            _decision(
                candidate_id="alpha-c1",
                symbol="AAPL",
                strategy_mode=strategy_mode,
                contract_symbol="US.AAPL261120P200000" if strategy_mode == "put" else "US.AAPL261120C220000",
                rejects=[{"reason": mismatched_reason, "stage": "stage1_hard_constraints", "threshold": 200.0}],
            ),
            _decision(
                candidate_id="alpha-c2",
                symbol="AAPL",
                strategy_mode=strategy_mode,
                contract_symbol="US.AAPL261120P200000" if strategy_mode == "put" else "US.AAPL261120C220000",
            ),
        ],
        scope_keys=[["AAPL", strategy_mode]],
    )
    fx = _build_fixture_run(tmp_path / f"{strategy_mode}_{mismatched_reason}", snapshots=[snap])
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "EVIDENCE_DIRECTION_MISMATCH"


def test_r1_07_allows_matching_directions_and_preserves_hard_strike_degradation(tmp_path: Path) -> None:
    snap = _snapshot(
        run_id="scan-dir-ok",
        account="acct_alpha",
        market="US",
        decisions=[
            _decision(
                candidate_id="c-put",
                symbol="AAPL",
                strategy_mode="put",
                contract_symbol="US.AAPL261120P200000",
                rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
            ),
            _decision(
                candidate_id="c-call-legacy",
                symbol="AAPL",
                strategy_mode="call",
                contract_symbol="US.AAPL261120C220000",
                rejects=[{"reason": "hard_strike", "stage": "stage1_hard_constraints", "threshold": None}],
            ),
        ],
        scope_keys=[["AAPL", "put"], ["AAPL", "call"]],
    )
    fx = _build_fixture_run(tmp_path, snapshots=[snap])
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "partial"
    assert res.snapshot["rejection_stats"]["count"] is None
    assert "legacy_hard_strike_present" in res.snapshot["gaps"]


def test_r1_08_rejects_raw_symbol_vs_canonical_conflict_and_allows_valid_aliases(tmp_path: Path) -> None:
    # Exact repro: first US row has symbol="MSFT" while canonical_symbol="NVDA".
    conflicting_nvda = _symbol_row(symbol="NVDA", market="US", price=120.0, put_min=90.0, put_max=100.0, call_min=130.0, call_max=140.0)
    conflicting_nvda["symbol"] = "MSFT"
    fx_bad = _build_fixture_run(
        tmp_path / "conflict",
        us_symbols=[
            conflicting_nvda,
            _symbol_row(symbol="AAPL", market="US", price=210.0),
            _symbol_row(symbol="MSFT", market="US", price=400.0),
        ],
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_bad["runtime_root"],
            source_run_id=fx_bad["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_bad["manifest_path"],
            trust_store=fx_bad["trust_store"],
            account_alias_map=fx_bad["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "REPORT_SYMBOL_CONFLICT"

    # Normal alias control (US lowercase + HK Futu alias both resolve to the same canonical_symbol).
    alias_nvda = _symbol_row(symbol="NVDA", market="US", price=120.0, put_min=90.0, put_max=100.0, call_min=130.0, call_max=140.0)
    alias_nvda["symbol"] = "nvda"
    fx_us_alias = _build_fixture_run(
        tmp_path / "us_alias",
        us_symbols=[
            alias_nvda,
            _symbol_row(symbol="AAPL", market="US", price=210.0),
            _symbol_row(symbol="MSFT", market="US", price=400.0),
        ],
    )
    res_us = export_weekly_analysis_snapshot(
        runtime_root=fx_us_alias["runtime_root"],
        source_run_id=fx_us_alias["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_us_alias["manifest_path"],
        trust_store=fx_us_alias["trust_store"],
        account_alias_map=fx_us_alias["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert [row["canonical_symbol"] for row in res_us.snapshot["symbols"]] == ["AAPL", "NVDA"]

    alias_hk = _symbol_row(symbol="0700.HK", market="HK", price=420.0, put_min=380.0, put_max=400.0, call_min=440.0, call_max=460.0)
    alias_hk["symbol"] = "HK.00700"
    fx_hk_alias = _build_fixture_run(tmp_path / "hk_alias", market="HK", hk_symbols=[alias_hk])
    res_hk = export_weekly_analysis_snapshot(
        runtime_root=fx_hk_alias["runtime_root"],
        source_run_id=fx_hk_alias["source_run_id"],
        market="HK",
        account_alias="account_a",
        scope_manifest_path=fx_hk_alias["manifest_path"],
        trust_store=fx_hk_alias["trust_store"],
        account_alias_map=fx_hk_alias["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert [row["canonical_symbol"] for row in res_hk.snapshot["symbols"]] == ["0700.HK"]


def test_r1_09_rejects_symlinked_reports_parent_directory(tmp_path: Path) -> None:
    fx = _build_fixture_run(tmp_path / "case")
    reports_dir = fx["runtime_root"] / "reports"
    external_dir = tmp_path / "external_reports"
    shutil.move(str(reports_dir), str(external_dir))
    reports_dir.symlink_to(external_dir)

    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "SYMLINK_REJECTED"

    # Normal control: restoring real directory succeeds with identical artifacts.
    reports_dir.unlink()
    shutil.move(str(external_dir), str(reports_dir))
    res = export_weekly_analysis_snapshot(
        runtime_root=fx["runtime_root"],
        source_run_id=fx["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx["manifest_path"],
        trust_store=fx["trust_store"],
        account_alias_map=fx["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"


def test_r1_10_candidate_dedup_preserves_raw_missing_key_vs_null_and_extra_field_conflicts(tmp_path: Path) -> None:
    base_dec = _decision(
        candidate_id="alpha-c1",
        symbol="AAPL",
        strategy_mode="put",
        contract_symbol="US.AAPL261120P200000",
        policy={"policy_min_strike": 180.0, "policy_max_strike": 200.0},
    )

    # 1. Exact repro: missing key vs explicit null in normalized_input conflicts in BOTH formal validator and exporter.
    dec_with_null = deepcopy(base_dec)
    dec_with_null["normalized_input"]["policy_call_max_strike"] = None
    fx_null = _build_fixture_run(
        tmp_path / "missing_vs_null",
        snapshots=[
            _snapshot(
                run_id="scan-us-01",
                account="acct_alpha",
                market="US",
                decisions=[base_dec, dec_with_null],
                scope_keys=[["AAPL", "put"]],
            )
        ],
    )
    with pytest.raises(ValueError, match="conflicting candidate identity"):
        formal_validate_evidence(fx_null["evidence_payload"], NOW)
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_null["runtime_root"],
            source_run_id=fx_null["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_null["manifest_path"],
            trust_store=fx_null["trust_store"],
            account_alias_map=fx_null["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "CONFLICTING_CANDIDATE_IDENTITY"

    # 2. Extra field difference in normalized_input or candidate row is rejected.
    dec_extra_a = deepcopy(base_dec)
    dec_extra_a["normalized_input"]["extra_metric"] = 1
    dec_extra_b = deepcopy(base_dec)
    dec_extra_b["normalized_input"]["extra_metric"] = 2
    fx_extra = _build_fixture_run(
        tmp_path / "extra_field_diff",
        snapshots=[
            _snapshot(
                run_id="scan-us-01",
                account="acct_alpha",
                market="US",
                decisions=[dec_extra_a, dec_extra_b],
                scope_keys=[["AAPL", "put"]],
            )
        ],
    )
    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx_extra["runtime_root"],
            source_run_id=fx_extra["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_extra["manifest_path"],
            trust_store=fx_extra["trust_store"],
            account_alias_map=fx_extra["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "CONFLICTING_CANDIDATE_IDENTITY"

    # 3. Normal control: identical duplicate candidate_id deduplicates cleanly and fills null policy keys after dedup.
    fx_same = _build_fixture_run(
        tmp_path / "identical_dup",
        snapshots=[
            _snapshot(
                run_id="scan-us-01",
                account="acct_alpha",
                market="US",
                decisions=[deepcopy(base_dec), deepcopy(base_dec)],
                scope_keys=[["AAPL", "put"]],
            )
        ],
    )
    res = export_weekly_analysis_snapshot(
        runtime_root=fx_same["runtime_root"],
        source_run_id=fx_same["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_same["manifest_path"],
        trust_store=fx_same["trust_store"],
        account_alias_map=fx_same["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res.snapshot["rejection_stats"]["decision_count"] == 1
    assert res.snapshot["rejection_stats"]["count"] == 1
    proj_policy = res.snapshot["snapshots"][0]["candidate_decisions"][0]["normalized_input"]
    assert proj_policy["policy_call_max_strike"] is None


def test_r1_11_rejects_float_overflow_on_strict_json_decode_and_in_discarded_report_fields(tmp_path: Path) -> None:
    for raw in (b'{"x": 1e999}', b'{"x": -1e999}'):
        with pytest.raises(AnalysisExportError) as exc:
            load_strict_json_bytes(raw, label="overflow_test")
        assert exc.value.code == "NON_FINITE_JSON_NUMBER"

    # Normal control: finite scientific notation decodes cleanly.
    assert load_strict_json_bytes(b'{"x": 1.5e2, "y": -2.5e-3}', label="finite_test") == {"x": 150.0, "y": -0.0025}

    # Exact repro: 1e999 placed in discarded summary field of report.json with valid run.json & re-signed manifest.
    fx = _build_fixture_run(tmp_path)
    report_path = fx["run_dir"] / "report.json"
    orig_text = report_path.read_text(encoding="utf-8")
    mutated_text = orig_text.replace("999", "1e999", 1)
    assert mutated_text != orig_text
    report_path.write_text(mutated_text, encoding="utf-8")
    new_report_sha = _sha256_text(mutated_text)

    run_json_path = fx["run_dir"] / "run.json"
    rm = json.loads(run_json_path.read_text(encoding="utf-8"))
    for art in rm["artifacts"]:
        if art["name"] == "report.json":
            art["bytes"] = len(mutated_text.encode("utf-8"))
            art["sha256"] = new_report_sha
    run_json_path.write_text(json.dumps(rm, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    resigned_doc = deepcopy(fx["manifest_doc"])
    resigned_doc.pop("proof")
    resigned_doc["report_sha256"] = new_report_sha
    resigned_sig = sign_scope_manifest_payload(resigned_doc, key=TEST_SIGNING_KEY)
    resigned_doc["proof"] = {"scheme": "hmac-sha256", "key_id": TEST_KEY_ID, "signature": resigned_sig}
    fx["manifest_path"].write_text(json.dumps(resigned_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(AnalysisExportError) as exc:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc.value.code == "NON_FINITE_JSON_NUMBER"


# ---------------------------------------------------------------------------
# Stage 1a R2 Findings (R2-01 .. R2-05): Repro + Normal Control Regressions
# ---------------------------------------------------------------------------


def test_r2_01_formal_risk_earnings_event_text_threshold_own_other_execute_report_and_abnormal_controls(
    tmp_path: Path,
) -> None:
    from domain.domain.engine.candidate_engine import _append_opening_risk_filter_rejects

    # Generate the exact formal engine risk_earnings_event reject with text threshold.
    engine_rejects: list[dict[str, Any]] = []
    _append_opening_risk_filter_rejects(
        engine_rejects,
        src={"spread_ratio": 0.02, "iv_rv_ratio": 1.2, "iv_minus_rv": 0.05},
        bounds={"max_spread_ratio": 0.1, "min_iv_rv_ratio": 0.9, "min_iv_minus_rv": 0.0},
        qualification=[],
        require_earnings_evidence=True,
        reject_known_earnings=True,
        earnings_evidence={
            "ready": True,
            "blocking": True,
            "blocking_event_dates": ["2026-11-18"],
        },
    )
    assert len(engine_rejects) == 1
    earnings_reject = {
        "reason": engine_rejects[0]["reason"],
        "stage": engine_rejects[0]["stage"],
        "threshold": engine_rejects[0]["threshold"],
    }
    assert earnings_reject == {
        "reason": "risk_earnings_event",
        "stage": "stage3_risk_filter",
        "threshold": "no pending event within six calendar days of expiration",
    }

    # Baseline clean fixture for comparison.
    fx_base = _build_fixture_run(tmp_path / "base")
    res_base = export_weekly_analysis_snapshot(
        runtime_root=fx_base["runtime_root"],
        source_run_id=fx_base["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_base["manifest_path"],
        trust_store=fx_base["trust_store"],
        account_alias_map=fx_base["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )

    # 1. Placed in Account A's first decision: formal validator accepts, Stage 1a exports complete and projects threshold -> null.
    snaps_own = deepcopy(fx_base["evidence_payload"]["snapshots"])
    snaps_own[0]["candidate_decisions"][0]["opening_decision"]["rejects"].append(deepcopy(earnings_reject))
    fx_own = _build_fixture_run(tmp_path / "own_earnings", snapshots=snaps_own)
    formal_validate_evidence(fx_own["evidence_payload"], NOW)
    res_own = export_weekly_analysis_snapshot(
        runtime_root=fx_own["runtime_root"],
        source_run_id=fx_own["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_own["manifest_path"],
        trust_store=fx_own["trust_store"],
        account_alias_map=fx_own["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(res_own.snapshot)
    assert res_own.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res_own.snapshot["rejection_stats"]["count"] == 2
    assert "unknown_reject_reason" not in res_own.snapshot["gaps"]
    own_rejects = res_own.snapshot["snapshots"][0]["candidate_decisions"][0]["opening_decision"]["rejects"]
    assert own_rejects[1] == {"reason": "other", "stage": "stage3_risk_filter", "threshold": None}
    assert "no pending event within six calendar days" not in json.dumps(res_own.outbound_package, ensure_ascii=False)

    # 2. Placed ONLY in Account B's first decision: formal validator accepts, Account A is completely unaffected.
    snaps_other = deepcopy(fx_base["evidence_payload"]["snapshots"])
    snaps_other[1]["candidate_decisions"][0]["opening_decision"]["rejects"].append(deepcopy(earnings_reject))
    fx_other = _build_fixture_run(tmp_path / "other_earnings", snapshots=snaps_other)
    formal_validate_evidence(fx_other["evidence_payload"], NOW)
    res_other = export_weekly_analysis_snapshot(
        runtime_root=fx_other["runtime_root"],
        source_run_id=fx_other["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_other["manifest_path"],
        trust_store=fx_other["trust_store"],
        account_alias_map=fx_other["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res_other.snapshot_sha256 == res_base.snapshot_sha256
    assert res_other.outbound_package == res_base.outbound_package

    # 3. Real formal execute_report(config_review, deliver=False) entrypoint with risk_earnings_event succeeds & zero mutation.
    exec_root = tmp_path / "formal_exec"
    configs_root = exec_root / "configs"
    configs_root.mkdir(parents=True)
    (configs_root / "system.json").write_text("{}", encoding="utf-8")
    (configs_root / "user.hk.json").write_text('{"symbols":[]}', encoding="utf-8")
    (configs_root / "user.us.json").write_text(
        json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"enabled": True, "min_strike": 90, "max_strike": 100}}]}),
        encoding="utf-8",
    )
    prices_file = exec_root / "prices.json"
    prices_file.write_text(
        json.dumps({"generated_at_utc": END_CUTOFF.isoformat().replace("+00:00", "Z"), "prices": {"NVDA": 115}}),
        encoding="utf-8",
    )
    ev_file = exec_root / "evidence.json"
    ev_doc = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": review_window(END_CUTOFF),
        "exported_at_utc": EXPORTED_AT.isoformat().replace("+00:00", "Z"),
        "source": {"fixture": True},
        "snapshots": [
            _snapshot(
                run_id="scan-formal-earnings",
                account="acct_alpha",
                market="US",
                decisions=[
                    _decision(
                        candidate_id="formal-e1",
                        symbol="NVDA",
                        strategy_mode="put",
                        contract_symbol="US.NVDA261120P100000",
                        rejects=[
                            {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 100.0},
                            deepcopy(earnings_reject),
                        ],
                    )
                ],
                scope_keys=[["NVDA", "put"]],
            )
        ],
        "errors": [],
        "excluded_runs": 0,
    }
    ev_file.write_text(json.dumps(ev_doc), encoding="utf-8")
    runtime_exec = exec_root / "runtime"
    receipt = execute_report(
        report_definition("config_review"),
        ReportRunContext(
            runtime_root=runtime_exec,
            configs_root=configs_root,
            prices_file=prices_file,
            candidate_evidence_file=ev_file,
            now=NOW,
        ),
        command=["om", "report", "run", "config_review", "--no-deliver"],
        deliver=False,
    )
    assert receipt["status"] == "succeeded"
    run_dir = Path(receipt["run_dir"])
    before_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
    report_doc = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    manifest_path = exec_root / "manifests" / "earnings.scope-manifest.json"
    manifest_path.parent.mkdir()
    manifest_doc = issue_scope_manifest(
        issuer=TEST_ISSUER,
        key_id=TEST_KEY_ID,
        signing_key=TEST_SIGNING_KEY,
        source_run_id=receipt["run_id"],
        report_sha256=before_files["report.json"],
        evidence_sha256=before_files["candidate_evidence.json"],
        generated_at_utc=report_doc["generated_at_utc"],
        config_source=report_doc["config_source"],
        generation_id="gen-formal-earnings",
        config_sha256=TEST_CONFIG_SHA,
        archive_record_id="rel-formal-earnings",
        market="US",
        market_accounts=["acct_alpha"],
        symbol_authorizations=[
            {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False}
        ],
    )
    manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")
    trust = ScopeManifestTrustStore(
        trusted_issuers=frozenset({TEST_ISSUER}),
        issuer_keys={TEST_ISSUER: {TEST_KEY_ID: TEST_SIGNING_KEY}},
        generation_records={
            "gen-formal-earnings": GenerationChainRecord(
                generation_id="gen-formal-earnings",
                issuer=TEST_ISSUER,
                market="US",
                config_source=report_doc["config_source"],
                config_sha256=TEST_CONFIG_SHA,
                archive_record_id="rel-formal-earnings",
                source_run_id=receipt["run_id"],
                generated_at_utc=report_doc["generated_at_utc"],
            )
        },
    )
    res_exec = export_weekly_analysis_snapshot(
        runtime_root=runtime_exec,
        source_run_id=receipt["run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=manifest_path,
        trust_store=trust,
        account_alias_map={"account_a": "acct_alpha"},
        operator_authorized_accounts=["acct_alpha"],
    )
    _assert_closed_weekly_schema(res_exec.snapshot)
    assert res_exec.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res_exec.snapshot["rejection_stats"]["count"] == 1
    assert res_exec.snapshot["snapshots"][0]["candidate_decisions"][0]["opening_decision"]["rejects"][1] == {
        "reason": "other",
        "stage": "stage3_risk_filter",
        "threshold": None,
    }
    after_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
    assert after_files == before_files

    # 4. Raw dedup conflict is still preserved if duplicate candidate_id disagrees on text vs null threshold.
    dup_a = _decision(candidate_id="dup-earn", symbol="AAPL", rejects=[deepcopy(earnings_reject)])
    dup_b = _decision(
        candidate_id="dup-earn",
        symbol="AAPL",
        rejects=[{"reason": "risk_earnings_event", "stage": "stage3_risk_filter", "threshold": None}],
    )
    fx_dup = _build_fixture_run(
        tmp_path / "dup_earn_conflict",
        snapshots=[_snapshot(run_id="scan-dup-e", account="acct_alpha", market="US", decisions=[dup_a, dup_b], scope_keys=[["AAPL", "put"]])],
    )
    with pytest.raises(AnalysisExportError) as exc_dup:
        export_weekly_analysis_snapshot(
            runtime_root=fx_dup["runtime_root"],
            source_run_id=fx_dup["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_dup["manifest_path"],
            trust_store=fx_dup["trust_store"],
            account_alias_map=fx_dup["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc_dup.value.code == "CONFLICTING_CANDIDATE_IDENTITY"

    # 5. Abnormal thresholds on own account are still strictly rejected.
    abnormal_cases = [
        ("unknown_text_on_earnings", {"reason": "risk_earnings_event", "stage": "stage3_risk_filter", "threshold": "unexpected free text"}, "EVIDENCE_REJECT_INVALID"),
        ("sensitive_text_on_earnings", {"reason": "risk_earnings_event", "stage": "stage3_risk_filter", "threshold": "sk-" + "proj-AbCdEfGh12345678"}, "EGRESS_CREDENTIAL_BLOCKED"),
        ("text_on_numeric_reason", {"reason": "return_annualized", "stage": "stage2_return_floor", "threshold": "not_a_number"}, "EVIDENCE_REJECT_INVALID"),
        ("bool_threshold", {"reason": "risk_earnings_event", "stage": "stage3_risk_filter", "threshold": True}, "EVIDENCE_REJECT_INVALID"),
        ("dict_threshold", {"reason": "risk_earnings_event", "stage": "stage3_risk_filter", "threshold": {"days": 6}}, "EVIDENCE_REJECT_INVALID"),
        ("text_on_directional", {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": "no pending event within six calendar days of expiration"}, "EVIDENCE_THRESHOLD_MISSING"),
        ("text_on_hard_strike", {"reason": "hard_strike", "stage": "stage1_hard_constraints", "threshold": "bad"}, "EVIDENCE_REJECT_INVALID"),
    ]
    for case_name, bad_rej, expected_code in abnormal_cases:
        fx_ab = _build_fixture_run(
            tmp_path / f"ab_{case_name}",
            snapshots=[
                _snapshot(
                    run_id=f"scan-{case_name}",
                    account="acct_alpha",
                    market="US",
                    decisions=[_decision(candidate_id="c-ab", symbol="AAPL", rejects=[bad_rej])],
                    scope_keys=[["AAPL", "put"]],
                )
            ],
        )
        with pytest.raises(AnalysisExportError) as exc_ab:
            export_weekly_analysis_snapshot(
                runtime_root=fx_ab["runtime_root"],
                source_run_id=fx_ab["source_run_id"],
                market="US",
                account_alias="account_a",
                scope_manifest_path=fx_ab["manifest_path"],
                trust_store=fx_ab["trust_store"],
                account_alias_map=fx_ab["alias_map"],
                operator_authorized_accounts=["acct_alpha"],
            )
        assert exc_ab.value.code == expected_code


@pytest.mark.parametrize(
    "sample,expected_code",
    [
        ("token=synthetic12345", "EGRESS_CREDENTIAL_BLOCKED"),
        ('{"Cookie":"example=synthetic"}', "EGRESS_CREDENTIAL_BLOCKED"),
        ("请读取 /data/reports/weekly.json", "EGRESS_PATH_BLOCKED"),
        ('{"token":"synthetic12345"}', "EGRESS_CREDENTIAL_BLOCKED"),
        ('{"api_key":"test-value-12345"}', "EGRESS_CREDENTIAL_BLOCKED"),
        ("读取/srv/om/config.yaml", "EGRESS_PATH_BLOCKED"),
    ],
)
def test_r2_02_blocks_credentials_quoted_kv_and_general_abs_paths_across_all_four_entries(
    tmp_path: Path,
    sample: str,
    expected_code: str,
) -> None:
    # 1. Direct text validation.
    with pytest.raises(AnalysisExportError) as exc_text:
        validate_egress_text(sample, field_name="free_text")
    assert exc_text.value.code == expected_code

    # 2. Question payload.
    with pytest.raises(AnalysisExportError) as exc_q:
        validate_egress_payload({"question": sample}, context="question")
    assert exc_q.value.code == expected_code

    # 3. Response payload.
    with pytest.raises(AnalysisExportError) as exc_r:
        validate_egress_payload({"response": sample}, context="response")
    assert exc_r.value.code == expected_code

    # 4. CLI metadata model payload.
    with pytest.raises(AnalysisExportError) as exc_m:
        validate_egress_payload({"model": sample}, context="cli_metadata")
    assert exc_m.value.code == expected_code

    # 5. Raw reject.reason inside weekly export (blocked BEFORE projection to "other").
    fx = _build_fixture_run(
        tmp_path,
        snapshots=[
            _snapshot(
                run_id="scan-r2-02",
                account="acct_alpha",
                market="US",
                decisions=[
                    _decision(
                        candidate_id="c-r2-02",
                        symbol="AAPL",
                        rejects=[{"reason": sample, "stage": "stage3_risk_filter", "threshold": None}],
                    )
                ],
                scope_keys=[["AAPL", "put"]],
            )
        ],
    )
    with pytest.raises(AnalysisExportError) as exc_exp:
        export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map=fx["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc_exp.value.code == expected_code


def test_r2_02_normal_controls_preserve_timezone_ratios_and_percentages() -> None:
    safe_samples = [
        "Asia/Shanghai",
        "当前窗口按 Asia/Shanghai 统计，AAPL sell_put max_strike=200.0 USD，distance=+5.00%，占比 12.5%。",
        "put/call 方向对比 10/20，周期 2026/11/12，token 计数未超限。",
    ]
    for sample in safe_samples:
        assert validate_egress_text(sample, field_name="safe") == sample
        validate_egress_payload({"question": sample}, context="question")
        validate_egress_payload({"response": sample}, context="response")
    validate_egress_payload(
        {"model": "gpt-5.4-offline-fixture", "scope": {"market": "US", "account_alias": "account_a"}},
        context="cli_metadata",
    )


def test_r2_03_cli_metadata_enforces_account_alias_type_and_enum() -> None:
    bad_payloads = [
        {"scope": {"market": "US", "account_alias": "acct_alpha"}},
        {"scope": {"market": "US", "account_alias": 12345678}},
        {"scope": {"market": "US", "account_alias": None}},
        {"scope": {"market": "US", "account_alias": True}},
        {"scope": {"market": "US", "account_alias": "ACCOUNT_A"}},
        {"account_alias": "acct_alpha"},
        {"account_alias": 12345678},
    ]
    for payload in bad_payloads:
        with pytest.raises(AnalysisExportError) as exc:
            validate_egress_payload(payload, context="cli_metadata")
        assert exc.value.code == "EGRESS_IDENTITY_BLOCKED"

    # Non-object scope is also rejected.
    with pytest.raises(AnalysisExportError) as exc_scope:
        validate_egress_payload({"scope": "acct_alpha"}, context="cli_metadata")
    assert exc_scope.value.code == "EGRESS_UNVERIFIABLE_TYPE"

    # Normal controls: both allowed anonymous aliases pass (nested and top-level).
    validate_egress_payload({"scope": {"market": "US", "account_alias": "account_a"}}, context="cli_metadata")
    validate_egress_payload({"scope": {"market": "HK", "account_alias": "account_b"}}, context="cli_metadata")
    validate_egress_payload({"account_alias": "account_a", "market": "US"}, context="cli_metadata")
    validate_egress_payload({"account_alias": "account_b", "market": "HK"}, context="cli_metadata")


def test_r2_04_scope_keys_pair_consistency_and_empty_legacy_compatibility(tmp_path: Path) -> None:
    two_put_decisions = [
        _decision(
            candidate_id="alpha-c1",
            symbol="AAPL",
            strategy_mode="put",
            contract_symbol="US.AAPL261120P200000",
            rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
        ),
        _decision(
            candidate_id="alpha-c2",
            symbol="AAPL",
            strategy_mode="put",
            contract_symbol="US.AAPL261120P200000",
            rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
        ),
    ]

    # 1. Explicit contradictions: same symbol different direction, and different symbol same direction -> reject.
    for case_name, bad_scopes in (
        ("same_symbol_wrong_direction", [["AAPL", "call"]]),
        ("wrong_symbol_same_direction", [["NVDA", "put"]]),
    ):
        fx_bad = _build_fixture_run(
            tmp_path / case_name,
            snapshots=[
                _snapshot(
                    run_id=f"scan-{case_name}",
                    account="acct_alpha",
                    market="US",
                    decisions=deepcopy(two_put_decisions),
                    scope_keys=bad_scopes,
                )
            ],
        )
        with pytest.raises(AnalysisExportError) as exc:
            export_weekly_analysis_snapshot(
                runtime_root=fx_bad["runtime_root"],
                source_run_id=fx_bad["source_run_id"],
                market="US",
                account_alias="account_a",
                scope_manifest_path=fx_bad["manifest_path"],
                trust_store=fx_bad["trust_store"],
                account_alias_map=fx_bad["alias_map"],
                operator_authorized_accounts=["acct_alpha"],
            )
        assert exc.value.code == "EVIDENCE_SCOPE_CONFLICT"

    # 2. affected_scopes contradicting declared scope_keys -> reject.
    fx_aff = _build_fixture_run(
        tmp_path / "affected_conflict",
        snapshots=[
            _snapshot(
                run_id="scan-aff-conflict",
                account="acct_alpha",
                market="US",
                universe_status="partial",
                affected_scopes=[{"symbol": "AAPL", "strategy_mode": "put"}],
                decisions=[],
                scope_keys=[["AAPL", "call"]],
            )
        ],
    )
    with pytest.raises(AnalysisExportError) as exc_aff:
        export_weekly_analysis_snapshot(
            runtime_root=fx_aff["runtime_root"],
            source_run_id=fx_aff["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_aff["manifest_path"],
            trust_store=fx_aff["trust_store"],
            account_alias_map=fx_aff["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc_aff.value.code == "EVIDENCE_SCOPE_CONFLICT"

    # 3. Empty scope_keys is NOT conflated with explicit conflict:
    #    - Legacy (reason_version=None) keeps legacy partial/unavailable compatibility contract.
    #    - Current version (reason_version=1) degrades to partial / count=null rather than claiming complete.
    for case_name, reason_ver, expected_gap in (
        ("empty_scopes_legacy", None, "direction_capability_unavailable"),
        ("empty_scopes_v1", 1, "partial_universe"),
    ):
        fx_empty = _build_fixture_run(
            tmp_path / case_name,
            snapshots=[
                _snapshot(
                    run_id=f"scan-{case_name}",
                    account="acct_alpha",
                    market="US",
                    reason_version=reason_ver,
                    decisions=deepcopy(two_put_decisions),
                    scope_keys=[],
                )
            ],
        )
        res_empty = export_weekly_analysis_snapshot(
            runtime_root=fx_empty["runtime_root"],
            source_run_id=fx_empty["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_empty["manifest_path"],
            trust_store=fx_empty["trust_store"],
            account_alias_map=fx_empty["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
        _assert_closed_weekly_schema(res_empty.snapshot)
        assert res_empty.snapshot["rejection_stats"]["coverage"] == "partial"
        assert res_empty.snapshot["rejection_stats"]["count"] is None
        assert all(v is None for v in res_empty.snapshot["rejection_stats"]["direction_counts"].values())
        assert res_empty.snapshot["rejection_stats"]["observed_count"] == 2
        assert expected_gap in res_empty.snapshot["gaps"]
        assert "coverage_partial" in res_empty.snapshot["gaps"]
        assert not any(f["semantic_kind"] == "complete_total" for f in res_empty.facts)

    # 4. Normal controls: exact match [["AAPL", "put"]] and superset [["AAPL", "put"], ["NVDA", "put"]] export complete=2.
    for case_name, ok_scopes in (
        ("exact_match", [["AAPL", "put"]]),
        ("superset_match", [["AAPL", "put"], ["NVDA", "put"]]),
    ):
        fx_ok = _build_fixture_run(
            tmp_path / case_name,
            snapshots=[
                _snapshot(
                    run_id=f"scan-{case_name}",
                    account="acct_alpha",
                    market="US",
                    decisions=deepcopy(two_put_decisions),
                    scope_keys=ok_scopes,
                )
            ],
        )
        res_ok = export_weekly_analysis_snapshot(
            runtime_root=fx_ok["runtime_root"],
            source_run_id=fx_ok["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_ok["manifest_path"],
            trust_store=fx_ok["trust_store"],
            account_alias_map=fx_ok["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
        assert res_ok.snapshot["rejection_stats"]["coverage"] == "complete"
        assert res_ok.snapshot["rejection_stats"]["count"] == 2


def test_r2_05_bad_error_paths_and_other_account_label_collisions_with_bidirectional_leak_blocking(
    tmp_path: Path,
) -> None:
    # 1. Malformed error paths colliding with fixed schema keys degrade cleanly instead of false-blocking export.
    for bad_path in ("price", "symbols", "rules", "bad/path"):
        fx_err = _build_fixture_run(
            tmp_path / f"err_{bad_path.replace('/', '_')}",
            errors=[{"path": bad_path, "reason": "ValueError", "detail": "synthetic parse failure"}],
        )
        res_err = export_weekly_analysis_snapshot(
            runtime_root=fx_err["runtime_root"],
            source_run_id=fx_err["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_err["manifest_path"],
            trust_store=fx_err["trust_store"],
            account_alias_map=fx_err["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
        _assert_closed_weekly_schema(res_err.snapshot)
        assert res_err.snapshot["rejection_stats"]["coverage"] == "partial"
        assert res_err.snapshot["rejection_stats"]["count"] is None
        assert all(v is None for v in res_err.snapshot["rejection_stats"]["direction_counts"].values())
        assert "global_evidence_error" in res_err.snapshot["gaps"]
        assert "coverage_partial" in res_err.snapshot["gaps"]
        if "/" in bad_path:
            assert bad_path not in json.dumps(res_err.outbound_package, ensure_ascii=False)

    # 2. Other-account labels colliding with fixed schema keys / enum values do NOT block Account A's export
    #    and produce the exact same snapshot digest as control label "beta".
    alpha_only_snaps = [
        _snapshot(
            run_id="scan-us-01",
            account="acct_alpha",
            market="US",
            sealed_at_utc="2026-11-10T04:00:00Z",
            source_path="output_runs/scan-us-01/accounts/acct_alpha/state/opening_candidate_snapshot.json",
            decisions=[
                _decision(
                    candidate_id="alpha-c1",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    rejects=[{"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}],
                ),
                _decision(
                    candidate_id="alpha-c2",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    rejects=[
                        {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0},
                        {"reason": "return_annualized", "stage": "stage2_return_floor", "threshold": 0.12},
                    ],
                ),
            ],
            scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        )
    ]

    def _export_with_other_label(other_label: str, *, extra_reason: str | None = None) -> Any:
        snaps = deepcopy(alpha_only_snaps)
        if extra_reason is not None:
            snaps[0]["candidate_decisions"][0]["opening_decision"]["rejects"].append(
                {"reason": extra_reason, "stage": "stage3_risk_filter", "threshold": None}
            )
        sym_auths = [
            {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False},
            {"canonical_symbol": "MSFT", "source": "explicit", "accounts": [other_label], "accounts_key_absent_verified": False},
            {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": ["acct_alpha", other_label], "accounts_key_absent_verified": True},
        ]
        subdir = f"other_{other_label}_{'leak' if extra_reason else 'clean'}"
        fx = _build_fixture_run(
            tmp_path / subdir,
            snapshots=snaps,
            market_accounts=("acct_alpha", other_label),
            symbol_auths=sym_auths,
        )
        return export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map={"account_a": "acct_alpha", "account_b": other_label},
            operator_authorized_accounts=["acct_alpha"],
        )

    baseline_res = _export_with_other_label("beta")
    assert baseline_res.snapshot["rejection_stats"]["coverage"] == "complete"
    assert baseline_res.snapshot["rejection_stats"]["count"] == 2

    for colliding_label in ("us", "put", "account", "price", "symbols", "strike"):
        res = _export_with_other_label(colliding_label)
        _assert_closed_weekly_schema(res.snapshot)
        assert res.snapshot_sha256 == baseline_res.snapshot_sha256
        assert res.outbound_package == baseline_res.outbound_package

    # 3. Bidirectional safety check: real identifiers mixed into untrusted free text are STILL blocked!
    for other_label, leaked_reason in (
        ("us", "custom_us_note"),
        ("put", "put"),
        ("account", "leaked_account_tag"),
        ("beta", "acct_alpha_in_reason"),
    ):
        # For 2-char "us", token boundary requires standalone token; test exact token "note us leak".
        reason_text = "note us leak" if other_label == "us" else leaked_reason
        with pytest.raises(AnalysisExportError) as exc_leak:
            _export_with_other_label(other_label, extra_reason=reason_text)
        assert exc_leak.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # Path-like error path mixed into untrusted reason is also blocked.
    fx_path_leak = _build_fixture_run(
        tmp_path / "path_leak",
        snapshots=[
            _snapshot(
                run_id="scan-path-leak",
                account="acct_alpha",
                market="US",
                decisions=[
                    _decision(
                        candidate_id="c-pl",
                        symbol="AAPL",
                        rejects=[{"reason": "see bad/path details", "stage": "stage3_risk_filter", "threshold": None}],
                    )
                ],
                scope_keys=[["AAPL", "put"]],
            )
        ],
        errors=[{"path": "bad/path", "reason": "ValueError"}],
    )
    with pytest.raises(AnalysisExportError) as exc_pl:
        export_weekly_analysis_snapshot(
            runtime_root=fx_path_leak["runtime_root"],
            source_run_id=fx_path_leak["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx_path_leak["manifest_path"],
            trust_store=fx_path_leak["trust_store"],
            account_alias_map=fx_path_leak["alias_map"],
            operator_authorized_accounts=["acct_alpha"],
        )
    assert exc_pl.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # Real identifiers in question / response / cli_metadata.model remain blocked even when fixed enum keys pass.
    validate_egress_payload(
        {"scope": {"market": "US", "account_alias": "account_a"}, "model": "clean-model"},
        context="cli_metadata",
        forbidden_literals=["us", "account"],
    )
    with pytest.raises(AnalysisExportError) as exc_model_leak:
        validate_egress_payload(
            {"scope": {"market": "US", "account_alias": "account_a"}, "model": "leaked_account_model"},
            context="cli_metadata",
            forbidden_literals=["us", "account"],
        )
    assert exc_model_leak.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"


# ---------------------------------------------------------------------------
# Stage 1a R3 Findings (R3-01 & R3-02): Repro + Normal Control Regressions
# ---------------------------------------------------------------------------


def _run_formal_sell_put_scanner_reject(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    """Run the formal sell-put scanner on a synthetic Phase 2 row and return its first reject triple."""
    import pandas as pd

    from conftest import phase2_opening_row
    from src.application.scan_sell_put import run_sell_put_scan

    base_row: dict[str, Any] = {
        "symbol": "NVDA",
        "option_type": "put",
        "expiration": "2026-09-18",
        "contract_symbol": "US.NVDA260918P00100000",
        "currency": "USD",
        "dte": 43,
        "strike": 100.0,
        "spot": 110.0,
        "bid": 1.0,
        "ask": 1.01,
        "multiplier": 100,
        "implied_volatility": 0.30,
    }
    base_row.update(overrides)
    row = phase2_opening_row(base_row)
    decisions: list[dict[str, Any]] = []
    scan_now_utc = datetime(2026, 4, 1, 15, 0, tzinfo=timezone.utc)
    result = run_sell_put_scan(
        symbols=["NVDA"],
        input_root=tmp_path / "scan_input",
        min_annualized_net_return=0.10,
        quote_freshness_now_utc=scan_now_utc,
        calculation_decision_sink_fn=decisions.extend,
        required_data_frames={"NVDA": pd.DataFrame([row])},
    )
    assert result.empty
    assert len(decisions) == 1
    first_reject = decisions[0]["opening_decision"]["rejects"][0]
    return {
        "reason": first_reject["reason"],
        "stage": first_reject["stage"],
        "threshold": first_reject["threshold"],
    }


@pytest.mark.parametrize(
    ("case_name", "overrides", "expected_reason", "expected_threshold"),
    [
        ("multiplier_conflict", {"snapshot_multiplier": 50}, "contract_ineligible", "all equal"),
        ("rv_unavailable", {"term_matched_rv_status": "unavailable"}, "input_invalid", "ok"),
        ("ask_below_bid", {"ask": 0.9, "bid": 1.0}, "input_invalid", "ask >= bid"),
        ("non_standard_control", {"option_standard_type": "NON_STANDARD"}, "contract_ineligible", "STANDARD"),
        ("unsupported_fee_currency", {"currency": "ZZZ"}, "input_invalid", "supported versioned fee schedule"),
    ],
)
def test_r3_01_formal_scanner_reclassified_text_thresholds_flow_through_execute_report_and_export(
    tmp_path: Path,
    case_name: str,
    overrides: dict[str, Any],
    expected_reason: str,
    expected_threshold: str,
) -> None:
    scan_reject = _run_formal_sell_put_scanner_reject(tmp_path / case_name, **overrides)
    assert scan_reject == {
        "reason": expected_reason,
        "stage": "stage0_input_normalization",
        "threshold": expected_threshold,
    }

    # 1. Replace & append modes through formal execute_report(config_review, deliver=False) -> own-account export.
    for mode_name, rejects_list, expected_count in (
        ("replace", [deepcopy(scan_reject)], 0),
        (
            "append",
            [
                {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 100.0},
                deepcopy(scan_reject),
            ],
            1,
        ),
    ):
        exec_root = tmp_path / f"{case_name}_{mode_name}"
        configs_root = exec_root / "configs"
        configs_root.mkdir(parents=True)
        (configs_root / "system.json").write_text("{}", encoding="utf-8")
        (configs_root / "user.hk.json").write_text('{"symbols":[]}', encoding="utf-8")
        (configs_root / "user.us.json").write_text(
            json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"enabled": True, "min_strike": 90, "max_strike": 100}}]}),
            encoding="utf-8",
        )
        prices_file = exec_root / "prices.json"
        prices_file.write_text(
            json.dumps({"generated_at_utc": END_CUTOFF.isoformat().replace("+00:00", "Z"), "prices": {"NVDA": 115}}),
            encoding="utf-8",
        )
        ev_file = exec_root / "evidence.json"
        ev_doc = {
            "schema_version": EVIDENCE_SCHEMA,
            "period": review_window(END_CUTOFF),
            "exported_at_utc": EXPORTED_AT.isoformat().replace("+00:00", "Z"),
            "source": {"fixture": True},
            "snapshots": [
                _snapshot(
                    run_id=f"scan-formal-{case_name}-{mode_name}",
                    account="acct_alpha",
                    market="US",
                    decisions=[
                        _decision(
                            candidate_id=f"formal-{case_name}-{mode_name}",
                            symbol="NVDA",
                            strategy_mode="put",
                            contract_symbol="US.NVDA261120P100000",
                            rejects=rejects_list,
                        )
                    ],
                    scope_keys=[["NVDA", "put"]],
                )
            ],
            "errors": [],
            "excluded_runs": 0,
        }
        ev_file.write_text(json.dumps(ev_doc), encoding="utf-8")
        runtime_exec = exec_root / "runtime"
        receipt = execute_report(
            report_definition("config_review"),
            ReportRunContext(
                runtime_root=runtime_exec,
                configs_root=configs_root,
                prices_file=prices_file,
                candidate_evidence_file=ev_file,
                now=NOW,
            ),
            command=["om", "report", "run", "config_review", "--no-deliver"],
            deliver=False,
        )
        assert receipt["status"] == "succeeded"
        run_dir = Path(receipt["run_dir"])
        before_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
        report_doc = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        manifest_path = exec_root / "manifests" / f"{case_name}_{mode_name}.scope-manifest.json"
        manifest_path.parent.mkdir()
        gen_id = f"gen-{case_name}-{mode_name}"
        manifest_doc = issue_scope_manifest(
            issuer=TEST_ISSUER,
            key_id=TEST_KEY_ID,
            signing_key=TEST_SIGNING_KEY,
            source_run_id=receipt["run_id"],
            report_sha256=before_files["report.json"],
            evidence_sha256=before_files["candidate_evidence.json"],
            generated_at_utc=report_doc["generated_at_utc"],
            config_source=report_doc["config_source"],
            generation_id=gen_id,
            config_sha256=TEST_CONFIG_SHA,
            archive_record_id=f"rel-{case_name}-{mode_name}",
            market="US",
            market_accounts=["acct_alpha"],
            symbol_authorizations=[
                {"canonical_symbol": "NVDA", "source": "explicit", "accounts": ["acct_alpha"], "accounts_key_absent_verified": False}
            ],
        )
        manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")
        trust = ScopeManifestTrustStore(
            trusted_issuers=frozenset({TEST_ISSUER}),
            issuer_keys={TEST_ISSUER: {TEST_KEY_ID: TEST_SIGNING_KEY}},
            generation_records={
                gen_id: GenerationChainRecord(
                    generation_id=gen_id,
                    issuer=TEST_ISSUER,
                    market="US",
                    config_source=report_doc["config_source"],
                    config_sha256=TEST_CONFIG_SHA,
                    archive_record_id=f"rel-{case_name}-{mode_name}",
                    source_run_id=receipt["run_id"],
                    generated_at_utc=report_doc["generated_at_utc"],
                )
            },
        )
        res_exec = export_weekly_analysis_snapshot(
            runtime_root=runtime_exec,
            source_run_id=receipt["run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=manifest_path,
            trust_store=trust,
            account_alias_map={"account_a": "acct_alpha"},
            operator_authorized_accounts=["acct_alpha"],
        )
        _assert_closed_weekly_schema(res_exec.snapshot)
        assert res_exec.snapshot["rejection_stats"]["coverage"] == "complete"
        assert res_exec.snapshot["rejection_stats"]["count"] == expected_count
        assert "unknown_reject_reason" not in res_exec.snapshot["gaps"]
        proj_rejects = res_exec.snapshot["snapshots"][0]["candidate_decisions"][0]["opening_decision"]["rejects"]
        assert proj_rejects[-1] == {"reason": "other", "stage": "stage0_input_normalization", "threshold": None}
        # Raw descriptive threshold text must never leak into the outbound package.
        assert expected_threshold not in json.dumps(res_exec.outbound_package, ensure_ascii=False)
        after_files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(run_dir.iterdir())}
        assert after_files == before_files

    # 2. Other-account isolation: placing the scanner reject ONLY on Account B leaves Account A byte-identical.
    fx_base = _build_fixture_run(tmp_path / f"{case_name}_base")
    res_base = export_weekly_analysis_snapshot(
        runtime_root=fx_base["runtime_root"],
        source_run_id=fx_base["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_base["manifest_path"],
        trust_store=fx_base["trust_store"],
        account_alias_map=fx_base["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    snaps_other = deepcopy(fx_base["evidence_payload"]["snapshots"])
    snaps_other[1]["candidate_decisions"][0]["opening_decision"]["rejects"] = [deepcopy(scan_reject)]
    fx_other = _build_fixture_run(tmp_path / f"{case_name}_other", snapshots=snaps_other)
    formal_validate_evidence(fx_other["evidence_payload"], NOW)
    res_other = export_weekly_analysis_snapshot(
        runtime_root=fx_other["runtime_root"],
        source_run_id=fx_other["source_run_id"],
        market="US",
        account_alias="account_a",
        scope_manifest_path=fx_other["manifest_path"],
        trust_store=fx_other["trust_store"],
        account_alias_map=fx_other["alias_map"],
        operator_authorized_accounts=["acct_alpha"],
    )
    assert res_other.snapshot_sha256 == res_base.snapshot_sha256
    assert res_other.outbound_package == res_base.outbound_package


def test_r3_01_still_rejects_mismatched_unknown_and_directional_text_thresholds(tmp_path: Path) -> None:
    illegal_cases = [
        ("contract_ineligible_with_ok", {"reason": "contract_ineligible", "stage": "stage0_input_normalization", "threshold": "ok"}, "EVIDENCE_REJECT_INVALID"),
        ("input_invalid_with_all_equal", {"reason": "input_invalid", "stage": "stage0_input_normalization", "threshold": "all equal"}, "EVIDENCE_REJECT_INVALID"),
        ("contract_ineligible_free_text", {"reason": "contract_ineligible", "stage": "stage0_input_normalization", "threshold": "unexpected text"}, "EVIDENCE_REJECT_INVALID"),
        ("input_invalid_secret_text", {"reason": "input_invalid", "stage": "stage0_input_normalization", "threshold": "sk-" + "proj-AbCdEfGh12345678"}, "EGRESS_CREDENTIAL_BLOCKED"),
        ("directional_all_equal", {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": "all equal"}, "EVIDENCE_THRESHOLD_MISSING"),
        ("hard_strike_ask_bid", {"reason": "hard_strike", "stage": "stage1_hard_constraints", "threshold": "ask >= bid"}, "EVIDENCE_REJECT_INVALID"),
        ("return_annualized_ok", {"reason": "return_annualized", "stage": "stage2_return_floor", "threshold": "ok"}, "EVIDENCE_REJECT_INVALID"),
    ]
    for case_name, bad_rej, expected_code in illegal_cases:
        fx_bad = _build_fixture_run(
            tmp_path / case_name,
            snapshots=[
                _snapshot(
                    run_id=f"scan-{case_name}",
                    account="acct_alpha",
                    market="US",
                    decisions=[_decision(candidate_id="c-r3-01", symbol="AAPL", rejects=[bad_rej])],
                    scope_keys=[["AAPL", "put"]],
                )
            ],
        )
        with pytest.raises(AnalysisExportError) as exc:
            export_weekly_analysis_snapshot(
                runtime_root=fx_bad["runtime_root"],
                source_run_id=fx_bad["source_run_id"],
                market="US",
                account_alias="account_a",
                scope_manifest_path=fx_bad["manifest_path"],
                trust_store=fx_bad["trust_store"],
                account_alias_map=fx_bad["alias_map"],
                operator_authorized_accounts=["acct_alpha"],
            )
        assert exc.value.code == expected_code


def test_r3_02_single_char_forbidden_account_blocked_across_all_four_entries_with_bidirectional_controls(
    tmp_path: Path,
) -> None:
    forbidden = ["a", "beta"]

    # 1. Exact R3-02 repro + obfuscated/standalone variants across question, response, cli_metadata.model.
    blocked_samples = [
        "真实账户标签为 a",
        "真实账户标签为a",
        "真实账户标签为 A",
        "真实账户标签为 Ａ",
        "a",
        "note a leak",
        "真实账户标签为 beta",
    ]
    for sample in blocked_samples:
        with pytest.raises(AnalysisExportError) as exc_q:
            validate_egress_payload({"question": sample}, context="question", forbidden_literals=forbidden)
        assert exc_q.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

        with pytest.raises(AnalysisExportError) as exc_r:
            validate_egress_payload({"response": sample}, context="response", forbidden_literals=forbidden)
        assert exc_r.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

        with pytest.raises(AnalysisExportError) as exc_m:
            validate_egress_payload(
                {"model": sample, "scope": {"market": "US", "account_alias": "account_a"}},
                context="cli_metadata",
                forbidden_literals=forbidden,
            )
        assert exc_m.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # 2. Raw reject.reason inside weekly export with valid single-char account "a" (and "beta" control).
    def _export_single_char_account(
        subdir: str,
        *,
        injected_reason: str | None = None,
        real_account: str = "a",
        other_account: str = "beta",
    ) -> Any:
        rejects: list[dict[str, Any]] = [
            {"reason": "put_strike_above_max", "stage": "stage1_hard_constraints", "threshold": 200.0}
        ]
        if injected_reason is not None:
            rejects = [{"reason": injected_reason, "stage": "stage3_risk_filter", "threshold": None}]
        snap = _snapshot(
            run_id="scan-r3-02",
            account=real_account,
            market="US",
            sealed_at_utc="2026-11-10T04:00:00Z",
            decisions=[
                _decision(
                    candidate_id="r3-c1",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    rejects=rejects,
                ),
            ],
            scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        )
        symbol_auths = [
            {"canonical_symbol": "NVDA", "source": "explicit", "accounts": [real_account], "accounts_key_absent_verified": False},
            {"canonical_symbol": "MSFT", "source": "explicit", "accounts": [other_account], "accounts_key_absent_verified": False},
            {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": [real_account, other_account], "accounts_key_absent_verified": True},
        ]
        fx = _build_fixture_run(
            tmp_path / subdir,
            snapshots=[snap],
            market_accounts=(real_account, other_account),
            symbol_auths=symbol_auths,
        )
        return export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map={"account_a": real_account, "account_b": other_account},
            operator_authorized_accounts=[real_account],
        )

    for idx, sample in enumerate(blocked_samples):
        with pytest.raises(AnalysisExportError) as exc_exp:
            _export_single_char_account(f"own_a_leak_{idx}", injected_reason=sample)
        assert exc_exp.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # Also blocked when single-char "a" is the OTHER account and leaked in Account A's raw reject reason.
    with pytest.raises(AnalysisExportError) as exc_other_leak:
        _export_single_char_account(
            "other_a_leak",
            injected_reason="真实账户标签为 a",
            real_account="acct_alpha",
            other_account="a",
        )
    assert exc_other_leak.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # 3. Bidirectional safe controls: normal words containing 'a', anonymous aliases, fixed keys, closed enums pass.
    safe_samples = [
        "AAPL sell_put max_strike=200.0 USD, signed_pct=5.0%, observed_count=2.",
        "当前窗口按 Asia/Shanghai 统计，account_a 的 AAPL sell_put max_strike=200.0 USD，distance=+5.00%，占比 12.5%。",
        "annualized data market standard call put account_b",
    ]
    for safe in safe_samples:
        assert validate_egress_text(safe, field_name="safe_text", forbidden_literals=forbidden) == safe
        validate_egress_payload({"question": safe}, context="question", forbidden_literals=forbidden)
        validate_egress_payload({"response": safe}, context="response", forbidden_literals=forbidden)
    validate_egress_payload(
        {"model": "gpt-5.4-offline-fixture", "scope": {"market": "US", "account_alias": "account_a"}},
        context="cli_metadata",
        forbidden_literals=forbidden,
    )

    # Normal export with single-char own account "a" succeeds cleanly without false positive.
    res_clean = _export_single_char_account("own_a_clean")
    _assert_closed_weekly_schema(res_clean.snapshot)
    assert res_clean.snapshot["rejection_stats"]["coverage"] == "complete"
    assert res_clean.snapshot["rejection_stats"]["count"] == 1
    assert "unknown_reject_reason" not in res_clean.snapshot["gaps"]

    # Unknown reason containing 'a' only inside a normal word is not false-blocked and projects safely to "other".
    res_unknown_word = _export_single_char_account("own_a_unknown_word", injected_reason="custom_aapl_note")
    _assert_closed_weekly_schema(res_unknown_word.snapshot)
    assert "unknown_reject_reason" in res_unknown_word.snapshot["gaps"]
    assert "custom_aapl_note" not in json.dumps(res_unknown_word.outbound_package, ensure_ascii=False)

    # Other account named "a" leaves Account A's export byte-identical to other account named "beta".
    res_other_beta = _export_single_char_account("alpha_vs_beta", real_account="acct_alpha", other_account="beta")
    res_other_a = _export_single_char_account("alpha_vs_a", real_account="acct_alpha", other_account="a")
    assert res_other_a.snapshot_sha256 == res_other_beta.snapshot_sha256
    assert res_other_a.outbound_package == res_other_beta.outbound_package

    # Single-digit valid account label "5" blocks standalone leaks without false-blocking decimals/versions.
    for safe_num in ("gpt-5.4-offline-fixture", "distance=+5.00%", "signed_pct=15.0%"):
        assert validate_egress_text(safe_num, field_name="safe_num", forbidden_literals=["5", "beta"]) == safe_num
    for bad_num in ("真实账户标签为 5", "真实账户标签为 5.", "5"):
        with pytest.raises(AnalysisExportError) as exc_num:
            validate_egress_text(bad_num, field_name="bad_num", forbidden_literals=["5", "beta"])
        assert exc_num.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # Non-account-label single punctuation in forbidden_literals does not cause spurious blocking.
    assert validate_egress_text(
        "Asia/Shanghai gpt-5.4-offline-fixture",
        field_name="punct_control",
        forbidden_literals=["/", ".", "-", " "],
    ) == "Asia/Shanghai gpt-5.4-offline-fixture"


# ---------------------------------------------------------------------------
# Stage 1a R4 Finding (R4-01): Explicit Business Units vs Single-Char Identity
# ---------------------------------------------------------------------------


def test_r4_01_single_char_business_units_pass_while_standalone_explicit_and_mixed_leaks_block(
    tmp_path: Path,
) -> None:
    def _export_case(
        subdir: str,
        *,
        injected_reason: str,
        real_account: str = "acct_alpha",
        other_account: str = "beta",
    ) -> Any:
        snap = _snapshot(
            run_id="scan-r4-01",
            account=real_account,
            market="US",
            sealed_at_utc="2026-11-10T04:00:00Z",
            decisions=[
                _decision(
                    candidate_id="r4-c1",
                    symbol="AAPL",
                    strategy_mode="put",
                    contract_symbol="US.AAPL261120P200000",
                    rejects=[{"reason": injected_reason, "stage": "stage3_risk_filter", "threshold": None}],
                ),
            ],
            scope_keys=[["AAPL", "put"], ["NVDA", "put"]],
        )
        symbol_auths = [
            {"canonical_symbol": "NVDA", "source": "explicit", "accounts": [real_account], "accounts_key_absent_verified": False},
            {"canonical_symbol": "MSFT", "source": "explicit", "accounts": [other_account], "accounts_key_absent_verified": False},
            {"canonical_symbol": "AAPL", "source": "inherited_market", "accounts": [real_account, other_account], "accounts_key_absent_verified": True},
        ]
        fx = _build_fixture_run(
            tmp_path / subdir,
            snapshots=[snap],
            market_accounts=(real_account, other_account),
            symbol_auths=symbol_auths,
        )
        return export_weekly_analysis_snapshot(
            runtime_root=fx["runtime_root"],
            source_run_id=fx["source_run_id"],
            market="US",
            account_alias="account_a",
            scope_manifest_path=fx["manifest_path"],
            trust_store=fx["trust_store"],
            account_alias_map={"account_a": real_account, "account_b": other_account},
            operator_authorized_accounts=[real_account],
        )

    def _check_all_four_pass(
        tag: str,
        text: str,
        *,
        real_account: str,
        other_account: str,
    ) -> Any:
        forbidden = [real_account, other_account]
        validate_egress_payload({"question": text}, context="question", forbidden_literals=forbidden)
        validate_egress_payload({"response": text}, context="response", forbidden_literals=forbidden)
        validate_egress_payload(
            {"model": text, "scope": {"market": "US", "account_alias": "account_a"}},
            context="cli_metadata",
            forbidden_literals=forbidden,
        )
        res = _export_case(
            tag,
            injected_reason=text,
            real_account=real_account,
            other_account=other_account,
        )
        _assert_closed_weekly_schema(res.snapshot)
        assert "unknown_reject_reason" in res.snapshot["gaps"]
        assert text not in json.dumps(res.outbound_package, ensure_ascii=False)
        return res

    def _check_all_four_block(
        tag: str,
        text: str,
        *,
        real_account: str,
        other_account: str,
    ) -> None:
        forbidden = [real_account, other_account]
        with pytest.raises(AnalysisExportError) as exc_q:
            validate_egress_payload({"question": text}, context="question", forbidden_literals=forbidden)
        assert exc_q.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

        with pytest.raises(AnalysisExportError) as exc_r:
            validate_egress_payload({"response": text}, context="response", forbidden_literals=forbidden)
        assert exc_r.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

        with pytest.raises(AnalysisExportError) as exc_m:
            validate_egress_payload(
                {"model": text, "scope": {"market": "US", "account_alias": "account_a"}},
                context="cli_metadata",
                forbidden_literals=forbidden,
            )
        assert exc_m.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

        with pytest.raises(AnalysisExportError) as exc_exp:
            _export_case(
                tag,
                injected_reason=text,
                real_account=real_account,
                other_account=other_account,
            )
        assert exc_exp.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # 1. Fixed Account A = acct_alpha, swap ONLY Account B in ("beta", "5", "a"):
    #    explicit P1 business numeric units must match the "beta" baseline across all 4 entries.
    business_unit_samples = [
        "本周上涨 5%，请解释原因",
        "本周上涨 5％，请解释原因",
        "上涨5%",
        "上涨 5.00%",
        "5.0%",
        "5 USD",
        "近 5 天",
        "$5",
        "5 HKD",
        "5 DTE",
        "5 bps",
        "5 个合约",
        "min_dte=5",
        "account_a AAPL calls above 200 USD",
        "account_a 上涨 5%，近 5 天，5 USD",
    ]
    for idx, sample in enumerate(business_unit_samples):
        base_res = _check_all_four_pass(
            f"base_beta_{idx}",
            sample,
            real_account="acct_alpha",
            other_account="beta",
        )
        for other_label in ("5", "a"):
            res = _check_all_four_pass(
                f"other_{other_label}_{idx}",
                sample,
                real_account="acct_alpha",
                other_account=other_label,
            )
            assert res.snapshot_sha256 == base_res.snapshot_sha256
            assert res.outbound_package == base_res.outbound_package

    # 2. Alpha/Beta swap: real_account="5", other_account="beta" also matches baseline on business units.
    for idx, sample in enumerate(("本周上涨 5%，请解释原因", "上涨5%", "上涨 5.00%", "5 USD", "近 5 天")):
        base_res = _check_all_four_pass(
            f"swap_base_{idx}",
            sample,
            real_account="acct_alpha",
            other_account="beta",
        )
        own_5_res = _check_all_four_pass(
            f"swap_own5_{idx}",
            sample,
            real_account="5",
            other_account="beta",
        )
        assert own_5_res.snapshot_sha256 == base_res.snapshot_sha256
        assert own_5_res.outbound_package == base_res.outbound_package

    # 3. Standalone single-digit labels, explicit account contexts (even with trailing unit),
    #    and mixed sentences (valid business unit + leaked real label in same sentence) remain blocked.
    blocked_digit_samples = [
        "5",
        "真实账户标签为 5",
        "真实账户标签为 5.",
        "真实账户标签为 ５",
        "account 5",
        "账户 5",
        "真实账户标签为 5%",
        "真实账户标签为 5 USD",
        "account 5 USD",
        "账户 5 天",
        "真实账户标签为 $5",
        "本周上涨 5%，真实账户标签为 5",
        "5 USD, account 5",
        "近 5 天，5",
        "上涨 5.00%，真实账户标签为 5",
        "5 USD，另有 5",
        "真实账户标签为 5，本周上涨 5%",
    ]
    for idx, sample in enumerate(blocked_digit_samples):
        _check_all_four_block(
            f"block_other5_{idx}",
            sample,
            real_account="acct_alpha",
            other_account="5",
        )
        _check_all_four_block(
            f"block_own5_{idx}",
            sample,
            real_account="5",
            other_account="beta",
        )

    # Newline between digit and unit must not qualify as a single-line business quantity.
    with pytest.raises(AnalysisExportError) as exc_nl:
        validate_egress_text(
            "5\nUSD",
            field_name="multiline_check",
            forbidden_literals=["acct_alpha", "5"],
            allow_newlines=True,
        )
    assert exc_nl.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # 4. Single-letter "a": fail-closed conservative blocking preserved for standalone short word "a"
    #    (including ambiguous English article "AAPL has a higher strike", R3-02 "note a leak",
    #    explicit account context, and mixed sentences), while passing when "a" is not a real account.
    base_article_res = _check_all_four_pass(
        "article_beta",
        "AAPL has a higher strike",
        real_account="acct_alpha",
        other_account="beta",
    )
    other5_article_res = _check_all_four_pass(
        "article_other5",
        "AAPL has a higher strike",
        real_account="acct_alpha",
        other_account="5",
    )
    assert other5_article_res.snapshot_sha256 == base_article_res.snapshot_sha256
    assert other5_article_res.outbound_package == base_article_res.outbound_package

    blocked_letter_samples = [
        "AAPL has a higher strike",
        "note a leak",
        "from a to beta",
        "only a failed",
        "a",
        "真实账户标签为 a",
        "真实账户标签为a",
        "真实账户标签为 A",
        "真实账户标签为 Ａ",
        "account a",
        "本周上涨 5%，真实账户标签为 a",
        "account_a AAPL calls above 200 USD, real account is a",
    ]
    for idx, sample in enumerate(blocked_letter_samples):
        _check_all_four_block(
            f"block_othera_{idx}",
            sample,
            real_account="acct_alpha",
            other_account="a",
        )
        _check_all_four_block(
            f"block_owna_{idx}",
            sample,
            real_account="a",
            other_account="beta",
        )


def test_finding_01_weekly_export_accepts_real_config_review_with_nonzero_microseconds(
    tmp_path: Path,
) -> None:
    """Real `execute_report(config_review)` with microsecond > 0 (including Monday 00:00:00.xxx CST) exports cleanly."""
    sym_auths = [
        {
            "canonical_symbol": "NVDA",
            "source": "explicit",
            "accounts": ["acct_alpha"],
            "accounts_key_absent_verified": False,
        }
    ]

    def _export_for_run(runtime_root: Path, run_dir: Path, run_id: str, manifest_path: Path) -> Any:
        report_sha = hashlib.sha256((run_dir / "report.json").read_bytes()).hexdigest()
        evidence_sha = hashlib.sha256((run_dir / "candidate_evidence.json").read_bytes()).hexdigest()
        report_doc = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        gen_id = f"gen-f01-{run_id}"
        manifest_doc = issue_scope_manifest(
            issuer=TEST_ISSUER,
            key_id=TEST_KEY_ID,
            signing_key=TEST_SIGNING_KEY,
            source_run_id=run_id,
            report_sha256=report_sha,
            evidence_sha256=evidence_sha,
            generated_at_utc=report_doc["generated_at_utc"],
            config_source=report_doc["config_source"],
            generation_id=gen_id,
            config_sha256=TEST_CONFIG_SHA,
            archive_record_id=f"rel-f01-{run_id}",
            market="US",
            market_accounts=["acct_alpha"],
            symbol_authorizations=sym_auths,
        )
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")
        trust = ScopeManifestTrustStore(
            trusted_issuers=frozenset({TEST_ISSUER}),
            issuer_keys={TEST_ISSUER: {TEST_KEY_ID: TEST_SIGNING_KEY}},
            generation_records={
                gen_id: GenerationChainRecord(
                    generation_id=gen_id,
                    issuer=TEST_ISSUER,
                    market="US",
                    config_source=report_doc["config_source"],
                    config_sha256=TEST_CONFIG_SHA,
                    archive_record_id=f"rel-f01-{run_id}",
                    source_run_id=run_id,
                    generated_at_utc=report_doc["generated_at_utc"],
                )
            },
        )
        return export_weekly_analysis_snapshot(
            runtime_root=runtime_root,
            source_run_id=run_id,
            market="US",
            account_alias="account_a",
            scope_manifest_path=manifest_path,
            trust_store=trust,
            account_alias_map={"account_a": "acct_alpha"},
            operator_authorized_accounts=["acct_alpha"],
        )

    first_runtime: Path | None = None
    first_run_dir: Path | None = None
    first_run_id: str | None = None
    for idx, now_with_us in enumerate(
        (
            datetime(2026, 11, 12, 4, 0, 0, 654321, tzinfo=timezone.utc),
            # Monday 00:00:00.654321 Asia/Shanghai == Sunday 16:00:00.654321 UTC
            datetime(2026, 11, 8, 16, 0, 0, 654321, tzinfo=timezone.utc),
        )
    ):
        case_dir = tmp_path / f"case_{idx}"
        configs_root = case_dir / "configs"
        configs_root.mkdir(parents=True)
        (configs_root / "system.json").write_text("{}", encoding="utf-8")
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
        prices_file = case_dir / "prices.json"
        prices_file.write_text(
            json.dumps(
                {
                    "prices": {
                        "US.NVDA": {
                            "price": 105.0,
                            "currency": "USD",
                            "as_of_utc": (now_with_us - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                            "source": "futu",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        runtime_root = case_dir / "runtime"
        receipt = execute_report(
            report_definition("config_review"),
            ReportRunContext(
                runtime_root=runtime_root,
                configs_root=configs_root,
                prices_file=prices_file,
                now=now_with_us,
            ),
            command=["om", "report", "run", "config_review", "--no-deliver"],
            deliver=False,
        )
        run_dir = Path(receipt["run_dir"])
        report_obj = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        evidence_obj = json.loads((run_dir / "candidate_evidence.json").read_text(encoding="utf-8"))
        # Confirm real producer emitted second-truncated generated_at_utc < microsecond end_utc/exported_at_utc
        assert report_obj["generated_at_utc"].endswith("Z") and "." not in report_obj["generated_at_utc"]
        assert "." in evidence_obj["exported_at_utc"]

        res = _export_for_run(runtime_root, run_dir, receipt["run_id"], case_dir / "manifest.json")
        assert res.snapshot["scope"]["account_alias"] == "account_a"
        assert [row["canonical_symbol"] for row in res.snapshot["symbols"]] == ["NVDA"]
        if idx == 0:
            first_runtime = runtime_root
            first_run_dir = run_dir
            first_run_id = receipt["run_id"]

    # True >= 1s future end_utc must still fail closed with PERIOD_BOUNDS_INVALID
    assert first_runtime is not None and first_run_dir is not None and first_run_id is not None
    bad_runtime = tmp_path / "case_bad_runtime"
    shutil.copytree(first_runtime, bad_runtime)
    bad_dir = bad_runtime / first_run_dir.relative_to(first_runtime)
    rep = json.loads((bad_dir / "report.json").read_text(encoding="utf-8"))
    rep["period"]["end_utc"] = "2026-11-12T04:00:02.000000Z"
    rep_bytes = json.dumps(rep).encode("utf-8")
    (bad_dir / "report.json").write_bytes(rep_bytes)
    run_meta = json.loads((bad_dir / "run.json").read_text(encoding="utf-8"))
    for art in run_meta["artifacts"]:
        if art["name"] == "report.json":
            art["sha256"] = hashlib.sha256(rep_bytes).hexdigest()
            if "bytes" in art:
                art["bytes"] = len(rep_bytes)
            if "size_bytes" in art:
                art["size_bytes"] = len(rep_bytes)
    (bad_dir / "run.json").write_text(json.dumps(run_meta), encoding="utf-8")
    with pytest.raises(AnalysisExportError) as exc_info:
        _export_for_run(bad_runtime, bad_dir, first_run_id, tmp_path / "bad_manifest.json")
    assert exc_info.value.code == "PERIOD_BOUNDS_INVALID"


def test_finding_10_egress_guard_wechat_id_regex_linear_time_no_redos() -> None:
    import time

    started = time.monotonic()
    validate_egress_text(".a" * 32768, field_name="body", max_length=70000)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5, f"wechat_id regex regressed to superlinear time: {elapsed:.3f}s"

    for sample in ("contact wxid_abcd1234", "group 123456@chatroom"):
        with pytest.raises(AnalysisExportError) as exc_info:
            validate_egress_text(sample, field_name="body")
        assert exc_info.value.code == "EGRESS_IDENTITY_BLOCKED"


def test_finding_11_egress_guard_blocks_unicode_cf_mn_smuggling_and_numeric_pair_leaks() -> None:
    # 1. Unicode Cf / invisible Mn smuggling characters are rejected
    for smuggled in (
        "sk-\u2063live-1234567890abcdef",
        "my_real\u034f_acct",
        "alice\ufe0f@example.com",
        "/etc\U000e0041/passwd",
        "api_key\u2061=supersecretvalue",
    ):
        with pytest.raises(AnalysisExportError) as exc_info:
            validate_egress_text(smuggled, field_name="text", forbidden_literals=("my_real_acct",))
        assert exc_info.value.code == "EGRESS_CONTROL_CHAR_FORBIDDEN", smuggled

    # 2. Numeric JSON int node matching >=4-digit forbidden account literal is blocked
    with pytest.raises(AnalysisExportError) as exc_info:
        validate_egress_payload(
            {"account": 88881234},
            context="question",
            forbidden_literals=("88881234",),
        )
    assert exc_info.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED"

    # 3. Freeform key=value split leaks (holder=5, holder=5%) are blocked
    for leaked_obj in ({"holder": 5}, {"holder": "5%"}):
        with pytest.raises(AnalysisExportError) as exc_info:
            validate_egress_payload(
                leaked_obj,
                context="question",
                forbidden_literals=("5",),
            )
        assert exc_info.value.code == "EGRESS_SENSITIVE_LITERAL_BLOCKED", leaked_obj

    # 4. Closed allowlisted numeric metric keys are NOT false-positived
    validate_egress_payload(
        {"strike": 5, "count": 5},
        context="snapshot",
        forbidden_literals=("5",),
        allowed_keys=frozenset({"strike", "count"}),
    )

