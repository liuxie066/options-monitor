from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, cast

from src.application.agent_tool_contracts import AgentToolError
from src.application.channels.status import build_channel_status
from src.application.environment_status import build_effective_env_with_status
from src.application.wheel.runtime_readiness import build_wheel_activation_readiness
from src.application.ledger.api import ledger_store_payload
from src.application.release_target import compare_versions
from src.application.runtime_config_freshness import (
    GENERATED_KEY,
    check_runtime_config_freshness,
    check_runtime_config_identity,
    infer_runtime_config_market,
)
from src.application.runtime_config_paths import resolve_data_config_ref
from src.application.runtime_trigger_context import build_trigger_context
from src.application.service_deploy import (
    GROUP_QUERY_REVIEW, _service_status_read_scope, _systemd_properties,
    has_group_query_deployment, service_status_from_profile,
)
from src.application.service_drift import service_drift_status
from src.application.notification_delivery_route import resolve_notification_delivery_route
from src.application.system_alerts import system_alert_delivery_status
from src.application.llm_provider_registry import provider_requires_api_key
from src.application.secret_store import SecretError, resolve_secret_status
from src.application.secret_store.runtime import _secret_status_read_scope
from src.application.trades.account_mapping import resolve_trade_intake_config
from src.application.trades.state import normalize_trade_intake_state_payload
from src.application.trades.listener_status import (
    attribution_observations, attribution_observation_health, DEFAULT_LISTENER_HEARTBEAT_SECONDS,
)
from src.application.trades.state_reconcile import (
    TradeIntakePreviewObservation,
    preview_trade_intake_reconciliation_from_sqlite,
    trade_intake_preview_observation,
    trade_intake_preview_read_scope,
)
from src.application.payload_helpers import as_dict as _dict
from src.application.payload_helpers import nested as _nested
from src.application.payload_helpers import parse_utc as _parse_utc


PROFILE_PATH_KEYS = ("report_dir", "state_dir", "shared_state_dir", "accounts_root", "runs_root")
TRADE_INTAKE_STATE_COUNT_KEYS = (
    "processed_count", "failed_count", "unresolved_count", "pending_count",
    "receipt_count", "receipt_confirmed_count", "receipt_failed_count",
)
PROFILE_TRIGGER_KEYS = (
    "trigger_source",
    "trigger_job_id",
    "trigger_job_name",
    "trigger_schedule",
    "trigger_timezone",
    "delivery",
    "delivery_mode",
    "deliveryMode",
    "timeout_seconds",
    "timeoutSeconds",
)
SERVICE_INJECTED_ENV_SENTINELS = (
    "DEEPSEEK_API_KEY",
    "MOONSHOT_API_KEY",
    "KIMI_API_KEY",
    "OM_LLM_API_KEY",
    "OM_FEISHU_APP_ID",
    "OM_FEISHU_APP_SECRET",
    "OM_FEISHU_BOT_APP_ID",
    "OM_FEISHU_BOT_APP_SECRET",
    "OM_INBOUND_OPERATION_HMAC_KEY",
)


def _resolve_under_base(value: Any, *, base: Path, default: Path) -> Path:
    raw = str(value or "").strip()
    if not raw:
        return default.resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    return path


