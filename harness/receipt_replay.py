"""Reconcile private native records against the seeded workload before publication."""

import hashlib
import json
import math
import re
import shutil
import tarfile
from bisect import bisect_left
from collections import Counter
from functools import lru_cache
from itertools import combinations
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.client_load import IdleLimits
from harness.corpus import (
    CORPUS_FILE,
    FILES,
    catalog_corpus,
    catalog_fixture,
    iter_rows,
    plan,
    read_rows,
    webhook_corpus,
    websocket_corpus,
)
from harness.http import assert_json
from harness.http_templates import RECIPES, expected_upload
from harness.http_window import (
    PHASES,
    TrafficEvidenceError,
    Verification,
    cyclic_slot,
    file_band,
    keyed_receipts,
    read_transport,
    shard_slot,
    verify_response_bytes,
)
from harness.message_templates import RECIPES as MESSAGE_RECIPES
from harness.message_templates import prepare_templates
from harness.peak import window_seed
from harness.peak_http import upload_bytes, verify_request_bytes
from harness.peak_messages import room_report, signing_key, webhook_report


class HistogramTail:
    """Cumulative duration for the shortest or longest N measured responses."""

    def __init__(self, histogram, *, longest):
        self.counts = [0]
        self.times = [0]
        self.durations = [0]
        for bucket, count in sorted(histogram.items(), reverse=longest):
            duration = max(0, bucket * 10_000 - (0 if longest else 9_999))
            self.counts.append(self.counts[-1] + count)
            self.times.append(self.times[-1] + count * duration)
            self.durations.append(duration)

    def time_for(self, count):
        index = bisect_left(self.counts, count)
        return self.times[index] - (self.counts[index] - count) * self.durations[index]


