"""Prove that distributed CI executed the complete, identical pytest collection."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

_ARTIFACT_DIR_RE = re.compile(
    r"full-regression-(?P<run_id>[1-9][0-9]*)-(?P<attempt>[1-9][0-9]*)-(?P<shard>0|[1-9][0-9]*)"
)
_POSITIVE_INT_STR_RE = re.compile(r"[1-9][0-9]*")


def _is_exact_int(value: object) -> bool:
    return type(value) is int


def _is_str_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def shard_for(nodeid: str, count: int) -> int:
    # Keep module fixtures and file-level concurrency tests together.
    filename = nodeid.split("::", 1)[0]
    return int.from_bytes(hashlib.sha256(filename.encode()).digest()[:8], "big") % count


def _find_manifest_candidates(artifact_dir: Path) -> list[Path]:
    candidates: list[Path] = []
    for root, dirs, files in os.walk(artifact_dir, followlinks=False):
        root_path = Path(root)
        for name in sorted(dirs):
            path = root_path / name
            if path.is_symlink():
                raise ValueError(f"symlink not allowed in receipt directory: {path}")
            if name == "manifest.json":
                candidates.append(path)
        for name in sorted(files):
            path = root_path / name
            if name == "manifest.json":
                if path.is_symlink():
                    raise ValueError(f"symlink manifest.json not allowed: {path}")
                candidates.append(path)
    return candidates


def load_latest_manifests(
    directory: Path,
    *,
    count: int,
    run_id: str | None = None,
    max_attempt: int | None = None,
) -> list[dict]:
    if not directory.exists() or directory.is_symlink() or not directory.is_dir():
        raise ValueError("receipt directory does not exist")
    if not _is_exact_int(count) or count < 1:
        raise ValueError("invalid shard count")
    if run_id is not None:
        if not isinstance(run_id, str) or _POSITIVE_INT_STR_RE.fullmatch(run_id) is None:
            raise ValueError("invalid run_id")
    if max_attempt is not None:
        if not _is_exact_int(max_attempt) or max_attempt < 1:
            raise ValueError("invalid max_attempt")

    attempts_by_shard: dict[int, dict[int, tuple[str, Path]]] = {}
    seen_run_id: str | None = run_id

    for entry in sorted(directory.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            raise ValueError(f"unexpected entry in receipt directory: {entry.name}")
        match = _ARTIFACT_DIR_RE.fullmatch(entry.name)
        if match is None:
            raise ValueError(f"malformed shard artifact directory: {entry.name}")
        dir_run_id = match.group("run_id")
        attempt = int(match.group("attempt"))
        shard = int(match.group("shard"))
        if seen_run_id is None:
            seen_run_id = dir_run_id
        elif dir_run_id != seen_run_id:
            raise ValueError(f"unexpected or mixed run_id: {dir_run_id}")
        if max_attempt is not None and attempt > max_attempt:
            raise ValueError(f"shard attempt {attempt} exceeds max_attempt {max_attempt}")
        if not (0 <= shard < count):
            raise ValueError(f"shard index out of range: {shard}")
        candidates = _find_manifest_candidates(entry)
        if len(candidates) > 1:
            raise ValueError(f"duplicate manifest.json for shard {shard} attempt {attempt}")
        shard_attempts = attempts_by_shard.setdefault(shard, {})
        if attempt in shard_attempts:
            raise ValueError(f"duplicate shard {shard} attempt {attempt}")
        shard_attempts[attempt] = (dir_run_id, entry)

    if set(attempts_by_shard) != set(range(count)):
        raise ValueError("missing or extra shard manifests")

    selected: list[dict] = []
    for shard in range(count):
        latest_attempt = max(attempts_by_shard[shard])
        dir_run_id, latest_dir = attempts_by_shard[shard][latest_attempt]
        candidates = _find_manifest_candidates(latest_dir)
        if len(candidates) != 1:
            raise ValueError(
                f"missing or duplicate manifest.json in latest attempt {latest_attempt} for shard {shard}"
            )
        manifest_path = candidates[0]
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ValueError(
                f"manifest.json is not a regular file for shard {shard} attempt {latest_attempt}"
            )
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"malformed manifest JSON for shard {shard} attempt {latest_attempt}"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(
                f"manifest must be a JSON object for shard {shard} attempt {latest_attempt}"
            )
        if not _is_exact_int(data.get("shard")) or data["shard"] != shard:
            raise ValueError(
                f"manifest shard mismatch for shard {shard} attempt {latest_attempt}"
            )
        if "run_id" in data:
            raw_run_id = data["run_id"]
            if not isinstance(raw_run_id, str) or raw_run_id != dir_run_id:
                raise ValueError(
                    f"manifest run_id mismatch for shard {shard} attempt {latest_attempt}"
                )
        if "run_attempt" in data:
            raw_attempt = data["run_attempt"]
            valid_int = _is_exact_int(raw_attempt) and raw_attempt == latest_attempt
            valid_str = isinstance(raw_attempt, str) and raw_attempt == str(latest_attempt)
            if not (valid_int or valid_str):
                raise ValueError(
                    f"manifest run_attempt mismatch for shard {shard} attempt {latest_attempt}"
                )
        selected.append(data)
    return selected


def verify(manifests: list[dict], *, count: int, revision: str) -> int:
    if not _is_exact_int(count) or count < 1 or len(manifests) != count:
        raise ValueError("missing or extra shard manifests")
    if not isinstance(revision, str) or not revision:
        raise ValueError("invalid revision")
    for manifest in manifests:
        if not isinstance(manifest, dict):
            raise ValueError("malformed shard manifest")
        if (
            not _is_exact_int(manifest.get("shard"))
            or not _is_exact_int(manifest.get("count"))
            or not _is_exact_int(manifest.get("exitstatus"))
            or not isinstance(manifest.get("revision"), str)
            or not _is_str_list(manifest.get("collected"))
            or not _is_str_list(manifest.get("selected"))
            or not _is_str_list(manifest.get("completed"))
            or not _is_str_list(manifest.get("errors"))
        ):
            raise ValueError("malformed shard manifest")
    if sorted(m["shard"] for m in manifests) != list(range(count)):
        raise ValueError("missing or duplicate shard indices")
    full = manifests[0]["collected"]
    if not full or len(full) != len(set(full)):
        raise ValueError("empty or duplicate full collection")
    completed = []
    for manifest in manifests:
        if manifest["revision"] != revision or manifest["count"] != count:
            raise ValueError("wrong revision or shard count")
        if manifest["exitstatus"] != 0 or manifest["errors"]:
            raise ValueError("failed or incomplete shard")
        if manifest["collected"] != full:
            raise ValueError("shards disagree on full collection")
        expected = sorted(n for n in full if shard_for(n, count) == manifest["shard"])
        if manifest["selected"] != expected or sorted(manifest["completed"]) != expected:
            raise ValueError("missing, duplicate, or unexpected test execution")
        completed.extend(manifest["completed"])
    if sorted(completed) != full:
        raise ValueError("shard union differs from full collection")
    return len(full)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--max-attempt", type=int, default=None)
    args = parser.parse_args()
    manifests = load_latest_manifests(
        args.directory,
        count=args.count,
        run_id=args.run_id,
        max_attempt=args.max_attempt,
    )
    total = verify(manifests, count=args.count, revision=args.revision)
    print(f"Verified {total} collected tests executed exactly once across {args.count} shards")


if __name__ == "__main__":
    main()
