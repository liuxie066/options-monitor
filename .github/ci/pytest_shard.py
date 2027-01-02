"""Opt-in CI file sharding with deterministic LPT packing and fail-closed receipts."""

from __future__ import annotations

import json
import math
import os
import platform
import sys
import time
from pathlib import Path

import pytest

from regression_manifest import (
    ALGORITHM_VERSION,
    DEFAULT_WEIGHTS_PATH,
    VALID_HEAVY_LAYERS,
    assign_shards,
    layers_for_file,
    load_duration_weights,
    weights_fingerprint,
)


class DurationDiagnostics:
    """Controller-only, best-effort metadata; never a coverage receipt.

    Opt in with CI_DURATION_DIAGNOSTICS=1. Offline consumers must also verify
    all eight original receipts, matching run/attempt/revision/config and node
    union. A green gate alone does not establish usable performance evidence.
    """

    def __init__(self):
        self.started = None
        self.finished = None
        self.samples = []
        self.errors = set()

    def capture(self, report):
        # pytest 9 forwards native subtests through this same hook, including
        # xdist deserialization. Their work is already inside the parent's call
        # duration; they are not another node phase. Keep original failure
        # bookkeeping untouched and never discard a duplicate ordinary report.
        # CI pins pytest 9; a local older pytest has no native subtest type.
        if isinstance(report, getattr(pytest, "SubtestReport", ())):
            return
        if report.when not in {"setup", "call", "teardown"}:
            self.errors.add("unknown_phase")
            return
        duration = report.duration
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration < 0):
            self.errors.add("invalid_duration")
            return
        if report.outcome not in {"passed", "failed", "skipped"}:
            self.errors.add("invalid_outcome")
            return
        self.samples.append(dict(nodeid=report.nodeid, phase=report.when,
                                 duration=duration, outcome=report.outcome))

    def write(self, owner, session, path):
        wall = (None if self.started is None or self.finished is None
                else self.finished - self.started)
        if wall is None or not math.isfinite(wall) or wall < 0:
            self.errors.add("invalid_wall_clock")
            wall = None
        phases = {}
        for sample in self.samples:
            node = phases.setdefault(sample["nodeid"], {})
            if sample["phase"] in node:
                self.errors.add("duplicate_phase")
            node[sample["phase"]] = sample["outcome"]
        if set(phases) != set(owner.selected):
            self.errors.add("sample_selection_mismatch")
        for node in phases.values():
            if "setup" not in node or "teardown" not in node:
                self.errors.add("missing_phase")
            if node.get("setup") == "passed" and "call" not in node:
                self.errors.add("missing_call")
            if node.get("setup") in {"skipped", "failed"} and "call" in node:
                self.errors.add("unexpected_call")
        if owner.errors or int(session.exitstatus) != 0:
            self.errors.add("suite_unsuccessful")
        payload = dict(
            schema_version=1, revision=owner.config.getoption("ci_revision"),
            run_id=os.environ.get("GITHUB_RUN_ID", "unknown"),
            run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "unknown"),
            shard=owner.shard, count=owner.count,
            python_version=platform.python_version(),
            runner_os=os.environ.get("RUNNER_OS", "unknown"),
            runner_image={key: os.environ.get(key, "unknown")
                          for key in ("ImageOS", "ImageVersion")},
            xdist_workers=owner.config.getoption("numprocesses", default=0) or 0,
            algorithm_version=ALGORITHM_VERSION, wall_seconds=wall,
            samples=self.samples, complete=not self.errors, errors=sorted(self.errors),
        )
        path.write_text(json.dumps(payload, allow_nan=False) + "\n")


def _diagnostic_warning():
    # Never interpolate exception text, report payloads or environment values.
    try:
        print("WARNING: CI duration diagnostics unusable", file=sys.stderr)
    except Exception:
        pass


def pytest_addoption(parser):
    group = parser.getgroup("ci sharding")
    group.addoption("--ci-shard", type=int)
    group.addoption("--ci-shard-count", type=int, default=8)
    group.addoption("--ci-manifest")
    group.addoption("--ci-revision")
    group.addoption("--ci-weights", default=None)
    group.addoption("--ci-skip-layer", action="append", default=None)


