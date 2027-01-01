"""Futu broker portfolio network fetch, cash-flow, and fresh-balance adapter.

Financial qualification, share eligibility, and capacity authority live in core
``src/application/portfolio_context_qualification.py``.
"""
from __future__ import annotations

from concurrent.futures import CancelledError
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from domain.domain.fetch_source import is_futu_fetch_source, normalize_fetch_source
from domain.domain.symbol_identity import symbol_market
from src.adapters.futu.gateway import (
    build_ready_futu_broker_gateway,
    build_ready_futu_quote_gateway,
)
from src.adapters.futu.option_terms import _enrich_option_contract_terms
from src.adapters.futu.quote_routing import resolve_futu_quote_route
from src.application.account_config import resolve_futu_account_ids
from src.application.broker_identity import infer_futu_broker_settings_offline
from src.application.futu_position_book import evaluation_position_receipt, evidence_digest
from src.application.portfolio_context_qualification import (
    _FX_NOT_PROVIDED,
    _filter_rows_for_account_ids,
    _pick,
    _resolve_trd_env,
    _row_looks_like_option_position,
    _row_trd_env,
    _rows,
    _runtime_market,
    _to_float,
    _to_futu_acc_id,
    build_futu_portfolio_context,
    build_futu_position_snapshot,
    verified_shared_funding,
)
from src.application.runtime_paths import resolve_runtime_root
from src.infrastructure.exchange_rates import (
    get_exchange_rates_or_fetch_latest,
    shared_exchange_rate_cache_path,
)
from src.infrastructure.fetch_control import check_fetch_control


def infer_futu_portfolio_settings(
    cfg: Mapping[str, Any] | Any, *, account: str | None = None
) -> dict[str, Any]:
    return infer_futu_broker_settings_offline(
        cfg,
        account=account,
        allow_shared_portfolio_in_multi_account=True,
    )


def _fetch_market_exchange_rate_observation(
    *, cache_path: Path | None = None, write_cache: bool = True,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any] | None:
    check_fetch_control(deadline, cancelled)
    observation = get_exchange_rates_or_fetch_latest(
        cache_path=cache_path or shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=Path(__file__).resolve().parents[3]).runtime_root),
        write_cache=write_cache,
        **({"deadline": deadline, "cancelled": cancelled}
           if deadline is not None or cancelled is not None else {}),
    )
    check_fetch_control(deadline, cancelled)
    return observation


def _query_rows_for_account_id(
    gateway: Any,
    method_name: str,
    account_id: str,
    *,
    trd_env: str | None = None,
    **query_kwargs: Any,
) -> list[dict[str, Any]]:
    method = getattr(gateway, method_name)
    try:
        kwargs: dict[str, Any] = dict(query_kwargs)
        kwargs["acc_id"] = _to_futu_acc_id(account_id)
        if trd_env:
            kwargs["trd_env"] = trd_env
        return _rows(method(**kwargs), strict=True)
    except (TimeoutError, CancelledError):
        raise
    except Exception as exc:
        raise ValueError(
            f"{method_name} failed for mapped account_id={account_id} via acc_id selector"
        ) from exc


