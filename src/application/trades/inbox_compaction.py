"""Protected offline/low-traffic compaction for legacy trade_inbox_evidence bloat.

Zero silent automatic cleanup: only invoked via explicit operator maintenance CLI.
Defaults to strictly read-only dry-run (zero writes or sidecars in live directories,
supporting rollback, cold WAL, and hot WAL with uncheckpointed commits). Mutations
require ``apply=True, confirm=True``, refuse read-only targets without chmod escalation,
hold the canonical ledger writer lock, verify row JSON/hash/envelope integrity and zero
reference conflicts (including semantic JSON-escaped references and ``manual_repair``
evidence_fingerprint coupling), create and ``PRAGMA quick_check`` a non-colliding
symlink-free SQLite backup before deleting, delete ONLY redundant ``source='backfill'``
rows while keeping each group's earliest row (``received_at_ms ASC, rowid ASC``), and
finish with ``VACUUM`` + readback + independent post-compact backup verification (with
honest post-commit error reporting if any post-delete step fails).
"""
from __future__ import annotations

from collections import Counter
import codecs
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys
from types import SimpleNamespace
from typing import Any, Iterator, Mapping
import unicodedata

from domain.domain.source_evidence import SOURCE_EVIDENCE_VERSION, build_source_evidence
from domain.domain.trade_execution import structured_deal_keys_from_ledger_event
from src.application.ledger.api import validate_position_ledger_schema_readonly
from src.application.trades.inbox import (
    _connect,
    canonical_trade_evidence_payload_hash,
)
from src.application.trades.inbox_authority import resolve_execution_inbox_path
from src.application.write_contract import attach_write_contract
from src.infrastructure.private_storage import (
    PRIVATE_FILE_MODE,
    exclusive_private_file_lock,
    open_zero_mutation_sqlite_readonly,
    private_path,
    secure_sqlite_artifacts,
    sqlite_path_stat_sig,
    validate_private_sqlite_target,
)

COMPACTION_SCHEMA_VERSION = "trade_inbox_evidence_compaction.v1"
_SOURCE_EVIDENCE_ID_RE = re.compile(r"source-evidence:v1:[0-9a-f]{64}")
_SHA256_HEX_RE = re.compile(r"\b[0-9a-f]{64}\b")
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_EVIDENCE_SET_REF_PREFIX = "trade-inbox-evidence-set:v1:"
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_DARWIN_OS_ROOT_SYMLINKS = frozenset({Path("/tmp"), Path("/var"), Path("/etc")})
_MAX_JSON_CONTAINER_DEPTH = 1024
_MAX_JSON_DECODE_DEPTH = 64
_MAX_JSON_NODES_PER_CELL = 2_000_000
_MAX_JOINT_SNAPSHOT_ATTEMPTS = 3


class _ReferenceScanLimitError(ValueError):
    """Raised when JSON reference scanning exceeds safety bounds (must fail closed)."""


class _JointSnapshotDriftError(RuntimeError):
    """Raised when Inbox + Ledger joint stat signatures drift across dual-DB sampling."""


def _sqlite_storage_bytes(db_path: Path) -> dict[str, int]:
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_path = Path(f"{db_path}-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    return {
        "db_bytes": int(db_bytes),
        "wal_bytes": int(wal_bytes),
        "total_bytes": int(db_bytes + wal_bytes),
    }


def _try_sqlite_storage_bytes(db_path: Path) -> dict[str, int] | None:
    try:
        return _sqlite_storage_bytes(db_path)
    except OSError:
        return None


def _name_fold_keys(name: str) -> set[str]:
    return {
        unicodedata.normalize("NFC", name).casefold(),
        unicodedata.normalize("NFD", name).casefold(),
    }


def _same_directory(dir_a: Path, dir_b: Path) -> bool:
    try:
        if os.path.samefile(dir_a, dir_b):
            return True
    except OSError:
        pass
    if dir_a == dir_b:
        return True
    return bool(_name_fold_keys(os.fspath(dir_a)) & _name_fold_keys(os.fspath(dir_b)))


def _joint_db_stat_sig(inbox_path: Path, ledger_path: Path) -> tuple[Any, Any]:
    return (sqlite_path_stat_sig(inbox_path), sqlite_path_stat_sig(ledger_path))


def _assert_quick_check_ok(conn: sqlite3.Connection, *, label: str) -> str:
    rows = conn.execute("PRAGMA quick_check").fetchall()
    values = [str(row[0] or "").strip().lower() for row in rows]
    if values != ["ok"]:
        raise ValueError(f"{label} PRAGMA quick_check failed: {values!r}")
    return "ok"


def _validate_no_symlink_components(raw_path: str | Path, *, label: str) -> Path:
    """Inspect target AND every path component before resolve() to reject any symlink.

    Walks raw components prior to collapsing ``..`` so even ``symlink_dir/../file`` and
    dangling symlinks are caught and rejected fail-closed.
    """
    raw_text = os.path.expanduser(os.fspath(raw_path))
    raw_p = Path(raw_text)
    if raw_p.is_absolute():
        cur = Path(raw_p.anchor)
        parts = raw_p.parts[1:]
    else:
        cwd = Path(os.path.abspath(os.getcwd()))
        cur = Path(cwd.anchor)
        for part in cwd.parts[1:]:
            cur = cur / part
            if os.path.islink(cur):
                if not (sys.platform == "darwin" and cur in _DARWIN_OS_ROOT_SYMLINKS):
                    raise ValueError(f"{label} parent directory must not be a symlink: {cur}")
        parts = raw_p.parts

    for idx, part in enumerate(parts):
        if part in ("", "."):
            continue
        is_last = idx == len(parts) - 1
        cur = cur / part
        if part == "..":
            cur = Path(os.path.normpath(os.fspath(cur)))
            continue
        if os.path.islink(cur):
            if not is_last and sys.platform == "darwin" and cur in _DARWIN_OS_ROOT_SYMLINKS:
                continue
            if is_last:
                raise ValueError(f"{label} must not be a symlink: {cur}")
            raise ValueError(f"{label} parent directory must not be a symlink: {cur}")

    abs_path = Path(os.path.abspath(raw_text))
    if os.path.islink(abs_path):
        raise ValueError(f"{label} must not be a symlink: {abs_path}")
    return abs_path


def _assert_writable_sqlite_target(db_path: Path) -> None:
    """Fail closed on read-only (e.g. 0400) SQLite target/sidecar/parent without chmod escalation."""
    parent = db_path.parent
    parent_st = parent.lstat()
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        raise PermissionError(f"SQLite parent directory is not a writable directory: {parent.name}")
    if not (parent_st.st_mode & stat.S_IWUSR) or not os.access(parent, os.W_OK | os.X_OK):
        raise PermissionError(f"SQLite parent directory is read-only: {parent.name}")

    for candidate, required in (
        (db_path, True),
        *((Path(f"{db_path}{suffix}"), False) for suffix in _SQLITE_SIDECAR_SUFFIXES),
    ):
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            if required:
                raise FileNotFoundError(f"SQLite target missing: {candidate}") from None
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"SQLite artifact must be a regular file: {candidate.name}")
        if not (st.st_mode & stat.S_IWUSR) or not os.access(candidate, os.W_OK):
            raise PermissionError(
                f"read-only SQLite target refused without chmod escalation: {candidate.name}"
            )


