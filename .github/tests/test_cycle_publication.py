import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest
from publication_fixture import ADAPTER, REVISION, RUN, WINDOW, evidence_tree, packed

from harness import publish_results
from harness.runtime import CONTROL_ID, read_json, sha256_file, write_json
from harness.scoring import snapshot_scores
from harness.verify import SCENARIOS

SERVER = "java/javalin"


def unpack(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        return {
            member.name.removeprefix("evidence/"): archive.extractfile(member).read()
            for member in archive
        }


def cycle_artifacts(root, *, probes=(100, 100), edit=None, through=6):
    directory, original, _ = evidence_tree(root / "legacy", versioned=True)
    source = unpack(original.read_bytes())
    target = unpack(source["remote-target.tar.gz"])
    host = json.loads(source["generator-host.json"])
    host["github_actions"] = {"environment": "github-hosted", "label": "ubuntu-24.04"}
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
            key: {"verified_bytes": 500_000, "elapsed_ns": 5_000_000_000, "streams": 4}
            for key in ("upload", "download")
        },
    }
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
        "methodology_version": 7,
        "methodology_sha256": "a" * 64,
        "harness_revision": "b" * 64,
        "adapters": [ADAPTER],
        "server_roster": [SERVER],
        "load_profiles": dict.fromkeys(SCENARIOS, profile),
        "seeds": {key: f"{i:032x}" for i, key in enumerate(SCENARIOS)},
        "order_seed": "c" * 32,
        "prepared_builds": {SERVER: builds, CONTROL_ID: builds},
        "launches": [],
        "reference_path": {"before": reference, "after": reference},
    }
    for i in range(through + 1):
        order = list(SCENARIOS)[i:] + list(SCENARIOS)[:i]
        launch = {"launch": i, "order": order, "exit_code": 0}
        cohort["launches"].append(launch)
        stage = "control" if i == 0 else f"launch-{i}"
        directory = root / f"benchmark-cycle-2-{stage}"
        path = directory / stage / "evidence.tar.gz"
        path.parent.mkdir(parents=True)
        phase = {
            "start": {"utc_ns": 10, "monotonic_ns": 1},
            "end": {"utc_ns": 11, "monotonic_ns": 2},
        }
        run_id = f"{i:032x}"
        pid = 1500 + i
        adapter = CONTROL_ID if i == 0 else SERVER
        target["target/startup.ndjson"].update(pid=pid)
        target["target/startup.ndjson"]["resources"].update(pid=pid, start_time_ticks=1000 + i)
        target["target/cycle.json"] = {
            "contract_version": 2,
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
                {"name": name, "started_utc_ns": 10, "finished_utc_ns": 11, "status": "passed"}
                for name in (
                    ["fixtures", "startup", "preflight", "postflight", "shutdown"]
                    + (["full-conformance", "download-audit"] if i < 2 else [])
                )
            ],
        }
        cohort["phases"] = dict.fromkeys(
            [
                "stage",
                "prepare",
                "reference_before",
                "reference_after",
                "control",
                "checkpoint-control",
                *(f"launch-{n}" for n in range(1, i + 1)),
                *(f"checkpoint-launch-{n}" for n in range(1, i + 1)),
            ],
            phase,
        )
        entries = {
            "launch.json": {
                **launch,
                "order_seed": cohort["order_seed"],
                "phases": {"session": phase, "workloads": dict.fromkeys(order, phase)},
            },
            "generator-host.json": host,
            "remote-target.json": {**json.loads(source["remote-target.json"]), "run_id": run_id},
            "remote-target.tar.gz": packed(target),
        }
        for scenario in order:
            prefix = f"workloads/{scenario}/"
            adapter = CONTROL_ID if i == 0 else SERVER
            seconds = 5 if i == 0 else 10
            warmup = 10 if i and order[0] == scenario else 5
            entries[prefix + "profile.json"] = {
                "scenario": scenario,
                "adapter": adapter,
                "target_mode": "external",
                "generator": "zrk",
                "seconds": seconds,
                "warmup_seconds": warmup,
                "repetitions": 1,
                "load_cpus": [0, 1],
                "concurrency": 4,
                "seed": cohort["seeds"][scenario],
            }
            entries[prefix + "result.json"] = {
                "status": "measured",
                "median_goodput": 100,
                "warmups": [{"verdict": "pass", "evidence": "windows/warmup-1/window.json"}],
                "windows": [{"verdict": "pass", "goodput": 100, "evidence": WINDOW}],
            }
            entries[prefix + "generator-host.json"] = host
            traffic = {"upload": 20, "download": 30}
            sample = {
                "verdict": "pass",
                "generator_busy": 0.1,
                "concurrency": 4,
                "measured_seconds": seconds,
                "goodput": 100,
                "goodput_count": 100 * seconds,
                "estimated_transfer_bytes": traffic,
                "http_message_bytes": traffic,
                "groups": {"acknowledgments": {"correct": 100 * seconds}},
            }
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
            entries[prefix + "windows/warmup-1/window.json"] = {
                **sample,
                "measured_seconds": warmup,
                "goodput_count": 100 * warmup,
            }
            if i in (2, 5):
                rate = probes[0 if i == 2 else 1]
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
                    "goodput_count": 500,
                }
            for name in list(entries):
                if name.startswith(prefix + "windows/") and name.endswith("window.json"):
                    entries[name.removesuffix("window.json") + "phase.json"] = phase
            if edit:
                edit(i, scenario, entries, prefix)
        path.write_bytes(packed(entries))
        path.with_suffix(".gz.sha256").write_text(f"{sha256_file(path)}  evidence.tar.gz\n")
        write_json(directory / "cohort.json", cohort)
        write_json(
            directory / "generator-host.json",
            {**host, "by_workload": dict.fromkeys(SCENARIOS, host)},
        )
    return cohort


