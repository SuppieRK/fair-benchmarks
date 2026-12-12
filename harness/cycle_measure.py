"""Measure one fresh external process across the seven staged workloads."""

from harness.client_load import IdleLimits
from harness.cycle_inputs import window_plan
from harness.evidence_audit import redact_connection_diagnostics
from harness.host_inventory import (
    allocated_inventories,
    host_inventory,
    workload_inventory,
    workload_protocol,
)
from harness.measure import bundle
from harness.peak import (
    RUN_FAILURES,
    BenchmarkInterrupted,
    interruption_outcome,
    workload_window,
)
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.remote_target import RemoteTargetSession
from harness.resource_timeline import phase
from harness.runtime import read_json, write_json

RESULT_DOCUMENT = "result.json"


def workload_profile(adapter, scenario, load, seed):
    return {
        "schema": 1,
        "scenario": scenario,
        "adapter": f"{adapter.language}/{adapter.name}",
        "target_mode": "external",
        "target_cpus": None,
        "load_cpus": load["load_cpus"],
        "concurrency": load["concurrency"],
        **vars(IdleLimits.from_profile(load)),
        **({"fixture_recipe": load["fixture_recipe"]} if "fixture_recipe" in load else {}),
        "seconds": load["seconds"],
        "warmup_seconds": load["warmup_seconds"],
        "repetitions": 1,
        "mode": "closed-loop",
        "rank_eligible": False,
        "traffic_protocol": workload_protocol(scenario),
        "seed": seed,
    }


def measure_workload(session, endpoint, inputs, directory, profile):
    scenario = profile["scenario"]
    outcome = read_json(directory / RESULT_DOCUMENT)
    outcome["status"] = "execution_failed"
    windows = directory / "windows"
    windows.mkdir()
    name, seconds = window_plan(profile)
    try:
        driver, prepared = inputs.prepare(endpoint, windows, scenario, (name, seconds))
        try:
            profile.update(
                generator=driver.version, workers=driver.threads, connections=driver.connections
            )
            write_json(directory / "profile.json", profile)
            window = workload_window(session, driver, prepared, scenario)
            if window.get("failure"):
                reason = window["failure"]["type"]
                window["failure"] = {"type": reason, "stage": name}
                outcome["failure"] = {"type": reason, "stage": scenario}
            write_json(prepared.path / "window.json", window)
        finally:
            inputs.release(scenario, prepared)
        verdict = window["verdict"]
        goodput = window.get("goodput")
        outcome["windows"].append(
            {
                "evidence": f"windows/{name}/window.json",
                "verdict": verdict,
                "goodput": goodput,
            }
        )
        if verdict == "pass":
            outcome.update(status="measured", median_goodput=goodput)
        else:
            outcome["status"] = verdict
        return verdict == "pass"
    except (KeyboardInterrupt, BenchmarkInterrupted, *RUN_FAILURES) as error:
        outcome["failure"] = {"type": type(error).__name__, "stage": scenario}
        raise
    finally:
        write_json(directory / RESULT_DOCUMENT, outcome)


def retain_recorded_failure(record, document):
    """Keep the first recorded cause when a child operation failed."""
    if "failure" not in record and document.is_file():
        failure = read_json(document).get("failure")
        if failure:
            record["failure"] = failure


def measure_launch(
    adapter,
    workspace,
    profile,
    inputs,
    prepared_build,
    launch_number,
    order,
    *,
    ssh_config=None,
    generator_host=None,
    evidence_markers=(),
):
    """Measure every workload on one process and checksum the retained evidence."""
    evidence = workspace / "evidence"
    evidence.mkdir(parents=True)
    profiles = inputs.record["profiles"]
    seeds = inputs.record["seeds"]
    phases = {"workloads": {}}
    launch = {
        "launch": launch_number,
        "order": list(order),
        "order_seed": inputs.record["order_seed"],
        "phases": phases,
    }
    exit_code = 1
    stage = "session"
    try:
        if generator_host is None:
            generator_host = allocated_inventories(
                profiles, lambda cpus: host_inventory(workspace, cpus, role="generator")
            )
        write_json(evidence / "generator-host.json", generator_host)
        workloads = []
        for scenario in order:
            directory = evidence / "workloads" / scenario
            directory.mkdir(parents=True)
            inputs.export_generator_evidence(scenario, directory)
            workload = workload_profile(adapter, scenario, profiles[scenario], seeds[scenario])
            write_json(directory / "profile.json", workload)
            write_json(
                directory / "generator-host.json", workload_inventory(generator_host, scenario)
            )
            write_json(
                directory / RESULT_DOCUMENT,
                {
                    "status": "not_run",
                    "warmups": [],
                    "windows": [],
                    "median_goodput": None,
                    "failure": None,
                },
            )
            workloads.append((scenario, directory, workload))
        with phase(phases, "session"):
            session = RemoteTargetSession(
                adapter,
                workspace,
                profile,
                load_cpus=profiles[order[0]]["load_cpus"],
                ssh_config=ssh_config,
            )
            with session.running_cycle(order, seeds, prepared_build, launch_number) as endpoint:
                ok = True
                for scenario, directory, workload in workloads:
                    stage = scenario
                    with phase(phases["workloads"], scenario):
                        try:
                            passed = measure_workload(
                                session, endpoint, inputs, directory, workload
                            )
                        except RUN_FAILURES:
                            stage = "session"
                            session.ready()
                            stage = scenario
                            passed = False
                        if not passed:
                            retain_recorded_failure(launch, directory / RESULT_DOCUMENT)
                        ok = ok and passed
                    stage = "session"
            exit_code = int(not ok)
    except (KeyboardInterrupt, BenchmarkInterrupted) as error:
        exit_code, _ = interruption_outcome(error)
        launch["failure"] = {"type": type(error).__name__, "stage": stage}
    except RUN_FAILURES as error:
        launch["failure"] = {"type": type(error).__name__, "stage": stage}
    finally:
        with process_transition(CHILD_SIGNALS):
            launch["exit_code"] = exit_code
            write_json(evidence / "launch.json", launch)
            redact_connection_diagnostics(evidence, evidence_markers)
            bundle(workspace, evidence, compresslevel=1)
    return exit_code
