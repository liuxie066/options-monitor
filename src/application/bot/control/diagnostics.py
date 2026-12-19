from __future__ import annotations

from pathlib import Path
from typing import Any

from src.application.agent_tool_contracts import mask_path
from src.application.agent_tool_registry import pure_read_tool_names, pure_read_toolsets
from src.application.bot.control.config_loader import (
    load_bot_config,
    load_bot_config_with_status,
)
from src.application.llm_provider_registry import (
    is_supported_llm_provider,
    normalize_llm_provider,
    provider_api_kind,
    provider_requires_api_key,
    supported_llm_providers,
)
from src.application.bot.control.settings import BotSettings, BotLlmSettings
from src.application.settings import build_effective_env
from src.application.secret_store import SecretProvider, resolve_secret_status
from src.infrastructure.secret_store.factory import build_secret_provider


def check_bot_control_status(
    *,
    repo_root: str | Path,
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
    include_local_env_file: bool = True,
) -> dict[str, Any]:
    """Deterministic Bot configuration and capability check without loading legacy model providers."""
    explicit_config_path = bool(config_path is not None and str(config_path).strip())
    path, cfg, config_loaded = load_bot_config_with_status(
        config_path=config_path,
        repo_root=repo_root,
        missing_ok=not explicit_config_path,
    )
    runtime_settings = BotSettings.from_runtime_config(cfg)
    effective_env = build_effective_env(
        repo_root=repo_root,
        env_file=env_file,
        include_local_env_file=include_local_env_file,
    )
    checks: list[dict[str, Any]] = []
    validation_ok = _append_bot_config_check(
        checks,
        cfg=cfg,
        settings=runtime_settings,
        loaded=config_loaded,
    )
    error_count = sum(1 for item in checks if item.get("status") == "error")
    warning_count = sum(1 for item in checks if item.get("status") == "warn")
    ok = bool(validation_ok) and error_count == 0
    return {
        "summary": {
            "ok": ok,
            "status": "ready" if ok and runtime_settings.enabled else ("disabled" if ok else "error"),
            "bot_enabled": bool(runtime_settings.enabled),
            "configured_enabled": bool(runtime_settings.enabled),
            "readiness_scope": "deterministic_configuration",
            "error_count": error_count,
            "warning_count": warning_count,
        },
        "config": {
            "config_kind": "bot",
            "config_path": mask_path(path),
            "loaded": config_loaded,
        },
        "env": {
            "env_file": mask_path(effective_env.env_file) if effective_env.env_file is not None else None,
            "env_file_loaded": bool(effective_env.env_file_loaded),
            "warnings": ["env settings warning" for _item in effective_env.warnings],
        },
        "capabilities": _capability_summary(),
        "checks": checks,
    }


