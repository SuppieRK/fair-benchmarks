"""Build a public snapshot from the evidence of one Actions run attempt."""

import gzip
import hashlib
import io
import json
import math
import re
import shutil
import tarfile
from pathlib import Path
from statistics import median
from tempfile import TemporaryFile

from harness import conformance_evidence, http_templates
from harness.benchmark_identity import measured_gatling_sources, measured_zrk_pins
from harness.calibration_evidence import calibration_fits
from harness.client_load import IdleLimits
from harness.continuous_demand import continuous_workloads, workload_settings
from harness.cycle_inputs import GATLING_ENTRYPOINTS, cycle_order
from harness.host_inventory import workload_inventory
from harness.http import Response, assert_json
from harness.http_window import (
    NATIVE_WARMUP_FIELDS,
    WARMUP_FIELDS,
    TrafficEvidenceError,
    Verification,
    connection_warmup,
    generator_utilization,
    http_client_load,
    native_connection_warmup,
    read_connection_warmup,
    read_transport,
    verified_phase_counts,
    verify_histogram_time,
    verify_response_bytes,
    verify_worker_admissions,
    worker_phase_rows,
)
from harness.jdk import BUILD_PATTERN, runtime_build
from harness.lifecycle import STARTUP_TIMEOUT_NS, startup_events
from harness.message_templates import RECIPES as MESSAGE_RECIPES
from harness.message_templates import publisher_depths
from harness.peak import CONTINUOUS_FIXTURE_RECIPES, FIXTURE_RECIPES, window_seed
from harness.peak_http import fixture_capacity, verify_request_bytes
from harness.peak_messages import sender_telemetry
from harness.receipt_replay import (
    latency_matches,
    native_replays,
    verified_download_drain,
    verify_connection_times,
)
from harness.resource_timeline import public_resource_sample as public_sample
from harness.run_bundle import inspect_bundle, installed_build_identity
from harness.runtime import CONTROL_ID, read_json, sha256_file, write_json
from harness.scoring import (
    comparison_identity,
    median_interval,
    nonnegative,
    snapshot_scores,
    valid_startup_rss,
)
from harness.snapshot_layout import compact_cycle_snapshot
from harness.verify import SCENARIOS
from harness.window_cpu import (
    clock_drift_ns,
    measured_cpu_share,
    target_interval,
    target_pressure,
    traffic_cpu_share,
    traffic_edges,
)
from harness.window_quality import (
    MINIMUM_WARMUP_SECONDS,
    PLATEAU_MINIMUM_SECONDS,
    bounded_steal,
    cycle_qualification,
    qualify_window,
    steal_shares,
    validate_cpu_floor,
    verified_count,
)

SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
WINDOW = re.compile(r"windows/measurement-[1-9]\d*/window\.json", re.ASCII)
PAIR_EVIDENCE = re.compile(r"windows/(?:warmup|probe|warmup-probe)-[1-9]\d*/window\.json")
SAMPLE = re.compile(
    r"windows/(?:warmup(?:-probe)?|measurement|probe)-[1-9]\d*/generator-resources\.ndjson"
)
REPLAY = re.compile(r"windows/(?:warmup(?:-probe)?|measurement|probe)-[1-9]\d*/corpus-replay\.json")
INVOCATION = re.compile(r"windows/(?:probe|measurement)-[1-9]\d*/generator-invocation\.json")
SHA256 = re.compile(r"[a-f0-9]{64}")
TARGET_TIMELINE = "target/target-resources.ndjson"
TARGET_HOST = "target/host.json"
TARGET_STARTUP = "target/startup.ndjson"
TARGET_DOCUMENTS = {
    TARGET_HOST,
    "runtime-profile.json",
    TARGET_STARTUP,
    TARGET_TIMELINE,
    "application-build.sha256",
    "runtime-artifacts.txt",
}
GENERATOR_DOCUMENT = "generator.json"
NATIVE_GENERATOR_DOCUMENT = "generator-build.json"
GENERATOR_HOST = "generator-host.json"
PROFILE_DOCUMENT = "profile.json"
REMOTE_TARGET = "remote-target.json"
RESULT_DOCUMENT = "result.json"
WINDOW_DOCUMENT = "window.json"
INVOCATION_DOCUMENT = "generator-invocation.json"
CONTROLLER_DOCUMENTS = {PROFILE_DOCUMENT, REMOTE_TARGET, RESULT_DOCUMENT, GENERATOR_HOST}
EVIDENCE_PREFIX = "evidence/"
TARGET_ARCHIVE = "remote-target.tar.gz"
SNAPSHOT = "snapshot.json"
LOAD_FIELDS = ("concurrency", "seconds", "warmup_seconds", "load_cpus")
WINDOW_FIELDS = (
    "concurrency",
    "verdict",
    "goodput",
    "goodput_count",
    "goodput_unit",
    "measured_seconds",
    "issued",
    "correct",
    "correct_completion_share",
    "p95_ms",
    "latency_scope",
    "wrong",
    "outstanding_at_cutoff",
    "unresolved_after_drain",
    "missing_after_drain",
    "late_correct",
    "errors",
    "generator_busy",
    "generator_cpu_seconds",
    "generator_peak_rss_kib",
    "target_busy",
    "target_sample_seconds",
    "verified_body_bytes",
    "generator_limit_reasons",
    "fixture_capacity",
    "client_load",
    "measurement_cpu_share_upper_bound",
    "verification_thread_share",
    "diagnostic_flags",
)
RUNTIME_JDK = "runtime-jdk.json"


def matching_contract(measured, observed):
    # Contracts 1–2 predate the snapshot field. Bundled cycles record it explicitly.
    actual = observed.get("target_contract_version")
    expected = measured.get("target_contract_version")
    if actual in (3, 4, 5, 6) or expected in (3, 4, 5, 6):
        return actual == expected
    return actual in (None, 1, 2) and expected in (None, 1, 2)


def take(record, fields):
    return {key: record[key] for key in fields if key in record}


def evidence_documents(archive, selected, target_spool=None):
    documents = {}
    seen = set()
    for member in archive:
        if not member.name.startswith(EVIDENCE_PREFIX):
            continue
        name = member.name.removeprefix(EVIDENCE_PREFIX)
        nested_target = target_spool is not None and name == TARGET_ARCHIVE
        if not nested_target and not selected(name):
            continue
        if name in seen or not member.isfile() or (nested_target and member.size == 0):
            raise ValueError(f"Duplicate or invalid evidence file {name}")
        seen.add(name)
        with archive.extractfile(member) as file:
            if nested_target:
                shutil.copyfileobj(file, target_spool)
            else:
                documents[name] = read_evidence_document(name, member.size, file)
    return documents


def read_evidence_document(name, size, file):
    if name == TARGET_TIMELINE or name.endswith("/generator-resources.ndjson"):
        if size > 64 * 1024**2:
            raise ValueError(f"Oversized resource journal {name}")
        return read_resource_journal(file)
    if size > 10 * 1024**2:
        raise ValueError(f"Oversized evidence document {name}")
    return file.read()


def document(documents, name):
    return json.loads(documents[name]) if name in documents else {}


def cpu_membership(cpus):
    if (
        isinstance(cpus, list)
        and cpus
        and all(type(cpu) is int and cpu >= 0 for cpu in cpus)
        and len(set(cpus)) == len(cpus)
    ):
        return sorted(cpus)
    return []


def boot_digest(host):
    digest = host.get("boot_id_sha256")
    return digest if isinstance(digest, str) and SHA256.fullmatch(digest) else None


def public_host(host):
    details = take(host, ("architecture", "kernel", "os", "cpu_ids", "cpu_models"))
    if "cpu_ids" in details:
        details["cpu_ids"] = cpu_membership(details["cpu_ids"])
    details.update(
        take(
            host.get("resource_limits", {}),
            (
                "cpu_capacity",
                "memory_limit_bytes",
                "machine_memory_bytes",
            ),
        )
    )
    details["filesystem"] = (host.get("workspace_filesystem") or {}).get("type")
    runner = host.get("github_actions") or {}
    details["runner"] = take(runner, ("label", "environment", "image_os", "image_version"))
    return details


def startup_attempts(documents):
    records = [json.loads(line) for line in documents.get(TARGET_STARTUP, b"").splitlines()]
    return [
        {
            **take(
                record,
                (
                    "attempt",
                    "status",
                    "readiness_probe",
                    "health_elapsed_ns",
                    "readiness_elapsed_ns",
                    "representative_elapsed_ns",
                    "resource_scope",
                ),
            ),
            **take(
                record.get("resources") or {},
                ("cpu_seconds", "rss_kib", "peak_rss_kib", "peak_memory_bytes"),
            ),
        }
        for record in records
    ]


def check_tick_record(sample, width):
    if not isinstance(sample, dict):
        raise ValueError("Invalid resource journal CPU sample")
    if set(sample) == {"base", "ids"}:
        ids = sample["ids"]
        if width or not cpu_membership(ids) or ids != sorted(ids):
            raise ValueError("Invalid resource journal CPU membership")
        base = sample["base"]
        if (
            not isinstance(base, list)
            or len(base) != 8
            or not all(
                isinstance(column, list)
                and len(column) == len(ids)
                and all(type(value) is int and value >= 0 for value in column)
                for column in base
            )
        ):
            raise ValueError("Invalid resource journal CPU baseline")
        return len(ids)
    columns = sample.get("delta")
    if set(sample) != {"delta"} or not width or not isinstance(columns, list) or len(columns) != 8:
        raise ValueError("Invalid resource journal CPU deltas")
    if not all(
        isinstance(column, str) and column.count(" ") + 1 == width and TICK_COLUMN.fullmatch(column)
        for column in columns
    ):
        raise ValueError("Invalid resource journal CPU delta column")
    return width


TICK_COLUMN = re.compile(r"-?\d{1,20}(?: -?\d{1,20})*+", re.ASCII)


def read_resource_journal(file):
    points = []
    width = 0
    while line := file.readline(512 * 1024 + 1):
        if len(points) >= 8192 or len(line) > 512 * 1024:
            raise ValueError("Resource journal exceeds the sample or row limit")
        point = public_sample(json.loads(line))
        if "allocated_cpu_ticks" in point["resources"]:
            width = check_tick_record(point["resources"]["allocated_cpu_ticks"], width)
        points.append(point)
    return points


def public_timeline(data):
    if isinstance(data, list):
        return data
    return read_resource_journal(io.BytesIO(data.encode() if isinstance(data, str) else data))


def startup_receipt_matches(record, seed, contract):
    payload, expected = startup_events(seed, 1)
    if record["representative_request"] != {
        "method": "POST",
        "path": "/events",
        "content_type": "application/json",
        "body_hex": payload.hex(),
        "expected_status": 200,
        "expected_json": expected,
    }:
        return False
    response = record["representative_response"]
    body = bytes.fromhex(response["body_prefix_hex"])
    if len(body) != response["body_bytes"]:
        return False
    if contract < 4 and "headers" not in response:
        if response["status"] != 200:
            return False
        assert_json(body, expected)
    else:
        Response(response["status"], response["headers"], body).expect_json(200, expected)
    return True


def startup_elapsed(record, phase):
    launch, health, ready = (record[k] for k in ("launch_ns", "health_ns", "representative_ns"))
    resources = record["resources"]
    times = [
        phase["started_monotonic_ns"],
        launch,
        health,
        ready,
        resources["sample_started_ns"],
        resources["sample_finished_ns"],
        phase["finished_monotonic_ns"],
    ]
    if not all(type(t) is int and t >= 0 for t in times) or times != sorted(times):
        return None
    elapsed = ready - launch
    derived = {
        "ready_ns": ready,
        "deadline_ns": launch + STARTUP_TIMEOUT_NS,
        "health_elapsed_ns": health - launch,
        "readiness_elapsed_ns": elapsed,
        "representative_elapsed_ns": elapsed,
    }
    if 0 < elapsed <= STARTUP_TIMEOUT_NS and all(
        type(record.get(k)) is int and record[k] == value for k, value in derived.items()
    ):
        return elapsed
    return None


def plausible_startup_cpu(record, host):
    sample = record["resources"]
    hz = sample.get("clock_ticks_per_second")
    cpus = cpu_membership(host.get("cpu_ids"))
    if not cpus or type(hz) is not int or hz <= 0:
        return False
    elapsed = (sample["sample_finished_ns"] - record["launch_ns"]) / 1e9
    return sample["cpu_seconds"] <= elapsed * len(cpus) + 2 / hz


