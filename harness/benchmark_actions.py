"""Run one comparable scenario cohort on a GitHub-hosted Actions runner."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from argparse import Namespace
from pathlib import Path
from time import monotonic

from harness.automation import adapter_matrix, install_java
from harness.benchmark_hosting import (
    CHECKPOINT_TIMEOUT,
    COHORT_BUDGET,
    configure_target,
    connection_settings,
)
from harness.benchmark_identity import measurement_revision
from harness.corpus import fixed_seed
from harness.evidence_audit import audit_evidence, secret_markers
from harness.host_inventory import (
    check_cpu_cores,
    host_inventory,
    runner_identity,
    select_guest_cpus,
)
from harness.peak import validate_profile
from harness.remote_target import check_reference_path
from harness.runtime import CONTROL_ADAPTER, ROOT, require_python, sha256_file, write_json
from harness.verify import SCENARIOS
from harness.zrk_build import build_zrk

PROFILE_OPTIONS = ("concurrency", "seconds", "warmup_seconds", "repeat")
CPU_OPTIONS = {"load_cpus", "load_cores"}
DEFAULT_LAUNCHES = 9
METHODOLOGY_VERSION = 2
COHORT_FILE = "cohort.json"
GENERATOR_INVENTORY = "generator-host.json"
ARTIFACT_CREDENTIALS = ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RUNTIME_URL", "ACTIONS_RESULTS_URL")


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
        or (profile.keys() - {*PROFILE_OPTIONS, *CPU_OPTIONS, "fixture_rate", "launches"})
    ):
        raise ValueError(
            f"Set {', '.join(PROFILE_OPTIONS)} and one of load_cpus or load_cores for {scenario}"
        )
    launches = profile.get("launches", DEFAULT_LAUNCHES)
    if type(launches) is not int or launches < 2:
        raise ValueError(f"Set launches to an integer of at least two for {scenario}")
    profile["launches"] = launches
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
    return profile, arguments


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


def checkpoint_launch(results, output, cohort, markers, credentials):
    files = [results / COHORT_FILE, results / GENERATOR_INVENTORY]
    files.extend(sorted(output.glob("*.log")))
    for name in ("evidence.tar.gz", "evidence.tar.gz.sha256"):
        files.extend(sorted(output.glob(f"*/{name}")))
    audit_evidence(output, markers)
    audit_evidence(results / COHORT_FILE, markers)
    audit_evidence(results / GENERATOR_INVENTORY, markers)
    artifact = f"benchmark-{cohort['scenario']}-{cohort['github_run_attempt']}-{output.name}"
    subprocess.run(
        [
            "node",
            ROOT / ".github/benchmark-artifacts/upload.mjs",
            artifact,
            results,
            *files,
        ],
        check=True,
        timeout=CHECKPOINT_TIMEOUT,
        env={**os.environ, **credentials},
    )
    shutil.rmtree(output)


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


def budget_launches(profile, target_profile):
    window_budget = profile["repeat"] * (profile["seconds"] + profile["warmup_seconds"])
    if window_budget + 120 >= target_profile.lease_seconds:
        raise ValueError("Leave at least two minutes of the target lease for setup and evidence")
    launch_budget = window_budget + 120 + CHECKPOINT_TIMEOUT
    if (profile["launches"] + 2) * launch_budget + 300 >= COHORT_BUDGET:
        raise ValueError("Leave at least five minutes of the job budget for setup and evidence")
    return launch_budget


def check_dispatch(environment):
    # Actions expressions compare strings without regard to case.
    dispatch = (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF"))
    if dispatch != ("workflow_dispatch", "refs/heads/main"):
        raise ValueError("Dispatch the benchmark manually from refs/heads/main")
    runner_details = runner_identity(environment)
    if not runner_details or runner_details["environment"] != "github-hosted":
        raise ValueError("Run the benchmark cohort on a GitHub-hosted Actions runner")


def run_cohort(environment, *, results=None, credentials=None):
    deadline = monotonic() + COHORT_BUDGET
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
        launch_budget = budget_launches(profile, target_profile)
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
            "before": check_reference_path(target_profile, environment=child_environment),
        }
        write_json(manifest, cohort)

        def run_anchor(phase):
            started = monotonic()
            if started + launch_budget + 120 >= deadline:
                raise TimeoutError("Insufficient job time for the anchor and final path check")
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
            if credentials:
                checkpoint_launch(results, output, cohort, markers, credentials)
            return monotonic() - started

        cohort["anchor_exit_codes"] = {}
        anchor_budget = max(launch_budget, run_anchor("before"))
        candidate_budget = launch_budget
        for number, order in enumerate(rounds, start=1):
            started = monotonic()
            if started + candidate_budget + anchor_budget + 120 >= deadline:
                raise TimeoutError(
                    "Insufficient job time for another launch and audited checkpoint"
                )
            output = results / f"launch-{number}"
            output.mkdir()
            for adapter in order:
                code = launch_adapter(
                    adapter, output, scenario, target_file, arguments, child_environment
                )
                cohort["outcomes"].append({**adapter, "launch": number, "exit_code": code})
                write_json(manifest, cohort)
            if credentials:
                checkpoint_launch(results, output, cohort, markers, credentials)
            candidate_budget = max(candidate_budget, monotonic() - started)
        run_anchor("after")
        cohort["reference_path"]["after"] = check_reference_path(
            target_profile, environment=child_environment
        )
        write_json(manifest, cohort)
    return int(
        any(cohort["anchor_exit_codes"].values())
        or any(outcome["exit_code"] for outcome in cohort["outcomes"])
    )


def run_action(action, environment):
    runner = Path(environment["RUNNER_TEMP"])
    settings = connection_settings(environment, runner)
    scenario = settings["BENCHMARK_SCENARIO"]
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    results = runner / "benchmark-evidence" / scenario
    if action == "audit":
        audit_evidence(results, secret_markers(settings))
        return 0
    if action != "run":
        raise ValueError("Expected run or audit")
    for name in (
        "BENCHMARK_SSH_DESTINATION",
        "BENCHMARK_ENDPOINT",
        "BENCHMARK_SSH_PRIVATE_KEY",
        "BENCHMARK_SSH_HOST_KEYS",
        "BENCHMARK_TARGET_PROFILE",
    ):
        environment.pop(name, None)
    credentials = {name: environment.pop(name, "") for name in ARTIFACT_CREDENTIALS}
    for name in credentials:
        settings.pop(name, None)
    if not credentials["ACTIONS_RUNTIME_TOKEN"] or not credentials["ACTIONS_RESULTS_URL"]:
        raise ValueError("Run the workload through the checkpointing Actions adapter")
    return run_cohort(settings, results=results, credentials=credentials)


if __name__ == "__main__":
    require_python()
    sys.exit(run_action(sys.argv[1] if len(sys.argv) == 2 else "run", os.environ))
