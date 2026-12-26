"""Artifact boundary regression tests; all inputs and effects are isolated."""
import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from src.application import runtime_bundle as bundle

ROOT = Path(__file__).resolve().parents[1]
TAG = "v1.2.3"
SHA = "a" * 40
_FIXTURE_PYTHON_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    "20260101/cpython-3.12.12+20260101-aarch64-apple-darwin-install_only.tar.gz"
)


def miniature(root, platform_name="macos-arm64", *, legacy: bool = False):
    root.mkdir(parents=True)
    extra = ("om-agent", "#!/bin/sh\n") if legacy else ("SKILL.md", "# OM Skill\n")
    for name, content in [(bundle.PYTHON, "#!/bin/sh\nexit 0\n"), ("om", "#!/bin/sh\n"), extra, ("VERSION", "1.2.3\n")]:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        path.chmod(0o755 if name != "SKILL.md" else 0o644)
    manifest = dict(schema_version=1, kind="options-monitor-runtime", version="1.2.3", tag=TAG,
                    repository=bundle.REPOSITORY, commit=SHA, platform=platform_name, source_dirty=False,
                    python=dict(version="3.12.12", executable=bundle.PYTHON, source_url=_FIXTURE_PYTHON_URL, sha256="a" * 64),
                    minimum_system=bundle.MINIMUM_SYSTEMS[platform_name], dependencies={"pandas": "3.0.2"},
                    files={p.relative_to(root).as_posix(): bundle.sha256(p) for p in root.rglob("*") if p.is_file()})
    (root / bundle.MANIFEST).write_text(json.dumps(manifest))
    return manifest


def test_core_bundle_selfcheck_does_not_require_message_sdk(tmp_path, monkeypatch):
    root = tmp_path / "core-bundle"
    miniature(root, platform_name=bundle.current_platform())
    commands = []

    def offline_runner(command, **kwargs):
        commands.append(command)
        assert "lark_oapi" not in " ".join(command)
        assert "om_feishu_channel" not in " ".join(command)
        assert "om_wechat_channel" not in " ".join(command)
        if "--version" in command:
            stdout = json.dumps({"ok": True, "data": {"version": "1.2.3", "network_checked": False}})
        elif "--schema" in command:
            stdout = json.dumps({"cli": "om", "resources": {"healthcheck": {}}, "legacy_compat_entries": []})
        else:
            stdout = ""
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(bundle.subprocess, "run", offline_runner)
    result = bundle.validate_runtime(root)
    assert result["ok"]
    assert result["checks"] == ["native/core/server/Bot imports", "subprocess", "om help", "om --version --json", "om --schema"]
    assert len(commands) == 4
    assert "import pandas,numpy,yaml,futu,jsonschema" in commands[0][2]
    assert commands[1:] == [
        [str(root / "om"), "help"],
        [str(root / "om"), "--version", "--json"],
        [str(root / "om"), "--schema"],
    ]


def test_manifest_strict_vs_legacy_entrypoint_boundaries(tmp_path):
    legacy_root = tmp_path / "legacy-bundle"
    legacy_manifest = miniature(legacy_root, legacy=True)
    # Strict admission rejects fake legacy layout for new targets.
    with pytest.raises(bundle.RuntimeBundleError, match="entrypoint"):
        bundle.load_manifest(legacy_root, expected_tag=TAG, expected_platform="macos-arm64", verify_files=True)
    # Historical read / rollback accepts verified legacy layout.
    loaded = bundle.load_manifest(
        legacy_root, expected_tag=TAG, expected_platform="macos-arm64", verify_files=True, allow_legacy_bundle=True,
    )
    assert loaded["tag"] == TAG
    # Tampered legacy bundle is still rejected even when allow_legacy_bundle=True.
    (legacy_root / "om-agent").write_text("#!/bin/sh\necho tampered\n")
    with pytest.raises(bundle.RuntimeBundleError, match="checksum"):
        bundle.load_manifest(legacy_root, verify_files=True, allow_legacy_bundle=True)
    # Mixed layout (both SKILL.md and om-agent) is rejected in both modes.
    mixed_root = tmp_path / "mixed-bundle"
    mixed_manifest = miniature(mixed_root, legacy=False)
    extra_agent = mixed_root / "om-agent"
    extra_agent.write_text("#!/bin/sh\n")
    mixed_manifest["files"]["om-agent"] = bundle.sha256(extra_agent)
    (mixed_root / bundle.MANIFEST).write_text(json.dumps(mixed_manifest))
    for allow_legacy in (False, True):
        with pytest.raises(bundle.RuntimeBundleError, match="entrypoint"):
            bundle.load_manifest(mixed_root, verify_files=True, allow_legacy_bundle=allow_legacy)
    # Missing both SKILL.md and om-agent is rejected in both modes.
    bare_root = tmp_path / "bare-bundle"
    bare_manifest = miniature(bare_root, legacy=False)
    (bare_root / "SKILL.md").unlink()
    del bare_manifest["files"]["SKILL.md"]
    (bare_root / bundle.MANIFEST).write_text(json.dumps(bare_manifest))
    for allow_legacy in (False, True):
        with pytest.raises(bundle.RuntimeBundleError, match="entrypoint"):
            bundle.load_manifest(bare_root, verify_files=True, allow_legacy_bundle=allow_legacy)
    assert legacy_manifest["tag"] == TAG


