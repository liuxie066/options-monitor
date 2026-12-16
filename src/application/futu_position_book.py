"""Minimal historical valuation evidence from one already-scoped position response."""
from decimal import DecimalException
import hashlib
import json

from domain.domain.performance.evaluation import number
from domain.domain.symbol_identity import canonical_symbol
from domain.domain.trade_contract_identity import normalize_contract_expiration
from domain.domain.trade_execution import _parse_futu_option_code
from src.application.opend_normalize import (
    POSITION_ACCOUNT_FIELDS, POSITION_CODE_FIELDS, POSITION_CURRENCY_FIELDS, POSITION_QUANTITY_FIELDS,
    normalize_opend_option_type,
)


def evidence_digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode()).hexdigest()


def _values(row, fields, normalize):
    return {normalize(row[k]) for k in fields if row.get(k) not in (None, "")}


def _text(value):
    return str(value).strip().upper()


def option_terms(symbol, kind, strike, expiry, currency):
    return (symbol, kind, format(number(strike).normalize(), "f"), expiry, currency)


def _contracts(rows):
    """Preserve conflicting claims as unavailable, even alongside a valid sibling."""
    claims = []
    for raw in rows:
        codes = _values(raw, POSITION_CODE_FIELDS, _text)
        for code in sorted(codes):
            parts = _parse_futu_option_code(code)
            if not parts:
                continue
            native = option_terms(canonical_symbol(code), parts["option_type"], parts["strike"],
                                  parts["expiration_ymd"], parts["currency"])
            entry = {"terms": list(native)}
            claims.append(entry)
            try:
                aliases = (
                    (("stock_owner", "owner_code", "underlying"), canonical_symbol),
                    (("option_type", "put_call", "call_or_put"), normalize_opend_option_type),
                    (("option_strike_price", "strike_price", "strike"), lambda v: format(number(v).normalize(), "f")),
                    (("strike_time", "expiration_ymd", "expiration"), normalize_contract_expiration),
                    (POSITION_CURRENCY_FIELDS, _text),
                )
                values = [_values(raw, fields, fn) for fields, fn in aliases]
                if any(len(v) > 1 for v in values):
                    continue
                reported = tuple(next(iter(v)) if v else default for v, default in zip(values, native))
                if reported != native:
                    claims.append({"terms": list(reported)})
                    continue
                if len(codes) != 1 or not values[-1]:
                    continue
                quantity, = _values(raw, POSITION_QUANTITY_FIELDS, number)
                if not quantity:
                    claims.pop()
                    continue
                sides = _values(raw, ("position_side", "positionSide", "side"), lambda v: str(v).strip().lower())
                side, = sides or ({"short"} if quantity < 0 else {"long"})
                if (side not in ("short", "long") or (quantity < 0 and side != "short")
                        or quantity != quantity.to_integral_value()):
                    continue
                sizes = _values(raw, ("options_per_contract", "option_contract_multiplier", "option_contract_size",
                                      "contract_multiplier", "lot_size", "multiplier"), number)
                if len(sizes) > 1 or any(size <= 0 for size in sizes):
                    continue
                entry.update(side=side, contracts=int(abs(quantity)), multiplier=str(next(iter(sizes))) if sizes else None,
                             nominal_price=str(number(raw["nominal_price"])), market_value=str(number(raw["market_val"])))
            except (ValueError, TypeError, KeyError, DecimalException, OverflowError):
                # The stock observation is still useful if just this contract is disputed.
                continue
    return claims


def evaluation_position_receipt(rows, *, external, snapshot, complete):
    """Only a successful, explicitly selected response can vouch for rows with no echoed ID."""
    if not complete or snapshot.get("errors"):
        return {"complete": False}
    try:
        source, = snapshot["source_evidence"]
        for row in rows:
            if (_values(row, POSITION_ACCOUNT_FIELDS, lambda v: str(v).strip()) - {external}
                    or _values(row, ("trd_env", "trdEnv", "trade_env", "tradeEnv"), _text) - {"REAL"}):
                return {"complete": False}
        if source["content_digest"] != evidence_digest(rows):
            return {"complete": False}
        return {"schema_version": "futu_position_receipt.v1", "complete": True,
                "physical_account_ref": evidence_digest(["futu", "REAL", external]),
                "snapshot_id": snapshot["snapshot_id"], "observed_at_ms": source["received_at_ms"],
                "response_sha256": source["content_digest"], "contracts": _contracts(rows)}
    except (ValueError, TypeError, KeyError, DecimalException, OverflowError):
        return {"complete": False}
