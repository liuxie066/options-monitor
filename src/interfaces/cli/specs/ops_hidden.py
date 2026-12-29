"""Lightweight declarative specifications for hidden ops/infra CLI groups (Batch 2).

None of these groups are exposed in public `--schema`; they compile directly to argparse parsers
so parser definitions stay single-source without importing heavy executors or altering hidden status.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    MutexGroupSpec,
    ParamSpec,
)


def _opend_upgrade_render_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec(
            "opend_upgrade_units",
            ("--opend-upgrade-unit",),
            dest="opend_upgrade_units",
            nargs="+",
            default=None,
            help="opt in to weekly updates for these exact OpenD systemd services",
        ),
        ParamSpec(
            "opend_upgrade_send_receipt",
            ("--opend-upgrade-send-receipt",),
            "boolean",
            action="store_true",
            parser_default=None,
            help="send the weekly receipt to OM's configured Feishu bot recipient",
        ),
    )


def get_service_spec() -> CommandGroupSpec:
    lifecycle_actions: list[ActionSpec] = []
    for action, help_text in (
        ("install", "preview or install services without starting them"),
        ("start", "preview or start this instance's services"),
        ("stop", "preview or stop this instance's services"),
    ):
        params: list[ParamSpec] = [
            ParamSpec("repo_root", ("--repo-root",), default=None),
            ParamSpec("runtime_root", ("--runtime-root",), default=None),
            ParamSpec("config_yaml", ("--config-yaml",), default=None),
            ParamSpec("env_file", ("--env-file",), default=None),
            ParamSpec("profile_path", ("--profile-path",), default=None),
            ParamSpec("target", ("--target",), enum=("systemd", "launchd"), default=None),
            ParamSpec("deploy_user", ("--deploy-user",), default=None, help="Linux: owner of the runtime; required when running as root"),
            ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="apply the exact previously reviewed preview"),
            ParamSpec("expected_preview_sha256", ("--expected-preview-sha256",), default=None),
        ]
        if action == "install":
            params.extend([
                ParamSpec("accounts", ("--accounts",), nargs="+", default=None),
                ParamSpec("markets", ("--markets",), nargs="+", enum=("us", "hk"), default=None),
                ParamSpec("include_opend", ("--include-opend",), "boolean", action="store_true"),
                *_opend_upgrade_render_params(),
                ParamSpec("include_feishu_ws", ("--include-feishu-ws",), "boolean", action="store_true"),
                ParamSpec("include_wechat_clawbot", ("--include-wechat-clawbot",), "boolean", action="store_true"),
                ParamSpec("channel_market", ("--channel-market",), enum=("us", "hk"), default=None),
            ])
        lifecycle_actions.append(
            ActionSpec(
                name=action,
                command=f"om service {action}",
                description=help_text,
                help=help_text,
                public=False,
                parameters=tuple(params),
            )
        )

    rotate_actions: list[ActionSpec] = []
    for action, help_text in (
        ("backup-rotation-preview", "preview retention for verified backup inventory"),
        ("backup-retire", "retire an exact confirmed backup rotation plan"),
    ):
        rparams: list[ParamSpec] = [
            ParamSpec(name.replace("-", "_"), (f"--{name}",), parser_type=Path, required=True)
            for name in ("inventory", "target", "mount")
        ]
        rparams.extend([
            ParamSpec("expected_device", ("--expected-device",), "integer", required=True),
            ParamSpec("max_verify_bytes", ("--max-verify-bytes",), "integer", required=True),
        ])
        if action == "backup-retire":
            rparams.extend([
                ParamSpec("receipt", ("--receipt",), parser_type=Path, required=True),
                ParamSpec("expected_plan_sha256", ("--expected-plan-sha256",), required=True),
                ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
            ])
        rotate_actions.append(
            ActionSpec(
                name=action,
                command=f"om service {action}",
                description=help_text,
                help=help_text,
                public=False,
                parameters=tuple(rparams),
            )
        )

    from domain.domain.secret_store_contract import DEFAULT_ENCRYPTED_STORE

    default_encrypted_store = str(DEFAULT_ENCRYPTED_STORE)
    return CommandGroupSpec(
        name="service",
        kind="resource_group",
        description="Render and inspect platform service definitions.",
        help="render and inspect platform service definitions",
        subparser_dest="service_command",
        public=False,
        actions=(
            *lifecycle_actions,
            ActionSpec(
                name="opend-upgrade",
                command="om service opend-upgrade",
                description="Check or upgrade selected OpenD systemd services.",
                help="check or upgrade selected OpenD systemd services",
                public=False,
                parameters=(
                    ParamSpec("unit", ("--unit",), nargs="+", required=True),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="apply during the Sunday maintenance window"),
                    ParamSpec("send_receipt", ("--send-receipt",), "boolean", action="store_true", help="send the receipt to OM's configured Feishu bot recipient"),
                ),
            ),
            ActionSpec(
                name="render",
                command="om service render",
                description="Render systemd or launchd service files.",
                help="render systemd or launchd service files",
                public=False,
                parameters=(
                    ParamSpec("target", ("--target",), enum=("systemd", "launchd"), required=True),
                    ParamSpec("repo_root", ("--repo-root",), default=None, help="repository path; defaults to this CLI's path, preserving symlinks"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("accounts", ("--accounts",), nargs="+", default=None),
                    ParamSpec("markets", ("--markets",), nargs="+", enum=("us", "hk"), default=None),
                    ParamSpec("config_us", ("--config-us",), default=None),
                    ParamSpec("config_hk", ("--config-hk",), default=None),
                    ParamSpec("config_yaml", ("--config-yaml",), required=True, help="YAML authoring source recorded in service.profile.json for update rebuilds"),
                    ParamSpec("env_file", ("--env-file",), default=None, help="service env-file path for ordinary settings; secret entries require the explicit env compatibility backend"),
                    ParamSpec("deploy_user", ("--deploy-user",), default=None, help="systemd User= identity; also accepted from OM_DEPLOY_USER/DEPLOY_USER"),
                    ParamSpec("deploy_home", ("--deploy-home",), default=None, help="systemd HOME environment; defaults to /home/<deploy-user>"),
                    ParamSpec("timeout_seconds", ("--timeout",), "integer", dest="timeout_seconds", default=600),
                    ParamSpec("include_auto_upgrade", ("--include-auto-upgrade",), "boolean", action="store_true", help="render an opt-in daily auto-upgrade service/timer"),
                    ParamSpec("include_opend", ("--include-opend",), "boolean", action="store_true", help="render the long-running Futu OpenD gateway service"),
                    *_opend_upgrade_render_params(),
                    ParamSpec("opend_root", ("--opend-root",), default=None, help="Futu OpenD installation/current directory"),
                    ParamSpec("opend_executable", ("--opend-executable",), default=None, help="Futu OpenD executable name or absolute path"),
                    ParamSpec("include_feishu_ws", ("--include-feishu-ws",), "boolean", action="store_true", help="render the long-running Feishu long-connection inbound service"),
                    ParamSpec("feishu_ws_config_key", ("--feishu-ws-config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("include_wechat_clawbot", ("--include-wechat-clawbot",), "boolean", action="store_true", help="render the long-running WeChat ClawBot inbound polling service"),
                    ParamSpec("wechat_clawbot_config_key", ("--wechat-clawbot-config-key",), enum=("us", "hk"), default=None),
                    ParamSpec("wechat_clawbot_label", ("--wechat-clawbot-label",), default=None),
                    ParamSpec("wechat_clawbot_allowed_senders", ("--wechat-clawbot-allowed-senders",), default=None, help="comma-separated WeChat inbound allowlist, e.g. wechat:<from_user_id>"),
                    ParamSpec("include_quality_monitoring", ("--include-quality-monitoring",), "boolean", action="store_true", help="render opt-in systemd quality API, refresh, recheck, and day-end reconciliation units"),
                    ParamSpec("include_feishu_agent_credential", ("--include-feishu-agent-credential",), "boolean", action="store_true", help="render the deprecated encrypted Feishu env materializer during migration only"),
                    ParamSpec("include_secret_credentials", ("--include-secret-credentials",), "boolean", action="store_true", help="render per-unit systemd credential drop-ins using the selected delivery mode"),
                    ParamSpec("secret_credential_delivery", ("--secret-credential-delivery",), default="load-credential-encrypted", enum=("load-credential-encrypted", "runtime-files"), help="credential injection mode: native systemd encrypted credentials or an explicit Incus-compatible tmpfs runtime-file materializer"),
                    ParamSpec("secret_credential_store_root", ("--secret-credential-store-root",), default=default_encrypted_store, help="encrypted systemd credential store root"),
                    ParamSpec("output_dir", ("--output-dir",), default=None, help="write rendered files under this directory"),
                    ParamSpec("no_content", ("--no-content",), "boolean", action="store_true", help="omit file contents from JSON output"),
                ),
            ),
            ActionSpec(
                name="preflight",
                command="om service preflight",
                description="Check Linux runtime root before installing/running services.",
                help="check Linux runtime root before installing/running services",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("accounts", ("--accounts",), nargs="+", default=None),
                    ParamSpec("config_us", ("--config-us",), default=None),
                    ParamSpec("config_hk", ("--config-hk",), default=None),
                    ParamSpec("env_file", ("--env-file",), default=None),
                ),
            ),
            ActionSpec(
                name="status",
                command="om service status",
                description="Summarize a rendered service profile.",
                help="summarize a rendered service profile",
                public=False,
                parameters=(
                    ParamSpec("profile_path", ("--profile-path",), required=True),
                    ParamSpec("include_service_status", ("--include-service-status",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="drift",
                command="om service drift",
                description="Compare expected service units with profile and installed units.",
                help="compare expected service units with profile and installed units",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("profile_path", ("--profile-path",), default=None),
                    ParamSpec("output", ("--output",), default=None, help="write the complete drift details as private JSON"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="write missing/changed units and profile, then reload affected timers"),
                    ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
                    ParamSpec("preserve_activation_state", ("--preserve-activation-state",), "boolean", action="store_true", help="preserve pre-existing inactive, disabled, or masked systemd timers"),
                ),
            ),
            ActionSpec(
                name="credentials-migrate",
                command="om service credentials-migrate",
                description="Migrate deprecated shared secret env delivery to per-unit systemd credentials.",
                help="migrate deprecated shared secret env delivery to per-unit systemd credentials",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("profile_path", ("--profile-path",), default=None),
                    ParamSpec("secret_credential_delivery", ("--secret-credential-delivery",), required=True, enum=("load-credential-encrypted", "runtime-files"), help="explicit target delivery; use runtime-files for restricted Incus/LXC"),
                    ParamSpec("secret_credential_store_root", ("--secret-credential-store-root",), default=None, help="override the encrypted credential store root recorded by the profile"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="validate credentials, reconcile units, restart active consumers, and retire legacy runtime files"),
                    ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
                ),
            ),
            ActionSpec(
                name="backup-layout",
                command="om service backup-layout",
                description="Show canonical backup paths without writing.",
                help="show canonical backup paths without writing",
                public=False,
                parameters=(
                    ParamSpec("series", ("--series",), required=True),
                    ParamSpec("purpose", ("--purpose",), enum=("full", "pre-upgrade"), default="full"),
                    ParamSpec("timestamp", ("--timestamp",), default=None),
                    ParamSpec("restored_at", ("--restored-at",), default=None),
                    ParamSpec("retired_at", ("--retired-at",), default=None),
                    ParamSpec("plan_sha256", ("--plan-sha256",), default=None),
                ),
            ),
            ActionSpec(
                name="backup",
                command="om service backup",
                description="Publish an encrypted backup from stopped input.",
                help="publish an encrypted backup from stopped input",
                public=False,
                parameters=(
                    *(ParamSpec(n.replace("-", "_"), (f"--{n}",), parser_type=Path, required=True)
                      for n in ("source", "file-list", "staging-root", "target", "mount", "recipient-cert", "receipt")),
                    ParamSpec("filename", ("--filename",), required=True),
                    ParamSpec("expected_device", ("--expected-device",), "integer", required=True),
                    ParamSpec("writers_stopped", ("--writers-stopped",), "boolean", action="store_true"),
                    ParamSpec("max_bytes", ("--max-bytes",), "integer", required=True),
                    ParamSpec("timeout", ("--timeout",), "number", required=True),
                ),
            ),
            ActionSpec(
                name="restore-backup",
                command="om service restore-backup",
                description="Verify an encrypted backup in a new directory.",
                help="verify an encrypted backup in a new directory",
                public=False,
                parameters=(
                    *(ParamSpec(n.replace("-", "_"), (f"--{n}",), parser_type=Path, required=True)
                      for n in ("package", "receipt", "verification-receipt", "destination", "private-key")),
                    ParamSpec("max_files", ("--max-files",), "integer", required=True),
                    ParamSpec("max_ciphertext_bytes", ("--max-ciphertext-bytes",), "integer", required=True),
                    ParamSpec("max_bytes", ("--max-bytes",), "integer", required=True),
                    ParamSpec("timeout", ("--timeout",), "number", required=True),
                ),
            ),
            *rotate_actions,
            ActionSpec(
                name="cleanup",
                command="om service cleanup",
                description="Dry-run or clean old releases and selected caches.",
                help="dry-run or clean old releases and selected caches",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("releases_root", ("--releases-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("keep_releases", ("--keep-releases",), "integer", default=2),
                    ParamSpec("include_apt_cache", ("--include-apt-cache",), "boolean", action="store_true"),
                    ParamSpec("journal_vacuum_size", ("--journal-vacuum-size",), default=None),
                    ParamSpec("cleanup_downloads", ("--cleanup-downloads",), "boolean", action="store_true"),
                    ParamSpec("cleanup_pip_cache", ("--cleanup-pip-cache",), "boolean", action="store_true"),
                    ParamSpec("cleanup_output_runs", ("--cleanup-output-runs",), "boolean", action="store_true"),
                    ParamSpec("output_runs_keep_days", ("--output-runs-keep-days",), "integer", default=14),
                    ParamSpec("output_runs_keep_count", ("--output-runs-keep-count",), "integer", default=200),
                    ParamSpec("cleanup_runtime_logs", ("--cleanup-runtime-logs",), "boolean", action="store_true"),
                    ParamSpec("runtime_logs_keep_days", ("--runtime-logs-keep-days",), "integer", default=14),
                    ParamSpec("expected_output_runs_plan_sha256", ("--expected-output-runs-plan-sha256",), default=None),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="delete planned paths; without this the command is a dry run"),
                    ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
                ),
            ),
        ),
    )


def get_update_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="update",
        kind="resource_group",
        description="Check, apply, or roll back released versions.",
        help="check, apply, or roll back released versions",
        subparser_dest="update_command",
        public=False,
        actions=(
            ActionSpec(
                name="check",
                command="om update check",
                description="Check whether a newer released version is available.",
                help="check whether a newer released version is available",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("cache_root", ("--cache-root",), default=None),
                    ParamSpec("remote_name", ("--remote-name",), default="origin"),
                ),
            ),
            ActionSpec(
                name="verify",
                command="om update verify",
                description="Compact read-only release/runtime verification.",
                help="compact read-only release/runtime verification",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("cache_root", ("--cache-root",), default=None),
                    ParamSpec("remote_name", ("--remote-name",), default="origin"),
                    ParamSpec("no_check_latest", ("--no-check-latest",), "boolean", action="store_true", help="skip git tag/latest-version lookup for a faster local runtime verification"),
                ),
            ),
            ActionSpec(
                name="apply",
                command="om update apply",
                description="Upgrade a current symlink to a released version.",
                help="upgrade a current symlink to a released version",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("releases_root", ("--releases-root",), default=None),
                    ParamSpec("cache_root", ("--cache-root",), default=None),
                    ParamSpec("target_version", ("--target-version",), default=None),
                    ParamSpec("plugin_asset_dir", ("--plugin-asset-dir",), default=None, help="read official managed plugin catalog and wheels from a local directory"),
                    ParamSpec("remote_name", ("--remote-name",), default="origin"),
                    ParamSpec("auto", ("--auto",), "boolean", action="store_true"),
                    ParamSpec("allow_major", ("--allow-major",), "boolean", action="store_true"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="apply upgrade; without this the command is a dry run"),
                    ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
                    ParamSpec("no_restart_services", ("--no-restart-services",), "boolean", action="store_true", help="skip long-running service restart and health checks; timer drift is still repaired unless --preserve-activation-state is set"),
                    ParamSpec("preserve_activation_state", ("--preserve-activation-state",), "boolean", action="store_true", help="preserve pre-existing inactive, disabled, or masked systemd timers during service reconcile"),
                    ParamSpec("cleanup_after_upgrade", ("--cleanup-after-upgrade",), "boolean", action="store_true", default=True, help="clean old releases after a fully successful confirmed upgrade"),
                    ParamSpec("cleanup_keep_releases", ("--cleanup-keep-releases",), "integer", default=2),
                ),
            ),
            ActionSpec(
                name="rollback",
                command="om update rollback",
                description="Switch current symlink back to a prior released version.",
                help="switch current symlink back to a prior released version",
                public=False,
                parameters=(
                    ParamSpec("repo_root", ("--repo-root",), default=None),
                    ParamSpec("runtime_root", ("--runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("releases_root", ("--releases-root",), default=None),
                    ParamSpec("to_version", ("--to-version",), default=None),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="apply rollback; without this the command is a dry run"),
                    ParamSpec("yes", ("--yes",), "boolean", action="store_true", help="non-interactive confirmation; emits an audit_id"),
                    ParamSpec("no_restart_services", ("--no-restart-services",), "boolean", action="store_true", help="skip long-running service restart and health checks; timer drift is still repaired unless --preserve-activation-state is set"),
                    ParamSpec("preserve_activation_state", ("--preserve-activation-state",), "boolean", action="store_true", help="preserve pre-existing inactive, disabled, or masked systemd timers during service reconcile"),
                ),
            ),
        ),
    )


def get_secrets_spec() -> CommandGroupSpec:
    from domain.domain.secret_store_contract import (
        DEFAULT_ENCRYPTED_STORE,
        SUPPORTED_SECRET_BACKENDS,
    )

    default_store = str(DEFAULT_ENCRYPTED_STORE)
    return CommandGroupSpec(
        name="secrets",
        kind="resource_group",
        description="Inspect and provision logical credentials without printing values.",
        help="inspect and provision logical credentials without printing values",
        subparser_dest="store_action",
        public=False,
        actions=(
            ActionSpec(
                name="status",
                command="om secrets status",
                description="Show redacted credential readiness.",
                help="show redacted credential readiness",
                public=False,
                parameters=(
                    ParamSpec("logical_names", ("logical_names",), nargs="*"),
                    ParamSpec("backend", ("--backend",), enum=SUPPORTED_SECRET_BACKENDS, default=None),
                    ParamSpec("store_root", ("--store-root",), default=default_store),
                    ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
                ),
            ),
            *(
                ActionSpec(
                    name=name,
                    command=f"om secrets {name}",
                    description=f"{name} one credential using a hidden terminal prompt.",
                    help=f"{name} one credential using a hidden terminal prompt",
                    public=False,
                    parameters=(
                        ParamSpec("logical_name", ("logical_name",), required=True),
                        ParamSpec("backend", ("--backend",), enum=("auto", "keychain", "systemd"), default=None),
                        ParamSpec("store_root", ("--store-root",), default=default_store),
                    ),
                )
                for name in ("set", "rotate")
            ),
            ActionSpec(
                name="delete",
                command="om secrets delete",
                description="Delete one credential without displaying it.",
                help="delete one credential without displaying it",
                public=False,
                parameters=(
                    ParamSpec("logical_name", ("logical_name",), required=True),
                    ParamSpec("backend", ("--backend",), enum=("auto", "keychain", "systemd"), default=None),
                    ParamSpec("store_root", ("--store-root",), default=default_store),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                ),
            ),
        ),
    )


def get_multiplier_cache_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="multiplier-cache",
        kind="resource_group",
        description="Inspect or seed the shared multiplier cache.",
        help="inspect or seed the shared multiplier cache",
        subparser_dest="multiplier_cache_command",
        public=False,
        actions=(
            ActionSpec(
                name="seed",
                command="om multiplier-cache seed",
                description="Seed a symbol multiplier into runtime cache; dry-run by default.",
                help="seed a symbol multiplier into runtime cache; dry-run by default",
                public=False,
                parameters=(
                    ParamSpec("symbol", ("--symbol",), required=True),
                    ParamSpec("multiplier", ("--multiplier",), "integer", required=True),
                    ParamSpec("source", ("--source",), default="manual_seed"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("config_path", ("--config-path",), default=None),
                    ParamSpec("cache", ("--cache",), default=None),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true"),
                ),
            ),
        ),
    )


def symbol_policy_params() -> tuple[ParamSpec, ...]:
    return (
        ParamSpec("symbol_strategy", ("--symbol-strategy",), action="append", metavar="SYMBOL=csp|cc|both", default=None, help="strategy for one monitored symbol; repeat for each symbol"),
        ParamSpec("csp_min_strike", ("--csp-min-strike",), action="append", metavar="SYMBOL=PRICE", default=None, help="optional CSP lower strike bound"),
        ParamSpec("csp_max_strike", ("--csp-max-strike",), action="append", metavar="SYMBOL=PRICE", default=None, help="required for each CSP symbol"),
        ParamSpec("cc_min_strike", ("--cc-min-strike",), action="append", metavar="SYMBOL=PRICE", default=None, help="required for each CC symbol"),
        ParamSpec("cc_max_strike", ("--cc-max-strike",), action="append", metavar="SYMBOL=PRICE", default=None, help="optional CC upper strike bound"),
    )


def get_setup_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="setup",
        kind="resource_group",
        description="Install-time checks and first-run setup helpers.",
        help="install-time checks and first-run setup helpers",
        subparser_dest="setup_command",
        public=False,
        actions=(
            ActionSpec(
                name="check",
                command="om setup check",
                description="Run read-only first-run setup diagnostics.",
                help="run read-only first-run setup diagnostics",
                public=False,
                parameters=(
                    ParamSpec("market", ("--market",), action="append", enum=("us", "hk", "all"), default=None),
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                    ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
                ),
            ),
            ActionSpec(
                name="init",
                command="om setup init",
                description="Preview and confirm first-run configuration.",
                help="preview and confirm first-run configuration",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("output_dir", ("--output-dir",), default=None, help="config and runtime output directory"),
                    ParamSpec("market", ("--market",), action="append", enum=("us", "hk", "all"), default=None),
                    ParamSpec("account_label", ("--account-label",), default=None, help="required user-chosen account label; no default"),
                    ParamSpec("futu_acc_id", ("--futu-acc-id",), default=None),
                    ParamSpec("futu_host", ("--futu-host",), default="127.0.0.1"),
                    ParamSpec("futu_port", ("--futu-port",), "integer", default=11111),
                    ParamSpec("trd_env", ("--trd-env",), enum=("REAL", "SIMULATE"), default=None),
                    ParamSpec("us_symbols", ("--us-symbol",), action="append", dest="us_symbols", default=None, help="monitored US symbol; repeat for multiple symbols"),
                    ParamSpec("hk_symbols", ("--hk-symbol",), action="append", dest="hk_symbols", default=None, help="monitored HK symbol; repeat for multiple symbols"),
                    *symbol_policy_params(),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", mutex_group="mode", help="preview only; never write"),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", mutex_group="mode", help="write after preview without a terminal prompt"),
                ),
            ),
        ),
    )


def get_settings_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="settings",
        kind="resource_group",
        description="Inspect effective environment-backed settings.",
        help="inspect effective environment-backed settings",
        subparser_dest="settings_command",
        public=False,
        actions=(
            ActionSpec(
                name="inspect",
                command="om settings inspect",
                description="Show redacted effective settings and sources.",
                help="show redacted effective settings and sources",
                public=False,
                parameters=(
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="doctor",
                command="om settings doctor",
                description="Diagnose env-file, Feishu Bot, and write-gate settings.",
                help="diagnose env-file, Feishu Bot, and write-gate settings",
                public=False,
                parameters=(
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                    ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
                ),
            ),
            ActionSpec(
                name="explain",
                command="om settings explain",
                description="Explain one effective setting source.",
                help="explain one effective setting source",
                public=False,
                parameters=(
                    ParamSpec("key", ("--key",), required=True),
                    ParamSpec("env_file", ("--env-file",), default=None),
                    ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ),
            ),
        ),
    )


def get_research_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="research",
        kind="resource_group",
        description="Collect and archive Research evidence.",
        help="collect and archive Research evidence",
        subparser_dest="research_command",
        nested_subparser_dests={"archive": "archive_command"},
        nested_helps={"archive": "mirror remote Research evidence locally"},
        public=False,
        actions=(
            ActionSpec(
                name="collect",
                command="om research collect",
                description="Collect redacted evidence bundle.",
                help="collect redacted evidence bundle",
                public=False,
                parameters=(
                    ParamSpec("scope", ("--scope",), default="full", enum=("ledger", "candidate", "quality", "full")),
                    ParamSpec("config_key", ("--config-key",), default=None, enum=("us", "hk")),
                    ParamSpec("config_path", ("--config-path",), default=None),
                    ParamSpec("accounts", ("--accounts",), nargs="*", default=None),
                    ParamSpec("profile_path", ("--profile-path",), default=None),
                    ParamSpec("report_dir", ("--report-dir",), default=None),
                    ParamSpec("state_dir", ("--state-dir",), default=None),
                    ParamSpec("shared_state_dir", ("--shared-state-dir",), default=None),
                    ParamSpec("accounts_root", ("--accounts-root",), default=None),
                    ParamSpec("runs_root", ("--runs-root",), default=None),
                    ParamSpec("run_id", ("--run-id",), default=None),
                    ParamSpec("run_dir", ("--run-dir",), default=None),
                    ParamSpec("runs_limit", ("--runs-limit",), "integer", default=None),
                    ParamSpec("tail_limit", ("--tail-limit",), "integer", default=None),
                    ParamSpec("max_run_age_minutes", ("--max-run-age-minutes",), "integer", default=None),
                    ParamSpec("max_notification_chars", ("--max-notification-chars",), "integer", default=None),
                    ParamSpec("output", ("--output",), default="handoff", enum=("handoff", "json", "both", "markdown", "md")),
                    ParamSpec("scheduler_evidence_json", ("--scheduler-evidence-json",), default=None),
                    ParamSpec("scheduler_evidence_file", ("--scheduler-evidence-file",), default=None),
                    ParamSpec("trace_paths", ("--trace-path",), action="append", dest="trace_paths", default=None),
                    ParamSpec("candidate_report_dir", ("--candidate-report-dir",), default=None),
                    ParamSpec("ranking_limit", ("--ranking-limit",), "integer", default=None, help="top candidate rows per report included in ranking evidence"),
                    ParamSpec("include_healthcheck", ("--include-healthcheck",), "boolean", action="store_true"),
                    ParamSpec("data_config", ("--data-config",), default=None),
                    ParamSpec("timeout_sec", ("--timeout-sec",), "integer", default=None),
                    ParamSpec("output_dir", ("--output-dir",), default=None),
                    ParamSpec("current_dir", ("--current-dir",), default=None),
                    ParamSpec("write_outputs", ("--write-outputs",), "boolean", action="store_true"),
                    ParamSpec("no_write_outputs", ("--no-write-outputs",), "boolean", action="store_true"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="storage-baseline",
                command="om research storage-baseline",
                description="Collect a payload-free read-only runtime storage and capacity baseline.",
                help="collect a payload-free read-only runtime storage and capacity baseline",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                    ParamSpec("ledger_sqlite", ("--ledger-sqlite",), default=None),
                    ParamSpec("history_reports", ("--history-report",), dest="history_reports", action="append", default=None, help="prior compatible storage baseline JSON; repeat in chronological order"),
                    ParamSpec("output", ("--output",), default=None),
                    ParamSpec("allow_external_ledger", ("--allow-external-ledger",), "boolean", action="store_true"),
                    ParamSpec("overwrite", ("--overwrite",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="storage-gc-preview",
                command="om research storage-gc-preview",
                description="Preview reachable and orphaned canonical scan blobs without deleting.",
                help="preview reachable and orphaned canonical scan blobs without deleting",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                    ParamSpec("retired_only", ("--retired-only",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="storage-gc-retire",
                command="om research storage-gc-retire",
                description="Retire exact unreferenced blobs on a stopped runtime.",
                help="retire exact unreferenced blobs on a stopped runtime",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                    ParamSpec("expected_plan_sha256", ("--expected-plan-sha256",), required=True),
                    ParamSpec("receipt", ("--receipt",), parser_type=Path, required=True),
                    ParamSpec("max_candidates", ("--max-candidates",), "integer", required=True),
                    ParamSpec("writers_stopped", ("--writers-stopped",), "boolean", action="store_true"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="storage-cleanup-preview",
                command="om research storage-cleanup-preview",
                description="Preview gated historical cleanup without moving or deleting data.",
                help="preview gated historical cleanup without moving or deleting data",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), required=True),
                    ParamSpec("ledger_sqlite", ("--ledger-sqlite",), default=None),
                    ParamSpec("lifecycle_inventory", ("--lifecycle-inventory",), required=True),
                    ParamSpec("quality_cutover_evidence", ("--quality-cutover-evidence",), default=None),
                    ParamSpec("backup_proof", ("--backup-proof",), default=None),
                    ParamSpec("history_reports", ("--history-report",), dest="history_reports", action="append", default=None),
                    ParamSpec("allow_external_ledger", ("--allow-external-ledger",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="handoff",
                command="om research handoff",
                description="Render handoff from a collected bundle.",
                help="render handoff from a collected bundle",
                public=False,
                parameters=(ParamSpec("bundle", ("--bundle",), required=True),),
            ),
            ActionSpec(
                name="archive inventory",
                command="om research archive inventory",
                description="Inspect the local remote-evidence archive.",
                help="inspect the local remote-evidence archive",
                public=False,
                parameters=(
                    ParamSpec("remote", ("--remote",), default="prod"),
                    ParamSpec("archive_root", ("--archive-root",), default=None),
                ),
            ),
            ActionSpec(
                name="archive pull",
                command="om research archive pull",
                description="Dry-run or rsync remote runtime evidence into local archive.",
                help="dry-run or rsync remote runtime evidence into local archive",
                public=False,
                parameters=(
                    ParamSpec("remote", ("--remote",), default="prod"),
                    ParamSpec("archive_root", ("--archive-root",), default=None),
                    ParamSpec("source_root", ("--source-root",), default=None, help="local or mounted runtime root; mutually exclusive with --ssh-target"),
                    ParamSpec("ssh_target", ("--ssh-target",), default=None, help="ssh target such as deploy@host"),
                    ParamSpec("remote_runtime_root", ("--remote-runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("since_days", ("--since-days",), "integer", default=None),
                    ParamSpec("run_ids", ("--run-id",), dest="run_ids", action="append", default=None),
                    ParamSpec("no_logs", ("--no-logs",), "boolean", action="store_true"),
                    ParamSpec("rsync_path", ("--rsync-path",), default="rsync"),
                    ParamSpec("ssh_compression", ("--ssh-compression",), "boolean", action="store_true", help="bounded SSH transport compression; archive bytes unchanged"),
                    ParamSpec("no_fixed_shared", ("--no-fixed-shared",), "boolean", action="store_true", help="bounded mode: selected runs and referenced blobs only"),
                    ParamSpec("existing_archive_root", ("--existing-archive-root",), default=None, help="read-only prior batch to reverify; never updated"),
                    ParamSpec("expected_source_host", ("--expected-source-host",), default=None, help="required host identity for bounded SSH source"),
                    ParamSpec("limits_file", ("--limits-file",), default=None, help="explicit local bounded batch budget; requires new root, no logs and run IDs"),
                    ParamSpec("write", ("--write",), "boolean", action="store_true", help="execute rsync and write local sync/verify manifests"),
                ),
            ),
            ActionSpec(
                name="archive layout",
                command="om research archive layout",
                description="Show a canonical archive path without writing.",
                help="show a canonical archive path without writing",
                public=False,
                parameters=(
                    ParamSpec("kind", ("--kind",), enum=("research", "incidents", "maintenance"), required=True),
                    ParamSpec("when", ("--when",), required=True),
                    ParamSpec("batch_id", ("--batch-id",), required=True),
                    ParamSpec("market", ("--market",), default=None),
                    ParamSpec("dataset", ("--dataset",), default=None),
                ),
            ),
            ActionSpec(
                name="archive verify",
                command="om research archive verify",
                description="Check local archive structure without changing source verification evidence.",
                help="check local archive structure without changing source verification evidence",
                public=False,
                parameters=(
                    ParamSpec("remote", ("--remote",), default="prod"),
                    ParamSpec("archive_root", ("--archive-root",), default=None),
                ),
            ),
            ActionSpec(
                name="archive prune-remote",
                command="om research archive prune-remote",
                description="Guarded remote output-run cleanup after local archive verification.",
                help="guarded remote output-run cleanup after local archive verification",
                public=False,
                parameters=(
                    ParamSpec("remote", ("--remote",), default="prod"),
                    ParamSpec("archive_root", ("--archive-root",), default=None),
                    ParamSpec("ssh_target", ("--ssh-target",), required=True),
                    ParamSpec("remote_repo_root", ("--remote-repo-root",), default="/opt/options-monitor/current"),
                    ParamSpec("remote_runtime_root", ("--remote-runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("keep_days", ("--keep-days",), "integer", default=3),
                    ParamSpec("keep_count", ("--keep-count",), "integer", default=30),
                    ParamSpec("no_logs", ("--no-logs",), "boolean", action="store_true"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="archive restore-batch",
                command="om research archive restore-batch",
                description="Independently restore a bounded archive into a new local root.",
                help="independently restore a bounded archive into a new local root",
                public=False,
                parameters=(
                    ParamSpec("archive_root", ("--archive-root",), required=True),
                    ParamSpec("restore_root", ("--restore-root",), required=True),
                    ParamSpec("limits_file", ("--limits-file",), required=True),
                ),
            ),
            ActionSpec(
                name="archive retire-batch",
                command="om research archive retire-batch",
                description="Preview exact bounded archive runs after independent restore.",
                help="preview exact bounded archive runs after independent restore",
                public=False,
                parameters=(
                    ParamSpec("archive_root", ("--archive-root",), required=True),
                    ParamSpec("restore_root", ("--restore-root",), required=True),
                    ParamSpec("limits_file", ("--limits-file",), required=True),
                    ParamSpec("source_root", ("--source-root",), default=None),
                    ParamSpec("ssh_target", ("--ssh-target",), default=None),
                    ParamSpec("source_repo_root", ("--source-repo-root",), default=None),
                    ParamSpec("remote_runtime_root", ("--remote-runtime-root",), default="/var/lib/options-monitor"),
                    ParamSpec("expected_plan_sha256", ("--expected-plan-sha256",), default=None),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                    ParamSpec("reference_check_sudo", ("--reference-check-sudo",), "boolean", action="store_true", help="explicit Linux-only sudo metadata observer; never automatic"),
                ),
            ),
        ),
    )


def get_report_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="report",
        kind="resource_group",
        description="报告中心：列出报告、手动运行、查看历史与调度描述",
        help="报告中心：列出报告、手动运行、查看历史与调度描述",
        subparser_dest="report_command",
        public=False,
        actions=(
            ActionSpec(
                name="list",
                command="om report list",
                description="列出报告类型、频率、开关状态与上次运行",
                help="列出报告类型、频率、开关状态与上次运行",
                public=False,
                parameters=(
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("configs_root", ("--configs-root",), default=None, help="显式使用本地 user.*.json；默认读取 runtime config"),
                    ParamSpec("json", ("--json",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="run",
                command="om report run",
                description="手动运行一次报告",
                help="手动运行一次报告",
                public=False,
                parameters=(
                    ParamSpec("report_id", ("report_id",), required=True),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", help="只生成并打印，不写运行目录或历史"),
                    ParamSpec("no_deliver", ("--no-deliver",), "boolean", action="store_true", help="只生成本地报告，不投递到外部渠道"),
                    ParamSpec("no_analysis", ("--no-analysis",), "boolean", action="store_true", help="跳过周报 AI 分析，仅生成确定性主报告"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("configs_root", ("--configs-root",), default=None, help="显式使用本地 user.*.json；默认读取 runtime config"),
                    ParamSpec("prices_file", ("--prices-file",), default=None, help="显式 JSON 价格文件；默认读取 output_runs 最近成功扫描的冻结行情"),
                    ParamSpec("candidate_evidence_file", ("--candidate-evidence-file",), default=None, help="本期候选拒绝证据投影；默认读取 runtime 封存快照"),
                    ParamSpec("trigger", ("--trigger",), enum=("manual", "schedule"), default="manual", help=argparse.SUPPRESS),
                    ParamSpec("json", ("--json",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="history",
                command="om report history",
                description="查看报告最近 N 次运行",
                help="查看报告最近 N 次运行",
                public=False,
                parameters=(
                    ParamSpec("report_id", ("report_id",), required=True),
                    ParamSpec("limit", ("--limit",), "integer", default=10),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("json", ("--json",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="show",
                command="om report show",
                description="查看某次运行与产物",
                help="查看某次运行与产物",
                public=False,
                parameters=(
                    ParamSpec("report_id", ("report_id",), required=True),
                    ParamSpec("run_id", ("run_id",), required=True),
                    ParamSpec("artifact", ("--artifact",), default=None, help="产物文件名；默认正文或原始数据"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("json", ("--json",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="schedule",
                command="om report schedule",
                description="导出报告调度描述，供 plist 生成或人工核对",
                help="导出报告调度描述，供 plist 生成或人工核对",
                public=False,
                parameters=(
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                ),
            ),
        ),
    )


def get_analysis_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="analysis",
        kind="resource_group",
        description="沙箱 AI 分析入口（周报分析）",
        help="沙箱 AI 分析入口（周报分析）",
        subparser_dest="analysis_command",
        public=False,
        actions=(
            ActionSpec(
                name="weekly",
                command="om analysis weekly",
                description="基于 config_review 周报产物运行 Mode B AI 分析",
                help="基于 config_review 周报产物运行 Mode B AI 分析",
                public=False,
                parameters=(
                    ParamSpec("run_id", ("--run-id",), default=None, help="指定 config_review 的 run_id；默认使用最近一次成功运行"),
                    ParamSpec("runtime_root", ("--runtime-root",), default=None),
                    ParamSpec("market", ("--market",), action="append", enum=("US", "HK", "us", "hk"), default=None, help="限定分析市场，可重复传入"),
                    ParamSpec("account", ("--account",), action="append", default=None, help="限定真实账户名，可重复传入"),
                    ParamSpec("model", ("--model",), default=None, help="覆盖模型 ID（默认 deepseek-chat）"),
                    ParamSpec("require_delivered", ("--require-delivered",), "boolean", action="store_true", help="要求源周报已送达后才允许分析"),
                    ParamSpec("no_analysis", ("--no-analysis",), "boolean", action="store_true", help="显式关闭并跳过本次分析"),
                    ParamSpec("no_save", ("--no-save",), "boolean", action="store_true", help="不写入 <run_dir>/analysis/ 产物文件"),
                    ParamSpec("json", ("--json",), "boolean", action="store_true"),
                ),
            ),
        ),
    )


def get_plugins_spec(plugin_names: tuple[str, ...] = ()) -> CommandGroupSpec:
    if not plugin_names:
        from src.application.plugin_runtime import external_plugin_ids

        plugin_names = external_plugin_ids()
    choices = plugin_names
    return CommandGroupSpec(
        name="plugins",
        kind="resource_group",
        description="官方插件与内置能力：list 查看内置与外置状态；install/uninstall 仅适用于外置插件（行情至少一个，券商可不安装）",
        help="官方插件与内置能力：list 查看内置与外置状态；install/uninstall 仅适用于外置插件（行情至少一个，券商可不安装）",
        subparser_dest="plugin_command",
        public=False,
        actions=(
            ActionSpec(
                name="list",
                command="om plugins list",
                description="离线查看此 OM 代码实例的内置能力与外置插件安装状态",
                help="离线查看此 OM 代码实例的内置能力与外置插件安装状态",
                public=False,
                parameters=(ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),),
            ),
            ActionSpec(
                name="install",
                command="om plugins install",
                description="仅适用于外置插件（内置能力不可独立安装）；默认预览，--confirm 才修改插件文件，不修改配置或服务",
                help="仅适用于外置插件（内置能力不可独立安装）；默认预览，--confirm 才修改插件文件，不修改配置或服务",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("plugin", ("plugin",), enum=choices, required=True),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", mutex_group="mode"),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", mutex_group="mode"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                ),
            ),
            ActionSpec(
                name="uninstall",
                command="om plugins uninstall",
                description="仅适用于外置插件（内置能力不可独立卸载）；默认预览，--confirm 才修改插件文件，不修改配置或服务",
                help="仅适用于外置插件（内置能力不可独立卸载）；默认预览，--confirm 才修改插件文件，不修改配置或服务",
                public=False,
                mutex_groups=(MutexGroupSpec("mode", required=False),),
                parameters=(
                    ParamSpec("plugin", ("plugin",), enum=choices, required=True),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", mutex_group="mode"),
                    ParamSpec("dry_run", ("--dry-run",), "boolean", action="store_true", mutex_group="mode"),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="text"),
                ),
            ),
        ),
    )


def get_group_query_bot_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="group-query-bot",
        kind="resource_group",
        description="可选群查询bot：接入验证与业务入口",
        help="可选群查询bot：接入验证与业务入口",
        subparser_dest="group_query_bot_command",
        public=False,
        actions=(
            ActionSpec(
                name="preflight",
                command="om group-query-bot preflight",
                description="默认只校验配置；--confirm 才连接指定新飞书应用",
                help="默认只校验配置；--confirm 才连接指定新飞书应用",
                public=False,
                parameters=(
                    ParamSpec("config", ("--config",), required=True, help="预检专用 JSON 配置路径"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true"),
                ),
            ),
            ActionSpec(
                name="serve",
                command="om group-query-bot serve",
                description="运行群查询bot进程（飞书、模型与会话存储）",
                help="运行群查询bot进程（飞书、模型与会话存储）",
                public=False,
                parameters=(
                    ParamSpec("config", ("--config",), required=True, help="bot 专用 JSON 配置路径"),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", help="确认使用专用凭据连接真实飞书与模型"),
                ),
            ),
            ActionSpec(
                name="api-serve",
                command="om group-query-bot api-serve",
                description="运行群查询只读业务 API 进程",
                help="运行群查询只读业务 API 进程",
                public=False,
                parameters=(
                    ParamSpec("config", ("--config",), required=True, help="API 专用 JSON 配置路径"),
                ),
            ),
        ),
    )


def get_feishu_transport_actions(*, event_name: str = "feishu", serve_name: str = "feishu-ws") -> tuple[ActionSpec, ActionSpec]:
    return (
        ActionSpec(
            name=event_name,
            command=f"om inbound {event_name}",
            description="Handle one Feishu event payload through Bot control.",
            help="handle one Feishu event payload through Bot control",
            public=False,
            mutex_groups=(MutexGroupSpec("feishu_input", required=True),),
            defaults={"inbound_command": "feishu"},
            parameters=(
                ParamSpec("input_json", ("--input-json",), default=None, mutex_group="feishu_input"),
                ParamSpec("input_file", ("--input-file",), default=None, mutex_group="feishu_input"),
                ParamSpec("stdin", ("--stdin",), "boolean", action="store_true", mutex_group="feishu_input"),
                ParamSpec("config_key", ("--config-key",), default=None, enum=("us", "hk")),
                ParamSpec("config_path", ("--config-path",), default=None),
                ParamSpec("bot_config", ("--bot-config",), default=None),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("format", ("--format",), enum=("json", "text"), default="json"),
            ),
        ),
        ActionSpec(
            name=serve_name,
            command=f"om inbound {serve_name}",
            description="Serve the Feishu App long-connection inbound client.",
            help="serve the Feishu App long-connection inbound client",
            public=False,
            defaults={"inbound_command": "feishu-ws"},
            parameters=(
                ParamSpec("config_key", ("--config-key",), default=None, enum=("us", "hk")),
                ParamSpec("config_path", ("--config-path",), default=None),
                ParamSpec("bot_config", ("--bot-config",), default=None),
                ParamSpec("audit_db", ("--audit-db",), default=None),
                ParamSpec("env_file", ("--env-file",), default=None),
                ParamSpec("credential_env_file", ("--credential-env-file",), default=None, help="deprecated compatibility credential env file for --check, loaded after --env-file"),
                ParamSpec("no_local_env_file", ("--no-local-env-file",), "boolean", action="store_true"),
                ParamSpec("no_reply", ("--no-reply",), "boolean", action="store_true"),
                ParamSpec("reply_in_thread", ("--reply-in-thread",), "boolean", action="store_true", parser_default=None),
                ParamSpec("max_reply_chars", ("--max-reply-chars",), "integer", default=None),
                ParamSpec("queue_size", ("--queue-size",), "integer", default=None),
                ParamSpec("lock_path", ("--lock-path",), default=None),
                ParamSpec("check", ("--check",), "boolean", action="store_true", help="validate and print redacted long-connection configuration without starting the client"),
            ),
        ),
    )


def get_inbound_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="inbound",
        kind="resource_group",
        description="Handle channel transport adapters.",
        help="handle channel transport adapters",
        subparser_dest="inbound_command",
        public=False,
        actions=get_feishu_transport_actions(),
    )


__all__ = [
    "get_analysis_spec",
    "get_feishu_transport_actions",
    "get_group_query_bot_spec",
    "get_inbound_spec",
    "get_multiplier_cache_spec",
    "get_plugins_spec",
    "get_report_spec",
    "get_research_spec",
    "get_secrets_spec",
    "get_service_spec",
    "get_settings_spec",
    "get_setup_spec",
    "get_update_spec",
    "symbol_policy_params",
]
