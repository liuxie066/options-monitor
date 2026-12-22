from __future__ import annotations

from copy import deepcopy
from difflib import get_close_matches
import math
from typing import Any, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.symbol_identity import canonical_symbol, symbol_market


WHEEL_POLICY_SCHEMA = "wheel_policy.v2"
WHEEL_POLICY_FIELDS = frozenset(
    {
        "min_dte",
        "max_dte",
        "min_abs_delta",
        "max_abs_delta",
        "min_annualized_net_premium_return",
        "min_net_premium_cny",
        "min_open_interest",
        "min_volume",
        "max_spread_ratio",
        "min_iv_rv_ratio",
        "min_iv_minus_rv",
    }
)
WHEEL_LEGACY_POLICY_FIELDS = frozenset(
    {
        "min_dte",
        "max_dte",
        "min_annualized_net_premium_return",
        "min_net_premium_cny",
        "max_spread_ratio",
        "min_iv_rv_ratio",
        "min_iv_minus_rv",
    }
)
WHEEL_ACTIVATION_DESCRIPTOR_FIELDS = frozenset(
    {"generation", "activated_at_ms", "deactivated_at_ms"}
)

WHEEL_CALL_DEFAULTS: dict[str, Any] = {
    "min_dte": 30,
    "max_dte": 45,
    "min_abs_delta": 0.25,
    "max_abs_delta": 0.35,
    "min_annualized_net_premium_return": 0.10,
    "min_net_premium_cny": 50.0,
    "min_open_interest": 300.0,
    "min_volume": 10.0,
    "max_spread_ratio": 0.40,
    "min_iv_rv_ratio": 1.0,
    "min_iv_minus_rv": 0.0,
}

WHEEL_PUT_DEFAULTS: dict[str, Any] = {
    "min_dte": 7,
    "max_dte": 60,
    "min_abs_delta": 0.25,
    "max_abs_delta": 0.35,
    "min_annualized_net_premium_return": 0.10,
    "min_net_premium_cny": 50.0,
    "min_open_interest": 300.0,
    "min_volume": 10.0,
    "max_spread_ratio": 0.40,
    "min_iv_rv_ratio": 1.0,
    "min_iv_minus_rv": 0.0,
}

WHEEL_DEFAULTS: dict[str, Any] = {
    "accounts": [],
    **{
        key: value
        for key, value in WHEEL_CALL_DEFAULTS.items()
        if key in WHEEL_LEGACY_POLICY_FIELDS
    },
    "call": deepcopy(WHEEL_CALL_DEFAULTS),
    "put": deepcopy(WHEEL_PUT_DEFAULTS),
    "activation_by_account": {},
}


def _normalized_account(value: Any) -> str:
    account = str(value or "").strip().lower()
    if not account:
        raise ValueError("Wheel config requires account")
    return account


def _normalized_market(value: Any) -> str:
    market = str(value or "").strip().lower()
    if market not in {"us", "hk"}:
        raise ValueError("Wheel config requires market us or hk")
    return market


def _resolved_market(config: Mapping[str, Any], explicit_market: str | None) -> str | None:
    if explicit_market is not None and str(explicit_market).strip():
        return _normalized_market(explicit_market)
    for key in ("_resolved", "_generated"):
        metadata = config.get(key)
        if isinstance(metadata, Mapping) and str(metadata.get("market") or "").strip():
            return _normalized_market(metadata.get("market"))
    return None


