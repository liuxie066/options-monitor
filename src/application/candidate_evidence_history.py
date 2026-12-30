from __future__ import annotations

"""Classify and load candidate evidence without parsing legacy CSVs or retired v1/v3 snapshots."""

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Mapping

from src.application.candidate_snapshot_manifest import (
    CANDIDATE_SNAPSHOT_MANIFEST_FILE,
    CANDIDATE_SNAPSHOT_MANIFEST_V1_FILE,
    CANDIDATE_SNAPSHOT_MANIFEST_V3_FILE,
    CandidateSnapshotManifestError,
    _load_latest_candidate_snapshot_bundle,
    load_candidate_snapshot_bundle,
)
from src.application.experience_candidate_snapshot import (
    EXPERIENCE_CANDIDATE_MANIFEST_FILE,
    EXPERIENCE_OWNER_FILES,
    _experience_projection,
    _validate_manifest as _validate_experience_manifest,
    _validate_owner as _validate_experience_owner,
    ExperienceCandidateSnapshotError,
    load_experience_candidate_snapshot_bundle,
)
from src.application.cc_lp_candidate_snapshot import (
    CC_LP_CANDIDATE_SNAPSHOT_FILE,
    CC_LP_CANDIDATE_SNAPSHOT_SCHEMA,
)
from src.application.combo_yield_candidate_snapshot import (
    COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE,
    COMBO_YIELD_CANDIDATE_SNAPSHOT_SCHEMA,
    ComboYieldCandidateSnapshotError,
    expand_combo_yield_snapshot_storage,
)
from src.application.opening_candidate_snapshot import (
    OPENING_CANDIDATE_SNAPSHOT_FILE,
    OPENING_CANDIDATE_SNAPSHOT_SCHEMA,
    OPENING_BROKER_SNAPSHOT_SCHEMA,
    OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA,
)
from src.application.strategy_scan_status import (
    STRATEGY_SCAN_STATUS_INDEX_V2_FILE,
    STRATEGY_SCAN_STATUS_INDEX_V3_FILE,
    STRATEGY_SCAN_STATUS_INDEX_V4_FILE,
    StrategyScanStatusError,
    validate_strategy_scan_status_index_v3,
)
from src.application.source_receipts import sha256_bytes


CANDIDATE_EVIDENCE_CLASSIFICATION_SCHEMA = "candidate_evidence_compatibility.v1"
SUPPORTED = "supported"
SUPPORTED_LIMITED_LEGACY_SNAPSHOT = "supported_limited_legacy_snapshot"
UNSUPPORTED_LEGACY_CSV_ONLY = "unsupported_legacy_csv_only"
UNSUPPORTED_SNAPSHOT_MISSING = "unsupported_snapshot_missing"
UNSUPPORTED_SNAPSHOT_SCHEMA = "unsupported_snapshot_schema"
NOT_SCANNED = "not_scanned"
NON_CONTRIBUTING_EXPERIENCE = "non_contributing_experience"
CANDIDATE_EVIDENCE_STATES = frozenset(
    {
        SUPPORTED,
        SUPPORTED_LIMITED_LEGACY_SNAPSHOT,
        UNSUPPORTED_LEGACY_CSV_ONLY,
        UNSUPPORTED_SNAPSHOT_MISSING,
        UNSUPPORTED_SNAPSHOT_SCHEMA,
        NOT_SCANNED,
        NON_CONTRIBUTING_EXPERIENCE,
    }
)

