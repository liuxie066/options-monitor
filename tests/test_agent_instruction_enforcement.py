from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import guardrails_check


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("directory", ["reviews", "plans", "gateflow"])
@pytest.mark.parametrize("staged", [False, True])
@pytest.mark.parametrize("missing_worktree", [False, True])
def test_force_added_process_artifact_is_rejected(
    tmp_path: Path, directory: str, staged: bool, missing_worktree: bool,
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    checker = scripts / "guardrails_check.py"
    shutil.copyfile(ROOT / "scripts/guardrails_check.py", checker)
    (tmp_path / ".gitignore").write_text("docs/reviews/\ndocs/plans/\ndocs/gateflow/\n")
    artifact = tmp_path / "docs" / directory / "new-evidence.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{}")
    subprocess.run(["git", "add", "-f", str(artifact.relative_to(tmp_path))], cwd=tmp_path, check=True)
    if missing_worktree:
        artifact.unlink()
    result = subprocess.run(
        [sys.executable, str(checker), "--check-runtime-config-tracking", *(["--staged"] if staged else [])],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "process artifacts must stay untracked" in result.stdout


def test_existing_review_artifacts_and_ordinary_documents_remain_allowed() -> None:
    paths = [Path(name) for name in (
        "docs/reviews/auto-intake-fixes-20260922/validation.md",
        "docs/reviews/bot-tool-definition-size-20261105.md",
        "docs/reviews/bot-tool-discovery-20261105.json",
        "docs/reviews/bot-tool-discovery-20261105.md",
        "docs/reviews/bot-tool-discovery-20261105.py",
        "docs/reviews/code-review-20260922-203108.md",
        "docs/GUARDRAILS.md", "docs/reviews-guide.md",
    )]
    assert guardrails_check.check_process_artifact_tracking(paths) == []


def test_dependency_graph_is_checked_in_unconditional_fast_ci_job() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/guardrails.yml").read_text())
    job = workflow["jobs"]["checks"]
    assert "if" not in job
    graph_steps = [step for step in job["steps"]
                   if "scripts/generate_dependency_graph.py --check" in step.get("run", "")]
    assert graph_steps
    assert all("if" not in step and not step.get("continue-on-error", False) for step in graph_steps)
