from __future__ import annotations

import hashlib
import json
import os
import shlex
from copy import deepcopy
from datetime import datetime, timezone
from difflib import get_close_matches
from pathlib import Path
from typing import Any

import yaml

from domain.domain.strategy_vocab import STRATEGY_COVERED_CALL
from domain.domain.symbol_identity import resolve_underlier_alias, symbol_market
from src.application.agent_tool_contracts import AgentToolError
from src.application.account_config import normalize_account_label
from src.application.bot.control.llm_model_profiles import resolve_authoring_bot_config
from src.application.config_primitives import (
    GENERATED_KEY,
    GENERATED_SCHEMA_VERSION,
    config_key_parts as _key_parts,
    config_path_get as _path_get,
    deep_merge_config as _deep_merge,
    file_sha256 as _file_sha256,
    normalize_config_market as _normalize_market,
    path_for_metadata as _path_for_metadata,
    resolve_config_path as _resolve_path,
)
from src.application.config_validator import (
    OPENING_STRATEGY_ALLOWED_FIELDS,
    CLOSE_ADVICE_ALLOWED_FIELDS,
    validate_bot_config,
    validate_config,
    warn,
)
from src.application.config_defaults import (
    DEFAULT_CONFIG_REF,
    default_config,
    default_config_sha256,
)
from src.application.layered_config import (
    build_layered_runtime_config_from_user_config,
    default_system_config_path,
)
from src.application.runtime_config_paths import read_json_object_or_empty, write_json_atomic
from src.application.runtime_paths import resolve_runtime_root
from src.application.portfolio_management import (
    normalize_portfolio_management_config,
)
from src.application.wheel.config import (
    WHEEL_ACTIVATION_DESCRIPTOR_FIELDS,
    WHEEL_LEGACY_POLICY_FIELDS,
    WHEEL_POLICY_FIELDS,
    materialize_wheel_config,
)


RESOLVED_KEY = "_resolved"
YAML_MARKET_USER_FINGERPRINT_KIND = "yaml-market-user-v1"

PASSTHROUGH_KEYS = {
    "channels",
    "market_data",
    "alert_policy",
    "close_advice",
    "notifications",
    "option_positions",
    "outputs",
    "portfolio",
    "project_guard",
    "runtime",
    "schedule",
    "symbol_defaults",
    "templates",
    "watchdog",
}
BOT_AUTHORING_KEYS = {"bot", "inbound"}
TRADE_INTAKE_AUTHORING_KEYS = {
    "holdings_sync",
    "settlement_observation",
}
ROOT_KEYS = {
    "macro_events",
    "accounts",
    "features",
    "markets",
    "portfolio_management",
    "trade_intake",
    *PASSTHROUGH_KEYS,
    *BOT_AUTHORING_KEYS,
}
MARKET_KEYS = {"accounts", "features", "overrides", "symbols", *PASSTHROUGH_KEYS} - {"channels"}
WRITE_GATE_KEYS = {"write_gates", "write_permissions", "writes", "feishu_write", "feishu_writes"}
COVERED_CALL_AUTHORING_KEY = "covered_call"
SELL_CALL_LEGACY_AUTHORING_KEY = STRATEGY_COVERED_CALL
COMBO_YIELD_AUTHORING_KEY = "combo_yield"
COMBO_YIELD_RETIRED_AUTHORING_KEY = "yield_enhancement"
OPENING_STRATEGY_AUTHORING_FIELDS = OPENING_STRATEGY_ALLOWED_FIELDS | {"dte", "strike"}
WHEEL_AUTHORING_FIELDS = {
    "overrides",
    "accounts",
    "min_delta",
    "call",
    "put",
    "activation_by_account",
    *WHEEL_LEGACY_POLICY_FIELDS,
}
WHEEL_SIDE_AUTHORING_FIELDS = {*WHEEL_POLICY_FIELDS, "dte"}
SYMBOL_OVERRIDE_AUTHORING_FIELDS = {
    "broker", "accounts", "fetch", "use", "sell_put", "covered_call", "sell_call",
    "symbol", "yield_enhancement", "rebound_combo",
}


def default_yaml_config_path(*, repo_root: Path) -> Path:
    runtime = resolve_runtime_root(repo_root=repo_root)
    return (runtime.runtime_root / "config.yaml").resolve()


def resolve_yaml_config_path(raw: str | Path | None, *, repo_root: Path) -> Path:
    if raw is not None and str(raw).strip():
        return _resolve_path(raw, default=repo_root / "config.yaml")
    return default_yaml_config_path(repo_root=repo_root)


def default_yaml_output_config_path(*, repo_root: Path, market: str, runtime_root: str | Path | None = None) -> Path:
    runtime = resolve_runtime_root(repo_root=repo_root, runtime_root=runtime_root)
    return (runtime.runtime_root / f"config.{market}.json").resolve()


def default_yaml_bot_config_path(*, repo_root: Path, runtime_root: str | Path | None = None) -> Path:
    runtime = resolve_runtime_root(repo_root=repo_root, runtime_root=runtime_root)
    return (runtime.runtime_root / "resolved" / "config.bot.json").resolve()


def _system_defaults(system_cfg: dict[str, Any]) -> dict[str, Any]:
    defaults = system_cfg.get("defaults")
    return deepcopy(defaults) if isinstance(defaults, dict) else deepcopy(system_cfg)


def load_yaml_config_file(path: str | Path) -> dict[str, Any]:
    return _load_yaml_config_snapshot(path)[0]


def _load_yaml_config_snapshot(path: str | Path) -> tuple[dict[str, Any], str]:
    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"config.yaml not found: {config_path}",
            hint="Create config.yaml from configs/examples/config.yaml.example, or pass --config-yaml explicitly.",
        )

    source_bytes = config_path.read_bytes()
    text = source_bytes.decode("utf-8")
    for line_no, line in enumerate(text.splitlines(), start=1):
        if "\t" in line:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"config.yaml must use spaces, not tabs: {config_path}:{line_no}",
                hint="Use 2-space indentation. YAML tabs are rejected to keep diffs and parser behavior predictable.",
                details={"line": line_no},
            )

    try:
        payload = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        details: dict[str, Any] = {"error": str(exc)}
        location = str(config_path)
        if mark is not None:
            line = int(getattr(mark, "line", 0)) + 1
            column = int(getattr(mark, "column", 0)) + 1
            details.update({"line": line, "column": column})
            location = f"{config_path}:{line}:{column}"
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"failed to parse config.yaml: {location}",
            details=details,
            hint="Fix the YAML syntax first. Use 2 spaces per level and quote symbols like 0700.HK if needed.",
        ) from exc

    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"config.yaml must be a YAML object: {config_path}")
    return payload, hashlib.sha256(source_bytes).hexdigest()


