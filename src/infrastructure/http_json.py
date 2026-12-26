"""Shared HTTP JSON POST helper for ``src/infrastructure`` adapters.

Consolidates the byte-identical ``_post_json`` copies (plus their private
``_decode_body`` / ``_try_parse_json`` / provider error-message helpers) that
were re-implemented per OpenAI provider module. What differs per provider is
only the error class raised and the wording of its messages, so callers bind
those explicitly, e.g.::

    from src.infrastructure.http_json import post_json

    def _post_json(url, payload, *, headers=None, tool_choice="auto", timeout=20):
        return post_json(
            url,
            payload,
            headers=headers,
            timeout=timeout,
            error_cls=OpenAIResponsesError,
            error_label="OpenAI API",
            invalid_response_message="invalid OpenAI JSON response",
        )
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable


def _is_stdlib_urlopen(fn: Any) -> bool:
    return (
        callable(fn)
        and getattr(fn, "__module__", None) == "urllib.request"
        and getattr(fn, "__qualname__", None) == "urlopen"
    )


def _origin_key(url: str) -> tuple[str, str, int] | None:
    parts = urllib.parse.urlsplit(str(url or ""))
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return (scheme, host, port if port is not None else (443 if scheme == "https" else 80))


def _request_has_auth_header(req: urllib.request.Request) -> bool:
    return any(
        key.lower() in {"authorization", "proxy-authorization"}
        for key, _ in req.header_items()
    )


class SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Per-hop redirect guard preventing scheme escalation, HTTPS downgrade, and auth leakage."""

    def __init__(
        self,
        *,
        require_https: bool = False,
        forbid_cross_origin: bool = False,
        forbid_cross_origin_auth: bool = True,
        redirect_error_factory: Callable[[str], Exception] | None = None,
    ) -> None:
        self._require_https = bool(require_https)
        self._forbid_cross_origin = bool(forbid_cross_origin)
        self._forbid_cross_origin_auth = bool(forbid_cross_origin_auth)
        self._redirect_error_factory = redirect_error_factory

    def _reject(self, fp: Any, message: str) -> None:
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        if self._redirect_error_factory is not None:
            raise self._redirect_error_factory(message)
        raise urllib.error.URLError(message)

    def _validate_target(self, req: urllib.request.Request, fp: Any, raw_target: str) -> str:
        source_url = req.full_url
        resolved = urllib.parse.urljoin(source_url, str(raw_target or "").strip())
        target_parts = urllib.parse.urlsplit(resolved)
        target_scheme = target_parts.scheme.lower()
        source_scheme = urllib.parse.urlsplit(source_url).scheme.lower()

        if self._require_https:
            if target_scheme != "https":
                self._reject(fp, f"redirect outside HTTPS is not allowed: {target_scheme or '<empty>'}")
        elif target_scheme not in {"http", "https"}:
            self._reject(fp, f"unsupported redirect URL scheme: {target_scheme or '<empty>'}")
        elif source_scheme == "https" and target_scheme != "https":
            self._reject(fp, "HTTPS redirect downgrade is not allowed")

        target_origin = _origin_key(resolved)
        source_origin = _origin_key(source_url)
        if target_origin is None:
            self._reject(fp, "invalid redirect URL")

        if self._forbid_cross_origin or (self._forbid_cross_origin_auth and _request_has_auth_header(req)):
            if source_origin is None or target_origin != source_origin:
                self._reject(fp, "cross-origin redirect is not allowed")
        return resolved

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            newurl = headers["location"]
        elif "uri" in headers:
            newurl = headers["uri"]
        else:
            return None
        self._validate_target(req, fp, newurl)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._validate_target(req, fp, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_checked_http_request(
    req: urllib.request.Request,
    *,
    timeout: float,
    require_https: bool = False,
    forbid_cross_origin: bool = False,
    forbid_cross_origin_auth: bool = True,
    redirect_error_factory: Callable[[str], Exception] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
):
    """Open an HTTP(S) Request with per-hop redirect validation.

    When ``urllib.request.urlopen`` is monkeypatched in tests, delegates to the
    patched callable so offline test doubles remain effective.
    """
    current_urlopen = urllib.request.urlopen if urlopen_fn is None else urlopen_fn
    if not _is_stdlib_urlopen(current_urlopen):
        return current_urlopen(req, timeout=timeout)
    opener = urllib.request.build_opener(
        SafeHttpRedirectHandler(
            require_https=require_https,
            forbid_cross_origin=forbid_cross_origin,
            forbid_cross_origin_auth=forbid_cross_origin_auth,
            redirect_error_factory=redirect_error_factory,
        )
    )
    return opener.open(req, timeout=timeout)


def post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    error_cls: Callable[..., Exception],
    error_label: str,
    invalid_response_message: str,
) -> dict[str, Any]:
    scheme = urllib.parse.urlsplit(str(url or "")).scheme.lower()
    if scheme not in {"http", "https"}:
        raise error_cls(
            f"{error_label} unsupported URL scheme: {scheme or '<empty>'}",
            http_status=None,
            response={"error_type": "ValueError", "error": f"unsupported URL scheme: {scheme or '<empty>'}"},
        )
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers=dict(headers or {}),
    )
    try:
        with open_checked_http_request(
            req,
            timeout=timeout,
            forbid_cross_origin=True,
            forbid_cross_origin_auth=True,
        ) as resp:
            body_text = _decode_body(resp.read())
            parsed = _try_parse_json(body_text)
            if not isinstance(parsed, dict):
                raise error_cls(
                    invalid_response_message,
                    http_status=getattr(resp, "status", None),
                    response={"body": body_text},
                )
            return parsed
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = _decode_body(exc.read())
        except Exception:
            body_text = ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        parsed = _try_parse_json(body_text)
        response = parsed if isinstance(parsed, dict) else {"body": body_text}
        message = _error_message(response) or f"{error_label} HTTP error {getattr(exc, 'code', None)}"
        raise error_cls(message, http_status=getattr(exc, "code", None), response=response) from exc
    except (urllib.error.URLError, socket.timeout) as exc:
        raise error_cls(
            f"{error_label} network error: {type(exc).__name__}: {exc}",
            http_status=None,
            response={"error_type": type(exc).__name__, "error": str(exc)},
        ) from exc


def _decode_body(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _try_parse_json(text: str) -> Any:
    try:
        return json.loads(text)
    except Exception:
        return None


def _error_message(response: dict[str, Any]) -> str | None:
    error = response.get("error")
    if isinstance(error, dict) and str(error.get("message") or "").strip():
        return str(error.get("message")).strip()
    return None
