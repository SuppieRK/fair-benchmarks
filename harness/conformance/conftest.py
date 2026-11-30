"""Supply the same prepared adapter and foreground process to every feature."""

from pathlib import Path

import pytest

from harness.lifecycle import Target
from harness.runtime import Adapter, require_python
from harness.verify import verification_target

RUNNING_TARGET = pytest.StashKey[Target]()


def pytest_addoption(parser):
    group = parser.getgroup("benchmark adapter")
    group.addoption("--language", choices=("java", "python"), default="java")
    group.addoption("--adapter")
    group.addoption("--state", type=Path)
    group.addoption(
        "--measure", action="store_true", help="Exercise a separately started measurement target."
    )


@pytest.fixture(scope="session")
def measurement(request):
    return request.config.getoption("--measure")


@pytest.fixture(scope="session")
def target(request, tmp_path_factory):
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
    try:
        prepared = adapter.prepare(workspace)
        service = verification_target(
            prepared, workspace / "fixtures", workspace / "evidence/conformance"
        )
    except (OSError, RuntimeError, ValueError) as error:
        pytest.exit(f"Could not prepare {adapter.language}/{adapter.name}: {error}", returncode=1)
    with service.running():
        yield service
