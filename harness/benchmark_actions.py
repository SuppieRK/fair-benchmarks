"""Measure one reviewed server in six fresh launches on a GitHub-hosted runner."""

import json
import os
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harness.automation import adapter_matrix, select_server
from harness.benchmark_hosting import (
    COHORT_FILE,
    GENERATOR_INVENTORY,
    budget_launches,
    configure_target,
    run_action,
    run_reference_check,
)
from harness.benchmark_identity import measurement_revision
from harness.bundle_transfer import PUBLIC_BUILD_FIELDS, check_metadata
from harness.client_load import IdleLimits, continuous_idle_limits
from harness.cycle_inputs import (
    CANDIDATE_LAUNCHES,
    StagedInputs,
    check_fixture_disk,
    cycle_fixture_rate,
    cycle_order,
    prepare_driver,
    stage_inputs,
    window_plan,
)
from harness.host_inventory import (
    allocated_inventories,
    check_cpu_cores,
    host_inventory,
    runner_identity,
    select_guest_cpus,
)
from harness.http_templates import MAX_CONNECTIONS
from harness.peak import CONTINUOUS_FIXTURE_RECIPES
from harness.remote_target import prepared_target_builds
from harness.resource_timeline import phase
from harness.runtime import (
    CONTROL_ADAPTER,
    ROOT,
    Adapter,
    read_json,
    require_python,
    sha256_file,
    write_json,
)
from harness.target_contract import TARGET_CONTRACT_VERSION
from harness.verify import SCENARIOS

METHODOLOGY_VERSION = 8
CPU_OPTIONS = {"load_cpus", "load_cores"}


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


def check_dispatch(environment):
    # Actions expressions compare strings without regard to case.
    dispatch = (environment.get("GITHUB_EVENT_NAME"), environment.get("GITHUB_REF"))
    if dispatch != ("workflow_dispatch", "refs/heads/main"):
        raise ValueError("Dispatch the benchmark manually from refs/heads/main")
    runner_details = runner_identity(environment)
    if not runner_details or runner_details["environment"] != "github-hosted":
        raise ValueError("Run the benchmark cohort on a GitHub-hosted Actions runner")


@contextmanager
def record_launch_failure(row, stage):
    try:
        yield
    except (Exception, KeyboardInterrupt) as error:
        row["failure"] = {"type": type(error).__name__, "stage": stage}
        raise


def cycle_profiles(raw):
    profiles = json.loads(raw)
    if not isinstance(profiles, dict) or set(profiles) != set(SCENARIOS):
        raise ValueError("Configure all seven workload profiles")
    return {scenario: cycle_profile(scenario, profile) for scenario, profile in profiles.items()}


def cycle_profile(scenario, profile):
    fixed = {"seconds": 10, "repeat": 1, "launches": CANDIDATE_LAUNCHES}
    supported = {
        *fixed,
        *vars(IdleLimits()),
        *CPU_OPTIONS,
        *({"fixture_rows_per_connection"} if scenario in ("json", "upload") else set()),
        "warmup_seconds",
        "later_warmup_seconds",
        "fixture_rate",
        "concurrency",
    }
    if (
        not isinstance(profile, dict)
        or len(profile.keys() & CPU_OPTIONS) != 1
        or profile.keys() - supported
    ):
        raise ValueError(
            f"Configure one CPU selection and supported profile settings for {scenario}"
        )
    limits = continuous_idle_limits(scenario, profile)
    selected = {**fixed, "warmup_seconds": 10, "later_warmup_seconds": 5, **profile, **vars(limits)}
    if any(selected[k] != v for k, v in fixed.items()):
        raise ValueError(
            f"{scenario} requires six launches, one repetition and ten-second measurements"
        )
    for key in selected.keys() - CPU_OPTIONS - vars(limits).keys():
        if type(selected[key]) is not int or selected[key] < 1:
            raise ValueError(f"{scenario} requires a positive integer for {key}")
    if (
        "concurrency" not in profile
        or selected["warmup_seconds"] < 10
        or selected["later_warmup_seconds"] < 5
    ):
        raise ValueError(f"{scenario} requires concurrency and sufficient warm-up")
    cpus = load_cpu_ids(profile, scenario)
    check_cpu_cores(cpus)
    selected.pop("load_cores", None)
    selected["fixture_rate"] = cycle_fixture_rate(scenario, selected)
    if scenario in CONTINUOUS_FIXTURE_RECIPES:
        if selected["concurrency"] > MAX_CONNECTIONS:
            raise ValueError(f"{scenario} exceeds the recipe connection limit")
        selected.pop("fixture_rows_per_connection", None)
        selected["fixture_recipe"] = CONTINUOUS_FIXTURE_RECIPES[scenario]
    return {**selected, "load_cpus": cpus}


