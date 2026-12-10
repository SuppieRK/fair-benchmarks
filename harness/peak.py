"""Warm up the target and measure verified throughput under one closed-loop profile."""

import hashlib
import os
import shutil
import signal
import subprocess
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from statistics import median
from threading import current_thread, main_thread
from time import monotonic
from urllib.parse import urlsplit

from harness import http_templates
from harness.client_load import IdleLimits, continuous_idle_limits
from harness.corpus import CORPUS_FILE, fixed_seed
from harness.host_inventory import (
    check_cpu_cores,
    host_inventory,
    resource_limits,
    workload_protocol,
)
from harness.http_window import (
    CONNECTION_SETUP_BUDGET,
    CONNECTION_SPREAD_SECONDS,
    FILE_BOUNDS,
    connection_warmup,
    file_admissions,
    read_connection_warmup,
    reconcile_http_window,
)
from harness.measure import (
    ZRK_LOG,
    ZRK_REPORT,
    build_gatling,
    bundle,
    webhook_command,
    websocket_endpoint,
)
from harness.message_templates import RECIPE as MESSAGE_RECIPE
from harness.message_templates import WEBSOCKET_RECIPE, prepare_templates, publisher_depths
from harness.peak_http import HttpFixtures, offered_json, verify_request_bytes
from harness.peak_messages import room_report, sender_telemetry, signing_key, webhook_report
from harness.process_control import CHILD_SIGNALS, ObservedChild, process_transition
from harness.resource_timeline import ResourceTimeline, clock_anchor
from harness.runtime import ROOT, read_json, write_hash_manifest, write_json
from harness.target_contract import TargetSession
from harness.target_session import LocalTargetSession
from harness.verify import SCENARIOS
from harness.window_quality import (
    GENERATOR_SHARE_LIMIT,
    SATURATION_REASONS,
    steal_shares,
    steal_verdict,
)
from harness.zrk_build import checked_zrk

HTTP_ORIGIN = "${BENCHMARK_HTTP_ORIGIN}"
RUN_FAILURES = (AssertionError, OSError, RuntimeError, ValueError, subprocess.SubprocessError)
HTTP_ROUTES = {
    "health": "health",
    "json": "events",
    "upload": "uploads",
    "download": "files",
    "catalog": "catalog",
}


def integer_list(text):
    numbers = tuple(map(int, text.split(",")))
    if not numbers or min(numbers) < 0 or len(set(numbers)) != len(numbers):
        raise ValueError(f"Expected distinct nonnegative integers: {text}")
    return numbers


def add_arguments(command):
    command.add_argument("--scenario", choices=SCENARIOS, required=True)
    command.add_argument(
        "--concurrency", type=int, required=True, help="Connections or outstanding publishes"
    )
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--target-cpus", type=integer_list)
    target.add_argument(
        "--target-profile", type=Path, help="External target machine and traffic endpoint"
    )
    command.add_argument(
        "--target-bundles", type=Path, help="Run-bundle directory for --target-profile"
    )
    command.add_argument("--load-cpus", type=integer_list, required=True)
    command.add_argument("--seconds", type=int, default=4)
    command.add_argument("--warmup-seconds", type=int)
    command.add_argument("--repeat", type=int, default=1)


def validate_profile(config):
    if config.concurrency < 1 or config.repeat < 1:
        raise ValueError("Use positive concurrency and repetition counts")
    if config.seconds < 2:
        raise ValueError("Use a measurement window of at least two seconds")
    if config.warmup_seconds is not None and config.warmup_seconds < 1:
        raise ValueError("Use a positive warm-up duration")


