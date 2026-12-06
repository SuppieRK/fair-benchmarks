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
