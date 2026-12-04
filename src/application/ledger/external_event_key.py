from __future__ import annotations

from contextlib import nullcontext
import copy
from typing import Any, Iterable, Mapping

from domain.domain.symbol_identity import resolve_symbol_identity
from domain.domain.trade_execution import (
    execution_application_conflicts,
    execution_economic_content,
    require_same_execution as require_same_execution,
    require_same_execution_content,
    execution_identity_from_input,
)


def broker_execution_identity(deal: Any) -> str:
    return execution_identity_from_input(getattr(deal, "execution_input", None))


def read_execution_event_candidates(repo: Any, execution_id: str) -> tuple[Any, Any]:
    from .repository_core import RepositoryCoreMixin

    candidate = getattr(repo, "primary_repo", repo)
    results = []
    sqlite_repo = isinstance(candidate, RepositoryCoreMixin)
    connection = candidate._optional_conn(None) if sqlite_repo else nullcontext(None)
    with connection as conn:
        for name in ("list_trade_events", "list_assigned_stock_events"):
            targeted = getattr(candidate, f"{name}_for_execution", None) if sqlite_repo else None
            if callable(targeted):
                results.append(targeted(execution_id, conn=conn))
            else:
                read = getattr(candidate, name, None)
                results.append(read() if callable(read) else None)
    return results[0], results[1]


def broker_deal_completion_payload(
    *,
    source_deal_id: str | None,
    expected_contracts: int,
    split_count: int,
    split_index: int,
    allocated_contracts: int,
) -> dict[str, Any]:
    return {
        "source_deal_id": source_deal_id or None,
        "expected_contracts": expected_contracts,
        "split_count": split_count,
        "split_index": split_index,
        "allocated_contracts": allocated_contracts,
    }


_ORDER_NAMESPACE_ALIAS_KEYS = ("external_order_namespace", "order_id_namespace")
_FUTU_ORDER_ID_ALIAS_KEYS = ("orderID", "futu_order_id")
_GENERIC_ORDER_ID_ALIAS_KEYS = ("order_id", "broker_order_id")
_EXTERNAL_ORDER_ID_ALIAS_KEYS = ("external_order_id",)


def stored_order_identities_by_namespace(
    event: Mapping[str, Any],
) -> tuple[dict[str, set[str]], bool]:
    """Collect every explicit order ID alias across row, raw_payload, and execution_input keyed by exact namespace."""
    if not isinstance(event, Mapping):
        return {}, False
    raw = event if event.get("stock_event_id") else event.get("raw_payload") or {}
    if not isinstance(raw, Mapping):
        raw = {}
    execution = (
        raw.get("execution_input")
        if isinstance(raw.get("execution_input"), Mapping)
        else event.get("execution_input")
    )
    exec_map = execution if isinstance(execution, Mapping) else {}

    containers: list[Mapping[str, Any]] = []
    for candidate in (event, raw, exec_map):
        if isinstance(candidate, Mapping) and candidate and not any(candidate is item for item in containers):
            containers.append(candidate)

    declared_namespaces: set[str] = set()
    has_conflict = False
    for container in containers:
        for ns_key in _ORDER_NAMESPACE_ALIAS_KEYS:
            val = container.get(ns_key)
            if val in (None, ""):
                continue
            if isinstance(val, bool) or not isinstance(val, str):
                has_conflict = True
                continue
            norm = val.strip()
            if norm:
                declared_namespaces.add(norm)
    if len(declared_namespaces) > 1:
        has_conflict = True
    declared_ns = next(iter(declared_namespaces), "") if len(declared_namespaces) == 1 else ""
    effective_ns = declared_ns or "futu.order"

    by_ns: dict[str, set[str]] = {}

    def _add(ns: str, raw_val: Any) -> None:
        nonlocal has_conflict
        if raw_val in (None, ""):
            return
        if isinstance(raw_val, bool) or not isinstance(raw_val, (str, int)):
            has_conflict = True
            return
        text = str(raw_val).strip()
        if text:
            by_ns.setdefault(ns, set()).add(text)

    for container in containers:
        for futu_key in _FUTU_ORDER_ID_ALIAS_KEYS:
            _add("futu.order", container.get(futu_key))
        for generic_key in _GENERIC_ORDER_ID_ALIAS_KEYS:
            _add(effective_ns, container.get(generic_key))
        for ext_key in _EXTERNAL_ORDER_ID_ALIAS_KEYS:
            _add(effective_ns, container.get(ext_key))

    if any(len(values) > 1 for values in by_ns.values()):
        has_conflict = True
    if declared_ns and any(ns != declared_ns and vals for ns, vals in by_ns.items()):
        has_conflict = True
    return by_ns, has_conflict


