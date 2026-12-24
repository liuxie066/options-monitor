from __future__ import annotations

import subprocess
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, cast

from domain.domain.multi_tick import resolve_notification_route_from_config
from src.application.notification_delivery_route import (
    notifications_enabled, resolve_notification_delivery_route, notification_reminder_route_key,
    resolve_notification_delivery_routes,
    notification_delivery_route_is_current,
)
from src.application.notification_fanout_delivery import send_notification_fanout, uses_proactive_fanout
from src.application.trade_time_format import format_trade_time_beijing
from src.application.notification_delivery_adapter import (
    build_notification_transport_key,
    normalize_notification_delivery_result,
    select_notification_delivery_adapter,
)
from src.application.notification_shells import render_receipt
from src.application.report_formatting import attribution_pending_text, native_option_amount
from src.application.trades.deal_identity import broker_deal_key
from src.application.trades.inbox import TradePayloadClaimLost
from src.application.ledger.api import (
    BATCH_RENDERER_VERSION,
    build_notification_batch_route,
    canonical_payload_hash,
)
from src.application.system_alerts import report_system_meta_signal


MAX_LIFECYCLE_BATCH_DISPLAY_ITEMS = 12
MAX_ATTRIBUTION_RECEIPT_CANDIDATES = 4


def trade_receipt_delivery_is_current(
    *, base: Path, config: dict[str, Any] | None, account: str,
    route: dict[str, Any] | None = None,
) -> bool:
    """Authorize the original legacy destination without migrating its obligation."""
    if not (config or {}).get("config_source_path"):
        return True
    route = route or resolve_notification_delivery_route(config=config)
    identity = route.get("attribution_route_key") or notification_reminder_route_key(config=config, base=base)
    if not identity or not account:
        return False
    try:
        return notification_delivery_route_is_current(config=config, account=account,
            recipient={"provider": route.get("provider"), "identity_key": identity}, base=base)
    except Exception:
        return False



def send_trade_intake_receipt(
    *,
    base: Path,
    config: dict[str, Any] | None,
    receipt_config: dict[str, Any] | None,
    apply_changes: bool,
    state: dict[str, Any] | None,
    deal: Any,
    result: dict[str, Any],
    payload: dict[str, Any] | None = None,
    send_fn: Callable[..., Any] | None = None,
    normalize_fn: Callable[..., dict[str, Any]] | None = None,
    route_resolver: Callable[..., dict[str, Any]] = resolve_notification_route_from_config,
    adapter_selector: Callable[[Any], Any] = select_notification_delivery_adapter,
    inbox_path: Path | None = None,
    inbox_id: str | None = None,
    inbox_claim: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not notifications_enabled(config) and not uses_proactive_fanout(config):
        return {"enabled": False, "status": "skipped", "reason": "notifications_disabled",
                "delivery_confirmed": False, "message_id": None}
    cfg = dict(receipt_config or {})
    decision = decide_trade_intake_receipt(
        receipt_config=cfg,
        apply_changes=apply_changes,
        state={} if inbox_path is not None and inbox_id else state,
        deal_id=(
            str(broker_deal_key(deal) or "").strip()
            or _deal_id(deal, result, payload)
        ),
        result=result,
    )
    if not decision["should_send"]:
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "status": "skipped",
            "reason": decision["reason"],
            "delivery_confirmed": False,
            "message_id": None,
        }

    if uses_proactive_fanout(config):
        account = str(result.get("account") or (payload or {}).get("internal_account")
                      or (payload or {}).get("account") or getattr(deal, "internal_account", "") or "").strip().lower()
        identity = str(broker_deal_key(deal) or _deal_id(deal, result, payload) or "").strip()
        if not account or not identity:
            return {"status": "skipped", "reason": "skipped_missing_deal_identity",
                    "delivery_confirmed": False}
        revision = (result.get("receipt_result_key") or result.get("resolution_revision")
                    or result.get("revision") or canonical_payload_hash(
                        {key: result.get(key) for key in ("status", "reason", "action")}))
        logical_key = f"trade-receipt:{inbox_id or identity}:{revision}"
        message = build_trade_intake_receipt_message(deal=deal, result=result, payload=payload)
        attempt = None
        if inbox_path is not None and inbox_id:
            from src.application.notification_fanout import notification_fanout_id
            from src.application.trades.inbox import begin_trade_receipt_attempt
            attempt = begin_trade_receipt_attempt(inbox_path, inbox_id=inbox_id, message=message,
                route={"fanout_id": notification_fanout_id(account=account, logical_key=logical_key)},
                claim=inbox_claim, result_key=result.get("receipt_result_key"))
            if not attempt["claimed"]:
                return {"enabled": True, "status": "skipped", "reason": "durable_receipt_" + attempt["status"],
                        "delivery_confirmed": attempt["status"] == "sent"}
            message = attempt["message"]
        receipt = send_notification_fanout(base=base, config=config, account=account,
            logical_key=logical_key, message=message, send_fn=send_fn, normalize_fn=normalize_fn,
            adapter_selector=adapter_selector)
        receipt.update(reason=decision["reason"], target_set=bool(receipt.get("children")))
        if attempt is not None:
            from src.application.trades.inbox import finish_trade_receipt_attempt
            finish_trade_receipt_attempt(inbox_path, inbox_id=inbox_id,
                attempt_id=attempt["attempt_id"], result=receipt)
        return receipt

    route = resolve_notification_delivery_route(config=config or {}, route_resolver=route_resolver)
    provider = route.get("provider")
    channel = route.get("channel")
    target = route.get("target")
    if not str(target or "").strip():
        _record_receipt_meta(base=base, config=config, deal=deal, payload=payload, result=result,
                             inbox_id=inbox_id, degraded=True, reason="route_missing")
        return {
            "enabled": True,
            "status": "skipped",
            "reason": "skipped_no_route",
            "provider": provider,
            "channel": channel,
            "target_set": False,
            "delivery_confirmed": False,
            "message_id": None,
        }

    deal_identity = str(broker_deal_key(deal) or _deal_id(deal, result, payload) or "").strip()
    if not deal_identity:
        return {"enabled": True, "status": "skipped", "reason": "skipped_missing_deal_identity",
                "delivery_confirmed": False, "message_id": None}

    account = str(result.get("account") or (payload or {}).get("internal_account")
                  or (payload or {}).get("account") or getattr(deal, "internal_account", "") or "").strip().lower()
    if not trade_receipt_delivery_is_current(base=base, config=config, account=account, route=route):
        return {"enabled": False, "status": "skipped", "reason": "delivery_authorization_closed",
                "attempted": False, "delivery_confirmed": False, "message_id": None}

    message = build_trade_intake_receipt_message(deal=deal, result=result, payload=payload)
    attempt = None
    transport_key = None
    try:
        if send_fn is None or normalize_fn is None:
            adapter = adapter_selector(provider)
            resolved_send_fn = send_fn or adapter.send_fn
            resolved_normalize_fn = normalize_fn or adapter.normalize_fn
        else:
            resolved_send_fn = send_fn
            resolved_normalize_fn = normalize_fn
        if not trade_receipt_delivery_is_current(base=base, config=config, account=account, route=route):
            return {"enabled": False, "status": "skipped", "reason": "delivery_authorization_closed",
                    "attempted": False, "delivery_confirmed": False, "message_id": None}
        if inbox_path is not None and inbox_id:
            from src.application.trades.inbox import begin_trade_receipt_attempt
            attempt = begin_trade_receipt_attempt(
                inbox_path, inbox_id=inbox_id, message=message,
                route={key: route.get(key) for key in ("provider", "channel", "target")},
                claim=inbox_claim, result_key=result.get("receipt_result_key"),
            )
            if not attempt["claimed"]:
                status = str(attempt["status"])
                return {"enabled": True, "status": "skipped",
                        "reason": ("skipped_duplicate" if status == "sent" else
                                   "skipped_duplicate_delivery_unknown" if status == "unknown" else
                                   f"durable_receipt_{status}"),
                        "delivery_confirmed": status == "sent", "message_id": None}
        if attempt is not None:
            message = attempt["message"]
            provider, channel, target = (attempt["route"][key] for key in ("provider", "channel", "target"))
        revision = ((attempt or {}).get("result_key") or result.get("receipt_result_key")
                    or result.get("resolution_revision") or result.get("revision")
                    or canonical_payload_hash({key: result.get(key) for key in ("status", "reason", "action")}))
        transport_key = build_notification_transport_key(canonical_payload_hash(
            {"deal": deal_identity, "revision": str(revision)}
        ))
        send_result = resolved_send_fn(
            base=base,
            channel=str(channel),
            target=str(target),
            message=message,
            notifications=route.get("notifications") or {},
            idempotency_key=transport_key,
        )
        normalized = normalize_notification_delivery_result(send_result, normalize_fn=resolved_normalize_fn)
    except TradePayloadClaimLost:
        raise
    except subprocess.TimeoutExpired as exc:
        normalized = {
            "ok": False,
            "command_ok": False,
            "delivery_confirmed": False,
            "returncode": 124,
            "message": f"TimeoutExpired: {exc}",
            "error_code": "SEND_TIMEOUT",
        }
    except Exception as exc:
        normalized = {
            "ok": False,
            "command_ok": False,
            "delivery_confirmed": False,
            "returncode": 1,
            "message": f"{type(exc).__name__}: {exc}",
            "error_code": "SEND_EXCEPTION",
        }

    message_id = _optional_str(normalized.get("message_id"))
    command_ok = bool(normalized.get("command_ok") or normalized.get("ok"))
    delivery_confirmed = bool(normalized.get("delivery_confirmed") or (normalized.get("ok") and message_id))
    status = "sent" if delivery_confirmed else ("unconfirmed" if command_ok else "failed")
    receipt = {
        "enabled": True,
        "status": status,
        "reason": decision["reason"],
        "provider": provider,
        "channel": channel,
        "target_set": True,
        "delivery_confirmed": delivery_confirmed,
        "message_id": message_id,
        "command_ok": command_ok,
        "returncode": int(normalized.get("returncode") or (0 if command_ok else 1)),
        "error_code": normalized.get("error_code"),
        "message_len": len(message),
        "send_message": _optional_str(normalized.get("message")),
        "transport_idempotency_key": transport_key,
    }
    if attempt is not None and attempt.get("claimed"):
        from src.application.trades.inbox import finish_trade_receipt_attempt
        classification = classify_trade_lifecycle_delivery_result(normalized)
        receipt.update(
            delivery_outcome=classification["outcome"],
            explicit_pre_acceptance_failure=classification["explicit_pre_acceptance_failure"],
            classification_evidence=classification["classification_evidence"],
            ambiguous_send=classification["outcome"] in {"unknown", "accepted"},
        )
        finish_trade_receipt_attempt(inbox_path, inbox_id=inbox_id,
                                     attempt_id=attempt["attempt_id"], result=receipt)
    _record_receipt_meta(base=base, config=config, deal=deal, payload=payload, result=result,
                         inbox_id=inbox_id, degraded=not delivery_confirmed, reason=status)
    return receipt


