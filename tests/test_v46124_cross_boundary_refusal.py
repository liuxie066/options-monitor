"""Offline cross-boundary refusal evidence for unmodified v4.6.124 controllers.

Materializes unmodified v4.6.124 (9b18e9737ffe2a2d8722ee3d7a09fe8f457305b7) via
`git archive` and exercises all four real upgrade/rollback/install entrypoints
against the WU-1 schema-3 built-in release tree without modifying old source
code, fabricating unreachable branches, or relying on network/missing-package
failures.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from src.application import plugin_runtime

pytestmark = pytest.mark.historical_upgrade

V46124_COMMIT = "9b18e9737ffe2a2d8722ee3d7a09fe8f457305b7"
REPO_ROOT = Path(__file__).resolve().parent.parent
WU1_TAG = "v4.6.999"
WU1_VERSION = "4.6.999"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _extract_v46124_tree(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "archive", V46124_COMMIT],
    )
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tf:
        tf.extractall(dest, filter="data")
    return dest


def _materialize_wu1_tree(dest: Path, *, version: str = WU1_VERSION) -> Path:
    """Copy the current WU-1 working tree (code + requirements + assets) offline."""
    dest.mkdir(parents=True, exist_ok=True)
    keep_dirs = ("src", "domain", "requirements", "constraints", "scripts")
    keep_files = ("VERSION", "pyproject.toml", "om", "SKILL.md", "requirements.txt", "constraints.txt")
    for rel in keep_dirs:
        src_dir = REPO_ROOT / rel
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                dest / rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
            )
    for rel in keep_files:
        src_file = REPO_ROOT / rel
        if src_file.is_file():
            shutil.copy2(src_file, dest / rel)
    (dest / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    return dest


def _build_wu1_source_tarball(wu1_tree: Path, archive_path: Path, *, tag: str = WU1_TAG) -> tuple[str, int]:
    # git archive exports files directly at tarball root (VERSION, src/..., etc.)
    with tarfile.open(archive_path, "w:gz") as tf:
        for path in sorted(wu1_tree.rglob("*")):
            if path.name == "__pycache__" or path.suffix == ".pyc":
                continue
            arcname = path.relative_to(wu1_tree).as_posix()
            tf.add(path, arcname=arcname, recursive=False)
    data = archive_path.read_bytes()
    return _sha256_bytes(data), len(data)


def _create_local_bare_remote(tmp_path: Path, wu1_tree: Path, *, tag: str = WU1_TAG) -> Path:
    """Create a local bare git remote containing the WU-1 working tree tagged as `tag`."""
    work = tmp_path / "git-work"
    bare = tmp_path / "remote.git"
    shutil.copytree(wu1_tree, work)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "WU1 Test",
        "GIT_AUTHOR_EMAIL": "wu1@example.invalid",
        "GIT_COMMITTER_NAME": "WU1 Test",
        "GIT_COMMITTER_EMAIL": "wu1@example.invalid",
    }
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", f"Release {tag}"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(work), "tag", tag], check=True, capture_output=True, env=env)
    subprocess.run(["git", "clone", "--bare", "--no-hardlinks", "-q", str(work), str(bare)], check=True, capture_output=True, env=env)
    shutil.rmtree(work, ignore_errors=True)
    return bare


def _make_shared_site_venv(venv_dir: Path, *, extra_dists: dict[str, str] | None = None) -> Path:
    """Create a lightweight real Python venv linked to the current worktree's site-packages."""
    venv_dir.mkdir(parents=True, exist_ok=True)
    bin_dir = venv_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir = venv_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    lib_dir.mkdir(parents=True, exist_ok=True)
    base_python = Path(sys.executable)
    # Build pyvenv.cfg so Python recognizes this directory as a real venv while
    # keeping its own isolated site-packages for importlib.metadata checks.
    base_prefix = Path(sys.base_prefix)
    (venv_dir / "pyvenv.cfg").write_text(
        f"home = {base_prefix / 'bin'}\n"
        f"include-system-site-packages = false\n"
        f"version = {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}\n",
        encoding="utf-8",
    )
    py_link = bin_dir / "python"
    if not py_link.exists():
        py_link.symlink_to(base_prefix / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}")
    py3_link = bin_dir / "python3"
    if not py3_link.exists():
        py3_link.symlink_to(py_link.name)
    # Point to the worktree's existing offline runtime site-packages via .pth
    worktree_site = next(
        p for p in sys.path if Path(p).is_dir() and Path(p).name == "site-packages"
    )
    (lib_dir / "_worktree_deps.pth").write_text(f"{worktree_site}\n", encoding="utf-8")
    for dist_name, dist_ver in (extra_dists or {}).items():
        norm = dist_name.replace("-", "_")
        dist_info = lib_dir / f"{norm}-{dist_ver}.dist-info"
        dist_info.mkdir(parents=True, exist_ok=True)
        (dist_info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {dist_ver}\n",
            encoding="utf-8",
        )
        (dist_info / "RECORD").write_text("", encoding="utf-8")
    return py_link


def _build_synthetic_market_opend_wheel(
    out_dir: Path, *, target_version: str = WU1_VERSION
) -> tuple[Path, dict]:
    """Build a valid signed synthetic market-opend wheel + full 6-plugin om-plugins.json for v4.6.124."""
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_name = f"om_market_opend_plugin-{target_version}-py3-none-any.whl"
    wheel_path = out_dir / wheel_name
    dist_info = f"om_market_opend_plugin-{target_version}.dist-info"
    records: list[str] = []

    def _add(zf: ZipFile, arcname: str, data: bytes) -> None:
        zf.writestr(arcname, data)
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        records.append(f"{arcname},sha256={digest},{len(data)}")

    with ZipFile(wheel_path, "w", compression=ZIP_DEFLATED) as zf:
        _add(
            zf,
            "om_market_opend/__init__.py",
            b"class OpenDMarketDataProvider:\n    pass\n",
        )
        _add(
            zf,
            f"{dist_info}/METADATA",
            (
                "Metadata-Version: 2.1\n"
                "Name: om-market-opend-plugin\n"
                f"Version: {target_version}\n"
                "Requires-Python: >=3.12\n"
            ).encode("utf-8"),
        )
        _add(
            zf,
            f"{dist_info}/WHEEL",
            (
                "Wheel-Version: 1.0\n"
                "Generator: wu1-synthetic-test\n"
                "Root-Is-Purelib: true\n"
                "Tag: py3-none-any\n"
            ).encode("utf-8"),
        )
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))

    wheel_bytes = wheel_path.read_bytes()
    wheel_sha = _sha256_bytes(wheel_bytes)
    official_specs = (
        ("pm", "om-pm-plugin", "om_pm_plugin"),
        ("feishu", "om-feishu-channel-plugin", "om_feishu_channel"),
        ("wechat", "om-wechat-channel-plugin", "om_wechat_channel"),
        ("market-opend", "om-market-opend-plugin", "om_market_opend"),
        ("broker-futu", "om-broker-futu-plugin", "om_broker_futu"),
        ("broker-longbridge", "om-broker-longbridge-plugin", "om_broker_longbridge"),
    )
    entries = []
    for pid, dist, mod in official_specs:
        asset = f"{dist.replace('-', '_')}-{target_version}-py3-none-any.whl"
        entries.append(
            {
                "id": pid,
                "distribution": dist,
                "module": mod,
                "version": target_version,
                "requires_python": ">=3.12",
                "asset": asset,
                "sha256": wheel_sha if pid == "market-opend" else "b" * 64,
                "size": len(wheel_bytes) if pid == "market-opend" else 512,
            }
        )
    catalog = {
        "schema_version": 1,
        "repository": "liuxie066/options-monitor",
        "om_version": target_version,
        "tag": f"v{target_version}",
        "commit": V46124_COMMIT,
        "plugins": entries,
    }
    (out_dir / "om-plugins.json").write_text(
        json.dumps(catalog, indent=2) + "\n", encoding="utf-8"
    )
    return wheel_path, catalog


