import json

import pytest


def test_generator_cpu_uses_only_native_traffic():
    from harness.window_cpu import traffic_cpu_share

    points = [
        {
            "clock": {"monotonic_ns": second * 10**9},
            "sample_finished_monotonic_ns": second * 10**9 + 1,
            "process": {"cpu_seconds": min(second, 10)},
            "clock_ticks_per_second": 100,
        }
        for second in range(13)
    ]
    assert traffic_cpu_share(points, (0, 10**10), 1) >= 0.99
    assert traffic_cpu_share(points[:2], (0, 10**10), 1) is None


@pytest.mark.parametrize(("capacity", "expected"), [(2, 0.5), (1, 1.0), (0.5, 1.0), (None, None)])
def test_published_message_cpu_respects_the_generator_quota(capacity, expected):
    from harness.publication import public_window

    start, end = 0, 10**10
    prefix = "windows/probe-1/"
    documents = {
        "profile.json": json.dumps({"scenario": "webhook", "load_cpus": [0, 1]}),
        "generator-host.json": json.dumps({"resource_limits": {"cpu_capacity": capacity}}),
        prefix + "generator-invocation.json": json.dumps(
            {
                "start": {"monotonic_ns": start},
                "end": {"monotonic_ns": end},
                "target_roundtrips": dict.fromkeys(
                    ("start", "end"), {"target_minus_controller_monotonic_bounds_ns": [0, 0]}
                ),
            }
        ),
        prefix + "generator-resources.ndjson": "\n".join(
            json.dumps(
                {
                    "clock": {"monotonic_ns": t * 10**9},
                    "sample_finished_monotonic_ns": t * 10**9,
                    "values": {"workload_process": {"cpu_seconds": t}},
                }
            )
            for t in range(11)
        ),
    }
    window = {"window": {"start_ns": start, "cutoff_ns": end}, "measured_seconds": 10}
    context = {"target_contract_version": 3, "target_timeline": [], "target": {}}
    result = public_window(documents, prefix + "window.json", window, context)
    assert result["generator_busy"] == expected


@pytest.mark.parametrize("ppm", [-40, 40, -2_000, 2_000])
def test_native_clock_bounds_allow_rate_drift_in_either_direction(ppm):
    from harness.window_cpu import target_interval

    end = 10 * 10**9
    start, cutoff = 10**9, end - 10**9
    invocation = {
        "start": {"monotonic_ns": 0},
        "end": {"monotonic_ns": end},
        "target_roundtrips": {},
    }
    for edge, t in (("start", 0), ("end", end)):
        offset = ppm * t // 1_000_000
        invocation["target_roundtrips"][edge] = {
            "controller_before": {"monotonic_ns": t},
            "controller_after": {"monotonic_ns": t},
            "target_monotonic_ns": t + offset,
            "target_monotonic_after_ns": t + offset,
            "target_minus_controller_monotonic_bounds_ns": [offset, offset],
        }
    native = {"start_ns": start, "cutoff_ns": cutoff}
    interval = target_interval(native, invocation, 8)
    if abs(ppm) > 1_000:
        assert interval is None
    else:
        assert (
            start + ppm * start // 1_000_000
            <= interval[0]
            < interval[1]
            <= cutoff + ppm * cutoff // 1_000_000
        )
        assert interval[1] - interval[0] >= 7_997_000_000


def test_qualification_includes_generator_tick_uncertainty():
    from harness.window_cpu import traffic_cpu_share

    points = [
        {
            "clock": {"monotonic_ns": ns},
            "sample_finished_monotonic_ns": ns,
            "clock_ticks_per_second": 100,
            "process": {"cpu_seconds": cpu},
        }
        for ns, cpu in [(0, 0), (10**9, 0.89)]
    ]
    assert traffic_cpu_share(points, (0, 10**9), 1) >= 0.90


@pytest.mark.parametrize(
    ("cpu", "hz", "valid"),
    [
        ([-1, -0.8, -0.7, -0.1], 100, False),
        ([0, -0.01, 0.1, 1], 100, False),
        ([0, 0.2, 0.1, 1], 100, False),
        ([0, 0.23, 0.3, 1], 100, False),
        ([0, 0.2, 0.3, 1], 250, False),
        ([0, 0.22, 0.3, 1], 100, True),
    ],
    ids=[
        "negative-edges",
        "negative-interior",
        "decreasing",
        "too-fast",
        "tick-rate-change",
        "two-tick-boundary",
    ],
)
def test_native_cpu_series_respects_two_allowed_cores_under_a_one_core_quota(cpu, hz, valid):
    from harness.publication import public_sample, public_window

    times = (100_000_000, 200_000_000, 300_000_000, 9_900_000_000)
    samples = [
        {
            "phase": "measurement-start",
            "clock": {"monotonic_ns": time},
            "sample_finished_monotonic_ns": time,
            "clock_ticks_per_second": hz if i == 1 else 100,
            "values": {"workload_process": {"cpu_seconds": cpu[i]}},
        }
        for i, time in enumerate(times)
    ]
    end = 10**10
    prefix = "windows/measurement-1/"
    documents = {
        "profile.json": json.dumps({"scenario": "webhook", "load_cpus": [0, 1]}),
        "generator-host.json": json.dumps({"resource_limits": {"cpu_capacity": 1}}),
        prefix + "generator-invocation.json": json.dumps(
            {
                "start": {"monotonic_ns": 0},
                "end": {"monotonic_ns": end},
                "target_roundtrips": dict.fromkeys(
                    ("start", "end"), {"target_minus_controller_monotonic_bounds_ns": [0, 0]}
                ),
            }
        ),
        prefix + "generator-resources.ndjson": b"\n".join(json.dumps(s).encode() for s in samples),
    }
    window = {"window": {"start_ns": 0, "cutoff_ns": end}, "measured_seconds": 10}
    context = {
        "target_contract_version": 6,
        "target_timeline": [public_sample(s) for s in samples],
        "target": {"cpu_capacity": 1, "cpu_ids": [0, 1]},
    }
    result = public_window(documents, prefix + "window.json", window, context)
    assert (result["generator_busy"] is not None) == valid
    assert (result["measured_target_cpu"] is not None) == valid
