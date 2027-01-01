"""Application boundary for the portfolio assignment stress scenario."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from domain.domain.portfolio_assignment_scenario import (
    PORTFOLIO_EVIDENCE_VERSION,
    project_assignment_scenario,
    select_assignment_positions,
    validate_assignment_scenario,
)
from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.symbol_identity import canonical_symbol
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.risk_capacity import broker_capacity_binding
from src.application.account_config import resolve_account_type
from src.application.agent_tool_config import load_runtime_config, repo_base
from src.application.required_data_snapshot import FrozenRequiredDataBatch, FrozenRequiredDataUnavailable
from src.application.opening_quote_evidence import normalize_underlier_observation, OPENING_UNDERLIER_OBSERVATION_SCHEMA, stock_valuation_quote_unavailable_reason
from src.application.agent_tool_contracts import AgentToolError
from src.application.portfolio_management import (
    PORTFOLIO_MANAGEMENT_DISABLED,
    portfolio_management_failure_code,
    resolve_portfolio_management_client,
)
from src.infrastructure.portfolio_management_client import (
    SERVICE_URL_ENV,
    PortfolioManagementClient,
    PortfolioManagementError,
    PortfolioManagementConfigError,
    PortfolioManagementHTTPError,
)
from src.application.payload_helpers import parse_utc as _iso_datetime
from src.application.portfolio_context_service import (
    assignment_cash_reserve_is_usable,
    cash_snapshot_is_usable,
    load_account_portfolio_context,
    portfolio_position_snapshot_errors,
    withdrawal_reserve_is_usable,
)
from src.application.broker_identity import infer_futu_broker_settings_offline as infer_futu_portfolio_settings
from src.application.provider_admission import (
    project_market_quote_route_offline,
    require_broker_portfolio_port,
    resolve_market_data_provider_name,
    resolve_market_quote_port,
)
from src.ports.market_quote import MarketQuoteRoute
from src.application.opend_fetch_config import DEFAULT_OPEND_BATCH_MARKET_SNAPSHOT, resolve_opend_fetch_limits
from src.application.opend_utils import normalize_underlier
from src.infrastructure.exchange_rates import (
    current_exchange_rate_snapshot,
    exchange_rate_observation_status,
    project_exchange_rate_snapshot,
)


MAX_ACCOUNTS = 20
MAX_SUPPLEMENTAL_CODES = 500


class AssignmentScenarioInputError(ValueError):
    """Raised when the public business input violates the scenario contract."""


class PortfolioEvidenceReadError(RuntimeError):
    """Raised when the portfolio-management evidence boundary is unavailable."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


def normalize_assignment_accounts(accounts: Sequence[str]) -> list[str]:
    if isinstance(accounts, (str, bytes)) or not isinstance(accounts, Sequence):
        raise AssignmentScenarioInputError("accounts must be an array of account labels")
    normalized = list(dict.fromkeys(str(item or "").strip().lower() for item in accounts if str(item or "").strip()))
    if not normalized:
        raise AssignmentScenarioInputError("accounts must contain at least one account")
    if len(normalized) > MAX_ACCOUNTS:
        raise AssignmentScenarioInputError(f"accounts must contain at most {MAX_ACCOUNTS} accounts")
    invalid = [
        account
        for account in normalized
        if len(account) > 32
        or not account[0].isalnum()
        or any(not (char.islower() or char.isdigit() or char in {"_", "-"}) for char in account)
    ]
    if invalid:
        raise AssignmentScenarioInputError(f"invalid account labels: {', '.join(invalid)}")
    return normalized


def read_portfolio_valuation_evidence(
    *,
    accounts: Sequence[str],
    supplemental_codes: Sequence[str],
    price_timeout: int = 30,
    client: PortfolioManagementClient | None = None,
    runtime_config: dict[str, Any] | None = None,
    holdings_scope: str = "non_futu",
) -> dict[str, Any]:
    import urllib.request

    try:
        if holdings_scope != "non_futu":
            raise PortfolioManagementConfigError("holdings_scope must be non_futu")
        if client is None and runtime_config is None:
            _config_path, runtime_config = load_runtime_config(config_key="us")
        resolved_client = resolve_portfolio_management_client(
            runtime_config,
            client=client,
            urlopen_fn=urllib.request.urlopen,
        )
        if resolved_client == PORTFOLIO_MANAGEMENT_DISABLED:
            raise PortfolioEvidenceReadError(
                "portfolio-management integration is disabled",
                code=PORTFOLIO_MANAGEMENT_DISABLED,
            )
        return resolved_client.read_valuation_evidence(
            accounts=list(accounts),
            supplemental_codes=list(supplemental_codes),
            price_timeout=int(price_timeout),
            holdings_scope="non_futu",
        )
    except PortfolioManagementHTTPError as exc:
        raise PortfolioEvidenceReadError(
            str(exc),
            code=portfolio_management_failure_code(exc),
        ) from exc
    except PortfolioManagementError as exc:
        raise PortfolioEvidenceReadError(
            str(exc),
            code=portfolio_management_failure_code(exc),
        ) from exc


def non_futu_broker_inventory(evidence: Mapping[str, Any], accounts: Sequence[str]) -> dict[str, list[dict[str, Any]]]:
    scope = evidence.get("scope")
    inventory = scope.get("broker_inventory") if isinstance(scope, Mapping) else None
    counts = scope.get("holding_counts") if isinstance(scope, Mapping) else None
    if not isinstance(scope, Mapping) or scope.get("holdings_scope") != "non_futu" or not isinstance(inventory, Mapping) or not isinstance(counts, Mapping) or set(inventory) != set(accounts) or set(counts) != set(accounts):
        raise ValueError("PM non_futu broker inventory is missing or incomplete")
    return {account: list(inventory[account]["brokers"]) for account in accounts}


def _load_runtime_and_positions_with_fingerprints(
    accounts: Sequence[str],
) -> tuple[list[dict[str, Any]], str, dict[str, Any], dict[str, str]]:
    from src.application.ledger.api import (
        list_open_short_assignment_rows,
        read_position_query_ledger,
    )

    config_path, cfg = load_runtime_config(config_key="us")
    configured_accounts = {
        str(item or "").strip().lower() for item in (cfg.get("accounts") or []) if str(item or "").strip()
    }
    unknown = [account for account in accounts if account not in configured_accounts]
    if unknown:
        raise AssignmentScenarioInputError(f"unknown accounts: {', '.join(unknown)}")
    repo, snapshots = read_position_query_ledger(
        base=repo_base(),
        cfg=cfg,
        config_path=config_path,
        accounts=list(accounts),
    )
    fingerprints = {
        str(acct).strip().lower(): str(snap.get("decision_state_fingerprint") or "").strip()
        for acct, snap in (snapshots or {}).items()
        if isinstance(snap, Mapping) and str(snap.get("decision_state_fingerprint") or "").strip()
    }
    return (
        list_open_short_assignment_rows(repo, accounts=list(accounts)),
        str(config_path.resolve()),
        cfg,
        fingerprints,
    )


