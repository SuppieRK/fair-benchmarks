"""Measurement operations shared by local targets and external hosting adapters."""

import re
from contextlib import AbstractContextManager, closing
from http.client import HTTPConnection
from itertools import batched
from time import sleep
from typing import Protocol
from urllib.parse import urlsplit

from harness.http import exchange
from harness.lifecycle import expect_health
from harness.resource_timeline import WINDOW_BOUNDARIES
from harness.verify import SCENARIOS

CONTROL_SECONDS = 180
CLEANUP_SECONDS = 15
TARGET_CONTRACT_VERSION = 6
TARGET_IDENTITY_FIELDS = ("revision", "language", "adapter", "scenario", "run_id")


class TargetSession(Protocol):
    """Own one exclusive framework process and expose the workload endpoint."""

    def running(self, scenario: str, *, seed: str) -> AbstractContextManager[str]: ...

    def ready(self) -> None: ...

    def sample(self, phase: str | None = None) -> dict: ...

    def warm_download_cache(self) -> dict: ...

    def reset_uploads(self) -> dict: ...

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
    if type(build.get("bundle_bytes")) is not int or build["bundle_bytes"] < 1:
        raise ValueError("Invalid prepared bundle size")
    for key in ("build_sha256", "dependencies_sha256", "launch_sha256", "bundle_sha256"):
        if not isinstance(build.get(key), str) or not re.fullmatch("[0-9a-f]{64}", build[key]):
            raise ValueError("Invalid prepared build checksum")


def check_cycle(request):
    order = request.get("order")
    if not isinstance(order, list) or len(order) != len(SCENARIOS) or set(order) != set(SCENARIOS):
        raise ValueError("Cycle order must contain each workload exactly once")
    seeds = request.get("seeds")
    if (
        not isinstance(seeds, dict)
        or set(seeds) != set(SCENARIOS)
        or any(
            not isinstance(seed, str) or not re.fullmatch("[0-9a-f]{32}", seed)
            for seed in seeds.values()
        )
    ):
        raise ValueError("Cycle requires a seed for every workload")
    if type(request.get("launch")) is not int or request["launch"] not in range(7):
        raise ValueError("Invalid cycle launch number")
    check_prepared_build(request.get("prepared_build"))


def identity_fields(identity):
    fields = (
        ("order", "seeds", "launch", "prepared_build")
        if identity["scenario"] == "cycle"
        else ("seed", "prepared_build")
    )
    return (*TARGET_IDENTITY_FIELDS, *fields)


def target_ready(identity):
    return {
        "ready": True,
        "contract_version": TARGET_CONTRACT_VERSION,
        **({key: identity[key] for key in identity_fields(identity)} if identity else {}),
    }


def check_target_ready(reply, identity):
    check_contract(reply)
    if any(reply.get(key) != identity[key] for key in identity_fields(identity)):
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
    if command == "reset_uploads":
        return session.reset_uploads()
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
        # This probe runs before the generator and its traffic clock start.
        for attempt in range(3):
            try:
                with closing(
                    HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
                ) as connection:
                    expect_health(exchange(connection, "GET", "/health"))
                return
            except ConnectionError, TimeoutError:
                if attempt == 2:
                    raise
                sleep(0.1)

    def sample(self, phase=None):
        return self.call("sample", phase=phase) if phase else self.call("sample")

    def warm_download_cache(self):
        return self.call("warm_download_cache")

    def reset_uploads(self):
        return self.call("reset_uploads")

    def verify_uploads(self, receipts):
        failures = {}
        for batch in batched(receipts, 256):
            result = self.call("verify_uploads", receipts=batch)
            if not isinstance(result, dict) or not result.keys() <= {row[0] for row in batch}:
                raise ValueError("External target sent invalid upload verification evidence")
            failures.update(result)
        return failures
