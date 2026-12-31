from __future__ import annotations

import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts import release_environment as check
from src.application.plugin_runtime import PLUGINS


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def builtin_checkout(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    module_name = "om_builtin_env_fixture"
    item = {
        "delivery": "builtin",
        "module": module_name,
        "distribution": "om-builtin-env-fixture",
    }
    source = repo / module_name
    source.mkdir(parents=True)
    (repo / "VERSION").write_text("4.6.125\n", encoding="utf-8")
    (source / "__init__.py").write_text("# same source\n", encoding="utf-8")
    (source / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(repo))
    monkeypatch.setattr(check, "PLUGINS", {"pm": item})
    importlib.invalidate_caches()
    return repo, source, item


def test_builtin_checkout_module_passes(builtin_checkout):
    repo, source, item = builtin_checkout
    row = check._check_plugin(repo, "pm", item)
    assert row["ok"] and row["source_file_count"] == 2
    assert row["loaded_path"] == str(source.resolve())
    assert row["source_digest"] == row["loaded_digest"]
    assert row["version"] == "4.6.125"


@pytest.mark.parametrize("mutation,diagnostic", [
    ("missing_pkg", "package must resolve to exactly one directory"),
    ("foreign", "built-in package resolved outside this checkout"),
    ("empty", "source package contains no Python files"),
])
def test_stale_or_wrong_environment_is_rejected(builtin_checkout, tmp_path, monkeypatch, mutation, diagnostic):
    repo, source, item = builtin_checkout
    if mutation == "missing_pkg":
        shutil.rmtree(source)
    elif mutation == "foreign":
        foreign = tmp_path / "other-checkout" / item["module"]
        shutil.copytree(source, foreign)
        monkeypatch.syspath_prepend(str(foreign.parent))
    elif mutation == "empty":
        for py_file in source.glob("*.py"):
            py_file.unlink()
    importlib.invalidate_caches()
    row = check._check_plugin(repo, "pm", item)
    assert not row["ok"]
    assert diagnostic in " ".join(row["errors"])
    assert row.get("remediation")


def test_check_environment_fails_when_retired_distribution_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        check,
        "detect_retired_plugin_distributions",
        lambda: [{"plugin_id": "pm", "distribution": "om-pm-plugin", "version": "0.1.0"}],
    )
    result = check.check_environment(ROOT)
    assert not result["ok"]
    assert result["retired_distributions"] == [
        {"plugin_id": "pm", "distribution": "om-pm-plugin", "version": "0.1.0"}
    ]
    assert any("om-pm-plugin==0.1.0" in err for err in result["errors"])


def test_all_canonical_projects_follow_supported_source_layout():
    for item in PLUGINS.values():
        assert item.get("delivery") == "builtin"
        package = ROOT / Path(*item["module"].split("."))
        assert (package / "__init__.py").is_file(), package


def test_cli_binds_actual_head_and_selected_python_from_other_cwd(tmp_path):
    proc = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/release_environment.py")],
                          cwd=tmp_path, capture_output=True, text=True, check=False)
    result = json.loads(proc.stdout)
    assert proc.returncode == 0, result
    assert result["ok"] and len(result["head"]) == 40
    assert result["retired_distributions"] == []
    assert result["python"] == sys.executable
    assert result["prefix"] == sys.prefix
    assert {row["id"] for row in result["plugins"]} == set(PLUGINS)
    assert all(row["source_digest"] == row["loaded_digest"] for row in result["plugins"])


def test_cli_failure_is_json_and_nonzero(tmp_path, capsys):
    assert check.main(["--repo-root", str(tmp_path)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert not payload["ok"]
    assert all(not row["ok"] for row in payload["plugins"])