def check_bot_llm(
    *,
    repo_root: str | Path,
    config_path: str | Path | None = None,
    env_file: str | Path | None = None,
    include_local_env_file: bool = True,
    live: bool = False,
    secret_provider: SecretProvider | None = None,
) -> dict[str, Any]:
    explicit_config_path = bool(config_path is not None and str(config_path).strip())
    path, cfg = load_bot_config(
        config_path=config_path,
        repo_root=repo_root,
        missing_ok=not explicit_config_path,
    )
    runtime_settings = BotSettings.from_runtime_config(cfg)
    settings = runtime_settings.llm
    effective_env = build_effective_env(
        repo_root=repo_root,
        env_file=env_file,
        include_local_env_file=include_local_env_file,
    )
    provider = secret_provider or build_secret_provider(environ=effective_env.values)

    checks: list[dict[str, Any]] = []
    validation_ok = _append_bot_config_check(checks, cfg=cfg, settings=runtime_settings)
    checks.extend(_config_checks(settings, secret_provider=provider))
    live_probe = _live_probe_check(
        live=bool(live),
    )
    checks.append(live_probe)

    blocking_statuses = {"error"}
    ok = bool(validation_ok) and not any(str(item.get("status")) in blocking_statuses for item in checks)
    if not settings.enabled and validation_ok:
        status = "disabled"
    elif ok:
        status = "ready"
    else:
        status = "error"
    requires_api_key = bool(settings.provider) and provider_requires_api_key(settings.provider)
    credential_status = (
        resolve_secret_status(
            settings.credential_name,
            provider=provider,
            legacy_env_name=settings.api_key_env,
        )
        if requires_api_key
        else None
    )

    return {
        "summary": {
            "ok": ok,
            "status": status,
            "enabled": bool(settings.enabled),
            "configured_enabled": bool(runtime_settings.enabled),
            "bot_enabled": bool(runtime_settings.enabled),
            "readiness_scope": "configuration",
            "legacy_diagnostic": True,
            "activity_observed": None,
            "live_requested": bool(live),
            "live_checked": False,
            "live_disabled": True,
            "error_count": sum(1 for item in checks if item.get("status") == "error"),
            "warning_count": sum(1 for item in checks if item.get("status") == "warn"),
        },
        "config": {
            "config_kind": "bot",
            "config_path": mask_path(path),
            "loaded": bool(cfg),
        },
        "env": {
            "env_file": mask_path(effective_env.env_file) if effective_env.env_file is not None else None,
            "env_file_loaded": bool(effective_env.env_file_loaded),
            "warnings": ["env settings warning" for _item in effective_env.warnings],
        },
        "llm": {
            **settings.public_payload(),
            "endpoint_url": _provider_endpoint_url(settings),
            "responses_url": _resolve_legacy_responses_url(settings.base_url) if _provider_api_kind(settings) == "responses" else None,
            "chat_completions_url": _resolve_legacy_chat_completions_url(settings.base_url)
            if _provider_api_kind(settings) == "chat_completions"
            else None,
            "api_key_configured": (
                bool(settings.enabled)
                and (
                    not requires_api_key
                    or bool(credential_status and credential_status.configured)
                )
            ),
            "api_key_source": credential_status.source if credential_status is not None else "not_required",
        },
        "capabilities": _capability_summary(),
        "checks": checks,
    }


def _append_bot_config_check(
    checks: list[dict[str, Any]],
    *,
    cfg: dict[str, Any],
    settings: BotSettings,
    loaded: bool | None = None,
) -> bool:
    is_loaded = bool(cfg) if loaded is None else bool(loaded)
    if not is_loaded:
        checks.append({
            "name": "bot_config",
            "status": "warn",
            "message": "config.bot.json not found; using default Bot settings",
        })
        return True
    checks.append({
        "name": "bot_config",
        "status": "ok",
        "message": "Bot config validates",
    })
    return True


def _config_checks(settings: BotLlmSettings, *, secret_provider: SecretProvider) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    if secret_provider.backend_name == "env":
        checks.append({
            "name": "secret_backend",
            "status": "warn",
            "message": "OM_SECRET_BACKEND=env and api_key_env are deprecated compatibility surfaces",
        })
    checks.append({
        "name": "enabled",
        "status": "ok" if settings.enabled else "warn",
        "message": "Bot LLM config is enabled" if settings.enabled else "Bot LLM config is disabled",
    })
    checks.append(_provider_check(settings.provider, required=settings.enabled))
    checks.append(_required_text_check("model", settings.model, required=settings.enabled))
    requires_api_key = bool(settings.provider) and provider_requires_api_key(settings.provider)
    checks.append(
        _required_text_check("credential_name", settings.credential_name, required=settings.enabled)
        if requires_api_key
        else {
            "name": "credential_name",
            "status": "skipped",
            "message": "provider does not require a credential",
        }
    )

    credential_status = (
        resolve_secret_status(
            settings.credential_name,
            provider=secret_provider,
            legacy_env_name=settings.api_key_env,
        )
        if requires_api_key
        else None
    )
    api_key_configured = not requires_api_key or bool(credential_status and credential_status.configured)
    checks.append({
        "name": "api_key",
        "status": "ok" if api_key_configured else ("error" if settings.enabled else "warn"),
        "message": (
            "provider does not require an API key"
            if not requires_api_key
            else f"{settings.credential_name} is configured"
            if api_key_configured
            else f"{settings.credential_name} is not configured"
        ),
        "value": {
            "credential_name": settings.credential_name,
            "legacy_env_name": settings.api_key_env,
            "configured": api_key_configured,
            "source": credential_status.source if credential_status is not None else "not_required",
            "secret": True,
        },
    })

    checks.append({
        "name": "base_url",
        "status": "ok",
        "message": _base_url_message(settings),
        "value": {
            "base_url": settings.base_url,
            "endpoint_url": _provider_endpoint_url(settings),
            "responses_url": _resolve_legacy_responses_url(settings.base_url)
            if _provider_api_kind(settings) == "responses"
            else None,
            "chat_completions_url": _resolve_legacy_chat_completions_url(settings.base_url)
            if _provider_api_kind(settings) == "chat_completions"
            else None,
        },
    })
    checks.append({
        "name": "limits",
        "status": "ok",
        "message": "provider default output limit" if settings.max_output_tokens is None else "configured output token limit",
        "value": {
            "timeout_seconds": int(settings.timeout_seconds),
            "max_output_tokens": settings.max_output_tokens,
        },
    })
    return checks


