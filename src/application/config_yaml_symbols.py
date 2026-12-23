from __future__ import annotations

from copy import deepcopy
import math
from pathlib import Path
from typing import Any, Callable

from domain.domain.symbol_identity import resolve_underlier_alias
from src.application.account_config import normalize_accounts
from src.application.agent_tool_contracts import AgentToolError
from src.application.config_authoring_transaction import config_source_sha256, publish_yaml_config_generation
from src.application.config_primitives import configured_markets, normalize_config_market
from src.application.config_yaml import (
    load_yaml_config_file,
    resolve_yaml_config_path,
    yaml_to_market_user_config,
)
from src.application.config_defaults import default_config
from src.application.config_profiles import apply_profiles
from src.application.layered_config import build_layered_runtime_config_from_user_config
from src.application.symbol_calibration import require_calibrated_symbol
from src.application.symbol_mutations import default_use_for_enabled_sides, set_path
from src.application.write_contract import attach_write_contract


def symbol_strategy_override(
    *,
    strategy: str | None,
    csp_min_strike: Any = None,
    csp_max_strike: Any = None,
    cc_min_strike: Any = None,
    cc_max_strike: Any = None,
) -> dict[str, Any]:
    mode = str(strategy or "").strip().lower()
    if mode not in {"csp", "cc", "both"}:
        raise AgentToolError(code="INPUT_ERROR", message="symbol requires --strategy csp|cc|both")
    csp = mode in {"csp", "both"}
    cc = mode in {"cc", "both"}
    if csp and csp_max_strike is None:
        raise AgentToolError(code="INPUT_ERROR", message="CSP requires --csp-max-strike")
    if cc and cc_min_strike is None:
        raise AgentToolError(code="INPUT_ERROR", message="CC requires --cc-min-strike")
    if not csp and (csp_min_strike is not None or csp_max_strike is not None):
        raise AgentToolError(code="INPUT_ERROR", message="CSP strike requires --strategy csp|both")
    if not cc and (cc_min_strike is not None or cc_max_strike is not None):
        raise AgentToolError(code="INPUT_ERROR", message="CC strike requires --strategy cc|both")

    override: dict[str, Any] = {
        "sell_put": {"enabled": csp},
        "covered_call": {"enabled": cc},
    }
    for side, key, low, high in (
        ("CSP", "sell_put", csp_min_strike, csp_max_strike),
        ("CC", "covered_call", cc_min_strike, cc_max_strike),
    ):
        for label, raw in (("min", low), ("max", high)):
            if raw is None:
                continue
            override[key][f"{label}_strike"] = _positive_strike(raw, label=f"{side} {label} strike")
        if low is not None and high is not None and override[key]["min_strike"] > override[key]["max_strike"]:
            raise AgentToolError(code="INPUT_ERROR", message=f"{side} min strike exceeds max strike")
    return override


