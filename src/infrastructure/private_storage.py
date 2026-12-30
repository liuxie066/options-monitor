from __future__ import annotations

import fcntl
import os
import shutil
import stat
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, TextIO

if TYPE_CHECKING:
    import sqlite3


PRIVATE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
_SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
_PRIVATE_FILE_LOCK_STATE = threading.local()


def private_path(path: str | Path) -> Path:
    """Return an absolute path without resolving a possibly hostile symlink."""
    return Path(os.path.abspath(os.fspath(Path(path).expanduser())))


def ensure_private_directory(path: str | Path) -> Path:
    target = private_path(path)
    if target.is_symlink():
        raise OSError(f"sensitive directory must not be a symlink: {target.name}")
    target.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    if target.is_symlink() or not target.is_dir():
        raise OSError(f"sensitive directory is not a regular directory: {target.name}")
    target.chmod(PRIVATE_DIRECTORY_MODE)
    return target


def ensure_private_file(path: str | Path) -> Path:
    target = private_path(path)
    ensure_private_directory(target.parent)
    if target.is_symlink():
        raise OSError(f"sensitive file must not be a symlink: {target.name}")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags, PRIVATE_FILE_MODE)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError(f"sensitive file is not a regular file: {target.name}")
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
    finally:
        os.close(descriptor)
    if target.is_symlink():
        raise OSError(f"sensitive file must not be a symlink: {target.name}")
    return target


@contextmanager
def exclusive_private_file_lock(
    path: str | Path,
    *,
    blocking: bool = True,
) -> Iterator[None]:
    if type(blocking) is not bool:
        raise TypeError("blocking must be boolean")
    target = ensure_private_file(path)
    lock_key = str(target)
    process_id = os.getpid()
    state_process_id = getattr(_PRIVATE_FILE_LOCK_STATE, "process_id", None)
    if state_process_id != process_id:
        _PRIVATE_FILE_LOCK_STATE.process_id = process_id
        _PRIVATE_FILE_LOCK_STATE.held = {}
    held: dict[str, tuple[int, int]] = _PRIVATE_FILE_LOCK_STATE.held
    current = held.get(lock_key)
    if current is not None:
        descriptor, depth = current
        held[lock_key] = (descriptor, depth + 1)
        try:
            yield
        finally:
            held[lock_key] = (descriptor, depth)
        return

    flags = os.O_RDWR
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError(f"sensitive lock must be a regular file: {target.name}")
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
        operation = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(descriptor, operation)
        held[lock_key] = (descriptor, 1)
        try:
            yield
        finally:
            del held[lock_key]
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def atomic_write_private_text(path: str | Path, content: str, *, encoding: str = "utf-8") -> Path:
    target = private_path(path)
    ensure_private_directory(target.parent)
    if target.is_symlink():
        raise OSError(f"sensitive file must not be a symlink: {target.name}")
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
        with os.fdopen(descriptor, "w", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        target.chmod(PRIVATE_FILE_MODE)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return target


def atomic_write_private_bytes(path: str | Path, content: bytes) -> Path:
    target = private_path(path)
    ensure_private_directory(target.parent)
    if target.is_symlink():
        raise OSError(f"sensitive file must not be a symlink: {target.name}")
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        target.chmod(PRIVATE_FILE_MODE)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise
    return target


def append_private_text(path: str | Path, content: str, *, encoding: str = "utf-8") -> Path:
    target = ensure_private_file(path)
    flags = os.O_WRONLY | os.O_APPEND
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags)
    try:
        os.fchmod(descriptor, PRIVATE_FILE_MODE)
        with os.fdopen(descriptor, "a", encoding=encoding) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    return target


