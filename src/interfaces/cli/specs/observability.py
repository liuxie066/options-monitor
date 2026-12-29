"""Lightweight declarative specifications for observability commands (healthcheck, doctor, support, status, runs, logs)."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    MutexGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def _readiness_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None, description="Market config key."),
        ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config"), description="Explicit generated runtime config path."),
        ParamSpec("data_config", ("--data-config",), default=None, description="Optional portfolio data config path."),
        ParamSpec("accounts", ("--accounts",), "array[string]", nargs="*", default=None, description="Optional account subset."),
        ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=None, description="Optional probe timeout in seconds."),
        ParamSpec("opend_telnet_host", ("--opend-telnet-host",), default=None, description="Optional OpenD TCP probe host."),
        ParamSpec("opend_telnet_port", ("--opend-telnet-port",), "integer", default=None, description="Optional OpenD TCP probe port."),
        ParamSpec("audit_db", ("--audit-db",), default=None, description="Optional Bot audit SQLite path."),
        ParamSpec("profile_path", ("--profile-path",), default=None, description="Optional service profile JSON path."),
        ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
        ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true", hidden=True),
        ParamSpec("include_service_status", ("--include-service-status",), "boolean", action="store_true", default=False),
    )


def get_healthcheck_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="healthcheck",
        kind="single_command",
        description="Run local configuration, OpenD, and runtime readiness checks.",
        help="run readiness checks",
        direct_invocation=ActionSpec(
            name="",
            command="om healthcheck",
            description="Run local configuration, OpenD, and runtime readiness checks.",
            stage1_tool="healthcheck",
            parameters=_readiness_params(),
            output_format=OutputFormatSpec(
                supported=("json",),
                default="json",
                exit_codes={"0": "readiness_ok", "2": "readiness_failed_or_input_error"},
            ),
            side_effects=SideEffectsSpec(
                mode="read_only",
                network_dependencies=("opend_local_gateway",),
            ),
            examples=("om healthcheck --config-key us --json",),
        ),
    )


def get_doctor_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="doctor",
        kind="single_command",
        description="Diagnose runtime readiness and common operator issues.",
        help="diagnose runtime readiness and common operator issues",
        direct_invocation=ActionSpec(
            name="",
            command="om doctor",
            description="Diagnose runtime readiness and common operator issues.",
            parameters=_readiness_params(),
            output_format=OutputFormatSpec(
                supported=("json",),
                default="json",
                exit_codes={"0": "readiness_ok", "2": "readiness_failed_or_input_error"},
            ),
            side_effects=SideEffectsSpec(
                mode="read_only",
                network_dependencies=("opend_local_gateway",),
            ),
            examples=("om doctor --config-key us --json",),
        ),
    )


def get_support_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="support",
        kind="resource_group",
        description="Collect redacted support diagnostics.",
        help="collect redacted support diagnostics",
        subparser_dest="support_command",
        public=False,
        actions=(
            ActionSpec(
                name="bundle",
                command="om support bundle",
                description="Write a redacted support bundle JSON.",
                help="write a redacted support bundle JSON",
                public=False,
                parameters=(
                    ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None),
                    ParamSpec("accounts", ("--accounts",), "array[string]", nargs="*", default=None),
                    ParamSpec("profile_path", ("--profile-path",), default=None),
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                    ParamSpec("include_healthcheck", ("--include-healthcheck",), "boolean", action="store_true"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("output_dir", ("--output-dir",), default=None),
                ),
            ),
        ),
    )


def get_status_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="status",
        kind="single_command",
        description="Summarize runtime status or Wheel activation status.",
        help="summarize runtime status",
        direct_invocation=ActionSpec(
            name="",
            command="om status",
            description="Summarize runtime status or Wheel activation status.",
            stage1_tool="runtime_status",
            mutex_groups=(MutexGroupSpec("output", required=False),),
            parameters=(
                ParamSpec("view", ("--view",), enum=("summary", "wheel_activation"), default=None, schema_default="summary"),
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                ParamSpec("accounts", ("--accounts",), "array[string]", nargs="*", default=None),
                ParamSpec("profile_path", ("--profile-path",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None, hidden=True),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true", hidden=True),
                ParamSpec("include_service_status", ("--include-service-status",), "boolean", action="store_true", default=False),
                ParamSpec("run_id", ("--run-id",), default=None),
                ParamSpec("run_dir", ("--run-dir",), default=None),
                ParamSpec("report_dir", ("--report-dir",), default=None),
                ParamSpec("state_dir", ("--state-dir",), default=None),
                ParamSpec("shared_state_dir", ("--shared-state-dir",), default=None),
                ParamSpec("accounts_root", ("--accounts-root",), default=None),
                ParamSpec("runs_root", ("--runs-root",), default=None),
                ParamSpec("max_run_age_minutes", ("--max-run-age-minutes",), "integer", default=None),
                ParamSpec("max_notification_chars", ("--max-notification-chars",), "integer", default=None),
                ParamSpec("json", ("--json",), "boolean", action="store_true", mutex_group="output", hidden=True, help="print raw runtime_status JSON envelope"),
                ParamSpec("journal_summary", ("--journal-summary",), "boolean", action="store_true", default=False, mutex_group="output", help="print a bounded summary suitable for service journals"),
            ),
            output_format=OutputFormatSpec(supported=("text", "json"), default="text"),
            side_effects=SideEffectsSpec(mode="read_only"),
            examples=(
                "om status --config-key us --json",
                "om status --view wheel_activation --config-key us --json",
            ),
        ),
    )


def get_runs_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="runs",
        kind="single_command",
        description="List runtime run snapshots (direct or config-scoped mode).",
        help="list runtime run snapshots",
        direct_invocation=ActionSpec(
            name="",
            command="om runs",
            description="List runtime run snapshots (direct or config-scoped mode).",
            stage1_tool="runtime_runs",
            parameters=(
                ParamSpec("scoped", ("--scoped",), "boolean", action="store_true", default=False, description="Enable config-scoped authorization mode.", help="use authorized config-scoped run listing"),
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None, description="Config key for --scoped mode."),
                ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config"), description="Config path for --scoped mode."),
                ParamSpec("account", ("--account",), default=None, description="Optional account filter for --scoped mode."),
                ParamSpec("cursor", ("--cursor",), default=None, description="Pagination cursor for --scoped mode."),
                ParamSpec("runs_root", ("--runs-root",), default=None, description="Unscoped runs directory."),
                ParamSpec("profile_path", ("--profile-path",), default=None, description="Unscoped service profile."),
                ParamSpec("limit", ("--limit",), "integer", default=None, schema_default=10),
                ParamSpec("run_id", ("--run-id",), default=None),
                ParamSpec("run_dir", ("--run-dir",), default=None),
                ParamSpec("scanned_only", ("--scanned-only",), "boolean", action="store_true", default=False),
                ParamSpec("json", ("--json",), "boolean", action="store_true", hidden=True, help="print JSON envelope"),
            ),
            output_format=OutputFormatSpec(
                supported=("text", "json"),
                default="text",
                modes={
                    "default": {"disallowed_flags": ["--cursor"], "description": "Direct runtime run listing."},
                    "scoped": {
                        "trigger": "--scoped",
                        "disallowed_flags": ["--runs-root", "--run-dir", "--profile-path"],
                        "description": "Authorized config-scoped run listing with cursor pagination.",
                    },
                },
            ),
            side_effects=SideEffectsSpec(mode="read_only"),
            examples=("om runs --json", "om runs --scoped --config-key us --json"),
        ),
    )


def get_logs_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="logs",
        kind="single_command",
        description="Inspect runtime logs and run audit records (direct or config-scoped mode).",
        help="tail runtime logs and run audit files",
        direct_invocation=ActionSpec(
            name="",
            command="om logs",
            description="Inspect runtime logs and run audit records (direct or config-scoped mode).",
            stage1_tool="runtime_logs",
            parameters=(
                ParamSpec("scoped", ("--scoped",), "boolean", action="store_true", default=False, description="Enable config-scoped audit log mode.", help="use authorized config-scoped run diagnostics"),
                ParamSpec("config_key", ("--config-key",), enum=("us", "hk"), default=None),
                ParamSpec("config_path", ("--config-path",), default=None, schema_flags=("--config-path", "--config")),
                ParamSpec("account", ("--account",), default=None, description="Required in --scoped mode when multiple accounts exist."),
                ParamSpec("limit", ("--limit",), "integer", default=None, description="Page limit in --scoped mode."),
                ParamSpec("cursor", ("--cursor",), default=None, description="Pagination cursor in --scoped mode."),
                ParamSpec("runs_root", ("--runs-root",), default=None),
                ParamSpec("logs_root", ("--logs-root",), default=None),
                ParamSpec("profile_path", ("--profile-path",), default=None),
                ParamSpec("run_id", ("--run-id",), default=None),
                ParamSpec("run_dir", ("--run-dir",), default=None),
                ParamSpec("kind", ("--kind",), enum=("all", "audit", "tool", "tick", "service"), default=None),
                ParamSpec("lines", ("--lines",), "integer", default=None),
                ParamSpec("log_file", ("--file",), dest="log_file", default=None),
                ParamSpec("json", ("--json",), "boolean", action="store_true", hidden=True, help="print JSON envelope"),
            ),
            output_format=OutputFormatSpec(
                supported=("text", "json"),
                default="text",
                modes={
                    "default": {"disallowed_flags": ["--cursor"], "defaults": {"kind": "all", "lines": 50}},
                    "scoped": {
                        "trigger": "--scoped",
                        "disallowed_flags": ["--kind", "--lines", "--runs-root", "--logs-root", "--run-dir", "--file", "--profile-path"],
                        "description": "Authorized config-scoped run audit log paging.",
                    },
                },
            ),
            side_effects=SideEffectsSpec(mode="read_only"),
            examples=(
                "om logs --run-id <id> --json",
                "om logs --scoped --config-key us --account lx --run-id <id> --json",
            ),
        ),
    )


__all__ = [
    "get_doctor_spec",
    "get_healthcheck_spec",
    "get_logs_spec",
    "get_runs_spec",
    "get_status_spec",
    "get_support_spec",
]
