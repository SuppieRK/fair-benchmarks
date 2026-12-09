"""Lease a local Docker target and a separate load-generator container."""

import argparse
import hmac
import json
import os
import socket
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace

from harness.peak import RUN_FAILURES, benchmark_interrupts, integer_list
from harness.runtime import (
    ROOT,
    Adapter,
    PreparedAdapter,
    java_runtime,
    read_json,
    require_python,
    write_json,
)
from harness.target_contract import (
    RemoteOperations,
    check_contract,
    execute_target_operation,
    target_ready,
)
from harness.target_session import LocalTargetSession
from harness.target_worker import send, serve_target
from harness.verify import SCENARIOS
from harness.zrk_build import build_zrk, checked_zrk

CONTROL = ("127.0.0.1", 19173)
BACKEND_PORT = 18080
OUTPUT = Path("/tmp/fair-benchmark")
BUILD = Path("/home/benchmark/benchmark-build")
ENDPOINT = f"http://127.0.0.1:{BACKEND_PORT}"
TIMEOUT = 180


class DockerTargetSession(RemoteOperations):
    """Control the target over private loopback shared with the generator container."""

    def __init__(self):
        self.profile = SimpleNamespace(benchmark_endpoint=ENDPOINT)
        self.reader = self.writer = None

    def reply(self):
        line = self.reader.readline(2 * 1024**2 + 1)
        if not line.endswith(b"\n"):
            raise ValueError("Docker target closed the channel or exceeded its reply limit")
        value = json.loads(line)
        if "error" in value:
            raise ValueError(value["error"])
        return value

    def running(self, scenario, *, seed):
        return self.connection("start", scenario=scenario, seed=seed)

    @contextmanager
    def connection(self, command, **arguments):
        deadline = monotonic() + 15
        while True:
            try:
                stream = socket.create_connection(CONTROL, timeout=2)
                break
            except OSError:
                if monotonic() >= deadline:
                    raise TimeoutError("Docker target did not start its control listener") from None
                sleep(0.25)
        stream.settimeout(TIMEOUT)
        with stream, stream.makefile("rb") as reader, stream.makefile("wb") as writer:
            self.reader, self.writer = reader, writer
            try:
                send(
                    writer,
                    {
                        "command": command,
                        "token": os.environ["BENCHMARK_DOCKER_TOKEN"],
                        **arguments,
                    },
                )
                check_contract(self.reply())
                try:
                    yield ENDPOINT
                except BaseException:
                    with suppress(*RUN_FAILURES):
                        self.stop()
                    raise
                else:
                    self.stop()
            finally:
                self.reader = self.writer = None

    def call(self, operation, **arguments):
        send(self.writer, {"command": operation, **arguments})
        return self.reply()["result"]

    def pressure(self, window, invocation):
        return self.call(
            "pressure",
            native=window["window"],
            invocation=invocation,
            seconds=window["measured_seconds"],
        )

    def stop(self):
        send(self.writer, {"command": "stop"})
        if self.reply() != {"stopped": True}:
            raise ValueError("Docker target did not confirm shutdown")


def build_docker(config):
    from harness.measure import build_gatling

    adapter = Adapter(config.language, config.adapter)
    prepared = adapter.prepare(BUILD / "server")
    write_json(
        BUILD / "server.json",
        {
            "version": prepared.version,
            "command": list(map(str, prepared.command)),
        },
    )
    if config.scenario in ("all", "webhook", "websocket"):
        directory = BUILD / "generator"
        directory.mkdir()
        build = build_gatling(os.environ, directory, directory)
        write_json(directory / "command.json", list(map(str, build)))


def docker_operation(session, command, request):
    if command != "pressure":
        return execute_target_operation(session, command, request)
    from harness.resource_timeline import public_resource_sample
    from harness.window_cpu import measured_cpu_share, target_pressure

    native, invocation, seconds = (request[key] for key in ("native", "invocation", "seconds"))
    target = {"cpu_capacity": session.limits["cpu_capacity"], "cpu_ids": session.allocated_cpus}
    with (session.target.context / "target-resources.ndjson").open() as journal:
        timeline = [public_resource_sample(json.loads(line)) for line in journal]
    cpu = measured_cpu_share(native, invocation, timeline, target, seconds, require_exchanges=True)
    return target_pressure(timeline, cpu["target_interval_ns"], cpu, seconds) if cpu else None