def _validated_skip_layers(raw_layers) -> tuple[str, ...]:
    if not raw_layers:
        return ()
    seen = set()
    for layer in raw_layers:
        if not isinstance(layer, str) or layer not in VALID_HEAVY_LAYERS:
            raise pytest.UsageError(f"unsupported ci skip layer: {layer!r}")
        seen.add(layer)
    return tuple(sorted(seen))


def _load_configured_weights(weights_opt) -> dict[str, float]:
    target = DEFAULT_WEIGHTS_PATH if not weights_opt else Path(weights_opt)
    try:
        return load_duration_weights(target)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def pytest_configure(config):
    shard = config.getoption("ci_shard")
    if shard is None:
        return
    count = config.getoption("ci_shard_count")
    if not 0 <= shard < count:
        raise pytest.UsageError("ci shard must be within shard count")
    if not config.getoption("ci_manifest") or not config.getoption("ci_revision"):
        raise pytest.UsageError("ci manifest and revision are required")
    # A shard is always a partition of automatic full discovery.
    if (config.option.file_or_dir or config.option.keyword or config.option.markexpr
            or config.option.deselect or config.option.ignore or config.option.ignore_glob
            or config.option.collectonly or config.getoption("lf", default=False)):
        raise pytest.UsageError("ci shards require unfiltered automatic discovery")
    skip_layers = _validated_skip_layers(config.getoption("ci_skip_layer", default=None))
    weights = _load_configured_weights(config.getoption("ci_weights", default=None))
    config.pluginmanager.register(
        ShardReceipt(config, shard, count, weights=weights, skip_layers=skip_layers),
        "ci-shard-receipt",
    )


