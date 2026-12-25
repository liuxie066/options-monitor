from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Sequence
from uuid import uuid4

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.strategy_membership import trade_attribution_conflict_execution_keys as _conflict_execution_keys
from domain.domain.wheel_call_allocation import parse_wheel_call_allocations
from src.application.agent_tool_config import DEFAULT_CONFIGS, load_runtime_config, repo_base
from src.application.runtime_config_freshness import RUNTIME_MARKETS, ensure_runtime_config_freshness
from src.application.agent_tool_contracts import AgentToolError
from src.application.futu_portfolio_context import infer_futu_portfolio_settings, resolve_futu_account_ids
from src.application.ledger.api import (
    apply_trade_attribution as apply_trade_attribution,
    build_trade_attribution_view as build_trade_attribution_view,
    ledger_resource_identity, open_trade_reconciliation_evidence_repo,
    open_wheel_activation_repository,
    resolve_ledger_store, resolve_position_data_config_path,
    ledger_store_write_guard,
    preview_trade_attribution_migration, apply_trade_attribution_migration,
    read_trade_attribution_snapshot, open_trade_attribution_snapshot_reader, trade_attribution_facts_from_events,
    ATTRIBUTION_POLICY_VERSION,
    record_trade_attribution_conflicts, ordinary_attribution_window, ordinary_attribution_observation_complete,
    with_sqlite_repo_writer_lock,
)
from src.infrastructure.signed_cursor import (
    SignedCursorError,
    decode_cursor as decode_evidence_cursor,
    encode_cursor as encode_evidence_cursor,
)
from src.application.futu_quote_routing import runtime_config_market
from src.application.write_contract import write_control
from domain.domain.symbol_identity import resolve_symbol_identity, symbol_market
from src.application.wheel.candidate_snapshot import load_wheel_scan_recommendation_evidence
from src.application.wheel.read_model import build_wheel_read_model_from_rows
from src.application.portfolio_context_service import (
    portfolio_position_snapshot_errors, cash_snapshot_is_usable, evaluate_account_cash_snapshot,
)
from src.application.trades.listener_status import observation_status


def _attribution_observation_status(observation: Mapping[str, Any], *, account: str, market: str,
                                    config: Mapping[str, Any], ordinary_requested: bool) -> dict[str, Any]:
    """Project existing evidence qualification, never grant attribution eligibility."""
    now = datetime.now(timezone.utc)
    error = observation.get("error")
    if error:
        reason = error if error in {"cancelled", "provider_timeout", "provider_worker_exited"} else "provider_unavailable"
        return observation_status("cancelled" if reason == "cancelled" else "unavailable",
                                  reason, now=now, ordinary_requested=ordinary_requested)
    portfolio = observation.get("portfolio")
    portfolio = portfolio if isinstance(portfolio, Mapping) else {}
    reasons = []
    if any(portfolio_position_snapshot_errors(portfolio, account=account, market=market,
            asset_type=asset, now_utc=now, max_age_seconds=60) for asset in ("stock", "option")):
        reasons.append("position_snapshot_unavailable")
    try:
        cash = evaluate_account_cash_snapshot(portfolio, config=config, account=account, evaluated_at=now)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        cash = {}
    if not cash_snapshot_is_usable({"cash_snapshot": cash}):
        reasons.append("cash_snapshot_unavailable")
    portfolio_ok = not reasons
    if ordinary_requested:
        ids = resolve_futu_account_ids(config, account=account)
        scope = {"broker_id": "futu", "external_account_id": next(iter(ids)) if len(ids) == 1 else None,
                 "environment": str(infer_futu_portfolio_settings(config, account=account).get("trd_env") or "").upper(),
                 "account": account}
        complete = len(ids) == 1 and ordinary_attribution_observation_complete(
            observation, scope=scope, now_ms=int(now.timestamp() * 1000))
        if not complete:
            reasons.append("ordinary_evidence_unavailable")
    return observation_status("ok" if not reasons else "partial" if portfolio_ok else "unavailable",
                              *reasons, now=now, ordinary_requested=ordinary_requested)


def _attribution_candidate_summaries(fact: Mapping[str, Any]) -> list[dict[str, Any]]:
    if fact.get("status") not in {"pending", "conflict"}:
        return []
    raw_candidates = fact.get("candidates")
    if not isinstance(raw_candidates, Sequence):
        return []
    direction = str(fact.get("direction") or (fact.get("contract_key") or {}).get("option_type") or "").strip().lower()
    try:
        multiplier = int(fact["multiplier"]) if fact.get("multiplier") else None
        if multiplier is not None and multiplier <= 0:
            multiplier = None
    except (TypeError, ValueError):
        multiplier = None
    summaries: list[dict[str, Any]] = []
    for candidate in raw_candidates:
        if not isinstance(candidate, Mapping) or candidate.get("strategy") != "wheel":
            continue
        branch_id = str(candidate.get("wheel_branch_id") or "").strip()
        if not branch_id:
            continue
        raw_available = candidate.get("available_shares")
        available_shares = int(raw_available) if direction == "call" and raw_available is not None else None
        available_contracts = (
            int(raw_available) // multiplier
            if direction == "put" and raw_available is not None and multiplier
            else None
        )
        summaries.append({
            "wheel_branch_id": branch_id,
            "stock_lot_id": candidate.get("stock_lot_id"),
            "strategy": "wheel",
            "direction": direction or None,
            "currency": candidate.get("currency") or fact.get("currency"),
            "cost_per_share": candidate.get("cost_per_share") if direction == "call" else None,
            "available_shares": available_shares,
            "available_contracts": available_contracts,
            "meets_cost_floor": candidate.get("meets_cost_floor") if direction == "call" else None,
            "scan_recommendation_matched": bool(candidate.get("scan_recommendation_matched")),
        })
    return summaries


def attribution_result_payload(fact: Mapping[str, Any]) -> dict[str, Any]:
    payload = {key: fact.get(key) for key in ("schema_version", "execution_key", "open_event_id", "lot_id", "account",
        "status", "strategy", "wheel_branch_id", "strategy_group_id", "origin", "reason_codes", "candidate_ids",
        "input_hash", "policy_version", "evaluated_at_ms", "ledger_event_ids", "coverage", "direction",
        "rules_enabled", "evidence_complete", "selected_candidate_id")}
    if fact.get("wheel_call_allocations"):
        payload["wheel_call_allocations"] = fact["wheel_call_allocations"]
    if fact.get("narrowing_basis"):
        payload["narrowing_basis"] = fact["narrowing_basis"]
    summaries = _attribution_candidate_summaries(fact)
    if summaries:
        payload["candidate_summaries"] = summaries
    return payload


def attribution_focus_open_event_id(rows: Mapping[str, Any], *, account: str, execution_key: str) -> str | None:
    """Resolve only a unique execution; retain all ledger facts for competition."""
    if not execution_key:
        return None
    matches = [row["open_event_id"] for row in trade_attribution_facts_from_events(rows["trade_events"], account=account)
               if row["execution_key"] == execution_key]
    return matches[0] if len(matches) == 1 else None


def read_trade_attribution_context(repo: Any, *, config: Mapping[str, Any], account: str,
                                   runtime_root: Path, execution_key: str = "",
                                   snapshot: Mapping[str, Any] | None = None) -> dict[str, Any]:
    from src.application.wheel.capacity import observe_trade_attribution_capacity
    observation = observe_trade_attribution_capacity(config=dict(config), account=account, runtime_root=runtime_root)
    market = runtime_config_market(config).lower()
    return {"config": config, "market": market, "capacity_observation": observation}