def serve_docker(adapter):
    from harness.measure import bundle
    from harness.reference_path import reference_server

    target_root = OUTPUT / "target"
    target_root.mkdir(parents=True)
    metadata = read_json(BUILD / "server.json")
    environment = java_runtime()[2] if adapter.language == "java" else os.environ.copy()
    environment.pop("BENCHMARK_DOCKER_TOKEN", None)
    prepared = PreparedAdapter(adapter, metadata["version"], metadata["command"], environment)
    key = os.environ["BENCHMARK_DOCKER_TOKEN"]
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(CONTROL)
        listener.listen(1)
        sequence = 0
        while True:
            stream, _ = listener.accept()
            with stream, stream.makefile("rb") as reader, stream.makefile("wb") as writer:
                stream.settimeout(TIMEOUT)
                try:
                    request = json.loads(reader.readline(8192))
                    if not hmac.compare_digest(str(request.get("token", "")), key):
                        raise ValueError("Invalid Docker benchmark controller")
                    if request["command"] == "reference":
                        with reference_server(BACKEND_PORT):
                            send(writer, target_ready(None))
                            if json.loads(reader.readline()) != {"command": "stop"}:
                                raise ValueError("Expected the reference session to stop")
                    elif request["command"] == "start" and request.get("scenario") in SCENARIOS:
                        sequence += 1
                        scenario = request["scenario"]
                        directory = target_root / f"{sequence}-{scenario}"
                        directory.mkdir()
                        with TemporaryDirectory(dir=OUTPUT) as temporary:
                            workspace = Path(temporary)
                            try:
                                session = LocalTargetSession(
                                    adapter,
                                    workspace,
                                    (),
                                    load_cpus=(),
                                    bind_port=BACKEND_PORT,
                                    prepared=prepared,
                                )
                                with session.running(scenario, seed=request["seed"]):
                                    serve_target(session, reader, writer, execute=docker_operation)
                            finally:
                                if (evidence := workspace / "evidence").is_dir():
                                    archive = bundle(workspace, evidence, compresslevel=1)
                                    archive.rename(directory / archive.name)
                                    checksum = archive.with_suffix(".gz.sha256")
                                    checksum.rename(directory / checksum.name)
                    else:
                        raise ValueError("Invalid Docker target session")
                    send(writer, {"stopped": True})
                except RUN_FAILURES as error:
                    with suppress(OSError):
                        send(writer, {"error": str(error) or type(error).__name__})


def docker(*arguments, **kwargs):
    return subprocess.run(["docker", *arguments], check=True, **kwargs)


@contextmanager
def container(name, image, cpus, network, build, arguments, *, token=None, tool=None, memory=None):
    options = [
        "--name",
        name,
        "--init",
        "--network",
        network,
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--cgroupns",
        "host",
        "--mount",
        f"type=bind,source={ROOT},target=/workspace,readonly",
        "--mount",
        f"type=volume,source={build},target={BUILD.parent}" + (",readonly" if token else ""),
        "--workdir",
        "/workspace",
        "--cpuset-cpus",
        ",".join(map(str, cpus)),
        "--entrypoint",
        "python",
    ]
    environment = os.environ.copy()
    if token:
        options.extend(["--env", "BENCHMARK_DOCKER_TOKEN"])
        environment["BENCHMARK_DOCKER_TOKEN"] = token
    else:
        options.extend(
            [
                "--env",
                "GIT_CONFIG_COUNT=1",
                "--env",
                "GIT_CONFIG_KEY_0=safe.directory",
                "--env",
                "GIT_CONFIG_VALUE_0=/workspace",
            ]
        )
    if memory:
        options.extend(["--memory", memory, "--memory-swap", memory])
    if tool:
        options.extend(
            [
                "--mount",
                f"type=bind,source={tool.parent},target=/tools/zrk,readonly",
                "--env",
                f"PILOT_ZRK=/tools/zrk/{tool.name}",
            ]
        )
    created = docker(
        "create",
        *options,
        image,
        "-B",
        "-m",
        "harness.docker_target",
        *arguments,
        env=environment,
        capture_output=True,
        text=True,
    ).stdout.strip()
    try:
        yield created
    finally:
        docker("rm", "-f", "-v", created, stdout=subprocess.DEVNULL, timeout=30)


def copy_evidence(name, directory, source):
    directory.mkdir()
    result = subprocess.run(
        ["docker", "cp", f"{name}:{source}/.", directory],
        capture_output=True,
        timeout=180,
        text=True,
    )
    if result.returncode:
        if "Could not find the file" not in result.stderr:
            raise RuntimeError(result.stderr.strip())