def _load_runtime_and_positions(
    accounts: Sequence[str],
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    rows, config_name, cfg, _fingerprints = _load_runtime_and_positions_with_fingerprints(accounts)
    return rows, config_name, cfg


_DEFAULT_LOAD_RUNTIME_AND_POSITIONS = _load_runtime_and_positions


def _snapshot_payload(
    *,
    accounts: Sequence[str],
    option_positions: Sequence[Mapping[str, Any]],
    portfolio_evidence: Mapping[str, Any],
    options_observed_at: str,
    runtime_config_name: str,
    scenario: str = "all_short",
) -> dict[str, Any]:
    portfolio_snapshot = (
        portfolio_evidence.get("snapshot") if isinstance(portfolio_evidence.get("snapshot"), Mapping) else {}
    )
    portfolio_observed_at = (
        str(portfolio_snapshot.get("observed_at") or portfolio_evidence.get("observed_at") or "").strip() or None
    )
    portfolio_time = _iso_datetime(portfolio_observed_at)
    pm_observed_at = portfolio_evidence.get("pm_observed_at")
    pm_time = _iso_datetime(pm_observed_at)
    options_time = _iso_datetime(options_observed_at)
    broker_observed_at = portfolio_evidence.get("broker_observed_at_by_account") or {}
    futu_observed_at = portfolio_evidence.get("futu_observed_at_by_account") or {}
    broker_metadata = ({"broker_observed_at_by_account": broker_observed_at,
                        "direct_broker_bindings": portfolio_evidence.get("direct_broker_bindings")}
                       if broker_observed_at else {})
    quote_observed_at = {
        canonical_symbol(row.get("code")): row.get("observed_at")
        for row in portfolio_evidence.get("quotes") or []
        if isinstance(row, Mapping) and canonical_symbol(row.get("code")) and row.get("observed_at")
    }
    source_times = [value for value in (portfolio_time, pm_time, options_time) if value is not None]
    if isinstance(futu_observed_at, Mapping):
        source_times.extend(value for raw in futu_observed_at.values() if (value := _iso_datetime(raw)) is not None)
    source_times.extend(value for raw in broker_observed_at.values() if (value := _iso_datetime(raw)) is not None)
    source_times.extend(value for raw in quote_observed_at.values() if (value := _iso_datetime(raw)) is not None)
    max_skew = (max(source_times) - min(source_times)).total_seconds() if len(source_times) >= 2 else None
    option_identity = [
        {
            "record_id": row.get("record_id"),
            "account": row.get("account"),
            "broker": row.get("broker"),
            "symbol": row.get("symbol"),
            "option_type": row.get("option_type"),
            "strike": row.get("strike"),
            "multiplier": row.get("multiplier"),
            "expiration_ymd": row.get("expiration_ymd"),
            "currency": row.get("currency"),
            "contracts_open": row.get("contracts_open"),
            "status": row.get("status"),
        }
        for row in option_positions
    ]
    digest = hashlib.sha256(
        json.dumps(
            {
                "accounts": list(accounts),
                "scenario": scenario,
                "portfolio_snapshot_id": portfolio_snapshot.get("snapshot_id"),
                "pm_snapshot_id": portfolio_evidence.get("pm_snapshot_id"),
                "pm_observed_at": pm_observed_at,
                "futu_observed_at_by_account": futu_observed_at,
                **broker_metadata,
                "quote_observed_at_by_code": quote_observed_at,
                "fx_observation": portfolio_evidence.get("fx_observation"),
                "options_observed_at": options_observed_at,
                "option_identity": option_identity,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:20]
    return {
        "snapshot_id": f"assignment-{digest}",
        "scenario": scenario,
        "observed_at": options_observed_at,
        "portfolio_snapshot_id": portfolio_snapshot.get("snapshot_id"),
        "pm_snapshot_id": portfolio_evidence.get("pm_snapshot_id"),
        "pm_observed_at": pm_observed_at,
        "portfolio_observed_at": portfolio_observed_at,
        "futu_observed_at_by_account": futu_observed_at,
        **broker_metadata,
        "quote_observed_at_by_code": quote_observed_at,
        "fx_observation": portfolio_evidence.get("fx_observation"),
        "holdings_sources": portfolio_evidence.get("holdings_sources") or [],
        "pm_supplement": portfolio_evidence.get("pm_supplement") or {"enabled": False, "status": "disabled", "included_rows": 0},
        "options_observed_at": options_observed_at,
        "max_source_skew_seconds": (format(max_skew, ".6f") if max_skew is not None else None),
        "runtime_config": Path(runtime_config_name).name,
        "cash_snapshots": portfolio_evidence.get("cash_snapshots", {}),
    }


def _unavailable_evidence(
    message: str,
    *,
    accounts: Sequence[str],
    reason_code: str = "PORTFOLIO_EVIDENCE_UNAVAILABLE",
) -> dict[str, Any]:
    return {
        "schema_version": PORTFOLIO_EVIDENCE_VERSION,
        "success": True,
        "status": "unavailable",
        "freshness": {
            "status": "unavailable",
            "trust_status": "unavailable",
            "observed_at_utc": None,
            "dataset_ids": [],
            "reason_codes": [reason_code],
        },
        "retrieved_at_utc": datetime.now(timezone.utc).isoformat(),
        "scope": {
            "accounts": list(accounts),
            "reporting_currency": "CNY",
        },
        "snapshot": {},
        "holdings": [],
        "quotes": [],
        "account_status": [],
        "warnings": [message],
    }


def _amount(value: Any) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _build_rejected_quote_record(
    *,
    code: str,
    underlier: Any,
    observed: Any,
    source: str,
    reject_stage: str,
    reject_reason: str,
    evaluated_at_ms: int,
    calendar: Mapping[str, Any] | None = None,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    evaluated_dt = datetime.fromtimestamp(evaluated_at_ms / 1000, timezone.utc)
    raw_obs = observed.to_dict() if hasattr(observed, "to_dict") else {}
    raw_diag = getattr(observed, "raw_snapshot_diagnostics", None)
    diag = raw_diag if isinstance(raw_diag, Mapping) else {}
    raw_observed_at = raw_obs.get("observed_at_utc")
    wall_age = raw_obs.get("age_seconds")
    trading_age: float | None = None
    if raw_observed_at:
        try:
            obs_dt = datetime.fromisoformat(str(raw_observed_at))
            if wall_age is None:
                wall_age = round((evaluated_dt - obs_dt).total_seconds(), 3)
            if isinstance(calendar, Mapping):
                from domain.domain.performance.strategy_evaluation import intraday_trading_age_from_calendar

                trading_age = intraday_trading_age_from_calendar(
                    market=underlier.market,
                    observed_at_utc=obs_dt,
                    now_utc=evaluated_dt,
                    calendar=dict(calendar),
                    at_ms=evaluated_at_ms,
                )
        except Exception:
            trading_age = None
    return {
        "code": code,
        "provider_code": underlier.code,
        "market": underlier.market,
        "currency": underlier.currency,
        "source": source,
        "reject_stage": reject_stage,
        "reject_reason": reject_reason,
        "raw_price": raw_obs.get("last_price"),
        "raw_update_time": raw_obs.get("update_time"),
        "raw_observed_at_utc": raw_observed_at,
        "snapshot_requested_at_utc": getattr(observed, "snapshot_requested_at_utc", None),
        "snapshot_received_at_utc": getattr(observed, "snapshot_received_at_utc", None),
        "evaluated_at_utc": evaluated_dt.isoformat(),
        "wall_age_seconds": wall_age,
        "trading_age_seconds": trading_age,
        "market_state": raw_obs.get("market_state"),
        "sec_status": raw_obs.get("sec_status"),
        "suspension": raw_obs.get("suspension"),
        "bid_price": diag.get("bid_price"),
        "ask_price": diag.get("ask_price"),
        "bid_vol": diag.get("bid_vol"),
        "ask_vol": diag.get("ask_vol"),
        "spread_ratio": ((snapshot or {}).get("orderbook_evidence") or {}).get("spread_ratio"),
        "quote_rights_status": ((snapshot or {}).get("quote_rights_evidence") or {}).get("status"),
        "underlier_right": ((snapshot or {}).get("quote_rights_evidence") or {}).get("underlier_right"),
        "intraday_fallback_reject_reason": (snapshot or {}).get("intraday_fallback_reject_reason"),
        "prev_close_price": diag.get("prev_close_price"),
        "volume": diag.get("volume"),
        "fetch_diagnostics": list(getattr(observed, "fetch_diagnostics", None) or []),
    }


def _read_futu_quotes(
    codes: Sequence[str],
    *,
    runtime_config: Mapping[str, Any],
    contexts: Mapping[str, Mapping[str, Any]],
    fx_observation: Mapping[str, Any] | None = None,
    rejected_out: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read market prices for Futu symbols using the scenario FX observation."""

    if not codes:
        return [], []
    quote_port = resolve_market_quote_port(runtime_config)
    provider_name = quote_port.provider_name
    route = quote_port.resolve_route(runtime_config)
    if route.status == "missing":
        if provider_name != "opend":
            return [], [f"{provider_name} quote route unavailable"]
        endpoints = {
            (str(settings.get("host") or "").strip(), str(settings.get("port") or "").strip())
            for account in contexts
            for settings in [infer_futu_portfolio_settings(runtime_config, account=account)]
        }
        if len(endpoints) != 1:
            return [], ["Futu quote route unavailable: account endpoints conflict or are missing"]
        host, port = next(iter(endpoints))
        if not host or not port:
            return [], ["Futu quote route unavailable: account endpoint is missing"]
        route = MarketQuoteRoute(
            provider=provider_name,
            source=quote_port.source_name(),
            status="ok",
            opaque_binding={"host": str(host), "port": int(port)},
        )
    elif not route.ok:
        return [], [f"Futu quote route unavailable: {', '.join(route.errors)}"]
    underliers = {}
    warnings: list[str] = []
    for code in codes:
        try:
            underliers[code] = normalize_underlier(code, base_dir=repo_base())
        except ValueError:
            warnings.append(f"{code}: Futu quote symbol unsupported")
    if not underliers:
        return [], warnings
    observed_rates = fx_observation.get("rates") if isinstance(fx_observation, Mapping) else None
    rates: dict[str, Decimal] = {"CNY": Decimal(1)}
    if isinstance(observed_rates, Mapping):
        for currency in {item.currency for item in underliers.values()}:
            rate = _amount(observed_rates.get(f"{currency}CNY"))
            if rate is not None and rate > 0:
                rates[currency] = rate
    gateway = None
    quotes: list[dict[str, Any]] = []
    calendars: dict[str, Any] = {}
    quote_rights_cache: dict[str, Any] = {}
    fetch_limits = resolve_opend_fetch_limits(dict(runtime_config))
    now_ms = lambda: int(datetime.now(timezone.utc).timestamp() * 1000)
    try:
        gateway = quote_port.open_session(route, chain_cache=False)
        observations = {}
        for market in {item.market for item in underliers.values()}:
            observations.update(quote_port.get_underlier_observations(
                gateway, [item.code for item in underliers.values() if item.market == market],
                market=market, base_dir=repo_base(), snapshot_limit=fetch_limits.market_snapshot,
                snapshot_batch_size=DEFAULT_OPEND_BATCH_MARKET_SNAPSHOT,
            ))
        quote_source_default = (
            "futu_opend_market_snapshot" if provider_name == "opend" else f"{provider_name}_market_snapshot"
        )
        daily_close_source = (
            "futu_opend_daily_close" if provider_name == "opend" else f"{provider_name}_daily_close"
        )
        for code, underlier in underliers.items():
            observed = observations.get(underlier.code)
            stage = "observation_missing"
            snapshot: dict[str, Any] | None = None
            try:
                if observed is None:
                    raise ValueError("underlier_observation_missing")
                stage = "valuation_quote"
                snapshot = quote_port.get_stock_valuation_quote(
                    gateway, symbol=code, underlier=underlier, observation=observed,
                    base_dir=repo_base(), calendar_cache=calendars,
                    history_limit=fetch_limits.history_kline, now_ms=now_ms,
                    quote_rights_cache=quote_rights_cache, allow_intraday_live_book_mid=True,
                )
                stage = "revalidation"
                eval_ms = now_ms()
                reason = stock_valuation_quote_unavailable_reason(
                    snapshot, eval_ms, expected_currency=underlier.currency,
                    allow_intraday_live_book_mid=True)
                if reason:
                    raise ValueError(reason)
            except Exception as exc:
                warnings.append(f"{code}: Futu quote unavailable ({exc})")
                if rejected_out is not None:
                    rejected_out.append(
                        _build_rejected_quote_record(
                            code=code,
                            underlier=underlier,
                            observed=observed,
                            source=quote_source_default,
                            reject_stage=stage,
                            reject_reason=str(exc) or type(exc).__name__,
                            evaluated_at_ms=now_ms(),
                            snapshot=snapshot,
                            calendar=(
                                snapshot.get("session_calendar_evidence")
                                if isinstance(snapshot, Mapping) and isinstance(snapshot.get("session_calendar_evidence"), Mapping)
                                else calendars.get(underlier.market)
                            ),
                        )
                    )
                continue
            price = _amount(snapshot["spot"])
            observed_at = datetime.fromtimestamp(snapshot["quote_time_ms"] / 1000, timezone.utc).isoformat()
            rate = rates.get(underlier.currency)
            if rate is None:
                warnings.append(f"{code}: Futu quote FX evidence missing")
            calendar = None
            market_evidence = snapshot.get("market_evidence")
            if market_evidence:
                carry = market_evidence["closed_market_carry"]
                original_calendar = carry["calendars"][underlier.market]
                calendar = {
                    "market": underlier.market, "request_start": original_calendar["start"],
                    "request_end": original_calendar["end"],
                    "latest_trading_date": carry["daily_close"]["request"]["start"],
                    "coverage_complete": True, "pagination_complete": True, "page_count": 1,
                }
            quote = _valuation_quote(
                code, underlier.currency, price, rate, observed_at, underlier.market, calendar=calendar,
                source=(daily_close_source if market_evidence else quote_source_default),
            )
            quote["quote_observed_at_ms"] = snapshot["quote_observed_at_ms"]
            quote["quote_observation"] = snapshot["quote_observation"]
            if snapshot.get("snapshot_received_at_utc"):
                quote["snapshot_received_at_utc"] = snapshot["snapshot_received_at_utc"]
            if snapshot.get("session_calendar_evidence"):
                quote["session_calendar_evidence"] = snapshot["session_calendar_evidence"]
            if snapshot.get("price_field") == "bid_ask_mid":
                quote.update(price_field="bid_ask_mid", valuation_quality="intraday_live_book_mid", is_stale=False)
                for key in ("orderbook_evidence", "quote_rights_evidence", "snapshot_requested_at_utc"):
                    quote[key] = snapshot.get(key)
            if market_evidence:
                quote["market_evidence"] = market_evidence
            quotes.append(quote)
    except Exception as exc:
        warnings.append(f"Futu quote read failed: {exc}")
    finally:
        if gateway is not None:
            try:
                gateway.close()
            except Exception:
                pass
    return quotes, warnings


_REJECT_SCOPE_HELD_BASELINE = "held_baseline"
_REJECT_SCOPE_SUPPLEMENTAL_UNHELD = "supplemental_unheld"
_REJECT_SCOPE_PM_ONLY_DIRECT = "pm_only_held_direct_unquoted"
_VALID_REJECT_SCOPES = frozenset({
    _REJECT_SCOPE_HELD_BASELINE,
    _REJECT_SCOPE_SUPPLEMENTAL_UNHELD,
    _REJECT_SCOPE_PM_ONLY_DIRECT,
})
_RECOVERABLE_TRANSPORT_STOP_REASONS = frozenset({"time_budget", "max_attempts", "stop_monotonic"})


def _holding_row_is_stock(row: Mapping[str, Any]) -> bool:
    raw = str(row.get("asset_type") or row.get("type") or "").strip().lower()
    normalized = str(row.get("normalized_type") or "").strip().lower()
    return raw in {"a_stock", "hk_stock", "us_stock", "stock"} or normalized == "stock"


def _valuation_quote(code, currency, price, rate, observed_at, market, *, is_stale=False, calendar=None,
                     source="futu_opend_market_snapshot"):
    return {
        "code": code,
        "currency": currency,
        "price_native": str(price),
        "price_cny": str(price * rate) if rate is not None else None,
        "exchange_rate_to_cny": str(rate) if rate is not None else None,
        "source": source,
        "observed_at": observed_at,
        "is_stale": is_stale,
        "market": market,
        "valuation_quality": "closed_market_carried" if calendar else "stale" if is_stale else "fresh",
        "trading_calendar": calendar,
    }


def _rejected_quote_is_recoverable(record: Mapping[str, Any], *, expected_source: str) -> bool:
    if record.get("source") != expected_source:
        return False
    stage = str(record.get("reject_stage") or "").strip()
    reason = str(record.get("reject_reason") or "").strip()
    if stage == "observation_missing" and reason == "underlier_observation_missing":
        return True
    if stage in {"valuation_quote", "revalidation"} and reason == "underlier_quote_stale":
        return record.get("sec_status") == "NORMAL" and record.get("suspension") is False
    if stage == "revalidation" and reason == "quote_price_invalid":
        if record.get("raw_price") is not None:
            return False
        sec_status = record.get("sec_status")
        if sec_status not in (None, "", "NORMAL") or record.get("suspension") is True:
            return False
        code = canonical_symbol(record.get("code"))
        if not code:
            return False
        try:
            expected_provider_code = normalize_underlier(code, base_dir=repo_base()).code
        except ValueError:
            return False
        provider_code = str(record.get("provider_code") or "").strip().upper()
        if not provider_code or provider_code != expected_provider_code:
            return False
        snapshot_diags = [
            item
            for item in (record.get("fetch_diagnostics") or [])
            if isinstance(item, Mapping)
            and item.get("endpoint") == "get_snapshot"
            and str(item.get("symbol") or "").strip().upper() == provider_code
        ]
        if not snapshot_diags:
            return False
        return all(
            item.get("stop_reason") in _RECOVERABLE_TRANSPORT_STOP_REASONS
            for item in snapshot_diags
        )
    return False


def _existing_direct_quote_revalidation_reason(
    quote: Mapping[str, Any], *, now_utc: datetime,
) -> str | None:
    observed_dt = _iso_datetime(quote.get("observed_at"))
    quote_time_ms = int(observed_dt.timestamp() * 1000) if observed_dt is not None else None
    now_ms = int(now_utc.timestamp() * 1000)
    snapshot_view: dict[str, Any] = {
        "symbol": quote.get("code"),
        "spot": quote.get("price_native"),
        "currency": quote.get("currency"),
        "quote_time_ms": quote_time_ms,
        "quote_observed_at_ms": quote.get("quote_observed_at_ms"),
        "quote_observation": quote.get("quote_observation"),
        "snapshot_received_at_utc": quote.get("snapshot_received_at_utc"),
        "session_calendar_evidence": quote.get("session_calendar_evidence"),
        "market_evidence": quote.get("market_evidence"),
    }
    if quote.get("price_field") == "bid_ask_mid":
        snapshot_view.update(
            price_field="bid_ask_mid",
            quote_status="intraday_live_book_mid",
            orderbook_evidence=quote.get("orderbook_evidence"),
            quote_rights_evidence=quote.get("quote_rights_evidence"),
            snapshot_requested_at_utc=quote.get("snapshot_requested_at_utc"),
        )
    return stock_valuation_quote_unavailable_reason(
        snapshot_view,
        now_ms,
        expected_currency=quote.get("currency"),
        allow_intraday_live_book_mid=(quote.get("price_field") == "bid_ask_mid"),
    )


def _try_recover_symbol_quote(
    *,
    code: str,
    quotes: FrozenRequiredDataBatch,
    provider_name: str,
    route_host: str,
    route_port: int,
    quote_source: str,
    fx_rates: Mapping[str, Any],
    now_utc: datetime,
    expected_currency: str | None = None,
    prior_observed_at: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    try:
        entry, _ = quotes.resolve(code, now=now_utc)
    except FrozenRequiredDataUnavailable:
        return None
    contract = entry.get("expected_fetch_contract") if isinstance(entry, Mapping) else None
    if not isinstance(contract, Mapping):
        return None
    binding = contract.get("fetch_binding") or {}
    if (binding.get("source"), binding.get("host"), binding.get("port")) != (provider_name, route_host, route_port):
        return None
    try:
        underlier = normalize_underlier(code, base_dir=repo_base())
    except ValueError:
        return None
    raw = (contract.get("fetch_plan") or {}).get("underlier_observation") or {}
    if (
        not isinstance(raw, Mapping)
        or raw.get("schema_version") != OPENING_UNDERLIER_OBSERVATION_SCHEMA
        or str(raw.get("code") or "").strip().upper() != underlier.code
        or raw.get("market") != underlier.market
        or raw.get("status") != "ready"
    ):
        return None
    observed = normalize_underlier_observation(
        code=underlier.code,
        market=underlier.market,
        snapshot_row=raw,
        market_state_row=raw,
        now_utc=now_utc,
    )
    source_time = _iso_datetime(observed.observed_at_utc)
    price = _amount(observed.last_price)
    if (
        observed.status != "ready"
        or observed.sec_status != "NORMAL"
        or observed.suspension is not False
        or price is None
        or price <= 0
        or source_time is None
    ):
        return None
    age = (now_utc - source_time).total_seconds()
    if not 0 <= age <= 300:
        return None
    if prior_observed_at not in (None, ""):
        old_time = _iso_datetime(prior_observed_at)
        if old_time is None or source_time <= old_time:
            return None
    if expected_currency and normalize_currency(expected_currency) != underlier.currency:
        return None
    rate = Decimal(1) if underlier.currency == "CNY" else _amount(fx_rates.get(f"{underlier.currency}CNY"))
    if rate is None or rate <= 0:
        return None
    recovered_quote = _valuation_quote(
        code,
        underlier.currency,
        price,
        rate,
        observed.observed_at_utc,
        underlier.market,
        source=quote_source,
    )
    recovered_quote["quote_observed_at_ms"] = int(now_utc.timestamp() * 1000)
    recovered_quote["quote_observation"] = observed.to_dict()
    if entry.get("source_observed_at"):
        recovered_quote["snapshot_received_at_utc"] = entry["source_observed_at"]
    ref = {key: entry[key] for key in ("snapshot_id", "receipt_relpath", "receipt_hash", "payload_sha256")}
    return recovered_quote, ref


def recover_position_sizing_quotes(
    *,
    context: dict[str, Any],
    runtime_config: dict[str, Any],
    account: str,
    run_id: str,
    quotes: FrozenRequiredDataBatch,
) -> dict[str, Any]:
    """Revalue recoverable prepared rejections from same-run verified quotes without provider I/O.

    Enforces three orthogonal scopes:
    - Scope A (account-global non-recoverable blockers): fail closed immediately.
    - Scope B (direct held baseline rejections): all-or-nothing recovery.
    - Scope C (verified unheld watchlist rejections and waiting-aged optional quotes):
      per-symbol independent recovery or eviction so expired quotes never enter assignment.
    `pm_only_held_direct_unquoted` is intentionally excluded from recovery in this stage.
    """
    evidence = context.get("position_sizing_evidence")
    if not isinstance(evidence, dict) or evidence.get("scope", {}).get("accounts") != [account]:
        return context
    if evidence.get("status") not in {"complete", "partial"}:
        return context
    if not run_id or quotes.manifest.get("run_id") != run_id or not quotes.require_fresh:
        return context
    now = datetime.now(timezone.utc)
    if _broker_context_error(account, context, now_utc=now):
        return context
    pm_supplement = evidence.get("pm_supplement")
    if isinstance(pm_supplement, Mapping) and pm_supplement.get("enabled") is True:
        pm_freshness = pm_supplement.get("freshness")
        if (
            pm_supplement.get("status") != "complete"
            or not isinstance(pm_freshness, Mapping)
            or pm_freshness.get("status") != "fresh"
            or pm_freshness.get("trust_status") != "trusted"
        ):
            return context
    provider_name = resolve_market_data_provider_name(runtime_config)
    quote_source = "futu_opend_market_snapshot" if provider_name == "opend" else f"{provider_name}_market_snapshot"
    daily_close_source = "futu_opend_daily_close" if provider_name == "opend" else f"{provider_name}_daily_close"
    direct_sources = {quote_source, daily_close_source}
    route = project_market_quote_route_offline(runtime_config)
    if not route.ok:
        return context

    raw_rejected = evidence.get("rejected_quotes") or []
    if not isinstance(raw_rejected, list) or any(not isinstance(item, Mapping) for item in raw_rejected):
        return context
    held_rejected: list[Mapping[str, Any]] = []
    unheld_rejected: list[Mapping[str, Any]] = []
    pm_only_rejected: list[Mapping[str, Any]] = []
    for rec in raw_rejected:
        scope = rec.get("scope")
        if scope not in _VALID_REJECT_SCOPES:
            return context
        if scope == _REJECT_SCOPE_HELD_BASELINE:
            held_rejected.append(rec)
        elif scope == _REJECT_SCOPE_SUPPLEMENTAL_UNHELD:
            unheld_rejected.append(rec)
        else:
            pm_only_rejected.append(rec)

    freshness = evidence.get("freshness") or {}
    existing_warnings = list(evidence.get("warnings") or [])
    if evidence.get("status") == "partial":
        if not held_rejected or freshness.get("trust_status") != "partial":
            return context
        expected_warnings = {
            f"{rec['code']}: Futu quote unavailable ({rec['reject_reason']})"
            for rec in held_rejected
            if rec.get("code") and rec.get("reject_reason")
        }
        if (
            len(expected_warnings) != len(held_rejected)
            or set(existing_warnings) != expected_warnings
            or set(freshness.get("reason_codes") or []) != expected_warnings | {"SCENARIO_SOURCE_PARTIAL"}
        ):
            return context
    else:
        if (
            existing_warnings
            or held_rejected
            or freshness.get("status") != "fresh"
            or freshness.get("trust_status") != "trusted"
            or bool(freshness.get("reason_codes"))
        ):
            return context

    direct_binding = broker_capacity_binding(context)
    direct_key = (account, normalize_broker(direct_binding.get("broker_id")))
    held_direct_currencies: dict[str, str] = {}
    for row in (context.get("position_snapshot_input") or {}).get("rows") or []:
        if not isinstance(row, Mapping) or not isinstance(row.get("instrument_ref"), Mapping):
            continue
        inst = row["instrument_ref"]
        if inst.get("asset_type") != "stock":
            continue
        qty = _amount(row.get("quantity"))
        code = canonical_symbol(inst.get("symbol"))
        if code and qty is not None and qty != 0:
            held_direct_currencies[code] = normalize_currency(inst.get("currency"))
    held_direct_codes = set(held_direct_currencies) | {
        c for rec in held_rejected if (c := canonical_symbol(rec.get("code")))
    }
    pm_stock_codes = {
        c
        for row in (evidence.get("holdings") or [])
        if isinstance(row, Mapping)
        and (str(row.get("account") or "").strip().lower(), normalize_broker(row.get("broker"))) != direct_key
        and _holding_row_is_stock(row)
        and _amount(row.get("quantity")) not in (None, Decimal(0))
        and (c := canonical_symbol(row.get("code")))
    }

    fx_rates = evidence.get("fx_rates_to_cny") if isinstance(evidence.get("fx_rates_to_cny"), Mapping) else {}

    # Scope B: Direct-required baseline rejections (all-or-nothing).
    held_replacements: dict[str, dict[str, Any]] = {}
    refs: dict[str, dict[str, Any]] = {}
    for rec in held_rejected:
        code = canonical_symbol(rec.get("code"))
        if not code or not _rejected_quote_is_recoverable(rec, expected_source=quote_source):
            return context
        expected_ccy = held_direct_currencies.get(code) or rec.get("currency")
        if rec.get("currency") and held_direct_currencies.get(code) and normalize_currency(rec["currency"]) != held_direct_currencies[code]:
            return context
        recovered = _try_recover_symbol_quote(
            code=code,
            quotes=quotes,
            provider_name=provider_name,
            route_host=route.opaque_binding.get("host"),
            route_port=route.opaque_binding.get("port"),
            quote_source=quote_source,
            fx_rates=fx_rates,
            now_utc=now,
            expected_currency=expected_ccy,
            prior_observed_at=rec.get("raw_observed_at_utc"),
        )
        if recovered is None:
            return context
        held_replacements[code], refs[code] = recovered

    # Revalidate all unreplaced direct-source quotes belonging to held baseline stocks (direct or PM-held).
    held_baseline_codes = held_direct_codes | pm_stock_codes
    invalid_held_quotes: list[tuple[str, Mapping[str, Any], str]] = []
    for quote in evidence.get("quotes") or []:
        if not isinstance(quote, Mapping) or quote.get("source") not in direct_sources:
            continue
        code = canonical_symbol(quote.get("code"))
        if not code or code in held_replacements or code not in held_baseline_codes:
            continue
        reval_reason = _existing_direct_quote_revalidation_reason(quote, now_utc=now)
        if reval_reason is not None:
            invalid_held_quotes.append((code, quote, reval_reason))

    if invalid_held_quotes:
        if evidence.get("status") == "partial":
            return context
        # Native-complete evidence whose held direct quote aged out or lost qualification must fail closed.
        invalid_codes = {code for code, _, _ in invalid_held_quotes}
        remaining_quotes = [
            dict(q)
            for q in (evidence.get("quotes") or [])
            if isinstance(q, Mapping) and canonical_symbol(q.get("code") or q.get("symbol")) not in invalid_codes
        ]
        invalidation_warnings: list[str] = []
        updated_rejected: list[dict[str, Any]] = [dict(rec) for rec in raw_rejected]
        any_stale = False
        for code, quote, reval_reason in invalid_held_quotes:
            if "stale" in reval_reason:
                any_stale = True
            invalidation_warnings.append(f"{code}: Futu quote unavailable ({reval_reason})")
            updated_rejected.append(
                {
                    "code": code,
                    "market": quote.get("market"),
                    "currency": quote.get("currency"),
                    "source": quote.get("source"),
                    "reject_stage": "recovery_revalidation",
                    "reject_reason": reval_reason,
                    "raw_price": quote.get("price_native"),
                    "raw_observed_at_utc": quote.get("observed_at"),
                    "evaluated_at_utc": now.isoformat(),
                    "scope": (
                        _REJECT_SCOPE_HELD_BASELINE
                        if code in held_direct_codes
                        else _REJECT_SCOPE_PM_ONLY_DIRECT
                    ),
                }
            )
        quotes_by_code = {
            c: q
            for q in remaining_quotes
            if (c := canonical_symbol(q.get("code") or q.get("symbol")))
        }
        try:
            direct_rows, cash_issues = _broker_holdings(account, context, quotes_by_code, now_utc=now)
        except ValueError:
            direct_rows, cash_issues = [], []
        non_direct_rows = [
            dict(h)
            for h in (evidence.get("holdings") or [])
            if isinstance(h, Mapping)
            and (str(h.get("account") or "").strip().lower(), normalize_broker(h.get("broker"))) != direct_key
        ]
        all_warnings = list(dict.fromkeys(invalidation_warnings + cash_issues))
        invalidation_proof = {
            "run_id": run_id,
            "account": account,
            "evaluated_at_utc": now.isoformat(),
            "source_snapshot_id": evidence["snapshot"]["snapshot_id"],
            "invalidated_held_codes": sorted(invalid_codes),
        }
        degraded_evidence = {
            **evidence,
            "status": "partial",
            "warnings": all_warnings,
            "quotes": remaining_quotes,
            "rejected_quotes": updated_rejected,
            "holdings": direct_rows + non_direct_rows if direct_rows else list(evidence.get("holdings") or []),
            "freshness": {
                **freshness,
                "status": "stale" if any_stale else "unknown",
                "trust_status": "partial",
                "reason_codes": list(dict.fromkeys(["SCENARIO_SOURCE_PARTIAL"] + all_warnings)),
            },
            "snapshot": {**evidence["snapshot"], "snapshot_id": f"sizing-{canonical_sha256(invalidation_proof)}"},
        }
        return {**context, "position_sizing_evidence": degraded_evidence}

    # Scope C: Verified-unheld watchlist symbols (per-symbol independent recovery + waiting-aged eviction).
    unheld_replacements: dict[str, dict[str, Any]] = {}
    remaining_rejected: list[dict[str, Any]] = [dict(rec) for rec in pm_only_rejected]
    for rec in unheld_rejected:
        code = canonical_symbol(rec.get("code"))
        if not code or not _rejected_quote_is_recoverable(rec, expected_source=quote_source):
            remaining_rejected.append(dict(rec))
            continue
        recovered = _try_recover_symbol_quote(
            code=code,
            quotes=quotes,
            provider_name=provider_name,
            route_host=route.opaque_binding.get("host"),
            route_port=route.opaque_binding.get("port"),
            quote_source=quote_source,
            fx_rates=fx_rates,
            now_utc=now,
            expected_currency=rec.get("currency"),
            prior_observed_at=rec.get("raw_observed_at_utc"),
        )
        if recovered is None:
            remaining_rejected.append(dict(rec))
            continue
        unheld_replacements[code], refs[code] = recovered

    evicted_unheld_codes: set[str] = set()
    for quote in evidence.get("quotes") or []:
        if not isinstance(quote, Mapping) or quote.get("source") not in direct_sources:
            continue
        code = canonical_symbol(quote.get("code"))
        if not code or code in held_direct_codes or code in pm_stock_codes or code in unheld_replacements:
            continue
        reval_reason = _existing_direct_quote_revalidation_reason(quote, now_utc=now)
        if reval_reason is None:
            continue
        # Only a true staleness expiry with explicit normal security status may be replaced from the same-run batch;
        # otherwise evict so the expired quote cannot enter assignment calculations.
        obs = quote.get("quote_observation")
        sec_ok = (
            isinstance(obs, Mapping)
            and obs.get("sec_status") == "NORMAL"
            and obs.get("suspension") is False
        )
        recovered = (
            _try_recover_symbol_quote(
                code=code,
                quotes=quotes,
                provider_name=provider_name,
                route_host=route.opaque_binding.get("host"),
                route_port=route.opaque_binding.get("port"),
                quote_source=quote_source,
                fx_rates=fx_rates,
                now_utc=now,
                expected_currency=quote.get("currency"),
                prior_observed_at=quote.get("observed_at"),
            )
            if reval_reason == "underlier_quote_stale" and sec_ok
            else None
        )
        if recovered is not None:
            unheld_replacements[code], refs[code] = recovered
        else:
            evicted_unheld_codes.add(code)
            remaining_rejected.append(
                {
                    "code": code,
                    "market": quote.get("market"),
                    "currency": quote.get("currency"),
                    "source": quote.get("source"),
                    "reject_stage": "recovery_revalidation",
                    "reject_reason": "underlier_quote_stale_at_recovery",
                    "revalidation_reason": reval_reason,
                    "raw_price": quote.get("price_native"),
                    "raw_observed_at_utc": quote.get("observed_at"),
                    "evaluated_at_utc": now.isoformat(),
                    "scope": _REJECT_SCOPE_SUPPLEMENTAL_UNHELD,
                }
            )

    all_replacements = {**held_replacements, **unheld_replacements}
    if not all_replacements and not evicted_unheld_codes:
        return context

    # Replace uniquely by canonical symbol so recovered direct quotes are never shadowed by PM quotes.
    updated_quotes: list[dict[str, Any]] = [all_replacements[c] for c in sorted(all_replacements)]
    seen_codes = set(all_replacements) | evicted_unheld_codes
    for quote in evidence.get("quotes") or []:
        if not isinstance(quote, Mapping):
            continue
        code = canonical_symbol(quote.get("code") or quote.get("symbol"))
        if code and code in seen_codes:
            continue
        if code:
            seen_codes.add(code)
        updated_quotes.append(dict(quote))

    quotes_by_code = {
        code: q
        for q in updated_quotes
        if (code := canonical_symbol(q.get("code") or q.get("symbol")))
    }
    holdings, issues = _broker_holdings(account, context, quotes_by_code, now_utc=now)
    if issues:
        return context
    # Preserve non-direct PM holdings verbatim per design §6.1; domain explicit_rates revalues from unique quotes.
    non_direct_holdings = [
        dict(h)
        for h in (evidence.get("holdings") or [])
        if isinstance(h, Mapping)
        and (str(h.get("account") or "").strip().lower(), normalize_broker(h.get("broker"))) != direct_key
    ]
    recovered_evidence: dict[str, Any] = {
        **evidence,
        "status": "complete",
        "warnings": [],
        "quotes": updated_quotes,
        "rejected_quotes": remaining_rejected,
        "holdings": holdings + non_direct_holdings,
        "freshness": {**freshness, "status": "fresh", "trust_status": "trusted", "reason_codes": []},
    }
    if all_replacements:
        proof = {
            "run_id": run_id,
            "account": account,
            "evaluated_at_utc": now.isoformat(),
            "source_snapshot_id": evidence["snapshot"]["snapshot_id"],
            "recovered_scopes": {
                _REJECT_SCOPE_HELD_BASELINE: sorted(held_replacements),
                _REJECT_SCOPE_SUPPLEMENTAL_UNHELD: sorted(unheld_replacements),
            },
            "quotes": [all_replacements[c] for c in sorted(all_replacements)],
            "source_receipts": {c: refs[c] for c in sorted(refs)},
        }
        recovered_evidence["snapshot"] = {**evidence["snapshot"], "snapshot_id": f"sizing-{canonical_sha256(proof)}"}
        recovered_evidence["quote_recovery"] = proof
    else:
        eviction_proof = {
            "run_id": run_id,
            "account": account,
            "evaluated_at_utc": now.isoformat(),
            "source_snapshot_id": evidence["snapshot"]["snapshot_id"],
            "evicted_unheld_codes": sorted(evicted_unheld_codes),
        }
        recovered_evidence["snapshot"] = {**evidence["snapshot"], "snapshot_id": f"sizing-{canonical_sha256(eviction_proof)}"}
    return {**context, "position_sizing_evidence": recovered_evidence}


def _broker_evidence(
    accounts: Sequence[str],
    contexts: Mapping[str, Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    sources = sorted({broker_capacity_binding(context).get("broker_id", "unknown") for context in contexts.values()})
    source = sources[0] if len(sources) == 1 else "broker"
    observed = {
        account: (context.get("position_snapshot_input") or {}).get("observed_at_utc")
        for account, context in contexts.items()
    }
    now = now_utc or datetime.now(timezone.utc)
    errors = {
        account: portfolio_position_snapshot_errors(context, account=account, now_utc=now)
        + ([] if cash_snapshot_is_usable(context) else ["FUTU_CASH_SNAPSHOT_UNAVAILABLE" if context.get("portfolio_source_name") == "futu" else "BROKER_CASH_SNAPSHOT_UNAVAILABLE"])
        for account, context in contexts.items()
    }
    invalid_accounts = sorted(account for account, reasons in errors.items() if reasons)
    snapshot_ids = {
        account: (context.get("position_snapshot_input") or {}).get("snapshot_id")
        for account, context in contexts.items()
    }
    snapshot_id = hashlib.sha256(
        json.dumps({"observed": observed, "positions": snapshot_ids}, sort_keys=True, default=str).encode()
    ).hexdigest()[:20]
    observed_at = max((str(value) for value in observed.values() if value), default=None)
    return {
        "schema_version": PORTFOLIO_EVIDENCE_VERSION,
        "success": True,
        "status": "partial" if invalid_accounts else "complete",
        "freshness": {
            "status": "unknown" if invalid_accounts else "fresh",
            "trust_status": "partial" if invalid_accounts else "trusted",
            "observed_at_utc": observed_at,
            "dataset_ids": (["futu.positions", "futu.cash", "futu.market_snapshot"] if sources == ["futu"] else
                            [f"{provider}.{kind}" for provider in sources for kind in ("positions", "cash")] + ["shared.market_quotes"]),
            "reason_codes": sorted({reason for reasons in errors.values() for reason in reasons}),
        },
        "retrieved_at_utc": now.isoformat(),
        "scope": {"accounts": list(accounts), "reporting_currency": "CNY"},
        "snapshot": {"snapshot_id": f"{source}-{snapshot_id}", "observed_at": observed_at},
        "holdings": [],
        "quotes": [],
        "direct_broker_bindings": {
            account: broker_capacity_binding(context)
            for account, context in contexts.items() if not errors[account]
        },
        "account_status": [
            {"account": account, "status": "partial" if account in invalid_accounts else "complete"}
            for account in accounts
        ],
        "warnings": [
            f"{account}: {'Futu' if contexts[account].get('portfolio_source_name') == 'futu' else broker_capacity_binding(contexts[account]).get('broker_id', 'unknown')} portfolio evidence unavailable ({', '.join(errors[account])})"
            for account in invalid_accounts
        ],
    }


def _broker_context_error(
    account: str, context: Mapping[str, Any], *, now_utc: datetime | None = None,
) -> str | None:
    binding = broker_capacity_binding(context)
    if not binding or binding.get("status") != "available":
        return f"{account}: broker capacity authority unavailable"
    source = "Futu" if binding["broker_id"] == "futu" else binding["broker_id"]
    cash = context.get("cash_by_currency")
    snapshot = context.get("position_snapshot_input")
    if not isinstance(cash, Mapping) or not isinstance(snapshot, Mapping) or not isinstance(snapshot.get("rows"), list):
        return f"{account}: {source} cash or stock snapshot is missing"
    if not cash_snapshot_is_usable(context):
        return f"{account}: {source} cash snapshot is incomplete"
    errors = portfolio_position_snapshot_errors(
        context, account=account, now_utc=now_utc or datetime.now(timezone.utc),
    )
    if errors:
        return f"{account}: {source} stock snapshot unavailable ({', '.join(errors)})"
    return None


def _broker_cash_holdings(
    account: str, context: Mapping[str, Any], *, for_capacity: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    source = broker_capacity_binding(context)["broker_id"]
    broker = normalize_broker(source)
    label = "Futu" if source == "futu" else source
    cash = dict(context["cash_by_currency"])
    if source == "futu" and not for_capacity:
        cash = dict(context.get("cash_gross_by_currency", cash))
    elif source == "futu" and for_capacity:
        asgn_reserve = context.get("assignment_cash_reserve")
        if isinstance(asgn_reserve, Mapping) and asgn_reserve.get("status") == "available":
            for ccy, amt in (asgn_reserve.get("reserved_by_currency") or {}).items():
                code = normalize_currency(ccy)
                amt_dec = _amount(amt)
                if code and amt_dec is not None and amt_dec > 0:
                    cur_dec = _amount(cash.get(code, 0)) or Decimal(0)
                    cash[code] = float(cur_dec - amt_dec)
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    fx = context.get("exchange_rates")
    rates = fx.get("rates") if isinstance(fx, Mapping) else None
    valuation_missing = False
    cash_source = "futu_cash_including_mmf" if source == "futu" else "longbridge_available_cash"
    if source == "longbridge" and not for_capacity:
        fact = context.get("cash_valuation")
        if (isinstance(fact, Mapping) and fact.get("status") == "available"
                and fact.get("source") == "longbridge.account_balance.total_cash"
                and fact.get("scope") == "physical_account_aggregate"
                and fact.get("additive_with_cash_by_currency") is False
                and fact.get("errors") == [] and _amount(fact.get("amount")) is not None
                and normalize_currency(fact.get("currency"))
                and fact.get("source_observed_at") == context.get("cash_source_observed_at")
                and fact.get("source_observed_at")):
            cash = {fact["currency"]: fact["amount"]}
            cash_source = fact["source"]
        else:
            valuation_missing = True
            warnings.append(f"{account}: Longbridge total cash assets are unverified; available cash supports conservative coverage only")
    for currency, raw_amount in cash.items():
        code = normalize_currency(currency)
        amount = _amount(raw_amount)
        if not code or amount is None:
            raise ValueError(f"{account}: {label} cash row has invalid currency or amount")
        rate = Decimal(1) if code == "CNY" else _amount(rates.get(f"{code}CNY") if isinstance(rates, Mapping) else None)
        if rate is None or rate <= 0:
            warnings.append(f"{account}/{code}: {label} cash FX evidence missing")
            rate = None
        rows.append(
            {
                "account": account,
                "broker": broker,
                "code": f"{code}-CASH",
                "asset_type": "cash",
                "currency": code,
                "quantity": str(amount),
                "market_value_cny": str(amount * rate) if rate is not None else None,
                "source": cash_source,
                **({"asset_balance_status": "unavailable"} if valuation_missing else {}),
            }
        )
    return rows, warnings


def _broker_holdings(
    account: str,
    context: Mapping[str, Any],
    quotes: Mapping[str, Mapping[str, Any]],
    *, now_utc: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    if issue := _broker_context_error(account, context, now_utc=now_utc):
        raise ValueError(issue)
    source = broker_capacity_binding(context)["broker_id"]
    broker = normalize_broker(source)
    label = "Futu" if source == "futu" else source
    snapshot = context["position_snapshot_input"]
    rows, warnings = _broker_cash_holdings(account, context)
    for position in snapshot["rows"]:
        if not isinstance(position, Mapping) or not isinstance(position.get("instrument_ref"), Mapping):
            raise ValueError(f"{account}: {label} position snapshot row is invalid")
        instrument = position["instrument_ref"]
        if instrument.get("asset_type") != "stock":
            continue
        code = canonical_symbol(instrument.get("symbol"))
        shares = _amount(position.get("quantity"))
        side = position.get("position_side")
        if not code or shares is None or shares <= 0 or side not in {"long", "short"}:
            raise ValueError(f"{account}: {label} stock side, symbol or quantity is invalid")
        if side == "short":
            shares = -shares
        currency = normalize_currency(instrument.get("currency"))
        quote = quotes.get(code)
        price_cny = _amount(quote.get("price_cny")) if isinstance(quote, Mapping) else None
        if (
            not currency
            or not isinstance(quote, Mapping)
            or normalize_currency(quote.get("currency")) != currency
            or price_cny is None
            or price_cny <= 0
        ):
            price_cny = None
        source_row = position.get("source_row")
        rows.append(
            {
                "account": account,
                "broker": broker,
                "code": code,
                "name": source_row.get("stock_name") if isinstance(source_row, Mapping) else code,
                "asset_type": "stock",
                "currency": currency,
                "quantity": str(shares),
                "market_value_cny": str(shares * price_cny) if price_cny is not None else None,
                "source": f"{source}_positions",
            }
        )
    return rows, warnings


# Historical imports remain supported; the implementation is broker-neutral.
_futu_context_error = _broker_context_error
_futu_holdings = _broker_holdings
_futu_evidence = _broker_evidence


def query_portfolio_assignment_scenario(
    accounts: Sequence[str],
    *, scenario: str = "all_short",
) -> dict[str, Any]:
    """Read one current snapshot and return the assignment scenario.

    This public application function is read-only. It never applies assignment
    events or mutates portfolio holdings.
    """

    try:
        validate_assignment_scenario(scenario)
    except ValueError as exc:
        raise AssignmentScenarioInputError(str(exc)) from exc
    normalized_accounts = normalize_assignment_accounts(accounts)
    options_observed_at = datetime.now(timezone.utc).isoformat()
    ledger_fingerprints: dict[str, str] = {}
    using_default_loader = _load_runtime_and_positions is _DEFAULT_LOAD_RUNTIME_AND_POSITIONS
    try:
        if using_default_loader:
            option_positions, runtime_config_name, runtime_config, ledger_fingerprints = (
                _load_runtime_and_positions_with_fingerprints(normalized_accounts)
            )
        else:
            option_positions, runtime_config_name, runtime_config = _load_runtime_and_positions(normalized_accounts)
    except (AssignmentScenarioInputError, AgentToolError):
        raise
    except Exception as exc:
        evidence = _unavailable_evidence(
            f"option position ledger read failed: {exc}",
            accounts=normalized_accounts,
        )
        snapshot = _snapshot_payload(
            accounts=normalized_accounts,
            option_positions=[],
            portfolio_evidence=evidence,
            options_observed_at=options_observed_at,
            runtime_config_name="unknown",
            scenario=scenario,
        )
        return project_assignment_scenario(
            accounts=normalized_accounts,
            portfolio_evidence=evidence,
            option_positions=[],
            snapshot=snapshot,
            scenario=scenario,
        )
    option_positions = select_assignment_positions(
        option_positions, accounts=normalized_accounts, scenario=scenario,
    )
    runtime_root = Path(runtime_config_name).parent if Path(runtime_config_name).is_absolute() else repo_base()
    futu_contexts: dict[str, dict[str, Any]] = {}
    futu_error: str | None = None
    fx_snapshot: Mapping[str, Any] | None = None
    capacity_fx: Mapping[str, Any] | None = None
    try:
        fx_snapshot = current_exchange_rate_snapshot(
            cache_path=runtime_root / "output_shared" / "state" / "rate_cache.json",
            write_cache=False,
        )
        fx_observation = project_exchange_rate_snapshot(fx_snapshot, purpose="display")
        capacity_fx = project_exchange_rate_snapshot(fx_snapshot, purpose="capacity")
    except Exception:
        fx_observation = None
    provider = "futu"
    base_futu_contexts: dict[str, dict[str, Any]] = {}
    try:
        from src.application.assignment_cash_reserve_bridge import attach_futu_assignment_cash_reserve

        for account in normalized_accounts:
            provider = resolve_account_type(runtime_config, account=account)
            loaded_ctx = load_account_portfolio_context(
                runtime_config=runtime_config, market="富途" if provider == "futu" else provider,
                portfolio_source=provider,
                state_dir=runtime_root / "output_accounts" / account / "state",
                log=lambda _: None,
                fetch_futu_portfolio_context_fn=lambda **kw: require_broker_portfolio_port(
                    runtime_config, account=account, broker_id="futu",
                ).fetch_portfolio_context(**kw),
                exchange_rate_cache_path=runtime_root / "output_shared" / "state" / "rate_cache.json",
                write_cache=False, required_position_asset_types=("stock",),
                account=account,
                exchange_rate_observation=fx_observation,
            )
            base_futu_contexts[account] = loaded_ctx

        def _attach_reserves(
            contexts_map: Mapping[str, dict[str, Any]],
            expected_fps: Mapping[str, str],
        ) -> dict[str, dict[str, Any]]:
            attached: dict[str, dict[str, Any]] = {}
            for acct_name, ctx_item in contexts_map.items():
                if (
                    isinstance(ctx_item, dict)
                    and ctx_item.get("portfolio_source_name") == "futu"
                    and "assignment_cash_reserve" not in ctx_item
                ):
                    attached[acct_name] = attach_futu_assignment_cash_reserve(
                        context=ctx_item,
                        account=acct_name,
                        cfg=runtime_config,
                        base=runtime_root,
                        runtime_root=runtime_root,
                        persist=False,
                        expected_decision_state_fingerprint=expected_fps.get(acct_name),
                    )
                else:
                    attached[acct_name] = ctx_item
            return attached

        futu_contexts = _attach_reserves(base_futu_contexts, ledger_fingerprints)
        # If the option ledger drifted (e.g. open Short Put -> assigned) between T1 and T2,
        # perform one coherent re-read so option_positions and Bucket 3 come from the SAME ledger
        # snapshot and can never double-count the same contract.
        drifted_accounts = [
            acct_name
            for acct_name, ctx_item in futu_contexts.items()
            if isinstance(ctx_item, Mapping)
            and isinstance(ctx_item.get("assignment_cash_reserve"), Mapping)
            and ctx_item["assignment_cash_reserve"].get("reason") == "cash_position_snapshot_mismatch"
        ]
        if drifted_accounts and using_default_loader:
            re_positions, _re_cfg_name, _re_cfg, re_fps = (
                _load_runtime_and_positions_with_fingerprints(normalized_accounts)
            )
            option_positions = select_assignment_positions(
                re_positions, accounts=normalized_accounts, scenario=scenario,
            )
            futu_contexts = _attach_reserves(base_futu_contexts, re_fps)
    except Exception as exc:
        futu_error = f"{'Futu' if provider == 'futu' else provider} portfolio read failed: {exc}"
    evidence = collect_assignment_portfolio_evidence(
        accounts=normalized_accounts, runtime_config=runtime_config, futu_contexts=futu_contexts,
        option_positions=option_positions, fx_observation=fx_observation, capacity_fx=capacity_fx,
        fx_snapshot=fx_snapshot, futu_error=futu_error,
    )
    snapshot = _snapshot_payload(
        accounts=normalized_accounts,
        option_positions=option_positions,
        portfolio_evidence=evidence,
        options_observed_at=options_observed_at,
        runtime_config_name=runtime_config_name,
        scenario=scenario,
    )
    return project_assignment_scenario(
        accounts=normalized_accounts,
        portfolio_evidence=evidence,
        option_positions=option_positions,
        snapshot=snapshot,
        scenario=scenario,
    )



def collect_assignment_portfolio_evidence(
    *, accounts: Sequence[str], runtime_config: dict[str, Any],
    futu_contexts: Mapping[str, dict[str, Any]], option_positions: Sequence[Mapping[str, Any]],
    fx_observation: Mapping[str, Any] | None, capacity_fx: Mapping[str, Any] | None = None,
    fx_snapshot: Mapping[str, Any] | None = None, supplemental_codes: Sequence[str] = (),
    futu_error: str | None = None,
) -> dict[str, Any]:
    """Collect valuation once at the account preparation boundary, without cache writes."""
    normalized_accounts = normalize_assignment_accounts(accounts)
    evaluated_at = datetime.now(timezone.utc)
    if not futu_error and set(futu_contexts) != set(normalized_accounts):
        futu_error = "Broker portfolio account scope is incomplete"
    if not futu_error:
        for account, context in futu_contexts.items():
            if issue := _broker_context_error(account, context, now_utc=evaluated_at):
                futu_error = issue
                break
    direct_required_codes = {
        code
        for row in option_positions
        if (
            normalize_broker(row.get("broker")) == "富途"
            or normalize_broker(row.get("broker")) == normalize_broker(
                broker_capacity_binding(futu_contexts.get(str(row.get("account") or "").strip().lower(), {})).get("broker_id")
            )
        )
        and (code := canonical_symbol(row.get("symbol")))
    }
    if not futu_error:
        for context in futu_contexts.values():
            snapshot = context.get("position_snapshot_input")
            if isinstance(snapshot, Mapping):
                for row in snapshot.get("rows") or []:
                    if (
                        isinstance(row, Mapping)
                        and isinstance(row.get("instrument_ref"), Mapping)
                        and row["instrument_ref"].get("asset_type") == "stock"
                        and _amount(row.get("quantity")) != Decimal(0)
                        and (code := canonical_symbol(row["instrument_ref"].get("symbol")))
                    ):
                        direct_required_codes.add(code)
    supplemental_only_codes = {
        code
        for raw_code in supplemental_codes
        if (code := canonical_symbol(raw_code)) and code not in direct_required_codes
    }
    all_quote_codes = sorted(direct_required_codes | supplemental_only_codes)
    if not futu_error and len(all_quote_codes) > MAX_SUPPLEMENTAL_CODES:
        raise AssignmentScenarioInputError(f"portfolio references more than {MAX_SUPPLEMENTAL_CODES} underlyings")
    if futu_error:
        evidence = _unavailable_evidence(
            futu_error,
            accounts=normalized_accounts,
            reason_code="FUTU_PORTFOLIO_UNAVAILABLE" if all(context.get("portfolio_source_name") == "futu" for context in futu_contexts.values()) else "BROKER_PORTFOLIO_UNAVAILABLE",
        )
    else:
        include_pm = (
            isinstance(runtime_config.get("portfolio"), Mapping)
            and isinstance(runtime_config["portfolio"].get("holdings"), Mapping)
            and runtime_config["portfolio"]["holdings"].get("enabled") is True
        )
        evidence = _broker_evidence(normalized_accounts, futu_contexts, now_utc=evaluated_at)
        observed_rates = fx_observation.get("rates") if isinstance(fx_observation, Mapping) else None
        evidence["fx_rates_to_cny"] = dict(observed_rates) if isinstance(observed_rates, Mapping) else {}
        capacity_rates = capacity_fx.get("rates") if isinstance(capacity_fx, Mapping) else None
        evidence["capacity_fx_rates_to_cny"] = dict(capacity_rates) if isinstance(capacity_rates, Mapping) else {}
        evidence["fx_observation"] = {
            "source": fx_observation.get("source"),
            "timestamp": fx_observation.get("timestamp"),
            "status": exchange_rate_observation_status(fx_observation, max_age_hours=24),
            "snapshot_sha256": canonical_sha256(fx_snapshot) if fx_snapshot is not None else None,
            "evaluated_at_utc": fx_observation.get("evaluated_at_utc"),
            "calendar": fx_observation.get("calendar"),
            "pairs": fx_observation.get("pairs"),
        } if isinstance(fx_observation, Mapping) else {"status": "unavailable"}
        pm_holdings: list[Any] = []
        pm_issues: list[str] = []
        pm_status: str | None = None
        pm_inventory: dict[str, list[dict[str, Any]]] | None = None
        pm_counts: Mapping[str, Any] | None = None
        pm_quality: Mapping[str, Any] | None = None
        pm_quote_provenance: list[dict[str, Any]] = []
        pm_quotes: list[Mapping[str, Any]] = []
        try:
            if include_pm:
                pm_evidence = read_portfolio_valuation_evidence(
                    accounts=normalized_accounts,
                    supplemental_codes=[],
                    runtime_config=runtime_config,
                    holdings_scope="non_futu",
                )
                pm_inventory = non_futu_broker_inventory(pm_evidence, normalized_accounts)
                pm_counts = pm_evidence["scope"]["holding_counts"]
                if pm_evidence.get("status") not in {"complete", "partial"}:
                    raise ValueError("PM non-Futu valuation is unavailable")
                pm_holdings = list(pm_evidence.get("holdings") or [])
                pm_quotes = list(pm_evidence.get("quotes") or [])
                evidence["pm_snapshot_id"] = pm_evidence["snapshot"]["snapshot_id"]
                evidence["pm_observed_at"] = pm_evidence["snapshot"].get("observed_at") or pm_evidence["snapshot"].get(
                    "observed_at_utc"
                )
                pm_status = str(pm_evidence["status"])
                pm_issues.extend(pm_evidence.get("warnings") or [])
                pm_quality = pm_evidence.get("freshness") or {}
                pm_quote_provenance = [
                    {key: row.get(key) for key in ("code", "source", "fetched_at_utc", "cache_expires_at_utc", "market_as_of", "fx_evidence")}
                    for row in pm_evidence.get("quotes") or [] if isinstance(row, Mapping)
                ]
                if pm_status == "partial" or pm_quality.get("status") != "fresh" or pm_quality.get("trust_status") != "trusted":
                    pm_issues.append("PM non-Futu valuation evidence is partial")
        except AssignmentScenarioInputError:
            raise
        except (PortfolioEvidenceReadError, ValueError) as exc:
            pm_issues.append(str(exc))
        finally:
            direct_bindings = {account: broker_capacity_binding(context) for account, context in futu_contexts.items()}
            direct_keys = {(account, normalize_broker(binding["broker_id"])) for account, binding in direct_bindings.items()}
            pm_included = pm_excluded = 0
            included_pm_rows: list[dict[str, Any]] = []
            pm_row_issues: list[str] = []
            pm_stock_codes: set[str] = set()
            if include_pm and pm_status is not None:
                for row in pm_holdings:
                    if not isinstance(row, Mapping):
                        pm_row_issues.append("PM holding row is invalid; skipped")
                        continue
                    key = (str(row.get("account") or "").strip().lower(), normalize_broker(row.get("broker")))
                    if key in direct_keys:
                        pm_excluded += 1
                        continue
                    if not key[0] or not key[1]:
                        pm_row_issues.append("PM holding account or broker identity is missing")
                    row_copy = dict(row)
                    included_pm_rows.append(row_copy)
                    pm_included += 1
                    if _holding_row_is_stock(row_copy):
                        pm_qty = _amount(row_copy.get("quantity"))
                        if pm_qty is None:
                            pm_row_issues.append("PM stock holding quantity is missing or invalid")
                        elif pm_qty != Decimal(0):
                            code = canonical_symbol(row_copy.get("code"))
                            if not code:
                                pm_row_issues.append("PM stock holding symbol is missing or invalid")
                            else:
                                pm_stock_codes.add(code)

            pm_complete = (
                not include_pm
                or (
                    pm_status == "complete"
                    and not pm_issues
                    and not pm_row_issues
                    and isinstance(pm_quality, Mapping)
                    and pm_quality.get("status") == "fresh"
                    and pm_quality.get("trust_status") == "trusted"
                )
            )
            holdings_scope_complete = evidence.get("status") == "complete" and pm_complete
            # Exhaustive, mutually exclusive 4-state symbol classification after PM de-mirroring.
            symbol_reject_scope: dict[str, str] = {}
            pm_only_held_codes: set[str] = set()
            verified_unheld_codes: set[str] = set()
            for code in all_quote_codes:
                if code in direct_required_codes:
                    symbol_reject_scope[code] = _REJECT_SCOPE_HELD_BASELINE
                elif pm_complete and code in pm_stock_codes:
                    symbol_reject_scope[code] = _REJECT_SCOPE_PM_ONLY_DIRECT
                    pm_only_held_codes.add(code)
                elif holdings_scope_complete:
                    symbol_reject_scope[code] = _REJECT_SCOPE_SUPPLEMENTAL_UNHELD
                    verified_unheld_codes.add(code)
                else:
                    symbol_reject_scope[code] = _REJECT_SCOPE_HELD_BASELINE

            rejected_quotes: list[dict[str, Any]] = []
            futu_quotes, quote_issues = _read_futu_quotes(
                all_quote_codes,
                runtime_config=runtime_config,
                contexts=futu_contexts,
                fx_observation=fx_observation,
                rejected_out=rejected_quotes,
            )
            tagged_rejected_quotes: list[dict[str, Any]] = []
            rejected_codes: set[str] = set()
            for rec in rejected_quotes:
                if not isinstance(rec, Mapping):
                    continue
                rec_code = canonical_symbol(rec.get("code"))
                scope = symbol_reject_scope.get(rec_code, _REJECT_SCOPE_HELD_BASELINE) if rec_code else _REJECT_SCOPE_HELD_BASELINE
                tagged_rejected_quotes.append({**dict(rec), "scope": scope})
                if rec_code:
                    rejected_codes.add(rec_code)

            account_quote_warnings: list[str] = []
            supplemental_quote_issues: list[dict[str, Any]] = []
            for issue in quote_issues:
                matched_code: str | None = None
                if ": " in issue:
                    prefix = issue.split(": ", 1)[0]
                    cand = canonical_symbol(prefix)
                    if cand and cand in symbol_reject_scope:
                        matched_code = cand
                if matched_code is None:
                    account_quote_warnings.append(issue)
                    continue
                scope = symbol_reject_scope[matched_code]
                if scope == _REJECT_SCOPE_HELD_BASELINE:
                    account_quote_warnings.append(issue)
                elif scope == _REJECT_SCOPE_PM_ONLY_DIRECT:
                    if "FX evidence missing" in issue:
                        account_quote_warnings.append(issue)
                    else:
                        if matched_code not in rejected_codes:
                            tagged_rejected_quotes.append(
                                {
                                    "code": matched_code,
                                    "reject_stage": "direct_quote_unavailable",
                                    "reject_reason": issue.split(": ", 1)[1],
                                    "scope": _REJECT_SCOPE_PM_ONLY_DIRECT,
                                }
                            )
                            rejected_codes.add(matched_code)
                        if "symbol unsupported" in issue:
                            supplemental_quote_issues.append(
                                {
                                    "code": matched_code,
                                    "reason": "symbol_unsupported",
                                    "scope": _REJECT_SCOPE_PM_ONLY_DIRECT,
                                    "message": issue,
                                }
                            )
                else:
                    # Verified-unheld watchlist symbol failures stay isolated from account-level warnings.
                    if "FX evidence missing" in issue:
                        supplemental_quote_issues.append(
                            {
                                "code": matched_code,
                                "reason": "fx_evidence_missing",
                                "scope": _REJECT_SCOPE_SUPPLEMENTAL_UNHELD,
                                "message": issue,
                            }
                        )
                    elif "symbol unsupported" in issue:
                        supplemental_quote_issues.append(
                            {
                                "code": matched_code,
                                "reason": "symbol_unsupported",
                                "scope": _REJECT_SCOPE_SUPPLEMENTAL_UNHELD,
                                "message": issue,
                            }
                        )
                    elif matched_code not in rejected_codes:
                        tagged_rejected_quotes.append(
                            {
                                "code": matched_code,
                                "reject_stage": "direct_quote_unavailable",
                                "reject_reason": issue.split(": ", 1)[1],
                                "scope": _REJECT_SCOPE_SUPPLEMENTAL_UNHELD,
                            }
                        )
                        rejected_codes.add(matched_code)

            # Deduplicate quotes uniquely by canonical symbol; direct quotes take precedence,
            # and verified-unheld symbols never inherit stray PM quotes.
            combined_quotes: list[dict[str, Any]] = []
            seen_quote_codes: set[str] = set()
            for row in futu_quotes:
                if not isinstance(row, Mapping):
                    continue
                code = canonical_symbol(row.get("code") or row.get("symbol"))
                if code and code in seen_quote_codes:
                    continue
                if code:
                    seen_quote_codes.add(code)
                combined_quotes.append(dict(row))
            for row in pm_quotes:
                if not isinstance(row, Mapping):
                    continue
                code = canonical_symbol(row.get("code") or row.get("symbol"))
                if code and (code in seen_quote_codes or code in verified_unheld_codes):
                    continue
                if code:
                    seen_quote_codes.add(code)
                combined_quotes.append(dict(row))
            evidence["quotes"] = combined_quotes
            evidence["rejected_quotes"] = tagged_rejected_quotes
            if supplemental_quote_issues:
                evidence["supplemental_quote_issues"] = supplemental_quote_issues
            quotes: dict[str, Mapping[str, Any]] = {}
            for row in futu_quotes:
                if isinstance(row, Mapping) and (code := canonical_symbol(row.get("code") or row.get("symbol"))):
                    quotes.setdefault(code, row)
            holdings: list[dict[str, Any]] = []
            warnings = list(evidence.get("warnings") or []) + pm_issues + pm_row_issues + account_quote_warnings
            evaluated_at = datetime.now(timezone.utc)
            for account, context in futu_contexts.items():
                try:
                    rows, issues = _broker_holdings(account, context, quotes, now_utc=evaluated_at)
                except ValueError as exc:
                    evidence = _unavailable_evidence(
                        str(exc),
                        accounts=normalized_accounts,
                        reason_code="FUTU_PORTFOLIO_INVALID" if context.get("portfolio_source_name") == "futu" else "BROKER_PORTFOLIO_INVALID",
                    )
                    break
                holdings.extend(rows)
                warnings.extend(issues)
            else:
                holdings.extend(included_pm_rows)
                evidence["holdings"] = holdings
                evidence["holdings_sources"] = sorted({binding["broker_id"] for binding in direct_bindings.values()}) + (["pm_non_futu"] if include_pm and pm_status is not None else [])
                evidence["pm_supplement"] = {
                    "enabled": include_pm,
                    "status": pm_status or ("missing" if include_pm else "disabled"),
                    "included_rows": pm_included,
                    **({"excluded_direct_broker_rows": pm_excluded} if pm_excluded else {}),
                    "holding_counts": pm_counts,
                    "broker_inventory": pm_inventory,
                    "freshness": pm_quality,
                    "quote_provenance": pm_quote_provenance,
                }
                evidence["warnings"] = warnings
                if warnings and evidence.get("status") == "complete":
                    evidence["status"] = "partial"
                if warnings:
                    evidence["freshness"] = {
                        **(evidence.get("freshness") or {}),
                        "status": "stale" if evidence.get("freshness", {}).get("status") == "stale" or any(row.get("is_stale") for row in futu_quotes) else "fresh",
                        "trust_status": "partial",
                        "reason_codes": list(dict.fromkeys(["SCENARIO_SOURCE_PARTIAL"] + [str(item) for item in warnings])),
                    }
                evidence["futu_observed_at_by_account"] = {
                    account: context.get("source_observed_at") for account, context in futu_contexts.items()
                    if direct_bindings[account]["broker_id"] == "futu"
                }
                if futu_contexts:
                    def _capacity_reserves_usable(ctx: Mapping[str, Any]) -> bool:
                        if not withdrawal_reserve_is_usable(ctx) or not assignment_cash_reserve_is_usable(ctx):
                            return False
                        asgn = ctx.get("assignment_cash_reserve")
                        if isinstance(asgn, Mapping) and asgn.get("blocked_currencies"):
                            return False
                        return True

                    evidence["capacity_cash_holdings"] = [
                        row for account, context in futu_contexts.items()
                        if _capacity_reserves_usable(context)
                        for row in _broker_cash_holdings(account, context, for_capacity=True)[0]
                    ]
                    evidence["capacity_cash_unavailable_accounts"] = [
                        account for account, context in futu_contexts.items()
                        if not _capacity_reserves_usable(context)
                    ]
                    if evidence["capacity_cash_unavailable_accounts"]:
                        cap_reasons_by_account: dict[str, str] = {}
                        for acct_unavail in evidence["capacity_cash_unavailable_accounts"]:
                            ctx_u = futu_contexts.get(acct_unavail) or {}
                            asgn_u = ctx_u.get("assignment_cash_reserve")
                            wd_u = ctx_u.get("withdrawal_reserve")
                            if not assignment_cash_reserve_is_usable(ctx_u):
                                reason_u = str((asgn_u or {}).get("reason") or "assignment_cash_reserve_unavailable")
                            elif isinstance(asgn_u, Mapping) and asgn_u.get("blocked_currencies"):
                                reason_u = f"assignment_cash_reserve_blocked:{','.join(asgn_u['blocked_currencies'])}"
                            elif not withdrawal_reserve_is_usable(ctx_u):
                                reason_u = str((wd_u or {}).get("reason") or "withdrawal_reserve_unavailable")
                            else:
                                reason_u = "capacity_reserve_unavailable"
                            cap_reasons_by_account[acct_unavail] = reason_u
                        evidence["capacity_cash_unavailable_reasons"] = cap_reasons_by_account
                if any(binding["broker_id"] != "futu" for binding in direct_bindings.values()):
                    evidence["broker_observed_at_by_account"] = {
                        account: context.get("source_observed_at") for account, context in futu_contexts.items()
                    }

    evidence["cash_snapshots"] = {account: context.get("cash_snapshot") for account, context in futu_contexts.items()}
    return evidence



def prepare_position_sizing_evidence(
    *, context: dict[str, Any], runtime_config: dict[str, Any], account: str,
    fx_observation: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Attach sealed valuation facts without changing broker capacity authority."""
    symbols = runtime_config.get("symbols") or {}
    codes = list(symbols) if isinstance(symbols, Mapping) else [
        row.get("symbol") if isinstance(row, Mapping) else row for row in symbols
    ]
    evidence = collect_assignment_portfolio_evidence(
        accounts=[account], runtime_config=runtime_config, futu_contexts={account: context},
        option_positions=[], fx_observation=(project_exchange_rate_snapshot(fx_observation, purpose="display") if fx_observation is not None else None),
        capacity_fx=fx_observation,
        supplemental_codes=[code for code in codes if isinstance(code, str)],
    )
    return {**context, "position_sizing_evidence": evidence}

def render_assignment_scenario_text(result: Mapping[str, Any]) -> str:
    scope = result.get("scope") if isinstance(result.get("scope"), Mapping) else {}
    summary = result.get("summary") if isinstance(result.get("summary"), Mapping) else {}
    cash = result.get("cash_coverage") if isinstance(result.get("cash_coverage"), Mapping) else {}
    distribution = result.get("distribution") if isinstance(result.get("distribution"), Mapping) else {}
    snapshot = result.get("snapshot") if isinstance(result.get("snapshot"), Mapping) else {}
    supplement = snapshot.get("pm_supplement") if isinstance(snapshot.get("pm_supplement"), Mapping) else {}
    pm_counts = supplement.get("holding_counts") if isinstance(supplement.get("holding_counts"), Mapping) else {}
    excluded = sum(
        count.get("excluded_futu", 0) + count.get("excluded_unknown_broker", 0)
        for count in pm_counts.values() if isinstance(count, Mapping)
    )
    excluded += supplement.get("excluded_direct_broker_rows", 0)
    broker_coverage = any(source not in {"futu", "pm_non_futu"} for source in snapshot.get("holdings_sources", []))
    sizing = result.get("position_sizing") or {}
    lines = [
        "# 指派后资产分布（不含 Long Option）",
        "",
        f"- 状态：{result.get('status')}",
        f"- 账户：{', '.join(scope.get('accounts') or [])}",
        "- 指派假设：" + {
            "all_open_short_put_assigned": "仅全部未平 short Put 被指派",
            "all_open_short_call_assigned": "仅全部未平 short Call 被指派",
            "all_open_short_put_and_call_assigned": "全部未平 short Put 和 short Call 被指派",
        }.get(scope.get("scenario"), "全部未平 short Put 和 short Call 被指派"),
        f"- PM 非富途补充：{'启用' if supplement.get('enabled') else '关闭'}（{supplement.get('status', 'disabled')}）；纳入 {supplement.get('included_rows', 0)} 行，排除 {excluded} 行",
        (
            f"- 全部券商指派：{summary.get('assignment_count', 0)} 笔"
            f"（CSP {summary.get('short_put_count', 0)}；"
            f"CC {summary.get('short_call_count', 0)}）"
        ),
        "",
        "## 券商期权资金覆盖（跨账户、币种 CNY 经济汇总）" if broker_coverage else "## 仅富途期权资金覆盖（跨账户、币种 CNY 经济汇总）",
        "",
        *( ["- 资金能力汇率：不可用"] if cash.get("fx_status") == "unavailable" else [] ),
        f"- {'可用现金（保守覆盖）' if broker_coverage else '现金 + MMF'}：{cash.get('available_cash_and_mmf_cny') or '-'}",
        f"- {'券商' if broker_coverage else '富途'} CSP 指派需求：{cash.get('gross_put_requirement_cny') or '-'}",
        f"- CC 回款：{cash.get('call_assignment_inflow_cny') or '-'}",
        f"- 指派后净现金（估算）：{cash.get('ending_cash_net_estimated_cny') or '-'}",
        f"- 终局资金缺口：{cash.get('terminal_funding_gap_cny') or '-'}",
        "",
        "## 指派后分布",
        "",
        "| 类别 | CNY 市值/负债 | 正资产权重 |",
        "|---|---:|---:|",
    ]
    for row in distribution.get("by_category") or []:
        lines.append(
            f"| {row.get('category')} | {row.get('value_cny') or '-'} | {row.get('weight_of_gross_assets') or '-'} |"
        )
    lines.extend(
        [
            "",
            f"- 正资产：{distribution.get('gross_assets_cny') or '-'}",
            f"- 负债：{distribution.get('liabilities_cny') or '-'}",
            f"- 净资产：{distribution.get('net_assets_cny') or '-'}",
        ]
    )
    warnings = list(result.get("warnings") or [])
    if warnings:
        lines.extend(["", "## 告警", ""])
        lines.extend(f"- {item}" for item in warnings)
    lines.extend(["", "## 仓位（非期权净资产，指派费用前）", f"- 情景后净资产（CNY）：{sizing.get('net_assets_cny') or '暂不可用'}"])
    for code, weight in (sizing.get("weight_of_net_assets_by_symbol") or {}).items():
        lines.append(f"- {code}：{float(weight) * 100:.1f}%" if weight is not None else f"- {code}：暂不可用")
    return "\n".join(lines) + "\n"


__all__ = [
    "AssignmentScenarioInputError",
    "PortfolioEvidenceReadError",
    "normalize_assignment_accounts",
    "query_portfolio_assignment_scenario",
    "read_portfolio_valuation_evidence",
    "render_assignment_scenario_text",
]
