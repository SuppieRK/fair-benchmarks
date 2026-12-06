"""Run one comparable scenario cohort on a GitHub-hosted Actions runner."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from argparse import Namespace
from pathlib import Path
from time import monotonic

from harness.automation import adapter_matrix, install_java
from harness.benchmark_hosting import (
    COHORT_FILE,
    GENERATOR_INVENTORY,
    budget_launches,
    configure_target,
    run_action,
    run_reference_check,
)
from harness.benchmark_identity import measurement_revision
from harness.corpus import fixed_seed
from harness.host_inventory import (
    check_cpu_cores,
    host_inventory,
    runner_identity,
    select_guest_cpus,
)
from harness.peak import validate_profile
from harness.runtime import CONTROL_ADAPTER, ROOT, require_python, sha256_file, write_json
from harness.verify import SCENARIOS
from harness.window_quality import (
    MINIMUM_WARMUP_SECONDS,
    PLATEAU_MINIMUM_SECONDS,
    WORKLOAD_PROBE_METHODOLOGY,
    validate_cpu_floor,
)
from harness.zrk_build import build_zrk

PROFILE_OPTIONS = ("concurrency", "seconds", "warmup_seconds", "repeat")
CPU_OPTIONS = {"load_cpus", "load_cores"}
DEFAULT_LAUNCHES = 9
METHODOLOGY_VERSION = WORKLOAD_PROBE_METHODOLOGY


def load_cpu_ids(profile, scenario):
    if "load_cores" in profile:
        return select_guest_cpus(profile["load_cores"])
    cpus = profile["load_cpus"]
    if (
        not isinstance(cpus, list)
        or not cpus
        or any(type(cpu) is not int or cpu < 0 for cpu in cpus)
        or len(cpus) != len(set(cpus))
    ):
        raise ValueError(f"Select distinct nonnegative runner CPUs for {scenario}")
    return cpus


def profile_arguments(scenario, raw_profiles):
    profiles = json.loads(raw_profiles)
    if not isinstance(profiles, dict) or set(profiles) != set(SCENARIOS):
        raise ValueError(f"Configure a load profile for every scenario: {', '.join(SCENARIOS)}")
    profile = profiles[scenario]
    if (
        not isinstance(profile, dict)
        or not set(PROFILE_OPTIONS) <= profile.keys()
        or len(profile.keys() & CPU_OPTIONS) != 1
        or (
            profile.keys()
            - {*PROFILE_OPTIONS, *CPU_OPTIONS, "fixture_rate", "launches", "minimum_target_busy"}
        )
    ):
        raise ValueError(
            f"Set {', '.join(PROFILE_OPTIONS)} and one of load_cpus or load_cores for {scenario}"
        )
    launches = profile.get("launches", DEFAULT_LAUNCHES)
    if type(launches) is not int or launches < 2:
        raise ValueError(f"Set launches to an integer of at least two for {scenario}")
    profile["launches"] = launches
    if "minimum_target_busy" in profile:
        validate_cpu_floor(profile.pop("minimum_target_busy"))  # Superseded v5 setting.
    cpus = load_cpu_ids(profile, scenario)
    profile["load_cpus"] = cpus
    profile.pop("load_cores", None)
    check_cpu_cores(cpus)
    arguments = ["--load-cpus", ",".join(map(str, cpus))]
    for name in (*PROFILE_OPTIONS, "fixture_rate"):
        if name in profile:
            value = profile[name]
            if type(value) is not int:
                raise ValueError(f"Set {name} to an integer for {scenario}")
            arguments.extend((f"--{name.replace('_', '-')}", str(value)))
    validate_profile(Namespace(**{"fixture_rate": None, **profile}))
    check_publication_durations(profile, scenario)
    return profile, arguments


def check_publication_durations(profile, scenario):
    for key, minimum in (
        ("warmup_seconds", MINIMUM_WARMUP_SECONDS),
        ("seconds", PLATEAU_MINIMUM_SECONDS),
    ):
        value = profile.get(key)
        if type(value) is not int or value < minimum:
            raise ValueError(f"{scenario} requires {key} of at least {minimum}")


def validate_selection(environment):
    select_server(environment["BENCHMARK_SERVER"])
    profiles = json.loads(environment["BENCHMARK_LOAD_PROFILES"])
    for scenario in SCENARIOS:
        check_publication_durations(profiles[scenario], scenario)


def install_generator(scenario, directory):
    if scenario in {"webhook", "websocket"}:
        return {"PILOT_JAVA_HOME": str(install_java(directory / "temurin-27"))}
    return {"PILOT_ZRK": str(build_zrk(directory / "zrk-build"))}


def select_server(selected):
    adapters = adapter_matrix(ROOT)["include"]
    for adapter in adapters:
        if f"{adapter['language']}/{adapter['adapter']}" == selected:
            return adapter
    raise ValueError(f"Unknown benchmark server {selected!r}")


def launch_schedule(adapters, launches, seed):
    order = sorted(
        adapters,
        key=lambda a: hashlib.sha256(f"{seed}:{a['language']}/{a['adapter']}".encode()).digest(),
    )
    count = len(order)
    # Alternate forward and backward offsets so leaders and predecessors change together.
    positions = [
        0,
        *((index + 1) // 2 if index % 2 else count - index // 2 for index in range(1, count)),
    ]
    return [
        [order[(position + offset) % count] for position in positions] for offset in range(launches)
    ]


def launch_adapter(adapter, output, scenario, target_file, arguments, child_environment):
    name = f"{adapter['language']}-{adapter['adapter']}"
    print(f"Running {scenario} for {name}, {output.name}", flush=True)
    with (output / f"{name}.log").open("wb") as log:
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "harness",
                "run",
                "--scenario",
                scenario,
                "--language",
                adapter["language"],
                "--adapter",
                adapter["adapter"],
                "--out",
                str(output),
                "--target-profile",
                str(target_file),
                *arguments,
            ],
            env=child_environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
    return result.returncode


def check_dispatch(environment):
    # Actions expressions compare strings without regard to case.
    dispatch = (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF"))
    if dispatch != ("workflow_dispatch", "refs/heads/main"):
        raise ValueError("Dispatch the benchmark manually from refs/heads/main")
    runner_details = runner_identity(environment)
    if not runner_details or runner_details["environment"] != "github-hosted":
        raise ValueError("Run the benchmark cohort on a GitHub-hosted Actions runner")


def run_cohort(environment, *, results=None, checkpoint=None, budget=budget_launches):
    started = monotonic()
    check_dispatch(environment)
    scenario = environment["BENCHMARK_SCENARIO"]
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    profile, arguments = profile_arguments(scenario, environment.pop("BENCHMARK_LOAD_PROFILES"))
    revision = environment["GITHUB_SHA"]
    runner = Path(environment["RUNNER_TEMP"])
    if results is None:
        results = runner / "benchmark-evidence"
    seed_key = f"BENCH_{scenario.upper()}_SEED"
    seed = fixed_seed(scenario)
    adapters = [select_server(environment.get("BENCHMARK_SERVER"))]
    harness_revision = measurement_revision(revision)
    order_seed = (
        f"{revision}:{environment['GITHUB_RUN_ID']}:{environment['GITHUB_RUN_ATTEMPT']}:{scenario}"
    )
    rounds = launch_schedule(adapters, profile["launches"], order_seed)
    cohort = {
        "scenario": scenario,
        "revision": revision,
        "harness_revision": harness_revision,
        "server_roster": sorted(
            f"{a['language']}/{a['adapter']}" for a in adapter_matrix(ROOT)["include"]
        ),
        "github_run_id": environment["GITHUB_RUN_ID"],
        "github_run_attempt": environment["GITHUB_RUN_ATTEMPT"],
        "runner": environment.get("RUNNER_NAME"),
        "runner_image": environment.get("ImageVersion"),
        "load_profile": profile,
        "methodology_version": METHODOLOGY_VERSION,
        "methodology_sha256": sha256_file(ROOT / "site/METHODOLOGY.md"),
        "seed": seed,
        "adapters": adapters,
        "order_seed": order_seed,
        "rounds": rounds,
        "outcomes": [],
    }
    manifest = results / COHORT_FILE
    with tempfile.TemporaryDirectory(dir=runner, prefix="benchmark-tools.") as temporary:
        directory = Path(temporary)
        target_profile, target_file, ssh_path, markers = configure_target(
            environment, directory, revision
        )
        job = budget(profile, target_profile, started)
        results.mkdir(parents=True, exist_ok=True)
        write_json(manifest, cohort)
        write_json(
            results / GENERATOR_INVENTORY,
            host_inventory(
                results, profile["load_cpus"], role="generator", environment=environment
            ),
        )
        generator = install_generator(scenario, directory)
        child_environment = {
            **{
                name: value
                for name, value in environment.items()
                if not name.startswith("ACTIONS_")
            },
            **generator,
            "BENCHMARK_SSH_CONFIG": str(ssh_path),
            seed_key: seed,
        }
        cohort["reference_path"] = {
            "before": run_reference_check(target_file, environment=child_environment),
        }
        write_json(manifest, cohort)

        def run_anchor(phase):
            with job.launch(anchor=True):
                output = results / f"anchor-{phase}"
                output.mkdir()
                cohort["anchor_exit_codes"][phase] = launch_adapter(
                    {"language": "python", "adapter": CONTROL_ADAPTER},
                    output,
                    scenario,
                    target_file,
                    arguments,
                    child_environment,
                )
                write_json(manifest, cohort)
                if checkpoint:
                    checkpoint(results, output, cohort, markers)

        cohort["anchor_exit_codes"] = {}
        run_anchor("before")
        for number, order in enumerate(rounds, start=1):
            with job.launch(anchor=False):
                output = results / f"launch-{number}"
                output.mkdir()
                for adapter in order:
                    code = launch_adapter(
                        adapter,
                        output,
                        scenario,
                        target_file,
                        [
                            *arguments,
                            "--probe-order",
                            "baseline-first" if number % 2 else "probe-first",
                        ],
                        child_environment,
                    )
                    cohort["outcomes"].append({**adapter, "launch": number, "exit_code": code})
                    write_json(manifest, cohort)
                if checkpoint:
                    checkpoint(results, output, cohort, markers)
        run_anchor("after")
        cohort["reference_path"]["after"] = run_reference_check(
            target_file, environment=child_environment
        )
        write_json(manifest, cohort)
    return int(
        any(cohort["anchor_exit_codes"].values())
        or any(outcome["exit_code"] for outcome in cohort["outcomes"])
    )


if __name__ == "__main__":
    require_python()
    sys.exit(run_action(sys.argv[1] if len(sys.argv) == 2 else "run", os.environ, run_cohort))
