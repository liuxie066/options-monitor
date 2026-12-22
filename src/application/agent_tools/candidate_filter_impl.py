from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypedDict

from domain.domain.symbol_identity import canonical_symbol
from src.application.agent_tool_contracts import AgentToolError
from src.application.candidate_reject_summary import candidate_rule_label
from src.application.candidate_snapshot_contract import (
    CandidateSnapshotContractError, required_data_coverage_fields, sha256_text,
)
from src.application.candidate_snapshot_manifest import (
    CandidateSnapshotManifestError, _KNOWN_MANIFEST_FILES,
    _load_latest_candidate_snapshot_bundle,
)
from src.application.candidate_evidence_history import (
    load_candidate_snapshot_bundle_for_inspection,
)
from src.application.strategy_scan_status import (
    STRATEGY_SCAN_STATUS_INDEX_V5_FILE, StrategyScanStatusError,
    candidate_scope_reason, load_strategy_scan_status_index,
)
from src.application.tick_run_workspace import AccountRunConfigError, account_run_config_path
from src.application.notification_perception_read import (
    iter_notification_perception_events,
)
from src.application.runtime_paths import resolve_runtime_root
from src.application.query_cursor import CursorError as ProjectReaderError, decode_cursor, digest
from src.application.read_content import set_continuation


_FUNCTION_MODE = {"sell_put": "put", "sell_call": "call"}
_RUN_SELECTORS = {"latest", "latest_notification"}
_DELIVERED_EVENT_KIND = "notification_delivery_completed"


def _candidate_page(rows: list[dict[str, Any]], payload: dict[str, Any], *,
                    tool: str, source: dict[str, Any], default: int = 20,
                    maximum: int = 40) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Page recorded candidate facts, preserving the owning snapshot's order."""
    raw_limit = payload.get("limit", default)
    if type(raw_limit) is not int or not 1 <= raw_limit <= maximum:
        raise AgentToolError(code="INPUT_ERROR", message=f"limit must be 1..{maximum}")
    binding = digest({"tool": tool, "query": {k: v for k, v in payload.items() if k != "cursor"}})
    source_hash = digest(source)
    try:
        state = decode_cursor(payload.get("cursor"), binding)
        if state and state.get("source_hash") != source_hash:
            raise ProjectReaderError("source_changed")
        start = state.get("index", 0) if state else 0
        if type(start) is not int or not 0 <= start <= len(rows):
            raise ProjectReaderError("cursor_invalidated")
        page = []
        for row in rows[start:start + raw_limit]:
            # Reserve room for group metadata, provenance and the signed cursor.
            if len(json.dumps([*page, row], ensure_ascii=False).encode()) > 4000:
                if not page:
                    raise ProjectReaderError("detail_too_large")
                break
            page.append(row)
        end = start + len(page)
        scope = {"account": payload.get("account"), "market": source.get("market"),
            "run_id": source.get("run_id"), "source_hash": source_hash, "page_range": {"start": start, "end": end}}
        result = {"source_hash": source_hash, "scope": scope, "pagination": {
            "total_count": len(rows), "matched_count": len(rows),
            "returned_count": len(page), "scanned_count": len(rows), "has_more": end < len(rows),
        }, "coverage": {"status": "complete", "complete_for": "requested_page",
            "scope": scope, "included_count": len(page), "total_count": len(rows),
            "omitted_count": len(rows) - len(page), "has_more": end < len(rows)}}
        set_continuation(result, {"binding": binding, "source_hash": source_hash, "index": end} if end < len(rows) else None)
        return page, result
    except ProjectReaderError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=exc.code,
            hint="Repeat the query without cursor after source changes; narrow symbol/function/rule for oversized details.",
            details={"reason": exc.code}) from None


def _event_local_date(event: Mapping[str, Any], tz: timezone | None) -> date | None:
    raw = str(event.get("created_at_utc") or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).date()


def _is_delivered_notification(event: Mapping[str, Any], account: str) -> bool:
    summary = event.get("send_summary")
    sent = summary.get("sent_accounts") if isinstance(summary, Mapping) else None
    return (
        event.get("event_kind") == _DELIVERED_EVENT_KIND
        and event.get("no_send") is False
        and isinstance(sent, list)
        and account in {str(item).strip().lower() for item in sent}
    )


