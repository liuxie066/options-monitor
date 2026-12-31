#!/usr/bin/env python3
"""Standalone real-uv isolated install verifier for CI and local runs.

Verifies only installer isolation, real archive + uv venv creation, L006
--no-install-cli printed command contract, release module origin, independent
OM_RUNTIME_ROOT, and preservation of pre-existing wrapper/config state.
Performs zero business validation (no scan, broker, ledger, or notifications).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _detect_python312(explicit: str | None) -> str:
    candidates = [explicit] if explicit else [shutil.which("python3.12"), sys.executable, shutil.which("python3")]
    for candidate in candidates:
        if not candidate:
            continue
        probe = subprocess.run(
            [candidate, "-c", "import sys; raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0:
            return candidate
    raise RuntimeError("Python 3.12 executable not found; pass --python PATH")


def _detect_uv(explicit: str | None) -> str:
    candidate = explicit or shutil.which("uv")
    if not candidate:
        raise RuntimeError("uv executable not found on PATH; pass --uv PATH")
    resolved = shutil.which(candidate) or candidate
    probe = subprocess.run([resolved, "--version"], capture_output=True, text=True)
    if probe.returncode != 0:
        raise RuntimeError(f"uv executable is unusable: {resolved}: {probe.stderr.strip()}")
    return resolved


def build_working_tree_archive(repo_root: Path, archive_path: Path, scratch_dir: Path) -> tuple[Path, str]:
    """Snapshot the current working tree (including uncommitted changes) honoring .gitattributes."""
    objects_dir = scratch_dir / "git-objects"
    objects_dir.mkdir(parents=True, exist_ok=True)
    source_objects = subprocess.check_output(
        ["git", "-C", str(repo_root), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
        text=True,
    ).strip()
    env = {
        **os.environ,
        "GIT_INDEX_FILE": str(scratch_dir / "git-index"),
        "GIT_OBJECT_DIRECTORY": str(objects_dir),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": source_objects,
    }
    subprocess.run(["git", "-C", str(repo_root), "read-tree", "HEAD"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo_root), "add", "--update"], env=env, check=True)
    untracked = subprocess.check_output(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard", "-z"],
        env=env,
    ).decode("utf-8", errors="surrogateescape").split("\0")
    paths = {path for name in untracked if name for path in (Path(name), *Path(name).parents)}
    paths.discard(Path("."))
    if paths:
        attr_input = ("\0".join(sorted(path.as_posix() for path in paths)) + "\0").encode("utf-8")
        attributes = subprocess.check_output(
            ["git", "-C", str(repo_root), "check-attr", "--cached", "-z", "--stdin", "export-ignore"],
            env=env,
            input=attr_input,
        ).decode("utf-8", errors="surrogateescape").split("\0")
        export_ignored = {
            attributes[i]
            for i in range(0, len(attributes) - 1, 3)
            if attributes[i + 2] == "set"
        }
        additions = [
            name
            for name in untracked
            if name and not any(path.as_posix() in export_ignored for path in (Path(name), *Path(name).parents))
        ]
        if additions:
            subprocess.run(["git", "-C", str(repo_root), "add", "--", *additions], env=env, check=True)
    tree = subprocess.check_output(["git", "-C", str(repo_root), "write-tree"], env=env, text=True).strip()
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(repo_root), "archive", "--format=tar.gz", "--output", str(archive_path), tree],
        env=env,
        check=True,
    )
    return archive_path, _sha256_file(archive_path)


def parse_and_validate_no_install_cli_output(
    stdout: str,
    *,
    expected_current: Path,
    expected_runtime: Path,
) -> tuple[str, list[str]]:
    """Enforce L006 --no-install-cli next-steps contract: cd + export + ./om, shlex-quoted, no bare om."""
    lines = stdout.splitlines()
    next_indices = [idx for idx, line in enumerate(lines) if "下一步：运行 OM" in line]
    if not next_indices or next_indices[0] + 2 >= len(lines):
        raise ValueError("install.sh output missing --no-install-cli next-steps guidance")
    next_idx = next_indices[0]
    printed_run_cmd = lines[next_idx + 1].strip()
    printed_help_line = lines[next_idx + 2].strip()

    direct_abs_om = str(expected_current / "om")
    if direct_abs_om in stdout:
        raise ValueError(f"forbidden direct absolute om path in --no-install-cli guidance: {direct_abs_om}")

    clauses = [part.strip() for part in printed_run_cmd.split(" && ")]
    if len(clauses) != 3 or clauses[2] != "./om":
        raise ValueError(f"unexpected --no-install-cli run command structure: {printed_run_cmd!r}")

    cd_tokens = shlex.split(clauses[0])
    if cd_tokens != ["cd", str(expected_current)]:
        raise ValueError(f"cd clause must shell-quote current link as one argument: {clauses[0]!r}")

    export_tokens = shlex.split(clauses[1])
    if export_tokens != ["export", f"OM_RUNTIME_ROOT={expected_runtime}"]:
        raise ValueError(f"export clause must shell-quote OM_RUNTIME_ROOT as one argument: {clauses[1]!r}")

    if printed_run_cmd != (
        f"cd {shlex.quote(str(expected_current))} && export OM_RUNTIME_ROOT={shlex.quote(str(expected_runtime))} && ./om"
    ):
        raise ValueError(f"printed run command does not match canonical shlex-quoted form: {printed_run_cmd!r}")

    if re.search(r"(?<!\./)\bom\s+(help|--schema|bot\b)", printed_help_line) is not None:
        raise ValueError(f"bare `om` command is forbidden in --no-install-cli help line: {printed_help_line!r}")

    printed_help_cmds = re.findall(r"\./om(?:\s+--?[a-z-]+|\s+[a-z-]+)+", printed_help_line)
    if printed_help_cmds != ["./om help", "./om --schema", "./om bot --help"]:
        raise ValueError(f"unexpected --no-install-cli help commands: {printed_help_cmds!r}")

    return printed_run_cmd, printed_help_cmds


def _sanitized_env(
    *,
    home: Path,
    extra_path_prefix: Path | None = None,
    pip_cache_dir: Path | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("OM_RUNTIME_ROOT", "OM_PYTHON", "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PIP_CACHE_DIR"):
        env.pop(key, None)
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    if pip_cache_dir is not None:
        env["PIP_CACHE_DIR"] = str(pip_cache_dir)
    if extra_path_prefix is not None:
        env["PATH"] = f"{extra_path_prefix}:{env.get('PATH', '')}"
    return env


def _seed_old_environment(repo_root: Path, work_root: Path) -> dict[str, Path | str]:
    old_prefix = work_root / "old-prefix"
    old_cwd = old_prefix / "releases" / "v4.6.122"
    (old_cwd / "src" / "interfaces" / "cli").mkdir(parents=True)
    (old_cwd / "scripts").mkdir(parents=True)
    for pkg in ("src", "src/interfaces", "src/interfaces/cli"):
        (old_cwd / pkg / "__init__.py").write_text("", encoding="utf-8")
    (old_cwd / "src" / "interfaces" / "cli" / "main.py").write_text(
        "import sys\n"
        "sys.stderr.write('SENTINEL_OLD_SRC_EXECUTED\\n')\n"
        "raise SystemExit(99)\n",
        encoding="utf-8",
    )
    shutil.copy2(repo_root / "om", old_cwd / "om")
    (old_cwd / "om").chmod(0o755)
    shutil.copy2(repo_root / "scripts" / "python_runtime.sh", old_cwd / "scripts" / "python_runtime.sh")
    old_current = old_prefix / "current"
    old_current.symlink_to(old_cwd, target_is_directory=True)

    old_runtime = work_root / "old-runtime"
    old_runtime.mkdir(parents=True)
    old_config = old_runtime / "config.yaml"
    old_config.write_text("close_advice:\n  enabled: false\n# sentinel-old-runtime-config\n", encoding="utf-8")

    iso_home = work_root / "isolated-home"
    old_wrapper_hit = work_root / "old-wrapper-hit.log"
    old_wrapper = iso_home / ".local" / "bin" / "om"
    old_wrapper.parent.mkdir(parents=True, exist_ok=True)
    old_wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "# options-monitor managed wrapper\n"
        f"# target-prefix: {old_prefix}\n"
        f"printf 'OLD_WRAPPER_CALLED %s\\n' \"$*\" >> {shlex.quote(str(old_wrapper_hit))}\n"
        f"exec {shlex.quote(str(old_current / 'om'))} \"$@\"\n",
        encoding="utf-8",
    )
    old_wrapper.chmod(0o755)

    rt_record = iso_home / ".config" / "options-monitor" / "runtime-root"
    rt_record.parent.mkdir(parents=True, exist_ok=True)
    rt_record.write_text(f"{old_runtime}\n", encoding="utf-8")

    return {
        "old_prefix": old_prefix,
        "old_cwd": old_cwd,
        "old_current": old_current,
        "old_runtime": old_runtime,
        "old_config": old_config,
        "iso_home": iso_home,
        "old_wrapper": old_wrapper,
        "old_wrapper_hit": old_wrapper_hit,
        "rt_record": rt_record,
        "old_wrapper_sha256": _sha256_file(old_wrapper),
        "rt_record_sha256": _sha256_file(rt_record),
        "old_config_sha256": _sha256_file(old_config),
    }


def _prepare_wheelhouse(
    *,
    repo_root: Path,
    python_bin: str,
    target_wheels_dir: Path,
    wheelhouse: Path | None,
    pip_cache_dir: Path | None,
    work_root: Path,
) -> tuple[str, bool]:
    if wheelhouse is not None:
        shutil.copytree(wheelhouse.resolve(), target_wheels_dir)
        return str(wheelhouse.resolve()), True

    target_wheels_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = pip_cache_dir.resolve() if pip_cache_dir is not None else work_root / "isolated-pip-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    wheel_env = _sanitized_env(home=work_root / "wheelhouse-home", pip_cache_dir=cache_dir)
    wheel_env["TMPDIR"] = str(work_root)
    wheel_python = sys.executable if sys.version_info[:2] == (3, 12) else python_bin
    wheel_proc = subprocess.run(
        [
            wheel_python,
            "-m",
            "pip",
            "wheel",
            "--wheel-dir",
            str(target_wheels_dir),
            "-r",
            str(repo_root / "requirements.txt"),
            "-c",
            str(repo_root / "constraints.txt"),
        ],
        cwd=repo_root,
        env=wheel_env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if wheel_proc.returncode != 0:
        raise RuntimeError(
            f"failed to build runtime wheelhouse (exit {wheel_proc.returncode}):\n"
            f"STDOUT:\n{wheel_proc.stdout}\nSTDERR:\n{wheel_proc.stderr}"
        )
    return f"pip_wheel(cache={cache_dir})", False


def run_verification(
    *,
    repo_root: Path,
    archive: Path | None = None,
    uv_bin: str | None = None,
    python_bin: str | None = None,
    wheelhouse: Path | None = None,
    pip_cache_dir: Path | None = None,
) -> dict:
    repo_root = repo_root.resolve()
    version = (repo_root / "VERSION").read_text(encoding="utf-8").strip()
    tag = f"v{version}"
    resolved_uv = _detect_uv(uv_bin)
    resolved_python = _detect_python312(python_bin)
    uv_version = subprocess.check_output([resolved_uv, "--version"], text=True).strip()

    with tempfile.TemporaryDirectory(prefix="om-real-uv-verify-") as raw_tmp:
        work_root = Path(raw_tmp)
        asset_dir = work_root / "assets"
        asset_dir.mkdir()
        archive_name = f"options-monitor-{tag}.tar.gz"
        staged_archive = asset_dir / archive_name

        if archive is not None:
            archive_src = archive.resolve()
            shutil.copy2(archive_src, staged_archive)
            archive_sha = _sha256_file(staged_archive)
            archive_source = str(archive_src)
        else:
            _, archive_sha = build_working_tree_archive(repo_root, staged_archive, work_root / "archive-scratch")
            archive_source = "working_tree_snapshot"

        (asset_dir / f"{archive_name}.sha256").write_text(f"{archive_sha}  {archive_name}\n", encoding="utf-8")

        wheelhouse_source, wheelhouse_prepopulated = _prepare_wheelhouse(
            repo_root=repo_root,
            python_bin=resolved_python,
            target_wheels_dir=asset_dir / "wheels",
            wheelhouse=wheelhouse,
            pip_cache_dir=pip_cache_dir,
            work_root=work_root,
        )

        old = _seed_old_environment(repo_root, work_root)
        iso_home = Path(old["iso_home"])
        old_cwd = Path(old["old_cwd"])
        old_current = Path(old["old_current"])
        old_runtime = Path(old["old_runtime"])
        old_config = Path(old["old_config"])
        old_wrapper = Path(old["old_wrapper"])
        old_wrapper_hit = Path(old["old_wrapper_hit"])
        rt_record = Path(old["rt_record"])

        new_prefix = work_root / "install root with spaces" / "options monitor v2"
        # Use --offline so install.sh consumes the staged local archive & wheels with real uv,
        # zero GitHub Releases API calls (works for unreleased PRs & pre-publish releases),
        # and zero network calls inside install.sh.
        install_cmd = [
            "bash",
            str(repo_root / "scripts" / "install.sh"),
            "--version", tag,
            "--prefix", str(new_prefix),
            "--asset-dir", str(asset_dir),
            "--sha256", archive_sha,
            "--uv", resolved_uv,
            "--python", resolved_python,
            "--offline",
            "--no-install-cli",
        ]

        install_env = _sanitized_env(home=iso_home, extra_path_prefix=iso_home / ".local" / "bin")
        install_env["UV_CACHE_DIR"] = str(work_root / "isolated-uv-cache")
        install_proc = subprocess.run(
            install_cmd,
            cwd=old_cwd,
            env=install_env,
            capture_output=True,
            text=True,
            timeout=300,
        )
        if install_proc.returncode != 0:
            raise RuntimeError(
                f"install.sh failed (exit {install_proc.returncode}):\n"
                f"STDOUT:\n{install_proc.stdout}\nSTDERR:\n{install_proc.stderr}"
            )

        expected_current = new_prefix / "current"
        expected_runtime = new_prefix / "runtime"
        printed_run_cmd, printed_help_cmds = parse_and_validate_no_install_cli_output(
            install_proc.stdout,
            expected_current=expected_current,
            expected_runtime=expected_runtime,
        )

        # Execute the exact printed --no-install-cli run command & help commands in ONE shell
        # starting from old_cwd with the old wrapper FIRST on PATH.
        artifacts = work_root / "exec-artifacts"
        artifacts.mkdir()
        schema_out = artifacts / "schema.json"
        version_out = artifacts / "version.json"
        version_err = artifacts / "version-verbose.stderr"
        probe_out = artifacts / "probe.json"
        probe_code = (
            "import importlib.metadata as m, json, os, sys\n"
            "from pathlib import Path\n"
            "import src.interfaces.cli.main as cli_main\n"
            "import src.application.plugin_runtime as pr\n"
            "def _has_dist(name):\n"
            "    try:\n"
            "        m.distribution(name)\n"
            "        return True\n"
            "    except m.PackageNotFoundError:\n"
            "        return False\n"
            "payload = {\n"
            "    'cwd': str(Path.cwd().resolve()),\n"
            "    'runtime_root': os.environ.get('OM_RUNTIME_ROOT'),\n"
            "    'sys_prefix': str(Path(sys.prefix).resolve()),\n"
            "    'sys_executable': sys.executable,\n"
            "    'cli_main_file': str(Path(cli_main.__file__).resolve()),\n"
            "    'plugin_runtime_file': str(Path(pr.__file__).resolve()),\n"
            "    'catalog_schema': pr.PLUGIN_CATALOG_SCHEMA_VERSION,\n"
            "    'builtin_plugins': {k: pr.builtin_plugin_available(k) for k in pr.PLUGINS},\n"
            "    'retired_distributions': pr.detect_retired_plugin_distributions(),\n"
            "    'lark_oapi_installed': _has_dist('lark-oapi'),\n"
            "    'longbridge_installed': _has_dist('longbridge'),\n"
            "    'lark_oapi_imported': 'lark_oapi' in sys.modules,\n"
            "    'longbridge_imported': 'longbridge' in sys.modules,\n"
            "    'custom_meta_path_finders': [type(f).__name__ for f in sys.meta_path if 'OfficialPlugin' in type(f).__name__ or 'BuiltinLegacyAlias' in type(f).__name__],\n"
            "    'market_opend_installed': pr.plugin_installed('market-opend'),\n"
            "}\n"
            "print(json.dumps(payload))\n"
        )
        shell_script = " && ".join([
            printed_run_cmd,
            printed_help_cmds[0],
            f"{printed_help_cmds[1]} > {shlex.quote(str(schema_out))}",
            printed_help_cmds[2],
            f"PYTHONVERBOSE=1 ./om --version --json > {shlex.quote(str(version_out))} 2> {shlex.quote(str(version_err))}",
            f"./.venv/bin/python -c {shlex.quote(probe_code)} > {shlex.quote(str(probe_out))}",
        ])

        exec_env = _sanitized_env(home=iso_home, extra_path_prefix=iso_home / ".local" / "bin")
        exec_proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", shell_script],
            cwd=old_cwd,
            env=exec_env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if exec_proc.returncode != 0:
            raise RuntimeError(
                f"printed --no-install-cli command chain failed (exit {exec_proc.returncode}):\n"
                f"CMD: {shell_script}\nSTDOUT:\n{exec_proc.stdout}\nSTDERR:\n{exec_proc.stderr}"
            )

        schema_data = json.loads(schema_out.read_text(encoding="utf-8"))
        version_data = json.loads(version_out.read_text(encoding="utf-8"))
        probe_data = json.loads(probe_out.read_text(encoding="utf-8"))
        verbose_stderr = version_err.read_text(encoding="utf-8", errors="replace")

        expected_release = (new_prefix / "releases" / tag).resolve()
        expected_main = (expected_release / "src" / "interfaces" / "cli" / "main.py").resolve()
        expected_pr = (expected_release / "src" / "application" / "plugin_runtime.py").resolve()
        expected_venv = (expected_release / ".venv").resolve()

        if not isinstance(schema_data, dict) or not schema_data:
            raise RuntimeError("invalid --schema JSON output")
        if version_data.get("ok") is not True or (version_data.get("data") or {}).get("version") != version:
            raise RuntimeError(f"--version --json mismatch: {version_data!r}")
        if Path(probe_data["cwd"]).resolve() != expected_release:
            raise RuntimeError(f"cwd mismatch: {probe_data['cwd']} != {expected_release}")
        if Path(probe_data["runtime_root"]).resolve() != expected_runtime.resolve():
            raise RuntimeError(f"OM_RUNTIME_ROOT mismatch: {probe_data['runtime_root']} != {expected_runtime}")
        if Path(probe_data["runtime_root"]).resolve() == old_runtime.resolve():
            raise RuntimeError("new OM_RUNTIME_ROOT collided with old runtime root")
        if Path(probe_data["sys_prefix"]).resolve() != expected_venv:
            raise RuntimeError(f"venv mismatch: {probe_data['sys_prefix']} != {expected_venv}")
        if Path(probe_data["cli_main_file"]).resolve() != expected_main:
            raise RuntimeError(f"CLI module origin mismatch: {probe_data['cli_main_file']} != {expected_main}")
        if Path(probe_data["plugin_runtime_file"]).resolve() != expected_pr:
            raise RuntimeError(f"plugin_runtime origin mismatch: {probe_data['plugin_runtime_file']} != {expected_pr}")
        if probe_data.get("market_opend_installed") is not True:
            raise RuntimeError("default market-opend capability was not available in isolated uv release")
        if probe_data.get("catalog_schema") != 3:
            raise RuntimeError(f"unexpected plugin catalog schema: {probe_data.get('catalog_schema')!r}")
        builtin_map = probe_data.get("builtin_plugins") or {}
        if len(builtin_map) != 7 or not all(builtin_map.values()):
            raise RuntimeError(f"not all built-in capabilities are available: {builtin_map!r}")
        if probe_data.get("retired_distributions"):
            raise RuntimeError(f"retired plugin distributions present in isolated venv: {probe_data['retired_distributions']!r}")
        if probe_data.get("lark_oapi_installed") or probe_data.get("longbridge_installed"):
            raise RuntimeError("optional SDKs (lark-oapi/longbridge) must not be installed in default uv install")
        if probe_data.get("lark_oapi_imported") or probe_data.get("longbridge_imported"):
            raise RuntimeError("optional SDKs (lark_oapi/longbridge) must not be imported on cold start")
        if probe_data.get("custom_meta_path_finders"):
            raise RuntimeError(f"unexpected custom sys.meta_path finders: {probe_data['custom_meta_path_finders']!r}")

        accepted_main_markers = {
            str(expected_main),
            str(expected_current / "src" / "interfaces" / "cli" / "main.py"),
            str(expected_current.resolve() / "src" / "interfaces" / "cli" / "main.py"),
        }
        if not any(marker in verbose_stderr for marker in accepted_main_markers):
            raise RuntimeError(f"PYTHONVERBOSE stderr did not trace new release CLI module: {expected_main}")
        for forbidden_old in {str(old_cwd), str(old_cwd.resolve())}:
            if forbidden_old in verbose_stderr:
                raise RuntimeError(f"PYTHONVERBOSE stderr leaked old cwd path: {forbidden_old}")

        # Verify pre-existing wrapper, runtime-root record, old config, and old symlink stayed untouched.
        if old_wrapper_hit.exists():
            raise RuntimeError(f"old wrapper was invoked: {old_wrapper_hit.read_text(encoding='utf-8')}")
        if _sha256_file(old_wrapper) != old["old_wrapper_sha256"]:
            raise RuntimeError("old wrapper bytes changed")
        if _sha256_file(rt_record) != old["rt_record_sha256"]:
            raise RuntimeError("user runtime-root record changed")
        if _sha256_file(old_config) != old["old_config_sha256"]:
            raise RuntimeError("old runtime config changed")
        if sorted(p.name for p in old_runtime.iterdir()) != ["config.yaml"]:
            raise RuntimeError(f"unexpected files created in old runtime: {list(old_runtime.iterdir())}")
        if not old_current.is_symlink() or old_current.resolve() != old_cwd.resolve():
            raise RuntimeError("old current symlink was mutated")

        return {
            "ok": True,
            "tag": tag,
            "version": version,
            "uv_bin": resolved_uv,
            "uv_version": uv_version,
            "python_bin": resolved_python,
            "install_mode": "offline_local_archive_and_wheelhouse",
            "wheelhouse_prepopulated": wheelhouse_prepopulated,
            "wheelhouse_source": wheelhouse_source,
            "archive_source": archive_source,
            "archive_sha256": archive_sha,
            "space_prefix_contains_spaces": " " in str(new_prefix),
            "printed_run_cmd": printed_run_cmd,
            "printed_help_cmds": printed_help_cmds,
            "verified_cli_main_origin": probe_data["cli_main_file"],
            "verified_plugin_runtime_origin": probe_data["plugin_runtime_file"],
            "verified_builtin_capabilities": sorted(builtin_map),
            "verified_zero_retired_distributions": True,
            "verified_zero_optional_sdk_install": True,
            "verified_venv_prefix": probe_data["sys_prefix"],
            "verified_runtime_root": probe_data["runtime_root"],
            "old_wrapper_untouched": True,
            "old_runtime_root_record_untouched": True,
            "old_config_untouched": True,
            "old_current_symlink_untouched": True,
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--uv", default=None)
    parser.add_argument("--python", default=None)
    parser.add_argument("--wheelhouse", type=Path, default=None)
    parser.add_argument("--pip-cache-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args(argv)

    summary = run_verification(
        repo_root=args.repo_root,
        archive=args.archive,
        uv_bin=args.uv,
        python_bin=args.python,
        wheelhouse=args.wheelhouse,
        pip_cache_dir=args.pip_cache_dir,
    )
    rendered = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
