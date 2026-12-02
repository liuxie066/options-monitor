"""Stock events for domain projection, publication and resumable replay tests."""
from decimal import Decimal

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.trade_contract_identity import derive_trade_side


def stock_event(
    event_id: str,
    event_type: str,
    event_time_ms: int,
    *,
    key: ContractKey,
    contracts: int | Decimal,
    price: float | Decimal = 1.0,
    lot_id: str | None = None,
    target_lot_id: str | None = None,
) -> TradeEvent:
    return TradeEvent(
        event_id=event_id,
        event_type=event_type,
        event_time_ms=event_time_ms,
        contract_key=key,
        contracts=contracts,
        price=price,
        currency="USD",
        source="test",
        lot_id=lot_id,
        target_lot_id=target_lot_id,
        asset_type="stock",
        raw_payload={"side": derive_trade_side(event_type, "long") or "",
                     "fee_provenance": {"basis": "actual", "amount": "0", "source": "test"}},
    )
