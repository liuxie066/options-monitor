"""Single-source declarative parameter factory for controlled ledger write flags."""
from __future__ import annotations

from collections.abc import Mapping

from src.interfaces.cli.command_spec import ParamSpec

_LEDGER_WRITE_FLAG_DEFS: dict[str, tuple[tuple[str, ...], str]] = {
    "apply": (("--apply",), "allow local state writes"),
    "confirm": (("--confirm",), "confirm high-risk trade-event writes"),
    "yes": (("--yes",), "non-interactive confirmation; emits an audit_id"),
    "dry_run": (("--dry-run",), "preview without writing; this is the default"),
}


def ledger_write_flag_params(
    *,
    high_risk: bool,
    hidden: bool = False,
    hidden_flags: frozenset[str] = frozenset(),
    include_flags: tuple[str, ...] | None = None,
    helps: Mapping[str, str] | None = None,
) -> tuple[ParamSpec, ...]:
    """Return canonical ledger write-control ParamSpecs in baseline registration order."""
    ordered = (
        include_flags
        if include_flags is not None
        else (("apply", "confirm", "yes", "dry_run") if high_risk else ("apply", "dry_run"))
    )
    help_overrides = helps or {}
    params: list[ParamSpec] = []
    for name in ordered:
        flags, default_help = _LEDGER_WRITE_FLAG_DEFS[name]
        params.append(
            ParamSpec(
                name,
                flags,
                "boolean",
                action="store_true",
                default=False,
                hidden=(hidden or name in hidden_flags),
                help=help_overrides.get(name, default_help),
            )
        )
    return tuple(params)


__all__ = ["ledger_write_flag_params"]