def _relative_path(path: Path, *, base: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(base.resolve()).as_posix()
    except ValueError:
        name = resolved.name
        return f".../{name}" if name else "..."


def _is_env_file_nonblocking_warning(message: str) -> bool:
    return message.startswith("env file not found:") or (
        message.startswith("failed to read env file:") and "Permission denied" in message
    )


def _has_service_injected_env(effective_env: Any) -> bool:
    if str(effective_env.get("OM_SECRET_BACKEND") or "").strip().lower() == "systemd":
        return True
    for key in SERVICE_INJECTED_ENV_SENTINELS:
        value = str(effective_env.get(key) or "").strip()
        source = effective_env.source_of(key)
        if value and source is not None and source.source == "process_env":
            return True
    return False


def _runtime_status_env_file_warnings(effective_env: Any) -> list[str]:
    items = [str(item) for item in effective_env.warnings]
    if not items or not _has_service_injected_env(effective_env):
        return items
    return [item for item in items if not _is_env_file_nonblocking_warning(item)]


def _mtime_utc(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()


def _file_info(path: Path, *, base: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "path": _relative_path(path, base=base),
        "exists": path.exists(),
    }
    if not path.exists():
        return out
    try:
        stat = path.stat()
    except Exception as exc:
        out["read_error"] = f"{type(exc).__name__}: {exc}"
        return out
    out["size_bytes"] = int(stat.st_size)
    out["mtime_utc"] = _mtime_utc(path)
    out["is_file"] = path.is_file()
    return out


def _json_file_info(path: Path, *, base: Path, read_json_object_or_empty: Callable[[Path], dict[str, Any]]) -> dict[str, Any]:
    out = _file_info(path, base=base)
    if not out.get("exists") or not out.get("is_file", False):
        return out
    payload = read_json_object_or_empty(path)
    if payload:
        out["json"] = payload
    else:
        out["json"] = {}
    return out


def _path_from_config(value: Any, *, base: Path) -> Path:
    path = Path(str(value or ""))
    if not path.is_absolute():
        path = (base / path).resolve()
    return path


def _trade_intake_state_info(path: Path, *, base: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"path": _relative_path(path, base=base)}
    try:
        out.update(_file_info(path, base=base))
        if not out.get("exists"):
            path.lstat()
            return {**out, "read_status": "unreadable"}
        if not out.get("is_file"):
            return {**out, "read_status": "unreadable"}
        out["json"] = {}
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        try:
            path.lstat()
        except FileNotFoundError:
            return {**out, "read_status": "missing"}
        except OSError as stat_exc:
            return {**out, "read_status": "unreadable", "read_error": str(stat_exc)}
        return {**out, "read_status": "unreadable", "read_error": str(exc)}
    except UnicodeError as exc:
        return {**out, "read_status": "invalid", "read_error": str(exc)}
    except OSError as exc:
        return {**out, "read_status": "unreadable", "read_error": str(exc)}
    try:
        raw = json.loads(text)
        out["json"] = raw if isinstance(raw, dict) else {}
        normalize_trade_intake_state_payload(raw, path=path)
    except ValueError as exc:
        return {**out, "read_status": "invalid", "read_error": str(exc)}
    return {**out, "read_status": "available"}


def _trade_intake_state_availability(sources: list[dict[str, Any]]) -> dict[str, Any]:
    # Disabled sources still contribute history, unless the state is genuinely absent.
    required = [
        item for item in sources
        if item.get("enabled") or _dict(item.get("state")).get("read_status") != "missing"
    ]
    available = sum(_dict(item.get("state")).get("read_status") == "available" for item in required)
    return {
        "state_counts_complete": available == len(required),
        "state_availability": (
            "not_required" if not required else "available" if available == len(required)
            else "partial" if available else "unavailable"
        ),
    }


def _trade_intake_summary(state_json: dict[str, Any], status_json: dict[str, Any], *,
                          accounts: list[str] | None = None, source: str | None = None,
                          market: str | None = None) -> dict[str, Any]:
    processed_raw = state_json.get("processed_deal_ids")
    failed_raw = state_json.get("failed_deal_ids")
    unresolved_raw = state_json.get("unresolved_deal_ids")
    processed: dict[str, Any] = processed_raw if isinstance(processed_raw, dict) else {}
    failed: dict[str, Any] = failed_raw if isinstance(failed_raw, dict) else {}
    unresolved: dict[str, Any] = unresolved_raw if isinstance(unresolved_raw, dict) else {}
    fee_sync_raw = status_json.get("last_fee_sync")
    fee_sync: dict[str, Any] = fee_sync_raw if isinstance(fee_sync_raw, dict) else {}
    receipt_items: list[dict[str, Any]] = []
    for bucket in (processed, failed, unresolved):
        for item in bucket.values():
            receipt = item.get("receipt") if isinstance(item, dict) else None
            if isinstance(receipt, dict):
                receipt_items.append(receipt)
    return {
        "attribution_observations": attribution_observations(status_json, accounts=accounts or [], source=source, market=market),
        "listener_status": status_json.get("status"),
        "listener_stage": status_json.get("stage"),
        "identity_review_required": int(
            _dict(status_json.get("inbox")).get("identity_needs_review_count") or 0
        ) > 0,
        "last_heartbeat_utc": status_json.get("last_heartbeat_utc"),
        "last_push_received_utc": status_json.get("last_push_received_utc"),
        "last_push_deal_id": status_json.get("last_push_deal_id"),
        "last_backfill_check_utc": status_json.get("last_backfill_check_utc"),
        "last_backfill_window_start_utc": status_json.get("last_backfill_window_start_utc"),
        "last_backfill_window_end_utc": status_json.get("last_backfill_window_end_utc"),
        "last_backfill_deal_count": status_json.get("last_backfill_deal_count"),
        "last_backfill_applied_count": status_json.get("last_backfill_applied_count"),
        "last_backfill_skipped_duplicate_count": status_json.get("last_backfill_skipped_duplicate_count"),
        "last_backfill_failed_count": status_json.get("last_backfill_failed_count"),
        "last_backfill_unresolved_count": status_json.get("last_backfill_unresolved_count"),
        "missed_push_backfill_count": status_json.get("missed_push_backfill_count"),
        "last_backfill_error": status_json.get("last_backfill_error"),
        "last_deal_result": status_json.get("last_deal_result"),
        "last_backfill_result": status_json.get("last_backfill_result"),
        "last_receipt_result": status_json.get("last_receipt_result"),
        "last_fee_attempted_at_ms": fee_sync.get("attempted_at_ms"),
        "fee_actual_count": fee_sync.get("actual_count"),
        "fee_already_actual_count": fee_sync.get("already_actual_count"),
        "fee_pending_count": fee_sync.get("pending_count"),
        "fee_failed_count": fee_sync.get("failed_count"),
        "fee_failed_source_count": int(
            int(fee_sync.get("failed_count") or 0) > 0
        ),
        "last_fee_error": fee_sync.get("last_error"),
        "last_fee_error_type": fee_sync.get("last_error_type"),
        "processed_count": len(processed),
        "failed_count": len(failed),
        "unresolved_count": len(unresolved),
        "pending_count": len(failed) + len(unresolved),
        "receipt_count": len(receipt_items),
        "receipt_confirmed_count": sum(1 for item in receipt_items if bool(item.get("delivery_confirmed"))),
        "receipt_failed_count": sum(
            1 for item in receipt_items
            if str(item.get("status") or "") in {"failed", "unconfirmed", "unresolved"}
            or item.get("reason") == "skipped_no_route"
        ),
    }


def _trade_intake_reconciliation_summary(
    *,
    state_path: Path,
    ledger_store: dict[str, Any],
    audit_path: Path | None = None,
    observation: TradeIntakePreviewObservation | None = None,
) -> dict[str, Any]:
    sqlite_path_raw = ledger_store.get("sqlite_path")
    if sqlite_path_raw in (None, ""):
        return {
            "reconciliation_preview_available": False,
            "reconciliation_preview_reason": "ledger_sqlite_path_unavailable",
            "terminal_evidence_found": False,
            "terminal_evidence_count": 0,
            "delegated_lifecycle_pending_count": 0,
            "delegated_lifecycle_pending_deal_ids": [],
            "stale_state_count": 0,
        }
    try:
        kwargs: dict[str, Any] = {
            "state_path": state_path,
            "sqlite_path": Path(str(sqlite_path_raw)).expanduser(),
        }
        if audit_path is not None:
            kwargs["audit_path"] = audit_path
        if observation is not None:
            kwargs["_observation"] = observation
        preview = preview_trade_intake_reconciliation_from_sqlite(**kwargs)
    except Exception as exc:
        return {
            "reconciliation_preview_available": False,
            "reconciliation_preview_reason": f"{type(exc).__name__}: {exc}",
            "terminal_evidence_found": False,
            "terminal_evidence_count": 0,
            "delegated_lifecycle_pending_count": 0,
            "delegated_lifecycle_pending_deal_ids": [],
            "stale_state_count": 0,
        }
    delegated_lifecycle_pending_deal_ids = sorted(
        {
            str(item).strip()
            for item in preview.get("delegated_lifecycle_pending_deal_ids") or []
            if str(item).strip()
        }
    )
    return {
        "reconciliation_preview_available": bool(preview.get("available")),
        "reconciliation_preview_reason": preview.get("reason"),
        "terminal_evidence_found": bool(preview.get("terminal_evidence_found")),
        "terminal_evidence_count": int(preview.get("terminal_evidence_count") or 0),
        "ignored_non_option_count": int(preview.get("ignored_non_option_count") or 0),
        "delegated_lifecycle_pending_count": len(
            delegated_lifecycle_pending_deal_ids
        ),
        "delegated_lifecycle_pending_deal_ids": (
            delegated_lifecycle_pending_deal_ids
        ),
        "stale_state_count": int(preview.get("stale_state_count") or 0),
        "pending_after_reconcile_count": (
            int(preview.get("pending_after_reconcile_count") or 0)
            if preview.get("available")
            else None
        ),
        "actionable_pending_after_reconcile_count": (
            int(preview.get("actionable_pending_after_reconcile_count") or 0)
            if preview.get("available")
            else None
        ),
    }


def _trade_intake_audit_reconciliation_summary(
    *, state_path: Path, audit_path: Path, ledger_store: dict[str, Any],
    observation: TradeIntakePreviewObservation | None = None,
) -> dict[str, Any]:
    summary = _trade_intake_reconciliation_summary(
        state_path=state_path, audit_path=audit_path, ledger_store=ledger_store, observation=observation,
    )
    return {
        "available": summary["reconciliation_preview_available"],
        "reason": summary["reconciliation_preview_reason"],
        "pending_after_reconcile_count": summary.get("pending_after_reconcile_count"),
        "delegated_lifecycle_pending_deal_ids": summary["delegated_lifecycle_pending_deal_ids"],
    }


def _trade_intake_reconciliation_summaries(
    *, state_path: Path, audit_path: Path, ledger_store: dict[str, Any],
) -> dict[str, Any]:
    sqlite_path = ledger_store.get("sqlite_path")
    observation = (
        trade_intake_preview_observation(Path(str(sqlite_path)))
        if sqlite_path not in (None, "") else None
    )
    ordinary = _trade_intake_reconciliation_summary(
        state_path=state_path, ledger_store=ledger_store, observation=observation,
    )
    ordinary["audit_reconciliation"] = _trade_intake_audit_reconciliation_summary(
        state_path=state_path, audit_path=audit_path, ledger_store=ledger_store, observation=observation,
    )
    return ordinary


def _aggregate_trade_intake_summaries(summaries: list[dict[str, Any]]) -> dict[str, Any]:
    if not summaries:
        return {"listener_status": None}

    count_keys = (
        "processed_count",
        "failed_count",
        "unresolved_count",
        "pending_count",
        "receipt_count",
        "receipt_confirmed_count",
        "receipt_failed_count",
        "terminal_evidence_count",
        "ignored_non_option_count",
        "delegated_lifecycle_pending_count",
        "stale_state_count",
        "pending_after_reconcile_count",
        "actionable_pending_after_reconcile_count",
        "missed_push_backfill_count",
        "fee_actual_count",
        "fee_already_actual_count",
        "fee_pending_count",
        "fee_failed_count",
        "fee_failed_source_count",
    )
    consensus_keys = (
        "listener_stage",
        "reconciliation_preview_reason",
        "last_deal_result",
        "last_receipt_result",
    )
    statuses = [str(item.get("listener_status") or "").strip() for item in summaries if item.get("listener_status")]
    if not statuses:
        listener_status = None
    elif len(set(statuses)) == 1:
        listener_status = statuses[0]
    else:
        listener_status = "partial"

    out: dict[str, Any] = {
        "attribution_observations": [row for item in summaries for row in item.get("attribution_observations", [])],
        "listener_status": listener_status,
        "source_count": len(summaries),
        # Sources may share one canonical Inbox; do not sum its quarantine count.
        "identity_review_required": any(item.get("identity_review_required") for item in summaries),
        "reconciliation_preview_available": all(
            bool(item.get("reconciliation_preview_available"))
            for item in summaries
        ),
        "reconciliation_preview_available_source_count": sum(
            1
            for item in summaries
            if bool(item.get("reconciliation_preview_available"))
        ),
        "terminal_evidence_found": any(
            bool(item.get("terminal_evidence_found"))
            for item in summaries
        ),
        "delegated_lifecycle_pending_deal_ids": sorted(
            {
                str(deal_id).strip()
                for item in summaries
                for deal_id in item.get("delegated_lifecycle_pending_deal_ids") or []
                if str(deal_id).strip()
            }
        ),
    }
    for key in count_keys:
        out[key] = sum(int(item.get(key) or 0) for item in summaries)
    def consensus(values: list[Any]) -> Any:
        return values[0] if values and all(value == values[0] for value in values[1:]) else None

    for key in consensus_keys:
        values = [item.get(key) for item in summaries if item.get(key) not in (None, "")]
        out[key] = consensus(values)
    for timestamp_key, fields in (
        ("last_heartbeat_utc", ()),
        ("last_push_received_utc", ("last_push_deal_id",)),
        ("last_backfill_check_utc", (
            "last_backfill_window_start_utc", "last_backfill_window_end_utc",
            "last_backfill_error", "last_backfill_result",
            "last_backfill_deal_count", "last_backfill_applied_count",
            "last_backfill_skipped_duplicate_count", "last_backfill_failed_count",
            "last_backfill_unresolved_count",
        )),
    ):
        timed = [(_parse_utc(item.get(timestamp_key)), item) for item in summaries]
        timed = [(when, item) for when, item in timed if when is not None]
        latest = max((when for when, _ in timed), default=None)
        winners = [item for when, item in timed if when == latest] if latest else []
        out[timestamp_key] = max((str(item[timestamp_key]) for item in winners), default=None)
        for key in fields:
            out[key] = consensus([item.get(key) for item in winners])
    fee_attempts = [
        item
        for item in summaries
        if isinstance(item.get("last_fee_attempted_at_ms"), (int, float))
    ]
    if fee_attempts:
        latest_ms = max(item["last_fee_attempted_at_ms"] for item in fee_attempts)
        latest_fees = [item for item in fee_attempts if item["last_fee_attempted_at_ms"] == latest_ms]
        out["last_fee_attempted_at_ms"] = latest_ms
        for key in ("last_fee_error", "last_fee_error_type"):
            out[key] = consensus([item.get(key) for item in latest_fees])
    return out


def _trade_intake_source_path(value: Any, *, base: Path, state_dir: Path) -> Path:
    path = Path(str(value or ""))
    if path.is_absolute():
        return path
    parts = path.parts
    if len(parts) >= 2 and parts[0] == "output_shared" and parts[1] == "state":
        return (state_dir / Path(*parts[2:])).resolve()
    return (base / path).resolve()


def _auto_close_receipt_summary(maintenance_json: dict[str, Any] | Any) -> dict[str, Any] | None:
    if not isinstance(maintenance_json, dict):
        return None
    receipt = maintenance_json.get("receipt")
    if not isinstance(receipt, dict):
        return None
    return {
        "status": receipt.get("status"),
        "reason": receipt.get("reason"),
        "delivery_confirmed": bool(receipt.get("delivery_confirmed")),
        "message_id": receipt.get("message_id"),
        "error_code": receipt.get("error_code"),
        "attempt_count": receipt.get("attempt_count"),
        "receipt_key": receipt.get("receipt_key"),
        "updated_at": receipt.get("updated_at"),
    }


def _ledger_context_summary(context_info: dict[str, Any] | Any) -> dict[str, Any]:
    if not isinstance(context_info, dict):
        return {"available": False, "status": "unknown", "fail_closed": False}
    if not context_info.get("exists"):
        return {"available": False, "status": "not_generated", "reason": "context_artifact_missing", "fail_closed": False}
    if context_info.get("read_error") or not context_info.get("is_file", False):
        return {"available": False, "status": "read_failed", "reason": "context_artifact_unreadable", "fail_closed": False}
    payload = context_info.get("json")
    context: dict[str, Any] = payload if isinstance(payload, dict) else {}
    ledger_raw = context.get("ledger")
    ledger: dict[str, Any] = ledger_raw if isinstance(ledger_raw, dict) else {}
    if not ledger:
        return {
            "available": False,
            "status": "unknown",
            "reason": "context_payload_empty_or_unreadable" if not context else "ledger_section_missing",
            "fail_closed": False,
        }
    return {
        "available": True,
        "status": ledger.get("status") or "unknown",
        "reason": ledger.get("reason"),
        "read_model": ledger.get("read_model"),
        "fail_closed": bool(ledger.get("fail_closed")),
        "source_record_count": ledger.get("source_record_count"),
        "imported_event_count": ledger.get("imported_event_count"),
        "lot_count": ledger.get("lot_count"),
        "open_lot_count": ledger.get("open_lot_count"),
        "view_count": ledger.get("view_count"),
    }


def _text_file_info(path: Path, *, base: Path, max_chars: int) -> dict[str, Any]:
    out = _file_info(path, base=base)
    if not out.get("exists") or not out.get("is_file", False):
        return out
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        out["read_error"] = f"{type(exc).__name__}: {exc}"
        return out
    limit = max(0, min(int(max_chars), 20000))
    out["text"] = text[:limit]
    out["truncated"] = len(text) > limit
    out["line_count"] = len(text.splitlines())
    return out


def _compatibility_notification_info(path: Path, *, base: Path, max_chars: int) -> dict[str, Any]:
    return {
        "artifact_kind": "compatibility_notification_bundle",
        "primary_renderer": "compact",
        "may_include": ["close_advice"],
        "authority": "compatibility_only",
        "delivery_evidence": False,
        **_text_file_info(path, base=base, max_chars=max_chars),
    }


def _deprecated_notification_alias(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "deprecated_field": True}


def _compatibility_notification_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    canonical = payload.get("compatibility_notification")
    if isinstance(canonical, dict):
        return canonical
    legacy = payload.get("notification")
    return legacy if isinstance(legacy, dict) else {}


def _notification_authority_payload() -> dict[str, Any]:
    return {
        "ordinary_scheduled_renderer": "daily_brief",
        "compatibility_artifact": {
            "field": "compatibility_notification",
            "artifact_kind": "compatibility_notification_bundle",
            "primary_renderer": "compact",
            "authority": "compatibility_only",
            "delivery_evidence": False,
        },
        "legacy_renderer": {
            "renderer": "legacy",
            "status": "deprecated",
            "removal_phase": "phase_c",
        },
        "legacy_aliases": {
            "shared.notification": {
                "replacement": "shared.compatibility_notification",
                "removal_phase": "phase_c",
            },
            "accounts.*.notification": {
                "replacement": "accounts.*.compatibility_notification",
                "removal_phase": "phase_c",
            },
            "latest_run.accounts.*.notification": {
                "replacement": "latest_run.accounts.*.compatibility_notification",
                "removal_phase": "phase_c",
            },
            "latest_scanned_run.accounts.*.notification": {
                "replacement": "latest_scanned_run.accounts.*.compatibility_notification",
                "removal_phase": "phase_c",
            },
            "account_summary.accounts.*.notification_exists": {
                "replacement": "account_summary.accounts.*.compatibility_notification_exists",
                "removal_phase": "phase_c",
            },
            "account_summary.accounts.*.notification_mtime_utc": {
                "replacement": "account_summary.accounts.*.compatibility_notification_mtime_utc",
                "removal_phase": "phase_c",
            },
            "account_summary.accounts_with_notification": {
                "replacement": "account_summary.accounts_with_compatibility_notification",
                "removal_phase": "phase_c",
            },
            "analysis.runtime_tick_status.notification_exists": {
                "replacement": "analysis.runtime_tick_status.compatibility_notification_exists",
                "removal_phase": "phase_c",
            },
        },
    }


def _path_pointer_file_info(path: Path, *, base: Path) -> dict[str, Any]:
    out = _text_file_info(path, base=base, max_chars=1000)
    if "text" not in out:
        return out
    raw = str(out.get("text") or "").strip()
    if raw:
        pointed = Path(raw).expanduser()
        if not pointed.is_absolute():
            pointed = (base / pointed).resolve()
        out["text"] = _relative_path(pointed, base=base)
    return out


def _read_text(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return None


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"failed to parse service profile: {path.name}",
            details={"error": f"{type(exc).__name__}: {exc}"},
        ) from exc
    if not isinstance(payload, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"service profile must be a JSON object: {path.name}")
    return payload


def _service_profile_path_from_payload(payload: dict[str, Any], *, base: Path) -> Path | None:
    if "openclaw_profile_path" in payload and str(payload.get("openclaw_profile_path") or "").strip():
        raise AgentToolError(
            code="INPUT_ERROR",
            message="openclaw_profile_path has been removed; use service profile_path",
        )
    raw = str(payload.get("profile_path") or "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = (base / path).resolve()
        return path
    return None


def _profile_meta(profile: dict[str, Any], *, profile_path: Path, base: Path) -> dict[str, Any]:
    return {
        "path": _relative_path(profile_path, base=base),
        "loaded": True,
        "service_provider": profile.get("service_provider"),
        "service_count": len(profile.get("services") or []) if isinstance(profile.get("services"), list) else 0,
    }


def _merge_service_profile_payload(payload: dict[str, Any], *, profile: dict[str, Any]) -> dict[str, Any]:
    merged = dict(payload)
    paths_raw = profile.get("paths")
    paths: dict[str, Any] = paths_raw if isinstance(paths_raw, dict) else {}
    config_paths_raw = profile.get("config_paths")
    config_paths: dict[str, Any] = config_paths_raw if isinstance(config_paths_raw, dict) else {}
    if "config_path" not in merged and config_paths:
        market = str(merged.get("config_key") or profile.get("config_key") or "").strip().lower()
        if not market and "config_key" not in merged:
            profile_markets = profile.get("markets")
            if isinstance(profile_markets, list) and profile_markets:
                market = str(profile_markets[0]).strip().lower()
            else:
                available_markets = [key for key in ("us", "hk") if key in config_paths]
                if len(available_markets) == 1:
                    market = available_markets[0]
        if market in config_paths:
            merged["config_path"] = config_paths[market]
    for key in ("config_key", "config_path", "accounts", "max_notification_chars", "max_run_age_minutes"):
        if key not in merged and key in profile:
            merged[key] = profile[key]
    for key in PROFILE_TRIGGER_KEYS:
        if key not in merged and key in profile:
            merged[key] = profile[key]
    for key in PROFILE_PATH_KEYS:
        if key not in merged:
            if key in paths:
                merged[key] = paths[key]
            elif key in profile:
                merged[key] = profile[key]
    for key in (
        "service_provider",
        "repo_root",
        "runtime_root",
        "services",
        "include_service_status",
        "markets",
        "config_paths",
        "env_file",
        "bot_config_path",
        "deploy_user",
        "deploy_home",
        "auto_upgrade",
        "feishu_ws",
        "wechat_clawbot",
    ):
        if key not in merged and key in profile:
            merged[key] = profile[key]
    return merged


def _merge_explicit_service_profile(
    payload: dict[str, Any], *, base: Path,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    profile_path = _service_profile_path_from_payload(payload, base=base)
    if profile_path is None:
        return dict(payload), None, None
    if not profile_path.exists():
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"service profile not found: {profile_path.name}",
            hint="Remove profile_path or create the referenced JSON profile.",
        )
    profile = _read_json_object(profile_path)
    return _merge_service_profile_payload(payload, profile=profile), _profile_meta(profile, profile_path=profile_path, base=base), profile


def _merge_runtime_service_profile(
    payload: dict[str, Any],
    *,
    base: Path,
    runtime_root: Path,
    existing_profile_meta: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    if existing_profile_meta is not None:
        return payload, existing_profile_meta, None
    if str(payload.get("profile_path") or "").strip():
        return payload, existing_profile_meta, None
    profile_path = (runtime_root / "service.profile.json").resolve()
    if not profile_path.exists():
        return payload, existing_profile_meta, None
    profile = _read_json_object(profile_path)
    return _merge_service_profile_payload(payload, profile=profile), _profile_meta(profile, profile_path=profile_path, base=base), profile


def _service_profile_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    services = payload.get("services")
    profile = {
        "service_provider": payload.get("service_provider") or payload.get("provider"),
        "repo_root": payload.get("repo_root"),
        "runtime_root": payload.get("runtime_root"),
        "services": services if isinstance(services, list) else [],
    }
    for key in (
        "accounts",
        "markets",
        "config_paths",
        "env_file",
        "deploy_user",
        "deploy_home",
        "auto_upgrade",
        "feishu_ws",
        "wechat_clawbot",
    ):
        if key in payload:
            profile[key] = payload[key]
    return profile


def _load_runtime_service_profile(runtime_root: Path) -> dict[str, Any]:
    profile_path = runtime_root / "service.profile.json"
    try:
        payload = json.loads(profile_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _service_profile_summary(payload: dict[str, Any]) -> dict[str, Any]:
    profile = _service_profile_from_payload(payload)
    if not profile.get("service_provider") and not profile.get("services"):
        return {"loaded": False}
    summary = service_status_from_profile(
        profile,
        include_status=bool(payload.get("include_service_status", False)),
    )
    summary["loaded"] = True
    return summary


def _resolve_legacy_llm_endpoint_url(provider: str, base_url: str) -> str | None:
    try:
        if provider == "deepseek":
            from src.infrastructure.openai_chat_completions import resolve_chat_completions_url

            return resolve_chat_completions_url(base_url)
        if provider == "openai":
            from src.infrastructure.openai_responses import resolve_responses_url

            return resolve_responses_url(base_url)
    except ImportError:
        return None
    return None


def _bot_deterministic_runtime_summary(
    *,
    base: Path,
    runtime_root: Path,
    payload: dict[str, Any],
    mask_path: Callable[[Any], str | None],
) -> tuple[dict[str, Any], Any, Any] | tuple[dict[str, Any], None, None]:
    try:
        from src.application.bot.control.audit import InboundAuditStore
        from src.application.bot.control.config_loader import load_bot_config
        from src.application.bot.control.settings import BotSettings
        from src.application.settings import build_effective_env
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}, None, None

    bot_config_path, bot_config_explicit = _bot_config_path_from_runtime_status_payload(
        payload,
        base=base,
        runtime_root=runtime_root,
    )
    runtime_candidate = runtime_root / "resolved" / "config.bot.json"
    repo_candidate = base / "config.bot.json"
    if bot_config_path is None and runtime_candidate.exists():
        bot_config_path = runtime_candidate
    elif bot_config_path is None and repo_candidate.exists():
        bot_config_path = repo_candidate
    missing_ok = bot_config_path is None
    if bot_config_path is None:
        bot_config_path = runtime_candidate
    elif bot_config_explicit:
        missing_ok = False

    try:
        path, cfg = load_bot_config(
            config_path=bot_config_path,
            repo_root=base,
            missing_ok=missing_ok,
        )
        settings = BotSettings.from_runtime_config(cfg)
    except Exception as exc:
        return (
            {
                "available": False,
                "config": {
                    "path": mask_path(bot_config_path) if bot_config_path is not None else None,
                    "loaded": False,
                },
                "error": f"{type(exc).__name__}: {exc}",
            },
            None,
            None,
        )

    env_file_path = _bot_env_file_path_from_payload(payload, base=base)
    env = build_effective_env(repo_root=base, env_file=env_file_path)
    audit_db_path = _bot_audit_db_path_from_payload(payload, base=base, env=env.values)
    audit_summary: dict[str, Any] = {
        "path": mask_path(audit_db_path),
        "exists": audit_db_path.exists(),
        "latest": None,
    }
    if audit_db_path.exists():
        try:
            row = InboundAuditStore(audit_db_path).latest_for_status()
            if row is not None:
                audit_summary["latest"] = _bot_audit_latest(row)
        except Exception as exc:
            audit_summary["error"] = f"{type(exc).__name__}: {exc}"

    deterministic = {
        "available": True,
        "config": {
            "path": mask_path(path),
            "loaded": bool(cfg),
            "enabled": bool(settings.enabled),
            "context_window_messages": int(settings.context_window_messages),
            "default_market_scope": settings.default_market_scope,
        },
        "audit": audit_summary,
    }
    return deterministic, settings, env


def _optional_legacy_llm_status(
    settings: Any,
    *,
    env: Any,
    mask_path: Callable[[Any], str | None],
    include_legacy_llm_diagnostics: bool = False,
) -> dict[str, Any]:
    provider = str(settings.llm.provider or "").strip().lower()
    endpoint_url = None
    if include_legacy_llm_diagnostics and settings.llm.enabled and provider in {"deepseek", "openai"}:
        endpoint_url = _resolve_legacy_llm_endpoint_url(provider, settings.llm.base_url)

    requires_api_key = bool(settings.llm.provider) and provider_requires_api_key(
        settings.llm.provider
    )
    credential_status = None
    credential_error = None
    if requires_api_key:
        try:
            credential_status = resolve_secret_status(
                settings.llm.credential_name,
                environ=env.values,
                legacy_env_name=settings.llm.api_key_env,
            )
        except (SecretError, ValueError) as exc:
            credential_error = str(exc)

    return {
        **settings.llm.public_payload(),
        "endpoint_url": endpoint_url,
        "api_key_configured": (
            not requires_api_key
            or bool(credential_status and credential_status.configured)
        ),
        "api_key_source": (
            credential_status.source
            if credential_status is not None
            else "not_required"
            if not requires_api_key
            else "unavailable"
        ),
        **({"credential_error": credential_error} if credential_error else {}),
        "env_file": mask_path(env.env_file) if env.env_file is not None else None,
        "env_file_loaded": bool(env.env_file_loaded),
    }


def _parse_legacy_llm_diagnostics_flag(
    payload: dict[str, Any],
    *,
    explicit: bool | None = None,
    default: bool,
) -> bool:
    if explicit is not None:
        return explicit is True
    raw = payload.get("include_legacy_llm_diagnostics")
    if raw is None:
        return default
    return raw is True


def _bot_runtime_summary(
    *,
    base: Path,
    runtime_root: Path,
    payload: dict[str, Any],
    mask_path: Callable[[Any], str | None],
    include_legacy_llm_diagnostics: bool | None = None,
) -> dict[str, Any]:
    deterministic, settings, env = _bot_deterministic_runtime_summary(
        base=base,
        runtime_root=runtime_root,
        payload=payload,
        mask_path=mask_path,
    )
    if settings is None or env is None:
        return deterministic
    include_legacy = _parse_legacy_llm_diagnostics_flag(
        payload,
        explicit=include_legacy_llm_diagnostics,
        default=False,
    )
    return {
        "available": deterministic["available"],
        "config": deterministic["config"],
        "llm": _optional_legacy_llm_status(
            settings,
            env=env,
            mask_path=mask_path,
            include_legacy_llm_diagnostics=include_legacy,
        ),
        "audit": deterministic["audit"],
    }


def _bot_config_path_from_runtime_status_payload(
    payload: dict[str, Any],
    *,
    base: Path,
    runtime_root: Path,
) -> tuple[Path | None, bool]:
    raw = str(payload.get("bot_config_path") or "").strip()
    if not raw:
        feishu_ws = payload.get("feishu_ws")
        if isinstance(feishu_ws, dict):
            raw = str(feishu_ws.get("bot_config_path") or "").strip()
    if not raw:
        wechat_clawbot = payload.get("wechat_clawbot")
        if isinstance(wechat_clawbot, dict):
            raw = str(wechat_clawbot.get("bot_config_path") or "").strip()
    if raw:
        return _resolve_bot_runtime_path(raw, base=base), True
    default_path = runtime_root / "resolved" / "config.bot.json"
    return (default_path if default_path.exists() else None), False


def _bot_env_file_path_from_payload(payload: dict[str, Any], *, base: Path) -> Path | None:
    raw = str(payload.get("env_file") or "").strip()
    if not raw:
        return None
    return _resolve_bot_runtime_path(raw, base=base)


def _bot_audit_db_path_from_payload(payload: dict[str, Any], *, base: Path, env: dict[str, str]) -> Path:
    raw = ""
    feishu_ws = payload.get("feishu_ws")
    if isinstance(feishu_ws, dict):
        raw = str(feishu_ws.get("audit_db") or "").strip()
    if not raw:
        wechat_clawbot = payload.get("wechat_clawbot")
        if isinstance(wechat_clawbot, dict):
            raw = str(wechat_clawbot.get("audit_db") or "").strip()
    if not raw:
        raw = str(env.get("OM_INBOUND_AUDIT_DB") or "").strip()
    if raw:
        return _resolve_bot_runtime_path(raw, base=base)
    return (base / "output_shared" / "state" / "inbound_control.sqlite3").resolve()


def _resolve_bot_runtime_path(raw: str, *, base: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    return path


def _bot_audit_latest(row: dict[str, Any]) -> dict[str, Any]:
    response: dict[str, Any] = {}
    try:
        parsed = json.loads(str(row.get("response_json") or "{}"))
        response = parsed if isinstance(parsed, dict) else {}
    except Exception:
        response = {}
    meta = response.get("meta")
    bot_config = meta.get("bot", meta.get("assistant")) if isinstance(meta, dict) else None
    bot_payload = bot_config if isinstance(bot_config, dict) else {}
    llm = bot_payload.get("llm")
    llm_payload = llm if isinstance(llm, dict) else {}
    context = bot_payload.get("context")
    context_payload = context if isinstance(context, dict) else {}
    return {
        "created_at": row.get("created_at"),
        "channel": row.get("channel"),
        "sender_id": row.get("sender_id"),
        "conversation_id": row.get("conversation_id"),
        "parser": row.get("parser"),
        "intent_name": row.get("intent_name"),
        "tool_name": row.get("tool_name"),
        "decision": row.get("decision"),
        "result_ok": bool(row.get("result_ok")),
        "error_code": row.get("error_code"),
        "route": bot_payload.get("route"),
        "mode": bot_payload.get("mode"),
        "llm_reason": llm_payload.get("reason"),
        "llm_attempted": llm_payload.get("attempted"),
        "context": {
            "provided": bool(context_payload.get("provided")),
            "recent_count": context_payload.get("recent_count"),
            "pending_count": context_payload.get("pending_count"),
        },
    }


def _repo_version(base: Path) -> str | None:
    try:
        text = (base / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return None
    return text or None


def _upgrade_version_text(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("v") and len(text) > 1:
        return text[1:]
    return text


def _upgrade_target_version(upgrade_json: dict[str, Any]) -> str | None:
    target = _upgrade_version_text(upgrade_json.get("target_version"))
    if target:
        return target
    release_tag = _upgrade_version_text(upgrade_json.get("release_tag"))
    if release_tag:
        return release_tag
    target_dir = str(upgrade_json.get("target_dir") or "").strip()
    if target_dir:
        return _upgrade_version_text(Path(target_dir).name)
    return None


def _upgrade_failed_services(upgrade_json: dict[str, Any]) -> list[str]:
    out: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)

    raw = upgrade_json.get("restart_failed_services")
    if isinstance(raw, list):
        for item in raw:
            add(item)
    service_health = upgrade_json.get("service_health")
    health = service_health if isinstance(service_health, dict) else {}
    failed_checks = health.get("failed_checks")
    if isinstance(failed_checks, list):
        for item in failed_checks:
            if isinstance(item, dict):
                add(item.get("service"))
    return out


def _upgrade_remediation(upgrade_json: dict[str, Any]) -> list[str]:
    raw = upgrade_json.get("remediation") or upgrade_json.get("manual_remediation")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def _upgrade_service_profile(payload: dict[str, Any], *, runtime_root: Path) -> dict[str, Any]:
    profile = _load_runtime_service_profile(runtime_root)
    if profile:
        return profile
    payload_profile = _service_profile_from_payload(payload)
    if payload_profile.get("service_provider") or payload_profile.get("services"):
        return payload_profile
    return {}


def _check_upgrade_services(profile: dict[str, Any], *, failed_services: list[str]) -> dict[str, Any]:
    if not profile:
        return {"checked": False, "reason": "service_profile_missing", "all_active": False, "services": []}
    status = service_status_from_profile(profile, include_status=True)
    if status.get("manual_review_required"):
        return {**status, "checked": False, "reason": status["manual_review_required"], "all_active": False}
    services_raw = status.get("services")
    services = services_raw if isinstance(services_raw, list) else []
    wanted = {name for name in failed_services if name}
    checked_services: list[dict[str, Any]] = []
    for item in services:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if wanted and name not in wanted:
            continue
        checked_services.append(item)
    if not checked_services and not wanted:
        checked_services = [item for item in services if isinstance(item, dict)]
    if not checked_services:
        return {**status, "checked": False, "reason": "restart_services_missing", "all_active": False}
    all_active = all(str(item.get("status") or "").strip().lower() == "ok" for item in checked_services)
    return {**status, "checked": True, "services": checked_services, "all_active": all_active}


def _upgrade_lock_info(lock_path: Path) -> dict[str, Any]:
    if not lock_path.exists():
        return {"exists": False, "pid": None, "active": False, "stale": False}
    pid: int | None = None
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        pid = int(raw) if raw else None
    except Exception:
        pid = None
    active = False
    if pid and pid > 0:
        try:
            os.kill(pid, 0)
            active = True
        except ProcessLookupError:
            active = False
        except PermissionError:
            active = True
        except OSError:
            active = False
    return {
        "exists": True,
        "pid": pid,
        "active": active,
        "stale": not active,
    }


def _upgrade_status_evaluation(
    upgrade_info: dict[str, Any],
    *,
    base: Path,
    runtime_root: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    upgrade_json = upgrade_info.get("json") if isinstance(upgrade_info.get("json"), dict) else {}
    if not upgrade_json:
        return {"status": None, "runtime_failed": False, "warning": False, "checked": False}

    historical_status = str(upgrade_json.get("status") or "").strip()
    target_version = _upgrade_target_version(upgrade_json)
    current_version = _repo_version(base)
    lock_path = runtime_root / "locks" / "upgrade.lock"
    lock_info = _upgrade_lock_info(lock_path)
    lock_exists = bool(lock_info.get("exists"))
    error = upgrade_json.get("error")
    failed_status = bool(upgrade_json.get("ok") is False) and historical_status not in {
        "already_current",
        "dry_run",
    }
    failed_services = _upgrade_failed_services(upgrade_json)
    remediation = _upgrade_remediation(upgrade_json)
    service_check: dict[str, Any] = {"checked": False, "services": []}

    out: dict[str, Any] = {
        "status": historical_status or None,
        "historical_status": historical_status or None,
        "target_version": target_version,
        "current_version": current_version,
        "error": error,
        "lock_exists": lock_exists,
        "lock_pid": lock_info.get("pid"),
        "lock_active": bool(lock_info.get("active")),
        "lock_stale": bool(lock_info.get("stale")),
        "failed_services": failed_services,
        "remediation": remediation,
        "runtime_failed": False,
        "warning": False,
        "checked": True,
    }

    if lock_exists and lock_info.get("active"):
        return {
            **out,
            "status": "in_progress",
            "runtime_failed": True,
            "reason": "upgrade_lock_exists",
            "lock_path": _relative_path(lock_path, base=base),
        }

    if not failed_status:
        return out

    compensation = upgrade_json.get("compensation")
    compensation_payload = compensation if isinstance(compensation, dict) else {}
    if bool(upgrade_json.get("rolled_back") or upgrade_json.get("restored_original")) and bool(
        compensation_payload.get("ok")
    ):
        return {
            **out,
            "status": "historical_failed",
            "runtime_failed": False,
            "warning": True,
            "reason": "failed_transition_was_compensated",
        }

    target_is_current = bool(target_version and current_version and target_version == current_version)
    symlink_switched = bool(upgrade_json.get("symlink_switched") or upgrade_json.get("changed"))
    if not target_is_current:
        target_is_older = False
        if target_version and current_version:
            try:
                target_is_older = compare_versions(target_version, current_version) < 0
            except ValueError:
                target_is_older = False
        if not target_is_older:
            return {
                **out,
                "status": "failed",
                "runtime_failed": True,
                "warning": False,
                "reason": "upgrade_target_version_not_active",
            }
        return {
            **out,
            "status": "historical_failed",
            "runtime_failed": False,
            "warning": True,
            "reason": "upgrade_failure_target_is_not_current_version",
        }

    profile = _upgrade_service_profile(payload, runtime_root=runtime_root)
    service_check = _check_upgrade_services(profile, failed_services=failed_services)
    services_active = bool(service_check.get("checked")) and bool(service_check.get("all_active"))
    if symlink_switched and services_active:
        return {
            **out,
            "status": "remediated",
            "runtime_failed": False,
            "warning": True,
            "reason": "target_version_active_and_restart_services_active",
            "service_check": service_check,
        }

    return {
        **out,
        "status": "failed",
        "runtime_failed": True,
        "warning": False,
        "reason": "upgrade_failure_still_requires_remediation",
        "service_check": service_check,
    }


def _scheduled_tick_configured(profile: dict[str, Any], *, market: str | None) -> bool:
    market_key = str(market or "").strip().lower()
    if market_key not in {"hk", "us"}:
        return False
    provider = str(profile.get("service_provider") or profile.get("provider") or "").strip().lower()
    scheduled_name = {
        "systemd": f"options-monitor-tick-{market_key}.timer",
        "launchd": f"com.options-monitor.tick-{market_key}",
    }.get(provider)
    if scheduled_name is None:
        return False
    services = profile.get("services")
    if not isinstance(services, list):
        return False
    return any(
        str(item.get("name") or item.get("label") or "").strip() == scheduled_name
        if isinstance(item, dict) else str(item or "").strip() == scheduled_name
        for item in services
    )


def _tick_health_from_artifacts(
    *,
    shared_state_dir: Path,
    market: str,
    account_status: dict[str, Any],
    read_json_object_or_empty: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    market_key = str(market or "").strip().lower()
    if market_key not in {"hk", "us"}:
        return {"status": "unknown", "reason_code": "TICK_MARKET_UNKNOWN", "market": market_key}
    pending = read_json_object_or_empty(shared_state_dir / "opend_phone_verify_pending.json")
    if pending.get("pending"):
        raw_entries = pending.get("entries")
        valid_entries = (
            [value for value in raw_entries.values() if isinstance(value, dict)]
            if isinstance(raw_entries, dict)
            else []
        )
        is_global_pending = bool(pending.get("global_pending")) or not valid_entries
        has_shared_entry = any(
            str(entry.get("capability") or "").strip().lower() != "broker"
            for entry in valid_entries
        )
        if is_global_pending or has_shared_entry:
            return {"status": "failed", "reason_code": "OPEND_NEEDS_PHONE_VERIFY", "market": market_key}
        pending_accounts: set[str] = set()
        has_unowned_entry = False
        for entry in valid_entries:
            raw_entry_accounts = entry.get("accounts")
            entry_accounts = (
                {
                    str(item).strip().lower()
                    for item in raw_entry_accounts
                    if str(item or "").strip()
                }
                if isinstance(raw_entry_accounts, list)
                else set()
            )
            if not entry_accounts:
                has_unowned_entry = True
            pending_accounts.update(entry_accounts)
        market_accounts = {
            str(key).strip().lower()
            for key in (account_status or {})
            if str(key or "").strip()
        }
        if has_unowned_entry or not market_accounts or bool(pending_accounts & market_accounts):
            return {"status": "failed", "reason_code": "OPEND_NEEDS_PHONE_VERIFY", "market": market_key}
    latest = read_json_object_or_empty(
        shared_state_dir / "current" / f"tick_cron_last_result.{market_key}.current.json"
    )
    status = str(latest.get("status") or "").strip().lower()
    if status == "ok":
        return {"status": "ok", "reason_code": "TICK_COMPLETED", "market": market_key,
                "observed_at_utc": latest.get("event_at_utc")}
    if status in {"failed", "evidence_incomplete"}:
        reason = str(latest.get("error_code") or "TICK_EXEC_FAILED")
        wrapper_at = _parse_utc(latest.get("event_at_utc"))
        for info in account_status.values():
            last = _dict(_dict(info).get("last_run")).get("json")
            account_run = _dict(last)
            code = str(account_run.get("error_code") or "")
            account_at = _parse_utc(account_run.get("last_run_utc"))
            if (
                code.startswith("OPEND_") and wrapper_at and account_at
                and 0 <= (wrapper_at - account_at).total_seconds() <= 120
            ):
                reason = code
                break
        return {"status": status, "reason_code": reason, "market": market_key,
                "observed_at_utc": latest.get("event_at_utc"), "run_id": latest.get("run_id")}
    return {"status": "unknown", "reason_code": "TICK_EVIDENCE_MISSING", "market": market_key}


def _tick_unit_execution_status(market: str) -> str:
    name = f"options-monitor-tick-{market}.service"
    observed = _systemd_properties([name], cached_only=True)
    if name in observed:
        return _tick_unit_result(observed[name])
    try:
        result = subprocess.run(
            ["systemctl", "show", name, "--property=Result", "--property=ExecMainStatus"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    return _tick_unit_result(fields)


def _tick_unit_result(fields: dict[str, str]) -> str:
    unit_result = fields.get("Result", "").strip()
    exit_status = fields.get("ExecMainStatus", "").strip()
    if unit_result and unit_result != "success":
        return "failed"
    if exit_status and exit_status != "0":
        return "failed"
    return "ok" if unit_result == "success" else "unknown"


def _freshness_from_runtime_status(
    data: dict[str, Any],
    *,
    max_age_minutes: int,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    now = (now_fn or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    candidates: list[tuple[str, datetime]] = []

    def collect(label: str, item: Any) -> None:
        if isinstance(item, dict):
            parsed = _parse_utc(item.get("mtime_utc"))
            if parsed is not None:
                candidates.append((label, parsed))

    shared_raw = data.get("shared")
    shared: dict[str, Any] = shared_raw if isinstance(shared_raw, dict) else {}
    collect("shared.last_run", shared.get("last_run"))
    latest_run_raw = data.get("latest_run")
    latest_run: dict[str, Any] = latest_run_raw if isinstance(latest_run_raw, dict) else {}
    latest_state_raw = latest_run.get("state")
    latest_state: dict[str, Any] = latest_state_raw if isinstance(latest_state_raw, dict) else {}
    collect("latest_run.last_run", latest_state.get("last_run"))
    latest_scanned_raw = data.get("latest_scanned_run")
    latest_scanned: dict[str, Any] = latest_scanned_raw if isinstance(latest_scanned_raw, dict) else {}
    latest_scanned_state_raw = latest_scanned.get("state")
    latest_scanned_state: dict[str, Any] = latest_scanned_state_raw if isinstance(latest_scanned_state_raw, dict) else {}
    collect("latest_scanned_run.last_run", latest_scanned_state.get("last_run"))
    accounts_raw = data.get("accounts")
    accounts: dict[str, Any] = accounts_raw if isinstance(accounts_raw, dict) else {}
    for account, item in accounts.items():
        if isinstance(item, dict):
            collect(f"accounts.{account}.last_run", item.get("last_run"))

    if not candidates:
        return {
            "status": "unknown",
            "latest_mtime_utc": None,
            "latest_source": None,
            "age_seconds": None,
            "max_age_minutes": int(max_age_minutes),
            "stale": True,
        }
    latest_source, latest_mtime = max(candidates, key=lambda item: item[1])
    age_seconds = max(0, int((now - latest_mtime).total_seconds()))
    max_age_seconds = max(60, int(max_age_minutes) * 60)
    return {
        "status": "stale" if age_seconds > max_age_seconds else "fresh",
        "latest_mtime_utc": latest_mtime.isoformat().replace("+00:00", "Z"),
        "latest_source": latest_source,
        "age_seconds": age_seconds,
        "max_age_minutes": int(max_age_minutes),
        "stale": age_seconds > max_age_seconds,
    }


def _config_authority_payload(
    cfg: dict[str, Any],
    *,
    config_path: Path,
    config_key: Any,
    base: Path,
    mask_path: Callable[[Any], str | None],
) -> dict[str, Any]:
    market = infer_runtime_config_market(
        config_key=str(config_key or "").strip().lower() or None,
        config_path=config_path,
        config=cfg,
    )
    generated = cfg.get(GENERATED_KEY) if isinstance(cfg, dict) else None
    generated_dict = generated if isinstance(generated, dict) else {}
    identity = check_runtime_config_identity(
        cfg,
        config_key=str(config_key or "").strip().lower() or None,
        runtime_config_path=config_path,
    )
    freshness: dict[str, Any] = {"ok": False, "errors": [{"code": "market_not_inferred"}]}
    if market:
        freshness = check_runtime_config_freshness(
            cfg,
            repo_root=base,
            market=market,
            runtime_config_path=config_path,
        )
    errors = [
        item
        for item in [*(identity.get("errors") or []), *(freshness.get("errors") or [])]
        if isinstance(item, dict)
    ]
    source_summary = _generated_source_summary(generated_dict, base=base)
    first_error = errors[0] if errors else None
    yaml_source = _first_source_by_role(source_summary, "market_user")
    system_source = _first_source_by_role(source_summary, "system")
    return {
        "ok": bool(identity.get("ok")) and bool(freshness.get("ok")),
        "authoring_source": "config.yaml",
        "runtime_config_path": mask_path(config_path),
        "market": market,
        "source_format": str(generated_dict.get("source_format") or "").strip().lower() or None,
        "required_source_format": identity.get("required_source_format"),
        "config_yaml_path": yaml_source.get("path"),
        "config_yaml_sha256": yaml_source.get("sha256"),
        "system_config_path": system_source.get("path"),
        "system_config_sha256": system_source.get("sha256"),
        "stale_or_invalid_reason": (
            str(first_error.get("message") or first_error.get("code"))
            if isinstance(first_error, dict)
            else None
        ),
        "rebuild_command": identity.get("rebuild_command") or freshness.get("rebuild_command"),
        "identity": _authority_check_summary(identity),
        "freshness": _authority_check_summary(freshness),
        "sources": source_summary,
    }


def _authority_check_summary(payload: dict[str, Any]) -> dict[str, Any]:
    errors = [item for item in (payload.get("errors") or []) if isinstance(item, dict)]
    return {
        "ok": bool(payload.get("ok")),
        "error_count": len(errors),
        "errors": errors[:5],
    }


def _generated_source_summary(generated: dict[str, Any], *, base: Path) -> list[dict[str, Any]]:
    raw_sources = generated.get("sources")
    sources = raw_sources if isinstance(raw_sources, list) else []
    out: list[dict[str, Any]] = []
    for item in sources:
        if not isinstance(item, dict):
            continue
        raw_path = item.get("path")
        path_display = None
        if raw_path:
            path = Path(str(raw_path)).expanduser()
            if not path.is_absolute():
                path = (base / path).resolve()
            path_display = _relative_path(path, base=base)
        out.append(
            {
                "role": str(item.get("role") or "").strip() or None,
                "loaded": bool(item.get("loaded")),
                "enabled": bool(item.get("enabled", True)),
                "optional": bool(item.get("optional", False)),
                "path": path_display,
                "sha256": str(item.get("sha256") or "").strip() or None,
                "inline": bool(item.get("inline", False)),
            }
        )
    return out


def _first_source_by_role(sources: list[dict[str, Any]], role: str) -> dict[str, Any]:
    for item in sources:
        if str(item.get("role") or "") == role:
            return item
    return {}


def _account_summary(data: dict[str, Any]) -> dict[str, Any]:
    accounts_raw = data.get("accounts")
    accounts: dict[str, Any] = accounts_raw if isinstance(accounts_raw, dict) else {}
    rows: dict[str, Any] = {}
    for account, item in accounts.items():
        if not isinstance(item, dict):
            continue
        last_run_raw = item.get("last_run")
        last_run: dict[str, Any] = last_run_raw if isinstance(last_run_raw, dict) else {}
        compatibility_notification = _compatibility_notification_from_payload(item)
        last_run_json_raw = last_run.get("json")
        last_run_json: dict[str, Any] = last_run_json_raw if isinstance(last_run_json_raw, dict) else {}
        exists = bool(compatibility_notification.get("exists"))
        mtime_utc = compatibility_notification.get("mtime_utc")
        rows[str(account)] = {
            "last_run_exists": bool(last_run.get("exists")),
            "compatibility_notification_exists": exists,
            "notification_exists": exists,
            "last_status": last_run_json.get("status") or last_run_json.get("last_status"),
            "last_run_mtime_utc": last_run.get("mtime_utc"),
            "compatibility_notification_mtime_utc": mtime_utc,
            "notification_mtime_utc": mtime_utc,
        }
    return {
        "accounts": rows,
        "account_count": len(rows),
        "accounts_with_last_run": sum(1 for item in rows.values() if item.get("last_run_exists")),
        "accounts_with_compatibility_notification": sum(
            1 for item in rows.values() if item.get("compatibility_notification_exists")
        ),
        "accounts_with_notification": sum(1 for item in rows.values() if item.get("notification_exists")),
    }


def _number_or_none(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if number.is_integer():
        return int(number)
    return number


def _numeric_dict(value: Any) -> dict[str, int | float]:
    if not isinstance(value, dict):
        return {}
    out: dict[str, int | float] = {}
    for key, item in value.items():
        parsed = _number_or_none(item)
        if parsed is not None:
            out[str(key)] = parsed
    return out


def _prefetch_account_summary(info: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "exists": bool(info.get("exists")),
        "path": info.get("path"),
    }
    if not info.get("exists"):
        return out

    payload_raw = info.get("json")
    payload: dict[str, Any] = payload_raw if isinstance(payload_raw, dict) else {}
    run_summary_raw = payload.get("run_fetch_summary")
    run_summary: dict[str, Any] = run_summary_raw if isinstance(run_summary_raw, dict) else {}
    opend_calls = _numeric_dict(run_summary.get("opend_calls"))
    cache = _numeric_dict(run_summary.get("cache"))
    rate_gate_wait_sec = _numeric_dict(run_summary.get("rate_gate_wait_sec"))
    force_refresh = payload.get("force_refresh")
    out.update(
        {
            "bottleneck": run_summary.get("bottleneck"),
            "to_fetch": _number_or_none(payload.get("to_fetch")),
            "deduped_count": _number_or_none(payload.get("deduped_count")),
            "cached_unique_symbols": _number_or_none(payload.get("cached_unique_symbols")),
            "skipped": _number_or_none(payload.get("skipped")),
            "force_refresh": force_refresh if isinstance(force_refresh, bool) else None,
            "errors": _number_or_none(payload.get("errors")),
            "opend_calls": opend_calls,
            "opend_calls_reported": bool(opend_calls),
            "cache": cache,
            "rate_gate_wait_sec": rate_gate_wait_sec,
            "rate_gate_wait_reported": bool(rate_gate_wait_sec),
        }
    )
    snapshot = run_summary.get("snapshot")
    if isinstance(snapshot, dict):
        out["snapshot"] = snapshot
    return out


def _latest_run_prefetch_summary(latest_run_payload: dict[str, Any] | None) -> dict[str, Any]:
    latest_accounts_raw = latest_run_payload.get("accounts") if isinstance(latest_run_payload, dict) else {}
    latest_accounts: dict[str, Any] = latest_accounts_raw if isinstance(latest_accounts_raw, dict) else {}

    accounts: dict[str, Any] = {}
    bottlenecks: dict[str, int] = {}
    total_opend_calls = 0
    total_rate_gate_wait_sec = 0.0
    total_errors = 0
    total_to_fetch = 0
    total_deduped_count = 0
    total_cached_unique_symbols = 0
    total_skipped = 0
    available_account_count = 0
    opend_calls_reported_account_count = 0
    rate_gate_wait_reported_account_count = 0
    force_refresh_account_count = 0
    first_available_account: str | None = None

    for account, item in latest_accounts.items():
        if not isinstance(item, dict):
            continue
        account_name = str(account)
        info_raw = item.get("required_data_prefetch")
        info: dict[str, Any] = info_raw if isinstance(info_raw, dict) else {}
        account_summary = _prefetch_account_summary(info)
        accounts[account_name] = account_summary
        if not account_summary.get("exists"):
            continue
        available_account_count += 1
        if first_available_account is None:
            first_available_account = account_name
        bottleneck = str(account_summary.get("bottleneck") or "unknown")
        bottlenecks[bottleneck] = bottlenecks.get(bottleneck, 0) + 1
        opend_calls_raw = account_summary.get("opend_calls")
        opend_calls: dict[str, Any] = opend_calls_raw if isinstance(opend_calls_raw, dict) else {}
        if account_summary.get("opend_calls_reported"):
            opend_calls_reported_account_count += 1
        total_opend_calls += int(opend_calls.get("total") or 0)
        waits_raw = account_summary.get("rate_gate_wait_sec")
        waits: dict[str, Any] = waits_raw if isinstance(waits_raw, dict) else {}
        if account_summary.get("rate_gate_wait_reported"):
            rate_gate_wait_reported_account_count += 1
        total_rate_gate_wait_sec += sum(float(value) for value in waits.values())
        total_errors += int(account_summary.get("errors") or 0)
        total_to_fetch += int(account_summary.get("to_fetch") or 0)
        total_deduped_count += int(account_summary.get("deduped_count") or 0)
        total_cached_unique_symbols += int(account_summary.get("cached_unique_symbols") or 0)
        total_skipped += int(account_summary.get("skipped") or 0)
        if account_summary.get("force_refresh") is True:
            force_refresh_account_count += 1

    primary_bottleneck = None
    if bottlenecks:
        primary_bottleneck = max(bottlenecks.items(), key=lambda item: (item[1], item[0]))[0]
    missing_account_count = len(accounts) - available_account_count
    shared_run_summary = bool(available_account_count and missing_account_count and force_refresh_account_count)

    summary = {
        "available": available_account_count > 0,
        "account_count": len(accounts),
        "available_account_count": available_account_count,
        "missing_account_count": missing_account_count,
        "primary_bottleneck": primary_bottleneck,
        "bottlenecks": bottlenecks,
        "total_opend_calls": total_opend_calls,
        "opend_calls_reported_account_count": opend_calls_reported_account_count,
        "total_rate_gate_wait_sec": round(total_rate_gate_wait_sec, 3),
        "rate_gate_wait_reported_account_count": rate_gate_wait_reported_account_count,
        "total_errors": total_errors,
        "total_to_fetch": total_to_fetch,
        "total_deduped_count": total_deduped_count,
        "total_cached_unique_symbols": total_cached_unique_symbols,
        "total_skipped": total_skipped,
        "force_refresh_account_count": force_refresh_account_count,
        "shared_run_summary": shared_run_summary,
        "shared_summary_account": first_available_account if shared_run_summary else None,
        "accounts": accounts,
    }
    if shared_run_summary:
        summary["note"] = "Prefetch summary may be shared across accounts when force_refresh prefetch runs once."
    return summary


def _json_payload(file_info: Any) -> dict[str, Any]:
    if not isinstance(file_info, dict):
        return {}
    payload = file_info.get("json")
    return payload if isinstance(payload, dict) else {}


def _resolve_notification_route_summary(cfg: dict[str, Any]) -> dict[str, Any]:
    notifications = cfg.get("notifications") if isinstance(cfg.get("notifications"), dict) else {}
    if not notifications:
        return {"configured": False, "target_configured": False}
    try:
        route = resolve_notification_delivery_route(config=cfg)
    except Exception as exc:
        return {
            "configured": False,
            "target_configured": bool(str(notifications.get("target") or "").strip()),
            "error": f"{type(exc).__name__}: {exc}",
        }
    provider = str(route.get("provider") or "")
    channel = str(route.get("channel") or "")
    target = str(route.get("target") or "").strip()
    return {
        "configured": bool(provider and channel and target),
        "provider": provider or None,
        "channel": channel or None,
        "target_configured": bool(target),
    }


def _notification_diagnosis(
    *,
    cfg: dict[str, Any],
    shared_last_run: dict[str, Any],
    latest_run_payload: dict[str, Any] | None,
    trigger_context: dict[str, Any],
) -> dict[str, Any]:
    latest_state = latest_run_payload.get("state") if isinstance(latest_run_payload, dict) else {}
    state: dict[str, Any] = latest_state if isinstance(latest_state, dict) else {}
    tick_metrics = _json_payload(state.get("tick_metrics"))
    shared_payload = _json_payload(shared_last_run)
    scheduler_raw = tick_metrics.get("scheduler_decision")
    scheduler: dict[str, Any] = scheduler_raw if isinstance(scheduler_raw, dict) else {}
    notify_summary_raw = tick_metrics.get("notify_summary")
    notify_summary: dict[str, Any] = notify_summary_raw if isinstance(notify_summary_raw, dict) else {}
    shared_notify_summary_raw = shared_payload.get("notify_summary")
    shared_notify_summary: dict[str, Any] = shared_notify_summary_raw if isinstance(shared_notify_summary_raw, dict) else {}
    route_summary = _resolve_notification_route_summary(cfg)

    local_sources = (notify_summary, tick_metrics)
    shared_sources = (shared_notify_summary, shared_payload)
    selected_run_path = str(
        (latest_run_payload or {}).get("path") or ""
    ).strip()
    selected_run_id = Path(selected_run_path).name if selected_run_path else ""
    shared_matches_selected_run = bool(
        selected_run_id
        and str(shared_payload.get("run_id") or "").strip()
        == selected_run_id
    )
    selected_run_is_authoritative = latest_run_payload is not None
    count_sources = (
        local_sources
        if tick_metrics
        or (
            selected_run_is_authoritative
            and not shared_matches_selected_run
        )
        else shared_sources
    )

    def _present_value(
        key: str,
        *,
        default: Any,
    ) -> Any:
        for source in count_sources:
            if key in source:
                return source[key]
        return default

    no_send = bool(_present_value("no_send", default=False))
    account_messages_count = int(
        _present_value("account_messages_count", default=0) or 0
    )
    send_attempted_count = int(
        _present_value("send_attempted_count", default=0) or 0
    )
    send_confirmed_count = int(
        _present_value("send_confirmed_count", default=0) or 0
    )
    send_failed_count = int(
        _present_value("send_failed_count", default=0) or 0
    )
    ambiguous_send_count = int(
        _present_value("ambiguous_send_count", default=0) or 0
    )
    duplicate_risk_count = int(
        _present_value("duplicate_risk_count", default=0) or 0
    )
    scheduler_should_run = scheduler.get("should_run_scan")
    scheduler_should_notify = scheduler.get("is_notify_window_open")
    if scheduler_should_notify is None:
        scheduler_should_notify = scheduler.get("should_notify")

    def _notification_status() -> tuple[str, str]:
        """Resolve the reported (status, reason) pair from the notification evidence.

        The gates are ordered: the first one that applies wins, and the pair for
        insufficient runtime output is the fallback.
        """
        # Outer announcement suppression does not erase repository send receipts.
        if (
            str(trigger_context.get("delivery_mode") or "").lower() == "none"
            and send_attempted_count <= 0
            and send_confirmed_count <= 0
        ):
            return (
                "outer_delivery_disabled",
                "outer delivery.mode is none; task output will not be announced by the runner",
            )
        if scheduler_should_run is False:
            return "scheduler_skipped", str(scheduler.get("reason") or "scheduler decided not to run")
        if no_send:
            return "no_send", "--no-send suppressed repository notification delivery"
        if account_messages_count <= 0 and str(tick_metrics.get("reason") or "") == "no_account_notification":
            return "no_notification_content", "scan produced no account notification content"
        if send_confirmed_count > 0 and send_failed_count > 0:
            return "sent_partial", "some account notifications were confirmed and some failed"
        if send_confirmed_count > 0:
            return "sent", "repository notification delivery was confirmed for at least one account"
        if send_attempted_count > 0:
            return (
                "send_failed_or_unconfirmed",
                "repository attempted notification delivery but no account send was confirmed",
            )
        if not bool(route_summary.get("configured")) and (
            account_messages_count > 0
            or scheduler_should_notify is True
        ):
            return "notification_route_missing", "notifications route is missing or incomplete"
        if tick_metrics:
            return (
                str(tick_metrics.get("reason") or "not_sent"),
                "latest tick metrics did not record a confirmed send",
            )
        return "unknown", "insufficient runtime output"

    status, reason = _notification_status()

    return {
        "status": status,
        "reason": reason,
        "trigger_observed": bool(trigger_context.get("observed")),
        "trigger_source": trigger_context.get("source"),
        "trigger_job_id": trigger_context.get("job_id"),
        "timeout_seconds": trigger_context.get("timeout_seconds"),
        "outer_delivery_mode": trigger_context.get("delivery_mode"),
        "outer_announce_expected": trigger_context.get("announce_expected"),
        "scheduler_should_run_scan": scheduler_should_run,
        "scheduler_should_notify": scheduler_should_notify,
        "scheduler_reason": scheduler.get("reason"),
        "no_send": no_send,
        "notification_route": route_summary,
        "account_messages_count": account_messages_count,
        "send_attempted_count": send_attempted_count,
        "send_confirmed_count": send_confirmed_count,
        "send_failed_count": send_failed_count,
        "ambiguous_send_count": ambiguous_send_count,
        "duplicate_risk_count": duplicate_risk_count,
        "sent_accounts": _present_value(
            "sent_accounts",
            default=[],
        )
        or [],
        "final_reason": _present_value(
            "reason",
            default=(
                _present_value("status", default=None)
                if not selected_run_is_authoritative
                else None
            ),
        ),
    }


def _notification_delivery_health(
    diagnosis: dict[str, Any], trade_intake: dict[str, Any],
) -> dict[str, Any]:
    status = str(diagnosis.get("status") or "unknown")
    expected = (
        not diagnosis.get("no_send")
        and diagnosis.get("scheduler_should_run_scan") is not False
        and (diagnosis.get("scheduler_should_notify") is True
             or int(diagnosis.get("account_messages_count") or 0) > 0
             or int(diagnosis.get("send_attempted_count") or 0) > 0)
    )
    codes = {
        "sent_partial": "NOTIFICATION_PARTIAL_FAILURE",
        "send_failed_or_unconfirmed": "NOTIFICATION_DELIVERY_FAILED",
        "notification_route_missing": "NOTIFICATION_ROUTE_MISSING",
    }
    reasons = [codes[status]] if status in codes else []
    if status == "unknown" and expected:
        reasons.append("NOTIFICATION_EVIDENCE_UNKNOWN")
    if int(diagnosis.get("duplicate_risk_count") or 0) > 0:
        reasons.append("NOTIFICATION_DUPLICATE_RISK")
    receipt_summary = _dict(trade_intake.get("summary"))
    receipts = [receipt_summary.get("last_receipt_result")]
    receipts.extend(
        _dict(_dict(source).get("summary")).get("last_receipt_result")
        for source in trade_intake.get("sources") or []
    )
    if (int(receipt_summary.get("receipt_failed_count") or 0) > 0
            or any(
                _dict(receipt).get("status") in {"failed", "unconfirmed", "unresolved"}
                or _dict(receipt).get("reason") == "skipped_no_route"
                for receipt in receipts
            )):
        reasons.append("TRADE_RECEIPT_UNCONFIRMED")
    return {
        "status": "degraded" if reasons else "confirmed" if status == "sent" else "unknown",
        "reason_codes": reasons,
        "expected": bool(expected),
    }


def _run_selection_payload(
    run_dir: Path,
    *,
    accounts: list[str],
    base: Path,
    read_file_info: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    return {
        "path": _relative_path(run_dir, base=base),
        "state": {
            "last_run": read_file_info(run_dir / "state" / "last_run.json"),
            "tick_metrics": read_file_info(run_dir / "state" / "tick_metrics.json"),
        },
        "accounts": {
            account: {"last_run": read_file_info(run_dir / "accounts" / account / "state" / "last_run.json")}
            for account in accounts
        },
    }


def _run_payload(
    run_dir: Path,
    *,
    accounts: list[str],
    base: Path,
    read_file_info: Callable[[Path], dict[str, Any]],
    max_notification_chars: int,
) -> dict[str, Any]:
    out = _run_selection_payload(run_dir, accounts=accounts, base=base, read_file_info=read_file_info)
    for account in accounts:
        run_account_root = run_dir / "accounts" / account
        compatibility_notification = _compatibility_notification_info(
            run_account_root / "symbols_notification.txt",
            base=base,
            max_chars=max_notification_chars,
        )
        expired_position_maintenance = read_file_info(
            run_account_root / "state" / "expired_position_maintenance.json",
        )
        out["accounts"][account].update({
            "expired_position_maintenance": expired_position_maintenance,
            "auto_close_receipt": _auto_close_receipt_summary(expired_position_maintenance.get("json")),
            "compatibility_notification": compatibility_notification,
            "notification": _deprecated_notification_alias(compatibility_notification),
            "required_data_prefetch": read_file_info(
                run_account_root / "state" / "required_data_prefetch_summary.json",
            ),
        })
    return out


def _requested_run_dir_from_payload(
    payload: dict[str, Any],
    *,
    base: Path,
    runs_root: Path,
) -> tuple[Path | None, dict[str, Any]]:
    raw_run_dir = str(payload.get("run_dir") or "").strip()
    if raw_run_dir:
        run_dir = Path(raw_run_dir).expanduser()
        if not run_dir.is_absolute():
            run_dir = (base / run_dir).resolve()
        found = run_dir.exists() and run_dir.is_dir()
        return (
            run_dir if found else None,
            {
                "requested": True,
                "source": "run_dir",
                "value": raw_run_dir,
                "path": _relative_path(run_dir, base=base),
                "found": found,
            },
        )

    raw_run_id = str(payload.get("run_id") or "").strip()
    if raw_run_id:
        run_id = Path(raw_run_id)
        direct_child = not run_id.is_absolute() and run_id.name == raw_run_id
        run_dir = (runs_root / raw_run_id).resolve() if direct_child else (runs_root / run_id.name).resolve()
        found = direct_child and run_dir.exists() and run_dir.is_dir()
        selection: dict[str, Any] = {
            "requested": True,
            "source": "run_id",
            "value": raw_run_id,
            "path": _relative_path(run_dir, base=base),
            "found": found,
        }
        if not direct_child:
            selection["error"] = "run_id must be a direct child of runs_root"
        return run_dir if found else None, selection

    return None, {"requested": False, "source": "last_run_dir_or_mtime"}


def _latest_run_payload_for_market(
    *,
    base: Path,
    pointer_path: Path,
    run_dirs: Callable[[], list[Path]],
    load_candidate: Callable[[Path], dict[str, Any]],
    load_selected: Callable[[Path], dict[str, Any]],
    desired_market: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    skipped_market_mismatch_count = 0
    searched_count = 0
    seen_dirs: set[Path] = set()

    raw_pointer = _read_text(pointer_path)
    if raw_pointer:
        pointed = Path(raw_pointer).expanduser()
        if not pointed.is_absolute():
            pointed = (base / pointed).resolve()
        if pointed.exists() and pointed.is_dir():
            seen_dirs.add(pointed.resolve())
            candidate = load_candidate(pointed)
            if _run_payload_matches_market(candidate, desired_market):
                return load_selected(pointed), {
                    "requested": False,
                    "source": "last_run_dir_or_mtime",
                    "path": candidate.get("path"),
                    "found": True,
                    "market_filter": desired_market,
                    "searched_count": searched_count,
                    "skipped_market_mismatch_count": skipped_market_mismatch_count,
                }
            skipped_market_mismatch_count += 1

    for run_dir in run_dirs():
        if run_dir.resolve() in seen_dirs:
            continue
        searched_count += 1
        candidate = load_candidate(run_dir)
        if not _run_payload_matches_market(candidate, desired_market):
            skipped_market_mismatch_count += 1
            continue
        return load_selected(run_dir), {
            "requested": False,
            "source": "last_run_dir_or_mtime",
            "path": candidate.get("path"),
            "found": True,
            "market_filter": desired_market,
            "searched_count": searched_count,
            "skipped_market_mismatch_count": skipped_market_mismatch_count,
        }

    return None, {
        "requested": False,
        "source": "last_run_dir_or_mtime",
        "path": None,
        "found": False,
        "market_filter": desired_market,
        "searched_count": searched_count,
        "skipped_market_mismatch_count": skipped_market_mismatch_count,
    }


def _run_payload_has_scan(run_payload: dict[str, Any]) -> bool:
    state_raw = run_payload.get("state")
    state: dict[str, Any] = state_raw if isinstance(state_raw, dict) else {}
    tick_metrics = _json_payload(state.get("tick_metrics"))
    if tick_metrics.get("ran_scan") is True:
        return True

    tick_accounts_raw = tick_metrics.get("accounts")
    tick_account_items: list[Any] = []
    if isinstance(tick_accounts_raw, dict):
        tick_account_items = list(tick_accounts_raw.values())
    elif isinstance(tick_accounts_raw, list):
        tick_account_items = tick_accounts_raw
    if any(isinstance(item, dict) and item.get("ran_scan") is True for item in tick_account_items):
        return True

    if _json_payload(state.get("last_run")).get("ran_scan") is True:
        return True

    accounts_raw = run_payload.get("accounts")
    accounts: dict[str, Any] = accounts_raw if isinstance(accounts_raw, dict) else {}
    for item in accounts.values():
        if isinstance(item, dict) and _json_payload(item.get("last_run")).get("ran_scan") is True:
            return True
    return False


def _normalize_market(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    if not text:
        return None
    if text in {"US", "USA"}:
        return "US"
    if text in {"HK", "HKG", "HKEX"}:
        return "HK"
    return None


def _collect_market_values(value: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, bool):
                if item:
                    market = _normalize_market(key)
                    if market:
                        out.add(market)
                continue
            out.update(_collect_market_values(item))
        return out
    if isinstance(value, (list, tuple, set)):
        for item in value:
            out.update(_collect_market_values(item))
        return out
    market = _normalize_market(value)
    if market:
        out.add(market)
    return out


def _desired_runtime_market(payload: dict[str, Any], cfg: dict[str, Any], *, config_path: Path) -> str | None:
    for value in (payload.get("config_key"),):
        market = _normalize_market(value)
        if market:
            return market

    payload_markets = _collect_market_values(payload.get("markets"))
    if len(payload_markets) == 1:
        return next(iter(payload_markets))

    symbol_markets: set[str] = set()
    symbols_raw = cfg.get("symbols")
    if isinstance(symbols_raw, list):
        for item in symbols_raw:
            if isinstance(item, dict):
                symbol_markets.update(_collect_market_values(item.get("market")))
    if len(symbol_markets) == 1:
        return next(iter(symbol_markets))

    name = config_path.name.lower()
    if "config.us" in name or name.startswith("us."):
        return "US"
    if "config.hk" in name or name.startswith("hk."):
        return "HK"
    return None


def _run_payload_markets(run_payload: dict[str, Any]) -> set[str]:
    state_raw = run_payload.get("state")
    state: dict[str, Any] = state_raw if isinstance(state_raw, dict) else {}
    payloads: list[dict[str, Any]] = [
        _json_payload(state.get("tick_metrics")),
        _json_payload(state.get("last_run")),
    ]
    tick_metrics = payloads[0]
    scheduler_decision = tick_metrics.get("scheduler_decision")
    if isinstance(scheduler_decision, dict):
        payloads.append(scheduler_decision)

    accounts_raw = run_payload.get("accounts")
    accounts: dict[str, Any] = accounts_raw if isinstance(accounts_raw, dict) else {}
    for item in accounts.values():
        if isinstance(item, dict):
            payloads.append(_json_payload(item.get("last_run")))

    markets: set[str] = set()
    for item in payloads:
        for key in (
            "market",
            "markets",
            "market_key",
            "config_key",
            "markets_to_run",
            "scheduler_markets",
            "scheduler_market",
        ):
            if key in item:
                markets.update(_collect_market_values(item.get(key)))
    return markets


def _run_payload_matches_market(run_payload: dict[str, Any], desired_market: str | None) -> bool:
    if desired_market is None:
        return True
    observed_markets = _run_payload_markets(run_payload)
    return not observed_markets or desired_market in observed_markets


def _latest_run_auto_close_failures(latest_run_payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(latest_run_payload, dict):
        return []
    accounts = _dict(latest_run_payload.get("accounts"))
    failures: list[dict[str, Any]] = []
    for account, item in accounts.items():
        payload = _dict(item)
        maintenance = _json_payload(payload.get("expired_position_maintenance"))
        if not maintenance:
            continue
        raw_errors = maintenance.get("errors")
        errors = [str(err) for err in raw_errors if str(err).strip()] if isinstance(raw_errors, list) else []
        mode = str(maintenance.get("mode") or "").strip().lower()
        status = str(maintenance.get("status") or "").strip().lower()
        reason = str(maintenance.get("reason") or "").strip()
        if mode not in {"error", "failed"} and status != "failed" and not errors:
            continue
        failures.append(
            {
                "account": str(account),
                "reason": reason or (errors[0] if errors else mode or status or "unknown"),
                "errors": errors,
            }
        )
    return failures


def _run_dirs_newest_first(runs_root: Path) -> list[Path]:
    if not runs_root.exists() or not runs_root.is_dir():
        return []
    dirs: list[Path] = []
    for item in runs_root.iterdir():
        if item.is_dir():
            dirs.append(item)
    return sorted(dirs, key=lambda item: (item.stat().st_mtime, item.name), reverse=True)


def _latest_scanned_run_payload(
    *,
    run_dirs: Callable[[], list[Path]],
    load_candidate: Callable[[Path], dict[str, Any]],
    load_selected: Callable[[Path], dict[str, Any]],
    desired_market: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    searched_count = 0
    skipped_market_mismatch_count = 0
    for run_dir in run_dirs():
        searched_count += 1
        candidate = load_candidate(run_dir)
        if not _run_payload_matches_market(candidate, desired_market):
            skipped_market_mismatch_count += 1
            continue
        if _run_payload_has_scan(candidate):
            return load_selected(run_dir), {
                "source": "runs_root_mtime",
                "searched_count": searched_count,
                "market_filter": desired_market,
                "skipped_market_mismatch_count": skipped_market_mismatch_count,
                "found": True,
                "path": candidate.get("path"),
            }
    return None, {
        "source": "runs_root_mtime",
        "searched_count": searched_count,
        "market_filter": desired_market,
        "skipped_market_mismatch_count": skipped_market_mismatch_count,
        "found": False,
        "path": None,
    }


@_service_status_read_scope()
@_secret_status_read_scope()
def private_runtime_status_tool(
    payload: dict[str, Any],
    *,
    load_runtime_config: Callable[..., tuple[Path, dict[str, Any]]],
    normalize_accounts: Callable[..., list[str]],
    accounts_from_config: Callable[[dict[str, Any]], list[str]],
    read_json_object_or_empty: Callable[[Path], dict[str, Any]],
    repo_base: Callable[[], Path],
    mask_path: Callable[[Any], str | None],
    include_legacy_llm_diagnostics: bool | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    base = repo_base().resolve()
    payload, profile_meta, explicit_profile = _merge_explicit_service_profile(payload, base=base)
    config_path, cfg = load_runtime_config(
        config_key=payload.get("config_key"),
        config_path=payload.get("config_path"),
        require_identity=False,
    )
    portfolio_raw = cfg.get("portfolio")
    portfolio_cfg = cast(dict[str, Any], portfolio_raw) if isinstance(portfolio_raw, dict) else {}
    data_config_ref = resolve_data_config_ref(payload, portfolio_cfg)
    if data_config_ref:
        data_config_path = Path(data_config_ref).expanduser()
        if not data_config_path.is_absolute():
            data_config_path = (config_path.parent / data_config_path).resolve()
    else:
        data_config_path = (config_path.parent / "portfolio.runtime.json").resolve()
    ledger_store = ledger_store_payload(data_config_path)
    ledger_runtime_root = Path(str(ledger_store.get("runtime_root") or base)).expanduser()
    payload, profile_meta, runtime_profile = _merge_runtime_service_profile(
        payload,
        base=base,
        runtime_root=ledger_runtime_root,
        existing_profile_meta=profile_meta,
    )
    accounts = normalize_accounts(payload.get("accounts"), fallback=tuple(accounts_from_config(cfg)))

    desired_market = _desired_runtime_market(payload, cfg, config_path=config_path)
    wheel_activation_readiness = build_wheel_activation_readiness(
        config=cfg,
        market=desired_market,
        accounts=accounts,
        sqlite_path=ledger_store.get("sqlite_path"),
    )
    wheel_activation_observed_at = datetime.now(timezone.utc).isoformat()
    activation_data = {
        "config": {"config_path": mask_path(config_path), "accounts": accounts,
                   "config_key": payload.get("config_key")},
        "wheel_activation_readiness": wheel_activation_readiness,
        "wheel_activation_observed_at": wheel_activation_observed_at,
    }
    if payload.get("view") == "wheel_activation":
        return activation_data, [], {"config_path": mask_path(config_path)}

    report_dir = _resolve_under_base(
        payload.get("report_dir"),
        base=base,
        default=base / "output_shared" / "reports",
    )
    state_dir = _resolve_under_base(
        payload.get("state_dir"),
        base=base,
        default=base / "output_shared" / "state",
    )
    shared_state_dir = _resolve_under_base(
        payload.get("shared_state_dir"),
        base=base,
        default=base / "output_shared" / "state",
    )
    accounts_root = _resolve_under_base(
        payload.get("accounts_root"),
        base=base,
        default=base / "output_accounts",
    )
    runs_root = _resolve_under_base(
        payload.get("runs_root"),
        base=base,
        default=base / "output_runs",
    )
    max_notification_chars = int(payload.get("max_notification_chars") or 4000)
    max_run_age_minutes = int(payload.get("max_run_age_minutes") or 60)
    trigger_context = build_trigger_context(payload, environ={})

    shared_last_run = _json_file_info(
        shared_state_dir / "last_run.json",
        base=base,
        read_json_object_or_empty=read_json_object_or_empty,
    )
    option_positions_context = _json_file_info(
        state_dir / "option_positions_context.json",
        base=base,
        read_json_object_or_empty=read_json_object_or_empty,
    )
    projection_verify = _json_file_info(
        ledger_runtime_root / "output_shared" / "state" / "option_positions" / "current" / "projection_verify.latest.json",
        base=base,
        read_json_object_or_empty=read_json_object_or_empty,
    )
    upgrade_status = _json_file_info(
        ledger_runtime_root / "upgrade_status.json",
        base=base,
        read_json_object_or_empty=read_json_object_or_empty,
    )
    compatibility_notification = _compatibility_notification_info(
        report_dir / "symbols_notification.txt",
        base=base,
        max_chars=max_notification_chars,
    )
    try:
        intake_cfg = resolve_trade_intake_config(cfg)
        intake_section_raw = cfg.get("trade_intake")
        intake_section: dict[str, Any] = intake_section_raw if isinstance(intake_section_raw, dict) else {}
        explicit_intake_paths = any(
            payload.get(key)
            for key in ("trade_intake_status_path", "trade_intake_state_path", "trade_intake_audit_path")
        )
        default_intake_status_path = (
            _path_from_config(intake_cfg["status_path"], base=base)
            if "status_path" in intake_section
            else state_dir / "auto_trade_intake_status.json"
        )
        default_intake_state_path = (
            _path_from_config(intake_cfg["state_path"], base=base)
            if "state_path" in intake_section
            else state_dir / "auto_trade_intake_state.json"
        )
        default_intake_audit_path = (
            _path_from_config(intake_cfg["audit_path"], base=base)
            if "audit_path" in intake_section
            else state_dir / "auto_trade_intake_audit.jsonl"
        )
        source_infos: list[dict[str, Any]] = []
        sources_raw = intake_cfg.get("sources")
        sources = sources_raw if isinstance(sources_raw, list) else []
        if sources and not explicit_intake_paths:
            with trade_intake_preview_read_scope():
                for source in sources:
                    if not isinstance(source, dict):
                        continue
                    if source.get("account") and source["account"] not in accounts:
                        continue
                    source_status_path = _trade_intake_source_path(
                        source.get("status_path"),
                        base=base,
                        state_dir=state_dir,
                    )
                    source_state_path = _trade_intake_source_path(
                        source.get("state_path"),
                        base=base,
                        state_dir=state_dir,
                    )
                    source_audit_path = _trade_intake_source_path(
                        source.get("audit_path"),
                        base=base,
                        state_dir=state_dir,
                    )
                    status_info = _json_file_info(
                        source_status_path,
                        base=base,
                        read_json_object_or_empty=read_json_object_or_empty,
                    )
                    state_info = _trade_intake_state_info(
                        source_state_path,
                        base=base,
                    )
                    audit_info = _file_info(
                        source_audit_path,
                        base=base,
                    )
                    state_json = state_info.get("json")
                    status_json = status_info.get("json")
                    state_payload: dict[str, Any] = state_json if isinstance(state_json, dict) else {}
                    status_payload: dict[str, Any] = status_json if isinstance(status_json, dict) else {}
                    source_summary = _trade_intake_summary(state_payload, status_payload,
                        accounts=[source["account"]] if source.get("account") else accounts,
                        source=source.get("id"), market=desired_market)
                    if not source.get("enabled"):
                        source_summary["attribution_observations"] = []
                    source_summary.update(_trade_intake_state_availability([
                        {"enabled": bool(source.get("enabled")), "state": state_info},
                    ]))
                    source_summary.update(
                        _trade_intake_reconciliation_summaries(
                            state_path=source_state_path,
                            audit_path=source_audit_path,
                            ledger_store=ledger_store,
                        )
                    )
                    source_infos.append(
                        {
                            "id": source.get("id"),
                            "account": source.get("account"),
                            "enabled": bool(source.get("enabled")),
                            "mode": source.get("mode"),
                            "host": source.get("host"),
                            "port": source.get("port"),
                            "runtime_identity": str(ledger_runtime_root.resolve()),
                            "status": status_info,
                            "state": state_info,
                            "audit": audit_info,
                            "summary": source_summary,
                        }
                    )

        if source_infos:
            if len(source_infos) == 1:
                trade_intake_status = dict(source_infos[0]["status"])
                trade_intake_state = dict(source_infos[0]["state"])
                trade_intake_audit = dict(source_infos[0]["audit"])
                trade_intake_summary = dict(source_infos[0]["summary"])
            else:
                trade_intake_status = {
                    "exists": any(bool(item["status"].get("exists")) for item in source_infos),
                    "source_count": len(source_infos),
                }
                trade_intake_state = {
                    "exists": any(bool(item["state"].get("exists")) for item in source_infos),
                    "source_count": len(source_infos),
                }
                trade_intake_audit = {
                    "exists": any(bool(item["audit"].get("exists")) for item in source_infos),
                    "source_count": len(source_infos),
                }
                trade_intake_summary = _aggregate_trade_intake_summaries([dict(item["summary"]) for item in source_infos])
        else:
            trade_intake_status = _json_file_info(
                _path_from_config(payload.get("trade_intake_status_path"), base=base) if payload.get("trade_intake_status_path") else default_intake_status_path,
                base=base,
                read_json_object_or_empty=read_json_object_or_empty,
            )
            trade_intake_state = _trade_intake_state_info(
                _path_from_config(payload.get("trade_intake_state_path"), base=base) if payload.get("trade_intake_state_path") else default_intake_state_path,
                base=base,
            )
            trade_intake_audit = _file_info(
                _path_from_config(payload.get("trade_intake_audit_path"), base=base) if payload.get("trade_intake_audit_path") else default_intake_audit_path,
                base=base,
            )
            trade_intake_state_json = trade_intake_state.get("json")
            trade_intake_status_json = trade_intake_status.get("json")
            trade_intake_state_payload: dict[str, Any] = trade_intake_state_json if isinstance(trade_intake_state_json, dict) else {}
            trade_intake_status_payload: dict[str, Any] = trade_intake_status_json if isinstance(trade_intake_status_json, dict) else {}
            trade_intake_summary = _trade_intake_summary(trade_intake_state_payload, trade_intake_status_payload,
                                                       accounts=accounts, market=desired_market)
            resolved_legacy_state_path = (
                _path_from_config(payload.get("trade_intake_state_path"), base=base)
                if payload.get("trade_intake_state_path")
                else default_intake_state_path
            )
            resolved_legacy_audit_path = (
                _path_from_config(payload.get("trade_intake_audit_path"), base=base)
                if payload.get("trade_intake_audit_path")
                else default_intake_audit_path
            )
            trade_intake_summary.update(_trade_intake_reconciliation_summaries(
                state_path=resolved_legacy_state_path,
                audit_path=resolved_legacy_audit_path,
                ledger_store=ledger_store,
            ))
        trade_intake_summary.update(_trade_intake_state_availability(
            source_infos or [{"enabled": bool(intake_cfg["enabled"]), "state": trade_intake_state}]
        ))
        trade_intake = {
            "enabled": bool(intake_cfg["enabled"]),
            "mode": intake_cfg["mode"],
            "receipt": dict(intake_cfg.get("receipt") or {}),
            "status": trade_intake_status,
            "state": trade_intake_state,
            "audit": trade_intake_audit,
            "summary": trade_intake_summary,
            **({"sources": source_infos} if source_infos else {}),
        }
    except ValueError as exc:
        trade_intake = {
            "enabled": False,
            "config_error": str(exc),
            "summary": {"listener_status": None},
        }

    account_status: dict[str, Any] = {}
    for account in accounts:
        account_root = (accounts_root / account).resolve()
        account_compatibility_notification = _compatibility_notification_info(
            account_root / "reports" / "symbols_notification.txt",
            base=base,
            max_chars=max_notification_chars,
        )
        account_status[account] = {
            "last_run": _json_file_info(
                account_root / "state" / "last_run.json",
                base=base,
                read_json_object_or_empty=read_json_object_or_empty,
            ),
            "option_positions_context": _json_file_info(
                account_root / "state" / "option_positions_context.json",
                base=base,
                read_json_object_or_empty=read_json_object_or_empty,
            ),
            "compatibility_notification": account_compatibility_notification,
            "notification": _deprecated_notification_alias(account_compatibility_notification),
        }

    history_files: dict[Path, dict[str, Any]] = {}
    history_candidates: dict[Path, dict[str, Any]] = {}
    history_selected: dict[Path, dict[str, Any]] = {}
    history_dirs: list[Path] | None = None

    def read_history_file(path: Path) -> dict[str, Any]:
        key = path.resolve()
        if key not in history_files:
            history_files[key] = _json_file_info(path, base=base, read_json_object_or_empty=read_json_object_or_empty)
        return history_files[key]

    def history_run_dirs() -> list[Path]:
        nonlocal history_dirs
        if history_dirs is None:
            history_dirs = _run_dirs_newest_first(runs_root)
        return history_dirs

    def load_history_candidate(run_dir: Path) -> dict[str, Any]:
        key = run_dir.resolve()
        if key not in history_candidates:
            history_candidates[key] = _run_selection_payload(
                run_dir, accounts=accounts, base=base, read_file_info=read_history_file,
            )
        return history_candidates[key]

    def load_history_selected(run_dir: Path) -> dict[str, Any]:
        key = run_dir.resolve()
        if key not in history_selected:
            history_selected[key] = _run_payload(
                run_dir, accounts=accounts, base=base, read_file_info=read_history_file,
                max_notification_chars=max_notification_chars,
            )
        return history_selected[key]

    pointer_path = shared_state_dir / "last_run_dir.txt"
    requested_run, latest_run_selection = _requested_run_dir_from_payload(payload, base=base, runs_root=runs_root)
    latest_run_payload: dict[str, Any] | None = None
    if latest_run_selection.get("requested"):
        if requested_run is not None:
            latest_run_payload = load_history_selected(requested_run)
    else:
        latest_run_payload, latest_run_selection = _latest_run_payload_for_market(
            base=base,
            pointer_path=pointer_path,
            run_dirs=history_run_dirs,
            load_candidate=load_history_candidate,
            load_selected=load_history_selected,
            desired_market=desired_market,
        )

    prefetch_summary = _latest_run_prefetch_summary(latest_run_payload)
    latest_scanned_run_payload, latest_scanned_run_selection = _latest_scanned_run_payload(
        run_dirs=history_run_dirs,
        load_candidate=load_history_candidate,
        load_selected=load_history_selected,
        desired_market=desired_market,
    )
    latest_scanned_prefetch_summary = _latest_run_prefetch_summary(latest_scanned_run_payload)

    warnings: list[str] = []
    warning_codes: list[str] = []
    if trade_intake.get("enabled"):
        observation_health = attribution_observation_health(
            _dict(trade_intake.get("summary")).get("attribution_observations", []),
            now=datetime.now(timezone.utc), max_age_seconds=DEFAULT_LISTENER_HEARTBEAT_SECONDS * 2)
        if observation_health != "pass":
            warning_codes.append("ATTRIBUTION_OBSERVATION_UNAVAILABLE" if observation_health == "warn"
                                 else "ATTRIBUTION_OBSERVATION_UNKNOWN")
            warnings.append("Trade attribution observation is unavailable or unverified; listener heartbeat is not query evidence.")
    if any(
        item.get("enabled")
        and _dict(item.get("state")).get("read_status") in {"invalid", "unreadable"}
        for item in trade_intake.get("sources") or [trade_intake]
    ):
        warning_codes.append("TRADE_INTAKE_STATE_UNAVAILABLE")
        warnings.append("Trade intake state is unavailable; state-derived counts cannot be verified.")
    if latest_run_selection.get("requested") and not latest_run_selection.get("found"):
        source = latest_run_selection.get("source")
        value = latest_run_selection.get("value")
        warnings.append(f"Requested runtime run not found: {source}={value}.")
    if not shared_last_run.get("exists"):
        warnings.append("No last_run.json found under output_shared/state.")
    if _dict(trade_intake.get("summary")).get("identity_review_required"):
        warning_codes.append("TRADE_INTAKE_IDENTITY_REVIEW_REQUIRED")
        warnings.append(
            "Trade intake has quarantined identity evidence; automatic replay is blocked. "
            "Verify broker account and environment before replay; inspect listener inbox.identity_attention."
        )
    auto_close_failures = _latest_run_auto_close_failures(latest_run_payload)
    if auto_close_failures:
        for item in auto_close_failures:
            warnings.append(f"Auto-close {item['account']} failed: {item['reason']}.")
        warning_codes.append("AUTO_CLOSE_FAILED")
    if str(trigger_context.get("delivery_mode") or "").lower() == "none":
        warnings.append("Outer delivery.mode is none; the task runner will not announce run output.")
    ledger_context_summary = _ledger_context_summary(option_positions_context)
    if ledger_context_summary.get("fail_closed"):
        warnings.append("Ledger shadow context is fail-closed; risk reads should be blocked until repaired.")
    notification_diagnosis = _notification_diagnosis(
        cfg=cfg,
        shared_last_run=shared_last_run,
        latest_run_payload=latest_run_payload,
        trigger_context=trigger_context,
    )
    notification_status = str(notification_diagnosis.get("status") or "")
    notification_warning_codes = {
        "sent_partial": "NOTIFICATION_PARTIAL_FAILURE",
        "send_failed_or_unconfirmed": "NOTIFICATION_DELIVERY_FAILED",
        "notification_route_missing": "NOTIFICATION_ROUTE_MISSING",
    }
    notification_warning_code = notification_warning_codes.get(notification_status)
    if notification_warning_code is not None:
        warnings.append(
            "Notification delivery is unhealthy: "
            f"{notification_status}: "
            f"{notification_diagnosis.get('reason')}"
        )
        warning_codes.append(notification_warning_code)
    if int(notification_diagnosis.get("duplicate_risk_count") or 0) > 0:
        warnings.append("Notification delivery has unresolved duplicate risk.")
        warning_codes.append("NOTIFICATION_DUPLICATE_RISK")
    notification_delivery = _notification_delivery_health(notification_diagnosis, trade_intake)
    system_alert_delivery = system_alert_delivery_status(base, state_path=shared_state_dir / "system_alerts.json")
    if system_alert_delivery["status"] == "degraded":
        warnings.append("System alert delivery is unconfirmed or its state is unreadable.")
        warning_codes.append(system_alert_delivery["reason_code"])
    upgrade_evaluation = _upgrade_status_evaluation(
        upgrade_status,
        base=base,
        runtime_root=ledger_runtime_root,
        payload=payload,
    )
    if upgrade_evaluation.get("status") == "remediated":
        warnings.append("Service upgrade previously failed but current release and restart services look remediated.")
        warning_codes.append("SERVICE_UPGRADE_REMEDIATED")
    elif upgrade_evaluation.get("status") == "historical_failed":
        warnings.append("Service upgrade status file contains a historical failure for a non-current target version.")
        warning_codes.append("SERVICE_UPGRADE_HISTORICAL_FAILED")
    elif upgrade_evaluation.get("runtime_failed"):
        warnings.append("Service upgrade status still indicates an unrecovered runtime failure.")
        warning_codes.append("SERVICE_UPGRADE_FAILED")

    service_profile_for_drift = _upgrade_service_profile(payload, runtime_root=ledger_runtime_root)
    service_profile_for_drift_map = service_profile_for_drift if isinstance(service_profile_for_drift, dict) else {}
    drift_profile_path = None
    if payload.get("profile_path"):
        drift_profile_path = Path(str(payload["profile_path"])).expanduser()
        if not drift_profile_path.is_absolute():
            drift_profile_path = (base / drift_profile_path).resolve()
    service_drift = service_drift_status(
        repo_root=service_profile_for_drift_map.get("repo_root") if service_profile_for_drift_map else None,
        runtime_root=service_profile_for_drift_map.get("runtime_root") or ledger_runtime_root,
        profile_path=drift_profile_path,
        profile=service_profile_for_drift_map if service_profile_for_drift_map else None,
    )
    service_drift_summary_raw = service_drift.get("summary")
    service_drift_summary: dict[str, Any] = service_drift_summary_raw if isinstance(service_drift_summary_raw, dict) else {}
    missing_required_units = [
        str(item)
        for item in service_drift_summary.get("missing_required_units") or service_drift.get("missing_required_units") or []
        if str(item).strip()
    ]
    if missing_required_units:
        warnings.append("Service drift detected: required maintenance units are missing: " + ", ".join(missing_required_units) + ".")
        warning_codes.append("SERVICE_DRIFT_REQUIRED_UNIT_MISSING")
    elif service_drift_summary.get("ok") is not True or service_drift_summary.get("status") == "warn":
        warnings.append("Service drift detected between current release, service profile, and installed units.")
        warning_codes.append("SERVICE_DRIFT")

    shared_last_run_json_raw = shared_last_run.get("json")
    shared_last_run_json: dict[str, Any] = shared_last_run_json_raw if isinstance(shared_last_run_json_raw, dict) else {}
    latest_status = shared_last_run_json.get("status") or shared_last_run_json.get("last_status")
    tick_health = _tick_health_from_artifacts(
        shared_state_dir=shared_state_dir,
        market=desired_market,
        account_status=account_status,
        read_json_object_or_empty=read_json_object_or_empty,
    )
    # Reuse the loaded file, not caller hints merged over its service inventory.
    # Explicit profile selection takes precedence over the default runtime file.
    tick_profile = explicit_profile if explicit_profile is not None else runtime_profile
    if tick_profile is None:
        tick_profile = service_profile_for_drift_map
    tick_health["scheduled"] = _scheduled_tick_configured(tick_profile, market=desired_market)
    if (
        bool(payload.get("include_service_status")) and tick_health["scheduled"]
        and str(tick_profile.get("service_provider") or "").strip().lower() == "systemd"
    ):
        unit_status = _tick_unit_execution_status(tick_health["market"])
        if unit_status == "failed" and tick_health["status"] == "ok":
            tick_health = {**tick_health, "status": "failed", "reason_code": "TICK_SERVICE_FAILED"}
        elif unit_status == "unknown" and tick_health["status"] == "ok":
            tick_health = {**tick_health, "status": "unknown", "reason_code": "TICK_SERVICE_UNAVAILABLE"}
    if tick_health["status"] in {"failed", "evidence_incomplete"}:
        warnings.append("Scheduled Tick failed: " + str(tick_health["reason_code"]))
        warning_codes.append(str(tick_health["reason_code"]))
    elif tick_health["status"] == "unknown" and tick_health["scheduled"]:
        warnings.append("Scheduled Tick state is unknown: " + str(tick_health["reason_code"]))
        warning_codes.append(str(tick_health["reason_code"]))
    env_file_path = _bot_env_file_path_from_payload(payload, base=base)
    effective_env, environment = build_effective_env_with_status(
        repo_root=base,
        env_file=env_file_path,
        mask_path=mask_path,
    )
    env_file_warnings = _runtime_status_env_file_warnings(effective_env)
    environment["warnings"] = env_file_warnings
    if env_file_warnings:
        warnings.extend(env_file_warnings)
        warning_codes.append("ENV_FILE")
    include_legacy_llm = _parse_legacy_llm_diagnostics_flag(
        payload,
        explicit=include_legacy_llm_diagnostics,
        default=True,
    )
    bot_runtime = _bot_runtime_summary(
        base=base,
        runtime_root=ledger_runtime_root,
        payload=payload,
        mask_path=mask_path,
        include_legacy_llm_diagnostics=include_legacy_llm,
    )
    channel_status = build_channel_status(
        base=base,
        runtime_root=ledger_runtime_root,
        payload=payload,
        environ=effective_env.values,
        mask_path=mask_path,
        include_service_status=bool(payload.get("include_service_status", False)),
    )
    channel_health_raw = channel_status.get("channels")
    channel_health = channel_health_raw if isinstance(channel_health_raw, dict) else {}

    config_authority = _config_authority_payload(
        cfg,
        config_path=config_path,
        config_key=payload.get("config_key"),
        base=base,
        mask_path=mask_path,
    )
    service_profile = _service_profile_summary(payload)
    if has_group_query_deployment(explicit_profile or runtime_profile or {}):
        service_profile["manual_review_required"] = GROUP_QUERY_REVIEW
    if profile_meta is not None:
        service_profile["profile"] = profile_meta

    data: dict[str, Any] = {
        **activation_data,
        "config_authority": config_authority,
        "notification_authority": _notification_authority_payload(),
        "paths": {
            "report_dir": _relative_path(report_dir, base=base),
            "state_dir": _relative_path(state_dir, base=base),
            "shared_state_dir": _relative_path(shared_state_dir, base=base),
            "accounts_root": _relative_path(accounts_root, base=base),
            "runs_root": _relative_path(runs_root, base=base),
        },
        "ledger_store": ledger_store,
        "shared": {
            "last_run": shared_last_run,
            "last_run_dir": _path_pointer_file_info(pointer_path, base=base),
            "compatibility_notification": compatibility_notification,
            "notification": _deprecated_notification_alias(compatibility_notification),
        },
        "trade_intake": trade_intake,
        "option_positions_context": {
            "last": option_positions_context,
            "ledger": ledger_context_summary,
        },
        "projection_verify": projection_verify,
        "service_upgrade": {**upgrade_status, "evaluation": upgrade_evaluation},
        "service_drift": service_drift,
        "tick_health": tick_health,
        "accounts": account_status,
        "latest_run_selection": latest_run_selection,
        "latest_run": latest_run_payload,
        "latest_scanned_run_selection": latest_scanned_run_selection,
        "latest_scanned_run": latest_scanned_run_payload,
        "required_data_prefetch": prefetch_summary,
        "latest_scanned_run_required_data_prefetch": latest_scanned_prefetch_summary,
        "trigger_context": trigger_context,
        "notification_diagnosis": notification_diagnosis,
        "notification_delivery": notification_delivery,
        "system_alert_delivery": system_alert_delivery,
        "environment": environment,
        "channel_status": channel_status,
        "channel_health": channel_health,
        "account_summary": {},
        "freshness": {},
        "service_profile": service_profile,
        "bot_runtime": bot_runtime,
        "summary": {
            "ok": not warnings,
            "warning_count": len(warnings),
            "warning_codes": warning_codes,
            "latest_status": latest_status,
            "tick_health_status": tick_health["status"],
            "tick_health_reason_code": tick_health["reason_code"],
        },
    }
    data["account_summary"] = _account_summary(data)
    data["freshness"] = _freshness_from_runtime_status(data, max_age_minutes=max_run_age_minutes)
    data["summary"]["config_authority_ok"] = bool(config_authority.get("ok"))
    data["summary"]["config_authority_reason"] = config_authority.get("stale_or_invalid_reason")
    data["summary"]["freshness_status"] = data["freshness"].get("status")
    data["summary"]["notification_status"] = notification_diagnosis.get(
        "status"
    )
    data["summary"]["notification_delivery_status"] = notification_delivery["status"]
    data["summary"]["notification_reason"] = notification_diagnosis.get(
        "reason"
    )
    data["summary"]["notification_send_attempted_count"] = (
        notification_diagnosis.get("send_attempted_count")
    )
    data["summary"]["notification_send_confirmed_count"] = (
        notification_diagnosis.get("send_confirmed_count")
    )
    data["summary"]["notification_send_failed_count"] = (
        notification_diagnosis.get("send_failed_count")
    )
    data["summary"]["account_count"] = data["account_summary"].get("account_count")
    data["summary"]["latest_run_path"] = latest_run_payload.get("path") if latest_run_payload else None
    data["summary"]["latest_scanned_run_path"] = latest_scanned_run_payload.get("path") if latest_scanned_run_payload else None
    data["summary"]["prefetch_available"] = prefetch_summary.get("available")
    data["summary"]["prefetch_bottleneck"] = prefetch_summary.get("primary_bottleneck")
    data["summary"]["latest_scanned_run_prefetch_available"] = latest_scanned_prefetch_summary.get("available")
    data["summary"]["latest_scanned_run_prefetch_bottleneck"] = latest_scanned_prefetch_summary.get("primary_bottleneck")
    data["summary"]["ledger_status"] = ledger_context_summary.get("status")
    data["summary"]["ledger_fail_closed"] = bool(ledger_context_summary.get("fail_closed"))
    data["summary"]["ledger_sqlite_path"] = ledger_store.get("sqlite_path")
    data["summary"]["ledger_trade_event_count"] = ledger_store.get("trade_event_count")
    data["summary"]["ledger_position_lot_count"] = ledger_store.get("position_lot_count")
    data["summary"]["wheel_activation_monitoring_gate"] = wheel_activation_readiness.get("monitoring_gate")
    data["summary"]["wheel_activation_reason_code"] = wheel_activation_readiness.get("reason_code")
    data["summary"]["wheel_activation_enabled_account_count"] = wheel_activation_readiness.get(
        "enabled_account_count"
    )
    projection_verify_json = projection_verify.get("json") if isinstance(projection_verify.get("json"), dict) else {}
    data["summary"]["projection_verify_ok"] = projection_verify_json.get("ok") if projection_verify_json else None
    data["summary"]["projection_verify_mode"] = projection_verify_json.get("mode_used") if projection_verify_json else None
    upgrade_json = upgrade_status.get("json") if isinstance(upgrade_status.get("json"), dict) else {}
    data["summary"]["service_upgrade_status"] = upgrade_evaluation.get("status") or (upgrade_json.get("status") if upgrade_json else None)
    data["summary"]["service_upgrade_historical_status"] = upgrade_evaluation.get("historical_status")
    data["summary"]["service_upgrade_target_version"] = upgrade_evaluation.get("target_version") or (upgrade_json.get("target_version") if upgrade_json else None)
    data["summary"]["service_upgrade_current_version"] = upgrade_evaluation.get("current_version")
    data["summary"]["service_upgrade_error"] = upgrade_evaluation.get("error")
    data["summary"]["service_upgrade_runtime_failed"] = bool(upgrade_evaluation.get("runtime_failed"))
    data["summary"]["service_upgrade_reason"] = upgrade_evaluation.get("reason")
    data["summary"]["service_upgrade_failed_services"] = upgrade_evaluation.get("failed_services")
    data["summary"]["service_upgrade_remediation"] = upgrade_evaluation.get("remediation")
    data["summary"]["service_drift_status"] = service_drift_summary.get("status")
    data["summary"]["service_drift_missing_units"] = service_drift.get("missing_installed_units")
    data["summary"]["service_drift_missing_required_units"] = missing_required_units
    data["summary"]["env_file"] = environment.get("env_file")
    data["summary"]["env_file_loaded"] = bool(environment.get("env_file_loaded"))
    bot_config_summary = bot_runtime.get("config") if isinstance(bot_runtime.get("config"), dict) else {}
    bot_llm_summary = bot_runtime.get("llm") if isinstance(bot_runtime.get("llm"), dict) else {}
    bot_audit_summary = bot_runtime.get("audit") if isinstance(bot_runtime.get("audit"), dict) else {}
    bot_latest = bot_audit_summary.get("latest") if isinstance(bot_audit_summary.get("latest"), dict) else {}
    data["summary"]["bot_enabled"] = bool(bot_config_summary.get("enabled"))
    data["summary"]["bot_llm_enabled"] = bool(bot_llm_summary.get("enabled"))
    data["summary"]["bot_llm_provider"] = bot_llm_summary.get("provider")
    data["summary"]["bot_latest_route"] = bot_latest.get("route")
    data["summary"]["bot_latest_intent"] = bot_latest.get("intent_name")
    data["summary"]["bot_latest_llm_reason"] = bot_latest.get("llm_reason")
    wechat_health = channel_health.get("wechat_clawbot") if isinstance(channel_health.get("wechat_clawbot"), dict) else {}
    data["summary"]["wechat_clawbot_configured"] = bool(wechat_health.get("configured"))
    data["summary"]["wechat_clawbot_available"] = bool(wechat_health.get("available"))
    data["summary"]["wechat_clawbot_allowed_senders_configured"] = bool(wechat_health.get("allowed_senders_configured"))
    data["summary"]["wechat_clawbot_bot_token_configured"] = bool(wechat_health.get("bot_token_configured"))
    return data, warnings, {"config_path": mask_path(config_path)}


def runtime_status_tool(
    payload: dict[str, Any],
    *,
    load_runtime_config: Callable[..., tuple[Path, dict[str, Any]]],
    normalize_accounts: Callable[..., list[str]],
    accounts_from_config: Callable[[dict[str, Any]], list[str]],
    read_json_object_or_empty: Callable[[Path], dict[str, Any]],
    repo_base: Callable[[], Path],
    mask_path: Callable[[Any], str | None],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """Return the status-safe public projection of the private runtime collector."""

    include_legacy_llm = _parse_legacy_llm_diagnostics_flag(
        payload,
        default=False,
    )
    data, warnings, meta = private_runtime_status_tool(
        payload,
        load_runtime_config=load_runtime_config,
        normalize_accounts=normalize_accounts,
        accounts_from_config=accounts_from_config,
        read_json_object_or_empty=read_json_object_or_empty,
        repo_base=repo_base,
        mask_path=mask_path,
        include_legacy_llm_diagnostics=include_legacy_llm,
    )
    if payload.get("view") == "wheel_activation":
        readiness = _status_safe_wheel_activation_readiness(data.get("wheel_activation_readiness"))
        observed_at = data.get("wheel_activation_observed_at")
        readable = readiness.get("storage_status") in {"available", "not_required"}
        return {
            "scope": {"config_key": readiness.get("market"),
                      "accounts": _dict(data.get("config")).get("accounts", []),
                      "view": "wheel_activation"},
            "wheel_activation_readiness": readiness,
            "freshness": {
                "status": "current" if readable and observed_at else "unknown",
                **({"as_of": observed_at} if observed_at else {}),
            },
        }, [], meta
    public_data = _status_safe_runtime_payload(data)
    warning_codes = _string_list(public_data.get("summary", {}).get("warning_codes"))
    public_warnings = [f"runtime_status:{code}" for code in warning_codes]
    if warnings and not public_warnings:
        public_warnings = ["runtime_status:WARNING"]
    return public_data, public_warnings, meta


def _status_safe_runtime_payload(data: dict[str, Any]) -> dict[str, Any]:
    summary = _pick(
        data.get("summary"),
        {
            "ok",
            "warning_count",
            "warning_codes",
            "latest_status",
            "tick_health_status",
            "tick_health_reason_code",
            "freshness_status",
            "notification_status",
            "notification_delivery_status",
            "notification_reason",
            "notification_send_attempted_count",
            "notification_send_confirmed_count",
            "notification_send_failed_count",
            "account_count",
            "prefetch_available",
            "prefetch_bottleneck",
            "latest_scanned_run_prefetch_available",
            "latest_scanned_run_prefetch_bottleneck",
            "ledger_status",
            "ledger_fail_closed",
            "ledger_trade_event_count",
            "ledger_position_lot_count",
            "wheel_activation_monitoring_gate",
            "wheel_activation_reason_code",
            "wheel_activation_enabled_account_count",
            "projection_verify_ok",
            "projection_verify_mode",
            "service_upgrade_status",
            "service_upgrade_historical_status",
            "service_upgrade_target_version",
            "service_upgrade_current_version",
            "service_upgrade_runtime_failed",
            "service_upgrade_reason",
            "service_drift_status",
            "bot_enabled",
            "bot_llm_enabled",
            "bot_llm_provider",
            "bot_latest_route",
            "bot_latest_intent",
            "bot_latest_llm_reason",
            "wechat_clawbot_configured",
            "wechat_clawbot_available",
            "wechat_clawbot_allowed_senders_configured",
            "wechat_clawbot_bot_token_configured",
        },
    )
    latest_run = _dict(data.get("latest_run"))
    latest_scanned_run = _dict(data.get("latest_scanned_run"))
    summary["latest_run_id"] = _path_name(latest_run.get("path"))
    summary["latest_scanned_run_id"] = _path_name(latest_scanned_run.get("path"))
    latest_run_selection = _status_safe_run_selection(data.get("latest_run_selection"))
    latest_scanned_run_selection = _status_safe_run_selection(data.get("latest_scanned_run_selection"))
    if summary.get("latest_run_id"):
        latest_run_selection["run_id"] = summary["latest_run_id"]
    if summary.get("latest_scanned_run_id"):
        latest_scanned_run_selection["run_id"] = summary["latest_scanned_run_id"]

    projection_verify = _status_safe_file_info(data.get("projection_verify"))
    if summary.get("projection_verify_ok") is not None:
        projection_verify["ok"] = bool(summary["projection_verify_ok"])
    if summary.get("projection_verify_mode") is not None:
        projection_verify["mode"] = summary["projection_verify_mode"]

    notification_diagnosis = _pick(
        data.get("notification_diagnosis"),
        {
            "status",
            "reason",
            "trigger_observed",
            "trigger_source",
            "timeout_seconds",
            "outer_delivery_mode",
            "outer_announce_expected",
            "scheduler_should_run_scan",
            "scheduler_should_notify",
            "scheduler_reason",
            "no_send",
            "account_messages_count",
            "send_attempted_count",
            "send_confirmed_count",
            "send_failed_count",
            "ambiguous_send_count",
            "duplicate_risk_count",
            "final_reason",
        },
    )
    notification_route = _pick(
        _dict(data.get("notification_diagnosis")).get("notification_route"),
        {"channel", "provider", "configured", "target_configured"},
    )
    if notification_route:
        notification_diagnosis["notification_route"] = notification_route

    account_summary = _status_safe_account_summary(data.get("account_summary"))
    return {
        "schema_version": "runtime-status-public.v2",
        "config": _pick(data.get("config"), {"accounts", "config_key"}),
        "config_authority": _status_safe_config_authority(data.get("config_authority")),
        "notification_authority": _dict(data.get("notification_authority")),
        "ledger_store": _pick(
            data.get("ledger_store"),
            {
                "db_exists",
                "db_size_bytes",
                "position_lot_count",
                "trade_event_count",
                "runtime_root_source",
                "sqlite_path_source",
            },
        ),
        "wheel_activation_readiness": _status_safe_wheel_activation_readiness(
            data.get("wheel_activation_readiness")
        ),
        "shared": _status_safe_shared(data.get("shared")),
        "trade_intake": _status_safe_trade_intake(data.get("trade_intake")),
        "option_positions_context": {
            "last": _status_safe_file_info(_dict(data.get("option_positions_context")).get("last")),
            "ledger": _pick(
                _dict(data.get("option_positions_context")).get("ledger"),
                {
                    "available",
                    "status",
                    "reason",
                    "read_model",
                    "fail_closed",
                    "source_record_count",
                    "imported_event_count",
                    "lot_count",
                    "open_lot_count",
                    "view_count",
                },
            ),
        },
        "projection_verify": projection_verify,
        "service_upgrade": _status_safe_service_upgrade(data.get("service_upgrade")),
        "service_drift": _status_safe_service_drift(data.get("service_drift")),
        "tick_health": _pick(data.get("tick_health"), {"status", "reason_code", "market", "observed_at_utc", "run_id", "scheduled"}),
        "accounts": _status_safe_accounts(data.get("accounts")),
        "latest_run_selection": latest_run_selection,
        "latest_run": _status_safe_run(latest_run),
        "latest_scanned_run_selection": latest_scanned_run_selection,
        "latest_scanned_run": _status_safe_run(latest_scanned_run),
        "required_data_prefetch": _status_safe_prefetch(data.get("required_data_prefetch")),
        "latest_scanned_run_required_data_prefetch": _status_safe_prefetch(
            data.get("latest_scanned_run_required_data_prefetch")
        ),
        "trigger_context": _pick(
            data.get("trigger_context"),
            {"observed", "source", "delivery_mode", "announce_expected", "timeout_seconds"},
        ),
        "notification_diagnosis": notification_diagnosis,
        "notification_delivery": _pick(data.get("notification_delivery"), {"status", "reason_codes", "expected"}),
        "system_alert_delivery": _pick(data.get("system_alert_delivery"),
                                       {"status", "reason_code", "active_count", "fallback_used", "provider"}),
        "environment": _status_safe_environment(data.get("environment")),
        "channel_status": _status_safe_channel_status(data.get("channel_status")),
        "channel_health": _status_safe_channels(data.get("channel_health")),
        "account_summary": account_summary,
        "freshness": _pick(
            data.get("freshness"),
            {"status", "stale", "age_seconds", "max_age_minutes", "latest_mtime_utc"},
        ),
        "service_profile": _status_safe_service_profile(data.get("service_profile")),
        "bot_runtime": _status_safe_bot_runtime(data.get("bot_runtime")),
        "summary": summary,
    }


def _pick(value: Any, fields: set[str]) -> dict[str, Any]:
    source = _dict(value)
    return {key: source.get(key) for key in fields if source.get(key) is not None}


def _status_safe_wheel_activation_readiness(value: Any) -> dict[str, Any]:
    source = _dict(value)
    identity_fields = {
        "market",
        "account",
        "generation",
        "activated_at_ms",
        "deactivated_at_ms",
        "policy_hash",
    }

    def identity(raw: Any) -> dict[str, Any] | None:
        item = _dict(raw)
        if not item:
            return None
        return {
            **{key: item.get(key) for key in identity_fields},
            **{key: item[key] for key in ("effective_policy_hash", "policy_binding_revision") if key in item},
        }

    accounts: dict[str, dict[str, Any]] = {}
    for raw_account, raw_value in _dict(source.get("accounts")).items():
        account = str(raw_account).strip().lower()
        item = _dict(raw_value)
        if not account or not item:
            continue
        account_result = {
            key: item.get(key)
            for key in {
                *identity_fields,
                "ready",
                "enabled_for_new_lifecycle",
                "monitoring_gate",
                "reason_code",
                "identity_source",
                "policy_drift",
                "remediation_command",
            }
        }
        account_result["descriptor"] = identity(item.get("descriptor"))
        account_result["durable_window"] = identity(item.get("durable_window"))
        for key in ("effective_policy_hash", "policy_binding_revision"):
            if key in item:
                account_result[key] = item[key]
        accounts[account] = account_result
    out = {
        **_pick(
            source,
            {
                "schema_version",
                "market",
                "monitoring_gate",
                "ready",
                "reason_code",
                "storage_status",
                "account_count",
                "enabled_account_count",
                "remediation_command",
            },
        ),
        "reason_codes": _string_list(source.get("reason_codes")),
        "accounts": accounts,
    }
    out["market"] = source.get("market")
    out["reason_code"] = source.get("reason_code")
    return out


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    return [str(item) for item in value if str(item).strip()]


def _path_name(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    return Path(text).name or None


def _status_safe_file_info(value: Any) -> dict[str, Any]:
    source = _dict(value)
    out = _pick(
        source,
        {
            "exists",
            "is_file",
            "size_bytes",
            "mtime_utc",
            "line_count",
            "truncated",
            "artifact_kind",
            "primary_renderer",
            "may_include",
            "authority",
            "delivery_evidence",
            "deprecated_field",
        },
    )
    if source.get("read_error"):
        out["read_error"] = True
    return out


def _status_safe_shared(value: Any) -> dict[str, Any]:
    source = _dict(value)
    compatibility = _status_safe_file_info(source.get("compatibility_notification"))
    return {
        "last_run": _status_safe_file_info(source.get("last_run")),
        "last_run_dir": _status_safe_file_info(source.get("last_run_dir")),
        "compatibility_notification": compatibility,
        "notification": {**compatibility, "deprecated_field": True},
    }


def _status_safe_trade_intake(value: Any) -> dict[str, Any]:
    source = _dict(value)
    summary = _dict(source.get("summary"))
    safe_summary = {
        key: item
        for key, item in summary.items()
        if (
            key in {"listener_status", "listener_stage", "reconciliation_preview_available", "identity_review_required", "state_counts_complete", "state_availability"}
            or key.endswith("_count")
            or key.endswith("_utc")
        )
        and "deal_id" not in key
        and "receipt_key" not in key
        and "error" not in key
    }
    if summary.get("state_counts_complete") is False:
        safe_summary.update({key: None for key in TRADE_INTAKE_STATE_COUNT_KEYS})
    sources = [item for item in source.get("sources") or [] if isinstance(item, dict)]
    return {
        **_pick(source, {"enabled", "mode"}),
        "attribution_observations": [
            _pick(row, {"account", "market", "source", "status", "observed_at_utc", "reason_codes", "ordinary_requested"})
            for row in summary.get("attribution_observations", []) if isinstance(row, dict)
        ],
        "source_count": len(sources),
        "enabled_source_count": sum(1 for item in sources if bool(item.get("enabled"))),
        "summary": safe_summary,
        "receipt": _pick(source.get("receipt"), {"enabled", "notify_applied", "notify_failed", "notify_unresolved"}),
    }


def _status_safe_service_upgrade(value: Any) -> dict[str, Any]:
    source = _dict(value)
    evaluation = _pick(
        source.get("evaluation"),
        {
            "status",
            "historical_status",
            "target_version",
            "current_version",
            "runtime_failed",
            "reason",
            "failed_services",
        },
    )
    return {
        **_status_safe_file_info(source),
        **evaluation,
        "evaluation": evaluation,
    }


def _status_safe_service_drift(value: Any) -> dict[str, Any]:
    source = _dict(value)
    summary = _pick(source.get("summary"), {"ok", "status", "warning_count", "error_count"})
    summary["missing_installed_count"] = len(source.get("missing_installed_units") or [])
    summary["missing_required_count"] = len(source.get("missing_required_units") or [])
    return {
        **_pick(source, {"reason"}),
        "summary": summary,
    }


def _status_safe_accounts(value: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for account, raw in _dict(value).items():
        item = _dict(raw)
        compatibility = _status_safe_file_info(item.get("compatibility_notification"))
        out[str(account)] = {
            "last_run": _status_safe_file_info(item.get("last_run")),
            "option_positions_context": _status_safe_file_info(item.get("option_positions_context")),
            "compatibility_notification": compatibility,
            "notification": {**compatibility, "deprecated_field": True},
        }
    return out


def _status_safe_run_selection(value: Any) -> dict[str, Any]:
    return _pick(
        value,
        {"requested", "source", "found", "searched_count", "market_filter", "skipped_market_mismatch_count"},
    )


def _status_safe_run(value: Any) -> dict[str, Any]:
    source = _dict(value)
    accounts: dict[str, Any] = {}
    for account, raw in _dict(source.get("accounts")).items():
        item = _dict(raw)
        compatibility = _status_safe_file_info(item.get("compatibility_notification"))
        accounts[str(account)] = {
            "last_run": _status_safe_file_info(item.get("last_run")),
            "expired_position_maintenance": _status_safe_file_info(item.get("expired_position_maintenance")),
            "auto_close_receipt": _pick(
                item.get("auto_close_receipt"),
                {"status", "delivery_confirmed", "attempt_count", "updated_at"},
            ),
            "compatibility_notification": compatibility,
            "notification": {**compatibility, "deprecated_field": True},
            "required_data_prefetch": _status_safe_file_info(item.get("required_data_prefetch")),
        }
    return {
        "present": bool(source),
        "run_id": _path_name(source.get("path")),
        "state": {
            "last_run": _status_safe_file_info(_dict(source.get("state")).get("last_run")),
            "tick_metrics": _status_safe_file_info(_dict(source.get("state")).get("tick_metrics")),
        },
        "accounts": accounts,
    }


def _status_safe_prefetch(value: Any) -> dict[str, Any]:
    source = _dict(value)
    allowed = {
        key
        for key, item in source.items()
        if isinstance(item, (int, float, bool)) or key in {"primary_bottleneck"}
    }
    return _pick(source, allowed)


def _status_safe_environment(value: Any) -> dict[str, Any]:
    source = _dict(value)
    entries: dict[str, Any] = {}
    for name, raw in _dict(source.get("entries")).items():
        item = _dict(raw)
        source_name = str(item.get("source") or "").split(":", 1)[0] or None
        entries[str(name)] = {
            "configured": bool(item.get("configured")),
            "secret": bool(item.get("secret")),
            "source_kind": source_name,
        }
    return {
        "env_file_configured": bool(source.get("env_file")),
        "env_file_loaded": bool(source.get("env_file_loaded")),
        "entry_count": len(entries),
        "entries": entries,
        "warning_count": len(source.get("warnings") or []),
    }


def _status_safe_channels(value: Any) -> dict[str, Any]:
    fields = {
        "available",
        "configured",
        "credentials_configured",
        "allowed_senders_configured",
        "allowed_open_ids_count",
        "bot_token_configured",
        "binding_count",
        "reply_enabled",
        "max_reply_chars",
        "poll_interval_sec",
        "keepalive_interval_sec",
        "timeout_sec",
        "provider",
    }
    return {str(name): _pick(item, fields) for name, item in _dict(value).items() if isinstance(item, dict)}


def _status_safe_channel_status(value: Any) -> dict[str, Any]:
    source = _dict(value)
    return {
        "summary": _pick(source.get("summary"), {"available_channels", "configured_channels", "feishu_available"}),
        "channels": _status_safe_channels(source.get("channels")),
    }


def _status_safe_account_summary(value: Any) -> dict[str, Any]:
    source = _dict(value)
    rows: dict[str, Any] = {}
    row_fields = {
        "last_run_exists",
        "compatibility_notification_exists",
        "notification_exists",
        "last_status",
        "last_run_mtime_utc",
        "compatibility_notification_mtime_utc",
        "notification_mtime_utc",
    }
    for account, item in _dict(source.get("accounts")).items():
        rows[str(account)] = _pick(item, row_fields)
    return {
        **_pick(
            source,
            {
                "account_count",
                "accounts_with_last_run",
                "accounts_with_compatibility_notification",
                "accounts_with_notification",
            },
        ),
        "accounts": rows,
    }


def _status_safe_service_profile(value: Any) -> dict[str, Any]:
    source = _dict(value)
    services = [item for item in source.get("services") or [] if isinstance(item, dict)]
    statuses: dict[str, int] = {}
    for item in services:
        status = str(item.get("status") or item.get("active_state") or "unknown").strip().lower() or "unknown"
        statuses[status] = statuses.get(status, 0) + 1
    return {
        **_pick(source, {"loaded"}),
        "provider": source.get("provider") or source.get("service_provider"),
        "service_count": len(services),
        **({"manual_review_required": GROUP_QUERY_REVIEW}
           if source.get("manual_review_required") == GROUP_QUERY_REVIEW else {}),
        "status_counts": statuses,
    }


def _status_safe_bot_runtime(value: Any) -> dict[str, Any]:
    source = _dict(value)
    config = _dict(source.get("config"))
    llm = _dict(source.get("llm"))
    audit = _dict(source.get("audit"))
    latest = _dict(audit.get("latest"))
    return {
        "available": bool(source.get("available")),
        "error_code": str(source.get("error") or "").split(":", 1)[0] or None,
        "config": {
            **_pick(config, {"loaded", "enabled", "context_window_messages", "default_market_scope"}),
            "evidence_scope": "configuration",
            "bot": {
                **_pick(config.get("bot"), {"enabled"}),
            },
        },
        "llm": _pick(
            llm,
            {
                "enabled",
                "provider",
                "model",
                "confidence_min",
                "timeout_seconds",
                "max_output_tokens",
                "api_key_configured",
                "env_file_loaded",
            },
        ),
        "audit": {
            "exists": bool(audit.get("exists")),
            "error_code": str(audit.get("error") or "").split(":", 1)[0] or None,
            "latest": {
                **_pick(
                    latest,
                    {
                        "created_at",
                        "parser",
                        "intent_name",
                        "tool_name",
                        "decision",
                        "result_ok",
                        "error_code",
                        "route",
                        "mode",
                        "llm_reason",
                        "llm_attempted",
                    },
                ),
                "context": _pick(latest.get("context"), {"provided", "recent_count", "pending_count"}),
            },
        },
    }


def _status_safe_config_authority(value: Any) -> dict[str, Any]:
    source = _dict(value)
    return {
        **_pick(source, {"ok", "authoring_source", "market", "source_format", "required_source_format"}),
        "identity": _pick(source.get("identity"), {"ok", "error_count"}),
        "freshness": _pick(source.get("freshness"), {"ok", "error_count"}),
        "source_count": len(source.get("sources") or []),
    }


__all__ = [
    "private_runtime_status_tool",
    "runtime_status_tool",
]


def read_onboarding_status(*, base: Path, document: dict[str, Any]) -> dict[str, Any]:
    """Small local-evidence projection; opening the menu never runs diagnostics."""
    from src.application.query_cursor import CursorError as ProjectReaderError
    from src.application.agent_tools.project_runs import discover_runs
    from src.application.daily_decision_brief_repository import read_latest_daily_decision_brief, read_run_daily_decision_brief
    from src.application.runtime_paths import RuntimeRootResolution
    from src.application.account_config import normalize_accounts
    from src.application.config_primitives import configured_markets

    root = Path(base).resolve()
    markets = configured_markets(document)
    if not markets or set(markets) != set(document.get("markets") or {}):
        raise AgentToolError(code="CONFIG_ERROR", message="config.yaml markets must configure us and/or hk objects")
    scopes = []
    for market in markets:
        settings = document["markets"][market]
        try:
            accounts = normalize_accounts(settings.get("accounts"), strict=True)
        except ValueError as exc:
            raise AgentToolError(code="CONFIG_ERROR", message=f"{market} accounts: {exc}") from exc
        declared = document.get("accounts")
        if not isinstance(declared, dict) or any(not isinstance(declared.get(account), dict) for account in accounts):
            raise AgentToolError(code="CONFIG_ERROR", message=f"{market} account mapping is missing")
        for account in accounts:
            attempt: dict[str, Any] = {"status": "unknown", "as_of": None}
            try:
                discovered = discover_runs(
                    runtime_root=RuntimeRootResolution(root, "argument"), market=market,
                    authorized_accounts=accounts, account=account, limit=1,
                )
                if discovered["unverified_newer_count"]:
                    attempt["reason"] = "较新尝试的证据不完整"
                elif discovered["entries"]:
                    entry = discovered["entries"][0]
                    attempt = {"status": "sealed" if entry.get("terminal") is True else "attempted",
                               "as_of": entry.get("as_of"), "run_id": entry["run_id"],
                               "reason": entry.get("reason_description")}
                    result = read_run_daily_decision_brief(base=root, account=account, market=market,
                                                          run_id=entry["run_id"])
                    if result["available"]:
                        attempt["status"] = "failed" if result["reason"] == "scan_failed" else "completed"
                        attempt["result_status"] = result["brief"]["status"]
                    elif result["reason"] != "not_found":
                        attempt["reason"] = "本次简报来源不可用：" + result["reason"]
                elif not discovered["coverage"]["has_more"]:
                    attempt["status"] = "not_found"
            except ProjectReaderError as exc:
                if exc.code == "not_found" and not (root / "output_runs").exists():
                    attempt["status"] = "not_found"
                else:
                    attempt["reason"] = exc.code
            brief = read_latest_daily_decision_brief(base=root, account=account, market=market)
            scopes.append({"account": account, "market": market.upper(), "attempt": attempt,
                           "brief_available": brief["available"], "brief_reason": brief["reason"],
                           "brief_error": brief.get("error"),
                           "brief_time": (brief.get("brief") or {}).get("data_as_of_utc"),
                           "brief_run_id": (brief.get("brief") or {}).get("run_id")})
    # A saved service profile proves intended configuration, never activation.
    return {"scopes": scopes, "automatic_running": "unknown"}


def query_run_receipts(*, base: Path, accounts: list[str], query: dict[str, Any]) -> list[dict[str, Any]]:
    """Read retained account run facts, never confuse scheduler status with delivery."""
    from domain.storage.repositories.run_repo import list_retained_run_ids, get_run_account_state_dir
    from src.application.receipt_query import read_receipt_json, receipt_event, receipt_matches
    run_id = query.get("run_id")
    run_ids, more = ([run_id], False) if run_id else list_retained_run_ids(base)
    if more:
        raise ValueError("run_query_needs_narrowing")
    rows = []
    for run_id in run_ids:
        for account in accounts:
            path = get_run_account_state_dir(base, run_id, account) / "last_run.json"
            if not path.is_file():
                continue
            payload = read_receipt_json(path)
            if payload.get("account") and str(payload["account"]).lower() != account:
                raise ValueError("run_account_unlinkable")
            event = receipt_event(source="scheduled_run", event_id=run_id + ":" + account,
                account=account, market=payload.get("market"), kind="scheduled",
                occurred=payload.get("last_run_utc") or payload.get("finished_at_utc") or payload.get("as_of_utc") or payload.get("timestamp") or payload.get("run_at"),
                revision=payload.get("updated_at_utc"), business_result=payload,
                run_id=run_id, diagnostic_code=payload.get("reason") or payload.get("status"))
            if receipt_matches(event, query):
                rows.append(event)
    return rows