def _seed_v46124_managed_plugin(
    release_dir: Path,
    *,
    v46124_tree: Path,
    plugin_id: str = "market-opend",
    om_version: str = "4.6.124",
) -> Path:
    """Create a valid v4.6.124 managed plugin store receipt for `release_dir`."""
    owner_hash = hashlib.sha256(str(release_dir.resolve()).encode("utf-8")).hexdigest()[:24]
    plugin_dir = release_dir.parent / ".om-plugins" / owner_hash / plugin_id
    site_dir = plugin_dir / "site"
    pkg_src = v46124_tree / "plugins" / "market-opend" / "src" / "om_market_opend"
    shutil.copytree(pkg_src, site_dir / "om_market_opend", dirs_exist_ok=True)
    files: dict[str, str] = {}
    for path in sorted(site_dir.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            files[path.relative_to(site_dir).as_posix()] = _sha256_file(path)
    receipt = {
        "schema_version": 1,
        "plugin_id": plugin_id,
        "distribution": "om-market-opend-plugin",
        "module": "om_market_opend",
        "version": om_version,
        "om_version": om_version,
        "repo_root": str(release_dir.resolve()),
        "wheel": f"om_market_opend_plugin-{om_version}-py3-none-any.whl",
        "wheel_sha256": "0" * 64,
        "dependencies": [],
        "files": files,
    }
    (plugin_dir / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return plugin_dir


def _host_bundle_platform(
    system: str | None = None, machine: str | None = None
) -> tuple[str, str]:
    """Return (platform_id, minimum_system) matching v4.6.124 runtime_bundle."""
    sys_name = system if system is not None else platform.system()
    arch = (machine if machine is not None else platform.machine()).lower()
    if sys_name == "Darwin" and arch in {"arm64", "aarch64"}:
        return "macos-arm64", "macOS 14.0"
    if sys_name == "Darwin" and arch == "x86_64":
        return "macos-x86_64", "macOS 14.0"
    if sys_name == "Linux" and arch in {"x86_64", "amd64"}:
        return "linux-x86_64", "glibc 2.28; optional services require systemd and systemd-creds"
    raise RuntimeError(f"unsupported runtime bundle platform: {sys_name}-{arch}")


def _snapshot_tree_digests(root: Path) -> dict[str, str]:
    """Capture recursive file-by-file SHA-256 digests under `root` (empty dict if absent)."""
    if not root.exists():
        return {}
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[rel] = f"symlink:{os.readlink(p)}"
        elif p.is_file():
            out[rel] = _sha256_file(p)
    return out


def _write_valid_bundle_manifest(
    release_dir: Path,
    *,
    tag: str,
    version: str,
    commit: str,
    system: str | None = None,
    machine: str | None = None,
) -> str:
    """Create a schema-valid platform-adaptive v4.6.124 om.runtime.json that passes real validate_runtime."""
    platform_id, minimum_system = _host_bundle_platform(system=system, machine=machine)
    py_dir = release_dir / "runtime" / "python"
    bin_dir = py_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    # Regular executable file (NOT a symlink) delegating to the isolated test venv interpreter so
    # unmodified v4.6.124 runtime_bundle.load_manifest(verify_files=True) AND validate_runtime() pass offline.
    venv_py = Path(sys.executable)
    py3 = bin_dir / "python3"
    py3.write_text(
        f'#!/bin/sh\nexec "{venv_py}" "$@"\n',
        encoding="utf-8",
    )
    py3.chmod(0o755)
    skill = release_dir / "SKILL.md"
    if not skill.exists():
        skill.write_text("# skill\n", encoding="utf-8")
    om_bin = release_dir / "om"
    if not om_bin.exists():
        om_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        om_bin.chmod(0o755)
    py_sha = _sha256_file(py3)
    futu_version = importlib.metadata.version("futu-api")
    files: dict[str, str] = {}
    for p in sorted(release_dir.rglob("*")):
        if p.is_symlink():
            p.unlink()
            continue
        if p.is_file() and p.name != "om.runtime.json" and "__pycache__" not in p.parts:
            files[p.relative_to(release_dir).as_posix()] = _sha256_file(p)
    manifest = {
        "schema_version": 1,
        "kind": "options-monitor-runtime",
        "tag": tag,
        "version": version,
        "repository": "liuxie066/options-monitor",
        "commit": commit,
        "platform": platform_id,
        "minimum_system": minimum_system,
        "python": {
            "executable": "runtime/python/bin/python3",
            "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "sha256": py_sha,
            "source_url": "https://github.com/astral-sh/python-build-standalone/releases/download/20250101/cpython.tar.gz",
        },
        "dependencies": {"futu-api": futu_version},
        "files": files,
    }
    (release_dir / "om.runtime.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return platform_id


def _setup_deployment(tmp_path: Path, *, mode: str = "source") -> dict[str, Path]:
    """Create a realistic v4.6.124 prefix layout with current symlink, runtime config, and CLI wrapper."""
    prefix = tmp_path / "prefix"
    releases = prefix / "releases"
    cache = prefix / "cache"
    runtime = tmp_path / "runtime"
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    for d in (releases, cache, runtime, bin_dir):
        d.mkdir(parents=True, exist_ok=True)

    current_release = releases / "4.6.124"
    _extract_v46124_tree(current_release)

    if mode == "bundle":
        _write_valid_bundle_manifest(
            current_release,
            tag="v4.6.124",
            version="4.6.124",
            commit=V46124_COMMIT,
        )
    else:
        extra = {"om-market-opend-plugin": "0.1.0"} if mode == "pip" else None
        _make_shared_site_venv(current_release / ".venv", extra_dists=extra)

    current_link = prefix / "current"
    current_link.symlink_to(current_release)

    config_path = runtime / "config.yaml"
    config_path.write_text(
        "accounts:\n  lx:\n    type: futu\nmarkets:\n  US:\n    accounts: [lx]\n",
        encoding="utf-8",
    )
    profile_path = runtime / "service.profile.json"
    profile_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "runtime_root": str(runtime),
                "repo_root": str(current_link),
                "releases_root": str(releases),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    wrapper_path = bin_dir / "om"
    wrapper_path.write_text(
        f'#!/usr/bin/env bash\n'
        f'# options-monitor managed wrapper\n'
        f'# target-prefix: {prefix}\n'
        f'exec "{current_link}/om" "$@"\n',
        encoding="utf-8",
    )
    wrapper_path.chmod(0o755)
    return {
        "prefix": prefix,
        "releases": releases,
        "cache": cache,
        "runtime": runtime,
        "home": home,
        "current_link": current_link,
        "current_release": current_release,
        "config_path": config_path,
        "profile_path": profile_path,
        "wrapper_path": wrapper_path,
    }


def _snapshot_invariants(dep: dict[str, Path]) -> dict[str, str]:
    snap = {
        "current_target": str(dep["current_link"].resolve()),
        "config_sha": _sha256_file(dep["config_path"]),
        "wrapper_sha": _sha256_file(dep["wrapper_path"]),
    }
    if dep["profile_path"].exists():
        snap["profile_sha"] = _sha256_file(dep["profile_path"])
    return snap


def _run_v46124_python(current_release: Path, script: str, *, extra_env: dict[str, str] | None = None) -> dict:
    """Execute unmodified v4.6.124 Python code in an isolated offline subprocess."""
    offline_guard = (
        "import socket as _s\n"
        "def _deny_net(*a, **kw):\n"
        "    raise AssertionError('v4.6.124 refusal test attempted network I/O')\n"
        "_s.socket.connect = _deny_net\n"
        "_s.create_connection = _deny_net\n"
    )
    py = (
        current_release / "runtime" / "python" / "bin" / "python3"
        if (current_release / "om.runtime.json").is_file()
        else current_release / ".venv" / "bin" / "python"
    )
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(current_release),
        **(extra_env or {}),
    }
    proc = subprocess.run(
        [str(py), "-B", "-c", offline_guard + script],
        cwd=str(current_release),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert proc.returncode == 0, f"driver script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Entry 1: v4.6.124 service_upgrade (auto=False & auto=True) on pip/source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("auto_mode", [False, True])
def test_entry1_v46124_pip_source_upgrade_refuses_on_retired_pyproject(tmp_path: Path, auto_mode: bool) -> None:
    dep = _setup_deployment(tmp_path, mode="pip")
    wu1_tree = _materialize_wu1_tree(tmp_path / "wu1-src")
    bare_remote = _create_local_bare_remote(tmp_path, wu1_tree, tag=WU1_TAG)
    before = _snapshot_invariants(dep)

    driver = f"""
import json, subprocess, sys
from pathlib import Path
from src.application import release_target as rt
from src.application import service_upgrade as su

real_run = subprocess.run
bare_remote = {str(bare_remote)!r}
gh_url = "https://github.com/liuxie066/options-monitor.git"

def fake_gh_json(url, timeout=10):
    if "/releases/tags/" in url:
        return {{"id": 46125, "tag_name": {WU1_TAG!r}, "draft": False, "published_at": "2026-12-31T00:00:00Z"}}
    if "/releases/46125/assets" in url:
        if "page=1" in url:
            return [
                {{"name": "VERSION", "state": "uploaded", "size": 8}},
                {{"name": "options-monitor-{WU1_TAG}.tar.gz", "state": "uploaded", "size": 4096}},
                {{"name": "om-schema.json", "state": "uploaded", "size": 1024}},
            ]
        return []
    raise ValueError(f"unexpected url: {{url}}")
rt._github_get_json = fake_gh_json

def run_cmd(cmd, **kwargs):
    if cmd[:3] == ["git", "config", "--get"] and "remote.origin.url" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout=gh_url + "\\n", stderr="")
    rewritten = [bare_remote if str(c) == gh_url else c for c in cmd]
    return real_run(rewritten, **kwargs)

result = su.service_upgrade(
    repo_root={str(dep["current_link"])!r},
    runtime_root={str(dep["runtime"])!r},
    releases_root={str(dep["releases"])!r},
    cache_root={str(dep["cache"])!r},
    target_version={WU1_VERSION!r},
    confirm=True,
    auto={auto_mode!r},
    restart_services=False,
    run_cmd=run_cmd,
)
print(json.dumps(result, default=str))
"""
    result = _run_v46124_python(dep["current_release"], driver, extra_env={"HOME": str(dep["home"])})

    assert result["ok"] is False
    assert result.get("symlink_switched") is not True
    error_text = json.dumps(result, ensure_ascii=False)
    assert "plugins/market-opend/pyproject.toml" in error_text
    assert _snapshot_invariants(dep) == before


@pytest.mark.parametrize(
    ("sys_name", "arch", "expected_platform"),
    [
        ("Linux", "x86_64", "linux-x86_64"),
        ("Darwin", "arm64", "macos-arm64"),
        ("Darwin", "x86_64", "macos-x86_64"),
    ],
)
def test_host_bundle_platform_matches_v46124_runtime_bundle_for_linux_and_macos(
    tmp_path: Path, sys_name: str, arch: str, expected_platform: str
) -> None:
    """Ensure synthetic bundle platform generation agrees with unmodified v4.6.124 on Linux and macOS."""
    v46124 = _extract_v46124_tree(tmp_path / "v46124")
    _make_shared_site_venv(v46124 / ".venv")
    helper_platform, helper_min_sys = _host_bundle_platform(system=sys_name, machine=arch)
    assert helper_platform == expected_platform
    observed = _run_v46124_python(
        v46124,
        f"""
import json, platform
from src.application import runtime_bundle as rb
platform.system = lambda: {sys_name!r}
platform.machine = lambda: {arch!r}
current = rb.current_platform()
print(json.dumps({{
    "platform": current,
    "asset": rb.asset_name({WU1_TAG!r}, current),
    "minimum_system": rb.MINIMUM_SYSTEMS[current],
    "minimum_systems": rb.MINIMUM_SYSTEMS,
}}))
""",
    )
    assert observed["platform"] == helper_platform
    assert observed["asset"] == f"options-monitor-{WU1_TAG}-{helper_platform}.tar.gz"
    assert set(observed["minimum_systems"]) == {"macos-arm64", "macos-x86_64", "linux-x86_64"}
    assert helper_min_sys == observed["minimum_system"]


def test_linux_bundle_manifest_passes_unmodified_v46124_load_manifest(tmp_path: Path) -> None:
    """Validate offline that a generated Linux bundle manifest passes unmodified v4.6.124 load_manifest."""
    v46124 = _extract_v46124_tree(tmp_path / "v46124")
    _make_shared_site_venv(v46124 / ".venv")
    linux_bundle = _materialize_wu1_tree(tmp_path / "linux-bundle")
    platform_id = _write_valid_bundle_manifest(
        linux_bundle,
        tag=WU1_TAG,
        version=WU1_VERSION,
        commit=V46124_COMMIT,
        system="Linux",
        machine="x86_64",
    )
    assert platform_id == "linux-x86_64"

    loaded = _run_v46124_python(
        v46124,
        f"""
import json
from pathlib import Path
from src.application import runtime_bundle as rb
manifest = rb.load_manifest(
    Path({str(linux_bundle)!r}),
    expected_tag={WU1_TAG!r},
    expected_platform="linux-x86_64",
    verify_files=True,
)
print(json.dumps({{
    "platform": manifest["platform"],
    "minimum_system": manifest["minimum_system"],
    "expected_minimum_system": rb.MINIMUM_SYSTEMS["linux-x86_64"],
    "tag": manifest["tag"],
    "version": manifest["version"],
}}))
""",
    )
    assert loaded["platform"] == "linux-x86_64"
    assert loaded["minimum_system"] == loaded["expected_minimum_system"]
    assert loaded["minimum_system"] == "glibc 2.28; optional services require systemd and systemd-creds"
    assert loaded["tag"] == WU1_TAG
    assert loaded["version"] == WU1_VERSION


# ---------------------------------------------------------------------------
# Entry 2a: v4.6.124 service_upgrade managed (source & bundle) with 3-asset WU-1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deploy_mode", ["source", "bundle"])
def test_entry2a_v46124_managed_upgrade_refuses_missing_om_plugins_json(
    tmp_path: Path, deploy_mode: str
) -> None:
    dep = _setup_deployment(tmp_path, mode=deploy_mode)
    _seed_v46124_managed_plugin(dep["current_release"], v46124_tree=dep["current_release"])
    wu1_tree = _materialize_wu1_tree(tmp_path / "wu1-src")
    bare_remote = _create_local_bare_remote(tmp_path, wu1_tree, tag=WU1_TAG)

    # Real WU-1 3-core-asset directory (no om-plugins.json)
    asset_dir = tmp_path / "wu1-3-assets"
    asset_dir.mkdir()
    _build_wu1_source_tarball(wu1_tree, asset_dir / f"options-monitor-{WU1_TAG}.tar.gz")
    (asset_dir / "om-schema.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    (asset_dir / "VERSION").write_text(f"{WU1_VERSION}\n", encoding="utf-8")

    target_release = dep["releases"] / WU1_VERSION
    _materialize_wu1_tree(target_release)
    platform_id, _ = _host_bundle_platform()
    if deploy_mode == "bundle":
        platform_id = _write_valid_bundle_manifest(
            target_release,
            tag=WU1_TAG,
            version=WU1_VERSION,
            commit=V46124_COMMIT,
        )

    before = _snapshot_invariants(dep)
    before_stores = _snapshot_tree_digests(dep["releases"] / ".om-plugins")
    host_site = next(p for p in sys.path if Path(p).is_dir() and Path(p).name == "site-packages")

    driver = f"""
import json, os, subprocess, sys
from pathlib import Path
from src.application import release_target as rt
from src.application import runtime_bundle as rb
from src.application import service_upgrade as su

real_run = subprocess.run
bare_remote = {str(bare_remote)!r}
gh_url = "https://github.com/liuxie066/options-monitor.git"
target_dir = Path({str(target_release)!r})
cache_root = Path({str(dep["cache"])!r})
deploy_mode = {deploy_mode!r}
platform_id = {platform_id!r}
worktree_site = {str(host_site)!r}

def fake_gh_json(url, timeout=10):
    if "/releases/tags/" in url:
        return {{
            "id": 46125,
            "tag_name": {WU1_TAG!r},
            "draft": False,
            "prerelease": False,
            "published_at": "2026-12-31T00:00:00Z",
            "assets": [
                {{"name": "VERSION", "state": "uploaded", "size": 8}},
                {{"name": "options-monitor-{WU1_TAG}.tar.gz", "state": "uploaded", "size": 4096}},
                {{"name": "om-schema.json", "state": "uploaded", "size": 1024}},
                {{
                    "name": f"options-monitor-{WU1_TAG}-{{platform_id}}.tar.gz",
                    "state": "uploaded",
                    "size": 8192,
                    "digest": "sha256:" + ("a" * 64),
                    "browser_download_url": f"https://github.com/liuxie066/options-monitor/releases/download/{WU1_TAG}/options-monitor-{WU1_TAG}-{{platform_id}}.tar.gz",
                }},
            ],
        }}
    if "/releases/46125/assets" in url:
        if "page=1" in url:
            return [
                {{"name": "VERSION", "state": "uploaded", "size": 8}},
                {{"name": "options-monitor-{WU1_TAG}.tar.gz", "state": "uploaded", "size": 4096}},
                {{"name": "om-schema.json", "state": "uploaded", "size": 1024}},
            ]
        return []
    raise ValueError(f"unexpected url: {{url}}")
# Isolate ONLY external GitHub HTTP I/O; do NOT bypass resolve_release, validate_runtime, or _ensure_release_runtime.
rt._github_get_json = fake_gh_json
rb._read_json = lambda url: fake_gh_json(url)

# For source mode, pre-populate ONLY the qualified offline shared dependency venv at v4.6.124's exact dependency hash
# so unmodified _ensure_release_runtime runs its full validation chain (_ensure_bot_runtime, _validate_optional_runtime,
# _validate_message_runtime, _validate_provider_runtime) offline without stubbing any internal check.
if deploy_mode == "source":
    include_server = (target_dir / "requirements" / "server.txt").exists() and (target_dir / "constraints" / "server.txt").exists()
    dep_hash = su._dependency_hash(
        target_dir,
        include_server=include_server,
        python_spec=f"{{sys.version_info.major}}.{{sys.version_info.minor}}",
        installer_mode=su._upgrade_installer_mode(),
    )
    shared = su._shared_venv_path(cache_root, dep_hash)
    bin_d = shared / "bin"
    lib_d = shared / "lib" / f"python{{sys.version_info.major}}.{{sys.version_info.minor}}" / "site-packages"
    bin_d.mkdir(parents=True, exist_ok=True)
    lib_d.mkdir(parents=True, exist_ok=True)
    base_prefix = Path(sys.base_prefix)
    (shared / "pyvenv.cfg").write_text(
        f"home = {{base_prefix / 'bin'}}\\ninclude-system-site-packages = false\\n"
        f"version = {{sys.version_info.major}}.{{sys.version_info.minor}}.{{sys.version_info.micro}}\\n",
        encoding="utf-8",
    )
    py_link = bin_d / "python"
    if not py_link.exists():
        py_link.symlink_to(base_prefix / "bin" / f"python{{sys.version_info.major}}.{{sys.version_info.minor}}")
    (lib_d / "_worktree_deps.pth").write_text(f"{{worktree_site}}\\n", encoding="utf-8")
    su._shared_venv_marker(shared).write_text("ready\\n", encoding="utf-8")

trace = {{
    "ensure_runtime_completed": False,
    "ensure_runtime_installer": None,
    "bundle_validate_runtime_ok": False,
}}
orig_ensure = su._ensure_release_runtime
def obs_ensure(*args, **kwargs):
    res = orig_ensure(*args, **kwargs)
    trace["ensure_runtime_completed"] = True
    trace["ensure_runtime_installer"] = (res or {{}}).get("installer")
    return res
su._ensure_release_runtime = obs_ensure

orig_validate_rt = rb.validate_runtime
def obs_validate_rt(*args, **kwargs):
    res = orig_validate_rt(*args, **kwargs)
    trace["bundle_validate_runtime_ok"] = bool((res or {{}}).get("ok"))
    return res
rb.validate_runtime = obs_validate_rt

def run_cmd(cmd, **kwargs):
    if cmd[:3] == ["git", "config", "--get"] and "remote.origin.url" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout=gh_url + "\\n", stderr="")
    rewritten = [bare_remote if str(c) == gh_url else c for c in cmd]
    return real_run(rewritten, **kwargs)

result = su.service_upgrade(
    repo_root={str(dep["current_link"])!r},
    runtime_root={str(dep["runtime"])!r},
    releases_root={str(dep["releases"])!r},
    cache_root={str(dep["cache"])!r},
    target_version={WU1_VERSION!r},
    confirm=True,
    restart_services=False,
    plugin_asset_dir={str(asset_dir)!r},
    run_cmd=run_cmd,
)
print(json.dumps({{"result": result, "trace": trace}}, default=str))
"""
    payload = _run_v46124_python(dep["current_release"], driver, extra_env={"HOME": str(dep["home"])})
    result = payload["result"]
    trace = payload["trace"]

    if deploy_mode == "bundle":
        # Plan B R1-03 intercepts legacy v4.6.124 holding upgrade.lock.guard during
        # runtime_bundle.validate_runtime (`./om --version --json`), refusing even earlier
        # before ensure_runtime completes or .om-plugins is touched.
        assert trace["ensure_runtime_completed"] is False, (result, trace)
        assert trace["bundle_validate_runtime_ok"] is False, (result, trace)
        assert result["ok"] is False
        assert result.get("symlink_switched") is not True
        error_text = json.dumps(result, ensure_ascii=False)
        assert "cross_boundary_upgrade_controller_required" in error_text, (
            result.get("status"),
            result.get("error"),
            result.get("message"),
        )
        assert _snapshot_invariants(dep) == before
        assert _snapshot_tree_digests(dep["releases"] / ".om-plugins") == before_stores
        return

    assert trace["ensure_runtime_completed"] is True, (result, trace)
    assert trace["ensure_runtime_installer"] == "cache"

    assert result["ok"] is False
    assert result.get("symlink_switched") is not True
    error_text = json.dumps(result, ensure_ascii=False)
    assert "om-plugins.json" in error_text, (result.get("status"), result.get("error"), result.get("message"))
    assert _snapshot_invariants(dep) == before
    assert _snapshot_tree_digests(dep["releases"] / ".om-plugins") == before_stores


# ---------------------------------------------------------------------------
# Entry 2b: v4.6.124 service_upgrade managed with FULL valid synthetic
# om-plugins.json + signed fake market-opend wheel (clean vs pre-seeded target)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("deploy_mode", ["source", "bundle"])
@pytest.mark.parametrize("preseed_target_receipt", [False, True])
def test_entry2b_v46124_managed_upgrade_synthetic_assets_and_preseeded_control_fail_in_validate_import(
    tmp_path: Path, deploy_mode: str, preseed_target_receipt: bool
) -> None:
    """Anti-false-positive + pre-seeded control for unmodified v4.6.124 managed upgrade.

    Runs the FULL unmodified v4.6.124 runtime preparation and validation chain (zero stubbing
    of `_ensure_release_runtime`, `_validate_*_runtime`, `resolve_release`, or `validate_runtime`).
    Even when a full valid synthetic om-plugins.json and signed fake market-opend wheel pass
    catalog and wheel integrity validation — and even when target's
    .om-plugins/<target_hash>/market-opend receipt is pre-seeded — unmodified v4.6.124
    read_managed_plugin returns None for schema 3, so neither clean nor pre-seeded hits
    already_installed; both enter _validate_import (v4.6.124 plugin_distribution.py:301-303),
    hit StopIteration in the target subprocess, raise ValueError("plugin import validation
    failed; installation was not changed"), leave .om-plugins trees byte-for-byte unchanged,
    and refuse before symlink_switched.
    """
    dep = _setup_deployment(tmp_path, mode=deploy_mode)
    _seed_v46124_managed_plugin(dep["current_release"], v46124_tree=dep["current_release"])
    wu1_tree = _materialize_wu1_tree(tmp_path / "wu1-src")
    bare_remote = _create_local_bare_remote(tmp_path, wu1_tree, tag=WU1_TAG)

    asset_dir = tmp_path / "synthetic-assets"
    wheel_path, _catalog = _build_synthetic_market_opend_wheel(asset_dir, target_version=WU1_VERSION)
    catalog_path = asset_dir / "om-plugins.json"
    catalog_sha = _sha256_file(catalog_path)
    catalog_size = catalog_path.stat().st_size
    wheel_sha = _sha256_file(wheel_path)
    wheel_size = wheel_path.stat().st_size
    wheel_name = wheel_path.name

    target_release = dep["releases"] / WU1_VERSION
    _materialize_wu1_tree(target_release)
    platform_id, _ = _host_bundle_platform()
    if deploy_mode == "bundle":
        platform_id = _write_valid_bundle_manifest(
            target_release,
            tag=WU1_TAG,
            version=WU1_VERSION,
            commit=V46124_COMMIT,
        )

    if preseed_target_receipt:
        _seed_v46124_managed_plugin(
            target_release,
            v46124_tree=dep["current_release"],
            om_version=WU1_VERSION,
        )

    before = _snapshot_invariants(dep)
    before_stores = _snapshot_tree_digests(dep["releases"] / ".om-plugins")
    host_site = next(p for p in sys.path if Path(p).is_dir() and Path(p).name == "site-packages")

    driver = f"""
import json, subprocess, sys
from pathlib import Path
from src.application import plugin_distribution as pd
from src.application import plugin_release as pr
from src.application import release_target as rt
from src.application import runtime_bundle as rb
from src.application import service_upgrade as su

real_run = subprocess.run
bare_remote = {str(bare_remote)!r}
gh_url = "https://github.com/liuxie066/options-monitor.git"
target_dir = Path({str(target_release)!r})
cache_root = Path({str(dep["cache"])!r})
deploy_mode = {deploy_mode!r}
platform_id = {platform_id!r}
worktree_site = {str(host_site)!r}

def fake_gh_json(url, timeout=10):
    if "/releases/tags/" in url:
        return {{
            "id": 46125,
            "tag_name": {WU1_TAG!r},
            "draft": False,
            "prerelease": False,
            "published_at": "2026-12-31T00:00:00Z",
            "assets": [
                {{"name": "VERSION", "state": "uploaded", "size": 8}},
                {{"name": "options-monitor-{WU1_TAG}.tar.gz", "state": "uploaded", "size": 4096}},
                {{"name": "om-schema.json", "state": "uploaded", "size": 1024}},
                {{
                    "name": "om-plugins.json",
                    "state": "uploaded",
                    "size": {catalog_size},
                    "digest": "sha256:{catalog_sha}",
                    "browser_download_url": "https://github.com/liuxie066/options-monitor/releases/download/{WU1_TAG}/om-plugins.json",
                }},
                {{
                    "name": {wheel_name!r},
                    "state": "uploaded",
                    "size": {wheel_size},
                    "digest": "sha256:{wheel_sha}",
                    "browser_download_url": "https://github.com/liuxie066/options-monitor/releases/download/{WU1_TAG}/{wheel_name}",
                }},
                {{
                    "name": f"options-monitor-{WU1_TAG}-{{platform_id}}.tar.gz",
                    "state": "uploaded",
                    "size": 8192,
                    "digest": "sha256:" + ("a" * 64),
                    "browser_download_url": f"https://github.com/liuxie066/options-monitor/releases/download/{WU1_TAG}/options-monitor-{WU1_TAG}-{{platform_id}}.tar.gz",
                }},
            ],
        }}
    if "/releases/46125/assets" in url:
        if "page=1" in url:
            return [
                {{"name": "VERSION", "state": "uploaded", "size": 8}},
                {{"name": "options-monitor-{WU1_TAG}.tar.gz", "state": "uploaded", "size": 4096}},
                {{"name": "om-schema.json", "state": "uploaded", "size": 1024}},
            ]
        return []
    raise ValueError(f"unexpected url: {{url}}")
# Isolate ONLY external GitHub HTTP I/O.
rt._github_get_json = fake_gh_json
rb._read_json = lambda url: fake_gh_json(url)

if deploy_mode == "source":
    include_server = (target_dir / "requirements" / "server.txt").exists() and (target_dir / "constraints" / "server.txt").exists()
    dep_hash = su._dependency_hash(
        target_dir,
        include_server=include_server,
        python_spec=f"{{sys.version_info.major}}.{{sys.version_info.minor}}",
        installer_mode=su._upgrade_installer_mode(),
    )
    shared = su._shared_venv_path(cache_root, dep_hash)
    bin_d = shared / "bin"
    lib_d = shared / "lib" / f"python{{sys.version_info.major}}.{{sys.version_info.minor}}" / "site-packages"
    bin_d.mkdir(parents=True, exist_ok=True)
    lib_d.mkdir(parents=True, exist_ok=True)
    base_prefix = Path(sys.base_prefix)
    (shared / "pyvenv.cfg").write_text(
        f"home = {{base_prefix / 'bin'}}\\ninclude-system-site-packages = false\\n"
        f"version = {{sys.version_info.major}}.{{sys.version_info.minor}}.{{sys.version_info.micro}}\\n",
        encoding="utf-8",
    )
    py_link = bin_d / "python"
    if not py_link.exists():
        py_link.symlink_to(base_prefix / "bin" / f"python{{sys.version_info.major}}.{{sys.version_info.minor}}")
    (lib_d / "_worktree_deps.pth").write_text(f"{{worktree_site}}\\n", encoding="utf-8")
    su._shared_venv_marker(shared).write_text("ready\\n", encoding="utf-8")

# Observe real causal milestones without altering v4.6.124 behavior.
trace = {{
    "ensure_runtime_completed": False,
    "ensure_runtime_installer": None,
    "bundle_validate_runtime_ok": False,
    "catalog_validated": False,
    "wheel_validated": False,
    "validate_import_entered": False,
    "validate_import_stderr": "",
    "validate_target_managed_entered": False,
}}

orig_ensure = su._ensure_release_runtime
def obs_ensure(*args, **kwargs):
    res = orig_ensure(*args, **kwargs)
    trace["ensure_runtime_completed"] = True
    trace["ensure_runtime_installer"] = (res or {{}}).get("installer")
    return res
su._ensure_release_runtime = obs_ensure

orig_validate_rt = rb.validate_runtime
def obs_validate_rt(*args, **kwargs):
    res = orig_validate_rt(*args, **kwargs)
    trace["bundle_validate_runtime_ok"] = bool((res or {{}}).get("ok"))
    return res
rb.validate_runtime = obs_validate_rt

orig_catalog = pd._catalog
def obs_catalog(*args, **kwargs):
    res = orig_catalog(*args, **kwargs)
    trace["catalog_validated"] = True
    return res
pd._catalog = obs_catalog

orig_validate_wheel = pr.validate_wheel
def obs_validate_wheel(*args, **kwargs):
    res = orig_validate_wheel(*args, **kwargs)
    trace["wheel_validated"] = True
    return res
pr.validate_wheel = obs_validate_wheel

orig_subprocess_run = pd.subprocess.run
def obs_pd_run(cmd, *args, **kwargs):
    proc = orig_subprocess_run(cmd, *args, **kwargs)
    if isinstance(cmd, list) and "-I" in cmd and any("validate_plugin_import" in str(a) for a in cmd):
        trace["validate_import_entered"] = True
        trace["validate_import_stderr"] = proc.stderr
    return proc
pd.subprocess.run = obs_pd_run

orig_validate_target = su._validate_target_managed_plugins
def obs_validate_target(*args, **kwargs):
    trace["validate_target_managed_entered"] = True
    return orig_validate_target(*args, **kwargs)
su._validate_target_managed_plugins = obs_validate_target

def run_cmd(cmd, **kwargs):
    if cmd[:3] == ["git", "config", "--get"] and "remote.origin.url" in cmd:
        return subprocess.CompletedProcess(cmd, 0, stdout=gh_url + "\\n", stderr="")
    rewritten = [bare_remote if str(c) == gh_url else c for c in cmd]
    return real_run(rewritten, **kwargs)

result = su.service_upgrade(
    repo_root={str(dep["current_link"])!r},
    runtime_root={str(dep["runtime"])!r},
    releases_root={str(dep["releases"])!r},
    cache_root={str(dep["cache"])!r},
    target_version={WU1_VERSION!r},
    confirm=True,
    restart_services=False,
    plugin_asset_dir={str(asset_dir)!r},
    run_cmd=run_cmd,
)
owner_hash = __import__("hashlib").sha256(str(target_dir.resolve()).encode("utf-8")).hexdigest()[:24]
target_plugin_dir = target_dir.parent / ".om-plugins" / owner_hash / "market-opend"
trace["target_plugin_dir_exists"] = target_plugin_dir.exists()
print(json.dumps({{"result": result, "trace": trace}}, default=str))
"""
    payload = _run_v46124_python(dep["current_release"], driver, extra_env={"HOME": str(dep["home"])})
    result = payload["result"]
    trace = payload["trace"]

    if deploy_mode == "bundle":
        # Plan B R1-03 intercepts legacy v4.6.124 holding upgrade.lock.guard during
        # runtime_bundle.validate_runtime (`./om --version --json`), refusing even earlier
        # before ensure_runtime completes or .om-plugins is touched.
        assert trace["ensure_runtime_completed"] is False, (result, trace)
        assert trace["bundle_validate_runtime_ok"] is False, (result, trace)
        assert trace["validate_target_managed_entered"] is False
        if not preseed_target_receipt:
            assert trace["target_plugin_dir_exists"] is False
        assert result["ok"] is False
        assert result.get("symlink_switched") is not True
        assert "cross_boundary_upgrade_controller_required" in json.dumps(result, ensure_ascii=False)
        assert _snapshot_invariants(dep) == before
        assert _snapshot_tree_digests(dep["releases"] / ".om-plugins") == before_stores
        return

    # Full runtime preparation & validation genuinely succeeded before managed-plugin refusal!
    assert trace["ensure_runtime_completed"] is True, (result, trace)
    assert trace["ensure_runtime_installer"] == "cache"

    # Anti-false-positive: catalog & wheel validation both succeeded!
    assert trace["catalog_validated"] is True, (result.get("status"), result.get("error"), result.get("message"), trace)
    assert trace["wheel_validated"] is True, (result.get("status"), result.get("error"), result.get("message"), trace)
    # Neither clean nor pre-seeded hit already_installed; both entered _validate_import
    assert trace["validate_import_entered"] is True
    assert "StopIteration" in trace["validate_import_stderr"]
    # Real path stops before _validate_target_managed_plugins and never mutates .om-plugins trees
    assert trace["validate_target_managed_entered"] is False
    if not preseed_target_receipt:
        assert trace["target_plugin_dir_exists"] is False

    assert result["ok"] is False
    assert result.get("symlink_switched") is not True
    assert "plugin import validation failed; installation was not changed" in json.dumps(result)
    assert _snapshot_invariants(dep) == before
    after_stores = _snapshot_tree_digests(dep["releases"] / ".om-plugins")
    target_hash = hashlib.sha256(str(target_release.resolve()).encode("utf-8")).hexdigest()[:24]
    lock_rel = f"{target_hash}/.lock"
    # Every pre-existing file (current store + pre-seeded target receipt/site) is byte-for-byte unchanged;
    # the only permitted addition is v4.6.124 install_plugin's empty companion .lock file under <target_hash>/.
    assert {k: v for k, v in after_stores.items() if k != lock_rel} == before_stores
    if lock_rel in after_stores:
        assert after_stores[lock_rel] == _sha256_bytes(b"")


def test_wu1_plugin_runtime_retired_managed_store_symbols_isolated() -> None:
    """Isolated unit check (separate from Entry 2b): v3 plugin_runtime retired external store APIs."""
    for retired in (
        "plugin_store",
        "read_managed_plugin",
        "read_source_plugin",
        "source_plugin_store",
        "register_plugin_finder",
        "is_listed_source_bytecode",
    ):
        assert not hasattr(plugin_runtime, retired), f"{retired} should be retired from plugin_runtime"


# ---------------------------------------------------------------------------
# Entry 3: v4.6.124 service_rollback --to-version <WU-1> (clean & pre-seeded)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("preseed_target_receipt", [False, True])
def test_entry3_v46124_rollback_to_wu1_refuses_in_validate_rollback_pip_providers(
    tmp_path: Path, preseed_target_receipt: bool
) -> None:
    dep = _setup_deployment(tmp_path, mode="source")
    _seed_v46124_managed_plugin(dep["current_release"], v46124_tree=dep["current_release"])
    target_release = dep["releases"] / WU1_VERSION
    _materialize_wu1_tree(target_release)
    _make_shared_site_venv(target_release / ".venv")
    if preseed_target_receipt:
        _seed_v46124_managed_plugin(
            target_release,
            v46124_tree=dep["current_release"],
            om_version=WU1_VERSION,
        )
    before = _snapshot_invariants(dep)

    driver = f"""
import json
from src.application import service_upgrade as su

result = su.service_rollback(
    repo_root={str(dep["current_link"])!r},
    runtime_root={str(dep["runtime"])!r},
    releases_root={str(dep["releases"])!r},
    to_version={WU1_VERSION!r},
    confirm=True,
    restart_services=False,
)
print(json.dumps(result, default=str))
"""
    result = _run_v46124_python(dep["current_release"], driver, extra_env={"HOME": str(dep["home"])})

    assert result["ok"] is False
    assert result.get("symlink_switched") is not True
    error_text = json.dumps(result, ensure_ascii=False)
    assert "rollback target has no valid market package" in error_text
    assert _snapshot_invariants(dep) == before


# ---------------------------------------------------------------------------
# Entry 4: v4.6.124 scripts/install.sh (4 modes: offline uv, online uv,
# --asset-dir with/without om-plugins.json, --source)
# ---------------------------------------------------------------------------


def _write_fake_uv_and_curl(
    fake_bin: Path,
    *,
    archive_path: Path,
    archive_sha: str,
    archive_size: int,
    tag: str = WU1_TAG,
) -> None:
    fake_bin.mkdir(parents=True, exist_ok=True)
    worktree_site = next(
        p for p in sys.path if Path(p).is_dir() and Path(p).name == "site-packages"
    )
    base_py = Path(sys.base_prefix) / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_mm = f"python{sys.version_info.major}.{sys.version_info.minor}"

    uv_script = fake_bin / "uv"
    uv_script.write_text(
        f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
# run_uv prepends --no-config before subcommand (venv / pip)
sub_idx = next((i for i, a in enumerate(args) if a in ("venv", "pip")), None)
if sub_idx is not None and args[sub_idx] == "venv":
    venv_arg = None
    idx = sub_idx + 1
    while idx < len(args):
        tok = args[idx]
        if tok in ("--python", "-p", "--prompt", "--cache-dir"):
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        venv_arg = tok
        idx += 1
    assert venv_arg, f"no venv target in args={{args}}"
    venv_dir = Path(venv_arg)
    (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
    site_dir = venv_dir / "lib" / {py_mm!r} / "site-packages"
    site_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "pyvenv.cfg").write_text(
        "home = {str(Path(sys.base_prefix) / 'bin')}\\n"
        "include-system-site-packages = false\\n"
        "version = {py_ver}\\n",
        encoding="utf-8",
    )
    py_link = venv_dir / "bin" / "python"
    if not py_link.exists():
        py_link.symlink_to({str(base_py)!r})
    py3_link = venv_dir / "bin" / "python3"
    if not py3_link.exists():
        py3_link.symlink_to("python")
    (site_dir / "_worktree_deps.pth").write_text({worktree_site + "\\n"!r}, encoding="utf-8")
    raise SystemExit(0)
if sub_idx is not None and args[sub_idx] == "pip":
    raise SystemExit(0)
raise SystemExit(0)
""",
        encoding="utf-8",
    )
    uv_script.chmod(0o755)

    release_json = {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": f"options-monitor-{tag}.tar.gz",
                "state": "uploaded",
                "size": archive_size,
                "digest": f"sha256:{archive_sha}",
                "browser_download_url": f"https://github.com/liuxie066/options-monitor/releases/download/{tag}/options-monitor-{tag}.tar.gz",
            }
        ],
    }
    release_json_path = fake_bin / "release.json"
    release_json_path.write_text(json.dumps(release_json), encoding="utf-8")

    curl_script = fake_bin / "curl"
    curl_script.write_text(
        f"""#!/usr/bin/env python3
import shutil, sys
from pathlib import Path

args = sys.argv[1:]
out_file = None
url = ""
i = 0
while i < len(args):
    if args[i] in ("-o", "--output") and i + 1 < len(args):
        out_file = Path(args[i + 1])
        i += 2
        continue
    if args[i].startswith("http://") or args[i].startswith("https://"):
        url = args[i]
    i += 1

if "api.github.com" in url:
    data = Path({str(release_json_path)!r}).read_bytes()
    if out_file:
        out_file.write_bytes(data)
    else:
        sys.stdout.buffer.write(data)
    raise SystemExit(0)
if url.endswith(".tar.gz"):
    if out_file:
        shutil.copy2({str(archive_path)!r}, out_file)
    else:
        sys.stdout.buffer.write(Path({str(archive_path)!r}).read_bytes())
    raise SystemExit(0)
raise SystemExit(22)
""",
        encoding="utf-8",
    )
    curl_script.chmod(0o755)


@pytest.mark.parametrize(
    "mode",
    [
        "offline-uv",
        "simulated-online-uv",
        "asset-dir-without-plugins-json",
        "asset-dir-with-synthetic-plugins-json",
        "source",
    ],
)
def test_entry4_v46124_install_sh_refuses_all_four_modes_without_mutating_state(
    tmp_path: Path, mode: str
) -> None:
    dep = _setup_deployment(tmp_path, mode="source")
    # Unmanaged CLI deployment (no service.profile.json) so install.sh reaches the real
    # PYMARKET / install_default_market refusal points instead of guard_managed_instance.
    dep["profile_path"].unlink()
    old_install_sh = dep["current_release"] / "scripts" / "install.sh"
    wu1_tree = _materialize_wu1_tree(tmp_path / "wu1-src")
    asset_dir = tmp_path / "assets"
    asset_dir.mkdir()
    archive_path = asset_dir / f"options-monitor-{WU1_TAG}.tar.gz"
    archive_sha, archive_size = _build_wu1_source_tarball(wu1_tree, archive_path)
    (asset_dir / "wheels").mkdir()

    if mode == "asset-dir-with-synthetic-plugins-json":
        _build_synthetic_market_opend_wheel(asset_dir, target_version=WU1_VERSION)

    fake_bin = tmp_path / "fake-bin"
    _write_fake_uv_and_curl(
        fake_bin,
        archive_path=archive_path,
        archive_sha=archive_sha,
        archive_size=archive_size,
    )

    # For --source mode, provide a local bare repo + fake python/pip venv via fake uv/python wrapper
    bare_remote = _create_local_bare_remote(tmp_path, wu1_tree, tag=WU1_TAG) if mode == "source" else None

    before = _snapshot_invariants(dep)

    env = {
        **os.environ,
        "HOME": str(dep["home"]),
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "OM_RUNTIME_ROOT": str(dep["runtime"]),
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    cmd = [
        "bash",
        str(old_install_sh),
        "--prefix",
        str(dep["prefix"]),
        "--version",
        WU1_TAG,
        "--python",
        sys.executable,
    ]
    if mode == "offline-uv":
        cmd.extend(["--uv", str(fake_bin / "uv"), "--asset-dir", str(asset_dir), "--offline", "--sha256", archive_sha])
    elif mode == "simulated-online-uv":
        cmd.extend(["--uv", str(fake_bin / "uv")])
    elif mode in ("asset-dir-without-plugins-json", "asset-dir-with-synthetic-plugins-json"):
        cmd.extend(["--uv", str(fake_bin / "uv"), "--asset-dir", str(asset_dir), "--sha256", archive_sha])
    elif mode == "source":
        # Stub python -m venv & -m pip inside a tiny wrapper so source mode runs 100% offline
        # through venv creation and reaches install_default_market without missing-package failure.
        worktree_site = next(
            p for p in sys.path if Path(p).is_dir() and Path(p).name == "site-packages"
        )
        base_py = Path(sys.base_prefix) / "bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        py_mm = f"python{sys.version_info.major}.{sys.version_info.minor}"
        py_wrap = fake_bin / "py-source"
        py_wrap.write_text(
            f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
if len(args) >= 3 and args[0] == "-m" and args[1] == "venv":
    venv_dir = Path(args[2])
    (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
    site_dir = venv_dir / "lib" / {py_mm!r} / "site-packages"
    site_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "pyvenv.cfg").write_text(
        "home = {str(Path(sys.base_prefix) / 'bin')}\\n"
        "include-system-site-packages = false\\n"
        "version = {py_ver}\\n",
        encoding="utf-8",
    )
    # Use a tiny shim as venv/bin/python so `-m pip` succeeds offline while `-c` runs real Python!
    shim = venv_dir / "bin" / "python"
    shim.write_text(
        "#!/usr/bin/env python3\\n"
        "import os, sys\\n"
        "if len(sys.argv) >= 3 and sys.argv[1] == '-m' and sys.argv[2] == 'pip':\\n"
        "    raise SystemExit(0)\\n"
        f"os.execv({str(base_py)!r}, [{str(base_py)!r}, *sys.argv[1:]])\\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    pip_shim = venv_dir / "bin" / "pip"
    pip_shim.write_text("#!/bin/sh\\nexit 0\\n", encoding="utf-8")
    pip_shim.chmod(0o755)
    (site_dir / "_worktree_deps.pth").write_text({worktree_site + "\\n"!r}, encoding="utf-8")
    raise SystemExit(0)
os.execv({str(sys.executable)!r}, [{str(sys.executable)!r}, *args])
""",
            encoding="utf-8",
        )
        py_wrap.chmod(0o755)
        cmd = [
            "bash",
            str(old_install_sh),
            "--prefix",
            str(dep["prefix"]),
            "--version",
            WU1_TAG,
            "--source",
            "--repo-url",
            str(bare_remote),
            "--python",
            str(py_wrap),
        ]

    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=90)
    combined = proc.stdout + "\n" + proc.stderr

    assert proc.returncode != 0, f"expected refusal in mode={mode}, got rc=0:\n{combined}"
    if mode == "offline-uv":
        assert "offline installation requires plugins/market-opend in the verified release archive" in combined
    else:
        assert "ModuleNotFoundError" in combined
        assert "plugin_distribution" in combined

    # Invariants strictly preserved: current symlink, wrapper SHA-256, business config SHA-256
    assert {
        "current_target": str(dep["current_link"].resolve()),
        "config_sha": _sha256_file(dep["config_path"]),
        "wrapper_sha": _sha256_file(dep["wrapper_path"]),
    } == before