class NotificationRunResolution(TypedDict, total=False):
    run_id: str
    matched_event_created_at_utc: Any
    truncated: bool
    total_count: int
    reason: str
    market: str


def _resolve_notification_run(
    *,
    base: Path,
    account: str,
    notification_date: date,
    tz: timezone | None,
    conversation_id: str | None = None,
) -> NotificationRunResolution:
    from src.application.agent_tools.project import _QUERY_CONTEXT

    deadline, cancelled = _QUERY_CONTEXT.get()
    try:
        result = iter_notification_perception_events(
            repo_root=base,
            event_kind=_DELIVERED_EVENT_KIND,
            conversation_id=conversation_id,
            event_filter=lambda event: _event_local_date(event, tz) == notification_date,
            deadline_monotonic=deadline,
            cancelled=cancelled,
        )
    except ProjectReaderError as exc:
        if exc.code == "cancelled":
            raise AgentToolError(code="CANCELLED", message=exc.code, hint="查询已取消。") from None
        if exc.code == "time_deadline":
            raise AgentToolError(code="BUDGET_EXHAUSTED", message=exc.code,
                hint="本次查询时间已到；可缩小范围后重试。") from None
        return {"reason": "notification_audit_incomplete", "total_count": 0, "truncated": False}
    except (OSError, ValueError):
        return {"reason": "notification_audit_incomplete", "total_count": 0, "truncated": False}
    resolution: NotificationRunResolution = {
        "truncated": bool(result.get("truncated")),
        "total_count": int(result.get("total_count") or 0),
    }
    summary = result.get("summary") or {}
    if resolution["truncated"]:
        resolution["reason"] = "audit_window_truncated"
        return resolution
    if summary.get("status") not in {"ok", "empty"} or any(
        summary.get(key) for key in ("malformed_count", "unreadable_count", "missing_count")
    ):
        resolution["reason"] = "notification_audit_incomplete"
        return resolution
    for event in result.get("events") or []:
        if not isinstance(event, Mapping) or not _is_delivered_notification(event, account):
            continue
        if _event_local_date(event, tz) != notification_date:
            continue
        raw_refs = event.get("report_refs")
        refs = [ref for ref in raw_refs if isinstance(ref, Mapping) and ref.get("account") == account] if isinstance(raw_refs, list) else []
        required = ("market", "market_date", "source_digest", "delivery_key", "source_run_id")
        if (len(refs) != 1 or not all(isinstance(refs[0].get(key), str) and refs[0][key].strip() for key in required)
                or type(refs[0].get("revision")) is not int or refs[0]["revision"] < 0
                or refs[0].get("source_kind") != "successful_brief"):
            resolution["reason"] = "notification_source_unavailable"
            return resolution
        try:
            sha256_text(refs[0]["source_digest"], "source_digest")
            date.fromisoformat(refs[0]["market_date"])
        except (CandidateSnapshotContractError, ValueError):
            resolution["reason"] = "notification_source_unavailable"
            return resolution
        resolution["run_id"] = refs[0]["source_run_id"]
        resolution["market"] = str(refs[0]["market"]).upper()
        resolution["matched_event_created_at_utc"] = event.get("created_at_utc")
        return resolution
    first_segment_at = result.get("first_segment_at_utc")
    if first_segment_at:
        start = datetime.combine(notification_date, datetime.min.time(), tzinfo=tz).astimezone()
        if start < datetime.fromisoformat(first_segment_at):
            resolution["reason"] = "notification_audit_incomplete"
    return resolution


