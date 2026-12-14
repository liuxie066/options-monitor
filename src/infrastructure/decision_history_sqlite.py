"""Immutable decision snapshots. Opening a reader never creates or repairs state."""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Iterable, Iterator, Mapping

from src.infrastructure.private_storage import connect_private_sqlite


_LOGGER = logging.getLogger(__name__)


# Serialize mixed read-only/writable handles in this process. SQLite still owns
# cross-process transactions; readers never acquire a filesystem write lock.
_CONNECTION_LOCK = RLock()


class DecisionHistoryError(ValueError):
    """Unavailable, incompatible or conflicting authoritative history."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_hash(value: Any) -> str:
    return _json_hash(canonical_json(value))


def _json_hash(encoded: str) -> str:
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


_CANONICAL_HISTORY_HASHES: ContextVar[set[str] | None] = ContextVar(
    "canonical_history_hashes", default=None,
)
_VerifiedRowProof = tuple[str, str, str, str, str, int, str, str, str]
_VERIFIED_HISTORY_ROW_PROOFS: ContextVar[set[_VerifiedRowProof] | None] = ContextVar(
    "verified_history_row_proofs", default=None,
)
_BATCH_KEY_CHUNK_SIZE = 400
_SQLITE_INT64_MAX = (1 << 63) - 1
_UNDECODED = object()


@contextmanager
def history_hash_read_scope() -> Iterator[None]:
    """Reuse canonical encodings verified within one tick, retaining only digests."""
    hash_token = _CANONICAL_HISTORY_HASHES.set(set())
    proof_token = _VERIFIED_HISTORY_ROW_PROOFS.set(set())
    try:
        yield
    finally:
        _VERIFIED_HISTORY_ROW_PROOFS.reset(proof_token)
        _CANONICAL_HISTORY_HASHES.reset(hash_token)


def _decoded_content_hash_checked(encoded: Any, value: Any = _UNDECODED) -> tuple[str, bool]:
    known = _CANONICAL_HISTORY_HASHES.get()
    raw_hash = _json_hash(encoded) if known is not None and isinstance(encoded, str) else None
    if raw_hash is not None and raw_hash in known:
        return raw_hash, True
    canonical_hash = content_hash(json.loads(encoded) if value is _UNDECODED else value)
    is_canonical = raw_hash is not None and raw_hash == canonical_hash
    if known is not None and is_canonical:
        known.add(canonical_hash)
    return canonical_hash, is_canonical


def _decoded_content_hash(encoded: str, value: Any = _UNDECODED) -> str:
    return _decoded_content_hash_checked(encoded, value)[0]


def is_read_transaction_active(connection: sqlite3.Connection) -> bool:
    """True only while the caller's original SQLite transaction is still open and usable."""
    try:
        if not connection.in_transaction:
            return False
        connection.execute("SELECT 1").fetchone()
        return bool(connection.in_transaction)
    except sqlite3.Error:
        return False


def history_path(base: Path) -> Path:
    return Path(base) / "output_shared/state/decision_history.sqlite3"


_SCHEMA_STATEMENTS = (
    """CREATE TABLE decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account TEXT NOT NULL, market TEXT NOT NULL, market_date TEXT NOT NULL,
        run_id TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision >= 0),
        successful INTEGER NOT NULL CHECK(successful IN (0,1)),
        scope_json TEXT NOT NULL, scope_hash TEXT NOT NULL,
        input_json TEXT NOT NULL, input_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
        UNIQUE(account, market, run_id), UNIQUE(account, market, market_date, revision))""",
    "CREATE INDEX decisions_scope_date ON decisions(account,market,market_date,id)",
    "CREATE TRIGGER decisions_no_update BEFORE UPDATE ON decisions BEGIN SELECT RAISE(ABORT, 'immutable_decision'); END",
    "CREATE TRIGGER decisions_no_delete BEFORE DELETE ON decisions BEGIN SELECT RAISE(ABORT, 'immutable_decision'); END",
    """CREATE TABLE history_imports (
        id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, market TEXT NOT NULL,
        preview_hash TEXT NOT NULL UNIQUE, report_json TEXT NOT NULL, report_hash TEXT NOT NULL)""",
    "CREATE TRIGGER imports_no_update BEFORE UPDATE ON history_imports BEGIN SELECT RAISE(ABORT, 'immutable_import'); END",
    "CREATE TRIGGER imports_no_delete BEFORE DELETE ON history_imports BEGIN SELECT RAISE(ABORT, 'immutable_import'); END",
    "PRAGMA user_version=1",
)


