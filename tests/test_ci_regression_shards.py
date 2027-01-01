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


def _receipts():
    full = sorted(f"tests/test_{i}.py::test_value[{j}]" for i in range(24) for j in range(2))
    return [dict(
        shard=i, count=4, revision="abc", collected=full,
        selected=[n for n in full if manifest.shard_for(n, 4) == i],
        completed=[n for n in full if manifest.shard_for(n, 4) == i],
        exitstatus=0, errors=[],
    ) for i in range(4)]


def test_union_covers_each_collected_case_once_and_preserves_files():
    receipts = _receipts()
    assert manifest.verify(receipts, count=4, revision="abc") == 48
    for receipt in receipts:
        files = [n.split("::")[0] for n in receipt["selected"]]
        assert all(files.count(f) == 2 for f in files)


@pytest.mark.parametrize("damage", [
    "missing_shard", "duplicate_shard", "missing_test", "duplicate_test", "wrong_revision",
    "different_collection", "worker_crash", "failed_test", "wrong_assignment", "empty_collection",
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
    with pytest.raises(ValueError):
        manifest.verify(receipts, count=4, revision="abc")


def _run(tmp_path, shard, count=2, extra=()):
    receipt = tmp_path / f"receipt-{shard}.json"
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


@pytest.mark.parametrize("event,plan,checks,regression,required,success", [
    ("pull_request", "skipped", "success", "success", "true", True),
    ("pull_request", "skipped", "success", "failure", "true", False),
    ("pull_request", "skipped", "success", "cancelled", "true", False),
    ("pull_request", "skipped", "success", "skipped", "true", False),
    ("pull_request", "skipped", "failure", "success", "true", False),
    ("push", "success", "success", "skipped", "false", True),
    ("push", "success", "success", "success", "true", True),
    ("push", "failure", "success", "skipped", "false", False),
    ("push", "skipped", "success", "skipped", "false", False),
    ("push", "success", "success", "skipped", "true", False),
])
def test_actual_required_gate_shell_rejects_failed_or_cancelled_dependencies(
    event, plan, checks, regression, required, success,
):
    import yaml

    workflow = yaml.safe_load((CI.parent / "workflows" / "guardrails.yml").read_text())
    command = workflow["jobs"]["guardrails"]["steps"][0]["run"]
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", command], env={
        **os.environ, "EVENT_NAME": event, "PLAN_RESULT": plan,
        "CHECKS_RESULT": checks, "REGRESSION_RESULT": regression,
        "REGRESSION_REQUIRED": required,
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
        "REGRESSION_REQUIRED": "true",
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
    owner.pytest_testnodedown(SimpleNamespace(workeroutput={"ci_collection": (["a", "b"], ["a"])}), None)
    owner.pytest_testnodedown(SimpleNamespace(workeroutput={"ci_collection": (["a", "b"], ["a"])}), None)
    assert owner.workers == 2
    assert owner.errors == []
    assert owner.collected == ["a", "b"]
    assert owner.selected == ["a"]

    owner.pytest_testnodedown(SimpleNamespace(workeroutput={"ci_collection": (["a", "c"], ["a"])}), None)
    assert owner.workers == 3
    assert owner.errors == ["workers disagree on collection"]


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