_LEGACY_INDEX_FILE = "strategy_scan_status_index.v1.json"
_OWNER_FILES = {
    "opening": OPENING_CANDIDATE_SNAPSHOT_FILE,
    "sp_lc": COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE,
    "cc_lp": CC_LP_CANDIDATE_SNAPSHOT_FILE,
    "wheel_v1": "wheel_candidate_snapshot.json",
    "wheel_v2": "wheel_candidate_snapshot.v2.json",
    "wheel_v3": "wheel_candidate_snapshot.v3.json",
}
_KNOWN_MANIFEST_FILES = (
    CANDIDATE_SNAPSHOT_MANIFEST_V1_FILE,
    EXPERIENCE_CANDIDATE_MANIFEST_FILE,
    CANDIDATE_SNAPSHOT_MANIFEST_V3_FILE,
    CANDIDATE_SNAPSHOT_MANIFEST_FILE,
)
_SEALED_OWNER_SCHEMAS = {
    OPENING_CANDIDATE_SNAPSHOT_SCHEMA,
    OPENING_BROKER_SNAPSHOT_SCHEMA,
    OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA,
    COMBO_YIELD_CANDIDATE_SNAPSHOT_SCHEMA,
    CC_LP_CANDIDATE_SNAPSHOT_SCHEMA,
    "combo_yield_candidate_snapshot.v2",
    "combo_yield_candidate_snapshot.v3",
    "cc_lp_candidate_snapshot.v2",
    "cc_lp_candidate_snapshot.v3",
    "wheel_candidate_snapshot.v1",
    "wheel_candidate_snapshot.v2",
    "wheel_candidate_snapshot.v3",
}
_LEGACY_CANDIDATE_SUFFIXES = (
    "_candidates.csv",
    "_candidates_labeled.csv",
    "_candidates_reject_log.csv",
    "_reject_log.csv",
    "_pair_diagnostics.csv",
    "_rank_shadow.csv",
    "_put_universe.csv",
    "_put_universe_labeled.csv",
    "_put_universe_cash_filtered.csv",
    "_put_universe_underwritten.csv",
)


class CandidateEvidenceHistoryError(RuntimeError):
    """Raised when historical evidence cannot be classified safely."""


@dataclass(frozen=True)
class AccountCandidateEvidence:
    classification: dict[str, Any]
    owners: dict[str, dict[str, Any]]
    status_index: dict[str, Any] | None
    manifest: dict[str, Any] | None
    account_dir: Path

    @property
    def contributes_evidence(self) -> bool:
        return self.classification["status"] in {
            SUPPORTED,
            SUPPORTED_LIMITED_LEGACY_SNAPSHOT,
        }


def load_candidate_snapshot_bundle_for_inspection(
    *, base: Path, run_id: str, account: str,
) -> dict[str, Any]:
    """Load current formal v4 or experience candidate evidence for inspection."""

    run_id_norm = _safe_identity(run_id, "run_id")
    account_norm = _safe_identity(account, "account").lower()
    state_dir = (
        Path(base).resolve()
        / "output_runs"
        / run_id_norm
        / "accounts"
        / account_norm
        / "state"
    )
    present = [
        name
        for name in _KNOWN_MANIFEST_FILES
        if (state_dir / name).exists() or (state_dir / name).is_symlink()
    ]
    if len(present) != 1:
        if present:
            raise CandidateSnapshotManifestError("artifact_version_mismatch")
        raise CandidateSnapshotManifestError(
            "candidate snapshot manifest is unavailable"
        )
    manifest_name = present[0]
    if manifest_name == CANDIDATE_SNAPSHOT_MANIFEST_FILE:
        return load_candidate_snapshot_bundle(
            base=base,
            run_id=run_id_norm,
            account=account_norm,
        )
    if manifest_name == EXPERIENCE_CANDIDATE_MANIFEST_FILE:
        try:
            return load_experience_candidate_snapshot_bundle(
                base=base,
                run_id=run_id_norm,
                account=account_norm,
            )
        except ExperienceCandidateSnapshotError as exc:
            raise CandidateSnapshotManifestError(str(exc)) from exc
    raise CandidateSnapshotManifestError("historical candidate manifest is unsupported")


def load_latest_candidate_snapshot_bundle_for_inspection(
    *, base: Path, account: str,
) -> dict[str, Any]:
    """Resolve the latest account run through the inspection-only loader."""

    return _load_latest_candidate_snapshot_bundle(
        base=base,
        account=account,
        loader=load_candidate_snapshot_bundle_for_inspection,
    )


