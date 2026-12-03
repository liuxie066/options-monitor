from __future__ import annotations

from domain.domain.ledger.events import lot_id_for_open_event

import hashlib
import json
from typing import Any, Mapping, Sequence

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.ledger.position_fields import (
    _UNSET,
    PositionLotPatch,
    build_close_patch_contract,
    build_open_adjustment_patch_contract,
    build_position_lot_fields,
    decode_position_lot_patch,
    effective_expiration_ymd,
    effective_multiplier,
    effective_strike,
    exp_ms_to_ymd,
    normalize_account,
    normalize_broker,
    normalize_trade_price,
    now_ms,
    resolve_open_currency,
    strip_retired_strategy_metadata,
    strategy_metadata_fields_from_payload,
)
from domain.domain.option_position_identity import normalize_currency
from domain.domain.strategy_vocab import STRATEGY_COMBO_YIELD, canonical_strategy_id
from domain.domain.trade_contract_identity import canonical_contract_symbol, derive_trade_side, require_option_multiplier
from src.application.ledger.position_projection_runtime import (
    PositionProjectionEventSnapshot,
    run_position_projection_in_transaction,
)
from src.application.ledger.current_decision_projection import (
    capture_trade_event_decision_projection_fence,
)
from src.application.ledger.combo_membership import resolve_lot_group_bindings
from src.application.ledger.results import LedgerWriteResult
from src.application.ledger.targets import assert_position_lot_target_matches_current_state
from src.application.ledger.writer import (
    _finish_trade_event_decision_projection,
    persist_trade_event_object,
    projection_diagnostics_summary,
)
from src.application.ledger.writer_common import (
    authoritative_lot_strategy_state,
    lot_strategy_metadata_from_trade_events,
    reject_newly_formed_retired_combo_attribution,
    reject_retired_combo_yield_manual_write,
)
from src.application.ledger.lot_resolver import (
    contract_key_from_lot_fields,
    lot_contract_value,
)
from src.application.ledger.event_codec import stored_trade_event_to_ledger_event, valid_void_target_event_id
from src.application.ledger.repository import with_sqlite_repo_transaction, with_sqlite_repo_writer_lock


def _canonical_trade_symbol(value: Any) -> str:
    return canonical_contract_symbol(value)


def _lot_identity(fields: dict[str, Any]) -> dict[str, Any]:
    """The stored lot's contract identity, read from the converged shape.

    ``broker``/``account``/``symbol``/``option_type``/``strike``/
    ``expiration_ymd`` left the top level for ``contract_key`` and ``side``
    became ``position_side`` (``write-side-definition.md`` §2); the retired flat
    spellings stay readable for a row written before the shape switch.
    """
    contract_key = contract_key_from_lot_fields(fields)
    return {
        "broker": lot_contract_value(fields, contract_key, "broker", "broker"),
        "account": lot_contract_value(fields, contract_key, "account", "account"),
        "symbol": lot_contract_value(
            fields, contract_key, "underlying_symbol", "symbol"
        ),
        "option_type": lot_contract_value(
            fields, contract_key, "option_type", "option_type"
        ),
        "strike": lot_contract_value(fields, contract_key, "strike", "strike"),
        "expiration_ymd": lot_contract_value(
            fields, contract_key, "expiration_ymd", "expiration_ymd"
        ),
        "position_side": str(
            fields.get("position_side") or fields.get("side") or ""
        )
        .strip()
        .lower(),
    }


def _manual_open_event_id(
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts: int,
    price: float,
    strike: float | None,
    multiplier: float | None,
    expiration_ymd: str | None,
    currency: str,
    trade_time_ms: int,
    request_id: str | None = None,
) -> str:
    request_id_value = str(request_id or "").strip()
    if request_id_value:
        digest = hashlib.sha256(request_id_value.encode("utf-8")).hexdigest()[:24]
        return f"manual-open-request-{digest}"
    key_parts = [
        str(broker).strip().lower(),
        str(account).strip().lower(),
        str(symbol).strip().upper(),
        str(option_type).strip().lower(),
        str(side).strip().lower(),
        "open",
        str(int(contracts)),
        repr(float(price)),
        repr(float(strike)) if strike is not None else "",
        repr(float(multiplier)) if multiplier is not None else "",
        str(expiration_ymd or "").strip(),
        normalize_currency(currency),
        str(int(trade_time_ms)),
    ]
    key_str = "|".join(key_parts)
    h = hashlib.sha256(key_str.encode()).hexdigest()[:16]
    return f"manual-open-{h}"


