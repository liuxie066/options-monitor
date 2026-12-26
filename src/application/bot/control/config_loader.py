from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from functools import lru_cache
from json import JSONDecodeError
from pathlib import Path
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.channels import plugins
from src.application.config_validator import validate_bot_config
from src.application.config_yaml import default_yaml_bot_config_path


def default_bot_config_path(
    *, repo_root: str | Path | None = None, runtime_root: str | Path | None = None,
) -> Path:
    root = _repo_root(repo_root)
    repo_local = (root / "config.bot.json").resolve()
    if repo_local.exists():
        return repo_local
    return default_yaml_bot_config_path(repo_root=root, runtime_root=runtime_root)


def load_bot_config(
    *,
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    missing_ok: bool = False,
) -> tuple[Path, dict[str, Any]]:
    path = (_resolve_path(config_path)
            if config_path is not None and str(config_path).strip()
            else default_bot_config_path(repo_root=repo_root))
    try:
        info = path.stat()
        return path, deepcopy(_read_bot_config(
            path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
        ))
    except FileNotFoundError:
        if missing_ok:
            return path, {}
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config not found: {path}",
            hint="Run ./om config build-bot --source yaml, or pass --bot-config explicitly.",
        ) from None
    except OSError as exc:
        raise _config_read_error(path, exc) from exc


def load_bot_config_with_status(
    *,
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    missing_ok: bool = False,
) -> tuple[Path, dict[str, Any], bool]:
    """Load Bot config and report whether a config file was actually read."""
    path = (
        _resolve_path(config_path)
        if config_path is not None and str(config_path).strip()
        else default_bot_config_path(repo_root=repo_root)
    )
    try:
        info = path.stat()
        return (
            path,
            deepcopy(
                _read_bot_config(
                    path,
                    (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
                )
            ),
            True,
        )
    except FileNotFoundError:
        if missing_ok:
            return path, {}, False
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config not found: {path}",
            hint="Run ./om config build-bot --source yaml, or pass --bot-config explicitly.",
        ) from None
    except OSError as exc:
        raise _config_read_error(path, exc) from exc


@lru_cache(maxsize=32)
def _read_bot_config(path: Path, file_state: tuple[int, ...]) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except JSONDecodeError as exc:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"failed to parse Bot config: {path}:{exc.lineno}:{exc.colno}",
            details={"error": str(exc), "line": int(exc.lineno), "column": int(exc.colno)},
            hint="Fix the JSON syntax first.",
        ) from exc
    except Exception as exc:
        raise _config_read_error(path, exc) from exc
    if not isinstance(payload, dict):
        raise AgentToolError(code="CONFIG_ERROR", message=f"Bot config must be a JSON object: {path}")
    _validate_loaded_bot_config(payload, path=path)
    return payload


def _config_read_error(path: Path, exc: Exception) -> AgentToolError:
    return AgentToolError(
        code="CONFIG_ERROR",
        message=f"failed to read Bot config: {path}",
        details={"error": f"{type(exc).__name__}: {exc}"},
    )


def load_bot_read_scope(*, config_path: str | Path, primary_market: str) -> tuple[frozenset[str], str]:
    """Validated channel grant and config generation; never sourced from a model turn."""
    if primary_market not in {"us", "hk"}:
        raise ValueError("invalid primary market")
    path = (
        _resolve_path(config_path)
        if config_path is not None and str(config_path).strip()
        else default_bot_config_path(repo_root=None)
    )
    try:
        before = path.stat()
        raw = path.read_bytes()
        after = path.stat()
    except FileNotFoundError:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details={"error": "bot_config_not_found"},
        ) from None
    except OSError as exc:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details={"error": "invalid_bot_config"},
        ) from exc
    if (
        before.st_dev,
        before.st_ino,
        before.st_mtime_ns,
        before.st_size,
    ) != (
        after.st_dev,
        after.st_ino,
        after.st_mtime_ns,
        after.st_size,
    ):
        raise ValueError("Bot config changed while reading")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details={"error": "invalid_bot_config"},
        ) from exc
    if not isinstance(payload, dict):
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details={"error": "invalid_bot_config"},
        )
    try:
        validate_bot_config(payload)
    except SystemExit as exc:
        detail = str(exc)
        if detail.startswith("[CONFIG_ERROR] "):
            detail = detail[len("[CONFIG_ERROR] "):]
        details: dict[str, Any] = {"error": "invalid_bot_config"}
        if detail:
            details["detail"] = detail
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details=details,
        ) from exc
    bot = payload.get("bot") or {}
    configured = bot.get("read_markets")
    markets = frozenset(configured if configured is not None else (primary_market,))
    if primary_market not in markets:
        raise ValueError("bot.read_markets must include the channel market")
    generated = payload.get("_generated") or {}
    generation = hashlib.sha256(json.dumps([
        str(path.resolve()), hashlib.sha256(raw).hexdigest(),
        generated.get("generated_at"), after.st_mtime_ns,
    ], sort_keys=True).encode()).hexdigest()
    return markets, generation


def require_inbound_channel(channel: str, bot_config_path: str | None = None) -> None:
    """Recheck current channel authority; cached serve settings cannot enable it."""
    channel = plugins.canonical_channel(channel)
    if not plugins.channel_plugin_installed(channel):
        raise AgentToolError(code="CHANNEL_PLUGIN_NOT_INSTALLED", message=f"{channel} channel plugin is not installed")
    _, config = load_bot_config(config_path=bot_config_path, missing_ok=not bool(bot_config_path))
    if not plugins.channel_activity_enabled(config, channel, activity="receive"):
        raise AgentToolError(code="CHANNEL_RECEIVE_DISABLED", message=f"{channel} inbound channel is disabled")


def _repo_root(raw: str | Path | None) -> Path:
    if raw is not None and str(raw).strip():
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parents[4]


def _resolve_path(raw: str | Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    return path


def _validate_loaded_bot_config(payload: dict[str, Any], *, path: Path) -> None:
    try:
        validate_bot_config(payload)
    except SystemExit as exc:
        message = str(exc)
        if message.startswith("[CONFIG_ERROR] "):
            message = message[len("[CONFIG_ERROR] "):]
        raise AgentToolError(
            code="CONFIG_ERROR",
            message=f"Bot config validation failed: {path}",
            details={"error": message},
            hint="Fix config.bot.json or rebuild it with ./om config build-bot --source yaml.",
        ) from exc


__all__ = [
    "default_bot_config_path",
    "load_bot_config",
    "load_bot_config_with_status",
    "load_bot_read_scope",
    "require_inbound_channel",
]
