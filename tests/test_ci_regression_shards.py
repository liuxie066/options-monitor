from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


CI = Path(__file__).resolve().parents[1] / ".github" / "ci"
SPEC = importlib.util.spec_from_file_location("regression_manifest", CI / "regression_manifest.py")
manifest = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manifest)


def _receipts(
    *,
    weights: dict[str, float] | None = None,
    skipped_layers: tuple[str, ...] = (),
    full: list[str] | None = None,
    count: int = 4,
):
    resolved_weights = (
        manifest.load_duration_weights() if weights is None else dict(weights)
    )
    weights_sha = manifest.weights_fingerprint(resolved_weights)
    all_nodes = (
        sorted(f"tests/test_{i}.py::test_value[{j}]" for i in range(24) for j in range(2))
        if full is None
        else sorted(full)
    )
    skipped_layers_sorted = sorted(skipped_layers)
    skipped_nodes = sorted(n for n in all_nodes if manifest.file_in_layers(n, skipped_layers_sorted))
    target_nodes = sorted(n for n in all_nodes if not manifest.file_in_layers(n, skipped_layers_sorted))
    assignment = manifest.assign_shards(target_nodes, count, weights=resolved_weights)
    return [dict(
        shard=i, count=count, revision="abc",
        algorithm_version=manifest.ALGORITHM_VERSION,
        weights_sha256=weights_sha,
        skipped_layers=list(skipped_layers_sorted),
        collected=all_nodes,
        target=target_nodes,
        skipped=skipped_nodes,
        selected=[n for n in target_nodes if assignment[n.split("::", 1)[0]] == i],
        completed=[n for n in target_nodes if assignment[n.split("::", 1)[0]] == i],
        exitstatus=0, errors=[],
    ) for i in range(count)]


def test_union_covers_each_collected_case_once_and_preserves_files():
    receipts = _receipts()
    assert manifest.verify(receipts, count=4, revision="abc") == 48
    for receipt in receipts:
        files = [n.split("::")[0] for n in receipt["selected"]]
        assert all(files.count(f) == 2 for f in files)


@pytest.mark.parametrize("damage", [
    "missing_shard", "duplicate_shard", "missing_test", "duplicate_test", "wrong_revision",
    "different_collection", "worker_crash", "failed_test", "wrong_assignment", "empty_collection",
    "wrong_algorithm", "wrong_weights_sha", "unauthorized_skip_layer", "spoofed_skipped_node",
    "tampered_target",
])
def test_union_rejects_incomplete_or_wrong_evidence(damage):
    receipts = copy.deepcopy(_receipts())
    first = receipts[0]
    if damage == "missing_shard":
        receipts.pop()
    elif damage == "duplicate_shard":
        receipts[-1] = first
    elif damage == "missing_test":
        first["completed"].pop()
    elif damage == "duplicate_test":
        first["completed"].append(first["completed"][0])
    elif damage == "wrong_revision":
        first["revision"] = "stale"
    elif damage == "different_collection":
        first["collected"].pop()
    elif damage == "worker_crash":
        first["errors"] = ["worker failed"]
    elif damage == "failed_test":
        first["exitstatus"] = 1
    elif damage == "wrong_assignment":
        first["selected"].pop()
    elif damage == "empty_collection":
        first["collected"] = []
    elif damage == "wrong_algorithm":
        first["algorithm_version"] = "file-hash-v1"
    elif damage == "wrong_weights_sha":
        first["weights_sha256"] = "0" * 64
    elif damage == "unauthorized_skip_layer":
        for receipt in receipts:
            receipt["skipped_layers"] = ["benchmark"]
    elif damage == "spoofed_skipped_node":
        first["skipped"] = [first["selected"][0]]
    elif damage == "tampered_target":
        first["target"] = first["target"][:-1]
    with pytest.raises(ValueError):
        manifest.verify(receipts, count=4, revision="abc")


def _run(tmp_path, shard, count=2, extra=(), *, receipt_dir=None):
    out_dir = tmp_path if receipt_dir is None else Path(receipt_dir)
    receipt = out_dir / f"receipt-{shard}.json"
    env = {**os.environ, "PYTHONPATH": str(CI), "PYTEST_ADDOPTS": ""}
    result = subprocess.run([
        sys.executable, "-m", "pytest", "-q", "-n", "2", "--dist", "loadfile",
        "--max-worker-restart=0", "-p", "pytest_shard",
        "--ci-shard", str(shard), "--ci-shard-count", str(count),
        "--ci-manifest", str(receipt), "--ci-revision", "abc", *extra,
    ], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=45)
    return result, json.loads(receipt.read_text()) if receipt.exists() else None


def test_real_xdist_shards_prove_full_discovery_including_skips(tmp_path):
    for i in range(8):
        (tmp_path / f"test_{i}.py").write_text(
            "import pytest\n"
            "@pytest.mark.parametrize('value', [1, 2])\n"
            "def test_value(value): assert value > 0\n"
            "@pytest.mark.skip(reason='fixture skip')\n"
            "def test_skipped(): pass\n"
        )
    receipts = []
    for shard in range(2):
        result, receipt = _run(tmp_path, shard)
        assert result.returncode == 0, result.stdout + result.stderr
        receipts.append(receipt)
    assert manifest.verify(receipts, count=2, revision="abc") == 24


@pytest.mark.parametrize("source,expect_worker_crash", [
    ("def test_bad(): assert False\n", False),
    ("import pytest\n@pytest.fixture\ndef broken(): raise RuntimeError('setup')\ndef test_bad(broken): pass\n", False),
    ("import os\ndef test_bad(): os._exit(1)\n", True),
    ("def broken syntax\n", False),
])
def test_real_xdist_failure_cannot_produce_successful_receipt(tmp_path, source, expect_worker_crash):
    (tmp_path / "test_bad.py").write_text(source)
    result, receipt = _run(tmp_path, 0, count=1)
    assert result.returncode != 0
    assert receipt is not None
    if expect_worker_crash:
        output = result.stdout + result.stderr
        assert "INTERNALERROR" not in output, output
        assert result.returncode != pytest.ExitCode.INTERNAL_ERROR, output
        assert "worker failed or omitted collection receipt" in receipt["errors"]
    with pytest.raises(ValueError):
        manifest.verify([receipt], count=1, revision="abc")


def test_shard_refuses_filtered_discovery(tmp_path):
    (tmp_path / "test_a.py").write_text("def test_ok(): pass\n")
    result, receipt = _run(tmp_path, 0, count=1, extra=("-k", "ok"))
    assert result.returncode != 0
    assert "unfiltered automatic discovery" in result.stderr
    assert receipt is None


@pytest.mark.parametrize("event,plan,checks,regression,success", [
    ("pull_request", "skipped", "success", "success", True),
    ("pull_request", "skipped", "success", "failure", False),
    ("pull_request", "skipped", "success", "cancelled", False),
    ("pull_request", "skipped", "success", "skipped", False),
    ("pull_request", "skipped", "failure", "success", False),
    ("push", "success", "success", "success", True),
    ("push", "success", "success", "skipped", False),
    ("push", "success", "success", "failure", False),
    ("push", "success", "success", "cancelled", False),
    ("push", "failure", "success", "skipped", False),
    ("push", "skipped", "success", "skipped", False),
    ("workflow_call", "success", "success", "success", True),
    ("workflow_call", "success", "success", "skipped", False),
    ("workflow_call", "failure", "success", "skipped", False),
])
def test_actual_required_gate_shell_rejects_failed_or_cancelled_dependencies(
    event, plan, checks, regression, success,
):
    import yaml

    workflow = yaml.safe_load((CI.parent / "workflows" / "guardrails.yml").read_text())
    command = workflow["jobs"]["guardrails"]["steps"][0]["run"]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", command], env={
        **os.environ, "EVENT_NAME": event, "PLAN_RESULT": plan,
        "CHECKS_RESULT": checks, "REGRESSION_RESULT": regression,
    }, capture_output=True, text=True, timeout=5)
    assert (result.returncode == 0) is success


