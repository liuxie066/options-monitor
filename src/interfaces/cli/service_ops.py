from __future__ import annotations

import argparse
import os
from pathlib import Path
import sqlite3
import tarfile
from typing import Any, Callable

from src.application.agent_tool_contracts import AgentToolError, build_response
from src.application.offline_backup_snapshot import OfflineBackupError
from src.application.service_backup import create_service_backup, preview_backup_rotation, restore_service_backup, retire_backup_rotation
from src.application.service_cleanup import service_cleanup
from src.application.runtime_paths import resolve_runtime_root
from src.application.service_lifecycle import service_lifecycle
from src.application.service_deploy import (
    load_service_profile,
    render_service_bundle,
    service_preflight,
    service_status_from_profile,
    write_service_bundle,
)
from src.application.service_drift import (
    SERVICE_ACTIVATION_POLICY_PRESERVE_EXISTING,
    migrate_service_credentials,
    service_drift,
    export_service_drift,
    set_service_auto_upgrade,
)
from src.application.service_upgrade import (
    ServiceTransitionError,
    capture_preserved_timer_activation_states,
    service_rollback,
    service_upgrade,
    service_upgrade_check,
    service_upgrade_verify,
)
from src.application.storage_layout import plan_backup_layout
from src.application.write_contract import attach_write_contract


def service_repo_base() -> Path:
    # Service definitions must follow the invoked current link across upgrades.
    return Path(os.path.abspath(__file__)).parents[3]


def add_service_update_commands(subparsers: Any) -> None:
    from src.interfaces.cli.command_spec import build_group_subparser
    from src.interfaces.cli.specs.ops_hidden import get_service_spec, get_update_spec

    build_group_subparser(subparsers, get_service_spec())
    build_group_subparser(subparsers, get_update_spec())


def _confirmed(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "confirm", False) or getattr(args, "yes", False))


def _service_write_contract(data: dict[str, Any], *, confirmed: bool, rollback_hint: str | None = None) -> dict[str, Any]:
    return attach_write_contract(
        data,
        dry_run=not bool(confirmed),
        write_applied=bool(confirmed and data.get("changed", False)),
        backup_path=data.get("backup_path"),
        rollback_hint=rollback_hint,
    )


def _config_paths_from_args(args: argparse.Namespace) -> dict[str, str]:
    return {
        key: value
        for key, value in {
            "us": args.config_us,
            "hk": args.config_hk,
        }.items()
        if value
    }


