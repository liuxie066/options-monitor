"""Pure domain state machine for Short Put assignment debit-confirmation reserves.

Rules:
- Futu-only, independent of broker cash mutation and stock concentration valuation.
- Tracks active non-voided Short Put assignment events by assignment_event_id.
- Exact Decimal arithmetic for principal, known actual fees, and currency sums.
- Never auto-releases pending reserves on timeout, unchanged cache, or single cash flow.
- Separates financial_fact_fingerprint (authoritative ledger facts) from
  evidence_fingerprint (which also includes read-only broker evidence).
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from domain.domain.decision_state_fingerprint import canonical_sha256
from domain.domain.ledger.events import lot_id_for_open_event
from domain.domain.ledger.fees import FeeBasis, FeeComponent, fee_fact_from_persisted_evidence
from domain.domain.money import quantize_money
from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from domain.domain.trade_contract_identity import require_option_multiplier

ASSIGNMENT_RESERVE_SCHEMA_VERSION = 1
DEFAULT_BOOTSTRAP_RECENT_DAYS = 14
DEFAULT_BOOTSTRAP_SETTLEMENT_DAYS = 7

_MARKET_TIMEZONES = {"US": "America/New_York", "HK": "Asia/Hong_Kong", "CN": "Asia/Shanghai"}
_SETTLEMENT_TRADING_DAYS = {"US": 1, "HK": 2}
_SUPPORTED_CURRENCIES = frozenset({"CNY", "HKD", "USD"})
_MAX_CALENDAR_LOOKAHEAD_DAYS = 20

TEMPORARY_DOUBLE_SUPPRESSION_NOTICE = (
    "存在未人工核销的 Short Put 指派扣款预留；若券商余额已先扣款而尚未核销，"
    "核销前可用担保额会出现保守性的暂时重复压低。"
)


def _dec(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _money_str(value: Decimal) -> str:
    return format(quantize_money(value), "f")


def _parse_iso_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _event_date_in_market(event_time_ms: Any, origin_market: str) -> date | None:
    if event_time_ms is None or isinstance(event_time_ms, bool):
        return None
    try:
        ms = int(event_time_ms)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    tz_name = _MARKET_TIMEZONES.get(origin_market, "UTC")
    try:
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).astimezone(ZoneInfo(tz_name))
        return dt.date()
    except Exception:
        return None


def _origin_market_for_event(
    *,
    symbol: str,
    currency: str,
    stock_settlement: Mapping[str, Any] | None,
) -> str:
    if isinstance(stock_settlement, Mapping):
        raw_mkt = str(stock_settlement.get("market") or "").strip().upper()
        if raw_mkt in {"US", "HK"}:
            return raw_mkt
    sym_mkt = str(symbol_market(symbol) or "").strip().upper()
    if sym_mkt in {"US", "HK"}:
        return sym_mkt
    if currency == "USD":
        return "US"
    if currency == "HKD":
        return "HK"
    return "UNKNOWN"


def compute_expected_settlement_date(
    *,
    event_time_ms: Any,
    origin_market: str,
    stock_settlement: Mapping[str, Any] | None,
    market_day_status_fn: Callable[..., Any] | None = None,
) -> tuple[str | None, str]:
    """Compute expected settlement date with strict priority:

    1) Valid explicit stock_settlement.clearing_date
    2) Stock settlement trade date (fallback event_time_ms) in origin market TZ
       plus market settlement trading days (US T+1, HK T+2) via market_day_status_fn
    3) (None, 'unavailable') — never trigger false overdue alerts
    """
    if isinstance(stock_settlement, Mapping):
        clearing = _parse_iso_date(stock_settlement.get("clearing_date"))
        if clearing is not None:
            return clearing.isoformat(), "clearing_date"

    market_norm = str(origin_market or "").strip().upper()
    required_days = _SETTLEMENT_TRADING_DAYS.get(market_norm)
    if required_days is None or market_day_status_fn is None:
        return None, "unavailable"

    trade_date: date | None = None
    if isinstance(stock_settlement, Mapping):
        trade_date = _parse_iso_date(stock_settlement.get("trade_date"))
        if trade_date is None:
            trade_date = _event_date_in_market(
                stock_settlement.get("event_time_ms") or stock_settlement.get("trade_time_ms"),
                market_norm,
            )
    if trade_date is None:
        trade_date = _event_date_in_market(event_time_ms, market_norm)
    if trade_date is None:
        return None, "unavailable"

    counted = 0
    cursor = trade_date
    for _ in range(_MAX_CALENDAR_LOOKAHEAD_DAYS):
        cursor = cursor + timedelta(days=1)
        try:
            day_status = market_day_status_fn(market=market_norm, market_date=cursor)
        except TypeError:
            try:
                day_status = market_day_status_fn(market_norm, cursor)
            except Exception:
                return None, "unavailable"
        except Exception:
            return None, "unavailable"
        is_trading: bool | None = None
        if isinstance(day_status, str):
            status_norm = day_status.strip().lower()
            if status_norm in {"regular", "half_day"}:
                is_trading = True
            elif status_norm == "closed":
                is_trading = False
            else:
                return None, "unavailable"
        elif isinstance(day_status, Mapping):
            status_value = str(day_status.get("status") or "").strip().lower()
            if status_value == "unknown":
                return None, "unavailable"
            raw_trading = day_status.get("is_trading_day")
            if raw_trading is not None:
                is_trading = bool(raw_trading)
            elif status_value in {"regular", "half_day"}:
                is_trading = True
            elif status_value == "closed":
                is_trading = False
            else:
                return None, "unavailable"
        else:
            return None, "unavailable"
        if is_trading:
            counted += 1
            if counted >= required_days:
                return cursor.isoformat(), f"market_calendar_t{required_days}"
    return None, "unavailable"


_MARKET_ONLY_TOKENS = frozenset({"us", "hk", "cn", "a", "sh", "sz", "美股", "港股"})


def _normalize_broker_kind(raw: Any) -> str | None:
    """Return 'futu', 'other:<token>', or None when absent / market-only token.

    Reuses canonical normalize_broker() so Futu aliases (e.g. 富途牛牛,
    Futu Securities (Hong Kong), moomoo) are preserved while explicit external
    brokers (e.g. 长桥 / Longbridge) are excluded. Market codes (us/hk) NEVER
    filter Futu broker ownership.
    """
    text = str(raw or "").strip()
    if not text or text.lower() in _MARKET_ONLY_TOKENS:
        return None
    norm = normalize_broker(text)
    if norm == "富途":
        return "futu"
    return f"other:{norm.lower()}"


def _parse_futu_binding(binding: str | None) -> tuple[str, str] | None:
    parts = [p.strip() for p in str(binding or "").split(":")]
    if len(parts) == 3 and parts[0].lower() == "futu" and parts[1] and parts[2]:
        return parts[1].upper(), parts[2]
    return None


def _extract_contract_fields(event: Mapping[str, Any]) -> dict[str, Any]:
    raw_payload = event.get("raw_payload") if isinstance(event.get("raw_payload"), Mapping) else {}
    fields = raw_payload.get("fields") if isinstance(raw_payload.get("fields"), Mapping) else {}
    ck = event.get("contract_key") if isinstance(event.get("contract_key"), Mapping) else {}
    account = str(
        event.get("account")
        or ck.get("account")
        or fields.get("account")
        or ""
    ).strip().lower()
    broker = str(
        event.get("broker")
        or ck.get("broker")
        or fields.get("broker")
        or raw_payload.get("broker")
        or ""
    ).strip()
    symbol = canonical_symbol(
        event.get("symbol")
        or ck.get("underlying_symbol")
        or fields.get("underlying_symbol")
        or fields.get("symbol")
        or ""
    )
    option_type = str(
        event.get("option_type")
        or ck.get("option_type")
        or fields.get("option_type")
        or ""
    ).strip().lower()
    side = str(
        event.get("side")
        or fields.get("side")
        or raw_payload.get("position_side")
        or ""
    ).strip().lower()
    expiration_ymd = str(
        event.get("expiration_ymd")
        or ck.get("expiration_ymd")
        or fields.get("expiration_ymd")
        or fields.get("expiration")
        or ""
    ).strip()
    strike = (
        event.get("strike")
        if event.get("strike") is not None
        else (ck.get("strike") if ck.get("strike") is not None else fields.get("strike"))
    )
    multiplier = (
        event.get("multiplier")
        if event.get("multiplier") is not None
        else fields.get("multiplier")
    )
    currency = normalize_currency(
        event.get("currency")
        or fields.get("currency")
        or ""
    )
    lot_id = str(
        event.get("target_lot_id")
        or raw_payload.get("target_lot_id")
        or fields.get("target_lot_id")
        or event.get("lot_id")
        or raw_payload.get("lot_id")
        or fields.get("lot_id")
        or ""
    ).strip()
    broker_candidates = [
        raw
        for raw in (
            event.get("broker"),
            ck.get("broker"),
            fields.get("broker"),
            raw_payload.get("broker"),
        )
        if str(raw or "").strip()
    ]
    futu_account_ids = sorted(
        {
            str(raw).strip()
            for raw in (
                event.get("futu_account_id"),
                raw_payload.get("futu_account_id"),
                fields.get("futu_account_id"),
            )
            if str(raw or "").strip()
        }
    )
    trd_envs = sorted(
        {
            str(raw).strip().upper()
            for raw in (
                event.get("trd_env"),
                raw_payload.get("trd_env"),
                fields.get("trd_env"),
            )
            if str(raw or "").strip()
        }
    )
    return {
        "account": account,
        "broker": broker,
        "broker_candidates": broker_candidates,
        "futu_account_ids": futu_account_ids,
        "trd_envs": trd_envs,
        "symbol": symbol,
        "option_type": option_type,
        "side": side,
        "expiration_ymd": expiration_ymd,
        "strike": strike,
        "multiplier": multiplier,
        "currency": currency,
        "lot_id": lot_id,
    }


def _fee_dedup_key(provenance: Any, amount: Decimal) -> tuple[str, str, str] | None:
    if not isinstance(provenance, Mapping):
        return None
    sha = str(provenance.get("fee_details_sha256") or "").strip()
    batch = str(provenance.get("provider_batch_id") or "").strip()
    if sha:
        return (batch, sha, _money_str(amount))
    return None


def _extract_fees(
    *,
    event_id: str,
    event: Mapping[str, Any],
    currency: str,
    stock_settlement: Mapping[str, Any] | None,
) -> tuple[Decimal, str, dict[str, Any]]:
    """Extract deduplicated same-currency actual fees; never guess unknown fees."""
    raw_payload = event.get("raw_payload") if isinstance(event.get("raw_payload"), Mapping) else {}
    option_prov = raw_payload.get("fee_provenance")
    option_fee_ccy = normalize_currency(
        (option_prov.get("currency") if isinstance(option_prov, Mapping) else None)
        or raw_payload.get("fee_currency")
        or event.get("fee_currency")
        or currency
    )
    option_fact = fee_fact_from_persisted_evidence(
        event_id=event_id,
        component=FeeComponent.ASSIGNMENT_OPTION,
        provenance=option_prov,
        compatibility_amount=event.get("fees"),
    )

    known_total = Decimal("0")
    seen_keys: set[tuple[str, str, str]] = set()
    option_known = False
    option_amount: Decimal | None = None
    if option_fact.basis == FeeBasis.ACTUAL and option_fact.amount is not None:
        if option_fee_ccy == currency:
            option_known = True
            option_amount = quantize_money(option_fact.amount)
            dedup = _fee_dedup_key(option_prov, option_amount)
            if dedup is not None:
                seen_keys.add(dedup)
            known_total += option_amount

    stock_known = False
    stock_amount: Decimal | None = None
    stock_deduplicated = False
    if isinstance(stock_settlement, Mapping):
        stock_prov = stock_settlement.get("fee_provenance")
        stock_fee_ccy = normalize_currency(
            (stock_prov.get("currency") if isinstance(stock_prov, Mapping) else None)
            or stock_settlement.get("fee_currency")
            or stock_settlement.get("currency")
            or currency
        )
        raw_stock_fee = stock_settlement.get("fees", stock_settlement.get("fee"))
        # Only treat stock settlement fee as actual if provenance explicitly attests ACTUAL
        # (never silently treat missing/0 compatibility fee as actual when provenance is absent).
        if isinstance(stock_prov, Mapping):
            stock_fact = fee_fact_from_persisted_evidence(
                event_id=f"{event_id}:stock_settlement",
                component=FeeComponent.STOCK_SETTLEMENT,
                provenance=stock_prov,
                compatibility_amount=raw_stock_fee if raw_stock_fee is not None else 0,
            )
            if stock_fact.basis == FeeBasis.ACTUAL and stock_fact.amount is not None:
                if stock_fee_ccy == currency:
                    stock_known = True
                    stock_amount = quantize_money(stock_fact.amount)
                    dedup = _fee_dedup_key(stock_prov, stock_amount)
                    if dedup is not None and dedup in seen_keys:
                        stock_deduplicated = True
                    else:
                        if dedup is not None:
                            seen_keys.add(dedup)
                        known_total += stock_amount

    fee_status = "known" if (option_known and (stock_known if isinstance(stock_settlement, Mapping) else False)) else "unknown"
    fee_breakdown = {
        "option_fee_basis": option_fact.basis.value,
        "option_fee_amount": _money_str(option_amount) if option_amount is not None else None,
        "stock_fee_known": stock_known,
        "stock_fee_amount": _money_str(stock_amount) if stock_amount is not None else None,
        "stock_fee_deduplicated": stock_deduplicated,
    }
    return quantize_money(known_total), fee_status, fee_breakdown


def _canonical_broker_evidence(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Canonicalize business broker evidence for evidence_fingerprint.

    Excludes transient read-health metadata (fetch_status / errors) and sorts
    cash_flows deterministically (preserving duplicate row multiplicity) so
    network timeouts or gateway list reordering never churn evidence_fingerprint
    or trigger spurious reminders.
    """
    if not isinstance(raw, Mapping):
        return {}
    cleaned = deepcopy(dict(raw))
    cleaned.pop("fetch_status", None)
    cleaned.pop("errors", None)
    cleaned.pop("unattributed_missing_currency_count", None)
    cleaned.pop("evidence_observed_at_ms", None)
    if isinstance(cleaned.get("cash_flows"), list):
        cleaned["cash_flows"] = sorted(
            cleaned["cash_flows"],
            key=lambda item: canonical_sha256(item),
        )
    return cleaned


