"""Offline probes for the host-Codex light sandbox; no external services."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import socket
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
assert json.loads(sys.stdin.read())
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
    input_dir, out_dir, scratch = (tmp_path / p for p in ("input", "out", "scratch"))
    for path in (input_dir, out_dir, scratch):
        path.mkdir()
    (input_dir / "request.json").write_text('{}')
    (input_dir / "result.schema.json").write_text('{}')
    (input_dir / "runtime.json").write_text(json.dumps({
        "dummy_client_token": "dummy-test",
        "codex_argv": [sys.executable, "-c", "import sys; sys.exit(7)",
                       "--output-schema", "schema", "--output-last-message", "output"],
    }))
    with socket.socket() as occupied:
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", 18443))
        occupied.listen()
        assert run_worker(input_dir=input_dir, out_dir=out_dir, scratch_dir=scratch,
                          socket_path=tmp_path / "unused.sock") == 7
    assert list(out_dir.iterdir()) == []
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
            assert not upstream_thread.is_alive()
            assert errors == [], f"upstream must not encounter BrokenPipeError or truncated requests: {errors}"


def _stage_worker(directory, code):
    input_dir, out_dir, scratch = (directory / part for part in ("input", "out", "scratch"))
    for path in (input_dir, out_dir, scratch):
        path.mkdir()
    (input_dir / "request.json").write_text('{}')
    (input_dir / "result.schema.json").write_text('{}')
    (input_dir / "runtime.json").write_text(json.dumps({
        "dummy_client_token": "dummy-test",
        "codex_argv": [sys.executable, "-c", code, "--output-schema", "schema", "--output-last-message", "result"],
    }))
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
    assert list(args["out_dir"].iterdir()) == []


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
        assert list(args["out_dir"].iterdir()) == []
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
    assert list(args["out_dir"].iterdir()) == []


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
            "data=sys.stdin.buffer.read(); "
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
        assert list(args["out_dir"].iterdir()) == []
    else:
        assert json.loads((args["out_dir"] / "result.json").read_bytes()) == {"length": 131072, "sha256": expected_digest}
        assert sorted(path.name for path in args["out_dir"].iterdir()) == ["result.json"]