def launch_generator(command, log, timeout, timeline, phase):
    with log.open("wb") as file:
        process = None
        try:
            with process_transition(CHILD_SIGNALS):
                child = subprocess.Popen(
                    command, stdout=file, stderr=subprocess.STDOUT, start_new_session=True
                )
                process = ObservedChild(child, lambda usage: timeline.mark("exit", details=usage))
                timeline.mark(phase, pid=process.pid, sample=False)
                identity = {"pid": process.pid, "start_time_ticks": timeline.start_time_ticks}
            timeline.capture_boundary()
            process.wait(timeout)
            return {**process.exit_usage, "process": identity}
        finally:
            if process is not None and process.returncode is None:
                with process_transition(CHILD_SIGNALS):
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def timestamp():
    return clock_anchor()


def target_clock_bounds(start, end, snapshot):
    bounds = {
        "controller_before": start,
        "controller_after": end,
        "target_monotonic_ns": snapshot["monotonic_ns"]
        if "monotonic_after_ns" in snapshot
        else None,
        "target_monotonic_after_ns": snapshot.get("monotonic_after_ns"),
        "target_utc_ns": snapshot.get("utc_ns"),
    }
    if "monotonic_after_ns" in snapshot:
        bounds["target_minus_controller_monotonic_bounds_ns"] = (
            snapshot["monotonic_after_ns"] - end["monotonic_ns"],
            snapshot["monotonic_ns"] - start["monotonic_ns"],
        )
    remote_utc = snapshot.get("utc_ns")
    if remote_utc is not None and "monotonic_after_ns" in snapshot:
        uncertainty = sum(
            anchor["monotonic_after_ns"] - anchor["monotonic_ns"]
            for anchor in (start, end, snapshot)
        )
        bounds["target_minus_controller_utc_bounds_ns"] = (
            remote_utc - end["utc_ns"] - uncertainty,
            remote_utc - start["utc_ns"] + uncertainty,
        )
        bounds["clock_alignment_assumption"] = (
            "Clock rates and wall offsets were stable during this control exchange"
        )
    return bounds


def run_generator(session: TargetSession, command, log, timeout, cpus):
    session.ready()
    phase = "warmup" if log.parent.name.startswith("warmup") else "measurement"
    target_clock = {}

    def sample_target(boundary):
        start = timestamp()
        try:
            snapshot = session.sample(f"{phase}-{boundary}")
        except (*RUN_FAILURES, KeyboardInterrupt, BenchmarkInterrupted) as error:
            target_clock[boundary] = {
                "controller_before": start,
                "controller_after": timestamp(),
                "unavailable": failure_details(error),
            }
            raise
        end = timestamp()
        target_clock[boundary] = target_clock_bounds(start, end, snapshot)
        return snapshot

    started = timestamp()
    finished = None
    start_sampled = False
    result = {}
    timeline = ResourceTimeline(
        log.parent / "generator-resources.ndjson", interval=0.25, allocated_cpus=cpus
    )
    try:
        before = sample_target("start")
        start_sampled = True
        with timeline.recording():
            started = timestamp()
            result = launch_generator(command, log, timeout, timeline, phase)
            finished = result["observed_exit"]
        after = sample_target("end")
    except (KeyboardInterrupt, BenchmarkInterrupted, *RUN_FAILURES):
        if start_sampled and "end" not in target_clock:
            with suppress(*RUN_FAILURES, KeyboardInterrupt, BenchmarkInterrupted):
                sample_target("end")
        raise
    finally:
        if finished is None and timeline.workload_exit:
            finished = timeline.workload_exit["observed_exit"]
        with process_transition(CHILD_SIGNALS):
            write_json(
                log.parent / "generator-invocation.json",
                {
                    "start": started,
                    "end": finished or timestamp(),
                    "target_roundtrips": target_clock,
                    "process": result.get("process"),
                },
            )
    elapsed = (finished["monotonic_ns"] - started["monotonic_ns"]) / 1e9
    return {
        "exit_code": result["exit_code"],
        "generator_cpu_seconds": result["cpu_seconds"],
        "generator_peak_rss_kib": result["peak_rss_kib"],
        "generator_resource_scope": result["scope"],
        "generator_busy": result["cpu_seconds"] / (elapsed * len(cpus)),
        "generator_wall_seconds": elapsed,
        "target_before": before,
        "target_after": after,
    }


