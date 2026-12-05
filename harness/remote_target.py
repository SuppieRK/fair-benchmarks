"""Control a dedicated benchmark target over SSH, separate from workload traffic."""

import hashlib
import json
import os
import re
import select
import shlex
import subprocess
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from http.client import HTTPConnection
from itertools import batched
from pathlib import PurePosixPath
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from harness.host_inventory import check_cpu_cores, external_deployment, machine_labels
from harness.http import exchange
from harness.lifecycle import expect_health
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.reference_path import sample_reference
from harness.runtime import read_json, write_json
from harness.target_contract import TARGET_CONTRACT_VERSION, check_contract, check_target_ready

CONTROL_SECONDS = 180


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

    def send(self, command, **arguments):
        if self.awaiting_reply:
            raise ValueError("A previous target control reply is still pending")
        self.awaiting_reply = True
        self.process.stdin.write((json.dumps({"command": command, **arguments}) + "\n").encode())
        self.process.stdin.flush()

    def read_chunk(self, deadline):
        timeout = max(0, deadline - monotonic())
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

    def reply(self):
        deadline = monotonic() + CONTROL_SECONDS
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
            samples = sample_reference(profile.benchmark_endpoint)
            channel.send("stop")
            if process.wait(timeout=15):
                raise ValueError("External benchmark reference endpoint failed to stop")
            return samples
        finally:
            if process.poll() is None:
                process.kill()


class RemoteTargetSession:
    """Use the same target operations on an external machine with a configured endpoint."""

    def __init__(self, adapter, workspace, profile, *, load_cpus):
        self.adapter = adapter
        self.evidence = workspace / "evidence"
        self.profile = TargetProfile.read(profile)
        self.generator_cores = check_cpu_cores(load_cpus)
        self.channel = None
        self.control_finished = False

    @contextmanager
    def running(self, scenario, *, seed):
        profile = self.profile
        run_id = uuid4().hex
        write_json(
            self.evidence / "remote-target.json",
            {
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
        with subprocess.Popen(
            profile.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as process:
            self.channel = ControlChannel(process)
            self.control_finished = False
            try:
                identity = {
                    "language": self.adapter.language,
                    "adapter": self.adapter.name,
                    "scenario": scenario,
                    "seed": seed,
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
                    with suppress(OSError, ValueError):
                        self.stop()
                    raise
                else:
                    self.stop()
                if process.wait(timeout=15):
                    raise ValueError("Target control process failed after returning evidence")
            finally:
                self.channel = None
                if process.poll() is None:
                    process.terminate()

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
            reply = self.channel.reply()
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

    def ready(self):
        endpoint = urlsplit(self.profile.benchmark_endpoint)
        with closing(HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)) as connection:
            expect_health(exchange(connection, "GET", "/health"))

    def sample(self, phase=None):
        return self.call("sample", phase=phase) if phase else self.call("sample")

    def warm_download_cache(self):
        return self.call("warm_download_cache")

    def verify_uploads(self, receipts):
        failures = {}
        for batch in batched(receipts, 256):
            result = self.call("verify_uploads", receipts=batch)
            if not isinstance(result, dict) or not result.keys() <= {row[0] for row in batch}:
                raise ValueError("External target sent invalid upload verification evidence")
            failures.update(result)
        return failures