@contextmanager
def open_private_text(path: str | Path, *, encoding: str = "utf-8") -> Iterator[TextIO]:
    """Open an existing sensitive regular file without following a final symlink."""

    target = private_path(path)
    if target.is_symlink():
        raise OSError(f"sensitive file must not be a symlink: {target.name}")
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(target, flags)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError(f"sensitive file is not a regular file: {target.name}")
        with os.fdopen(descriptor, "r", encoding=encoding) as handle:
            descriptor = -1
            yield handle
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def connect_private_sqlite(path: str | Path, **kwargs: Any) -> sqlite3.Connection:
    import sqlite3

    target = private_path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    _secure_sqlite_directory(target.parent)
    try:
        target.lstat()
    except FileNotFoundError:
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        try:
            try:
                os.fchmod(descriptor, PRIVATE_FILE_MODE)
            finally:
                os.close(descriptor)
            # Close before publication: another SQLite connection may immediately lock this inode.
            try:
                os.link(temp_name, target, follow_symlinks=False)
            except FileExistsError:
                pass
        finally:
            os.unlink(temp_name)
    _secure_sqlite_file(target)
    connection = sqlite3.connect(str(target), **kwargs)
    try:
        secure_sqlite_artifacts(target)
    except BaseException:
        try:
            connection.close()
        except Exception:
            pass
        raise
    return connection


def _secure_sqlite_directory(path: Path) -> None:
    before = path.lstat()
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
        raise OSError(f"sensitive SQLite directory must be a directory, not a symlink: {path.name}")
    os.chmod(path, PRIVATE_DIRECTORY_MODE, follow_symlinks=False)
    after = path.lstat()
    if (
        not stat.S_ISDIR(after.st_mode)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or stat.S_IMODE(after.st_mode) != PRIVATE_DIRECTORY_MODE
    ):
        raise OSError(f"sensitive SQLite directory changed during permission maintenance: {path.name}")


def validate_private_sqlite_target(path: str | Path) -> os.stat_result:
    """Validate an existing SQLite target's type without opening or changing it."""
    target = private_path(path)
    before = target.lstat()
    if stat.S_ISLNK(before.st_mode):
        raise OSError(f"sensitive SQLite artifact must not be a symlink: {target.name}")
    if not stat.S_ISREG(before.st_mode):
        raise OSError(f"sensitive SQLite artifact is not a regular file: {target.name}")
    return before


def _secure_sqlite_file(path: Path) -> None:
    before = validate_private_sqlite_target(path)
    # Opening and closing an existing inode releases this process's POSIX SQLite locks.
    os.chmod(path, PRIVATE_FILE_MODE, follow_symlinks=False)
    after = path.lstat()
    if (
        not stat.S_ISREG(after.st_mode)
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or stat.S_IMODE(after.st_mode) != PRIVATE_FILE_MODE
    ):
        raise OSError(f"sensitive SQLite artifact changed during permission maintenance: {path.name}")


def secure_sqlite_artifacts(path: str | Path) -> None:
    target = private_path(path)
    _secure_sqlite_directory(target.parent)
    for candidate in (target, *(Path(f"{target}{suffix}") for suffix in _SQLITE_SIDECAR_SUFFIXES)):
        try:
            _secure_sqlite_file(candidate)
        except FileNotFoundError:
            if candidate == target:
                raise OSError(f"sensitive SQLite artifact is missing: {candidate.name}") from None


def sqlite_path_stat_sig(
    db_path: Path,
) -> tuple[tuple[bool, int, int, int, int], ...]:
    sigs: list[tuple[bool, int, int, int, int]] = []
    for candidate in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
        Path(f"{db_path}-journal"),
    ):
        try:
            st = candidate.lstat()
            sigs.append(
                (True, int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))
            )
        except FileNotFoundError:
            sigs.append((False, 0, 0, 0, 0))
    return tuple(sigs)


_sqlite_path_stat_sig = sqlite_path_stat_sig


def _sqlite_file_has_wal_header(db_path: Path) -> bool:
    with db_path.open("rb") as fh:
        hdr = fh.read(20)
    return (
        len(hdr) >= 20
        and hdr[:16] == b"SQLite format 3\x00"
        and hdr[18] == 2
        and hdr[19] == 2
    )


