from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any, Iterable, Mapping

from domain.domain.trade_execution import (
    execution_application_conflicts,
    require_same_execution as require_same_execution,
    execution_identity_from_input,
)


def broker_execution_identity(deal: Any) -> str:
    return execution_identity_from_input(getattr(deal, "execution_input", None))


def read_execution_event_candidates(repo: Any, execution_id: str) -> tuple[Any, Any]:
    from .repository_core import RepositoryCoreMixin

    candidate = repo
    results = []
    sqlite_repo = isinstance(candidate, RepositoryCoreMixin)
    if sqlite_repo and getattr(candidate, "db_path", None) is not None and Path(candidate.db_path).is_file():
        connection = candidate._readonly_conn()
    elif sqlite_repo:
        connection = candidate._optional_conn(None)
    else:
        connection = nullcontext(None)
    with connection as conn:
        for name in ("list_trade_events", "list_assigned_stock_events"):
            targeted = getattr(candidate, f"{name}_for_execution", None) if sqlite_repo else None
            if callable(targeted):
                results.append(targeted(execution_id, conn=conn))
            else:
                read = getattr(candidate, name, None)
                if callable(read):
                    results.append(read(conn=conn) if sqlite_repo else read())
                else:
                    results.append(None)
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
    return execution_application_conflicts(
        execution_id, content, rows, allow_legacy_identity=applied_events is not None,
    )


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