def validate_historical_candidate_snapshot_bundle_bytes(
    *,
    manifest_name: str,
    files: Mapping[str, bytes],
    account_names: list[str],
    state_names: list[str],
    run_id: str,
    account: str,
    dependencies: Mapping[str, bytes],
    check: Any = lambda: None,
    require_external_bindings: bool = True,
) -> dict[str, Any]:
    """Validate sealed experience bundle bytes; reject retired v1/v3 manifests."""

    if manifest_name == EXPERIENCE_CANDIDATE_MANIFEST_FILE:
        return _validate_historical_experience_bundle_bytes(
            manifest_name=manifest_name,
            files=files,
            account_names=account_names,
            state_names=state_names,
            run_id=run_id,
            account=account,
            dependencies=dependencies,
            check=check,
            require_external_bindings=require_external_bindings,
        )
    raise CandidateSnapshotManifestError("historical candidate manifest is unsupported")


def _validate_historical_experience_bundle_bytes(
    *,
    manifest_name: str,
    files: Mapping[str, bytes],
    account_names: list[str],
    state_names: list[str],
    run_id: str,
    account: str,
    dependencies: Mapping[str, bytes],
    check: Any,
    require_external_bindings: bool,
) -> dict[str, Any]:
    manifest = _decoded_file(files, "state/" + manifest_name, check=check)
    try:
        _validate_experience_manifest(
            manifest,
            expected_run_id=run_id,
            expected_account=account,
        )
    except ExperienceCandidateSnapshotError as exc:
        raise CandidateSnapshotManifestError(str(exc)) from exc
    if set(state_names).intersection(_KNOWN_MANIFEST_FILES) != {manifest_name}:
        raise CandidateSnapshotManifestError("artifact_version_mismatch")
    expected_files = {
        EXPERIENCE_OWNER_FILES[owner]
        for owner in manifest["expected_owners"]
    }
    all_owner_files = set(EXPERIENCE_OWNER_FILES.values()) | {
        "wheel_candidate_snapshot.json",
        "wheel_candidate_snapshot.v2.json",
        "wheel_candidate_snapshot.v3.json",
    }
    if set(state_names).intersection(all_owner_files) != expected_files:
        raise CandidateSnapshotManifestError("artifact_version_mismatch")
    if set(account_names).intersection(
        {
            STRATEGY_SCAN_STATUS_INDEX_V2_FILE,
            STRATEGY_SCAN_STATUS_INDEX_V3_FILE,
            STRATEGY_SCAN_STATUS_INDEX_V4_FILE,
            "strategy_scan_status_index.v5.json",
        }
    ) != {STRATEGY_SCAN_STATUS_INDEX_V3_FILE}:
        raise CandidateSnapshotManifestError("artifact_version_mismatch")
    binding = dict(manifest["status_index"])
    index = _decoded_file(files, binding["relpath"], check=check)
    try:
        validate_strategy_scan_status_index_v3(
            index,
            expected_run_id=run_id,
            expected_account=account,
            expected_account_config_sha256=manifest["account_config_sha256"],
        )
    except StrategyScanStatusError as exc:
        raise CandidateSnapshotManifestError(
            "experience status index is invalid"
        ) from exc
    if (
        sha256_bytes(files[binding["relpath"]]) != binding["sha256"]
        or index.get("content_sha256") != binding["content_sha256"]
        or _experience_projection(index) != _experience_projection(manifest)
    ):
        raise CandidateSnapshotManifestError(
            "experience status index binding mismatch"
        )
    index_owners = sorted(
        {
            str(row.get("candidate_owner") or "").strip().lower()
            for row in index.get("items") or []
        }
    )
    index_markets = sorted(
        {
            str(row.get("market") or "").strip().upper()
            for row in index.get("items") or []
            if str(row.get("market") or "").strip()
        }
    )
    if (
        index_owners != manifest["expected_owners"]
        or index_markets != manifest["markets"]
    ):
        raise CandidateSnapshotManifestError("experience status scope mismatch")
    owners: dict[str, dict[str, Any]] = {}
    for entry in manifest["owner_snapshots"]:
        check()
        owner = str(entry["candidate_owner"])
        relpath = str(entry["relpath"])
        snapshot = _decoded_file(files, relpath, check=check)
        try:
            _validate_experience_owner(snapshot, owner=owner)
        except ExperienceCandidateSnapshotError as exc:
            raise CandidateSnapshotManifestError(str(exc)) from exc
        if (
            sha256_bytes(files[relpath]) != entry["sha256"]
            or snapshot.get("run_id") != run_id
            or snapshot.get("account") != account
            or snapshot.get("candidate_owner") != owner
            or snapshot.get("account_config_sha256")
            != manifest["account_config_sha256"]
            or snapshot.get("strategy_policy_sha256")
            != manifest["strategy_policy_sha256"]
            or snapshot.get("sealed_at_utc") != manifest["sealed_at_utc"]
            or snapshot.get("content_sha256") != entry["content_sha256"]
            or snapshot.get("opening_status") != entry["opening_status"]
            or _experience_projection(snapshot) != _experience_projection(manifest)
        ):
            raise CandidateSnapshotManifestError(
                "experience owner binding mismatch"
            )
        owner_markets = {
            str(row.get("market") or "").strip().upper()
            for row in index.get("items") or []
            if str(row.get("candidate_owner") or "").strip().lower() == owner
        }
        expected_market = next(iter(owner_markets)) if len(owner_markets) == 1 else "MULTI"
        if snapshot.get("market") != expected_market:
            raise CandidateSnapshotManifestError("experience owner market mismatch")
        expected_scopes = sorted(
            (
                str(row.get("symbol") or "").strip().upper(),
                str(row.get("strategy_mode") or "").strip().lower(),
                str(row.get("status") or "").strip().lower(),
                str(row.get("reason") or row.get("reason_code") or "").strip(),
                row.get("candidate_count"),
            )
            for row in index.get("items") or []
            if str(row.get("candidate_owner") or "").strip().lower() == owner
        )
        actual_scopes = sorted(
            (
                str(row.get("symbol") or "").strip().upper(),
                str(row.get("strategy_mode") or "").strip().lower(),
                str(row.get("status") or "").strip().lower(),
                str(row.get("reason_code") or "").strip(),
                row.get("candidate_count"),
            )
            for row in snapshot.get("scope_results") or []
            if isinstance(row, Mapping)
        )
        if actual_scopes != expected_scopes:
            raise CandidateSnapshotManifestError("experience owner scope mismatch")
        for dependency in snapshot.get("dependencies") or []:
            check()
            dep_relpath = str(dependency.get("relpath") or "").strip()
            if dep_relpath and dep_relpath in dependencies and (
                sha256_bytes(dependencies[dep_relpath]) != dependency.get("sha256")
            ):
                raise CandidateSnapshotManifestError(
                    "candidate dependency binding mismatch"
                )
            if dep_relpath and dep_relpath not in dependencies and require_external_bindings:
                raise CandidateSnapshotManifestError(
                    "candidate dependency binding mismatch"
                )
        owners[owner] = snapshot
    return {"manifest": manifest, "status_index": index, "owners": owners}


