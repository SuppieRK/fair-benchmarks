"""Exercise the production message generators against a local receiver on an Actions runner."""

import os
import shutil
import subprocess
import sys
from contextlib import contextmanager, nullcontext, suppress
from itertools import count
from pathlib import Path
from select import select
from socket import create_connection
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import Thread
from time import monotonic

from harness.automation import action_jacoco, reports_coverage
from harness.continuous_demand import workload_settings
from harness.cycle_inputs import driver_for
from harness.host_inventory import resource_limits, select_guest_cpus
from harness.measure import build_gatling
from harness.message_templates import TEMPLATE_COUNT
from harness.peak_messages import sender_telemetry, signing_key
from harness.publication import read_resource_journal
from harness.receipt_replay import matches_message_receipts, message_report
from harness.runtime import Adapter, read_json
from harness.target_session import LocalTargetSession
from harness.window_cpu import traffic_cpu_share


@contextmanager
def stall_first_handshake(target_port):
    connections = count()

    class Relay(BaseRequestHandler):
        def handle(self):
            if next(connections) == 0:
                # Leave the observer's first upgrade unanswered until its deadline.
                self.request.settimeout(8)
                with suppress(ConnectionError, TimeoutError):
                    while self.request.recv(4096):
                        pass
                return
            with create_connection(("127.0.0.1", target_port), timeout=5) as target:
                target.settimeout(None)
                peers = {target: self.request, self.request: target}
                with suppress(ConnectionError):
                    while True:
                        for source in select(peers, [], [])[0]:
                            payload = source.recv(65536)
                            if not payload:
                                return
                            peers[source].sendall(payload)

    with ThreadingTCPServer(("127.0.0.1", 0), Relay) as server:
        server.daemon_threads = True
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            yield server.server_address[1]
        finally:
            server.shutdown()
            worker.join()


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
        sender = sender_telemetry(
            (path / "sender.tsv").read_bytes(), window, concurrency=arm["concurrency"]
        )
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
    if (
        scenario == "websocket"
        and "Retrying WebSocket observer after handshake timeout"
        not in (path / "generator.log").read_text()
    ):
        raise ValueError("The stalled observer handshake did not exercise the retry")
    arm = read_json(path / "window.json")
    if arm["traffic_warmup"]["responses"] == 0:
        raise ValueError(f"{scenario}: no real traffic completed during warm-up")
    replay = message_report(
        path, path.name, profile, arm, require_webhook_headers=True, strict=True
    )
    if not matches_message_receipts(replay, arm):
        raise ValueError(f"{scenario}/{path.name}: native message replay failed")
    activity = arm["client_load"]
    complete = activity["active"] == activity["configured"]
    if scenario == "webhook":
        cutoff = arm["window"]["cutoff_ns"]
        lanes = (path / "measurement/lanes.tsv").read_text().splitlines()
        complete &= all(int(row.split("\t")[2]) >= cutoff for row in lanes)
        idle = activity["max_idle_share"]
    else:
        lanes = (path / "sender-loop.tsv").read_text().splitlines()
        complete &= all(row.split("\t")[1] == "cutoff" for row in lanes)
        idle = activity["mean_idle_share"]
    within_limit = (
        idle <= profile["max_client_idle_percent"] / 100
        and activity["max_idle_gap_ns"] <= profile["max_client_idle_gap_ns"]
    )
    if not complete or activity["qualified"] != within_limit:
        raise ValueError(f"{scenario}/{path.name}: inconsistent sender qualification {activity}")
    print(f"{scenario}/{path.name} client load: {activity}", flush=True)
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
    profile = workload_settings(select_guest_cpus(2))[scenario]
    profile.update(scenario=scenario, seed=seed, concurrency=concurrency)
    capacity = resource_limits(profile["load_cpus"])["cpu_capacity"]
    if capacity is None or capacity <= 0:
        raise ValueError("Generator CPU quota unavailable")
    directory = root / f"{scenario}-{concurrency}"
    directory.mkdir()
    with session.target.running(startup_seed=seed):
        driver = driver_for(scenario, profile, seed, tools, root, staged=False)
        base_port = session.target.port
        endpoint_port = (
            stall_first_handshake(base_port) if scenario == "websocket" else nullcontext(base_port)
        )
        with endpoint_port as port:
            exercise_window(
                driver,
                session,
                profile,
                f"http://127.0.0.1:{port}",
                directory / "measurement-1",
                10,
                capacity,
            )


def gatling_coverage(root, command):
    runner = Path(os.environ["RUNNER_TEMP"])
    tools = runner / "coverage-tools"
    action_jacoco(tools)
    execution = root / "gatling.exec"
    java, *arguments = command
    agent = f"-javaagent:{tools / 'jacocoagent.jar'}=destfile={execution},includes=bench.runner.*"
    report = runner / "coverage-reports/harness/gatling/jacoco.xml"
    report.parent.mkdir(parents=True)
    return (java, agent, *arguments), [
        java,
        "-jar",
        tools / "jacococli.jar",
        "report",
        execution,
        "--classfiles",
        root / "build/gatling/classes",
        "--xml",
        report,
    ]


def main():
    root = Path(sys.argv[1]).resolve()
    root.mkdir(parents=True)
    evidence = root / "evidence"
    evidence.mkdir()
    gatling = build_gatling(os.environ, root, evidence)
    coverage = reports_coverage()
    if coverage:
        gatling, report = gatling_coverage(root, gatling)
    tools = {"gatling": gatling}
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
    check_workload(root, session, "websocket", tools, seed, concurrency=64)
    if coverage:
        subprocess.run(report, check=True)


if __name__ == "__main__":
    main()