def apply_referenced_trade_attribution(repo: Any, *, account: str, config: Mapping[str, Any],
    runtime_root: Path, expected_input_hash: str, request_id: str, actor: str, apply_changes: bool,
    option_lot_id: str | None = None, wheel_branch_id: str | None = None, stock_lot_id: str | None = None,
    direction: str | None = None, linkage_candidate_id: str | None = None,
    expected_batch_generation_hash: str | None = None, inference_id: str | None = None,
) -> dict[str, Any]:
    """Adapt existing lot references; admission and writing have one owner.

    expected_input_hash comes from trade_attribution_read(prepare_confirmation=True).
    Historical linkage/proposal hashes cannot authorize a new attribution decision.
    """
    if inference_id:
        raise ValueError("combo_yield attribution write has been retired")
    context: dict[str, Any] = {"config": config, "market": runtime_config_market(config).lower(),
        "capacity_observation": {}}
    rows = read_trade_attribution_snapshot(repo, account=account, market=context["market"])
    if stock_lot_id:
        model = build_wheel_read_model_from_rows(rows, account=account, market=context["market"],
            as_of_ms=int(time.time() * 1000))
        branches = [row for row in model["wheel_branches"] if row.get("stock_lot_id") == stock_lot_id]
        if len(branches) != 1:
            raise ValueError("Wheel stock lot has no unique branch")
        wheel_branch_id = branches[0]["wheel_branch_id"]
    candidate_id = "wheel:" + str(wheel_branch_id or "")
    reference = {"kind": "wheel", "direction": direction, "linkage_candidate_id": linkage_candidate_id,
        "batch_generation_hash": expected_batch_generation_hash}
    facts = [row for row in trade_attribution_facts_from_events(rows["trade_events"], account=account)
             if row["lot_id"] == option_lot_id]
    if len(facts) != 1 or not facts[0]["execution_key"]:
        raise ValueError("attribution source execution identity is unavailable")
    if not any((row.get("raw_payload") or {}).get("attribution_request_id") == request_id for row in rows["trade_events"]):
        context = read_trade_attribution_context(repo, config=config, account=account, runtime_root=runtime_root)
    wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
        runtime_root=runtime_root, account=account, market=context["market"], facts=facts,
    )
    result = apply_trade_attribution(repo, account=account, execution_key=facts[0]["execution_key"],
        candidate_id=candidate_id, expected_input_hash=expected_input_hash, request_id=request_id,
        actor=actor, apply_changes=apply_changes, manual=True, reference=reference,
        wheel_scan_evidence=wheel_scan_evidence, **context)
    return {**result, "attribution_status": result["status"], "dry_run": not apply_changes,
        "request_id": request_id, "option_record_id": option_lot_id,
        "event_id": result["proof_event_ids"][0],
        "status": ("planned" if not apply_changes else "confirmed" if result["write_applied"] else "idempotent")}


_InitialAttributionObservation = tuple[
    Callable[..., dict[str, Any] | None], dict[str, Any], list[dict[str, Any]]
]


def reconcile_trade_attribution_account(
    repo: Any, *, config: Mapping[str, Any], account: str, market: str, runtime_root: Path,
    inbox_path: Path, combo_mode: str = "off", cursor: str = "", stop_event: Any = None,
    _initial_observation: _InitialAttributionObservation | None = None,
) -> dict[str, Any]:
    if _initial_observation is not None:
        reader, rows, facts = _initial_observation
        return _reconcile_trade_attribution_batch(repo, config=config, account=account, market=market,
            runtime_root=runtime_root, inbox_path=inbox_path, cursor=cursor,
            stop_event=stop_event, read_if_changed=reader, initial_rows=rows, initial_facts=facts)
    with open_trade_attribution_snapshot_reader(repo, account=account, market=market) as read_if_changed:
        return _reconcile_trade_attribution_batch(repo, config=config, account=account, market=market,
            runtime_root=runtime_root, inbox_path=inbox_path, cursor=cursor,
            stop_event=stop_event, read_if_changed=read_if_changed)


