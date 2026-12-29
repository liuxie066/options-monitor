#!/usr/bin/env python3
from __future__ import annotations

"""Small gateway for Futu OpenD integration.

Centralizes:
- futu-api OpenD client creation
- Backward-compatible host/port defaults
- Explicit fail-fast error classification (2FA/auth expired/rate limit)
"""

import ast
import atexit
import builtins
from contextvars import ContextVar
from dataclasses import dataclass, field
import faulthandler
from functools import wraps
from datetime import date
from decimal import Decimal, InvalidOperation
from importlib import metadata as importlib_metadata
from importlib import util as importlib_util
import logging
import math
import multiprocessing
import multiprocessing.connection as _mp_connection
from numbers import Integral
import os
from pathlib import Path
import random
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping
import weakref

from domain.domain.symbol_identity import OPTION_CODE_RE
from src.infrastructure.fetch_control import (
    SUPERVISED_SUBPROCESS_PARENT_ENV as SUPERVISED_SUBPROCESS_PARENT_ENV,
    _FetchControlTimeout,
    check_fetch_control,
    wait_fetch_control,
)
from src.infrastructure.opend_retcodes import OpenDRetCode, classify_opend_error
from src.infrastructure.net_port import port_open
from src.infrastructure.futu_dataframe import futu_dataframe_records


LOG = logging.getLogger(__name__)

FUTU_QUERY_CONNECT_TIMEOUT_SEC = 8.0
# SDK response timers do not bound waits on its context lock or close().
FUTU_QUERY_TIMEOUT_SEC = 15.0
FUTU_ACCOUNT_CANDIDATE_LIMIT = 20

FUTU_EARNINGS_CALENDAR_MIN_VERSION = "10.9.6908"
FUTU_EARNINGS_CALENDAR_CAPABILITY = "get_earnings_calendar"
FUTU_EARNINGS_CALENDAR_UNSUPPORTED_REASON = "opend_earnings_calendar_unsupported"
FUTU_EXPIRY_ORDER_ORIGIN_EVIDENCE = "futu_zero_price_expiry_shape.v2"


def _futu_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _is_native_futu_expiry_order(row: dict[str, Any]) -> bool:
    """Identify a zero-price option close on expiration day or the next day."""

    code = str(
        row.get("code")
        or row.get("stock_code")
        or row.get("symbol")
        or ""
    ).strip().upper()
    match = OPTION_CODE_RE.fullmatch(code)
    if match is None or match.group("market") not in {"HK", "US"}:
        return False
    expiration_ymd = (
        f"20{match.group('yy')}-{match.group('mm')}-{match.group('dd')}"
    )
    created_ymd = str(row.get("create_time") or "").strip()[:10]
    try:
        created_date = date.fromisoformat(created_ymd)
        day_offset = (created_date - date.fromisoformat(expiration_ymd)).days
    except ValueError:
        return False
    if created_date.isoformat() != created_ymd:
        return False
    quantity = _futu_decimal(row.get("qty") or row.get("quantity"))
    dealt_quantity = _futu_decimal(
        row.get("dealt_qty")
        or row.get("fill_qty")
        or row.get("filled_qty")
    )
    return (
        bool(str(row.get("order_id") or "").strip())
        and day_offset in (0, 1)
        and str(
            row.get("trd_side")
            or row.get("side")
            or row.get("trade_side")
            or ""
        ).strip().upper()
        in {"BUY_BACK", "SELL"}
        and str(row.get("order_type") or "").strip().upper() == "NORMAL"
        and str(row.get("order_status") or "").strip().upper()
        == "FILLED_ALL"
        and _futu_decimal(row.get("price")) == 0
        and _futu_decimal(row.get("dealt_avg_price")) == 0
        and quantity is not None
        and quantity > 0
        and dealt_quantity == quantity
        and not str(row.get("last_err_msg") or "").strip()
        and not str(row.get("remark") or "").strip()
    )


def _annotate_futu_history_order_receipt(result: Any) -> Any:
    """Add an auditable internal origin only to exact native expiry rows."""

    if not isinstance(result, dict) or not isinstance(result.get("rows"), list):
        return result
    changed = False
    rows: list[Any] = []
    for item in result["rows"]:
        if not isinstance(item, dict):
            rows.append(item)
            continue
        row = item
        explicit_origin = str(
            row.get("order_origin")
            or row.get("source")
            or row.get("order_source")
            or ""
        ).strip()
        if (
            not isinstance(row.get("is_broker_auto"), bool)
            and not explicit_origin
            and _is_native_futu_expiry_order(row)
        ):
            row = dict(row)
            row["order_origin"] = "broker_auto"
            row["order_origin_evidence"] = FUTU_EXPIRY_ORDER_ORIGIN_EVIDENCE
            changed = True
        rows.append(row)
    if not changed:
        return result
    annotated = dict(result)
    annotated["rows"] = rows
    return annotated


def _numeric_version(value: Any) -> tuple[int, ...]:
    parts: list[int] = []
    for raw_part in str(value or "").strip().split("."):
        digits = ""
        for character in raw_part:
            if not character.isdigit():
                break
            digits += character
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def _version_at_least(value: Any, minimum: str) -> bool:
    observed = _numeric_version(value)
    required = _numeric_version(minimum)
    if not observed or not required:
        return False
    width = max(len(observed), len(required))
    return observed + (0,) * (width - len(observed)) >= required + (0,) * (width - len(required))


def _normalize_trade_date_market(value: Any) -> Any:
    """Map an internal market label to futu TradeDateMarket; pass enums through.

    Fails fast on unknown values instead of letting OpenD return a generic
    parameter error detached from the original label.

    TradeDateMarket members are plain string constants (e.g. ``US = 'US'``),
    so the normalized form is the uppercase string itself; importing futu is
    deliberately avoided here because it can fail on log-file setup.
    """

    if value in (None, ""):
        return value
    name = str(value).strip().upper()
    known = {
        "NONE": "N/A",
        "HK": "HK",
        "US": "US",
        "CN": "CN",
        "NT": "NT",
        "ST": "ST",
        "JP_FUTURE": "JP_FUTURE",
        "SG_FUTURE": "SG_FUTURE",
    }
    if name in known.values() or name in known:
        return known.get(name, name)
    raise ValueError(f"unsupported trade date market: {value!r}")


def _futu_package_root() -> Path | None:
    try:
        spec = importlib_util.find_spec("futu")
    except Exception:
        return None
    locations = getattr(spec, "submodule_search_locations", None) if spec is not None else None
    if not locations:
        return None
    for raw_path in locations:
        path = Path(str(raw_path)).resolve()
        if path.is_dir():
            return path
    return None


def _open_quote_context_has_earnings_calendar(package_root: Path | None) -> bool:
    if package_root is None:
        return False
    source_path = Path(package_root) / "quote" / "open_quote_context.py"
    try:
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError):
        return False
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "OpenQuoteContext":
            continue
        return any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == FUTU_EARNINGS_CALENDAR_CAPABILITY
            for item in node.body
        )
    return False


def inspect_futu_sdk_earnings_calendar_capability(
    *,
    package_root: Path | None = None,
    installed_version: str | None = None,
) -> dict[str, Any]:
    """Inspect the installed SDK without importing it or creating Futu log files."""

    root = Path(package_root).resolve() if package_root is not None else _futu_package_root()
    version = str(installed_version or "").strip()
    if not version:
        try:
            version = importlib_metadata.version("futu-api")
        except importlib_metadata.PackageNotFoundError:
            version = ""
    installed = root is not None and bool(version)
    version_supported = installed and _version_at_least(
        version,
        FUTU_EARNINGS_CALENDAR_MIN_VERSION,
    )
    method_available = _open_quote_context_has_earnings_calendar(root)
    supported = bool(installed and version_supported and method_available)
    if not installed:
        reason_code = "futu_api_missing"
    elif not version_supported:
        reason_code = "futu_api_version_too_old"
    elif not method_available:
        reason_code = FUTU_EARNINGS_CALENDAR_UNSUPPORTED_REASON
    else:
        reason_code = None
    return {
        "supported": supported,
        "installed": installed,
        "installed_version": version or None,
        "minimum_version": FUTU_EARNINGS_CALENDAR_MIN_VERSION,
        "method_available": method_available,
        "capability": FUTU_EARNINGS_CALENDAR_CAPABILITY,
        "reason_code": reason_code,
    }