def _record_receipt_meta(
    *, base: Path, config: dict[str, Any] | None, deal: Any, payload: dict[str, Any] | None, result: dict[str, Any],
    inbox_id: str | None, degraded: bool, reason: str,
) -> None:
    source = payload if isinstance(payload, dict) else {}
    instrument = source.get("instrument_ref") if isinstance(source.get("instrument_ref"), dict) else {}
    account = str(result.get("account") or source.get("internal_account")
                  or getattr(deal, "internal_account", None) or "-").strip().lower()
    market = str(result.get("market") or instrument.get("market")
                 or getattr(deal, "market", None) or "-").strip().lower()
    try:
        report_system_meta_signal(
            base=base, unit=f"options-monitor-trade-intake-{account}.service",
            market=market, account=account, failure_code="TRADE_RECEIPT_UNCONFIRMED",
            stage="receipt_delivery", run_id=str(inbox_id or broker_deal_key(deal) or "-"),
            degraded=degraded, reason=reason, config=config, external=True,
        )
    except Exception:
        print("<3>RECEIPT_META_ALERT_INFRA_FAILED", file=sys.stderr)


def build_trade_lifecycle_notification_message(
    payload: dict[str, Any],
) -> str:
    frozen = dict(payload or {})
    transition = str(
        frozen.get("transition_type") or ""
    ).strip().lower()
    if transition == "combo_pair_confirmed":
        identity = frozen["identity"]
        fields: list[tuple[str, object]] = [("标的", identity["symbol"])]
        for role, label, direction, option in (
            ("funding_put", "Put 腿", "卖出", "Put"),
            ("participation_call", "Call 腿", "买入", "Call"),
        ):
            contract = identity[role + "_contract_key"]
            fields.append((label, f"{direction} {contract['expiration_ymd']} {contract['strike']} {option}"
                           f" · {identity['original_contracts']} 张"))
        fields.extend([
            ("确认时间", format_trade_time_beijing(frozen["confirmed_at_ms"])),
            ("组合", f"`{identity['group_id']}`"),
            ("处理", "两腿已关联同一 Combo；无需重复确认或录入"),
        ])
        return render_receipt(account=identity["account"], receipt_type="Combo 配对",
                              status="✅ 配对成功", fields=fields)
    reason = str(frozen.get("close_reason") or "").strip().lower()
    reason_text = {
        "trade_close": "主动交易平仓",
        "assignment": "被指派",
        "exercise": "已行权",
        "expiration_no_settlement": "到期未行权",
        "expire_close": "到期未行权",
    }.get(reason, reason or "待确认")
    status_text = {
        "option_leg_closed": "⏳ 期权腿已平仓",
        "resolution_confirmed": "✅ 平仓结果已确认",
        "needs_review": "⚠️ 平仓原因待复核",
        "conflict": "⚠️ 平仓证据冲突",
        "resolution_corrected": "✅ 平仓结果已更正",
    }.get(transition, "期权平仓状态更新")
    fields: list[tuple[str, object]] = [
        ("标的", frozen.get("symbol") or "-"),
    ]
    contract = " ".join(
        str(item)
        for item in (
            frozen.get("expiration_ymd"),
            frozen.get("strike"),
            _option_type_text(_optional_str(frozen.get("option_type"))),
        )
        if item not in (None, "")
    )
    if contract:
        fields.append(("合约", contract))
    if transition == "resolution_confirmed":
        fields.append(("原因", reason_text))
    total_contracts = frozen.get("total_contracts")
    if total_contracts is None:
        total_contracts = sum(
            int(item.get("contracts") or 0)
            for item in list(frozen.get("allocations") or [])
            if isinstance(item, dict)
        )
    if total_contracts:
        fields.append(("数量", f"{total_contracts} 张"))
    reason_codes = [
        str(item)
        for item in list(frozen.get("reason_codes") or [])
        if str(item or "").strip()
    ]
    if reason_codes:
        fields.append(("诊断", ", ".join(reason_codes)))
    fields.append(
        (
            "案件",
            f"`{str(frozen.get('case_id') or '').strip()}`",
        )
    )
    return render_receipt(
        account=str(frozen.get("account") or "-"),
        receipt_type="期权平仓",
        status=status_text,
        fields=fields,
    )


