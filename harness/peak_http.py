"""Prepare and verify the paced HTTP file and catalog workloads."""

import hashlib
import json
import shutil
from math import ceil

from harness.corpus import (
    CORPUS_FILE,
    catalog_corpus,
    catalog_fixture,
    file_corpus,
    read_rows,
    write_rows,
)
from harness.measure import assert_json, checked_count, split_responses


def upload_bytes(seed, slot, size):
    return hashlib.shake_128(f"{seed}:{slot}".encode()).digest(size)


class HttpFixtures:
    def __init__(self, scenario, workspace, seed):
        self.scenario = scenario
        self.workspace = workspace
        self.base = workspace / "evidence/generator-fixtures"
        if scenario == "download":
            file_corpus(self.base, seed, 128, 128, 0, served=self.base / "files")
        elif scenario == "catalog":
            self.base.mkdir()
            catalog_corpus(self.base, seed, catalog_fixture(seed))

    def arguments(self, path, seed, planned, workers):
        if self.scenario == "upload":
            scratch = self.workspace / "upload-input" / path.name
            for worker in range(1, workers + 1):
                directory = scratch / str(worker)
                self.upload_shard(directory, seed, worker, ceil(planned * 1.15 / workers) + 32)
                write_rows(path / f"{worker}.tsv", read_rows(directory / CORPUS_FILE))
            return scratch, path, "sharded"
        if self.scenario == "download":
            return self.base / CORPUS_FILE, path, "sharded"
        return self.base / "measurement/requests.txt", path, "sharded"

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

    def verify(self, path, session, count, log, workers):
        if self.scenario == "download":
            return {"verified_bytes": checked_count(log, "BENCH_BYTES")[0]}
        if self.scenario == "catalog":
            return self.verify_catalog(path, count, workers)
        return self.verify_upload(path, session, count, workers)

    def verify_catalog(self, path, count, workers):
        expected = [
            json.loads(row[1]) for row in read_rows(self.base / "measurement" / CORPUS_FILE)
        ]
        verified = {}
        responses = self.responses(path, count, workers)
        for worker, shard in enumerate(responses, 1):
            for index, response in enumerate(shard, (worker - 1) * 8):
                slot = index % len(expected)
                if verified.get(slot) != response:
                    assert_json(response, expected[slot])
                    verified[slot] = response
        return {}

    def verify_upload(self, path, session, count, workers):
        receipts = []
        for worker, shard in enumerate(self.responses(path, count, workers), 1):
            rows = read_rows(path / f"{worker}.tsv")
            for row, response in zip(rows[: len(shard)], shard, strict=True):
                _, _, id_, size, digest = row
                assert_json(response, {"id": id_, "bytes": int(size), "sha256": digest})
                receipts.append((id_, size, digest))
        session.verify_uploads(receipts)
        write_rows(path / "files-on-disk.tsv", receipts)
        return {"verified_bytes": sum(int(size) for _, size, _ in receipts)}

    def release_inputs(self, path):
        if self.scenario == "upload":
            shutil.rmtree(self.workspace / "upload-input" / path.name)

    def responses(self, path, count, workers):
        log = path / "zrk.log"
        counts = checked_count(log, "BENCH_WORKERS")
        assert len(counts) == workers and sum(counts) == count
        return tuple(
            split_responses(path / f"{worker}.responses", size) if size else ()
            for worker, size in enumerate(counts, 1)
        )
