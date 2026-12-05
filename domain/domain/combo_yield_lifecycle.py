from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from domain.domain.strategy_vocab import STRATEGY_COMBO_YIELD, canonical_strategy_id
from domain.domain.symbol_identity import canonical_symbol


@dataclass(slots=True)
class _OptionLotsSummary:
    put_opened: int = 0
    put_open: int = 0
    put_closed: int = 0
    call_opened: int = 0
    call_open: int = 0
    call_closed: int = 0
    put_expirations: set[str] = field(default_factory=set)
    call_expirations: set[str] = field(default_factory=set)
    labels: set[str] = field(default_factory=set)
    lot_ids: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _AssignmentSummary:
    contracts: int = 0
    event_ids: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _AssignedStockSummary:
    shares_opened: int = 0
    shares_remaining: int = 0
    shares_sold: int = 0
    lot_ids: list[str] = field(default_factory=list)
    accounts: set[str] = field(default_factory=set)
    symbols: set[str] = field(default_factory=set)
    issues: list[str] = field(default_factory=list)


def _quantity(value: Any) -> int | None:
    if value in (None, ""):
        return 0
    try:
        numeric = float(value)
        parsed = int(numeric)
    except (TypeError, ValueError, OverflowError):
        return None
    if numeric != parsed or parsed < 0:
        return None
    return parsed


def _text(value: Any) -> str:
    return str(value or "").strip()


def _canonical_or_upper_symbol(value: Any) -> str:
    return canonical_symbol(value) or _text(value).upper()


def _expiry_structure(row: dict[str, Any]) -> str:
    snapshot = row.get("strategy_snapshot")
    snapshot_fields = snapshot if isinstance(snapshot, dict) else {}
    value = snapshot_fields.get("expiry_structure") or row.get("expiry_structure")
    if value:
        return _text(value).lower()
    structure_mode = _text(snapshot_fields.get("structure_mode") or row.get("structure_mode")).lower()
    if structure_mode and structure_mode != "same_expiry_pair":
        return "unknown"
    return "same_expiry"