def test_actual_required_gate_shell_succeeds_for_release_without_retired_bundle_output():
    import yaml

    workflow = yaml.safe_load((CI.parent / "workflows" / "guardrails.yml").read_text())
    step = workflow["jobs"]["guardrails"]["steps"][0]
    assert "HAS_RELEASE_BUNDLES" not in step.get("env", {})
    assert "HAS_RELEASE_BUNDLES" not in step["run"]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], env={
        **os.environ, "EVENT_NAME": "push", "PLAN_RESULT": "success",
        "CHECKS_RESULT": "success", "REGRESSION_RESULT": "success",
    }, capture_output=True, text=True, timeout=5)
    assert result.returncode == 0, result.stderr


def _plugin():
    # Plugin imports its existing manifest owner by module name.
    sys.modules.setdefault("regression_manifest", manifest)
    spec = importlib.util.spec_from_file_location("pytest_shard", CI / "pytest_shard.py")
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    return plugin


@pytest.mark.parametrize("node_attrs,error", [
    pytest.param({}, "worker crashed", id="missing_workeroutput_error_true"),
    pytest.param({}, None, id="missing_workeroutput_error_false"),
    pytest.param({"workeroutput": None}, None, id="workeroutput_none"),
    pytest.param({"workeroutput": ["not-a-dict"]}, None, id="workeroutput_non_dict"),
    pytest.param({"workeroutput": {}}, None, id="ci_collection_missing"),
    pytest.param({"workeroutput": {"ci_collection": [["a"], ["a"]]}}, None, id="ci_collection_non_tuple"),
    pytest.param({"workeroutput": {"ci_collection": (["a"],)}}, None, id="ci_collection_wrong_len_1"),
    pytest.param({"workeroutput": {"ci_collection": (["a"], ["a"], "x")}}, None, id="ci_collection_wrong_len_3"),
    pytest.param({"workeroutput": {"ci_collection": (["a"], ["a"])}}, "worker crashed", id="error_true_even_valid"),
])
def test_pytest_testnodedown_rejects_missing_malformed_or_errored_receipt(node_attrs, error):
    from types import SimpleNamespace

    owner = _plugin().ShardReceipt(SimpleNamespace(getoption=lambda key, default=None: default), 0, 1)
    owner.pytest_testnodedown(SimpleNamespace(**node_attrs), error)
    assert owner.workers == 1
    assert owner.errors == ["worker failed or omitted collection receipt"]
    assert owner.collected is None
    assert owner.selected == []


def test_pytest_testnodedown_preserves_normal_and_disagreement_paths():
    from types import SimpleNamespace

    owner = _plugin().ShardReceipt(SimpleNamespace(getoption=lambda key, default=None: default), 0, 1)
    valid_payload = {
        "ci_collection": (["a", "b"], ["a"]),
        "ci_collection_target": (["a", "b"], [], []),
    }
    owner.pytest_testnodedown(SimpleNamespace(workeroutput=valid_payload), None)
    owner.pytest_testnodedown(SimpleNamespace(workeroutput=valid_payload), None)
    assert owner.workers == 2
    assert owner.errors == []
    assert owner.collected == ["a", "b"]
    assert owner.target == ["a", "b"]
    assert owner.skipped == []
    assert owner.selected == ["a"]

    owner.pytest_testnodedown(
        SimpleNamespace(
            workeroutput={
                "ci_collection": (["a", "c"], ["a"]),
                "ci_collection_target": (["a", "c"], [], []),
            },
        ),
        None,
    )
    assert owner.workers == 3
    assert "workers disagree on collection" in owner.errors
    assert "workers disagree on target collection" in owner.errors


@pytest.mark.parametrize("skip_layers", [(), ("benchmark",)])
@pytest.mark.parametrize("omission_mode", ["all_missing", "single_missing"])
def test_pytest_testnodedown_requires_ci_collection_target_for_every_xdist_worker(
    tmp_path, skip_layers, omission_mode,
):
    from types import SimpleNamespace

    manifest_path = tmp_path / "manifest.json"
    options = dict(ci_revision="abc", ci_manifest=str(manifest_path), numprocesses=2)
    config = SimpleNamespace(getoption=lambda key, default=None: options.get(key, default))
    owner = _plugin().ShardReceipt(config, 0, 1, skip_layers=skip_layers)

    valid_output = {
        "ci_collection": (["tests/test_a.py::test_1"], ["tests/test_a.py::test_1"]),
        "ci_collection_target": (["tests/test_a.py::test_1"], [], []),
    }
    missing_target_output = {
        "ci_collection": (["tests/test_a.py::test_1"], ["tests/test_a.py::test_1"]),
    }

    if omission_mode == "all_missing":
        owner.pytest_testnodedown(SimpleNamespace(workeroutput=missing_target_output), None)
        owner.pytest_testnodedown(SimpleNamespace(workeroutput=missing_target_output), None)
    else:
        owner.pytest_testnodedown(SimpleNamespace(workeroutput=valid_output), None)
        owner.pytest_testnodedown(SimpleNamespace(workeroutput=missing_target_output), None)

    owner.completed = ["tests/test_a.py::test_1"]
    session = SimpleNamespace(exitstatus=0)
    owner.pytest_sessionfinish(session, 0)

    assert session.exitstatus == pytest.ExitCode.TESTS_FAILED
    receipt = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert "worker omitted target collection receipt" in receipt["errors"]
    if omission_mode == "all_missing":
        assert receipt["target"] is None
    with pytest.raises(ValueError):
        manifest.verify([receipt], count=1, revision="abc", expected_skipped_layers=skip_layers)


@pytest.mark.parametrize("bad_target", [
    None,
    ["not-a-tuple"],
    (["a"], []),
    (["a"], [], [], "extra"),
    ("not-a-list", [], []),
    (["a"], [123], []),
    (["a"], [], [123]),
])
def test_pytest_testnodedown_rejects_malformed_ci_collection_target(bad_target):
    from types import SimpleNamespace

    owner = _plugin().ShardReceipt(SimpleNamespace(getoption=lambda key, default=None: default), 0, 1)
    owner.pytest_testnodedown(
        SimpleNamespace(
            workeroutput={
                "ci_collection": (["a"], ["a"]),
                "ci_collection_target": bad_target,
            },
        ),
        None,
    )
    assert owner.errors == ["worker reported malformed target receipt"]
    assert owner.target is None


def _diagnostic_receipt(tmp_path, monkeypatch, enabled=True, worker=False):
    from types import SimpleNamespace

    monkeypatch.setenv("CI_DURATION_DIAGNOSTICS", "1" if enabled else "0")
    options = dict(ci_revision="abc", ci_manifest=str(tmp_path / "manifest.json"), numprocesses=0)
    config = SimpleNamespace(getoption=lambda key, default=None: options.get(key, default))
    if worker:
        config.workeroutput = {}
    plugin = _plugin()
    owner = plugin.ShardReceipt(config, 0, 1)
    owner.collected = owner.selected = ["test_synthetic.py::test_ok"]
    session = SimpleNamespace(exitstatus=0)
    owner.pytest_sessionstart(session)
    return plugin, owner, session


def _report(owner, phase, outcome="passed", duration=0.01):
    from types import SimpleNamespace

    owner.pytest_runtest_logreport(SimpleNamespace(
        nodeid="test_synthetic.py::test_ok", when=phase, outcome=outcome,
        duration=duration, failed=outcome == "failed",
    ))


