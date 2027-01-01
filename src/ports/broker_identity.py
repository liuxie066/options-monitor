"""Offline broker account identity and credential-binding DTOs."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


BindingStatus = Literal["ok", "missing", "conflict", "unverified"]
CredentialVerificationStatus = Literal["verified", "mismatch", "invalid", "unavailable"]


@dataclass(frozen=True)
class BrokerAccountIdentity:
    logical_account: str
    broker_id: str
    physical_account_ids: tuple[str, ...]
    environment: str | None
    market: str
    binding_status: BindingStatus
    credential_binding_sha256: str | None = None
    broker_echoed: bool | None = None
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.binding_status == "ok"


@dataclass(frozen=True)
class CredentialBindingVerification:
    broker_id: str
    logical_account: str
    physical_account_id: str | None
    status: CredentialVerificationStatus
    expected_sha256: str | None
    actual_sha256: str | None
    broker_echoed: bool = False
    error_code: str | None = None

    @property
    def verified(self) -> bool:
        return self.status == "verified"


__all__ = [
    "BindingStatus",
    "BrokerAccountIdentity",
    "CredentialBindingVerification",
    "CredentialVerificationStatus",
]
