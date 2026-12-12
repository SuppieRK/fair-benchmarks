"""One server process serves every workload in a launch."""

from harness.cycle_inputs import cycle_order, window_plan
from harness.verify import SCENARIOS


def test_recordable_order_and_workload_timings():
    seed = "ac" * 16
    orders = [cycle_order(seed, n) for n in range(7)]
    assert orders == [cycle_order(seed, n) for n in range(7)]
    assert all(set(order) == set(SCENARIOS) for order in orders)
    assert len({tuple(order) for order in orders}) == 7
    assert window_plan({"warmup_seconds": 10, "seconds": 10}) == ("measurement-1", 10)
