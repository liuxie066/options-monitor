from __future__ import annotations

import hashlib
import json
import math
import os
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

from src.application.agent_tool_registry import get_tool_definition, pure_read_tool_names
from src.application.bot.contracts import safe_error_code
from src.application.research.redaction import redact_value
from src.application.tool_execution import execute_tool


MAX_SUMMARY_CHARS = 600
MAX_PREVIEW_ITEMS = 20
MAX_PREVIEW_DEPTH = 4
MAX_OBSERVATION_TOKENS = 4_000
MAX_NATIVE_OBSERVATION_TOKENS = 8_000

_BOT_RETIRED_READ_TOOLS = frozenset({"preview_notification", "portfolio_cash_bridge"})
_BOT_NON_CATALOG_READ_TOOLS = frozenset({"portfolio_greeks_stress"})

_BOT_HIDDEN_INPUT_NAMES = frozenset({"data_config"})
_BOT_HIDDEN_INPUT_SUFFIXES = ("_path", "_paths", "_dir", "_root")


def is_active_bot_read_tool(name: str) -> bool:
    definition = get_tool_definition(name)
    return (
        name not in _BOT_RETIRED_READ_TOOLS
        and name not in _BOT_NON_CATALOG_READ_TOOLS
        and definition is not None
        and definition.is_pure_read()
    )


def available_read_tools() -> tuple[str, ...]:
    return tuple(sorted(name for name in pure_read_tool_names() if is_active_bot_read_tool(name)))