def archive_root(root, archive):
    with tarfile.open(archive, "w:gz") as tar:
        for p in root.rglob("*"):
            if p.is_file():
                tar.add(p, arcname=p.relative_to(root).as_posix())


def test_materialization_checks_identity_and_every_file_before_publication(tmp_path):
    source = tmp_path / "source"
    miniature(source)
    archive = tmp_path / "bundle.tar.gz"
    archive_root(source, archive)
    target = tmp_path / "中文 空格" / "target"
    manifest = bundle.materialize_bundle(archive, target, expected_tag=TAG, expected_platform="macos-arm64")
    assert manifest["commit"] == SHA
    with pytest.raises(FileExistsError):
        bundle.materialize_bundle(archive, target, expected_tag=TAG, expected_platform="macos-arm64")
    (source / "VERSION").write_text("9.9.9\n")
    archive_root(source, archive)
    failed = tmp_path / "failed"
    with pytest.raises(bundle.RuntimeBundleError, match="VERSION"):
        bundle.materialize_bundle(archive, failed, expected_tag=TAG, expected_platform="macos-arm64")
    assert not failed.exists() and target.exists()


@pytest.mark.parametrize("damage", ["tag", "platform", "checksum", "python", "inventory"])
def test_manifest_rejects_broken_declared_bundle(tmp_path, damage):
    manifest = miniature(tmp_path / "source")
    root = tmp_path / "source"
    kwargs = dict(expected_tag=TAG, expected_platform="macos-arm64", verify_files=True)
    if damage == "tag": kwargs["expected_tag"] = "v1.2.4"
    if damage == "platform": kwargs["expected_platform"] = "linux-x86_64"
    if damage == "checksum": (root / "om").write_text("tampered")
    if damage == "python": (root / bundle.PYTHON).unlink()
    if damage == "inventory":
        manifest["files"]["../outside"] = "0" * 64
        (root / bundle.MANIFEST).write_text(json.dumps(manifest))
    with pytest.raises(bundle.RuntimeBundleError):
        bundle.load_manifest(root, **kwargs)


@pytest.mark.parametrize("name,kind", [("../escaped", "file"), ("/absolute", "file"), ("link", "symlink"), ("hard", "hardlink"), ("fifo", "fifo"), ("duplicate", "duplicate")])
def test_archive_paths_links_devices_duplicates_never_materialize(tmp_path, name, kind):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        m = tarfile.TarInfo(name)
        if kind == "symlink": m.type, m.linkname = tarfile.SYMTYPE, "../escaped"
        elif kind == "hardlink": m.type, m.linkname = tarfile.LNKTYPE, "../escaped"
        elif kind == "fifo": m.type = tarfile.FIFOTYPE
        else: m.size = 1
        tar.addfile(m, io.BytesIO(b"x") if m.isfile() else None)
        if kind == "duplicate": tar.addfile(m, io.BytesIO(b"x"))
    with pytest.raises(bundle.RuntimeBundleError):
        bundle.materialize_bundle(archive, tmp_path / "target", expected_tag=TAG, expected_platform="macos-arm64")
    assert not (tmp_path / "target").exists() and not (tmp_path / "escaped").exists()


class Response(io.BytesIO):
    def geturl(self): return "https://github.com/public/download"