def _batch_member_payload(member: dict[str, Any]) -> dict[str, Any]:
    return (
        dict(member.get("payload") or {})
        if isinstance(member.get("payload"), dict)
        else {}
    )


def _batch_member_transition(member: dict[str, Any]) -> str:
    payload = _batch_member_payload(member)
    return str(
        member.get("transition_type")
        or payload.get("transition_type")
        or ""
    ).strip().lower()


def _lifecycle_transition_priority(transition: str) -> int:
    return {
        "conflict": 5,
        "needs_review": 4,
        "resolution_corrected": 3,
        "resolution_confirmed": 2,
        "option_leg_closed": 1,
    }.get(str(transition or "").strip().lower(), 0)


def _lifecycle_transition_text(transition: str) -> str:
    return {
        "conflict": "⚠️ 证据冲突",
        "needs_review": "⚠️ 原因待复核",
        "resolution_corrected": "✅ 结果已更正",
        "resolution_confirmed": "✅ 结果已确认",
        "option_leg_closed": "⏳ 期权腿已平仓",
    }.get(str(transition or "").strip().lower(), "状态更新")


def _batch_representatives(
    members: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    selected: dict[str, dict[str, Any]] = {}
    for index, member in enumerate(members):
        payload = _batch_member_payload(member)
        case_id = str(
            member.get("case_id") or payload.get("case_id") or ""
        ).strip()
        group_key = case_id or str(
            member.get("outbox_id") or f"missing-{index}"
        )
        transition = _batch_member_transition(member)
        rank = (
            int(member.get("resolution_revision") or 0),
            int(member.get("created_at_ms") or 0),
            _lifecycle_transition_priority(transition),
            str(member.get("outbox_id") or ""),
        )
        previous = selected.get(group_key)
        if previous is None or rank > previous["_representative_rank"]:
            selected[group_key] = {
                **member,
                "_representative_rank": rank,
                "_case_group_key": group_key,
            }
    representatives = list(selected.values())
    representatives.sort(
        key=lambda member: (
            -_lifecycle_transition_priority(
                _batch_member_transition(member)
            ),
            str(
                _batch_member_payload(member).get("account") or ""
            ).strip().lower(),
            str(
                _batch_member_payload(member).get("symbol") or ""
            ).strip().upper(),
            str(
                _batch_member_payload(member).get("expiration_ymd")
                or ""
            ),
            str(_batch_member_payload(member).get("strike") or ""),
            str(member.get("_case_group_key") or ""),
            str(member.get("outbox_id") or ""),
        )
    )
    return representatives


def build_trade_lifecycle_notification_batch_message(
    payload: dict[str, Any],
) -> str:
    frozen = dict(payload or {})
    raw_members = frozen.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        raise ValueError("lifecycle notification batch has no members")
    members = [
        dict(item)
        if isinstance(item, dict)
        else {
            "outbox_id": f"invalid-{index}",
            "case_id": f"invalid-{index}",
            "payload": {},
        }
        for index, item in enumerate(raw_members)
    ]
    representatives = _batch_representatives(members)
    if len(representatives) == 1:
        return build_trade_lifecycle_notification_message(
            _batch_member_payload(representatives[0])
        )
    accounts = sorted(
        {
            str(_batch_member_payload(member).get("account") or "-")
            .strip()
            .lower()
            or "-"
            for member in representatives
        }
    )
    highest_transition = (
        _batch_member_transition(representatives[0])
        if representatives
        else ""
    )
    rows: list[str] = []
    for index, member in enumerate(
        representatives[:MAX_LIFECYCLE_BATCH_DISPLAY_ITEMS],
        start=1,
    ):
        item = _batch_member_payload(member)
        transition = _batch_member_transition(member)
        contract = " ".join(
            str(value)
            for value in (
                item.get("expiration_ymd"),
                item.get("strike"),
                _option_type_text(_optional_str(item.get("option_type"))),
            )
            if value not in (None, "")
        )
        rows.append(
            " · ".join(
                (
                    f"{index}.",
                    _lifecycle_transition_text(transition),
                    str(item.get("account") or "-"),
                    str(item.get("symbol") or "-"),
                    contract or "合约待确认",
                    f"`{str(item.get('case_id') or member.get('case_id') or '-').strip() or '-'}`",
                )
            )
        )
    remaining = max(
        0,
        len(representatives) - MAX_LIFECYCLE_BATCH_DISPLAY_ITEMS,
    )
    if remaining:
        rows.append(f"另有 {remaining} 个案件未展开")
    return render_receipt(
        account=" / ".join(accounts),
        receipt_type="期权平仓批次",
        status=_lifecycle_transition_text(highest_transition),
        fields=(
            (
                "范围",
                f"{len(members)} 条意图 · {len(representatives)} 个案件",
            ),
            ("批次", f"`{str(frozen.get('batch_id') or '-').strip()}`"),
        ),
        sections=(("明细", rows),),
    )


def resolve_trade_lifecycle_notification_batch_route(
    *,
    config: dict[str, Any] | None,
    base: Path | None = None,
    account: str | None = None,
    route_resolver: Callable[..., dict[str, Any]] = (
        resolve_notification_route_from_config
    ),
) -> dict[str, Any]:
    if uses_proactive_fanout(config):
        # The dispatcher owns logical batches; the fanout owns physical recipients.
        from src.application.account_config import accounts_from_config
        accounts = sorted(set(accounts_from_config(config or {}, fallback=())) | {
            label for item in (config or {}).get("notifications", {}).get("routes", [])
            for label in item.get("accounts", [])} | ({account} if account else set()))
        identities = [(account, route["identity_key"])
            for account in accounts for route in resolve_notification_delivery_routes(
                config=config, account=account, base=base)]
        account_keys = {label: canonical_payload_hash({"recipients": sorted(identity for owner, identity in identities
                        if owner == label)}) for label in accounts if any(owner == label for owner, _ in identities)}
        return {**build_notification_batch_route(provider="fanout", channel="fanout",
                    target="proactive-account-routes"), "route_available": bool(account_keys.get(account)) if account is not None else bool(identities),
                "account_route_keys": account_keys,
                "attribution_route_key": account_keys.get(account) if account is not None
                    else canonical_payload_hash({"recipients": sorted(identities)})}
    route = resolve_notification_delivery_route(
        config=config or {},
        route_resolver=route_resolver,
    )
    target = str(route.get("target") or "").strip()
    provider = str(route.get("provider") or "").strip()
    channel = str(route.get("channel") or "").strip()
    if route.get("enabled") is False or not target or not provider or not channel:
        return {**route, "route_available": False}
    return {
        **route,
        **build_notification_batch_route(
            provider=provider,
            channel=channel,
            target=target,
        ),
        "route_available": True,
        **({"attribution_route_key": notification_reminder_route_key(config=config or {}, base=base)}
           if base is not None else {}),
    }


def classify_trade_lifecycle_delivery_result(
    normalized: dict[str, Any],
) -> dict[str, Any]:
    result = dict(normalized or {})
    delivery_confirmed = bool(
        result.get("delivery_confirmed")
        or (result.get("ok") and result.get("message_id"))
    )
    command_ok = bool(result.get("command_ok") or result.get("ok"))
    ambiguous = bool(
        result.get("ambiguous_send")
        or result.get("duplicate_risk")
        or (
            result.get("fallback_used")
            and not delivery_confirmed
        )
    )
    http_status = result.get("http_status")
    provider_code = result.get("provider_response_code")
    if provider_code is None:
        provider_code = result.get("feishu_code")
    provider_rejected = bool(
        not ambiguous
        and isinstance(http_status, int)
        and (
            400 <= http_status <= 499
            or (
                200 <= http_status <= 299
                and provider_code not in (None, 0, "0")
            )
        )
    )
    pre_io_failure = bool(
        result.get("explicit_pre_acceptance_failure")
        or (
            result.get("local_error_code")
            and not result.get("http_attempts")
            and http_status is None
        )
    )
    if delivery_confirmed:
        outcome = "confirmed"
    elif ambiguous:
        outcome = "unknown"
    elif provider_rejected or pre_io_failure:
        outcome = "explicit_failed"
    elif command_ok:
        outcome = "accepted"
    else:
        outcome = "unknown"
    return {
        "outcome": outcome,
        "delivery_confirmed": delivery_confirmed,
        "command_ok": command_ok,
        "explicit_pre_acceptance_failure": (
            outcome == "explicit_failed"
        ),
        "classification_evidence": {
            "http_status": http_status,
            "provider_response_code": provider_code,
            "ambiguous_send": bool(result.get("ambiguous_send")),
            "duplicate_risk": bool(result.get("duplicate_risk")),
            "fallback_used": bool(result.get("fallback_used")),
            "local_error_code": result.get("local_error_code"),
            "idempotency_key": result.get("idempotency_key"),
            "effective_idempotency_key": result.get(
                "effective_idempotency_key"
            ),
            "http_attempt_count": len(
                result.get("http_attempts")
                if isinstance(result.get("http_attempts"), list)
                else []
            ),
        },
    }


def send_trade_lifecycle_outbox_payload(
    *,
    base: Path,
    config: dict[str, Any] | None,
    receipt_config: dict[str, Any] | None,
    payload: dict[str, Any],
    send_fn: Callable[..., Any] | None = None,
    normalize_fn: Callable[..., dict[str, Any]] | None = None,
    route_resolver: Callable[..., dict[str, Any]] = (
        resolve_notification_route_from_config
    ),
    adapter_selector: Callable[[Any], Any] = (
        select_notification_delivery_adapter
    ),
) -> dict[str, Any]:
    if not notifications_enabled(config):
        if uses_proactive_fanout(config):
            return {"status": "pending", "has_retryable_children": True, "attempted": False,
                    "delivery_confirmed": False, "reason": "notifications_disabled"}
        return {"status": "explicit_failed", "explicit_pre_acceptance_failure": True,
                "error": "notifications are disabled", "delivery_confirmed": False,
                "classification_evidence": {"preflight": "notifications_disabled"}}
    cfg = dict(receipt_config or {})
    if cfg.get("enabled", True) is False:
        if uses_proactive_fanout(config):
            return {"status": "pending", "has_retryable_children": True, "attempted": False,
                    "delivery_confirmed": False, "reason": "receipt_disabled"}
        return {
            "status": "explicit_failed",
            "explicit_pre_acceptance_failure": True,
            "error": "trade receipt delivery is disabled",
            "classification_evidence": {
                "preflight": "receipt_disabled"
            },
        }
    if uses_proactive_fanout(config):
        is_batch = payload.get("schema_version") == BATCH_RENDERER_VERSION and isinstance(payload.get("members"), list)
        members = payload["members"] if is_batch else [{"payload": payload}]
        accounts = {str(member["payload"].get("account") or "").strip().lower() for member in members}
        if len(accounts) != 1 or "" in accounts:
            raise ValueError("proactive lifecycle batches require one account")
        account = next(iter(accounts))
        logical_key = "lifecycle:" + str(payload.get("batch_id") or canonical_payload_hash(payload))
        from src.application.notification_fanout import notification_fanout_id, read_notification_fanout
        existing = read_notification_fanout(base=base,
            fanout_id=notification_fanout_id(account=account, logical_key=logical_key))
        if existing is None and any(member["payload"].get("transition_type") == "combo_pair_confirmed"
                                    for member in members):
            route = resolve_trade_lifecycle_notification_batch_route(config=config, base=base, account=account)
            if any(member["payload"].get("receipt_route", {}).get("attribution_route_key")
                   != route.get("attribution_route_key") for member in members):
                return {"status": "explicit_failed", "explicit_pre_acceptance_failure": True,
                        "delivery_confirmed": False, "error": "Combo receipt route binding changed"}
        message = payload.get("_frozen_message") or (build_trade_lifecycle_notification_batch_message(payload)
            if is_batch else build_trade_lifecycle_notification_message(payload))
        return send_notification_fanout(base=base, config=config, account=account,
            logical_key=logical_key, message=message, send_fn=send_fn, normalize_fn=normalize_fn,
            adapter_selector=adapter_selector, max_attempts=3, retry_delays_ms=(60_000, 300_000))
    route = resolve_trade_lifecycle_notification_batch_route(
        config=config or {},
        route_resolver=route_resolver,
        base=base,
    )
    members = payload.get("members", []) if payload.get("schema_version") == BATCH_RENDERER_VERSION else [{"payload": payload}]
    accounts = {str(member["payload"].get("account") or "").strip().lower() for member in members}
    if not accounts or not all(trade_receipt_delivery_is_current(
            base=base, config=config, account=account, route=route) for account in accounts):
        return {"status": "pending", "attempted": False, "delivery_confirmed": False,
                "reason": "delivery_authorization_closed"}
    target = route.get("target")
    if not bool(route.get("route_available")):
        return {
            "status": "explicit_failed",
            "explicit_pre_acceptance_failure": True,
            "error": "notification route is unavailable",
            "classification_evidence": {
                "preflight": "route_unavailable"
            },
        }
    is_batch = (
        str(payload.get("schema_version") or "").strip()
        == BATCH_RENDERER_VERSION
        and isinstance(payload.get("members"), list)
    )
    batch_id = str(payload.get("batch_id") or "").strip()
    combo_payloads = [member["payload"] for member in payload.get("members", [])
                      if member.get("transition_type") == "combo_pair_confirmed"] if is_batch else (
        [payload] if payload.get("transition_type") == "combo_pair_confirmed" else [])
    if combo_payloads and (not is_batch or any(
        any(not item.get("receipt_route", {}).get(key)
            or item["receipt_route"][key] != route.get(key) for key in (
                "provider", "channel", "target_fingerprint", "route_fingerprint", "attribution_route_key"))
        for item in combo_payloads
    )):
        return {"status": "explicit_failed", "explicit_pre_acceptance_failure": True,
                "delivery_confirmed": False, "error": "Combo receipt route binding changed",
                "classification_evidence": {"preflight": "combo_receipt_route_mismatch"}}
    if is_batch:
        frozen_route = (
            dict(payload.get("route") or {})
            if isinstance(payload.get("route"), dict)
            else {}
        )
        mismatch = any(
            str(frozen_route.get(key) or "").strip()
            != str(route.get(key) or "").strip()
            for key in (
                "provider",
                "channel",
                "target_fingerprint",
                "route_fingerprint",
            )
        )
        if not batch_id or mismatch:
            return {
                "status": "explicit_failed",
                "explicit_pre_acceptance_failure": True,
                "error": (
                    "notification batch route changed before delivery"
                    if mismatch
                    else "notification batch identity is unavailable"
                ),
                "batch_id": batch_id or None,
                "classification_evidence": {
                    "preflight": (
                        "route_fingerprint_mismatch"
                        if mismatch
                        else "batch_identity_unavailable"
                    ),
                    "resolved_route_fingerprint": route.get(
                        "route_fingerprint"
                    ),
                    "frozen_route_fingerprint": frozen_route.get(
                        "route_fingerprint"
                    ),
                },
            }
    if send_fn is None or normalize_fn is None:
        try:
            adapter = adapter_selector(route.get("provider"))
        except ValueError as exc:
            return {
                "status": "explicit_failed",
                "explicit_pre_acceptance_failure": True,
                "error": f"{type(exc).__name__}: {exc}",
                "batch_id": batch_id or None,
                "classification_evidence": {
                    "preflight": "adapter_unavailable"
                },
            }
        resolved_send_fn = send_fn or adapter.send_fn
        resolved_normalize_fn = normalize_fn or adapter.normalize_fn
    else:
        resolved_send_fn = send_fn
        resolved_normalize_fn = normalize_fn
    message = payload.get("_frozen_message") or (
        build_trade_lifecycle_notification_batch_message(payload)
        if is_batch
        else build_trade_lifecycle_notification_message(payload)
    )
    send_kwargs = {
        "base": base,
        "channel": str(route.get("channel") or ""),
        "target": str(target),
        "message": message,
        "notifications": route.get("notifications") or {},
    }
    if is_batch:
        send_kwargs["idempotency_key"] = batch_id
    if not all(trade_receipt_delivery_is_current(
            base=base, config=config, account=account, route=route) for account in accounts):
        return {"status": "pending", "attempted": False, "delivery_confirmed": False,
                "reason": "delivery_authorization_closed"}
    send_result = resolved_send_fn(
        **send_kwargs,
    )
    normalized = normalize_notification_delivery_result(
        send_result,
        normalize_fn=resolved_normalize_fn,
    )
    message_id = _optional_str(normalized.get("message_id"))
    classification = classify_trade_lifecycle_delivery_result(normalized)
    delivery_confirmed = bool(classification["delivery_confirmed"])
    command_ok = bool(classification["command_ok"])
    outcome = str(classification["outcome"])
    actual_route_key = normalized.get("attribution_route_key")
    if combo_payloads and actual_route_key != route.get("attribution_route_key"):
        delivery_confirmed, outcome = False, "unknown"
    return {
        "status": outcome,
        "delivery_confirmed": delivery_confirmed,
        "explicit_pre_acceptance_failure": bool(
            classification["explicit_pre_acceptance_failure"]
        ) and outcome == "explicit_failed",
        "message_id": message_id,
        "command_ok": command_ok,
        "error_code": normalized.get("error_code"),
        "send_message": _optional_str(normalized.get("message")),
        "message_len": len(message),
        "batch_id": batch_id or None,
        "transport_idempotency_key": (
            batch_id if is_batch else None
        ),
        "classification_evidence": classification[
            "classification_evidence"
        ],
        "attribution_route_key": actual_route_key,
    }


def decide_trade_intake_receipt(
    *,
    receipt_config: dict[str, Any] | None,
    apply_changes: bool,
    state: dict[str, Any] | None,
    deal_id: str | None,
    result: dict[str, Any],
) -> dict[str, Any]:
    cfg = dict(receipt_config or {})
    if not apply_changes:
        return {"should_send": False, "reason": "skipped_dry_run"}
    if cfg.get("enabled", True) is False:
        return {"should_send": False, "reason": "skipped_disabled"}

    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or "").strip().lower()
    if result.get("receipt_kind") == "verification_pending":
        status = str((result.get("diagnostics") or {}).get("notification_category") or status)
    if status == "applied":
        return {"should_send": bool(cfg.get("notify_applied", True)), "reason": "applied"}
    if status == "unresolved":
        if not bool(cfg.get("notify_unresolved", True)):
            return {"should_send": False, "reason": "unresolved_disabled"}
        if _receipt_delivered(state, deal_id):
            return {"should_send": False, "reason": "skipped_unresolved_already_notified"}
        if _receipt_delivery_is_ambiguous(state, deal_id):
            return {
                "should_send": False,
                "reason": "skipped_unresolved_delivery_unknown",
            }
        if _receipt_needs_retry(state, deal_id):
            return {"should_send": True, "reason": "unresolved_retry_unconfirmed_receipt"}
        return {"should_send": True, "reason": "unresolved"}
    if status == "failed":
        if not bool(cfg.get("notify_failed", True)):
            return {"should_send": False, "reason": "failed_disabled"}
        if _receipt_delivered(state, deal_id):
            return {"should_send": False, "reason": "skipped_failed_already_notified"}
        if _receipt_delivery_is_ambiguous(state, deal_id):
            return {
                "should_send": False,
                "reason": "skipped_failed_delivery_unknown",
            }
        if _receipt_needs_retry(state, deal_id):
            return {"should_send": True, "reason": "failed_retry_unconfirmed_receipt"}
        return {"should_send": True, "reason": "failed"}
    if status == "skipped" and reason == "not_option_deal":
        return {"should_send": False, "reason": "skipped_not_option_deal"}
    if status == "skipped" and reason == "duplicate_deal_id":
        if bool(cfg.get("notify_duplicate", False)):
            return {"should_send": True, "reason": "duplicate"}
        if _receipt_delivery_is_ambiguous(state, deal_id):
            return {
                "should_send": False,
                "reason": "skipped_duplicate_delivery_unknown",
            }
        if bool(cfg.get("retry_unconfirmed_duplicate", True)) and _receipt_needs_retry(state, deal_id):
            return {"should_send": True, "reason": "duplicate_retry_unconfirmed_receipt"}
        return {"should_send": False, "reason": "skipped_duplicate"}
    return {"should_send": False, "reason": f"skipped_status:{status or 'unknown'}"}


