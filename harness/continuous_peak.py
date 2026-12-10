"""Summarize verified throughput under continuous demand."""

import os
import shutil
from argparse import Namespace
from hashlib import sha256
from statistics import median

from harness.continuous_demand import continuous_workloads, reserve_socket_capacity
from harness.corpus import fixed_seed
from harness.host_inventory import host_inventory
from harness.measure import bundle
from harness.peak import (
    RUN_FAILURES,
    MessageWindows,
    ZrkWindows,
    failure_details,
    prepare_window,
    timestamp,
    workload_window,
    workload_windows,
)
from harness.reference_path import sample_reference
from harness.runtime import read_json, write_json
from harness.verify import SCENARIOS
from harness.window_quality import (
    NETWORK_GATES,
    TRANSFER_SECONDS,
    bandwidth_verdict,
    rtt_verdict,
)

INFRASTRUCTURE_LIMITS = frozenset(
    {
        "fixture_exhausted",
        "generator_limited",
        "network_limited",
        "network_evidence_missing",
        "rtt_limited",
        "rtt_evidence_missing",
        "target_capacity_unconfirmed",
        "insufficient_client_load",
        "target_cpu_steal",
        "target_cpu_steal_inconclusive",
        "target_steal_unavailable",
    }
)

DEFAULT_SEED = "48b90cc90c4d42158a265b72aa2f85c8"


def assess_path(window, scenario, references):
    verdict = bandwidth_verdict(window, scenario, references, NETWORK_GATES[8])
    if verdict not in (None, "pass"):
        window.setdefault("limits", []).append(verdict)
    verdict = rtt_verdict(window, scenario, references, window, methodology_version=8)
    if verdict != "pass":
        window.setdefault("limits", []).append(verdict)


def summarize(windows, *, repetitions):
    """Keep the entire set of repeated measurements in the reported result."""
    verdicts = {window["verdict"] for window in windows} - {"pass"}
    failures = verdicts - INFRASTRUCTURE_LIMITS
    limits = verdicts | {limit for window in windows for limit in window.get("limits", ())}
    limits.update(limit for window in windows for limit in window.get("diagnostic_flags", ()))
    complete = (
        len(windows) == repetitions
        and not failures
        and all(
            type(window.get("goodput_count")) is int
            and window["goodput_count"] > 0
            and window.get("measured_seconds", 0) > 0
            for window in windows
        )
    )
    rates = (
        [window["goodput_count"] / window["measured_seconds"] for window in windows]
        if complete
        else []
    )
    status = "incomplete"
    if complete:
        status = "infrastructure_limited" if limits else "measured"
    return {
        "status": status,
        "median_goodput": median(rates) if rates else None,
        "goodput_range": [min(rates), max(rates)] if rates else None,
        "limits": sorted(limits),
    }


def workload_totals(windows):
    return [
        {
            key: window[key]
            for key in (
                "issued",
                "goodput_count",
                "goodput_unit",
                "goodput",
                "correct_completion_share",
                "p95_ms",
                "verdict",
                "target_pressure",
            )
            if key in window
        }
        for window in windows
    ]


def reference(target):
    try:
        with target.connection("reference") as endpoint:
            return sample_reference(endpoint, transfer_seconds=TRANSFER_SECONDS)
    except RUN_FAILURES as error:
        return {"failure": failure_details(error)}


def workload(session, driver, scenario, root, seconds, warmup_seconds):
    warmup, measurement = workload_windows(warmup_seconds, seconds)
    with session.running(scenario, seed=driver.seed) as endpoint:
        measured = prepare_window(driver, endpoint, root / measurement[0], measurement[1])
        prepared = prepare_window(driver, endpoint, root / warmup[0], warmup[1])
        warmed = workload_window(session, driver, prepared, scenario)
        if warmed["verdict"] != "pass":
            return {"verdict": warmed["verdict"], "failure": warmed.get("failure")}
        window = workload_window(session, driver, measured, scenario)
        if window.get("window"):
            try:
                pressure = session.pressure(
                    window, read_json(measured.path / "generator-invocation.json")
                )
            except RUN_FAILURES as error:
                pressure = None
                window["target_pressure_failure"] = failure_details(error)
            window["target_pressure"] = pressure
            if not pressure or pressure["observed"] is not True:
                window.setdefault("limits", []).append("target_capacity_unconfirmed")
            write_json(measured.path / "window.json", window)
        return window