def _reconcile_trade_attribution_batch(
    repo: Any, *, config: Mapping[str, Any], account: str, market: str, runtime_root: Path,
    inbox_path: Path, cursor: str, stop_event: Any, read_if_changed: Any,
    initial_rows: dict[str, Any] | None = None,
    initial_facts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    from src.application.wheel.capacity import observe_trade_attribution_capacity
    from src.application.trades.inbox import cache_trade_attribution_result

    rows = read_if_changed()
    if rows is not None:
        facts = trade_attribution_facts_from_events(rows["trade_events"], account=account)
    elif initial_rows is not None and initial_facts is not None:
        rows, facts = initial_rows, initial_facts
    else:
        raise RuntimeError("initial trade attribution snapshot is unavailable")
    selected = sorted((row for row in facts if row["execution_key"] and row["execution_key"] > cursor
        and str(symbol_market(row["contract_key"]["underlying_symbol"]) or "").lower() == market),
        key=lambda row: row["execution_key"])[:100]
    if stop_event is not None and stop_event.is_set():
        return {"status": "cancelled", "checked": 0, "next_cursor": cursor,
                "observation": observation_status("cancelled", "cancelled")}
    if not selected:
        return {"status": "idle", "checked": 0, "next_cursor": "",
                "observation": observation_status("not_required")}
    result = {"checked": 0, "linked": 0, "ordinary": 0, "conflicts": 0, "cache_updates": 0, "errors": [],
              "next_cursor": cursor, "observation": observation_status("cancelled", "cancelled")}
    if stop_event is not None and stop_event.is_set():
        return result
    now_ms = int(time.time() * 1000)
    history_starts = [ordinary_attribution_window(fact)[0] for fact in selected
        if fact["position_side"] == "short" and fact["status"] == "pending" and fact["origin"] != "manual"
        and fact["contracts_open"] > 0 and not fact["reason_codes"] and ordinary_attribution_window(fact)[1] <= now_ms]
    observation = observe_trade_attribution_capacity(config=dict(config), account=account, runtime_root=runtime_root,
        stop_event=stop_event, **({"ordinary_history_start_ms": min(history_starts)} if history_starts else {}))
    if stop_event is not None and stop_event.is_set():
        return result
    result["observation"] = _attribution_observation_status(
        observation, account=account, market=market, config=config, ordinary_requested=bool(history_starts))
    def _open_short_call_keys_from_events(events: Sequence[Mapping[str, Any]]) -> set[tuple[str, int]]:
        keys: set[tuple[str, int]] = set()
        for event in events:
            if event.get("event_type") != "open":
                continue
            contract = event.get("contract_key") or {}
            raw = event.get("raw_payload") or {}
            side = str(event.get("position_side") or ("short" if raw.get("side") == "sell" else "")).lower()
            if (
                contract.get("account") == account
                and side == "short"
                and str(contract.get("option_type") or "").strip().lower() == "call"
                and str(symbol_market(contract.get("underlying_symbol")) or "").lower() == market
            ):
                keys.add((str(contract.get("underlying_symbol") or "").upper(), int(event.get("event_time_ms") or 0)))
        return keys

    wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
        runtime_root=runtime_root, account=account, market=market, facts=selected,
    )
    loaded_call_keys = _open_short_call_keys_from_events(rows["trade_events"])
    view = None
    force_refresh = False
    account_facts: list[dict[str, Any]] | None = facts
    for selected_fact in selected:
        if stop_event is not None and stop_event.is_set():
            break
        # Every committed change (including in-place fees) invalidates the
        # observation. After attempted effects, force a fresh snapshot as well.
        fresh = read_if_changed(force=force_refresh)
        if stop_event is not None and stop_event.is_set():
            break
        if fresh is not None and (fresh != rows or force_refresh):
            rows = fresh
            force_refresh = False
            view = None
            account_facts = None
        if stop_event is not None and stop_event.is_set():
            break
        if view is None:
            if account_facts is None:
                current_call_keys = _open_short_call_keys_from_events(rows["trade_events"])
                if not current_call_keys <= loaded_call_keys:
                    refreshed_facts = trade_attribution_facts_from_events(rows["trade_events"], account=account)
                    wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
                        runtime_root=runtime_root, account=account, market=market, facts=refreshed_facts,
                    )
                    loaded_call_keys = current_call_keys
            view = build_trade_attribution_view(rows, config=config, account=account, market=market,
                now_ms=int(time.time() * 1000),
                capacity_observation=observation, wheel_scan_evidence=wheel_scan_evidence,
                _account_facts=account_facts, _reuse_ordinary_events=True)
        current = next((row for row in view["rows"] if row["execution_key"] == selected_fact["execution_key"]), None)
        if current is None:
            continue
        current = deepcopy(current)
        if stop_event is not None and stop_event.is_set():
            break
        action_attempted = False
        try:
            if current["selected_candidate_id"]:
                action_attempted = True
                request_id = "trade-attribution:" + canonical_sha256({"policy": ATTRIBUTION_POLICY_VERSION,
                    "execution": current["execution_key"], "candidate": current["selected_candidate_id"]})
                applied = apply_trade_attribution(repo, account=account, market=market, config=config,
                    execution_key=current["execution_key"], candidate_id=current["selected_candidate_id"],
                    expected_input_hash=current["input_hash"], request_id=request_id, actor="trade_intake:attribution_rule",
                    capacity_observation=observation, wheel_scan_evidence=wheel_scan_evidence, stop_event=stop_event)
                committed = read_trade_attribution_snapshot(repo, account=account, market=market)
                after_view = build_trade_attribution_view(committed, config=config, account=account, market=market,
                    now_ms=int(time.time() * 1000), capacity_observation=observation,
                    wheel_scan_evidence=wheel_scan_evidence, _reuse_ordinary_events=True)
                current = next(row for row in after_view["rows"] if row["execution_key"] == current["execution_key"])
                result["ordinary" if current["status"] == "ordinary" else "linked"] += int(applied["write_applied"])
            elif (current["status"] == "conflict" and current["rules_enabled"]
                    and "unresolved_attribution_conflict" not in current["reason_codes"]):
                action_attempted = True
                events = record_trade_attribution_conflicts(
                    repo, account=account, market=market, config=config,
                    execution_key=current["execution_key"], expected_input_hash=current["input_hash"],
                    capacity_observation=observation, wheel_scan_evidence=wheel_scan_evidence,
                    stop_event=stop_event,
                )
                current["ledger_event_ids"] = sorted(set(current["ledger_event_ids"]) | set(events))
                result["conflicts"] += 1
            result["cache_updates"] += cache_trade_attribution_result(inbox_path,
                execution_key=current["execution_key"], result=attribution_result_payload(current))
        except Exception as exc:
            result["errors"].append({"execution_key": current["execution_key"], "error": type(exc).__name__})
        finally:
            # Writers recheck snapshot/time/hash in their own transaction. Even a
            # failed attempt may have changed facts; never reuse its old view.
            if action_attempted:
                view = None
                force_refresh = True
        result["checked"] += 1
        result["next_cursor"] = current["execution_key"]
    if len(selected) < 100 and result["checked"] == len(selected):
        result["next_cursor"] = ""
    return result


def bind_attribution_market_config(
    *, config: Mapping[str, Any], repo: Any, account: str, market: str, runtime_root: Path,
) -> dict[str, Any]:
    """Bind the fill's market to fresh config for the same account and ledger."""
    value = str(market or "").strip().lower()
    source_market = runtime_config_market(config).lower()
    logical_account = str(account or "").strip().lower()
    if logical_account not in (config.get("accounts") or []):
        raise ValueError(f"source runtime config does not configure account {logical_account}")
    if value == source_market:
        return dict(config)
    if value not in RUNTIME_MARKETS:
        raise ValueError(f"attribution market {value or '<empty>'} has no recoverable runtime config")
    path, bound = load_runtime_config(config_path=Path(runtime_root) / DEFAULT_CONFIGS[value],
        expected_market=value)
    ensure_runtime_config_freshness(bound, repo_root=repo_base(), market=value, runtime_config_path=path)
    if logical_account not in (bound.get("accounts") or []):
        raise ValueError(f"{value} runtime config does not configure account {logical_account}")
    source_physical = resolve_futu_account_ids(config, account=logical_account)
    source_environment = str(infer_futu_portfolio_settings(config, account=logical_account).get("trd_env") or "").upper()
    bound_physical = resolve_futu_account_ids(bound, account=logical_account)
    bound_environment = str(infer_futu_portfolio_settings(bound, account=logical_account).get("trd_env") or "").upper()
    if len(source_physical) != 1:
        raise ValueError(f"source physical account for {logical_account} is not exactly one")
    if bound_physical != source_physical or not bound_environment or bound_environment != source_environment:
        raise ValueError(f"{value} runtime config physical account or environment differs from the source")
    data_config = resolve_position_data_config_path(base=repo_base(), cfg=bound, config_path=path)
    store = resolve_ledger_store(data_config, config_path=path)
    try:
        bound_identity = ledger_resource_identity(open_trade_reconciliation_evidence_repo(store.sqlite_path))
    except OSError as exc:
        raise ValueError(f"{value} runtime config ledger is unavailable: {type(exc).__name__}") from exc
    if bound_identity["identity_sha256"] != ledger_resource_identity(repo)["identity_sha256"]:
        raise ValueError(f"{value} runtime config ledger differs from the source ledger")
    return bound


def _attribution_recoverable_markets(facts: Sequence[Mapping[str, Any]]) -> set[str]:
    """Only supported markets with an open canonical execution have recovery work."""
    markets: set[str] = set()
    for fact in facts:
        if not fact["execution_key"] or fact["contracts_open"] <= 0:
            continue
        fact_market = str(symbol_market(fact["contract_key"]["underlying_symbol"]) or "").strip().lower()
        if fact_market in RUNTIME_MARKETS:
            markets.add(fact_market)
    return markets


