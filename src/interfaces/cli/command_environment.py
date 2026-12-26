"""Bind ordinary settings to one CLI invocation, including nested menu calls."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
from typing import Iterator

from src.application.runtime_paths import (
    read_runtime_root_record,
    runtime_root_record_path,
    runtime_root_scope,
    user_record_discovery_scope,
)
from src.application.settings import (
    bootstrap_process_env,
    command_env_file_scope,
    resolve_env_file_path,
    restore_bootstrapped_env_file_sources,
    snapshot_bootstrapped_env_file_sources,
)
from src.interfaces.cli.cli_runtime import (
    is_json_mode,
    is_schema_invocation,
    is_stage2_new_machine_command,
    is_top_level_version_invocation,
    parse_cli_invocation,
)


def _option(argv: list[str], *names: str) -> str | None:
    value = None
    for index, word in enumerate(argv):
        if word == "--":
            break
        for name in names:
            if word.startswith(name + "="):
                value = word.split("=", 1)[1]
            elif word == name and index + 1 < len(argv):
                value = argv[index + 1]
    return value


@contextmanager
def command_environment(
    argv: list[str], *, repo_root: Path, discover_local: bool = False,
    user_home: Path | None = None,
) -> Iterator[None]:
    # Menus, help, local --version, and --schema must never load .env or user_record.
    if (
        not argv
        or argv[:2] == ["setup", "init"]
        or argv[0] == "help"
        or any(arg in {"--help", "-h"} for arg in argv)
        or is_top_level_version_invocation(argv)
        or is_schema_invocation(argv)
    ):
        yield
        return
    before = dict(os.environ)
    before_sources = snapshot_bootstrapped_env_file_sources()
    invocation = parse_cli_invocation(argv)
    no_local_env = invocation.no_local_env_file
    legacy_setup_check = (
        argv[:2] == ["setup", "check"]
        and not is_json_mode()
        and not invocation.json_mode
    )
    env_file = _option(argv, "--env-file") or before.get("OM_ENV_FILE")
    root = _option(argv, "--runtime-root", "--rebuild-runtime-root")
    source = "argument"
    config = _option(argv, "--config-yaml", "--config-path", "--config")
    # Preserve existing OM_RUNTIME_ROOT > --config* precedence for all legacy calls
    # (including legacy JSON commands and switching --format json <-> --json).
    # Only explicit --no-local-env-file + --config* or Stage 2 new native machine
    # resources/subcommands prioritize explicit --config* parent ahead of OM_RUNTIME_ROOT.
    config_beats_env_root = bool(
        config and (no_local_env or is_stage2_new_machine_command(argv))
    )
    if not root and config_beats_env_root:
        root = str(Path(config).expanduser().resolve().parent)
        source = "argument"
    if not root and before.get("OM_RUNTIME_ROOT"):
        root = before["OM_RUNTIME_ROOT"]
        source = "env:OM_RUNTIME_ROOT"
    if not root and config:
        root = str(Path(config).expanduser().resolve().parent)
        source = "argument"
    allow_discovery = discover_local and not no_local_env
    if not root and allow_discovery:
        record = runtime_root_record_path(user_home=user_home)
        if record.exists() or record.is_symlink():
            root = str(read_runtime_root_record(record))
            source = "user_record"
    if not env_file and root and not no_local_env:
        candidate = Path(root).expanduser() / "options-monitor.env"
        if candidate.is_file():
            env_file = str(candidate)
    resolved_env_file: Path | None = None
    try:
        try:
            if env_file or allow_discovery:
                effective = bootstrap_process_env(
                    repo_root=repo_root, env_file=env_file,
                    include_local_env_file=allow_discovery and not root,
                )
                if effective is not None and getattr(effective, "env_file", None) is not None:
                    resolved_env_file = effective.env_file
            if resolved_env_file is None and env_file:
                resolved_env_file = resolve_env_file_path(env_file, repo_root=repo_root)
            # The selected instance takes precedence over an env-file's runtime pointer.
            if root:
                os.environ["OM_RUNTIME_ROOT"] = str(Path(root).expanduser().resolve())
        finally:
            # Bootstrap can fail after setting some keys; those also belong to us.
            changed = {key for key in before.keys() | os.environ.keys() if before.get(key) != os.environ.get(key)}
        with user_record_discovery_scope(allow=(not no_local_env) or legacy_setup_check):
            with command_env_file_scope(resolved_env_file, raw_env_file=env_file):
                with runtime_root_scope(root, source=source):
                    yield
    finally:
        # Restore only our bootstrap keys; unrelated command state is not ours.
        for key in changed:
            if key in before:
                os.environ[key] = before[key]
            else:
                os.environ.pop(key, None)
        restore_bootstrapped_env_file_sources(before_sources)