def _reject_unknown_keys(data: dict[str, Any], *, allowed: set[str], path: str) -> None:
    for raw_key in data:
        if not isinstance(raw_key, str) or not raw_key or raw_key != raw_key.strip():
            allowed_text = ", ".join(sorted(allowed))
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{raw_key!r} is not supported in config.yaml",
                hint=f"Use one of: {allowed_text}",
            )
        key = raw_key
        if key == "ai_decision_advice" and path in {"config.yaml", "markets.us", "markets.hk"}:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.ai_decision_advice is retired and must be removed",
            )
        if key in WRITE_GATE_KEYS:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{key} is not a config.yaml field",
                hint="Write permissions belong in options-monitor.env and still require command-level apply/confirm.",
            )
        if key not in allowed:
            allowed_text = ", ".join(sorted(allowed))
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{key} is not supported in config.yaml",
                hint=f"Use one of: {allowed_text}",
            )


def _normalize_account_label(raw: Any, *, path: str) -> str:
    try:
        return normalize_account_label(raw)
    except ValueError as exc:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"{path} is not a valid account label: {exc}",
        ) from exc


def _normalize_symbol(raw: Any, *, path: str) -> str:
    symbol = str(raw or "").strip().upper()
    if not symbol:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be a non-empty symbol")
    return resolve_underlier_alias(symbol)


def _normalize_account_setting(raw: Any, *, account: str, path: str) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
    item = deepcopy(raw)

    shorthand_account_id = str(item.pop("futu_account_id", "") or "").strip()
    if shorthand_account_id:
        futu = item.get("futu")
        if futu is None:
            futu = {}
        if not isinstance(futu, dict):
            raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.futu must be an object")
        existing = str(futu.get("account_id") or "").strip()
        if existing and existing != shorthand_account_id:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.futu_account_id conflicts with {path}.futu.account_id",
            )
        futu = dict(futu)
        futu["account_id"] = shorthand_account_id
        item["futu"] = futu

    if "holdings_account" in item:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.holdings_account is retired")
    item["type"] = str(item.get("type") or "futu").strip().lower()
    if item["type"] == "longbridge":
        from src.application.account_config import normalize_longbridge_account_settings
        try:
            item["longbridge"] = normalize_longbridge_account_settings(item.get("longbridge"))
        except ValueError as exc:
            raise AgentToolError(code="CONFIG_ERROR", message=f"{path}: {exc}") from exc
    return item


def _normalize_account_defs(raw_accounts: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw_accounts, dict):
        raise AgentToolError(code="CONFIG_ERROR", message="accounts must be an object keyed by account label")
    out: dict[str, dict[str, Any]] = {}
    for raw_account, raw_cfg in raw_accounts.items():
        account = _normalize_account_label(raw_account, path="accounts.<key>")
        if account in out:
            raise AgentToolError(code="CONFIG_ERROR", message=f"duplicate account after normalization: {account}")
        out[account] = _normalize_account_setting(raw_cfg, account=account, path=f"accounts.{account}")
    return out


def _normalize_market_accounts(raw_accounts: Any, *, path: str) -> list[str]:
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be a non-empty list")
    out: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_accounts):
        account = _normalize_account_label(raw, path=f"{path}[{index}]")
        if account in seen:
            raise AgentToolError(code="CONFIG_ERROR", message=f"duplicate account in {path}: {account}")
        seen.add(account)
        out.append(account)
    return out


def _normalize_symbols(raw_symbols: Any, *, path: str, market: str) -> list[str]:
    if not isinstance(raw_symbols, list) or not raw_symbols:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be a non-empty list of symbol strings")
    out: list[str] = []
    seen: dict[str, str] = {}
    for index, raw in enumerate(raw_symbols):
        if not isinstance(raw, str):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}[{index}] must be a symbol string",
                hint="Keep symbols as a string list and put per-symbol settings under markets.<market>.overrides.",
            )
        symbol = _normalize_symbol(raw, path=f"{path}[{index}]")
        _ensure_symbol_market(symbol, market=market, path=f"{path}[{index}]")
        if symbol in seen:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"duplicate symbol in {path}: {seen[symbol]!r} and {raw!r} resolve to {symbol}",
            )
        seen[symbol] = raw
        out.append(symbol)
    return out


def _ensure_symbol_market(symbol: str, *, market: str, path: str) -> None:
    actual_market = str(symbol_market(symbol) or "").strip().lower()
    expected_market = _normalize_market(market)
    if actual_market and actual_market != expected_market:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=(
                f"{path} resolves to {actual_market.upper()} but is configured under "
                f"markets.{expected_market}"
            ),
            hint=f"Move {symbol} to markets.{actual_market}.symbols.",
        )


def _apply_range_shorthand(item: dict[str, Any], *, key: str, min_key: str, max_key: str, path: str) -> None:
    if key not in item:
        return
    raw = item.pop(key)
    if not isinstance(raw, list) or len(raw) != 2:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.{key} must be a two-item list")
    item[min_key] = raw[0]
    item[max_key] = raw[1]


def _reject_unknown_authoring_keys(raw: dict[str, Any], *, allowed: set[str], path: str) -> None:
    unknown = sorted(str(key) for key in raw if str(key) not in allowed)
    if not unknown:
        return
    suggestions: list[str] = []
    choices = sorted(allowed)
    for key in unknown:
        match = get_close_matches(key, choices, n=1, cutoff=0.6)
        if match:
            suggestions.append(f"{key}->{match[0]}")
    hint = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
    raise AgentToolError(
        code="CONFIG_ERROR",
        message=f"{path} contains unsupported keys: {', '.join(unknown)}{hint}",
    )


def _normalize_strategy(
    raw: Any,
    *,
    path: str,
    allow_ranges: bool = True,
    allowed_keys: set[str] | None = None,
) -> dict[str, Any]:
    if isinstance(raw, bool):
        return {"enabled": raw}
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object or boolean")
    if allowed_keys is not None:
        _reject_unknown_authoring_keys(raw, allowed=allowed_keys, path=path)
    out = deepcopy(raw)
    if allow_ranges:
        _apply_range_shorthand(out, key="dte", min_key="min_dte", max_key="max_dte", path=path)
        _apply_range_shorthand(out, key="strike", min_key="min_strike", max_key="max_strike", path=path)
    return out