def run_docker(config):
    from harness.host_inventory import check_cpu_cores

    check_cpu_cores((*config.target_cpus, *config.load_cpus))
    Adapter(config.language, config.adapter)
    config.out.mkdir(parents=True, exist_ok=True)
    name = "fair-benchmark-" + token_hex(8)
    report = config.out.resolve() / name
    report.mkdir()
    engine = docker(
        "info", "--format", "{{.OSType}} {{.Architecture}}", capture_output=True, text=True
    )
    if engine.stdout.strip() != "linux x86_64":
        raise ValueError("Use a native x86-64 Linux Docker engine for the instrumented generator")
    image = config.image
    if image is None:
        image = docker(
            "compose", "config", "--images", "java", capture_output=True, text=True
        ).stdout.strip()
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            docker("compose", "build", "java")
    with TemporaryDirectory(prefix="fair-benchmark-tools.") as tools, build_volume() as build:
        binary = None
        if config.scenario not in {"webhook", "websocket"}:
            zrk = config.zrk or os.environ.get("PILOT_ZRK") or build_zrk(Path(tools) / "zrk")
            binary, _ = checked_zrk(zrk)
        secret = token_hex(32)
        selection = ["--language", config.language, "--adapter", config.adapter]
        with container(
            name + "-build",
            image,
            config.load_cpus,
            "bridge",
            build,
            ["build", *selection, "--scenario", config.scenario],
        ) as builder:
            with (report / "build.log").open("wb") as log:
                result = subprocess.run(
                    ["docker", "start", "-a", builder], stdout=log, stderr=subprocess.STDOUT
                )
            copy_evidence(builder, report / "build", BUILD / "server/evidence")
            copy_evidence(builder, report / "driver-build", BUILD / "generator")
            if result.returncode:
                raise ValueError(f"Docker build failed. See {report}")
        with container(
            name,
            image,
            config.target_cpus,
            "none",
            build,
            ["worker", *selection],
            token=secret,
            memory=config.memory,
        ) as target:
            docker("start", target, stdout=subprocess.DEVNULL)
            try:
                with container(
                    name + "-generator",
                    image,
                    config.load_cpus,
                    f"container:{target}",
                    build,
                    [
                        "drive",
                        *selection,
                        "--scenario",
                        config.scenario,
                        "--seconds",
                        str(config.seconds),
                        "--warmup-seconds",
                        str(config.warmup_seconds),
                        "--repeat",
                        str(config.repeat),
                        "--seed",
                        config.seed,
                        *(["--concurrency", str(config.concurrency)] if config.concurrency else []),
                    ],
                    token=secret,
                    tool=binary,
                ) as generator:
                    try:
                        return subprocess.run(["docker", "start", "-a", generator]).returncode
                    except BaseException:
                        subprocess.run(
                            ["docker", "stop", "-t", "10", generator],
                            capture_output=True,
                            timeout=15,
                        )
                        raise
                    finally:
                        copy_evidence(generator, report / "generator", OUTPUT / "result")
            finally:
                copy_evidence(target, report / "target", OUTPUT / "target")
                with (report / "target.log").open("wb") as log:
                    subprocess.run(["docker", "logs", target], stdout=log, stderr=subprocess.STDOUT)
                print(f"Benchmark evidence: {report}", flush=True)


@contextmanager
def build_volume():
    name = docker("volume", "create", capture_output=True, text=True).stdout.strip()
    try:
        yield name
    finally:
        docker("volume", "rm", name, stdout=subprocess.DEVNULL, timeout=30)


def add_options(command):
    from harness.continuous_peak import DEFAULT_SEED

    command.add_argument("--scenario", choices=(*SCENARIOS, "all"), default="all")
    command.add_argument("--concurrency", type=int, help="Clients kept busy through every window")
    command.add_argument("--seconds", type=int, default=10)
    command.add_argument("--warmup-seconds", type=int, default=10)
    command.add_argument("--repeat", type=int, default=3)
    command.add_argument("--seed", default=DEFAULT_SEED)


def main(argv=None):
    require_python()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for role in ("run", "build", "worker", "drive"):
        command = commands.add_parser(role)
        command.add_argument("--language", choices=("java", "python"), default="java")
        command.add_argument("--adapter", required=True)
        if role in ("run", "drive"):
            add_options(command)
        if role == "build":
            command.add_argument("--scenario", choices=(*SCENARIOS, "all"), required=True)
        if role == "run":
            command.add_argument("--target-cpus", type=integer_list, required=True)
            command.add_argument("--load-cpus", type=integer_list, required=True)
            command.add_argument("--memory", default="8g")
            command.add_argument("--image")
            command.add_argument("--zrk")
            command.add_argument("--out", type=Path, default=ROOT / "benchmark-results")
    config = parser.parse_args(argv)
    if config.command == "build":
        return build_docker(config)
    if config.command == "worker":
        return serve_docker(Adapter(config.language, config.adapter))
    if config.seconds < 2 or config.warmup_seconds < 1 or config.repeat < 1:
        parser.error("Use positive warm-up and repetition counts and at least two measured seconds")
    if config.concurrency is not None and config.concurrency < 1:
        parser.error("Use a positive number of clients")
    if config.command == "run":
        with benchmark_interrupts():
            return run_docker(config)
    from harness.continuous_peak import run_suite

    driver = BUILD / "generator/command.json"
    with benchmark_interrupts():
        return run_suite(
            config,
            OUTPUT / "result",
            DockerTargetSession(),
            gatling=read_json(driver) if driver.is_file() else None,
        )


if __name__ == "__main__":
    sys.exit(main())
