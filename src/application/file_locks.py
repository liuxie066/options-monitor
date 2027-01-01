"""Shared advisory file-lock context managers for ``src/application``.

Consolidates the byte-identical ``_exclusive_lock`` copies (blocking
``LOCK_EX``, one holder at a time, waits for the current holder) and the
``_single_instance_lock`` copies (non-blocking ``LOCK_EX`` that reports a
``RESOURCE_BUSY`` :class:`AgentToolError` when another process already holds
the lock) that were re-implemented per module. Callers bind private aliases so
their call sites keep the local name they already use, e.g.::

    from src.application.file_locks import exclusive_lock as _exclusive_lock
    from src.application.file_locks import single_instance_lock
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import stat
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from src.application.agent_tool_contracts import AgentToolError

_TRANSITION_LOCK_TOKEN_ENV = "OM_TRANSITION_LOCK_TOKEN"
_TRANSITION_LOCK_RUNTIME_ENV = "OM_TRANSITION_LOCK_RUNTIME_ROOT"
_ACTIVE_TRANSITION_GUARDS: ContextVar[frozenset[tuple[int, int]]] = ContextVar(
    "om_active_transition_guards",
    default=frozenset(),
)
_ACTIVE_TRANSITION_TOKENS: ContextVar[dict[str, tuple[str, tuple[int, int]]]] = ContextVar(
    "om_active_transition_tokens",
    default={},
)
_INHERITED_TOKEN_MUTEX = threading.Lock()
_CLAIMED_INHERITED_TOKENS: dict[tuple[str, str], tuple[int, int]] = {}


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def single_instance_lock(
    lock_path: str | os.PathLike[str] | None,
    *,
    busy_message: str,
) -> Any:
    raw = str(lock_path or "").strip()
    if not raw:
        yield
        return
    path = Path(raw).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AgentToolError(
                code="RESOURCE_BUSY",
                message=busy_message,
                details={"lock_path": str(path)},
            ) from exc
        # R1-11: Verify the flocked descriptor still matches the current path inode (reject rename/swap).
        try:
            fd_stat = os.fstat(handle.fileno())
            path_stat = path.lstat()
        except OSError as exc:
            raise AgentToolError(
                code="RESOURCE_BUSY",
                message=f"{busy_message} (lock file identity unavailable)",
                details={"lock_path": str(path)},
            ) from exc
        if not stat.S_ISREG(path_stat.st_mode) or (fd_stat.st_dev, fd_stat.st_ino) != (
            path_stat.st_dev,
            path_stat.st_ino,
        ):
            raise AgentToolError(
                code="RESOURCE_BUSY",
                message=f"{busy_message} (lock file inode changed)",
                details={"lock_path": str(path)},
            )
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _guard_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_dev, st.st_ino)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _guard_is_locked_by_another_process(
    guard_path: Path,
    *,
    expected_ident: tuple[int, int] | None = None,
) -> bool:
    try:
        fd = os.open(str(guard_path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fd_stat = os.fstat(fd)
            path_stat = guard_path.lstat()
        except OSError:
            return False
        if not stat.S_ISREG(path_stat.st_mode):
            return False
        fd_ident = (fd_stat.st_dev, fd_stat.st_ino)
        if fd_ident != (path_stat.st_dev, path_stat.st_ino):
            return False
        if expected_ident is not None and fd_ident != expected_ident:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
    finally:
        os.close(fd)


def _write_owner_token(owner_path: Path, payload: dict[str, Any]) -> None:
    owner_path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(str(owner_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _remove_owner_token(owner_path: Path, token_sha256: str) -> None:
    try:
        st = owner_path.lstat()
        if not stat.S_ISREG(st.st_mode):
            return
        parsed = json.loads(owner_path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and hmac.compare_digest(str(parsed.get("token_sha256") or ""), token_sha256):
            # Overwrite with empty JSON object instead of unlinking so lock files stay stable.
            _write_owner_token(owner_path, {})
    except (OSError, ValueError):
        pass


def detect_legacy_upgrade_lock_holder(runtime_root: str | os.PathLike[str]) -> bool:
    """Return True when another process holds upgrade.lock.guard without a verified Plan B child token."""
    runtime = Path(runtime_root).expanduser().resolve()
    guard_path = runtime / "locks" / "upgrade.lock.guard"
    ident = _guard_identity(guard_path)
    if ident is None:
        return False
    if ident in _ACTIVE_TRANSITION_GUARDS.get():
        return False
    if _verify_inherited_transition_lock(runtime, guard_path) is not None:
        return False
    if not _guard_is_locked_by_another_process(guard_path, expected_ident=ident):
        return False
    return True


def find_legacy_upgrade_lock_for_target(target_dir: str | os.PathLike[str]) -> Path | None:
    """Return the runtime_root if an older OM controller holds upgrade.lock.guard targeting target_dir."""
    try:
        resolved_target = Path(target_dir).expanduser().resolve()
    except OSError:
        return None
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            return
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)

    env_rt = str(os.environ.get("OM_RUNTIME_ROOT") or "").strip()
    env_rt_resolved: Path | None = None
    if env_rt:
        try:
            env_rt_resolved = Path(env_rt).expanduser().resolve()
            _add(env_rt_resolved)
        except OSError:
            env_rt_resolved = None
    _add(Path("/var/lib/options-monitor"))
    try:
        _add(Path.home() / "Library" / "Application Support" / "options-monitor")
    except OSError:
        pass
    stop_dirs = {
        Path("/"),
        Path("/tmp"),
        Path("/private/tmp"),
        Path("/var"),
        Path("/private/var"),
        Path("/Users"),
        Path("/home"),
    }
    try:
        stop_dirs.add(Path.home().resolve())
    except OSError:
        pass
    cur = resolved_target.parent
    for _ in range(4):
        if cur in stop_dirs or cur.parent == cur:
            break
        try:
            if cur.is_dir():
                for child in cur.iterdir():
                    if child.is_dir() and not child.is_symlink() and (child / "locks" / "upgrade.lock.guard").is_file():
                        _add(child)
        except OSError:
            pass
        cur = cur.parent

    for rt in candidates:
        if not (rt / "locks" / "upgrade.lock.guard").is_file():
            continue
        if not detect_legacy_upgrade_lock_holder(rt):
            continue
        status_path = rt / "upgrade_status.json"
        matched_target = False
        if status_path.is_file():
            try:
                status_doc = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                status_doc = None
            if isinstance(status_doc, dict):
                st = str(status_doc.get("status") or "").strip()
                raw_tdir = str(status_doc.get("target_dir") or "").strip()
                if st in {"runtime_preparing", "runtime_prepared", "switching"}:
                    if raw_tdir:
                        try:
                            if Path(raw_tdir).expanduser().resolve() == resolved_target:
                                matched_target = True
                        except OSError:
                            pass
                    elif env_rt_resolved is not None and rt == env_rt_resolved:
                        matched_target = True
        elif env_rt_resolved is not None and rt == env_rt_resolved:
            matched_target = True
        if matched_target:
            return rt
    return None


def _verify_inherited_transition_lock(runtime: Path, guard_path: Path) -> tuple[str, tuple[int, int], str] | None:
    env_token = str(os.environ.get(_TRANSITION_LOCK_TOKEN_ENV) or "").strip()
    env_runtime = str(os.environ.get(_TRANSITION_LOCK_RUNTIME_ENV) or "").strip()
    if not env_token or not env_runtime:
        return None
    try:
        if Path(env_runtime).expanduser().resolve() != runtime:
            return None
    except OSError:
        return None
    owner_path = guard_path.with_name("upgrade.lock.owner")
    try:
        owner_stat = owner_path.lstat()
        if not stat.S_ISREG(owner_stat.st_mode):
            return None
        owner_data = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(owner_data, dict):
        return None
    owner_pid = owner_data.get("pid")
    # Same-process re-entrancy must use the thread-scoped ContextVar only; never bypass via os.environ.
    if type(owner_pid) is not int or owner_pid == os.getpid() or not _pid_alive(owner_pid):
        return None
    if str(owner_data.get("runtime_root") or "") != str(runtime):
        return None
    stored_hash = str(owner_data.get("token_sha256") or "")
    env_hash = hashlib.sha256(env_token.encode("utf-8")).hexdigest()
    if len(stored_hash) != 64 or not hmac.compare_digest(stored_hash, env_hash):
        return None
    guard_ident = _guard_identity(guard_path)
    if guard_ident is None:
        return None
    if (owner_data.get("guard_dev"), owner_data.get("guard_ino")) != guard_ident:
        return None
    if not _guard_is_locked_by_another_process(guard_path, expected_ident=guard_ident):
        return None
    return env_token, guard_ident, stored_hash


def transition_lock_child_env(runtime_root: str | os.PathLike[str]) -> dict[str, str]:
    """Return env variables allowing a verified child process to reuse the active transition lock."""
    runtime = str(Path(runtime_root).expanduser().resolve())
    entry = _ACTIVE_TRANSITION_TOKENS.get().get(runtime)
    if entry is None:
        return {}
    token, _ident = entry
    return {
        _TRANSITION_LOCK_TOKEN_ENV: token,
        _TRANSITION_LOCK_RUNTIME_ENV: runtime,
    }


@contextmanager
def register_held_transition_guard(
    guard_path: Path,
    *,
    runtime_root: str | os.PathLike[str] | None = None,
) -> Iterator[None]:
    """Register an already-acquired transition guard for nested calls and verified child processes."""
    runtime = Path(runtime_root).expanduser().resolve() if runtime_root is not None else guard_path.parent.parent.resolve()
    ident = _guard_identity(guard_path)
    if ident is None:
        yield
        return
    token = secrets.token_hex(16)
    token_sha256 = hashlib.sha256(token.encode("utf-8")).hexdigest()
    owner_path = guard_path.with_name("upgrade.lock.owner")
    _write_owner_token(
        owner_path,
        {
            "pid": os.getpid(),
            "token_sha256": token_sha256,
            "guard_dev": ident[0],
            "guard_ino": ident[1],
            "runtime_root": str(runtime),
        },
    )
    prev_guards = _ACTIVE_TRANSITION_GUARDS.set(_ACTIVE_TRANSITION_GUARDS.get() | {ident})
    next_tokens = dict(_ACTIVE_TRANSITION_TOKENS.get())
    next_tokens[str(runtime)] = (token, ident)
    prev_tokens = _ACTIVE_TRANSITION_TOKENS.set(next_tokens)
    try:
        yield
    finally:
        _ACTIVE_TRANSITION_TOKENS.reset(prev_tokens)
        _ACTIVE_TRANSITION_GUARDS.reset(prev_guards)
        _remove_owner_token(owner_path, token_sha256)


def _detect_live_owner_guard_mismatch(runtime: Path, guard_path: Path) -> bool:
    """Return True when upgrade.lock.owner records a live external holder whose guard inode was renamed/replaced."""
    owner_path = guard_path.with_name("upgrade.lock.owner")
    try:
        owner_stat = owner_path.lstat()
        if not stat.S_ISREG(owner_stat.st_mode):
            return False
        owner_data = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(owner_data, dict):
        return False
    owner_pid = owner_data.get("pid")
    if type(owner_pid) is not int or owner_pid == os.getpid() or not _pid_alive(owner_pid):
        return False
    if str(owner_data.get("runtime_root") or "") != str(runtime):
        return False
    owner_dev = owner_data.get("guard_dev")
    owner_ino = owner_data.get("guard_ino")
    if type(owner_dev) is not int or type(owner_ino) is not int:
        return False
    actual_ident = _guard_identity(guard_path)
    return actual_ident is None or actual_ident != (owner_dev, owner_ino)


@contextmanager
def service_transition_lock(
    runtime_root: str | os.PathLike[str],
    *,
    busy_message: str = "another OM upgrade or service transition is running",
) -> Iterator[None]:
    """Acquire the shared upgrade/service transition guard, reusing an enclosing verified context."""
    runtime = Path(runtime_root).expanduser().resolve()
    guard_path = runtime / "locks" / "upgrade.lock.guard"
    ident = _guard_identity(guard_path)
    if ident is not None and ident in _ACTIVE_TRANSITION_GUARDS.get():
        yield
        return
    inherited = _verify_inherited_transition_lock(runtime, guard_path)
    if inherited is not None:
        env_token, env_ident, token_sha256 = inherited
        # R1-11: Only ONE thread inside an authorized child process may hold an inherited token
        # at a time; sibling threads in the child process are rejected fail-closed with RESOURCE_BUSY.
        claim_key = (str(runtime), token_sha256)
        tid = threading.get_ident()
        with _INHERITED_TOKEN_MUTEX:
            existing = _CLAIMED_INHERITED_TOKENS.get(claim_key)
            if existing is not None and existing[0] != tid:
                raise AgentToolError(
                    code="RESOURCE_BUSY",
                    message=busy_message,
                    details={"lock_path": str(guard_path)},
                )
            _CLAIMED_INHERITED_TOKENS[claim_key] = (tid, (existing[1] if existing else 0) + 1)
        prev_guards = _ACTIVE_TRANSITION_GUARDS.set(_ACTIVE_TRANSITION_GUARDS.get() | {env_ident})
        next_tokens = dict(_ACTIVE_TRANSITION_TOKENS.get())
        next_tokens[str(runtime)] = (env_token, env_ident)
        prev_tokens = _ACTIVE_TRANSITION_TOKENS.set(next_tokens)
        try:
            yield
        finally:
            _ACTIVE_TRANSITION_TOKENS.reset(prev_tokens)
            _ACTIVE_TRANSITION_GUARDS.reset(prev_guards)
            with _INHERITED_TOKEN_MUTEX:
                cur = _CLAIMED_INHERITED_TOKENS.get(claim_key)
                if cur is not None and cur[0] == tid:
                    if cur[1] <= 1:
                        _CLAIMED_INHERITED_TOKENS.pop(claim_key, None)
                    else:
                        _CLAIMED_INHERITED_TOKENS[claim_key] = (tid, cur[1] - 1)
        return
    # R1-11: Before falling back to single_instance_lock, fail closed if a live external owner
    # exists whose guard file was renamed/replaced (never lock a freshly created replacement inode!).
    if _detect_live_owner_guard_mismatch(runtime, guard_path):
        raise AgentToolError(
            code="RESOURCE_BUSY",
            message=f"{busy_message} (active lock guard replaced or renamed)",
            details={"lock_path": str(guard_path)},
        )
    with single_instance_lock(guard_path, busy_message=busy_message):
        if _detect_live_owner_guard_mismatch(runtime, guard_path):
            raise AgentToolError(
                code="RESOURCE_BUSY",
                message=f"{busy_message} (active lock guard replaced or renamed)",
                details={"lock_path": str(guard_path)},
            )
        with register_held_transition_guard(guard_path, runtime_root=runtime):
            yield
