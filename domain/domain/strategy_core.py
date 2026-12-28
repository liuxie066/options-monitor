"""Ordinary CSP/CC calculations over resolved, offline facts.

Callers retain their prefilter/cash/underwriting phase order. Evaluation accepts
only rows reaching underwriting; prior-stage rejects stay with the caller.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timezone
from functools import cached_property
import json
import math
from typing import Any, Callable

from domain.domain.candidate_defaults import (
    DEFAULT_MAX_ABS_DELTA, DEFAULT_SELL_CALL_WINDOW, DEFAULT_SELL_PUT_WINDOW, default_max_abs_delta,
)
from domain.domain.currency_conversion import (
    CurrencyConverter, ExchangeRates, covered_notional_cny, enrich_short_vol_contract_cny_fields,
)
from domain.domain.decision_state_fingerprint import canonicalize_decision_value
from domain.domain.engine.candidate_engine import (
    CandidateCalculationError, calculate_opening_candidate_metrics, rank_candidate_rows, explain_candidate_rank,
    build_candidate_decision, validate_candidate_decision_payload, opening_qualification_rejects, merge_opening_rejects,
)
from domain.domain.engine.same_symbol_ranking import evaluate_net_delivery_group
from domain.domain.insurance_underwriting import (
    INSURANCE_UNDERWRITING_PROFILE, InsuranceUnderwritingConfig, evaluate_underwriting_candidate,
    underwriting_fields, build_underwriting_result,
)
from domain.domain.portfolio_assignment_scenario import normalize_scan_currency
from domain.domain.risk_capacity import (
    SellPutEffectiveCash,
    compute_sell_call_share_capacity,
    compute_sell_put_cash_capacity,
    compute_sell_put_effective_cash,
    exact_put_contract_requirement,
    exact_whole_contracts_affordable,
)
from domain.domain.sell_call_config import resolve_effective_sell_call_min_strike
from domain.domain.short_vol_assessment import ShortVolPortfolioContext, _float, portfolio_concentration_fields
from domain.domain.trade_contract_identity import require_option_multiplier
from domain.domain.strategy_identity import (
    IDENTITY_FORMAT, implementation_policy_hash, strategy_policy_hash, ranking_profile_from_identities,
    validate_strategy_identity as _validated_strategy_identity,
)

__version__ = "0.2.1"


def runtime_identity() -> dict[str, str | None]:
    """Return source runtime identity for sealed strategy snapshots."""
    return {"mode": "source", "core_version": __version__, "build_digest": None}


def _mode(mode: str) -> str:
    if mode not in ("put", "call"):
        raise ValueError("mode must be put or call")
    return mode


@dataclass(frozen=True)
class StrategyTemplate:
    template_id: str
    version: str
    mode: str
    constraints: Callable[..., dict[str, Any]]
    evaluate: Callable[..., dict[str, Any]]
    rank: Callable[..., list[dict[str, Any]]]
    explain: Callable[..., dict[str, Any]]


def _no_constraints(row, *, mode, cfg):
    return {}


def _baseline_call_constraints(row, *, mode, cfg):
    effective = resolve_effective_sell_call_min_strike(
        min_strike=cfg.min_strike, avg_cost=row.get("avg_cost"), cost_multiplier=cfg.min_strike_cost_multiplier,
    )
    spot = _float(row.get("spot"))
    if spot is not None:
        effective = spot if effective is None else max(effective, spot)
    return {"effective_min_strike": effective} if effective is not None else {}


def _baseline_evaluate(row, *, mode, cfg):
    return evaluate_underwriting_candidate(row, mode=mode, cfg=cfg)["opening_decision"]


def _baseline_rank(rows, *, mode, ranking_profile):
    return rank_candidate_rows(rows, mode=mode, sell_put_ranking_profile=ranking_profile)


def _baseline_explain(row, *, mode, cfg, group_evaluation=None):
    return explain_candidate_rank(row, mode=mode, group_evaluation=group_evaluation)


# Source-distributed implementations only; no registration API or serialized callbacks.
_TEMPLATES = {
    (name, "0.2.1"): StrategyTemplate(name, "0.2.1", mode, constraints,
                                    _baseline_evaluate, _baseline_rank, _baseline_explain)
    for name, mode, constraints in (("csp_baseline", "put", _no_constraints),
                                    ("cc_baseline", "call", _baseline_call_constraints))
}


def _lookup_template(template_id: str, version: str, mode: str) -> StrategyTemplate:
    descriptor = _TEMPLATES.get((template_id, version))
    if descriptor is None or (descriptor.template_id, descriptor.version, descriptor.mode) != (template_id, version, mode):
        raise ValueError(f"unavailable strategy template: {template_id}@{version} for {mode}")
    return descriptor


@dataclass(frozen=True)
class ResolvedStrategy:
    mode: str
    config: InsuranceUnderwritingConfig
    ranking_profile: str = "current_tie_break"
    account: str | None = None
    market: str | None = None
    template_id: str | None = field(default=None, compare=False)
    template_version: str = "0.2.1"
    descriptor: StrategyTemplate = field(init=False, repr=False)

    def __post_init__(self) -> None:
        _mode(self.mode)
        name = self.template_id or f"{'csp' if self.mode == 'put' else 'cc'}_baseline"
        object.__setattr__(self, "descriptor", _lookup_template(name, self.template_version, self.mode))
        if type(self.config) is not InsuranceUnderwritingConfig:
            raise TypeError("config must be an effective InsuranceUnderwritingConfig")
        if self.config.strategy != INSURANCE_UNDERWRITING_PROFILE:
            raise ValueError("only insurance_underwriting is supported")
        if self.ranking_profile not in ("current_tie_break", "concentration_first"):
            raise ValueError("unsupported ranking profile")
        if self.mode == "call" and self.ranking_profile != "current_tie_break":
            raise ValueError("CC does not support CSP ranking profiles")
        if self.account is not None and (
            not isinstance(self.account, str) or not self.account or self.account != self.account.strip().lower()
        ):
            raise ValueError("account must be a nonempty lowercase label")
        if self.market is not None and self.market not in ("us", "hk"):
            raise ValueError("market must be us or hk")
        for parameter in fields(self.config):
            name = parameter.name
            value = getattr(self.config, name)
            if name == "strategy":
                continue
            if value is None and name in (
                "min_strike",
                "max_strike",
                "min_dte",
                "max_dte",
                "max_abs_delta",
                "max_symbol_concentration_after",
                "max_total_short_put_concentration_after",
            ):
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be finite numeric policy")
            if value < 0 or (name in ("min_strike", "max_strike", "min_strike_cost_multiplier") and value == 0):
                raise ValueError(f"{name} is out of range")
            if name in ("min_dte", "max_dte") and not isinstance(value, int):
                raise ValueError(f"{name} must be an integer")
            if name == "min_net_delivery_step_pct" and not 0 < value < 1:
                raise ValueError("min_net_delivery_step_pct must be within (0, 1)")
            if name == "min_annualized_return" and value > 1:
                raise ValueError("min_annualized_return must be within [0, 1]")
            if name in ("max_symbol_concentration_after", "max_total_short_put_concentration_after") and not (0 < value <= 1):
                raise ValueError(f"{name} must be within (0, 1]")
        for low, high in ((self.config.min_dte, self.config.max_dte), (self.config.min_strike, self.config.max_strike)):
            if low is not None and high is not None and low > high:
                raise ValueError("policy minimum exceeds maximum")

    @property
    def identity(self) -> dict[str, Any]:
        identity = self._identity
        return {
            **identity,
            "strike_inputs": identity["strike_inputs"].copy(),
            "effective_parameters": identity["effective_parameters"].copy(),
            "scope": identity["scope"].copy(),
        }

    @cached_property
    def _identity(self) -> dict[str, Any]:
        window = DEFAULT_SELL_PUT_WINDOW if self.mode == "put" else DEFAULT_SELL_CALL_WINDOW
        baseline = InsuranceUnderwritingConfig(
            min_dte=window.min_dte, max_dte=window.max_dte, max_abs_delta=default_max_abs_delta(self.mode),
            min_strike=self.config.min_strike, max_strike=self.config.max_strike,
        )
        parameters = asdict(self.config)
        for optional_cap_key in ("max_symbol_concentration_after", "max_total_short_put_concentration_after"):
            if parameters.get(optional_cap_key) is None:
                parameters.pop(optional_cap_key, None)
        strike_inputs = {key: parameters.pop(key) for key in ("min_strike", "max_strike")}
        identity = {
            "identity_format": IDENTITY_FORMAT,
            "core_version": __version__,
            "template": self.descriptor.template_id,
            "template_version": self.descriptor.version,
            "policy_kind": (
                "baseline" if self.descriptor.template_id in ("csp_baseline", "cc_baseline")
                and self.config == baseline and self.ranking_profile == "current_tie_break"
                else "custom"
            ),
            "strike_inputs": strike_inputs,
            "effective_parameters": parameters,
            "ranking_profile": self.ranking_profile,
            "scope": {"account": self.account, "market": self.market, "mode": self.mode},
        }

        identity["effective_policy_hash"] = implementation_policy_hash(identity)
        return identity


def resolve_strategy(
    *, mode: str, config: InsuranceUnderwritingConfig,
    ranking_profile: str = "current_tie_break", account: str | None = None, market: str | None = None,
    template_id: str | None = None, template_version: str = "0.2.1",
) -> ResolvedStrategy:
    """Bind already-merged policy, never read or interpret legacy configuration."""
    return ResolvedStrategy(mode, config, ranking_profile, account, market, template_id, template_version)


def validate_strategy_identity(
    row: dict[str, Any], *, mode: str, account: str | None = None, market: str | None = None,
    resolved: ResolvedStrategy | None = None,
) -> ResolvedStrategy | None:
    """Restore a validated resolution at the evaluation/application boundary."""
    identity = _validated_strategy_identity(row, mode=mode, account=account, market=market)
    if identity is None:
        return None
    # Scope, runtime and policy hash were checked for this row. A matching
    # local resolution already has the exact configuration and template.
    if resolved is not None and all(identity.get(k) == v for k, v in resolved._identity.items()):
        _execution_template(resolved)
        return resolved
    return _restore_strategy(identity)


def _restore_strategy(identity: dict[str, Any]) -> ResolvedStrategy:
    try:
        scope = identity["scope"]
        strategy = resolve_strategy(
            mode=scope["mode"], account=scope["account"], market=scope["market"],
            config=InsuranceUnderwritingConfig(**identity["effective_parameters"], **identity["strike_inputs"]),
            ranking_profile=identity["ranking_profile"],
            template_id=identity["template"], template_version=identity["template_version"],
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("invalid strategy policy identity") from exc
    if identity.get("identity_format"):
        expected = strategy.identity
        # Older v2 baselines sealed 0.30 or 0.40. Accept those provenance labels
        # only when delta is the sole difference from today's baseline parameters.
        if (expected["policy_kind"] != "baseline" and identity["policy_kind"] == "baseline"
                and strategy.config.max_abs_delta in (0.30, DEFAULT_MAX_ABS_DELTA)):
            current_defaults = replace(strategy, config=replace(
                strategy.config, max_abs_delta=default_max_abs_delta(strategy.mode),
            ))
            if current_defaults.identity["policy_kind"] == "baseline":
                expected["policy_kind"] = "baseline"
        if {key: identity[key] for key in expected} != expected:
            raise ValueError("strategy identity does not match effective policy")
    else:
        legacy = strategy.identity
        legacy.pop("identity_format")
        legacy["effective_policy_hash"] = strategy_policy_hash(legacy["effective_parameters"], legacy["ranking_profile"])
        if {key: identity[key] for key in legacy} != legacy:
            raise ValueError("unsupported legacy strategy implementation")
    return strategy


def normalize_decision_time(value: datetime) -> datetime:
    """Validate one captured decision instant without reading a clock."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("decision time must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def decision_time_from_input(row: dict[str, Any]) -> datetime:
    """Read recorded scan evidence without substituting a wall or seal clock."""
    if "decision_now_utc" not in row:
        raise ValueError("missing decision_now_utc: a recorded timezone-aware decision time is required")
    value = row["decision_now_utc"]
    if not isinstance(value, str) or not value:
        raise ValueError("decision_now_utc must be a timezone-aware ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("decision_now_utc must be a timezone-aware ISO timestamp") from exc
    try:
        return normalize_decision_time(parsed)
    except ValueError as exc:
        raise ValueError("decision_now_utc must be timezone-aware") from exc


def calculate_metrics(
    row: dict[str, Any], *, mode: str, now_utc: datetime | None = None,
    avg_cost: float | None = None, exchange_rates: ExchangeRates | None = None,
    quote_integrity_mode: str = "v2",
) -> dict[str, Any]:
    """Calculate at an explicit instant or the recorded scan decision instant."""
    _mode(mode)
    recorded = decision_time_from_input(row) if "decision_now_utc" in row else None
    if now_utc is None:
        now_utc = recorded if recorded is not None else decision_time_from_input(row)
    now_utc = normalize_decision_time(now_utc)
    if recorded is not None and now_utc != recorded:
        raise ValueError("now_utc conflicts with recorded decision_now_utc")
    metrics = calculate_opening_candidate_metrics(
        row, mode=mode, avg_cost=avg_cost, now_utc=now_utc,
        quote_integrity_mode=quote_integrity_mode,  # type: ignore[arg-type]
    )
    if mode == "call" and (
        isinstance(avg_cost, bool) or not isinstance(avg_cost, (int, float))
        or not math.isfinite(avg_cost) or avg_cost <= 0
    ):
        raise CandidateCalculationError("avg_cost_invalid", "CC requires explicit positive finite avg_cost")
    metrics.update(enrich_short_vol_contract_cny_fields(
        {**row, **metrics}, exchange_rate_converter=CurrencyConverter(exchange_rates or ExchangeRates()),
    ))
    return metrics


@dataclass(frozen=True)
class PutCapacityInputs:
    cash_by_currency: tuple[tuple[str, float], ...]
    cash_secured_by_currency: tuple[tuple[str, float], ...] = ()
    fx_status: str | None = None
    unavailable_reason: str | None = None
    cross_currency_fx_haircut_pct: float = 0.0
    blocked_currencies: tuple[str, ...] = ()
    prepare_headroom: bool = field(default=False, kw_only=True)
    aggregate_cash_by_currency: tuple[tuple[str, float], ...] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class CallCapacityInputs:
    shares_total: int
    shares_can_sell: int | None
    shares_locked: int = 0


def calculate_capacity(
    row: dict[str, Any], *, mode: str, capacity_inputs: PutCapacityInputs | CallCapacityInputs,
    exchange_rate_converter: CurrencyConverter,
) -> dict[str, Any]:
    """Pure early capacity sub-entry; adapters retain evidence qualification."""
    _mode(mode)
    out: dict[str, Any] = {}
    if mode == "call":
        if not isinstance(capacity_inputs, CallCapacityInputs):
            raise TypeError("CC requires CallCapacityInputs")
        capacity = compute_sell_call_share_capacity(**asdict(capacity_inputs), multiplier=row.get("multiplier"))
        out.update({key: value for key, value in asdict(capacity).items() if key not in ("accepted", "reason")})
        out["share_capacity_reason"] = capacity.reason
    else:
        if not isinstance(capacity_inputs, PutCapacityInputs):
            raise TypeError("CSP requires PutCapacityInputs")
        req_dec = exact_put_contract_requirement(row["strike"], row.get("multiplier"))
        if req_dec is None:
            require_option_multiplier(row.get("multiplier"))
            required = float(row["strike"]) * require_option_multiplier(row.get("multiplier"))
        else:
            required = float(req_dec)
        native = normalize_scan_currency(row.get("currency"))
        headroom = compute_sell_put_effective_cash(
            cash_by_currency=dict(capacity_inputs.cash_by_currency),
            cash_secured_by_currency=dict(capacity_inputs.cash_secured_by_currency),
            aggregate_cash_by_currency=(
                dict(capacity_inputs.aggregate_cash_by_currency)
                if capacity_inputs.aggregate_cash_by_currency is not None
                else None
            ),
            native_currency=native,
            cash_required_native=None if capacity_inputs.prepare_headroom and required > 0 else (req_dec if req_dec is not None else required),
            fx_status=capacity_inputs.fx_status,
            cross_currency_fx_haircut_pct=capacity_inputs.cross_currency_fx_haircut_pct,
            blocked_currencies=capacity_inputs.blocked_currencies,
            convert_currency=lambda amount, source, target: exchange_rate_converter.convert(
                amount, from_ccy=source, to_ccy=target,
            ),
        )
        free, reason = headroom.cash_free, headroom.reason
        if capacity_inputs.prepare_headroom:
            free, reason = _headroom_for_requirement(headroom, req_dec if req_dec is not None else required)
            out["headroom"] = headroom
        available = headroom.available and free is not None and not capacity_inputs.unavailable_reason
        free = free if available else None
        basis_prefix = (
            "same_currency_isolated"
            if capacity_inputs.blocked_currencies
            else "same_currency_then_fx"
        )
        capacity = compute_sell_put_cash_capacity(
            cash_required_native=(req_dec if req_dec is not None else required),
            cash_free_effective_native=free,
            cash_native_currency=native,
            native_basis_prefix=basis_prefix,
        )
        out.update({
            "put_cash_required": required, "put_cash_free": free,
            "put_cash_capacity_available": bool(available),
            "put_cash_capacity_reason": capacity_inputs.unavailable_reason or reason,
            "cash_required_native": required, "cash_free_effective_native": free,
            "cash_native_currency": native, "cash_capacity_basis": capacity.basis,
            "max_new_contracts": exact_whole_contracts_affordable(free, req_dec if req_dec is not None else required) if free is not None and required > 0 else 0,
        })
    return out


def _headroom_for_requirement(
    headroom: SellPutEffectiveCash, required: Any,
) -> tuple[float | None, str]:
    # Compare with exact Decimal semantics so exact whole-contract boundaries (e.g. 2.20*100=220) match.
    if headroom.cash_free is not None and headroom.skipped_positive_currencies:
        from decimal import Decimal

        if Decimal(str(headroom.cash_free)) < Decimal(str(required)):
            return None, headroom.reason.replace("known_cash_only_cross_currency_", "cross_currency_cash_", 1)
    return headroom.cash_free, headroom.reason


def calculate_constraints(
    row: dict[str, Any], *, mode: str, risk_ctx: ShortVolPortfolioContext,
    exchange_rate_converter: CurrencyConverter, min_strike: float | None = None,
    min_strike_cost_multiplier: float = 1.02,
    capacity_inputs: PutCapacityInputs | CallCapacityInputs | None = None,
    strategy: ResolvedStrategy | None = None,
) -> dict[str, Any]:
    """Return a new enriched row; frozen evidence remains owned by the caller.

    Capacity facts have already passed account/snapshot qualification in the
    adapter. An unavailable collateral context must carry unavailable_reason.
    """
    _mode(mode)
    out = dict(row)
    if mode == "call":
        out.setdefault("covered_notional_cny", covered_notional_cny(out, exchange_rate_converter=exchange_rate_converter))
    if capacity_inputs is not None:
        out.update(calculate_capacity(out, mode=mode, capacity_inputs=capacity_inputs,
                                      exchange_rate_converter=exchange_rate_converter))
    out.update(enrich_short_vol_contract_cny_fields(out, exchange_rate_converter=exchange_rate_converter))
    out.update(portfolio_concentration_fields(out, mode=mode, risk_ctx=risk_ctx))
    if strategy is not None and strategy.mode != mode:
        raise ValueError("constraint strategy mode mismatch")
    cfg = strategy.config if strategy else InsuranceUnderwritingConfig(
        min_strike=min_strike, min_strike_cost_multiplier=min_strike_cost_multiplier,
        max_abs_delta=default_max_abs_delta(mode),
    )
    descriptor = _execution_template(strategy) if strategy else _lookup_template(
        f"{'csp' if mode == 'put' else 'cc'}_baseline", "0.2.1", mode,
    )
    annotated = {**out, **underwriting_fields(out, mode=mode, cfg=cfg)}
    fields = _constraint_fields(descriptor, annotated, mode=mode, cfg=cfg)
    out.update(fields)
    return out


def _constraint_fields(descriptor, row, *, mode, cfg, input_validated=False):
    operation = descriptor.constraints
    if operation is _no_constraints or operation is _baseline_call_constraints:
        if not input_validated:
            _validate_builtin_facts(row)
        fields = operation(row, mode=mode, cfg=cfg)
    else:
        fields = _invoke(operation, row, mode=mode, cfg=cfg)
    if not isinstance(fields, dict) or any(
        not isinstance(key, str) or (key != "effective_min_strike" and not key.startswith("policy_"))
        or not (value is None or isinstance(value, (str, bool, int, float)))
        or (isinstance(value, float) and not math.isfinite(value))
        for key, value in fields.items()
    ):
        raise ValueError("template constraints may only return scalar policy fields")
    return fields


def evaluate_candidate_decision(row: dict[str, Any], *, strategy: ResolvedStrategy) -> dict[str, Any]:
    """Evaluate one prepared row without ranking the accepted universe."""
    descriptor = _execution_template(strategy)
    transported = validate_strategy_identity(row, mode=strategy.mode, resolved=strategy)
    if transported is not None and transported != strategy:
        raise ValueError("candidate identity conflicts with evaluated strategy")
    for field, expected in (("account", strategy.account), ("market", strategy.market), ("option_type", strategy.mode)):
        actual = row.get(field)
        if expected is not None and actual is not None and str(actual).lower() != expected:
            raise ValueError(f"candidate {field} conflicts with resolved strategy")
    fields = underwriting_fields(row, mode=strategy.mode, cfg=strategy.config)
    fields = {**{key: value for key, value in row.items() if key.startswith("policy_")}, **fields}
    canonical = {**row, **fields}
    # Reproject policy scalars after shared annotations; never recompute capacity here.
    constraints = _constraint_fields(
        descriptor, canonical, mode=strategy.mode, cfg=strategy.config, input_validated=True,
    )
    if constraints.get("effective_min_strike") is not None:
        floor = _float(row.get("effective_min_strike"))
        if isinstance(row.get("effective_min_strike"), bool) or floor is None or not math.isfinite(floor):
            raise ValueError("candidate requires calculate_constraints before evaluation: invalid effective_min_strike")
    fields.update({key: value for key, value in constraints.items() if key.startswith("policy_")})
    canonical.update(fields)
    baseline = descriptor.evaluate is _baseline_evaluate
    if baseline:
        _validate_builtin_facts(canonical)
        policy = descriptor.evaluate(canonical, mode=strategy.mode, cfg=strategy.config)
    else:
        frozen_input = _stable(canonical)
        policy = _invoke(descriptor.evaluate, canonical, frozen_facts=frozen_input,
                         mode=strategy.mode, cfg=strategy.config)
        policy = validate_candidate_decision_payload(policy)
    if ((not baseline and _stable(policy.get("normalized_input")) != frozen_input)
            or policy["mode"] != strategy.mode
            or policy.get("symbol") != str(row.get("symbol") or "").strip().upper()
            or policy.get("contract_symbol") != _contract_id(row)
            or policy["accepted"] != (not policy["rejects"])):
        raise ValueError("template evaluator changed canonical input or decision scope")
    # The built-in underwriting policy already enforces shared qualification.
    qualification = [] if baseline else opening_qualification_rejects(
        canonical, mode=strategy.mode, min_net_premium_cny=strategy.config.min_net_income,
        max_abs_delta=strategy.config.max_abs_delta,
    )
    rejects = merge_opening_rejects(policy["rejects"], qualification)
    opening = build_candidate_decision(
        mode=strategy.mode, symbol=policy["symbol"], contract_symbol=policy["contract_symbol"],
        accepted=not rejects, rejects=rejects, normalized_input=canonical,
    )
    return build_underwriting_result(fields, opening)


def evaluate_candidates(rows: list[dict[str, Any]], *, strategy: ResolvedStrategy) -> dict[str, Any]:
    """Evaluate rows already prepared by calculate_constraints, without repeating capacity."""
    decisions = []
    accepted = []
    for row in rows:
        decision = evaluate_candidate_decision(row, strategy=strategy)
        decisions.append(decision)
        if decision["accepted"]:
            accepted.append({**row, **decision["fields"]})
    accepted = rank_candidates(accepted, mode=strategy.mode, strategy=strategy)
    # The engine puts each symbol's representative first, including experiments.
    seen = set()
    representatives = []
    for row in accepted:
        key = str(row.get("symbol") or "").strip().upper() or str(row.get("contract_symbol") or row.get("option_symbol") or "")
        if key not in seen:
            seen.add(key)
            representatives.append(row)
    return {"decisions": decisions, "accepted": accepted, "representatives": representatives, "identity": strategy.identity}


def _execution_template(strategy: ResolvedStrategy) -> StrategyTemplate:
    descriptor = _lookup_template(strategy.descriptor.template_id, strategy.descriptor.version, strategy.mode)
    if descriptor != strategy.descriptor:
        raise ValueError("resolved template implementation changed")
    return descriptor


def _validate_builtin_facts(row: dict[str, Any]) -> None:
    """Built-ins need input validation, but never compare a frozen copy."""
    for key, value in row.items():
        if type(key) is not str:
            _stable(row)  # Preserve ordering errors for mixed key types.
            return
        kind = type(value)
        if value is None or kind is str or kind is bool:
            continue
        if kind is float and not math.isinf(value):
            continue  # NaN is a missing value in _stable.
        if kind is int and value.bit_length() <= 64:
            continue
        if kind is dict:
            _validate_builtin_facts(value)
        else:
            _stable(value)


def _stable(value: Any, numbers: dict | None = None) -> Any:
    # Compare every field, including display/provenance fields excluded by fingerprints.
    kind = type(value)
    if value is None or kind is str or kind is bool:
        return value
    if kind is int or kind is float:
        if kind is float and math.isnan(value):
            return None
        if numbers is None:
            return canonicalize_decision_value(value)
        key = (kind, value)
        normalized = numbers.get(key)
        if normalized is None:
            normalized = canonicalize_decision_value(value)
            numbers[key] = normalized
        return normalized
    if isinstance(value, dict):
        if numbers is None:
            numbers = {}
        return tuple((key, _stable(item, numbers)) for key, item in sorted(value.items()))
    if isinstance(value, (list, tuple)):
        if numbers is None:
            numbers = {}
        return tuple(_stable(item, numbers) for item in value)
    if (isinstance(value, float) and math.isnan(value)) or kind.__name__ == "NAType":
        return None
    return canonicalize_decision_value(value)


def _copy_candidate_facts(facts, memo=None):
    # Candidate rows are wide and mostly immutable scalars. Preserve deepcopy's
    # alias handling for nested facts, including references back to the row.
    if type(facts) is not dict:
        return deepcopy(facts, memo)
    if memo is None:
        memo = {}
    elif id(facts) in memo:
        return memo[id(facts)]
    copied = {}
    memo[id(facts)] = copied
    for key, value in facts.items():
        if type(value) is dict:
            value = _copy_candidate_facts(value, memo)
        elif value is not None and type(value) not in (str, int, float, bool):
            value = deepcopy(value, memo)
        copied[key if type(key) is str else deepcopy(key, memo)] = value
    return copied


def _invoke(operation, facts, *, frozen_facts=None, **kwargs):
    supplied, arguments = _copy_candidate_facts(facts), deepcopy(kwargs)
    before = _stable(supplied) if frozen_facts is None else frozen_facts
    settings = deepcopy(arguments)
    result = operation(supplied, **arguments)
    if _stable(supplied) != before or arguments != settings:
        raise ValueError("template mutated frozen facts or configuration")
    return result


def _contract_id(row):
    return str(row.get("contract_symbol") or row.get("option_symbol") or "").strip()


def _strategy_conflicts_with_bound(
    strategy: ResolvedStrategy,
    bound: list[ResolvedStrategy],
    *,
    mode: str,
) -> bool:
    if strategy.mode != mode:
        return True
    expected = (strategy.descriptor, strategy.ranking_profile, strategy.account, strategy.market)
    for item in bound:
        actual = (item.descriptor, item.ranking_profile, item.account, item.market)
        if actual != expected:
            return True
    return False


def _resolve_ranking_strategy(
    rows: list[dict[str, Any]],
    *,
    mode: str,
    strategy: ResolvedStrategy | None,
) -> ResolvedStrategy | None:
    identities = [_validated_strategy_identity(row, mode=mode) for row in rows]
    ranking_profile_from_identities(identities)
    # Row-specific market/account checks ran above. Restore each distinct transported
    # policy once; JSON retains distinctions such as a boolean versus a number.
    seen: set[str] = set()
    bound: list[ResolvedStrategy] = []
    for identity in identities:
        if identity is None:
            continue
        encoded = json.dumps(identity, sort_keys=True, allow_nan=False)
        if encoded not in seen:
            bound.append(_restore_strategy(identity))
            seen.add(encoded)
    if strategy is None:
        return bound[0] if bound else None
    if _strategy_conflicts_with_bound(strategy, bound, mode=mode):
        raise ValueError("ranking strategy conflicts with candidate identity")
    return strategy


def _copy_ranking_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if type(rows) is list:
        supplied: list[dict[str, Any]] = []
        memo: dict[int, Any] = {id(rows): supplied}
        supplied.extend(_copy_candidate_facts(row, memo) for row in rows)
        return supplied
    return deepcopy(rows)


def _rank_builtin_candidates(
    rows: list[dict[str, Any]],
    *,
    descriptor: StrategyTemplate,
    mode: str,
    ranking_profile: str,
    only_top: bool,
    read_only: bool,
) -> list[dict[str, Any]]:
    for row in rows:
        _validate_builtin_facts(row)
    originals = dict.fromkeys(_contract_id(row) for row in rows)
    if len(originals) != len(rows) or "" in originals:
        raise ValueError("duplicate or missing ranking contract identity")
    if only_top or read_only:
        # Only the built-in can safely rank shared facts. Snapshot sealing
        # projects identifiers immediately, while summaries keep a detached winner.
        ranked = descriptor.rank(rows, mode=mode, ranking_profile=ranking_profile)
        return [_copy_candidate_facts(ranked[0])] if only_top else ranked
    supplied = _copy_ranking_rows(rows)
    return descriptor.rank(supplied, mode=mode, ranking_profile=ranking_profile)


def _ensure_ranking_inputs_unmutated(
    supplied: list[dict[str, Any]],
    originals: dict[str, Any],
) -> None:
    if len(supplied) != len(originals):
        raise ValueError("template mutated frozen facts or configuration")
    for row, expected in zip(supplied, originals.values()):
        if _stable(row) != expected:
            raise ValueError("template mutated frozen facts or configuration")


def _ensure_ranked_permutation(
    ranked: list[dict[str, Any]],
    *,
    supplied: list[dict[str, Any]],
    originals: dict[str, Any],
) -> None:
    # Most rankers reorder the verified rows. Only independently returned copies
    # require another comparison of every nested fact.
    verified = dict(zip(originals, supplied))
    returned = {_contract_id(row): row for row in ranked}
    if len(ranked) != len(originals) or returned.keys() != originals.keys():
        raise ValueError("template ranking changed candidate membership or facts")
    for key, row in returned.items():
        if row is not verified[key] and _stable(row) != originals[key]:
            raise ValueError("template ranking changed candidate membership or facts")


def _rank_custom_template_candidates(
    rows: list[dict[str, Any]],
    *,
    descriptor: StrategyTemplate,
    mode: str,
    ranking_profile: str,
    only_top: bool,
) -> list[dict[str, Any]]:
    originals = {_contract_id(row): _stable(row) for row in rows}
    if len(originals) != len(rows) or "" in originals:
        raise ValueError("duplicate or missing ranking contract identity")
    supplied = _copy_ranking_rows(rows)
    ranked = descriptor.rank(supplied, mode=mode, ranking_profile=ranking_profile)
    _ensure_ranking_inputs_unmutated(supplied, originals)
    if not isinstance(ranked, list):
        raise ValueError("template ranking must be a permutation")
    for row in ranked:
        if not isinstance(row, dict):
            raise ValueError("template ranking must be a permutation")
    _ensure_ranked_permutation(ranked, supplied=supplied, originals=originals)
    return ranked[:1] if only_top else ranked


def rank_candidates(rows: list[dict[str, Any]], *, mode: str,
                    strategy: ResolvedStrategy | None = None,
                    only_top: bool = False, read_only: bool = False) -> list[dict[str, Any]]:
    """Rank the complete group. Read-only consumers may receive original rows."""
    strategy = _resolve_ranking_strategy(rows, mode=mode, strategy=strategy)
    if strategy is None:
        ranked = rank_candidate_rows(rows, mode=mode)
        return ranked[:1] if only_top else ranked
    descriptor = _execution_template(strategy)
    if not rows:
        return []
    if descriptor.rank is _baseline_rank:
        return _rank_builtin_candidates(
            rows,
            descriptor=descriptor,
            mode=mode,
            ranking_profile=strategy.ranking_profile,
            only_top=only_top,
            read_only=read_only,
        )
    return _rank_custom_template_candidates(
        rows,
        descriptor=descriptor,
        mode=mode,
        ranking_profile=strategy.ranking_profile,
        only_top=only_top,
    )


def explain_rank(row: dict[str, Any], *, mode: str) -> dict[str, Any]:
    """Single-row diagnostics cannot prove that a complete group applied priority."""
    return _explain_rank(row, mode=mode)


def explain_ranked_candidates(
    rows: list[dict[str, Any]], *, mode: str, only_contract: str | None = None,
    read_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Internal batch path: callers supply the complete, pre-truncation accepted set."""
    ranking_profile_from_identities([_validated_strategy_identity(row, mode=mode) for row in rows])
    groups: dict[str, list[dict[str, Any]]] = {}
    contracts = [_contract_id(row) for row in rows]
    if len(set(contracts)) != len(rows) or "" in contracts:
        raise ValueError("duplicate or missing ranking contract identity")
    for row in rows:
        groups.setdefault(str(row.get("symbol") or _contract_id(row)), []).append(row)
    explanations = {}
    for group in groups.values():
        evaluation = evaluate_net_delivery_group(group, mode=mode)
        for row in group:
            contract = _contract_id(row)
            if only_contract is not None and contract != only_contract:
                continue
            # Do not deepcopy the complete group's candidate map once per explanation.
            row_evaluation = {**evaluation, "candidates": {contract: evaluation["candidates"][contract]}}
            explanations[contract] = _explain_rank(
                row, mode=mode, group_evaluation=row_evaluation, read_only=read_only,
            )
    return explanations


def _explain_rank(row: dict[str, Any], *, mode: str, group_evaluation=None,
                  read_only: bool = False) -> dict[str, Any]:
    strategy = validate_strategy_identity(row, mode=mode)
    if strategy is None:
        return explain_candidate_rank(row, mode=mode)
    operation = _execution_template(strategy).explain
    if operation is _baseline_explain:
        # The sealer only reads this explanation before its JSON round trip.
        _validate_builtin_facts(row)
        result = operation(row, mode=mode, cfg=strategy.config, group_evaluation=group_evaluation)
        if not read_only:
            result = deepcopy(result)
    else:
        result = _invoke(operation, row, mode=mode, cfg=strategy.config)
    if (not isinstance(result, dict) or not isinstance(result.get("primary_drivers"), list)
            or not all(isinstance(item, str) for item in result["primary_drivers"])
            or not isinstance(result.get("rank_reason"), str)):
        raise ValueError("invalid template rank explanation")
    for key in result.keys() & row.keys():
        if _stable(result[key]) != _stable(row[key]):
            raise ValueError("template explanation changed candidate facts")
    return result