def _decoded_file(
    files: Mapping[str, bytes], name: str, *, check: Any = lambda: None,
) -> dict[str, Any]:
    check()
    try:
        payload = json.loads(files[name].decode("utf-8"))
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CandidateSnapshotManifestError(
            "historical candidate bundle data is unavailable"
        ) from exc
    if not isinstance(payload, dict):
        raise CandidateSnapshotManifestError(
            "historical candidate bundle data is invalid"
        )
    if name == "state/" + COMBO_YIELD_CANDIDATE_SNAPSHOT_FILE:
        try:
            return expand_combo_yield_snapshot_storage(payload)
        except ComboYieldCandidateSnapshotError as exc:
            raise CandidateSnapshotManifestError(str(exc)) from exc
    return payload


def _safe_identity(value: Any, field: str) -> str:
    text = _required(value, field)
    if text in {".", ".."} or Path(text).name != text:
        raise CandidateSnapshotManifestError(
            "candidate snapshot identity is invalid"
        )
    return text


def load_account_candidate_evidence(
    *,
    base: Path,
    run_id: str,
    account: str,
    runs_root: Path | None = None,
) -> AccountCandidateEvidence:
    """Load current formal v4 or experience snapshot evidence for one account run.

    Legacy candidate CSV names are inspected only as directory metadata. Their
    bytes are never opened and cannot contribute candidate facts.
    """

    root = Path(base).resolve()
    run_id_norm = _required(run_id, "run_id")
    account_norm = _required(account, "account").lower()
    resolved_runs_root, authority_base = _runs_root_and_authority_base(
        base=root,
        runs_root=runs_root,
    )
    account_dir = resolved_runs_root / run_id_norm / "accounts" / account_norm
    state_dir = account_dir / "state"
    legacy_csv_names = _legacy_candidate_names(account_dir)
    common = {
        "schema_version": CANDIDATE_EVIDENCE_CLASSIFICATION_SCHEMA,
        "run_id": run_id_norm,
        "account": account_norm,
        "legacy_candidate_files": legacy_csv_names,
    }

    formal_manifests_present = [
        state_dir / name
        for name in (
            CANDIDATE_SNAPSHOT_MANIFEST_V1_FILE,
            CANDIDATE_SNAPSHOT_MANIFEST_V3_FILE,
            CANDIDATE_SNAPSHOT_MANIFEST_FILE,
        )
        if (state_dir / name).exists() or (state_dir / name).is_symlink()
    ]
    experience_manifest_path = state_dir / EXPERIENCE_CANDIDATE_MANIFEST_FILE
    if experience_manifest_path.exists() or experience_manifest_path.is_symlink():
        if formal_manifests_present:
            return _result(
                account_dir=account_dir,
                common=common,
                status=UNSUPPORTED_SNAPSHOT_SCHEMA,
                reason_code="formal_and_experience_manifests_conflict",
            )
        try:
            bundle = load_experience_candidate_snapshot_bundle(
                base=authority_base,
                run_id=run_id_norm,
                account=account_norm,
            )
        except ExperienceCandidateSnapshotError as exc:
            return _result(
                account_dir=account_dir,
                common=common,
                status=UNSUPPORTED_SNAPSHOT_SCHEMA,
                reason_code="experience_candidate_manifest_invalid",
                detail=str(exc),
            )
        return _result(
            account_dir=account_dir,
            common=common,
            status=NON_CONTRIBUTING_EXPERIENCE,
            reason_code="experience_candidate_not_executable",
            owners=dict(bundle["owners"]),
            status_index=dict(bundle["status_index"]),
            manifest=dict(bundle["manifest"]),
        )
    if formal_manifests_present:
        try:
            bundle = load_candidate_snapshot_bundle_for_inspection(
                base=authority_base,
                run_id=run_id_norm,
                account=account_norm,
            )
        except CandidateSnapshotManifestError as exc:
            return _result(
                account_dir=account_dir,
                common=common,
                status=UNSUPPORTED_SNAPSHOT_SCHEMA,
                reason_code="candidate_snapshot_manifest_invalid",
                detail=str(exc),
            )
        is_experience = bundle["manifest"].get("scan_mode") == "experience"
        return _result(
            account_dir=account_dir,
            common=common,
            status=NON_CONTRIBUTING_EXPERIENCE if is_experience else SUPPORTED,
            reason_code=(
                "experience_candidate_not_executable"
                if is_experience
                else "candidate_snapshot_manifest_valid"
            ),
            owners=dict(bundle["owners"]),
            status_index=dict(bundle["status_index"]),
            manifest=dict(bundle["manifest"]),
            extra={
                "markets": sorted(
                    str(value).strip().lower()
                    for value in bundle["manifest"].get("markets") or []
                    if str(value).strip()
                ),
            },
        )

    owner_payloads, owner_read_errors = _read_owner_payloads(state_dir)
    if any(
        (account_dir / filename).exists()
        for filename in (
            STRATEGY_SCAN_STATUS_INDEX_V2_FILE,
            STRATEGY_SCAN_STATUS_INDEX_V3_FILE,
            STRATEGY_SCAN_STATUS_INDEX_V4_FILE,
            "strategy_scan_status_index.v5.json",
        )
    ) or any(
        payload.get("schema_version") in _SEALED_OWNER_SCHEMAS
        for payload in owner_payloads.values()
    ):
        return _result(
            account_dir=account_dir,
            common=common,
            status=UNSUPPORTED_SNAPSHOT_MISSING,
            reason_code="candidate_snapshot_manifest_missing",
        )
    if (account_dir / _LEGACY_INDEX_FILE).exists() or owner_payloads or owner_read_errors:
        return _result(
            account_dir=account_dir,
            common=common,
            status=UNSUPPORTED_SNAPSHOT_SCHEMA,
            reason_code="orphan_candidate_snapshot_invalid",
            detail=owner_read_errors[0] if owner_read_errors else None,
        )
    if legacy_csv_names:
        return _result(
            account_dir=account_dir,
            common=common,
            status=UNSUPPORTED_LEGACY_CSV_ONLY,
            reason_code="legacy_candidate_csv_without_sealed_snapshot",
        )
    if _has_other_scan_evidence(account_dir):
        return _result(
            account_dir=account_dir,
            common=common,
            status=UNSUPPORTED_SNAPSHOT_MISSING,
            reason_code="scan_evidence_without_candidate_snapshot",
        )
    return _result(
        account_dir=account_dir,
        common=common,
        status=NOT_SCANNED,
        reason_code="candidate_scan_evidence_absent",
    )


