from __future__ import annotations

import argparse
import contextlib
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


CURRENT_PYTHON = sys.executable

PYTHON_MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"


def _futu_service_account(
    *,
    host: str = "127.0.0.1",
    port: object = 11111,
    opend_root: str | Path | None = None,
) -> dict[str, object]:
    futu: dict[str, object] = {"host": host, "port": port}
    if opend_root is not None:
        futu["opend_root"] = str(opend_root)
    return {"type": "futu", "futu": futu}


def _write_service_account_config(path: Path, settings: dict[str, dict[str, object]]) -> Path:
    path.write_text(
        json.dumps({"accounts": list(settings), "account_settings": settings}),
        encoding="utf-8",
    )
    return path


def _two_futu_service_accounts(
    tmp_path: Path,
    *,
    lx_port: object = 11111,
    sy_port: object = 11112,
) -> dict[str, dict[str, object]]:
    return {
        "lx": _futu_service_account(port=lx_port, opend_root=tmp_path / "opend-lx"),
        "sy": _futu_service_account(port=sy_port, opend_root=tmp_path / "opend-sy"),
    }


def _write_upgrade_release_skeleton(path: Path, version: str) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (path / "configs").mkdir(exist_ok=True)
    (path / "requirements").mkdir(exist_ok=True)
    (path / "constraints").mkdir(exist_ok=True)
    (path / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (path / "constraints.txt").write_text("-c constraints/runtime.txt\n", encoding="utf-8")
    (path / "requirements" / "runtime.txt").write_text("", encoding="utf-8")
    (path / "constraints" / "runtime.txt").write_text("", encoding="utf-8")
    bot = path / "src/application/bot"
    control = bot / "control"
    control.mkdir(parents=True, exist_ok=True)
    for package in (path / "src", path / "src/application", bot, control):
        (package / "__init__.py").write_text("", encoding="utf-8")
    (bot / "host.py").write_text("# Isolated Python Bot host fixture\n", encoding="utf-8")
    (bot / "runtime.py").write_text("# Isolated Python Bot runtime fixture\n", encoding="utf-8")
    (bot / "host_store.py").write_text("# Isolated deterministic outbox fixture\n", encoding="utf-8")
    (bot / "host_schema.py").write_text("# Isolated deterministic host schema fixture\n", encoding="utf-8")
    (control / "inbound_service.py").write_text("# Isolated deterministic inbound fixture\n", encoding="utf-8")
    (control / "audit.py").write_text("# Isolated deterministic audit fixture\n", encoding="utf-8")
    (control / "runtime.py").write_text("# Isolated deterministic runtime fixture\n", encoding="utf-8")
    (path / "scripts").mkdir(exist_ok=True)


def _write_systemd_units_from_bundle(bundle: dict, systemd_root: Path, *, skip: set[str] | None = None) -> None:
    skip = skip or set()
    systemd_root.mkdir(parents=True, exist_ok=True)
    for item in bundle["files"]:
        if item.get("kind") not in {"systemd_service", "systemd_timer"}:
            continue
        name = Path(item["install_path"]).name
        if name in skip:
            continue
        (systemd_root / name).write_text(item["content"], encoding="utf-8")


def _write_runtime_target_with_server_deps(path: Path) -> None:
    _write_upgrade_release_skeleton(path, "1.0.1")
    (path / "requirements" / "server.txt").write_text("", encoding="utf-8")
    (path / "constraints" / "server.txt").write_text("", encoding="utf-8")


def _create_fake_venv_python_at(venv_dir: Path) -> None:
    venv_python = venv_dir / "bin" / "python"
    venv_python.parent.mkdir(parents=True, exist_ok=True)
    venv_python.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_python.chmod(0o755)


def _fake_git_cache_materialize(command: list[str], *, version: str = "1.0.1") -> subprocess.CompletedProcess | None:
    if command[:3] == ["git", "clone", "--mirror"]:
        Path(command[-1]).mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(command, 0, stdout="mirrored\n", stderr="")
    if len(command) >= 3 and command[0] == "git" and str(command[1]).startswith("--git-dir=") and command[2] == "fetch":
        return subprocess.CompletedProcess(command, 0, stdout="fetched\n", stderr="")
    if (
        len(command) >= 4
        and command[0] == "git"
        and str(command[1]).startswith("--git-dir=")
        and command[2] == "archive"
    ):
        tar_path = Path(command[command.index("-o") + 1])
        tar_path.parent.mkdir(parents=True, exist_ok=True)
        tar_path.write_text("fake tar\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="archived\n", stderr="")
    if command[:2] == ["tar", "-xf"]:
        target = Path(command[command.index("-C") + 1])
        _write_upgrade_release_skeleton(target, version)
        (target / "requirements" / "server.txt").write_text("", encoding="utf-8")
        (target / "constraints" / "server.txt").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="extracted\n", stderr="")
    return None






def _fake_release_target_query(
    command: list[str],
    *,
    tags: tuple[str, ...] = ("1.0.0", "1.0.1"),
    remote_url: str = "https://github.com/example/options-monitor.git",
) -> subprocess.CompletedProcess | None:
    if command[:3] == ["git", "config", "--get"]:
        return subprocess.CompletedProcess(command, 0, stdout=f"{remote_url}\n", stderr="")
    if (
        len(command) >= 4
        and command[0] == "git"
        and str(command[1]).startswith("--git-dir=")
        and command[2:4] == ["config", "--get"]
    ):
        return subprocess.CompletedProcess(command, 0, stdout=f"{remote_url}\n", stderr="")
    if (
        len(command) >= 3
        and command[0] == "git"
        and str(command[1]).startswith("--git-dir=")
        and command[2] == "for-each-ref"
    ):
        stdout = "".join(f"{index:x} refs/tags/v{version}\n" for index, version in enumerate(tags, start=1))
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
    return None



def _mock_published_releases(monkeypatch, *, tags=("v1.0.0", "v1.0.1", "v2.0.0"),
                             repository="example/options-monitor"):
    """Opt-in HTTP fixtures: exact known URLs, no unplanned request or live HTTP."""
    import copy
    import src.application.release_target as release_target

    base = f"https://api.github.com/repos/{repository}"
    responses = {}
    calls = []
    for release_id, tag in enumerate(tags, start=1):
        responses[f"{base}/releases/tags/{tag}"] = {
            "id": release_id, "tag_name": tag, "draft": False, "published_at": "2026-10-25T00:00:00Z",
        }
        responses[f"{base}/releases/{release_id}/assets?per_page=100&page=1"] = [
            {"name": name, "state": "uploaded", "size": 1}
            for name in ("VERSION", "om-agent-spec.json", f"options-monitor-{tag}.tar.gz")
        ]

    def get(url, *, timeout):
        calls.append((url, timeout))
        if url not in responses:
            raise AssertionError(f"unplanned GitHub request: {url}")
        value = responses[url]
        if isinstance(value, Exception):
            raise value
        return copy.deepcopy(value)

    def unexpected(*args, **kwargs):
        raise AssertionError("live HTTP transport is forbidden")

    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(release_target, "build_opener", unexpected)
    monkeypatch.setattr(release_target, "_github_get_json", get)
    return responses, calls

def _install_complete_systemd_bundle(bundle: dict, systemd_root: Path) -> None:
    systemd_root.mkdir(parents=True, exist_ok=True)
    live_root = Path("/etc/systemd/system")
    for item in bundle["files"]:
        kind = str(item.get("kind") or "")
        if kind in {"systemd_service", "systemd_timer"}:
            path = systemd_root / Path(item["install_path"]).name
        elif kind in {"systemd_dropin", "systemd_secret_dropin"}:
            path = systemd_root / Path(item["install_path"]).relative_to(live_root)
        elif kind == "systemd_executable":
            path = Path(item["install_path"])
        else:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(item["content"], encoding="utf-8")
        if item.get("mode") is not None:
            path.chmod(int(item["mode"]))


def _legacy_credential_migration_fixture(monkeypatch, tmp_path: Path) -> dict[str, object]:
    import src.application.service_deploy as service_deploy_module
    import src.application.service_drift as service_drift_module

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    libexec = tmp_path / "libexec"
    legacy_helper = libexec / "options-monitor-materialize-feishu-agent-credential"
    target_helper = libexec / "options-monitor-materialize-service-credentials"
    legacy_env = tmp_path / "run" / "options-monitor-feishu-agent.env"
    repo.mkdir()
    runtime.mkdir()
    monkeypatch.setattr(
        service_deploy_module,
        "DEFAULT_SECRET_CREDENTIAL_HELPER",
        target_helper,
    )
    monkeypatch.setattr(
        service_drift_module,
        "DEFAULT_SECRET_CREDENTIAL_HELPER",
        target_helper,
    )
    bundle = service_deploy_module.render_service_bundle(
        target="systemd",
        repo_root=repo,
        runtime_root=runtime,
        accounts=["lx"],
        markets=["us"],
        include_quality_monitoring=True,
        include_feishu_agent_credential=True,
        feishu_agent_credential_helper_path=legacy_helper,
        feishu_agent_credential_env_file=legacy_env,
        use_default_deploy_user=False,
    )
    files = {item["relative_path"]: item for item in bundle["files"]}
    (runtime / "service.profile.json").write_text(
        files["service.profile.json"]["content"],
        encoding="utf-8",
    )
    _install_complete_systemd_bundle(bundle, systemd_root)
    legacy_env.parent.mkdir(parents=True, exist_ok=True)
    legacy_env.write_text("OM_FEISHU_BOT_APP_SECRET=not-a-real-secret\n", encoding="utf-8")
    compat = systemd_root / "options-monitor-trade-intake.service.d" / service_drift_module.SECRET_BACKEND_COMPAT_DROPIN
    compat.parent.mkdir(parents=True, exist_ok=True)
    compat.write_text(
        "[Service]\nLoadCredential=\nLoadCredentialEncrypted=\nEnvironment=OM_SECRET_BACKEND=env\n",
        encoding="utf-8",
    )
    return {
        "repo": repo,
        "runtime": runtime,
        "systemd_root": systemd_root,
        "legacy_helper": legacy_helper,
        "target_helper": target_helper,
        "legacy_env": legacy_env,
        "compat": compat,
        "store": tmp_path / "credstore.encrypted",
    }


def _credential_migration_runner(
    calls: list[list[str]],
    *,
    decrypt_ok: bool = True,
    restart_failures: list[int] | None = None,
):  # type: ignore[no-untyped-def]
    failures = restart_failures if restart_failures is not None else []

    def _run_cmd(command, **_kwargs):  # type: ignore[no-untyped-def]
        command = list(command)
        calls.append(command)
        if command[:2] == ["/usr/bin/findmnt", "--noheadings"]:
            return subprocess.CompletedProcess(command, 0, stdout="tmpfs\n", stderr="")
        if "/usr/bin/systemd-creds" in command:
            return subprocess.CompletedProcess(
                command,
                0 if decrypt_ok else 1,
                stdout="must-not-be-captured",
                stderr="must-not-be-captured",
            )
        if "is-enabled" in command:
            return subprocess.CompletedProcess(command, 0, stdout="enabled\n", stderr="")
        if "is-active" in command:
            return subprocess.CompletedProcess(command, 0, stdout="active\n", stderr="")
        if "--property=Result" in command:
            return subprocess.CompletedProcess(command, 0, stdout="success\n", stderr="")
        if "restart" in command and command[-1].endswith(".service") and failures:
            failures[0] -= 1
            if failures[0] >= 0:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="failed")
            failures.clear()
        return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

    return _run_cmd