def handle_service_update_command(
    args: argparse.Namespace,
    *,
    repo_base_fn: Callable[[], Path] = service_repo_base,
    load_service_profile_fn: Callable[..., dict[str, Any]] = load_service_profile,
    render_service_bundle_fn: Callable[..., dict[str, Any]] = render_service_bundle,
    service_preflight_fn: Callable[..., dict[str, Any]] = service_preflight,
    service_status_from_profile_fn: Callable[..., dict[str, Any]] = service_status_from_profile,
    write_service_bundle_fn: Callable[..., list[str]] = write_service_bundle,
    service_drift_fn: Callable[..., dict[str, Any]] = service_drift,
    set_service_auto_upgrade_fn: Callable[..., dict[str, Any]] = set_service_auto_upgrade,
    capture_preserved_timer_activation_states_fn: Callable[..., dict[str, dict[str, str]]] = capture_preserved_timer_activation_states,
    migrate_service_credentials_fn: Callable[..., dict[str, Any]] = migrate_service_credentials,
    service_cleanup_fn: Callable[..., dict[str, Any]] = service_cleanup,
    service_lifecycle_fn: Callable[..., dict[str, Any]] = service_lifecycle,
    service_upgrade_check_fn: Callable[..., dict[str, Any]] = service_upgrade_check,
    service_upgrade_verify_fn: Callable[..., dict[str, Any]] = service_upgrade_verify,
    service_upgrade_fn: Callable[..., dict[str, Any]] = service_upgrade,
    service_rollback_fn: Callable[..., dict[str, Any]] = service_rollback,
) -> dict[str, Any]:
    if args.command == "service" and args.service_command == "opend-upgrade":
        from src.application.opend_upgrade_receipt import run_opend_upgrade

        if args.send_receipt and not args.confirm:
            raise AgentToolError(code="INPUT_ERROR", message="--send-receipt requires --confirm")
        repo = repo_base_fn()
        runtime = resolve_runtime_root(repo_root=repo, runtime_root=args.runtime_root).runtime_root
        data = run_opend_upgrade(repo_root=repo, runtime_root=runtime, units=args.unit,
                                 confirm=args.confirm, send_receipt=args.send_receipt)
        ok = data["status"] in {"already_current", "update_available", "upgraded"}
        if args.send_receipt:
            ok = ok and data.get("delivery", {}).get("status") == "delivered"
        return build_response(tool_name="service.opend-upgrade", ok=ok, data=data)

    if args.command == "service" and args.service_command == "backup-layout":
        try:
            data = plan_backup_layout(
                series=args.series, purpose=args.purpose, timestamp=args.timestamp,
                restored_at=args.restored_at, retired_at=args.retired_at, plan_sha256=args.plan_sha256,
            )
        except ValueError as exc:
            raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc
        return build_response(tool_name="service.backup-layout", ok=True, data=data)

    if args.command == "service" and args.service_command in {"backup", "restore-backup", "backup-rotation-preview", "backup-retire"}:
        try:
            if args.service_command == "backup":
                data = create_service_backup(
                    source=args.source, files_path=args.file_list, staging_root=args.staging_root,
                    target=args.target, mount=args.mount, expected_device=args.expected_device,
                    filename=args.filename, recipient_cert=args.recipient_cert, receipt_path=args.receipt,
                    max_bytes=args.max_bytes, timeout=args.timeout, writers_stopped=args.writers_stopped,
                )
            elif args.service_command == "backup-rotation-preview":
                data = preview_backup_rotation(
                    inventory=args.inventory, target=args.target, mount=args.mount,
                    expected_device=args.expected_device, max_verify_bytes=args.max_verify_bytes,
                )
            elif args.service_command == "backup-retire":
                data = retire_backup_rotation(
                    inventory=args.inventory, target=args.target, mount=args.mount,
                    expected_device=args.expected_device, max_verify_bytes=args.max_verify_bytes,
                    receipt_path=args.receipt, expected_plan_sha256=args.expected_plan_sha256, confirm=args.confirm,
                )
            else:
                data = restore_service_backup(
                    package=args.package, receipt_path=args.receipt, verification_receipt=args.verification_receipt,
                    destination=args.destination, private_key=args.private_key, max_bytes=args.max_bytes,
                    max_files=args.max_files, max_ciphertext_bytes=args.max_ciphertext_bytes, timeout=args.timeout,
                )
        except OfflineBackupError as exc:
            raise AgentToolError(code="BACKUP_OPERATION_FAILED", message=str(exc)) from exc
        except (OSError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
            raise AgentToolError(
                code="BACKUP_OPERATION_FAILED",
                message="Backup operation could not finish; independently check the exact package and receipt before retrying.",
            ) from exc
        return build_response(tool_name=f"service.{args.service_command}", ok=True, data=data)

    if args.command == "service" and args.service_command in {"install", "start", "stop"}:
        repo = args.repo_root or repo_base_fn()
        runtime = resolve_runtime_root(repo_root=repo, runtime_root=args.runtime_root).runtime_root
        options = {key: getattr(args, key) for key in ("config_yaml", "env_file", "profile_path", "target", "deploy_user")}
        if args.service_command == "install":
            options["env_file"] = args.env_file or os.environ.get("OM_ENV_FILE")
            options.update({key: getattr(args, key) for key in ("accounts", "markets", "include_opend", "include_feishu_ws", "include_wechat_clawbot", "channel_market")})
            if args.opend_upgrade_units is not None or args.opend_upgrade_send_receipt:
                options.update(opend_upgrade_units=args.opend_upgrade_units,
                               opend_upgrade_send_receipt=args.opend_upgrade_send_receipt)
        data = service_lifecycle_fn(args.service_command, repo_root=repo, runtime_root=runtime,
                                    confirm=args.confirm, expected_preview_sha256=args.expected_preview_sha256, **options)
        return build_response(tool_name=f"service.{args.service_command}", ok=bool(data.get("ok")), data=data,
                              error=data.get("error"))

    if args.command == "service" and args.service_command == "render":
        bundle = render_service_bundle_fn(
            target=args.target,
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            accounts=args.accounts,
            markets=args.markets,
            config_paths=_config_paths_from_args(args),
            config_yaml=args.config_yaml,
            env_file=args.env_file,
            deploy_user=args.deploy_user,
            deploy_home=args.deploy_home,
            timeout_seconds=args.timeout_seconds,
            include_auto_upgrade=bool(args.include_auto_upgrade),
            opend_upgrade_units=args.opend_upgrade_units,
            opend_upgrade_send_receipt=bool(args.opend_upgrade_send_receipt),
            include_opend=bool(args.include_opend),
            opend_root=args.opend_root,
            opend_executable=args.opend_executable,
            include_feishu_ws=bool(args.include_feishu_ws),
            feishu_ws_config_key=args.feishu_ws_config_key,
            include_wechat_clawbot=bool(args.include_wechat_clawbot),
            wechat_clawbot_config_key=args.wechat_clawbot_config_key,
            wechat_clawbot_label=args.wechat_clawbot_label,
            wechat_clawbot_allowed_senders=args.wechat_clawbot_allowed_senders,
            include_quality_monitoring=bool(args.include_quality_monitoring),
            include_feishu_agent_credential=bool(args.include_feishu_agent_credential),
            include_secret_credentials=bool(args.include_secret_credentials),
            secret_credential_delivery=args.secret_credential_delivery,
            secret_credential_store_root=args.secret_credential_store_root,
            include_content=(not bool(args.no_content)) or bool(args.output_dir),
        )
        if args.output_dir:
            bundle["written_files"] = write_service_bundle_fn(bundle, args.output_dir)
            if bool(args.no_content):
                for item in bundle.get("files", []):
                    if isinstance(item, dict):
                        item.pop("content", None)
        return build_response(tool_name="service.render", ok=True, data=bundle)

    if args.command == "service" and args.service_command == "preflight":
        data = service_preflight_fn(
            runtime_root=args.runtime_root,
            env_file=args.env_file,
            accounts=args.accounts,
            config_paths=_config_paths_from_args(args),
        )
        return build_response(tool_name="service.preflight", ok=bool(data["summary"]["ok"]), data=data)

    if args.command == "service" and args.service_command == "status":
        profile = load_service_profile_fn(args.profile_path)
        data = service_status_from_profile_fn(profile, include_status=bool(args.include_service_status))
        return build_response(tool_name="service.status", ok=True, data=data)

    if args.command == "service" and args.service_command == "drift":
        confirmed = _confirmed(args)
        repo_root = args.repo_root or repo_base_fn()
        drift_kwargs: dict[str, Any] = {
            "repo_root": repo_root,
            "runtime_root": args.runtime_root,
            "profile_path": args.profile_path,
            "confirm": confirmed,
        }
        if bool(getattr(args, "preserve_activation_state", False)):
            profile_path = Path(
                args.profile_path
                or Path(args.runtime_root).expanduser() / "service.profile.json"
            ).expanduser()
            profile = load_service_profile_fn(profile_path)
            try:
                preserved_activation_states = (
                    capture_preserved_timer_activation_states_fn(
                        repo_root=Path(repo_root).expanduser(),
                        runtime_root=Path(args.runtime_root).expanduser(),
                        profile=profile,
                    )
                )
            except ServiceTransitionError as exc:
                raise AgentToolError(
                    code="DEPENDENCY_MISSING",
                    message=str(exc),
                    details={
                        "status": exc.status,
                        "remediation": exc.remediation,
                    },
                ) from exc
            drift_kwargs.update(
                profile_path=profile_path,
                profile=profile,
                activation_policy=SERVICE_ACTIVATION_POLICY_PRESERVE_EXISTING,
                preserved_activation_states=preserved_activation_states,
            )
        data = service_drift_fn(**drift_kwargs)
        data = _service_write_contract(
            data,
            confirmed=confirmed,
            rollback_hint="remove written units or restore the previous service.profile.json",
        )
        if args.output:
            export_service_drift(args.output, data)
        ok = data.get("summary", {}).get("ok") is True
        return build_response(tool_name="service.drift", ok=ok, data=data)

    if args.command == "service" and args.service_command == "auto-upgrade":
        confirmed = bool(getattr(args, "confirm", False))
        data = set_service_auto_upgrade_fn(
            enabled=bool(args.enable),
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            profile_path=args.profile_path,
            confirm=confirmed,
        )
        data = _service_write_contract(
            data,
            confirmed=confirmed,
            rollback_hint=(
                "restore the reported service.profile.json backup and run service drift --confirm"
            ),
        )
        return build_response(
            tool_name="service.auto-upgrade",
            ok=bool(data.get("ok")),
            data=data,
        )

    if args.command == "service" and args.service_command == "credentials-migrate":
        confirmed = _confirmed(args)
        data = migrate_service_credentials_fn(
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            profile_path=args.profile_path,
            secret_credential_delivery=args.secret_credential_delivery,
            secret_credential_store_root=args.secret_credential_store_root,
            confirm=confirmed,
        )
        data = _service_write_contract(
            data,
            confirmed=confirmed,
            rollback_hint=(
                "restore the reported service.profile.json backup and run service drift; "
                "encrypted credential files are not modified"
            ),
        )
        return build_response(
            tool_name="service.credentials-migrate",
            ok=bool(data.get("ok")),
            data=data,
        )

    if args.command == "service" and args.service_command == "cleanup":
        confirmed = _confirmed(args)
        data = service_cleanup_fn(
            repo_root=args.repo_root or repo_base_fn(),
            releases_root=args.releases_root,
            runtime_root=args.runtime_root,
            keep_releases=args.keep_releases,
            include_apt_cache=bool(args.include_apt_cache),
            journal_vacuum_size=args.journal_vacuum_size,
            cleanup_downloads=bool(args.cleanup_downloads),
            cleanup_pip_cache=bool(args.cleanup_pip_cache),
            cleanup_output_runs=bool(args.cleanup_output_runs),
            output_runs_keep_days=args.output_runs_keep_days,
            output_runs_keep_count=args.output_runs_keep_count,
            cleanup_runtime_logs=bool(args.cleanup_runtime_logs),
            runtime_logs_keep_days=args.runtime_logs_keep_days,
            expected_output_runs_plan_sha256=args.expected_output_runs_plan_sha256,
            confirm=confirmed,
        )
        data = _service_write_contract(
            data,
            confirmed=confirmed,
            rollback_hint="restore deleted release/cache paths from external backup",
        )
        return build_response(tool_name="service.cleanup", ok=bool(data.get("ok")), data=data)

    if args.command == "update" and args.update_command == "check":
        data = service_upgrade_check_fn(
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            cache_root=args.cache_root,
            remote_name=args.remote_name,
        )
        return build_response(tool_name="update.check", ok=bool(data.get("ok")), data=data)

    if args.command == "update" and args.update_command == "verify":
        data = service_upgrade_verify_fn(
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            cache_root=args.cache_root,
            remote_name=args.remote_name,
            check_latest=not bool(args.no_check_latest),
        )
        return build_response(tool_name="update.verify", ok=bool(data.get("ok")), data=data)

    if args.command == "update" and args.update_command == "apply":
        confirmed = _confirmed(args)
        data = service_upgrade_fn(
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            releases_root=args.releases_root,
            cache_root=args.cache_root,
            target_version=args.target_version,
            plugin_asset_dir=args.plugin_asset_dir,
            remote_name=args.remote_name,
            confirm=confirmed,
            auto=bool(args.auto),
            allow_major=bool(args.allow_major),
            restart_services=not bool(args.no_restart_services),
            preserve_activation_state=bool(args.preserve_activation_state),
            cleanup_after_upgrade=bool(args.cleanup_after_upgrade),
            cleanup_keep_releases=args.cleanup_keep_releases,
        )
        data = _service_write_contract(data, confirmed=confirmed, rollback_hint="./om update rollback --confirm")
        return build_response(tool_name="update.apply", ok=bool(data.get("ok")), data=data)

    if args.command == "update" and args.update_command == "rollback":
        confirmed = _confirmed(args)
        data = service_rollback_fn(
            repo_root=args.repo_root or repo_base_fn(),
            runtime_root=args.runtime_root,
            releases_root=args.releases_root,
            to_version=args.to_version,
            confirm=confirmed,
            restart_services=not bool(args.no_restart_services),
            preserve_activation_state=bool(args.preserve_activation_state),
        )
        data = _service_write_contract(data, confirmed=confirmed, rollback_hint="./om update apply --confirm")
        return build_response(tool_name="update.rollback", ok=bool(data.get("ok")), data=data)

    raise AgentToolError(code="INPUT_ERROR", message=f"unsupported service/update command: {args.command}")
