from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from src.application.expiration_normalization import normalize_expiration_ymd
from src.application.opend_call_coordinator import rate_limited_opend_call
from src.application.opend_fetch_config import OpenDEndpointRateLimit, OpenDFetchLimits
from src.application.opend_utils import get_trading_date, normalize_underlier
from src.application.opend_expiration_cache import (
    load_option_expiration_cache,
    option_expiration_cache_path,
    save_option_expiration_cache,
)
from src.application.option_chain_fetching import (
    OptionChainFetchRequest,
    OptionChainFetchResult,
    fetch_option_chains,
    prune_option_chain_cache,
)
from src.infrastructure.futu_gateway import build_ready_futu_quote_gateway, retry_futu_gateway_call
from src.infrastructure.fetch_control import check_fetch_control


REPO_ROOT = Path(__file__).resolve().parents[2]

ExpirationDiscoveryOutcome = Literal[
    "success_rows",
    "success_empty",
    "provider_error",
    "parse_error",
]


class OptionExpirationParseError(RuntimeError):
    """The provider call completed but its expiration payload was invalid."""


_EXPIRATION_GATEWAY_OPENER: ContextVar[Callable[..., Any] | None] = ContextVar(
    "expiration_gateway_opener", default=None,
)


@contextmanager
def _use_pooled_expiration_gateway(opener: Callable[..., Any]) -> Iterator[None]:
    token = _EXPIRATION_GATEWAY_OPENER.set(opener)
    try:
        yield
    finally:
        _EXPIRATION_GATEWAY_OPENER.reset(token)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class OptionExpirationDiscoveryResult:
    outcome: ExpirationDiscoveryOutcome
    reason_code: str | None
    expirations: list[str]
    observed_at_utc: str | None
    completed_at_utc: str
    request_identity: dict[str, Any]
    error: str | None = None

    @property
    def complete(self) -> bool:
        return self.outcome in {"success_rows", "success_empty"}

    def to_debug_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "expirations": list(self.expirations),
            "observed_at_utc": self.observed_at_utc,
            "completed_at_utc": self.completed_at_utc,
            "request_identity": dict(self.request_identity),
            "error": self.error,
        }


@dataclass(frozen=True)
class SymbolOptionChainResult:
    rows: list[dict[str, Any]]
    expirations_all: list[str]
    expirations_pick: list[str]
    fetch_meta: dict[str, Any]
    frame: Any | None = None


def prune_chain_cache(base_dir: Path, keep_days: int) -> None:
    try:
        prune_option_chain_cache(base_dir, keep_days)
    except Exception:
        pass


def _strict_iso_date(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} is invalid")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} is invalid") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field_name} is invalid")
    return value


