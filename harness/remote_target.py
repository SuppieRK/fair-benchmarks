"""Control a dedicated benchmark target over SSH, separate from workload traffic."""

import hashlib
import json
import os
import re
import select
import shlex
import subprocess
import sys
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from harness.host_inventory import check_cpu_cores, external_deployment, machine_labels
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.reference_path import cpu_reference, sample_reference
from harness.runtime import read_json, write_json
from harness.target_contract import (
    TARGET_CONTRACT_VERSION,
    RemoteOperations,
    check_contract,
    check_cycle,
    check_prepared_build,
    check_target_ready,
)
from harness.window_quality import TRANSFER_SECONDS

CONTROL_SECONDS = 180
CLEANUP_SECONDS = 15


def validate_target_path(name, setting):
    if not isinstance(setting, str) or not PurePosixPath(setting).is_absolute() or "\0" in setting:
        raise ValueError(f"Set {name} to an absolute path on the target machine")


def validate_http_origin(origin):
    if not isinstance(origin, str):
        raise ValueError("Set benchmark_endpoint to an HTTP origin")
    try:
        endpoint = urlsplit(origin)
        port = endpoint.port
    except ValueError:
        raise ValueError(
            "Set benchmark_endpoint to an HTTP origin with a valid host and port"
        ) from None
    if (
        endpoint.scheme != "http"
        or not endpoint.hostname
        or endpoint.username is not None
        or endpoint.path
        or endpoint.query
        or endpoint.fragment
        or port == 0
    ):
        raise ValueError(
            "Set benchmark_endpoint to the configured HTTP origin reachable from Actions"
        )


def worker_command(checkout, python):
    worker = shlex.join((python, "-B", "-m", "harness.target_worker"))
    return f"cd {shlex.quote(checkout)} && exec {worker}"


@dataclass(frozen=True)
class TargetProfile:
    ssh_destination: str
    checkout: str
    python: str
    workspace_dir: str
    revision: str
    backend_port: int
    benchmark_endpoint: str
    traffic_path: str
    lease_seconds: int
    machine: dict | None = None

    @classmethod
    def read(cls, path):
        value = read_json(path)
        required = cls.__annotations__.keys() - {"machine"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys() <= cls.__annotations__.keys()
        ):
            raise ValueError(f"Set these target profile fields: {', '.join(sorted(required))}")
        profile = cls(**value)
        machine_labels(profile.machine)
        for key in ("checkout", "python", "workspace_dir"):
            validate_target_path(key, getattr(profile, key))
        if not isinstance(profile.ssh_destination, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.@:-]*", profile.ssh_destination
        ):
            raise ValueError("Set ssh_destination to an OpenSSH destination or alias")
        if not isinstance(profile.revision, str) or not re.fullmatch(
            r"[0-9a-f]{40}(?:[0-9a-f]{24})?", profile.revision
        ):
            raise ValueError("Set revision to the reviewed checkout's full Git commit ID")
        if type(profile.backend_port) is not int or not 1 <= profile.backend_port <= 65535:
            raise ValueError("Set backend_port to the configured target loopback port")
        if type(profile.lease_seconds) is not int or not 1 <= profile.lease_seconds <= 86400:
            raise ValueError(
                "Set lease_seconds to the maximum duration of one target session, up to 86400"
            )
        if not isinstance(profile.traffic_path, str) or not profile.traffic_path.strip():
            raise ValueError("Identify the qualified forwarding configuration in traffic_path")
        validate_http_origin(profile.benchmark_endpoint)
        return profile

    def command(self, ssh_config=None):
        ssh_config = ssh_config or os.environ.get("BENCHMARK_SSH_CONFIG")
        command = ["ssh", "-T"]
        if ssh_config:
            command.extend(("-F", ssh_config))
        return [
            *command,
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            "--",
            self.ssh_destination,
            worker_command(self.checkout, self.python),
        ]


