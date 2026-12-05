"""Run one comparable scenario cohort on a GitHub-hosted Actions runner."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from argparse import Namespace
from pathlib import Path

from harness.automation import adapter_matrix, install_java
from harness.corpus import fixed_seed
from harness.evidence_audit import audit_evidence, secret_markers
from harness.host_inventory import check_cpu_cores, host_inventory, runner_identity
from harness.peak import validate_profile
from harness.remote_target import TargetProfile
from harness.runtime import ROOT, read_json, require_python, sha256_file, write_json
from harness.verify import SCENARIOS
from harness.zrk_build import build_zrk

PROFILE_OPTIONS = ("load_cpus", "concurrency", "seconds", "warmup_seconds", "repeat")
DEFAULT_LAUNCHES = 6
METHODOLOGY_VERSION = 1
CONNECTION_FILE = "benchmark-connection.json"


def profile_arguments(scenario, raw_profiles):
    profiles = json.loads(raw_profiles)
    if not isinstance(profiles, dict) or set(profiles) != set(SCENARIOS):
        raise ValueError(f"Configure a load profile for every scenario: {', '.join(SCENARIOS)}")
    profile = profiles[scenario]
    if (
        not isinstance(profile, dict)
        or not set(PROFILE_OPTIONS) <= profile.keys()
        or (profile.keys() - {*PROFILE_OPTIONS, "fixture_rate", "launches"})
    ):
        raise ValueError(
            f"Set {', '.join(PROFILE_OPTIONS)} and optional fixture_rate and launches for {scenario}"
        )
    launches = profile.get("launches", DEFAULT_LAUNCHES)
    if type(launches) is not int or launches < 2:
        raise ValueError(f"Set launches to an integer of at least two for {scenario}")
    profile["launches"] = launches
    cpus = profile["load_cpus"]
    if (
        not isinstance(cpus, list)
        or not cpus
        or any(type(cpu) is not int or cpu < 0 for cpu in cpus)
        or len(cpus) != len(set(cpus))
    ):
        raise ValueError(f"Select distinct nonnegative runner CPUs for {scenario}")
    arguments = ["--load-cpus", ",".join(map(str, cpus))]
    check_cpu_cores(cpus)
    for name in (*PROFILE_OPTIONS[1:], "fixture_rate"):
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


def ssh_config(directory, key, host_keys):
    identity = directory / "target.key"
    identity.touch(mode=0o600, exist_ok=False)
    identity.write_text(key.rstrip() + "\n", encoding="utf-8")
    known_hosts = directory / "known_hosts"
    known_hosts.write_text(host_keys.rstrip() + "\n", encoding="utf-8")
    path = directory / "ssh_config"
    path.write_text(
        f"Host *\n"
        f"    IdentityFile {json.dumps(str(identity))}\n"
        f"    UserKnownHostsFile {json.dumps(str(known_hosts))}\n"
        "    IdentitiesOnly yes\n"
        "    GlobalKnownHostsFile none\n",
        encoding="utf-8",
    )
    return path


def repository_secret(environment, name):
    value = environment.pop(name, "")
    if not value.strip():
        raise ValueError(f"Configure the {name} repository secret")
    return value


def target_settings(environment):
    try:
        settings = json.loads(environment.pop("BENCHMARK_TARGET_PROFILE", ""))
    except json.JSONDecodeError:
        settings = None
    if not isinstance(settings, dict):
        raise ValueError("Set the BENCHMARK_TARGET_PROFILE repository variable to a JSON object")
    return {
        **settings,
        "ssh_destination": repository_secret(environment, "BENCHMARK_SSH_DESTINATION").strip(),
        "benchmark_endpoint": repository_secret(environment, "BENCHMARK_ENDPOINT").strip(),
    }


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


def run_cohort(environment, *, results=None):
    # Actions expressions compare strings without regard to case.
    dispatch = (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF"))
    if dispatch != ("workflow_dispatch", "refs/heads/main"):
        raise ValueError("Dispatch the benchmark manually from refs/heads/main")
    runner_details = runner_identity(environment)
    if not runner_details or runner_details["environment"] != "github-hosted":
        raise ValueError("Run the benchmark cohort on a GitHub-hosted Actions runner")
    scenario = environment["BENCHMARK_SCENARIO"]
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    profile, arguments = profile_arguments(scenario, environment.pop("BENCHMARK_LOAD_PROFILES"))
    target = target_settings(environment)
    key = repository_secret(environment, "BENCHMARK_SSH_PRIVATE_KEY")
    host_keys = repository_secret(environment, "BENCHMARK_SSH_HOST_KEYS")
    revision = environment["GITHUB_SHA"]
    runner = Path(environment["RUNNER_TEMP"])
    if results is None:
        results = runner / "benchmark-evidence"
    results.mkdir(exist_ok=True)
    seed_key = f"BENCH_{scenario.upper()}_SEED"
    seed = fixed_seed(scenario)
    adapters = adapter_matrix(ROOT)["include"]
    if not adapters:
        raise ValueError("No benchmark adapters are available")
    order_seed = (
        f"{revision}:{environment['GITHUB_RUN_ID']}:{environment['GITHUB_RUN_ATTEMPT']}:{scenario}"
    )
    rounds = launch_schedule(adapters, profile["launches"], order_seed)
    cohort = {
        "scenario": scenario,
        "revision": revision,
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
    manifest = results / "cohort.json"
    write_json(manifest, cohort)
    write_json(
        results / "generator-host.json",
        host_inventory(results, profile["load_cpus"], role="generator", environment=environment),
    )
    with tempfile.TemporaryDirectory(dir=runner, prefix="benchmark-tools.") as temporary:
        directory = Path(temporary)
        target_file = directory / "target.json"
        target_file.touch(mode=0o600, exist_ok=False)
        write_json(target_file, target)
        if TargetProfile.read(target_file).revision != revision:
            raise ValueError("Benchmark target revision must match the reviewed Actions revision")
        generator = install_generator(scenario, directory)
        child_environment = {
            **environment,
            **generator,
            "BENCHMARK_SSH_CONFIG": str(ssh_config(directory, key, host_keys)),
            seed_key: seed,
        }
        for number, order in enumerate(rounds, start=1):
            output = results / f"launch-{number}"
            output.mkdir()
            for adapter in order:
                name = f"{adapter['language']}-{adapter['adapter']}"
                print(f"Running {scenario} for {name}, launch {number}", flush=True)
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
                cohort["outcomes"].append(
                    {**adapter, "launch": number, "exit_code": result.returncode}
                )
                write_json(manifest, cohort)
    return int(any(outcome["exit_code"] for outcome in cohort["outcomes"]))


def run_suite(environment):
    runner = Path(environment["RUNNER_TEMP"])
    settings = dict(environment)
    if settings.pop("BENCHMARK_SCALEWAY_PROJECT_ID", ""):
        settings.update(read_json(runner / CONNECTION_FILE))
    markers = secret_markers(settings)
    artifact = runner / "benchmark-evidence"
    failed = False
    for scenario in SCENARIOS:
        print(f"::group::Benchmark {scenario}", flush=True)
        with tempfile.TemporaryDirectory(dir=runner, prefix=f"benchmark-{scenario}.") as temporary:
            results = Path(temporary) / "evidence"
            try:
                status = run_cohort({**settings, "BENCHMARK_SCENARIO": scenario}, results=results)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                print(f"{scenario} could not complete its cohort ({type(error).__name__}).")
                status = 1
            if (results / "cohort.json").is_file():
                try:
                    audit_evidence(results, markers)
                except (OSError, ValueError, tarfile.TarError) as error:
                    print(f"{scenario} evidence failed its connection privacy audit ({type(error).__name__}).")
                    status = 1
                else:
                    artifact.mkdir(exist_ok=True)
                    results.rename(artifact / f"benchmark-{scenario}-{settings['GITHUB_RUN_ATTEMPT']}")
            failed |= status != 0
        print("::endgroup::", flush=True)
    return int(failed)


if __name__ == "__main__":
    require_python()
    if sys.argv[1:] == ["check-profiles"]:
        for scenario in SCENARIOS:
            profile_arguments(scenario, os.environ["BENCHMARK_LOAD_PROFILES"])
    elif len(sys.argv) == 1:
        sys.exit(run_suite(os.environ))
    else:
        sys.exit("Use no arguments to benchmark or check-profiles for an untimed preflight")