@contextmanager
def open_zero_mutation_sqlite_readonly(
    path: str | Path,
    *,
    allow_in_place_active_wal: bool = False,
    timeout: float = 30.0,
    before_begin: Callable[[sqlite3.Connection], Any] | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open an existing SQLite DB strictly read-only without creating -wal/-shm sidecars.

    - Rollback mode (non-WAL header and no -wal): uses ``?mode=ro``.
    - Cold WAL (WAL header, no -wal and no -shm): uses ``?mode=ro&immutable=1`` with
      pre/post stat verification so neither SQLite 3.51 nor 3.54 creates sidecars or fails.
    - Hot WAL (-wal or -shm present): NEVER uses ``immutable=1``. When
      ``allow_in_place_active_wal=True`` and both ``-wal`` and ``-shm`` exist, reads
      in-place via ``?mode=ro``; otherwise snapshots db + -wal into an isolated 0700 temp
      directory with seqlock pre/post stat verification so the live directory is never
      mutated while all uncheckpointed WAL commits remain fully visible.
    """
    import sqlite3

    resolved = Path(path).resolve()
    sig_before = sqlite_path_stat_sig(resolved)
    wal_path = Path(f"{resolved}-wal")
    wal_exists = sig_before[1][0]
    shm_exists = sig_before[2][0]
    wal_mode = _sqlite_file_has_wal_header(resolved)

    if not wal_mode and not wal_exists:
        conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            if before_begin is not None:
                before_begin(conn)
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()
        return

    if wal_mode and not wal_exists and not shm_exists:
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=timeout,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            if before_begin is not None:
                before_begin(conn)
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()
        if sqlite_path_stat_sig(resolved) != sig_before:
            raise sqlite3.OperationalError(
                "sqlite_source_mutated_during_readonly_scan"
            )
        return

    if allow_in_place_active_wal and wal_exists and shm_exists:
        conn_in_place: sqlite3.Connection | None = None
        try:
            conn_in_place = sqlite3.connect(
                f"{resolved.as_uri()}?mode=ro",
                uri=True,
                timeout=timeout,
            )
            conn_in_place.row_factory = sqlite3.Row
            conn_in_place.execute("PRAGMA query_only=ON")
            if before_begin is not None:
                before_begin(conn_in_place)
            conn_in_place.execute("BEGIN")
        except sqlite3.OperationalError:
            if conn_in_place is not None:
                conn_in_place.close()
        else:
            try:
                yield conn_in_place
            finally:
                conn_in_place.close()
            return

    with tempfile.TemporaryDirectory(prefix="om-sqlite-ro-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        os.chmod(tmp_root, PRIVATE_DIRECTORY_MODE)
        snap_db = tmp_root / "snapshot.sqlite3"
        shutil.copyfile(resolved, snap_db)
        os.chmod(snap_db, PRIVATE_FILE_MODE)
        if wal_exists:
            snap_wal = Path(f"{snap_db}-wal")
            shutil.copyfile(wal_path, snap_wal)
            os.chmod(snap_wal, PRIVATE_FILE_MODE)
        if sqlite_path_stat_sig(resolved) != sig_before:
            raise sqlite3.OperationalError(
                "sqlite_source_mutated_during_readonly_snapshot"
            )
        conn = sqlite3.connect(str(snap_db), timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            if before_begin is not None:
                before_begin(conn)
            conn.execute("BEGIN")
            yield conn
        finally:
            conn.close()


__all__ = [
    "PRIVATE_DIRECTORY_MODE",
    "PRIVATE_FILE_MODE",
    "append_private_text",
    "atomic_write_private_bytes",
    "atomic_write_private_text",
    "connect_private_sqlite",
    "ensure_private_directory",
    "ensure_private_file",
    "exclusive_private_file_lock",
    "open_private_text",
    "open_zero_mutation_sqlite_readonly",
    "private_path",
    "secure_sqlite_artifacts",
    "sqlite_path_stat_sig",
    "validate_private_sqlite_target",
]
