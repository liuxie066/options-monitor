"""Offline probes for the host-Codex light sandbox; no external services."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
import tempfile
import signal
import threading
import time

from src.application.analysis import worker_entry

import pytest

from src.application.analysis import production_baseline as baseline
from src.application.analysis.production_adapter import (
    ProductionAdapterConfig, ProductionModeBAdapter, ProductionTaskRequest, SandboxExecutionResult,
)
from src.application.analysis.uds_auth_proxy import UpstreamEndpointConfig
from src.application.analysis.worker_entry import run_worker
from tests.analysis_test_helpers import FakeModelUpstreamServer
from tests.test_pr1b1_production_wiring import (
    RUN_ID, SCOPE_US_A, SNAPSHOT_OBJ, SNAPSHOT_SHA, TEST_UPSTREAM_SECRET,
    _sample_unit_config, _valid_result_v1,
)


def test_templates_and_nft_rule_tampering():
    config = replace(_sample_unit_config(), limits=baseline.SandboxResourceLimits("32M", "768M", "1G", "100%", 64))
    assert Path("deploy/systemd/om-analysis-modeb@.service.template").read_text() == baseline.render_production_mode_b_service_unit(config)
    rules = Path("deploy/systemd/om-analysis-egress.nft.template").read_text()
    baseline.validate_linux_egress_nftables(rules)
    assert rules.startswith("add table inet om_analysis_egress\ndelete table inet om_analysis_egress\n")
    output_chain = rules.split("chain output {", 1)[1].split("}", 1)[0]
    assert "meta skuid 999 jump uid999_egress" in output_chain
    assert "drop" not in output_chain and "policy accept" in output_chain
    assert "meta skuid !=" not in rules
    assert rules.index("meta nfproto ipv6 counter drop") < rules.index("ct state established,related accept")
    service = baseline.render_production_mode_b_service_unit(config)
    assert "::/0" in baseline.validate_production_mode_b_service_unit(service)["IPAddressDeny"][0]
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.validate_linux_egress_nftables(rules.replace("meta nfproto ipv6 counter drop", ""))
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.validate_production_mode_b_service_unit(service.replace(" ::/0", ""))
    for before, after in [("999", "998"), ("18440-18447", "11111"), ("100.64.0.0/10", "100.64.0.0/32"),
                          ("counter drop", "accept"), ("53", "8765")]:
        with pytest.raises(baseline.ProductionAnalysisError):
            baseline.validate_linux_egress_nftables(rules.replace(before, after))


@pytest.fixture
def codex_root():
    # Exercise the real path policy on a writable permitted path, without patching it away.
    for parent in (Path.home(), Path.cwd(), Path(os.environ.get("RUNNER_TOOL_CACHE", "/opt")), Path(tempfile.gettempdir()).resolve()):
        try:
            baseline._validate_restricted_entrypoint_path(str(parent / "codex"))
        except baseline.ProductionAnalysisError:
            continue
        if parent.is_dir() and os.access(parent, os.W_OK):
            with tempfile.TemporaryDirectory(prefix=".om-codex-", dir=parent) as directory:
                yield Path(directory)
            return
    pytest.skip("No writable directory permitted by the host executable path policy")


def test_codex_discovery_cache_and_incompatibility(codex_root, monkeypatch):
    binary = codex_root / "codex"
    binary.write_text("fake executable")
    binary.chmod(0o755)
    calls = []
    def probe(argv, **kwargs):
        calls.append(argv)
        assert kwargs["env"] == {"PATH": "/usr/local/bin:/usr/bin:/bin"}
        output = b"codex-cli 9.9" if argv[-1] == "--version" else " ".join(baseline._CODEX_REQUIRED_FLAGS).encode()
        return subprocess.CompletedProcess(argv, 0, stdout=output)
    monkeypatch.setattr(baseline.subprocess, "run", probe)
    monkeypatch.setenv("OM_ANALYSIS_CODEX_BIN", str(binary))
    assert baseline.resolve_host_codex_binary() == str(binary)
    baseline.resolve_host_codex_binary()
    assert len(calls) == 2
    binary.write_text("changed executable")
    baseline.resolve_host_codex_binary()
    assert len(calls) == 4
    monkeypatch.setattr(baseline.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=b"incompatible"))
    binary.write_text("bad executable now")
    with pytest.raises(baseline.ProductionAnalysisError, match="CODEX_COMPATIBILITY_FAILED"):
        baseline.resolve_host_codex_binary()


@pytest.mark.parametrize("stream", [False, True])
def test_worker_adapter_proxy_roundtrip_and_isolation(tmp_path, codex_root, monkeypatch, stream):
    payload = _valid_result_v1()
    result_text = json.dumps(payload)
    upstream = FakeModelUpstreamServer(expected_upstream_token=TEST_UPSTREAM_SECRET, handler=lambda req: (
        200, {"Content-Type": "application/json"}, json.dumps({
            "id": "offline", "object": "chat.completion", "model": "deepseek-chat",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": result_text}, "finish_reason": "stop"}],
        }).encode()))
    host, port = upstream.start()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-enter-worker")
    fake = codex_root / "fake_codex"
    fake.write_text(f'''#!{sys.executable}
import os,sys,json,http.client
from urllib.parse import urlsplit
from pathlib import Path
assert 'DEEPSEEK_API_KEY' not in os.environ
assert 'must-not-enter-worker' not in json.dumps(dict(os.environ))
assert os.environ['CODEX_HOME'] == os.environ['CODEX_SQLITE_HOME']
for key in ('HOME','CODEX_HOME','TMPDIR'):
    Path(os.environ[key], 'scratch-write').write_text('ok')
prompt=sys.stdin.read()
assert '--- REQUIRED JSON SCHEMA (om.analysis.result.v1) ---' in prompt
assert '--- TASK INPUT JSON (om.analysis.request.v1) ---' in prompt
assert os.environ['CODEX_API_KEY'] == os.environ['OPENAI_API_KEY']
assert os.environ['LC_ALL'] == 'C' and os.environ['RUST_BACKTRACE'] == '0'
assert sys.argv[1:4] == ['exec', '-c', 'model_provider="omprod"']
assert 'base_url="'+os.environ['OPENAI_BASE_URL']+'"' in sys.argv[5]
assert 'supports_websockets=false' in sys.argv[5]
u=urlsplit(os.environ['OPENAI_BASE_URL'])
c=http.client.HTTPConnection(u.hostname,u.port,timeout=5)
body=json.dumps({{"model":"deepseek-chat","input":"Analyze snapshot","stream":{stream!r}}}).encode()
c.request('POST','/v1/responses',body=iter([body]) if {stream!r} else body,
          headers={{'Authorization':'Bearer '+os.environ['OPENAI_API_KEY'],'Content-Type':'application/json'}},encode_chunked={stream!r})
r=c.getresponse(); raw=r.read(); assert r.status==200,(r.status,raw)
if {stream!r}:
    events=[json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: {{')]
    response=next(e['response'] for e in events if e.get('type')=='response.completed')
else:
    response=json.loads(raw)
text=''.join(c['text'] for item in response['output'] if item.get('type')=='message' for c in item['content'] if c.get('type')=='output_text')
Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text(text)
''')
    fake.chmod(0o755)
    try:
        with tempfile.TemporaryDirectory(prefix="om-light-", dir="/tmp") as short:
            config = ProductionAdapterConfig(
                unit_config=_sample_unit_config(), codex_bin=str(fake), jobs_dir=Path(short)/"jobs",
                allowed_models=frozenset({"deepseek-chat"}), upstream=UpstreamEndpointConfig(
                    provider_protocol="deepseek_chat_completions", scheme="http", host=host, port=port,
                    path="/v1/chat/completions", allowed_hosts=frozenset({host}), allow_insecure_loopback_http=True))
            def executor(ctx):
                scratch = ctx.out_dir.parent / "scratch"
                scratch.mkdir()
                code = run_worker(input_dir=ctx.input_file.parent, out_dir=ctx.out_dir, scratch_dir=scratch,
                                  socket_path=ctx.socket_path)
                assert [p.name for p in ctx.out_dir.iterdir()] == ["result.json"]
                assert TEST_UPSTREAM_SECRET not in ctx.runtime_file.read_text()
                return SandboxExecutionResult(code)
            adapter = ProductionModeBAdapter(config, credential_provider=lambda: TEST_UPSTREAM_SECRET, executor=executor)
            outcome = adapter.run_single_task(ProductionTaskRequest(RUN_ID,"weekly",SCOPE_US_A,SNAPSHOT_SHA,SNAPSHOT_OBJ,"deepseek-chat"))
            assert outcome.ok, outcome.reason_code
            assert outcome.result_payload == payload
            assert outcome.audit.result_sha256 == hashlib.sha256(result_text.encode()).hexdigest()
            assert outcome.audit.cleanup_ok
            assert not (config.jobs_dir / RUN_ID).exists()
    finally:
        upstream.stop()


def test_worker_nonzero_exit_and_busy_port(tmp_path):
    args = _stage_worker(tmp_path, "import sys; sys.exit(7)")
    input_dir, out_dir, scratch = (args[key] for key in ("input_dir", "out_dir", "scratch_dir"))
    with socket.socket() as occupied:
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", 18443))
        occupied.listen()
        assert run_worker(input_dir=input_dir, out_dir=out_dir, scratch_dir=scratch,
                          socket_path=tmp_path / "unused.sock") == 7
    assert [p.name for p in out_dir.iterdir()] == [".worker_diag.json"]
    assert json.loads((out_dir / ".worker_diag.json").read_bytes())["child_returncode"] == 7
    with socket.socket() as reusable:
        reusable.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        reusable.bind(("127.0.0.1", 18444))


@pytest.mark.parametrize("architecture,package_name,triple", [
    ("x86_64", "codex-linux-x64", "x86_64-unknown-linux-musl"),
    ("aarch64", "codex-linux-arm64", "aarch64-unknown-linux-musl"),
])
@pytest.mark.parametrize("layout", ["vendor", "nested", "hoisted"])
def test_real_npm_native_layouts(codex_root, monkeypatch, architecture, package_name, triple, layout):
    import platform
    monkeypatch.setattr(platform, "machine", lambda: architecture)
    package = codex_root / "@openai" / "codex"
    wrapper = package / "bin" / "codex.js"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("must never execute this JS wrapper")
    if layout == "vendor":
        native = package / "vendor" / triple / "bin" / "codex"
    else:
        owner = package / "node_modules" / "@openai" if layout == "nested" else package.parent
        native = owner / package_name / "vendor" / triple / "codex" / "codex"
    native.parent.mkdir(parents=True)
    native.write_text(f"#!{sys.executable}\nimport sys\nprint('codex-cli offline' if sys.argv[-1] == '--version' else {' '.join(baseline._CODEX_REQUIRED_FLAGS)!r})\n")
    native.chmod(0o755)
    command = codex_root / "codex"
    command.symlink_to(wrapper)
    monkeypatch.setenv("OM_ANALYSIS_CODEX_BIN", str(command))
    assert baseline.resolve_host_codex_binary() == str(native.resolve())
    assert baseline.resolve_host_codex_binary(str(native)) == str(native.resolve())
    assert not hasattr(_sample_unit_config(), "codex_bin")


@pytest.mark.parametrize("path", ["relative/codex", "/opt/@PLACEHOLDER@/codex", "/opt/../bin/codex", "/opt/bad name/codex", "/opt/bad\nname/codex"])
def test_codex_invalid_candidate_paths_rejected_without_probe(path, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("Invalid paths must be rejected before executing anything")
    monkeypatch.setattr(baseline.subprocess, "run", unexpected_probe)
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.resolve_host_codex_binary(path)


def test_codex_symlink_to_home_rejected(codex_root):
    command = codex_root / "codex"
    command.symlink_to("/home/example/codex")
    with pytest.raises(baseline.ProductionAnalysisError, match="INVALID_ENTRYPOINT_PATH"):
        baseline.resolve_host_codex_binary(str(command))


@pytest.mark.parametrize("tasks", ["infinity", "", "-1", "+4", "4.0", "0", "64\nTasksMax=64"])
@pytest.mark.parametrize("explicit_config", [False, True])
def test_tasks_max_errors_are_structured(tasks, explicit_config):
    config = _sample_unit_config()
    service = baseline.render_production_mode_b_service_unit(config).replace("TasksMax=64", "TasksMax=" + tasks)
    with pytest.raises(baseline.ProductionAnalysisError, match="INVALID_RESOURCE_LIMIT"):
        baseline.validate_production_mode_b_service_unit(service, config=config if explicit_config else None)


def test_custom_codex_does_not_require_default_readonly_path():
    config = replace(_sample_unit_config(), python_bin="/usr/local/bin/python3")
    text = baseline.render_production_mode_b_service_unit(config)
    service = baseline.validate_production_mode_b_service_unit(text, config=config)
    assert "ReadOnlyPaths" not in service
    assert "/usr/local/bin/codex" not in text
    assert service["ProtectSystem"] == ["strict"]
    assert service["ExecStart"][0].startswith("/usr/local/bin/python3 -I -B")


def test_real_tcp_half_close_preserves_complete_upstream_response():
    response_body = b"half-close-response:" + b"r" * (1024 * 1024)
    response = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(response_body)).encode() + b"\r\n\r\n" + response_body
    errors = []
    request = b"POST /v1/responses HTTP/1.1\r\nContent-Length: 2\r\n\r\n{}"
    with tempfile.TemporaryDirectory(prefix="om-half-", dir="/tmp") as directory:
        path = str(Path(directory) / "model.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            listener.listen()
            listener.settimeout(5)
            def upstream():
                try:
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(5)
                        received = bytearray()
                        while chunk := connection.recv(65536):
                            received.extend(chunk)
                        assert bytes(received) == request
                        connection.sendall(response)
                except BaseException as exc:
                    errors.append(exc)
            upstream_thread = threading.Thread(target=upstream)
            upstream_thread.start()
            bridge = worker_entry._Bridge(("127.0.0.1", 0), worker_entry._Relay)
            bridge.uds_path = path
            bridge.stopping = threading.Event()
            bridge_thread = threading.Thread(target=bridge.serve_forever)
            bridge_thread.start()
            try:
                with socket.create_connection(bridge.server_address, timeout=5) as client:
                    client.sendall(request)
                    client.shutdown(socket.SHUT_WR)
                    received = bytearray()
                    while chunk := client.recv(65536):
                        received.extend(chunk)
                assert bytes(received) == response
            finally:
                bridge.stopping.set()
                bridge.shutdown()
                bridge.server_close()
                bridge_thread.join(timeout=5)
                upstream_thread.join(timeout=5)
            assert bridge.snapshot() == dict(accepted_conns=1, uds_connect_errors=0, forwarded_bytes=len(request)+len(response))
            assert not upstream_thread.is_alive()
            assert errors == [], f"upstream must not encounter BrokenPipeError or truncated requests: {errors}"


def _stage_worker(directory, code):
    input_dir, out_dir, scratch = (directory / part for part in ("input", "out", "scratch"))
    for path in (input_dir, out_dir, scratch):
        path.mkdir()
    (input_dir / "request.json").write_text('{}')
    (input_dir / "result.schema.json").write_text('{}')
    (input_dir / "runtime.json").write_text(json.dumps({
        "scope": SCOPE_US_A, "dummy_client_token": "dummy-test", "run_id": RUN_ID, "kind": "weekly", "snapshot_sha256": SNAPSHOT_SHA,
        "codex_argv": [sys.executable, str(directory / "fake_codex.py"), "exec", "--output-schema", "schema", "--output-last-message", "result"],
    }))
    (directory / "fake_codex.py").write_text(code)
    return dict(input_dir=input_dir, out_dir=out_dir, scratch_dir=scratch, socket_path=directory / "unused.sock")


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_pending_output_removed_on_publish_failure(tmp_path, monkeypatch, operation):
    args = _stage_worker(tmp_path, "import sys; from pathlib import Path; Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{}')")
    def fail(*args):
        raise OSError("synthetic publication failure")
    monkeypatch.setattr(worker_entry.os, operation, fail)
    with pytest.raises(OSError, match="synthetic publication failure"):
        run_worker(**args)
    assert list(args["out_dir"].iterdir()) == []


def test_child_signal_exit_normalized_and_handler_restored(tmp_path):
    args = _stage_worker(tmp_path, "import os,signal; os.kill(os.getpid(), signal.SIGTERM)")
    previous = signal.getsignal(signal.SIGTERM)
    assert run_worker(**args) == 143
    assert signal.getsignal(signal.SIGTERM) == previous
    assert [p.name for p in args["out_dir"].iterdir()] == [".worker_diag.json"]


@pytest.mark.parametrize("ignore_term", [False, True])
def test_worker_sigterm_reaps_child_process(tmp_path, ignore_term):
    code = ("import os,signal; from pathlib import Path; "
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
            + "Path('child.pid').write_text(str(os.getpid())); signal.pause()")
    args = _stage_worker(tmp_path, code)
    command = [sys.executable, "-I", "-B", str(Path(worker_entry.__file__).resolve())]
    for option, value in args.items():
        command.extend(["--" + option.replace("_", "-").replace("socket-path", "socket"), str(value)])
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    pid = None
    try:
        marker = args["scratch_dir"] / "child.pid"
        deadline = time.monotonic() + 10
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), process.communicate(timeout=5)
        pid = int(marker.read_text())
        process.terminate()
        stdout, stderr = process.communicate(timeout=4.5)
        assert process.returncode == 143, (stdout, stderr)
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert [p.name for p in args["out_dir"].iterdir()] == [".worker_diag.json"]
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
        if pid is not None:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass



def test_sigterm_during_bridge_cleanup_finishes_cleanup(tmp_path, monkeypatch):
    args = _stage_worker(tmp_path, "import sys; sys.exit(7)")
    previous = signal.getsignal(signal.SIGTERM)
    shutdown = worker_entry._Bridge.shutdown
    def terminate_during_shutdown(bridge):
        os.kill(os.getpid(), signal.SIGTERM)
        shutdown(bridge)
    monkeypatch.setattr(worker_entry._Bridge, "shutdown", terminate_during_shutdown)
    assert run_worker(**args) == 143
    assert signal.getsignal(signal.SIGTERM) == previous
    assert [p.name for p in args["out_dir"].iterdir()] == [".worker_diag.json"]


def test_udp_dns_bind_zero_policy_and_optional_sensitive_roots():
    config = replace(_sample_unit_config(), proxy_socket_host_root="/run/om-analysis-proxy")
    text = baseline.render_production_mode_b_service_unit(config)
    service = baseline.validate_production_mode_b_service_unit(text, config=config)
    # systemd's port-zero match needs a protocol-wide allow, not an ephemeral port range.
    assert service["SocketBindAllow"] == ["ipv4:tcp:18440-18447", "ipv4:udp"]
    assert service["SocketBindDeny"] == ["any"]
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.validate_production_mode_b_service_unit(text.replace("SocketBindAllow=ipv4:udp\n", ""), config=config)
    hidden = service["InaccessiblePaths"][0].split()
    for path in baseline._SENSITIVE_PATHS.split():
        assert "-" + path in hidden
    assert "/var/lib/om-analysis/jobs" in hidden
    assert "/run/om-analysis-proxy" in hidden
    assert "-/run/om-analysis-proxy" not in hidden
    assert service["BindPaths"][1] == "/run/om-analysis-proxy/%i/proxy:/var/lib/om-analysis/mnt/proxy:norbind"
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.validate_production_mode_b_service_unit(text.replace(" /run/om-analysis-proxy\n", "\n"), config=config)
    assert "meta l4proto { udp, tcp } th dport 53 accept" in baseline.render_linux_egress_nftables()


@pytest.mark.parametrize("change", [
    lambda text: text.replace("PartOf=omanalysis.slice\n", ""),
    lambda text: text.replace("PartOf=omanalysis.slice", "PartOf=other.slice"),
    lambda text: text + "[Install]\nWantedBy=multi-user.target\n",
    lambda text: text + "[Unexpected]\nFlag=yes\n",
    lambda text: text.replace("[Service]", "[Unit]\n[Service]"),
])
def test_full_unit_sections_reject_changes(change):
    text = baseline.render_production_mode_b_service_unit(_sample_unit_config())
    with pytest.raises(baseline.ProductionAnalysisError):
        baseline.validate_production_mode_b_service_unit(change(text))


@pytest.mark.parametrize("explicit_config", [True, False])
def test_expected_zero_port_is_not_defaulted(explicit_config):
    config = _sample_unit_config()
    with pytest.raises(baseline.ProductionAnalysisError, match="INVALID_LOOPBACK_PORT"):
        baseline.validate_production_mode_b_service_unit(baseline.render_production_mode_b_service_unit(config),
            expected_loopback_port=0, config=config if explicit_config else None)


@pytest.mark.parametrize("mode", ["path", "env", "global_env", "whitespace"])
def test_factory_to_default_systemctl_chain_discovers_codex(codex_root, monkeypatch, mode):
    from src.application.analysis import production_adapter, live_runtime
    from src.application.analysis.live_runtime import build_default_production_adapter, build_prompt_analysis_request
    binary = codex_root / "codex"
    binary.write_text("offline native stand-in")
    binary.chmod(0o755)
    monkeypatch.setattr(production_adapter.sys, "platform", "linux")
    env = {}
    monkeypatch.delenv("OM_ANALYSIS_CODEX_BIN", raising=False)
    if mode == "env":
        env["OM_ANALYSIS_CODEX_BIN"] = str(binary)
    elif mode == "global_env":
        monkeypatch.setenv("OM_ANALYSIS_CODEX_BIN", str(binary))
    elif mode == "whitespace":
        env = {key: "   " for key in ("OM_ANALYSIS_CODEX_BIN", "OM_ANALYSIS_PYTHON_BIN", "OM_ANALYSIS_UNIT_TEMPLATE", "OM_ANALYSIS_JOBS_DIR")}
        monkeypatch.setenv("OM_ANALYSIS_CODEX_BIN", "   ")
    monkeypatch.setattr(baseline.shutil, "which", lambda name: str(binary))
    def offline_probe(argv, **kwargs):
        # Only metadata probes and the cleanup systemctl calls are allowed here.
        if argv[0] == str(binary):
            result = b"codex-cli offline" if argv[-1] == "--version" else " ".join(baseline._CODEX_REQUIRED_FLAGS).encode()
            return subprocess.CompletedProcess(argv, 0, stdout=result)
        assert "systemctl" in argv or "/usr/bin/systemctl" in argv
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(baseline.subprocess, "run", offline_probe)
    adapter = build_default_production_adapter(environ=env, credential_provider=lambda: "unused")
    assert adapter.config.codex_bin == (str(binary) if mode == "env" else None)
    assert not hasattr(adapter.config.unit_config, "codex_bin")
    assert adapter.config.unit_config.python_bin == "/usr/bin/python3"
    with tempfile.TemporaryDirectory(prefix="om-chain-", dir="/tmp") as directory:
        # Relocate only task staging for the offline run; the production executor remains selected.
        adapter.config = replace(adapter.config, jobs_dir=Path(directory)/"jobs", require_sandbox_gid=False)
        calls = []
        class CompletedSystemctl:
            def __init__(self, argv, **kwargs):
                calls.append(argv)
                assert "systemctl" in argv or "/usr/bin/systemctl" in argv
                runtime = json.loads((adapter.config.jobs_dir / RUN_ID / "input" / "runtime.json").read_bytes())
                assert runtime["codex_argv"][0] == str(binary)
                assert set(runtime) == {"run_id", "kind", "scope", "snapshot_sha256", "model_id", "dummy_client_token", "codex_argv"}
            def poll(self):
                return 1
        monkeypatch.setattr(production_adapter.subprocess, "Popen", CompletedSystemctl)
        outcome = adapter.run_single_task(build_prompt_analysis_request(question="offline", run_id=RUN_ID))
        assert outcome.reason_code == "ADAPTER_SANDBOX_NONZERO_EXIT"
        assert len(calls) == 1
        assert not (adapter.config.jobs_dir / RUN_ID).exists()


def test_python_override_requires_installing_unit_not_fake_runtime_switch():
    from src.application.analysis.live_runtime import build_default_production_adapter
    with pytest.raises(baseline.ProductionAnalysisError, match="ANALYSIS_PYTHON_REQUIRES_UNIT_INSTALL"):
        build_default_production_adapter(environ={"OM_ANALYSIS_PYTHON_BIN": "/usr/local/bin/python3"})
    adapter = build_default_production_adapter(environ={"OM_ANALYSIS_PYTHON_BIN": " /usr/bin/python3 "})
    with pytest.raises(baseline.ProductionAnalysisError, match="INVALID_ENTRYPOINT_PATH"):
        replace(adapter.config, codex_bin="/root/codex").validate()


@pytest.mark.parametrize("invalid", ["missing_argv", "missing_schema", "missing_output"])
def test_worker_invalid_handoff_does_not_acquire_bridge(tmp_path, monkeypatch, invalid):
    args = _stage_worker(tmp_path, "import sys; sys.exit(0)")
    file = args["input_dir"] / "runtime.json"
    runtime = json.loads(file.read_text())
    if invalid == "missing_argv":
        del runtime["codex_argv"]
    else:
        flag = "--output-schema" if invalid == "missing_schema" else "--output-last-message"
        index = runtime["codex_argv"].index(flag)
        del runtime["codex_argv"][index:index+2]
    file.write_text(json.dumps(runtime))
    def unexpected_bridge(*args):
        pytest.fail("Malformed handoff acquired a listening socket")
    monkeypatch.setattr(worker_entry, "_Bridge", unexpected_bridge)
    with pytest.raises((KeyError, ValueError)):
        run_worker(**args)


@pytest.mark.parametrize("expected_status", [400, 403])
def test_large_upload_receives_early_proxy_error(expected_status):
    import http.client
    from src.application.analysis.uds_auth_proxy import UdsAuthProxyServer, ProductionProxyRunAuth
    with tempfile.TemporaryDirectory(prefix="om-reject-", dir="/tmp") as directory:
        path = Path(directory) / "model.sock"
        def no_upstream():
            pytest.fail("Rejected request must not use upstream credentials or network")
        auth = ProductionProxyRunAuth(run_id=RUN_ID, allowed_models=frozenset({"deepseek-chat"}),
                                     dummy_client_token="dummy-valid", max_request_bytes=524288)
        proxy = UdsAuthProxyServer(socket_path=path, run_auth=auth,
            upstream=UpstreamEndpointConfig(provider_protocol="deepseek_chat_completions", host="api.deepseek.com", path="/v1/chat/completions"),
            credential_provider=no_upstream)
        proxy.start()
        bridge = worker_entry._Bridge(("127.0.0.1", 0), worker_entry._Relay)
        bridge.uds_path = str(path)
        bridge.stopping = threading.Event()
        thread = threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": 0.1})
        thread.start()
        try:
            with socket.create_connection(bridge.server_address, timeout=5) as client:
                token = "dummy-invalid" if expected_status == 403 else "dummy-valid"
                length = 524288 if expected_status == 403 else 524289
                headers = (f"POST /v1/responses HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {token}\r\n"
                           f"Content-Length: {length}\r\nContent-Type: application/json\r\n\r\n").encode()
                try:
                    client.sendall(headers + b"x" * length)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                response = http.client.HTTPResponse(client)
                response.begin()
                body = json.loads(response.read())
                assert response.status == expected_status
                assert body["error"]["code"] == ("PROXY_CLIENT_AUTH_INVALID" if expected_status == 403 else "PROXY_REQUEST_SIZE_INVALID")
            assert auth.upstream_forwarded_count == 0
        finally:
            bridge.stopping.set()
            bridge.shutdown()
            bridge.server_close()
            thread.join()
            proxy.stop()


def test_codex_cache_invalidated_by_atomic_same_metadata_replacement(codex_root, monkeypatch):
    binary = codex_root / "codex"
    binary.write_text("first version")
    binary.chmod(0o755)
    calls = []
    def probe(argv, **kwargs):
        calls.append(argv)
        data = b"codex-cli offline" if argv[-1] == "--version" else " ".join(baseline._CODEX_REQUIRED_FLAGS).encode()
        return subprocess.CompletedProcess(argv, 0, stdout=data)
    monkeypatch.setattr(baseline.subprocess, "run", probe)
    baseline.resolve_host_codex_binary(str(binary))
    original = binary.stat()
    replacement = codex_root / "replacement"
    replacement.write_text("other version")
    replacement.chmod(0o755)
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    os.replace(replacement, binary)
    assert binary.stat().st_ino != original.st_ino
    baseline.resolve_host_codex_binary(str(binary))
    assert len(calls) == 4


def test_codex_linux_permissions_must_allow_sandbox_identity(codex_root, monkeypatch):
    binary = codex_root / "codex"
    binary.write_text("fake")
    binary.chmod(0o700)
    monkeypatch.setattr(baseline.sys, "platform", "linux")
    def unexpected(*a, **kw):
        pytest.fail("Sandbox-inaccessible binary must not be probed")
    monkeypatch.setattr(baseline.subprocess, "run", unexpected)
    with pytest.raises(baseline.ProductionAnalysisError, match="CODEX_COMPATIBILITY_FAILED"):
        baseline.resolve_host_codex_binary(str(binary))


def test_bridge_thread_start_failure_closes_listener(tmp_path, monkeypatch):
    args = _stage_worker(tmp_path, "import sys; sys.exit(7)")
    original_handler = signal.getsignal(signal.SIGTERM)
    listeners = []
    bridge_class = worker_entry._Bridge
    def create(*args):
        server = bridge_class(*args)
        listeners.append(server)
        return server
    def fail_start(thread):
        raise RuntimeError("synthetic thread startup failure")
    monkeypatch.setattr(worker_entry, "_Bridge", create)
    monkeypatch.setattr(worker_entry.threading.Thread, "start", fail_start)
    with pytest.raises(RuntimeError, match="synthetic thread startup failure"):
        run_worker(**args)
    assert len(listeners) == 1
    assert listeners[0].socket.fileno() == -1
    assert signal.getsignal(signal.SIGTERM) == original_handler


@pytest.mark.parametrize("unit_text", [None, 123, b"[Unit]\n[Service]\n", "", "   \n"])
def test_unit_invalid_text_has_structured_error(unit_text):
    with pytest.raises(baseline.ProductionAnalysisError) as error:
        baseline.validate_production_mode_b_service_unit(unit_text)
    assert error.value.code == "EMPTY_UNIT_TEXT"


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_cli_large_delayed_stdin_has_no_pipe_deadlock(tmp_path, cancel):
    payload = b'{"input":"' + b"x" * (131072 - len(b'{"input":""}')) + b'"}'
    assert len(payload) == 131072
    expected_digest = hashlib.sha256(payload).hexdigest()
    code = ("import sys,time,json,hashlib; from pathlib import Path; "
            "Path('started').write_text('ready'); time.sleep(0.25); "
            "data=sys.stdin.buffer.read().split(b'--- TASK INPUT JSON (om.analysis.request.v1) ---\\n',1)[1]; "
            f"assert len(data)==131072; assert hashlib.sha256(data).hexdigest()=={expected_digest!r}; "
            "result=Path(sys.argv[sys.argv.index('--output-last-message')+1]); "
            "result.write_text(json.dumps({'length':len(data),'sha256':hashlib.sha256(data).hexdigest()}))")
    args = _stage_worker(tmp_path, code)
    (args["input_dir"] / "request.json").write_bytes(payload)
    command = [sys.executable, "-I", "-B", str(Path(worker_entry.__file__).resolve())]
    for option, value in args.items():
        command.extend(["--" + option.replace("_", "-").replace("socket-path", "socket"), str(value)])
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        if cancel:
            deadline = time.monotonic() + 5
            while not (args["scratch_dir"] / "started").exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (args["scratch_dir"] / "started").exists()
            process.terminate()
        try:
            assert process.wait(timeout=4.5) == (143 if cancel else 0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            pytest.fail("128 KiB delayed stdin did not finish before the worker deadline")
    if cancel:
        assert [p.name for p in args["out_dir"].iterdir()] == [".worker_diag.json"]
    else:
        assert json.loads((args["out_dir"] / "result.json").read_bytes()) == {"length": 131072, "sha256": expected_digest}
        assert sorted(path.name for path in args["out_dir"].iterdir()) == ["result.json"]


@pytest.mark.parametrize('key', ['run_id', 'kind', 'snapshot_sha256'])
@pytest.mark.parametrize('control', ['\n', '\r', '\x00', '\x1b'])
def test_prompt_rejects_control_metadata_before_launch(tmp_path, monkeypatch, key, control):
    args = _stage_worker(tmp_path, 'raise AssertionError("must not launch")')
    path = args['input_dir'] / 'runtime.json'
    runtime = json.loads(path.read_bytes())
    runtime[key] += control
    path.write_text(json.dumps(runtime))
    monkeypatch.setattr(worker_entry, '_Bridge', lambda *a: pytest.fail('invalid prompt acquired socket'))
    with pytest.raises(ValueError, match='runtime prompt metadata'):
        run_worker(**args)
    assert not (args['scratch_dir'] / 'prompt.txt').exists()


def test_prompt_exact_schema_request_and_permissions(tmp_path):
    args = _stage_worker(tmp_path, "import sys; sys.exit(7)")
    schema = b'{"schema":"verbatim schema"}\n'
    request = b'{"business":"verbatim request"}\n'
    (args['input_dir'] / 'result.schema.json').write_bytes(schema)
    (args['input_dir'] / 'request.json').write_bytes(request)
    assert run_worker(**args) == 7
    path = args['scratch_dir'] / 'prompt.txt'
    data = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    header = data.split(b'into the result:\n')[1].split(b'\n---')[0]
    assert json.loads(header)['scope'] == SCOPE_US_A
    for rule in (b'no numerical facts', b'"findings": []', b'"evidence_refs": []', b'ASCII patterns',
                 b'at least one limitations', b'never a string array'):
        assert rule in data
    for value in (RUN_ID, 'weekly', SNAPSHOT_SHA):
        assert value.encode() in data
    assert data.endswith(b'--- REQUIRED JSON SCHEMA (om.analysis.result.v1) ---\n' + schema +
                         b'\n--- TASK INPUT JSON (om.analysis.request.v1) ---\n' + request)


def test_failure_diagnostic_bounded_redaction_and_uds_counter(tmp_path):
    code = '''import os,sys,socket
from urllib.parse import urlsplit
u=urlsplit(os.environ['OPENAI_BASE_URL'])
with socket.create_connection((u.hostname,u.port)) as s:
    s.recv(1)
private='business-private-prompt-response'
for stream in (sys.stdout,sys.stderr):
    stream.write(('Error: '+os.environ['OPENAI_API_KEY']+' Bearer secret-bearer sk-secret '+private+'\\n')*4000)
    stream.flush()
sys.exit(7)
'''
    args = _stage_worker(tmp_path, code)
    assert run_worker(**args) == 7
    raw = (args['out_dir'] / '.worker_diag.json').read_bytes()
    for secret in (b'dummy-test', b'Bearer', b'sk-secret', b'business-private-prompt-response', b'secret-bearer'):
        assert secret not in raw
    diag = json.loads(raw)
    assert diag == dict(child_returncode=7, terminated=False, bridge_accepted_conns=1,
                        bridge_uds_errors=1, bridge_forwarded_bytes=0, error_summary='child_error')
    assert len(diag['error_summary'].encode()) <= 512
    assert [p.name for p in args['out_dir'].iterdir()] == ['.worker_diag.json']


@pytest.mark.parametrize('timeout', [False, True])
def test_adapter_reads_diag_after_cleanup_and_removes_job(codex_root, timeout):
    fake = codex_root / 'codex'
    fake.write_text('fake')
    fake.chmod(0o755)
    diag = dict(child_returncode=-15, terminated=True, bridge_accepted_conns=2,
                bridge_uds_errors=0, bridge_forwarded_bytes=1024, error_summary='turn_failed')
    with tempfile.TemporaryDirectory(prefix='om-diag-', dir='/tmp') as short:
        config = ProductionAdapterConfig(unit_config=_sample_unit_config(), codex_bin=str(fake),
            jobs_dir=Path(short)/'jobs', allowed_models=frozenset({'deepseek-chat'}),
            upstream=UpstreamEndpointConfig(provider_protocol='deepseek_chat_completions',
                scheme='http', host='127.0.0.1', port=1, path='/v1/chat/completions',
                allowed_hosts=frozenset({'127.0.0.1'}), allow_insecure_loopback_http=True))
        def cleanup(ctx):
            (ctx.out_dir / '.worker_diag.json').write_text(json.dumps(diag))
        adapter = ProductionModeBAdapter(config, credential_provider=lambda: TEST_UPSTREAM_SECRET,
            executor=lambda ctx: SandboxExecutionResult(None if timeout else 7, timed_out=timeout),
            cleanup_executor=cleanup)
        outcome = adapter.run_single_task(ProductionTaskRequest(RUN_ID, 'weekly', SCOPE_US_A,
            SNAPSHOT_SHA, SNAPSHOT_OBJ, 'deepseek-chat'))
        assert not outcome.ok
        assert outcome.audit.to_dict()['worker_diag'] == diag
        assert outcome.audit.cleanup_ok
        assert not (config.jobs_dir / RUN_ID).exists()


@pytest.mark.parametrize('bad', ['symlink', 'fifo', 'nested', 'oversized', 'plaintext', 'negative_counter', 'extra'])
def test_adapter_rejects_untrusted_diagnostic(tmp_path, bad):
    from src.application.analysis.production_adapter import _read_worker_diagnostic, _inspect_out_directory
    diag = dict(child_returncode=7, terminated=False, bridge_accepted_conns=1,
                bridge_uds_errors=0, bridge_forwarded_bytes=42, error_summary='child_error')
    path = tmp_path / '.worker_diag.json'
    if bad == 'symlink':
        target = tmp_path / 'other'
        target.write_text(json.dumps(diag))
        path.symlink_to(target)
    elif bad == 'fifo':
        os.mkfifo(path)
    elif bad == 'nested':
        path.write_text('['*1500 + '0' + ']'*1500)
    else:
        if bad == 'plaintext':
            diag['error_summary'] = 'Bearer sk-private business plaintext'
        if bad == 'negative_counter':
            diag['bridge_forwarded_bytes'] = -1
        if bad == 'extra':
            diag['body'] = 'business plaintext'
        path.write_text('x'*4097 if bad == 'oversized' else json.dumps(diag))
    assert _read_worker_diagnostic(tmp_path) is None
    assert _inspect_out_directory(tmp_path)  # Success still rejects every diagnostic file.


def _real_codex_smoke_tools():
    candidate = shutil.which('codex')
    if candidate is None:
        pytest.skip('codex is not installed')
    sandbox = shutil.which('sandbox-exec')
    if sandbox is None:
        pytest.skip('OS network sandbox (sandbox-exec) is unavailable on this platform')
    binary = Path(candidate).resolve()
    if binary.suffix == '.js':
        import platform
        machine = {'arm64': 'aarch64', 'amd64': 'x86_64'}.get(platform.machine(), platform.machine())
        target = {
            ('darwin', 'aarch64'): ('aarch64-apple-darwin', 'codex-darwin-arm64'),
            ('darwin', 'x86_64'): ('x86_64-apple-darwin', 'codex-darwin-x64'),
            ('linux', 'aarch64'): ('aarch64-unknown-linux-musl', 'codex-linux-arm64'),
            ('linux', 'x86_64'): ('x86_64-unknown-linux-musl', 'codex-linux-x64'),
        }.get((sys.platform, machine))
        if target:
            triple, package_name = target
            package = binary.parent.parent
            for root in (package, package / 'node_modules' / '@openai' / package_name,
                         package.parent / package_name):
                for relative in ('bin/codex', 'codex/codex'):
                    native = root / 'vendor' / triple / relative
                    if native.is_file() and os.access(native, os.X_OK):
                        return str(native.resolve()), sandbox
        if shutil.which('node', path='/usr/local/bin:/usr/bin:/bin') is None:
            pytest.skip('npm codex native executable unresolved and node unavailable in worker PATH')
    return str(binary), sandbox


def test_real_codex_smoke_without_network_sandbox_skips(monkeypatch):
    monkeypatch.setattr(shutil, 'which', lambda name: '/unused/codex' if name == 'codex' else None)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('must not spawn without network sandbox'))
    with pytest.raises(pytest.skip.Exception, match='OS network sandbox'):
        _real_codex_smoke_tools()


@pytest.mark.parametrize('system,machine,triple,package_name', [
    ('darwin', 'arm64', 'aarch64-apple-darwin', 'codex-darwin-arm64'),
    ('darwin', 'x86_64', 'x86_64-apple-darwin', 'codex-darwin-x64'),
    ('linux', 'aarch64', 'aarch64-unknown-linux-musl', 'codex-linux-arm64'),
    ('linux', 'x86_64', 'x86_64-unknown-linux-musl', 'codex-linux-x64'),
])
@pytest.mark.parametrize('layout', ['vendor', 'nested', 'hoisted'])
def test_smoke_resolves_npm_native_binary(tmp_path, monkeypatch, system, machine, triple, package_name, layout):
    import platform
    monkeypatch.setattr(sys, 'platform', system)
    monkeypatch.setattr(platform, 'machine', lambda: machine)
    package = tmp_path / '@openai' / 'codex'
    wrapper = package / 'bin' / 'codex.js'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('#!/usr/bin/env node\n')
    command = tmp_path / 'codex'
    command.symlink_to(wrapper)
    owner = package if layout == 'vendor' else (
        package / 'node_modules' / '@openai' / package_name if layout == 'nested' else package.parent / package_name)
    native = owner / 'vendor' / triple / ('bin/codex' if layout == 'vendor' else 'codex/codex')
    native.parent.mkdir(parents=True)
    native.write_text('native placeholder; must not execute')
    native.chmod(0o755)
    monkeypatch.setattr(shutil, 'which', lambda name: str(command) if name == 'codex' else '/usr/bin/sandbox-exec')
    assert _real_codex_smoke_tools() == (str(native.resolve()), '/usr/bin/sandbox-exec')


def test_smoke_unresolved_npm_without_node_skips(tmp_path, monkeypatch):
    wrapper = tmp_path / 'codex.js'
    wrapper.write_text('#!/usr/bin/env node\n')
    def which(name, *, path=None):
        if name == 'node':
            assert path == '/usr/local/bin:/usr/bin:/bin'
            return None
        return str(wrapper) if name == 'codex' else '/usr/bin/sandbox-exec'
    monkeypatch.setattr(shutil, 'which', which)
    with pytest.raises(pytest.skip.Exception, match='node unavailable in worker PATH'):
        _real_codex_smoke_tools()


@pytest.mark.parametrize('operation', ['open', 'fsync', 'replace', 'unlink'])
@pytest.mark.parametrize('exit_code', [0, 7])
def test_diagnostic_oserror_preserves_worker_failure(tmp_path, monkeypatch, operation, exit_code):
    args = _stage_worker(tmp_path, f'import sys; sys.exit({exit_code})')
    if operation == 'unlink':
        original = Path.unlink
        def fail(path, *a, **kw):
            if path.name == '.worker_diag.json.pending':
                raise OSError('synthetic diagnostic cleanup failure')
            return original(path, *a, **kw)
        monkeypatch.setattr(Path, 'unlink', fail)
    else:
        original = getattr(worker_entry.os, operation)
        def fail(*a, **kw):
            if operation == 'fsync' or Path(a[0]).name == '.worker_diag.json.pending':
                raise OSError('synthetic diagnostic I/O failure')
            return original(*a, **kw)
        monkeypatch.setattr(worker_entry.os, operation, fail)
    previous = signal.getsignal(signal.SIGTERM)
    if exit_code == 0:
        with pytest.raises(ValueError, match='Codex did not write a regular result'):
            run_worker(**args)
    else:
        assert run_worker(**args) == exit_code
    assert signal.getsignal(signal.SIGTERM) == previous


@pytest.mark.parametrize('invalid', ['missing', 'symlink', 'directory'])
def test_zero_exit_without_regular_result_writes_diagnostic(tmp_path, invalid):
    setup = {
        'missing': '',
        'symlink': "from pathlib import Path; Path('result.json').symlink_to('missing')",
        'directory': "from pathlib import Path; Path('result.json').mkdir()",
    }[invalid]
    args = _stage_worker(tmp_path, setup)
    with pytest.raises(ValueError, match='Codex did not write a regular result'):
        run_worker(**args)
    assert [p.name for p in args['out_dir'].iterdir()] == ['.worker_diag.json']
    assert json.loads((args['out_dir'] / '.worker_diag.json').read_bytes()) == dict(
        child_returncode=0, terminated=False, bridge_accepted_conns=0,
        bridge_uds_errors=0, bridge_forwarded_bytes=0, error_summary='')


def test_real_codex_loopback_provider_smoke(tmp_path, capsys):
    binary, sandbox = _real_codex_smoke_tools()
    # Deny host fseventsd / SystemConfiguration Mach lookups so codex neither blocks on
    # parallel-test fseventsd contention nor routes loopback/plugin sync via a host proxy.
    deny_mach_rules = (
        '(deny mach-lookup'
        ' (global-name "com.apple.FSEvents")'
        ' (local-name "com.apple.FSEvents")'
        ' (global-name "com.apple.SystemConfiguration.configd"))'
    )
    deny_all_net_profile = f'(version 1)(allow default)(deny network-outbound){deny_mach_rules}'
    version = subprocess.run(
        [sandbox, '-p', deny_all_net_profile, binary, '--version'],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    # Warm the real `codex exec` runtime (Mach-O page-in, tokio/SQLite/app_server init)
    # in an isolated no-network sandbox before timing worker_entry's loopback POST smoke.
    # Omitting OPENAI_API_KEY terminates cleanly at turn start with zero retries.
    with tempfile.TemporaryDirectory(prefix='om-warm-', dir='/tmp') as warm_dir:
        warm_root = Path(warm_dir)
        for subdir in ('home', 'codex', 'tmp'):
            (warm_root / subdir).mkdir(mode=0o700, parents=True, exist_ok=True)
        warm_env = {
            'HOME': str(warm_root / 'home'),
            'CODEX_HOME': str(warm_root / 'codex'),
            'CODEX_SQLITE_HOME': str(warm_root / 'codex'),
            'TMPDIR': str(warm_root / 'tmp'),
            'PATH': '/usr/local/bin:/usr/bin:/bin',
            'LC_ALL': 'C',
            'RUST_BACKTRACE': '0',
        }
        subprocess.run(
            [
                sandbox, '-p', deny_all_net_profile, binary, 'exec',
                '-c', 'model_provider="omprod"',
                '-c', 'model_providers.omprod={name="OM Warmup",base_url="http://127.0.0.1:1/v1",env_key="OPENAI_API_KEY",wire_api="responses",request_max_retries=0,stream_max_retries=0,supports_websockets=false}',
                *baseline.PINNED_CODEX_BASELINE_FLAGS, '--skip-git-repo-check',
                '--sandbox', 'read-only', '--model', 'deepseek-chat', '-',
            ],
            input=b'warmup',
            env=warm_env,
            cwd=warm_dir,
            capture_output=True,
            timeout=20,
        )
    # Restrict loopback strictly to worker_entry's allowed bridge ports (18440-18447).
    bridge_port_rules = ''.join(
        f'(allow network-outbound (remote ip "localhost:{port}"))' for port in range(18440, 18448)
    )
    sandbox_profile = (
        f'(version 1)(allow default)(deny network-outbound){bridge_port_rules}{deny_mach_rules}'
    )
    with tempfile.TemporaryDirectory(prefix='om-real-', dir='/tmp') as short:
        directory = Path(short)
        args = _stage_worker(directory, '')
        runtime_path = args['input_dir'] / 'runtime.json'
        runtime = json.loads(runtime_path.read_bytes())
        runtime['codex_argv'] = [sandbox, '-p', sandbox_profile,
            binary, 'exec', *baseline.PINNED_CODEX_BASELINE_FLAGS, '--skip-git-repo-check',
            '--sandbox', 'read-only', '--output-schema', 'schema', '--output-last-message', 'result',
            '--model', 'deepseek-chat', '-']
        runtime_path.write_text(json.dumps(runtime))
        (args['input_dir'] / 'result.schema.json').write_text('{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"],"additionalProperties":false}')
        from http.server import BaseHTTPRequestHandler
        import socketserver
        seen = []
        start_box = [0.0]
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                seen.append((self.path, self.headers.get('Upgrade'), time.monotonic() - start_box[0]))
                body = b'{"error":{"message":"synthetic-stop","type":"diag"}}'
                self.send_response(400)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Connection', 'close')
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            def log_message(self, *args):
                pass
        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True
        socket_path = directory / 'model.sock'
        args['socket_path'] = socket_path
        with Server(str(socket_path), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
            thread.start()
            command = [sys.executable, '-I', '-B', str(Path(worker_entry.__file__).resolve())]
            for option, value in args.items():
                command.extend(['--'+option.replace('_', '-').replace('socket-path','socket'), str(value)])
            try:
                start_box[0] = time.monotonic()
                proc = subprocess.run(command, capture_output=True, timeout=8)
            finally:
                server.shutdown()
                thread.join()
        assert proc.returncode == 1, proc.stderr.decode()
        assert len(seen) == 1, seen
        assert seen[0][0:2] == ('/v1/responses', None)
        assert seen[0][2] < 5
        diag = json.loads((args['out_dir'] / '.worker_diag.json').read_bytes())
        assert diag['bridge_accepted_conns'] == 1 and diag['bridge_uds_errors'] == 0
        assert diag['bridge_forwarded_bytes'] > 0
        with capsys.disabled():
            print(f'REAL_CODEX_SMOKE: {version}; POST /v1/responses in {seen[0][2]:.3f}s; Upgrade=None; OS denies all non-loopback outbound')


@pytest.mark.parametrize("scope", [None, [], {}, {**SCOPE_US_A, "market": []},
                                   {**SCOPE_US_A, "as_of": "private\nvalue"},
                                   {**SCOPE_US_A, "extra-private-key": "private"}])
def test_prompt_rejects_invalid_scope_before_writing(tmp_path, scope):
    args = _stage_worker(tmp_path, "")
    runtime = json.loads((args['input_dir'] / 'runtime.json').read_bytes())
    runtime['scope'] = scope
    with pytest.raises(ValueError, match='runtime prompt metadata'):
        worker_entry._write_prompt(args['input_dir'], args['scratch_dir'], runtime)
    assert not (args['scratch_dir'] / 'prompt.txt').exists()
