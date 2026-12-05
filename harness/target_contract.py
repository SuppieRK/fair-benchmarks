"""Measurement operations shared by local targets and external hosting adapters."""

import re
from contextlib import AbstractContextManager
from typing import Protocol

from harness.resource_timeline import WINDOW_BOUNDARIES

TARGET_CONTRACT_VERSION = 1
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