def _positive_strike(raw: Any, *, label: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise AgentToolError(code="INPUT_ERROR", message=f"{label} must be a positive number (finite)") from exc
    if isinstance(raw, bool) or not math.isfinite(value) or value <= 0:
        raise AgentToolError(code="INPUT_ERROR", message=f"{label} must be a positive number (finite)")
    return value


def validate_symbol_policy_fields(
    settings: dict[str, Any], *, label: str, required_bound: str | None = None,
    check_range: bool = True,
) -> None:
    """Validate a form draft with the authoring policy's existing rules.

    The form supplies required_bound once that field has been asked. Final
    authoring validation always supplies it for every changed enabled side.
    A form may defer range comparison until both bounds have been asked;
    final authoring validation always checks the complete range.
    """
    from src.application.config_validator import _validate_optional_bool

    try:
        _validate_optional_bool(settings, "enabled", label)
    except SystemExit as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
    if required_bound and settings.get("enabled") and settings.get(required_bound) is None:
        raise AgentToolError(code="INPUT_ERROR", message=f"{label} requires {required_bound}")
    bounds = {
        bound: _positive_strike(settings[bound], label=f"{label} {bound}")
        for bound in ("min_strike", "max_strike") if settings.get(bound) is not None
    }
    if check_range and bounds.get("min_strike", 0) > bounds.get("max_strike", math.inf):
        raise AgentToolError(code="INPUT_ERROR", message=f"{label} min strike exceeds max strike")


def read_yaml_symbol_policy(
    *, repo_root: Path, market: str, symbol: str, config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Read the effective authoring policy, including inherited templates."""
    document = load_yaml_config_file(resolve_yaml_config_path(config_path, repo_root=repo_root))
    calibration = require_calibrated_symbol(symbol, config=document, error_factory=_input_error)
    market = normalize_config_market(market)
    if str(calibration.market).lower() != market:
        raise _input_error(f"symbol belongs to {calibration.market}, not {market}")
    policy = _effective_symbol(repo_root=repo_root, document=document, market=market,
                               symbol=str(calibration.canonical_symbol))
    if policy is None:
        raise _input_error(f"symbol not found: {calibration.canonical_symbol}")
    return policy


def set_yaml_symbol_config(
    *,
    repo_root: Path,
    market: str,
    symbol: str,
    config_path: str | Path | None = None,
    covered_call_enabled: bool | None = None,
    covered_call_min_strike: float | None = None,
    sell_put_enabled: bool | None = None,
    sell_put_max_strike: float | None = None,
    rebuild_runtime_root: str | Path | None = None,
    apply: bool = False,
    backup: bool = True,
    expected_source_sha256: str | None = None,
    require_expected_source_sha256: bool = False,
) -> dict[str, Any]:
    if (
        covered_call_enabled is None
        and covered_call_min_strike is None
        and sell_put_enabled is None
        and sell_put_max_strike is None
    ):
        raise AgentToolError(
            code="INPUT_ERROR",
            message="at least one symbol setting is required",
            hint="Pass --covered-call-enabled, --covered-call-min-strike, --sell-put-enabled, or --sell-put-max-strike.",
    )
    config_yaml_path = resolve_yaml_config_path(config_path, repo_root=repo_root)
    market_key = normalize_config_market(market)
    if apply and require_expected_source_sha256 and not str(expected_source_sha256 or "").strip():
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message="config symbol set --apply requires --expected-source-sha256 from preview in --json mode",
            details={"config_yaml_path": str(config_yaml_path)},
            hint="Run without --apply to preview, then pass --apply --expected-source-sha256 <before_sha256>.",
        )
    loaded_source_sha = config_source_sha256(config_yaml_path)
    before_doc = load_yaml_config_file(config_yaml_path)
    after_doc = deepcopy(before_doc)
    summary = _mutate_symbol_config(
        after_doc,
        market=market_key,
        symbol=symbol,
        covered_call_enabled=covered_call_enabled,
        covered_call_min_strike=covered_call_min_strike,
        sell_put_enabled=sell_put_enabled,
        sell_put_max_strike=sell_put_max_strike,
    )
    summary.update(_validate_changed_symbol(repo_root=repo_root, before=before_doc, after=after_doc,
                                            market=market_key, summary=summary))
    runtime_root = (
        Path(rebuild_runtime_root).expanduser().resolve()
        if rebuild_runtime_root is not None and str(rebuild_runtime_root).strip()
        else config_yaml_path.parent
    )
    transaction = publish_yaml_config_generation(
        repo_root=repo_root,
        config_yaml_path=config_yaml_path,
        config_doc=after_doc,
        runtime_root=runtime_root,
        markets=configured_markets(after_doc),
        include_bot=True,
        apply=bool(apply),
        backup=bool(backup),
        expected_source_sha256=expected_source_sha256 or loaded_source_sha,
    )
    validation = transaction["markets"]
    backup_path = transaction.get("backup_path")
    rebuild = transaction if apply else None
    payload = {
        "ok": True,
        "source_format": "yaml",
        "config_yaml_path": str(config_yaml_path),
        "market": market_key,
        "summary": summary,
        "validation": validation,
        "rebuild": rebuild,
        "source_revision": transaction.get("source_revision"),
        "audit_id": transaction.get("audit_id"),
    }
    return attach_write_contract(
        payload,
        dry_run=not bool(apply),
        write_applied=bool(apply),
        backup_path=backup_path,
        rollback_hint=f"restore {backup_path} to {config_yaml_path}" if backup_path else f"edit or restore {config_yaml_path}",
    )


def mutate_yaml_symbol_config(
    *,
    repo_root: Path,
    market: str,
    payload: dict[str, Any],
    config_path: str | Path | None = None,
    rebuild_runtime_root: str | Path | None = None,
    apply: bool = False,
    backup: bool = True,
    expected_source_sha256: str | None = None,
    require_expected_source_sha256: bool = False,
    project_symbols: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip().lower()
    if action not in {"add", "edit", "remove"}:
        raise AgentToolError(code="INPUT_ERROR", message=f"unsupported manage_symbols action: {action}")
    market_key = normalize_config_market(market)
    config_yaml_path = resolve_yaml_config_path(config_path, repo_root=repo_root)
    if apply and require_expected_source_sha256 and not str(expected_source_sha256 or "").strip():
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message=f"symbols {action} --apply requires --expected-source-sha256 from preview in --json mode",
            details={"config_yaml_path": str(config_yaml_path)},
            hint="Run without --apply to preview, then pass --apply --expected-source-sha256 <before_sha256>.",
        )
    loaded_source_sha = config_source_sha256(config_yaml_path)
    before_doc = load_yaml_config_file(config_yaml_path)
    after_doc = deepcopy(before_doc)
    summary = _mutate_generic_symbol_config(after_doc, market=market_key, action=action, payload=payload)
    summary.update(_validate_changed_symbol(repo_root=repo_root, before=before_doc, after=after_doc,
                                            market=market_key, summary=summary))
    symbols = None
    if project_symbols is not None:
        symbols = project_symbols(_effective_runtime_config(
            repo_root=repo_root, document=after_doc, market=market_key,
        ))
    runtime_root = (
        Path(rebuild_runtime_root).expanduser().resolve()
        if rebuild_runtime_root is not None and str(rebuild_runtime_root).strip()
        else config_yaml_path.parent
    )
    transaction = publish_yaml_config_generation(
        repo_root=repo_root,
        config_yaml_path=config_yaml_path,
        config_doc=after_doc,
        runtime_root=runtime_root,
        markets=configured_markets(after_doc),
        include_bot=True,
        apply=bool(apply),
        backup=bool(backup),
        expected_source_sha256=expected_source_sha256 or loaded_source_sha,
    )
    backup_path = transaction.get("backup_path")
    result = {
        "ok": True,
        "action": action,
        "source_format": "yaml",
        "config_yaml_path": str(config_yaml_path),
        "market": market_key,
        "summary": summary,
        "validation": transaction["markets"],
        "rebuild": transaction if apply else None,
        "source_revision": transaction.get("source_revision"),
        "audit_id": transaction.get("audit_id"),
    }
    if symbols is not None:
        result["symbols"] = symbols
    return attach_write_contract(
        result,
        dry_run=not bool(apply),
        write_applied=bool(apply),
        backup_path=backup_path,
        rollback_hint=f"restore {backup_path} to {config_yaml_path}" if backup_path else f"edit or restore {config_yaml_path}",
    )


def _mutate_generic_symbol_config(
    config_doc: dict[str, Any],
    *,
    market: str,
    action: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    market_doc = _market_doc(config_doc, market=market)
    calibration = require_calibrated_symbol(
        str(payload.get("symbol") or ""),
        config=config_doc,
        error_factory=_input_error,
    )
    if str(calibration.market or "").lower() != market:
        raise AgentToolError(code="INPUT_ERROR", message=f"symbol belongs to {calibration.market}, not {market}")
    symbol = str(calibration.canonical_symbol or "")
    symbols = _symbols_list(market_doc, market=market)
    overrides = market_doc.get("overrides")
    if overrides is None:
        overrides = {}
        market_doc["overrides"] = overrides
    if not isinstance(overrides, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.overrides must be an object")
    symbol_keys = _source_symbol_keys(symbols, path=f"markets.{market}.symbols")
    override_keys = _source_symbol_keys(overrides, path=f"markets.{market}.overrides")
    existing = symbol in symbol_keys
    source_symbol = symbol_keys.get(symbol, symbol)
    override_key = override_keys.get(symbol, source_symbol)

    if action == "remove":
        if not existing:
            raise AgentToolError(code="INPUT_ERROR", message=f"symbol not found: {symbol}")
        symbols.remove(source_symbol)
        overrides.pop(override_key, None)
        return {
            "action": "remove",
            "raw_symbol": str(payload.get("symbol") or "").strip(),
            "canonical_symbol": symbol,
            "calibration": calibration.public_payload(),
            "changed_paths": [f"markets.{market}.symbols", f"markets.{market}.overrides.{override_key}"],
        }

    if action == "add":
        if existing:
            raise AgentToolError(code="INPUT_ERROR", message=f"symbol already exists: {symbol}")
        override = _build_generic_add_override(config_doc, market=market, payload=payload)
        symbols.append(symbol)
        if override:
            overrides[override_key] = override
        return {
            "action": "add",
            "raw_symbol": str(payload.get("symbol") or "").strip(),
            "canonical_symbol": symbol,
            "calibration": calibration.public_payload(),
            "changed_paths": [f"markets.{market}.symbols[]", f"markets.{market}.overrides.{override_key}"],
            "entry": deepcopy(override),
        }

    symbol_added = False
    if not existing:
        if not bool(payload.get("upsert", False)):
            raise AgentToolError(code="INPUT_ERROR", message=f"symbol not found: {symbol}")
        symbols.append(symbol)
        symbol_added = True
    sets = payload.get("set")
    has_scope_or_fetch = any(
        payload.get(key) is not None
        for key in ("limit_expirations", "use", "accounts", "broker")
    )
    ensure_use = payload.get("ensure_use")
    if ensure_use is not None and not isinstance(ensure_use, list):
        raise AgentToolError(code="INPUT_ERROR", message="ensure_use must be a list of template names")
    has_ensure_use = bool(ensure_use)
    if sets is not None and not isinstance(sets, dict):
        raise AgentToolError(code="INPUT_ERROR", message="edit set must be an object")
    if not (isinstance(sets, dict) and sets) and not has_scope_or_fetch and not has_ensure_use:
        raise AgentToolError(code="INPUT_ERROR", message="edit requires non-empty set object or symbol scope/fetch fields")
    override = overrides.get(override_key)
    if override is None:
        override = {}
        overrides[override_key] = override
    if not isinstance(override, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.overrides.{override_key} must be an object")
    changed_paths: list[str] = []
    if symbol_added:
        changed_paths.append(f"markets.{market}.symbols[]")
    for raw_path, value in (sets or {}).items():
        authoring_path = _authoring_edit_path(override, str(raw_path))
        try:
            set_path(
                override,
                authoring_path,
                value,
                error_factory=lambda message: AgentToolError(code="INPUT_ERROR", message=message),
            )
        except AgentToolError:
            raise
        changed_paths.append(f"markets.{market}.overrides.{override_key}.{authoring_path}")
    changed_paths.extend(
        _apply_symbol_scope_and_fetch_fields(
            config_doc,
            market=market,
            override=override,
            override_key=override_key,
            payload=payload,
        )
    )
    if symbol_added and _enables_call_without_put(override):
        override.setdefault("sell_put", {})["enabled"] = False
        changed_paths.append(f"markets.{market}.overrides.{override_key}.sell_put.enabled")
    if isinstance(ensure_use, list):
        current_use = _use_templates(override.get("use"))
        for raw_template in ensure_use:
            template = str(raw_template or "").strip()
            if template and template not in current_use:
                current_use.append(template)
        if current_use != _use_templates(override.get("use")):
            override["use"] = current_use
            changed_paths.append(f"markets.{market}.overrides.{override_key}.use")
    return {
        "action": "edit",
        "raw_symbol": str(payload.get("symbol") or "").strip(),
        "canonical_symbol": symbol,
        "calibration": calibration.public_payload(),
        "changed_paths": changed_paths,
        "entry": deepcopy(override),
    }


def _effective_runtime_config(*, repo_root: Path, document: dict[str, Any], market: str) -> dict[str, Any]:
    runtime, _ = build_layered_runtime_config_from_user_config(
        repo_root=repo_root, market=market, user_config=yaml_to_market_user_config(document, market=market),
        system_config=default_config(),
    )
    return runtime


def _effective_symbol(*, repo_root: Path, document: dict[str, Any], market: str, symbol: str) -> dict[str, Any] | None:
    runtime = _effective_runtime_config(repo_root=repo_root, document=document, market=market)
    raw = next((deepcopy(item) for item in runtime["symbols"] if item["symbol"] == symbol), None)
    return apply_profiles(raw, runtime.get("templates")) if raw is not None else None


def _validate_changed_symbol(*, repo_root: Path, before: dict[str, Any], after: dict[str, Any],
                             market: str, summary: dict[str, Any]) -> dict[str, Any]:
    symbol = summary["canonical_symbol"]
    previous_error = None
    try:
        previous = _effective_symbol(repo_root=repo_root, document=before, market=market, symbol=symbol)
    except AgentToolError as exc:
        # An invalid old target may be repaired; only the candidate must pass.
        previous = None
        previous_error = exc.message
    current = None if summary["action"] == "remove" else _effective_symbol(
        repo_root=repo_root, document=after, market=market, symbol=symbol)
    if current is not None:
        enabled_count = 0
        for label, key, required in (("CSP", "sell_put", "max_strike"), ("CC", "sell_call", "min_strike")):
            settings = current.get(key) or {}
            if previous is not None and settings == previous.get(key):
                # Keep legacy policies usable when an unrelated side/feature changes.
                continue
            if not settings.get("enabled"):
                continue
            enabled_count += 1
            validate_symbol_policy_fields(settings, label=f"{symbol} {label}", required_bound=required)
        previous_symbols = _source_symbol_keys(before["markets"][market]["symbols"], path=f"markets.{market}.symbols")
        if symbol not in previous_symbols and not enabled_count:
            raise AgentToolError(code="INPUT_ERROR", message="new symbol requires CSP or CC with its strike bound")
    return {"before_effective": previous, "before_error": previous_error, "after_effective": current,
            "affected_accounts": _market_accounts(after, market=market)}


def _enables_call_without_put(override: dict[str, Any]) -> bool:
    call = override.get("covered_call")
    if not isinstance(call, dict):
        call = override.get("sell_call")
    return isinstance(call, dict) and call.get("enabled") is True and not isinstance(override.get("sell_put"), dict)


def _apply_symbol_scope_and_fetch_fields(
    config_doc: dict[str, Any],
    *,
    market: str,
    override: dict[str, Any],
    override_key: str,
    payload: dict[str, Any],
) -> list[str]:
    changed_paths: list[str] = []
    broker = str(payload.get("broker") or "").strip().upper()
    if broker and broker != market.upper():
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"broker {broker} conflicts with market {market}",
        )
    if payload.get("limit_expirations") is not None:
        raw_limit = payload.get("limit_expirations")
        try:
            limit_val = int(raw_limit)
        except (TypeError, ValueError) as exc:
            raise AgentToolError(code="INPUT_ERROR", message="limit_expirations must be a positive integer") from exc
        if isinstance(raw_limit, bool) or limit_val <= 0:
            raise AgentToolError(code="INPUT_ERROR", message="limit_expirations must be a positive integer")
        fetch_cfg = override.get("fetch")
        if fetch_cfg is None:
            fetch_cfg = {}
            override["fetch"] = fetch_cfg
        if not isinstance(fetch_cfg, dict):
            raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.overrides.{override_key}.fetch must be an object")
        fetch_cfg["limit_expirations"] = limit_val
        changed_paths.append(f"markets.{market}.overrides.{override_key}.fetch.limit_expirations")
    if payload.get("use") is not None:
        use_val = payload.get("use")
        if isinstance(use_val, str):
            templates = [use_val.strip()] if use_val.strip() else []
            if not templates:
                raise AgentToolError(code="INPUT_ERROR", message="use template name must not be empty")
            override["use"] = templates[0]
        elif isinstance(use_val, list):
            templates = [str(item or "").strip() for item in use_val if str(item or "").strip()]
            if not templates or len(templates) != len(use_val):
                raise AgentToolError(code="INPUT_ERROR", message="use must contain non-empty template names")
            override["use"] = templates if len(templates) > 1 else templates[0]
        else:
            raise AgentToolError(code="INPUT_ERROR", message="use must be a template name or list of template names")
        changed_paths.append(f"markets.{market}.overrides.{override_key}.use")
    if payload.get("accounts") is not None:
        scoped_accounts = normalize_accounts(payload.get("accounts"), fallback=())
        if not scoped_accounts:
            raise AgentToolError(code="INPUT_ERROR", message="accounts must contain at least one account")
        market_accounts = set(_market_accounts(config_doc, market=market))
        unknown = [account for account in scoped_accounts if account not in market_accounts]
        if unknown:
            raise AgentToolError(
                code="INPUT_ERROR",
                message=f"symbol accounts are not enabled for market {market}: {', '.join(unknown)}",
            )
        override["accounts"] = scoped_accounts
        changed_paths.append(f"markets.{market}.overrides.{override_key}.accounts")
    return changed_paths


def _build_generic_add_override(
    config_doc: dict[str, Any],
    *,
    market: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if payload.get("inherit_defaults") is True:
        sets = payload.get("set")
        override: dict[str, Any] = {}
        if sets is not None:
            if not isinstance(sets, dict) or not sets:
                raise AgentToolError(code="INPUT_ERROR", message="add set must be a non-empty object")
            for raw_path, value in sets.items():
                set_path(
                    override,
                    _authoring_edit_path(override, str(raw_path)),
                    value,
                    error_factory=lambda message: AgentToolError(code="INPUT_ERROR", message=message),
                )
        _apply_symbol_scope_and_fetch_fields(
            config_doc,
            market=market,
            override=override,
            override_key=str(payload.get("symbol") or ""),
            payload=payload,
        )
        return override
    sell_put_enabled = bool(payload.get("sell_put_enabled", False))
    sell_call_enabled = bool(payload.get("sell_call_enabled", False))
    for side, enabled in (("sell_put", sell_put_enabled), ("sell_call", sell_call_enabled)):
        if not enabled and any(payload.get(f"{side}_{bound}_strike") is not None for bound in ("min", "max")):
            raise AgentToolError(code="INPUT_ERROR", message=f"{side} strike requires enabling that side")
    if sell_put_enabled:
        _require_payload_fields(payload, "sell_put_min_dte", "sell_put_max_dte")
    if sell_call_enabled:
        _require_payload_fields(payload, "sell_call_min_dte", "sell_call_max_dte")
    broker = str(payload.get("broker") or "").strip().upper()
    if broker and broker != market.upper():
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"broker {broker} conflicts with market {market}",
        )
    override: dict[str, Any] = {
        "fetch": {"limit_expirations": int(payload.get("limit_expirations") or 8)},
        "sell_put": {"enabled": sell_put_enabled},
        "covered_call": {"enabled": sell_call_enabled},
    }
    if sell_put_enabled:
        override["sell_put"].update(
            {
                "min_dte": int(payload["sell_put_min_dte"]),
                "max_dte": int(payload["sell_put_max_dte"]),
            }
        )
        for source, target in (
            ("sell_put_min_strike", "min_strike"),
            ("sell_put_max_strike", "max_strike"),
        ):
            if payload.get(source) is not None:
                override["sell_put"][target] = _positive_strike(payload[source], label=source)
    if sell_call_enabled:
        override["covered_call"].update(
            {
                "min_dte": int(payload["sell_call_min_dte"]),
                "max_dte": int(payload["sell_call_max_dte"]),
            }
        )
        for source, target in (
            ("sell_call_min_strike", "min_strike"),
            ("sell_call_max_strike", "max_strike"),
        ):
            if payload.get(source) is not None:
                override["covered_call"][target] = _positive_strike(payload[source], label=source)
    use = payload.get("use")
    if use is None:
        use = default_use_for_enabled_sides(
            sell_put_enabled=sell_put_enabled,
            sell_call_enabled=sell_call_enabled,
        )
    if use is not None:
        override["use"] = deepcopy(use)
    if payload.get("accounts") is not None:
        scoped_accounts = normalize_accounts(payload.get("accounts"), fallback=())
        market_accounts = set(_market_accounts(config_doc, market=market))
        unknown = [account for account in scoped_accounts if account not in market_accounts]
        if unknown:
            raise AgentToolError(
                code="INPUT_ERROR",
                message=f"symbol accounts are not enabled for market {market}: {', '.join(unknown)}",
            )
        override["accounts"] = scoped_accounts
    return override


def _require_payload_fields(payload: dict[str, Any], *fields: str) -> None:
    for field in fields:
        if payload.get(field) is None:
            raise AgentToolError(code="INPUT_ERROR", message=f"{field} is required")


def _authoring_edit_path(override: dict[str, Any], path: str) -> str:
    parts = [item.strip() for item in path.split(".")]
    if not parts or any(not item for item in parts):
        raise AgentToolError(code="INPUT_ERROR", message=f"invalid setting path: {path}")
    if parts[0] == "sell_call":
        parts[0] = "sell_call" if "sell_call" in override else "covered_call"
    elif parts[0] in {"yield_enhancement", "combo_yield"}:
        raise AgentToolError(
            code="INPUT_ERROR",
            message=f"{parts[0]} has been retired",
        )
    return ".".join(parts)


def _market_accounts(config_doc: dict[str, Any], *, market: str) -> list[str]:
    market_doc = _market_doc(config_doc, market=market)
    raw = market_doc.get("accounts")
    if not isinstance(raw, list):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.accounts must be a list")
    return normalize_accounts(raw, fallback=())


def _mutate_symbol_config(
    config_doc: dict[str, Any],
    *,
    market: str,
    symbol: str,
    covered_call_enabled: bool | None,
    covered_call_min_strike: float | None,
    sell_put_enabled: bool | None,
    sell_put_max_strike: float | None,
) -> dict[str, Any]:
    market_doc = _market_doc(config_doc, market=market)
    calibration = require_calibrated_symbol(symbol, config=config_doc, error_factory=_input_error)
    if str(calibration.market or "").lower() != market:
        raise AgentToolError(code="INPUT_ERROR", message=f"symbol belongs to {calibration.market}, not {market}")
    canonical_symbol = str(calibration.canonical_symbol)
    symbols = _symbols_list(market_doc, market=market)
    overrides = market_doc.get("overrides")
    if overrides is None:
        overrides = {}
        market_doc["overrides"] = overrides
    if not isinstance(overrides, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.overrides must be an object")

    symbol_keys = _source_symbol_keys(symbols, path=f"markets.{market}.symbols")
    override_keys = _source_symbol_keys(overrides, path=f"markets.{market}.overrides")
    source_symbol = symbol_keys.get(canonical_symbol, canonical_symbol)
    override_key = override_keys.get(canonical_symbol, source_symbol)
    symbol_added = canonical_symbol not in symbol_keys
    if symbol_added:
        symbols.append(canonical_symbol)

    override = overrides.get(override_key)
    if override is None:
        override = {}
        overrides[override_key] = override
    if not isinstance(override, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.overrides.{override_key} must be an object")

    changed_paths: list[str] = []
    if symbol_added:
        changed_paths.append(f"markets.{market}.symbols[]")

    call_enabled_effective = covered_call_enabled
    if covered_call_min_strike is not None and call_enabled_effective is None:
        call_enabled_effective = True
    call_only = _should_disable_sell_put_for_call_only(
        override=override,
        symbol_added=symbol_added,
        covered_call_enabled=call_enabled_effective,
    )
    if call_only and sell_put_enabled is None:
        sell_put_enabled = False

    if sell_put_enabled is not None:
        sell_put = override.get("sell_put")
        if not isinstance(sell_put, dict):
            sell_put = {}
            override["sell_put"] = sell_put
        if sell_put.get("enabled") is not bool(sell_put_enabled):
            sell_put["enabled"] = bool(sell_put_enabled)
            changed_paths.append(f"markets.{market}.overrides.{override_key}.sell_put.enabled")
    if sell_put_max_strike is not None:
        sell_put = override.get("sell_put")
        if not isinstance(sell_put, dict):
            sell_put = {}
            override["sell_put"] = sell_put
        if sell_put.get("max_strike") != sell_put_max_strike:
            sell_put["max_strike"] = sell_put_max_strike
            changed_paths.append(f"markets.{market}.overrides.{override_key}.sell_put.max_strike")

    call_key = _covered_call_authoring_key(override)
    if call_enabled_effective is not None or covered_call_min_strike is not None:
        call_cfg = override.get(call_key)
        if not isinstance(call_cfg, dict):
            call_cfg = {}
            override[call_key] = call_cfg
        if call_enabled_effective is not None and call_cfg.get("enabled") is not bool(call_enabled_effective):
            call_cfg["enabled"] = bool(call_enabled_effective)
            changed_paths.append(f"markets.{market}.overrides.{override_key}.{call_key}.enabled")
        if covered_call_min_strike is not None and call_cfg.get("min_strike") != covered_call_min_strike:
            call_cfg["min_strike"] = covered_call_min_strike
            changed_paths.append(f"markets.{market}.overrides.{override_key}.{call_key}.min_strike")

    use_changed = _sync_use_templates(
        override,
        covered_call_enabled=call_enabled_effective,
        sell_put_enabled=sell_put_enabled,
        new_symbol=symbol_added,
    )
    if use_changed:
        changed_paths.append(f"markets.{market}.overrides.{override_key}.use")

    return {
        "action": "set",
        "raw_symbol": str(symbol or "").strip(),
        "canonical_symbol": canonical_symbol,
        "calibration": calibration.public_payload(),
        "symbol_added": symbol_added,
        "changed_paths": changed_paths,
        "entry": deepcopy(override),
    }


def _source_symbol_keys(values, *, path: str) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    for raw in values:
        canonical = resolve_underlier_alias(raw)
        if canonical in keys:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"duplicate symbol in {path}: {keys[canonical]!r} and {raw!r} resolve to {canonical}",
            )
        keys[canonical] = raw
    return keys


def _market_doc(config_doc: dict[str, Any], *, market: str) -> dict[str, Any]:
    markets = config_doc.get("markets")
    if not isinstance(markets, dict):
        raise AgentToolError(code="CONFIG_ERROR", message="config.yaml markets must be an object")
    market_doc = markets.get(market)
    if not isinstance(market_doc, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"config.yaml missing markets.{market}")
    return market_doc


def _symbols_list(market_doc: dict[str, Any], *, market: str) -> list[str]:
    raw_symbols = market_doc.get("symbols")
    if raw_symbols is None:
        raw_symbols = []
        market_doc["symbols"] = raw_symbols
    if not isinstance(raw_symbols, list):
        raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.symbols must be a list")
    for item in raw_symbols:
        if not isinstance(item, str):
            raise AgentToolError(code="CONFIG_ERROR", message=f"markets.{market}.symbols must contain only strings")
    return raw_symbols


def _should_disable_sell_put_for_call_only(
    *,
    override: dict[str, Any],
    symbol_added: bool,
    covered_call_enabled: bool | None,
) -> bool:
    if covered_call_enabled is not True:
        return False
    if symbol_added:
        return True
    sell_put = override.get("sell_put")
    if isinstance(sell_put, dict) and sell_put:
        return False
    use = _use_templates(override.get("use"))
    return "call_base" in use and "put_base" not in use


def _covered_call_authoring_key(override: dict[str, Any]) -> str:
    if "covered_call" in override and "sell_call" in override:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message="config.yaml override cannot define both covered_call and sell_call",
            hint="Use covered_call in config.yaml; sell_call is kept for legacy configs.",
        )
    if "sell_call" in override:
        return "sell_call"
    return "covered_call"


def _sync_use_templates(
    override: dict[str, Any],
    *,
    covered_call_enabled: bool | None,
    sell_put_enabled: bool | None,
    new_symbol: bool,
) -> bool:
    if covered_call_enabled is None and sell_put_enabled is None and not new_symbol:
        return False
    if not new_symbol and "use" not in override:
        # Keep inherited template selection when editing one strategy.
        return False
    use = _use_templates(override.get("use"))
    original = list(use)
    if covered_call_enabled is True and "call_base" not in use:
        use.append("call_base")
    if covered_call_enabled is False:
        use = [item for item in use if item != "call_base"]
    if sell_put_enabled is True and "put_base" not in use:
        use.append("put_base")
    if sell_put_enabled is False:
        use = [item for item in use if item != "put_base"]
    if new_symbol and not use and covered_call_enabled is True:
        use = ["call_base"]
    if use == original:
        return False
    override["use"] = use
    return True


def _use_templates(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    raise AgentToolError(code="CONFIG_ERROR", message="symbol use must be a string or list")


def _input_error(message: str) -> AgentToolError:
    return AgentToolError(code="INPUT_ERROR", message=message)


__all__ = ["mutate_yaml_symbol_config", "set_yaml_symbol_config", "read_yaml_symbol_policy", "validate_symbol_policy_fields"]
