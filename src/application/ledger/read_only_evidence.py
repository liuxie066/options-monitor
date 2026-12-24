from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, Iterator

from src.application.ledger._lifecycle_evidence_filters import _append_lifecycle_evidence_filters
from src.application.ledger.event_codec import (
    stored_trade_event_to_ledger_event,
    trade_event_application_payload,
)
from src.application.ledger.repository_assigned_stock import AssignedStockRepositoryMixin
from src.application.ledger.repository_common import _json_object
from src.application.ledger.repository_decision_reads import DecisionReadRepositoryMixin
from src.application.ledger.repository_strategy_groups import StrategyGroupRepositoryMixin
from src.application.ledger.repository_trade_events import TradeEventRepositoryMixin
from src.application.ledger.sqlite_row_codec import (
    position_lot_row_to_record,
    read_current_decision_projection_inputs_from_conn,
)


def _lot_account(fields: Any) -> str:
    """The lot payload's account under its converged path.

    ``account`` moved inside ``contract_key`` (``write-side-definition.md`` §2);
    the retired flat sibling is still read for a row written before the shape
    switch. A missing or empty account reads as ``""``, the same "no account"
    the flat read answered, so the caller's filter drops the row either way.
    """
    if not isinstance(fields, dict):
        return ""
    contract_key = fields.get("contract_key")
    if isinstance(contract_key, dict):
        account = contract_key.get("account")
        if account not in (None, ""):
            return str(account)
    account = fields.get("account")
    return "" if account in (None, "") else str(account)


def open_trade_reconciliation_evidence_repo(
    sqlite_path: str | Path,
) -> Any:
    """Open the minimal ledger evidence surface in SQLite query-only mode."""
    return _ReadOnlyTradeReconciliationEvidenceRepository(Path(sqlite_path))


def read_assigned_stock_query_inputs(repo: Any) -> dict[str, Any]:
    """Freeze the source events for an assigned-stock query without store writes.

    A shared Python input object is insufficient: both event logs must be read
    from one SQLite transaction, including when an intake correction commits
    between the two SELECTs. Missing or malformed source tables fail explicitly.
    """
    reader = getattr(repo, "read_assigned_stock_query_inputs", None)
    if callable(reader):
        return reader()
    path = getattr(repo, "db_path", None) or getattr(repo, "path", None)
    if path is None:
        raise ValueError("assigned stock query requires a snapshot-capable ledger")
    return open_trade_reconciliation_evidence_repo(path).read_assigned_stock_query_inputs()


def read_trade_intake_recovery_snapshot(
    sqlite_path: str | Path, *, account: str,
    inbox_observation: dict[str, Any], state_bytes: bytes,
) -> dict[str, Any]:
    """Bind supplied Inbox/state evidence to one read-only ledger snapshot.

    Preserve the historical recovery hash byte stream, table order and row
    ordering. Missing tables or unreadable sources raise; they are not empty
    evidence. The caller retains source qualification and recovery authorization.
    """
    if not str(account or "").strip():
        raise ValueError("trade recovery snapshot requires account")
    digest = hashlib.sha256()
    digest.update(json.dumps(inbox_observation, sort_keys=True, ensure_ascii=False, default=str).encode())
    digest.update(state_bytes)
    counts: dict[str, int] = {}
    queries = {
        "position_lots": "SELECT * FROM position_lots WHERE account=? ORDER BY lot_id",
        "trade_events": "SELECT * FROM trade_events WHERE account=? ORDER BY event_id",
        "assigned_stock_events": "SELECT * FROM assigned_stock_events WHERE account=? ORDER BY stock_event_id",
        "trade_lifecycle_cases": "SELECT * FROM trade_lifecycle_cases WHERE account=? ORDER BY case_id",
        "trade_lifecycle_evidence": "SELECT * FROM trade_lifecycle_evidence WHERE account=? ORDER BY evidence_id",
        "trade_lifecycle_source_consumptions": "SELECT c.* FROM trade_lifecycle_source_consumptions c JOIN trade_lifecycle_cases t ON t.case_id=c.case_id WHERE t.account=? ORDER BY c.source_key",
        "trade_lifecycle_allocations": "SELECT a.* FROM trade_lifecycle_allocations a JOIN trade_lifecycle_cases t ON t.case_id=a.case_id WHERE t.account=? ORDER BY a.allocation_id",
        "trade_lifecycle_notification_outbox": "SELECT o.* FROM trade_lifecycle_notification_outbox o JOIN trade_lifecycle_cases t ON t.case_id=o.case_id WHERE t.account=? ORDER BY o.outbox_id",
    }
    reader = open_trade_reconciliation_evidence_repo(sqlite_path)
    with closing(reader._connect()) as conn:
        conn.execute("BEGIN")
        for name, sql in queries.items():
            rows = conn.execute(sql, (account,))
            counts[name] = 0
            digest.update(name.encode())
            for row in rows:
                digest.update(json.dumps(dict(row), sort_keys=True, ensure_ascii=False, default=str).encode())
                counts[name] += 1
    return {"ledger_row_counts": counts, "recovery_hash": digest.hexdigest()}


