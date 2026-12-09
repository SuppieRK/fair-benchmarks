import io
import json
import tarfile

import pytest

from harness import publication, scoring


def test_cycle_compares_cpu_membership_independent_of_order():
    result = {"status": "measured"}
    build = dict.fromkeys(publication.BUILD_DIGESTS, "a" * 64)
    target = {**build, "runtime": {"framework_version": "test"}}
    assert (
        publication.cycle_workload_status(
            result, target, build, "boot", {"cpu_ids": [0, 1]}, [1, 0]
        )
        == "measured"
    )
    assert (
        publication.cycle_workload_status(
            result, target, build, "boot", {"cpu_ids": [0, 1]}, [1, 1]
        )
        != "measured"
    )


def test_reference_uses_each_workloads_selected_generator_cpus():
    limits = dict.fromkeys(["small", "bulk", "generator_cpu", "target_cpu"], [1, 3])
    samples = [2] * 5
    phase = {
        "small": samples,
        "bulk": samples,
        "target_cpu": {"0": samples},
        "generator_cpu": {"0": samples, "2": [9] * 5},
        "transfer": dict.fromkeys(
            ("upload", "download"),
            {"streams": 4, "verified_bytes": 8 * 1024**2, "elapsed_ns": 5 * 10**9},
        ),
    }
    scenario = {
        "adapters": {"one": {"target": {"cpu_ids": [0]}}},
        "reference_path": dict.fromkeys(("before", "after"), phase),
    }
    assert scoring.bounded_reference(scenario, limits, 7, generator_cpus=[0])
    assert not scoring.bounded_reference(scenario, limits, 7, generator_cpus=[0, 2])
    assert not scoring.bounded_reference(scenario, limits, 7, generator_cpus=[3])


def test_large_target_timeline_keeps_only_public_sample_fields():
    clock = {"monotonic_ns": 10}
    ticks = {f"cpu{i}": [12345] * 10 for i in range(256)}
    row = (
        json.dumps(
            {"clock": clock, "values": {"host_cpu_ticks": ticks, "interfaces": "private"}}
        ).encode()
        + b"\n"
    )
    blob = row * 860
    assert len(blob) > 10 * 1024**2
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        item = tarfile.TarInfo("evidence/" + publication.TARGET_TIMELINE)
        item.size = len(blob)
        archive.addfile(item, io.BytesIO(blob))
    raw.seek(0)
    with tarfile.open(fileobj=raw, mode="r|") as archive:
        docs = publication.evidence_documents(archive, lambda _: True)
    samples = publication.public_timeline(docs[publication.TARGET_TIMELINE])
    assert len(samples) == 860
    assert samples[-1]["resources"] == {"host_cpu_ticks": ticks}


def test_steal_in_unobserved_traffic_edges_can_cross_the_gate():
    from harness.window_quality import bounded_steal

    def ticks(total, steal):
        return {"cpu0": [total - steal, 0, 0, 0, 0, 0, 0, steal]}

    bounds = bounded_steal([0], ticks(0, 0), ticks(10, 4), ticks(985, 49), ticks(1000, 55))
    assert bounds["lower"] <= 0.045
    assert bounds["upper"] >= 0.055
    assert bounded_steal([0], ticks(0, 0), ticks(10, 0), ticks(985, 0), ticks(1000, 0)) == {
        "lower": 0,
        "upper": 0,
    }


def test_steal_tolerates_linux_iowait_accounting_corrections():
    from harness.window_quality import bounded_steal, steal_shares

    def ticks(active, waiting):
        return {"cpu0": [active, 0, 0, 0, waiting, 0, 0, 0]}

    samples = [ticks(0, 4), ticks(10, 4), ticks(110, 3), ticks(120, 3)]
    before, after = [{"allocated_cpus": [0], "host_cpu_ticks": s} for s in samples[1:3]]
    assert steal_shares(before, after) == {"cpu0": 0}
    assert bounded_steal([0], *samples) == {"lower": 0, "upper": 0}
    assert bounded_steal([0], samples[0], samples[2], samples[1], samples[3]) is None


def test_saturated_sender_does_not_establish_a_plateau_on_a_multicore_runner():
    from harness.window_quality import qualify_cycle_arm

    arm = {"sender_cpu_share": 0.99, "generator_busy": 0.50}
    qualify_cycle_arm(arm, "websocket", {}, {"seconds": 10, "concurrency": 256})
    assert "generator_limited" in arm["capacity_flags"]
    arm["sender_cpu_share"] = None
    qualify_cycle_arm(arm, "websocket", {}, {"seconds": 10, "concurrency": 256})
    assert "generator_evidence_missing" in arm["capacity_flags"]


