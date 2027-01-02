"""Prove that distributed CI executed the exact target pytest collection via deterministic LPT sharding."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import zipfile

ALGORITHM_VERSION = "lpt-v1"
DEFAULT_WEIGHTS_PATH = Path(__file__).resolve().with_name("shard_durations.json")

VALID_HEAVY_LAYERS = ("benchmark", "historical_upgrade")
_VALID_HEAVY_LAYER_SET = frozenset(VALID_HEAVY_LAYERS)

# Authoritative heavy-layer test files eligible for PR-only skipping.
# Normal business tests can never self-opt-out via ad-hoc markers.
HEAVY_LAYER_FILES: dict[str, frozenset[str]] = {
    "benchmark": frozenset({
        "tests/test_benchmark_tick_execution.py",
        "tests/test_ledger_intervention_benchmark.py",
        "tests/test_market_scan_benchmark.py",
        "tests/test_required_data_scan_blob_benchmark.py",
        "tests/test_research_performance_baseline.py",
    }),
    "historical_upgrade": frozenset({
        "tests/test_v46124_cross_boundary_refusal.py",
    }),
}

_ARTIFACT_DIR_RE = re.compile(
    r"full-regression-(?P<run_id>[1-9][0-9]*)-(?P<attempt>[1-9][0-9]*)-(?P<shard>0|[1-9][0-9]*)"
)
_POSITIVE_INT_STR_RE = re.compile(r"[1-9][0-9]*")
_GIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_PHASE_ZIP_RE = re.compile(r"phase-durations-(?:[0-9]+-)*[0-9]+\.zip")

# Files whose modification forces the complete suite (all heavy layers).
_FORCE_ALL_EXACT_PATHS = frozenset({
    "pyproject.toml",
    "requirements.txt",
    "constraints.txt",
    ".gitattributes",
    "Makefile",
    "VERSION",
    "om",
    "tests/conftest.py",
})
_FORCE_ALL_PREFIXES = (
    ".github/ci/",
    ".github/workflows/",
    "requirements/",
    "constraints/",
)

# Known repository root files that are safe to classify as non-heavy when
# they do not match any heavy-layer trigger above. Any unknown path outside
# these roots/prefixes fails closed and forces the complete suite.
_KNOWN_SAFE_ROOT_FILES = frozenset({
    "AGENTS.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "CONFIGS.md",
    "CONFIGURATION_GUIDE.md",
    "DEPLOY.md",
    "LESSONS.md",
    "LICENSE",
    "README.md",
    "RUNBOOK.md",
    "SECURITY.md",
    "SKILL.md",
    ".gitignore",
})
_KNOWN_CLASSIFIED_DIR_PREFIXES = (
    "src/",
    "domain/",
    "tests/",
    "scripts/",
    "docs/",
    "configs/",
    "contracts/",
    "deploy/",
    "services/",
    "memory/",
    "codex/",
    "release/",
    ".githooks/",
    ".devflow/",
    ".claude/",
)

_HISTORICAL_UPGRADE_EXACT_PATHS = frozenset({
    "src/application/service_upgrade.py",
    "src/application/plugin_runtime.py",
    "src/application/optional_sdk_selection.py",
    "src/application/service_cleanup.py",
    "src/application/service_deploy.py",
    "src/application/service_drift.py",
    "src/application/service_lifecycle.py",
    "src/application/runtime_bundle.py",
    "src/application/position_advice_plugin.py",
    "src/application/opend_upgrade_receipt.py",
    "src/application/config_authoring_transaction.py",
    "src/application/config_features.py",
    "src/application/config_yaml.py",
    "src/application/config_primitives.py",
    "src/application/runtime_config_freshness.py",
    "src/application/runtime_config_paths.py",
    "src/application/runtime_config_readiness.py",
    "src/application/runtime_paths.py",
    "src/application/provider_admission.py",
    "src/application/release_target.py",
    "src/interfaces/cli/service_ops.py",
    "src/adapters/pm/__init__.py",
    "src/adapters/feishu/__init__.py",
    "src/adapters/wechat/__init__.py",
    "src/adapters/futu/market_opend.py",
    "src/adapters/futu/broker_futu.py",
    "src/adapters/longbridge/__init__.py",
    "domain/domain/position_advice/__init__.py",
    "domain/domain/close_advice_contracts.py",
    "domain/domain/close_advice.py",
    "scripts/install.sh",
    "scripts/om_root_upgrade.py",
    "scripts/python_runtime.sh",
    "scripts/release_check.py",
    "scripts/release_environment.py",
    "scripts/release_acceptance.py",
    "scripts/release_preflight.sh",
    ".github/ci/verify_uv_install.py",
    "tests/test_v46124_cross_boundary_refusal.py",
    "tests/test_builtin_consolidation_upgrade_cleanup_and_sdk.py",
    "tests/test_plugin_admission.py",
    "tests/test_position_advice_install.py",
    "tests/test_position_advice_package_upgrade.py",
    "tests/test_position_advice_optional_package.py",
    "tests/test_install_script.py",
    "tests/test_verify_uv_install.py",
    "tests/test_source_distribution.py",
    "tests/test_plan_b_upgrade_reliability.py",
})
_HISTORICAL_UPGRADE_PREFIXES = (
    "plugins/",
    "services/",
    "deploy/",
    "configs/",
    "release/",
)

_BENCHMARK_PREFIXES = (
    "domain/",
    "src/infrastructure/",
    "src/ports/",
    "src/adapters/futu/",
)
# Test modules fingerprinted by scripts/benchmark_tick_execution.py or directly
# imported by tests/tick_execution_benchmark_fixtures.py.
_BENCHMARK_FIXTURE_TEST_PATHS = frozenset({
    "tests/daily_brief_preparation_fixtures.py",
    "tests/cash_evidence_helpers.py",
    "tests/test_required_data_prefetch_inprocess.py",
    "tests/test_daily_decision_brief_service.py",
    "tests/test_trade_attribution_meituan.py",
    "tests/test_daily_decision_brief_repository_v2.py",
    "tests/test_market_data_provider.py",
})
# Subpackages under src/application/ that are strictly unrelated to the five
# benchmark suites; all other src/application/ modules conservatively trigger
# benchmark so newly added or indirectly called scan/tick/ledger modules cannot
# slip through an incomplete file allowlist.
_BENCHMARK_UNRELATED_APP_PREFIXES = (
    "src/application/analysis/",
    "src/application/bot/",
    "src/application/channels/",
    "src/application/inbound/",
    "src/application/performance/",
    "src/application/reports/",
    "src/application/secret_store/",
    "src/application/settings/",
    "src/application/setup/",
)


def _is_exact_int(value: object) -> bool:
    return type(value) is int


def _is_nonneg_finite_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0
    )


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _normalize_skip_layers(layers: Iterable[str] | None) -> tuple[str, ...]:
    if layers is None:
        return ()
    seen: set[str] = set()
    for layer in layers:
        if not isinstance(layer, str) or layer not in _VALID_HEAVY_LAYER_SET:
            raise ValueError(f"unsupported heavy layer: {layer!r}")
        seen.add(layer)
    return tuple(sorted(seen))


def layers_for_file(filename: str) -> frozenset[str]:
    return frozenset(
        layer for layer, members in HEAVY_LAYER_FILES.items() if filename in members
    )


def file_in_layers(nodeid: str, layers: Iterable[str]) -> bool:
    filename = nodeid.split("::", 1)[0]
    return any(filename in HEAVY_LAYER_FILES[layer] for layer in layers)


def shard_for(nodeid: str, count: int) -> int:
    """Legacy SHA-256 file hash partition kept for backwards-compatible callers."""
    if not _is_exact_int(count) or count < 1:
        raise ValueError("invalid shard count")
    filename = nodeid.split("::", 1)[0]
    return int.from_bytes(hashlib.sha256(filename.encode()).digest()[:8], "big") % count


def validate_duration_weights(weights: Mapping[str, float]) -> dict[str, float]:
    if not isinstance(weights, Mapping):
        raise ValueError("duration weights must be a mapping")
    cleaned: dict[str, float] = {}
    for key, value in weights.items():
        if not isinstance(key, str) or not key:
            raise ValueError("duration weight keys must be non-empty strings")
        if not _is_nonneg_finite_number(value):
            raise ValueError(f"invalid duration weight for {key!r}: {value!r}")
        cleaned[key] = float(value)
    return cleaned


def load_duration_weights(path: Path | None = None) -> dict[str, float]:
    target = DEFAULT_WEIGHTS_PATH if path is None else Path(path)
    if not target.exists() or target.is_symlink() or not target.is_file():
        raise ValueError(f"duration weights file does not exist or is invalid: {target}")
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"malformed duration weights JSON: {target}") from exc
    if not isinstance(payload, dict):
        raise ValueError("duration weights payload must be a JSON object")
    if not _is_exact_int(payload.get("schema_version")) or payload["schema_version"] != 1:
        raise ValueError("unsupported duration weights schema_version")
    if "default_seconds" in payload and not _is_nonneg_finite_number(payload["default_seconds"]):
        raise ValueError("invalid default_seconds in duration weights")
    raw_files = payload.get("files")
    if not isinstance(raw_files, dict) or not raw_files:
        raise ValueError("duration weights must include a non-empty files mapping")
    return validate_duration_weights(raw_files)


def resolve_duration_weights(weights: Mapping[str, float] | Path | None = None) -> dict[str, float]:
    if weights is None:
        return load_duration_weights(DEFAULT_WEIGHTS_PATH)
    if isinstance(weights, Path):
        return load_duration_weights(weights)
    return validate_duration_weights(weights)


def weights_fingerprint(weights: Mapping[str, float]) -> str:
    validated = validate_duration_weights(weights)
    canonical = json.dumps(
        {key: round(value, 6) for key, value in sorted(validated.items())},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def assign_shards(
    nodeids: Iterable[str],
    count: int,
    *,
    weights: Mapping[str, float] | Path | None = None,
) -> dict[str, int]:
    """Deterministically pack whole test files into shards using LPT scheduling.

    Unknown files receive the arithmetic mean of known weights (1.0s when the
    weight table is empty). Integer millisecond accounting prevents cross-host
    floating-point summation drift.
    """
    if not _is_exact_int(count) or count < 1:
        raise ValueError("invalid shard count")
    resolved_weights = resolve_duration_weights(weights)
    unknown_weight = (
        sum(resolved_weights.values()) / len(resolved_weights)
        if resolved_weights
        else 1.0
    )
    files = sorted({nodeid.split("::", 1)[0] for nodeid in nodeids})
    weighted_files = [
        (
            round((resolved_weights[filename] if filename in resolved_weights else unknown_weight) * 1000),
            filename,
        )
        for filename in files
    ]
    weighted_files.sort(key=lambda item: (-item[0], item[1]))

    loads = [0] * count
    file_counts = [0] * count
    assignment: dict[str, int] = {}
    for weight_ms, filename in weighted_files:
        shard = min(range(count), key=lambda idx: (loads[idx], file_counts[idx], idx))
        assignment[filename] = shard
        loads[shard] += weight_ms
        file_counts[shard] += 1
    return assignment


def _load_duration_payloads_from_dir(source_dir: Path) -> list[dict]:
    if not source_dir.exists() or source_dir.is_symlink() or not source_dir.is_dir():
        raise ValueError(f"duration source directory does not exist: {source_dir}")
    zips = sorted(
        entry for entry in source_dir.iterdir()
        if _PHASE_ZIP_RE.fullmatch(entry.name) is not None
    )
    payloads: list[dict] = []
    if zips:
        for zpath in zips:
            if zpath.is_symlink() or not zpath.is_file():
                raise ValueError(f"invalid phase-durations archive: {zpath}")
            try:
                with zipfile.ZipFile(zpath) as archive:
                    json_members = [name for name in archive.namelist() if name.endswith("durations.json")]
                    if len(json_members) != 1:
                        raise ValueError(f"expected single durations.json in {zpath.name}")
                    data = json.loads(archive.read(json_members[0]).decode("utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
                raise ValueError(f"malformed phase-durations archive: {zpath}") from exc
            payloads.append(data)
        return payloads

    json_paths: list[Path] = []
    for root, dirs, files in os.walk(source_dir, followlinks=False):
        root_path = Path(root)
        for name in sorted(dirs):
            if (root_path / name).is_symlink():
                raise ValueError(f"symlink not allowed in duration source directory: {root_path / name}")
        for name in sorted(files):
            path = root_path / name
            if name == "durations.json" or (name.startswith("durations-") and name.endswith(".json")):
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"invalid durations JSON file: {path}")
                json_paths.append(path)
    if not json_paths:
        raise ValueError(f"no phase-durations archives or durations.json files found in {source_dir}")
    for jpath in sorted(json_paths):
        try:
            payloads.append(json.loads(jpath.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"malformed durations JSON: {jpath}") from exc
    return payloads


def aggregate_duration_weights(
    source_dir: Path,
    *,
    expected_count: int | None = None,
) -> dict:
    """Aggregate complete per-shard phase durations into canonical per-file weights."""
    if expected_count is not None and (not _is_exact_int(expected_count) or expected_count < 1):
        raise ValueError("invalid expected_count")
    payloads = _load_duration_payloads_from_dir(source_dir)
    seen_shards: set[int] = set()
    seen_count: int | None = expected_count
    seen_revision: str | None = None
    seen_run_id: str | None = None
    seen_node_phases: set[tuple[str, str]] = set()
    totals: dict[str, float] = {}

    for data in payloads:
        if not isinstance(data, dict):
            raise ValueError("duration payload must be a JSON object")
        if not _is_exact_int(data.get("schema_version")) or data["schema_version"] != 1:
            raise ValueError("unsupported duration payload schema_version")
        if data.get("complete") is not True or data.get("errors") != []:
            raise ValueError("incomplete or errored duration payload cannot update weights")
        shard = data.get("shard")
        count = data.get("count")
        revision = data.get("revision")
        run_id = data.get("run_id")
        if not _is_exact_int(shard) or not _is_exact_int(count) or count < 1 or not (0 <= shard < count):
            raise ValueError("invalid shard or count in duration payload")
        if not isinstance(revision, str) or not revision:
            raise ValueError("invalid revision in duration payload")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("invalid run_id in duration payload")
        if seen_count is None:
            seen_count = count
        elif count != seen_count:
            raise ValueError("mismatched shard count across duration payloads")
        if seen_revision is None:
            seen_revision = revision
        elif revision != seen_revision:
            raise ValueError("mismatched revision across duration payloads")
        if seen_run_id is None:
            seen_run_id = run_id
        elif run_id != seen_run_id:
            raise ValueError("mismatched run_id across duration payloads")
        if shard in seen_shards:
            raise ValueError(f"duplicate shard in duration payloads: {shard}")
        seen_shards.add(shard)

        samples = data.get("samples")
        if not isinstance(samples, list):
            raise ValueError("duration payload samples must be a list")
        for sample in samples:
            if not isinstance(sample, dict):
                raise ValueError("malformed sample entry")
            nodeid = sample.get("nodeid")
            phase = sample.get("phase")
            duration = sample.get("duration")
            if not isinstance(nodeid, str) or not nodeid:
                raise ValueError("invalid sample nodeid")
            if phase not in {"setup", "call", "teardown"}:
                raise ValueError(f"invalid sample phase: {phase!r}")
            if not _is_nonneg_finite_number(duration):
                raise ValueError(f"invalid sample duration for {nodeid}")
            key = (nodeid, phase)
            if key in seen_node_phases:
                raise ValueError(f"duplicate (nodeid, phase) sample: {nodeid} {phase}")
            seen_node_phases.add(key)
            filename = nodeid.split("::", 1)[0]
            totals[filename] = totals.get(filename, 0.0) + float(duration)

    if seen_count is None or seen_shards != set(range(seen_count)):
        raise ValueError("missing or extra shard duration payloads")
    if not totals:
        raise ValueError("no duration samples aggregated")

    mean_seconds = round(sum(totals.values()) / len(totals), 3)
    return {
        "schema_version": 1,
        "source_run_id": seen_run_id,
        "source_revision": seen_revision,
        "default_seconds": mean_seconds,
        "files": {filename: round(totals[filename], 3) for filename in sorted(totals)},
    }


def update_duration_weights(
    source_dir: Path,
    output_path: Path = DEFAULT_WEIGHTS_PATH,
    *,
    expected_count: int | None = None,
) -> dict:
    payload = aggregate_duration_weights(source_dir, expected_count=expected_count)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return payload


def _is_clean_repo_relpath(path: str) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        return False
    if path.startswith("/") or path.endswith("/"):
        return False
    parts = path.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def _is_known_classified_path(path: str) -> bool:
    if path in _FORCE_ALL_EXACT_PATHS or path in _KNOWN_SAFE_ROOT_FILES:
        return True
    if path.startswith(_FORCE_ALL_PREFIXES):
        return True
    if path.startswith(_KNOWN_CLASSIFIED_DIR_PREFIXES):
        return True
    return path.startswith("plugins/")


def _matches_force_all(path: str) -> bool:
    return path in _FORCE_ALL_EXACT_PATHS or path.startswith(_FORCE_ALL_PREFIXES)


def _matches_historical_upgrade(path: str) -> bool:
    if path in _HISTORICAL_UPGRADE_EXACT_PATHS or path.startswith(_HISTORICAL_UPGRADE_PREFIXES):
        return True
    if path.startswith(("src/", "scripts/", "tests/")):
        basename = path.rsplit("/", 1)[-1].lower()
        if any(token in basename for token in ("upgrade", "plugin", "install")):
            return True
    return False


def _matches_benchmark(path: str) -> bool:
    if (
        path in HEAVY_LAYER_FILES["benchmark"]
        or path in _BENCHMARK_FIXTURE_TEST_PATHS
        or path.startswith(_BENCHMARK_PREFIXES)
    ):
        return True
    if path.startswith("src/application/"):
        return not path.startswith(_BENCHMARK_UNRELATED_APP_PREFIXES)
    lowered = path.lower()
    if path.startswith(("scripts/", "tests/")):
        if "benchmark" in lowered or "performance_baseline" in lowered:
            return True
    if path.startswith("tests/fixtures/") and "baseline" in lowered:
        return True
    return False


def parse_git_name_status_z(raw: bytes) -> list[str] | None:
    """Parse `git diff -z --name-status -M` output, keeping both sides of renames/copies.

    Returns None on empty, truncated, or unrecognized status records so callers
    fail closed to the complete regression suite.
    """
    if not raw:
        return None
    tokens = raw.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    if not tokens:
        return None

    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        try:
            status = tokens[idx].decode("utf-8")
        except UnicodeDecodeError:
            return None
        idx += 1
        if not status:
            return None
        code = status[0]
        if code in {"A", "M", "D", "T"} and len(status) == 1:
            if idx >= len(tokens):
                return None
            try:
                path = tokens[idx].decode("utf-8")
            except UnicodeDecodeError:
                return None
            idx += 1
            if not _is_clean_repo_relpath(path):
                return None
            paths.append(path)
        elif code in {"R", "C"} and status[1:].isdigit():
            if idx + 1 >= len(tokens):
                return None
            try:
                old_path = tokens[idx].decode("utf-8")
                new_path = tokens[idx + 1].decode("utf-8")
            except UnicodeDecodeError:
                return None
            idx += 2
            if not (_is_clean_repo_relpath(old_path) and _is_clean_repo_relpath(new_path)):
                return None
            paths.append(old_path)
            paths.append(new_path)
        else:
            return None
    return paths if paths else None


def resolve_pr_changed_paths(
    *,
    repo_root: Path,
    revision: str,
    base_ref: str | None = None,
    base_sha: str | None = None,
) -> list[str] | None:
    """Resolve PR changed paths offline against the fixed PR base_sha; fail closed if unavailable.

    Never falls back to a moving branch ref (such as ``origin/<base_ref>``): if the
    pinned ``base_sha`` is missing, malformed, or unreachable, callers fail closed to
    the complete regression suite.
    """
    _ = base_ref
    if not isinstance(revision, str) or not revision.strip():
        return None
    pinned_base = base_sha.strip() if isinstance(base_sha, str) else ""
    if not _GIT_SHA_RE.fullmatch(pinned_base):
        return None
    rev = revision.strip()
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "merge-base", pinned_base, rev],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        return None
    merge_base = proc.stdout.strip()
    if not _GIT_SHA_RE.fullmatch(merge_base):
        return None

    diff_proc = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "-z", "--name-status", "-M", merge_base, rev],
        capture_output=True,
        check=False,
        timeout=30,
    )
    if diff_proc.returncode != 0:
        return None
    return parse_git_name_status_z(diff_proc.stdout)


def select_regression_layers(
    *,
    event_name: str,
    release_tag: str = "",
    changed_paths: Iterable[str] | None = None,
) -> dict:
    """Determine which heavy layers must run and which may be skipped (fail-closed)."""
    if event_name != "pull_request" or (isinstance(release_tag, str) and release_tag.strip()):
        return {
            "run_layers": list(VALID_HEAVY_LAYERS),
            "skipped_layers": [],
            "reason": "non_pr_or_release",
        }
    if changed_paths is None:
        return {
            "run_layers": list(VALID_HEAVY_LAYERS),
            "skipped_layers": [],
            "reason": "diff_unavailable",
        }
    paths = list(changed_paths)
    if not paths:
        return {
            "run_layers": list(VALID_HEAVY_LAYERS),
            "skipped_layers": [],
            "reason": "empty_diff",
        }

    required = {layer: False for layer in VALID_HEAVY_LAYERS}
    reasons: set[str] = set()
    for path in paths:
        if not _is_clean_repo_relpath(path):
            return {
                "run_layers": list(VALID_HEAVY_LAYERS),
                "skipped_layers": [],
                "reason": "invalid_path",
            }
        if not _is_known_classified_path(path):
            return {
                "run_layers": list(VALID_HEAVY_LAYERS),
                "skipped_layers": [],
                "reason": "unknown_path",
            }
        if _matches_force_all(path):
            required["benchmark"] = True
            required["historical_upgrade"] = True
            reasons.add("shared_infra_change")
            continue
        if _matches_historical_upgrade(path):
            required["historical_upgrade"] = True
            reasons.add("historical_upgrade_trigger")
        if _matches_benchmark(path):
            required["benchmark"] = True
            reasons.add("benchmark_trigger")

    run_layers = [layer for layer in VALID_HEAVY_LAYERS if required[layer]]
    skipped_layers = [layer for layer in VALID_HEAVY_LAYERS if not required[layer]]
    reason = ",".join(sorted(reasons)) if reasons else "unrelated_pr"
    return {
        "run_layers": run_layers,
        "skipped_layers": skipped_layers,
        "reason": reason,
    }


def resolve_policy_for_ci(
    *,
    repo_root: Path,
    event_name: str,
    revision: str,
    release_tag: str = "",
    base_ref: str | None = None,
    base_sha: str | None = None,
) -> dict:
    if event_name != "pull_request" or (isinstance(release_tag, str) and release_tag.strip()):
        return select_regression_layers(
            event_name=event_name,
            release_tag=release_tag,
            changed_paths=None,
        )
    changed_paths = resolve_pr_changed_paths(
        repo_root=repo_root,
        revision=revision,
        base_ref=base_ref,
        base_sha=base_sha,
    )
    return select_regression_layers(
        event_name=event_name,
        release_tag=release_tag,
        changed_paths=changed_paths,
    )


def _find_manifest_candidates(artifact_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    for root, dirs, files in os.walk(artifact_dir, followlinks=False):
        root_path = Path(root)
        for name in sorted(dirs):
            path = root_path / name
            if path.is_symlink():
                raise ValueError(f"symlink not allowed in receipt directory: {path}")
            if name == "manifest.json":
                candidates.append(path)
        for name in sorted(files):
            path = root_path / name
            if name == "manifest.json":
                if path.is_symlink():
                    raise ValueError(f"symlink manifest.json not allowed: {path}")
                candidates.append(path)
    return candidates


def load_latest_manifests(
    directory: Path,
    *,
    count: int,
    run_id: str | None = None,
    max_attempt: int | None = None,
) -> list[dict]:
    if not directory.exists() or directory.is_symlink() or not directory.is_dir():
        raise ValueError("receipt directory does not exist")
    if not _is_exact_int(count) or count < 1:
        raise ValueError("invalid shard count")
    if run_id is not None:
        if not isinstance(run_id, str) or _POSITIVE_INT_STR_RE.fullmatch(run_id) is None:
            raise ValueError("invalid run_id")
    if max_attempt is not None:
        if not _is_exact_int(max_attempt) or max_attempt < 1:
            raise ValueError("invalid max_attempt")

    attempts_by_shard: dict[int, dict[int, tuple[str, Path]]] = {}
    seen_run_id: str | None = run_id

    for entry in sorted(directory.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError(f"unexpected entry in receipt directory: {entry.name}")
        match = _ARTIFACT_DIR_RE.fullmatch(entry.name)
        if match is None:
            raise ValueError(f"malformed shard artifact directory: {entry.name}")
        dir_run_id = match.group("run_id")
        attempt = int(match.group("attempt"))
        shard = int(match.group("shard"))
        if seen_run_id is None:
            seen_run_id = dir_run_id
        elif dir_run_id != seen_run_id:
            raise ValueError(f"unexpected or mixed run_id: {dir_run_id}")
        if max_attempt is not None and attempt > max_attempt:
            raise ValueError(f"shard attempt {attempt} exceeds max_attempt {max_attempt}")
        if not (0 <= shard < count):
            raise ValueError(f"shard index out of range: {shard}")
        candidates = _find_manifest_candidates(entry)
        if len(candidates) > 1:
            raise ValueError(f"duplicate manifest.json for shard {shard} attempt {attempt}")
        shard_attempts = attempts_by_shard.setdefault(shard, {})
        if attempt in shard_attempts:
            raise ValueError(f"duplicate shard {shard} attempt {attempt}")
        shard_attempts[attempt] = (dir_run_id, entry)

    if set(attempts_by_shard) != set(range(count)):
        raise ValueError("missing or extra shard manifests")

    selected: list[dict] = []
    for shard in range(count):
        latest_attempt = max(attempts_by_shard[shard])
        dir_run_id, latest_dir = attempts_by_shard[shard][latest_attempt]
        candidates = _find_manifest_candidates(latest_dir)
        if len(candidates) != 1:
            raise ValueError(
                f"missing or duplicate manifest.json in latest attempt {latest_attempt} for shard {shard}"
            )
        manifest_path = candidates[0]
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError(
                f"manifest.json is not a regular file for shard {shard} attempt {latest_attempt}"
            )
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"malformed manifest JSON for shard {shard} attempt {latest_attempt}"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(
                f"manifest must be a JSON object for shard {shard} attempt {latest_attempt}"
            )
        if not _is_exact_int(data.get("shard")) or data["shard"] != shard:
            raise ValueError(
                f"manifest shard mismatch for shard {shard} attempt {latest_attempt}"
            )
        if "run_id" in data:
            raw_run_id = data["run_id"]
            if not isinstance(raw_run_id, str) or raw_run_id != dir_run_id:
                raise ValueError(
                    f"manifest run_id mismatch for shard {shard} attempt {latest_attempt}"
                )
        if "run_attempt" in data:
            raw_attempt = data["run_attempt"]
            valid_int = _is_exact_int(raw_attempt) and raw_attempt == latest_attempt
            valid_str = isinstance(raw_attempt, str) and raw_attempt == str(latest_attempt)
            if not (valid_int or valid_str):
                raise ValueError(
                    f"manifest run_attempt mismatch for shard {shard} attempt {latest_attempt}"
                )
        selected.append(data)
    return selected


def verify(
    manifests: list[dict],
    *,
    count: int,
    revision: str,
    weights: Mapping[str, float] | Path | None = None,
    expected_skipped_layers: Iterable[str] = (),
) -> int:
    if not _is_exact_int(count) or count < 1 or len(manifests) != count:
        raise ValueError("missing or extra shard manifests")
    if not isinstance(revision, str) or not revision:
        raise ValueError("invalid revision")
    expected_skipped = list(_normalize_skip_layers(expected_skipped_layers))
    resolved_weights = resolve_duration_weights(weights)
    expected_weights_sha = weights_fingerprint(resolved_weights)

    for manifest in manifests:
        if not isinstance(manifest, dict):
            raise ValueError("malformed shard manifest")
        if (
            not _is_exact_int(manifest.get("shard"))
            or not _is_exact_int(manifest.get("count"))
            or not _is_exact_int(manifest.get("exitstatus"))
            or not isinstance(manifest.get("revision"), str)
            or manifest.get("algorithm_version") != ALGORITHM_VERSION
            or not isinstance(manifest.get("weights_sha256"), str)
            or not _is_str_list(manifest.get("skipped_layers"))
            or not _is_str_list(manifest.get("collected"))
            or not _is_str_list(manifest.get("target"))
            or not _is_str_list(manifest.get("skipped"))
            or not _is_str_list(manifest.get("selected"))
            or not _is_str_list(manifest.get("completed"))
            or not _is_str_list(manifest.get("errors"))
        ):
            raise ValueError("malformed shard manifest")
    if sorted(m["shard"] for m in manifests) != list(range(count)):
        raise ValueError("missing or duplicate shard indices")
    full = manifests[0]["collected"]
    if not full or full != sorted(set(full)):
        raise ValueError("empty, unsorted, or duplicate full collection")

    expected_skipped_nodes = sorted(n for n in full if file_in_layers(n, expected_skipped))
    expected_target = sorted(n for n in full if not file_in_layers(n, expected_skipped))
    if not expected_target:
        raise ValueError("empty target collection")
    assignment = assign_shards(expected_target, count, weights=resolved_weights)

    completed: list[str] = []
    for manifest in manifests:
        if manifest["revision"] != revision or manifest["count"] != count:
            raise ValueError("wrong revision or shard count")
        if manifest["weights_sha256"] != expected_weights_sha:
            raise ValueError("shard duration weights fingerprint mismatch")
        if manifest["skipped_layers"] != expected_skipped:
            raise ValueError("shard skipped_layers do not match authoritative policy")
        if manifest["exitstatus"] != 0 or manifest["errors"]:
            raise ValueError("failed or incomplete shard")
        if manifest["collected"] != full:
            raise ValueError("shards disagree on full collection")
        if manifest["skipped"] != expected_skipped_nodes:
            raise ValueError("shard skipped tests do not match authoritative heavy layers")
        if manifest["target"] != expected_target:
            raise ValueError("shard target collection does not match authoritative target set")
        expected_selected = sorted(
            n for n in expected_target if assignment[n.split("::", 1)[0]] == manifest["shard"]
        )
        if manifest["selected"] != expected_selected or sorted(manifest["completed"]) != expected_selected:
            raise ValueError("missing, duplicate, or unexpected test execution")
        completed.extend(manifest["completed"])
    if sorted(completed) != expected_target:
        raise ValueError("shard union differs from authoritative target collection")
    if sorted(completed + expected_skipped_nodes) != full:
        raise ValueError("target union plus authorized skipped tests differs from full collection")
    return len(expected_target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("--count", type=int)
    parser.add_argument("--revision")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--max-attempt", type=int, default=None)
    parser.add_argument("--weights", type=Path, default=None)
    parser.add_argument("--expect-skipped-layer", action="append", default=None)
    parser.add_argument("--resolve-policy", action="store_true")
    parser.add_argument("--select-layers", action="store_true")
    parser.add_argument("--event-name", default="")
    parser.add_argument("--release-tag", default="")
    parser.add_argument("--base-ref", default="")
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    parser.add_argument("--format", choices=("json", "layers"), default="json")
    parser.add_argument("--update-weights", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=DEFAULT_WEIGHTS_PATH)
    parser.add_argument("--expected-count", type=int, default=None)
    args = parser.parse_args()

    if args.update_weights is not None:
        payload = update_duration_weights(
            args.update_weights,
            args.output,
            expected_count=args.expected_count,
        )
        print(
            f"Updated {args.output} from run {payload['source_run_id']} "
            f"({len(payload['files'])} files, default={payload['default_seconds']}s)"
        )
        return

    if args.select_layers:
        if not args.revision:
            parser.error("--select-layers requires --revision")
        policy = resolve_policy_for_ci(
            repo_root=args.repo_root,
            event_name=args.event_name,
            revision=args.revision,
            release_tag=args.release_tag,
            base_ref=args.base_ref,
            base_sha=args.base_sha,
        )
        if args.format == "layers":
            for layer in policy["skipped_layers"]:
                print(layer)
        else:
            print(json.dumps(policy, ensure_ascii=False, sort_keys=True))
        return

    if args.directory is None or args.count is None or not args.revision:
        parser.error("verification requires directory, --count, and --revision")
    if args.resolve_policy and args.expect_skipped_layer:
        parser.error("--resolve-policy and --expect-skipped-layer are mutually exclusive")

    if args.resolve_policy:
        policy = resolve_policy_for_ci(
            repo_root=args.repo_root,
            event_name=args.event_name,
            revision=args.revision,
            release_tag=args.release_tag,
            base_ref=args.base_ref,
            base_sha=args.base_sha,
        )
        expected_skipped = policy["skipped_layers"]
        policy_reason = policy["reason"]
    else:
        expected_skipped = list(args.expect_skipped_layer or ())
        policy_reason = "explicit"

    manifests = load_latest_manifests(
        args.directory,
        count=args.count,
        run_id=args.run_id,
        max_attempt=args.max_attempt,
    )
    total = verify(
        manifests,
        count=args.count,
        revision=args.revision,
        weights=args.weights,
        expected_skipped_layers=expected_skipped,
    )
    if expected_skipped:
        skipped_count = len(manifests[0]["skipped"])
        print(
            f"Verified {total} target tests executed exactly once across {args.count} shards "
            f"(authorized skipped_layers={','.join(expected_skipped)}, skipped_tests={skipped_count}, "
            f"reason={policy_reason})"
        )
    else:
        print(f"Verified {total} collected tests executed exactly once across {args.count} shards")


if __name__ == "__main__":
    main()