def _load_explanation_bundle(*, base: Path, run_id: str, account: str) -> dict[str, Any]:
    """Admit explicit status-only diagnostics without weakening candidate readers."""
    account_dir = account_run_config_path(base=base, run_id=run_id, account=account).parent.parent
    state_dir = account_dir / "state"
    if any((state_dir / name).exists() or (state_dir / name).is_symlink()
           for name in _KNOWN_MANIFEST_FILES):
        return load_candidate_snapshot_bundle_for_inspection(base=base, run_id=run_id, account=account)
    index_path = account_dir / STRATEGY_SCAN_STATUS_INDEX_V5_FILE
    if not index_path.exists():
        return load_candidate_snapshot_bundle_for_inspection(base=base, run_id=run_id, account=account)
    for path in (account_dir, account_dir.parent, account_dir.parent.parent, account_dir.parent.parent.parent):
        if path.is_symlink():
            raise CandidateSnapshotManifestError("scan status account path is unsafe")
    index = load_strategy_scan_status_index(
        index_path, expected_run_id=run_id, expected_account=account, allow_status_only=True,
    )
    if index.get("evidence_authority") != "scan_status_only":
        raise CandidateSnapshotManifestError("candidate snapshot manifest is unavailable")
    scopes = [
        {
            "scope": "strategy", "symbol": row["symbol"], "market": row["market"],
            "strategy_mode": row["strategy_mode"], "status": row["status"],
            "reason_code": candidate_scope_reason(row),
            **({"reason_detail": row["detail"]} if row.get("detail") else {}),
            **({"required_data_coverage": row["required_data_coverage"]}
               if row.get("required_data_coverage") else {}),
        }
        for row in index["items"] if row["candidate_owner"] == "opening"
    ]
    markets = sorted({row["market"] for row in index["items"]})
    snapshot = {
        "run_id": run_id, "account": account,
        "market": markets[0] if len(markets) == 1 else None,
        "sealed_at_utc": index["published_at_utc"],
        "scope_results": scopes, "content_sha256": index["content_sha256"],
    }
    return {
        "manifest": {"run_id": run_id, "account": account, "markets": markets,
                     "account_config_sha256": index["account_config_sha256"],
                     "content_sha256": index["content_sha256"]},
        "owners": {"opening": snapshot}, "status_only": True,
    }