def test_upload_fixture_headroom_uses_the_busiest_connection_and_reports_unused_rows():
    from harness.peak_http import fixture_capacity

    # Four connections run on two workers. Worker one has a very fast lane.
    report = fixture_capacity("upload", 40, [180, 5, 2, 8], 2, 192, 0)
    assert report["nominal_rows"] == 40
    assert report["busiest_connection_rows"] == 180
    assert report["shards"] == [
        {"capacity": 384, "consumed": 182},
        {"capacity": 384, "consumed": 13},
    ]


def test_fixture_disk_preflight_uses_the_bounded_pool(tmp_path, monkeypatch):
    from harness.cycle_inputs import check_fixture_disk

    profile = {
        "concurrency": 128,
        "load_cpus": [1, 2],
        "seconds": 10,
        "warmup_seconds": 10,
        "later_warmup_seconds": 5,
    }
    check_fixture_disk(tmp_path, {"upload": profile})
    from types import SimpleNamespace

    monkeypatch.setattr("shutil.disk_usage", lambda _: SimpleNamespace(free=1024))
    with pytest.raises(ValueError, match="fixture disk"):
        check_fixture_disk(tmp_path, {"upload": profile})


def test_median_steal_bounds_and_each_probe_must_establish_headroom():
    from harness.window_quality import cycle_qualification, qualify_cycle_arm

    def baseline(i, upper):
        return {
            "launch": i,
            "verdict": "pass",
            "goodput_count": 100,
            "generator_share": 0.1,
            "network_share": {"upload": 0.1, "download": 0.1},
            "rtt_share": 0.1,
            "target_steal_share": 45 / 975,
            "target_steal_bounds": {"lower": 0.045, "upper": upper},
            "concurrency_probe": {"verdict": "pass", "capacity_flags": [], "goodput_count": 100},
        }

    noisy = [baseline(i, 0.055 if i <= 4 else 0.049) for i in range(1, 7)]
    assert cycle_qualification(noisy)["flags"] == ["target_steal_inconclusive"]
    clean = [baseline(i, 0.055 if i == 1 else 0.049) for i in range(1, 7)]
    assert cycle_qualification(clean)["flags"] == []
    probe = clean[1]["concurrency_probe"]
    probe["target_steal_bounds"] = {"lower": 0.045, "upper": 0.055}
    qualify_cycle_arm(probe, "health", {}, {"seconds": 10, "concurrency": 512})
    assert "target_steal_inconclusive" in probe["capacity_flags"]
    assert cycle_qualification(clean)["flags"] == ["concurrency_probe_inconclusive"]


def test_resource_journals_cap_rows_and_samples():
    from harness.publication import read_resource_journal

    for data in (b" " * 524289 + b"\n", b"{}\n" * 8193):
        with pytest.raises(ValueError, match="journal"):
            read_resource_journal(io.BytesIO(data))


def test_fixture_exhaustion_preserves_its_diagnosis():
    from harness.peak import classify_capacity
    from harness.window_quality import cycle_qualification

    verdict = classify_capacity({"correct": 1, "reported_completions": 1, "corpus_exhausted": True})
    assert verdict == "fixture_exhausted"
    assert "fixture_exhausted" in cycle_qualification([{"launch": 1, "verdict": verdict}])["flags"]


@pytest.mark.parametrize("field", ("fixture_rate", "fixture_rows_per_connection"))
@pytest.mark.parametrize("section", ("cohort", "workload"))
def test_current_evidence_rejects_retired_fixture_settings(field, section):
    cohort = {"scenario": "upload", "methodology_version": 8, "load_profile": {}}
    workload = {}
    (cohort["load_profile"] if section == "cohort" else workload)[field] = 100
    with pytest.raises(ValueError, match="Retired fixture settings"):
        publication.expected_load_fields(cohort, workload)


@pytest.mark.parametrize("verified", [0, 1, (240 * 1024**2) + 1, 2 * 1024**2, 240 * 1024**2])
def test_reference_transfer_counts_only_complete_exchanges(verified):
    from harness.window_quality import transfer_rate

    phase = {
        "transfer": {"upload": {"verified_bytes": verified, "streams": 4, "elapsed_ns": 5 * 10**9}}
    }
    expected = verified / 5 if verified in (2 * 1024**2, 240 * 1024**2) else None
    assert transfer_rate(phase, "upload", 5) == expected


def test_steal_interval_cannot_claim_more_ticks_than_one_cpu_can_accumulate():
    from harness.window_quality import bounded_steal

    def row(tick, iowait):
        return {"cpu0": [tick, 0, 0, 0, iowait, 0, 0, 0]}

    points = [row(100, 10), row(150, 10), row(1050, 9), row(1100, 9)]
    times = [
        (0, 1),
        (500_000_000, 500_000_001),
        (9_500_000_000, 9_500_000_001),
        (10**10, 10**10 + 1),
    ]
    assert bounded_steal([0], *points, sampling=(times, 100)) == {"lower": 0, "upper": 0}
    points[-1] = row(10_000_000, 9)
    assert bounded_steal([0], *points, sampling=(times, 100)) is None