def _broker_evidence_scope_for_fact(fact: Mapping[str, Any]) -> dict[str, str]:
    ss = fact.get("stock_settlement_summary") if isinstance(fact.get("stock_settlement_summary"), Mapping) else {}
    return {
        "clearing_date": str(fact.get("expected_settlement_date") or "").strip(),
        "currency": str(fact.get("currency") or "").strip().upper(),
        "order_id": str(ss.get("order_id") or "").strip(),
    }


def _broker_evidence_matches_fact_scope(
    broker_ev: Mapping[str, Any] | None,
    fact: Mapping[str, Any],
) -> bool:
    """Return True only when persisted broker_ev is verified for the same (date, currency, order)."""
    if not isinstance(broker_ev, Mapping) or not broker_ev:
        return False
    expected = _broker_evidence_scope_for_fact(fact)
    scope = broker_ev.get("evidence_scope")
    if isinstance(scope, Mapping):
        return (
            str(scope.get("clearing_date") or "").strip() == expected["clearing_date"]
            and str(scope.get("currency") or "").strip().upper() == expected["currency"]
            and str(scope.get("order_id") or "").strip() == expected["order_id"]
        )
    # Legacy/custom evidence dicts without explicit evidence_scope: check clearing_date, currency,
    # AND (when current fact has an explicit order_id) verify every non-empty cash flow row matches it.
    ev_day = str(broker_ev.get("clearing_date") or "").strip()
    ev_ccy = str(broker_ev.get("currency") or "").strip().upper()
    if ev_day and expected["clearing_date"] and ev_day != expected["clearing_date"]:
        return False
    if ev_ccy and expected["currency"] and ev_ccy != expected["currency"]:
        return False
    if expected["order_id"]:
        rows = broker_ev.get("cash_flows")
        if isinstance(rows, list) and rows:
            for item in rows:
                row_ord = str(item.get("order_id") or "").strip() if isinstance(item, Mapping) else ""
                if not row_ord or row_ord != expected["order_id"]:
                    return False
    return True


def _broker_evidence_fetch_failed(raw: Mapping[str, Any] | None) -> bool:
    if not isinstance(raw, Mapping):
        return False
    if str(raw.get("fetch_status") or "").strip().lower() in {"error", "partial_error"}:
        return True
    errs = raw.get("errors")
    return isinstance(errs, list) and len(errs) > 0


def _financial_fact_fingerprint(fact: Mapping[str, Any]) -> str:
    payload = {
        "assignment_event_id": fact["assignment_event_id"],
        "account": fact["account"],
        "symbol": fact["symbol"],
        "target_lot_id": fact["target_lot_id"],
        "expiration_ymd": fact["expiration_ymd"],
        "strike": fact["strike"],
        "multiplier": fact["multiplier"],
        "contracts": fact["contracts"],
        "currency": fact["currency"],
        "principal": fact["principal"],
        "known_fee": fact["known_fee"],
        "fee_status": fact["fee_status"],
        "stock_settlement_summary": fact["stock_settlement_summary"],
        "contradiction_reason": fact.get("contradiction_reason"),
    }
    return canonical_sha256(payload)


def compute_evidence_fingerprint(
    financial_fact_fingerprint: str,
    broker_evidence: Mapping[str, Any] | None,
) -> str:
    return canonical_sha256(
        {
            "financial_fact_fingerprint": str(financial_fact_fingerprint),
            "broker_evidence": _canonical_broker_evidence(broker_evidence),
        }
    )


