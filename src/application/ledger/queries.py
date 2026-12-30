from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import cached_property, partial
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Any, Callable, Iterable, Mapping

from domain.domain.ledger.observation_cutoff import (
    filter_trade_events_for_observation_cutoff,
    resolve_effective_economic_event_times as _resolve_domain_effective_event_times,
)
from domain.domain.lifecycle_allocation import resolve_allocations, validate_stock_settlement_allocation_group
from domain.domain.trade_contract_identity import derive_position_side
from src.application.ledger.event_codec import (
    import_stored_trade_events,
    iter_import_stored_trade_events,
)
from src.application.ledger.source_consumption import build_source_consumption_claim

from src.application.ledger.publisher import (
    project_stored_trade_events_to_position_lots,
)
from src.application.ledger.projection_verify import load_projection_verify_state
from src.application.ledger.void_repair import (
    lifecycle_effective_void_target_event_ids,
)
from src.application.ledger.lifecycle_overlay import (
    resolve_lifecycle_account_rows,
)
from src.application.ledger.repository import (
    TradeEventPaginationUnavailable,
    require_option_positions_event_read_repo,
)
from src.application.ledger.trade_event_pagination import (
    DEFAULT_LIMIT,
    TradeEventPaginationError,
    decode_cursor,
    encode_cursor,
    new_stream_state,
    normalize_event_limit,
    normalize_event_query,
    resolve_continuation_query,
    validate_cursor_state,
)
from src.application.ledger.risk_context import summarize_ledger_shadow_status
from src.application.ledger.views import PositionLotSnapshot, RiskPositionView


@dataclass(frozen=True)
class AssignedStockEventLog:
    events: tuple[dict[str, Any], ...]
    diagnostics: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "events": [dict(item) for item in self.events],
            "diagnostics": [dict(item) for item in self.diagnostics],
        }