def canonicalize_execution_content_symbol(
    content: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Canonicalize economic.instrument.symbol via trusted aliases without altering other economic fields."""
    out = copy.deepcopy(dict(content))
    economic = out.get("economic")
    if not isinstance(economic, dict):
        return out
    instrument = economic.get("instrument")
    if not isinstance(instrument, dict):
        return out
    raw_sym = str(instrument.get("symbol") or "").strip()
    if not raw_sym:
        return out
    inst_market = str(instrument.get("market") or "").strip().upper()
    identity = resolve_symbol_identity(raw_sym, symbol_aliases=symbol_aliases or None)
    if identity is not None and identity.canonical:
        if not inst_market or identity.market == inst_market:
            instrument["symbol"] = identity.canonical
    return out


def require_same_execution_content_with_aliases(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> None:
    """Compare two execution contents, reconciling symbol spellings proven equivalent by trusted aliases."""
    canonical_before = canonicalize_execution_content_symbol(before, symbol_aliases=symbol_aliases)
    canonical_after = canonicalize_execution_content_symbol(after, symbol_aliases=symbol_aliases)
    require_same_execution_content(canonical_before, canonical_after)


def require_same_execution_with_aliases(
    stored: dict[str, Any],
    incoming: dict[str, Any],
    *,
    symbol_aliases: Mapping[str, Any] | None = None,
) -> None:
    """Compare stored and incoming executions, allowing trusted-alias equivalence for legacy rows."""
    if execution_identity_from_input(stored) != execution_identity_from_input(incoming):
        raise ValueError("trade_execution_identity_conflict")
    before = execution_economic_content(stored)
    after = execution_economic_content(incoming)
    require_same_execution_content_with_aliases(before, after, symbol_aliases=symbol_aliases)


def applied_execution_association_conflicts(
    repo: Any,
    execution_id: str,
    content: Mapping[str, Any],
    *,
    applied_events: Iterable[Mapping[str, Any]] | None = None,
) -> list[str]:
    """Compare source associations with the event allocation and durable order binding."""
    if not execution_id:
        return []
    if applied_events is None:
        rows: list[Mapping[str, Any]] = []
        for result in read_execution_event_candidates(repo, execution_id):
            if isinstance(result, Iterable):
                rows.extend(result)
    else:
        rows = list(applied_events)
    allow_legacy_identity = applied_events is not None
    conflicts = set(
        execution_application_conflicts(
            execution_id, content, rows, allow_legacy_identity=allow_legacy_identity,
        )
    )
    incoming = content.get("associations") or {}
    inc_oid = str(incoming.get("external_order_id") or "").strip()
    inc_ns = str(incoming.get("external_order_namespace") or "").strip()
    eff_ns = inc_ns or "futu.order"
    raw_incoming_order_by_ns = content.get("order_identities_by_namespace")
    incoming_order_by_ns: dict[str, set[str]] = {}
    if isinstance(raw_incoming_order_by_ns, Mapping):
        for ns, vals in raw_incoming_order_by_ns.items():
            ns_key = str(ns or "").strip()
            if not ns_key or not vals:
                continue
            normalized_vals = {str(v).strip() for v in vals if str(v or "").strip()}
            if normalized_vals:
                incoming_order_by_ns[ns_key] = normalized_vals
    for event in rows:
        if not isinstance(event, Mapping):
            continue
        raw = event if event.get("stock_event_id") else event.get("raw_payload") or {}
        if not isinstance(raw, Mapping):
            continue
        stored_id = execution_identity_from_input(raw.get("execution_input") or {})
        if stored_id != execution_id and not (allow_legacy_identity and not stored_id):
            continue
        by_ns, has_internal_conflict = stored_order_identities_by_namespace(event)
        if has_internal_conflict:
            conflicts.add("external_order_id")
        if inc_oid or inc_ns:
            stored_in_ns = by_ns.get(eff_ns, set())
            if inc_oid and any(val != inc_oid for val in stored_in_ns):
                conflicts.add("external_order_id")
            if inc_ns and any(ns != inc_ns and vals for ns, vals in by_ns.items()):
                conflicts.add("external_order_namespace")
        if incoming_order_by_ns:
            stored_non_empty = {ns: vals for ns, vals in by_ns.items() if vals}
            if stored_non_empty:
                if set(incoming_order_by_ns.keys()) != set(stored_non_empty.keys()):
                    conflicts.add("external_order_namespace")
                for ns, inc_vals in incoming_order_by_ns.items():
                    stored_vals = stored_non_empty.get(ns, set())
                    if stored_vals and stored_vals != inc_vals:
                        conflicts.add("external_order_id")
    return sorted(conflicts)


def ensure_execution_writer_guard(conn: Any) -> None:
    """Activated execution state is writable only by a writer that understands it."""
    for table in ("trade_events", "assigned_stock_events", "position_lots"):
        for action in ("INSERT", "UPDATE", "DELETE"):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_execution_writer_v1_{action.lower()}
                BEFORE {action} ON {table}
                BEGIN
                  SELECT CASE WHEN om_execution_writer_v1() != 1
                    THEN RAISE(ABORT, 'trade execution writer v1 required') END;
                END
            """)