def _query_rows_for_account_ids(
    gateway: Any,
    method_name: str,
    account_ids: set[str],
    *,
    trd_env: str | None = None,
    **query_kwargs: Any,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for account_id in sorted(account_ids):
        rows.extend(
            _query_rows_for_account_id(
                gateway,
                method_name,
                account_id,
                trd_env=trd_env,
                **query_kwargs,
            )
        )
    return rows


def _query_opend_exchange_rate_observation(
    gateway: Any,
    *,
    account_ids: set[str],
    trd_env: str,
    read_exchange_rate: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    return (
        _filter_rows_for_account_ids(
            _query_rows_for_account_ids(
                gateway,
                "get_account_balance",
                account_ids,
                trd_env=trd_env,
                currency="CNH",
                refresh_cache=True,
            ),
            account_ids,
            trd_env=trd_env,
        ),
        _fetch_market_exchange_rate_observation() if read_exchange_rate else None,
    )


def fetch_futu_daily_cash_flows(
    gateway: Any,
    *,
    physical_account_id: str,
    environment: str,
    clearing_date: str,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    """Read and validate one clearing day's Futu cash flows with strict scope checks."""
    from src.application.broker_identity import normalize_broker_environment
    from src.infrastructure.tabular_records import dataframe_records
    from src.ports.errors import PortDataInvalidError

    check_fetch_control(deadline, cancelled)
    expected_acc = str(physical_account_id or "").strip()
    expected_env = normalize_broker_environment(environment)
    day = str(clearing_date or "").strip()
    if not expected_acc or not day:
        raise PortDataInvalidError(
            "physical_account_id and clearing_date are required for cash flows",
            provider="futu",
        )
    controls = {
        k: v
        for k, v in (("deadline", deadline), ("cancelled", cancelled))
        if v is not None
    }
    rows = gateway.get_cash_flows(
        acc_id=expected_acc,
        trd_env=expected_env,
        clearing_date=day,
        **controls,
    )
    if hasattr(rows, "to_dict"):
        rows = dataframe_records(rows)
    if not isinstance(rows, list):
        raise PortDataInvalidError(
            f"cash_flow_invalid_response:{day}:{type(rows).__name__}",
            provider="futu",
        )
    validated: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping):
            raise PortDataInvalidError(
                f"cash_flow_invalid_row:{day}:{type(item).__name__}",
                provider="futu",
            )
        row = dict(item)
        row_accs = {
            str(row.get(k) or "").strip()
            for k in ("acc_id", "account_id", "futu_account_id")
            if str(row.get(k) or "").strip()
        }
        if row_accs and (len(row_accs) > 1 or any(a != expected_acc for a in row_accs)):
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:account_mismatch:{','.join(sorted(row_accs))}",
                provider="futu",
            )
        row_envs = {
            str(row.get(k) or "").strip().upper()
            for k in ("trd_env", "environment")
            if str(row.get(k) or "").strip()
        }
        if row_envs and (len(row_envs) > 1 or any(e != expected_env for e in row_envs)):
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:trd_env_mismatch:{','.join(sorted(row_envs))}",
                provider="futu",
            )
        row_day = str(row.get("clearing_date") or "").strip()[:10]
        if row_day and row_day != day:
            raise PortDataInvalidError(
                f"cash_flow_scope_conflict:{day}:clearing_date_mismatch:{row_day}",
                provider="futu",
            )
        validated.append(row)
    return validated