def build_trade_intake_receipt_message(
    *,
    deal: Any,
    result: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> str:
    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or "").strip() or "-"
    applied = status == "applied"
    diagnostics_raw = result.get("diagnostics")
    diagnostics = cast(dict[str, Any], diagnostics_raw) if isinstance(diagnostics_raw, dict) else {}
    needs_lot_confirmation = status == "unresolved" and reason == "ambiguous_assigned_stock_sale"
    kind = result.get("receipt_kind")
    status_rules = (
        (kind == "verification_pending", "⚠️ 记录状态待核对"),
        (kind == "pending_retry", "⚠️ 暂未记录"),
        (kind == "recorded", "✅ 已记录"),
        (status == "skipped" and reason == "duplicate_deal_id", "✅ 已处理"),
        (status == "failed" and reason == "projection_verification_failed", "❌ 写入异常"),
        (needs_lot_confirmation, "⚠️ 待确认"),
        (applied, "✅ 已完成"),
    )
    status_text = next((text for condition, text in status_rules if condition), "❌ 未记录")

    account = _value("account", deal, result, payload) or "-"
    symbol = _value("symbol", deal, result, payload) or "-"
    action = _action_text(deal, result, payload)
    option_type = _value("option_type", deal, result, payload)
    expiration = _value("expiration_ymd", deal, result, payload) or _value("expiration", deal, result, payload)
    strike = _value("strike", deal, result, payload)
    contracts = _value("contracts", deal, result, payload) or _value("qty", deal, result, payload)
    price = _value("price", deal, result, payload)
    trade_time = format_trade_time_beijing(_trade_time_ms(deal, result, payload))
    deal_id = _deal_id(deal, result, payload) or "-"
    verification_raw = diagnostics.get("post_write_projection_verification")
    verification = cast(dict[str, Any], verification_raw) if isinstance(verification_raw, dict) else {}
    checks_raw = verification.get("checks")
    checks = checks_raw if isinstance(checks_raw, list) else []
    first_check = cast(dict[str, Any], checks[0]) if len(checks) == 1 and result.get("action") != "open_close" and isinstance(checks[0], dict) else {}

    fields: list[tuple[str, object]] = [("动作", action), ("标的", symbol)]
    contract_parts = [part for part in (expiration, strike, _option_type_text(option_type)) if part not in (None, "")]
    if contract_parts:
        fields.append(("合约", " ".join(str(part) for part in contract_parts)))
    if contracts not in (None, ""):
        fields.append(("数量", f"{contracts} 张"))
    if result.get("action") == "open_close":
        operations = result.get("operations") or []
        closing = sum(int(item.get("contracts_to_close") or 0) for item in operations)
        if closing and contracts:
            fields.append(("分配", f"平仓 {closing} 张 · 开仓 {int(contracts) - closing} 张"))
    if price not in (None, ""):
        fields.append(("成交", price))
    funds = _premium_cashflow_text(deal, result, payload)
    if funds:
        fields.append(("资金", funds))
    if trade_time:
        fields.append(("时间", trade_time))
    if first_check and first_check.get("actual_contracts_open_after") == first_check.get("expected_contracts_open_after"):
        fields.append(
            (
                "目标持仓",
                f"{first_check.get('contracts_open_before')} → {first_check.get('actual_contracts_open_after')}"
,
            )
        )
    quality = result.get("position_quality_check") or {}
    if quality and quality.get("status") not in {"trusted"}:
        checks = quality.get("checks") or []
        mismatch = any(check.get("status") in {"warn", "fail"}
                       or (check.get("observed") or {}).get("observed_mismatch_count", 0) > 0 for check in checks)
        fields.append(("持仓核对", "OM 与 OpenD 持仓存在差异，需核对" if mismatch else "OpenD 对照尚未完成，成交已记录"))
    attribution = result.get("attribution_result") or {}
    pending_candidate_rows: list[str] = []
    if attribution.get("status"):
        status = attribution["status"]
        candidates = list(attribution.get("candidate_ids") or [])
        reasons = set(attribution.get("reason_codes") or ())
        auto_committing = bool(
            attribution.get("rules_enabled")
            and attribution.get("selected_candidate_id")
            and "awaiting_ledger_commit" in reasons
        )
        auto_narrowed_pending_capacity = bool(
            attribution.get("rules_enabled")
            and reasons == {"capacity_authority_unavailable", "wheel_call_narrowed_by_cost_floor_and_scan"}
        )
        observation_only_missing = bool(
            "capacity_authority_unavailable" in reasons
            and all(
                code in {"capacity_authority_unavailable", "position_snapshot_unavailable"}
                or code.startswith(("missing:", "invalid:", "snapshot_"))
                for code in reasons
            )
        )
        single_pending_capacity = bool(
            attribution.get("rules_enabled")
            and len(candidates) == 1
            and observation_only_missing
        )
        origin = {"rule": "按规则", "intent": "按已登记意图", "manual": "经人工确认", "inherited": "沿用已记录关系"}.get(attribution.get("origin"), "已记录")
        text = {"linked": f"{origin}关联 {str(attribution.get('strategy') or '策略').title()}",
                "ordinary": "普通单腿" + ("（经人工确认）" if attribution.get("origin") == "manual" else "；当前没有策略匹配"),
                "pending": "成交已入账，" + attribution_pending_text(attribution),
                "conflict": "成交已入账，" + attribution_pending_text(attribution) + "；暂停相关 Wheel 新增建议", "not_applicable": "本次无需新增策略归属"}.get(status, "尚未评估")
        if status in {"pending", "conflict"} and len(candidates) > 1 and not (
            auto_committing or auto_narrowed_pending_capacity
        ):
            text += f"（{len(candidates)} 个候选）"
        fields.append(("策略", text))
        if status in {"pending", "conflict"}:
            if not attribution.get("rules_enabled"):
                fields.append(("自动归属", "该成交发生时尚未完成当前规则切换；需人工核对。"))
            fields.append(("查询入口", "OM Bot：查看成交归属"))
            if status == "pending" and not (
                auto_committing or auto_narrowed_pending_capacity or single_pending_capacity
            ):
                pending_candidate_rows = _pending_attribution_candidate_rows(attribution)
        coverage = attribution.get("coverage") or {}
        if coverage:
            put = attribution.get("direction") == "put"
            labels = ({"none": "尚未安排", "partial": "部分安排", "full": "全部安排"} if put else
                      {"none": "未覆盖", "partial": "部分覆盖", "full": "已全覆盖"})
            label = labels.get(coverage.get("status"), "待核实" if coverage.get("status") != "not_applicable" else "本阶段无剩余额度")
            amount = f"{coverage['committed_shares']} / {coverage['target_shares']} 股，" if coverage.get("committed_shares") is not None and coverage.get("target_shares") is not None else ""
            fields.append(("CSP 安排" if put else "CC 覆盖", amount + label))
            if coverage.get("available_shares") is not None:
                fields.append(("分支剩余", f"{coverage['available_shares']} 股"))
    elif applied and result.get("action") in {"open", "open_close"}:
        fields.append(("策略", "归属尚未核实；已记录成交不代表已关联 Wheel。"))
    if kind:
        cause = {
            "sqlite_transient": "数据库短暂争用，本次记录未完成",
            "storage_permission": "数据库写入权限不足",
            "storage_full": "数据库存储空间不足",
            "storage_schema": "数据库结构或存储异常",
            "invalid_input": "成交信息不完整或不符合记录要求",
            "processing_error": "成交处理异常，需要检查记录服务",
        }.get(diagnostics.get("failure_category"), {
            "interrupted_before_recording": "处理进程中断；已核对本次尚未记录",
        }.get(reason, "成交处理未完成，需要核查"))
        policy = result.get("retry_policy") or {}
        if kind == "recorded":
            cause = ("自动恢复后已确认记录成功"
                     if diagnostics.get("recovered_from_ledger") or int(policy.get("attempt_count", 0)) > 1 else "")
        elif kind == "verification_pending":
            cause = "暂时无法确认账本记录状态"
            fields.append(("处理", "成交是否已记录仍在核对，请勿重复提交"))
        elif kind == "pending_retry" and policy.get("retryable"):
            fields.append(("重试", "成交暂未记录，将自动重试，无需重复提交"))
        else:
            fields.append(("重试", "成交未记录，不会自动重试，需要人工处理"))
            fields.append(("处理", "请检查上述原因，修复后由操作员恢复处理"))
        if cause:
            fields.append(("诊断", cause))
    else:
        if not applied:
            fields.append(("原因", {
                "projection_verification_failed": "成交记录与持仓核对不一致，需要核查",
                "waiting_settlement_evidence": "结算信息尚未确认",
                "ambiguous_assigned_stock_sale": "卖出对应的接货批次待确认",
                "duplicate_deal_id": "该成交已处理，无需重复提交",
                "late_settlement_conflicts_with_expire_close": "期权已按到期作废落账，但收到延迟正股交割成交，请核对是否被指派并人工更正",
                "stock_settlement_outside_lifecycle_window": "正股交割成交超出期权交收窗口，需要人工核查",
            }.get(reason, "成交暂未记录，需要核查")))
    sections: list[tuple[str, list[str]]] = []
    if needs_lot_confirmation:
        candidate_lines = _assigned_stock_candidate_lines(diagnostics)
        if candidate_lines:
            fields.append(("说明", "请选择这笔卖出对应的接货批次，确认后才能记录。"))
            rows = [line.replace("：", "｜", 1) for line in candidate_lines]
            rows.append("下一步｜回复“选择 A”")
            rows.append(f"编号｜`{deal_id}`")
            sections.append(("可选批次", rows))
    if not sections:
        fields.append(("编号", f"`{deal_id}`"))
    if pending_candidate_rows:
        sections.append(("待归属候选", pending_candidate_rows))
    return render_receipt(
        account=account,
        receipt_type="成交",
        status=status_text,
        fields=fields,
        sections=sections,
    )


