"""Shared CLI runtime contract for --version, --json, global isolation flags, and stdout/stderr discipline."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import io
import json
import logging
from pathlib import Path
import sys
from typing import Any, Iterator, TextIO

from src.application.agent_tool_contracts import AgentToolError, build_error_payload, build_response
from src.application.release_target import VERSION_RE
from src.application.runtime_paths import repo_base


@dataclass(frozen=True)
class CliInvocationContext:
    raw_argv: tuple[str, ...] = ()
    json_mode: bool = False
    schema_mode: bool = False
    version_flag: bool = False
    no_local_env_file: bool = False
    explicit_runtime_root: str | None = None
    explicit_env_file: str | None = None
    explicit_config: str | None = None
    explicit_format: str | None = None


_cli_context: ContextVar[CliInvocationContext] = ContextVar("cli_invocation_context", default=CliInvocationContext())
_real_stdout: ContextVar[TextIO | None] = ContextVar("cli_real_stdout", default=None)
_json_emitted_count: ContextVar[int] = ContextVar("cli_json_emitted_count", default=0)

_LEADING_VALUE_FLAGS = frozenset({"--runtime-root", "--env-file"})
_LEADING_BOOL_FLAGS = frozenset({"--json", "--no-local-env-file"})
_GLOBAL_VALUE_FLAGS = frozenset({"--runtime-root", "--env-file"})
_GLOBAL_BOOL_FLAGS = frozenset({"--json", "--no-local-env-file", "--schema"})

# Stage 2 newly added native machine resources / subcommands where explicit --config*
# derives the instance root ahead of inherited OM_RUNTIME_ROOT (when --runtime-root is omitted).
_STAGE2_NEW_ROOT_RESOURCES = frozenset({"candidates", "receipts", "withdrawals"})
_STAGE2_NEW_SUBCOMMANDS: dict[str, frozenset[str]] = {
    "notify": frozenset({"perception"}),
    "bot": frozenset({"timeline"}),
    "agent": frozenset({"timeline"}),
    "assistant": frozenset({"timeline"}),
    "scheduler": frozenset({"status", "tasks"}),
    "portfolio": frozenset({"context"}),
    "decision-history": frozenset({"read"}),
    "symbols": frozenset({"resolve", "show"}),
    "close-advice": frozenset({"read"}),
    "position-advice": frozenset({"read"}),
    "option-positions": frozenset({"assigned-stock", "attribution"}),
    "version": frozenset({"update"}),
}


def current_cli_context() -> CliInvocationContext:
    return _cli_context.get()


def is_json_mode() -> bool:
    return _cli_context.get().json_mode


def is_no_local_env_file() -> bool:
    return _cli_context.get().no_local_env_file


def explicit_runtime_root() -> str | None:
    return _cli_context.get().explicit_runtime_root


def explicit_env_file() -> str | None:
    return _cli_context.get().explicit_env_file


def active_real_stdout() -> TextIO:
    stream = _real_stdout.get()
    return stream if stream is not None else sys.stdout


def dumps_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def json_already_emitted() -> bool:
    return _json_emitted_count.get() > 0


def emit_json(payload: Any) -> int:
    active_real_stdout().write(dumps_json(payload))
    active_real_stdout().flush()
    _json_emitted_count.set(_json_emitted_count.get() + 1)
    if isinstance(payload, dict) and payload.get("ok") is False:
        return 2
    return 0


def emit_error_json(
    err: AgentToolError,
    *,
    tool_name: str = "om",
    exit_code: int = 2,
    extra_data: dict[str, Any] | None = None,
) -> int:
    payload = build_response(
        tool_name=tool_name,
        ok=False,
        data=extra_data,
        error=build_error_payload(err),
    )
    active_real_stdout().write(dumps_json(payload))
    active_real_stdout().flush()
    return int(exit_code)


def _iter_before_double_dash(argv: list[str]) -> list[str]:
    if "--" in argv:
        return argv[: argv.index("--")]
    return list(argv)


def _extract_option_value(tokens: list[str], *names: str) -> str | None:
    value: str | None = None
    idx = 0
    while idx < len(tokens):
        word = tokens[idx]
        matched = False
        for name in names:
            if word.startswith(name + "="):
                value = word.split("=", 1)[1]
                matched = True
                break
            if word == name:
                if idx + 1 < len(tokens):
                    value = tokens[idx + 1]
                    idx += 1
                matched = True
                break
        if matched:
            idx += 1
            continue
        idx += 1
    return value


def extract_command_tokens(argv: list[str]) -> list[str]:
    """Return leading positional command tokens, skipping only global/environment flags."""
    tokens = _iter_before_double_dash(argv)
    out: list[str] = []
    idx = 0
    global_value_flags = {
        "--runtime-root", "--rebuild-runtime-root", "--env-file",
        "--config", "--config-yaml", "--config-path", "--format",
    }
    global_bool_flags = {"--json", "--no-local-env-file", "--schema", "--version"}
    while idx < len(tokens):
        word = tokens[idx]
        if word in global_value_flags:
            idx += 2
            continue
        if any(word.startswith(flag + "=") for flag in global_value_flags):
            idx += 1
            continue
        if word in global_bool_flags:
            idx += 1
            continue
        if word.startswith("-"):
            break
        out.append(word)
        idx += 1
    return out


def is_stage2_new_machine_command(argv: list[str]) -> bool:
    """Return True only for Stage 2 newly added native machine resources/subcommands."""
    pos = extract_command_tokens(argv)
    if not pos:
        return False
    first = pos[0]
    if first in _STAGE2_NEW_ROOT_RESOURCES:
        return True
    second = pos[1] if len(pos) > 1 else None
    if first in _STAGE2_NEW_SUBCOMMANDS and second in _STAGE2_NEW_SUBCOMMANDS[first]:
        return True
    if first == "option-positions" and second == "events" and "--paged" in _iter_before_double_dash(argv):
        return True
    return False


def is_top_level_version_invocation(argv: list[str]) -> bool:
    """True when `--version` is invoked at the CLI root without a subcommand."""
    tokens = _iter_before_double_dash(argv)
    if "--version" not in tokens:
        return False
    return len(extract_command_tokens(argv)) == 0


def is_schema_invocation(argv: list[str]) -> bool:
    """True when `--schema` is requested for a non-tools command."""
    tokens = _iter_before_double_dash(argv)
    if "--schema" not in tokens:
        return False
    pos = extract_command_tokens(argv)
    if pos and pos[0] == "tools":
        return False
    return True


def parse_cli_invocation(argv: list[str]) -> CliInvocationContext:
    tokens = _iter_before_double_dash(argv)
    return CliInvocationContext(
        raw_argv=tuple(argv),
        json_mode="--json" in tokens,
        schema_mode=is_schema_invocation(argv),
        version_flag=is_top_level_version_invocation(argv),
        no_local_env_file="--no-local-env-file" in tokens,
        explicit_runtime_root=_extract_option_value(tokens, "--runtime-root"),
        explicit_env_file=_extract_option_value(tokens, "--env-file"),
        explicit_config=_extract_option_value(tokens, "--config-yaml", "--config-path", "--config"),
        explicit_format=_extract_option_value(tokens, "--format"),
    )


def validate_output_format_flags(ctx: CliInvocationContext) -> None:
    if ctx.json_mode and ctx.explicit_format is not None:
        fmt = str(ctx.explicit_format).strip().lower()
        if fmt != "json":
            raise AgentToolError(
                code="INPUT_ERROR",
                message=f"--json conflicts with --format {ctx.explicit_format}",
                hint="Use --json alone, or --format json (idempotent with --json).",
            )


def strip_leading_global_flags(argv: list[str]) -> list[str]:
    """Strip leading global flags before the subcommand so argparse subparsers route cleanly."""
    out: list[str] = []
    idx = 0
    saw_command = False
    while idx < len(argv):
        word = argv[idx]
        if word == "--":
            out.extend(argv[idx:])
            break
        if not saw_command:
            if word in _LEADING_BOOL_FLAGS:
                idx += 1
                continue
            if word in _LEADING_VALUE_FLAGS:
                idx += 2
                continue
            if any(word.startswith(flag + "=") for flag in _LEADING_VALUE_FLAGS):
                idx += 1
                continue
            if not word.startswith("-"):
                saw_command = True
        out.append(word)
        idx += 1
    return out


def strip_trailing_global_flags_for_standalone(argv: list[str], *, keep_flags: frozenset[str] = frozenset()) -> list[str]:
    """Remove global flags not accepted by standalone parsers while preserving kept flags."""
    out: list[str] = []
    idx = 0
    while idx < len(argv):
        word = argv[idx]
        if word == "--":
            out.extend(argv[idx:])
            break
        if word in _GLOBAL_BOOL_FLAGS and word not in keep_flags:
            idx += 1
            continue
        if word in _GLOBAL_VALUE_FLAGS and word not in keep_flags:
            idx += 2
            continue
        if any(word.startswith(flag + "=") and flag not in keep_flags for flag in _GLOBAL_VALUE_FLAGS):
            idx += 1
            continue
        out.append(word)
        idx += 1
    return out


def attach_global_flags_to_parser(parser: argparse.ArgumentParser) -> None:
    """Ensure every leaf subparser accepts global --json / isolation flags without overriding existing defs."""
    visited: set[int] = set()

    def _walk(node: argparse.ArgumentParser) -> None:
        if id(node) in visited:
            return
        visited.add(id(node))
        subparser_actions = [
            action for action in node._actions if isinstance(action, argparse._SubParsersAction)
        ]
        if subparser_actions:
            for action in subparser_actions:
                for child in action.choices.values():
                    _walk(child)
            return
        opts = node._option_string_actions
        if "--json" not in opts:
            node.add_argument("--json", dest="_cli_json", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if "--no-local-env-file" not in opts:
            node.add_argument("--no-local-env-file", dest="_cli_no_local_env_file", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if "--runtime-root" not in opts:
            node.add_argument("--runtime-root", dest="_cli_runtime_root", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if "--env-file" not in opts:
            node.add_argument("--env-file", dest="_cli_env_file", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        if "--config" not in opts:
            if "--config-path" in opts:
                target_action = opts["--config-path"]
                node.add_argument("--config", dest=target_action.dest, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
            elif "--config-yaml" in opts:
                target_action = opts["--config-yaml"]
                node.add_argument("--config", dest=target_action.dest, default=argparse.SUPPRESS, help=argparse.SUPPRESS)

    _walk(parser)


def apply_json_mode_to_namespace(args: argparse.Namespace) -> argparse.Namespace:
    if is_no_local_env_file() and hasattr(args, "no_local_env_file"):
        args.no_local_env_file = True
    if explicit_env_file() is not None and hasattr(args, "env_file") and not getattr(args, "env_file", None):
        args.env_file = explicit_env_file()
    if explicit_runtime_root() is not None and hasattr(args, "runtime_root") and not getattr(args, "runtime_root", None):
        args.runtime_root = explicit_runtime_root()
    if not is_json_mode():
        return args
    if hasattr(args, "json"):
        args.json = True
    if hasattr(args, "format"):
        args.format = "json"
    return args


def resolve_effective_rebuild_runtime_root(explicit_rebuild_root: str | None) -> str | None:
    if explicit_rebuild_root is not None and str(explicit_rebuild_root).strip():
        return str(explicit_rebuild_root).strip()
    return explicit_runtime_root()


def require_expected_source_sha256_in_json_mode(
    expected_source_sha256: str | None,
    *,
    action_label: str,
) -> None:
    if is_json_mode() and not str(expected_source_sha256 or "").strip():
        raise AgentToolError(
            code="CONFIRMATION_REQUIRED",
            message=f"{action_label} requires --expected-source-sha256 from preview in --json mode",
            hint="Run a preview first, then pass --expected-source-sha256 from the preview response.",
        )


def ensure_write_contract_fields(
    payload: dict[str, Any],
    *,
    before_summary: dict[str, Any] | None = None,
    after_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Ensure controlled write JSON payloads expose consistent write_contract summary keys."""
    out = dict(payload)
    if "before_summary" not in out:
        out["before_summary"] = before_summary
    if "after_summary" not in out:
        out["after_summary"] = after_summary
    out.setdefault("dry_run", not bool(out.get("write_applied", False)))
    out.setdefault("write_applied", False)
    out.setdefault("audit_id", None)
    out.setdefault("backup_path", None)
    out.setdefault("rollback_hint", None)
    return out