def record_native_phase_markers(path, window):
    invocation_path = path / "generator-invocation.json"
    keys = ("start_ns", "cutoff_ns", "drain_end_ns")
    if (
        not isinstance(window, dict)
        or any(type(window.get(key)) is not int for key in keys)
        or not invocation_path.is_file()
    ):
        return
    invocation = read_json(invocation_path)
    boundaries_within_invocation = (
        invocation["start"]["monotonic_ns"]
        <= window["start_ns"]
        <= window["cutoff_ns"]
        <= window["drain_end_ns"]
        <= invocation["end"]["monotonic_ns"]
    )
    write_json(
        path / "native-phases.json",
        {
            "source": "load generator window",
            "boundaries_within_controller_invocation": boundaries_within_invocation,
            "workload_start_ns": window["start_ns"],
            "drain_start_ns": window["cutoff_ns"],
            "drain_end_ns": window["drain_end_ns"],
            "clock_basis": "Expected Linux CLOCK_MONOTONIC for the pinned tools, subject to host qualification",
            "alignment": "Controller to target clock bounds are in generator-invocation.json",
        },
    )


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
    shares = steal_shares(before, after)
    summary["target_steal_share"] = max(shares.values()) if shares else None
    summary["target_busy"] = target_busy
    summary["target_sample_seconds"] = target_elapsed
    goodput_count = summary.setdefault("goodput_count", summary["correct"])
    summary["goodput"] = goodput_count / seconds
    summary["verdict"] = classify_capacity(summary)
    summary["diagnostic_flags"] = capacity_diagnostics(summary)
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


def workload_windows(warmup_seconds, measured_seconds, *, repetition=1):
    return (
        (f"warmup-{repetition}", warmup_seconds),
        (f"measurement-{repetition}", measured_seconds),
    )


def record_window_input(path, command, seed, endpoint):
    replay = []
    websocket = websocket_endpoint(endpoint)
    for argument in map(str, command):
        argument = argument.replace(endpoint, HTTP_ORIGIN)
        replay.append(argument.replace(websocket, "${BENCHMARK_WS_ORIGIN}"))
    write_json(path / "input.json", {"command": replay, "seed": seed})


