from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import stat
from typing import Any, overload
from uuid import uuid4
import zlib

from domain.storage.no_follow import atomic_replace_bytes, open_directory_chain
from domain.storage.repositories import run_repo, state_repo
from src.application.account_config import normalize_account_label
from src.application.multi_tick.misc import (
    ensure_account_output_dir,
)


ACCOUNT_RUN_CONFIG_NAME = "config.override.json"


class AccountRunConfigError(RuntimeError):
    """Typed failure while publishing or consuming one run's account config."""

    def __init__(self, code: str, message: str) -> None:
        normalized = str(code or "ACCOUNT_CONFIG_AUTHORITY_INVALID").strip().upper()
        self.code = normalized
        super().__init__(str(message))

    @property
    def reason(self) -> str:
        return self.code.lower()


@dataclass(frozen=True)
class AccountRunConfigAuthority:
    run_id: str
    account: str
    state_path: Path
    account_config_sha256: str
    canonical_bytes: bytes = field(repr=False)


@dataclass(frozen=True)
class TickRunWorkspace:
    accounts_root: Path
    run_dir: Path
    shared_required: Path


def canonical_account_run_config_bytes(config: Mapping[str, Any]) -> bytes:
    """Serialize one account config once into its canonical immutable bytes."""

    try:
        payload = json.dumps(
            dict(config),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_SERIALIZATION_FAILED",
            "account runtime config is not canonical JSON",
        ) from exc
    return (payload + "\n").encode("utf-8")


def account_run_config_path(
    *,
    base: Path,
    run_id: str,
    account: str,
) -> Path:
    """Return the canonical immutable config path for one account run."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    run_account_dir = Path(base).resolve() / "output_runs" / run_id_norm / "accounts" / account_norm
    return run_account_dir / "state" / ACCOUNT_RUN_CONFIG_NAME


def publish_account_run_config(
    *,
    base: Path,
    run_id: str,
    account: str,
    config: Mapping[str, Any],
) -> AccountRunConfigAuthority:
    """Atomically publish or adopt one immutable config for an account run."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    payload = canonical_account_run_config_bytes(config)
    _decode_account_run_config(payload, expected_account=account_norm)
    digest = sha256(payload).hexdigest()
    state_path = account_run_config_path(
        base=base,
        run_id=run_id_norm,
        account=account_norm,
    )
    _write_once_or_adopt_at(
        base=base,
        components=("output_runs", run_id_norm, "accounts", account_norm, "state"),
        name=ACCOUNT_RUN_CONFIG_NAME,
        payload=payload,
        conflict_code="ACCOUNT_CONFIG_STATE_CONFLICT",
        write_code="ACCOUNT_CONFIG_STATE_WRITE_FAILED",
    )
    authority = AccountRunConfigAuthority(
        run_id=run_id_norm,
        account=account_norm,
        state_path=state_path,
        account_config_sha256=digest,
        canonical_bytes=payload,
    )
    load_account_run_config(
        authority=authority,
        base=base,
        run_id=run_id_norm,
        account=account_norm,
    )
    return authority


def load_account_run_config(
    *,
    authority: AccountRunConfigAuthority,
    base: Path,
    run_id: str,
    account: str,
) -> dict[str, Any]:
    """Validate a parent-retained authority and load the exact published bytes."""

    retained = load_retained_account_run_config(
        authority=authority,
        base=base,
        run_id=run_id,
        account=account,
    )
    # The retained bytes have passed the path, identity, digest and JSON checks.
    # Reopen the published file through the same no-follow chain and bind it
    # byte-for-byte before returning that validated configuration.
    _read_account_config_bytes(base, authority.run_id, authority.account, expected_bytes=authority.canonical_bytes)
    return retained


