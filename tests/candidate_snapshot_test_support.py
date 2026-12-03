"""Synthetic dependency fingerprints and historical combo snapshot fixtures for tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.candidate_snapshot_contract import (
    combo_opening_status,
    dependency_hash,
    normalize_combo_scope_results,
    normalize_dependencies,
    normalize_json_value,
    required_text,
    sha256_text,
    utc_timestamp,
    validate_candidate_run_mode,
)
from src.application.cc_lp_candidate_snapshot import (
    CC_LP_CANDIDATE_SNAPSHOT_FILE,
    CC_LP_CANDIDATE_SNAPSHOT_SCHEMA,
    validate_cc_lp_candidate_snapshot,
)
from src.application.combo_yield_candidate_snapshot import (
    COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE,
    COMBO_YIELD_CANDIDATE_SNAPSHOT_SCHEMA,
    _bind_selection_states,
    _funding_put_decisions,
    _pair_evaluations,
    _pairs,
    _rank_records,
    validate_combo_yield_candidate_snapshot,
)
from src.application.payload_helpers import canonical_json_bytes_lines, readable_json_bytes


def snapshot_dependency_rows(hash_chars: str = "abcde") -> list[dict]:
    return [
        {"kind": kind, "relpath": None, "sha256": char * 64}
        for kind, char in zip(
            ("required_data", "portfolio", "ledger", "fx", "earnings_rv"), hash_chars, strict=True,
        )
    ]


def write_historical_combo_yield_snapshot(
    *,
    base: Path,
    run_id: str,
    account: str,
    market: str,
    account_config_sha256: str,
    strategy_policy_sha256: str,
    dependencies: Iterable[Mapping[str, Any]],
    scan_statuses: Iterable[Mapping[str, Any]],
    funding_put_decisions: Iterable[Mapping[str, Any]] = (),
    pair_evaluations: Iterable[Mapping[str, Any]] = (),
    rank_records: Iterable[Mapping[str, Any]] = (),
    ranked_pairs: Iterable[Mapping[str, Any]] = (),
    opening_status: str | None = None,
    run_mode: Mapping[str, Any] | None = None,
    sealed_at: str = "2026-08-12T01:00:00Z",
    compact_single_funding_input: bool = False,
    pretty: bool = False,
) -> dict[str, Any]:
    """Write a schema-valid historical combo_yield_candidate_snapshot.v4 JSON fixture."""
    run_id_norm = required_text(run_id, "run_id")
    account_norm = required_text(account, "account").lower()
    market_norm = required_text(market, "market").upper()
    mode_fields = validate_candidate_run_mode(run_mode or {"scan_mode": "standard", "executable": True})
    state_dir = Path(base) / "output_runs" / run_id_norm / "accounts" / account_norm / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE

    if mode_fields["scan_mode"] == "experience":
        from src.application.experience_candidate_snapshot import seal_experience_candidate_owner

        return seal_experience_candidate_owner(
            base=base,
            run_id=run_id_norm,
            account=account_norm,
            market=market_norm,
            owner="sp_lc",
            account_config_sha256=account_config_sha256,
            strategy_policy_sha256=strategy_policy_sha256,
            dependencies=dependencies,
            scan_statuses=scan_statuses,
            selected_candidates=list(ranked_pairs),
            evidence={
                "funding_put_decisions": list(funding_put_decisions),
                "pair_evaluations": list(pair_evaluations),
                "rank_records": list(rank_records),
            },
            run_mode=mode_fields,
            sealed_at=sealed_at,
        )

    deps = normalize_dependencies(dependencies, verify_root=Path(base).resolve())
    scopes = normalize_combo_scope_results(scan_statuses, owner="sp_lc")
    decisions = _funding_put_decisions(list(funding_put_decisions))
    evaluations = _pair_evaluations(list(pair_evaluations))
    ranks = _rank_records(list(rank_records))
    pairs = _pairs(list(ranked_pairs))
    bound_evals = _bind_selection_states(evaluations, rank_records=ranks, ranked_pairs=pairs)
    computed_status = combo_opening_status(scopes, selected_count=len(pairs))
    if opening_status is not None and str(opening_status).strip().lower() != computed_status:
        raise ValueError(f"opening_status mismatch: {opening_status!r} != {computed_status!r}")
    resolved_status = computed_status
    content = normalize_json_value(
        {
            "schema_version": COMBO_YIELD_CANDIDATE_SNAPSHOT_SCHEMA,
            "run_id": run_id_norm,
            "account": account_norm,
            "market": market_norm,
            "candidate_owner": "sp_lc",
            **mode_fields,
            "account_config_sha256": sha256_text(account_config_sha256, "account_config_sha256"),
            "strategy_policy_sha256": sha256_text(strategy_policy_sha256, "strategy_policy_sha256"),
            "required_data_manifest_sha256": dependency_hash(deps, "required_data"),
            "sealed_at_utc": utc_timestamp(sealed_at),
            "dependencies": deps,
            "scope_results": scopes,
            "funding_put_decisions": decisions,
            "pair_evaluations": bound_evals,
            "rank_records": ranks,
            "ranked_pairs": pairs,
            "opening_status": resolved_status,
        },
        field="combo_snapshot",
    )
    payload = {**content, "content_sha256": canonical_sha256(content)}
    validate_combo_yield_candidate_snapshot(
        payload,
        expected_run_id=run_id_norm,
        expected_account=account_norm,
        verify_dependency_root=Path(base).resolve(),
    )
    disk_payload = dict(payload)
    if compact_single_funding_input and decisions:
        compact_decisions = [
            {k: v for k, v in row.items() if k != "normalized_input"}
            for row in decisions
        ]
        disk_payload = {
            **payload,
            "storage_encoding": "single_funding_input.v1",
            "funding_put_decisions": compact_decisions,
        }
    serializer = readable_json_bytes if pretty else canonical_json_bytes_lines
    target.write_bytes(serializer(disk_payload))
    return payload


def write_historical_cc_lp_snapshot(
    *,
    base: Path,
    run_id: str,
    account: str,
    market: str,
    account_config_sha256: str,
    strategy_policy_sha256: str,
    dependencies: Iterable[Mapping[str, Any]],
    scan_statuses: Iterable[Mapping[str, Any]],
    ranked_pairs: Iterable[Mapping[str, Any]] = (),
    run_mode: Mapping[str, Any] | None = None,
    sealed_at: str = "2026-08-12T01:00:00Z",
    pretty: bool = False,
) -> dict[str, Any]:
    """Write a schema-valid historical cc_lp_candidate_snapshot.v4 JSON fixture."""
    run_id_norm = required_text(run_id, "run_id")
    account_norm = required_text(account, "account").lower()
    market_norm = required_text(market, "market").upper()
    mode_fields = validate_candidate_run_mode(run_mode or {"scan_mode": "standard", "executable": True})
    state_dir = Path(base) / "output_runs" / run_id_norm / "accounts" / account_norm / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / CC_LP_CANDIDATE_SNAPSHOT_FILE

    if mode_fields["scan_mode"] == "experience":
        from src.application.experience_candidate_snapshot import seal_experience_candidate_owner

        return seal_experience_candidate_owner(
            base=base,
            run_id=run_id_norm,
            account=account_norm,
            market=market_norm,
            owner="cc_lp",
            account_config_sha256=account_config_sha256,
            strategy_policy_sha256=strategy_policy_sha256,
            dependencies=dependencies,
            scan_statuses=scan_statuses,
            selected_candidates=list(ranked_pairs),
            evidence={},
            run_mode=mode_fields,
            sealed_at=sealed_at,
        )

    deps = normalize_dependencies(dependencies, verify_root=Path(base).resolve())
    scopes = normalize_combo_scope_results(scan_statuses, owner="cc_lp")
    pairs = [normalize_json_value(dict(row), field="cc_lp_pair") for row in ranked_pairs]
    opening_status = combo_opening_status(scopes, selected_count=len(pairs))
    content = normalize_json_value(
        {
            "schema_version": CC_LP_CANDIDATE_SNAPSHOT_SCHEMA,
            "run_id": run_id_norm,
            "account": account_norm,
            "market": market_norm,
            "candidate_owner": "cc_lp",
            **mode_fields,
            "account_config_sha256": sha256_text(account_config_sha256, "account_config_sha256"),
            "strategy_policy_sha256": sha256_text(strategy_policy_sha256, "strategy_policy_sha256"),
            "required_data_manifest_sha256": dependency_hash(deps, "required_data"),
            "sealed_at_utc": utc_timestamp(sealed_at),
            "dependencies": deps,
            "scope_results": scopes,
            "ranked_pairs": pairs,
            "opening_status": opening_status,
        },
        field="cc_lp_snapshot",
    )
    payload = {**content, "content_sha256": canonical_sha256(content)}
    validate_cc_lp_candidate_snapshot(
        payload,
        expected_run_id=run_id_norm,
        expected_account=account_norm,
        verify_dependency_root=Path(base).resolve(),
    )
    serializer = readable_json_bytes if pretty else canonical_json_bytes_lines
    target.write_bytes(serializer(payload))
    return payload