def verified_startup(record, cycle, seed, contract):
    """Derive readiness only from the verified probe of the measured process."""
    try:
        resources = record["resources"]
        if (
            record["attempt"] != 1
            or record["status"] != "ready"
            or record.get("failure") is not None
            or record["clock"] != "CLOCK_MONOTONIC"
            or record["readiness_probe"] != "events"
            or not valid_startup_rss(resources.get("rss_kib"), resources.get("peak_rss_kib"))
            or not nonnegative(resources.get("cpu_seconds"))
            or record["pid"] != record["resources"]["pid"]
            or record["pid"] != cycle["pid"]
            or not startup_receipt_matches(record, seed, contract)
        ):
            return None
        [phase] = [p for p in cycle["phases"] if p["name"] == "startup"]
        return startup_elapsed(record, phase)
    except AssertionError, KeyError, TypeError, ValueError, AttributeError, RecursionError:
        return None


def cycle_startup_details(documents, attempts, seed, contract):
    details = {}
    records = [json.loads(line) for line in documents.get(TARGET_STARTUP, b"").splitlines()]
    startup = records[0] if len(records) == 1 else {}
    resource = startup.get("resources") or {}
    details["_cycle"] = document(documents, "target/cycle.json")
    readiness = verified_startup(startup, details["_cycle"], seed, contract)
    if (
        readiness is not None
        and contract >= 6
        and not plausible_startup_cpu(startup, document(documents, TARGET_HOST))
    ):
        readiness = None
    if readiness is not None:
        attempts[0]["readiness_elapsed_ns"] = readiness
        details["_process"] = take(resource, ("pid", "start_time_ticks"))
    else:
        for attempt in attempts:
            if attempt.get("status") == "ready":
                attempt.update(status="unverified", readiness_elapsed_ns=None)
    return details


def target_details(spool, *, cycle_contract=None, startup_seed=None):
    if spool.tell() == 0:
        return {}
    spool.seek(0)
    with gzip.open(spool, "rb") as decoded, tarfile.open(fileobj=decoded, mode="r|") as target:
        selected = (
            TARGET_DOCUMENTS | {"target/cycle.json", "bundle.json", RUNTIME_JDK}
            if cycle_contract is not None
            else TARGET_DOCUMENTS
        )
        if cycle_contract == 6:
            selected = selected | conformance_evidence.DOCUMENTS
        documents = evidence_documents(target, selected.__contains__)
        if not target.members:
            raise ValueError("Empty target evidence archive")
        # tar stops at its end marker. Read through the gzip trailer to validate the CRC and length.
        decoded.seek(0, io.SEEK_END)
    host = document(documents, TARGET_HOST)
    build = documents.get("application-build.sha256")
    dependencies = documents.get("runtime-artifacts.txt")
    details = {}
    attempts = startup_attempts(documents)
    if cycle_contract is not None:
        details = cycle_startup_details(documents, attempts, startup_seed, cycle_contract)
        if cycle_contract == 6:
            details["_check_documents"] = take(documents, conformance_evidence.DOCUMENTS)
        package = document(documents, "bundle.json")
        if package:
            details["bundle_sha256"] = package.get("package_sha256")
            details.update(take(package, ("wheelhouse_sha256",)))
        if RUNTIME_JDK in documents:
            details["jdk"] = take(
                document(documents, RUNTIME_JDK), ("build", "architecture", "archive_sha256")
            )
    return {
        **details,
        "build_sha256": hashlib.sha256(build).hexdigest() if build else None,
        "dependencies_sha256": hashlib.sha256(dependencies).hexdigest() if dependencies else None,
        "target": public_host(host),
        "target_boot_sha256": boot_digest(host)
        if cycle_contract is not None and cycle_contract >= 6
        else host.get("boot_id_sha256"),
        "runtime": take(
            document(documents, "runtime-profile.json"), ("version", "flags", "framework_version")
        ),
        "startup": attempts,
        "target_timeline": public_timeline(documents.get(TARGET_TIMELINE, b"")),
    }


def histogram_percentiles(bins, scale):
    if not bins:
        return {}
    count = sum(frequency for _, frequency in bins)
    remaining = {
        "p50": math.ceil(count / 2),
        "p95": math.ceil(count * 0.95),
        "p99": math.ceil(count * 0.99),
        "p99.9": math.ceil(count * 0.999),
    }
    values = {}
    seen = 0
    for upper_limit, frequency in bins:
        seen += frequency
        reached = [name for name, position in remaining.items() if position <= seen]
        for name in reached:
            values[name] = upper_limit / scale
            del remaining[name]
    return {**values, "max": bins[-1][0] / scale}


def latency_groups(groups):
    measured = groups.get("measured")
    if measured:
        return {
            "verified HTTP responses": histogram_percentiles(
                measured.get("latency_histogram_us"), 1000
            )
        }
    delivered = groups.get("deliveries")
    if delivered:
        return {
            "verified subscriber deliveries": histogram_percentiles(
                delivered.get("histogram_ms"), 1
            )
        }
    return {
        name: histogram_percentiles(group["histogram_ms"], 1)
        for name, group in groups.items()
        if "histogram_ms" in group
    }


def sample_window(documents, sample, cpu_context):
    name = sample["evidence"]
    if not WINDOW.fullmatch(name):
        raise ValueError("Invalid measurement evidence path")
    window = document(documents, name)
    if (
        not window
        or window.get("verdict") != sample["verdict"]
        or window.get("goodput") != sample.get("goodput")
    ):
        raise ValueError(f"Measurement evidence does not match the result for {name}")
    return public_window(documents, name, window, cpu_context)


def native_cpu_ticks(point, timeline, cpus):
    resources = point["resources"]
    if "allocated_cpu_ticks" not in resources:
        return resources.get("host_cpu_ticks")
    sample = resources["allocated_cpu_ticks"]
    first = next(
        (
            row
            for point in timeline
            if "base" in (row := point["resources"].get("allocated_cpu_ticks", {}))
        ),
        {},
    )
    if not cpus or first.get("ids") != cpus:
        return None
    base = first["base"]
    columns = (
        base
        if "base" in sample
        else [
            [old + int(change) for old, change in zip(column, changes.split(), strict=True)]
            for column, changes in zip(base, sample["delta"], strict=True)
        ]
    )
    return {f"cpu{cpu}": ticks for cpu, ticks in zip(cpus, zip(*columns, strict=True), strict=True)}


def same_cpu_counters(actual, expected):
    return (
        isinstance(actual, list)
        and isinstance(expected, (list, tuple))
        and len(actual) >= 8
        and len(expected) >= 8
        and all(
            type(a) is int and type(b) is int and a >= 0 and a == b
            for a, b in zip(actual[:8], expected[:8], strict=True)
        )
    )


def matches_exchange_anchor(sample, exchange):
    return isinstance(exchange, dict) and all(
        type(sample.get(key)) is int
        and type(exchange.get("target_" + key)) is int
        and sample[key] == exchange["target_" + key]
        for key in ("monotonic_ns", "monotonic_after_ns", "utc_ns")
    )


def matches_phase_sample(sample, exchange, phase, timeline, cpus):
    if not isinstance(sample, dict) or not matches_exchange_anchor(sample, exchange):
        return False
    start = sample.get("resource_read_started_ns")
    if (
        type(start) is not int
        or not start <= sample["monotonic_ns"] <= sample["monotonic_after_ns"]
    ):
        return False
    markers = [
        point
        for point in timeline
        if point.get("kind") == "phase"
        and point.get("phase") == phase
        and type(begin := point["clock"].get("monotonic_ns")) is int
        and type(end := point.get("sample_finished_monotonic_ns")) is int
        and start <= begin <= end <= sample["monotonic_ns"]
    ]
    if len(markers) != 1 or any(
        markers[0]["process"].get(key) != sample.get(key) for key in ("pid", "start_time_ticks")
    ):
        return False
    counters = native_cpu_ticks(markers[0], timeline, cpus)
    outer = sample.get("host_cpu_ticks")
    if not cpus or not isinstance(counters, dict) or not isinstance(outer, dict):
        return False
    return all(same_cpu_counters(outer.get(f"cpu{cpu}"), counters.get(f"cpu{cpu}")) for cpu in cpus)


def check_window_boundaries(workload, target):
    for path in tuple(workload):
        if not path.endswith("/window.json"):
            continue
        prefix = path.removesuffix(WINDOW_DOCUMENT)
        window = document(workload, path)
        invocation = document(workload, prefix + INVOCATION_DOCUMENT)
        exchanges = invocation.get("target_roundtrips")
        phase = "warmup" if prefix.startswith("windows/warmup") else "measurement"
        for edge, key in (("start", "target_before"), ("end", "target_after")):
            if not matches_phase_sample(
                window.get(key),
                exchanges.get(edge) if isinstance(exchanges, dict) else None,
                f"{phase}-{edge}",
                target.get("target_timeline", ()),
                target.get("target", {}).get("cpu_ids"),
            ):
                workload[prefix + "boundary-failure"] = f"target_{edge}_sample_mismatch"
                break


def steal_sample_times(window, edges):
    if not edges:
        return None
    first, last, _ = edges
    hz = first.get("clock_ticks_per_second")
    before, after = (window.get(key) or {} for key in ("target_before", "target_after"))
    times = [
        (before.get("resource_read_started_ns"), before.get("monotonic_after_ns")),
        (first["clock"]["monotonic_ns"], first["sample_finished_monotonic_ns"]),
        (last["clock"]["monotonic_ns"], last["sample_finished_monotonic_ns"]),
        (after.get("resource_read_started_ns"), after.get("monotonic_after_ns")),
    ]
    if (
        type(hz) is not int
        or hz <= 0
        or last.get("clock_ticks_per_second") != hz
        or any(type(t) is not int for pair in times for t in pair)
        or any(start > end for start, end in times)
        or any(a[0] > b[1] for a, b in zip(times, times[1:]))
    ):
        return None
    return times, hz


def native_target_steal(context, window, interval, summary):
    timeline = context.get("target_timeline", [])
    edges = traffic_edges(timeline, interval)
    cpus = context.get("target", {}).get("cpu_ids")
    first = last = None
    shares = None
    if edges:
        first, last = (native_cpu_ticks(point, timeline, cpus) for point in edges[:2])
        shares = steal_shares(
            {"allocated_cpus": cpus, "host_cpu_ticks": first},
            {"allocated_cpus": cpus, "host_cpu_ticks": last},
        )
    if context.get("target_contract_version", 0) >= 4:
        sampling = steal_sample_times(window, edges)
        if context["target_contract_version"] >= 6 and not sampling:
            summary["target_steal_bounds"] = None
            return shares
        summary["target_steal_bounds"] = bounded_steal(
            context.get("target", {}).get("cpu_ids"),
            window.get("target_before", {}).get("host_cpu_ticks"),
            first,
            last,
            window.get("target_after", {}).get("host_cpu_ticks"),
            sampling=sampling if context["target_contract_version"] >= 6 else None,
        )
    return shares


def native_generator_cpu(documents, prefix, profile, invocation, interval, *, current):
    timeline = public_timeline(documents.get(prefix + "generator-resources.ndjson", b""))
    capacity = document(documents, GENERATOR_HOST).get("resource_limits", {}).get("cpu_capacity")
    width = len(profile.get("load_cpus", ()))
    if not nonnegative(capacity) or not 0 < capacity <= width:
        return None
    process = invocation.get("process") if current else None
    if current and not (
        isinstance(process, dict)
        and all(type(process.get(k)) is int and process[k] > 0 for k in ("pid", "start_time_ticks"))
    ):
        return None
    return traffic_cpu_share(
        timeline, interval, capacity, include_tick_error=current, cpu_width=width, process=process
    )


def native_resource_shares(documents, name, window, context, invocation, summary):
    prefix = name.removesuffix(WINDOW_DOCUMENT)
    native = window.get("window") or {}
    seconds = window.get("measured_seconds")
    current = context.get("target_contract_version", 0) >= 6
    interval = target_interval(native, invocation, seconds, require_exchanges=current)
    shares = native_target_steal(context, window, interval, summary)
    profile = document(documents, PROFILE_DOCUMENT)
    if context.get("target_contract_version", 0) >= 4 and profile.get("scenario") == "websocket":
        sender = sender_telemetry(
            documents.get(prefix + "sender.tsv") or b"",
            native,
            concurrency=profile["concurrency"]
            if profile.get("fixture_recipe") == CONTINUOUS_FIXTURE_RECIPES["websocket"]
            else None,
        )
        summary["sender"] = sender
        summary["sender_cpu_share"] = sender["one_core_share_upper"] if sender else None
    # Retain invocation-wide warnings for diagnostics. Capacity gates below
    # consume the native interval readings for these metrics.
    diagnostics = set(summary.get("diagnostic_flags", ()))
    invocation_flags = {"target_cpu_steal", "target_steal_unavailable"}
    if profile.get("scenario") in ("webhook", "websocket"):
        invocation_flags.add("generator_limited")
        summary["generator_invocation_busy"] = summary.get("generator_busy")
        generator_interval = (native["start_ns"], native["cutoff_ns"]) if interval else None
        summary["generator_busy"] = native_generator_cpu(
            documents, prefix, profile, invocation, generator_interval, current=current
        )
    summary["invocation_capacity_flags"] = sorted(diagnostics & invocation_flags)
    summary["diagnostic_flags"] = sorted(diagnostics - invocation_flags)
    return shares