class MessageWindows:
    def __init__(self, config, workspace, *, seed=None, gatling=None):
        check_cpu_cores(config.load_cpus)
        self.config = config
        self.threads = None
        self.connections = (
            1 + 4 * len(publisher_depths(config.concurrency))
            if config.scenario == "websocket"
            else None
        )
        self.seed = fixed_seed(
            config.scenario, seed or os.environ.get(f"BENCH_{config.scenario.upper()}_SEED")
        )
        affinity = ("taskset", "-c", ",".join(map(str, config.load_cpus)))
        evidence = workspace / "evidence"
        self.version = "Gatling 3.16.1" if config.scenario == "webhook" else "JDK WebSocket client"
        self.prefix = (*affinity, *(gatling or build_gatling(os.environ, workspace, evidence)))

    def prepare(self, endpoint, path, seconds):
        config = self.config
        path.mkdir()
        seed = window_seed(self.seed, path)
        recipe = WEBSOCKET_RECIPE if config.scenario == "websocket" else MESSAGE_RECIPE
        prepare_templates(
            config.scenario, path, seed, signing_key(self.seed), config.concurrency, recipe
        )
        if config.scenario == "webhook":
            command = webhook_command(
                self.prefix,
                endpoint,
                path,
                seconds=seconds,
                concurrency=config.concurrency,
                connection_spread=CONNECTION_SPREAD_SECONDS,
            )
        else:
            command = [
                *self.prefix,
                "bench.runner.RoomPeak",
                path,
                websocket_endpoint(endpoint) + "/ws",
                str(seconds),
                str(config.concurrency),
                str(CONNECTION_SPREAD_SECONDS),
            ]
        record_window_input(path, command, seed, endpoint)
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
            webhook_report(
                path,
                seconds,
                require_headers=True,
                verify_signatures=True,
                idle_limits=continuous_idle_limits(config.scenario, vars(config)),
            )
            if config.scenario == "webhook"
            else room_report(
                path,
                seconds,
                concurrency=config.concurrency,
                idle_limits=continuous_idle_limits(config.scenario, vars(config)),
            )
        )
        record_native_phase_markers(path, report.get("window"))
        if report["peak_pending"] > config.concurrency:
            report["errors"]["concurrency_exceeded"] = report["peak_pending"] - config.concurrency
        websocket = config.scenario == "websocket"
        proof = path if websocket else path / "measurement"
        readiness = connection_warmup(
            read_connection_warmup((proof / "connection-warmup.tsv").read_bytes()),
            self.connections if websocket else config.concurrency,
            report["window"]["start_ns"],
            groups=len(publisher_depths(config.concurrency)) if websocket else None,
        )
        summary = {
            "concurrency": config.concurrency,
            "connection_warmup": readiness,
            **observed,
            **report,
        }
        if config.scenario == "websocket":
            sender = sender_telemetry(
                (path / "sender.tsv").read_bytes(), report["window"], concurrency=config.concurrency
            )
            if sender is None:
                raise ValueError("Missing WebSocket sender CPU evidence")
            summary["sender"] = sender
            summary["sender_cpu_share"] = sender["one_core_share_upper"]
        return finish_window(summary, path)


