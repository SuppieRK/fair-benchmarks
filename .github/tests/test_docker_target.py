import socket
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import continuous_peak, docker_target, host_inventory, measure, reference_path
from harness.runtime import read_json, write_json


@pytest.mark.parametrize("outcome", ("success", "interrupted", "build_failed", "bad_engine"))
def test_docker_cli_uses_private_network_and_cleans_up_its_own_resources(
    tmp_path, monkeypatch, outcome
):
    commands = []
    containers = {}

    def run(command, **options):
        executable, action, *arguments = command
        assert executable == "docker"
        commands.append((action, *arguments))
        if action == "info":
            architecture = "aarch64" if outcome == "bad_engine" else "x86_64"
            return subprocess.CompletedProcess(command, 0, stdout=f"linux {architecture}\n")
        if action == "compose" and arguments[0] == "config":
            return subprocess.CompletedProcess(command, 0, stdout="bench-image\n")
        if action == "image":
            return subprocess.CompletedProcess(command, 1)
        if action == "volume" and arguments[0] == "create":
            return subprocess.CompletedProcess(command, 0, stdout="build-volume\n")
        if action == "create":
            role = arguments[arguments.index("harness.docker_target") + 1]
            containers[role] = (arguments, options["env"])
            return subprocess.CompletedProcess(command, 0, stdout=f"{role}-id\n")
        if action == "start" and arguments == ["-a", "drive-id"] and outcome == "interrupted":
            raise KeyboardInterrupt
        if action == "cp" and arguments[0].startswith("drive-id:"):
            (arguments[1] / "summary.json").write_text("{}")
        if action == "cp" and "generator" in arguments[0]:
            return subprocess.CompletedProcess(command, 1, stderr="Could not find the file")
        code = int(
            action == "start" and arguments == ["-a", "build-id"] and outcome == "build_failed"
        )
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(docker_target.subprocess, "run", run)
    monkeypatch.setattr(host_inventory, "check_cpu_cores", lambda cpus: None)
    monkeypatch.setattr(docker_target, "checked_zrk", lambda binary: (Path(binary), {}))
    args = [
        "run",
        "--adapter",
        "javalin",
        "--target-cpus",
        "1",
        "--load-cpus",
        "2,3",
        "--concurrency",
        "16",
        "--zrk",
        "/tools/zrk",
        "--out",
        str(tmp_path),
    ]
    if outcome == "bad_engine":
        with pytest.raises(ValueError, match="native x86-64 Linux"):
            docker_target.main(args)
        assert not containers
        return
    if outcome == "build_failed":
        with pytest.raises(ValueError, match="Docker build failed"):
            docker_target.main(args)
        assert list(containers) == ["build"]
    elif outcome == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            docker_target.main(args)
        assert ("stop", "-t", "10", "drive-id") in commands
    else:
        assert docker_target.main(args) == 0
        assert next(tmp_path.glob("*/generator/summary.json")).read_text() == "{}"
    assert commands[-1] == ("volume", "rm", "build-volume")
    removed = [command[-1] for command in commands if command[0] == "rm"]
    assert removed == (
        ["build-id", "drive-id", "worker-id"] if "worker" in containers else ["build-id"]
    )
    if "worker" in containers:
        worker, worker_env = containers["worker"]
        runner, runner_env = containers["drive"]
        assert worker[worker.index("--network") + 1] == "none"
        assert runner[runner.index("--network") + 1] == "container:worker-id"
        assert worker[worker.index("--workdir") + 1] == str(docker_target.CHECKOUT)
        assert (
            f"type=bind,source={docker_target.ROOT},target={docker_target.CHECKOUT},readonly"
            in worker
        )
        assert worker[worker.index("--cpuset-cpus") + 1] == "1"
        assert runner[runner.index("--cpuset-cpus") + 1] == "2,3"
        assert worker[worker.index("--memory") + 1] == worker[worker.index("--memory-swap") + 1]
        assert "--memory" not in runner
        assert worker_env["BENCHMARK_DOCKER_TOKEN"] == runner_env["BENCHMARK_DOCKER_TOKEN"]


def test_builder_records_the_runtime_commands_once(tmp_path, monkeypatch):
    monkeypatch.setattr(docker_target, "BUILD", tmp_path)
    monkeypatch.setattr(
        docker_target.Adapter,
        "prepare",
        lambda adapter, path: SimpleNamespace(version="1", command=[path / "server"]),
    )
    monkeypatch.setattr(measure, "build_gatling", lambda env, workspace, log: ["java", workspace])
    assert docker_target.main(["build", "--adapter", "javalin", "--scenario", "all"]) is None
    assert read_json(tmp_path / "server.json") == {
        "command": [str(tmp_path / "server/server")],
        "version": "1",
    }
    assert read_json(tmp_path / "generator/command.json") == ["java", str(tmp_path / "generator")]