def _normalize_close_advice(raw: Any, *, path: str) -> dict[str, Any]:
    out = _normalize_strategy(raw, path=path, allow_ranges=False, allowed_keys=CLOSE_ADVICE_ALLOWED_FIELDS)
    if out.get("policy_version", "v4") not in ("v3", "v4"):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.policy_version must be v3 or v4")
    if "enabled" in out and not isinstance(out["enabled"], bool):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.enabled must be a boolean")
    return out


def _reject_retired_combo_yield(*, path: str) -> None:
    raise AgentToolError(
        code="CONFIG_ERROR",
        message=f"{path} has been retired; remove it explicitly from config.yaml",
    )


def _normalize_wheel_activation_by_account(raw: Any, *, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
    out: dict[str, Any] = {}
    for raw_account, raw_descriptor in raw.items():
        account = _normalize_account_label(raw_account, path=f"{path}.<account>")
        if account in out:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path} contains duplicate account after normalization: {account}",
            )
        if not isinstance(raw_descriptor, dict):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{account} must be an object",
            )
        _reject_unknown_authoring_keys(
            raw_descriptor,
            allowed=set(WHEEL_ACTIVATION_DESCRIPTOR_FIELDS),
            path=f"{path}.{account}",
        )
        out[account] = deepcopy(raw_descriptor)
    return out


def _normalize_wheel(raw: Any, *, path: str, market: str | None = None) -> dict[str, Any]:
    out = _normalize_strategy(
        raw,
        path=path,
        allow_ranges=False,
        allowed_keys=WHEEL_AUTHORING_FIELDS,
    )
    for side in ("call", "put"):
        if side in out:
            out[side] = _normalize_strategy(
                out[side],
                path=f"{path}.{side}",
                allow_ranges=True,
                allowed_keys=WHEEL_SIDE_AUTHORING_FIELDS,
            )
    if "activation_by_account" in out:
        out["activation_by_account"] = _normalize_wheel_activation_by_account(
            out["activation_by_account"],
            path=f"{path}.activation_by_account",
        )
    if "overrides" in out:
        from domain.domain.wheel.config import normalize_wheel_overrides
        blocks = out["overrides"]
        if not isinstance(blocks, dict):
            raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.overrides must be an object")
        blocks = deepcopy(blocks)
        for symbol, block in blocks.items():
            if not isinstance(symbol, str) or not isinstance(block, dict):
                raise AgentToolError(code="CONFIG_ERROR", message="Wheel override requires string symbol and object")
            for side, fields in block.items():
                if not isinstance(fields, dict):
                    raise AgentToolError(code="CONFIG_ERROR", message="Wheel override direction must be an object")
                if "dte" in fields:
                    if "min_dte" in fields or "max_dte" in fields:
                        raise AgentToolError(code="CONFIG_ERROR", message="Wheel override dte conflicts with explicit bounds")
                    _apply_range_shorthand(fields, key="dte", min_key="min_dte", max_key="max_dte", path=path)
        try:
            out["overrides"] = normalize_wheel_overrides(blocks, market=market)
        except ValueError as exc:
            raise AgentToolError(code="CONFIG_ERROR", message=str(exc)) from exc
    try:
        return materialize_wheel_config(out)
    except ValueError as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}: {exc}") from exc


def _canonical_strategy_authoring_key(raw_key: Any) -> str:
    key = str(raw_key or "").strip()
    if key == COVERED_CALL_AUTHORING_KEY:
        return SELL_CALL_LEGACY_AUTHORING_KEY
    if key == COMBO_YIELD_RETIRED_AUTHORING_KEY:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"{key} has been retired",
        )
    return key


def _runtime_key_parts_for_yaml_authoring(parts: list[str]) -> list[str]:
    return [_canonical_strategy_authoring_key(part) for part in parts]


def _normalize_strategy_authoring_container(
    raw: dict[str, Any],
    *,
    path: str,
    normalize_strategy_values: bool,
    allow_ranges: bool = True,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw_key, raw_value in raw.items():
        key = str(raw_key or "").strip()
        canonical_key = _canonical_strategy_authoring_key(key)
        if canonical_key == SELL_CALL_LEGACY_AUTHORING_KEY and canonical_key in out:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path} cannot define both {COVERED_CALL_AUTHORING_KEY} and {SELL_CALL_LEGACY_AUTHORING_KEY}",
                hint="Use covered_call in config.yaml; sell_call is kept as the generated runtime/internal key.",
            )
        if normalize_strategy_values and canonical_key in {"sell_put", SELL_CALL_LEGACY_AUTHORING_KEY}:
            out[canonical_key] = _normalize_strategy(
                raw_value,
                path=f"{path}.{key}",
                allow_ranges=allow_ranges,
                allowed_keys=OPENING_STRATEGY_AUTHORING_FIELDS,
            )
        elif canonical_key == COMBO_YIELD_AUTHORING_KEY:
            _reject_retired_combo_yield(path=f"{path}.{key}")
        else:
            out[canonical_key] = deepcopy(raw_value)
    return out


def _normalize_symbol_override(raw: Any, *, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
    if COMBO_YIELD_AUTHORING_KEY in raw:
        _reject_retired_combo_yield(path=f"{path}.{COMBO_YIELD_AUTHORING_KEY}")
    _reject_unknown_authoring_keys(raw, allowed=SYMBOL_OVERRIDE_AUTHORING_FIELDS, path=path)
    out: dict[str, Any] = {}
    for raw_key, raw_value in raw.items():
        key = str(raw_key or "").strip()
        canonical_key = _canonical_strategy_authoring_key(key)
        if key == "symbol":
            raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.symbol is derived from the overrides key")
        if canonical_key == SELL_CALL_LEGACY_AUTHORING_KEY and canonical_key in out:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path} cannot define both {COVERED_CALL_AUTHORING_KEY} and {SELL_CALL_LEGACY_AUTHORING_KEY}",
                hint="Use covered_call in config.yaml; sell_call is kept as the generated runtime/internal key.",
            )
        if canonical_key in {"sell_put", SELL_CALL_LEGACY_AUTHORING_KEY}:
            out[canonical_key] = _normalize_strategy(
                raw_value,
                path=f"{path}.{key}",
                allow_ranges=True,
                allowed_keys=OPENING_STRATEGY_AUTHORING_FIELDS,
            )
        else:
            out[key] = deepcopy(raw_value)
    return out