class ControlChannel:
    def __init__(self, process):
        self.process = process
        self.pending = bytearray()
        self.awaiting_reply = False
        self.archive_reply = None
        self.cleanup_deadline = None

    def send(self, command, **arguments):
        if self.awaiting_reply:
            raise ValueError("A previous target control reply is still pending")
        self.awaiting_reply = True
        self.process.stdin.write((json.dumps({"command": command, **arguments}) + "\n").encode())
        self.process.stdin.flush()

    def read_chunk(self, deadline):
        if self.cleanup_deadline is not None:
            deadline = min(deadline, self.cleanup_deadline)
        timeout = deadline - monotonic()
        if timeout <= 0:
            raise TimeoutError("Target control connection timed out")
        readable, _, _ = select.select([self.process.stdout], [], [], timeout)
        if not readable:
            raise TimeoutError("Target control connection timed out")
        with process_transition(CHILD_SIGNALS):
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError(
                    "Target control connection ended before sending the expected response"
                )
            self.pending.extend(chunk)

    def reply(self, timeout=CONTROL_SECONDS):
        deadline = monotonic() + timeout
        while (end := self.pending.find(b"\n")) < 0:
            if len(self.pending) > 65536:
                raise ValueError("Target sent an oversized control response")
            self.read_chunk(deadline)
        with process_transition(CHILD_SIGNALS):
            payload = json.loads(self.pending[:end])
            del self.pending[: end + 1]
            self.awaiting_reply = False
            if not isinstance(payload, dict):
                raise ValueError("Target sent an invalid control response")
            if "archive" in payload:
                self.archive_reply = payload
        return payload

    def fetch(self, metadata, path):
        remaining, expected = metadata.get("bytes"), metadata.get("sha256")
        if type(remaining) is not int or remaining < 1 or not isinstance(expected, str):
            raise ValueError("Target sent invalid evidence metadata")
        digest = hashlib.sha256()
        temporary = path.with_suffix(".gz.partial")
        deadline = monotonic() + CONTROL_SECONDS
        try:
            with temporary.open("wb") as archive:
                while remaining:
                    if not self.pending:
                        self.read_chunk(deadline)
                    count = min(remaining, len(self.pending))
                    chunk = self.pending[:count]
                    del self.pending[:count]
                    archive.write(chunk)
                    digest.update(chunk)
                    remaining -= count
            if digest.hexdigest() != expected:
                raise ValueError("Target evidence checksum did not match")
            temporary.rename(path)
        finally:
            temporary.unlink(missing_ok=True)
        path.with_suffix(".gz.sha256").write_text(f"{expected}  {path.name}\n")