@pytest.mark.parametrize("setup", ["passed", "skipped", "failed"])
def test_diagnostics_never_change_original_manifest(tmp_path, monkeypatch, setup):
    originals = []
    for enabled in (False, True):
        root = tmp_path / str(enabled)
        _, owner, session = _diagnostic_receipt(root, monkeypatch, enabled)
        _report(owner, "setup", setup)
        if setup == "passed":
            _report(owner, "call")
        _report(owner, "teardown")
        owner.pytest_sessionfinish(session, session.exitstatus)
        originals.append(json.loads((root / "manifest.json").read_text()))
        if enabled:
            diagnostic = json.loads((root / "durations.json").read_text())
            assert diagnostic["complete"] is (setup != "failed")
            assert [s["phase"] for s in diagnostic["samples"]] == (
                ["setup", "call", "teardown"] if setup == "passed" else ["setup", "teardown"]
            )
            assert diagnostic["wall_seconds"] >= 0
        else:
            assert not (root / "durations.json").exists()
    assert originals[0] == originals[1]


@pytest.mark.parametrize("damage,code", [
    ("nan", "invalid_duration"), ("negative", "invalid_duration"),
    ("duplicate", "duplicate_phase"), ("unknown", "unknown_phase"),
    ("crash", "missing_phase"), ("cancel", "suite_unsuccessful"),
])
def test_duration_bad_samples_are_explicitly_unusable(tmp_path, monkeypatch, damage, code):
    _, owner, session = _diagnostic_receipt(tmp_path, monkeypatch)
    _report(owner, "setup")
    _report(owner, "call", duration=float("nan") if damage == "nan" else -1 if damage == "negative" else 1)
    if damage != "crash":
        _report(owner, "teardown")
    if damage == "duplicate":
        _report(owner, "call")
    if damage == "unknown":
        _report(owner, "surprise")
    if damage == "cancel":
        session.exitstatus = 2
    owner.pytest_sessionfinish(session, session.exitstatus)
    diagnostic = json.loads((tmp_path / "durations.json").read_text())
    assert not diagnostic["complete"]
    assert code in diagnostic["errors"]
    assert session.exitstatus == (1 if damage == "crash" else 2 if damage == "cancel" else 0)


def test_diagnostics_errors_cannot_hide_original_failure_or_leak_payload(tmp_path, monkeypatch, capsys):
    plugin, owner, session = _diagnostic_receipt(tmp_path, monkeypatch)
    monkeypatch.setenv("PRIVATE_SECRET", "must-not-appear")
    _report(owner, "setup")
    _report(owner, "call", "failed")
    _report(owner, "teardown")
    original_write = Path.write_text

    def fail_diagnostic(path, content, *args, **kwargs):
        if path.name == "durations.json":
            raise OSError("must-not-appear")
        return original_write(path, content, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_diagnostic)
    owner.pytest_sessionfinish(session, 1)
    assert session.exitstatus == 1
    assert json.loads((tmp_path / "manifest.json").read_text())["exitstatus"] == 1
    assert capsys.readouterr().err == "WARNING: CI duration diagnostics unusable\n"
    assert not (tmp_path / "durations.json").exists()
    # Original receipt failure is still fatal, never swallowed as telemetry.
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("manifest")))
    with pytest.raises(OSError, match="manifest"):
        owner.pytest_sessionfinish(session, 1)


def test_worker_never_captures_diagnostics(tmp_path, monkeypatch):
    _, owner, session = _diagnostic_receipt(tmp_path, monkeypatch, worker=True)
    assert owner.diagnostics is None
    owner.pytest_sessionfinish(session, 0)
    assert "ci_collection" in owner.config.workeroutput
    assert not list(tmp_path.iterdir())


def test_diagnostics_schema_is_metadata_only(tmp_path, monkeypatch):
    _, owner, session = _diagnostic_receipt(tmp_path, monkeypatch)
    monkeypatch.setenv("PRIVATE_SECRET", "must-not-appear")
    for phase in ("setup", "call", "teardown"):
        _report(owner, phase)
    owner.pytest_sessionfinish(session, 0)
    raw = (tmp_path / "durations.json").read_text()
    payload = json.loads(raw)
    assert "must-not-appear" not in raw
    assert set(payload) == {"schema_version", "revision", "run_id", "run_attempt", "shard", "count",
                            "python_version", "runner_os", "runner_image", "xdist_workers",
                            "algorithm_version", "wall_seconds", "samples", "complete", "errors"}
    assert all(set(s) == {"nodeid", "phase", "duration", "outcome"} for s in payload["samples"])


def test_diagnostic_upload_is_separate_nonblocking_and_not_in_coverage_download():
    import yaml

    workflow = yaml.safe_load((CI.parent / "workflows" / "guardrails.yml").read_text())
    steps = workflow["jobs"]["regression"]["steps"]
    diagnostic = next(s for s in steps if s["name"] == "Preserve phase duration diagnostics")
    original = next(s for s in steps if s["name"] == "Preserve regression diagnostics")
    assert original["uses"] == diagnostic["uses"] == "actions/upload-artifact@v7"
    assert diagnostic["continue-on-error"] is True
    assert diagnostic["if"] == "${{ always() }}"
    assert diagnostic["with"]["if-no-files-found"] == "warn"
    assert diagnostic["with"]["path"] == "${{ runner.temp }}/regression/durations.json"
    assert diagnostic["with"]["name"].startswith("phase-durations-")
    assert "continue-on-error" not in original
    assert original["with"]["if-no-files-found"] == "error"
    assert "durations.json" not in original["with"]["path"]
    downloads = [s for s in workflow["jobs"]["guardrails"]["steps"] if s.get("uses", "").startswith("actions/download-artifact")]
    assert [s["uses"] for s in downloads] == ["actions/download-artifact@v7"]
    assert downloads[0]["with"]["pattern"] == "full-regression-${{ github.run_id }}-*-*"
    assert downloads[0]["with"].get("merge-multiple") is not True
    assert original["with"]["name"] == "full-regression-${{ github.run_id }}-${{ github.run_attempt }}-${{ matrix.shard }}"
    assert original["with"].get("overwrite") is not True
    verify_step = next(
        s for s in workflow["jobs"]["guardrails"]["steps"]
        if s["name"] == "Verify complete regression coverage"
    )
    assert '--run-id "${{ github.run_id }}"' in verify_step["run"]
    assert '--max-attempt "${{ github.run_attempt }}"' in verify_step["run"]


