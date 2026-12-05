import io
import json
import tarfile
from pathlib import Path

import pytest

from harness import publish_results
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


@pytest.fixture
def evidence(tmp_path):
    directory = tmp_path / "benchmark-health-2"
    workspace = directory / "20261205T100000Z-javalin.fixture"
    workspace.mkdir(parents=True)
    cohort = {
        "scenario": "health",
        "revision": REVISION,
        "github_run_id": "128",
        "github_run_attempt": "2",
        "load_profile": {"seconds": 2, "warmup_seconds": 3, "concurrency": 4},
        "seed": "seed",
        "adapters": [ADAPTER, {"language": "python", "adapter": "aiohttp"}],
        "outcomes": [{**ADAPTER, "exit_code": 0}],
    }
    host = {
        "architecture": "x86_64",
        "kernel": "Linux",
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
                    "target_before": {"rss_kib": 11},
                    "target_after": {"peak_rss_kib": 15},
                },
                "remote-target.json": {
                    "revision": REVISION,
                    "declared_machine": {"plan": "fixture"},
                },
                "generator-host.json": host,
                "remote-target.tar.gz": packed(
                    {
                        "runtime-profile.json": {"version": "27.0.1.1"},
                        "target/host.json": host,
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


def test_snapshot_keeps_attempts_and_missing_adapters_separate(tmp_path, evidence):
    _directory, archive, _checksum = evidence
    release = tmp_path / "release"
    build_snapshot(tmp_path, release, RUN)
    snapshot = read_json(release / "snapshot.json")
    assert snapshot["conclusion"] == "failure"
    assert snapshot["scoring"] is None
    assert snapshot["scenarios"]["json"] is None
    adapters = snapshot["scenarios"]["health"]["adapters"]
    assert adapters["python/aiohttp"] == {"status": "missing", "exit_code": None}
    result = adapters["java/javalin"]
    assert result["asset"] == "health--java--javalin.tar.gz"
    assert result["startup"][0]["peak_rss_kib"] == 9
    assert result["windows"][0]["correct"] == 24
    assert result["deployment"]["declared_machine"]["plan"] == "fixture"
    assert result["target"]["memory_limit_bytes"] == 4 * 2**30
    assert "interfaces" not in result["generator_host"]
    assert result["sha256"] == sha256_file(archive) == sha256_file(release / result["asset"])


def test_rejects_another_attempt_or_unverified_archive(tmp_path, evidence):
    directory, _archive, checksum = evidence
    cohort = directory / "cohort.json"
    data = read_json(cohort)
    write_json(cohort, {**data, "github_run_attempt": "1"})
    with pytest.raises(ValueError, match="identity"):
        build_snapshot(tmp_path, tmp_path / "wrong-attempt", RUN)
    write_json(cohort, data)
    checksum.write_text("0" * 64 + "  evidence.tar.gz")
    with pytest.raises(ValueError, match="checksum"):
        build_snapshot(tmp_path, tmp_path / "wrong-hash", RUN)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("head_branch", "develop"),
        ("event", "pull_request"),
        ("status", "in_progress"),
        ("path", ".github/workflows/ci.yml"),
    ],
)
def test_publication_requires_completed_main_dispatch(monkeypatch, field, value):
    monkeypatch.setattr(publish_results, "github", lambda *_: json.dumps({**RUN, field: value}))
    with pytest.raises(ValueError, match="Benchmark workflow on main"):
        publish_results.run_attempt(REPO, "128", "2")


def test_rejects_bad_attempt_identifier_and_wrong_dispatch_ref():
    with pytest.raises(ValueError, match="numeric"):
        publish_results.run_attempt(REPO, "128", "two")
    with pytest.raises(ValueError, match="develop"):
        publish_results.main(
            {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"}
        )


@pytest.mark.parametrize("existing", [None, {"draft": True}, {"draft": False}])
def test_release_retry_reuses_draft_or_completed_release(monkeypatch, tmp_path, evidence, existing):
    seen = []
    _, archive, _ = evidence
    policy = tmp_path / "scoring.json"
    write_json(policy, {"version": "fixture"})

    def gh(*args):
        seen.append(args[:2])
        if args[:2] == ("api", "repos/org/project/actions/runs/128/attempts/2"):
            return json.dumps(RUN)
        if args[:2] == ("api", "--paginate"):
            return json.dumps({**existing, "tag_name": "benchmark-128-2"}) if existing else ""
        if args[:2] == ("run", "download"):
            from shutil import copytree

            copytree(
                archive.parent.parent, Path(args[args.index("--dir") + 1]) / "benchmark-health-2"
            )
        return "ok"

    monkeypatch.setattr(publish_results, "github", gh)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "site").mkdir()
    policy.rename(tmp_path / "site/scoring.json")
    publish_results.main(
        {
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": "refs/heads/develop",
            "GITHUB_REPOSITORY": REPO,
            "BENCHMARK_RUN_ID": "128",
            "BENCHMARK_RUN_ATTEMPT": "2",
        }
    )
    assert (("release", "create") in seen) == (existing is None)
    if existing is None or existing["draft"]:
        assert seen[-1] == ("release", "edit")
        assert seen.count(("release", "upload")) == 2
    else:
        assert ("run", "download") not in seen
