"""Exercise the split target protocol without a timed run or an external machine."""

import io
import json
import os
import shlex
import signal
import socket
import struct
import sys
import tarfile
from contextlib import nullcontext
from socketserver import StreamRequestHandler, TCPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from harness import lifecycle, remote_target, target_contract, target_worker
from harness.__main__ import arguments
from harness.bundle_transfer import ROLES, archive_path
from harness.http import Response
from harness.remote_target import RemoteTargetSession, TargetProfile
from harness.runtime import Adapter, write_json

PROFILE = {
    "ssh_destination": "benchmark-target",
    "checkout": "/opt/fair benchmarks",
    "python": "/opt/python/bin/python",
    "workspace_dir": "/var/tmp/fair-benchmarks",
    "revision": "a" * 40,
    "backend_port": 8080,
    "benchmark_endpoint": "http://load.example:9090",
    "traffic_path": "fixture TCP forward",
    "lease_seconds": 900,
}


def test_target_profile_separates_ssh_from_benchmark_traffic(tmp_path):
    path = tmp_path / "target.json"
    write_json(path, PROFILE)
    profile = TargetProfile.read(path)
    args = arguments(
        [
            "run",
            "--adapter",
            "aiohttp",
            "--scenario",
            "health",
            "--concurrency",
            "8",
            "--target-profile",
            str(path),
            "--load-cpus",
            "0,2",
        ]
    )
    assert args.target_profile == path
    assert args.target_cpus is None
    assert args.load_cpus == (0, 2)
    command = profile.command()
    assert command[-2] == "benchmark-target"
    assert "StrictHostKeyChecking=yes" in command
    assert "ClearAllForwardings=yes" in command
    args = shlex.split(command[-1])
    assert args[:4] == ["cd", PROFILE["checkout"], "&&", "exec"]
    assert args[4:7] == [PROFILE["python"], "-IB", "-c"]
    assert args[-1] == PROFILE["revision"]
    assert "load.example" not in command[-1]


def test_control_frame_limit_independent_of_pipe_chunk_boundaries(monkeypatch):
    from harness import ssh_transport

    channel = ssh_transport.ControlChannel(None)
    chunks = iter([b'{"inventory":"' + b"a" * 65536, b'"}\n'])
    monkeypatch.setattr(channel, "read_chunk", lambda _: channel.pending.extend(next(chunks)))
    assert len(channel.reply()["inventory"]) == 65536
    channel.pending.extend(b" " * (ssh_transport.MAX_CONTROL_BYTES + 1) + b"{}\n")
    with pytest.raises(ValueError, match="oversized"):
        channel.reply()


def test_profile_machine_metadata_allows_only_public_fields(tmp_path):
    path = tmp_path / "target.json"
    write_json(path, {**PROFILE, "machine": {"provider": "example", "allocation": "dedicated-a"}})
    assert TargetProfile.read(path).machine["allocation"] == "dedicated-a"
    write_json(path, {**PROFILE, "machine": {"private_key": "sensitive"}})
    with pytest.raises(ValueError, match="machine metadata"):
        TargetProfile.read(path)


@pytest.mark.parametrize("endpoint", ("https://load.example", "http://load.example/path", 8080))
def test_profile_requires_a_plain_http_origin(tmp_path, endpoint):
    path = tmp_path / "target.json"
    write_json(path, {**PROFILE, "benchmark_endpoint": endpoint})
    with pytest.raises(ValueError, match="benchmark_endpoint"):
        TargetProfile.read(path)


