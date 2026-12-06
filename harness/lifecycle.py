"""Run a foreground adapter with controlled fixtures and deterministic cleanup."""

import json
import os
import shutil
import signal
import socket
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from http.client import HTTPException
from pathlib import Path
from random import Random

from harness.events import event_receipt, generated_events, wire
from harness.http import request
from harness.process_control import CHILD_SIGNALS, ObservedChild, process_transition
from harness.process_policy import (
    check_process,
    check_session,
    check_stopped_files,
    snapshot_fixtures,
)
from harness.target_isolation import workload_command

CATALOG = [
    {"id": 105, "category": "books", "name": "Guide", "priceCents": 1200},
    {"id": 102, "category": "tools", "name": "Driver", "priceCents": 750},
    {"id": 101, "category": "books", "name": "Guide", "priceCents": 1000},
    {"id": 104, "category": "tools", "name": "Tape", "priceCents": 400},
    {"id": 103, "category": "books", "name": "Atlas", "priceCents": 1800},
]
SIGNING_KEY = b"bench-v1-test-key"
STARTUP_TIMEOUT_NS = 15_000_000_000


def prepare_fixtures(root):
    files = root / "files"
    files.mkdir(parents=True, exist_ok=True)
    (root / "catalog.json").write_text(json.dumps(CATALOG), encoding="utf-8")
    (root / "signing-key").write_bytes(SIGNING_KEY)
    (files / "doc-001.bin").write_bytes(b"abc")
    (files / "doc-002.bin").write_bytes(b"\x00\n\xffB")
    for size in (64, 4096, 65536):
        (files / f"size-{size}.bin").write_bytes(os.urandom(size))


def uptime():
    return float(Path("/proc/uptime").read_text().split()[0])