def measure_scenario(config, root, session, scenario, settings, gatling):
    seed = sha256(f"{fixed_seed('comparison', config.seed)}/{scenario}".encode()).hexdigest()[:32]
    profile = Namespace(
        scenario=scenario,
        **{
            **settings,
            "seconds": config.seconds,
            "warmup_seconds": config.warmup_seconds,
            "later_warmup_seconds": config.warmup_seconds,
            "launches": config.repeat,
        },
    )
    write_json(root / "profile.json", {**vars(profile), "seed": seed})
    windows = []
    for number in range(1, config.repeat + 1):
        run = root / str(number)
        evidence = run / "evidence"
        evidence.mkdir(parents=True)
        try:
            driver = (
                MessageWindows(profile, run, seed=seed, gatling=gatling)
                if scenario in ("webhook", "websocket")
                else ZrkWindows(profile, run, seed=seed)
            )
            window = workload(
                session, driver, scenario, evidence, profile.seconds, config.warmup_seconds
            )
        except RUN_FAILURES as error:
            window = {"verdict": "execution_failed", "failure": failure_details(error)}
        windows.append(window)
        write_json(root / "windows.json", windows)
        bundle(run, evidence, compresslevel=1)
        shutil.rmtree(evidence)
        if window["verdict"] not in INFRASTRUCTURE_LIMITS | {"pass"}:
            break
    return windows


def run_suite(config, workspace, session, *, gatling):
    """Run each requested workload at one continuous load across fresh launches."""
    starts = timestamp()
    workspace.mkdir(parents=True)
    cpus = sorted(os.sched_getaffinity(0))
    write_json(workspace / "generator-host.json", host_inventory(workspace, cpus, role="generator"))
    scenarios = SCENARIOS if config.scenario == "all" else (config.scenario,)
    references = {"before": reference(session)}
    write_json(workspace / "reference.json", references)
    receipt = {"server": f"{config.language}/{config.adapter}", "start": starts}
    try:
        capacity = reserve_socket_capacity()
        settings = continuous_workloads(references["before"], cpus, capacity)
    except (OSError, ValueError) as error:
        write_json(
            workspace / "summary.json",
            {**receipt, "end": timestamp(), "failure": failure_details(error)},
        )
        print(str(error), flush=True)
        return 1
    results = {}
    for scenario in scenarios:
        root = workspace / scenario
        root.mkdir()
        results[scenario] = measure_scenario(
            config, root, session, scenario, settings[scenario], gatling
        )
    references["after"] = reference(session)
    write_json(workspace / "reference.json", references)
    output = {}
    for scenario, windows in results.items():
        for window in windows:
            if window["verdict"] == "pass" or window["verdict"] in INFRASTRUCTURE_LIMITS:
                assess_path(window, scenario, references)
        output[scenario] = summarize(windows, repetitions=config.repeat)
        output[scenario]["observations"] = workload_totals(windows)
        write_json(workspace / scenario / "windows.json", windows)
        result = output[scenario]
        print(
            f"{scenario}: {result['median_goodput']} verified per second ({result['status']})",
            flush=True,
        )
    write_json(
        workspace / "summary.json",
        {
            **receipt,
            "traffic_path": "Docker loopback with separate CPU allocations",
            "socket_capacity": capacity,
            "end": timestamp(),
            "workloads": output,
        },
    )
    return int(any(result["status"] != "measured" for result in output.values()))
