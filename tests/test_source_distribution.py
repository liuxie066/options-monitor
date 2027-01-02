"""Product archives exercise Git export rules and the real source upgrade adapter."""
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from src.application import service_upgrade

ROOT = Path(__file__).resolve().parents[1]
PRODUCT_FILES = {
    "om", "SKILL.md", "VERSION", "LICENSE", "README.md", "CHANGELOG.md",
    "CONFIGS.md", "CONFIGURATION_GUIDE.md", "DEPLOY.md", "RUNBOOK.md", "SECURITY.md",
    "pyproject.toml", "requirements.txt", "constraints.txt",
    "src/application/example.py", "domain/domain/example.py",
    "configs/system.json", "configs/examples/config.yaml.example",
    "contracts/portfolio-management/v1.openapi.json",
    "deploy/logrotate/options-monitor.conf.in", "services/systemd/example.service",
    "requirements/runtime.txt", "requirements/server.txt", "requirements/feishu.txt", "requirements/longbridge.txt",
    "constraints/runtime.txt", "constraints/server.txt",
    "src/adapters/feishu/__init__.py",
    "docs/INSTALL.md", "docs/TOOL_REFERENCE.md", "docs/future_user_guide.md",
    "docs/DECISION_HISTORY.md", "docs/DECISION_HISTORY_PRD.md",
    "docs/architecture/data-storage-runtime-source-inventory.v1.json",
    "scripts/install.sh", "scripts/python_runtime.sh",
    "scripts/auto_close_schedule.sh", "scripts/release_check.py",
    "scripts/om_root_upgrade.py",
}
DEVELOPER_FILES = {
    ".gitattributes", ".gitignore", ".github/workflows/future.yml", ".githooks/pre-commit",
    ".devflow/scope.md", ".agents/skills/private/SKILL.md", "AGENTS.md", "CLAUDE.md",
    "Makefile", "LESSONS.md", "future_developer_tool.py", "future_tools/example.py",
    "reports/example.json", "agent-runtime/example.py", ".tick-tools/example.py",
    "memory/decisions/example.md", "codex/example.md", "release/coverage/example.json",
    "tests/test_example.py",
    "src/nested/AGENTS.md", "src/CLAUDE.md", "src/.agents/skills/example.md",
    "src/__pycache__/example.pyc", "requirements/dev.txt", "constraints/dev.txt",
    "scripts/release_acceptance.py", "scripts/release_environment.py", "scripts/release_preflight.sh",
    "scripts/build_runtime_bundle.py", "scripts/future_developer_tool.py", "scripts/nested/install.sh",
    "docs/AGENT_WIKI.md", "docs/CODE_HEALTH_REVIEW.md", "docs/CODE_ENTROPY_REVIEW.md",
    "docs/RELEASE_PROCESS.md", "docs/GUARDRAILS.md", "docs/DEPENDENCY_GRAPH.md",
    "docs/dependency_graph.mmd", "docs/reviews/example.md", "docs/reviews/nested/example.md",
    "docs/plans/example.md", "docs/gateflow/example/state.json",
}