def publish_cycle(tmp_path, monkeypatch, **kwargs):
    cycle_artifacts(tmp_path, **kwargs)
    monkeypatch.setattr(publish_results, "measurement_revision", lambda revision: "b" * 64)
    monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
    release = tmp_path / "release"
    publish_results.prepare_release(
        tmp_path, release, RUN, read_json(Path("site/scoring.json")), REVISION, 2
    )
    return read_json(release / "snapshot.json")


def test_complete_cycle_publishes_all_workloads_and_one_control_per_workload(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch)
    assert snapshot["schema"] == 2
    assert snapshot["main_sequence"] == 5
    assert snapshot["scoring"]["qualification"] is None
    assert snapshot["scores"] == {}
    for key in SCENARIOS:
        scenario = snapshot["scenarios"][key]
        assert set(scenario["anchor"]) == {"before"}
        assert scenario["anchor"]["before"]["status"] == "measured"
        result = scenario["adapters"][SERVER]
        assert result["median_goodput"] == 100
        assert result["eligible_windows"]
        assert [
            window["launch"] for window in result["windows"] if "concurrency_probe" in window
        ] == [2, 5]
        assert result["qualification"]["probe_ratio"] == 1
        assert result["launch_interval"]["low"] == result["launch_interval"]["high"] == 100


def qualify_snapshot(snapshot):
    policy = snapshot["scoring"]
    snapshot["conclusion"] = "success"
    qualification = {
        "harness_revision": snapshot["harness_revision"],
        "minimum_launches": 6,
        "target_capability": snapshot["target_capability"],
        "anchor_goodput": dict.fromkeys(SCENARIOS, [99, 101]),
        "reference_duration_ns": {
            "small": [99_999, 100_001],
            "bulk": [999, 1001],
            "target_cpu": [9, 11],
            "generator_cpu": [9, 11],
        },
        "references": {
            "workloads": dict.fromkeys(SCENARIOS, 100),
            "startup": {"readiness_elapsed_ns": 10, "cpu_seconds": 0.1, "peak_rss_kib": 9},
        },
        "runner_profiles": dict.fromkeys(
            SCENARIOS, {"architecture": "x86_64", "cpu_capacity": 2, "label": "ubuntu-24.04"}
        ),
    }
    control = snapshot["scenarios"]["health"]["anchor"]["before"]
    qualification["anchor_build"] = {
        key: control[key] for key in ("id", "build_sha256", "dependencies_sha256")
    }
    qualification["load_profiles"] = {}
    for key, scenario in snapshot["scenarios"].items():
        profile = scenario["load_profile"].copy()
        profile["load_cores"] = len(profile.pop("load_cpus"))
        qualification["load_profiles"][key] = profile
    policy["qualification"] = qualification


def test_cycle_qualification_uses_before_control_and_six_launch_scores(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch)
    qualify_snapshot(snapshot)
    score = snapshot_scores(snapshot)[SERVER]
    assert score["bounds"] == pytest.approx([50.5, 50.5])
    assert score["displayed"] == 50.5
    snapshot["scenarios"]["webhook"]["anchor"]["before"]["goodput"] = 102
    assert snapshot_scores(snapshot) == {}


@pytest.mark.parametrize(
    ("probes", "flag"),
    [((114, 116), "target_not_saturated"), ((84, 86), None), ((80, 89), "throughput_regressed")],
)
def test_probe_bands_compare_mean_of_both_probes_with_six_baselines(
    tmp_path, monkeypatch, probes, flag
):
    snapshot = publish_cycle(tmp_path, monkeypatch, probes=probes)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["qualification"]["flags"] == ([flag] if flag else [])
    assert result["eligible_windows"] is (flag is None)
    assert result["median_goodput"] == 100
    qualify_snapshot(snapshot)
    assert bool(snapshot_scores(snapshot)) is (flag is None)


