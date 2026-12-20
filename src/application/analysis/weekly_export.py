"""Trusted single-account weekly report exporter & fact table builder."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import hmac
import math
from pathlib import Path
import re
from typing import Any
import unicodedata

from domain.domain.engine.candidate_engine import (
    CANDIDATE_REJECT_REASONS,
    CANDIDATE_STAGE_ORDER,
    REJECT_CONTRACT_INELIGIBLE,
    REJECT_EVIDENCE_UNAVAILABLE,
    REJECT_RISK_EARNINGS_EVENT,
    REJECT_RISK_EARNINGS_UNAVAILABLE,
)
from domain.domain.symbol_identity import resolve_symbol_identity
from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_BOUNDARY_PATH_SET,
    ALLOWED_CONFIG_SOURCES,
    ALLOWED_MARKETS,
    ALLOWED_STRATEGY_MODES,
    AnalysisExportError,
    EXPORT_BUNDLE_SCHEMA_VERSION,
    EXPORTER_RULE_VERSION,
    FACT_TABLE_SCHEMA_VERSION,
    GAP_CODES,
    MARKET_CURRENCY,
    SNAPSHOT_SCHEMA_VERSION,
    canonical_json_bytes,
    canonical_json_sha256,
    decimal_precision,
    finite_decimal,
    finite_number,
    format_utc_iso,
    is_sha256_hex,
    is_valid_account_label,
    is_valid_flat_run_id,
    load_strict_json_bytes,
    parse_utc_timestamp,
    read_regular_file_bytes_nofollow,
    sha256_bytes,
)
from src.application.candidate_scanning import calculation_rejection
from src.application.reports.config_review import CONFIG_REVIEW_SCHEMA_VERSION
from src.application.reports.store import (
    RUN_MANIFEST_NAME,
    RUN_SCHEMA_VERSION,
    reports_root,
)
from src.application.reports.strike_metrics import (
    DIRECTIONS,
    EVIDENCE_SCHEMA,
    RULES,
    review_window,
    summarize_rejections,
)


MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
# Production config_review candidate_evidence.json projections routinely exceed 64 MiB
# (~115-132 MiB); keep run.json and report.json at 64 MiB while giving evidence a 256 MiB ceiling.
MAX_EVIDENCE_ARTIFACT_BYTES = 256 * 1024 * 1024

# Hard byte budget for the serialized outbound_package so that after live_runtime.py adds its
# om.analysis.request.v1 envelope & guidance (~1 KiB), /input/request.json stays safely <= 96 KiB
# (well below ProductionModeBAdapter.max_input_bytes = 128 KiB).
MAX_ADAPTER_INPUT_TARGET_BYTES = 96 * 1024
DEFAULT_MAX_OUTBOUND_BYTES = 88 * 1024
DEFAULT_MAX_REPRESENTATIVE_SAMPLES_PER_SCOPE = 3

_SAMPLE_KIND_PRIORITY: dict[str, int] = {
    "directional_strike_only": 0,
    "directional_mixed": 1,
    "hard_strike": 2,
    "accepted": 3,
    "other_reject": 4,
}


@dataclass(frozen=True)
class _CompactionLevel:
    level: int
    max_samples_per_scope: int
    snapshots_mode: str
    include_sample_policy: bool
    include_scope_rates: bool
    facts_mode: str = "full"
    scope_detail_mode: str = "full"


_COMPACTION_LADDER: tuple[_CompactionLevel, ...] = (
    _CompactionLevel(
        level=0,
        max_samples_per_scope=DEFAULT_MAX_REPRESENTATIVE_SAMPLES_PER_SCOPE,
        snapshots_mode="full",
        include_sample_policy=True,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=1,
        max_samples_per_scope=DEFAULT_MAX_REPRESENTATIVE_SAMPLES_PER_SCOPE,
        snapshots_mode="timeline_rollup",
        include_sample_policy=True,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=2,
        max_samples_per_scope=2,
        snapshots_mode="timeline_rollup",
        include_sample_policy=True,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=3,
        max_samples_per_scope=1,
        snapshots_mode="timeline_rollup",
        include_sample_policy=True,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=4,
        max_samples_per_scope=1,
        snapshots_mode="timeline_rollup",
        include_sample_policy=False,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=5,
        max_samples_per_scope=0,
        snapshots_mode="timeline_rollup",
        include_sample_policy=False,
        include_scope_rates=True,
    ),
    _CompactionLevel(
        level=6,
        max_samples_per_scope=0,
        snapshots_mode="summary_only",
        include_sample_policy=False,
        include_scope_rates=False,
    ),
    _CompactionLevel(
        level=7,
        max_samples_per_scope=0,
        snapshots_mode="summary_only",
        include_sample_policy=False,
        include_scope_rates=False,
        facts_mode="full",
        scope_detail_mode="compact",
    ),
    _CompactionLevel(
        level=8,
        max_samples_per_scope=0,
        snapshots_mode="summary_only",
        include_sample_policy=False,
        include_scope_rates=False,
        facts_mode="compact",
        scope_detail_mode="compact",
    ),
)

_POLICY_KEYS: tuple[str, ...] = (
    "policy_min_strike",
    "policy_max_strike",
    "policy_call_min_strike",
    "policy_call_max_strike",
    "policy_put_min_strike",
    "policy_put_max_strike",
)
_DIRECTION_KEYS: tuple[str, ...] = tuple(DIRECTIONS.keys())
_DIRECTION_EXPECTED_MODE: dict[str, str] = {
    "put_strike_below_min": "put",
    "put_strike_above_max": "put",
    "call_strike_below_min": "call",
    "call_strike_above_max": "call",
}
KNOWN_REJECT_REASONS: frozenset[str] = frozenset(CANDIDATE_REJECT_REASONS)
KNOWN_STAGE_CODES: frozenset[str] = frozenset(CANDIDATE_STAGE_ORDER)
ALLOWED_PROJECTED_REASONS: frozenset[str] = frozenset(_DIRECTION_KEYS) | frozenset({"hard_strike", "other"})

# Formal stage0 calculation errors emitted by domain/domain/engine/candidate_engine.py,
# paired with their exact non-numeric descriptive thresholds and the reachable opening_contract_status
# contexts in which calculate_opening_candidate_metrics raises them.
# Actual exported reason codes are derived via src.application.candidate_scanning.calculation_rejection
# so weekly_export stays aligned with the scan adapter's classification contract.
_STAGE0_CALCULATION_NON_NUMERIC_THRESHOLD_SPECS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("candidate_input_invalid", "object", ("",)),
    (REJECT_CONTRACT_INELIGIBLE, "ready", ("ineligible", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, "ready", ("data_unavailable", "market_closed", "", "ready", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, "verified latest trading date", ("ready", "ineligible_no_bid")),
    ("opening_underlier_not_ready", "ready", ("ready", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, "present UTC receipt", ("ready", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, ">= 0", ("ready", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, "present timezone-aware source time", ("ready", "ineligible_no_bid")),
    (REJECT_EVIDENCE_UNAVAILABLE, "put", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "call", ("ready",)),
    ("option_type_mismatch", "put", ("ready",)),
    ("option_type_mismatch", "call", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "STANDARD", ("ready",)),
    ("option_non_standard", "STANDARD", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "non-empty", ("ready",)),
    ("bid_missing_or_invalid", "> 0", ("ready",)),
    ("option_ask_below_bid", "ask >= bid", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "positive integer", ("ready",)),
    ("dte_not_integer", "positive integer", ("ready",)),
    ("option_multiplier_conflict", "all equal", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "expiry bound to both dates", ("ready",)),
    (REJECT_EVIDENCE_UNAVAILABLE, "executable_quote_bounds", ("ready",)),
    ("term_matched_rv_unavailable", "ok", ("ready",)),
    ("option_fee_estimate_unavailable", "supported versioned fee schedule", ("ready",)),
)

# Formal policy-stage (stage3_risk_filter) non-numeric descriptive thresholds emitted by candidate_engine.py.
_POLICY_STAGE_NON_NUMERIC_THRESHOLDS: dict[str, frozenset[str]] = {
    REJECT_RISK_EARNINGS_EVENT: frozenset({"no pending event within six calendar days of expiration"}),
    REJECT_RISK_EARNINGS_UNAVAILABLE: frozenset({"ready"}),
}


def _build_known_non_numeric_thresholds() -> dict[str, frozenset[str]]:
    by_reason: dict[str, set[str]] = {
        reason: set(values) for reason, values in _POLICY_STAGE_NON_NUMERIC_THRESHOLDS.items()
    }
    for specific_reason, threshold_text, status_contexts in _STAGE0_CALCULATION_NON_NUMERIC_THRESHOLD_SPECS:
        for status_ctx in status_contexts:
            if status_ctx == "ineligible_no_bid":
                normalized_input: dict[str, Any] = {
                    "opening_contract_status": "ineligible",
                    "opening_contract_reason_codes": ["option_no_current_bid"],
                }
            else:
                normalized_input = {"opening_contract_status": status_ctx}
            classified = calculation_rejection(
                normalized_input,
                {"rule": specific_reason, "threshold": threshold_text},
            )
            by_reason.setdefault(str(classified["reason"]), set()).add(threshold_text)
    return {reason: frozenset(values) for reason, values in by_reason.items()}


_KNOWN_NON_NUMERIC_THRESHOLDS: dict[str, frozenset[str]] = _build_known_non_numeric_thresholds()


def _project_reject_threshold(reason: str, threshold: Any) -> int | float | None:
    """Validate an own-account reject threshold and project known formal non-numeric thresholds to null."""
    if threshold is None:
        return None
    if finite_number(threshold) is not None:
        return threshold
    if reason in DIRECTIONS:
        raise AnalysisExportError(
            "EVIDENCE_THRESHOLD_MISSING",
            f"directional reject {reason} requires finite threshold",
        )
    if reason == "hard_strike":
        raise AnalysisExportError(
            "EVIDENCE_REJECT_INVALID",
            "hard_strike reject threshold must be finite number or null",
        )
    if isinstance(threshold, str):
        if threshold in _KNOWN_NON_NUMERIC_THRESHOLDS.get(reason, frozenset()):
            return None
        raise AnalysisExportError(
            "EVIDENCE_REJECT_INVALID",
            f"reject threshold for {reason} must be finite number or null",
        )
    if (
        reason == REJECT_EVIDENCE_UNAVAILABLE
        and isinstance(threshold, list)
        and len(threshold) == 2
        and all(finite_number(item) is not None for item in threshold)
    ):
        return None
    raise AnalysisExportError(
        "EVIDENCE_REJECT_INVALID",
        f"reject threshold for {reason} must be finite number or null",
    )


_SNAPSHOT_ERROR_PATH_RE = re.compile(
    r"^output_runs/([^/]+)/accounts/([a-z0-9][a-z0-9_-]{0,63})/state/(.+)$"
)
_EXPECTED_SNAPSHOT_TAIL = "opening_candidate_snapshot.json"


@dataclass(frozen=True)
class WeeklyExportScope:
    """Normalized account/market/symbol export scope for a single weekly export."""

    market: str
    account_alias: str
    real_account: str
    authorized_symbols: tuple[str, ...]
    known_other_accounts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class WeeklyAnalysisExport:
    """Result of weekly export: model-visible snapshot/facts separated from local audit metadata."""

    outbound_package: dict[str, Any]
    snapshot: dict[str, Any]
    facts: list[dict[str, Any]]
    snapshot_sha256: str
    trusted_versions: dict[str, Any]
    trusted_versions_sha256: str
    scope: WeeklyExportScope


def _is_clean_relative_snapshot_path(raw_path: Any) -> tuple[str, str, str] | None:
    """Strictly parse `output_runs/<run>/accounts/<acct>/state/<tail>` with zero ambiguity."""
    if not isinstance(raw_path, str) or not raw_path:
        return None
    if "\\" in raw_path or not raw_path.isascii():
        return None
    if unicodedata.normalize("NFC", raw_path) != raw_path or unicodedata.normalize("NFKC", raw_path) != raw_path:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        return None
    segments = raw_path.split("/")
    if any(not seg or seg in {".", ".."} for seg in segments):
        return None
    match = _SNAPSHOT_ERROR_PATH_RE.fullmatch(raw_path)
    if not match:
        return None
    run_segment, account_segment, tail_segment = match.groups()
    if not is_valid_flat_run_id(run_segment):
        return None
    if not is_valid_account_label(account_segment):
        return None
    if "/" in tail_segment or tail_segment in {".", ".."}:
        return None
    return run_segment, account_segment, tail_segment


def _resolve_verified_run_dir(runtime_root: str | Path, source_run_id: str) -> tuple[Path, Path]:
    if not is_valid_flat_run_id(source_run_id):
        raise AnalysisExportError("INVALID_SOURCE_RUN_ID", "source_run_id must be a flat run identifier")
    runtime_resolved = Path(runtime_root).expanduser().resolve()
    if not runtime_resolved.is_dir():
        raise AnalysisExportError("SOURCE_RUN_NOT_FOUND", "runtime_root directory does not exist")

    reports_dir = reports_root(runtime_resolved)
    if reports_dir.is_symlink():
        raise AnalysisExportError("SYMLINK_REJECTED", "formal reports directory must not be a symlink")
    if not reports_dir.is_dir():
        raise AnalysisExportError("SOURCE_RUN_NOT_FOUND", "formal reports directory does not exist")
    reports_resolved = reports_dir.resolve()
    if reports_resolved.parent != runtime_resolved or reports_resolved != runtime_resolved / "reports":
        raise AnalysisExportError("SOURCE_RUN_OUT_OF_BOUNDS", "formal reports directory escapes runtime_root")

    formal_dir = reports_resolved / "config_review"
    if formal_dir.is_symlink():
        raise AnalysisExportError("SYMLINK_REJECTED", "formal config_review directory must not be a symlink")
    if not formal_dir.is_dir():
        raise AnalysisExportError("SOURCE_RUN_NOT_FOUND", "formal config_review reports directory does not exist")
    formal_resolved = formal_dir.resolve()
    if formal_resolved.parent != reports_resolved or formal_resolved != reports_resolved / "config_review":
        raise AnalysisExportError("SOURCE_RUN_OUT_OF_BOUNDS", "formal config_review directory escapes reports root")

    run_dir = formal_resolved / source_run_id
    if run_dir.is_symlink():
        raise AnalysisExportError("SYMLINK_REJECTED", "source report run directory must not be a symlink")
    if not run_dir.is_dir():
        raise AnalysisExportError("SOURCE_RUN_NOT_FOUND", "source report run directory does not exist")
    run_resolved = run_dir.resolve()
    if run_resolved.parent != formal_resolved or run_resolved != formal_resolved / source_run_id:
        raise AnalysisExportError("SOURCE_RUN_OUT_OF_BOUNDS", "source run directory escapes reports/config_review")
    return formal_resolved, run_resolved


def _load_and_verify_source_run(
    *,
    run_dir: Path,
    source_run_id: str,
    require_delivered: bool,
) -> tuple[dict[str, Any], dict[str, Any], str, dict[str, Any], str]:
    manifest_path = run_dir / RUN_MANIFEST_NAME
    manifest_bytes = read_regular_file_bytes_nofollow(
        manifest_path,
        label="run.json",
        max_bytes=MAX_ARTIFACT_BYTES,
    )
    run_manifest = load_strict_json_bytes(manifest_bytes, label="run.json")
    if not isinstance(run_manifest, dict):
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json must be a JSON object")
    if run_manifest.get("schema_version") != RUN_SCHEMA_VERSION:
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json schema_version must be report_run.v1")
    if run_manifest.get("report_id") != "config_review":
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json report_id must be config_review")
    if run_manifest.get("run_id") != source_run_id:
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json run_id mismatch")
    if run_manifest.get("status") != "succeeded":
        raise AnalysisExportError("RUN_NOT_SUCCEEDED", "source report run status must be succeeded")

    started_dt = parse_utc_timestamp(run_manifest.get("started_at_utc"), field_name="run.started_at_utc")
    finished_dt = parse_utc_timestamp(run_manifest.get("finished_at_utc"), field_name="run.finished_at_utc")
    if finished_dt < started_dt:
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json finished_at_utc precedes started_at_utc")

    delivery = run_manifest.get("delivery")
    if delivery is not None:
        if not isinstance(delivery, dict):
            raise AnalysisExportError("RUN_DELIVERY_INVALID", "run.json delivery must be an object or null")
        declares_delivered = delivery.get("status") == "delivered" or delivery.get("delivered") is True
        if declares_delivered:
            message_id = delivery.get("message_id")
            if delivery.get("status") != "delivered" or not isinstance(message_id, str) or not message_id.strip():
                raise AnalysisExportError(
                    "RUN_DELIVERY_UNVERIFIED",
                    "delivered run.json must have delivery.status=delivered and non-empty message_id",
                )
    if require_delivered:
        if not isinstance(delivery, dict) or delivery.get("status") != "delivered":
            raise AnalysisExportError("RUN_NOT_DELIVERED", "source report run is not delivered")
        message_id = delivery.get("message_id")
        if not isinstance(message_id, str) or not message_id.strip():
            raise AnalysisExportError("RUN_DELIVERY_UNVERIFIED", "delivered source run lacks non-empty message_id")

    raw_artifacts = run_manifest.get("artifacts")
    if not isinstance(raw_artifacts, list):
        raise AnalysisExportError("RUN_MANIFEST_INVALID", "run.json artifacts must be a list")

    by_name: dict[str, dict[str, Any]] = {}
    for index, record in enumerate(raw_artifacts):
        if not isinstance(record, dict):
            raise AnalysisExportError("RUN_MANIFEST_INVALID", f"run.json artifacts[{index}] must be an object")
        name = record.get("name")
        if not isinstance(name, str) or not name or Path(name).name != name or name in {".", ".."} or "/" in name or "\\" in name:
            raise AnalysisExportError("RUN_MANIFEST_INVALID", f"run.json artifacts[{index}].name is invalid")
        if name in by_name:
            raise AnalysisExportError("RUN_ARTIFACT_DUPLICATE", f"duplicate artifact name in run.json: {name}")
        by_name[name] = record

    loaded: dict[str, tuple[dict[str, Any], str]] = {}
    for required_name, max_bytes in (
        ("report.json", MAX_ARTIFACT_BYTES),
        ("candidate_evidence.json", MAX_EVIDENCE_ARTIFACT_BYTES),
    ):
        record = by_name.get(required_name)
        if record is None:
            raise AnalysisExportError("RUN_ARTIFACT_MISSING", f"run.json is missing required artifact {required_name}")
        rel_path = record.get("path", required_name)
        if rel_path != required_name:
            raise AnalysisExportError("RUN_ARTIFACT_INVALID_PATH", f"artifact {required_name} path must equal its flat name")
        expected_bytes = record.get("bytes")
        expected_sha = record.get("sha256")
        if type(expected_bytes) is not int or expected_bytes <= 0:
            raise AnalysisExportError("RUN_ARTIFACT_INVALID_RECORD", f"artifact {required_name} bytes must be a positive int")
        if not is_sha256_hex(expected_sha):
            raise AnalysisExportError("RUN_ARTIFACT_INVALID_RECORD", f"artifact {required_name} sha256 is invalid")
        file_path = run_dir / required_name
        if file_path.is_symlink():
            raise AnalysisExportError("SYMLINK_REJECTED", f"artifact {required_name} must not be a symlink")
        if file_path.resolve().parent != run_dir:
            raise AnalysisExportError("RUN_ARTIFACT_OUT_OF_BOUNDS", f"artifact {required_name} escapes run directory")
        raw_bytes = read_regular_file_bytes_nofollow(
            file_path,
            label=required_name,
            max_bytes=max_bytes,
        )
        if len(raw_bytes) != expected_bytes:
            raise AnalysisExportError("RUN_ARTIFACT_SIZE_MISMATCH", f"artifact {required_name} byte size mismatch")
        actual_sha = sha256_bytes(raw_bytes)
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise AnalysisExportError("RUN_ARTIFACT_SHA_MISMATCH", f"artifact {required_name} sha256 mismatch")
        parsed = load_strict_json_bytes(raw_bytes, label=required_name)
        if not isinstance(parsed, dict):
            raise AnalysisExportError("RUN_ARTIFACT_INVALID", f"artifact {required_name} must be a JSON object")
        loaded[required_name] = (parsed, actual_sha)

    report_payload, report_sha = loaded["report.json"]
    evidence_payload, evidence_sha = loaded["candidate_evidence.json"]
    return run_manifest, report_payload, report_sha, evidence_payload, evidence_sha


def _within_second_truncation_ceiling(ts: datetime, *, ceiling: datetime) -> bool:
    """Return True if ``ts <= ceiling`` or ``ts`` falls within the same UTC second as a second-truncated ``ceiling``.

    ``config_review._iso`` truncates ``generated_at_utc`` to whole seconds while ``strike_metrics._iso``
    preserves microseconds, so real reports routinely have ``ceiling.microsecond == 0`` and
    ``0 < (ts - ceiling) < 1s`` within the exact same UTC second.
    """
    if ts <= ceiling:
        return True
    return ceiling.microsecond == 0 and ts.replace(microsecond=0) == ceiling


def _validate_period_block(
    period: Any,
    *,
    generated_at_dt: datetime,
    label: str,
) -> tuple[dict[str, Any], datetime, datetime]:
    if not isinstance(period, dict):
        raise AnalysisExportError("PERIOD_INVALID", f"{label} must be an object")
    if period.get("timezone") != "Asia/Shanghai":
        raise AnalysisExportError("PERIOD_INVALID", f"{label}.timezone must be Asia/Shanghai")
    start_dt = parse_utc_timestamp(period.get("start_utc"), field_name=f"{label}.start_utc")
    end_dt = parse_utc_timestamp(period.get("end_utc"), field_name=f"{label}.end_utc")
    if not (start_dt < end_dt and _within_second_truncation_ceiling(end_dt, ceiling=generated_at_dt)):
        raise AnalysisExportError("PERIOD_BOUNDS_INVALID", f"{label} violates start < end <= generated_at")
    effective_gen_dt = max(generated_at_dt, end_dt)
    expected_from_gen = review_window(effective_gen_dt)
    expected_from_end = review_window(end_dt)
    if format_utc_iso(start_dt) != expected_from_gen["start_utc"] or format_utc_iso(start_dt) != expected_from_end["start_utc"]:
        raise AnalysisExportError("PERIOD_WINDOW_MISMATCH", f"{label}.start_utc does not match Shanghai review window")
    if format_utc_iso(end_dt) != expected_from_end["end_utc"]:
        raise AnalysisExportError("PERIOD_WINDOW_MISMATCH", f"{label}.end_utc mismatch")
    if "as_of_utc" in period:
        as_of_dt = parse_utc_timestamp(period.get("as_of_utc"), field_name=f"{label}.as_of_utc")
        if as_of_dt != end_dt:
            raise AnalysisExportError("PERIOD_METADATA_MISMATCH", f"{label}.as_of_utc must equal end_utc")
    if "complete_week" in period:
        if type(period["complete_week"]) is not bool or period["complete_week"] != expected_from_end["complete_week"]:
            raise AnalysisExportError("PERIOD_METADATA_MISMATCH", f"{label}.complete_week mismatch")
    if "window_kind" in period:
        if period["window_kind"] != expected_from_end["window_kind"]:
            raise AnalysisExportError("PERIOD_METADATA_MISMATCH", f"{label}.window_kind mismatch")
    normalized = {
        "timezone": "Asia/Shanghai",
        "start_utc": expected_from_end["start_utc"],
        "end_utc": expected_from_end["end_utc"],
        "as_of_utc": expected_from_end["end_utc"],
        "complete_week": expected_from_end["complete_week"],
        "window_kind": expected_from_end["window_kind"],
    }
    return normalized, start_dt, end_dt


def _validate_report_payload(
    report: dict[str, Any],
    *,
    requested_market: str,
) -> tuple[datetime, str, dict[str, Any], datetime, datetime, dict[str, dict[str, Any]]]:
    if report.get("schema_version") != CONFIG_REVIEW_SCHEMA_VERSION:
        raise AnalysisExportError("REPORT_SCHEMA_UNSUPPORTED", "report.json schema_version must be config_review.v2")
    generated_at_dt = parse_utc_timestamp(report.get("generated_at_utc"), field_name="report.generated_at_utc")
    config_source = report.get("config_source")
    if config_source not in ALLOWED_CONFIG_SOURCES:
        raise AnalysisExportError("REPORT_CONFIG_SOURCE_INVALID", "report.json config_source must be runtime or local_user")

    report_rules = report.get("rules")
    if not isinstance(report_rules, dict) or report_rules != dict(RULES):
        raise AnalysisExportError("REPORT_RULES_MISMATCH", "report.json rules must match locked review rules")

    period, start_dt, end_dt = _validate_period_block(
        report.get("period"),
        generated_at_dt=generated_at_dt,
        label="report.period",
    )

    markets = report.get("markets")
    if not isinstance(markets, list):
        raise AnalysisExportError("REPORT_MARKETS_INVALID", "report.json markets must be a list")

    seen_markets: set[str] = set()
    target_market_entry: dict[str, Any] | None = None
    for index, entry in enumerate(markets):
        if not isinstance(entry, dict):
            raise AnalysisExportError("REPORT_MARKETS_INVALID", f"report.markets[{index}] must be an object")
        mkt = entry.get("market")
        if mkt not in ALLOWED_MARKETS:
            raise AnalysisExportError("REPORT_MARKETS_INVALID", f"report.markets[{index}].market is unsupported")
        if mkt in seen_markets:
            raise AnalysisExportError("REPORT_MARKETS_CONFLICT", f"duplicate market {mkt} in report.json")
        seen_markets.add(mkt)
        if mkt == requested_market:
            target_market_entry = entry

    if target_market_entry is None:
        raise AnalysisExportError("REPORT_MARKET_MISSING", f"report.json does not contain market {requested_market}")

    raw_symbols = target_market_entry.get("symbols")
    if not isinstance(raw_symbols, list):
        raise AnalysisExportError("REPORT_SYMBOLS_INVALID", f"report.json {requested_market} symbols must be a list")

    symbols_by_canonical: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(raw_symbols):
        if not isinstance(row, dict):
            raise AnalysisExportError("REPORT_SYMBOLS_INVALID", f"report symbol row[{index}] must be an object")
        row_market = row.get("market")
        if row_market is not None and row_market != requested_market:
            raise AnalysisExportError("REPORT_SYMBOL_MARKET_MISMATCH", f"symbol row[{index}] market mismatch")
        has_canonical = "canonical_symbol" in row
        has_symbol = "symbol" in row
        if not has_canonical and not has_symbol:
            raise AnalysisExportError("REPORT_SYMBOLS_INVALID", f"symbol row[{index}] missing canonical_symbol")

        canonical_identity = None
        if has_canonical:
            raw_canon = row["canonical_symbol"]
            if not isinstance(raw_canon, str) or not raw_canon.strip():
                raise AnalysisExportError("REPORT_SYMBOLS_INVALID", f"symbol row[{index}].canonical_symbol is invalid")
            canonical_identity = resolve_symbol_identity(raw_canon)
            if (
                canonical_identity is None
                or canonical_identity.market != requested_market
                or canonical_identity.canonical != raw_canon
            ):
                raise AnalysisExportError(
                    "REPORT_SYMBOL_INVALID",
                    f"symbol row[{index}].canonical_symbol is not canonical for {requested_market}",
                )

        symbol_identity = None
        if has_symbol:
            raw_sym = row["symbol"]
            if not isinstance(raw_sym, str) or not raw_sym.strip():
                raise AnalysisExportError("REPORT_SYMBOLS_INVALID", f"symbol row[{index}].symbol is invalid")
            symbol_identity = resolve_symbol_identity(raw_sym)
            if symbol_identity is None or symbol_identity.market != requested_market:
                raise AnalysisExportError(
                    "REPORT_SYMBOL_INVALID",
                    f"symbol row[{index}].symbol is invalid for {requested_market}",
                )

        if canonical_identity is not None and symbol_identity is not None:
            if symbol_identity.canonical != canonical_identity.canonical:
                raise AnalysisExportError(
                    "REPORT_SYMBOL_CONFLICT",
                    f"symbol row[{index}] symbol and canonical_symbol disagree",
                )

        identity = canonical_identity or symbol_identity
        assert identity is not None
        if identity.canonical in symbols_by_canonical:
            raise AnalysisExportError("REPORT_SYMBOL_DUPLICATE", f"duplicate symbol {identity.canonical} in report.json")
        symbols_by_canonical[identity.canonical] = row

    return generated_at_dt, config_source, period, start_dt, end_dt, symbols_by_canonical


def _validate_evidence_payload(
    evidence: dict[str, Any],
    *,
    generated_at_dt: datetime,
    expected_period: dict[str, Any],
    start_dt: datetime,
    end_dt: datetime,
) -> tuple[str, list[dict[str, Any]], dict[tuple[str, str, str], list[Any]], list[Any]]:
    """Strict equivalent of `strike_metrics._validate_evidence` using source `generated_at_utc`."""
    if evidence.get("schema_version") != EVIDENCE_SCHEMA:
        raise AnalysisExportError("EVIDENCE_SCHEMA_UNSUPPORTED", "unsupported candidate_evidence schema_version")
    period, ev_start, ev_end = _validate_period_block(
        evidence.get("period"),
        generated_at_dt=generated_at_dt,
        label="candidate_evidence.period",
    )
    if period != expected_period or ev_start != start_dt or ev_end != end_dt:
        raise AnalysisExportError("EVIDENCE_PERIOD_MISMATCH", "candidate_evidence.period disagrees with report.period")

    exported_dt = parse_utc_timestamp(
        evidence.get("exported_at_utc"),
        field_name="candidate_evidence.exported_at_utc",
    )
    if not (end_dt <= exported_dt and _within_second_truncation_ceiling(exported_dt, ceiling=generated_at_dt)):
        raise AnalysisExportError(
            "EVIDENCE_EXPORT_TIME_INVALID",
            "candidate_evidence.exported_at_utc violates end <= exported_at <= generated_at",
        )

    raw_snapshots = evidence.get("snapshots")
    raw_errors = evidence.get("errors")
    if not isinstance(raw_snapshots, list) or not isinstance(raw_errors, list):
        raise AnalysisExportError("EVIDENCE_COLLECTIONS_INVALID", "candidate_evidence snapshots and errors must be lists")

    deduped_snapshots: dict[tuple[str, str, str], dict[str, Any]] = {}
    raw_snapshots_for_dedup: dict[tuple[str, str, str], dict[str, Any]] = {}
    observed_source_paths: dict[tuple[str, str, str], list[Any]] = {}
    for s_idx, snapshot in enumerate(raw_snapshots):
        if not isinstance(snapshot, dict) or snapshot.get("scan_mode") != "standard":
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INVALID", f"snapshot[{s_idx}] must be a standard snapshot")
        market = snapshot.get("market")
        if market not in ALLOWED_MARKETS:
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INVALID", f"snapshot[{s_idx}] market is unsupported")
        sealed_dt = parse_utc_timestamp(
            snapshot.get("sealed_at_utc"),
            field_name=f"snapshot[{s_idx}].sealed_at_utc",
        )
        if not (start_dt <= sealed_dt < end_dt):
            raise AnalysisExportError(
                "EVIDENCE_SNAPSHOT_OUT_OF_WINDOW",
                f"snapshot[{s_idx}].sealed_at_utc must satisfy start <= sealed_at < end",
            )
        run_id = snapshot.get("run_id")
        account = snapshot.get("account")
        content_sha256 = snapshot.get("content_sha256")
        if not isinstance(run_id, str) or not run_id.strip():
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INVALID", f"snapshot[{s_idx}].run_id is missing")
        if not is_valid_account_label(account):
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INVALID", f"snapshot[{s_idx}].account is invalid")
        if not isinstance(content_sha256, str) or not content_sha256.strip():
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INVALID", f"snapshot[{s_idx}].content_sha256 is missing")

        reason_version = snapshot.get("strike_boundary_reason_codes_version")
        if reason_version is not None and (type(reason_version) is not int or reason_version != 1):
            raise AnalysisExportError("EVIDENCE_REASON_VERSION_UNSUPPORTED", f"snapshot[{s_idx}] unsupported reason codes version")

        universe = snapshot.get("universe")
        scope_keys = snapshot.get("scope_keys")
        if (
            not isinstance(universe, dict)
            or universe.get("status") not in {"complete", "partial"}
            or not isinstance(universe.get("affected_scopes"), list)
            or not isinstance(scope_keys, list)
        ):
            raise AnalysisExportError("EVIDENCE_SNAPSHOT_INCOMPLETE", f"snapshot[{s_idx}] completion facts missing")

        affected_scopes: list[dict[str, str]] = []
        raw_affected_scopes: list[dict[str, Any]] = []
        for a_idx, item in enumerate(universe["affected_scopes"]):
            if not isinstance(item, dict):
                raise AnalysisExportError("EVIDENCE_SNAPSHOT_INCOMPLETE", f"snapshot[{s_idx}].affected_scopes[{a_idx}] invalid")
            sym_raw = item.get("symbol")
            mode = item.get("strategy_mode")
            if not isinstance(sym_raw, str) or not sym_raw.strip() or mode not in ALLOWED_STRATEGY_MODES:
                raise AnalysisExportError("EVIDENCE_SNAPSHOT_INCOMPLETE", f"snapshot[{s_idx}].affected_scopes[{a_idx}] invalid")
            ident = resolve_symbol_identity(sym_raw)
            if ident is None or ident.market != market:
                raise AnalysisExportError("EVIDENCE_SYMBOL_INVALID", f"snapshot[{s_idx}].affected_scopes[{a_idx}] symbol invalid")
            affected_scopes.append({"symbol": ident.canonical, "strategy_mode": mode})
            raw_affected_scopes.append({**item, "symbol": ident.canonical})

        if (universe["status"] == "complete") != (not affected_scopes):
            raise AnalysisExportError("EVIDENCE_COMPLETION_CONFLICT", f"snapshot[{s_idx}] universe completion facts conflict")

        normalized_scope_keys: list[list[str]] = []
        for k_idx, pair in enumerate(scope_keys):
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str) or pair[1] not in ALLOWED_STRATEGY_MODES:
                raise AnalysisExportError("EVIDENCE_SCOPE_KEYS_INVALID", f"snapshot[{s_idx}].scope_keys[{k_idx}] invalid")
            ident = resolve_symbol_identity(pair[0])
            if ident is None or ident.market != market:
                raise AnalysisExportError("EVIDENCE_SYMBOL_INVALID", f"snapshot[{s_idx}].scope_keys[{k_idx}] symbol invalid")
            normalized_scope_keys.append([ident.canonical, pair[1]])

        raw_decisions = snapshot.get("candidate_decisions")
        if not isinstance(raw_decisions, list):
            raise AnalysisExportError("EVIDENCE_DECISIONS_INVALID", f"snapshot[{s_idx}].candidate_decisions must be a list")

        raw_decisions_by_id: dict[str, dict[str, Any]] = {}
        decisions_by_id: dict[str, dict[str, Any]] = {}
        for d_idx, row in enumerate(raw_decisions):
            if not isinstance(row, dict):
                raise AnalysisExportError("EVIDENCE_DECISIONS_INVALID", f"snapshot[{s_idx}].candidate_decisions[{d_idx}] invalid")
            for key in ("candidate_id", "symbol", "strategy_mode", "contract_symbol"):
                if not isinstance(row.get(key), str) or not row[key].strip():
                    raise AnalysisExportError("EVIDENCE_DECISION_IDENTITY_MISSING", f"candidate decision missing {key}")
            if row["strategy_mode"] not in ALLOWED_STRATEGY_MODES:
                raise AnalysisExportError("EVIDENCE_DECISION_INVALID", "candidate strategy_mode must be put or call")
            ident = resolve_symbol_identity(row["symbol"])
            if ident is None or ident.market != market:
                raise AnalysisExportError("EVIDENCE_SYMBOL_INVALID", "candidate symbol is invalid for snapshot market")

            opening = row.get("opening_decision")
            if not isinstance(opening, dict) or type(opening.get("accepted")) is not bool or not isinstance(opening.get("rejects"), list):
                raise AnalysisExportError("EVIDENCE_DECISION_INVALID", "opening_decision is incomplete")
            if opening["accepted"] and opening["rejects"]:
                raise AnalysisExportError("EVIDENCE_DECISION_INVALID", "accepted candidate cannot have rejects")
            if not opening["accepted"] and not opening["rejects"]:
                raise AnalysisExportError("EVIDENCE_DECISION_INVALID", "rejected candidate must have rejects")

            norm_input = row.get("normalized_input")
            if not isinstance(norm_input, dict):
                raise AnalysisExportError("EVIDENCE_POLICY_MISSING", "candidate normalized_input must be an object")
            normalized_policy: dict[str, float | int | None] = {}
            for pkey in _POLICY_KEYS:
                if pkey in norm_input and norm_input[pkey] is not None:
                    num = finite_number(norm_input[pkey])
                    if num is None:
                        raise AnalysisExportError("EVIDENCE_POLICY_INVALID", f"candidate {pkey} must be a finite number")
                    normalized_policy[pkey] = norm_input[pkey]

            normalized_rejects: list[dict[str, Any]] = []
            for r_idx, reject in enumerate(opening["rejects"]):
                if not isinstance(reject, dict):
                    raise AnalysisExportError("EVIDENCE_REJECT_INVALID", f"reject[{r_idx}] must be an object")
                reason = reject.get("reason")
                if not isinstance(reason, str) or not reason.strip() or reason != reason.strip():
                    raise AnalysisExportError("EVIDENCE_REJECT_INVALID", f"reject[{r_idx}].reason must be trimmed non-empty string")
                stage = reject.get("stage")
                if stage is not None and not isinstance(stage, str):
                    raise AnalysisExportError("EVIDENCE_REJECT_INVALID", f"reject[{r_idx}].stage must be string or null")
                threshold = reject.get("threshold")
                if reason in DIRECTIONS:
                    if finite_number(threshold) is None:
                        raise AnalysisExportError("EVIDENCE_THRESHOLD_MISSING", f"directional reject {reason} requires finite threshold")
                    expected_mode = _DIRECTION_EXPECTED_MODE.get(reason)
                    if expected_mode is not None and row["strategy_mode"] != expected_mode:
                        raise AnalysisExportError(
                            "EVIDENCE_DIRECTION_MISMATCH",
                            f"directional reject {reason} conflicts with strategy_mode={row['strategy_mode']}",
                        )
                normalized_rejects.append({"reason": reason, "stage": stage, "threshold": threshold})

            # Preserve exact raw candidate conflict semantics from strike_metrics._validate_evidence BEFORE projection.
            raw_identity_row = {**row, "symbol": ident.canonical}
            prior_raw_row = raw_decisions_by_id.setdefault(row["candidate_id"], raw_identity_row)
            if prior_raw_row != raw_identity_row:
                raise AnalysisExportError("CONFLICTING_CANDIDATE_IDENTITY", "conflicting duplicate candidate_id in snapshot")

            normalized_row = {
                "candidate_id": row["candidate_id"],
                "symbol": ident.canonical,
                "strategy_mode": row["strategy_mode"],
                "contract_symbol": row["contract_symbol"],
                "normalized_input": normalized_policy,
                "opening_decision": {
                    "accepted": opening["accepted"],
                    "rejects": normalized_rejects,
                },
            }
            decisions_by_id.setdefault(row["candidate_id"], normalized_row)

        normalized_snapshot: dict[str, Any] = {
            "run_id": run_id,
            "account": account,
            "market": market,
            "sealed_at_utc": format_utc_iso(sealed_dt),
            "scan_mode": "standard",
            "content_sha256": content_sha256,
            "strike_boundary_reason_codes_version": reason_version,
            "universe": {
                "status": universe["status"],
                "affected_scopes": affected_scopes,
            },
            "scope_keys": normalized_scope_keys,
            "candidate_decisions": list(decisions_by_id.values()),
        }
        raw_snapshot_cmp = {
            k: v
            for k, v in {
                **snapshot,
                "universe": {**universe, "affected_scopes": raw_affected_scopes},
                "scope_keys": normalized_scope_keys,
                "candidate_decisions": list(raw_decisions_by_id.values()),
            }.items()
            if k != "source_path"
        }

        snap_key = (run_id, account, market)
        if "source_path" in snapshot and snapshot["source_path"] is not None:
            observed_source_paths.setdefault(snap_key, []).append(snapshot["source_path"])

        prior_raw_snap = raw_snapshots_for_dedup.setdefault(snap_key, raw_snapshot_cmp)
        if prior_raw_snap != raw_snapshot_cmp:
            raise AnalysisExportError("CONFLICTING_SNAPSHOT_IDENTITY", "conflicting duplicate snapshot identity")
        deduped_snapshots.setdefault(snap_key, normalized_snapshot)

    return format_utc_iso(exported_dt), list(deduped_snapshots.values()), observed_source_paths, raw_errors


def _global_reason_gap(raw_reason: Any) -> str | None:
    if not isinstance(raw_reason, str):
        return None
    if raw_reason == "no_candidate_snapshots":
        return "no_candidate_snapshots"
    if raw_reason == "candidate_evidence_unavailable" or raw_reason.startswith("candidate_evidence_unavailable:"):
        return "candidate_evidence_unavailable"
    if raw_reason == "candidate_fetch_failed" or raw_reason.startswith("candidate_fetch_failed:"):
        return "candidate_fetch_failed"
    return None


def _classify_evidence_errors(
    raw_errors: list[Any],
    *,
    real_account: str,
    known_other_accounts: frozenset[str],
) -> tuple[list[dict[str, str]], set[str]]:
    """Classify errors into own-account, provably-other-account (excluded), or global/unattributable (§3.2)."""
    local_errors: list[dict[str, str]] = []
    gaps: set[str] = set()

    for entry in raw_errors:
        if not isinstance(entry, dict):
            local_errors.append({"reason": "global_evidence_error"})
            gaps.add("global_evidence_error")
            continue

        # Global error codes ALWAYS apply globally, even if a path resembling another account is attached.
        global_gap = _global_reason_gap(entry.get("reason"))
        if global_gap is not None:
            local_errors.append({"reason": global_gap})
            gaps.add(global_gap)
            continue

        raw_path = entry.get("path")
        parsed_path = _is_clean_relative_snapshot_path(raw_path)
        if parsed_path is not None:
            run_seg, path_account, tail_seg = parsed_path
            if tail_seg != _EXPECTED_SNAPSHOT_TAIL:
                local_errors.append({"reason": "global_evidence_error"})
                gaps.add("global_evidence_error")
                continue

            # Contradictory explicit metadata forces global/unattributable classification.
            explicit_account = entry.get("account")
            if explicit_account is not None and explicit_account != path_account:
                local_errors.append({"reason": "global_evidence_error"})
                gaps.add("global_evidence_error")
                continue
            explicit_run_id = entry.get("run_id")
            if explicit_run_id is not None and explicit_run_id != run_seg:
                local_errors.append({"reason": "global_evidence_error"})
                gaps.add("global_evidence_error")
                continue

            if path_account == real_account:
                local_errors.append({"reason": "account_snapshot_error"})
                gaps.add("account_snapshot_error")
            elif path_account in known_other_accounts:
                # Provably another recognized account: exclude before statistics and gaps.
                continue
            else:
                # Unknown account label (including prefix lookalikes): global/unattributable.
                local_errors.append({"reason": "global_evidence_error"})
                gaps.add("global_evidence_error")
            continue

        # Missing or malformed path -> fixed global gap code only; never pass through path/detail/exception text.
        local_errors.append({"reason": "global_evidence_error"})
        gaps.add("global_evidence_error")

    return local_errors, gaps


def _normalize_side(raw_side: Any, *, label: str) -> dict[str, Any]:
    if not isinstance(raw_side, dict):
        raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{label} must be an object")
    configured = raw_side.get("configured")
    if type(configured) is not bool:
        raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{label}.configured must be a bool")
    enabled = raw_side.get("enabled")
    if enabled is not None and type(enabled) is not bool:
        raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{label}.enabled must be bool or null")

    def _opt_num(key: str) -> int | float | None:
        val = raw_side.get(key)
        if val is None:
            return None
        if finite_number(val) is None:
            raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{label}.{key} must be a finite number or null")
        return val

    def _opt_int(key: str) -> int | None:
        val = raw_side.get(key)
        if val is None:
            return None
        if type(val) is not int or val < 0:
            raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{label}.{key} must be a non-negative int or null")
        return val

    return {
        "configured": configured,
        "enabled": enabled,
        "min_strike": _opt_num("min_strike"),
        "max_strike": _opt_num("max_strike"),
        "min_dte": _opt_int("min_dte"),
        "max_dte": _opt_int("max_dte"),
    }


def _recompute_distances(
    *,
    sell_put: dict[str, Any],
    sell_call: dict[str, Any],
    price_value: int | float,
) -> list[dict[str, Any]]:
    """Deterministic recomputation matching `config_review._distance_entries` (§3.3)."""
    price_dec = finite_decimal(price_value, field_name="price.value")
    if price_dec <= 0:
        raise AnalysisExportError("INVALID_REPORT_PRICE", "price.value must be positive")
    entries: list[dict[str, Any]] = []
    specs = (
        ("sell_put", sell_put, "max_strike"),
        ("sell_put", sell_put, "min_strike"),
        ("sell_call", sell_call, "min_strike"),
        ("sell_call", sell_call, "max_strike"),
    )
    for side_name, side, boundary_key in specs:
        raw_val = side.get(boundary_key)
        if raw_val is None:
            continue
        boundary_dec = finite_decimal(raw_val, field_name=f"{side_name}.{boundary_key}")
        if boundary_dec <= 0:
            continue
        binding: str | None = None
        if side_name == "sell_put" and boundary_key == "max_strike":
            binding = "config_bound" if price_dec > boundary_dec else "spot_bound"
        elif side_name == "sell_call" and boundary_key == "min_strike":
            binding = "config_bound" if price_dec < boundary_dec else "spot_bound"
        if side.get("enabled") is False:
            binding = None

        raw_signed_pct_dec = (price_dec - boundary_dec) / boundary_dec * Decimal("100")
        if raw_signed_pct_dec > 0:
            relation = "above"
        elif raw_signed_pct_dec < 0:
            relation = "below"
        else:
            relation = "equal"
        # Match config_review._distance_entry rounding exactly.
        rounded_pct = round((float(price_value) - float(raw_val)) / float(raw_val) * 100.0, 2)
        if rounded_pct == 0.0:
            rounded_pct = 0.0  # avoid -0.0
        entries.append(
            {
                "path": f"{side_name}.{boundary_key}",
                "value": float(raw_val),
                "signed_pct": rounded_pct,
                "relation": relation,
                "binding": binding,
            }
        )
    return entries


def _verify_original_distances(
    *,
    raw_distances: Any,
    expected_distances: list[dict[str, Any]],
    has_raw_price: bool,
    symbol: str,
) -> None:
    if raw_distances is None:
        return
    if not isinstance(raw_distances, list):
        raise AnalysisExportError("REPORT_DISTANCES_INVALID", f"{symbol} distances must be a list")
    if not has_raw_price:
        if raw_distances:
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol} has distances without price")
        return

    expected_by_path = {item["path"]: item for item in expected_distances}
    seen_paths: set[str] = set()
    for idx, raw in enumerate(raw_distances):
        if not isinstance(raw, dict):
            raise AnalysisExportError("REPORT_DISTANCES_INVALID", f"{symbol}.distances[{idx}] must be an object")
        path = raw.get("path")
        if not isinstance(path, str) or path not in ALLOWED_BOUNDARY_PATH_SET:
            raise AnalysisExportError("DISTANCE_PATH_INVALID", f"{symbol}.distances[{idx}].path is not an allowed boundary key")
        if path in seen_paths:
            raise AnalysisExportError("DISTANCE_DUPLICATE_PATH", f"{symbol} has duplicate distance path {path}")
        seen_paths.add(path)
        expected = expected_by_path.get(path)
        if expected is None:
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol} has unexpected distance for {path}")

        raw_val = finite_number(raw.get("value"))
        raw_pct = finite_number(raw.get("signed_pct"))
        if raw_val is None or raw_pct is None:
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol}.{path} distance numbers are invalid")
        if not math.isclose(raw_val, expected["value"], rel_tol=1e-9, abs_tol=1e-8):
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol}.{path} boundary value conflicts with strategy")
        if not math.isclose(raw_pct, expected["signed_pct"], rel_tol=0.0, abs_tol=1e-9):
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol}.{path} signed_pct conflicts with recomputed value")
        if raw.get("relation") != expected["relation"]:
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol}.{path} relation conflicts with recomputed value")
        if raw.get("binding") != expected["binding"]:
            raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol}.{path} binding conflicts with recomputed value")

    if seen_paths != set(expected_by_path.keys()):
        raise AnalysisExportError("DISTANCE_MISMATCH", f"{symbol} distances set does not match positive strategy boundaries")


def _project_symbols(
    *,
    authorized_symbols: tuple[str, ...],
    report_symbols_by_canonical: Mapping[str, dict[str, Any]],
    as_of_dt: datetime,
    gaps: set[str],
) -> list[dict[str, Any]]:
    max_age = timedelta(hours=int(RULES["max_price_age_hours"]))
    projected: list[dict[str, Any]] = []

    for sym in authorized_symbols:
        row = report_symbols_by_canonical.get(sym)
        if row is None:
            raise AnalysisExportError("AUTHORIZED_SYMBOL_MISSING_IN_REPORT", f"authorized symbol {sym} missing in report.json")
        strategies = row.get("strategies")
        if not isinstance(strategies, dict):
            raise AnalysisExportError("REPORT_STRATEGY_INVALID", f"{sym} strategies must be an object")
        sell_put = _normalize_side(strategies.get("sell_put"), label=f"{sym}.strategies.sell_put")
        sell_call = _normalize_side(strategies.get("sell_call"), label=f"{sym}.strategies.sell_call")

        raw_price = row.get("price")
        raw_distances = row.get("distances")
        if raw_price is None:
            _verify_original_distances(
                raw_distances=raw_distances,
                expected_distances=[],
                has_raw_price=False,
                symbol=sym,
            )
            gaps.add("price_missing")
            projected_price = None
            projected_distances: list[dict[str, Any]] = []
        else:
            if not isinstance(raw_price, dict):
                raise AnalysisExportError("INVALID_REPORT_PRICE", f"{sym}.price must be an object or null")
            price_num = finite_number(raw_price.get("value"))
            if price_num is None or price_num <= 0:
                raise AnalysisExportError("INVALID_REPORT_PRICE", f"{sym}.price.value must be a finite positive number")
            recomputed = _recompute_distances(
                sell_put=sell_put,
                sell_call=sell_call,
                price_value=raw_price["value"],
            )
            _verify_original_distances(
                raw_distances=raw_distances,
                expected_distances=recomputed,
                has_raw_price=True,
                symbol=sym,
            )
            raw_obs = raw_price.get("observed_at_utc")
            if not isinstance(raw_obs, str) or not raw_obs.strip():
                gaps.add("price_timestamp_missing")
                projected_price = None
                projected_distances = []
            else:
                try:
                    obs_dt = parse_utc_timestamp(raw_obs, field_name=f"{sym}.price.observed_at_utc")
                except AnalysisExportError:
                    gaps.add("price_timestamp_missing")
                    projected_price = None
                    projected_distances = []
                else:
                    if obs_dt > as_of_dt:
                        gaps.add("price_after_cutoff")
                        projected_price = None
                        projected_distances = []
                    elif (as_of_dt - obs_dt) > max_age:
                        gaps.add("price_stale")
                        projected_price = None
                        projected_distances = []
                    else:
                        projected_price = {
                            "value": raw_price["value"],
                            "observed_at_utc": format_utc_iso(obs_dt),
                        }
                        projected_distances = recomputed

        projected.append(
            {
                "canonical_symbol": sym,
                "price": projected_price,
                "strategies": {
                    "sell_put": sell_put,
                    "sell_call": sell_call,
                },
                "distances": projected_distances,
            }
        )
    return projected


def _build_fact_table(
    *,
    scope: dict[str, Any],
    symbols: list[dict[str, Any]],
    rejection_stats: dict[str, Any],
    facts_mode: str = "full",
) -> list[dict[str, Any]]:
    """Build deterministic compact model-visible fact table with exact lineage & null exclusion.

    All rows inherit ``snapshot.scope`` (including ``as_of``), avoiding per-row scope duplication
    while preserving every unique semantic fact and ``depends_on`` lineage reference.
    When ``facts_mode == "compact"`` (high-pressure budget tier only), omits ``config_dte`` rows
    (already present in ``symbols[].strategies``) and per-row metadata derivable from top-level
    snapshot/lineage (``source_version``, ``side`` when ``boundary_path`` is set, and
    ``observed_at_utc`` on ``distance_pct`` rows linked to ``spot_price`` via ``depends_on``).
    """
    compact_facts = facts_mode == "compact"
    currency = MARKET_CURRENCY[scope["market"]]
    facts: list[dict[str, Any]] = []

    def _add_fact(
        *,
        source_version: str,
        field: str,
        symbol: str | None,
        side: str | None,
        boundary_path: str | None,
        observed_at_utc: str | None,
        value: int | float,
        unit: str,
        precision: int,
        semantic_kind: str,
        depends_on: list[str] | None = None,
    ) -> str:
        fact_id = f"fact_{len(facts) + 1:04d}"
        entry: dict[str, Any] = {
            "fact_id": fact_id,
            "field": field,
            "value": value,
            "unit": unit,
            "precision": precision,
            "semantic_kind": semantic_kind,
        }
        if not compact_facts:
            entry["source_version"] = source_version
        if symbol is not None:
            entry["symbol"] = symbol
        if side is not None and (not compact_facts or boundary_path is None):
            entry["side"] = side
        if boundary_path is not None:
            entry["boundary_path"] = boundary_path
        if observed_at_utc is not None and (not compact_facts or semantic_kind != "distance_pct"):
            entry["observed_at_utc"] = observed_at_utc
        if depends_on:
            entry["depends_on"] = list(depends_on)
        facts.append(entry)
        return fact_id

    for s_idx, sym_row in enumerate(symbols):
        sym = sym_row["canonical_symbol"]
        price_fact_id: str | None = None
        price_obs: str | None = None
        price = sym_row["price"]
        if price is not None:
            price_obs = price["observed_at_utc"]
            price_fact_id = _add_fact(
                source_version=CONFIG_REVIEW_SCHEMA_VERSION,
                field=f"symbols[{s_idx}].price.value",
                symbol=sym,
                side=None,
                boundary_path=None,
                observed_at_utc=price_obs,
                value=price["value"],
                unit=currency,
                precision=decimal_precision(price["value"]),
                semantic_kind="spot_price",
            )

        boundary_fact_ids: dict[str, str] = {}
        for side_name in ("sell_put", "sell_call"):
            side_obj = sym_row["strategies"][side_name]
            for key in ("min_strike", "max_strike"):
                val = side_obj[key]
                if val is not None:
                    fid = _add_fact(
                        source_version=CONFIG_REVIEW_SCHEMA_VERSION,
                        field=f"symbols[{s_idx}].strategies.{side_name}.{key}",
                        symbol=sym,
                        side=side_name,
                        boundary_path=f"{side_name}.{key}",
                        observed_at_utc=None,
                        value=val,
                        unit=currency,
                        precision=decimal_precision(val),
                        semantic_kind="config_boundary",
                    )
                    boundary_fact_ids[f"{side_name}.{key}"] = fid
            if not compact_facts:
                for key in ("min_dte", "max_dte"):
                    val = side_obj[key]
                    if val is not None:
                        _add_fact(
                            source_version=CONFIG_REVIEW_SCHEMA_VERSION,
                            field=f"symbols[{s_idx}].strategies.{side_name}.{key}",
                            symbol=sym,
                            side=side_name,
                            boundary_path=None,
                            observed_at_utc=None,
                            value=val,
                            unit="days",
                            precision=0,
                            semantic_kind="config_dte",
                        )

        for d_idx, dist in enumerate(sym_row["distances"]):
            b_path = dist["path"]
            side_name = b_path.split(".", 1)[0]
            boundary_fid = boundary_fact_ids.get(b_path)
            deps = [fid for fid in (price_fact_id, boundary_fid) if fid]
            _add_fact(
                source_version=SNAPSHOT_SCHEMA_VERSION,
                field=f"symbols[{s_idx}].distances[{d_idx}].signed_pct",
                symbol=sym,
                side=side_name,
                boundary_path=b_path,
                observed_at_utc=price_obs,
                value=dist["signed_pct"],
                unit="percent",
                precision=2,
                semantic_kind="distance_pct",
                depends_on=deps,
            )

    # Rejection stats facts: strictly separate observed metrics from complete totals; never emit facts for null.
    observed_stat_specs = (
        ("snapshot_count", "snapshots"),
        ("decision_count", "decisions"),
        ("observed_count", "rejections"),
        ("strike_only_count", "rejections"),
        ("unique_contracts", "contracts"),
    )
    for key, unit in observed_stat_specs:
        _add_fact(
            source_version=EVIDENCE_SCHEMA,
            field=f"rejection_stats.{key}",
            symbol=None,
            side=None,
            boundary_path=None,
            observed_at_utc=None,
            value=rejection_stats[key],
            unit=unit,
            precision=0,
            semantic_kind="observed",
        )

    if rejection_stats["count"] is not None:
        _add_fact(
            source_version=EVIDENCE_SCHEMA,
            field="rejection_stats.count",
            symbol=None,
            side=None,
            boundary_path=None,
            observed_at_utc=None,
            value=rejection_stats["count"],
            unit="rejections",
            precision=0,
            semantic_kind="complete_total",
        )

    for direction in _DIRECTION_KEYS:
        side = "put" if direction.startswith("put_") else "call"
        _add_fact(
            source_version=EVIDENCE_SCHEMA,
            field=f"rejection_stats.observed_direction_counts.{direction}",
            symbol=None,
            side=side,
            boundary_path=None,
            observed_at_utc=None,
            value=rejection_stats["observed_direction_counts"][direction],
            unit="rejections",
            precision=0,
            semantic_kind="observed",
        )
        complete_val = rejection_stats["direction_counts"][direction]
        if complete_val is not None:
            _add_fact(
                source_version=EVIDENCE_SCHEMA,
                field=f"rejection_stats.direction_counts.{direction}",
                symbol=None,
                side=side,
                boundary_path=None,
                observed_at_utc=None,
                value=complete_val,
                unit="rejections",
                precision=0,
                semantic_kind="complete_total",
            )

    return facts


def _update_numeric_range(
    store: dict[str, dict[str, int | float]],
    key: str,
    value: int | float,
) -> None:
    entry = store.get(key)
    if entry is None:
        store[key] = {"min": value, "max": value, "latest": value}
    else:
        if value < entry["min"]:
            entry["min"] = value
        if value > entry["max"]:
            entry["max"] = value
        entry["latest"] = value


def _rate_pct(count: int, total: int) -> float:
    if total <= 0:
        return 0.0
    val = round((count / total) * 100.0, 2)
    return 0.0 if val == 0.0 else val


def _classify_sample_kind(*, accepted: bool, projected_reasons: set[str]) -> str:
    if accepted:
        return "accepted"
    has_directional = bool(projected_reasons & DIRECTIONS.keys())
    if has_directional:
        if not (projected_reasons - DIRECTIONS.keys()):
            return "directional_strike_only"
        return "directional_mixed"
    if "hard_strike" in projected_reasons:
        return "hard_strike"
    return "other_reject"


def _select_representative_samples(
    sample_buckets: Mapping[tuple[str, str, tuple[tuple[str, str | None, int | float | None], ...]], dict[str, Any]],
    *,
    max_samples: int,
    include_policy: bool,
) -> list[dict[str, Any]]:
    """Deterministically select bounded near-boundary & diagnostic samples for one (symbol, strategy_mode)."""
    if max_samples <= 0 or not sample_buckets:
        return []

    ranked = sorted(
        sample_buckets.values(),
        key=lambda item: (
            _SAMPLE_KIND_PRIORITY[item["sample_kind"]],
            -int(item["occurrence_count"]),
            -int(item["_last_snap_idx"]),
            str(item["contract_ref"]),
            str(item["candidate_ref"]),
        ),
    )

    chosen: list[dict[str, Any]] = []
    chosen_keys: set[tuple[str, str]] = set()
    chosen_contracts: set[str] = set()

    # Pass 1: cover distinct diagnostic kinds in priority order (preferring distinct contracts).
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for item in ranked:
        by_kind.setdefault(item["sample_kind"], []).append(item)
    for kind in sorted(by_kind.keys(), key=lambda k: _SAMPLE_KIND_PRIORITY[k]):
        if len(chosen) >= max_samples:
            break
        candidates = by_kind[kind]
        pick = next((c for c in candidates if c["contract_ref"] not in chosen_contracts), candidates[0])
        chosen.append(pick)
        chosen_keys.add((pick["contract_ref"], pick["candidate_ref"]))
        chosen_contracts.add(pick["contract_ref"])

    # Pass 2: fill remaining slots preferring unseen contract_refs first.
    if len(chosen) < max_samples:
        for item in ranked:
            if len(chosen) >= max_samples:
                break
            ident = (item["contract_ref"], item["candidate_ref"])
            if ident in chosen_keys or item["contract_ref"] in chosen_contracts:
                continue
            chosen.append(item)
            chosen_keys.add(ident)
            chosen_contracts.add(item["contract_ref"])

    # Pass 3: fill any remaining slots by strict priority rank.
    if len(chosen) < max_samples:
        for item in ranked:
            if len(chosen) >= max_samples:
                break
            ident = (item["contract_ref"], item["candidate_ref"])
            if ident in chosen_keys:
                continue
            chosen.append(item)
            chosen_keys.add(ident)

    rendered: list[dict[str, Any]] = []
    for item in chosen:
        sample: dict[str, Any] = {
            "sample_kind": item["sample_kind"],
            "snapshot_ref": item["snapshot_ref"],
            "candidate_ref": item["candidate_ref"],
            "contract_ref": item["contract_ref"],
            "accepted": item["accepted"],
            "rejects": item["rejects"],
            "occurrence_count": item["occurrence_count"],
        }
        if include_policy and item["policy_boundaries"]:
            sample["policy_boundaries"] = dict(item["policy_boundaries"])
        rendered.append(sample)
    return rendered


def _select_snapshots_for_mode(
    compact_snapshots_full: Sequence[dict[str, Any]],
    *,
    snapshots_mode: str,
) -> list[dict[str, Any]]:
    if snapshots_mode == "full":
        return list(compact_snapshots_full)
    if snapshots_mode == "summary_only":
        return []
    if not compact_snapshots_full:
        return []
    # timeline_rollup: always keep earliest, latest, and every partial / non-v1 snapshot.
    last_idx = len(compact_snapshots_full) - 1
    kept: list[dict[str, Any]] = []
    for idx, snap in enumerate(compact_snapshots_full):
        is_endpoint = idx == 0 or idx == last_idx
        is_anomalous = (
            snap["universe"]["status"] != "complete"
            or snap["strike_boundary_reason_codes_version"] != 1
        )
        if is_endpoint or is_anomalous:
            kept.append(snap)
    return kept


def _aggregate_retained_snapshots(
    *,
    retained_snapshots: Sequence[dict[str, Any]],
    market: str,
    projected_thresholds_by_decision: Mapping[tuple[str, str, str, str], list[int | float | None]],
    gaps: set[str],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[tuple[str, str], dict[str, Any]]]:
    """Host-side single-pass aggregation over all validated decisions; never inlines raw decision arrays."""
    sorted_snapshots = sorted(
        retained_snapshots,
        key=lambda item: (item["sealed_at_utc"], item["run_id"], item["content_sha256"]),
    )
    contract_ref_map: dict[tuple[str, str, str, str], str] = {}
    compact_snapshots_full: list[dict[str, Any]] = []
    scope_accumulators: dict[tuple[str, str], dict[str, Any]] = {}

    def _get_scope_acc(sym: str, mode: str) -> dict[str, Any]:
        key = (sym, mode)
        acc = scope_accumulators.get(key)
        if acc is None:
            acc = {
                "symbol": sym,
                "strategy_mode": mode,
                "snapshot_refs": set(),
                "partial_snapshot_refs": set(),
                "decision_count": 0,
                "accepted_count": 0,
                "rejected_count": 0,
                "directional_rejected_count": 0,
                "strike_only_rejected_count": 0,
                "unique_contract_refs": set(),
                "reason_counts": {},
                "stage_counts": {},
                "policy_boundaries": {},
                "reject_thresholds": {},
                "sample_buckets": {},
            }
            scope_accumulators[key] = acc
        return acc

    complete_snapshots = 0
    partial_snapshots = 0
    reason_version_counts: dict[str, int] = {}
    total_decisions = 0
    total_accepted = 0
    total_rejected = 0
    total_directional_rejected = 0

    for snap_idx, snap in enumerate(sorted_snapshots, start=1):
        snapshot_ref = f"snap_{snap_idx:03d}"
        reason_ver = snap["strike_boundary_reason_codes_version"]
        if reason_ver is None:
            gaps.add("direction_capability_unavailable")
        ver_key = "null" if reason_ver is None else str(reason_ver)
        reason_version_counts[ver_key] = reason_version_counts.get(ver_key, 0) + 1

        if snap["universe"]["status"] == "partial":
            gaps.add("partial_universe")
            partial_snapshots += 1
        else:
            complete_snapshots += 1

        sorted_affected = [
            {"symbol": sym, "strategy_mode": mode}
            for sym, mode in sorted(
                {(item["symbol"], item["strategy_mode"]) for item in snap["universe"]["affected_scopes"]}
            )
        ]
        declared_scope_pairs = sorted({(pair[0], pair[1]) for pair in snap["scope_keys"]})
        for sym, mode in declared_scope_pairs:
            _get_scope_acc(sym, mode)["snapshot_refs"].add(snapshot_ref)
        for item in sorted_affected:
            acc = _get_scope_acc(item["symbol"], item["strategy_mode"])
            acc["snapshot_refs"].add(snapshot_ref)
            acc["partial_snapshot_refs"].add(snapshot_ref)

        sorted_decisions = sorted(
            snap["candidate_decisions"],
            key=lambda row: (row["symbol"], row["strategy_mode"], row["contract_symbol"], row["candidate_id"]),
        )
        snap_accepted = 0
        snap_rejected = 0
        snap_directional = 0
        snap_scopes_seen: set[tuple[str, str]] = set(declared_scope_pairs)

        for cand_idx, row in enumerate(sorted_decisions, start=1):
            sym = row["symbol"]
            mode = row["strategy_mode"]
            snap_scopes_seen.add((sym, mode))
            acc = _get_scope_acc(sym, mode)
            acc["snapshot_refs"].add(snapshot_ref)

            contract_key = (market, sym, mode, row["contract_symbol"])
            contract_ref = contract_ref_map.get(contract_key)
            if contract_ref is None:
                contract_ref = f"ctr_{len(contract_ref_map) + 1:04d}"
                contract_ref_map[contract_key] = contract_ref
            acc["unique_contract_refs"].add(contract_ref)

            non_null_policy: dict[str, int | float] = {}
            for pkey in _POLICY_KEYS:
                pval = row["normalized_input"].get(pkey)
                if pval is not None:
                    non_null_policy[pkey] = pval
                    _update_numeric_range(acc["policy_boundaries"], pkey, pval)

            decision_thresholds = projected_thresholds_by_decision[
                (snap["run_id"], snap["account"], snap["market"], row["candidate_id"])
            ]
            projected_rejects: list[dict[str, Any]] = []
            projected_reason_set: set[str] = set()
            projected_stage_set: set[str] = set()
            reject_sig_items: list[tuple[str, str | None, int | float | None]] = []

            for reject, projected_threshold in zip(
                row["opening_decision"]["rejects"], decision_thresholds, strict=True
            ):
                raw_reason = reject["reason"]
                if raw_reason in DIRECTIONS or raw_reason == "hard_strike":
                    proj_reason = raw_reason
                else:
                    proj_reason = "other"
                    if raw_reason not in KNOWN_REJECT_REASONS:
                        gaps.add("unknown_reject_reason")
                raw_stage = reject["stage"]
                proj_stage = raw_stage if raw_stage in KNOWN_STAGE_CODES else None
                projected_rejects.append(
                    {
                        "reason": proj_reason,
                        "stage": proj_stage,
                        "threshold": projected_threshold,
                    }
                )
                projected_reason_set.add(proj_reason)
                projected_stage_set.add(proj_stage if proj_stage is not None else "unspecified")
                reject_sig_items.append((proj_reason, proj_stage, projected_threshold))
                if projected_threshold is not None and (proj_reason in DIRECTIONS or proj_reason == "hard_strike"):
                    _update_numeric_range(acc["reject_thresholds"], proj_reason, projected_threshold)

            accepted = bool(row["opening_decision"]["accepted"])
            acc["decision_count"] += 1
            total_decisions += 1
            if accepted:
                acc["accepted_count"] += 1
                snap_accepted += 1
                total_accepted += 1
            else:
                acc["rejected_count"] += 1
                snap_rejected += 1
                total_rejected += 1

            if projected_reason_set & DIRECTIONS.keys():
                acc["directional_rejected_count"] += 1
                snap_directional += 1
                total_directional_rejected += 1
                if not (projected_reason_set - DIRECTIONS.keys()):
                    acc["strike_only_rejected_count"] += 1

            for r_code in projected_reason_set:
                acc["reason_counts"][r_code] = acc["reason_counts"].get(r_code, 0) + 1
            for s_code in projected_stage_set:
                acc["stage_counts"][s_code] = acc["stage_counts"].get(s_code, 0) + 1

            sample_kind = _classify_sample_kind(accepted=accepted, projected_reasons=projected_reason_set)
            bucket_key = (contract_ref, sample_kind, tuple(reject_sig_items))
            candidate_ref = f"{snapshot_ref}:cand_{cand_idx:04d}"
            bucket = acc["sample_buckets"].get(bucket_key)
            if bucket is None:
                acc["sample_buckets"][bucket_key] = {
                    "sample_kind": sample_kind,
                    "snapshot_ref": snapshot_ref,
                    "candidate_ref": candidate_ref,
                    "contract_ref": contract_ref,
                    "accepted": accepted,
                    "rejects": projected_rejects,
                    "policy_boundaries": non_null_policy,
                    "occurrence_count": 1,
                    "_last_snap_idx": snap_idx,
                }
            else:
                bucket["occurrence_count"] += 1
                bucket["snapshot_ref"] = snapshot_ref
                bucket["candidate_ref"] = candidate_ref
                bucket["rejects"] = projected_rejects
                bucket["policy_boundaries"] = non_null_policy
                bucket["_last_snap_idx"] = snap_idx

        compact_snapshots_full.append(
            {
                "snapshot_ref": snapshot_ref,
                "sealed_at_utc": snap["sealed_at_utc"],
                "scan_mode": "standard",
                "strike_boundary_reason_codes_version": reason_ver,
                "universe": {
                    "status": snap["universe"]["status"],
                    "affected_scopes": sorted_affected,
                },
                "scope_count": len(snap_scopes_seen),
                "decision_count": len(sorted_decisions),
                "accepted_count": snap_accepted,
                "rejected_count": snap_rejected,
                "directional_rejected_count": snap_directional,
            }
        )

    snapshot_timeline = {
        "total_snapshots": len(compact_snapshots_full),
        "complete_snapshots": complete_snapshots,
        "partial_snapshots": partial_snapshots,
        "reason_code_version_counts": {k: reason_version_counts[k] for k in sorted(reason_version_counts)},
        "earliest_sealed_at_utc": compact_snapshots_full[0]["sealed_at_utc"] if compact_snapshots_full else None,
        "latest_sealed_at_utc": compact_snapshots_full[-1]["sealed_at_utc"] if compact_snapshots_full else None,
        "total_decisions": total_decisions,
        "total_accepted": total_accepted,
        "total_rejected": total_rejected,
        "total_directional_rejected": total_directional_rejected,
    }
    return compact_snapshots_full, snapshot_timeline, scope_accumulators


def _render_candidate_summary(
    scope_accumulators: Mapping[tuple[str, str], dict[str, Any]],
    *,
    rung: _CompactionLevel,
    total_snapshots_full: int,
    selected_snapshots_count: int,
    max_outbound_bytes: int,
) -> dict[str, Any]:
    scope_summaries: list[dict[str, Any]] = []
    total_decisions_summarized = 0
    total_unique_patterns = 0
    total_samples_kept = 0

    for scope_key in sorted(scope_accumulators.keys()):
        acc = scope_accumulators[scope_key]
        dec_count = int(acc["decision_count"])
        acc_count = int(acc["accepted_count"])
        rej_count = int(acc["rejected_count"])
        total_decisions_summarized += dec_count
        total_unique_patterns += len(acc["sample_buckets"])

        sorted_reasons = {k: acc["reason_counts"][k] for k in sorted(acc["reason_counts"])}
        sorted_stages = {k: acc["stage_counts"][k] for k in sorted(acc["stage_counts"])}
        sorted_policy = {k: dict(acc["policy_boundaries"][k]) for k in sorted(acc["policy_boundaries"])}
        sorted_thresholds = {k: dict(acc["reject_thresholds"][k]) for k in sorted(acc["reject_thresholds"])}
        samples = _select_representative_samples(
            acc["sample_buckets"],
            max_samples=rung.max_samples_per_scope,
            include_policy=rung.include_sample_policy,
        )
        total_samples_kept += len(samples)

        compact_scope = rung.scope_detail_mode == "compact"
        scope_entry: dict[str, Any] = {
            "symbol": acc["symbol"],
            "strategy_mode": acc["strategy_mode"],
            "snapshot_count": len(acc["snapshot_refs"]),
            "partial_snapshot_count": len(acc["partial_snapshot_refs"]),
            "decision_count": dec_count,
            "accepted_count": acc_count,
            "rejected_count": rej_count,
            "accepted_rate_pct": _rate_pct(acc_count, dec_count),
            "rejected_rate_pct": _rate_pct(rej_count, dec_count),
            "unique_contracts": len(acc["unique_contract_refs"]),
            "directional_rejected_count": int(acc["directional_rejected_count"]),
            "strike_only_rejected_count": int(acc["strike_only_rejected_count"]),
            "reason_counts": sorted_reasons,
        }
        if not compact_scope:
            scope_entry["stage_counts"] = sorted_stages
            scope_entry["policy_boundaries"] = sorted_policy
            scope_entry["reject_thresholds"] = sorted_thresholds
            scope_entry["representative_samples"] = samples
        else:
            if sorted_thresholds:
                scope_entry["reject_thresholds"] = sorted_thresholds
            if samples:
                scope_entry["representative_samples"] = samples
        if rung.include_scope_rates:
            scope_entry["reason_rates_pct"] = {k: _rate_pct(v, dec_count) for k, v in sorted_reasons.items()}
            scope_entry["stage_rates_pct"] = {k: _rate_pct(v, dec_count) for k, v in sorted_stages.items()}
        scope_summaries.append(scope_entry)

    return {
        "aggregation_mode": "compact_host_aggregated",
        "scope_summaries": scope_summaries,
        "compaction": {
            "compacted": bool(rung.level > 0),
            "level": rung.level,
            "target_max_outbound_bytes": max_outbound_bytes,
            "max_samples_per_scope": rung.max_samples_per_scope,
            "samples_truncated": bool(total_unique_patterns > total_samples_kept),
            "snapshots_mode": rung.snapshots_mode,
            "snapshots_omitted_count": max(0, total_snapshots_full - selected_snapshots_count),
            "include_sample_policy": rung.include_sample_policy,
            "include_scope_rates": rung.include_scope_rates,
            "facts_mode": rung.facts_mode,
            "scope_detail_mode": rung.scope_detail_mode,
            "total_candidate_decisions_summarized": total_decisions_summarized,
            "total_unique_sample_patterns": total_unique_patterns,
            "total_samples_kept": total_samples_kept,
        },
    }


def export_weekly_analysis_snapshot(
    *,
    runtime_root: str | Path,
    source_run_id: str,
    market: str,
    account_alias: str,
    real_account: str,
    authorized_symbols: Iterable[str] | None = None,
    known_other_accounts: Iterable[str] = (),
    require_delivered: bool = False,
    max_outbound_bytes: int = DEFAULT_MAX_OUTBOUND_BYTES,
) -> WeeklyAnalysisExport:
    """Trusted single-account weekly exporter: dual-JSON validation, host-side aggregation, distances & fact table."""
    if market not in ALLOWED_MARKETS:
        raise AnalysisExportError("INVALID_MARKET", "market must be HK or US")
    if account_alias not in ALLOWED_ACCOUNT_ALIASES:
        raise AnalysisExportError("INVALID_ACCOUNT_ALIAS", f"unsupported account_alias: {account_alias!r}")
    if not is_valid_account_label(real_account):
        raise AnalysisExportError("INVALID_ACCOUNT_LABEL", f"invalid real_account: {real_account!r}")
    if isinstance(max_outbound_bytes, bool) or not isinstance(max_outbound_bytes, int) or max_outbound_bytes <= 0:
        raise AnalysisExportError("INVALID_MAX_OUTBOUND_BYTES", "max_outbound_bytes must be a positive integer")
    if isinstance(known_other_accounts, (str, bytes)):
        raise AnalysisExportError("INVALID_OTHER_ACCOUNTS", "known_other_accounts must be a collection of labels")
    other_accounts: set[str] = set()
    for acct in known_other_accounts:
        if not is_valid_account_label(acct):
            raise AnalysisExportError("INVALID_ACCOUNT_LABEL", f"invalid other account label: {acct!r}")
        if acct == real_account:
            raise AnalysisExportError("ACCOUNT_SCOPE_CONFLICT", "real_account must not appear in known_other_accounts")
        other_accounts.add(acct)
    other_accounts_frozen = frozenset(other_accounts)

    # 1. Verify flat run ID, directory ownership, run.json, and exact dual-JSON artifact integrity.
    _formal_reports_dir, run_dir = _resolve_verified_run_dir(runtime_root, source_run_id)
    _run_manifest, report_payload, report_sha256, evidence_payload, evidence_sha256 = _load_and_verify_source_run(
        run_dir=run_dir,
        source_run_id=source_run_id,
        require_delivered=require_delivered,
    )

    # 2. Strictly validate report.json and candidate_evidence.json with source generated_at_utc.
    generated_at_dt, config_source, period, start_dt, end_dt, report_symbols_by_canonical = _validate_report_payload(
        report_payload,
        requested_market=market,
    )
    generated_at_iso = format_utc_iso(generated_at_dt)
    exported_at_iso, validated_snapshots, observed_source_paths, raw_errors = _validate_evidence_payload(
        evidence_payload,
        generated_at_dt=generated_at_dt,
        expected_period=period,
        start_dt=start_dt,
        end_dt=end_dt,
    )

    # 3. Resolve authorized symbols for this account/market export.
    if authorized_symbols is None:
        resolved_symbols = tuple(sorted(report_symbols_by_canonical.keys()))
    else:
        if isinstance(authorized_symbols, (str, bytes)):
            raise AnalysisExportError("INVALID_AUTHORIZED_SYMBOLS", "authorized_symbols must be a collection of symbols")
        seen_syms: set[str] = set()
        for raw_sym in authorized_symbols:
            if not isinstance(raw_sym, str) or not raw_sym.strip():
                raise AnalysisExportError("INVALID_AUTHORIZED_SYMBOLS", "authorized symbol must be non-empty string")
            ident = resolve_symbol_identity(raw_sym)
            if ident is None or ident.market != market:
                raise AnalysisExportError(
                    "INVALID_AUTHORIZED_SYMBOLS",
                    f"authorized symbol {raw_sym!r} is not valid for market {market}",
                )
            canonical = ident.canonical
            if canonical not in report_symbols_by_canonical:
                raise AnalysisExportError(
                    "AUTHORIZED_SYMBOL_NOT_IN_REPORT",
                    f"authorized symbol {canonical!r} is missing from report.json",
                )
            seen_syms.add(canonical)
        resolved_symbols = tuple(sorted(seen_syms))
    authorized_symbol_set = frozenset(resolved_symbols)

    export_scope = WeeklyExportScope(
        market=market,
        account_alias=account_alias,
        real_account=real_account,
        authorized_symbols=resolved_symbols,
        known_other_accounts=other_accounts_frozen,
    )

    # 4. Strictly filter snapshots by (real_account, market) and reject unauthorized/conflicting scopes.
    retained_snapshots: list[dict[str, Any]] = []
    projected_thresholds_by_decision: dict[tuple[str, str, str, str], list[int | float | None]] = {}
    has_missing_scope_keys = False
    for snap in validated_snapshots:
        if snap["account"] != real_account or snap["market"] != market:
            continue
        snap_key = (snap["run_id"], snap["account"], snap["market"])
        for raw_sp in observed_source_paths.get(snap_key, ()):
            parsed_sp = _is_clean_relative_snapshot_path(raw_sp)
            if (
                parsed_sp is None
                or parsed_sp[2] != _EXPECTED_SNAPSHOT_TAIL
                or parsed_sp[0] != snap["run_id"]
                or parsed_sp[1] != snap["account"]
            ):
                raise AnalysisExportError(
                    "SNAPSHOT_SOURCE_PATH_CONFLICT",
                    "snapshot source_path conflicts with snapshot run_id/account identity",
                )

        declared_scopes: set[tuple[str, str]] = set()
        for sym, mode in snap["scope_keys"]:
            if sym not in authorized_symbol_set:
                raise AnalysisExportError(
                    "UNAUTHORIZED_SYMBOL_IN_SNAPSHOT",
                    "account snapshot scope_keys contains unauthorized symbol",
                )
            declared_scopes.add((sym, mode))

        for item in snap["universe"]["affected_scopes"]:
            if item["symbol"] not in authorized_symbol_set:
                raise AnalysisExportError(
                    "UNAUTHORIZED_SYMBOL_IN_SNAPSHOT",
                    "account snapshot affected_scopes contains unauthorized symbol",
                )
            if declared_scopes and (item["symbol"], item["strategy_mode"]) not in declared_scopes:
                raise AnalysisExportError(
                    "EVIDENCE_SCOPE_CONFLICT",
                    "account snapshot affected_scopes conflicts with declared scope_keys",
                )

        if not declared_scopes and (snap["candidate_decisions"] or snap["universe"]["affected_scopes"]):
            if snap["strike_boundary_reason_codes_version"] is not None:
                has_missing_scope_keys = True

        for row in snap["candidate_decisions"]:
            if row["symbol"] not in authorized_symbol_set:
                raise AnalysisExportError(
                    "UNAUTHORIZED_SYMBOL_IN_SNAPSHOT",
                    "account snapshot candidate_decisions contains unauthorized symbol",
                )
            if declared_scopes and (row["symbol"], row["strategy_mode"]) not in declared_scopes:
                raise AnalysisExportError(
                    "EVIDENCE_SCOPE_CONFLICT",
                    "candidate decision (symbol, strategy_mode) conflicts with declared scope_keys",
                )
            decision_projected_thresholds: list[int | float | None] = []
            for reject in row["opening_decision"]["rejects"]:
                decision_projected_thresholds.append(
                    _project_reject_threshold(reject["reason"], reject["threshold"])
                )
            projected_thresholds_by_decision[(snap["run_id"], snap["account"], snap["market"], row["candidate_id"])] = (
                decision_projected_thresholds
            )
        retained_snapshots.append(snap)

    # 5. Classify errors & construct local evidence BEFORE calling summarize_rejections.
    local_errors, gaps = _classify_evidence_errors(
        raw_errors,
        real_account=real_account,
        known_other_accounts=other_accounts_frozen,
    )
    local_evidence = {
        "schema_version": EVIDENCE_SCHEMA,
        "period": dict(period),
        "exported_at_utc": exported_at_iso,
        "source": {},
        "snapshots": retained_snapshots,
        "errors": local_errors,
        "excluded_runs": 0,
    }
    raw_stats = summarize_rejections(local_evidence)

    coverage = raw_stats["coverage"]
    complete_count = raw_stats["count"]
    complete_direction_counts = {k: raw_stats["direction_counts"][k] for k in _DIRECTION_KEYS}
    if has_missing_scope_keys and coverage == "complete":
        coverage = "partial"
        complete_count = None
        complete_direction_counts = {k: None for k in _DIRECTION_KEYS}
        gaps.add("partial_universe")

    if coverage == "unavailable":
        gaps.add("coverage_unavailable")
        if not retained_snapshots and not (gaps & {"no_candidate_snapshots", "candidate_evidence_unavailable", "candidate_fetch_failed"}):
            gaps.add("no_candidate_snapshots")
    elif coverage == "partial":
        gaps.add("coverage_partial")
    if raw_stats["legacy_hard_strike_count"] > 0:
        gaps.add("legacy_hard_strike_present")

    # 6. Project authorized symbols, enforce price freshness, and recompute/verify distances.
    projected_symbols = _project_symbols(
        authorized_symbols=resolved_symbols,
        report_symbols_by_canonical=report_symbols_by_canonical,
        as_of_dt=end_dt,
        gaps=gaps,
    )

    # 7. Aggregate all validated candidate decisions host-side into compact scope summaries,
    #    bounded representative samples, and compact snapshot metadata (never inline raw decision arrays).
    compact_snapshots_full, snapshot_timeline, scope_accumulators = _aggregate_retained_snapshots(
        retained_snapshots=retained_snapshots,
        market=market,
        projected_thresholds_by_decision=projected_thresholds_by_decision,
        gaps=gaps,
    )

    # 8. Assemble closed Weekly snapshot & fact table under deterministic hard byte budget.
    scope = {
        "account_alias": account_alias,
        "market": market,
        "as_of": period["as_of_utc"],
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
    }
    rejection_stats = {
        "coverage": coverage,
        "snapshot_count": raw_stats["snapshot_count"],
        "decision_count": raw_stats["decision_count"],
        "count": complete_count,
        "observed_count": raw_stats["observed_count"],
        "strike_only_count": raw_stats["strike_only_count"],
        "unique_contracts": raw_stats["unique_contracts"],
        "direction_counts": complete_direction_counts,
        "observed_direction_counts": {k: raw_stats["observed_direction_counts"][k] for k in _DIRECTION_KEYS},
    }
    sorted_gaps = sorted(gaps)
    if not set(sorted_gaps).issubset(GAP_CODES):
        raise AnalysisExportError("INVALID_GAP_CODE", "unexpected gap code emitted")

    facts_by_mode: dict[str, list[dict[str, Any]]] = {}

    weekly_snapshot: dict[str, Any] | None = None
    outbound_package: dict[str, Any] | None = None
    final_facts: list[dict[str, Any]] | None = None
    final_outbound_bytes = 0
    for rung in _COMPACTION_LADDER:
        rung_facts = facts_by_mode.get(rung.facts_mode)
        if rung_facts is None:
            rung_facts = _build_fact_table(
                scope=scope,
                symbols=projected_symbols,
                rejection_stats=rejection_stats,
                facts_mode=rung.facts_mode,
            )
            facts_by_mode[rung.facts_mode] = rung_facts
        selected_snapshots = _select_snapshots_for_mode(
            compact_snapshots_full,
            snapshots_mode=rung.snapshots_mode,
        )
        candidate_summary = _render_candidate_summary(
            scope_accumulators,
            rung=rung,
            total_snapshots_full=len(compact_snapshots_full),
            selected_snapshots_count=len(selected_snapshots),
            max_outbound_bytes=max_outbound_bytes,
        )
        candidate_snapshot = {
            "kind": "weekly",
            "scope": scope,
            "report_version": CONFIG_REVIEW_SCHEMA_VERSION,
            "evidence_version": EVIDENCE_SCHEMA,
            "generated_at_utc": generated_at_iso,
            "exported_at_utc": exported_at_iso,
            "period": period,
            "rules": dict(RULES),
            "symbols": projected_symbols,
            "snapshot_timeline": snapshot_timeline,
            "snapshots": selected_snapshots,
            "candidate_summary": candidate_summary,
            "rejection_stats": rejection_stats,
            "gaps": sorted_gaps,
        }
        candidate_outbound = {
            "schema_version": EXPORT_BUNDLE_SCHEMA_VERSION,
            "fact_table_version": FACT_TABLE_SCHEMA_VERSION,
            "snapshot": candidate_snapshot,
            "facts": rung_facts,
        }
        final_outbound_bytes = len(canonical_json_bytes(candidate_outbound))
        if final_outbound_bytes <= max_outbound_bytes:
            weekly_snapshot = candidate_snapshot
            outbound_package = candidate_outbound
            final_facts = rung_facts
            break

    if weekly_snapshot is None or outbound_package is None or final_facts is None:
        raise AnalysisExportError(
            "OUTBOUND_PACKAGE_TOO_LARGE",
            f"compacted outbound_package ({final_outbound_bytes} bytes) exceeds budget ({max_outbound_bytes} bytes)",
            details={
                "actual_bytes": final_outbound_bytes,
                "max_outbound_bytes": max_outbound_bytes,
                "symbol_count": len(projected_symbols),
            },
        )

    snapshot_sha256 = canonical_json_sha256({"snapshot": weekly_snapshot, "facts": final_facts})

    # Trusted local-only version record (never leaves trusted domain).
    trusted_versions = {
        "source_run_id": source_run_id,
        "config_source": config_source,
        "report_sha256": report_sha256,
        "evidence_sha256": evidence_sha256,
        "exporter_rule_version": EXPORTER_RULE_VERSION,
        "snapshot_schema_version": SNAPSHOT_SCHEMA_VERSION,
        "fact_table_schema_version": FACT_TABLE_SCHEMA_VERSION,
        "export_bundle_schema_version": EXPORT_BUNDLE_SCHEMA_VERSION,
        "snapshot_sha256": snapshot_sha256,
    }
    trusted_versions_sha256 = canonical_json_sha256(trusted_versions)

    return WeeklyAnalysisExport(
        outbound_package=outbound_package,
        snapshot=weekly_snapshot,
        facts=final_facts,
        snapshot_sha256=snapshot_sha256,
        trusted_versions=trusted_versions,
        trusted_versions_sha256=trusted_versions_sha256,
        scope=export_scope,
    )


__all__ = [
    "ALLOWED_PROJECTED_REASONS",
    "DEFAULT_MAX_OUTBOUND_BYTES",
    "DEFAULT_MAX_REPRESENTATIVE_SAMPLES_PER_SCOPE",
    "KNOWN_REJECT_REASONS",
    "KNOWN_STAGE_CODES",
    "MAX_ADAPTER_INPUT_TARGET_BYTES",
    "MAX_ARTIFACT_BYTES",
    "MAX_EVIDENCE_ARTIFACT_BYTES",
    "WeeklyAnalysisExport",
    "WeeklyExportScope",
    "export_weekly_analysis_snapshot",
]