def process_fields(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()


def process_status(pid):
    return {
        name: value
        for name, _, value in (
            line.partition(":\t") for line in Path(f"/proc/{pid}/status").read_text().splitlines()
        )
        if value
    }


def process_resources(pid):
    fields = process_fields(pid)
    status = process_status(pid)
    try:
        if fields[0] == "Z":
            raise ProcessLookupError(f"Workload process {pid} has exited")
        return {
            "pid": pid,
            "state": fields[0],
            "start_time_ticks": int(fields[19]),
            "cpu_seconds": (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK"),
            "rss_kib": int(status["VmRSS"].split()[0]),
            "peak_rss_kib": int(status["VmHWM"].split()[0]),
        }
    except (IndexError, KeyError) as error:
        raise ProcessLookupError(f"Workload process {pid} has no live resource readings") from error


def startup_events(seed, attempt):
    batch = generated_events(Random(f"benchmark-startup:{seed}:{attempt}"))
    return wire({"events": batch}), event_receipt(batch)


@dataclass
class Startup:
    readiness_probe: str
    resource_scope: str
    attempt: int
    pid: int | None = None
    launch_ns: int | None = None
    deadline_ns: int | None = None
    health_ns: int | None = None
    representative_ns: int | None = None
    ready_ns: int | None = None
    resources: dict | None = None
    representative_response: dict | None = None
    failure: dict | None = None

    def record(self, path, events):
        data = {
            "schema": 2,
            "clock": "CLOCK_MONOTONIC",
            **asdict(self),
            "status": "ready" if self.failure is None else "failed",
        }
        for name in ("health", "representative", "readiness"):
            moment = self.ready_ns if name == "readiness" else getattr(self, f"{name}_ns")
            data[f"{name}_elapsed_ns"] = (
                None if moment is None or self.launch_ns is None else moment - self.launch_ns
            )
        if events is not None:
            payload, expected = events
            data["representative_request"] = {
                "method": "POST",
                "path": "/events",
                "content_type": "application/json",
                "body_hex": payload.hex(),
                "expected_status": 200,
                "expected_json": expected,
            }
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(data) + "\n")


def expect_health(response):
    response.expect(200)
    response.expect_content(r"text/plain\s*;\s*charset=utf-8")
    assert response.body == b"ok\n", f"GET /health returned {response.body[:256]!r}"


def verified_at(deadline_ns):
    completed = time.monotonic_ns()
    if completed > deadline_ns:
        raise TimeoutError("Startup response verification exceeded the deadline")
    return completed


class Target:
    def __init__(
        self,
        adapter,
        context,
        fixtures,
        *,
        coverage=False,
        trace=(),
        download_paths=(),
        cpus=(),
        bind_port=0,
    ):
        self.adapter = adapter
        self.context = context
        self.fixtures = fixtures
        self.coverage = coverage
        self.trace = trace
        self.download_paths = download_paths
        self.cpus = frozenset(cpus)
        self.bind_port = bind_port
        self.home = context / "home"
        self.uploads = context / "uploads"
        self.spool = context / "spool"
        self.port = None
        self.process = None
        self.fixture_snapshot = None
        self.resource_timeline = None
        self.startup_seed = None
        self.startup_attempt = 0

    @property
    def pid(self):
        return self.process.pid

    def request(self, method, path, body=None, headers=(), **options):
        return request(self.port, method, path, body, headers, **options)

    def launch_settings(self):
        with closing(socket.socket()) as listener:
            if self.bind_port:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", self.bind_port))
            self.port = listener.getsockname()[1]
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(self.home),
            "TMPDIR": str(self.spool),
            "LC_ALL": "C.UTF-8",
            "TZ": "UTC",
            "PORT": str(self.port),
            "BENCH_FIXTURE_DIR": str(self.fixtures),
            "BENCH_SIGNING_KEY_FILE": str(self.fixtures / "signing-key"),
            "BENCH_UPLOAD_DIR": str(self.uploads),
            "BENCH_SPOOL_DIR": str(self.spool),
        }
        command = list(self.adapter.launch_command(self.context, coverage=self.coverage))
        if self.adapter.adapter.language == "java":
            command.insert(1, f"-Duser.home={self.home}")
            command.insert(1, f"-Djava.io.tmpdir={self.spool}")
        if self.cpus:
            command[:0] = ["taskset", "-c", ",".join(map(str, sorted(self.cpus)))]
        return environment, command

    def launch(self, *, events=None):
        if self.process is not None:
            raise RuntimeError("Adapter is already running")
        self.uploads.mkdir(parents=True, exist_ok=True)
        # The previous serving process is stopped. Its staging files have no durable identity.
        if self.spool.exists():
            shutil.rmtree(self.spool)
        self.spool.mkdir(mode=0o700)
        self.home.mkdir(exist_ok=True)
        self.fixture_snapshot = snapshot_fixtures(self.fixtures)
        environment, command = self.launch_settings()
        command = workload_command(command, (self.home, self.uploads, self.spool))
        if self.resource_timeline:
            self.resource_timeline.mark("startup", sample=False)
        self.startup_attempt += 1
        if self.startup_seed is not None:
            events = startup_events(self.startup_seed, self.startup_attempt)
        scope = "tracer PID" if self.trace else "adapter PID and its threads"
        startup = Startup("events" if events is not None else "health", scope, self.startup_attempt)
        stage = "launch"
        try:
            try:
                self.start_process(startup, environment, command)
                stage = "health"
                startup.health_ns = self.wait_for_health(startup.deadline_ns)
                if events is not None:
                    stage = "representative"
                    payload, receipt = events
                    response = self.request(
                        "POST",
                        "/events",
                        payload,
                        (("Content-Type", "application/json"),),
                        deadline_ns=startup.deadline_ns,
                    )
                    startup.representative_response = {
                        "status": response.status,
                        "headers": [
                            (k, v)
                            for k, v in response.headers
                            if k.lower() in {"content-type", "cache-control", "content-encoding"}
                        ],
                        "body_bytes": len(response.body),
                        "body_prefix_hex": response.body[:1024].hex(),
                    }
                    response.expect_json(200, receipt)
                    startup.representative_ns = verified_at(startup.deadline_ns)
                startup.ready_ns = (
                    startup.health_ns if events is None else startup.representative_ns
                )
                stage = "resources"
                sample_started_ns = time.monotonic_ns()
                startup.resources = {
                    **process_resources(self.pid),
                    "sample_started_ns": sample_started_ns,
                    "clock_ticks_per_second": os.sysconf("SC_CLK_TCK"),
                    "sample_finished_ns": time.monotonic_ns(),
                }
                if not self.trace:
                    check_session(self.pid)
                if self.resource_timeline:
                    self.resource_timeline.mark("readiness", pid=self.pid)
            except BaseException as error:
                startup.failure = {
                    "stage": stage,
                    "type": type(error).__name__,
                    "message": str(error)[-4096:],
                    "observed_ns": time.monotonic_ns(),
                }
                if isinstance(error, HTTPException):
                    raise ValueError(
                        f"Invalid startup HTTP response during {stage}: {error}"
                    ) from error
                raise
            finally:
                with process_transition(CHILD_SIGNALS):
                    startup.record(self.context / "startup.ndjson", events)
        except BaseException:
            self.stop()
            raise
        return startup

    def start_process(self, startup, environment, command):
        log_path = self.context / "adapter.log"
        with process_transition(CHILD_SIGNALS), log_path.open("ab") as log:
            startup.launch_ns = time.monotonic_ns()
            startup.deadline_ns = startup.launch_ns + STARTUP_TIMEOUT_NS
            process = subprocess.Popen(
                [*self.trace, *command],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            self.process = (
                ObservedChild(
                    process,
                    lambda details: self.resource_timeline.mark("target-exit", details=details),
                )
                if self.resource_timeline
                else process
            )
            startup.pid = self.pid
            if self.resource_timeline:
                self.resource_timeline.mark("target-launch", pid=self.pid, sample=False)

    def wait_for_health(self, deadline_ns):
        last_error = "no reply"
        while time.monotonic_ns() < deadline_ns and self.process.poll() is None:
            try:
                response = self.request("GET", "/health", timeout=1, deadline_ns=deadline_ns)
            except AssertionError as error:
                last_error = str(error)
            else:
                if response.status == 200 and response.body == b"ok\n":
                    expect_health(response)
                    return verified_at(deadline_ns)
                last_error = f"HTTP {response.status}, {response.body[:256]!r}"
            remaining = deadline_ns - time.monotonic_ns()
            if remaining > 0:
                time.sleep(min(0.05, remaining / 1e9))
        log = (self.context / "adapter.log").read_text(encoding="utf-8", errors="replace")
        raise AssertionError(
            f"GET /health never became ready: {last_error}\n" + "\n".join(log.splitlines()[-30:])
        )

    def stop(self):
        with process_transition(CHILD_SIGNALS):
            process = self.process
            if process is None:
                return
            try:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired as error:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                        raise RuntimeError("Adapter did not stop after SIGTERM") from error
            finally:
                if process.returncode is not None:
                    self.process = None

    def restart(self):
        check_process(self)
        self.stop()
        self.validate_stopped_files()
        self.trace = ()
        self.launch()

    def validate_stopped_files(self):
        check_stopped_files(self.home, self.fixtures, self.fixture_snapshot)

    @contextmanager
    def running(self, *, events=None, startup_seed=None):
        completed = False
        self.startup_seed = startup_seed
        try:
            self.launch(events=events)
            yield self
            check_process(self)
            completed = True
        finally:
            self.startup_seed = None
            self.stop()
            if completed:
                self.validate_stopped_files()
