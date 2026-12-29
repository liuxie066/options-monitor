"""Local release rehearsal: universal 13 core assets readback and ready/failed status updates."""
import copy
import hashlib
import importlib
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from plugin_release_helpers import publication
from scripts import release_check

ROOT = Path(__file__).resolve().parents[1]
TAG = "v1.2.3"
SHA = "a" * 40
RUN_URL = "https://github.com/liuxie066/options-monitor/actions/runs/123"


@pytest.fixture
def publisher(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / ".github/ci"))
    return importlib.import_module("runtime_release")


@pytest.fixture
def metadata_repo(tmp_path, monkeypatch):
    base = tmp_path / "metadata"
    base.mkdir()
    (base / "VERSION").write_text(TAG[1:] + "\n")
    (base / "CHANGELOG.md").write_text(f"## {TAG[1:]} - 2026-11-06\n\n### Bug Fixes\n- Fixed release delivery.\n")
    monkeypatch.setattr(release_check, "repo_base", lambda: base)

    def git_head(command, **kwargs):
        assert command == ["git", "rev-parse", "HEAD"]
        return SHA + "\n"

    monkeypatch.setattr(subprocess, "check_output", git_head)
    return base


def run_release_check(monkeypatch, *arguments):
    monkeypatch.setattr(sys, "argv", ["release_check.py", "--tag", TAG, *map(str, arguments)])
    return release_check.main()


def test_release_check_validates_metadata_without_retired_bundle_flags(metadata_repo, monkeypatch, capsys):
    assert run_release_check(monkeypatch) == 0
    output = capsys.readouterr().out
    assert "[OK] release metadata valid for 1.2.3" in output
    for retired_flag in ("--defer-runtime-bundles", "--bundle-dir"):
        with pytest.raises(SystemExit) as exc:
            run_release_check(monkeypatch, retired_flag)
        assert exc.value.code == 2


@pytest.mark.parametrize("damage", ["tag", "version", "changelog"])
def test_release_check_rejects_bad_metadata(metadata_repo, monkeypatch, damage):
    if damage == "version":
        (metadata_repo / "VERSION").write_text("broken")
    elif damage == "changelog":
        (metadata_repo / "CHANGELOG.md").write_text("## Unreleased\n")
    monkeypatch.setattr(sys, "argv", ["release_check.py", "--tag", "v9.9.9" if damage == "tag" else TAG])
    with pytest.raises(SystemExit, match="RELEASE_ERROR"):
        release_check.main()


def test_release_check_preserves_required_coverage_and_taxonomy(metadata_repo, monkeypatch):
    with pytest.raises(SystemExit, match="RELEASE_ERROR"):
        run_release_check(monkeypatch, "--require-delta-coverage")
    changelog = metadata_repo / "CHANGELOG.md"
    changelog.write_text(changelog.read_text().replace("### Bug Fixes", "### Fixed"))
    with pytest.raises(SystemExit, match="RELEASE_ERROR"):
        run_release_check(monkeypatch, "--require-current-taxonomy")


class ReleaseAPI:
    """Only in-memory Release data; mutation stand-in accepts the exact PATCH used by gh."""

    def __init__(self, publisher):
        self.release = dict(
            id=42,
            tag_name=TAG,
            draft=False,
            body=publisher.render_status(
                "# Release notes\n\nOriginal notes.\n",
                publisher.status_block(TAG, SHA, "building", RUN_URL),
            ),
        )
        self.assets = []
        self.writes = []
        self.commands = []
        self.commit = SHA

    def get(self, path, **kwargs):
        if path == f"/releases/tags/{TAG}":
            return copy.deepcopy(self.release)
        if path == "/releases/42/assets?per_page=100&page=1":
            return copy.deepcopy(self.assets)
        if path == f"/git/ref/tags/{TAG}":
            return dict(ref=f"refs/tags/{TAG}", object=dict(type="commit", sha=self.commit))
        pytest.fail(f"unexpected API read: {path}")

    def upload(self, name, data):
        self.assets.append(
            dict(
                id=len(self.assets) + 1,
                name=name,
                state="uploaded",
                size=len(data),
                digest="sha256:" + hashlib.sha256(data).hexdigest(),
            )
        )

    def patch(self, command, **kwargs):
        self.commands.append(command)
        assert command == [
            "gh", "api", "--method", "PATCH", "repos/liuxie066/options-monitor/releases/42", "--input", "-",
        ]
        data = json.loads(kwargs["input"])
        assert set(data) == {"body"}
        self.release.update(data)
        self.writes.append(command)