def _group_combo_option_rows(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for index, source in enumerate(rows):
        row = dict(source or {})
        strategy = canonical_strategy_id(_text(row.get("strategy")))
        group_id = _text(row.get("strategy_group_id"))
        if strategy != STRATEGY_COMBO_YIELD and not group_id.startswith("combo_yield:"):
            continue
        key = group_id or f"__missing__:{_text(row.get('record_id')) or index}"
        grouped[key].append(row)
    return grouped


def _resolve_group_symbols(lots: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    issues: list[str] = []
    symbols = {_canonical_or_upper_symbol(row.get("symbol")) for row in lots}
    symbols.discard("")
    if not symbols:
        issues.append("symbol_missing")
    elif len(symbols) > 1:
        issues.append("multiple_symbols")
    return symbols, issues


def _resolve_group_account_identity(
    group_id: str,
    lots: list[dict[str, Any]],
) -> tuple[set[str], list[str]]:
    issues: list[str] = []
    if not group_id:
        issues.append("missing_group_identity")
    accounts = {_text(row.get("account")).lower() for row in lots if _text(row.get("account"))}
    if not accounts:
        issues.append("account_missing")
    elif len(accounts) > 1:
        issues.append("multiple_accounts")
    elif group_id.startswith("combo_yield:") and not group_id.startswith(
        f"combo_yield:{next(iter(accounts))}:",
    ):
        issues.append("group_account_mismatch")
    return accounts, issues


def _resolve_group_expiry_structure(lots: list[dict[str, Any]]) -> tuple[str, list[str]]:
    issues: list[str] = []
    structures = {_expiry_structure(row) for row in lots}
    if len(structures) > 1:
        issues.append("mixed_expiry_structure")
    expiry_structure = next(iter(structures), "same_expiry")
    if expiry_structure not in {"same_expiry"}:
        issues.append("unsupported_expiry_structure")
    return expiry_structure, issues


def _parse_option_lot_quantities(row: dict[str, Any]) -> tuple[int, int, int, list[str]]:
    issues: list[str] = []
    opened = _quantity(row.get("contracts"))
    open_count = _quantity(row.get("contracts_open"))
    closed = _quantity(row.get("contracts_closed"))
    if opened is None or open_count is None or closed is None:
        issues.append("invalid_contract_quantity")
    opened_value = opened or 0
    open_value = open_count or 0
    closed_value = closed or 0
    opened_count = max(opened_value, open_value + closed_value)
    closed_count = max(closed_value, opened_count - open_value)
    return opened_count, open_value, closed_count, issues


def _collect_lot_lifecycle_issues(row: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    lifecycle_state = _text(row.get("lifecycle_state")).lower()
    resolved_by_lot = row.get("resolved_contracts_by_lot")
    resolved_contracts = 0
    if isinstance(resolved_by_lot, dict):
        for raw_quantity in resolved_by_lot.values():
            quantity = _quantity(raw_quantity)
            if quantity is None:
                issues.append("invalid_lifecycle_resolved_quantity")
            else:
                resolved_contracts += quantity
    if resolved_contracts > 0:
        issues.append("lifecycle_terminal_allocation")
    if lifecycle_state and lifecycle_state != "open":
        issues.append(f"lifecycle_not_open:{lifecycle_state}")
    return issues


def _record_short_put_lot(
    summary: _OptionLotsSummary,
    *,
    opened_count: int,
    open_count: int,
    closed_count: int,
    expiration: str,
    leg_role: str,
) -> None:
    summary.put_opened += opened_count
    summary.put_open += open_count
    summary.put_closed += closed_count
    if expiration:
        summary.put_expirations.add(expiration)
    if open_count:
        summary.labels.add("put_open")
    if closed_count:
        summary.labels.add("put_closed")
    if leg_role not in {"", "sell_put", "funding_put"}:
        summary.issues.append("put_leg_role_invalid")


def _record_long_call_lot(
    summary: _OptionLotsSummary,
    *,
    opened_count: int,
    open_count: int,
    closed_count: int,
    expiration: str,
    leg_role: str,
) -> None:
    summary.call_opened += opened_count
    summary.call_open += open_count
    summary.call_closed += closed_count
    if expiration:
        summary.call_expirations.add(expiration)
    if open_count:
        summary.labels.add("call_open")
    if closed_count:
        summary.labels.add("call_closed")
    if leg_role not in {"", "enhancement_call", "participation_call"}:
        summary.issues.append("call_leg_role_invalid")


def _aggregate_option_lots(lots: list[dict[str, Any]]) -> _OptionLotsSummary:
    summary = _OptionLotsSummary()
    for row in lots:
        lot_id = _text(row.get("record_id"))
        if lot_id:
            summary.lot_ids.append(lot_id)
        opened_count, open_count, closed_count, quantity_issues = _parse_option_lot_quantities(row)
        summary.issues.extend(quantity_issues)
        summary.issues.extend(_collect_lot_lifecycle_issues(row))
        option_type = _text(row.get("option_type")).lower()
        side = _text(row.get("side")).lower()
        leg_role = _text(row.get("leg_role")).lower()
        expiration = _text(row.get("expiration_ymd"))
        if option_type == "put" and side == "short":
            _record_short_put_lot(
                summary,
                opened_count=opened_count,
                open_count=open_count,
                closed_count=closed_count,
                expiration=expiration,
                leg_role=leg_role,
            )
        elif option_type == "call" and side == "long":
            _record_long_call_lot(
                summary,
                opened_count=opened_count,
                open_count=open_count,
                closed_count=closed_count,
                expiration=expiration,
                leg_role=leg_role,
            )
        else:
            summary.issues.append("unsupported_option_leg")
    return summary


def _resolve_leg_expirations(summary: _OptionLotsSummary) -> tuple[str | None, str | None, list[str]]:
    issues: list[str] = []
    if len(summary.put_expirations) > 1:
        issues.append("multiple_put_expirations")
    if len(summary.call_expirations) > 1:
        issues.append("multiple_call_expirations")
    put_expiration = next(iter(summary.put_expirations), None)
    call_expiration = next(iter(summary.call_expirations), None)
    if summary.put_opened > 0 and not put_expiration:
        issues.append("put_expiration_missing")
    if summary.call_opened > 0 and not call_expiration:
        issues.append("call_expiration_missing")
    return put_expiration, call_expiration, issues


def _validate_option_group_pairing(
    summary: _OptionLotsSummary,
    *,
    expiry_structure: str,
    put_expiration: str | None,
    call_expiration: str | None,
) -> list[str]:
    issues: list[str] = []
    if (
        put_expiration
        and call_expiration
        and expiry_structure == "same_expiry"
        and call_expiration != put_expiration
    ):
        issues.append("same_expiry_mismatch")
    if summary.put_open > 0 and summary.call_open > 0 and summary.put_open != summary.call_open:
        issues.append("open_quantity_mismatch")
    return issues


def _classify_option_group_inventory(
    *,
    put_open: int,
    call_open: int,
    unique_issues: list[str],
) -> str:
    if unique_issues:
        return "review_required"
    if put_open > 0 and call_open == put_open:
        return "active_combo"
    if put_open > 0 and call_open == 0:
        return "missing_call"
    if put_open == 0 and call_open > 0:
        return "residual_call"
    return "closed"


def _build_single_option_group_inventory(key: str, lots: list[dict[str, Any]]) -> dict[str, Any]:
    group_id = "" if key.startswith("__missing__:") else key
    symbols, symbol_issues = _resolve_group_symbols(lots)
    accounts, account_issues = _resolve_group_account_identity(group_id, lots)
    expiry_structure, structure_issues = _resolve_group_expiry_structure(lots)
    summary = _aggregate_option_lots(lots)
    put_expiration, call_expiration, expiration_issues = _resolve_leg_expirations(summary)
    pairing_issues = _validate_option_group_pairing(
        summary,
        expiry_structure=expiry_structure,
        put_expiration=put_expiration,
        call_expiration=call_expiration,
    )
    unique_issues = sorted(
        set(
            account_issues
            + symbol_issues
            + structure_issues
            + summary.issues
            + expiration_issues
            + pairing_issues
        )
    )
    classification = _classify_option_group_inventory(
        put_open=summary.put_open,
        call_open=summary.call_open,
        unique_issues=unique_issues,
    )
    return {
        "strategy_group_id": group_id or None,
        "strategy": STRATEGY_COMBO_YIELD,
        "symbol": next(iter(symbols), None),
        "account": next(iter(accounts), None),
        "expiry_structure": expiry_structure,
        "put_expiration": put_expiration,
        "call_expiration": call_expiration,
        "put_contracts_opened": summary.put_opened,
        "put_contracts_open": summary.put_open,
        "put_contracts_closed": summary.put_closed,
        "call_contracts_opened": summary.call_opened,
        "call_contracts_open": summary.call_open,
        "call_contracts_closed": summary.call_closed,
        "inventory_labels": sorted(summary.labels),
        "inventory_issues": unique_issues,
        "summary_classification": classification,
        "evidence_scope": "option_lots",
        "record_ids": sorted(set(summary.lot_ids)),
    }


def build_option_group_inventory(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped = _group_combo_option_rows(rows)
    return [_build_single_option_group_inventory(key, grouped[key]) for key in sorted(grouped)]


def _lifecycle_bucket(grouped: dict[str, dict[str, Any]], group_id: str) -> dict[str, Any]:
    return grouped.setdefault(
        group_id,
        {
            "strategy_group_id": group_id,
            "option_group": None,
            "stock_lots": [],
            "assignment_events": [],
        },
    )


def _group_full_lifecycle_sources(
    option_groups: list[dict[str, Any]],
    *,
    assigned_stock_lots: list[dict[str, Any]] | None,
    assignment_events: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in option_groups or ():
        group_id = _text(row.get("strategy_group_id"))
        if group_id:
            _lifecycle_bucket(grouped, group_id)["option_group"] = dict(row)
    for field_name, rows in (
        ("stock_lots", assigned_stock_lots),
        ("assignment_events", assignment_events),
    ):
        for row in rows or ():
            group_id = _text(row.get("strategy_group_id"))
            if group_id:
                _lifecycle_bucket(grouped, group_id)[field_name].append(dict(row))
    return grouped


def _extract_option_group_inputs(option: dict[str, Any]) -> tuple[int, int, list[str]]:
    option_issues = [str(item) for item in (option.get("inventory_issues") or ()) if str(item)]
    put_open = _quantity(option.get("put_contracts_open")) or 0
    call_open = _quantity(option.get("call_contracts_open")) or 0
    return put_open, call_open, option_issues


def _summarize_assignment_events(assignments: list[dict[str, Any]]) -> _AssignmentSummary:
    summary = _AssignmentSummary()
    for event in assignments:
        quantity = _quantity(event.get("contracts"))
        if quantity is None:
            summary.issues.append("invalid_assignment_contract_quantity")
        else:
            summary.contracts += quantity
        event_id = _text(event.get("event_id"))
        if event_id:
            summary.event_ids.append(event_id)
        if event.get("stock_settlement_valid") is False:
            summary.issues.append("missing_assignment_settlement")
    return summary


def _summarize_assigned_stock_lots(stock_lots: list[dict[str, Any]]) -> _AssignedStockSummary:
    summary = _AssignedStockSummary()
    for lot in stock_lots:
        opened = _quantity(lot.get("shares_opened"))
        remaining = _quantity(lot.get("shares_remaining"))
        sold = _quantity(lot.get("shares_sold"))
        if opened is None or remaining is None or sold is None:
            summary.issues.append("invalid_assigned_stock_quantity")
            continue
        summary.shares_opened += opened
        summary.shares_remaining += remaining
        summary.shares_sold += sold
        lot_id = _text(lot.get("stock_lot_id"))
        if lot_id:
            summary.lot_ids.append(lot_id)
        account = _text(lot.get("account")).lower()
        symbol = _canonical_or_upper_symbol(lot.get("symbol"))
        if account:
            summary.accounts.add(account)
        if symbol:
            summary.symbols.add(symbol)
    return summary


def _collect_cross_source_identity_issues(
    option: dict[str, Any],
    stock: _AssignedStockSummary,
) -> list[str]:
    issues: list[str] = []
    option_account = _text(option.get("account")).lower()
    option_symbol = _canonical_or_upper_symbol(option.get("symbol"))
    if len(stock.accounts) > 1:
        issues.append("multiple_assigned_stock_accounts")
    if len(stock.symbols) > 1:
        issues.append("multiple_assigned_stock_symbols")
    if option_account and stock.accounts and stock.accounts != {option_account}:
        issues.append("assigned_stock_account_mismatch")
    if option_symbol and stock.symbols and stock.symbols != {option_symbol}:
        issues.append("assigned_stock_symbol_mismatch")
    return issues


def _reconcile_full_lifecycle_issues(
    raw_issues: list[str],
    *,
    has_assignments: bool,
    has_stock_lots: bool,
    put_open: int,
    call_open: int,
    residual_call_contracts: int,
    assignment_contracts: int,
    shares_remaining: int,
) -> list[str]:
    unique = set(raw_issues)
    if has_assignments and not has_stock_lots and "missing_assignment_settlement" not in unique:
        unique.add("missing_assigned_stock_lot")
    if put_open + assignment_contracts == call_open:
        unique.discard("open_quantity_mismatch")
    if shares_remaining > 0 and put_open > 0 and residual_call_contracts == 0:
        unique.add("mixed_active_combo_and_assigned_stock")
    return sorted(unique)


def _classify_full_group_lifecycle(
    *,
    unique_issues: list[str],
    shares_remaining: int,
    put_open: int,
    call_open: int,
    residual_call_contracts: int,
) -> tuple[str, list[str]]:
    if unique_issues:
        return "review_required", unique_issues
    if shares_remaining > 0:
        if residual_call_contracts > 0:
            return "assigned_stock_with_residual_call", unique_issues
        if (put_open, call_open) == (0, 0):
            return "assigned_stock_only", unique_issues
    elif (shares_remaining, put_open) == (0, 0):
        if call_open > 0:
            return "residual_call", unique_issues
        if call_open == 0:
            return "closed", unique_issues
    return "review_required", sorted({*unique_issues, "full_lifecycle_not_terminal"})


def _build_single_full_group_lifecycle(group_id: str, source: dict[str, Any]) -> dict[str, Any]:
    option = dict(source["option_group"] or {})
    stock_lots = list(source["stock_lots"])
    assignments = list(source["assignment_events"])
    put_open, call_open, option_issues = _extract_option_group_inputs(option)
    assignment_summary = _summarize_assignment_events(assignments)
    stock_summary = _summarize_assigned_stock_lots(stock_lots)
    identity_issues = _collect_cross_source_identity_issues(option, stock_summary)

    residual_call_contracts = max(0, call_open - put_open)
    unique_issues = _reconcile_full_lifecycle_issues(
        option_issues + assignment_summary.issues + stock_summary.issues + identity_issues,
        has_assignments=bool(assignments),
        has_stock_lots=bool(stock_lots),
        put_open=put_open,
        call_open=call_open,
        residual_call_contracts=residual_call_contracts,
        assignment_contracts=assignment_summary.contracts,
        shares_remaining=stock_summary.shares_remaining,
    )
    classification, unique_issues = _classify_full_group_lifecycle(
        unique_issues=unique_issues,
        shares_remaining=stock_summary.shares_remaining,
        put_open=put_open,
        call_open=call_open,
        residual_call_contracts=residual_call_contracts,
    )
    return {
        "strategy_group_id": group_id,
        "strategy": STRATEGY_COMBO_YIELD,
        "account": option.get("account") or next(iter(stock_summary.accounts), None),
        "symbol": option.get("symbol") or next(iter(stock_summary.symbols), None),
        "expiry_structure": option.get("expiry_structure"),
        "put_expiration": option.get("put_expiration"),
        "call_expiration": option.get("call_expiration"),
        "put_contracts_open": put_open,
        "call_contracts_open": call_open,
        "residual_call_contracts": residual_call_contracts,
        "assigned_contracts": assignment_summary.contracts,
        "assigned_shares_opened": stock_summary.shares_opened,
        "assigned_shares_remaining": stock_summary.shares_remaining,
        "assigned_shares_sold": stock_summary.shares_sold,
        "option_inventory_classification": option.get("summary_classification"),
        "summary_classification": classification,
        "lifecycle_issues": unique_issues,
        "evidence_scope": "trade_events_and_assigned_stock_lots",
        "option_record_ids": list(option.get("record_ids") or ()),
        "assignment_event_ids": sorted(set(assignment_summary.event_ids)),
        "assigned_stock_lot_ids": sorted(set(stock_summary.lot_ids)),
    }


def build_full_group_lifecycle(
    option_groups: list[dict[str, Any]],
    *,
    assigned_stock_lots: list[dict[str, Any]] | None = None,
    assignment_events: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    grouped = _group_full_lifecycle_sources(
        option_groups,
        assigned_stock_lots=assigned_stock_lots,
        assignment_events=assignment_events,
    )
    return [_build_single_full_group_lifecycle(group_id, grouped[group_id]) for group_id in sorted(grouped)]


__all__ = ["build_full_group_lifecycle", "build_option_group_inventory"]