def _normalize_features(raw: Any, *, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
    out: dict[str, Any] = {}
    for raw_key, raw_value in raw.items():
        key = str(raw_key or "").strip()
        if key == "wheel":
            if not path.startswith("markets."):
                raise AgentToolError(
                    code="CONFIG_ERROR",
                    message=f"{path}.wheel is only supported under markets.<market>.features",
                )
            out["wheel"] = _normalize_wheel(raw_value, path=f"{path}.wheel", market=path.split(".")[1])
            continue
        if key == "close_advice":
            close_advice = _normalize_close_advice(raw_value, path=f"{path}.close_advice")
            out["close_advice"] = close_advice
            continue
        if key == COMBO_YIELD_AUTHORING_KEY:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{key} has been retired",
            )
        if "write" in key or key in WRITE_GATE_KEYS:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.{key} is not a config.yaml feature",
                hint="Write permissions belong in options-monitor.env and still require command-level apply/confirm.",
            )
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path}.{key} is not a supported feature")
    return out


def _normalize_trade_intake_authoring(
    raw: Any,
    *,
    path: str,
) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
    if "combo_reconciliation" in raw:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"{path}.combo_reconciliation has been retired; remove it explicitly from config.yaml",
        )
    _reject_unknown_keys(raw, allowed=TRADE_INTAKE_AUTHORING_KEYS, path=path)
    out: dict[str, Any] = {}
    if "settlement_observation" in raw:
        settlement_observation = raw.get("settlement_observation")
        if not isinstance(settlement_observation, dict):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=(
                    f"{path}.settlement_observation must be an object"
                ),
            )
        _reject_unknown_keys(
            settlement_observation,
            allowed={"enabled"},
            path=f"{path}.settlement_observation",
        )
        enabled = settlement_observation.get("enabled", True)
        if not isinstance(enabled, bool):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=(
                    f"{path}.settlement_observation.enabled must be a boolean"
                ),
            )
        out["settlement_observation"] = {"enabled": enabled}
    if "holdings_sync" in raw:
        holdings_sync = raw.get("holdings_sync")
        if not isinstance(holdings_sync, dict):
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"{path}.holdings_sync must be an object",
            )
        out["holdings_sync"] = deepcopy(holdings_sync)
    return out


def _normalize_templates_authoring_keys(raw: Any, *, path: str) -> Any:
    if not isinstance(raw, dict):
        if isinstance(raw, (str, int, float, bool, type(None))):
            return raw
        return deepcopy(raw)
    out: dict[str, Any] = {}
    for raw_profile, raw_profile_cfg in raw.items():
        profile = str(raw_profile or "").strip()
        if isinstance(raw_profile_cfg, dict):
            out[raw_profile] = _normalize_strategy_authoring_container(
                raw_profile_cfg,
                path=f"{path}.{profile}",
                normalize_strategy_values=True,
                allow_ranges=True,
            )
        else:
            out[raw_profile] = deepcopy(raw_profile_cfg)
    return out


def _normalize_passthrough_authoring_value(*, key: str, value: Any, path: str) -> Any:
    if key == "close_advice" and isinstance(value, dict):
        return _normalize_close_advice(value, path=path)
    if key == "templates":
        return _normalize_templates_authoring_keys(value, path=path)
    if key == "symbol_defaults":
        if not isinstance(value, dict):
            return deepcopy(value)
        return _normalize_strategy_authoring_container(
            value,
            path=path,
            normalize_strategy_values=True,
            allow_ranges=True,
        )
    if key == "alert_policy":
        if not isinstance(value, dict):
            return deepcopy(value)
        return _normalize_strategy_authoring_container(
            value,
            path=path,
            normalize_strategy_values=False,
        )
    return deepcopy(value)


def runtime_strategy_keys_to_yaml_authoring(raw: Any) -> Any:
    if isinstance(raw, dict):
        out: dict[Any, Any] = {}
        for raw_key, raw_value in raw.items():
            key = str(raw_key or "").strip()
            if key == SELL_CALL_LEGACY_AUTHORING_KEY:
                yaml_key: Any = COVERED_CALL_AUTHORING_KEY
            elif key in {COMBO_YIELD_AUTHORING_KEY, COMBO_YIELD_RETIRED_AUTHORING_KEY}:
                raise AgentToolError(
                    code="CONFIG_ERROR",
                    message=f"{key} has been retired",
                )
            else:
                yaml_key = raw_key
            if yaml_key in out:
                raise AgentToolError(
                    code="CONFIG_ERROR",
                    message=f"cannot convert duplicate YAML authoring key: {yaml_key}",
                    hint="Keep only the canonical authoring key in config.yaml.",
                )
            out[yaml_key] = runtime_strategy_keys_to_yaml_authoring(raw_value)
        return out
    if isinstance(raw, list):
        return [runtime_strategy_keys_to_yaml_authoring(item) for item in raw]
    if isinstance(raw, (str, int, float, bool, type(None))):
        return raw
    return deepcopy(raw)


def _copy_passthrough(data: dict[str, Any], *, path: str) -> dict[str, Any]:
    return {
        key: _normalize_passthrough_authoring_value(key=key, value=data[key], path=f"{path}.{key}")
        for key in PASSTHROUGH_KEYS
        if key in data
    }