def load_retained_account_run_config(
    *,
    authority: AccountRunConfigAuthority,
    base: Path,
    run_id: str,
    account: str,
) -> dict[str, Any]:
    """Decode the immutable generation retained by the parent process.

    Publication validates the on-disk artifact once.  After the final
    pre-side-effect barrier, consumers use these retained bytes so a later
    path replacement cannot split parent and child configuration semantics.
    """

    if not isinstance(authority, AccountRunConfigAuthority):
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_AUTHORITY_INVALID",
            "account config authority is missing or invalid",
        )
    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    if authority.run_id != run_id_norm or authority.account != account_norm:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_IDENTITY_MISMATCH",
            "account config authority does not match the requested run/account",
        )
    expected_state = account_run_config_path(
        base=base,
        run_id=run_id_norm,
        account=account_norm,
    )
    if _absolute_without_symlink_resolution(authority.state_path) != expected_state:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PATH_MISMATCH",
            "account config authority path is outside the requested run/account",
        )
    if sha256(authority.canonical_bytes).hexdigest() != authority.account_config_sha256:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PARENT_BYTES_MISMATCH",
            "parent-retained account config bytes do not match their hash",
        )
    return _decode_account_run_config(
        authority.canonical_bytes,
        expected_account=account_norm,
    )


def write_account_run_state_json_safely(
    *,
    base: Path,
    run_id: str,
    account: str,
    name: str,
    payload: Mapping[str, Any],
) -> Path:
    """Atomically replace one run/account state file through a no-follow chain."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    name_norm = _identity_component(name, "state file name")
    encoded = (
        json.dumps(
            dict(payload),
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    _atomic_replace_at(
        base=base,
        components=(
            "output_runs",
            run_id_norm,
            "accounts",
            account_norm,
            "state",
        ),
        name=name_norm,
        payload=encoded,
        code="ACCOUNT_RUN_STATE_WRITE_FAILED",
    )
    return (
        Path(base).resolve()
        / "output_runs"
        / run_id_norm
        / "accounts"
        / account_norm
        / "state"
        / name_norm
    )


@dataclass(frozen=True)
class PackedStateBytes:
    """Replay the same immutable bytes for staging, conflict checks and readback."""

    blocks: tuple[bytes, ...]

    def chunks(self) -> Iterator[bytes]:
        for block in self.blocks:
            # Snapshot blocks typically expand to 128–250 KiB. This initial
            # allocation avoids repeated growth and still allows larger blocks.
            yield zlib.decompress(block, bufsize=256 * 1024)


def _state_chunks(payload: bytes | PackedStateBytes) -> Iterator[bytes | memoryview]:
    if isinstance(payload, PackedStateBytes):
        yield from payload.chunks()
    else:
        view = memoryview(payload)
        for start in range(0, len(view), 256 * 1024):
            yield view[start:start + 256 * 1024]


def write_account_run_state_bytes_once_safely(
    *,
    base: Path,
    run_id: str,
    account: str,
    name: str,
    payload: bytes | PackedStateBytes,
) -> Path:
    """Publish or adopt immutable run/account state bytes via a no-follow chain."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    name_norm = _identity_component(name, "state file name")
    if not isinstance(payload, (bytes, PackedStateBytes)):
        raise AccountRunConfigError(
            "ACCOUNT_RUN_STATE_PAYLOAD_INVALID",
            "run-account state payload must be bytes",
        )
    _write_once_or_adopt_at(
        base=base,
        components=(
            "output_runs",
            run_id_norm,
            "accounts",
            account_norm,
            "state",
        ),
        name=name_norm,
        payload=payload,
        conflict_code="ACCOUNT_RUN_STATE_CONFLICT",
        write_code="ACCOUNT_RUN_STATE_WRITE_FAILED",
    )
    return (
        Path(base).resolve()
        / "output_runs"
        / run_id_norm
        / "accounts"
        / account_norm
        / "state"
        / name_norm
    )


class AccountRunStateMismatch(AccountRunConfigError):
    """The stored file differs from the expected bytes."""


@overload
def read_account_run_state_bytes_safely(
    *, base: Path, run_id: str, account: str, name: str, expected_bytes: bytes | None = None,
) -> bytes: ...


@overload
def read_account_run_state_bytes_safely(
    *, base: Path, run_id: str, account: str, name: str, expected_bytes: PackedStateBytes,
) -> PackedStateBytes: ...


