from __future__ import annotations

from dataclasses import dataclass, field
from decimal import getcontext
from typing import Any, Literal

from domain.domain.portfolio_assignment_scenario import (
    _AssignmentBaseline,
    _SymbolAssignmentProjection,
    _prepare_assignment_baseline,
    _prepare_symbol_assignment,
    _project_assignment_assets,
    _scan_symbol_identity,
    select_assignment_positions,
)


ShortVolMode = Literal["put", "call"]
CANDIDATE_POSITION_SIZING_BASIS = "directional_non_option_net_assets_before_assignment_fees.v3"


@dataclass(frozen=True)
class ShortVolPortfolioContext:
    nav_cny: float | None
    stock_value_cny_by_symbol: dict[str, float]
    short_put_assignment_cny_by_symbol: dict[str, float]
    short_put_assignment_total_cny: float | None
    unavailable_reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    account: str | None = None
    portfolio_evidence: dict[str, Any] | None = None
    assignment_positions: tuple[dict[str, Any], ...] | None = None
    _prepared: _PreparedPortfolioAssignments | None = field(default=None, init=False, repr=False, compare=False)


def _decimal_settings() -> tuple:
    context = getcontext()
    return context.prec, context.rounding, context.Emin, context.Emax, context.clamp, tuple(context.traps.items())


class _PreparedPortfolioAssignments:
    """Memoize projections for the lifetime of a single candidate scan."""

    def __init__(self, baseline: _AssignmentBaseline) -> None:
        self.baseline = baseline
        self.settings = _decimal_settings()
        self.current = _project_assignment_assets(baseline, ())
        self.by_symbol: dict[tuple[ShortVolMode, str | None], _SymbolAssignmentProjection] = {}

    def existing(
        self, risk_ctx: ShortVolPortfolioContext, mode: ShortVolMode, symbol: str | None,
    ) -> _SymbolAssignmentProjection:
        key = (mode, symbol)
        if key not in self.by_symbol:
            positions = select_assignment_positions(
                risk_ctx.assignment_positions or (), accounts=[risk_ctx.account] if risk_ctx.account else [],
                scenario=f"short_{mode}", symbol=symbol,
            )
            self.by_symbol[key] = _prepare_symbol_assignment(self.baseline, symbol, positions)
        return self.by_symbol[key]


def portfolio_concentration_fields(
    row: dict[str, Any],
    *,
    mode: ShortVolMode,
    risk_ctx: ShortVolPortfolioContext,
) -> dict[str, Any]:
    """Project candidate concentration facts without imposing an opening gate."""

    identity = _scan_symbol_identity(str(row.get("symbol") or "").strip())
    symbol = identity.canonical if identity else None
    account = risk_ctx.account
    evidence = risk_ctx.portfolio_evidence or {}
    accounts = [account] if account else []
    prepared = risk_ctx._prepared
    if prepared is None or prepared.settings != _decimal_settings():
        prepared = _PreparedPortfolioAssignments(
            _prepare_assignment_baseline(accounts=accounts, portfolio_evidence=evidence),
        )
    baseline = prepared.current
    existing = prepared.existing(risk_ctx, mode, symbol)
    currency = row.get("currency") or row.get("option_ccy")
    if not currency and symbol:
        canonical_identity = _scan_symbol_identity(symbol)
        currency = canonical_identity.currency if canonical_identity else None
    candidate = {
        "account": account,
        "broker": row.get("broker") or "富途",
        "symbol": symbol,
        "option_type": mode,
        "side": "short",
        "status": "open",
        "contracts_open": 1,
        "multiplier": row.get("multiplier"),
        "strike": row.get("strike"),
        "currency": currency,
    }
    existing_nav, existing_rate, _ = existing.facts
    after_nav, after_rate, reasons = existing.with_candidate(candidate, row.get("net_income_cny"))
    options_known = risk_ctx.assignment_positions is not None

    current = (
        _float(baseline["weight_of_net_assets_by_symbol"].get(symbol, "0"))
        if symbol and account and not baseline["unavailable_reasons"]
        else None
    )
    existing_weight = _float(existing_rate) if options_known and symbol and account else None
    after_weight = _float(after_rate) if options_known and symbol and account else None
    if not options_known:
        reasons.append("assignment_positions_unavailable")
    assignment = _first_float(row, "assignment_notional_cny", "cash_required_cny")
    covered = _first_float(row, "covered_notional_cny", "underlying_notional_cny")
    nav = _float(baseline.get("net_assets_cny"))
    fields = {
        **({"position_sizing_quote_recovery": evidence["quote_recovery"]} if evidence.get("quote_recovery") else {}),
        "position_sizing_basis": CANDIDATE_POSITION_SIZING_BASIS,
        "symbol_concentration_current": current,
        "symbol_concentration_after_existing_assignments": existing_weight,
        "symbol_concentration_after": after_weight,
        "portfolio_nav_cny": nav,
        "portfolio_nav_after_existing_assignments_cny": _float(existing_nav)
        if options_known
        else None,
        "portfolio_nav_after_candidate_assignment_cny": _float(after_nav) if options_known else None,
        "assignment_notional_cny": assignment,
        "covered_notional_cny": covered,
        "existing_stock_value_cny_symbol": _float(baseline.get("stock_value_cny_by_symbol", {}).get(symbol, "0"))
        if current is not None
        else None,
        "existing_short_put_assignment_cny_symbol": risk_ctx.short_put_assignment_cny_by_symbol.get(symbol),
        "existing_short_put_assignment_cny_total": risk_ctx.short_put_assignment_total_cny,
        "single_trade_concentration": assignment / nav
        if assignment is not None and nav is not None and nav > 0
        else None,
        "total_short_put_concentration_after": (
            (
                (
                    risk_ctx.short_put_assignment_total_cny + (assignment or 0)
                    if mode == "put"
                    else risk_ctx.short_put_assignment_total_cny
                )
                / nav
            )
            if risk_ctx.short_put_assignment_total_cny is not None and nav is not None and nav > 0
            else None
        ),
        "concentration_score": None,
        "concentration_evaluable": after_weight is not None,
        "concentration_unavailable_reason": ";".join(reasons) or None,
        "portfolio_risk_warnings": ";".join(risk_ctx.warnings) or None,
    }
    if mode == "put":
        loss = _float(row.get("max_loss_per_contract_cny"))
        fields["max_loss_nav_pct_per_contract"] = (
            loss / nav
            if loss is not None and 0 < loss < float("inf") and nav is not None and 0 < nav < float("inf")
            else None
        )
    return fields


def _first_float(row: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = _float(row.get(key))
        if value is not None:
            return value
    return None


def _float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    try:
        if parsed != parsed:
            return None
    except Exception:
        pass
    return parsed


def _round_optional(value: Any) -> float | None:
    parsed = _float(value)
    if parsed is None:
        return None
    return round(float(parsed), 6)