def _upload_core_assets(api: ReleaseAPI, base_dir: Path) -> tuple[dict, Path, Path, Path, Path]:
    plugins_dir = base_dir / "plugins"
    catalog = publication(plugins_dir)
    for name in ["om-plugins.json", "om-plugins.md"] + [p["asset"] for p in catalog["plugins"]]:
        api.upload(name, (plugins_dir / name).read_bytes())
    archive_path = base_dir / f"options-monitor-{TAG}.tar.gz"
    schema_path = base_dir / "om-schema.json"
    version_path = base_dir / "VERSION"
    archive_path.write_bytes(b"universal source archive fixture bytes")
    schema_path.write_bytes(b'{"cli":"om","resources":{"healthcheck":{}}}\n')
    version_path.write_bytes((TAG[1:] + "\n").encode("utf-8"))
    for name, path in (
        (f"options-monitor-{TAG}.tar.gz", archive_path),
        ("om-schema.json", schema_path),
        ("VERSION", version_path),
    ):
        api.upload(name, path.read_bytes())
    return catalog, plugins_dir, archive_path, schema_path, version_path


def test_local_rehearsal_universal_core_assets_readback_and_ready(tmp_path, publisher):
    api = ReleaseAPI(publisher)
    reads = []
    origin = f"https://api.github.com/repos/{publisher.checks.REPOSITORY}"

    def open_url(request, **kwargs):
        reads.append((request.get_method(), request.full_url))
        assert request.get_method() == "GET" and request.full_url.startswith(origin + "/")
        return io.BytesIO(json.dumps(api.get(request.full_url.removeprefix(origin))).encode())

    http = publisher.checks.GitHubReads("synthetic", open_url=open_url)
    _, plugins, archive_path, schema_path, version_path = _upload_core_assets(api, tmp_path)
    expected_core_count = 5 + len(publisher.checks.OFFICIAL_PLUGINS)
    assert len(api.assets) == expected_core_count
    required, hashed = publisher.checks.core_publication_assets(TAG)
    assert len(required) == expected_core_count and hashed == required
    assert {a["name"] for a in api.assets} == set(required)

    publisher.checks.readback(
        http,
        TAG,
        SHA,
        plugin_dir=plugins,
        archive_path=archive_path,
        schema_path=schema_path,
        version_path=version_path,
    )
    assert "Status: **building**" in api.release["body"]

    publisher.update_status(http, TAG, SHA, "ready", RUN_URL, run=api.patch)
    assert api.release["id"] == 42 and api.release["tag_name"] == TAG and api.commit == SHA
    assert len(api.writes) == 1 and api.commands == api.writes
    assert reads and all(method == "GET" and url.startswith(origin + "/") for method, url in reads)
    assert "Status: **ready**" in api.release["body"]
    assert f"Commit: `{SHA}`" in api.release["body"]
    assert f"{expected_core_count} 项通用资产" in api.release["body"]
    assert "Original notes." in api.release["body"]
    assert ".qualification.json" not in api.release["body"]


