"""Measure one fresh external process across the seven staged workloads."""

from harness.client_load import IdleLimits
from harness.cycle_inputs import cycle_fixture_rate, window_plan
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
    classify_capacity,
    interruption_outcome,
    record_download_cache,
    record_window,
    run_status,
    window_failure,
)
from harness.process_control import CHILD_SIGNALS, process_transition
from harness.remote_target import RemoteTargetSession
from harness.resource_timeline import phase
from harness.runtime import read_json, write_json

RESULT_DOCUMENT = "result.json"


def cycle_window_verdict(window):
    """Preserve hard failures even when CPU saturation was the first legacy verdict."""
    observed = window["verdict"]
    if window.get("corpus_exhausted"):
        window.setdefault("diagnostic_flags", []).append("fixture_exhausted")
    if observed not in {"generator_limited", "target_cpu_steal"}:
        return observed
    flags = window.setdefault("diagnostic_flags", [])
    flags.append(observed)
    if window.get("corpus_exhausted"):
        return window_failure(window) or "fixture_exhausted"
    remaining = classify_capacity(
        {
            **window,
            "generator_limit_reasons": [
                reason
                for reason in window.get("generator_limit_reasons", ())
                if reason not in {"process_cpu_at_or_near_capacity", "lua_worker_saturation"}
            ],
            "generator_busy": 0,
            "measurement_cpu_share_upper_bound": 0,
            "verification_thread_share": 0,
        }
    )
    if remaining == "target_cpu_steal":
        if remaining not in flags:
            flags.append(remaining)
        return "pass"
    return remaining


def workload_profile(adapter, scenario, load, seed, specs):
    return {
        "schema": 1,
        "scenario": scenario,
        "adapter": f"{adapter.language}/{adapter.name}",
        "target_mode": "external",
        "target_cpus": None,
        "load_cpus": load["load_cpus"],
        "concurrency": load["concurrency"],
        **vars(IdleLimits.from_profile(load)),
        "fixture_rate": cycle_fixture_rate(scenario, load),
        **({"fixture_recipe": load["fixture_recipe"]} if "fixture_recipe" in load else {}),
        "seconds": specs[1][1],
        "warmup_seconds": specs[0][1],
        "repetitions": 1,
        "mode": "closed-loop",
        "rank_eligible": False,
        "traffic_protocol": workload_protocol(scenario),
        "seed": seed,
    }


def measure_cycle_window(session, driver, prepared, directory, profile, spec):
    scenario = profile["scenario"]
    name, _, doubled = spec
    if not doubled and name == "warmup-1":
        profile.update(
            generator=driver.version,
            workers=driver.threads,
            connections=driver.connections,
        )
        write_json(directory / "profile.json", profile)
    if scenario == "upload":
        write_json(prepared.path / "upload-reset.json", session.reset_uploads())
    if scenario == "download":
        record_download_cache(session, prepared.path)
    window = record_window(driver, session, prepared)
    window["verdict"] = cycle_window_verdict(window)
    if window.get("failure"):
        window["failure"] = {"type": window["failure"]["type"], "stage": name}
    write_json(prepared.path / "window.json", window)
    return window


def measure_workload(session, endpoint, inputs, directory, profile, specs):
    scenario = profile["scenario"]
    outcome = read_json(directory / RESULT_DOCUMENT)
    warmups, measurements = outcome["warmups"], outcome["windows"]
    probes = []
    verdicts = {}
    outcome["status"] = "execution_failed"
    windows = directory / "windows"
    windows.mkdir(exist_ok=True)
    try:
        for spec in specs:
            name = spec[0]
            driver, prepared = inputs.prepare(endpoint, windows, scenario, spec)
            try:
                window = measure_cycle_window(session, driver, prepared, directory, profile, spec)
                verdict = window["verdict"]
                if window.get("failure") and not outcome.get("failure"):
                    outcome["failure"] = {"type": window["failure"]["type"], "stage": scenario}
                verdicts[name] = verdict
                sample = {"evidence": f"windows/{name}/window.json", "verdict": verdict}
                if name == "warmup-1":
                    warmups.append(sample)
                elif name == "measurement-1":
                    measurements.append({**sample, "goodput": window.get("goodput")})
                    if verdict == "pass":
                        outcome["median_goodput"] = window["goodput"]
                elif name == "probe-1":
                    probes.append({**sample, "warmup_verdict": verdicts["warmup-probe-1"]})
            finally:
                inputs.release(scenario, prepared)
        valid = [sample["goodput"] for sample in measurements if sample["verdict"] == "pass"]
        if probes:
            outcome["concurrency_probes"] = probes
        status = run_status(measurements, warmups, probes, valid, None, None)
        if any(probe["warmup_verdict"] != "pass" for probe in probes):
            status = "concurrency_probe_failed"
        outcome["status"] = status
        return status == "measured"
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
):
    """Run every arm on one process and checksum the launch evidence on exit."""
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
        for position, scenario in enumerate(order):
            directory = evidence / "workloads" / scenario
            directory.mkdir(parents=True)
            inputs.export_generator_evidence(scenario, directory)
            specs = window_plan(profiles[scenario], launch_number, position)
            workload = workload_profile(
                adapter, scenario, profiles[scenario], seeds[scenario], specs
            )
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
            workloads.append((scenario, directory, workload, specs))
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
                passes = [("workloads", slice(0, 2))]
                if workloads[0][3][2:]:
                    phases["probes"] = {}
                    passes.append(("probes", slice(2, 4)))
                for group, arms in passes:
                    for scenario, directory, workload, specs in workloads:
                        stage = scenario
                        with phase(phases[group], scenario):
                            passed = measure_workload(
                                session, endpoint, inputs, directory, workload, specs[arms]
                            )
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
            bundle(workspace, evidence, compresslevel=1)
    return exit_code
