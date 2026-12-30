"""Unit and workflow-wiring regressions for .github/ci/verify_uv_install.py."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import subprocess
import tarfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / ".github" / "ci" / "verify_uv_install.py"
SPEC = importlib.util.spec_from_file_location("verify_uv_install", SCRIPT_PATH)
verify_uv_install = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify_uv_install)

PINNED_SETUP_UV = "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951"
EXPECTED_UV_VERSION = "0.14.0"
EXPECTED_LINUX_UV_SHA256 = "5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9"


def test_parse_and_validate_no_install_cli_output_accepts_shlex_quoted_space_paths(tmp_path):
    prefix = tmp_path / "install root with spaces" / "options monitor v2"
    current = prefix / "current"
    runtime = prefix / "runtime"
    stdout = (
        "\nOM v4.6.123 已安装，程序检查通过。\n"
        "下一步：运行 OM（首次配置或继续使用）。\n"
        f"  cd '{current}' && export OM_RUNTIME_ROOT='{runtime}' && ./om\n"
        "任务帮助（切到上述新版目录并设置独立运行根后）：./om help；机器自描述：./om --schema（详见 SKILL.md）；内置 Bot：./om bot --help。\n"
    )
    run_cmd, help_cmds = verify_uv_install.parse_and_validate_no_install_cli_output(
        stdout,
        expected_current=current,
        expected_runtime=runtime,
    )
    assert run_cmd == f"cd '{current}' && export OM_RUNTIME_ROOT='{runtime}' && ./om"
    assert help_cmds == ["./om help", "./om --schema", "./om bot --help"]


@pytest.mark.parametrize("defect", [
    "bare_om_help",
    "bare_om_schema",
    "bare_om_bot",
    "direct_absolute_om",
    "unquoted_space_cd",
    "missing_export",
])
def test_parse_and_validate_no_install_cli_output_rejects_l006_regressions(tmp_path, defect):
    prefix = tmp_path / "space prefix" / "om v2"
    current = prefix / "current"
    runtime = prefix / "runtime"
    run_line = f"  cd '{current}' && export OM_RUNTIME_ROOT='{runtime}' && ./om"
    help_line = "任务帮助：./om help；机器自描述：./om --schema；内置 Bot：./om bot --help。"
    if defect == "bare_om_help":
        help_line = help_line.replace("./om help", "om help")
    elif defect == "bare_om_schema":
        help_line = help_line.replace("./om --schema", "om --schema")
    elif defect == "bare_om_bot":
        help_line = help_line.replace("./om bot --help", "om bot --help")
    elif defect == "direct_absolute_om":
        run_line = f"  '{current / 'om'}'"
    elif defect == "unquoted_space_cd":
        run_line = f"  cd {current} && export OM_RUNTIME_ROOT='{runtime}' && ./om"
    else:
        run_line = f"  cd '{current}' && ./om"

    stdout = f"下一步：运行 OM（首次配置或继续使用）。\n{run_line}\n{help_line}\n"
    with pytest.raises(ValueError):
        verify_uv_install.parse_and_validate_no_install_cli_output(
            stdout,
            expected_current=current,
            expected_runtime=runtime,
        )


def test_working_tree_archive_captures_uncommitted_changes_and_honors_export_ignore(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    shutil.copy2(ROOT / ".gitattributes", repo / ".gitattributes")
    (repo / "VERSION").write_text("1.2.3\n", encoding="utf-8")
    (repo / "README.md").write_text("committed\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_dev_only.py").write_text("# ignored\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )

    # Uncommitted tracked edit + untracked product file + untracked export-ignored file.
    (repo / "README.md").write_text("uncommitted-edit\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "NEW_USER_DOC.md").write_text("untracked-product\n", encoding="utf-8")
    (repo / "tests" / "test_untracked_dev.py").write_text("ignored\n", encoding="utf-8")

    index_before = (repo / ".git" / "index").read_bytes()
    archive_path = tmp_path / "out" / "options-monitor-v1.2.3.tar.gz"
    _, sha = verify_uv_install.build_working_tree_archive(repo, archive_path, tmp_path / "scratch")
    assert len(sha) == 64
    assert (repo / ".git" / "index").read_bytes() == index_before

    with tarfile.open(archive_path, "r:gz") as tar:
        names = {m.name for m in tar.getmembers() if m.isfile()}
        assert "README.md" in names
        assert "docs/NEW_USER_DOC.md" in names
        assert "tests/test_dev_only.py" not in names
        assert "tests/test_untracked_dev.py" not in names
        assert tar.extractfile("README.md").read().decode("utf-8") == "uncommitted-edit\n"


def test_workflows_wire_real_uv_verify_without_breaking_guardrails_topology():
    guardrails = yaml.load((ROOT / ".github/workflows/guardrails.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    reusable = yaml.load((ROOT / ".github/workflows/_release-reusable.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)

    # Existing required guardrails job name and job topology remain unchanged.
    assert set(guardrails["jobs"]) == {"plan", "checks", "regression", "guardrails", "release"}
    assert guardrails["jobs"]["guardrails"]["needs"] == ["plan", "checks", "regression"]

    check_steps = guardrails["jobs"]["checks"]["steps"]
    smoke_idx = next(i for i, s in enumerate(check_steps) if s.get("name") == "Launcher CLI smoke")
    uv_idx = next(i for i, s in enumerate(check_steps) if s.get("name") == "Set up uv")
    verify_idx = next(i for i, s in enumerate(check_steps) if s.get("name") == "Verify real uv isolated install")
    assert smoke_idx < uv_idx < verify_idx
    assert check_steps[uv_idx]["uses"] == PINNED_SETUP_UV
    assert check_steps[uv_idx]["with"]["version"] == EXPECTED_UV_VERSION
    assert check_steps[uv_idx]["with"]["checksum"] == EXPECTED_LINUX_UV_SHA256
    assert check_steps[uv_idx]["with"]["require-checksums"] == "true"
    assert check_steps[uv_idx]["with"]["enable-cache"] == "false"
    assert '.github/ci/verify_uv_install.py' in check_steps[verify_idx]["run"]
    assert '--python "$(command -v python3.12)"' in check_steps[verify_idx]["run"]

    rel_steps = reusable["jobs"]["release"]["steps"]
    plugin_verify_idx = next(i for i, s in enumerate(rel_steps) if s.get("name") == "Verify official plugin publication set")
    rel_uv_idx = next(i for i, s in enumerate(rel_steps) if s.get("name") == "Set up uv")
    rel_verify_idx = next(i for i, s in enumerate(rel_steps) if s.get("name") == "Verify real uv isolated install")
    before_pub_idx = next(i for i, s in enumerate(rel_steps) if s.get("name") == "Require current CodeQL and tag evidence")
    publish_idx = next(i for i, s in enumerate(rel_steps) if s.get("id") == "publish")
    assert plugin_verify_idx < rel_uv_idx < rel_verify_idx < before_pub_idx < publish_idx
    assert rel_steps[rel_uv_idx]["uses"] == PINNED_SETUP_UV
    assert rel_steps[rel_uv_idx]["with"]["version"] == EXPECTED_UV_VERSION
    assert rel_steps[rel_uv_idx]["with"]["checksum"] == EXPECTED_LINUX_UV_SHA256
    assert rel_steps[rel_uv_idx]["with"]["require-checksums"] == "true"
    assert rel_steps[rel_uv_idx]["with"]["enable-cache"] == "false"
    assert '--archive "options-monitor-${{ inputs.tag }}.tar.gz"' in rel_steps[rel_verify_idx]["run"]
    assert '--python "$(command -v python3.12)"' in rel_steps[rel_verify_idx]["run"]