class ShardReceipt:
    def __init__(self, config, shard, count, *, weights=None, skip_layers=()):
        self.config = config
        self.shard = shard
        self.count = count
        if weights is None:
            weights_opt = config.getoption("ci_weights", default=None)
            self.weights = load_duration_weights(
                DEFAULT_WEIGHTS_PATH if not weights_opt else Path(weights_opt)
            )
        else:
            self.weights = dict(weights)
        self.weights_sha256 = weights_fingerprint(self.weights)
        self.skip_layers = tuple(sorted(set(skip_layers)))
        self.collected = None
        self.target = None
        self.skipped = []
        self.selected = []
        self.completed = []
        self.errors = []
        self.collection_errors = []
        self.workers = 0
        self.diagnostics = None
        if not hasattr(config, "workeroutput") and os.environ.get("CI_DURATION_DIAGNOSTICS") == "1":
            try:
                self.diagnostics = DurationDiagnostics()
            except Exception:
                _diagnostic_warning()

    def pytest_sessionstart(self, session):
        if self.diagnostics is not None:
            try:
                self.diagnostics.started = time.monotonic()
            except Exception:
                self.diagnostics.errors.add("clock_failed")
                _diagnostic_warning()

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items):
        self.collected = sorted(item.nodeid for item in items)
        if len(self.collected) != len(set(self.collected)):
            self.collection_errors.append("duplicate collected nodeids")

        target_items = []
        skipped_items = []
        for item in items:
            filename = item.nodeid.split("::", 1)[0]
            allowlisted_layers = layers_for_file(filename)
            marked_layers = frozenset(
                layer for layer in VALID_HEAVY_LAYERS
                if item.get_closest_marker(layer) is not None
            )
            unauthorized = marked_layers - allowlisted_layers
            if unauthorized:
                self.collection_errors.append(
                    f"unauthorized heavy-layer marker {sorted(unauthorized)} on {item.nodeid}"
                )
            missing = allowlisted_layers - marked_layers
            if missing:
                self.collection_errors.append(
                    f"missing heavy-layer marker {sorted(missing)} on {item.nodeid}"
                )
            if (
                allowlisted_layers
                and not missing
                and not unauthorized
                and any(layer in self.skip_layers for layer in allowlisted_layers)
            ):
                skipped_items.append(item)
            else:
                target_items.append(item)

        self.skipped = sorted(item.nodeid for item in skipped_items)
        self.target = sorted(item.nodeid for item in target_items)
        assignment = assign_shards(self.target, self.count, weights=self.weights)

        selected = []
        other = list(skipped_items)
        for item in target_items:
            filename = item.nodeid.split("::", 1)[0]
            if assignment[filename] == self.shard:
                selected.append(item)
            else:
                other.append(item)
        self.selected = sorted(item.nodeid for item in selected)
        if self.collection_errors:
            self.errors.extend(self.collection_errors)
        items[:] = selected
        self.config.hook.pytest_deselected(items=other)

    def pytest_runtest_logreport(self, report):
        if report.when == "teardown":
            self.completed.append(report.nodeid)
        if report.failed:
            self.errors.append(f"{report.nodeid}: {report.when} failed")
        if self.diagnostics is not None:
            try:
                self.diagnostics.capture(report)
            except Exception:
                self.diagnostics.errors.add("capture_failed")
                _diagnostic_warning()

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        self.workers += 1
        workeroutput = getattr(node, "workeroutput", None)
        receipt = workeroutput.get("ci_collection") if isinstance(workeroutput, dict) else None
        if error or not isinstance(receipt, tuple) or len(receipt) != 2:
            self.errors.append("worker failed or omitted collection receipt")
            return
        full, selected = receipt
        if self.collected is None:
            self.collected, self.selected = full, selected
        elif (self.collected, self.selected) != (full, selected):
            self.errors.append("workers disagree on collection")

        if "ci_collection_target" not in workeroutput:
            self.errors.append("worker omitted target collection receipt")
            return
        target_meta = workeroutput.get("ci_collection_target")
        if (
            not isinstance(target_meta, tuple)
            or len(target_meta) != 3
            or not isinstance(target_meta[0], list)
            or not isinstance(target_meta[1], list)
            or not isinstance(target_meta[2], list)
            or not all(isinstance(item, str) for item in target_meta[0])
            or not all(isinstance(item, str) for item in target_meta[1])
            or not all(isinstance(item, str) for item in target_meta[2])
        ):
            self.errors.append("worker reported malformed target receipt")
            return
        target, skipped, col_errors = target_meta
        if self.target is None:
            self.target, self.skipped = target, skipped
        elif (self.target, self.skipped) != (target, skipped):
            self.errors.append("workers disagree on target collection")
        for msg in col_errors:
            if msg not in self.errors:
                self.errors.append(msg)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        if self.diagnostics is not None:
            try:
                self.diagnostics.finished = time.monotonic()
            except Exception:
                self.diagnostics.errors.add("clock_failed")
                _diagnostic_warning()
        if hasattr(self.config, "workeroutput"):
            self.config.workeroutput["ci_collection"] = (self.collected, self.selected)
            self.config.workeroutput["ci_collection_target"] = (
                self.target if self.target is not None else [],
                self.skipped,
                list(self.collection_errors),
            )
            return
        expected_workers = self.config.getoption("numprocesses", default=0) or 0
        if self.workers != expected_workers:
            self.errors.append("missing worker receipts")
        # Under xdist (expected_workers > 0), every worker must report ci_collection_target;
        # never backfill missing target receipts even when skip_layers is empty.
        if expected_workers == 0 and self.target is None and self.collected is not None and not self.skip_layers:
            self.target = list(self.collected)
            self.skipped = []
        if not self.collected or not self.target or sorted(self.completed) != self.selected:
            self.errors.append("collection or execution incomplete")
        if self.errors:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        receipt = dict(
            shard=self.shard, count=self.count,
            revision=self.config.getoption("ci_revision"),
            algorithm_version=ALGORITHM_VERSION,
            weights_sha256=self.weights_sha256,
            skipped_layers=list(self.skip_layers),
            collected=self.collected,
            target=self.target,
            skipped=self.skipped,
            selected=self.selected,
            completed=self.completed,
            errors=self.errors,
            exitstatus=int(session.exitstatus),
        )
        path = Path(self.config.getoption("ci_manifest"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(receipt) + "\n")
        # Keep original manifest failures outside the diagnostic error boundary.
        if self.diagnostics is not None:
            try:
                self.diagnostics.write(self, session, path.with_name("durations.json"))
            except Exception:
                _diagnostic_warning()