def candidate_filter_explain_tool(
    payload: dict[str, Any],
    *,
    repo_base: Callable[[], Path],
    mask_path: Callable[[str | Path | None], str | None],
    symbol_aliases: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    raw_symbol = str(payload.get("symbol") or "").strip()
    account = str(payload.get("account") or "").strip().lower()
    if not raw_symbol or not account:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="symbol and account are required",
            hint="Pass the logical account and symbol; run_id is optional.",
        )
    symbol = (
        canonical_symbol(raw_symbol, symbol_aliases=symbol_aliases)
        or raw_symbol.upper()
    )
    function_filter = str(payload.get("function") or "").strip().lower()
    if function_filter and function_filter not in {*_FUNCTION_MODE, "wheel_call", "wheel_put"}:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"unsupported opening function: {function_filter}",
            hint="Supported functions: sell_put, sell_call.",
        )
    if function_filter in {"wheel_call", "wheel_put"}:
        symbol = canonical_symbol(raw_symbol)
        if not symbol:
            raise AgentToolError(code="INPUT_ERROR", message="invalid Wheel symbol")
    base = resolve_runtime_root(
        repo_root=repo_base(),
        runtime_root=payload.get("runtime_root"),
    ).runtime_root
    run_selector = str(payload.get("run_selector") or "").strip().lower() or None
    if run_selector is not None and run_selector not in _RUN_SELECTORS:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"unsupported run_selector: {run_selector}",
            hint="Supported selectors: latest, latest_notification.",
        )
    if str(payload.get("run_id") or "").strip() and run_selector:
        raise AgentToolError(code="INPUT_ERROR", message="run_id and run_selector are mutually exclusive")
    authenticated = str(payload.get("authenticated_conversation_id") or "").strip()
    explicit_conversation = str(payload.get("conversation_id") or "").strip()
    if authenticated and explicit_conversation and authenticated != explicit_conversation:
        raise AgentToolError(code="PERMISSION_DENIED", message="notification scope cannot override the authenticated conversation")
    raw_notification_date = str(payload.get("notification_date") or "").strip()
    if raw_notification_date and run_selector != "latest_notification":
        raise AgentToolError(
            code="INPUT_ERROR",
            message="notification_date requires run_selector=latest_notification",
            hint="Pass run_selector=latest_notification to resolve a run from delivered notifications.",
        )
    # None asks the OS to resolve its local offset at each historical instant.
    tz = None
    try:
        notification_date = (
            date.fromisoformat(raw_notification_date)
            if raw_notification_date
            else datetime.now(tz).date()
        )
    except ValueError as exc:
        raise AgentToolError(
            code="INPUT_ERROR",
            message="notification_date must be ISO YYYY-MM-DD",
            hint="Pass notification_date as an ISO date, for example 2026-08-13.",
        ) from exc
    run_resolution: dict[str, Any] | None = None
    try:
        if str(payload.get("run_id") or "").strip():
            bundle = _load_explanation_bundle(
                base=base,
                run_id=str(payload["run_id"]).strip(),
                account=account,
            )
            run_resolution = {
                "selector": "explicit_run_id",
                "resolved_run_id": str(payload["run_id"]).strip(),
            }
        elif run_selector == "latest_notification":
            resolved = _resolve_notification_run(
                base=base,
                account=account,
                notification_date=notification_date,
                tz=tz,
                conversation_id=authenticated or explicit_conversation or None,
            )
            if not resolved.get("run_id"):
                reason = resolved.get("reason") or "no_notification_run"
                raise AgentToolError(
                    code="DEPENDENCY_MISSING",
                    message=(
                        "no delivered notification run found for account "
                        f"{account} on {notification_date.isoformat()}"
                        + (
                            " (notification audit window truncated before reaching that date)"
                            if resolved.get("truncated")
                            else ""
                        )
                    ),
                    hint="Read notification_perception_read for the confirmed report source; unchanged retries cannot restore missing historical evidence.",
                    details={
                        "reason": reason,
                        "account": account,
                        "notification_date": notification_date.isoformat(),
                        "audit_total_count": resolved.get("total_count"),
                        "retryable": False,
                    },
                )
            try:
                bundle = _load_explanation_bundle(
                    base=base,
                    run_id=resolved["run_id"],
                    account=account,
                )
            except CandidateSnapshotManifestError as exc:
                raise AgentToolError(
                    code="DEPENDENCY_MISSING",
                    message=str(exc),
                    hint="Query an available explicit run; this report source is unavailable and unchanged retries cannot restore it.",
                    details={
                        "reason": "snapshot_unavailable_for_notification_run",
                        "retryable": False,
                        "account": account,
                        "run_id": resolved["run_id"],
                        "notification_date": notification_date.isoformat(),
                    },
                ) from exc
            run_resolution = {
                "selector": run_selector,
                "notification_date": notification_date.isoformat(),
                "timezone": str(tz),
                "resolved_run_id": resolved["run_id"],
                "matched_event_created_at_utc": resolved.get(
                    "matched_event_created_at_utc"
                ),
            }
        else:
            bundle = _load_latest_candidate_snapshot_bundle(
                base=base, account=account, loader=_load_explanation_bundle,
                prefer_newer_account_runs=True,
            )
            run_resolution = {
                "selector": "latest",
                "resolved_run_id": None,
            }
        owner = "wheel" if function_filter in {"wheel_call", "wheel_put"} else "opening"
        snapshot = (bundle.get("owners") or {}).get(owner)
        if not isinstance(snapshot, dict):
            raise CandidateSnapshotManifestError(
                f"manifest-bound {owner} candidate snapshot is unavailable"
            )
        if run_selector == "latest_notification" and str(snapshot.get("market") or "").upper() != str(resolved.get("market") or "").upper():
            raise CandidateSnapshotManifestError("notification source market does not match candidate snapshot")
    except AgentToolError:
        raise
    except (CandidateSnapshotManifestError, StrategyScanStatusError, AccountRunConfigError) as exc:
        raise AgentToolError(
            code="DEPENDENCY_MISSING",
            message=str(exc),
            hint="Query an available explicit run or read the delivered report source; unchanged retries cannot restore missing historical evidence.",
            details={"account": account, "run_id": getattr(exc, "run_id", None) or (run_resolution or {}).get("resolved_run_id") or payload.get("run_id"),
                     "reason": "candidate_snapshot_unavailable", "retryable": False},
        ) from exc
    if bundle.get("status_only"):
        for item in snapshot["scope_results"]:
            item["evidence_path"] = STRATEGY_SCAN_STATUS_INDEX_V5_FILE
    if run_resolution is not None and run_resolution.get("resolved_run_id") is None:
        run_resolution["resolved_run_id"] = snapshot.get("run_id")

    run_resolution.update(bundle.get("source_selection") or {})
    manifest = bundle.get("manifest") or {}
    requested_market = payload.get("_market")
    markets = set(manifest.get("markets") or [])
    if requested_market and (not markets or markets - {requested_market}):
        raise AgentToolError(code="PERMISSION_DENIED", message="candidate source market is outside the configured scope")
    if function_filter in {"wheel_call", "wheel_put"}:
        return _explain_wheel(snapshot=snapshot, bundle=bundle, payload=payload, symbol=symbol,
                              raw_symbol=raw_symbol, account=account, function=function_filter,
                              base=base, run_resolution=run_resolution, mask_path=mask_path)
    requested_mode = _FUNCTION_MODE.get(function_filter)
    scoped = [
        dict(item)
        for item in snapshot.get("scope_results") or []
        if isinstance(item, Mapping)
        and str(item.get("symbol") or "").upper() == symbol
        and (
            requested_mode is None
            or str(item.get("strategy_mode") or "") == requested_mode
        )
    ]
    functions = [function_filter] if function_filter else ["sell_put", "sell_call"]
    summaries = [
        _summarize_function(
            function,
            [
                item
                for item in scoped
                if item.get("strategy_mode") == _FUNCTION_MODE[function]
            ],
            run_id=str(snapshot.get("run_id") or "") or None,
            account=account,
        )
        for function in functions
    ]
    all_events = [{"function": group["function"], **event}
                  for group in summaries for event in group["events"]]
    rule = str(payload.get("rule") or "").strip()
    matched_events = [event for event in all_events if not rule or event["rule"] == rule]
    effective_payload = {**payload, "runtime_root": str(base), "symbol": symbol, "account": account}
    page, page_meta = _candidate_page(matched_events, effective_payload,
        tool="candidate_filter_explain", source={"snapshot": snapshot.get("content_sha256"),
        "manifest": (bundle.get("manifest") or {}).get("content_sha256"), "run_id": snapshot.get("run_id"),
        "market": snapshot.get("market")})
    page_meta["source_run_id"] = snapshot.get("run_id")
    page_meta["freshness"] = {"kind": "historical", "as_of": snapshot.get("sealed_at_utc")}
    page_meta["pagination"]["total_count"] = len(all_events)
    for group in summaries:
        group["events"] = [{k: v for k, v in item.items() if k != "function"}
                           for item in page if item["function"] == group["function"]]
    status_counts = Counter(str(item.get("status") or "unknown") for item in scoped)
    function_counts = Counter(
        "sell_put" if item.get("strategy_mode") == "put" else "sell_call"
        for item in scoped
    )
    source = {
        "path": mask_path(STRATEGY_SCAN_STATUS_INDEX_V5_FILE if bundle.get("status_only")
                          else "state/opening_candidate_snapshot.json"),
        "rows": len(scoped),
        "run_ids": [snapshot.get("run_id")],
        "content_sha256": snapshot.get("content_sha256"),
        "manifest_content_sha256": (bundle.get("manifest") or {}).get(
            "content_sha256"
        ),
        "authority": ("scan_status_only" if bundle.get("status_only") else
                      "terminal_manifest_bound_opening_candidate_snapshot"),
        **({"candidate_evidence_available": False} if bundle.get("status_only") else {}),
        "scan_mode": snapshot.get("scan_mode"),
        "account_display_name": snapshot.get("account_display_name"),
        "executable": snapshot.get("executable"),
    }
    if run_resolution is not None:
        source["run_resolution"] = run_resolution
    summary = [_model_summary(function, [row for row in scoped if row.get("strategy_mode") == _FUNCTION_MODE[function]])
               for function in functions]
    return (
        {
            "summary": summary,
            "narrowing_hint": (
                "结果超过证据预算，请指定 function=sell_put 或 sell_call。" if not function_filter
                else "该筛选摘要仍超过证据预算；此工具没有可进一步缩小该摘要的参数，当前无法完整解释。"
            ),
            "summary_count": len(summary),
            "coverage": {"status": "complete" if scoped else "partial", "complete_for": "point",
                         "included_count": len(summary), "total_count": len(summary), "omitted_count": 0},
            "source": {"run_id": snapshot.get("run_id"), "account": account, **run_resolution,
                       **({"authority": "scan_status_only", "candidate_evidence_available": False}
                          if bundle.get("status_only") else {})},
            "freshness": {"status": "historical", "as_of": manifest.get("sealed_at_utc")},
            "symbol": symbol,
            "raw_symbol": raw_symbol,
            "canonical_symbol": symbol,
            "account": account,
            "scope": {
                "account": account,
                "account_semantics": "opening_candidate_snapshot",
                "run_id": snapshot.get("run_id"), "market": snapshot.get("market"),
                "symbol": symbol, "function": function_filter or "all",
            },
            "opening_status": snapshot.get("opening_status"),
            "evidence_status": "available",
            **({"authority": "scan_status_only", "candidate_evidence_available": False}
               if bundle.get("status_only") else {}),
            "conclusion_status": "supported" if scoped else "indeterminate",
            "trace_count": len(scoped),
            "run_ids": [snapshot.get("run_id")],
            "status_counts": dict(status_counts),
            "function_counts": dict(function_counts),
            "functions": summaries,
            **page_meta,
        },
        ([] if scoped else ["no_matching_snapshot_scope"]),
        {"source_files": [source]},
    )


