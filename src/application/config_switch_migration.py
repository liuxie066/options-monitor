"""Explicit retirement of inert authoring fields; never runs during config loading."""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from typing import Any

from src.application.account_config import normalize_account_label
from src.application.agent_tool_contracts import AgentToolError
from src.application.config_authoring_transaction import config_source_sha256
from src.application.config_defaults import default_config_sha256
from src.application.config_features import publish_feature_document
from src.application.config_yaml import default_yaml_config_path, load_yaml_config_file


def _is_strict_inert_combo_yield(value: Any) -> bool:
    if isinstance(value, bool):
        return value is False
    if isinstance(value, dict):
        return (
            "enabled" in value
            and isinstance(value["enabled"], bool)
            and value["enabled"] is False
        )
    return False


def _is_strict_off_mode(value: Any) -> bool:
    if isinstance(value, bool):
        return value is False
    if isinstance(value, str):
        return value.strip().lower() == "off"
    return False


def _combo_yield_containers(doc: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
    containers: list[tuple[dict[str, Any], str]] = []
    root_defaults = doc.get("symbol_defaults")
    if isinstance(root_defaults, dict):
        containers.append((root_defaults, "symbol_defaults"))
    root_templates = doc.get("templates")
    if isinstance(root_templates, dict):
        for name, profile in root_templates.items():
            if isinstance(profile, dict):
                containers.append((profile, f"templates.{name}"))
    markets = doc.get("markets")
    if isinstance(markets, dict):
        for market, market_cfg in markets.items():
            if not isinstance(market_cfg, dict):
                continue
            market_defaults = market_cfg.get("symbol_defaults")
            if isinstance(market_defaults, dict):
                containers.append((market_defaults, f"markets.{market}.symbol_defaults"))
            market_templates = market_cfg.get("templates")
            if isinstance(market_templates, dict):
                for name, profile in market_templates.items():
                    if isinstance(profile, dict):
                        containers.append((profile, f"markets.{market}.templates.{name}"))
            overrides = market_cfg.get("overrides")
            if isinstance(overrides, dict):
                for symbol, override_cfg in overrides.items():
                    if isinstance(override_cfg, dict):
                        containers.append((override_cfg, f"markets.{market}.overrides.{symbol}"))
    return containers


def _validate_raw_retired_combo_fields(source: dict[str, Any], *, known_accounts: set[str]) -> None:
    """Validate all retired combo_yield and trade_intake.combo_reconciliation fields on the raw source before any removal."""
    for container, path in _combo_yield_containers(source):
        if "combo_yield" in container and not _is_strict_inert_combo_yield(container["combo_yield"]):
            raise AgentToolError(
                code="CONFIG_MIGRATION_CONFLICT",
                message=f"{path}.combo_yield has an active or invalid legacy value; remove or review it explicitly",
            )
    if "trade_intake" in source:
        trade_intake = source["trade_intake"]
        if not isinstance(trade_intake, dict):
            raise AgentToolError(code="CONFIG_ERROR", message="trade_intake must be an object")
        if "combo_reconciliation" in trade_intake:
            combo = trade_intake["combo_reconciliation"]
            if not isinstance(combo, dict):
                raise AgentToolError(
                    code="CONFIG_MIGRATION_CONFLICT",
                    message="trade_intake.combo_reconciliation must be an object",
                )
            unknown_keys = sorted(
                (key for key in combo if not isinstance(key, str) or key not in {"accounts", "default_mode"}),
                key=lambda item: (type(item).__name__, str(item)),
            )
            if unknown_keys:
                formatted_unknown = ", ".join(
                    key if isinstance(key, str) and key == key.strip() else repr(key)
                    for key in unknown_keys
                )
                raise AgentToolError(
                    code="CONFIG_MIGRATION_CONFLICT",
                    message=(
                        "trade_intake.combo_reconciliation has unsupported keys: "
                        + formatted_unknown
                    ),
                )
            if "default_mode" in combo and not _is_strict_off_mode(combo["default_mode"]):
                raise AgentToolError(
                    code="CONFIG_MIGRATION_CONFLICT",
                    message="trade_intake.combo_reconciliation.default_mode has an unrecognized legacy value",
                )
            if "accounts" in combo:
                accounts_raw = combo["accounts"]
                if not isinstance(accounts_raw, dict):
                    raise AgentToolError(
                        code="CONFIG_MIGRATION_CONFLICT",
                        message="trade_intake.combo_reconciliation.accounts must be an object",
                    )
                for raw_account, raw_mode in accounts_raw.items():
                    if not isinstance(raw_account, str):
                        raise AgentToolError(
                            code="CONFIG_MIGRATION_CONFLICT",
                            message="trade_intake.combo_reconciliation account labels must be lowercase",
                        )
                    account = raw_account.strip().lower()
                    if not account or account != raw_account.strip():
                        raise AgentToolError(
                            code="CONFIG_MIGRATION_CONFLICT",
                            message="trade_intake.combo_reconciliation account labels must be lowercase",
                        )
                    if account not in known_accounts:
                        raise AgentToolError(
                            code="CONFIG_MIGRATION_CONFLICT",
                            message=f"trade_intake.combo_reconciliation.accounts.{account} is not a configured account",
                        )
                    if not _is_strict_off_mode(raw_mode):
                        raise AgentToolError(
                            code="CONFIG_MIGRATION_CONFLICT",
                            message=(
                                f"trade_intake.combo_reconciliation.accounts.{account} "
                                "has an unrecognized or active legacy value"
                            ),
                        )


def migrate_switch_document(source: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    doc = deepcopy(source)
    changes: list[dict[str, Any]] = []

    def section(parent: dict, name: str, path: str) -> dict:
        value = parent.get(name, {})
        if not isinstance(value, dict):
            raise AgentToolError(code="CONFIG_ERROR", message=f"{path} must be an object")
        return value

    def remove(parent: dict, key: str, path: str, valid) -> None:
        if key not in parent:
            return
        value = parent[key]
        if not valid(value):
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message=f"{path} has an unrecognized legacy value")
        del parent[key]
        changes.append({"path": path, "before": value, "action": "remove_inert_field"})

    accounts = section(doc, "accounts", "accounts")
    known_accounts: set[str] = set()
    for raw_account in accounts:
        try:
            normalized_account = normalize_account_label(raw_account)
        except ValueError as exc:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"accounts.<key> is not a valid account label: {exc}",
            ) from exc
        if normalized_account in known_accounts:
            raise AgentToolError(
                code="CONFIG_ERROR",
                message=f"duplicate account after normalization: {normalized_account}",
            )
        known_accounts.add(normalized_account)
    _validate_raw_retired_combo_fields(source, known_accounts=known_accounts)

    if "assistant" in doc:
        if "bot" in doc:
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message="both assistant and bot are configured; resolve the duplicate explicitly")
        assistant = section(doc, "assistant", "assistant")
        if "copilot" in assistant:
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message="assistant.copilot requires om bot migrate --dry-run first; switch migration does not migrate Bot storage")
        nested = section(assistant, "bot", "assistant.bot")
        remove(nested, "toolsets", "assistant.bot.toolsets", lambda v: isinstance(v, dict) and set(v) <= {"portfolio"} and all(isinstance(x, bool) for x in v.values()))
        remove(nested, "tool_loading_mode", "assistant.bot.tool_loading_mode", lambda v: v in ("eager", "directory"))
        if set(nested) - {"enabled", "read_markets"}:
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message="assistant.bot contains unsupported legacy fields")
        for parent, path in ((assistant, "assistant"), (nested, "assistant.bot")):
            if "enabled" in parent and not isinstance(parent["enabled"], bool):
                raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message=f"{path}.enabled must be a boolean")
        if "read_markets" in assistant and "read_markets" in nested:
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message="duplicate legacy read_markets configuration")
        enabled = assistant.get("enabled", True) and nested.get("enabled", False)
        unified = {key: value for key, value in assistant.items() if key not in {"enabled", "bot"}}
        unified.update({key: value for key, value in nested.items() if key != "enabled"})
        unified["enabled"] = enabled
        changes.append({"path": "assistant", "action": "unify_bot_config", "after_path": "bot",
                        "enabled_before": {"assistant": assistant.get("enabled", True), "bot": nested.get("enabled", False)},
                        "enabled_after": enabled})
        del doc["assistant"]
        doc["bot"] = unified
    for account, value in accounts.items():
        if isinstance(value, dict) and "holdings_account" in value:
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message=f"accounts.{account}.holdings_account is retired; verify account identity and remove it explicitly")
    trade_intake = section(doc, "trade_intake", "trade_intake")
    if "combo_reconciliation" in trade_intake:
        before_combo_recon = trade_intake.pop("combo_reconciliation")
        changes.append({
            "path": "trade_intake.combo_reconciliation",
            "before": before_combo_recon,
            "action": "remove_inert_field",
        })
    for container, path in _combo_yield_containers(doc):
        if "combo_yield" in container:
            before_combo_yield = container.pop("combo_yield")
            changes.append({
                "path": f"{path}.combo_yield",
                "before": before_combo_yield,
                "action": "remove_inert_field",
            })
    markets = section(doc, "markets", "markets")
    scopes = [("", doc)] + [(f"markets.{market}.", value) for market, value in markets.items() if isinstance(value, dict)]
    for prefix, scope in scopes:
        features = section(scope, "features", prefix + "features")
        wheel = section(features, "wheel", prefix + "features.wheel")
        remove(wheel, "enabled", prefix + "features.wheel.enabled", lambda v: isinstance(v, bool))
        notifications = section(scope, "notifications", prefix + "notifications")
        if "enabled" in notifications and not isinstance(notifications["enabled"], bool):
            raise AgentToolError(code="CONFIG_MIGRATION_CONFLICT", message=prefix + "notifications.enabled must be a boolean")
        daily = section(notifications, "daily_brief", prefix + "notifications.daily_brief")
        remove(daily, "enabled", prefix + "notifications.daily_brief.enabled", lambda v: isinstance(v, bool))
    # System templates store notification defaults under defaults, while YAML
    # authoring stores them at the root or inside a market override.
    display_scopes = scopes + [("defaults.", section(doc, "defaults", "defaults"))]
    for prefix, scope in display_scopes:
        notifications = section(scope, "notifications", prefix + "notifications")
        daily = section(notifications, "daily_brief", prefix + "notifications.daily_brief")
        remove(daily, "max_items_per_account", prefix + "notifications.daily_brief.max_items_per_account",
               lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 20)
        remove(daily, "max_actions_per_priority", prefix + "notifications.daily_brief.max_actions_per_priority",
               lambda v: isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 20)
    # Legacy omission meant true; market overrides inherit this explicit root value.
    notifications = doc.setdefault("notifications", {})
    if "enabled" not in notifications:
        notifications["enabled"] = True
        changes.append({"path": "notifications.enabled", "before": None, "after": True,
                        "action": "preserve_legacy_effective_value"})
    return doc, changes


