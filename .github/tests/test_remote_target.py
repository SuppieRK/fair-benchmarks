"""Exercise the split target protocol without a timed run or an external machine."""

import io
import json
import shlex
import signal
import sys
from types import SimpleNamespace

import pytest

from harness import lifecycle, remote_target, target_session, target_worker
from harness.__main__ import arguments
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
    assert shlex.split(command[-1]) == [
        "cd",
        PROFILE["checkout"],
        "&&",
        "exec",
        PROFILE["python"],
        "-B",
        "-m",
        "harness.target_worker",
    ]
    assert "load.example" not in command[-1]


@pytest.mark.parametrize("endpoint", ("https://load.example", "http://load.example/path", 8080))
def test_profile_requires_a_plain_http_origin(tmp_path, endpoint):
    path = tmp_path / "target.json"
    write_json(path, {**PROFILE, "benchmark_endpoint": endpoint})
    with pytest.raises(ValueError, match="benchmark_endpoint"):
        TargetProfile.read(path)


@pytest.mark.parametrize(
    "outcome", ("success", "corrupt", "disconnect", "startup_failure", "expired")
)
def test_remote_session_sends_checks_and_retains_target_archive(tmp_path, monkeypatch, outcome):
    path = tmp_path / "target.json"
    write_json(path, PROFILE)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    worker = """
import hashlib, json, os, re, sys

def receive(command, **fields):
    message = json.loads(sys.stdin.buffer.readline())
    assert message['command'] == command
    for key, value in fields.items():
        assert message[key] == value, message
    return message

start = receive('start', language='python', adapter='aiohttp', scenario='upload',
                seed='b' * 32, backend_port=8080, revision='a' * 40, lease_seconds=900)
assert re.fullmatch('[a-f0-9]{32}', start['run_id'])
assert 'target_cpus' not in start and 'load_cpus' not in start
outcome = sys.argv[1]
if outcome == 'disconnect':
    sys.exit(1)
if outcome == 'startup_failure':
    print(json.dumps({'error': 'target port already in use'}), flush=True)
    sys.exit(0)
if outcome == 'expired':
    os.close(sys.stdin.fileno())
print(json.dumps({'ready': True}), flush=True)
if outcome == 'expired':
    data = b'target fixture archive'
    result = {'error': 'target lease expired', 'archive': {'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}}
    sys.stdout.buffer.write((json.dumps(result) + '\\n').encode() + data)
    sys.stdout.buffer.flush()
    sys.exit(0)
receive('sample')
print(json.dumps({'result': {'cpu_seconds': 1.5, 'cpus': [0, 1, 2, 3]}}), flush=True)
receive('verify_uploads', receipts=[['up-test', 3, 'c' * 64]])
print(json.dumps({'result': {}}), flush=True)
receive('stop')
data = b'target fixture archive'
digest = hashlib.sha256(data).hexdigest() if outcome == 'success' else '0' * 64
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

    monkeypatch.setattr(remote_target, "exchange", exchange)
    adapter = SimpleNamespace(language="python", name="aiohttp")
    session = RemoteTargetSession(adapter, tmp_path, path, load_cpus=(0, 2))

    def run():
        with session.running("upload", seed="b" * 32) as endpoint:
            assert endpoint == PROFILE["benchmark_endpoint"]
            session.ready()
            assert session.sample() == {"cpu_seconds": 1.5, "cpus": [0, 1, 2, 3]}
            assert session.verify_uploads([("up-test", 3, "c" * 64)]) == {}

    archive = evidence / "remote-target.tar.gz"
    if outcome == "success":
        run()
        assert archive.read_bytes() == b"target fixture archive"
    else:
        expected = {
            "corrupt": "checksum",
            "disconnect": "connection ended",
            "startup_failure": "port already in use",
            "expired": "target lease expired",
        }
        with pytest.raises(ValueError, match=expected[outcome]):
            run()
        if outcome == "expired":
            assert archive.read_bytes() == b"target fixture archive"
        else:
            assert not archive.exists()
    record = json.loads((evidence / "remote-target.json").read_bytes())
    assert record["target_allocation"] == "inherited-whole-machine"
    assert record["traffic_path"] == "fixture TCP forward"
    assert set(record["generator_cpu_topology"]) == {"0", "2"}


def test_lease_interrupt_is_not_a_recoverable_target_command_error():
    def interrupt():
        raise target_worker.TargetInterrupted("lease expired")

    session = SimpleNamespace(sample=interrupt, warm_download_cache=lambda: None)
    request = io.BytesIO(b'{"command":"sample"}\n')
    output = io.BytesIO()
    with pytest.raises(target_worker.TargetInterrupted, match="lease expired"):
        target_worker.serve_target(session, request, output)
    assert output.getvalue() == b'{"ready": true}\n'


def test_legacy_cgroup_capacity_is_reported_as_unknown(tmp_path, monkeypatch):
    membership = tmp_path / "cgroup"
    membership.write_text("2:cpu,cpuacct:/test\n3:memory:/test\n")
    path_type = target_session.Path
    monkeypatch.setattr(
        target_session,
        "Path",
        lambda path: membership if path == "/proc/self/cgroup" else path_type(path),
    )

    limits = target_session.resource_limits((0, 1))

    assert limits["cpu_capacity"] is limits["memory_limit_bytes"] is None
    assert limits["machine_memory_bytes"] > 0
    assert not limits["cgroup_limits_visible"]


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
        assert pid == child.pid and signum == signal.SIGTERM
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
