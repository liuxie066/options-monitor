"""Declarative CLI spec for hidden `om trade-events` subcommands."""
from __future__ import annotations

import argparse

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    ParamSpec,
)


def _write_flags(*, high_risk: bool) -> tuple[ParamSpec, ...]:
    from src.interfaces.cli.specs._write_flags import ledger_write_flag_params

    return ledger_write_flag_params(high_risk=high_risk)


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="trade-events",
        kind="resource_group",
        description="Review, repair, replay, and void trade events",
        subparser_dest="cmd",
        public=False,
        root_parameters=(
            ParamSpec("data_config", ("--data-config",), default=None, help="portfolio data config path; auto-resolves when omitted"),
            ParamSpec("runtime_root", ("--runtime-root",), default=None, help="runtime root for active ledger store, e.g. /var/lib/options-monitor"),
        ),
        actions=(
            ActionSpec(
                name="list",
                command="om trade-events list",
                description="list trade events with review status",
                help="list trade events with review status",
                public=False,
                parameters=(
                    ParamSpec("status", ("--status",), default="all", enum=("all", "active", "needs_review", "voided", "void_event")),
                    ParamSpec("broker", ("--broker",), default=None),
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("limit", ("--limit",), "integer", default=50),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                ),
            ),
            ActionSpec(
                name="show",
                command="om trade-events show",
                description="show one trade event and projection diagnostics",
                help="show one trade event and projection diagnostics",
                public=False,
                parameters=(
                    ParamSpec("event_id", ("event_id",), required=True),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                ),
            ),
            ActionSpec(
                name="replay",
                command="om trade-events replay",
                description="replay trade_events into position_lots projection",
                help="replay trade_events into position_lots projection",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, help="runtime root for active ledger store"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                    *_write_flags(high_risk=False),
                ),
            ),
            ActionSpec(
                name="void",
                command="om trade-events void",
                description="append a void event for an existing trade event",
                help="append a void event for an existing trade event",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, help="runtime root for active ledger store"),
                    ParamSpec("event_id", ("event_id",), required=True),
                    ParamSpec("reason", ("--reason",), default="manual_void"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                    *_write_flags(high_risk=True),
                ),
            ),
            ActionSpec(
                name="repair",
                command="om trade-events repair",
                description="repair an event; verified Futu identity/time metadata is corrected in place",
                help="repair an event; verified Futu identity/time metadata is corrected in place",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default=None, help="runtime root for active ledger store"),
                    ParamSpec("event_id", ("event_id",), required=True),
                    ParamSpec("reason", ("--reason",), default="manual_repair"),
                    ParamSpec(
                        "expected_input_hash",
                        ("--expected-input-hash",),
                        default=None,
                        help="apply hash for replacement/environment repair; identity/time apply rejects any supplied value",
                    ),
                    ParamSpec("broker", ("--broker",), default=None),
                    ParamSpec("account", ("--account",), default=None),
                    ParamSpec("symbol", ("--symbol",), default=None),
                    ParamSpec("option_type", ("--option-type",), default=None, enum=("put", "call")),
                    ParamSpec("side", ("--side",), default=None, enum=("buy", "sell")),
                    ParamSpec("effect", ("--effect",), default=None, enum=("open", "close")),
                    ParamSpec("contracts", ("--contracts",), "integer", default=None),
                    ParamSpec("price", ("--price",), "number", default=None),
                    ParamSpec("strike", ("--strike",), "number", default=None),
                    ParamSpec("multiplier", ("--multiplier",), "integer", default=None),
                    ParamSpec("exp", ("--exp",), default=None, help="YYYY-MM-DD"),
                    ParamSpec("currency", ("--currency",), default=None, enum=("USD", "HKD", "CNY")),
                    ParamSpec("trade_time_ms", ("--trade-time-ms",), "integer", default=None),
                    ParamSpec("futu_account_id", ("--futu-account-id",), default=None),
                    ParamSpec("order_id", ("--order-id",), default=None),
                    ParamSpec("trd_env", ("--trd-env",), default=None, enum=("REAL",), help="verify exact OpenD history and enrich missing environment"),
                    ParamSpec("config_key", ("--config-key",), default=None, enum=("us", "hk")),
                    ParamSpec("config_path", ("--config",), dest="config_path", default=None),
                    ParamSpec("record_id", ("--record-id",), default=None, help="explicit close target record_id for repaired close events"),
                    ParamSpec("close_target_source_event_id", ("--close-target-source-event-id",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                    *_write_flags(high_risk=True),
                ),
            ),
            ActionSpec(
                name="repair-futu-times",
                command="om trade-events repair-futu-times",
                description="preview or apply a source-bound historical Futu time repair batch",
                help="preview or apply a source-bound historical Futu time repair batch",
                public=False,
                parameters=(
                    ParamSpec("request", ("--request",), required=True),
                    ParamSpec("expected_input_hash", ("--expected-input-hash",)),
                    ParamSpec("backup_dir", ("--backup-dir",)),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                    *_write_flags(high_risk=True),
                ),
            ),
            ActionSpec(
                name="fees-sync",
                command="om trade-events fees-sync",
                description="preview or apply OpenD actual order-fee enrichment",
                help="preview or apply OpenD actual order-fee enrichment",
                public=False,
                parameters=(
                    ParamSpec("config_key", ("--config-key",), required=True, enum=("us", "hk")),
                    ParamSpec("config_path", ("--config",), dest="config_path", default=None),
                    ParamSpec("account", ("--account",), required=True),
                    ParamSpec("start_date", ("--start-date",), required=True, help="YYYY-MM-DD"),
                    ParamSpec("end_date", ("--end-date",), required=True, help="YYYY-MM-DD"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json"),
                    *_write_flags(high_risk=True),
                    ParamSpec("confirm_write", ("--confirm-write",), "boolean", dest="confirm", action="store_true", help=argparse.SUPPRESS, hidden=True),
                ),
            ),
            ActionSpec(
                name="fees-allocate",
                command="om trade-events fees-allocate",
                description="preview or apply operator-confirmed equal allocation of an actual two-leg order fee",
                help="preview or apply operator-confirmed equal allocation of an actual two-leg order fee",
                public=False,
                parameters=(
                    ParamSpec("request", ("--request",), required=True),
                    ParamSpec("expected_input_hash", ("--expected-input-hash",)),
                    ParamSpec("backup_dir", ("--backup-dir",)),
                    ParamSpec("format", ("--format",), enum=("json",), default="json"),
                    *_write_flags(high_risk=True),
                ),
            ),
        ),
    )


__all__ = ["get_spec"]