def migrate_yaml_switches(*, repo_root: Path, config_path: str | Path | None = None,
                         runtime_root: str | Path | None = None, apply: bool = False,
                         confirm: bool = False, expected_source_sha256: str | None = None,
                         expected_preview_sha256: str | None = None) -> dict[str, Any]:
    source = Path(config_path or default_yaml_config_path(repo_root=repo_root)).expanduser().resolve()
    root = Path(runtime_root).expanduser().resolve() if runtime_root else source.parent
    before = config_source_sha256(source)
    candidate, changes = migrate_switch_document(load_yaml_config_file(source))
    if expected_source_sha256 is not None and expected_source_sha256 != before:
        raise AgentToolError(code="STALE_PREVIEW", message="authoring source changed after migration preview")
    transaction = publish_feature_document(repo_root=repo_root, config_path=source, config_doc=candidate,
                                           runtime_root=root, expected_source_sha256=before)
    identity = {"source": str(source), "runtime_root": str(root), "revision": transaction["source_revision"],
                "defaults": default_config_sha256(), "changes": changes}
    preview_sha = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if apply:
        if not confirm or not expected_source_sha256 or not expected_preview_sha256:
            raise AgentToolError(code="CONFIRMATION_REQUIRED", message="migration apply requires --confirm and both hashes from preview")
        if preview_sha != expected_preview_sha256:
            raise AgentToolError(code="STALE_PREVIEW", message="migration differs from confirmed preview")
        transaction = publish_feature_document(repo_root=repo_root, config_path=source, config_doc=candidate,
                                               runtime_root=root, apply=True, expected_source_sha256=before)
    return {"ok": True, "operation": "migrate_switches", "changes": changes, "changed": bool(changes),
            "preview_sha256": preview_sha, **transaction}
