"""Lightweight declarative specification for `om run`."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_trade_intake_action() -> ActionSpec:
    return ActionSpec(
        name="trade-intake",
        command="om run trade-intake",
        description="Run OpenD trade intake listener.",
        help="run OpenD trade intake listener",
        public=False,
        parameters=(
            ParamSpec("action", ("action",), nargs="?", default="listen", enum=("listen",)),
            ParamSpec("actor", ("--actor",), default=None),
            ParamSpec("writers_stopped", ("--writers-stopped",), "boolean", action="store_true"),
            ParamSpec("config", ("--config",), required=True),
            ParamSpec("data_config", ("--data-config",), default=None),
            ParamSpec("runtime_root", ("--runtime-root",), default=None),
            ParamSpec("mode", ("--mode",), enum=("dry-run", "apply"), default=None),
            ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
            ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
            ParamSpec("state_path", ("--state-path",), default=None),
            ParamSpec("audit_path", ("--audit-path",), default=None),
            ParamSpec("status_path", ("--status-path",), default=None),
            ParamSpec("host", ("--host",), default=None),
            ParamSpec("port", ("--port",), "integer", default=None),
            ParamSpec("once", ("--once",), "boolean", action="store_true"),
            ParamSpec("deal_json", ("--deal-json",), default=None),
            ParamSpec("execution_file", ("--execution-file",), default=None),
            ParamSpec("inbox_id", ("--inbox-id",), default=None),
            ParamSpec("recover_skipped", ("--recover-skipped",), "boolean", action="store_true"),
            ParamSpec("expected_recovery_hash", ("--expected-recovery-hash",), default=None),
            ParamSpec("retry_failed", ("--retry-failed",), "boolean", action="store_true"),
            ParamSpec("reconcile_state", ("--reconcile-state",), "boolean", action="store_true"),
            ParamSpec("compensate_receipts", ("--compensate-receipts",), "boolean", action="store_true"),
            ParamSpec("compensation_reason", ("--compensation-reason",), default="legacy_false_outbox_marker"),
            ParamSpec("expected_payload_hash", ("--expected-payload-hash",), default=None),
            ParamSpec("account", ("--account",), default=None),
            ParamSpec("deal_id", ("--deal-id",), action="append", default=None),
            ParamSpec("apply", ("--apply",), "boolean", action="store_true"),
            ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true"),
        ),
    )


def get_trade_inbox_compact_action() -> ActionSpec:
    return ActionSpec(
        name="trade-inbox-compact",
        command="om run trade-inbox-compact",
        description="Preview or safely compact redundant backfill rows in trade_inbox_evidence.",
        help="preview or compact redundant backfill evidence rows in trade_intake_inbox",
        public=False,
        parameters=(
            ParamSpec("config", ("--config",), default=None),
            ParamSpec("data_config", ("--data-config",), default=None),
            ParamSpec("runtime_root", ("--runtime-root",), default=None),
            ParamSpec("backup_path", ("--backup-path",), default=None),
            ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true"),
            ParamSpec("apply", ("--apply",), "boolean", action="store_true"),
            ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
        ),
    )


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="run",
        kind="resource_group",
        description="Execute tick and cron-safe tick workflows with invocation-bound stage evidence.",
        help="run long-lived workflows",
        subparser_dest="run_command",
        actions=(
            ActionSpec(
                name="tick",
                command="om run tick",
                description="Run multi-account tick orchestration; --json emits invocation-bound three-stage execution_stages.",
                help="multi-account scan orchestration; direct/manual runs do not auto-send ordinary Tick notifications",
                public=True,
                parameters=(
                    ParamSpec("config", ("--config",), required=True),
                    ParamSpec("accounts", ("--accounts",), "array[string]", nargs="+", default=None),
                    ParamSpec("symbols", ("--symbols",), "array[string]", nargs="+", default=None),
                    ParamSpec("default_account", ("--default-account",), default=None, hidden=True),
                    ParamSpec("market_config", ("--market-config",), enum=("auto", "hk", "us", "all"), default="auto"),
                    ParamSpec("no_send", ("--no-send",), "boolean", action="store_true", default=False),
                    ParamSpec("experience", ("--experience",), "boolean", action="store_true", default=False, help="run a non-executable simulated-account experience scan; requires --no-send"),
                    ParamSpec("smoke", ("--smoke",), "boolean", action="store_true", default=False),
                    ParamSpec("force", ("--force",), "boolean", action="store_true", default=False, help="force scanning outside normal run points; does not auto-send ordinary Tick notifications"),
                    ParamSpec("debug", ("--debug",), "boolean", action="store_true", hidden=True),
                    ParamSpec("opend_phone_verify_continue", ("--opend-phone-verify-continue",), "boolean", action="store_true", hidden=True),
                    ParamSpec("allow_stale_config", ("--allow-stale-config",), "boolean", action="store_true", default=False),
                ),
                output_format=OutputFormatSpec(
                    supported=("text", "json"),
                    default="text",
                    response_fields=("schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"),
                    exit_codes={"0": "completed", "1": "execution_or_delivery_failed", "2": "input_config_or_verification_error"},
                ),
                side_effects=SideEffectsSpec(
                    mode="external_side_effect",
                    mutating=True,
                    network_dependencies=("opend_local_gateway", "notification_channel (scheduled runs only when not --no-send)"),
                    default_write_behavior="writes_unless_dry_run",
                    affects=("output_runs/<run_id>", "Daily Decision Briefs", "notification delivery (scheduled only)"),
                    linkages=("Direct/manual runs do not auto-send ordinary Tick notifications; does not acquire cron job lock.",),
                    readback_commands=("om daily-brief latest --json", "om notify perception --run-id <run_id> --json"),
                    write_contract_fields=(),
                ),
                examples=("om run tick --config config.us.json --no-send --json",),
            ),
            ActionSpec(
                name="tick-cron",
                command="om run tick-cron",
                description="Cron-safe tick wrapper with job lock, timeout, and invocation-bound three-stage execution_stages.",
                help="cron-safe tick wrapper with lock, timeout, and trigger diagnostics",
                public=True,
                parameters=(
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("accounts", ("--accounts",), "array[string]", nargs="+", default=None),
                    ParamSpec("symbols", ("--symbols",), "array[string]", nargs="+", default=None),
                    ParamSpec("timeout_seconds", ("--timeout",), "integer", dest="timeout_seconds", default=600),
                    ParamSpec("config", ("--config",), default=None),
                    ParamSpec("lock_path", ("--lock-path",), default=None),
                    ParamSpec("trigger_job_id", ("--trigger-job-id",), default=None, hidden=True),
                    ParamSpec("trigger_job_name", ("--trigger-job-name",), default=None, hidden=True),
                    ParamSpec("trigger_schedule", ("--trigger-schedule",), default=None, hidden=True),
                    ParamSpec("dry_run_command", ("--dry-run-command",), "boolean", action="store_true", default=False),
                    ParamSpec("no_send", ("--no-send",), "boolean", action="store_true", default=False),
                    ParamSpec("force", ("--force",), "boolean", action="store_true", default=False),
                    ParamSpec("debug", ("--debug",), "boolean", action="store_true", hidden=True),
                    ParamSpec("allow_stale_config", ("--allow-stale-config",), "boolean", action="store_true", default=False),
                ),
                output_format=OutputFormatSpec(
                    supported=("text", "json"),
                    default="text",
                    response_fields=("schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"),
                    exit_codes={
                        "0": "completed_or_skipped_locked",
                        "1": "preflight_start_or_child_failed",
                        "2": "input_or_config_error",
                        "124": "child_timeout",
                        "other_nonzero": "child_exit_code_passthrough",
                    },
                ),
                side_effects=SideEffectsSpec(
                    mode="external_side_effect",
                    mutating=True,
                    network_dependencies=("opend_local_gateway", "notification_channel (when not --no-send)"),
                    default_write_behavior="writes_unless_dry_run",
                    affects=("lock_path", "output_runs/<wrapper_run_id>", "output_runs/<inner_run_id>", "Daily Decision Briefs"),
                    linkages=("Acquires exclusive non-blocking file lock; child inherits parent runtime root and --no-local-env-file.",),
                    preview_supported=True,
                    preview_flags=("--dry-run-command",),
                    optimistic_lock="job_lock",
                    readback_commands=("om daily-brief latest --json", "om notify perception --run-id <inner_run_id> --json"),
                    write_contract_fields=(),
                ),
                examples=("om run tick-cron --market us --dry-run-command --json",),
            ),
            # Hidden service/worker actions: parser only, omitted from public --schema.
            ActionSpec(
                name="service-failure-alert",
                command="om run service-failure-alert",
                description="Report a failed managed service.",
                help="report a failed managed service",
                public=False,
                parameters=(
                    ParamSpec("unit", ("--unit",), required=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("config", ("--config",), required=True),
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                ),
            ),
            ActionSpec(
                name="trade-intake-heartbeat-check",
                command="om run trade-intake-heartbeat-check",
                description="Alert on a stale trade intake heartbeat.",
                help="alert on a stale trade intake heartbeat",
                public=False,
                parameters=(
                    ParamSpec("unit", ("--unit",), required=True),
                    ParamSpec("market", ("--market",), enum=("us", "hk"), required=True),
                    ParamSpec("config", ("--config",), required=True),
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                ),
            ),
            get_trade_intake_action(),
            get_trade_inbox_compact_action(),
        ),
    )


__all__ = ["get_spec", "get_trade_inbox_compact_action", "get_trade_intake_action"]
