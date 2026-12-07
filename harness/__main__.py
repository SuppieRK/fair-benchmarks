"""Build, verify and run an HTTP framework benchmark."""

import argparse
import sys
import tempfile
import traceback
from datetime import datetime, timezone
from pathlib import Path

from harness.runtime import ROOT, Adapter, require_python


def arguments(argv):
    from harness.verify import SCENARIOS

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("verify", "dependencies", "run"):
        command = commands.add_parser(mode, aliases=["peak"] if mode == "run" else [])
        command.set_defaults(mode=mode)
        command.add_argument("--language", choices=("java", "python"), default="java")
        command.add_argument("--adapter", required=True)
        command.add_argument("--out", type=Path, default=ROOT / "benchmark-results")
        if mode == "verify":
            checks = command.add_mutually_exclusive_group()
            checks.add_argument("--all", action="store_true")
            checks.add_argument("--ci", action="store_true")
            checks.add_argument("--startup", action="store_true")
            checks.add_argument("--scenario", choices=SCENARIOS)
        elif mode == "run":
            from harness.peak import add_arguments

            add_arguments(command)
    return parser.parse_args(argv)


def execute(config):
    adapter = Adapter(config.language, config.adapter)
    config.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    prefix = f"verify-{adapter.name}." if config.mode == "verify" else f"{stamp}-{adapter.name}."
    workspace = Path(tempfile.mkdtemp(dir=config.out.resolve(), prefix=prefix))
    if config.mode == "dependencies":
        adapter.prepare(workspace, dependencies_only=True)
        print(f"Dependency policy passed for {adapter.language}/{adapter.name}")
        return 0
    if config.mode == "run":
        from harness.peak import benchmark_interrupts, measure_peak

        with benchmark_interrupts():
            return measure_peak(adapter, config, workspace)
    from harness.verify import SCENARIOS, verify_adapter

    if config.all or config.ci:
        checks = ("startup", *SCENARIOS)
    elif config.startup:
        checks = ("startup",)
    elif config.scenario:
        checks = (config.scenario,)
    else:
        checks = ("startup", "health", "json")
    result = verify_adapter(
        adapter, checks, workspace, ci=config.ci, review=not config.ci and not config.startup
    )
    if not config.ci:
        print(f"Verification diagnostics: {workspace / 'evidence'}")
    return result


def main(argv=None):
    config = None
    try:
        if sys.platform != "linux":
            raise ValueError(
                "Use Linux or WSL2 for the benchmark harness. "
                "For verification from Windows or macOS, use Docker Compose in Linux container mode."
            )
        require_python()
        config = arguments(argv)
        return execute(config)
    except (AssertionError, OSError, RuntimeError, ValueError) as error:
        if str(error):
            print(str(error), file=sys.stderr)
        else:
            traceback.print_exc()
        if config and config.mode == "run":
            print(f"Benchmark controller exception: {type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