class ZrkWindows:
    def __init__(self, config, workspace, *, seed=None, staged=False, executable=None):
        self.staged = staged
        check_cpu_cores(config.load_cpus)
        self.config = config
        self.workspace = workspace
        self.connections = config.concurrency
        self.threads = min(self.connections, len(config.load_cpus), 64)
        self.cpu_limits = resource_limits(config.load_cpus)
        self.cpu_capacity = min(self.threads, self.cpu_limits["cpu_capacity"] or self.threads)
        self.seed = fixed_seed(
            config.scenario, seed or os.environ.get(f"BENCH_{config.scenario.upper()}_SEED")
        )
        executable, provenance = checked_zrk(executable or os.environ.get("PILOT_ZRK", "zrk"))
        self.version = provenance["zrk"]
        evidence = workspace / "evidence"
        evidence.mkdir(exist_ok=True)
        write_json(evidence / "generator-build.json", provenance)
        self.prefix = ("taskset", "-c", ",".join(map(str, config.load_cpus)), executable)
        self.fixtures = (
            HttpFixtures(config.scenario, workspace, self.seed, staged=staged)
            if config.scenario in {"upload", "download", "catalog"}
            else None
        )

    def prepare(self, endpoint, path, seconds):
        config = self.config
        path.mkdir()
        seed = window_seed(self.seed, path)
        threads = self.threads
        args = ()
        if config.scenario in {"json", "upload"}:
            if self.connections > http_templates.MAX_CONNECTIONS:
                raise ValueError("Too many connections for the seeded HTTP recipe")
            required = http_templates.staged_http_bytes(config.scenario)
            if shutil.disk_usage(self.workspace).free < required:
                raise ValueError(f"Insufficient runner disk space for {config.scenario} templates")
            write_json(
                path / "corpus-replay.json",
                {
                    "recipe": http_templates.RECIPE,
                    "seed": seed,
                    "templates": http_templates.TEMPLATES,
                },
            )
        if config.scenario == "json":
            corpus = self.workspace / "json-input" / path.name
            http_templates.json_templates(corpus, seed)
            write_hash_manifest(path / "corpus.sha256", corpus, corpus.iterdir())
            args = (corpus / CORPUS_FILE, http_templates.RECIPE, seed)
        elif self.fixtures:
            args = self.fixtures.arguments(path, seed)
        url = f"{endpoint}/{HTTP_ROUTES[config.scenario]}"
        command = [
            *self.prefix,
            "--plain",
            f"-t{threads}",
            f"-c{self.connections}",
            "--closed",
            "--closed-window",
            "--warm-connections",
            f"{CONNECTION_SPREAD_SECONDS}s",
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
            "closed-window-v2",
            ROOT / "harness/workloads/closed_window.lua",
            path,
            str(self.connections),
            str(threads),
            ",".join(map(str, FILE_BOUNDS)),
            *args,
        ]
        record_window_input(path, command, seed, endpoint)
        return command

    def run(self, session, command, path, seconds):
        config = self.config
        log = path / ZRK_LOG
        try:
            observed = run_generator(
                session, command, log, seconds + CONNECTION_SETUP_BUDGET + 20, config.load_cpus
            )
            report_path = path / ZRK_REPORT
            if observed["exit_code"] and not report_path.is_file():
                raise RuntimeError(f"zrk failed with exit {observed['exit_code']}. See {log}")
            report = read_json(report_path)
            if isinstance(report, dict):
                target = report.get("target")
                if isinstance(target, dict) and isinstance(target.get("url"), str):
                    route = urlsplit(target["url"])._replace(scheme="", netloc="").geturl()
                    target["url"] = HTTP_ORIGIN + route
                    write_json(report_path, report)
                record_native_phase_markers(path, report.get("closed_window"))

            def verify(receipts):
                return self.fixtures.verify(path, session, receipts, self.connections, self.threads)

            details = reconcile_http_window(
                path,
                report,
                seconds,
                config.scenario,
                self.connections,
                self.threads,
                verify if config.scenario in {"upload", "catalog"} else None,
                cpu_capacity=self.cpu_capacity,
                idle_limits=IdleLimits.from_profile(vars(config)),
            )
            transport = report["closed_window"]
            readiness = connection_warmup(
                transport.get("connection_warmup"), self.connections, transport["start_ns"]
            )
            if config.scenario in {"json", "upload"}:
                details["fixture_capacity"] = http_templates.capacity(
                    details["issued_by_connection"],
                    details["generator_capacity"]["exhausted_connections"],
                )
            self.record_offered_inputs(path, details)
            verify_request_bytes(
                config.scenario,
                details["issued_by_connection"],
                details["http_message_bytes"]["upload"],
                seed=window_seed(self.seed, path),
                queries=(self.fixtures.catalog_inputs(path) / "requests.txt")
                .read_text()
                .splitlines()
                if config.scenario == "catalog"
                else (),
            )
            summary = {
                "concurrency": self.connections,
                "workers": self.threads,
                "connection_warmup": readiness,
                "generator_invocation_busy": observed["generator_busy"],
                "generator_resource_limits": self.cpu_limits,
                **observed,
                **details,
            }
            limits = {
                "fixture_corpus_exhausted": summary["corpus_exhausted"],
                "connection_or_watchdog_unavailable": summary["generator_unavailable"],
                "cpu_limits_unavailable": self.cpu_limits["cpu_capacity"] is None,
                "response_capture_failure": bool(summary["errors"]["capture_errors"]),
                "process_cpu_at_or_near_capacity": (
                    summary["measurement_cpu_share_upper_bound"] >= GENERATOR_SHARE_LIMIT
                ),
                "lua_worker_saturation": summary["verification_thread_share"]
                >= GENERATOR_SHARE_LIMIT,
            }
            summary["generator_limit_reasons"] = [
                reason for reason, active in limits.items() if active
            ]
            return finish_window(summary, path)
        finally:
            if not self.staged and config.scenario == "json":
                shutil.rmtree(self.workspace / "json-input" / path.name, ignore_errors=True)
            if not self.staged and self.fixtures:
                self.fixtures.release_inputs(path)

    def record_offered_inputs(self, path, details):
        issued = details["issued_by_connection"]
        if self.config.scenario == "json":
            details["input"] = offered_json(
                self.workspace / "json-input" / path.name / CORPUS_FILE, issued
            )
            for group in details["groups"].values():
                group["verified_events"] = group["correct"] * details["input"]["events_per_batch"]
        elif self.fixtures:
            details["input"] = self.fixtures.offered(path, issued, self.threads)
            if self.config.scenario in {"upload", "download"}:
                details["file_admissions_by_size_band"] = file_admissions(
                    details, details["input"]["by_file_size_band"]
                )
            if self.config.scenario == "catalog":
                for phase, count in read_json(path / "catalog-records.json").items():
                    details["groups"][phase]["verified_records"] = count


