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
    FILES,
    catalog_corpus,
    catalog_fixture,
    file_corpus,
    read_rows,
    write_rows,
)
from harness.http import assert_json
from harness.http_window import cyclic_slot, file_band, shard_slot
from harness.runtime import write_json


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


def shard_admissions(issued, workers, worker):
    lanes = issued[worker - 1 :: workers]
    return (sequence < count for sequence in range(max(lanes)) for count in lanes)


def offered_json(directory, issued, workers):
    boundaries = tuple((lower + upper) // 2 for lower, upper in zip(EVENTS, EVENTS[1:]))
    sizes = Counter()
    for worker in range(1, workers + 1):
        wanted = shard_admissions(issued, workers, worker)
        with (directory / f"{worker}.tsv").open("rb") as file:
            for row, admitted in zip(file, wanted):
                if admitted:
                    sizes[len(row.split(b"\t", 1)[0])] += 1
            if any(wanted):
                raise ValueError(f"JSON admissions exceed the fixtures for worker {worker}")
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


def offered_upload(path, issued, workers, counts):
    request_bytes = 0
    for worker in range(1, workers + 1):
        wanted = shard_admissions(issued, workers, worker)
        rows = read_rows(path / f"{worker}.tsv")
        for _, _, _, size, _, body_size in (row for row, admitted in zip(rows, wanted) if admitted):
            counts[int(size)] += 1
            request_bytes += int(body_size)
        if any(wanted):
            raise ValueError(f"Upload admissions exceed the fixtures for worker {worker}")
    return request_bytes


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

    def arguments(self, path, seed, planned, connections, workers, minimum_rows=0):
        if self.scenario == "upload":
            scratch = self.workspace / "upload-input" / path.name
            shards = shard_sizes(planned, connections, workers, minimum_rows)
            # Corpus blocks contain equally many files from each size band.
            # Allow for multipart framing, manifests and filesystem block rounding.
            required_bytes = sum(ceil(count / 128) * 128 for count in shards) * (
                sum(FILES) // len(FILES) + 8192
            )
            if shutil.disk_usage(self.workspace).free < required_bytes:
                raise ValueError(
                    f"Insufficient runner disk space to prepare {sum(shards)} upload fixtures"
                )
            for worker, count in enumerate(shards, 1):
                directory = scratch / str(worker)
                self.upload_shard(directory, seed, worker, count)
                write_rows(
                    path / f"{worker}.tsv",
                    (
                        (*row, (directory / row[0]).stat().st_size)
                        for row in read_rows(directory / CORPUS_FILE)
                    ),
                )
            return scratch, path, "sharded"
        if self.scenario == "download":
            return self.base / CORPUS_FILE, path, "sharded"
        return self.catalog_inputs(path) / "requests.txt", path, "sharded"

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
            request_bytes = offered_upload(path, issued, workers, counts)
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
        shards = {worker: read_rows(path / f"{worker}.tsv") for worker in range(1, workers + 1)}
        pending = []
        for receipt in receipts:
            worker = receipt.connection % workers + 1
            slot = shard_slot(receipt.connection, receipt.sequence, connections, workers)
            if slot >= len(shards[worker]):
                raise ValueError(
                    f"No upload fixture for connection {receipt.connection}, sequence {receipt.sequence}"
                )
            _, _, name, size, digest, body_size = shards[worker][slot]
            receipt = replace(receipt, request_body_bytes=int(body_size))
            size = int(size)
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
