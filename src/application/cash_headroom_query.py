#!/usr/bin/env python3
"""查询 CSP 担保占用与可用现金。"""

from __future__ import annotations

from src.application.runtime_paths import resolve_runtime_root
from src.infrastructure.exchange_rates import shared_exchange_rate_cache_path

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from domain.domain.cash_occupancy import project_cash_occupancy
from domain.domain.cash_secured_utils import (
    cash_secured_unavailable_for_cash_snapshot,
    normalize_cash_secured_by_symbol_by_ccy,
    normalize_cash_secured_total_by_ccy,
)
from src.application.scheduled_market_calendar import scheduled_market_day_status
from src.application.cash_totals import sum_by_currency_to_cny as _sum_by_currency_to_cny
from src.application.config_loader import resolve_data_config_path
from src.application.config_sections import normalize_portfolio_broker_config
from src.application.account_config import resolve_account_type, resolve_account_broker
from src.infrastructure.exchange_rates import (
    get_exchange_rates_or_fetch_latest,
)
from src.application.positions.context_builder import build_context as build_option_positions_context
from src.application.futu_portfolio_context import fetch_futu_portfolio_context
from src.application.ledger.api import list_position_lot_snapshots, read_position_query_ledger
from src.application.portfolio_context_service import load_account_portfolio_context, cash_snapshot_is_usable, withdrawal_reserve_is_usable


def load_json(path: Path) -> dict:
    if not path.exists() or path.stat().st_size <= 0:
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def money(v: float | None, currency: str = "USD") -> str:
    if v is None:
        return "-"
    if currency.upper() in ("USD",):
        return f"${v:,.2f}"
    if currency.upper() in ("CNY", "RMB"):
        return f"¥{v:,.2f}"
    return f"{v:,.2f} {currency.upper()}"


def _resolve_runtime_config_path(*, base: Path, config: str | Path | None) -> Path | None:
    if config is None or not str(config).strip():
        return None
    path = Path(config)
    if not path.is_absolute():
        path = (base / path).resolve()
    return path


def _normalize_runtime_config(cfg: dict) -> dict:
    out = dict(cfg or {})
    if 'templates' in out and 'profiles' not in out:
        out['profiles'] = out.get('templates')
    if 'symbols' in out and 'watchlist' not in out:
        out['watchlist'] = out.get('symbols')
    return normalize_portfolio_broker_config(out)


def _load_runtime_config(
    *,
    base: Path,
    config: str | Path | None,
    runtime_config: dict | None,
) -> dict:
    if isinstance(runtime_config, dict):
        return _normalize_runtime_config(dict(runtime_config))

    cfg_path = _resolve_runtime_config_path(base=base, config=config)
    if cfg_path is None:
        return {}

    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
    if not isinstance(cfg, dict):
        raise SystemExit('[CONFIG_ERROR] runtime config must be a JSON object')
    return _normalize_runtime_config(cfg)


def _load_option_position_records(data_config_path: Path, *, account: str | None) -> tuple[list[dict], dict | None]:
    normalized_account = str(account or "").strip().lower()
    repo, snapshots = read_position_query_ledger(
        base=data_config_path.parent, data_config=data_config_path,
        accounts=[normalized_account] if normalized_account else [],
    )
    return list_position_lot_snapshots(repo), snapshots.get(normalized_account)


def _cash_secured_unavailable_reason(
    option_ctx: dict | None, portfolio_ctx: dict | None,
) -> tuple[dict[str, str], str | None]:
    unavailable = cash_secured_unavailable_for_cash_snapshot(option_ctx, portfolio_ctx)
    if isinstance(unavailable, str):
        return {}, unavailable
    if unavailable is not None and not isinstance(unavailable, dict):
        return {}, "option_cash_secured_context_invalid"
    if not unavailable:
        return {}, None

    normalized: dict[str, str] = {}
    for sym, reason in unavailable.items():
        symbol = str(sym or "").strip().upper()
        if not symbol:
            continue
        normalized[symbol] = str(reason or "cash_secured_basis_missing").strip() or "cash_secured_basis_missing"
    if not normalized:
        return {}, "option_cash_secured_context_invalid"
    return normalized, ";".join(f"{sym}:{reason}" for sym, reason in sorted(normalized.items()))


