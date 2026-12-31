"""Pure read-only optional SDK selection driven by effective OM configuration.

Determines whether optional SDKs (`requirements/feishu.txt` -> `lark-oapi` and
`requirements/longbridge.txt` -> `longbridge==5.3.0`) are required by the
effective deployment configuration without modifying any files or importing SDKs.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping

import yaml

from src.application.account_config import (
    ACCOUNT_TYPE_FUTU,
    ACCOUNT_TYPE_LONGBRIDGE,
    ACCOUNT_TYPES,
    accounts_from_config,
    account_settings_from_config,
    normalize_account_label,
    normalize_accounts,
)
from src.application.agent_tool_contracts import AgentToolError
from src.application.config_primitives import configured_markets
from src.application.runtime_paths import (
    read_runtime_root_record,
    resolve_runtime_root,
    runtime_root_record_path,
)
from src.application.settings.effective import DEFAULT_LOCAL_ENV_FILE, ENV_FILE_POINTER, build_effective_env


class OptionalSdkSelectionError(ValueError):
    code = "optional_sdk_selection_blocked"


def _read_json_object(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise OptionalSdkSelectionError(f"failed to read {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise OptionalSdkSelectionError(f"{label} must be a JSON object: {path}")
    return data


def _read_yaml_object(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(raw.splitlines(), start=1):
            if "\t" in line:
                raise OptionalSdkSelectionError(f"{label} must use spaces, not tabs ({path}:{line_no})")
        data = yaml.safe_load(raw)
    except OptionalSdkSelectionError:
        raise
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise OptionalSdkSelectionError(f"failed to read {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise OptionalSdkSelectionError(f"{label} must be a YAML mapping: {path}")
    return data


def _profile_enables_legacy_feishu_ws(profile: Mapping[str, Any] | None) -> bool:
    if not isinstance(profile, Mapping):
        return False
    feishu_ws = profile.get("feishu_ws")
    if isinstance(feishu_ws, bool):
        if feishu_ws:
            return True
    elif isinstance(feishu_ws, Mapping):
        enabled = feishu_ws.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise OptionalSdkSelectionError("service.profile.json feishu_ws.enabled must be a boolean")
        if enabled is True:
            return True
    elif feishu_ws is not None:
        raise OptionalSdkSelectionError("service.profile.json feishu_ws must be a boolean or object")

    for field in ("services", "units", "installed_units", "managed_units"):
        entries = profile.get(field)
        if not isinstance(entries, list):
            continue
        for item in entries:
            name = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(name, str) and name.strip() in {
                "options-monitor-feishu-ws.service",
                "com.options-monitor.feishu-ws",
            }:
                return True
    return False


def _extract_channels_feishu_receive(doc: Mapping[str, Any], *, label: str) -> tuple[bool, bool]:
    """Return (has_channels_section, feishu_receive_enabled)."""
    if "channels" not in doc:
        return False, False
    channels = doc.get("channels")
    if not isinstance(channels, Mapping):
        raise OptionalSdkSelectionError(f"{label}: channels must be an object")

    feishu_raw = channels.get("feishu")
    feishu_app_raw = channels.get("feishu_app")
    if feishu_raw is not None and feishu_app_raw is not None:
        raise OptionalSdkSelectionError(f"{label}: channels cannot define both feishu and feishu_app")
    selected = feishu_raw if feishu_raw is not None else feishu_app_raw
    if selected is None:
        return True, False
    if not isinstance(selected, Mapping):
        raise OptionalSdkSelectionError(f"{label}: channels.feishu must be an object")

    enabled = selected.get("enabled", False)
    receive_enabled = selected.get("receive_enabled", False)
    if not isinstance(enabled, bool):
        raise OptionalSdkSelectionError(f"{label}: channels.feishu.enabled must be a boolean")
    if not isinstance(receive_enabled, bool):
        raise OptionalSdkSelectionError(f"{label}: channels.feishu.receive_enabled must be a boolean")
    return True, bool(enabled and receive_enabled)


def _yaml_uses_longbridge(
    doc: Mapping[str, Any],
    *,
    label: str,
    allowed_markets: set[str] | None = None,
) -> bool:
    raw_accounts = doc.get("accounts")
    if raw_accounts is None:
        account_defs: dict[str, dict[str, Any]] = {}
    else:
        if not isinstance(raw_accounts, Mapping):
            raise OptionalSdkSelectionError(f"{label}: accounts must be an object")
        account_defs = {}
        for raw_name, raw_cfg in raw_accounts.items():
            try:
                norm_name = normalize_account_label(raw_name)
            except ValueError as exc:
                raise OptionalSdkSelectionError(f"{label}: invalid account name {raw_name!r}: {exc}") from exc
            if norm_name in account_defs:
                raise OptionalSdkSelectionError(f"{label}: duplicate account after normalization: {norm_name}")
            if raw_cfg is None:
                cfg_obj: Mapping[str, Any] = {}
            elif isinstance(raw_cfg, Mapping):
                cfg_obj = raw_cfg
            else:
                raise OptionalSdkSelectionError(f"{label}: accounts.{norm_name} must be an object")
            acct_type = str(cfg_obj.get("type", ACCOUNT_TYPE_FUTU) or ACCOUNT_TYPE_FUTU).strip().lower()
            if acct_type not in ACCOUNT_TYPES:
                raise OptionalSdkSelectionError(
                    f"{label}: accounts.{norm_name}.type must be one of: {', '.join(ACCOUNT_TYPES)}"
                )
            enabled = cfg_obj.get("enabled", True)
            if not isinstance(enabled, bool):
                raise OptionalSdkSelectionError(f"{label}: accounts.{norm_name}.enabled must be a boolean")
            account_defs[norm_name] = {"type": acct_type, "enabled": enabled}

    raw_markets = doc.get("markets")
    if raw_markets is None:
        return False
    if not isinstance(raw_markets, Mapping):
        raise OptionalSdkSelectionError(f"{label}: markets must be an object")

    for market_name in ("us", "hk"):
        if allowed_markets is not None and market_name not in allowed_markets:
            continue
        if (
            market_name in raw_markets
            and raw_markets[market_name] is not None
            and not isinstance(raw_markets[market_name], Mapping)
        ):
            raise OptionalSdkSelectionError(f"{label}: markets.{market_name} must be an object")

    markets_for_discovery = {
        key: dict(val) if isinstance(val, Mapping) else val
        for key, val in raw_markets.items()
    }
    found = False
    for market_name in configured_markets({"markets": markets_for_discovery}):
        if allowed_markets is not None and market_name not in allowed_markets:
            continue
        market_cfg = raw_markets[market_name]
        market_enabled = market_cfg.get("enabled", True)
        if not isinstance(market_enabled, bool):
            raise OptionalSdkSelectionError(f"{label}: markets.{market_name}.enabled must be a boolean")
        if not market_enabled:
            continue
        if "accounts" not in market_cfg:
            continue
        try:
            referenced = normalize_accounts(market_cfg.get("accounts"), fallback=(), strict=True)
        except ValueError as exc:
            raise OptionalSdkSelectionError(
                f"{label}: markets.{market_name}.accounts invalid: {exc}"
            ) from exc
        for acct in referenced:
            if acct not in account_defs:
                raise OptionalSdkSelectionError(
                    f"{label}: markets.{market_name}.accounts references undefined account: {acct}"
                )
            if account_defs[acct]["enabled"] and account_defs[acct]["type"] == ACCOUNT_TYPE_LONGBRIDGE:
                found = True
    return found


def _runtime_json_uses_longbridge(doc: Mapping[str, Any], *, label: str) -> bool:
    if "accounts" not in doc and "account_settings" not in doc:
        return False
    try:
        active_accounts = accounts_from_config(dict(doc))
        settings = account_settings_from_config(dict(doc))
    except ValueError as exc:
        raise OptionalSdkSelectionError(f"{label}: invalid account configuration: {exc}") from exc
    for acct in active_accounts:
        acct_cfg = settings.get(acct)
        if not isinstance(acct_cfg, Mapping):
            continue
        if acct_cfg.get("enabled", True) is False:
            continue
        if acct_cfg.get("type") == ACCOUNT_TYPE_LONGBRIDGE:
            return True
    return False


def _resolve_relative_path(raw: str, *, anchor_dir: Path) -> Path:
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    return (anchor_dir / candidate).resolve()


def _resolve_snapshot_yaml_path(
    raw: str,
    *,
    label: str,
    previous_dir: Path | None,
    effective_release_root: Path | None,
    runtime_root: Path,
) -> Path:
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if not resolved.is_file():
            raise OptionalSdkSelectionError(f"{label}: declared authoring YAML not found: {resolved}")
        return resolved

    if previous_dir is not None:
        resolved = (previous_dir / candidate).resolve()
        if not resolved.is_file():
            raise OptionalSdkSelectionError(
                f"{label}: declared relative authoring YAML not found under previous_dir: {resolved}"
            )
        return resolved

    matches: set[Path] = set()
    checked: list[Path] = []
    for base in (effective_release_root, runtime_root):
        if base is None:
            continue
        resolved = (base / candidate).resolve()
        if resolved not in checked:
            checked.append(resolved)
        if resolved.is_file():
            matches.add(resolved)
    if len(matches) > 1:
        ordered = ", ".join(str(p) for p in sorted(matches))
        raise OptionalSdkSelectionError(
            f"{label}: ambiguous relative config_yaml_path {raw!r} resolves to multiple files: {ordered}"
        )
    if not matches:
        searched = ", ".join(str(p) for p in checked)
        raise OptionalSdkSelectionError(
            f"{label}: declared relative authoring YAML {raw!r} not found ({searched})"
        )
    return next(iter(matches))


def bot_snapshot_counter_evidence(doc: Mapping[str, Any]) -> bool:
    """Return True when _resolved/_generated carries explicit non-Bot, non-YAML, or market-identity counter-evidence."""
    resolved = doc.get("_resolved") if isinstance(doc.get("_resolved"), Mapping) else {}
    generated = doc.get("_generated") if isinstance(doc.get("_generated"), Mapping) else {}
    for meta in (resolved, generated):
        fmt = str(meta.get("source_format") or "").strip().lower()
        if fmt and fmt != "yaml":
            return True
        if str(meta.get("market") or "").strip():
            return True
        schema = str(meta.get("runtime_schema") or "").strip().lower()
        if schema and not schema.startswith("bot-config-"):
            return True
    sources = generated.get("sources")
    if isinstance(sources, list):
        for entry in sources:
            if isinstance(entry, Mapping) and str(entry.get("role") or "").strip() == "market_user":
                return True
    return False


def _extract_snapshot_yaml_claim(
    doc: Mapping[str, Any],
    *,
    label: str,
    previous_dir: Path | None,
    effective_release_root: Path | None,
    runtime_root: Path,
    bot: bool = False,
) -> tuple[bool, Path | None]:
    resolved_raw = doc.get("_resolved")
    generated_raw = doc.get("_generated")
    if resolved_raw is not None and not isinstance(resolved_raw, Mapping):
        raise OptionalSdkSelectionError(f"{label}: _resolved must be an object")
    if generated_raw is not None and not isinstance(generated_raw, Mapping):
        raise OptionalSdkSelectionError(f"{label}: _generated must be an object")
    resolved: Mapping[str, Any] = resolved_raw if isinstance(resolved_raw, Mapping) else {}
    generated: Mapping[str, Any] = generated_raw if isinstance(generated_raw, Mapping) else {}
    source_format = str(generated.get("source_format") or resolved.get("source_format") or "").strip().lower()
    raw_candidates: list[str] = []
    for section_name, section in (("_resolved", resolved), ("_generated", generated)):
        raw_path = section.get("config_yaml_path")
        if raw_path is None:
            continue
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise OptionalSdkSelectionError(f"{label}: {section_name}.config_yaml_path must be a non-empty string")
        raw_candidates.append(raw_path.strip())
    target_roles = ("config_yaml",) if bot else ("market_user", "config_yaml")
    sources = generated.get("sources")
    if sources is not None and not isinstance(sources, list):
        raise OptionalSdkSelectionError(f"{label}: _generated.sources must be a list")
    if isinstance(sources, list):
        for entry in sources:
            if isinstance(entry, Mapping) and str(entry.get("role") or "").strip() in target_roles:
                candidate = str(entry.get("path") or "").strip()
                if candidate:
                    raw_candidates.append(candidate)
    claims_yaml = (source_format == "yaml") or bool(raw_candidates)
    if not claims_yaml:
        return False, None
    if not raw_candidates:
        raise OptionalSdkSelectionError(f"{label}: declares YAML source but config_yaml_path is missing")
    resolved_paths = {
        _resolve_snapshot_yaml_path(
            raw,
            label=label,
            previous_dir=previous_dir,
            effective_release_root=effective_release_root,
            runtime_root=runtime_root,
        )
        for raw in raw_candidates
    }
    if len(resolved_paths) > 1:
        ordered = ", ".join(str(p) for p in sorted(resolved_paths))
        raise OptionalSdkSelectionError(
            f"{label}: conflicting YAML source paths within snapshot metadata: {ordered}"
        )
    return True, next(iter(resolved_paths))


def _validate_snapshot_market_identity(
    doc: Mapping[str, Any],
    *,
    expected_market: str,
    label: str,
) -> None:
    if "market" in doc:
        top_market = str(doc.get("market") or "").strip().lower()
        if top_market not in {"us", "hk"} or top_market != expected_market:
            raise OptionalSdkSelectionError(
                f"{label}: market mismatch (expected {expected_market}, got {top_market or 'missing'})"
            )
    generated = doc.get("_generated")
    if generated is not None:
        if not isinstance(generated, Mapping):
            raise OptionalSdkSelectionError(f"{label}: _generated must be an object")
        gen_market = str(generated.get("market") or "").strip().lower()
        if gen_market not in {"us", "hk"} or gen_market != expected_market:
            raise OptionalSdkSelectionError(
                f"{label}: _generated.market mismatch (expected {expected_market}, got {gen_market or 'missing'})"
            )
    resolved = doc.get("_resolved")
    if resolved is not None:
        if not isinstance(resolved, Mapping):
            raise OptionalSdkSelectionError(f"{label}: _resolved must be an object")
        if "market" in resolved:
            res_market = str(resolved.get("market") or "").strip().lower()
            if res_market not in {"us", "hk"} or res_market != expected_market:
                raise OptionalSdkSelectionError(
                    f"{label}: _resolved.market mismatch (expected {expected_market}, got {res_market or 'missing'})"
                )


def _derive_profile_market_targets(
    profile: Mapping[str, Any],
    *,
    anchor_dir: Path,
) -> tuple[list[dict[str, Any]], Path | None, list[Path]]:
    """Mirror service_upgrade._profile_runtime_config_targets market/source precedence."""
    raw_markets = profile.get("markets")
    if raw_markets is not None and not isinstance(raw_markets, list):
        raise OptionalSdkSelectionError("service.profile.json markets must be a list")
    markets = (
        [str(item).strip().lower() for item in raw_markets if str(item).strip()]
        if isinstance(raw_markets, list)
        else []
    )

    authoring = profile.get("config_authoring")
    if authoring is not None and not isinstance(authoring, Mapping):
        raise OptionalSdkSelectionError("service.profile.json config_authoring must be an object")
    authoring_map: Mapping[str, Any] = authoring if isinstance(authoring, Mapping) else {}
    authoring_source = str(authoring_map.get("source") or "").strip().lower()
    raw_authoring_yaml = authoring_map.get("config_yaml")
    authoring_yaml: Path | None = None
    if raw_authoring_yaml is not None:
        if not isinstance(raw_authoring_yaml, str) or not raw_authoring_yaml.strip():
            raise OptionalSdkSelectionError("service.profile.json config_authoring.config_yaml must be a string")
        authoring_yaml = _resolve_relative_path(raw_authoring_yaml, anchor_dir=anchor_dir)
        if not authoring_yaml.is_file():
            raise OptionalSdkSelectionError(f"configured config.yaml not found: {authoring_yaml}")
    raw_authoring_markets = authoring_map.get("markets")
    if raw_authoring_markets is not None and not isinstance(raw_authoring_markets, list):
        raise OptionalSdkSelectionError("service.profile.json config_authoring.markets must be a list")
    authoring_markets = (
        {str(item).strip().lower() for item in raw_authoring_markets if str(item).strip()}
        if isinstance(raw_authoring_markets, list)
        else set(markets)
    )

    cfg_paths = profile.get("config_paths")
    if cfg_paths is not None and not isinstance(cfg_paths, Mapping):
        raise OptionalSdkSelectionError("service.profile.json config_paths must be an object")
    cfg_paths_map: Mapping[str, Any] = cfg_paths if isinstance(cfg_paths, Mapping) else {}

    cfg_sources = profile.get("config_sources")
    if cfg_sources is not None and not isinstance(cfg_sources, Mapping):
        raise OptionalSdkSelectionError("service.profile.json config_sources must be an object")
    cfg_sources_map: Mapping[str, Any] = cfg_sources if isinstance(cfg_sources, Mapping) else {}

    effective_markets = markets or [
        str(k).strip().lower() for k in cfg_paths_map if str(k).strip().lower() in {"us", "hk"}
    ]
    targets: list[dict[str, Any]] = []
    for market in effective_markets:
        if market not in {"us", "hk"}:
            continue
        raw_path = cfg_paths_map.get(market)
        resolved_cfg: Path | None = None
        if raw_path is not None:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise OptionalSdkSelectionError(f"service.profile.json config_paths.{market} must be a string")
            resolved_cfg = _resolve_relative_path(raw_path, anchor_dir=anchor_dir)
        raw_ms = cfg_sources_map.get(market)
        if raw_ms is not None and not isinstance(raw_ms, Mapping):
            raise OptionalSdkSelectionError(f"service.profile.json config_sources.{market} must be an object")
        ms_map: Mapping[str, Any] = raw_ms if isinstance(raw_ms, Mapping) else {}
        ms_source = str(ms_map.get("source") or "").strip().lower()
        ms_raw_yaml = ms_map.get("config_yaml")
        if ms_raw_yaml is not None and (not isinstance(ms_raw_yaml, str) or not ms_raw_yaml.strip()):
            raise OptionalSdkSelectionError(
                f"service.profile.json config_sources.{market}.config_yaml must be a string"
            )

        entry: dict[str, Any] = {"market": market, "config_path": str(resolved_cfg) if resolved_cfg else ""}
        if ms_raw_yaml and (not ms_source or ms_source == "yaml"):
            ms_yaml = _resolve_relative_path(ms_raw_yaml, anchor_dir=anchor_dir)
            if not ms_yaml.is_file():
                raise OptionalSdkSelectionError(
                    f"configured config_sources.{market}.config_yaml not found: {ms_yaml}"
                )
            entry["source"] = "yaml"
            entry["config_yaml"] = str(ms_yaml)
        elif (
            authoring_yaml is not None
            and (not authoring_source or authoring_source == "yaml")
            and (not authoring_markets or market in authoring_markets)
        ):
            entry["source"] = "yaml"
            entry["config_yaml"] = str(authoring_yaml)
        else:
            entry["source"] = "json"
        targets.append(entry)

    bot_json_paths: list[Path] = []
    raw_bot_path = profile.get("bot_config_path")
    if isinstance(raw_bot_path, str) and raw_bot_path.strip():
        bp = _resolve_relative_path(raw_bot_path, anchor_dir=anchor_dir)
        if bp.exists() or bp.is_symlink():
            bot_json_paths.append(bp)

    return targets, authoring_yaml, bot_json_paths


def resolve_optional_sdk_selection(
    *,
    runtime_root: str | Path | None,
    profile: Mapping[str, Any] | None = None,
    previous_dir: str | Path | None = None,
    effective_release_root: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve required optional SDKs (`feishu`, `longbridge`) purely from effective configuration."""
    if runtime_root is None or not str(runtime_root).strip():
        return {
            "include_feishu": False,
            "include_longbridge": False,
            "runtime_root": None,
            "sources": [],
            "reasons": ["no_runtime_root"],
        }

    root = Path(runtime_root).expanduser().resolve()
    resolved_previous_dir = Path(previous_dir).expanduser().resolve() if previous_dir is not None else None
    resolved_release_root = (
        Path(effective_release_root).expanduser().resolve() if effective_release_root is not None else None
    )
    anchor_dir = resolved_previous_dir if resolved_previous_dir is not None else root
    sources: list[str] = []
    reasons: list[str] = []

    def _add_source(p: Path) -> None:
        text = str(p)
        if text not in sources:
            sources.append(text)

    effective_profile: Mapping[str, Any] | None = profile
    profile_path = root / "service.profile.json"
    if effective_profile is None and (profile_path.exists() or profile_path.is_symlink()):
        effective_profile = _read_json_object(profile_path, label="service.profile.json")
        _add_source(profile_path)

    legacy_feishu = _profile_enables_legacy_feishu_ws(effective_profile)
    profile_declares_market_scope = isinstance(effective_profile, Mapping) and any(
        key in effective_profile for key in ("markets", "config_paths", "config_sources", "config_authoring")
    )

    yaml_cache: dict[Path, dict[str, Any]] = {}

    def _load_yaml_cached(yp: Path) -> dict[str, Any]:
        if yp not in yaml_cache:
            yaml_cache[yp] = _read_yaml_object(yp, label=yp.name)
        _add_source(yp)
        return yaml_cache[yp]

    include_feishu = False
    include_longbridge = False
    has_channels_section = False

    if profile_declares_market_scope:
        assert effective_profile is not None
        resolved_market_targets, profile_authoring_yaml, bot_json_paths = _derive_profile_market_targets(
            effective_profile, anchor_dir=anchor_dir
        )
        bot_yaml_paths: list[Path] = [profile_authoring_yaml] if profile_authoring_yaml is not None else []
        if not bot_json_paths:
            for candidate in (root / "resolved" / "config.bot.json", root / "config.bot.json"):
                if candidate.exists() or candidate.is_symlink():
                    bot_json_paths.append(candidate)
                    break

        loaded_bot_jsons: list[tuple[Path, dict[str, Any]]] = []
        for bp in bot_json_paths:
            doc = _read_json_object(bp, label=bp.name)
            loaded_bot_jsons.append((bp, doc))
            _add_source(bp)

        yaml_markets_by_path: dict[Path, set[str]] = {}
        for item in resolved_market_targets:
            market = item["market"]
            if item["source"] == "yaml":
                yp = Path(item["config_yaml"])
                yaml_markets_by_path.setdefault(yp, set()).add(market)
            elif item["config_path"]:
                cp = Path(item["config_path"])
                if cp.exists() or cp.is_symlink():
                    market_doc = _read_json_object(cp, label=cp.name)
                    _add_source(cp)
                    if _runtime_json_uses_longbridge(market_doc, label=str(cp)):
                        include_longbridge = True
                        reasons.append(f"{cp.name}:active_longbridge_account")

        seed_bot_yamls = not bot_yaml_paths
        for yp, allowed in yaml_markets_by_path.items():
            ydoc = _load_yaml_cached(yp)
            if _yaml_uses_longbridge(ydoc, label=str(yp), allowed_markets=allowed):
                include_longbridge = True
                reasons.append(f"{yp.name}:active_longbridge_account")
            if seed_bot_yamls and yp not in bot_yaml_paths:
                bot_yaml_paths.append(yp)

        for yp in bot_yaml_paths:
            ydoc = _load_yaml_cached(yp)
            has_yaml_channels, yaml_feishu = _extract_channels_feishu_receive(ydoc, label=str(yp))
            if has_yaml_channels:
                has_channels_section = True
            if yaml_feishu:
                include_feishu = True
                reasons.append(f"{yp.name}:channels.feishu.receive_enabled")

        if not has_channels_section:
            for p, bot_doc in loaded_bot_jsons:
                has_bot_channels, bot_feishu = _extract_channels_feishu_receive(bot_doc, label=str(p))
                if has_bot_channels:
                    has_channels_section = True
                    if bot_feishu:
                        include_feishu = True
                        reasons.append(f"{p.name}:channels.feishu.receive_enabled")
                    break

        if not has_channels_section and legacy_feishu:
            include_feishu = True
            reasons.append("service.profile.json:legacy_feishu_ws")
    else:
        # No profile market scope: validate every existing runtime JSON, Bot JSON,
        # runtime_root/config.yaml, and snapshot-declared authoring YAML, then take
        # the conservative union for Longbridge and Feishu separately (no YAML shadows JSON).
        authoring_yamls: list[Path] = []
        seen_yamls: set[Path] = set()

        def _register_yaml(yp: Path) -> None:
            resolved_yp = yp.resolve()
            if resolved_yp not in seen_yamls:
                seen_yamls.add(resolved_yp)
                authoring_yamls.append(resolved_yp)

        for market in ("us", "hk"):
            p = root / f"config.{market}.json"
            if not (p.exists() or p.is_symlink()):
                continue
            doc = _read_json_object(p, label=p.name)
            _validate_snapshot_market_identity(doc, expected_market=market, label=p.name)
            _add_source(p)
            if _runtime_json_uses_longbridge(doc, label=str(p)):
                include_longbridge = True
                reasons.append(f"{p.name}:active_longbridge_account")
            claims_yaml, snap_yaml = _extract_snapshot_yaml_claim(
                doc,
                label=p.name,
                previous_dir=resolved_previous_dir,
                effective_release_root=resolved_release_root,
                runtime_root=root,
                bot=False,
            )
            if claims_yaml and snap_yaml is not None:
                _register_yaml(snap_yaml)

        bot_candidates: list[Path] = []
        if isinstance(effective_profile, Mapping):
            raw_bot_path = effective_profile.get("bot_config_path")
            if isinstance(raw_bot_path, str) and raw_bot_path.strip():
                bot_candidates.append(_resolve_relative_path(raw_bot_path, anchor_dir=anchor_dir))
        bot_candidates.extend([root / "resolved" / "config.bot.json", root / "config.bot.json"])

        seen_bots: set[Path] = set()
        for candidate in bot_candidates:
            if not (candidate.exists() or candidate.is_symlink()):
                continue
            resolved_bot = candidate.resolve()
            if resolved_bot in seen_bots:
                continue
            seen_bots.add(resolved_bot)
            bot_doc = _read_json_object(candidate, label=candidate.name)
            _add_source(candidate)
            claims_bot_yaml, bot_yaml = _extract_snapshot_yaml_claim(
                bot_doc,
                label=candidate.name,
                previous_dir=resolved_previous_dir,
                effective_release_root=resolved_release_root,
                runtime_root=root,
                bot=True,
            )
            if claims_bot_yaml and bot_yaml is not None:
                _register_yaml(bot_yaml)
            bot_has_channels, bot_feishu = _extract_channels_feishu_receive(bot_doc, label=str(candidate))
            if bot_has_channels:
                has_channels_section = True
            if bot_feishu:
                include_feishu = True
                reasons.append(f"{candidate.name}:channels.feishu.receive_enabled")

        assistant_candidate = root / "config.assistant.json"
        if assistant_candidate.exists() or assistant_candidate.is_symlink():
            resolved_assistant = assistant_candidate.resolve()
            if resolved_assistant not in seen_bots:
                seen_bots.add(resolved_assistant)
                assistant_doc = _read_json_object(assistant_candidate, label=assistant_candidate.name)
                if not bot_snapshot_counter_evidence(assistant_doc):
                    claims_assistant_yaml, assistant_yaml = _extract_snapshot_yaml_claim(
                        assistant_doc,
                        label=assistant_candidate.name,
                        previous_dir=resolved_previous_dir,
                        effective_release_root=resolved_release_root,
                        runtime_root=root,
                        bot=True,
                    )
                    if claims_assistant_yaml and assistant_yaml is not None:
                        _add_source(assistant_candidate)
                        _register_yaml(assistant_yaml)
                        asst_has_channels, asst_feishu = _extract_channels_feishu_receive(
                            assistant_doc, label=str(assistant_candidate)
                        )
                        if asst_has_channels:
                            has_channels_section = True
                        if asst_feishu:
                            include_feishu = True
                            reasons.append(f"{assistant_candidate.name}:channels.feishu.receive_enabled")

        default_yaml = root / "config.yaml"
        if default_yaml.exists() or default_yaml.is_symlink():
            if not default_yaml.is_file():
                raise OptionalSdkSelectionError(f"config.yaml is not a readable file: {default_yaml}")
            _register_yaml(default_yaml)

        for yp in authoring_yamls:
            ydoc = _load_yaml_cached(yp)
            if _yaml_uses_longbridge(ydoc, label=str(yp)):
                include_longbridge = True
                reasons.append(f"{yp.name}:active_longbridge_account")
            yaml_has_channels, yaml_feishu = _extract_channels_feishu_receive(ydoc, label=str(yp))
            if yaml_has_channels:
                has_channels_section = True
            if yaml_feishu:
                include_feishu = True
                reasons.append(f"{yp.name}:channels.feishu.receive_enabled")

        if not has_channels_section and legacy_feishu:
            include_feishu = True
            reasons.append("service.profile.json:legacy_feishu_ws")

    return {
        "include_feishu": bool(include_feishu),
        "include_longbridge": bool(include_longbridge),
        "runtime_root": str(root),
        "sources": sources,
        "reasons": reasons,
    }