class MeasuredDurations:
    def __init__(self, histogram):
        self.shortest = HistogramTail(histogram, longest=False)
        self.longest = HistogramTail(histogram, longest=True)
        self.buckets = sorted(histogram)

    def can_fit(self, count, low, high):
        if not 0 <= count <= self.shortest.counts[-1] or low > high:
            return False
        if count == 1:
            # A single completion must land in an observed bucket, even in a sparse histogram.
            index = bisect_left(self.buckets, (low + 9_999) // 10_000)
            return (
                index < len(self.buckets) and max(0, self.buckets[index] * 10_000 - 9_999) <= high
            )
        return self.shortest.time_for(count) <= high and low <= self.longest.time_for(count)


def verify_connection_times(evidence, transport, worker, workers, drain_ids):
    measured = evidence["measured", 0]
    late = evidence["drain", 0]
    issued = transport["issued_by_connection"]
    lanes = range(worker - 1, len(issued), workers)
    if measured.correct + late.correct != sum(issued[lane] for lane in lanes):
        # The response and transport checks handle incomplete or incorrect requests.
        return
    times = MeasuredDurations(measured.latency)
    duration = transport["cutoff_ns"] - transport["start_ns"]
    drain = transport["drain_end_ns"] - transport["cutoff_ns"]
    late_low = max(1, min(late.latency, default=0) * 10_000 - 9_999 - drain + 1)
    late_high = min(duration, max(late.latency, default=0) * 10_000)
    required = possible = 0
    for lane in lanes:
        count = issued[lane]
        busy = duration - transport["occupancy_by_connection"][lane]["idle_ns"]
        normal = (drain_ids is None or lane not in drain_ids) and times.can_fit(count, busy, busy)
        drained = (
            (drain_ids is None or lane in drain_ids)
            and late_low <= late_high
            and times.can_fit(count - 1, busy - late_high, busy - late_low)
        )
        if not (normal or drained):
            raise TrafficEvidenceError(
                "http_connection_time_mismatch",
                "HTTP admissions cannot fit this connection's occupied time",
            )
        required += not normal
        possible += drained
    if not required <= late.correct <= possible:
        raise TrafficEvidenceError(
            "http_connection_time_mismatch",
            "Occupied connection times disagree with the drain count",
        )


@lru_cache(maxsize=32)
def download_sizes(seed):
    return tuple(row.size for row in plan(seed, 128, 128, 0, FILES, 64))[:128]


def download_drain_connections(worker, workers, issued, records):
    drain = set()
    for line in records.splitlines():
        connection, sequence = map(int, line.split(b"\t"))
        if (
            not 0 <= connection < len(issued)
            or connection % workers != worker - 1
            or connection in drain
            or sequence < 0
            or sequence + 1 != issued[connection]
        ):
            raise ValueError("Invalid drained download identity")
        drain.add(connection)
    return drain


def download_size_counts(sizes, worker, workers, issued, drain):
    expected = {phase: Counter() for phase in PHASES}
    cycles = 0
    for connection in range(worker - 1, len(issued), workers):
        measured = issued[connection] - int(connection in drain)
        periods, tail = divmod(measured, len(sizes))
        cycles += periods
        for i in range(tail):
            expected["measured"][sizes[cyclic_slot(connection, i, len(sizes))]] += 1
        if connection in drain:
            expected["drain"][sizes[cyclic_slot(connection, measured, len(sizes))]] += 1
    for size in sizes:
        expected["measured"][size] += cycles
    return expected


def download_band_counts(counts):
    requests, payload = Counter(), Counter()
    for size, n in counts.items():
        for bucket in (0, file_band(size)):
            requests[bucket] += n
            payload[bucket] += n * size
    return requests, payload


def legacy_download_drain(sizes, worker, workers, issued, rows):
    """Recover a phase split consistent with each band's count and exact byte total."""
    possible = {}
    for connection in range(worker - 1, len(issued), workers):
        if issued[connection]:
            size = sizes[cyclic_slot(connection, issued[connection] - 1, len(sizes))]
            possible.setdefault(file_band(size), []).append((connection, size))
    drain = set()
    for (phase, band), row in rows.items():
        if phase != "drain" or not band or not row.correct:
            continue
        options = possible.get(band, [])
        # Older transcripts omit drain IDs. Leave the window unverified when
        # reconstructing them would require an unbounded combinatorial search.
        if row.correct > len(options) or math.comb(len(options), row.correct) > 4096:
            raise ValueError("Cannot establish the legacy download drain from its counters")
        match = next(
            (
                choice
                for choice in combinations(options, row.correct)
                if sum(size for _, size in choice) == row.payload_bytes
            ),
            None,
        )
        if match is None:
            raise ValueError("Legacy download drain bytes differ from the seeded files")
        drain.update(connection for connection, _ in match)
    return drain


def verified_download_drain(seed, worker, workers, issued, drain_ids, rows):
    sizes = download_sizes(seed)
    drain = (
        legacy_download_drain(sizes, worker, workers, issued, rows)
        if drain_ids is None
        else download_drain_connections(worker, workers, issued, drain_ids)
    )
    expected = download_size_counts(sizes, worker, workers, issued, drain)
    for phase in PHASES:
        counts, payload = download_band_counts(expected[phase])
        observed = {band: row for (p, band), row in rows.items() if p == phase}
        if any(n and band not in observed for band, n in counts.items()):
            raise ValueError("Seeded download sizes differ from the worker evidence")
        if any(
            row.correct != counts[band]
            or row.payload_bytes != payload[band]
            or row.response_bytes != row.payload_bytes
            or row.incorrect
            or row.deferred
            or row.failures
            for band, row in observed.items()
        ):
            raise ValueError("Seeded download sizes differ from the worker evidence")
    return drain


RECORD = re.compile(
    r"evidence/workloads/(catalog|upload|webhook|websocket)/windows/"
    r"(warmup-1|measurement-1|warmup-probe-1|probe-1)/"
    r"((?:measurement/)?(?:admitted|received|lanes|signatures|window|traffic-warmup|warmup-admitted|warmup-terminals)\.tsv|"
    r"(?:subscriptions|sender|sender-loop|send-outcomes|socket-events|files-on-disk)\.tsv|worker-[1-9]\d*\.receipts)"
)


@lru_cache(maxsize=4)
def catalog_pages(seed, phase):
    with TemporaryDirectory() as name:
        root = Path(name)
        catalog_corpus(root, seed, catalog_fixture(seed))
        rows = read_rows(root / phase / CORPUS_FILE)
        return [query for query, _, _ in rows], [json.loads(body) for _, body, _ in rows]


@lru_cache(maxsize=128)
def upload_block(seed, worker, block):
    block_seed = hashlib.sha256(f"{seed}:{worker}:{block}".encode()).hexdigest()[:32]
    return block_seed, list(plan(block_seed, 128, 128, 0, FILES, 64))[:128]


@lru_cache(maxsize=32768)
def expected_file(seed, worker, slot):
    block_seed, rows = upload_block(seed, worker, slot // 128)
    row = rows[slot % 128]
    identity = hashlib.sha256(f"{block_seed}:{row.slot}".encode()).hexdigest()
    digest = hashlib.sha256(upload_bytes(block_seed, row.slot, row.size)).hexdigest()
    return f"up-{identity[:20]}", row.size, digest


def http_receipts(path, prefix, documents, workers, transport):
    issued = transport["issued_by_connection"]
    limits = {
        phase: transport[key] - transport["start_ns"]
        for phase, key in (("measured", "cutoff_ns"), ("drain", "drain_end_ns"))
    }
    for worker in range(1, workers + 1):
        rows = documents[prefix + f"worker-{worker}.window.tsv"].splitlines()
        expected = {
            parts[0].decode(): int(parts[4])
            for row in rows
            if (parts := row.split(b"\t"))[1] == b"0"
        }
        for receipt in keyed_receipts(
            path, worker, workers, issued, expected, limits, transport=transport
        ):
            yield worker, receipt


def upload_receipt_record(recipe, seed, worker, workers, connections, receipt):
    if recipe in RECIPES:
        return expected_upload(seed, receipt.connection, receipt.sequence, recipe)
    slot = shard_slot(receipt.connection, receipt.sequence, connections, workers)
    return (*expected_file(seed, worker, slot), 0)


def verify_catalog_receipt(receipt, pages, verified_pages):
    slot = cyclic_slot(receipt.connection, receipt.sequence, len(pages))
    if verified_pages.get(slot) != receipt.body:
        assert_json(receipt.body, pages[slot])
        verified_pages[slot] = receipt.body


def replay_http(path, name, profile, arm, documents, prefix, *, strict=False):
    transport = read_transport(
        json.loads(documents[prefix + "zrk.json"]), arm["measured_seconds"], arm["concurrency"]
    )
    workers = min(profile["concurrency"], len(profile["load_cpus"]), 64)
    connections = len(transport["issued_by_connection"])
    seed = window_seed(profile["seed"], Path(name))
    files = set()
    verified = {phase: Verification() for phase in PHASES}
    upload = profile["scenario"] == "upload"
    queries, pages = (), None
    if not upload:
        phase = "warmup" if name.startswith("warmup") else "measurement"
        queries, pages = catalog_pages(profile["seed"], phase)
    verified_pages = {}
    for worker, receipt in http_receipts(path, prefix, documents, workers, transport):
        if upload:
            record = upload_receipt_record(
                profile.get("fixture_recipe"), seed, worker, workers, connections, receipt
            )
            verify_saved_receipt(files, receipt, record[:3])
        else:
            verify_catalog_receipt(receipt, pages, verified_pages)
        verified[receipt.phase].verify_receipt(receipt, 0)
    if strict:
        for phase in PHASES:
            verify_response_bytes(
                transport,
                phase,
                verified[phase].response_bytes,
                verified[phase].correct,
                profile["scenario"],
            )
        verify_request_bytes(
            profile["scenario"],
            transport["issued_by_connection"],
            transport["admitted_request_bytes"],
            seed=seed,
            queries=queries,
            recipe=profile.get("fixture_recipe"),
        )
    if upload and not matches_disk(files, path, transport["admitted_request_bytes"]):
        return False
    return verified["measured"].response_bytes <= transport["measured_response_bytes"] and all(
        latency_matches(verified[phase], arm, phase) for phase in PHASES
    )


def latency_matches(verified, arm, phase):
    group = arm["groups"][phase]
    observed = verified.summary()
    return (
        group.get("latency_samples") == observed["latency_samples"]
        and group.get("latency_histogram_us")
        == [list(pair) for pair in observed["latency_histogram_us"]]
        and group.get("p95_ms") == observed["p95_ms"]
        and (phase != "measured" or arm.get("p95_ms") == observed["p95_ms"])
    )


def verify_saved_receipt(files, receipt, record):
    id_, size, digest = record
    if record in files:
        raise ValueError("Repeated upload identity in native receipts")
    files.add(record)
    assert_json(receipt.body, {"id": id_, "bytes": size, "sha256": digest})


def matches_disk(files, path, request_bytes):
    if sum(record[1] for record in files) > request_bytes:
        return False
    with (path / "files-on-disk.tsv").open() as manifest:
        for line in manifest:
            id_, size, digest = line.rstrip("\n").split("\t")
            files.remove((id_, int(size), digest))
    return not files


def message_report(path, name, profile, arm, require_webhook_headers, strict):
    if profile.get("fixture_recipe") in MESSAGE_RECIPES:
        scenario = profile["scenario"]
        prepare_templates(
            scenario,
            path,
            window_seed(profile["seed"], Path(name)),
            signing_key(profile["seed"]),
            arm["concurrency"],
            profile["fixture_recipe"],
        )
        if scenario == "webhook":
            return webhook_report(
                path,
                arm["measured_seconds"],
                require_headers=require_webhook_headers,
                verify_signatures=strict,
                idle_limits=IdleLimits.from_profile(profile, required=strict),
            )
        return room_report(
            path,
            arm["measured_seconds"],
            concurrency=arm["concurrency"] if strict else None,
            idle_limits=IdleLimits.from_profile(profile, required=strict),
        )
    return legacy_message_report(path, name, profile, arm, require_webhook_headers)


def legacy_message_report(path, name, profile, arm, require_webhook_headers):
    webhook = profile["scenario"] == "webhook"
    group = 5 if webhook else 8
    rate = profile["fixture_rate"]
    seconds = arm["measured_seconds"]
    if (
        type(rate) is not int
        or rate < 1
        or type(seconds) not in (int, float)
        or not seconds.is_integer()
        or seconds <= 0
    ):
        raise ValueError("Invalid message replay profile")
    planned = ((rate + group - 1) // group) * group * int(seconds)
    directory = path / "measurement" if webhook else path
    admitted = [id_ for id_, _ in iter_rows(directory / "admitted.tsv")]
    # The drivers consume a prefix. At cutoff, in-flight webhook clients can
    # already have taken fixture indices. Preserve the final complete 128-row
    # seed block and the groups of five that select invalid signatures.
    limit = len(admitted) + (arm["concurrency"] if webhook else 0)
    count = min(planned, ((limit + 639) // 640) * 640)
    seed = window_seed(profile["seed"], Path(name))
    if webhook:
        webhook_corpus(directory, seed, count, 0, signing_key(profile["seed"]), inline=True)
    else:
        websocket_corpus(path, seed, count, warmup=0, seconds=1)
    column = 0 if webhook else 1
    generated = [row[column] for row in iter_rows(directory / CORPUS_FILE)]
    if not valid_admissions(admitted, generated, arm["concurrency"], webhook):
        raise ValueError("Native admissions differ from the seeded request sequence")
    if webhook:
        result = webhook_report(path, seconds, require_headers=require_webhook_headers)
        result["groups"]["invalid"]["planned"] = planned // 5
        result["groups"]["valid"]["planned"] = planned - planned // 5
    else:
        result = room_report(path, seconds)
    result["corpus_exhausted"] = len(admitted) == planned
    return result


def valid_admissions(observed, fixtures, clients, webhook):
    if not webhook:
        return observed == fixtures[: len(observed)]
    ids = set(observed)
    # Gatling reserves each index before checking the cutoff. When a client
    # claims the largest admitted index, at most the other clients can hold
    # earlier reservations that ultimately miss the cutoff.
    reachable = fixtures[: len(observed) + clients - 1]
    return len(ids) == len(observed) and ids <= set(reachable)


def replay_messages(path, name, profile, arm, require_webhook_headers, *, strict=False):
    result = message_report(path, name, profile, arm, require_webhook_headers, strict)
    if (
        strict
        and (result.get("client_load") or {}).get("qualified") is False
        and ("traffic_warmup" not in arm or (arm.get("client_load") or {}).get("qualified") is True)
    ):
        raise TrafficEvidenceError(
            "insufficient_client_load", "Sender did not sustain the declared load"
        )
    return matches_message_receipts(result, arm)


def matches_message_receipts(result, arm):
    count = result.get("goodput_count", result["correct"])
    pending = result["peak_pending"]
    if "peak_pending" not in arm:
        del result["peak_pending"]  # Older summaries retain the admissions and terminal records.
    # These are the native counters, distributions and traffic estimates consumed
    # by the window verdict, scoring gates and report. Also reject a claimed pass
    # when the native records contain a bad response or recipient.
    return (
        count == arm.get("goodput_count")
        and pending <= arm["concurrency"]
        and not result["wrong"]
        and not result["corpus_exhausted"]
        and ("traffic_warmup" in arm or not result.get("incomplete_workload_mix"))
        and ("traffic_warmup" in arm or not any(result["errors"].values()))
        and all(arm.get(key) == value for key, value in json.loads(json.dumps(result)).items())
    )


def extract_native_records(archive_path, root):
    with tarfile.open(archive_path, "r|gz") as archive:
        for member in archive:
            if match := RECORD.fullmatch(member.name):
                scenario, name, filename = match.groups()
                destination = root / scenario / name / filename
                if destination.exists() or not member.isfile():
                    raise ValueError("Duplicate or invalid native receipt file")
                destination.parent.mkdir(exist_ok=True, parents=True)
                with archive.extractfile(member) as source, destination.open("xb") as file:
                    shutil.copyfileobj(source, file)


def native_replays(archive_path, documents, *, require_webhook_headers, strict=False):
    checked = {}
    with TemporaryDirectory() as temp:
        root = Path(temp)
        extract_native_records(archive_path, root)
        for directory in root.iterdir():
            profile = json.loads(documents.get(f"workloads/{directory.name}/profile.json", b"{}"))
            for path in directory.iterdir():
                prefix = f"workloads/{directory.name}/windows/{path.name}/"
                try:
                    arm = json.loads(documents[prefix + "window.json"])
                    if directory.name in ("upload", "catalog"):
                        valid = replay_http(
                            path, path.name, profile, arm, documents, prefix, strict=strict
                        )
                    else:
                        valid = replay_messages(
                            path, path.name, profile, arm, require_webhook_headers, strict=strict
                        )
                except TrafficEvidenceError as error:
                    checked[prefix + "native-failure"] = error.code
                    valid = False
                except (
                    AssertionError,
                    KeyError,
                    ValueError,
                    IndexError,
                    FileNotFoundError,
                    TypeError,
                    RecursionError,
                ):
                    valid = False
                checked[prefix + "native-verified"] = valid
                shutil.rmtree(path)
    return checked