_PENDING_REASON_LABELS = {
    "close_reason_pending": "平仓待结算确认",
    "awaiting_settlement_evidence": "平仓待结算确认",
    "option_close_settlement_pending": "平仓待结算确认",
    "settlement_evidence_deadline_elapsed": "已过复核门槛，待确认",
    "lifecycle_timing_policy_unavailable": "已过复核门槛，待确认",
    "terminal_evidence_partial": "部分交割证据待补齐",
}


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _format_cli_next_check(item: Mapping[str, Any]) -> str:
    local_raw = item.get("next_check_at_local")
    utc_raw = item.get("next_check_at_utc")
    tz_name = str(item.get("origin_market_timezone") or "").strip()
    if isinstance(local_raw, str) and local_raw.strip():
        try:
            dt_local = datetime.fromisoformat(local_raw.strip())
            if tz_name:
                try:
                    dt_local = dt_local.astimezone(ZoneInfo(tz_name))
                except Exception:
                    pass
            tz_abbr = dt_local.tzname() or tz_name
            base_text = f"{dt_local.strftime('%Y-%m-%d %H:%M')} {tz_abbr}".strip()
            if isinstance(utc_raw, str) and utc_raw.strip():
                return f"{base_text} ({utc_raw.strip()})"
            return base_text
        except ValueError:
            pass
    if isinstance(utc_raw, str) and utc_raw.strip():
        return utc_raw.strip()
    return "待原市场交收确认"


def _required_cny_rates(*balances: Mapping[str, Any]) -> set[str]:
    required: set[str] = set()
    for balance in balances:
        for raw_currency, raw_amount in balance.items():
            try:
                amount = float(raw_amount)
            except (TypeError, ValueError):
                continue
            if not amount:
                continue
            currency = str(raw_currency or "").strip().upper()
            if currency in {"CNY", "RMB"}:
                continue
            if currency == "USD":
                required.add("USDCNY")
            elif currency == "HKD":
                required.add("HKDCNY")
            else:
                required.add(f"UNSUPPORTED:{currency or 'UNKNOWN'}")
    return required