def _extract_inbox_account_label(payload: Mapping[str, Any]) -> str:
    execution = payload.get("execution_input")
    execution = execution if isinstance(execution, Mapping) else payload
    account_ref = execution.get("broker_account_ref")
    account_ref = account_ref if isinstance(account_ref, Mapping) else {}
    source_ctx = payload.get("_trade_intake_source")
    source_ctx = source_ctx if isinstance(source_ctx, Mapping) else {}
    return str(
        account_ref.get("account_label")
        or payload.get("internal_account")
        or source_ctx.get("account")
        or payload.get("account")
        or ""
    ).strip().lower()


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


class _JsonObjectPairs:
    """Lossless JSON object representation retaining duplicate keys for reference scanning."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self.pairs = pairs


_BOM_DECODERS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
    (codecs.BOM_UTF8, "utf-8"),
)


def _cell_value_to_candidate_texts(value: Any) -> tuple[str, ...]:
    """Extract deduplicated candidate text decodings for ``str`` or ``BLOB`` cell values.

    Covers all RFC 8259 JSON / Unicode encodings (UTF-8, UTF-8-SIG, UTF-16/LE/BE,
    UTF-32/LE/BE, with or without BOM) via ``json.detect_encoding``, explicit BOM checks,
    NUL-byte heuristic UTF-16/UTF-32 fallbacks, and UTF-8 ``errors="replace"`` fallback.
    """
    if isinstance(value, str):
        if not value:
            return ()
        stripped_bom = value.lstrip("\ufeff")
        if stripped_bom and stripped_bom != value:
            return (value, stripped_bom)
        return (value,)
    if isinstance(value, memoryview):
        raw = value.tobytes()
    elif isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
    else:
        return ()
    if not raw:
        return ()

    candidates: list[str] = []
    seen: set[str] = set()

    def _add(text: str) -> None:
        if not text:
            return
        if text not in seen:
            seen.add(text)
            candidates.append(text)
        no_bom = text.lstrip("\ufeff")
        if no_bom and no_bom not in seen:
            seen.add(no_bom)
            candidates.append(no_bom)

    # 1. RFC 8259 / Python stdlib json.detect_encoding (covers utf-8-sig, utf-16/le/be, utf-32/le/be, utf-8).
    detected = json.detect_encoding(raw)
    try:
        _add(raw.decode(detected))
    except UnicodeDecodeError:
        try:
            _add(raw.decode(detected, errors="surrogatepass"))
        except (UnicodeDecodeError, LookupError):
            _add(raw.decode(detected, errors="replace"))

    # 2. Explicit BOM inspection (longest prefix first: UTF-32 before UTF-16 before UTF-8).
    for bom, enc in _BOM_DECODERS:
        if raw.startswith(bom):
            payload = raw[len(bom) :]
            try:
                _add(payload.decode(enc))
            except UnicodeDecodeError:
                _add(payload.decode(enc, errors="replace"))
            break

    # 3. NUL-byte heuristic for BOM-less or invalid-byte-wrapped UTF-16 / UTF-32 BLOBs.
    if b"\x00" in raw:
        for enc in ("utf-16-le", "utf-16-be"):
            _add(raw.decode(enc, errors="replace"))
        if len(raw) >= 3:
            shifted = raw[1:]
            for enc in ("utf-16-le", "utf-16-be"):
                _add(shifted.decode(enc, errors="replace"))
        if len(raw) >= 4 and b"\x00\x00" in raw:
            for enc in ("utf-32-le", "utf-32-be"):
                _add(raw.decode(enc, errors="replace"))

    # 4. Always retain UTF-8 errors="replace" fallback (e.g. invalid bytes wrapping ASCII IDs).
    _add(raw.decode("utf-8", errors="replace"))
    return tuple(candidates)


def _iter_json_strings(
    obj: Any,
    *,
    max_container_depth: int | None = None,
    max_decode_depth: int | None = None,
    max_nodes: int | None = None,
) -> Iterator[str]:
    """Iteratively extract all JSON object keys and string values (including nested JSON).

    Uses an explicit stack (no Python recursion limit), retains duplicate JSON object keys
    via ``object_pairs_hook``, and raises ``_ReferenceScanLimitError`` fail-closed if any
    safety bound is exceeded — NEVER silently truncates.
    """
    container_cap = (
        _MAX_JSON_CONTAINER_DEPTH
        if max_container_depth is None
        else int(max_container_depth)
    )
    decode_cap = (
        _MAX_JSON_DECODE_DEPTH if max_decode_depth is None else int(max_decode_depth)
    )
    node_cap = _MAX_JSON_NODES_PER_CELL if max_nodes is None else int(max_nodes)

    stack: list[tuple[Any, int, int]] = [(obj, 0, 0)]
    nodes_seen = 0
    while stack:
        current, container_depth, decode_depth = stack.pop()
        nodes_seen += 1
        if nodes_seen > node_cap:
            raise _ReferenceScanLimitError(
                f"json_reference_scan_node_limit_exceeded:{node_cap}"
            )
        if container_depth > container_cap:
            raise _ReferenceScanLimitError(
                f"json_reference_scan_depth_limit_exceeded:{container_cap}"
            )
        if decode_depth > decode_cap:
            raise _ReferenceScanLimitError(
                f"json_reference_scan_nested_decode_limit_exceeded:{decode_cap}"
            )
        if isinstance(current, str):
            yield current
            stripped = current.strip()
            if stripped and (stripped[0] in '{["' or "\\u" in stripped):
                try:
                    nested = json.loads(current, object_pairs_hook=_JsonObjectPairs)
                except RecursionError as exc:
                    raise _ReferenceScanLimitError(
                        "json_reference_scan_parser_recursion_limit_exceeded"
                    ) from exc
                except (ValueError, TypeError):
                    if "\\u" in current:
                        decoded = _UNICODE_ESCAPE_RE.sub(
                            lambda match: chr(int(match.group(1), 16)),
                            current,
                        )
                        if decoded != current:
                            yield decoded
                else:
                    if nested != current:
                        stack.append((nested, 0, decode_depth + 1))
        elif isinstance(current, _JsonObjectPairs):
            next_depth = container_depth + 1
            for key, value in current.pairs:
                stack.append((value, next_depth, decode_depth))
                if isinstance(key, str):
                    stack.append((key, next_depth, decode_depth))
        elif isinstance(current, Mapping):
            next_depth = container_depth + 1
            for key, value in current.items():
                stack.append((value, next_depth, decode_depth))
                if isinstance(key, str):
                    stack.append((key, next_depth, decode_depth))
        elif isinstance(current, (list, tuple)):
            next_depth = container_depth + 1
            for item in current:
                stack.append((item, next_depth, decode_depth))


def _iter_semantic_strings(
    raw_text: str,
    *,
    max_container_depth: int | None = None,
    max_decode_depth: int | None = None,
    max_nodes: int | None = None,
) -> Iterator[str]:
    """Yield raw text plus all iteratively decoded JSON keys/string values (unescaping \\uXXXX)."""
    yield raw_text
    stripped = raw_text.strip()
    if not stripped:
        return
    if stripped[0] in '{["' or "\\u" in stripped:
        try:
            parsed = json.loads(raw_text, object_pairs_hook=_JsonObjectPairs)
        except RecursionError as exc:
            raise _ReferenceScanLimitError(
                "json_reference_scan_parser_recursion_limit_exceeded"
            ) from exc
        except (ValueError, TypeError):
            if "\\u" in raw_text:
                decoded = _UNICODE_ESCAPE_RE.sub(
                    lambda match: chr(int(match.group(1), 16)),
                    raw_text,
                )
                if decoded != raw_text:
                    yield decoded
            return
        yield from _iter_json_strings(
            parsed,
            max_container_depth=max_container_depth,
            max_decode_depth=max_decode_depth,
            max_nodes=max_nodes,
        )


def _scan_text_references(
    conn: sqlite3.Connection,
    *,
    db_label: str,
    exclude_tables: set[str],
    target_evidence_ids: set[str],
    target_payload_hashes: set[str],
    target_inbox_ids: set[str] | None = None,
    inbox_id_exclude_columns: set[tuple[str, str]] | None = None,
    allow_evidence_set_ref_only_tables: set[str] | None = None,
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    inbox_id_targets = set(target_inbox_ids or ())
    skip_inbox_id_cols = set(inbox_id_exclude_columns or ())
    set_ref_allowed_tables = set(allow_evidence_set_ref_only_tables or ())
    allowed_set_ref_strings = {
        f"{_EVIDENCE_SET_REF_PREFIX}{iid}" for iid in inbox_id_targets
    }
    if not target_evidence_ids and not target_payload_hashes and not inbox_id_targets:
        return conflicts
    custom_evidence_ids = sorted(
        eid for eid in target_evidence_ids if not _SOURCE_EVIDENCE_ID_RE.fullmatch(eid)
    )
    custom_payload_hashes = sorted(
        ph for ph in target_payload_hashes if not _SHA256_HEX_RE.fullmatch(ph)
    )
    custom_inbox_ids = sorted(
        iid for iid in inbox_id_targets if not _SHA256_HEX_RE.fullmatch(iid)
    )
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(substr(name, 1, 7)) != 'sqlite_' ORDER BY name"
        ).fetchall()
    ]
    for table in tables:
        if table in exclude_tables:
            continue
        allow_set_ref = table in set_ref_allowed_tables
        quoted_table = _quote_ident(table)
        cols = [
            str(row[1])
            for row in conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()
        ]
        if not cols:
            continue
        select_cols = ", ".join(_quote_ident(col) for col in cols)
        for row in conn.execute(f"SELECT {select_cols} FROM {quoted_table}").fetchall():
            for col_name, value in zip(cols, row):
                candidate_texts = _cell_value_to_candidate_texts(value)
                if not candidate_texts:
                    continue
                check_inbox_ids = bool(inbox_id_targets) and (table, col_name) not in skip_inbox_id_cols
                try:
                    for text_value in candidate_texts:
                        semantic_iter = _iter_semantic_strings(text_value)
                        for idx, text in enumerate(semantic_iter):
                            is_raw_outer = idx == 0
                            if target_evidence_ids:
                                if text in target_evidence_ids:
                                    conflicts.append(
                                        {
                                            "kind": f"{db_label}_evidence_id_reference",
                                            "table": table,
                                            "column": col_name,
                                            "evidence_id": text,
                                        }
                                    )
                                else:
                                    if "source-evidence:v1:" in text:
                                        for token in sorted(set(_SOURCE_EVIDENCE_ID_RE.findall(text))):
                                            if token in target_evidence_ids:
                                                conflicts.append(
                                                    {
                                                        "kind": f"{db_label}_evidence_id_reference",
                                                        "table": table,
                                                        "column": col_name,
                                                        "evidence_id": token,
                                                    }
                                                )
                                    for custom_eid in custom_evidence_ids:
                                        if custom_eid in text:
                                            conflicts.append(
                                                {
                                                    "kind": f"{db_label}_evidence_id_reference",
                                                    "table": table,
                                                    "column": col_name,
                                                    "evidence_id": custom_eid,
                                                }
                                            )
                            if target_payload_hashes:
                                if text in target_payload_hashes:
                                    conflicts.append(
                                        {
                                            "kind": f"{db_label}_payload_hash_reference",
                                            "table": table,
                                            "column": col_name,
                                            "payload_hash": text,
                                        }
                                    )
                                else:
                                    if len(text) >= 64:
                                        for token in sorted(set(_SHA256_HEX_RE.findall(text))):
                                            if token in target_payload_hashes:
                                                conflicts.append(
                                                    {
                                                        "kind": f"{db_label}_payload_hash_reference",
                                                        "table": table,
                                                        "column": col_name,
                                                        "payload_hash": token,
                                                    }
                                                )
                                    for custom_ph in custom_payload_hashes:
                                        if custom_ph in text:
                                            conflicts.append(
                                                {
                                                    "kind": f"{db_label}_payload_hash_reference",
                                                    "table": table,
                                                    "column": col_name,
                                                    "payload_hash": custom_ph,
                                                }
                                            )
                            if check_inbox_ids:
                                # On normal trade_events / trade_inbox payload_json, a legitimate
                                # set-level evidence_ref ("trade-inbox-evidence-set:v1:<inbox_id>")
                                # refers to the preserved evidence set, not a deleted duplicate row.
                                if allow_set_ref and text in allowed_set_ref_strings:
                                    continue
                                scan_text = text
                                if allow_set_ref and is_raw_outer and _EVIDENCE_SET_REF_PREFIX in scan_text:
                                    for set_ref in allowed_set_ref_strings:
                                        scan_text = scan_text.replace(set_ref, "")
                                if scan_text in inbox_id_targets:
                                    conflicts.append(
                                        {
                                            "kind": f"{db_label}_inbox_id_reference",
                                            "table": table,
                                            "column": col_name,
                                            "inbox_id": scan_text,
                                        }
                                    )
                                else:
                                    if len(scan_text) >= 64:
                                        for token in sorted(set(_SHA256_HEX_RE.findall(scan_text))):
                                            if token in inbox_id_targets:
                                                conflicts.append(
                                                    {
                                                        "kind": f"{db_label}_inbox_id_reference",
                                                        "table": table,
                                                        "column": col_name,
                                                        "inbox_id": token,
                                                    }
                                                )
                                    for custom_iid in custom_inbox_ids:
                                        if custom_iid in scan_text:
                                            conflicts.append(
                                                {
                                                    "kind": f"{db_label}_inbox_id_reference",
                                                    "table": table,
                                                    "column": col_name,
                                                    "inbox_id": custom_iid,
                                                }
                                            )
                except _ReferenceScanLimitError as exc:
                    conflicts.append(
                        {
                            "kind": f"{db_label}_reference_scan_limit_exceeded",
                            "table": table,
                            "column": col_name,
                            "reason": str(exc),
                        }
                    )
    return conflicts


def _detect_reference_conflicts(
    *,
    inbox_conn: sqlite3.Connection,
    ledger_conn: sqlite3.Connection,
    inbox_account_by_id: dict[str, str],
    inbox_broker_key_by_id: dict[str, str],
    redundant_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not redundant_rows:
        return []

    conflicts: list[dict[str, Any]] = []
    redundant_inbox_ids = {str(r["inbox_id"]) for r in redundant_rows}
    redundant_evidence_ids = {
        str(r["evidence_id"])
        for r in redundant_rows
        if str(r.get("evidence_id") or "").strip()
    }
    redundant_payload_hashes = {
        str(r["payload_hash"])
        for r in redundant_rows
        if str(r.get("payload_hash") or "").strip()
    }

    # 1. SQLite foreign-key references to trade_inbox_evidence inside inbox DB.
    inbox_tables = [
        str(row[0])
        for row in inbox_conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(substr(name, 1, 7)) != 'sqlite_' ORDER BY name"
        ).fetchall()
    ]
    for table in inbox_tables:
        for fk in inbox_conn.execute(
            f"PRAGMA foreign_key_list({_quote_ident(table)})"
        ).fetchall():
            if str(fk[2] or "").strip().lower() == "trade_inbox_evidence":
                conflicts.append(
                    {
                        "kind": "inbox_foreign_key_reference",
                        "table": table,
                        "referenced_table": "trade_inbox_evidence",
                    }
                )

    # 2. Direct & JSON-escaped evidence_id / payload_hash / inbox_id references in other inbox tables.
    conflicts.extend(
        _scan_text_references(
            inbox_conn,
            db_label="inbox",
            exclude_tables={"trade_inbox_evidence"},
            target_evidence_ids=redundant_evidence_ids,
            target_payload_hashes=redundant_payload_hashes,
            target_inbox_ids=redundant_inbox_ids,
            inbox_id_exclude_columns={("trade_inbox", "inbox_id")},
            allow_evidence_set_ref_only_tables={"trade_inbox"},
        )
    )

    # 3. Ledger manual_repair events (both direct inbox_id references and account-level
    #    evidence_fingerprint coupling, since source_constraints hashes all evidence rows
    #    belonging to an account into evidence_fingerprint).
    manual_repair_accounts: set[str] = set()
    manual_repair_events_by_account: dict[str, list[str]] = {}
    related_keys_by_account: dict[str, set[str]] = {}
    trade_event_rows = ledger_conn.execute(
        "SELECT event_id, account, event_json FROM trade_events ORDER BY event_id"
    ).fetchall()
    for row in trade_event_rows:
        event_id = str(row["event_id"] or "")
        event_json = str(row["event_json"] or "")
        if not event_json:
            continue
        event = json.loads(event_json)
        if not isinstance(event, Mapping):
            raise ValueError(f"invalid trade_events JSON object for event_id={event_id}")
        event_account = str(row["account"] or event.get("account") or "").strip().lower()
        if event_account:
            keys = structured_deal_keys_from_ledger_event(dict(event))
            if keys:
                related_keys_by_account.setdefault(event_account, set()).update(keys)
        raw = event.get("raw_payload")
        raw_map = raw if isinstance(raw, Mapping) else {}
        is_manual_repair = (
            raw_map.get("mode") == "manual_repair"
            or "resolved_trade_source_evidence" in raw_map
        )
        if is_manual_repair:
            direct_hit_set: set[str] = set()
            resolution = raw_map.get("resolved_trade_source_evidence")
            if isinstance(resolution, Mapping):
                res_inbox_ids = {
                    str(value)
                    for value in (resolution.get("inbox_ids") or [])
                    if str(value or "").strip()
                }
                direct_hit_set.update(res_inbox_ids & redundant_inbox_ids)
            try:
                for text in _iter_json_strings(raw_map):
                    if text in redundant_inbox_ids:
                        direct_hit_set.add(text)
                    elif len(text) >= 64:
                        for token in _SHA256_HEX_RE.findall(text):
                            if token in redundant_inbox_ids:
                                direct_hit_set.add(token)
            except _ReferenceScanLimitError as exc:
                conflicts.append(
                    {
                        "kind": "ledger_reference_scan_limit_exceeded",
                        "table": "trade_events",
                        "column": "event_json",
                        "event_id": event_id,
                        "reason": str(exc),
                    }
                )
            direct_hits = sorted(direct_hit_set)
            if direct_hits:
                conflicts.append(
                    {
                        "kind": "manual_repair_inbox_id_reference",
                        "event_id": event_id,
                        "account": event_account,
                        "inbox_ids": direct_hits,
                    }
                )
            if event_account:
                manual_repair_accounts.add(event_account)
                manual_repair_events_by_account.setdefault(event_account, []).append(
                    event_id
                )
            else:
                manual_repair_accounts.add("*")
                manual_repair_events_by_account.setdefault("*", []).append(event_id)

    if manual_repair_accounts:
        for inbox_id in sorted(redundant_inbox_ids):
            acct = inbox_account_by_id.get(inbox_id, "")
            bkey = inbox_broker_key_by_id.get(inbox_id, "")
            matched_accounts: list[str] = []
            if "*" in manual_repair_accounts:
                matched_accounts.append("*")
            elif not acct:
                matched_accounts.extend(sorted(manual_repair_accounts))
            else:
                if acct in manual_repair_accounts:
                    matched_accounts.append(acct)
                for mr_acct in sorted(manual_repair_accounts):
                    if (
                        mr_acct not in matched_accounts
                        and bkey
                        and bkey in related_keys_by_account.get(mr_acct, set())
                    ):
                        matched_accounts.append(mr_acct)
            if matched_accounts:
                conflicts.append(
                    {
                        "kind": "manual_repair_evidence_fingerprint_conflict",
                        "inbox_id": inbox_id,
                        "accounts": sorted(set(matched_accounts)),
                        "manual_repair_event_ids": sorted(
                            {
                                eid
                                for mr_acct in matched_accounts
                                for eid in manual_repair_events_by_account.get(mr_acct, [])
                            }
                        ),
                    }
                )

    # 4. Direct & JSON-escaped evidence_id / payload_hash / inbox_id references across all ledger tables.
    conflicts.extend(
        _scan_text_references(
            ledger_conn,
            db_label="ledger",
            exclude_tables=set(),
            target_evidence_ids=redundant_evidence_ids,
            target_payload_hashes=redundant_payload_hashes,
            target_inbox_ids=redundant_inbox_ids,
            allow_evidence_set_ref_only_tables={"trade_events"},
        )
    )

    seen: set[str] = set()
    unique_conflicts: list[dict[str, Any]] = []
    for item in conflicts:
        key = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique_conflicts.append(item)
    unique_conflicts.sort(
        key=lambda item: (
            str(item.get("kind") or ""),
            json.dumps(item, ensure_ascii=False, sort_keys=True),
        )
    )
    return unique_conflicts


def _validate_evidence_row_integrity(
    *,
    inbox_id: str,
    source: str,
    stored_payload_hash: str,
    raw_payload_json: str,
    received_at_ms: Any,
    evidence_id: str | None,
    evidence_json: str | None,
    has_evidence_id_col: bool,
    has_evidence_json_col: bool,
) -> str:
    """Validate row JSON, payload_hash match (raw or canonical), and full source_evidence.v1 envelope.

    Enforced on ALL sources (both ``backfill`` and non-``backfill`` such as ``push``, ``lookup``,
    ``file``, ``manual_evidence_repair``) both before deletion and on post-VACUUM readback.
    """
    if (
        isinstance(received_at_ms, bool)
        or not isinstance(received_at_ms, int)
        or received_at_ms < 0
    ):
        raise ValueError(
            f"trade_inbox_evidence received_at_ms invalid for inbox_id={inbox_id} source={source}"
        )
    try:
        parsed_payload = json.loads(raw_payload_json)
    except (ValueError, TypeError) as exc:
        raise ValueError(
            f"corrupt trade_inbox_evidence payload_json for inbox_id={inbox_id} source={source}"
        ) from exc
    if not isinstance(parsed_payload, Mapping):
        raise ValueError(
            f"trade_inbox_evidence payload_json must be a JSON object for inbox_id={inbox_id} source={source}"
        )

    raw_hash = hashlib.sha256(raw_payload_json.encode("utf-8")).hexdigest()
    canonical_hash = canonical_trade_evidence_payload_hash(parsed_payload)
    stored_hash_norm = str(stored_payload_hash or "").strip().lower()
    if stored_hash_norm not in {raw_hash, canonical_hash}:
        raise ValueError(
            f"trade_inbox_evidence payload_hash integrity mismatch for inbox_id={inbox_id} source={source}"
        )

    if has_evidence_json_col:
        ev_id_col = str(evidence_id or "").strip()
        if has_evidence_id_col and not ev_id_col:
            raise ValueError(
                f"missing trade_inbox_evidence evidence_id for inbox_id={inbox_id} source={source}"
            )
        if evidence_json is None or not str(evidence_json).strip():
            raise ValueError(
                f"missing trade_inbox_evidence evidence_json for inbox_id={inbox_id} source={source}"
            )
        try:
            parsed_ev = json.loads(str(evidence_json))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"corrupt trade_inbox_evidence evidence_json for inbox_id={inbox_id} source={source}"
            ) from exc
        if not isinstance(parsed_ev, Mapping):
            raise ValueError(
                f"trade_inbox_evidence evidence_json must be a JSON object for inbox_id={inbox_id} source={source}"
            )
        if str(parsed_ev.get("schema_version") or "").strip() != SOURCE_EVIDENCE_VERSION:
            raise ValueError(
                f"trade_inbox_evidence envelope schema_version invalid for inbox_id={inbox_id} source={source}"
            )
        ev_id_in_env = str(parsed_ev.get("evidence_id") or "").strip()
        if not ev_id_in_env:
            raise ValueError(
                f"trade_inbox_evidence envelope missing evidence_id for inbox_id={inbox_id} source={source}"
            )
        if ev_id_col and ev_id_in_env != ev_id_col:
            raise ValueError(
                f"trade_inbox_evidence evidence_id mismatch in envelope for inbox_id={inbox_id} source={source}"
            )
        if str(parsed_ev.get("raw_payload_ref") or "").strip() != ev_id_in_env:
            raise ValueError(
                f"trade_inbox_evidence raw_payload_ref mismatch in envelope for inbox_id={inbox_id} source={source}"
            )
        digest_in_env = str(parsed_ev.get("content_digest") or "").strip().lower()
        if not digest_in_env or digest_in_env != stored_hash_norm:
            raise ValueError(
                f"trade_inbox_evidence content_digest mismatch in envelope for inbox_id={inbox_id} source={source}"
            )
        source_in_env = str(parsed_ev.get("source") or "").strip().lower()
        if not source_in_env or source_in_env != source.strip().lower():
            raise ValueError(
                f"trade_inbox_evidence source mismatch in envelope for inbox_id={inbox_id} source={source}"
            )
        ev_set_ref = parsed_ev.get("evidence_set_ref")
        expected_set_ref = f"{_EVIDENCE_SET_REF_PREFIX}{inbox_id}"
        if ev_set_ref is not None and str(ev_set_ref).strip() != expected_set_ref:
            raise ValueError(
                f"trade_inbox_evidence evidence_set_ref mismatch for inbox_id={inbox_id} source={source}"
            )
        env_received = parsed_ev.get("received_at_ms")
        if isinstance(env_received, bool) or not isinstance(env_received, int) or env_received <= 0:
            raise ValueError(
                f"trade_inbox_evidence envelope received_at_ms invalid for inbox_id={inbox_id} source={source}"
            )
        if env_received != received_at_ms:
            raise ValueError(
                f"trade_inbox_evidence envelope received_at_ms mismatch for inbox_id={inbox_id} source={source}"
            )
        try:
            recomputed = build_source_evidence(
                source=source_in_env,
                source_id=str(parsed_ev.get("source_id") or ""),
                account=parsed_ev.get("account"),
                data_type=str(parsed_ev.get("data_type") or ""),
                source_record_identity=str(parsed_ev.get("source_record_identity") or ""),
                payload_version=str(parsed_ev.get("payload_version") or ""),
                content_digest=digest_in_env,
                received_at_ms=env_received,
                original_time=parsed_ev.get("original_time"),
                source_timezone=parsed_ev.get("source_timezone"),
                adapter_version=str(parsed_ev.get("adapter_version") or ""),
            )
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"trade_inbox_evidence envelope fields invalid for inbox_id={inbox_id} source={source}: {exc}"
            ) from exc
        if recomputed["evidence_id"] != ev_id_in_env:
            raise ValueError(
                f"trade_inbox_evidence envelope identity digest mismatch for inbox_id={inbox_id} source={source}"
            )
    return canonical_hash


def _analyze_compaction_once(
    *,
    inbox_path: Path,
    ledger_path: Path,
    joint_before: tuple[Any, Any],
) -> dict[str, Any]:
    with (
        open_zero_mutation_sqlite_readonly(
            inbox_path, allow_in_place_active_wal=False, timeout=30.0
        ) as inbox_conn,
        open_zero_mutation_sqlite_readonly(
            ledger_path, allow_in_place_active_wal=False, timeout=30.0
        ) as ledger_conn,
    ):
        # Prove BOTH live DBs (plus all sidecars) stayed unchanged across the joint dual-DB copy window.
        if _joint_db_stat_sig(inbox_path, ledger_path) != joint_before:
            raise _JointSnapshotDriftError("dual-DB stat signature changed during snapshot capture")

        _assert_quick_check_ok(inbox_conn, label="trade_inbox")
        _assert_quick_check_ok(ledger_conn, label="ledger")

        inbox_tables = {
            str(row[0])
            for row in inbox_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not {"trade_inbox", "trade_inbox_evidence"}.issubset(inbox_tables):
            raise ValueError("trade_inbox schema incomplete; cannot compact")
        ledger_tables = {
            str(row[0])
            for row in ledger_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "trade_events" not in ledger_tables:
            raise ValueError("ledger trade_events table missing; cannot verify references")

        ev_cols = {
            str(row["name"])
            for row in inbox_conn.execute("PRAGMA table_info(trade_inbox_evidence)").fetchall()
        }
        has_evidence_id = "evidence_id" in ev_cols
        has_evidence_json = "evidence_json" in ev_cols

        inbox_account_by_id: dict[str, str] = {}
        inbox_broker_key_by_id: dict[str, str] = {}
        for row in inbox_conn.execute(
            "SELECT inbox_id, broker_deal_key, payload_json FROM trade_inbox ORDER BY inbox_id"
        ).fetchall():
            iid = str(row["inbox_id"])
            payload = json.loads(str(row["payload_json"]))
            if not isinstance(payload, Mapping):
                raise ValueError(f"invalid trade_inbox payload_json for inbox_id={iid}")
            inbox_account_by_id[iid] = _extract_inbox_account_label(payload)
            inbox_broker_key_by_id[iid] = str(row["broker_deal_key"] or "")

        ev_id_expr = "evidence_id" if has_evidence_id else "NULL AS evidence_id"
        ev_json_expr = "evidence_json" if has_evidence_json else "NULL AS evidence_json"
        all_rows = inbox_conn.execute(
            f"SELECT rowid, inbox_id, source, payload_hash, payload_json, received_at_ms, "
            f"{ev_id_expr}, {ev_json_expr} "
            "FROM trade_inbox_evidence ORDER BY inbox_id ASC, source ASC, received_at_ms ASC, rowid ASC"
        ).fetchall()

        source_dist: Counter[str] = Counter()
        backfill_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        backfill_hashes_by_inbox: dict[str, set[str]] = {}
        non_backfill_preserved = 0

        for row in all_rows:
            source = str(row["source"])
            source_dist[source] += 1
            iid = str(row["inbox_id"])
            raw_json = str(row["payload_json"])
            stored_hash = str(row["payload_hash"])
            raw_received_ms = row["received_at_ms"]
            canonical_hash = _validate_evidence_row_integrity(
                inbox_id=iid,
                source=source,
                stored_payload_hash=stored_hash,
                raw_payload_json=raw_json,
                received_at_ms=raw_received_ms,
                evidence_id=row["evidence_id"],
                evidence_json=row["evidence_json"],
                has_evidence_id_col=has_evidence_id,
                has_evidence_json_col=has_evidence_json,
            )
            received_ms = int(raw_received_ms)
            if source != "backfill":
                non_backfill_preserved += 1
                continue
            backfill_hashes_by_inbox.setdefault(iid, set()).add(canonical_hash)
            backfill_groups.setdefault((iid, canonical_hash), []).append(
                {
                    "rowid": int(row["rowid"]),
                    "inbox_id": iid,
                    "source": source,
                    "payload_hash": stored_hash,
                    "canonical_payload_hash": canonical_hash,
                    "received_at_ms": received_ms,
                    "evidence_id": str(row["evidence_id"] or ""),
                }
            )

        backfill_kept_rows = 0
        redundant_rows: list[dict[str, Any]] = []
        for (_iid, _chash), group in sorted(backfill_groups.items()):
            ordered = sorted(group, key=lambda item: (item["received_at_ms"], item["rowid"]))
            backfill_kept_rows += 1
            redundant_rows.extend(ordered[1:])

        reference_conflicts = _detect_reference_conflicts(
            inbox_conn=inbox_conn,
            ledger_conn=ledger_conn,
            inbox_account_by_id=inbox_account_by_id,
            inbox_broker_key_by_id=inbox_broker_key_by_id,
            redundant_rows=redundant_rows,
        )

    if _joint_db_stat_sig(inbox_path, ledger_path) != joint_before:
        raise _JointSnapshotDriftError("dual-DB stat signature changed before analysis completed")

    heterogeneous_backfill_inbox_count = sum(
        1 for hashes in backfill_hashes_by_inbox.values() if len(hashes) > 1
    )
    return {
        "total_evidence_rows_before": len(all_rows),
        "source_distribution_before": dict(sorted(source_dist.items())),
        "backfill_group_count": len(backfill_groups),
        "backfill_kept_rows": backfill_kept_rows,
        "backfill_redundant_rows": len(redundant_rows),
        "non_backfill_preserved_rows": non_backfill_preserved,
        "heterogeneous_backfill_inbox_count": heterogeneous_backfill_inbox_count,
        "redundant_rows": redundant_rows,
        "reference_conflicts": reference_conflicts,
    }


def _analyze_compaction(
    *,
    inbox_path: Path,
    ledger_path: Path,
) -> dict[str, Any]:
    """Analyze compaction under a joint Inbox + Ledger stat seqlock (fail-closed on TOCTOU drift)."""
    last_drift: Exception | None = None
    for _attempt in range(_MAX_JOINT_SNAPSHOT_ATTEMPTS):
        joint_before = _joint_db_stat_sig(inbox_path, ledger_path)
        try:
            return _analyze_compaction_once(
                inbox_path=inbox_path,
                ledger_path=ledger_path,
                joint_before=joint_before,
            )
        except _JointSnapshotDriftError as exc:
            last_drift = exc
            continue
        except sqlite3.OperationalError as exc:
            if "sqlite_source_mutated_during_readonly_" in str(exc):
                last_drift = exc
                continue
            raise
    raise RuntimeError(
        f"compaction_joint_snapshot_unstable: inbox or ledger mutated across {_MAX_JOINT_SNAPSHOT_ATTEMPTS} "
        f"dual-DB read-only sampling attempts ({last_drift})"
    )


def _resolve_and_validate_backup_target(
    inbox_path: Path,
    ledger_path: Path,
    *,
    backup_path: str | Path | None = None,
) -> Path:
    if backup_path is not None:
        target = _validate_no_symlink_components(backup_path, label="backup_path")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = _validate_no_symlink_components(
            inbox_path.with_name(
                f"{inbox_path.name}.bak.{stamp}.{secrets.token_hex(4)}.sqlite3"
            ),
            label="backup_path",
        )
    if not target.parent.is_dir():
        raise ValueError(f"backup parent directory must exist: {target.parent}")

    target_parent = target.parent.resolve()
    canonical_target = target_parent / target.name
    target_family_names = (
        target.name,
        *(f"{target.name}{suffix}" for suffix in _SQLITE_SIDECAR_SUFFIXES),
    )
    target_family_folds = {
        fold for name in target_family_names for fold in _name_fold_keys(name)
    }

    # 1. Forbid collisions (including case-insensitive & Unicode NFC/NFD aliases such as
    #    <Inbox>-JOURNAL) with live inbox/ledger DB files or ANY of their SQLite sidecars.
    for live_db in (inbox_path.resolve(), ledger_path.resolve()):
        if not _same_directory(target_parent, live_db.parent):
            continue
        live_family_names = (
            live_db.name,
            *(f"{live_db.name}{suffix}" for suffix in _SQLITE_SIDECAR_SUFFIXES),
        )
        live_family_folds = {
            fold for name in live_family_names for fold in _name_fold_keys(name)
        }
        if target_family_folds & live_family_folds:
            raise ValueError(
                f"backup_path must not collide with live SQLite database or sidecar files "
                f"(including case/Unicode aliases): {target.name}"
            )

    # 2. Forbid pre-existing target OR ANY pre-existing target sidecar sentinel
    #    (<bak>, <bak>-journal, <bak>-wal, <bak>-shm), checked via os.scandir + casefold().
    for candidate_name in target_family_names:
        if os.path.lexists(target_parent / candidate_name):
            raise ValueError(
                f"backup target or sidecar sentinel already exists: {candidate_name}"
            )
    with os.scandir(target_parent) as entries:
        for entry in entries:
            if _name_fold_keys(entry.name) & target_family_folds:
                raise ValueError(
                    f"backup target or sidecar sentinel already exists (case/Unicode alias): {entry.name}"
                )

    return canonical_target


def _create_verified_sqlite_backup(
    inbox_path: Path,
    ledger_path: Path,
    *,
    backup_path: str | Path | None = None,
) -> dict[str, Any]:
    target = _resolve_and_validate_backup_target(
        inbox_path,
        ledger_path,
        backup_path=backup_path,
    )
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    fd = os.open(target, flags, PRIVATE_FILE_MODE)
    os.close(fd)
    try:
        with (
            closing(_connect(inbox_path)) as src_conn,
            closing(sqlite3.connect(str(target), timeout=30)) as dst_conn,
        ):
            src_conn.execute("PRAGMA query_only=ON")
            src_conn.backup(dst_conn)
            quick_check = _assert_quick_check_ok(dst_conn, label="backup")
        os.chmod(target, PRIVATE_FILE_MODE, follow_symlinks=False)
        with target.open("rb") as fh:
            os.fsync(fh.fileno())
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        dir_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return {
            "path": str(target),
            "sha256": digest,
            "bytes": int(target.stat().st_size),
            "quick_check": quick_check,
        }
    except BaseException:
        target.unlink(missing_ok=True)
        for suffix in _SQLITE_SIDECAR_SUFFIXES:
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        raise


def _verify_backup_post_compact(
    backup_info: Mapping[str, Any],
    *,
    expected_row_count: int,
) -> dict[str, Any]:
    backup_file = Path(str(backup_info["path"]))
    if not os.path.lexists(backup_file) or os.path.islink(backup_file) or not backup_file.is_file():
        raise RuntimeError(f"verified backup disappeared after compaction: {backup_file}")
    size = int(backup_file.stat().st_size)
    if size <= 0:
        raise RuntimeError(f"verified backup is empty after compaction: {backup_file}")
    with backup_file.open("rb") as fh:
        digest = hashlib.file_digest(fh, "sha256").hexdigest()
    if digest != str(backup_info["sha256"]):
        raise RuntimeError(f"verified backup sha256 changed after compaction: {backup_file}")
    with open_zero_mutation_sqlite_readonly(
        backup_file, allow_in_place_active_wal=False, timeout=30.0
    ) as bconn:
        _assert_quick_check_ok(bconn, label="post_compact_backup")
        row_count = int(
            bconn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
        )
    if row_count != expected_row_count:
        raise RuntimeError(
            f"verified backup row count mismatch: expected={expected_row_count} actual={row_count}"
        )
    return {
        **dict(backup_info),
        "verified_after_compact": True,
        "evidence_row_count": row_count,
    }


def _verify_post_vacuum_rows_readable(conn: sqlite3.Connection) -> None:
    cols = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(trade_inbox_evidence)").fetchall()
    }
    has_evidence_id = "evidence_id" in cols
    has_evidence_json = "evidence_json" in cols
    ev_id_expr = "evidence_id" if has_evidence_id else "NULL AS evidence_id"
    ev_json_expr = "evidence_json" if has_evidence_json else "NULL AS evidence_json"
    for row in conn.execute(
        f"SELECT inbox_id, source, payload_hash, payload_json, received_at_ms, "
        f"{ev_id_expr}, {ev_json_expr} FROM trade_inbox_evidence"
    ).fetchall():
        try:
            _validate_evidence_row_integrity(
                inbox_id=str(row["inbox_id"]),
                source=str(row["source"]),
                stored_payload_hash=str(row["payload_hash"]),
                raw_payload_json=str(row["payload_json"]),
                received_at_ms=row["received_at_ms"],
                evidence_id=row["evidence_id"],
                evidence_json=row["evidence_json"],
                has_evidence_id_col=has_evidence_id,
                has_evidence_json_col=has_evidence_json,
            )
        except ValueError as exc:
            raise RuntimeError(f"post-VACUUM readback integrity failed: {exc}") from exc


@contextmanager
def _acquire_ledger_writer_lock(ledger_path: Path) -> Iterator[None]:
    """Acquire the canonical ledger/inbox writer lock without opening or initializing the ledger DB."""
    with exclusive_private_file_lock(Path(f"{private_path(ledger_path)}.writer.lock")):
        yield


def compact_trade_inbox_evidence(
    *,
    ledger_sqlite_path: str | Path,
    inbox_path: str | Path | None = None,
    apply: bool = False,
    confirm: bool = False,
    backup_path: str | Path | None = None,
) -> dict[str, Any]:
    """Preview or safely compact redundant ``source='backfill'`` rows in ``trade_inbox_evidence``."""
    if confirm and not apply:
        raise ValueError("--confirm requires --apply")
    if apply and not confirm:
        raise ValueError("trade inbox compaction --apply requires explicit --confirm")

    ledger_checked = _validate_no_symlink_components(
        ledger_sqlite_path, label="ledger_sqlite_path"
    )
    ledger_path = ledger_checked.resolve()
    if not ledger_path.is_file():
        raise FileNotFoundError(f"ledger sqlite database missing: {ledger_path}")
    validate_private_sqlite_target(ledger_path)

    requested_inbox = (
        _validate_no_symlink_components(inbox_path, label="inbox_path").resolve()
        if inbox_path is not None
        else ledger_path.with_name(ledger_path.name + ".trade_intake_inbox.sqlite3")
    )
    resolved_inbox = resolve_execution_inbox_path(
        SimpleNamespace(db_path=ledger_path),
        requested_inbox,
    )
    _validate_no_symlink_components(resolved_inbox, label="inbox_path")
    resolved_inbox = resolved_inbox.resolve()
    if not resolved_inbox.is_file():
        raise FileNotFoundError(f"trade inbox sqlite database missing: {resolved_inbox}")
    validate_private_sqlite_target(resolved_inbox)

    if apply:
        _assert_writable_sqlite_target(resolved_inbox)
        validate_position_ledger_schema_readonly(ledger_path)

    lock_ctx = (
        _acquire_ledger_writer_lock(ledger_path)
        if apply
        else nullcontext()
    )

    # Hoist all post-commit state OUTSIDE ``with lock_ctx:`` and every connection close so that
    # once ``conn.commit()`` succeeds (``delete_committed = True``), ANY exception — including
    # ``conn.close()``, ``VACUUM``, post-readback, backup verification, storage stats, or
    # ``writer_lock.__exit__()`` — is caught and honestly reported with ``write_applied=True``.
    before_storage: dict[str, int] | None = None
    base_report: dict[str, Any] | None = None
    backup_info: dict[str, Any] | None = None
    verified_backup: dict[str, Any] | None = None
    expected_remaining: int | None = None
    deleted = 0
    delete_committed = False
    stage = "pre_commit"
    final_result: dict[str, Any] | None = None

    try:
        with lock_ctx:
            before_storage = _sqlite_storage_bytes(resolved_inbox)
            analysis = _analyze_compaction(
                inbox_path=resolved_inbox,
                ledger_path=ledger_path,
            )
            redundant_rows: list[dict[str, Any]] = analysis["redundant_rows"]
            conflicts: list[dict[str, Any]] = analysis["reference_conflicts"]
            can_apply = len(conflicts) == 0

            base_report = {
                "schema_version": COMPACTION_SCHEMA_VERSION,
                "mode": "apply" if apply else "dry_run",
                "ledger_path": str(ledger_path),
                "inbox_path": str(resolved_inbox),
                "total_evidence_rows_before": analysis["total_evidence_rows_before"],
                "total_evidence_rows_after": None,
                "source_distribution_before": analysis["source_distribution_before"],
                "source_distribution_after": None,
                "backfill_group_count": analysis["backfill_group_count"],
                "backfill_kept_rows": analysis["backfill_kept_rows"],
                "backfill_redundant_rows": analysis["backfill_redundant_rows"],
                "non_backfill_preserved_rows": analysis["non_backfill_preserved_rows"],
                "heterogeneous_backfill_inbox_count": analysis["heterogeneous_backfill_inbox_count"],
                "reference_conflict_count": len(conflicts),
                "reference_conflicts": conflicts,
                "can_apply": can_apply,
                "blocked_reason": "reference_conflicts_detected" if conflicts else None,
                "storage_before": before_storage,
                "storage_after": None,
                "bytes_reclaimed": 0,
                "backup": None,
                "post_compact_quick_check": None,
                "deleted_rows": 0,
            }

            if not apply:
                return attach_write_contract(
                    {"ok": True, **base_report},
                    dry_run=True,
                    write_applied=False,
                    rollback_hint="dry-run only; no files were modified",
                )

            if conflicts:
                return attach_write_contract(
                    {"ok": False, **base_report},
                    dry_run=False,
                    write_applied=False,
                    rollback_hint="compaction aborted fail-closed due to reference conflicts; no files were modified",
                )

            if not redundant_rows:
                return attach_write_contract(
                    {
                        "ok": True,
                        **base_report,
                        "total_evidence_rows_after": analysis["total_evidence_rows_before"],
                        "source_distribution_after": dict(analysis["source_distribution_before"]),
                        "storage_after": before_storage,
                        "bytes_reclaimed": 0,
                        "post_compact_quick_check": "ok",
                        "reason": "no_redundant_backfill_evidence",
                    },
                    dry_run=False,
                    write_applied=False,
                    rollback_hint="no redundant backfill evidence rows found; no files were modified",
                )

            backup_info = _create_verified_sqlite_backup(
                resolved_inbox,
                ledger_path,
                backup_path=backup_path,
            )

            # Delete ONLY the exact redundant source='backfill' rows under writer guard v2.
            expected_remaining = analysis["total_evidence_rows_before"] - len(redundant_rows)
            stage = "delete_commit"
            conn = _connect(resolved_inbox)
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for item in redundant_rows:
                        cur = conn.execute(
                            """DELETE FROM trade_inbox_evidence
                            WHERE rowid = ? AND inbox_id = ? AND source = 'backfill' AND payload_hash = ?""",
                            (item["rowid"], item["inbox_id"], item["payload_hash"]),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError(
                                f"compaction row mismatch for inbox_id={item['inbox_id']} rowid={item['rowid']}"
                            )
                        deleted += 1
                    remaining = int(
                        conn.execute("SELECT COUNT(*) FROM trade_inbox_evidence").fetchone()[0]
                    )
                    if deleted != len(redundant_rows) or remaining != expected_remaining:
                        raise RuntimeError(
                            f"compaction count invariant failed: deleted={deleted} remaining={remaining}"
                        )
                    conn.commit()
                    delete_committed = True
                    stage = "delete_close"
                except BaseException:
                    if not delete_committed:
                        conn.rollback()
                    raise
            finally:
                conn.close()

            # Post-commit maintenance (VACUUM, WAL checkpoint, readback, close, artifact security,
            # backup verification, post-storage stats, result assembly, and writer_lock release).
            stage = "vacuum"
            wal_checkpoint_busy = False
            vconn = _connect(resolved_inbox)
            try:
                vconn.isolation_level = None
                journal_mode = str(
                    vconn.execute("PRAGMA journal_mode").fetchone()[0] or ""
                ).strip().lower()
                stage = "vacuum"
                vconn.execute("VACUUM")
                if journal_mode == "wal":
                    stage = "wal_checkpoint"
                    cp_row = vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    wal_checkpoint_busy = bool(cp_row and int(cp_row[0] or 0) != 0)
                stage = "post_readback"
                post_quick_check = _assert_quick_check_ok(
                    vconn, label="post_compact_trade_inbox"
                )
                dist_after = {
                    str(row[0]): int(row[1])
                    for row in vconn.execute(
                        "SELECT source, COUNT(*) FROM trade_inbox_evidence GROUP BY source ORDER BY source"
                    ).fetchall()
                }
                total_after = sum(dist_after.values())
                if total_after != expected_remaining:
                    raise RuntimeError(
                        f"post-VACUUM readback count mismatch: expected={expected_remaining} actual={total_after}"
                    )
                _verify_post_vacuum_rows_readable(vconn)
                stage = "post_vacuum_close"
            finally:
                vconn.close()

            stage = "secure_artifacts"
            secure_sqlite_artifacts(resolved_inbox)
            stage = "post_backup_verify"
            verified_backup = _verify_backup_post_compact(
                backup_info,
                expected_row_count=analysis["total_evidence_rows_before"],
            )
            stage = "post_storage_stats"
            after_storage = _sqlite_storage_bytes(resolved_inbox)
            bytes_reclaimed = before_storage["total_bytes"] - after_storage["total_bytes"]

            stage = "result_assembly"
            final_result = attach_write_contract(
                {
                    "ok": True,
                    **base_report,
                    "delete_committed": True,
                    "total_evidence_rows_after": total_after,
                    "source_distribution_after": dist_after,
                    "storage_after": after_storage,
                    "bytes_after": after_storage["total_bytes"],
                    "bytes_reclaimed": bytes_reclaimed,
                    "backup": verified_backup,
                    "post_compact_quick_check": post_quick_check,
                    "wal_checkpoint_busy": wal_checkpoint_busy,
                    "deleted_rows": deleted,
                },
                dry_run=False,
                write_applied=True,
                backup_path=verified_backup["path"],
                rollback_hint=f"stop writers and restore verified backup {verified_backup['path']} to {resolved_inbox}",
            )
            stage = "writer_lock_release"
    except Exception as exc:
        if not delete_committed:
            raise
        after_storage_safe = _try_sqlite_storage_bytes(resolved_inbox)
        bytes_after_safe = (
            after_storage_safe["total_bytes"]
            if after_storage_safe is not None
            else None
        )
        bytes_reclaimed_safe = (
            before_storage["total_bytes"] - after_storage_safe["total_bytes"]
            if (before_storage is not None and after_storage_safe is not None)
            else None
        )
        reported_backup = verified_backup or backup_info
        backup_path_str = (
            str(reported_backup["path"])
            if isinstance(reported_backup, Mapping) and reported_backup.get("path")
            else None
        )
        failure_result = {
            "ok": False,
            **(base_report or {}),
            "delete_committed": True,
            "deleted_rows": deleted,
            "total_evidence_rows_after": expected_remaining,
            "storage_after": after_storage_safe,
            "bytes_after": bytes_after_safe,
            "bytes_reclaimed": bytes_reclaimed_safe,
            "backup": reported_backup,
            "error_stage": stage,
            "error": f"{type(exc).__name__}: {exc}",
            "recovery_steps": [
                f"DELETE already committed ({deleted} rows removed); do NOT assume the inbox is untouched.",
                (
                    f"Verify inbox health with PRAGMA quick_check on {resolved_inbox}, or stop all writers "
                    f"and restore backup {backup_path_str} -> {resolved_inbox}."
                    if backup_path_str
                    else f"Verify inbox health with PRAGMA quick_check on {resolved_inbox}."
                ),
            ],
        }
        return attach_write_contract(
            failure_result,
            dry_run=False,
            write_applied=True,
            backup_path=backup_path_str,
            rollback_hint=(
                f"DELETE already committed; stop writers and restore verified backup "
                f"{backup_path_str} to {resolved_inbox}"
                if backup_path_str
                else f"DELETE already committed on {resolved_inbox}; inspect with PRAGMA quick_check"
            ),
        )

    assert final_result is not None
    return final_result


__all__ = [
    "COMPACTION_SCHEMA_VERSION",
    "compact_trade_inbox_evidence",
]