def broker_external_event_key(deal: Any) -> str:
    execution = getattr(deal, "execution_input", None) or {}
    execution_id = execution_identity_from_input(execution)
    ref = execution.get("broker_account_ref") or {}
    legacy_futu = (
        ref.get("broker_id") == "futu"
        and ref.get("environment") == "REAL"
        and execution.get("external_id_namespace") == "futu.deal"
    )
    if execution_id and not legacy_futu:
        raw = getattr(deal, "raw_payload", None) or {}
        target = str(raw.get("target_lot_id") or raw.get("record_id") or "").strip()
        if target and getattr(deal, "position_effect", None) == "close":
            return f"{execution_id}:close:{target}"
        return execution_id
    deal_id = str(getattr(deal, "deal_id", "") or "").strip()
    account = str(getattr(deal, "internal_account", "") or "").strip().lower()
    futu_account_id = str(getattr(deal, "futu_account_id", "") or "").strip()
    if deal_id and account and futu_account_id:
        return f"futu:{account}:{futu_account_id}:{deal_id}"
    return ""


def futu_compatibility_source_key(
    *,
    account: Any,
    futu_account_id: Any,
    source_deal_id: Any,
    execution_input: Any = None,
) -> str:
    """Keep Futu lifecycle reference grammar while isolating new ID namespaces."""
    account = str(account or "").strip().lower()
    physical = str(futu_account_id or "").strip()
    source_id = str(source_deal_id or "").strip()
    execution = execution_input if isinstance(execution_input, dict) else {}
    execution_id = execution_identity_from_input(execution)
    ref = execution.get("broker_account_ref") or {}
    if execution_id and not (
        ref.get("broker_id") == "futu"
        and ref.get("environment") == "REAL"
        and execution.get("external_id_namespace") == "futu.deal"
    ):
        source_id = execution_id
    if account and physical and source_id:
        return f"futu:{account}:{physical}:{source_id}"
    return ""