def summarize_window_cpu(documents, name, window, cpu_context, summary):
    if name.removesuffix(WINDOW_DOCUMENT) + "boundary-failure" in documents:
        summary.update(
            measured_target_cpu=None,
            target_steal_bounds=None,
            target_steal_by_cpu=None,
            target_steal_share=None,
        )
        return
    if cpu_context is not None:
        invocation = document(documents, name.removesuffix(WINDOW_DOCUMENT) + INVOCATION_DOCUMENT)
        current = (cpu_context.get("target_contract_version") or 0) >= 6
        summary["measured_target_cpu"] = measured_cpu_share(
            window.get("window") or {},
            invocation,
            cpu_context.get("target_timeline", []),
            cpu_context.get("target") or {},
            window.get("measured_seconds"),
            strict=current,
            require_exchanges=current,
        )
        cpu = summary["measured_target_cpu"]
        if cpu and any(
            "server_receive_queue" in row["resources"]
            for row in cpu_context.get("target_timeline", ())
        ):
            summary["target_pressure"] = target_pressure(
                cpu_context["target_timeline"],
                cpu["target_interval_ns"],
                cpu,
                window["measured_seconds"],
            )
    shares = steal_shares(window.get("target_before", {}), window.get("target_after", {}))
    if cpu_context and cpu_context.get("target_contract_version") in (3, 4, 5, 6):
        summary["target_invocation_steal_by_cpu"] = shares
        shares = native_resource_shares(documents, name, window, cpu_context, invocation, summary)
    summary["target_steal_by_cpu"] = shares
    summary["target_steal_share"] = max(shares.values()) if shares else None


def public_window(documents, name, window, cpu_context):
    summary = take(window, WINDOW_FIELDS)
    summarize_window_cpu(documents, name, window, cpu_context, summary)
    for field, keys in (
        ("http_message_bytes", ("upload", "download")),
        ("estimated_transfer_bytes", ("upload", "download")),
        ("connection_warmup", WARMUP_FIELDS + NATIVE_WARMUP_FIELDS),
    ):
        data = window.get(field)
        if isinstance(data, dict):
            summary[field] = {
                key: value
                for key, value in take(data, keys).items()
                if type(value) is int and value >= 0
            }
    groups = window.get("groups", {})
    acks = groups.get("acknowledgments", {}).get("correct")
    if type(acks) is int and acks >= 0:
        summary["publisher_acknowledgments"] = acks
    summary["latency_ms"] = latency_groups(groups)
    summary["latency_histograms"] = {
        group: take(values, ("latency_histogram_us", "histogram_ms"))
        for group, values in groups.items()
        if "latency_histogram_us" in values or "histogram_ms" in values
    }
    summary["delivery"] = take(
        window.get("groups", {}).get("deliveries", {}),
        (
            "expected",
            "correct",
            "correct_completion_share",
            "outstanding_at_cutoff",
            "missing_after_drain",
        ),
    )
    for boundary in ("target_before", "target_after"):
        summary[boundary] = take(
            window.get(boundary, {}),
            (
                "cpu_seconds",
                "rss_kib",
                "peak_rss_kib",
                "memory_bytes",
                "peak_memory_bytes",
            ),
        )
    return summary


def measured_windows(documents, result, repeat, cpu_context=None):
    samples = result["windows"]
    warmups = result["warmups"]
    sequence = [f"windows/measurement-{index}/window.json" for index in range(1, len(samples) + 1)]
    if (
        [sample["evidence"] for sample in samples] != sequence
        or not len(samples) <= len(warmups) <= repeat
        or result["status"] == "measured"
        and (len(samples) != repeat or any(sample["verdict"] != "pass" for sample in warmups))
    ):
        raise ValueError("Measured window sequence does not match the recorded load profile")
    return [sample_window(documents, sample, cpu_context) for sample in samples]


def warmup_verdict(documents, name, seconds, concurrency, *, cycle):
    warmup = document(documents, name)
    verdict = warmup.get("verdict", "missing")
    if verdict == "pass" and (
        warmup.get("measured_seconds") != seconds or warmup.get("concurrency") != concurrency
    ):
        return "profile_mismatch"
    if cycle and verdict == "pass" and not verified_count(warmup, seconds, concurrency):
        return "invalid_goodput_count"
    return verdict


def attach_pair_evidence(windows, documents, details, profile, control, *, cycle):
    seconds = profile["warmup_seconds"]
    concurrency = profile["concurrency"]
    for index, window in enumerate(windows, 1):
        window["warmup_verdict"] = warmup_verdict(
            documents, f"windows/warmup-{index}/window.json", seconds, concurrency, cycle=cycle
        )
        if control:
            continue
        name = f"windows/probe-{index}/window.json"
        raw = document(documents, name)
        probe = public_window(documents, name, raw, details) if raw else {}
        probe["warmup_verdict"] = warmup_verdict(
            documents,
            f"windows/warmup-probe-{index}/window.json",
            5 if cycle else seconds,
            2 * concurrency,
            cycle=cycle,
        )
        window["concurrency_probe"] = probe


def checked_median(windows, reported):
    rates = [window.get("goodput") for window in windows if window["verdict"] == "pass"]
    if any(type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0 for rate in rates):
        raise ValueError("Passing windows require finite nonnegative goodput")
    measured = median(rates) if rates else None
    if reported != measured:
        raise ValueError("Reported goodput median does not match the passing windows")
    return measured


def public_bundle(path, result, cohort, control=None):
    documents = {
        "measurement.json": take(
            result,
            (
                "status",
                "failure",
                "median_goodput",
                "warmups",
                "generator",
                "source_sha256",
                "build_sha256",
                "dependencies_sha256",
            ),
        ),
        PROFILE_DOCUMENT: take(cohort, ("scenario", "revision", "load_profile", "seed")),
        "windows.json": result["windows"],
        "target.json": result.get("target", {}),
        GENERATOR_DOCUMENT: result["generator_host"],
        "startup.json": result.get("startup", []),
        "telemetry.json": result["telemetry"],
        "runtime.json": result.get("runtime", {}),
        "deployment.json": result["deployment"],
        "launches.json": [
            {key: value for key, value in launch.items() if key != "target_boot_sha256"}
            for launch in result["launches"]
        ],
    }
    if "qualification" in result:
        documents["qualification.json"] = result["qualification"]
    if control is not None:
        documents["control.json"] = control
    return write_public_documents(path, documents)


def write_public_documents(path, documents):
    with tarfile.open(path, "w:gz") as archive:
        for name, document_data in documents.items():
            contents = (json.dumps(document_data, indent=2, allow_nan=False) + "\n").encode()
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
    return sha256_file(path)


def qualify_measurement_windows(windows, cohort, target, *, control):
    if cohort["methodology_version"] < 3:
        return
    cpu_keys = {f"cpu{i}" for i in target.get("cpu_ids", [])}
    for window in windows:
        for arm in (window, window.get("concurrency_probe") or {}):
            if set(arm.get("target_steal_by_cpu") or {}) != cpu_keys:
                arm["target_steal_share"] = None
        window["measurement_verdict"] = window["verdict"]
        if (
            window["verdict"] == "pass"
            and window.get("measured_seconds") != cohort["load_profile"]["seconds"]
        ):
            raise ValueError("Measured window duration differs from the cohort profile")
        qualify_window(
            window,
            cohort["scenario"],
            cohort.get("reference_path"),
            cohort["methodology_version"],
            profile=cohort["load_profile"],
            control=control,
        )


def validate_fixture_recipe(scenario, load_profile, profile, contract):
    if (
        scenario in ("webhook", "websocket")
        and ("fixture_recipe" in load_profile or "fixture_recipe" in profile)
        and load_profile.get("fixture_recipe") not in MESSAGE_RECIPES
    ):
        raise ValueError(f"Unknown or unmatched message fixture recipe for {scenario}")
    if contract < 4 or scenario not in {"json", "upload"}:
        return
    if "fixture_recipe" in load_profile or "fixture_recipe" in profile:
        if (
            load_profile.get("fixture_recipe") not in http_templates.RECIPES
            or "fixture_rows_per_connection" in load_profile
        ):
            raise ValueError(f"Unknown or ambiguous fixture recipe for {scenario}")
    else:
        floor = load_profile.get("fixture_rows_per_connection")
        if type(floor) is not int or floor < 1:
            raise ValueError(f"Missing qualified fixture row capacity for {scenario}")


def expected_load_fields(cohort, profile):
    scenario = cohort["scenario"]
    load_profile = cohort["load_profile"]
    legacy_fields = {"fixture_rate", "fixture_rows_per_connection"}
    if cohort["methodology_version"] >= 8 and legacy_fields & (
        load_profile.keys() | profile.keys()
    ):
        raise ValueError(f"Retired fixture settings in continuous load evidence for {scenario}")
    expected = {
        **take(
            load_profile,
            (*LOAD_FIELDS, "fixture_rate", "fixture_rows_per_connection", "fixture_recipe"),
        ),
        "repetitions": load_profile["repeat"],
    }
    if cohort.get("target_contract_version", 0) >= 6:
        expected.update(vars(IdleLimits.from_profile(load_profile, required=True)))
    recipes = CONTINUOUS_FIXTURE_RECIPES if cohort["methodology_version"] >= 8 else FIXTURE_RECIPES
    if cohort.get("target_contract_version", 0) >= 5 and scenario in recipes:
        required = recipes[scenario]
        if (
            load_profile.get("fixture_recipe") != required
            or profile.get("fixture_recipe") != required
        ):
            raise ValueError(f"Missing current fixture recipe for {scenario}")
    validate_fixture_recipe(
        scenario, load_profile, profile, cohort.get("target_contract_version", 0)
    )
    if cohort["methodology_version"] == 7:
        rates = {"upload": 640, "json": 9600, "webhook": 8000, "websocket": 8000}
        rate = load_profile.get("fixture_rate", rates.get(scenario, 1))
        if type(rate) is not int or rate < 1 or type(profile.get("fixture_rate")) is not int:
            raise ValueError(f"Invalid evidence fixture rate for {scenario}")
        expected["fixture_rate"] = rate
    return expected


def validate_evidence_profile(cohort, profile, deployment, result):
    scenario, revision = cohort["scenario"], cohort["revision"]
    if (
        profile.get("scenario") != scenario
        or profile.get("target_mode") != "external"
        or (deployment or cohort["methodology_version"] < 7)
        and deployment.get("revision") != revision
        or not result
    ):
        raise ValueError(f"Evidence does not match the cohort for {scenario}")
    expected = expected_load_fields(cohort, profile)
    recorded_cpus = expected.pop("load_cpus", None)
    selected_cpus = cpu_membership(recorded_cpus)
    cpu_mismatch = recorded_cpus is not None and (
        not selected_cpus or selected_cpus != cpu_membership(profile.get("load_cpus"))
    )
    mismatch = f"Evidence load or seed does not match the cohort for {scenario}"
    if cpu_mismatch or any(profile.get(key) != value for key, value in expected.items()):
        raise ValueError(mismatch)
    measured = result["status"] == "measured" or (
        cohort["methodology_version"] >= 6 and result["windows"]
    )
    if measured and profile.get("seed") != cohort["seed"]:
        raise ValueError(mismatch)


def workload_document(name):
    return (
        name in CONTROLLER_DOCUMENTS
        or PAIR_EVIDENCE.fullmatch(name)
        or INVOCATION.fullmatch(name)
        or WINDOW.fullmatch(name)
        or SAMPLE.fullmatch(name)
        or REPLAY.fullmatch(name)
    )