RELEASE_TAGS = ("1.0.0", "1.0.1")


def _write_cloned_release_with_server_deps(target: Path, version: str = "1.0.1") -> None:
    """Release tree that the fake ``git clone`` fallback materializes.

    Mirrors the tree an upgrade reads when the release carries ``server.txt``
    dependency files in addition to the runtime ones.
    """

    target.mkdir(parents=True)
    (target / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (target / "requirements").mkdir()
    (target / "constraints").mkdir()
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "constraints.txt").write_text("-c constraints/runtime.txt\n", encoding="utf-8")
    (target / "requirements" / "runtime.txt").write_text("", encoding="utf-8")
    (target / "constraints" / "runtime.txt").write_text("", encoding="utf-8")
    (target / "requirements" / "server.txt").write_text("", encoding="utf-8")
    (target / "constraints" / "server.txt").write_text("", encoding="utf-8")


def _write_cloned_release_with_configs(
    target: Path,
    version: str = "1.0.1",
    *,
    system_json: bool = True,
) -> None:
    """Release tree that the fake ``git clone`` fallback materializes.

    Mirrors the older release layout: a ``configs`` directory instead of the
    ``server.txt`` dependency files.
    """

    target.mkdir(parents=True)
    (target / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (target / "configs").mkdir()
    if system_json:
        (target / "configs" / "system.json").write_text("{}", encoding="utf-8")
    (target / "requirements").mkdir()
    (target / "constraints").mkdir()
    (target / "requirements.txt").write_text("-r requirements/runtime.txt\n", encoding="utf-8")
    (target / "constraints.txt").write_text("-c constraints/runtime.txt\n", encoding="utf-8")
    (target / "requirements" / "runtime.txt").write_text("", encoding="utf-8")
    (target / "constraints" / "runtime.txt").write_text("", encoding="utf-8")


def _fake_release_compensation_command(command, *, run_cmd, service_drift_fn=None):
    """Execute the bounded child sequence against isolated test command fakes.

    Real subprocess ownership/isolation is separately exercised by integration
    tests; this adapter preserves existing service transition fixture coverage.
    """
    from src.application import service_upgrade as upgrade

    if len(command) < 6 or command[1:3] != ["-I", "-c"] or command[3] != upgrade._RESTORED_SERVICE_COMPENSATION:
        return None
    stdout = io.StringIO()
    original_path = sys.path[:]
    code = 0
    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", ["-c", *command[4:]]))
            stack.enter_context(patch.object(subprocess, "run", run_cmd))
            if service_drift_fn is not None:
                stack.enter_context(patch.object(upgrade, "service_drift", service_drift_fn))
            stack.enter_context(contextlib.redirect_stdout(stdout))
            try:
                exec(compile(command[3], "<restored-compensation-fixture>", "exec"), {})
            except SystemExit as exc:
                code = exc.code
    finally:
        sys.path[:] = original_path
    return subprocess.CompletedProcess(command, code, stdout=stdout.getvalue(), stderr="")


def _fake_release_drift_command(
    command: list[str],
    *,
    run_cmd=None,  # type: ignore[no-untyped-def]
    service_drift_fn=None,  # type: ignore[no-untyped-def]
) -> subprocess.CompletedProcess | None:
    """Answer ``<release>/om service drift ...`` the way the real CLI does.

    The upgrade hands its post-switch reconcile to the release that is now
    current, so the desired unit bundle comes from that release's code instead of
    the upgrading process's. Tests stand in for that executable by running the
    real CLI handler in process: the ambient ``OM_SYSTEMD_UNIT_ROOT`` keeps drift
    off the host systemd, and the response travels back as the same stdout JSON
    the CLI prints. ``run_cmd`` is the ambient command fake — the release's ``om``
    issues its own systemctl calls, and running it in process means they have to
    be answered by the fake that stands in for systemd everywhere else.
    """

    compensation = _fake_release_compensation_command(
        command, run_cmd=run_cmd, service_drift_fn=service_drift_fn)
    if compensation is not None:
        return compensation
    if len(command) < 3 or Path(str(command[0])).name != "om" or command[1:3] != ["service", "drift"]:
        return None
    options: dict[str, str] = {}
    flags: set[str] = set()
    index = 3
    while index < len(command):
        token = str(command[index])
        if token.startswith("--"):
            if index + 1 < len(command) and not str(command[index + 1]).startswith("--"):
                options[token] = str(command[index + 1])
                index += 2
                continue
            flags.add(token)
        index += 1

    from src.interfaces.cli.service_ops import handle_service_update_command

    handler_kwargs: dict[str, object] = {}
    if service_drift_fn is not None:
        handler_kwargs["service_drift_fn"] = service_drift_fn
    elif run_cmd is not None:
        from functools import partial

        from src.application.service_drift import service_drift

        handler_kwargs["service_drift_fn"] = partial(service_drift, run_cmd=run_cmd)
    try:
        response = handle_service_update_command(
            argparse.Namespace(
                command="service",
                service_command="drift",
                repo_root=options.get("--repo-root"),
                runtime_root=options.get("--runtime-root"),
                profile_path=options.get("--profile-path"),
                confirm="--confirm" in flags,
                yes=False,
                preserve_activation_state="--preserve-activation-state" in flags,
                output=options.get("--output"),
            ),
            **handler_kwargs,
        )
    except Exception as exc:  # a real `om` reports its failures as a non-zero exit
        return subprocess.CompletedProcess(command, 1, stdout="", stderr=f"{type(exc).__name__}: {exc}")
    return subprocess.CompletedProcess(
        command,
        0 if response.get("ok", True) else 1,
        stdout=json.dumps(response),
        stderr="",
    )


def _fake_dependency_wheel(command: list[str]) -> None:
    if "pip" in command and "wheel" in command and "--wheel-dir" in command:
        destination = Path(command[command.index("--wheel-dir") + 1])
        (destination / "fixture_dependency-1.0-py3-none-any.whl").touch()


def _fake_upgrade_release_runner(
    record=None,  # type: ignore[no-untyped-def]
    *,
    tags: tuple[str, ...] = RELEASE_TAGS,
    version: str = "1.0.1",
    materialize: bool = True,
    clone_release=None,  # type: ignore[no-untyped-def]
    venv_stdout: str = "venv\n",
    tail=None,  # type: ignore[no-untyped-def]
):  # type: ignore[no-untyped-def]
    """Compose the RunCmd fake shared by the service_upgrade/service_rollback tests.

    Claims, in this order: release-tag discovery, git-cache materialization, the
    ``git clone`` release skeleton (only when ``clone_release`` is given, so a
    caller that wants the clone command to fall through can pass ``None``), and
    ``python -m venv``.  ``record(command, kwargs)`` observes every command;
    ``tail(command)`` handles whatever the leading branches did not claim and
    may return ``None`` to fall back to the plain success result.
    """

    query_runner = _fake_systemd_query_runner()

    def _run_cmd(command, **kwargs):  # type: ignore[no-untyped-def]
        command = list(command)
        if record is not None:
            record(command, kwargs)
        target_query = _fake_release_target_query(command, tags=tags)
        if target_query is not None:
            return target_query
        if materialize:
            materialized = _fake_git_cache_materialize(command, version=version)
            if materialized is not None:
                return materialized
        if clone_release is not None and command[:2] == ["git", "clone"]:
            clone_release(Path(command[-1]))
            return subprocess.CompletedProcess(command, 0, stdout="cloned\n", stderr="")
        if command[:3] == [CURRENT_PYTHON, "-m", "venv"]:
            _create_fake_venv_python_at(Path(command[-1]))
            return subprocess.CompletedProcess(command, 0, stdout=venv_stdout, stderr="")
        drift = _fake_release_drift_command(command, run_cmd=_run_cmd)
        if drift is not None:
            return drift
        if tail is not None:
            result = tail(command)
            if result is not None:
                return result
        _fake_dependency_wheel(command)
        return query_runner(command, **kwargs)

    return _run_cmd


def _fake_legacy_config_build(command: list[str]) -> subprocess.CompletedProcess | None:
    """Answer ``./om config build --source legacy`` by writing the output config."""

    if command[:6] == ["./om", "config", "build", "--source", "legacy", "--market"]:
        Path(command[-1]).write_text('{"ok": true}\n', encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="built\n", stderr="")
    return None


def _fake_systemd_query_runner(
    record=None,  # type: ignore[no-untyped-def]
    *,
    enabled: str = "enabled\n",
    active: str = "active\n",
    result: str = "success\n",
    fallback: str = "ok\n",
):  # type: ignore[no-untyped-def]
    """RunCmd fake answering the systemctl queries service_drift issues."""

    def _run_cmd(command, **kwargs):  # type: ignore[no-untyped-def]
        command = list(command)
        if record is not None:
            record(command, kwargs)
        if "is-enabled" in command:
            return subprocess.CompletedProcess(command, 0, stdout=enabled, stderr="")
        if "is-active" in command:
            return subprocess.CompletedProcess(command, 0, stdout=active, stderr="")
        if "show" in command and "--property=Result" in command:
            return subprocess.CompletedProcess(command, 0, stdout=result, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout=fallback, stderr="")

    return _run_cmd


def _render_bundle(
    repo_root: Path,
    runtime_root: Path | None = None,
    *,
    target: str = "systemd",
    **kwargs: object,
) -> dict:
    """Render a service bundle rooted at ``repo_root``.

    ``runtime_root`` stays optional because the rejection tests render before a
    runtime root exists.
    """

    from src.application.service_deploy import render_service_bundle

    if runtime_root is None:
        return render_service_bundle(
            target=target,
            repo_root=repo_root,
            **kwargs,  # type: ignore[arg-type]
        )
    return render_service_bundle(
        target=target,
        repo_root=repo_root,
        runtime_root=runtime_root,
        **kwargs,  # type: ignore[arg-type]
    )


def _drift_roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create the repo/runtime/systemd roots a ``service_drift`` fixture needs."""

    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    systemd_root = tmp_path / "systemd"
    repo.mkdir()
    runtime.mkdir()
    return repo, runtime, systemd_root


def _synthetic_drift_context(monkeypatch, tmp_path: Path, *, target="systemd", skip=None):
    """Build inert installed definitions; no generated command is executed."""
    from src.application import service_deploy as deploy, service_drift as drift
    from src.interfaces.cli import main as cli

    tmp_path.mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    repo, runtime, units = _drift_roots(tmp_path)
    env = runtime / "empty.env"
    config = runtime / "config.us.json"
    data = runtime / "portfolio.runtime.json"
    env.write_text("", encoding="utf-8")
    data.write_text("{}", encoding="utf-8")
    config.write_text(json.dumps({
        "accounts": ["fixture"], "portfolio": {"data_config": str(data)},
        "notifications": {}, "trade_intake": {"enabled": False},
    }), encoding="utf-8")
    for name, path in {
        "OM_ENV_FILE": env, "OM_RUNTIME_ROOT": runtime,
        "OM_SYSTEMD_UNIT_ROOT": units, "OM_DATA_CONFIG": data,
    }.items():
        monkeypatch.setenv(name, str(path))
    monkeypatch.setattr(cli, "repo_base", lambda: repo)
    for name, relative in {
        "DEFAULT_FEISHU_AGENT_CREDENTIAL_HELPER": "libexec/legacy-helper",
        "DEFAULT_FEISHU_AGENT_CREDENTIAL_STORE": "credstore/agent",
        "DEFAULT_FEISHU_HOLDINGS_CREDENTIAL_STORE": "credstore/holdings",
        "DEFAULT_FEISHU_AGENT_CREDENTIAL_ENV_FILE": "run/credential.env",
        "DEFAULT_SECRET_CREDENTIAL_HELPER": "libexec/secret-helper",
        "DEFAULT_SECRET_CREDENTIAL_STORE_ROOT": "credstore/encrypted",
    }.items():
        for module in (deploy, drift):
            monkeypatch.setattr(module, name, tmp_path / relative)
    monkeypatch.setattr(drift, "LEGACY_FEISHU_AGENT_CREDENTIAL_UNIT_PATH", tmp_path / "legacy.service")
    forbidden = []

    def fail(name):
        def unexpected(*_args, **_kwargs):
            forbidden.append(name)
            raise AssertionError(f"unexpected synthetic drift boundary: {name}")
        return unexpected

    monkeypatch.setattr(drift, "subprocess", SimpleNamespace(
        run=fail("subprocess.run"), TimeoutExpired=subprocess.TimeoutExpired,
    ))
    for name in ("_write_text_with_sudo_fallback", "_delete_unit_with_sudo_fallback", "credential_spec"):
        monkeypatch.setattr(drift, name, fail(name))
    for name in (
        "default_systemd_deploy_user", "_opend_service_plans_from_authoring_config",
        "_legacy_opend_service_plan", "_systemd_secret_bindings",
    ):
        monkeypatch.setattr(deploy, name, fail(name))
    bundle = _render_bundle(
        repo, runtime, target=target, accounts=["fixture"], markets=["us"],
        config_paths={"us": config}, env_file=env, deploy_home=home,
        use_default_deploy_user=False, include_auto_upgrade=False, include_opend=False,
        include_feishu_ws=False, include_wechat_clawbot=False, include_quality_monitoring=False,
        include_feishu_agent_credential=False, include_secret_credentials=False,
    )
    profile = drift._bundle_profile(bundle)
    # Presence blocks legacy host inference; null matches the renderer's absent value.
    profile["feishu_agent_credential"] = None
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    ctx = {"systemd_unit_root": units}
    install_files = [item for item in bundle["files"] if item["kind"] in {
        "systemd_service", "systemd_timer", "launchd_plist",
    }]
    resolved = [(item, drift._install_path(item, provider=target, ctx=ctx)) for item in install_files]
    for _item, path in resolved:
        assert path.is_relative_to(home if target == "launchd" else units)
    if target == "systemd":
        _write_systemd_units_from_bundle(bundle, units, skip=skip)
    else:
        for item, path in resolved:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(item["content"], encoding="utf-8")

    def inventory():
        return {
            path.relative_to(tmp_path).as_posix(): None if path.is_dir() else path.read_bytes()
            for path in tmp_path.rglob("*")
        }

    assert forbidden == []
    return {
        "repo": repo, "runtime": runtime, "units": units, "home": home,
        "profile_path": profile_path, "profile": profile, "bundle": bundle,
        "forbidden": forbidden, "fail": fail, "inventory": inventory,
        "timers": sorted(Path(item["install_path"]).name for item in install_files if item["kind"] == "systemd_timer"),
    }


def _guard_original_credential_migration(monkeypatch, fixture):
    """Record the original probes and block every later migration side effect."""
    from src.application import service_drift as owner

    real_render = owner._expected_bundle_from_profile
    real_drift = owner.service_drift
    original_calls = []
    render_calls = []

    def original_render(profile, **kwargs):
        if profile != fixture["profile"]:
            fixture["fail"]("target profile render")()
        render_calls.append(profile)
        return real_render(profile, **kwargs)

    def original_drift(**kwargs):
        if kwargs.get("confirm") is not False or kwargs.get("profile") != fixture["profile"]:
            fixture["fail"]("target or confirmed migration reconcile")()
        original_calls.append(kwargs)
        return real_drift(**kwargs)

    monkeypatch.setattr(owner, "_expected_bundle_from_profile", original_render)
    monkeypatch.setattr(owner, "service_drift", original_drift)
    for name in (
        "_preflight_encrypted_credentials", "_backup_service_profile", "_active_credential_consumers",
        "_rollback_secret_credential_migration", "_restart_and_verify_credential_consumers",
    ):
        monkeypatch.setattr(owner, name, fixture["fail"](name))
    return original_calls, render_calls


def _drift_at(
    repo_root: Path,
    runtime_root: Path,
    systemd_unit_root: Path,
    **kwargs: object,
):  # type: ignore[no-untyped-def]
    """Run ``service_drift`` against an explicit repo/runtime/unit root triple."""

    from src.application.service_drift import service_drift

    return service_drift(
        repo_root=repo_root,
        runtime_root=runtime_root,
        systemd_unit_root=systemd_unit_root,
        **kwargs,  # type: ignore[arg-type]
    )
