import base64
import hashlib
import hmac
import io
import json
import sys
import tarfile
from collections import Counter
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from harness import http_templates
from harness.benchmark_identity import measured_gatling_sources, measured_zrk_pins
from harness.continuous_demand import workload_settings
from harness.corpus import (
    CORPUS_FILE,
    FILES,
    catalog_corpus,
    catalog_fixture,
    plan,
    read_rows,
    webhook_corpus,
    websocket_corpus,
)
from harness.cycle_inputs import cycle_order
from harness.http_window import TERMINALS, cyclic_slot, file_band, shard_slot
from harness.lifecycle import STARTUP_TIMEOUT_NS, startup_events
from harness.message_templates import LEGACY_RECIPE as OLD_MESSAGE_RECIPE
from harness.message_templates import RECIPE as MESSAGE_RECIPE
from harness.message_templates import (
    WEBSOCKET_RECIPE,
    prepare_templates,
    publisher_depths,
    request_id,
)
from harness.peak import window_seed
from harness.peak_http import HttpFixtures
from harness.peak_messages import room_report, signing_key, webhook_report
from harness.publication import build_snapshot
from harness.publish_results import restore_checkpoints
from harness.runtime import CONTROL_ID, read_json, sha256_file, write_json
from harness.verify import SCENARIOS

REVISION = "a" * 40
# The synthetic measured commit's zrk-build inputs are independent of the checkout.
ZRK_BUILD = {
    "zrk": "zrk 3.0.5",
    "source": "https://github.com/zoxy-io/zrk.git",
    "revision": "a" * 40,
    "target": "x86_64-linux-musl",
    "optimization": "ReleaseFast",
    "strip": True,
    "zig_version": "0.17.1",
    "zig_archive_sha256": "d" * 64,
    "dependency_manifest_sha256": "e" * 64,
    "binary_sha256": "b" * 64,
    "patch_sha256": "c" * 64,
    "window_schema": 3,
}
JDK_BUILD = "27.0.1.1+4"
JAVA_VERSION_OUTPUT = (
    'openjdk version "27.0.1.1" 2026-10-30\n'
    "OpenJDK Runtime Environment Temurin-27.0.1.1+4 (build 27.0.1.1+4)\n"
    "OpenJDK 64-Bit Server VM Temurin-27.0.1.1+4 (build 27.0.1.1+4, mixed mode, sharing)"
)
RUN = {
    "id": 128,
    "run_attempt": 2,
    "head_sha": REVISION,
    "run_started_at": "2026-12-05T10:00:00Z",
    "conclusion": "failure",
    "path": ".github/workflows/benchmark.yml",
    "event": "workflow_dispatch",
    "head_branch": "main",
    "head_repository": {"full_name": "org/project"},
    "status": "completed",
}
WINDOW = "windows/measurement-1/window.json"
ADAPTER = {"language": "java", "adapter": "javalin"}
REPO = "org/project"


GATLING_SOURCES = {
    "pom.xml": "a" * 64,
    "src/main/java/bench/runner/WebhookSimulation.java": "b" * 64,
    "src/main/java/bench/runner/RoomPeak.java": "c" * 64,
}


@contextmanager
def measured_fixture_tree():
    with (
        patch("harness.conformance_evidence.measured_cases", side_effect=fixture_cases),
        patch(
            "harness.publication.measured_zrk_pins",
            side_effect=lambda revision: (
                {key: value for key, value in ZRK_BUILD.items() if key != "window_schema"}
                if revision == REVISION
                else measured_zrk_pins(revision)
            ),
        ),
        patch(
            "harness.publication.measured_gatling_sources",
            side_effect=lambda revision: (
                GATLING_SOURCES if revision == REVISION else measured_gatling_sources(revision)
            ),
        ),
    ):
        yield


def packed(entries, prefix="evidence/"):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, value in entries.items():
            contents = value if isinstance(value, bytes) else json.dumps(value).encode()
            info = tarfile.TarInfo(f"{prefix}{name}")
            info.size = len(contents)
            archive.addfile(info, io.BytesIO(contents))
    return buffer.getvalue()


def evidence_tree(tmp_path, *, versioned=False):
    directory = tmp_path / "benchmark-health-2"
    workspace = directory / "launch-1" / "20261205T100000Z-javalin.fixture"
    workspace.mkdir(parents=True)
    cohort = {
        "scenario": "health",
        "revision": REVISION,
        "github_run_id": "128",
        "github_run_attempt": "2",
        "methodology_version": 1,
        "methodology_sha256": "f" * 64,
        "load_profile": {
            "seconds": 10,
            "warmup_seconds": 15,
            "concurrency": 4,
            "repeat": 1,
            "launches": 2,
        },
        "seed": "seed",
        "adapters": [ADAPTER, {"language": "python", "adapter": "aiohttp"}],
        "rounds": [
            [ADAPTER, {"language": "python", "adapter": "aiohttp"}],
            [{"language": "python", "adapter": "aiohttp"}, ADAPTER],
        ],
        "order_seed": "test-order",
        "outcomes": [{**ADAPTER, "launch": 1, "exit_code": 0}],
    }
    if versioned:
        cohort.update(
            adapters=[ADAPTER],
            rounds=[[ADAPTER], [ADAPTER]],
            harness_revision="b" * 64,
            server_roster=["java/javalin", "python/aiohttp"],
        )
    host = {
        "architecture": "x86_64",
        "cpu_ids": [0, 1],
        "kernel": "Linux",
        "boot_id_sha256": "a" * 64,
        "cpu_models": {"0": {"model name": "Fixture CPU"}},
        "resource_limits": {"memory_limit_bytes": 4 * 2**30, "cpu_capacity": 2},
        "workspace_filesystem": {"type": "ext4"},
        "interfaces": {"private": "do not add to snapshot"},
    }
    write_json(directory / "cohort.json", cohort)
    write_json(directory / "generator-host.json", host)
    archive = workspace / "evidence.tar.gz"
    archive.write_bytes(
        packed(
            {
                "profile.json": {
                    "scenario": "health",
                    "target_mode": "external",
                    "adapter": "java/javalin",
                    "rank_eligible": False,
                    "generator": "zrk",
                    "seconds": 10,
                    "warmup_seconds": 15,
                    "concurrency": 4,
                    "repetitions": 1,
                    "seed": "seed",
                },
                "result.json": {
                    "status": "measured",
                    "median_goodput": 12,
                    "warmups": [{"verdict": "pass"}],
                    "windows": [{"evidence": WINDOW, "verdict": "pass", "goodput": 12}],
                },
                WINDOW: {
                    "verdict": "pass",
                    "goodput": 12,
                    "issued": 25,
                    "correct": 24,
                    "groups": {"measured": {"latency_histogram_us": [[50, 24]]}},
                    "target_before": {"rss_kib": 11},
                    "target_after": {"peak_rss_kib": 15},
                },
                "windows/measurement-1/generator-resources.ndjson": {
                    "kind": "sample",
                    "phase": "measurement",
                    "values": {"workload_process": {"cpu_seconds": 0.1, "rss_kib": 7}},
                },
                "windows/measurement-1/corpus-replay.json": {"seed": "seed", "shard_sizes": [2]},
                "remote-target.json": {
                    "revision": REVISION,
                    "declared_machine": {"provider": "fixture", "plan": "fixture", "zone": "zone"},
                    "traffic_path": "fixture route",
                },
                "generator-host.json": host,
                "remote-target.tar.gz": packed(
                    {
                        "runtime-profile.json": {
                            "version": "27.0.1.1",
                            "framework_version": "7.0.0",
                        },
                        "application-build.sha256": b"synthetic build checksum",
                        "runtime-artifacts.txt": b"synthetic resolved artifacts",
                        "target/host.json": host,
                        "target/target-resources.ndjson": {
                            "kind": "sample",
                            "phase": "measurement",
                            "clock": {"monotonic_ns": 10, "utc_ns": 20},
                            "values": {"workload_process": {"peak_rss_kib": 15}},
                        },
                        "target/startup.ndjson": {
                            "status": "ready",
                            "readiness_elapsed_ns": 10,
                            "resources": {"cpu_seconds": 0.1, "peak_rss_kib": 9},
                        },
                    }
                ),
                "unused.log": b"private diagnostic",
            }
        )
    )
    checksum = archive.with_suffix(".gz.sha256")
    checksum.write_text(f"{sha256_file(archive)}  {archive.name}\n")
    return directory, archive, checksum