def verified_documents(path, selected, *, cycle_contract=None, startup_seed=None):
    checksum = path.with_suffix(".gz.sha256").read_text(encoding="utf-8").split()
    if len(checksum) != 2 or checksum[1] != path.name or sha256_file(path) != checksum[0]:
        raise ValueError(f"Evidence checksum mismatch for {path.parent.name}")
    with tarfile.open(path, "r|gz") as archive, TemporaryFile() as spool:
        documents = evidence_documents(archive, selected, spool)
        details = target_details(spool, cycle_contract=cycle_contract, startup_seed=startup_seed)
    if cycle_contract is not None:
        documents.update(
            native_replays(
                path,
                documents,
                require_webhook_headers=cycle_contract >= 4,
                strict=cycle_contract >= 6,
            )
        )
    return documents, details, checksum[0]


def read_evidence(path, cohort, *, control=False):
    documents, details, digest = verified_documents(path, workload_document)
    return workload_result(documents, details, digest, cohort, control=control)


def workload_result(documents, details, digest, cohort, *, control, include_probe=True):
    profile = document(documents, PROFILE_DOCUMENT)
    deployment = document(documents, REMOTE_TARGET)
    result = document(documents, RESULT_DOCUMENT)
    validate_evidence_profile(cohort, profile, deployment, result)
    load_profile = cohort["load_profile"]
    cpu_context = {**details, "target_contract_version": cohort.get("target_contract_version")}
    windows = measured_windows(
        documents,
        result,
        load_profile["repeat"],
        cpu_context if cohort["methodology_version"] >= 5 else None,
    )
    if cohort["methodology_version"] >= 6:
        attach_pair_evidence(
            windows,
            documents,
            cpu_context,
            load_profile,
            control or not include_probe,
            cycle=cohort["methodology_version"] >= 7,
        )
    checked_median(windows, result.get("median_goodput"))
    qualify_measurement_windows(windows, cohort, details.get("target") or {}, control=control)
    passing = [window["goodput"] for window in windows if window["verdict"] == "pass"]
    return profile["adapter"], {
        "status": result["status"],
        "failure": public_failure(result.get("failure")),
        "median_goodput": median(passing) if passing else None,
        "goodput_range": [min(passing), max(passing)] if passing else None,
        "windows": windows,
        "warmups": [sample["verdict"] for sample in result["warmups"]],
        "generator": profile.get("generator"),
        "deployment": take(deployment, ("declared_machine", "traffic_protocol", "traffic_path")),
        "generator_host": public_host(document(documents, GENERATOR_HOST)),
        "source_sha256": digest,
        "runner_timelines": {
            name: public_timeline(data)
            for name, data in documents.items()
            if SAMPLE.fullmatch(name)
        },
        "replay": {
            name: json.loads(data) for name, data in documents.items() if REPLAY.fullmatch(name)
        },
        **details,
    }


def adapter_id(adapter):
    language, name = adapter["language"], adapter["adapter"]
    if not SLUG.fullmatch(language) or not SLUG.fullmatch(name):
        raise ValueError("Invalid adapter name in cohort")
    return f"{language}/{name}"


def combine_launches(launches, codes, expected_launches):
    first = {key: value for key, value in launches[0].items() if key != "target_boot_sha256"}
    windows = [
        {**window, "launch": launch["launch"], "repetition": index}
        for launch in launches
        for index, window in enumerate(launch["windows"], start=1)
    ]
    passing = [window["goodput"] for window in windows if window["verdict"] == "pass"]
    per_launch = [
        launch["median_goodput"] for launch in launches if launch["median_goodput"] is not None
    ]
    success = len(launches) == expected_launches and all(
        launch["status"] == "measured" and codes.get(launch["launch"]) == 0 for launch in launches
    )
    return {
        **first,
        "status": "measured" if success else "incomplete_launches",
        "exit_code": 0 if success else next((code for code in codes.values() if code), None),
        "median_goodput": median(passing) if passing else None,
        "goodput_range": [min(passing), max(passing)] if passing else None,
        "launch_interval": median_interval(per_launch),
        "windows": windows,
        "eligible_windows": success and len(windows) == len(passing),
        "startup": [
            {**sample, "launch": launch["launch"]}
            for launch in launches
            for sample in launch.get("startup", [])
        ],
        "launches": [
            take(
                launch,
                (
                    "launch",
                    "phases",
                    "window_failure",
                    "status",
                    "failure",
                    "median_goodput",
                    "goodput_range",
                    "source_sha256",
                    "target",
                    "target_boot_sha256",
                    "deployment",
                    "build_sha256",
                    "dependencies_sha256",
                    "bundle_sha256",
                    "wheelhouse_sha256",
                    "jdk",
                    "runtime",
                ),
            )
            for launch in launches
        ],
    }


def check_cohort(cohort, scenario, identity):
    if any(cohort.get(key) != value for key, value in {"scenario": scenario, **identity}.items()):
        raise ValueError(f"Cohort identity does not match the run for {scenario}")
    load_profile = cohort["load_profile"]
    if (
        type(cohort.get("methodology_version")) is not int
        or not 1 <= cohort["methodology_version"] <= 6
        or not re.fullmatch(r"[a-f\d]{64}", cohort.get("methodology_sha256", ""), re.ASCII)
    ):
        raise ValueError(f"{scenario} does not identify a versioned methodology")
    if cohort["methodology_version"] == 5:
        validate_cpu_floor(load_profile.get("minimum_target_busy"))
    minimum_seconds = PLATEAU_MINIMUM_SECONDS if cohort["methodology_version"] >= 6 else 10
    if any(
        type(load_profile.get(key)) is not int or load_profile[key] < threshold
        for key, threshold in (
            ("warmup_seconds", MINIMUM_WARMUP_SECONDS),
            ("seconds", minimum_seconds),
        )
    ):
        raise ValueError(
            f"{scenario} requires at least 15 seconds of warm-up and {minimum_seconds} seconds per measurement"
        )
    adapters = [adapter_id(adapter) for adapter in cohort["adapters"]]
    rounds = [[adapter_id(adapter) for adapter in order] for order in cohort["rounds"]]
    exit_codes = {
        (adapter_id(outcome), outcome["launch"]): outcome["exit_code"]
        for outcome in cohort["outcomes"]
    }
    expected_launches = len(rounds)
    roster = set(adapters)
    if (
        len(roster) != len(adapters)
        or len(exit_codes) != len(cohort["outcomes"])
        or expected_launches != load_profile["launches"]
        or expected_launches < 2
        or any(set(order) != roster or len(order) != len(roster) for order in rounds)
        or any(
            adapter not in roster or not 1 <= launch <= expected_launches or type(code) is not int
            for (adapter, launch), code in exit_codes.items()
        )
    ):
        raise ValueError(f"Invalid adapter roster for {scenario}")
    return adapters, rounds, exit_codes


def collect_launches(directory, cohort, adapters, expected_launches):
    results = {adapter: [] for adapter in adapters}
    for launch in range(1, expected_launches + 1):
        seen = set()
        for archive in sorted((directory / f"launch-{launch}").glob("*/evidence.tar.gz")):
            adapter, result = read_evidence(archive, cohort)
            if adapter not in results or adapter in seen:
                raise ValueError(
                    f"Unexpected or duplicate evidence for {adapter} in {cohort['scenario']}"
                )
            seen.add(adapter)
            results[adapter].append({**result, "launch": launch})
    return results


def publish_launches(release, asset, cohort, launches, codes, expected_launches, control=None):
    result = combine_launches(launches, codes, expected_launches)
    if cohort["methodology_version"] >= 7 and control is None:
        result["qualification"] = cycle_qualification(
            result["windows"], methodology_version=cohort["methodology_version"]
        )
        result["eligible_windows"] &= not result["qualification"]["flags"]
    result["telemetry"] = [
        take(record, ("launch", "runner_timelines", "target_timeline", "replay"))
        for record in launches
    ]
    for name in ("target_timeline", "runner_timelines", "replay"):
        result.pop(name, None)
    checksum = public_bundle(release / asset, result, cohort, control)
    del result["telemetry"]
    for window in result["windows"]:
        for arm in (window, window.get("concurrency_probe") or {}):
            arm.pop("latency_histograms", None)
            if cohort.get("target_contract_version", 0) >= 6:
                arm.pop("target_steal_by_cpu", None)
                arm.pop("target_invocation_steal_by_cpu", None)
    return {**result, "asset": asset, "sha256": checksum}


def missing_control_asset(path, directory, cohort, control):
    log = directory / "python-aiohttp-control.log"
    report = {**control, "failure_stage": "no_measurement_archive"}
    if log.is_file():
        report["log_sha256"] = sha256_file(log)
        with log.open("rb") as file:
            file.seek(max(0, log.stat().st_size - 256))
            match = re.search(
                rb"(?:^|\n)Benchmark controller exception: "
                rb"(ValueError|AssertionError|RuntimeError|OSError|TimeoutError|"
                rb"FileNotFoundError|PermissionError)\r?\n?\Z",
                file.read(),
            )
        if match:
            report["controller_exception"] = match[1].decode("ascii")
    return write_public_documents(
        path,
        {
            "control.json": report,
            PROFILE_DOCUMENT: take(cohort, ("scenario", "revision", "load_profile", "seed")),
        },
    )


def control_status(identifier, record, code, boots, targets):
    fingerprint = target_fingerprint(record)
    status = record["status"]
    if identifier != CONTROL_ID:
        status = "wrong_anchor"
    elif (
        not fingerprint
        or targets != {fingerprint}
        or not record.get("target_boot_sha256")
        or boots != {record["target_boot_sha256"]}
    ):
        status = "target_mismatch"
    elif code != 0 or any(window["verdict"] != "pass" for window in record["windows"]):
        status = "failed"
    return status


def collect_anchor(directory, cohort, candidates, release):
    phases = {}
    boots = {
        launch.get("target_boot_sha256") for launches in candidates.values() for launch in launches
    }
    targets = {
        target_fingerprint(launch) for launches in candidates.values() for launch in launches
    }
    codes = cohort.get("anchor_exit_codes", {})
    if codes.keys() - {"before", "after"}:
        raise ValueError("Unexpected anchor phase")
    for phase in ("before", "after"):
        phase_dir = directory / f"anchor-{phase}"
        if phase not in codes and not phase_dir.is_dir():
            continue
        code = codes.get(phase)
        archives = list(phase_dir.glob("*/evidence.tar.gz"))
        if len(archives) > 1:
            raise ValueError(f"Duplicate evidence for the {phase} anchor")
        phases[phase] = {"status": "missing", "exit_code": code}
        asset = f"anchor-{phase}--{cohort['scenario']}.tar.gz"
        identity = {"phase": phase, "expected_id": CONTROL_ID}
        if not archives:
            checksum = missing_control_asset(
                release / asset, phase_dir, cohort, {**phases[phase], **identity}
            )
            phases[phase].update(asset=asset, sha256=checksum)
            continue
        identifier, record = read_evidence(archives[0], cohort, control=True)
        phases[phase] = {
            "status": control_status(identifier, record, code, boots, targets),
            "exit_code": code,
            "id": identifier,
            "goodput": record["median_goodput"],
            **take(record, ("build_sha256", "dependencies_sha256", "source_sha256")),
        }
        control = {**phases[phase], **identity}
        published = publish_launches(
            release, asset, cohort, [{**record, "launch": 1}], {1: code}, 1, control
        )
        phases[phase].update(take(published, ("asset", "sha256")))
    return phases


def collect_scenario(directory, scenario, identity, release):
    cohort = read_json(directory / "cohort.json")
    adapters, rounds, exit_codes = check_cohort(cohort, scenario, identity)
    expected_launches = len(rounds)
    results = collect_launches(directory, cohort, adapters, expected_launches)
    published = {}
    for adapter, launches in results.items():
        codes = {
            launch: code
            for (identifier, launch), code in exit_codes.items()
            if identifier == adapter
        }
        if launches:
            asset = f"{scenario}--{adapter.replace('/', '--')}.tar.gz"
            published[adapter] = publish_launches(
                release, asset, cohort, launches, codes, expected_launches
            )
        else:
            published[adapter] = {
                "status": "missing",
                "exit_code": next((code for code in codes.values() if code), None),
            }
    return {
        "load_profile": cohort["load_profile"],
        "seed": cohort["seed"],
        "generator_host": public_host(read_json(directory / GENERATOR_HOST))
        if (directory / GENERATOR_HOST).is_file()
        else {},
        "order_seed": cohort["order_seed"],
        "rounds": rounds,
        "harness_revision": cohort.get("harness_revision"),
        "server_roster": cohort.get("server_roster"),
        "reference_path": cohort.get("reference_path"),
        "anchor": collect_anchor(directory, cohort, results, release),
        "methodology_version": cohort["methodology_version"],
        "methodology_sha256": cohort["methodology_sha256"],
        "adapters": published,
    }


