"""Symbols pipeline runner.

Why:
- Keep run_pipeline orchestration-only (Stage 3).
- Centralize symbols loop and summary aggregation.

Design:
- External dependencies are injected (process_symbol_fn, apply_profiles_fn, build_pipeline_context_fn)
  to keep this module unit-testable.
"""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from src.application.runtime_paths import resolve_runtime_root
from src.infrastructure.exchange_rates import shared_exchange_rate_cache_path
import signal
from threading import Lock, current_thread, main_thread
import time
from typing import Any, Callable, Iterator, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.watchlist_runtime_config import (
    LIQUIDITY_COMMON_FIELDS as LIQUIDITY_COMMON_FIELDS,
    resolve_watchlist_item_runtime_config,
)
from src.application.config_sections import (
    resolve_templates_config,
    resolve_watchlist_config,
)
from domain.domain.symbol_identity import symbol_market
from domain.domain import normalize_processor_row, normalize_processor_rows
from src.application.symbol_mutations import normalize_symbol_read, split_symbol_whitelist
from src.application.prefilters import apply_prefilters
from src.application.strategy_scan_status import (
    load_strategy_scan_status_index,
    direct_strategy_status_run,
    publish_strategy_scan_status,
    candidate_scope_reason,
    strategy_status_path,
    StrategyScanStatusError,
    publish_strategy_scan_status_index,
)
from src.application.candidate_snapshot_contract import candidate_run_mode_fields
from src.application.source_receipts import sha256_bytes
from src.application.tick_run_workspace import canonical_account_run_config_bytes
from src.application.opening_candidate_snapshot import (
    capture_opening_decisions,
    dependency_from_file,
    dependency_from_hash,
    opening_snapshot_read_scope,
    seal_opening_candidate_snapshot,
    strategy_policy_hash,
)
from src.application.candidate_snapshot_manifest import (
    publish_candidate_snapshot_manifest,
)
from src.infrastructure.fetch_control import check_fetch_control
from src.application.required_data_snapshot import (
    FrozenRequiredDataBatch,
    resolve_frozen_required_data_csv_bytes_batch,
)
from src.application.portfolio_assignment_scenario import recover_position_sizing_quotes
from src.application.exchange_rate_loader import build_converter
from src.application.current_fx_run import exchange_rate_scalars_from_option_context
from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot
from src.application.wheel.config import resolve_wheel_config
from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
from src.application.symbol_monitoring import SymbolProcessingTimeout


def _symbol_timeout_seconds(
    *, symbol: str, timeout_sec: int | float | None, started: float,
    deadline: float | None, cancelled: Callable[[], bool] | None,
) -> float:
    timeout = float(timeout_sec or 0)
    if cancelled is not None and cancelled():
        raise SymbolProcessingTimeout(f"{symbol} symbol processing cancelled")
    if deadline is not None:
        remaining = deadline - started
        if remaining <= 0:
            raise SymbolProcessingTimeout(f"{symbol} symbol processing exceeded Tick deadline")
        timeout = min(timeout, remaining) if timeout > 0 else remaining
    return timeout


@contextmanager
def _enforce_symbol_timeout(
    *,
    symbol: str,
    timeout_sec: int | float | None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
):
    started = time.monotonic()
    timeout = _symbol_timeout_seconds(
        symbol=symbol, timeout_sec=timeout_sec, started=started,
        deadline=deadline, cancelled=cancelled,
    )
    if timeout <= 0:
        yield None
        return

    message = f"{symbol} symbol processing exceeded {timeout:g}s deadline"
    can_interrupt = (
        current_thread() is main_thread()
        and hasattr(signal, "SIGALRM")
        and hasattr(signal, "setitimer")
        and hasattr(signal, "ITIMER_REAL")
    )
    deadline = started + timeout
    if not can_interrupt:
        yield deadline
        if time.monotonic() - started > timeout:
            raise SymbolProcessingTimeout(message)
        return

    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def _raise_timeout(_signum, _frame) -> None:
        raise SymbolProcessingTimeout(message)

    signal.signal(signal.SIGALRM, _raise_timeout)
    signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        yield deadline
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        previous_remaining, previous_interval = previous_timer
        if previous_remaining > 0:
            elapsed = time.monotonic() - started
            signal.setitimer(
                signal.ITIMER_REAL,
                max(0.001, previous_remaining - elapsed),
                previous_interval,
            )


def _parse_symbols_whitelist(symbols_arg: str | None) -> set[str] | None:
    items = split_symbol_whitelist(symbols_arg)
    if items is None:
        return None
    return {normalize_symbol_read(s) for s in items} or None