def test_download_mismatch_preserves_destination_and_cleans_partial(tmp_path, monkeypatch):
    dest = tmp_path / "archive"
    dest.write_bytes(b"previous")
    monkeypatch.setattr(bundle, "build_opener", lambda *handlers: type("_O", (), {"open": staticmethod(lambda *a, **k: Response(b"bad"))})())
    with pytest.raises(bundle.RuntimeBundleError, match="SHA256"):
        bundle.download_verified("https://github.com/public/download", dest, "0" * 64)
    assert dest.read_bytes() == b"previous" and not dest.with_name("archive.part").exists()


def test_release_resolution_only_published_stable_exact_identity(monkeypatch):
    monkeypatch.setattr(bundle, "_read_json", lambda url: dict(tag_name=TAG, draft=False, prerelease=False))
    assert bundle.resolve_release()["tag_name"] == TAG
    with pytest.raises(bundle.RuntimeBundleError): bundle.resolve_release("v1.2.4")
    monkeypatch.setattr(bundle, "_read_json", lambda url: dict(tag_name=TAG, draft=True, prerelease=False))
    with pytest.raises(bundle.RuntimeBundleError): bundle.resolve_release()


def test_bundle_download_binds_asset_and_digest(monkeypatch, tmp_path):
    name = bundle.asset_name(TAG, "macos-arm64")
    url = f"https://github.com/{bundle.REPOSITORY}/releases/download/{TAG}/{name}"
    release = dict(tag_name=TAG, assets=[dict(name=name, state="uploaded", browser_download_url=url, digest="sha256:" + "a"*64)])
    calls = []
    monkeypatch.setattr(bundle, "download_verified", lambda *args: calls.append(args) or args[1])
    assert bundle.download_bundle(release, tmp_path / "archive", platform_name="macos-arm64") == tmp_path / "archive"
    assert calls[0][2] == "a"*64
    release["assets"][0]["browser_download_url"] = "https://wrong.invalid/bundle"
    with pytest.raises(bundle.RuntimeBundleError): bundle.download_bundle(release, tmp_path / "other", platform_name="macos-arm64")


@pytest.mark.parametrize('name', ['src/unlisted.py', 'src/unlisted.pyc', 'src/__pycache__/unlisted.cpython-312.pyc', 'config.yaml'])
def test_full_inventory_rejects_unlisted_code_and_state(tmp_path, name):
    root = tmp_path / 'root'
    miniature(root)
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'not declared')
    with pytest.raises(bundle.RuntimeBundleError, match='unlisted bundle file'):
        bundle.load_manifest(root, verify_files=True)


def test_full_inventory_accepts_only_cache_for_declared_source(tmp_path):
    root = tmp_path / 'root'
    manifest = miniature(root)
    source = root / 'src/module.py'
    source.parent.mkdir()
    source.write_text('value = 1\n')
    manifest['files']['src/module.py'] = bundle.sha256(source)
    (root / bundle.MANIFEST).write_text(json.dumps(manifest))
    cache = root / 'src/__pycache__/module.cpython-312.pyc'
    cache.parent.mkdir()
    cache.write_bytes(b'cache')
    assert bundle.load_manifest(root, verify_files=True)['tag'] == TAG


def test_full_inventory_accepts_atomic_bytecode_temp_and_rejects_unlisted_temp(tmp_path):
    root = tmp_path / 'root'
    manifest = miniature(root)
    source = root / 'src/module.py'
    source.parent.mkdir()
    source.write_text('value = 1\n')
    manifest['files']['src/module.py'] = bundle.sha256(source)
    (root / bundle.MANIFEST).write_text(json.dumps(manifest))
    pycache = root / 'src/__pycache__'
    pycache.mkdir()
    temp = pycache / 'module.cpython-312.pyc.140123456789'
    temp.write_bytes(b'partial')
    assert bundle.load_manifest(root, verify_files=True)['tag'] == TAG
    for bad in ('unlisted.cpython-312.pyc.140123456789', 'module.cpython-312.pyc.evil'):
        bad_path = pycache / bad
        bad_path.write_bytes(b'bad')
        with pytest.raises(bundle.RuntimeBundleError, match='unlisted bundle file'):
            bundle.load_manifest(root, verify_files=True)
        bad_path.unlink()
