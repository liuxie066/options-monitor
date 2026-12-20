"""Raw weekly configuration, price and frozen rejection evidence for AI analysis."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

from domain.domain.symbol_identity import canonical_symbol
from src.application.agent_tool_contracts import AgentToolError
from src.application.agent_tool_config import load_runtime_config
from src.application.reports.prices import (
    PriceSnapshot,
    resolve_price_snapshot,
)


from src.application.reports.strike_metrics import (
    RULES, collect_candidate_evidence, load_candidate_evidence, summarize_rejections,
)


CONFIG_REVIEW_SCHEMA_VERSION = "config_review.v2"
_MARKET_FILES: tuple[tuple[str, str], ...] = (("HK", "user.hk.json"), ("US", "user.us.json"))


@dataclass(frozen=True)
class ConfigReviewResult:
    payload: dict[str, Any]
    summary: dict[str, Any]
    evidence: dict[str, Any]


def build_config_review(
    *,
    runtime_root: str | Path,
    configs_root: str | Path | None = None,
    prices_file: str | Path | None = None,
    candidate_evidence_file: str | Path | None = None,
    now: datetime | None = None,
) -> ConfigReviewResult:
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    root = Path(configs_root if configs_root is not None else runtime_root).expanduser().resolve()
    config_source = "local_user" if configs_root is not None else "runtime"
    markets, config_files, data_gaps, system_config = (
        _load_market_configs(root) if configs_root is not None else _load_runtime_market_configs(root)
    )
    if not markets:
        raise AgentToolError(
            code="REPORT_CONFIG_MISSING",
            message="no market config was found for the selected source",
            details={"root": str(root), "config_source": config_source},
            hint="Build config.hk.json/config.us.json in the runtime root, or explicitly pass --configs-root for local user files.",
        )
    snapshot = resolve_price_snapshot(
        runtime_root=runtime_root,
        prices_file=prices_file,
        markets=[item["market"] for item in markets],
        now=generated_at,
    )
    config_data_gaps = list(data_gaps)
    data_gaps.extend(snapshot.data_gaps)
    market_payloads: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []
    for market in markets:
        rows = [
            _symbol_payload(
                market=market["market"],
                symbol_cfg=symbol_cfg,
                config_path=market["path"],
                snapshot=snapshot,
                symbol_defaults=market.get("symbol_defaults") or {},
            )
            for symbol_cfg in market["symbols"]
        ]
        all_rows.extend(rows)
        market_payloads.append({"market": market["market"], "symbols": rows})
    evidence = (load_candidate_evidence(candidate_evidence_file, generated_at) if candidate_evidence_file
                else collect_candidate_evidence(runtime_root, generated_at))
    rejections = summarize_rejections(evidence)
    if rejections["coverage"] != "complete":
        data_gaps.append("指标A：方向化拒绝证据不足（旧快照或数据缺口），不能视为0")
    summary = _summary(all_rows, snapshot=snapshot, data_gaps=data_gaps)
    summary.update(strike_rejection_coverage=rejections["coverage"], period=evidence["period"])
    payload = {
        "period": evidence["period"], "rules": dict(RULES),
        "strike_rejections": rejections,
        "schema_version": CONFIG_REVIEW_SCHEMA_VERSION,
        "generated_at_utc": _iso(generated_at),
        "configs_root": str(root),
        "config_source": config_source,
        "config_files": config_files,
        "price_runs": snapshot.runs,
        "price_diagnostics": list(snapshot.diagnostics),
        "config_data_gaps": config_data_gaps,
        "price_data_gaps": list(snapshot.data_gaps),
        "system_config": system_config,
        "price_source": snapshot.source,
        "price_observed_at_utc": snapshot.observed_at_utc,
        "data_gaps": data_gaps,
        "summary": summary,
        "markets": market_payloads,
    }
    return ConfigReviewResult(payload=payload, summary=summary, evidence=evidence)


def _load_runtime_market_configs(
    root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    gaps: list[str] = []
    for market in ("HK", "US"):
        path = root / f"config.{market.lower()}.json"
        files.append({"market": market, "path": str(path), "exists": path.is_file(), "symbol_count": 0})
        if not path.is_file():
            gaps.append(f"{market} runtime config 缺失：{path}")
            continue
        _, payload = load_runtime_config(config_path=path, expected_market=market)
        symbols = payload.get("symbols")
        if isinstance(symbols, dict):
            rows = [{**value, "symbol": symbol} for symbol, value in symbols.items() if isinstance(value, dict)]
        elif isinstance(symbols, list):
            rows = [dict(value) for value in symbols if isinstance(value, dict)]
        else:
            raise AgentToolError(
                code="REPORT_CONFIG_INVALID", message="runtime symbols must be a mapping or list",
                details={"path": str(path)},
            )
        if len(rows) != len(symbols):
            raise AgentToolError(
                code="REPORT_CONFIG_INVALID", message="runtime symbol settings must be objects",
                details={"path": str(path)},
            )
        files[-1]["symbol_count"] = len(rows)
        if not rows:
            gaps.append(f"{market} runtime config 未配置标的")
        markets.append({"market": market, "path": path, "symbols": rows, "symbol_defaults": {}})
    return markets, files, gaps, {"path": None, "exists": False, "source": "resolved_runtime"}


def _load_market_configs(
    root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any]]:
    markets: list[dict[str, Any]] = []
    config_files: list[dict[str, Any]] = []
    data_gaps: list[str] = []
    system_path = root / "system.json"
    system_payload: dict[str, Any] | None = None
    system_config: dict[str, Any] = {"path": str(system_path), "exists": False}
    if system_path.is_file():
        try:
            loaded = json.loads(system_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AgentToolError(
                code="REPORT_CONFIG_INVALID",
                message=f"failed to read system config: {system_path}",
                details={"error": f"{type(exc).__name__}: {exc}"},
            ) from exc
        if isinstance(loaded, dict):
            system_payload = loaded
            system_config = {"path": str(system_path), "exists": True}
        else:
            raise AgentToolError(code="REPORT_CONFIG_INVALID", message=f"system config must be a JSON object: {system_path}")
    if system_payload is None:
        data_gaps.append("system.json 不存在；未声明的 enabled/DTE 不会继承市场默认值")
    for market, filename in _MARKET_FILES:
        path = root / filename
        if not path.is_file():
            config_files.append({"market": market, "path": str(path), "exists": False, "symbol_count": 0})
            data_gaps.append(f"{market}：配置文件不存在（{filename}）")
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AgentToolError(
                code="REPORT_CONFIG_INVALID",
                message=f"failed to read {market} user config: {path}",
                details={"error": f"{type(exc).__name__}: {exc}"},
            ) from exc
        if not isinstance(payload, dict):
            raise AgentToolError(code="REPORT_CONFIG_INVALID", message=f"{market} user config must be a JSON object: {path}")
        symbols = payload.get("symbols")
        if not isinstance(symbols, list):
            raise AgentToolError(code="REPORT_CONFIG_INVALID", message=f"{market} user config must contain a symbols array: {path}")
        seen: set[str] = set()
        for index, symbol_cfg in enumerate(symbols):
            if not isinstance(symbol_cfg, dict):
                raise AgentToolError(
                    code="REPORT_CONFIG_INVALID",
                    message=f"{market} symbols[{index}] must be an object",
                )
            raw_symbol = str(symbol_cfg.get("symbol") or "").strip()
            if not raw_symbol:
                raise AgentToolError(
                    code="REPORT_CONFIG_INVALID",
                    message=f"{market} symbols[{index}].symbol is required",
                )
            try:
                key = canonical_symbol(raw_symbol)
            except Exception as exc:
                raise AgentToolError(
                    code="REPORT_CONFIG_INVALID",
                    message=f"{market} symbols[{index}].symbol is invalid: {raw_symbol}",
                    details={"error": f"{type(exc).__name__}: {exc}"},
                ) from exc
            if key in seen:
                raise AgentToolError(
                    code="REPORT_CONFIG_INVALID",
                    message=f"{market} contains duplicate symbol: {raw_symbol}",
                )
            seen.add(key)
        markets.append(
            {
                "market": market,
                "path": path,
                "symbols": symbols,
                "symbol_defaults": _market_symbol_defaults(system_payload, market),
            }
        )
        config_files.append(
            {"market": market, "path": str(path), "exists": True, "symbol_count": len(symbols)}
        )
    return markets, config_files, data_gaps, system_config


def _market_symbol_defaults(system_payload: dict[str, Any] | None, market: str) -> dict[str, Any]:
    if not isinstance(system_payload, dict):
        return {}
    markets = system_payload.get("markets")
    if not isinstance(markets, dict):
        return {}
    section = markets.get(market.lower())
    if not isinstance(section, dict):
        return {}
    defaults = section.get("symbol_defaults")
    return defaults if isinstance(defaults, dict) else {}


def _symbol_payload(
    *,
    market: str,
    symbol_cfg: dict[str, Any],
    config_path: Path,
    snapshot: PriceSnapshot,
    symbol_defaults: dict[str, Any],
) -> dict[str, Any]:
    raw_symbol = str(symbol_cfg.get("symbol") or "").strip()
    key = canonical_symbol(raw_symbol)
    errors: list[str] = []
    use = _use_list(symbol_cfg.get("use"), f"{config_path.name}:{raw_symbol}.use", errors)
    put_section = _section(symbol_cfg, "sell_put", f"{raw_symbol}.sell_put", errors)
    call_section = _section(symbol_cfg, "sell_call", f"{raw_symbol}.sell_call", errors)

    put = _side_payload(
        put_section,
        f"{raw_symbol}.sell_put",
        errors,
        defaults=_side_defaults(symbol_defaults, "sell_put"),
    )
    call = _side_payload(
        call_section,
        f"{raw_symbol}.sell_call",
        errors,
        defaults=_side_defaults(symbol_defaults, "sell_call"),
    )
    if errors:
        raise AgentToolError(
            code="REPORT_CONFIG_INVALID",
            message=f"invalid boundary configuration for {raw_symbol}",
            details={"errors": errors, "config_path": str(config_path)},
        )

    observation = snapshot.get(raw_symbol)
    price = (
        {
            "value": observation.price,
            "source": observation.source,
            "observed_at_utc": observation.observed_at_utc,
            "source_path": observation.source_path,
        }
        if observation is not None
        else None
    )
    distances: list[dict[str, Any]] = []
    if price is not None:
        distances.extend(_distance_entries(put=put, call=call, price=float(price["value"])))
    return {
        "symbol": raw_symbol,
        "canonical_symbol": key,
        "market": market,
        "use": use,
        "price": price,
        "strategies": {
            "sell_put": put,
            "sell_call": call,
        },
        "distances": distances,
    }


def _side_payload(
    section: dict[str, Any] | None,
    path: str,
    errors: list[str],
    *,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    if section is None:
        return {
            "configured": False,
            "enabled": None,
            "enabled_source": "unset",
            "min_strike": None,
            "max_strike": None,
            "min_dte": None,
            "max_dte": None,
            "dte_source": "unset",
        }
    enabled, enabled_source = _resolve_field(section, defaults, "enabled", f"{path}.enabled", errors, kind="bool")
    min_strike, _ = _resolve_field(section, defaults, "min_strike", f"{path}.min_strike", errors, kind="number")
    max_strike, _ = _resolve_field(section, defaults, "max_strike", f"{path}.max_strike", errors, kind="number")
    min_dte, dte_source = _resolve_field(section, defaults, "min_dte", f"{path}.min_dte", errors, kind="int")
    max_dte, max_dte_source = _resolve_field(section, defaults, "max_dte", f"{path}.max_dte", errors, kind="int")
    if max_dte_source == "market_default":
        dte_source = "market_default"
    return {
        "configured": True,
        "enabled": enabled,
        "enabled_source": enabled_source,
        "min_strike": min_strike,
        "max_strike": max_strike,
        "min_dte": min_dte,
        "max_dte": max_dte,
        "dte_source": dte_source,
    }


def _side_defaults(symbol_defaults: dict[str, Any], side: str) -> dict[str, Any]:
    value = symbol_defaults.get(side)
    return value if isinstance(value, dict) else {}


def _distance_entries(
    *,
    put: dict[str, Any],
    call: dict[str, Any],
    price: float,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for side_name, side, boundary_key, label_prefix in (
        ("sell_put", put, "max_strike", "卖出看跌上限"),
        ("sell_put", put, "min_strike", "卖出看跌下限"),
        ("sell_call", call, "min_strike", "卖出看涨下限"),
        ("sell_call", call, "max_strike", "卖出看涨上限"),
    ):
        value = side.get(boundary_key)
        if value is None or value <= 0:
            continue
        binding = None
        if side_name == "sell_put" and boundary_key == "max_strike":
            binding = "config_bound" if price > value else "spot_bound"
        elif side_name == "sell_call" and boundary_key == "min_strike":
            binding = "config_bound" if price < value else "spot_bound"
        if side.get("enabled") is False:
            binding = None
        entries.append(_distance_entry(
            path=f"{side_name}.{boundary_key}",
            label=f"{label_prefix}",
            value=float(value),
            price=price,
            binding=binding,
        ))
    return entries


def _distance_entry(*, path: str, label: str, value: float, price: float, binding: str | None = None) -> dict[str, Any]:
    signed_pct = (price - value) / value * 100.0
    relation = "above" if signed_pct > 0 else "below" if signed_pct < 0 else "equal"
    return {
        "path": path,
        "label": label,
        "value": value,
        "signed_pct": round(signed_pct, 2),
        "relation": relation,
        "binding": binding,
    }


def _summary(
    rows: list[dict[str, Any]],
    *,
    snapshot: PriceSnapshot,
    data_gaps: list[str],
) -> dict[str, Any]:
    market_counts: dict[str, int] = {}
    for row in rows:
        market_counts[row["market"]] = market_counts.get(row["market"], 0) + 1
    price_rows = [row for row in rows if row.get("price")]
    put_cap = [row for row in rows if (row["strategies"]["sell_put"].get("max_strike")) is not None and row["strategies"]["sell_put"].get("enabled") is not False]
    call_floor = [row for row in rows if (row["strategies"]["sell_call"].get("min_strike")) is not None and row["strategies"]["sell_call"].get("enabled") is not False]
    put_config_bound = [
        row["symbol"]
        for row in price_rows
        for item in row["distances"]
        if item["path"] == "sell_put.max_strike" and item.get("binding") == "config_bound"
    ]
    put_spot_bound = [
        row["symbol"]
        for row in price_rows
        for item in row["distances"]
        if item["path"] == "sell_put.max_strike" and item.get("binding") == "spot_bound"
    ]
    call_config_bound = [
        row["symbol"]
        for row in price_rows
        for item in row["distances"]
        if item["path"] == "sell_call.min_strike" and item.get("binding") == "config_bound"
    ]
    call_spot_bound = [
        row["symbol"]
        for row in price_rows
        for item in row["distances"]
        if item["path"] == "sell_call.min_strike" and item.get("binding") == "spot_bound"
    ]
    return {
        "symbol_count": len(rows),
        "market_counts": dict(sorted(market_counts.items())),
        "price_available": len(price_rows),
        "price_missing": len(rows) - len(price_rows),
        "price_source": snapshot.source,
        "price_observed_at_utc": snapshot.observed_at_utc,
        "put_cap_configured": len(put_cap),
        "call_floor_configured": len(call_floor),
        "put_config_bound": put_config_bound,
        "put_spot_bound": put_spot_bound,
        "call_config_bound": call_config_bound,
        "call_spot_bound": call_spot_bound,
        "disabled_boundaries": [f"{row['market']} {row['symbol']} {side}"
                                for row in rows for side in ("sell_put", "sell_call")
                                if row["strategies"][side].get("enabled") is False
                                and any((row["strategies"][side].get(key) or 0) > 0 for key in ("min_strike", "max_strike"))],
        "data_gaps": list(data_gaps),
    }


def _section(symbol_cfg: dict[str, Any], key: str, path: str, errors: list[str]) -> dict[str, Any] | None:
    value = symbol_cfg.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        errors.append(f"{path} must be an object")
        return None
    return value


def _resolve_field(
    section: dict[str, Any],
    defaults: dict[str, Any],
    key: str,
    path: str,
    errors: list[str],
    *,
    kind: str,
) -> tuple[Any, str]:
    if key in {"min_strike", "max_strike"} and key in section and section[key] is None:
        return None, "explicit"
    if key in section and section.get(key) is not None:
        value: Any = section.get(key)
        source = "explicit"
    elif isinstance(defaults, dict) and defaults.get(key) is not None:
        value = defaults.get(key)
        source = "market_default"
    else:
        return None, "unset"
    if kind == "bool":
        if not isinstance(value, bool):
            errors.append(f"{path} must be a boolean")
            return None, "invalid"
        return value, source
    parsed = _coerce_number(value, path, errors)
    if parsed is None:
        return None, "invalid"
    if kind == "int":
        if not parsed.is_integer() or parsed < 0:
            errors.append(f"{path} must be a non-negative integer")
            return None, "invalid"
        return int(parsed), source
    return parsed, source


def _coerce_number(value: Any, path: str, errors: list[str]) -> float | None:
    if isinstance(value, bool):
        errors.append(f"{path} must be a number")
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        errors.append(f"{path} must be a number")
        return None
    if not math.isfinite(parsed):
        errors.append(f"{path} must be finite")
        return None
    return parsed


def _use_list(value: Any, path: str, errors: list[str]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if str(item or "").strip()]
    errors.append(f"{path} must be a string or an array")
    return []


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


__all__ = ["CONFIG_REVIEW_SCHEMA_VERSION", "ConfigReviewResult", "build_config_review"]