def extract_short_put_assignment_facts(
    trade_events: Sequence[Mapping[str, Any]],
    *,
    account: str,
    binding: str | None = None,
    tracked_event_ids: Sequence[str] | set[str] | frozenset[str] | None = None,
    market_day_status_fn: Callable[..., Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract Futu Short Put assignment facts (active and voided) for one account."""
    account_norm = str(account or "").strip().lower()
    if not account_norm:
        raise ValueError("account is required")
    parsed_binding = _parse_futu_binding(binding)
    tracked_set = {str(eid).strip() for eid in (tracked_event_ids or ()) if str(eid).strip()}

    # Pass 1: Collect all voided event_ids FIRST so voided open events never pollute open-lot identity.
    voided_ids: set[str] = set()
    for event in trade_events:
        if not isinstance(event, Mapping):
            continue
        if str(event.get("event_type") or "").strip().lower() != "void":
            continue
        raw_payload = event.get("raw_payload") if isinstance(event.get("raw_payload"), Mapping) else {}
        for key in ("target_event_id", "voided_event_id", "ref_event_id"):
            target = str(event.get(key) or raw_payload.get(key) or "").strip()
            if target:
                voided_ids.add(target)

    # Pass 2: Index ONLY non-voided (effective) open events by canonical lot_id.
    open_side_by_lot: dict[str, str] = {}
    open_type_by_lot: dict[str, str] = {}
    open_brokers_by_lot: dict[str, list[str]] = {}
    open_accs_by_lot: dict[str, set[str]] = {}
    open_envs_by_lot: dict[str, set[str]] = {}
    for event in trade_events:
        if not isinstance(event, Mapping):
            continue
        if str(event.get("event_type") or "").strip().lower() != "open":
            continue
        open_eid = str(event.get("event_id") or "").strip()
        if open_eid and open_eid in voided_ids:
            continue
        extracted = _extract_contract_fields(event)
        if extracted["account"] == account_norm:
            lid = extracted["lot_id"]
            if not lid:
                try:
                    lid = lot_id_for_open_event(event)
                except ValueError:
                    lid = ""
            if lid:
                if extracted["side"]:
                    open_side_by_lot[lid] = extracted["side"]
                if extracted["option_type"]:
                    open_type_by_lot[lid] = extracted["option_type"]
                if extracted["broker_candidates"]:
                    open_brokers_by_lot.setdefault(lid, []).extend(extracted["broker_candidates"])
                if extracted["futu_account_ids"]:
                    open_accs_by_lot.setdefault(lid, set()).update(extracted["futu_account_ids"])
                if extracted["trd_envs"]:
                    open_envs_by_lot.setdefault(lid, set()).update(extracted["trd_envs"])

    facts: dict[str, dict[str, Any]] = {}
    for event in trade_events:
        if not isinstance(event, Mapping):
            continue
        etype = str(event.get("event_type") or "").strip().lower()
        if etype != "assignment":
            continue
        event_id = str(event.get("event_id") or "").strip()
        if not event_id:
            continue
        extracted = _extract_contract_fields(event)
        if extracted["account"] != account_norm:
            continue
        lid = extracted["lot_id"]
        option_type = extracted["option_type"] or open_type_by_lot.get(lid, "")
        side = extracted["side"] or open_side_by_lot.get(lid, "short")
        if option_type != "put" or side == "long":
            continue

        is_voided = event_id in voided_ids
        is_tracked = event_id in tracked_set
        raw_payload = event.get("raw_payload") if isinstance(event.get("raw_payload"), Mapping) else {}
        # Strictly use allocated per-event stock_settlement (never unallocated stock_settlement_source).
        stock_settlement = raw_payload.get("stock_settlement")
        stock_settlement_map = stock_settlement if isinstance(stock_settlement, Mapping) else None

        contradictions: list[str] = []
        ownership_exclusion_reason: str | None = None

        # Broker ownership filtering across ALL candidate sources (assignment top-level, contract_key,
        # fields, raw_payload, open lot, and stock_settlement). Market tokens (us/hk) are ignored;
        # unambiguous external brokers are excluded; mixed Futu + external sources trigger conflict.
        all_broker_raws: list[Any] = list(extracted["broker_candidates"])
        all_broker_raws.extend(open_brokers_by_lot.get(lid, []))
        if stock_settlement_map is not None and stock_settlement_map.get("broker"):
            all_broker_raws.append(stock_settlement_map.get("broker"))
        broker_kinds = {
            kind
            for raw_b in all_broker_raws
            if (kind := _normalize_broker_kind(raw_b)) is not None
        }
        if broker_kinds:
            if "futu" not in broker_kinds:
                ownership_exclusion_reason = f"external_broker:{','.join(sorted(broker_kinds))}"
            elif len(broker_kinds) > 1:
                contradictions.append(
                    f"broker_identity_conflict:{','.join(sorted(broker_kinds))}"
                )

        # Physical account & trading environment identity across ALL 3 legs:
        # effective open lot(s), assignment option leg, and stock_settlement.
        acc_set: set[str] = set(open_accs_by_lot.get(lid, set()))
        acc_set.update(extracted["futu_account_ids"])
        env_set: set[str] = set(open_envs_by_lot.get(lid, set()))
        env_set.update(extracted["trd_envs"])
        if stock_settlement_map is not None:
            ss_acc = str(stock_settlement_map.get("futu_account_id") or "").strip()
            ss_env = str(stock_settlement_map.get("trd_env") or "").strip().upper()
            if ss_acc:
                acc_set.add(ss_acc)
            if ss_env:
                env_set.add(ss_env)

        if ownership_exclusion_reason is None:
            if parsed_binding is not None:
                expected_env, expected_acc_id = parsed_binding
                if len(acc_set) > 1:
                    if expected_acc_id in acc_set:
                        contradictions.append(f"physical_account_conflict:{','.join(sorted(acc_set))}")
                    else:
                        ownership_exclusion_reason = f"foreign_physical_account:{','.join(sorted(acc_set))}"
                elif len(acc_set) == 1 and next(iter(acc_set)) != expected_acc_id:
                    ownership_exclusion_reason = f"foreign_physical_account:{next(iter(acc_set))}"

                if ownership_exclusion_reason is None:
                    if len(env_set) > 1:
                        if expected_env in env_set:
                            contradictions.append(f"trd_env_conflict:{','.join(sorted(env_set))}")
                        else:
                            ownership_exclusion_reason = f"foreign_trd_env:{','.join(sorted(env_set))}"
                    elif len(env_set) == 1 and next(iter(env_set)) != expected_env:
                        ownership_exclusion_reason = f"foreign_trd_env:{next(iter(env_set))}"
            else:
                if len(acc_set) > 1:
                    contradictions.append(f"physical_account_conflict:{','.join(sorted(acc_set))}")
                if len(env_set) > 1:
                    contradictions.append(f"trd_env_conflict:{','.join(sorted(env_set))}")

        if ownership_exclusion_reason is not None:
            if not is_tracked and not is_voided:
                continue
            if is_tracked:
                facts[event_id] = {
                    "assignment_event_id": event_id,
                    "account": account_norm,
                    "symbol": extracted["symbol"],
                    "target_lot_id": lid,
                    "is_voided": is_voided,
                    "authoritative_ownership_excluded": True,
                    "ownership_exclusion_reason": ownership_exclusion_reason,
                    "financial_fact_fingerprint": canonical_sha256(
                        {
                            "assignment_event_id": event_id,
                            "is_voided": is_voided,
                            "ownership_exclusion_reason": ownership_exclusion_reason,
                        }
                    ),
                }
                continue
            continue
        currency = extracted["currency"]
        if currency not in _SUPPORTED_CURRENCIES:
            contradictions.append(f"unsupported_currency:{currency or 'missing'}")

        try:
            contracts = int(event.get("contracts"))
        except (TypeError, ValueError):
            contracts = 0
        if contracts <= 0:
            contradictions.append("contracts_invalid")

        try:
            multiplier = require_option_multiplier(extracted["multiplier"])
        except (TypeError, ValueError):
            multiplier = None
            contradictions.append("multiplier_invalid")

        strike_dec = _dec(extracted["strike"])
        if strike_dec is None or strike_dec <= 0:
            contradictions.append("strike_invalid")

        principal_dec: Decimal | None = None
        settlement_summary: dict[str, Any] = {}
        if stock_settlement_map is not None:
            ss_side = str(stock_settlement_map.get("side") or stock_settlement_map.get("action") or "buy").strip().lower()
            if ss_side not in {"buy", "buy_stock", "long", ""}:
                contradictions.append(f"stock_settlement_side_contradiction:{ss_side}")
            ss_ccy_raw = stock_settlement_map.get("currency")
            if ss_ccy_raw not in (None, ""):
                ss_ccy = normalize_currency(ss_ccy_raw)
                if currency in _SUPPORTED_CURRENCIES and ss_ccy != currency:
                    contradictions.append(f"stock_settlement_currency_conflict:{ss_ccy}!={currency}")
            shares_dec = _dec(stock_settlement_map.get("shares", stock_settlement_map.get("quantity")))
            price_dec = _dec(stock_settlement_map.get("price"))
            if shares_dec is None or shares_dec <= 0:
                contradictions.append("stock_settlement_shares_invalid")
            if price_dec is None or price_dec <= 0:
                contradictions.append("stock_settlement_price_invalid")
            if shares_dec is not None and shares_dec > 0 and price_dec is not None and price_dec > 0:
                principal_dec = quantize_money(shares_dec * price_dec)
                expected_shares = (
                    Decimal(contracts) * Decimal(multiplier)
                    if contracts > 0 and multiplier is not None
                    else None
                )
                if expected_shares is not None and shares_dec != expected_shares:
                    contradictions.append("stock_settlement_shares_mismatch_contracts")
                explicit_principal = _dec(
                    stock_settlement_map.get("principal", stock_settlement_map.get("notional"))
                )
                if explicit_principal is not None and abs(quantize_money(explicit_principal) - principal_dec) > Decimal("0.01"):
                    contradictions.append("stock_settlement_principal_mismatch")
            settlement_summary = {
                "has_stock_settlement": True,
                "side": ss_side or "buy",
                "shares": str(shares_dec) if shares_dec is not None else None,
                "price": str(price_dec) if price_dec is not None else None,
                "currency": normalize_currency(ss_ccy_raw) if ss_ccy_raw not in (None, "") else currency,
                "clearing_date": str(stock_settlement_map.get("clearing_date") or "").strip() or None,
                "order_id": str(stock_settlement_map.get("order_id") or "").strip() or None,
            }
        else:
            settlement_summary = {"has_stock_settlement": False}
            if contracts > 0 and multiplier is not None and strike_dec is not None and strike_dec > 0:
                principal_dec = quantize_money(Decimal(contracts) * Decimal(multiplier) * strike_dec)

        if principal_dec is None:
            principal_dec = Decimal("0.00")
            if not contradictions:
                contradictions.append("principal_unavailable")

        known_fee_dec, fee_status, fee_breakdown = _extract_fees(
            event_id=event_id,
            event=event,
            currency=currency,
            stock_settlement=stock_settlement_map,
        )
        reserved_amount_dec = quantize_money(principal_dec + known_fee_dec)
        origin_market = _origin_market_for_event(
            symbol=extracted["symbol"],
            currency=currency,
            stock_settlement=stock_settlement_map,
        )
        event_time_ms = event.get("event_time_ms")
        expected_settlement_date, expected_settlement_source = compute_expected_settlement_date(
            event_time_ms=event_time_ms,
            origin_market=origin_market,
            stock_settlement=stock_settlement_map,
            market_day_status_fn=market_day_status_fn,
        )
        contradiction_reason = ";".join(sorted(set(contradictions))) if contradictions else None
        fact = {
            "assignment_event_id": event_id,
            "account": account_norm,
            "symbol": extracted["symbol"],
            "target_lot_id": extracted["lot_id"],
            "expiration_ymd": extracted["expiration_ymd"],
            "strike": str(strike_dec) if strike_dec is not None else str(extracted["strike"] or ""),
            "multiplier": multiplier,
            "contracts": contracts,
            "currency": currency,
            "origin_market": origin_market,
            "event_time_ms": int(event_time_ms) if event_time_ms is not None and not isinstance(event_time_ms, bool) else 0,
            "principal": _money_str(principal_dec),
            "known_fee": _money_str(known_fee_dec),
            "fee_status": fee_status,
            "fee_breakdown": fee_breakdown,
            "reserved_amount": _money_str(reserved_amount_dec),
            "expected_settlement_date": expected_settlement_date,
            "expected_settlement_source": expected_settlement_source,
            "stock_settlement_summary": settlement_summary,
            "is_voided": is_voided,
            "contradiction_reason": contradiction_reason,
        }
        fact["financial_fact_fingerprint"] = _financial_fact_fingerprint(fact)
        facts[event_id] = fact

    return facts


def _is_recent_or_doubtful_for_bootstrap(
    fact: Mapping[str, Any],
    *,
    now_ms: int,
    recent_days: int,
    settlement_recent_days: int,
) -> bool:
    if fact.get("contradiction_reason"):
        return True
    if not (fact.get("stock_settlement_summary") or {}).get("has_stock_settlement"):
        return True
    if fact.get("fee_status") != "known":
        return True
    if not fact.get("expected_settlement_date"):
        return True
    event_time_ms = int(fact.get("event_time_ms") or 0)
    if event_time_ms <= 0 or (now_ms - event_time_ms) <= int(recent_days) * 86_400_000:
        return True
    try:
        settlement_d = date.fromisoformat(str(fact["expected_settlement_date"]))
        today_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc).date()
        if (today_utc - settlement_d).days <= int(settlement_recent_days):
            return True
    except (ValueError, TypeError):
        return True
    return False


def _new_record_from_fact(
    fact: Mapping[str, Any],
    *,
    status: str,
    conflict_kind: str | None,
    broker_evidence: Mapping[str, Any] | None,
    now_ms: int,
) -> dict[str, Any]:
    fetch_failed = _broker_evidence_fetch_failed(broker_evidence)
    broker_ev = {} if fetch_failed else _canonical_broker_evidence(broker_evidence)
    ev_fp = compute_evidence_fingerprint(fact["financial_fact_fingerprint"], broker_ev)
    rec = {
        "assignment_event_id": fact["assignment_event_id"],
        "account": fact["account"],
        "symbol": fact["symbol"],
        "target_lot_id": fact["target_lot_id"],
        "expiration_ymd": fact["expiration_ymd"],
        "strike": fact["strike"],
        "multiplier": fact["multiplier"],
        "contracts": fact["contracts"],
        "currency": fact["currency"],
        "origin_market": fact["origin_market"],
        "event_time_ms": fact["event_time_ms"],
        "principal": fact["principal"],
        "known_fee": fact["known_fee"],
        "fee_status": fact["fee_status"],
        "fee_breakdown": deepcopy(fact["fee_breakdown"]),
        "reserved_amount": fact["reserved_amount"],
        "expected_settlement_date": fact["expected_settlement_date"],
        "expected_settlement_source": fact["expected_settlement_source"],
        "stock_settlement_summary": deepcopy(fact["stock_settlement_summary"]),
        "contradiction_reason": fact.get("contradiction_reason"),
        "financial_fact_fingerprint": fact["financial_fact_fingerprint"],
        "broker_evidence": broker_ev,
        "evidence_fingerprint": ev_fp,
        "status": status,
        "conflict_kind": conflict_kind,
        "state_version": 1,
        "confirmation_round_id": None,
        "confirmed_snapshot": None,
        "proposed_fact": None,
        "created_at_ms": now_ms,
        "updated_at_ms": now_ms,
        "audit_history": [],
    }
    if fetch_failed:
        rec["last_evidence_fetch_error"] = (
            list(broker_evidence.get("errors") or [])
            if isinstance(broker_evidence, Mapping)
            else ["evidence_fetch_failed"]
        )
    elif isinstance(broker_evidence, Mapping) and broker_evidence:
        obs_ms = broker_evidence.get("evidence_observed_at_ms")
        rec["evidence_observed_at_ms"] = int(obs_ms) if obs_ms is not None else now_ms
    return rec


def _apply_fact_fields(
    record: dict[str, Any],
    fact: Mapping[str, Any],
    broker_evidence: Mapping[str, Any] | None,
    *,
    now_ms: int,
) -> None:
    broker_ev = _canonical_broker_evidence(broker_evidence)
    ev_fp = compute_evidence_fingerprint(fact["financial_fact_fingerprint"], broker_ev)
    for key in (
        "symbol", "target_lot_id", "expiration_ymd", "strike", "multiplier", "contracts",
        "currency", "origin_market", "event_time_ms", "principal", "known_fee",
        "fee_status", "reserved_amount", "expected_settlement_date",
        "expected_settlement_source", "contradiction_reason", "financial_fact_fingerprint",
    ):
        record[key] = fact.get(key)
    record["fee_breakdown"] = deepcopy(fact["fee_breakdown"])
    record["stock_settlement_summary"] = deepcopy(fact["stock_settlement_summary"])
    record["broker_evidence"] = broker_ev
    record["evidence_fingerprint"] = ev_fp
    record["updated_at_ms"] = max(int(record.get("updated_at_ms") or 0), now_ms)


def reconcile_assignment_reserves(
    previous: Mapping[str, Any] | None,
    facts_by_event_id: Mapping[str, Mapping[str, Any]],
    *,
    account: str,
    binding: str,
    now_ms: int,
    broker_evidence_by_event_id: Mapping[str, Mapping[str, Any]] | None = None,
    ledger_watermark: Mapping[str, Any] | None = None,
    persist: bool = True,
    recent_days: int = DEFAULT_BOOTSTRAP_RECENT_DAYS,
    settlement_recent_days: int = DEFAULT_BOOTSTRAP_SETTLEMENT_DAYS,
) -> dict[str, Any]:
    """Deterministically reconcile assignment reserve state from authoritative ledger facts."""
    account_norm = str(account or "").strip().lower()
    binding_norm = str(binding or "").strip()
    if not account_norm or not binding_norm:
        raise ValueError("account and binding are required")

    prev = previous if isinstance(previous, Mapping) else None
    if prev is not None and prev.get("binding") and prev.get("binding") != binding_norm:
        raise ValueError(f"assignment_reserve_binding_mismatch: {prev.get('binding')} != {binding_norm}")

    records: dict[str, dict[str, Any]] = deepcopy(dict(prev.get("records") or {})) if prev else {}
    operations: dict[str, dict[str, Any]] = deepcopy(dict(prev.get("operations") or {})) if prev else {}
    aborted_operations: dict[str, dict[str, Any]] = (
        deepcopy(dict(prev.get("aborted_operations") or {})) if prev else {}
    )
    bootstrap = deepcopy(dict(prev.get("bootstrap"))) if (prev and isinstance(prev.get("bootstrap"), Mapping)) else None
    has_durable_bootstrap = bool(bootstrap and bootstrap.get("completed_at_ms"))
    evidence_map = broker_evidence_by_event_id or {}

    if not has_durable_bootstrap:
        if persist:
            bootstrap = {
                "completed_at_ms": now_ms,
                "recent_days": int(recent_days),
                "settlement_recent_days": int(settlement_recent_days),
                "baseline_event_ids": sorted(facts_by_event_id.keys()),
            }
            bootstrap_status = "completed"
        else:
            bootstrap = None
            bootstrap_status = "uninitialized_conservative"
    else:
        bootstrap_status = "completed"

    mutated = prev is None
    if prev is not None and prev.get("bootstrap_status") != bootstrap_status:
        mutated = True

    for event_id in sorted(facts_by_event_id.keys()):
        fact = facts_by_event_id[event_id]
        broker_ev = evidence_map.get(event_id)
        is_voided = bool(fact.get("is_voided"))
        has_contradiction = bool(fact.get("contradiction_reason"))
        existing = records.get(event_id)

        if existing is None:
            if is_voided or fact.get("authoritative_ownership_excluded"):
                continue
            if has_contradiction:
                initial_status = "conflict"
                conflict_kind = "ledger_fact_contradiction"
            elif not has_durable_bootstrap and persist:
                if _is_recent_or_doubtful_for_bootstrap(
                    fact,
                    now_ms=now_ms,
                    recent_days=recent_days,
                    settlement_recent_days=settlement_recent_days,
                ):
                    initial_status = "pending"
                else:
                    initial_status = "historical_exempt"
                conflict_kind = None
            else:
                # Either already bootstrapped (late backfill NEVER exempted by old date)
                # or unbootstrapped read-only (conservative: never self-exempt by age).
                initial_status = "pending"
                conflict_kind = None
            records[event_id] = _new_record_from_fact(
                fact,
                status=initial_status,
                conflict_kind=conflict_kind,
                broker_evidence=broker_ev,
                now_ms=now_ms,
            )
            mutated = True
            continue

        # Existing record
        cur_status = str(existing.get("status") or "")
        if is_voided:
            if cur_status != "voided":
                existing["status"] = "voided"
                existing["conflict_kind"] = None
                existing["proposed_fact"] = None
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                existing["updated_at_ms"] = now_ms
                existing.setdefault("audit_history", []).append(
                    {"action": "voided_by_ledger", "at_ms": now_ms, "state_version": existing["state_version"]}
                )
                mutated = True
            continue

        if fact.get("authoritative_ownership_excluded"):
            exclusion_reason = str(fact.get("ownership_exclusion_reason") or "ownership_reassigned")
            if cur_status != "voided" and (
                cur_status != "conflict"
                or existing.get("conflict_kind") != "ownership_reassigned"
                or existing.get("ownership_exclusion_reason") != exclusion_reason
            ):
                existing["status"] = "conflict"
                existing["conflict_kind"] = "ownership_reassigned"
                existing["ownership_exclusion_reason"] = exclusion_reason
                existing["proposed_fact"] = None
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                existing["updated_at_ms"] = now_ms
                existing.setdefault("audit_history", []).append(
                    {
                        "action": "ownership_reassigned_by_ledger",
                        "reason": exclusion_reason,
                        "at_ms": now_ms,
                        "state_version": existing["state_version"],
                    }
                )
                mutated = True
            continue

        if cur_status == "voided":
            # Re-appeared non-voided (rare repair) -> re-enter pending or contradiction
            _apply_fact_fields(existing, fact, broker_ev, now_ms=now_ms)
            existing["status"] = "conflict" if has_contradiction else "pending"
            existing["conflict_kind"] = "ledger_fact_contradiction" if has_contradiction else None
            existing["state_version"] = int(existing.get("state_version") or 1) + 1
            mutated = True
            continue

        new_fin_fp = fact["financial_fact_fingerprint"]
        fetch_failed = _broker_evidence_fetch_failed(broker_ev)
        prev_broker_ev = existing.get("broker_evidence")
        prev_scope_valid = _broker_evidence_matches_fact_scope(prev_broker_ev, fact)
        prev_obs_ms = int(existing.get("evidence_observed_at_ms") or 0)
        if fetch_failed:
            # Preserve prior valid broker_evidence ONLY when its (date, currency, order) scope
            # still matches the current ledger fact; if ledger fact changed scope and the new
            # fetch failed, clear stale evidence to {} (unknown) rather than reusing old-date flows.
            effective_broker_ev = (
                _canonical_broker_evidence(prev_broker_ev) if prev_scope_valid else {}
            )
            if not prev_scope_valid:
                existing.pop("evidence_observed_at_ms", None)
            existing["last_evidence_fetch_error"] = (
                list(broker_ev.get("errors") or [])
                if isinstance(broker_ev, Mapping)
                else ["evidence_fetch_failed"]
            )
        elif broker_ev is not None:
            incoming_obs_ms = (
                int(broker_ev["evidence_observed_at_ms"])
                if isinstance(broker_ev, Mapping) and broker_ev.get("evidence_observed_at_ms") is not None
                else now_ms
            )
            # Reject out-of-order stale broker evidence from an earlier tick if a newer observation
            # for the SAME (date, currency, order) scope has already been committed.
            if prev_scope_valid and prev_obs_ms > incoming_obs_ms:
                effective_broker_ev = _canonical_broker_evidence(prev_broker_ev)
            else:
                effective_broker_ev = _canonical_broker_evidence(broker_ev)
                existing["evidence_observed_at_ms"] = incoming_obs_ms
                existing.pop("last_evidence_fetch_error", None)
        else:
            effective_broker_ev = (
                _canonical_broker_evidence(prev_broker_ev) if prev_scope_valid else {}
            )
        new_ev_fp = compute_evidence_fingerprint(new_fin_fp, effective_broker_ev)

        if cur_status == "pending":
            if has_contradiction:
                _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                existing["status"] = "conflict"
                existing["conflict_kind"] = "ledger_fact_contradiction"
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                mutated = True
            elif (
                new_fin_fp != existing.get("financial_fact_fingerprint")
                or new_ev_fp != existing.get("evidence_fingerprint")
            ):
                _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                mutated = True
            continue

        if cur_status == "confirmed":
            confirmed_snap = existing.get("confirmed_snapshot") or {}
            confirmed_fin_fp = confirmed_snap.get("financial_fact_fingerprint") or existing.get("financial_fact_fingerprint")
            # ONLY authoritative financial fact changes trigger conflict on confirmed records;
            # read-only broker evidence updates NEVER trigger spurious conflict on confirmed records.
            if new_fin_fp != confirmed_fin_fp:
                existing["proposed_fact"] = deepcopy(dict(fact))
                existing["broker_evidence"] = effective_broker_ev
                existing["evidence_fingerprint"] = new_ev_fp
                existing["status"] = "conflict"
                existing["conflict_kind"] = (
                    "ledger_fact_contradiction" if has_contradiction else "post_confirm_fact_change"
                )
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                existing["updated_at_ms"] = now_ms
                existing.setdefault("audit_history", []).append(
                    {
                        "action": "conflict_detected",
                        "conflict_kind": existing["conflict_kind"],
                        "at_ms": now_ms,
                        "state_version": existing["state_version"],
                        "new_financial_fact_fingerprint": new_fin_fp,
                    }
                )
                mutated = True
            continue

        if cur_status == "conflict":
            cur_kind = str(existing.get("conflict_kind") or "")
            if cur_kind == "ledger_fact_contradiction":
                if not has_contradiction:
                    confirmed_snap = existing.get("confirmed_snapshot")
                    if isinstance(confirmed_snap, Mapping) and confirmed_snap:
                        confirmed_fin_fp = confirmed_snap.get("financial_fact_fingerprint")
                        if new_fin_fp == confirmed_fin_fp:
                            _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                            existing["status"] = "confirmed"
                            existing["conflict_kind"] = None
                            existing["proposed_fact"] = None
                        else:
                            existing["proposed_fact"] = deepcopy(dict(fact))
                            existing["broker_evidence"] = effective_broker_ev
                            existing["evidence_fingerprint"] = new_ev_fp
                            existing["status"] = "conflict"
                            existing["conflict_kind"] = "post_confirm_fact_change"
                    else:
                        _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                        existing["status"] = "pending"
                        existing["conflict_kind"] = None
                        existing["proposed_fact"] = None
                    existing["state_version"] = int(existing.get("state_version") or 1) + 1
                    existing["updated_at_ms"] = now_ms
                    mutated = True
                elif new_fin_fp != existing.get("financial_fact_fingerprint"):
                    _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                    existing["state_version"] = int(existing.get("state_version") or 1) + 1
                    mutated = True
            elif cur_kind == "ownership_reassigned":
                # Ownership returned back to this physical account! Clear ownership_reassigned,
                # bump state_version (invalidating any stale dismissal preview), and restore
                # pending / confirmed / post_confirm_fact_change according to current facts.
                existing.pop("ownership_exclusion_reason", None)
                confirmed_snap = existing.get("confirmed_snapshot")
                if isinstance(confirmed_snap, Mapping) and confirmed_snap:
                    confirmed_fin_fp = confirmed_snap.get("financial_fact_fingerprint")
                    if has_contradiction:
                        existing["proposed_fact"] = deepcopy(dict(fact))
                        existing["broker_evidence"] = effective_broker_ev
                        existing["evidence_fingerprint"] = new_ev_fp
                        existing["status"] = "conflict"
                        existing["conflict_kind"] = "ledger_fact_contradiction"
                        existing["contradiction_reason"] = fact.get("contradiction_reason")
                    elif new_fin_fp == confirmed_fin_fp:
                        _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                        existing["status"] = "confirmed"
                        existing["conflict_kind"] = None
                        existing["proposed_fact"] = None
                    else:
                        existing["proposed_fact"] = deepcopy(dict(fact))
                        existing["broker_evidence"] = effective_broker_ev
                        existing["evidence_fingerprint"] = new_ev_fp
                        existing["status"] = "conflict"
                        existing["conflict_kind"] = "post_confirm_fact_change"
                else:
                    _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                    existing["status"] = "conflict" if has_contradiction else "pending"
                    existing["conflict_kind"] = "ledger_fact_contradiction" if has_contradiction else None
                    existing["proposed_fact"] = None
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                existing["updated_at_ms"] = max(int(existing.get("updated_at_ms") or 0), now_ms)
                existing.setdefault("audit_history", []).append(
                    {
                        "action": "ownership_restored_to_account",
                        "restored_status": existing["status"],
                        "restored_conflict_kind": existing.get("conflict_kind"),
                        "at_ms": now_ms,
                        "state_version": existing["state_version"],
                    }
                )
                mutated = True
            elif cur_kind == "post_confirm_fact_change":
                if has_contradiction:
                    existing["proposed_fact"] = deepcopy(dict(fact))
                    existing["conflict_kind"] = "ledger_fact_contradiction"
                    existing["contradiction_reason"] = fact.get("contradiction_reason")
                    existing["state_version"] = int(existing.get("state_version") or 1) + 1
                    existing["updated_at_ms"] = now_ms
                    mutated = True
                else:
                    prev_prop_fp = (existing.get("proposed_fact") or {}).get("financial_fact_fingerprint")
                    if prev_prop_fp != new_fin_fp or new_ev_fp != existing.get("evidence_fingerprint"):
                        existing["proposed_fact"] = deepcopy(dict(fact))
                        existing["broker_evidence"] = effective_broker_ev
                        existing["evidence_fingerprint"] = new_ev_fp
                        existing["state_version"] = int(existing.get("state_version") or 1) + 1
                        existing["updated_at_ms"] = now_ms
                        mutated = True
            continue

        if cur_status == "historical_exempt":
            if has_contradiction:
                _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                existing["status"] = "conflict"
                existing["conflict_kind"] = "ledger_fact_contradiction"
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                mutated = True
            elif new_fin_fp != existing.get("financial_fact_fingerprint"):
                _apply_fact_fields(existing, fact, effective_broker_ev, now_ms=now_ms)
                existing["status"] = "pending"
                existing["state_version"] = int(existing.get("state_version") or 1) + 1
                mutated = True

    # Any previously tracked record that disappeared from ledger events without a void event
    # stays conservative unless explicitly voided (we never auto-release silently!).
    prev_gen = int(prev.get("generation") or 0) if prev else 0
    watermark_out = deepcopy(dict(ledger_watermark)) if isinstance(ledger_watermark, Mapping) else (
        deepcopy(prev.get("ledger_watermark")) if prev and isinstance(prev.get("ledger_watermark"), Mapping) else None
    )
    if prev is not None and watermark_out != prev.get("ledger_watermark"):
        mutated = True

    return {
        "schema_version": ASSIGNMENT_RESERVE_SCHEMA_VERSION,
        "account": account_norm,
        "binding": binding_norm,
        "generation": prev_gen + 1 if mutated else prev_gen,
        "bootstrap_status": bootstrap_status,
        "bootstrap": bootstrap,
        "ledger_watermark": watermark_out,
        "records": records,
        "operations": operations,
        "aborted_operations": aborted_operations,
        "updated_at_ms": now_ms if mutated or prev is None else prev.get("updated_at_ms", now_ms),
    }


def _check_idempotent_operation(
    state: Mapping[str, Any],
    *,
    operation_id: str,
    request_payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    op_id = str(operation_id or "").strip()
    if not op_id:
        raise ValueError("operation_id is required")
    req_hash = canonical_sha256(request_payload)
    existing = (state.get("operations") or {}).get(op_id)
    if existing is None:
        return None
    if existing.get("request_hash") != req_hash:
        raise ValueError(f"operation_id_conflict: {op_id}")
    return deepcopy(existing["receipt"])


def confirm_records(
    state: Mapping[str, Any],
    *,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    expected_evidence_fingerprints: Mapping[str, str],
    actor: str,
    operation_id: str,
    now_ms: int,
    note: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Manually confirm selected pending assignment records, leaving unselected pending."""
    selected = list(dict.fromkeys(str(item or "").strip() for item in event_ids if str(item or "").strip()))
    if not selected:
        raise ValueError("at least one assignment_event_id is required")
    actor_norm = str(actor or "").strip()
    if not actor_norm:
        raise ValueError("actor is required")

    req_payload = {
        "action": "confirm",
        "account": state.get("account"),
        "binding": state.get("binding"),
        "event_ids": selected,
        "expected_versions": {eid: int(expected_versions[eid]) for eid in selected if eid in expected_versions},
        "expected_evidence_fingerprints": {
            eid: str(expected_evidence_fingerprints[eid])
            for eid in selected
            if eid in expected_evidence_fingerprints
        },
        "actor": actor_norm,
        "note": str(note or "").strip(),
    }
    cached = _check_idempotent_operation(state, operation_id=operation_id, request_payload=req_payload)
    if cached is not None:
        return deepcopy(dict(state)), {**cached, "idempotent_replay": True}

    updated = deepcopy(dict(state))
    records = updated.setdefault("records", {})
    for eid in selected:
        rec = records.get(eid)
        if not isinstance(rec, Mapping):
            raise ValueError(f"assignment_record_not_found: {eid}")
        if rec.get("status") != "pending":
            raise ValueError(f"assignment_record_not_pending: {eid} status={rec.get('status')}")
        if eid not in expected_versions or int(expected_versions[eid]) != int(rec.get("state_version") or 0):
            raise ValueError(f"assignment_state_version_mismatch: {eid}")
        if (
            eid not in expected_evidence_fingerprints
            or str(expected_evidence_fingerprints[eid]) != str(rec.get("evidence_fingerprint") or "")
        ):
            raise ValueError(f"assignment_evidence_fingerprint_mismatch: {eid}")

    round_id = f"round_{canonical_sha256({'op': operation_id, 'eids': selected, 'at': now_ms})[:16]}"
    confirmed_ids: list[str] = []
    for eid in selected:
        rec = records[eid]
        next_version = int(rec.get("state_version") or 1) + 1
        rec["status"] = "confirmed"
        rec["conflict_kind"] = None
        rec["state_version"] = next_version
        rec["confirmation_round_id"] = round_id
        rec["confirmed_snapshot"] = {
            "financial_fact_fingerprint": rec["financial_fact_fingerprint"],
            "evidence_fingerprint": rec["evidence_fingerprint"],
            "principal": rec["principal"],
            "known_fee": rec["known_fee"],
            "fee_status": rec["fee_status"],
            "reserved_amount": rec["reserved_amount"],
            "currency": rec["currency"],
            "contracts": rec["contracts"],
            "confirmed_at_ms": now_ms,
            "confirmed_by": actor_norm,
            "confirmation_operation_id": operation_id,
            "confirmation_round_id": round_id,
            "note": str(note or "").strip(),
        }
        rec["updated_at_ms"] = now_ms
        rec.setdefault("audit_history", []).append(
            {
                "action": "confirmed",
                "at_ms": now_ms,
                "actor": actor_norm,
                "operation_id": operation_id,
                "confirmation_round_id": round_id,
                "state_version": next_version,
                "note": str(note or "").strip(),
            }
        )
        confirmed_ids.append(eid)

    updated["generation"] = int(updated.get("generation") or 0) + 1
    updated["updated_at_ms"] = now_ms
    receipt = {
        "action": "confirm",
        "operation_id": operation_id,
        "account": updated.get("account"),
        "binding": updated.get("binding"),
        "confirmed_event_ids": confirmed_ids,
        "confirmation_round_id": round_id,
        "state_versions": {eid: records[eid]["state_version"] for eid in confirmed_ids},
        "generation": updated["generation"],
        "at_ms": now_ms,
        "idempotent_replay": False,
    }
    updated.setdefault("operations", {})[operation_id] = {
        "request_hash": canonical_sha256(req_payload),
        "receipt": deepcopy(receipt),
        "at_ms": now_ms,
    }
    return updated, receipt


def undo_confirmations(
    state: Mapping[str, Any],
    *,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    expected_rounds: Mapping[str, str],
    actor: str,
    operation_id: str,
    now_ms: int,
    reason: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Undo manual confirmation, restoring records to pending with strictly bumped state_version."""
    selected = list(dict.fromkeys(str(item or "").strip() for item in event_ids if str(item or "").strip()))
    if not selected:
        raise ValueError("at least one assignment_event_id is required")
    actor_norm = str(actor or "").strip()
    if not actor_norm:
        raise ValueError("actor is required")

    req_payload = {
        "action": "undo",
        "account": state.get("account"),
        "binding": state.get("binding"),
        "event_ids": selected,
        "expected_versions": {eid: int(expected_versions[eid]) for eid in selected if eid in expected_versions},
        "expected_rounds": {eid: str(expected_rounds[eid]) for eid in selected if eid in expected_rounds},
        "actor": actor_norm,
        "reason": str(reason or "").strip(),
    }
    cached = _check_idempotent_operation(state, operation_id=operation_id, request_payload=req_payload)
    if cached is not None:
        return deepcopy(dict(state)), {**cached, "idempotent_replay": True}

    updated = deepcopy(dict(state))
    records = updated.setdefault("records", {})
    for eid in selected:
        rec = records.get(eid)
        if not isinstance(rec, Mapping):
            raise ValueError(f"assignment_record_not_found: {eid}")
        if rec.get("status") != "confirmed":
            raise ValueError(f"assignment_record_not_confirmed: {eid} status={rec.get('status')}")
        if eid not in expected_versions or int(expected_versions[eid]) != int(rec.get("state_version") or 0):
            raise ValueError(f"assignment_state_version_mismatch: {eid}")
        if (
            eid not in expected_rounds
            or not str(expected_rounds[eid]).strip()
            or str(expected_rounds[eid]) != str(rec.get("confirmation_round_id") or "")
        ):
            raise ValueError(f"assignment_confirmation_round_mismatch: {eid}")

    undone_ids: list[str] = []
    for eid in selected:
        rec = records[eid]
        prev_round = rec.get("confirmation_round_id")
        next_version = int(rec.get("state_version") or 1) + 1
        rec["status"] = "pending"
        rec["conflict_kind"] = None
        rec["state_version"] = next_version
        rec["confirmation_round_id"] = None
        rec["confirmed_snapshot"] = None
        rec["updated_at_ms"] = now_ms
        rec.setdefault("audit_history", []).append(
            {
                "action": "undo_confirmation",
                "at_ms": now_ms,
                "actor": actor_norm,
                "operation_id": operation_id,
                "undone_confirmation_round_id": prev_round,
                "state_version": next_version,
                "reason": str(reason or "").strip(),
            }
        )
        undone_ids.append(eid)

    updated["generation"] = int(updated.get("generation") or 0) + 1
    updated["updated_at_ms"] = now_ms
    receipt = {
        "action": "undo",
        "operation_id": operation_id,
        "account": updated.get("account"),
        "binding": updated.get("binding"),
        "undone_event_ids": undone_ids,
        "state_versions": {eid: records[eid]["state_version"] for eid in undone_ids},
        "generation": updated["generation"],
        "at_ms": now_ms,
        "idempotent_replay": False,
    }
    updated.setdefault("operations", {})[operation_id] = {
        "request_hash": canonical_sha256(req_payload),
        "receipt": deepcopy(receipt),
        "at_ms": now_ms,
    }
    return updated, receipt


def recover_conflict_records(
    state: Mapping[str, Any],
    *,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    actor: str,
    operation_id: str,
    now_ms: int,
    reason: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Recover post_confirm_fact_change conflict records back to pending adopting updated facts."""
    selected = list(dict.fromkeys(str(item or "").strip() for item in event_ids if str(item or "").strip()))
    if not selected:
        raise ValueError("at least one assignment_event_id is required")
    actor_norm = str(actor or "").strip()
    if not actor_norm:
        raise ValueError("actor is required")

    req_payload = {
        "action": "recover_to_pending",
        "account": state.get("account"),
        "binding": state.get("binding"),
        "event_ids": selected,
        "expected_versions": {eid: int(expected_versions[eid]) for eid in selected if eid in expected_versions},
        "actor": actor_norm,
        "reason": str(reason or "").strip(),
    }
    cached = _check_idempotent_operation(state, operation_id=operation_id, request_payload=req_payload)
    if cached is not None:
        return deepcopy(dict(state)), {**cached, "idempotent_replay": True}

    updated = deepcopy(dict(state))
    records = updated.setdefault("records", {})
    seen_kinds: set[str] = set()
    for eid in selected:
        rec = records.get(eid)
        if not isinstance(rec, Mapping):
            raise ValueError(f"assignment_record_not_found: {eid}")
        ckind = str(rec.get("conflict_kind") or "")
        if rec.get("status") != "conflict" or ckind not in {"post_confirm_fact_change", "ownership_reassigned"}:
            raise ValueError(
                f"assignment_record_not_recoverable_conflict: {eid} "
                f"status={rec.get('status')} kind={rec.get('conflict_kind')}"
            )
        seen_kinds.add(ckind)
        if eid not in expected_versions or int(expected_versions[eid]) != int(rec.get("state_version") or 0):
            raise ValueError(f"assignment_state_version_mismatch: {eid}")
        if ckind == "post_confirm_fact_change":
            proposed = rec.get("proposed_fact")
            if not isinstance(proposed, Mapping) or proposed.get("contradiction_reason"):
                raise ValueError(f"assignment_proposed_fact_unavailable: {eid}")
    if len(seen_kinds) > 1:
        raise ValueError("assignment_conflict_mixed_kinds_not_allowed")

    recovered_ids: list[str] = []
    dismissed_ids: list[str] = []
    for eid in selected:
        rec = records[eid]
        ckind = str(rec.get("conflict_kind") or "")
        next_version = int(rec.get("state_version") or 1) + 1
        if ckind == "ownership_reassigned":
            rec["status"] = "voided"
            rec["conflict_kind"] = None
            rec["proposed_fact"] = None
            rec["state_version"] = next_version
            rec["updated_at_ms"] = max(int(rec.get("updated_at_ms") or 0), now_ms)
            rec.setdefault("audit_history", []).append(
                {
                    "action": "dismiss_reassigned_ownership",
                    "at_ms": now_ms,
                    "actor": actor_norm,
                    "operation_id": operation_id,
                    "ownership_exclusion_reason": rec.get("ownership_exclusion_reason"),
                    "state_version": next_version,
                    "reason": str(reason or "").strip(),
                }
            )
            dismissed_ids.append(eid)
            continue
        proposed = rec["proposed_fact"]
        prev_confirmed = deepcopy(rec.get("confirmed_snapshot"))
        _apply_fact_fields(rec, proposed, rec.get("broker_evidence"), now_ms=now_ms)
        rec["status"] = "pending"
        rec["conflict_kind"] = None
        rec["proposed_fact"] = None
        rec["confirmation_round_id"] = None
        rec["confirmed_snapshot"] = None
        rec["state_version"] = next_version
        rec.setdefault("audit_history", []).append(
            {
                "action": "recover_to_pending",
                "at_ms": now_ms,
                "actor": actor_norm,
                "operation_id": operation_id,
                "previous_confirmed_snapshot": prev_confirmed,
                "adopted_financial_fact_fingerprint": rec["financial_fact_fingerprint"],
                "state_version": next_version,
                "reason": str(reason or "").strip(),
            }
        )
        recovered_ids.append(eid)

    updated["generation"] = int(updated.get("generation") or 0) + 1
    updated["updated_at_ms"] = max(int(updated.get("updated_at_ms") or 0), now_ms)
    affected_ids = recovered_ids + dismissed_ids
    receipt = {
        "action": "dismiss_reassigned" if dismissed_ids else "recover_to_pending",
        "operation_id": operation_id,
        "account": updated.get("account"),
        "binding": updated.get("binding"),
        "recovered_event_ids": recovered_ids,
        "dismissed_reassigned_event_ids": dismissed_ids,
        "state_versions": {eid: records[eid]["state_version"] for eid in affected_ids},
        "generation": updated["generation"],
        "at_ms": now_ms,
        "idempotent_replay": False,
    }
    updated.setdefault("operations", {})[operation_id] = {
        "request_hash": canonical_sha256(req_payload),
        "receipt": deepcopy(receipt),
        "at_ms": now_ms,
    }
    return updated, receipt


def restore_historical_exempt_records(
    state: Mapping[str, Any],
    *,
    event_ids: Sequence[str],
    expected_versions: Mapping[str, int],
    actor: str,
    operation_id: str,
    now_ms: int,
    reason: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Allow an operator to restore a historical_exempt record back into pending."""
    selected = list(dict.fromkeys(str(item or "").strip() for item in event_ids if str(item or "").strip()))
    if not selected:
        raise ValueError("at least one assignment_event_id is required")
    actor_norm = str(actor or "").strip()
    if not actor_norm:
        raise ValueError("actor is required")

    req_payload = {
        "action": "restore_exempt",
        "account": state.get("account"),
        "binding": state.get("binding"),
        "event_ids": selected,
        "expected_versions": {eid: int(expected_versions[eid]) for eid in selected if eid in expected_versions},
        "actor": actor_norm,
        "reason": str(reason or "").strip(),
    }
    cached = _check_idempotent_operation(state, operation_id=operation_id, request_payload=req_payload)
    if cached is not None:
        return deepcopy(dict(state)), {**cached, "idempotent_replay": True}

    updated = deepcopy(dict(state))
    records = updated.setdefault("records", {})
    for eid in selected:
        rec = records.get(eid)
        if not isinstance(rec, Mapping):
            raise ValueError(f"assignment_record_not_found: {eid}")
        if rec.get("status") != "historical_exempt":
            raise ValueError(f"assignment_record_not_historical_exempt: {eid} status={rec.get('status')}")
        if eid not in expected_versions or int(expected_versions[eid]) != int(rec.get("state_version") or 0):
            raise ValueError(f"assignment_state_version_mismatch: {eid}")

    restored_ids: list[str] = []
    for eid in selected:
        rec = records[eid]
        next_version = int(rec.get("state_version") or 1) + 1
        rec["status"] = "pending"
        rec["state_version"] = next_version
        rec["updated_at_ms"] = now_ms
        rec.setdefault("audit_history", []).append(
            {
                "action": "restore_from_historical_exempt",
                "at_ms": now_ms,
                "actor": actor_norm,
                "operation_id": operation_id,
                "state_version": next_version,
                "reason": str(reason or "").strip(),
            }
        )
        restored_ids.append(eid)

    updated["generation"] = int(updated.get("generation") or 0) + 1
    updated["updated_at_ms"] = now_ms
    receipt = {
        "action": "restore_exempt",
        "operation_id": operation_id,
        "account": updated.get("account"),
        "binding": updated.get("binding"),
        "restored_event_ids": restored_ids,
        "state_versions": {eid: records[eid]["state_version"] for eid in restored_ids},
        "generation": updated["generation"],
        "at_ms": now_ms,
        "idempotent_replay": False,
    }
    updated.setdefault("operations", {})[operation_id] = {
        "request_hash": canonical_sha256(req_payload),
        "receipt": deepcopy(receipt),
        "at_ms": now_ms,
    }
    return updated, receipt


def assignment_reserve_summary(state: Mapping[str, Any]) -> dict[str, Any]:
    """Build deterministic reserve summary for downstream cash occupancy & capacity consumers."""
    records = state.get("records") if isinstance(state.get("records"), Mapping) else {}
    totals_dec: dict[str, Decimal] = {}
    blocked_currencies: set[str] = set()
    conflict_reasons_by_ccy: dict[str, list[str]] = {}
    pending_ids: list[str] = []
    conflict_ids: list[str] = []
    fee_unknown_ids: list[str] = []
    pending_items: list[dict[str, Any]] = []
    fingerprint_records: dict[str, dict[str, Any]] = {}

    for eid in sorted(records.keys()):
        rec = records[eid]
        if not isinstance(rec, Mapping):
            continue
        status = str(rec.get("status") or "")
        ccy = normalize_currency(rec.get("currency") or "")
        proposed = rec.get("proposed_fact") if isinstance(rec.get("proposed_fact"), Mapping) else None
        prop_ccy = normalize_currency(proposed.get("currency") or "") if proposed else ""
        fingerprint_records[eid] = {
            "status": status,
            "conflict_kind": rec.get("conflict_kind"),
            "state_version": int(rec.get("state_version") or 0),
            "financial_fact_fingerprint": rec.get("financial_fact_fingerprint"),
            "reserved_amount": rec.get("reserved_amount"),
            "currency": ccy,
            "proposed_currency": prop_ccy or None,
            "confirmation_round_id": rec.get("confirmation_round_id"),
        }
        if status == "pending":
            pending_ids.append(eid)
            if rec.get("fee_status") != "known":
                fee_unknown_ids.append(eid)
            amt = _dec(rec.get("reserved_amount"))
            if ccy not in _SUPPORTED_CURRENCIES or amt is None or amt < 0:
                blocked_currencies.add(ccy or "UNKNOWN")
                conflict_reasons_by_ccy.setdefault(ccy or "UNKNOWN", []).append("assignment_reserve_amount_invalid")
            else:
                totals_dec[ccy] = totals_dec.get(ccy, Decimal("0")) + amt
                pending_items.append(
                    {
                        "assignment_event_id": eid,
                        "symbol": rec.get("symbol"),
                        "currency": ccy,
                        "contracts": rec.get("contracts"),
                        "principal": rec.get("principal"),
                        "known_fee": rec.get("known_fee"),
                        "fee_status": rec.get("fee_status"),
                        "reserved_amount": rec.get("reserved_amount"),
                        "expected_settlement_date": rec.get("expected_settlement_date"),
                        "state_version": rec.get("state_version"),
                        "evidence_fingerprint": rec.get("evidence_fingerprint"),
                    }
                )
        elif status == "conflict":
            conflict_ids.append(eid)
            target_ccy = ccy if ccy in _SUPPORTED_CURRENCIES else "UNKNOWN"
            reason = str(rec.get("conflict_kind") or "assignment_reserve_conflict")
            if rec.get("contradiction_reason"):
                reason = f"{reason}:{rec['contradiction_reason']}"
            affected_ccys = {target_ccy}
            if prop_ccy:
                affected_ccys.add(prop_ccy if prop_ccy in _SUPPORTED_CURRENCIES else "UNKNOWN")
            for blocked_ccy in sorted(affected_ccys):
                blocked_currencies.add(blocked_ccy)
                conflict_reasons_by_ccy.setdefault(blocked_ccy, []).append(reason)

    reserved_by_currency = {
        ccy: float(quantize_money(amount))
        for ccy, amount in sorted(totals_dec.items())
        if amount > 0
    }
    blocked_sorted = sorted(blocked_currencies)
    state_fp = canonical_sha256(
        {
            "account": state.get("account"),
            "binding": state.get("binding"),
            "bootstrap_status": state.get("bootstrap_status"),
            "records": fingerprint_records,
        }
    )
    return {
        "status": "available",
        "reason": "ok" if not blocked_sorted else "assignment_reserve_currency_conflict",
        "account": state.get("account"),
        "binding": state.get("binding"),
        "generation": int(state.get("generation") or 0),
        "bootstrap_status": state.get("bootstrap_status") or "uninitialized_conservative",
        "reserved_by_currency": reserved_by_currency,
        "blocked_currencies": blocked_sorted,
        "conflict_reasons_by_currency": {
            ccy: sorted(set(reasons)) for ccy, reasons in sorted(conflict_reasons_by_ccy.items())
        },
        "pending_event_ids": pending_ids,
        "conflict_event_ids": conflict_ids,
        "fee_unknown_event_ids": fee_unknown_ids,
        "pending_items": pending_items,
        "temporary_double_suppression_notice": (
            TEMPORARY_DOUBLE_SUPPRESSION_NOTICE if pending_ids else None
        ),
        "ledger_watermark": deepcopy(state.get("ledger_watermark")),
        "state_fingerprint": state_fp,
    }


__all__ = [
    "ASSIGNMENT_RESERVE_SCHEMA_VERSION",
    "DEFAULT_BOOTSTRAP_RECENT_DAYS",
    "DEFAULT_BOOTSTRAP_SETTLEMENT_DAYS",
    "TEMPORARY_DOUBLE_SUPPRESSION_NOTICE",
    "assignment_reserve_summary",
    "compute_evidence_fingerprint",
    "compute_expected_settlement_date",
    "confirm_records",
    "extract_short_put_assignment_facts",
    "reconcile_assignment_reserves",
    "recover_conflict_records",
    "restore_historical_exempt_records",
    "undo_confirmations",
]
