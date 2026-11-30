"""Supply the same prepared adapter and foreground process to every feature."""

import os
from contextlib import ExitStack
from pathlib import Path
from random import Random
from secrets import randbits, token_hex
from time import monotonic

import pytest

from harness.catalog import records_from_words
from harness.events import wire
from harness.lifecycle import Target, prepare_fixtures
from harness.probes import complete_routes
from harness.runtime import Adapter, require_python, source_hashes
from harness.trace import download_trace

RUNNING_TARGET = pytest.StashKey[Target]()


def pytest_addoption(parser):
    group = parser.getgroup("benchmark adapter")
    group.addoption("--language", choices=("java", "python"), default="java")
    group.addoption("--adapter")
    group.addoption("--state", type=Path)
    group.addoption(
        "--measure", action="store_true", help="Exercise a separately started measurement target."
    )
    group.addoption(
        "--review", action="store_true", help="Run the full postflight and download syscall audit."
    )


@pytest.fixture(scope="session")
def measurement(request):
    return request.config.getoption("--measure")


@pytest.fixture(scope="session")
def target(request, tmp_path_factory, measurement):
    if RUNNING_TARGET in request.config.stash:
        yield request.config.stash[RUNNING_TARGET]
        return
    require_python()
    name = request.config.getoption("--adapter")
    if not name:
        pytest.fail("Supply --adapter NAME to run contribution tests.")
    workspace = request.config.getoption("--state") or tmp_path_factory.mktemp(f"verify-{name}")
    workspace = workspace.resolve()
    adapter = Adapter(request.config.getoption("--language"), name)
    started = monotonic()
    try:
        prepared = adapter.prepare(workspace)
    except (OSError, RuntimeError, ValueError) as error:
        pytest.exit(f"Could not prepare {adapter.language}/{adapter.name}: {error}", returncode=1)
    fixtures = workspace / "fixtures"
    prepare_fixtures(fixtures)
    random = Random(randbits(128))
    records = records_from_words(
        [tuple(random.getrandbits(32) for _ in range(8)) for _ in range(16400)]
    )
    (fixtures / "catalog.json").write_bytes(wire(records))
    (fixtures / "signing-key").write_bytes(os.urandom(32))
    context = workspace / "evidence/conformance"
    review = request.config.getoption("--review")
    if review:
        source_hashes(adapter, workspace / "evidence/source.sha256")
    paths = prepare_download_paths(fixtures)
    trace = download_trace(context, paths) if review else ()
    service = Target(
        prepared, context, fixtures, coverage=not measurement, trace=trace, download_paths=paths
    )
    with ExitStack() as stack:
        try:
            stack.enter_context(service.running())
        except (AssertionError, OSError, RuntimeError) as error:
            pytest.exit(f"Could not start {adapter.language}/{adapter.name}: {error}", returncode=1)
        if reporter := request.config.pluginmanager.getplugin("terminalreporter"):
            reporter.write_line(
                f"Prepared and started {adapter.language}/{adapter.name} in {monotonic() - started:.2f}s"
            )
        yield service
        if review:
            complete_routes(service)


def prepare_download_paths(fixtures):
    original, later = (fixtures / "files" / f"dl-{token_hex(10)}.bin" for _ in range(2))
    original.write_bytes(os.urandom(15013))
    original.chmod(0o444)
    return original, later