class _ReadOnlyTradeReconciliationEvidenceRepository:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.db_path = self.path

    def _connect(self) -> sqlite3.Connection:
        uri = f"{self.path.as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn

    def read_assigned_stock_query_inputs(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            if not self._tables_exist(conn, "trade_events", "assigned_stock_events"):
                raise sqlite3.DatabaseError("assigned stock query requires both source event tables")
            events = self._read_trade_events(conn, strict=True)
            stocks = self._read_json_query_from_conn(
                conn,
                "SELECT event_json FROM assigned_stock_events ORDER BY trade_time_ms, stock_event_id",
                (), column="event_json", strict=True,
            )
            source = {
                "identity": str(self.path),
                "read_at_ms": time.time_ns() // 1_000_000,
                "coverage": "complete",
                "row_counts": {"trade_events": len(events), "assigned_stock_events": len(stocks)},
            }
        return {"trade_events": events, "account_assigned_stock_events": stocks,
                "source": source, "diagnostics": []}

    @contextmanager
    def observe_data_version(self) -> Iterator[Callable[[], int]]:
        """Observe commits without a transaction spanning reconciliation reads."""
        identity = self.path.stat()

        def check_identity() -> None:
            current = self.path.stat()
            if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                raise ValueError("trade reconciliation ledger identity changed")

        with closing(self._connect()) as conn:
            def version() -> int:
                check_identity()
                row = conn.execute("PRAGMA data_version").fetchone()
                check_identity()
                if row is None or type(row[0]) is not int or row[0] < 0:
                    raise ValueError("trade reconciliation ledger data_version is unavailable")
                return row[0]

            yield version

    def get_trade_lifecycle_attempt_audit_by_invocation(
        self,
        *,
        case_id: str,
        invocation_id: str,
    ) -> dict[str, Any] | None:
        from src.application.ledger.repository import SQLiteOptionPositionsRepository

        with closing(self._connect()) as conn:
            repo = SQLiteOptionPositionsRepository(self.path, initialize=False)
            return repo.get_trade_lifecycle_attempt_audit_by_invocation(
                case_id=case_id,
                invocation_id=invocation_id,
                conn=conn,
            )

    def read_decision_history_evidence(self, *, account: str) -> dict[str, Any]:
        """Read source events for explicit decision links in one SQLite snapshot."""
        from src.application.ledger.repository import SQLiteOptionPositionsRepository

        with closing(self._connect()) as conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN")
            if not self._tables_exist(conn, "trade_events", "wheel_events"):
                raise ValueError("decision_link_evidence_missing")
            repo = SQLiteOptionPositionsRepository(self.path, initialize=False)
            return {"trade_events": self._read_trade_events(conn, strict=True),
                    "wheel_events": repo.list_wheel_events(account=account, conn=conn)}

    def list_trade_events(self, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with (nullcontext(conn) if conn is not None else closing(self._connect())) as active_conn:
            return [
                trade_event_application_payload(item)
                for item in self._read_json_column_from_conn(active_conn, "trade_events", "event_json")
            ]

    def list_assigned_stock_events(self) -> list[dict[str, Any]]:
        return self._read_json_column("assigned_stock_events", "event_json")

    def list_position_lots(self, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with (nullcontext(conn) if conn is not None else closing(self._connect())) as active_conn:
            return self._read_position_lots(active_conn)

    def read_trade_receipt_evidence(self, *, conn: sqlite3.Connection | None = None) -> dict[str, list[dict[str, Any]]]:
        """Read required execution and projection evidence from one read-only snapshot."""
        with (nullcontext(conn) if conn is not None else closing(self._connect())) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            if not self._tables_exist(conn, "trade_events", "position_lots"):
                raise sqlite3.DatabaseError("trade receipt evidence requires trade_events and position_lots tables")
            events = self._read_trade_events(conn, strict=True)
            for payload in events:
                event, diagnostics = stored_trade_event_to_ledger_event(payload)
                if event is None or any(item.severity == "error" for item in diagnostics):
                    raise ValueError("trade receipt evidence contains an invalid canonical trade event")
            lots = self._read_position_lots(conn, strict=True)
            return {"trade_events": events, "position_lots": lots}

    def read_current_decision_projection_inputs(
        self,
        account: str,
        *,
        conn: sqlite3.Connection | None = None,
        include_identities: bool = True,
    ) -> dict[str, Any]:
        if conn is not None:
            return read_current_decision_projection_inputs_from_conn(
                conn,
                account,
                include_identities=include_identities,
            )
        with closing(self._connect()) as active_conn:
            active_conn.execute("BEGIN")
            return read_current_decision_projection_inputs_from_conn(
                active_conn,
                account,
                include_identities=include_identities,
            )

    def _read_position_lots(
        self,
        conn: sqlite3.Connection,
        *,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        if not self._table_exists(conn, "position_lots"):
            return []
        rows = conn.execute(
            "SELECT * FROM position_lots ORDER BY updated_at_ms DESC, lot_id DESC"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                fields = json.loads(row["fields_json"] if strict else str(row["fields_json"]) or "{}")
            except (TypeError, ValueError) as exc:
                if strict:
                    raise ValueError("stored ledger position lot contains invalid JSON") from exc
                continue
            if not isinstance(fields, dict):
                if strict:
                    raise ValueError("stored ledger position lot JSON value must be an object")
                else:
                    continue
            lot_id = str(row["lot_id"] or "")
            out.append(
                {
                    "record_id": lot_id,
                    "lot_id": lot_id,
                    "fields": fields,
                }
            )
        return out

    def read_lifecycle_account_rows(
        self,
        *,
        account: str,
    ) -> dict[str, Any]:
        """Read one account's lifecycle inputs from a single SQLite snapshot."""

        account_value = str(account or "").strip().lower()
        if not account_value:
            raise ValueError("lifecycle account reader requires account")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            cases = (
                self._read_json_query_from_conn(
                    conn,
                    """
                    SELECT raw_json
                    FROM trade_lifecycle_cases
                    WHERE account = ?
                    ORDER BY updated_at_ms DESC, case_id DESC
                    """,
                    (account_value,),
                    strict=True,
                )
                if self._table_exists(conn, "trade_lifecycle_cases")
                else []
            )
            evidence = (
                self._read_json_query_from_conn(
                    conn,
                    """
                    SELECT item.raw_json, item.created_at_ms
                    FROM trade_lifecycle_evidence AS item
                    JOIN trade_lifecycle_cases AS lifecycle_case
                      ON lifecycle_case.case_id = item.case_id
                    WHERE lifecycle_case.account = ?
                    ORDER BY item.created_at_ms ASC, item.evidence_id ASC
                    """,
                    (account_value,),
                    created_at_field="_ledger_created_at_ms",
                    strict=True,
                )
                if self._tables_exist(
                    conn,
                    "trade_lifecycle_cases",
                    "trade_lifecycle_evidence",
                )
                else []
            )
            allocations = (
                self._read_json_query_from_conn(
                    conn,
                    """
                    SELECT item.raw_json
                    FROM trade_lifecycle_allocations AS item
                    JOIN trade_lifecycle_cases AS lifecycle_case
                      ON lifecycle_case.case_id = item.case_id
                    WHERE lifecycle_case.account = ?
                    ORDER BY item.created_at_ms ASC, item.allocation_id ASC
                    """,
                    (account_value,),
                    strict=True,
                )
                if self._tables_exist(
                    conn,
                    "trade_lifecycle_cases",
                    "trade_lifecycle_allocations",
                )
                else []
            )
            source_claims = (
                self._read_json_query_from_conn(
                    conn,
                    """
                    SELECT item.raw_json
                    FROM trade_lifecycle_source_consumptions AS item
                    JOIN trade_lifecycle_cases AS lifecycle_case
                      ON lifecycle_case.case_id = item.case_id
                    WHERE lifecycle_case.account = ?
                    ORDER BY item.created_at_ms ASC, item.source_key ASC
                    """,
                    (account_value,),
                    strict=True,
                )
                if self._tables_exist(
                    conn,
                    "trade_lifecycle_cases",
                    "trade_lifecycle_source_consumptions",
                )
                else []
            )
            timing_policies = (
                self._read_json_query_from_conn(
                    conn,
                    """
                    SELECT item.raw_json
                    FROM trade_lifecycle_timing_policies AS item
                    JOIN trade_lifecycle_cases AS lifecycle_case
                      ON lifecycle_case.case_id = item.case_id
                    WHERE lifecycle_case.account = ?
                    ORDER BY item.case_id ASC
                    """,
                    (account_value,),
                    strict=True,
                )
                if self._tables_exist(
                    conn,
                    "trade_lifecycle_cases",
                    "trade_lifecycle_timing_policies",
                )
                else []
            )
            trade_events = self._read_trade_events(conn, strict=True)
            lots = self._read_position_lots(conn, strict=True)
            conn.commit()
        return {
            "account": account_value,
            "trade_events": trade_events,
            "stored_position_lots": lots,
            "account_position_lots": [
                item
                for item in lots
                if str(_lot_account(item.get("fields") or "")).strip().lower()
                == account_value
            ],
            "account_lifecycle_cases": cases,
            "account_lifecycle_evidence": evidence,
            "account_lifecycle_evidence_received_at_ms_by_id": {
                str(item.get("evidence_id") or "").strip(): int(
                    item.get("_ledger_created_at_ms") or 0
                )
                for item in evidence
                if str(item.get("evidence_id") or "").strip()
                and int(item.get("_ledger_created_at_ms") or 0) > 0
            },
            "account_lifecycle_allocations": allocations,
            "account_lifecycle_source_consumptions": source_claims,
            "account_lifecycle_timing_policies": timing_policies,
        }

    def list_trade_lifecycle_cases(self) -> list[dict[str, Any]]:
        return self._read_json_column("trade_lifecycle_cases", "raw_json")

    def get_trade_lifecycle_case(
        self,
        case_id: str,
    ) -> dict[str, Any] | None:
        wanted = str(case_id or "").strip()
        return next(
            (
                item
                for item in self.list_trade_lifecycle_cases()
                if str(item.get("case_id") or "").strip() == wanted
            ),
            None,
        )

    def list_trade_lifecycle_evidence(
        self,
        *,
        case_id: str | None = None,
        account: str | None = None,
        symbol: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        _append_lifecycle_evidence_filters(
            clauses, params, case_id=case_id, account=account, symbol=symbol,
        )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ORDER BY created_at_ms ASC, evidence_id ASC" if clauses else ""
        with closing(self._connect()) as conn:
            if not self._table_exists(conn, "trade_lifecycle_evidence"):
                return []
            return self._read_json_query_from_conn(
                conn,
                f"""
                SELECT raw_json, created_at_ms
                FROM trade_lifecycle_evidence
                {where}
                {order}
                """,
                tuple(params),
                created_at_field="_ledger_created_at_ms",
            )

    def list_trade_lifecycle_allocations(
        self,
        *,
        case_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self._read_json_column(
            "trade_lifecycle_allocations",
            "raw_json",
        )
        if case_id:
            wanted = str(case_id).strip()
            rows = [
                item
                for item in rows
                if str(item.get("case_id") or "").strip() == wanted
            ]
        return rows

    def list_trade_lifecycle_source_consumptions(
        self,
        *,
        case_id: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = self._read_json_column(
            "trade_lifecycle_source_consumptions",
            "raw_json",
        )
        if case_id:
            wanted = str(case_id).strip()
            rows = [
                item
                for item in rows
                if str(item.get("case_id") or "").strip() == wanted
            ]
        return rows

    def list_trade_lifecycle_timing_policies(
        self,
    ) -> list[dict[str, Any]]:
        return self._read_json_column(
            "trade_lifecycle_timing_policies",
            "raw_json",
        )

    def get_trade_lifecycle_timing_policy(
        self,
        case_id: str,
    ) -> dict[str, Any] | None:
        wanted = str(case_id or "").strip()
        return next(
            (
                item
                for item in self.list_trade_lifecycle_timing_policies()
                if str(item.get("case_id") or "").strip() == wanted
            ),
            None,
        )

    def _read_json_column(
        self,
        table: str,
        column: str,
        *,
        created_at_field: str | None = None,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return self._read_json_column_from_conn(
                conn,
                table,
                column,
                created_at_field=created_at_field,
            )

    def _read_json_column_from_conn(
        self,
        conn: sqlite3.Connection,
        table: str,
        column: str,
        *,
        created_at_field: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self._table_exists(conn, table):
            return []
        selected = (
            f"{column}, created_at_ms"
            if created_at_field
            else column
        )
        return self._read_json_query_from_conn(
            conn,
            f"SELECT {selected} FROM {table}",
            (),
            column=column,
            created_at_field=created_at_field,
        )

    @staticmethod
    def _read_json_query_from_conn(
        conn: sqlite3.Connection,
        query: str,
        params: tuple[Any, ...],
        *,
        column: str = "raw_json",
        created_at_field: str | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(query, params).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            raw = row[column]
            try:
                if strict and not isinstance(raw, str):
                    raise ValueError("stored ledger JSON value must be a string")
                payload = json.loads(raw if strict else str(raw) or "{}")
            except (TypeError, ValueError) as exc:
                if strict:
                    raise ValueError("stored ledger JSON value is invalid") from exc
                continue
            if not isinstance(payload, dict):
                if strict:
                    raise ValueError("stored ledger JSON value must be an object")
                continue
            if created_at_field:
                payload[created_at_field] = int(row["created_at_ms"])
            out.append(payload)
        return out

    def _read_trade_events(
        self,
        conn: sqlite3.Connection,
        *,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        if not self._table_exists(conn, "trade_events"):
            return []
        rows = conn.execute(
            """
            SELECT event_json
            FROM trade_events
            ORDER BY trade_time_ms ASC, event_id ASC
            """
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["event_json"] if strict else str(row["event_json"]) or "{}")
            except (TypeError, ValueError) as exc:
                if strict:
                    raise ValueError("stored ledger trade event contains invalid JSON") from exc
                continue
            if isinstance(payload, dict):
                out.append(trade_event_application_payload(payload))
            elif strict:
                raise ValueError("stored ledger trade event JSON value must be an object")
        return out

    @classmethod
    def _tables_exist(
        cls,
        conn: sqlite3.Connection,
        *tables: str,
    ) -> bool:
        return all(cls._table_exists(conn, table) for table in tables)

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            is not None
        )


__all__ = ["open_trade_reconciliation_evidence_repo"]


def open_option_execution_preview_repo(sqlite_path: str | Path) -> Any:
    """Freeze events and lots together; missing evidence is never an empty ledger."""
    reader = open_trade_reconciliation_evidence_repo(sqlite_path)
    return _OptionExecutionPreviewRepository(reader.db_path, reader.read_trade_receipt_evidence())


class _OptionExecutionPreviewRepository:
    def __init__(self, path: Path, evidence: dict[str, Any]) -> None:
        self.db_path = path
        self.evidence = evidence

    def list_trade_events(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return self.evidence["trade_events"]

    def list_position_lots(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return self.evidence["position_lots"]

    def list_records(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return self.list_position_lots()

    def get_record_fields(self, lot_id: str) -> dict[str, Any]:
        return next(row["fields"] for row in self.list_position_lots() if row["lot_id"] == lot_id)


def verify_trade_receipt_projection(evidence: dict[str, Any]) -> None:
    """Compare a receipt snapshot against the canonical full event projection."""
    from src.application.ledger.publisher import project_stored_trade_events_to_position_lots
    from src.application.ledger.projection_verify import compare_projection_lots, _blocking_count
    projected = project_stored_trade_events_to_position_lots(evidence["trade_events"])
    comparison = compare_projection_lots(projected_lots=projected.lots,
        current_lots=evidence["position_lots"], diagnostics=projected.diagnostics)
    if _blocking_count(comparison["summary"]):
        raise ValueError("recorded execution projection unavailable")


def open_position_query_repo(sqlite_path: str | Path) -> Any:
    """Read stored positions and diagnostics without initializing or repairing SQLite."""
    return _ReadOnlyPositionQueryRepository(Path(sqlite_path))


class _ReadOnlyPositionQueryRepository(_ReadOnlyTradeReconciliationEvidenceRepository):
    bootstrap_status = "read_only"
    bootstrap_message = "query does not initialize or recover the ledger"

    # Reuse the store's read codecs and paging contract without its writer lifecycle.
    list_trade_events_page = TradeEventRepositoryMixin.list_trade_events_page
    list_wheel_events = AssignedStockRepositoryMixin.list_wheel_events
    list_strategy_group_identities = StrategyGroupRepositoryMixin.list_strategy_group_identities
    _read_account_decision_state_rows = DecisionReadRepositoryMixin._read_account_decision_state_rows
    read_lifecycle_account_rows = DecisionReadRepositoryMixin.read_lifecycle_account_rows

    def _connect(self) -> sqlite3.Connection:
        from src.application.ledger.repository_core import assert_final_lot_identity_shape

        conn = super()._connect()
        try:
            assert_final_lot_identity_shape(conn)
        except BaseException:
            conn.close()
            raise
        return conn

    def _optional_conn(self, conn: sqlite3.Connection | None):
        return nullcontext(conn) if conn is not None else closing(self._connect())

    def list_position_lots(self, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with self._optional_conn(conn) as active_conn:
            rows = active_conn.execute(
                "SELECT *, rowid FROM position_lots ORDER BY lot_id DESC"
            ).fetchall()
        return [
            position_lot_row_to_record(row, fields=_json_object(row["fields_json"]))
            for row in rows
        ]

    def list_trade_events(self, *, conn: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
        with self._optional_conn(conn) as active_conn:
            rows = active_conn.execute(
                """
                SELECT event_json
                FROM trade_events
                ORDER BY trade_time_ms ASC, event_id ASC
                """
            ).fetchall()
        return [trade_event_application_payload(_json_object(row["event_json"])) for row in rows]

    def list_assigned_stock_events(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            return self._read_json_query_from_conn(
                conn,
                "SELECT event_json FROM assigned_stock_events ORDER BY trade_time_ms ASC, stock_event_id ASC",
                (),
                column="event_json",
                strict=True,
            )


def open_performance_query_repo(sqlite_path: str | Path) -> Any:
    """Read strict performance source events without initializing or repairing a store."""
    return _ReadOnlyPerformanceQueryRepository(Path(sqlite_path))


class _ReadOnlyPerformanceQueryRepository(_ReadOnlyTradeReconciliationEvidenceRepository):
    @staticmethod
    def _event_scope(accounts: tuple[str, ...], broker: str | None, *, indexed_owner: bool) -> tuple[str, str, tuple]:
        """Filter by the index owner first. A contradictory selected payload must fail closed."""
        if not accounts:
            return "event_json", "", ()
        owner = "lower(trim(coalesce(json_extract(event_json,'$.contract_key.account'),json_extract(event_json,'$.account'))))"
        # Historical event tables have no owner index. Scope their canonical
        # JSON in SQL too, without a migration or an unscoped fallback.
        indexed = "nullif(lower(trim(account)), '')" if indexed_owner else "NULL"
        marks = ",".join("?" for _ in accounts)
        where = f" WHERE coalesce({indexed}, {owner}) IN ({marks})"
        # Never return a different owner's JSON to the application. A NULL is
        # explicitly rejected by the strict decoder instead of dropping a trade.
        column = f"CASE WHEN {owner}=coalesce({indexed},{owner}) THEN event_json END AS event_json"
        if broker:
            venue = "coalesce(json_extract(event_json,'$.contract_key.broker'),json_extract(event_json,'$.broker'))"
            where += f" AND (om_broker({venue}) IN (?, '') OR {owner} IS NOT coalesce({indexed},{owner}))"
            return column, where, (*accounts, broker)
        return column, where, accounts

    def read_evaluation_inputs(self, *, accounts: tuple[str, ...] = (), broker: str | None = None) -> dict[str, Any]:
        """Freeze the required sources in one scoped transaction, including carry-in and late voids."""
        from domain.domain.option_position_identity import normalize_broker
        from src.infrastructure.performance_evidence_sqlite import _evidence_schema_state, read_evaluation_facts

        broker = normalize_broker(broker) if broker else None
        with closing(self._connect()) as conn:
            conn.create_function("om_broker", 1, normalize_broker, deterministic=True)
            conn.execute("BEGIN")
            if not self._table_exists(conn, "trade_events"):
                raise sqlite3.DatabaseError("evaluation requires the canonical trade event table")
            result = {"source_status": {}}
            for table, key in (("trade_events", "event_id"), ("assigned_stock_events", "stock_event_id")):
                present = self._table_exists(conn, table)
                result["source_status"][table] = "received" if present else "uncollected"
                indexed = present and any(r["name"] == "account" for r in conn.execute(f"PRAGMA table_info({table})"))
                column, where, params = self._event_scope(accounts, broker, indexed_owner=indexed)
                events = self._read_json_query_from_conn(
                    conn, f"SELECT {column} FROM {table}{where} ORDER BY trade_time_ms, {key}",
                    params, column="event_json", strict=True,
                ) if present else []
                result[table] = [trade_event_application_payload(row) for row in events] if table == "trade_events" else events
            # Position lots are projected from the selected events. No need to
            # materialize the store-wide cache or unrelated lifecycle tables.
            owners = " WHERE account IN (" + ",".join("?" for _ in accounts) + ")" if accounts else ""
            for table in ("wheel_events", "strategy_group_identities"):
                present = self._table_exists(conn, table)
                result["source_status"][table] = "received" if present else "uncollected"
                result[table] = [dict(row) for row in conn.execute(
                    f"SELECT * FROM {table}{owners} ORDER BY rowid", accounts)] if present else []
            evidence_tables = ("performance_valuation_marks", "performance_fx_rate_facts")
            evidence_present = [
                table for table in ("performance_evidence_schema", *evidence_tables)
                if self._table_exists(conn, table)
            ]
            evidence_state = _evidence_schema_state(conn) if evidence_present else "not_initialized"
            if evidence_present and evidence_state != "initialized_v1":
                raise sqlite3.DatabaseError(f"unsupported performance evidence schema: {evidence_state}")
            for table in evidence_tables:
                if evidence_state == "initialized_v1":
                    result["source_status"][table] = "received"
                    result[table] = read_evaluation_facts(conn, table, accounts=accounts, broker=broker)
                else:
                    result["source_status"][table] = "uncollected"
                    result[table] = []
            return result

    def list_trade_events(self) -> list[dict[str, Any]]:
        from src.application.ledger.repository_core import assert_final_lot_identity_shape

        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            if not self._tables_exist(conn, "trade_events", "position_lots"):
                raise sqlite3.DatabaseError("performance query requires an existing ledger schema")
            assert_final_lot_identity_shape(conn)
            return self._read_trade_events(conn, strict=True)
