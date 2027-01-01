from __future__ import annotations

"""基础设施 service 层：统一承接外部进程与第三方 API 调用。"""

import base64
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from src.infrastructure.fetch_control import check_fetch_control


def run_command(
    cmd: list[str],
    *,
    cwd: Path,
    capture_output: bool = False,
    text: bool = False,
    timeout_sec: float | None = None,
    env: dict[str, str] | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[Any]:
    check_fetch_control(deadline, cancelled)
    if deadline is not None:
        remaining = max(0.0, deadline - time.monotonic())
        timeout_sec = remaining if timeout_sec is None else min(timeout_sec, remaining)
    if cancelled is None:
        result = subprocess.run(
            cmd, cwd=str(cwd), capture_output=capture_output, text=text,
            timeout=timeout_sec, env=env,
        )
        check_fetch_control(deadline, cancelled)
        return result

    # communicate() remains interruptible when the caller supplies cancellation.
    stop = None if timeout_sec is None else time.monotonic() + timeout_sec
    with subprocess.Popen(
        cmd, cwd=str(cwd), text=text, env=env,
        stdout=subprocess.PIPE if capture_output else None,
        stderr=subprocess.PIPE if capture_output else None,
    ) as process:
        try:
            while True:
                check_fetch_control(deadline, cancelled)
                remaining = .05 if stop is None else stop - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout_sec)
                try:
                    stdout, stderr = process.communicate(timeout=min(.05, remaining))
                except subprocess.TimeoutExpired:
                    continue
                check_fetch_control(deadline, cancelled)
                return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
        except BaseException:
            process.kill()
            process.communicate()
            raise


def run_scan_scheduler_cli(
    *,
    vpy: Path,
    base: Path,
    config: Path,
    state: Path,
    jsonl: bool = False,
    schedule_key: str | None = None,
    account: str | None = None,
    state_dir: Path | None = None,
    mark_scanned: bool = False,
    mark_notified: bool = False,
    force: bool = False,
    capture_output: bool = True,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[Any]:
    cmd = [
        str(vpy),
        '-m',
        'src.interfaces.cli.main',
        'scheduler',
        '--config',
        str(config),
        '--state',
        str(state),
    ]
    if jsonl:
        cmd.append('--jsonl')
    if schedule_key:
        cmd.extend(['--schedule-key', str(schedule_key)])
    if account:
        cmd.extend(['--account', str(account)])
    if state_dir is not None:
        cmd.extend(['--state-dir', str(state_dir)])
    if mark_scanned:
        cmd.append('--mark-scanned')
    if mark_notified:
        cmd.append('--mark-notified')
    if force:
        cmd.append('--force')
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    return run_command(cmd, cwd=base, capture_output=capture_output, text=True, **controls)


def run_pipeline_script(
    *,
    vpy: Path,
    base: Path,
    config: Path,
    report_dir: Path,
    state_dir: Path,
    mode: str = 'scheduled',
    shared_required_data: Path | None = None,
    shared_context_dir: Path | None = None,
    symbols_arg: str | None = None,
    source_account_run_id: str | None = None,
    required_data_snapshot_manifest: Path | None = None,
    prepared_portfolio_context_manifest: Path | None = None,
    prepared_portfolio_context_manifest_sha256: str | None = None,
    prepared_option_positions_context_manifest: Path | None = None,
    prepared_option_positions_context_manifest_sha256: str | None = None,
    account_config_base: Path | None = None,
    account_config_run_id: str | None = None,
    account_config_account: str | None = None,
    account_config_sha256: str | None = None,
    account_config_canonical_bytes: bytes | None = None,
    capture_output: bool = False,
    text: bool = False,
    env: dict[str, str] | None = None,
    experience: bool = False,
    account_display_name: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[Any]:
    cmd = [
        str(vpy),
        '-m',
        'src.interfaces.cli.main',
        'scan-pipeline',
        '--config',
        str(config),
        '--mode',
        str(mode),
        '--report-dir',
        str(report_dir),
        '--state-dir',
        str(state_dir),
    ]
    if shared_required_data is not None:
        cmd.extend(['--shared-required-data', str(shared_required_data)])
    if shared_context_dir is not None:
        cmd.extend(['--shared-context-dir', str(shared_context_dir)])
    if str(symbols_arg or '').strip():
        cmd.extend(['--symbols', str(symbols_arg).strip()])
    if str(source_account_run_id or "").strip():
        cmd.extend(
            [
                "--source-account-run-id",
                str(source_account_run_id).strip(),
            ]
        )
    if experience:
        display_name = str(account_display_name or "").strip()
        if not display_name:
            raise ValueError("experience pipeline requires an account display name")
        cmd.extend(
            [
                "--experience",
                "--account-display-name",
                display_name,
            ]
        )
    if required_data_snapshot_manifest is not None:
        cmd.extend(
            [
                "--required-data-snapshot-manifest",
                str(Path(required_data_snapshot_manifest).resolve()),
            ]
        )
    if prepared_portfolio_context_manifest is not None:
        digest = str(prepared_portfolio_context_manifest_sha256 or "").strip().lower()
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise ValueError(
                "prepared portfolio context manifest requires its retained SHA-256"
            )
        cmd.extend(
            [
                "--prepared-portfolio-context-manifest",
                str(Path(prepared_portfolio_context_manifest).resolve()),
                "--prepared-portfolio-context-manifest-sha256",
                digest,
            ]
        )
    elif prepared_portfolio_context_manifest_sha256 is not None:
        raise ValueError(
            "prepared portfolio context manifest SHA-256 requires a manifest"
        )
    if prepared_option_positions_context_manifest is not None:
        digest = str(
            prepared_option_positions_context_manifest_sha256 or ""
        ).strip().lower()
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise ValueError(
                "prepared option context manifest requires its retained SHA-256"
            )
        cmd.extend(
            [
                "--prepared-option-positions-context-manifest",
                str(
                    Path(
                        prepared_option_positions_context_manifest
                    ).resolve()
                ),
                "--prepared-option-positions-context-manifest-sha256",
                digest,
            ]
        )
    elif prepared_option_positions_context_manifest_sha256 is not None:
        raise ValueError(
            "prepared option context manifest SHA-256 requires a manifest"
        )
    account_config_authority = (
        account_config_base,
        account_config_run_id,
        account_config_account,
        account_config_sha256,
        account_config_canonical_bytes,
    )
    if any(value is not None for value in account_config_authority):
        if not all(
            value is not None and str(value).strip()
            for value in account_config_authority
        ):
            raise ValueError("account config authority arguments must be complete")
        assert account_config_base is not None
        assert account_config_run_id is not None
        assert account_config_account is not None
        assert account_config_sha256 is not None
        if not isinstance(account_config_canonical_bytes, bytes) or not account_config_canonical_bytes:
            raise ValueError(
                "account config authority requires retained canonical bytes"
            )
        cmd.extend(
            [
                "--account-config-base",
                str(Path(account_config_base).resolve()),
                "--account-config-run-id",
                str(account_config_run_id).strip(),
                "--account-config-account",
                str(account_config_account).strip(),
                "--account-config-sha256",
                str(account_config_sha256).strip().lower(),
            ]
        )
        child_env = dict(os.environ if env is None else env)
        child_env["OM_ACCOUNT_CONFIG_CANONICAL_B64"] = base64.b64encode(
            account_config_canonical_bytes
        ).decode("ascii")
    else:
        child_env = env
    controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
    return run_command(
        cmd,
        cwd=base,
        capture_output=capture_output,
        text=text,
        env=child_env,
        **controls,
    )
