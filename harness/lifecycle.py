"""Run a foreground adapter with controlled fixtures and deterministic cleanup."""

import json
import os
import signal
import socket
import subprocess
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from harness.http import request
from harness.process_control import CHILD_SIGNALS, ObservedChild, process_transition
from harness.process_policy import check_process, check_stopped_files, snapshot_fixtures

CATALOG = [
    {"id": 105, "category": "books", "name": "Guide", "priceCents": 1200},
    {"id": 102, "category": "tools", "name": "Driver", "priceCents": 750},
    {"id": 101, "category": "books", "name": "Guide", "priceCents": 1000},
    {"id": 104, "category": "tools", "name": "Tape", "priceCents": 400},
    {"id": 103, "category": "books", "name": "Atlas", "priceCents": 1800},
]
SIGNING_KEY = b"bench-v1-test-key"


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


@dataclass(frozen=True)
class Startup:
    pid: int
    launch_s: float
    health_s: float
    ready_s: float
    readiness_probe: str
    cpu_seconds: float
    peak_process_rss_kib: int

    def record(self, path):
        data = {
            **asdict(self),
            "clock": "proc-uptime",
            "health_elapsed_s": round(self.health_s - self.launch_s, 2),
            "readiness_elapsed_s": round(self.ready_s - self.launch_s, 2),
        }
        with path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(data) + "\n")


def expect_health(response):
    response.expect(200)
    response.expect_content(r"text/plain\s*;\s*charset=utf-8")
    assert response.body == b"ok\n", f"GET /health returned {response.body[:256]!r}"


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

    @property
    def pid(self):
        return self.process.pid

    def request(self, method, path, body=None, headers=(), **options):
        return request(self.port, method, path, body, headers, **options)

    def launch(self, *, events=None):
        if self.process is not None:
            raise RuntimeError("Adapter is already running")
        self.uploads.mkdir(parents=True, exist_ok=True)
        self.spool.mkdir(exist_ok=True)
        self.home.mkdir(exist_ok=True)
        self.fixture_snapshot = snapshot_fixtures(self.fixtures)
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
        if self.resource_timeline:
            self.resource_timeline.mark("startup", sample=False)
        launched = uptime()
        try:
            with process_transition(CHILD_SIGNALS):
                with (self.context / "adapter.log").open("ab") as log:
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
                            lambda details: self.resource_timeline.mark(
                                "target-exit", details=details
                            ),
                        )
                        if self.resource_timeline
                        else process
                    )
                    if self.resource_timeline:
                        self.resource_timeline.mark("target-launch", pid=self.pid, sample=False)
            self.wait_for_health()
            health = uptime()
            if events is not None:
                payload, receipt = events
                self.request(
                    "POST", "/events", payload, (("Content-Type", "application/json"),)
                ).expect_json(200, receipt)
            ready = uptime()
            resources = process_resources(self.pid)
            startup = Startup(
                self.pid,
                launched,
                health,
                ready,
                "events" if events else "health",
                resources["cpu_seconds"],
                resources["peak_rss_kib"],
            )
            startup.record(self.context / "startup.ndjson")
            if self.resource_timeline:
                self.resource_timeline.mark("readiness", pid=self.pid)
            return startup
        except BaseException:
            self.stop()
            raise

    def wait_for_health(self):
        deadline = time.monotonic() + 15
        last_error = "no reply"
        while time.monotonic() < deadline and self.process.poll() is None:
            try:
                response = self.request("GET", "/health", timeout=1)
            except AssertionError as error:
                last_error = str(error)
            else:
                if response.status == 200 and response.body == b"ok\n":
                    expect_health(response)
                    return
                last_error = f"HTTP {response.status}, {response.body[:256]!r}"
            time.sleep(0.05)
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
    def running(self, *, events=None):
        completed = False
        try:
            self.launch(events=events)
            yield self
            check_process(self)
            completed = True
        finally:
            self.stop()
            if completed:
                self.validate_stopped_files()