def validate_selection(environment):
    select_server(environment["BENCHMARK_SERVER"])
    return cycle_profiles(environment["BENCHMARK_LOAD_PROFILES"])


def stage_identity(environment):
    return {
        key: environment[key]
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "BENCHMARK_SERVER")
    }


def stage(environment):
    check_dispatch(environment)
    stage_inputs(
        Path(environment["RUNNER_TEMP"]),
        validate_selection(environment),
        stage_identity(environment),
    )
    return 0


def generator_inventory(results, profiles, environment):
    return allocated_inventories(
        profiles,
        lambda cpus: host_inventory(results, cpus, role="generator", environment=environment),
    )


def cycle_manifest(environment, selected, profiles, staged, phases):
    revision = environment["GITHUB_SHA"]
    return {
        "revision": revision,
        "harness_revision": measurement_revision(revision),
        "methodology_version": METHODOLOGY_VERSION,
        "target_contract_version": TARGET_CONTRACT_VERSION,
        "methodology_sha256": sha256_file(ROOT / "site/METHODOLOGY.md"),
        "github_run_id": environment["GITHUB_RUN_ID"],
        "github_run_attempt": environment["GITHUB_RUN_ATTEMPT"],
        "runner": environment.get("RUNNER_NAME"),
        "runner_image": environment.get("ImageVersion"),
        "adapters": [selected],
        "server_roster": sorted(
            f"{a['language']}/{a['adapter']}" for a in adapter_matrix(ROOT)["include"]
        ),
        "seeds": staged["seeds"],
        "order_seed": staged["order_seed"],
        "load_profiles": profiles,
        "launches": [],
        "reference_path": {},
        "prepared_builds": {},
        "phases": phases,
    }


def write_manifest(path, cohort):
    pending = path.with_suffix(".pending")
    write_json(pending, cohort)
    pending.replace(path)


def checkpoint_if_retained(work, results, name, cohort, row, checkpoint, markers):
    if (work / "evidence.tar.gz.sha256").is_file():
        out = results / name
        out.mkdir()
        for filename in ("evidence.tar.gz", "evidence.tar.gz.sha256"):
            (work / filename).rename(out / filename)
        with (
            record_launch_failure(row, "checkpoint"),
            phase(cohort["phases"], f"checkpoint-{name}"),
        ):
            checkpoint(results, out, cohort, markers)