def read_account_run_state_bytes_safely(
    *,
    base: Path,
    run_id: str,
    account: str,
    name: str,
    expected_bytes: bytes | PackedStateBytes | None = None,
) -> bytes | PackedStateBytes:
    """Read through a no-follow chain, reusing expected bytes only after exact comparison."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    name_norm = _identity_component(name, "state file name")
    return _read_regular_file_at_chain(
        base=base,
        components=(
            "output_runs",
            run_id_norm,
            "accounts",
            account_norm,
            "state",
        ),
        name=name_norm,
        code="ACCOUNT_RUN_STATE_UNAVAILABLE",
        expected_bytes=expected_bytes,
    )


def account_run_state_sha256_safely(
    *, base: Path, run_id: str, account: str, name: str,
) -> bytes:
    """Hash through the same no-follow chain without retaining the file."""
    digest = _read_regular_file_at_chain(
        base=base,
        components=("output_runs", _identity_component(run_id, "run_id"), "accounts",
                    _account_identity_component(account), "state"),
        name=_identity_component(name, "state file name"),
        code="ACCOUNT_RUN_STATE_UNAVAILABLE",
        digest_only=True,
    )
    assert isinstance(digest, bytes)
    return digest


def ensure_run_state_directory_safely(*, base: Path, run_id: str) -> Path:
    """Create the shared run state directory through a no-follow chain."""

    run_id_norm = _identity_component(run_id, "run_id")
    descriptor = _open_directory_chain(
        base=base,
        components=("output_runs", run_id_norm, "state"),
        create=True,
        code="ACCOUNT_RUN_STATE_WRITE_FAILED",
    )
    os.close(descriptor)
    return Path(base).resolve() / "output_runs" / run_id_norm / "state"


def write_run_state_bytes_once_safely(
    *, base: Path, run_id: str, name: str, payload: bytes,
) -> Path:
    run_id_norm = _identity_component(run_id, "run_id")
    name_norm = _identity_component(name, "state file name")
    if not isinstance(payload, bytes):
        raise AccountRunConfigError(
            "ACCOUNT_RUN_STATE_PAYLOAD_INVALID", "run state payload must be bytes",
        )
    _write_once_or_adopt_at(
        base=base,
        components=("output_runs", run_id_norm, "state"),
        name=name_norm,
        payload=payload,
        conflict_code="ACCOUNT_RUN_STATE_CONFLICT",
        write_code="ACCOUNT_RUN_STATE_WRITE_FAILED",
    )
    return Path(base).resolve() / "output_runs" / run_id_norm / "state" / name_norm


def read_account_run_report_bytes_safely(*, base: Path, run_id: str, account: str, name: str) -> bytes:
    return _read_regular_file_at_chain(
        base=base,
        components=("output_runs", _identity_component(run_id, "run_id"), "accounts",
                    _account_identity_component(account)),
        name=_identity_component(name, "report file name"),
        code="ACCOUNT_RUN_REPORT_UNAVAILABLE",
    )


def read_run_state_bytes_safely(*, base: Path, run_id: str, name: str) -> bytes:
    return _read_regular_file_at_chain(
        base=base,
        components=("output_runs", _identity_component(run_id, "run_id"), "state"),
        name=_identity_component(name, "state file name"),
        code="ACCOUNT_RUN_STATE_UNAVAILABLE",
    )


def load_published_account_run_config(
    *,
    base: Path,
    run_id: str,
    account: str,
    state_path: Path,
    account_config_sha256: str,
    expected_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Validate and decode the exact canonical state bytes."""

    run_id_norm = _identity_component(run_id, "run_id")
    account_norm = _account_identity_component(account)
    expected_state = account_run_config_path(
        base=base,
        run_id=run_id_norm,
        account=account_norm,
    )
    actual_state = _absolute_without_symlink_resolution(state_path)
    if actual_state != expected_state:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PATH_MISMATCH",
            "account config authority path is outside the requested run/account",
        )
    digest = str(account_config_sha256 or "").strip().lower()
    if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_HASH_INVALID",
            "account config authority hash is invalid",
        )
    state_bytes = _read_account_config_bytes(base, run_id_norm, account_norm, expected_bytes=expected_bytes)
    if sha256(state_bytes).hexdigest() != digest:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_HASH_MISMATCH",
            "published account config does not match its authority hash",
        )
    return _decode_account_run_config(state_bytes, expected_account=account_norm)


