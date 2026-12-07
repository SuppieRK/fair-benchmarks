"""Run the shared pytest contract in a deliberate server lifecycle order."""

import os
import struct
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from secrets import token_hex
from time import monotonic

from harness.catalog import records_from_words
from harness.events import wire
from harness.lifecycle import Target, prepare_fixtures
from harness.runtime import ROOT, source_hashes
from harness.trace import download_trace

SCENARIOS = ("health", "json", "download", "catalog", "webhook", "websocket", "upload")
SPEC = {"json": "test_events.py", "postflight": "postflight.py"}
SUITE = Path(__file__).parent / "conformance"


def check_suite_name(cycle, phase):
    return (
        f"{cycle['revision']}/{cycle['language']}/{cycle['adapter']}/{cycle['launch']}"
        f"/{cycle['run_id']}/{cycle['bundle_sha256']}/{phase}"
    )


def conformance(target, scenario, *, measurement=False, suite_name=None):
    log = target.context / "test.log"
    with log.open("w", encoding="utf-8") as file, redirect_stdout(file), redirect_stderr(file):
        result = run_checks(
            (scenario,),
            target=target,
            measurement=measurement,
            report=suite_name is not None,
            suite_name=suite_name,
        )
    if result:
        raise AssertionError(f"{scenario} conformance failed:\n{log.read_text()[-8000:]}")


def prepare_download_paths(fixtures):
    original, later = (fixtures / "files" / f"dl-{token_hex(10)}.bin" for _ in range(2))
    original.write_bytes(os.urandom(15013))
    original.chmod(0o444)
    return original, later


def verification_target(prepared, fixtures, context, *, coverage=False, audit=False, ci=False):
    prepare_fixtures(fixtures)
    if not audit:
        records = records_from_words(list(struct.iter_unpack(">8I", os.urandom(16400 * 32))))
        (fixtures / "catalog.json").write_bytes(wire(records))
        (fixtures / "signing-key").write_bytes(os.urandom(32))
    paths = prepare_download_paths(fixtures)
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
        checks = (*names, "postflight") if set(SCENARIOS).issubset(names) else names
        status = run_checks(checks, target=target, report=review or ci)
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
        return run_checks(("download",), target=audit, report=review or ci)


def run_checks(names, *, target, measurement=False, report=False, suite_name=None):
    import pytest

    from harness.conformance.conftest import RUNNING_TARGET

    args = [
        "-q",
        f"--rootdir={ROOT}",
        "-p",
        "no:cacheprovider",
        "--strict-config",
        "--strict-markers",
        "--tb=short",
    ]
    if suite_name:
        args.extend(("-o", "junit_suite_name=" + suite_name))
    if report:
        args.extend(("--junitxml", str(target.context / "results.xml")))
    if measurement:
        args.append("--measure")
    args.extend(str(SUITE / SPEC.get(name, f"test_{name}.py")) for name in names)

    class ExistingTarget:
        def pytest_configure(self, config):
            config.stash[RUNNING_TARGET] = target

    return int(pytest.main(args, plugins=[ExistingTarget()]))