def run_cycle(environment, *, results, checkpoint, budget=budget_launches):
    from harness.cycle_measure import measure_launch, retain_recorded_failure

    check_dispatch(environment)
    profiles = validate_selection(environment)
    revision = environment["GITHUB_SHA"]
    runner = Path(environment["RUNNER_TEMP"])
    selected = select_server(environment["BENCHMARK_SERVER"])
    candidate = Adapter(selected["language"], selected["adapter"])
    control = Adapter("python", CONTROL_ADAPTER)
    root = runner / "benchmark-stage"
    staged = read_json(root / "stage.json")
    if staged["identity"] != stage_identity(environment) or staged["profiles"] != profiles:
        raise ValueError("Staged inputs do not match this dispatch and its profiles")
    metadata = json.loads(environment["BENCHMARK_BUNDLE_METADATA"])
    check_metadata(metadata)
    inputs = StagedInputs(root, staged)
    orders = [cycle_order(staged["order_seed"], n) for n in range(CANDIDATE_LAUNCHES + 1)]
    durations = [
        sum(
            seconds
            for pos, work in enumerate(order)
            for _, seconds in window_plan(profiles[work], number, pos)
        )
        for number, order in enumerate(orders)
    ]
    with tempfile.TemporaryDirectory(dir=runner, prefix="benchmark-private.") as temporary:
        directory = Path(temporary)
        profile, target_file, ssh_path, markers = configure_target(environment, directory, revision)
        job = budget(durations, profile, float(environment["BENCHMARK_STARTED"]))
        results.mkdir(parents=True)
        inventory = generator_inventory(results, profiles, environment)
        write_json(results / GENERATOR_INVENTORY, inventory)
        phases = {"stage": staged["phase"]}
        cohort = cycle_manifest(environment, selected, profiles, staged, phases)
        release = read_json(runner / "benchmark-input-bundles/temurin-release.json")
        cohort["jdk_build"] = release["build"]
        cohort["jdk_release"] = release
        cohort["conformance_bundle"] = metadata["conformance"]
        manifest = results / COHORT_FILE
        write_manifest(manifest, cohort)
        reference_env = {
            **environment,
            "BENCHMARK_SSH_CONFIG": str(ssh_path),
            "BENCHMARK_REFERENCE_CPUS": json.dumps(
                sorted({cpu for profile in profiles.values() for cpu in profile["load_cpus"]})
            ),
        }
        try:
            with ExitStack() as stack:
                with phase(phases, "prepare"):
                    builds = stack.enter_context(
                        prepared_target_builds(
                            profile,
                            candidate,
                            runner / "benchmark-input-bundles",
                            metadata,
                            ssh_config=ssh_path,
                        )
                    )
                    cohort["prepared_builds"] = {
                        name: {key: identity[key] for key in PUBLIC_BUILD_FIELDS}
                        for name, identity in builds.items()
                    }
                with phase(phases, "reference_before"):
                    cohort["reference_path"]["before"] = run_reference_check(
                        target_file, environment=reference_env
                    )
                write_manifest(manifest, cohort)
                for number, order in enumerate(orders):
                    name = f"launch-{number}" if number else "control"
                    adapter = candidate if number else control
                    with tempfile.TemporaryDirectory(dir=directory, prefix=f"{name}.") as workspace:
                        work = Path(workspace)
                        row = {"launch": number, "order": order, "exit_code": 1}
                        cohort["launches"].append(row)
                        write_manifest(manifest, cohort)
                        try:
                            with record_launch_failure(row, "budget"):
                                job.check(number)
                            with (
                                record_launch_failure(row, "launch"),
                                job.measure(number),
                                phase(phases, name),
                            ):
                                row["exit_code"] = measure_launch(
                                    adapter,
                                    work,
                                    profile,
                                    inputs,
                                    builds[f"{adapter.language}/{adapter.name}"],
                                    number,
                                    order,
                                    ssh_config=ssh_path,
                                    generator_host=inventory,
                                )
                            if row["exit_code"]:
                                retain_recorded_failure(row, work / "evidence/launch.json")
                        finally:
                            write_manifest(manifest, cohort)
                            checkpoint_if_retained(
                                work, results, name, cohort, row, checkpoint, markers
                            )
                    if row["exit_code"]:
                        break
                with phase(phases, "reference_after"):
                    cohort["reference_path"]["after"] = run_reference_check(
                        target_file, environment=reference_env
                    )
        finally:
            write_manifest(manifest, cohort)
            # The post-run Actions step audits and retains this last manifest, even on failure.
        return int(any(row["exit_code"] for row in cohort["launches"]))


if __name__ == "__main__":
    require_python()
    action = sys.argv[1] if len(sys.argv) == 2 else "run"
    if action == "build-driver":
        prepare_driver(Path(os.environ["RUNNER_TEMP"]))
    elif action == "preflight":
        check_fixture_disk(Path(os.environ["RUNNER_TEMP"]), validate_selection(os.environ))
    else:
        sys.exit(
            stage(os.environ) if action == "stage" else run_action(action, os.environ, run_cycle)
        )