def window_failure(window):
    if not window.get("window_complete", True):
        return "execution_failed"
    if window.get("wrong") or window.get("correct") != window.get("reported_completions"):
        return "verification_failed"
    if window.get("exit_code"):
        return "execution_failed"
    if window.get("target_overload") or any(window.get("errors", {}).values()):
        return "failed"
    if (window.get("client_load") or {}).get("qualified") is False:
        return "insufficient_client_load"
    return None


def classify_capacity(window):
    if failure := window_failure(window):
        return failure
    if window.get("corpus_exhausted"):
        return "fixture_exhausted"
    reasons = set(window.get("generator_limit_reasons") or ())
    if window.get("generator_unavailable") or reasons - SATURATION_REASONS:
        return "generator_limited"
    if window.get("incomplete_workload_mix"):
        return "incomplete_workload_mix"
    if window.get("goodput_count", window["correct"]) == 0:
        return "no_completions"
    return "pass"


def capacity_diagnostics(window):
    flags = []
    if window.get("corpus_exhausted"):
        flags.append("fixture_exhausted")
    if (
        window.get("generator_limit_reasons")
        or max(
            window.get("measurement_cpu_share_upper_bound", window["generator_busy"]),
            window.get("verification_thread_share", 0),
            window.get("sender_cpu_share", 0),
        )
        >= GENERATOR_SHARE_LIMIT
    ):
        flags.append("generator_limited")
    if (steal := steal_verdict(window.get("target_steal_share"))) != "pass":
        flags.append(steal)
    return flags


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


def workload_window(session, driver, prepared, scenario):
    if scenario == "upload":
        write_json(prepared.path / "upload-reset.json", session.reset_uploads())
    if scenario == "download":
        record_download_cache(session, prepared.path)
    return record_window(driver, session, prepared)


class BenchmarkInterrupted(Exception):
    def __init__(self, signum):
        self.signum = signum
        super().__init__(f"Benchmark interrupted by {signal.Signals(signum).name}")


@contextmanager
def benchmark_interrupts():
    """Let ordinary controller termination unwind the target and write its evidence."""
    if current_thread() is not main_thread():
        yield
        return

    def interrupt(signum, _frame):
        raise BenchmarkInterrupted(signum)

    signums = (signal.SIGTERM, signal.SIGHUP)
    previous = {signum: signal.signal(signum, interrupt) for signum in signums}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def interruption_outcome(error):
    return (
        128 + getattr(error, "signum", signal.SIGINT),
        {"type": type(error).__name__, "message": str(error) or "Benchmark interrupted"},
    )


def measure_peak(adapter, config, workspace, *, session_factory=LocalTargetSession):
    """Run the benchmark and retain run evidence through controller interruption."""
    try:
        return run_peak(adapter, config, workspace, session_factory)
    except (KeyboardInterrupt, BenchmarkInterrupted) as error:
        exit_code, failure = interruption_outcome(error)
        evidence = workspace / "evidence"
        checksum = workspace / "evidence.tar.gz.sha256"
        if evidence.is_dir() and not checksum.is_file():
            with process_transition((signal.SIGINT, signal.SIGTERM, signal.SIGHUP)):
                result_path = evidence / "result.json"
                outcome = {"warmups": [], "windows": [], "median_goodput": None}
                if result_path.exists():
                    outcome = read_json(result_path)
                outcome.update(status="interrupted", failure=failure)
                write_json(result_path, outcome)
                bundle(workspace, evidence, compresslevel=1)
        return exit_code


