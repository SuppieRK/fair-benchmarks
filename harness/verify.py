"""Run the shared pytest contract in a deliberate server lifecycle order."""

from pathlib import Path

SCENARIOS = ("health", "json", "download", "catalog", "webhook", "websocket", "upload")
SPEC = {"json": "events"}
SUITE = Path(__file__).parent / "conformance"


def run_checks(
    names, *, language, adapter, workspace=None, review=False, target=None, measurement=False
):
    import pytest

    from harness.conformance.conftest import RUNNING_TARGET

    args = ["-q", "-p", "no:cacheprovider", "--strict-config", "--strict-markers", "--tb=short"]
    args.extend(("--language", language, "--adapter", adapter))
    if workspace is not None:
        args.extend(("--state", str(workspace)))
    if review:
        args.append("--review")
        if workspace is not None:
            args.extend(("--junitxml", str(workspace / "evidence/conformance/results.xml")))
    if measurement:
        args.append("--measure")
    args.extend(str(SUITE / f"test_{SPEC.get(name, name)}.py") for name in names)

    class ExistingTarget:
        def pytest_configure(self, config):
            config.stash[RUNNING_TARGET] = target

    plugins = [ExistingTarget()] if target is not None else []
    return int(pytest.main(args, plugins=plugins))