def source_fixture(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    for name in PRODUCT_FILES | DEVELOPER_FILES:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture\n")
    shutil.copyfile(ROOT / ".gitattributes", source / ".gitattributes")
    (source / "VERSION").write_text("1.2.3\n")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    tree = subprocess.check_output(["git", "-C", str(source), "write-tree"], text=True).strip()
    return source, tree


def file_inventory(root):
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_source_archive_exports_only_product_files(tmp_path):
    source, tree = source_fixture(tmp_path)
    payload = subprocess.check_output(["git", "-C", str(source), "archive", "--format=tar", tree])
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        assert {member.name for member in archive if member.isfile()} == PRODUCT_FILES


def test_git_cache_upgrade_materializes_only_product_files(tmp_path):
    source, tree = source_fixture(tmp_path)
    tag = "v1.2.3"
    subprocess.run(["git", "-C", str(source), "update-ref", f"refs/tags/{tag}", tree], check=True)
    target = tmp_path / "releases" / tag
    cache = tmp_path / "cache"
    operations = []
    calls = []

    def local_commands(command, **kwargs):
        calls.append(command)
        if command[:2] == ["git", "clone"]:
            assert command[2:6] == ["--mirror", "--origin", "origin", str(source)]
        elif command[0] == "git":
            assert command[1].startswith(f"--git-dir={cache}/") and command[2] == "archive"
            assert command[-1] == tag
        else:
            assert command[:2] == ["tar", "-xf"]
        return subprocess.run(command, **kwargs)

    result = service_upgrade._materialize_release_from_git_cache(
        remote_url=str(source), tag=tag, target_dir=target, cache_root=cache,
        run_cmd=local_commands, operations=operations,
    )
    assert result["method"] == "git_cache_archive" and result["cache_initialized"] is True
    assert len(calls) == 3
    assert file_inventory(target) == PRODUCT_FILES


@pytest.fixture(scope="module")
def extracted_product(tmp_path_factory):
    root = tmp_path_factory.mktemp("om-source-archive")
    archive = root / "source.tar.gz"
    # Snapshot current product sources in disposable Git objects/index, preserving the real index.
    objects = root / "objects"
    objects.mkdir()
    source_objects = subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-path", "objects"],
        text=True,
    ).strip()
    env = {**os.environ, "GIT_INDEX_FILE": str(root / "index"),
           "GIT_OBJECT_DIRECTORY": str(objects), "GIT_ALTERNATE_OBJECT_DIRECTORIES": source_objects}
    subprocess.run(["git", "-C", str(ROOT), "read-tree", "HEAD"], env=env, check=True)
    subprocess.run(["git", "-C", str(ROOT), "add", "--update"], env=env, check=True)
    # Like dirty runtime-build QA, include new product inputs. Git archive's
    # export-ignore contract also applies to every parent directory.
    untracked = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "--others", "--exclude-standard", "-z"], env=env,
    ).decode().split("\0")
    paths = {path for name in untracked if name for path in (Path(name), *Path(name).parents)}
    paths.discard(Path("."))
    attributes = subprocess.check_output(
        ["git", "-C", str(ROOT), "check-attr", "--cached", "-z", "--stdin", "export-ignore"],
        env=env, input=("\0".join(sorted(path.as_posix() for path in paths)) + "\0").encode() if paths else b"",
    ).decode().split("\0")
    export_ignored = {attributes[i] for i in range(0, len(attributes) - 1, 3)
                      if attributes[i + 2] == "set"}
    additions = [name for name in untracked if name and not any(
        path.as_posix() in export_ignored for path in (Path(name), *Path(name).parents)
    )]
    if additions:
        subprocess.run(["git", "-C", str(ROOT), "add", "--", *additions], env=env, check=True)
    tree = subprocess.check_output(["git", "-C", str(ROOT), "write-tree"], env=env, text=True).strip()
    subprocess.run([
        "git", "-C", str(ROOT), "archive", "--format=tar.gz", "--output", str(archive), tree,
    ], env=env, check=True)
    extracted = root / "extracted"
    extracted.mkdir()
    with tarfile.open(archive) as source:
        source.extractall(extracted, filter="data")
    return extracted


def test_extracted_product_dependency_inputs_are_complete(extracted_product):
    root = extracted_product
    for manifest in [root / "requirements.txt", root / "constraints.txt",
                     *root.glob("requirements/*.txt"), *root.glob("constraints/*.txt")]:
        for row in manifest.read_text().splitlines():
            if row.startswith(("-r ", "-c ")):
                assert (manifest.parent / row[3:].strip()).is_file(), (manifest, row)
    from src.application.plugin_runtime import PLUGINS, builtin_plugin_available, external_plugin_ids

    assert external_plugin_ids() == ()
    assert not (root / "plugins").exists()
    for plugin_id in PLUGINS:
        assert builtin_plugin_available(plugin_id, repo_root=root), plugin_id
    assert (root / "requirements/feishu.txt").is_file()
    assert (root / "docs/architecture/data-storage-runtime-source-inventory.v1.json").is_file()
    assert not any(name in file_inventory(root) for name in DEVELOPER_FILES)
    for directory in ("reports", "agent-runtime", ".tick-tools", ".devflow",
                      "docs/gateflow", "docs/reviews", "docs/plans"):
        assert not (root / directory).exists(), directory


def local_document_link_issues(root):
    issues = []
    for document in sorted(root.rglob("*.md")):
        for href in re.findall(r"\]\(([^)#]+\.md)(?:#[^)]*)?\)", document.read_text()):
            if "://" not in href and not (document.parent / href).is_file():
                issues.append((document.relative_to(root).as_posix(), href))
    return issues


def test_extracted_product_document_entrypoints_keep_local_links_resolvable(extracted_product):
    assert (extracted_product / "docs/DECISION_HISTORY.md").is_file()
    assert (extracted_product / "docs/DECISION_HISTORY_PRD.md").is_file()
    assert local_document_link_issues(extracted_product) == []


DEV_ONLY_ANALYSIS_TOOLS = {"coverage", "radon", "vulture"}
DEV_ONLY_PROPERTY_TEST_PACKAGES = {"hypothesis", "sortedcontainers"}