def yaml_to_market_user_config(raw_cfg: dict[str, Any], *, market: str) -> dict[str, Any]:
    normalized_market = _normalize_market(market)
    _reject_unknown_keys(raw_cfg, allowed=ROOT_KEYS, path="config.yaml")

    account_defs = _normalize_account_defs(raw_cfg.get("accounts"))
    markets = raw_cfg.get("markets")
    if not isinstance(markets, dict):
        raise AgentToolError(code="CONFIG_ERROR", message="markets must be an object keyed by market")
    for name, settings in markets.items():
        market_runtime = settings.get("runtime") if isinstance(settings, dict) else None
        if isinstance(market_runtime, dict) and "upgrade_keep_venvs" in market_runtime:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"markets.{name}.runtime.upgrade_keep_venvs must be configured globally at runtime.upgrade_keep_venvs",
            )
    market_cfg = markets.get(normalized_market)
    if market_cfg is None:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"markets.{normalized_market} is required",
            hint="Market is explicit; YAML config never falls back to us or hk.",
        )
    if not isinstance(market_cfg, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{normalized_market} must be an object")
    _reject_unknown_keys(market_cfg, allowed=MARKET_KEYS, path=f"markets.{normalized_market}")
    market_portfolio = market_cfg.get("portfolio")
    if isinstance(market_portfolio, dict) and "holdings" in market_portfolio:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"markets.{normalized_market}.portfolio.holdings must be configured globally",
        )

    accounts = _normalize_market_accounts(market_cfg.get("accounts"), path=f"markets.{normalized_market}.accounts")
    account_settings: dict[str, dict[str, Any]] = {}
    for account in accounts:
        if account not in account_defs:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"markets.{normalized_market}.accounts references undefined account: {account}",
                hint=f"Define accounts.{account} at the top level.",
            )
        account_settings[account] = deepcopy(account_defs[account])

    symbols = _normalize_symbols(
        market_cfg.get("symbols"),
        path=f"markets.{normalized_market}.symbols",
        market=normalized_market,
    )
    overrides_raw = market_cfg.get("overrides") or {}
    if not isinstance(overrides_raw, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{normalized_market}.overrides must be an object")

    overrides: dict[str, dict[str, Any]] = {}
    override_source_keys: dict[str, Any] = {}
    symbol_set = set(symbols)
    for raw_symbol, raw_override in overrides_raw.items():
        symbol = _normalize_symbol(raw_symbol, path=f"markets.{normalized_market}.overrides.<key>")
        _ensure_symbol_market(
            symbol,
            market=normalized_market,
            path=f"markets.{normalized_market}.overrides.{symbol}",
        )
        if symbol not in symbol_set:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"markets.{normalized_market}.overrides.{symbol} must also appear in symbols",
            )
        if symbol in override_source_keys:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=(
                    f"duplicate symbol in markets.{normalized_market}.overrides: "
                    f"{override_source_keys[symbol]!r} and {raw_symbol!r} resolve to {symbol}"
                ),
            )
        override_source_keys[symbol] = raw_symbol
        overrides[symbol] = _normalize_symbol_override(
            raw_override,
            path=f"markets.{normalized_market}.overrides.{symbol}",
        )

    runtime_symbols: list[dict[str, Any]] = []
    for symbol in symbols:
        item = {"symbol": symbol}
        item = _deep_merge(item, overrides.get(symbol, {}))
        runtime_symbols.append(item)

    out = _copy_passthrough(raw_cfg, path="config.yaml")
    if "macro_events" in raw_cfg:
        out["macro_events"] = deepcopy(raw_cfg["macro_events"])
    out = _deep_merge(out, _copy_passthrough(market_cfg, path=f"markets.{normalized_market}"))
    if "portfolio_management" in raw_cfg:
        out["portfolio_management"] = deepcopy(raw_cfg["portfolio_management"])
    if "trade_intake" in raw_cfg:
        out["trade_intake"] = _normalize_trade_intake_authoring(
            raw_cfg.get("trade_intake"),
            path="config.yaml.trade_intake",
        )
    out = _deep_merge(out, _normalize_features(raw_cfg.get("features"), path="features"))
    out = _deep_merge(out, _normalize_features(market_cfg.get("features"), path=f"markets.{normalized_market}.features"))
    out["accounts"] = accounts
    out["account_settings"] = account_settings
    out["symbols"] = runtime_symbols
    notifications = out.get("notifications")
    if isinstance(notifications, dict) and "routes" in notifications:
        from src.application.config_validator import validate_notification_routes_config

        validate_notification_routes_config({"accounts": list(account_defs)}, notifications)
        notifications["routes"] = [
            {**route, "accounts": [a for a in route["accounts"] if a in accounts]}
            for route in notifications["routes"] if any(a in accounts for a in route["accounts"])
        ]
    try:
        return normalize_portfolio_management_config(
            out,
            warning_fn=warn,
        )
    except ValueError as exc:
        raise AgentToolError(code="CONFIG_ERROR", message=str(exc)) from exc


def market_user_config_fingerprint(user_config: dict[str, Any], *, market: str) -> dict[str, str]:
    identity = {"kind": YAML_MARKET_USER_FINGERPRINT_KIND, "market": _normalize_market(market)}
    body = json.dumps(
        {**identity, "config": user_config},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return {**identity, "sha256": hashlib.sha256(body).hexdigest()}


def _yaml_rebuild_command(
    *, config_path: Path, market: str, system_path: Path | None = None, output_path: Path | None = None,
) -> str:
    command = [
        "./om",
        "config",
        "build",
        "--source",
        "yaml",
        "--market",
        market,
        "--config-yaml",
        str(config_path),
    ]
    if system_path is not None:
        command.extend(["--system-config", str(system_path)])
    if output_path is not None:
        command.extend(["--output", str(output_path)])
    return " ".join(shlex.quote(part) for part in command)


def _build_yaml_generated_metadata(
    *,
    repo_root: Path,
    market: str,
    yaml_path: Path,
    yaml_sha256: str,
    effective: dict[str, str],
    system_path: Path | None,
    system_ref: str,
    system_sha256: str,
    output_path: Path | None = None,
) -> dict[str, Any]:
    version_path = repo_root / "VERSION"
    version = version_path.read_text(encoding="utf-8").strip() if version_path.exists() else None
    if system_path is not None:
        system_source = {
            "role": "system",
            "loaded": True,
            "optional": False,
            "enabled": True,
            "path": _path_for_metadata(system_path, repo_root=repo_root),
            "sha256": _file_sha256(system_path),
        }
    else:
        system_source = {
            "role": "system",
            "loaded": True,
            "optional": False,
            "enabled": True,
            "inline": True,
            "ref": system_ref,
            "sha256": system_sha256,
        }
    return {
        "schema_version": GENERATED_SCHEMA_VERSION,
        "generator": "options-monitor",
        "source_format": "yaml",
        "version": version,
        "market": str(market),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sources": [
            system_source,
            {
                "role": "common_user",
                "loaded": False,
                "optional": True,
                "enabled": False,
            },
            {
                "role": "market_user",
                "loaded": True,
                "optional": False,
                "enabled": True,
                "path": _path_for_metadata(yaml_path, repo_root=repo_root),
                "sha256": yaml_sha256,
                "effective": effective,
            },
        ],
        "rebuild_command": _yaml_rebuild_command(
            config_path=yaml_path,
            market=market,
            system_path=system_path,
            output_path=output_path,
        ),
    }


