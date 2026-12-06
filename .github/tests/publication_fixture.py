import io
import json
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.publication import build_snapshot
from harness.runtime import read_json, sha256_file, write_json

REVISION = "a" * 40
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


def packed(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, value in entries.items():
            contents = value if isinstance(value, bytes) else json.dumps(value).encode()
            info = tarfile.TarInfo(f"evidence/{name}")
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


if __name__ == "__main__":
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        evidence_tree(root)
        build_snapshot(root, root / "release", RUN)
        versioned = root / "versioned"
        evidence_tree(versioned, versioned=True)
        build_snapshot(versioned, root / "release-v2", {**RUN, "id": 128}, main_sequence=5)
        write_json(
            Path(sys.argv[1]),
            [
                read_json(root / "release/snapshot.json"),
                read_json(root / "release-v2/snapshot.json"),
            ],
        )
