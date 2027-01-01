from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from domain.domain.incidents import sanitize_unit_name
from src.application.quality.intake_checks import trade_intake_runtime_evidence_available
from src.application.quality.model import check_result, evidence_ref
from src.application.payload_helpers import parse_utc as _parse_utc
from src.application.service_deploy import RETIRED_AUTO_UPGRADE_UNITS, managed_systemd_unit_role
from src.application.trades.listener_status import (
    NONWORKING_LISTENER_STATUSES, attribution_observation_health, DEFAULT_LISTENER_HEARTBEAT_SECONDS,
)

_NORMALLY_INACTIVE_UNIT_ROLES = frozenset(
    {"timer_triggered", "on_failure_oneshot", "boot_oneshot"}
)


def build_runtime_checks(
    *,
    runtime_statuses: list[dict[str, Any]],
    observed_at_utc: str,
    now: datetime,
    heartbeat_expected_seconds: int = DEFAULT_LISTENER_HEARTBEAT_SECONDS,
    runtime_status_errors: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    service_rows: list[tuple[dict[str, Any], str]] = []
    timer_rows: list[dict[str, Any]] = []
    paused_units: set[str] = set()
    missing_expected_timers: set[str] = set()
    retired_intent_timers: set[str] = set()
    manual_review = False
    for item in runtime_statuses:
        profile = item.get("service_profile") if isinstance(item.get("service_profile"), dict) else {}
        provider = str(profile.get("provider") or profile.get("service_provider") or "").strip().lower()
        manual_review = manual_review or bool(profile.get("manual_review_required"))
        raw_paused = profile.get("paused_units")
        if isinstance(raw_paused, list):
            paused_units.update(str(unit).strip() for unit in raw_paused if str(unit or "").strip())
        if profile.get("has_retired_auto_upgrade") is True or isinstance(profile.get("auto_upgrade"), dict):
            retired_intent_timers.add("options-monitor-upgrade.timer")
        profile_timer_names: set[str] = set()
        for row in profile.get("services") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()
            if name.endswith(".timer"):
                timer_rows.append(row)
                profile_timer_names.add(name)
            else:
                service_rows.append((row, provider))
        if provider == "systemd" and isinstance(profile.get("markets"), list):
            markets = [str(m).strip().lower() for m in profile["markets"] if str(m).strip().lower() in {"us", "hk"}]
            if markets:
                expected_timers = {"options-monitor-projection-verify.timer"}
                for m in markets:
                    expected_timers.add(f"options-monitor-tick-{m}.timer")
                    expected_timers.add(f"options-monitor-auto-close-{m}.timer")
                missing_expected_timers.update(expected_timers - profile_timer_names)

    inactive_oneshot_rows = [
        row
        for row, provider in service_rows
        if _is_normally_inactive_oneshot_service(row, provider=provider)
    ]
    service_statuses = {
        _effective_service_status(row, provider=provider)
        for row, provider in service_rows
    }
    inactive_services = sorted(
        {
            safe_name
            for row, provider in service_rows
            if _effective_service_status(row, provider=provider) == "warn"
            for safe_name in (sanitize_unit_name(row.get("name")),)
            if safe_name is not None
        }
    )
    if service_rows and service_statuses == {"ok"} and not manual_review:
        service_status, service_reason, service_message = (
            "pass",
            "OM_SERVICES_ACTIVE",
            "Configured OM services are active.",
        )
    elif service_rows and "warn" in service_statuses:
        service_status, service_reason, service_message = (
            "fail",
            "OM_SERVICE_INACTIVE",
            "At least one configured OM service is inactive or failed.",
        )
    else:
        service_status, service_reason, service_message = (
            "unknown",
            "OM_SERVICE_STATUS_UNAVAILABLE",
            "OM service activity cannot be proven from checked service evidence.",
        )
    checks.append(
        check_result(
            check_id="RT-OM-001",
            status=service_status,
            scope={"source": "service-profile"},
            observed_at_utc=observed_at_utc,
            reason_code=service_reason,
            message=service_message,
            observed={
                "service_count": len(service_rows),
                **({"manual_review_required": True} if manual_review else {}),
                "statuses": sorted(service_statuses),
                "normally_inactive_oneshot_service_count": len(inactive_oneshot_rows),
                **({"inactive_services": inactive_services} if inactive_services else {}),
            },
            expected={"statuses": ["ok"]},
            evidence_refs=[],
        )
    )

    source_rows: list[dict[str, Any]] = []
    intake_enabled = False
    unavailable_markets = [
        str(error.get("config_key") or "").strip().lower() or None
        for error in runtime_status_errors or []
    ]
    for item in runtime_statuses:
        if not trade_intake_runtime_evidence_available(item):
            config = item.get("config") if isinstance(item.get("config"), dict) else {}
            unavailable_markets.append(str(config.get("config_key") or "").strip().lower() or None)
            continue
        intake = item.get("trade_intake") if isinstance(item.get("trade_intake"), dict) else {}
        if not bool(intake.get("enabled")):
            continue
        intake_enabled = True
        source_rows.extend(
            row
            for row in intake.get("sources") or []
            if isinstance(row, dict) and bool(row.get("enabled"))
        )
    if not runtime_statuses and not unavailable_markets:
        unavailable_markets.append(None)
    for market in unavailable_markets:
        checks.append(
            check_result(
                check_id="RT-OM-002",
                status="unknown",
                scope={"market": market, "source": "trade-intake"},
                observed_at_utc=observed_at_utc,
                reason_code="LISTENER_RUNTIME_UNAVAILABLE",
                message="Trade intake listener runtime configuration evidence is unavailable.",
                evidence_refs=[],
            )
        )
    if not intake_enabled and not unavailable_markets:
        checks.append(
            check_result(
                check_id="RT-OM-002",
                status="pass",
                scope={"source": "trade-intake"},
                observed_at_utc=observed_at_utc,
                reason_code="LISTENER_NOT_APPLICABLE",
                message="Trade intake is disabled for the selected runtime configs.",
                evidence_refs=[],
            )
        )
    elif intake_enabled and not source_rows:
        checks.append(
            check_result(
                check_id="RT-OM-002",
                status="unknown",
                scope={"source": "trade-intake"},
                observed_at_utc=observed_at_utc,
                reason_code="LISTENER_EVIDENCE_MISSING",
                message="No trade listener evidence is available.",
                evidence_refs=[],
            )
        )
    # HK/US runtime reads can refer to the same source status artifact. Keep
    # separate instances separate, and do not count one source twice.
    def heartbeat_severity(summary: dict[str, Any]) -> tuple[int, float]:
        instant = _parse_utc(summary.get("last_heartbeat_utc"))
        if instant is None:
            return (2, 0)
        age = (now.astimezone(timezone.utc) - instant).total_seconds()
        return (3 if age > heartbeat_expected_seconds * 5 else
                1 if age > heartbeat_expected_seconds * 2 else 0, age)

    unique_sources: dict[tuple[Any, ...], dict[str, Any]] = {}
    for index, row in enumerate(source_rows):
        identity = row.get("runtime_identity")
        key = (identity, row.get("id"), row.get("account")) if identity else (index,)
        if key in unique_sources:
            existing = unique_sources[key]
            existing_summary = existing["summary"]
            other = row.get("summary") or {}
            observations = list(existing_summary.get("attribution_observations", []))
            for observation in other.get("attribution_observations", []):
                if observation not in observations:
                    observations.append(observation)
            existing_summary["attribution_observations"] = observations
            if heartbeat_severity(other) > heartbeat_severity(existing_summary):
                existing_summary["last_heartbeat_utc"] = other.get("last_heartbeat_utc")
            # A later read cannot silently erase an observed listener failure.
            other_status = str(other.get("listener_status") or "").strip().lower()
            if other_status in NONWORKING_LISTENER_STATUSES | {"failed"}:
                existing_summary["listener_status"] = other_status
        else:
            unique_sources[key] = {**row, "summary": dict(row.get("summary") or {})}
    for row in unique_sources.values():
        summary = row.get("summary") if isinstance(row.get("summary"), dict) else {}
        heartbeat = _parse_utc(summary.get("last_heartbeat_utc"))
        age = (now.astimezone(timezone.utc) - heartbeat).total_seconds() if heartbeat else None
        listener_status = str(summary.get("listener_status") or "").strip().lower()
        if age is None:
            status, reason, message = "unknown", "LISTENER_HEARTBEAT_MISSING", "Listener heartbeat is missing."
        elif age <= heartbeat_expected_seconds * 2:
            if listener_status in NONWORKING_LISTENER_STATUSES or listener_status == "failed":
                status, reason, message = (
                    "warn", "LISTENER_NOT_WORKING",
                    f"Trade intake listener reports nonworking status: {listener_status}.",
                )
            else:
                status, reason, message = "pass", "LISTENER_HEARTBEAT_FRESH", "Trade intake heartbeat is fresh."
                observation_health = attribution_observation_health(
                    summary.get("attribution_observations", []), now=now,
                    max_age_seconds=heartbeat_expected_seconds * 2)
                if observation_health != "pass":
                    status = observation_health
                    reason = "ATTRIBUTION_OBSERVATION_UNAVAILABLE" if status == "warn" else "ATTRIBUTION_OBSERVATION_UNKNOWN"
                    message = "Listener heartbeat is fresh but trade attribution observation is unavailable or unverified."
        elif age <= heartbeat_expected_seconds * 5:
            status, reason, message = "warn", "LISTENER_HEARTBEAT_DELAYED", "Trade intake heartbeat is delayed."
        else:
            status, reason, message = "fail", "LISTENER_HEARTBEAT_STALE", "Trade intake heartbeat is stale."
        evidence = evidence_ref(
            kind="listener-heartbeat",
            observed_at_utc=heartbeat.isoformat().replace("+00:00", "Z") if heartbeat else observed_at_utc,
            value={
                "source": row.get("id"),
                "listener_status": listener_status or None,
                "heartbeat_age_seconds": age,
                "attribution_observations": summary.get("attribution_observations", []),
            },
            artifact_ref=f"om-evidence:listener:{str(row.get('id') or 'unknown')}",
        )
        checks.append(
            check_result(
                check_id="RT-OM-002",
                status=status,
                scope={"account": row.get("account"), "source": str(row.get("id") or "trade-intake")},
                observed_at_utc=observed_at_utc,
                reason_code=reason,
                message=message,
                observed={"heartbeat_age_seconds": age, "listener_status": listener_status or None,
                          "attribution_observations": summary.get("attribution_observations", [])},
                thresholds={
                    "healthy_max_seconds": heartbeat_expected_seconds * 2,
                    "unhealthy_after_seconds": heartbeat_expected_seconds * 5,
                },
                evidence_refs=[evidence],
            )
        )

    timer_statuses: set[str] = set()
    failed_timers: set[str] = set()
    inactive_timers: set[str] = set()
    intent_conflict_timers: set[str] = set(retired_intent_timers) | set(missing_expected_timers)
    transient_timers: set[str] = set()
    paused_timers: set[str] = set()
    unobserved_timers: set[str] = set()
    has_failed_timer = False
    has_inactive_timer = False
    has_intent_conflict = bool(intent_conflict_timers)
    has_transient_timer = False
    has_paused_timer = False
    has_unobserved_timer = False
    for item in timer_rows:
        raw_name = str(item.get("name") or "").strip()
        safe_name = sanitize_unit_name(raw_name)
        raw_status = str(item.get("status") or "").strip().lower()
        timer_state = str(item.get("timer_state") or "").strip().lower()
        active_state = str(item.get("active_state") or item.get("stdout") or "").strip().lower()
        unit_file_state = str(item.get("unit_file_state") or "").strip().lower()
        disabled_file = unit_file_state in {"disabled", "masked", "masked-runtime"}
        if raw_status:
            timer_statuses.add(raw_status)
        if raw_name in RETIRED_AUTO_UPGRADE_UNITS:
            has_intent_conflict = True
            if safe_name is not None:
                intent_conflict_timers.add(safe_name)
            continue
        if timer_state == "failed" or active_state == "failed":
            has_failed_timer = True
            if safe_name is not None:
                failed_timers.add(safe_name)
        elif raw_name in paused_units and (
            timer_state == "active"
            or active_state in {"active", "activating", "reloading", "refreshing"}
            or unit_file_state in {"enabled", "enabled-runtime"}
            or raw_status == "ok"
        ):
            # Explicitly paused timer is still enabled or running -> intent conflict.
            has_intent_conflict = True
            if safe_name is not None:
                intent_conflict_timers.add(safe_name)
        elif timer_state == "intent_conflict" or (
            disabled_file and active_state in {"active", "activating", "reloading", "refreshing"}
        ):
            has_intent_conflict = True
            if safe_name is not None:
                intent_conflict_timers.add(safe_name)
        elif (
            timer_state == "unobserved"
            or raw_status == "unknown"
            or active_state == "unknown"
            or unit_file_state == "unknown"
            or (("active_state" in item or "timer_state" in item) and not unit_file_state)
        ):
            has_unobserved_timer = True
            if safe_name is not None:
                unobserved_timers.add(safe_name)
        elif timer_state == "transient" or raw_status == "transient" or (
            active_state in {"activating", "reloading", "refreshing", "deactivating"} and not disabled_file
        ):
            has_transient_timer = True
            if safe_name is not None:
                transient_timers.add(safe_name)
        elif timer_state == "inactive" or active_state == "inactive" or raw_status == "warn":
            if raw_name in paused_units and disabled_file and active_state == "inactive":
                has_paused_timer = True
                if safe_name is not None:
                    paused_timers.add(safe_name)
            else:
                has_inactive_timer = True
                if safe_name is not None:
                    inactive_timers.add(safe_name)
        elif timer_state == "active" or raw_status == "ok":
            pass
        else:
            has_unobserved_timer = True
            if safe_name is not None:
                unobserved_timers.add(safe_name)

    sorted_failed = sorted(failed_timers)
    sorted_inactive = sorted(inactive_timers)
    sorted_intent_conflict = sorted(intent_conflict_timers)
    sorted_missing_expected = sorted(missing_expected_timers)
    sorted_transient = sorted(transient_timers)
    sorted_paused = sorted(paused_timers)
    sorted_unobserved = sorted(unobserved_timers)
    if has_failed_timer:
        timer_status, timer_reason, timer_message = (
            "fail",
            "TIMER_FAILED",
            "At least one configured OM timer has failed.",
        )
    elif has_inactive_timer:
        timer_status, timer_reason, timer_message = (
            "fail",
            "TIMER_INACTIVE",
            "At least one configured OM timer is inactive.",
        )
    elif has_intent_conflict:
        timer_status, timer_reason, timer_message = (
            "warn",
            "TIMER_INTENT_CONFLICT",
            "Configured timer intent conflicts with observed unit or profile state.",
        )
    elif has_unobserved_timer or not timer_rows:
        timer_status, timer_reason, timer_message = (
            "unknown",
            "TIMER_STATUS_UNAVAILABLE",
            "Host timer activity cannot be proven from checked service evidence.",
        )
    elif has_transient_timer:
        timer_status, timer_reason, timer_message = (
            "warn",
            "TIMER_TRANSITIONING",
            "At least one configured OM timer is in a transient state.",
        )
    elif has_paused_timer:
        timer_status, timer_reason, timer_message = (
            "warn",
            "TIMER_PAUSED",
            "At least one configured OM timer is explicitly paused.",
        )
    else:
        timer_status, timer_reason, timer_message = (
            "pass",
            "TIMERS_ACTIVE",
            "Configured OM timers are active.",
        )
    checks.append(
        check_result(
            check_id="RT-OM-003",
            status=timer_status,
            scope={"source": "service-profile"},
            observed_at_utc=observed_at_utc,
            reason_code=timer_reason,
            message=timer_message,
            observed={
                "timer_count": len(timer_rows),
                "statuses": sorted(timer_statuses),
                **({"failed_timers": sorted_failed} if sorted_failed else {}),
                **({"inactive_timers": sorted_inactive} if sorted_inactive else {}),
                **({"intent_conflict_timers": sorted_intent_conflict} if sorted_intent_conflict else {}),
                **({"missing_expected_timers": sorted_missing_expected} if sorted_missing_expected else {}),
                **({"transient_timers": sorted_transient} if sorted_transient else {}),
                **({"paused_timers": sorted_paused} if sorted_paused else {}),
                **({"unobserved_timers": sorted_unobserved} if sorted_unobserved else {}),
            },
            expected={"statuses": ["ok"]},
            evidence_refs=[],
        )
    )
    for item in runtime_statuses:
        tick = item.get("tick_health") if isinstance(item.get("tick_health"), dict) else {}
        status = str(tick.get("status") or "unknown")
        reason = str(tick.get("reason_code") or "TICK_EVIDENCE_MISSING")
        checks.append(
            check_result(
                check_id="RT-OM-005",
                status="pass" if status == "ok" else "fail" if status in {"failed", "evidence_incomplete"} else "unknown",
                scope={"market": tick.get("market"), "source": "tick-cron"},
                observed_at_utc=observed_at_utc,
                reason_code=reason,
                message=f"Scheduled Tick state: {status}.",
                observed={"status": status, "run_id": tick.get("run_id")},
                expected={"status": "ok"},
                evidence_refs=[],
            )
        )
    return checks


def _has_systemd_probe_evidence(row: dict[str, Any], *, provider: str = "") -> bool:
    name = str(row.get("name") or "").strip()
    if not name.endswith(".service"):
        return False
    if provider and provider != "systemd":
        return False
    return provider == "systemd" or any(
        key in row for key in ("stdout", "command", "result", "exec_main_status")
    )


def _is_normally_inactive_oneshot_service(
    row: dict[str, Any],
    *,
    provider: str = "",
) -> bool:
    name = str(row.get("name") or "").strip()
    if not name.endswith(".service"):
        return False
    if provider and provider != "systemd":
        return False
    if managed_systemd_unit_role(name) not in _NORMALLY_INACTIVE_UNIT_ROLES:
        return False
    if str(row.get("status") or "").strip().lower() != "warn":
        return False
    raw_stdout = row.get("stdout")
    if not isinstance(raw_stdout, str) or raw_stdout.strip() not in {"activating", "inactive"}:
        return False
    raw_result = row.get("result")
    if not isinstance(raw_result, str) or raw_result.strip() != "success":
        return False
    raw_exec_status = row.get("exec_main_status")
    if not isinstance(raw_exec_status, str) or raw_exec_status.strip() != "0":
        return False
    return True


def _effective_service_status(row: dict[str, Any], *, provider: str = "") -> str:
    if _is_normally_inactive_oneshot_service(row, provider=provider):
        return "ok"
    raw_status = str(row.get("status") or "").strip().lower()
    if raw_status == "ok" and _has_systemd_probe_evidence(row, provider=provider):
        raw_result = row.get("result")
        unit_result = raw_result.strip() if isinstance(raw_result, str) else ""
        raw_exec_status = row.get("exec_main_status")
        exec_main_status = raw_exec_status.strip() if isinstance(raw_exec_status, str) else ""
        if not unit_result:
            return "unknown"
        if unit_result != "success":
            return "warn"
        if exec_main_status and exec_main_status != "0":
            return "warn"
    return raw_status


def runtime_verdict(checks: list[dict[str, Any]]) -> str:
    statuses = {str(item.get("status") or "") for item in checks}
    if "fail" in statuses:
        return "unhealthy"
    if "unknown" in statuses:
        return "unknown"
    if "warn" in statuses:
        return "degraded"
    return "healthy"


__all__ = ["build_runtime_checks", "runtime_verdict"]