def record_pair(session, driver, measurement, warmup, scenario):
    warmed = workload_window(session, driver, warmup, scenario)
    if warmed["verdict"] != "pass":
        return warmed, None
    return warmed, workload_window(session, driver, measurement, scenario)


def prepare_pairs(config, driver, endpoint, windows, warmup_seconds):
    for attempt in range(1, config.repeat + 1):
        warmup, measurement = workload_windows(warmup_seconds, config.seconds, repetition=attempt)
        yield (
            prepare_window(driver, endpoint, windows / measurement[0], measurement[1]),
            prepare_window(driver, endpoint, windows / warmup[0], warmup[1]),
        )


def collect_windows(pairs, session, driver, scenario, workspace, measurements, warmups):
    for measurement, prepared_warmup in pairs:
        warmed, window = record_pair(session, driver, measurement, prepared_warmup, scenario)
        if window is None:
            release_prepared_inputs(workspace)
        warmups.append(
            {
                "evidence": f"windows/{prepared_warmup.path.name}/window.json",
                "verdict": warmed["verdict"],
            }
        )
        if window is None:
            break
        measurements.append(
            {
                "evidence": f"windows/{measurement.path.name}/window.json",
                "verdict": window["verdict"],
                "goodput": window["goodput"],
                "diagnostic_flags": window.get("diagnostic_flags", []),
            }
        )
        if window["verdict"] == "execution_failed":
            break


def run_windows(
    config,
    workspace,
    session,
    driver,
    warmup_seconds,
    measurements,
    warmups,
    *,
    target=None,
):
    def pairs(endpoint):
        return prepare_pairs(
            config, driver, endpoint, workspace / "evidence/windows", warmup_seconds
        )

    staged = None
    if target:
        started = monotonic()
        remaining = pairs(target.benchmark_endpoint)
        first = next(remaining)
        prep_seconds = monotonic() - started
        required = (
            config.repeat * (config.seconds + warmup_seconds) + (config.repeat - 1) * prep_seconds
        )
        staged = chain((first,), remaining)
    opening = monotonic()
    with session.running(config.scenario, seed=driver.seed) as endpoint:
        if target and required + (monotonic() - opening) + 120 >= target.lease_seconds:
            raise ValueError(
                "Measured setup and fixture preparation leave insufficient target lease"
            )
        prepared = staged if staged is not None else pairs(endpoint)
        collect_windows(
            prepared, session, driver, config.scenario, workspace, measurements, warmups
        )


def run_status(measurements, warmups, valid, failure, interruption_status):
    verdicts = {window["verdict"] for window in measurements}

    if interruption_status is not None:
        status = "interrupted"
    elif failure is not None or "execution_failed" in verdicts:
        status = "execution_failed"
    elif any(warmup["verdict"] != "pass" for warmup in warmups):
        status = "warmup_failed"
    elif "verification_failed" in verdicts:
        status = "verification_failed"
    elif valid and any(window.get("diagnostic_flags") for window in measurements):
        status = "infrastructure_limited"
    else:
        status = "measured" if valid else "inconclusive"
    return status


def release_prepared_inputs(workspace):
    for name in ("json-input", "upload-input"):
        scratch = workspace / name
        if scratch.exists():
            shutil.rmtree(scratch)


FIXTURE_RECIPES = {
    "json": http_templates.RECIPE,
    "upload": http_templates.RECIPE,
    "webhook": MESSAGE_RECIPE,
    "websocket": MESSAGE_RECIPE,
}
CONTINUOUS_FIXTURE_RECIPES = {**FIXTURE_RECIPES, "websocket": WEBSOCKET_RECIPE}