@pytest.mark.parametrize("outcome", ("recovered", "unreachable", "incorrect"))
def test_remote_readiness_retries_transport_failures_only(outcome):
    probes = []

    class HealthHandler(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            assert self.rfile.readline() == b"GET /health HTTP/1.1\r\n"
            probes.append(self.client_address)
            if outcome == "unreachable" or (outcome == "recovered" and len(probes) == 1):
                self.request.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                self.rfile.close()
                self.request.close()
                return
            body = b"bad" if outcome == "incorrect" else b"ok\n"
            self.request.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain; charset=utf-8\r\n"
                b"Cache-Control: no-store\r\nContent-Length: 3\r\nConnection: close\r\n\r\n" + body
            )

    with TCPServer(("127.0.0.1", 0), HealthHandler) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            target = target_contract.RemoteOperations()
            target.profile = SimpleNamespace(
                benchmark_endpoint=f"http://127.0.0.1:{server.server_address[1]}"
            )
            if outcome == "recovered":
                target.ready()
                assert len(probes) == 2
            elif outcome == "unreachable":
                with pytest.raises(ConnectionResetError):
                    target.ready()
                assert len(probes) == 3
            else:
                with pytest.raises(AssertionError, match="bad"):
                    target.ready()
                assert len(probes) == 1
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize(
    "outcome",
    (
        "success",
        "corrupt",
        "disconnect",
        "startup_failure",
        "expired",
        "setup_expired",
        "late_sample",
    ),
)
def test_remote_session_sends_checks_and_retains_target_archive(tmp_path, monkeypatch, outcome):
    path = tmp_path / "target.json"
    write_json(
        path,
        {
            **PROFILE,
            "lease_seconds": 1 if outcome == "setup_expired" else 900,
            "machine": {"provider": "fixture", "zone": "zone-a"},
        },
    )
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    worker = """
import hashlib, io, json, os, re, sys, tarfile

def receive(command, **fields):
    message = json.loads(sys.stdin.buffer.readline())
    assert message['command'] == command
    for key, value in fields.items():
        assert message[key] == value, message
    return message

outcome = sys.argv[1]
scenario = 'websocket' if outcome == 'startup_failure' else 'upload'
start = receive('start', language='python', adapter='aiohttp', scenario=scenario,
                seed='b' * 32, backend_port=8080, revision='a' * 40, lease_seconds=1 if outcome == 'setup_expired' else 900)
assert re.fullmatch('[a-f0-9]{32}', start['run_id'])
assert 'target_cpus' not in start and 'load_cpus' not in start
assert start['machine'] == {'provider': 'fixture', 'zone': 'zone-a'}
assert start['traffic_path'] == 'fixture TCP forward'
buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
    for name, result in (
        ('host.json', {'role': 'target', 'schema': 1}),
        ('target-resources.ndjson', {'phase': 'measurement-start', 'schema': 1}),
    ):
        payload = json.dumps(result).encode()
        member = tarfile.TarInfo('evidence/target/' + name)
        member.size = len(payload)
        archive.addfile(member, io.BytesIO(payload))
data = buffer.getvalue()
if outcome == 'setup_expired':
    import time
    time.sleep(1.2)
    result = {'error': 'target lease expired', 'archive': {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}
    sys.stdout.buffer.write((json.dumps(result) + '\\n').encode() + data)
    sys.stdout.buffer.flush()
    sys.exit(0)
if outcome == 'disconnect':
    sys.exit(1)
if outcome == 'startup_failure':
    print(json.dumps({'error': 'target port already in use'}), flush=True)
    sys.exit(0)
if outcome == 'expired':
    os.close(sys.stdin.fileno())
identity = {key: start[key] for key in ('revision','language','adapter','scenario','run_id','seed','prepared_build')}
print(json.dumps({'ready': True, 'contract_version': 6, **identity}), flush=True)
if outcome == 'expired':
    result = {'error': 'target lease expired', 'archive': {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}
    sys.stdout.buffer.write((json.dumps(result) + '\\n').encode() + data)
    sys.stdout.buffer.flush()
    sys.exit(0)
receive('sample', phase='measurement-start')
print(json.dumps({'result': {'cpu_seconds': 1.5, 'cpus': [0, 1, 2, 3]}}), flush=True)
if outcome != 'late_sample':
    receive('verify_uploads', receipts=[['up-test', 3, 'c' * 64]])
    print(json.dumps({'result': {}}), flush=True)
receive('stop')
digest = hashlib.sha256(data).hexdigest() if outcome in {'success', 'late_sample'} else '0' * 64
print(json.dumps({'archive': {'bytes': len(data), 'sha256': digest}}), flush=True)
sys.stdout.buffer.write(data)
sys.stdout.buffer.flush()
"""
    monkeypatch.setattr(
        TargetProfile, "command", lambda _: [sys.executable, "-B", "-c", worker, outcome]
    )
    monkeypatch.setattr(
        remote_target, "check_cpu_cores", lambda cpus: {cpu: {"core_id": cpu} for cpu in cpus}
    )

    def exchange(connection, method, uri):
        assert (connection.host, connection.port) == ("load.example", 9090)
        assert (method, uri) == ("GET", "/health")
        return Response(
            200,
            (("Content-Type", "text/plain; charset=utf-8"), ("Cache-Control", "no-store")),
            b"ok\n",
        )

    monkeypatch.setattr(target_contract, "exchange", exchange)
    if outcome == "late_sample":
        original_reply = remote_target.ControlChannel.reply
        reads = 0

        def delayed_sample(channel, timeout=remote_target.CONTROL_SECONDS):
            nonlocal reads
            reads += 1
            if reads == 2:
                raise TimeoutError("fixture sample lost its initial wait")
            return original_reply(channel, timeout)

        monkeypatch.setattr(remote_target.ControlChannel, "reply", delayed_sample)
    adapter = SimpleNamespace(language="python", name="aiohttp")
    descriptor = dict(
        build_id="prepared-fixture",
        build_sha256="b" * 64,
        dependencies_sha256="d" * 64,
        launch_sha256="a" * 64,
        bundle_sha256="e" * 64,
        bundle_bytes=5,
    )
    for role in ROLES:
        archive_path(tmp_path, role).write_bytes(b"input")
    monkeypatch.setattr(
        remote_target,
        "prepared_target_builds",
        lambda *args, **kwargs: nullcontext({"python/aiohttp": descriptor}),
    )
    session = RemoteTargetSession(adapter, tmp_path, path, load_cpus=(0, 2), bundle_dir=tmp_path)

    scenario = "websocket" if outcome == "startup_failure" else "upload"

    def run():
        with session.running(scenario, seed="b" * 32) as endpoint:
            assert endpoint == PROFILE["benchmark_endpoint"]
            session.ready()
            assert session.sample("measurement-start") == {"cpu_seconds": 1.5, "cpus": [0, 1, 2, 3]}
            assert session.verify_uploads([("up-test", 3, "c" * 64)]) == {}

    archive = evidence / "remote-target.tar.gz"
    if outcome == "success":
        run()
        with tarfile.open(archive) as packed:
            assert (
                json.loads(packed.extractfile("evidence/target/host.json").read())["role"]
                == "target"
            )
            assert (
                json.loads(packed.extractfile("evidence/target/target-resources.ndjson").read())[
                    "phase"
                ]
                == "measurement-start"
            )
    elif outcome == "late_sample":
        with pytest.raises(TimeoutError, match="fixture sample lost its initial wait"):
            run()
        assert reads == 4
        with tarfile.open(archive) as packed:
            assert (
                json.loads(packed.extractfile("evidence/target/host.json").read())["role"]
                == "target"
            )
    else:
        expected = {
            "corrupt": "checksum",
            "disconnect": "connection ended",
            "startup_failure": "port already in use",
            "expired": "target lease expired",
            "setup_expired": "target lease expired",
        }
        with pytest.raises(ValueError, match=expected[outcome]):
            run()
        if outcome in {"expired", "setup_expired"}:
            with tarfile.open(archive) as packed:
                assert (
                    json.loads(packed.extractfile("evidence/target/host.json").read())["role"]
                    == "target"
                )
        else:
            assert not archive.exists()
    record = json.loads((evidence / "remote-target.json").read_bytes())
    assert record["target_allocation"] == "inherited-whole-machine"
    assert record["traffic_path"] == "fixture TCP forward"
    assert record["control_transport"] == "OpenSSH"
    assert record["traffic_protocol"] == (
        "WebSocket via HTTP/1.1 upgrade" if scenario == "websocket" else "HTTP/1.1"
    )
    assert record["benchmark_port"] == 9090
    assert "ssh_destination" not in record
    assert "benchmark_endpoint" not in record
    assert record["declared_machine"] == {
        "provider": "fixture",
        "zone": "zone-a",
        "plan": None,
        "allocation": None,
    }
    assert set(record["generator_cpu_topology"]) == {"0", "2"}