@contextmanager
def cli_invocation_scope(ctx: CliInvocationContext) -> Iterator[None]:
    token = _cli_context.set(ctx)
    try:
        yield
    finally:
        _cli_context.reset(token)


@contextmanager
def json_output_scope(*, enabled: bool) -> Iterator[None]:
    """Route stray print() and logging to stderr while reserving real stdout for emit_json()."""
    if not enabled:
        yield
        return
    saved_stdout = sys.stdout
    token = _real_stdout.set(saved_stdout)
    emitted_token = _json_emitted_count.set(0)
    saved_handler_streams: list[tuple[logging.StreamHandler[Any], Any]] = []
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is saved_stdout:
            saved_handler_streams.append((handler, handler.stream))
            handler.stream = sys.stderr
    try:
        sys.stdout = sys.stderr
        yield
    finally:
        sys.stdout = saved_stdout
        for handler, original_stream in saved_handler_streams:
            handler.stream = original_stream
        _json_emitted_count.reset(emitted_token)
        _real_stdout.reset(token)


@contextmanager
def capture_argparse_stderr() -> Iterator[io.StringIO]:
    """Capture argparse stderr messages so --json mode can wrap them into a single JSON error."""
    buf = io.StringIO()
    saved_stderr = sys.stderr
    try:
        sys.stderr = buf
        yield buf
    finally:
        sys.stderr = saved_stderr