def test_dev_only_entropy_tools_stay_out_of_runtime_inputs():
    runtime_inputs = ["requirements.txt", "constraints.txt"]
    runtime_inputs += [
        path.relative_to(ROOT).as_posix()
        for directory in ("requirements", "constraints")
        for path in sorted((ROOT / directory).glob("*.txt"))
        if path.name != "dev.txt"
    ]
    for relative in runtime_inputs:
        text = (ROOT / relative).read_text().lower()
        assert not any(tool in text for tool in DEV_ONLY_ANALYSIS_TOOLS), relative
    dev_lines = {line.strip().split("==")[0] for line in (ROOT / "requirements/dev.txt").read_text().splitlines()}
    assert DEV_ONLY_ANALYSIS_TOOLS <= dev_lines


def test_dev_only_property_test_packages_stay_out_of_runtime_and_release_archive(extracted_product):
    runtime_inputs = ["requirements.txt", "constraints.txt", "pyproject.toml"]
    runtime_inputs += [
        path.relative_to(ROOT).as_posix()
        for directory in ("requirements", "constraints")
        for path in sorted((ROOT / directory).glob("*.txt"))
        if path.name != "dev.txt"
    ]
    for relative in runtime_inputs:
        text = (ROOT / relative).read_text().lower()
        assert not any(pkg in text for pkg in DEV_ONLY_PROPERTY_TEST_PACKAGES), relative

    dev_req_lines = {
        line.strip().split("==")[0].lower()
        for line in (ROOT / "requirements/dev.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "hypothesis" in dev_req_lines

    exact_pin_re = re.compile(r"^\d+(?:\.\d+)+(?:(?:a|b|rc|\.post|\.dev)\d+)*$")
    dev_constraint_pins: dict[str, list[str]] = {}
    for line in (ROOT / "constraints/dev.txt").read_text().splitlines():
        stripped = line.split("#", 1)[0].strip()
        if "==" in stripped:
            name, version = stripped.split("==", 1)
            version = version.split(";", 1)[0].strip()
            dev_constraint_pins.setdefault(name.strip().lower(), []).append(version)
    for pkg in DEV_ONLY_PROPERTY_TEST_PACKAGES:
        versions = dev_constraint_pins.get(pkg, [])
        assert (
            len(versions) == 1
            and "*" not in versions[0]
            and exact_pin_re.fullmatch(versions[0])
        ), f"{pkg} must be exact-pinned without wildcards in constraints/dev.txt, got {versions!r}"

    # Guard the exported Release source archive as well.
    assert not (extracted_product / "requirements/dev.txt").exists()
    assert not (extracted_product / "constraints/dev.txt").exists()
    assert not (extracted_product / "tests/test_cash_capacity_properties.py").exists()
    assert not (extracted_product / ".hypothesis").exists()
    archived_manifests = [
        extracted_product / "requirements.txt",
        extracted_product / "constraints.txt",
        extracted_product / "pyproject.toml",
        *sorted((extracted_product / "requirements").glob("*.txt")),
        *sorted((extracted_product / "constraints").glob("*.txt")),
    ]
    for manifest in archived_manifests:
        assert manifest.is_file(), manifest
        text = manifest.read_text().lower()
        assert not any(pkg in text for pkg in DEV_ONLY_PROPERTY_TEST_PACKAGES), manifest.relative_to(
            extracted_product
        )


def test_entropy_launchd_templates_are_not_in_the_install_flow():
    installer = (ROOT / "scripts/install.sh").read_text()
    assert "code-entropy" not in installer and "code_entropy" not in installer
    assert (ROOT / "scripts/launchd/com.options-monitor.code-entropy.daily.plist").is_file()
    assert (ROOT / "scripts/launchd/com.options-monitor.code-entropy.weekly.plist").is_file()


def test_extracted_product_runs_public_launchers_and_upgrade_metadata_check(extracted_product, tmp_path):
    root = extracted_product
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
    env.update(OM_PYTHON=sys.executable, HOME=str(tmp_path), PYTHONDONTWRITEBYTECODE="1")
    commands = [
        [str(root / "om"), "--help"],
        [str(root / "om"), "--version", "--json"],
        [str(root / "om"), "--schema"],
        [sys.executable, "-I", str(root / "scripts/release_check.py"),
         "--tag", f"v{(root / 'VERSION').read_text().strip()}"],
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
         "import src.application.bot.host_store; import src.application.bot.runtime", str(root)],
    ]
    assert (root / "SKILL.md").is_file()
    assert not (root / "om-agent").exists()
    for command in commands:
        result = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, (command, result.stdout, result.stderr)