def run_peak(adapter, config, workspace, session_factory):
    """Run a warmed, fixed profile through the target session and record every window."""
    validate_profile(config)
    evidence = workspace / "evidence"
    windows = evidence / "windows"
    windows.mkdir(parents=True)
    generator = MessageWindows if config.scenario in {"webhook", "websocket"} else ZrkWindows
    warmup_seconds = config.warmup_seconds or (12 if config.scenario == "json" else 3)
    external = getattr(config, "target_profile", None) is not None
    profile = {
        "schema": 1,
        "scenario": config.scenario,
        "adapter": f"{adapter.language}/{adapter.name}",
        "mode": "closed-loop",
        "concurrency": config.concurrency,
        **vars(continuous_idle_limits(config.scenario, vars(config))),
        "seconds": config.seconds,
        "repetitions": config.repeat,
        "target_cpus": config.target_cpus,
        "load_cpus": config.load_cpus,
        "warmup_seconds": warmup_seconds,
        "rank_eligible": False,
        "target_mode": "external" if external else "local",
        "traffic_protocol": workload_protocol(config.scenario),
    }
    if not external:
        profile["traffic_path"] = "loopback"
    if config.scenario in CONTINUOUS_FIXTURE_RECIPES:
        profile["fixture_recipe"] = CONTINUOUS_FIXTURE_RECIPES[config.scenario]
    profile_path = evidence / "profile.json"
    write_json(profile_path, profile)
    measurements, warmups = [], []
    failure = None
    interruption_status = None
    try:
        if external:
            from harness.remote_target import TargetProfile

            target = TargetProfile.read(config.target_profile)
            write_json(
                evidence / "remote-target.json",
                {
                    "revision": target.revision,
                    "declared_machine": target.machine,
                    "traffic_protocol": workload_protocol(config.scenario),
                },
            )
        write_json(
            evidence / "generator-host.json",
            host_inventory(workspace, config.load_cpus, role="generator"),
        )
        driver = generator(config, workspace)
        profile.update(
            generator=driver.version,
            seed=driver.seed,
            connections=driver.connections,
            workers=driver.threads,
        )
        write_json(profile_path, profile)
        if not external:
            session = session_factory(
                adapter, workspace, config.target_cpus, load_cpus=config.load_cpus
            )
        else:
            from harness.remote_target import RemoteTargetSession

            session = RemoteTargetSession(
                adapter,
                workspace,
                config.target_profile,
                load_cpus=config.load_cpus,
                bundle_dir=config.target_bundles,
            )
        run_windows(
            config,
            workspace,
            session,
            driver,
            warmup_seconds,
            measurements,
            warmups,
            target=target if external else None,
        )
    except (KeyboardInterrupt, BenchmarkInterrupted) as error:
        interruption_status, failure = interruption_outcome(error)
    except RUN_FAILURES as error:
        failure = failure_details(error)
    finally:
        release_prepared_inputs(workspace)

    archive = workspace / "evidence.tar.gz"
    with process_transition((signal.SIGINT, signal.SIGTERM, signal.SIGHUP)):
        valid = [window["goodput"] for window in measurements if window["verdict"] == "pass"]
        status = run_status(measurements, warmups, valid, failure, interruption_status)
        limits = sorted({flag for window in measurements for flag in window["diagnostic_flags"]})
        outcome = {
            "status": status,
            "warmups": warmups,
            "windows": measurements,
            "median_goodput": median(valid) if valid else None,
            "limits": limits,
            "failure": failure,
        }
        write_json(evidence / "result.json", outcome)
        bundle(workspace, evidence, compresslevel=1)
    print(f"{outcome}. Evidence {archive}", flush=True)
    return interruption_status or int(status != "measured")