def test_target_control_preserves_the_archive_and_recovers_after_a_failed_launch(
    tmp_path, monkeypatch
):
    class Listener:
        def setsockopt(self, *_):
            pass

        def bind(self, address):
            assert address == docker_target.CONTROL

        def listen(self, _):
            pass

        def accept(self):
            return next(server_streams), None

    class TargetSession:
        def __init__(self, adapter, workspace, cpus, *, load_cpus, bind_port, prepared):
            assert "BENCHMARK_DOCKER_TOKEN" not in prepared.environment
            self.workspace = workspace
            self.target = SimpleNamespace(context=workspace / "evidence")
            self.target.context.mkdir()
            self.limits = {"cpu_capacity": 1}
            self.allocated_cpus = [1]
            (self.target.context / "target-resources.ndjson").touch()

        @contextmanager
        def running(self, scenario, *, seed):
            if scenario == "upload":
                raise AssertionError("readiness failed")
            (self.target.context / "launch.txt").write_text(f"{scenario} {seed}")
            yield

        def reset_uploads(self):
            return {"files_removed": 1}

    @contextmanager
    def reference_server(port):
        assert port == docker_target.BACKEND_PORT
        yield

    @contextmanager
    def listener():
        yield Listener()

    pairs = [socket.socketpair() for _ in range(4)]
    server_streams = iter(pair[0] for pair in pairs)
    client_streams = iter(pair[1] for pair in pairs)

    def connect(address, *, timeout):
        assert address == docker_target.CONTROL
        return next(client_streams)

    monkeypatch.setattr(
        docker_target,
        "socket",
        SimpleNamespace(
            socket=listener,
            create_connection=connect,
            SOL_SOCKET=socket.SOL_SOCKET,
            SO_REUSEADDR=socket.SO_REUSEADDR,
        ),
    )
    monkeypatch.setattr(docker_target, "OUTPUT", tmp_path / "output")
    monkeypatch.setattr(docker_target, "BUILD", tmp_path)
    monkeypatch.setattr(docker_target, "LocalTargetSession", TargetSession)
    monkeypatch.setattr(docker_target, "TIMEOUT", 3)
    monkeypatch.setattr(reference_path, "reference_server", reference_server)
    monkeypatch.setenv("BENCHMARK_DOCKER_TOKEN", "test-token")
    write_json(tmp_path / "server.json", {"version": "1", "command": ["server"]})
    session = docker_target.DockerTargetSession()
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(
            docker_target.main, ["worker", "--language", "python", "--adapter", "aiohttp"]
        )
        try:
            with (
                pytest.raises(ValueError, match="readiness failed"),
                session.running("upload", seed="seed"),
            ):
                pytest.fail("the server was never ready")
            with session.running("health", seed="seed") as endpoint:
                assert endpoint == docker_target.ENDPOINT
                assert session.reset_uploads() == {"files_removed": 1}
                assert session.pressure({"window": {}, "measured_seconds": 10}, {}) is None
            with pytest.raises(KeyboardInterrupt), session.connection("reference"):
                raise KeyboardInterrupt
            with (
                pytest.raises(ValueError, match="Invalid Docker target session"),
                session.connection("invalid"),
            ):
                pytest.fail("the target accepted an unknown command")
            with pytest.raises(StopIteration):
                worker.result(timeout=3)
        finally:
            for server, client in pairs:
                server.close()
                client.close()
    target = tmp_path / "output/target"
    assert sorted(folder.name for folder in target.iterdir()) == ["1-upload", "2-health"]
    assert all((folder / "evidence.tar.gz.sha256").is_file() for folder in target.iterdir())


def test_drive_creates_a_private_output_directory_and_refuses_to_reuse_it(tmp_path, monkeypatch):
    output = tmp_path / "output"
    monkeypatch.setattr(docker_target, "OUTPUT", output)
    monkeypatch.setattr(docker_target, "BUILD", tmp_path)
    (tmp_path / "generator").mkdir()
    write_json(tmp_path / "generator/command.json", ["java"])

    def run_suite(config, workspace, target, *, gatling):
        assert config.scenario == "websocket"
        assert workspace == output / "result"
        assert isinstance(target, docker_target.DockerTargetSession)
        assert gatling == ["java"]
        assert stat.S_IMODE(output.stat().st_mode) == 0o700
        return 0

    monkeypatch.setattr(continuous_peak, "run_suite", run_suite)
    args = ["drive", "--adapter", "javalin", "--scenario", "websocket"]
    assert docker_target.main(args) == 0
    with pytest.raises(FileExistsError):
        docker_target.main(args)
