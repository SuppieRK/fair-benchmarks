import json

import pytest


def test_generator_cpu_uses_only_native_traffic():
    from harness.window_cpu import traffic_cpu_share

    points = [
        {
            "clock": {"monotonic_ns": second * 10**9},
            "sample_finished_monotonic_ns": second * 10**9 + 1,
            "process": {"cpu_seconds": min(second, 10)},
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
