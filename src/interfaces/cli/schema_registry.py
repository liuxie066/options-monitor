"""Offline self-describing CLI schema registry for `./om --schema`."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from src.application.agent_tool_contracts import AgentToolError
from src.application.release_target import VERSION_RE
from src.application.runtime_paths import repo_base
from src.interfaces.cli.cli_runtime import emit_error_json, emit_json, extract_command_tokens


SCHEMA_VERSION = "1.0"
APPROVAL_MODEL = "external"
APPROVAL_NOTE = (
    "OM does not implement an internal approval workflow. Side-effect metadata, "
    "preview flags, optimistic-lock fields, and readback commands are factual "
    "contract descriptors; confirmation policy is outside OM."
)

GLOBAL_FLAGS: list[dict[str, Any]] = [
    {
        "name": "json",
        "flags": ["--json"],
        "type": "boolean",
        "default": False,
        "description": "Emit a single JSON document on stdout and route logs/diagnostics to stderr.",
    },
    {
        "name": "format",
        "flags": ["--format"],
        "type": "string",
        "enum": ["text", "json"],
        "description": "Legacy output format option; --json conflicts with --format text.",
    },
    {
        "name": "schema",
        "flags": ["--schema"],
        "type": "boolean",
        "default": False,
        "description": "Emit machine-readable schema JSON offline without loading .env or runtime discovery.",
    },
    {
        "name": "no_local_env_file",
        "flags": ["--no-local-env-file"],
        "type": "boolean",
        "default": False,
        "description": "Disable automatic .env, options-monitor.env, and user runtime-root record discovery.",
    },
    {
        "name": "runtime_root",
        "flags": ["--runtime-root"],
        "type": "string",
        "description": "Explicit runtime root directory for state, reports, runs, logs, and rebuild targets.",
    },
    {
        "name": "config",
        "flags": ["--config", "--config-yaml", "--config-path"],
        "type": "string",
        "description": "Explicit authoring YAML or generated runtime JSON config file path.",
    },
    {
        "name": "env_file",
        "flags": ["--env-file"],
        "type": "string",
        "description": "Explicit env file path.",
    },
]

_WRITE_CONTRACT_FIELDS = [
    "dry_run",
    "write_applied",
    "audit_id",
    "before_summary",
    "after_summary",
    "backup_path",
    "rollback_hint",
]


def _p(
    name: str,
    flags: list[str],
    param_type: str = "string",
    *,
    required: bool = False,
    default: Any = None,
    enum: list[Any] | None = None,
    description: str = "",
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "name": name,
        "flags": flags,
        "type": param_type,
        "required": bool(required),
        "description": description,
    }
    if default is not None:
        spec["default"] = default
    if enum is not None:
        spec["enum"] = list(enum)
    return spec


def _side_effects(
    *,
    mode: str = "read_only",
    mutating: bool = False,
    network_dependencies: list[str] | None = None,
    default_write_behavior: str = "read_only",
    affects: list[str] | None = None,
    linkages: list[str] | None = None,
    preview_supported: bool = False,
    preview_flags: list[str] | None = None,
    apply_flags: list[str] | None = None,
    optimistic_lock: str = "none",
    additional_guards: list[str] | None = None,
    readback_commands: list[str] | None = None,
    write_contract_fields: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "mode": mode,
        "mutating": bool(mutating),
        "network_dependencies": list(network_dependencies or []),
        "default_write_behavior": default_write_behavior,
        "affects": list(affects or []),
        "linkages": list(linkages or []),
        "preview_supported": bool(preview_supported),
        "preview_flags": list(preview_flags or []),
        "apply_flags": list(apply_flags or []),
        "optimistic_lock": optimistic_lock,
        "additional_guards": list(additional_guards or []),
        "readback_commands": list(readback_commands or []),
        "write_contract_fields": list(write_contract_fields if write_contract_fields is not None else (_WRITE_CONTRACT_FIELDS if mutating else [])),
    }


def _output(
    *,
    supported: list[str] | None = None,
    default: str = "json",
    envelope_kind: str = "om_envelope",
    response_fields: list[str] | None = None,
    exit_codes: dict[str, str] | None = None,
    modes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "supported": list(supported or ["json"]),
        "default": default,
        "json_flag": "--json",
        "envelope_kind": envelope_kind,
        "response_fields": list(response_fields or ["schema_version", "tool_name", "ok", "data", "warnings", "error", "meta"]),
        "exit_codes": dict(exit_codes or {"0": "success", "2": "input_config_or_validation_error"}),
    }
    if modes is not None:
        out["modes"] = deepcopy(modes)
    return out


def _detail(
    *,
    command: str,
    description: str,
    parameters: list[dict[str, Any]],
    output_format: dict[str, Any],
    side_effects: dict[str, Any],
    examples: list[str] | None = None,
    stage1_tool: str | None = None,
    required_one_of: list[list[str]] | None = None,
) -> dict[str, Any]:
    all_param_flags = {flag for p in parameters for flag in (p.get("flags") or ())}
    has_format_param = "--format" in all_param_flags
    has_config_param = bool(all_param_flags & {"--config", "--config-path", "--config-yaml"})
    applicable_globals = [
        item["name"]
        for item in GLOBAL_FLAGS
        if (item["name"] != "format" or has_format_param)
        and (item["name"] != "config" or has_config_param)
    ]
    spec: dict[str, Any] = {
        "command": command,
        "description": description,
        "parameters": parameters,
        "global_flags": applicable_globals,
        "output_format": output_format,
        "side_effects": side_effects,
        "exit_codes": dict(output_format["exit_codes"]),
        "examples": list(examples or []),
    }
    if required_one_of:
        spec["required_one_of"] = [list(group) for group in required_one_of]
    if stage1_tool:
        spec["stage1_tool"] = stage1_tool
    return spec


def _build_registry() -> dict[str, dict[str, Any]]:
    # Single-command resources (kind="single_command")
    healthcheck_detail = _detail(
        command="om healthcheck",
        description="Run local configuration, OpenD, and runtime readiness checks.",
        stage1_tool="healthcheck",
        parameters=[
            _p("config_key", ["--config-key"], enum=["us", "hk"], description="Market config key."),
            _p("config_path", ["--config-path", "--config"], description="Explicit generated runtime config path."),
            _p("data_config", ["--data-config"], description="Optional portfolio data config path."),
            _p("accounts", ["--accounts"], "array[string]", description="Optional account subset."),
            _p("timeout_sec", ["--timeout-sec"], "integer", description="Optional probe timeout in seconds."),
            _p("opend_telnet_host", ["--opend-telnet-host"], description="Optional OpenD TCP probe host."),
            _p("opend_telnet_port", ["--opend-telnet-port"], "integer", description="Optional OpenD TCP probe port."),
            _p("audit_db", ["--audit-db"], description="Optional Bot audit SQLite path."),
            _p("profile_path", ["--profile-path"], description="Optional service profile JSON path."),
            _p("include_service_status", ["--include-service-status"], "boolean", default=False),
        ],
        output_format=_output(
            default="json",
            envelope_kind="om_envelope",
            exit_codes={"0": "readiness_ok", "2": "readiness_failed_or_input_error"},
        ),
        side_effects=_side_effects(
            mode="read_only",
            network_dependencies=["opend_local_gateway"],
        ),
        examples=["om healthcheck --config-key us --json"],
    )

    doctor_detail = _detail(
        command="om doctor",
        description="Diagnose runtime readiness and common operator issues.",
        parameters=list(healthcheck_detail["parameters"]),
        output_format=_output(
            default="json",
            envelope_kind="om_envelope",
            exit_codes={"0": "readiness_ok", "2": "readiness_failed_or_input_error"},
        ),
        side_effects=_side_effects(
            mode="read_only",
            network_dependencies=["opend_local_gateway"],
        ),
        examples=["om doctor --config-key us --json"],
    )

    status_detail = _detail(
        command="om status",
        description="Summarize runtime status or Wheel activation status.",
        stage1_tool="runtime_status",
        parameters=[
            _p("view", ["--view"], enum=["summary", "wheel_activation"], default="summary"),
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("config_path", ["--config-path", "--config"]),
            _p("accounts", ["--accounts"], "array[string]"),
            _p("profile_path", ["--profile-path"]),
            _p("include_service_status", ["--include-service-status"], "boolean", default=False),
            _p("run_id", ["--run-id"]),
            _p("run_dir", ["--run-dir"]),
            _p("report_dir", ["--report-dir"]),
            _p("state_dir", ["--state-dir"]),
            _p("shared_state_dir", ["--shared-state-dir"]),
            _p("accounts_root", ["--accounts-root"]),
            _p("runs_root", ["--runs-root"]),
            _p("max_run_age_minutes", ["--max-run-age-minutes"], "integer"),
            _p("max_notification_chars", ["--max-notification-chars"], "integer"),
            _p("journal_summary", ["--journal-summary"], "boolean", default=False),
        ],
        output_format=_output(supported=["text", "json"], default="text", envelope_kind="om_envelope"),
        side_effects=_side_effects(mode="read_only"),
        examples=["om status --config-key us --json", "om status --view wheel_activation --config-key us --json"],
    )

    runs_detail = _detail(
        command="om runs",
        description="List runtime run snapshots (direct or config-scoped mode).",
        stage1_tool="runtime_runs",
        parameters=[
            _p("scoped", ["--scoped"], "boolean", default=False, description="Enable config-scoped authorization mode."),
            _p("config_key", ["--config-key"], enum=["us", "hk"], description="Config key for --scoped mode."),
            _p("config_path", ["--config-path", "--config"], description="Config path for --scoped mode."),
            _p("account", ["--account"], description="Optional account filter for --scoped mode."),
            _p("cursor", ["--cursor"], description="Pagination cursor for --scoped mode."),
            _p("runs_root", ["--runs-root"], description="Unscoped runs directory."),
            _p("profile_path", ["--profile-path"], description="Unscoped service profile."),
            _p("limit", ["--limit"], "integer", default=10),
            _p("run_id", ["--run-id"]),
            _p("run_dir", ["--run-dir"]),
            _p("scanned_only", ["--scanned-only"], "boolean", default=False),
        ],
        output_format=_output(
            supported=["text", "json"],
            default="text",
            envelope_kind="om_envelope",
            modes={
                "default": {"disallowed_flags": ["--cursor"], "description": "Direct runtime run listing."},
                "scoped": {
                    "trigger": "--scoped",
                    "disallowed_flags": ["--runs-root", "--run-dir", "--profile-path"],
                    "description": "Authorized config-scoped run listing with cursor pagination.",
                },
            },
        ),
        side_effects=_side_effects(mode="read_only"),
        examples=["om runs --json", "om runs --scoped --config-key us --json"],
    )

    logs_detail = _detail(
        command="om logs",
        description="Inspect runtime logs and run audit records (direct or config-scoped mode).",
        stage1_tool="runtime_logs",
        parameters=[
            _p("scoped", ["--scoped"], "boolean", default=False, description="Enable config-scoped audit log mode."),
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("config_path", ["--config-path", "--config"]),
            _p("account", ["--account"], description="Required in --scoped mode when multiple accounts exist."),
            _p("limit", ["--limit"], "integer", description="Page limit in --scoped mode."),
            _p("cursor", ["--cursor"], description="Pagination cursor in --scoped mode."),
            _p("runs_root", ["--runs-root"]),
            _p("logs_root", ["--logs-root"]),
            _p("profile_path", ["--profile-path"]),
            _p("run_id", ["--run-id"]),
            _p("run_dir", ["--run-dir"]),
            _p("kind", ["--kind"], enum=["all", "audit", "tool", "tick", "service"]),
            _p("lines", ["--lines"], "integer"),
            _p("log_file", ["--file"]),
        ],
        output_format=_output(
            supported=["text", "json"],
            default="text",
            envelope_kind="om_envelope",
            modes={
                "default": {"disallowed_flags": ["--cursor"], "defaults": {"kind": "all", "lines": 50}},
                "scoped": {
                    "trigger": "--scoped",
                    "disallowed_flags": ["--kind", "--lines", "--runs-root", "--logs-root", "--run-dir", "--file", "--profile-path"],
                    "description": "Authorized config-scoped run audit log paging.",
                },
            },
        ),
        side_effects=_side_effects(mode="read_only"),
        examples=["om logs --run-id <id> --json", "om logs --scoped --config-key us --account lx --run-id <id> --json"],
    )

    scan_detail = _detail(
        command="om scan",
        description="Run opportunity scan and write local scan reports without sending notifications.",
        stage1_tool="scan_opportunities",
        parameters=[
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("config_path", ["--config-path", "--config"]),
            _p("data_config", ["--data-config"]),
            _p("symbols", ["--symbols"], description="Comma-separated symbol whitelist."),
            _p("top_n", ["--top-n"], "integer"),
            _p("no_context", ["--no-context"], "boolean", default=False),
        ],
        output_format=_output(
            default="json",
            envelope_kind="om_envelope",
            response_fields=["schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"],
        ),
        side_effects=_side_effects(
            mode="local_write",
            mutating=True,
            network_dependencies=["opend_local_gateway"],
            default_write_behavior="writes_unless_dry_run",
            affects=["output_shared/agent_tools/reports/symbols_summary.csv"],
            linkages=["Does not send notifications; writes local scan report artifacts only."],
            readback_commands=["om status --json"],
            write_contract_fields=[],
        ),
        examples=["om scan --config-key us --json"],
    )

    sell_put_cash_detail = _detail(
        command="om sell-put-cash",
        description="Query CSP collateral usage and available cash headroom.",
        stage1_tool="query_cash_headroom",
        parameters=[
            _p("config", ["--config", "--config-path"]),
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("data_config", ["--data-config"]),
            _p(
                "broker",
                ["--broker"],
                description="Explicit broker name (e.g. 富途/长桥). Defaults to account config when omitted; does not accept market tokens.",
            ),
            _p(
                "market",
                ["--market"],
                description="Legacy compatibility alias accepting market code (us/hk) or broker name. Defaults to account config when omitted.",
            ),
            _p("account", ["--account"]),
            _p("format", ["--format"], enum=["text", "json"], default="text"),
            _p("top", ["--top"], "integer", default=10),
            _p("no_exchange_rates", ["--no-exchange-rates"], "boolean", default=False),
            _p("out_dir", ["--out-dir"]),
        ],
        output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
        side_effects=_side_effects(
            mode="read_with_local_cache",
            mutating=False,
            network_dependencies=["opend_local_gateway"],
            affects=["out_dir", "output_shared/state/exchange_rates_cache.json"],
            linkages=["May create out_dir and refresh local FX/cash caches; does not modify option-position ledger."],
        ),
        examples=["om sell-put-cash --config-key us --account lx --json"],
    )

    # Hybrid resource: version
    version_direct = _detail(
        command="om version",
        description="Check latest released version from remote git tags or GitHub release metadata.",
        stage1_tool="version_check",
        parameters=[
            _p("remote_name", ["--remote-name"], default="origin"),
        ],
        output_format=_output(
            default="json",
            envelope_kind="native_json",
            exit_codes={
                "0": "checked_or_legacy_compat_output",
                "2": "check_failed_in_json_mode_or_input_error",
            },
        ),
        side_effects=_side_effects(
            mode="read_only",
            network_dependencies=["git_remote_tags_read_only"],
            linkages=["Use `om --version` for strictly offline local VERSION read."],
        ),
        examples=["om version --json", "om --version --json"],
    )

    version_update = _detail(
        command="om version update",
        description="Preview or update the local VERSION file (manual semver or --bump auto recommendation).",
        stage1_tool="version_update",
        parameters=[
            _p("target_version", ["--target-version"], description="Explicit target semver."),
            _p("bump", ["--bump"], enum=["major", "minor", "patch", "auto"], description="Bump strategy."),
            _p("remote_name", ["--remote-name"], default="origin", description="Remote name used by --bump auto."),
            _p("recommendation_digest", ["--recommendation-digest"], description="Required with --bump auto --apply."),
            _p("expected_base_version", ["--expected-base-version"]),
            _p("expected_target_version", ["--expected-target-version"]),
            _p("allow_downgrade", ["--allow-downgrade"], "boolean", default=False),
            _p("apply", ["--apply"], "boolean", default=False),
            _p("confirm", ["--confirm"], "boolean", default=False),
        ],
        output_format=_output(default="json", envelope_kind="om_envelope"),
        side_effects=_side_effects(
            mode="local_write",
            mutating=True,
            network_dependencies=["git_remote_tags_read_only (only when --bump auto)"],
            default_write_behavior="preview_by_default",
            affects=["VERSION"],
            linkages=["Writes local VERSION only; does not commit, tag, push, release, or upgrade services."],
            preview_supported=True,
            preview_flags=[],
            apply_flags=["--apply", "--confirm"],
            optimistic_lock="recommendation_digest",
            additional_guards=["expected_base_version", "expected_target_version"],
            readback_commands=["om --version --json"],
        ),
        examples=["om version update --bump patch --json", "om version update --bump auto --json"],
    )

    # Hybrid resource: scheduler
    scheduler_direct = _detail(
        command="om scheduler",
        description="Evaluate schedule window or mark scheduler state directly.",
        parameters=[
            _p("config", ["--config"], required=True),
            _p("state_dir", ["--state-dir"]),
            _p("state", ["--state"]),
            _p("schedule_key", ["--schedule-key"], default="schedule"),
            _p("account", ["--account"]),
            _p("mark_notified", ["--mark-notified"], "boolean", default=False),
            _p("mark_scanned", ["--mark-scanned"], "boolean", default=False),
            _p("jsonl", ["--jsonl"], "boolean", default=False),
            _p("force", ["--force"], "boolean", default=False),
        ],
        output_format=_output(default="json", envelope_kind="native_json"),
        side_effects=_side_effects(
            mode="local_write",
            mutating=True,
            default_write_behavior="read_only_unless_mark_flags",
            affects=["output_shared/state/scheduler_state.json (when --mark-notified or --mark-scanned is passed)"],
            linkages=["Read-only unless --mark-notified or --mark-scanned is passed, which mutates scheduler_state.json."],
            readback_commands=["om scheduler status --config <config_path> --json"],
            write_contract_fields=[],
        ),
        examples=["om scheduler --config config.us.json --json"],
    )

    scheduler_status = _detail(
        command="om scheduler status",
        description="Read-only scheduler window and target evaluation.",
        stage1_tool="scheduler_status",
        parameters=[
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("config_path", ["--config-path", "--config"]),
            _p("state_dir", ["--state-dir"]),
            _p("state", ["--state"]),
            _p("schedule_key", ["--schedule-key"], default="schedule"),
            _p("account", ["--account"]),
            _p("force", ["--force"], "boolean", default=False),
            _p("format", ["--format"], enum=["text", "json"], default="json"),
        ],
        output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
        side_effects=_side_effects(mode="read_only"),
        examples=["om scheduler status --config-key us --json"],
    )

    scheduler_tasks = _detail(
        command="om scheduler tasks",
        description="Inspect deployment-level scheduled tasks and configured/enabled/active status.",
        stage1_tool="scheduled_tasks_read",
        parameters=[
            _p("config_key", ["--config-key"], enum=["us", "hk"]),
            _p("config_path", ["--config-path", "--config"]),
            _p("format", ["--format"], enum=["text", "json"], default="json"),
        ],
        output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
        side_effects=_side_effects(mode="read_only"),
        examples=["om scheduler tasks --config-key us --json"],
    )

    # Container resource actions
    symbols_actions = {
        "list": _detail(
            command="om symbols list",
            description="List monitored symbols and effective strategies from config.yaml.",
            stage1_tool="manage_symbols",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om symbols list --market us --json"],
        ),
        "resolve": _detail(
            command="om symbols resolve",
            description="Resolve a symbol alias or shorthand to its canonical underlier and market.",
            stage1_tool="symbol_resolve",
            parameters=[
                _p("symbol", ["symbol"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("config_yaml", ["--config-yaml"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om symbols resolve 700 --json"],
        ),
        "show": _detail(
            command="om symbols show",
            description="Read effective strategy configuration for a monitored symbol.",
            stage1_tool="symbol_config_read",
            parameters=[
                _p("symbol", ["symbol"], required=True),
                _p("config_key", ["--config-key", "--market"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("config_yaml", ["--config-yaml"]),
                _p("strategy", ["--strategy"], enum=["csp", "cc", "sell_put", "sell_call", "covered_call"]),
                _p("field", ["--field"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om symbols show NVDA --config-key us --json"],
        ),
        "add": _detail(
            command="om symbols add",
            description="Preview or add a monitored symbol in config.yaml and rebuild market/Bot snapshots.",
            stage1_tool="manage_symbols",
            parameters=[
                _p("symbol", ["symbol"], required=True),
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("strategy", ["--strategy"], enum=["csp", "cc", "both"]),
                _p("csp_min_strike", ["--csp-min-strike"], "number"),
                _p("csp_max_strike", ["--csp-max-strike"], "number"),
                _p("cc_min_strike", ["--cc-min-strike"], "number"),
                _p("cc_max_strike", ["--cc-max-strike"], "number"),
                _p("sell_put_min_dte", ["--sell-put-min-dte"], "integer"),
                _p("sell_put_max_dte", ["--sell-put-max-dte"], "integer"),
                _p("sell_call_min_dte", ["--sell-call-min-dte"], "integer"),
                _p("sell_call_max_dte", ["--sell-call-max-dte"], "integer"),
                _p("limit_expirations", ["--limit-expirations"], "integer"),
                _p("use", ["--use"], "array[string]"),
                _p("accounts", ["--accounts"], "array[string]"),
                _p("broker", ["--broker"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("dry_run", ["--dry-run"], "boolean", default=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Affects all accounts sharing the target market; rebuilds generated market and Bot snapshots."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=[
                    "om symbols list --market <market> --config-yaml <config_yaml> --json",
                    "om symbols show <symbol> --config-yaml <config_yaml> --json",
                ],
            ),
            examples=["om symbols add NVDA --market us --strategy csp --csp-max-strike 100 --config-yaml <config_yaml> --json"],
        ),
        "edit": _detail(
            command="om symbols edit",
            description="Preview or edit a monitored symbol's overrides in config.yaml and rebuild snapshots.",
            stage1_tool="manage_symbols",
            parameters=[
                _p("symbol", ["symbol"], required=True),
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("set", ["--set"], "array[string]", description="PATH=VALUE override; repeatable."),
                _p("sell_put_min_dte", ["--sell-put-min-dte"], "integer"),
                _p("sell_put_max_dte", ["--sell-put-max-dte"], "integer"),
                _p("sell_call_min_dte", ["--sell-call-min-dte"], "integer"),
                _p("sell_call_max_dte", ["--sell-call-max-dte"], "integer"),
                _p("limit_expirations", ["--limit-expirations"], "integer"),
                _p("use", ["--use"], "array[string]"),
                _p("accounts", ["--accounts"], "array[string]"),
                _p("broker", ["--broker"]),
                _p("upsert", ["--upsert"], "boolean", default=False),
                _p("ensure_use", ["--ensure-use"], "array[string]", description="Template profile name to ensure in use list; repeatable."),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("dry_run", ["--dry-run"], "boolean", default=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Affects all accounts sharing the target market; rebuilds generated market and Bot snapshots."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om symbols show <symbol> --config-yaml <config_yaml> --json"],
            ),
            examples=["om symbols edit NVDA --market us --set sell_put.max_strike=95 --config-yaml <config_yaml> --json"],
        ),
        "rm": _detail(
            command="om symbols rm",
            description="Preview or remove a monitored symbol from config.yaml and rebuild snapshots.",
            stage1_tool="manage_symbols",
            parameters=[
                _p("symbol", ["symbol"], required=True),
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("dry_run", ["--dry-run"], "boolean", default=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Affects all accounts sharing the target market; does not delete historical ledger records."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om symbols list --market <market> --config-yaml <config_yaml> --json"],
            ),
            examples=["om symbols rm NVDA --market us --config-yaml <config_yaml> --json"],
        ),
    }

    candidates_actions = {
        "query": _detail(
            command="om candidates query",
            description="Query live or closed-market reference option candidates for 1..5 queries.",
            stage1_tool="option_candidates",
            parameters=[
                _p("symbol", ["--symbol"], description="Single-query symbol."),
                _p("strategy", ["--strategy"], enum=["short_put", "short_call"], description="Single-query strategy."),
                _p("strike", ["--strike"], "number"),
                _p("max_abs_delta", ["--max-abs-delta"], "number"),
                _p("dte", ["--dte"], description="DTE range as MIN,MAX."),
                _p("queries_json", ["--queries-json"], description="JSON list of 1..5 query objects."),
                _p("request_file", ["--request-file"], description="Path to JSON payload containing queries."),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="read_only",
                network_dependencies=["opend_local_gateway"],
                linkages=["May refresh local quote cache / rate-gate counters when live market quotes are queried."],
            ),
            examples=["om candidates query --symbol NVDA --strategy short_put --json"],
        ),
        "rank-explain": _detail(
            command="om candidates rank-explain",
            description="Explain candidate ranking for an authorized account.",
            stage1_tool="candidate_rank_explain",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("mode", ["--mode"], enum=["put", "call", "all"], default="all"),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("top_n", ["--top-n"], "integer"),
                _p("limit", ["--limit"], "integer"),
                _p("cursor", ["--cursor"]),
                _p("symbol", ["--symbol"]),
                _p("run_id", ["--run-id"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om candidates rank-explain --account lx --config-key us --json"],
        ),
        "filter-explain": _detail(
            command="om candidates filter-explain",
            description="Explain why contracts for a symbol were filtered out.",
            stage1_tool="candidate_filter_explain",
            parameters=[
                _p("symbol", ["--symbol"], required=True),
                _p("account", ["--account"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("conversation_id", ["--conversation-id"]),
                _p("limit", ["--limit"], "integer"),
                _p("cursor", ["--cursor"]),
                _p("rule", ["--rule"]),
                _p("function", ["--function"]),
                _p("run_id", ["--run-id"]),
                _p("run_selector", ["--run-selector"], enum=["latest", "latest_notification"]),
                _p("notification_date", ["--notification-date"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om candidates filter-explain --symbol NVDA --account lx --config-key us --json"],
        ),
    }

    receipts_actions = {
        "read": _detail(
            command="om receipts read",
            description="Read paginated trade, monitor, or scheduled delivery receipts.",
            stage1_tool="receipt_read",
            parameters=[
                _p("type", ["--type"], enum=["trade", "monitor", "scheduled"]),
                _p("account", ["--account"]),
                _p("market", ["--market"], enum=["US", "HK"]),
                _p("start_time", ["--start-time"]),
                _p("end_time", ["--end-time"]),
                _p("deal_id", ["--deal-id"]),
                _p("run_id", ["--run-id"]),
                _p("event_id", ["--event-id"]),
                _p("symbol", ["--symbol"]),
                _p("limit", ["--limit"], "integer"),
                _p("cursor", ["--cursor"]),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om receipts read --type monitor --account lx --market US --json"],
        ),
    }

    withdrawals_actions = {
        "correct": _detail(
            command="om withdrawals correct",
            description="Preview or apply a withdrawal reserve correction (settle, restore, or cancel).",
            stage1_tool="withdrawal_correct",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("record_id", ["--record-id"], required=True),
                _p("action", ["--action"], enum=["settle", "restore", "cancel"], required=True),
                _p("reason", ["--reason"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("flow_ids", ["--flow-id"], "array[string]", description="Repeatable broker flow IDs (for settle)."),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("expected_hash", ["--expected-hash"], description="Preview hash required when applying."),
                _p("operation_id", ["--operation-id"], description="Idempotency operation ID required when applying."),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                network_dependencies=["pm_loopback_api (when --action settle)", "opend_local_gateway (when --action settle)"],
                default_write_behavior="preview_by_default",
                affects=["output_shared/state/withdrawal_reserve.sqlite"],
                linkages=["Preview never forwards expected_hash; apply verifies preview_hash, operation_id, and live record state in transaction."],
                preview_supported=True,
                preview_flags=[],
                apply_flags=["--apply", "--confirm", "--expected-hash", "--operation-id"],
                optimistic_lock="preview_hash_and_operation_id",
                readback_commands=["om sell-put-cash --account <account> --json"],
            ),
            examples=["om withdrawals correct --account lx --record-id rec_1 --action restore --reason fix --actor agent --json"],
        ),
    }

    portfolio_actions = {
        "context": _detail(
            command="om portfolio context",
            description="Load account portfolio context (cash, holdings, collateral) with local cache update.",
            stage1_tool="get_portfolio_context",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("data_config", ["--data-config"]),
                _p("broker", ["--broker"]),
                _p("timeout_sec", ["--timeout-sec"], "integer"),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="read_with_local_cache",
                mutating=False,
                network_dependencies=["opend_local_gateway"],
                affects=["output_shared/agent_tools/portfolio_context_state"],
            ),
            examples=["om portfolio context --account lx --config-key us --json"],
        ),
        "assignment-scenario": _detail(
            command="om portfolio assignment-scenario",
            description="Project selected open short options as assigned across accounts.",
            stage1_tool="portfolio_assignment_scenario",
            parameters=[
                _p("accounts", ["--accounts"], "array[string]", required=True),
                _p("scenario", ["--scenario"], enum=["short_put", "short_call", "all_short"], default="all_short"),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only", network_dependencies=["opend_local_gateway", "pm_loopback_api"]),
            examples=["om portfolio assignment-scenario --accounts lx --scenario all_short --json"],
        ),
        "risk-grid": _detail(
            command="om portfolio risk-grid",
            description="Account-level portfolio Greeks (1-sigma) and 2D stress grid.",
            stage1_tool="portfolio_greeks_stress",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"], default="us"),
                _p("source_mode", ["--source-mode"], enum=["live_read", "frozen_run"], default="live_read"),
                _p("run_id", ["--run-id"]),
                _p("allow_closed_market_reference", ["--allow-closed-market-reference"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only", network_dependencies=["opend_local_gateway (when live_read)"]),
            examples=["om portfolio risk-grid --account lx --config-key us --json"],
        ),
    }

    daily_brief_actions = {
        "latest": _detail(
            command="om daily-brief latest",
            description="Read the latest persisted Daily Decision Brief without refreshing or sending.",
            stage1_tool="daily_decision_brief_read",
            parameters=[
                _p("account", ["--account"]),
                _p("market", ["--market"], enum=["US", "HK"]),
                _p("section", ["--section"]),
                _p("cursor", ["--cursor"]),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om daily-brief latest --account lx --market US --json"],
        ),
        "day": _detail(
            command="om daily-brief day",
            description="Read a specific trading-day Daily Decision Brief.",
            stage1_tool="daily_decision_brief_read",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("market", ["--market"], enum=["US", "HK"], required=True),
                _p("date", ["--date"], required=True),
                _p("revision", ["--revision"], "integer"),
                _p("section", ["--section"]),
                _p("cursor", ["--cursor"]),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om daily-brief day --account lx --market US --date 2026-07-21 --json"],
        ),
    }

    decision_history_actions = {
        "read": _detail(
            command="om decision-history read",
            description="Query persisted decision history with full account/market authority and signed cursor binding (requires --config-key or --config-path).",
            stage1_tool="decision_history_read",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("market", ["--market"], enum=["US", "HK"], required=True),
                _p("start_date", ["--start-date"], required=True),
                _p("end_date", ["--end-date"], required=True),
                _p("symbol", ["--symbol"]),
                _p("futu_account_id", ["--futu-account-id"]),
                _p("broker_id", ["--broker-id"]),
                _p("broker_account_id", ["--broker-account-id"]),
                _p("trade_env", ["--trade-env"]),
                _p("cursor", ["--cursor"]),
                _p("limit", ["--limit"], "integer", default=10),
                _p("reference_json", ["--reference-json"]),
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Config key (us/hk); provide --config-key or --config-path."),
                _p("config_path", ["--config-path", "--config"], description="Explicit runtime config path; provide --config-key or --config-path."),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            required_one_of=[["--config-key", "--config-path"]],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om decision-history read --account lx --market US --config-path <config_path> --start-date 2026-07-01 --end-date 2026-07-31 --json"],
        ),
        "import": _detail(
            command="om decision-history import",
            description="Preview or apply legacy JSON decision history import.",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("market", ["--market"], enum=["US", "HK"], required=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("preview_hash", ["--preview-hash"]),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["output_shared/state/decision_history.sqlite"],
                preview_supported=True,
                apply_flags=["--apply", "--preview-hash"],
                optimistic_lock="ledger_unique_key",
                readback_commands=["om decision-history read --account <account> --market <market> --config-path <config_path> --start-date <start_date> --end-date <end_date> --json"],
            ),
            examples=["om decision-history import --account lx --market US --json"],
        ),
    }

    notify_actions = {
        "preview": _detail(
            command="om notify preview",
            description="Preview a persisted Daily Decision Brief notification payload.",
            stage1_tool="preview_notification",
            parameters=[
                _p("account", ["--account"]),
                _p("market", ["--market"], enum=["US", "HK"]),
                _p("date", ["--date"]),
                _p("revision", ["--revision"], "integer"),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om notify preview --account lx --market US --json"],
        ),
        "perception": _detail(
            command="om notify perception",
            description="Read notification perception events, freshness, and warnings.",
            stage1_tool="notification_perception_read",
            parameters=[
                _p("run_id", ["--run-id"]),
                _p("conversation_id", ["--conversation-id"]),
                _p("event_kind", ["--event-kind"]),
                _p("start_utc", ["--start-utc"]),
                _p("end_utc", ["--end-utc"]),
                _p("limit", ["--limit"], "integer"),
                _p("cursor", ["--cursor"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om notify perception --limit 10 --json"],
        ),
    }

    close_advice_actions = {
        "read": _detail(
            command="om close-advice read",
            description="Read persisted Close Advice recommendations with optional filters.",
            stage1_tool="close_advice_read",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("market_scope", ["--market-scope"], enum=["us", "hk", "all"]),
                _p("account", ["--account"]),
                _p("symbol", ["--symbol"]),
                _p("option_type", ["--option-type"], enum=["put", "call"]),
                _p("side", ["--side"], enum=["buy", "sell"]),
                _p("strike", ["--strike"], "number"),
                _p("expiration", ["--expiration"]),
                _p("limit", ["--limit"], "integer"),
                _p("run_id", ["--run-id"]),
                _p("runs_root", ["--runs-root"]),
                _p("report_path", ["--report-path"]),
                _p("csv_path", ["--csv-path"]),
                _p("output_dir", ["--output-dir"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om close-advice read --config-key us --json"],
        ),
        "configure": _detail(
            command="om close-advice configure",
            description="Preview or configure the scheduled Close Advice feature in config.yaml.",
            parameters=[
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("enabled", ["--enabled"], "boolean"),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om config explain --market us --key close_advice.enabled --json"],
            ),
            examples=["om close-advice configure --enabled true --json"],
        ),
    }

    position_advice_actions = {
        "read": _detail(
            command="om position-advice read",
            description="Read persisted position advice (close / roll_up / roll_down) from local Daily Decision Briefs.",
            stage1_tool="position_advice_read",
            parameters=[
                _p("account", ["--account"]),
                _p("market", ["--market"], enum=["US", "HK"]),
                _p("action", ["--action"], enum=["close", "roll_up", "roll_down"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om position-advice read --account lx --market US --json"],
        ),
        "evaluate": _detail(
            command="om position-advice evaluate",
            description="Evaluate ledger selections or ad-hoc positions from --request-file without writing ledger or notifying.",
            stage1_tool="position_advice_evaluate",
            parameters=[
                _p("request_file", ["--request-file"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="read_with_isolated_report",
                network_dependencies=["opend_local_gateway"],
                affects=["isolated per-request report directory"],
            ),
            examples=["om position-advice evaluate --request-file req.json --json"],
        ),
        "roll-down": _detail(
            command="om position-advice roll-down",
            description="Evaluate short put roll-down candidates from --request-file.",
            stage1_tool="short_put_roll_candidates",
            parameters=[
                _p("request_file", ["--request-file"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="read_with_isolated_report",
                network_dependencies=["opend_local_gateway"],
                affects=["isolated per-request report directory"],
            ),
            examples=["om position-advice roll-down --request-file roll.json --json"],
        ),
        "roll-up": _detail(
            command="om position-advice roll-up",
            description="Evaluate covered call roll-up candidates from --request-file.",
            stage1_tool="covered_call_roll_candidates",
            parameters=[
                _p("request_file", ["--request-file"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="read_with_isolated_report",
                network_dependencies=["opend_local_gateway"],
                affects=["isolated per-request report directory"],
            ),
            examples=["om position-advice roll-up --request-file roll_up.json --json"],
        ),
    }

    option_positions_actions = {
        "list": _detail(
            command="om option-positions list",
            description="List option position lots with optional status, query, and expiration filters.",
            stage1_tool="option_positions_read",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("status", ["--status"], default="open"),
                _p("broker", ["--broker"]),
                _p("account", ["--account"]),
                _p("query", ["--query"]),
                _p("symbol", ["--symbol"]),
                _p("option_type", ["--option-type"], enum=["put", "call"]),
                _p("side", ["--side"], enum=["buy", "sell"]),
                _p("strike", ["--strike"], "number"),
                _p("exp", ["--exp"]),
                _p("exp_within_days", ["--exp-within-days"], "integer"),
                _p("expiration_month", ["--expiration-month"]),
                _p("expiration_start", ["--expiration-start"]),
                _p("expiration_end", ["--expiration-end"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om option-positions list --account lx --json"],
        ),
        "events": _detail(
            command="om option-positions events",
            description="Read option trade events (legacy bare array by default, or cursor-paged envelope with --paged).",
            stage1_tool="option_positions_read",
            parameters=[
                _p("paged", ["--paged"], "boolean", default=False, description="Enable cursor-paged envelope mode with quality gating."),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("broker", ["--broker"]),
                _p("account", ["--account"]),
                _p("symbol", ["--symbol"]),
                _p("option_type", ["--option-type"], enum=["put", "call"]),
                _p("strike", ["--strike"], "number"),
                _p("exp", ["--exp"]),
                _p("position_effect", ["--position-effect"], enum=["close"]),
                _p("include_total", ["--include-total"], "boolean", default=False),
                _p("limit", ["--limit"], "integer", description="Default 50 in legacy mode; 1..20 (default 20) in --paged mode."),
                _p("cursor", ["--cursor"], description="Signed pagination cursor (--paged mode only)."),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(
                supported=["text", "json"],
                default="text",
                envelope_kind="native_json",
                modes={
                    "legacy_default": {
                        "default_limit": 50,
                        "json_shape": "bare_array",
                        "disallowed_flags": [
                            "--config-key",
                            "--config-path",
                            "--symbol",
                            "--option-type",
                            "--strike",
                            "--exp",
                            "--cursor",
                            "--include-total",
                            "--position-effect",
                        ],
                        "signing_key_required": False,
                    },
                    "paged": {
                        "trigger": "--paged",
                        "default_limit": 20,
                        "limit_range": [1, 20],
                        "json_shape": "om_envelope_with_next_cursor",
                        "signing_key_required": True,
                        "quality_gated": True,
                    },
                },
            ),
            side_effects=_side_effects(mode="read_only"),
            examples=["om option-positions events --account lx --json", "om option-positions events --paged --config-key us --account lx --limit 10 --json"],
        ),
        "history": _detail(
            command="om option-positions history",
            description="Read lifecycle history for one option position record (config-scoped when --config-key/--config-path is provided).",
            stage1_tool="option_positions_read",
            parameters=[
                _p("record_id", ["--record-id"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("account", ["--account"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om option-positions history --record-id <id> --config-key us --json"],
        ),
        "inspect": _detail(
            command="om option-positions inspect",
            description="Inspect detailed state of an option position lot (config-scoped when --config-key/--config-path is provided).",
            stage1_tool="option_positions_read",
            parameters=[
                _p("record_id", ["--record-id"]),
                _p("account", ["--account"]),
                _p("symbol", ["--symbol"]),
                _p("option_type", ["--option-type"], enum=["put", "call"]),
                _p("strike", ["--strike"], "number"),
                _p("exp", ["--exp"]),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("format", ["--format"], enum=["json"], default="json"),
            ],
            output_format=_output(supported=["json"], default="json", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om option-positions inspect --record-id <id> --config-key us --json"],
        ),
        "assigned-stock": _detail(
            command="om option-positions assigned-stock",
            description="Read assigned stock lots with quality admission and optional spot quote refresh.",
            stage1_tool="option_positions_read",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("broker", ["--broker"]),
                _p("account", ["--account"]),
                _p("symbol", ["--symbol"]),
                _p("stock_lot_id", ["--stock-lot-id"]),
                _p("assignment_year", ["--assignment-year"], "integer"),
                _p("assignment_month", ["--assignment-month"]),
                _p("assignment_start_date", ["--assignment-start-date"]),
                _p("assignment_end_date", ["--assignment-end-date"]),
                _p("refresh_quotes", ["--refresh-quotes"], "boolean", default=False),
                _p("opend_host", ["--opend-host"]),
                _p("opend_port", ["--opend-port"], "integer"),
                _p("as_of_ms", ["--as-of-ms"], "integer"),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="read_only",
                network_dependencies=["opend_local_gateway (only when --refresh-quotes)"],
            ),
            examples=["om option-positions assigned-stock --config-key us --account lx --json"],
        ),
        "attribution": _detail(
            command="om option-positions attribution",
            description="Read trade attribution status and optional confirmation snapshot hash.",
            stage1_tool="trade_attribution_read",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("prepare_confirmation", ["--prepare-confirmation"], "boolean", default=False),
                _p("execution_key", ["--execution-key"]),
                _p("symbol", ["--symbol"]),
                _p("status", ["--status"]),
                _p("cursor", ["--cursor"]),
                _p("limit", ["--limit"], "integer"),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om option-positions attribution --account lx --config-key us --json"],
        ),
        "attribution-batch": _detail(
            command="om option-positions attribution-batch",
            description="Preview or apply manual batch trade attribution conflict resolution (requires one of --config-key/--config-path and one of --batch-json/--batch-file).",
            parameters=[
                _p("account", ["--account"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Market config key; mutually exclusive with --config-path/--config."),
                _p("config_path", ["--config-path", "--config"], description="Runtime config path; mutually exclusive with --config-key."),
                _p("batch_json", ["--batch-json"], description="Batch JSON object with conflict_event_ids and members (max 16 KiB, unique keys)."),
                _p("batch_file", ["--batch-file"], description="Path to batch JSON file, or '-' to read stdin (max 16 KiB, unique keys)."),
                _p("expected_input_hash", ["--expected-input-hash"], description="Primary member input_hash from option-positions attribution --prepare-confirmation or preview; required with --apply."),
                _p("request_id", ["--request-id"], description="Stable idempotency key; required with --apply."),
                _p("actor", ["--actor"], description="Operator identity; required with --apply."),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("yes", ["--yes"], "boolean", default=False),
                _p("dry_run", ["--dry-run"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            required_one_of=[["--config-key", "--config-path"], ["--batch-json", "--batch-file"]],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                network_dependencies=["opend_local_gateway (capacity observation)"],
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite trade_events / position_lots / wheel_events"],
                linkages=["Resolves interlocked attribution conflicts atomically; preserves original trade economics."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--apply", "--confirm", "--yes", "--expected-input-hash", "--request-id", "--actor"],
                optimistic_lock="attribution_input_hash",
                additional_guards=[
                    "ledger_store_write_guard",
                    "sqlite_repo_writer_lock",
                    "attribution_batch_16kib_unique_keys",
                ],
                readback_commands=[
                    "om option-positions attribution --account <account> --config-path <config_path> --json",
                ],
            ),
            examples=[
                "om option-positions attribution-batch --account lx --config-key us --batch-file - --json",
            ],
        ),
    }

    option_performance_actions = {
        "report": _detail(
            command="om option-performance report",
            description="Build a read-only period option performance report with optional view/grouping/pagination.",
            stage1_tool="option_performance_report",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], default="us"),
                _p("config_path", ["--config-path", "--config"]),
                _p("data_config", ["--data-config"]),
                _p("account", ["--account"]),
                _p("broker", ["--broker"]),
                _p("period", ["--period"]),
                _p("as_of_date", ["--as-of-date"]),
                _p("month", ["--month"]),
                _p("year", ["--year"]),
                _p("include_rows", ["--include-rows"], "boolean", default=False),
                _p("basis", ["--basis"], enum=["terminated", "cashflow", "opening_cohort", "evaluation"], default="terminated"),
                _p("contract_version", ["--contract-version"], enum=["v4", "v5"], description="Explicit opening_cohort contract version (v4 legacy or v5 dual-window)."),
                _p("opening_start", ["--opening-start"], description="v5 opening_cohort inclusive opening start YYYY-MM-DD (mutually exclusive with period/month/year)."),
                _p("opening_end", ["--opening-end"], description="v5 opening_cohort inclusive opening end YYYY-MM-DD (mutually exclusive with period/month/year)."),
                _p("observation_date", ["--observation-date"], description="v5 opening_cohort inclusive observation cutoff YYYY-MM-DD (defaults to latest available in-scope ledger event date)."),
                _p("leg_type", ["--leg-type"], enum=["sell_put", "sell_call", "buy_put", "buy_call"], description="v5 opening_cohort leg filter."),
                _p("strategy", ["--strategy"], enum=["csp", "cc", "csp_lc", "cc_lp", "wheel", "unassigned"], description="v5 opening_cohort strategy filter."),
                _p("eval_view", ["--eval-view"]),
                _p("eval_strategy", ["--eval-strategy"]),
                _p("eval_symbol", ["--eval-symbol"]),
                _p("window_kind", ["--window-kind"], enum=["observation", "statement"]),
                _p("start_at_ms", ["--start-at-ms"], "integer"),
                _p("end_at_ms", ["--end-at-ms"], "integer"),
                _p("view", ["--view"]),
                _p("group_by", ["--group-by"], description="Single breakdown key in v4, or repeatable/comma-separated dimension list in v5 opening_cohort."),
                _p("symbol", ["--symbol"]),
                _p("limit", ["--limit"], "integer"),
                _p("cursor", ["--cursor"]),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=[
                "om option-performance report --config-key us --period mtd --json",
                "om option-performance report --config-key hk --basis opening_cohort --opening-start 2026-12-01 --opening-end 2026-12-31 --observation-date 2027-03-31 --json",
            ],
        ),
    }

    wheel_actions = {
        "end": _detail(
            command="om wheel end",
            description="Preview or manually end one Wheel lifecycle (requires one of --config-key/--config).",
            stage1_tool="wheel_end",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("stock_lot_id", ["--stock-lot-id"], required=True),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
                readback_commands=["om option-positions assigned-stock --config-path <config_path> --account <account> --json"],
            ),
        ),
        "branch start": _detail(
            command="om wheel branch start",
            description="Preview or start a Wheel branch (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_branch_decision",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (assigned stock lot ID). Mutually exclusive with --wheel-branch-id; one required."),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
            ),
        ),
        "branch end": _detail(
            command="om wheel branch end",
            description="Preview or end a Wheel branch (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_branch_decision",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (assigned stock lot ID). Mutually exclusive with --wheel-branch-id; one required."),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
            ),
        ),
        "intent create": _detail(
            command="om wheel intent create",
            description="Preview or create a Wheel call/put intent (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_intent",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("direction", ["--direction"], enum=["call", "put"], default="call"),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required (required for --direction put)."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (valid only when --direction call; rejected for --direction put). Mutually exclusive with --wheel-branch-id; one required."),
                _p("run_id", ["--run-id"], required=True),
                _p("final_candidate_id", ["--final-candidate-id"], required=True),
                _p("expected_snapshot_hash", ["--expected-snapshot-hash"], required=True),
                _p("expires_at_ms", ["--expires-at-ms"], "integer", required=True),
                _p("broker_order_id", ["--broker-order-id"]),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("data_config", ["--data-config"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
                additional_guards=["expected_snapshot_hash"],
            ),
        ),
        "intent cancel": _detail(
            command="om wheel intent cancel",
            description="Preview or cancel a Wheel call/put intent (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_intent",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("direction", ["--direction"], enum=["call", "put"], default="call"),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required (required for --direction put)."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (valid only when --direction call; rejected for --direction put). Mutually exclusive with --wheel-branch-id; one required."),
                _p("intent_id", ["--intent-id"], required=True),
                _p("reason", ["--reason"], required=True),
                _p("broker_order_inactive_confirmed", ["--broker-order-inactive-confirmed"], "boolean", default=False),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("data_config", ["--data-config"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
            ),
        ),
        "linkage confirm": _detail(
            command="om wheel linkage confirm",
            description="Preview or confirm Wheel trade attribution linkage (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_linkage",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("direction", ["--direction"], enum=["call", "put"], default="call"),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required (required for --direction put)."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (valid only when --direction call; rejected for --direction put). Mutually exclusive with --wheel-branch-id; one required."),
                _p("option_record_id", ["--option-record-id", "--call-record-id"], required=True, description="Option lot record ID (`--call-record-id` is a legacy Call alias)."),
                _p("linkage_candidate_id", ["--linkage-candidate-id"], required=True),
                _p("expected_input_hash", ["--expected-input-hash"], required=True),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("data_config", ["--data-config"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
                additional_guards=["expected_input_hash"],
                readback_commands=["om option-positions attribution --account <account> --config-path <config_path> --json"],
            ),
        ),
        "linkage reject": _detail(
            command="om wheel linkage reject",
            description="Preview or reject Wheel trade attribution linkage (requires one of --config-key/--config and one of --wheel-branch-id/--stock-lot-id).",
            stage1_tool="wheel_linkage",
            parameters=[
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Mutually exclusive with --config; one required."),
                _p("config", ["--config"], description="Mutually exclusive with --config-key; one required."),
                _p("account", ["--account"], required=True),
                _p("direction", ["--direction"], enum=["call", "put"], default="call"),
                _p("wheel_branch_id", ["--wheel-branch-id"], description="Mutually exclusive with --stock-lot-id; one required (required for --direction put)."),
                _p("stock_lot_id", ["--stock-lot-id"], description="Legacy Call-only alias (valid only when --direction call; rejected for --direction put). Mutually exclusive with --wheel-branch-id; one required."),
                _p("option_record_id", ["--option-record-id", "--call-record-id"], required=True, description="Option lot record ID (`--call-record-id` is a legacy Call alias)."),
                _p("linkage_candidate_id", ["--linkage-candidate-id"], required=True),
                _p("expected_input_hash", ["--expected-input-hash"], required=True),
                _p("reason", ["--reason"], required=True),
                _p("expected_batch_generation_hash", ["--expected-batch-generation-hash"], required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("data_config", ["--data-config"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            required_one_of=[["--config-key", "--config"], ["--wheel-branch-id", "--stock-lot-id"]],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["option-positions SQLite Wheel ledger"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm"],
                optimistic_lock="batch_generation_hash",
                additional_guards=["expected_input_hash"],
            ),
        ),
        "activation status": _detail(
            command="om wheel activation status",
            description="Inspect local Wheel activation window and policy binding status.",
            stage1_tool="wheel_activation",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account", ["--account"], required=True),
                _p("config", ["--config"]),
                _p("format", ["--format"], enum=["text", "json"], default="text"),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om wheel activation status --market us --account lx --json"],
        ),
        "activation enable": _detail(
            command="om wheel activation enable",
            description="Preview or enable local Wheel activation window (updates config.yaml, snapshots, and SQLite window).",
            stage1_tool="wheel_activation",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account", ["--account"], required=True),
                _p("expected_current_generation", ["--expected-current-generation"], "integer", required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "option-positions SQLite Wheel activation window"],
                linkages=["Coupled with config.yaml, generated market snapshots, SQLite activation window, and rebind-policy/accept-policy drift checks."],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_current_generation"],
                readback_commands=["om wheel activation status --market <market> --account <account> --config <config_path> --json"],
            ),
        ),
        "activation disable": _detail(
            command="om wheel activation disable",
            description="Preview or disable local Wheel activation window.",
            stage1_tool="wheel_activation",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account", ["--account"], required=True),
                _p("expected_current_generation", ["--expected-current-generation"], "integer", required=True),
                _p("request_id", ["--request-id"], required=True),
                _p("actor", ["--actor"], required=True),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(supported=["text", "json"], default="text", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "option-positions SQLite Wheel activation window"],
                linkages=["Coupled with config.yaml, generated market snapshots, and SQLite activation window."],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_current_generation"],
                readback_commands=["om wheel activation status --market <market> --account <account> --config <config_path> --json"],
            ),
        ),
    }

    accounts_actions = {
        "list": _detail(
            command="om accounts list",
            description="List account mappings, environments, and shared market symbols.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("config_path", ["--config-yaml", "--config-path", "--config"]),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om accounts list --json"],
        ),
        "add": _detail(
            command="om accounts add",
            description="Preview or add an account in config.yaml and rebuild snapshots.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account_label", ["--account-label"], required=True),
                _p("config_path", ["--config-yaml", "--config-path", "--config"]),
                _p("futu_acc_id", ["--futu-acc-id"]),
                _p("trd_env", ["--trd-env"], enum=["REAL", "SIMULATE"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Updates shared market accounts and trade_intake account mapping; does not delete ledger records."],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om accounts list --json"],
            ),
        ),
        "edit": _detail(
            command="om accounts edit",
            description="Preview or edit an account in config.yaml and rebuild snapshots.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account_label", ["--account-label"], required=True),
                _p("config_path", ["--config-yaml", "--config-path", "--config"]),
                _p("futu_acc_id", ["--futu-acc-id"]),
                _p("trd_env", ["--trd-env"], enum=["REAL", "SIMULATE"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Updates shared market accounts and rebuilds generated snapshots."],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om accounts list --json"],
            ),
        ),
        "remove": _detail(
            command="om accounts remove",
            description="Preview or remove an account from a market in config.yaml and rebuild snapshots.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("account_label", ["--account-label"], required=True),
                _p("config_path", ["--config-yaml", "--config-path", "--config"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                linkages=["Removes account from config.yaml market/mapping; never deletes historical ledger records."],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om accounts list --json"],
            ),
        ),
    }

    config_actions = {
        "validate": _detail(
            command="om config validate",
            description="Validate generated runtime JSON or authoring config.yaml.",
            stage1_tool="config_validate",
            parameters=[
                _p("source", ["--source"], enum=["runtime", "yaml"], default="runtime"),
                _p("config_yaml", ["--config-yaml"]),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("allow_empty_symbols", ["--allow-empty-symbols"], "boolean", default=False),
                _p("related_config_path", ["--related-config-path"], "array[string]"),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om config validate --config-key us --json"],
        ),
        "build": _detail(
            command="om config build",
            description="Build generated market runtime config JSON from config.yaml.",
            parameters=[
                _p("source", ["--source"], enum=["yaml"], default="yaml"),
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("system_config", ["--system-config"]),
                _p("output", ["--output"]),
                _p("dry_run", ["--dry-run"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"], description="Required in --json mode when writing (without --dry-run)."),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="writes_unless_dry_run",
                affects=["config.<market>.json"],
                linkages=["Pure snapshot generator from config.yaml; does not modify config.yaml or ledger."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                readback_commands=["om config validate --config-path <output> --json"],
            ),
            examples=["om config build --market us --dry-run --json"],
        ),
        "build-bot": _detail(
            command="om config build-bot",
            description="Build generated Bot runtime config JSON from config.yaml.",
            parameters=[
                _p("source", ["--source"], enum=["yaml"], default="yaml"),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("system_config", ["--system-config"]),
                _p("output", ["--output"]),
                _p("dry_run", ["--dry-run"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"], description="Required in --json mode when writing (without --dry-run)."),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="writes_unless_dry_run",
                affects=["resolved/config.bot.json"],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
            ),
        ),
        "init": _detail(
            command="om config init",
            description="Create or (with --force) overwrite starter config.yaml and generated runtime snapshots.",
            parameters=[
                _p("output", ["--output"]),
                _p("runtime_output_dir", ["--runtime-output-dir"]),
                _p("market", ["--market"], "array[string]"),
                _p("account_label", ["--account-label", "--account"], required=True),
                _p("us_symbols", ["--us-symbol"], "array[string]"),
                _p("hk_symbols", ["--hk-symbol"], "array[string]"),
                _p("no_build", ["--no-build"], "boolean", default=False),
                _p("dry_run", ["--dry-run"], "boolean", default=False),
                _p("force", ["--force"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"], description="Required in --json mode when --force overwrites an existing config.yaml."),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="writes_unless_dry_run",
                affects=["config.yaml", "config.<market>.json", "config.bot.json"],
                linkages=["First-time creation does not require source sha; --force overwrite in --json requires existing_source_sha256 from preview."],
                preview_supported=True,
                preview_flags=["--dry-run"],
                apply_flags=["--force", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
            ),
        ),
        "explain": _detail(
            command="om config explain",
            description="Explain a resolved config.yaml key and its source trace.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("key", ["--key"], required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
        ),
        "get": _detail(
            command="om config get",
            description="Read a runtime config value by dot path.",
            parameters=[
                _p("key", ["--key"], required=True),
                _p("config_key", ["--config-key"], enum=["us", "hk"]),
                _p("config_path", ["--config-path", "--config"]),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
        ),
        "symbol set": _detail(
            command="om config symbol set",
            description="Preview or update one symbol strategy override in config.yaml.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("symbol", ["--symbol"], required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("covered_call_enabled", ["--covered-call-enabled"], "boolean"),
                _p("covered_call_min_strike", ["--covered-call-min-strike"], "number"),
                _p("sell_put_enabled", ["--sell-put-enabled"], "boolean"),
                _p("sell_put_max_strike", ["--sell-put-max-strike"], "number"),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("rebuild_runtime_root", ["--rebuild-runtime-root"]),
                _p("apply", ["--apply"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
            ),
        ),
        "holdings set": _detail(
            command="om config holdings set",
            description="Preview or update Portfolio Exposure Holdings inclusion.",
            parameters=[
                _p("enabled", ["--enabled"], "boolean", required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("enable_pm", ["--enable-pm"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("expected_preview_sha256", ["--expected-preview-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256", "--expected-preview-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_preview_sha256"],
            ),
        ),
        "migrate-switches": _detail(
            command="om config migrate-switches",
            description="Preview or apply retirement of inert switches in config.yaml.",
            parameters=[
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("expected_preview_sha256", ["--expected-preview-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256", "--expected-preview-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_preview_sha256"],
            ),
        ),
    }

    quality_actions = {
        "status": _detail(
            command="om quality status",
            description="Read published OM data-quality status with optional account/market/dataset filtering.",
            stage1_tool="quality_status",
            parameters=[
                _p("account", ["--account"]),
                _p("market", ["--market"], enum=["us", "hk"]),
                _p("dataset_id", ["--dataset-id"]),
            ],
            output_format=_output(default="json", envelope_kind="native_json"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om quality status --json", "om quality status --account lx --market us --json"],
        ),
    }

    bot_actions = {
        "timeline": _detail(
            command="om bot timeline",
            description="Read scoped Bot operation timeline for a specific channel/sender/conversation session.",
            stage1_tool="operation_timeline",
            parameters=[
                _p("channel", ["--channel"], required=True),
                _p("sender_id", ["--sender-id"], required=True),
                _p("conversation_id", ["--conversation-id"], required=True),
                _p("operation_id", ["--operation-id"]),
                _p("operation_types", ["--operation-type"], "array[string]"),
                _p("statuses", ["--status"], "array[string]"),
                _p("limit", ["--limit"], "integer", default=20),
                _p("audit_scan_limit", ["--audit-scan-limit"], "integer"),
                _p("audit_db", ["--audit-db"]),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(supported=["text", "json"], default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(mode="read_only"),
            examples=["om bot timeline --channel local --sender-id u1 --conversation-id c1 --json"],
        ),
        "configure": _detail(
            command="om bot configure",
            description="Preview or configure optional Bot LLM settings and credentials.",
            parameters=[
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("enabled", ["--enabled"], "boolean"),
                _p("provider", ["--provider"]),
                _p("model", ["--model"]),
                _p("profile", ["--profile"]),
                _p("base_url", ["--base-url"]),
                _p("context_window_tokens", ["--context-window-tokens"], "integer"),
                _p("max_output_tokens", ["--max-output-tokens"], "integer"),
                _p("replace", ["--replace"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("expected_env_sha256", ["--expected-env-sha256"]),
                _p("expected_preview_sha256", ["--expected-preview-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_env_sha256"],
            ),
            examples=["om bot configure --config-yaml <config_yaml> --enabled false --json"],
        ),
        "model add": _detail(
            command="om bot model add",
            description="Preview or add a Bot LLM model profile in config.yaml.",
            parameters=[
                _p("name", ["name"], required=True),
                _p("provider", ["--provider"], required=True),
                _p("model", ["--model"], required=True),
                _p("context_window_tokens", ["--context-window-tokens"], "integer", required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
            ),
        ),
        "model use": _detail(
            command="om bot model use",
            description="Preview or switch bot.active_model in config.yaml.",
            parameters=[
                _p("name", ["name"], required=True),
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json"],
                preview_supported=True,
                apply_flags=["--apply", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
            ),
        ),
    }

    channel_actions = {
        "configure": _detail(
            command="om channel configure",
            description="Preview or configure notification and inbound channel settings.",
            parameters=[
                _p("config_yaml", ["--config-yaml"]),
                _p("enabled", ["--enabled"], "boolean"),
                _p("receive_enabled", ["--receive-enabled"], "boolean"),
                _p("notify_enabled", ["--notify-enabled"], "boolean"),
                _p("provider", ["--provider"]),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("expected_preview_sha256", ["--expected-preview-sha256"]),
                _p("expected_env_sha256", ["--expected-env-sha256"]),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_preview_sha256", "expected_env_sha256"],
            ),
            examples=["om channel configure --config-yaml <config_yaml> --enabled false --json"],
        ),
    }

    holdings_actions = {
        "configure": _detail(
            command="om holdings configure",
            description="Preview or configure optional Portfolio Exposure Holdings source (enabling probes PM valuation evidence; --service-url also updates the instance env file).",
            parameters=[
                _p("config_yaml", ["--config-yaml", "--config"]),
                _p("enabled", ["--enabled"], "boolean"),
                _p("service_url", ["--service-url"]),
                _p("enable_pm", ["--enable-pm"], "boolean", default=False),
                _p("expected_source_sha256", ["--expected-source-sha256"]),
                _p("expected_preview_sha256", ["--expected-preview-sha256"]),
                _p("expected_env_sha256", ["--expected-env-sha256"], description="Required when committing --service-url updates to the env file."),
                _p("apply", ["--apply"], "boolean", default=False),
                _p("confirm", ["--confirm"], "boolean", default=False),
            ],
            output_format=_output(default="json", envelope_kind="om_envelope"),
            side_effects=_side_effects(
                mode="local_write",
                mutating=True,
                network_dependencies=["portfolio_management_service (when --enabled true preflight probes PM valuation evidence)"],
                default_write_behavior="preview_by_default",
                affects=["config.yaml", "config.<market>.json", "resolved/config.bot.json", "options-monitor.env (when --service-url is provided)"],
                preview_supported=True,
                apply_flags=["--apply", "--confirm", "--expected-source-sha256"],
                optimistic_lock="config_source_sha256",
                additional_guards=["expected_preview_sha256", "expected_env_sha256"],
            ),
            examples=["om holdings configure --config-yaml <config_yaml> --enabled false --json"],
        ),
    }

    run_actions = {
        "tick": _detail(
            command="om run tick",
            description="Run multi-account tick orchestration; --json emits invocation-bound three-stage execution_stages.",
            parameters=[
                _p("config", ["--config"], required=True),
                _p("accounts", ["--accounts"], "array[string]"),
                _p("symbols", ["--symbols"], "array[string]"),
                _p("market_config", ["--market-config"], enum=["auto", "hk", "us", "all"], default="auto"),
                _p("no_send", ["--no-send"], "boolean", default=False),
                _p("experience", ["--experience"], "boolean", default=False),
                _p("smoke", ["--smoke"], "boolean", default=False),
                _p("force", ["--force"], "boolean", default=False),
                _p("allow_stale_config", ["--allow-stale-config"], "boolean", default=False),
            ],
            output_format=_output(
                supported=["text", "json"],
                default="text",
                envelope_kind="om_envelope",
                response_fields=["schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"],
                exit_codes={"0": "completed", "1": "execution_or_delivery_failed", "2": "input_config_or_verification_error"},
            ),
            side_effects=_side_effects(
                mode="external_side_effect",
                mutating=True,
                network_dependencies=["opend_local_gateway", "notification_channel (scheduled runs only when not --no-send)"],
                default_write_behavior="writes_unless_dry_run",
                affects=["output_runs/<run_id>", "Daily Decision Briefs", "notification delivery (scheduled only)"],
                linkages=["Direct/manual runs do not auto-send ordinary Tick notifications; does not acquire cron job lock."],
                optimistic_lock="none",
                readback_commands=["om daily-brief latest --json", "om notify perception --run-id <run_id> --json"],
                write_contract_fields=[],
            ),
            examples=["om run tick --config config.us.json --no-send --json"],
        ),
        "tick-cron": _detail(
            command="om run tick-cron",
            description="Cron-safe tick wrapper with job lock, timeout, and invocation-bound three-stage execution_stages.",
            parameters=[
                _p("market", ["--market"], enum=["us", "hk"], required=True),
                _p("accounts", ["--accounts"], "array[string]"),
                _p("symbols", ["--symbols"], "array[string]"),
                _p("timeout_seconds", ["--timeout"], "integer", default=600),
                _p("config", ["--config"]),
                _p("lock_path", ["--lock-path"]),
                _p("dry_run_command", ["--dry-run-command"], "boolean", default=False),
                _p("no_send", ["--no-send"], "boolean", default=False),
                _p("force", ["--force"], "boolean", default=False),
                _p("allow_stale_config", ["--allow-stale-config"], "boolean", default=False),
            ],
            output_format=_output(
                supported=["text", "json"],
                default="text",
                envelope_kind="om_envelope",
                response_fields=["schema_version", "tool_name", "ok", "data", "warnings", "error", "meta", "execution_stages"],
                exit_codes={
                    "0": "completed_or_skipped_locked",
                    "1": "preflight_start_or_child_failed",
                    "2": "input_or_config_error",
                    "124": "child_timeout",
                    "other_nonzero": "child_exit_code_passthrough",
                },
            ),
            side_effects=_side_effects(
                mode="external_side_effect",
                mutating=True,
                network_dependencies=["opend_local_gateway", "notification_channel (when not --no-send)"],
                default_write_behavior="writes_unless_dry_run",
                affects=["lock_path", "output_runs/<wrapper_run_id>", "output_runs/<inner_run_id>", "Daily Decision Briefs"],
                linkages=["Acquires exclusive non-blocking file lock; child inherits parent runtime root and --no-local-env-file."],
                preview_supported=True,
                preview_flags=["--dry-run-command"],
                optimistic_lock="job_lock",
                readback_commands=["om daily-brief latest --json", "om notify perception --run-id <inner_run_id> --json"],
                write_contract_fields=[],
            ),
            examples=["om run tick-cron --market us --dry-run-command --json"],
        ),
    }

    incidents_actions = {
        "list": _detail(
            command="om incidents list",
            description="List deduplicated, redacted background runtime and reconciliation fault incidents with incremental v1 cursor pagination.",
            parameters=[
                _p("since", ["--since"], description="Opaque v1 incremental cursor from previous response data.next_cursor."),
                _p("limit", ["--limit"], "integer", default=100, description="Maximum incidents returned per page (1..500)."),
                _p("instance", ["--instance"], description="Optional explicit safe instance label override."),
                _p("config_key", ["--config-key"], enum=["us", "hk"], description="Optional market filter (us or hk)."),
                _p("config_path", ["--config-path", "--config"], description="Optional runtime config file path."),
                _p("db", ["--db"], description="Optional explicit option_positions.sqlite3 path."),
                _p("profile_path", ["--profile-path"], description="Optional service profile JSON path."),
                _p("runtime_root", ["--runtime-root"], description="Explicit runtime root directory."),
                _p("include_resolved", ["--include-resolved"], "boolean", default=False, description="Include resolved/recovered incidents alongside active faults."),
                _p("format", ["--format"], enum=["text", "json"], default="json"),
            ],
            output_format=_output(
                supported=["text", "json"],
                default="json",
                envelope_kind="om_envelope",
                exit_codes={
                    "0": "success",
                    "2": "invalid_cursor_input_or_config_error",
                },
            ),
            side_effects=_side_effects(
                mode="read_only",
                mutating=False,
                network_dependencies=[],
                linkages=["Strictly zero-write local inspection of persisted runtime, quality, and SQLite state."],
            ),
            examples=["om incidents list --json", "om incidents list --limit 50 --json"],
        ),
    }

    return {
        "healthcheck": {"kind": "single_command", "detail": healthcheck_detail},
        "doctor": {"kind": "single_command", "detail": doctor_detail},
        "status": {"kind": "single_command", "detail": status_detail},
        "runs": {"kind": "single_command", "detail": runs_detail},
        "logs": {"kind": "single_command", "detail": logs_detail},
        "incidents": {
            "kind": "resource_group",
            "description": "Read deduplicated, redacted runtime fault incidents with incremental cursor pagination.",
            "actions": incidents_actions,
        },
        "scan": {"kind": "single_command", "detail": scan_detail},
        "sell-put-cash": {"kind": "single_command", "detail": sell_put_cash_detail},
        "version": {
            "kind": "hybrid",
            "description": "Check remote released versions directly or manage local VERSION updates.",
            "direct_invocation": version_direct,
            "actions": {"update": version_update},
        },
        "scheduler": {
            "kind": "hybrid",
            "description": "Evaluate schedule decisions directly or query read-only scheduler status and deployment tasks.",
            "direct_invocation": scheduler_direct,
            "actions": {"status": scheduler_status, "tasks": scheduler_tasks},
        },
        "symbols": {"kind": "resource_group", "description": "Inspect, resolve, and manage monitored symbols in config.yaml.", "actions": symbols_actions},
        "candidates": {"kind": "resource_group", "description": "Query option candidates and explain candidate ranking or filtering.", "actions": candidates_actions},
        "receipts": {"kind": "resource_group", "description": "Read persisted trade, monitor, and scheduled notification receipts.", "actions": receipts_actions},
        "withdrawals": {"kind": "resource_group", "description": "Preview and apply withdrawal reserve corrections.", "actions": withdrawals_actions},
        "portfolio": {"kind": "resource_group", "description": "Read-only portfolio context, assignment scenarios, and Greeks stress grids.", "actions": portfolio_actions},
        "daily-brief": {"kind": "resource_group", "description": "Read persisted Daily Decision Briefs.", "actions": daily_brief_actions},
        "decision-history": {"kind": "resource_group", "description": "Query persisted decision history or import legacy history.", "actions": decision_history_actions},
        "notify": {"kind": "resource_group", "description": "Preview Daily Decision Brief notifications and read notification perception events.", "actions": notify_actions},
        "close-advice": {"kind": "resource_group", "description": "Read persisted Close Advice or configure scheduled Close Advice.", "actions": close_advice_actions},
        "channel": {"kind": "resource_group", "description": "Configure notification and inbound channel settings.", "actions": channel_actions},
        "holdings": {"kind": "resource_group", "description": "Configure optional Portfolio Exposure Holdings source.", "actions": holdings_actions},
        "position-advice": {"kind": "resource_group", "description": "Read persisted position advice or evaluate ad-hoc positions and roll candidates.", "actions": position_advice_actions},
        "option-positions": {"kind": "resource_group", "description": "Read option positions, trade events, assigned stock, and trade attribution, or resolve attribution conflicts in batch.", "actions": option_positions_actions},
        "option-performance": {"kind": "resource_group", "description": "Read option performance reports.", "actions": option_performance_actions},
        "wheel": {"kind": "resource_group", "description": "Manage Wheel lifecycle, branch, intent, linkage, and activation windows.", "actions": wheel_actions},
        "accounts": {"kind": "resource_group", "description": "Inspect and manage config.yaml account authority.", "actions": accounts_actions},
        "config": {"kind": "resource_group", "description": "Validate, build, explain, initialize, and edit configuration files.", "actions": config_actions},
        "quality": {"kind": "resource_group", "description": "Inspect OM runtime and data-quality status.", "actions": quality_actions},
        "bot": {"kind": "resource_group", "description": "Inspect Bot operation timelines and manage Bot model configuration.", "actions": bot_actions},
        "run": {"kind": "resource_group", "description": "Execute tick and cron-safe tick workflows with invocation-bound stage evidence.", "actions": run_actions},
    }


_REGISTRY = _build_registry()

_ALIASES = {
    "agent": "bot",
    "assistant": "bot",
}


def _read_local_version(repo_root: Path | None = None) -> str:
    base = (repo_root or repo_base()).resolve()
    version_path = base / "VERSION"
    try:
        value = version_path.read_text(encoding="utf-8").strip()
        if VERSION_RE.match(value):
            return value
    except OSError:
        pass
    return "0.0.0"


def _has_mutating_actions(entry: dict[str, Any]) -> bool:
    kind = entry["kind"]
    if kind == "single_command":
        return bool(entry["detail"]["side_effects"]["mutating"])
    if kind == "hybrid":
        direct_mut = bool(entry["direct_invocation"]["side_effects"]["mutating"])
        return direct_mut or any(bool(act["side_effects"]["mutating"]) for act in entry["actions"].values())
    return any(bool(act["side_effects"]["mutating"]) for act in entry["actions"].values())


def build_root_schema(*, repo_root: Path | None = None) -> dict[str, Any]:
    resources: dict[str, Any] = {}
    for name, entry in _REGISTRY.items():
        kind = entry["kind"]
        if kind == "single_command":
            detail = entry["detail"]
            resources[name] = {
                "kind": "single_command",
                "description": detail["description"],
                "actions": [],
                "has_direct_invocation": True,
                "has_mutating_actions": _has_mutating_actions(entry),
                "schema_command": f"om {name} --schema",
            }
        elif kind == "hybrid":
            resources[name] = {
                "kind": "hybrid",
                "description": entry["description"],
                "actions": list(entry["actions"].keys()),
                "has_direct_invocation": True,
                "has_mutating_actions": _has_mutating_actions(entry),
                "schema_command": f"om {name} --schema",
            }
        else:
            resources[name] = {
                "kind": "resource_group",
                "description": entry["description"],
                "actions": list(entry["actions"].keys()),
                "has_direct_invocation": False,
                "has_mutating_actions": _has_mutating_actions(entry),
                "schema_command": f"om {name} --schema",
            }
    return {
        "schema_version": SCHEMA_VERSION,
        "cli": "om",
        "version": _read_local_version(repo_root),
        "approval_model": APPROVAL_MODEL,
        "approval_note": APPROVAL_NOTE,
        "global_flags": deepcopy(GLOBAL_FLAGS),
        "resources": resources,
        "legacy_compat_entries": [],
        "excluded_internal_tools": ["project_context", "project_files"],
    }


def resolve_schema(tokens: list[str], *, repo_root: Path | None = None) -> dict[str, Any]:
    """Resolve top-level, resource-level, or action-level schema offline."""
    if not tokens:
        return build_root_schema(repo_root=repo_root)

    resource_raw = tokens[0]
    resource = _ALIASES.get(resource_raw, resource_raw)
    entry = _REGISTRY.get(resource)
    if entry is None:
        raise AgentToolError(
            code="UNKNOWN_COMMAND",
            message=f"unknown resource for --schema: {resource_raw}",
            details={"resource": resource_raw, "available_resources": sorted(_REGISTRY.keys())},
            hint="Run `om --schema` to list available resources.",
        )

    rest = tokens[1:]
    kind = entry["kind"]
    base_meta = {
        "schema_version": SCHEMA_VERSION,
        "cli": "om",
        "version": _read_local_version(repo_root),
        "approval_model": APPROVAL_MODEL,
        "approval_note": APPROVAL_NOTE,
        "resource": resource,
        "kind": kind,
    }

    if kind == "single_command":
        if rest:
            raise AgentToolError(
                code="UNKNOWN_COMMAND",
                message=f"resource '{resource}' does not accept subactions: {' '.join(rest)}",
                details={"resource": resource, "action": " ".join(rest)},
            )
        return {**base_meta, **deepcopy(entry["detail"])}

    if kind == "hybrid" and not rest:
        actions_summary = {
            act_name: {
                "command": act_detail["command"],
                "description": act_detail["description"],
                "mutating": bool(act_detail["side_effects"]["mutating"]),
                "mode": act_detail["side_effects"]["mode"],
                "schema_command": f"om {resource} {act_name} --schema",
            }
            for act_name, act_detail in entry["actions"].items()
        }
        return {
            **base_meta,
            "description": entry["description"],
            "direct_invocation": deepcopy(entry["direct_invocation"]),
            "actions": actions_summary,
        }

    if not rest:
        actions_summary = {
            act_name: {
                "command": act_detail["command"],
                "description": act_detail["description"],
                "mutating": bool(act_detail["side_effects"]["mutating"]),
                "mode": act_detail["side_effects"]["mode"],
                "schema_command": f"om {resource} {act_name} --schema",
            }
            for act_name, act_detail in entry["actions"].items()
        }
        return {
            **base_meta,
            "description": entry["description"],
            "actions": actions_summary,
        }

    action_key = " ".join(rest)
    actions = entry["actions"]
    if action_key in actions:
        return {**base_meta, "action": action_key, **deepcopy(actions[action_key])}

    # Support nested group listing (e.g. `om wheel activation --schema`, `om config symbol --schema`).
    prefix = action_key + " "
    nested = {
        k[len(prefix):]: v for k, v in actions.items() if k.startswith(prefix)
    }
    if nested:
        return {
            **base_meta,
            "action_group": action_key,
            "actions": {
                sub_name: {
                    "command": sub_detail["command"],
                    "description": sub_detail["description"],
                    "mutating": bool(sub_detail["side_effects"]["mutating"]),
                    "mode": sub_detail["side_effects"]["mode"],
                    "schema_command": f"om {resource} {action_key} {sub_name} --schema",
                }
                for sub_name, sub_detail in nested.items()
            },
        }

    raise AgentToolError(
        code="UNKNOWN_COMMAND",
        message=f"unknown action for '{resource}': {action_key}",
        details={"resource": resource, "action": action_key, "available_actions": sorted(actions.keys())},
        hint=f"Run `om {resource} --schema` to list available actions.",
    )


def handle_schema_request(argv: list[str], *, repo_root: Path | None = None) -> int:
    """Resolve and emit schema JSON strictly offline without touching .env or user_record."""
    tokens = extract_command_tokens(argv)
    try:
        payload = resolve_schema(tokens, repo_root=repo_root)
    except AgentToolError as err:
        return emit_error_json(err, tool_name="om.schema", exit_code=2)
    return emit_json(payload)


__all__ = [
    "APPROVAL_MODEL",
    "APPROVAL_NOTE",
    "GLOBAL_FLAGS",
    "SCHEMA_VERSION",
    "build_root_schema",
    "handle_schema_request",
    "resolve_schema",
]