def _receipt_needs_retry(state: dict[str, Any] | None, deal_id: str | None) -> bool:
    receipt = _stored_receipt(state, deal_id)
    if receipt is None:
        return False
    if not receipt:
        return True
    if bool(receipt.get("delivery_confirmed")):
        return False
    if receipt.get("fanout_id"):
        return receipt.get("has_retryable_children") is True
    status = str(receipt.get("status") or "").strip().lower()
    if status in {"unconfirmed", "outbox_managed"}:
        return False
    if bool(receipt.get("ambiguous_send")):
        return False
    return status == "failed"


def _receipt_delivery_is_ambiguous(
    state: dict[str, Any] | None,
    deal_id: str | None,
) -> bool:
    receipt = _stored_receipt(state, deal_id)
    if not receipt or bool(receipt.get("delivery_confirmed")):
        return False
    if receipt.get("fanout_id") and receipt.get("has_retryable_children"):
        return False
    status = str(receipt.get("status") or "").strip().lower()
    return (
        status in {"unconfirmed", "outbox_managed"}
        or bool(receipt.get("command_ok"))
        or bool(receipt.get("ambiguous_send"))
    )


def _stored_receipt(
    state: dict[str, Any] | None,
    deal_id: str | None,
) -> dict[str, Any] | None:
    key = str(deal_id or "").strip()
    if not key or not isinstance(state, dict):
        return None
    for bucket_name in ("processed_deal_ids", "failed_deal_ids", "unresolved_deal_ids"):
        bucket = state.get(bucket_name)
        if not isinstance(bucket, dict):
            continue
        item = bucket.get(key)
        if not isinstance(item, dict):
            continue
        receipt = item.get("receipt")
        if not isinstance(receipt, dict):
            return {}
        return dict(receipt)
    return None