def _ensure_futu_api_importable() -> None:
    try:
        import futu  # noqa: F401
    except Exception as exc:
        raise ModuleNotFoundError("No module named 'futu'") from exc
    # Futu binds a stdout handler at import. Keep SDK diagnostics off JSON stdout,
    # including disconnect logs from workers that outlive a tool's deadline.
    # Preserve file sinks and operator-installed custom streams.
    for handler in logging.getLogger("FTConsoleLog").handlers:
        if (isinstance(handler, logging.StreamHandler)
                and not isinstance(handler, logging.FileHandler)
                and (handler.stream is sys.stdout or handler.stream is sys.__stdout__)):
            handler.setStream(sys.stderr)


_FETCH_CONTROL: ContextVar[tuple[Any, Any] | None] = ContextVar("futu_fetch_control", default=None)
_SDK_WORKER_OWNER: tuple[int, float] | None = None
_SUPERVISED_SUBPROCESS_PARENT_ENV = SUPERVISED_SUBPROCESS_PARENT_ENV
_REPO_ROOT = str(Path(__file__).resolve().parents[2])
_ORIGINAL_MP_GET_CONTEXT = multiprocessing.get_context
_LIVE_SUBPROCESS_QUERY_WORKERS: weakref.WeakSet[_SubprocessQueryProcess] = weakref.WeakSet()
_LIVE_SUBPROCESS_QUERY_WORKERS_LOCK = threading.Lock()


def _terminate_live_subprocess_query_workers() -> None:
    with _LIVE_SUBPROCESS_QUERY_WORKERS_LOCK:
        workers = list(_LIVE_SUBPROCESS_QUERY_WORKERS)
    alive: list[_SubprocessQueryProcess] = []
    for worker in workers:
        if worker.is_alive():
            worker.terminate()
            alive.append(worker)
    deadline = time.monotonic() + 0.5
    for worker in alive:
        remaining = max(0.0, deadline - time.monotonic())
        worker.join(timeout=remaining)
        if worker.is_alive():
            worker.kill()
            worker.join(timeout=0.5)


atexit.register(_terminate_live_subprocess_query_workers)


def _is_supervised_subprocess_worker() -> bool:
    raw = os.environ.get(_SUPERVISED_SUBPROCESS_PARENT_ENV)
    if not raw:
        return False
    try:
        parent_pid = int(raw)
    except ValueError:
        return False
    return parent_pid > 1 and parent_pid == os.getppid() and parent_pid != os.getpid()


def own_futu_sdk_in_current_worker(*, deadline: float) -> None:
    """Use the caller's disposable process as the SDK isolation boundary.

    Only the attribution/prefetch spawn entries opt in: their parents enforce
    the deadline and reap this entire process, including SDK-owned threads.
    Process-wide ownership also covers the prefetch worker's query threads.
    """
    global _SDK_WORKER_OWNER
    is_daemon_worker = (
        multiprocessing.current_process().daemon
        and multiprocessing.parent_process() is not None
    )
    if ((not is_daemon_worker and not _is_supervised_subprocess_worker())
            or threading.current_thread() is not threading.main_thread()):
        raise RuntimeError("SDK ownership requires a supervised daemon worker entry")
    if not math.isfinite(deadline):
        raise ValueError("SDK worker deadline must be finite")
    check_fetch_control(deadline)
    owner = (os.getpid(), deadline)
    if _SDK_WORKER_OWNER is not None and _SDK_WORKER_OWNER != owner:
        raise RuntimeError("SDK worker ownership is already bound")
    _SDK_WORKER_OWNER = owner


def _sdk_worker_deadline(deadline: float | None) -> float | None:
    owner = _SDK_WORKER_OWNER
    if owner is not None and owner[0] == os.getpid():
        return owner[1] if deadline is None else min(deadline, owner[1])
    return deadline