def resolve_install_effective_sdk_selection(
    *,
    prefix: str | Path,
    effective_release_root: str | Path,
    install_cli: bool,
    environ: Mapping[str, str] | None = None,
    user_home: str | Path | None = None,
    previous_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve effective runtime root and optional SDK selection for scripts/install.sh.

    - `--no-install-cli` (install_cli=False): strictly isolated to `<prefix>/runtime`;
      never reads OM_RUNTIME_ROOT, OM_ENV_FILE, release local env file, or user runtime-root record.
    - `--install-cli` (install_cli=True): aligns with runtime_paths.resolve_runtime_root()
      and settings.bootstrap_process_env(): effective env (OM_ENV_FILE / release local
      .env/options-monitor.env / process env) OM_RUNTIME_ROOT -> user runtime-root record ->
      repo_default (`effective_release_root`), never implicitly picking `<prefix>/runtime`.
    - When `prefix/current` is a directory (and `previous_dir` is omitted), its resolved path
      serves as `previous_dir` for relative snapshot `config_yaml_path` resolution.
    """
    prefix_path = Path(prefix).expanduser().resolve()
    release_path = Path(effective_release_root).expanduser().resolve()
    if previous_dir is not None:
        resolved_previous_dir: Path | None = Path(previous_dir).expanduser().resolve()
    else:
        current_path = prefix_path / "current"
        resolved_previous_dir = current_path.resolve() if current_path.is_dir() else None

    if not install_cli:
        isolated_root = prefix_path / "runtime"
        selection = resolve_optional_sdk_selection(
            runtime_root=isolated_root,
            previous_dir=resolved_previous_dir,
            effective_release_root=release_path,
        )
        return {
            **selection,
            "runtime_root_source": "isolated_prefix_runtime",
        }

    base_env = {str(k): str(v) for k, v in (environ if environ is not None else os.environ).items()}
    effective = build_effective_env(
        repo_root=release_path,
        environ=base_env,
        include_local_env_file=True,
    )
    if effective.env_file_error_kind is not None:
        explicit_env_file = bool(str(base_env.get(ENV_FILE_POINTER) or "").strip())
        local_env_path = release_path / DEFAULT_LOCAL_ENV_FILE
        if explicit_env_file or local_env_path.exists() or local_env_path.is_symlink():
            raise OptionalSdkSelectionError(
                f"unreadable or invalid effective env file ({effective.env_file}): {effective.env_file_error_kind}"
            )

    home_path = Path(user_home).expanduser() if user_home is not None else Path.home()
    env_root = str(effective.values.get("OM_RUNTIME_ROOT") or "").strip()
    if env_root:
        resolved_root = Path(env_root).expanduser().resolve()
        source = "env:OM_RUNTIME_ROOT"
    else:
        record = runtime_root_record_path(user_home=home_path)
        if record.exists() or record.is_symlink():
            try:
                resolved_root = read_runtime_root_record(record, require_config=True)
            except AgentToolError as exc:
                raise OptionalSdkSelectionError(
                    f"invalid user runtime-root record ({record}): {exc.details.get('reason') or exc.message}"
                ) from exc
            source = "user_record"
        else:
            resolution = resolve_runtime_root(
                repo_root=release_path,
                environ=effective.values,
                user_home=home_path,
            )
            resolved_root = resolution.runtime_root
            source = resolution.source

    selection = resolve_optional_sdk_selection(
        runtime_root=resolved_root,
        previous_dir=resolved_previous_dir,
        effective_release_root=release_path,
    )
    return {
        **selection,
        "runtime_root_source": source,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve optional SDK selection from effective OM config")
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--release-root", required=True)
    parser.add_argument("--install-cli", choices=("0", "1"), required=True)
    args = parser.parse_args(argv)
    try:
        result = resolve_install_effective_sdk_selection(
            prefix=args.prefix,
            effective_release_root=args.release_root,
            install_cli=args.install_cli == "1",
        )
    except OptionalSdkSelectionError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
