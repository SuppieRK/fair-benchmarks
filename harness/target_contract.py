"""Measurement operations shared by local targets and external hosting adapters."""

from contextlib import AbstractContextManager
from typing import Protocol

TARGET_CONTRACT_VERSION = 1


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