def _receipt_delivered(state: dict[str, Any] | None, deal_id: str | None) -> bool:
    receipt = _stored_receipt(state, deal_id)
    return bool(receipt and receipt.get("delivery_confirmed"))


def _deal_id(deal: Any, result: dict[str, Any], payload: dict[str, Any] | None) -> str | None:
    return (
        _optional_str(result.get("deal_id"))
        or _optional_str(getattr(deal, "deal_id", None))
        or _optional_str((payload or {}).get("deal_id"))
        or _optional_str((payload or {}).get("dealID"))
        or _optional_str((payload or {}).get("id"))
    )


def _trade_time_ms(deal: Any, result: dict[str, Any], payload: dict[str, Any] | None) -> Any:
    for value in (
        result.get("trade_time_ms"),
        getattr(deal, "trade_time_ms", None),
        (payload or {}).get("trade_time_ms"),
        (payload or {}).get("fill_time_ms"),
    ):
        if value not in (None, ""):
            return value
    return None


def _value(name: str, deal: Any, result: dict[str, Any], payload: dict[str, Any] | None) -> str | None:
    if name == "account":
        return _optional_str(result.get("account")) or _optional_str(getattr(deal, "internal_account", None))
    return _optional_str(getattr(deal, name, None)) or _optional_str((payload or {}).get(name))


