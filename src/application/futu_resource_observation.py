"""Scoped point observations from the same Futu preparation as the position book."""
from collections import defaultdict
from decimal import DecimalException

from domain.domain.option_position_identity import normalize_currency
from domain.domain.performance.evaluation import number
from domain.domain.trade_contract_identity import canonical_contract_symbol
from domain.domain.trade_execution import execution_instant_milliseconds as instant
from src.application.account_config import normalize_accounts
from src.application.config_profiles import apply_profiles
from src.application.config_sections import resolve_templates_config, resolve_watchlist_config
from src.application.futu_position_book import evidence_digest
from src.application.opend_normalize import POSITION_ACCOUNT_FIELDS, POSITION_CURRENCY_FIELDS
from src.application.portfolio_context_service import cash_snapshot_is_usable


_INVALID = (ValueError, KeyError, TypeError, AttributeError, DecimalException, OverflowError)
_CURRENCY = {"us": "USD", "hk": "HKD"}


def capture_scope(context, config, account, config_digest):
    """Use the account's already filtered run config. Never consult today's watchlist on read."""
    receipt = context.get("evaluation_position_receipt", {})
    market = context.get("capacity_authority", {}).get("market")
    if (receipt.get("complete") is not True or market not in _CURRENCY
            or config.get("portfolio", {}).get("account") != account
            or config.get("_resolved", {}).get("market") != market):
        return None
    held = {canonical_contract_symbol(r["instrument_ref"]["symbol"])
            for r in context["position_snapshot_input"]["rows"]
            if r["instrument_ref"]["asset_type"] == "stock" and r["instrument_ref"]["market"] == market.upper()}
    templates = resolve_templates_config(config)
    claims = defaultdict(set)
    for item in resolve_watchlist_config(config):
        symbol = canonical_contract_symbol(item.get("symbol"))
        if symbol not in held or str(item.get("broker", "")).lower() != market:
            continue
        try:
            if "accounts" in item and account not in normalize_accounts(item["accounts"], fallback=(), strict=True):
                continue
            enabled = apply_profiles(item, templates).get("sell_call", {}).get("enabled")
            claims[symbol].add(enabled if type(enabled) is bool else None)
        except _INVALID:
            claims[symbol].add(None)
    return {"account_config_sha256": config_digest, "market": market,
            "covered_call": {s: next(iter(v)) for s, v in claims.items() if len(v) == 1 and None not in v}}


def _scalar(text):
    # Balances are already sealed as repr strings. Do not evaluate diagnostic text.
    if not isinstance(text, str):
        raise ValueError("invalid_balance_component")
    if len(text) > 1 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = text[1:-1]
    return text.strip()


def _echoes(raw, names):
    # Compare the sealed representation before unquoting. A true null is
    # repr(None); the literal string 'None' is an explicit, invalid echo.
    for name in names:
        if name in raw and raw[name] != "None":
            value = _scalar(raw[name])
            if value:
                yield value


def _ceiling(payload, receipt, external, market):
    proof = receipt["balance"]
    rows = payload["cash_source_rows"]
    stamp = proof["observed_at"]
    if (proof["complete"] is not True or len(rows) != 1 or proof["response_sha256"] != evidence_digest(rows)
            or payload["cash_source_observed_at"] != stamp):
        return {"reason": "balance_response_unverified"}
    raw, = rows
    if (any(value != external for value in _echoes(raw, POSITION_ACCOUNT_FIELDS))
            or any(value.upper() != "REAL" for value in _echoes(raw, ("trd_env", "trdEnv", "trade_env", "tradeEnv")))):
        return {"reason": "balance_identity_unverified"}
    if any(instant(_scalar(raw[k])) != instant(stamp)
           for k in ("observed_at_utc", "source_as_of_utc", "as_of_utc") if k in raw):
        return {"reason": "balance_time_conflict"}
    if (not cash_snapshot_is_usable(payload) or instant(payload["cash_snapshot"]["source_observed_at"]) != instant(stamp)
            or payload["cash_balance_reliable"] is not True or payload["cash_balance_unavailable_by_row"]):
        return {"reason": "balance_freshness_or_scope_unverified"}
    currency = _CURRENCY[market]
    field = market + "_cash"
    if field not in raw:
        return {"reason": "native_currency_cash_missing"}
    if "frozen_cash" not in raw or number(_scalar(raw["frozen_cash"])) != 0:
        return {"reason": "cash_freeze_scope_unverified"}
    amount = number(_scalar(raw[field]))
    cap = payload["cash_capacity_by_currency"][currency]
    components = payload["cash_components_by_currency"]
    parts = components[currency]
    # The capacity reader assigns a fund to the first currency alias. If
    # another alias claims that fund here, this ceiling is also disputed.
    if (any(ccy != currency and number(fields.get("fund_assets", 0)) for ccy, fields in components.items())
            and any(normalize_currency(v) == currency for v in _echoes(raw, (*POSITION_CURRENCY_FIELDS, "cash_currency")))):
        return {"reason": "native_cash_adjusted_or_conflicting"}
    reserve = payload.get("withdrawal_reserve", {}).get("reserved_by_currency", {})
    if (cap["currency"] != currency or cap["market"] != market or cap["trd_env"] != "REAL"
            or cap["futu_account_id"] != external or cap["capacity_authority_status"] != "available"
            or cap["capacity_identity_hash"] != payload["capacity_identity_hash"]
            or cap["pool_additive_across_candidates"] is not False or cap["source_observed_at"] != stamp
            or amount != number(cap["amount"]) or amount != number(payload["cash_by_currency"][currency])
            or amount != number(parts[field]) or any(number(v) for k, v in parts.items() if k != field)
            or number(reserve.get(currency, 0))):
        return {"reason": "native_cash_adjusted_or_conflicting"}
    return {"ceiling": str(amount), "response_sha256": proof["response_sha256"]}


