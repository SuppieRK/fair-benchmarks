"""SSH profile, control-channel framing and checksummed transport."""

import hashlib
import json
import os
import re
import select
import shlex
import subprocess
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import PurePosixPath
from time import monotonic
from urllib.parse import urlsplit

from harness.host_inventory import machine_labels
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.runtime import ROOT, read_json
from harness.target_contract import (
    CLEANUP_SECONDS,
    CONTROL_SECONDS,
)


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


MAX_CONTROL_BYTES = 2 * 1024**2


def worker_command(checkout, python, *, external_revision=None):
    if external_revision is None:
        worker = shlex.join((python, "-B", "-m", "harness.target_worker"))
    else:
        # Send trusted controller code. The external interpreter imports the checkout
        # only after the tracked bytes and modes match the requested revision.
        verifier = (ROOT / ".github/scripts/prepare-benchmark-target.py").read_text()
        worker = shlex.join((python, "-IB", "-c", verifier, "--external-worker", external_revision))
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
    managed_worker: bool = False

    @classmethod
    def read(cls, path):
        value = read_json(path)
        required = cls.__annotations__.keys() - {"machine", "managed_worker"}
        if (
            not isinstance(value, dict)
            or not required <= value.keys() <= cls.__annotations__.keys()
        ):
            raise ValueError(f"Set these target profile fields: {', '.join(sorted(required))}")
        profile = cls(**value)
        if type(profile.managed_worker) is not bool:
            raise ValueError("managed_worker must be a boolean")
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
            worker_command(
                self.checkout,
                self.python,
                external_revision=None if self.managed_worker else self.revision,
            ),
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
            if len(self.pending) > MAX_CONTROL_BYTES:
                raise ValueError("Target sent an oversized control response")
            self.read_chunk(deadline)
        if end > MAX_CONTROL_BYTES:
            raise ValueError("Target sent an oversized control response")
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