@pytest.mark.parametrize(
    ("flagged", "missing", "eligible"), [(2, False, True), (4, False, False), (1, True, False)]
)
def test_median_gates_retain_window_flags_and_require_complete_support(
    tmp_path, monkeypatch, flagged, missing, eligible
):
    def edit(i, key, entries, prefix):
        window = entries[prefix + WINDOW]
        if key == "health" and 1 <= i <= flagged:
            window["http_message_bytes"]["upload"] = 900_000
            window["generator_busy"] = 0.95
            window["target_after"]["host_cpu_ticks"]["cpu1"] = [91, 0, 0, 0, 0, 0, 0, 9]
            if missing:
                del window["generator_busy"]

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["eligible_windows"] is eligible
    if not missing:
        assert set(result["windows"][0]["capacity_flags"]) == {
            "network_limited",
            "generator_limited",
            "target_cpu_steal",
        }
        assert result["windows"][0]["verdict"] == "pass"
        assert result["qualification"]["median_generator_share"] == (0.95 if flagged == 4 else 0.1)
    qualify_snapshot(snapshot)
    assert bool(snapshot_scores(snapshot)) is eligible


def test_cycle_keeps_failed_or_missing_evidence_publishable(tmp_path, monkeypatch):
    snapshot = publish_cycle(tmp_path, monkeypatch, through=2)
    result = snapshot["scenarios"]["health"]["adapters"][SERVER]
    assert result["status"] == "incomplete_launches"
    assert result["qualification"]["flags"]
    assert snapshot["scores"] == {}


@pytest.mark.parametrize(
    "reason", ["wrong_process", "missing_postflight", "wrong_seed", "missing_phase"]
)
def test_cycle_requires_shared_serving_process_conformance_and_timestamps(
    tmp_path, monkeypatch, reason
):
    def edit(i, key, entries, prefix):
        if i != 5 or key != "webhook":
            return
        if reason == "wrong_process":
            entries[prefix + "windows/probe-1/window.json"]["target_before"]["pid"] += 10
        elif reason == "missing_phase":
            del entries[prefix + "windows/probe-1/phase.json"]
        else:
            target = unpack(entries["remote-target.tar.gz"])
            record = json.loads(target["target/cycle.json"])
            if reason == "wrong_seed":
                record["seeds"]["health"] = "0" * 31 + "a"
            else:
                record["phases"] = [p for p in record["phases"] if p["name"] != "postflight"]
            target["target/cycle.json"] = record
            entries["remote-target.tar.gz"] = packed(target)

    snapshot = publish_cycle(tmp_path, monkeypatch, edit=edit)
    result = snapshot["scenarios"]["webhook"]["adapters"][SERVER]
    assert not result["eligible_windows"]
    assert snapshot["scores"] == {}
    assert result["asset"]


def test_manifest_without_any_launch_reports_missing_attempt(tmp_path, monkeypatch):
    cohort = cycle_artifacts(tmp_path / "source", through=0)
    manifest = tmp_path / "benchmark-cycle-2-manifest"
    manifest.mkdir()
    cohort.update(launches=[], prepared_builds={}, reference_path={})
    write_json(manifest / "cohort.json", cohort)
    monkeypatch.setattr(
        publish_results, "measurement_revision", lambda revision: cohort["harness_revision"]
    )
    monkeypatch.setattr(publish_results, "main_sequence", lambda revision: 5)
    publish_results.prepare_release(
        tmp_path, tmp_path / "release", RUN, read_json(Path("site/scoring.json")), REVISION, 2
    )
    snapshot = read_json(tmp_path / "release/snapshot.json")
    assert snapshot["server"]["version"] is None
    assert snapshot["scores"] == {}
    assert all(
        row["adapters"][SERVER]["status"] == "missing" for row in snapshot["scenarios"].values()
    )


def test_corrupt_cycle_checksum_stops_publication(tmp_path):
    cycle_artifacts(tmp_path, through=0)
    archive = tmp_path / "benchmark-cycle-2-control/control/evidence.tar.gz"
    archive.write_bytes(archive.read_bytes() + b"corrupt")
    publish_results.restore_checkpoints(tmp_path, 2)
    from harness.publication import build_snapshot

    with pytest.raises(ValueError, match="checksum mismatch"):
        build_snapshot(tmp_path, tmp_path / "release", RUN, main_sequence=5)