def test_worker_samples_known_resource_phases():
    seen = []

    def sample(phase):
        seen.append(phase)
        return {"monotonic_ns": 10, "monotonic_after_ns": 11, "utc_ns": 12}

    requests = io.BytesIO(
        b'{"command":"sample","phase":"measurement-end"}\n'
        b'{"command":"sample","phase":"unrecognized"}\n'
        b'{"command":"stop"}\n'
    )
    output = io.BytesIO()
    session = SimpleNamespace(sample=sample, warm_download_cache=lambda: None)
    target_worker.serve_target(session, requests, output)
    ready, snapshot, failure = (json.loads(row) for row in output.getvalue().splitlines())
    assert ready == {"ready": True, "contract_version": 6}
    assert snapshot["result"]["monotonic_after_ns"] == 11
    assert failure == {"error": "Invalid resource sampling phase"}
    assert seen == ["measurement-end"]


def test_lease_interrupt_is_not_a_recoverable_target_command_error():
    def interrupt():
        raise target_worker.TargetInterrupted("lease expired")

    session = SimpleNamespace(sample=interrupt, warm_download_cache=lambda: None)
    request = io.BytesIO(b'{"command":"sample"}\n')
    output = io.BytesIO()
    with pytest.raises(target_worker.TargetInterrupted, match="lease expired"):
        target_worker.serve_target(session, request, output)
    assert output.getvalue() == b'{"ready": true, "contract_version": 6}\n'


