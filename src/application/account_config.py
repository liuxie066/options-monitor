from __future__ import annotations

import json
from numbers import Integral
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any, Mapping


from src.application.config_sections import resolve_watchlist_config, set_watchlist_config
from src.application.symbol_mutations import normalize_symbol_read, split_symbol_whitelist


DEFAULT_ACCOUNTS = ("user1",)
ACCOUNT_TYPE_FUTU = "futu"
ACCOUNT_TYPE_LONGBRIDGE = "longbridge"
ACCOUNT_TYPES = (ACCOUNT_TYPE_FUTU, ACCOUNT_TYPE_LONGBRIDGE)
_ACCOUNT_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class AccountPortfolioSourcePlan:
    account: str | None
    account_type: str
    requested_source: str
    primary_source: str


@dataclass(frozen=True)
class AccountConfigView:
    account: str
    account_type: str
    futu_acc_ids: list[str]
    portfolio_source_plan: AccountPortfolioSourcePlan
    runtime_plan: AccountRuntimePlan


@dataclass(frozen=True)
class AccountRuntimePlan:
    account: str
    account_type: str
    portfolio_source: str
    trade_source: str
    trade_intake_enabled: bool
    futu_account_id: str | None = None
    futu_host: str | None = None
    futu_port: int | None = None
    futu_telnet_port: int | None = None
    futu_opend_root: str | None = None
    futu_trd_env: str | None = None


@dataclass(frozen=True)
class ResolvedAccountBrokerBindingMember:
    config_key: str | None
    market: str
    authority_source: str
    account_ids: tuple[str, ...]


@dataclass(frozen=True)
class ResolvedAccountBrokerBindingSet:
    account: str
    status: str
    host: str | None
    port: int | None
    trd_env: str | None
    required_account_ids: tuple[str, ...]
    members: tuple[ResolvedAccountBrokerBindingMember, ...]
    compatibility_warnings: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def normalize_account_label(value: Any) -> str:
    """Return one canonical path-safe account label or raise."""

    if not isinstance(value, str):
        raise ValueError("account label must be a string")
    account = value.strip().lower()
    if not _ACCOUNT_LABEL_RE.fullmatch(account):
        raise ValueError(
            "account label must be 1-64 lowercase letters, digits, '_' or '-', "
            "starting with a letter or digit"
        )
    return account


def normalize_accounts(
    raw: Any,
    *,
    fallback: tuple[str, ...] = DEFAULT_ACCOUNTS,
    strict: bool = False,
) -> list[str]:
    if raw is None:
        if strict:
            raise ValueError("accounts must contain at least one account label")
        return [normalize_account_label(item) for item in fallback]
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        if strict:
            raise ValueError("accounts must be a string or list of account labels")
        items = []

    if strict and not items:
        raise ValueError("accounts must contain at least one account label")

    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            if strict:
                raise ValueError("accounts must contain only account label strings")
            continue
        raw_account = item.strip()
        if not raw_account:
            if strict:
                raise ValueError("accounts must not contain empty account labels")
            continue
        acct = normalize_account_label(raw_account)
        if acct in seen:
            continue
        seen.add(acct)
        out.append(acct)

    if out:
        return out
    if strict:
        raise ValueError("accounts must contain at least one account label")
    return [normalize_account_label(item) for item in fallback]


def accounts_from_config(config: dict[str, Any] | None, *, fallback: tuple[str, ...] = DEFAULT_ACCOUNTS) -> list[str]:
    cfg = config if isinstance(config, dict) else {}
    if "accounts" not in cfg:
        return normalize_accounts(None, fallback=fallback)
    return normalize_accounts(cfg.get("accounts"), fallback=(), strict=True)


def resolve_configured_accounts(
    config: dict[str, Any] | None,
    requested: Any = None,
) -> list[str]:
    configured = accounts_from_config(config, fallback=())
    if requested is None:
        return configured
    selected = normalize_accounts(requested, fallback=(), strict=True)
    unknown = [account for account in selected if account not in configured]
    if unknown:
        raise ValueError(f"accounts are not configured: {', '.join(unknown)}")
    return selected


