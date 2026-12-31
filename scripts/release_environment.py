#!/usr/bin/env python3
"""Read-only binding of built-in capabilities and retired distribution guard for the selected checkout."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.plugin_runtime import (
    PLUGINS,
    detect_retired_plugin_distributions,
    expected_plugin_version,
)


def _sources(package: Path) -> dict[str, str]:
    return {
        path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(package.rglob("*.py")) if path.is_file()
    }


def _digest(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _check_plugin(repo: Path, plugin_id: str, item: dict[str, str]) -> dict:
    source = repo / Path(*item["module"].split("."))
    row = {
        "id": plugin_id,
        "delivery": "builtin",
        "distribution": item["distribution"],
        "source_path": str(source),
        "loaded_path": None,
        "version": None,
        "source_digest": None,
        "loaded_digest": None,
        "errors": [],
    }
    errors = row["errors"]
    try:
        expected = expected_plugin_version(plugin_id, repo_root=repo)
        row["expected_version"] = expected
        row["version"] = expected
        spec = importlib.util.find_spec(item["module"])
        locations = list(spec.submodule_search_locations or ()) if spec else []
        if len(locations) != 1:
            errors.append("package must resolve to exactly one directory")
        else:
            loaded = Path(locations[0]).resolve()
            row["loaded_path"] = str(loaded)
            if loaded != source.resolve():
                errors.append("built-in package resolved outside this checkout")
            if not source.is_dir() or not loaded.is_dir():
                errors.append("source or loaded package directory is missing")
            else:
                wanted, actual = _sources(source), _sources(loaded)
                row["source_digest"], row["loaded_digest"] = _digest(wanted), _digest(actual)
                row["source_file_count"] = len(wanted)
                if not wanted:
                    errors.append("source package contains no Python files")
                for label, names in (
                    ("missing", wanted.keys() - actual.keys()),
                    ("unexpected", actual.keys() - wanted.keys()),
                    (
                        "changed",
                        {name for name in wanted.keys() & actual.keys() if wanted[name] != actual[name]},
                    ),
                ):
                    if names:
                        errors.append(f"{label} Python files: {', '.join(sorted(names))}")
    except (OSError, ValueError, ImportError, KeyError) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    row["ok"] = not errors
    if errors:
        row["remediation"] = "Verify this checkout's built-in module and PYTHONPATH."
    return row


def check_environment(repo_root: Path) -> dict:
    repo = Path(repo_root).resolve()
    result = {
        "ok": False,
        "repo_root": str(repo),
        "head": None,
        "python": sys.executable,
        "prefix": sys.prefix,
        "errors": [],
        "retired_distributions": [],
        "plugins": [],
    }
    try:
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if head.returncode or not head.stdout.strip():
            result["errors"].append("Cannot read checkout Git HEAD: " + head.stderr.strip())
        else:
            result["head"] = head.stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["errors"].append(f"Cannot read checkout Git HEAD: {exc}")

    retired = detect_retired_plugin_distributions()
    result["retired_distributions"] = retired
    if retired:
        names = ", ".join(f"{item['distribution']}=={item['version']}" for item in retired)
        result["errors"].append(
            f"Retired external plugin distributions are still installed in this Python environment: {names}. "
            "Uninstall them or recreate .venv from requirements/dev.txt -c constraints/dev.txt."
        )

    result["plugins"] = [_check_plugin(repo, key, item) for key, item in PLUGINS.items()]
    result["ok"] = not result["errors"] and all(row["ok"] for row in result["plugins"])
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    result = check_environment(args.repo_root)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