def _wheel_raw(config: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = config.get("wheel")
    if raw is None and any(
        key in config
        for key in {"call", "put", "overrides", "activation_by_account", *WHEEL_LEGACY_POLICY_FIELDS}
    ):
        raw = config
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("wheel must be an object")
    return raw


def resolve_wheel_policy(raw: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Resolve nested Wheel v2 policy without consulting runtime state."""

    source = raw or {}
    if not isinstance(source, Mapping):
        raise ValueError("wheel must be an object")
    legacy_call = {
        key: source[key]
        for key in WHEEL_LEGACY_POLICY_FIELDS
        if key in source
    }
    raw_call = source.get("call")
    raw_put = source.get("put")
    if raw_call is not None and not isinstance(raw_call, Mapping):
        raise ValueError("wheel.call must be an object")
    if raw_put is not None and not isinstance(raw_put, Mapping):
        raise ValueError("wheel.put must be an object")
    return {
        "call": {
            **WHEEL_CALL_DEFAULTS,
            **legacy_call,
            **dict(raw_call or {}),
        },
        "put": {
            **WHEEL_PUT_DEFAULTS,
            **dict(raw_put or {}),
        },
    }


def validate_wheel_policy_side(raw: Mapping[str, Any], path: str) -> None:
    """Validate a resolved direction with the existing configuration error semantics."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"{path} must be an object")
    unknown = sorted(str(key) for key in raw if key not in WHEEL_POLICY_FIELDS)
    if unknown:
        suggestions = []
        for key in unknown:
            match = get_close_matches(key, sorted(WHEEL_POLICY_FIELDS), n=1, cutoff=0.6)
            if match:
                suggestions.append(f"{key}->{match[0]}")
        hint = f"; did you mean: {', '.join(suggestions)}" if suggestions else ""
        raise ValueError(f"{path} contains unsupported keys: {', '.join(unknown)}{hint}")

    def number(key: str, expected: str = "a number") -> float:
        value = raw.get(key)
        try:
            if isinstance(value, bool):
                raise ValueError
            numeric = float(value)
        except Exception:
            raise ValueError(f"{path}.{key} must be {expected}") from None
        if not math.isfinite(numeric):
            raise ValueError(f"{path}.{key} must be a finite number")
        return numeric

    for key in ("min_dte", "max_dte"):
        numeric = number(key, "an integer")
        if not numeric.is_integer():
            raise ValueError(f"{path}.{key} must be an integer")
        if int(numeric) <= 0:
            raise ValueError(f"{path}.{key} must be > 0")
    if int(raw["min_dte"]) > int(raw["max_dte"]):
        raise ValueError(f"{path}.min_dte must be <= {path}.max_dte")
    for key in ("min_abs_delta", "max_abs_delta", "min_annualized_net_premium_return", "max_spread_ratio"):
        value = number(key)
        if value <= 0 or value > 1:
            raise ValueError(f"{path}.{key} must be within (0, 1]")
    if float(raw["min_abs_delta"]) > float(raw["max_abs_delta"]):
        raise ValueError(f"{path}.min_abs_delta must be <= {path}.max_abs_delta")
    if number("min_net_premium_cny") <= 0:
        raise ValueError(f"{path}.min_net_premium_cny must be > 0")
    for key in ("min_open_interest", "min_volume", "min_iv_rv_ratio", "min_iv_minus_rv"):
        if number(key) < 0:
            raise ValueError(f"{path}.{key} must be >= 0")


def normalize_wheel_overrides(raw: Any, *, market: str | None = None) -> dict[str, Any]:
    """Normalize sparse overlays without consulting runtime aliases or ordinary pools."""
    if not isinstance(raw, Mapping):
        raise ValueError("wheel.overrides must be an object")
    expected = _normalized_market(market) if market is not None else None
    out = {}
    seen = set()
    for key, block in raw.items():
        if not isinstance(key, str):
            raise ValueError("wheel.overrides symbol keys must be strings")
        symbol = canonical_symbol(key)
        actual = str(symbol_market(symbol) or "").lower()
        if not symbol or actual not in {"us", "hk"} or (expected and actual != expected):
            raise ValueError("wheel.overrides symbol market mismatch")
        expected = actual
        if symbol in seen:
            raise ValueError("wheel.overrides duplicate canonical symbol")
        seen.add(symbol)
        if not isinstance(block, Mapping) or set(block) - {"call", "put"}:
            raise ValueError("wheel.overrides symbol must contain only call/put objects")
        sides = {}
        for side, fields in block.items():
            if not isinstance(fields, Mapping) or set(fields) - WHEEL_POLICY_FIELDS:
                raise ValueError("wheel.overrides direction contains unsupported fields")
            if any(value is None or isinstance(value, bool) for value in fields.values()):
                raise ValueError("wheel.overrides values cannot be null or boolean")
            if fields:
                sides[side] = dict(fields)
        if sides:
            out[symbol] = sides
    return out


def resolve_wheel_symbol_policy(config: Mapping[str, Any], *, symbol: str, direction: str) -> dict[str, Any]:
    if direction not in {"call", "put"}:
        raise ValueError("Wheel direction must be call or put")
    raw = _wheel_raw(config)
    overlays = normalize_wheel_overrides(raw.get("overrides", {}))
    return {**resolve_wheel_policy(raw)[direction],
            **overlays.get(canonical_symbol(symbol), {}).get(direction, {})}


def normalize_wheel_activation_descriptor(raw: Mapping[str, Any]) -> dict[str, int | None]:
    """Return one strict, JSON-stable static activation descriptor."""

    if not isinstance(raw, Mapping):
        raise ValueError("Wheel activation descriptor must be an object")
    unknown = sorted(set(raw) - WHEEL_ACTIVATION_DESCRIPTOR_FIELDS)
    missing = sorted(WHEEL_ACTIVATION_DESCRIPTOR_FIELDS - set(raw))
    if unknown:
        raise ValueError(f"Wheel activation descriptor contains unsupported keys: {', '.join(unknown)}")
    if missing:
        raise ValueError(f"Wheel activation descriptor is missing keys: {', '.join(missing)}")
    generation = raw.get("generation")
    activated_at_ms = raw.get("activated_at_ms")
    deactivated_at_ms = raw.get("deactivated_at_ms")
    if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise ValueError("Wheel activation generation must be a positive integer")
    if isinstance(activated_at_ms, bool) or not isinstance(activated_at_ms, int) or activated_at_ms <= 0:
        raise ValueError("Wheel activated_at_ms must be a positive integer")
    if deactivated_at_ms is not None and (
        isinstance(deactivated_at_ms, bool)
        or not isinstance(deactivated_at_ms, int)
        or deactivated_at_ms <= activated_at_ms
    ):
        raise ValueError("Wheel deactivated_at_ms must be null or greater than activated_at_ms")
    return {
        "generation": generation,
        "activated_at_ms": activated_at_ms,
        "deactivated_at_ms": deactivated_at_ms,
    }


def normalize_wheel_activation_by_account(raw: Any) -> dict[str, dict[str, int | None]]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("wheel.activation_by_account must be an object")
    out: dict[str, dict[str, int | None]] = {}
    for raw_account, raw_descriptor in raw.items():
        account = _normalized_account(raw_account)
        if account in out:
            raise ValueError("wheel.activation_by_account contains duplicate normalized accounts")
        out[account] = normalize_wheel_activation_descriptor(raw_descriptor)
    return out


def normalize_wheel_accounts(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("wheel.accounts must be a list")
    accounts = [_normalized_account(value) for value in raw]
    if len(accounts) != len(set(accounts)):
        raise ValueError("wheel.accounts contains duplicate normalized accounts")
    return accounts


def materialize_wheel_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Materialize the static v2 config while preserving legacy Call fields."""

    source = raw or {}
    if not isinstance(source, Mapping):
        raise ValueError("wheel must be an object")
    policy = resolve_wheel_policy(source)
    accounts = normalize_wheel_accounts(source.get("accounts", []))
    out = {
        **dict(source),
        "accounts": accounts,
        "call": policy["call"],
        "put": policy["put"],
        "activation_by_account": normalize_wheel_activation_by_account(
            source.get("activation_by_account")
        ),
    }
    overlays = normalize_wheel_overrides(source.get("overrides", {}))
    out.pop("overrides", None)
    if overlays:
        out["overrides"] = overlays
    return out



def build_wheel_policy_payload(
    config: Mapping[str, Any],
    *,
    market: str,
    account: str,
) -> dict[str, Any]:
    policy = resolve_wheel_policy(_wheel_raw(config))
    out = {
        "schema_version": WHEEL_POLICY_SCHEMA,
        "market": _normalized_market(market),
        "account": _normalized_account(account),
        "call": policy["call"],
        "put": policy["put"],
    }
    overlays = normalize_wheel_overrides(_wheel_raw(config).get("overrides", {}), market=market)
    if overlays:
        out["overrides"] = overlays
    return out


def build_wheel_policy_hash(
    config: Mapping[str, Any],
    *,
    market: str,
    account: str,
) -> str:
    return canonical_sha256(
        build_wheel_policy_payload(config, market=market, account=account)
    )


wheel_policy_sha256 = build_wheel_policy_hash


def resolve_wheel_activation_descriptor(
    config: Mapping[str, Any],
    *,
    market: str,
    account: str,
) -> dict[str, Any] | None:
    account_value = _normalized_account(account)
    raw = _wheel_raw(config)
    by_account = normalize_wheel_activation_by_account(raw.get("activation_by_account"))
    descriptor = by_account.get(account_value)
    if descriptor is None:
        return None
    policy_hash = build_wheel_policy_hash(
        config,
        market=market,
        account=account_value,
    )
    return {
        "market": _normalized_market(market),
        "account": account_value,
        **descriptor,
        "policy_hash": policy_hash,
    }


def resolve_wheel_config(
    config: Mapping[str, Any],
    account: str,
    *,
    market: str | None = None,
) -> dict[str, Any]:
    """Return one account's pure Wheel policy and static activation expectation."""

    account_value = _normalized_account(account)
    raw = _wheel_raw(config)
    static = materialize_wheel_config(raw)
    market_value = _resolved_market(config, market)
    descriptor = (
        resolve_wheel_activation_descriptor(
            config,
            market=market_value,
            account=account_value,
        )
        if market_value is not None
        else None
    )
    call_policy = dict(static["call"])
    account_configured = account_value in static["accounts"]
    statically_open = bool(
        descriptor is not None
        and descriptor.get("deactivated_at_ms") is None
        and account_configured
    )
    return {
        **static,
        **call_policy,
        "min_delta": call_policy["min_abs_delta"],
        "account": account_value,
        "market": market_value,
        "activation_descriptor": descriptor,
        "account_configured": account_configured,
        "policy_hash": descriptor.get("policy_hash") if descriptor else None,
        "policy_sha256": descriptor.get("policy_hash") if descriptor else None,
        "enabled_for_new_lifecycle": statically_open,
    }


def _window_identity(raw: Mapping[str, Any]) -> dict[str, Any]:
    policy_sha256 = str(
        raw.get("policy_sha256") or raw.get("policy_hash") or ""
    ).strip().lower()
    if len(policy_sha256) != 64 or any(value not in "0123456789abcdef" for value in policy_sha256):
        raise ValueError("Wheel policy hash must be 64 lowercase hexadecimal characters")
    return {
        "market": _normalized_market(raw.get("market")),
        "account": _normalized_account(raw.get("account")),
        **normalize_wheel_activation_descriptor(
            {
                key: raw.get(key)
                for key in WHEEL_ACTIVATION_DESCRIPTOR_FIELDS
            }
        ),
        "policy_sha256": policy_sha256,
    }


def evaluate_wheel_activation_readiness(
    descriptor: Mapping[str, Any] | None,
    durable_window: Mapping[str, Any] | None,
    *,
    account_configured: bool,
) -> dict[str, Any]:
    """Compare static config with the durable window without performing I/O."""

    if not account_configured:
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "disabled",
            "reason_code": "account_not_configured",
            "policy_drift": False,
        }
    if descriptor is None:
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "disabled",
            "reason_code": "missing_descriptor",
            "policy_drift": False,
        }
    if durable_window is None:
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "disabled",
            "reason_code": "missing_window",
            "policy_drift": False,
        }
    try:
        expected = _window_identity(descriptor)
        actual = _window_identity(durable_window)
        if "effective_policy_hash" in durable_window or "policy_binding_revision" in durable_window:
            effective_hash = durable_window.get("effective_policy_hash")
            revision = durable_window.get("policy_binding_revision")
            if (
                not isinstance(effective_hash, str)
                or len(effective_hash) != 64
                or any(value not in "0123456789abcdef" for value in effective_hash)
                or type(revision) is not int
                or revision < 0
                or (revision == 0 and effective_hash != actual["policy_sha256"])
            ):
                raise ValueError("invalid Wheel effective policy binding")
            actual["policy_sha256"] = effective_hash
    except (TypeError, ValueError):
        expected = actual = None
    if expected is None or actual is None:
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "config_mismatch",
            "reason_code": "descriptor_mismatch",
            "policy_drift": False,
        }
    identity_fields = (
        "market",
        "account",
        "generation",
        "activated_at_ms",
        "deactivated_at_ms",
    )
    boundary_matches = all(expected[key] == actual[key] for key in identity_fields)
    policy_drift = expected["policy_sha256"] != actual["policy_sha256"]
    if not boundary_matches:
        # A broken activation boundary is not policy drift: the window identity itself is
        # wrong, so no policy rebind can accept it. Reporting False here keeps
        # `policy_drift is True` a precise, actionable claim (see `descriptor_mismatch` below).
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "config_mismatch",
            "reason_code": "descriptor_mismatch",
            "policy_drift": False,
        }
    if expected["deactivated_at_ms"] is not None:
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "disabled",
            "reason_code": "closed_window",
            "policy_drift": policy_drift,
        }
    if policy_drift:
        # The only refusal `wheel activation accept-policy` can clear: the boundary is intact
        # and the window is open, so an append-only binding can rebind the effective policy hash.
        return {
            "ready": False,
            "enabled_for_new_lifecycle": False,
            "monitoring_gate": "config_mismatch",
            "reason_code": "descriptor_mismatch",
            "policy_drift": True,
        }
    return {
        "ready": True,
        "enabled_for_new_lifecycle": True,
        "monitoring_gate": "enabled",
        "reason_code": None,
    }


