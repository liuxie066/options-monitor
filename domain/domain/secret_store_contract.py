"""Lightweight shared secret-store contract constants (zero backend imports)."""
from __future__ import annotations

from pathlib import Path

DEFAULT_ENCRYPTED_STORE = Path("/etc/credstore.encrypted")
SUPPORTED_SECRET_BACKENDS: tuple[str, ...] = ("auto", "env", "keychain", "systemd")

__all__ = [
    "DEFAULT_ENCRYPTED_STORE",
    "SUPPORTED_SECRET_BACKENDS",
]