def check_measured_demand(cohort):
    profiles = cohort["load_profiles"]
    cpus = profiles["health"].get("load_cpus")
    if not cpu_membership(cpus):
        raise ValueError("Invalid benchmark cycle CPU allocation")
    capacity = cohort.get("socket_capacity")
    if capacity is None and not cohort["launches"]:
        expected = workload_settings(cpus)
    else:
        reference = (cohort.get("reference_path") or {}).get("before")
        expected = continuous_workloads(reference, cpus, capacity)
    if profiles != expected:
        raise ValueError("Workload demand differs from the measured reference route")


def check_cycle(cohort, identity):
    if (
        cohort.get("methodology_version") not in (7, 8, 9, 10)
        or any(cohort.get(key) != value for key, value in identity.items())
        or not SHA256.fullmatch(cohort.get("methodology_sha256", ""))
        or not SHA256.fullmatch(cohort.get("harness_revision", ""))
        or len(cohort["adapters"]) != 1
        or not re.fullmatch(r"[a-f0-9]{32}", cohort.get("order_seed", ""))
        or set(cohort["load_profiles"]) != set(SCENARIOS)
        or set(cohort["seeds"]) != set(SCENARIOS)
        or not all(re.fullmatch(r"[0-9a-f]{32}", seed) for seed in cohort["seeds"].values())
    ):
        raise ValueError("Invalid benchmark cycle identity or workload roster")
    if cohort["methodology_version"] >= 9:
        check_measured_demand(cohort)
    elif not all(valid_historical_cycle_profile(p) for p in cohort["load_profiles"].values()):
        raise ValueError("Invalid benchmark cycle load profile")
    numbers = [launch["launch"] for launch in cohort["launches"]]
    if numbers != sorted(set(numbers)) or any(
        type(record["launch"]) is not int
        or not 0 <= record["launch"] <= 6
        or type(record["exit_code"]) is not int
        or record["order"] != cycle_order(cohort["order_seed"], record["launch"])
        for record in cohort["launches"]
    ):
        raise ValueError("Invalid benchmark cycle launch schedule")
    return adapter_id(cohort["adapters"][0])


def valid_historical_cycle_profile(profile):
    return (
        profile["launches"] == 6
        and profile["repeat"] == 1
        and profile["seconds"] == 10
        and type(profile.get("warmup_seconds")) is int
        and profile["warmup_seconds"] >= 10
        and type(profile.get("later_warmup_seconds")) is int
        and profile["later_warmup_seconds"] >= 5
        and type(profile.get("concurrency")) is int
        and profile["concurrency"] >= 1
        and cpu_membership(profile.get("load_cpus"))
    )


def cycle_document(name):
    if name in {GENERATOR_HOST, "launch.json", REMOTE_TARGET}:
        return True
    parts = name.split("/", 2)
    return (
        len(parts) == 3
        and parts[0] == "workloads"
        and parts[1] in SCENARIOS
        and (
            workload_document(parts[2])
            or parts[2] in {NATIVE_GENERATOR_DOCUMENT, GENERATOR_DOCUMENT}
            or re.fullmatch(
                r"windows/(?:warmup(?:-probe)?|measurement|probe)-1/"
                r"(?:generator-invocation\.json|sender\.tsv|zrk\.json|worker-[1-9]\d*\.(?:window|drain)\.tsv|(?:measurement/)?window\.tsv)",
                parts[2],
            )
            or re.fullmatch(
                r"windows/(?:warmup|measurement)-1/(?:measurement/)?connection-warmup\.tsv",
                parts[2],
            )
            or re.fullmatch(
                r"windows/(?:warmup(?:-probe)?|measurement|probe)-1/phase\.json", parts[2]
            )
        )
    )


def cycle_generator(workload, scenario, zrk_pins):
    if scenario in ("webhook", "websocket"):
        record = document(workload, GENERATOR_DOCUMENT)
        build = record.get("build", {})
        if not build.get("java") or not all(
            build.get(key) for key in ("sources", "classes", "jars")
        ):
            return None
        digests = [
            *build["sources"].values(),
            *build["classes"].values(),
            *(digest for _, digest in build["jars"]),
        ]
    else:
        record = document(workload, NATIVE_GENERATOR_DOCUMENT)
        if (
            record.get("zrk") != document(workload, PROFILE_DOCUMENT).get("generator")
            or any(
                type(record.get(key)) is not type(pin) or record[key] != pin
                for key, pin in zrk_pins.items()
            )
            or type(record.get("window_schema")) is not int
            or record["window_schema"] not in (3, 4)
            or not re.fullmatch(r"[a-f0-9]{40}", record.get("revision", ""))
        ):
            return None
        digests = [record.get("binary_sha256"), record.get("patch_sha256")]
    if not all(isinstance(digest, str) and SHA256.fullmatch(digest) for digest in digests):
        return None
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def native_http_totals(workload, prefix, workers, transport, profile):
    totals = {}
    limits = {
        phase: transport[key] - transport["start_ns"]
        for phase, key in (("measured", "cutoff_ns"), ("drain", "drain_end_ns"))
    }
    contract = document(workload, REMOTE_TARGET).get("contract_version", 2)
    missing_drain = None if contract < 4 else b""
    for worker in range(1, workers + 1):
        rows = workload[prefix + f"worker-{worker}.window.tsv"].decode().splitlines()
        evidence = worker_phase_rows((row.split("\t") for row in rows), worker, limits)
        if contract >= 6:
            verify_worker_admissions(
                evidence, profile["scenario"], worker, workers, transport["issued_by_connection"]
            )
        drain_ids = None
        if profile["scenario"] == "download":
            drain_ids = verified_download_drain(
                profile["seed"],
                worker,
                workers,
                transport["issued_by_connection"],
                workload.get(prefix + f"worker-{worker}.drain.tsv", missing_drain),
                evidence,
            )
        if profile["scenario"] not in ("catalog", "upload"):
            verify_histogram_time(evidence, transport, worker, workers)
            if contract >= 6 and transport["schema"] >= 4:
                verify_connection_times(evidence, transport, worker, workers, drain_ids)
        for key, row in evidence.items():
            totals.setdefault(key, Verification()).merge(row)
    return totals


def native_http_responses(workload, prefix, workers, profile, transport, arm):
    totals = native_http_totals(workload, prefix, workers, transport, profile)
    deferred = profile["scenario"] in {"catalog", "upload"}
    strict = document(workload, REMOTE_TARGET).get("contract_version", 2) >= 6
    if profile["scenario"] == "download":
        groups = verified_phase_counts(totals, transport, "download", strict=strict)
        if not all(
            all(
                arm["groups"][phase].get(field) == group[field]
                for field in ("correct", "response_body_bytes", "verified_payload_bytes")
            )
            for phase, group in groups.items()
        ):
            return False
    for phase, key in (("measured", "correct"), ("drain", "late_correct")):
        row = totals[phase, 0]
        responses = transport[phase]["responses"]
        if strict and profile["scenario"] in {"health", "json"}:
            verify_response_bytes(
                transport, phase, row.response_bytes, row.correct, profile["scenario"]
            )
        expected = (0, responses) if deferred else (responses, 0)
        if row.incorrect or (row.correct, row.deferred) != expected or arm.get(key) != responses:
            return False
        if not deferred and not latency_matches(row, arm, phase):
            return False
    return True


def native_generator_matches(workload, report, transport, arm, workers):
    capacity = document(workload, GENERATOR_HOST)["resource_limits"].get("cpu_capacity")
    if (
        not nonnegative(capacity)
        or capacity == 0
        or capacity != arm["generator_resource_limits"].get("cpu_capacity")
        or report["config"].get("launched") != arm["concurrency"]
        or report["errors"].get("connect") != 0
        or transport["watchdog_unavailable"]
        or transport["input_exhausted_connections"]
        or transport["unresolved_after_drain"]
    ):
        return False
    if any(
        value
        for phase in ("measured", "drain")
        for key, value in transport[phase].items()
        if key != "responses"
    ):
        return False
    usage = generator_utilization(transport, min(workers, capacity))
    return all(
        arm.get(key) == usage[key]
        for key in (
            "generator_busy",
            "measurement_cpu_share_upper_bound",
            "verification_thread_share",
        )
    )


def capacity_matches(prefix, profile, arm, transport, workers, *, strict):
    if profile.get("fixture_recipe") in http_templates.RECIPES:
        expected_capacity = http_templates.capacity(
            transport["issued_by_connection"],
            transport["input_exhausted_connections"],
            profile["fixture_recipe"],
        )
        if profile["scenario"] == "json" and not strict:
            body = http_templates.admitted_json_bytes(
                window_seed(profile["seed"], Path(prefix)), transport["issued_by_connection"]
            )
            if transport["admitted_request_bytes"] < body + transport["issued"] * len(
                b"GET / HTTP/1.1\r\n\r\n"
            ):
                return False
        return arm.get("fixture_capacity") == expected_capacity
    if "fixture_rows_per_connection" in profile and profile["scenario"] in ("json", "upload"):
        expected_capacity = fixture_capacity(
            profile["scenario"],
            int(arm["measured_seconds"]) * profile["fixture_rate"],
            transport["issued_by_connection"],
            workers,
            profile["fixture_rows_per_connection"],
            transport["input_exhausted_connections"],
        )
        return arm.get("fixture_capacity") == expected_capacity
    return True


def verify_native_http_load(transport, arm, profile, prefix):
    if not all(transport["issued_by_connection"]):
        raise TrafficEvidenceError("inactive_http_connection", "Missing HTTP connection admissions")
    load = http_client_load(transport, IdleLimits.from_profile(profile, required=True))
    if not load["qualified"]:
        raise TrafficEvidenceError(
            "insufficient_client_load", "HTTP connections did not sustain the declared load"
        )
    if arm.get("client_load") != load:
        raise TrafficEvidenceError(
            "http_occupancy_mismatch", "HTTP occupancy differs from native evidence"
        )
    if profile["scenario"] in {"health", "json", "download"}:
        verify_request_bytes(
            profile["scenario"],
            transport["issued_by_connection"],
            transport["admitted_request_bytes"],
            seed=window_seed(profile["seed"], Path(prefix)),
        )


def native_http_window(workload, prefix, arm, profile):
    report = document(workload, prefix + "zrk.json")
    transport = read_transport(report, arm["measured_seconds"], arm["concurrency"])
    if (
        transport["schema"] != document(workload, NATIVE_GENERATOR_DOCUMENT).get("window_schema")
        or not transport["drain_complete"]
        or transport["issued"] != arm.get("issued")
        or transport["measured"]["responses"] != arm["goodput_count"]
        or arm["goodput_count"] != arm.get("correct")
        or (arm.get("http_message_bytes") or {})
        != {
            "upload": transport["admitted_request_bytes"],
            "download": transport["measured_response_bytes"],
        }
    ):
        return None
    workers = min(profile["concurrency"], len(profile["load_cpus"]), 64)
    strict = document(workload, REMOTE_TARGET).get("contract_version", 2) >= 6
    if strict:
        verify_native_http_load(transport, arm, profile, prefix)
    if not capacity_matches(prefix, profile, arm, transport, workers, strict=strict):
        return None
    if workers != profile.get("workers") or not native_generator_matches(
        workload, report, transport, arm, workers
    ):
        return None
    if not native_http_responses(workload, prefix, workers, profile, transport, arm):
        return None
    return tuple(transport[key] for key in ("start_ns", "cutoff_ns", "drain_end_ns"))


def native_message_window(workload, prefix, scenario):
    native = prefix + ("measurement/" if scenario == "webhook" else "")
    observed = tuple(map(int, workload[native + "window.tsv"].split()))
    return observed


def verify_warmed_connections(workload, prefix, arm, scenario, invocation_start, start):
    concurrency = arm["concurrency"]
    groups = concurrency
    connections = concurrency
    if scenario == "websocket":
        groups = len(publisher_depths(concurrency))
        connections = 1 + 4 * groups
    if scenario in ("webhook", "websocket"):
        directory = prefix + ("measurement/" if scenario == "webhook" else "")
        raw = workload.get(directory + "connection-warmup.tsv")
        proof = read_connection_warmup(raw) if raw else None
        confirmed = connection_warmup(proof, connections, start, groups=groups)
    else:
        native = document(workload, prefix + "zrk.json")
        confirmed = native_connection_warmup(native.get("closed_window") or {}, connections)
    if confirmed != arm.get("connection_warmup") or confirmed["started_ns"] < invocation_start:
        raise TrafficEvidenceError(
            "connection_warmup_invalid", "Connection setup differs from native evidence"
        )


