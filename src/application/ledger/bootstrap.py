from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from src.application.ledger.current_decision_runtime import (
    capture_trade_event_decision_projection_fence,
    defer_current_decision_projection,
)
from src.application.ledger.position_projection_runtime import (
    projection_refresh_result_from_runtime,
    run_position_projection_in_transaction,
)
from src.application.ledger.repository import (
    SQLiteOptionPositionsRepository,
    _load_data_config,
    with_sqlite_repo_transaction,
)
from src.application.ledger.results import ProjectionRefreshResult
from src.application.ledger.store_resolution import resolve_ledger_store


def _has_retired_feishu_bootstrap_opt_in(cfg: dict[str, Any]) -> bool:
    option_positions_cfg = cfg.get("option_positions")
    if not isinstance(option_positions_cfg, dict):
        return False
    bootstrap_cfg = option_positions_cfg.get("bootstrap_from_feishu")
    if not isinstance(bootstrap_cfg, dict):
        return False
    return bool(bootstrap_cfg.get("enabled") is True)


def load_option_positions_repo(
    data_config: Path,
    *,
    config_path: str | Path | None = None,
    runtime_root: str | Path | None = None,
) -> SQLiteOptionPositionsRepository:
    store = resolve_ledger_store(data_config, config_path=config_path, runtime_root=runtime_root)
    repo = SQLiteOptionPositionsRepository(store.sqlite_path)
    repo.data_config_path = store.data_config_path
    setattr(repo, "ledger_store", store)
    setattr(repo, "bootstrap_projection_refresh", None)
    data_cfg = _load_data_config(data_config)
    if repo.count_trade_events() > 0:
        repo.bootstrap_status = "skipped_existing_trade_events"
        repo.bootstrap_message = "trade_events already present"
        if repo.count_position_lots() == 0:
            def _recover(
                sqlite_repo: Any,
                conn: sqlite3.Connection | None,
            ) -> ProjectionRefreshResult:
                if conn is None:
                    raise TypeError("ledger startup recovery requires SQLite transaction authority")
                event_count = int(
                    conn.execute("SELECT COUNT(*) FROM trade_events").fetchone()[0]
                )
                decision_fence = capture_trade_event_decision_projection_fence(
                    sqlite_repo,
                    conn=conn,
                )
                runtime = run_position_projection_in_transaction(
                    sqlite_repo,
                    conn=conn,
                    mode="forced_full",
                )
                return projection_refresh_result_from_runtime(
                    runtime,
                    trade_event_count=event_count,
                    decision_projection=defer_current_decision_projection(
                        decision_fence
                    ),
                )

            setattr(
                repo,
                "bootstrap_projection_refresh",
                with_sqlite_repo_transaction(
                    repo,
                    _recover,
                    require_projection_publication=True,
                ),
            )
        return repo

    if repo.count_position_lots() > 0:
        repo.bootstrap_status = "sqlite_only_position_lots_without_trade_events"
        repo.bootstrap_message = (
            "position_lots exist without trade_events; rebuild from canonical trade_events "
            "or repair the active ledger before writes"
        )
        return repo

    if _has_retired_feishu_bootstrap_opt_in(data_cfg):
        repo.bootstrap_status = "sqlite_only_feishu_bootstrap_retired"
        repo.bootstrap_message = "feishu option_positions bootstrap is retired; local trade_events remain source of truth"
    else:
        repo.bootstrap_status = "sqlite_only_no_feishu_bootstrap"
        repo.bootstrap_message = "feishu option_positions bootstrap is not used; local trade_events remain source of truth"

    return repo
