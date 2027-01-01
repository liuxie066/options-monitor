from __future__ import annotations

import json
import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
import venv

import pytest

from src.application.prepared_portfolio_context import (
    PreparedPortfolioContextError,
    load_prepared_portfolio_context,
    load_prepared_portfolio_context_receipt,
    prepare_portfolio_contexts,
)
from src.application.tick_run_workspace import publish_account_run_config


class _CompletedWorker:
    returncode = 0

    def __init__(self, command: list[str], **_kwargs):
        request_path = Path(command[-1])
        request = json.loads(request_path.read_text(encoding="utf-8"))
        context = {
            "filters": {"account": request["account"]},
            "source_observed_at": "2026-08-16T00:00:00+00:00",
            "stocks_by_symbol": {
                "NVDA": {
                    "account": request["account"],
                    "avg_cost": 100 if request["account"] == "lx" else 120,
                }
            },
        }
        raw = json.dumps(
            context,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        result = {
            "schema_version": "prepared_portfolio_context_worker_result.v1",
            "token": request["token"],
            "run_id": request["run_id"],
            "account": request["account"],
            "status": "ready",
            "account_config_sha256": request["account_config_sha256"],
            "portfolio_context": context,
            "payload_sha256": hashlib.sha256(raw).hexdigest(),
            "portfolio_source_name": "futu",
            "portfolio_source_account": request["account"],
        }
        Path(request["result_path"]).write_text(
            json.dumps(result),
            encoding="utf-8",
        )

    def poll(self):
        return 0


class _PreparationClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.source_events: list[dict] = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class _DeadlineWorker(_CompletedWorker):
    def __init__(self, command, *, clock, finished_at=0.0, poll_delay=0.0, **kwargs):
        super().__init__(command, **kwargs)
        self.request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        self.result_path = Path(self.request["result_path"])
        result = json.loads(self.result_path.read_text(encoding="utf-8"))
        context = result["portfolio_context"]
        context["cash_by_currency"] = {}
        context["as_of_utc"] = context["source_observed_at"]
        result["payload_sha256"] = hashlib.sha256(
            json.dumps(context, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.result_path.write_text(json.dumps(result), encoding="utf-8")
        self.clock = clock
        self.finished_at = finished_at
        self.poll_delay = poll_delay
        self.returncode = None
        self.poll_calls = 0
        self.terminated = False
        self.waited = 0
        self.killed = False

    def poll(self):
        self.poll_calls += 1
        self.clock.now += self.poll_delay
        if self.returncode is None and self.clock.now >= self.finished_at:
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.returncode is not None or self.clock.now >= self.finished_at:
            self.returncode = 0 if self.returncode is None else self.returncode
            raise ProcessLookupError("synthetic worker already exited")
        self.returncode = -15

    def wait(self, timeout=None):
        self.waited += 1
        if self.returncode is None:
            raise subprocess.TimeoutExpired("synthetic worker", timeout)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


@pytest.fixture
def preparation_clock(monkeypatch):
    from src.application import prepared_portfolio_context as mod

    clock = _PreparationClock()
    monkeypatch.setattr(mod, "time", clock)
    monkeypatch.setattr("src.infrastructure.fetch_control.time", clock)
    monkeypatch.setattr(
        mod.state_repo, "append_source_snapshot_event",
        lambda _base, snapshot: clock.source_events.append(snapshot),
    )
    return clock


def _state_dirs(tmp_path: Path, run_id: str) -> tuple[Path, dict[str, Path]]:
    run = tmp_path / "output_runs" / run_id
    return run / "state", {account: run / "accounts" / account / "state" for account in ("lx", "sy")}


def _config_authorities(tmp_path: Path, run_id: str):
    return {
        account: publish_account_run_config(
            base=tmp_path,
            run_id=run_id,
            account=account,
            config={
                "portfolio": {"account": account},
                "runtime": {},
                "symbols": [],
            },
        )
        for account in ("lx", "sy")
    }


def _artifact_bytes(payload: dict) -> bytes:
    return (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")


def _generation_kwargs(
    tmp_path: Path,
    manifest_path: Path,
    *,
    run_id: str,
    authority,
    manifest_sha256: str,
) -> dict:
    """Expected-identity kwargs shared by the loader and the receipt loader."""
    return {
        "manifest_path": manifest_path,
        "expected_base": tmp_path,
        "expected_run_id": run_id,
        "expected_account": "lx",
        "expected_account_config_sha256": authority.account_config_sha256,
        "expected_manifest_sha256": manifest_sha256,
        "expected_runtime_config": json.loads(authority.canonical_bytes.decode("utf-8")),
    }


def _prepare(
    tmp_path: Path,
    shared: Path,
    states: dict[str, Path],
    run_id: str,
    *,
    authorities: dict | None = None,
    **overrides,
):
    """Prepare contexts for ``run_id`` with this module's repeated call shape.

    Defaults mirror the inline call each site spells out; ``overrides`` replace
    or add any keyword, and ``authorities`` defaults to fresh ones for ``run_id``.
    """
    kwargs = {
        "base": tmp_path,
        "repo_root": tmp_path,
        "run_id": run_id,
        "account_config_authorities": (
            _config_authorities(tmp_path, run_id) if authorities is None else authorities
        ),
        "account_state_dirs": states,
        "shared_state_dir": shared,
        "timeout_sec": 1,
        "popen_factory": _CompletedWorker,
    }
    kwargs.update(overrides)
    return prepare_portfolio_contexts(**kwargs)


def _write_worker_request(
    tmp_path: Path,
    *,
    authority,
    run_id: str,
    token: str,
    request_path: Path,
    result_path: Path,
) -> None:
    """Write the request file ``run_worker`` reads for ``run_id``."""
    request_path.write_text(
        json.dumps(
            {
                "schema_version": "prepared_portfolio_context_worker_request.v1",
                "token": token,
                "run_id": run_id,
                "account": "lx",
                "base": str(tmp_path),
                "state_dir": str(authority.state_path.parent),
                "shared_state_dir": str(tmp_path / "output_runs" / run_id / "state"),
                "account_config_path": str(authority.state_path),
                "account_config_sha256": authority.account_config_sha256,
                "account_config_canonical_json": authority.canonical_bytes.decode("utf-8"),
                "result_path": str(result_path),
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("interpreter_source", ["explicit", "relative", "default"])
def test_prepared_workers_keep_virtualenv_dependencies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interpreter_source: str,
) -> None:
    venv_dir = tmp_path / "worker venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(venv_dir)
    python = venv_dir / "bin" / "python"
    site_packages = Path(
        subprocess.check_output(
            [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    plugin_path = site_packages / "om_pm_plugin.py"
    plugin_path.write_text('MARKER = "virtualenv-only-pm-plugin"\n', encoding="utf-8")
    overrides = {}
    if interpreter_source == "default":
        monkeypatch.setattr("src.application.prepared_portfolio_context.sys.executable", str(python))
    elif interpreter_source == "relative":
        monkeypatch.chdir(tmp_path)
        overrides["python_executable"] = python.relative_to(tmp_path)
    else:
        overrides["python_executable"] = python

    worker_cwd = tmp_path / "worker cwd"
    worker_cwd.mkdir()
    probes = []

    def _capture(command, **kwargs):
        probe = subprocess.run(
            [
                command[0],
                "-I",
                "-B",
                "-c",
                "import json, sys, om_pm_plugin; "
                "print(json.dumps({'prefix': sys.prefix, 'plugin_path': om_pm_plugin.__file__, "
                "'marker': om_pm_plugin.MARKER}))",
            ],
            cwd=kwargs["cwd"],
            env=kwargs["env"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        probes.append(probe)
        return _CompletedWorker(command, **kwargs)

    shared, states = _state_dirs(tmp_path, "run-venv")
    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-venv",
        repo_root=worker_cwd,
        popen_factory=_capture,
        **overrides,
    )

    assert len(probes) == 2, manifests
    for probe in probes:
        assert probe.returncode == 0, probe.stdout + probe.stderr
        observation = json.loads(probe.stdout)
        assert Path(observation["prefix"]).resolve() == venv_dir.resolve()
        assert Path(observation["plugin_path"]).resolve() == plugin_path.resolve()
        assert observation["marker"] == "virtualenv-only-pm-plugin"
    assert all(manifest["status"] == "ready" for manifest in manifests.values())


def test_prepare_promotes_only_valid_worker_payloads(tmp_path: Path) -> None:
    shared, states = _state_dirs(tmp_path, "run-1")
    authorities = _config_authorities(tmp_path, "run-1")
    manifests = _prepare(tmp_path, shared, states, "run-1", authorities=authorities)
    manifest_path = Path(manifests["lx"]["manifest_path"])
    identity = _generation_kwargs(
        tmp_path,
        manifest_path,
        run_id="run-1",
        authority=authorities["lx"],
        manifest_sha256=manifests["lx"]["manifest_sha256"],
    )

    assert list(manifests) == ["lx", "sy"]
    assert manifests["lx"]["status"] == "ready"
    assert manifests["sy"]["status"] == "ready"
    loaded = load_prepared_portfolio_context(**identity)
    assert loaded["stocks_by_symbol"]["NVDA"]["avg_cost"] == 100
    receipt = load_prepared_portfolio_context_receipt(**identity)
    assert receipt["payload"] == loaded
    assert receipt["manifest"]["source_as_of_utc"] == loaded["source_observed_at"]
    assert (
        receipt["manifest"]["promoted_at_utc"] == receipt["manifest"]["prepared_at_utc"]
    )

    malformed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    malformed_manifest["promoted_at_utc"] = "2026-08-16T00:00:09+00:00"
    malformed_bytes = _artifact_bytes(malformed_manifest)
    manifest_path.write_bytes(malformed_bytes)
    malformed_identity = {
        **identity,
        "expected_manifest_sha256": hashlib.sha256(malformed_bytes).hexdigest(),
    }
    assert load_prepared_portfolio_context(**malformed_identity) == loaded
    with pytest.raises(PreparedPortfolioContextError, match="alias mismatch"):
        load_prepared_portfolio_context_receipt(**malformed_identity)

    manifest_path.write_bytes(_artifact_bytes(receipt["manifest"]))

    context_path = states["lx"] / manifests["lx"]["portfolio_context_relpath"]
    context_path.write_text("{}", encoding="utf-8")
    with pytest.raises(PreparedPortfolioContextError, match="hash mismatch"):
        load_prepared_portfolio_context(**identity)


def test_prepared_manifest_is_bound_to_expected_account_config_hash(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-config-binding")
    authorities = _config_authorities(tmp_path, "run-config-binding")
    manifests = _prepare(tmp_path, shared, states, "run-config-binding", authorities=authorities)

    with pytest.raises(PreparedPortfolioContextError, match="config hash mismatch"):
        load_prepared_portfolio_context(
            **{
                **_generation_kwargs(
                    tmp_path,
                    Path(manifests["lx"]["manifest_path"]),
                    run_id="run-config-binding",
                    authority=authorities["lx"],
                    manifest_sha256=manifests["lx"]["manifest_sha256"],
                ),
                "expected_account_config_sha256": "0" * 64,
            }
        )


def test_context_workers_share_one_absolute_deadline(tmp_path: Path) -> None:
    shared, states = _state_dirs(tmp_path, "run-timeout")

    def blocking_factory(_command, **kwargs):
        return subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=kwargs.get("cwd"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    started = time.monotonic()
    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-timeout",
        timeout_sec=0.15,
        kill_grace_sec=0.05,
        popen_factory=blocking_factory,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.8
    assert {item["reason"] for item in manifests.values()} == {"portfolio_context_deadline_exceeded"}
    assert not any((state_dir / "portfolio_context.json").exists() for state_dir in states.values())


@pytest.mark.parametrize(
    ("startup_time", "worker_finished_at"),
    [(0.5, 0.5), (1.0, 1.0), (1.2, 1.1), (1.2, 0.5)],
    ids=["before", "at", "after", "early-exit-observed-late"],
)
def test_worker_observation_after_startup_uses_shared_deadline(
    monkeypatch, tmp_path: Path, preparation_clock, startup_time: float, worker_finished_at: float,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-startup-deadline"
    shared, states = _state_dirs(tmp_path, run_id)
    authorities = _config_authorities(tmp_path, run_id)
    workers = {}
    reads = []
    read_result = mod._read_worker_result

    def _spawn(command, **kwargs):
        worker = _DeadlineWorker(
            command, clock=preparation_clock, finished_at=worker_finished_at, **kwargs,
        )
        workers[worker.request["account"]] = worker
        # Delay observation after startup; both workers must start before the
        # shared deadline so this case isolates late observation of their exits.
        if len(workers) == len(authorities):
            preparation_clock.now = startup_time
        return worker

    def _read(**kwargs):
        reads.append(kwargs["request"]["account"])
        return read_result(**kwargs)

    monkeypatch.setattr(mod, "_read_worker_result", _read)
    manifests = _prepare(
        tmp_path, shared, states, run_id, authorities=authorities, popen_factory=_spawn,
    )
    ready = startup_time < 1.0
    assert reads == (["lx", "sy"] if ready else [])
    assert len(preparation_clock.source_events) == (2 if ready else 0)
    for account, manifest in manifests.items():
        assert manifest["status"] == ("ready" if ready else "unavailable")
        assert manifest["worker_returncode"] == 0
        assert manifest["deadline_seconds"] == 1
        assert manifest["account_config_sha256"] == authorities[account].account_config_sha256
        path = Path(manifest["manifest_path"])
        assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["manifest_sha256"]
        identity = {
            **_generation_kwargs(tmp_path, path, run_id=run_id, authority=authorities[account],
                                 manifest_sha256=manifest["manifest_sha256"]),
            "expected_account": account,
        }
        loaded = load_prepared_portfolio_context(**identity)
        assert load_prepared_portfolio_context_receipt(**identity)["payload"] == loaded
        if ready:
            assert loaded["filters"]["account"] == account
            assert manifest["portfolio_source_name"] == "futu"
            assert manifest["portfolio_source_account"] == account
            assert path.parent.joinpath(manifest["portfolio_context_relpath"]).is_file()
        else:
            assert loaded is None
            assert manifest["reason"] == "portfolio_context_deadline_exceeded"
            assert "payload_sha256" not in manifest
            assert not list(states[account].glob("portfolio_context.*.json"))
            assert workers[account].terminated and workers[account].waited == 1


@pytest.mark.parametrize(
    ("poll_delay", "finished_at", "ready"),
    [(0.5, 0.0, True), (1.0, 0.0, False), (1.2, 0.0, False), (1.0, 10.0, False)],
    ids=["terminal-before", "terminal-at", "terminal-after", "running-at"],
)
def test_poll_elapsed_time_cannot_admit_late_worker(
    monkeypatch, tmp_path: Path, preparation_clock, poll_delay, finished_at, ready,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-poll-deadline"
    shared, states = _state_dirs(tmp_path, run_id)
    reads = []
    read_result = mod._read_worker_result

    def _spawn(command, **kwargs):
        account = json.loads(Path(command[-1]).read_text(encoding="utf-8"))["account"]
        return _DeadlineWorker(
            command, clock=preparation_clock,
            poll_delay=poll_delay if account == "lx" else 0.0,
            finished_at=finished_at if account == "lx" else 0.0, **kwargs,
        )

    def _read(**kwargs):
        reads.append(kwargs["request"]["account"])
        return read_result(**kwargs)

    monkeypatch.setattr(mod, "_read_worker_result", _read)
    manifests = _prepare(tmp_path, shared, states, run_id, popen_factory=_spawn)
    assert reads == (["lx", "sy"] if ready else [])
    assert len(preparation_clock.source_events) == (2 if ready else 0)
    assert {item["status"] for item in manifests.values()} == {"ready" if ready else "unavailable"}
    if not ready:
        assert {item["reason"] for item in manifests.values()} == {"portfolio_context_deadline_exceeded"}
        assert all(not list(state.glob("portfolio_context.*.json")) for state in states.values())


@pytest.mark.parametrize("read_finished_at", [1.0, 1.2], ids=["at", "after"])
def test_result_read_consumes_peer_budget_and_reentry_keeps_generation(
    monkeypatch, tmp_path: Path, preparation_clock, read_finished_at,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-read-deadline"
    shared, states = _state_dirs(tmp_path, run_id)
    authorities = _config_authorities(tmp_path, run_id)
    reads = []
    read_result = mod._read_worker_result

    def _read(**kwargs):
        reads.append(kwargs["request"]["account"])
        result = read_result(**kwargs)
        preparation_clock.now = read_finished_at
        return result

    def _spawn(command, **kwargs):
        account = json.loads(Path(command[-1]).read_text(encoding="utf-8"))["account"]
        return _DeadlineWorker(
            command, clock=preparation_clock,
            finished_at=read_finished_at if account == "sy" else 0.0, **kwargs,
        )

    monkeypatch.setattr(mod, "_read_worker_result", _read)
    manifests = _prepare(
        tmp_path, shared, states, run_id, authorities=authorities,
        popen_factory=_spawn,
    )
    assert reads == ["lx"]
    assert manifests["lx"]["status"] == "ready"
    assert manifests["sy"]["reason"] == "portfolio_context_deadline_exceeded"
    assert not list(states["sy"].glob("portfolio_context.*.json"))
    assert [item["payload"]["filters"]["account"] for item in preparation_clock.source_events] == ["lx"]
    identity = _generation_kwargs(
        tmp_path, Path(manifests["lx"]["manifest_path"]), run_id=run_id,
        authority=authorities["lx"], manifest_sha256=manifests["lx"]["manifest_sha256"],
    )
    assert load_prepared_portfolio_context(**identity)["filters"]["account"] == "lx"
    saved = {account: Path(item["manifest_path"]).read_bytes() for account, item in manifests.items()}
    spawned_again = []

    def _no_respawn(*_args, **_kwargs):
        spawned_again.append(True)
        raise AssertionError("same-run generations must be adopted")

    repeated = _prepare(
        tmp_path, shared, states, run_id, authorities=authorities, popen_factory=_no_respawn,
    )
    assert spawned_again == []
    assert reads == ["lx"]
    assert len(preparation_clock.source_events) == 1
    for account, item in repeated.items():
        assert item["status"] == manifests[account]["status"]
        assert item["manifest_sha256"] == manifests[account]["manifest_sha256"]
        assert Path(item["manifest_path"]).read_bytes() == saved[account]


def test_last_in_time_worker_read_may_finish_after_deadline(
    monkeypatch, tmp_path: Path, preparation_clock,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-last-read"
    shared, states = _state_dirs(tmp_path, run_id)
    read_result = mod._read_worker_result

    def _read(**kwargs):
        result = read_result(**kwargs)
        if kwargs["request"]["account"] == "sy":
            preparation_clock.now = 1.2
        return result

    monkeypatch.setattr(mod, "_read_worker_result", _read)
    manifests = _prepare(
        tmp_path, shared, states, run_id,
        popen_factory=lambda command, **kwargs: _DeadlineWorker(command, clock=preparation_clock, **kwargs),
    )
    assert {item["status"] for item in manifests.values()} == {"ready"}
    assert len(preparation_clock.source_events) == 2
    assert preparation_clock.sleeps == []


def test_sweep_end_sleep_uses_remaining_budget_after_result_read(
    monkeypatch, tmp_path: Path, preparation_clock,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-sweep-budget"
    shared, states = _state_dirs(tmp_path, run_id)
    read_result = mod._read_worker_result

    def _read(**kwargs):
        result = read_result(**kwargs)
        preparation_clock.now = 0.995
        return result

    def _spawn(command, **kwargs):
        account = json.loads(Path(command[-1]).read_text(encoding="utf-8"))["account"]
        return _DeadlineWorker(
            command, clock=preparation_clock, finished_at=10.0 if account == "sy" else 0.0, **kwargs,
        )

    monkeypatch.setattr(mod, "_read_worker_result", _read)
    manifests = _prepare(tmp_path, shared, states, run_id, popen_factory=_spawn)
    assert preparation_clock.sleeps == pytest.approx([0.005])
    assert manifests["lx"]["status"] == "ready"
    assert manifests["sy"]["reason"] == "portfolio_context_deadline_exceeded"


@pytest.mark.parametrize("stage", ["poll", "read"])
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, RuntimeError], ids=["interrupt", "error"])
def test_collection_exception_cleans_workers_without_ready_publication(
    monkeypatch, tmp_path: Path, preparation_clock, stage, error_type,
) -> None:
    from src.application import prepared_portfolio_context as mod

    run_id = "run-collection-cancel"
    shared, states = _state_dirs(tmp_path, run_id)
    workers = {}
    interrupted = False

    def _interrupt_once():
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise error_type("synthetic collection interruption")

    def _spawn(command, **kwargs):
        account = json.loads(Path(command[-1]).read_text(encoding="utf-8"))["account"]
        worker = _DeadlineWorker(
            command, clock=preparation_clock, finished_at=10.0 if account == "sy" else 0.0, **kwargs,
        )
        workers[account] = worker
        if stage == "poll" and account == "lx":
            original_poll = worker.poll

            def _poll():
                _interrupt_once()
                return original_poll()

            worker.poll = _poll
        return worker

    if stage == "read":
        monkeypatch.setattr(mod, "_read_worker_result", lambda **_kwargs: _interrupt_once())
    with pytest.raises(error_type, match="synthetic collection interruption"):
        _prepare(tmp_path, shared, states, run_id, popen_factory=_spawn)
    assert interrupted
    assert workers["sy"].terminated and workers["sy"].waited == 1
    assert workers["sy"].returncode == -15
    assert preparation_clock.source_events == []
    assert all(not (state / "prepared_portfolio_context.v1.json").exists() for state in states.values())
    assert all(not list(state.glob("portfolio_context.*.json")) for state in states.values())


@pytest.mark.parametrize(
    ("failure", "returncode", "reason"),
    [("nonzero", 7, "portfolio_context_worker_failed"),
     ("malformed", 0, "portfolio_context_worker_result_unavailable")],
    ids=["nonzero", "malformed"],
)
def test_in_time_worker_failure_preserves_reason_and_healthy_peer(
    tmp_path: Path, preparation_clock, failure, returncode, reason,
) -> None:
    run_id = "run-result-failure"
    shared, states = _state_dirs(tmp_path, run_id)
    authorities = _config_authorities(tmp_path, run_id)

    def _spawn(command, **kwargs):
        worker = _DeadlineWorker(command, clock=preparation_clock, **kwargs)
        if worker.request["account"] == "lx":
            if failure == "nonzero":
                worker.returncode = returncode
            else:
                worker.result_path.write_text("{invalid json", encoding="utf-8")
        return worker

    manifests = _prepare(
        tmp_path, shared, states, run_id, authorities=authorities, popen_factory=_spawn,
    )
    assert manifests["lx"]["status"] == "unavailable"
    assert manifests["lx"]["reason"] == reason
    assert manifests["lx"]["worker_returncode"] == returncode
    assert "payload_sha256" not in manifests["lx"]
    assert not list(states["lx"].glob("portfolio_context.*.json"))
    assert manifests["sy"]["status"] == "ready"
    assert [item["payload"]["filters"]["account"] for item in preparation_clock.source_events] == ["sy"]
    identity = _generation_kwargs(
        tmp_path, Path(manifests["lx"]["manifest_path"]), run_id=run_id,
        authority=authorities["lx"], manifest_sha256=manifests["lx"]["manifest_sha256"],
    )
    assert load_prepared_portfolio_context(**identity) is None


def test_worker_exit_race_during_timeout_cleanup_is_isolated(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-timeout-exit-race")

    class _ExitedDuringTerminate:
        def __init__(self) -> None:
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0
            raise ProcessLookupError("worker already exited")

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-timeout-exit-race",
        timeout_sec=0.01,
        kill_grace_sec=0.01,
        popen_factory=lambda *_args, **_kwargs: _ExitedDuringTerminate(),
    )

    assert {item["reason"] for item in manifests.values()} == {
        "portfolio_context_deadline_exceeded"
    }


def test_worker_finishing_after_deadline_check_is_not_promoted(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application import prepared_portfolio_context as mod

    shared, states = _state_dirs(tmp_path, "run-deadline-race")
    preparation_clock = _PreparationClock()

    class _FinishesBetweenDeadlineAndCleanup(_CompletedWorker):
        def __init__(self, command, **kwargs) -> None:
            super().__init__(command, **kwargs)
            self.returncode = None
            self.poll_calls = 0

        def poll(self):
            self.poll_calls += 1
            # Cross the deadline during observation, independent of how many
            # cooperative control checks occur while starting the workers.
            preparation_clock.now = 1.0
            if self.poll_calls >= 3:
                self.returncode = 0
            return self.returncode

        def terminate(self):
            self.returncode = 0
            raise ProcessLookupError("worker exited after the deadline check")

        def wait(self, timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    monkeypatch.setattr(mod, "time", preparation_clock)
    monkeypatch.setattr("src.infrastructure.fetch_control.time", preparation_clock)

    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-deadline-race",
        timeout_sec=0.5,
        kill_grace_sec=0.1,
        popen_factory=_FinishesBetweenDeadlineAndCleanup,
    )

    assert {item["status"] for item in manifests.values()} == {"unavailable"}
    assert {item["reason"] for item in manifests.values()} == {
        "portfolio_context_deadline_exceeded"
    }


def test_completed_context_is_promoted_while_slow_peer_is_killed(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-mixed")
    slow_processes: list[subprocess.Popen] = []

    def mixed_factory(command, **kwargs):
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        if request["account"] == "lx":
            return _CompletedWorker(command, **kwargs)
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cwd=kwargs.get("cwd"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        slow_processes.append(process)
        return process

    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-mixed",
        timeout_sec=0.15,
        kill_grace_sec=0.05,
        popen_factory=mixed_factory,
    )

    assert manifests["lx"]["status"] == "ready", manifests
    assert manifests["sy"]["status"] == "unavailable"
    assert manifests["sy"]["reason"] == "portfolio_context_deadline_exceeded"
    assert (states["lx"] / manifests["lx"]["portfolio_context_relpath"]).is_file()
    assert not list(states["sy"].glob("portfolio_context.*.json"))
    assert slow_processes and slow_processes[0].poll() is not None
    sy_manifest_path = states["sy"] / "prepared_portfolio_context.v1.json"
    published = sy_manifest_path.read_bytes()
    time.sleep(0.1)
    assert sy_manifest_path.read_bytes() == published


def test_worker_request_uses_exact_published_config_authority(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-authority")
    authorities = _config_authorities(tmp_path, "run-authority")
    requests: list[dict] = []

    def _capture(command, **kwargs):
        requests.append(json.loads(Path(command[-1]).read_text(encoding="utf-8")))
        return _CompletedWorker(command, **kwargs)

    manifests = _prepare(tmp_path, shared, states, "run-authority", authorities=authorities, popen_factory=_capture)

    assert {item["account"] for item in requests} == {"lx", "sy"}
    for worker_request in requests:
        account = worker_request["account"]
        authority = authorities[account]
        assert "runtime_config" not in worker_request
        assert worker_request["account_config_path"] == str(authority.state_path)
        assert "account_config_compatibility_path" not in worker_request
        assert worker_request["account_config_sha256"] == (authority.account_config_sha256)
        assert manifests[account]["account_config_sha256"] == (authority.account_config_sha256)


def test_invalid_config_authority_is_isolated_from_healthy_prepared_worker(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-invalid")
    authorities = _config_authorities(tmp_path, "run-invalid")
    authorities["lx"].state_path.write_text(
        "{}\n",
        encoding="utf-8",
    )

    started_accounts: list[str] = []

    def _capture(command, **kwargs):
        request = json.loads(Path(command[-1]).read_text(encoding="utf-8"))
        started_accounts.append(request["account"])
        return _CompletedWorker(command, **kwargs)

    manifests = _prepare(tmp_path, shared, states, "run-invalid", authorities=authorities, popen_factory=_capture)

    assert started_accounts == ["sy"]
    assert manifests["sy"]["status"] == "ready"
    assert manifests["lx"]["status"] == "unavailable"
    assert manifests["lx"]["error_code"] == "ACCOUNT_CONFIG_PARENT_BYTES_MISMATCH"


def test_worker_consumes_published_config_bytes_and_hash(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application import prepared_portfolio_context as mod

    authority = publish_account_run_config(
        base=tmp_path,
        run_id="run-worker",
        account="lx",
        config={
            "portfolio": {"account": "lx", "broker": "futu"},
            "runtime": {"marker": "exact-published-bytes"},
            "symbols": [],
        },
    )
    request_path = tmp_path / "worker-request.json"
    result_path = tmp_path / "worker-result.json"
    _write_worker_request(
        tmp_path,
        authority=authority,
        run_id="run-worker",
        token="token-1",
        request_path=request_path,
        result_path=result_path,
    )
    observed: dict = {}
    monkeypatch.setattr(
        mod,
        "resolve_data_config_path",
        lambda **_kwargs: tmp_path / "portfolio.json",
    )
    monkeypatch.setattr(
        mod,
        "build_account_portfolio_source_plan",
        lambda *_args, **_kwargs: SimpleNamespace(
            requested_source="futu",
            primary_source="futu",
            account_type="futu",
            holdings_account=None,
        ),
    )

    def _load_account_portfolio_context(**kwargs):
        assert kwargs["persist_withdrawals"] is True
        assert kwargs["write_cache"] is False
        from src.application.withdrawal_reserve import database_path
        assert database_path().is_relative_to(tmp_path)
        observed.update(kwargs["runtime_config"])
        return {"filters": {"account": "lx"}, "stocks_by_symbol": {}}

    monkeypatch.setattr(
        mod,
        "load_account_portfolio_context",
        _load_account_portfolio_context,
    )

    sizing_reads = []
    def _prepare_sizing(**kwargs):
        sizing_reads.append(kwargs["account"])
        return {**kwargs["context"], "position_sizing_evidence": {"snapshot": {"snapshot_id": "frozen-sizing"}}}
    monkeypatch.setattr(mod, "prepare_position_sizing_evidence", _prepare_sizing)

    assert mod.run_worker(request_path) == 0

    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["status"] == "ready"
    assert result["account_config_sha256"] == authority.account_config_sha256
    assert sizing_reads == ["lx"]
    assert result["portfolio_context"]["position_sizing_evidence"]["snapshot"]["snapshot_id"] == "frozen-sizing"
    assert result["payload_sha256"] == mod._canonical_payload_sha256(result["portfolio_context"])
    assert observed["runtime"]["marker"] == "exact-published-bytes"


def test_worker_retains_account_risk_context(monkeypatch, tmp_path: Path) -> None:
    from src.application import prepared_portfolio_context as mod
    from src.application.short_vol_risk_context import build_portfolio_risk_context
    from src.infrastructure.exchange_rates import CurrencyConverter, ExchangeRates

    authority = publish_account_run_config(
        base=tmp_path,
        run_id="run-global-unavailable",
        account="lx",
        config={"portfolio": {"account": "lx"}, "symbols": []},
    )
    request_path = tmp_path / "worker-request.json"
    result_path = tmp_path / "worker-result.json"
    _write_worker_request(
        tmp_path,
        authority=authority,
        run_id="run-global-unavailable",
        token="token-global",
        request_path=request_path,
        result_path=result_path,
    )
    from cash_evidence_helpers import cash_portfolio
    monkeypatch.setattr(mod, "load_account_portfolio_context", lambda **_kwargs: cash_portfolio({
        "filters": {"account": "lx"}, "cash_by_currency": {"CNY": 100_000.0}, "stocks_by_symbol": {},
    }))

    assert mod.run_worker(request_path) == 0
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["status"] == "ready"
    context = result["portfolio_context"]
    assert context["cash_by_currency"] == {"CNY": 100_000.0}
    risk = build_portfolio_risk_context(
        portfolio_ctx=context,
        exchange_rate_converter=CurrencyConverter(ExchangeRates(usd_per_cny=0.14)),
    )
    assert risk.nav_cny == 100_000.0
    assert risk.unavailable_reasons == ("option_decision_snapshot_unavailable",)


def test_worker_fails_closed_when_config_changes_after_spawn(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application import prepared_portfolio_context as mod

    authority = publish_account_run_config(
        base=tmp_path,
        run_id="run-worker-tamper",
        account="lx",
        config={"portfolio": {"account": "lx"}, "symbols": []},
    )
    request_path = tmp_path / "tampered-worker-request.json"
    result_path = tmp_path / "tampered-worker-result.json"
    _write_worker_request(
        tmp_path,
        authority=authority,
        run_id="run-worker-tamper",
        token="token-2",
        request_path=request_path,
        result_path=result_path,
    )
    authority.state_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        mod,
        "load_account_portfolio_context",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("portfolio child must not consume invalid config")),
    )

    assert mod.run_worker(request_path) == 0

    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["status"] == "unavailable"
    assert result["error_type"] == "AccountRunConfigError"
    assert result["account_config_sha256"] == authority.account_config_sha256


def test_loader_rejects_coherent_manifest_and_payload_generation_replacement(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-generation")
    authorities = _config_authorities(tmp_path, "run-generation")
    manifests = _prepare(tmp_path, shared, states, "run-generation", authorities=authorities)
    original = manifests["lx"]
    manifest_path = Path(original["manifest_path"])
    identity = _generation_kwargs(
        tmp_path,
        manifest_path,
        run_id="run-generation",
        authority=authorities["lx"],
        manifest_sha256=original["manifest_sha256"],
    )

    parent_payload = load_prepared_portfolio_context(**identity)
    assert parent_payload is not None
    assert parent_payload["stocks_by_symbol"]["NVDA"]["avg_cost"] == 100

    replacement_payload = {
        "filters": {"account": "lx"},
        "portfolio_source_name": "futu",
        "stocks_by_symbol": {
            "NVDA": {"account": "lx", "avg_cost": 999},
        },
    }
    replacement_bytes = _artifact_bytes(replacement_payload)
    replacement_digest = hashlib.sha256(replacement_bytes).hexdigest()
    replacement_name = f"portfolio_context.{replacement_digest}.json"
    (manifest_path.parent / replacement_name).write_bytes(replacement_bytes)
    replacement_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    replacement_manifest["portfolio_context_relpath"] = replacement_name
    replacement_manifest["payload_sha256"] = replacement_digest
    manifest_path.write_bytes(_artifact_bytes(replacement_manifest))

    with pytest.raises(
        PreparedPortfolioContextError,
        match="manifest generation mismatch",
    ):
        load_prepared_portfolio_context(**identity)


def test_same_run_reentry_adopts_existing_prepared_generation(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-reentry")
    authorities = _config_authorities(tmp_path, "run-reentry")
    first = _prepare(tmp_path, shared, states, "run-reentry", authorities=authorities)

    second = _prepare(
        tmp_path,
        shared,
        states,
        "run-reentry",
        authorities=authorities,
        popen_factory=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("an immutable prepared generation must be adopted")
        ),
    )

    assert second["lx"]["manifest_sha256"] == first["lx"]["manifest_sha256"]
    assert second["sy"]["manifest_sha256"] == first["sy"]["manifest_sha256"]


def test_same_run_config_failure_does_not_degrade_healthy_existing_generation(
    tmp_path: Path,
) -> None:
    from src.application.tick_run_workspace import canonical_account_run_config_bytes

    shared, states = _state_dirs(tmp_path, "run-reentry-config-failure")
    authorities = _config_authorities(tmp_path, "run-reentry-config-failure")
    first = _prepare(tmp_path, shared, states, "run-reentry-config-failure", authorities=authorities)
    replacement = json.loads(authorities["lx"].canonical_bytes.decode("utf-8"))
    replacement.setdefault("runtime", {})["generation"] = "drifted"
    replacement_bytes = canonical_account_run_config_bytes(replacement)
    authorities["lx"].state_path.write_bytes(replacement_bytes)

    second = _prepare(
        tmp_path,
        shared,
        states,
        "run-reentry-config-failure",
        authorities=authorities,
        popen_factory=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("existing generations must not spawn new workers")
        ),
    )

    assert second["lx"]["status"] == "unavailable"
    assert second["lx"]["error_code"] == "ACCOUNT_CONFIG_PARENT_BYTES_MISMATCH"
    assert second["lx"]["publication_status"] == "existing_immutable_generation"
    assert second["sy"]["status"] == "ready"
    assert second["sy"]["manifest_sha256"] == first["sy"]["manifest_sha256"]


@pytest.mark.parametrize(
    "foreign_payload",
    [
        {
            "filters": {"account": "sy"},
            "stocks_by_symbol": {
                "NVDA": {"account": "sy", "avg_cost": 120},
            },
        },
        {"stocks_by_symbol": {}},
    ],
)
def test_loader_rejects_foreign_or_missing_prepared_account_identity(
    tmp_path: Path,
    foreign_payload: dict,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-foreign")
    authorities = _config_authorities(tmp_path, "run-foreign")
    manifests = _prepare(tmp_path, shared, states, "run-foreign", authorities=authorities)
    manifest_path = Path(manifests["lx"]["manifest_path"])
    payload_bytes = _artifact_bytes(foreign_payload)
    payload_digest = hashlib.sha256(payload_bytes).hexdigest()
    payload_name = f"portfolio_context.{payload_digest}.json"
    (manifest_path.parent / payload_name).write_bytes(payload_bytes)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["portfolio_context_relpath"] = payload_name
    manifest["payload_sha256"] = payload_digest
    manifest_bytes = _artifact_bytes(manifest)
    manifest_path.write_bytes(manifest_bytes)

    identity = _generation_kwargs(
        tmp_path,
        manifest_path,
        run_id="run-foreign",
        authority=authorities["lx"],
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
    )
    with pytest.raises(PreparedPortfolioContextError, match="account mismatch"):
        load_prepared_portfolio_context(**identity)


def test_second_worker_spawn_failure_preserves_completed_healthy_peer(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-partial-spawn")
    calls = 0

    def _partial_factory(command, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("spawn failed")
        return _CompletedWorker(command, **kwargs)

    manifests = _prepare(tmp_path, shared, states, "run-partial-spawn", popen_factory=_partial_factory)

    assert manifests["lx"]["status"] == "ready"
    assert manifests["sy"]["status"] == "unavailable"
    assert manifests["sy"]["reason"] == "portfolio_context_worker_spawn_failed"


def test_partial_spawn_failure_reaps_already_running_worker(
    tmp_path: Path,
) -> None:
    shared, states = _state_dirs(tmp_path, "run-partial-reap")

    class _RunningWorker:
        def __init__(self) -> None:
            self.returncode = None
            self.terminated = False
            self.killed = False
            self.waited = 0

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout=None):
            self.waited += 1
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9

    running = _RunningWorker()
    calls = 0

    def _partial_factory(_command, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("spawn failed")
        return running

    manifests = _prepare(
        tmp_path,
        shared,
        states,
        "run-partial-reap",
        timeout_sec=0.03,
        kill_grace_sec=0.01,
        popen_factory=_partial_factory,
    )

    assert manifests["lx"]["reason"] == "portfolio_context_deadline_exceeded"
    assert manifests["sy"]["reason"] == "portfolio_context_worker_spawn_failed"
    assert running.terminated is True
    assert running.waited >= 1
    assert running.poll() is not None


@pytest.mark.parametrize("legacy", [False, True])
def test_prepared_cash_replay_preserves_original_verdict(tmp_path, monkeypatch, legacy):
    from cash_evidence_helpers import cash_portfolio
    from src.application.daily_decision_brief_service import _build_funds
    from src.application.wheel.candidate_snapshot import load_wheel_candidate_cash_fact
    import src.application.futu_portfolio_context as futu

    class CashWorker(_CompletedWorker):
        def __init__(self, command, **kwargs):
            super().__init__(command, **kwargs)
            request = json.loads(Path(command[-1]).read_text())
            path = Path(request["result_path"])
            result = json.loads(path.read_text())
            context = cash_portfolio({"cash_by_currency": {"CNY": 100},
                "source_observed_at": "2020-01-01T00:00:00+00:00"}, account=request["account"])
            if legacy:
                del context["cash_snapshot"]
            result["portfolio_context"] = context
            result["payload_sha256"] = hashlib.sha256(json.dumps(context, ensure_ascii=False,
                sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            path.write_text(json.dumps(result))

    run_id = "cash-replay"
    shared, states = _state_dirs(tmp_path, run_id)
    authorities = _config_authorities(tmp_path, run_id)
    manifests = _prepare(tmp_path, shared, states, run_id, authorities=authorities, popen_factory=CashWorker)
    manifest = manifests["lx"]
    identity = _generation_kwargs(tmp_path, Path(manifest["manifest_path"]), run_id=run_id,
        authority=authorities["lx"], manifest_sha256=manifest["manifest_sha256"])
    monkeypatch.setattr(futu, "fetch_futu_portfolio_context", lambda **kw: pytest.fail("historical replay must not fetch"))
    first = load_prepared_portfolio_context(**identity)
    second = load_prepared_portfolio_context(**identity)
    assert second == first
    options = {"as_of_utc": "2020-01-01T00:00:00+00:00", "cash_secured_total_by_ccy": {},
               "decision_snapshot_status": "trusted", "exchange_rates": {"rates": {}}}
    gaps = []
    funds, trusted = _build_funds(portfolio_context=second, option_positions_context=options, data_gaps=gaps)
    assert trusted is (not legacy)
    assert funds["cash_total_cny"] == (None if legacy else 100)
    assert bool(gaps) is legacy
    if not legacy:
        assert funds["cash_snapshot"]["evaluated_at"] == "2020-01-01T00:00:00+00:00"
    ledger = states["lx"] / "option_positions_context.json"
    ledger.write_text(json.dumps(options))
    dependencies = [
        {"kind": kind, "relpath": None, "sha256": "a" * 64}
        for kind in ("required_data", "fx", "earnings_rv")]
    dependencies.extend([
        {"kind": "portfolio", "relpath": str(Path(manifest["manifest_path"]).relative_to(tmp_path)),
         "sha256": manifest["manifest_sha256"]},
        {"kind": "ledger", "relpath": str(ledger.relative_to(tmp_path)), "sha256": hashlib.sha256(ledger.read_bytes()).hexdigest()},
    ])
    fact = load_wheel_candidate_cash_fact(base=tmp_path, snapshot={"run_id": run_id, "account": "lx",
        "account_config_sha256": authorities["lx"].account_config_sha256, "dependencies": dependencies})
    assert fact["cash_snapshot"] == second.get("cash_snapshot")
    assert fact["cash_by_currency"] == {"CNY": 100}


@pytest.mark.parametrize("invalid_ttl", [False, True])
def test_failed_cash_evidence_survives_real_worker_manifest_and_brief(tmp_path, monkeypatch, invalid_ttl):
    from cash_evidence_helpers import cash_config
    from src.application import prepared_portfolio_context as prepared
    from src.application.daily_decision_brief_service import _load_portfolio_context, _build_funds
    run_id = "failed-cash"
    config = cash_config()
    if invalid_ttl:
        config["runtime"] = {"portfolio_context_ttl_sec": 0}
    authorities = {account: publish_account_run_config(base=tmp_path, run_id=run_id, account=account,
        config={**config, "portfolio": {**config["portfolio"], "account": account}}) for account in ("lx", "sy")}
    calls = []
    def fail(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("offline fixture")
    monkeypatch.setattr("src.application.futu_portfolio_context.fetch_futu_portfolio_context", fail)
    class RealWorker(_CompletedWorker):
        def __init__(self, command, **kwargs):
            assert prepared.run_worker(Path(command[-1])) == 0
    shared, states = _state_dirs(tmp_path, run_id)
    manifests = _prepare(tmp_path, shared, states, run_id, authorities=authorities, popen_factory=RealWorker)
    manifest = manifests["lx"]
    reason = "CASH_TTL_INVALID" if invalid_ttl else "CASH_PROVIDER_UNAVAILABLE"
    assert manifest["status"] == "unavailable"
    assert reason in manifest["cash_snapshot"]["reason_codes"]
    assert "portfolio_source_account" not in manifest
    assert manifest["cash_snapshot"]["source_observed_at"] is None
    assert len(calls) == (0 if invalid_ttl else 2)
    identity = _generation_kwargs(tmp_path, Path(manifest["manifest_path"]), run_id=run_id,
        authority=authorities["lx"], manifest_sha256=manifest["manifest_sha256"])
    receipt = load_prepared_portfolio_context_receipt(**identity)
    assert receipt["payload"] is None
    assert receipt["manifest"]["cash_snapshot"] == manifest["cash_snapshot"]
    gaps = []
    for _ in range(2):
        context = _load_portfolio_context(base=tmp_path, run_id=run_id, account="lx", state_dir=states["lx"],
            run_account_dir=states["lx"].parent, source_artifacts=[], data_gaps=gaps)
        funds, trusted = _build_funds(portfolio_context=context, option_positions_context={}, data_gaps=gaps)
        assert trusted is False
        assert funds["cash_total_cny"] is None
        assert funds["cash_snapshot"] == manifest["cash_snapshot"]
    assert len(calls) == (0 if invalid_ttl else 2)


def _prepare_cached_holdings_receipts(tmp_path, monkeypatch, *, run_id, ages):
    """Real worker/parent receipts from account-bound synthetic caches; no process or provider I/O."""
    from tests.cash_evidence_helpers import cash_config, cash_portfolio
    from src.application import portfolio_context_service as service
    from src.application import prepared_portfolio_context as prepared
    from src.application.futu_portfolio_context import build_futu_portfolio_context
    from src.infrastructure import exchange_rates

    evaluation = datetime(2026, 10, 11, tzinfo=timezone.utc)
    env_file = tmp_path / "isolated.env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("OM_ENV_FILE", str(env_file))
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    monkeypatch.setenv("OM_DATA_CONFIG", "")
    forbidden_calls = []

    def forbidden(*args, **kwargs):
        forbidden_calls.append((args, kwargs))
        raise AssertionError("unexpected external preparation boundary")

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return evaluation.astimezone(tz or timezone.utc)

    class RetainedWorkerDirectory:
        def __init__(self, **kwargs):
            self.path = tmp_path / "worker-evidence"
            self.path.mkdir()

        def __enter__(self):
            return str(self.path)

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(prepared, "datetime", FrozenClock)
    monkeypatch.setattr(service, "datetime", FrozenClock)
    preparation_clock = _PreparationClock()
    monkeypatch.setattr(prepared, "time", preparation_clock)
    monkeypatch.setattr("src.infrastructure.fetch_control.time", preparation_clock)
    monkeypatch.setattr(prepared, "tempfile", SimpleNamespace(TemporaryDirectory=RetainedWorkerDirectory))
    monkeypatch.setattr(prepared, "load_run_fx_snapshot", forbidden)
    monkeypatch.setattr(exchange_rates, "current_exchange_rate_snapshot", forbidden)
    monkeypatch.setattr(prepared, "subprocess", SimpleNamespace(Popen=forbidden, TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL))
    source_events = []
    monkeypatch.setattr(prepared.state_repo, "append_source_snapshot_event", lambda base, event: source_events.append((base, event)))
    sizing_accounts = []

    def sizing(*, context, account, **kwargs):
        sizing_accounts.append(account)
        return context

    monkeypatch.setattr(prepared, "prepare_position_sizing_evidence", sizing)
    provider_calls = []

    def failed_refresh(**kwargs):
        provider_calls.append(kwargs)
        assert kwargs["write_cache"] is False
        assert kwargs["exchange_rate_cache_path"].is_relative_to(tmp_path)
        if ages[kwargs["account"]] == 0:
            return dict(cached[kwargs["account"]])
        raise OSError("synthetic holdings refresh failure")

    monkeypatch.setattr("src.application.futu_portfolio_context.fetch_futu_portfolio_context", failed_refresh)
    authorities, states, cached, cache_bytes = {}, {}, {}, {}
    for account, age in ages.items():
        data_path = tmp_path / f"{account}.data.json"
        data_path.write_text("{}\n", encoding="utf-8")
        config = cash_config(account=account)
        config["portfolio"].update(account=account, data_config=str(data_path))
        authorities[account] = publish_account_run_config(base=tmp_path, run_id=run_id, account=account, config=config)
        states[account] = authorities[account].state_path.parent
        observed = (evaluation - timedelta(seconds=age)).isoformat()
        cash = build_futu_portfolio_context(balance_rows=[{"cn_cash": 1000}], position_rows=[], account=account,
            source_observed_at=observed, cash_source_observed_at=observed, broker_account_identifiers={"123"},
            futu_account_id="123", trd_env="REAL", capacity_market="us")
        cash.pop("position_snapshot_input", None)
        cached[account] = cash_portfolio(cash, account=account, evaluated_at=evaluation)
        cache_bytes[account] = _artifact_bytes(cached[account])
        (states[account] / "portfolio_context.json").write_bytes(cache_bytes[account])
    config_bytes = {account: authority.state_path.read_bytes() for account, authority in authorities.items()}

    class RealWorker(_CompletedWorker):
        def __init__(self, command, **kwargs):
            request_path = Path(command[-1])
            assert request_path.is_relative_to(tmp_path)
            assert prepared.run_worker(request_path) == 0

    manifests = _prepare(tmp_path, tmp_path / "output_runs" / run_id / "state", states, run_id,
        authorities=authorities, popen_factory=RealWorker)
    receipts = {}
    for account, manifest in manifests.items():
        assert manifest["status"] == "ready"
        authority = authorities[account]
        receipts[account] = load_prepared_portfolio_context_receipt(
            manifest_path=Path(manifest["manifest_path"]), expected_base=tmp_path, expected_run_id=run_id,
            expected_account=account, expected_account_config_sha256=authority.account_config_sha256,
            expected_manifest_sha256=manifest["manifest_sha256"], expected_runtime_config=json.loads(authority.canonical_bytes),
        )
        assert authority.state_path.read_bytes() == config_bytes[account]
        assert (states[account] / "portfolio_context.json").read_bytes() == cache_bytes[account]
    assert not forbidden_calls
    assert sorted(sizing_accounts) == sorted(ages)
    assert len(source_events) == len(ages)
    assert all(base == tmp_path for base, _event in source_events)
    assert not (tmp_path / "output_shared" / "state" / "rate_cache.json").exists()
    return SimpleNamespace(authorities=authorities, manifests=manifests, receipts=receipts,
        cached=cached, cache_bytes=cache_bytes, provider_calls=provider_calls, evaluation=evaluation)


def test_stale_holdings_refresh_preserves_cash_through_real_worker_receipt(tmp_path, monkeypatch):
    from src.application.portfolio_context_service import portfolio_position_snapshot_errors

    prepared = _prepare_cached_holdings_receipts(tmp_path, monkeypatch, run_id="holdings-fallback", ages={"lx": 400, "sy": 0})
    assert [call["account"] for call in prepared.provider_calls] == ["lx", "sy"]
    for account, receipt in prepared.receipts.items():
        payload = receipt["payload"]
        assert payload["cash_snapshot"]["status"] == "fresh"
        assert payload["cash_snapshot"] == prepared.cached[account]["cash_snapshot"]
        assert payload["cash_by_currency"] == prepared.cached[account]["cash_by_currency"]
        assert payload["cash_by_currency"]["CNY"] == 1000
        assert payload["position_snapshot_input"] == prepared.cached[account]["position_snapshot_input"]
        assert receipt["manifest"]["source_as_of_utc"] == prepared.cached[account]["source_observed_at"]
        assert hashlib.sha256(receipt["payload_bytes"]).hexdigest() == receipt["manifest"]["payload_sha256"]
        assert portfolio_position_snapshot_errors(payload, account=account) == (["position_snapshot_refresh_unavailable"] if account == "lx" else [])
        assert payload.get("position_refresh_error") == ("OSError" if account == "lx" else None)
