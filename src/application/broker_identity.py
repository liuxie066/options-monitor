"""Pure offline broker account identity and credential-binding helpers.

This module performs pure local configuration projection and cryptographic
credential-binding verification only. It never calls ``require_plugin``,
never imports provider SDKs or ``provider_admission``, never calls
``MarketQuotePort``, and never performs network or subprocess I/O.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from typing import Any

from domain.domain.fetch_source import is_futu_fetch_source, normalize_fetch_source
from domain.domain.ledger.position_fields import normalize_account
from src.application.account_config import (
    ACCOUNT_TYPE_FUTU,
    ACCOUNT_TYPE_LONGBRIDGE,
    _offline_sole_futu_endpoint,
    accounts_from_config,
    resolve_account_futu_settings,
    resolve_account_longbridge_settings,
    resolve_account_type,
    resolve_futu_account_ids,
)
from src.application.config_primitives import runtime_config_market
from src.application.settings import build_effective_env
from src.ports.broker_identity import (
    BrokerAccountIdentity,
    CredentialBindingVerification,
)


_VALID_TRD_ENVS = {"REAL", "SIMULATE"}
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_ENV_PREFIX_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def normalize_broker_environment(value: Any, *, default: str | None = None) -> str:
    raw = str(value if value not in (None, "") else (default or "")).strip().upper()
    if not raw:
        raise ValueError("broker environment is required; configure REAL or SIMULATE explicitly")
    if raw in _VALID_TRD_ENVS:
        return raw
    raise ValueError(f"invalid futu trd_env={value!r}; expected REAL or SIMULATE")


def runtime_market_lower(cfg: Mapping[str, Any], *, fallback: str = "unknown") -> str:
    for key in ("_resolved", "_generated"):
        node = cfg.get(key)
        if isinstance(node, Mapping):
            value = str(node.get("market") or "").strip().lower()
            if value:
                return value
    raw = runtime_config_market(cfg)
    if raw:
        return raw.lower()
    return str(fallback or "").strip().lower() or "unknown"


def _global_market_data_provider_offline(cfg: Mapping[str, Any]) -> str:
    market_data = cfg.get("market_data")
    if isinstance(market_data, Mapping):
        raw = str(market_data.get("provider") or "opend").strip()
        if raw:
            return raw
    return "opend"


def infer_futu_broker_settings_offline(
    cfg: Mapping[str, Any] | Any,
    *,
    account: str | None = None,
    allow_shared_portfolio_in_multi_account: bool = False,
) -> dict[str, Any]:
    """Infer Futu broker connection/environment settings strictly from local config.

    Shares the exact offline projection rules of ``resolve_account_broker_binding_sets``:
    - Explicit ``account_settings.<account>.futu`` always takes precedence.
    - By default (``allow_shared_portfolio_in_multi_account=False``, required by
      physical-binding entrypoints), legacy fallback (``portfolio.futu`` and
      sole-Futu OpenD symbol endpoint) is only permitted for a single-Futu
      (or unnamed) runtime so multi-Futu configs with missing per-account
      bindings remain fail-closed.
    - Ordinary shared portfolio readers may opt into
      ``allow_shared_portfolio_in_multi_account=True`` to inherit explicit
      ``portfolio.futu`` across multi-Futu configs while still forbidding
      symbol ``fetch`` borrowing.
    - Non-OpenD global ``market_data.provider`` never lends symbol ``fetch``
      endpoints or broker fields to Futu broker settings.
    """
    if not isinstance(cfg, Mapping):
        return {}

    account_key = normalize_account(account) if account else ""
    explicit = resolve_account_futu_settings(dict(cfg), account=account_key) if account_key else {}
    futu_accounts = [
        value
        for value in accounts_from_config(dict(cfg))
        if resolve_account_type(dict(cfg), account=value) == ACCOUNT_TYPE_FUTU
    ]
    allow_legacy_projection = (not account_key) or (len(futu_accounts) <= 1)

    out: dict[str, Any] = {}
    if allow_legacy_projection or allow_shared_portfolio_in_multi_account:
        portfolio_cfg = cfg.get("portfolio")
        if isinstance(portfolio_cfg, Mapping):
            raw = portfolio_cfg.get("futu")
            if isinstance(raw, Mapping):
                out.update({str(k): v for k, v in raw.items() if v not in (None, "")})

    if allow_legacy_projection and _global_market_data_provider_offline(cfg) == "opend":
        if out.get("host") in (None, "") or out.get("port") in (None, ""):
            offline_host, offline_port = _offline_sole_futu_endpoint(cfg)
            if out.get("host") in (None, "") and offline_host is not None:
                out["host"] = offline_host
            if out.get("port") in (None, "") and offline_port is not None:
                out["port"] = offline_port
        symbols = cfg.get("symbols") or cfg.get("watchlist") or []
        if isinstance(symbols, list):
            for item in symbols:
                if not isinstance(item, Mapping):
                    continue
                fetch = item.get("fetch")
                if not isinstance(fetch, Mapping):
                    continue
                src = normalize_fetch_source(fetch.get("source", "opend"))
                if not is_futu_fetch_source(src):
                    continue
                for key in ("trd_env", "acc_id", "trd_market", "cash_currency"):
                    if out.get(key) in (None, "") and fetch.get(key) not in (None, ""):
                        out[key] = fetch.get(key)
                if out.get("trd_env"):
                    break

    for key, value in explicit.items():
        if value not in (None, ""):
            out[str(key)] = value

    if out.get("trd_env") not in (None, ""):
        out["trd_env"] = normalize_broker_environment(out.get("trd_env"))
    return out


def _longbridge_credentials_from_env(
    settings: Mapping[str, Any],
    environ: Mapping[str, str],
) -> dict[str, str]:
    prefix = str(settings.get("credentials_env_prefix") or "")
    if not _ENV_PREFIX_RE.fullmatch(prefix):
        raise ValueError("longbridge credentials_env_prefix must be an environment name prefix")
    credentials: dict[str, str] = {}
    for field in ("app_key", "app_secret", "access_token"):
        name = f"{prefix}_{field.upper()}"
        value = environ.get(name)
        if not value or not value.strip():
            raise ValueError(f"longbridge credential environment variable missing: {name}")
        credentials[field] = value
    return credentials


def compute_longbridge_credential_binding_sha256(
    settings: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Compute Longbridge user-confirmed credential-account SHA256 purely offline."""
    if settings.get("region") != "ap" or settings.get("trd_env") != "REAL":
        raise ValueError("longbridge binding preview currently requires ap/REAL")
    account_id = settings.get("account_id")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ValueError("longbridge account_id must be a nonempty string")
    env = build_effective_env().values if environ is None else environ
    credentials = _longbridge_credentials_from_env(settings, env)
    payload = {
        "schema_version": "longbridge.credential_account_binding.v1",
        **credentials,
        **{key: settings[key] for key in ("account_id", "region", "trd_env")},
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def verify_broker_credential_binding(
    settings: Mapping[str, Any],
    *,
    logical_account: str = "",
    broker_id: str = ACCOUNT_TYPE_LONGBRIDGE,
    environ: Mapping[str, str] | None = None,
) -> CredentialBindingVerification:
    """Pure offline verification of user-confirmed broker credential binding."""
    account_norm = str(logical_account or "").strip().lower()
    broker_norm = str(broker_id or "").strip().lower()
    raw_account_id = str(settings.get("account_id") or "").strip() or None
    expected = settings.get("credential_binding_sha256")
    expected_str = expected if isinstance(expected, str) else None

    if broker_norm != ACCOUNT_TYPE_LONGBRIDGE:
        return CredentialBindingVerification(
            broker_id=broker_norm or "unknown",
            logical_account=account_norm,
            physical_account_id=raw_account_id,
            status="unavailable",
            expected_sha256=expected_str,
            actual_sha256=None,
            broker_echoed=False,
            error_code="unsupported_broker_credential_binding",
        )

    if expected is None:
        return CredentialBindingVerification(
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            logical_account=account_norm,
            physical_account_id=raw_account_id,
            status="unavailable",
            expected_sha256=None,
            actual_sha256=None,
            broker_echoed=False,
            error_code="longbridge_account_identity_unverified",
        )

    if not isinstance(expected, str) or not _SHA256_HEX_RE.fullmatch(expected):
        return CredentialBindingVerification(
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            logical_account=account_norm,
            physical_account_id=raw_account_id,
            status="invalid",
            expected_sha256=expected_str,
            actual_sha256=None,
            broker_echoed=False,
            error_code="longbridge_credential_binding_invalid",
        )

    try:
        actual = compute_longbridge_credential_binding_sha256(settings, environ=environ)
    except ValueError:
        return CredentialBindingVerification(
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            logical_account=account_norm,
            physical_account_id=raw_account_id,
            status="unavailable",
            expected_sha256=expected,
            actual_sha256=None,
            broker_echoed=False,
            error_code="longbridge_binding_credentials_unavailable",
        )

    if not hmac.compare_digest(expected, actual):
        return CredentialBindingVerification(
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            logical_account=account_norm,
            physical_account_id=raw_account_id,
            status="mismatch",
            expected_sha256=expected,
            actual_sha256=actual,
            broker_echoed=False,
            error_code="longbridge_credential_binding_mismatch",
        )

    return CredentialBindingVerification(
        broker_id=ACCOUNT_TYPE_LONGBRIDGE,
        logical_account=account_norm,
        physical_account_id=raw_account_id,
        status="verified",
        expected_sha256=expected,
        actual_sha256=actual,
        broker_echoed=False,
        error_code=None,
    )


def resolve_broker_account_identity(
    config: Mapping[str, Any],
    *,
    account: str | None,
    environ: Mapping[str, str] | None = None,
) -> BrokerAccountIdentity:
    """Resolve logical account to a neutral offline BrokerAccountIdentity."""
    cfg = dict(config) if isinstance(config, Mapping) else {}
    logical = str(account or "").strip().lower()
    broker_id = resolve_account_type(cfg, account=account)
    portfolio_cfg = cfg.get("portfolio") if isinstance(cfg.get("portfolio"), Mapping) else {}
    base_currency = str(portfolio_cfg.get("base_currency") or "CNY")
    market = runtime_market_lower(cfg, fallback=base_currency)

    if broker_id == ACCOUNT_TYPE_LONGBRIDGE:
        try:
            settings = resolve_account_longbridge_settings(cfg, account=account)
        except ValueError as exc:
            return BrokerAccountIdentity(
                logical_account=logical,
                broker_id=ACCOUNT_TYPE_LONGBRIDGE,
                physical_account_ids=(),
                environment=None,
                market=market,
                binding_status="missing",
                credential_binding_sha256=None,
                broker_echoed=False,
                errors=(str(exc),),
            )
        verification = verify_broker_credential_binding(
            settings,
            logical_account=logical,
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            environ=environ,
        )
        account_id = str(settings.get("account_id") or "").strip()
        env_str = str(settings.get("trd_env") or "").strip().upper() or None
        return BrokerAccountIdentity(
            logical_account=logical,
            broker_id=ACCOUNT_TYPE_LONGBRIDGE,
            physical_account_ids=(account_id,) if account_id else (),
            environment=env_str,
            market=market,
            binding_status="ok" if verification.verified and account_id else "unverified",
            credential_binding_sha256=verification.actual_sha256 if verification.verified else None,
            broker_echoed=False,
            errors=(verification.error_code,) if verification.error_code else (),
        )

    if broker_id == ACCOUNT_TYPE_FUTU:
        errors: list[str] = []
        try:
            ids = tuple(str(v).strip() for v in resolve_futu_account_ids(cfg, account=account) if str(v).strip())
            settings = infer_futu_broker_settings_offline(cfg, account=account)
        except ValueError as exc:
            ids = ()
            settings = {}
            errors.append(str(exc))
        env_str = str(settings.get("trd_env") or "").strip().upper() or None
        if len(ids) == 1 and not errors:
            status = "ok"
        elif len(ids) > 1:
            status = "conflict"
            errors.append("multiple physical Futu account_ids configured")
        else:
            status = "missing"
            if not errors:
                errors.append("missing physical Futu account_id")
        return BrokerAccountIdentity(
            logical_account=logical,
            broker_id=ACCOUNT_TYPE_FUTU,
            physical_account_ids=ids,
            environment=env_str,
            market=market,
            binding_status=status,
            credential_binding_sha256=None,
            broker_echoed=None,
            errors=tuple(errors),
        )

    return BrokerAccountIdentity(
        logical_account=logical,
        broker_id=str(broker_id or "unknown"),
        physical_account_ids=(),
        environment=None,
        market=market,
        binding_status="missing",
        errors=(f"unsupported broker type: {broker_id}",),
    )


def expected_broker_capacity_authority(
    config: Mapping[str, Any],
    *,
    account: str | None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build the domain-compatible capacity authority dict purely offline.

    Retains Longbridge v2/v4 provenance (never storing Longbridge ID as
    ``futu_account_id``) and historical Futu v1/v2/v3 compatibility.
    """
    identity = resolve_broker_account_identity(config, account=account, environ=environ)
    if identity.broker_id == ACCOUNT_TYPE_LONGBRIDGE:
        account_id = identity.physical_account_ids[0] if len(identity.physical_account_ids) == 1 else None
        return {
            "logical_account": identity.logical_account,
            "broker_id": ACCOUNT_TYPE_LONGBRIDGE,
            "broker_account_id": account_id,
            "credential_binding_sha256": identity.credential_binding_sha256,
            "trd_env": identity.environment,
            "market": identity.market,
        }
    return {
        "logical_account": identity.logical_account,
        "futu_account_id": identity.physical_account_ids[0] if len(identity.physical_account_ids) == 1 else None,
        "trd_env": identity.environment,
        "market": identity.market,
    }


__all__ = [
    "compute_longbridge_credential_binding_sha256",
    "expected_broker_capacity_authority",
    "infer_futu_broker_settings_offline",
    "normalize_broker_environment",
    "resolve_broker_account_identity",
    "runtime_market_lower",
    "verify_broker_credential_binding",
]