def manual_open_request_intent_hash(
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts: int,
    currency: str | None = None,
    strike: float | None = None,
    multiplier: float | None = None,
    expiration_ymd: str | None = None,
    premium_per_share: float | None = None,
    underlying_share_locked: int | None = None,
    note: str | None = None,
    opened_at_ms: int | None = None,
    strategy_snapshot: dict[str, Any] | None = None,
    fields: dict[str, Any] | None = None,
) -> str:
    resolved_fields = dict(
        fields
        or build_position_lot_fields(
            broker=broker,
            account=account,
            symbol=symbol,
            option_type=option_type,
            side=side,
            contracts=contracts,
            currency=currency,
            strike=strike,
            multiplier=multiplier,
            expiration_ymd=expiration_ymd,
            premium_per_share=premium_per_share,
            underlying_share_locked=underlying_share_locked,
            note=note,
            opened_at_ms=opened_at_ms,
            strategy_snapshot=strategy_snapshot,
        )
    )
    snapshot = (
        dict(resolved_fields["strategy_snapshot"])
        if isinstance(resolved_fields.get("strategy_snapshot"), dict)
        else None
    )
    return _manual_open_request_intent_hash(
        broker=broker,
        account=account,
        symbol=symbol,
        option_type=option_type,
        side=side,
        contracts=contracts,
        currency=currency,
        strike=strike,
        expiration_ymd=expiration_ymd,
        underlying_share_locked=underlying_share_locked,
        note=note,
        fields=resolved_fields,
        strategy_snapshot=snapshot,
    )