def _provider_check(value: str, *, required: bool) -> dict[str, Any]:
    text = str(value or "").strip().lower()
    if not text:
        if not required:
            return {
                "name": "provider",
                "status": "skipped",
                "message": "bot.llm.provider is not set because Bot LLM config is disabled",
            }
        return {
            "name": "provider",
            "status": "error",
            "message": "bot.llm.provider is required when LLM is enabled",
        }
    if not is_supported_llm_provider(text):
        return {
            "name": "provider",
            "status": "error",
            "message": f"bot.llm.provider must be one of: {', '.join(supported_llm_providers())}",
            "value": text,
        }
    return {
        "name": "provider",
        "status": "ok",
        "message": "bot.llm.provider is configured",
        "value": text,
    }


def _required_text_check(name: str, value: str, *, expected: str | None = None, required: bool = True) -> dict[str, Any]:
    text = str(value or "").strip()
    if not text:
        if not required:
            return {
                "name": name,
                "status": "skipped",
                "message": f"bot.llm.{name} is not set because Bot LLM config is disabled",
            }
        return {
            "name": name,
            "status": "error",
            "message": f"bot.llm.{name} is required when LLM is enabled",
        }
    if expected is not None and text != expected:
        return {
            "name": name,
            "status": "error",
            "message": f"bot.llm.{name} must be {expected}",
            "value": text,
        }
    return {
        "name": name,
        "status": "ok",
        "message": f"bot.llm.{name} is configured",
        "value": text,
    }


def _provider_api_kind(settings: BotLlmSettings) -> str:
    provider = normalize_llm_provider(settings.provider) or "openai"
    return provider_api_kind(provider)


def _resolve_legacy_chat_completions_url(base_url: str) -> str:
    try:
        from src.infrastructure.openai_chat_completions import resolve_chat_completions_url

        return resolve_chat_completions_url(base_url)
    except ImportError:
        base = (base_url or "").strip().rstrip("/") or "https://api.deepseek.com"
        return base if base.endswith("/chat/completions") else f"{base}/chat/completions"


def _resolve_legacy_responses_url(base_url: str) -> str:
    try:
        from src.infrastructure.openai_responses import resolve_responses_url

        return resolve_responses_url(base_url)
    except ImportError:
        base = (base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
        return base if base.endswith("/responses") else f"{base}/responses"


def _provider_endpoint_url(settings: BotLlmSettings) -> str:
    if _provider_api_kind(settings) == "chat_completions":
        return _resolve_legacy_chat_completions_url(settings.base_url)
    return _resolve_legacy_responses_url(settings.base_url)


def _base_url_message(settings: BotLlmSettings) -> str:
    if _provider_api_kind(settings) == "chat_completions":
        return "using default DeepSeek Chat Completions API" if not settings.base_url else "using configured Chat Completions API"
    return "using default OpenAI Responses API" if not settings.base_url else "using configured OpenAI Responses API"


def _live_probe_check(
    *,
    live: bool,
) -> dict[str, Any]:
    return {
        "name": "live_probe",
        "status": "skipped",
        "message": "legacy model live probe is disabled; diagnostics are read-only and configuration-only",
        "value": {
            "live_requested": bool(live),
            "probe_count": 0,
            "bot_runtime": False,
            "live_disabled": True,
        },
    }


def _capability_summary() -> dict[str, Any]:
    tool_names = sorted(pure_read_tool_names())
    toolsets = {name: list(names) for name, names in sorted(pure_read_toolsets().items())}
    return {
        "schema_version": "om-bot-tool-summary-v1",
        "pure_read_tool_count": len(tool_names),
        "pure_read_tools": tool_names,
        "toolsets": toolsets,
    }
