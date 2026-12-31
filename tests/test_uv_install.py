"""Default uv + universal source archive installer regression tests."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = ROOT / "scripts" / "install.sh"
TAG = "v4.6.118"
VERSION = "4.6.118"


def _write_exec(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def _build_release_archive(
    dest: Path,
    *,
    version: str = VERSION,
    include_market_plugin: bool = False,
    include_dev_instructions: bool = False,
    include_v3_runtime: bool = True,
    extra_members: list[tuple[str, bytes, int]] | None = None,
) -> tuple[Path, str, int]:
    root = dest.parent / (dest.stem + "-tree")
    if root.exists():
        shutil.rmtree(root)
    (root / "src" / "application" / "bot").mkdir(parents=True)
    (root / "requirements").mkdir(parents=True)
    (root / "constraints").mkdir(parents=True)
    (root / "src" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "application" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "application" / "bot" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "application" / "bot" / "host_store.py").write_text("OK = True\n", encoding="utf-8")
    (root / "src" / "application" / "bot" / "runtime.py").write_text("OK = True\n", encoding="utf-8")
    (root / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    (root / "SKILL.md").write_text("# OM Skill\n", encoding="utf-8")
    (root / "requirements.txt").write_text("", encoding="utf-8")
    (root / "constraints.txt").write_text("", encoding="utf-8")
    (root / "requirements" / "server.txt").write_text("", encoding="utf-8")
    (root / "requirements" / "feishu.txt").write_text("lark-oapi\n", encoding="utf-8")
    (root / "requirements" / "longbridge.txt").write_text("longbridge==5.3.0\n", encoding="utf-8")
    (root / "constraints" / "server.txt").write_text("", encoding="utf-8")
    _write_exec(root / "om", "#!/usr/bin/env bash\nprintf 'om %s\\n' \"$*\"\n")

    if include_v3_runtime:
        (root / "src" / "application" / "plugin_runtime.py").write_text(
            'PLUGIN_CATALOG_SCHEMA_VERSION = 3\n'
            'PLUGIN_CATALOG = {"schema_version": 3, "plugins": {\n'
            '    "pm": {"delivery": "builtin", "distribution": "om-pm-plugin", "module": "src.application.plugins.pm"},\n'
            '    "position-advice": {"delivery": "builtin", "distribution": "om-position-advice-plugin", "module": "src.application.plugins.position_advice"},\n'
            '    "feishu": {"delivery": "builtin", "distribution": "om-feishu-plugin", "module": "src.application.plugins.feishu"},\n'
            '    "wechat": {"delivery": "builtin", "distribution": "om-wechat-plugin", "module": "src.application.plugins.wechat"},\n'
            '    "market-opend": {"delivery": "builtin", "distribution": "om-market-opend-plugin", "module": "src.application.plugins.market_opend"},\n'
            '    "broker-futu": {"delivery": "builtin", "distribution": "om-broker-futu-plugin", "module": "src.application.plugins.broker_futu"},\n'
            '    "broker-longbridge": {"delivery": "builtin", "distribution": "om-broker-longbridge-plugin", "module": "src.application.plugins.broker_longbridge"},\n'
            '}}\n'
            'PLUGINS = PLUGIN_CATALOG["plugins"]\n'
            'def builtin_plugin_available(plugin_id, *, repo_root=None): return True\n'
            'def detect_retired_plugin_distributions(): return []\n'
            'def validate_plugin_import(plugin_id, *, require_optional_sdk=True): return None\n'
            'def validate_feishu_sdk(): return None\n'
            'def validate_longbridge_sdk(*, repo_root=None): return None\n',
            encoding="utf-8",
        )
        (root / "src" / "application" / "optional_sdk_selection.py").write_text(
            'class OptionalSdkSelectionError(ValueError): pass\n'
            'def resolve_install_effective_sdk_selection(**kw): return {"include_feishu": False, "include_longbridge": False}\n',
            encoding="utf-8",
        )

    if include_dev_instructions:
        (root / "AGENTS.md").write_text("private\n", encoding="utf-8")
        (root / "CLAUDE.md").write_text("private\n", encoding="utf-8")
        (root / ".agents" / "skills").mkdir(parents=True)
        (root / ".agents" / "skills" / "private.md").write_text("private\n", encoding="utf-8")

    extra_names = {name for name, _, _ in (extra_members or ())}
    with tarfile.open(dest, "w:gz") as tar:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                arcname = path.relative_to(root).as_posix()
                if arcname in extra_names:
                    continue
                tar.add(path, arcname=arcname, recursive=False)
        for name, data, mode in extra_members or ():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
    raw = dest.read_bytes()
    return dest, hashlib.sha256(raw).hexdigest(), len(raw)


def _mock_uv_env(
    tmp_path: Path,
    archive: Path,
    *,
    tag: str = TAG,
    archive_sha: str | None = None,
    archive_size: int | None = None,
    release_override: dict | None = None,
    missing_metadata: bool = False,
    missing_archive: bool = False,
    include_uv: bool = True,
    fake_uname_s: str | None = None,
    fake_uname_m: str | None = None,
    uv_bootstrap_archive: Path | None = None,
    uv_bootstrap_fail: bool = False,
    py_version: str = "3.12.12",
) -> tuple[dict[str, str], Path, Path, Path]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    forbidden_log = tmp_path / "forbidden.log"
    request_log = tmp_path / "requests.log"
    uv_log = tmp_path / "uv.log"

    for tool_name in ("git", "python", "python3", "python3.12", "pip", "pip3", "brew"):
        _write_exec(
            tools / tool_name,
            f"#!/bin/sh\necho {tool_name} >> {shlex.quote(str(forbidden_log))}\nexit 98\n",
        )

    if fake_uname_s or fake_uname_m:
        real_uname = shutil.which("uname") or "/usr/bin/uname"
        _write_exec(
            tools / "uname",
            f"#!/bin/sh\n"
            f'if [ "${{1:-}}" = "-m" ]; then printf "%s\\n" {shlex.quote(fake_uname_m or "x86_64")}; '
            f'elif [ "${{1:-}}" = "-s" ] || [ "$#" -eq 0 ]; then printf "%s\\n" {shlex.quote(fake_uname_s or "Linux")}; '
            f'else exec {shlex.quote(real_uname)} "$@"; fi\n',
        )

    raw = archive.read_bytes()
    sha = archive_sha if archive_sha is not None else hashlib.sha256(raw).hexdigest()
    size = archive_size if archive_size is not None else len(raw)
    asset_name = f"options-monitor-{tag}.tar.gz"
    metadata = {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": asset_name,
                "state": "uploaded",
                "size": size,
                "digest": f"sha256:{sha}",
                "browser_download_url": f"https://github.com/liuxie066/options-monitor/releases/download/{tag}/{asset_name}",
            }
        ],
    }
    if release_override is not None:
        metadata.update(release_override)
    meta_file = tmp_path / "release-meta.json"
    meta_file.write_text(json.dumps(metadata), encoding="utf-8")

    _write_exec(
        tools / "curl",
        "#!/usr/bin/env bash\nset -euo pipefail\nurl=''\nout=''\n"
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    -o) out="$2"; shift 2 ;;\n'
        '    https://*) url="$1"; shift ;;\n'
        '    *) shift ;;\n'
        '  esac\n'
        'done\n'
        f'printf "%s\\n" "$url" >> {shlex.quote(str(request_log))}\n'
        'case "$url" in\n'
        f'  */releases/latest) printf \'{{"tag_name":"%s"}}\\n\' {shlex.quote(tag)} ;;\n'
        '  */releases/tags/*)\n'
        f'    [ {shlex.quote("1" if missing_metadata else "0")} = "0" ] || exit 22\n'
        f'    /bin/cp {shlex.quote(str(meta_file))} "$out" ;;\n'
        '  */astral-sh/uv/releases/download/*)\n'
        f'    [ {shlex.quote("1" if uv_bootstrap_fail else "0")} = "0" ] || exit 22\n'
        f'    /bin/cp {shlex.quote(str(uv_bootstrap_archive or archive))} "$out" ;;\n'
        '  */releases/download/*)\n'
        f'    [ {shlex.quote("1" if missing_archive else "0")} = "0" ] || exit 22\n'
        f'    /bin/cp {shlex.quote(str(archive))} "$out" ;;\n'
        '  *) exit 97 ;;\n'
        'esac\n',
    )

    if include_uv:
        py_shim = tmp_path / "mock-venv-python"
        _write_exec(
            py_shim,
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'if [ "${1:-}" = "-c" ] && [[ "${2:-}" == *"sys.version_info"* ]]; then\n'
            f'  printf "%s\\n" {shlex.quote(py_version)}\n'
            f'  case {shlex.quote(py_version)} in\n'
            '    3.12.*) exit 0 ;;\n'
            '    3.13.*|3.14.*)\n'
            '      if [[ "${2:-}" == *"sys.version_info[:2] == (3, 12)"* ]]; then exit 42; fi\n'
            '      exit 0 ;;\n'
            '    *) exit 42 ;;\n'
            '  esac\n'
            'fi\n'
            f'exec {shlex.quote(sys.executable)} "$@"\n',
        )
        _write_exec(
            tools / "uv",
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f'printf "%s\\n" "$*" >> {shlex.quote(str(uv_log))}\n'
            # Assert ambient hijacking variables were stripped by run_uv.
            'for var in VIRTUAL_ENV PYTHONPATH PYTHONHOME UV_PYTHON UV_SYSTEM_PYTHON UV_PROJECT_ENVIRONMENT UV_VENV_SEED UV_VENV_RELOCATABLE UV_OFFLINE UV_NO_INDEX; do\n'
            '  if [ -n "${!var:-}" ]; then\n'
            '    printf "leaked env var: %s=%s\\n" "$var" "${!var}" >&2\n'
            '    exit 91\n'
            '  fi\n'
            'done\n'
            'if [ "${1:-}" = "--no-config" ]; then shift; fi\n'
            'if [ "${1:-}" = "venv" ]; then\n'
            '  dest="${!#}"\n'
            '  mkdir -p "$dest/bin"\n'
            f'  /bin/cp {shlex.quote(str(py_shim))} "$dest/bin/python"\n'
            '  chmod +x "$dest/bin/python"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "${1:-}" = "pip" ] && [ "${2:-}" = "install" ]; then\n'
            '  exit 0\n'
            'fi\n'
            'exit 96\n',
        )

    env = {k: v for k, v in os.environ.items() if not k.startswith(("OM_", "PYTHON", "VIRTUAL_ENV", "UV_"))}
    env.update(HOME=str(home), PATH=f"{tools}:/usr/bin:/bin")
    return env, forbidden_log, request_log, uv_log


@pytest.mark.parametrize(
    "uname_s,uname_m",
    [("Darwin", "arm64"), ("Darwin", "x86_64"), ("Linux", "x86_64")],
    ids=["macos-arm64", "macos-x86_64", "linux-x86_64"],
)
def test_default_uv_install_succeeds_across_all_supported_platforms_without_git_or_system_python(
    tmp_path: Path, uname_s: str, uname_m: str,
) -> None:
    archive, sha, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz", include_dev_instructions=True)
    env, forbidden, requests, uv_log = _mock_uv_env(
        tmp_path, archive, fake_uname_s=uname_s, fake_uname_m=uname_m,
    )
    # Pollute ambient env to prove run_uv & default mode ignore them.
    env.update(
        PYTHON="/nonexistent/python3.11",
        VIRTUAL_ENV="/tmp/wrong-venv",
        UV_PYTHON="3.11",
        UV_SYSTEM_PYTHON="1",
        UV_OFFLINE="1",
    )
    prefix = tmp_path / "中文 安装 'quoted' $prefix"
    bin_dir = tmp_path / "中文 命令"

    result = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--prefix", str(prefix), "--bin-dir", str(bin_dir)],
        env=env, capture_output=True, text=True, timeout=60,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"[install] resolved latest release: {TAG}" in result.stdout
    target = prefix / "releases" / TAG
    assert (prefix / "current").resolve() == target.resolve()
    assert (target / ".venv" / "bin" / "python").is_file()
    assert not (target / "AGENTS.md").exists()
    assert not (target / "CLAUDE.md").exists()
    assert not (target / ".agents").exists()
    provenance = json.loads((target / "om.install.json").read_text(encoding="utf-8"))
    assert provenance == {
        "schema_version": 1,
        "installer": "uv-release",
        "repository": "liuxie066/options-monitor",
        "tag": TAG,
        "version": VERSION,
        "python_version": "3.12.12",
        "archive": f"options-monitor-{TAG}.tar.gz",
        "archive_sha256": sha,
    }
    assert (bin_dir / "om").is_file()
    assert not forbidden.exists()
    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert any("--no-config venv --no-project --relocatable --python 3.12 --seed" in line for line in uv_calls)
    assert any("--no-config pip install --python" in line and "-r requirements.txt -c constraints.txt" in line for line in uv_calls)
    req_lines = requests.read_text(encoding="utf-8").splitlines()
    assert any(line.endswith("/releases/latest") for line in req_lines)
    assert any(line.endswith(f"/releases/tags/{TAG}") for line in req_lines)
    assert any(line.endswith(f"/releases/download/{TAG}/options-monitor-{TAG}.tar.gz") for line in req_lines)

    # Idempotent reinstall & active --force refusal.
    repeat = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--bin-dir", str(bin_dir)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert repeat.returncode == 0 and "is already installed" in repeat.stdout
    forced = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--bin-dir", str(bin_dir), "--force"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert forced.returncode != 0 and "refusing --force for the active current release" in forced.stderr


def test_default_uv_rejects_unsupported_platform_and_custom_repo_before_network(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, forbidden, requests, _ = _mock_uv_env(tmp_path, archive, fake_uname_s="FreeBSD", fake_uname_m="amd64")
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--prefix", str(tmp_path / "p"), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode != 0 and "unsupported runtime platform" in res.stderr
    assert not requests.exists() and not forbidden.exists()

    env2, forbidden2, requests2, _ = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    res2 = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--repo-url", "https://github.com/other/repo.git",
         "--prefix", str(tmp_path / "p2"), "--no-install-cli"],
        env=env2, capture_output=True, text=True, timeout=30,
    )
    assert res2.returncode != 0 and "unsupported release repository" in res2.stderr
    assert not requests2.exists() and not forbidden2.exists()


@pytest.mark.parametrize("bad_args,expected", [
    (["--source", "--uv", "/bin/uv"], "--uv is not supported with --source"),
    (["--source", "--no-bootstrap-uv"], "--no-bootstrap-uv is not supported with --source"),
    (["--source", "--asset-dir", "/tmp"], "--asset-dir is not supported with --source"),
    (["--source", "--sha256", "a" * 64], "--sha256 is not supported with --source"),
    (["--source", "--offline"], "--offline is not supported with --source"),
    (["--sha256", "a" * 64], "--sha256 requires --asset-dir"),
    (["--asset-dir", "/tmp", "--sha256", "not-hex"], "invalid --sha256 SHA256 digest"),
    (["--offline"], "--offline requires --asset-dir"),
    (["--version", "v1.2.3-rc.1"], "requires a published stable version"),
    (["--with-dev"], "--with-dev requires explicit --source mode"),
    (["--with-broker-futu"], "--with-broker-futu"),
    (["--with-wechat"], "--with-wechat"),
    (["--with-position-advice"], "--with-position-advice"),
])
def test_flag_conflicts_and_invalid_inputs_fail_closed(tmp_path: Path, bad_args: list[str], expected: str) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, _, requests, _ = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    args = ["--prefix", str(tmp_path / "p"), "--no-install-cli", *bad_args]
    if "--version" not in bad_args and "--source" not in bad_args:
        args += ["--version", TAG]
    res = subprocess.run(["/bin/bash", str(INSTALL_SH), *args], env=env, capture_output=True, text=True, timeout=30)
    assert res.returncode != 0 and expected in res.stderr
    assert not requests.exists()


def test_missing_uv_no_bootstrap_and_explicit_missing_uv_fail_closed(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, _, _, _ = _mock_uv_env(tmp_path, archive, include_uv=False, fake_uname_s="Linux", fake_uname_m="x86_64")
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--no-bootstrap-uv",
         "--prefix", str(tmp_path / "p1"), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode != 0 and "uv is required" in res.stderr

    res2 = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--uv", str(tmp_path / "missing-uv"),
         "--prefix", str(tmp_path / "p2"), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res2.returncode != 0 and "explicit uv executable not found" in res2.stderr


def test_uv_bootstrap_verifies_pinned_sha256_and_fails_closed_on_tampering(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    bad_uv = tmp_path / "tampered-uv.tar.gz"
    bad_uv.write_bytes(b"tampered uv tarball")
    env, _, requests, _ = _mock_uv_env(
        tmp_path, archive, include_uv=False, uv_bootstrap_archive=bad_uv,
        fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "p"
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert res.returncode != 0 and "SHA256 mismatch" in res.stderr
    assert not (prefix / "tools" / "uv" / "uv").exists()
    assert not (prefix / "current").exists()
    assert any("astral-sh/uv/releases/download/0.14.0/uv-x86_64-unknown-linux-gnu.tar.gz" in line
               for line in requests.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("damage,expected", [
    ("missing_metadata", "published release metadata unavailable"),
    ("draft", "not a published stable release"),
    ("prerelease", "not a published stable release"),
    ("wrong_tag", "not a published stable release"),
    ("wrong_url", "identity or digest invalid"),
    ("missing_digest", "identity or digest invalid"),
    ("sha_mismatch", "SHA256 mismatch"),
    ("size_mismatch", "size mismatch"),
    ("missing_archive", "release archive download failed"),
    ("wrong_py_version", "requires Python 3.12"),
])
def test_release_verification_failures_preserve_existing_current_and_wrappers(
    tmp_path: Path, damage: str, expected: str,
) -> None:
    archive, sha, size = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    prefix = tmp_path / "install"
    old = prefix / "releases" / "v4.6.117"
    old.mkdir(parents=True)
    (prefix / "current").symlink_to(old)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "om").write_text("# options-monitor managed wrapper\nexisting\n", encoding="utf-8")

    kwargs: dict = dict(fake_uname_s="Linux", fake_uname_m="x86_64")
    if damage == "missing_metadata":
        kwargs["missing_metadata"] = True
    elif damage == "draft":
        kwargs["release_override"] = {"draft": True}
    elif damage == "prerelease":
        kwargs["release_override"] = {"prerelease": True}
    elif damage == "wrong_tag":
        kwargs["release_override"] = {"tag_name": "v9.9.9"}
    elif damage == "wrong_url":
        kwargs["release_override"] = {"assets": [{
            "name": f"options-monitor-{TAG}.tar.gz", "state": "uploaded", "size": size,
            "digest": f"sha256:{sha}", "browser_download_url": "https://evil.invalid/archive.tar.gz",
        }]}
    elif damage == "missing_digest":
        kwargs["release_override"] = {"assets": [{
            "name": f"options-monitor-{TAG}.tar.gz", "state": "uploaded", "size": size,
            "browser_download_url": f"https://github.com/liuxie066/options-monitor/releases/download/{TAG}/options-monitor-{TAG}.tar.gz",
        }]}
    elif damage == "sha_mismatch":
        kwargs["archive_sha"] = "0" * 64
    elif damage == "size_mismatch":
        kwargs["archive_size"] = size + 1
    elif damage == "missing_archive":
        kwargs["missing_archive"] = True
    elif damage == "wrong_py_version":
        kwargs["py_version"] = "3.13.1"

    env, forbidden, _, _ = _mock_uv_env(tmp_path, archive, **kwargs)
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--bin-dir", str(bin_dir)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0 and expected in res.stderr
    assert (prefix / "current").resolve() == old.resolve()
    assert not (prefix / "releases" / TAG).exists()
    assert (bin_dir / "om").read_text(encoding="utf-8") == "# options-monitor managed wrapper\nexisting\n"
    assert not forbidden.exists()


@pytest.mark.parametrize("bad_kind", [
    "traversal", "absolute", "symlink", "hardlink", "fifo", "duplicate",
    "reserved_venv", "reserved_dotfile", "reserved_install_json", "reserved_runtime_json",
])
def test_unsafe_or_reserved_archive_members_are_rejected(tmp_path: Path, bad_kind: str) -> None:
    archive = tmp_path / "unsafe.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        names = {
            "traversal": "../escaped",
            "absolute": "/escaped",
            "symlink": "link",
            "hardlink": "hard",
            "fifo": "pipe",
            "duplicate": "dup.txt",
            "reserved_venv": ".venv/bin/python",
            "reserved_dotfile": ".release.json",
            "reserved_install_json": "om.install.json",
            "reserved_runtime_json": "om.runtime.json",
        }
        item = tarfile.TarInfo(names[bad_kind])
        if bad_kind == "symlink":
            item.type, item.linkname = tarfile.SYMTYPE, "../escaped"
        elif bad_kind == "hardlink":
            item.type, item.linkname = tarfile.LNKTYPE, "../escaped"
        elif bad_kind == "fifo":
            item.type = tarfile.FIFOTYPE
        else:
            item.size = 1
        tar.addfile(item, io.BytesIO(b"x") if item.isfile() else None)
        if bad_kind == "duplicate":
            tar.addfile(item, io.BytesIO(b"x"))

    env, forbidden, _, _ = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    prefix = tmp_path / "p"
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0
    assert ("unsafe or duplicate release archive path" in res.stderr
            or "links/special files are forbidden" in res.stderr)
    assert not (tmp_path / "escaped").exists()
    assert not (prefix / "current").exists()
    assert not forbidden.exists()


def test_offline_asset_dir_with_real_uv_cold_cache_installs_market_without_network_or_setuptools(
    tmp_path: Path,
) -> None:
    real_uv = shutil.which("uv")
    if not real_uv:
        pytest.skip("local uv binary not available")

    asset_dir = tmp_path / "offline-assets"
    asset_dir.mkdir()
    (asset_dir / "wheels").mkdir()
    archive, sha, _ = _build_release_archive(
        asset_dir / f"options-monitor-{TAG}.tar.gz",
        include_market_plugin=True,
    )
    (asset_dir / f"options-monitor-{TAG}.tar.gz.sha256").write_text(
        f"{sha}  options-monitor-{TAG}.tar.gz\n", encoding="utf-8",
    )

    # Verify conflicting --sha256 vs sidecar fails closed before staging.
    tools = tmp_path / "offline-tools"
    tools.mkdir()
    _write_exec(tools / "curl", "#!/bin/sh\necho unexpected-network >&2\nexit 99\n")
    _write_exec(tools / "git", "#!/bin/sh\necho unexpected-git >&2\nexit 99\n")
    home = tmp_path / "home"
    home.mkdir()
    cold_cache = tmp_path / "cold-uv-cache"
    cold_cache.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OM_", "PYTHON", "VIRTUAL_ENV", "UV_"))}
    env.update(
        HOME=str(home),
        PATH=f"{tools}:{Path(sys.executable).parent}:/usr/bin:/bin",
        UV_CACHE_DIR=str(cold_cache),
    )

    prefix = tmp_path / "离线 安装 'quoted' $prefix"
    bad_conflict = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--asset-dir", str(asset_dir),
            "--sha256", "0" * 64,
            "--offline",
            "--uv", real_uv,
            "--prefix", str(prefix),
            "--no-install-cli",
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert bad_conflict.returncode != 0 and "disagrees with checksum sidecar" in bad_conflict.stderr
    assert not (prefix / "current").exists()

    # Full zero-network cold-cache offline install with real uv + real relocatable venv + PEP 427 market-opend!
    ok = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--asset-dir", str(asset_dir),
            "--offline",
            "--uv", real_uv,
            "--python", sys.executable,
            "--prefix", str(prefix),
            "--no-install-cli",
        ],
        env=env, capture_output=True, text=True, timeout=90,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    target = prefix / "releases" / TAG
    assert (prefix / "current").resolve() == target.resolve()
    assert not (target / ".offline-market-wheel").exists()
    # Verify relocated venv works after mv from staging dir into special-char target path!
    probe = subprocess.run(
        [
            str(target / ".venv" / "bin" / "python"),
            "-c",
            "import importlib.metadata as m, sys; "
            "from src.application.plugin_runtime import PLUGIN_CATALOG_SCHEMA_VERSION, builtin_plugin_available, detect_retired_plugin_distributions; "
            "assert PLUGIN_CATALOG_SCHEMA_VERSION == 3; "
            "assert builtin_plugin_available('market-opend'); "
            "assert detect_retired_plugin_distributions() == []; "
            "print('relocated-ok')",
        ],
        cwd=target, env=env, capture_output=True, text=True, timeout=30,
    )
    assert probe.returncode == 0 and probe.stdout.strip() == "relocated-ok", probe.stderr
    assert "unexpected-network" not in ok.stderr and "unexpected-git" not in ok.stderr


@pytest.mark.parametrize("target_kind,runtime_bytes", [
    ("pre-v3-v1", b"PLUGINS = {'market-opend': {'distribution': 'om-market-opend-plugin', 'module': 'om_market_opend'}}\n"),
    ("pre-v3-v2", b"PLUGIN_CATALOG = {'schema_version': 2, 'plugins': {'market-opend': {'delivery': 'external'}}}\nPLUGINS = PLUGIN_CATALOG['plugins']\n"),
    ("unknown-schema", b"PLUGIN_CATALOG = {'schema_version': 99, 'plugins': {}}\nPLUGINS = PLUGIN_CATALOG['plugins']\n"),
    ("corrupt-syntax", b"PLUGIN_CATALOG = {\n"),
])
def test_guard_supported_target_release_rejects_pre_v3_unknown_and_corrupt_before_publish(
    tmp_path: Path, target_kind: str, runtime_bytes: bytes,
) -> None:
    asset_dir = tmp_path / f"offline-{target_kind}"
    asset_dir.mkdir()
    (asset_dir / "wheels").mkdir()
    archive, sha, _ = _build_release_archive(
        asset_dir / f"options-monitor-{TAG}.tar.gz",
        extra_members=[("src/application/plugin_runtime.py", runtime_bytes, 0o644)],
    )
    (asset_dir / f"options-monitor-{TAG}.tar.gz.sha256").write_text(
        f"{sha}  options-monitor-{TAG}.tar.gz\n", encoding="utf-8",
    )
    env, _, _, _ = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    prefix = tmp_path / "orphan-check"
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--asset-dir", str(asset_dir),
            "--offline",
            "--prefix", str(prefix),
            "--no-install-cli",
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0, res.stdout + res.stderr
    assert not (prefix / "releases" / TAG).exists()
    assert not (prefix / "current").exists()


@pytest.mark.parametrize("mode", ["explicit_relative", "relative_path"])
def test_relative_uv_path_survives_cd_into_staging_dir(tmp_path: Path, monkeypatch, mode: str) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, forbidden, _, uv_log = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    rel_dir = tmp_path / "workdir" / "relbin"
    rel_dir.mkdir(parents=True)
    shutil.move(str(tmp_path / "tools" / "uv"), str(rel_dir / "uv"))
    monkeypatch.chdir(tmp_path / "workdir")

    prefix = tmp_path / "rel-uv-prefix"
    cmd = ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--no-install-cli"]
    if mode == "explicit_relative":
        cmd += ["--uv", "./relbin/uv"]
    else:
        env["PATH"] = f"./relbin:{env['PATH']}"

    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (prefix / "current").resolve() == (prefix / "releases" / TAG).resolve()
    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert any("pip install" in line for line in uv_calls)
    assert not forbidden.exists()


@pytest.mark.parametrize("sdk_ready", [True, False], ids=["sdk-ready", "missing-sdk-rejects-active-fast-path"])
def test_already_installed_fast_path_rejects_missing_sdk_from_repo_default_without_modifying_venv(
    tmp_path: Path, sdk_ready: bool,
) -> None:
    """ALREADY_INSTALLED=1 checks effective repo_default config and rejects missing SDK without touching active .venv."""
    asset_dir = tmp_path / "offline-assets"
    asset_dir.mkdir()
    archive, sha, _ = _build_release_archive(asset_dir / f"options-monitor-{TAG}.tar.gz")
    (asset_dir / f"options-monitor-{TAG}.tar.gz.sha256").write_text(
        f"{sha}  options-monitor-{TAG}.tar.gz\n", encoding="utf-8",
    )
    prefix = tmp_path / "managed-prefix"
    target = prefix / "releases" / TAG
    (target / "src" / "application" / "bot").mkdir(parents=True)
    (target / "src" / "__init__.py").write_text("", encoding="utf-8")
    (target / "src" / "application" / "__init__.py").write_text("", encoding="utf-8")
    (target / "src" / "application" / "bot" / "__init__.py").write_text("", encoding="utf-8")
    (target / "src" / "application" / "bot" / "host_store.py").write_text("OK = True\n", encoding="utf-8")
    (target / "src" / "application" / "bot" / "runtime.py").write_text("OK = True\n", encoding="utf-8")
    (target / "VERSION").write_text(f"{VERSION}\n", encoding="utf-8")
    # Active release root (repo_default) enables Longbridge!
    (target / "config.yaml").write_text(
        "accounts:\n  lb:\n    type: longbridge\nmarkets:\n  us:\n    accounts: [lb]\n",
        encoding="utf-8",
    )
    _write_exec(target / "om", "#!/usr/bin/env bash\nexit 0\n")
    (target / "src" / "application" / "plugin_runtime.py").write_text(
        'PLUGIN_CATALOG_SCHEMA_VERSION = 3\n'
        'PLUGIN_CATALOG = {"schema_version": 3, "plugins": {\n'
        '    "pm": {"delivery": "builtin", "distribution": "om-pm-plugin", "module": "src.application.plugins.pm"},\n'
        '    "position-advice": {"delivery": "builtin", "distribution": "om-position-advice-plugin", "module": "src.application.plugins.position_advice"},\n'
        '    "feishu": {"delivery": "builtin", "distribution": "om-feishu-plugin", "module": "src.application.plugins.feishu"},\n'
        '    "wechat": {"delivery": "builtin", "distribution": "om-wechat-plugin", "module": "src.application.plugins.wechat"},\n'
        '    "market-opend": {"delivery": "builtin", "distribution": "om-market-opend-plugin", "module": "src.application.plugins.market_opend"},\n'
        '    "broker-futu": {"delivery": "builtin", "distribution": "om-broker-futu-plugin", "module": "src.application.plugins.broker_futu"},\n'
        '    "broker-longbridge": {"delivery": "builtin", "distribution": "om-broker-longbridge-plugin", "module": "src.application.plugins.broker_longbridge"},\n'
        '}}\n'
        'PLUGINS = PLUGIN_CATALOG["plugins"]\n'
        'def builtin_plugin_available(plugin_id, *, repo_root=None): return True\n'
        'def detect_retired_plugin_distributions(): return []\n'
        'def validate_plugin_import(plugin_id, *, require_optional_sdk=True): return None\n'
        'def validate_feishu_sdk(): return None\n'
        + (
            'def validate_longbridge_sdk(*, repo_root=None): return None\n'
            if sdk_ready
            else 'def validate_longbridge_sdk(*, repo_root=None): raise ImportError("longbridge==5.3.0 missing")\n'
        ),
        encoding="utf-8",
    )
    (target / "src" / "application" / "optional_sdk_selection.py").write_text(
        'from pathlib import Path\n'
        'class OptionalSdkSelectionError(ValueError): pass\n'
        'def resolve_install_effective_sdk_selection(*, prefix, effective_release_root, install_cli, environ=None, user_home=None, previous_dir=None):\n'
        '    has_lb = (Path(effective_release_root) / "config.yaml").is_file()\n'
        '    return {"include_feishu": False, "include_longbridge": has_lb}\n',
        encoding="utf-8",
    )
    venv_marker = target / ".venv" / "marker.txt"
    venv_marker.parent.mkdir(parents=True, exist_ok=True)
    venv_marker.write_text("unchanged-active-venv\n", encoding="utf-8")
    _write_exec(
        target / ".venv" / "bin" / "python",
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} \"$@\"\n",
    )
    (prefix / "current").symlink_to(target)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    env, _, _, uv_log = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--asset-dir", str(asset_dir),
            "--offline",
            "--prefix", str(prefix),
            "--bin-dir", str(bin_dir),
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert venv_marker.read_text(encoding="utf-8") == "unchanged-active-venv\n"
    assert not uv_log.exists()
    if sdk_ready:
        assert res.returncode == 0, res.stdout + res.stderr
        assert "is already installed" in res.stdout
        assert (bin_dir / "om").is_file()
    else:
        assert res.returncode != 0
        assert "Active .venv was not modified" in res.stderr
        assert not (bin_dir / "om").exists()


def test_default_uv_with_server_and_glob_prefix_preserves_venv_files(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(
        tmp_path / f"options-monitor-{TAG}.tar.gz",
        include_dev_instructions=True,
    )
    env, forbidden, _, uv_log = _mock_uv_env(tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64")
    # Seed a sentinel AGENTS.md inside the mock .venv created by uv to prove find -prune works even with [1] in prefix.
    uv_path = tmp_path / "tools" / "uv"
    uv_path.write_text(
        uv_path.read_text(encoding="utf-8").replace(
            '  chmod +x "$dest/bin/python"\n',
            '  chmod +x "$dest/bin/python"\n  printf "venv-owned\\n" > "$dest/AGENTS.md"\n',
        ),
        encoding="utf-8",
    )
    prefix = tmp_path / "om[1]-glob-prefix"
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--with-server", "--prefix", str(prefix), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    target = prefix / "releases" / TAG
    assert not (target / "AGENTS.md").exists()
    assert (target / ".venv" / "AGENTS.md").read_text(encoding="utf-8") == "venv-owned\n"
    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert any("-r requirements/server.txt -c constraints/server.txt" in line for line in uv_calls)
    assert not forbidden.exists()


def test_uv_install_with_optional_sdks_and_side_runtime_root_isolation(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, forbidden, _, uv_log = _mock_uv_env(
        tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "opt-sdk-prefix"
    # Side-by-side <prefix>/runtime config with lark enabled must NOT force feishu install under explicit --no-with-feishu,
    # while explicit --with-feishu --with-broker-longbridge must install both optional SDK requirements files.
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--prefix", str(prefix),
            "--with-feishu",
            "--with-broker-longbridge",
            "--no-install-cli",
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    uv_calls = uv_log.read_text(encoding="utf-8").splitlines()
    assert any("requirements/feishu.txt" in line for line in uv_calls)
    assert any("requirements/longbridge.txt" in line for line in uv_calls)
    assert not forbidden.exists()


def test_uv_install_cross_prefix_managed_wrapper_refused_without_force(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, forbidden, _, _ = _mock_uv_env(
        tmp_path, archive, fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    old_prefix = tmp_path / "other-prefix"
    bin_dir = tmp_path / "shared-bin"
    bin_dir.mkdir(parents=True)
    wrapper = bin_dir / "om"
    wrapper_body = f"#!/usr/bin/env bash\n# options-monitor managed wrapper\n# target-prefix: {old_prefix}\nexec /bin/true\n"
    wrapper.write_text(wrapper_body, encoding="utf-8")
    wrapper.chmod(0o755)
    new_prefix = tmp_path / "new-prefix"
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--prefix", str(new_prefix),
            "--bin-dir", str(bin_dir),
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0
    assert "belongs to a different --prefix" in res.stderr
    assert wrapper.read_text(encoding="utf-8") == wrapper_body
    assert not forbidden.exists()


def test_already_installed_pre_v3_target_rejected_before_wrapper_rewrite(tmp_path: Path) -> None:
    archive, sha, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    env, forbidden, _, uv_log = _mock_uv_env(
        tmp_path, archive, archive_sha=sha, fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "pre-v3-already-prefix"
    target = prefix / "releases" / TAG
    (target / "src" / "application").mkdir(parents=True)
    (target / ".venv" / "bin").mkdir(parents=True)
    (target / "VERSION").write_text(f"{TAG.lstrip('v')}\n", encoding="utf-8")
    (target / "om").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (target / "om").chmod(0o755)
    (target / "src" / "application" / "plugin_runtime.py").write_text(
        "PLUGIN_CATALOG = {'schema_version': 2, 'plugins': {}}\n", encoding="utf-8"
    )
    _write_exec(target / ".venv" / "bin" / "python", f"#!/usr/bin/env bash\nexec {shlex.quote(sys.executable)} \"$@\"\n")
    (prefix / "current").symlink_to(target)
    bin_dir = tmp_path / "pre-v3-bin"
    bin_dir.mkdir()
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--prefix", str(prefix),
            "--bin-dir", str(bin_dir),
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0
    assert "schema-3" in res.stderr or "schema_version" in res.stderr
    assert not (bin_dir / "om").exists()
    assert not uv_log.exists()
    assert not forbidden.exists()


def test_existing_v3_current_rejects_pre_v3_downgrade_target_before_switching(tmp_path: Path) -> None:
    asset_dir = tmp_path / "pre-v3-assets"
    asset_dir.mkdir()
    archive, sha, _ = _build_release_archive(
        asset_dir / f"options-monitor-{TAG}.tar.gz",
        extra_members=[
            (
                "src/application/plugin_runtime.py",
                b"PLUGIN_CATALOG_SCHEMA_VERSION = 2\n",
                0o644,
            ),
        ],
    )
    (asset_dir / f"options-monitor-{TAG}.tar.gz.sha256").write_text(
        f"{sha}  options-monitor-{TAG}.tar.gz\n", encoding="utf-8"
    )
    env, forbidden, requests, _ = _mock_uv_env(
        tmp_path, archive, archive_sha=sha, missing_archive=True, fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "v3-current-prefix"
    previous = prefix / "releases" / "v4.6.125"
    (previous / "src" / "application").mkdir(parents=True)
    (previous / "src" / "application" / "plugin_runtime.py").write_text(
        "PLUGIN_CATALOG_SCHEMA_VERSION = 3\n", encoding="utf-8"
    )
    (prefix / "current").symlink_to(previous)
    bin_dir = tmp_path / "v3-bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "om"
    wrapper_body = f"# options-monitor managed wrapper\n# target-prefix: {prefix}\nold-wrapper\n"
    wrapper.write_text(wrapper_body, encoding="utf-8")
    wrapper.chmod(0o755)
    res = subprocess.run(
        [
            "/bin/bash", str(INSTALL_SH),
            "--version", TAG,
            "--asset-dir", str(asset_dir),
            "--offline",
            "--prefix", str(prefix),
            "--bin-dir", str(bin_dir),
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0
    assert "pre-consolidation" in res.stderr or "schema" in res.stderr
    assert not (prefix / "releases" / TAG).exists()
    assert (prefix / "current").resolve() == previous.resolve()
    assert wrapper.read_text(encoding="utf-8") == wrapper_body
    assert not requests.exists() or requests.read_text(encoding="utf-8").strip() == ""
    assert not forbidden.exists()


def test_uv_bootstrap_happy_path_verifies_sha256_and_installs_private_uv_binary(tmp_path: Path) -> None:
    archive, _, _ = _build_release_archive(tmp_path / f"options-monitor-{TAG}.tar.gz")
    uv_log = tmp_path / "bootstrapped-uv.log"
    py_shim = tmp_path / "bootstrapped-py-shim"
    _write_exec(
        py_shim,
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        'if [ "${1:-}" = "-c" ] && [[ "${2:-}" == *"sys.version_info"* ]]; then\n'
        '  printf "3.12.12\\n"\n  exit 0\nfi\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n',
    )
    fake_uv_body = (
        "#!/usr/bin/env bash\nset -euo pipefail\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(uv_log))}\n'
        'if [ "${1:-}" = "--no-config" ]; then shift; fi\n'
        'if [ "${1:-}" = "venv" ]; then\n'
        '  dest="${!#}"\n  mkdir -p "$dest/bin"\n'
        f'  /bin/cp {shlex.quote(str(py_shim))} "$dest/bin/python"\n'
        '  chmod +x "$dest/bin/python"\n  exit 0\nfi\n'
        'if [ "${1:-}" = "pip" ] && [ "${2:-}" = "install" ]; then exit 0; fi\n'
        'exit 96\n'
    ).encode("utf-8")
    uv_tarball = tmp_path / "uv-x86_64-unknown-linux-gnu.tar.gz"
    with tarfile.open(uv_tarball, "w:gz") as tar:
        info = tarfile.TarInfo("uv-x86_64-unknown-linux-gnu/uv")
        info.size = len(fake_uv_body)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(fake_uv_body))
    uv_sha = hashlib.sha256(uv_tarball.read_bytes()).hexdigest()

    # Create a test-local copy of install.sh with the fixture tarball's pinned SHA-256 (no backdoor in production script).
    installer_copy = tmp_path / "install-bootstrap-test.sh"
    installer_copy.write_text(
        INSTALL_SH.read_text(encoding="utf-8").replace(
            'UV_SHA256_LINUX_X86_64="5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9"',
            f'UV_SHA256_LINUX_X86_64="{uv_sha}"',
        ),
        encoding="utf-8",
    )
    installer_copy.chmod(0o755)

    env, forbidden, requests, _ = _mock_uv_env(
        tmp_path, archive, include_uv=False, uv_bootstrap_archive=uv_tarball,
        fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "bootstrap-prefix"
    res = subprocess.run(
        ["/bin/bash", str(installer_copy), "--version", TAG, "--prefix", str(prefix), "--no-install-cli"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert (prefix / "tools" / "uv" / "uv").is_file()
    assert (prefix / "current").resolve() == (prefix / "releases" / TAG).resolve()
    assert not (Path(env["HOME"]) / ".bashrc").exists()
    assert not (Path(env["HOME"]) / ".zshrc").exists()
    assert any("astral-sh/uv/releases/download/0.14.0/uv-x86_64-unknown-linux-gnu.tar.gz" in line
               for line in requests.read_text(encoding="utf-8").splitlines())
    assert any("venv" in line for line in uv_log.read_text(encoding="utf-8").splitlines())
    assert not forbidden.exists()


@pytest.mark.parametrize(
    ("case_args", "expected_msg"),
    [
        (["--asset-dir", ""], "--asset-dir requires a non-empty value"),
        (["--asset-dir", "{asset_dir}", "--sha256", ""], "--sha256 requires a non-empty value"),
        (["--source", "--asset-dir", ""], "--asset-dir requires a non-empty value"),
        (["--source", "--sha256", ""], "--sha256 requires a non-empty value"),
        (["--asset-dir", "{asset_dir}", "--asset-dir", ""], "--asset-dir requires a non-empty value"),
        (["--uv", ""], "--uv requires a non-empty value"),
    ],
)
def test_explicit_empty_local_asset_and_uv_values_fail_closed_before_network_or_staging(
    tmp_path: Path, case_args: list[str], expected_msg: str
) -> None:
    asset_dir = tmp_path / "valid-assets"
    asset_dir.mkdir()
    archive, sha, _ = _build_release_archive(asset_dir / f"options-monitor-{TAG}.tar.gz")
    (asset_dir / f"options-monitor-{TAG}.tar.gz.sha256").write_text(
        f"{sha}  options-monitor-{TAG}.tar.gz\n", encoding="utf-8"
    )
    env, forbidden, requests, uv_log = _mock_uv_env(
        tmp_path, archive, archive_sha=sha, fake_uname_s="Linux", fake_uname_m="x86_64",
    )
    prefix = tmp_path / "empty-opt-prefix"
    resolved_args = [arg.format(asset_dir=str(asset_dir)) for arg in case_args]
    res = subprocess.run(
        ["/bin/bash", str(INSTALL_SH), "--version", TAG, "--prefix", str(prefix), "--no-install-cli", *resolved_args],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode != 0
    assert expected_msg in res.stderr
    assert not prefix.exists()
    assert not requests.exists() or requests.read_text(encoding="utf-8").strip() == ""
    assert not uv_log.exists() or uv_log.read_text(encoding="utf-8").strip() == ""
    assert not forbidden.exists()