def _sellable(raw, row):
    try:
        responses = {number(raw[k]) for k in ("can_sell_qty", "can_sell_quantity", "sellable_qty")
                     if raw.get(k) not in (None, "")}
        value = number(row["sellable_quantity"])
        if responses == {value} and 0 <= value <= number(row["quantity"]):
            # Preserve the existing integer wire format and the exact decimal
            # for a partial share. This observation is not a deliverable count.
            return int(value) if value == value.to_integral_value() else str(value)
    except _INVALID:
        pass
    return None


def same_stock_instant(book, raw, at, source_time, *, holding=False):
    # A valid position may have an explicitly older valuation. Preserve the
    # quantity for the cutoff, but never move a price to the receipt time.
    times = [source_time, book.get("source_as_of_utc"), raw.get("source_as_of_utc"), raw.get("observed_at_utc")]
    if holding:
        times.append(raw.get("as_of_utc"))
    times.extend(proof.get("original_time") for proof in book["source_evidence"])
    try:
        return all(instant(t) == at for t in times if t is not None)
    except _INVALID:
        return False


def project_resources(payload, book, external, config_digest, source_time):
    """Project independently from price. Only a normal, direct, sealed observation is eligible."""
    scope = payload.get("evaluation_resource_scope")
    if (not isinstance(scope, dict) or not config_digest or scope.get("account_config_sha256") != config_digest
            or payload.get("context_source") != "futu_direct"
            or scope.get("market") != payload["capacity_authority"].get("market")):
        return {}
    market = scope["market"]
    receipt = payload["evaluation_position_receipt"]
    output = {_CURRENCY[m.lower()]: {} for m in book["scope"]["markets"] if m.lower() in _CURRENCY}
    if market not in _CURRENCY or _CURRENCY[market] not in output:
        return {}
    try:
        cash_at = instant(receipt["balance"]["observed_at"])
        if type(cash_at) is int and cash_at > 0:
            try:
                value = _ceiling(payload, receipt, external, market)
            except _INVALID:
                value = {"reason": "balance_response_unverified"}
            output[_CURRENCY[market]]["cash"] = {"at_ms": cash_at, **value}
    except _INVALID:
        pass
    for row in book["rows"]:
        ref = row["instrument_ref"]
        if ref["asset_type"] != "stock" or ref["market"].lower() not in _CURRENCY:
            continue
        symbol = canonical_contract_symbol(ref["symbol"])
        raw = row["source_row"]
        at = receipt["observed_at_ms"]
        if not same_stock_instant(book, raw, at, source_time, holding=True):
            # Keep the position for the original cutoff contract. No amount or
            # sellable quantity from a different instant can constrain this call.
            output[ref["currency"]].setdefault("stocks", {})[symbol] = {
                "ceiling": None, "reason": "stock_time_conflict"}
            continue
        state = {"sellable": _sellable(raw, row)}
        enabled = scope.get("covered_call", {}).get(symbol)
        if ref["market"] == market.upper() and type(enabled) is bool:
            state["cc_enabled"] = enabled
        output[ref["currency"]].setdefault("stocks", {})[symbol] = state
    return {currency: {"config_sha256": config_digest, **summary} for currency, summary in output.items()}