def detect_wheel_policy_drift(
    prior: Mapping[str, Any] | None,
    current: Mapping[str, Any] | None,
    *,
    market: str | None,
) -> dict[str, Any] | None:
    """Compare two Wheel configs for drift that would refuse an already-bound window.

    Pure and I/O-free so `config build` can warn before publishing a snapshot that would
    turn a ready gate into `config_mismatch`. Only accounts carrying an activation
    descriptor are compared: an account with no window has no binding to refuse.
    """

    if not isinstance(prior, Mapping) or not isinstance(current, Mapping):
        return None
    market_value = str(market or "").strip().lower()
    if market_value not in {"us", "hk"}:
        return None
    prior_accounts = normalize_wheel_activation_by_account(
        _wheel_raw(prior).get("activation_by_account")
    )
    current_accounts = normalize_wheel_activation_by_account(
        _wheel_raw(current).get("activation_by_account")
    )
    changed: list[dict[str, Any]] = []
    for account in sorted(set(prior_accounts) | set(current_accounts)):
        policy_changed = build_wheel_policy_hash(
            prior, market=market_value, account=account
        ) != build_wheel_policy_hash(current, market=market_value, account=account)
        boundary_changed = prior_accounts.get(account) != current_accounts.get(account)
        if policy_changed or boundary_changed:
            changed.append(
                {
                    "account": account,
                    "policy_changed": policy_changed,
                    "boundary_changed": boundary_changed,
                }
            )
    if not changed:
        return None
    return {
        "accounts": changed,
        "policy_accounts": [item["account"] for item in changed if item["policy_changed"]],
        "boundary_accounts": [item["account"] for item in changed if item["boundary_changed"]],
    }