def resolve_yaml_runtime_config(
    *,
    repo_root: Path,
    market: str,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    normalized_market = _normalize_market(market)
    yaml_path = resolve_yaml_config_path(config_path, repo_root=repo_root)
    explicit_system_path = bool(system_config_path is not None and str(system_config_path).strip())
    system_path = _resolve_path(system_config_path, default=default_system_config_path(repo_root=repo_root)) if explicit_system_path else None
    system_cfg = None if system_path is not None else default_config()
    system_ref = str(system_path) if system_path is not None else DEFAULT_CONFIG_REF
    system_sha256 = _file_sha256(system_path) if system_path is not None else default_config_sha256()
    raw_cfg, yaml_sha256 = _load_yaml_config_snapshot(yaml_path)
    user_cfg = yaml_to_market_user_config(raw_cfg, market=normalized_market)
    effective = market_user_config_fingerprint(user_cfg, market=normalized_market)
    cfg, meta = build_layered_runtime_config_from_user_config(
        repo_root=repo_root,
        market=normalized_market,
        user_config=user_cfg,
        common_user_config=None,
        system_config=system_cfg,
        system_config_ref=system_ref,
        system_config_path=system_path,
        common_user_config_ref=None,
        user_config_ref=str(yaml_path),
    )
    cfg[GENERATED_KEY] = _build_yaml_generated_metadata(
        repo_root=repo_root,
        market=normalized_market,
        yaml_path=yaml_path,
        yaml_sha256=yaml_sha256,
        effective=effective,
        system_path=system_path,
        system_ref=system_ref,
        system_sha256=system_sha256,
    )
    cfg[RESOLVED_KEY] = {
        "source_format": "yaml",
        "market": normalized_market,
        "config_yaml_path": _path_for_metadata(yaml_path, repo_root=repo_root),
        "config_yaml_sha256": yaml_sha256,
        "default_source": _path_for_metadata(system_path, repo_root=repo_root) if system_path is not None else system_ref,
        "default_sha256": system_sha256,
        "runtime_schema": "config-json-v1",
    }
    meta.update(
        {
            "source_format": "yaml",
            "config_yaml_path": str(yaml_path),
            "config_yaml_sha256": yaml_sha256,
            "system_config_path": str(system_path) if system_path is not None else system_ref,
            "system_config_ref": system_ref,
            "system_config_sha256": system_sha256,
        }
    )
    return cfg, meta


def _check_expected_yaml_source_sha256(
    *,
    yaml_path: Path,
    observed_sha256: str,
    expected_source_sha256: str | None,
    require_expected_source_sha256: bool,
    dry_run: bool,
    action_label: str,
) -> None:
    expected = str(expected_source_sha256 or "").strip()
    if not dry_run and require_expected_source_sha256 and not expected:
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message=f"{action_label} requires --expected-source-sha256 from preview in --json mode",
            details={"config_yaml_path": str(yaml_path)},
            hint="Run with --dry-run --json first, then pass --expected-source-sha256 with the observed config_yaml_sha256.",
        )
    if expected and expected != observed_sha256:
        raise AgentToolError(
            code="STALE_PREVIEW",
            message="config.yaml changed after preview; refusing to write a stale snapshot",
            details={
                "config_yaml_path": str(yaml_path),
                "expected_source_sha256": expected,
                "actual_source_sha256": observed_sha256,
            },
            hint="Re-run with --dry-run --json to read the current config_yaml_sha256 before writing.",
        )


def _ensure_snapshot_output_not_source(*, yaml_path: Path, output_path: Path, action_label: str) -> None:
    resolved_src = yaml_path.resolve()
    resolved_out = output_path.resolve()
    same = resolved_out == resolved_src
    if not same and resolved_src.exists() and resolved_out.exists():
        try:
            same = os.path.samefile(resolved_src, resolved_out)
        except OSError:
            same = False
    if same:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"{action_label} output path must not overwrite the authoritative config.yaml source",
            details={"config_yaml_path": str(resolved_src), "output_config_path": str(resolved_out)},
            hint="Choose a separate generated JSON snapshot path (e.g. config.<market>.json or resolved/config.bot.json).",
        )