@pytest.mark.parametrize("damage", [
    "missing_tarball", "missing_schema", "missing_version", "missing_catalog", "missing_wheel",
    "tarball_digest_missing", "tarball_digest_mismatch", "tarball_size_mismatch",
    "schema_digest_missing", "version_digest_missing", "plugin_digest_missing",
    "zero_size", "uploading", "duplicate", "tag",
])
def test_ready_and_readback_reject_incomplete_or_tampered_core_assets(tmp_path, publisher, damage):
    api = ReleaseAPI(publisher)
    _, plugins, archive_path, schema_path, version_path = _upload_core_assets(api, tmp_path)
    tarball_name = f"options-monitor-{TAG}.tar.gz"
    if damage == "missing_tarball":
        api.assets = [a for a in api.assets if a["name"] != tarball_name]
    elif damage == "missing_schema":
        api.assets = [a for a in api.assets if a["name"] != "om-schema.json"]
    elif damage == "missing_version":
        api.assets = [a for a in api.assets if a["name"] != "VERSION"]
    elif damage == "missing_catalog":
        api.assets = [a for a in api.assets if a["name"] != "om-plugins.json"]
    elif damage == "missing_wheel":
        wheel = next(a for a in api.assets if a["name"].endswith(".whl"))
        api.assets.remove(wheel)
    elif damage == "tarball_digest_missing":
        del next(a for a in api.assets if a["name"] == tarball_name)["digest"]
    elif damage == "tarball_digest_mismatch":
        next(a for a in api.assets if a["name"] == tarball_name)["digest"] = "sha256:" + "0" * 64
    elif damage == "tarball_size_mismatch":
        next(a for a in api.assets if a["name"] == tarball_name)["size"] += 1
    elif damage == "schema_digest_missing":
        del next(a for a in api.assets if a["name"] == "om-schema.json")["digest"]
    elif damage == "version_digest_missing":
        del next(a for a in api.assets if a["name"] == "VERSION")["digest"]
    elif damage == "plugin_digest_missing":
        wheel = next(a for a in api.assets if a["name"].endswith(".whl"))
        del wheel["digest"]
    elif damage == "zero_size":
        api.assets[0]["size"] = 0
    elif damage == "uploading":
        api.assets[0]["state"] = "new"
    elif damage == "duplicate":
        api.assets.append(dict(api.assets[0], id=100))
    elif damage == "tag":
        api.commit = "b" * 40

    with pytest.raises(publisher.checks.EvidenceError):
        publisher.checks.readback(
            api,
            TAG,
            SHA,
            plugin_dir=plugins,
            archive_path=archive_path,
            schema_path=schema_path,
            version_path=version_path,
        )
    if damage not in {"tarball_digest_mismatch", "tarball_size_mismatch"}:
        with pytest.raises(publisher.checks.EvidenceError):
            publisher.update_status(api, TAG, SHA, "ready", RUN_URL, run=api.patch)
        assert not api.writes and "Status: **building**" in api.release["body"]


@pytest.mark.parametrize("bad_tag", ["", "1.2.3", "bad", "v1.2.3-dev.1", None])
def test_core_publication_assets_and_readback_core_reject_invalid_tags(publisher, bad_tag):
    api = ReleaseAPI(publisher)
    with pytest.raises(publisher.checks.EvidenceError, match="invalid release tag"):
        publisher.checks.core_publication_assets(bad_tag)
    with pytest.raises(publisher.checks.EvidenceError, match="invalid release tag"):
        publisher.checks.readback_core(api, bad_tag, SHA)


def test_build_failure_or_cancel_updates_existing_release_and_preserves_notes(publisher):
    api = ReleaseAPI(publisher)
    publisher.update_status(api, TAG, SHA, "failed", RUN_URL, run=api.patch)
    assert "Status: **failed**" in api.release["body"] and "含取消" in api.release["body"]
    assert "Original notes." in api.release["body"] and RUN_URL in api.release["body"]
    assert api.release["id"] == 42 and api.release["body"].count(publisher.START) == 1
    publisher.update_status(api, TAG, SHA, "failed", RUN_URL, run=api.patch)
    assert api.release["body"].count(publisher.START) == 1


def test_full_retry_resets_failed_to_building_before_ready(publisher, metadata_repo, tmp_path, monkeypatch):
    api = ReleaseAPI(publisher)
    publisher.update_status(api, TAG, SHA, "failed", RUN_URL, run=api.patch)
    assert "Re-run all jobs" in api.release["body"]
    assert "Status: **failed**" in api.release["body"]
    notes = metadata_repo / "notes.md"
    notes.write_text(api.release["body"])
    monkeypatch.chdir(metadata_repo)
    for key, value in dict(
        RELEASE_TAG=TAG,
        GITHUB_SHA=SHA,
        GITHUB_REPOSITORY=publisher.checks.REPOSITORY,
        GITHUB_RUN_ID="123",
    ).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "argv", ["runtime_release.py", "prepare-notes", "--notes", str(notes)])
    assert publisher.main() == 0
    api.release["body"] = notes.read_text()
    assert "Status: **building**" in api.release["body"]
    assert "Status: **failed**" not in api.release["body"]
    _upload_core_assets(api, tmp_path / "assets")
    publisher.update_status(api, TAG, SHA, "ready", RUN_URL, run=api.patch)
    assert "Status: **ready**" in api.release["body"]
    assert "Original notes." in api.release["body"] and api.release["body"].count(publisher.START) == 1


def test_body_update_requires_readback(publisher):
    api = ReleaseAPI(publisher)
    with pytest.raises(publisher.checks.EvidenceError, match="readback mismatch"):
        publisher.update_status(api, TAG, SHA, "failed", RUN_URL, run=lambda *a, **k: None)