def _explain_wheel(*, snapshot, bundle, payload, symbol, raw_symbol, account, function, base,
                   run_resolution, mask_path):
    direction = function.removeprefix("wheel_")
    batches = [row for row in snapshot.get("batches", [])
               if canonical_symbol(row.get("symbol")) == symbol and row.get("direction", "call") == direction]
    events = []
    status_rows = []
    for row in batches:
        branch = row.get("wheel_branch_id") or row.get("stock_lot_id")
        final = row.get("final_candidate")
        accepted = isinstance(final, Mapping)
        status = "accepted" if accepted else str(row.get("candidate_status") or "not_observed")
        reason = "candidate_accepted" if accepted else row.get("reason_code") or row.get("candidate_evidence_reason")
        status_rows.append({"scope": "contract" if accepted else "strategy", "status": status})
        common = {"wheel_branch_id": branch, "run_id": snapshot.get("run_id"), "account": account}

        def event(rule, *, status, metric=None, threshold=None, is_rejection=False, **extra):
            return {**common, "status": status, "rule": rule, "rule_label": candidate_rule_label(rule),
                    "is_rejection": is_rejection, "metric_value": metric, "threshold": threshold,
                    "message": rule, **extra}

        # The batch terminal state remains distinct from contract rejection evidence.
        if reason or row.get("candidate_status"):
            events.append(event(str(reason or status), status=status,
                metric={"candidate_count": len(row.get("raw_candidates") or []),
                        "has_final_candidate": accepted, "granted_contracts": row.get("granted_contracts", 0)},
                candidate_status=row.get("candidate_status"), reason_code=reason,
                **({"effective_policy": row["effective_policy"]} if "effective_policy" in row else {})))
        for rejection in row.get("policy_rejections", []):
            events.append(event(rejection["rule"], status="rejected", is_rejection=True,
                metric=rejection["sample"].get("actual"), threshold=rejection["threshold"], **{
                    key: rejection[key] for key in ("stage", "contract_count", "sample")}))
        for diagnostic in row.get("candidate_diagnostics", []):
            events.append(event(diagnostic["reason_code"], status=diagnostic["outcome"],
                metric=diagnostic["contract_count"], diagnostic=dict(diagnostic)))
    rule = str(payload.get("rule") or "").strip()
    matched = [event for event in events if not rule or event["rule"] == rule]
    market = str(snapshot.get("market") or "").strip().upper()
    page, pagination = _candidate_page(matched, {**payload, "runtime_root": str(base), "symbol": symbol,
                                                "account": account}, tool="candidate_filter_explain",
        source={"snapshot": snapshot.get("content_sha256"),
                "manifest": (bundle.get("manifest") or {}).get("content_sha256"),
                "run_id": snapshot.get("run_id"), "market": market})
    pagination["pagination"]["total_count"] = len(events)
    pagination["source_run_id"] = snapshot.get("run_id")
    scope = {**pagination["scope"], "symbol": symbol, "function": function,
             "account_semantics": "wheel_candidate_snapshot"}
    pagination["scope"] = scope
    pagination["coverage"]["scope"] = dict(scope)
    reason_counts = Counter()
    rejection_counts = Counter()
    for item in events:
        count = item.get("contract_count", 1)
        reason_counts[item["rule"]] += count
        if item["is_rejection"]:
            rejection_counts[item["rule"]] += count
    status = _function_status(sorted(status_rows, key=lambda row: {"failed": 0, "unavailable": 1, "completed": 2}.get(row["status"], 3)))
    reasons = [{"rule": rule, "label": candidate_rule_label(rule), "count": count}
               for rule, count in rejection_counts.most_common(8)]
    group = {"function": function, "status": status, "reason_counts": dict(reason_counts),
             "reason_labels": {rule: candidate_rule_label(rule) for rule in reason_counts},
             "rejection_reason_counts": dict(rejection_counts), "rejection_reasons": reasons, "events": page}
    # The model summary is bounded aggregate metadata; the full event page occurs once.
    summary = {"function": function, "status": status, "rules": reasons,
               "batch_status_counts": dict(Counter(row["status"] for row in status_rows)),
               "accepted_count": sum(row["status"] == "accepted" for row in status_rows),
               "examples": [{key: item[key] for key in ("rule", "status", "metric_value", "threshold")}
                            for item in page[:3]]}
    scanned = [row for row in batches if row.get("candidate_status") == "completed"]
    policy_available = bool(scanned) and all("effective_policy" in row and "policy_rejections" in row for row in scanned)
    # A terminal zero alone does not explain an old filtered batch. Recorded accepted,
    # diagnostic and early-exit facts remain usable independently of policy evidence.
    available = bool(batches) and all(
        isinstance(row.get("final_candidate"), Mapping) or row.get("candidate_diagnostics")
        or ("effective_policy" in row and "policy_rejections" in row)
        or (row.get("candidate_status") and row["candidate_status"] != "completed"
            and (row.get("reason_code") or row.get("candidate_evidence_reason")))
        for row in batches
    )
    owner_entry = next((entry for entry in (bundle.get("manifest") or {}).get("owner_snapshots", [])
                        if entry.get("candidate_owner") == "wheel"), {})
    schema = snapshot.get("schema_version")
    fallback_path = "state/" + {"wheel_candidate_snapshot.v1": "wheel_candidate_snapshot.json",
                               "wheel_candidate_snapshot.v2": "wheel_candidate_snapshot.v2.json"}.get(
                                   schema, "wheel_candidate_snapshot.v3.json")
    return ({**pagination, "summary": [summary], "symbol": symbol, "raw_symbol": raw_symbol,
             "canonical_symbol": symbol, "account": account,
             "source": {"run_id": snapshot.get("run_id"), "account": account, **run_resolution,
                        "authority": "terminal_manifest_bound_wheel_candidate_snapshot"},
             "evidence_status": "available" if available else "unavailable",
             "candidate_evidence_available": policy_available,
             "conclusion_status": "supported" if available else "indeterminate",
             "trace_count": len(batches), "summary_count": 1,
             "status_counts": dict(Counter(row["status"] for row in status_rows)),
             "function_counts": {function: len(batches)}, "functions": [group],
             "freshness": {"status": "historical", "as_of": snapshot.get("sealed_at_utc")}},
            [] if batches else ["no_matching_snapshot_scope"],
            {"source_files": [{"path": mask_path(owner_entry.get("relpath") or fallback_path),
                "content_sha256": snapshot.get("content_sha256"), "rows": len(batches)}]})