def native_window_verified(workload, name, arm, phase, profile):
    prefix = f"windows/{name}/"
    try:
        invocation = phase_times(document(workload, prefix + INVOCATION_DOCUMENT))
        if not invocation:
            return False
        scenario = profile["scenario"]
        if failure := workload.get(prefix + "boundary-failure") or workload.get(
            prefix + "native-failure"
        ):
            raise TrafficEvidenceError(failure, "Native receipt replay failed")
        if (arm.get("client_load") or {}).get("qualified") is False:
            return False
        if scenario in {"catalog", "upload", "webhook", "websocket"} and not workload.get(
            prefix + "native-verified"
        ):
            return False
        if scenario in ("webhook", "websocket"):
            observed = native_message_window(workload, prefix, scenario)
        else:
            observed = native_http_window(workload, prefix, arm, profile)
        if not observed:
            return False
        start, cutoff, drain = observed
        if profile["require_connection_warmup"]:
            verify_warmed_connections(
                workload, prefix, arm, scenario, invocation["start"]["monotonic_ns"], start
            )
        return (
            phase["start"]["monotonic_ns"] <= invocation["start"]["monotonic_ns"] <= start
            and cutoff - start == arm["measured_seconds"] * 10**9
            and cutoff <= drain <= invocation["end"]["monotonic_ns"] <= phase["end"]["monotonic_ns"]
            and observed
            == tuple(arm["window"][key] for key in ("start_ns", "cutoff_ns", "drain_end_ns"))
        )
    except TrafficEvidenceError as error:
        error.window = name
        raise
    except AttributeError, KeyError, TypeError, ValueError:
        return False


def phase_times(phase):
    if not isinstance(phase, dict):
        return None
    stamps = {}
    for boundary in ("start", "end"):
        stamp = phase.get(boundary)
        if not isinstance(stamp, dict) or any(
            type(stamp.get(key)) is not int or stamp[key] < 0 for key in ("monotonic_ns", "utc_ns")
        ):
            return None
        stamps[boundary] = take(stamp, ("utc_ns", "monotonic_ns"))
    return stamps if stamps["end"]["monotonic_ns"] > stamps["start"]["monotonic_ns"] else None


def ordered_phases(records, names, *, parent=None):
    """Check sequential intervals measured on one host's monotonic clock."""
    previous_end = parent["start"]["monotonic_ns"] if parent else 0
    phases = {}
    for name in names:
        phase = phase_times(records.get(name))
        if phase and (
            phase["start"]["monotonic_ns"] < previous_end
            or parent
            and phase["end"]["monotonic_ns"] > parent["end"]["monotonic_ns"]
        ):
            phase = None
        phases[name] = phase
        if phase:
            previous_end = phase["end"]["monotonic_ns"]
    return phases


DOWNLOAD_AUDIT = "download-audit"
TARGET_PHASES = (
    "fixtures",
    "full-conformance",
    DOWNLOAD_AUDIT,
    "startup",
    "preflight",
    "postflight",
    "shutdown",
)


def cycle_target_phases(record, expected):
    if any(record.get(key) != value for key, value in expected.items()):
        return None
    required = (
        TARGET_PHASES
        if expected["launch"] in (0, 1)
        else [name for name in TARGET_PHASES if name not in ("full-conformance", DOWNLOAD_AUDIT)]
    )
    phases = {}
    for phase in record.get("phases", []):
        name = phase.get("name")
        if name not in TARGET_PHASES:
            continue
        clocks = (
            "started_utc_ns",
            "finished_utc_ns",
            "started_monotonic_ns",
            "finished_monotonic_ns",
        )
        if (
            name in phases
            or any(type(phase.get(key)) is not int or phase[key] < 0 for key in clocks)
            or phase["started_monotonic_ns"] >= phase["finished_monotonic_ns"]
            or phase.get("status")
            not in (
                {"passed", "unavailable"}
                if name == DOWNLOAD_AUDIT and expected["contract_version"] < 4
                else {"passed"}
            )
        ):
            return None
        phases[name] = take(phase, ("status", *clocks))
    if any(name not in phases for name in required) or any(
        phases[first]["finished_monotonic_ns"] > phases[second]["started_monotonic_ns"]
        for first, second in zip(required, required[1:])
    ):
        return None
    return phases


def ordered_target_samples(documents, order, target_phases, probe, split):
    """Check all observed window samples on the serving machine's own monotonic clock."""
    if not target_phases:
        return False
    baseline = ("warmup-1", "measurement-1")
    doubled = ("warmup-probe-1", "probe-1") if probe else ()
    passes = (baseline, doubled) if split else (baseline + doubled,)
    lower = target_phases["preflight"]["finished_monotonic_ns"]
    upper = target_phases["postflight"]["started_monotonic_ns"]
    windows = (
        f"workloads/{scenario}/windows/{name}/window.json"
        for names in passes
        for scenario in order
        for name in names
    )
    for path in windows:
        if window := document(documents, path):
            lower = target_window_end(window, lower, upper)
            if lower is None:
                return False
    return True


def target_window_end(window, lower, upper):
    clocks = []
    for edge in ("target_before", "target_after"):
        sample = window.get(edge) or {}
        clocks.extend(
            sample.get(key)
            for key in ("resource_read_started_ns", "monotonic_ns", "monotonic_after_ns")
        )
    if any(type(t) is not int for t in clocks) or clocks != sorted(clocks):
        return None
    seconds = window.get("measured_seconds")
    if not nonnegative(seconds) or not lower <= clocks[0] <= clocks[-1] <= upper:
        return None
    duration_ns = seconds * 10**9
    if clocks[3] - clocks[2] < duration_ns - clock_drift_ns(duration_ns):
        return None
    return clocks[-1]


def cycle_window_phases(
    workload, process, probe, workload_phase, probe_phase=None, *, require_connection_warmup=False
):
    if any(
        type(process.get(key)) is not int or process[key] <= 0
        for key in ("pid", "start_time_ticks")
    ):
        return None
    names = ["warmup-1", "measurement-1"]
    if probe:
        names += ["warmup-probe-1", "probe-1"]
    raw_names = {name for name in workload if name.endswith("/window.json")}
    if raw_names != {f"windows/{name}/window.json" for name in names}:
        return None
    intervals = {name: document(workload, f"windows/{name}/phase.json") for name in names}
    if probe_phase is None:
        phases = ordered_phases(intervals, names, parent=workload_phase)
    else:
        phases = ordered_phases(intervals, names[:2], parent=workload_phase)
        phases.update(ordered_phases(intervals, names[2:], parent=probe_phase))
    profile = document(workload, PROFILE_DOCUMENT)
    profile["require_connection_warmup"] = require_connection_warmup
    for name, phase in phases.items():
        arm = document(workload, f"windows/{name}/window.json")
        seconds = arm.get("measured_seconds")
        if (
            not phase
            or not nonnegative(seconds)
            or phase["end"]["monotonic_ns"] - phase["start"]["monotonic_ns"] < seconds * 10**9
            or not native_window_verified(workload, name, arm, phase, profile)
            or any(
                take(arm.get(key) or {}, process) != process
                for key in ("target_before", "target_after")
            )
        ):
            error = TrafficEvidenceError(
                "cycle_evidence_unverified", "Window or process evidence is inconsistent"
            )
            error.window = name
            raise error
    return phases


def checked_cycle_inventory(documents, cohort, launch, host):
    metadata = document(documents, "launch.json")
    if (
        any(metadata.get(key) != launch[key] for key in ("launch", "order", "exit_code"))
        or metadata.get("order_seed") != cohort["order_seed"]
    ):
        raise ValueError("Cycle launch evidence disagrees with recorded workload order")
    generator = document(documents, GENERATOR_HOST)
    if generator.get("boot_id_sha256") != host.get("boot_id_sha256"):
        raise ValueError("Benchmark cycle used different load generator hosts")
    if cohort.get("target_contract_version", 0) >= 6:
        generator_boot = boot_digest(generator)
    else:
        generator_boot = generator.get("boot_id_sha256")
    return metadata, generator, generator_boot


def cycle_serving_process(target, processes):
    process = target.pop("_process", {})
    process_id = (
        target.get("target_boot_sha256"),
        process.get("pid"),
        process.get("start_time_ticks"),
    )
    if all(process_id) and process_id in processes:
        raise ValueError("Cycle reused a serving process across launches")
    processes.add(process_id)
    return process


BUILD_DIGESTS = ("build_sha256", "dependencies_sha256")


def recorded_target_phases(target, deployment, cohort, launch, adapter, prepared, process):
    record = target.pop("_cycle", {})
    proofs = target.pop("_check_documents", {})
    run_id = deployment.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{32}", run_id):
        return None
    language, name = adapter.split("/")
    phases = cycle_target_phases(
        record,
        {
            "contract_version": cohort.get("target_contract_version", 2),
            **(
                {"isolation": "separate-uid-v1"}
                if cohort.get("target_contract_version") in (4, 5, 6)
                else {}
            ),
            "launch": launch["launch"],
            "order": launch["order"],
            "seeds": cohort["seeds"],
            "run_id": run_id,
            "revision": cohort["revision"],
            "language": language,
            "adapter": name,
            "pid": process.get("pid"),
            **take(prepared, BUILD_DIGESTS),
        },
    )
    if phases and cohort.get("target_contract_version") == 6 and launch["launch"] in (0, 1):
        cases = conformance_evidence.measured_cases(cohort["revision"])
        if not conformance_evidence.verified_checks(proofs, record, cases):
            return None
    return phases


def cycle_workload_documents(documents, scenario, target, contract):
    prefix = f"workloads/{scenario}/"
    workload = {
        key[len(prefix) :]: data for key, data in documents.items() if key.startswith(prefix)
    }
    if not workload.get(PROFILE_DOCUMENT) or not workload.get(RESULT_DOCUMENT):
        return {}
    if REMOTE_TARGET in documents:
        workload[REMOTE_TARGET] = documents[REMOTE_TARGET]
    if contract >= 6:
        check_window_boundaries(workload, target)
    return workload


def cycle_workload_profile(cohort, scenario, position, control):
    profile = cohort["load_profiles"][scenario].copy()
    if control:
        profile.update(seconds=5, warmup_seconds=5)
    elif position:
        profile["warmup_seconds"] = profile["later_warmup_seconds"]
    return {
        **cohort,
        "scenario": scenario,
        "seed": cohort["seeds"][scenario],
        "load_profile": profile,
    }


def cycle_workload_status(result, target, prepared, generator_boot, workload_host, load_cpus):
    if any(
        target.get(key) and prepared.get(key) and target[key] != prepared[key]
        for key in BUILD_DIGESTS
    ):
        raise ValueError("Cycle launch does not match the prepared build")
    status = result["status"]
    if status == "measured" and (
        not all(target.get(key) and prepared.get(key) for key in BUILD_DIGESTS)
        or not target.get("runtime", {}).get("framework_version")
    ):
        status = "target_identity_missing"
    selected_cpus = cpu_membership(load_cpus)
    if (
        not generator_boot
        or not selected_cpus
        or cpu_membership(workload_host.get("cpu_ids")) != selected_cpus
    ):
        return "generator_identity_missing"
    return status


def matches_jvm_build(workload, cohort):
    build = document(workload, GENERATOR_DOCUMENT).get("build", {})
    version = build.get("java")
    if cohort.get("jdk_build") and (
        not isinstance(version, str) or runtime_build(version) != cohort["jdk_build"]
    ):
        return False
    return cohort.get("target_contract_version", 2) < 6 or (
        build == cohort.get("_driver_build")
        and GATLING_ENTRYPOINTS.issubset(build.get("classes", {}))
        and build.get("sources") == measured_gatling_sources(cohort["revision"])
    )


def matching_cycle_generator(workload, scenario, generators, zrk_pins, cohort):
    try:
        build = cycle_generator(workload, scenario, zrk_pins)
        if scenario in ("webhook", "websocket") and not matches_jvm_build(workload, cohort):
            return False
    except AttributeError, TypeError, ValueError:
        return False
    generator_type = "java" if scenario in ("webhook", "websocket") else "zrk"
    return build and generators.setdefault(generator_type, build) == build


PUBLIC_FAILURE_TYPES = {
    "TimeoutError",
    "TimeoutExpired",
    "CalledProcessError",
    "SubprocessError",
    "OSError",
    "FileNotFoundError",
    "PermissionError",
    "BrokenPipeError",
    "ConnectionError",
    "ConnectionResetError",
    "ConnectionRefusedError",
    "RuntimeError",
    "AssertionError",
    "ValueError",
    "BenchmarkInterrupted",
    "KeyboardInterrupt",
}