def _with_fetch_control(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def call(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("deadline") is None and kwargs.get("cancelled") is None:
            return fn(*args, **kwargs)
        token = _FETCH_CONTROL.set((kwargs.get("deadline"), kwargs.get("cancelled")))
        try:
            return fn(*args, **kwargs)
        finally:
            _FETCH_CONTROL.reset(token)

    return call


def _send_worker_error(connection: Any, exc: BaseException) -> None:
    connection.send(("error", (type(exc).__name__, str(exc))))


def _futu_query_worker(connection: Any, kind: str, kwargs: dict[str, Any], factory: Any) -> None:
    """Own the SDK's global network manager and locks in a killable process."""
    trace = None
    context = None
    try:
        trace_path = os.environ.get("OM_TICK_HANG_TRACEBACK_PATH")
        if trace_path:
            path = Path(trace_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            trace = path.open("a", encoding="utf-8")
        faulthandler.register(signal.SIGUSR1, file=trace or sys.stderr, all_threads=True)
        context = factory(kind, kwargs)
        connection.send(("ready", tuple(name for name in dir(context) if callable(getattr(context, name)))))
        while True:
            name, args, call_kwargs = connection.recv()
            try:
                result = getattr(context, name)(*args, **call_kwargs)
                connection.send(("result", result))
            except BaseException as exc:
                _send_worker_error(connection, exc)
            if name == "close":
                break
    except EOFError:
        pass
    except BaseException as exc:
        try:
            _send_worker_error(connection, exc)
        except (OSError, EOFError):
            pass
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        connection.close()
        if trace is not None:
            trace.close()


class _SubprocessQueryProcess:
    """Process adapter for subprocess.Popen matching multiprocessing.Process hooks."""

    def __init__(self, popen: subprocess.Popen[bytes], sentinel_r: int) -> None:
        self._popen = popen
        self._sentinel_r: int | None = sentinel_r
        with _LIVE_SUBPROCESS_QUERY_WORKERS_LOCK:
            _LIVE_SUBPROCESS_QUERY_WORKERS.add(self)

    @property
    def pid(self) -> int | None:
        return self._popen.pid

    @property
    def sentinel(self) -> int:
        if self._sentinel_r is None:
            raise ValueError("process sentinel is closed")
        return self._sentinel_r

    def is_alive(self) -> bool:
        return self._popen.poll() is None

    def terminate(self) -> None:
        try:
            self._popen.terminate()
        except ProcessLookupError:
            pass

    def kill(self) -> None:
        try:
            self._popen.kill()
        except ProcessLookupError:
            pass

    def join(self, timeout: float | None = None) -> None:
        try:
            self._popen.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass

    def close(self) -> None:
        fd = self._sentinel_r
        self._sentinel_r = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()


def _query_worker_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop(_SUPERVISED_SUBPROCESS_PARENT_ENV, None)
    existing = env.get("PYTHONPATH") or ""
    entries = [part for part in existing.split(os.pathsep) if part]
    if _REPO_ROOT not in entries:
        env["PYTHONPATH"] = os.pathsep.join([_REPO_ROOT, *entries]) if entries else _REPO_ROOT
    return env


def _run_subprocess_query_worker(conn_fd: int, sentinel_w: int) -> None:
    # Keep sentinel_w open until the OS tears down this process (after any
    # non-daemon SDK threads exit), matching multiprocessing.Process.sentinel.
    try:
        os.set_inheritable(sentinel_w, False)
    except OSError:
        pass
    conn = _mp_connection.Connection(conn_fd)
    try:
        kind, kwargs = conn.recv()
        _futu_query_worker(conn, kind, kwargs, _create_futu_sdk_context)
    except EOFError:
        conn.close()


class _FutuContextProcess:
    def __init__(self, kind: str, kwargs: dict[str, Any], *, factory: Any = None):
        self._lock = threading.Lock()
        self._stopped = False
        self._methods: frozenset[str] = frozenset()
        if (
            factory is None
            and _create_futu_sdk_context is _ORIGINAL_CREATE_FUTU_SDK_CONTEXT
            and multiprocessing.get_context is _ORIGINAL_MP_GET_CONTEXT
            and os.name == "posix"
        ):
            self._start_subprocess_worker(kind, kwargs)
            return
        spawn = multiprocessing.get_context("spawn")
        self._connection, child = spawn.Pipe()
        self._process = spawn.Process(
            target=_futu_query_worker,
            args=(child, kind, kwargs, factory or _create_futu_sdk_context),
            name=f"opend-{kind}",
            daemon=True,
        )
        self._process.start()
        child.close()

    def _start_subprocess_worker(self, kind: str, kwargs: dict[str, Any]) -> None:
        parent_sock: socket.socket | None = None
        child_sock: socket.socket | None = None
        sentinel_r: int | None = None
        sentinel_w: int | None = None
        flags = ["-BS"] if sys.flags.no_site else ["-B"]
        try:
            parent_sock, child_sock = socket.socketpair()
            sentinel_r, sentinel_w = os.pipe()
            child_fd = child_sock.fileno()
            popen = subprocess.Popen(
                [
                    sys.executable,
                    *flags,
                    "-m",
                    "src.infrastructure.futu_gateway",
                    "--query-worker",
                    str(child_fd),
                    str(sentinel_w),
                ],
                pass_fds=(child_fd, sentinel_w),
                env=_query_worker_subprocess_env(),
            )
        except BaseException:
            if parent_sock is not None:
                parent_sock.close()
            if child_sock is not None:
                child_sock.close()
            for fd in (sentinel_r, sentinel_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            raise
        child_sock.close()
        os.close(sentinel_w)
        self._connection = _mp_connection.Connection(parent_sock.detach())
        self._process = _SubprocessQueryProcess(popen, sentinel_r)
        try:
            self._connection.send((kind, kwargs))
        except BaseException:
            self.abort()
            raise

    def _receive(self) -> Any:
        try:
            status, value = self._connection.recv()
        except (EOFError, OSError) as exc:
            raise FutuGatewayTransientError("OpenD query worker disconnected") from exc
        if status == "error":
            name, message = value
            error_type = globals().get(name)
            if isinstance(error_type, type) and issubclass(error_type, FutuGatewayError):
                raise error_type(message)
            error_type = getattr(builtins, name, RuntimeError)
            if not isinstance(error_type, type) or not issubclass(error_type, BaseException):
                error_type = RuntimeError
            raise error_type(message)
        return value

    def wait_ready(self) -> None:
        self._methods = frozenset(self._receive())

    def __getattr__(self, name: str) -> Any:
        if name not in self._methods:
            raise AttributeError(f"OpenD context has no method {name}")

        def call(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                try:
                    self._connection.send((name, args, kwargs))
                except (OSError, EOFError) as exc:
                    raise FutuGatewayTransientError("OpenD query worker disconnected") from exc
                return self._receive()
        return call

    def abort(self, *, dump: bool = False) -> None:
        if self._stopped:
            return
        self._stopped = True
        if dump and self._process.is_alive():
            try:
                os.kill(self._process.pid, signal.SIGUSR1)
            except ProcessLookupError:
                pass

        def reap() -> None:
            # Allow a requested stack write, without extending the caller's limit.
            self._process.join(timeout=0.1 if dump else 0.0)
            if self._process.is_alive():
                self._process.terminate()
                self._process.join(timeout=1.0)
            if self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=1.0)
            self._connection.close()

        threading.Thread(target=reap, name="opend-process-reaper", daemon=True).start()

    def close(self) -> None:
        if self._stopped:
            return
        try:
            self.__getattr__("close")()
        finally:
            self.abort()


def _start_futu_query_context(
    kind: str, kwargs: dict[str, Any], *, deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    deadline = _sdk_worker_deadline(deadline)
    check_fetch_control(deadline, cancelled)
    if _SDK_WORKER_OWNER is not None and _SDK_WORKER_OWNER[0] == os.getpid():
        return _FutuQueryContext(
            _create_futu_sdk_context(kind, kwargs), deadline=deadline, cancelled=cancelled,
        )
    if multiprocessing.current_process().daemon or _is_supervised_subprocess_worker():
        raise RuntimeError("SDK query requires explicit supervised worker ownership")
    remote = _FutuContextProcess(kind, kwargs)
    context = _FutuQueryContext(remote, deadline=deadline, cancelled=cancelled)
    try:
        context._call("connect", remote.wait_ready)
    except BaseException:
        remote.abort()
        raise
    return context


class _FutuQueryContext:
    """Bound SDK calls without reusing a context whose worker was abandoned."""

    def __init__(self, context: Any, *, deadline: float | None, cancelled: Callable[[], bool] | None):
        self._context = context
        self._deadline = deadline
        self._cancelled = cancelled
        self._unavailable: str | None = None
        self._closed = False
        self.last_used_monotonic = time.monotonic()

    def _abandon(self, reason: str) -> None:
        self._unavailable = reason
        if isinstance(self._context, _FutuContextProcess):
            self._context.abort(dump=True)
            self._closed = True
            return
        if not self._closed:
            self._closed = True
            # SDK close() takes the same lock as synchronous queries. Never wait
            # for that lock on the caller after abandoning a blocked query.
            def cleanup() -> None:
                try:
                    self._context.close()
                except Exception:
                    LOG.debug("Abandoned OpenD context cleanup failed", exc_info=True)

            threading.Thread(target=cleanup, name="opend-abandoned-close", daemon=True).start()

    def _call(self, name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        # Cleanup must still run after a caller's deadline or cancellation.
        controls = _FETCH_CONTROL.get()
        deadline, cancelled = controls if controls is not None else (self._deadline, self._cancelled)
        if name == "close":
            deadline, cancelled = None, None
        deadline = _sdk_worker_deadline(deadline)
        check_fetch_control(deadline, cancelled)
        if self._unavailable is not None:
            raise FutuGatewayTransientError(self._unavailable)
        if self._closed:
            raise FutuGatewayError("OpenD context is closed")
        finished = threading.Event()
        result: list[Any] = []
        errors: list[BaseException] = []

        def query() -> None:
            try:
                result.append(fn(*args, **kwargs))
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        timeout = FUTU_QUERY_CONNECT_TIMEOUT_SEC if name == "connect" else FUTU_QUERY_TIMEOUT_SEC
        end = time.monotonic() + timeout
        threading.Thread(target=query, name=f"opend-{name}", daemon=True).start()
        try:
            while True:
                check_fetch_control(deadline, cancelled)
                remaining = end - time.monotonic()
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                if finished.wait(max(0.0, min(remaining, 0.05))):
                    break
                if time.monotonic() >= end:
                    reason = f"OpenD query timeout: {name} exceeded {timeout:g}s; context discarded"
                    if name == "close":
                        self._closed = True  # The existing close worker owns cleanup.
                    self._abandon(reason)
                    raise FutuGatewayTransientError(reason)
        except TimeoutError:
            self._abandon(f"OpenD query abandoned: {name}")
            raise
        finally:
            self.last_used_monotonic = time.monotonic()
        if errors:
            raise errors[0]
        return result[0]

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._context, name)
        if callable(value):
            return lambda *args, **kwargs: self._call(name, value, *args, **kwargs)
        return value

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._call("close", self._context.close)
        except FutuGatewayTransientError:
            LOG.warning("OpenD context close timed out; cleanup continues in background")
        finally:
            self._closed = True


def _wait_for_futu_context(context: Any, *, host: str, port: int, deadline: float | None = None, cancelled: Callable[[], bool] | None = None) -> Any:
    try:
        check_fetch_control(deadline, cancelled)
        timeout = FUTU_QUERY_CONNECT_TIMEOUT_SEC if deadline is None else min(FUTU_QUERY_CONNECT_TIMEOUT_SEC, max(0.0, deadline - time.monotonic()))
        context.set_sync_query_connect_timeout(timeout)
        connect_deadline = time.monotonic() + FUTU_QUERY_CONNECT_TIMEOUT_SEC
        while True:
            check_fetch_control(deadline, cancelled)
            if context.get_sync_conn_id():
                break
            if time.monotonic() >= connect_deadline:
                raise FutuGatewayTransientError(f"OpenD connect timeout: {host}:{port}")
            wait_fetch_control(0.05, deadline=deadline, cancelled=cancelled)
        check_fetch_control(deadline, cancelled)
        return context
    except BaseException:
        try:
            context.close()
        except Exception:
            pass
        raise


def build_futu_quote_context(
    *, host: str, port: int, deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    before_request: Callable[[], None] | None = None,
) -> Any:
    """Create a quote context with bounded handshake and reconnect waits."""

    check_fetch_control(deadline, cancelled)
    from src.application.plugin_runtime import require_plugin

    require_plugin("market-opend")
    _ensure_futu_api_importable()

    check_fetch_control(deadline, cancelled)
    if before_request is not None:
        before_request()
    probe = {} if deadline is None else {"timeout": min(.8, max(0.0, deadline - time.monotonic()))}
    reachable = port_open(host, port, **probe)
    check_fetch_control(deadline, cancelled)
    if not reachable:
        raise FutuGatewayUnreachableError(f"OpenD unreachable: {host}:{port}")
    if before_request is not None:
        before_request()
    return _start_futu_query_context(
        "quote", {"host": host, "port": port}, deadline=deadline, cancelled=cancelled,
    )


def build_futu_trade_context(
    *, host: str, port: int, is_encrypt: bool | None = None,
    on_init_connect_error: Callable[[str], None] | None = None,
    deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
) -> Any:
    check_fetch_control(deadline, cancelled)
    from src.application.plugin_runtime import require_plugin

    require_plugin("broker-futu")
    _ensure_futu_api_importable()
    check_fetch_control(deadline, cancelled)
    probe = {} if deadline is None else {"timeout": min(.8, max(0.0, deadline - time.monotonic()))}
    reachable = port_open(host, port, **probe)
    check_fetch_control(deadline, cancelled)
    if not reachable:
        raise FutuGatewayUnreachableError(f"OpenD unreachable: {host}:{port}")
    if on_init_connect_error is not None:
        # The separate trade-push service owns in-process event callbacks.
        return _FutuQueryContext(
            _build_futu_trade_context_local(
                host=host, port=port, is_encrypt=is_encrypt,
                on_init_connect_error=on_init_connect_error,
            ),
            deadline=None, cancelled=None,
        )
    return _start_futu_query_context(
        "trade", {"host": host, "port": port, "is_encrypt": is_encrypt},
        deadline=deadline, cancelled=cancelled,
    )


def _create_futu_sdk_context(kind: str, kwargs: dict[str, Any]) -> Any:
    if kind == "trade":
        return _build_futu_trade_context_local(**kwargs)
    _ensure_futu_api_importable()
    import futu

    context = futu.OpenQuoteContext(**kwargs, is_async_connect=True)
    return _wait_for_futu_context(context, host=kwargs["host"], port=kwargs["port"])


_ORIGINAL_CREATE_FUTU_SDK_CONTEXT = _create_futu_sdk_context


def _build_futu_trade_context_local(
    *, host: str, port: int, is_encrypt: bool | None = None,
    on_init_connect_error: Callable[[str], None] | None = None,
) -> Any:
    from src.application.plugin_runtime import require_plugin

    require_plugin("broker-futu")
    _ensure_futu_api_importable()
    import futu

    if not port_open(host, port):
        raise FutuGatewayUnreachableError(f"OpenD unreachable: {host}:{port}")

    observing_initialization = True

    class AsyncOpenSecTradeContext(futu.OpenSecTradeContext):
        def _init_connect_sync(self):
            # shortcut: verify async hooks and the InitConnect (ret, msg) contract on SDK upgrades.
            if getattr(self, "_om_initial_connect", True):
                self._om_initial_connect = False
                self.set_sync_query_connect_timeout(FUTU_QUERY_CONNECT_TIMEOUT_SEC)
                self._wait_reconnect(0)
                return futu.RET_OK
            return super()._init_connect_sync()

        def _send_init_connect_sync(self):
            result = super()._send_init_connect_sync()
            ret, message = result
            if observing_initialization and on_init_connect_error is not None and ret != futu.RET_OK:
                on_init_connect_error(message)
            return result

    kwargs = {"host": host, "port": port}
    if is_encrypt is not None:
        kwargs["is_encrypt"] = is_encrypt
    try:
        context = AsyncOpenSecTradeContext(**kwargs)
        return _wait_for_futu_context(context, host=host, port=port)
    finally:
        observing_initialization = False


class _FutuAPIBackend:
    def __init__(self, *, host: str, port: int) -> None:
        self.host = str(host)
        self.port = int(port)
        self._quote_client = None
        self._trade_client = None

    def _ensure_quote_client(
        self, *, deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
        before_request: Callable[[], None] | None = None,
    ) -> Any:
        check_fetch_control(deadline, cancelled)
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        if self._quote_client is None:
            controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
            if before_request is not None:
                controls["before_request"] = before_request
            self._quote_client = build_futu_quote_context(host=self.host, port=self.port, **controls)
            LOG.info(
                "futu_sdk_client_created event=client_created capability=quote host=%s port=%s",
                self.host,
                self.port,
            )
        return self._quote_client

    def _ensure_trade_client(
        self, *, deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        check_fetch_control(deadline, cancelled)
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        if self._trade_client is None:
            controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
            self._trade_client = build_futu_trade_context(host=self.host, port=self.port, **controls)
            LOG.info(
                "futu_sdk_client_created event=client_created capability=broker host=%s port=%s",
                self.host,
                self.port,
            )
        return self._trade_client

    def _ensure_clients(self) -> tuple[Any, Any]:
        """Backward-compatible combined access; capability paths do not use it."""
        self._ensure_quote_client()
        self._ensure_trade_client()
        return self._quote_client, self._trade_client


class _FutuAPIClient:
    def __init__(self, backend: Any, *, is_option_chain_cache_enabled: bool) -> None:
        self.backend = backend
        self.is_option_chain_cache_enabled = bool(is_option_chain_cache_enabled)

    def _quote(self) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        ensure = getattr(self.backend, "_ensure_quote_client", None)
        if callable(ensure):
            control = _FETCH_CONTROL.get()
            kwargs = {}
            if control is not None and isinstance(self.backend, _FutuAPIBackend):
                deadline, cancelled = control
                if deadline is not None or cancelled is not None:
                    kwargs = {"deadline": deadline, "cancelled": cancelled}
            return ensure(**kwargs)
        quote, _trade = self.backend._ensure_clients()
        return quote

    def _trade(self) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        ensure = getattr(self.backend, "_ensure_trade_client", None)
        if callable(ensure):
            control = _FETCH_CONTROL.get()
            kwargs = {}
            if control is not None and isinstance(self.backend, _FutuAPIBackend):
                deadline, cancelled = control
                if deadline is not None or cancelled is not None:
                    kwargs = {"deadline": deadline, "cancelled": cancelled}
            return ensure(**kwargs)
        _quote, trade = self.backend._ensure_clients()
        return trade

    @staticmethod
    def _trade_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
        """Adapt canonical string account ids to the Futu SDK wire type."""

        params = dict(kwargs or {})
        raw_account_id = params.get("acc_id")
        if raw_account_id is None:
            return params
        if isinstance(raw_account_id, bool):
            raise ValueError("Futu acc_id must be a lossless integer")
        if isinstance(raw_account_id, Integral):
            params["acc_id"] = int(raw_account_id)
            return params
        if isinstance(raw_account_id, str):
            stripped = raw_account_id.strip()
            try:
                parsed = int(stripped)
            except (TypeError, ValueError) as exc:
                raise ValueError("Futu acc_id must be a lossless integer") from exc
            if str(parsed) != stripped:
                raise ValueError("Futu acc_id must be a lossless integer")
            params["acc_id"] = parsed
            return params
        raise ValueError("Futu acc_id must be a lossless integer")

    @staticmethod
    def _unwrap(result: Any) -> Any:
        try:
            import futu
            ret_ok = futu.RET_OK
        except Exception:
            ret_ok = 0
        if isinstance(result, tuple) and len(result) >= 2:
            ret, data = result[0], result[1]
            if ret not in (ret_ok, 0, None):
                raise RuntimeError(data)
            return data
        return result

    @staticmethod
    def _rows(value: Any, *, strict: bool = False) -> list[dict[str, Any]]:
        if strict:
            records = futu_dataframe_records(value) if callable(getattr(value, "to_dict", None)) else value
            if (not isinstance(records, (list, tuple))
                    or any(not isinstance(item, dict) for item in records)):
                raise ValueError("Futu complete query rows are incomplete or malformed")
            return [dict(item) for item in records]
        if value is None:
            return []
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            try:
                rows = futu_dataframe_records(value)
            except TypeError:
                rows = to_dict()
            if isinstance(rows, list):
                return [
                    dict(item)
                    for item in rows
                    if isinstance(item, dict)
                ]
            if isinstance(rows, dict):
                return [dict(rows)]
        if isinstance(value, list):
            return [
                dict(item)
                for item in value
                if isinstance(item, dict)
            ]
        if isinstance(value, tuple):
            return [
                dict(item)
                for item in value
                if isinstance(item, dict)
            ]
        if isinstance(value, dict):
            return [dict(value)]
        return []

    def _query_with_coverage(
        self,
        method: Any,
        *,
        paginated: bool,
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        """Return rows plus explicit coverage evidence for settlement checks."""

        try:
            import futu
            ret_ok = futu.RET_OK
        except Exception:
            ret_ok = 0
        query = {
            key: value
            for key, value in self._trade_kwargs(kwargs).items()
            if value is not None
        }
        rows: list[dict[str, Any]] = []
        pages = 0
        page_req_key = query.pop("page_req_key", None)
        seen_page_keys = [] if page_req_key in (None, "", b"") else [page_req_key]
        while True:
            call_kwargs = dict(query)
            if page_req_key not in (None, "", b""):
                call_kwargs["page_req_key"] = page_req_key
            result = method(**call_kwargs)
            pages += 1
            if not isinstance(result, tuple) or len(result) < 2:
                raise ValueError("Futu complete query lacks a success receipt")
            ret, data = result[0], result[1]
            if ret not in (ret_ok, 0):
                raise RuntimeError(data)
            rows.extend(self._rows(data, strict=True))
            next_key = result[2] if len(result) >= 3 else None
            if not paginated and next_key not in (None, "", b""):
                raise ValueError("Futu complete query has unconsumed pagination")
            if not paginated or next_key in (None, "", b""):
                break
            if next_key in seen_page_keys:
                raise RuntimeError("Futu query pagination repeated a page key")
            seen_page_keys.append(next_key)
            if pages >= 100:
                raise RuntimeError(
                    "Futu query pagination exceeded 100 pages"
                )
            page_req_key = next_key
        return {
            "retcode": 0,
            "rows": rows,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": pages,
        }

    def get_option_chain(self, **kwargs: Any) -> Any:
        return self._unwrap(self._quote().get_option_chain(**kwargs))

    def get_snapshot(self, **kwargs: Any) -> Any:
        return self.get_snapshot_with_request_hook(**kwargs)

    def get_snapshot_with_request_hook(
        self, *, before_request: Callable[[], None] | None = None, **kwargs: Any,
    ) -> Any:
        snapshot = self._quote().get_market_snapshot
        if before_request is not None:
            before_request()
        return self._unwrap(snapshot(**kwargs))

    def get_stock_basicinfo(self, **kwargs: Any) -> Any:
        return self._unwrap(self._quote().get_stock_basicinfo(**kwargs))

    def get_market_state(self, **kwargs: Any) -> Any:
        return self._unwrap(self._quote().get_market_state(**kwargs))

    def get_rehab(self, **kwargs: Any) -> Any:
        return self._unwrap(self._quote().get_rehab(**kwargs))

    def get_positions(self, **kwargs: Any) -> Any:
        return self._unwrap(
            self._trade().position_list_query(**self._trade_kwargs(kwargs))
        )

    def get_account_balance(self, **kwargs: Any) -> Any:
        return self._unwrap(
            self._trade().accinfo_query(**self._trade_kwargs(kwargs))
        )

    def get_cash_flows(self, **kwargs: Any) -> Any:
        return self._unwrap(self._trade().get_acc_cash_flow(**self._trade_kwargs(kwargs)))

    def get_funds(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "acctradinginfo_query"):
            return self._unwrap(
                trade.acctradinginfo_query(**self._trade_kwargs(kwargs))
            )
        return self._unwrap(
            trade.accinfo_query(**self._trade_kwargs(kwargs))
        )

    def get_order_list(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "order_list_query"):
            return self._unwrap(
                trade.order_list_query(**self._trade_kwargs(kwargs))
            )
        raise AttributeError("order_list_query unavailable")

    def get_order_list_with_receipt(self, **kwargs: Any) -> Any:
        return self._query_with_coverage(self._trade().order_list_query, paginated=False, kwargs=kwargs)

    def get_deal_list(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "deal_list_query"):
            return self._unwrap(
                trade.deal_list_query(**self._trade_kwargs(kwargs))
            )
        raise AttributeError("deal_list_query unavailable")

    def get_history_orders(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "history_order_list_query"):
            return _annotate_futu_history_order_receipt(
                self._query_with_coverage(
                    trade.history_order_list_query,
                    paginated=True,
                    kwargs=kwargs,
                )
            )
        raise AttributeError("history_order_list_query unavailable")

    def get_history_deals(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "history_deal_list_query"):
            return self._query_with_coverage(
                trade.history_deal_list_query,
                paginated=True,
                kwargs=kwargs,
            )
        raise AttributeError("history_deal_list_query unavailable")

    def get_order_fees(self, **kwargs: Any) -> Any:
        trade = self._trade()
        if hasattr(trade, "order_fee_query"):
            return self._unwrap(
                trade.order_fee_query(**self._trade_kwargs(kwargs))
            )
        raise AttributeError("order_fee_query unavailable")

    def get_trading_days(self, **kwargs: Any) -> Any:
        return self._unwrap(self._quote().request_trading_days(**kwargs))

    def get_positions_with_receipt(self, **kwargs: Any) -> Any:
        return self._query_with_coverage(
            self._trade().position_list_query,
            paginated=False,
            kwargs=kwargs,
        )

    def get_trading_days_with_receipt(self, **kwargs: Any) -> Any:
        result = self._quote().request_trading_days(**kwargs)
        if not isinstance(result, tuple) or len(result) != 2:
            raise ValueError("Futu trading calendar response is invalid")
        ret, rows = result
        if ret != 0:
            raise RuntimeError(rows)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("Futu trading calendar rows are invalid")
        return {
            "retcode": 0,
            "rows": rows,
            "coverage_complete": True,
            "pagination_complete": True,
            "page_count": 1,
        }

    def get_earnings_calendar(self, **kwargs: Any) -> Any:
        quote = self._quote()
        method = getattr(quote, FUTU_EARNINGS_CALENDAR_CAPABILITY, None)
        if not callable(method):
            raise FutuGatewayCapabilityUnavailableError(
                "OpenD earnings calendar is unavailable; upgrade futu-api and OpenD",
                capability=FUTU_EARNINGS_CALENDAR_CAPABILITY,
                reason_code=FUTU_EARNINGS_CALENDAR_UNSUPPORTED_REASON,
            )
        return self._unwrap(method(**kwargs))


class FutuGatewayError(RuntimeError):
    code = "UNKNOWN"

    def __init__(self, message: str, *, raw_error: Any | None = None) -> None:
        super().__init__(message)
        self.raw_error = raw_error

class FutuGatewayNeed2FAError(FutuGatewayError):
    code = "NEED_2FA"
    reason_code = "OPEND_NEEDS_PHONE_VERIFY"


class FutuGatewayNeedPicVerifyError(FutuGatewayError):
    code = "NEED_PIC_VERIFY"
    reason_code = "OPEND_NEEDS_PIC_VERIFY"


class FutuGatewayAuthExpiredError(FutuGatewayError):
    code = "AUTH_EXPIRED"
    reason_code = "OPEND_LOGIN_INVALID"


class FutuGatewayRateLimitError(FutuGatewayError):
    code = "RATE_LIMIT"


class FutuGatewayTransientError(FutuGatewayError):
    code = "TRANSIENT"


class FutuGatewayUnreachableError(FutuGatewayError):
    code = "UNREACHABLE"


class FutuGatewayCapabilityUnavailableError(FutuGatewayError):
    code = "CAPABILITY_UNAVAILABLE"

    def __init__(
        self,
        message: str,
        *,
        capability: str,
        reason_code: str,
        raw_error: Any | None = None,
    ) -> None:
        super().__init__(message, raw_error=raw_error)
        self.capability = str(capability)
        self.reason_code = str(reason_code)


def _map_error(exc: Exception, *, action: str) -> FutuGatewayError:
    if isinstance(exc, FutuGatewayError):
        return exc
    msg = str(exc or "")
    code = classify_opend_error(exc)

    if code is OpenDRetCode.NEED_2FA:
        return FutuGatewayNeed2FAError(f"{action} failed: {msg}", raw_error=exc)

    if code is OpenDRetCode.NEED_PIC_VERIFY:
        return FutuGatewayNeedPicVerifyError(f"{action} failed: {msg}", raw_error=exc)

    if code is OpenDRetCode.AUTH_EXPIRED:
        return FutuGatewayAuthExpiredError(f"{action} failed: {msg}", raw_error=exc)

    if code is OpenDRetCode.RATE_LIMIT:
        return FutuGatewayRateLimitError(f"{action} failed: {msg}", raw_error=exc)

    if code is OpenDRetCode.TRANSIENT:
        return FutuGatewayTransientError(f"{action} failed: {msg}", raw_error=exc)

    return FutuGatewayError(f"{action} failed: {msg}", raw_error=exc)


@dataclass
class FutuGateway:
    """Thin wrapper over OpenD client with explicit error semantics."""

    client: Any
    backend: Any
    host: str
    port: int
    _closed_client_ids: set[int] = field(default_factory=set, init=False, repr=False)
    last_close_errors: list[str] = field(default_factory=list, init=False, repr=False)

    def _raise_mapped(self, exc: Exception, *, action: str, redact_errors: bool = False) -> None:
        from src.application.plugin_runtime import PluginUnavailableError

        if isinstance(exc, (PluginUnavailableError, _FetchControlTimeout)):
            raise exc
        mapped = _map_error(exc, action=action)
        if redact_errors:
            # Account-list SDK failures may embed complete account IDs.
            mapped.args = (f"{action} failed (code={mapped.code})",)
            mapped.raw_error = None
        LOG.error("[futu_gateway] %s code=%s error=%s", action, getattr(mapped, "code", "UNKNOWN"), mapped)
        if redact_errors:
            raise mapped from None
        raise mapped

    def is_connected(self) -> bool:
        """Let the existing pool replace a context abandoned after a timeout."""
        clients = [c for c in (getattr(self.backend, "_quote_client", None),
                               getattr(self.backend, "_trade_client", None)) if c is not None]
        try:
            return bool(clients) and all(bool(c.get_sync_conn_id()) for c in clients)
        except Exception:
            return False

    def release_idle_queries(self, *, idle_before: float) -> None:
        """Called by the owning loop between queries. The backend reconnects on demand."""
        for slot in ("_quote_client", "_trade_client"):
            client = getattr(self.backend, slot, None)
            if not isinstance(client, _FutuQueryContext) or client.last_used_monotonic > idle_before:
                continue
            setattr(self.backend, slot, None)
            try:
                client.close()
            except Exception:
                LOG.debug("Idle query context cleanup failed", exc_info=True)

    def close(self) -> None:
        self.last_close_errors = []
        for slot in ("_quote_client", "_trade_client"):
            c = getattr(self.backend, slot, None)
            client_id = id(c)
            if c is None or client_id in self._closed_client_ids:
                continue
            self._closed_client_ids.add(client_id)
            try:
                c.close()
            except Exception as exc:
                detail = f"FutuGateway.{slot}.close() failed: {type(exc).__name__}: {exc}"
                self.last_close_errors.append(detail)
                LOG.warning("[futu_gateway] %s", detail)

    def _quote_client(
        self, *, deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
        before_request: Callable[[], None] | None = None,
    ) -> Any:
        check_fetch_control(deadline, cancelled)
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            ensure = getattr(self.backend, "_ensure_quote_client", None)
            if callable(ensure):
                controls = {"deadline": deadline, "cancelled": cancelled} if isinstance(self.backend, _FutuAPIBackend) and (deadline is not None or cancelled is not None) else {}
                if isinstance(self.backend, _FutuAPIBackend) and before_request is not None:
                    controls["before_request"] = before_request
                quote = ensure(**controls)
                check_fetch_control(deadline, cancelled)
                return quote
            quote, _ = self.backend._ensure_clients()
            check_fetch_control(deadline, cancelled)
            return quote
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="ensure_quote_client")
        raise AssertionError("unreachable")

    def _trade_client(
        self, *, redact_errors: bool = False, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        check_fetch_control(deadline, cancelled)
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            ensure = getattr(self.backend, "_ensure_trade_client", None)
            if callable(ensure):
                controls = {}
                if isinstance(self.backend, _FutuAPIBackend) and (deadline is not None or cancelled is not None):
                    controls = {"deadline": deadline, "cancelled": cancelled}
                trade = ensure(**controls)
            else:
                _, trade = self.backend._ensure_clients()
            check_fetch_control(deadline, cancelled)
            return trade
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="ensure_trade_client", redact_errors=redact_errors)
        raise AssertionError("unreachable")

    @_with_fetch_control
    def ensure_quote_ready(
        self,
        *,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        before_request: Callable[[], None] | None = None,
        on_request: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from src.application.plugin_runtime import require_plugin

        controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
        check_fetch_control(deadline, cancelled)
        require_plugin("market-opend")
        if before_request is not None:
            before_request()

        def native_request():
            if before_request is not None:
                before_request()
            if on_request is not None:
                on_request()

        if isinstance(self.backend, _FutuAPIBackend):
            if before_request is not None or on_request is not None:
                controls["before_request"] = native_request
        elif on_request is not None:
            # Injected backends own initialization; retain their existing pre-connect guard.
            on_request()
        quote = self._quote_client(**controls)
        check_fetch_control(deadline, cancelled)
        if before_request is not None:
            before_request()
        if on_request is not None:
            on_request()
        try:
            ret, state = quote.get_global_state()
            check_fetch_control(deadline, cancelled)
            if ret != 0:
                raise RuntimeError(f"OpenD get_global_state ret={ret}: {state}")
            if not isinstance(state, dict):
                raise RuntimeError(f"OpenD invalid global_state: {state}")
            if state.get("program_status_type") != "READY":
                raise RuntimeError(f"OpenD not READY: {state}")
            if state.get("qot_logined") is not True:
                raise RuntimeError(f"OpenD quote not logged in: {state}")
            return state
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="ensure_quote_ready")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def ensure_broker_ready(
        self,
        *,
        expected_account_ids: Iterable[str],
        trd_env: str,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        trade = self._trade_client(deadline=deadline, cancelled=cancelled)
        required = _normalize_required_account_ids(expected_account_ids)
        environment = _normalize_trade_environment(trd_env)
        if not required:
            raise FutuGatewayError("ensure_broker_ready failed: expected_account_ids is empty")
        if not environment:
            raise FutuGatewayError("ensure_broker_ready failed: trd_env is empty")
        try:
            ret, state = trade.get_global_state()
            if ret != 0:
                raise RuntimeError(f"OpenD get_global_state ret={ret}: {state}")
            if not isinstance(state, dict):
                raise RuntimeError(f"OpenD invalid global_state: {state}")
            if state.get("program_status_type") != "READY":
                raise RuntimeError(f"OpenD not READY: {state}")
            if state.get("trd_logined") is not True:
                raise RuntimeError("OpenD trade not logged in")

            check_fetch_control(deadline, cancelled)
            result = trade.get_acc_list()
            check_fetch_control(deadline, cancelled)
            rows = self.client._rows(self.client._unwrap(result))
            observed: set[str] = set()
            for row in rows:
                row_env = _normalize_trade_environment(
                    row.get("trd_env") or row.get("env")
                )
                if row_env != environment:
                    continue
                account_id = _normalize_observed_account_id(row.get("acc_id"))
                if account_id:
                    observed.add(account_id)
            missing = sorted(required - observed)
            if missing:
                raise RuntimeError(
                    "OpenD required broker identities are unavailable "
                    f"for trd_env={environment}: missing={[_mask_account_id(value) for value in missing]}"
                )
            return {
                "program_status_type": state.get("program_status_type"),
                "trd_logined": True,
                "trd_env": environment,
                "required_account_id_count": len(required),
                "matched_account_id_count": len(required),
                "masked_required_account_ids": [
                    _mask_account_id(value) for value in sorted(required)
                ],
            }
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="ensure_broker_ready")
        raise AssertionError("unreachable")

    def _account_metadata_rows(self, *, check_ready: bool = False) -> list[dict[str, Any]]:
        trade = self._trade_client(redact_errors=True)
        try:
            if check_ready:
                state = self.client._unwrap(trade.get_global_state())
                if not isinstance(state, dict):
                    raise FutuGatewayError("OpenD global state unavailable")
                if state.get("program_status_type") != "READY":
                    raise FutuGatewayTransientError("OpenD is not ready")
                if state.get("trd_logined") is not True:
                    raise FutuGatewayAuthExpiredError("OpenD trade not logged in")
            data = self.client._unwrap(trade.get_acc_list())
            if check_ready:
                return _FutuAPIClient._rows(data, strict=True)
            return self.client._rows(data)
        except Exception as exc:
            self._raise_mapped(exc, action="get_account_metadata", redact_errors=True)
        raise AssertionError("unreachable")

    def get_account_candidates(
        self, *, trd_env: str, expected_market: str,
        max_candidates: int = FUTU_ACCOUNT_CANDIDATE_LIMIT,
    ) -> dict[str, Any]:
        """Read one bounded metadata selection; full IDs are for in-memory use only.

        No asset queries, unlock, retry, quote context, or account cache. The SDK
        returns its account list in one response; only the result size is capped.
        """
        environment = _normalize_trade_environment(trd_env)
        market = str(expected_market or "").strip().upper()
        if (environment not in {"REAL", "SIMULATE"} or market not in {"US", "HK"}
                or isinstance(max_candidates, bool) or not isinstance(max_candidates, int)
                or not 1 <= max_candidates <= FUTU_ACCOUNT_CANDIDATE_LIMIT):
            raise FutuGatewayError("get_account_candidates failed: invalid selection scope or limit")
        rows = self._account_metadata_rows(check_ready=True)
        candidates: list[dict[str, Any]] = []
        permission_unknown_count = 0
        identity_unknown_count = 0
        matched_count = 0
        for row in rows:
            if _normalize_trade_environment(row.get("trd_env") or row.get("env")) != environment:
                continue
            permission = _account_supports_market(row, market)
            if permission is None:
                permission_unknown_count += 1
                continue
            if not permission:
                continue
            account_id = _normalize_observed_account_id(row.get("acc_id"))
            if not account_id:
                identity_unknown_count += 1
                continue
            matched_count += 1
            if len(candidates) < max_candidates:
                candidates.append({
                    "account_id": account_id,
                    "masked_account_id": _mask_account_id(account_id),
                    "acc_type": _account_type(row.get("acc_type")),
                    "sim_acc_type": _account_type(row.get("sim_acc_type")),
                })
        status = ("ok" if candidates else "empty" if not rows else
                  "permission_unavailable" if permission_unknown_count else
                  "identity_unavailable" if identity_unknown_count else "no_match")
        return {
            "status": status, "trd_env": environment, "market": market,
            "candidates": candidates, "truncated": matched_count > max_candidates,
            "permission_unknown_count": permission_unknown_count,
            "identity_unknown_count": identity_unknown_count,
        }

    def get_account_metadata(
        self,
        *,
        expected_account_id: str,
        trd_env: str,
        expected_market: str,
    ) -> dict[str, Any]:
        """Read one redacted account-list match without querying account assets."""

        expected = _normalize_observed_account_id(expected_account_id)
        environment = _normalize_trade_environment(trd_env)
        market = str(expected_market or "").strip().upper()
        if not expected or not environment or market not in {"US", "HK"}:
            raise FutuGatewayError(
                "get_account_metadata failed: account identity is incomplete"
            )
        try:
            rows = self._account_metadata_rows()

            eligible = [
                row
                for row in rows
                if _normalize_trade_environment(row.get("trd_env") or row.get("env"))
                == environment
                and _account_supports_market(row, market) is True
            ]
            matched = next(
                (
                    row
                    for row in eligible
                    if _normalize_observed_account_id(row.get("acc_id")) == expected
                ),
                None,
            )
            if matched is None:
                return {"matched": False, "trd_env": environment}
            sim_type = str(matched.get("sim_acc_type") or "").strip().upper()
            same_type_count = sum(
                1
                for row in eligible
                if str(row.get("sim_acc_type") or "").strip().upper() == sim_type
            )
            return {
                "matched": True,
                "trd_env": environment,
                "sim_acc_type": sim_type or None,
                "trdmarket_auth": matched.get("trdmarket_auth"),
                "account_id_tail": expected[-4:],
                "same_type_count": same_type_count,
            }
        except Exception as exc:
            self._raise_mapped(exc, action="get_account_metadata", redact_errors=True)
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_option_expiration_dates(
        self, code: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        quote = self._quote_client(deadline=deadline, cancelled=cancelled)
        try:
            ret, data = quote.get_option_expiration_date(code)
            check_fetch_control(deadline, cancelled)
            if ret != 0:
                raise RuntimeError(data)
            return data
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_option_expiration_date")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_option_chain(
        self, *, is_force_refresh: bool = False, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_option_chain(is_force_refresh=is_force_refresh, **kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except TypeError as exc:
            check_fetch_control(deadline, cancelled)
            if "is_force_refresh" not in str(exc):
                self._raise_mapped(exc, action="get_option_chain")
            try:
                result = self.client.get_option_chain(**kwargs)
                check_fetch_control(deadline, cancelled)
                return result
            except Exception as exc2:
                check_fetch_control(deadline, cancelled)
                self._raise_mapped(exc2, action="get_option_chain")
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_option_chain")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_snapshot(
        self, codes: Iterable[str], *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        return self.get_snapshot_with_request_hook(codes, deadline=deadline, cancelled=cancelled)

    @_with_fetch_control
    def get_snapshot_with_request_hook(
        self, codes: Iterable[str], *, before_request: Callable[[], None] | None = None,
        deadline: float | None = None, cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            check_fetch_control(deadline, cancelled)
            code_list = list(codes)
            guarded_request = getattr(self.client, "get_snapshot_with_request_hook", None)
            if callable(guarded_request):
                result = guarded_request(code_list=code_list, before_request=before_request)
            else:
                snapshot = self.client.get_snapshot
                if before_request is not None:
                    before_request()
                result = snapshot(code_list=code_list)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_snapshot")
        raise AssertionError("unreachable")

    def get_stock_basicinfo(self, *, market: str, codes: Iterable[str]) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            return self.client.get_stock_basicinfo(
                market=str(market),
                stock_type="STOCK",
                code_list=list(codes),
            )
        except Exception as exc:
            self._raise_mapped(exc, action="get_stock_basicinfo")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_market_state(
        self, codes: Iterable[str], *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_market_state(code_list=list(codes))
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_market_state")
        raise AssertionError("unreachable")

    def get_rehab(self, *, code: str) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            return self.client.get_rehab(code=code)
        except Exception as exc:
            self._raise_mapped(exc, action="get_rehab")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_quote_rights(
        self, *, market: str, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Read quote-only SDK capabilities, discarding all user information."""
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        market = str(market).strip().upper()
        if market not in {"US", "HK"}:
            raise ValueError("quote rights require US or HK market")
        unavailable = {"status": "unavailable", "market": market,
                       "underlier_right": "UNKNOWN", "option_right": "UNKNOWN"}
        try:
            response = self._quote_client(deadline=deadline, cancelled=cancelled).get_user_info()
            check_fetch_control(deadline, cancelled)
            if not isinstance(response, tuple) or len(response) != 2 or response[0] != 0:
                return unavailable
            payload = response[1]
            if not isinstance(payload, Mapping):
                return unavailable
            allowed = {"LV1", "LV2", "LV3", "BMP", "NO", "SF"}
            def right(key: str) -> str:
                value = str(payload.get(key) or "").strip().upper()
                return value if value in allowed else "UNKNOWN"
            prefix = market.lower()
            return {"status": "ok", "market": market,
                    "underlier_right": right(f"{prefix}_qot_right"),
                    "option_right": right(f"{prefix}_option_qot_right")}
        except Exception:
            check_fetch_control(deadline, cancelled)
            # SDK errors can contain credentials; no raw payload crosses this boundary.
            return unavailable

    @_with_fetch_control
    def get_positions(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_positions(**kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_positions")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_account_balance(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_account_balance(**kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_account_balance")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_cash_flows(self, *, deadline=None, cancelled=None, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_cash_flows(**kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_cash_flows")

    def get_funds(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_funds(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_funds")
        raise AssertionError("unreachable")

    def get_order_list(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_order_list(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_order_list")
        raise AssertionError("unreachable")

    def get_order_list_with_receipt(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_order_list_with_receipt(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_order_list_with_receipt")
        raise AssertionError("unreachable")

    def get_deal_list(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_deal_list(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_deal_list")
        raise AssertionError("unreachable")

    def get_history_orders(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_history_orders(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_history_orders")
        raise AssertionError("unreachable")

    def get_history_deals(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_history_deals(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_history_deals")
        raise AssertionError("unreachable")

    def get_order_fees(self, **kwargs: Any) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            return self.client.get_order_fees(**kwargs)
        except Exception as exc:
            self._raise_mapped(exc, action="get_order_fees")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_trading_days(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            params = dict(kwargs)
            if "market" in params:
                params["market"] = _normalize_trade_date_market(params["market"])
            check_fetch_control(deadline, cancelled)
            result = self.client.get_trading_days(**params)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action="get_trading_days")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_positions_with_receipt(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("broker-futu")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_positions_with_receipt(**kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(
                exc,
                action="get_positions_with_receipt",
            )
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_trading_days_with_receipt(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        **kwargs: Any,
    ) -> Any:
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            params = dict(kwargs)
            if "market" in params:
                params["market"] = _normalize_trade_date_market(params["market"])
            check_fetch_control(deadline, cancelled)
            result = self.client.get_trading_days_with_receipt(**params)
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(
                exc,
                action="get_trading_days_with_receipt",
            )
        raise AssertionError("unreachable")

    @_with_fetch_control
    def request_history_kline(
        self, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        check_fetch_control(deadline, cancelled)
        quote = self._quote_client(deadline=deadline, cancelled=cancelled)
        try:
            params = _normalize_history_kline_kwargs(kwargs)
            result = quote.request_history_kline(**params)
            check_fetch_control(deadline, cancelled)
            if isinstance(result, tuple) and len(result) >= 2:
                ret, data = result[0], result[1]
                if ret != 0:
                    raise RuntimeError(data)
                return {
                    "data": data,
                    "page_req_key": result[2] if len(result) >= 3 else None,
                }
            return {"data": result, "page_req_key": None}
        except Exception as exc:
            self._raise_mapped(exc, action="request_history_kline")
        raise AssertionError("unreachable")

    @_with_fetch_control
    def get_earnings_calendar(
        self,
        *,
        market: Any,
        begin_date: str,
        end_date: str,
        sort_type: Any | None = None,
        filter_list: Any | None = None,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "market": market,
            "begin_date": str(begin_date),
            "end_date": str(end_date),
        }
        if sort_type is not None:
            kwargs["sort_type"] = sort_type
        if filter_list is not None:
            kwargs["filter_list"] = filter_list
        from src.application.plugin_runtime import require_plugin

        require_plugin("market-opend")
        try:
            check_fetch_control(deadline, cancelled)
            result = self.client.get_earnings_calendar(**kwargs)
            check_fetch_control(deadline, cancelled)
            return result
        except FutuGatewayCapabilityUnavailableError:
            check_fetch_control(deadline, cancelled)
            raise
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            self._raise_mapped(exc, action=FUTU_EARNINGS_CALENDAR_CAPABILITY)
        raise AssertionError("unreachable")

def build_futu_gateway(
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    is_option_chain_cache_enabled: bool = True,
    backend_cls: Any | None = None,
    client_cls: Any | None = None,
) -> FutuGateway:
    backend_cls = backend_cls or _FutuAPIBackend
    client_cls = client_cls or _FutuAPIClient

    backend = backend_cls(host=str(host), port=int(port))
    client = client_cls(backend, is_option_chain_cache_enabled=bool(is_option_chain_cache_enabled))
    return FutuGateway(client=client, backend=backend, host=str(host), port=int(port))


def _normalize_history_kline_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    params = dict(kwargs)
    params["ktype"] = _futu_enum_value("KLType", params.get("ktype"))
    params["autype"] = _futu_enum_value("AuType", params.get("autype"))
    fields = params.get("fields")
    if isinstance(fields, (list, tuple)):
        normalized_fields = [_futu_enum_value("KL_FIELD", item) for item in fields if item not in (None, "")]
        if normalized_fields:
            params["fields"] = normalized_fields
        else:
            params.pop("fields", None)
    elif fields in (None, "", ()):
        params.pop("fields", None)
    return {key: value for key, value in params.items() if value is not None}


def _futu_enum_value(namespace: str, value: Any) -> Any:
    if value in (None, ""):
        return value
    try:
        import futu

        enum_ns = getattr(futu, namespace)
        name = str(value).strip()
        if hasattr(enum_ns, name):
            return getattr(enum_ns, name)
        upper = name.upper()
        if namespace == "KL_FIELD":
            upper = {"TIME_KEY": "DATE_TIME", "VOLUME": "TRADE_VOL"}.get(upper, upper)
        if hasattr(enum_ns, upper):
            return getattr(enum_ns, upper)
    except Exception:
        pass
    return value


def build_ready_futu_gateway(
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    is_option_chain_cache_enabled: bool = True,
    backend_cls: Any | None = None,
    client_cls: Any | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> FutuGateway:
    check_fetch_control(deadline, cancelled)
    gateway = build_futu_gateway(
        host=host,
        port=port,
        is_option_chain_cache_enabled=is_option_chain_cache_enabled,
        backend_cls=backend_cls,
        client_cls=client_cls,
    )
    try:
        controls = {"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}
        gateway.ensure_quote_ready(**controls)
        check_fetch_control(deadline, cancelled)
        return gateway
    except BaseException:
        gateway.close()
        raise


def build_ready_futu_quote_gateway(
    *,
    host: str = "127.0.0.1",
    port: int = 11111,
    is_option_chain_cache_enabled: bool = True,
    backend_cls: Any | None = None,
    client_cls: Any | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> FutuGateway:
    """Build a gateway and preflight only the quote capability."""

    return build_ready_futu_gateway(
        host=host,
        port=port,
        is_option_chain_cache_enabled=is_option_chain_cache_enabled,
        backend_cls=backend_cls,
        client_cls=client_cls,
        **({"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}),
    )


def build_ready_futu_broker_gateway(
    *,
    expected_account_ids: Iterable[str],
    trd_env: str,
    host: str = "127.0.0.1",
    port: int = 11111,
    is_option_chain_cache_enabled: bool = False,
    backend_cls: Any | None = None,
    client_cls: Any | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> FutuGateway:
    """Lazy compatibility facade for the optional Futu broker package."""
    from src.application.plugin_runtime import require_plugin

    return require_plugin("broker-futu").build_ready_broker_gateway(
        expected_account_ids=expected_account_ids, trd_env=trd_env,
        host=host, port=port,
        is_option_chain_cache_enabled=is_option_chain_cache_enabled,
        backend_cls=backend_cls, client_cls=client_cls,
        **({"deadline": deadline, "cancelled": cancelled} if deadline is not None or cancelled is not None else {}),
    )


def _normalize_required_account_ids(values: Iterable[str]) -> set[str]:
    normalized: set[str] = set()
    for raw in values:
        value = _normalize_observed_account_id(raw)
        if value is None:
            raise FutuGatewayError(
                "ensure_broker_ready failed: account id is not losslessly comparable"
            )
        normalized.add(value)
    return normalized


def _normalize_observed_account_id(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Integral):
        return str(value)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        parsed = int(stripped)
    except (TypeError, ValueError):
        return None
    return stripped if str(parsed) == stripped else None


def _normalize_trade_environment(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return raw


def _account_supports_market(row: Mapping[str, Any], market: str) -> bool | None:
    raw = row.get("trdmarket_auth")
    values = raw if isinstance(raw, (list, tuple, set)) else [raw]
    normalized = {str(value or "").strip().upper() for value in values}
    if normalized & {market, f"TRDMARKET.{market}"}:
        return True
    known = {"HK", "US", "CN", "HKCC", "FUTURES", "SG", "JP", "AU", "MY", "CA"}
    known |= {f"TRDMARKET.{value}" for value in known}
    return False if normalized <= known else None


def _account_type(value: Any) -> str | None:
    # Only SDK type labels belong in menus; never echo arbitrary provider text.
    raw = str(value or "").strip().upper().rsplit(".", 1)[-1]
    return raw if raw in {"CASH", "MARGIN", "OPTION", "STOCK", "FUTURES"} else None


def _mask_account_id(value: str) -> str:
    raw = str(value or "")
    if len(raw) <= 4:
        return "*" * len(raw)
    return f"{'*' * (len(raw) - 4)}{raw[-4:]}"


@_with_fetch_control
def retry_futu_gateway_call(
    what: str,
    fn: Any,
    *,
    no_retry: bool = False,
    retry_max_attempts: int = 4,
    retry_time_budget_sec: float = 8.0,
    retry_base_delay_sec: float = 0.8,
    retry_max_delay_sec: float = 6.0,
    quiet: bool = False,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> Any:
    check_fetch_control(deadline, cancelled)
    if no_retry or int(retry_max_attempts) <= 1:
        try:
            result = fn()
        except Exception:
            check_fetch_control(deadline, cancelled)
            raise
        check_fetch_control(deadline, cancelled)
        return result

    t0 = time.monotonic()
    attempt = 0
    delay = float(retry_base_delay_sec or 0.5)
    max_delay = float(retry_max_delay_sec or 6.0)
    budget = float(retry_time_budget_sec or 0.0)

    while True:
        check_fetch_control(deadline, cancelled)
        attempt += 1
        if diagnostics is not None and attempt > 1:
            diagnostics["retry_count"] = diagnostics.get("retry_count", 0) + 1
        try:
            result = fn()
            check_fetch_control(deadline, cancelled)
            return result
        except Exception as exc:
            check_fetch_control(deadline, cancelled)
            code = classify_opend_error(exc)
            if attempt >= int(retry_max_attempts) or not code.is_retryable:
                raise

            sleep_s = min(max_delay, max(0.0, delay))
            if code.is_rate_limit:
                sleep_s = max(sleep_s, 2.0)
            sleep_s += random.uniform(0.0, 0.2)
            if budget > 0 and time.monotonic() - t0 + sleep_s >= budget:
                raise

            if not quiet:
                print(f"[WARN] {what} failed (attempt {attempt}/{retry_max_attempts}): {exc}; sleep {sleep_s:.1f}s")
            wait_fetch_control(sleep_s, deadline=deadline, cancelled=cancelled)
            # Scheduler delays must not start another request after the budget.
            if budget > 0 and time.monotonic() - t0 >= budget:
                raise
            delay = min(max_delay, delay * 2.0)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--query-worker"] and len(sys.argv) == 4:
        _run_subprocess_query_worker(int(sys.argv[2]), int(sys.argv[3]))
        raise SystemExit(0)
    raise SystemExit("usage: futu_gateway --query-worker <conn_fd> <sentinel_w>")