def check_reference_path(profile, *, environment):
    with subprocess.Popen(
        profile.command(environment.get("BENCHMARK_SSH_CONFIG")),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        channel = ControlChannel(process)
        try:
            channel.send(
                "reference",
                contract_version=TARGET_CONTRACT_VERSION,
                backend_port=profile.backend_port,
                revision=profile.revision,
            )
            reply = channel.reply()
            if reply.get("ready") is not True:
                raise ValueError("External benchmark reference endpoint did not become ready")
            check_contract(reply)
            samples = sample_reference(
                profile.benchmark_endpoint, transfer_seconds=TRANSFER_SECONDS
            )
            samples.update(
                target_cpu=reply["target_cpu"],
                generator_cpu=cpu_reference(),
                target_environment=reply["target_environment"],
            )
            channel.send("stop")
            if process.wait(timeout=15):
                raise ValueError("External benchmark reference endpoint failed to stop")
            return samples
        finally:
            if process.poll() is None:
                process.kill()


@contextmanager
def worker_channel(command):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        try:
            yield ControlChannel(process)
        finally:
            # EOF releases the remote lease even if the caller was cancelled during startup.
            with suppress(BrokenPipeError):
                process.stdin.close()
            try:
                process.wait(timeout=CLEANUP_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()


@contextmanager
def prepared_target_builds(profile, adapters, ssh_config=None):
    if not isinstance(profile, TargetProfile):
        profile = TargetProfile.read(profile)
    specs = [{"language": adapter.language, "adapter": adapter.name} for adapter in adapters]
    with worker_channel(profile.command(ssh_config)) as channel:
        channel.send(
            "prepare",
            contract_version=TARGET_CONTRACT_VERSION,
            revision=profile.revision,
            workspace_dir=profile.workspace_dir,
            adapters=specs,
        )
        reply = channel.reply(profile.lease_seconds + CONTROL_SECONDS)
        if "error" in reply:
            raise ValueError(f"External build preparation failed: {reply['error']}")
        check_contract(reply)
        expected = {f"{spec['language']}/{spec['adapter']}" for spec in specs}
        builds = reply.get("builds")
        if not isinstance(builds, dict) or set(builds) != expected:
            raise ValueError("External target did not prepare every requested adapter")
        for build in builds.values():
            check_prepared_build(build)
        yield builds
        channel.send("stop")
        if channel.process.wait(timeout=15):
            raise ValueError("External target failed to release prepared builds")


class RemoteTargetSession(RemoteOperations):
    """Use the same target operations on an external machine with a configured endpoint."""

    def __init__(self, adapter, workspace, profile, *, load_cpus, ssh_config=None):
        self.adapter = adapter
        self.ssh_config = ssh_config
        self.evidence = workspace / "evidence"
        self.profile = (
            profile if isinstance(profile, TargetProfile) else TargetProfile.read(profile)
        )
        self.generator_cores = check_cpu_cores(load_cpus)
        self.channel = None
        self.control_finished = False

    def running(self, scenario, *, seed):
        return self._running({"scenario": scenario, "seed": seed})

    def running_cycle(self, order, seeds, prepared_build, launch_number):
        request = {
            "scenario": "cycle",
            "order": list(order),
            "seeds": seeds,
            "launch": launch_number,
            "prepared_build": prepared_build,
        }
        check_cycle(request)
        return self._running(request)

    @contextmanager
    def _running(self, workload):
        profile = self.profile
        run_id = uuid4().hex
        scenario = workload["scenario"]
        cycle = {}
        if scenario == "cycle":
            cycle = {
                "contract_version": TARGET_CONTRACT_VERSION,
                **{key: workload[key] for key in ("launch", "order", "seeds")},
                **{
                    key: workload["prepared_build"][key]
                    for key in ("build_sha256", "dependencies_sha256")
                },
            }
        write_json(
            self.evidence / "remote-target.json",
            {
                **cycle,
                "run_id": run_id,
                "revision": profile.revision,
                "benchmark_port": urlsplit(profile.benchmark_endpoint).port or 80,
                "backend_port": profile.backend_port,
                "lease_seconds": profile.lease_seconds,
                **external_deployment(scenario, profile.machine, profile.traffic_path),
                "generator_cpu_topology": self.generator_cores,
                "generator_runner": os.environ.get("RUNNER_NAME"),
                "generator_image": os.environ.get("ImageVersion"),
                "github_run_id": os.environ.get("GITHUB_RUN_ID"),
            },
        )
        command = profile.command(self.ssh_config) if self.ssh_config else profile.command()
        with worker_channel(command) as channel:
            self.channel = channel
            self.control_finished = False
            try:
                identity = {
                    "language": self.adapter.language,
                    "adapter": self.adapter.name,
                    **workload,
                    "revision": profile.revision,
                    "run_id": run_id,
                }
                ready = self.request(
                    "start",
                    contract_version=TARGET_CONTRACT_VERSION,
                    **identity,
                    backend_port=profile.backend_port,
                    workspace_dir=profile.workspace_dir,
                    lease_seconds=profile.lease_seconds,
                    machine=profile.machine,
                    traffic_path=profile.traffic_path,
                )
                if not ready.get("ready"):
                    self.collect(ready)
                    raise ValueError("Target did not report readiness")
                check_target_ready(ready, identity)
                try:
                    yield profile.benchmark_endpoint
                except BaseException:
                    channel.cleanup_deadline = monotonic() + CLEANUP_SECONDS
                    with suppress(OSError, ValueError):
                        self.stop()
                    raise
                else:
                    self.stop()
                if channel.process.wait(timeout=15):
                    raise ValueError("Target control process failed after returning evidence")
            finally:
                self.channel = None

    def stop(self):
        if self.control_finished:
            return
        if self.channel.awaiting_reply:
            self.channel.reply()
        if self.channel.archive_reply is not None:
            self.control_finished = True
            self.collect(self.channel.archive_reply)
        else:
            reply = self.request("stop")
            if not self.control_finished:
                self.collect(reply)

    def request(self, operation, **arguments):
        try:
            self.channel.send(operation, **arguments)
        except BrokenPipeError as error:
            # Close the failed buffer here so Popen cannot flush it again on exit.
            with suppress(BrokenPipeError):
                self.channel.process.stdin.close()
            self.control_finished = True
            try:
                reply = self.channel.reply()
            except OSError, ValueError:
                raise error from None
            if "archive" not in reply and "error" not in reply:
                raise error from None
        else:
            # A startup lease expiry still produces an archive after target cleanup.
            timeout = CONTROL_SECONDS + (self.profile.lease_seconds if operation == "start" else 0)
            reply = self.channel.reply(timeout)
        if "archive" in reply:
            self.control_finished = True
            self.collect(reply)
        return reply

    def collect(self, reply):
        if "archive" in reply:
            self.channel.fetch(reply["archive"], self.evidence / "remote-target.tar.gz")
        if "error" in reply:
            raise ValueError(f"External target failed: {reply['error']}")
        if "archive" not in reply:
            raise ValueError("External target did not send its evidence archive")

    def call(self, operation, **arguments):
        reply = self.request(operation, **arguments)
        if "error" in reply:
            raise ValueError(f"External target {operation} failed: {reply['error']}")
        if "result" not in reply:
            raise ValueError(f"External target {operation} did not return a result")
        return reply["result"]


if __name__ == "__main__":
    print(
        json.dumps(
            check_reference_path(TargetProfile.read(Path(sys.argv[1])), environment=os.environ)
        )
    )
