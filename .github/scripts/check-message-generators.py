"""Exercise the production message generators against a local receiver on an Actions runner."""

import os
import shutil
import sys
from pathlib import Path
from time import monotonic

from harness.benchmark_actions import cycle_profile
from harness.cycle_inputs import driver_for
from harness.host_inventory import resource_limits
from harness.measure import build_gatling
from harness.message_templates import TEMPLATE_COUNT
from harness.peak_messages import signing_key
from harness.publication import read_resource_journal, sender_telemetry
from harness.receipt_replay import matches_message_receipts, message_report
from harness.runtime import Adapter, read_json
from harness.target_session import LocalTargetSession
from harness.window_cpu import traffic_cpu_share


def scratch_bytes(root):
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def metrics_row(scenario, path, arm, capacity, staged, preparation):
    window = arm["window"]
    with (path / "generator-resources.ndjson").open("rb") as file:
        journal = read_resource_journal(file)
    cpu = traffic_cpu_share(journal, (window["start_ns"], window["cutoff_ns"]), capacity)
    if cpu is None:
        raise ValueError(f"{scenario}: native generator CPU evidence missing")
    sender_share = "—"
    if scenario == "websocket":
        sender = sender_telemetry((path / "sender.tsv").read_bytes(), window)
        if sender is None:
            raise ValueError("Native WebSocket sender CPU evidence missing")
        sender_share = f"{sender['one_core_share_upper']:.1%}"
    return (
        f"{scenario} | {arm['concurrency']} | {arm['goodput']:.1f} | {capacity:g} | {cpu:.1%} | "
        f"{sender_share} | {arm['client_load']['max_idle_share']:.1%} | {arm['client_load']['qualified']} | {arm['generator_peak_rss_kib']} | {staged} | {scratch_bytes(path)} | {preparation:.3f}"
    )


def exercise_window(driver, session, profile, endpoint, path, seconds, capacity):
    scenario = profile["scenario"]
    started = monotonic()
    command = driver.prepare(endpoint, path, seconds)
    preparation = monotonic() - started
    staged = scratch_bytes(path)
    driver.run(session, command, path, seconds)
    arm = read_json(path / "window.json")
    replay = message_report(
        path, path.name, profile, arm, require_webhook_headers=True, strict=True
    )
    if not matches_message_receipts(replay, arm):
        raise ValueError(f"{scenario}/{path.name}: native message replay failed")
    activity = arm["client_load"]
    if scenario == "webhook":
        complete = activity["active"] == activity["configured"]
        cutoff = arm["window"]["cutoff_ns"]
        lanes = (path / "measurement/lanes.tsv").read_text().splitlines()
        complete &= all(int(row.split("\t")[2]) >= cutoff for row in lanes)
    else:
        complete = bool(arm["issued"]) and activity["exit_reason"] == "cutoff"
    within_limit = (
        activity["max_idle_share"] <= profile["max_client_idle_percent"] / 100
        and activity["max_idle_gap_ns"] <= profile["max_client_idle_gap_ns"]
    )
    if not complete or activity["qualified"] != within_limit:
        raise ValueError(f"{scenario}/{path.name}: inconsistent sender qualification {activity}")
    print(f"{scenario}/{path.name} client load: {activity}", flush=True)
    if path.name.startswith("warmup"):
        shutil.rmtree(path)
        return
    directory = path / "measurement" if scenario == "webhook" else path
    with (directory / "admitted.tsv").open() as file:
        if not any(int(line.split("\t", 1)[0][-12:], 16) >= TEMPLATE_COUNT for line in file):
            raise ValueError(f"{scenario}/{path.name}: template wrap missing")
    row = metrics_row(scenario, path, arm, capacity, staged, preparation)
    print(row, flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as out:
            out.write(row + "\n")
    shutil.rmtree(path)


def check_workload(root, session, scenario, tools, seed, concurrency=16):
    profile = cycle_profile(scenario, {"concurrency": concurrency, "load_cores": 2})
    profile.update(scenario=scenario, seed=seed)
    capacity = resource_limits(profile["load_cpus"])["cpu_capacity"]
    if capacity is None or capacity <= 0:
        raise ValueError("Generator CPU quota unavailable")
    directory = root / f"{scenario}-{concurrency}"
    directory.mkdir()
    with session.target.running(startup_seed=seed):
        endpoint = f"http://127.0.0.1:{session.target.port}"
        for doubled in (False, True):
            driver = driver_for(scenario, profile, seed, tools, root, staged=False, doubled=doubled)
            windows = (
                (("warmup-probe-1", 5), ("probe-1", 10))
                if doubled
                else (("warmup-1", 5), ("measurement-1", 10))
            )
            for name, seconds in windows:
                exercise_window(
                    driver, session, profile, endpoint, directory / name, seconds, capacity
                )


def main():
    root = Path(sys.argv[1]).resolve()
    root.mkdir(parents=True)
    evidence = root / "evidence"
    evidence.mkdir()
    tools = {"gatling": build_gatling(os.environ, root, evidence)}
    session = LocalTargetSession(Adapter("python", "aiohttp"), root, (), load_cpus=())
    seed = "a431fd18dc254332823dc04f597ebef2"
    (session.target.fixtures / "signing-key").write_bytes(signing_key(seed))
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as out:
            out.write(
                "Generator smoke test with a loopback aiohttp receiver. CPU is the upper bound during traffic.\n\n"
            )
            out.write(
                "Workload | Concurrency | Goodput/s | Allocated CPUs | Generator CPU | Sender CPU (one core) | Worst idle | Load qualified | Peak RSS KiB | Staged bytes | Evidence and staged bytes | Preparation seconds\n"
            )
            out.write("---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:\n")
    check_workload(root, session, "webhook", tools, seed)
    for depth in (1, 16):
        check_workload(root, session, "websocket", tools, seed, depth)


if __name__ == "__main__":
    main()
