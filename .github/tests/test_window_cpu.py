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
    from publication_fixture import observed_exchange

    from harness.publication import public_sample, public_window

    identity = {"pid": 33, "start_time_ticks": 22}
    times = (100_000_000, 200_000_000, 300_000_000, 9_900_000_000)
    samples = [
        {
            "phase": "measurement-start",
            "clock": {"monotonic_ns": time},
            "sample_finished_monotonic_ns": time,
            "clock_ticks_per_second": hz if i == 1 else 100,
            "values": {"workload_process": {**identity, "cpu_seconds": cpu[i]}},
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
                "process": identity,
                "target_roundtrips": {
                    "start": observed_exchange(-2),
                    "end": observed_exchange(end + 2),
                },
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


def test_contract_six_requires_observed_clock_exchanges():
    from harness.window_cpu import target_interval

    invocation = {
        "start": {"monotonic_ns": 0},
        "end": {"monotonic_ns": 10**10},
        "target_roundtrips": dict.fromkeys(
            ("start", "end"), {"target_minus_controller_monotonic_bounds_ns": [0, 0]}
        ),
    }
    native = {"start_ns": 0, "cutoff_ns": 10**10}
    assert target_interval(native, invocation, 10) is not None
    assert target_interval(native, invocation, 10, require_exchanges=True) is None


def test_fractional_quota_cannot_hide_work_on_two_cores_at_traffic_edges():
    from harness.window_cpu import traffic_cpu_share

    points = [
        {
            "clock": {"monotonic_ns": ns},
            "sample_finished_monotonic_ns": ns,
            "clock_ticks_per_second": 100,
            "process": {"cpu_seconds": cpu, "pid": 19, "start_time_ticks": 21},
        }
        for ns, cpu in [(500_000_000, 10), (9_500_000_000, 12.6)]
    ]
    identity = {"pid": 19, "start_time_ticks": 21}
    # 2.6 CPU seconds observed + 2.0 on the uncovered edges, over 5 CPU seconds of budget.
    assert 0.92 < traffic_cpu_share(points, (0, 10**10), 0.5, cpu_width=2, process=identity) < 0.93
    points[-1]["process"]["start_time_ticks"] = 35
    assert traffic_cpu_share(points, (0, 10**10), 0.5, cpu_width=2, process=identity) is None


def test_target_read_clock_brackets_the_cpu_counters(monkeypatch):
    from types import SimpleNamespace

    from harness import target_session

    calls = []

    def mark(*args, **kwargs):
        calls.append("cpu")
        return {"host_cpu_ticks": {"cpu0": [1] * 8}}

    def clock():
        calls.append("start")
        return 95

    monkeypatch.setattr(target_session, "monotonic_ns", clock)
    monkeypatch.setattr(target_session, "clock_anchor", lambda: {"monotonic_after_ns": 200})
    monkeypatch.setattr(target_session, "process_resources", lambda _: {})
    monkeypatch.setattr(target_session.os, "sched_getaffinity", lambda _: {0})
    session = SimpleNamespace(
        target=SimpleNamespace(
            process=SimpleNamespace(pid=50, poll=lambda: None),
            resource_timeline=SimpleNamespace(mark=mark),
        ),
        allocated_cpus=[0],
        limits={"cpu_capacity": 1},
    )
    sample = target_session.LocalTargetSession.sample(session, phase="before")
    assert calls == ["start", "cpu"]
    assert sample["resource_read_started_ns"] == 95