def _summarize_function(
    function_name: str,
    rows: list[dict[str, Any]],
    *,
    run_id: str | None,
    account: str,
) -> dict[str, Any]:
    reasons: list[str] = []
    rejection_reasons: list[str] = []
    events: list[dict[str, Any]] = []
    for row in rows:
        row_reasons = list(row.get("reason_codes") or [])
        reason = str(row.get("reason_code") or "").strip()
        if reason:
            row_reasons.append(reason)
        normalized_reasons = sorted(
            {str(item) for item in row_reasons if str(item).strip()}
        )
        reasons.extend(normalized_reasons)
        is_contract = row.get("scope") == "contract"
        is_rejected_contract = is_contract and row.get("status") == "rejected"
        if is_rejected_contract:
            rejection_reasons.extend(normalized_reasons)
            for reason_code in normalized_reasons:
                events.append(
                    _event(
                        row,
                        reason_code,
                        run_id=run_id,
                        account=account,
                    )
                )
        elif is_contract and row.get("status") == "accepted":
            events.append(
                _event(
                    row,
                    "candidate_accepted",
                    run_id=run_id,
                    account=account,
                )
            )
        elif normalized_reasons:
            for reason_code in normalized_reasons:
                events.append(
                    _event(
                        row,
                        reason_code,
                        run_id=run_id,
                        account=account,
                    )
                )
    reason_counts = Counter(reasons)
    rejection_counts = Counter(rejection_reasons)
    return {
        "function": function_name,
        "status": _function_status(rows),
        **_coverage_summary(rows),
        "reason_counts": dict(reason_counts),
        "reason_labels": {
            reason: candidate_rule_label(reason) for reason in sorted(reason_counts)
        },
        "rejection_reason_counts": dict(rejection_counts),
        "rejection_reasons": [
            {
                "rule": reason,
                "label": candidate_rule_label(reason),
                "count": count,
            }
            for reason, count in rejection_counts.most_common(8)
        ],
        "events": events,
    }


