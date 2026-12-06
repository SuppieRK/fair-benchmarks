"""Measurement operations shared by local targets and external hosting adapters."""

import re
from contextlib import AbstractContextManager, closing
from http.client import HTTPConnection
from itertools import batched
from typing import Protocol
from urllib.parse import urlsplit

from harness.http import exchange
from harness.lifecycle import expect_health
from harness.resource_timeline import WINDOW_BOUNDARIES

TARGET_CONTRACT_VERSION = 2
TARGET_IDENTITY_FIELDS = ("revision", "language", "adapter", "scenario", "run_id", "seed")


class TargetSession(Protocol):
    """Own one exclusive framework process and expose the workload endpoint."""

    def running(self, scenario: str, *, seed: str) -> AbstractContextManager[str]: ...

    def ready(self) -> None: ...

    def sample(self, phase: str | None = None) -> dict: ...

    def warm_download_cache(self) -> dict: ...

    def verify_uploads(self, receipts: list) -> dict: ...


def check_contract(record):
    if type(record.get("contract_version")) is not int or (
        record["contract_version"] != TARGET_CONTRACT_VERSION
    ):
        raise ValueError("Incompatible benchmark target session contract")


def check_prepared_build(build):
    if not isinstance(build, dict) or not re.fullmatch(
        r"prepared-[A-Za-z0-9_-]{1,64}", str(build.get("build_id", ""))
    ):
        raise ValueError("Invalid prepared build ID")
    for key in ("build_sha256", "dependencies_sha256", "launch_sha256"):
        if not isinstance(build.get(key), str) or not re.fullmatch("[0-9a-f]{64}", build[key]):
            raise ValueError("Invalid prepared build checksum")


def target_ready(identity):
    return {
        "ready": True,
        "contract_version": TARGET_CONTRACT_VERSION,
        **({key: identity[key] for key in TARGET_IDENTITY_FIELDS} if identity else {}),
    }


def check_target_ready(reply, identity):
    check_contract(reply)
    if any(reply.get(key) != identity[key] for key in TARGET_IDENTITY_FIELDS):
        raise ValueError("Target readiness identifies another benchmark launch")


def upload_receipts(request):
    receipts = []
    for name, length, digest in request["receipts"]:
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z0-9-]{1,64}", name)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or not 0 <= int(length) <= 16 * 1024 * 1024
        ):
            raise ValueError("Invalid upload receipt")
        receipts.append((name, int(length), digest))
    return receipts


def execute_target_operation(session, command, request):
    if command == "verify_uploads":
        return session.verify_uploads(upload_receipts(request))
    if command == "sample":
        if "phase" not in request:
            return session.sample()
        phase = request["phase"]
        if not isinstance(phase, str) or phase not in WINDOW_BOUNDARIES:
            raise ValueError("Invalid resource sampling phase")
        return session.sample(phase)
    if command == "warm_download_cache":
        return session.warm_download_cache()
    raise ValueError(f"Unknown target operation: {command}")


class RemoteOperations:
    """Measurement semantics shared by external transports implementing call()."""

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