__all__ = [
    "require_wheel_activation",
    "normalize_wheel_accounts",
    "WHEEL_ACTIVATION_DESCRIPTOR_FIELDS",
    "WHEEL_CALL_DEFAULTS",
    "WHEEL_DEFAULTS",
    "WHEEL_LEGACY_POLICY_FIELDS",
    "WHEEL_POLICY_FIELDS",
    "WHEEL_POLICY_SCHEMA",
    "WHEEL_PUT_DEFAULTS",
    "build_wheel_policy_hash",
    "build_wheel_policy_payload",
    "detect_wheel_policy_drift",
    "evaluate_wheel_activation_readiness",
    "materialize_wheel_config",
    "normalize_wheel_activation_by_account",
    "normalize_wheel_activation_descriptor",
    "resolve_wheel_activation_descriptor",
    "resolve_wheel_config",
    "resolve_wheel_policy",
    "normalize_wheel_overrides",
    "validate_wheel_policy_side",
    "resolve_wheel_symbol_policy",
    "wheel_policy_sha256",
]


def require_wheel_activation(
    *,
    durable_window: Mapping[str, Any] | None,
    market: str,
    branch: Mapping[str, Any],
    activation_descriptor: Mapping[str, Any] | None,
    account_configured: bool,
    policy_sha256: str,
) -> None:
    if not account_configured:
        raise ValueError("wheel_disabled: account_not_configured")
    market_value = str(market or "").strip().lower()
    policy_hash = str(policy_sha256 or "").strip().lower()
    descriptor_policy = str(
        (activation_descriptor or {}).get("policy_sha256")
        or (activation_descriptor or {}).get("policy_hash")
        or ""
    ).strip().lower()
    if (
        market_value not in {"us", "hk"}
        or symbol_market(branch.get("symbol")) != market_value.upper()
        or activation_descriptor is None
        or policy_hash != descriptor_policy
    ):
        raise ValueError("wheel_disabled: descriptor_mismatch")
    readiness = evaluate_wheel_activation_readiness(
        activation_descriptor,
        durable_window,
        account_configured=account_configured,
    )
    if not readiness["ready"]:
        raise ValueError(
            f"wheel_disabled: {readiness['reason_code'] or 'descriptor_mismatch'}"
        )