def query_sell_put_cash(
    *,
    config: str | Path | None = None,
    data_config: str | Path | None = None,
    market: str = '富途',
    account: str | None = None,
    output_format: str = 'text',
    top: int = 10,
    no_exchange_rates: bool = False,
    out_dir: str | Path = 'output_shared/state',
    base_dir: Path | None = None,
    runtime_config: dict | None = None,
    write_cache: bool = True,
) -> dict:
    """执行卖 put 现金占用查询并按指定格式输出。"""
    base = (base_dir or Path(__file__).resolve().parents[2]).resolve()

    runtime_cfg = _load_runtime_config(base=base, config=config, runtime_config=runtime_config)
    if resolve_account_type(runtime_cfg, account=account) == "longbridge":
        # The historical market argument defaults to Futu. Resolve cash and
        # ledger collateral from the same configured broker for this account.
        market = resolve_account_broker(runtime_cfg, account=account)
    data_config_path = resolve_data_config_path(base=base, data_config=data_config)

    out_dir_path = Path(out_dir)
    if not out_dir_path.is_absolute():
        out_dir_path = (base / out_dir_path).resolve()
    if write_cache:
        out_dir_path.mkdir(parents=True, exist_ok=True)

    fx_cache_path = shared_exchange_rate_cache_path(resolve_runtime_root(repo_root=base).runtime_root)
    exchange_rate_payload: dict[str, Any] = {}
    if not no_exchange_rates:
        candidate = get_exchange_rates_or_fetch_latest(
            cache_path=fx_cache_path,
            max_age_hours=24,
            write_cache=write_cache,
        )
        if isinstance(candidate, Mapping):
            exchange_rate_payload = dict(candidate)

    portfolio = load_account_portfolio_context(
        market=market,
        account=account,
        state_dir=out_dir_path,
        log=lambda _message: None,
        runtime_config=runtime_cfg,
        portfolio_source=None,
        fetch_futu_portfolio_context_fn=fetch_futu_portfolio_context,
        exchange_rate_observation=exchange_rate_payload,
        exchange_rate_cache_path=fx_cache_path,
        load_json_fn=load_json,
        write_cache=write_cache,
    )

    ledger_error = None
    try:
        option_records, decision_snapshot = _load_option_position_records(data_config_path, account=account)
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error) as exc:
        option_records, decision_snapshot = [], {}
        ledger_error = f"option_position_ledger_unavailable:{type(exc).__name__}"
    opt = build_option_positions_context(
        option_records, broker=market, account=account,
        rates=exchange_rate_payload, decision_snapshot=decision_snapshot,
    )
    portfolio_source_name = str(portfolio.get('portfolio_source_name') or 'futu')

    cash_by_ccy = portfolio.get('cash_by_currency') or {}
    cash_balance_unavailable_by_row = (
        portfolio.get("cash_balance_unavailable_by_row")
        if isinstance(portfolio.get("cash_balance_unavailable_by_row"), dict)
        else {}
    )
    cash_balance_reliable = portfolio.get("cash_balance_reliable") is True
    cash_components_by_ccy = portfolio.get('cash_components_by_currency') or {}
    cash_power_by_ccy = portfolio.get('cash_power_by_currency') or {}
    cash_source = str(portfolio.get('cash_source') or '').strip() or None
    cash_power_source = str(portfolio.get('cash_power_source') or '').strip() or None
    cash_avail_usd = cash_by_ccy.get('USD')
    try:
        cash_avail_usd = float(cash_avail_usd) if cash_avail_usd is not None else None
    except Exception:
        cash_avail_usd = None

    snapshot = portfolio["cash_snapshot"]
    observed_at = snapshot["evaluated_at"]
    observed_at_dt = _parse_iso_utc(observed_at)
    cash_snapshot_ok = cash_snapshot_is_usable(portfolio)
    withdrawal_ok = withdrawal_reserve_is_usable(portfolio)
    cash_usable = cash_snapshot_ok and withdrawal_ok

    norm_by_ccy = normalize_cash_secured_by_symbol_by_ccy(opt)
    total_by_ccy_norm = normalize_cash_secured_total_by_ccy(opt, by_symbol_by_ccy=norm_by_ccy)
    cash_secured_unavailable_by_symbol, cash_secured_unavailable_reason = _cash_secured_unavailable_reason(opt, portfolio)
    cash_secured_unavailable_reason = ledger_error or cash_secured_unavailable_reason
    occupancy = project_cash_occupancy(
        account=account,
        cash_by_currency=cash_by_ccy if cash_usable else None,
        option_ctx=opt,
        cash_usable=cash_snapshot_ok,
        withdrawal_usable=withdrawal_ok,
        ledger_error=ledger_error,
        now_utc=observed_at_dt,
        market_day_status_fn=scheduled_market_day_status,
    )
    occupancy_dict = occupancy.to_dict()
    _cash_only_global_reasons = frozenset(
        {
            "portfolio_cash_unavailable",
            "withdrawal_reserve_unavailable",
            "cash_by_currency_invalid",
        }
    )
    if cash_secured_unavailable_reason is None:
        if (
            occupancy.global_unavailable_reason
            and occupancy.global_unavailable_reason not in _cash_only_global_reasons
        ):
            cash_secured_unavailable_reason = occupancy.global_unavailable_reason
        elif occupancy.blocked_currencies:
            # e.g. pending_exceeds_total or invalid secured amount caught by unified projection
            cash_secured_unavailable_reason = ";".join(
                f"{ccy}:{occupancy.by_currency[ccy].get('unavailable_reason') or 'cash_secured_amount_invalid'}"
                for ccy in occupancy.blocked_currencies
                if ccy in occupancy.by_currency
            ) or "option_cash_secured_unavailable"
    cash_secured_reliable = (
        cash_secured_unavailable_reason is None
        and occupancy.global_unavailable_reason != "cash_by_currency_invalid"
    )

    if cash_secured_reliable:
        cash_secured_total_usd = total_by_ccy_norm.get('USD')
        cash_free_usd = (
            cash_avail_usd - cash_secured_total_usd
            if cash_avail_usd is not None and cash_secured_total_usd is not None
            else None
        )
    elif occupancy.scope_status == "partial" and occupancy.by_currency.get("USD", {}).get("status") == "available":
        usd_occ = occupancy.by_currency["USD"]
        cash_secured_total_usd = usd_occ["total_secured"]
        cash_free_usd = usd_occ["conservative_available"] if (cash_usable and cash_avail_usd is not None) else None
    else:
        cash_secured_total_usd = None
        cash_free_usd = None

    usdcny_exchange_rate = None
    cny_per_hkd_exchange_rate = None
    cash_avail_cny = None
    cash_free_cny = None

    if not no_exchange_rates:
        try:
            rates = exchange_rate_payload.get('rates') or {}
            if rates.get('USDCNY'):
                usdcny_exchange_rate = float(rates['USDCNY'])
            if rates.get('HKDCNY'):
                cny_per_hkd_exchange_rate = float(rates['HKDCNY'])
        except Exception:
            usdcny_exchange_rate = None
            cny_per_hkd_exchange_rate = None

    try:
        cash_avail_cny = float((cash_by_ccy.get('CNY') if isinstance(cash_by_ccy, dict) else None))
    except Exception:
        cash_avail_cny = None

    cash_secured_total_cny = (
        _sum_by_currency_to_cny(
            total_by_ccy_norm,
            usdcny_exchange_rate=usdcny_exchange_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
        ) if cash_secured_reliable else None
    )
    if cash_avail_cny is not None and cash_secured_total_cny is not None:
        cash_free_cny = cash_avail_cny - cash_secured_total_cny

    cash_avail_total_cny = None
    if isinstance(cash_by_ccy, dict):
        cash_avail_total_cny = _sum_by_currency_to_cny(
            cash_by_ccy,
            usdcny_exchange_rate=usdcny_exchange_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
        )

    cash_power_total_cny = None
    if isinstance(cash_power_by_ccy, dict) and cash_power_by_ccy:
        cash_power_total_cny = _sum_by_currency_to_cny(
            cash_power_by_ccy,
            usdcny_exchange_rate=usdcny_exchange_rate,
            cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
        )

    cash_free_total_cny = None
    if cash_avail_total_cny is not None and cash_secured_total_cny is not None:
        cash_free_total_cny = cash_avail_total_cny - cash_secured_total_cny

    required_cny_rates = _required_cny_rates(cash_by_ccy, total_by_ccy_norm)
    available_cny_rates = {
        name
        for name, value in {
            "USDCNY": usdcny_exchange_rate,
            "HKDCNY": cny_per_hkd_exchange_rate,
        }.items()
        if value is not None
    }
    missing_cny_rates = sorted(required_cny_rates - available_cny_rates)
    freshness = {
        "status": snapshot["status"], "as_of": snapshot["source_observed_at"],
        "kind": "source_snapshot" if snapshot["source_observed_at"] else "source_unknown",
        "reason_codes": snapshot["reason_codes"],
    }
    if not cash_usable:
        cash_by_ccy = {}
        cash_avail_usd = cash_avail_cny = cash_avail_total_cny = None
        cash_free_usd = cash_free_cny = cash_free_total_cny = None
    assessment_status = (
        'cash_headroom_only'
        if cash_usable and cash_secured_reliable
        else ('cash_headroom_partial' if cash_usable and occupancy.scope_status == 'partial' else 'unable')
    )
    payload = {
        'as_of_utc': observed_at,
        'freshness': freshness,
        'cash_snapshot': snapshot,
        'withdrawal_reserve': portfolio.get('withdrawal_reserve'),
        'cash_source_observed_at': portfolio.get('cash_source_observed_at'),
        'cash_source_observation_status': portfolio.get('cash_source_observation_status'),
        'market': market,
        'account': account,
        'portfolio_source_name': portfolio_source_name,
        'cash_available_by_currency': cash_by_ccy,
        'cash_balance_reliable': cash_balance_reliable,
        'cash_balance_unavailable_by_row': cash_balance_unavailable_by_row,
        'cash_available_usd': cash_avail_usd,
        'cash_secured_used_usd': cash_secured_total_usd,
        'cash_free_usd': cash_free_usd,
        'cash_available_cny': cash_avail_cny,
        'cash_secured_used_cny': cash_secured_total_cny,
        'cash_free_cny': cash_free_cny,
        'cash_available_total_cny': cash_avail_total_cny,
        'cash_free_total_cny': cash_free_total_cny,
        'cash_source': cash_source,
        'cash_components_by_currency': cash_components_by_ccy,
        'cash_power_by_currency': cash_power_by_ccy,
        'cash_power_total_cny': cash_power_total_cny,
        'cash_power_source': cash_power_source,
        'exchange_rates': {'USDCNY': usdcny_exchange_rate, 'HKDCNY': cny_per_hkd_exchange_rate},
        'cny_conversion_complete': not missing_cny_rates,
        'cny_conversion_missing_rates': missing_cny_rates,
        'cash_secured_total_by_ccy': (total_by_ccy_norm if cash_secured_reliable else {}),
        'cash_secured_known_total_by_ccy': total_by_ccy_norm,
        'cash_secured_by_symbol_by_ccy': norm_by_ccy,
        'cash_secured_unavailable_by_symbol': cash_secured_unavailable_by_symbol,
        'cash_secured_unavailable_by_ccy': occupancy_dict['unavailable_by_ccy'],
        'cash_secured_unavailable_reason': cash_secured_unavailable_reason,
        'cash_secured_usage_reliable': cash_secured_reliable,
        'cash_occupancy_scope_status': occupancy.scope_status,
        'cash_occupancy_by_currency': occupancy_dict['by_currency'],
        'pending_reservations': occupancy_dict['pending_reservations'],
        'assessment': {
            'status': assessment_status,
            'reason_codes': list(snapshot['reason_codes'])
            + ([] if withdrawal_ok else ['withdrawal_reserve_unavailable'])
            + ([cash_secured_unavailable_reason] if cash_secured_unavailable_reason else [])
            + (['CNY_CONVERSION_INCOMPLETE'] if missing_cny_rates else []),
            'supported_claims': (
                (['cash_available_by_currency'] if cash_usable else [])
                + (['cash_secured_total_by_ccy'] if cash_secured_reliable else [])
                + (['cash_occupancy_by_currency'] if cash_usable and occupancy.scope_status in {'available', 'partial'} else [])
                + (['cash_free_total_cny'] if cash_usable and cash_secured_reliable and not missing_cny_rates
                   and cash_free_total_cny is not None else [])
            ),
            'unsupported_claims': ['additional_short_contracts', 'covered_call_stock_cover', 'order_approval'],
            'guidance': (
                '只引用 supported_claims 中的已验证指标，保留账户、原币和 cash_snapshot.source_observed_at。'
                '缺失或过期时无法判断，不以 PM 余额、历史答案或自行估算补齐。'
                '当 assessment.status 为 cash_headroom_partial 时，仅引用 cash_occupancy_by_currency 中 status=="available" 的单币种三数，不得引用受污染币种或推算跨币种借用。'
                '现金余量不等于完整开仓能力；未评估候选合约、共享预留、股票覆盖及集中度，不能据此承诺可卖张数。'
            ),
        },
    }

    if output_format == 'json':
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return payload

    lines = []
    lines.append('# Cash-Secured Put (CSP) 担保现金占用 / 剩余现金')
    lines.append(f"as_of_utc: {payload['as_of_utc']}")
    lines.append(f"market: {market} | account: {account or '-'}")
    lines.append(f"portfolio_source: {portfolio_source_name}")
    if cash_secured_unavailable_reason:
        if occupancy.scope_status == "partial":
            lines.append(
                f"warning: 部分币种担保现金依据缺失，全账户 CNY 汇总不可计算（未受影响币种见下方分币种保守可用下限）: {cash_secured_unavailable_reason}"
            )
        else:
            lines.append(f"warning: short put 担保现金依据缺失，剩余现金不可计算: {cash_secured_unavailable_reason}")
    lines.append('')

    lines.append(f"- base(CNY) 现金（账户口径）: {money(cash_avail_cny, 'CNY')}")
    lines.append(f"- CSP 已占用担保现金（折算CNY）: {money(cash_secured_total_cny, 'CNY')}")
    lines.append(f"- 不在担保之内的剩余现金（base free, CNY）: {money(cash_free_cny, 'CNY')}")

    lines.append(f"- 现金类资产（全币种折算CNY）: {money(payload.get('cash_available_total_cny'), 'CNY')}")
    lines.append(f"- 扣担保后余量（cash-like free, 折算CNY）: {money(payload.get('cash_free_total_cny'), 'CNY')}")
    if cash_power_by_ccy:
        lines.append(f"- 券商现金购买力（折算CNY，仅诊断）: {money(payload.get('cash_power_total_cny'), 'CNY')}")

    if usdcny_exchange_rate or cny_per_hkd_exchange_rate:
        parts = []
        if usdcny_exchange_rate:
            parts.append(f'USDCNY={usdcny_exchange_rate:.4f}')
        if cny_per_hkd_exchange_rate:
            parts.append(f'HKDCNY={cny_per_hkd_exchange_rate:.4f}')
        lines.append('- 汇率: ' + ', '.join(parts))

    if occupancy_dict['by_currency']:
        lines.append('')
        lines.append('## 分币种资金占用与保守可用下限')
        for ccy, entry in sorted(occupancy_dict['by_currency'].items()):
            if entry.get('status') == 'available':
                lines.append(
                    f"- {ccy}: 账户现金 {money(entry.get('cash_available'), ccy)}"
                    f" | 已确定占用 {money(entry.get('confirmed'), ccy)}"
                    f" | 待交收预留上限 {money(entry.get('pending_reserved_cap'), ccy)}"
                    f" | 保守可用下限 {money(entry.get('conservative_available'), ccy)}"
                )
            else:
                reason_text = entry.get('unavailable_reason') or 'unknown'
                lines.append(f"- {ccy}: 不可评估（{reason_text}）")

    if occupancy_dict['pending_reservations']:
        lines.append('')
        lines.append('## 待交收预留明细')
        for item in occupancy_dict['pending_reservations']:
            ccy = str(item.get('currency') or '')
            origin = str(item.get('origin_market') or 'UNKNOWN')
            sym = str(item.get('symbol') or '')
            reason_cn = _PENDING_REASON_LABELS.get(str(item.get('reason') or ''), '交割归属待核实')
            check_text = _format_cli_next_check(item)
            elapsed_suffix = '（已过复核门槛，仍保守保留至确认）' if item.get('deadline_elapsed') else ''
            lines.append(
                f"- [{origin}] {sym} ({ccy}): 预留上限 {money(item.get('reserved_cap'), ccy)}"
                f" | 原因: {reason_cn} | 下次核查: {check_text}{elapsed_suffix}"
            )

    lines.append('')
    lines.append('## USD 视角（仅当账户口径里有 USD 现金时可靠）')
    lines.append(f"- USD 现金（账户口径）: {money(cash_avail_usd, 'USD')}")
    lines.append(f"- CSP 占用（USD 项合计）: {money(cash_secured_total_usd, 'USD')}")
    lines.append(f"- USD free（仅扣 USD 占用）: {money(cash_free_usd, 'USD')}")

    lines.append('')
    detail_title = '## 占用明细（Top {top}，按币种）'
    if cash_secured_unavailable_reason:
        detail_title = '## 已知占用明细（Top {top}，按币种；总占用不可靠）'
    lines.append(detail_title.format(top=top))
    if not norm_by_ccy:
        lines.append('- (无记录：要么没有 open short puts，要么持仓 lot 视图缺少 cash_secured_amount/currency)')
    else:
        items = []
        for sym, m in norm_by_ccy.items():
            total = sum(m.values())
            items.append((sym, total, m))
        items.sort(key=lambda x: x[1], reverse=True)

        for sym, _, m in items[: max(top, 1)]:
            detail = ', '.join([f"{ccy} {money(v, ccy).replace('$', '').replace('¥', '')}" for ccy, v in sorted(m.items())])
            cny_eq = _sum_by_currency_to_cny(
                m,
                usdcny_exchange_rate=usdcny_exchange_rate,
                cny_per_hkd_exchange_rate=cny_per_hkd_exchange_rate,
            )
            cny_part = f" | ≈ {money(cny_eq, 'CNY')}" if cny_eq is not None else ''
            lines.append(f'- {sym}: {detail}{cny_part}')

    if cash_secured_unavailable_by_symbol:
        lines.append('')
        lines.append('## 占用缺失诊断')
        for sym, reason in sorted(cash_secured_unavailable_by_symbol.items()):
            lines.append(f'- {sym}: {reason}')

    print('\n'.join(lines) + '\n')
    return payload