def public_failure(failure):
    if not isinstance(failure, dict) or not failure.get("type"):
        return {}
    kind, stage = failure["type"], failure.get("stage")
    return {
        "type": kind
        if isinstance(kind, str) and kind in PUBLIC_FAILURE_TYPES
        else "ExecutionError",
        "stage": stage
        if stage
        in (
            *SCENARIOS,
            "launch",
            "session",
            "checkpoint",
            "budget",
            "setup",
            "measurement-1",
            "probe-1",
            "warmup-1",
            "warmup-probe-1",
        )
        else "launch",
    }


def cycle_stage(number):
    return "control" if number == 0 else f"launch-{number}"


def verify_launch_jdk(cohort, target, bundle):
    build = cohort.get("jdk_build")
    release = cohort.get("jdk_release") or {}
    arch = target.get("target", {}).get("architecture")
    archive_hash = release.get("packages", {}).get(arch, {}).get("sha256")
    if (
        not isinstance(build, str)
        or not re.fullmatch(BUILD_PATTERN, build)
        or release.get("build") != build
        or release.get("major") != 27
        or not SHA256.fullmatch(archive_hash or "")
        or target.get("jdk")
        != {"build": build, "architecture": arch, "archive_sha256": archive_hash}
    ):
        raise ValueError("Measured target JDK differs from the selected release archive")
    if bundle["server"].startswith("java/") and (
        bundle.get("java_runtime_version") != build
        or runtime_build(target["runtime"]["version"]) != build
    ):
        raise ValueError("Measured Java runtime differs from the selected JDK archive")


def verify_launch_package(bundle, prepared, deployment, target, contract):
    expected = {"bundle_sha256": bundle["sha256"], "bundle_bytes": bundle["bytes"]}
    if contract >= 6:
        expected.update(take(bundle, BUILD_DIGESTS))
    if (
        take(prepared, expected) != expected
        or take(deployment, expected) != expected
        or deployment.get("contract_version") != contract
    ):
        raise ValueError("Measured launch does not match the audited bundle")
    if target is None:
        return  # Failed launch without a target archive. Only runner identities are available.
    if contract >= 6 and take(target, BUILD_DIGESTS) != take(bundle, BUILD_DIGESTS):
        raise ValueError("Measured file manifests differ from the audited bundle")
    if (
        take(target.get("_cycle", {}), expected) != expected
        or target.get("_cycle", {}).get("contract_version") != contract
        or target.get("bundle_sha256") != bundle["sha256"]
        or target.get("wheelhouse_sha256") != bundle.get("wheelhouse_sha256")
        or target.get("runtime", {}).get("framework_version") != bundle["version"]
    ):
        raise ValueError("Measured launch does not match the audited bundle")


def verify_measured_package(cohort, documents, bundles, control, prepared, deployment, target):
    if cohort.get("target_contract_version") not in (3, 4, 5, 6):
        return
    if (target is None and deployment) or any(
        name.endswith("/result.json") and json.loads(data).get("status") == "measured"
        for name, data in documents.items()
    ):
        if set(bundles) != {"candidate", "control"}:
            raise ValueError("Measured launches require both audited run bundles")
        bundle = bundles["control" if control else "candidate"]
        verify_launch_package(
            bundle, prepared, deployment, target, cohort["target_contract_version"]
        )
        if target is not None:
            verify_launch_jdk(cohort, target, bundle)


def cycle_generator_phases(metadata, cohort, launch, probe):
    phases = metadata.get("phases") or {}
    order = launch["order"]
    launch_phase = phase_times(cohort.get("phases", {}).get(cycle_stage(launch["launch"])))
    session = ordered_phases(phases, ["session"], parent=launch_phase)["session"]
    workloads = ordered_phases(phases.get("workloads") or {}, order, parent=session)
    if not probe or cohort.get("target_contract_version") not in (3, 4, 5, 6):
        return session, workloads, None
    probes = {}
    if session and all(workloads.values()):
        parent = {**session, "start": workloads[order[-1]]["end"]}
        probes = ordered_phases(phases.get("probes") or {}, order, parent=parent)
    return session, workloads, probes


def read_cycle_launch(path, cohort, launch, server, host, processes, generators, bundles, zrk_pins):
    documents, target, digest = verified_documents(
        path,
        cycle_document,
        cycle_contract=cohort.get("target_contract_version", 2),
        startup_seed=cohort["seeds"]["json"],
    )
    metadata, generator, generator_boot = checked_cycle_inventory(documents, cohort, launch, host)
    number = launch["launch"]
    control = number == 0
    expected = CONTROL_ID if control else server
    prepared = cohort.get("prepared_builds", {}).get(expected, {})
    deployment = document(documents, REMOTE_TARGET)
    missing_target = not target and launch["exit_code"] != 0
    verify_measured_package(
        cohort,
        documents,
        bundles,
        control,
        prepared,
        deployment,
        None if missing_target else target,
    )
    process = cycle_serving_process(target, processes)
    target_phases = recorded_target_phases(
        target, deployment, cohort, launch, expected, prepared, process
    )
    probe = cohort["methodology_version"] == 7 and number in (2, 5)
    session_phase, workload_phases, probe_phases = cycle_generator_phases(
        metadata, cohort, launch, probe
    )
    if not ordered_target_samples(
        documents, launch["order"], target_phases, probe, probe_phases is not None
    ):
        target_phases = None
    records = {}
    for position, scenario in enumerate(launch["order"]):
        workload = cycle_workload_documents(
            documents, scenario, target, cohort.get("target_contract_version", 2)
        )
        if not workload:
            continue
        workload_host = checked_workload_host(workload, host, generator, scenario)
        arm = cycle_workload_profile(cohort, scenario, position, control)
        adapter, result = workload_result(
            workload, target, digest, arm, control=control, include_probe=probe
        )
        if adapter != expected:
            raise ValueError("Unexpected adapter in cycle launch evidence")
        result["failure"] = result["failure"] or public_failure(metadata.get("failure"))
        result["status"] = cycle_workload_status(
            result,
            target,
            prepared,
            generator_boot,
            workload_host,
            arm["load_profile"]["load_cpus"],
        )
        result["status"] = verified_generator_status(
            result["status"],
            target,
            generator_boot,
            cohort,
            matching_cycle_generator(workload, scenario, generators, zrk_pins, cohort),
        )
        phases = {
            "session": session_phase,
            "workload": workload_phases[scenario],
            "target": target_phases,
        }
        if probe_phases is not None:
            phases["probe"] = probe_phases.get(scenario)
        verify_workload_phases(
            result,
            workload,
            process,
            probe,
            phases,
            require_connection_warmup=cohort["methodology_version"] >= 10,
        )
        records[scenario] = {**result, "launch": number}
    failure = public_failure(metadata.get("failure")) or public_failure(launch.get("failure"))
    if missing_target:
        discard_unverified_measurements(records, failure)
    return records, failure


def discard_unverified_measurements(records, failure):
    for result in records.values():
        result.update(
            status="target_evidence_missing",
            windows=[],
            median_goodput=None,
            goodput_range=None,
            warmups=[],
            failure=failure or result["failure"],
        )


def verified_generator_status(status, target, generator_boot, cohort, same_generator):
    if cohort.get("target_contract_version", 0) >= 6 and (
        not target.get("target_boot_sha256") or target["target_boot_sha256"] == generator_boot
    ):
        return "target_identity_unverified"
    if status == "measured" and not same_generator:
        return "generator_build_unverified"
    return status


def record_window_failure(result, error):
    name = error.window
    result["window_failure"] = {"window": name, "reason": error.code}
    if result["windows"]:
        baseline = result["windows"][0]
        failed = baseline.get("concurrency_probe") if "probe" in name else baseline
        if failed is not None:
            failed["warmup_verdict" if "warmup" in name else "verdict"] = error.code
            failed.pop("goodput_ratio", None)
    if result["status"] == "measured":
        result["status"] = error.code


def verify_workload_phases(result, workload, process, probe, phases, *, require_connection_warmup):
    try:
        phases["windows"] = cycle_window_phases(
            workload,
            process,
            probe,
            phases["workload"],
            phases.get("probe"),
            require_connection_warmup=require_connection_warmup,
        )
    except TrafficEvidenceError as error:
        phases["windows"] = None
        record_window_failure(result, error)
    result["phases"] = phases
    if result["status"] == "measured" and not all(phases.values()):
        result["status"] = "cycle_evidence_unverified"


def checked_workload_host(workload, host, generator, scenario):
    workload_host = document(workload, GENERATOR_HOST)
    expected_host = workload_inventory(host, scenario)
    if public_host(workload_host) != public_host(expected_host) or workload_host.get(
        "boot_id_sha256"
    ) != generator.get("boot_id_sha256"):
        raise ValueError("Workload evidence disagrees with the recorded generator inventory")
    return workload_host


def publish_run_bundles(directory, release, server, builds):
    bundles = {}
    for role, adapter in (("candidate", server), ("control", CONTROL_ID)):
        path = directory / f"{role}.tar.gz"
        if not path.is_file():
            continue
        manifest = inspect_bundle(path, adapter)
        archive = {
            "asset": path.name,
            "server": adapter,
            "version": manifest["version"],
            **installed_build_identity(manifest),
            "sha256": sha256_file(path),
            "bytes": path.stat().st_size,
            **take(manifest, ("wheelhouse_sha256", "java_runtime_version")),
        }
        prepared = builds.get(adapter)
        if prepared and (prepared.get("bundle_sha256"), prepared.get("bundle_bytes")) != (
            archive["sha256"],
            archive["bytes"],
        ):
            raise ValueError(f"{role} bundle does not match the prepared build")
        shutil.copyfile(path, release / path.name)
        bundles[role] = archive
    return bundles


def check_target_lifetime(records, shutdown_by_boot):
    launch = next((row for row in records.values() if row["phases"]["target"]), None)
    if launch is None:
        return
    phases = launch["phases"]["target"]
    boot = launch["target_boot_sha256"]
    previous_end = shutdown_by_boot.get(boot, 0)
    if phases["startup"]["started_monotonic_ns"] < previous_end:
        for row in records.values():
            row["status"] = "target_lifetime_overlap"
    shutdown_by_boot[boot] = max(previous_end, phases["shutdown"]["finished_monotonic_ns"])


def read_cycle_records(directory, cohort, server, host, bundles):
    records = {}
    processes = set()
    shutdown_by_boot = {}
    generators = {}
    zrk_pins = measured_zrk_pins(cohort["revision"])
    schedule = cohort["launches"]
    public_schedule = []
    for launch in schedule:
        number = launch["launch"]
        path = directory / cycle_stage(number) / "evidence.tar.gz"
        failure = public_failure(launch.get("failure"))
        if path.is_file():
            records[number], archived_failure = read_cycle_launch(
                path, cohort, launch, server, host, processes, generators, bundles, zrk_pins
            )
            if cohort.get("target_contract_version", 0) >= 6:
                check_target_lifetime(records[number], shutdown_by_boot)
            failure = failure or archived_failure
        entry = take(launch, ("launch", "order", "exit_code"))
        if failure:
            entry["failure"] = failure
        public_schedule.append(entry)
    return records, public_schedule


def require_complete_cycle(records, bundles, contract):
    if set(records) != set(range(7)) or any(
        set(workloads) != set(SCENARIOS) for workloads in records.values()
    ):
        raise ValueError("Successful measurement has incomplete cycle evidence")
    if contract >= 3 and set(bundles) != {"candidate", "control"}:
        raise ValueError("Successful measurement has incomplete cycle evidence")


def publish_cycle_control(directory, release, scenario, control, code, launches, arm):
    asset = f"anchor-before--{scenario}.tar.gz"
    if control:
        comparable = [
            launch for launch in launches if launch["status"] != "target_evidence_missing"
        ]
        status = control_status(
            CONTROL_ID,
            control,
            code,
            {launch.get("target_boot_sha256") for launch in comparable},
            {target_fingerprint(launch) for launch in comparable},
        )
        before = {
            "status": status,
            "id": CONTROL_ID,
            "exit_code": code,
            "goodput": control["median_goodput"],
            **take(
                control,
                (
                    "build_sha256",
                    "dependencies_sha256",
                    "source_sha256",
                    "bundle_sha256",
                    "wheelhouse_sha256",
                ),
            ),
        }
        document_info = {**before, "phase": "before", "expected_id": CONTROL_ID}
        control_arm = {
            **arm,
            "load_profile": {**arm["load_profile"], "seconds": 5, "warmup_seconds": 5},
        }
        published = publish_launches(
            release, asset, control_arm, [control], {0: code}, 1, document_info
        )
        before.update(take(published, ("asset", "sha256")))
    else:
        before = {"status": "missing", "exit_code": code}
        digest = missing_control_asset(
            release / asset,
            directory / "control",
            arm,
            {**before, "phase": "before", "expected_id": CONTROL_ID},
        )
        before.update(asset=asset, sha256=digest)
    return before