@pytest.mark.parametrize("transition", ["launch", "restart"])
def test_worker_lease_preserves_process_ownership(tmp_path, monkeypatch, transition):
    runtime = SimpleNamespace(
        adapter=Adapter("python", "aiohttp"), launch_command=lambda *args, **kwargs: ["adapter"]
    )
    fixtures = tmp_path / "fixtures"
    lifecycle.prepare_fixtures(fixtures)
    target = lifecycle.Target(runtime, tmp_path, fixtures)
    child = SimpleNamespace(pid=1234, returncode=None)
    child.poll = lambda: child.returncode
    child.wait = lambda timeout=None: child.returncode
    observed = []

    def interrupted(signum, _):
        raise target_worker.TargetInterrupted(signal.Signals(signum).name)

    def launch(*args, **kwargs):
        signal.raise_signal(signal.SIGALRM)
        return child

    def stop(pid, signum):
        assert pid == child.pid
        assert signum == signal.SIGTERM
        assert target.process is child
        if transition == "restart":
            signal.raise_signal(signal.SIGALRM)
        observed.append("stopped")
        child.returncode = 0

    monkeypatch.setattr(lifecycle.subprocess, "Popen", launch)
    monkeypatch.setattr(lifecycle.os, "killpg", stop)
    monkeypatch.setattr(lifecycle, "check_process", lambda _: None)
    if transition == "restart":
        target.process = child
    prior = signal.signal(signal.SIGALRM, interrupted)
    try:
        with pytest.raises(target_worker.TargetInterrupted, match="SIGALRM"):
            getattr(target, transition)()
        assert target.process is None
        assert observed == ["stopped"]
        assert signal.getsignal(signal.SIGALRM) is interrupted
    finally:
        signal.signal(signal.SIGALRM, prior)


@pytest.mark.parametrize("managed", [False, True])
def test_external_adapter_runs_reference_through_versioned_target_worker(
    tmp_path, monkeypatch, managed
):
    if managed:
        monkeypatch.setenv("BENCHMARK_TARGET_OS_PROFILE", "managed-ubuntu")
    else:
        monkeypatch.delenv("BENCHMARK_TARGET_OS_PROFILE", raising=False)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    worker = """
import os
import sys
from pathlib import Path
from harness import target_worker

os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
target_worker.TARGET_LOCK = Path(sys.argv[1])
target_worker.check_revision = lambda request: None
observed = []
def check_updates():
    assert target_worker.managed_ubuntu(), "generic host attempted to call systemctl"
    observed.append("updaters checked")
def inventory():
    assert observed == ["updaters checked"], "generic host attempted dpkg-query or check was skipped"
    return {"kernel": "fixture-kernel", "packages_sha256": "a" * 64}
target_worker.check_updates = check_updates
target_worker.target_environment = inventory
target_worker.main(sys.stdin.buffer, sys.stdout.buffer)
"""
    monkeypatch.setattr(
        TargetProfile,
        "command",
        lambda _profile, _ssh: [sys.executable, "-B", "-c", worker, str(tmp_path / "lock")],
    )
    profile = TargetProfile(
        **{**PROFILE, "backend_port": port, "benchmark_endpoint": f"http://127.0.0.1:{port}"},
    )
    sample = remote_target.sample_reference
    durations = []

    def sample_short_reference(endpoint, *, transfer_seconds=None):
        assert os.sched_getaffinity(0) == set(selected)
        durations.append(transfer_seconds)
        return sample(endpoint, transfer_seconds=0.1)

    monkeypatch.setattr(remote_target, "sample_reference", sample_short_reference)
    selected = sorted(os.sched_getaffinity(0))[:2]
    data = remote_target.check_reference_path(
        profile, environment={"BENCHMARK_REFERENCE_CPUS": json.dumps(selected)}
    )
    assert durations == [5]
    assert len(data.pop("target_boot_sha256")) == 64
    for key in ("payload_stages", "target_cpu_stages", "generator_cpu_stages", "target_request"):
        assert data.pop(key)
    snapshot = data.pop("target_environment")
    if managed:
        assert snapshot == {"kernel": "fixture-kernel", "packages_sha256": "a" * 64}
    else:
        assert snapshot == {"profile": "generic-linux"}
    target = data.pop("target_cpu")
    assert set(target) == {str(cpu) for cpu in sorted(os.sched_getaffinity(0))[:2]}
    assert all(len(samples) == 5 and min(samples) > 0 for samples in target.values())
    assert set(data.pop("transfer")) == {"upload", "download"}
    generator = data.pop("generator_cpu")
    assert set(generator) == {str(cpu) for cpu in selected}
    assert all(len(samples) == 5 and min(samples) > 0 for samples in generator.values())
    assert set(data) == {"small", "bulk"}
    assert all(len(samples) == 5 and min(samples) > 0 for samples in data.values())
