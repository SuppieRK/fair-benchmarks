"""Run seeded workloads and preserve the local evidence bundle."""

import base64
import csv
import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import tarfile
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib.metadata import version
from math import ceil
from pathlib import Path
from secrets import randbelow
from threading import Event, Thread

from harness.corpus import (
    CORPUS_FILE,
    catalog_corpus,
    catalog_fixture,
    event_corpus,
    file_corpus,
    fixed_seed,
    payload_sizes,
    read_rows,
    webhook_corpus,
    websocket_corpus,
    write_rows,
)
from harness.events import event, event_receipt, wire
from harness.host_inventory import system_memory
from harness.http import assert_json
from harness.lifecycle import Target, prepare_fixtures, process_fields, process_status, uptime
from harness.probes import complete_routes
from harness.runtime import (
    JAVA_VERSION,
    ROOT,
    logged_run,
    read_json,
    sha256_file,
    source_hashes,
    write_hash_manifest,
    write_json,
)
from harness.trace import download_trace
from harness.verify import conformance, prepare_download_paths

LOAD = {
    "health": ("health", 100, 4),
    "json": ("events", 100, 1),
    "upload": ("uploads", 20, 1),
    "download": ("files", 20, 1),
    "catalog": ("catalog", 100, 1),
    "webhook": ("webhooks", 100, None),
    "websocket": ("ws", 20, 5),
}
CATALOG_FILE = "catalog.json"
RESPONSES_FILE = "responses.bin"
ZRK_VERSION = "3.0.5"
ZRK_REPORT = "zrk.json"
ZRK_LOG = "zrk.log"
GATLING_REPORT = "gatling.json"


def resource_sample(pid):
    if pid is None:
        return ("", "", "", "")
    try:
        fields = process_fields(pid)
        status = process_status(pid)
        if fields[0] == "Z":
            return ("", "", "", "")
        return (
            pid,
            int(fields[11]) + int(fields[12]),
            status["VmRSS"].split()[0],
            status["VmHWM"].split()[0],
        )
    except OSError, KeyError, IndexError:
        return ("", "", "", "")


class Observation:
    def __init__(self, path, target):
        self.path = path
        self.target = target
        self.runner = None
        self.stage = "baseline"
        self.finished = Event()

    def sample(self):
        names = [
            "uptime_s",
            "phase",
            "target_pid",
            "target_cpu_ticks",
            "target_rss_kib",
            "target_peak_rss_kib",
            "runner_pid",
            "runner_cpu_ticks",
            "runner_rss_kib",
            "runner_peak_rss_kib",
            "host_available_kib",
            "host_cpu_user",
            "host_cpu_nice",
            "host_cpu_system",
            "host_cpu_idle",
            "host_cpu_iowait",
            "host_cpu_irq",
            "host_cpu_softirq",
            "host_cpu_steal",
        ]
        with (self.path / "telemetry.csv").open("w", newline="", encoding="utf-8") as file:
            csv_output = csv.writer(file, lineterminator="\n")
            csv_output.writerow(names)
            while not self.finished.is_set():
                target = self.target.process
                cpu = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
                csv_output.writerow(
                    [
                        uptime(),
                        self.stage,
                        *resource_sample(target.pid if target else None),
                        *resource_sample(self.runner),
                        system_memory()["MemAvailable"].split()[0],
                        *cpu,
                    ]
                )
                file.flush()
                self.finished.wait(1)

    def phase(self, stage):
        self.stage = stage
        (self.path / "phase").write_text(stage + "\n")
        with (self.path / "phases.tsv").open("a", encoding="utf-8") as file:
            file.write(f"{uptime()}\t{observed_at()}\t{stage}\n")

    @contextmanager
    def recording(self):
        thread = Thread(target=self.sample)
        thread.start()
        self.phase("baseline")
        try:
            yield
        finally:
            self.finished.set()
            thread.join()

    def generate(self, command, log):
        with (
            log.open("wb") as file,
            subprocess.Popen(
                command, stdout=file, stderr=subprocess.STDOUT, start_new_session=True
            ) as process,
        ):
            self.runner = process.pid
            (self.path / "generator").write_text(f"{process.pid}\n")
            try:
                code = process.wait()
            except BaseException:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait()
                raise
            finally:
                self.runner = None
                (self.path / "generator").write_text("")
        if code:
            raise RuntimeError(f"Load generator exited with {code}. See {log}")