def load_run_candidate_evidence(
    *,
    base: Path,
    run_id: str,
    runs_root: Path | None = None,
) -> list[AccountCandidateEvidence]:
    root = Path(base).resolve()
    run_id_norm = _required(run_id, "run_id")
    resolved_runs_root, _authority_base = _runs_root_and_authority_base(
        base=root,
        runs_root=runs_root,
    )
    accounts_dir = resolved_runs_root / run_id_norm / "accounts"
    if not accounts_dir.is_dir():
        return []
    return [
        load_account_candidate_evidence(
            base=root,
            run_id=run_id_norm,
            account=path.name,
            runs_root=resolved_runs_root,
        )
        for path in sorted(accounts_dir.iterdir(), key=lambda item: item.name)
        if path.is_dir() and not path.is_symlink()
    ]


def summarize_run_candidate_evidence(
    *,
    base: Path,
    run_id: str,
    runs_root: Path | None = None,
) -> dict[str, Any]:
    evidence = load_run_candidate_evidence(
        base=base,
        run_id=run_id,
        runs_root=runs_root,
    )
    counts = {
        state: sum(item.classification["status"] == state for item in evidence)
        for state in sorted(CANDIDATE_EVIDENCE_STATES)
    }
    strict = bool(evidence) and all(item.classification["status"] == SUPPORTED for item in evidence)
    return {
        "schema_version": CANDIDATE_EVIDENCE_CLASSIFICATION_SCHEMA,
        "run_id": _required(run_id, "run_id"),
        "accounts": [item.classification for item in evidence],
        "counts": counts,
        "reason_code": (
            "all_accounts_manifest_supported"
            if strict
            else "candidate_evidence_coverage_incomplete"
            if evidence
            else "run_has_no_account_candidate_evidence"
        ),
    }


