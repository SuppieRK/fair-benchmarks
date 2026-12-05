"""Find a confirmed load boundary while preserving each attempted window."""

import hashlib
import os
import subprocess
from math import ceil, isfinite
from statistics import median
from time import monotonic

from harness.corpus import EVENTS, event_payload, fixed_seed, plan
from harness.events import wire
from harness.measure import LOAD, ZRK_LOG, ZRK_REPORT, bundle, checked_count
from harness.runtime import ROOT, read_json, write_json
from harness.target_session import LocalTargetSession, check_cpu_cores

COMPLETION_FLOOR = 0.999
REPETITIONS = 3


def integer_list(text):
    numbers = tuple(map(int, text.split(",")))
    if not numbers or min(numbers) < 0 or len(set(numbers)) != len(numbers):
        raise ValueError(f"Expected distinct nonnegative integers: {text}")
    return numbers


def add_arguments(command):
    command.add_argument("--scenario", choices=("health", "json"), required=True)
    command.add_argument("--rates", type=integer_list, required=True)
    command.add_argument("--target-cpus", type=integer_list, required=True)
    command.add_argument("--load-cpus", type=integer_list, required=True)
    command.add_argument("--connections", type=int)
    command.add_argument("--seconds", type=int, default=4)
    command.add_argument("--p95-ms", type=float, default=10)


def validate_profile(config):
    if min(config.rates) == 0 or tuple(sorted(config.rates)) != config.rates:
        raise ValueError("Set --rates to a strictly increasing list of positive offered rates")
    if config.seconds < 2 or config.p95_ms <= 0 or not isfinite(config.p95_ms):
        raise ValueError("Use a window of at least two seconds and a positive latency limit")
    threads = len(config.load_cpus)
    connections = config.connections if config.connections is not None else threads
    if connections < 1:
        raise ValueError("Use at least one connection")
    if config.scenario == "health" and connections % threads:
        raise ValueError("Distribute health connections evenly across generator workers")
    return connections


def sharded_events(directory, seed, rows_per_worker, workers):
    directory.mkdir()
    seen = set()
    for worker in range(1, workers + 1):
        with (directory / f"{worker}.tsv").open("wb") as file:
            for block in range(ceil(rows_per_worker / 256)):
                for retry in range(10):
                    stream = hashlib.sha256(
                        f"{seed}:{worker}:{block}:{retry}".encode()
                    ).hexdigest()[:32]
                    rows = [event_payload(row) for row in plan(stream, 256, 256, 32, EVENTS, 2)][
                        :256
                    ]
                    keys = {receipt["idSum"] for _, receipt in rows}
                    if len(keys) == len(rows) and seen.isdisjoint(keys):
                        break
                else:
                    raise ValueError("Could not generate distinct JSON receipt IDs")
                seen.update(keys)
                for body, receipt in rows:
                    file.write(body + b"\t" + wire(receipt) + b"\n")


def p95_ms(histogram):
    for line in histogram.read_text().splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[1] == "0.950000":
            return float(fields[0])
    return None


def child_cpu_seconds():
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_stime + usage.ru_utime


class ZrkWindows:
    def __init__(self, config, connections):
        check_cpu_cores(config.load_cpus)
        self.config = config
        self.connections = connections
        self.threads = connections if config.scenario == "json" else len(config.load_cpus)
        self.seed = fixed_seed(
            config.scenario, os.environ.get(f"BENCH_{config.scenario.upper()}_SEED")
        )
        executable = os.environ.get("PILOT_ZRK", "zrk")
        self.version = subprocess.check_output([executable, "--version"], text=True).strip()
        if self.version.split()[-1] != "3.0.5":
            raise ValueError(f"Expected zrk 3.0.5, found {self.version}")
        self.prefix = ("taskset", "-c", ",".join(map(str, config.load_cpus)), executable)

    def run(self, session, endpoint, path, rate, seconds):
        config = self.config
        path.mkdir()
        seed = hashlib.sha256(f"{self.seed}:{path.name}".encode()).hexdigest()[:32]
        args = ()
        if config.scenario == "json":
            corpus = path / "corpus"
            sharded_events(
                corpus, seed, ceil(rate * seconds * 1.15 / self.threads) + 32, self.threads
            )
            args = (corpus, "sharded")
        url = f"{endpoint}/{LOAD[config.scenario][0]}"
        command = [
            *self.prefix,
            "--plain",
            f"-t{self.threads}",
            f"-c{self.connections}",
            f"-R{rate}",
            f"-d{seconds}s",
            "--timeout",
            "1s",
            "-H",
            "Accept-Encoding: identity",
            "--script",
            ROOT / "harness/workloads" / f"{config.scenario}.lua",
            "--format",
            "json",
            "-o",
            path / ZRK_REPORT,
            "--hdr",
            path / "latency.hgrm",
            "--timeseries",
            path / "load.ndjson",
            url,
            *args,
        ]
        write_json(path / "input.json", {"command": list(map(str, command)), "seed": seed})
        session.ready()
        before = session.sample()
        generator_start = child_cpu_seconds()
        started = monotonic()
        with (path / ZRK_LOG).open("wb") as log:
            result = subprocess.run(
                command, stdout=log, stderr=subprocess.STDOUT, timeout=seconds + 20
            )
        elapsed = monotonic() - started
        generator_cpu = child_cpu_seconds() - generator_start
        after = session.sample()
        if result.returncode:
            raise RuntimeError(f"zrk failed with exit {result.returncode}. See {path / ZRK_LOG}")
        report = read_json(path / ZRK_REPORT)
        correct, wrong = checked_count(path / ZRK_LOG, "BENCH_VERIFY")
        summary = {
            "offered_rate": rate,
            "planned": rate * seconds,
            "reported_completions": report["requests"],
            "correct": correct,
            "wrong": wrong,
            "errors": report["errors"],
            "p95_ms": p95_ms(path / "latency.hgrm"),
            "goodput": correct / report["duration_s"],
            # The target is idle while zrk loads its scripts and corpus.
            "target_busy": (after["cpu_seconds"] - before["cpu_seconds"])
            / (report["duration_s"] * len(after["cpus"])),
            "generator_busy": generator_cpu / (elapsed * len(config.load_cpus)),
            "generator_wall_seconds": elapsed,
            "measured_seconds": report["duration_s"],
            "verification_thread_share": report.get("workload", {}).get("thread_share", 0),
            "target_before": before,
            "target_after": after,
        }
        summary["verdict"] = classify(summary, config.p95_ms)
        write_json(path / "window.json", summary)
        print(
            f"{path.name}: {rate:,}/s offered, {correct:,}/{rate * seconds:,} correct, "
            f"p95 {summary['p95_ms']} ms, target {summary['target_busy']:.0%}, "
            f"generator {summary['generator_busy']:.0%}, {summary['verdict']}",
            flush=True,
        )
        return summary