def parse_lossless_integer(value: Any) -> int | None:
    """Return an integer only when the configured value has exact integer semantics."""

    if isinstance(value, bool):
        return None
    if isinstance(value, Integral):
        return int(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if str(parsed) == value else None


def _int_or_none(value: Any) -> int | None:
    return parse_lossless_integer(value)


def account_settings_from_config(config: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    cfg = config if isinstance(config, dict) else {}
    raw = cfg.get("account_settings")
    if not isinstance(raw, dict):
        return {}

    known = set(accounts_from_config(cfg))
    out: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in raw.items():
        account = str(raw_key or "").strip().lower()
        if not account or account not in known or not isinstance(raw_value, dict):
            continue
        item = dict(raw_value)
        acct_type = str(item.get("type", ACCOUNT_TYPE_FUTU) or "").strip().lower()
        if acct_type not in ACCOUNT_TYPES:
            raise ValueError(f"account_settings.{account}.type must be one of: {', '.join(ACCOUNT_TYPES)}")
        if "holdings_account" in item:
            raise ValueError(f"account_settings.{account}.holdings_account is retired")
        if "bitable" in item:
            raise ValueError(f"account_settings.{account}.bitable is retired")
        normalized: dict[str, Any] = {"type": acct_type}
        if acct_type == ACCOUNT_TYPE_LONGBRIDGE:
            normalized["longbridge"] = normalize_longbridge_account_settings(item.get("longbridge"))
        market = str(item.get("market") or "").strip().lower()
        if market in {"us", "hk"}:
            normalized["market"] = market
        if "enabled" in item:
            normalized["enabled"] = bool(item.get("enabled"))
        if "trade_intake_enabled" in item:
            normalized["trade_intake_enabled"] = bool(item.get("trade_intake_enabled"))
        futu_cfg = item.get("futu")
        if isinstance(futu_cfg, dict):
            futu_out: dict[str, Any] = {}
            host = str(futu_cfg.get("host") or "").strip()
            if host:
                futu_out["host"] = host
            for key in ("port", "telnet_port"):
                port = futu_cfg.get(key)
                if port in (None, ""):
                    continue
                parsed_port = parse_lossless_integer(port)
                if parsed_port is not None:
                    futu_out[key] = parsed_port
            account_id = str(futu_cfg.get("account_id") or "").strip()
            if account_id:
                futu_out["account_id"] = account_id
            opend_root = str(futu_cfg.get("opend_root") or "").strip()
            if opend_root:
                futu_out["opend_root"] = opend_root
            trd_env = str(futu_cfg.get("trd_env") or "").strip()
            if trd_env:
                futu_out["trd_env"] = trd_env
            if futu_out:
                normalized["futu"] = futu_out
        out[account] = normalized
    return out


def normalize_longbridge_account_settings(value: Any) -> dict[str, str]:
    """Keep credentials out of authoring config and bind one broker account."""
    if not isinstance(value, Mapping):
        raise ValueError("longbridge settings must be an object")
    allowed = {"account_id", "credentials_env_prefix", "region", "trd_env", "credential_binding_sha256"}
    if set(value) - allowed:
        raise ValueError("longbridge settings contain unsupported keys")
    account_id = value.get("account_id")
    prefix = value.get("credentials_env_prefix")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("longbridge.account_id must be a non-empty string")
    if not isinstance(prefix, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", prefix):
        raise ValueError("longbridge.credentials_env_prefix must be an uppercase environment prefix")
    region = value.get("region", "ap")
    environment = value.get("trd_env", "REAL")
    if region != "ap":
        raise ValueError("longbridge.region currently supports ap only")
    if environment != "REAL":
        raise ValueError("longbridge.trd_env currently supports REAL only")
    result = {"account_id": account_id.strip(), "credentials_env_prefix": prefix,
              "region": region, "trd_env": environment}
    if "credential_binding_sha256" in value:
        fingerprint = value["credential_binding_sha256"]
        if not isinstance(fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
            raise ValueError("longbridge.credential_binding_sha256 must contain 64 lowercase hexadecimal characters")
        result["credential_binding_sha256"] = fingerprint
    return result


def resolve_account_longbridge_settings(config: Mapping[str, Any], *, account: str | None) -> dict[str, str]:
    settings = account_settings_from_config(dict(config))
    item = settings.get(str(account or "").strip().lower(), {})
    if item.get("type") != ACCOUNT_TYPE_LONGBRIDGE:
        raise ValueError("account is not a longbridge account")
    return dict(item["longbridge"])


def resolve_account_broker(config: Mapping[str, Any], *, account: str | None) -> str:
    portfolio = config.get("portfolio")
    portfolio = portfolio if isinstance(portfolio, Mapping) else {}
    account = account or portfolio.get("account")
    if resolve_account_type(dict(config), account=account) == ACCOUNT_TYPE_LONGBRIDGE:
        return "长桥"
    return str(portfolio.get("broker") or "富途")


_FUNDS_MARKET_TOKENS = frozenset({"us", "hk"})
_FUNDS_KNOWN_BROKERS = frozenset({"富途", "长桥"})


def resolve_funds_account_broker(
    config: Mapping[str, Any] | None,
    *,
    account: str | None,
    requested_broker: str | None = None,
    allow_market_token: bool = False,
) -> tuple[str, str | None]:
    """Resolve authoritative broker for funds paths from account config.

    Never allows a market code (us/hk) to be used as a broker filter that drops
    option positions; rejects explicit broker values that conflict with the
    configured account broker.
    """
    from domain.domain.ledger.position_fields import normalize_broker

    cfg = dict(config) if isinstance(config, Mapping) else {}
    account_key = str(account or "").strip().lower() or None
    has_account_authority = bool(account_key) and (
        bool(cfg.get("account_settings"))
        or bool(cfg.get("accounts"))
        or bool(cfg.get("portfolio"))
    )
    raw_settings = cfg.get("account_settings")
    explicit_entry = None
    if account_key and isinstance(raw_settings, Mapping):
        for raw_k, raw_v in raw_settings.items():
            if str(raw_k or "").strip().lower() == account_key and isinstance(raw_v, Mapping):
                explicit_entry = raw_v
                break
    if explicit_entry is not None:
        explicit_type = str(explicit_entry.get("type") or ACCOUNT_TYPE_FUTU).strip().lower()
        if explicit_type == ACCOUNT_TYPE_LONGBRIDGE:
            configured_raw = "长桥"
        elif explicit_type == ACCOUNT_TYPE_FUTU:
            configured_raw = "富途"
        else:
            raise ValueError(f"account_settings.{account_key}.type must be one of: {', '.join(ACCOUNT_TYPES)}")
    else:
        configured_raw = resolve_account_broker(cfg, account=account_key)
    configured_norm = normalize_broker(configured_raw) or "富途"

    raw_req = str(requested_broker or "").strip()
    if not raw_req:
        return configured_norm, None

    if raw_req.lower() in _FUNDS_MARKET_TOKENS:
        if not allow_market_token:
            raise ValueError(
                f"account_broker_conflict: broker cannot be a market code ({raw_req!r})"
            )
        return configured_norm, raw_req.lower()

    req_norm = normalize_broker(raw_req)
    if req_norm not in _FUNDS_KNOWN_BROKERS:
        if has_account_authority:
            raise ValueError(
                f"account_broker_conflict: account={account_key!r} configured={configured_norm!r} requested={raw_req!r}"
            )
        return req_norm or configured_norm, None

    if has_account_authority and req_norm != configured_norm:
        raise ValueError(
            f"account_broker_conflict: account={account_key!r} configured={configured_norm!r} requested={req_norm!r}"
        )
    return req_norm, None


def resolve_account_type(config: dict[str, Any] | None, *, account: str | None) -> str:
    cfg = config if isinstance(config, dict) else {}
    account_key = str(account or "").strip().lower()
    if not account_key:
        return ACCOUNT_TYPE_FUTU

    settings = account_settings_from_config(cfg)
    item = settings.get(account_key)
    if isinstance(item, dict):
        acct_type = str(item.get("type") or "").strip().lower()
        if acct_type in ACCOUNT_TYPES:
            return acct_type

    return ACCOUNT_TYPE_FUTU


def resolve_account_futu_settings(config: Mapping[str, Any] | Any, *, account: str | None) -> dict[str, Any]:
    account_key = str(account or "").strip().lower()
    if not account_key:
        return {}
    settings = account_settings_from_config(dict(config) if isinstance(config, Mapping) else {})
    item = settings.get(account_key) if isinstance(settings, dict) else None
    futu_cfg = item.get("futu") if isinstance(item, dict) else None
    if isinstance(futu_cfg, dict):
        return dict(futu_cfg)

    if not isinstance(config, Mapping):
        return {}
    raw_settings = config.get("account_settings")
    if not isinstance(raw_settings, Mapping):
        return {}
    raw_item = raw_settings.get(account_key)
    if not isinstance(raw_item, Mapping):
        return {}
    raw_futu = raw_item.get("futu")
    return dict(raw_futu) if isinstance(raw_futu, Mapping) else {}


def resolve_futu_account_ids(config: Mapping[str, Any] | Any, *, account: str | None) -> list[str]:
    if account and resolve_account_type(dict(config) if isinstance(config, Mapping) else {}, account=account) != ACCOUNT_TYPE_FUTU:
        return []
    futu_cfg = resolve_account_futu_settings(config, account=account)
    account_id = str(futu_cfg.get("account_id") or "").strip()
    mapped_ids = _resolve_trade_intake_mapping_futu_account_ids(config, account=account)
    if account_id:
        return [account_id]
    cfg = dict(config) if isinstance(config, Mapping) else {}
    futu_accounts = [
        value
        for value in accounts_from_config(cfg)
        if resolve_account_type(cfg, account=value) == ACCOUNT_TYPE_FUTU
    ]
    if len(futu_accounts) != 1:
        return []
    return mapped_ids


def _offline_sole_futu_endpoint(cfg: Mapping[str, Any]) -> tuple[str | None, int | None]:
    """Pure offline endpoint lookup for legacy sole-Futu projection only.

    Never invokes provider admission, plugin_runtime, or MarketQuotePort, and
    never borrows endpoints from non-OpenD market-data providers.
    """
    market_data = cfg.get("market_data")
    if isinstance(market_data, Mapping):
        provider = str(market_data.get("provider") or "opend").strip()
        if provider and provider != "opend":
            return None, None
    from domain.domain.fetch_source import is_futu_fetch_source, resolve_symbol_fetch_source
    from src.application.config_profiles import apply_profiles
    from src.application.config_sections import resolve_templates_config

    profiles = resolve_templates_config(dict(cfg))
    endpoints: set[tuple[str, int]] = set()
    for raw in resolve_watchlist_config(dict(cfg)):
        try:
            item = apply_profiles(raw, profiles)
        except Exception:
            return None, None
        fetch = item.get("fetch") if isinstance(item.get("fetch"), Mapping) else {}
        source, _decision = resolve_symbol_fetch_source(fetch)
        if not is_futu_fetch_source(source):
            continue
        host = str(fetch.get("host") or "127.0.0.1").strip().lower()
        raw_port = fetch.get("port") if fetch.get("port") not in (None, "") else 11111
        parsed_port = parse_lossless_integer(raw_port)
        if not host or parsed_port is None or not 1 <= parsed_port <= 65535:
            return None, None
        endpoints.add((host, parsed_port))
    if len(endpoints) != 1:
        return None, None
    return next(iter(endpoints))


def resolve_account_broker_binding_sets(
    configs: list[tuple[str | None, Mapping[str, Any]]],
) -> dict[str, ResolvedAccountBrokerBindingSet]:
    """Resolve fail-closed broker authority across selected runtime configs."""

    from src.application.config_primitives import runtime_config_market

    contributions: dict[str, list[dict[str, Any]]] = {}
    for config_key, raw_config in configs:
        cfg = dict(raw_config) if isinstance(raw_config, Mapping) else {}
        futu_accounts = [
            account
            for account in accounts_from_config(cfg)
            if resolve_account_type(cfg, account=account) == ACCOUNT_TYPE_FUTU
        ]
        market = runtime_config_market(cfg)
        for account in futu_accounts:
            explicit = resolve_account_futu_settings(cfg, account=account)
            complete_explicit = all(
                explicit.get(key) not in (None, "")
                for key in ("host", "port", "account_id", "trd_env")
            )
            warnings: list[str] = []
            errors: list[str] = []
            settings = dict(explicit)
            authority = "account_settings"
            if not complete_explicit:
                if len(futu_accounts) != 1:
                    errors.append("multi-Futu runtime requires a complete account_settings broker binding")
                else:
                    authority = "legacy_single_futu_projection"
                    portfolio = cfg.get("portfolio")
                    legacy = portfolio.get("futu") if isinstance(portfolio, Mapping) else None
                    if isinstance(legacy, Mapping):
                        for key, value in legacy.items():
                            if settings.get(key) in (None, "") and value not in (None, ""):
                                settings[str(key)] = value
                    if settings.get("host") in (None, "") or settings.get("port") in (None, ""):
                        offline_host, offline_port = _offline_sole_futu_endpoint(cfg)
                        if settings.get("host") in (None, "") and offline_host is not None:
                            settings["host"] = offline_host
                        if settings.get("port") in (None, "") and offline_port is not None:
                            settings["port"] = offline_port
                    if settings.get("trd_env") in (None, ""):
                        settings["trd_env"] = "REAL"
                    warnings.append(
                        f"{account} uses legacy sole-Futu broker projection; configure account_settings.{account}.futu explicitly"
                    )
            ids = resolve_futu_account_ids(cfg, account=account)
            if settings.get("account_id") not in (None, ""):
                explicit_id = str(settings["account_id"]).strip()
                if explicit_id and explicit_id not in ids:
                    ids.insert(0, explicit_id)
            normalized_ids: list[str] = []
            for raw_id in ids:
                parsed = parse_lossless_integer(raw_id)
                if parsed is None:
                    errors.append("broker account id is not losslessly comparable")
                    continue
                normalized_ids.append(str(parsed))
            host = str(settings.get("host") or "").strip().lower()
            port = parse_lossless_integer(settings.get("port"))
            trd_env = str(settings.get("trd_env") or "").strip().upper()
            if not host or port is None or not 1 <= port <= 65535 or not trd_env or not normalized_ids:
                errors.append("broker binding is incomplete")
            contributions.setdefault(account, []).append(
                {
                    "config_key": str(config_key or "").strip().lower() or None,
                    "market": market,
                    "authority": authority,
                    "host": host or None,
                    "port": port,
                    "trd_env": trd_env or None,
                    "ids": tuple(dict.fromkeys(normalized_ids)),
                    "warnings": tuple(warnings),
                    "errors": tuple(errors),
                }
            )

    result: dict[str, ResolvedAccountBrokerBindingSet] = {}
    for account, rows in contributions.items():
        endpoints = {(row["host"], row["port"], row["trd_env"]) for row in rows if not row["errors"]}
        errors = [error for row in rows for error in row["errors"]]
        if len(endpoints) > 1:
            errors.append("broker endpoint or trd_env differs across runtime configs")
        endpoint = next(iter(endpoints)) if len(endpoints) == 1 else (None, None, None)
        members = tuple(
            ResolvedAccountBrokerBindingMember(
                config_key=row["config_key"],
                market=row["market"],
                authority_source=row["authority"],
                account_ids=row["ids"],
            )
            for row in rows
        )
        result[account] = ResolvedAccountBrokerBindingSet(
            account=account,
            status="ok" if not errors and len(endpoints) == 1 else "conflict",
            host=endpoint[0],
            port=endpoint[1],
            trd_env=endpoint[2],
            required_account_ids=tuple(sorted({value for row in rows for value in row["ids"]}, key=int)),
            members=members,
            compatibility_warnings=tuple(dict.fromkeys(warning for row in rows for warning in row["warnings"])),
            errors=tuple(dict.fromkeys(errors)),
        )

    ready_endpoints: dict[tuple[str, int], list[str]] = {}
    for account, binding in result.items():
        if binding.ok and binding.host is not None and binding.port is not None:
            ready_endpoints.setdefault((binding.host, binding.port), []).append(account)
    for endpoint, accounts in ready_endpoints.items():
        if len(accounts) < 2:
            continue
        for account in accounts:
            current = result[account]
            result[account] = ResolvedAccountBrokerBindingSet(
                account=current.account,
                status="conflict",
                host=None,
                port=None,
                trd_env=current.trd_env,
                required_account_ids=current.required_account_ids,
                members=current.members,
                compatibility_warnings=current.compatibility_warnings,
                errors=current.errors + ("multiple logical Futu accounts share one broker endpoint",),
            )
    return result


def resolve_account_trade_intake_enabled(config: Mapping[str, Any] | Any, *, account: str | None) -> bool:
    account_key = str(account or "").strip().lower()
    if not account_key:
        return False
    if resolve_account_type(dict(config) if isinstance(config, Mapping) else {}, account=account_key) != ACCOUNT_TYPE_FUTU:
        return False

    settings = account_settings_from_config(dict(config) if isinstance(config, Mapping) else {})
    item = settings.get(account_key) if isinstance(settings, dict) else None
    if isinstance(item, dict) and "trade_intake_enabled" in item:
        return bool(item.get("trade_intake_enabled"))

    if isinstance(config, Mapping):
        raw_settings = config.get("account_settings")
        raw_item = raw_settings.get(account_key) if isinstance(raw_settings, Mapping) else None
        if isinstance(raw_item, Mapping) and isinstance(raw_item.get("trade_intake_enabled"), bool):
            return bool(raw_item.get("trade_intake_enabled"))
    return True


def build_account_runtime_plan(config: dict[str, Any] | None, *, account: str) -> AccountRuntimePlan:
    account_key = str(account or "").strip().lower()
    cfg = config if isinstance(config, dict) else {}
    source_plan = build_account_portfolio_source_plan(cfg, account=account_key)
    futu_cfg = resolve_account_futu_settings(cfg, account=account_key)
    account_type = source_plan.account_type
    trade_source = "api" if account_type == ACCOUNT_TYPE_FUTU else "manual"
    portfolio_source = source_plan.primary_source

    return AccountRuntimePlan(
        account=account_key,
        account_type=account_type,
        portfolio_source=portfolio_source,
        trade_source=trade_source,
        trade_intake_enabled=resolve_account_trade_intake_enabled(cfg, account=account_key),
        futu_account_id=str(futu_cfg.get("account_id") or "").strip() or None,
        futu_host=str(futu_cfg.get("host") or "").strip() or None,
        futu_port=_int_or_none(futu_cfg.get("port")),
        futu_telnet_port=_int_or_none(futu_cfg.get("telnet_port")),
        futu_opend_root=str(futu_cfg.get("opend_root") or "").strip() or None,
        futu_trd_env=str(futu_cfg.get("trd_env") or "").strip() or None,
    )


def account_decision_scope(config: dict[str, Any] | None, *, account: str) -> dict[str, Any]:
    """Configured physical identity for immutable decisions, preserving Futu history."""
    if resolve_account_type(config, account=account) == ACCOUNT_TYPE_LONGBRIDGE:
        settings = resolve_account_longbridge_settings(config, account=account)
        return {"broker_id": "longbridge", "broker_account_id": settings["account_id"],
                "trade_env": settings["trd_env"],
                "credential_binding_sha256": settings.get("credential_binding_sha256")}
    plan = build_account_runtime_plan(config, account=account)
    return {"futu_account_id": plan.futu_account_id, "trade_env": plan.futu_trd_env}


def resolve_portfolio_source(config: dict[str, Any] | None, *, account: str | None) -> str:
    cfg = config if isinstance(config, dict) else {}
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), dict) else {}

    if "source_by_account" in portfolio_cfg:
        raise ValueError("portfolio.source_by_account is retired")

    value = portfolio_cfg.get("source") if isinstance(portfolio_cfg, dict) else None
    if value is not None and str(value).strip():
        return str(value).strip()
    return "auto"


def normalize_portfolio_source(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("", "auto"):
        return "auto"
    if raw in ("futu", "opend"):
        return "futu"
    if raw == ACCOUNT_TYPE_LONGBRIDGE:
        return raw
    raise ValueError(f"unsupported account portfolio source: {value}")


def build_account_portfolio_source_plan(
    config: dict[str, Any] | None,
    *,
    account: str | None,
    portfolio_source: str | None = None,
) -> AccountPortfolioSourcePlan:
    account_key = str(account or "").strip().lower() or None
    cfg = config if isinstance(config, dict) else {}
    account_type = resolve_account_type(cfg, account=account_key)
    requested_source = normalize_portfolio_source(
        portfolio_source if portfolio_source is not None else resolve_portfolio_source(cfg, account=account_key)
    )
    if requested_source not in {"auto", account_type}:
        raise ValueError(f"portfolio source {requested_source} does not match account type {account_type}")
    return AccountPortfolioSourcePlan(
        account=account_key,
        account_type=account_type,
        requested_source=requested_source,
        primary_source=account_type,
    )


def cash_footer_accounts_from_config(
    config: dict[str, Any] | None,
    *,
    fallback: tuple[str, ...] = DEFAULT_ACCOUNTS,
) -> list[str]:
    cfg = config if isinstance(config, dict) else {}
    notif_cfg = cfg.get("notifications") if isinstance(cfg.get("notifications"), dict) else {}
    explicit = notif_cfg.get("cash_footer_accounts") if isinstance(notif_cfg, dict) else None
    if explicit is not None:
        return normalize_accounts(explicit, fallback=fallback)
    return accounts_from_config(cfg, fallback=fallback)


def _normalize_account_ids(raw: Mapping[str, Any] | Any, *, account: str | None) -> list[str]:
    if not account or not isinstance(raw, Mapping):
        return []
    want = str(account or "").strip().lower()
    out: list[str] = []
    for acc_id, mapped in raw.items():
        if str(mapped or "").strip().lower() != want:
            continue
        key = str(acc_id or "").strip()
        if key:
            out.append(key)
    return out


def _resolve_trade_intake_mapping_futu_account_ids(config: Mapping[str, Any] | Any, *, account: str | None) -> list[str]:
    if not isinstance(config, Mapping):
        return []
    trade_intake = config.get("trade_intake")
    if not isinstance(trade_intake, Mapping):
        return []
    account_mapping = trade_intake.get("account_mapping")
    if not isinstance(account_mapping, Mapping):
        return []
    futu_mapping = account_mapping.get("futu")
    return _normalize_account_ids(futu_mapping, account=account)


def resolve_trade_intake_futu_account_ids(config: Mapping[str, Any] | Any, *, account: str | None) -> list[str]:
    return resolve_futu_account_ids(config, account=account)


def build_account_config_view(config: dict[str, Any] | None, *, account: str) -> AccountConfigView:
    account_key = str(account or "").strip().lower()
    cfg = config if isinstance(config, dict) else {}
    source_plan = build_account_portfolio_source_plan(cfg, account=account_key)
    futu_acc_ids = resolve_futu_account_ids(cfg, account=account_key)
    runtime_plan = build_account_runtime_plan(cfg, account=account_key)
    return AccountConfigView(
        account=account_key,
        account_type=source_plan.account_type,
        futu_acc_ids=futu_acc_ids,
        portfolio_source_plan=source_plan,
        runtime_plan=runtime_plan,
    )


def list_account_config_views(
    config: dict[str, Any] | None,
    *,
    fallback: tuple[str, ...] = DEFAULT_ACCOUNTS,
) -> list[AccountConfigView]:
    cfg = config if isinstance(config, dict) else {}
    return [
        build_account_config_view(cfg, account=account)
        for account in accounts_from_config(cfg, fallback=fallback)
    ]


def accounts_from_config_path(path: str | Path, *, fallback: tuple[str, ...] = DEFAULT_ACCOUNTS) -> list[str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        data = {}
    return accounts_from_config(data, fallback=fallback)


def _symbol_whitelist(symbols_arg: str | None, *, cfg: dict[str, Any]) -> set[str] | None:
    items = split_symbol_whitelist(symbols_arg)
    if items is None:
        return None
    out = {
        normalize_symbol_read(item, config=cfg)
        for item in items
    }
    return {item for item in out if item} or None


def build_account_runtime_config(
    *,
    base_cfg: dict[str, Any],
    cfg_path: Path,
    account: str,
    markets_to_run: list[str],
    symbols_arg: str | None = None,
) -> dict[str, Any]:
    """Build the exact account-scoped config shared by barrier and pipeline."""

    cfg = json.loads(json.dumps(base_cfg))
    cfg["config_source_path"] = str(Path(cfg_path).resolve())
    cfg.setdefault("portfolio", {})
    cfg["portfolio"]["account"] = str(account).strip().lower()
    cfg["portfolio"]["broker"] = resolve_account_broker(cfg, account=account)
    whitelist = _symbol_whitelist(symbols_arg, cfg=cfg)
    try:
        symbols = resolve_watchlist_config(cfg)
        if markets_to_run:
            symbols = [
                item
                for item in symbols
                if isinstance(item, dict) and item.get("broker") in markets_to_run
            ]
        if whitelist is not None:
            symbols = [
                item
                for item in symbols
                if isinstance(item, dict)
                and normalize_symbol_read(item.get("symbol"), config=cfg) in whitelist
            ]
        set_watchlist_config(cfg, symbols)
    except Exception:
        pass
    return cfg
