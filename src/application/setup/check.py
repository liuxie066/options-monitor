from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

from src.application.agent_tool_config import load_runtime_config
from src.application.agent_tool_contracts import AgentToolError
from src.application import runtime_bundle
from src.application.bot.control.config_loader import (
    default_bot_config_path,
    load_bot_config,
    load_bot_config_with_status,
)
from src.application.bot.control.settings import BotSettings
from src.application.channels.plugins import (
    CHANNEL_PLUGIN_IDS,
    channel_activity_enabled,
    channel_plugin_installed,
)
from src.application.config_yaml import load_yaml_config_file, resolve_yaml_bot_config
from src.application.config_yaml_init import DEFAULT_FUTU_ACCOUNT_ID
from src.application.inbound_audit_paths import default_audit_db_path
from src.application.platform_profile import PlatformProfile, current_platform_profile
from src.application.runtime_config_readiness import evaluate_runtime_config_readiness
from src.application.runtime_config_freshness import configured_runtime_markets
from src.application.runtime_paths import resolve_runtime_root
from src.application.settings import build_effective_env, diagnose_effective_settings
from src.infrastructure.futu_gateway import inspect_futu_sdk_earnings_calendar_capability
from src.infrastructure.private_storage import validate_private_sqlite_target


def load_bot_llm_config(*, config_path: str | Path, require_config: bool = True) -> tuple[dict[str, Any] | None, str | None]:
    """Optional lazy bridge to legacy model config loader; tolerates missing legacy module."""
    try:
        from src.application.bot.model_config import load_bot_llm_config as _load
    except ImportError:
        return None, "legacy_model_module_unavailable"
    return _load(config_path=config_path, require_config=require_config)


