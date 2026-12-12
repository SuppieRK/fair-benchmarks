"""Measure one reviewed server in six fresh launches on a GitHub-hosted runner."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harness.automation import adapter_matrix, select_server
from harness.benchmark_hosting import (
    COHORT_FILE,
    GENERATOR_INVENTORY,
    UnsafeCheckpoint,
    budget_launches,
    configure_target,
    run_action,
    run_reference_check,
)
from harness.benchmark_identity import measurement_revision
from harness.bundle_transfer import PUBLIC_BUILD_FIELDS, check_metadata
from harness.continuous_demand import (
    METHODOLOGY_VERSION,
    reserve_socket_capacity,
    workload_settings,
)
from harness.cycle_inputs import (
    CANDIDATE_LAUNCHES,
    StagedInputs,
    check_fixture_disk,
    cycle_order,
    cycle_seeds,
    prepare_driver,
    stage_inputs,
)
from harness.host_inventory import (
    allocated_inventories,
    host_inventory,
    runner_identity,
    select_guest_cpus,
)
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


def stage_identity(environment):
    return {
        key: environment[key]
        for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "BENCHMARK_SERVER")
    }


def preflight(environment):
    select_server(environment["BENCHMARK_SERVER"])
    check_fixture_disk(Path(environment["RUNNER_TEMP"]), workload_settings(select_guest_cpus()))


def generator_inventory(results, profiles, environment):
    return allocated_inventories(
        profiles,
        lambda cpus: host_inventory(results, cpus, role="generator", environment=environment),
    )


def cycle_manifest(environment, selected, profiles, seeds):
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
        "seeds": {key: seeds[key] for key in profiles},
        "order_seed": seeds["order"],
        "load_profiles": profiles,
        "launches": [],
        "reference_path": {},
        "prepared_builds": {},
        "phases": {},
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
            try:
                checkpoint(results, out, cohort, markers)
            except UnsafeCheckpoint as error:
                if name != "control":
                    raise
                row.update(exit_code=1, failure={"type": "ValueError", "stage": "checkpoint"})
                shutil.rmtree(out)
                print(f"Control checkpoint withheld by the evidence audit. {error}", flush=True)


def cycle_schedule(profiles, order_seed):
    orders = [cycle_order(order_seed, n) for n in range(CANDIDATE_LAUNCHES + 1)]
    launch_seconds = sum(
        profile["seconds"] + profile["warmup_seconds"] for profile in profiles.values()
    )
    durations = [launch_seconds] * len(orders)
    return orders, durations


def stage_cycle(runner, environment, cohort, cpus, target_file, reference_env):
    phases = cohort["phases"]
    with phase(phases, "reference_before"):
        reference = reference_evidence(target_file, reference_env)
        cohort["reference_path"]["before"] = reference
    capacity = reserve_socket_capacity()
    profiles = workload_settings(cpus, capacity)
    cohort.update(load_profiles=profiles, socket_capacity=capacity)
    with phase(phases, "stage"):
        staged = stage_inputs(runner, profiles, stage_identity(environment))
    return StagedInputs(runner / "benchmark-stage", staged)


def reference_evidence(target_file, environment):
    try:
        return run_reference_check(target_file, environment=environment)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {"failure": {"type": type(error).__name__, "stage": "reference"}}


def run_cycle(environment, *, results, checkpoint, budget=budget_launches):
    from harness.cycle_measure import measure_launch, retain_recorded_failure

    check_dispatch(environment)
    revision = environment["GITHUB_SHA"]
    runner = Path(environment["RUNNER_TEMP"])
    selected = select_server(environment["BENCHMARK_SERVER"])
    candidate = Adapter(selected["language"], selected["adapter"])
    control = Adapter("python", CONTROL_ADAPTER)
    metadata = json.loads(environment["BENCHMARK_BUNDLE_METADATA"])
    check_metadata(metadata)
    cpus = select_guest_cpus()
    profiles = workload_settings(cpus)
    results.mkdir(parents=True)
    inventory = generator_inventory(results, profiles, environment)
    write_json(results / GENERATOR_INVENTORY, inventory)
    cohort = cycle_manifest(environment, selected, profiles, cycle_seeds(runner))
    phases = cohort["phases"]
    manifest = results / COHORT_FILE
    write_manifest(manifest, cohort)
    with tempfile.TemporaryDirectory(dir=runner, prefix="benchmark-private.") as temporary:
        directory = Path(temporary)
        try:
            with record_launch_failure(cohort, "setup"):
                profile, target_file, ssh_path, markers = configure_target(
                    environment, directory, revision
                )
                reference_env = {
                    **environment,
                    "BENCHMARK_SSH_CONFIG": str(ssh_path),
                    "BENCHMARK_REFERENCE_CPUS": json.dumps(sorted(cpus)),
                }
                inputs = stage_cycle(runner, environment, cohort, cpus, target_file, reference_env)
                orders, durations = cycle_schedule(cohort["load_profiles"], cohort["order_seed"])
                job = budget(durations, profile, float(environment["BENCHMARK_STARTED"]))
                release = read_json(runner / "benchmark-input-bundles/temurin-release.json")
                cohort["jdk_build"] = release["build"]
                cohort["jdk_release"] = release
                cohort["conformance_bundle"] = metadata["conformance"]
            write_manifest(manifest, cohort)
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
                                    evidence_markers=markers,
                                )
                            if row["exit_code"]:
                                retain_recorded_failure(row, work / "evidence/launch.json")
                        finally:
                            write_manifest(manifest, cohort)
                            checkpoint_if_retained(
                                work, results, name, cohort, row, checkpoint, markers
                            )
                    if row["exit_code"] and (
                        row["exit_code"] != 1 or row.get("failure", {}).get("stage") == "session"
                    ):
                        break
                with phase(phases, "reference_after"):
                    cohort["reference_path"]["after"] = reference_evidence(
                        target_file, reference_env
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
        preflight(os.environ)
    else:
        sys.exit(run_action(action, os.environ, run_cycle))