def reconcile_trade_attribution_source(
    repo: Any, *, config: Mapping[str, Any], accounts: Iterable[str], runtime_root: Path,
    inbox_path: Path, combo_mode: str = "off", cursors: MutableMapping[str, str] | None = None, stop_event: Any = None,
) -> dict[str, Any]:
    """Reuse account reconciliation per market; failures retain only that market's cursor."""
    if cursors is None:
        cursors = {}
    source_market = runtime_config_market(config).lower()
    recovery: dict[str, dict[str, Any]] = {}
    for account in sorted({str(item or "").strip().lower() for item in accounts} - {""}):
        if stop_event is not None and stop_event.is_set():
            recovery[account] = {source_market: {"observation": observation_status("cancelled", "cancelled")}}
            continue
        entry = recovery.setdefault(account, {})
        with ExitStack() as scope:
            try:
                if account not in (config.get("accounts") or []):
                    raise ValueError(f"source runtime config does not configure account {account}")
                reader = scope.enter_context(
                    open_trade_attribution_snapshot_reader(repo, account=account, market=source_market)
                )
                rows = reader()
                if rows is None:
                    raise RuntimeError("initial trade attribution snapshot is unavailable")
                facts = trade_attribution_facts_from_events(rows["trade_events"], account=account)
                discovered = _attribution_recoverable_markets(facts)
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"
                continue
            # An absent market has no recoverable work in the observed facts.
            for market in set(RUNTIME_MARKETS) - discovered - {source_market}:
                entry[market] = {"observation": observation_status("not_required")}
            for market in [source_market, *sorted(discovered - {source_market})]:
                if stop_event is not None and stop_event.is_set():
                    entry[market] = {"observation": observation_status("cancelled", "cancelled")}
                    continue
                key = f"{account}:{market}"
                initial = None
                if market == source_market:
                    bound = dict(config)
                    initial = (reader, rows, facts)
                else:
                    try:
                        bound = bind_attribution_market_config(config=config, repo=repo, account=account,
                            market=market, runtime_root=runtime_root)
                    except Exception as exc:
                        entry[market] = {"error": f"{type(exc).__name__}: {exc}"}
                        continue
                try:
                    result = reconcile_trade_attribution_account(
                        repo, config=bound, account=account, market=market, runtime_root=runtime_root,
                        inbox_path=inbox_path,
                        cursor=str(cursors.get(key) or ""), stop_event=stop_event, _initial_observation=initial)
                except Exception as exc:
                    entry[market] = {"error": f"{type(exc).__name__}: {exc}"}
                    continue
                cursors[key] = result["next_cursor"]
                entry[market] = result
    return recovery


ATTRIBUTION_BATCH_MAX_BYTES = 16_384


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 字段重复")
    return result