def test_real_xdist_forwards_all_duration_phases_to_controller(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_DURATION_DIAGNOSTICS", "1")
    (tmp_path / "test_phase.py").write_text(
        "import pytest\ndef test_ok(): pass\n"
        "@pytest.mark.skip(reason='synthetic')\ndef test_skip(): pass\n"
    )
    result, receipt = _run(tmp_path, 0, count=1)
    assert result.returncode == 0, result.stdout + result.stderr
    assert manifest.verify([receipt], count=1, revision="abc") == 2
    diagnostic = json.loads((tmp_path / "durations.json").read_text())
    assert diagnostic["complete"] is True
    assert diagnostic["errors"] == []
    assert len(diagnostic["samples"]) == 5
    assert {s["nodeid"] for s in diagnostic["samples"]} == set(receipt["selected"])


def test_capture_exception_is_isolated_and_sanitized(tmp_path, monkeypatch, capsys):
    _, owner, session = _diagnostic_receipt(tmp_path, monkeypatch)
    monkeypatch.setattr(owner.diagnostics, "capture", lambda report: (_ for _ in ()).throw(ValueError("private")))
    for phase in ("setup", "call", "teardown"):
        _report(owner, phase)
    owner.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 0
    payload = json.loads((tmp_path / "durations.json").read_text())
    assert not payload["complete"]
    assert "capture_failed" in payload["errors"]
    assert "private" not in capsys.readouterr().err


@pytest.mark.parametrize("fail_subtest", [False, True])
def test_real_xdist_native_unittest_subtests_are_not_duplicate_phases(
    tmp_path, monkeypatch, fail_subtest,
):
    (tmp_path / "test_subtest.py").write_text(
        "import unittest\n"
        "class Synthetic(unittest.TestCase):\n"
        "    def test_values(self):\n"
        "        for value in (1, 2):\n"
        "            with self.subTest(value=value):\n"
        f"                self.assertTrue(value != 2 if {fail_subtest!r} else True)\n"
    )
    originals = []
    for enabled in (False, True):
        monkeypatch.setenv("CI_DURATION_DIAGNOSTICS", "1" if enabled else "0")
        result, receipt = _run(tmp_path, 0, count=1)
        assert (result.returncode != 0) is fail_subtest
        originals.append(receipt)
    assert originals[0] == originals[1]
    diagnostic = json.loads((tmp_path / "durations.json").read_text())
    assert [sample["phase"] for sample in diagnostic["samples"]] == ["setup", "call", "teardown"]
    assert diagnostic["complete"] is (not fail_subtest)
    assert diagnostic["errors"] == (["suite_unsuccessful"] if fail_subtest else [])
    if fail_subtest:
        with pytest.raises(ValueError):
            manifest.verify([receipt], count=1, revision="abc")
    else:
        assert manifest.verify([receipt], count=1, revision="abc") == 1


def test_duration_capture_without_native_pytest_subtest_type(tmp_path, monkeypatch):
    _, owner, session = _diagnostic_receipt(tmp_path, monkeypatch)
    monkeypatch.delattr(pytest, "SubtestReport")
    for phase in ("setup", "call", "teardown"):
        _report(owner, phase)
    owner.pytest_sessionfinish(session, 0)
    diagnostic = json.loads((tmp_path / "durations.json").read_text())
    assert diagnostic["complete"] is True
    assert len(diagnostic["samples"]) == 3


def _write_artifact_manifest(
    root: Path,
    *,
    run_id: str,
    attempt: int | str,
    shard: int | str,
    receipt: dict | None,
    relpath: str = "regression/manifest.json",
) -> Path:
    artifact_dir = root / f"full-regression-{run_id}-{attempt}-{shard}"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    if receipt is not None:
        target = artifact_dir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(receipt) + "\n", encoding="utf-8")
    return artifact_dir


def test_load_latest_manifests_single_attempt_and_cross_attempt_rerun(tmp_path):
    # Normal single-attempt run
    single = tmp_path / "single"
    for receipt in _receipts():
        _write_artifact_manifest(single, run_id="100", attempt=1, shard=receipt["shard"], receipt=receipt)
    loaded = manifest.load_latest_manifests(single, count=4, run_id="100", max_attempt=1)
    assert manifest.verify(loaded, count=4, revision="abc") == 48
    assert manifest.verify(manifest.load_latest_manifests(single, count=4), count=4, revision="abc") == 48

    # gh run rerun --failed: attempt 1 shard 2 failed; attempt 2 reran shard 2 and passed
    rerun = tmp_path / "rerun"
    for receipt in _receipts():
        r1 = copy.deepcopy(receipt)
        if r1["shard"] == 2:
            r1["exitstatus"] = 1
            r1["errors"] = ["tests/test_0.py::test_value[0]: call failed"]
        _write_artifact_manifest(rerun, run_id="100", attempt=1, shard=r1["shard"], receipt=r1)
    _write_artifact_manifest(rerun, run_id="100", attempt=2, shard=2, receipt=_receipts()[2])
    loaded_rerun = manifest.load_latest_manifests(rerun, count=4, run_id="100", max_attempt=2)
    assert manifest.verify(loaded_rerun, count=4, revision="abc") == 48

    # Attempt 1 crashed without manifest.json on shard 1, attempt 2 recovered it
    recovered = tmp_path / "recovered"
    for receipt in _receipts():
        _write_artifact_manifest(
            recovered,
            run_id="100",
            attempt=1,
            shard=receipt["shard"],
            receipt=None if receipt["shard"] == 1 else receipt,
        )
    _write_artifact_manifest(recovered, run_id="100", attempt=2, shard=1, receipt=_receipts()[1])
    loaded_recovered = manifest.load_latest_manifests(recovered, count=4, run_id="100", max_attempt=2)
    assert manifest.verify(loaded_recovered, count=4, revision="abc") == 48

    # Only non-regression job reran (max_attempt=2, all shards still at attempt 1)
    loaded_checks_rerun = manifest.load_latest_manifests(single, count=4, run_id="100", max_attempt=2)
    assert manifest.verify(loaded_checks_rerun, count=4, revision="abc") == 48


@pytest.mark.parametrize("attempt_10_passes", [True, False])
def test_load_latest_manifests_compares_multidigit_attempts_as_integers(tmp_path, attempt_10_passes):
    for receipt in _receipts():
        r2 = copy.deepcopy(receipt)
        if r2["shard"] == 3 and attempt_10_passes:
            r2["exitstatus"] = 1
            r2["errors"] = ["failed at attempt 2"]
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=r2["shard"], receipt=r2)
    r10 = copy.deepcopy(_receipts()[3])
    if not attempt_10_passes:
        r10["exitstatus"] = 1
        r10["errors"] = ["failed at attempt 10"]
    _write_artifact_manifest(tmp_path, run_id="100", attempt=10, shard=3, receipt=r10)

    loaded = manifest.load_latest_manifests(tmp_path, count=4, run_id="100", max_attempt=10)
    if attempt_10_passes:
        assert manifest.verify(loaded, count=4, revision="abc") == 48
    else:
        with pytest.raises(ValueError, match="failed or incomplete shard"):
            manifest.verify(loaded, count=4, revision="abc")


