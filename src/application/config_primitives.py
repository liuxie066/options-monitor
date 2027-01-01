from __future__ import annotations

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

import yaml

from src.application.agent_tool_contracts import AgentToolError


MARKETS = ("us", "hk")
GENERATED_KEY = "_generated"
GENERATED_SCHEMA_VERSION = "1.0"


class IndentedYamlDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> Any:
        return super().increase_indent(flow, False)


def normalize_config_market(value: str) -> str:
    market = str(value or "").strip().lower()
    if market not in MARKETS:
        raise AgentToolError(code="INPUT_ERROR", message="market must be us or hk")
    return market


def runtime_config_market(config: Mapping[str, Any], *, fallback: str | None = None) -> str:
    generated = config.get("_generated")
    raw = generated.get("market") if isinstance(generated, Mapping) else None
    value = str(raw or config.get("market") or fallback or "").strip().upper()
    return value


def normalize_trd_env(value: Any) -> str:
    environment = str(value or "").strip().upper()
    if environment not in {"REAL", "SIMULATE"}:
        raise AgentToolError(code="INPUT_ERROR", message="trd_env must be REAL or SIMULATE")
    return environment


def resolve_config_path(raw: str | Path | None, *, default: Path) -> Path:
    if raw is None or not str(raw).strip():
        return default.resolve()
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    return path


def configured_markets(config_doc: dict[str, Any]) -> list[str]:
    markets = config_doc.get("markets")
    if not isinstance(markets, dict):
        return []
    return [market for market in MARKETS if isinstance(markets.get(market), dict)]


def deep_merge_config(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        out = deepcopy(base)
        for key, value in override.items():
            out[key] = deep_merge_config(out[key], value) if key in out else deepcopy(value)
        return out
    return deepcopy(override)


def config_key_parts(key: str, *, literal_symbols: Any = ()) -> list[str]:
    parts = [part.strip() for part in str(key or "").split(".")]
    if not parts or any(not part for part in parts):
        raise AgentToolError(code="INPUT_ERROR", message="config key must be a non-empty dot path")
    if parts[:2] == ["wheel", "overrides"] and len(parts) > 2:
        from domain.domain.symbol_identity import canonical_symbol
        literal = canonical_symbol(".".join(parts[2:]))
        if literal is not None and literal in literal_symbols:
            return parts[:2] + [literal]
        start = 4 if parts[2].upper() in {"US", "HK"} and len(parts) > 3 else 3
        end = next((i for i in range(start, len(parts)) if parts[i] in {"call", "put"}), len(parts))
        # Reserved direction spellings are query syntax, not an invented ticker grammar.
        # Keep other dotted tickers accepted by canonical_symbol (including multi-letter suffixes).
        if end == len(parts) and len(parts) > 3:
            tail = parts[-1]
            prefix = ".".join(parts[2:-1])
            if (prefix.upper() not in {"US", "HK"}
                    and (tail.lower() in {"call", "put"} or tail in {"cc", "csp"}
                         or (len(tail) > 1 and tail.islower() and canonical_symbol(prefix) == prefix.upper()))):
                end -= 1
        symbol = canonical_symbol(".".join(parts[2:end]))
        if not symbol:
            raise AgentToolError(code="INPUT_ERROR", message="invalid Wheel override symbol")
        parts = parts[:2] + [symbol] + parts[end:]
    return parts


def config_path_get(data: Any, parts: list[str]) -> tuple[bool, Any]:
    current = data
    for part in parts:
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
            continue
        if isinstance(current, list) and part.isdigit():
            index = int(part)
            if index < 0 or index >= len(current):
                return False, None
            current = current[index]
            continue
        return False, None
    return True, current


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def path_for_metadata(path: Path, *, repo_root: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def dump_yaml(payload: dict[str, Any]) -> str:
    text = yaml.dump(
        payload,
        Dumper=IndentedYamlDumper,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        indent=2,
        width=100,
    )
    return text.rstrip() + "\n"
