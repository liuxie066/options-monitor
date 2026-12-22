"""Account-identity validation for option position contexts without ledger/DB imports."""
from __future__ import annotations

from typing import Any, Mapping

from domain.domain.ledger.position_fields import normalize_account, normalize_broker


def validate_option_positions_context_account(
    context: Mapping[str, Any],
    *,
    account: str | None,
    broker: str | None = None,
) -> None:
    """Validate raw account identity before adapters can supply defaults."""

    expected_account = normalize_account(account) if account else None
    if not expected_account:
        return
    filters = context.get("filters")
    if not isinstance(filters, Mapping):
        raise ValueError("option context filters are missing")
    actual_account = normalize_account(filters.get("account"))
    if actual_account != expected_account:
        raise ValueError(
            "option context filters.account mismatch: "
            f"expected={expected_account} actual={actual_account or 'missing'}"
        )
    expected_broker = normalize_broker(broker) if broker else None
    if expected_broker:
        actual_broker = normalize_broker(filters.get("broker"))
        if actual_broker != expected_broker:
            raise ValueError(
                "option context filters.broker mismatch: "
                f"expected={expected_broker} actual={actual_broker or 'missing'}"
            )
    rows = context.get("open_positions_min")
    if not isinstance(rows, list):
        raise ValueError("option context open_positions_min is invalid")
    for index, item in enumerate(rows):
        if not isinstance(item, Mapping):
            raise ValueError(
                f"option context open_positions_min[{index}] is invalid"
            )
        fields = item.get("fields")
        raw_payload = item.get("raw_payload")
        raw_fields = (
            raw_payload.get("fields")
            if isinstance(raw_payload, Mapping)
            else None
        )
        row_account = normalize_account(
            item.get("account")
            or (
                fields.get("account")
                if isinstance(fields, Mapping)
                else None
            )
            or (
                raw_payload.get("account")
                if isinstance(raw_payload, Mapping)
                else None
            )
            or (
                raw_fields.get("account")
                if isinstance(raw_fields, Mapping)
                else None
            )
        )
        if row_account != expected_account:
            raise ValueError(
                "option context open_positions_min account mismatch: "
                f"expected={expected_account} actual={row_account or 'missing'}"
            )