class DecisionHistoryStore:
    def __init__(self, path: Path):
        self.path = Path(path).absolute()
        self._resolved_path = str(self.path.resolve())

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with _CONNECTION_LOCK:
            try:
                if write:
                    conn = connect_private_sqlite(self.path, timeout=10)
                else:
                    if not self.path.is_file():
                        raise DecisionHistoryError("history_missing")
                    conn = sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True, timeout=5)
                with closing(conn):
                    conn.row_factory = sqlite3.Row
                    if not write:
                        conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if write and version == 0:
                        if conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone():
                            raise DecisionHistoryError("history_schema_invalid")
                        # execute statements separately: executescript would commit the transaction.
                        for statement in _SCHEMA_STATEMENTS:
                            conn.execute(statement)
                    elif version != 1:
                        raise DecisionHistoryError("history_schema_invalid")
                    yield conn
                    if write:
                        conn.commit()
            except sqlite3.Error as exc:
                _LOGGER.exception(
                    "Decision history SQLite error (db=%s, write=%s, sqlite_errorname=%s, sqlite_errorcode=%s)",
                    self.path,
                    write,
                    getattr(exc, "sqlite_errorname", None),
                    getattr(exc, "sqlite_errorcode", None),
                )
                raise DecisionHistoryError("history_database_error") from exc

    @staticmethod
    def decode(
        row: sqlite3.Row | None,
        *,
        _payload_only: bool = False,
        _db_path: str | None = None,
    ) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            result = dict(row)
            payload_json = result.pop("payload_json")
            input_json = result.pop("input_json")
            scope_json = result.pop("scope_json")
            result["payload"] = json.loads(payload_json)
            payload_hash, payload_canonical = _decoded_content_hash_checked(payload_json, result["payload"])
            if payload_hash != result["payload_hash"]:
                raise DecisionHistoryError("history_content_corrupt")
            # Full reads return independently mutable input and payload. For a
            # payload-only read, the input hash still needs fresh verification.
            source = _UNDECODED if _payload_only else json.loads(input_json)
            if input_json == payload_json:
                input_hash, input_canonical = payload_hash, payload_canonical
            else:
                input_hash, input_canonical = _decoded_content_hash_checked(input_json, source)
            if input_hash != result["input_hash"]:
                raise DecisionHistoryError("history_content_corrupt")
            if not _payload_only:
                result["input"] = source
            result["scope"] = json.loads(scope_json)
            scope_hash, scope_canonical = _decoded_content_hash_checked(scope_json, result["scope"])
            if scope_hash != result["scope_hash"]:
                raise DecisionHistoryError("history_scope_corrupt")
            payload = result["payload"]
            expected = (result["account"], result["market"], result["market_date"], result["run_id"], result["revision"])
            actual = (payload["account"], payload["market"], payload["market_trading_date"], payload["run_id"], payload["revision"])
            if actual != expected:
                raise DecisionHistoryError("history_identity_corrupt")
            proofs = _VERIFIED_HISTORY_ROW_PROOFS.get()
            if (
                proofs is not None
                and _db_path is not None
                and payload_canonical
                and input_canonical
                and scope_canonical
                and type(result["account"]) is str
                and type(result["market"]) is str
                and type(result["market_date"]) is str
                and type(result["run_id"]) is str
                and type(result["revision"]) is int
                and type(result["payload_hash"]) is str
                and type(result["input_hash"]) is str
                and type(result["scope_hash"]) is str
            ):
                proofs.add((
                    _db_path,
                    result["account"],
                    result["market"],
                    result["market_date"],
                    result["run_id"],
                    result["revision"],
                    result["payload_hash"],
                    result["input_hash"],
                    result["scope_hash"],
                ))
            return result
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise DecisionHistoryError("history_content_corrupt") from exc

    def decode_row(self, row: sqlite3.Row | None, *, _payload_only: bool = False) -> dict[str, Any] | None:
        return self.decode(row, _payload_only=_payload_only, _db_path=self._resolved_path)

    def get(self, *, account: str, market: str, market_date: str | None = None,
            revision: int | None = None, run_id: str | None = None,
            successful: bool = False, conn: sqlite3.Connection | None = None,
            _payload_only: bool = False) -> dict[str, Any] | None:
        conditions, values = ["account=?", "market=?"], [account, market]
        for key, val in (("market_date", market_date), ("revision", revision), ("run_id", run_id)):
            if val is not None:
                conditions.append(f"{key}=?")
                values.append(val)
        if successful:
            conditions.append("successful=1")
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            row = connection.execute("SELECT * FROM decisions WHERE " + " AND ".join(conditions) +
                                     " ORDER BY market_date DESC,revision DESC LIMIT 1", values).fetchone()
            return self.decode(row, _payload_only=_payload_only, _db_path=self._resolved_path)

    def get_rows_batch(
        self,
        *,
        account: str,
        market: str,
        keys: Iterable[tuple[str, int]],
        conn: sqlite3.Connection | None = None,
    ) -> dict[tuple[str, int], sqlite3.Row]:
        """Fetch raw rows by (market_date, revision) in bounded chunks on one transaction."""
        ordered_keys = list(
            dict.fromkeys(
                (day, rev)
                for day, rev in keys
                if type(day) is str and type(rev) is int and 0 <= rev <= _SQLITE_INT64_MAX
            )
        )
        if not ordered_keys:
            return {}
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            rows: dict[tuple[str, int], sqlite3.Row] = {}
            for offset in range(0, len(ordered_keys), _BATCH_KEY_CHUNK_SIZE):
                chunk = ordered_keys[offset : offset + _BATCH_KEY_CHUNK_SIZE]
                placeholders = ",".join("(?,?)" for _ in chunk)
                params: list[Any] = [account, market]
                for day, rev in chunk:
                    params.append(day)
                    params.append(rev)
                with closing(
                    connection.execute(
                        f"SELECT * FROM decisions WHERE account=? AND market=?"
                        f" AND (market_date, revision) IN (VALUES {placeholders})",
                        params,
                    )
                ) as cursor:
                    for row in cursor:
                        row_date = row["market_date"]
                        row_rev = row["revision"]
                        if type(row_date) is str and type(row_rev) is int:
                            rows[(row_date, row_rev)] = row
            return rows

    def verify_row_payload_hash(self, row: sqlite3.Row) -> str:
        """Verify a raw sqlite3.Row and return its payload_hash, reusing verified TEXT proofs."""
        proofs = _VERIFIED_HISTORY_ROW_PROOFS.get()
        if proofs is not None:
            try:
                payload_json = row["payload_json"]
                input_json = row["input_json"]
                scope_json = row["scope_json"]
                account = row["account"]
                market = row["market"]
                market_date = row["market_date"]
                run_id = row["run_id"]
                revision = row["revision"]
                payload_hash = row["payload_hash"]
                input_hash = row["input_hash"]
                scope_hash = row["scope_hash"]
                if (
                    isinstance(payload_json, str)
                    and isinstance(input_json, str)
                    and isinstance(scope_json, str)
                    and type(account) is str
                    and type(market) is str
                    and type(market_date) is str
                    and type(run_id) is str
                    and type(revision) is int
                    and type(payload_hash) is str
                    and type(input_hash) is str
                    and type(scope_hash) is str
                ):
                    proof: _VerifiedRowProof = (
                        self._resolved_path,
                        account,
                        market,
                        market_date,
                        run_id,
                        revision,
                        payload_hash,
                        input_hash,
                        scope_hash,
                    )
                    if (
                        proof in proofs
                        and _json_hash(payload_json) == payload_hash
                        and (
                            payload_hash == input_hash
                            if input_json == payload_json
                            else _json_hash(input_json) == input_hash
                        )
                        and _json_hash(scope_json) == scope_hash
                    ):
                        return payload_hash
            except (KeyError, IndexError):
                pass
        decoded = self.decode(row, _payload_only=True, _db_path=self._resolved_path)
        assert decoded is not None
        return str(decoded["payload_hash"])

    def verify_payload_hashes_batch(
        self,
        *,
        account: str,
        market: str,
        keys: Iterable[tuple[str, int]],
        conn: sqlite3.Connection | None = None,
    ) -> dict[tuple[str, int], str]:
        """Verify payload hashes in caller key order within a single read transaction."""
        ordered_keys = list(
            dict.fromkeys(
                (day, rev)
                for day, rev in keys
                if type(day) is str and type(rev) is int and 0 <= rev <= _SQLITE_INT64_MAX
            )
        )
        if not ordered_keys:
            return {}
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            try:
                rows_by_key = self.get_rows_batch(
                    account=account, market=market, keys=ordered_keys, conn=connection,
                )
            except sqlite3.Error:
                if not is_read_transaction_active(connection):
                    raise
                hashes: dict[tuple[str, int], str] = {}
                for market_date, revision in ordered_keys:
                    decoded = self.get(
                        account=account,
                        market=market,
                        market_date=market_date,
                        revision=revision,
                        conn=connection,
                        _payload_only=True,
                    )
                    if decoded is not None:
                        hashes[(market_date, revision)] = str(decoded["payload_hash"])
                return hashes
            hashes = {}
            for key in ordered_keys:
                row = rows_by_key.get(key)
                if row is not None:
                    hashes[key] = self.verify_row_payload_hash(row)
            return hashes

    def revisions(self, *, account: str, market: str, market_date: str,
                  conn: sqlite3.Connection | None = None) -> list[int]:
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            return [int(row[0]) for row in connection.execute(
                "SELECT revision FROM decisions WHERE account=? AND market=? AND market_date=? ORDER BY revision",
                (account, market, market_date))]

    def snapshot_rows(self, *, account: str, market: str,
                      market_dates: Iterable[str]) -> dict[str, dict[int, sqlite3.Row]]:
        """Copy raw rows from one read transaction for validation after it closes."""
        with self.connect() as conn:
            return {
                day: {row["revision"]: row for row in conn.execute(
                    "SELECT * FROM decisions WHERE account=? AND market=? AND market_date=? ORDER BY revision",
                    (account, market, day),
                )}
                for day in market_dates
            }

    def append(self, source: Mapping[str, Any], *, successful: bool,
               build: Callable[[int, dict[str, Any] | None], dict[str, Any]],
               legacy_present: bool = False) -> tuple[dict[str, Any], dict[str, Any] | None]:
        account, market, day, run_id = (source[k] for k in ("account", "market", "market_trading_date", "run_id"))
        if legacy_present and not self.path.exists():
            raise DecisionHistoryError("history_migration_required")
        with self.connect(write=True) as conn:
            existing = self.decode(conn.execute("SELECT * FROM decisions WHERE account=? AND market=? AND run_id=?",
                                                (account, market, run_id)).fetchone(), _db_path=self._resolved_path)
            if existing is not None:
                if existing["input_hash"] != content_hash(source) or existing["successful"] != int(successful):
                    raise DecisionHistoryError("history_run_conflict")
                previous = self.decode(conn.execute(
                    "SELECT * FROM decisions WHERE account=? AND market=? AND successful=1 AND (market_date,revision)<(?,?) ORDER BY market_date DESC,revision DESC LIMIT 1",
                    (account, market, existing["market_date"], existing["revision"])).fetchone(), _db_path=self._resolved_path)
                return existing["payload"], previous["payload"] if previous else None
            any_row = conn.execute("SELECT 1 FROM decisions WHERE account=? AND market=? LIMIT 1", (account, market)).fetchone()
            imports = self.import_reports(conn, account=account, market=market)
            if not any_row and not imports and legacy_present:
                raise DecisionHistoryError("history_migration_required")
            previous = self.decode(conn.execute(
                "SELECT * FROM decisions WHERE account=? AND market=? AND successful=1 ORDER BY market_date DESC,revision DESC LIMIT 1",
                (account, market)).fetchone(), _db_path=self._resolved_path)
            previous_payload = previous["payload"] if previous else None
            revision = conn.execute("SELECT COALESCE(MAX(revision),-1)+1 FROM decisions WHERE account=? AND market=? AND market_date=?",
                                    (account, market, day)).fetchone()[0]
            reserved = max((int(report.get("reserved_revisions", {}).get(day, -1)) for report in imports), default=-1)
            revision = max(revision, reserved + 1)
            payload = build(revision, previous_payload)
            self.insert(conn, source=source, payload=payload, successful=successful, scope=source.get("decision_scope") or {})
            return payload, previous_payload

    @staticmethod
    def insert(conn: sqlite3.Connection, *, source: Mapping[str, Any], payload: Mapping[str, Any],
               successful: bool, scope: Mapping[str, Any]) -> None:
        scope_json, input_json, payload_json = (canonical_json(item) for item in (scope, source, payload))
        input_hash, payload_hash = _json_hash(input_json), _json_hash(payload_json)
        conn.execute("""INSERT INTO decisions(account,market,market_date,run_id,revision,successful,scope_json,scope_hash,
                     input_json,input_hash,payload_json,payload_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (payload["account"], payload["market"], payload["market_trading_date"], payload["run_id"], payload["revision"],
                      int(successful), scope_json, _json_hash(scope_json), input_json, input_hash,
                      payload_json, payload_hash))
        known = _CANONICAL_HISTORY_HASHES.get()
        if known is not None:
            known.update((input_hash, payload_hash))

    @staticmethod
    def import_reports(conn: sqlite3.Connection, *, account: str, market: str) -> list[dict[str, Any]]:
        reports = []
        for row in conn.execute("SELECT report_json, report_hash FROM history_imports WHERE account=? AND market=? ORDER BY id", (account, market)):
            try:
                report = json.loads(row[0])
            except (TypeError, ValueError) as exc:
                raise DecisionHistoryError("history_import_receipt_corrupt") from exc
            if content_hash(report) != row[1]:
                raise DecisionHistoryError("history_import_receipt_corrupt")
            reports.append(report)
        return reports