@pytest.mark.parametrize("case", [
    "rerun_still_failed",
    "stale_pass_cannot_mask_new_failure",
    "stale_pass_cannot_mask_missing_latest_manifest",
    "wrong_revision_on_latest",
    "nonempty_errors_on_latest",
    "bool_exitstatus_rejected",
    "missing_shard",
    "extra_out_of_range_shard",
    "duplicate_manifest_same_attempt",
    "dir_shard_mismatch",
    "mixed_run_ids",
    "wrong_run_id",
    "falsy_empty_run_id",
    "falsy_zero_max_attempt",
    "attempt_zero",
    "leading_zero_attempt",
    "attempt_exceeds_max",
    "malformed_dir_name",
    "trailing_newline_dir_name",
    "stray_top_level_file",
    "malformed_json",
    "non_dict_json",
    "directory_named_manifest_json",
    "symlink_artifact_dir",
    "symlink_manifest_file",
    "optional_run_id_mismatch",
    "optional_run_id_non_str",
    "optional_run_attempt_mismatch",
    "optional_run_attempt_bool",
])
def test_load_latest_manifests_rejects_malformed_or_stale_evidence(tmp_path, case):
    receipts = _receipts()
    run_id = "100"
    max_attempt = 2

    if case == "rerun_still_failed":
        for r in receipts:
            r1 = copy.deepcopy(r)
            if r1["shard"] == 0:
                r1["exitstatus"] = 1
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r1["shard"], receipt=r1)
        r2 = copy.deepcopy(receipts[0])
        r2["exitstatus"] = 1
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=r2)
    elif case == "stale_pass_cannot_mask_new_failure":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        r2 = copy.deepcopy(receipts[0])
        r2["exitstatus"] = 1
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=r2)
    elif case == "stale_pass_cannot_mask_missing_latest_manifest":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        art = _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=None)
        (art / "full-regression.log").write_text("killed\n", encoding="utf-8")
    elif case == "wrong_revision_on_latest":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        r2 = copy.deepcopy(receipts[0])
        r2["revision"] = "stale-sha"
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=r2)
    elif case == "nonempty_errors_on_latest":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        r2 = copy.deepcopy(receipts[0])
        r2["errors"] = ["worker crashed"]
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=r2)
    elif case == "bool_exitstatus_rejected":
        receipts[0]["exitstatus"] = False
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "missing_shard":
        for r in receipts[:3]:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "extra_out_of_range_shard":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=4, receipt=receipts[0])
    elif case == "duplicate_manifest_same_attempt":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        _write_artifact_manifest(
            tmp_path, run_id="100", attempt=1, shard=0, receipt=receipts[0], relpath="alt/manifest.json",
        )
    elif case == "dir_shard_mismatch":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        wrong = copy.deepcopy(receipts[1])
        _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=0, receipt=wrong)
    elif case == "mixed_run_ids":
        run_id = None
        for r in receipts:
            rid = "101" if r["shard"] == 3 else "100"
            _write_artifact_manifest(tmp_path, run_id=rid, attempt=1, shard=r["shard"], receipt=r)
    elif case == "wrong_run_id":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="200", attempt=1, shard=r["shard"], receipt=r)
    elif case == "falsy_empty_run_id":
        run_id = ""
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "falsy_zero_max_attempt":
        max_attempt = 0
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "attempt_zero":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=0 if r["shard"] == 0 else 1, shard=r["shard"], receipt=r)
    elif case == "leading_zero_attempt":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt="01" if r["shard"] == 0 else 1, shard=r["shard"], receipt=r)
    elif case == "attempt_exceeds_max":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        _write_artifact_manifest(tmp_path, run_id="100", attempt=3, shard=0, receipt=receipts[0])
    elif case == "malformed_dir_name":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        (tmp_path / "unexpected-dir").mkdir()
    elif case == "trailing_newline_dir_name":
        for r in receipts[1:]:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        bad = tmp_path / "full-regression-100-1-0\n"
        bad.mkdir()
        (bad / "manifest.json").write_text(json.dumps(receipts[0]), encoding="utf-8")
    elif case == "stray_top_level_file":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        (tmp_path / "manifest.json").write_text(json.dumps(receipts[0]), encoding="utf-8")
    elif case == "malformed_json":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        (tmp_path / "full-regression-100-1-0" / "regression" / "manifest.json").write_text("{broken", encoding="utf-8")
    elif case == "non_dict_json":
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        (tmp_path / "full-regression-100-1-0" / "regression" / "manifest.json").write_text("[]", encoding="utf-8")
    elif case == "directory_named_manifest_json":
        for r in receipts[1:]:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        art = _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=0, receipt=None)
        (art / "regression" / "manifest.json").mkdir(parents=True)
    elif case == "symlink_artifact_dir":
        outside = tmp_path / "_outside"
        outside.mkdir()
        (outside / "manifest.json").write_text(json.dumps(receipts[0]), encoding="utf-8")
        for r in receipts[1:]:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        receipts_root = tmp_path / "receipts"
        receipts_root.mkdir()
        for child in list(tmp_path.iterdir()):
            if child.name.startswith("full-regression-"):
                child.rename(receipts_root / child.name)
        (receipts_root / "full-regression-100-1-0").symlink_to(outside)
        tmp_path = receipts_root
    elif case == "symlink_manifest_file":
        outside = tmp_path / "_outside.json"
        outside.write_text(json.dumps(receipts[0]), encoding="utf-8")
        receipts_root = tmp_path / "receipts"
        receipts_root.mkdir()
        for r in receipts[1:]:
            _write_artifact_manifest(receipts_root, run_id="100", attempt=1, shard=r["shard"], receipt=r)
        art = _write_artifact_manifest(receipts_root, run_id="100", attempt=1, shard=0, receipt=None)
        (art / "manifest.json").symlink_to(outside)
        tmp_path = receipts_root
    elif case == "optional_run_id_mismatch":
        receipts[0]["run_id"] = "999"
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "optional_run_id_non_str":
        receipts[0]["run_id"] = 100
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "optional_run_attempt_mismatch":
        receipts[0]["run_attempt"] = "2"
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)
    elif case == "optional_run_attempt_bool":
        receipts[0]["run_attempt"] = True
        for r in receipts:
            _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r["shard"], receipt=r)

    with pytest.raises(ValueError):
        loaded = manifest.load_latest_manifests(tmp_path, count=4, run_id=run_id, max_attempt=max_attempt)
        manifest.verify(loaded, count=4, revision="abc")


def test_load_latest_manifests_accepts_matching_optional_run_fields_and_cli_e2e(tmp_path):
    receipts = _receipts()
    receipts[0]["run_id"] = "100"
    receipts[0]["run_attempt"] = 1
    receipts[1]["run_id"] = "100"
    receipts[1]["run_attempt"] = "1"
    for r in receipts:
        r1 = copy.deepcopy(r)
        if r1["shard"] == 3:
            r1["exitstatus"] = 1
            r1["errors"] = ["failed once"]
        _write_artifact_manifest(tmp_path, run_id="100", attempt=1, shard=r1["shard"], receipt=r1)
    r2 = copy.deepcopy(receipts[3])
    r2["run_id"] = "100"
    r2["run_attempt"] = "2"
    _write_artifact_manifest(tmp_path, run_id="100", attempt=2, shard=3, receipt=r2)

    ok = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"), str(tmp_path),
            "--count", "4", "--revision", "abc", "--run-id", "100", "--max-attempt", "2",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "Verified 48 collected tests executed exactly once across 4 shards" in ok.stdout

    bad = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"), str(tmp_path),
            "--count", "4", "--revision", "abc", "--run-id", "999", "--max-attempt", "2",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert bad.returncode != 0
    assert "unexpected or mixed run_id" in bad.stderr


def test_lpt_assign_shards_is_deterministic_balanced_and_uses_mean_for_unknown_files():
    # Known weights mean = (100 + 20) / 2 = 60.0s
    weights = {
        "tests/test_heavy.py": 100.0,
        "tests/test_light.py": 20.0,
    }
    nodeids = [
        "tests/test_heavy.py::test_1",
        "tests/test_heavy.py::test_2",
        "tests/test_unknown_a.py::test_1",
        "tests/test_unknown_b.py::test_1",
        "tests/test_light.py::test_1",
    ]
    forward = manifest.assign_shards(nodeids, 2, weights=weights)
    reversed_order = manifest.assign_shards(list(reversed(nodeids)), 2, weights=weights)
    assert forward == reversed_order
    # LPT order: heavy(100)->s0, unknown_a(60)->s1, unknown_b(60)->s1(load 120), light(20)->s0(load 120)
    assert forward["tests/test_heavy.py"] == 0
    assert forward["tests/test_unknown_a.py"] == 1
    assert forward["tests/test_unknown_b.py"] == 1
    assert forward["tests/test_light.py"] == 0

    # Checked-in weights file must load cleanly and pack real 8-shard suite with tiny spread.
    checked_in = manifest.load_duration_weights()
    assert len(checked_in) >= 800
    real_assignment = manifest.assign_shards([f"{f}::test_x" for f in checked_in], 8, weights=checked_in)
    loads = [0.0] * 8
    for filename, shard in real_assignment.items():
        loads[shard] += checked_in[filename]
    assert max(loads) - min(loads) < 1.0