def validate_attribution_batch(batch: object) -> None:
    """Validate the same untrusted shape from command text, CLI, and Bot Control requests."""
    def identity(value: object) -> bool:
        return isinstance(value, str) and bool(value) and value.strip() == value

    if not isinstance(batch, dict) or set(batch) != {"conflict_event_ids", "members"}:
        raise ValueError("只允许 conflict_event_ids 和 members")
    if len(json.dumps(batch, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > ATTRIBUTION_BATCH_MAX_BYTES:
        raise ValueError("批量 JSON 超过 16 KiB，请缩小请求；不会截断或分次提交")
    conflicts, members = batch["conflict_event_ids"], batch["members"]
    if (not isinstance(conflicts, list) or not conflicts or not all(map(identity, conflicts))
            or len(set(conflicts)) != len(conflicts) or not isinstance(members, list) or not members):
        raise ValueError("冲突与成员必须非空，冲突 ID 不得重复")
    executions = set()
    for member in members:
        if (not isinstance(member, dict) or set(member) - {"execution_key", "action", "target_id", "wheel_call_allocations"}
                or not identity(member.get("execution_key")) or member["execution_key"] in executions):
            raise ValueError("成员身份无效或重复")
        executions.add(member["execution_key"])
        action = member.get("action")
        targets = set(member) & {"target_id", "wheel_call_allocations"}
        if action == "ordinary" and not targets:
            continue
        if action != "wheel" or len(targets) != 1:
            raise ValueError("ordinary 不带目标；wheel 必须提供唯一目标")
        if "target_id" in targets:
            if not identity(member["target_id"]) or "," in member["target_id"]:
                raise ValueError("target_id 必须是单个非空身份")
        else:
            parse_wheel_call_allocations(member["wheel_call_allocations"])


def parse_attribution_batch_json(raw_text: str) -> dict[str, Any]:
    """Parse and validate a bounded UTF-8 JSON batch payload with unique keys."""
    if not isinstance(raw_text, str):
        raise ValueError("批量 JSON 必须是字符串")
    if len(raw_text.encode("utf-8")) > ATTRIBUTION_BATCH_MAX_BYTES:
        raise ValueError("批量 JSON 超过 16 KiB，请缩小请求；不会截断或分次提交")
    batch = json.loads(raw_text, object_pairs_hook=_unique_json_object)
    validate_attribution_batch(batch)
    return batch


def _read_bounded_stream_bytes(stream: Any, *, max_bytes: int) -> bytes:
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        return bytes(buf.read(max_bytes + 1))
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        piece = stream.read(min(4096, max_bytes - total + 1))
        if not piece:
            break
        encoded = piece.encode("utf-8") if isinstance(piece, str) else bytes(piece)
        chunks.append(encoded)
        total += len(encoded)
    return b"".join(chunks)


def load_attribution_batch_payload(
    *,
    batch_json: str | None = None,
    batch_file: str | None = None,
    stdin: Any = None,
) -> dict[str, Any]:
    """Load, bound-check, parse, and validate a batch attribution payload from JSON text, file, or stdin."""
    if (batch_json is None) == (batch_file is None):
        raise ValueError("必须且只能提供 --batch-json 或 --batch-file 之一")
    if batch_json is not None:
        return parse_attribution_batch_json(batch_json)
    assert batch_file is not None
    if batch_file == "-":
        raw_bytes = _read_bounded_stream_bytes(
            sys.stdin if stdin is None else stdin,
            max_bytes=ATTRIBUTION_BATCH_MAX_BYTES,
        )
    else:
        path = Path(batch_file).expanduser()
        with open(path, "rb") as handle:
            raw_bytes = handle.read(ATTRIBUTION_BATCH_MAX_BYTES + 1)
    if len(raw_bytes) > ATTRIBUTION_BATCH_MAX_BYTES:
        raise ValueError("批量 JSON 超过 16 KiB，请缩小请求；不会截断或分次提交")
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("批量文件不是有效 UTF-8 编码") from exc
    return parse_attribution_batch_json(raw_text)


def build_attribution_member_decision(member: Mapping[str, Any], *, contracts: int) -> dict[str, Any]:
    """Normalize one manual attribution member choice into the ledger decision contract."""
    action = member.get("action")
    target = str(member.get("target_id") or "")
    allocations = member.get("wheel_call_allocations")
    branches: list[str] = []
    if allocations is not None:
        parsed = parse_wheel_call_allocations(allocations)
        if sum(count for _stock, _branch, count in parsed) != contracts:
            raise ValueError("分配张数与原成交不一致")
        branches = [branch for _stock, branch, count in parsed for _ in range(count)]
    elif action == "wheel" and "," in target:
        branches = [value.removeprefix("wheel:") for value in target.split(",")]
        if any(not value or value.strip() != value for value in branches):
            raise ValueError("多分支 ID 无效")
    if action == "ordinary":
        if target or allocations is not None:
            raise ValueError("普通单腿不接受目标")
        candidate = "ordinary"
    elif action == "wheel" and (target or branches):
        candidate = ("wheel-multi:" + canonical_sha256(sorted(branches))[:24] if branches else
                     target if target.startswith("wheel:") else "wheel:" + target)
    elif action == "combo":
        raise ValueError("combo 归属写入已退役，仅支持 ordinary 或 wheel")
    else:
        raise ValueError("请提供有效归属及目标 ID")
    return {"execution_key": member["execution_key"], "candidate_id": candidate, "wheel_branch_ids": branches,
            **({"wheel_call_allocations": allocations} if allocations is not None else {})}


def build_batch_attribution_member_decisions(
    members: Sequence[Mapping[str, Any]],
    *,
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Resolve every member uniquely against view rows and construct normalized decisions."""
    rows_by_key: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        key = row.get("execution_key")
        if key:
            rows_by_key.setdefault(str(key), []).append(row)
    decisions: list[dict[str, Any]] = []
    for member in members:
        key = member["execution_key"]
        matches = rows_by_key.get(key) or []
        if len(matches) != 1:
            raise ValueError("成交身份无法唯一定位" if len(matches) > 1 else f"成交身份不存在：{key}")
        decisions.append(build_attribution_member_decision(member, contracts=matches[0]["contracts"]))
    return decisions


def verify_attribution_member_account_scope(
    facts: Sequence[Mapping[str, Any]],
    *,
    mapping: Mapping[str, Any],
) -> None:
    """Ensure every target fill belongs to the configured physical account and environment."""
    for fact in facts:
        ref = fact["broker_account_ref"]
        if (ref["broker_id"] != "futu" or mapping["physical_account_ids"] != [ref["external_account_id"]]
                or mapping["environment"] != ref["environment"]):
            raise AgentToolError(code="PERMISSION_DENIED", message="成交账户身份与当前配置不符。")


def canonical_attribution_request_content(
    *,
    account: str,
    market: str,
    actor: str,
    manual: bool,
    member_decisions: Sequence[Mapping[str, Any]],
    conflict_event_ids: Sequence[str],
    expected_input_hash: str,
) -> dict[str, Any]:
    """Build the canonical attribution request content matching the ledger writer."""
    normalized = [
        {
            "execution_key": item["execution_key"],
            "candidate_id": item["candidate_id"],
            "wheel_branch_ids": sorted(item.get("wheel_branch_ids") or []),
            **(
                {
                    "wheel_call_allocations": [
                        {"stock_lot_id": stock, "wheel_branch_id": branch, "contracts": count}
                        for stock, branch, count in parse_wheel_call_allocations(item["wheel_call_allocations"])
                    ]
                }
                if "wheel_call_allocations" in item
                else {}
            ),
        }
        for item in member_decisions
    ]
    return {
        "account": account,
        "market": market,
        "actor": actor,
        "manual": manual,
        "members": sorted(normalized, key=lambda item: item["execution_key"]),
        "conflict_event_ids": sorted(conflict_event_ids),
        "input_hash": expected_input_hash,
    }


def prepare_trade_attribution_context(
    repo: Any,
    *,
    config: Mapping[str, Any],
    runtime_root: Path,
    account: str,
    observe_capacity: Callable[..., dict[str, Any]] | None = None,
    skip_capacity_observation: bool = False,
) -> dict[str, Any]:
    """Prepare attribution observation and view outside the ledger writer lock."""
    if skip_capacity_observation:
        observation: dict[str, Any] = {}
    else:
        if observe_capacity is None:
            from src.application.wheel.capacity import observe_trade_attribution_capacity
            observe_capacity = observe_trade_attribution_capacity
        observation = observe_capacity(config=dict(config), account=account, runtime_root=runtime_root)
    market = runtime_config_market(config).lower()
    snapshot = read_trade_attribution_snapshot(repo, account=account, market=market)
    account_facts = trade_attribution_facts_from_events(snapshot["trade_events"], account=account)
    wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
        runtime_root=runtime_root, account=account, market=market, facts=account_facts,
    )
    view = build_trade_attribution_view(
        snapshot, config=config, account=account, market=market, now_ms=int(time.time() * 1000),
        capacity_observation=observation, wheel_scan_evidence=wheel_scan_evidence,
        revalidate_expired=True, _account_facts=account_facts,
    )
    return {
        "config": config,
        "market": market,
        "capacity_observation": observation,
        "wheel_scan_evidence": wheel_scan_evidence,
        "snapshot": snapshot,
        "view": view,
    }


def execute_manual_trade_attribution(
    repo: Any,
    *,
    account: str,
    market: str,
    config: Mapping[str, Any],
    execution_key: str,
    candidate_id: str,
    expected_input_hash: str,
    request_id: str,
    actor: str,
    wheel_branch_ids: Sequence[str] = (),
    conflict_event_ids: Sequence[str] = (),
    member_decisions: Sequence[Mapping[str, Any]] = (),
    capacity_observation: Mapping[str, Any] | None = None,
    wheel_scan_evidence: Mapping[str, Any] | None = None,
    apply_changes: bool = False,
    expected_ledger_identity: Mapping[str, Any] | None = None,
    before_commit: Callable[[], None] | None = None,
    hold_writer_lock: bool = True,
) -> dict[str, Any]:
    """Shared preview/commit execution primitive for manual attribution across Bot and CLI."""
    active = open_wheel_activation_repository(repo.db_path)
    call_kwargs: dict[str, Any] = {
        "account": account,
        "market": market,
        "config": config,
        "execution_key": execution_key,
        "candidate_id": candidate_id,
        "expected_input_hash": expected_input_hash,
        "request_id": request_id,
        "actor": actor,
        "manual": True,
        "apply_changes": apply_changes,
        "wheel_branch_ids": tuple(wheel_branch_ids),
        "conflict_event_ids": tuple(conflict_event_ids),
        "member_decisions": tuple(member_decisions),
        "capacity_observation": capacity_observation,
        "wheel_scan_evidence": wheel_scan_evidence,
        "before_commit": before_commit,
    }
    if not apply_changes or not hold_writer_lock:
        return apply_trade_attribution(active, **call_kwargs)
    with with_sqlite_repo_writer_lock(active):
        if expected_ledger_identity is not None and ledger_resource_identity(active) != expected_ledger_identity:
            raise AgentToolError(code="PERMISSION_DENIED", message="账本文件已变化，请重新预览。")
        return apply_trade_attribution(active, **call_kwargs)


def plan_manual_trade_attribution(
    repo: Any,
    *,
    account: str,
    config: Mapping[str, Any],
    runtime_root: Path,
    mapping: Mapping[str, Any],
    members: Sequence[Mapping[str, Any]],
    request_id: str,
    actor: str,
    batch: bool = False,
    conflict_event_ids: Sequence[str] | None = None,
    expected_input_hash: str | None = None,
    observe_capacity: Callable[..., dict[str, Any]] | None = None,
    skip_capacity_observation: bool = False,
) -> dict[str, Any]:
    """Shared manual attribution dry-run planner used by both Bot Control and CLI."""
    if batch:
        validate_attribution_batch({"conflict_event_ids": list(conflict_event_ids or []), "members": list(members)})
    prepared = prepare_trade_attribution_context(
        repo, config=config, runtime_root=runtime_root, account=account,
        observe_capacity=observe_capacity, skip_capacity_observation=skip_capacity_observation,
    )
    view = prepared["view"]
    try:
        decisions = build_batch_attribution_member_decisions(members, rows=view["rows"])
    except (ValueError, KeyError, TypeError) as exc:
        raise AgentToolError(code="INPUT_ERROR", message=f"成交身份或分配无效：{exc}") from exc
    primary = decisions[0]
    matches = [row for row in view["rows"] if row["execution_key"] == primary["execution_key"]]
    if len(matches) != 1:
        raise AgentToolError(code="INPUT_ERROR", message="成交身份无法唯一定位。")
    primary_fact = matches[0]
    conflicts = (
        list(conflict_event_ids or [])
        if batch
        else [
            key
            for key, value in view["conflict_statuses"].items()
            if not value.get("resolved") and primary_fact["execution_key"] in value.get("execution_keys", [])
        ]
    )
    target_input_hash = str(expected_input_hash or "").strip() or primary_fact["input_hash"]
    apply_args: dict[str, Any] = {
        "account": account,
        "execution_key": primary_fact["execution_key"],
        "candidate_id": primary["candidate_id"],
        "expected_input_hash": target_input_hash,
        "request_id": request_id,
        "actor": actor,
        "manual": True,
        "wheel_branch_ids": tuple(primary["wheel_branch_ids"]),
        "conflict_event_ids": tuple(conflicts),
        "member_decisions": tuple(decisions) if batch else (),
    }
    planned = execute_manual_trade_attribution(
        repo,
        account=account,
        market=prepared["market"],
        config=config,
        execution_key=apply_args["execution_key"],
        candidate_id=apply_args["candidate_id"],
        expected_input_hash=apply_args["expected_input_hash"],
        request_id=apply_args["request_id"],
        actor=apply_args["actor"],
        wheel_branch_ids=apply_args["wheel_branch_ids"],
        conflict_event_ids=apply_args["conflict_event_ids"],
        member_decisions=apply_args["member_decisions"],
        capacity_observation=prepared["capacity_observation"],
        wheel_scan_evidence=prepared["wheel_scan_evidence"],
        apply_changes=False,
    )
    plans = planned.get("members") or []
    if plans:
        verify_attribution_member_account_scope([plan["fact"] for plan in plans], mapping=mapping)
    remaining = sorted(
        key
        for key, value in view["conflict_statuses"].items()
        if not value.get("resolved") and key not in set(conflicts)
    )
    request_content = canonical_attribution_request_content(
        account=account,
        market=prepared["market"],
        actor=actor,
        manual=True,
        member_decisions=decisions,
        conflict_event_ids=conflicts,
        expected_input_hash=target_input_hash,
    )
    return {
        "apply_args": apply_args,
        "planned": planned,
        "primary_fact": primary_fact,
        "decisions": decisions,
        "conflicts": conflicts,
        "remaining_conflict_event_ids": remaining,
        "market": prepared["market"],
        "view": view,
        "context": {
            "config": config,
            "market": prepared["market"],
            "capacity_observation": prepared["capacity_observation"],
            "wheel_scan_evidence": prepared["wheel_scan_evidence"],
        },
        "request_content": request_content,
    }


def _batch_member_summary_from_plan(plan: Mapping[str, Any]) -> dict[str, Any]:
    fact = plan["fact"]
    patch = plan["patch"]
    summary: dict[str, Any] = {
        "execution_key": fact["execution_key"],
        "lot_id": fact["lot_id"],
        "action": plan["action"],
        "candidate_id": plan["candidate_id"],
        "wheel_branch_id": patch.get("source_wheel_branch_id"),
        "status_before": fact["status"],
    }
    if patch.get("wheel_call_allocations"):
        summary["wheel_call_allocations"] = patch["wheel_call_allocations"]
    return summary


def _batch_member_summary_from_decision(
    decision_members: Sequence[Mapping[str, Any]],
    *,
    decisions: Sequence[Mapping[str, Any]],
    facts_by_key: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_exec = {item["execution_key"]: item for item in decision_members}
    summaries: list[dict[str, Any]] = []
    for item in decisions:
        key = item["execution_key"]
        record = by_exec.get(key) or {}
        after = record.get("after") or {}
        fact = facts_by_key.get(key) or {}
        candidate_id = item["candidate_id"]
        summary: dict[str, Any] = {
            "execution_key": key,
            "lot_id": record.get("lot_id") or fact.get("lot_id"),
            "action": "ordinary" if candidate_id == "ordinary" else "wheel",
            "candidate_id": candidate_id,
            "wheel_branch_id": after.get("source_wheel_branch_id"),
            "status_before": fact.get("status"),
            "proof_event_id": record.get("proof_event_id"),
        }
        if after.get("wheel_call_allocations"):
            summary["wheel_call_allocations"] = after["wheel_call_allocations"]
        summaries.append(summary)
    return summaries


def apply_batch_trade_attribution(
    repo: Any,
    *,
    account: str,
    config: Mapping[str, Any],
    runtime_root: Path,
    mapping: Mapping[str, Any],
    batch: Mapping[str, Any],
    expected_input_hash: str | None,
    request_id: str | None,
    actor: str | None,
    apply_changes: bool = False,
    expected_ledger_identity: Mapping[str, Any] | None = None,
    before_commit: Callable[[], None] | None = None,
    observe_capacity: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Shared batch conflict attribution orchestrator for preview, apply, and idempotent retry."""
    validate_attribution_batch(batch)
    logical_account = str(account or "").strip().lower()
    market = runtime_config_market(config).lower()
    expected_hash = str(expected_input_hash or "").strip()
    raw_request_id = str(request_id or "").strip()
    raw_actor = str(actor or "").strip()
    if apply_changes and not all((expected_hash, raw_request_id, raw_actor)):
        raise ValueError("batch attribution apply requires expected_input_hash, request_id, and actor")
    effective_request_id = raw_request_id or f"dry-run-preview:{uuid4().hex[:12]}"
    effective_actor = raw_actor or "cli:dry-run"

    local_snapshot = read_trade_attribution_snapshot(repo, account=logical_account, market=market)
    has_prior_request = any(
        (row.get("raw_payload") or {}).get("attribution_request_id") == effective_request_id
        for row in local_snapshot["trade_events"]
    )

    if not apply_changes:
        planned_bundle = plan_manual_trade_attribution(
            repo,
            account=logical_account,
            config=config,
            runtime_root=runtime_root,
            mapping=mapping,
            members=batch["members"],
            request_id=effective_request_id,
            actor=effective_actor,
            batch=True,
            conflict_event_ids=batch["conflict_event_ids"],
            expected_input_hash=expected_hash or None,
            observe_capacity=observe_capacity,
            skip_capacity_observation=has_prior_request,
        )
        result = planned_bundle["planned"]
        decisions = planned_bundle["decisions"]
        view = planned_bundle["view"]
        conflicts = planned_bundle["conflicts"]
        remaining = planned_bundle["remaining_conflict_event_ids"]
        target_input_hash = planned_bundle["apply_args"]["expected_input_hash"]
        request_content = planned_bundle["request_content"]
        facts_by_key = {row["execution_key"]: row for row in view["rows"] if row.get("execution_key")}
        matched_facts = [facts_by_key[item["execution_key"]] for item in decisions]
        verify_attribution_member_account_scope(matched_facts, mapping=mapping)
    else:
        prepared = prepare_trade_attribution_context(
            repo,
            config=config,
            runtime_root=runtime_root,
            account=logical_account,
            observe_capacity=observe_capacity,
            skip_capacity_observation=has_prior_request,
        )
        view = prepared["view"]
        try:
            decisions = build_batch_attribution_member_decisions(batch["members"], rows=view["rows"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AgentToolError(code="INPUT_ERROR", message=f"成交身份或分配无效：{exc}") from exc
        facts_by_key = {row["execution_key"]: row for row in view["rows"] if row.get("execution_key")}
        matched_facts = [facts_by_key[item["execution_key"]] for item in decisions]
        verify_attribution_member_account_scope(matched_facts, mapping=mapping)
        primary = decisions[0]
        conflicts = list(batch["conflict_event_ids"])
        target_input_hash = expected_hash
        request_content = canonical_attribution_request_content(
            account=logical_account,
            market=market,
            actor=effective_actor,
            manual=True,
            member_decisions=decisions,
            conflict_event_ids=conflicts,
            expected_input_hash=target_input_hash,
        )
        remaining = sorted(
            cid
            for cid, info in view["conflict_statuses"].items()
            if not info.get("resolved") and cid not in set(conflicts)
        )
        result = execute_manual_trade_attribution(
            repo,
            account=logical_account,
            market=market,
            config=config,
            execution_key=primary["execution_key"],
            candidate_id=primary["candidate_id"],
            expected_input_hash=target_input_hash,
            request_id=effective_request_id,
            actor=effective_actor,
            wheel_branch_ids=tuple(primary["wheel_branch_ids"]),
            conflict_event_ids=tuple(conflicts),
            member_decisions=tuple(decisions),
            capacity_observation=prepared["capacity_observation"],
            wheel_scan_evidence=prepared["wheel_scan_evidence"],
            apply_changes=True,
            expected_ledger_identity=expected_ledger_identity,
            before_commit=before_commit,
            hold_writer_lock=True,
        )

    write_applied = bool(result.get("write_applied"))
    if write_applied:
        status = "applied"
    elif not apply_changes and "members" in result:
        status = "planned"
    else:
        status = "idempotent"

    if status == "planned":
        member_summaries = [_batch_member_summary_from_plan(plan) for plan in result["members"]]
    else:
        decision_members = (result.get("decision") or {}).get("members") or []
        member_summaries = _batch_member_summary_from_decision(
            decision_members, decisions=decisions, facts_by_key=facts_by_key,
        )

    proof_event_ids = sorted(result.get("proof_event_ids") or [])
    resolution_event_ids = sorted(result.get("resolution_event_ids") or [])
    return {
        "account": logical_account,
        "market": market,
        "dry_run": not apply_changes,
        "write_applied": write_applied,
        "status": status,
        "attribution_status": result.get("status"),
        "request_id": effective_request_id,
        "actor": effective_actor,
        "primary_execution_key": decisions[0]["execution_key"],
        "expected_input_hash": target_input_hash,
        "conflict_event_ids": list(conflicts),
        "remaining_conflict_event_ids": remaining,
        "member_count": len(member_summaries),
        "members": member_summaries,
        "proof_event_ids": proof_event_ids,
        "resolution_event_ids": resolution_event_ids,
        "request_content": request_content,
        "before_summary": {
            "account": logical_account,
            "market": market,
            "primary_execution_key": decisions[0]["execution_key"],
            "conflict_event_ids": list(conflicts),
            "member_statuses": {fact["execution_key"]: fact["status"] for fact in matched_facts},
        },
        "after_summary": {
            "status": status,
            "attribution_status": result.get("status"),
            "proof_event_ids": proof_event_ids,
            "resolution_event_ids": resolution_event_ids,
            "remaining_conflict_event_ids": remaining,
        },
    }


def attribution_runtime(
    *,
    config_key: str | None,
    config_path: str | None,
    account: str,
    runtime_root: str | Path | None = None,
    data_config: str | Path | None = None,
):
    if not config_key and not config_path:
        raise AgentToolError(code="NEEDS_CLARIFICATION", message="请先指定交易市场。")
    path, config = load_runtime_config(config_key=config_key, config_path=config_path)
    account = str(account or "").strip().lower()
    if not account or account not in config.get("accounts", []):
        raise AgentToolError(code="PERMISSION_DENIED", message="账户不在当前配置范围内。")
    resolved_data_config = resolve_position_data_config_path(
        base=repo_base(), cfg=config, config_path=path, data_config=data_config,
    )
    store = resolve_ledger_store(resolved_data_config, config_path=path, runtime_root=runtime_root)
    repo = open_trade_reconciliation_evidence_repo(store.sqlite_path)
    settings = infer_futu_portfolio_settings(config, account=account)
    mapping = {"account": account, "physical_account_ids": sorted(resolve_futu_account_ids(config, account=account)),
               "environment": str(settings.get("trd_env") or "").upper()}
    authority = {"config_path": str(path.resolve()), "runtime_root": str(store.runtime_root.resolve()),
                 "ledger": ledger_resource_identity(repo), "account_mapping_hash": canonical_sha256(mapping)}
    return repo, config, authority, mapping


def trade_attribution_read(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    prepare_confirmation = payload.get("prepare_confirmation", False)
    if not isinstance(prepare_confirmation, bool):
        raise AgentToolError(code="INPUT_ERROR", message="prepare_confirmation 必须为布尔值。")
    repo, config, authority, _mapping = attribution_runtime(
        config_key=payload.get("config_key"), config_path=payload.get("config_path"), account=payload.get("account"))
    account = str(payload["account"]).strip().lower()
    market = runtime_config_market(config).lower()
    cursor_key = canonical_sha256({"tool": "trade_attribution_read", "account": account, "market": market,
                                   "runtime_root": authority["runtime_root"], "config_path": authority.get("config_path"),
                                   "prepare_confirmation": prepare_confirmation})
    execution = str(payload.get("execution_key") or "").strip()
    raw_symbol = str(payload.get("symbol") or "").strip()
    identity = resolve_symbol_identity(raw_symbol) if raw_symbol else None
    if raw_symbol and identity is None:
        raise AgentToolError(code="INPUT_ERROR", message="无法识别该标的。")
    if identity and identity.market.lower() != market:
        raise AgentToolError(code="INPUT_ERROR", message="标的与所选市场不一致。")
    status = str(payload.get("status") or "").strip()
    if status and status not in {"linked", "ordinary", "pending", "conflict", "not_applicable"}:
        raise AgentToolError(code="INPUT_ERROR", message="无效的归属状态。")
    filters = {"execution_key": execution, "symbol": identity.canonical if identity else "", "status": status}
    cursor = ""
    if payload.get("cursor"):
        try:
            state = decode_evidence_cursor(str(payload["cursor"]), cursor_key)
            if (state.get("tool") != "trade_attribution_read" or not isinstance(state.get("filters"), dict)
                    or set(state["filters"]) != set(filters)
                    or not all(isinstance(value, str) for value in state["filters"].values())
                    or not isinstance(state.get("last_open_event_id"), str)):
                raise SignedCursorError("invalid attribution cursor")
            if any(value and value != state["filters"].get(key) for key, value in filters.items()):
                raise SignedCursorError("attribution cursor filters changed")
            filters = state["filters"]
            cursor = state["last_open_event_id"]
        except SignedCursorError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=f"归属分页 cursor 无效或已过期，请重新查询：{exc}") from exc
    snapshot = read_trade_attribution_snapshot(repo, account=account, market=market)
    snapshot_facts = trade_attribution_facts_from_events(snapshot["trade_events"], account=account)
    wheel_scan_evidence = load_wheel_scan_recommendation_evidence(
        runtime_root=Path(authority["runtime_root"]), account=account, market=market, facts=snapshot_facts,
    )
    context = (read_trade_attribution_context(repo, config=config, account=account,
        runtime_root=Path(authority["runtime_root"]), execution_key=filters["execution_key"], snapshot=snapshot)
        if prepare_confirmation else None)
    now = int(time.time() * 1000)
    view = build_trade_attribution_view(snapshot, config=config, account=account, market=market, now_ms=now,
        capacity_observation=context["capacity_observation"] if context else None,
        wheel_scan_evidence=wheel_scan_evidence,
        revalidate_expired=prepare_confirmation, _account_facts=snapshot_facts)
    view_rows = view["rows"]
    market_execution_keys = {row["execution_key"] for row in view_rows if row.get("execution_key")}
    rows = [row for row in view_rows if (not filters["execution_key"] or row["execution_key"] == filters["execution_key"])
            and (not filters["symbol"] or row["contract_key"]["underlying_symbol"] == filters["symbol"])
            and (not filters["status"] or row["status"] == filters["status"]) and row["open_event_id"] > cursor]
    rows.sort(key=lambda row: row["open_event_id"])
    has_active_filter = any(filters.values())
    scoped_keys = {row["execution_key"] for row in rows if row.get("execution_key")}
    conflicts_by_execution: dict[str, list[str]] = {}
    unresolved_conflicts: list[dict[str, Any]] = []
    for conflict_id, info in sorted((view.get("conflict_statuses") or {}).items()):
        if info.get("resolved"):
            continue
        exec_keys = sorted(str(key) for key in (info.get("execution_keys") or []) if key)
        exec_key_set = set(exec_keys)
        if not (exec_key_set & market_execution_keys):
            continue
        if has_active_filter and not (exec_key_set & scoped_keys):
            continue
        unresolved_conflicts.append({
            "conflict_event_id": conflict_id,
            "execution_keys": exec_keys,
            "invalid_resolution_event_ids": list(info.get("invalid_resolution_event_ids") or []),
        })
        for key in exec_keys:
            conflicts_by_execution.setdefault(key, []).append(conflict_id)
    limit = max(1, min(int(payload.get("limit") or 50), 100))
    page = [
        (
            {**row, "conflict_event_ids": sorted(conflicts_by_execution[row["execution_key"]])}
            if row.get("execution_key") in conflicts_by_execution
            else row
        )
        for row in rows[:limit]
    ]
    return {"account": account, "market": market, "rows": page, "returned_count": len(page),
            "next_cursor": encode_evidence_cursor({"tool": "trade_attribution_read", "filters": filters,
                "last_open_event_id": page[-1]["open_event_id"]}, cursor_key) if len(rows) > limit else None,
            "unresolved_conflicts": unresolved_conflicts,
            "evidence_scope": "canonical_ledger_and_local_candidates", "evidence_complete": all(row["evidence_complete"] for row in page),
            "capacity_observed": bool(context and context["capacity_observation"].get("portfolio")),
            "prepare_confirmation": prepare_confirmation}, [], {}


def run_attribution_admin(args: Any, *, config: dict[str, Any], config_path: Path,
                          runtime_root: Path) -> dict[str, Any]:
    if any(getattr(args, key, None) for key in (
        "mode", "once", "deal_json", "execution_file", "inbox_id", "retry_failed", "reconcile_state",
        "compensate_receipts", "deal_id", "host", "port", "state_path", "audit_path", "status_path")):
        raise ValueError("attribution administration cannot be combined with listener/replay options")
    if args.dry_run and (args.apply or args.confirm or args.yes):
        raise ValueError("dry-run cannot be combined with write flags")
    control = write_control(apply=args.apply, confirm=args.confirm, yes=args.yes, high_risk=True)
    if control["confirmation_required"]:
        raise ValueError("attribution administration requires --apply with --confirm or --yes")
    data_config = resolve_position_data_config_path(base=repo_base(), cfg=config, config_path=config_path,
                                                   data_config=args.data_config)
    store = resolve_ledger_store(data_config, config_path=config_path, runtime_root=runtime_root)
    if args.apply:
        guard = ledger_store_write_guard(data_config, config_path=config_path, runtime_root=runtime_root)
        if not guard.get("ok"):
            raise ValueError("ledger write scope guard failed: " + str(guard.get("errors")))
    if args.action == "attribution-migrate":
        account = str(args.account or "").strip().lower()
        physical = resolve_futu_account_ids(config, account=account) if account in config.get("accounts", []) else []
        settings = infer_futu_portfolio_settings(config, account=account) if physical else {}
        if len(physical) != 1:
            raise ValueError("attribution migration requires one configured account and physical source")
        scope = {"broker": "futu", "physical_account_id": physical[0], "account": account,
                 "environment": str(settings.get("trd_env") or "").upper(),
                 "market": runtime_config_market(config).lower()}
        if not args.apply:
            if args.effective_from_ms is None:
                raise ValueError("attribution migration preview requires --effective-from-ms")
            return preview_trade_attribution_migration(store.sqlite_path, scope=scope,
                effective_from_ms=args.effective_from_ms)
        if not args.manifest or not args.backup_path:
            raise ValueError("migration apply requires --manifest and --backup-path")
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        if isinstance(manifest, dict) and manifest.get("ok") is True and "result" in manifest:
            manifest = manifest["result"]
        if not isinstance(manifest, dict) or manifest.get("cutover_scope") != scope:
            raise ValueError("migration manifest source differs from current configuration")
        return apply_trade_attribution_migration(store.sqlite_path, manifest=manifest,
            backup_path=args.backup_path, writers_stopped=args.writers_stopped)
    raise ValueError("unknown attribution administration action")


def confirm_wheel_call_linkage(repo: Any, *, account: str, call_lot_id: str, lot_id: str,
    linkage_candidate_id: str, expected_input_hash: str, expected_batch_generation_hash: str,
    request_id: str, actor: str, config: Mapping[str, Any], runtime_root: Path,
    apply_changes: bool = False,
) -> dict[str, Any]:
    return apply_referenced_trade_attribution(repo, account=account, option_lot_id=call_lot_id,
        stock_lot_id=lot_id, direction="call", linkage_candidate_id=linkage_candidate_id,
        expected_input_hash=expected_input_hash, expected_batch_generation_hash=expected_batch_generation_hash,
        request_id=request_id, actor=actor, config=config, runtime_root=runtime_root, apply_changes=apply_changes)


def confirm_wheel_linkage(repo: Any, *, account: str, option_lot_id: str, wheel_branch_id: str,
    direction: str, linkage_candidate_id: str, expected_input_hash: str, expected_batch_generation_hash: str,
    request_id: str, actor: str, config: Mapping[str, Any], runtime_root: Path,
    apply_changes: bool = False,
) -> dict[str, Any]:
    return apply_referenced_trade_attribution(repo, account=account, option_lot_id=option_lot_id,
        wheel_branch_id=wheel_branch_id, direction=direction, linkage_candidate_id=linkage_candidate_id,
        expected_input_hash=expected_input_hash, expected_batch_generation_hash=expected_batch_generation_hash,
        request_id=request_id, actor=actor, config=config, runtime_root=runtime_root, apply_changes=apply_changes)
