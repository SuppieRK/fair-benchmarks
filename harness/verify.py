"""Run the shared pytest contract in a deliberate server lifecycle order."""

import os
from pathlib import Path
from random import Random
from secrets import randbits, token_hex
from time import monotonic

from harness.catalog import records_from_words
from harness.events import wire
from harness.lifecycle import Target, prepare_fixtures
from harness.probes import complete_routes
from harness.runtime import source_hashes
from harness.trace import download_trace

SCENARIOS = ("health", "json", "download", "catalog", "webhook", "websocket", "upload")
SPEC = {"json": "events"}
SUITE = Path(__file__).parent / "conformance"


def verification_target(prepared, fixtures, context, *, coverage=False, audit=False, ci=False):
    prepare_fixtures(fixtures)
    if not audit:
        random = Random(randbits(128))
        records = records_from_words(
            [tuple(random.getrandbits(32) for _ in range(8)) for _ in range(16400)]
        )
        (fixtures / "catalog.json").write_bytes(wire(records))
        (fixtures / "signing-key").write_bytes(os.urandom(32))
    original, later = (fixtures / "files" / f"dl-{token_hex(10)}.bin" for _ in range(2))
    original.write_bytes(os.urandom(15013))
    original.chmod(0o444)
    paths = (original, later)
    trace = download_trace(context, paths, required=ci) if audit else ()
    return Target(prepared, context, fixtures, coverage=coverage, trace=trace, download_paths=paths)


def verify_adapter(adapter, names, workspace, *, ci=False, review=False):
    started = monotonic()
    prepared = adapter.prepare(workspace)
    evidence = workspace / "evidence"
    if review:
        source_hashes(adapter, evidence / "source.sha256")
    target = verification_target(
        prepared, workspace / "fixtures", evidence / "conformance", coverage=ci
    )
    with target.running():
        print(
            f"Prepared and started {adapter.language}/{adapter.name} in {monotonic() - started:.2f}s"
        )
        status = run_checks(names, target=target, report=review)
        if (ci or review) and not status:
            complete_routes(target)
    if status or "download" not in names:
        return status
    audit = verification_target(
        prepared, workspace / "audit-fixtures", evidence / "download-audit", audit=True, ci=ci
    )
    if not audit.trace:
        print("download audit skipped (strace unavailable)")
        return 0
    print("Download syscall audit on a separate adapter process")
    with audit.running():
        return run_checks(("download",), target=audit, report=review)


def run_checks(names, *, target, measurement=False, report=False):
    import pytest

    from harness.conformance.conftest import RUNNING_TARGET

    args = ["-q", "-p", "no:cacheprovider", "--strict-config", "--strict-markers", "--tb=short"]
    if report:
        args.extend(("--junitxml", str(target.context / "results.xml")))
    if measurement:
        args.append("--measure")
    args.extend(str(SUITE / f"test_{SPEC.get(name, name)}.py") for name in names)

    class ExistingTarget:
        def pytest_configure(self, config):
            config.stash[RUNNING_TARGET] = target

    return int(pytest.main(args, plugins=[ExistingTarget()]))
