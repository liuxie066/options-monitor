"""Lightweight shared version format contract."""
from __future__ import annotations

import re

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")

__all__ = ["VERSION_RE"]
