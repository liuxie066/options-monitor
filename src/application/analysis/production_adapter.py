"""Phase 1b-1 Mode B single-task production adapter (default-on, UDS proxy bound, audited cleanup).

Safety boundary:
- Production entry defaults to ON (``PRODUCTION_ENTRY_ENABLED_DEFAULT = True``) and can be explicitly
  disabled via ``config.enabled = False`` (or ``OM_ANALYSIS_ENABLED=0``), which fails closed with
  ``PRODUCTION_ENTRY_DISABLED`` before creating directories, sockets, or launching any subprocess.
- Never passes real upstream credentials into the sandbox, staged files, argv, or audit output.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Literal

from src.application.analysis.contracts import (
    AnalysisExportError,
    canonical_json_bytes,
    format_utc_iso,
    is_sha256_hex,
    reject_forbidden_literals,
)
from src.application.analysis.production_baseline import (
    ALLOWED_RESULT_KINDS,
    ANALYSIS_RESULT_V1_SCHEMA,
    PRODUCTION_ENTRY_ENABLED_DEFAULT,
    PRODUCTION_RUNTIME_MAX_SEC,
    PRODUCTION_TIMEOUT_STOP_SEC,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    build_production_codex_argv,
    format_mode_b_unit_name,
    parse_and_validate_result_v1_bytes,
    render_production_mode_b_service_unit,
    resolve_host_codex_binary,
    _validate_restricted_entrypoint_path,
    _sanitize_result_diag,
    validate_mode_b_unit_template,
    validate_production_codex_argv,
    validate_trial_run_id,
)
from src.application.analysis.uds_auth_proxy import (
    ProductionProxyRunAuth,
    UdsAuthProxyServer,
    UpstreamEndpointConfig,
    generate_one_time_dummy_token,
)


TaskKind = Literal["weekly", "instant"]


@dataclass(frozen=True)
class ProductionTaskRequest:
    """Single-run immutable task request staged for Mode B sandbox execution."""

    run_id: str
    kind: TaskKind
    scope: Mapping[str, Any]
    snapshot_sha256: str
    input_payload: Mapping[str, Any]
    model_id: str
    real_account_labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProductionAdapterConfig:
    """Configuration for the Mode B production single-task adapter (default-on, opt-out via enabled=False)."""

    unit_config: ProductionModeBUnitConfig
    upstream: UpstreamEndpointConfig
    allowed_models: frozenset[str]
    jobs_dir: Path
    proxy_socket_dir: Path | None = None
    enabled: bool = PRODUCTION_ENTRY_ENABLED_DEFAULT
    codex_bin: str | None = None
    upstream_model_override: str | None = None
    unit_template: str | None = None
    max_input_bytes: int = 131072
    max_result_bytes: int = 65536
    max_requests: int = 16
    cleanup_on_finish: bool = True
    wall_timeout_sec: float = float(PRODUCTION_RUNTIME_MAX_SEC + PRODUCTION_TIMEOUT_STOP_SEC)
    require_sandbox_gid: bool | None = None

    def validate(self) -> None:
        self.unit_config.validate()
        if self.codex_bin is not None:
            _validate_restricted_entrypoint_path(self.codex_bin, label="codex_bin")
        self.upstream.validate()
        if self.unit_config.proxy_socket_host_root is not None:
            if self.proxy_socket_dir is None:
                raise ProductionAnalysisError(
                    "INVALID_PROXY_SOCKET_CONFIG",
                    "proxy_socket_dir must be configured when unit_config.proxy_socket_host_root is set",
                )
            proxy_dir_str = str(self.proxy_socket_dir)
            if proxy_dir_str.startswith(("/var/lib/om-analysis/", "/run/")) and Path(proxy_dir_str) != Path(
                self.unit_config.proxy_socket_host_root
            ):
                raise ProductionAnalysisError(
                    "INVALID_PROXY_SOCKET_CONFIG",
                    "proxy_socket_dir must match unit_config.proxy_socket_host_root",
                )
        if self.unit_template is not None:
            validate_mode_b_unit_template(self.unit_template)
        if not self.allowed_models:
            raise ProductionAnalysisError("INVALID_MODEL_ALLOWLIST", "allowed_models must be non-empty")
        if (
            not isinstance(self.max_input_bytes, int)
            or isinstance(self.max_input_bytes, bool)
            or not (256 <= self.max_input_bytes <= 262144)
        ):
            raise ProductionAnalysisError("INVALID_MAX_INPUT_BYTES", "max_input_bytes must be in 256..262144")
        if (
            not isinstance(self.max_result_bytes, int)
            or isinstance(self.max_result_bytes, bool)
            or not (256 <= self.max_result_bytes <= 65536)
        ):
            raise ProductionAnalysisError("INVALID_MAX_RESULT_BYTES", "max_result_bytes must be in 256..65536")
        if not isinstance(self.max_requests, int) or isinstance(self.max_requests, bool) or self.max_requests < 1:
            raise ProductionAnalysisError("INVALID_MAX_REQUESTS", "max_requests must be >= 1")
        max_wall = float(PRODUCTION_RUNTIME_MAX_SEC + PRODUCTION_TIMEOUT_STOP_SEC)
        if (
            isinstance(self.wall_timeout_sec, bool)
            or not isinstance(self.wall_timeout_sec, (int, float))
            or not (0.1 <= float(self.wall_timeout_sec) <= max_wall)
        ):
            raise ProductionAnalysisError("INVALID_WALL_TIMEOUT", f"wall_timeout_sec must be within 0.1..{max_wall}s")


@dataclass(frozen=True)
class SandboxExecutionContext:
    """Per-run execution handoff passed to the sandbox runner (contains one-time dummy token only)."""

    run_id: str
    unit_name: str
    input_file: Path
    schema_file: Path
    runtime_file: Path
    out_dir: Path
    result_file: Path
    socket_path: Path
    dummy_client_token: str
    codex_argv: tuple[str, ...]
    service_unit_text: str
    timeout_sec: float
    cancel_event: threading.Event | None = None
    cancel_check: Callable[[], bool] | None = None


@dataclass(frozen=True)
class SandboxExecutionResult:
    """Exit summary returned by the Mode B sandbox executor."""

    exit_code: int | None
    timed_out: bool = False
    error_code: str | None = None


@dataclass(frozen=True)
class ProductionTaskAuditRecord:
    """Structured per-task audit record (guaranteed free of upstream secrets and dummy tokens)."""

    ok: bool
    reason_code: str
    run_id: str
    kind: str
    provider_protocol: str
    model_id: str
    input_sha256: str | None
    result_sha256: str | None
    result_bytes: int
    executor_exit_code: int | None
    timed_out: bool
    unexpected_out_entries: tuple[str, ...]
    proxy_audit_events: tuple[dict[str, Any], ...]
    cleanup_ok: bool
    cleanup_errors: tuple[str, ...]
    started_at_utc: str
    finished_at_utc: str
    elapsed_sec: float
    worker_diag: dict[str, Any] | None = None
    result_diag: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "run_id": self.run_id,
            "kind": self.kind,
            "provider_protocol": self.provider_protocol,
            "model_id": self.model_id,
            "input_sha256": self.input_sha256,
            "result_sha256": self.result_sha256,
            "result_bytes": self.result_bytes,
            "executor_exit_code": self.executor_exit_code,
            "timed_out": self.timed_out,
            "unexpected_out_entries": list(self.unexpected_out_entries),
            "proxy_audit_events": list(self.proxy_audit_events),
            "cleanup_ok": self.cleanup_ok,
            "cleanup_errors": list(self.cleanup_errors),
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "elapsed_sec": self.elapsed_sec,
            "worker_diag": self.worker_diag,
            "result_diag": self.result_diag,
        }


@dataclass(frozen=True)
class ProductionModeBOutcome:
    """Final fail-closed outcome of one Mode B production adapter invocation."""

    ok: bool
    reason_code: str
    result_payload: dict[str, Any] | None
    result_bytes: bytes | None
    audit: ProductionTaskAuditRecord


SandboxExecutorFn = Callable[[SandboxExecutionContext], SandboxExecutionResult]
SandboxCleanupFn = Callable[[SandboxExecutionContext], None]


def build_systemctl_start_argv(
    unit_name: str,
    *,
    unit_template: str | None = None,
    use_sudo: bool = False,
) -> tuple[str, ...]:
    """Build fixed systemd invocation argv for starting a single Mode B worker unit."""
    if not isinstance(unit_name, str) or "@" not in unit_name or not unit_name.endswith(".service"):
        raise ProductionAnalysisError("INVALID_UNIT_NAME", f"Unexpected unit name: {unit_name!r}")
    if unit_template is not None:
        clean_tpl = validate_mode_b_unit_template(unit_template)
        prefix = clean_tpl[: -len("%i.service")]
        if not unit_name.startswith(prefix):
            raise ProductionAnalysisError("INVALID_UNIT_NAME", f"Unit name {unit_name!r} does not match template {clean_tpl!r}")
        run_id = unit_name[len(prefix) : -len(".service")]
    else:
        tpl_prefix, rest = unit_name.split("@", 1)
        try:
            validate_mode_b_unit_template(f"{tpl_prefix}@%i.service")
        except ProductionAnalysisError as exc:
            raise ProductionAnalysisError("INVALID_UNIT_NAME", f"Unexpected unit name: {unit_name!r}") from exc
        run_id = rest[: -len(".service")]
    validate_trial_run_id(run_id)
    if use_sudo:
        return ("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "start", "--wait", unit_name)
    return ("systemctl", "start", "--wait", unit_name)


def build_systemctl_cleanup_argvs(
    unit_name: str,
    *,
    unit_template: str | None = None,
    use_sudo: bool = False,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Build fixed systemd stop + reset-failed commands for deterministic timeout/error cleanup."""
    build_systemctl_start_argv(unit_name, unit_template=unit_template, use_sudo=use_sudo)
    if use_sudo:
        return (
            ("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "stop", unit_name),
            ("/usr/bin/sudo", "-n", "/usr/bin/systemctl", "reset-failed", unit_name),
        )
    return (
        ("systemctl", "stop", unit_name),
        ("systemctl", "reset-failed", unit_name),
    )


def _should_use_sudo_for_systemctl() -> bool:
    if sys.platform != "linux":
        return False
    if str(os.environ.get("OM_ANALYSIS_NO_SUDO") or "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    geteuid = getattr(os, "geteuid", None)
    return callable(geteuid) and int(geteuid()) != 0


def _is_execution_cancelled(ctx: SandboxExecutionContext) -> bool:
    if ctx.cancel_event is not None and ctx.cancel_event.is_set():
        return True
    if ctx.cancel_check is not None:
        try:
            return bool(ctx.cancel_check())
        except Exception:
            return False
    return False


def _terminate_wait_process(proc: subprocess.Popen[Any]) -> None:
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


def default_systemd_executor(ctx: SandboxExecutionContext) -> SandboxExecutionResult:
    """Default interruptible Linux systemd executor; refuses to execute on non-Linux hosts."""
    if sys.platform != "linux":
        return SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_NON_LINUX_HOST")
    if _is_execution_cancelled(ctx):
        return SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_RUN_CANCELLED")
    argv = build_systemctl_start_argv(ctx.unit_name, use_sudo=_should_use_sudo_for_systemctl())
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_EXECUTOR_SPAWN_FAILED")
    deadline = time.monotonic() + float(ctx.timeout_sec)
    while True:
        rc = proc.poll()
        if rc is not None:
            return SandboxExecutionResult(exit_code=int(rc), timed_out=False)
        if _is_execution_cancelled(ctx):
            _terminate_wait_process(proc)
            return SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_RUN_CANCELLED")
        if time.monotonic() >= deadline:
            _terminate_wait_process(proc)
            return SandboxExecutionResult(exit_code=None, timed_out=True, error_code="ADAPTER_SANDBOX_TIMEOUT")
        sleep_slice = min(0.05, max(0.005, deadline - time.monotonic()))
        if ctx.cancel_event is not None:
            ctx.cancel_event.wait(timeout=sleep_slice)
        else:
            time.sleep(sleep_slice)


def default_systemd_cleanup(ctx: SandboxExecutionContext) -> None:
    """Stop and reset-failed the systemd unit on Linux hosts."""
    if sys.platform != "linux":
        return
    use_sudo = _should_use_sudo_for_systemctl()
    for argv in build_systemctl_cleanup_argvs(ctx.unit_name, use_sudo=use_sudo):
        subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=float(PRODUCTION_TIMEOUT_STOP_SEC + 2),
            check=False,
        )


def _dir_mode(base_mode: int) -> int:
    """Preserve S_ISGID on Linux staging directories so child entries inherit the sandbox group."""
    return (base_mode | stat.S_ISGID) if sys.platform == "linux" else base_mode


def _apply_sandbox_ownership(
    path: Path,
    *,
    uid: int = -1,
    gid: int = -1,
    require_gid: bool = False,
) -> None:
    """Linux ownership alignment for sandbox UID/GID with fail-closed gid verification when required."""
    if sys.platform != "linux" or (uid < 0 and gid < 0):
        return
    try:
        os.chown(str(path), uid, gid)
    except PermissionError:
        if uid >= 0 and gid >= 0:
            try:
                os.chown(str(path), -1, gid)
            except PermissionError:
                pass
    if require_gid and gid >= 0:
        try:
            st = os.lstat(str(path))
        except OSError as exc:
            raise ProductionAnalysisError(
                "ADAPTER_SANDBOX_GID_MISMATCH",
                f"Cannot verify group ownership for staged path: {type(exc).__name__}",
            ) from exc
        if int(st.st_gid) != int(gid):
            raise ProductionAnalysisError(
                "ADAPTER_SANDBOX_GID_MISMATCH",
                f"Staged path group {st.st_gid} does not match required sandbox gid {gid}",
            )


def _write_readonly_regular_file(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write")
            written += n
        os.fsync(fd)
        os.fchmod(fd, 0o440)
    finally:
        os.close(fd)


def _read_regular_result_file(path: Path, *, max_bytes: int, nonblocking: bool = False) -> bytes:
    if path.is_symlink():
        raise ProductionAnalysisError("ADAPTER_RESULT_SYMLINK_REJECTED", "Result file must not be a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if nonblocking:
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(str(path), flags)
    except PermissionError as exc:
        raise ProductionAnalysisError(
            "ADAPTER_RESULT_PERMISSION_DENIED",
            "Host user lacks read permission for /out/result.json (check sandbox UMask=0007 and group membership)",
        ) from exc
    except OSError as exc:
        raise ProductionAnalysisError("ADAPTER_RESULT_MISSING", f"Cannot open /out/result.json: {type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ProductionAnalysisError("ADAPTER_RESULT_NOT_REGULAR", "/out/result.json must be a private regular file")
        if st.st_size < 1 or st.st_size > max_bytes:
            raise ProductionAnalysisError(
                "ADAPTER_RESULT_SIZE_OUT_OF_RANGE",
                f"/out/result.json size {st.st_size} out of bounds (1..{max_bytes})",
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ProductionAnalysisError("ADAPTER_RESULT_SIZE_OUT_OF_RANGE", "/out/result.json exceeded size limit")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_worker_diagnostic(out_dir: Path) -> dict[str, Any] | None:
    """Treat the sandbox diagnostic as untrusted, including its claimed summary."""
    try:
        path = out_dir / ".worker_diag.json"
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        value = json.loads(_read_regular_result_file(path, max_bytes=4096, nonblocking=True))
        numeric = ("bridge_accepted_conns", "bridge_uds_errors", "bridge_forwarded_bytes")
        if not isinstance(value, dict) or set(value) != {*numeric, "child_returncode", "terminated", "error_summary"}:
            return None
        if any(type(value[key]) is not int or not 0 <= value[key] <= 2**63 - 1 for key in numeric):
            return None
        rc = value["child_returncode"]
        if rc is not None and (type(rc) is not int or not -255 <= rc <= 255):
            return None
        if type(value["terminated"]) is not bool:
            return None
        summary = value["error_summary"]
        allowed = {"authentication_failed", "connection_refused", "upstream_timeout", "child_error", "turn_failed"}
        if not isinstance(summary, str) or len(summary.encode()) > 512 or (summary and not set(summary.split(",")) <= allowed):
            return None
        return value
    except (ProductionAnalysisError, OSError, ValueError, TypeError, RecursionError):
        return None


def _inspect_out_directory(out_dir: Path) -> tuple[str, ...]:
    """Return unexpected entries in /out; only result.json is allowed."""
    if out_dir.is_symlink() or not out_dir.is_dir():
        raise ProductionAnalysisError("ADAPTER_OUT_DIR_INVALID", "/out directory is missing or symlinked")
    unexpected: list[str] = []
    for entry in sorted(out_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink():
            unexpected.append(f"symlink:{entry.name}")
            continue
        if entry.name == "result.json":
            if not entry.is_file():
                unexpected.append(f"nonfile:{entry.name}")
            continue
        unexpected.append(entry.name)
    return tuple(sorted(unexpected))


def _safe_rmtree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if not fp.is_symlink():
                try:
                    os.chmod(fp, 0o600)
                except OSError:
                    pass
        for dname in dirnames:
            sub = dp / dname
            if not sub.is_symlink():
                try:
                    os.chmod(sub, 0o700)
                except OSError:
                    pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path)


class ProductionModeBAdapter:
    """Single-task Mode B production adapter binding input staging, UDS proxy, validation, and cleanup."""

    def __init__(
        self,
        config: ProductionAdapterConfig,
        *,
        credential_provider: Callable[[], str],
        executor: SandboxExecutorFn | None = None,
        cleanup_executor: SandboxCleanupFn | None = None,
        dns_resolver: Callable[[str, int], list[str]] | None = None,
        utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        config.validate()
        if not callable(credential_provider):
            raise ProductionAnalysisError("PROXY_INVALID_CREDENTIAL_PROVIDER", "credential_provider must be callable")
        self.config = config
        self._credential_provider = credential_provider
        self._executor = executor or default_systemd_executor
        self._cleanup_executor = cleanup_executor or default_systemd_cleanup
        self._dns_resolver = dns_resolver
        self._utc_now = utc_now

    def run_single_task(
        self,
        request: ProductionTaskRequest,
        *,
        cancel_event: threading.Event | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> ProductionModeBOutcome:
        started_dt = self._utc_now()
        started_mono = time.monotonic()
        worker_diag = None
        result_diag = None
        raw_result_len = 0

        def _make_outcome(
            *,
            ok: bool,
            reason_code: str,
            input_sha256: str | None = None,
            result_payload: dict[str, Any] | None = None,
            result_bytes: bytes | None = None,
            result_sha256: str | None = None,
            executor_exit_code: int | None = None,
            timed_out: bool = False,
            unexpected_out: tuple[str, ...] = (),
            proxy_events: tuple[dict[str, Any], ...] = (),
            cleanup_ok: bool = True,
            cleanup_errors: tuple[str, ...] = (),
        ) -> ProductionModeBOutcome:
            finished_dt = self._utc_now()
            audit = ProductionTaskAuditRecord(
                ok=ok,
                reason_code=reason_code,
                run_id=str(request.run_id),
                kind=str(request.kind),
                provider_protocol=self.config.upstream.provider_protocol,
                model_id=str(request.model_id),
                input_sha256=input_sha256,
                result_sha256=result_sha256,
                result_bytes=raw_result_len,
                executor_exit_code=executor_exit_code,
                timed_out=timed_out,
                unexpected_out_entries=unexpected_out,
                proxy_audit_events=proxy_events,
                cleanup_ok=cleanup_ok,
                cleanup_errors=cleanup_errors,
                started_at_utc=format_utc_iso(started_dt),
                finished_at_utc=format_utc_iso(finished_dt),
                elapsed_sec=max(0.0, time.monotonic() - started_mono),
                worker_diag=worker_diag,
                result_diag=None if ok else _sanitize_result_diag(result_diag),
            )
            return ProductionModeBOutcome(
                ok=ok,
                reason_code=reason_code,
                result_payload=result_payload,
                result_bytes=result_bytes,
                audit=audit,
            )

        # Gate 0: Fail closed when explicitly disabled (defaults to enabled=True).
        if not self.config.enabled:
            return _make_outcome(ok=False, reason_code="PRODUCTION_ENTRY_DISABLED")

        # Validate task request, Codex 0.128.0 argv, Mode B unit template, and literal safety before touching disk.
        try:
            validate_trial_run_id(request.run_id)
        except ProductionAnalysisError as exc:
            return _make_outcome(ok=False, reason_code=exc.code)
        if request.kind not in ALLOWED_RESULT_KINDS:
            return _make_outcome(ok=False, reason_code="ADAPTER_INVALID_TASK_KIND")
        if not is_sha256_hex(request.snapshot_sha256):
            return _make_outcome(ok=False, reason_code="ADAPTER_INVALID_SNAPSHOT_SHA256")
        if request.model_id not in self.config.allowed_models:
            return _make_outcome(ok=False, reason_code="ADAPTER_MODEL_NOT_ALLOWED")

        try:
            service_unit_text = render_production_mode_b_service_unit(self.config.unit_config)
            selected_codex = (resolve_host_codex_binary(self.config.codex_bin)
                              if self._executor is default_systemd_executor and sys.platform == "linux" else (self.config.codex_bin or "/usr/local/bin/codex"))
            schema_path = f"{self.config.unit_config.mount_root}/input/result.schema.json"
            output_path = f"{self.config.unit_config.mount_root}/out/result.json"
            codex_argv = build_production_codex_argv(
                codex_bin=selected_codex,
                schema_path=schema_path,
                output_path=output_path,
                model_id=request.model_id,
            )
            validate_production_codex_argv(
                codex_argv,
                expected_codex_bin=selected_codex,
                expected_schema_path=schema_path,
                expected_output_path=output_path,
                real_account_labels=request.real_account_labels,
            )
            reject_forbidden_literals(
                dict(request.input_payload),
                request.real_account_labels,
                context="input_payload",
            )
            input_bytes = canonical_json_bytes(request.input_payload)
            schema_bytes = canonical_json_bytes(ANALYSIS_RESULT_V1_SCHEMA)
        except (ProductionAnalysisError, AnalysisExportError) as exc:
            return _make_outcome(ok=False, reason_code=exc.code)

        if len(input_bytes) > self.config.max_input_bytes:
            return _make_outcome(ok=False, reason_code="ADAPTER_INPUT_TOO_LARGE")
        input_sha256 = hashlib.sha256(input_bytes).hexdigest()

        jobs_root = Path(self.config.jobs_dir)
        job_dir = jobs_root / request.run_id
        input_dir = job_dir / "input"
        out_dir = job_dir / "out"
        separate_socket_dir = self.config.proxy_socket_dir is not None
        if separate_socket_dir:
            assert self.config.proxy_socket_dir is not None
            proxy_root = Path(self.config.proxy_socket_dir)
            socket_run_dir: Path | None = proxy_root / request.run_id
            socket_dir = socket_run_dir / "proxy"
            symlink_checks: tuple[Path, ...] = (jobs_root, proxy_root, job_dir, socket_run_dir, socket_dir)
        else:
            proxy_root = None
            socket_run_dir = None
            socket_dir = job_dir / "proxy"
            symlink_checks = (jobs_root, job_dir, socket_dir)
        socket_path = socket_dir / "model.sock"
        resolved_unit_template = self.config.unit_template or self.config.unit_config.unit_template
        unit_name = format_mode_b_unit_name(resolved_unit_template, request.run_id)

        for check_path in symlink_checks:
            if check_path.is_symlink():
                return _make_outcome(ok=False, reason_code="ADAPTER_SYMLINK_REJECTED", input_sha256=input_sha256)
        if job_dir.exists() or (socket_run_dir is not None and socket_run_dir.exists()):
            return _make_outcome(ok=False, reason_code="ADAPTER_RUN_DIR_OCCUPIED", input_sha256=input_sha256)

        proxy: UdsAuthProxyServer | None = None
        ctx: SandboxExecutionContext | None = None
        cleanup_errors: list[str] = []
        exec_result: SandboxExecutionResult | None = None
        staged = False
        failure_code: str | None = None
        unexpected_out: tuple[str, ...] = ()
        validated_payload: dict[str, Any] | None = None
        raw_result: bytes | None = None
        result_sha256: str | None = None

        try:
            sandbox_uid = self.config.unit_config.uid
            sandbox_gid = self.config.unit_config.gid
            enforce_gid = (
                bool(self.config.require_sandbox_gid)
                if self.config.require_sandbox_gid is not None
                else (self._executor is default_systemd_executor)
            )
            jobs_root.mkdir(mode=0o750, parents=True, exist_ok=True)
            if proxy_root is not None:
                proxy_root.mkdir(mode=0o750, parents=True, exist_ok=True)
            job_dir.mkdir(mode=0o750)
            os.chmod(job_dir, _dir_mode(0o750))
            _apply_sandbox_ownership(job_dir, gid=sandbox_gid, require_gid=enforce_gid)
            input_dir.mkdir(mode=0o750)
            os.chmod(input_dir, _dir_mode(0o750))
            _apply_sandbox_ownership(input_dir, gid=sandbox_gid, require_gid=enforce_gid)
            out_dir.mkdir(mode=0o770)
            os.chmod(out_dir, _dir_mode(0o770))
            _apply_sandbox_ownership(out_dir, uid=sandbox_uid, gid=sandbox_gid, require_gid=enforce_gid)
            if socket_run_dir is not None:
                socket_run_dir.mkdir(mode=0o750)
                os.chmod(socket_run_dir, _dir_mode(0o750))
                _apply_sandbox_ownership(socket_run_dir, gid=sandbox_gid, require_gid=enforce_gid)
            socket_dir.mkdir(mode=0o750)
            os.chmod(socket_dir, _dir_mode(0o750))
            _apply_sandbox_ownership(socket_dir, gid=sandbox_gid, require_gid=enforce_gid)
            staged = True

            dummy_token = generate_one_time_dummy_token()
            input_file = input_dir / "request.json"
            schema_file = input_dir / "result.schema.json"
            runtime_file = input_dir / "runtime.json"
            runtime_handoff_bytes = canonical_json_bytes(
                {
                    "run_id": request.run_id,
                    "kind": request.kind,
                    "scope": dict(request.scope),
                    "snapshot_sha256": request.snapshot_sha256,
                    "model_id": request.model_id,
                    "dummy_client_token": dummy_token,
                    "codex_argv": list(codex_argv),
                }
            )
            _write_readonly_regular_file(input_file, input_bytes)
            _write_readonly_regular_file(schema_file, schema_bytes)
            _write_readonly_regular_file(runtime_file, runtime_handoff_bytes)
            for ro_file in (input_file, schema_file, runtime_file):
                _apply_sandbox_ownership(ro_file, gid=sandbox_gid, require_gid=enforce_gid)

            run_auth = ProductionProxyRunAuth(
                run_id=request.run_id,
                allowed_models=self.config.allowed_models,
                dummy_client_token=dummy_token,
                upstream_model_override=self.config.upstream_model_override,
                max_requests=self.config.max_requests,
                max_request_bytes=max(self.config.max_input_bytes * 4, 524288),
                deadline_monotonic=time.monotonic() + float(self.config.unit_config.limits.runtime_max_sec),
            )
            proxy = UdsAuthProxyServer(
                socket_path=socket_path,
                run_auth=run_auth,
                upstream=self.config.upstream,
                credential_provider=self._credential_provider,
                socket_mode=0o660,
                dns_resolver=self._dns_resolver,
            )
            proxy.start()
            _apply_sandbox_ownership(socket_path, gid=sandbox_gid, require_gid=enforce_gid)
            # Host proxy/ directory is tightened to 0o550 (preserving S_ISGID on Linux) after binding
            # 0o660 model.sock so the sandbox has no directory write permission under BindPaths
            # <job_dir>/proxy:/proxy:norbind yet can connect().
            os.chmod(socket_dir, _dir_mode(0o550))

            ctx = SandboxExecutionContext(
                run_id=request.run_id,
                unit_name=unit_name,
                input_file=input_file,
                schema_file=schema_file,
                runtime_file=runtime_file,
                out_dir=out_dir,
                result_file=out_dir / "result.json",
                socket_path=socket_path,
                dummy_client_token=dummy_token,
                codex_argv=codex_argv,
                service_unit_text=service_unit_text,
                timeout_sec=float(self.config.wall_timeout_sec),
                cancel_event=cancel_event,
                cancel_check=cancel_check,
            )

            try:
                exec_result = self._executor(ctx)
            except Exception:
                proxy.revoke()
                exec_result = SandboxExecutionResult(exit_code=None, timed_out=False, error_code="ADAPTER_EXECUTOR_EXCEPTION")
                failure_code = "ADAPTER_EXECUTOR_EXCEPTION"

            if exec_result is not None and (exec_result.timed_out or exec_result.error_code or exec_result.exit_code != 0):
                proxy.revoke()
                if exec_result.timed_out:
                    failure_code = "ADAPTER_SANDBOX_TIMEOUT"
                elif exec_result.error_code:
                    failure_code = exec_result.error_code
                else:
                    failure_code = "ADAPTER_SANDBOX_NONZERO_EXIT"
            elif _is_execution_cancelled(ctx):
                proxy.revoke()
                failure_code = "ADAPTER_RUN_CANCELLED"
            elif failure_code is None:
                # Stop accepting further proxy requests before inspecting /out/result.json.
                proxy.revoke()
                unexpected_out = _inspect_out_directory(out_dir)
                if unexpected_out:
                    failure_code = "ADAPTER_UNEXPECTED_OUT_FILES"
                else:
                    raw_result = _read_regular_result_file(out_dir / "result.json", max_bytes=self.config.max_result_bytes)
                    raw_result_len = len(raw_result)
                    result_sha256 = hashlib.sha256(raw_result).hexdigest()
                    try:
                        validated_payload = parse_and_validate_result_v1_bytes(
                            raw_result,
                            max_bytes=self.config.max_result_bytes,
                            expected_run_id=request.run_id,
                            expected_kind=request.kind,
                            expected_scope=request.scope,
                            expected_snapshot_sha256=request.snapshot_sha256,
                            real_account_labels=request.real_account_labels,
                        )
                    except (ProductionAnalysisError, AnalysisExportError) as exc:
                        failure_code = exc.code
                        result_diag = _sanitize_result_diag(exc.details.get("result_diag"))
                    else:
                        allowed_events = [ev for ev in proxy.audit_events if ev.outcome == "allowed"]
                        if not allowed_events or allowed_events[-1].result_sha256 != result_sha256:
                            failure_code = "ADAPTER_UNVERIFIED_PROXY_EXCHANGE"
                            result_diag = _sanitize_result_diag({
                                "raw_result_bytes": raw_result_len, "parse_stage": "proxy_hash",
                                "error_code": failure_code, "sub_code": "PROXY_HASH_MISMATCH",
                                "error_path": "result", "has_markdown_fence": b"```" in raw_result[:256],
                                "root_json_type": "object",
                            })
                            validated_payload = None
                            raw_result = None
        except ProductionAnalysisError as exc:
            failure_code = exc.code
        except OSError as exc:
            failure_code = f"ADAPTER_IO_ERROR:{type(exc).__name__}"
        finally:
            if staged and socket_dir.exists() and not socket_dir.is_symlink():
                try:
                    os.chmod(socket_dir, 0o700)
                except OSError:
                    pass
            if proxy is not None:
                try:
                    proxy.stop()
                except Exception as exc:
                    cleanup_errors.append(f"proxy_stop:{type(exc).__name__}")
            if ctx is not None and (
                failure_code is not None
                or exec_result is None
                or exec_result.timed_out
                or exec_result.exit_code != 0
            ):
                try:
                    self._cleanup_executor(ctx)
                except Exception as exc:
                    cleanup_errors.append(f"executor_cleanup:{type(exc).__name__}")
            if staged and exec_result is not None and (
                exec_result.timed_out or exec_result.error_code or exec_result.exit_code != 0
            ):
                worker_diag = _read_worker_diagnostic(out_dir)
            if staged and self.config.cleanup_on_finish:
                paths_to_clean = (socket_run_dir, job_dir) if socket_run_dir is not None else (job_dir,)
                for path_to_clean in paths_to_clean:
                    try:
                        _safe_rmtree(path_to_clean)
                    except Exception as exc:
                        cleanup_errors.append(f"rmtree:{path_to_clean.name}:{type(exc).__name__}")

        proxy_events_tuple = tuple(ev.to_dict() for ev in (proxy.audit_events if proxy is not None else ()))
        cleanup_ok = len(cleanup_errors) == 0

        if failure_code is not None:
            return _make_outcome(
                ok=False,
                reason_code=failure_code,
                input_sha256=input_sha256,
                result_sha256=result_sha256,
                executor_exit_code=exec_result.exit_code if exec_result else None,
                timed_out=bool(exec_result.timed_out) if exec_result else False,
                unexpected_out=unexpected_out,
                proxy_events=proxy_events_tuple,
                cleanup_ok=cleanup_ok,
                cleanup_errors=tuple(cleanup_errors),
            )

        if not cleanup_ok:
            return _make_outcome(
                ok=False,
                reason_code="ADAPTER_CLEANUP_FAILED",
                input_sha256=input_sha256,
                result_sha256=result_sha256,
                executor_exit_code=exec_result.exit_code if exec_result else None,
                timed_out=False,
                unexpected_out=unexpected_out,
                proxy_events=proxy_events_tuple,
                cleanup_ok=False,
                cleanup_errors=tuple(cleanup_errors),
            )

        return _make_outcome(
            ok=True,
            reason_code="OK",
            input_sha256=input_sha256,
            result_payload=validated_payload,
            result_bytes=raw_result,
            result_sha256=result_sha256,
            executor_exit_code=exec_result.exit_code if exec_result else 0,
            timed_out=False,
            unexpected_out=(),
            proxy_events=proxy_events_tuple,
            cleanup_ok=True,
            cleanup_errors=(),
        )


__all__ = [
    "PRODUCTION_ENTRY_ENABLED_DEFAULT",
    "ProductionAdapterConfig",
    "ProductionModeBAdapter",
    "ProductionModeBOutcome",
    "ProductionTaskAuditRecord",
    "ProductionTaskRequest",
    "SandboxCleanupFn",
    "SandboxExecutionContext",
    "SandboxExecutionResult",
    "SandboxExecutorFn",
    "TaskKind",
    "build_systemctl_cleanup_argvs",
    "build_systemctl_start_argv",
    "default_systemd_cleanup",
    "default_systemd_executor",
]
