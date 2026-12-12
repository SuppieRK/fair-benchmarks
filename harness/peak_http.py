"""Prepare HTTP fixtures and verify keyed catalog and upload receipts."""

import hashlib
import json
import shutil
from collections import Counter
from dataclasses import replace
from math import ceil
from urllib.parse import parse_qs, urlsplit

from harness.corpus import (
    CORPUS_FILE,
    EVENTS,
    catalog_corpus,
    catalog_fixture,
    file_corpus,
    read_rows,
    write_rows,
)
from harness.http import assert_json
from harness.http_templates import (
    RECIPE,
    expected_upload,
    json_body_sizes,
    upload_templates,
    write_upload_templates,
)
from harness.http_window import TrafficEvidenceError, cyclic_slot, file_band
from harness.runtime import read_json, write_json


def rows_per_connection(planned, connections):
    return ceil(planned * 1.15 / connections) + 32


def shard_sizes(planned, connections, workers, minimum_rows=0):
    per_connection = max(rows_per_connection(planned, connections), minimum_rows)
    return tuple(
        per_connection * ((connections - worker) // workers + 1) for worker in range(1, workers + 1)
    )


def fixture_capacity(scenario, nominal, issued, workers, minimum_rows, exhausted):
    sizes = shard_sizes(nominal, len(issued), workers, minimum_rows)
    shards = []
    for worker, count in enumerate(sizes):
        capacity = ceil(count / 128) * 128 if scenario == "upload" else count
        lanes = issued[worker::workers]
        if any(n > (capacity - 1 - index) // len(lanes) + 1 for index, n in enumerate(lanes)):
            raise ValueError("Generator admissions exceed the prepared fixture shard")
        shards.append({"capacity": capacity, "consumed": sum(lanes)})
    return {
        "nominal_rows": nominal,
        "busiest_connection_rows": max(issued),
        "minimum_rows_per_connection": minimum_rows,
        "shards": shards,
        "exhausted_connections": exhausted,
    }


def upload_bytes(seed, slot, size):
    return hashlib.shake_128(f"{seed}:{slot}".encode()).digest(size)


def offered_json(manifest, issued):
    boundaries = tuple((lower + upper) // 2 for lower, upper in zip(EVENTS, EVENTS[1:]))
    with manifest.open("rb") as file:
        body_sizes = [len(row.split(b"\t", 1)[0]) for row in file]
    sizes = Counter()
    for size, count in zip(body_sizes, cyclic_admissions(issued, len(body_sizes))):
        if count:
            sizes[size] += count
    bands = Counter()
    for size, count in sizes.items():
        bands[1 + sum(size >= limit for limit in boundaries)] += count
    return {
        "events_per_batch": 8,
        "request_body_bytes": sum(size * count for size, count in sizes.items()),
        "size_band_boundaries_bytes": boundaries,
        "issued_by_size_band": dict(sorted(bands.items())),
    }


def cyclic_admissions(issued, slots):
    full_cycles = 0
    extras = Counter()
    for connection, count in enumerate(issued):
        cycles, tail = divmod(count, slots)
        full_cycles += cycles
        for sequence in range(tail):
            extras[cyclic_slot(connection, sequence, slots)] += 1
    return (full_cycles + extras[slot] for slot in range(slots))


def verify_request_bytes(scenario, issued, wire, *, seed=None, queries=(), recipe=RECIPE):
    # zrk's HTTP/1.1 serializer emits these fields for both fixed and scripted requests.
    # Published receipts redact the origin, so charge a single byte for its host name.
    common = len(
        " HTTP/1.1\r\nHost: x\r\nAccept-Encoding: identity\r\n"
        "User-Agent: zrk\r\nConnection: keep-alive\r\n\r\n"
    )
    if scenario == "health":
        shapes = [len("GET /health")]
    elif scenario == "download":
        shapes = [len("GET /files/dl-") + 20 + len(".bin")]
    elif scenario == "catalog":
        shapes = [len("GET ") + len(query) for query in queries]
    else:
        if scenario == "json":
            path = "/events"
            bodies = ((size, "application/json") for size in json_body_sizes(seed))
        else:
            path = "/uploads"
            bodies = (
                (len(template.body), template.media) for template in upload_templates(seed, recipe)
            )
        shapes = [
            len(f"POST {path}") + len(f"Content-Length: {size}\r\nContent-Type: {media}\r\n") + size
            for size, media in bodies
        ]
    minimum = common * sum(issued) + sum(
        size * count
        for size, count in zip(shapes, cyclic_admissions(issued, len(shapes)), strict=True)
    )
    if wire < minimum:
        raise TrafficEvidenceError(
            "request_framing_missing",
            "Invalid zrk admitted HTTP request bytes for the offered fixtures",
        )


class HttpFixtures:
    def __init__(self, scenario, workspace, seed, *, staged=False):
        self.scenario = scenario
        self.workspace = workspace
        self.base = workspace / "evidence/generator-fixtures"
        if staged:
            return
        if scenario == "download":
            file_corpus(self.base, seed, 128, 128, 0, served=self.base / "files")
        elif scenario == "catalog":
            self.base.mkdir()
            catalog_corpus(self.base, seed, catalog_fixture(seed))

    def catalog_inputs(self, path):
        return self.base / ("warmup" if path.name.startswith("warmup") else "measurement")

    def arguments(self, path, seed):
        if self.scenario == "upload":
            scratch = self.workspace / "upload-input" / path.name
            write_upload_templates(scratch, seed)
            return [scratch / CORPUS_FILE, RECIPE]
        if self.scenario == "download":
            return [self.base / CORPUS_FILE]
        return [self.catalog_inputs(path) / "requests.txt", self.base / "warmup/requests.txt"]

    def upload_shard(self, directory, seed, worker, count):
        records = []
        for block in range(ceil(count / 128)):
            block_seed = hashlib.sha256(f"{seed}:{worker}:{block}".encode()).hexdigest()[:32]
            source = directory / str(block)
            file_corpus(source, block_seed, 128, 128, 0, payload_bytes=upload_bytes)
            records.extend(
                (f"{block}/{name}", media, id_, size, digest)
                for name, media, id_, size, digest in read_rows(source / CORPUS_FILE)[:128]
            )
        write_rows(directory / CORPUS_FILE, records)

    def offered_catalog(self, path, issued):
        rows = read_rows(self.catalog_inputs(path) / CORPUS_FILE)
        categories, page_sizes, page_kinds = Counter(), Counter(), Counter()
        for (query, _, kind), count in zip(rows, cyclic_admissions(issued, len(rows))):
            if count:
                arguments = parse_qs(urlsplit(query).query)
                category = "absent" if kind == "absent" else arguments["category"][0]
                categories[category] += count
                page_sizes[int(arguments["size"][0])] += count
                page_kinds[kind] += count
        return {
            "issued_by_category": dict(sorted(categories.items())),
            "issued_by_page_size": dict(sorted(page_sizes.items())),
            "issued_by_page_kind": dict(sorted(page_kinds.items())),
        }

    def offered(self, path, issued, workers):
        if self.scenario == "catalog":
            return self.offered_catalog(path, issued)
        counts = Counter()
        request_bytes = 0
        if self.scenario == "upload":
            templates = upload_templates(read_json(path / "corpus-replay.json")["seed"])
            for template, count in zip(templates, cyclic_admissions(issued, len(templates))):
                counts[template.size] += count
                request_bytes += len(template.body) * count
        else:
            sizes = [int(size) for _, size, _ in read_rows(self.base / CORPUS_FILE)[:-1]]
            for size, count in zip(sizes, cyclic_admissions(issued, len(sizes))):
                counts[size] += count
        bands = {}
        for size, count in sorted(counts.items()):
            if count:
                band = bands.setdefault(str(file_band(size)), {"issued": 0, "payload_bytes": 0})
                band["issued"] += count
                band["payload_bytes"] += size * count
        return {
            "request_body_bytes": request_bytes,
            "requested_file_bytes": sum(size * count for size, count in counts.items()),
            "by_file_size_band": bands,
        }

    def verify(self, path, session, receipts, connections, workers):
        if self.scenario == "catalog":
            results = self.verify_catalog(path, receipts)
        else:
            results = self.verify_upload(path, session, receipts, connections, workers)
        failures = []
        for receipt, credited_bytes, size, error in results:
            if error is not None:
                failures.append(
                    {
                        "connection": receipt.connection,
                        "sequence": receipt.sequence,
                        "phase": receipt.phase,
                        "error": error,
                    }
                )
            yield receipt, credited_bytes, size
        if failures:
            write_json(path / "receipt-failures.json", failures)

    def verify_catalog(self, path, receipts):
        expected = [
            json.loads(row[1]) for row in read_rows(self.catalog_inputs(path) / CORPUS_FILE)
        ]
        verified = {}
        records = Counter({"measured": 0, "drain": 0})
        for receipt in receipts:
            slot = cyclic_slot(receipt.connection, receipt.sequence, len(expected))
            if verified.get(slot) != receipt.body:
                try:
                    assert_json(receipt.body, expected[slot])
                except (AssertionError, ValueError, RecursionError) as error:
                    yield receipt, None, None, str(error)
                    continue
                verified[slot] = receipt.body
            records[receipt.phase] += len(expected[slot]["items"])
            yield receipt, len(receipt.body), None, None
        write_json(path / "catalog-records.json", dict(records))

    def verify_upload(self, path, session, receipts, connections, workers):
        seed = read_json(path / "corpus-replay.json")["seed"]
        pending = []
        for receipt in receipts:
            name, size, digest, body_size = expected_upload(
                seed, receipt.connection, receipt.sequence
            )
            receipt = replace(receipt, request_body_bytes=body_size)
            try:
                assert_json(receipt.body, {"id": name, "bytes": size, "sha256": digest})
            except (AssertionError, ValueError, RecursionError) as error:
                yield receipt, None, size, str(error)
                continue
            pending.append((receipt, name, size, digest))

        promised = [(name, size, digest) for _, name, size, digest in pending]
        names = {name for name, _, _ in promised}
        if len(names) != len(promised):
            raise ValueError("Upload fixtures reuse a verified document ID")
        checked = session.verify_uploads(promised) if promised else {}
        if (
            not isinstance(checked, dict)
            or not checked.keys() <= names
            or any(not isinstance(error, str) or not error for error in checked.values())
        ):
            raise ValueError("Unreconciled target upload verification evidence")
        persisted = []
        for receipt, name, size, digest in pending:
            if error := checked.get(name):
                yield receipt, None, size, error
            else:
                persisted.append((name, size, digest))
                yield receipt, size, size, None
        write_rows(path / "files-on-disk.tsv", persisted)

    def release_inputs(self, path):
        if self.scenario == "upload":
            shutil.rmtree(self.workspace / "upload-input" / path.name)
