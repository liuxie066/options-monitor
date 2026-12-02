"""Observational scan-level evidence quality checks (DQ-OM-SCAN-001).

Strictly observational: emits quality check verdicts bound to (account, market, run_id)
without blocking downstream consumers via ``blocked_consumers``.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from src.application.quality.model import check_result, evidence_ref

SCAN_QUALITY_CHECK_ID = "DQ-OM-SCAN-001"
SCAN_MIN_EVALUATED_CONTRACTS = 10
SCAN_UNRESOLVED_WARN_RATIO = 0.30
SCAN_UNRESOLVED_FAIL_RATIO = 0.60
SCAN_SPIKE_DELTA_WARN = 0.25


def _valid_stats(stats: Any) -> Mapping[str, Any] | None:
    if not isinstance(stats, Mapping):
        return None
    evaluated = stats.get("evaluated_contract_count")
    unresolved = stats.get("evidence_unavailable_count")
    if (
        isinstance(evaluated, bool)
        or not isinstance(evaluated, int)
        or evaluated <= 0
        or isinstance(unresolved, bool)
        or not isinstance(unresolved, int)
        or unresolved < 0
        or unresolved > evaluated
    ):
        return None
    return stats


def build_scan_quality_check(
    *,
    snapshot: Mapping[str, Any] | None,
    account: str,
    market: str,
    observed_at_utc: str,
    historical_stats: Sequence[Mapping[str, Any]] = (),
    min_evaluated_contracts: int = SCAN_MIN_EVALUATED_CONTRACTS,
    warn_ratio: float = SCAN_UNRESOLVED_WARN_RATIO,
    fail_ratio: float = SCAN_UNRESOLVED_FAIL_RATIO,
    spike_delta: float = SCAN_SPIKE_DELTA_WARN,
) -> dict[str, Any]:
    """Evaluate single-scan evidence unavailability rate as an observational quality check."""
    scope = {"account": account, "market": market, "source": "opening-candidate-scan"}
    if not isinstance(snapshot, Mapping):
        return check_result(
            check_id=SCAN_QUALITY_CHECK_ID,
            status="unknown",
            severity="info",
            scope=scope,
            observed_at_utc=observed_at_utc,
            reason_code="SCAN_EVIDENCE_STATS_UNAVAILABLE",
            message="Opening candidate snapshot is unavailable for scan quality evaluation.",
        )
    if str(snapshot.get("opening_status") or "").strip().lower() == "market_closed":
        return check_result(
            check_id=SCAN_QUALITY_CHECK_ID,
            status="unknown",
            severity="info",
            scope={**scope, "run_id": snapshot.get("run_id")},
            observed_at_utc=observed_at_utc,
            reason_code="SCAN_MARKET_CLOSED",
            message="Opening scan occurred while market was closed; anomaly rate not evaluated.",
        )
    stats = _valid_stats(snapshot.get("scan_evidence_stats"))
    if stats is None:
        return check_result(
            check_id=SCAN_QUALITY_CHECK_ID,
            status="unknown",
            severity="info",
            scope={**scope, "run_id": snapshot.get("run_id")},
            observed_at_utc=observed_at_utc,
            reason_code="SCAN_EVIDENCE_STATS_MISSING_OR_ZERO",
            message="Scan evidence statistics are missing or have zero evaluated contracts.",
        )

    evaluated = int(stats["evaluated_contract_count"])
    unresolved = int(stats["evidence_unavailable_count"])
    diagnostic_gap = int(stats.get("diagnostic_evidence_gap_count") or 0)
    unresolved_ratio = round(unresolved / evaluated, 6)
    diagnostic_gap_ratio = round(diagnostic_gap / evaluated, 6)

    prior_ratios: list[float] = []
    for item in historical_stats:
        valid = _valid_stats(item)
        if valid is None:
            continue
        if (
            str(valid.get("account") or "").strip().lower() != account.strip().lower()
            or str(valid.get("market") or "").strip().upper() != market.strip().upper()
        ):
            continue
        prior_eval = int(valid["evaluated_contract_count"])
        if prior_eval >= min_evaluated_contracts:
            prior_ratios.append(int(valid["evidence_unavailable_count"]) / prior_eval)
    baseline_mean = (
        round(sum(prior_ratios) / len(prior_ratios), 6) if prior_ratios else None
    )
    spike_exceeded = (
        baseline_mean is not None
        and evaluated >= min_evaluated_contracts
        and (unresolved_ratio - baseline_mean) > spike_delta
    )

    if evaluated < min_evaluated_contracts:
        status = "unknown"
        severity = "info"
        reason_code = "SCAN_SAMPLE_TOO_SMALL"
        message = f"Evaluated contract count ({evaluated}) is below minimum threshold ({min_evaluated_contracts})."
    elif unresolved_ratio >= fail_ratio:
        status = "fail"
        severity = "warning"
        reason_code = "SCAN_UNAVAILABLE_RATE_CRITICAL"
        message = f"Scan eligibility-unresolved ratio ({unresolved_ratio:.1%}) reached critical threshold."
    elif unresolved_ratio >= warn_ratio or spike_exceeded:
        status = "warn"
        severity = "warning"
        reason_code = (
            "SCAN_UNAVAILABLE_RATE_SPIKE"
            if spike_exceeded and unresolved_ratio < warn_ratio
            else "SCAN_UNAVAILABLE_RATE_ELEVATED"
        )
        message = f"Scan eligibility-unresolved ratio ({unresolved_ratio:.1%}) is elevated."
    else:
        status = "pass"
        severity = "info"
        reason_code = "SCAN_EVIDENCE_HEALTHY"
        message = f"Scan eligibility-unresolved ratio ({unresolved_ratio:.1%}) is within normal range."

    observed = {
        "run_id": stats.get("run_id") or snapshot.get("run_id"),
        "account_config_sha256": stats.get("account_config_sha256"),
        "evaluated_contract_count": evaluated,
        "evidence_unavailable_count": unresolved,
        "diagnostic_evidence_gap_count": diagnostic_gap,
        "eligibility_unresolved_ratio": unresolved_ratio,
        "diagnostic_gap_ratio": diagnostic_gap_ratio,
        "baseline_unresolved_ratio_mean": baseline_mean,
        "baseline_sample_count": len(prior_ratios),
        "unavailable_by_reason": dict(stats.get("unavailable_by_reason") or {}),
    }
    ev = evidence_ref(
        kind="opening-scan-evidence-stats",
        observed_at_utc=observed_at_utc,
        value=observed,
        artifact_ref=f"om-evidence:scan-stats:{account}:{market}:{observed['run_id'] or 'unknown'}",
    )
    return check_result(
        check_id=SCAN_QUALITY_CHECK_ID,
        status=status,
        severity=severity,
        scope={**scope, "run_id": observed["run_id"]},
        observed_at_utc=observed_at_utc,
        reason_code=reason_code,
        message=message,
        observed=observed,
        thresholds={
            "min_evaluated_contracts": min_evaluated_contracts,
            "warn_ratio": warn_ratio,
            "fail_ratio": fail_ratio,
            "spike_delta": spike_delta,
        },
        evidence_refs=[ev],
        extensions={"observational_only": True},
    )