def fetch_futu_fresh_cash_balance(
    gateway: Any,
    *,
    cfg: Mapping[str, Any],
    account: str,
    physical_account_id: str,
    environment: str,
    currency: str = "CNH",
    observed_at: str | None = None,
    require_unmixed_raw: bool = True,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Withdrawal-only fresh Futu balance read with signed pending_asset validation."""
    from src.application.broker_identity import normalize_broker_environment
    from src.application.withdrawal_reserve import pending_cash_component

    check_fetch_control(deadline, cancelled)
    expected_acc = str(physical_account_id or "").strip()
    expected_env = normalize_broker_environment(environment)
    controls = {
        k: v
        for k, v in (("deadline", deadline), ("cancelled", cancelled))
        if v is not None
    }
    raw_rows = _query_rows_for_account_ids(
        gateway,
        "get_account_balance",
        [expected_acc],
        trd_env=expected_env,
        currency=currency,
        refresh_cache=True,
        **controls,
    )
    if not isinstance(raw_rows, list):
        raise ValueError("current funds unavailable")
    raw_row_count = len(raw_rows)
    def _validate_balance_row_identity(row: Mapping[str, Any]) -> None:
        row_accs = {
            str(row.get(k) or "").strip()
            for k in ("acc_id", "account_id", "futu_account_id", "trade_acc_id", "trd_acc_id", "accID")
            if str(row.get(k) or "").strip()
        }
        if row_accs and (len(row_accs) > 1 or any(a != expected_acc for a in row_accs)):
            raise ValueError("current funds account mismatch")
        row_envs = {
            str(row.get(k) or "").strip().upper()
            for k in ("trd_env", "trdEnv", "trade_env", "tradeEnv", "environment")
            if str(row.get(k) or "").strip()
        }
        if row_envs and (len(row_envs) > 1 or any(e != expected_env for e in row_envs)):
            raise ValueError("current funds environment mismatch")

    if require_unmixed_raw:
        if raw_row_count != 1:
            raise ValueError("current funds unavailable")
        sole = raw_rows[0]
        if not isinstance(sole, Mapping):
            raise ValueError("current funds unavailable")
        _validate_balance_row_identity(sole)
    filtered = _filter_rows_for_account_ids(raw_rows, {expected_acc}, trd_env=expected_env)
    if len(filtered) != 1:
        raise ValueError("withdrawal funds snapshot unavailable")
    _validate_balance_row_identity(filtered[0])
    effective_observed_at = observed_at or datetime.now(timezone.utc).isoformat()
    pending_value = pending_cash_component(filtered)
    context = build_futu_portfolio_context(
        balance_rows=filtered,
        position_rows=[],
        account=account,
        cash_source_observed_at=effective_observed_at,
        futu_account_id=expected_acc,
        broker_account_identifiers=[expected_acc],
        trd_env=expected_env,
        capacity_market=str((cfg.get("_resolved") or {}).get("market", "us"))
        if isinstance(cfg.get("_resolved"), Mapping)
        else "us",
    )
    return {
        "balance_rows": filtered,
        "raw_row_count": raw_row_count,
        "cash_source_observed_at": effective_observed_at,
        "pending_asset": pending_value,
        "portfolio_context": context,
        "cash_balance_reliable": context.get("cash_balance_reliable") is True,
    }


class _FutuWithdrawalPortfolioPort:
    """Narrow non-owning BrokerPortfolioPort view over an already-ready Futu gateway."""

    broker_id = "futu"

    def __init__(self, gateway: Any) -> None:
        self._gateway = gateway

    def fetch_daily_cash_flows(
        self,
        *,
        physical_account_id: str,
        environment: str,
        clearing_date: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> list[dict[str, Any]]:
        return fetch_futu_daily_cash_flows(
            self._gateway,
            physical_account_id=physical_account_id,
            environment=environment,
            clearing_date=clearing_date,
            deadline=deadline,
            cancelled=cancelled,
        )

    def fetch_fresh_cash_balance(
        self,
        *,
        cfg: Mapping[str, Any],
        account: str,
        physical_account_id: str,
        environment: str,
        currency: str = "CNH",
        observed_at: str | None = None,
        require_unmixed_raw: bool = True,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Mapping[str, Any]:
        return fetch_futu_fresh_cash_balance(
            self._gateway,
            cfg=cfg,
            account=account,
            physical_account_id=physical_account_id,
            environment=environment,
            currency=currency,
            observed_at=observed_at,
            require_unmixed_raw=require_unmixed_raw,
            deadline=deadline,
            cancelled=cancelled,
        )


def fetch_futu_portfolio_context(
    *,
    cfg: Mapping[str, Any] | Any,
    account: str | None,
    market: str = "富途",
    base_currency: str = "CNY",
    include_options: bool = False,
    exchange_rate_observation: Mapping[str, Any] | None | object = _FX_NOT_PROVIDED,
    exchange_rate_cache_path: Path | None = None,
    write_cache: bool = True,
    persist_withdrawals: bool | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    check_fetch_control(deadline, cancelled)
    controls = ({"deadline": deadline, "cancelled": cancelled}
                if deadline is not None or cancelled is not None else {})
    if not account:
        raise ValueError("futu portfolio context requires account")

    settings = infer_futu_portfolio_settings(cfg, account=account)
    host = settings.get("host")
    port = settings.get("port")
    if not host or not port:
        raise ValueError("futu portfolio settings missing host/port")
    trd_env = _resolve_trd_env(settings.get("trd_env"))

    account_ids = set(resolve_futu_account_ids(cfg, account=account))
    if not account_ids:
        raise ValueError(f"no futu account_id for account={account}")
    if len(account_ids) != 1:
        raise ValueError(
            f"futu portfolio context requires exactly one physical account_id for account={account}"
        )
    physical_account_id = next(iter(account_ids))

    gateway = build_ready_futu_broker_gateway(
        host=str(host),
        port=int(port),
        expected_account_ids=account_ids,
        trd_env=trd_env,
        is_option_chain_cache_enabled=False,
        **controls,
    )
    position_errors: list[str] = []
    try:
        check_fetch_control(deadline, cancelled)
        balance_rows = _query_rows_for_account_ids(
            gateway, "get_account_balance", account_ids, trd_env=trd_env,
            currency="CNH", refresh_cache=True, **controls,
        )
        from src.application.withdrawal_reserve import observe as observe_withdrawals

        portfolio_port = _FutuWithdrawalPortfolioPort(gateway)
        balance_count = len(balance_rows)
        balance_rows = _filter_rows_for_account_ids(balance_rows, account_ids, trd_env=trd_env)
        cash_observed_at = datetime.now(timezone.utc).isoformat()

        def refresh_withdrawal_funds():
            nonlocal balance_rows, balance_count, cash_observed_at
            fresh = portfolio_port.fetch_fresh_cash_balance(
                cfg=cfg,
                account=account,
                physical_account_id=str(physical_account_id),
                environment=trd_env,
                currency="CNH",
                require_unmixed_raw=False,
                **controls,
            )
            balance_rows = list(fresh["balance_rows"])
            balance_count = int(fresh.get("raw_row_count", len(balance_rows)))
            cash_observed_at = str(fresh["cash_source_observed_at"])
            return fresh.get("cash_balance_reliable") is True

        withdrawal_summary = observe_withdrawals(
            cfg=cfg, account=account, account_id=physical_account_id,
            environment=trd_env, gateway=portfolio_port, controls=controls, persist=write_cache if persist_withdrawals is None else persist_withdrawals,
            funds_usable=len(balance_rows) == 1, refresh_funds=refresh_withdrawal_funds,
        )
        check_fetch_control(deadline, cancelled)
        if exchange_rate_observation is _FX_NOT_PROVIDED:
            try:
                exchange_rate_observation = _fetch_market_exchange_rate_observation(
                    cache_path=exchange_rate_cache_path, write_cache=write_cache,
                    **controls,
                )
            except (TimeoutError, CancelledError):
                raise
            except Exception:
                check_fetch_control(deadline, cancelled)
                exchange_rate_observation = None
        check_fetch_control(deadline, cancelled)
        try:
            position_rows = _query_rows_for_account_ids(
                gateway, "get_positions", account_ids, trd_env=trd_env,
                refresh_cache=True, **controls,
            )
        except (TimeoutError, CancelledError):
            raise
        except Exception:
            check_fetch_control(deadline, cancelled)
            position_rows = []
            position_errors.append("position_query_failed")
        check_fetch_control(deadline, cancelled)
        source_observed_at = datetime.now(timezone.utc).isoformat()
    finally:
        gateway.close()
    check_fetch_control(deadline, cancelled)

    balance_rows = _filter_rows_for_account_ids(balance_rows, account_ids, trd_env=trd_env)
    response_count = len(position_rows)
    position_rows = _filter_rows_for_account_ids(position_rows, account_ids, trd_env=trd_env)
    if include_options and not position_errors:
        option_indexes = [index for index, row in enumerate(position_rows) if _row_looks_like_option_position(row)]
        if option_indexes:
            try:
                route = resolve_futu_quote_route(cfg, market=_runtime_market(cfg, fallback=base_currency))
                if not route.ok:
                    raise ValueError("Futu option terms quote route unavailable")
                quotes = build_ready_futu_quote_gateway(
                    host=str(route.host), port=int(route.port),
                    is_option_chain_cache_enabled=False, **controls)
                try:
                    check_fetch_control(deadline, cancelled)
                    enriched = _enrich_option_contract_terms(quotes, [position_rows[index] for index in option_indexes])
                    check_fetch_control(deadline, cancelled)
                finally:
                    quotes.close()
                for index, row in zip(option_indexes, enriched, strict=True):
                    position_rows[index] = row
            except (TimeoutError, CancelledError):
                raise
            except Exception:
                check_fetch_control(deadline, cancelled)
                position_errors.append("position_option_terms_failed")
    check_fetch_control(deadline, cancelled)
    capacity_market = _runtime_market(cfg, fallback=base_currency)
    snapshot_input = build_futu_position_snapshot(
        rows=position_rows,
        broker_account_ref={
            "broker_account_id": f"futu:{trd_env}:{physical_account_id}", "broker_id": "futu",
            "external_account_id": physical_account_id, "environment": trd_env,
            "account_label": account,
        },
        markets=sorted({"US", "HK", capacity_market.upper()} | {str(symbol_market(_pick(row, "code", "symbol", "stock_code")) or "").upper() for row in position_rows} - {""}),
        asset_types=["stock", "option"] if include_options else ["stock"], observed_at_utc=source_observed_at,
        completeness="partial" if position_errors else "complete", source_errors=position_errors,
    )
    context = build_futu_portfolio_context(
        balance_rows=balance_rows,
        position_rows=position_rows,
        account=account,
        market=market,
        base_currency=base_currency,
        source_observed_at=source_observed_at,
        cash_source_observed_at=cash_observed_at,
        broker_account_identifiers=account_ids,
        futu_account_id=physical_account_id,
        trd_env=trd_env,
        capacity_market=capacity_market,
        exchange_rate_observation=exchange_rate_observation,
        position_snapshot_input=snapshot_input,
        now_utc=datetime.now(timezone.utc),
    )
    from src.application.withdrawal_reserve import apply as apply_withdrawals

    if trd_env == "REAL" and not include_options:
        context["evaluation_position_receipt"] = evaluation_position_receipt(
            position_rows, external=physical_account_id, snapshot=snapshot_input,
            complete=not position_errors and len(position_rows) == response_count,
        )
        # Bind the final balance response before any withdrawal adjustments.
        # A filtered multi-account response cannot certify a single-account ceiling.
        context["evaluation_position_receipt"]["balance"] = {
            "complete": balance_count == len(balance_rows) == 1,
            "observed_at": cash_observed_at,
            "response_sha256": evidence_digest(context["cash_source_rows"]),
        }
        # The portfolio v1 normalizer intentionally omits version extensions.
        context["evaluation_position_receipt"].update(
            {k: snapshot_input[k] for k in ("revision", "withdrawn", "revoked") if k in snapshot_input}
        )
    apply_withdrawals(context, withdrawal_summary, balance_rows)
    check_fetch_control(deadline, cancelled)
    return context