def build_tool_payload(
    tool_name: str,
    explicit_input: dict[str, Any],
    *,
    static_payloads: dict[str, dict[str, Any]] | None = None,
    fixed_input: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    definition = get_tool_definition(tool_name)
    if not is_active_bot_read_tool(tool_name):
        return None, f"unsupported read-only tool: {tool_name}"
    explicit_payload: dict[str, Any] = {}
    static = (static_payloads or {}).get(tool_name)
    if isinstance(static, dict):
        explicit_payload.update(static)
    properties = definition.input_json_schema().get("properties")
    fields = set(properties) if isinstance(properties, dict) else set()
    bot_properties = _bot_input_schema(definition).get("properties")
    explicit_fields = set(bot_properties) if isinstance(bot_properties, dict) else set()
    unsupported_fields = sorted(str(name) for name in explicit_input if name not in explicit_fields)
    if unsupported_fields:
        return None, (
            f"unsupported Bot input fields for {tool_name}: "
            + ", ".join(unsupported_fields)
        )
    for name in explicit_fields:
        if name not in explicit_input:
            continue
        value = explicit_input.get(name)
        explicit_payload[name] = value.strip() if isinstance(value, str) else value
    if definition.bot_input_normalizer is not None:
        try:
            explicit_payload = definition.bot_input_normalizer(explicit_payload)
        except (TypeError, ValueError) as exc:
            return None, str(exc)
    trusted_fixed = dict(fixed_input or {})
    if tool_name != "option_candidates" and trusted_fixed.get("read_generation"):
        trusted_fixed, route_error = _route_read_market(tool_name, explicit_payload, trusted_fixed)
        if route_error:
            return None, route_error
    payload = {
        name: value
        for name, value in definition.safe_default_input.items()
        if value is not None
    }
    payload.update(explicit_payload)
    if (tool_name == "option_performance_report" and explicit_payload.get("basis") == "evaluation"
            and "window_kind" in explicit_payload and "period" not in explicit_payload):
        payload.pop("period", None)
    assignment_period_read = tool_name == "option_positions_read" and payload.get("action") == "assigned-stock" and any(
        name in payload for name in ("assignment_year", "assignment_month", "assignment_start_date", "assignment_end_date")
    )
    if tool_name == "option_positions_read" and fixed_input and fixed_input.get("read_generation") and payload.get("action") != "events" and not assignment_period_read:
        return None, "Bot option_positions_read permits events or assigned-stock with an assignment period"
    for name in fields:
        if name not in trusted_fixed:
            continue
        value = trusted_fixed.get(name)
        if value in (None, ""):
            continue
        explicit = explicit_payload.get(name)
        if explicit not in (None, "") and explicit != value:
            return None, f"tool input conflicts with trusted scope: {name}"
        payload[name] = value.strip() if isinstance(value, str) else value
    # These readers use native market/account selectors rather than the injected
    # config path. Bind them before exposing the expanded Scene to channels.
    scoped_market = str(trusted_fixed.get("config_key") or "").lower()
    if scoped_market in {"us", "hk"}:
        if tool_name in {"daily_decision_brief_read", "decision_history_read"}:
            if payload.get("market") and str(payload["market"]).lower() != scoped_market:
                return None, "market conflicts with the trusted Bot scope"
            payload["market"] = scoped_market.upper()
        if tool_name == "quality_status":
            payload["market"] = scoped_market
        if tool_name == "close_advice_read":
            selector = str(payload.get("market_scope") or scoped_market).lower()
            if selector != scoped_market:
                return None, "close-advice market_scope must match the selected authorized market; query each market separately"
            payload["market_scope"] = scoped_market
        if tool_name in {"daily_decision_brief_read", "close_advice_read", "quality_status"}:
            query = payload.get("query")
            selected_account = (query.get("account") if isinstance(query, dict) else None) if tool_name == "close_advice_read" else payload.get("account")
            if not selected_account:
                return None, "select an authorized account with project_context before reading this report"
    dual_market_events = (
        tool_name == "option_positions_read" and payload.get("action") == "events"
        and len(trusted_fixed.get("read_markets") or []) > 1
    )
    nested_query = payload.get("query")
    needs_account_scope = "account" in fields and payload.get("account") not in (None, "")
    needs_nested_account_scope = isinstance(nested_query, dict) and nested_query.get("account") not in (None, "")
    needs_accounts_scope = "accounts" in fields and bool(payload.get("accounts"))
    portfolio_tool = tool_name in {"portfolio_query", "portfolio_pnl_bridge", "portfolio_assignment_scenario"}
    if scoped_market and portfolio_tool:
        if scoped_market != "us":
            return None, "portfolio tools use the US-configured service; select the authorized US market"
        # These owners resolve their own US configuration. Verify it is the same
        # file whose accounts the Host authorizes rather than ignoring a path scope.
        if trusted_fixed.get("config_path"):
            from src.application.agent_tool_config import resolve_runtime_config_path

            if Path(trusted_fixed["config_path"]).resolve() != resolve_runtime_config_path(config_key="us").resolve():
                return None, "portfolio tools require the trusted runtime US configuration path"
        if tool_name == "portfolio_query":
            view = payload.get("view", "health")
            if view == "accounts":
                return None, "use project_context for authorized account discovery; the global portfolio accounts view is unavailable in Bot"
            if view in {"overview", "distribution"} and not payload.get("accounts") and not payload.get("account"):
                return None, "select authorized accounts before reading portfolio data"
            if view == "overview" and payload.get("account") and not payload.get("accounts"):
                payload["accounts"] = [payload.pop("account")]
                needs_account_scope, needs_accounts_scope = False, True
        elif not payload.get("accounts"):
            return None, "select authorized accounts before reading portfolio data"
    account_wide_performance = (tool_name == "option_performance_report" or assignment_period_read) and bool(trusted_fixed.get("read_generation"))
    if tool_name == "receipt_read" or needs_account_scope or needs_nested_account_scope or needs_accounts_scope or dual_market_events or account_wide_performance:
        from src.application.account_config import accounts_from_config, normalize_account_label
        from src.application.agent_tool_config import load_runtime_config
        from src.application.agent_tool_contracts import AgentToolError
        from src.application.runtime_config_freshness import infer_runtime_config_market

        trusted = dict(payload)
        for key in ("config_key", "config_path"):
            if trusted_fixed.get(key) not in (None, ""):
                trusted[key] = trusted_fixed[key]
        try:
            path, config = load_runtime_config(config_key=trusted.get("config_key"), config_path=trusted.get("config_path"))
            if tool_name == "receipt_read":
                market = infer_runtime_config_market(config=config, config_key=trusted.get("config_key"), config_path=path)
                if market not in {"us", "hk"}:
                    return None, "无法确认当前回执查询的市场范围。"
                requested_market = payload.get("market")
                if requested_market and str(requested_market).lower() != market:
                    return None, ("receipt_read market argument conflicts with trusted scope; this does not establish "
                                  "the receipt's market. Keep the requested market and clarify the available scope.")
                deal_id = payload.get("deal_id")
                if isinstance(deal_id, str) and ("..." in deal_id or "…" in deal_id):
                    return None, "receipt_read needs the complete deal_id from the user; masked IDs cannot identify a receipt."
            if needs_account_scope or needs_nested_account_scope or needs_accounts_scope or dual_market_events or account_wide_performance:
                allowed = accounts_from_config(config, fallback=())
            if dual_market_events and not needs_account_scope:
                if len(allowed) != 1:
                    return None, "specify an account for this market's trade events"
                payload["account"] = allowed[0]
                needs_account_scope = True
            if needs_account_scope:
                account = normalize_account_label(payload["account"])
        except (AgentToolError, ValueError, OSError):
            return None, "无法验证账户或回执配置；先使用 project_context 确认有效范围。"
        if needs_account_scope:
            if account not in allowed:
                return None, "account is outside the configured scope; use project_context to discover valid scope"
            payload["account"] = account
        if needs_accounts_scope:
            requested_accounts = payload.get("accounts")
            if not isinstance(requested_accounts, list) or any(not isinstance(item, str) for item in requested_accounts):
                return None, "accounts must be a list of authorized account names"
            normalized = [normalize_account_label(item) for item in requested_accounts]
            if any(item not in allowed for item in normalized):
                return None, "one or more accounts are outside the trusted config scope"
            payload["accounts"] = normalized
        if needs_nested_account_scope:
            nested_account = normalize_account_label(nested_query["account"])
            if nested_account not in allowed or (needs_account_scope and nested_account != account):
                return None, "query.account is outside or conflicts with the configured scope"
            payload["query"] = {**nested_query, "account": nested_account}
    if account_wide_performance:
        # The canonical report is account-wide; config_key never filters trades
        # by instrument market. Prove both market/account grants before reading.
        if set(trusted_fixed.get("read_markets") or ()) != {"us", "hk"}:
            return None, "account-wide performance requires both US and HK read authorization"
        from src.application.bot.config_scope import BotConfigScopeError, resolve_trusted_config_scope

        selected_accounts = {account} if needs_account_scope else set(allowed)
        other_market = "hk" if scoped_market == "us" else "us"
        other_path = Path(trusted_fixed["config_path"]).with_name(f"config.{other_market}.json")
        try:
            actual, canonical, _authority = resolve_trusted_config_scope(config_key=None, config_path=str(other_path))
            _path, other_config = load_runtime_config(config_path=canonical)
        except (BotConfigScopeError, AgentToolError, OSError, RuntimeError, ValueError):
            return None, "both market configurations must be available and fresh for account-wide performance"
        if actual != other_market or not selected_accounts <= set(accounts_from_config(other_config, fallback=())):
            return None, "performance accounts must be authorized in both US and HK configurations"
    if tool_name == "option_performance_report" and os.environ.get("OM_PERFORMANCE_SERVICE_URL", "").strip():
        # Host scope was checked locally; server paths are never request selectors.
        for name in ("config_path", "data_config"):
            if name in trusted_fixed and payload.get(name) == trusted_fixed[name]:
                payload.pop(name, None)
    return payload, None


def _route_read_market(tool_name: str, explicit: dict[str, Any], fixed: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    from domain.domain.symbol_identity import symbol_market
    from src.application.agent_tool_config import DEFAULT_CONFIGS, repo_base
    from src.application.bot.control.config_loader import load_bot_read_scope
    from src.application.runtime_paths import resolve_runtime_root

    primary_path = Path(str(fixed.get("config_path") or ""))
    primary = str(fixed.get("config_key") or "").lower()
    try:
        markets, generation = load_bot_read_scope(
            config_path=str(fixed.get("bot_config_path") or ""), primary_market=primary)
    except Exception:
        return fixed, "trusted Bot read authorization is unavailable"
    if generation != fixed.get("read_generation") or sorted(markets) != fixed.get("read_markets"):
        return fixed, "trusted Bot read authorization changed; stop this turn"
    if tool_name == "project_files" and explicit.get("resource") != "run":
        return fixed, None
    calibration = None
    if tool_name == "symbol_config_read":
        from src.application.agent_tool_config import load_runtime_config
        from src.application.symbol_calibration import calibrate_symbol

        try:
            _path, config = load_runtime_config(config_key=primary, config_path=primary_path)
            calibration = calibrate_symbol(explicit.get("symbol"), config=config)
        except Exception:
            return fixed, "symbol configuration is unavailable"
        if calibration.status != "ok" or not calibration.canonical_symbol:
            return fixed, "provide a canonical symbol or a configured unambiguous alias"
    choices: set[str] = set()
    for field in ("config_key", "market"):
        if explicit.get(field):
            choices.add(str(explicit[field]).strip().lower())
    query = explicit.get("query")
    symbols = [calibration.canonical_symbol if calibration is not None else explicit.get("symbol")]
    if isinstance(query, dict):
        symbols.append(query.get("symbol"))
    for symbol in symbols:
        if symbol:
            market = symbol_market(symbol)
            if market in {"US", "HK"}:
                choices.add(market.lower())
    if len(choices) > 1:
        return fixed, "market selectors in this tool call conflict"
    if not choices and len(markets) > 1:
        return fixed, "specify the market for this dual-market read, including cursor continuation"
    target = next(iter(choices), primary)
    if target not in markets:
        return fixed, "requested market is outside the trusted Bot read scope"
    if len(markets) > 1:
        runtime_root = resolve_runtime_root(repo_root=repo_base()).runtime_root.resolve()
        if primary_path.parent.resolve() != runtime_root:
            return fixed, "channel config and runtime data roots differ"
    if target != primary:
        target_path = runtime_root / DEFAULT_CONFIGS[target]
    else:
        target_path = primary_path
    from src.application.bot.config_scope import (
        BotConfigScopeError, _resolve_trusted_config, resolve_trusted_config_scope,
    )
    try:
        if calibration is None:
            actual, canonical, _authority = resolve_trusted_config_scope(config_key=None, config_path=str(target_path))
        else:
            actual, canonical, _authority, config = _resolve_trusted_config(config_key=None, config_path=str(target_path))
    except (BotConfigScopeError, OSError, RuntimeError, ValueError):
        return fixed, "selected market config is unavailable or stale"
    if actual != target:
        return fixed, "selected market config identity differs from the requested market"
    if calibration is not None:
        try:
            target_calibration = calibrate_symbol(calibration.canonical_symbol, config=config)
        except Exception:
            return fixed, "selected symbol configuration is unavailable"
        if target_calibration.canonical_symbol != calibration.canonical_symbol or str(target_calibration.market).lower() != target:
            return fixed, "symbol identity conflicts with the selected authorized market"
        explicit["symbol"] = calibration.canonical_symbol
    return {**fixed, "config_key": target, "config_path": canonical}, None


def call_read_tool(
    tool_name: str,
    payload: dict[str, Any],
    *,
    allowed_tools: tuple[str, ...],
    now_ms: int | None = None,
    deadline_monotonic: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    trusted_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if tool_name not in allowed_tools:
        return _tool_error(tool_name, "POLICY_ERROR", "tool is outside the Host allowlist")
    definition = get_tool_definition(tool_name)
    if definition is None:
        return _tool_error(tool_name, "INPUT_ERROR", f"unknown tool: {tool_name}")
    if not definition.is_pure_read():
        return _tool_error(tool_name, "POLICY_ERROR", f"tool is not pure read-only: {tool_name}")
    if not is_active_bot_read_tool(tool_name):
        return _tool_error(tool_name, "POLICY_ERROR", f"tool is unavailable in Bot: {tool_name}")
    if tool_name == "option_candidates":
        return _call_option_candidates(payload, trusted_input=trusted_input,
                                       deadline=deadline_monotonic, cancelled=cancelled)
    if tool_name == "option_performance_report" and now_ms is not None:
        from src.application.agent_tools.materialization_impl import (
            option_performance_report_now_ms,
        )

        with option_performance_report_now_ms(now_ms):
            return execute_tool(tool_name, payload)
    if tool_name in {"project_context", "project_files", "runtime_runs", "runtime_logs", "notification_perception_read"}:
        from src.application.agent_tools.project import project_query_context

        with project_query_context(
            deadline_monotonic=deadline_monotonic,
            cancelled=cancelled,
            project_token_limit=6500,
        ):
            return execute_tool(tool_name, payload)
    if tool_name == "scheduled_tasks_read":
        from src.application.agent_tools.scheduled_tasks_impl import scheduled_tasks_query_context

        with scheduled_tasks_query_context(deadline_monotonic=deadline_monotonic, cancelled=cancelled):
            return execute_tool(tool_name, payload)
    return execute_tool(tool_name, payload)


def _call_option_candidates(payload, *, trusted_input, deadline, cancelled):
    from src.application.agent_tool_config import DEFAULT_CONFIGS, repo_base
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.bot.config_scope import BotConfigScopeError, resolve_trusted_config_scope
    from src.application.bot.control.config_loader import load_bot_read_scope
    from src.application.option_candidates import normalize_queries, option_candidates_context
    from src.application.runtime_paths import resolve_runtime_root

    def denied(message):
        return _tool_error("option_candidates", "PERMISSION_DENIED", message)

    fixed = trusted_input or {}
    if not all(fixed.get(key) for key in ("read_generation", "read_markets", "bot_config_path", "config_key", "config_path")):
        return denied("trusted Bot read authorization is unavailable")
    try:
        markets, generation = load_bot_read_scope(config_path=fixed["bot_config_path"], primary_market=fixed["config_key"])
    except Exception:
        return denied("trusted Bot read authorization is unavailable")
    if generation != fixed["read_generation"] or sorted(markets) != fixed["read_markets"]:
        return denied("trusted Bot read authorization changed; stop this turn")
    try:
        queries = normalize_queries(payload)
    except AgentToolError as exc:
        return _tool_error("option_candidates", exc.code, exc.message)
    except (ValueError, TypeError) as exc:
        return _tool_error("option_candidates", "INPUT_ERROR", str(exc))
    requested = {query["market"].lower() for query in queries}
    if not requested or not requested <= markets:
        return denied("requested market is outside the trusted Bot read scope")
    try:
        runtime_root = resolve_runtime_root(repo_root=repo_base()).runtime_root.resolve()
        primary_path = Path(fixed["config_path"]).resolve()
    except (AgentToolError, OSError, RuntimeError, ValueError):
        return denied("trusted Bot runtime root is unavailable")
    if primary_path.parent != runtime_root:
        return denied("channel config and runtime data roots differ")
    config_paths: dict[str, str] = {}
    for market in sorted(requested):
        path = primary_path if market == fixed["config_key"] else runtime_root / DEFAULT_CONFIGS[market]
        if path.resolve().parent != runtime_root:
            return denied("selected market config and runtime data roots differ")
        try:
            actual, canonical, _authority = resolve_trusted_config_scope(config_key=None, config_path=str(path))
        except BotConfigScopeError as exc:
            if exc.reason not in {"config_missing", "config_stale", "config_unreadable"}:
                return denied("selected market config identity is unavailable")
            config_paths[market] = str(path.resolve())
            continue
        except (OSError, RuntimeError, ValueError):
            config_paths[market] = str(path.resolve())
            continue
        if actual != market:
            return denied("selected market config identity differs from the requested market")
        config_paths[market] = canonical
    with option_candidates_context(deadline=deadline, cancelled=cancelled,
                                   config_paths=config_paths, runtime_root=runtime_root):
        response = execute_tool("option_candidates", payload)
    return {**response, "host_scope": {"tool": "option_candidates", "markets": sorted(requested)}}


def tool_descriptions(
    tool_names: list[str] | tuple[str, ...],
    *,
    static_payloads: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    descriptions: list[dict[str, Any]] = []
    for name in tool_names:
        definition = get_tool_definition(name)
        if not is_active_bot_read_tool(name):
            continue
        resolution_input = {
            key: value
            for key, value in definition.safe_default_input.items()
            if value is not None
        }
        resolution_input.update(dict((static_payloads or {}).get(name) or {}))
        if definition.bot_input_normalizer is not None:
            resolution_input = definition.bot_input_normalizer(resolution_input)
        bot_schema = _bot_input_schema(definition)
        visible_properties = bot_schema.get("properties")
        visible_fields = set(visible_properties) if isinstance(visible_properties, dict) else set()
        default_input = {
            key: value
            for key, value in resolution_input.items()
            if key in visible_fields
        }
        output_contract = definition.resolve_output_contract(resolution_input)
        descriptions.append(
            {
                "name": definition.name,
                "description": _agent_description(definition.description, output_contract),
                "input_schema": bot_schema,
                "default_input": redact_value(default_input),
                "examples": _agent_examples(definition.examples, visible_fields),
                "capabilities": [item for item in definition.capabilities if item != "read_only"],
                "output_contract": _agent_output_contract(output_contract),
            }
        )
    return descriptions


def compact_observation(
    tool_name: str,
    response: dict[str, Any],
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    del payload
    return model_observation(tool_name, response)


def conservative_json_tokens(value: Any) -> int:
    """Estimate serialized JSON without undercounting Chinese text."""

    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    non_ascii = sum(ord(char) > 0x7F for char in serialized)
    ascii_count = len(serialized) - non_ascii
    return math.ceil((ascii_count / 4 + non_ascii) * 1.10)


def bounded_narrowing_observation(
    observation: dict[str, Any],
    *,
    tool_name: str | None = None,
    message: str = ("结果不完整或超过单次证据预算。若工具支持过滤或分页，请缩小范围；"
                    "否则说明工具输出限制，不要重复相同查询。"),
    warning: str = "bounded_projection_requires_narrowing",
    minimal: bool = False,
) -> dict[str, Any]:
    coverage = observation.get("coverage")
    bounded_coverage = dict(coverage) if isinstance(coverage, dict) else {}
    bounded_coverage.update({"status": "partial", "needs_narrowing": True})
    warnings = [
        str(item)
        for item in observation.get("warnings") or ()
        if isinstance(item, str) and item
    ]
    if warning not in warnings:
        warnings.append(warning)
    original_value = observation.get("value") if isinstance(observation.get("value"), dict) else {}
    continuation = {key: original_value[key] for key in ("next_cursor", "detail_query", "continuation_status")
                    if original_value.get(key) is not None}
    if conservative_json_tokens(continuation) > 1500:
        continuation = {"continuation_status": "owner_query_exceeds_observation_budget"}
    elif not continuation:
        continuation = {"continuation_status": "owner_has_no_continuation_for_this_output"}
    bounded = {
        key: value
        for key, value in {
            "tool_name": tool_name or observation.get("tool_name"),
            "ok": True,
            "status": "needs_narrowing",
            "summary": observation.get("summary"),
            "value": {"message": message, **continuation},
            "source": observation.get("source"),
            "scope": observation.get("scope"),
            "coverage": bounded_coverage,
            "freshness": observation.get("freshness"),
            "as_of": observation.get("as_of"),
            "missing_data": observation.get("missing_data"),
            "warnings": warnings[:8],
            "result_contract": observation.get("result_contract"),
            "ref": observation.get("ref"),
            "argument_hash": observation.get("argument_hash"),
            "output_contract_version": observation.get("output_contract_version"),
        }.items()
        if value not in (None, {}, [])
    }
    if not minimal and conservative_json_tokens(bounded) <= MAX_OBSERVATION_TOKENS:
        return bounded
    scope = (
        bounded_coverage.get("scope")
        if isinstance(bounded_coverage.get("scope"), dict)
        else observation.get("scope")
    )
    bounded_scope = (
        scope
        if isinstance(scope, dict) and conservative_json_tokens(scope) <= 256
        else None
    )
    return {
        "tool_name": tool_name or observation.get("tool_name"),
        "ok": True,
        "status": "needs_narrowing",
        "value": {"message": message, **continuation},
        "summary": _clip(observation.get("summary"), MAX_SUMMARY_CHARS),
        "coverage": {
            "status": "partial",
            "complete_for": "point",
            "needs_narrowing": True,
            **({"scope": bounded_scope} if bounded_scope is not None else {}),
        },
        "freshness": {"status": "unknown"},
        "warnings": [warning],
        **({"ref": observation["ref"]} if observation.get("ref") else {}),
        **(
            {"argument_hash": observation["argument_hash"]}
            if observation.get("argument_hash")
            else {}
        ),
        **(
            {"output_contract_version": observation["output_contract_version"]}
            if observation.get("output_contract_version")
            else {}
        ),
    }


def bounded_failed_observation(
    observation: dict[str, Any],
    *,
    tool_name: str | None = None,
) -> dict[str, Any]:
    code = str(observation.get("code") or observation.get("error") or "TOOL_ERROR")[:120]
    return {
        "tool_name": tool_name or observation.get("tool_name"),
        "ok": False,
        "status": "failed",
        "error": code,
        "code": code,
        "message": _clip(observation.get("message") or "tool failed", MAX_SUMMARY_CHARS),
        "retryable": bool(observation.get("retryable", False)),
        "details": {"truncated": True},
        **({"ref": observation["ref"]} if observation.get("ref") else {}),
    }


def redact_model_observation(observation: dict[str, Any]) -> dict[str, Any]:
    """Redact model data, retaining typed project hashes and opaque cursors."""

    original = deepcopy(observation)
    redacted = redact_value(original)
    if original.get("ok") is True and original.get("tool_name") == "project_context":
        # This owner field is a closed provenance enum, never the runtime path.
        for container in (None, "value"):
            source_parent = original if container is None else original.get(container)
            target_parent = redacted if container is None else redacted.get(container)
            if not isinstance(source_parent, dict) or not isinstance(target_parent, dict):
                continue
            source, target = source_parent.get("source"), target_parent.get("source")
            if isinstance(source, dict) and isinstance(target, dict):
                value = source.get("runtime_root_source")
                if value in ("argument", "env:OM_RUNTIME_ROOT", "repo_default"):
                    target["runtime_root_source"] = value
    if original.get("ok") is True and original.get("tool_name") in {
        "project_context", "project_files", "runtime_runs", "runtime_logs",
        "candidate_filter_explain", "candidate_rank_explain", "option_performance_report",
        "notification_perception_read", "daily_decision_brief_read",
    }:
        def restore_hashes(source: Any, target: Any) -> None:
            if not isinstance(source, dict) or not isinstance(target, dict):
                return
            for field in ("revision", "content_hash", "config_revision", "source_hash", "ledger_input_hash"):
                value = source.get(field)
                if not isinstance(value, str):
                    continue
                raw_hash = value.removeprefix("sha256:")
                if len(raw_hash) == 64 and all(char in "0123456789abcdefABCDEF" for char in raw_hash):
                    target[field] = value

        # Only typed provenance locations from canonical read owners retain hashes.
        for path in (("source",), ("scope",), ("coverage", "scope"),
                     ("value",), ("value", "source"), ("value", "scope"),
                     ("value", "quality"), ("value", "coverage", "scope")):
            source, target = original, redacted
            for key in path:
                source = source.get(key) if isinstance(source, dict) else None
                target = target.get(key) if isinstance(target, dict) else None
            restore_hashes(source, target)
        source_value, target_value = original.get("value"), redacted.get("value")
        if isinstance(source_value, dict) and isinstance(target_value, dict):
            source_entries, target_entries = source_value.get("entries"), target_value.get("entries")
            if isinstance(source_entries, list) and isinstance(target_entries, list):
                for source, target in zip(source_entries, target_entries, strict=False):
                    restore_hashes(source, target)
    contract = original.get("result_contract")
    pagination = contract.get("pagination") if isinstance(contract, dict) else None
    if not isinstance(pagination, dict) or pagination.get("mode") != "keyset":
        return redacted
    original_value = original.get("value")
    redacted_value = redacted.get("value")
    if not isinstance(original_value, dict) or not isinstance(redacted_value, dict):
        return redacted
    next_cursor = original_value.get("next_cursor")
    if isinstance(next_cursor, str) and next_cursor:
        redacted_value["next_cursor"] = next_cursor
    return redacted


def audit_tool_event_payload(value: dict[str, Any]) -> dict[str, Any]:
    """Build a redacted audit projection with opaque cursors replaced by hashes."""

    redacted = redact_value(deepcopy(value))
    return _replace_cursor_values_with_hashes(value, redacted)


def audit_tool_input(
    tool_name: str,
    value: dict[str, Any],
    *,
    model_proposal: bool = False,
) -> dict[str, Any]:
    """Keep useful tool-input audit evidence without retaining free-form bodies."""

    definition = get_tool_definition(tool_name)
    if definition is None:
        supported_fields: set[str] = set()
    else:
        schema = (
            _bot_input_schema(definition)
            if model_proposal
            else definition.input_json_schema()
        )
        properties = schema.get("properties")
        supported_fields = set(properties) if isinstance(properties, dict) else set()
    projected = {
        str(name): (
            _audit_value_metadata(field_value)
            if name == "query" or name not in supported_fields
            else audit_tool_event_payload({"value": field_value})["value"]
        )
        for name, field_value in value.items()
    }
    if conservative_json_tokens(projected) <= MAX_OBSERVATION_TOKENS:
        return projected
    bounded = {str(name): _audit_value_metadata(field_value) for name, field_value in value.items()}
    if conservative_json_tokens(bounded) <= MAX_OBSERVATION_TOKENS:
        return bounded
    return {
        "field_count": len(value),
        "sha256": hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest(),
        "truncated": True,
    }


def _audit_value_metadata(value: Any) -> dict[str, Any]:
    serialized = _canonical_json(value)
    return {
        "type": type(value).__name__,
        "length": len(serialized),
        "sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
    }


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _replace_cursor_values_with_hashes(original: Any, redacted: Any) -> Any:
    if isinstance(original, dict) and isinstance(redacted, dict):
        for key, original_value in original.items():
            if key in {"cursor", "next_cursor"} and isinstance(original_value, str):
                redacted[key] = {
                    "sha256": hashlib.sha256(original_value.encode("utf-8")).hexdigest()
                }
                continue
            if key in redacted:
                redacted[key] = _replace_cursor_values_with_hashes(
                    original_value,
                    redacted[key],
                )
        return redacted
    if isinstance(original, list) and isinstance(redacted, list):
        return [
            _replace_cursor_values_with_hashes(original_item, redacted_item)
            for original_item, redacted_item in zip(original, redacted, strict=False)
        ]
    return redacted


def _bot_input_schema(definition) -> dict[str, Any]:
    schema = deepcopy(definition.bot_input_schema) if definition.bot_input_schema else definition.input_json_schema()
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, value in definition.safe_default_input.items():
            if value is None:
                continue
            if name in properties and isinstance(properties[name], dict):
                properties[name].setdefault("default", deepcopy(value))
    if not isinstance(properties, dict):
        return schema
    allowed = set(definition.bot_input_fields) if definition.bot_input_fields else None
    visible = {
        name: value
        for name, value in properties.items()
        if (allowed is None or name in allowed) and not _is_hidden_bot_input(name)
    }
    schema["properties"] = visible
    schema["additionalProperties"] = False
    required = [name for name in schema.get("required") or [] if name in visible]
    if required:
        schema["required"] = required
    else:
        schema.pop("required", None)
    return schema


def _is_hidden_bot_input(name: str) -> bool:
    return name in _BOT_HIDDEN_INPUT_NAMES or name.endswith(_BOT_HIDDEN_INPUT_SUFFIXES)


def _agent_examples(examples: tuple[dict[str, Any], ...], visible_fields: set[str]) -> list[dict[str, Any]]:
    for example in examples:
        payload = example.get("input", example)
        visible = {key: deepcopy(value) for key, value in payload.items() if key in visible_fields}
        if visible and set(visible) != {"config_key"}:
            return [{"input": visible}]
    return []


def _agent_output_contract(output_contract: dict[str, Any]) -> dict[str, Any]:
    # Only a catalog hint. Execution and observation admission resolve the full
    # contract from AgentTool, independently of this model-facing projection.
    compact = {key: output_contract[key] for key in ("schema_version", "primary_rows") if key in output_contract}
    fields = (
        output_contract.get("fact_fields")
        or output_contract.get("model_value_fields")
        or output_contract.get("model_preview_fields")
        or []
    )
    if fields:
        compact["fact_fields"] = list(dict.fromkeys(field.split(".", 1)[0].removesuffix("[]") for field in fields))
    return compact


def _agent_description(description: str, output_contract: dict[str, Any]) -> str:
    parts = [str(description).strip()]
    if output_contract.get("primary_rows"):
        parts.append(f"Returns primary collection `{output_contract['primary_rows']}`.")
    if output_contract.get("source_label"):
        parts.append(f"Source: {output_contract['source_label']}.")
    return " ".join(part for part in parts if part)


def _tool_error(tool_name: str, code: str, message: str) -> dict[str, Any]:
    return {
        "tool_name": tool_name,
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "hint": "Choose an allowed pure-read tool and retry with arguments matching its schema.",
        },
    }


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


__all__ = [
    "available_read_tools",
    "is_active_bot_read_tool",
    "audit_tool_input",
    "bounded_failed_observation",
    "bounded_narrowing_observation",
    "build_tool_payload",
    "call_read_tool",
    "compact_observation",
    "conservative_json_tokens",
    "redact_model_observation",
    "audit_tool_event_payload",
    "tool_descriptions",
]


def _assignment_period_overview(response: dict[str, Any]) -> dict[str, Any]:
    """Keep owner-computed totals when verbose batch evidence cannot fit the wire.

    This is a viewing projection: only metadata lists become counts, never
    financial values. No narrowed subset is summed to reconstruct a total.
    """
    data = response["data"]
    query = data.get("query") or {}
    rows = data.get("rows") or []
    compact = {
        key: data[key] for key in (
            "schema_version", "action", "query", "summary", "row_count", "matched_count",
            "coverage", "freshness", "warnings",
        ) if key in data
    }
    compact["source"] = {k: v for k, v in (data.get("source") or {}).items() if k != "intake"}
    compact["accounts"] = [
        {k: account[k] for k in ("account", "summary") if k in account}
        for account in data.get("accounts") or [] if isinstance(account, dict)
    ]
    # Detail calls use the same economic cohort and narrower account/symbol.
    # Requested end is exclusive midnight in Shanghai, before clipping to now.
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    detail_query = {"action": "assigned-stock"}
    zone = ZoneInfo("Asia/Shanghai")
    start, end = query.get("start_at_ms"), query.get("requested_end_exclusive_at_ms")
    if type(start) is int and type(end) is int:
        detail_query.update({
            "assignment_start_date": datetime.fromtimestamp(start / 1000, zone).date().isoformat(),
            "assignment_end_date": (datetime.fromtimestamp(end / 1000, zone).date() - timedelta(days=1)).isoformat(),
        })
    batch_index = [{key: row[key] for key in ("stock_lot_id", "account", "symbol") if key in row}
                   for row in rows[:64] if isinstance(row, dict)]
    if batch_index:
        detail_query.update(batch_index[0])
    compact["batch_index"] = batch_index
    compact["batch_index_coverage"] = {
        "status": "complete" if len(batch_index) == len(rows) else "partial",
        "total_count": len(rows), "returned_count": len(batch_index), "omitted_count": len(rows) - len(batch_index),
    }
    compact["detail_projection"] = {
        "status": "omitted_for_response_budget", "summary_complete": True,
        "returned_count": 0, "omitted_count": len(rows),
        "omitted_fields": ["rows", "assigned_stock_lots", "accounts.symbols", "sale_rows", "scope_review_details", "intake_details"],
        "detail_query": detail_query,
        "narrow_by": ["account", "symbol", "stock_lot_id"],
        "instruction": "Totals are the complete owner summary; details omitted. Narrow only to inspect batches; never re-sum narrowed results as the total.",
    }
    projected = {**response, "data": compact}
    if conservative_json_tokens(projected) <= MAX_NATIVE_OBSERVATION_TOKENS:
        return projected

    def count_indexes(value: Any) -> Any:
        if isinstance(value, list):
            return [count_indexes(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key in {"included_lot_ids", "provisional_lot_ids", "omitted_lot_ids"} and isinstance(item, list):
                result[key.removesuffix("_lot_ids") + "_lot_count"] = len(item)
            elif key == "omitted_reasons" and isinstance(item, dict):
                result["omitted_reason_codes"] = sorted({str(reason) for reasons in item.values() for reason in reasons})
            else:
                result[key] = count_indexes(item)
        return result

    projected["data"]["summary"] = count_indexes(compact.get("summary"))
    projected["data"]["accounts"] = count_indexes(compact.get("accounts"))
    projected["data"]["detail_projection"]["summary_indexes"] = "summary lot ID lists omitted; exact counts and distinct reason codes retained"
    while compact["batch_index"] and conservative_json_tokens(projected) > MAX_NATIVE_OBSERVATION_TOKENS:
        compact["batch_index"].pop()
        returned = len(compact["batch_index"])
        compact["batch_index_coverage"].update(
            status="partial", returned_count=returned, omitted_count=len(rows) - returned,
        )
    return projected


def _evaluation_model_rows(rows):
    """Keep cross-view links without exposing trade IDs embedded in lot and fact names."""
    def reference(identity):
        if not isinstance(identity, str) or not identity:
            return identity
        return "ref_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]

    for row in rows:
        if not isinstance(row, dict):
            continue
        item = {**row}
        for key in row:
            if key.endswith("_event_id") or key in {"stock_lot_id", "fact_id"}:
                item[key] = reference(row[key])
        if "stock_lot_ids" in row:
            item["stock_lot_ids"] = [reference(identity) for identity in row["stock_lot_ids"]]
        if "sales" in row:
            item["sales"] = [{**sale, "stock_event_id": reference(sale["stock_event_id"])} for sale in row["sales"]]
        yield item


def model_observation(tool_name: str, response: dict[str, Any]) -> dict[str, Any]:
    """Pass source-owned data once, redacted and bounded; never expire successful reads."""
    if tool_name == "option_performance_report" and isinstance(response, dict):
        report = response.get("data")
        if isinstance(report, dict) and report.get("basis") == "evaluation" and isinstance(report.get("rows"), list):
            response = {**response, "data": {**report, "rows": list(_evaluation_model_rows(report["rows"]))}}
    clean = _without_model_provenance(redact_value(response))
    if not isinstance(clean, dict):
        return {"ok": False, "tool_name": tool_name, "error": {"code": "INVALID_RESULT"}}
    data = clean.get("data")
    if clean.get("ok") is True and isinstance(data, dict):
        # Canonical continuation tokens are opaque protocol values, not body text.
        original_data = response["data"]
        for source, target in ((original_data, data), (original_data.get("pagination"), data.get("pagination"))):
            if isinstance(source, dict) and isinstance(target, dict):
                cursor = source.get("next_cursor")
                if isinstance(cursor, str):
                    target["next_cursor"] = cursor
    if tool_name == "runtime_runs" and isinstance(data, dict):
        for row in data.get("runs") or ():
            if not isinstance(row, dict):
                continue
            row.setdefault("outcomes", {
                "usable_scan_result": None,
                "pipeline_completed_successfully": row.get("ran_pipeline"),
            })
            row.pop("scanned", None)
            row.pop("ran_pipeline", None)
            row.pop("terminal", None)
    if tool_name == "project_files" and isinstance(data, dict) and data.get("action") == "read":
        start = (data.get("body_range") or {}).get("start_line")
        if type(start) is int and isinstance(data.get("text"), str):
            data["text"] = "\n".join(f"{start + offset}|{line}" for offset, line in enumerate(data["text"].split("\n")))
            data["text_format"] = "line_numbered"
    if (tool_name == "option_positions_read" and isinstance(data, dict)
            and data.get("schema_version") == "option_positions_read.assignment_period.v2"
            and conservative_json_tokens(clean) > MAX_NATIVE_OBSERVATION_TOKENS):
        clean = _assignment_period_overview(clean)
    if conservative_json_tokens(clean) > MAX_NATIVE_OBSERVATION_TOKENS:
        data = clean.get("data") if isinstance(clean.get("data"), dict) else {}
        return {"ok": False, "tool_name": tool_name, "status": "needs_narrowing",
                "error": {"code": "NEEDS_NARROWING", "message": "Result exceeds this response budget; request a smaller page or source range. No complete result was read."},
                "source": data.get("source"), "scope": data.get("scope"),
                "coverage": {"status": "partial"}}
    return {**clean, "tool_name": tool_name}


def _without_model_provenance(value: Any) -> Any:
    """Opaque digests are useful for Host validation, not for causal analysis."""
    if isinstance(value, dict):
        return {
            key: _without_model_provenance(item)
            for key, item in value.items()
            if key not in {"revision", "content_hash", "config_revision", "source_hash", "ledger_input_hash"}
        }
    if isinstance(value, list):
        return [_without_model_provenance(item) for item in value]
    return value