def _index_owner_statuses(
    status_index: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    statuses_by_owner: dict[str, list[dict[str, Any]]] = {
        "opening": [],
        "wheel": [],
    }
    for raw in status_index.get("items") or []:
        item = dict(raw)
        owner = str(item.get("candidate_owner") or "").strip().lower()
        if owner not in statuses_by_owner:
            raise ValueError(f"unexpected candidate owner in status index: {owner or 'missing'}")
        statuses_by_owner[owner].append(
            {
                "symbol": normalize_symbol_read(item.get("symbol")),
                "strategy_mode": str(item.get("strategy_mode") or "").strip().lower(),
                "direction": str(item.get("direction") or "").strip().lower(),
                "status": str(item.get("status") or "").strip().lower(),
                "reason": candidate_scope_reason(item) or "",
                "quote_snapshot_id": (
                    str(item.get("snapshot_id") or "").strip() or None
                ),
                "quote_receipt_relpath": (
                    str(item.get("receipt_relpath") or "").strip() or None
                ),
                "variant": None if owner == "opening" else owner,
                "owner": owner,
                "candidate_count": item.get("candidate_count"),
                **({"detail": item["detail"]} if item.get("detail") else {}),
                **({"required_data_coverage": item["required_data_coverage"]}
                   if "required_data_coverage" in item else {}),
            }
        )
    for owner in statuses_by_owner:
        statuses_by_owner[owner].sort(
            key=lambda item: (
                str(item["symbol"]),
                str(item["strategy_mode"]),
                str(item["direction"]),
            )
        )
    return statuses_by_owner




def _validate_status_quote_bindings(
    statuses_by_owner: dict[str, list[dict[str, Any]]],
) -> None:
    quote_bindings_by_symbol: dict[str, set[tuple[str, str]]] = {}
    for owner, statuses in statuses_by_owner.items():
        for item in statuses:
            if owner != "wheel" and item["status"] == "completed" and (
                not item["quote_snapshot_id"]
                or not item["quote_receipt_relpath"]
            ):
                raise ValueError(
                    f"{owner} quote binding is missing: "
                    f"{item['symbol']}:{item['strategy_mode']}"
                )
            if item["quote_snapshot_id"] and item["quote_receipt_relpath"]:
                quote_bindings_by_symbol.setdefault(
                    str(item["symbol"]),
                    set(),
                ).add(
                    (
                        str(item["quote_snapshot_id"]),
                        str(item["quote_receipt_relpath"]),
                    )
                )
    conflict_symbols = {
        symbol
        for symbol, bindings in quote_bindings_by_symbol.items()
        if len(bindings) != 1
    }
    if conflict_symbols:
        raise ValueError(
            "candidate owner quote bindings conflict: "
            + ", ".join(sorted(conflict_symbols))
        )


def run_watchlist_pipeline(
    *,
    py: str,
    base: Path,
    cfg: dict,
    report_dir: Path,
    is_scheduled: bool,
    top_n: int,
    symbol_timeout_sec: int,
    portfolio_timeout_sec: int,
    want_scan: bool,
    no_context: bool,
    symbols_arg: str | None,
    log: Callable[[str], None],
    want_fn: Callable[[str], bool],
    apply_profiles_fn: Callable[[dict, dict], dict],
    process_symbol_fn: Callable[..., list[dict]],
    build_pipeline_context_fn: Callable[..., tuple[dict | None, dict | None, float | None, float | None]],
    build_symbols_summary_fn: Callable[[list[dict]], object],
    build_symbols_digest_fn: Callable[[list[dict], int], object],
    quote_snapshot_ids: dict[str, str] | None = None,
    source_producer_run_id: str | None = None,
    strategy_status_run_id: str | None = None,
    opening_final_candidates_sink_fn: (
        Callable[[str, list[dict[str, Any]]], None] | None
    ) = None,
    opening_candidate_decisions_sink_fn: (
        Callable[[str, list[dict[str, Any]]], None] | None
    ) = None,
    opening_runtime_context_sink_fn: (
        Callable[[dict[str, Any] | None, dict[str, Any] | None], None] | None
    ) = None,
    required_data_snapshot_manifest: Path | None = None,
    required_data_snapshot_batch: FrozenRequiredDataBatch | None = None,
    prepared_portfolio_context_manifest: Path | None = None,
    prepared_portfolio_context_manifest_sha256: str | None = None,
    prepared_option_positions_context_manifest: Path | None = None,
    prepared_option_positions_context_manifest_sha256: str | None = None,
    account_config_sha256: str | None = None,
    experience: bool = False,
    account_display_name: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[dict]:
    check_fetch_control(deadline, cancelled)
    sym_whitelist = _parse_symbols_whitelist(symbols_arg)

    runtime = cfg.get('runtime', {}) or {}
    profiles = resolve_templates_config(cfg)

    context_kwargs: dict[str, Any] = {
        "py": py,
        "base": base,
        "cfg": cfg,
        "report_dir": report_dir,
        "portfolio_timeout_sec": portfolio_timeout_sec,
        "runtime": runtime,
        "is_scheduled": is_scheduled,
        "log": log,
        "no_context": no_context,
        "want_scan": want_fn('scan'),
        "market_data_only": experience,
    }
    if prepared_portfolio_context_manifest is not None:
        context_kwargs["prepared_portfolio_context_manifest"] = (
            prepared_portfolio_context_manifest
        )
        context_kwargs["prepared_portfolio_context_run_id"] = (
            source_producer_run_id
        )
        context_kwargs[
            "prepared_portfolio_context_account_config_sha256"
        ] = account_config_sha256
        context_kwargs[
            "prepared_portfolio_context_manifest_sha256"
        ] = prepared_portfolio_context_manifest_sha256
    if prepared_option_positions_context_manifest is not None:
        context_kwargs[
            "prepared_option_positions_context_manifest"
        ] = prepared_option_positions_context_manifest
        context_kwargs["prepared_option_positions_context_run_id"] = (
            source_producer_run_id
        )
        context_kwargs[
            "prepared_option_positions_context_account_config_sha256"
        ] = account_config_sha256
        context_kwargs[
            "prepared_option_positions_context_manifest_sha256"
        ] = prepared_option_positions_context_manifest_sha256
    portfolio_ctx, option_ctx, usd_per_cny_exchange_rate, cny_per_hkd_exchange_rate = build_pipeline_context_fn(
        **context_kwargs,
    )
    if not experience and isinstance(portfolio_ctx, dict) and required_data_snapshot_batch is not None:
        portfolio_ctx = recover_position_sizing_quotes(
            context=portfolio_ctx, runtime_config=cfg,
            account=str((cfg.get("portfolio") or {}).get("account") or ""),
            run_id=str(source_producer_run_id or ""), quotes=required_data_snapshot_batch,
        )
    if opening_runtime_context_sink_fn is not None:
        opening_runtime_context_sink_fn(portfolio_ctx, option_ctx)

    watchlist_items = []
    for item0 in resolve_watchlist_config(cfg):
        if sym_whitelist is not None:
            s0 = normalize_symbol_read(item0.get('symbol'))
            if s0 and s0 not in sym_whitelist:
                continue
        watchlist_items.append(item0)

    status_report_dir = report_dir
    status_run_id = str(strategy_status_run_id or source_producer_run_id or "").strip()
    status_only = bool(strategy_status_run_id and required_data_snapshot_manifest is None)
    status_account = str((cfg.get("portfolio") or {}).get("account") or "").strip().lower()
    status_config_hash = str(account_config_sha256 or "")
    if status_only:
        status_run_id, status_report_dir = direct_strategy_status_run(
            base=base, account=status_account, run_id=status_run_id,
        )
        status_config_hash = sha256_bytes(canonical_account_run_config_bytes(cfg))
    expected_strategy_statuses: list[dict[str, str]] = []
    if status_run_id and (required_data_snapshot_manifest is not None or status_only):
        for item0 in watchlist_items:
            resolved = resolve_watchlist_item_runtime_config(
                item=item0,
                profiles=profiles,
                apply_profiles_fn=apply_profiles_fn,
            )
            configured_call = bool(
                (resolved.get("sell_call") or {}).get("enabled", False)
            )
            symbol = normalize_symbol_read(resolved.get("symbol"))
            sp = dict(resolved.get("sell_put") or {})
            cc = dict(resolved.get("sell_call") or {})
            filtered = apply_prefilters(
                symbol=symbol,
                sp=sp,
                cc=cc,
                want_put=bool(sp.get("enabled", False)),
                want_call=bool(cc.get("enabled", False)),
                portfolio_ctx=portfolio_ctx,
                demo_capacity=experience,
            )
            market = str(
                symbol_market(symbol) or resolved.get("broker") or ""
            ).strip().upper()
            if filtered.want_put:
                expected_strategy_statuses.append(
                    {
                        "market": market,
                        "symbol": symbol,
                        "strategy_family": "sell_put",
                        "strategy_mode": "put",
                        "candidate_owner": "opening",
                        "account_config_sha256": status_config_hash,
                    }
                )
            if configured_call:
                expected_strategy_statuses.append(
                    {
                        "market": market,
                        "symbol": symbol,
                        "strategy_family": "covered_call",
                        "strategy_mode": "call",
                        "candidate_owner": "opening",
                        "account_config_sha256": status_config_hash,
                    }
                )

    if portfolio_ctx is not None:
        portfolio_ctx = dict(portfolio_ctx)
        portfolio_ctx['option_ctx'] = (
            option_ctx
            if option_ctx is not None
            else {
                "context_status": "unavailable",
                "locked_shares_status": "unavailable",
                "locked_shares_unavailable_reason": "option_positions_context_unavailable",
                "locked_shares_by_symbol": {},
                "locked_shares_unavailable_by_symbol": {},
                "cash_secured_by_symbol_by_ccy": {},
                "cash_secured_total_by_ccy": {},
                "cash_secured_unavailable_by_symbol": {},
            }
        )

    def _failure_rows(item0: dict, exc: Exception) -> list[dict]:
        symbol = item0.get('symbol', 'UNKNOWN')
        log(f'[WARN] {symbol} processing failed: {exc}')
        rows = [
            normalize_processor_row(
                {
                    'symbol': symbol,
                    'strategy': 'sell_put',
                    'candidate_count': 0,
                    'note': f'处理失败: {exc}',
                }
            ),
            normalize_processor_row(
                {
                    'symbol': symbol,
                    'strategy': 'sell_call',
                    'candidate_count': 0,
                    'note': f'处理失败: {exc}',
                }
            ),
        ]
        return rows

    def _process_item(item0: dict, deadline_monotonic: float | None = None) -> list[dict]:
        try:
            if cancelled is not None and cancelled():
                raise SymbolProcessingTimeout("Tick symbol processing cancelled")
            item = resolve_watchlist_item_runtime_config(
                item=item0,
                profiles=profiles,
                apply_profiles_fn=apply_profiles_fn,
            )
            item_portfolio_ctx = dict(portfolio_ctx) if isinstance(portfolio_ctx, dict) else None
            symbol_key = normalize_symbol_read(item.get("symbol"))
            quote_snapshot_id = (
                (quote_snapshot_ids or {}).get(symbol_key)
                if symbol_key
                else None
            )
            advice_scan_kwargs: dict[str, Any] = {"deadline_monotonic": deadline_monotonic}
            if source_producer_run_id:
                advice_scan_kwargs = {
                    "source_producer_run_id": (
                        source_producer_run_id
                    ),
                    "deadline_monotonic": deadline_monotonic,
                    "final_candidates_sink_fn": (
                        opening_final_candidates_sink_fn
                    ),
                    "candidate_decisions_sink_fn": (
                        opening_candidate_decisions_sink_fn
                    ),
                }
                if quote_snapshot_id:
                    advice_scan_kwargs["quote_snapshot_id"] = quote_snapshot_id
            if cancelled is not None:
                advice_scan_kwargs["cancelled"] = cancelled
            if required_data_snapshot_manifest is not None:
                advice_scan_kwargs.update(
                    {
                        "required_data_snapshot_manifest": (
                            required_data_snapshot_manifest
                        ),
                        "required_data_snapshot_run_id": (
                            source_producer_run_id
                        ),
                    }
                )
            if required_data_snapshot_batch is not None:
                advice_scan_kwargs["required_data_snapshot_batch"] = (
                    required_data_snapshot_batch
                )

            if not want_scan:
                process_symbol_fn(
                    py,
                    base,
                    item,
                    top_n,
                    portfolio_ctx=item_portfolio_ctx,
                    usd_per_cny_exchange_rate=usd_per_cny_exchange_rate,
                    cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
                    timeout_sec=symbol_timeout_sec,
                    is_scheduled=is_scheduled,
                    runtime_config=cfg,
                    fetch_only=True,
                    deadline_monotonic=deadline_monotonic,
                    experience=experience,
                )
                return []

            processor_rows = process_symbol_fn(
                py,
                base,
                item,
                top_n,
                portfolio_ctx=item_portfolio_ctx,
                usd_per_cny_exchange_rate=usd_per_cny_exchange_rate,
                cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
                timeout_sec=symbol_timeout_sec,
                is_scheduled=is_scheduled,
                runtime_config=cfg,
                experience=experience,
                **advice_scan_kwargs,
            )
            validated_rows = normalize_processor_rows(processor_rows)
            return list(validated_rows)
        except (SymbolProcessingTimeout, StrategyScanStatusError):
            raise
        except Exception as e:
            if required_data_snapshot_manifest is not None:
                raise
            return _failure_rows(item0, e)

    def _process_item_with_timeout(item0: dict) -> list[dict]:
        symbol = str(item0.get("symbol") or "UNKNOWN")
        try:
            with _enforce_symbol_timeout(
                symbol=symbol,
                timeout_sec=symbol_timeout_sec,
                deadline=deadline,
                cancelled=cancelled,
            ) as symbol_deadline:
                return _process_item(item0, symbol_deadline)
        except SymbolProcessingTimeout as exc:
            account = str((cfg.get("portfolio") or {}).get("account") or "").lower()
            for scope in expected_strategy_statuses:
                if scope["symbol"] != normalize_symbol_read(symbol):
                    continue
                path = strategy_status_path(report_dir=status_report_dir, symbol=scope["symbol"],
                                            strategy_family=scope["strategy_family"])
                if not path.exists():
                    publish_strategy_scan_status(report_dir=status_report_dir, run_id=status_run_id,
                        account=account, market=scope["market"], symbol=scope["symbol"],
                        strategy_family=scope["strategy_family"], status="failed",
                        reason="symbol_processing_timeout", detail=str(exc))
            return _failure_rows(item0, exc)

    summary_rows: list[dict] = []
    for item0 in watchlist_items:
        summary_rows.extend(_process_item_with_timeout(item0))

    if want_fn('scan'):
        build_symbols_summary_fn(summary_rows)
        build_symbols_digest_fn(summary_rows, int(top_n))
        if status_run_id and (required_data_snapshot_manifest is not None or status_only):
            portfolio_cfg = (
                cfg.get("portfolio")
                if isinstance(cfg.get("portfolio"), dict)
                else {}
            )
            if status_config_hash.strip():
                publish_strategy_scan_status_index(
                    report_dir=status_report_dir,
                    run_id=status_run_id,
                    account=str(portfolio_cfg.get("account") or ""),
                    account_config_sha256=status_config_hash,
                    status_only=status_only,
                    expected=expected_strategy_statuses,
                    run_mode=candidate_run_mode_fields(
                        experience=experience,
                        account_display_name=(
                            str(account_display_name or "")
                            if experience
                            else None
                        ),
                    ),
                )

    return summary_rows


def _capture_opening_candidate(row: dict[str, Any], *, experience: bool) -> dict[str, Any]:
    """Standard seals rank the full decision inputs. Experience seals use the original rows."""
    if experience:
        return dict(row)
    fields = (
        # Final-candidate identity and binding checks in the opening sealer.
        "symbol", "expiration", "contract_symbol", "strategy_core",
        "decision_now_utc", "same_symbol_ranking_context",
        # Ordinary share and cash claims used before Wheel allocation.
        "candidate_id", "code", "max_new_contracts", "covered_contracts_available",
        "allocated_contracts", "contracts", "contract_count", "currency",
        "cash_native_currency", "strike", "multiplier",
    )
    return {key: row[key] for key in fields if key in row}


def _capture_opening_candidates(
    rows: list[dict[str, Any]], *, experience: bool,
) -> Iterator[dict[str, Any]]:
    # Wheel reads only the claims. The standard sealer compares these two
    # bindings by equality, then ranks the independently validated decisions.
    previous: dict[str, Any] = {}
    for row in rows:
        captured = _capture_opening_candidate(row, experience=experience)
        if not experience:
            for field in ("strategy_core", "same_symbol_ranking_context"):
                if field not in captured:
                    continue
                if field not in previous or previous[field] != captured[field]:
                    previous[field] = deepcopy(captured[field])
                captured[field] = previous[field]
        yield captured


def _take_candidate_rows(
    captured: dict[str, list[dict[str, Any]]],
) -> dict[str, Iterator[dict[str, Any]]]:
    """Transfer the completed scan buffers to the sealer for one pass per mode."""
    rows = {mode: iter(items) for mode, items in captured.items()}
    captured.clear()
    return rows


@opening_snapshot_read_scope()
def run_watchlist_pipeline_default(
    *,
    py: str,
    base: Path,
    cfg: dict,
    report_dir: Path,
    state_dir: Path,
    shared_state_dir: Path | None,
    required_data_dir: Path,
    is_scheduled: bool,
    top_n: int,
    symbol_timeout_sec: int,
    portfolio_timeout_sec: int,
    want_scan: bool,
    no_context: bool,
    symbols_arg: str | None,
    log: Callable[[str], None],
    want_fn: Callable[[str], bool],
    source_account_run_id: str | None = None,
    required_data_snapshot_manifest: Path | None = None,
    prepared_portfolio_context_manifest: Path | None = None,
    prepared_portfolio_context_manifest_sha256: str | None = None,
    prepared_option_positions_context_manifest: Path | None = None,
    prepared_option_positions_context_manifest_sha256: str | None = None,
    account_config_sha256: str | None = None,
    experience: bool = False,
    account_display_name: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[dict]:
    check_fetch_control(deadline, cancelled)
    wheel_symbol_filter = _parse_symbols_whitelist(symbols_arg)
    from src.application.config_profiles import apply_profiles
    from src.application.pipeline_context import build_pipeline_context
    from src.application.pipeline_symbol import process_symbol
    from src.application.report_builders import build_symbols_digest, build_symbols_summary

    account_run_id = str(source_account_run_id or "").strip()
    status_run_id = account_run_id
    account = str((cfg.get("portfolio") or {}).get("account") or "").strip().lower()
    if required_data_snapshot_manifest is None and want_scan and want_fn("scan") and account:
        status_run_id, _ = direct_strategy_status_run(
            base=base, account=account, run_id=status_run_id,
        )
    captured_final_candidates: dict[str, list[dict[str, Any]]] = {
        "put": [],
        "call": [],
    }
    captured_candidate_decisions: dict[str, list[dict[str, Any]]] = {
        "put": [],
        "call": [],
    }
    captured_runtime_context: dict[str, Any] = {}
    capture_lock = Lock()


    def _capture_final_candidates(
        mode: str,
        rows: list[dict[str, Any]],
    ) -> None:
        with capture_lock:
            captured_final_candidates.setdefault(str(mode), []).extend(
                _capture_opening_candidates(rows, experience=experience)
            )

    def _capture_candidate_decisions(
        mode: str,
        rows: list[dict[str, Any]],
    ) -> None:
        captured = map(dict, rows) if experience else capture_opening_decisions(rows)
        with capture_lock:
            captured_candidate_decisions.setdefault(str(mode), []).extend(captured)

    def _capture_runtime_context(
        portfolio_ctx: dict[str, Any] | None,
        option_ctx: dict[str, Any] | None,
    ) -> None:
        with capture_lock:
            captured_runtime_context["portfolio"] = (
                dict(portfolio_ctx) if isinstance(portfolio_ctx, dict) else None
            )
            captured_runtime_context["ledger"] = (
                dict(option_ctx) if isinstance(option_ctx, dict) else None
            )

    candidate_capture_enabled = bool(account_run_id and want_scan)
    required_data_snapshot_batch: FrozenRequiredDataBatch | None = None
    if candidate_capture_enabled and required_data_snapshot_manifest is not None:
        required_data_snapshot_batch = (
            resolve_frozen_required_data_csv_bytes_batch(
                manifest_path=required_data_snapshot_manifest,
                expected_run_id=account_run_id,
                required_data_root=required_data_dir,
                require_expiration_discovery=True,
            )
        )
    result = run_watchlist_pipeline(
        py=py,
        base=base,
        cfg=cfg,
        report_dir=report_dir,
        is_scheduled=is_scheduled,
        top_n=top_n,
        symbol_timeout_sec=symbol_timeout_sec,
        portfolio_timeout_sec=portfolio_timeout_sec,
        want_scan=want_scan,
        no_context=no_context,
        symbols_arg=symbols_arg,
        log=log,
        want_fn=want_fn,
        apply_profiles_fn=apply_profiles,
        process_symbol_fn=(
            lambda *a, **kw: process_symbol(
                *a,
                **{
                    **{k: v for k, v in kw.items() if k != 'is_scheduled'},
                    **({"strategy_status_run_id": status_run_id} if status_run_id else {}),
                },
                required_data_dir=required_data_dir,
                report_dir=report_dir,
                state_dir=state_dir,
                is_scheduled=is_scheduled,
                account_display_name=account_display_name,
            )
        ),
        build_pipeline_context_fn=(
            lambda **kw: build_pipeline_context(
                **kw,
                state_dir=state_dir,
                shared_state_dir=shared_state_dir,
            )
        ),
        build_symbols_summary_fn=lambda rows: build_symbols_summary(rows, report_dir, is_scheduled=is_scheduled),
        build_symbols_digest_fn=lambda rows, n: (
            None
            if is_scheduled
            else build_symbols_digest([r.get("symbol") for r in rows if r.get("symbol")], report_dir)
        ),
        source_producer_run_id=(
            account_run_id if candidate_capture_enabled else None
        ),
        strategy_status_run_id=(status_run_id if not candidate_capture_enabled else None),
        opening_final_candidates_sink_fn=(
            _capture_final_candidates if candidate_capture_enabled else None
        ),
        opening_candidate_decisions_sink_fn=(
            _capture_candidate_decisions if candidate_capture_enabled else None
        ),
        opening_runtime_context_sink_fn=(
            _capture_runtime_context if candidate_capture_enabled else None
        ),
        required_data_snapshot_manifest=required_data_snapshot_manifest,
        required_data_snapshot_batch=required_data_snapshot_batch,
        prepared_portfolio_context_manifest=prepared_portfolio_context_manifest,
        prepared_portfolio_context_manifest_sha256=(
            prepared_portfolio_context_manifest_sha256
        ),
        prepared_option_positions_context_manifest=(
            prepared_option_positions_context_manifest
        ),
        prepared_option_positions_context_manifest_sha256=(
            prepared_option_positions_context_manifest_sha256
        ),
        account_config_sha256=account_config_sha256,
        experience=experience,
        account_display_name=account_display_name,
        deadline=deadline,
        cancelled=cancelled,
    )
    if not candidate_capture_enabled:
        return result
    if required_data_snapshot_manifest is None or not str(
        account_config_sha256 or ""
    ).strip():
        return result

    captured_at = datetime.now(timezone.utc)
    account = str(
        ((cfg.get("portfolio") or {}).get("account"))
        if isinstance(cfg.get("portfolio"), dict)
        else ""
    ).strip().lower()
    portfolio_snapshot = captured_runtime_context.get("portfolio")
    option_snapshot = captured_runtime_context.get("ledger")
    if not isinstance(portfolio_snapshot, dict):
        portfolio_snapshot = {}
    if not isinstance(option_snapshot, dict):
        option_snapshot = {}
    run_mode = candidate_run_mode_fields(
        experience=experience,
        account_display_name=(str(account_display_name or "") if experience else None),
    )
    status_index_path = Path(report_dir) / "strategy_scan_status_index.v5.json"
    status_index = load_strategy_scan_status_index(
        status_index_path,
        expected_run_id=account_run_id,
        expected_account=account,
        expected_account_config_sha256=str(account_config_sha256 or ""),
    )
    wheel_capture: dict[str, Any] | None = None
    wheel_read_model = option_snapshot.get("wheel_read_model")
    if isinstance(wheel_read_model, Mapping) and wheel_symbol_filter is not None:
        wheel_read_model = {
            **dict(wheel_read_model),
            "batches": [
                dict(batch)
                for batch in wheel_read_model.get("batches") or []
                if isinstance(batch, Mapping)
                and normalize_symbol_read(batch.get("symbol")) in wheel_symbol_filter
            ],
            "wheel_branches": [
                dict(branch)
                for branch in wheel_read_model.get("wheel_branches") or []
                if isinstance(branch, Mapping)
                and normalize_symbol_read(branch.get("symbol")) in wheel_symbol_filter
            ],
        }
    wheel_branches: list[Any] = []
    if isinstance(wheel_read_model, Mapping):
        wheel_branches = list(wheel_read_model.get("wheel_branches") or [])
        if not wheel_branches:
            wheel_branches = list(wheel_read_model.get("batches") or [])
    if (
        not experience
        and isinstance(wheel_read_model, Mapping)
        and wheel_branches
        and required_data_snapshot_batch is not None
    ):
        from src.application.wheel.capacity import (
            build_shared_cash_capacity_fact,
            build_shared_coverage_facts,
            finalize_wheel_capacity,
            finalize_wheel_put_capacity,
        )

        branches_by_direction = {
            direction: [
                dict(branch)
                for branch in wheel_branches
                if isinstance(branch, Mapping)
                and str(branch.get("direction") or "call").strip().lower()
                == direction
            ]
            for direction in ("call", "put")
        }

        def _unavailable_wheel_capture(
            direction: str,
            reason_code: str,
            *,
            status: str = "unavailable",
        ) -> dict[str, Any]:
            branches = branches_by_direction[direction]
            symbols = sorted(
                {str(branch.get("symbol") or "").strip().upper() for branch in branches}
            )
            return {
                "allocations": [],
                "scope_results": [
                    {
                        "scope": "strategy",
                        "account": account,
                        "symbol": symbol,
                        "direction": direction,
                        "strategy_family": "wheel",
                        "strategy_mode": "wheel",
                        "candidate_owner": "wheel",
                        "status": status,
                        "reason_code": reason_code,
                        "candidate_count": 0,
                    }
                    for symbol in symbols
                ],
                "batches": [
                    {
                        "account": account,
                        "symbol": str(branch.get("symbol") or "").strip().upper(),
                        "wheel_branch_id": branch.get("wheel_branch_id")
                        or branch.get("stock_lot_id"),
                        "direction": direction,
                        "stock_lot_id": branch.get("stock_lot_id"),
                        "batch_generation_hash": branch.get("batch_generation_hash"),
                        "projection_hash": branch.get("projection_hash"),
                        "shares_remaining": int(branch.get("shares_remaining") or 0),
                        "remaining_contracts": int(
                            branch.get("remaining_contracts") or 0
                        ),
                        "principal_anchor": branch.get("principal_anchor"),
                        "currency": branch.get("currency"),
                        "phase": branch.get("phase"),
                        "reason_codes": list(branch.get("reason_codes") or []),
                        "candidate_status": status,
                        "reason_code": reason_code,
                        "raw_candidates": [],
                        "allocation": None,
                        "granted_contracts": 0,
                        "final_candidate": None,
                    }
                    for branch in branches
                ],
            }

        def _wheel_scan_placeholder(
            direction: str,
            reason_code: str,
            *,
            status: str,
        ) -> dict[str, Any]:
            return {
                "capacity_claims": [],
                "raw_candidates": {},
                "scope_results": [
                    {
                        "account": account,
                        "symbol": str(branch.get("symbol") or "").strip().upper(),
                        "direction": direction,
                        "wheel_branch_id": branch.get("wheel_branch_id")
                        or branch.get("stock_lot_id"),
                        "stock_lot_id": branch.get("stock_lot_id"),
                        "status": status,
                        "reason_code": reason_code,
                        "candidate_count": 0,
                    }
                    for branch in branches_by_direction[direction]
                ],
            }

        fee_context: dict[str, Any] = {}
        exchange_rate_converter: Any = None
        try:
            usd_per_cny, cny_per_hkd = exchange_rate_scalars_from_option_context(
                option_snapshot
            )
            exchange_rate_converter = build_converter(
                usd_per_cny_exchange_rate=usd_per_cny,
                cny_per_hkd_exchange_rate=cny_per_hkd,
            )
            fee_context = {"exchange_rate_converter": exchange_rate_converter}
            wheel_policy = resolve_wheel_config(cfg, account)
        except Exception:
            wheel_policy = None

        coverage_facts: list[dict[str, Any]] = []
        call_capture = _unavailable_wheel_capture("call", "wheel_not_applicable")
        if branches_by_direction["call"]:
            if wheel_policy is None:
                call_capture = _unavailable_wheel_capture(
                    "call", "wheel_scan_prerequisite_unavailable"
                )
            else:
                try:
                    coverage_facts = build_shared_coverage_facts(
                        account=account,
                        portfolio_context=portfolio_snapshot,
                        option_context=option_snapshot,
                        wheel_read_model=wheel_read_model,
                    )
                except Exception:
                    call_capture = _unavailable_wheel_capture(
                        "call", "wheel_coverage_facts_unavailable"
                    )
                else:
                    try:
                        check_fetch_control(deadline, cancelled)
                        call_scan = run_wheel_call_scan(
                            wheel_read_model,
                            wheel_policy,
                            required_data_snapshot_batch,
                            {fact["symbol"]: fact for fact in coverage_facts},
                            fee_context,
                            decision_time_ms=int(captured_at.timestamp() * 1000),
                            input_root=required_data_dir,
                        )
                    except Exception:
                        call_scan = _wheel_scan_placeholder(
                            "call", "wheel_scan_failed", status="failed"
                        )
                    try:
                        call_capture = finalize_wheel_capacity(
                            account=account,
                            wheel_read_model=wheel_read_model,
                            wheel_scan=call_scan,
                            opening_call_candidates=captured_final_candidates["call"],
                            coverage_facts=coverage_facts,
                        )
                    except Exception:
                        call_capture = _unavailable_wheel_capture(
                            "call", "wheel_capacity_finalize_failed", status="failed"
                        )

        cash_capacity_fact: dict[str, Any] = {}
        put_capture = _unavailable_wheel_capture("put", "wheel_not_applicable")
        if branches_by_direction["put"]:
            if wheel_policy is None or exchange_rate_converter is None:
                put_capture = _unavailable_wheel_capture(
                    "put", "wheel_scan_prerequisite_unavailable"
                )
            else:
                try:
                    cash_capacity_fact = build_shared_cash_capacity_fact(
                        account=account,
                        portfolio_context=portfolio_snapshot,
                        option_context=option_snapshot,
                        wheel_read_model=wheel_read_model,
                        fx_snapshot=(
                            option_snapshot.get("exchange_rates")
                            if isinstance(option_snapshot.get("exchange_rates"), Mapping)
                            else {}
                        ),
                        runtime_root=resolve_runtime_root(repo_root=base).runtime_root,
                    )
                    if cash_capacity_fact.get("status") not in {"available", "partial"}:
                        raise ValueError("Wheel Put cash capacity is unavailable")
                except Exception:
                    put_capture = _unavailable_wheel_capture(
                        "put", "wheel_cash_capacity_unavailable"
                    )
                else:
                    try:
                        check_fetch_control(deadline, cancelled)
                        put_scan = run_wheel_put_scan(
                            wheel_read_model,
                            wheel_policy,
                            required_data_snapshot_batch,
                            fee_context,
                            decision_time_ms=int(captured_at.timestamp() * 1000),
                            input_root=required_data_dir,
                        )
                    except Exception:
                        put_scan = _wheel_scan_placeholder(
                            "put", "wheel_scan_failed", status="failed"
                        )
                    try:
                        put_capture = finalize_wheel_put_capacity(
                            account=account,
                            wheel_read_model=wheel_read_model,
                            wheel_scan=put_scan,
                            opening_put_candidates=captured_final_candidates["put"],
                            cash_capacity_fact=cash_capacity_fact,
                            exchange_rate_converter=exchange_rate_converter,
                        )
                    except Exception:
                        put_capture = _unavailable_wheel_capture(
                            "put", "wheel_capacity_finalize_failed", status="failed"
                        )

        wheel_capture = {
            "coverage_facts": coverage_facts,
            "cash_capacity_fact": cash_capacity_fact,
            "share_allocations": call_capture["allocations"],
            "cash_allocations": put_capture["allocations"],
            "allocations": [
                *call_capture["allocations"],
                *put_capture["allocations"],
            ],
            **(
                {"ordinary_put_claims": put_capture["ordinary_put_claims"]}
                if "ordinary_put_claims" in put_capture
                and put_capture["ordinary_put_claims"] is not None
                else {}
            ),
            "scope_results": sorted(
                [
                    *call_capture["scope_results"],
                    *put_capture["scope_results"],
                ],
                key=lambda row: (
                    str(row.get("symbol") or ""),
                    str(row.get("direction") or ""),
                ),
            ),
            "batches": sorted(
                [*call_capture["batches"], *put_capture["batches"]],
                key=lambda row: (
                    str(row.get("wheel_branch_id") or ""),
                    str(row.get("direction") or ""),
                ),
            ),
            "allocation_hash": canonical_sha256(
                {
                    "call": call_capture.get("allocation_hash"),
                    "put": put_capture.get("allocation_hash"),
                }
            ),
        }
        wheel_expected: list[dict[str, str]] = []
        for scope in wheel_capture["scope_results"]:
            status = str(scope["status"])
            reason = str(scope.get("reason_code") or "")
            market = str(symbol_market(scope["symbol"]) or "").upper()
            publish_strategy_scan_status(
                report_dir=report_dir,
                run_id=account_run_id,
                account=account,
                market=market,
                symbol=str(scope["symbol"]),
                strategy_family="wheel",
                direction=str(scope["direction"]),
                status=status,
                candidate_count=(int(scope["candidate_count"]) if status == "completed" else None),
                reason=(reason or None),
                required_data_coverage=scope.get("required_data_coverage"),
            )
            wheel_expected.append(
                {
                    "market": market,
                    "symbol": str(scope["symbol"]),
                    "strategy_family": "wheel",
                    "direction": str(scope["direction"]),
                    "strategy_mode": "wheel",
                    "candidate_owner": "wheel",
                    "account_config_sha256": str(account_config_sha256 or ""),
                }
            )
        existing_expected = [
            {
                key: str(item.get(key) or "")
                for key in (
                    "market",
                    "symbol",
                    "strategy_family",
                    "strategy_mode",
                    "candidate_owner",
                    "account_config_sha256",
                    "direction",
                )
            }
            for item in status_index["items"]
        ]
        status_index = publish_strategy_scan_status_index(
            report_dir=report_dir,
            run_id=account_run_id,
            account=account,
            account_config_sha256=str(account_config_sha256 or ""),
            expected=existing_expected + wheel_expected,
            run_mode=run_mode,
        )
    # Neither snapshot publisher needs the per-symbol CSV buffers after both scans.
    del required_data_snapshot_batch
    expected_scopes_by_owner: dict[str, set[tuple[str, str, str]]] = {
        "opening": set(),
        "wheel": set(),
    }
    for item in status_index["items"]:
        owner = str(item["candidate_owner"])
        expected_scopes_by_owner[owner].add(
            (
                str(item["symbol"]),
                str(item["strategy_mode"]),
                str(item.get("direction") or ""),
            )
        )

    statuses_by_owner = _index_owner_statuses(status_index)
    _validate_status_quote_bindings(statuses_by_owner)
    normalized_statuses = statuses_by_owner["opening"]
    policy_hash = strategy_policy_hash(cfg)
    if experience:
        required_dependency = dependency_from_file(
            kind="required_data",
            path=Path(required_data_snapshot_manifest),
            base=base,
        )
        rate_cache_path = (
            Path(shared_state_dir) / "rate_cache.json" if shared_state_dir else shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=base).runtime_root)
        ).resolve()
        fx_dependency = (
            dependency_from_file(kind="fx", path=rate_cache_path, base=base)
            if rate_cache_path.is_file() and not rate_cache_path.is_symlink()
            else dependency_from_hash(
                kind="fx",
                sha256=canonical_sha256({"status": "unavailable"}),
            )
        )
        index_markets = sorted(
            {
                str(item.get("market") or "").strip().upper()
                for item in status_index["items"]
                if str(item.get("market") or "").strip()
            }
        )
        experience_dependencies = [
            required_dependency,
            fx_dependency,
            dependency_from_hash(
                kind="earnings_rv",
                sha256=str(required_dependency["sha256"]),
            ),
        ]
        snapshot_market = index_markets[0] if len(index_markets) == 1 else "MULTI"
        if expected_scopes_by_owner["opening"]:
            seal_opening_candidate_snapshot(
                base=base,
                run_id=account_run_id,
                account=account,
                market=snapshot_market,
                physical_account={},
                account_config_sha256=str(account_config_sha256 or ""),
                strategy_policy_sha256=policy_hash,
                dependencies=experience_dependencies,
                scan_statuses=normalized_statuses,
                final_candidates=captured_final_candidates,
                candidate_evaluations=captured_candidate_decisions,
                run_mode=run_mode,
                sealed_at=captured_at,
            )
        publish_candidate_snapshot_manifest(
            base=base,
            run_id=account_run_id,
            account=account,
            strategy_policy_sha256=policy_hash,
            sealed_at=captured_at,
        )
        return result
    if not any(expected_scopes_by_owner.values()):
        publish_candidate_snapshot_manifest(
            base=base,
            run_id=account_run_id,
            account=account,
            strategy_policy_sha256=policy_hash,
            sealed_at=captured_at,
        )
        return result
    authority = portfolio_snapshot.get("capacity_authority")
    if not isinstance(authority, dict):
        authority = {}
    dependencies = [
        dependency_from_file(
            kind="required_data",
            path=Path(required_data_snapshot_manifest),
            base=base,
        ),
        dependency_from_file(
            kind="portfolio",
            path=(
                Path(prepared_portfolio_context_manifest)
                if prepared_portfolio_context_manifest is not None
                else state_dir / "portfolio_context.json"
            ),
            base=base,
        ),
        dependency_from_file(
            kind="ledger",
            path=(
                Path(prepared_option_positions_context_manifest)
                if prepared_option_positions_context_manifest is not None
                else state_dir / "option_positions_context.json"
            ),
            base=base,
        ),
    ]
    required_hash = str(dependencies[0]["sha256"])
    fx_payload = (
        portfolio_snapshot.get("exchange_rates")
        if isinstance(portfolio_snapshot.get("exchange_rates"), dict)
        else option_snapshot.get("exchange_rates")
    )
    if not isinstance(fx_payload, dict):
        fx_payload = {}
    portfolio_fx_hash = portfolio_snapshot.get("fx_snapshot_sha256")
    option_authority = option_snapshot.get("prepared_authority")
    option_fx_hash = (
        option_authority.get("run_fx_snapshot_sha256")
        if isinstance(option_authority, Mapping) else None
    )
    if portfolio_fx_hash or option_fx_hash:
        from src.application.current_fx_run import load_run_fx_snapshot

        _, run_fx_hash = load_run_fx_snapshot(base=base, run_id=account_run_id)
        if portfolio_fx_hash != run_fx_hash or option_fx_hash != run_fx_hash:
            raise ValueError("prepared context FX snapshot mismatch")
        fx_dependency_hash = run_fx_hash
    else:
        fx_dependency_hash = canonical_sha256(fx_payload)
    dependencies.extend(
        (
            dependency_from_hash(
                kind="fx",
                sha256=fx_dependency_hash,
            ),
            dependency_from_hash(
                kind="earnings_rv",
                sha256=required_hash,
            ),
        )
    )
    index_markets = sorted(
        {
            str(item.get("market") or "").strip().upper()
            for item in status_index["items"]
            if str(item.get("market") or "").strip()
        }
    )
    snapshot_market = str(authority.get("market") or "").strip() or (
        index_markets[0] if len(index_markets) == 1 else ""
    )
    if expected_scopes_by_owner["opening"]:
        seal_opening_candidate_snapshot(
            base=base,
            run_id=account_run_id,
            account=account,
            market=snapshot_market,
            physical_account=authority,
            account_config_sha256=str(account_config_sha256 or ""),
            strategy_policy_sha256=policy_hash,
            dependencies=dependencies,
            scan_statuses=normalized_statuses,
            final_candidates=_take_candidate_rows(captured_final_candidates),
            candidate_evaluations=_take_candidate_rows(captured_candidate_decisions),
            read_only=True,
            **({"capacity_fx_evidence": portfolio_snapshot["capacity_fx_evidence"]}
               if "capacity_fx_evidence" in portfolio_snapshot else {}),
            run_mode=run_mode,
            sealed_at=captured_at,
        )
    if expected_scopes_by_owner["wheel"]:
        if wheel_capture is None:
            raise ValueError("Wheel candidate capture is missing")
        seal_wheel_candidate_snapshot(
            base=base,
            run_id=account_run_id,
            account=account,
            market=snapshot_market,
            account_config_sha256=str(account_config_sha256 or ""),
            strategy_policy_sha256=policy_hash,
            dependencies=dependencies,
            scope_results=wheel_capture["scope_results"],
            batches=wheel_capture["batches"],
            capacity_allocations=wheel_capture["allocations"],
            ordinary_put_claims=wheel_capture.get("ordinary_put_claims"),
            run_mode=run_mode,
            sealed_at=captured_at,
        )
    publish_candidate_snapshot_manifest(
        base=base,
        run_id=account_run_id,
        account=account,
        strategy_policy_sha256=policy_hash,
        sealed_at=captured_at,
    )
    return result