SERVER = "java/javalin"


def unpack(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        return {
            member.name.removeprefix("evidence/"): archive.extractfile(member).read()
            for member in archive
        }


def phase_span(start, end):
    return {
        boundary: {"monotonic_ns": seconds * 10**9, "utc_ns": (seconds + 100) * 10**9}
        for boundary, seconds in (("start", start), ("end", end))
    }


def observed_exchange(at):
    return {
        "controller_before": {"monotonic_ns": at - 1},
        "controller_after": {"monotonic_ns": at + 1},
        "target_utc_ns": at + 10**18,
        "target_monotonic_ns": at,
        "target_monotonic_after_ns": at,
        "target_minus_controller_monotonic_bounds_ns": [-1, 1],
    }


def resource_samples(start, end, process=None, *, frequency=1):
    return b"".join(
        json.dumps(
            {
                "clock": {"monotonic_ns": tick * 10**9 // frequency},
                "sample_finished_monotonic_ns": tick * 10**9 // frequency,
                "clock_ticks_per_second": 100,
                "phase": "measurement-start",
                "values": {
                    "workload_process": {**(process or {}), "cpu_seconds": tick / (10 * frequency)},
                    "host_cpu_ticks": {
                        cpu: [tick * 100 // frequency, 0, 0, 0, 0, 0, 0, 0]
                        for cpu in ("cpu0", "cpu1")
                    },
                },
            }
        ).encode()
        + b"\n"
        for tick in range(start * frequency, end * frequency + 1)
    )


# Small real seeded transcripts keep the publication integration tests affordable.
RATES = {"upload": 0.2, "catalog": 2, "webhook": 2, "websocket": 2.4}


def fixture_goodput(scenario, contract):
    if scenario == "upload" and contract >= 6:
        return 2
    if scenario == "webhook" and contract >= 5:
        # Even the eight-client probe must complete inside the driver's three-second timeout.
        return 4
    return RATES.get(scenario, 100)


@lru_cache(maxsize=32)
def native_http_inputs(scenario, seed, name, worker):
    with TemporaryDirectory() as temp:
        path = Path(temp)
        if scenario == "upload":
            fixtures = HttpFixtures("upload", path, seed)
            fixtures.upload_shard(path, window_seed(seed, Path(name)), worker, 8)
            return [
                (id_, int(size), digest)
                for _, _, id_, size, digest in read_rows(path / CORPUS_FILE)
            ]
        catalog_corpus(path, seed, catalog_fixture(seed))
        phase = "warmup" if name.startswith("warmup") else "measurement"
        return [row[1].encode() for row in read_rows(path / phase / CORPUS_FILE)]


def native_http_receipts(scenario, seed, name, worker, issued, *, recipe):
    expected = None if recipe else native_http_inputs(scenario, seed, name, worker)
    receipts = bytearray()
    stored = bytearray()
    for connection in range(worker - 1, len(issued), 2):
        for sequence in range(issued[connection]):
            if scenario == "upload":
                if recipe:
                    id_, size, digest, _ = http_templates.expected_upload(
                        window_seed(seed, Path(name)), connection, sequence, recipe
                    )
                else:
                    id_, size, digest = expected[shard_slot(connection, sequence, len(issued), 2)]
                raw = json.dumps({"id": id_, "bytes": size, "sha256": digest}).encode()
                stored.extend(f"{id_}\t{size}\t{digest}\n".encode())
            else:
                raw = expected[cyclic_slot(connection, sequence, len(expected))]
            receipts.extend(f"{connection}\t{sequence}\tmeasured\t123\t".encode() + raw + b"\0")
    return bytes(receipts), bytes(stored)


def base64_json(value):
    return base64.b64encode(json.dumps(value).encode()).decode()


@lru_cache(maxsize=32)
def download_manifest(seed):
    return [row.size for row in plan(seed, 128, 128, 0, FILES, 64)][:128]


def download_fixture(files, sample, seed, issued):
    sizes = download_manifest(seed)
    total_bytes = {"measured": 0, "drain": 0}
    # One additional admission on connection zero completes during the receive drain.
    last_sequence = issued[0]
    issued[0] += 1
    files["worker-1.drain.tsv"] = f"0\t{last_sequence}\n".encode()
    for worker in (1, 2):
        groups = {}
        for connection in range(worker - 1, len(issued), 2):
            for sequence in range(issued[connection]):
                size = sizes[(8 * connection + sequence) % 128]
                phase = "drain" if (connection, sequence) == (0, last_sequence) else "measured"
                total_bytes[phase] += size
                for band in (0, file_band(size)):
                    n, length = groups.get((phase, band), (0, 0))
                    groups[phase, band] = n + 1, length + size
        groups.setdefault(("drain", 0), (0, 0))
        rows = []
        for (phase, band), (n, length) in groups.items():
            histogram = f"1={n}" if n else ""
            rows.append(f"{phase}\t{band}\t{n}\t0\t0\t{length}\t{length}\t{histogram}\t\n")
        files[f"worker-{worker}.window.tsv"] = "".join(rows).encode()
    transport = files["zrk.json"]["closed_window"]
    sample["issued"] = transport["issued"] = sum(issued)
    sample["late_correct"] = transport["outstanding_at_cutoff"] = transport["drain"][
        "responses"
    ] = 1
    for phase in ("measured", "drain"):
        count = transport[phase]["responses"]
        payload_bytes = total_bytes[phase]
        transport[f"{phase}_response_body_bytes"] = payload_bytes
        transport[f"{phase}_response_bytes"] = payload_bytes + 128 * count
        sample["groups"][phase].update(
            correct=count,
            verified_payload_bytes=payload_bytes,
            response_body_bytes=payload_bytes,
            latency_samples=count,
            latency_histogram_us=[[10, count]],
            p95_ms=0.01,
        )
    sample["http_message_bytes"]["download"] = transport["measured_response_bytes"]


def http_recipe(contract):
    return http_templates.RECIPE if contract >= 5 else http_templates.LEGACY_RECIPE


def message_recipe(contract, scenario=None, methodology=7):
    if scenario == "websocket" and (methodology == 1 or methodology >= 8):
        return WEBSOCKET_RECIPE
    return MESSAGE_RECIPE if contract >= 5 else OLD_MESSAGE_RECIPE


def message_fixture(scenario, seed, name, sample, start, cutoff, drain, contract, methodology):
    sec = sample["measured_seconds"]
    with TemporaryDirectory() as temp:
        path = Path(temp)
        rate = 10 if scenario == "webhook" else 8
        phase_seed = window_seed(seed, Path(name))
        if contract >= 4:
            prepare_templates(
                scenario,
                path,
                phase_seed,
                signing_key(seed),
                sample["concurrency"],
                message_recipe(contract, scenario, methodology),
            )
        elif scenario == "webhook":
            webhook_corpus(
                path / "measurement", phase_seed, rate * sec, 0, signing_key(seed), inline=True
            )
        else:
            websocket_corpus(path, phase_seed, rate, warmup=0, seconds=sec)
        dest = path / "measurement" if scenario == "webhook" else path
        rows = read_rows(dest / CORPUS_FILE)
        if contract >= 4:
            column = 0 if scenario == "webhook" else 1
            originals = rows
            rows = []
            for index in range(len(originals)):
                if scenario == "webhook" and contract >= 5:
                    sequence, lane = divmod(index, sample["concurrency"])
                else:
                    sequence, lane = index, 0
                row = originals[(8 * lane + sequence) % len(originals)].copy()
                rows.append(row)
                original = row[column]
                id_ = request_id(original, lane, sequence)
                row[column] = id_
                row[-1] = row[-1].replace(original, id_)
                if scenario == "webhook":
                    row[3] = row[3].replace(original, id_)
        admissions, frames, sent = [], [], []
        if scenario == "websocket":
            publisher = "publisher-0" if methodology == 1 or methodology >= 8 else "publisher"
            sender_tag = "0\t" if methodology == 1 or methodology >= 8 else ""
            alpha, beta, empty = read_rows(path / "rooms.tsv")[0]
            peers = {alpha: ["a", "b"], beta: ["c"], empty: []}
            (dest / "subscriptions.tsv").write_text(
                "".join(
                    f"{peer}\t{base64_json(dict(type='subscribed', room=room))}\n"
                    for room, names in peers.items()
                    for peer in names
                )
            )
            (dest / "socket-events.tsv").touch()
            for _, id_, room, body in rows[: 8 * sec // 5]:
                at = start + len(admissions) // sample["concurrency"] * 1000
                acknowledged = at + 1000
                write_end = at + 10
                if contract >= 6:
                    count = 8 * sec // 5
                    slot = len(admissions)
                    at = start + (cutoff - start) * slot // count
                    write_end = start + (cutoff - start) * (slot + 1) // count - 2
                    acknowledged = write_end + 1
                admissions.append(f"{id_}\t{at}\n")
                for peer in peers[room]:
                    raw = base64_json({**json.loads(body), "type": "message"})
                    frames.append(f"{peer}\t{acknowledged}\t{raw}\n")
                raw = base64_json(dict(type="published", id=id_, recipients=len(peers[room])))
                frames.append(f"{publisher}\t{acknowledged}\t{raw}\n")
                writing = f"\t{at}" if contract >= 6 else ""
                sent.append(f"{id_}\t{write_end}\tsent{writing}\n")
            if contract >= 6:
                (dest / "sender-loop.tsv").write_text(
                    f"{sender_tag}cutoff\t{cutoff - 1}\t{cutoff}\n"
                )
                write_wait = sum(int(row.split()[1]) - int(row.split()[3]) for row in sent)
                (dest / "sender.tsv").write_text(
                    f"{sender_tag}{start}\t{cutoff}\t{cutoff + 500}\t{(cutoff - start) // 10}\t{write_wait}\t0\n"
                )
            (dest / "send-outcomes.tsv").write_text("".join(sent))
        else:
            clients = sample["concurrency"]
            if contract >= 5:
                (dest / "lanes.tsv").write_text(
                    "".join(f"{lane}\t{start}\t{cutoff}\n" for lane in range(clients))
                )
            signatures = {lane: hashlib.sha256() for lane in range(clients)}
            total = sec * fixture_goodput("webhook", contract)
            for index, (id_, status, _, body, request) in enumerate(rows[:total]):
                if contract >= 6:
                    signature = bytearray(
                        hmac.digest(signing_key(seed), request.encode(), "sha256")
                    )
                    if status == "403":
                        signature[0] ^= 1
                    signatures[index % clients].update(
                        f"{id_}\tsha256={signature.hex()}\n".encode()
                    )
                at = start + index * 1000
                completed = at + 1000
                if contract >= 5:
                    count = len(range(index % clients, total, clients))
                    at = start + (cutoff - start) * (index // clients) // count
                    completed = start + (cutoff - start) * (index // clients + 1) // count - 1
                admissions.append(f"{id_}\t{at}\n")
                frames.append(
                    f"{id_}\t{status}\t{base64_json(json.loads(body))}\t{at}\t{completed}\t{(completed - at) // 1_000_000}\ttrue\t1,1,1,1,0\n"
                )
            if contract >= 6:
                (dest / "signatures.tsv").write_text(
                    "".join(
                        f"{lane}\t{digest.hexdigest()}\n" for lane, digest in signatures.items()
                    )
                )
        (dest / "window.tsv").write_text(f"{start}\t{cutoff}\t{drain}\n")
        (dest / "admitted.tsv").write_text("".join(admissions))
        (dest / "received.tsv").write_text("".join(frames))
        report = webhook_report if scenario == "webhook" else room_report
        params = (
            {"concurrency": sample["concurrency"]}
            if scenario == "websocket" and contract >= 6
            else {}
        )
        if scenario == "webhook":
            params["verify_signatures"] = contract >= 6
        sample.update(report(path, sec, **params))
        return {
            f.relative_to(path).as_posix(): f.read_bytes()
            for f in dest.glob("*.tsv")
            if f.name not in (CORPUS_FILE, "rooms.tsv")
        }


def time_http_fixture(files, sample, scenario, seed, measured):
    """Populate histograms and exact receipts from one serial schedule on each lane."""
    duration = sample["measured_seconds"] * 10**9
    sizes = download_manifest(seed) if scenario == "download" else ()
    totals = Counter()
    for worker in (1, 2):
        groups = {}
        timings = {}
        for lane in range(worker - 1, len(measured), 2):
            # Leave ten ns idle. The extra download on lane zero crosses cutoff by one ns.
            busy = duration - 10 - int(bool(sizes) and lane == 0)
            q, r = divmod(busy, measured[lane])
            for seq in range(measured[lane]):
                latency = q + int(seq < r)
                bucket = (latency + 9999) // 10000
                totals[bucket] += 1
                groups.setdefault(0, Counter())[bucket] += 1
                if sizes:
                    band = file_band(sizes[cyclic_slot(lane, seq, len(sizes))])
                    groups.setdefault(band, Counter())[bucket] += 1
                timings[lane, seq] = latency
        if scenario in ("upload", "catalog"):
            path = f"worker-{worker}.receipts"
            rewritten = bytearray()
            for row in files[path].split(b"\0"):
                if row:
                    lane, seq, phase, _, body = row.split(b"\t", 4)
                    elapsed = str(timings[int(lane), int(seq)]).encode()
                    rewritten.extend(b"\t".join((lane, seq, phase, elapsed, body)) + b"\0")
            files[path] = bytes(rewritten)
        else:
            path = f"worker-{worker}.window.tsv"
            rows = []
            for row in files[path].decode().splitlines():
                cells = row.split("\t")
                if cells[0] == "measured":
                    bins = groups[int(cells[1])]
                    cells[7] = ",".join(f"{k}={n}" for k, n in sorted(bins.items()))
                rows.append("\t".join(cells))
            files[path] = ("\n".join(rows) + "\n").encode()
    seen = 0
    for bucket, n in sorted(totals.items()):
        seen += n
        if seen * 100 >= 95 * sum(measured):
            sample["p95_ms"] = bucket / 100
            break
    sample["groups"]["measured"].update(
        latency_histogram_us=[[k * 10, n] for k, n in sorted(totals.items())],
        p95_ms=sample["p95_ms"],
    )


def native_window(scenario, sample, at, name, seed, contract=2, methodology=7):
    opening = at
    if methodology == 1:
        at += 10
    elif methodology >= 10:
        at += 4
    seconds = sample["measured_seconds"]
    end = at + seconds
    start, cutoff, drain = (t * 10**9 for t in (at, end, end + 1))
    count = sample["goodput_count"]
    sample.update(
        http_message_bytes=dict(sample["http_message_bytes"]),
        window={"start_ns": start, "cutoff_ns": cutoff, "drain_end_ns": drain},
        issued=count,
        correct=count,
        late_correct=0,
    )
    for edge, stamp in (("target_before", start), ("target_after", drain - 10)):
        sample[edge] = dict(
            sample[edge],
            resource_read_started_ns=stamp,
            monotonic_ns=stamp + 1,
            monotonic_after_ns=stamp + 2,
        )
    if contract >= 4:
        for edge, tick in (("target_before", at), ("target_after", end + 1)):
            sample[edge]["host_cpu_ticks"] = {
                f"cpu{i}": [tick * 100, 0, 0, 0, 0, 0, 0, 0] for i in range(2)
            }
    invocation = phase_span(opening, end + 1)
    invocation["target_roundtrips"] = dict.fromkeys(
        ("start", "end"), {"target_minus_controller_monotonic_bounds_ns": [0, 0]}
    )
    process = {"pid": 9000 + at, "start_time_ticks": at * 100}
    if contract >= 6:
        invocation.update(
            process=process,
            target_roundtrips={
                "start": observed_exchange(opening * 10**9 - 2),
                "end": observed_exchange(drain + 2_000_000),
            },
        )
        for side, key in (("start", "target_before"), ("end", "target_after")):
            exchange = invocation["target_roundtrips"][side]
            sample[key].update(
                monotonic_ns=exchange["target_monotonic_ns"],
                monotonic_after_ns=exchange["target_monotonic_after_ns"],
                utc_ns=exchange["target_utc_ns"],
                resource_read_started_ns=exchange["target_monotonic_ns"] - 4,
            )
    files = {
        "generator-invocation.json": invocation,
        "generator-resources.ndjson": resource_samples(
            at, end, process, frequency=4 if contract >= 6 else 1
        ),
    }
    if methodology == 1:
        connections = sample["concurrency"]
        if scenario == "websocket":
            connections = len(publisher_depths(connections))
        sample["traffic_warmup"] = {
            "start_ns": opening * 10**9,
            "admissions": connections * 3,
            "responses": connections * 3,
            "connect_failures": 0,
            "connections": connections,
        }
        if scenario in ("webhook", "websocket"):
            directory = "measurement/" if scenario == "webhook" else ""
            files[directory + "traffic-warmup.tsv"] = (
                f"{opening * 10**9}\t{connections * 3}\t{connections * 3}\t0\n".encode()
            )
        if scenario == "websocket":
            files["warmup-admitted.tsv"] = b""
        if scenario not in ("webhook", "websocket"):
            sample["traffic_warmup"].update(carry_in_request_bytes=0, carry_in_response_bytes=0)
    elif methodology >= 10:
        connections = sample["concurrency"]
        if scenario == "websocket":
            connections = 1 + 4 * len(publisher_depths(connections))
        proof = {
            "started_ns": opening * 10**9,
            "ready_ns": start,
            "spread_ns": 4 * 10**9,
            "connections": connections,
        }
        sample["connection_warmup"] = proof
        if scenario in ("webhook", "websocket"):
            directory = "measurement/" if scenario == "webhook" else ""
            files[directory + "connection-warmup.tsv"] = (
                "\t".join(str(value) for value in proof.values()) + "\n"
            ).encode()
        else:
            proof.update(attempts=connections, reused_connections=connections)

    if scenario in ("webhook", "websocket"):
        files.update(
            message_fixture(
                scenario, seed, name, sample, start, cutoff, drain, contract, methodology
            )
        )
        if scenario == "websocket" and 4 <= contract < 6:
            files["sender.tsv"] = (
                f"{start}\t{cutoff}\t{cutoff + 500}\t{(cutoff - start) // 10}\t0\t0\n".encode()
            )
    else:
        conns = sample["concurrency"]
        issued = [count // conns + int(n < count % conns) for n in range(conns)]
        sample["generator_resource_limits"] = {"cpu_capacity": 2}
        if contract >= 6:
            sample["http_message_bytes"] = {"upload": count * 220, "download": count * 180}
        if contract >= 4 and scenario in ("json", "upload"):
            sample["fixture_capacity"] = http_templates.capacity(issued, 0, http_recipe(contract))
            if scenario == "json":
                sample["http_message_bytes"]["upload"] = http_templates.admitted_json_bytes(
                    window_seed(seed, Path(name)), issued
                ) + count * (220 if contract >= 6 else 100)
        files["zrk.json"] = {
            "config": {"launched": conns},
            "errors": {"connect": 0},
            "closed_window": {
                **sample["window"],
                "cpu_start": {"monotonic_ns": start, "process_ns": 0},
                "cpu_cutoff": {"monotonic_ns": cutoff, "process_ns": (cutoff - start) // 5},
                "measured_max_lua_worker_ns": (cutoff - start) // 10,
                "schema": 3,
                "drain_complete": True,
                "issued": count,
                "issued_by_connection": issued,
                "measured": {**dict.fromkeys(TERMINALS, 0), "responses": count},
                "drain": dict.fromkeys(TERMINALS, 0),
                **dict.fromkeys(
                    (
                        "outstanding_at_cutoff",
                        "unresolved_after_drain",
                        "cancellations",
                        "after_drain",
                        "watchdog_unavailable",
                        "input_exhausted_connections",
                    ),
                    0,
                ),
                "admitted_request_bytes": sample["http_message_bytes"]["upload"],
                "measured_response_bytes": sample["http_message_bytes"]["download"],
            },
        }
        if methodology >= 10:
            files["zrk.json"]["closed_window"]["connection_warmup"] = sample[
                "connection_warmup"
            ].copy()
        deferred = scenario in ("upload", "catalog")
        sample["p95_ms"] = 0.01
        sample["groups"] = {
            "measured": {
                "latency_samples": count,
                "latency_histogram_us": [[10, count]],
                "p95_ms": 0.01,
            },
            "drain": {"latency_samples": 0, "latency_histogram_us": [], "p95_ms": None},
        }
        if scenario == "upload":
            files["files-on-disk.tsv"] = b""
        response_size = 100 if contract >= 6 and scenario == "json" else 3
        for worker in (1, 2):
            responses = sum(issued[worker - 1 :: 2])
            row = (0, responses) if deferred else (responses, 0)
            if deferred:
                receipts, stored = native_http_receipts(
                    scenario,
                    seed,
                    name,
                    worker,
                    issued,
                    recipe=(
                        http_recipe(contract) if contract >= 4 and scenario == "upload" else None
                    ),
                )
                files[f"worker-{worker}.receipts"] = receipts
                if stored:
                    files["files-on-disk.tsv"] += stored
            histogram = "" if deferred else f"1={responses}"
            payload_bytes = 0 if deferred else responses * response_size
            files[f"worker-{worker}.window.tsv"] = (
                f"measured\t0\t{row[0]}\t0\t{row[1]}\t{payload_bytes}\t{payload_bytes}\t{histogram}\t\n"
                "drain\t0\t0\t0\t0\t0\t0\t\t\n"
            ).encode()
        if contract >= 6:
            transport = files["zrk.json"]["closed_window"]
            transport["schema"] = 5 if methodology == 1 else 4
            if methodology == 1:
                proof = {**sample["traffic_warmup"], "active": [True] * conns}
                del proof["connections"]
                transport["traffic_warmup"] = proof
            transport["occupancy_by_connection"] = [
                {"idle_ns": 10, "longest_gap_ns": 10, "through_cutoff": True} for _ in issued
            ]
            sample["client_load"] = {
                "configured": conns,
                "active": conns,
                "qualified": True,
                "max_idle_share": 10 / (cutoff - start),
                "max_idle_gap_ns": 10,
            }
            transport.update(
                measured_response_body_bytes=count * response_size,
                drain_response_bytes=0,
                drain_response_body_bytes=0,
            )
        measured = issued.copy()
        if scenario == "download":
            download_fixture(files, sample, seed, issued)
        if contract >= 6:
            time_http_fixture(files, sample, scenario, seed, measured)
        if deferred:
            transport = files["zrk.json"]["closed_window"]
            saved = files.get("files-on-disk.tsv", b"").splitlines()
            upload = sum(int(line.split(b"\t")[1]) for line in saved) + count * (
                1024 if contract >= 6 else 512
            )
            download = (
                sum(len(file) for name, file in files.items() if name.endswith(".receipts"))
                + count * 128
            )
            if contract >= 6:
                transport["measured_response_body_bytes"] = sum(
                    len(row.split(b"\t", 4)[4])
                    for name, file in files.items()
                    if name.endswith(".receipts")
                    for row in file.split(b"\0")
                    if row
                )
            transport.update(admitted_request_bytes=upload, measured_response_bytes=download)
            sample["http_message_bytes"] = {"upload": upload, "download": download}
    return files


def with_phase_markers(journal, entries, *, queued=None):
    rows = [json.loads(line) for line in journal.splitlines()]
    if queued is not None:
        for row in rows:
            row["values"]["server_receive_queue"] = [int(queued), 4]
    for path, window in entries.items():
        if not path.endswith("/window.json"):
            continue
        phase = "warmup" if "/warmup" in path else "measurement"
        for side, key in (("start", "target_before"), ("end", "target_after")):
            sample = window[key]
            rows.append(
                {
                    "kind": "phase",
                    "phase": f"{phase}-{side}",
                    "clock": {"monotonic_ns": sample["resource_read_started_ns"] + 1},
                    "sample_finished_monotonic_ns": sample["monotonic_ns"] - 1,
                    "clock_ticks_per_second": 100,
                    "values": {
                        "workload_process": {k: sample[k] for k in ("pid", "start_time_ticks")},
                        "host_cpu_ticks": sample["host_cpu_ticks"],
                    },
                }
            )
    rows.sort(key=lambda row: row["clock"]["monotonic_ns"])
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def bundle_fixture(directory, adapter, role):
    directory.mkdir(exist_ok=True)
    metadata = {}
    files = {"LICENSE": b"license"}
    if role == "candidate":
        files.update({"app.jar": b"candidate", "lib/dep.jar": b"dep"})
        metadata.update(classpath=["app.jar", "lib/dep.jar"], java_runtime_version=JDK_BUILD)
    else:
        wheel = "aiohttp-7.0.0-cp315-cp315-linux_x86_64.whl"
        files.update(
            {"app.py": b"control", "requirements.lock": b"lock", f"wheels/{wheel}": b"wheel"}
        )
        row = f"{hashlib.sha256(b'wheel').hexdigest()}  {wheel}\n"
        metadata["wheelhouse_sha256"] = hashlib.sha256(row.encode()).hexdigest()
    manifest = {
        "schema": 1,
        "server": adapter,
        "version": "7.0.0",
        "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        **metadata,
    }
    path = directory / f"{role}.tar.gz"
    path.write_bytes(packed({"manifest.json": manifest, **files}, prefix=""))
    return {"bundle_bytes": path.stat().st_size, "bundle_sha256": sha256_file(path)}, manifest


def fixture_cases(revision):
    from harness.conformance_evidence import CASE_LIST, read_case_list
    from harness.runtime import ROOT

    assert revision == REVISION
    return read_case_list((ROOT / CASE_LIST).read_text())


def target_check_reports(cycle):
    from xml.etree import ElementTree as ET

    from harness.conformance_evidence import JAVA_STORAGE
    from harness.verify import check_suite_name

    cases = fixture_cases(REVISION)
    # Native audit format captured from three reads of the new file and two of the startup file.
    ledger = b"".join(
        f"dl-{idx:020x}.bin\t{offset * 2}\t{size}\n".encode()
        for offset, (idx, size) in enumerate([(1, 66661)] * 3 + [(2, 15013)] * 2)
    )
    docs = {"download-audit/file-reads.tsv": ledger}
    for path, kind in (("conformance", "full-conformance"), ("download-audit", "download-audit")):
        selected = sorted(
            case
            for case in cases
            if kind == "full-conformance" or case[0].endswith(".test_download")
        )
        root = ET.Element("testsuites")
        skips = JAVA_STORAGE.intersection(selected) if cycle["language"] == "python" else set()
        suite = ET.SubElement(
            root,
            "testsuite",
            name=check_suite_name(cycle, kind),
            tests=str(len(selected)),
            skipped=str(len(skips)),
            errors="0",
            failures="0",
            hostname="private-target-name",
        )
        if kind == "download-audit":
            props = ET.SubElement(suite, "properties")
            ET.SubElement(
                props,
                "property",
                name="file_reads_sha256",
                value=hashlib.sha256(ledger).hexdigest(),
            )
        for module, name in selected:
            testcase = ET.SubElement(suite, "testcase", classname=module, name=name)
            if (module, name) in skips:
                ET.SubElement(testcase, "skipped", type="pytest.skip")
        docs[f"{path}/results.xml"] = ET.tostring(root)
    return docs


def reference_fixture(base, reference):
    start = base * 10**9
    reference = {**reference, "target_boot_sha256": "a" * 64}
    cursor = start + 1_000_000

    def sample_stage(values):
        nonlocal cursor
        begin = cursor
        warmup = values[0]
        cursor += sum(values) + warmup + 120_000
        return {"start_ns": begin, "end_ns": cursor, "warmup_ns": warmup}

    reference["target_cpu_stages"] = {
        key: sample_stage(values) for key, values in reference["target_cpu"].items()
    }
    reference["target_request"] = {"start_ns": start, "end_ns": cursor + 1_000_000}
    cursor += 2_000_000
    reference["payload_stages"] = {key: sample_stage(reference[key]) for key in ("small", "bulk")}
    transfers = {}
    for key, reading in reference["transfer"].items():
        begin = cursor + 50_000_000
        end = begin + reading["elapsed_ns"]
        transfers[key] = {**reading, "warmup_start_ns": cursor, "start_ns": begin, "end_ns": end}
        cursor = end
    reference["transfer"] = transfers
    reference["generator_cpu_stages"] = {
        key: sample_stage(values) for key, values in reference["generator_cpu"].items()
    }
    return reference


def cycle_artifacts(
    root,
    *,
    probes=(100, 100),
    edit=None,
    through=6,
    bundles=False,
    contract=None,
    manifest=False,
    methodology=1,
    queued=True,
):
    if methodology == 1:
        contract = 6
    bundles = bundles or contract in (3, 4, 5, 6)
    contract = contract or (3 if bundles else 2)
    directory, original, _ = evidence_tree(root / "legacy", versioned=True)
    source = unpack(original.read_bytes())
    target = unpack(source["remote-target.tar.gz"])
    host = json.loads(source["generator-host.json"])
    host["github_actions"] = {"environment": "github-hosted", "label": "ubuntu-24.04"}
    if contract >= 6:
        host["boot_id_sha256"] = "e" * 64
    startup = json.loads(target["target/startup.ndjson"])
    target["target/startup.ndjson"] = {
        **startup,
        "attempt": 1,
        "resource_scope": "adapter PID and its threads",
    }
    builds = {
        key: hashlib.sha256(target[name]).hexdigest()
        for key, name in (
            ("build_sha256", "application-build.sha256"),
            ("dependencies_sha256", "runtime-artifacts.txt"),
        )
    }
    reference = {
        "small": [100_000] * 5,
        "bulk": [1000] * 5,
        "generator_cpu": [10] * 5,
        "target_cpu": {"0": [10] * 5, "1": [10] * 5},
        "transfer": {
            key: {"verified_bytes": 240 * 1024**2, "elapsed_ns": 5_000_000_000, "streams": 4}
            for key in ("upload", "download")
        },
    }
    if contract >= 4:
        reference["generator_cpu"] = {str(cpu): [10] * 5 for cpu in (0, 1)}
    if contract >= 6:
        reference.update(
            bulk=[1_000_000] * 5,
            generator_cpu={str(i): [8_000_000] * 5 for i in (0, 1)},
            target_cpu={str(i): [8_000_000] * 5 for i in (0, 1)},
        )
    if bundles:
        reference["target_environment"] = {"kernel": host["kernel"], "packages_sha256": "d" * 64}
    profile = {
        "concurrency": 4,
        "seconds": 10,
        "warmup_seconds": 10,
        "later_warmup_seconds": 5,
        "load_cpus": [0, 1],
        "launches": 6,
        "repeat": 1,
    }
    cohort = {
        "revision": REVISION,
        "github_run_id": "128",
        "github_run_attempt": "2",
        "methodology_version": methodology,
        "methodology_sha256": "a" * 64,
        "harness_revision": "b" * 64,
        "adapters": [ADAPTER],
        "server_roster": [SERVER],
        "load_profiles": {
            k: {**profile, **({"fixture_rate": 8} if methodology < 8 and k != "health" else {})}
            for k in SCENARIOS
        },
        "seeds": {key: f"{i:032x}" for i, key in enumerate(SCENARIOS)},
        "order_seed": "c" * 32,
        "prepared_builds": {SERVER: builds, CONTROL_ID: builds},
        "launches": [],
        "reference_path": {"before": reference, "after": reference},
    }
    if contract >= 6:
        for selected in cohort["load_profiles"].values():
            selected.update(max_client_idle_percent=20, max_client_idle_gap_ns=250_000_000)
    if contract >= 4:
        for scenario in ("json", "upload"):
            cohort["load_profiles"][scenario]["fixture_recipe"] = http_recipe(contract)
        for scenario in ("webhook", "websocket"):
            cohort["load_profiles"][scenario]["fixture_recipe"] = message_recipe(
                contract, scenario, methodology
            )
    if methodology == 1 or methodology >= 9:
        reference["small"] = [10_000_000] * 5
        cohort["socket_capacity"] = {"first_port": 32768, "last_port": 32783, "descriptors": None}
        cohort["load_profiles"] = workload_settings(profile["load_cpus"], cohort["socket_capacity"])
    manifests = {}
    if bundles:
        cohort["target_contract_version"] = contract
        cohort["jdk_build"] = JDK_BUILD
        cohort["jdk_release"] = {
            "build": JDK_BUILD,
            "major": 27,
            "packages": {
                arch: {"url": "https://example.org/jdk.tar.gz", "sha256": "f" * 64}
                for arch in ("x86_64", "aarch64")
            },
        }
        target["runtime-jdk.json"] = {
            "build": JDK_BUILD,
            "architecture": host["architecture"],
            "archive_sha256": "f" * 64,
        }
        for role, adapter in (("candidate", SERVER), ("control", CONTROL_ID)):
            descriptor, manifests[adapter] = bundle_fixture(
                root / "benchmark-bundles-2", adapter, role
            )
            inner = dict(builds)
            if contract >= 6:
                files = manifests[adapter]["files"]
                app, deps = (
                    (["app.jar"], ["lib/dep.jar"])
                    if role == "candidate"
                    else (["app.py"], sorted(name for name in files if name.startswith("wheels/")))
                )
                for field, names in (("build_sha256", app), ("dependencies_sha256", deps)):
                    body = "".join(f"{files[name]}  {name}\n" for name in names).encode()
                    inner[field] = hashlib.sha256(body).hexdigest()
            cohort["prepared_builds"][adapter] = {**inner, **descriptor}
    driver_record = {
        "build": {
            "java": JAVA_VERSION_OUTPUT if bundles else "fixture JDK",
            "sources": dict(GATLING_SOURCES),
            "classes": {
                "bench/runner/RoomPeak.class": "b" * 64,
                "bench/runner/WebhookSimulation.class": "c" * 64,
            },
            "jars": [["fixture.jar", "c" * 64]],
        }
    }
    if contract >= 6:
        proof = root / "benchmark-driver-2/generator.json"
        proof.parent.mkdir()
        write_json(proof, driver_record)
    if methodology == 1 or methodology >= 9:
        phases = {
            "reference_before": phase_span(0, 11),
            "stage": phase_span(11, 12),
            "prepare": phase_span(12, 13),
        }
    else:
        phases = {
            "stage": phase_span(0, 1),
            "prepare": phase_span(1, 2),
            "reference_before": phase_span(2, 3),
        }
    for i in range(through + 1):
        order = cycle_order(cohort["order_seed"], i)
        launch = {"launch": i, "order": order, "exit_code": 0}
        cohort["launches"].append(launch)
        stage = "control" if i == 0 else f"launch-{i}"
        directory = root / f"benchmark-cycle-2-{stage}"
        path = directory / stage / "evidence.tar.gz"
        path.parent.mkdir(parents=True)
        start = 20 + i * 400
        phases[stage] = phase_span(start, start + 360)
        phases[f"checkpoint-{stage}"] = phase_span(start + 360, start + 361)
        cohort["phases"] = {**phases, "reference_after": phase_span(start + 361, start + 362)}
        if contract >= 6:
            for side, base in (
                ("before", 0 if methodology == 1 or methodology >= 9 else 2),
                ("after", start + 361),
            ):
                cohort["phases"]["reference_" + side] = phase_span(base, base + 11)
                cohort["reference_path"][side] = reference_fixture(base, reference)
        workload_starts = {key: start + 5 + pos * 50 for pos, key in enumerate(order)}
        probe_starts = {}
        if bundles and methodology == 7 and i in (2, 5):
            workload_starts = {key: start + 5 + pos * 25 for pos, key in enumerate(order)}
            probe_starts = {key: start + 185 + pos * 23 for pos, key in enumerate(order)}
        run_id = f"{i:032x}"
        pid = 1500 + i
        adapter = CONTROL_ID if i == 0 else SERVER
        target["target/startup.ndjson"].update(pid=pid)
        target["target/startup.ndjson"]["resources"].update(pid=pid, start_time_ticks=1000 + i)
        target["target/cycle.json"] = {
            "contract_version": 2,
            **({"isolation": "separate-uid-v1"} if contract >= 4 else {}),
            "run_id": run_id,
            "revision": REVISION,
            "language": adapter.split("/")[0],
            "adapter": adapter.split("/")[1],
            "launch": i,
            "order": order,
            "seeds": cohort["seeds"],
            **builds,
            "pid": pid,
            "phases": [
                {
                    "name": name,
                    "started_utc_ns": 12,
                    "finished_utc_ns": 11,
                    "started_monotonic_ns": index * 10,
                    "finished_monotonic_ns": index * 10 + 1,
                    "status": "passed",
                }
                for index, name in enumerate(
                    ["fixtures"]
                    + (["full-conformance", "download-audit"] if i < 2 else [])
                    + ["startup", "preflight", "postflight", "shutdown"]
                )
            ],
        }
        if contract >= 6:
            for span in target["target/cycle.json"]["phases"]:
                if span["name"] not in ("postflight", "shutdown"):
                    for key in ("started_monotonic_ns", "finished_monotonic_ns"):
                        span[key] += start * 10**9
        record = target["target/startup.ndjson"]
        phase = next(p for p in target["target/cycle.json"]["phases"] if p["name"] == "startup")
        begin = phase["started_monotonic_ns"]
        phase["finished_monotonic_ns"] = begin + 12
        preflight = next(
            p for p in target["target/cycle.json"]["phases"] if p["name"] == "preflight"
        )
        preflight.update(started_monotonic_ns=begin + 13, finished_monotonic_ns=begin + 14)
        payload, expected = startup_events(cohort["seeds"]["json"], 1)
        body = json.dumps(expected).encode()
        record.update(
            clock="CLOCK_MONOTONIC",
            launch_ns=begin,
            health_ns=begin + 5,
            health_elapsed_ns=5,
            representative_ns=begin + 10,
            representative_elapsed_ns=10,
            ready_ns=begin + 10,
            readiness_elapsed_ns=10,
            readiness_probe="events",
            deadline_ns=begin + STARTUP_TIMEOUT_NS,
            representative_request={
                "method": "POST",
                "path": "/events",
                "content_type": "application/json",
                "body_hex": payload.hex(),
                "expected_status": 200,
                "expected_json": expected,
            },
            representative_response={
                "status": 200,
                "headers": [["Content-Type", "application/json"], ["Cache-Control", "no-store"]],
                "body_bytes": len(body),
                "body_prefix_hex": body.hex(),
            },
        )
        record["resources"].update(
            rss_kib=8, sample_started_ns=begin + 10, sample_finished_ns=begin + 11
        )
        if contract >= 6:
            ready = begin + 100_000_000
            record.update(
                ready_ns=ready,
                representative_ns=ready,
                representative_elapsed_ns=100_000_000,
                readiness_elapsed_ns=100_000_000,
            )
            record["resources"].update(
                sample_started_ns=ready, sample_finished_ns=ready + 1, clock_ticks_per_second=100
            )
            phase["finished_monotonic_ns"] = ready + 2
            preflight.update(started_monotonic_ns=ready + 3, finished_monotonic_ns=ready + 4)
        for span in target["target/cycle.json"]["phases"]:
            if span["name"] in ("postflight", "shutdown"):
                for key in ("started_monotonic_ns", "finished_monotonic_ns"):
                    span[key] += (start + (357 if contract >= 6 else 400)) * 10**9
        deployment = {**json.loads(source["remote-target.json"]), "run_id": run_id}
        if bundles:
            prepared = cohort["prepared_builds"][adapter]
            if contract >= 6:
                files = manifests[adapter]["files"]
                app = "app.py" if i == 0 else "app.jar"
                deps = sorted(name for name in files if name.startswith(("lib/", "wheels/")))
                target["application-build.sha256"] = f"{files[app]}  {app}\n".encode()
                target["runtime-artifacts.txt"] = "".join(
                    f"{files[k]}  {k}\n" for k in deps
                ).encode()
                for key in ("build_sha256", "dependencies_sha256"):
                    deployment[key] = prepared[key]
                    target["target/cycle.json"][key] = prepared[key]
            package = {key: prepared[key] for key in ("bundle_bytes", "bundle_sha256")}
            deployment.update(contract_version=contract, **package)
            target["target/cycle.json"].update(contract_version=contract, **package)
            target["bundle.json"] = {"package_sha256": package["bundle_sha256"]}
            if i and isinstance(target["runtime-profile.json"], bytes):
                target["runtime-profile.json"] = {
                    **json.loads(target["runtime-profile.json"]),
                    "version": JAVA_VERSION_OUTPUT,
                }
            if i == 0:
                target["bundle.json"]["wheelhouse_sha256"] = manifests[adapter]["wheelhouse_sha256"]
        if bundles:
            target["target/target-resources.ndjson"] = resource_samples(
                start, start + 360, frequency=4 if contract >= 6 else 1
            )
        if contract == 6 and i < 2:
            target.update(target_check_reports(target["target/cycle.json"]))
        elif i == 2:
            for name in (
                "conformance/results.xml",
                "download-audit/results.xml",
                "download-audit/file-reads.tsv",
            ):
                target.pop(name, None)
        entries = {
            "launch.json": {
                **launch,
                "order_seed": cohort["order_seed"],
                "phases": {
                    "session": phase_span(start + 1, start + 359),
                    "workloads": {
                        key: phase_span(at, at + (24 if probe_starts else 45))
                        for key, at in workload_starts.items()
                    },
                },
            },
            "generator-host.json": host,
            "remote-target.json": deployment,
            "remote-target.tar.gz": packed(target),
        }
        if probe_starts:
            entries["launch.json"]["phases"]["probes"] = {
                key: phase_span(at, at + 20) for key, at in probe_starts.items()
            }
        for scenario in order:
            prefix = f"workloads/{scenario}/"
            adapter = CONTROL_ID if i == 0 else SERVER
            seconds = 10 if methodology == 1 or i else 5
            warmup = 10 if methodology == 1 or i and order[0] == scenario else 5
            if scenario in ("webhook", "websocket"):
                entries[prefix + "generator.json"] = json.loads(json.dumps(driver_record))
            else:
                entries[prefix + "generator-build.json"] = {
                    **ZRK_BUILD,
                    "window_schema": 5 if methodology == 1 else 4 if contract >= 6 else 3,
                }
            entries[prefix + "profile.json"] = {
                "scenario": scenario,
                **(
                    {"fixture_rate": 1 if scenario == "health" else 8}
                    if 7 <= methodology < 8
                    else {}
                ),
                "adapter": adapter,
                "target_mode": "external",
                "generator": {"webhook": "Gatling 3.16.1", "websocket": "JDK WebSocket client"}.get(
                    scenario, ZRK_BUILD["zrk"]
                ),
                "workers": None if scenario in ("webhook", "websocket") else 2,
                "seconds": seconds,
                "warmup_seconds": warmup,
                "repetitions": 1,
                "load_cpus": [0, 1],
                "concurrency": 4,
                "seed": cohort["seeds"][scenario],
            }
            if contract >= 6:
                configured = cohort["load_profiles"][scenario]
                entries[prefix + "profile.json"].update(
                    max_client_idle_percent=configured["max_client_idle_percent"],
                    max_client_idle_gap_ns=configured["max_client_idle_gap_ns"],
                )
            if contract >= 4 and scenario in ("json", "upload"):
                entries[prefix + "profile.json"]["fixture_recipe"] = http_recipe(contract)
            if contract >= 4 and scenario in ("webhook", "websocket"):
                entries[prefix + "profile.json"]["fixture_recipe"] = message_recipe(
                    contract, scenario, methodology
                )
            baseline_rate = fixture_goodput(scenario, contract)
            entries[prefix + "result.json"] = {
                "status": "measured",
                "median_goodput": baseline_rate,
                "warmups": []
                if methodology == 1
                else [{"verdict": "pass", "evidence": "windows/warmup-1/window.json"}],
                "windows": [{"verdict": "pass", "goodput": baseline_rate, "evidence": WINDOW}],
            }
            entries[prefix + "generator-host.json"] = host
            traffic = {"upload": 2_000, "download": 3_000}
            sample = {
                "verdict": "pass",
                "generator_busy": 0.1,
                "concurrency": 4,
                "measured_seconds": seconds,
                "goodput": baseline_rate,
                "goodput_count": int(baseline_rate * seconds),
                "estimated_transfer_bytes": traffic,
                "http_message_bytes": traffic,
                "groups": {"acknowledgments": {"correct": 100 * seconds}},
            }
            if scenario not in ("webhook", "websocket"):
                sample.update(measurement_cpu_share_upper_bound=0.1, verification_thread_share=0.1)
            for field, ticks in [("target_before", 0), ("target_after", 100)]:
                sample[field] = {
                    "allocated_cpus": [0, 1],
                    "pid": pid,
                    "start_time_ticks": 1000 + i,
                    "host_cpu_ticks": {
                        cpu: [ticks, 0, 0, 0, 0, 0, 0, 0] for cpu in ("cpu0", "cpu1")
                    },
                }
            entries[prefix + WINDOW] = sample
            if methodology != 1:
                entries[prefix + "windows/warmup-1/window.json"] = {
                    **sample,
                    "measured_seconds": warmup,
                    "goodput_count": int(baseline_rate * warmup),
                }
            if methodology == 7 and i in (2, 5):
                rate = probes[0 if i == 2 else 1] if scenario == "health" else baseline_rate
                entries[prefix + "windows/probe-1/window.json"] = {
                    **sample,
                    "concurrency": 8,
                    "goodput": rate,
                    "goodput_count": int(rate * seconds),
                }
                entries[prefix + "windows/warmup-probe-1/window.json"] = {
                    **sample,
                    "concurrency": 8,
                    "measured_seconds": 5,
                    "goodput_count": int(baseline_rate * 5),
                }
            at = workload_starts[scenario]
            for name in ("warmup-1", "measurement-1", "warmup-probe-1", "probe-1"):
                if name == "warmup-probe-1" and probe_starts:
                    at = probe_starts[scenario]
                directory_name = prefix + f"windows/{name}/"
                if sample_window := entries.get(directory_name + "window.json"):
                    end = (
                        at
                        + sample_window["measured_seconds"]
                        + (11 if methodology == 1 else 5 if methodology >= 10 else 1)
                    )
                    entries[directory_name + "phase.json"] = phase_span(at, end)
                    for file, value in native_window(
                        scenario,
                        sample_window,
                        at,
                        name,
                        cohort["seeds"][scenario],
                        contract,
                        methodology,
                    ).items():
                        entries[directory_name + file] = value
                    at = end + int(contract >= 6)
        if contract >= 6:
            journal = "target/target-resources.ndjson"
            target[journal] = with_phase_markers(
                target[journal],
                entries,
                queued=queued if methodology == 1 or methodology >= 8 else None,
            )
            entries["remote-target.tar.gz"] = packed(target)
        if edit:
            for scenario in order:
                edit(i, scenario, entries, f"workloads/{scenario}/")
        launch["exit_code"] = entries["launch.json"]["exit_code"]
        path.write_bytes(packed(entries))
        path.with_suffix(".gz.sha256").write_text(f"{sha256_file(path)}  evidence.tar.gz\n")
        write_json(directory / "cohort.json", cohort)
        write_json(
            directory / "generator-host.json",
            {**host, "by_workload": dict.fromkeys(SCENARIOS, host)},
        )
    if manifest:
        final = root / "benchmark-cycle-2-manifest"
        final.mkdir()
        for name in ("cohort.json", "generator-host.json"):
            (final / name).write_bytes((directory / name).read_bytes())
    return cohort


def qualify_snapshot(snapshot):
    from harness.scoring import comparison_inputs

    contract = snapshot["cycle"].get("target_contract_version", 2)
    policy = snapshot["scoring"]
    policy["methodology_version"] = snapshot["methodology_version"]
    small_reference = 10_000_000 if snapshot["methodology_version"] in (1, 9, 10) else 100_000
    snapshot["conclusion"] = "success"
    if contract == 6:
        snapshot["outcomes"] = {**snapshot.get("outcomes", {}), "measurement": "success"}
    qualification = {
        "harness_revision": snapshot["harness_revision"],
        "comparison_inputs_sha256": comparison_inputs(snapshot),
        "minimum_launches": 6,
        "target_capability": snapshot["target_capability"],
        "anchor_goodput": {
            k: [fixture_goodput(k, contract) * 0.99, fixture_goodput(k, contract) * 1.01]
            for k in SCENARIOS
        },
        "reference_duration_ns": {
            "small": [small_reference - 1, small_reference + 1],
            "bulk": [999_999, 1_000_001] if contract >= 6 else [999, 1001],
            "target_cpu": [7_999_999, 8_000_001] if contract >= 6 else [9, 11],
            "generator_cpu": [7_999_999, 8_000_001] if contract >= 6 else [9, 11],
        },
        "references": {
            "workloads": {k: fixture_goodput(k, contract) for k in SCENARIOS},
            "startup": {
                "readiness_elapsed_ns": 100_000_000 if contract >= 6 else 10,
                "cpu_seconds": 0.1,
                "peak_rss_kib": 9,
            },
        },
        "runner_profiles": dict.fromkeys(
            SCENARIOS, {"architecture": "x86_64", "cpu_capacity": 2, "label": "ubuntu-24.04"}
        ),
    }
    control = snapshot["scenarios"]["health"]["anchor"]["before"]
    qualification["anchor_build"] = {
        key: control[key] for key in ("id", "build_sha256", "dependencies_sha256")
    }
    if bundles := snapshot.get("bundles"):
        qualification["anchor_build"]["wheelhouse_sha256"] = bundles["control"]["wheelhouse_sha256"]
    qualification["load_profiles"] = {}
    for key, scenario in snapshot["scenarios"].items():
        profile = scenario["load_profile"].copy()
        profile["load_cores"] = len(profile.pop("load_cpus"))
        qualification["load_profiles"][key] = profile
    policy["qualification"] = qualification


if __name__ == "__main__":
    with TemporaryDirectory() as temporary, measured_fixture_tree():
        root = Path(temporary)
        cycle = root / "cycle-input"
        cycle_artifacts(cycle, contract=6)
        restore_checkpoints(cycle, 2)
        measured = {
            **RUN,
            "conclusion": "success",
            "target_contract_version": 6,
            "outcomes": {"measurement": "success", "cleanup": "success"},
        }
        research = root / "research"
        build_snapshot(
            cycle, research, measured, read_json(Path("site/scoring.json")), main_sequence=5
        )
        reference = read_json(research / "snapshot.json")
        qualify_snapshot(reference)
        policy = reference["scoring"]
        policy["qualification"]["anchor_build"]["wheelhouse_sha256"] = reference["bundles"][
            "control"
        ]["wheelhouse_sha256"]
        build_snapshot(cycle, root / "release-cycle", measured, policy, main_sequence=5)
        write_json(Path(sys.argv[1]), [read_json(root / "release-cycle/snapshot.json")])
