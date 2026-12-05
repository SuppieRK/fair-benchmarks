"""Run one comparable scenario cohort on a GitHub-hosted Actions runner."""

import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from argparse import Namespace
from pathlib import Path

from harness.automation import adapter_matrix, install_java, release_asset
from harness.corpus import fixed_seed
from harness.measure import ZRK_VERSION
from harness.peak import validate_profile
from harness.remote_target import TargetProfile
from harness.runtime import ROOT, require_python, write_json
from harness.target_session import check_cpu_cores
from harness.verify import SCENARIOS

PROFILE_OPTIONS = ("load_cpus", "concurrency", "seconds", "warmup_seconds", "repeat")
ZRK_ASSET = f"zrk-{ZRK_VERSION}-x86_64-linux.tar.gz"
ZRK_SHA256 = "7416bf9260b262ffe748f58201fdb919dee295489945c954898a8ab26ec866d6"


def profile_arguments(scenario, raw_profiles):
    profiles = json.loads(raw_profiles)
    if not isinstance(profiles, dict) or set(profiles) != set(SCENARIOS):
        raise ValueError(f"Configure a load profile for every scenario: {', '.join(SCENARIOS)}")
    profile = profiles[scenario]
    if not isinstance(profile, dict) or set(profile) not in (
        set(PROFILE_OPTIONS),
        {*PROFILE_OPTIONS, "fixture_rate"},
    ):
        raise ValueError(
            f"Set {', '.join(PROFILE_OPTIONS)} and optional fixture_rate for {scenario}"
        )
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
    if platform.machine() != "x86_64":
        raise ValueError("This workflow uses the pinned x86-64 Linux zrk release")
    asset = directory / ZRK_ASSET
    release_asset(
        f"https://github.com/zoxy-io/zrk/releases/download/v{ZRK_VERSION}/{ZRK_ASSET}",
        ZRK_SHA256,
        asset,
    )
    tool = directory / "zrk"
    with tarfile.open(asset, "r:gz") as archive:
        member = archive.getmember("zrk")
        if not member.isfile():
            raise ValueError("The pinned zrk release did not contain a regular executable")
        with archive.extractfile(member) as source, tool.open("wb") as executable:
            shutil.copyfileobj(source, executable)
    tool.chmod(0o700)
    return {"PILOT_ZRK": str(tool)}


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


def run_cohort(environment):
    if environment.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise ValueError("Run the benchmark cohort on a GitHub-hosted Actions runner")
    scenario = environment["BENCHMARK_SCENARIO"]
    if scenario not in SCENARIOS:
        raise ValueError(f"Unknown benchmark scenario {scenario}")
    profile, arguments = profile_arguments(scenario, environment.pop("BENCHMARK_LOAD_PROFILES"))
    target = environment.pop("BENCHMARK_TARGET_PROFILE")
    key = environment.pop("BENCHMARK_SSH_PRIVATE_KEY")
    host_keys = environment.pop("BENCHMARK_SSH_HOST_KEYS")
    if not key.strip() or not host_keys.strip():
        raise ValueError("Configure the benchmark SSH identity and verified host keys")
    revision = environment["GITHUB_SHA"]
    runner = Path(environment["RUNNER_TEMP"])
    results = runner / "benchmark-evidence"
    results.mkdir(exist_ok=True)
    seed_key = f"BENCH_{scenario.upper()}_SEED"
    seed = fixed_seed(scenario)
    adapters = adapter_matrix(ROOT)["include"]
    if not adapters:
        raise ValueError("No benchmark adapters are available")
    cohort = {
        "scenario": scenario,
        "revision": revision,
        "github_run_id": environment["GITHUB_RUN_ID"],
        "github_run_attempt": environment["GITHUB_RUN_ATTEMPT"],
        "runner": environment.get("RUNNER_NAME"),
        "runner_image": environment.get("ImageVersion"),
        "load_profile": profile,
        "seed": seed,
        "adapters": adapters,
        "outcomes": [],
    }
    manifest = results / "cohort.json"
    write_json(manifest, cohort)
    with tempfile.TemporaryDirectory(dir=runner, prefix="benchmark-tools.") as temporary:
        directory = Path(temporary)
        target_file = directory / "target.json"
        target_file.write_text(target, encoding="utf-8")
        if TargetProfile.read(target_file).revision != revision:
            raise ValueError("Benchmark target revision must match the reviewed Actions revision")
        generator = install_generator(scenario, directory)
        child_environment = {
            **environment,
            **generator,
            "BENCHMARK_SSH_CONFIG": str(ssh_config(directory, key, host_keys)),
            seed_key: seed,
        }
        for adapter in adapters:
            name = f"{adapter['language']}-{adapter['adapter']}"
            print(f"Running {scenario} for {name}", flush=True)
            with (results / f"{name}.log").open("wb") as log:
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
                        str(results),
                        "--target-profile",
                        str(target_file),
                        *arguments,
                    ],
                    env=child_environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
            cohort["outcomes"].append({**adapter, "exit_code": result.returncode})
            write_json(manifest, cohort)
    return int(any(outcome["exit_code"] for outcome in cohort["outcomes"]))


if __name__ == "__main__":
    require_python()
    sys.exit(run_cohort(os.environ))