def run_setup_check(
    *,
    repo_root: str | Path,
    markets: Iterable[str] | None = None,
    env_file: str | Path | None = None,
    include_local_env_file: bool = True,
) -> dict[str, Any]:
    root = Path(repo_root).expanduser().resolve()
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, message: str, value: Any | None = None, hint: str | None = None) -> None:
        item: dict[str, Any] = {"name": name, "status": status, "message": message}
        if value is not None:
            item["value"] = value
        if hint:
            item["hint"] = hint
        checks.append(item)

    version = _read_text(root / "VERSION")
    profile = current_platform_profile()
    add(
        "platform",
        "ok" if profile.platform in {"linux", "macos"} else "warn",
        f"{profile.platform} platform profile selected" if profile.platform in {"linux", "macos"} else "unsupported platform; service setup is manual",
        profile.to_dict(),
        hint="Use Linux or macOS for managed service deployment." if profile.platform == "other" else None,
    )

    add(
        "install.repo",
        "ok" if (root / "om").exists() and (root / "src").is_dir() else "error",
        "options-monitor repository layout is present" if (root / "om").exists() and (root / "src").is_dir() else "options-monitor repository layout is incomplete",
        {"repo_root": str(root), "version": version or None},
    )

    bundle_declared = any(path.exists() or path.is_symlink() for path in (root / runtime_bundle.MANIFEST, root / "runtime"))
    bundle_repair = "Reinstall options-monitor with scripts/install.sh."
    if bundle_declared:
        try:
            manifest = runtime_bundle.load_manifest(
                root, expected_platform=runtime_bundle.current_platform(), verify_files=True,
            )
        except runtime_bundle.RuntimeBundleError as exc:
            add("install.runtime_bundle", "error", str(exc), hint=bundle_repair)
        else:
            add("install.runtime_bundle", "ok", "declared runtime bundle is valid", {
                "python": sys.executable, "bundled_python": str(root / manifest["python"]["executable"]),
                "version": manifest["version"], "platform": manifest["platform"],
            })
    else:
        venv_python = root / ".venv" / "bin" / "python"
        add(
            "install.venv",
            "ok" if venv_python.exists() else "warn",
            "repo-local virtualenv is present" if venv_python.exists() else "repo-local virtualenv is missing; om will fall back to system python",
            {"python": sys.executable, "repo_venv_python": str(venv_python)},
            hint="Run scripts/install.sh or create .venv and install requirements.txt with constraints.txt." if not venv_python.exists() else None,
        )

    runtime_imports = ["pandas", "futu"]
    missing_deps = [name for name in runtime_imports if importlib.util.find_spec(name) is None]
    add(
        "install.dependencies",
        "ok" if not missing_deps else "error",
        "required Python imports are available" if not missing_deps else "required Python imports are missing",
        {"missing": missing_deps, "checked": runtime_imports} if missing_deps else {"checked": runtime_imports},
        hint=(bundle_repair if bundle_declared else "./.venv/bin/pip install -r requirements.txt -c constraints.txt") if missing_deps else None,
    )

    earnings_calendar_capability = inspect_futu_sdk_earnings_calendar_capability()
    earnings_calendar_supported = bool(earnings_calendar_capability.get("supported"))
    minimum_futu_version = str(earnings_calendar_capability.get("minimum_version") or "10.9.6908")
    add(
        "install.futu_earnings_calendar",
        "ok" if earnings_calendar_supported else "error",
        (
            "Futu SDK earnings-calendar capability is available"
            if earnings_calendar_supported
            else "Futu SDK earnings-calendar capability is unavailable"
        ),
        earnings_calendar_capability,
        hint=(
            None
            if earnings_calendar_supported
            else (bundle_repair + " Use an OpenD build that supports get_earnings_calendar." if bundle_declared
                  else f"Install futu-api>={minimum_futu_version} and use an OpenD build that supports get_earnings_calendar.")
        ),
    )

    server_deps_available = importlib.util.find_spec("lark_oapi") is not None
    add(
        "install.server_dependencies",
        "ok" if server_deps_available else "info",
        "Feishu WebSocket SDK (lark-oapi) is installed" if server_deps_available else "Feishu WebSocket SDK (lark-oapi) is optional; install it before running Feishu long-connection inbound",
        {
            "lark_oapi": server_deps_available,
            "needed_for": ["inbound.feishu_ws", "service render --include-feishu-ws"],
        },
        hint=(bundle_repair if bundle_declared else "./.venv/bin/pip install -r requirements/feishu.txt -c constraints/server.txt") if not server_deps_available else None,
    )

    from src.application.plugin_runtime import detect_retired_plugin_distributions

    retired_plugin_dists = detect_retired_plugin_distributions()
    if retired_plugin_dists:
        retired_names = ", ".join(f"{item['distribution']}=={item['version']}" for item in retired_plugin_dists)
        add(
            "install.retired_plugin_distributions",
            "warn",
            f"retired external plugin distributions remain installed: {retired_names}",
            {"retired_distributions": retired_plugin_dists},
            hint="Uninstall retired om-*-plugin packages or recreate .venv; all seven official capabilities are now built into OM.",
        )

    effective_env = build_effective_env(
        repo_root=root,
        env_file=env_file,
        include_local_env_file=include_local_env_file,
    )
    runtime = resolve_runtime_root(repo_root=root, environ=effective_env.values, user_home=Path.home())
    try:
        configured_markets = configured_runtime_markets(runtime.runtime_root)
    except AgentToolError as exc:
        configured_markets = []
        add("config.authoring", "error", exc.message)
    selected_markets = _normalize_markets(markets) if markets is not None else configured_markets or ["us", "hk"]

    bot_config = default_bot_config_path(repo_root=root, runtime_root=runtime.runtime_root)
    source_path = runtime.runtime_root / "config.yaml"
    has_source_yaml = source_path.exists() or source_path.is_symlink()
    bot_disabled = False
    source_bot_explicitly_disabled = False
    validated_bot: dict[str, Any] | None = None
    validated_bot_settings: BotSettings | None = None
    channel_bot_config: dict[str, Any] | None = None
    deterministic_config_error: str | None = None
    channel_error: str | None = None
    model_raw, model_error = None, None
    expected_bot_config: dict[str, Any] | None = None
    try:
        if has_source_yaml:
            authoring = load_yaml_config_file(source_path)
            # An explicit source opt-out does not need a generated snapshot or model.
            source_bot_explicitly_disabled = (
                isinstance(authoring.get("bot"), dict)
                and authoring["bot"].get("enabled") is False
            )
            bot_disabled = source_bot_explicitly_disabled
            if not bot_disabled:
                expected_bot_config, _ = resolve_yaml_bot_config(repo_root=root, config_path=source_path)
                bot_disabled = expected_bot_config["bot"].get("enabled") is False
        if not bot_disabled:
            bot_document = json.loads(bot_config.read_text(encoding="utf-8"))
            if expected_bot_config is None:
                bot_disabled = (isinstance(bot_document, dict)
                                and isinstance(bot_document.get("bot"), dict)
                                and bot_document["bot"].get("enabled") is False)
            if not bot_disabled:
                _, validated_bot = load_bot_config(config_path=bot_config, repo_root=root)
                if expected_bot_config is not None and not _bot_snapshot_matches_expected(
                    validated_bot, expected_bot_config
                ):
                    deterministic_config_error = "stale_bot_config"
                    model_error = "stale_bot_config"
                if deterministic_config_error is None:
                    validated_bot_settings = BotSettings.from_runtime_config(validated_bot)
                    if expected_bot_config is None or _bot_snapshot_matches_expected(
                        validated_bot, expected_bot_config, include_channels=True
                    ):
                        channel_bot_config = validated_bot
                    else:
                        channel_error = "stale_bot_config"
        if not bot_disabled and model_error is None:
            model_raw, model_error = load_bot_llm_config(config_path=bot_config, require_config=True)
    except FileNotFoundError:
        deterministic_config_error = "bot_config_not_found"
        model_error = "bot_config_not_found"
    except (AgentToolError, OSError, UnicodeError, ValueError, SystemExit):
        deterministic_config_error = "invalid_bot_config"
        model_error = "invalid_bot_config"
    channels_skipped = source_bot_explicitly_disabled if has_source_yaml else bot_disabled
    if not channels_skipped and channel_bot_config is None:
        if expected_bot_config is not None and bot_disabled:
            try:
                _, snapshot_bot, snapshot_loaded = load_bot_config_with_status(
                    config_path=bot_config,
                    repo_root=root,
                    missing_ok=True,
                )
            except (AgentToolError, OSError, UnicodeError, ValueError, SystemExit):
                channel_error = "invalid_bot_config"
            else:
                if not snapshot_loaded:
                    channel_error = "bot_config_not_found"
                elif _bot_snapshot_matches_expected(
                    snapshot_bot, expected_bot_config, include_channels=True
                ):
                    channel_bot_config = snapshot_bot
                else:
                    channel_error = "stale_bot_config"
        elif channel_error is None:
            channel_error = deterministic_config_error
    deterministic_config_valid = (
        not bot_disabled
        and validated_bot is not None
        and validated_bot_settings is not None
        and deterministic_config_error is None
    )
    bot_enabled = bool(validated_bot_settings.enabled) if deterministic_config_valid and validated_bot_settings is not None else False
    deterministic_config_disabled = bot_disabled or (deterministic_config_valid and not bot_enabled)
    deterministic_config_ok = deterministic_config_valid and bot_enabled
    channel_config_valid = not channels_skipped and channel_bot_config is not None
    channel_names = tuple(sorted(CHANNEL_PLUGIN_IDS))
    installed_channels = {name: channel_plugin_installed(name) for name in channel_names}
    receive_channels = {
        name: (
            channel_activity_enabled(channel_bot_config, name, activity="receive")
            if channel_config_valid and channel_bot_config is not None
            else False
        )
        for name in channel_names
    }
    ready_channels = [name for name in channel_names if installed_channels[name] and receive_channels[name]]
    channel_diagnostics = {
        "ok": bool(channel_config_valid and ready_channels),
        "skipped": channels_skipped,
        "installed": installed_channels,
        "receive_enabled": receive_channels,
        "ready_channels": ready_channels,
        "error": None if channels_skipped else channel_error,
    }
    model_settings: Any = None
    if model_raw is not None and model_error is None:
        try:
            from src.application.bot.model_config import ModelSettings

            model_settings = ModelSettings.from_config(model_raw)
        except ImportError:
            model_error = "legacy_model_module_unavailable"
        except Exception:
            model_error = "invalid_model_config"
    model_context_ok = model_settings is not None
    model_diagnostic_error = None if bot_disabled else model_error or (None if model_settings else "model_context_missing")
    bot_rebuild_hint = (
        f"Fix config.yaml if needed, then preview: om config build-bot --source yaml"
        f" --config-yaml {shlex.quote(str(source_path))} --output {shlex.quote(str(bot_config))} --dry-run"
    )
    add(
        "bot.deterministic_config",
        "info" if deterministic_config_disabled else ("ok" if deterministic_config_ok else "error"),
        (
            "Bot is disabled; deterministic config check skipped"
            if deterministic_config_disabled
            else (
                "deterministic Bot configuration is valid"
                if deterministic_config_ok
                else "deterministic Bot configuration is missing, stale, or invalid"
            )
        ),
        {
            "config_path": str(bot_config),
            "enabled": bot_enabled,
            "disabled": deterministic_config_disabled,
            "error": None if deterministic_config_disabled else deterministic_config_error,
        },
        hint=None if (deterministic_config_disabled or deterministic_config_ok) else bot_rebuild_hint,
    )
    add(
        "bot.channels",
        "info" if deterministic_config_disabled else ("ok" if channel_diagnostics["ok"] else "error"),
        (
            "Bot is disabled; channel readiness check skipped"
            if deterministic_config_disabled
            else (
                "Bot inbound channel is installed and receive-enabled"
                if channel_diagnostics["ok"]
                else (
                    "Bot channel snapshot is stale or invalid"
                    if channel_error
                    else "no Bot inbound channel is installed and receive-enabled"
                )
            )
        ),
        channel_diagnostics,
        hint=(
            None
            if (deterministic_config_disabled or channel_diagnostics["ok"])
            else (bot_rebuild_hint if channel_error else "Install and enable receive for feishu or wechat_clawbot in config.yaml.")
        ),
    )
    add(
        "bot.model_context",
        "info" if (bot_disabled or not model_context_ok) else "ok",
        (
            "Bot is disabled; model check skipped"
            if bot_disabled
            else (
                "legacy Bot model context is valid"
                if model_context_ok
                else "legacy Bot model context is missing or invalid (optional; not required for deterministic Bot readiness)"
            )
        ),
        {
            "config_path": str(bot_config),
            "context_window_tokens": model_settings.context_window_tokens if model_settings else None,
            "max_output_tokens": model_settings.max_output_tokens if model_settings else None,
            "error": model_diagnostic_error,
        },
    )

    session_path_ok = False
    storage_diagnostics: dict[str, Any] = {
        "ok": False,
        "skipped": bot_disabled,
        "host_audit_db": None,
        "session_path": None,
        "parent_exists": None,
        "parent_is_symlink": None,
        "session_exists": None,
        "error": None,
    }
    if bot_disabled:
        add("bot.session_path", "info", "Bot is disabled; session path check skipped")
    else:
        audit_db = default_audit_db_path(repo_root=root, environ=effective_env.values)
        session_path = audit_db
        session_parent = session_path.parent
        session_parent_is_symlink = session_parent.is_symlink()
        session_parent_ok = (
            session_parent.is_dir()
            and not session_parent_is_symlink
            and os.access(session_parent, os.W_OK | os.X_OK)
        )
        session_target_error = None
        if session_parent_ok:
            try:
                validate_private_sqlite_target(session_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                session_target_error = str(exc)
        session_path_ok = session_parent_ok and session_target_error is None
        storage_diagnostics = {
            "ok": session_path_ok,
            "skipped": False,
            "host_audit_db": str(audit_db),
            "session_path": str(session_path),
            "parent_exists": session_parent.is_dir(),
            "parent_is_symlink": session_parent_is_symlink,
            "session_exists": session_path.exists(),
            "error": (
                session_target_error
                if session_target_error is not None
                else (None if session_parent_ok else "session_parent_not_writable")
            ),
        }
        session_message = "Bot Host parent exists and is writable" if session_parent_ok else "Bot Host parent is missing or not writable"
        session_hint = None if session_parent_ok else f"Create and grant write access to the Session parent: {session_parent}"
        if session_target_error is not None:
            session_message = f"Bot Host audit target is unavailable: {session_target_error}"
            session_hint = "Set OM_INBOUND_AUDIT_DB to a regular file or an unused non-symlink path."
        add(
            "bot.session_path",
            "ok" if session_path_ok else "error",
            session_message,
            {
                "host_audit_db": str(audit_db),
                "session_path": str(session_path),
                "parent": str(session_parent),
                "parent_exists": session_parent.is_dir(),
                "parent_is_symlink": session_parent_is_symlink,
                "session_exists": session_path.exists(),
            },
            hint=session_hint,
        )
    bot_diagnostics = {
        "deterministic_config": {
            "enabled": bot_enabled,
            "disabled": deterministic_config_disabled,
            "ok": deterministic_config_ok,
            "config_path": str(bot_config),
            "error": None if bot_disabled else deterministic_config_error,
        },
        "channels": channel_diagnostics,
        "storage": storage_diagnostics,
        "model": {
            "ok": model_context_ok,
            "skipped": bot_disabled,
            "context_window_tokens": model_settings.context_window_tokens if model_settings else None,
            "max_output_tokens": model_settings.max_output_tokens if model_settings else None,
            "error": model_diagnostic_error,
        },
    }
    if bundle_declared:
        add("upgrade.runtime_bundle", "info", "runtime bundle upgrades use verified complete runtime artifacts")
    else:
        installer_mode = str(effective_env.values.get("OM_UPGRADE_INSTALLER") or "auto").strip().lower()
        if installer_mode not in {"auto", "uv", "pip"}:
            installer_mode = "auto"
        uv_path = shutil.which("uv")
        add(
            "upgrade.uv",
            "ok" if uv_path else ("warn" if installer_mode == "uv" else "info"),
            "uv is available for service upgrade dependency installation" if uv_path else "uv is not available; service upgrade will use pip fallback",
            {"installer_mode": installer_mode, "uv_path": uv_path, "cache_env": {"UV_CACHE_DIR": effective_env.values.get("UV_CACHE_DIR")}},
            hint=(
                "Install uv on the remote host or set OM_UPGRADE_INSTALLER=pip before running service upgrade."
                if not uv_path and installer_mode == "uv"
                else "Install uv on the remote host to speed up service upgrade dependency installation."
                if not uv_path
                else None
            ),
        )

    settings = diagnose_effective_settings(
        repo_root=root,
        env_file=env_file,
        include_local_env_file=include_local_env_file,
    )
    settings_summary_raw = settings.get("summary")
    settings_summary: dict[str, Any] = settings_summary_raw if isinstance(settings_summary_raw, dict) else {}
    add(
        "settings",
        "error" if int(settings_summary.get("error_count") or 0) > 0 else ("warn" if int(settings_summary.get("warning_count") or 0) > 0 else "ok"),
        "settings diagnostics completed",
        {
            "env_file": settings.get("env_file"),
            "env_file_loaded": bool(settings.get("env_file_loaded")),
            "error_count": int(settings_summary.get("error_count") or 0),
            "warning_count": int(settings_summary.get("warning_count") or 0),
        },
        hint="om settings doctor",
    )

    config_ok_markets: list[str] = []
    config_steps: list[str] = []
    repair_accounts: set[str] = set()
    source_path = runtime.runtime_root / "config.yaml"
    for market in selected_markets:
        config_path = runtime.runtime_root / f"config.{market}.json"
        if not config_path.exists():
            if source_path.is_file() and market in configured_markets:
                command = (f"om config build --source yaml --market {market}"
                           f" --config-yaml {shlex.quote(str(source_path))} --output {shlex.quote(str(config_path))}")
                hint = f"{command} --dry-run"
                config_steps.extend((hint, command))
            elif source_path.is_file():
                hint = f"config.yaml does not configure {market.upper()}; add the market before building its snapshot."
                config_steps.append(hint)
            else:
                hint = "om setup init (previews an external config directory before writing)"
                config_steps.append("om setup init")
            add(
                f"config.{market}",
                "error",
                f"{market.upper()} runtime config is missing",
                {"config_path": str(config_path)},
                hint=hint,
            )
            continue
        try:
            _path, cfg = load_runtime_config(config_key=market, config_path=config_path)
        except AgentToolError as exc:
            if source_path.is_file():
                repair = (f"om config build --source yaml --market {market}"
                          f" --config-yaml {shlex.quote(str(source_path))} --output {shlex.quote(str(config_path))}")
                config_steps.extend((f"{repair} --dry-run", repair))
            else:
                repair = "Restore config.yaml from a trusted backup before rebuilding the runtime snapshot."
                config_steps.append(repair)
            add(f"config.{market}", "error", exc.message, {"config_path": str(config_path)}, hint=repair)
            continue
        account_settings = cfg.get("account_settings") if isinstance(cfg, dict) else None
        placeholder_accounts = [
            account
            for account, settings in (account_settings or {}).items()
            if isinstance(settings, dict)
            and settings.get("type") == "futu"
            and isinstance(settings.get("futu"), dict)
            and settings["futu"].get("account_id") == DEFAULT_FUTU_ACCOUNT_ID
        ] if isinstance(account_settings, dict) else []
        if placeholder_accounts:
            if source_path.is_file():
                for account in placeholder_accounts:
                    if account in repair_accounts:
                        continue
                    repair_accounts.add(account)
                    command = (f"om accounts edit --market {market} --account-label {account}"
                               f" --futu-acc-id ACCOUNT_ID --config-yaml {shlex.quote(str(source_path))}")
                    config_steps.extend(("将 ACCOUNT_ID 换成真实数字，先预览再确认写入：",
                                         command, f"{command} --apply --confirm"))
                hint = "Use om accounts edit to preview the real Futu account ID, then publish with --apply --confirm."
            else:
                hint = "Restore config.yaml from a trusted backup before editing the Futu account ID."
                config_steps.append(hint)
            add(
                f"config.{market}",
                "error",
                f"{market.upper()} Futu account ID is still {DEFAULT_FUTU_ACCOUNT_ID}",
                {"config_path": str(config_path), "accounts": placeholder_accounts},
                hint=hint,
            )
            continue
        readiness = evaluate_runtime_config_readiness(
            dict(cfg),
            repo_root=root,
            runtime_config_path=config_path,
            explicit_market=market,
            config_key=market,
        )
        if not readiness["ok"]:
            config_steps.append(f"om config validate --config-path {config_path} --market {market}")
            add(
                f"config.{market}",
                "error",
                f"{market.upper()} runtime config is not ready",
                readiness,
                hint=f"om config validate --config-path {config_path} --market {market}",
            )
            continue
        config_ok_markets.append(market)
        add(
            f"config.{market}",
            "ok",
            f"{market.upper()} runtime config validates",
            readiness,
        )

    sqlite_path = runtime.runtime_root / "output_shared" / "state" / "option_positions.sqlite3"
    add(
        "runtime_root",
        "ok" if runtime.runtime_root.exists() else "info",
        "runtime root exists" if runtime.runtime_root.exists() else "runtime root does not exist yet; it will be created by runtime writes",
        {
            "runtime_root": str(runtime.runtime_root),
            "source": runtime.source,
            "recommended_runtime_root": str(profile.default_runtime_root),
            "recommended_env_file": str(profile.default_env_file),
            "option_positions_sqlite": str(sqlite_path),
            "option_positions_sqlite_exists": sqlite_path.exists(),
        },
    )

    add(
        "service",
        "info",
        "service/timer state is observed only; setup check does not install, enable, or start services",
        _service_probe(selected_markets),
    )

    next_steps = _next_steps(
        config_ok_markets=config_ok_markets,
        config_steps=config_steps,
        settings=settings,
        profile=profile,
    )
    error_count = sum(1 for item in checks if item.get("status") == "error")
    warning_count = sum(1 for item in checks if item.get("status") == "warn")
    bot_ready = bool(
        deterministic_config_ok
        and channel_diagnostics["ok"]
        and storage_diagnostics["ok"]
    )
    return {
        "summary": {
            "ok": error_count == 0,
            "bot_ready": bot_ready,
            "error_count": error_count,
            "warning_count": warning_count,
        },
        "repo_root": str(root),
        "markets": selected_markets,
        "platform_profile": profile.to_dict(),
        "bot_diagnostics": bot_diagnostics,
        "checks": checks,
        "next_steps": next_steps,
    }


def _bot_snapshot_matches_expected(
    validated_bot: dict[str, Any],
    expected_bot_config: dict[str, Any],
    *,
    include_channels: bool = False,
) -> bool:
    # Compare owner-resolved content and source identity; generation time is not freshness.
    generated = validated_bot.get("_generated")
    generation_matches = isinstance(generated, dict) and all(
        generated.get(key) == value
        for key, value in expected_bot_config["_generated"].items()
        if key != "generated_at"
    )
    if not generation_matches:
        return False
    if any(
        validated_bot.get(key) != expected_bot_config.get(key)
        for key in ("bot", "inbound", "_resolved")
    ):
        return False
    if include_channels:
        return (
            ("channels" in validated_bot) == ("channels" in expected_bot_config)
            and validated_bot.get("channels") == expected_bot_config.get("channels")
        )
    return True


def _normalize_markets(markets: Iterable[str] | None) -> list[str]:
    raw = [str(item or "").strip().lower() for item in (markets or ["us", "hk"])]
    out: list[str] = []
    for item in raw:
        if item == "all":
            for market in ("us", "hk"):
                if market not in out:
                    out.append(market)
            continue
        if item in {"us", "hk"} and item not in out:
            out.append(item)
    return out or ["us", "hk"]


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _service_probe(markets: list[str]) -> dict[str, Any]:
    system = platform.system().lower()
    if system == "darwin":
        launch_agents = Path.home() / "Library" / "LaunchAgents"
        files = [
            launch_agents / f"com.options-monitor.tick-{market}.plist"
            for market in markets
        ]
        files.extend([
            launch_agents / "com.options-monitor.trade-intake.plist",
            launch_agents / "com.options-monitor.feishu-ws.plist",
        ])
        return {
            "target": "launchd",
            "configured_files": [str(path) for path in files if path.exists()],
            "checked_files": [str(path) for path in files],
        }
    files = [
        Path("/etc/systemd/system") / f"options-monitor-tick-{market}.timer"
        for market in markets
    ]
    files.extend([
        Path("/etc/systemd/system/options-monitor-trade-intake.service"),
        Path("/etc/systemd/system/options-monitor-feishu-ws.service"),
    ])
    return {
        "target": "systemd" if system == "linux" else "manual",
        "configured_files": [str(path) for path in files if path.exists()],
        "checked_files": [str(path) for path in files],
    }


def _next_steps(
    *,
    config_ok_markets: list[str],
    config_steps: list[str],
    settings: dict[str, Any],
    profile: PlatformProfile,
) -> list[str]:
    steps: list[str] = list(dict.fromkeys(config_steps))
    settings_summary_raw = settings.get("summary")
    settings_summary: dict[str, Any] = settings_summary_raw if isinstance(settings_summary_raw, dict) else {}
    if int(settings_summary.get("warning_count") or 0) or int(settings_summary.get("error_count") or 0):
        steps.append("om settings doctor")
    for market in config_ok_markets:
        steps.append(f"om doctor --config-key {market}")
    if config_ok_markets and profile.service_target != "manual":
        steps.append("om service render --help")
    if not steps:
        steps.append("om doctor --config-key us")
    return steps