def _action_text(deal: Any, result: dict[str, Any], payload: dict[str, Any] | None) -> str:
    effect = _optional_str(result.get("action")) or _optional_str(getattr(deal, "position_effect", None)) or _optional_str((payload or {}).get("position_effect"))
    side = _optional_str(getattr(deal, "side", None)) or _optional_str((payload or {}).get("side")) or _optional_str((payload or {}).get("trd_side"))
    effect_text = {"open": "开仓", "close": "平仓", "open_close": "先平仓后开仓"}.get(str(effect or "").lower(), str(effect or "-"))
    side_text = {"sell": "卖出", "buy": "买入"}.get(str(side or "").lower(), str(side or ""))
    return " / ".join(part for part in (effect_text, side_text) if part)


def _option_type_text(value: str | None) -> str | None:
    raw = str(value or "").strip().lower()
    if raw == "put":
        return "Put"
    if raw == "call":
        return "Call"
    return _optional_str(value)


def _premium_cashflow_text(deal: Any, result: dict[str, Any], payload: dict[str, Any] | None) -> str | None:
    if str(_value("option_type", deal, result, payload) or "").lower() not in {"put", "call"}:
        return None
    side = str(_value("side", deal, result, payload) or "").lower()
    values = (
        _value("price", deal, result, payload),
        _value("contracts", deal, result, payload) or _value("qty", deal, result, payload),
        _value("multiplier", deal, result, payload),
    )
    currency = str(_value("currency", deal, result, payload) or "").upper()
    if side not in {"buy", "sell"} or not currency or any(value is None for value in values):
        return None
    try:
        amount = Decimal(values[0]) * Decimal(values[1]) * Decimal(values[2])
    except (InvalidOperation, TypeError, ValueError):
        return None
    direction = "流入" if side == "sell" else "流出"
    return f"权利金毛{direction} {currency} {amount:,.2f}"


