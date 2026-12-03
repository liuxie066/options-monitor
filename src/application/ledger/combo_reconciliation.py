from __future__ import annotations

from typing import Any


def list_combo_pair_inferences(
    *,
    repo: Any,
    account: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Read-only audit adapter for historical combo_pair_inferences rows."""
    candidate = getattr(repo, "primary_repo", repo)
    method = getattr(candidate, "list_combo_pair_inferences", None)
    if not callable(method):
        raise TypeError("option_positions repo does not support combo inferences")
    return method(account=account, status=status)


__all__ = ["list_combo_pair_inferences"]
