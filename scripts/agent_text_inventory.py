"""Inventory repository-owned agent prose without following external symlinks."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path


def inventory(root: Path) -> dict:
    tracked = set(subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=root,
    ).decode().split("\0")) - {""}
    visible = set(subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=root,
    ).decode().split("\0")) - {""}
    files = []
    links = []
    for name in sorted(tracked | visible):
        path = root / name
        if path.is_symlink():
            links.append({"path": name, "target": str(path.readlink()), "followed": False})
            continue
        if path.suffix.lower() not in {".md", ".mdc", ".markdown"} and path.name != ".cursorrules":
            continue
        if name.startswith("docs/audits/agent-context-"):
            continue  # An audit must not recursively inventory its own output.
        data = path.read_bytes()
        text = data.decode("utf-8")
        units = []
        start = 1
        paragraph = []
        for number, line in enumerate(text.splitlines() + [""], 1):
            if line.strip():
                if not paragraph:
                    start = number
                paragraph.append(line)
            elif paragraph:
                units.append({"line": start, "text": "\n".join(paragraph),
                              "classification": None, "evidence": None})
                paragraph = []
        files.append({"path": name, "tracked": name in tracked, "bytes": len(data),
                      "sha256": hashlib.sha256(data).hexdigest(), "units": units})
    return {"scope": "tracked and unignored repository files; symlinks not followed; audit outputs excluded",
            "files": files, "symlinks": links,
            "total_bytes": sum(item["bytes"] for item in files)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(inventory(args.root), ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