def list_option_expirations(
    symbol: str,
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    base_dir: Path | None = None,
    expiration_max_wait_sec: float = 30.0,
    expiration_window_sec: float = 30.0,
    expiration_max_calls: int = 60,
    asof_date: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[str]:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    effective_base_dir = Path(base_dir) if base_dir is not None else REPO_ROOT
    underlier = normalize_underlier(symbol, base_dir=effective_base_dir)
    resolved_asof_date = _strict_iso_date(
        (
            get_trading_date(underlier.market).isoformat()
            if asof_date is None
            else asof_date
        ),
        field_name="option expiration as-of date",
    )
    port = int(port)
    cache_path = option_expiration_cache_path(
        effective_base_dir, underlier.code, resolved_asof_date,
    )
    cached = load_option_expiration_cache(cache_path, asof_date=resolved_asof_date)
    if cached is not None:
        check_fetch_control(deadline, cancelled)
        return cached
    pooled_opener = _EXPIRATION_GATEWAY_OPENER.get()
    gateway = (
        pooled_opener(host=host, port=port, chain_cache=False, **controls)
        if pooled_opener is not None else
        build_ready_futu_quote_gateway(
            host=host, port=port, is_option_chain_cache_enabled=False, **controls,
        )
    )
    try:
        expiration_limit = OpenDFetchLimits.from_flat_kwargs(
            expiration_max_wait_sec=expiration_max_wait_sec,
            expiration_window_sec=expiration_window_sec,
            expiration_max_calls=expiration_max_calls,
        ).option_expiration
        result = list_option_expirations_with_gateway(
            gateway,
            underlier_code=underlier.code,
            base_dir=effective_base_dir,
            asof_date=resolved_asof_date,
            expiration_limit=expiration_limit,
            retry_call=retry_futu_gateway_call,
            rate_limited_call=rate_limited_opend_call,
            **controls,
        )
        mark_success = getattr(pooled_opener, "mark_success", None)
        if callable(mark_success):
            mark_success()
        return result
    except Exception as exc:
        mark_failure = getattr(pooled_opener, "mark_failure", None)
        if callable(mark_failure):
            mark_failure(exc)
        raise
    finally:
        if pooled_opener is None:
            try:
                gateway.close()
            except Exception:
                pass


def discover_option_expirations(
    symbol: str,
    *,
    source: str = "futu",
    host: str = "127.0.0.1",
    port: int = 11111,
    base_dir: Path | None = None,
    expiration_max_wait_sec: float = 30.0,
    expiration_window_sec: float = 30.0,
    expiration_max_calls: int = 60,
    list_expirations_fn: Callable[..., list[str]] | None = None,
    trading_date: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> OptionExpirationDiscoveryResult:
    """Return the typed result of the scheduled expiration observation."""

    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    effective_base_dir = Path(base_dir) if base_dir is not None else REPO_ROOT
    try:
        underlier = normalize_underlier(symbol, base_dir=effective_base_dir)
        resolved_trading_date = _strict_iso_date(
            (
                get_trading_date(underlier.market).isoformat()
                if trading_date is None
                else trading_date
            ),
            field_name="option expiration trading date",
        )
    except Exception as exc:
        completed_at = _utc_now_iso()
        return OptionExpirationDiscoveryResult(
            outcome="parse_error",
            reason_code="request_identity_invalid",
            expirations=[],
            observed_at_utc=None,
            completed_at_utc=completed_at,
            request_identity={
                "symbol": str(symbol or "").strip().upper(),
                "underlier": None,
                "source": str(source or "").strip().lower(),
                "host": str(host),
                "port": int(port),
                "trading_date": None,
            },
            error=f"{type(exc).__name__}: {exc}",
        )

    identity = {
        "symbol": str(symbol or "").strip().upper(),
        "underlier": underlier.code,
        "source": str(source or "").strip().lower(),
        "host": str(host),
        "port": int(port),
        "trading_date": resolved_trading_date,
    }
    fetch = list_expirations_fn or list_option_expirations
    try:
        raw_expirations = fetch(
            symbol,
            host=host,
            port=int(port),
            base_dir=effective_base_dir,
            expiration_max_wait_sec=expiration_max_wait_sec,
            expiration_window_sec=expiration_window_sec,
            expiration_max_calls=expiration_max_calls,
            asof_date=resolved_trading_date,
            **controls,
        )
        check_fetch_control(deadline, cancelled)
        observed_at = _utc_now_iso()
        if not isinstance(raw_expirations, list):
            raise OptionExpirationParseError(
                "option expiration discovery did not return a list"
            )
        expirations: list[str] = []
        for value in raw_expirations:
            normalized = normalize_expiration_ymd(value)
            if not normalized:
                raise OptionExpirationParseError(
                    f"invalid option expiration value: {value!r}"
                )
            if normalized not in expirations:
                expirations.append(normalized)
        expirations.sort()
        completed_at = _utc_now_iso()
        return OptionExpirationDiscoveryResult(
            outcome=("success_rows" if expirations else "success_empty"),
            reason_code=(None if expirations else "no_expirations"),
            expirations=expirations,
            observed_at_utc=observed_at,
            completed_at_utc=completed_at,
            request_identity=identity,
        )
    except OptionExpirationParseError as exc:
        return OptionExpirationDiscoveryResult(
            outcome="parse_error",
            reason_code="expiration_response_invalid",
            expirations=[],
            observed_at_utc=None,
            completed_at_utc=_utc_now_iso(),
            request_identity=identity,
            error=f"{type(exc).__name__}: {exc}",
        )
    except Exception as exc:
        check_fetch_control(deadline, cancelled)
        return OptionExpirationDiscoveryResult(
            outcome="provider_error",
            reason_code="expiration_discovery_failed",
            expirations=[],
            observed_at_utc=None,
            completed_at_utc=_utc_now_iso(),
            request_identity=identity,
            error=f"{type(exc).__name__}: {exc}",
        )


def list_option_expirations_with_gateway(
    gateway: Any,
    *,
    underlier_code: str,
    base_dir: Path,
    expiration_limit: OpenDEndpointRateLimit,
    no_retry: bool = False,
    retry_max_attempts: int = 4,
    retry_time_budget_sec: float = 8.0,
    retry_base_delay_sec: float = 0.8,
    retry_max_delay_sec: float = 6.0,
    retry_call: Callable[..., Any] = retry_futu_gateway_call,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
    asof_date: str | None = None,
    use_cache: bool = True,
    metrics: dict[str, Any] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[str]:
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    cache_path = None
    if use_cache and asof_date:
        cache_path = option_expiration_cache_path(base_dir, underlier_code, str(asof_date))
        cached = load_option_expiration_cache(cache_path, asof_date=str(asof_date))
        if cached is not None:
            _increment_metric(metrics, "expiration_cache_hits")
            return cached

    def _call_expiration_dates() -> Any:
        check_fetch_control(deadline, cancelled)
        _increment_metric(metrics, "expiration_opend_calls")
        result = gateway.get_option_expiration_dates(underlier_code, **controls)
        check_fetch_control(deadline, cancelled)
        return result

    df_e = retry_call(
        "get_option_expiration_date",
        lambda: rate_limited_call(
            base_dir=base_dir,
            endpoint="option_expiration",
            **expiration_limit.call_kwargs(),
            call=_call_expiration_dates,
            **controls,
        ),
        no_retry=no_retry,
        retry_max_attempts=retry_max_attempts,
        retry_time_budget_sec=retry_time_budget_sec,
        retry_base_delay_sec=retry_base_delay_sec,
        retry_max_delay_sec=retry_max_delay_sec,
        quiet=False,
        **controls,
    )
    check_fetch_control(deadline, cancelled)
    import pandas as pd

    if not isinstance(df_e, pd.DataFrame):
        raise OptionExpirationParseError(
            "option expiration response must be a DataFrame"
        )
    if df_e.empty:
        return []
    if "strike_time" not in df_e.columns:
        raise OptionExpirationParseError(
            "option expiration response is missing strike_time"
        )
    expirations: list[str] = []
    for value in df_e["strike_time"].tolist():
        normalized = normalize_expiration_ymd(value)
        if not normalized:
            raise OptionExpirationParseError(
                f"invalid option expiration value: {value!r}"
            )
        if normalized not in expirations:
            expirations.append(normalized)
    expirations.sort()
    if cache_path is not None and asof_date:
        save_option_expiration_cache(
            cache_path,
            asof_date=str(asof_date),
            underlier_code=underlier_code,
            expirations=expirations,
        )
    return expirations


def select_symbol_expirations(
    *,
    expirations_all: list[str],
    explicit_expirations_norm: list[str],
    limit_expirations: int | None,
    min_dte: int | None,
    max_dte: int | None,
    today: date,
) -> list[str]:
    expirations_pick0 = list(expirations_all)
    if expirations_all and (not explicit_expirations_norm) and ((min_dte is not None) or (max_dte is not None)):
        try:
            filtered = []
            for exp in expirations_all:
                try:
                    exp_date = datetime.fromisoformat(str(exp)[:10]).date()
                    dte = int((exp_date - today).days)
                    if (min_dte is not None) and (dte < int(min_dte)):
                        continue
                    if (max_dte is not None) and (dte > int(max_dte)):
                        continue
                    filtered.append(str(exp)[:10])
                except Exception:
                    continue
            expirations_pick0 = filtered
        except Exception as exc:
            raise RuntimeError("failed to filter option expirations by DTE") from exc

    if explicit_expirations_norm:
        return expirations_pick0
    if limit_expirations and expirations_pick0:
        return expirations_pick0[: int(limit_expirations)]
    return expirations_pick0


def fetch_symbol_option_chain(
    *,
    gateway: Any,
    request: Any,
    underlier_code: str,
    today: date,
    explicit_expirations_norm: list[str],
    limits: OpenDFetchLimits,
    retry_call: Callable[..., Any] = retry_futu_gateway_call,
    rate_limited_call: Callable[..., Any] = rate_limited_opend_call,
) -> SymbolOptionChainResult:
    deadline = getattr(request, "deadline", None)
    cancelled = getattr(request, "cancelled", None)
    check_fetch_control(deadline, cancelled)
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    expiration_fetch_meta: dict[str, Any] = {
        "expiration_opend_calls": 0,
        "expiration_cache_hits": 0,
    }
    if explicit_expirations_norm:
        expirations_all = list(explicit_expirations_norm)
    else:
        expirations_all = list_option_expirations_with_gateway(
            gateway,
            underlier_code=underlier_code,
            base_dir=request.effective_base_dir,
            expiration_limit=limits.option_expiration,
            no_retry=bool(request.no_retry),
            retry_max_attempts=int(request.retry_max_attempts),
            retry_time_budget_sec=float(request.retry_time_budget_sec),
            retry_base_delay_sec=float(request.retry_base_delay_sec),
            retry_max_delay_sec=float(request.retry_max_delay_sec),
            retry_call=retry_call,
            rate_limited_call=rate_limited_call,
            asof_date=today.isoformat(),
            metrics=expiration_fetch_meta,
            **controls,
        )

    expirations_pick = select_symbol_expirations(
        expirations_all=expirations_all,
        explicit_expirations_norm=explicit_expirations_norm,
        limit_expirations=request.limit_expirations,
        min_dte=request.min_dte,
        max_dte=request.max_dte,
        today=today,
    )

    effective_policy = "force_refresh" if request.chain_cache_force_refresh else str(request.freshness_policy or "cache_first")
    if not expirations_pick:
        fetch_result = OptionChainFetchResult(
            rows=[],
            from_cache_expirations=[],
            fetched_expirations=[],
            opend_call_count=0,
            rate_gate_wait_sec=0.0,
            status="ok",
            error_code=None,
            errors=[],
            expiration_statuses={},
            source_outcome="success_empty",
            reason_code="no_expirations",
        )
    else:
        fetch_result = fetch_option_chains(
            gateway=gateway,
            request=OptionChainFetchRequest(
                symbol=request.symbol,
                underlier_code=underlier_code,
                expirations=list(expirations_pick),
                host=request.host,
                port=int(request.port),
                option_types=request.option_types,
                strike_windows=request.side_strike_windows or {},
                base_dir=request.effective_base_dir,
                asof_date=today.isoformat(),
                freshness_policy=effective_policy if effective_policy in {"cache_first", "refresh_missing", "force_refresh"} else "cache_first",
                chain_cache=bool(request.chain_cache),
                max_wait_sec=limits.option_chain.max_wait_sec,
                window_sec=limits.option_chain.window_sec,
                max_calls=limits.option_chain.max_calls,
                is_force_refresh=bool(request.chain_cache_force_refresh or effective_policy == "force_refresh"),
                no_retry=bool(request.no_retry),
                retry_max_attempts=int(request.retry_max_attempts),
                retry_time_budget_sec=float(request.retry_time_budget_sec),
                retry_base_delay_sec=float(request.retry_base_delay_sec),
                retry_max_delay_sec=float(request.retry_max_delay_sec),
                **controls,
            ),
            retry_call=retry_call,
        )

    fetch_meta = dict(fetch_result.to_meta())
    fetch_meta.update(expiration_fetch_meta)
    completed_at = datetime.now(timezone.utc).isoformat()
    fetch_meta["source_observed_at"] = completed_at
    fetch_meta["completed_at_utc"] = completed_at
    return SymbolOptionChainResult(
        rows=fetch_result.rows,
        expirations_all=expirations_all,
        expirations_pick=expirations_pick,
        fetch_meta=fetch_meta,
        frame=fetch_result.frame,
    )


def _increment_metric(metrics: dict[str, Any] | None, key: str, value: int = 1) -> None:
    if metrics is None:
        return
    try:
        metrics[key] = int(metrics.get(key) or 0) + int(value)
    except Exception:
        metrics[key] = int(value)