def cycle_metadata(directory, identity):
    cohort = read_json(directory / "cohort.json")
    server = check_cycle(cohort, identity)
    proof_digest = {}
    if cohort.get("target_contract_version", 0) >= 6:
        proof = (
            directory.parent
            / f"benchmark-driver-{identity['github_run_attempt']}"
            / GENERATOR_DOCUMENT
        )
        cohort["_driver_build"] = None
        if proof.is_file():
            data = proof.read_bytes()
            cohort["_driver_build"] = json.loads(data).get("build")
            proof_digest["jvm_generator_sha256"] = hashlib.sha256(data).hexdigest()
        references = cohort.get("reference_path")
        cohort["reference_path"] = (
            {
                side: reading if isinstance(reading, dict) else {}
                for side, reading in references.items()
            }
            if isinstance(references, dict)
            else {}
        )
    return cohort, server, proof_digest


def collect_cycle(directory, identity, release, *, complete=False):
    cohort, server, proof_digest = cycle_metadata(directory, identity)
    bundles = {}
    if cohort.get("target_contract_version") in (3, 4, 5, 6):
        bundle_dir = directory.parent / f"benchmark-bundles-{identity['github_run_attempt']}"
        bundles = publish_run_bundles(bundle_dir, release, server, cohort["prepared_builds"])
    host = read_json(directory / GENERATOR_HOST) if (directory / GENERATOR_HOST).is_file() else {}
    schedule = cohort["launches"]
    codes = {entry["launch"]: entry["exit_code"] for entry in schedule}
    records, public_schedule = read_cycle_records(directory, cohort, server, host, bundles)
    if complete:
        require_complete_cycle(records, bundles, cohort.get("target_contract_version", 2))
    scenarios = {}
    for scenario in SCENARIOS:
        profile = cohort["load_profiles"][scenario]
        arm = {
            **cohort,
            "load_profile": profile,
            "seed": cohort["seeds"][scenario],
            "scenario": scenario,
        }
        launches = [row[scenario] for n, row in records.items() if n and scenario in row]
        candidate_codes = {n: code for n, code in codes.items() if n}
        if launches:
            result = publish_launches(
                release,
                f"{scenario}--{server.replace('/', '--')}.tar.gz",
                arm,
                launches,
                candidate_codes,
                6,
            )
        else:
            result = {
                "status": "missing",
                "exit_code": next((code for code in candidate_codes.values() if code), None),
            }
        before = publish_cycle_control(
            directory,
            release,
            scenario,
            records.get(0, {}).get(scenario),
            codes.get(0),
            launches,
            arm,
        )
        scenarios[scenario] = {
            **take(
                arm,
                (
                    "load_profile",
                    "seed",
                    "order_seed",
                    "harness_revision",
                    "server_roster",
                    "reference_path",
                    "methodology_version",
                    "methodology_sha256",
                ),
            ),
            "generator_host": public_host(workload_inventory(host, scenario)),
            "rounds": [[server] for row in schedule if row["launch"]],
            "anchor": {"before": before},
            "adapters": {server: result},
        }
    return scenarios, {
        **take(cohort, ("target_contract_version", "jdk_build", "socket_capacity")),
        **({"failure": failure} if (failure := public_failure(cohort.get("failure"))) else {}),
        **proof_digest,
        **({"bundles": bundles} if cohort.get("target_contract_version") in (3, 4, 5, 6) else {}),
        "schedule": public_schedule,
        "phases": cycle_schedule_phases(cohort, records),
    }


def cycle_schedule_phases(cohort, records):
    stages = ("control", *(f"launch-{i}" for i in range(1, 7)))
    setup_order = (
        ("reference_before", "stage", "prepare")
        if cohort["methodology_version"] >= 9
        else ("stage", "prepare", "reference_before")
    )
    phase_names = (
        *setup_order,
        *(name for stage in stages for name in (stage, f"checkpoint-{stage}")),
        "reference_after",
    )
    phases = ordered_phases(cohort.get("phases", {}), phase_names)
    if cohort.get("target_contract_version", 0) >= 6:
        launches = [row for workloads in records.values() for row in workloads.values()]
        boots = {launch.get("target_boot_sha256") for launch in launches}
        lifetimes = [
            launch["phases"]["target"] for launch in launches if launch["phases"]["target"]
        ]
        for side in ("before", "after"):
            name = f"reference_{side}"
            reference = cohort.get("reference_path", {}).get(side, {})
            boot = reference.get("target_boot_sha256")
            if (
                not isinstance(boot, str)
                or not SHA256.fullmatch(boot)
                or boots != {boot}
                or not calibration_fits(phases[name], reference, lifetimes, side)
            ):
                phases[name] = None
    return phases


def check_target_consistency(scenarios):
    fingerprints = set()
    capability = None
    boots = set()
    launches = (
        (result, launch)
        for scenario in scenarios.values()
        if scenario
        for result in scenario["adapters"].values()
        for launch in result.get("launches", [])
    )
    for result, launch in launches:
        fingerprint = target_fingerprint(launch)
        boot = launch.pop("target_boot_sha256", None)
        if fingerprint is not None:
            fingerprints.add(fingerprint)
            capability = target_capability(launch)
        if boot:
            boots.add(boot)
        if launch["status"] == "measured" and (fingerprint is None or not boot):
            result["eligible_windows"] = False
            result["target_identity_missing"] = True
    if len(fingerprints) > 1 or len(boots) > 1:
        raise ValueError("Benchmark results report different target machines or resource limits")
    return next(iter(fingerprints), None), capability


def target_capability(result):
    target = result.get("target") or {}
    deployment = result["deployment"]
    architecture = target.get("architecture")
    capacity = target.get("cpu_capacity")
    memory = target.get("memory_limit_bytes")
    route = deployment.get("traffic_path")
    if not isinstance(route, str) or not route.strip():
        return None
    if not architecture or not nonnegative(capacity) or capacity == 0 or not nonnegative(memory):
        return None
    return json.dumps(
        (
            architecture,
            float(capacity),
            round(memory / 2**30),
            deployment.get("declared_machine"),
            route,
        ),
        sort_keys=True,
    )


def target_fingerprint(result):
    target = result.get("target")
    if not target:
        return None
    models = {
        json.dumps(model, sort_keys=True) for model in (target.get("cpu_models") or {}).values()
    }
    if not models or any(
        target.get(key) is None for key in ("cpu_capacity", "memory_limit_bytes", "kernel")
    ):
        return None
    return json.dumps(
        (
            sorted(models),
            target.get("cpu_capacity"),
            target.get("memory_limit_bytes"),
            target.get("kernel"),
            target.get("architecture"),
            target.get("filesystem"),
            result["deployment"].get("declared_machine"),
            result["deployment"].get("traffic_path"),
        ),
        sort_keys=True,
    )


def verified_server_release(scenarios, roster):
    if len(roster) != 1:
        raise ValueError("A versioned attempt must measure exactly one server")
    server = next(iter(roster))
    identities = set()
    for scenario in scenarios.values():
        if not scenario:
            continue
        result = scenario["adapters"][server]
        for launch in result.get("launches", []):
            version = launch.get("runtime", {}).get("framework_version")
            build = launch.get("build_sha256")
            dependencies = launch.get("dependencies_sha256")
            if version and build and dependencies:
                identities.add((version, build, dependencies))
            elif launch["status"] == "measured":
                raise ValueError("Measured launch has no verified version or build identity")
    if len(identities) > 1:
        raise ValueError("The attempt must identify exactly one measured server build")
    version, build, dependencies = next(iter(identities), (None, None, None))
    return {
        "id": server,
        "version": version,
        "build_sha256": build,
        "dependencies_sha256": dependencies,
    }


def add_server_version(snapshot, scenarios, rosters, main_sequence):
    harness_revisions = {
        scenario["harness_revision"] for scenario in scenarios.values() if scenario
    }
    if harness_revisions != {None}:
        if len(harness_revisions) != 1:
            raise ValueError("Cohorts used different measurement harness revisions")
        harness_revision = harness_revisions.pop()
        if not isinstance(harness_revision, str) or not SHA256.fullmatch(harness_revision):
            raise ValueError("Invalid measurement harness revision")
        required_rosters = {
            tuple(scenario.get("server_roster") or ())
            for scenario in scenarios.values()
            if scenario
        }
        if len(required_rosters) != 1:
            raise ValueError("Cohorts used different server rosters")
        required = list(required_rosters.pop())
        if len(set(required)) != len(required) or not rosters.issubset(
            {frozenset({server}) for server in required}
        ):
            raise ValueError("Invalid server roster in measurement evidence")
        snapshot.update(
            schema=2,
            server=verified_server_release(scenarios, rosters.pop()),
            harness_revision=harness_revision,
            main_sequence=main_sequence,
            server_roster=required,
        )


def completed_cycle_step(run):
    outcomes = run.get("outcomes", {})
    return outcomes.get("cycle_step", outcomes.get("measurement", run["conclusion"])) == "success"


def collect_snapshot_evidence(artifacts, release, identity, attempt, *, complete=False):
    cycle = artifacts / "cycle"
    if cycle.is_dir():
        if any((artifacts / f"benchmark-{key}-{attempt}").exists() for key in SCENARIOS):
            raise ValueError("Mixed scenario and cycle evidence in one attempt")
        return collect_cycle(cycle, identity, release, complete=complete)
    scenarios = {}
    for scenario in SCENARIOS:
        directory = artifacts / f"benchmark-{scenario}-{attempt}"
        scenarios[scenario] = (
            collect_scenario(directory, scenario, identity, release) if directory.is_dir() else None
        )
    return scenarios, None


def build_snapshot(
    artifacts, release, run, scoring=None, *, publication_revision=None, main_sequence=None
):
    identity = {
        "revision": run["head_sha"],
        "github_run_id": str(run["id"]),
        "github_run_attempt": str(run["run_attempt"]),
    }
    release.mkdir()
    scenarios, cycle_record = collect_snapshot_evidence(
        artifacts,
        release,
        identity,
        run["run_attempt"],
        complete=completed_cycle_step(run),
    )
    if not matching_contract(run, cycle_record or {}):
        raise ValueError("Evidence target contract differs from the measured Git tree")
    if not any(scenario and scenario["adapters"] for scenario in scenarios.values()):
        raise ValueError("This attempt has no cohort evidence to publish")
    rosters = {frozenset(scenario["adapters"]) for scenario in scenarios.values() if scenario}
    if len(rosters) != 1:
        raise ValueError("Scenario cohorts do not have the same adapter roster")
    target, capability = check_target_consistency(scenarios)
    methods = {
        (scenario["methodology_version"], scenario["methodology_sha256"])
        for scenario in scenarios.values()
        if scenario
    }
    if len(methods) != 1:
        raise ValueError("Cohorts used different methodology versions")
    methodology_version, methodology_sha256 = methods.pop()
    snapshot = {
        "schema": 1,
        "run_id": run["id"],
        "attempt": run["run_attempt"],
        "revision": run["head_sha"],
        "publication_revision": publication_revision,
        "started_at": run["run_started_at"],
        "finished_at": run.get("updated_at"),
        "conclusion": run["conclusion"],
        **take(run, ("outcomes",)),
        "scoring": scoring,
        "target_fingerprint": target,
        "methodology_version": methodology_version,
        "methodology_sha256": methodology_sha256,
        "scenarios": scenarios,
    }
    if cycle_record is not None:
        if "bundles" in cycle_record:
            snapshot["bundles"] = cycle_record.pop("bundles")
        snapshot["cycle"] = cycle_record
    add_server_version(snapshot, scenarios, rosters, main_sequence)
    if snapshot["schema"] == 2:
        snapshot["target_capability"] = capability
        snapshot["comparison_id"] = comparison_identity(snapshot, scoring)
    snapshot["scores"] = snapshot_scores(snapshot)
    compact_cycle_snapshot(snapshot)
    manifest = release / SNAPSHOT
    write_json(manifest, snapshot)
    if manifest.stat().st_size > 10 * 1024**2:
        raise ValueError("The benchmark snapshot exceeds the Pages asset size limit")