def build_yaml_runtime_config_file(
    *,
    repo_root: Path,
    market: str,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
    output_config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
    dry_run: bool = False,
    expected_source_sha256: str | None = None,
    require_expected_source_sha256: bool = False,
) -> dict[str, Any]:
    normalized_market = _normalize_market(market)
    cfg, meta = resolve_yaml_runtime_config(
        repo_root=repo_root,
        market=normalized_market,
        config_path=config_path,
        system_config_path=system_config_path,
    )
    yaml_path = Path(meta["config_yaml_path"])
    _check_expected_yaml_source_sha256(
        yaml_path=yaml_path,
        observed_sha256=str(meta["config_yaml_sha256"]),
        expected_source_sha256=expected_source_sha256,
        require_expected_source_sha256=require_expected_source_sha256,
        dry_run=bool(dry_run),
        action_label="config build",
    )
    output_path = _resolve_path(
        output_config_path,
        default=default_yaml_output_config_path(
            repo_root=repo_root,
            market=normalized_market,
            runtime_root=runtime_root,
        ),
    )
    _ensure_snapshot_output_not_source(yaml_path=yaml_path, output_path=output_path, action_label="config build")
    cfg[GENERATED_KEY]["rebuild_command"] = _yaml_rebuild_command(
        config_path=yaml_path,
        market=normalized_market,
        system_path=Path(meta["system_config_path"]) if meta["system_config_ref"] != DEFAULT_CONFIG_REF else None,
        output_path=output_path,
    )

    # Advisory only. `config build` stays a pure file generator: it never reopens a window,
    # appends a binding, or touches the ledger, so it must not refuse here either.
    wheel_drift = _wheel_policy_drift(
        prior=read_json_object_or_empty(output_path), current=cfg, market=normalized_market
    )

    if not dry_run:
        if expected_source_sha256:
            _check_expected_yaml_source_sha256(
                yaml_path=yaml_path,
                observed_sha256=_file_sha256(yaml_path),
                expected_source_sha256=expected_source_sha256,
                require_expected_source_sha256=require_expected_source_sha256,
                dry_run=False,
                action_label="config build",
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(output_path, cfg)

    result = {
        "ok": True,
        **meta,
        "output_config_path": str(output_path),
        "dry_run": bool(dry_run),
        "write_applied": not bool(dry_run),
    }
    # A clean build keeps its existing payload shape: the drift keys appear only when there
    # is drift to report, so `"warnings" not in payload` stays a valid "nothing to see" check.
    if wheel_drift is not None:
        result["wheel_policy_drift"] = wheel_drift
        result["warnings"] = [_wheel_policy_drift_warning(wheel_drift, output_path=output_path)]
    return result


def _wheel_policy_drift(
    *, prior: dict[str, Any], current: dict[str, Any], market: str
) -> dict[str, Any] | None:
    if not prior:
        return None
    from src.application.wheel.config import detect_wheel_policy_drift

    try:
        drift = detect_wheel_policy_drift(prior, current, market=market)
    except (TypeError, ValueError):
        return None
    if drift is None:
        return None
    return {**drift, "market": market}


def _wheel_policy_drift_warning(drift: dict[str, Any], *, output_path: Path) -> str:
    from src.application.wheel.remediation import build_accept_policy_command

    policy_accounts = [str(item) for item in drift.get("policy_accounts") or []]
    boundary_accounts = [str(item) for item in drift.get("boundary_accounts") or []]
    market = str(drift.get("market") or "").strip().lower()
    parts: list[str] = []
    if policy_accounts:
        command = build_accept_policy_command(
            market=market, config_path=output_path, apply=True
        )
        parts.append(
            f"bound policy drift for account(s) {', '.join(policy_accounts)}; if their "
            f"activation window is open, accept it with `{command}`"
        )
    if boundary_accounts:
        parts.append(
            f"activation boundary drift for account(s) {', '.join(boundary_accounts)}; "
            "policy acceptance cannot clear this, restore the configured descriptor or "
            "disable and re-enable the window"
        )
    return "Wheel " + "; ".join(parts) + "."


def _bot_config_from_runtime_defaults(cfg: dict[str, Any]) -> dict[str, Any]:
    if "assistant" in cfg:
        raise AgentToolError(code="CONFIG_ERROR", message="legacy assistant defaults require migration to bot")
    bot_config = cfg.get("bot")
    if isinstance(bot_config, dict):
        return deepcopy(bot_config)
    return default_config()["defaults"]["bot"]


def resolve_yaml_bot_config(
    *,
    repo_root: Path,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    yaml_path = resolve_yaml_config_path(config_path, repo_root=repo_root)
    explicit_system_path = bool(system_config_path is not None and str(system_config_path).strip())
    system_path = _resolve_path(system_config_path, default=default_system_config_path(repo_root=repo_root)) if explicit_system_path else None
    system_doc = load_yaml_config_file(system_path) if system_path is not None else default_config()
    system_cfg = _system_defaults(system_doc)
    system_ref = str(system_path) if system_path is not None else DEFAULT_CONFIG_REF
    system_sha256 = _file_sha256(system_path) if system_path is not None else default_config_sha256()
    raw_cfg = load_yaml_config_file(yaml_path)
    _reject_unknown_keys(raw_cfg, allowed=ROOT_KEYS, path="config.yaml")

    bot_cfg = _bot_config_from_runtime_defaults(system_cfg)
    raw_bot = raw_cfg.get("bot")
    if raw_bot is not None:
        if not isinstance(raw_bot, dict):
            raise AgentToolError(code="CONFIG_ERROR", message="bot must be an object")
        bot_cfg = _deep_merge(bot_cfg, raw_bot)
    bot_cfg, bot_model_meta = resolve_authoring_bot_config(bot_cfg)

    inbound_cfg = deepcopy(system_cfg.get("inbound") if isinstance(system_cfg.get("inbound"), dict) else {})
    raw_inbound = raw_cfg.get("inbound")
    if raw_inbound is not None:
        if not isinstance(raw_inbound, dict):
            raise AgentToolError(code="CONFIG_ERROR", message="inbound must be an object")
        inbound_cfg = _deep_merge(inbound_cfg, raw_inbound)

    generated = {
        "schema_version": GENERATED_SCHEMA_VERSION,
        "generator": "options-monitor",
        "source_format": "yaml",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sources": [
            {
                "role": "system",
                "loaded": system_path is not None,
                "optional": False,
                "enabled": True,
                "path": _path_for_metadata(system_path, repo_root=repo_root) if system_path is not None else system_ref,
                "sha256": system_sha256,
            },
            {
                "role": "config_yaml",
                "loaded": True,
                "optional": False,
                "enabled": True,
                "path": _path_for_metadata(yaml_path, repo_root=repo_root),
                "sha256": _file_sha256(yaml_path),
            },
        ],
    }
    cfg = {
        "bot": bot_cfg,
        "inbound": inbound_cfg,
        GENERATED_KEY: generated,
        RESOLVED_KEY: {
            "source_format": "yaml",
            "config_yaml_path": _path_for_metadata(yaml_path, repo_root=repo_root),
            "config_yaml_sha256": _file_sha256(yaml_path),
            "default_source": _path_for_metadata(system_path, repo_root=repo_root) if system_path is not None else system_ref,
            "default_sha256": system_sha256,
            "runtime_schema": "bot-config-json-v1",
            "bot_models": bot_model_meta,
        },
    }
    if "channels" in raw_cfg:
        cfg["channels"] = deepcopy(raw_cfg["channels"])
    meta = {
        "source_format": "yaml",
        "config_yaml_path": str(yaml_path),
        "config_yaml_sha256": _file_sha256(yaml_path),
        "system_config_path": str(system_path) if system_path is not None else system_ref,
        "system_config_ref": system_ref,
        "system_config_sha256": system_sha256,
    }
    validate_bot_config(deepcopy(cfg))
    return cfg, meta


def build_yaml_bot_config_file(
    *,
    repo_root: Path,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
    output_config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
    dry_run: bool = False,
    expected_source_sha256: str | None = None,
    require_expected_source_sha256: bool = False,
) -> dict[str, Any]:
    cfg, meta = resolve_yaml_bot_config(
        repo_root=repo_root,
        config_path=config_path,
        system_config_path=system_config_path,
    )
    yaml_path = Path(meta["config_yaml_path"])
    _check_expected_yaml_source_sha256(
        yaml_path=yaml_path,
        observed_sha256=str(meta["config_yaml_sha256"]),
        expected_source_sha256=expected_source_sha256,
        require_expected_source_sha256=require_expected_source_sha256,
        dry_run=bool(dry_run),
        action_label="config build-bot",
    )
    output_path = _resolve_path(
        output_config_path,
        default=default_yaml_bot_config_path(repo_root=repo_root, runtime_root=runtime_root),
    )
    _ensure_snapshot_output_not_source(yaml_path=yaml_path, output_path=output_path, action_label="config build-bot")
    rebuild_parts = [
        "./om",
        "config",
        "build-bot",
        "--source",
        "yaml",
        "--config-yaml",
        str(yaml_path),
    ]
    if str(meta.get("system_config_ref") or "") != DEFAULT_CONFIG_REF:
        rebuild_parts.extend(["--system-config", str(Path(meta["system_config_path"]))])
    rebuild_parts.extend(["--output", str(output_path)])
    cfg[GENERATED_KEY]["rebuild_command"] = " ".join(shlex.quote(part) for part in rebuild_parts)

    if not dry_run:
        if expected_source_sha256:
            _check_expected_yaml_source_sha256(
                yaml_path=yaml_path,
                observed_sha256=_file_sha256(yaml_path),
                expected_source_sha256=expected_source_sha256,
                require_expected_source_sha256=require_expected_source_sha256,
                dry_run=False,
                action_label="config build-bot",
            )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(output_path, cfg)

    return {
        "ok": True,
        **meta,
        "output_config_path": str(output_path),
        "dry_run": bool(dry_run),
        "write_applied": not bool(dry_run),
    }


def validate_yaml_runtime_config(
    *,
    repo_root: Path,
    market: str,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
) -> dict[str, Any]:
    cfg, meta = resolve_yaml_runtime_config(
        repo_root=repo_root,
        market=market,
        config_path=config_path,
        system_config_path=system_config_path,
    )
    validate_config(deepcopy(cfg), market=_normalize_market(market))
    return {"ok": True, **meta}


def explain_yaml_config_key(
    *,
    repo_root: Path,
    market: str,
    key: str,
    config_path: str | Path | None = None,
    system_config_path: str | Path | None = None,
) -> dict[str, Any]:
    normalized_market = _normalize_market(market)
    parts = _key_parts(key)
    runtime_parts = _runtime_key_parts_for_yaml_authoring(parts)
    cfg, meta = resolve_yaml_runtime_config(
        repo_root=repo_root,
        market=normalized_market,
        config_path=config_path,
        system_config_path=system_config_path,
    )
    if runtime_parts[:2] == ["wheel", "overrides"]:
        parts = _key_parts(key, literal_symbols=(cfg.get("wheel") or {}).get("overrides", {}))
        runtime_parts = _runtime_key_parts_for_yaml_authoring(parts)
    wheel_sources = None
    if runtime_parts[:2] == ["wheel", "overrides"] and len(runtime_parts) >= 3:
        from domain.domain.symbol_identity import symbol_market
        if symbol_market(runtime_parts[2]) != normalized_market.upper():
            raise AgentToolError(code="INPUT_ERROR", message="Wheel query symbol market mismatch")
    if runtime_parts[:2] == ["wheel", "overrides"] and len(runtime_parts) >= 4:
        from domain.domain.wheel.config import resolve_wheel_symbol_policy, WHEEL_POLICY_FIELDS, normalize_wheel_overrides
        from domain.domain.symbol_identity import symbol_market
        symbol, direction = runtime_parts[2:4]
        if symbol_market(symbol) != normalized_market.upper() or direction not in {"call", "put"}:
            raise AgentToolError(code="INPUT_ERROR", message="Wheel query direction or market is invalid")
        if len(runtime_parts) > 5 or (len(runtime_parts) == 5 and runtime_parts[4] not in WHEEL_POLICY_FIELDS):
            raise AgentToolError(code="INPUT_ERROR", message="Wheel query requires an actual policy field")
        effective = resolve_wheel_symbol_policy(cfg, symbol=symbol, direction=direction)
        authoring = load_yaml_config_file(resolve_yaml_config_path(config_path, repo_root=repo_root))
        authored = ((authoring.get("markets", {}).get(normalized_market, {}).get("features") or {}).get("wheel") or {})
        normalized_authored = _normalize_wheel(authored, path="wheel", market=normalized_market)
        overlay = normalize_wheel_overrides(normalized_authored.get("overrides", {})).get(symbol, {}).get(direction, {})
        market_side = dict(authored.get(direction) or {})
        _apply_range_shorthand(market_side, key="dte", min_key="min_dte", max_key="max_dte", path="wheel")
        wheel_sources = {field: (f"markets.{normalized_market}.features.wheel.overrides.{symbol}.{direction}.{field}"
                                 if field in overlay else
                                 f"markets.{normalized_market}.features.wheel.{direction}.{field}"
                                 if field in market_side else
                                 f"markets.{normalized_market}.features.wheel.{field}"
                                 if direction == "call" and field in authored else "system_defaults")
                         for field in effective}
        exists, value = True, effective if len(runtime_parts) == 4 else effective[runtime_parts[4]]
        if len(runtime_parts) == 5:
            wheel_sources = {runtime_parts[4]: wheel_sources[runtime_parts[4]]}
    else:
        exists, value = _path_get(cfg, runtime_parts)
    runtime_path = ".".join(runtime_parts)
    notes = [
        "config.yaml stores user overrides only; defaults are merged before runtime validation.",
        "Write permissions are not explained here because they live in options-monitor.env.",
    ]
    if "covered_call" in parts:
        notes.append("covered_call in config.yaml maps to sell_call in generated runtime config.")
    return {
        "ok": True,
        "source_format": "yaml",
        "market": normalized_market,
        "key": str(key),
        "exists": bool(exists),
        "value": value if exists else None,
        "source": "resolved_yaml" if exists else None,
        **({"field_sources": wheel_sources} if wheel_sources is not None else {}),
        "evidence_scope": "configuration",
        "runtime_observed": False,
        "runtime_path": runtime_path,
        "trace": [
            {
                "source": "config_yaml",
                "path": meta["config_yaml_path"],
                "sha256": meta["config_yaml_sha256"],
            },
            {
                "source": "system_defaults",
                "path": meta["system_config_ref"],
                "sha256": meta["system_config_sha256"],
            },
        ],
        "notes": notes,
        **meta,
    }


__all__ = [
    "RESOLVED_KEY",
    "build_yaml_bot_config_file",
    "build_yaml_runtime_config_file",
    "default_yaml_bot_config_path",
    "default_yaml_config_path",
    "default_yaml_output_config_path",
    "explain_yaml_config_key",
    "load_yaml_config_file",
    "market_user_config_fingerprint",
    "resolve_yaml_bot_config",
    "resolve_yaml_runtime_config",
    "runtime_strategy_keys_to_yaml_authoring",
    "validate_yaml_runtime_config",
    "yaml_to_market_user_config",
]