def test_update_duration_weights_aggregates_zips_and_json_and_rejects_invalid(tmp_path):
    import zipfile

    def _payload(shard: int, *, complete: bool = True, run_id: str = "500", revision: str = "rev1", samples=None):
        return {
            "schema_version": 1,
            "revision": revision,
            "run_id": run_id,
            "run_attempt": "1",
            "shard": shard,
            "count": 2,
            "python_version": "3.12.13",
            "runner_os": "Linux",
            "runner_image": {"ImageOS": "ubuntu24", "ImageVersion": "1"},
            "xdist_workers": 4,
            "algorithm_version": manifest.ALGORITHM_VERSION,
            "wall_seconds": 10.0,
            "samples": samples if samples is not None else [
                {"nodeid": f"tests/test_{shard}.py::test_a", "phase": "setup", "duration": 1.0, "outcome": "passed"},
                {"nodeid": f"tests/test_{shard}.py::test_a", "phase": "call", "duration": 2.0 + shard * 4.0, "outcome": "passed"},
                {"nodeid": f"tests/test_{shard}.py::test_a", "phase": "teardown", "duration": 0.5, "outcome": "passed"},
            ],
            "complete": complete,
            "errors": [] if complete else ["suite_unsuccessful"],
        }

    zip_dir = tmp_path / "zips"
    zip_dir.mkdir()
    for shard in range(2):
        with zipfile.ZipFile(zip_dir / f"phase-durations-{shard}.zip", "w") as zf:
            zf.writestr("durations.json", json.dumps(_payload(shard)))
    out_path = tmp_path / "weights.json"
    proc = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"),
            "--update-weights", str(zip_dir), "--output", str(out_path), "--expected-count", "2",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written == {
        "schema_version": 1,
        "source_run_id": "500",
        "source_revision": "rev1",
        "default_seconds": 5.5,
        "files": {
            "tests/test_0.py": 3.5,
            "tests/test_1.py": 7.5,
        },
    }
    assert manifest.load_duration_weights(out_path) == {"tests/test_0.py": 3.5, "tests/test_1.py": 7.5}

    # Extracted durations.json layout also works.
    json_dir = tmp_path / "jsons"
    for shard in range(2):
        sub = json_dir / f"phase-durations-500-1-{shard}"
        sub.mkdir(parents=True)
        (sub / "durations.json").write_text(json.dumps(_payload(shard)), encoding="utf-8")
    assert manifest.aggregate_duration_weights(json_dir, expected_count=2) == written

    # Incomplete shard rejected.
    bad_incomplete = tmp_path / "bad_incomplete"
    bad_incomplete.mkdir()
    with zipfile.ZipFile(bad_incomplete / "phase-durations-0.zip", "w") as zf:
        zf.writestr("durations.json", json.dumps(_payload(0, complete=False)))
    with zipfile.ZipFile(bad_incomplete / "phase-durations-1.zip", "w") as zf:
        zf.writestr("durations.json", json.dumps(_payload(1, complete=True)))
    with pytest.raises(ValueError, match="incomplete"):
        manifest.aggregate_duration_weights(bad_incomplete)

    # Duplicate (nodeid, phase) across shards rejected.
    bad_dup = tmp_path / "bad_dup"
    bad_dup.mkdir()
    dup_sample = [{"nodeid": "tests/test_0.py::test_a", "phase": "call", "duration": 1.0, "outcome": "passed"}]
    for shard in range(2):
        with zipfile.ZipFile(bad_dup / f"phase-durations-{shard}.zip", "w") as zf:
            zf.writestr("durations.json", json.dumps(_payload(shard, samples=dup_sample)))
    with pytest.raises(ValueError, match="duplicate"):
        manifest.aggregate_duration_weights(bad_dup)


@pytest.mark.parametrize("event_name,release_tag,changed_paths,expected_skipped", [
    ("push", "", ["docs/README.md"], []),
    ("workflow_call", "v4.6.132", ["docs/README.md"], []),
    ("pull_request", "v4.6.132", ["docs/README.md"], []),
    ("pull_request", "", None, []),
    ("pull_request", "", [], []),
    ("pull_request", "", ["unknown_root/new_file.py"], []),
    ("pull_request", "", ["../escape.py"], []),
    ("pull_request", "", ["pyproject.toml"], []),
    ("pull_request", "", [".github/ci/pytest_shard.py"], []),
    ("pull_request", "", [".github/workflows/guardrails.yml"], []),
    ("pull_request", "", ["tests/conftest.py"], []),
    ("pull_request", "", ["requirements/dev.txt"], []),
    ("pull_request", "", ["Makefile"], []),
    ("pull_request", "", ["src/application/bot/runtime.py", "tests/test_bot_conversation_memory.py"], ["benchmark", "historical_upgrade"]),
    ("pull_request", "", ["src/interfaces/cli/specs/accounts_config.py"], ["benchmark", "historical_upgrade"]),
    ("pull_request", "", ["src/application/channels/feishu_notification.py"], ["benchmark", "historical_upgrade"]),
    ("pull_request", "", ["docs/WHEEL_STRATEGY_PRD.md"], ["benchmark", "historical_upgrade"]),
    ("pull_request", "", ["src/application/service_upgrade.py"], []),
    ("pull_request", "", ["src/application/plugin_runtime.py"], []),
    ("pull_request", "", ["src/application/optional_sdk_selection.py"], []),
    ("pull_request", "", ["src/application/service_cleanup.py"], []),
    ("pull_request", "", ["src/application/release_target.py"], []),
    ("pull_request", "", ["src/interfaces/cli/service_ops.py"], ["benchmark"]),
    ("pull_request", "", ["scripts/install.sh"], ["benchmark"]),
    ("pull_request", "", [".github/ci/verify_uv_install.py"], []),
    ("pull_request", "", ["tests/test_v46124_cross_boundary_refusal.py"], ["benchmark"]),
    ("pull_request", "", ["scripts/benchmark_data_storage_projection.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/opening_candidate_snapshot.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/pipeline_watchlist.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/tick_account_execution.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/required_data_blobs.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/ledger/commands.py"], ["historical_upgrade"]),
    ("pull_request", "", ["domain/domain/strategy_core.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/adapters/futu/symbol_fetching.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/tick_execution_benchmark_fixtures.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/daily_brief_preparation_fixtures.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/cash_evidence_helpers.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_required_data_prefetch_inprocess.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_daily_decision_brief_service.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_trade_attribution_meituan.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_daily_decision_brief_repository_v2.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_market_data_provider.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_market_scan_benchmark.py"], ["historical_upgrade"]),
    ("pull_request", "", ["tests/test_research_performance_baseline.py"], ["historical_upgrade"]),
    ("pull_request", "", ["src/application/service_upgrade.py", "scripts/benchmark_market_scan.py"], []),
])
def test_select_regression_layers_fail_closed_and_targeted(
    event_name, release_tag, changed_paths, expected_skipped,
):
    policy = manifest.select_regression_layers(
        event_name=event_name,
        release_tag=release_tag,
        changed_paths=changed_paths,
    )
    assert policy["skipped_layers"] == expected_skipped
    assert sorted(policy["run_layers"] + policy["skipped_layers"]) == list(manifest.VALID_HEAVY_LAYERS)


