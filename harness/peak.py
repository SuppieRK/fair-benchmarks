"""Warm up the target and measure verified throughput under one closed-loop profile."""

import hashlib
import os
import subprocess
from dataclasses import dataclass
from math import ceil, gcd, isfinite
from pathlib import Path
from statistics import median
from time import monotonic_ns, time_ns

from harness.corpus import EVENTS, event_payload, fixed_seed, plan
from harness.events import wire
from harness.measure import (
    LOAD,
    ZRK_LOG,
    ZRK_REPORT,
    ZRK_VERSION,
    build_gatling,
    bundle,
    checked_count,
    gatling_command,
    generator_java,
)
from harness.peak_http import HttpFixtures
from harness.peak_messages import prepare_messages, room_report, webhook_report
from harness.runtime import ROOT, logged_run, read_json, write_json
from harness.target_session import LocalTargetSession, check_cpu_cores

RUN_FAILURES = (AssertionError, OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def integer_list(text):
    numbers = tuple(map(int, text.split(",")))
    if not numbers or min(numbers) < 0 or len(set(numbers)) != len(numbers):
        raise ValueError(f"Expected distinct nonnegative integers: {text}")
    return numbers


def add_arguments(command):
    command.add_argument("--scenario", choices=tuple(LOAD), required=True)
    command.add_argument(
        "--concurrency", type=int, required=True, help="Connections or outstanding publishes"
    )
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--target-cpus", type=integer_list)
    target.add_argument(
        "--target-profile", type=Path, help="External target machine and traffic endpoint"
    )
    command.add_argument("--load-cpus", type=integer_list, required=True)
    command.add_argument("--seconds", type=int, default=4)
    command.add_argument("--warmup-seconds", type=int)
    command.add_argument("--repeat", type=int, default=1)
    command.add_argument(
        "--fixture-rate", type=int, help="Capacity to prepare unique input fixtures for, per second"
    )


def validate_profile(config):
    if config.concurrency < 1 or config.repeat < 1:
        raise ValueError("Use positive concurrency and repetition counts")
    if config.seconds < 2:
        raise ValueError("Use a measurement window of at least two seconds")
    if config.warmup_seconds is not None and config.warmup_seconds < 1:
        raise ValueError("Use a positive warm-up duration")
    if config.fixture_rate is not None and config.fixture_rate < 1:
        raise ValueError("Use a positive --fixture-rate")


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


def timestamp():
    return {"monotonic_ns": monotonic_ns(), "utc_ns": time_ns()}


def run_generator(session, command, log, timeout, cpus):
    session.ready()
    before = session.sample()
    generator_start = child_cpu_seconds()
    with log.open("wb") as file:
        started = timestamp()
        finished = None
        try:
            result = subprocess.run(command, stdout=file, stderr=subprocess.STDOUT, timeout=timeout)
            finished = timestamp()
            generator_cpu = child_cpu_seconds() - generator_start
            after = session.sample()
        finally:
            write_json(
                log.parent / "generator-invocation.json",
                {"start": started, "end": finished or timestamp()},
            )
    elapsed = (finished["monotonic_ns"] - started["monotonic_ns"]) / 1e9
    return {
        "exit_code": result.returncode,
        "generator_busy": generator_cpu / (elapsed * len(cpus)),
        "generator_wall_seconds": elapsed,
        "target_before": before,
        "target_after": after,
    }


def finish_window(summary, path):
    before, after = summary["target_before"], summary["target_after"]
    seconds = summary["measured_seconds"]
    target_elapsed = (after["monotonic_ns"] - before["monotonic_ns"]) / 1e9
    if target_elapsed <= 0:
        raise ValueError("The target resource samples are out of order")
    target_busy = None
    if after["cpu_capacity"] is not None:
        target_busy = (after["cpu_seconds"] - before["cpu_seconds"]) / (
            target_elapsed * after["cpu_capacity"]
        )
    summary["target_busy"] = target_busy
    summary["target_sample_seconds"] = target_elapsed
    summary["goodput"] = summary.get("verified_deliveries_per_second", summary["correct"] / seconds)
    summary["verdict"] = classify_capacity(summary)
    write_json(path / "window.json", summary)
    target_usage = f"{target_busy:.0%}" if target_busy is not None else "unavailable"
    print(
        f"{path.name}: concurrency {summary['concurrency']}, {summary['goodput']:,.2f}/s verified, "
        f"p95 {summary['p95_ms']} ms, target {target_usage}, "
        f"generator {summary['generator_busy']:.0%}, {summary['verdict']}",
        flush=True,
    )
    return summary


def window_seed(seed, path):
    return hashlib.sha256(f"{seed}:{path.name}".encode()).hexdigest()[:32]


def fixture_rate(config):
    return config.fixture_rate or {
        "upload": 5500,
        "webhook": 36000,
        "websocket": 40000,
        "json": 22000,
    }.get(config.scenario, 1)


class MessageWindows:
    def __init__(self, config, workspace):
        check_cpu_cores(config.load_cpus)
        self.config = config
        self.threads = None
        self.connections = 5 if config.scenario == "websocket" else None
        self.seed = fixed_seed(
            config.scenario, os.environ.get(f"BENCH_{config.scenario.upper()}_SEED")
        )
        affinity = ("taskset", "-c", ",".join(map(str, config.load_cpus)))
        evidence = workspace / "evidence"
        if config.scenario == "webhook":
            self.version = "Gatling 3.16.1"
            self.prefix = (*affinity, *build_gatling(os.environ, workspace, evidence))
        else:
            java, found = generator_java(os.environ)
            self.version = "JDK WebSocket client"
            (evidence / "websocket-java-version.txt").write_text(found)
            classes = workspace / "websocket-classes"
            logged_run(
                [
                    java.with_name("javac"),
                    "-d",
                    classes,
                    ROOT / "harness/gatling/src/main/java/bench/runner/RoomPeak.java",
                ],
                evidence / "websocket-build.log",
            )
            self.prefix = (*affinity, java, "-cp", classes, "bench.runner.RoomPeak")

    def prepare(self, endpoint, path, seconds):
        config = self.config
        path.mkdir()
        seed = window_seed(self.seed, path)
        group_size = 8 if config.scenario == "websocket" else 5
        input_rate = ceil(fixture_rate(config) / group_size) * group_size
        prepare_messages(
            config.scenario, path, seed, run_seed=self.seed, rate=input_rate, seconds=seconds
        )
        if config.scenario == "webhook":
            command = gatling_command(
                self.prefix,
                config.scenario,
                endpoint,
                path,
                input_rate,
                seconds=seconds,
                concurrency=config.concurrency,
            )
        else:
            command = [
                *self.prefix,
                path,
                endpoint.replace("http://", "ws://", 1) + "/ws",
                str(input_rate),
                str(seconds),
                str(config.concurrency),
            ]
        write_json(path / "input.json", {"command": list(map(str, command)), "seed": seed})
        return command

    def run(self, session, command, path, seconds):
        config = self.config
        log = path / "generator.log"
        observed = run_generator(session, command, log, seconds + 35, config.load_cpus)
        webhook_evidence = (
            config.scenario == "webhook"
            and (path / "measurement/received.tsv").is_file()
            and any((path / "gatling").glob("*/simulation.log"))
        )
        if observed["exit_code"] and not webhook_evidence:
            name = "Gatling" if config.scenario == "webhook" else "WebSocket client"
            raise RuntimeError(f"{name} exited {observed['exit_code']}. See {log}")
        if config.scenario == "webhook" and not webhook_evidence:
            raise RuntimeError(
                f"Gatling did not write its simulation log and response evidence. See {log}"
            )
        report = (
            webhook_report(path, seconds, closed=True)
            if config.scenario == "webhook"
            else room_report(path, seconds, closed=True)
        )
        summary = {
            "concurrency": config.concurrency,
            **observed,
            **report,
        }
        return finish_window(summary, path)


class ZrkWindows:
    def __init__(self, config, workspace):
        check_cpu_cores(config.load_cpus)
        self.config = config
        self.connections = config.concurrency
        self.threads = (
            gcd(self.connections, len(config.load_cpus))
            if config.scenario == "health"
            else self.connections
        )
        self.seed = fixed_seed(
            config.scenario, os.environ.get(f"BENCH_{config.scenario.upper()}_SEED")
        )
        executable = os.environ.get("PILOT_ZRK", "zrk")
        self.version = subprocess.check_output([executable, "--version"], text=True).strip()
        if not self.version.split() or self.version.split()[-1] != ZRK_VERSION:
            raise ValueError(f"Expected zrk {ZRK_VERSION}, found {self.version}")
        self.prefix = ("taskset", "-c", ",".join(map(str, config.load_cpus)), executable)
        self.fixtures = (
            HttpFixtures(config.scenario, workspace, self.seed)
            if config.scenario in {"upload", "download", "catalog"}
            else None
        )

    def prepare(self, endpoint, path, seconds):
        config = self.config
        path.mkdir()
        seed = window_seed(self.seed, path)
        threads = self.threads
        fixture_count = fixture_rate(config) * seconds
        args = ()
        if config.scenario == "json":
            corpus = path / "corpus"
            sharded_events(corpus, seed, ceil(fixture_count * 1.15 / threads) + 32, threads)
            args = (corpus, "sharded")
        elif self.fixtures:
            args = self.fixtures.arguments(path, seed, fixture_count, threads)
        url = f"{endpoint}/{LOAD[config.scenario][0]}"
        command = [
            *self.prefix,
            "--plain",
            f"-t{threads}",
            f"-c{self.connections}",
            "--closed",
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
        return command

    def run(self, session, command, path, seconds):
        config = self.config
        threads = self.threads
        observed = run_generator(session, command, path / ZRK_LOG, seconds + 20, config.load_cpus)
        if observed["exit_code"]:
            raise RuntimeError(
                f"zrk failed with exit {observed['exit_code']}. See {path / ZRK_LOG}"
            )
        report = read_json(path / ZRK_REPORT)
        if not isinstance(report, dict):
            raise ValueError(f"Expected a zrk report object in {path / ZRK_REPORT}")
        completions, duration, errors = (
            report.get(key) for key in ("requests", "duration_s", "errors")
        )
        if (
            type(completions) is not int
            or completions < 0
            or type(duration) not in (int, float)
            or not isfinite(duration)
            or duration <= 0
            or not isinstance(errors, dict)
        ):
            raise ValueError(
                f"Invalid request count, duration, or error totals in {path / ZRK_REPORT}"
            )
        correct, wrong = checked_count(path / ZRK_LOG, "BENCH_VERIFY")
        details = {}
        if self.fixtures and not wrong:
            try:
                details = self.fixtures.verify(path, session, correct, path / ZRK_LOG, threads)
            except (AssertionError, ValueError) as error:
                wrong = 1
                details = {"verification_error": str(error)}
        if self.fixtures:
            self.fixtures.release_inputs(path)
        summary = {
            "concurrency": self.connections,
            "workers": threads,
            "reported_completions": completions,
            "correct": correct,
            "wrong": wrong,
            "errors": errors,
            "p95_ms": p95_ms(path / "latency.hgrm"),
            "measured_seconds": duration,
            "verification_thread_share": report.get("workload", {}).get("thread_share", 0),
            **observed,
            **details,
        }
        return finish_window(summary, path)


def classify_capacity(window):
    if window["wrong"] or window["correct"] != window["reported_completions"]:
        return "verification_failed"
    if (
        window.get("corpus_exhausted")
        or max(window["generator_busy"], window.get("verification_thread_share", 0)) >= 0.9
    ):
        return "generator_limited"
    if window.get("exit_code"):
        return "execution_failed"
    if window.get("target_overload") or any(window.get("errors", {}).values()):
        return "failed"
    if window.get("incomplete_workload_mix"):
        return "incomplete_workload_mix"
    if window["correct"] == 0:
        return "no_completions"
    return "pass"


def failure_details(error):
    return {"type": type(error).__name__, "message": str(error)}


@dataclass(frozen=True)
class PreparedWindow:
    path: Path
    seconds: int
    command: list


def prepare_window(driver, endpoint, path, seconds):
    started = timestamp()
    try:
        return PreparedWindow(path, seconds, driver.prepare(endpoint, path, seconds))
    finally:
        path.mkdir(exist_ok=True)
        write_json(path / "preparation.json", {"start": started, "end": timestamp()})


def record_window(driver, session, window):
    path = window.path
    started = timestamp()
    try:
        return driver.run(session, window.command, path, window.seconds)
    except RUN_FAILURES as error:
        path.mkdir(exist_ok=True)
        failed = {"verdict": "execution_failed", "goodput": None, "failure": failure_details(error)}
        write_json(path / "window.json", failed)
        return failed
    finally:
        write_json(path / "phase.json", {"start": started, "end": timestamp()})


def record_download_cache(session, path):
    started = timestamp()
    details = {}
    try:
        details = session.warm_download_cache()
    except RUN_FAILURES as error:
        details = {"failure": failure_details(error)}
        raise
    finally:
        write_json(path / "download-cache.json", {**details, "start": started, "end": timestamp()})


def measure_peak(adapter, config, workspace, *, session_factory=LocalTargetSession):
    """Run a warmed, fixed profile through the target session and record every window."""
    validate_profile(config)
    evidence = workspace / "evidence"
    windows = evidence / "windows"
    windows.mkdir(parents=True)
    generator = MessageWindows if config.scenario in {"webhook", "websocket"} else ZrkWindows
    warmup_seconds = config.warmup_seconds or (12 if config.scenario == "json" else 3)
    profile = {
        "scenario": config.scenario,
        "adapter": f"{adapter.language}/{adapter.name}",
        "mode": "closed-loop",
        "concurrency": config.concurrency,
        "fixture_rate": fixture_rate(config),
        "seconds": config.seconds,
        "repetitions": config.repeat,
        "target_cpus": config.target_cpus,
        "load_cpus": config.load_cpus,
        "warmup_seconds": warmup_seconds,
        "rank_eligible": False,
    }
    profile_path = evidence / "profile.json"
    write_json(profile_path, profile)
    measurements, warmups = [], []
    failure = None
    try:
        driver = generator(config, workspace)
        profile.update(
            generator=driver.version,
            seed=driver.seed,
            connections=driver.connections,
            workers=driver.threads,
        )
        write_json(profile_path, profile)
        if getattr(config, "target_profile", None) is None:
            session = session_factory(
                adapter, workspace, config.target_cpus, load_cpus=config.load_cpus
            )
        else:
            from harness.remote_target import RemoteTargetSession

            session = RemoteTargetSession(
                adapter, workspace, config.target_profile, load_cpus=config.load_cpus
            )
        with session.running(config.scenario, seed=driver.seed) as endpoint:
            for attempt in range(1, config.repeat + 1):
                path = windows / f"measurement-{attempt}"
                warmup_path = windows / f"warmup-{attempt}"
                measurement = prepare_window(driver, endpoint, path, config.seconds)
                prepared_warmup = prepare_window(driver, endpoint, warmup_path, warmup_seconds)
                if config.scenario == "download":
                    record_download_cache(session, warmup_path)
                warmup = record_window(driver, session, prepared_warmup)
                warmups.append(
                    {
                        "evidence": f"windows/{warmup_path.name}/window.json",
                        "verdict": warmup["verdict"],
                    }
                )
                if warmup["verdict"] != "pass":
                    break
                window = record_window(driver, session, measurement)
                measurements.append(
                    {
                        "evidence": f"windows/{path.name}/window.json",
                        "verdict": window["verdict"],
                        "goodput": window["goodput"],
                    }
                )
                if window["verdict"] == "execution_failed":
                    break
    except RUN_FAILURES as error:
        failure = failure_details(error)

    verdicts = {window["verdict"] for window in measurements}
    valid = [window["goodput"] for window in measurements if window["verdict"] == "pass"]
    if failure is not None or "execution_failed" in verdicts:
        status = "execution_failed"
    elif any(warmup["verdict"] != "pass" for warmup in warmups):
        status = "warmup_failed"
    elif "verification_failed" in verdicts:
        status = "verification_failed"
    else:
        status = "measured" if valid else "inconclusive"
    outcome = {
        "status": status,
        "warmups": warmups,
        "windows": measurements,
        "median_goodput": median(valid) if valid else None,
        "failure": failure,
    }
    write_json(evidence / "result.json", outcome)
    archive = bundle(workspace, evidence, compresslevel=1)
    print(f"{outcome}. Evidence {archive}", flush=True)
    return 0 if status == "measured" else 1
