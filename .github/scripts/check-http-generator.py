"""Measure the production JSON and upload clients against the frozen loopback receiver."""

import argparse
import os
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from harness.host_inventory import select_guest_cpus
from harness.http_templates import TEMPLATES, staged_http_bytes
from harness.peak import ZrkWindows, prepare_window
from harness.runtime import CONTROL_ADAPTER, Adapter, write_json
from harness.target_session import LocalTargetSession


def fixture_storage(path):
    files = [f.stat() for f in path.rglob("*") if f.is_file()]
    return {
        "files": len(files),
        "bytes": sum(f.st_size for f in files),
        "allocated_bytes": sum(f.st_blocks * 512 for f in files),
    }


def check_warmed_health(binary, workspace, cpus, endpoint, session):
    workspace.mkdir()
    connections = 1024
    config = Namespace(scenario="health", concurrency=connections, load_cpus=cpus)
    driver = ZrkWindows(config, workspace, executable=binary, seed="c7" * 16)
    prepared = prepare_window(driver, endpoint, workspace / "measurement-1", 5)
    report = driver.run(session, prepared.command, prepared.path, prepared.seconds)
    if (
        report["connection_warmup"]["connections"] != connections
        or report["client_load"]["active"] != connections
        or any(report["errors"].values())
        or report["wrong"]
    ):
        raise ValueError(f"Warmed health fleet did not reconcile: {report['errors']}")
    return {
        "concurrency": connections,
        "connection_warmup": report["connection_warmup"],
        "verified_per_second": report["goodput"],
    }


def exercise(binary, workspace, scenario, cpus, endpoint, session):
    workspace.mkdir()
    config = Namespace(scenario=scenario, concurrency=16, load_cpus=cpus)
    driver = ZrkWindows(config, workspace, executable=binary, seed="c7" * 16)
    evidence = []
    # Keep the seed, connections and phase name fixed to check template reuse
    # and disk use across two independent windows.
    for index, seconds in enumerate((2, 10)):
        phase = workspace / str(index)
        phase.mkdir()
        started = monotonic()
        prepared = prepare_window(driver, endpoint, phase / "measurement-1", seconds)
        preparation_seconds = monotonic() - started
        storage = fixture_storage(workspace / f"{scenario}-input")
        if storage["allocated_bytes"] > staged_http_bytes(scenario):
            raise ValueError(f"{scenario} exceeded the reserved disk budget")
        report = driver.run(session, prepared.command, prepared.path, seconds)
        if (
            not report["correct"]
            or report["wrong"]
            or report["correct"] != report["reported_completions"]
            or report["issued"] != report["correct"] + report["late_correct"]
            or any(report["errors"].values())
            or report["corpus_exhausted"]
            or not report["window_complete"]
            or report["client_load"]["active"] != driver.connections
            or report["client_load"]["qualified"]
            != (
                report["client_load"]["max_idle_share"] <= 0.2
                and report["client_load"]["max_idle_gap_ns"] <= 250_000_000
            )
        ):
            raise ValueError(f"{scenario} loopback receipts or admissions did not reconcile")
        evidence.append(
            {
                "seconds": seconds,
                "connections": driver.connections,
                "client_load": report["client_load"],
                "issued": report["issued"],
                "busiest_connection_requests": max(report["issued_by_connection"]),
                "verified_per_second": report["goodput"],
                "generator_cpu_share": report["measurement_cpu_share_upper_bound"],
                "generator_cpu_headroom": 1 - report["measurement_cpu_share_upper_bound"],
                "lua_worker_share": report["verification_thread_share"],
                "generator_peak_rss_kib": report["generator_peak_rss_kib"],
                "generator_limit_reasons": report["generator_limit_reasons"],
                "fixture_storage": storage,
                "preparation_seconds": preparation_seconds,
            }
        )
    if evidence[0]["issued"] >= evidence[1]["issued"] or any(
        arm["fixture_storage"] != evidence[0]["fixture_storage"] for arm in evidence[1:]
    ):
        raise ValueError(f"{scenario} needs matching fixture storage with increased admissions")
    if max(arm["busiest_connection_requests"] for arm in evidence) <= TEMPLATES:
        raise ValueError(f"{scenario} smoke did not verify a second use of the template pool")
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zrk", type=Path)
    args = parser.parse_args()
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    cpus = select_guest_cpus(2)
    try:
        receiver = select_guest_cpus(3)[2:]
    except ValueError:
        receiver = cpus[:1]
    result = {
        "scope": "loopback generator smoke",
        "generator_cpus": cpus,
        "receiver_cpus": receiver,
        "receiver": f"python/{CONTROL_ADAPTER}",
    }
    with TemporaryDirectory(dir=runner_temp) as temp:
        workspace = Path(temp)
        session = LocalTargetSession(
            Adapter("python", CONTROL_ADAPTER), workspace, receiver, load_cpus=()
        )
        with session.target.running(startup_seed="c7" * 16):
            endpoint = f"http://127.0.0.1:{session.target.port}"
            result["health"] = check_warmed_health(
                args.zrk, workspace / "health", cpus, endpoint, session
            )
            for scenario in ("json", "upload"):
                result[scenario] = exercise(
                    args.zrk, workspace / scenario, scenario, cpus, endpoint, session
                )
                write_json(runner_temp / "http-generator.json", result)


if __name__ == "__main__":
    main()