def test_git_diff_policy_covers_renames_deletions_and_failures(tmp_path):
    assert manifest.parse_git_name_status_z(b"") is None
    assert manifest.parse_git_name_status_z(b"U\x00src/a.py\x00") is None
    assert manifest.parse_git_name_status_z(b"R100\x00src/a.py\x00") is None
    assert manifest.parse_git_name_status_z(
        b"R100\x00src/application/service_upgrade.py\x00src/application/other.py\x00"
    ) == ["src/application/service_upgrade.py", "src/application/other.py"]

    repo = tmp_path / "repo"
    repo.mkdir()

    def _git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    _git("init", "-q", "-b", "main")
    _git("config", "user.email", "ci-test@example.com")
    _git("config", "user.name", "CI Test")
    for rel in (
        "src/application/service_upgrade.py",
        "src/application/release_target.py",
        "src/interfaces/cli/service_ops.py",
        "src/application/bot/runtime.py",
        "scripts/benchmark_market_scan.py",
        "scripts/install.sh",
    ):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {rel}\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "base")
    base_sha = _git("rev-parse", "HEAD")

    # 1) Unrelated PR skips both heavy layers even if `main` later advances with heavy changes.
    _git("checkout", "-q", "-b", "pr-unrelated", base_sha)
    (repo / "src/application/bot/runtime.py").write_text("# updated\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "unrelated")
    unrelated_sha = _git("rev-parse", "HEAD")

    # Advance `main` with a heavy change after the PR branched; pinned base_sha must stay stable.
    _git("checkout", "-q", "main")
    (repo / "scripts/install.sh").write_text("# main advanced\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "advance main")

    policy_unrelated = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=unrelated_sha, base_ref="main", base_sha=base_sha,
    )
    assert policy_unrelated["skipped_layers"] == ["benchmark", "historical_upgrade"]

    # 2) Renaming scripts/install.sh, service_ops.py, or deleting release_target.py MUST trigger historical_upgrade.
    _git("checkout", "-q", "-b", "pr-rename-upgrade", base_sha)
    _git("mv", "scripts/install.sh", "scripts/harmless_helper.sh")
    _git("commit", "-q", "-m", "rename install")
    rename_sha = _git("rev-parse", "HEAD")
    policy_rename = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=rename_sha, base_ref="main", base_sha=base_sha,
    )
    assert "historical_upgrade" in policy_rename["run_layers"]
    assert policy_rename["skipped_layers"] == ["benchmark"]

    _git("checkout", "-q", "-b", "pr-rename-service-ops", base_sha)
    _git("mv", "src/interfaces/cli/service_ops.py", "src/interfaces/cli/harmless_ops.py")
    _git("commit", "-q", "-m", "rename service_ops")
    rename_service_ops_sha = _git("rev-parse", "HEAD")
    policy_rename_service_ops = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=rename_service_ops_sha, base_ref="main", base_sha=base_sha,
    )
    assert "historical_upgrade" in policy_rename_service_ops["run_layers"]
    assert policy_rename_service_ops["skipped_layers"] == ["benchmark"]

    _git("checkout", "-q", "-b", "pr-delete-service-ops", base_sha)
    _git("rm", "-q", "src/interfaces/cli/service_ops.py")
    _git("commit", "-q", "-m", "delete service_ops")
    delete_service_ops_sha = _git("rev-parse", "HEAD")
    policy_delete_service_ops = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=delete_service_ops_sha, base_ref="main", base_sha=base_sha,
    )
    assert "historical_upgrade" in policy_delete_service_ops["run_layers"]
    assert policy_delete_service_ops["skipped_layers"] == ["benchmark"]

    _git("checkout", "-q", "-b", "pr-rename-release-target", base_sha)
    _git("mv", "src/application/release_target.py", "src/application/bot/harmless_target.py")
    _git("commit", "-q", "-m", "rename release_target")
    rename_release_target_sha = _git("rev-parse", "HEAD")
    policy_rename_release_target = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=rename_release_target_sha, base_ref="main", base_sha=base_sha,
    )
    assert "historical_upgrade" in policy_rename_release_target["run_layers"]

    _git("checkout", "-q", "-b", "pr-delete-release-target", base_sha)
    _git("rm", "-q", "src/application/release_target.py")
    _git("commit", "-q", "-m", "delete release_target")
    delete_release_target_sha = _git("rev-parse", "HEAD")
    policy_delete_release_target = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=delete_release_target_sha, base_ref="main", base_sha=base_sha,
    )
    assert "historical_upgrade" in policy_delete_release_target["run_layers"]

    # 3) Deleting a benchmark script MUST still trigger benchmark.
    _git("checkout", "-q", "-b", "pr-delete-bench", base_sha)
    _git("rm", "-q", "scripts/benchmark_market_scan.py")
    _git("commit", "-q", "-m", "delete benchmark")
    delete_sha = _git("rev-parse", "HEAD")
    policy_delete = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=delete_sha, base_ref="main", base_sha=base_sha,
    )
    assert "benchmark" in policy_delete["run_layers"]
    assert policy_delete["skipped_layers"] == ["historical_upgrade"]

    # 4) Missing or unreachable pinned base_sha fails closed to full suite (even when base_ref='main' exists).
    policy_missing_sha = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=unrelated_sha, base_ref="main", base_sha="",
    )
    assert policy_missing_sha["skipped_layers"] == []
    assert policy_missing_sha["reason"] == "diff_unavailable"
    policy_unknown_sha = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="pull_request", revision=unrelated_sha, base_ref="main", base_sha="0" * 40,
    )
    assert policy_unknown_sha["skipped_layers"] == []
    assert policy_unknown_sha["reason"] == "diff_unavailable"

    # 5) Main push / release always forces full suite even on unrelated diff.
    policy_push = manifest.resolve_policy_for_ci(
        repo_root=repo, event_name="push", revision=unrelated_sha, base_ref="main", base_sha=base_sha,
    )
    assert policy_push["skipped_layers"] == []

    # 6) CLI --select-layers and --resolve-policy end-to-end (matching succeeds, tampered skip fails).
    sel_proc = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"),
            "--select-layers", "--event-name", "pull_request",
            "--base-ref", "main", "--base-sha", base_sha,
            "--revision", unrelated_sha, "--repo-root", str(repo), "--format", "layers",
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert sel_proc.returncode == 0, sel_proc.stderr
    assert sel_proc.stdout.splitlines() == ["benchmark", "historical_upgrade"]

    full_nodes = [
        "tests/test_normal_a.py::test_1",
        "tests/test_normal_b.py::test_1",
        "tests/test_market_scan_benchmark.py::test_bench",
        "tests/test_v46124_cross_boundary_refusal.py::test_hist",
    ]
    receipts_dir = tmp_path / "policy-receipts"
    for receipt in _receipts(full=full_nodes, count=2, skipped_layers=("benchmark", "historical_upgrade")):
        receipt["revision"] = unrelated_sha
        _write_artifact_manifest(receipts_dir, run_id="200", attempt=1, shard=receipt["shard"], receipt=receipt)

    verify_ok = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"), str(receipts_dir),
            "--count", "2", "--revision", unrelated_sha,
            "--run-id", "200", "--max-attempt", "1",
            "--resolve-policy", "--event-name", "pull_request",
            "--base-ref", "main", "--base-sha", base_sha, "--repo-root", str(repo),
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert verify_ok.returncode == 0, verify_ok.stdout + verify_ok.stderr
    assert "authorized skipped_layers=benchmark,historical_upgrade" in verify_ok.stdout

    # Same skipped receipts MUST fail under push event (main push requires full suite).
    verify_push_fail = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"), str(receipts_dir),
            "--count", "2", "--revision", unrelated_sha,
            "--run-id", "200", "--max-attempt", "1",
            "--resolve-policy", "--event-name", "push",
            "--base-ref", "main", "--base-sha", base_sha, "--repo-root", str(repo),
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert verify_push_fail.returncode != 0
    assert "skipped_layers" in verify_push_fail.stderr

    # Same skipped receipts MUST fail when PR actually renamed scripts/install.sh.
    rename_dir = tmp_path / "rename-receipts"
    for receipt in _receipts(full=full_nodes, count=2, skipped_layers=("benchmark", "historical_upgrade")):
        receipt["revision"] = rename_sha
        _write_artifact_manifest(rename_dir, run_id="201", attempt=1, shard=receipt["shard"], receipt=receipt)
    verify_rename_fail = subprocess.run(
        [
            sys.executable, str(CI / "regression_manifest.py"), str(rename_dir),
            "--count", "2", "--revision", rename_sha,
            "--run-id", "201", "--max-attempt", "1",
            "--resolve-policy", "--event-name", "pull_request",
            "--base-ref", "main", "--base-sha", base_sha, "--repo-root", str(repo),
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert verify_rename_fail.returncode != 0
    assert "skipped_layers" in verify_rename_fail.stderr


def test_real_xdist_authorized_heavy_layer_skip_and_anti_spoofing(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\n"
        "markers = [\n"
        "    'benchmark: benchmark tests',\n"
        "    'historical_upgrade: historical upgrade tests',\n"
        "]\n",
        encoding="utf-8",
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_normal_a.py").write_text("def test_a(): assert True\n", encoding="utf-8")
    (tests_dir / "test_normal_b.py").write_text("def test_b(): assert True\n", encoding="utf-8")
    (tests_dir / "test_market_scan_benchmark.py").write_text(
        "import pytest\npytestmark = pytest.mark.benchmark\ndef test_bench(): assert True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_v46124_cross_boundary_refusal.py").write_text(
        "import pytest\npytestmark = pytest.mark.historical_upgrade\ndef test_hist(): assert True\n",
        encoding="utf-8",
    )

    # Authorized skip of both heavy layers passes strict verifier when policy agrees.
    receipts = []
    for shard in range(2):
        res, receipt = _run(
            tmp_path, shard, count=2,
            extra=("--ci-skip-layer", "benchmark", "--ci-skip-layer", "historical_upgrade"),
            receipt_dir=tmp_path / "_receipts_authorized",
        )
        assert res.returncode == 0, res.stdout + res.stderr
        receipts.append(receipt)
    assert manifest.verify(
        receipts, count=2, revision="abc",
        expected_skipped_layers=("benchmark", "historical_upgrade"),
    ) == 2
    assert len(receipts[0]["collected"]) == 4
    assert len(receipts[0]["skipped"]) == 2
    assert len(receipts[0]["target"]) == 2

    # Anti-spoofing: verifier requiring full suite or only one skipped layer rejects these receipts.
    with pytest.raises(ValueError, match="skipped_layers"):
        manifest.verify(receipts, count=2, revision="abc", expected_skipped_layers=())
    with pytest.raises(ValueError, match="skipped_layers"):
        manifest.verify(receipts, count=2, revision="abc", expected_skipped_layers=("benchmark",))

    # Unsupported skip layer rejected immediately (isolated output dir prevents stale receipt readback).
    bad_opt, bad_receipt = _run(
        tmp_path, 0, count=1,
        extra=("--ci-skip-layer", "bogus"),
        receipt_dir=tmp_path / "_receipts_bad_opt",
    )
    assert bad_opt.returncode != 0
    assert "unsupported ci skip layer" in bad_opt.stderr
    assert bad_receipt is None

    # Anti-spoofing: normal file trying to smuggle @pytest.mark.benchmark fails shard.
    (tests_dir / "test_normal_a.py").write_text(
        "import pytest\npytestmark = pytest.mark.benchmark\ndef test_a(): assert True\n",
        encoding="utf-8",
    )
    spoof_res, spoof_receipt = _run(
        tmp_path, 0, count=1,
        extra=("--ci-skip-layer", "benchmark"),
        receipt_dir=tmp_path / "_receipts_spoof",
    )
    assert spoof_res.returncode != 0
    assert spoof_receipt is not None
    assert any("unauthorized heavy-layer marker" in err for err in spoof_receipt["errors"])
    with pytest.raises(ValueError):
        manifest.verify([spoof_receipt], count=1, revision="abc", expected_skipped_layers=("benchmark",))

    # Anti-spoofing: allowlisted heavy file missing its marker fails shard.
    (tests_dir / "test_normal_a.py").write_text("def test_a(): assert True\n", encoding="utf-8")
    (tests_dir / "test_market_scan_benchmark.py").write_text("def test_bench(): assert True\n", encoding="utf-8")
    unmarked_res, unmarked_receipt = _run(
        tmp_path, 0, count=1,
        extra=("--ci-skip-layer", "benchmark"),
        receipt_dir=tmp_path / "_receipts_unmarked",
    )
    assert unmarked_res.returncode != 0
    assert unmarked_receipt is not None
    assert any("missing heavy-layer marker" in err for err in unmarked_receipt["errors"])


def test_batch2_markers_pyproject_makefile_and_release_preflight_contracts():
    import ast
    import tomllib

    repo_root = CI.parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    markers = pyproject["tool"]["pytest"]["ini_options"]["markers"]
    marker_names = {entry.split(":", 1)[0].strip() for entry in markers}
    assert {"benchmark", "historical_upgrade"} <= marker_names

    # Verify exact 5 benchmark files + 1 historical_upgrade file match HEAVY_LAYER_FILES and carry pytestmark.
    discovered_bench = {
        p.relative_to(repo_root).as_posix()
        for p in sorted((repo_root / "tests").glob("test_*benchmark*.py"))
    } | {"tests/test_research_performance_baseline.py"}
    assert len(discovered_bench) == 5
    assert discovered_bench == manifest.HEAVY_LAYER_FILES["benchmark"]
    assert manifest.HEAVY_LAYER_FILES["historical_upgrade"] == {"tests/test_v46124_cross_boundary_refusal.py"}

    for layer, files in manifest.HEAVY_LAYER_FILES.items():
        for rel in sorted(files):
            path = repo_root / rel
            assert path.is_file(), rel
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            found = False
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                        if (
                            isinstance(node.value, ast.Attribute)
                            and node.value.attr == layer
                            and isinstance(node.value.value, ast.Attribute)
                            and node.value.value.attr == "mark"
                            and isinstance(node.value.value.value, ast.Name)
                            and node.value.value.value.id == "pytest"
                        ):
                            found = True
            assert found, f"{rel} missing pytestmark = pytest.mark.{layer}"

    makefile = (repo_root / "Makefile").read_text(encoding="utf-8")
    assert 'test-fast:\n\t$(PYTHON) -m pytest -m "not benchmark and not historical_upgrade"' in makefile
    assert "test:\n\t$(PYTHON) -m pytest\n" in makefile

    preflight = (repo_root / "scripts" / "release_preflight.sh").read_text(encoding="utf-8")
    full_line = next(line for line in preflight.splitlines() if 'run_step "full pytest"' in line)
    assert "-m " not in full_line.split("-m pytest", 1)[1]


def test_guardrails_workflow_wires_lpt_weights_dev_shm_and_independent_policy_verification():
    import yaml

    workflow = yaml.safe_load((CI.parent / "workflows" / "guardrails.yml").read_text(encoding="utf-8"))
    assert set(workflow["jobs"]) == {"plan", "checks", "regression", "guardrails", "release"}

    reg_job = workflow["jobs"]["regression"]
    assert reg_job["runs-on"] == "ubuntu-latest"
    reg_step = next(s for s in reg_job["steps"] if s.get("name") == "Full regression")
    assert "--basetemp=/dev/shm/pytest" in reg_step["run"]
    assert "--ci-weights .github/ci/shard_durations.json" in reg_step["run"]
    assert "--select-layers" in reg_step["run"]
    for key in ("EVENT_NAME", "RELEASE_TAG", "PR_BASE_REF", "PR_BASE_SHA"):
        assert key in reg_step["env"]

    gate_steps = workflow["jobs"]["guardrails"]["steps"]
    checkout_step = next(s for s in gate_steps if s.get("name") == "Checkout")
    assert checkout_step["with"]["fetch-depth"] == 0
    verify_step = next(s for s in gate_steps if s.get("name") == "Verify complete regression coverage")
    assert "--weights .github/ci/shard_durations.json" in verify_step["run"]
    assert "--resolve-policy" in verify_step["run"]
    for key in ("EVENT_NAME", "RELEASE_TAG", "PR_BASE_REF", "PR_BASE_SHA"):
        assert key in verify_step["env"]
