"""Offline-only draft publication. Never registers a report or a delivery route."""

import ctypes
import os
from pathlib import Path
import shutil
import stat
import sys

from .contracts import (
    canonical_json_bytes as encode,
    canonical_json_sha256,
    format_utc_iso,
    load_strict_json_bytes,
    read_regular_file_bytes_nofollow,
    sha256_bytes,
)
from .offline_budget import Refused, transaction
from .offline_runner import MAX_RESULT, OfflineRunner
from .offline_validation import validate_and_render

FILES = {"snapshot.json", "receipt.json", "result.json", "validation.json", "draft.md"}
MANIFEST = "draft-manifest.json"


def _write(path, raw):
    with path.open("xb") as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(staging, target):
    # Same exclusive rename primitive as archive_stream.publish_batch, but
    # .staging and the final directory have different parents (§7).
    lib = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(staging), os.fsencode(target)
    if sys.platform == "darwin":
        status = lib.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(lib, "renameat2"):
        status = lib.renameat2(-100, src, -100, dst, 1)  # RENAME_NOREPLACE
    else:
        raise Refused("no atomic exclusive rename")
    if status:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    _sync(staging.parent)
    _sync(target.parent)


def _read(path: Path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Refused("expected private regular file")
    return read_regular_file_bytes_nofollow(path, label=path.name, max_bytes=limit)


def _names(path):
    if path.is_symlink() or not path.is_dir():
        raise Refused("invalid directory")
    return {p.name for p in path.iterdir()}


def _fingerprints(files):
    return {name: {"bytes": len(raw), "sha256": sha256_bytes(raw)} for name, raw in files.items()}


class OfflineDrafts(OfflineRunner):
    """Single local writer. Only read() and listed() expose committed results."""

    @property
    def drafts(self):
        return self.root / "reports" / "analysis-drafts"

    def paths(self, key):
        self.row(key[0])
        if any(
            p.is_symlink() for p in (self.root / "output", self.drafts.parent, self.drafts, self.drafts / ".staging")
        ):
            raise Refused("linked draft storage")
        name = f"{key[0]}-{key[1]}"
        return self.root / "output" / name, self.drafts / ".staging" / name, self.drafts / key[0]

    def start(self, run_id):
        # Never inherit or clean a directory predating this launch.
        paths = self.paths((run_id, 1))
        if any(p.exists() or p.is_symlink() for p in paths):
            raise Refused("occupied task directory")
        return super().start(run_id)

    def run_fixture(self, request_id, make_result):
        rid = self.submit(request_id)
        row = self.row(rid)
        key = (rid, row["epoch"])
        if row["state"] == "drafted":
            return self.read(key)
        if row["state"] != "queued":
            raise Refused("no replay")
        key = self.start(rid)
        try:
            output, _, _ = self.paths(key)
            output.mkdir(mode=0o700, parents=True)
            fixture = make_result(rid, self.source(self.current(key, "running")))
            raw = self.exchange(key, fixture)
            _write(output / "result.json", raw)
        except Exception:
            self.fail(key)
            raise
        return self.commit_draft(key)

    def _build(self, key, output, row):
        if _names(output) != {"result.json"}:
            raise Refused("unexpected output")
        raw = _read(output / "result.json", MAX_RESULT)
        digest = sha256_bytes(raw)
        charge = self.budget.get(key)
        if (
            row["wrapper_exit"] != 0
            or row["runtime_exit"] != 0
            or key in self.live
            or key in self.proxies
            or row["cancel_at"] is not None
            or digest != row["result_sha256"]
            or not charge
            or charge["state"] != "settled"
            or charge["versions"] != row["versions_sha256"]
            or charge["proof"] != canonical_json_sha256([*key, "settled", charge["amount"], digest])
        ):
            raise Refused("unverified receipt")
        export = self.source(row)
        draft = validate_and_render(export, key[0], raw)
        identity = dict(
            run_id=key[0],
            epoch=key[1],
            scope=export.snapshot["scope"],
            snapshot_sha256=row["snapshot_sha256"],
            versions_sha256=row["versions_sha256"],
            finished_at=format_utc_iso(self.utc()),
        )
        receipt = dict(
            identity,
            schema_version="om.analysis.receipt.v1",
            kind="weekly",
            wrapper_exit_code=row["wrapper_exit"],
            runtime_exit_code=row["runtime_exit"],
            timed_out=False,
            cancelled=False,
            cgroup_empty=key not in self.live,  # Synthetic group only.
            offline_fixture=True,
            proxy_settled=True,
            result_sha256=digest,
            result_bytes=len(raw),
        )
        validation = dict(
            rule_version="offline.weekly.v1",
            passed=True,
            offline_fixture=True,
            coverage=export.snapshot["rejection_stats"]["coverage"],
            gaps=export.snapshot["gaps"],
            evidence_sha256=charge["proof"],
            draft_sha256=sha256_bytes(draft),
        )
        files = {
            "snapshot.json": encode(dict(snapshot=export.snapshot, facts=export.facts)),
            "result.json": raw,
            "receipt.json": encode(receipt),
            "validation.json": encode(validation),
            "draft.md": draft,
        }
        manifest = dict(
            identity,
            schema_version="om.analysis.draft_manifest.v1",
            draft_only=True,
            offline_fixture=True,
            source_sha256=row["source_ref"],
            files=_fingerprints(files),
        )
        return files, encode(manifest)

    def commit_draft(self, key):
        row = self.row(key[0])
        if row["epoch"] != key[1]:
            raise Refused("stale epoch")
        if row["state"] == "drafted":
            return self.read(key)
        self.tick(key)
        row = self.current(key, "validating")
        try:
            output, stage, target = self.paths(key)
        except Refused:
            self.fail(key)
            raise
        try:
            files, manifest = self._build(key, output, row)
            stage.mkdir(mode=0o700, parents=True)
            for name, raw in files.items():
                _write(stage / name, raw)
            self.source(row)
            _write(stage / MANIFEST, manifest)
            _sync(stage)
            self._verified_files(stage, sha256_bytes(manifest), row)
            shutil.rmtree(output)
            # Persist the expected digest independently before the filesystem commit.
            with transaction(self.db):
                self.current(key, "validating")
                self._move(
                    key,
                    ("validating",),
                    "validating",
                    manifest_sha256=sha256_bytes(manifest),
                    receipt_sha256=sha256_bytes(files["receipt.json"]),
                    evidence=sha256_bytes(manifest),
                )
            with transaction(self.db):
                self.current(key, "validating")
                _publish(stage, target)
                self.current(key, "validating")
                self._move(
                    key,
                    ("validating",),
                    "drafted",
                    manifest_sha256=sha256_bytes(manifest),
                    receipt_sha256=sha256_bytes(files["receipt.json"]),
                    evidence=sha256_bytes(manifest),
                )
        except Exception:
            if self.row(key[0])["state"] == "validating":
                if target.exists() or target.is_symlink() or stage.exists():
                    with transaction(self.db):
                        self._move(key, ("validating",), "interrupted", reason_code="publication_uncertain")
                else:
                    self.fail(key)
            raise
        return self.read(key)

    def _verified_files(self, path, expected, row):
        if _names(path) != FILES | {MANIFEST}:
            raise Refused("file set mismatch")
        raw = _read(path / MANIFEST, 16384)
        if sha256_bytes(raw) != expected:
            raise Refused("manifest changed")
        manifest = load_strict_json_bytes(raw, label=MANIFEST)
        if (
            manifest["draft_only"] is not True
            or manifest["offline_fixture"] is not True
            or manifest["run_id"] != row["run_id"]
            or manifest["epoch"] != row["epoch"]
            or manifest["versions_sha256"] != row["versions_sha256"]
            or manifest["source_sha256"] != row["source_ref"]
            or manifest["scope"] != load_strict_json_bytes(row["scope"].encode(), label="scope")
        ):
            raise Refused("wrong generation")
        files = {name: _read(path / name, manifest["files"][name]["bytes"]) for name in FILES}
        if (
            _fingerprints(files) != manifest["files"]
            or sha256_bytes(files["snapshot.json"]) != row["snapshot_sha256"]
            or sha256_bytes(files["result.json"]) != row["result_sha256"]
            or row["state"] == "drafted"
            and sha256_bytes(files["receipt.json"]) != row["receipt_sha256"]
        ):
            raise Refused("corrupt draft")
        return files

    def read(self, key):
        row = self.row(key[0])
        if row["state"] != "drafted" or key[1] != row["epoch"]:
            raise Refused("not committed")
        self.source(row)
        return self._verified_files(self.paths(key)[2], row["manifest_sha256"], row)

    def listed(self):
        for key in self.db.execute("SELECT run_id,epoch FROM analysis_run WHERE state='drafted'"):
            try:
                self.read(tuple(key))
            except (OSError, ValueError):
                continue
            yield tuple(key)

    def _clean_files(self, key):
        row = self.row(key[0])
        output, stage, target = self.paths(key)
        if row["epoch"] != key[1] or row["state"] == "drafted":
            raise Refused("wrong generation")
        if target.exists() or target.is_symlink():
            if row["state"] != "interrupted" or not row["manifest_sha256"]:
                raise Refused("unconfirmed destination")
            self._verified_files(target, row["manifest_sha256"], row)
            _publish(target, self.drafts / (".uncommitted-" + key[0]))
        for path, allowed in ((stage, FILES | {MANIFEST}), (output, {"result.json"})):
            if path.exists() or path.is_symlink():
                if not _names(path) <= allowed:
                    raise Refused("unrecognized contents")
                shutil.rmtree(path)
