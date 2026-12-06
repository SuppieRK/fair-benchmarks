"""One server process serves every workload in a launch."""

from harness.benchmark_actions import cycle_order, window_plan
from harness.verify import SCENARIOS


def test_recordable_order_and_workload_timings():
    seed = "ac" * 16
    orders = [cycle_order(seed, n) for n in range(7)]
    assert orders == [cycle_order(seed, n) for n in range(7)]
    assert all(set(order) == set(SCENARIOS) for order in orders)
    assert len({tuple(order) for order in orders}) == 7
    profile = {"warmup_seconds": 10, "later_warmup_seconds": 5, "concurrency": 32}
    for launch, order in enumerate(orders):
        for index, _ in enumerate(order):
            windows = window_plan(profile, launch, index)
            assert windows[:2] == [
                ("warmup-1", 5 if launch == 0 or index else 10, False),
                ("measurement-1", 5 if launch == 0 else 10, False),
            ]
            assert windows[2:] == (
                [("warmup-probe-1", 5, True), ("probe-1", 10, True)] if launch in (2, 5) else []
            )