def open_position_ledger(
    data_config: Any,
    *,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> Any:
    from src.application.ledger.bootstrap import load_option_positions_repo

    return load_option_positions_repo(
        data_config,
        config_path=config_path,
        runtime_root=runtime_root,
    )


def validate_position_ledger_schema_readonly(ledger_path: str | Path) -> None:
    """Validate that an existing ledger SQLite file matches the final supported schema.

    Strictly read-only: performs zero initialization, zero schema mutation, and
    creates no cold-WAL sidecar files.
    """
    from src.application.ledger.repository import SQLiteOptionPositionsRepository

    SQLiteOptionPositionsRepository(Path(ledger_path), initialize=False)


def open_position_ledger_from_data_config(*, base: Path, data_config: str | Path | None) -> tuple[Path, Any]:
    from src.application.ledger.read_model import resolve_position_repo as _impl

    return _impl(base=base, data_config=data_config)


def open_position_query_ledger_from_data_config(
    *,
    base: Path,
    data_config: str | Path | None,
    cfg: dict[str, Any] | None = None,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> tuple[Path, Any]:
    """Open public position queries without bootstrap or projection recovery."""
    from src.application.ledger.read_only_evidence import open_position_query_repo
    from src.application.ledger.store_resolution import resolve_ledger_store

    resolved = resolve_position_data_config_path(
        base=base, cfg=cfg, data_config=data_config, config_path=config_path,
    )
    store = resolve_ledger_store(resolved, config_path=config_path, runtime_root=runtime_root)
    reader = open_position_query_repo(store.sqlite_path)
    reader.data_config_path = resolved
    reader.ledger_store = store
    return resolved, reader


def open_performance_query_ledger_from_data_config(*, base: Path, data_config: str | Path | None) -> tuple[Path, Any]:
    from src.application.ledger.read_only_evidence import open_performance_query_repo

    resolved = resolve_position_data_config_path(base=base, data_config=data_config)
    sqlite_path = resolve_position_ledger_sqlite_path(base=base, data_config=resolved)
    return resolved, open_performance_query_repo(sqlite_path)


_PERFORMANCE_CACHE_DATABASE_LIMIT = 8
_PERFORMANCE_CACHE_DATABASE_LOCK = Lock()
_PERFORMANCE_CACHE_DATABASES: OrderedDict[Path, tuple[tuple[int, int], object, sqlite3.Connection]] = OrderedDict()


def performance_ledger_cache_token(repo: Any) -> tuple[Any, ...] | None:
    """Identify one observed generation of the canonical performance ledger.

    Other repository implementations have no proven change token.
    """
    from src.application.ledger.read_only_evidence import _ReadOnlyPerformanceQueryRepository

    if type(repo) is not _ReadOnlyPerformanceQueryRepository:
        return None
    path = repo.db_path
    try:
        info = path.stat()
        identity = (info.st_dev, info.st_ino)
        sidecars = []
        for suffix in ("-wal", "-journal"):
            try:
                stat = Path(f"{path}{suffix}").stat()
                sidecars.append((stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                sidecars.append(None)
        with _PERFORMANCE_CACHE_DATABASE_LOCK:
            active = _PERFORMANCE_CACHE_DATABASES.get(path)
            if active is None or active[0] != identity:
                if active is not None:
                    _PERFORMANCE_CACHE_DATABASES.pop(path)[2].close()
                conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
                active = (identity, object(), conn)
                _PERFORMANCE_CACHE_DATABASES[path] = active
                if len(_PERFORMANCE_CACHE_DATABASES) > _PERFORMANCE_CACHE_DATABASE_LIMIT:
                    _PERFORMANCE_CACHE_DATABASES.popitem(last=False)[1][2].close()
            _PERFORMANCE_CACHE_DATABASES.move_to_end(path)
            version = active[2].execute("PRAGMA data_version").fetchone()[0]
        return (path, active[1], version, info.st_ctime_ns, info.st_mtime_ns, info.st_size, *sidecars)
    except (OSError, sqlite3.Error):
        return None


def resolve_position_data_config_path(
    *,
    base: Path,
    cfg: dict[str, Any] | None = None,
    data_config: str | Path | None = None,
    config_path: str | Path | None = None,
) -> Path:
    from src.application.ledger.read_model import resolve_position_data_config_path as _impl

    return _impl(base=base, cfg=cfg, data_config=data_config, config_path=config_path)


def resolve_position_ledger_sqlite_path(
    *,
    base: Path,
    cfg: dict[str, Any] | None = None,
    data_config: str | Path | None = None,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> Path:
    """Resolve the canonical SQLite owner behind a runtime config."""

    from src.application.ledger.store_resolution import resolve_ledger_sqlite_path

    resolved_data_config = resolve_position_data_config_path(
        base=base,
        cfg=cfg,
        data_config=data_config,
        config_path=config_path,
    )
    return resolve_ledger_sqlite_path(
        resolved_data_config,
        runtime_root=runtime_root,
        config_path=config_path,
    )


def open_position_ledger_from_runtime_config(
    *,
    base: Path,
    cfg: dict[str, Any] | None,
    data_config: str | Path | None = None,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> tuple[Path, Any]:
    from src.application.ledger.read_model import resolve_position_repo_from_config as _impl

    resolved_data_config, repo = _impl(
        base=base,
        cfg=cfg,
        data_config=data_config,
        config_path=config_path,
        runtime_root=runtime_root,
    )
    apply_position_ledger_runtime_config(repo, cfg)
    return resolved_data_config, repo


def open_performance_evidence_repository(repo: Any) -> Any:
    from src.application.ledger.read_model import open_performance_evidence_repository as _impl

    return _impl(repo)


def normalize_position_lot_fields(fields: dict[str, Any]) -> dict[str, Any]:
    from src.application.ledger.read_model import canonicalize_position_lot_fields as _impl

    return _impl(fields)


def normalize_position_lot_snapshot(item: dict[str, Any]) -> dict[str, Any]:
    from src.application.ledger.read_model import canonicalize_position_lot_record as _impl

    return _impl(item)


def position_lot_snapshot(item: dict[str, Any]) -> PositionLotSnapshot:
    return PositionLotSnapshot.from_record(normalize_position_lot_snapshot(item))


def attach_event_strategy_metadata(
    records: Any,
    trade_events: Any,
) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import attach_event_strategy_metadata as _impl

    return _impl(records, trade_events)


def list_position_lot_snapshots(repo: Any, *, base: Path | None = None) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import load_position_lot_records as _impl

    return _impl(repo, base=base)


def list_position_lot_sync_snapshots(repo: Any, *, base: Path | None = None) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import load_canonical_position_lot_records as _impl

    return _impl(repo, base=base)


def list_canonical_position_lot_snapshots(repo: Any, *, base: Path | None = None) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import load_canonical_position_lot_records as _impl

    return _impl(repo, base=base)


def list_position_rows(
    repo: Any,
    *,
    broker: str,
    account: str | None = None,
    status: str = "open",
    limit: int = 50,
    expiration_within_days: int | None = None,
    symbol: str | None = None,
    option_type: str | None = None,
    side: str | None = None,
    strike: float | None = None,
    expiration_exact: str | None = None,
    expiration_month: str | None = None,
    expiration_before: str | None = None,
    expiration_after: str | None = None,
    as_of_ms: int | None = None,
) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import list_position_rows as _impl

    return _impl(
        repo,
        broker=broker,
        account=account,
        status=status,
        limit=limit,
        expiration_within_days=expiration_within_days,
        symbol=symbol,
        option_type=option_type,
        side=side,
        strike=strike,
        expiration_exact=expiration_exact,
        expiration_month=expiration_month,
        expiration_before=expiration_before,
        expiration_after=expiration_after,
        as_of_ms=as_of_ms,
    )


def list_open_short_assignment_rows(
    repo: Any,
    *,
    accounts: list[str],
) -> list[dict[str, Any]]:
    from src.application.ledger.read_model import list_open_short_assignment_rows as _impl

    return _impl(repo, accounts=accounts)


def resolve_position_lot_snapshots(*, base: Path, data_config: str | Path | None) -> tuple[Path, Any, list[dict[str, Any]]]:
    from src.application.ledger.read_model import resolve_position_lot_records as _impl

    return _impl(base=base, data_config=data_config)


def position_lot_context_view(
    item: dict[str, Any],
    *,
    as_of_date: Any = None,
) -> dict[str, Any]:
    from src.application.ledger.read_model import build_position_lot_view as _impl

    return _impl(item, as_of_date=as_of_date)


def position_lot_risk_view(
    item: dict[str, Any],
    *,
    as_of_date: Any = None,
) -> RiskPositionView:
    return RiskPositionView.from_view(position_lot_context_view(item, as_of_date=as_of_date))


def format_position_money(value: float | int | None, currency: str) -> str:
    from src.application.ledger.read_model import format_position_money as _impl

    return _impl(value, currency)


def format_position_cash_secured(value: Any, currency: str) -> str:
    from src.application.ledger.read_model import format_cash_secured_amount as _impl

    return _impl(value, currency)


def summarize_position_lot_shadow_status(records: list[dict[str, Any]]) -> dict[str, Any]:
    return summarize_ledger_shadow_status(records)


def apply_position_ledger_runtime_config(repo: Any, cfg: dict[str, Any] | None) -> Any:
    _ = cfg
    return repo


def assigned_stock_event_log(repo: Any) -> AssignedStockEventLog:
    candidate = repo
    list_events = getattr(candidate, "list_assigned_stock_events", None)
    if not callable(list_events):
        return AssignedStockEventLog(
            events=(),
            diagnostics=(
                {
                    "context": "assigned_stock",
                    "code": "assigned_stock_event_log_unavailable",
                    "message": "ledger repository does not expose assigned-stock events",
                },
            ),
        )
    try:
        raw_events = list_events()
    except Exception as exc:
        return AssignedStockEventLog(
            events=(),
            diagnostics=(
                {
                    "context": "assigned_stock",
                    "code": "assigned_stock_event_log_read_failed",
                    "message": str(exc),
                },
            ),
        )
    if not isinstance(raw_events, list):
        return AssignedStockEventLog(
            events=(),
            diagnostics=(
                {
                    "context": "assigned_stock",
                    "code": "assigned_stock_event_log_invalid_payload",
                    "message": "assigned-stock repository returned a non-list payload",
                },
            ),
        )
    events: list[dict[str, Any]] = []
    diagnostics: list[dict[str, Any]] = []
    for index, item in enumerate(raw_events):
        if isinstance(item, dict):
            events.append(dict(item))
            continue
        diagnostics.append(
            {
                "context": "assigned_stock",
                "code": "assigned_stock_event_invalid_row",
                "message": "assigned-stock event row is not an object",
                "row_index": index,
            }
        )
    return AssignedStockEventLog(events=tuple(events), diagnostics=tuple(diagnostics))


def trade_event_log(repo: Any) -> list[dict[str, Any]]:
    sqlite_repo = require_option_positions_event_read_repo(repo)
    events = sqlite_repo.list_trade_events()
    if not isinstance(events, list):
        raise TypeError("trade event repository must return a list")
    return events


def trade_event_page(
    repo: Any,
    *,
    payload: Mapping[str, Any],
    account: str | None,
    market: str,
    authorized_accounts: Iterable[str],
    cursor_key: str,
    now_epoch_s: int | None = None,
    as_of: str | None = None,
    admit_query: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Read one stable canonical event page and sign its continuation."""

    sqlite_repo = require_option_positions_event_read_repo(repo, require_page=True)
    limit = normalize_event_limit(payload.get("limit", DEFAULT_LIMIT))
    include_total = payload.get("include_total", False)
    if not isinstance(include_total, bool):
        raise TradeEventPaginationError(
            "include_total must be a boolean",
            code="invalid_query",
        )

    authority_accounts = tuple(
        sorted(
            {
                str(item or "").strip().lower()
                for item in authorized_accounts
                if str(item or "").strip()
            }
        )
    )
    if not authority_accounts:
        raise TradeEventPaginationError(
            "event authority account scope is empty",
            code="authority_unavailable",
        )
    normalized_market = str(market or "").strip().upper()
    authority_scope = {
        "accounts": list(authority_accounts),
        "market": normalized_market,
    }

    raw_cursor = payload.get("cursor")
    first_page = raw_cursor in (None, "")
    if not first_page:
        state = decode_cursor(str(raw_cursor), cursor_key, now=now_epoch_s)
        signed_query = validate_cursor_state(
            state,
            authority_scope=authority_scope,
        )
        query = resolve_continuation_query(
            signed_query,
            payload,
            account=account,
            market=normalized_market,
        )
    else:
        query = normalize_event_query(
            payload,
            account=account,
            market=normalized_market,
        )
        state = None

    # The first-page timestamp is a conservative lower bound for every fact in
    # the snapshot.  Capture it before opening the repository read transaction;
    # a timestamp taken afterwards could claim freshness later than the read.
    snapshot_as_of = (
        str(state["as_of"])
        if state is not None
        else as_of
        or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )

    selected_account = query.get("account")
    if selected_account and selected_account not in authority_accounts:
        raise TradeEventPaginationError(
            "event account is outside the authority scope",
            code="cursor_authority_mismatch" if state is not None else "invalid_query",
        )
    if admit_query is not None:
        admit_query(dict(query), dict(authority_scope))

    try:
        page = sqlite_repo.list_trade_events_page(
            limit=limit,
            snapshot_max_ingest_seq=(
                int(state["snapshot_max_ingest_seq"])
                if state is not None
                else None
            ),
            snapshot_order_revision=state["snapshot_order_revision"] if state is not None else None,
            last_trade_time_ms=(
                int(state["last_trade_time_ms"])
                if state is not None and state.get("last_trade_time_ms") is not None
                else None
            ),
            last_event_id=(
                str(state["last_event_id"])
                if state is not None and state.get("last_event_id") is not None
                else None
            ),
            authorized_accounts=authority_accounts,
            include_total=include_total,
            **query,
        )
    except TradeEventPaginationUnavailable as exc:
        raise TradeEventPaginationError(
            str(exc),
            code="pagination_unavailable",
        ) from exc
    if state is None:
        state = new_stream_state(
            query=query,
            authority_scope=authority_scope,
            snapshot_max_ingest_seq=int(page["snapshot_max_ingest_seq"]),
            snapshot_order_revision=page["snapshot_order_revision"],
            as_of=snapshot_as_of,
        )
    state["last_trade_time_ms"] = page["last_trade_time_ms"]
    state["last_event_id"] = page["last_event_id"]

    has_more = bool(page["has_more"])
    total_count = page["total_count"]
    returned_count = len(page["rows"])
    full_query_covered = first_page and not has_more
    coverage_total_count = returned_count if full_query_covered else total_count
    coverage_omitted_count = (
        0
        if full_query_covered
        else (
            max(0, int(total_count) - returned_count)
            if total_count is not None
            else None
        )
    )
    return {
        "rows": list(page["rows"]),
        "requested_limit": limit,
        "returned_count": returned_count,
        "total_count": total_count,
        "stream_id": str(state["stream_id"]),
        "as_of": str(state["as_of"]),
        "has_more": has_more,
        "snapshot_exhausted": not has_more,
        "filters": dict(query),
        "coverage": {
            "status": "complete",
            "complete_for": "full_query" if full_query_covered else "requested_page",
            "included_count": returned_count,
            "omitted_count": coverage_omitted_count,
            "has_more": has_more,
            "total_count": coverage_total_count,
            "as_of": str(state["as_of"]),
            "scope": {
                "market": normalized_market,
                "authorized_accounts": list(authority_accounts),
                "account": selected_account,
                "requested_limit": limit,
                "query": dict(query),
            },
        },
        "next_cursor": (
            encode_cursor(state, cursor_key, now=now_epoch_s) if has_more else None
        ),
    }


def list_trade_lifecycle_cases(
    repo: Any,
    *,
    status: str | None = None,
    account: str | None = None,
    symbol: str | None = None,
) -> list[dict[str, Any]]:
    candidate = repo
    list_fn = getattr(candidate, "list_trade_lifecycle_cases", None)
    if not callable(list_fn):
        return []
    rows = list_fn(status=status) if status else list_fn()
    out: list[dict[str, Any]] = []
    account_filter = str(account or "").strip().lower()
    symbol_filter = str(symbol or "").strip().upper()
    for row in list(rows or []):
        if not isinstance(row, dict):
            continue
        if account_filter and str(row.get("account") or "").strip().lower() != account_filter:
            continue
        if symbol_filter and str(row.get("symbol") or "").strip().upper() != symbol_filter:
            continue
        out.append(dict(row))
    return out


def list_trade_lifecycle_evidence(
    repo: Any,
    *,
    case_id: str | None = None,
    account: str | None = None,
    symbol: str | None = None,
) -> list[dict[str, Any]]:
    candidate = repo
    list_fn = getattr(candidate, "list_trade_lifecycle_evidence", None)
    if not callable(list_fn):
        return []
    rows = list_fn(case_id=case_id, account=account, symbol=symbol)
    return [dict(row) for row in list(rows or []) if isinstance(row, dict)]


def list_trade_lifecycle_due_candidates(
    repo: Any,
    *,
    account: str,
) -> list[dict[str, Any]]:
    candidate = repo
    list_fn = getattr(
        candidate,
        "list_trade_lifecycle_due_candidates",
        None,
    )
    if not callable(list_fn):
        raise TypeError("compact lifecycle due reader is unavailable")
    rows = list_fn(account=str(account or "").strip().lower())
    return [
        dict(row)
        for row in rows or ()
        if isinstance(row, dict)
    ]


def latest_trade_lifecycle_settlement_evidence(
    repo: Any,
    *,
    case_id: str,
) -> dict[str, Any] | None:
    candidate = repo
    get_fn = getattr(
        candidate,
        "get_latest_trade_lifecycle_settlement_evidence",
        None,
    )
    if not callable(get_fn):
        raise TypeError("latest settlement evidence reader is unavailable")
    row = get_fn(case_id=str(case_id or "").strip())
    return dict(row) if isinstance(row, dict) else None


def lifecycle_reconciliation_facts(
    repo: Any,
    *,
    case_id: str | None = None,
    evidence_id: str | None = None,
) -> dict[str, Any]:
    """Return the semantic ledger facts needed for lifecycle reconciliation."""

    candidate = repo
    requested_case_id = str(case_id or "").strip()
    cases = list_trade_lifecycle_cases(repo)
    if requested_case_id:
        cases = [
            item
            for item in cases
            if str(item.get("case_id") or "").strip() == requested_case_id
        ]
    list_allocations = getattr(
        candidate,
        "list_trade_lifecycle_allocations",
        None,
    )
    allocations = (
        list(list_allocations(case_id=requested_case_id or None) or [])
        if callable(list_allocations)
        else []
    )
    evidence = list_trade_lifecycle_evidence(
        repo,
        case_id=requested_case_id or None,
    )
    list_events = getattr(candidate, "list_trade_events", None)
    trade_events = list(list_events() or []) if callable(list_events) else []
    effective_void_event_ids = list(
        lifecycle_effective_void_target_event_ids(trade_events)
    )
    requested_evidence = None
    requested_evidence_id = str(evidence_id or "").strip()
    if requested_evidence_id:
        get_evidence = getattr(
            candidate,
            "get_trade_lifecycle_evidence",
            None,
        )
        if callable(get_evidence):
            raw_evidence = get_evidence(requested_evidence_id)
            if isinstance(raw_evidence, dict):
                requested_evidence = dict(raw_evidence)
    lot_ids = sorted(
        {
            str(lot_id or "").strip()
            for lifecycle_case in cases
            for lot_id in dict(
                lifecycle_case.get("target_contracts_by_lot") or {}
            )
            if str(lot_id or "").strip()
        }
    )
    get_lot_fields = getattr(candidate, "get_position_lot_fields", None)
    lot_fields_by_id: dict[str, dict[str, Any]] = {}
    if callable(get_lot_fields):
        for lot_id in lot_ids:
            fields = get_lot_fields(lot_id)
            if isinstance(fields, dict):
                lot_fields_by_id[lot_id] = dict(fields)
    return {
        "schema_version": "lifecycle_reconciliation_facts.v3",
        "cases": [dict(item) for item in cases if isinstance(item, dict)],
        "evidence": [
            dict(item) for item in evidence if isinstance(item, dict)
        ],
        "allocations": [
            dict(item) for item in allocations if isinstance(item, dict)
        ],
        "requested_evidence": requested_evidence,
        "position_lot_fields_by_id": lot_fields_by_id,
        "effective_void_event_ids": effective_void_event_ids,
        "trade_events": [dict(item) for item in trade_events if isinstance(item, dict)],
    }


def lifecycle_option_close_anchor_facts(
    repo: Any,
    *,
    case_id: str,
) -> dict[str, Any]:
    """Expose validated anchors without re-reading or changing source ownership."""

    facts = lifecycle_case_coherent_facts(repo, case_id=case_id)
    resolution = dict(facts["case_resolution"])
    return {
        "schema_version": "lifecycle_option_close_anchor_facts.v1",
        "status": str(resolution.get("status") or "conflict"),
        "reason_codes": list(resolution.get("reason_codes") or []),
        "anchors": [dict(item) for item in facts["validated_anchors"]],
        "source_claims": [dict(item) for item in facts["anchor_source_claims"]],
        "bridge_evidence_ids": sorted(
            str(item.get("bridge_evidence_id") or "")
            for item in resolution.get("anchor_facts") or []
            if str(item.get("bridge_evidence_id") or "")
        ),
        "generation_token": dict(facts["generation_token"]),
    }


def lifecycle_account_coherent_facts(
    repo: Any,
    *,
    account: str,
) -> dict[str, Any]:
    """Read and resolve one account's lifecycle closure in one transaction."""

    candidate = repo
    reader = getattr(candidate, "read_lifecycle_account_rows", None)
    if not callable(reader):
        raise TypeError("coherent lifecycle account reader is unavailable")
    rows = reader(account=str(account or "").strip().lower())
    if not isinstance(rows, dict):
        raise TypeError("coherent lifecycle account reader returned invalid rows")
    resolution = resolve_lifecycle_account_rows(rows)
    return {
        **rows,
        "account_lifecycle_resolution": resolution,
        "effective_void_event_ids": _effective_void_event_ids_from_rows(rows),
    }


def _positive_contract_count(value: Any) -> int:
    try:
        number = Decimal(str(value))
        if isinstance(value, bool) or not number.is_finite() or number <= 0 or number != number.to_integral_value():
            return 0
        return int(number)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0


def _same_decimal(left: Any, right: Any) -> bool:
    try:
        a, b = Decimal(str(left)), Decimal(str(right))
        return not isinstance(left, bool) and not isinstance(right, bool) and a.is_finite() and b.is_finite() and a == b
    except (InvalidOperation, TypeError, ValueError):
        return False


class _LifecycleTerminalEventIndex:
    def __init__(self, facts: dict[str, Any]) -> None:
        self.facts = facts

    @cached_property
    def voided(self) -> set[str]:
        return set(self.facts.get("effective_void_event_ids") or [])

    @cached_property
    def events(self) -> dict[str, dict[str, Any]] | None:
        rows = [row for row in self.facts.get("trade_events") or []
                if row.get("event_type") != "void" and row.get("event_id") not in self.voided]
        events = {row["event_id"]: row for row in rows}
        return events if len(events) == len(rows) else None

    @cached_property
    def evidence_ids(self) -> set[str]:
        return {row["evidence_id"] for row in self.facts["account_lifecycle_evidence"]}

    @cached_property
    def case_resolutions_by_id(self) -> dict[str, dict[str, Any]]:
        resolutions = {}
        for row in (self.facts.get("account_lifecycle_resolution") or {}).get("case_resolutions", []):
            resolutions.setdefault(row.get("case_id"), row)
        return resolutions

    @cached_property
    def allocations_by_case_id(self) -> dict[str, list[dict[str, Any]]]:
        allocations: dict[str, list[dict[str, Any]]] = {}
        for row in self.facts.get("account_lifecycle_allocations") or []:
            if isinstance(row, dict):
                allocations.setdefault(row.get("case_id"), []).append(row)
        return allocations


def lifecycle_terminal_event_prover(
    facts: dict[str, Any],
) -> Callable[[dict[str, Any]], list[dict[str, Any]]]:
    """Reuse terminal event lookups for cases from the same account snapshot."""
    return partial(proven_lifecycle_terminal_events, facts=facts, _index=_LifecycleTerminalEventIndex(facts))


def proven_lifecycle_terminal_events(
    case: dict[str, Any], *, facts: dict[str, Any], _index: _LifecycleTerminalEventIndex | None = None,
) -> list[dict[str, Any]]:
    """Prove complete anchors and active terminal allocations in one coherent snapshot."""
    manifest = case.get("target_contracts_by_lot")
    if not isinstance(manifest, dict) or not manifest or any(not _positive_contract_count(value) for value in manifest.values()):
        return []
    index = _index if _index is not None else _LifecycleTerminalEventIndex(facts)
    case_resolution = index.case_resolutions_by_id.get(case["case_id"], {})
    if case_resolution.get("status") not in {"direct", "bridged"}:
        return []
    anchored: dict[str, int] = {}
    for anchor in case_resolution.get("anchor_facts") or []:
        for lot, count in (anchor.get("target_contracts_by_lot") or {}).items():
            anchored[lot] = anchored.get(lot, 0) + _positive_contract_count(count)
    if anchored != manifest:
        return []
    allocations = index.allocations_by_case_id.get(case["case_id"], [])
    voided = index.voided
    try:
        resolution = resolve_allocations(manifest, allocations, void_event_ids=voided)
    except (TypeError, ValueError):
        return []
    if resolution.status != "ok" or resolution.remaining_contracts:
        return []
    events = index.events
    if events is None:
        return []
    evidence_ids = index.evidence_ids
    proven = []
    seen_event_ids: set[str] = set()
    evidence_groups: dict[str, list[dict[str, Any]]] = {}
    for allocation in allocations:
        event_id = allocation.get("canonical_terminal_event_id")
        if allocation.get("voided") or event_id in voided:
            continue
        event = events.get(event_id)
        if not event or allocation.get("evidence_id") not in evidence_ids:
            return []
        raw = event.get("raw_payload") or {}
        key = event.get("contract_key") or {}
        if (event.get("event_type") not in {"assignment", "exercise", "expire_close"}
                or event.get("event_type") != allocation.get("terminal_type")
                or event.get("target_lot_id") != allocation.get("target_lot_id")
                or _positive_contract_count(event.get("contracts")) != _positive_contract_count(allocation.get("contracts_allocated"))
                or raw.get("case_id") != case["case_id"]
                or raw.get("evidence_id") != allocation.get("evidence_id")
                or raw.get("allocation_id") != allocation.get("allocation_id")
                or not _same_decimal(event.get("price"), 0)
                or not _same_decimal(event.get("multiplier"), case.get("multiplier"))
                or not _same_decimal(event.get("strike", key.get("strike")), case.get("strike"))):
            return []
        # §9.2 step 3: the stored contract key no longer carries the position side,
        # so terminals without one re-derive it from the trade side they declare.
        position_side = (
            event.get("position_side")
            or key.get("position_side")
            or derive_position_side(event.get("event_type"), event.get("side") or raw.get("side"))
        )
        for field, value in (
            ("account", event.get("account") or key.get("account")),
            ("broker", event.get("broker") or key.get("broker")),
            ("symbol", event.get("symbol") or key.get("underlying_symbol")),
            ("option_type", event.get("option_type") or key.get("option_type")),
            ("expiration_ymd", event.get("expiration_ymd") or key.get("expiration_ymd")),
            ("position_side", position_side),
        ):
            if not value or str(value) != str(case.get(field)):
                return []
        if event_id in seen_event_ids:
            return []
        seen_event_ids.add(event_id)
        proven.append(event)
        evidence_groups.setdefault(raw["evidence_id"], []).append(event)
    for group in evidence_groups.values():
        if not any(event["event_type"] in {"assignment", "exercise"} for event in group):
            continue
        for event in group:
            settlement = (event.get("raw_payload") or {}).get("stock_settlement")
            if not isinstance(settlement, dict) or not _positive_contract_count(settlement.get("shares")):
                return []
        try:
            validate_stock_settlement_allocation_group(group)
        except (KeyError, TypeError, ValueError, OverflowError):
            return []
    return proven


def stock_claim_matches_lifecycle_terminal_events(claim: dict[str, Any], events: list[dict[str, Any]], *, case: dict[str, Any]) -> bool:
    """Bind a stock source claim to a group of already-proven terminal allocations."""
    payload = claim.get("source_payload") or {}
    try:
        rebuilt = build_source_consumption_claim(
            source_key=claim["source_key"], case_id=claim["case_id"],
            owner_evidence_id=claim["owner_evidence_id"], source_role="stock_settlement",
            economic_payload=payload,
        )
    except (KeyError, TypeError, ValueError):
        return False
    if rebuilt != claim or payload.get("account") != case.get("account") or payload.get("futu_account_id") != case.get("futu_account_id"):
        return False
    group = [event for event in events if (
        (event.get("raw_payload") or {}).get("evidence_id") == claim["owner_evidence_id"]
    )]
    for event in group:
        settlement = (event.get("raw_payload") or {}).get("stock_settlement")
        if not isinstance(settlement, dict) or not _positive_contract_count(settlement.get("shares")):
            return False
    try:
        settlement = validate_stock_settlement_allocation_group(group)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return (settlement.get("source_event_id") == claim["source_key"]
        and settlement.get("futu_account_id") == payload.get("futu_account_id")
        and settlement.get("symbol") == payload.get("symbol")
        and settlement.get("side") == payload.get("side")
        and _same_decimal(settlement.get("price"), payload.get("price"))
        and _same_decimal(settlement.get("event_time_ms"), payload.get("execution_time_ms"))
        and _positive_contract_count(settlement.get("shares")) == _positive_contract_count(payload.get("quantity"))
        and all(payload.get(field) is None or settlement.get(field) == payload[field] for field in ("order_id", "clearing_date")))


def lifecycle_case_coherent_facts(
    repo: Any,
    *,
    case_id: str,
) -> dict[str, Any]:
    """Return one case view from the account-coherent lifecycle generation."""

    case_value = str(case_id or "").strip()
    candidate = repo
    reader = getattr(candidate, "read_lifecycle_case_rows", None)
    if not case_value or not callable(reader):
        raise TypeError("coherent lifecycle case reader is unavailable")
    rows = reader(case_id=case_value)
    if not isinstance(rows, dict):
        raise TypeError("coherent lifecycle case reader returned invalid rows")
    return lifecycle_case_coherent_facts_from_account_snapshot(
        rows,
        case_id=case_value,
    )


def lifecycle_case_coherent_facts_from_account_snapshot(
    account_facts: Mapping[str, Any],
    *,
    case_id: str,
) -> dict[str, Any]:
    """Materialize one case without rereading an account-coherent snapshot."""

    case_value = str(case_id or "").strip()
    if not case_value or not isinstance(account_facts, Mapping):
        raise TypeError("coherent lifecycle account snapshot is unavailable")
    return lifecycle_case_coherent_facts_many_from_account_snapshot(
        account_facts,
        case_ids=(case_value,),
    )[case_value]


@dataclass(frozen=True)
class _LifecycleAccountSnapshotIndex:
    rows: dict[str, Any]
    account_resolution: dict[str, Any]
    lifecycle_cases_by_id: dict[str, dict[str, Any]]
    case_resolutions_by_id: dict[str, dict[str, Any]]
    generation_tokens_by_id: dict[str, dict[str, Any]]
    case_evidence_by_id: dict[str, list[dict[str, Any]]]
    case_allocations_by_id: dict[str, list[dict[str, Any]]]
    timing_policies_by_id: dict[str, dict[str, Any]]
    position_lot_fields_by_id: dict[str, dict[str, Any]]
    evidence_by_id: dict[str, dict[str, Any]]
    claim_by_binding: dict[tuple[str, str], dict[str, Any]]
    effective_void_event_ids: tuple[str, ...]


def lifecycle_case_coherent_facts_many_from_account_snapshot(
    account_facts: Mapping[str, Any],
    *,
    case_ids: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Materialize selected cases after indexing one account snapshot once."""

    if not isinstance(account_facts, Mapping):
        raise TypeError("coherent lifecycle account snapshot is unavailable")
    requested: list[str] = []
    seen: set[str] = set()
    for raw_case_id in case_ids:
        case_value = str(raw_case_id or "").strip()
        if case_value and case_value not in seen:
            requested.append(case_value)
            seen.add(case_value)
    if not requested:
        return {}
    snapshot = _index_lifecycle_account_snapshot(account_facts)
    return {
        case_value: _materialize_lifecycle_case_from_account_snapshot_index(
            snapshot,
            case_id=case_value,
        )
        for case_value in requested
    }


def _index_lifecycle_account_snapshot(
    account_facts: Mapping[str, Any],
) -> _LifecycleAccountSnapshotIndex:
    rows = dict(account_facts)
    raw_resolution = rows.get("account_lifecycle_resolution")
    account_resolution = (
        dict(raw_resolution)
        if isinstance(raw_resolution, Mapping)
        else resolve_lifecycle_account_rows(rows)
    )

    lifecycle_cases_by_id: dict[str, dict[str, Any]] = {}
    for raw_item in rows.get("account_lifecycle_cases") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        item_id = str(item.get("case_id") or "").strip()
        if item_id:
            lifecycle_cases_by_id.setdefault(item_id, item)

    case_resolutions_by_id: dict[str, dict[str, Any]] = {}
    for raw_item in account_resolution.get("case_resolutions") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        item_id = str(item.get("case_id") or "").strip()
        if item_id:
            case_resolutions_by_id.setdefault(item_id, item)

    generation_tokens_by_id: dict[str, dict[str, Any]] = {}
    for raw_item in account_resolution.get("generation_tokens") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        item_id = str(item.get("case_id") or "").strip()
        if item_id:
            generation_tokens_by_id.setdefault(item_id, item)

    case_evidence_by_id: dict[str, list[dict[str, Any]]] = {}
    evidence_by_id: dict[str, dict[str, Any]] = {}
    for raw_item in rows.get("account_lifecycle_evidence") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        case_evidence_by_id.setdefault(
            str(item.get("case_id") or "").strip(),
            [],
        ).append(item)
        evidence_id = str(item.get("evidence_id") or "").strip()
        if evidence_id:
            evidence_by_id[evidence_id] = item

    case_allocations_by_id: dict[str, list[dict[str, Any]]] = {}
    for raw_item in rows.get("account_lifecycle_allocations") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        case_allocations_by_id.setdefault(
            str(item.get("case_id") or "").strip(),
            [],
        ).append(item)

    timing_policies_by_id: dict[str, dict[str, Any]] = {}
    for raw_item in rows.get("account_lifecycle_timing_policies") or ():
        if not isinstance(raw_item, Mapping):
            continue
        item = dict(raw_item)
        item_id = str(item.get("case_id") or "").strip()
        if item_id:
            timing_policies_by_id.setdefault(item_id, item)

    position_lot_fields_by_id = {
        str(item.get("record_id") or "").strip(): dict(
            item.get("fields") or {}
        )
        for item in rows.get("account_position_lots") or ()
        if isinstance(item, Mapping)
        and str(item.get("record_id") or "").strip()
    }
    claim_by_binding = {
        (
            str(item.get("source_key") or "").strip(),
            str(item.get("owner_evidence_id") or "").strip(),
        ): dict(item)
        for item in rows.get("account_lifecycle_source_consumptions") or ()
        if isinstance(item, Mapping)
    }
    effective_void_event_ids = tuple(
        rows.get("effective_void_event_ids")
        or _effective_void_event_ids_from_rows(rows)
    )
    return _LifecycleAccountSnapshotIndex(
        rows=rows,
        account_resolution=account_resolution,
        lifecycle_cases_by_id=lifecycle_cases_by_id,
        case_resolutions_by_id=case_resolutions_by_id,
        generation_tokens_by_id=generation_tokens_by_id,
        case_evidence_by_id=case_evidence_by_id,
        case_allocations_by_id=case_allocations_by_id,
        timing_policies_by_id=timing_policies_by_id,
        position_lot_fields_by_id=position_lot_fields_by_id,
        evidence_by_id=evidence_by_id,
        claim_by_binding=claim_by_binding,
        effective_void_event_ids=effective_void_event_ids,
    )


def _materialize_lifecycle_case_from_account_snapshot_index(
    snapshot: _LifecycleAccountSnapshotIndex,
    *,
    case_id: str,
) -> dict[str, Any]:
    case_resolution = snapshot.case_resolutions_by_id.get(case_id)
    generation_token = snapshot.generation_tokens_by_id.get(case_id)
    if case_resolution is None or generation_token is None:
        raise ValueError(f"active lifecycle case not found: {case_id}")
    lifecycle_case = snapshot.lifecycle_cases_by_id.get(case_id)
    if lifecycle_case is None:
        raise ValueError(f"lifecycle case not found: {case_id}")
    validated_anchors, anchor_claims = _materialize_validated_anchors(
        lifecycle_case=lifecycle_case,
        case_resolution=case_resolution,
        evidence_by_id=snapshot.evidence_by_id,
        claim_by_binding=snapshot.claim_by_binding,
    )
    return {
        "schema_version": "lifecycle_case_coherent_facts.v1",
        **snapshot.rows,
        "lifecycle_case": dict(lifecycle_case),
        "case_evidence": list(
            snapshot.case_evidence_by_id.get(case_id, ())
        ),
        "case_allocations": list(
            snapshot.case_allocations_by_id.get(case_id, ())
        ),
        "timing_policy": (
            dict(snapshot.timing_policies_by_id[case_id])
            if case_id in snapshot.timing_policies_by_id
            else None
        ),
        "position_lot_fields_by_id": dict(
            snapshot.position_lot_fields_by_id
        ),
        "effective_void_event_ids": list(
            snapshot.effective_void_event_ids
        ),
        "account_lifecycle_resolution": snapshot.account_resolution,
        "case_resolution": dict(case_resolution),
        "generation_token": dict(generation_token),
        "validated_anchors": validated_anchors,
        "anchor_source_claims": anchor_claims,
    }


def _effective_void_event_ids_from_rows(rows: dict[str, Any]) -> list[str]:
    return list(
        lifecycle_effective_void_target_event_ids(rows.get("trade_events") or [])
    )


def _materialize_validated_anchors(
    *,
    lifecycle_case: dict[str, Any],
    case_resolution: dict[str, Any],
    evidence_by_id: Mapping[str, dict[str, Any]],
    claim_by_binding: Mapping[tuple[str, str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    anchors: list[dict[str, Any]] = []
    claims: list[dict[str, Any]] = []
    for raw_fact in case_resolution.get("anchor_facts") or []:
        if not isinstance(raw_fact, dict):
            continue
        fact = dict(raw_fact)
        owner_evidence_id = str(
            fact.get("source_owner_evidence_id") or ""
        ).strip()
        source_key = str(fact.get("source_key") or "").strip()
        original = dict(evidence_by_id.get(owner_evidence_id) or {})
        claim = dict(
            claim_by_binding.get((source_key, owner_evidence_id)) or {}
        )
        payload = (
            dict(claim.get("source_payload") or {})
            if isinstance(claim.get("source_payload"), dict)
            else {}
        )
        manifest = dict(fact.get("target_contracts_by_lot") or {})
        anchor = {
            **original,
            "evidence_id": owner_evidence_id,
            "case_id": str(lifecycle_case.get("case_id") or ""),
            "source_event_id": source_key,
            "evidence_type": "option_zero_price_close",
            "account": payload.get("account"),
            "futu_account_id": payload.get("futu_account_id"),
            "symbol": payload.get("symbol"),
            "option_type": payload.get("option_type"),
            "position_side": payload.get("position_side"),
            "strike": payload.get("strike"),
            "expiration_ymd": payload.get("expiration_ymd"),
            "contracts": fact.get("quantity"),
            "price": payload.get("price"),
            "event_time_ms": fact.get("execution_time_ms"),
            "received_at_ms": fact.get("received_at_ms"),
            "order_id": payload.get("order_id"),
            "clearing_date": payload.get("clearing_date"),
            "target_contracts_by_lot": manifest,
            "target_lot_id": (
                next(iter(manifest)) if len(manifest) == 1 else None
            ),
            "bridge_evidence_id": fact.get("bridge_evidence_id"),
            "source_owner_case_id": fact.get("source_owner_case_id"),
            "source_owner_evidence_id": owner_evidence_id,
            "anchor_fact_id": fact.get("anchor_fact_id"),
        }
        anchors.append(anchor)
        if claim:
            claims.append(claim)
    anchors.sort(key=lambda item: str(item.get("anchor_fact_id") or ""))
    claims.sort(
        key=lambda item: (
            str(item.get("source_key") or ""),
            str(item.get("owner_evidence_id") or ""),
        )
    )
    return anchors, claims


def project_trade_event_log(events: list[dict[str, Any]]) -> Any:
    return project_stored_trade_events_to_position_lots(events)


def _raw_row_time_ms(raw_row: Any, payload: Mapping[str, Any]) -> int | None:
    for source in (payload, raw_row if isinstance(raw_row, Mapping) else {}):
        for key in ("event_time_ms", "trade_time_ms"):
            raw = source.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
            if isinstance(raw, str) and raw.strip().isdigit():
                val = int(raw.strip())
                if val > 0:
                    return val
    return None


def project_trade_event_log_as_of(
    events: list[dict[str, Any]],
    *,
    observation_end_exclusive_ms: int,
) -> Any:
    cutoff = int(observation_end_exclusive_ms)
    decoded_rows: list[tuple[Any, dict[str, Any], Any]] = []
    decoded_events: list[Any] = []
    for raw_row, (payload, event, _diag) in zip(
        events, iter_import_stored_trade_events(events), strict=True
    ):
        decoded_rows.append((raw_row, payload, event))
        if event is not None:
            decoded_events.append(event)
    admitted_events = filter_trade_events_for_observation_cutoff(
        decoded_events,
        observation_end_exclusive_ms=cutoff,
    )
    admitted_obj_ids = {id(ev) for ev in admitted_events}
    filtered_rows: list[dict[str, Any]] = []
    for raw_row, payload, event in decoded_rows:
        if event is not None:
            if id(event) in admitted_obj_ids:
                filtered_rows.append(raw_row)
        else:
            raw_ms = _raw_row_time_ms(raw_row, payload)
            if raw_ms is None or raw_ms < cutoff:
                filtered_rows.append(raw_row)
    return project_trade_event_log(filtered_rows)


def resolve_effective_economic_event_times(
    events: list[dict[str, Any]],
    *,
    end_exclusive_ms: int | None = None,
    accounts: set[str] | frozenset[str] | None = None,
    broker: str | None = None,
) -> tuple[tuple[str, str, int, str, str], ...]:
    decoded_events, _diagnostics = import_stored_trade_events(events)
    return _resolve_domain_effective_event_times(
        decoded_events,
        end_exclusive_ms=end_exclusive_ms,
        accounts=accounts,
        broker=broker,
    )



def trade_event_economic_allocations(repo: Any) -> list[Any]:
    projection = project_trade_event_log(trade_event_log(repo))
    return list(projection.ledger_projection.allocations)

def trade_event_projection_preview(events: list[dict[str, Any]]) -> dict[str, Any]:
    projection = project_trade_event_log(events)
    return _trade_event_projection_summary(
        trade_event_count=len(events),
        position_lot_count=len(projection.lots),
        diagnostics=projection.diagnostics,
    )


def _trade_event_projection_summary(
    *, trade_event_count: int, position_lot_count: int, diagnostics: Iterable[Any],
) -> dict[str, Any]:
    diagnostic_payloads = [item.to_dict() for item in diagnostics]
    return {
        "trade_event_count": int(trade_event_count),
        "position_lot_count": int(position_lot_count),
        "projection_diagnostic_count": len(diagnostic_payloads),
        "projection_diagnostics": diagnostic_payloads,
    }


def position_projection_verify_state(base: Path) -> dict[str, Any]:
    return load_projection_verify_state(base=base)


def list_combo_pair_inferences(
    *,
    repo: Any,
    account: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Read-only audit adapter for historical combo_pair_inferences rows."""
    method = getattr(repo, "list_combo_pair_inferences", None)
    if not callable(method):
        raise TypeError("option_positions repo does not support combo inferences")
    return method(account=account, status=status)


__all__ = [
    "performance_ledger_cache_token",
    "AssignedStockEventLog",
    "assigned_stock_event_log",
    "PositionLotSnapshot",
    "RiskPositionView",
    "apply_position_ledger_runtime_config",
    "attach_event_strategy_metadata",
    "format_position_cash_secured",
    "format_position_money",
    "list_canonical_position_lot_snapshots",
    "list_combo_pair_inferences",
    "list_position_lot_snapshots",
    "list_position_lot_sync_snapshots",
    "list_position_rows",
    "list_trade_lifecycle_cases",
    "list_trade_lifecycle_due_candidates",
    "list_trade_lifecycle_evidence",
    "latest_trade_lifecycle_settlement_evidence",
    "lifecycle_account_coherent_facts",
    "lifecycle_case_coherent_facts",
    "lifecycle_case_coherent_facts_from_account_snapshot",
    "lifecycle_case_coherent_facts_many_from_account_snapshot",
    "lifecycle_option_close_anchor_facts",
    "lifecycle_reconciliation_facts",
    "normalize_position_lot_fields",
    "normalize_position_lot_snapshot",
    "open_position_ledger",
    "open_position_ledger_from_data_config",
    "open_position_query_ledger_from_data_config",
    "open_position_ledger_from_runtime_config",
    "position_lot_context_view",
    "position_lot_risk_view",
    "position_lot_snapshot",
    "position_projection_verify_state",
    "project_trade_event_log",
    "project_trade_event_log_as_of",
    "resolve_effective_economic_event_times",
    "resolve_position_data_config_path",
    "resolve_position_lot_snapshots",
    "summarize_position_lot_shadow_status",
    "trade_event_economic_allocations",
    "trade_event_log",
    "trade_event_page",
    "trade_event_projection_preview",
    "TradeEventPaginationError",
]
