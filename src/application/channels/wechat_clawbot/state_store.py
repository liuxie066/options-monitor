from __future__ import annotations

import base64
import hashlib
import html
import json
import mimetypes
import os
import stat
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from src.infrastructure.private_storage import (
    atomic_write_private_bytes,
    atomic_write_private_text,
    ensure_private_directory,
    exclusive_private_file_lock,
    private_path,
)

_T = TypeVar("_T")


class _BindingsLockBox:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.RLock()


_BINDINGS_LOCKS_GUARD = threading.Lock()
_BINDINGS_LOCKS: weakref.WeakValueDictionary[str, _BindingsLockBox] = weakref.WeakValueDictionary()


def _bindings_lock_box(state_dir: Path) -> _BindingsLockBox:
    key = str(state_dir.resolve())
    with _BINDINGS_LOCKS_GUARD:
        box = _BINDINGS_LOCKS.get(key)
        if box is None:
            box = _BindingsLockBox()
            _BINDINGS_LOCKS[key] = box
        return box


class WechatClawbotStateStore:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = private_path(state_dir)
        self._read_directory_fd: int | None = None
        self.state_path = self.state_dir / "state.json"
        self.pending_login_path = self.state_dir / "pending_login.json"
        self.bindings_path = self.state_dir / "bindings.json"
        self.bindings_lock_path = self.state_dir / ".bindings.lock"
        self.outbound_receipts_path = self.state_dir / "outbound_receipts.json"

    @contextmanager
    def read_directory(self) -> Iterator[WechatClawbotStateStore]:
        # Pin both reads to one directory even if its configured alias is replaced.
        pinned = WechatClawbotStateStore(self.state_dir.resolve(strict=True))
        descriptor = os.open(pinned.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        pinned._read_directory_fd = descriptor
        try:
            yield pinned
        finally:
            pinned._read_directory_fd = None
            os.close(descriptor)

    def sender_directory_scope(self) -> list[str | int] | None:
        if self._read_directory_fd is None:
            return None
        source = os.fstat(self._read_directory_fd)
        try:
            current = self.state_dir.stat()
            if (self.state_dir.resolve(strict=True) != self.state_dir
                    or (source.st_dev, source.st_ino) != (current.st_dev, current.st_ino)):
                return None
        except OSError:
            return None
        return [str(self.state_dir), source.st_dev, source.st_ino]

    def load_state(self, default: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._read_json_object(self.state_path, default=default)

    def save_state(self, payload: dict[str, Any]) -> None:
        self._write_json_object(self.state_path, payload)

    def load_pending_login(self, default: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._read_json_object(self.pending_login_path, default=default)

    def save_pending_login(self, payload: dict[str, Any]) -> None:
        self._write_json_object(self.pending_login_path, payload)

    def load_bindings(self, default: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._read_json_object(self.bindings_path, default=default)

    @contextmanager
    def _bindings_write_lock(self) -> Iterator[None]:
        box = _bindings_lock_box(self.state_dir)
        with box.lock, exclusive_private_file_lock(self.bindings_lock_path):
            yield

    def save_bindings(self, payload: dict[str, Any]) -> None:
        with self._bindings_write_lock():
            self._write_json_object(self.bindings_path, payload)

    def mutate_bindings(
        self,
        mutator: Callable[[dict[str, Any]], tuple[dict[str, Any] | None, _T]],
        *,
        create_if_missing: bool = True,
    ) -> _T:
        """Linearize bindings.json read-modify-write under per-directory thread and file locks."""
        box = _bindings_lock_box(self.state_dir)
        with box.lock:
            if not create_if_missing:
                try:
                    os.lstat(self.bindings_path)
                except FileNotFoundError:
                    next_payload, result = mutator({"bindings": {}})
                    if next_payload is None:
                        return result
                    raise ValueError(
                        f"{self.bindings_path.name} does not exist and create_if_missing=False"
                    )
                except OSError as exc:
                    raise ValueError(f"failed to read {self.bindings_path.name}: {exc}") from exc
            with exclusive_private_file_lock(self.bindings_lock_path):
                if not create_if_missing:
                    try:
                        os.lstat(self.bindings_path)
                    except FileNotFoundError:
                        next_payload, result = mutator({"bindings": {}})
                        if next_payload is None:
                            return result
                        raise ValueError(
                            f"{self.bindings_path.name} does not exist and create_if_missing=False"
                        )
                    except OSError as exc:
                        raise ValueError(f"failed to read {self.bindings_path.name}: {exc}") from exc
                current_payload = self.load_bindings(default={"bindings": {}})
                next_payload, result = mutator(current_payload)
                if next_payload is not None:
                    self._write_json_object(self.bindings_path, next_payload)
                return result

    def load_outbound_receipts(self, default: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._read_json_object(self.outbound_receipts_path, default=default)

    def save_outbound_receipts(self, payload: dict[str, Any]) -> None:
        self._write_json_object(self.outbound_receipts_path, payload)

    def write_qrcode_artifact(self, content: str | None) -> str | None:
        raw = str(content or "").strip()
        if not raw:
            return None
        ensure_private_directory(self.state_dir)
        if _looks_like_http_url(raw):
            target = self.state_dir / "login_qrcode.html"
            escaped_url = html.escape(raw, quote=True)
            atomic_write_private_text(
                target,
                (
                    "<!doctype html>\n"
                    "<html lang=\"zh-CN\">\n"
                    "<head>\n"
                    "  <meta charset=\"utf-8\">\n"
                    f"  <meta http-equiv=\"refresh\" content=\"0; url={escaped_url}\">\n"
                    "  <title>WeChat Login QR</title>\n"
                    "</head>\n"
                    "<body>\n"
                    "  <p>如果没有自动跳转，请打开下面的链接查看微信登录二维码：</p>\n"
                    f"  <p><a href=\"{escaped_url}\">{escaped_url}</a></p>\n"
                    "</body>\n"
                    "</html>\n"
                ),
            )
            return str(target)
        mime_type, payload = _extract_base64_payload(raw)
        try:
            binary = base64.b64decode(payload, validate=True)
        except Exception:
            target = self.state_dir / "login_qrcode.txt"
            atomic_write_private_text(target, raw)
            return str(target)
        extension = mimetypes.guess_extension(mime_type or "") if mime_type else None
        target = self.state_dir / f"login_qrcode{extension or _guess_binary_extension(binary)}"
        atomic_write_private_bytes(target, binary)
        return str(target)

    def safe_bindings(self) -> dict[str, dict[str, Any]]:
        payload = self.load_bindings(default={"bindings": {}})
        bindings = payload.get("bindings") if isinstance(payload.get("bindings"), dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for name, value in bindings.items():
            if not isinstance(value, dict):
                continue
            out[str(name)] = {k: v for k, v in value.items() if k != "context_token"}
        return out

    def match_binding_in_payload(
        self,
        bindings_payload: dict[str, Any] | None,
        *,
        sender_id: str,
        group_id: str | None = None,
        chat_key: str | None = None,
        require_private: bool = False,
        require_group: bool = False,
    ) -> tuple[str, dict[str, Any]] | None:
        normalized_sender = str(sender_id or "").strip()
        if not normalized_sender:
            return None
        req_group_id = str(group_id or "").strip()
        req_chat_key = str(chat_key or "").strip()
        if require_private and (req_group_id or require_group):
            return None
        bindings = (
            bindings_payload.get("bindings")
            if isinstance(bindings_payload, dict) and isinstance(bindings_payload.get("bindings"), dict)
            else {}
        )
        for name, raw_binding in bindings.items():
            if not isinstance(raw_binding, dict):
                continue
            if str(raw_binding.get("to_user_id") or "").strip() != normalized_sender:
                continue
            if not str(raw_binding.get("context_token") or "").strip():
                continue
            binding_group_id = str(raw_binding.get("group_id") or "").strip()
            if require_private and binding_group_id:
                continue
            if require_group and not binding_group_id:
                continue
            if req_group_id:
                if binding_group_id != req_group_id:
                    continue
            elif not require_group and binding_group_id:
                continue
            binding_chat_key = str(
                raw_binding.get("chat_key") or binding_group_id or raw_binding.get("to_user_id") or ""
            ).strip()
            if req_chat_key and binding_chat_key and binding_chat_key != req_chat_key:
                continue
            return str(name), raw_binding
        return None

    def match_binding(
        self,
        *,
        sender_id: str,
        group_id: str | None = None,
        chat_key: str | None = None,
        require_private: bool = False,
        require_group: bool = False,
        propagate_io_error: bool = False,
    ) -> tuple[str, dict[str, Any]] | None:
        normalized_sender = str(sender_id or "").strip()
        if not normalized_sender:
            return None
        req_group_id = str(group_id or "").strip()
        if require_private and (req_group_id or require_group):
            return None
        try:
            bindings_payload = self.load_bindings(default={"bindings": {}})
        except OSError:
            if propagate_io_error:
                raise
            return None
        except ValueError as exc:
            if propagate_io_error and isinstance(exc.__cause__, OSError) and not isinstance(exc.__cause__, FileNotFoundError):
                raise exc.__cause__ from exc
            return None
        except Exception:
            return None
        return self.match_binding_in_payload(
            bindings_payload,
            sender_id=normalized_sender,
            group_id=group_id,
            chat_key=chat_key,
            require_private=require_private,
            require_group=require_group,
        )

    def binding_generation_for_match(self, name: str, raw_binding: dict[str, Any]) -> str:
        binding_group_id = str(raw_binding.get("group_id") or "").strip()
        to_user_id = str(raw_binding.get("to_user_id") or "").strip()
        effective_chat_key = str(raw_binding.get("chat_key") or binding_group_id or to_user_id).strip()
        explicit_gen = str(raw_binding.get("binding_generation") or "").strip()
        if "bound_at_utc" in raw_binding:
            bound_anchor = str(raw_binding.get("bound_at_utc") or "").strip()
        else:
            bound_anchor = str(raw_binding.get("updated_at_utc") or "").strip()
        proof = [
            str(self.state_dir.resolve()),
            str(name),
            to_user_id,
            binding_group_id,
            effective_chat_key,
            explicit_gen,
            bound_anchor,
        ]
        digest = hashlib.sha256(
            json.dumps(proof, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return f"bg:{digest}"

    def resolve_binding_generation(
        self,
        *,
        sender_id: str,
        group_id: str | None = None,
        chat_key: str | None = None,
        require_private: bool = False,
        require_group: bool = False,
        propagate_io_error: bool = True,
    ) -> str | None:
        matched = self.match_binding(
            sender_id=sender_id,
            group_id=group_id,
            chat_key=chat_key,
            require_private=require_private,
            require_group=require_group,
            propagate_io_error=propagate_io_error,
        )
        if matched is None:
            return None
        name, raw_binding = matched
        return self.binding_generation_for_match(name, raw_binding)

    def _read_json_object(self, path: Path, *, default: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            if self._read_directory_fd is None:
                payload = json.loads(path.read_text(encoding="utf-8"))
            else:
                descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                     dir_fd=self._read_directory_fd)
                try:
                    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                        raise ValueError(f"{path.name} must be a regular file")
                    with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
                        payload = json.load(stream)
                finally:
                    os.close(descriptor)
        except FileNotFoundError:
            return dict(default or {})
        except Exception as exc:
            raise ValueError(f"failed to read {path.name}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"{path.name} must be a JSON object")
        return payload

    def _write_json_object(self, path: Path, payload: dict[str, Any]) -> None:
        atomic_write_private_text(path, json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + "\n")


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    return str(value)


def _looks_like_http_url(value: str | None) -> bool:
    normalized = str(value or "").strip().lower()
    return normalized.startswith("http://") or normalized.startswith("https://")


def _extract_base64_payload(content: str) -> tuple[str | None, str]:
    stripped = str(content or "").strip()
    if stripped.startswith("data:") and ";base64," in stripped:
        header, payload = stripped.split(",", 1)
        return header[5:].split(";", 1)[0].strip() or None, payload
    return None, stripped


def _guess_binary_extension(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.lstrip().startswith(b"<svg"):
        return ".svg"
    return ".bin"