def _assigned_stock_candidate_lines(diagnostics: dict[str, Any]) -> list[str]:
    candidates_raw = diagnostics.get("candidates")
    candidates = candidates_raw if isinstance(candidates_raw, list) else []
    lines: list[str] = []
    for idx, item in enumerate(candidates[:10]):
        if not isinstance(item, dict):
            continue
        label = chr(ord("A") + idx)
        symbol = _optional_str(item.get("symbol")) or "-"
        currency = _optional_str(item.get("currency")) or "-"
        shares = _optional_str(item.get("shares_remaining")) or "-"
        cost = _optional_str(item.get("stock_cost_per_share")) or _optional_str(item.get("assignment_price"))
        opened = format_trade_time_beijing(item.get("opened_at_ms"))
        lot_id = _optional_str(item.get("stock_lot_id")) or "-"
        parts = [f"{label}：{symbol} {currency}", f"剩余 {shares} 股"]
        if cost:
            parts.append(f"成本 {cost}/股")
        if opened:
            parts.append(f"指派时间 {opened}")
        parts.append(f"lot_id={lot_id}")
        reject_reasons_raw = item.get("reject_reasons")
        reject_reasons = [str(reason) for reason in reject_reasons_raw] if isinstance(reject_reasons_raw, list) else []
        if reject_reasons:
            parts.append(f"不符合：{', '.join(reject_reasons)}")
        lines.append("；".join(parts))
    return lines


def _strip_branch_prefix(branch_id: str) -> str:
    text = str(branch_id or "").strip()
    for prefix in ("wheel:", "wheel-branch:", "assigned-stock-"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
    return text


def _format_short_branch_labels(items: list[dict[str, Any]]) -> list[str]:
    cores = [_strip_branch_prefix(str(item.get("wheel_branch_id") or "")) for item in items]
    labels = [core if len(core) <= 12 else f"…{core[-6:]}" for core in cores]
    if len(set(labels)) == len(labels):
        return labels
    counts: dict[str, int] = {}
    for label in labels:
        counts[label] = counts.get(label, 0) + 1
    resolved = list(labels)
    for idx, core in enumerate(cores):
        if counts.get(resolved[idx], 0) <= 1 or len(core) <= 12:
            continue
        resolved[idx] = f"{core[:4]}…{core[-6:]}"
    if len(set(resolved)) == len(resolved):
        return resolved
    # Extreme fallback when long IDs share both prefix and suffix: find minimal differing middle window.
    prev_resolved = list(resolved)
    counts.clear()
    for label in prev_resolved:
        counts[label] = counts.get(label, 0) + 1
    for idx, core in enumerate(cores):
        if counts.get(prev_resolved[idx], 0) <= 1:
            continue
        others = [cores[j] for j in range(len(cores)) if j != idx and prev_resolved[j] == prev_resolved[idx]]
        diff_pos = next(
            (pos for pos in range(len(core)) if any(pos >= len(other) or other[pos] != core[pos] for other in others)),
            0,
        )
        start = max(0, diff_pos - 2)
        snippet = core[start:start + 8]
        resolved[idx] = f"…{snippet}…" if start > 0 and start + 8 < len(core) else f"…{snippet}"
    return resolved


def _pending_attribution_candidate_rows(attribution: dict[str, Any]) -> list[str]:
    raw_summaries = attribution.get("candidate_summaries")
    if not isinstance(raw_summaries, list):
        return []
    summaries = [
        item for item in raw_summaries
        if isinstance(item, dict) and str(item.get("wheel_branch_id") or "").strip()
    ]
    if not summaries:
        return []
    shown = summaries[:MAX_ATTRIBUTION_RECEIPT_CANDIDATES]
    labels = _format_short_branch_labels(shown)
    default_direction = str(attribution.get("direction") or "").strip().lower()
    rows: list[str] = []
    for idx, (item, label) in enumerate(zip(shown, labels), start=1):
        direction = str(item.get("direction") or default_direction or "").strip().lower()
        parts: list[str] = [f"分支 {label}"]
        if direction != "put":
            cost_val = item.get("cost_per_share")
            ccy = _optional_str(item.get("currency"))
            if cost_val is not None and ccy:
                formatted_cost = native_option_amount(cost_val, ccy, quote=True)
                if formatted_cost != "—":
                    parts.append(f"成本 {formatted_cost}/股")
            available_shares = item.get("available_shares")
            if available_shares is not None:
                parts.append(f"空闲 {int(available_shares)} 股")
            scan_hit = item.get("scan_recommendation_matched") is True
            meets_floor = item.get("meets_cost_floor")
            if scan_hit and meets_floor is False:
                parts.append("命中今日推荐 · 低于成本底线")
            elif scan_hit:
                parts.append("命中今日推荐")
            elif meets_floor is True:
                parts.append("符合成本底线")
            elif meets_floor is False:
                parts.append("低于成本底线")
        else:
            available_contracts = item.get("available_contracts")
            if available_contracts is not None:
                parts.append(f"空闲 {int(available_contracts)} 张")
        rows.append(f"{idx}｜" + " · ".join(parts))
    candidate_ids = attribution.get("candidate_ids")
    total = max(len(summaries), len(candidate_ids) if isinstance(candidate_ids, list) else 0)
    if total > len(shown):
        rows.append(f"余量｜另有 {total - len(shown)} 个候选，请在 OM Bot 查看全部并确认")
    return rows


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