def handle_local_version(*, as_json: bool, repo_root: Path | None = None) -> int:
    """Strictly offline read of local VERSION file (never touches .env, git, or network)."""
    base = (repo_root or repo_base()).resolve()
    version_path = base / "VERSION"
    try:
        value = version_path.read_text(encoding="utf-8").strip()
        if not VERSION_RE.match(value):
            raise ValueError(f"invalid VERSION format: {value!r}")
    except (OSError, ValueError) as exc:
        err = AgentToolError(
            code="CONFIG_ERROR",
            message=f"failed to read local VERSION: {exc}",
            details={"version_path": str(version_path)},
        )
        if as_json:
            return emit_error_json(err, tool_name="om.version.local", exit_code=2)
        sys.stderr.write(f"error: {err.message}\n")
        return 2

    if as_json:
        return emit_json(
            build_response(
                tool_name="om.version.local",
                ok=True,
                data={
                    "cli": "om",
                    "version": value,
                    "source": "local_version_file",
                    "network_checked": False,
                },
                meta={"read_only": True},
            )
        )
    active_real_stdout().write(f"om {value}\n")
    active_real_stdout().flush()
    return 0


__all__ = [
    "CliInvocationContext",
    "active_real_stdout",
    "apply_json_mode_to_namespace",
    "attach_global_flags_to_parser",
    "capture_argparse_stderr",
    "cli_invocation_scope",
    "current_cli_context",
    "dumps_json",
    "emit_error_json",
    "emit_json",
    "ensure_write_contract_fields",
    "explicit_env_file",
    "explicit_runtime_root",
    "extract_command_tokens",
    "handle_local_version",
    "is_json_mode",
    "is_no_local_env_file",
    "is_schema_invocation",
    "is_stage2_new_machine_command",
    "is_top_level_version_invocation",
    "json_already_emitted",
    "json_output_scope",
    "parse_cli_invocation",
    "require_expected_source_sha256_in_json_mode",
    "resolve_effective_rebuild_runtime_root",
    "strip_leading_global_flags",
    "strip_trailing_global_flags_for_standalone",
    "validate_output_format_flags",
]