def _read_account_config_bytes(
    base: Path, run_id: str, account: str, *, expected_bytes: bytes | None,
) -> bytes:
    state_bytes = _read_regular_file_at_chain(
        base=base,
        components=("output_runs", run_id, "accounts", account, "state"),
        name=ACCOUNT_RUN_CONFIG_NAME,
        code="ACCOUNT_CONFIG_STATE_UNAVAILABLE",
    )
    if expected_bytes is not None and state_bytes != expected_bytes:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PARENT_BYTES_MISMATCH",
            "published account config differs from parent-retained bytes",
        )
    return state_bytes


def _write_once_or_adopt_at(
    *,
    base: Path,
    components: tuple[str, ...],
    name: str,
    payload: bytes | PackedStateBytes,
    conflict_code: str,
    write_code: str,
) -> None:
    parent_descriptor = _open_directory_chain(
        base=base,
        components=components,
        create=True,
        code=write_code,
    )
    temp_name = f".{name}.{uuid4().hex}.tmp"
    descriptor: int | None = None
    try:
        try:
            descriptor = os.open(
                temp_name,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o644,
                dir_fd=parent_descriptor,
            )
        except OSError as exc:
            raise AccountRunConfigError(
                write_code,
                f"cannot stage account config artifact {name}",
            ) from exc

        try:
            for chunk in _state_chunks(payload):
                view = memoryview(chunk)
                written = 0
                while written < len(view):
                    count = os.write(descriptor, view[written:])
                    if count <= 0:
                        raise OSError("account config staging write made no progress")
                    written += count
            os.fsync(descriptor)
        except OSError as exc:
            raise AccountRunConfigError(
                write_code,
                f"cannot write account config artifact {name}",
            ) from exc
        finally:
            os.close(descriptor)
            descriptor = None

        try:
            os.link(
                temp_name,
                name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except FileExistsError:
            _read_regular_file_at(
                parent_descriptor, name, code=conflict_code, expected_bytes=payload,
            )
        except OSError as exc:
            raise AccountRunConfigError(
                write_code,
                f"cannot publish account config artifact {name}",
            ) from exc
        try:
            os.fsync(parent_descriptor)
        except OSError:
            pass
        _read_regular_file_at(
            parent_descriptor, name, code=write_code, expected_bytes=payload,
            conflict_code=conflict_code,
        )
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temp_name, dir_fd=parent_descriptor)
        except FileNotFoundError:
            pass
        except OSError:
            pass
        os.close(parent_descriptor)


def _atomic_replace_at(
    *,
    base: Path,
    components: tuple[str, ...],
    name: str,
    payload: bytes,
    code: str,
) -> None:
    try:
        atomic_replace_bytes(
            base=base,
            components=tuple(
                _identity_component(component, "path component")
                for component in components
            ),
            name=_identity_component(name, "state file name"),
            payload=payload,
        )
    except AccountRunConfigError:
        raise
    except (OSError, TypeError, ValueError) as exc:
        raise AccountRunConfigError(
            code,
            f"cannot publish run-account state artifact {name}",
        ) from exc


def last_run_id_hint(base: Path) -> str | None:
    """Read the scheduler pointer without following links or searching older runs."""
    root = Path(base).resolve()
    try:
        raw = _read_regular_file_at_chain(
            base=root, components=("output_shared", "state"),
            name="last_run_dir.txt", code="ACCOUNT_RUN_POINTER_UNAVAILABLE",
        )
        target = root / raw.decode("utf-8").strip()
        if target.parent == root / "output_runs":
            return _identity_component(target.name, "run_id")
    except (AccountRunConfigError, OSError, UnicodeError):
        pass
    return None


def _read_regular_file_at_chain(
    *,
    base: Path,
    components: tuple[str, ...],
    name: str,
    code: str,
    expected_bytes: bytes | PackedStateBytes | None = None,
    digest_only: bool = False,
) -> bytes | PackedStateBytes:
    descriptor = _open_directory_chain(
        base=base,
        components=components,
        create=False,
        code=code,
    )
    try:
        return _read_regular_file_at(
            descriptor, name, code=code, expected_bytes=expected_bytes, digest_only=digest_only,
        )
    finally:
        os.close(descriptor)