def _result(
    *,
    account_dir: Path,
    common: dict[str, Any],
    status: str,
    reason_code: str,
    owners: dict[str, dict[str, Any]] | None = None,
    status_index: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
    detail: str | None = None,
    extra: dict[str, Any] | None = None,
) -> AccountCandidateEvidence:
    classification = {
        **common,
        "status": status,
        "reason_code": reason_code,
        "contributes_snapshot_facts": status in {SUPPORTED, SUPPORTED_LIMITED_LEGACY_SNAPSHOT},
        "contributes_evidence": status in {SUPPORTED, SUPPORTED_LIMITED_LEGACY_SNAPSHOT},
        "owner_snapshots": sorted((owners or {}).keys()),
    }
    if detail:
        classification["detail"] = detail
    if extra:
        classification.update(extra)
    return AccountCandidateEvidence(
        classification=classification,
        owners=owners or {},
        status_index=status_index,
        manifest=manifest,
        account_dir=account_dir,
    )


def _read_owner_payloads(
    state_dir: Path,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    payloads: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for owner, filename in _OWNER_FILES.items():
        path = state_dir / filename
        if not path.exists():
            continue
        if not path.is_file() or path.is_symlink():
            errors.append(f"{filename}:not_regular")
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{filename}:{type(exc).__name__}")
            continue
        if not isinstance(payload, dict):
            errors.append(f"{filename}:not_object")
            continue
        payloads[owner] = payload
    return payloads, errors


def _legacy_candidate_names(account_dir: Path) -> list[str]:
    if not account_dir.is_dir():
        return []
    names: list[str] = []
    for path in account_dir.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name.lower()
        if name.endswith(_LEGACY_CANDIDATE_SUFFIXES):
            names.append(path.relative_to(account_dir).as_posix())
    return sorted(set(names))


def _has_other_scan_evidence(account_dir: Path) -> bool:
    if not account_dir.is_dir():
        return False
    evidence_names = {
        "candidate_filter_trace.jsonl",
        _LEGACY_INDEX_FILE,
        STRATEGY_SCAN_STATUS_INDEX_V2_FILE,
        STRATEGY_SCAN_STATUS_INDEX_V4_FILE,
    }
    for path in account_dir.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name.lower()
        if (
            name in evidence_names
            or name.endswith("_scan_status.json")
            or name.endswith("_scan_status.v2.json")
        ):
            return True
    return False


def _required(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise CandidateEvidenceHistoryError(f"{field} is required")
    return text


def _runs_root_and_authority_base(
    *,
    base: Path,
    runs_root: Path | None,
) -> tuple[Path, Path]:
    root = Path(base).resolve()
    resolved = Path(runs_root).expanduser().resolve() if runs_root is not None else (root / "output_runs").resolve()
    if resolved.name != "output_runs":
        raise CandidateEvidenceHistoryError("candidate evidence runs_root must name an output_runs directory")
    return resolved, resolved.parent


__all__ = [
    "AccountCandidateEvidence",
    "CANDIDATE_EVIDENCE_CLASSIFICATION_SCHEMA",
    "CANDIDATE_EVIDENCE_STATES",
    "CandidateEvidenceHistoryError",
    "NOT_SCANNED",
    "NON_CONTRIBUTING_EXPERIENCE",
    "SUPPORTED",
    "SUPPORTED_LIMITED_LEGACY_SNAPSHOT",
    "UNSUPPORTED_LEGACY_CSV_ONLY",
    "UNSUPPORTED_SNAPSHOT_MISSING",
    "UNSUPPORTED_SNAPSHOT_SCHEMA",
    "load_account_candidate_evidence",
    "load_candidate_snapshot_bundle_for_inspection",
    "load_latest_candidate_snapshot_bundle_for_inspection",
    "load_run_candidate_evidence",
    "summarize_run_candidate_evidence",
    "validate_historical_candidate_snapshot_bundle_bytes",
]