def _coverage_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    coverage = [
        {"symbol": row.get("symbol"), **dict(row["required_data_coverage"])}
        for row in rows if row.get("required_data_coverage")
    ]
    return {"data_status": "incomplete", "required_data_coverage": coverage} if coverage else {}


def _function_status(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "not_observed"
    contract_rows = [row for row in rows if row.get("scope") == "contract"]
    if any(row.get("status") == "accepted" for row in contract_rows):
        return "accepted"
    if contract_rows:
        return "rejected"
    return str(rows[0].get("status") or "unknown")


def _event(
    row: Mapping[str, Any],
    reason: str,
    *,
    run_id: str | None,
    account: str,
) -> dict[str, Any]:
    rejected = (
        row.get("scope") == "contract"
        and row.get("status") == "rejected"
        and reason != "candidate_accepted"
    )
    reject_detail = next(
        (
            dict(item)
            for item in row.get("rejects") or []
            if isinstance(item, Mapping)
            and str(item.get("reason") or "") == reason
        ),
        {},
    )
    return {
        "run_id": run_id,
        "account": account,
        "status": "rejected" if rejected else str(row.get("status") or "accepted"),
        "stage": reject_detail.get("stage") or "recorded_opening_decision",
        "rule": reason,
        "rule_label": candidate_rule_label(reason),
        "is_rejection": rejected,
        "metric_value": reject_detail.get("metric_value"),
        "threshold": reject_detail.get("threshold"),
        "contract_symbol": row.get("contract_symbol"),
        "expiration": row.get("expiration"),
        "strike": row.get("strike"),
        "message": reject_detail.get("message") or row.get("reason_detail") or reason,
        "candidate_id": row.get("candidate_id"),
        "decision_hash": row.get("decision_hash"),
        "normalized_input_hash": row.get("normalized_input_hash"),
        **required_data_coverage_fields(row),
        "evidence_path": row.get("evidence_path") or "state/opening_candidate_snapshot.json",
    }


def _model_summary(function: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    contracts = [row for row in rows if row.get("scope") == "contract"]
    counts: Counter[str] = Counter()
    examples: list[dict[str, Any]] = []
    for row in rows:
        reasons = sorted({str(reason) for reason in [*(row.get("reason_codes") or []), row.get("reason_code")] if reason})
        counts.update(reasons)
        for reason in reasons:
            event = _event(row, reason, run_id=None, account="")
            examples.append({
                **{key: event[key] for key in (
                    "rule", "contract_symbol", "threshold", "metric_value", "expiration",
                    "required_data_expiration_status", "ranking_complete", "ranking_scope", "partial_candidate_policy",
                ) if key in event},
                **({"message": event["message"]} if row.get("reason_detail") else {}),
            })
    rules = sorted(counts, key=lambda rule: (-counts[rule], rule))
    examples.sort(key=lambda item: (-counts[item["rule"]], item["rule"], str(item["contract_symbol"] or "")))
    return {
        "function": function, "status": _function_status(rows),
        **({"data_status": "incomplete"} if any(row.get("required_data_coverage") for row in rows) else {}),
        "accepted_count": sum(row.get("status") == "accepted" for row in contracts),
        "rejected_count": sum(row.get("status") == "rejected" for row in contracts),
        "rules": [{"rule": rule, "label": candidate_rule_label(rule), "count": counts[rule]} for rule in rules[:8]],
        "rules_included_count": min(8, len(rules)), "rules_total_count": len(rules),
        "examples": examples[:3], "examples_included_count": min(3, len(examples)), "examples_total_count": len(examples),
    }