def _read_regular_file_at(
    parent_descriptor: int, name: str, *, code: str,
    expected_bytes: bytes | PackedStateBytes | None = None, conflict_code: str | None = None,
    digest_only: bool = False,
) -> bytes | PackedStateBytes:
    descriptor: int | None = None
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_descriptor,
        )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AccountRunConfigError(
                code,
                f"account config artifact is not a regular file: {name}",
            )
        # FileIO reads regular files straight into the result buffer.
        buffering = 0 if expected_bytes is None else -1
        with os.fdopen(descriptor, "rb", buffering=buffering, closefd=False) as stream:
            if digest_only:
                return file_digest(stream, "sha256").digest()
            if expected_bytes is None:
                return stream.read()
            for block in _state_chunks(expected_bytes):
                if stream.read(len(block)) != block:
                    break
            else:
                if not stream.read(1):
                    return expected_bytes
            raise AccountRunStateMismatch(
                conflict_code or code, f"account state artifact differs at {name}",
            )
    except AccountRunConfigError:
        raise
    except OSError as exc:
        raise AccountRunConfigError(
            code,
            f"account config artifact is unreadable: {name}",
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _open_directory_chain(
    *,
    base: Path,
    components: tuple[str, ...],
    create: bool,
    code: str,
) -> int:
    try:
        return open_directory_chain(
            base=base,
            components=tuple(
                _identity_component(component, "path component")
                for component in components
            ),
            create=create,
        )
    except AccountRunConfigError:
        raise
    except OSError as exc:
        raise AccountRunConfigError(
            code,
            "account config directory chain is unavailable or unsafe",
        ) from exc


def _decode_account_run_config(
    payload: bytes,
    *,
    expected_account: str,
) -> dict[str, Any]:
    try:
        config = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PAYLOAD_INVALID",
            "published account config is not readable JSON",
        ) from exc
    if not isinstance(config, dict):
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PAYLOAD_INVALID",
            "published account config must be a JSON object",
        )
    portfolio = config.get("portfolio")
    configured = portfolio.get("account") if isinstance(portfolio, dict) else None
    try:
        configured_account = normalize_account_label(configured)
    except ValueError as exc:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_ACCOUNT_MISMATCH",
            "published account config is not scoped to the requested account",
        ) from exc
    if configured_account != expected_account:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_ACCOUNT_MISMATCH",
            "published account config is not scoped to the requested account",
        )
    return config


def _absolute_without_symlink_resolution(path: Path) -> Path:
    raw = Path(path).expanduser()
    if not raw.is_absolute():
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_PATH_MISMATCH",
            "account config authority paths must be absolute",
        )
    return Path(os.path.abspath(str(raw)))


def _identity_component(value: str, field_name: str) -> str:
    text = str(value or "").strip()
    if (
        not text
        or text in {".", ".."}
        or Path(text).name != text
        or "/" in text
        or "\\" in text
    ):
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_IDENTITY_INVALID",
            f"{field_name} is not a safe path component",
        )
    return text


def _account_identity_component(value: str) -> str:
    try:
        return normalize_account_label(value)
    except ValueError as exc:
        raise AccountRunConfigError(
            "ACCOUNT_CONFIG_IDENTITY_INVALID",
            "account is not a safe canonical label",
        ) from exc


def prepare_tick_run_workspace(
    *,
    base: Path,
    run_id: str,
    default_account: str,
) -> TickRunWorkspace:
    run_id_norm = _identity_component(run_id, "run_id")
    default_account_norm = _account_identity_component(default_account)
    base_resolved = Path(base).resolve()
    for components in (
        ("output_accounts", default_account_norm),
        ("output_runs", run_id_norm, "required_data", "raw"),
        ("output_runs", run_id_norm, "required_data", "parsed"),
        ("output_runs", run_id_norm, "state"),
    ):
        descriptor = _open_directory_chain(
            base=base_resolved,
            components=components,
            create=True,
            code="ACCOUNT_CONFIG_PATH_UNSAFE",
        )
        os.close(descriptor)
    accounts_root = base_resolved / "output_accounts"
    ensure_account_output_dir(accounts_root / default_account_norm)

    run_dir = run_repo.ensure_run_dir(base_resolved, run_id_norm)
    required_dir = run_dir / "required_data"

    run_repo.ensure_run_state_dir(base_resolved, run_id_norm)
    try:
        state_repo.write_last_run_dir_pointer(base_resolved, run_id_norm)
    except Exception:
        pass

    return TickRunWorkspace(
        accounts_root=accounts_root,
        run_dir=run_dir,
        shared_required=required_dir,
    )