def observed_at():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def prepare_events(window, seed):
    phases = ((window / "warmup-corpus.tsv", 256, 200, 0), (window / CORPUS_FILE, 1024, 800, 32))
    for path, count, planned, offset in phases:
        event_corpus(path, seed, count, planned, offset)
    sizes = ((len(body.encode("utf-8")),) for body, _ in read_rows(phases[1][0]))
    write_rows(window / "payload-sizes.tsv", sizes)
    return (phases[0][0],), (phases[1][0],)


def prepare_files(window, seed, served):
    args = []
    for phase, count, planned, offset in (("warmup", 64, 40, 0), ("measurement", 192, 160, 8)):
        directory = window / phase
        file_corpus(directory, seed, count, planned, offset, served=served)
        corpus = directory / CORPUS_FILE
        args.append((corpus,) if served else (corpus, directory / RESPONSES_FILE))
    return tuple(args)


def prepare_load(scenario, window, fixtures, seed, rate):
    if scenario == "health":
        return (), ()
    if scenario == "json":
        return prepare_events(window, seed)
    if scenario in {"upload", "download"}:
        served = fixtures / "files" if scenario == "download" else None
        return prepare_files(window, seed, served)
    if scenario == "catalog":
        shutil.copyfile(fixtures / CATALOG_FILE, window / CATALOG_FILE)
        catalog_corpus(window, seed, read_json(fixtures / CATALOG_FILE))
        return tuple(
            (window / phase / "requests.txt", window / phase / RESPONSES_FILE)
            for phase in ("warmup", "measurement")
        )
    if scenario == "webhook":
        for phase, count, offset in (("warmup", rate * 2, 0), ("measurement", rate * 8, rate // 4)):
            webhook_corpus(
                window / phase, seed, count, offset, (fixtures / "signing-key").read_bytes()
            )
    else:
        websocket_corpus(window, seed, rate)
    return (), ()


def checked_count(log, marker):
    line = next(
        (line for line in log.read_text().splitlines() if line.startswith(marker + " ")), None
    )
    if line is None:
        raise ValueError(f"Missing {marker} in {log}")
    return tuple(map(int, line.split()[1:]))


def warm_files(target, observation, source, phase):
    observation.phase(phase)
    for file, _, _ in read_rows(source):
        (target.fixtures / "files" / file).read_bytes()


def zrk_load(scenario, target, observation, url, rate, connections, inputs):
    executable = os.environ.get("PILOT_ZRK", "zrk")
    generator = subprocess.check_output([executable, "--version"], text=True).strip()
    if ZRK_VERSION not in generator:
        raise ValueError(f"Expected zrk {ZRK_VERSION}, found {generator}")
    window = target.context
    script = ("--script", ROOT / "harness/workloads" / f"{scenario}.lua")
    args = (executable, "--plain", "-t1", f"-c{connections}", f"-R{rate}")
    for seconds, name, cache_phase, log, source, extra in (
        (
            2,
            "warmup",
            "warmup-cache",
            "warmup.log",
            inputs[0],
            script if scenario != "health" else (),
        ),
        (
            8,
            "measure",
            "measurement-cache",
            ZRK_LOG,
            inputs[1],
            (
                "-H",
                "Accept-Encoding: identity",
                *script,
                "--format",
                "json",
                "-o",
                window / ZRK_REPORT,
                "--hdr",
                window / "latency.hgrm",
                "--timeseries",
                window / "load.ndjson",
            ),
        ),
    ):
        if scenario == "download":
            warm_files(target, observation, source[0], cache_phase)
        observation.phase(name)
        observation.generate([*args, f"-d{seconds}s", *extra, url, *source], window / log)
    observation.phase("drained")
    verified, wrong = checked_count(window / ZRK_LOG, "BENCH_VERIFY")
    load = read_json(window / ZRK_REPORT)
    assert verified > 0 and wrong == 0 and load["requests"] == verified
    assert sum(load["errors"].values()) == 0 and load["latency_histogram"]
    return load, verified, generator


def split_responses(file, count):
    responses = file.read_bytes().split(b"\0")
    assert len(responses) == count + 1 and responses[-1] == b""
    return responses[:-1]


def verify_catalog(directory, count):
    responses = split_responses(directory / RESPONSES_FILE, count)
    expected = (directory / "expected.ndjson").read_bytes().splitlines()[:count]
    for response, body in zip(responses, expected, strict=True):
        assert_json(response, json.loads(body))


def open_upload_writers(target, saved):
    identities = {(stat.st_dev, stat.st_ino): path for path in saved for stat in (path.stat(),)}
    proc = Path(f"/proc/{target.pid}")
    open_writers = {}
    for descriptor in (proc / "fd").iterdir():
        try:
            stat = descriptor.stat()
            path = identities.get((stat.st_dev, stat.st_ino))
            if path is not None:
                flags = next(
                    line.split()[1]
                    for line in (proc / "fdinfo" / descriptor.name).read_text().splitlines()
                    if line.startswith("flags:")
                )
                if int(flags, 8) & os.O_ACCMODE != os.O_RDONLY:
                    open_writers[path] = f"Upload writer still open: fd {descriptor.name}"
        except FileNotFoundError:
            continue
    return open_writers


def assert_closed_upload_writers(target, saved):
    open_writers = open_upload_writers(target, saved)
    assert not open_writers, next(iter(open_writers.values()), "")


def verify_upload(target, directory, count):
    records = read_rows(directory / CORPUS_FILE)[:count]
    responses = split_responses(directory / RESPONSES_FILE, count)
    receipts = directory / "receipts"
    receipts.mkdir()
    evidence = [("id", "bytes", "sha256")]
    spool = [path for path in target.spool.rglob("*") if path.is_file()]
    saved = []
    for (_, _, name, size, digest), response in zip(records, responses, strict=True):
        (receipts / f"{name}.json").write_bytes(response)
        assert_json(response, {"id": name, "bytes": int(size), "sha256": digest})
        path = target.uploads / f"{name}.bin"
        assert path.is_file() and not path.is_symlink() and path.stat().st_size == int(size)
        assert sha256_file(path) == digest
        assert not any(staged.samefile(path) for staged in spool)
        evidence.append((name, size, digest))
        saved.append(path)
    write_rows(directory / "files-on-disk.tsv", evidence)
    return saved


def check_window(scenario, target, rate, verified):
    window = target.context
    planned = rate * 8
    if scenario == "json":
        return {
            "payload_sizes": payload_sizes(
                read_rows(window / "payload-sizes.tsv"), planned, verified, 5490
            )
        }
    if scenario == "health":
        return {}
    if scenario in {"webhook", "websocket"}:
        return {}
    warm, invalid = checked_count(window / "warmup.log", "BENCH_VERIFY")
    assert warm > 0 and invalid == 0
    if scenario == "upload":
        sizes = payload_sizes(
            read_rows(window / "measurement/payload-sizes.tsv"), planned, verified, 87895, 87552
        )
        paths = verify_upload(target, window / "warmup", warm) + verify_upload(
            target, window / "measurement", verified
        )
        assert_closed_upload_writers(target, paths)
        return {"payload_sizes": sizes, "files_on_disk": "upload/measurement/files-on-disk.tsv"}
    if scenario == "download":
        sizes = payload_sizes(
            read_rows(window / "measurement/payload-sizes.tsv"), planned, verified, 87552
        )
        assert checked_count(window / ZRK_LOG, "BENCH_BYTES") == (sizes["wire_bytes"]["total"],)
        for phase in ("warmup", "measurement"):
            for name, _, digest in read_rows(window / phase / CORPUS_FILE):
                assert sha256_file(target.fixtures / "files" / name) == digest
        return {
            "response_sizes": sizes,
            "filesystem_cache": "corpus read once before each load phase",
        }
    assert verified in {planned, planned + 1}
    verify_catalog(window / "warmup", warm)
    verify_catalog(window / "measurement", verified)
    assert (target.fixtures / CATALOG_FILE).read_bytes() == (window / CATALOG_FILE).read_bytes()
    mix = Counter(row[2] for row in read_rows(window / "measurement/corpus.tsv")[:verified])
    return {
        "catalog": {
            "rows": len(read_json(window / CATALOG_FILE)),
            "query_mix": dict(mix),
            "fixture": "catalog/catalog.json",
            "lookup": "category-to-id-ordered-records",
        }
    }


def latency(values):
    ordered = sorted(values)
    count = len(ordered)
    return {
        "min": ordered[0],
        "max": ordered[-1],
        "mean": sum(ordered) / count,
        **{f"p{p}": ordered[ceil(count * p / 100) - 1] for p in (50, 90, 95, 99)},
    }


def webhook_result(directory, count):
    expected = sorted(read_rows(directory / CORPUS_FILE))
    actual = sorted(read_rows(directory / "received.tsv"))
    assert len(expected) == len(actual) == count
    classes = {200: [], 403: []}
    started, completed, responses = [], [], []
    for (event_id, status, _, receipt), (name, code, body, start, end, duration) in zip(
        expected, actual, strict=True
    ):
        assert (name, code) == (event_id, status) and 0 <= int(duration) and int(start) <= int(end)
        decoded = base64.b64decode(body, validate=True)
        assert_json(decoded, json.loads(receipt))
        responses.append(decoded)
        classes[int(code)].append(int(duration))
        started.append(int(start))
        completed.append(int(end))
    assert len(classes[200]) == count * 4 // 5 and len(classes[403]) == count // 5
    write_rows(directory / "expected.ndjson", ((row[3],) for row in expected))
    (directory / RESPONSES_FILE).write_bytes(b"\0".join(responses) + b"\0")
    result = {
        "requests": count,
        "errors": {"failed_requests": 0},
        "duration_s": (max(completed) - min(started)) / 1000,
        "latency_us": {
            key: value * 1000 for key, value in latency(classes[200] + classes[403]).items()
        },
        "classes": {},
    }
    for label, code in (("valid", 200), ("invalid", 403)):
        values = classes[code]
        result["classes"][label] = {
            "correct": len(values),
            "latency_ms": latency(values),
            "histogram_ms": [{"ms": ms, "count": n} for ms, n in sorted(Counter(values).items())],
        }
    write_json(directory / GATLING_REPORT, result)
    return result


def generator_java(environment):
    java_home = environment.get("PILOT_JAVA_HOME") or environment.get("JAVA_HOME")
    if not java_home:
        raise ValueError(f"Set JAVA_HOME to Linux Temurin {JAVA_VERSION}")
    java = Path(java_home) / "bin/java"
    found = subprocess.check_output([java, "-version"], stderr=subprocess.STDOUT, text=True)
    if JAVA_VERSION not in found:
        raise ValueError(f"The generator requires Temurin {JAVA_VERSION}. Got {found.strip()}")
    return java, found


def build_gatling(environment, workspace, window):
    build = workspace / "build"
    java, found = generator_java(environment)
    (window / "gatling-java-version.txt").write_text(found)
    runner = build / "gatling"
    classpath = build / "gatling-classpath"
    maven_env = {**environment, "JAVA_HOME": str(java.parent.parent)}
    logged_run(
        [
            "mvn",
            "-B",
            "-ntp",
            "-f",
            ROOT / "harness/gatling/pom.xml",
            f"-Dbench.build.directory={runner}",
            f"-Dmdep.outputFile={classpath}",
            "compile",
            "dependency:build-classpath",
        ],
        window / "gatling-build.log",
        env=maven_env,
    )
    jars = classpath.read_text().strip().split(os.pathsep)
    (window / "gatling-runtime-artifacts.txt").write_text(
        "".join(f"{sha256_file(Path(jar))}  {jar}\n" for jar in jars)
    )
    classes = runner / "classes"
    write_hash_manifest(
        window / "gatling-build.sha256",
        runner,
        (file for file in classes.rglob("*") if file.is_file()),
    )
    return gatling_prefix(java, (classes, *jars))


def gatling_prefix(java, classpath):
    return (
        str(java),
        "--add-opens=java.base/java.lang=ALL-UNNAMED",
        "--enable-native-access=ALL-UNNAMED",
        "-cp",
        os.pathsep.join(map(str, classpath)),
    )


def websocket_endpoint(http_origin):
    # The benchmark contract specifies plaintext HTTP/1.1 upgrade and synthetic data.
    return http_origin.replace("http://", "ws://", 1)  # NOSONAR(S5332)


def gatling_command(prefix, scenario, endpoint, path, rate, *, seconds=0, concurrency=None):
    is_webhook = scenario == "webhook"
    name, simulation = (
        ("webhooks", "WebhookSimulation") if is_webhook else ("websocket", "RoomFanoutSimulation")
    )
    url = endpoint if is_webhook else websocket_endpoint(endpoint)
    return [
        *prefix,
        f"-Dbench.{name}.directory={path}",
        f"-Dbench.{name}.target={url}",
        f"-Dbench.{name}.rate={rate}",
        f"-Dbench.{name}.peakSeconds={seconds}",
        *(
            (
                f"-Dbench.{name}.concurrency={concurrency}",
                f"-Dbench.{name}.fixtures={rate * seconds}",
            )
            if concurrency
            else ()
        ),
        "io.gatling.app.Gatling",
        "-s",
        f"bench.runner.{simulation}",
        "-rf",
        path / "gatling",
        "-nr",
    ]


def gatling_load(adapter, scenario, target, observation, rate, workspace):
    window = target.context
    prefix = build_gatling(adapter.environment, workspace, window)
    is_webhook = scenario == "webhook"
    observation.phase("mixed-load" if is_webhook else "room-load")
    endpoint = f"http://127.0.0.1:{target.port}"
    observation.generate(
        gatling_command(prefix, scenario, endpoint, window, rate), window / "gatling.log"
    )
    observation.phase("drained")
    if not any((window / "gatling").glob("*/simulation.log")):
        raise ValueError("Gatling did not write a simulation log")
    count = rate * 8
    if is_webhook:
        webhook_result(window / "warmup", rate * 2)
        result = webhook_result(window / "measurement", count)
        write_json(window / GATLING_REPORT, result)
    else:
        command = ["jq", "-ne", "--argjson", "rate", str(rate)]
        for variable, file in (
            ("corpus", CORPUS_FILE),
            ("subscriptions", "subscriptions.tsv"),
            ("room_names", "rooms.tsv"),
            ("sent", "published.tsv"),
            ("received", "received.tsv"),
        ):
            command.extend(("--rawfile", variable, window / file))
        command.extend(("-f", ROOT / "harness/workloads/websocket-evidence.jq"))
        result = json.loads(subprocess.check_output(command))
        write_json(window / GATLING_REPORT, result)
    return result, count, "Gatling 3.16.1"


def manifest(
    scenario,
    adapter,
    evidence,
    load,
    verified,
    generator,
    details,
    rate,
    connections,
    download_audit,
):
    machine = platform.uname()
    name = next(
        (
            line.split(":", 1)[1].strip()
            for line in Path("/proc/cpuinfo").read_text().splitlines()
            if line.startswith("model name")
        ),
        machine.processor,
    )
    raw = GATLING_REPORT if scenario in {"webhook", "websocket"} else ZRK_REPORT
    window = {
        "scenario": scenario,
        "generator": generator,
        "connections": connections,
        "target_rate": rate,
        "requested_seconds": 8,
        "planned_from_rate_and_duration": rate * 8,
        "dispatched_exact": None,
        "completed": load["requests"],
        "correct": verified,
        "errors": load["errors"],
        "observed_seconds": load["duration_s"],
        "goodput": verified / load["duration_s"],
        "latency_us": load["latency_us"],
        "raw_evidence": f"{scenario}/{raw}",
        **details,
    }
    notes = ["Single local window", "Exact dispatch count unavailable in stock zrk"]
    if scenario == "download":
        window["response_goodput_bytes_per_second"] = (
            details["response_sizes"]["wire_bytes"]["total"] / load["duration_s"]
        )
    if scenario == "webhook":
        window["webhook"] = {
            "valid_percent": 80,
            "invalid_percent": 20,
            "classes": load["classes"],
            "latency_source": "Gatling responseTimeInMillis",
            "connection_pool": "shared HTTP/1.1",
        }
        notes = [
            "Single local mixed-load window",
            "Gatling records response times with millisecond precision",
        ]
    if scenario == "websocket":
        window["dispatched_exact"] = load["requests"]
        window["websocket"] = {**load["websocket"], "membership_lookup": "room-to-members"}
        notes = [
            "Single local paced publisher",
            "Observation timestamps are in milliseconds",
            "One-second final receive drain",
        ]
    conformance_info = {"pytest": "passed", "scope": scenario}
    if download_audit:
        conformance_info["file_access_trace"] = "conformance/file-access.strace"
    write_json(
        evidence / "manifest.json",
        {
            "schema": 1,
            "type": "wayfinder-pilot",
            "rank_eligible": False,
            "contract_version": 1,
            "observed_at_utc": observed_at(),
            "adapter": {
                "language": adapter.adapter.language,
                "id": adapter.adapter.name,
                "version": adapter.version,
            },
            "host": {
                "profile": "local-wsl2"
                if "microsoft" in machine.release.lower()
                else "local-linux",
                "kernel": f"{machine.system} {machine.release}",
                "architecture": machine.machine,
                "cpu": name,
                "logical_cpus": len(os.sched_getaffinity(0)),
                "memory_kib": int(system_memory()["MemTotal"].split()[0]),
            },
            "topology": "loopback/shared-linux-host",
            "runtime": read_json(evidence / "runtime-profile.json"),
            "dependencies": {"status": "passed", "inventory": "runtime-artifacts.txt"},
            "conformance": conformance_info,
            "telemetry": {
                "cpu_ticks_per_second": os.sysconf("SC_CLK_TCK"),
                "memory_metric": "process RSS and VmHWM",
                "clock": "proc-uptime",
            },
            "window": window,
            "tools": {"pytest": version("pytest"), "pytest-bdd": version("pytest-bdd")},
            "notes": notes,
        },
    )


def bundle(workspace, evidence, *, compresslevel=9):
    (evidence / "SHA256SUMS").write_text(
        "".join(
            f"{sha256_file(path)}  ./{path.relative_to(evidence).as_posix()}\n"
            for path in sorted(evidence.rglob("*"))
            if path.is_file() and path.name != "SHA256SUMS"
        )
    )
    archive = workspace / "evidence.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=compresslevel) as packed:
        packed.add(evidence, arcname="evidence")
    (workspace / "evidence.tar.gz.sha256").write_text(f"{sha256_file(archive)}  {archive.name}\n")
    return archive


def measure(adapter, scenario, workspace):
    endpoint, rate, connections = LOAD[scenario]
    evidence = workspace / "evidence"
    window = evidence / scenario
    window.mkdir(parents=True)
    fixtures = workspace / "fixtures"
    prepare_fixtures(fixtures)
    seed = fixed_seed(
        scenario,
        os.environ.get(f"BENCH_{scenario.upper()}_SEED")
        or os.environ.get(f"PILOT_{scenario.upper()}_SEED"),
    )
    if scenario == "catalog":
        (fixtures / CATALOG_FILE).write_bytes(wire(catalog_fixture(seed)) + b"\n")
    if scenario == "webhook":
        (fixtures / "signing-key").write_bytes(
            hashlib.sha256(f"reliable-benchmarks:webhook:{seed}".encode()).digest()
        )
    prepared = adapter.prepare(workspace)
    for name in ("json", "upload", "download", "catalog", "webhook", "websocket"):
        for prefix in ("BENCH", "PILOT"):
            prepared.environment.pop(f"{prefix}_{name.upper()}_SEED", None)
    prepared.environment.pop("PILOT_DOWNLOAD_TRACE", None)
    source_hashes(adapter, evidence / "source.sha256")

    check_fixtures = workspace / "conformance-fixtures"
    shutil.copytree(fixtures, check_fixtures)
    context = evidence / "conformance"
    paths = prepare_download_paths(check_fixtures)
    trace = download_trace(context, paths) if scenario == "download" else ()
    check_target = Target(prepared, context, check_fixtures, trace=trace, download_paths=paths)
    with check_target.running():
        conformance(check_target, scenario)
        if scenario != "health":
            complete_routes(check_target)

    inputs = prepare_load(scenario, window, fixtures, seed, rate)
    target = Target(prepared, window, fixtures, download_paths=prepare_download_paths(fixtures))
    observation = Observation(window, target)
    base = randbelow(100000000) + 1
    events = [event(base + i, "view" if i % 2 == 0 else "click", i, f"event-{i}") for i in range(8)]
    ready = (wire({"events": events}), event_receipt(events)) if scenario == "json" else None
    with observation.recording(), target.running(events=ready):
        observation.phase("preflight")
        conformance(target, scenario, measurement=True)
        url = f"http://127.0.0.1:{target.port}/{endpoint}"
        if scenario in {"webhook", "websocket"}:
            load, verified, generator = gatling_load(
                prepared, scenario, target, observation, rate, workspace
            )
        else:
            load, verified, generator = zrk_load(
                scenario, target, observation, url, rate, connections, inputs
            )
        details = check_window(scenario, target, rate, verified)
        observation.phase("postflight")
        if scenario != "health":
            complete_routes(target)
    if scenario != "health":
        (window / "seed.txt").write_text(seed + "\n")
    manifest(
        scenario,
        prepared,
        evidence,
        load,
        verified,
        generator,
        details,
        rate,
        connections,
        bool(trace),
    )
    archive = bundle(workspace, evidence)
    print(f"Verified {verified} responses. Evidence {archive}")