def _manual_open_request_intent_hash(
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts: int,
    currency: str | None,
    strike: float | None,
    expiration_ymd: str | None,
    underlying_share_locked: int | None,
    note: str | None,
    fields: dict[str, Any],
    strategy_snapshot: dict[str, Any] | None,
) -> str:
    payload = {
        "broker": normalize_broker(broker),
        "account": normalize_account(account),
        "symbol": _canonical_trade_symbol(symbol),
        "option_type": str(option_type or "").strip().lower(),
        "side": str(side or "").strip().lower(),
        "contracts": int(contracts),
        "currency": resolve_open_currency(symbol, currency),
        "strike": float(strike) if strike is not None else None,
        "multiplier": float(require_option_multiplier(fields.get("multiplier"))),
        "expiration_ymd": str(expiration_ymd or "").strip() or None,
        "premium_per_share": float(fields.get("premium")),
        "underlying_share_locked": underlying_share_locked,
        "note": note,
        "strategy_snapshot": strategy_snapshot,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def assert_manual_request_event_matches(
    repo: Any,
    *,
    event_id: str,
    request_id: str,
    intent_hash: str,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts: int,
    currency: str | None,
    strike: float | None,
    expiration_ymd: str | None,
    underlying_share_locked: int | None,
    note: str | None,
    fields: dict[str, Any],
) -> None:
    candidate = getattr(repo, "primary_repo", repo)
    getter = getattr(candidate, "get_trade_events_by_ids", None)
    rows = (
        getter((event_id,))
        if callable(getter)
        else [
            item
            for item in candidate.list_trade_events()
            if str(item.get("event_id") or "").strip() == event_id
        ]
    )
    for item in rows:
        raw = item.get("raw_payload")
        payload = raw if isinstance(raw, dict) else {}
        if str(payload.get("manual_request_id") or "").strip() != request_id:
            raise ValueError(f"manual request conflict for request_id={request_id}")
        stored_hash = str(payload.get("manual_request_intent_hash") or "").strip()
        if stored_hash == intent_hash:
            return
        stored_snapshot = payload.get("strategy_snapshot")
        current_snapshot = fields.get("strategy_snapshot")
        if isinstance(stored_snapshot, dict):
            canonical_stored = strip_retired_strategy_metadata(
                {"strategy_snapshot": stored_snapshot}
            ).get("strategy_snapshot") or None
            if canonical_stored == current_snapshot and stored_hash == _manual_open_request_intent_hash(
                broker=broker,
                account=account,
                symbol=symbol,
                option_type=option_type,
                side=side,
                contracts=contracts,
                currency=currency,
                strike=strike,
                expiration_ymd=expiration_ymd,
                underlying_share_locked=underlying_share_locked,
                note=note,
                fields=fields,
                strategy_snapshot=dict(stored_snapshot),
            ):
                return
        raise ValueError(f"manual request conflict for request_id={request_id}")


def _stable_manual_event_id(prefix: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _existing_trade_event_result(repo: Any, *, event_id: str, lot_id: str | None = None) -> LedgerWriteResult | None:
    candidate = getattr(repo, "primary_repo", repo)
    getter = getattr(candidate, "get_trade_events_by_ids", None)
    rows = (
        getter((event_id,))
        if callable(getter)
        else [
            item
            for item in candidate.list_trade_events()
            if str(item.get("event_id") or "").strip() == str(event_id).strip()
        ]
    )
    if not rows:
        return None
    return LedgerWriteResult.from_payload(
        {
            "event_id": str(event_id),
            "record_id": str(lot_id).strip() if lot_id else None,
            "created": False,
            "position_lot_count": int(candidate.count_position_lots()),
            **projection_diagnostics_summary(()),
        }
    )


def _manual_close_event_id(
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts_to_close: int,
    close_price: float | None,
    strike: float | None,
    multiplier: int | None,
    expiration_ymd: str | None,
    currency: str,
    lot_id: str,
    target_source_event_id: str,
    close_reason: str,
) -> str:
    return _stable_manual_event_id(
        "manual-close",
        {
            "broker": normalize_broker(broker),
            "account": normalize_account(account),
            "symbol": _canonical_trade_symbol(symbol),
            "option_type": str(option_type or "").strip().lower(),
            "side": str(side or "").strip().lower(),
            "position_effect": "close",
            "contracts": int(contracts_to_close),
            "price": float(close_price or 0.0),
            "strike": float(strike) if strike is not None else None,
            "multiplier": require_option_multiplier(multiplier),
            "expiration_ymd": str(expiration_ymd or "").strip() or None,
            "currency": normalize_currency(currency),
            "record_id": str(lot_id or "").strip(),
            "target_source_event_id": str(target_source_event_id or "").strip(),
            "close_reason": str(close_reason or "").strip(),
        },
    )


def existing_manual_close_event_result(
    repo: Any,
    *,
    lot_id: str,
    fields: dict[str, Any],
    contracts_to_close: int,
    close_price: float | None,
    close_reason: str,
) -> LedgerWriteResult | None:
    identity = _lot_identity(fields)
    broker = normalize_broker(identity["broker"])
    if not broker:
        raise ValueError(f"position lot missing broker: {lot_id}")
    normalized_close_price = normalize_trade_price(close_price, "close_price")
    current_fields = assert_position_lot_target_matches_current_state(
        repo,
        lot_id=lot_id,
        fields=fields,
        operation="manual_close",
    )
    current_identity = _lot_identity(current_fields)
    multiplier = require_option_multiplier(current_fields.get("multiplier"))
    strike = (
        float(current_identity["strike"])
        if current_identity["strike"] is not None
        else effective_strike(current_fields)
    )
    target_source_event_id = str(
        current_fields.get("open_event_id")
        or current_fields.get("source_event_id")
        or ""
    ).strip()
    event_id = _manual_close_event_id(
        broker=broker,
        account=normalize_account(current_identity["account"]),
        symbol=_canonical_trade_symbol(current_identity["symbol"]),
        option_type=str(current_identity["option_type"] or ""),
        side="buy" if current_identity["position_side"] == "short" else "sell",
        contracts_to_close=int(contracts_to_close),
        close_price=normalized_close_price,
        strike=(float(strike) if strike is not None else None),
        multiplier=require_option_multiplier(multiplier),
        expiration_ymd=(
            current_identity["expiration_ymd"]
            or effective_expiration_ymd(current_fields)
        ),
        currency=normalize_currency(current_fields.get("currency")),
        lot_id=str(lot_id),
        target_source_event_id=target_source_event_id,
        close_reason=str(close_reason or ""),
    )
    result = _existing_trade_event_result(repo, event_id=event_id, lot_id=str(lot_id))
    if result is not None:
        candidate = getattr(repo, "primary_repo", repo)
        if any(valid_void_target_event_id(row) == event_id for row in candidate.list_trade_events()):
            raise ValueError(
                f"manual close request was voided and is not applied: event_id={event_id}"
            )
    return result


def _manual_adjust_event_id(
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    strike: float | None,
    multiplier: int | None,
    expiration_ymd: str | None,
    currency: str,
    lot_id: str,
    target_source_event_id: str,
    patch: PositionLotPatch,
    revision: dict[str, Any],
) -> str:
    stable_patch = {key: value for key, value in patch.to_dict().items() if key != "last_action_at"}
    return _stable_manual_event_id(
        "manual-adjust",
        {
            "broker": normalize_broker(broker),
            "account": normalize_account(account),
            "symbol": _canonical_trade_symbol(symbol),
            "option_type": str(option_type or "").strip().lower(),
            "side": str(side or "").strip().lower(),
            "position_effect": "adjust",
            "strike": float(strike) if strike is not None else None,
            "multiplier": require_option_multiplier(multiplier),
            "expiration_ymd": str(expiration_ymd or "").strip() or None,
            "currency": normalize_currency(currency),
            "record_id": str(lot_id or "").strip(),
            "target_source_event_id": str(target_source_event_id or "").strip(),
            "patch": stable_patch,
            "revision": revision,
        },
    )


def persist_manual_open_event(
    repo: Any,
    *,
    broker: str,
    account: str,
    symbol: str,
    option_type: str,
    side: str,
    contracts: int,
    currency: str | None = None,
    strike: float | None = None,
    multiplier: float | None = None,
    expiration_ymd: str | None = None,
    premium_per_share: float | None = None,
    underlying_share_locked: int | None = None,
    note: str | None = None,
    opened_at_ms: int | None = None,
    strategy_snapshot: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> LedgerWriteResult:
    fields = build_position_lot_fields(
        broker=broker,
        account=account,
        symbol=symbol,
        option_type=option_type,
        side=side,
        contracts=contracts,
        currency=currency,
        strike=strike,
        multiplier=multiplier,
        expiration_ymd=expiration_ymd,
        premium_per_share=premium_per_share,
        underlying_share_locked=underlying_share_locked,
        note=note,
        opened_at_ms=opened_at_ms,
        strategy_snapshot=strategy_snapshot,
    )
    normalized_premium = normalize_trade_price(fields.get("premium"), "premium_per_share")
    resolved_currency = resolve_open_currency(symbol, currency)
    normalized_side = "sell" if str(side).strip().lower() == "short" else "buy"
    canonical_symbol = _canonical_trade_symbol(symbol)
    strike_value = float(strike) if strike is not None else None
    expiration_value = str(expiration_ymd or "").strip() or None
    trade_time_ms = int(opened_at_ms or now_ms())
    request_id_value = str(request_id or "").strip()
    intent_hash = manual_open_request_intent_hash(
        broker=broker,
        account=account,
        symbol=symbol,
        option_type=option_type,
        side=side,
        contracts=contracts,
        currency=currency,
        strike=strike,
        multiplier=multiplier,
        expiration_ymd=expiration_ymd,
        premium_per_share=premium_per_share,
        underlying_share_locked=underlying_share_locked,
        note=note,
        opened_at_ms=opened_at_ms,
        strategy_snapshot=strategy_snapshot,
        fields=fields,
    )
    event_id = _manual_open_event_id(
        broker=str(broker),
        account=str(account),
        symbol=canonical_symbol,
        option_type=str(option_type),
        side=normalized_side,
        contracts=int(contracts),
        price=float(normalized_premium),
        strike=strike_value,
        multiplier=effective_multiplier(fields),
        expiration_ymd=expiration_value,
        currency=resolved_currency,
        trade_time_ms=trade_time_ms,
        request_id=request_id_value or None,
    )
    existing_result = _existing_trade_event_result(
        repo,
        event_id=event_id,
        lot_id=lot_id_for_open_event({"event_id": event_id}),
    )
    if existing_result is not None:
        if request_id_value:
            assert_manual_request_event_matches(
                repo,
                event_id=event_id,
                request_id=request_id_value,
                intent_hash=intent_hash,
                broker=broker,
                account=account,
                symbol=symbol,
                option_type=option_type,
                side=side,
                contracts=contracts,
                currency=currency,
                strike=strike,
                expiration_ymd=expiration_ymd,
                underlying_share_locked=underlying_share_locked,
                note=note,
                fields=fields,
            )
        return existing_result
    strategy_payload = strategy_metadata_fields_from_payload(
        {
            "strategy_snapshot": (
                dict(strategy_snapshot) if isinstance(strategy_snapshot, dict) else None
            )
        }
    )
    _reject_retired_combo_yield_manual_write(
        action="manual open",
        strategy_snapshot=strategy_snapshot,
        strategy_payload=strategy_payload,
    )
    event = TradeEvent(
        event_id=event_id,
        event_type="open",
        event_time_ms=trade_time_ms,
        contract_key=ContractKey.from_values(
            broker=str(broker),
            account=str(account),
            underlying_symbol=canonical_symbol,
            option_type=str(option_type),
            strike=strike_value,
            expiration_ymd=expiration_value,
        ),
        contracts=int(contracts),
        price=float(normalized_premium),
        currency=resolved_currency,
        source="cli_manual_open",
        multiplier=require_option_multiplier(multiplier),
        lot_id=lot_id_for_open_event({"event_id": event_id}),
        raw_payload={
            "source": "om option-positions",
            "source_type": "manual_trade_event",
            "mode": "manual_open",
            # §9.2 step 3: the payload ``side`` is the *trade* side the contract
            # key used to be paired with, so translate the position side here.
            "side": derive_trade_side("open", normalized_side) or normalized_side,
            "multiplier_source": "payload" if multiplier is not None else None,
            "manual_request_id": request_id_value or None,
            "manual_request_intent_hash": intent_hash if request_id_value else None,
            **strategy_payload,
        },
    )
    return persist_trade_event_object(repo, event)


def persist_manual_close_event(
    repo: Any,
    *,
    lot_id: str,
    fields: dict[str, Any],
    contracts_to_close: int,
    close_price: float | None,
    close_reason: str,
    as_of_ms: int | None = None,
) -> LedgerWriteResult:
    with with_sqlite_repo_writer_lock(repo):
        incoming_identity = _lot_identity(fields)
        if not normalize_broker(incoming_identity["broker"]):
            raise ValueError(f"position lot missing broker: {lot_id}")
        normalized_close_price = normalize_trade_price(close_price, "close_price")
        fields = assert_position_lot_target_matches_current_state(
            repo,
            lot_id=lot_id,
            fields=fields,
            operation="manual_close",
        )
        identity = _lot_identity(fields)
        broker = normalize_broker(identity["broker"])
        multiplier = require_option_multiplier(fields.get("multiplier"))
        strike = (
            float(identity["strike"])
            if identity["strike"] is not None
            else effective_strike(fields)
        )
        target_source_event_id = str(
            fields.get("open_event_id") or fields.get("source_event_id") or ""
        ).strip()
        normalized_account = normalize_account(identity["account"])
        canonical_symbol = _canonical_trade_symbol(identity["symbol"])
        expiration_ymd = identity["expiration_ymd"] or effective_expiration_ymd(fields)
        currency = normalize_currency(fields.get("currency"))
        event_id = _manual_close_event_id(
            broker=broker,
            account=normalized_account,
            symbol=canonical_symbol,
            option_type=str(identity["option_type"] or ""),
            side="buy" if identity["position_side"] == "short" else "sell",
            contracts_to_close=int(contracts_to_close),
            close_price=normalized_close_price,
            strike=(float(strike) if strike is not None else None),
            multiplier=require_option_multiplier(multiplier),
            expiration_ymd=expiration_ymd,
            currency=currency,
            lot_id=str(lot_id),
            target_source_event_id=target_source_event_id,
            close_reason=str(close_reason or ""),
        )
        existing_result = existing_manual_close_event_result(
            repo,
            lot_id=lot_id,
            fields=fields,
            contracts_to_close=contracts_to_close,
            close_price=normalized_close_price,
            close_reason=close_reason,
        )
        if existing_result is not None:
            return existing_result
        close_patch_contract = build_close_patch_contract(
            fields,
            contracts_to_close=int(contracts_to_close),
            close_price=normalized_close_price,
            close_reason=close_reason,
            as_of_ms=as_of_ms,
        )
        close_patch = close_patch_contract.to_dict()
        event = TradeEvent(
            event_id=event_id,
            event_type="close",
            event_time_ms=int(as_of_ms or now_ms()),
            contract_key=ContractKey.from_values(
                broker=broker,
                account=normalized_account,
                underlying_symbol=canonical_symbol,
                option_type=str(identity["option_type"] or ""),
                strike=(float(strike) if strike is not None else None),
                expiration_ymd=expiration_ymd,
            ),
            contracts=int(contracts_to_close),
            price=float(normalized_close_price),
            currency=currency,
            source="cli_manual_close",
            multiplier=require_option_multiplier(multiplier),
            target_lot_id=str(lot_id),
            raw_payload={
                "source": "om option-positions",
                "source_type": "manual_trade_event",
                "mode": "manual_close",
                "record_id": str(lot_id),
                "target_lot_id": str(lot_id),
                "side": "buy" if identity["position_side"] == "short" else "sell",
                "close_target_source_event_id": target_source_event_id,
                "close_target_account": normalized_account,
                "close_target_broker": broker,
                "close_reason": str(close_reason or ""),
                "idempotency_key": event_id,
                "projected_patch": close_patch,
            },
        )
        return persist_trade_event_object(repo, event)


_reject_retired_combo_yield_manual_write = reject_retired_combo_yield_manual_write


def _build_manual_adjust_event(
    repo: Any,
    *,
    lot_id: str,
    fields: dict[str, Any],
    current_fields: dict[str, Any] | None = None,
    event_rows: Sequence[dict[str, Any]],
    contracts: int | None = None,
    strike: float | None = None,
    expiration_ymd: str | None = None,
    premium_per_share: float | None = None,
    multiplier: Any = _UNSET,
    opened_at_ms: int | None = None,
    strategy: str | None = None,
    leg_role: str | None = None,
    strategy_group_id: str | None = None,
    strategy_snapshot: dict[str, Any] | None = None,
    as_of_ms: int | None = None,
    lot_strategy_states: dict[str, dict[str, Any]] | None = None,
    event_strategy_states: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[TradeEvent, PositionLotPatch]:
    effective_fields = current_fields or fields or {}
    touches_strategy = any(
        value is not None
        for value in (strategy, leg_role, strategy_group_id, strategy_snapshot)
    )
    before_strategy_state: dict[str, Any] | None = None
    if touches_strategy:
        before_strategy_state = authoritative_lot_strategy_state(
            lot_id=str(lot_id),
            event_rows=event_rows,
            current_fields=effective_fields if isinstance(effective_fields, dict) else None,
            lot_strategy_states=lot_strategy_states,
            event_strategy_states=event_strategy_states,
        )
        _reject_retired_combo_yield_manual_write(
            action="manual adjust",
            strategy=strategy,
            leg_role=leg_role,
            strategy_group_id=strategy_group_id,
            strategy_snapshot=strategy_snapshot,
            existing_strategy_group_id=(
                before_strategy_state.get("strategy_group_id")
                or (
                    effective_fields.get("strategy_group_id")
                    if isinstance(effective_fields, dict)
                    else None
                )
            ),
        )
    fields = assert_position_lot_target_matches_current_state(
        repo,
        lot_id=lot_id,
        fields=fields,
        operation="manual_adjust",
        current_fields=current_fields,
    )
    identity = _lot_identity(fields)
    target_source_event_id = str(
        fields.get("open_event_id") or fields.get("source_event_id") or ""
    ).strip()
    event_time_ms = max(
        int(as_of_ms or now_ms()),
        max((int(row.get("event_time_ms") or 0) for row in event_rows), default=0) + 1,
    )
    patch_contract = build_open_adjustment_patch_contract(
        fields,
        contracts=contracts,
        strike=strike,
        expiration_ymd=expiration_ymd,
        premium_per_share=premium_per_share,
        multiplier=multiplier,
        opened_at_ms=opened_at_ms,
        strategy=strategy,
        leg_role=leg_role,
        strategy_group_id=strategy_group_id,
        strategy_snapshot=strategy_snapshot,
        as_of_ms=event_time_ms,
    )
    patch = patch_contract.to_dict()
    if touches_strategy:
        after_strategy_state = reject_newly_formed_retired_combo_attribution(
            action="manual adjust",
            before_state=before_strategy_state,
            patch=patch,
        )
        if lot_strategy_states is not None:
            lot_strategy_states[str(lot_id)] = after_strategy_state
    voided_event_ids = {valid_void_target_event_id(row) for row in event_rows}
    previous_adjustment = next((
        row for row in reversed(event_rows)
        if row.get("event_type") == "adjust" and row.get("target_lot_id") == str(lot_id)
        and row.get("event_id") not in voided_event_ids
    ), None)
    if previous_adjustment is not None:
        previous_event, diagnostics = stored_trade_event_to_ledger_event(previous_adjustment)
        if previous_event is not None and not diagnostics:
            previous_patch = decode_position_lot_patch(previous_event.raw_payload.get("patch"))
            if (
                {key: value for key, value in previous_patch.to_dict().items() if key != "last_action_at"}
                == {key: value for key, value in patch.items() if key != "last_action_at"}
            ):
                return previous_event, previous_patch
    lot_event_ids = {target_source_event_id} | {
        str(row["event_id"]) for row in event_rows if row.get("target_lot_id") == str(lot_id)
    }
    # Voids can restore an earlier last_event_id; retain that committed revision too.
    revision = {
        "last_event_id": str(fields.get("last_event_id") or target_source_event_id),
        "void_event_ids": sorted(
            str(row["event_id"]) for row in event_rows
            if valid_void_target_event_id(row) in lot_event_ids
        ),
    }
    current_multiplier = require_option_multiplier(fields.get("multiplier"))
    event_id = _manual_adjust_event_id(
        broker=normalize_broker(identity["broker"]),
        account=normalize_account(identity["account"]),
        symbol=_canonical_trade_symbol(identity["symbol"]),
        option_type=str(identity["option_type"] or ""),
        side=identity["position_side"],
        strike=(
            float(identity["strike"])
            if identity["strike"] is not None
            else None
        ),
        multiplier=current_multiplier,
        expiration_ymd=identity["expiration_ymd"],
        currency=normalize_currency(fields.get("currency")),
        lot_id=str(lot_id),
        target_source_event_id=target_source_event_id,
        patch=patch_contract,
        revision=revision,
    )
    event = TradeEvent(
        event_id=event_id,
        event_type="adjust",
        event_time_ms=event_time_ms,
        contract_key=ContractKey.from_values(
            broker=normalize_broker(identity["broker"]),
            account=normalize_account(identity["account"]),
            underlying_symbol=_canonical_trade_symbol(identity["symbol"]),
            option_type=str(identity["option_type"] or ""),
            strike=(
                float(identity["strike"])
                if identity["strike"] is not None
                else None
            ),
            expiration_ymd=(
                identity["expiration_ymd"] or effective_expiration_ymd(fields)
            ),
        ),
        contracts=0,
        price=0.0,
        currency=normalize_currency(fields.get("currency")),
        source="cli_manual_adjust",
        multiplier=current_multiplier,
        target_lot_id=str(lot_id),
        raw_payload={
            "source": "om option-positions",
            "source_type": "manual_trade_event",
            "mode": "manual_adjust",
            "record_id": str(lot_id),
            "target_lot_id": str(lot_id),
            "adjust_target_source_event_id": target_source_event_id or None,
            "idempotency_key": event_id,
            "patch": patch,
        },
    )
    return event, patch_contract


def persist_manual_adjust_event(
    repo: Any,
    *,
    lot_id: str,
    fields: dict[str, Any],
    contracts: int | None = None,
    strike: float | None = None,
    expiration_ymd: str | None = None,
    premium_per_share: float | None = None,
    multiplier: Any = _UNSET,
    opened_at_ms: int | None = None,
    strategy: str | None = None,
    leg_role: str | None = None,
    strategy_group_id: str | None = None,
    strategy_snapshot: dict[str, Any] | None = None,
    as_of_ms: int | None = None,
) -> LedgerWriteResult:
    def _run(sqlite_repo: Any, conn: Any | None) -> LedgerWriteResult:
        if conn is None:
            raise TypeError("manual adjustment requires SQLite transaction authority")
        rows = sqlite_repo.get_position_lots_by_ids((str(lot_id),), conn=conn)
        if not rows:
            raise ValueError(f"manual adjustment target lot not found: {lot_id}")
        event_snapshot = PositionProjectionEventSnapshot.capture(sqlite_repo, conn=conn)
        event, patch_contract = _build_manual_adjust_event(
            sqlite_repo,
            lot_id=lot_id,
            fields=fields,
            current_fields=dict(rows[0]["fields"]),
            event_rows=event_snapshot.events,
            contracts=contracts,
            strike=strike,
            expiration_ymd=expiration_ymd,
            premium_per_share=premium_per_share,
            multiplier=multiplier,
            opened_at_ms=opened_at_ms,
            strategy=strategy,
            leg_role=leg_role,
            strategy_group_id=strategy_group_id,
            strategy_snapshot=strategy_snapshot,
            as_of_ms=as_of_ms,
        )
        return _persist_manual_adjust_events_in_transaction(
            sqlite_repo, conn, [(str(lot_id), event, patch_contract)],
            event_snapshot=event_snapshot,
        )[0]

    return with_sqlite_repo_transaction(repo, _run, require_projection_publication=True)


def persist_manual_adjust_events(
    repo: Any,
    adjustments: Sequence[dict[str, Any]],
) -> list[LedgerWriteResult]:
    """Persist multiple lot adjustments and refresh projection in one transaction."""

    validated: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    seen_lot_ids: set[str] = set()
    for raw in adjustments:
        item = dict(raw or {})
        lot_id = str(item.pop("record_id", "") or "").strip()
        fields = item.pop("fields", None)
        if not lot_id:
            raise ValueError("manual adjustment batch requires record_id")
        if lot_id in seen_lot_ids:
            raise ValueError(f"manual adjustment batch contains duplicate record_id: {lot_id}")
        if not isinstance(fields, dict):
            raise ValueError(f"manual adjustment batch requires fields for record_id={lot_id}")
        validated.append((lot_id, dict(fields), item))
        seen_lot_ids.add(lot_id)

    if not validated:
        raise ValueError("manual adjustment batch requires at least one adjustment")

    def _run(sqlite_repo: Any, conn: Any | None) -> list[LedgerWriteResult]:
        if conn is None:
            raise TypeError("manual adjustment batch requires SQLite transaction authority")
        current_rows = sqlite_repo.get_position_lots_by_ids(
            tuple(seen_lot_ids),
            conn=conn,
        )
        current_by_lot_id = {
            str(row.get("record_id") or "").strip(): dict(row.get("fields") or {})
            for row in current_rows
            if str(row.get("record_id") or "").strip()
        }
        for lot_id, fields, _item in validated:
            current_fields = current_by_lot_id.get(lot_id)
            if current_fields is None:
                raise ValueError(f"manual adjustment batch target lot not found: {lot_id}")
            if current_fields != fields:
                raise ValueError(
                    "manual adjustment batch target fields changed since preflight: "
                    f"{lot_id}"
                )
        event_snapshot = PositionProjectionEventSnapshot.capture(sqlite_repo, conn=conn)
        desired_group_ids = {
            str(item.get("strategy_group_id") or "").strip()
            for _lot_id, _fields, item in validated
            if str(item.get("strategy_group_id") or "").strip()
        }
        if desired_group_ids:
            collision = conn.execute(
                """SELECT lot_id FROM position_lots
                WHERE json_extract(fields_json, '$.strategy_group_id') IN (SELECT value FROM json_each(?))
                  AND lot_id NOT IN (SELECT value FROM json_each(?)) ORDER BY lot_id LIMIT 1""",
                (json.dumps(sorted(desired_group_ids)), json.dumps(sorted(seen_lot_ids))),
            ).fetchone()
            if collision is not None:
                collision = {"record_id": collision["lot_id"]}
            if collision is None:
                # The family's home is the event layer (§2 RECONSTRUCTIBLE), so a
                # converged row no longer carries the flat key the SQL above reads:
                # the binding itself has to answer, or a group id can be handed to a
                # second lot unnoticed. Both checks stay -- a pre-shape row is still
                # only visible to the SQL.
                bindings = resolve_lot_group_bindings(
                    event_snapshot.events
                )
                for record_id in sorted(bindings):
                    if record_id in seen_lot_ids:
                        continue
                    bound = str(
                        bindings[record_id].get("strategy_group_id") or ""
                    ).strip()
                    if bound in desired_group_ids:
                        collision = {"record_id": record_id}
                        break
            if collision is not None:
                raise ValueError(
                    "strategy_group_id is already assigned to another "
                    f"position lot: record_id={collision['record_id']}"
                )

        event_rows = event_snapshot.events
        touches_strategy = any(
            any(
                item.get(key) is not None
                for key in ("strategy", "leg_role", "strategy_group_id", "strategy_snapshot")
            )
            for _lot_id, _fields, item in validated
        )
        event_strategy_states = (
            lot_strategy_metadata_from_trade_events(event_rows)
            if touches_strategy and event_rows
            else None
        )
        lot_strategy_states: dict[str, dict[str, Any]] = {}
        prepared: list[tuple[str, TradeEvent, PositionLotPatch]] = []
        for lot_id, fields, item in validated:
            current_fields = current_by_lot_id[lot_id]
            event, patch_contract = _build_manual_adjust_event(
                sqlite_repo,
                lot_id=lot_id,
                fields=fields,
                current_fields=current_fields,
                event_rows=event_rows,
                lot_strategy_states=lot_strategy_states,
                event_strategy_states=event_strategy_states,
                **item,
            )
            prepared.append((lot_id, event, patch_contract))

        return _persist_manual_adjust_events_in_transaction(
            sqlite_repo, conn, prepared, event_snapshot=event_snapshot,
        )

    return with_sqlite_repo_transaction(
        repo,
        _run,
        require_projection_publication=True,
    )


def _persist_manual_adjust_events_in_transaction(
    sqlite_repo: Any,
    conn: Any,
    prepared: Sequence[tuple[str, TradeEvent, PositionLotPatch]],
    *,
    event_snapshot: PositionProjectionEventSnapshot,
) -> list[LedgerWriteResult]:
    decision_fence = capture_trade_event_decision_projection_fence(
        sqlite_repo,
        conn=conn,
    )
    runtime = run_position_projection_in_transaction(
        sqlite_repo,
        [event for _lot_id, event, _patch_contract in prepared],
        conn=conn,
        mode="fast_if_safe",
        event_snapshot=event_snapshot,
    )
    decision_projection = _finish_trade_event_decision_projection(
        sqlite_repo,
        conn=conn,
        fence=decision_fence,
        events=[event for _lot_id, event, _patch_contract in prepared],
        created_flags=runtime.created_flags,
    )
    diagnostics = projection_diagnostics_summary(runtime.diagnostics)
    out: list[LedgerWriteResult] = []
    for (lot_id, event, patch_contract), created in zip(
        prepared,
        runtime.created_flags,
        strict=True,
    ):
        payload = {
            "event_id": event.event_id,
            "record_id": lot_id,
            "created": created,
            "position_lot_count": int(runtime.position_lot_count),
            **diagnostics,
            "patch": patch_contract.to_dict(),
            "decision_projection": decision_projection,
        }
        out.append(LedgerWriteResult.from_payload(payload))
    return out