def classify(window, latency_limit):
    if window["wrong"] or window["correct"] != window["reported_completions"]:
        return "verification_failed"
    if max(window["generator_busy"], window["verification_thread_share"]) >= 0.9:
        return "generator_limited"
    if (
        window["p95_ms"] is not None
        and window["p95_ms"] <= latency_limit
        and window["correct"] >= ceil(window["planned"] * COMPLETION_FLOOR)
    ):
        return "pass"
    return "target_limit" if window["target_busy"] >= 0.85 else "unattributed_miss"


def search(rates, measure):
    highest, failure = None, None
    for rate in rates:
        windows = [measure(rate, attempt) for attempt in range(1, REPETITIONS + 1)]
        if any(window["verdict"] == "verification_failed" for window in windows):
            return {"status": "inconclusive", "highest_passing": highest, "inconclusive_rate": rate}
        passing = [window["goodput"] for window in windows if window["verdict"] == "pass"]
        if len(passing) >= 2:
            highest = {"offered_rate": rate, "goodput": median(passing)}
        elif sum(window["verdict"] == "target_limit" for window in windows) >= 2:
            failure = rate
            break
        else:
            return {"status": "inconclusive", "highest_passing": highest, "inconclusive_rate": rate}
    status = "confirmed" if highest and failure else ("tested_ceiling" if highest else "below_grid")
    return {"status": status, "highest_passing": highest, "next_failing_rate": failure}


def measure_peak(adapter, config, workspace, *, session_factory=LocalTargetSession):
    """Use a session that yields an endpoint and supplies readiness and resource samples."""
    connections = validate_profile(config)
    driver = ZrkWindows(config, connections)
    evidence = workspace / "evidence"
    windows = evidence / "windows"
    windows.mkdir(parents=True)
    session = session_factory(adapter, workspace, config.target_cpus, load_cpus=config.load_cpus)
    warmup_seconds = 12 if config.scenario == "json" else 3
    warmup_rate = max(1, config.rates[0] // 2)
    if config.scenario == "json":
        warmup_rate = min(3000, warmup_rate)
    write_json(
        evidence / "profile.json",
        {
            "scenario": config.scenario,
            "adapter": f"{adapter.language}/{adapter.name}",
            "zrk": driver.version,
            "seed": driver.seed,
            "rates": config.rates,
            "seconds": config.seconds,
            "completion_floor": COMPLETION_FLOOR,
            "p95_ms": config.p95_ms,
            "repetitions": REPETITIONS,
            "target_cpus": config.target_cpus,
            "load_cpus": config.load_cpus,
            "connections": connections,
            "workers": driver.threads,
            "warmup_seconds": warmup_seconds,
            "warmup_rate": warmup_rate,
            "rank_eligible": False,
        },
    )
    with session.running(config.scenario) as endpoint:
        warmup = driver.run(session, endpoint, windows / "warmup", warmup_rate, warmup_seconds)
        if warmup["verdict"] == "verification_failed":
            raise ValueError(f"Warm-up response verification failed. See {windows / 'warmup'}")
        outcome = search(
            config.rates,
            lambda rate, attempt: driver.run(
                session,
                endpoint,
                windows / f"{rate}-{attempt}",
                rate,
                config.seconds,
            ),
        )
        write_json(evidence / "boundary.json", outcome)
    archive = bundle(workspace, evidence, compresslevel=1)
    print(f"{outcome}. Evidence {archive}", flush=True)
    return 0 if outcome["status"] == "confirmed" else 1