def wheel_activation_request_hash(
    *, action: str, market: str, account: str, expected_current_generation: int,
    request_id: str, actor: str, policy_sha256: str,
) -> str:
    return canonical_sha256({
        "schema_version": "wheel_activation_request.v1", "action": action,
        "market": market, "account": account,
        "expected_current_generation": expected_current_generation,
        "request_id": request_id, "actor": actor, "policy_sha256": policy_sha256,
    })


def resolve_wheel_activation_request(
    windows: list[dict[str, Any]], *, action: str, request_id: str,
    request_hash: str, policy_sha256: str, expected_generation: int,
) -> dict[str, Any] | None:
    latest = windows[-1] if windows else None
    matches = [row for row in windows if request_id in (
        row.get("activation_request_id"), row.get("deactivation_request_id"),
    )]
    if matches:
        row = matches[0]
        prefix = "activation" if action == "enable" else "deactivation"
        if (len(matches) != 1 or row.get(f"{prefix}_request_id") != request_id
                or row.get(f"{prefix}_request_hash") != request_hash
                or row.get("policy_hash") != policy_sha256):
            raise ValueError("wheel activation request identity conflict")
        if row != latest or (action == "enable" and row["deactivated_at_ms"] is not None):
            raise ValueError("wheel activation request superseded by a later operation")
        if action == "enable" and int(latest.get("policy_binding_revision", 0)) > 0:
            raise ValueError("wheel activation request superseded by policy binding")
        return row
    if expected_generation != (int(latest["generation"]) if latest else 0):
        raise ValueError("wheel activation generation conflict")
    if action == "enable" and latest and latest["deactivated_at_ms"] is None:
        raise ValueError("wheel activation window is already open")
    if action == "disable" and (not latest or latest["deactivated_at_ms"] is not None):
        raise ValueError("wheel activation window is not open")
    return None


def wheel_activation_window_descriptor(window: Mapping[str, Any] | None, *, include_binding: bool = False) -> dict[str, Any] | None:
    if not isinstance(window, Mapping):
        return None
    return {
        **{key: window[key] for key in ("effective_policy_hash", "policy_binding_revision") if include_binding and key in window},
        "market": str(window.get("market") or "").strip().lower(),
        "account": str(window.get("account") or "").strip().lower(),
        "generation": int(window.get("generation") or 0),
        "activated_at_ms": int(window.get("activated_at_ms") or 0),
        "deactivated_at_ms": (
            int(window["deactivated_at_ms"])
            if window.get("deactivated_at_ms") is not None
            else None
        ),
        "policy_sha256": str(
            window.get("policy_sha256") or window.get("policy_hash") or ""
        ).strip().lower(),
    }
